"""@meta
name: agentic_cv_generation
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.agentic_cv_generation.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

from collections.abc import Mapping
from copy import deepcopy
import datetime
import hashlib
import html
import json
import math
from pathlib import Path
import os
import re
import sqlite3
import time
import uuid
from typing import Any, Callable, Literal, TypedDict, cast

from fitcv.agentic_cv_analysis import (
    FitClassification,
    build_analysis_input_summary,
    build_decision_chain,
    build_evidence_used,
    extract_job_title,
    extract_job_url,
)
from fitcv.evidence import _descriptor_requirement_ref
from fitcv.candidate_name_policy import is_candidate_name_placeholder, resolved_candidate_profile_name
from fitcv.config import (
    get_cv_acceptance_policy,
    get_cv_generation_model,
    get_cv_generation_prompt_version,
    get_cv_generation_structured_prompt_id,
    get_cv_renderer_strategy,
)
from fitcv.contracts import FINAL_ARTIFACT_CONTRACT_VERSION, TRACE_CONTRACT_VERSION
from fitcv.requirement_source_blocks import source_attested_skill_mode
from fitcv.cv_requirement_support import generation_requirement_support, skill_requirement_tree
from fitcv.rule_filter import canonicalize_skill
from fitcv.section_policy import meaningful_certification_rows, resolve_mycvs_v1_policy
from fitcv.runtime_routing import resolve_cv_generation_routing_snapshot
from fitcv.prompts.registry import get_prompt_definition
from fitcv.cv_generator import (
    _clean_prose_text,
    _execute_cv_generation_runtime,
    _project_section_record_prose,
    _get_enabled_section_names,
    _resolve_template_path,
    _resolve_cv_language,
    _resolve_mycvs_language_level,
    _resolve_mycvs_skill_category,
    _canonical_render_item_key,
    _render_config_fingerprint,
    _template_sha256,
    build_live_structured_cv_response_schema as _canonical_live_structured_cv_response_schema,
    build_render_proof_identity,
    final_artifact_acceptance_passes,
    generate_cv,
    project_authorized_profile,
    render_cv_markdown,
    render_cv_native_acceptance,
    replay_cv_composition,
    render_item_requirement_support,
    render_proof_matches,
    trim_structured_cv_for_page_fit,
)
from fitcv.late_stage_contract import (
    CV_ANALYSIS_BLOCKED_BY_RERANKER_STATUS as BLOCKED_BY_RERANKER_STATUS,
    CV_ANALYSIS_READY_FOR_GENERATION_STATUS as READY_FOR_GENERATION_STATUS,
    CV_ANALYSIS_HANDOFF_CONTRACT_FAILED_STATUS as HANDOFF_CONTRACT_FAILED_STATUS,
    CV_ANALYSIS_SKIPPED_FIT_GATE_STATUS as SKIPPED_FIT_GATE_STATUS,
    CV_GENERATION_ACCEPTED_STATUS as ACCEPTED_STATUS,
    CV_GENERATION_PDF_FAILED_STATUS as PDF_FAILED_STATUS,
    CV_GENERATION_FAILED_STATUS as GENERATION_FAILED_STATUS,
    CV_GENERATION_REVIEW_REQUIRED_STATUS as REVIEW_REQUIRED_STATUS,
    CV_GENERATION_VALIDATION_FAILED_STATUS as VALIDATION_FAILED_STATUS,
    build_late_stage_state,
    GenerationStatus,
)
from fitcv.pipeline_contracts import (
    CV_DIAGNOSTIC_SCHEMA_VERSION,
    ReviewRequiredReasonCode,
    build_diagnostic_registry,
    classify_cv_outcome,
    dedupe_diagnostics,
    normalize_diagnostic,
)
from fitcv.pipeline_stages.common import job_identity_keys
from fitcv.reuse import build_reuse_decision
from fitcv.validator import (
    AnalysisGroundingPayload,
    SKILL_PROVENANCE_VERSION,
    run_all_validations,
)
DEFAULT_MAX_SUMMARY_LINES = 3
CV_CONTENT_PLAN_VERSION = "cv_content_plan_v1"

def _render_artifact_bytes(render_acceptance: dict[str, Any] | None) -> bytes | None:
    path = str((render_acceptance or {}).get("artifact_pdf_path") or "").strip()
    if not path:
        return None
    try:
        return Path(path).read_bytes()
    except OSError:
        return None
def _build_cv_artifact_capture(
    artifact_dir: str | Path | None,
    artifact_context: dict[str, Any] | None,
) -> Callable[[dict[str, Any]], dict[str, Any] | None] | None:
    if artifact_dir is None:
        return None
    root: Path | None = Path(artifact_dir)
    capture_setup_error: Exception | None = None
    try:
        root.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        capture_setup_error = exc
        root = None
    context = dict(artifact_context or {})
    last_markdown_artifact_id: str | None = None
    last_markdown_checksum: str | None = None
    known_attempts: dict[str, tuple[int, str | None]] = {}
    try:
        from fitcv_cp.sqlite_store import list_cv_generation_artifacts

        existing = list_cv_generation_artifacts(
            run_id=str(context.get("run_id") or "") or None,
            run_job_id=str(context.get("run_job_id") or "") or None,
            database_path=context.get("database_path"),
        )
        next_number = max((int(item.get("attempt_number") or 0) for item in existing), default=0) + 1
    except Exception:
        next_number = 1

    def _capture_diagnostics(payload: dict[str, Any], extra: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        diagnostics = list(payload.get("diagnostics") or [])
        if capture_setup_error is not None:
            diagnostics.append(
                normalize_diagnostic(
                    code="persistence_failed",
                    source="cv_artifact_capture",
                    facts={"operation": "artifact_directory", "exception_type": type(capture_setup_error).__name__},
                )
            )
        diagnostics.extend(extra or [])
        return dedupe_diagnostics(diagnostics)[:8]

    def capture(payload: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal last_markdown_artifact_id, last_markdown_checksum, next_number
        artifact_type = str(payload.get("artifact_type") or "markdown").strip().lower()
        supplied_attempt_id = str(payload.get("attempt_id") or "").strip() or None
        attempt_kind = str(payload.get("attempt_kind") or "repair").strip().lower()
        if artifact_type == "provider_output":
            if not supplied_attempt_id or root is None:
                raise RuntimeError("provider_output_persistence_unavailable")
            from fitcv_cp.sqlite_store import insert_cv_generation_provider_output

            return insert_cv_generation_provider_output(
                {
                    "attempt_id": supplied_attempt_id,
                    "run_id": context.get("run_id"),
                    "run_job_id": context.get("run_job_id"),
                    "output_schema": _CV_PROVIDER_OUTPUT_SCHEMA,
                    "content_plan_fingerprint": context.get("content_plan_fingerprint"),
                    "semantic_fingerprint": context.get("semantic_fingerprint"),
                    "provider_output": payload.get("provider_output"),
                    "lineage": {
                        "attempt_number": payload.get("attempt_number"),
                        "attempt_kind": payload.get("attempt_kind"),
                        "parent_attempt_id": payload.get("parent_attempt_id"),
                        "ranking_handoff_fingerprint": context.get("ranking_handoff_fingerprint"),
                    },
                },
                database_path=context.get("database_path"),
            )
        markdown = str(payload.get("markdown") or "")
        if supplied_attempt_id and supplied_attempt_id in known_attempts:
            attempt_number, remembered_parent = known_attempts[supplied_attempt_id]
        else:
            requested_number = int(payload.get("attempt_number") or 0)
            attempt_number = requested_number if requested_number >= next_number else next_number
            if artifact_type != "markdown" and not requested_number:
                attempt_number = max(next_number - 1, 1)
            next_number = max(next_number, attempt_number + (1 if artifact_type == "markdown" else 0))
            remembered_parent = last_markdown_artifact_id
        attempt_id = supplied_attempt_id or str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"fitcv:{context.get('execution_id','')}:{context.get('run_id','')}:{context.get('run_job_id','')}:{attempt_number}:{attempt_kind}",
            )
        )
        known_attempts.setdefault(attempt_id, (attempt_number, remembered_parent))
        artifact_path = str(payload.get("artifact_path") or "").strip() or None
        checksum = payload.get("content_checksum")
        persistence_errors: list[dict[str, Any]] = []
        if artifact_type == "markdown" and markdown:
            checksum = checksum or hashlib.sha256(markdown.encode("utf-8")).hexdigest()
            if root is not None:
                try:
                    candidate = root / f"attempt-{attempt_number:03d}.md"
                    if candidate.exists() and hashlib.sha256(candidate.read_bytes()).hexdigest() != checksum:
                        candidate = root / f"attempt-{attempt_number:03d}-{attempt_id[:12]}.md"
                    if not candidate.exists():
                        candidate.write_text(markdown, encoding="utf-8", newline="\n")
                    artifact_path = str(candidate)
                except (OSError, ValueError) as exc:
                    persistence_errors.append(normalize_diagnostic(code="persistence_failed", source="cv_artifact_capture", facts={"operation": "markdown_publish", "exception_type": type(exc).__name__}))
        elif artifact_type == "pdf" and artifact_path:
            try:
                path_obj = Path(artifact_path)
                if path_obj.is_file():
                    checksum = checksum or hashlib.sha256(path_obj.read_bytes()).hexdigest()
            except (OSError, ValueError) as exc:
                persistence_errors.append(normalize_diagnostic(code="persistence_failed", source="cv_artifact_capture", facts={"operation": "pdf_checksum", "exception_type": type(exc).__name__}))
        parent_artifact_id = payload.get("parent_artifact_id")
        if not parent_artifact_id and artifact_type == "markdown":
            parent_artifact_id = remembered_parent
        if artifact_type == "pdf" and not parent_artifact_id:
            parent_artifact_id = last_markdown_artifact_id
        render = payload.get("render")
        if artifact_type == "pdf":
            render = dict(render) if isinstance(render, dict) else {}
            render.setdefault("source_markdown_artifact_id", payload.get("source_markdown_artifact_id") or last_markdown_artifact_id)
            render.setdefault("source_markdown_checksum", payload.get("source_markdown_checksum") or last_markdown_checksum)
        path_obj = Path(artifact_path) if artifact_path else None
        byte_length = None
        if path_obj is not None:
            try:
                if path_obj.is_file():
                    byte_length = path_obj.stat().st_size
                    if not checksum:
                        checksum = hashlib.sha256(path_obj.read_bytes()).hexdigest()
            except (OSError, ValueError) as exc:
                persistence_errors.append(normalize_diagnostic(code="persistence_failed", source="cv_artifact_capture", facts={"operation": "artifact_stat", "exception_type": type(exc).__name__}))
        validation_payload = payload.get("validation")
        default_status = "unavailable" if not artifact_path else (
            "failed" if isinstance(validation_payload, dict) and validation_payload.get("validation_execution_failed") else
            "invalid" if isinstance(validation_payload, dict) and not validation_payload.get("valid") else "produced"
        )
        status = str(payload.get("artifact_status") or default_status).strip().lower()
        if not artifact_path and status in {"produced", "invalid"}:
            status = "failed"
        idempotency_key = str(payload.get("idempotency_key") or f"{context.get('execution_id','')}:{context.get('run_id','')}:{context.get('run_job_id','')}:{attempt_id}:{artifact_type}")
        artifact_id = str(payload.get("artifact_id") or uuid.uuid5(uuid.NAMESPACE_URL, f"fitcv-artifact:{idempotency_key}"))
        diagnostics = _capture_diagnostics(payload, persistence_errors)
        record: dict[str, Any] = {
            "artifact_id": artifact_id,
            "run_id": str(context.get("run_id") or "").strip() or None,
            "run_job_id": str(context.get("run_job_id") or "").strip() or None,
            "job_url": str(context.get("job_url") or "").strip() or None,
            "attempt_id": attempt_id,
            "attempt_number": attempt_number,
            "attempt_kind": attempt_kind,
            "parent_artifact_id": parent_artifact_id,
            "provider_id": context.get("provider_id"),
            "model": context.get("model"),
            "input_fingerprint": context.get("input_fingerprint"),
            "artifact_type": artifact_type,
            "artifact_status": status,
            "artifact_path": artifact_path,
            "byte_length": byte_length,
            "content_checksum": checksum,
            "validation": payload.get("validation"),
            "render": render,
            "diagnostics": diagnostics,
            "idempotency_key": idempotency_key,
        }
        persisted = False
        try:
            from fitcv_cp.sqlite_store import insert_cv_generation_artifact

            stored = insert_cv_generation_artifact(record, database_path=context.get("database_path"))
            record.update(stored)
            persisted = True
        except Exception as exc:
            record["diagnostics"] = _capture_diagnostics(payload, [*persistence_errors, normalize_diagnostic(code="persistence_failed", source="cv_artifact_capture", facts={"operation": "metadata_insert", "exception_type": type(exc).__name__})])
        if artifact_type == "markdown" and artifact_path and checksum:
            # Do not link later artifacts to an ID that was never published.
            if persisted:
                last_markdown_artifact_id = str(record.get("artifact_id") or "") or last_markdown_artifact_id
            last_markdown_checksum = str(checksum or "") or last_markdown_checksum
            capture.last_markdown_artifact = dict(record) if persisted else {
                **record,
                "artifact_id": None,
            }
        return record

    capture.last_markdown_artifact = None
    return capture

DEFAULT_SECTION_CLAIM_LIMITS = {
    "summary": 3,
    "experience": 6,
    "projects": 4,
    "education": 2,
    "certifications": 2,
}


def _section_claim_limits(policy: dict[str, Any]) -> dict[str, int]:
    """Translate the resolved section budgets into evidence-claim caps."""
    budgets = policy.get("section_budget") if isinstance(policy, dict) else None
    budgets = budgets if isinstance(budgets, dict) else {}
    limits = dict(DEFAULT_SECTION_CLAIM_LIMITS)
    for section, field in (
        ("summary", "max_sentences"),
        ("experience", "max_bullets"),
        ("projects", "max_bullets"),
        ("education", "max_records"),
        ("certifications", "max_records"),
    ):
        section_budget = budgets.get(section)
        value = section_budget.get(field) if isinstance(section_budget, dict) else None
        if isinstance(value, int) and value >= 0:
            limits[section] = value
    return limits


_REPAIRABLE_VALIDATION_FIELDS = ("grounding_violations", "skill_violations")


def _evidence_score_for_sort(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        score = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return score if math.isfinite(score) else 0.0


def _record_aliases(record: dict[str, Any]) -> set[str]:
    return {
        str(record.get(key) or "").strip()
        for key in ("id", "record_id", "canonical_record_id", "evidence_id", "parent_id")
        if str(record.get(key) or "").strip()
    }


def _jd_relevance_tokens(
    job: dict[str, Any] | None,
    analysis_record: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> tuple[set[str], set[str]]:
    job = job if isinstance(job, dict) else {}
    analysis_record = analysis_record if isinstance(analysis_record, dict) else {}
    canonical_skills: set[str] = set()
    raw_tokens: set[str] = set()
    for field in ("required_skills", "preferred_skills", "nice_to_have", "tech_stack", "skills"):
        for item in list(job.get(field) or []):
            val = str(item or "").strip()
            if val:
                canonical_skills.add(canonicalize_skill(val, config or {}))
                raw_tokens.update(tok for tok in re.findall(r"[a-z0-9+#.-]{2,}", val.casefold()) if tok)
    for row in list(analysis_record.get("requirement_coverage") or []):
        if isinstance(row, dict):
            for key in ("requirement", "canonical_skill"):
                val = str(row.get(key) or "").strip()
                if val:
                    canonical_skills.add(canonicalize_skill(val, config or {}))
                    raw_tokens.update(tok for tok in re.findall(r"[a-z0-9+#.-]{2,}", val.casefold()) if tok)
    for text_field in ("title", "job_title", "description", "summary"):
        val = str(job.get(text_field) or "").strip()
        if val:
            raw_tokens.update(tok for tok in re.findall(r"[a-z0-9+#.-]{2,}", val.casefold()) if tok)
    canonical_skills.discard("")
    return canonical_skills, raw_tokens


def _record_text_tokens(record: dict[str, Any]) -> set[str]:
    parts: list[str] = []
    for key in ("role", "title", "company", "name", "context", "overview", "description", "business_value", "issuer", "details"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    for list_key in ("skills", "tech_stack", "domain_tags", "responsibility_themes", "highlights", "bullets", "achievements"):
        for entry in list(record.get(list_key) or []):
            if isinstance(entry, dict):
                parts.append(str(entry.get("text") or entry.get("name") or ""))
                for sk in list(entry.get("skills") or []):
                    parts.append(str(sk or ""))
            elif isinstance(entry, str):
                parts.append(entry)
    for ev in list(record.get("evidence") or []):
        if isinstance(ev, dict):
            parts.append(str(ev.get("text") or ev.get("title") or ""))
            for sk in list(ev.get("skills") or []):
                parts.append(str(sk or ""))
    return {tok for tok in re.findall(r"[a-z0-9+#.-]{2,}", " ".join(parts).casefold()) if tok}


def _select_records_for_claims(
    records: list[dict[str, Any]],
    claims: list[dict[str, Any]],
    *,
    max_records: int | None = None,
    allow_zero_claim_backfill: bool = True,
    min_backfill_records: int = 0,
    jd_tokens: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Map verified claims to bounded canonical records; use policy-bounded fallback on zero claims."""
    clean_records = [record for record in records if isinstance(record, dict)]
    if not clean_records:
        return []
    limit = len(clean_records) if max_records is None else max(0, int(max_records))
    if limit == 0:
        return []

    if claims:
        claim_by_alias: dict[str, list[dict[str, Any]]] = {}
        for claim in claims:
            for key in ("canonical_source_id", "source_ref", "evidence_id", "claim_id"):
                alias = str(claim.get(key) or "").strip()
                if alias:
                    claim_by_alias.setdefault(alias, []).append(claim)
        matched: list[tuple[tuple[int, float, int], dict[str, Any]]] = []
        for idx, record in enumerate(clean_records):
            aliases = _record_aliases(record)
            supporting_claims = [c for alias in aliases for c in claim_by_alias.get(alias, [])]
            if not supporting_claims:
                continue
            unique_claim_ids = {str(c.get("claim_id") or c.get("evidence_id") or id(c)) for c in supporting_claims}
            best_score = max(_evidence_score_for_sort(c.get("score")) for c in supporting_claims)
            matched.append(((-len(unique_claim_ids), -best_score, idx), deepcopy(record)))
        matched.sort(key=lambda pair: pair[0])
        selected = [record for _, record in matched[:limit]]
        target_min = min(limit, max(0, int(min_backfill_records or 0)))
        if allow_zero_claim_backfill and len(selected) < target_min:
            selected_indices = {pair[0][2] for pair in matched[:limit]}
            tokens = jd_tokens or set()
            remaining: list[tuple[tuple[int, float, int], dict[str, Any]]] = []
            for idx, record in enumerate(clean_records):
                if idx in selected_indices:
                    continue
                overlap = len(_record_text_tokens(record) & tokens) if tokens else 0
                if tokens and overlap == 0:
                    continue
                rec_score = _evidence_score_for_sort(record.get("priority") if record.get("priority") is not None else record.get("score"))
                remaining.append(((-overlap, -rec_score, idx), deepcopy(record)))
            remaining.sort(key=lambda pair: pair[0])
            selected.extend(record for _, record in remaining[: target_min - len(selected)])
        return selected

    if not allow_zero_claim_backfill:
        return []

    tokens = jd_tokens or set()
    scored: list[tuple[tuple[int, float, int], dict[str, Any]]] = []
    for idx, record in enumerate(clean_records):
        overlap = len(_record_text_tokens(record) & tokens) if tokens else 0
        rec_score = _evidence_score_for_sort(record.get("priority") if record.get("priority") is not None else record.get("score"))
        scored.append(((-overlap, -rec_score, idx), deepcopy(record)))
    scored.sort(key=lambda pair: pair[0])
    return [record for _, record in scored[:limit]]


def _allocate_section_bullet_budgets(
    records: list[dict[str, Any]],
    claims: list[dict[str, Any]],
    *,
    section_budget: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Attach deterministic per-record bullet caps and prioritized evidence IDs."""
    if not records:
        return []
    budget = section_budget if isinstance(section_budget, dict) else {}
    total_cap = budget.get("max_bullets")
    per_record_cap = budget.get("max_bullets_per_record")
    if total_cap is None and per_record_cap is None:
        return records

    prioritized_ids = [
        str(claim.get("evidence_id") or claim.get("claim_id") or "").strip()
        for claim in claims
        if str(claim.get("evidence_id") or claim.get("claim_id") or "").strip()
    ]
    claim_count_by_alias: dict[str, int] = {}
    for claim in claims:
        for key in ("canonical_source_id", "source_ref", "evidence_id", "claim_id"):
            alias = str(claim.get(key) or "").strip()
            if alias:
                claim_count_by_alias[alias] = claim_count_by_alias.get(alias, 0) + 1

    n = len(records)
    minimum_per_record = budget.get("min_bullets_per_record", 1)
    minimum_per_record = max(0, int(minimum_per_record)) if isinstance(minimum_per_record, int) else 1
    effective_per_record = int(per_record_cap) if isinstance(per_record_cap, int) and per_record_cap >= 0 else max(minimum_per_record, 4)
    minimum_total = min(effective_per_record, minimum_per_record) * n
    effective_total = int(total_cap) if isinstance(total_cap, int) and total_cap >= 0 else n * effective_per_record
    effective_total = min(n * effective_per_record, max(minimum_total, effective_total))
    allocations = [min(effective_per_record, minimum_per_record)] * n
    remaining = max(0, effective_total - sum(allocations))

    order = sorted(
        range(n),
        key=lambda idx: (
            -sum(claim_count_by_alias.get(alias, 0) for alias in _record_aliases(records[idx])),
            idx,
        ),
    )
    while remaining > 0:
        progressed = False
        for idx in order:
            if remaining <= 0:
                break
            if allocations[idx] < effective_per_record:
                allocations[idx] += 1
                remaining -= 1
                progressed = True
        if not progressed:
            break

    result: list[dict[str, Any]] = []
    for idx, record in enumerate(records):
        copy = deepcopy(record)
        copy["_bullet_budget"] = allocations[idx]
        if prioritized_ids:
            copy["_prioritized_evidence_ids"] = list(prioritized_ids)
        result.append(copy)
    return result


def _select_bounded_certifications(
    records: list[dict[str, Any]],
    claims: list[dict[str, Any]],
    *,
    max_records: int | None,
    jd_tokens: set[str],
) -> list[dict[str, Any]]:
    meaningful = meaningful_certification_rows([r for r in records if isinstance(r, dict)])
    if not meaningful:
        return []
    limit = len(meaningful) if max_records is None else max(0, int(max_records))
    if limit == 0:
        return []
    claim_aliases = {
        str(claim.get(key) or "").strip()
        for claim in claims
        for key in ("canonical_source_id", "source_ref", "evidence_id", "claim_id")
        if str(claim.get(key) or "").strip()
    }
    scored: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
    for idx, cert in enumerate(meaningful):
        claimed = 1 if (_record_aliases(cert) & claim_aliases) else 0
        overlap = len(_record_text_tokens(cert) & jd_tokens) if jd_tokens else 0
        scored.append(((-claimed, -overlap, idx), deepcopy(cert)))
    scored.sort(key=lambda pair: pair[0])
    return [cert for _, cert in scored[:limit]]


def _select_bounded_skills(
    baseline_skills: list[Any],
    *,
    selected_records: list[dict[str, Any]],
    approved_claims: list[dict[str, Any]],
    jd_canonical_skills: set[str],
    jd_tokens: set[str],
    max_items: int | None,
    config: dict[str, Any] | None,
) -> list[Any]:
    claim_skills: set[str] = set()
    claim_evidence_ids: set[str] = set()
    for claim in approved_claims:
        ev_id = str(claim.get("evidence_id") or claim.get("claim_id") or "").strip()
        if ev_id:
            claim_evidence_ids.add(ev_id)
    selected_evidence_ids = set(claim_evidence_ids)
    for rec in selected_records:
        for ev in list(rec.get("evidence") or []):
            if isinstance(ev, dict) and str(ev.get("id") or "").strip():
                selected_evidence_ids.add(str(ev.get("id")).strip())
        for sk in list(rec.get("skills") or []) + list(rec.get("tech_stack") or []):
            if str(sk or "").strip():
                claim_skills.add(canonicalize_skill(str(sk), config or {}))

    candidates = list(baseline_skills or [])
    if not candidates:
        seen_names: set[str] = set()
        for rec in selected_records:
            for sk in list(rec.get("skills") or []) + list(rec.get("tech_stack") or []):
                name = str(sk or "").strip()
                canon = canonicalize_skill(name, config or {})
                if name and canon and canon not in seen_names:
                    seen_names.add(canon)
                    candidates.append({"name": name})

    deduped: list[tuple[tuple[int, int, int, int], Any]] = []
    seen_canon: set[str] = set()
    for idx, item in enumerate(candidates):
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            refs = {str(r).strip() for r in list(item.get("evidence_refs") or []) if str(r).strip()}
        else:
            name = str(item or "").strip()
            refs = set()
        if not name:
            continue
        canon = canonicalize_skill(name, config or {})
        if not canon or canon in seen_canon:
            continue
        seen_canon.add(canon)
        in_jd = 1 if (canon in jd_canonical_skills or name.casefold() in jd_tokens) else 0
        in_claims = 1 if (canon in claim_skills or bool(refs & claim_evidence_ids)) else 0
        in_selected = 1 if bool(refs & selected_evidence_ids) else 0
        deduped.append(((-in_jd, -in_claims, -in_selected, idx), deepcopy(item)))
    deduped.sort(key=lambda pair: pair[0])
    limit = len(deduped) if max_items is None else max(0, int(max_items))
    return [item for _, item in deduped[:limit]]


def build_generation_preflight(
    analysis_record: dict[str, Any],
    content_plan: dict[str, Any],
) -> dict[str, Any]:
    evidence = [
        item for item in list(analysis_record.get("evidence_payload") or []) if isinstance(item, dict)
    ]
    evidence_ids = {
        str(item.get("evidence_id") or item.get("claim_id") or "").strip()
        for item in evidence
        if str(item.get("evidence_id") or item.get("claim_id") or "").strip()
    }
    approved_claims = [
        item for item in list(content_plan.get("approved_claims") or []) if isinstance(item, dict)
    ]
    limits = dict(dict(content_plan.get("space_budget") or {}).get("section_claim_limits") or {})
    section_counts: dict[str, int] = {}
    invalid_claims: list[str] = []
    for claim in approved_claims:
        section = str(claim.get("target_section") or "").strip()
        claim_id = str(claim.get("claim_id") or claim.get("evidence_id") or "").strip()
        section_counts[section] = section_counts.get(section, 0) + 1
        if not claim_id or claim_id not in evidence_ids or not list(claim.get("supports_requirements") or []):
            invalid_claims.append(claim_id or "missing_claim_id")
    impossible_requirements = [
        str(item.get("requirement_instance_id") or item.get("requirement") or "").strip()
        for item in list(analysis_record.get("requirement_coverage") or [])
        if isinstance(item, dict)
        and str(item.get("selected_support") or "").strip().lower() == "verified"
        and not list(item.get("supporting_evidence_ids") or [])
        and str(item.get("requirement_instance_id") or item.get("requirement") or "").strip()
    ]
    checks = {
        "evidence_available": bool(evidence),
        "section_budget": all(
            count <= int(limits.get(section, count)) for section, count in section_counts.items()
        ),
        "grounded_high_value_claims": bool(approved_claims) and not invalid_claims,
        "impossible_requirements": not impossible_requirements,
    }
    blocking_reasons: list[str] = []
    if not checks["evidence_available"]:
        blocking_reasons.append("no_selected_evidence")
    if not checks["section_budget"]:
        blocking_reasons.append("section_budget_exceeded")
    if not checks["grounded_high_value_claims"]:
        blocking_reasons.append("ungrounded_high_value_claims")
    blocking_reasons.extend(f"impossible_requirement_support:{item}" for item in impossible_requirements)
    return {
        "schema_version": "cv_generation_preflight_v1",
        "status": "ready" if not blocking_reasons else "review",
        "provider_call_count_effect": 0,
        "checks": checks,
        "blocking_reasons": blocking_reasons,
    }


class RepairAttempt(TypedDict, total=False):
    performed: bool
    missing_sections: list[str]
    reason: str
    local_repair_attempted: bool
    local_repair_succeeded: bool
    local_repair_failed: bool
    provider_retry_attempted: bool
    provider_retry_succeeded: bool
    failure_code: str
    provider_diagnostics: dict[str, Any]
    failure_category: str
    targeted_generation_attempted: bool
    targeted_generation_succeeded: bool
    full_regeneration_attempted: bool
    full_regeneration_succeeded: bool
    adjustment_attempted: bool
    adjustment_succeeded: bool
    adjustment_failed: bool
    adjustment_error: str
    review_required: bool
    adjustment_step: str
    adjustment_targets: list[str]
    adjustment_coverage: dict[str, bool]
    word_count_target: int
    word_count: int


class ValidationSnapshot(TypedDict):
    valid: bool
    missing_sections: list[str]
    grounding_violations: list[str]
    deterministic_grounding_violations: list[str]
    semantic_grounding_violations: list[str]
    skill_violations: list[str]
    warnings: list[str]
    support_source_summary: dict[str, Any]
    markdown_quality_blocking_issues: list[str]
    markdown_quality_review_flags: list[str]


class ErrorPayload(TypedDict, total=False):
    stage: str
    code: str
    diagnostic_code: str
    facts: dict[str, Any]
    message: str


class CvGenerationResult(TypedDict, total=False):
    result_contract_version: str
    final_artifact_contract_version: str
    raw_job_fingerprint: str
    job_url: str
    job_title: str
    analysis_input_fingerprint: str
    cv_generation_input_fingerprint: str
    cv_generation_input_components: dict[str, Any]
    cv_generation_reuse_status: str
    reuse_decision: dict[str, Any]
    reused_cv_version_id: str | None
    status: GenerationStatus
    ranking_fit_label: str | None
    fit_classification: FitClassification | None
    decision_chain: dict[str, Any]
    analysis_input_summary: dict[str, Any]
    evidence_used: list[dict[str, Any]]
    evidence_selection_summary: dict[str, Any]
    gap_summary: dict[str, Any] | None
    structured_cv_initial: dict[str, Any] | None
    validation_initial: ValidationSnapshot | None
    repair_attempt: RepairAttempt
    structured_cv_final: dict[str, Any] | None
    markdown_final: str | None
    validation: dict[str, Any] | None
    quality_warnings: list[str]
    outcome_reason: ErrorPayload | None
    error: ErrorPayload | None
    review_required_reason_code: str | None
    validation_evidence_fingerprint: str
    page_fit_status: str | None
    render_acceptance: dict[str, Any] | None
    trim_count: int
    trimmed_claim_ids: list[str]
    trim_reason: str | None
    post_trim_validation_status: str
    post_trim_missing_requirements: list[str]
    llm_runtime_observations: list[dict[str, Any]]
    cv_generation_trace: dict[str, Any]
    content_plan: dict[str, Any]
    uncertainties: list[dict[str, Any]]
    render_item_provenance: list[dict[str, Any]]
    content_acceptance: bool
    final_artifact_acceptance: dict[str, Any]
    diagnostic_registry: dict[str, Any]
    quarantined_structured_cv: dict[str, Any] | None
    quarantined_markdown: str | None
    quarantine_persistence_error: ErrorPayload | None
    render_acceptance: dict[str, Any]
    page_fit_status: str | None
    artifact_checksum: str | None
    trim_attempt_count: int


def build_cv_content_plan(
    analysis_record: dict[str, Any],
    job: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one immutable, section-aware plan from profile facts and job support."""
    evidence = [item for item in list(analysis_record.get("evidence_payload") or []) if isinstance(item, dict)]
    coverage = [item for item in list(analysis_record.get("requirement_coverage") or []) if isinstance(item, dict)]
    profile = profile if isinstance(profile, dict) else dict(analysis_record.get("canonical_profile") or {})
    job = job or dict(analysis_record.get("job_snapshot") or {})
    policy = resolve_mycvs_v1_policy(config)

    support_by_evidence: dict[str, list[str]] = {}
    requirement_groups: dict[str, str] = {}
    source_attested = source_attested_skill_mode(job)
    selected_evidence_ids = [str(item.get("evidence_id") or item.get("claim_id") or "") for item in evidence]
    root_summaries, leaf_links, root_of = generation_requirement_support(
        analysis_record, job, selected_evidence_ids,
    ) if source_attested else ([], {}, {})
    for occurrence_id, evidence_ids in leaf_links.items():
        requirement_groups[occurrence_id] = root_of[occurrence_id]
        for evidence_id in evidence_ids:
            support_by_evidence.setdefault(evidence_id, []).append(occurrence_id)
    coverage = [row for row in coverage if str(row.get("occurrence_id") or row.get("source_requirement_id") or "") not in root_of]
    for row in coverage:
        if str(row.get("selected_support") or "").strip().lower() != "verified":
            continue
        requirement_ref = _descriptor_requirement_ref(row)
        requirement_group = str(
            row.get("requirement") or row.get("canonical_skill") or row.get("requirement_id") or ""
        ).strip().casefold()
        if not requirement_group:
            requirement_group = re.sub(r"(?:[-:]\d+)+$", "", requirement_ref.casefold())
            requirement_group = re.sub(r"-[a-z0-9-]+$", "", requirement_group)
        requirement_groups[requirement_ref] = requirement_group
        for evidence_id in list(row.get("supporting_evidence_ids") or []):
            evidence_key = str(evidence_id).strip()
            if evidence_key and requirement_ref:
                support_by_evidence.setdefault(evidence_key, []).append(requirement_ref)

    approved_candidates: list[tuple[dict[str, Any], list[str], str, set[str]]] = []
    omitted_evidence: list[dict[str, Any]] = []
    for item in evidence:
        evidence_id = str(item.get("evidence_id") or item.get("claim_id") or "").strip()
        if not evidence_id:
            continue
        requirement_ids = list(dict.fromkeys(support_by_evidence.get(evidence_id) or []))
        if requirement_ids:
            source_section = str(item.get("source_section") or "").strip().lower()
            target_section = {
                "experiences": "experience",
                "projects": "projects",
                "education": "education",
                "certifications": "certifications",
                "volunteering": "experience",
            }.get(source_section, "summary")
            approved_candidates.append(
                (dict(item), requirement_ids, target_section, {requirement_groups.get(ref, ref) for ref in requirement_ids})
            )
        else:
            omitted_evidence.append({"evidence_id": evidence_id, "reason": "no_verified_requirement_support"})

    section_claim_limits = _section_claim_limits(policy)
    approved_claims: list[dict[str, Any]] = []
    section_counts: dict[str, int] = {}
    remaining = list(approved_candidates)
    covered_groups: set[str] = set()
    while remaining:
        eligible = [
            candidate for candidate in remaining
            if section_counts.get(candidate[2], 0) < section_claim_limits.get(candidate[2], 2)
        ]
        if not eligible:
            break
        item, requirement_ids, target_section, groups = min(
            eligible,
            key=lambda candidate: (
                -len(candidate[3] - covered_groups),
                -_evidence_score_for_sort(candidate[0].get("score")),
                -len({str(skill).strip().casefold() for skill in list(candidate[0].get("skills") or []) if str(skill).strip()}),
                str(candidate[0].get("evidence_id") or candidate[0].get("claim_id") or ""),
            ),
        )
        remaining.remove((item, requirement_ids, target_section, groups))
        evidence_id = str(item.get("evidence_id") or item.get("claim_id") or "").strip()
        section_counts[target_section] = section_counts.get(target_section, 0) + 1
        covered_groups.update(groups)
        approved_claims.append(
            {
                "claim_id": evidence_id,
                "evidence_id": evidence_id,
                "claim": str(item.get("text") or item.get("name") or "").strip(),
                "supports_requirements": requirement_ids,
                "target_section": target_section,
                "source_section": str(item.get("source_section") or "").strip().lower() or None,
                "source_ref": str(item.get("source_ref") or "").strip() or None,
                "canonical_source_id": str(item.get("canonical_source_id") or item.get("parent_id") or item.get("source_ref") or evidence_id).strip(),
                "canonical_source_label": str(item.get("parent_title") or item.get("name") or item.get("title") or "").strip() or None,
                "protected_numbers_dates": _protected_numbers_dates(item),
            }
        )
    for item, _, _, _ in remaining:
        omitted_evidence.append({
            "evidence_id": str(item.get("evidence_id") or item.get("claim_id") or "").strip(),
            "reason": "space_budget_exceeded",
        })

    approved_evidence_ids = [str(item["evidence_id"]) for item in approved_claims]
    # The source-attested proof used to choose candidates is not necessarily
    # the proof retained under section budgets. Reassess the exact retained
    # IDs, retaining alternative paths where sufficient, without changing
    # Stage 5 candidate coverage or individual leaf claim provenance.
    if source_attested and set(approved_evidence_ids) != set(selected_evidence_ids):
        root_summaries, _, _ = generation_requirement_support(
            analysis_record, job, approved_evidence_ids,
        )

    baseline_records = {
        key: deepcopy(profile.get(key) or [])
        for key in ("education", "experiences", "projects", "certifications", "skills", "languages", "publications")
    }
    unsupported = [
        {
            "requirement": _descriptor_requirement_ref(row),
            "status": str(row.get("selected_support") or row.get("support_status") or "unknown"),
        }
        for row in coverage
        if str(row.get("selected_support") or "").strip().lower() != "verified"
    ]
    unsupported.extend({"requirement": row["occurrence_id"], "status": row["state"]}
                       for row in root_summaries if row["state"] != "S")
    gap_summary = dict(analysis_record.get("gap_summary") or {})
    audit_sources = []
    for item in evidence:
        source_id = str(item.get("evidence_id") or item.get("claim_id") or "").strip()
        if not source_id:
            continue
        audit_sources.append(
            {
                "source_id": source_id,
                "url": str(item.get("url") or item.get("source_url") or "").strip(),
                "title": str(item.get("title") or item.get("label") or "").strip(),
            }
        )
    handoff = analysis_record.get("ranking_cv_handoff") or {}
    ranking_identity = (
        handoff.get("handoff_fingerprint") or handoff.get("fingerprint") or handoff.get("identity")
        if isinstance(handoff, dict) else handoff
    )
    claims_by_section: dict[str, list[dict[str, Any]]] = {}
    for claim in approved_claims:
        claims_by_section.setdefault(str(claim.get("target_section") or "summary"), []).append(claim)
    jd_canonical_skills, jd_tokens = _jd_relevance_tokens(job, analysis_record, config)
    section_budgets = policy.get("section_budget") or {}
    exp_budget = section_budgets.get("experience") or {}
    proj_budget = section_budgets.get("projects") or {}
    edu_budget = section_budgets.get("education") or {}
    cert_budget = section_budgets.get("certifications") or {}
    skills_budget = section_budgets.get("skills") or {}
    lang_budget = section_budgets.get("languages") or {}

    selected_experiences = _allocate_section_bullet_budgets(
        _select_records_for_claims(
            baseline_records["experiences"],
            claims_by_section.get("experience", []),
            max_records=exp_budget.get("max_records"),
            allow_zero_claim_backfill=bool(exp_budget.get("zero_claim_backfill", True)),
            min_backfill_records=2 if jd_tokens else 0,
            jd_tokens=jd_tokens,
        ),
        claims_by_section.get("experience", []),
        section_budget=exp_budget,
    )
    selected_projects = _allocate_section_bullet_budgets(
        _select_records_for_claims(
            baseline_records["projects"],
            claims_by_section.get("projects", []),
            max_records=min(2, int(proj_budget.get("max_records", 3))) if not claims_by_section.get("projects") else proj_budget.get("max_records"),
            allow_zero_claim_backfill=bool(proj_budget.get("zero_claim_backfill", True)),
            min_backfill_records=2,
            jd_tokens=jd_tokens,
        ),
        claims_by_section.get("projects", []),
        section_budget=proj_budget,
    )
    edu_limit = edu_budget.get("max_records")
    selected_education = deepcopy(
        baseline_records["education"][:edu_limit]
        if isinstance(edu_limit, int) and edu_limit >= 0
        else baseline_records["education"]
    )
    selected_certifications = _select_bounded_certifications(
        baseline_records["certifications"],
        claims_by_section.get("certifications", []),
        max_records=cert_budget.get("max_records"),
        jd_tokens=jd_tokens,
    )
    selected_skills = _select_bounded_skills(
        baseline_records["skills"],
        selected_records=[*selected_experiences, *selected_projects],
        approved_claims=approved_claims,
        jd_canonical_skills=jd_canonical_skills,
        jd_tokens=jd_tokens,
        max_items=skills_budget.get("max_items"),
        config=config,
    )
    lang_limit = lang_budget.get("max_records")
    selected_languages = deepcopy(
        baseline_records["languages"][:lang_limit]
        if isinstance(lang_limit, int) and lang_limit >= 0
        else baseline_records["languages"]
    )
    section_records = {
        "education": selected_education,
        "certifications": selected_certifications,
        "skills": selected_skills,
        "languages": selected_languages,
        "publications": baseline_records["publications"],
        "experience": selected_experiences,
        "projects": selected_projects,
    }
    selected_record_ids = {
        section: [
            str(
                row.get("canonical_record_id")
                or row.get("record_id")
                or row.get("id")
                or row.get("name")
                or row.get("role")
                or row.get("degree")
                or row.get("title")
                or ""
            ).strip()
            if isinstance(row, dict)
            else str(row).strip()
            for row in rows
            if (isinstance(row, dict) or str(row).strip())
        ]
        for section, rows in section_records.items()
        if rows
    }
    record_bullet_budgets = {
        section: [
            {
                "record_id": str(rec.get("id") or rec.get("record_id") or rec.get("canonical_record_id") or idx),
                "max_bullets": rec.get("_bullet_budget"),
            }
            for idx, rec in enumerate(section_records[section])
            if isinstance(rec, dict) and rec.get("_bullet_budget") is not None
        ]
        for section in ("experience", "projects")
    }
    plan = {
        "schema_version": CV_CONTENT_PLAN_VERSION,
        "plan_version": CV_CONTENT_PLAN_VERSION,
        "renderer_strategy": get_cv_renderer_strategy(config or {}),
        "analysis_input_fingerprint": str(analysis_record.get("analysis_input_fingerprint") or ""),
        "profile_revision": str(profile.get("revision") or analysis_record.get("profile_revision") or ""),
        "ranking_handoff_identity": str(ranking_identity or ""),
        "baseline_profile_records": baseline_records,
        "selected_job_support": deepcopy(evidence),
        "supported_job_claims": deepcopy(approved_claims),
        "unsupported_or_unknown_requirements": unsupported,
        "section_policy": policy["section_policy"],
        "section_priority": policy["section_priority"],
        "section_budget": policy["section_budget"],
        "records_selected_for_render": section_records,
        "render_records": deepcopy(section_records),
        "selection_authority": {
            section: (
                "explicit_nonempty_selection"
                if claims_by_section.get(section)
                else "explicit_empty_selection"
                if not section_records.get(section)
                else "source_driven"
            )
            for section in section_records
        },
        "claims_selected_for_render": deepcopy(approved_claims),
        "audit_metadata": {
            "job_id": str(
                job.get("job_id")
                or job.get("id")
                or job.get("job_url")
                or analysis_record.get("job_url")
                or ""
            ).strip(),
            "profile_revision": str(
                profile.get("revision") or analysis_record.get("profile_revision") or ""
            ).strip(),
            "score_status": str(
                analysis_record.get("score_status") or job.get("score_status") or "unscored"
            ).strip(),
            "gaps": list(
                dict.fromkeys(
                    str(value).strip()
                    for value in list(
                        analysis_record.get("confirmed_gaps")
                        or gap_summary.get("missing")
                        or []
                    )
                    if str(value).strip()
                )
            ),
            "unknowns": list(
                dict.fromkeys(
                    str(value).strip()
                    for value in list(
                        analysis_record.get("unknowns")
                        or analysis_record.get("confirmed_unknowns")
                        or []
                    )
                    if str(value).strip()
                )
            ),
            "sources": audit_sources,
            "analysis_input_fingerprint": str(analysis_record.get("analysis_input_fingerprint") or ""),
            "selected_evidence_ids": selected_evidence_ids,
            "approved_evidence_ids": list(approved_evidence_ids),
            "selected_record_ids": selected_record_ids,
            "unsupported_requirement_refs": [item["requirement"] for item in unsupported if item["requirement"]],
            **({"source_attested_requirement_states": root_summaries} if source_attested else {}),
        },
        "approved_evidence_ids": approved_evidence_ids,
        "approved_claims": approved_claims,
        "supported_requirements": sorted(
            {req for item in approved_claims for req in item["supports_requirements"] if req not in root_of}
            | {row["occurrence_id"] for row in root_summaries if row["state"] == "S"}
        ),
        "target_section": "full_document",
        "space_budget": {
            "max_summary_lines": DEFAULT_MAX_SUMMARY_LINES,
            "section_claim_limits": dict(section_claim_limits),
            "record_bullet_budgets": record_bullet_budgets,
            "page_count": 1,
            "page_fit_status": "unverified",
            "enabled_sections": sorted(_get_enabled_section_names(config or {})),
        },
        "omitted_evidence": omitted_evidence,
    }
    plan["generation_preflight"] = build_generation_preflight(analysis_record, plan)
    plan["plan_fingerprint"] = hashlib.sha256(
        json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()
    plan["content_fingerprint"] = plan["plan_fingerprint"]
    return plan

def build_render_item_provenance_v1(
    *,
    content_plan: dict[str, Any],
    evidence_payload: list[dict[str, Any]],
    requirement_coverage: list[dict[str, Any]],
    structured_cv: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build host-owned trim metadata without changing provider output schema."""
    evidence_by_id = {
        str(item.get("evidence_id") or item.get("claim_id") or "").strip(): item
        for item in evidence_payload
        if isinstance(item, dict) and str(item.get("evidence_id") or item.get("claim_id") or "").strip()
    }
    approved_claims = [
        item for item in list(content_plan.get("approved_claims") or []) if isinstance(item, dict)
    ]
    verified_by_requirement: dict[str, set[str]] = {}
    for row in requirement_coverage:
        if not isinstance(row, dict) or str(row.get("selected_support") or "").strip().lower() != "verified":
            continue
        requirement_ref = _descriptor_requirement_ref(row)
        if requirement_ref:
            verified_by_requirement[requirement_ref] = {
                str(value).strip()
                for value in list(row.get("supporting_evidence_ids") or [])
                if str(value).strip()
            }

    def _text_tokens(value: Any, *, minimum_length: int = 3) -> set[str]:
        return {
            token
            for token in re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).split()
            if len(token) >= minimum_length
        }

    requirement_namespace_tokens = {
        "required",
        "preferred",
        "optional",
        "skill",
        "skills",
        "language",
        "languages",
        "experience",
        "year",
        "years",
        "level",
        "requirement",
        "requirements",
        "instance",
        "support",
        "supports",
    }

    claim_entries: list[dict[str, Any]] = []
    for claim in approved_claims:
        evidence_id = str(claim.get("evidence_id") or claim.get("claim_id") or "").strip()
        claim_text = str(claim.get("claim") or "").strip()
        evidence_text = str((evidence_by_id.get(evidence_id) or {}).get("text") or "").strip()
        claim_entries.append(
            {
                "section": str(claim.get("target_section") or "summary").strip().lower(),
                "tokens": _text_tokens(f"{claim_text} {evidence_text}"),
                "support_tokens": _text_tokens(
                    " ".join(str(value) for value in list(claim.get("supports_requirements") or [])),
                    minimum_length=1,
                ) - requirement_namespace_tokens,
                "evidence_ids": [evidence_id] if evidence_id else [],
                "supported_requirement_ids": [
                    str(value).strip()
                    for value in list(claim.get("supports_requirements") or [])
                    if str(value).strip()
                ],
                "source_section": str(claim.get("source_section") or "").strip().lower(),
                "source_ref": str(claim.get("source_ref") or "").strip(),
                "canonical_source_id": str(claim.get("canonical_source_id") or "").strip(),
                "canonical_source_label": str(claim.get("canonical_source_label") or "").strip(),
            }
        )

    strict_source_claims = any(
        claim["canonical_source_id"] or claim["canonical_source_label"]
        for claim in claim_entries
    )

    def _identity(value: Any) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold())).strip()

    def _claim_identity_keys(claim: dict[str, Any]) -> set[str]:
        keys = {
            value
            for value in (
                claim.get("canonical_source_id"),
                claim.get("source_ref"),
                claim.get("canonical_source_label"),
            )
            if str(value or "").strip()
        }
        return {_identity(value) for value in keys if _identity(value)}

    def _item_identity_keys(section: str, item: dict[str, Any]) -> set[str]:
        values = [item.get("canonical_source_id"), item.get("source_ref"), item.get("evidence_id")]
        if section == "experience":
            values.extend((item.get("role"), item.get("company"), item.get("name")))
        elif section == "projects":
            values.append(item.get("name"))
        elif section == "education":
            values.extend((item.get("degree"), item.get("institution"), item.get("name")))
        elif section == "certifications":
            values.extend((item.get("name"), item.get("title"), item.get("issuer")))
        elif section == "languages":
            values.append(item.get("name"))
        else:
            values.extend((item.get("name"), item.get("title")))
        return {_identity(value) for value in values if _identity(value)}

    items: list[dict[str, Any]] = []
    sections = structured_cv.get("sections") if isinstance(structured_cv, dict) else None
    if not isinstance(sections, dict):
        for claim in claim_entries:
            canonical_key = f"{claim['section']}:{' '.join(sorted(claim['tokens']))}"
            items.append(
                {
                    "item_id": hashlib.sha256(canonical_key.encode("utf-8")).hexdigest(),
                    "section": claim["section"],
                    "canonical_item_key": canonical_key,
                    "evidence_ids": claim["evidence_ids"],
                    "supported_requirement_ids": claim["supported_requirement_ids"],
                    "requirement_priority": "primary" if claim["supported_requirement_ids"] else "none",
                    "protected": bool(claim["supported_requirement_ids"]),
                }
            )
        return {"schema_version": "render_item_provenance_v1", "items": items}

    def _claim_matches_item(claim: dict[str, Any], item_tokens: set[str]) -> bool:
        if not claim["tokens"] or len(item_tokens & claim["tokens"]) < 2:
            return False
        support_tokens = set(claim.get("support_tokens") or [])
        return not support_tokens or bool(item_tokens & support_tokens)

    for section in ("experience", "projects", "education", "certifications", "publications", "languages"):
        section_items = sections.get(section)
        if not isinstance(section_items, list):
            continue
        section_claims = [
            claim
            for claim in claim_entries
            if claim["section"] == section and claim["supported_requirement_ids"]
        ]
        section_matched_required_claims: set[int] = set()
        for candidate in section_items:
            if not isinstance(candidate, dict):
                continue
            candidate_tokens = _text_tokens(
                " ".join(str(value) for value in candidate.values()),
                minimum_length=1,
            )
            section_matched_required_claims.update(
                id(claim)
                    for claim in claim_entries
                    if claim["section"] == section
                    and claim["supported_requirement_ids"]
                    and _claim_matches_item(claim, candidate_tokens)
            )
        if len(section_items) == 1 and len(section_claims) == 1 and not section_matched_required_claims:
            section_matched_required_claims.add(id(section_claims[0]))
        for item in section_items:
            if not isinstance(item, dict):
                continue
            canonical_key = _canonical_render_item_key(section, item)
            item_tokens = _text_tokens(
                " ".join(str(value) for value in item.values()),
                minimum_length=1,
            )
            if strict_source_claims:
                item_identity_keys = _item_identity_keys(section, item)
                source_matches = [
                    claim
                    for claim in claim_entries
                    if claim["section"] == section
                    and item_identity_keys.intersection(_claim_identity_keys(claim))
                ]
                matched_source_ids = {
                    claim["canonical_source_id"] or claim["source_ref"] or claim["evidence_ids"][0]
                    for claim in source_matches
                }
                ambiguous = len(matched_source_ids) > 1
                matches = [] if ambiguous else source_matches
                attribution_status = (
                    "ambiguous"
                    if ambiguous
                    else "resolved"
                    if matches
                    else "unmatched"
                )
            else:
                matches = [
                    claim
                    for claim in claim_entries
                    if claim["section"] == section and _claim_matches_item(claim, item_tokens)
                ]
                if not matches:
                    if len(section_items) == 1 and len(section_claims) == 1:
                        matches = section_claims
                ambiguous = len(matches) > 1
                attribution_status = "ambiguous" if ambiguous else "resolved" if matches else "unmatched"
            unresolved_required = any(
                id(claim) not in section_matched_required_claims for claim in section_claims
            )
            supported_ids = sorted({value for match in matches for value in match["supported_requirement_ids"]})
            evidence_ids = sorted({value for match in matches for value in match["evidence_ids"]})
            if section == "languages" and not strict_source_claims:
                language_name = str(item.get("name") or "").strip().casefold()
                for requirement_ref in verified_by_requirement:
                    if language_name and language_name in requirement_ref.casefold():
                        supported_ids.append(requirement_ref)
                        evidence_ids.extend(sorted(verified_by_requirement[requirement_ref]))
            supported_ids = sorted(set(supported_ids))
            items.append(
                {
                    "item_id": hashlib.sha256(canonical_key.encode("utf-8")).hexdigest(),
                    "section": section,
                    "canonical_item_key": canonical_key,
                    "evidence_ids": sorted(set(evidence_ids)),
                    "supported_requirement_ids": supported_ids,
                    "requirement_priority": "primary" if supported_ids else "none",
                    "attribution_status": attribution_status,
                    "protected": (
                        ambiguous
                        or bool(supported_ids)
                        or unresolved_required
                        or (strict_source_claims and bool(section_claims) and attribution_status == "unmatched")
                    ),
                }
            )
    return {"schema_version": "render_item_provenance_v1", "items": items}


def _protected_numbers_dates(item: dict[str, Any]) -> list[str]:
    text = str(item.get("text") or item.get("name") or "")
    return list(dict.fromkeys(re.findall(r"\b(?:\d+(?:[.,]\d+)?|\d{4}|\d{1,2}/\d{4})\b", text)))


def merge_repaired_section(
    existing_cv: dict[str, Any],
    section_name: str,
    repaired_section_data: Any,
) -> dict[str, Any]:
    allowed = {"header", "summary", "experience", "projects", "education", "skills", "certifications", "publications", "languages"}
    section = str(section_name or "").strip().lower()
    if section not in allowed:
        raise ValueError(f"unknown CV section: {section_name}")
    merged = deepcopy(existing_cv)
    sections = merged.setdefault("sections", {})
    if not isinstance(sections, dict):
        raise ValueError("structured CV sections must be a mapping")
    sections[section] = deepcopy(repaired_section_data)
    return merged

_LIVE_TRACE_SCHEMA_VERSION = "stage_execution_trace_record_v1"
_LIVE_TRACE_SCHEMA_NAME = "fitcv_structured_cv_document"
_LIVE_TRACE_PROMPT_CONTRACT = "fitcv_structured_generation_prompt"
_LIVE_TRACE_FAMILY = "stage_execution_trace"
_LIVE_TRACE_STEP_ID = "cv_generation"
_LIVE_TRACE_DEBUG_ENV_KEYS = (
    "FITCV_LLM_DEBUG_LIVE",
    "FITCV_LLM_DEBUG_LIVE_DUMP_PATH",
)



def _empty_repair_attempt() -> RepairAttempt:
    return {
        "performed": False,
        "missing_sections": [],
        "failure_category": "none",
        "targeted_generation_attempted": False,
        "targeted_generation_succeeded": False,
        "full_regeneration_attempted": False,
        "full_regeneration_succeeded": False,
        "adjustment_attempted": False,
        "adjustment_succeeded": False,
        "adjustment_failed": False,
        "review_required": False,
        "adjustment_step": "none",
        "adjustment_targets": [],
        "adjustment_coverage": {},
        "word_count_target": 580,
        "word_count": 0,
    }



def _build_requirement_priorities(job: dict[str, Any]) -> list[dict[str, Any]]:
    priorities: list[dict[str, Any]] = []
    source_attested = source_attested_skill_mode(job)
    requirements = skill_requirement_tree(job)[1] if source_attested else list(job.get("required_skills") or [])
    for index, requirement in enumerate(requirements):
        priorities.append(
            {
                "requirement": requirement.source_wording if source_attested else str(requirement),
                **({"occurrence_id": requirement.occurrence_id} if source_attested else {}),
                "priority": "primary" if index < 2 else "secondary",
                "target_sections": ["experience", "skills"],
            }
        )
    return priorities


def _build_generation_ready_analysis(
    analysis_record: dict[str, Any],
    profile: dict[str, Any],
    job: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    allowed_claim_ids = [
        str(item.get("evidence_id") or item.get("claim_id") or "")
        for item in list(analysis_record.get("evidence_payload") or [])
        if str(item.get("evidence_id") or item.get("claim_id") or "")
    ]
    source_attested = source_attested_skill_mode(job)
    required_skills = [str(skill) for skill in list(job.get("required_skills") or []) if str(skill)]
    requirement_priorities = _build_requirement_priorities(job)
    hold_reason = str(
        (analysis_record.get("outcome_reason") or analysis_record.get("error") or {}).get("message") or ""
    ).strip()
    ready_for_generation = str(analysis_record.get("status") or "") == READY_FOR_GENERATION_STATUS
    unsupported_requirements_count = 0 if allowed_claim_ids else len(required_skills)
    selected_claim_ids = list(allowed_claim_ids)
    claim_support = {claim_id: [] for claim_id in selected_claim_ids}
    if source_attested:
        summaries, links, _ = generation_requirement_support(analysis_record, job, allowed_claim_ids)
        for occurrence_id, evidence_ids in links.items():
            for claim_id in evidence_ids:
                claim_support[claim_id].append(occurrence_id)
        supported_count = sum(row["state"] == "S" for row in summaries)
        unsupported_requirements_count = len(summaries) - supported_count
    else:
        supported_count = len(required_skills) if selected_claim_ids else 0
    return {
        "analysis_id": str(analysis_record.get("analysis_input_fingerprint") or extract_job_url(job) or "analysis"),
        "job_input": {
            "title": str(job.get("title") or job.get("job_title") or analysis_record.get("job_title") or ""),
            "company": str(job.get("company") or job.get("companyName") or ""),
        },
        "profile_input": {
            "candidate_name": resolved_candidate_profile_name(profile) or str(profile.get("name") or ""),
        },
        "required_sections": ["summary", "experience", "skills"],
        "generation_constraints": {
            "max_summary_lines": DEFAULT_MAX_SUMMARY_LINES,
        },
        "analysis_context": {
            "allowed_claim_ids": selected_claim_ids,
        },
        "requirement_priorities": requirement_priorities,
        "allowed_claim_evidence": [
            {
                "claim_id": claim_id,
                "evidence": claim_id,
                "supports_requirements": claim_support[claim_id] if source_attested else required_skills,
            }
            for claim_id in selected_claim_ids
        ],
        "pre_writing_decision": {
            "ready_for_generation": ready_for_generation,
            "hold_reasons": [] if ready_for_generation else [hold_reason or "Generation blocked by upstream hold."],
            "uncertainty_notes": [],
        },
        "readiness_diagnostics": {
            "supported_requirements_count": supported_count,
            "unsupported_requirements_count": unsupported_requirements_count,
            "weak_evidence_claim_ids": [],
            "selected_evidence_claim_ids": selected_claim_ids,
            "readiness_score": len(selected_claim_ids),
            "score_components": {
                "support_points": len(selected_claim_ids),
                "unsupported_requirement_penalty": unsupported_requirements_count,
                "weak_evidence_penalty": 0,
                "manual_review_penalty": 0,
            },
            "generation_ready_reason": (
                "Ready for generation from FitCV late-stage adapter."
                if ready_for_generation
                else "Blocked before generation by FitCV late-stage adapter."
            ),
        },
        "content_plan": build_cv_content_plan(analysis_record, job, config, profile),
    }

def _augmented_gap_summary_from_analysis(analysis_record: dict[str, Any], job: dict[str, Any] | None = None) -> dict[str, Any]:
    gap_summary = dict(analysis_record.get("gap_summary") or {})
    do_not_claim = [str(item) for item in list(analysis_record.get("do_not_claim") or []) if str(item)]
    requirement_coverage = [
        dict(item)
        for item in list(analysis_record.get("requirement_coverage") or [])
        if isinstance(item, dict)
    ]
    job = job or analysis_record.get("job_snapshot") or {}
    if source_attested_skill_mode(job):
        selected = [str(item.get("evidence_id") or item.get("claim_id") or "") for item in analysis_record.get("evidence_payload") or []]
        roots, _, root_of = generation_requirement_support(analysis_record, job, selected)
        requirement_coverage = [row for row in requirement_coverage
                                if str(row.get("occurrence_id") or row.get("source_requirement_id") or "") not in root_of]
        requirement_coverage.extend({**row, "selected_support": "verified" if row["state"] == "S" else "relevant_unverified"}
                                    for row in roots)
    section_confidence_hints = dict(analysis_record.get("section_confidence_hints") or {})
    if do_not_claim:
        gap_summary["do_not_claim"] = do_not_claim
    if requirement_coverage:
        gap_summary["requirement_coverage"] = requirement_coverage
    if section_confidence_hints:
        gap_summary["section_confidence_hints"] = section_confidence_hints
    return gap_summary




def _empty_cv_generation_trace(
    *,
    template_path: str | None,
    trace_id: str,
) -> dict[str, Any]:
    return {
        "trace_id": str(trace_id),
        "trace_schema_version": _LIVE_TRACE_SCHEMA_VERSION,
        "trace_contract_version": TRACE_CONTRACT_VERSION,
        "trace_family": _LIVE_TRACE_FAMILY,
        "step_id": _LIVE_TRACE_STEP_ID,
        "trace_status": "completed",
        "trace_metadata": {
            "prompt_contract": _LIVE_TRACE_PROMPT_CONTRACT,
            "template_path": str(template_path or ""),
            "response_schema_name": _LIVE_TRACE_SCHEMA_NAME,
        },
        "attempts": [],
        "input_summary": {
            "attempt_count": 0,
            "input_item_count": 0,
        },
        "output_summary": {
            "accepted_output_present": False,
            "final_status": "",
        },
        "validation_summary": {
            "initial_valid": None,
            "final_valid": None,
            "initial_missing_fields": [],
            "final_missing_fields": [],
            "initial_grounding_violation_count": 0,
            "final_grounding_violation_count": 0,
            "initial_skill_violation_count": 0,
            "final_skill_violation_count": 0,
        },
        "repair_summary": {
            "repair_attempted": False,
            "repair_attempt_count": 0,
            "repair_targets": [],
            "repair_reason": "",
            "local_repair_attempted": False,
            "local_repair_succeeded": False,
            "local_repair_failed": False,
            "provider_retry_attempted": False,
            "provider_retry_succeeded": False,
        },
        "efficiency_summary": {
            "schema_version": "accepted_cv_efficiency_v1",
            "status": "not_run",
            "elapsed_ms": None,
            "provider_call_count": 0,
            "token_usage": None,
            "token_usage_status": "not_run",
            "input_token_estimate": 0,
            "approved_input_token_estimate": 0,
            "regeneration_count": 0,
            "review_question_count": "not_applicable",
            "human_action_count": "not_applicable",
            "stage_timings": {
                key: {"value": None, "status": "unavailable", "owner": owner, "denominator": denominator}
                for key, owner, denominator in (
                    ("queue_wait_ms", "worker_boundary", "generation_attempts"),
                    ("analysis_ms", "analysis", "generation_attempts"),
                    ("retrieval_ms", "analysis", "retrieval_calls"),
                    ("content_planning_ms", "generation", "generation_attempts"),
                    ("provider_ms", "generation", "provider_calls"),
                    ("validation_ms", "generation", "validation_cycles"),
                    ("local_repair_ms", "generation", "repair_attempts"),
                    ("render_ms", "artifact_boundary", "render_calls"),
                    ("persistence_ms", "store_boundary", "persisted_artifacts"),
                )
            },
            "failure_causes": [],
            "savings": {
                "local_repair_attempted": False,
                "local_repair_succeeded": False,
                "local_repair_failed": False,
                "provider_retry_avoided": {"value": None, "status": "unavailable"},
                "tokens_avoided": {"value": None, "status": "unavailable"},
                "provider_latency_avoided": {"value": None, "status": "unavailable"},
                "proof_reuse": {"value": None, "status": "unavailable"},
                "provider_calls_avoided": {"value": None, "status": "unavailable"},
                "renders_avoided": {"value": None, "status": "unavailable"},
                "questions_avoided": {"value": None, "status": "unavailable"},
                "review_time_ms": {"value": None, "status": "unavailable"},
            },
        },
        "error_summary": None,
    }


def _update_efficiency_summary(
    trace_payload: dict[str, Any],
    *,
    input_metrics: dict[str, Any],
    started_at: float,
    status: str,
    review_question_count: int,
) -> None:
    attempts = [
        dict(item)
        for item in list(trace_payload.get("attempts") or [])
        if isinstance(item, dict)
    ]
    usage_blocks = []
    for attempt in attempts:
        evidence = attempt.get("llm_runtime_evidence")
        telemetry = evidence.get("telemetry") if isinstance(evidence, dict) else None
        usage = telemetry.get("usage") if isinstance(telemetry, dict) else None
        if isinstance(usage, dict) and usage:
            usage_blocks.append(dict(usage))
    summary = dict(trace_payload.get("efficiency_summary") or {})
    summary.update(
        {
            "schema_version": "accepted_cv_efficiency_v1",
            "status": "accepted" if status == ACCEPTED_STATUS else "not_accepted",
            "elapsed_ms": max(0, int((time.monotonic() - started_at) * 1000)),
            "provider_call_count": len(attempts),
            "token_usage": usage_blocks or None,
            "token_usage_status": "available" if usage_blocks else "not_run",
            "input_token_estimate": int(input_metrics.get("full_input_token_estimate") or 0),
            "approved_input_token_estimate": int(input_metrics.get("approved_input_token_estimate") or 0),
            "regeneration_count": max(len(attempts) - 1, 0),
            "review_question_count": int(review_question_count),
            "human_action_count": "not_applicable",
        }
    )
    stage_timings = dict(summary.get("stage_timings") or {})
    latency_values = []
    for attempt in attempts:
        evidence = attempt.get("llm_runtime_evidence")
        provenance = evidence.get("provenance") if isinstance(evidence, dict) else None
        latency = provenance.get("latency_ms") if isinstance(provenance, dict) else None
        if isinstance(latency, (int, float)) and latency >= 0:
            latency_values.append(int(latency))
    provider_stage = dict(stage_timings.get("provider_ms") or {})
    provider_stage.update({
        "value": sum(latency_values) if latency_values else None,
        "status": "measured" if latency_values else "unavailable",
    })
    stage_timings["provider_ms"] = provider_stage
    repair_summary = dict(trace_payload.get("repair_summary") or {})
    savings = dict(summary.get("savings") or {})
    repair_attempted = bool(repair_summary.get("repair_attempted"))
    repair_kind = str(repair_summary.get("repair_kind") or "").strip()
    inferred_local_repair_attempted = repair_attempted and repair_kind in {
        "deterministic_section_backfill",
        "candidate_name_placeholder",
    }
    local_repair_attempted = bool(
        repair_summary.get("local_repair_attempted", inferred_local_repair_attempted)
    )
    local_repair_succeeded = bool(
        repair_summary.get(
            "local_repair_succeeded",
            local_repair_attempted and status == ACCEPTED_STATUS,
        )
    )
    local_repair_failed = bool(
        repair_summary.get(
            "local_repair_failed",
            local_repair_attempted and status != ACCEPTED_STATUS,
        )
    )
    savings.update({
        "local_repair_attempted": local_repair_attempted,
        "local_repair_succeeded": local_repair_succeeded,
        "local_repair_failed": local_repair_failed,
    })
    summary["stage_timings"] = stage_timings
    summary["savings"] = savings
    trace_payload["efficiency_summary"] = summary

def _error_code_from_message(message: str) -> str | None:
    normalized = str(message or "")
    for token in normalized.replace(":", " ").split():
        if token.isdigit():
            return token
    return None


def _safe_failure_error(*, stage: str, code: str, detail: Any = None, exc_type: str | None = None) -> ErrorPayload:
    detail_text = str(detail or "")
    facts: dict[str, Any] = {
        "diagnostic_ref": hashlib.sha256(detail_text.encode("utf-8", errors="replace")).hexdigest()[:16],
        "detail_length": len(detail_text),
    }
    if exc_type:
        facts["exception_type"] = exc_type
    diagnostic = normalize_diagnostic(code=code, source="cv_generation", facts=facts)
    return {
        "stage": stage,
        "code": diagnostic["code"],
        "diagnostic_code": diagnostic["diagnostic_code"],
        "source": diagnostic["source"],
        "facts": cast(dict[str, Any], diagnostic["facts"]),
    }


def _safe_provider_diagnostics(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    safe: dict[str, Any] = {}
    for key in ("request_id", "payload_fingerprint"):
        item = value.get(key)
        if item is not None:
            safe[key] = str(item)[:128]
    status = value.get("status")
    if isinstance(status, int) and not isinstance(status, bool):
        safe["status"] = status
    return safe or None


def _update_live_trace_validation_cycle(
    trace_payload: dict[str, Any],
    *,
    validation_initial: ValidationSnapshot | None,
    validation_final: dict[str, Any] | None,
) -> None:
    if not isinstance(trace_payload.get("validation_summary"), dict):
        return
    validation_summary = dict(trace_payload["validation_summary"])
    if validation_initial is None:
        validation_summary["initial_valid"] = False
        validation_summary["initial_missing_fields"] = []
    else:
        validation_summary["initial_valid"] = bool(validation_initial["valid"])
        validation_summary["initial_missing_fields"] = list(validation_initial["missing_sections"])
    if isinstance(validation_final, dict):
        validation_summary["final_valid"] = bool(validation_final.get("valid"))
        validation_summary["final_missing_fields"] = list(validation_final.get("missing_sections") or [])
        validation_summary["violation_count"] = (
            len(list(validation_final.get("grounding_violations") or []))
            + len(list(validation_final.get("skill_violations") or []))
        )
        validation_summary["warning_count"] = len(list(validation_final.get("warnings") or []))
    trace_payload["validation_summary"] = validation_summary
    causes: list[str] = []
    if validation_summary.get("initial_missing_fields") or validation_summary.get("final_missing_fields"):
        causes.append("missing_sections")
    if validation_summary.get("initial_grounding_violation_count") or validation_summary.get("final_grounding_violation_count"):
        causes.append("unsupported_claims")
    if validation_summary.get("initial_skill_violation_count") or validation_summary.get("final_skill_violation_count"):
        causes.append("skill_constraints")
    if validation_summary.get("final_valid") is False and not causes:
        causes.append("validation_failed")
    efficiency = dict(trace_payload.get("efficiency_summary") or {})
    efficiency["failure_causes"] = sorted(set(causes))
    trace_payload["efficiency_summary"] = efficiency


def _coerce_fit_classification(value: Any) -> FitClassification | None:
    normalized = str(value or "").strip().lower()
    if normalized in {"strong", "stretch", "skip"}:
        return cast(FitClassification, normalized)
    return None


def _coerce_passthrough_status(value: Any) -> GenerationStatus:
    normalized = str(value or "").strip()
    if normalized in {
        BLOCKED_BY_RERANKER_STATUS,
        SKIPPED_FIT_GATE_STATUS,
        "analysis_failed",
        HANDOFF_CONTRACT_FAILED_STATUS,
    }:
        return cast(GenerationStatus, normalized)
    return GENERATION_FAILED_STATUS


def _coerce_error_payload(value: Any) -> ErrorPayload | None:
    if not isinstance(value, dict):
        return None
    stage = str(value.get("stage") or "").strip()
    code = str(value.get("code") or value.get("diagnostic_code") or "").strip()
    message = str(value.get("message") or "").strip()
    facts = value.get("facts")
    if not stage and not code:
        return None
    payload: ErrorPayload = {}
    if stage:
        payload["stage"] = stage
    if code:
        payload["code"] = code
        payload["diagnostic_code"] = code
    if isinstance(facts, dict):
        payload["facts"] = dict(facts)
    if message:
        payload["message"] = message
    return payload




def _is_candidate_name_placeholder_validation(validation: dict[str, Any]) -> bool:
    grounding_violations = list(validation.get("grounding_violations") or [])
    if not grounding_violations:
        return False
    return all("candidate-name placeholder" in str(item).lower() for item in grounding_violations)


def _should_repair_candidate_name_placeholder(
    validation: dict[str, Any],
    structured_cv: dict[str, Any] | None,
    profile: dict[str, Any] | None,
) -> bool:
    if validation.get("valid"):
        return False
    if not isinstance(structured_cv, dict):
        return False
    if not resolved_candidate_profile_name(profile):
        return False
    if list(validation.get("missing_sections") or []):
        return False
    if list(validation.get("skill_violations") or []):
        return False
    if list(validation.get("deterministic_grounding_violations") or []):
        return False
    if list(validation.get("semantic_grounding_violations") or []):
        return False
    if not _is_candidate_name_placeholder_validation(validation):
        return False
    sections = structured_cv.get("sections")
    if not isinstance(sections, dict):
        return False
    header = sections.get("header")
    if not isinstance(header, dict):
        return False
    return bool(is_candidate_name_placeholder(header.get("name")))


def _should_retry_missing_sections(validation: dict[str, Any]) -> bool:
    missing_sections = list(validation.get("missing_sections") or [])
    if not missing_sections:
        return False
    return all(not validation.get(field) for field in _REPAIRABLE_VALIDATION_FIELDS)

def _shallow_section_repair_targets(structured_cv: dict[str, Any] | None) -> list[str]:
    if not isinstance(structured_cv, dict):
        return []
    sections = structured_cv.get("sections")
    if not isinstance(sections, dict):
        return []
    composition_plan = structured_cv.get("composition_plan")
    if isinstance(composition_plan, dict):
        selected_records = composition_plan.get("records_selected_for_render")
        if not isinstance(selected_records, dict):
            selected_records = {}

        def _canonical_has_prose(section_key: str, item: dict[str, Any]) -> bool:
            source_keys = ("experience", "experiences") if section_key == "experience" else ("projects",)
            canonical_rows = next(
                (
                    list(selected_records.get(k) or [])
                    for k in source_keys
                    if isinstance(selected_records.get(k), list)
                ),
                None,
            )
            if not canonical_rows:
                return False
            item_id = str(
                item.get("canonical_record_id") or item.get("record_id") or item.get("id") or ""
            ).strip().casefold()
            matched_rows = [
                row
                for row in canonical_rows
                if isinstance(row, dict)
                and item_id
                and str(row.get("canonical_record_id") or row.get("record_id") or row.get("id") or "").strip().casefold() == item_id
            ]
            candidates = matched_rows if matched_rows else [row for row in canonical_rows if isinstance(row, dict)]
            return any(
                (prose := _project_section_record_prose(row, section_key=section_key))["overview"] is not None
                or bool(prose["bullets"])
                for row in candidates
            )

        targets: list[str] = []
        for section_key in ("experience", "projects"):
            rows = list(sections.get(section_key) or [])
            if not rows:
                continue
            for item in rows:
                if not isinstance(item, dict):
                    continue
                has_bullets = bool([str(b).strip() for b in list(item.get("bullets") or []) if str(b).strip()])
                has_overview = _clean_prose_text(item.get("overview")) is not None
                if not has_bullets and not has_overview and _canonical_has_prose(section_key, item):
                    targets.append(section_key)
                    break
        return targets

    targets = []
    experience_rows = list(sections.get("experience") or [])
    if experience_rows and any(
        isinstance(item, dict)
        and _clean_prose_text(item.get("overview")) is None
        and not [str(b).strip() for b in list(item.get("bullets") or []) if str(b).strip()]
        for item in experience_rows
    ):
        targets.append("experience")
    project_rows = list(sections.get("projects") or [])
    if project_rows and any(
        isinstance(item, dict)
        and str(item.get("context") or "").strip()
        and _clean_prose_text(item.get("overview")) is None
        and not [str(b).strip() for b in list(item.get("bullets") or []) if str(b).strip()]
        for item in project_rows
    ):
        targets.append("projects")
    return targets


def _generation_format_defect_category(validation: Mapping[str, Any]) -> str | None:
    if list(validation.get("missing_sections") or []):
        return "missing_mandatory_section"
    blocking_issues = [str(item).lower() for item in list(validation.get("markdown_quality_blocking_issues") or [])]
    if blocking_issues:
        if any("heading" in item or "schema" in item for item in blocking_issues):
            return "invalid_heading_or_schema"
        return "malformed_section"
    if any("length" in str(item).lower() or "budget" in str(item).lower() for item in list(validation.get("warnings") or [])):
        return "length_or_budget_violation"
    if list(validation.get("missing_required_fields") or []):
        return "missing_required_field"
    if not validation.get("valid") and not (
        list(validation.get("grounding_violations") or [])
        or list(validation.get("skill_violations") or [])
    ):
        return "other_deterministic_format_defect"
    return None


def _classify_repair_failure(
    validation: Mapping[str, Any],
    repair_targets: list[str],
) -> str:
    if bool(validation.get("valid")):
        return "none"
    if list(validation.get("markdown_quality_review_flags") or []):
        return "uncertainty"
    if _generation_format_defect_category(validation):
        return "deterministic"
    if repair_targets and (
        list(validation.get("grounding_violations") or [])
        or list(validation.get("skill_violations") or [])
    ):
        return "isolated_semantic"
    return "global_inconsistency"


def _build_validation_grounding_payload(
    analysis_record: dict[str, Any],
    job: dict[str, Any],
    evidence_payload: list[dict[str, Any]],
    evidence_used: list[dict[str, Any]],
) -> AnalysisGroundingPayload:
    return {
        "evidence_payload": list(evidence_payload),
        "evidence_used": list(evidence_used),
        "evidence_selection_summary": dict(analysis_record.get("evidence_selection_summary") or {}),
        "analysis_input_summary": build_analysis_input_summary(job),
        "requirement_coverage": list(analysis_record.get("requirement_coverage") or []),
    }


def _build_validation_snapshot(validation: Mapping[str, Any] | None) -> ValidationSnapshot | None:
    if validation is None:
        return None
    return {
        "valid": bool(validation.get("valid")),
        "missing_sections": list(validation.get("missing_sections") or []),
        "grounding_violations": list(validation.get("grounding_violations") or []),
        "deterministic_grounding_violations": list(validation.get("deterministic_grounding_violations") or []),
        "semantic_grounding_violations": list(validation.get("semantic_grounding_violations") or []),
        "skill_violations": list(validation.get("skill_violations") or []),
        "warnings": list(validation.get("warnings") or []),
        "support_source_summary": dict(validation.get("support_source_summary") or {}),
        "markdown_quality_blocking_issues": list(validation.get("markdown_quality_blocking_issues") or []),
        "markdown_quality_review_flags": list(validation.get("markdown_quality_review_flags") or []),
    }

def _run_generation_validations(
    markdown: str,
    *,
    profile: dict[str, Any],
    config: dict[str, Any],
    structured_cv: dict[str, Any] | None,
    analysis_grounding: AnalysisGroundingPayload,
) -> dict[str, Any]:
    try:
        return dict(
            run_all_validations(
                markdown,
                profile=profile,
                config=config,
                structured_cv=structured_cv,
                analysis_grounding=analysis_grounding,
            )
        )
    except Exception:
        return {
            "valid": False,
            "validation_execution_failed": True,
            "diagnostic_code": "validation_execution_failed",
        }

def _determine_repair_targets(validation: dict[str, Any], structured_cv: dict[str, Any] | None) -> list[str]:
    repair_targets: list[str] = []
    if not validation["valid"] and _should_retry_missing_sections(validation):
        repair_targets = list(validation.get("missing_sections") or [])
    if repair_targets:
        return repair_targets
    if not validation.get("valid"):
        failing_section = _first_failing_section_key(validation)
        if failing_section:
            return [failing_section]
    return _shallow_section_repair_targets(structured_cv)

def _normalize_missing_section_keys(missing_sections: list[str] | None) -> list[str]:
    keys: list[str] = []
    for raw in list(missing_sections or []):
        value = str(raw).strip().lower()
        if not value:
            continue
        if value in {"skills", "experience", "projects", "education", "languages", "certifications"}:
            keys.append(value)
    return list(dict.fromkeys(keys))

_REPAIR_ARMS = frozenset({"provider_first", "local_first"})


def _coerce_repair_arm(value: Any) -> str:
    normalized = str(value or "local_first").strip().lower()
    return normalized if normalized in _REPAIR_ARMS else "local_first"


def _backfill_required_sections_from_profile(
    *,
    structured_cv: dict[str, Any] | None,
    profile: dict[str, Any],
    missing_sections: list[str] | None,
    selected_evidence_ids: list[str] | None = None,
    selection_present: bool | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    if not isinstance(structured_cv, dict):
        return structured_cv, []
    repair_keys = _normalize_missing_section_keys(missing_sections)
    if not repair_keys:
        return structured_cv, []

    repaired = deepcopy(structured_cv)
    sections = repaired.setdefault("sections", {})
    if not isinstance(sections, dict):
        return structured_cv, []

    repaired_keys: list[str] = []
    selection_is_present = (
        bool(selection_present)
        if selection_present is not None
        else selected_evidence_ids is not None
    )
    selection_state = (
        "EXPLICIT_NONEMPTY_SELECTION"
        if selection_is_present and selected_evidence_ids
        else "EXPLICIT_EMPTY_SELECTION"
        if selection_is_present
        else "LEGACY_UNAVAILABLE"
    )
    selected_ids = {
        str(item).strip()
        for item in list(selected_evidence_ids or [])
        if str(item).strip()
    }

    def selected_id_matches(candidate_id: Any, parent_id: str = "", *, allow_legacy_parent_prefix: bool = False) -> bool:
        normalized = str(candidate_id or "").strip()
        if not normalized:
            return False
        if normalized in selected_ids:
            return True
        if not allow_legacy_parent_prefix or not parent_id:
            return False
        return any(selected_id.startswith(f"ev_{parent_id}_") for selected_id in selected_ids)

    def selected_nested_evidence(entry: dict[str, Any]) -> list[dict[str, Any]]:
        nested = [item for item in list(entry.get("evidence") or []) if isinstance(item, dict)]
        if selection_state == "LEGACY_UNAVAILABLE":
            return nested
        if not nested:
            return []
        parent_id = str(entry.get("id") or "").strip()
        if parent_id in selected_ids:
            return nested
        return [
            item
            for item in nested
            if selected_id_matches(item.get("id"))
        ]

    def is_selected_profile_entry(entry: dict[str, Any]) -> bool:
        if selection_state == "LEGACY_UNAVAILABLE":
            return True
        if not selected_ids:
            return False
        nested = list(entry.get("evidence") or [])
        if nested:
            return bool(selected_nested_evidence(entry))
        evidence_refs = {
            str(item).strip()
            for item in list(entry.get("evidence_refs") or [])
            if str(item).strip()
        }
        if evidence_refs:
            return any(selected_id_matches(evidence_ref) for evidence_ref in evidence_refs)
        parent_id = str(entry.get("id") or "").strip()
        return selected_id_matches(parent_id, parent_id, allow_legacy_parent_prefix=True)

    def is_selected_plain_skill(value: Any) -> bool:
        if selection_state == "LEGACY_UNAVAILABLE":
            return True
        skill_name = str(value or "").strip().casefold()
        if not skill_name:
            return False
        for evidence in list(profile.get("_projected_evidence_pool") or []):
            if not isinstance(evidence, dict):
                continue
            evidence_skills = {
                str(item).strip().casefold()
                for item in list(evidence.get("skills") or [])
                if str(item).strip()
            }
            if skill_name in evidence_skills and selected_id_matches(evidence.get("evidence_id")):
                return True
        return False

    def is_selected_plain_language(value: Any) -> bool:
        return selection_state == "LEGACY_UNAVAILABLE"

    composition_plan = structured_cv.get("composition_plan")
    selected_render_records = (
        composition_plan.get("records_selected_for_render")
        if isinstance(composition_plan, dict) and isinstance(composition_plan.get("records_selected_for_render"), dict)
        else {}
    )

    if "skills" in repair_keys and not (
        "skills" in selected_render_records and not selected_render_records.get("skills")
    ):
        source_skills = (
            list(selected_render_records.get("skills") or [])
            if "skills" in selected_render_records
            else list(profile.get("skills") or [])
        )
        profile_skills: list[str] = []
        for item in source_skills:
            if isinstance(item, dict):
                if "skills" not in selected_render_records and not is_selected_profile_entry(item):
                    continue
                value = str(item.get("name") or "").strip()
            else:
                if "skills" not in selected_render_records and not is_selected_plain_skill(item):
                    continue
                value = str(item).strip()
            if value:
                profile_skills.append(value)
        unique_skills = list(dict.fromkeys(profile_skills))[:12]
        if unique_skills:
            groups = {label: [] for label in ("Business / Domain Knowledge", "Programming", "Tools")}
            for skill in unique_skills:
                groups[_resolve_mycvs_skill_category(skill, "", {})].append(skill)
            sections["skills"] = {"groups": [{"label": label, "items": items} for label, items in groups.items() if items]}
            repaired_keys.append("skills")

    if "experience" in repair_keys and not (
        "experience" in selected_render_records and not selected_render_records.get("experience")
    ):
        existing_experience = list(sections.get("experience") or [])
        if not existing_experience:
            fallback_experience: list[dict[str, Any]] = []
            if "experience" in selected_render_records:
                eligible_experiences = [
                    exp for exp in list(selected_render_records.get("experience") or [])
                    if isinstance(exp, dict)
                ]
            else:
                eligible_experiences = [
                    exp
                    for exp in list(profile.get("experiences") or [])
                    if isinstance(exp, dict) and is_selected_profile_entry(exp)
                ]
            for exp in eligible_experiences[:3]:
                if not isinstance(exp, dict):
                    continue
                bullet_cap = int(exp.get("_bullet_budget")) if isinstance(exp.get("_bullet_budget"), int) and exp.get("_bullet_budget") >= 0 else 2
                nested_evidence = selected_nested_evidence(exp)
                if nested_evidence:
                    bullet_texts = [
                        str(item.get("text") or item.get("title") or "").strip()
                        for item in nested_evidence
                        if str(item.get("text") or item.get("title") or "").strip()
                    ][:bullet_cap]
                else:
                    bullet_texts = [
                        (
                            str(item.get("text") or "").strip()
                            if isinstance(item, dict)
                            else str(item).strip()
                        )
                        for item in list(exp.get("bullets") or [])
                        if (
                            str(item.get("text") or "").strip()
                            if isinstance(item, dict)
                            else str(item).strip()
                        )
                    ][:bullet_cap]
                has_experience_metadata = any(
                    str(exp.get(key) or "").strip()
                    for key in ("role", "company", "start", "end", "location")
                )
                if not bullet_texts and not has_experience_metadata:
                    continue
                fallback_experience.append(
                    {
                        "role": str(exp.get("role") or "").strip(),
                        "company": str(exp.get("company") or "").strip(),
                        "start": exp.get("start"),
                        "end": exp.get("end"),
                        "location": str(exp.get("location") or "").strip() or None,
                        "bullets": bullet_texts,
                    }
                )
            if fallback_experience:
                sections["experience"] = fallback_experience
                repaired_keys.append("experience")

    if "projects" in repair_keys and not (
        "projects" in selected_render_records and not selected_render_records.get("projects")
    ):
        existing_projects = list(sections.get("projects") or [])
        if not existing_projects:
            fallback_projects: list[dict[str, Any]] = []
            if "projects" in selected_render_records:
                eligible_projects = [
                    project
                    for project in list(selected_render_records.get("projects") or [])
                    if isinstance(project, dict)
                ]
            else:
                eligible_projects = [
                    project
                    for project in list(profile.get("projects") or [])
                    if isinstance(project, dict) and is_selected_profile_entry(project)
                ]
            for project in eligible_projects[:3]:
                if not isinstance(project, dict):
                    continue
                bullet_cap = int(project.get("_bullet_budget")) if isinstance(project.get("_bullet_budget"), int) and project.get("_bullet_budget") >= 0 else 2
                nested_evidence = selected_nested_evidence(project)
                if nested_evidence:
                    bullets = [
                        str(item.get("text") or item.get("title") or "").strip()
                        for item in nested_evidence
                        if str(item.get("text") or item.get("title") or "").strip()
                    ][:bullet_cap]
                else:
                    bullets = [
                        str(item).strip()
                        for item in list(project.get("highlights") or project.get("bullets") or [])
                        if str(item).strip()
                    ][:bullet_cap]
                if not bullets:
                    continue
                fallback_projects.append(
                    {
                        "name": str(project.get("name") or "").strip(),
                        "context": str(project.get("context") or project.get("period") or "").strip() or None,
                        "bullets": bullets,
                    }
                )
            if fallback_projects:
                sections["projects"] = fallback_projects
                repaired_keys.append("projects")

    if "education" in repair_keys:
        existing_education = list(sections.get("education") or [])
        if not existing_education:
            fallback_education = []
            eligible_education = [
                edu
                for edu in list(profile.get("education") or [])
                if isinstance(edu, dict) and is_selected_profile_entry(edu)
            ]
            for edu in eligible_education[:2]:
                if not isinstance(edu, dict):
                    continue
                fallback_education.append(
                    {
                        "degree": str(edu.get("degree") or "").strip(),
                        "institution": str(edu.get("institution") or "").strip(),
                        "field": str(edu.get("field") or "").strip() or None,
                        "start": edu.get("start"),
                        "end": edu.get("end"),
                    }
                )
            if fallback_education:
                sections["education"] = fallback_education
                repaired_keys.append("education")

    if "languages" in repair_keys:
        existing_languages = list(sections.get("languages") or [])
        if not existing_languages:
            fallback_languages = []
            eligible_languages = []
            for lang in list(profile.get("languages") or []):
                if isinstance(lang, dict):
                    if not is_selected_profile_entry(lang):
                        continue
                elif not is_selected_plain_language(lang):
                    continue
                eligible_languages.append(lang)
            for lang in eligible_languages[:5]:
                if isinstance(lang, dict):
                    name = str(lang.get("name") or "").strip()
                    level = _resolve_mycvs_language_level(lang)
                else:
                    name = str(lang).strip()
                    level = None
                if not name:
                    continue
                fallback_languages.append({"name": name, "level": level})
            if fallback_languages:
                sections["languages"] = fallback_languages
                repaired_keys.append("languages")

    return repaired, repaired_keys

def _run_repair_cycle(
    *,
    structured_cv: dict[str, Any] | None,
    markdown: str,
    validation: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    analysis_grounding: AnalysisGroundingPayload,
    retry_executor: Callable[[list[str]], tuple[dict[str, Any] | None, str, dict[str, Any], dict[str, Any] | None]],
    runtime_provenance: dict[str, Any] | None,
    repair_arm: str | None = None,
    adjust_executor: Callable[[], tuple[dict[str, Any] | None, str, dict[str, Any], dict[str, Any] | None]] | None = None,
    artifact_capture: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> tuple[dict[str, Any] | None, str, dict[str, Any], RepairAttempt, dict[str, Any] | None]:
    repair_attempt = _empty_repair_attempt()
    repair_arm = _coerce_repair_arm(repair_arm or config.get("cv_generation_repair_arm"))
    if not validation["valid"] and _should_repair_candidate_name_placeholder(validation, structured_cv, profile):
        repair_attempt = _build_candidate_name_repair_attempt()
        repair_attempt["local_repair_attempted"] = True
        structured_cv, markdown = _repair_candidate_name_placeholder(structured_cv or {}, profile, config)
        validation = _run_generation_validations(
            markdown,
            profile=profile,
            config=config,
            structured_cv=structured_cv,
            analysis_grounding=analysis_grounding,
        )
        repair_attempt["local_repair_succeeded"] = bool(validation.get("valid"))
        repair_attempt["local_repair_failed"] = not repair_attempt["local_repair_succeeded"]
        if artifact_capture is not None:
            artifact_capture({"attempt_kind": "repair", "markdown": markdown, "validation": validation, "structured_cv": structured_cv})

    if (
        validation.get("valid")
        and list(validation.get("markdown_quality_review_flags") or [])
        and adjust_executor is not None
    ):
        repair_attempt["adjustment_attempted"] = True
        repair_attempt["reason"] = "adjust_quality"
        try:
            adjusted_cv, adjusted_markdown, adjusted_validation, adjusted_provenance = adjust_executor()
        except Exception as exc:
            repair_attempt["performed"] = True
            repair_attempt["adjustment_failed"] = True
            repair_attempt["adjustment_error"] = str(exc)
            return structured_cv, markdown, validation, repair_attempt, runtime_provenance
        if isinstance(adjusted_cv, dict) and adjusted_markdown:
            if artifact_capture is not None:
                artifact_capture({"attempt_kind": "repair", "markdown": adjusted_markdown, "validation": adjusted_validation, "structured_cv": adjusted_cv})
            if adjusted_validation.get("valid"):
                structured_cv, markdown, validation = adjusted_cv, adjusted_markdown, adjusted_validation
                if adjusted_provenance is not None:
                    runtime_provenance = adjusted_provenance
            else:
                repair_attempt["adjustment_failed"] = True
                repair_attempt["adjustment_error"] = "adjusted draft failed hard validation"
        else:
            repair_attempt["adjustment_failed"] = True
            repair_attempt["adjustment_error"] = "adjusted draft was incomplete"
        repair_attempt["performed"] = True
        repair_attempt["adjustment_succeeded"] = bool(
            adjusted_validation.get("valid")
            and not list(adjusted_validation.get("markdown_quality_review_flags") or [])
        )

    selection_summary = (
        (analysis_grounding.get("evidence_selection_summary") or {})
        if isinstance(analysis_grounding, dict)
        else {}
    )
    selection_present = isinstance(selection_summary, dict) and "selected_evidence_ids" in selection_summary
    selected_evidence_ids = (
        list(selection_summary.get("selected_evidence_ids") or [])
        if selection_present
        else None
    )
    repair_targets = _determine_repair_targets(validation, structured_cv)
    adjustment_targets = ["ats_terminology", "achievements_impact", "clarity", "word_count"]
    word_count = len(re.findall(r"\b\w+\b", markdown or ""))
    repair_attempt["adjustment_targets"] = adjustment_targets
    repair_attempt["word_count"] = word_count
    repair_attempt["word_count_target"] = 580
    repair_attempt["adjustment_coverage"] = {
        "ats_terminology": bool(repair_targets or validation.get("valid")),
        "achievements_impact": bool(repair_targets or validation.get("valid")),
        "clarity": bool(repair_targets or validation.get("valid")),
        "word_count": word_count > 0,
    }
    if repair_targets or not validation.get("valid"):
        repair_attempt["adjustment_step"] = "adjust"
    failure_category = _classify_repair_failure(validation, repair_targets)
    repair_attempt["failure_category"] = failure_category
    if failure_category == "uncertainty":
        repair_attempt.update(
            {
                "reason": "review_required_uncertainty",
                "review_required": True,
            }
        )
        return structured_cv, markdown, validation, repair_attempt, runtime_provenance
    if repair_targets:
        if repair_arm == "local_first" and _generation_format_defect_category(validation) == "missing_mandatory_section":
            repaired_cv, repaired_keys = _backfill_required_sections_from_profile(
                structured_cv=structured_cv,
                profile=profile,
                missing_sections=list(validation.get("missing_sections") or []),
                selected_evidence_ids=selected_evidence_ids,
                selection_present=selection_present,
            )
            if repaired_keys:
                repair_attempt["local_repair_attempted"] = True
                repaired_markdown = render_cv_markdown(repaired_cv or {}, config)
                repaired_validation = _run_generation_validations(
                    repaired_markdown,
                    profile=profile,
                    config=config,
                    structured_cv=repaired_cv,
                    analysis_grounding=analysis_grounding,
                )
                structured_cv = repaired_cv
                markdown = repaired_markdown
                if artifact_capture is not None:
                    artifact_capture({"attempt_kind": "repair", "markdown": repaired_markdown, "validation": repaired_validation, "structured_cv": repaired_cv})
                if repaired_validation.get("valid"):
                    repair_attempt.update(
                        {
                            "performed": True,
                            "missing_sections": repaired_keys,
                            "reason": "deterministic_section_backfill",
                            "local_repair_succeeded": True,
                        }
                    )
                    return (
                        repaired_cv,
                        repaired_markdown,
                        repaired_validation,
                        repair_attempt,
                        runtime_provenance,
                    )
                repair_attempt["local_repair_failed"] = True
        previous_repair_attempt = repair_attempt
        repair_attempt = _build_repair_attempt(repair_targets)
        for field in (
            "local_repair_attempted",
            "local_repair_succeeded",
            "local_repair_failed",
            "failure_category",
        ):
            if previous_repair_attempt.get(field):
                repair_attempt[field] = True
        repair_attempt["reason"] = (
            "provider_retry" if failure_category == "deterministic" else "targeted_generation"
        )
        repair_attempt["targeted_generation_attempted"] = True
        repair_attempt["provider_retry_attempted"] = True
        try:
            repaired_cv, repaired_markdown, validation, retry_provenance = retry_executor(repair_targets)
        except Exception as exc:
            if not markdown.strip():
                setattr(exc, "repair_attempt", repair_attempt)
                raise
            repair_attempt["reason"] = "provider_retry_failed_preserved_previous"
            evidence = getattr(exc, "llm_runtime_evidence", {})
            failure = evidence.get("failure") if isinstance(evidence, dict) else None
            if isinstance(failure, dict):
                repair_attempt["failure_code"] = str(failure.get("code") or "provider_retry_failed")
                diagnostics = _safe_provider_diagnostics(failure.get("provider_diagnostics"))
                if diagnostics:
                    repair_attempt["provider_diagnostics"] = diagnostics
            return structured_cv, markdown, validation, repair_attempt, runtime_provenance
        if isinstance(structured_cv, dict) and isinstance(repaired_cv, dict):
            for section_name in repair_targets:
                section_key = str(section_name).strip().lower()
                repaired_sections = repaired_cv.get("sections")
                if isinstance(repaired_sections, dict) and section_key in repaired_sections:
                    replacement = repaired_sections[section_key]
                    existing_sections = structured_cv.get("sections") if isinstance(structured_cv, dict) else {}
                    existing_value = existing_sections.get(section_key) if isinstance(existing_sections, dict) else None
                    if not replacement and existing_value:
                        continue
                    structured_cv = merge_repaired_section(
                        structured_cv,
                        section_key,
                        replacement,
                    )
            markdown = render_cv_markdown(structured_cv, config)
            validation = _run_generation_validations(
                markdown,
                profile=profile,
                config=config,
                structured_cv=structured_cv,
                analysis_grounding=analysis_grounding,
            )
            if artifact_capture is not None:
                artifact_capture({"attempt_kind": "merge", "markdown": markdown, "validation": validation, "structured_cv": structured_cv})
        else:
            structured_cv, markdown = repaired_cv, repaired_markdown
        if retry_provenance is not None:
            runtime_provenance = retry_provenance
        repair_attempt["failure_category"] = _classify_repair_failure(
            validation,
            _determine_repair_targets(validation, structured_cv),
        )
        repair_attempt["provider_retry_succeeded"] = bool(validation.get("valid"))
        repair_attempt["targeted_generation_succeeded"] = bool(validation.get("valid"))
        if repair_attempt["failure_category"] == "uncertainty":
            repair_attempt.update(
                {
                    "reason": "review_required_uncertainty",
                    "review_required": True,
                }
            )
            return structured_cv, markdown, validation, repair_attempt, runtime_provenance

    if repair_arm == "local_first" and not validation.get("valid") and not repair_attempt.get("local_repair_attempted"):
        structured_cv, repaired_keys = _backfill_required_sections_from_profile(
            structured_cv=structured_cv,
            profile=profile,
            missing_sections=list(validation.get("missing_sections") or []),
            selected_evidence_ids=selected_evidence_ids,
            selection_present=selection_present,
        )
        if repaired_keys:
            repair_attempt["local_repair_attempted"] = True
            markdown = render_cv_markdown(structured_cv or {}, config)
            validation = _run_generation_validations(
                markdown,
                profile=profile,
                config=config,
                structured_cv=structured_cv,
                analysis_grounding=analysis_grounding,
            )
            if artifact_capture is not None:
                artifact_capture({"attempt_kind": "repair", "markdown": markdown, "validation": validation, "structured_cv": structured_cv})
            if validation.get("valid"):
                repair_attempt.update(
                    {
                        "performed": True,
                        "missing_sections": repaired_keys,
                        "reason": "deterministic_section_backfill",
                        "local_repair_succeeded": True,
                    }
                )
            else:
                repair_attempt["local_repair_failed"] = True

    if not validation.get("valid") and not repair_attempt.get("review_required"):
        repair_attempt["full_regeneration_attempted"] = True
        repair_attempt["reason"] = "full_regeneration"
        previous_structured_cv = structured_cv
        previous_markdown = markdown
        previous_validation = validation
        try:
            regenerated_cv, regenerated_markdown, _regenerated_validation, regenerated_provenance = retry_executor([])
        except Exception as exc:
            if not markdown.strip():
                setattr(exc, "repair_attempt", repair_attempt)
                raise
            repair_attempt["reason"] = "regeneration_failed_preserved_previous"
            evidence = getattr(exc, "llm_runtime_evidence", {})
            failure = evidence.get("failure") if isinstance(evidence, dict) else None
            if isinstance(failure, dict):
                repair_attempt["failure_code"] = str(failure.get("code") or "regeneration_failed")
                diagnostics = _safe_provider_diagnostics(failure.get("provider_diagnostics"))
                if diagnostics:
                    repair_attempt["provider_diagnostics"] = diagnostics
            return structured_cv, markdown, validation, repair_attempt, runtime_provenance
        candidate_validation = _run_generation_validations(
            regenerated_markdown,
            profile=profile,
            config=config,
            structured_cv=regenerated_cv,
            analysis_grounding=analysis_grounding,
        )
        if candidate_validation.get("valid"):
            structured_cv, markdown, validation = regenerated_cv, regenerated_markdown, candidate_validation
            if regenerated_provenance is not None:
                runtime_provenance = regenerated_provenance
        else:
            structured_cv, markdown, validation = previous_structured_cv, previous_markdown, previous_validation
        repair_attempt["failure_category"] = _classify_repair_failure(
            validation,
            _determine_repair_targets(validation, structured_cv),
        )
        if repair_attempt["failure_category"] == "uncertainty":
            repair_attempt.update(
                {
                    "reason": "review_required_uncertainty",
                    "review_required": True,
                }
            )
        repair_attempt["full_regeneration_succeeded"] = bool(validation.get("valid"))

    return structured_cv, markdown, validation, repair_attempt, runtime_provenance

def _execute_generation_attempt(
    generator: Callable[[list[str] | None], Any],
    *,
    profile: dict[str, Any],
    config: dict[str, Any],
    analysis_grounding: AnalysisGroundingPayload,
    repair_missing_sections: list[str] | None = None,
    artifact_capture: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    attempt_id: str | None = None,
    attempt_number: int | None = None,
    attempt_kind: str | None = None,
) -> tuple[dict[str, Any] | None, str, dict[str, Any], dict[str, Any] | None]:
    generated_cv = generator(repair_missing_sections)
    structured_cv, markdown, runtime_provenance = _unwrap_generated_cv(generated_cv)
    captured_artifact = None
    if artifact_capture is not None:
        captured_artifact = artifact_capture(
            {
                "attempt_id": attempt_id,
                "attempt_number": attempt_number,
                "attempt_kind": attempt_kind,
                "markdown": markdown,
                "structured_cv": structured_cv,
                "artifact_status": "unavailable" if not markdown else None,
            }
        )
    try:
        validation = _run_generation_validations(
            markdown,
            profile=profile,
            config=config,
            structured_cv=structured_cv,
            analysis_grounding=analysis_grounding,
        )
    except Exception:
        if artifact_capture is not None and captured_artifact is not None:
            artifact_capture(
                {
                    "attempt_id": captured_artifact.get("attempt_id"),
                    "attempt_number": captured_artifact.get("attempt_number"),
                    "attempt_kind": captured_artifact.get("attempt_kind"),
                    "artifact_path": captured_artifact.get("artifact_path"),
                    "content_checksum": captured_artifact.get("content_checksum"),
                    "markdown": markdown,
                    "artifact_status": "failed",
                    "diagnostics": [{"code": "validation_execution_failed"}],
                    "validation": {"valid": False, "status": "failed"},
                }
            )
        raise
    return structured_cv, markdown, validation, runtime_provenance

def _build_fallback_provider_generator(
    *,
    job: dict[str, Any],
    evidence_payload: list[dict[str, Any]],
    gap_summary: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    fit: str,
    evidence_selection_summary: dict[str, Any],
    content_plan: dict[str, Any],
    ranking_cv_handoff: dict[str, Any] | None = None,
    authorized_profile: dict[str, Any] | None = None,
    provider_output_capture: Callable[[dict[str, Any]], None] | None = None,
) -> Callable[[list[str] | None], Any]:
    provider_profile = {
        key: value
        for key, value in profile.items()
        if key not in {"candidate_profile_id", "revision"}
    }
    if authorized_profile is None:
        approved_ids = content_plan.get("approved_evidence_ids")
        authorized_profile = (
            deepcopy(profile)
            if isinstance(approved_ids, list) and not approved_ids
            else project_authorized_profile(profile, evidence_payload, preserve_canonical=bool(content_plan))
        )

    def _call(repair_missing_sections: list[str] | None) -> Any:
        return generate_cv(
            job,
            evidence_payload,
            gap_summary,
            provider_profile,
            config,
            fit_classification=fit,
            evidence_selection_summary=evidence_selection_summary,
            repair_missing_sections=repair_missing_sections,
            content_plan=content_plan,
            target_sections=repair_missing_sections,
            authorized_profile=authorized_profile,
            ranking_cv_handoff=ranking_cv_handoff,
            provider_output_capture=provider_output_capture,
        )

    return _call

def _build_fallback_retry_executor(
    *,
    fallback_provider_generator: Callable[[list[str] | None], Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    analysis_grounding: AnalysisGroundingPayload,
) -> Callable[[list[str]], tuple[dict[str, Any] | None, str, dict[str, Any], dict[str, Any] | None]]:
    def _retry(
        repair_targets: list[str],
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any], dict[str, Any] | None]:
        return _execute_generation_attempt(
            fallback_provider_generator,
            profile=profile,
            config=config,
            analysis_grounding=analysis_grounding,
            repair_missing_sections=repair_targets,
        )

    return _retry


def _build_repair_attempt(missing_sections: list[str] | None = None) -> RepairAttempt:
    return {
        "performed": bool(missing_sections),
        "missing_sections": list(missing_sections or []),
    }


def _build_candidate_name_repair_attempt() -> RepairAttempt:
    return {
        "performed": True,
        "missing_sections": [],
        "reason": "candidate_name_placeholder",
    }


def _repair_candidate_name_placeholder(
    structured_cv: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    repaired_structured_cv = deepcopy(structured_cv)
    sections = repaired_structured_cv.setdefault("sections", {})
    header = sections.setdefault("header", {})
    header["name"] = resolved_candidate_profile_name(profile)
    repaired_markdown = render_cv_markdown(repaired_structured_cv, config)
    return repaired_structured_cv, repaired_markdown


def _unwrap_generated_cv(
    generated_cv: Any,
) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    if isinstance(generated_cv, dict):
        markdown = str(generated_cv.get("markdown") or "")
        structured_cv = generated_cv.get("structured_cv")
        runtime_evidence = generated_cv.get("llm_runtime_evidence")
        return (
            dict(structured_cv) if isinstance(structured_cv, dict) else None,
            markdown,
            dict(runtime_evidence) if isinstance(runtime_evidence, dict) else None,
        )
    return None, str(generated_cv), None



_CV_GENERATION_FINGERPRINT_SCHEMA_VERSION = "cv_generation_input_fingerprint_v4"
_CV_GENERATION_RESULT_CONTRACT_VERSION = "cv_generation_result_v2"
_MYCVS_PRESENTATION_CONTRACT_VERSION = "mycvs_v1_presentation_v2"
_MYCVS_COMPOSITION_CONTRACT_VERSION = "mycvs_v1_composition_v2"
_MYCVS_NORMALIZATION_CONTRACT_VERSION = "mycvs_v1_normalization_v2"
_CV_PROVIDER_OUTPUT_SCHEMA = "fitcv_structured_cv_document_v1"


def _cv_writer_contract_fingerprints(config: dict[str, Any]) -> dict[str, str]:
    prompt_id = get_cv_generation_structured_prompt_id(config)
    try:
        prompt_path = Path(get_prompt_definition(prompt_id).template_path)
        prompt_fingerprint = hashlib.sha256(prompt_path.read_bytes()).hexdigest()
    except (OSError, KeyError, TypeError):
        prompt_fingerprint = ""
    schema = _canonical_live_structured_cv_response_schema(config, writer_only=True)
    schema_seed = json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return {
        "prompt_id": prompt_id,
        "writer_prompt_fingerprint": prompt_fingerprint,
        "writer_schema_fingerprint": hashlib.sha256(schema_seed.encode("utf-8")).hexdigest(),
    }

def prepare_cv_generation_fingerprint_contract(config: dict[str, Any]) -> dict[str, Any]:
    """Snapshot run-level writer, template, validation and routing inputs once."""
    from fitcv.cv_workflow.runtime import cv_workflow_contract_fingerprints

    template_path = Path(_resolve_template_path(config))
    try:
        template_fingerprint = hashlib.sha256(template_path.read_bytes()).hexdigest()
    except OSError:
        template_fingerprint = ""
    writer_contract = _cv_writer_contract_fingerprints(config)
    routing = resolve_cv_generation_routing_snapshot(
        config,
        default_model=get_cv_generation_model(config),
    )
    section_policy = resolve_mycvs_v1_policy(config)
    validation_config = ((config.get("cv") or {}).get("validation") or {})
    validation_policy_version = str(
        validation_config.get("policy_version")
        or config.get("validation_policy_version")
        or "cv_validation_policy_v1"
    )
    return {
        "schema_version": _CV_GENERATION_FINGERPRINT_SCHEMA_VERSION,
        "generation_contract_version": _CV_GENERATION_RESULT_CONTRACT_VERSION,
        "presentation_contract_version": _MYCVS_PRESENTATION_CONTRACT_VERSION,
        "composition_contract_version": _MYCVS_COMPOSITION_CONTRACT_VERSION,
        "normalization_contract_version": _MYCVS_NORMALIZATION_CONTRACT_VERSION,
        "diagnostic_schema_version": CV_DIAGNOSTIC_SCHEMA_VERSION,
        "validation_policy_version": validation_policy_version,
        "section_policy_version": str(section_policy.get("version") or ""),
        "skill_provenance_version": SKILL_PROVENANCE_VERSION,
        **writer_contract,
        "workflow_contract_fingerprints": cv_workflow_contract_fingerprints(config),
        "prompt_version": get_cv_generation_prompt_version(config),
        "template_path": str(template_path),
        "template_fingerprint": template_fingerprint,
        "enabled_sections": sorted(_get_enabled_section_names(config)),
        "acceptance_policy": get_cv_acceptance_policy(config),
        "validation_policy": {
            "required_sections": sorted(str(item) for item in list(config.get("required_cv_sections") or [])),
            "cv_validation": dict(((config.get("cv") or {}).get("validation") or {})),
            "content_rules": dict(((config.get("cv") or {}).get("content_rules") or {})),
        },
        "route_contract": {
            "provider": str(routing.get("provider") or ""),
            "model": str(routing.get("model") or ""),
            "base_url": str(routing.get("base_url") or ""),
            "wire_api": str(routing.get("wire_api") or ""),
        },
    }


def build_cv_generation_input_fingerprint(
    analysis_record: dict[str, Any],
    config: dict[str, Any],
    *,
    prepared_contract: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(analysis_record, dict) or not isinstance(config, dict):
        raise TypeError("analysis_record and config must be mappings")
    contract = prepared_contract if prepared_contract is not None else prepare_cv_generation_fingerprint_contract(config)
    payload = {
        **contract,
        "analysis_input_fingerprint": str(analysis_record.get("analysis_input_fingerprint") or ""),
        "resolved_language": _resolve_cv_language(dict(analysis_record.get("job_snapshot") or {}), config),
        "content_plan": dict(analysis_record.get("content_plan") or {}),
        "uncertainties": [item for item in list(analysis_record.get("uncertainties") or []) if isinstance(item, dict)],
        "fit_classification": str(analysis_record.get("fit_classification") or ""),
    }
    seed = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return {
        "fingerprint": hashlib.sha256(seed.encode("utf-8")).hexdigest(),
        "payload": payload,
    }


def _extract_failed_rule_ids(validation: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(validation, dict):
        return []
    rule_ids: list[str] = []
    for key in (
        "grounding_violations",
        "deterministic_grounding_violations",
        "semantic_grounding_violations",
        "skill_violations",
        "markdown_quality_blocking_issues",
    ):
        for item in list(validation.get(key) or []):
            if isinstance(item, dict):
                rule_id = str(item.get("rule_id") or item.get("code") or "").strip()
                if rule_id:
                    rule_ids.append(rule_id)
            elif isinstance(item, str) and item.strip():
                rule_ids.append(item.strip())
    return sorted(set(rule_ids))


def _first_failing_section_key(validation: Mapping[str, Any] | None) -> str | None:
    if not isinstance(validation, dict):
        return None
    missing_sections = [
        str(item).strip()
        for item in list(validation.get("missing_sections") or [])
        if str(item).strip()
    ]
    return missing_sections[0] if missing_sections else None


def normalize_review_required_reason_code(
    *,
    status: str,
    error: ErrorPayload | None,
    validation_initial: Mapping[str, Any] | None = None,
) -> ReviewRequiredReasonCode | None:
    if status == "persistence_failed":
        return ReviewRequiredReasonCode.PERSISTENCE_FAILED
    if status == VALIDATION_FAILED_STATUS:
        return ReviewRequiredReasonCode.POST_VALIDATION_FAILED
    if status != "review_required":
        return None
    error = error or {}
    raw_code = str(error.get("diagnostic_code") or error.get("code") or "").strip().lower().replace("-", "_")
    facts = error.get("facts") if isinstance(error.get("facts"), dict) else {}
    if raw_code:
        typed_map = {
            "provider_timeout": ReviewRequiredReasonCode.TIMEOUT,
            "timeout": ReviewRequiredReasonCode.TIMEOUT,
            "provider_error": ReviewRequiredReasonCode.PROVIDER_ERROR,
            "provider_response_unusable": ReviewRequiredReasonCode.PROVIDER_RESPONSE_UNUSABLE,
            "empty_output": ReviewRequiredReasonCode.EMPTY_OUTPUT,
            "template_violation": ReviewRequiredReasonCode.TEMPLATE_CONTRACT_VIOLATION,
            "markdown_structure_violation": ReviewRequiredReasonCode.MARKDOWN_STRUCTURE_VIOLATION,
            "invalid_section_order": ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED,
            "unsupported_skill_claim": ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED,
            "skill_projection_mismatch": ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED,
            "validation_failed": ReviewRequiredReasonCode.POST_VALIDATION_FAILED,
            "unsupported_requirement_gap": ReviewRequiredReasonCode.UNSUPPORTED_REQUIREMENT_GAP,
            "estimated_length_exceeded": ReviewRequiredReasonCode.QUALITY_GATE_FAILED,
            "page_fit_failed": ReviewRequiredReasonCode.FINAL_ARTIFACT_ACCEPTANCE_FAILED,
            "pdf_render_failed": ReviewRequiredReasonCode.FINAL_ARTIFACT_ACCEPTANCE_FAILED,
            "persistence_failed": ReviewRequiredReasonCode.PERSISTENCE_FAILED,
            "cv_persistence_failed": ReviewRequiredReasonCode.PERSISTENCE_FAILED,
        }
        mapped = typed_map.get(raw_code)
        if mapped is not None:
            return mapped
        fact_reason = str(facts.get("review_required_reason_code") or facts.get("reason_code") or "").strip()
        if fact_reason:
            try:
                return ReviewRequiredReasonCode(fact_reason)
            except ValueError:
                pass
        # A typed but unknown code is intentionally not reclassified from display text.
        return ReviewRequiredReasonCode.MANUAL_REVIEW_OTHER
    stage = str(error.get("stage") or "").strip().lower()
    message = str(error.get("message") or "").strip().lower()
    if stage == "final_artifact_acceptance":
        return ReviewRequiredReasonCode.FINAL_ARTIFACT_ACCEPTANCE_FAILED
    if stage in {"provider", "provider_error", "generation"}:
        return ReviewRequiredReasonCode.PROVIDER_ERROR
    if "timeout" in message:
        return ReviewRequiredReasonCode.TIMEOUT
    if stage in {"markdown", "markdown_quality", "markdown_quality_review"}:
        return ReviewRequiredReasonCode.MARKDOWN_STRUCTURE_VIOLATION
    if stage in {"policy", "policy_acceptance"}:
        if "ratio" in message:
            return ReviewRequiredReasonCode.POLICY_REQUIRED_RATIO_FAIL
        if "missing" in message:
            return ReviewRequiredReasonCode.POLICY_MISSING_REQUIRED_FAIL
        return ReviewRequiredReasonCode.POLICY_ACCEPTANCE_FAIL
    if stage in {"validation", "post_validation"}:
        return ReviewRequiredReasonCode.POST_VALIDATION_FAILED
    if stage == "review_gate":
        if "unsupported requirement" in message:
            return ReviewRequiredReasonCode.UNSUPPORTED_REQUIREMENT_GAP
        if "low confidence" in message:
            return ReviewRequiredReasonCode.LOW_CONFIDENCE_SECTIONS
        if "quality" in message:
            return ReviewRequiredReasonCode.QUALITY_GATE_FAILED
        if _extract_failed_rule_ids(validation_initial) or _first_failing_section_key(validation_initial):
            return ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED
        return ReviewRequiredReasonCode.REVIEW_GATE_MANUAL_REQUIRED
    if stage in {"template", "schema"}:
        return ReviewRequiredReasonCode.TEMPLATE_CONTRACT_VIOLATION
    if stage == "empty_output":
        return ReviewRequiredReasonCode.EMPTY_OUTPUT
    return ReviewRequiredReasonCode.MANUAL_REVIEW_OTHER


def build_validation_evidence_fingerprint(
    *,
    status: str,
    validation: Mapping[str, Any] | None,
    error: ErrorPayload | None,
) -> str:
    snapshot = dict(validation or {})
    payload = {
        "schema_version": "validation_evidence_fingerprint_v1",
        "status": str(status or ""),
        "missing_sections": list(snapshot.get("missing_sections") or []),
        "failed_rule_ids": _extract_failed_rule_ids(snapshot),
        "first_failing_section_key": _first_failing_section_key(snapshot),
        "markdown_quality_blocking_issues": list(snapshot.get("markdown_quality_blocking_issues") or []),
        "markdown_quality_review_flags": list(snapshot.get("markdown_quality_review_flags") or []),
        "reason_stage": str((error or {}).get("stage") or ""),
        "reason_code": str((error or {}).get("diagnostic_code") or (error or {}).get("code") or ""),
        "reason_facts": dict((error or {}).get("facts") or {}) if isinstance((error or {}).get("facts"), dict) else {},
        "reason_message": str((error or {}).get("message") or ""),
    }
    seed = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def hitl_review_reason_for_case(
    analysis_record: dict[str, Any] | None,
    generation_result: dict[str, Any] | None,
    validation_snapshot: Mapping[str, Any] | None = None,
) -> str | None:
    if not isinstance(analysis_record, dict) or not isinstance(generation_result, dict):
        return None
    if str(generation_result.get("status") or "").strip().lower() != ACCEPTED_STATUS:
        return None
    section_hints = analysis_record.get("section_confidence_hints")
    if isinstance(section_hints, dict):
        low_sections = sorted(
            str(section).strip()
            for section, hint in section_hints.items()
            if str(hint or "").strip().lower() in {"low", "very_low", "none", "unsupported"}
        )
        if low_sections:
            return f"Low confidence sections: {', '.join(low_sections)}"
    if list(analysis_record.get("do_not_claim") or []):
        unsupported = sorted(
            {
                str(item.get("requirement") or "").strip()
                for item in list(analysis_record.get("requirement_coverage") or [])
                if isinstance(item, dict)
                and str(item.get("support_strength") or "").strip().lower()
                in {"unsupported", "weak", "insufficient"}
                and str(item.get("requirement") or "").strip()
            }
        )
        if unsupported:
            return (
                "Unsupported requirements require review: "
                + ", ".join(unsupported[:6])
                + ". Review the generated CV output against these requirements and decide approve as-is, regenerate once, or reject."
            )
    review_flags = list((validation_snapshot or {}).get("markdown_quality_review_flags") or [])
    if review_flags:
        return "Markdown quality requires review: " + str(review_flags[0])
    blocking_issues = list((validation_snapshot or {}).get("markdown_quality_blocking_issues") or [])
    if blocking_issues:
        return "Markdown quality issue detected: " + str(blocking_issues[0])
    return None


def check_cv_acceptance_policy(
    *,
    fit_classification: str | None,
    gap_summary: dict[str, Any] | None,
    policy: dict[str, Any],
) -> tuple[bool, str | None, str]:
    fit = str(fit_classification or "").strip().lower()
    if fit not in {"strong", "stretch"}:
        return True, None, "policy_not_applicable_fit"
    required_match = dict(policy.get("required_match") or {})
    min_ratio_by_fit = dict(required_match.get("min_ratio_by_fit") or {})
    max_missing_by_fit = dict(required_match.get("max_missing_by_fit") or {})
    force_review_fits = {
        str(item).strip().lower()
        for item in list(policy.get("force_review_when_any_required_missing_for_fits") or [])
        if str(item).strip()
    }
    gap = dict(gap_summary or {})
    matched_required = len(list(gap.get("matched") or []))
    missing_required = len(list(gap.get("missing") or []))
    matchable_required = int(gap.get("matchable_required_count") or (matched_required + missing_required))
    required_ratio = float(matched_required / matchable_required) if matchable_required > 0 else 0.0
    if fit in force_review_fits and missing_required > 0:
        return False, ReviewRequiredReasonCode.POLICY_MISSING_REQUIRED_FAIL.value, "Required gaps require review."
    if required_ratio < float(min_ratio_by_fit.get(fit, 0.0)):
        return False, ReviewRequiredReasonCode.POLICY_REQUIRED_RATIO_FAIL.value, "Required match ratio requires review."
    if missing_required > int(max_missing_by_fit.get(fit, 10_000)):
        return False, ReviewRequiredReasonCode.POLICY_MISSING_REQUIRED_FAIL.value, "Too many required gaps require review."
    return True, None, "policy_pass"


def _review_required_reason(
    analysis_record: dict[str, Any],
    result: CvGenerationResult,
    config: dict[str, Any],
) -> tuple[str, str] | None:
    section_hints = analysis_record.get("section_confidence_hints")
    if isinstance(section_hints, dict):
        low_sections = sorted(
            str(section).strip()
            for section, hint in section_hints.items()
            if str(hint or "").strip().lower() in {"low", "very_low", "none", "unsupported"}
        )
        if low_sections:
            return ReviewRequiredReasonCode.LOW_CONFIDENCE_SECTIONS.value, f"Low confidence sections: {', '.join(low_sections)}"
    do_not_claim = [str(item).strip() for item in list(analysis_record.get("do_not_claim") or []) if str(item).strip()]
    if do_not_claim:
        unsupported = sorted({
            str(item.get("requirement") or "").strip()
            for item in list(analysis_record.get("requirement_coverage") or [])
            if isinstance(item, dict)
            and str(item.get("support_strength") or "").strip().lower() in {"unsupported", "weak", "insufficient"}
            and str(item.get("requirement") or "").strip()
        })
        if unsupported:
            return (
                ReviewRequiredReasonCode.UNSUPPORTED_REQUIREMENT_GAP.value,
                "Unsupported requirements require review: " + ", ".join(unsupported[:6]),
            )
    validation = dict(result.get("validation") or result.get("validation_initial") or {})
    review_flags = [str(item).strip() for item in list(validation.get("markdown_quality_review_flags") or []) if str(item).strip()]
    if review_flags:
        return ReviewRequiredReasonCode.MARKDOWN_STRUCTURE_VIOLATION.value, "Markdown quality requires review: " + review_flags[0]
    policy_pass, reason_code, note = check_cv_acceptance_policy(
        fit_classification=result.get("fit_classification"),
        gap_summary=result.get("gap_summary"),
        policy=get_cv_acceptance_policy(config),
    )
    if not policy_pass and reason_code:
        return reason_code, note
    return None


def _finalize_generation_result(
    result: CvGenerationResult,
    *,
    analysis_record: dict[str, Any],
    config: dict[str, Any],
    fingerprint_result: dict[str, Any],
    reuse_status: str,
    reuse_reason_code: str,
    trace_id: str,
    profile: dict[str, Any],
    artifact_dir: str | Path | None = None,
    reused_cv_version_id: str | None = None,
    artifact_capture: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> CvGenerationResult:
    finalized = deepcopy(result)
    ranking_cv_handoff = analysis_record.get("ranking_cv_handoff")
    if isinstance(ranking_cv_handoff, dict):
        for field in ("structured_cv_initial", "structured_cv_final"):
            structured_cv = finalized.get(field)
            if isinstance(structured_cv, dict):
                structured_cv = deepcopy(structured_cv)
                structured_cv["ranking_cv_handoff"] = deepcopy(ranking_cv_handoff)
                finalized[field] = structured_cv
        structured_cv_final = finalized.get("structured_cv_final")
        if isinstance(structured_cv_final, dict):
            finalized["markdown_final"] = render_cv_markdown(structured_cv_final, config)
            job = dict(analysis_record.get("job_snapshot") or {})
            evidence_payload = [
                item for item in list(analysis_record.get("evidence_payload") or [])
                if isinstance(item, dict)
            ]
            evidence_used = [
                item for item in list(analysis_record.get("evidence_used") or [])
                if isinstance(item, dict)
            ]
            finalized["validation"] = _run_generation_validations(
                finalized["markdown_final"],
                profile=profile,
                config=config,
                structured_cv=structured_cv_final,
                analysis_grounding=_build_validation_grounding_payload(
                    analysis_record,
                    job,
                    evidence_payload,
                    evidence_used,
                ),
            )
            if artifact_capture is not None:
                artifact_capture({"attempt_kind": "merge", "markdown": finalized["markdown_final"], "validation": finalized["validation"], "structured_cv": structured_cv_final})
    markdown = finalized.get("markdown_final")
    validation = finalized.get("validation")
    if isinstance(markdown, str) and markdown and isinstance(validation, dict):
        feedback = {
            key: validation[key]
            for key in (
                "warnings", "missing_sections", "grounding_violations",
                "deterministic_grounding_violations", "semantic_grounding_violations",
                "skill_violations", "markdown_quality_blocking_issues",
                "markdown_quality_review_flags",
            )
            if validation.get(key) not in (None, "", [])
        }
        if feedback:
            feedback = {"quality_status": finalized.get("status"), **feedback}
            try:
                annotation = json.dumps(feedback, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                annotation = html.escape(annotation, quote=False).replace("--", "&#45;&#45;")
                finalized["markdown_final"] = f"{markdown.rstrip()}\n\n<!-- CV validation: {annotation} -->\n"
            except (TypeError, ValueError):
                pass
    finalized = _apply_final_artifact_contract(
        finalized,
        analysis_record=analysis_record,
        profile=profile,
        config=config,
        artifact_dir=artifact_dir,
        artifact_capture=artifact_capture,
    )
    if reuse_status == "reused_exact_match" and finalized.get("status") == PDF_FAILED_STATUS:
        finalized["status"] = GENERATION_FAILED_STATUS
        error = finalized.get("error")
        if isinstance(error, dict):
            error["code"] = "render_failed"
            error["stage"] = "render"
    finalized["result_contract_version"] = _CV_GENERATION_RESULT_CONTRACT_VERSION
    finalized["raw_job_fingerprint"] = str(analysis_record.get("raw_job_fingerprint") or "")
    finalized["analysis_input_fingerprint"] = str(analysis_record.get("analysis_input_fingerprint") or "")
    finalized["cv_generation_input_fingerprint"] = str(fingerprint_result["fingerprint"])
    finalized["cv_generation_input_components"] = dict(fingerprint_result["payload"])
    finalized["cv_generation_reuse_status"] = reuse_status
    finalized["reuse_decision"] = build_reuse_decision(
        decision=reuse_status,
        reason_code=reuse_reason_code,
        fingerprint=str(fingerprint_result["fingerprint"]),
        source_artifact_type="cv_generation",
    )
    finalized["reused_cv_version_id"] = reused_cv_version_id
    finalized["trace_id"] = str(trace_id)
    if isinstance(finalized.get("cv_generation_trace"), dict):
        finalized["cv_generation_trace"] = {
            **dict(finalized["cv_generation_trace"]),
            "trace_id": str(trace_id),
        }
    status = str(finalized.get("status") or "")
    if status == ACCEPTED_STATUS:
        review_reason = _review_required_reason(analysis_record, finalized, config)
        if review_reason is not None:
            reason_code, message = review_reason
            finalized["review_required_reason_code"] = reason_code
            finalized["status"] = REVIEW_REQUIRED_STATUS
            status = REVIEW_REQUIRED_STATUS
            warnings = list(finalized.get("quality_warnings") or [])
            warnings.append(message)
            finalized["quality_warnings"] = sorted(set(warnings))
    reason = finalized.get("outcome_reason") or finalized.get("error")
    validation_snapshot = finalized.get("validation") or finalized.get("validation_initial")
    if not finalized.get("review_required_reason_code"):
        normalized_reason_code = normalize_review_required_reason_code(
            status=status,
            error=reason,
            validation_initial=validation_snapshot,
        )
        finalized["review_required_reason_code"] = (
            normalized_reason_code.value if normalized_reason_code is not None else None
        )
    finalized["validation_evidence_fingerprint"] = build_validation_evidence_fingerprint(
        status=status,
        validation=validation_snapshot,
        error=reason,
    )
    if "quality_warnings" not in finalized:
        validation_warnings = list((validation_snapshot or {}).get("warnings") or [])
        finalized["quality_warnings"] = sorted({str(item).strip() for item in validation_warnings if str(item).strip()})
    error = finalized.get("error")
    if isinstance(error, dict) and not error.get("code"):
        error["code"] = status or str(error.get("stage") or "failure")
    return finalized


def _native_final_artifact_enabled(config: dict[str, Any]) -> bool:
    return bool(
        ((config.get("cv") or {}).get("final_artifact_acceptance") or {}).get("enabled")
    )


def _render_acceptance_matches_final_content(
    structured_cv: dict[str, Any],
    markdown: str,
    config: dict[str, Any],
    render_acceptance: dict[str, Any] | None,
) -> bool:
    return bool(
        isinstance(render_acceptance, dict)
        and render_acceptance.get("presentation_contract_version") == _MYCVS_PRESENTATION_CONTRACT_VERSION
        and render_proof_matches(
            render_acceptance,
            content_sha256=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
            template_sha256=_template_sha256(config),
            render_config_fingerprint=_render_config_fingerprint(config),
        )
    )

def _apply_final_artifact_contract(
    result: CvGenerationResult,
    *,
    analysis_record: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    artifact_dir: str | Path | None = None,
    artifact_capture: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> CvGenerationResult:
    finalized = cast(CvGenerationResult, deepcopy(result))
    structured_cv = finalized.get("structured_cv_final")
    markdown = finalized.get("markdown_final")
    content_valid = bool(finalized.get("validation", {}).get("valid")) if isinstance(finalized.get("validation"), dict) else False
    if not isinstance(structured_cv, dict) or not isinstance(markdown, str) or not markdown:
        finalized["content_acceptance"] = content_valid
        finalized["final_artifact_acceptance"] = {"status": "not_applicable"}
        finalized["trim_attempt_count"] = 0
        return finalized
    content_plan = analysis_record.get("content_plan") or finalized.get("content_plan")
    render_structured_cv = _render_payload_with_content_plan(structured_cv, content_plan)
    evidence_payload = [item for item in list(analysis_record.get("evidence_payload") or []) if isinstance(item, dict)]
    requirement_coverage = [item for item in list(analysis_record.get("requirement_coverage") or []) if isinstance(item, dict)]
    provenance = build_render_item_provenance_v1(
        content_plan=dict(analysis_record.get("content_plan") or finalized.get("content_plan") or {}),
        evidence_payload=evidence_payload,
        requirement_coverage=requirement_coverage,
        structured_cv=structured_cv,
    )
    finalized["render_item_provenance"] = provenance
    finalized["content_acceptance"] = content_valid
    finalized["trim_attempt_count"] = 0
    if not _native_final_artifact_enabled(config):
        finalized["final_artifact_acceptance"] = {"status": "not_required", "content_valid": content_valid}
        return finalized

    def _capture_render_artifact(
        render_result: dict[str, Any] | None,
        validation_snapshot: dict[str, Any] | None,
        *,
        markdown_artifact: dict[str, Any] | None = None,
        attempt_kind: str | None = None,
    ) -> None:
        if artifact_capture is None or not isinstance(render_result, dict):
            return
        source = markdown_artifact or getattr(artifact_capture, "last_markdown_artifact", None) or {}
        source_id = str(source.get("artifact_id") or "").strip() or None
        source_checksum = str(source.get("content_checksum") or "").strip() or None
        render_status = str(render_result.get("render_status") or "").strip().lower()
        pdf_path = str(render_result.get("artifact_pdf_path") or "").strip() or None
        if pdf_path and Path(pdf_path).is_file():
            artifact_status = "produced" if render_status in {"pass", "rendered"} and str(render_result.get("page_fit_status") or "") == "pass" else "invalid"
        else:
            artifact_status = "unavailable" if render_status in {"render_unavailable", "unavailable"} else "failed"
        render_metadata = dict(render_result)
        render_metadata["source_markdown_artifact_id"] = source_id
        render_metadata["source_markdown_checksum"] = source_checksum
        artifact_capture({
            "artifact_type": "pdf",
            "artifact_id": None,
            "attempt_id": source.get("attempt_id"),
            "attempt_number": source.get("attempt_number"),
            "attempt_kind": attempt_kind or source.get("attempt_kind") or "regeneration",
            "parent_artifact_id": source_id,
            "source_markdown_artifact_id": source_id,
            "source_markdown_checksum": source_checksum,
            "artifact_status": artifact_status,
            "artifact_path": pdf_path,
            "content_checksum": render_result.get("artifact_checksum"),
            "validation": validation_snapshot,
            "render": render_metadata,
            "diagnostics": [render_result.get("diagnostic_code")] if render_result.get("diagnostic_code") else [],
        })

    render_acceptance = finalized.get("render_acceptance")
    render_error: Exception | None = None
    if not isinstance(render_acceptance, dict) or not _render_acceptance_matches_final_content(
        structured_cv,
        markdown,
        config,
        render_acceptance,
    ):
        try:
            render_acceptance = render_cv_native_acceptance(
                render_structured_cv,
                config,
                output_dir=artifact_dir,
                artifact_name=f"render-{uuid.uuid4().hex}",
            )
            render_acceptance["presentation_contract_version"] = _MYCVS_PRESENTATION_CONTRACT_VERSION
        except Exception as exc:
            render_error = exc
            render_acceptance = {
                "render_status": "render_failed",
                "renderer_status": "render_failed",
                "page_fit_status": "unresolved",
                "error_code": "pdf_render_failed",
                "error_message": str(exc),
            }
    initial_markdown_artifact = getattr(artifact_capture, "last_markdown_artifact", None) if artifact_capture is not None else None
    _capture_render_artifact(
        render_acceptance,
        finalized.get("validation"),
        markdown_artifact=initial_markdown_artifact,
        attempt_kind=str((initial_markdown_artifact or {}).get("attempt_kind") or "regeneration"),
    )
    content_checksum = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    final_ok = final_artifact_acceptance_passes(
        content_valid=content_valid,
        render_acceptance=render_acceptance,
        content_checksum=content_checksum,
        artifact_bytes=_render_artifact_bytes(render_acceptance),
        expected_renderer_identity=build_render_proof_identity(structured_cv, config),
    )
    max_pages = int((((config.get("cv") or {}).get("validation") or {}).get("max_pages") or 1))
    measured_overflow = (
        str((render_acceptance or {}).get("renderer_status") or (render_acceptance or {}).get("render_status") or "").strip().lower() in {"pass", "rendered"}
        and int((render_acceptance or {}).get("page_count") or 0) > max_pages
    )
    if not final_ok and content_valid and measured_overflow:
        before_support = render_item_requirement_support(structured_cv, provenance)
        trim_plan = content_plan
        current_cv = structured_cv
        current_pages = int((render_acceptance or {}).get("page_count") or 0)
        trim_count = 0
        for _ in range(6):
            trimmed_result = trim_structured_cv_for_page_fit(
                current_cv,
                provenance,
                content_plan=trim_plan if isinstance(trim_plan, dict) and trim_plan.get("schema_version") == "cv_content_plan_v1" else None,
            )
            trimmed = trimmed_result[0] if isinstance(trimmed_result, tuple) else trimmed_result
            if trimmed == current_cv:
                break
            trimmed_markdown = render_cv_markdown(trimmed, config)
            trimmed_artifact = None
            if artifact_capture is not None:
                trimmed_artifact = artifact_capture(
                    {
                        "attempt_kind": "trim",
                        "markdown": trimmed_markdown,
                        "structured_cv": trimmed,
                    }
                )
            grounding = _build_validation_grounding_payload(
                analysis_record,
                dict(analysis_record.get("job_snapshot") or {}),
                evidence_payload,
                list(analysis_record.get("evidence_used") or []),
            )
            trimmed_validation = _run_generation_validations(
                trimmed_markdown,
                profile=profile,
                config=config,
                structured_cv=trimmed,
                analysis_grounding=grounding,
            )
            if artifact_capture is not None and trimmed_artifact is not None:
                artifact_capture(
                    {
                        "attempt_id": trimmed_artifact.get("attempt_id"),
                        "attempt_number": trimmed_artifact.get("attempt_number"),
                        "attempt_kind": "trim",
                        "artifact_path": trimmed_artifact.get("artifact_path"),
                        "content_checksum": trimmed_artifact.get("content_checksum"),
                        "markdown": trimmed_markdown,
                        "artifact_status": "failed" if trimmed_validation.get("validation_execution_failed") else None,
                        "validation": trimmed_validation,
                    }
                )
            after_support = render_item_requirement_support(trimmed, provenance)
            if not (trimmed_validation.get("valid") and before_support == after_support):
                break
            trim_count += 1
            current_cv = trimmed
            try:
                trimmed_render = render_cv_native_acceptance(
                    _render_payload_with_content_plan(trimmed, trim_plan),
                    config,
                    output_dir=artifact_dir,
                )
            except Exception as exc:
                render_error = exc
                trimmed_render = {
                    "render_status": "render_failed",
                    "renderer_status": "render_failed",
                    "page_fit_status": "unresolved",
                    "error_code": "pdf_render_failed",
                    "error_message": str(exc),
                }
            trimmed_render["presentation_contract_version"] = _MYCVS_PRESENTATION_CONTRACT_VERSION
            _capture_render_artifact(trimmed_render, trimmed_validation, markdown_artifact=trimmed_artifact, attempt_kind="trim")
            finalized["trim_attempt_count"] = trim_count
            trimmed_pages = int((trimmed_render or {}).get("page_count") or 0)
            if trimmed_pages and (current_pages == 0 or trimmed_pages <= current_pages):
                current_pages = trimmed_pages
                structured_cv = trimmed
                markdown = trimmed_markdown
                finalized["structured_cv_final"] = structured_cv
                finalized["markdown_final"] = markdown
                finalized["validation"] = trimmed_validation
                content_valid = True
                render_acceptance = trimmed_render
            if final_artifact_acceptance_passes(
                content_valid=True,
                render_acceptance=trimmed_render,
                content_checksum=hashlib.sha256(trimmed_markdown.encode("utf-8")).hexdigest(),
                artifact_bytes=_render_artifact_bytes(trimmed_render),
                expected_renderer_identity=build_render_proof_identity(trimmed, config),
            ):
                final_ok = True
                break
            if str((trimmed_render or {}).get("renderer_status") or "").strip().lower() != "rendered" or (trimmed_pages and trimmed_pages <= max_pages):
                break
    finalized["render_acceptance"] = render_acceptance
    finalized["page_fit_status"] = render_acceptance.get("page_fit_status") if isinstance(render_acceptance, dict) else None
    finalized["artifact_checksum"] = render_acceptance.get("artifact_checksum") if isinstance(render_acceptance, dict) else None
    render_failed = render_error is not None or str((render_acceptance or {}).get("render_status") or "") in {
        "render_failed",
        "render_unavailable",
    }
    finalized["final_artifact_acceptance"] = {
        "status": "accepted" if final_ok else "failed",
        "content_valid": content_valid,
        "page_fit_status": finalized.get("page_fit_status"),
        "trim_attempt_count": finalized["trim_attempt_count"],
    }
    finalized["pdf_status"] = "generated" if final_ok else "failed"
    trace = finalized.get("cv_generation_trace")
    if isinstance(trace, dict):
        trace = dict(trace)
        output_summary = dict(trace.get("output_summary") or {})
        output_summary.update(
            {
                "accepted_output_present": final_ok,
                "final_status": finalized.get("status"),
                "page_fit_status": finalized.get("page_fit_status"),
                "render_acceptance": render_acceptance,
            }
        )
        trace["output_summary"] = output_summary
        trace["render_acceptance"] = render_acceptance
        trace["page_fit_status"] = finalized.get("page_fit_status")
        trace["render_item_provenance"] = provenance
        finalized["cv_generation_trace"] = trace
    finalized["late_stage_state"] = build_late_stage_state(
        generation_status=str(finalized.get("status") or ""),
        review_status=("pending" if str(finalized.get("status") or "") == REVIEW_REQUIRED_STATUS else "none"),
        pdf_status=(
            "verified"
            if final_ok
            else "failed"
            if _native_final_artifact_enabled(config)
            else "pending"
        ),
        persistence_status=(
            "failed" if str(finalized.get("status") or "") == "persistence_failed" else "pending"
        ),
        cv_revision=str(finalized.get("cv_generation_input_fingerprint") or ""),
        pdf_revision=str(finalized.get("artifact_checksum") or ""),
        validation=finalized.get("validation"),
        structured_cv_final=finalized.get("structured_cv_final"),
        markdown_final=finalized.get("markdown_final"),
        quarantined_structured_cv=finalized.get("quarantined_structured_cv"),
        quarantined_markdown=finalized.get("quarantined_markdown"),
        technical_failure=False,
    )
    return finalized


def _render_payload_with_content_plan(
    structured_cv: dict[str, Any],
    content_plan: Any,
) -> dict[str, Any]:
    """Keep the persisted CV shape stable while giving the renderer its plan."""
    if (
        not isinstance(content_plan, dict)
        or content_plan.get("schema_version") != CV_CONTENT_PLAN_VERSION
        or "composition_plan" in structured_cv
    ):
        return structured_cv
    payload = deepcopy(structured_cv)
    payload["composition_plan"] = deepcopy(content_plan)
    return payload


def _reusable_result_or_none(
    *,
    analysis_record: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    reusable_record: dict[str, Any] | None,
    fingerprint_result: dict[str, Any],
    artifact_dir: str | Path | None = None,
) -> CvGenerationResult | None:
    if not isinstance(reusable_record, dict):
        return None
    if str(reusable_record.get("status") or "") not in {"", ACCEPTED_STATUS}:
        return None
    if str(reusable_record.get("cv_generation_input_fingerprint") or "") != str(fingerprint_result["fingerprint"]):
        return None
    components = reusable_record.get("cv_generation_input_components")
    if isinstance(components, dict) and components.get("schema_version") != _CV_GENERATION_FINGERPRINT_SCHEMA_VERSION:
        return None
    structured_cv = reusable_record.get("structured_cv_final") or reusable_record.get("cv_structured")
    markdown = str(reusable_record.get("markdown_final") or reusable_record.get("cv_markdown") or "")
    if not isinstance(structured_cv, dict) or not markdown:
        return None
    job = dict(analysis_record.get("job_snapshot") or {})
    evidence_payload = list(analysis_record.get("evidence_payload") or [])
    evidence_used = list(analysis_record.get("evidence_used") or [])
    grounding = _build_validation_grounding_payload(analysis_record, job, evidence_payload, evidence_used)
    validation = _run_generation_validations(
        markdown,
        profile=profile,
        config=config,
        structured_cv=structured_cv,
        analysis_grounding=grounding,
    )
    if not validation.get("valid"):
        return None
    render_acceptance = reusable_record.get("render_acceptance")
    page_fit_status = reusable_record.get("page_fit_status")
    if not _render_acceptance_matches_final_content(structured_cv, markdown, config, render_acceptance):
        render_acceptance = render_cv_native_acceptance(
            _render_payload_with_content_plan(
                structured_cv,
                analysis_record.get("content_plan"),
            ),
            config,
            output_dir=artifact_dir,
        )
        render_acceptance["presentation_contract_version"] = _MYCVS_PRESENTATION_CONTRACT_VERSION
        page_fit_status = render_acceptance.get("page_fit_status")
    elif artifact_dir is not None and _native_final_artifact_enabled(config):
        # Re-materialize reusable output for the current pipeline run.
        render_acceptance = render_cv_native_acceptance(
            _render_payload_with_content_plan(
                structured_cv,
                analysis_record.get("content_plan"),
            ),
            config,
            output_dir=artifact_dir,
        )
        render_acceptance["presentation_contract_version"] = _MYCVS_PRESENTATION_CONTRACT_VERSION
        page_fit_status = render_acceptance.get("page_fit_status")
    pdf_verified = not _native_final_artifact_enabled(config) or final_artifact_acceptance_passes(
        content_acceptance=bool(validation.get("valid")),
        page_fit_status=str(page_fit_status or "").strip() or None,
        render_acceptance=render_acceptance,
        content_checksum=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        artifact_bytes=_render_artifact_bytes(render_acceptance),
        expected_renderer_identity=build_render_proof_identity(structured_cv, config),
    )
    result = _build_result(
        analysis_record=analysis_record,
        job=job,
        status=ACCEPTED_STATUS,
        fit_classification=_coerce_fit_classification(analysis_record.get("fit_classification")),
        structured_cv_initial=structured_cv,
        validation_initial=_build_validation_snapshot(validation),
        repair_attempt=_empty_repair_attempt(),
        structured_cv_final=structured_cv,
        markdown_final=markdown,
        validation=validation,
        error=None,
        llm_runtime_evidence=[],
        page_fit_status=str(page_fit_status or "").strip() or None,
        render_acceptance=render_acceptance if isinstance(render_acceptance, dict) else None,
    )
    result["pdf_status"] = "generated" if pdf_verified else "failed"
    late_stage_state = result.get("late_stage_state")
    if isinstance(late_stage_state, dict):
        late_stage_state["pdf_status"] = "verified" if pdf_verified else "failed"
    result["final_artifact_acceptance"] = {
        "status": "accepted" if pdf_verified else "failed",
        "content_valid": bool(validation.get("valid")),
        "page_fit_status": page_fit_status,
        "trim_attempt_count": 0,
    }
    return result
    if isinstance(reusable_record.get("render_acceptance"), dict):
        reusable_result["render_acceptance"] = dict(reusable_record["render_acceptance"])
    return reusable_result


def transition_cv_generation_persistence_failed(
    accepted_result: dict[str, Any],
    *,
    message: str,
) -> CvGenerationResult:
    if str(accepted_result.get("status") or "") != ACCEPTED_STATUS:
        raise ValueError("persistence failure transition requires accepted result")
    failed = cast(CvGenerationResult, deepcopy(accepted_result))
    failed["status"] = "persistence_failed"
    failed["outcome_reason"] = None
    failed["error"] = _safe_failure_error(
        stage="persistence",
        code="persistence_failed",
        detail=message or "CV persistence failed",
    )
    failed["review_required_reason_code"] = ReviewRequiredReasonCode.PERSISTENCE_FAILED.value
    return failed


def _build_result(
    *,
    analysis_record: dict[str, Any],
    job: dict[str, Any],
    status: GenerationStatus,
    fit_classification: FitClassification | None,
    structured_cv_initial: dict[str, Any] | None,
    validation_initial: ValidationSnapshot | None,
    repair_attempt: RepairAttempt,
    structured_cv_final: dict[str, Any] | None,
    markdown_final: str | None,
    validation: dict[str, Any] | None,
    error: ErrorPayload | None,
    llm_runtime_evidence: list[dict[str, Any]] | None = None,
    cv_generation_trace: dict[str, Any] | None = None,
    page_fit_status: str | None = None,
    render_acceptance: dict[str, Any] | None = None,
    trim_count: int = 0,
    trimmed_claim_ids: list[str] | None = None,
    trim_reason: str | None = None,
    post_trim_validation_status: str = "not_run",
    post_trim_missing_requirements: list[str] | None = None,
    quarantined_structured_cv: dict[str, Any] | None = None,
    quarantined_markdown: str | None = None,
    quarantine_persistence_error: ErrorPayload | None = None,
) -> CvGenerationResult:
    evidence_payload = list(analysis_record.get("evidence_payload") or [])
    evidence_used = list(analysis_record.get("evidence_used") or [])
    if not evidence_used and evidence_payload:
        evidence_used = build_evidence_used(evidence_payload)

    cv_analysis_status = str(analysis_record.get("status") or "")
    cv_status: str = status
    if status in {ACCEPTED_STATUS, VALIDATION_FAILED_STATUS, GENERATION_FAILED_STATUS}:
        cv_analysis_status = READY_FOR_GENERATION_STATUS
    if status == BLOCKED_BY_RERANKER_STATUS:
        cv_status = "not_attempted"

    result: CvGenerationResult = {
        "final_artifact_contract_version": FINAL_ARTIFACT_CONTRACT_VERSION,
        "job_url": extract_job_url(job),
        "job_title": extract_job_title(job),
        "status": status,
        "ranking_fit_label": (
            str(analysis_record.get("ranking_fit_label") or fit_classification or "").strip() or None
        ),
        "fit_classification": fit_classification,
        "decision_chain": build_decision_chain(
            job=job,
            fit_classification=fit_classification,
            cv_analysis_status=cv_analysis_status,
            cv_status=cv_status,
            ranking_fit_label=(
                str(analysis_record.get("ranking_fit_label") or "").strip() or None
            ),
        ),
        "analysis_input_summary": build_analysis_input_summary(job),
        "evidence_used": evidence_used,
        "evidence_selection_summary": dict(analysis_record.get("evidence_selection_summary") or {}),
        "gap_summary": analysis_record.get("gap_summary"),
        "structured_cv_initial": structured_cv_initial,
        "validation_initial": validation_initial,
        "repair_attempt": repair_attempt,
        "structured_cv_final": structured_cv_final,
        "markdown_final": markdown_final,
        "validation": validation,
        "outcome_reason": error if status in {SKIPPED_FIT_GATE_STATUS, BLOCKED_BY_RERANKER_STATUS} else None,
        "error": error if status not in {SKIPPED_FIT_GATE_STATUS, BLOCKED_BY_RERANKER_STATUS} else None,
        "content_plan": dict(analysis_record.get("content_plan") or {}),
        "uncertainties": [
            dict(item)
            for item in list(analysis_record.get("uncertainties") or [])
            if isinstance(item, dict)
        ],
        "page_fit_status": page_fit_status,
        "render_acceptance": dict(render_acceptance) if isinstance(render_acceptance, dict) else None,
        "late_stage_state": build_late_stage_state(
            generation_status=status,
            review_status=("pending" if status == REVIEW_REQUIRED_STATUS else "none"),
            pdf_status=("pending" if status in {ACCEPTED_STATUS, REVIEW_REQUIRED_STATUS} else "failed"),
            persistence_status=("pending" if status in {ACCEPTED_STATUS, REVIEW_REQUIRED_STATUS} else "failed"),
            cv_revision=str(analysis_record.get("cv_generation_input_fingerprint") or ""),
            pdf_revision=str((render_acceptance or {}).get("artifact_checksum") or "") if isinstance(render_acceptance, dict) else "",
            validation=validation,
            structured_cv_final=structured_cv_final,
            markdown_final=markdown_final,
            quarantined_structured_cv=quarantined_structured_cv,
            quarantined_markdown=quarantined_markdown,
        ),
        "trim_count": int(trim_count),
        "trimmed_claim_ids": list(trimmed_claim_ids or []),
        "trim_reason": trim_reason,
        "post_trim_validation_status": post_trim_validation_status,
        "post_trim_missing_requirements": list(post_trim_missing_requirements or []),
        "diagnostic_registry": build_diagnostic_registry(
            [error] if isinstance(error, dict) and (error.get("code") or error.get("diagnostic_code")) else []
        ),
        "quarantined_structured_cv": deepcopy(quarantined_structured_cv) if isinstance(quarantined_structured_cv, dict) else None,
        "quarantined_markdown": quarantined_markdown,
        "quarantine_persistence_error": quarantine_persistence_error,
    }
    runtime_evidence = [dict(item) for item in (llm_runtime_evidence or []) if isinstance(item, dict)]
    if runtime_evidence:
        identity_keys = job_identity_keys(job)
        scope_key = str(
            analysis_record.get("raw_job_fingerprint")
            or (identity_keys[0] if identity_keys else extract_job_url(job))
        )
        result["llm_runtime_observations"] = [
            {
                "contract_version": "llm_runtime_observation_v1",
                "scope_key": scope_key,
                "input_index": 0,
                "invocation_index": index,
                "evidence": evidence,
            }
            for index, evidence in enumerate(runtime_evidence, start=1)
        ]
    if cv_generation_trace:
        result["cv_generation_trace"] = dict(cv_generation_trace)
    return result


def _generate_fresh_from_analysis(
    analysis_record: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    *,
    trace_id: str | None = None,
    artifact_capture: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    execution_id: str | None = None,
    saved_provider_output: dict[str, Any] | None = None,
    saved_provider_lineage: dict[str, Any] | None = None,
) -> CvGenerationResult:
    started_at = time.monotonic()
    trace_id = str(trace_id or uuid.uuid4())
    analysis_record = dict(analysis_record)
    job = dict(analysis_record.get("job_snapshot") or {})
    if not job:
        job = {
            "job_url": str(analysis_record.get("job_url") or ""),
            "job_title": str(analysis_record.get("job_title") or ""),
            "title": str(analysis_record.get("job_title") or ""),
        }
    status = str(analysis_record.get("status") or "")
    fit_classification = _coerce_fit_classification(analysis_record.get("fit_classification"))
    if status != READY_FOR_GENERATION_STATUS:
        passthrough_error = analysis_record.get("outcome_reason") or analysis_record.get("error")
        return _build_result(
            analysis_record=analysis_record,
            job=job,
            status=_coerce_passthrough_status(status),
            fit_classification=fit_classification,
            structured_cv_initial=None,
            validation_initial=None,
            repair_attempt=_empty_repair_attempt(),
            structured_cv_final=None,
            markdown_final=None,
            validation=None,
            error=_coerce_error_payload(passthrough_error),
            llm_runtime_evidence=[],
        )

    evidence_payload = list(analysis_record.get("evidence_payload") or [])
    evidence_used = list(analysis_record.get("evidence_used") or [])
    if not evidence_used and evidence_payload:
        evidence_used = build_evidence_used(evidence_payload)
    analysis_grounding = _build_validation_grounding_payload(
        analysis_record,
        job,
        evidence_payload,
        evidence_used,
    )
    gap_summary = _augmented_gap_summary_from_analysis(analysis_record, job)
    fit = str(fit_classification or "skip")
    evidence_selection_summary = dict(analysis_record.get("evidence_selection_summary") or {})
    preserve_historical_plan = bool(
        analysis_record.get("historical_replay")
        or analysis_record.get("preserve_content_plan")
        or ((config.get("cv") or {}).get("historical_replay"))
    )
    content_plan = (
        dict(analysis_record["content_plan"])
        if preserve_historical_plan and isinstance(analysis_record.get("content_plan"), dict)
        else build_cv_content_plan(analysis_record, job, config, profile)
    )
    if not isinstance(content_plan.get("generation_preflight"), dict):
        content_plan["generation_preflight"] = build_generation_preflight(analysis_record, content_plan)
    analysis_record["content_plan"] = content_plan
    approved_evidence_ids = {
        str(item).strip()
        for item in list(content_plan.get("approved_evidence_ids") or [])
        if str(item).strip()
    }
    composition_mode = (
        str(content_plan.get("schema_version") or "").strip() == CV_CONTENT_PLAN_VERSION
        and str(content_plan.get("renderer_strategy") or get_cv_renderer_strategy(config)).strip()
        == "mycvs_v1"
    )
    writer_evidence_payload = (
        list(evidence_payload)
        if composition_mode
        else (
            [
                item
                for item in evidence_payload
                if str(item.get("evidence_id") or item.get("claim_id") or "").strip()
                in approved_evidence_ids
            ]
            if approved_evidence_ids
            else list(evidence_payload)
        )
    )
    authorized_profile = (
        project_authorized_profile(profile, writer_evidence_payload, preserve_canonical=bool(content_plan))
        if approved_evidence_ids
        else deepcopy(profile)
    )
    full_input_character_count = len(json.dumps(evidence_payload, ensure_ascii=False, sort_keys=True))
    writer_input_character_count = len(json.dumps(writer_evidence_payload, ensure_ascii=False, sort_keys=True))
    input_metrics = {
        "full_input_item_count": len(evidence_payload),
        "approved_input_item_count": len(writer_evidence_payload),
        "omitted_input_item_count": len(evidence_payload) - len(writer_evidence_payload),
        "full_input_character_count": full_input_character_count,
        "approved_input_character_count": writer_input_character_count,
        "full_input_token_estimate": full_input_character_count // 4,
        "approved_input_token_estimate": writer_input_character_count // 4,
    }
    runtime_evidence: list[dict[str, Any]] = []
    trace_payload = _empty_cv_generation_trace(
        template_path=str(_resolve_template_path(config)),
        trace_id=trace_id,
    )
    trace_payload["generation_preflight"] = dict(content_plan.get("generation_preflight") or {})
    provider_attempt: dict[str, Any] = {}
    provider_output_capture = None
    if artifact_capture is not None and saved_provider_output is None:
        provider_output_capture = lambda output: artifact_capture({
            "artifact_type": "provider_output",
            **provider_attempt,
            "provider_output": output,
        })
    if saved_provider_output is not None:
        def provider_generator(_repair_targets: list[str] | None) -> dict[str, Any]:
            replayed = replay_cv_composition(
                jd=job,
                profile=authorized_profile,
                config=config,
                content_plan=content_plan,
                provider_output=saved_provider_output,
                fit_classification=fit,
                evidence=writer_evidence_payload,
                ranking_cv_handoff=analysis_record.get("ranking_cv_handoff"),
                lineage=saved_provider_lineage,
            )
            if replayed.get("status") != "replayed":
                error = RuntimeError(str(replayed.get("code") or "provider_output_replay_failed"))
                error.failure_stage = "replay"
                error.failure_code = str(replayed.get("code") or "provider_output_replay_failed")
                raise error
            return replayed
    else:
        provider_generator = _build_fallback_provider_generator(
            job=job,
            evidence_payload=writer_evidence_payload,
            gap_summary=gap_summary,
            profile=profile,
            config=config,
            fit=fit,
            evidence_selection_summary=evidence_selection_summary,
            content_plan=content_plan,
            ranking_cv_handoff=analysis_record.get("ranking_cv_handoff"),
            authorized_profile=authorized_profile,
            provider_output_capture=provider_output_capture,
        )

    def _call_provider(
        repair_targets: list[str] | None,
        attempt_trace: dict[str, Any],
        attempt_index: int,
    ) -> Any:
        return provider_generator(repair_targets)

    failure_stage = "generation"

    artifact_context_key = ":".join(
        part for part in (
            str(execution_id or trace_id or "").strip(),
            str(analysis_record.get("run_job_id") or extract_job_url(job) or "cv").strip(),
        ) if part
    )

    def _writer_attempt(
        repair_targets: list[str] | None,
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any], dict[str, Any] | None]:
        attempt_index = len(trace_payload["attempts"]) + 1
        attempt_trace = {
            "attempt_index": attempt_index,
            "attempt_type": (
                "saved_output_replay" if saved_provider_output is not None
                else "initial_generation" if attempt_index == 1 else "repair_retry"
            ),
            "input_item_count": len(writer_evidence_payload),
            "input_character_count": writer_input_character_count,
            "input_token_estimate": writer_input_character_count // 4,
            "retry_reason": "missing_or_shallow_sections" if repair_targets else None,
            "debug_flags_active": {
                key: bool(str(os.environ.get(key) or "").strip())
                for key in _LIVE_TRACE_DEBUG_ENV_KEYS
            },
            "prompt_contract": _LIVE_TRACE_PROMPT_CONTRACT,
            "template_path": str(_resolve_template_path(config)),
            "response_schema_name": _LIVE_TRACE_SCHEMA_NAME,
            "generation_preflight": dict(content_plan.get("generation_preflight") or {}),
        }
        trace_payload["attempts"].append(attempt_trace)
        provider_attempt.update({
            "parent_attempt_id": (
                str(uuid.uuid5(uuid.NAMESPACE_URL, f"fitcv-attempt:{artifact_context_key}:{attempt_index - 1}"))
                if saved_provider_output is None and artifact_context_key and attempt_index > 1
                else None
            ),
            "attempt_id": str(uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"fitcv-attempt:{artifact_context_key}:{attempt_index}",
            )) if artifact_context_key else None,
            "attempt_number": attempt_index,
            "attempt_kind": "initial" if attempt_index == 1 else ("repair" if repair_targets else "regeneration"),
        })
        result = _execute_generation_attempt(
            lambda missing: _call_provider(missing, attempt_trace, attempt_index),
            profile=profile,
            config=config,
            analysis_grounding=analysis_grounding,
            repair_missing_sections=repair_targets,
            artifact_capture=artifact_capture,
            attempt_id=str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"fitcv-attempt:{artifact_context_key}:{attempt_index}",
                )
            ) if artifact_context_key else None,
            attempt_number=attempt_index,
            attempt_kind="initial" if attempt_index == 1 else ("repair" if repair_targets else "regeneration"),
        )
        if artifact_capture is not None:
            artifact_validation = dict(result[2]) if isinstance(result[2], dict) else {}
            artifact_validation.update(
                {
                    "attempt_type": attempt_trace["attempt_type"],
                    "retry_reason": attempt_trace["retry_reason"] or "not_applicable",
                    "validation_outcome": (
                        "failed" if artifact_validation.get("validation_execution_failed")
                        else "accepted" if artifact_validation.get("valid") else "rejected"
                    ),
                    "failed_rule_ids": _extract_failed_rule_ids(artifact_validation),
                }
            )
            artifact_capture(
                {
                    "attempt_id": str(
                        uuid.uuid5(
                            uuid.NAMESPACE_URL,
                            f"fitcv-attempt:{artifact_context_key}:{attempt_index}",
                        )
                    ) if artifact_context_key else None,
                    "attempt_number": attempt_index,
                    "attempt_kind": "initial" if attempt_index == 1 else ("repair" if repair_targets else "regeneration"),
                    "markdown": result[1],
                    "structured_cv": result[0],
                    "validation": artifact_validation,
                }
            )
        if result[3] is not None:
            evidence = dict(result[3])
            runtime_evidence.append(evidence)
            attempt_trace.setdefault("llm_runtime_evidence", evidence)
            provenance = dict(evidence.get("provenance") or {})
            attempt_trace.setdefault("response_id", provenance.get("response_id"))
        defect_category = _generation_format_defect_category(result[2])
        if defect_category:
            attempt_trace["failure_category"] = "generation_format_defect"
            attempt_trace["generation_format_defect_category"] = defect_category
        attempt_trace.setdefault("provider_status", "accepted")
        attempt_trace.setdefault("accepted_output_present", True)
        return result

    structured_cv_initial: dict[str, Any] | None = None
    validation_initial: ValidationSnapshot | None = None
    repair_attempt = _empty_repair_attempt()
    try:
        structured_cv, markdown, validation, _initial_runtime_evidence = _writer_attempt(None)
        structured_cv_initial = structured_cv
        validation_initial = _build_validation_snapshot(validation)
        structured_cv, markdown, validation, repair_attempt, _latest_runtime_evidence = _run_repair_cycle(
            structured_cv=structured_cv,
            markdown=markdown,
            validation=validation,
            profile=profile,
            config=config,
            analysis_grounding=analysis_grounding,
            retry_executor=lambda targets: _writer_attempt(targets),
            runtime_provenance=_initial_runtime_evidence,
            repair_arm=_coerce_repair_arm(config.get("cv_generation_repair_arm")),
            artifact_capture=artifact_capture,
        )
        if repair_attempt.get("failure_code") and trace_payload["attempts"]:
            failed_attempt = trace_payload["attempts"][-1]
            failed_attempt.update({
                "provider_status": "error",
                "accepted_output_present": False,
                "error_code": repair_attempt["failure_code"],
            })
            if repair_attempt.get("provider_diagnostics"):
                failed_attempt["provider_diagnostics"] = repair_attempt["provider_diagnostics"]
        result_status: GenerationStatus = (
            ACCEPTED_STATUS
            if validation.get("valid")
            else REVIEW_REQUIRED_STATUS
            if repair_attempt.get("review_required")
            else VALIDATION_FAILED_STATUS
        )
        error: ErrorPayload | None = None
        structured_cv_final = structured_cv if markdown.strip() else None
        markdown_final = markdown if markdown.strip() else None
        page_fit_status: str | None = None
        render_acceptance: dict[str, Any] | None = None
        trim_count = 0
        trimmed_claim_ids: list[str] = []
        trim_reason: str | None = None
        post_trim_validation_status = "not_run"
        post_trim_missing_requirements: list[str] = []
        if result_status == VALIDATION_FAILED_STATUS:
            error = {
                "stage": "validation",
                "code": "validation_failed",
                "diagnostic_code": "validation_failed",
                "facts": {
                    "missing_sections": list(validation.get("missing_sections") or []),
                    "failed_rule_ids": _extract_failed_rule_ids(validation),
                    "first_failing_section_key": _first_failing_section_key(validation),
                    "draft_structured_available": isinstance(structured_cv, dict),
                    "draft_markdown_available": bool(str(markdown or "").strip()),
                },
                "message": f"CV validation failed for {extract_job_url(job)}",
            }
        if trace_payload is not None:
            trace_payload["input_summary"] = {
                "attempt_count": len(trace_payload["attempts"]),
                "input_item_count": len(writer_evidence_payload),
                **input_metrics,
            }
            trace_payload["repair_summary"] = {
                "repair_attempted": bool(repair_attempt.get("performed")),
                "repair_attempt_count": max(len(trace_payload["attempts"]) - 1, 0),
                "repair_targets": list(repair_attempt.get("missing_sections") or []),
                "repair_reason": str(repair_attempt.get("reason") or ""),
                "repair_kind": str(repair_attempt.get("reason") or ""),
                "local_repair_attempted": bool(repair_attempt.get("local_repair_attempted")),
                "local_repair_succeeded": bool(repair_attempt.get("local_repair_succeeded")),
                "local_repair_failed": bool(repair_attempt.get("local_repair_failed")),
                "provider_retry_attempted": bool(repair_attempt.get("provider_retry_attempted")),
                "provider_retry_succeeded": bool(repair_attempt.get("provider_retry_succeeded")),
                "failure_category": str(repair_attempt.get("failure_category") or "none"),
                "targeted_generation_attempted": bool(repair_attempt.get("targeted_generation_attempted")),
                "targeted_generation_succeeded": bool(repair_attempt.get("targeted_generation_succeeded")),
                "full_regeneration_attempted": bool(repair_attempt.get("full_regeneration_attempted")),
                "full_regeneration_succeeded": bool(repair_attempt.get("full_regeneration_succeeded")),
                "review_required": bool(repair_attempt.get("review_required")),
                "adjustment_step": str(repair_attempt.get("adjustment_step") or "none"),
                "adjustment_targets": list(repair_attempt.get("adjustment_targets") or []),
                "adjustment_coverage": dict(repair_attempt.get("adjustment_coverage") or {}),
                "word_count_target": int(repair_attempt.get("word_count_target") or 580),
                "word_count": int(repair_attempt.get("word_count") or 0),
            }
            _update_live_trace_validation_cycle(
                trace_payload,
                validation_initial=validation_initial,
                validation_final=validation,
            )
            trace_payload["output_summary"] = {
                "accepted_output_present": result_status == ACCEPTED_STATUS,
                "final_status": result_status,
                "page_fit_status": page_fit_status,
                "render_acceptance": dict(render_acceptance or {}),
                "trim_count": trim_count,
                "trimmed_claim_ids": list(trimmed_claim_ids),
                "trim_reason": trim_reason,
                "post_trim_validation_status": post_trim_validation_status,
                "post_trim_missing_requirements": list(post_trim_missing_requirements),
            }
            _update_efficiency_summary(
                trace_payload,
                input_metrics=input_metrics,
                started_at=started_at,
                status=result_status,
                review_question_count=len(list(analysis_record.get("uncertainties") or [])),
            )
            trace_payload["error_summary"] = error
        return _build_result(
            analysis_record=analysis_record,
            job=job,
            status=result_status,
            fit_classification=fit_classification,
            structured_cv_initial=structured_cv_initial,
            validation_initial=validation_initial,
            repair_attempt=repair_attempt,
            structured_cv_final=structured_cv_final,
            markdown_final=markdown_final,
            validation=validation,
            error=error,
            llm_runtime_evidence=runtime_evidence,
            cv_generation_trace=trace_payload,
            quarantined_structured_cv=structured_cv if result_status == VALIDATION_FAILED_STATUS else None,
            quarantined_markdown=markdown if result_status == VALIDATION_FAILED_STATUS else None,
        )
    except Exception as exc:
        failed_repair_attempt = getattr(exc, "repair_attempt", None)
        if isinstance(failed_repair_attempt, dict):
            repair_attempt = dict(failed_repair_attempt)
        runtime_failure_evidence = getattr(exc, "llm_runtime_evidence", None)
        if isinstance(runtime_failure_evidence, dict):
            runtime_evidence.append(dict(runtime_failure_evidence))
        if trace_payload is not None:
            if not trace_payload["attempts"]:
                trace_payload["attempts"].append({"attempt_index": 1, "attempt_type": "initial_generation"})
            latest_attempt = trace_payload["attempts"][-1]
            latest_attempt.setdefault("provider_status", "error")
            latest_attempt.setdefault("accepted_output_present", False)
            runtime_failure = (
                runtime_failure_evidence.get("failure")
                if isinstance(runtime_failure_evidence, dict)
                else None
            )
            runtime_code = (
                runtime_failure.get("code")
                if isinstance(runtime_failure, dict)
                else None
            )
            failure_error = _safe_failure_error(
                stage=str(getattr(exc, "failure_stage", None) or failure_stage),
                code=str(runtime_code or getattr(exc, "diagnostic_code", None) or getattr(exc, "failure_code", None) or "generation_failed"),
                detail=exc,
                exc_type=type(exc).__name__,
            )
            failure_error["facts"] = {
                **dict(failure_error.get("facts") or {}),
                "occurrence_id": uuid.uuid4().hex,
                "attempt_count": len(trace_payload["attempts"]),
            }
            latest_attempt.setdefault("error_stage", failure_error["stage"])
            latest_attempt.pop("error_message", None)
            latest_attempt["error_code"] = failure_error["code"]
            latest_attempt["error_summary"] = failure_error
            provider_diagnostics = ((runtime_failure_evidence or {}).get("failure") or {}).get(
                "provider_diagnostics"
            )
            safe_provider_diagnostics = _safe_provider_diagnostics(provider_diagnostics)
            if safe_provider_diagnostics:
                latest_attempt["provider_diagnostics"] = safe_provider_diagnostics
            trace_payload["trace_status"] = "degraded"
            trace_payload["input_summary"] = {
                "attempt_count": len(trace_payload["attempts"]),
                "input_item_count": len(writer_evidence_payload),
                **input_metrics,
            }
            trace_payload["repair_summary"] = {
                "repair_attempted": bool(repair_attempt.get("performed")),
                "repair_attempt_count": max(len(trace_payload["attempts"]) - 1, 0),
                "repair_targets": list(repair_attempt.get("missing_sections") or []),
                "repair_reason": str(repair_attempt.get("reason") or ""),
                "repair_kind": str(repair_attempt.get("reason") or ""),
                "local_repair_attempted": bool(repair_attempt.get("local_repair_attempted")),
                "local_repair_succeeded": bool(repair_attempt.get("local_repair_succeeded")),
                "local_repair_failed": bool(repair_attempt.get("local_repair_failed")),
                "provider_retry_attempted": bool(repair_attempt.get("provider_retry_attempted")),
                "provider_retry_succeeded": bool(repair_attempt.get("provider_retry_succeeded")),
            }
            _update_live_trace_validation_cycle(
                trace_payload,
                validation_initial=validation_initial,
                validation_final=None,
            )
            trace_payload["output_summary"] = {
                "accepted_output_present": False,
                "final_status": GENERATION_FAILED_STATUS,
            }
            _update_efficiency_summary(
                trace_payload,
                input_metrics=input_metrics,
                started_at=started_at,
                status=GENERATION_FAILED_STATUS,
                review_question_count=len(list(analysis_record.get("uncertainties") or [])),
            )
            trace_payload["error_summary"] = failure_error
        return _build_result(
            analysis_record=analysis_record,
            job=job,
            status=GENERATION_FAILED_STATUS,
            fit_classification=fit_classification,
            structured_cv_initial=structured_cv_initial,
            validation_initial=validation_initial,
            repair_attempt=repair_attempt,
            structured_cv_final=None,
            markdown_final=None,
            validation=None,
            error=failure_error,
            llm_runtime_evidence=runtime_evidence,
            cv_generation_trace=trace_payload,
        )

def generate_from_analysis(
    analysis_record: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    *,
    reusable_record: dict[str, Any] | None = None,
    artifact_dir: str | Path | None = None,
    artifact_context: dict[str, Any] | None = None,
) -> CvGenerationResult:
    if not isinstance(analysis_record, dict) or not isinstance(profile, dict) or not isinstance(config, dict):
        raise TypeError("analysis_record, profile, and config must be mappings")
    analysis_record = dict(analysis_record)
    trace_id = str(uuid.uuid4())
    job = dict(analysis_record.get("job_snapshot") or {})
    preserve_historical_plan = bool(
        analysis_record.get("historical_replay")
        or analysis_record.get("preserve_content_plan")
        or ((config.get("cv") or {}).get("historical_replay"))
    )
    if not preserve_historical_plan or not isinstance(analysis_record.get("content_plan"), dict):
        analysis_record["content_plan"] = build_cv_content_plan(analysis_record, job, config, profile)
    fingerprint_result = build_cv_generation_input_fingerprint(analysis_record, config)
    capture_context = dict(artifact_context or {})
    route_contract = dict(fingerprint_result.get("payload", {}).get("route_contract") or {})
    capture_context.setdefault("input_fingerprint", fingerprint_result.get("fingerprint"))
    capture_context.setdefault(
        "content_plan_fingerprint",
        str((analysis_record.get("content_plan") or {}).get("content_fingerprint") or ""),
    )
    semantic_plan = deepcopy(analysis_record.get("content_plan") or {})
    semantic_plan.pop("renderer_strategy", None)
    semantic_plan.pop("plan_fingerprint", None)
    semantic_plan.pop("content_fingerprint", None)
    semantic_identity = {
        "analysis_input_fingerprint": str(analysis_record.get("analysis_input_fingerprint") or ""),
        "resolved_language": _resolve_cv_language(job, config),
        "raw_job_fingerprint": str(analysis_record.get("raw_job_fingerprint") or ""),
        "content_plan": semantic_plan,
        "uncertainties": [item for item in list(analysis_record.get("uncertainties") or []) if isinstance(item, dict)],
        "fit_classification": str(analysis_record.get("fit_classification") or ""),
        "prompt_id": get_cv_generation_structured_prompt_id(config),
        "prompt_version": get_cv_generation_prompt_version(config),
        "writer_prompt_fingerprint": fingerprint_result["payload"]["writer_prompt_fingerprint"],
        "writer_schema_fingerprint": fingerprint_result["payload"]["writer_schema_fingerprint"],
        "provider_output_schema": _CV_PROVIDER_OUTPUT_SCHEMA,
        "evidence_payload": [item for item in list(analysis_record.get("evidence_payload") or []) if isinstance(item, dict)],
        "evidence_used": [item for item in list(analysis_record.get("evidence_used") or []) if isinstance(item, dict)],
        "ranking_cv_handoff": analysis_record.get("ranking_cv_handoff") if isinstance(analysis_record.get("ranking_cv_handoff"), dict) else None,
        "profile": profile,
    }
    semantic_plan_identity = hashlib.sha256(
        json.dumps(semantic_plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    capture_context["content_plan_fingerprint"] = semantic_plan_identity
    capture_context["semantic_fingerprint"] = hashlib.sha256(
        json.dumps(semantic_identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    handoff = analysis_record.get("ranking_cv_handoff")
    capture_context["ranking_handoff_fingerprint"] = (
        hashlib.sha256(json.dumps(handoff, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
        if isinstance(handoff, dict) else None
    )
    capture_context.setdefault("provider_id", route_contract.get("provider"))
    capture_context.setdefault("model", route_contract.get("model"))
    capture_context.setdefault("execution_id", trace_id)
    artifact_capture = _build_cv_artifact_capture(artifact_dir, capture_context)
    if str(analysis_record.get("status") or "") == READY_FOR_GENERATION_STATUS:
        reused = _reusable_result_or_none(
            analysis_record=analysis_record,
            profile=profile,
            config=config,
            reusable_record=reusable_record,
            fingerprint_result=fingerprint_result,
            artifact_dir=artifact_dir,
        )
        if reused is not None:
            return _finalize_generation_result(
                reused,
                analysis_record=analysis_record,
                config=config,
                fingerprint_result=fingerprint_result,
                reuse_status="reused_exact_match",
                reuse_reason_code="exact_fingerprint_match",
                trace_id=trace_id,
                profile=profile,
                artifact_dir=artifact_dir,
                reused_cv_version_id=str((reusable_record or {}).get("version_id") or "") or None,
                artifact_capture=artifact_capture,
            )
    saved_output = None
    replay_failure_code = None
    if capture_context.get("run_id") and capture_context.get("run_job_id"):
        try:
            from fitcv_cp.sqlite_store import find_cv_generation_provider_output

            saved_output = find_cv_generation_provider_output(capture_context["semantic_fingerprint"])
        except (OSError, sqlite3.Error, TypeError, ValueError):
            replay_failure_code = "provider_output_replay_unavailable"
    replay_requested = bool(capture_context.get("replay_only"))
    if saved_output is not None:
        if (
            saved_output.get("output_schema") != _CV_PROVIDER_OUTPUT_SCHEMA
            or saved_output.get("content_plan_fingerprint") != semantic_plan_identity
        ):
            replay_failure_code = "provider_output_identity_mismatch"
            saved_output = None
        else:
            replay_failure_code = None
    if replay_failure_code or (replay_requested and saved_output is None):
        code = replay_failure_code or "provider_output_missing"
        unavailable = _build_result(
            analysis_record=analysis_record,
            job=job,
            status=GENERATION_FAILED_STATUS,
            fit_classification=_coerce_fit_classification(analysis_record.get("fit_classification")),
            structured_cv_initial=None,
            validation_initial=None,
            repair_attempt=_empty_repair_attempt(),
            structured_cv_final=None,
            markdown_final=None,
            validation=None,
            error={"stage": "replay", "code": code, "message": "Saved provider output is unavailable or incompatible."},
        )
        unavailable["provider_output_replay"] = {"status": "replay_unavailable", "provider_calls": 0, "code": code}
        return _finalize_generation_result(
            unavailable,
            analysis_record=analysis_record,
            config=config,
            fingerprint_result=fingerprint_result,
            reuse_status="replay_unavailable",
            reuse_reason_code=code,
            trace_id=trace_id,
            profile=profile,
            artifact_dir=artifact_dir,
            artifact_capture=artifact_capture,
        )
    fresh = _generate_fresh_from_analysis(
        analysis_record,
        profile,
        config,
        trace_id=trace_id,
        execution_id=trace_id,
        artifact_capture=artifact_capture,
        saved_provider_output=saved_output.get("provider_output") if saved_output else None,
        saved_provider_lineage=saved_output if saved_output else None,
    )
    reuse_status = "replayed_provider_output" if saved_output else "fresh_compute"
    reuse_reason = "semantic_fingerprint_match" if saved_output else (
        "candidate_rejected" if reusable_record is not None else "fresh_compute_required"
    )
    if saved_output:
        fresh["provider_output_replay"] = {
            "status": "replayed" if fresh.get("status") != GENERATION_FAILED_STATUS else "replay_failed",
            "provider_calls": 0,
            "attempt_id": saved_output.get("attempt_id"),
            "content_checksum": saved_output.get("content_checksum"),
            "lineage": dict(saved_output.get("lineage") or {}),
        }
        if fresh.get("status") == GENERATION_FAILED_STATUS:
            reuse_status = "provider_output_replay_failed"
            reuse_reason = str((fresh.get("error") or {}).get("code") or "provider_output_replay_failed")
    return _finalize_generation_result(
        fresh,
        analysis_record=analysis_record,
        config=config,
        fingerprint_result=fingerprint_result,
        reuse_status=reuse_status,
        reuse_reason_code=reuse_reason,
        trace_id=trace_id,
        profile=profile,
        artifact_dir=artifact_dir,
        artifact_capture=artifact_capture,
    )


def diagnose_cv_generation_path(
    analysis_record: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    *,
    reusable_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Zero-LLM diagnostic summary of the active CV generation policy and content plan."""
    working = dict(analysis_record or {})
    job = dict(working.get("job_snapshot") or {})
    preserve_historical_plan = bool(
        working.get("historical_replay")
        or working.get("preserve_content_plan")
        or ((config.get("cv") or {}).get("historical_replay"))
    )
    if preserve_historical_plan and isinstance(working.get("content_plan"), dict):
        plan_source = "historical_preserved"
        content_plan = dict(working["content_plan"])
    else:
        plan_source = "rebuilt"
        content_plan = build_cv_content_plan(working, job, config, profile)
    working["content_plan"] = content_plan
    fingerprint_result = build_cv_generation_input_fingerprint(working, config)
    selected = dict(content_plan.get("records_selected_for_render") or {})
    reusable_fp = str((reusable_record or {}).get("input_fingerprint") or "").strip()
    return {
        "renderer_strategy": str(content_plan.get("renderer_strategy") or get_cv_renderer_strategy(config)),
        "effective_budgets": dict(content_plan.get("section_budget") or {}),
        "content_plan_source": plan_source,
        "content_plan_counts": {
            key: len(list(selected.get(key) or []))
            for key in ("experience", "projects", "education", "certifications", "skills", "languages")
        },
        "input_fingerprint": fingerprint_result.get("fingerprint"),
        "reuse_eligible": bool(reusable_fp and reusable_fp == fingerprint_result.get("fingerprint")),
    }
