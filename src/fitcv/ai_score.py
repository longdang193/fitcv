"""@meta
name: ai_score
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.ai_score.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

import json
import hashlib
import logging
import math
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fitcv.requirement_source_blocks import exact_clause_quote, literal_skill_mention, source_attested_skill_mode, source_blocks, unquoted_candidate_block_ids
from fitcv.config import (
    DEFAULT_RANKING_REQUEST_MAX_CHARS,
    get_prompt_replacement,
    get_prompt_replacement_metadata,
    get_ranking_ai_score_model,
    get_ranking_prompt_id,
    get_stage_runtime_concurrency,
    resolve_model_routing_part,
)
from fitcv.contracts import RANKING_AI_SCORE_PROMPT_SCHEMA_VERSION
from fitcv.llm_runtime import (
    LlmAdapter,
    LlmAdapterResponse,
    LlmRuntimeFailure,
    LlmRuntimeResult,
    LlmTaskRequest,
    LlmTransportPool,
    get_llm_transport_pool,
    LlmValidationResult,
    execute_llm_task,
    project_llm_runtime_evidence,
)
from fitcv.runtime_routing import LlmRouting, resolve_llm_routing
from fitcv.persistence import get_local_sqlite_path, sqlite_connection
from fitcv.pipeline_stages.common import job_identity_index_keys, job_identity_keys, primary_job_identity_key
from fitcv.evidence import (
    bounded_term_values,
    build_evidence_excerpt,
    project_candidate_evidence,
    select_ranking_evidence,
)
from fitcv.candidate import flatten_rankable_skills
from fitcv.ranking import compute_must_have_match, ranking_skill_key, junior_training_track_context, training_track_ranking_context
from fitcv.contracts import (
    is_preferred_job_language,
    is_suppressed_mandatory_alias,
    job_language_requirements,
    suppressed_mandatory_clause_aliases,
)
from fitcv.semantic_snapshot import compile_semantic_policy, resolve_semantic_value
from fitcv.prompts import render_prompt
from fitcv.pipeline_contracts import normalize_diagnostic
from fitcv.ranking_contract import (
    SCORE_STATUS_INVALID,
    SCORE_STATUS_UNSCORED,
    SCORE_STATUS_VALID,
    VALID_FIT_LABELS,
)

logger = logging.getLogger(__name__)

RANKING_INPUT_CONTRACT_VERSION = "ranking_input_v3"
RANKING_REQUEST_MAX_CHARS = DEFAULT_RANKING_REQUEST_MAX_CHARS
RANKING_RAW_JD_MAX_CHARS = 10_000
RANKING_TERM_MAX_CHARS = 160
RANKING_EVIDENCE_TEXT_MAX_CHARS = 400
_RANKING_EVIDENCE_HEADING = "\n\nTop matched candidate evidence:\n"
RANKING_MAX_SKILLS = 8
RANKING_MAX_REQUIREMENT_IDS = 32
_RESOLVED_RANKING_REQUEST_KEY = "_resolved_ranking_request"
# Keep requirements, fallback source text, skills/languages, eligibility facts,
# and the profile's explicit mandatory facts intact. These fields are only background.
_RANKING_OPTIONAL_JOB_FIELDS = ("preferred_skills", "seniority", "job_family", "domain", "unverified_source_clauses", "skill_relevance_hints")
_RANKING_OPTIONAL_CANDIDATE_FIELDS = ("employment", "projects", "achievements")


def _ranking_request_max_chars(config: dict[str, Any] | None) -> int:
    raw_value = ((config or {}).get("pipeline") or {}).get("ranking_request_max_chars")
    if raw_value is None:
        return RANKING_REQUEST_MAX_CHARS
    if isinstance(raw_value, bool):
        return RANKING_REQUEST_MAX_CHARS
    try:
        value = int(raw_value)
    except (TypeError, ValueError, OverflowError):
        return RANKING_REQUEST_MAX_CHARS
    return value if value > 0 else RANKING_REQUEST_MAX_CHARS


class RankingInputBudgetExceeded(ValueError):
    """Raised when the mandatory ranking input cannot fit the request budget."""

    failure_code = "input_budget_exceeded"

    def __init__(self, message: str, *, visibility_manifest: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.visibility_manifest = dict(visibility_manifest or {})


class RankingInputIncomplete(RankingInputBudgetExceeded):
    """Raised when enrichment did not produce a safe scorer contract."""

    failure_code = "mandatory_input_incomplete"


def _semantic_policy(config: dict[str, Any] | None) -> dict[str, Any]:
    candidate = (config or {}).get("semantic_policy")
    return candidate if isinstance(candidate, dict) else compile_semantic_policy(config or {})


def _canonical_skill(value: Any, policy: dict[str, Any]) -> str:
    return resolve_semantic_value(str(value or "").strip(), "skill", policy)


def _bounded_text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _bounded_values(values: Any, *, limit: int, item_chars: int = RANKING_TERM_MAX_CHARS) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in list(values or []):
        text = _bounded_text(value, item_chars)
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            result.append(text)
        if len(result) >= limit:
            break
    return result


def _job_raw_description(job: dict[str, Any]) -> str:
    return str(
        job.get("description_cleaned")
        or job.get("description")
        or job.get("job_description")
        or job.get("raw_description")
        or ""
    ).strip()


def _bound_raw_job_description(text: str) -> tuple[str, bool]:
    normalized = str(text or "").strip()
    if len(normalized) <= RANKING_RAW_JD_MAX_CHARS:
        return normalized, False
    marker = "\n[Middle of source job description omitted to fit Ranking context.]\n"
    retained = RANKING_RAW_JD_MAX_CHARS - len(marker)
    head = (retained + 1) // 2
    tail = retained - head
    return f"{normalized[:head]}{marker}{normalized[-tail:]}", True


def _has_mandatory_job_identity(job: dict[str, Any]) -> bool:
    return bool(
        primary_job_identity_key(job)
        or str(
            job.get("canonical_job_identity")
            or job.get("job_identity")
            or job.get("source_job_id")
            or ""
        ).strip()
    )


def _missing_structured_job_fields(requirements: dict[str, Any]) -> list[str]:
    fields = (
        "required_skills",
        "preferred_skills",
        "responsibilities",
        "technology_requirements",
        "language_requirements",
        "qualifications",
        "education_requirements",
        "certification_requirements",
        "employment_constraints",
        "seniority",
        "job_family",
        "domain",
        "years_experience_min",
        "years_experience_max",
    )
    return [
        field
        for field in fields
        if requirements.get(field) in (None, "", [])
    ]


def _build_fallback_requirements_payload(job: dict[str, Any], raw_source_jd: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "title": str(job.get("title") or "")[:160],
        "required_skills": [],
        "preferred_skills": [],
        "responsibilities": [],
        "technology_requirements": [],
        "language_requirements": [],
        "qualifications": [],
        "education_requirements": [],
        "certification_requirements": [],
        "employment_constraints": [],
        "seniority": str(job.get("seniority") or ""),
        "job_family": str(job.get("job_family") or ""),
        "domain": str(job.get("domain") or ""),
        "years_experience_min": job.get("years_experience_min"),
        "years_experience_max": job.get("years_experience_max"),
        "enrichment_status": "enrichment_fallback",
        "source_job_description": raw_source_jd,
    }
    for key in ("experience_level", "contract_type", "company_name"):
        value = _bounded_text(job.get(key), RANKING_TERM_MAX_CHARS)
        if value:
            payload[key] = value
    payload["missing_structured_fields"] = _missing_structured_job_fields(payload)
    return payload


def _bounded_source_refs(values: Any, *, limit: int = 4) -> list[dict[str, Any] | str]:
    result: list[dict[str, Any] | str] = []
    seen: set[str] = set()
    for value in list(values or []):
        if isinstance(value, dict):
            reference = {
                str(key): value[key]
                for key in ("document_id", "source_block_id", "locator")
                if key in value and value[key] not in (None, "")
            }
            if isinstance(reference.get("locator"), dict):
                reference["locator"] = dict(reference["locator"])
            normalized = json.dumps(reference, ensure_ascii=False, sort_keys=True)
        else:
            reference = _bounded_text(value, RANKING_TERM_MAX_CHARS)
            normalized = reference.casefold()
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(reference)
        if len(result) >= limit:
            break
    return result

# ── constants ─────────────────────────────────────────────────────────────────
def _stable_json_fingerprint(payload: dict[str, Any]) -> str:
    payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()


def build_ai_score_contract_fingerprint(
    config: dict[str, Any], *, resolved_route: LlmRouting | None = None
) -> dict[str, Any]:
    customization = get_prompt_replacement_metadata("ranking_ai_score", config)
    model = get_ranking_ai_score_model(config)
    route = resolved_route
    if route is None:
        try:
            route = resolve_llm_routing("ranking_ai_score", model_fallback=model, runtime_config=config)
        except Exception:
            route = None
    payload = {
        "ai_score_model": get_ranking_ai_score_model(config),
        "ranking_request_max_chars": _ranking_request_max_chars(config),
        "route": {
            key: getattr(route, key, None)
            for key in ("provider", "base_url", "wire_api", "model", "timeout_seconds", "temperature", "configuration_revision", "model_record_id")
        },
        "prompt_schema_version": RANKING_AI_SCORE_PROMPT_SCHEMA_VERSION,
        "prompt_id": get_ranking_prompt_id(config),
        "prompt_customized": customization["customized"],
        "prompt_replacement_sha256": customization["replacement_sha256"],
        "prompt_replacement_char_count": customization["replacement_char_count"],
    }
    return {
        "payload": payload,
        "fingerprint": _stable_json_fingerprint(payload),
    }


def build_ai_score_input_fingerprint(
    job: dict[str, Any],
    candidate_summary: str,
    top_evidence: list[str],
    config: dict[str, Any],
    *,
    ranking_input: dict[str, Any] | None = None,
    resolved_route: LlmRouting | None = None,
) -> dict[str, Any]:
    request_record = build_ranking_request(
        job, candidate_summary, top_evidence, config,
        ranking_input=ranking_input, resolved_route=resolved_route,
    )
    payload = {
        "request": request_record["request_payload"],
        "route": request_record["route_payload"],
        "prompt": request_record["request"].prompt,
        "ranking_input": request_record.get("bounded_ranking_input") or {},
        "canonical_checksums": request_record.get("canonical_checksums") or {},
        "contract_fingerprint": build_ai_score_contract_fingerprint(config, resolved_route=resolved_route)["fingerprint"],
        "input_contract_version": RANKING_INPUT_CONTRACT_VERSION,
    }
    if isinstance(ranking_input, dict):
        ranking_input[_RESOLVED_RANKING_REQUEST_KEY] = {
            key: request_record[key]
            for key in (
                "request_payload",
                "route_payload",
                "bounded_ranking_input",
                "canonical_checksums",
                "prompt_truncated",
                "prompt_truncation_steps",
                "visibility_manifest",
                "request_max_chars",
                "fingerprint",
            )
        }
    return {
        "payload": payload,
        "fingerprint": _stable_json_fingerprint(payload),
        "request_record": request_record,
    }


def _ranking_evidence_text(item: Any) -> str:
    if not isinstance(item, dict):
        return str(item)
    fields = [
        _bounded_text(item.get("evidence_id"), RANKING_TERM_MAX_CHARS),
        _bounded_text(item.get("kind") or item.get("evidence_type"), RANKING_TERM_MAX_CHARS),
        _bounded_text(item.get("source_section"), RANKING_TERM_MAX_CHARS),
        _bounded_text(item.get("title"), RANKING_TERM_MAX_CHARS),
        _bounded_text(item.get("parent_id"), RANKING_TERM_MAX_CHARS),
        _bounded_text(item.get("parent_title"), RANKING_TERM_MAX_CHARS),
        _bounded_text(item.get("organization"), RANKING_TERM_MAX_CHARS),
        ", ".join(_bounded_values(item.get("skills"), limit=RANKING_MAX_SKILLS)),
        _bounded_text(
            item.get("scoring_context") or item.get("text"),
            RANKING_EVIDENCE_TEXT_MAX_CHARS,
        ),
        json.dumps(_bounded_source_refs(item.get("source_refs"), limit=4), ensure_ascii=False, sort_keys=True),
        _bounded_text(item.get("support_state"), RANKING_TERM_MAX_CHARS),
        _bounded_text(item.get("source_ref"), RANKING_TERM_MAX_CHARS),
    ]
    requirement_assessments = item.get("requirement_assessments")
    if isinstance(requirement_assessments, list) and requirement_assessments:
        fields.append(json.dumps(requirement_assessments, ensure_ascii=False, sort_keys=True))
    return " | ".join(value for value in fields if value)

def _ranking_priority_proof(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    assessments = item.get("requirement_assessments")
    if isinstance(assessments, dict):
        assessments = assessments.values()
    elif not isinstance(assessments, list):
        assessments = ()
    return any(
        isinstance(assessment, dict)
        and assessment.get("category") in {"required", "mandatory"}
        and (assessment.get("coverage_state") == "S" or assessment.get("contradiction"))
        for assessment in assessments
    ) or (
        item.get("support_state") == "supported"
        and bool(item.get("source_ref") or item.get("source_refs"))
    )


def _ranking_required_payload(payload: dict[str, Any], optional_fields: tuple[str, ...]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key not in optional_fields}


def _largest_fitting_prefix(size: int, fits: Callable[[int], bool]) -> int:
    """Return the largest fitting prefix. The empty prefix must already fit."""
    low, high = 0, size
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    return low


def _ranking_context_tokens(value: Any) -> set[str]:
    return set(re.findall(r"[^\W_][\w+#.]+", str(value).casefold()))


def _ranking_context_terms(payload: dict[str, Any]) -> set[str]:
    value = " ".join(
        str(payload.get(key) or "")
        for key in ("title", "required_skills", "technology_requirements", "responsibilities", "mandatory_clauses")
    )
    return _ranking_context_tokens(value) - {
        "the", "and", "for", "with", "from", "requirements", "required", "none",
    }


def _structured_payload(value: Any) -> dict[str, Any] | None:
    try:
        parsed = json.loads(str(value or ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None

def _serialize_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)

def _bound_job_summary(value: Any) -> tuple[str, bool, dict[str, Any], list[dict[str, Any]]]:
    raw = str(value or "")
    payload = _structured_payload(raw)
    if payload is None:
        metadata = {
            "raw_fields": ["job_requirements"],
            "selected_fields": ["job_requirements"],
            "rendered_fields": ["job_requirements"],
            "model_visible_fields": ["job_requirements"],
            "omitted_fields": [],
            "truncated_fields": [],
        }
        return raw, False, metadata, [{"job_requirements": raw}]
    bounded_payload = dict(payload)
    for key in ("required_skills", "technology_requirements", "preferred_skills", "language_requirements", "responsibilities"):
        values = bounded_payload.get(key)
        if isinstance(values, list):
            bounded_payload[key] = [
                str(item).strip()
                if not isinstance(item, dict)
                else {
                    field: str(field_value).strip()
                    for field, field_value in item.items()
                    if str(field_value or "").strip()
                }
                for item in values
                if isinstance(item, (dict, str, int, float))
            ]
    for key in ("title", "seniority", "job_family", "domain", "experience_level", "contract_type", "company_name"):
        if key in bounded_payload:
            bounded_payload[key] = _bounded_text(bounded_payload[key], RANKING_TERM_MAX_CHARS)
    if isinstance(bounded_payload.get("location"), dict):
        bounded_payload["location"] = {
            key: _bounded_text(value, RANKING_TERM_MAX_CHARS)
            for key, value in bounded_payload["location"].items()
            if value not in (None, "")
        }
    selected_fields = [key for key in bounded_payload if key in payload]
    metadata = {
        "raw_fields": sorted(str(key) for key in payload),
        "selected_fields": selected_fields,
        "rendered_fields": selected_fields,
        "model_visible_fields": selected_fields,
        "omitted_fields": [],
        "truncated_fields": [
            key for key in selected_fields if bounded_payload.get(key) != payload.get(key)
        ],
    }
    return _serialize_payload(bounded_payload), _serialize_payload(bounded_payload) != raw, metadata, [dict(bounded_payload)]

def _bound_candidate_summary(value: Any) -> tuple[str, bool, dict[str, Any], list[dict[str, Any]]]:
    raw = str(value or "")
    payload = _structured_payload(raw)
    if payload is None:
        metadata = {
            "raw_fields": ["candidate_summary"],
            "selected_fields": ["candidate_summary"],
            "rendered_fields": ["candidate_summary"],
            "model_visible_fields": ["candidate_summary"],
            "omitted_fields": [],
            "truncated_fields": [],
        }
        return raw, False, metadata, [{"candidate_summary": raw}]
    ordered_keys = (
        "skills",
        "languages",
        "employment",
        "projects",
        "achievements",
        "mandatory_facts",
        "mandatory_clauses",
        "education",
        "certifications",
        "years_experience",
        "target_role",
        "target_role_families",
        "seniority_target",
    )
    bounded_payload = {
        key: payload[key]
        for key in ordered_keys
        if key in payload
    }
    for key in ("skills", "languages", "employment", "projects", "achievements", "education", "certifications"):
        values = bounded_payload.get(key)
        if not isinstance(values, list):
            continue
        bounded_payload[key] = [
            {
                field: (
                    [str(entry).strip() for entry in field_value if str(entry or "").strip()]
                    if isinstance(field_value, list)
                    else str(field_value).strip()
                )
                for field, field_value in value.items()
                if field_value not in (None, "", [])
            }
            if isinstance(value, dict)
            else str(value).strip()
            for value in values
            if isinstance(value, (dict, str, int, float))
        ]

    def serialize(candidate_obj: dict[str, Any] | None = None) -> str:
        return _serialize_payload(bounded_payload if candidate_obj is None else candidate_obj)

    changed = bounded_payload != payload
    selected_fields = [key for key in bounded_payload if key in payload]
    metadata = {
        "raw_fields": sorted(str(key) for key in payload),
        "selected_fields": selected_fields,
        "rendered_fields": selected_fields,
        "model_visible_fields": selected_fields,
        "omitted_fields": [key for key in payload if key not in bounded_payload],
        "truncated_fields": [
            key for key in selected_fields if bounded_payload.get(key) != payload.get(key)
        ],
    }
    return serialize(), changed, metadata, [json.loads(serialize())]


def build_ranking_request(
    job: dict[str, Any],
    candidate_summary: str,
    top_evidence: list[Any],
    config: dict[str, Any],
    *,
    ranking_input: dict[str, Any] | None = None,
    resolved_route: LlmRouting | None = None,
) -> dict[str, Any]:
    from fitcv.embeddings import build_job_summary_text

    source = ranking_input or {}
    request_max_chars = _ranking_request_max_chars(config)

    fallback_omissions: dict[str, int] = {}
    if source.get("job_requirements"):
        jd_raw = source["job_requirements"]
    elif str(job.get("enrich_reuse_status") or "").strip() == "enrichment_fallback":
        raw_source_jd = _job_raw_description(job)
        has_job_identity = _has_mandatory_job_identity(job)
        if not raw_source_jd or not has_job_identity:
            fallback_omissions["job_enrichment_fallback"] = 1
            if not raw_source_jd:
                fallback_omissions["job_description_unavailable"] = 1
            if not has_job_identity:
                fallback_omissions["job_identity_missing"] = 1
            jd_raw = build_job_summary_text(job)
        else:
            jd_raw = _serialize_payload(_build_fallback_requirements_payload(job, raw_source_jd))
    else:
        jd_raw = build_job_summary_text(job)
    jd_summary, jd_summary_truncated, job_visibility, _job_variants = _bound_job_summary(jd_raw)

    candidate_text, candidate_summary_truncated, candidate_visibility, _candidate_variants = _bound_candidate_summary(
        source.get("candidate_summary") or candidate_summary
    )
    mandatory_omissions = {
        str(key): int(value or 0)
        for key, value in dict((source.get("contract_metadata") or {}).get("mandatory_omissions") or {}).items()
    }
    for key, value in fallback_omissions.items():
        mandatory_omissions[key] = max(int(mandatory_omissions.get(key) or 0), value)
    if any(value > 0 for value in mandatory_omissions.values()):
        visibility_manifest = {
            "job": {**job_visibility, "mandatory_omitted_fields": [key for key in mandatory_omissions if key.startswith("job_")]},
            "candidate": {**candidate_visibility, "mandatory_omitted_fields": [key for key in mandatory_omissions if key.startswith("candidate_")]},
            "evidence": {
                "raw_count": len(list(source.get("candidate_evidence") or top_evidence or [])),
                "selected_count": len(list(source.get("candidate_evidence") or top_evidence or [])),
                "rendered_count": 0,
                "model_visible_count": 0,
                "omitted_count": 0,
            },
            "mandatory_omissions": mandatory_omissions,
            "mandatory_core_complete": False,
        }
        exception_type = (
            RankingInputIncomplete
            if int(mandatory_omissions.get("job_enrichment_fallback") or 0) > 0
            else RankingInputBudgetExceeded
        )
        raise exception_type(
            "mandatory ranking facts were omitted before request bounding",
            visibility_manifest=visibility_manifest,
        )
    evidence = (
        list(source.get("candidate_evidence") or [])
        if "candidate_evidence" in source
        else list(top_evidence or [])
    )

    route = resolved_route or resolve_llm_routing("ranking_ai_score", runtime_config=config)
    prompt_id = str(source.get("_resolved_prompt_id") or get_ranking_prompt_id(config or {}))
    replacement_text = source.get("_resolved_replacement_text")
    if replacement_text is None:
        replacement_text = get_prompt_replacement("ranking_ai_score", config)
    base_request_payload = {
        "routing_part": "ranking_ai_score",
        "prompt": "",
        "response_mode": "json_object",
        "input_contract_version": RANKING_INPUT_CONTRACT_VERSION,
    }
    def serialized_request_size(prompt_value: str) -> int:
        return len(json.dumps({**base_request_payload, "prompt": prompt_value}, ensure_ascii=False))

    if serialized_request_size("") > request_max_chars:
        raise RankingInputBudgetExceeded(
            f"ranking request mandatory contract exceeds {request_max_chars:,} characters"
        )
    truncation_steps: list[str] = []
    if candidate_summary_truncated:
        truncation_steps.append("candidate_facts:field_aware_bound")

    def render_prompt(current_jd: str, current_candidate: str, current_evidence: list[str]) -> str:
        return build_scoring_prompt(
            current_jd,
            current_candidate,
            current_evidence,
            config=config,
            _resolved_prompt_id=prompt_id,
            _resolved_replacement_text=replacement_text,
        )

    selected_job = jd_summary
    selected_candidate = candidate_text
    evidence_texts = [_ranking_evidence_text(item) for item in evidence]
    visible_indices = list(range(len(evidence)))
    job_payload = _structured_payload(jd_summary)
    candidate_payload = _structured_payload(candidate_text)
    prompt = render_prompt(jd_summary, candidate_text, evidence_texts)
    if serialized_request_size(prompt) > request_max_chars:
        assessed_indices = set(source.get("_ranking_priority_evidence_indices") or [])
        protected = [
            index for index, item in enumerate(evidence)
            if index in assessed_indices or _ranking_priority_proof(item)
        ]
        protected_set = set(protected)
        supporting = [index for index in visible_indices if index not in protected_set]
        job_context = job_payload
        candidate_context = candidate_payload
        dense_json = False

        def context_text(payload: dict[str, Any]) -> str:
            if dense_json:
                return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            return _serialize_payload(payload)

        def job_text() -> str:
            return jd_summary if job_context is None else context_text(job_context)

        def candidate_text_at_budget() -> str:
            return candidate_text if candidate_context is None else context_text(candidate_context)

        def render_at(indices: list[int]) -> str:
            return render_prompt(
                job_text(), candidate_text_at_budget(), [evidence_texts[i] for i in indices]
            )

        prompt_cache: dict[tuple[int, ...], str] = {}

        def fits(indices: list[int]) -> bool:
            key = tuple(indices)
            if key not in prompt_cache:
                prompt_cache[key] = render_at(indices)
            return serialized_request_size(prompt_cache[key]) <= request_max_chars

        if not fits(protected):
            job_context = (
                _ranking_required_payload(job_payload, _RANKING_OPTIONAL_JOB_FIELDS)
                if job_payload is not None else None
            )
            candidate_context = (
                _ranking_required_payload(candidate_payload, _RANKING_OPTIONAL_CANDIDATE_FIELDS)
                if candidate_payload is not None else None
            )
            prompt_cache.clear()
            if not fits([]):
                # Removing JSON separator whitespace is lossless. Keep the
                # configured cap and all mandatory facts before refusing a job.
                dense_json = True
                prompt_cache.clear()
                truncation_steps.append("mandatory_core:dense_json")
            if not fits([]):
                raise RankingInputBudgetExceeded(
                    f"ranking request mandatory contract exceeds {request_max_chars:,} characters",
                    visibility_manifest={
                        "job": {**job_visibility, "rendered_fields": [], "model_visible_fields": []},
                        "candidate": {**candidate_visibility, "rendered_fields": [], "model_visible_fields": []},
                        "evidence": {
                            "raw_count": int(source.get("_ranking_evidence_pool_count", len(evidence))),
                            "selected_count": len(evidence),
                            "rendered_count": 0,
                            "model_visible_count": 0,
                            "omitted_count": len(evidence),
                        },
                        "mandatory_core_complete": False,
                    },
                )

            if not fits(protected):
                keep = _largest_fitting_prefix(len(protected), lambda count: fits(protected[:count]))
                protected = protected[:keep]

            # Spend only the remaining space on optional context. Preserve the usual
            # context and ordering on the fast path; under pressure prefer job-matching
            # records instead of retaining a fixed number from the profile.
            job_terms = _ranking_context_terms(job_payload or {})
            for scope, full, packed, fields in (
                ("job", job_payload, job_context, _RANKING_OPTIONAL_JOB_FIELDS),
                ("candidate", candidate_payload, candidate_context, _RANKING_OPTIONAL_CANDIDATE_FIELDS),
            ):
                if packed is None or full is None:
                    continue
                for field in fields:
                    if field not in full:
                        continue
                    value = full[field]
                    packed[field] = value
                    if serialized_request_size(render_at(protected)) <= request_max_chars:
                        continue
                    packed.pop(field)
                    if isinstance(value, list) and value:
                        ranked_context = (
                            sorted(value, key=lambda row: -len(job_terms & _ranking_context_tokens(row)))
                            if scope == "candidate" and job_terms else value
                        )

                        def fits_context(count: int) -> bool:
                            packed[field] = ranked_context[:count]
                            return serialized_request_size(render_at(protected)) <= request_max_chars

                        keep = _largest_fitting_prefix(len(ranked_context), fits_context)
                        if keep:
                            packed[field] = ranked_context[:keep]
                        else:
                            packed.pop(field, None)
                    truncation_steps.append(f"{scope}_optional:{field}")
            prompt_cache.clear()

        def indices_with_support(count: int) -> list[int]:
            return sorted([*protected, *supporting[:count]])

        keep_support = _largest_fitting_prefix(len(supporting), lambda count: fits(indices_with_support(count)))
        visible_indices = indices_with_support(keep_support)
        selected_job = job_text()
        selected_candidate = candidate_text_at_budget()
        prompt = render_at(visible_indices)
        if len(visible_indices) != len(evidence):
            truncation_steps.append(f"candidate_evidence:{len(evidence)}->{len(visible_indices)}")
    selected_evidence = [evidence[index] for index in visible_indices]
    visible_index_set = set(visible_indices)

    def final_visibility(metadata: dict[str, Any], original: dict[str, Any] | None, text: str) -> dict[str, Any]:
        rendered = _structured_payload(text)
        if rendered is None or original is None:
            return metadata
        return {
            **metadata,
            "rendered_fields": list(rendered),
            "model_visible_fields": list(rendered),
            "omitted_fields": [field for field in metadata["raw_fields"] if field not in rendered],
            "truncated_fields": [
                field for field in rendered
                if field in metadata["truncated_fields"] or rendered[field] != original.get(field)
            ],
            "omitted_record_counts": {
                field: len(value) - len(rendered.get(field) or [])
                for field, value in original.items()
                if isinstance(value, list) and len(value) > len(rendered.get(field) or [])
            },
        }

    request = LlmTaskRequest(routing_part="ranking_ai_score", prompt=prompt, response_mode="json_object")
    request_payload = {
        **base_request_payload,
        "prompt": prompt,
    }
    route_payload = {key: getattr(route, key) for key in ("provider", "base_url", "wire_api", "model", "timeout_seconds", "request_start_interval_secs", "auth_mode", "temperature", "model_record_id", "configuration_revision")}
    bounded_ranking_input = {
        key: value
        for key, value in source.items()
        if key in {"job_requirements", "candidate_summary", "candidate_evidence", "contract_metadata"}
    }
    return {
        "request": request,
        "route": route,
        "request_payload": request_payload,
        "request_max_chars": request_max_chars,
        "route_payload": route_payload,
        "bounded_ranking_input": bounded_ranking_input,
        "canonical_checksums": dict((source.get("contract_metadata") or {}).get("canonical_checksums") or {}),
        "prompt_truncated": bool(truncation_steps),
        "prompt_truncation_steps": truncation_steps,
        "visibility_manifest": {
            "job": final_visibility(job_visibility, job_payload, selected_job),
            "candidate": final_visibility(candidate_visibility, candidate_payload, selected_candidate),
            "evidence": {
                "raw_count": int(source.get("_ranking_evidence_pool_count", len(evidence))),
                "selected_count": len(evidence),
                "not_selected_count": max(0, int(source.get("_ranking_evidence_pool_count", len(evidence))) - len(evidence)),
                "rendered_count": len(selected_evidence),
                "model_visible_count": len(selected_evidence),
                "selected_ids": [
                    str(item.get("evidence_id") or "")
                    for item in selected_evidence
                    if isinstance(item, dict)
                ],
                "omitted_ids": [
                    str(item.get("evidence_id") or "")
                    for index, item in enumerate(evidence)
                    if index not in visible_index_set
                    and isinstance(item, dict) and str(item.get("evidence_id") or "").strip()
                ],
                "visible_indices": visible_indices,
                "omitted_count": max(0, len(evidence) - len(selected_evidence)),
            },
            "mandatory_omissions": mandatory_omissions,
            "mandatory_core_complete": not any(value > 0 for value in mandatory_omissions.values()),
        },
        "fingerprint": _stable_json_fingerprint({"request": request_payload, "route": route_payload}),
    }


def build_ranking_input_diagnostics(
    ranking_input: dict[str, Any] | None,
    request_record: dict[str, Any] | None = None,
    *,
    retrieval_metadata: dict[str, Any] | None = None,
    semantic_retrieval_provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return bounded, persisted diagnostics for the exact scorer handoff."""
    source = ranking_input or {}
    metadata = dict(source.get("contract_metadata") or {})
    evidence = [item for item in list(source.get("candidate_evidence") or []) if isinstance(item, dict)]
    request_payload = dict((request_record or {}).get("request_payload") or {})
    candidate_skill_count = 0
    visible_candidate_skills: list[str] = []
    candidate_summary_value = source.get("candidate_summary")
    if isinstance(candidate_summary_value, str):
        try:
            candidate_payload = json.loads(candidate_summary_value) or {}
            candidate_skills = list(candidate_payload.get("skills") or [])
            candidate_skill_count = len(candidate_skills)
            visible_candidate_skills = [
                _bounded_text(value, RANKING_TERM_MAX_CHARS)
                for value in candidate_skills[:RANKING_MAX_SKILLS]
                if _bounded_text(value, RANKING_TERM_MAX_CHARS)
            ]
        except (TypeError, ValueError, json.JSONDecodeError):
            candidate_skill_count = 0
    serialized_request = (
        len(json.dumps(request_payload, ensure_ascii=False, sort_keys=True))
        if request_payload
        else None
    )
    retrieval = dict(retrieval_metadata or {})
    # Requirement-aware shortlisting carries backend provenance on each job,
    # not in the legacy vector-retrieval summary consumed by this adapter.
    provenance = semantic_retrieval_provenance if isinstance(semantic_retrieval_provenance, dict) else {}
    observed_backend = provenance.get("embedding_backend")
    if isinstance(observed_backend, dict):
        retrieval["effective_embedding_backend_metadata"] = {
            key: observed_backend[key] for key in (
                "backend_id", "configured_model", "dimension", "model_revision",
                "preprocessing_version", "contract_fingerprint",
            ) if key in observed_backend
        }
        retrieval["semantic_retrieval_enabled"] = provenance.get("enabled")
        retrieval["semantic_retrieval_disabled_reason"] = provenance.get("disabled_reason")
        retrieval["semantic_retrieval_lexical_fallback_channels"] = list(provenance.get("lexical_fallback_channels") or [])
    assessment_input = retrieval.get("assessment_input")
    if isinstance(assessment_input, dict) and assessment_input.get("retrieval_strategy"):
        retrieval.setdefault("retrieval_strategy", assessment_input["retrieval_strategy"])
    backend_metadata = {
        key: retrieval[key]
        for key in (
            "retrieval_strategy",
            "requested_strategy",
            "effective_strategy",
            "backend_id",
            "embedding_backend_id",
            "requested_embedding_backend_id",
            "effective_embedding_backend_metadata",
            "configured_model",
            "dimension",
            "model_revision",
            "preprocessing_version",
            "contract_fingerprint",
            "semantic_retrieval_enabled",
            "semantic_retrieval_disabled_reason",
            "semantic_retrieval_lexical_fallback_channels",
        )
        if key in retrieval
    }
    evidence_manifest = dict(((request_record or {}).get("visibility_manifest") or {}).get("evidence") or {})
    if evidence_manifest:
        visible_count = int(evidence_manifest.get("model_visible_count", len(evidence)))
        visible_indices = evidence_manifest.get("visible_indices")
        original_evidence = list(source.get("candidate_evidence") or [])
        if isinstance(visible_indices, list):
            visible_evidence = [
                original_evidence[index] for index in visible_indices
                if isinstance(index, int) and 0 <= index < len(original_evidence)
                and isinstance(original_evidence[index], dict)
            ]
            selected_ids = list(evidence_manifest.get("selected_ids") or [])
            omitted_ids = list(evidence_manifest.get("omitted_ids") or [])
        else:
            visible_evidence = evidence[:visible_count]
            selected_ids = [str(item.get("evidence_id") or "") for item in visible_evidence] or list(
                evidence_manifest.get("selected_ids") or []
            )
            omitted_ids = [
                str(item.get("evidence_id") or "")
                for item in evidence[visible_count:]
                if str(item.get("evidence_id") or "").strip()
            ] or list(evidence_manifest.get("omitted_ids") or [])
        omitted_count = int(evidence_manifest.get("omitted_count", len(omitted_ids)))
    else:
        visible_evidence = evidence
        selected_ids = [str(item.get("evidence_id") or "") for item in visible_evidence]
        omitted_ids = []
        omitted_count = 0
    pre_render_omissions = dict(metadata.get("omitted_counts") or {})
    visible_omissions = dict(pre_render_omissions)
    if evidence_manifest:
        visible_omissions["evidence"] = int(pre_render_omissions.get("evidence") or 0) + omitted_count
    candidate_manifest = dict(((request_record or {}).get("visibility_manifest") or {}).get("candidate") or {})
    if candidate_manifest:
        visible_omissions["candidate_skills"] = int(pre_render_omissions.get("candidate_skills") or 0) + int(
            dict(candidate_manifest.get("omitted_record_counts") or {}).get("skills") or 0
        )
    return {
        "contract_version": str(metadata.get("version") or RANKING_INPUT_CONTRACT_VERSION),
        "semantic_policy_fingerprint": str(metadata.get("semantic_policy_fingerprint") or ""),
        "canonical_checksums": dict(metadata.get("canonical_checksums") or {}),
        "selected_evidence_ids": selected_ids,
        "selected_evidence_titles": [
            _bounded_text(item.get("parent_title") or item.get("title"), RANKING_TERM_MAX_CHARS)
            for item in visible_evidence
            if _bounded_text(item.get("parent_title") or item.get("title"), RANKING_TERM_MAX_CHARS)
        ],
        "selected_evidence_count": len(selected_ids),
        "omitted_evidence_ids": omitted_ids,
        "omitted_evidence_count": omitted_count,
        "candidate_skill_count": candidate_skill_count,
        # Compatibility field: this has always been a display sample, not the
        # number of skills transmitted to the scorer.
        "visible_candidate_skills": visible_candidate_skills,
        "visible_candidate_skills_is_sample": len(visible_candidate_skills) < candidate_skill_count,
        "candidate_skill_count_in_prompt": (
            max(0, candidate_skill_count - int(dict(((request_record or {}).get("visibility_manifest") or {}).get("candidate") or {}).get("omitted_record_counts", {}).get("skills", 0)))
            if "skills" in dict(((request_record or {}).get("visibility_manifest") or {}).get("candidate") or {}).get("model_visible_fields", []) else None
        ),
        "bounded_requirement_ids": [
            str(value)
            for value in list(metadata.get("requirement_ids") or [])[:RANKING_MAX_REQUIREMENT_IDS]
            if str(value).strip()
        ],
        "effective_backend_metadata": backend_metadata,
        "effective_retrieval_metadata": {
            key: backend_metadata[key]
            for key in (
                "retrieval_strategy",
                "requested_strategy",
                "effective_strategy",
                "backend_id",
                "embedding_backend_id",
                "requested_embedding_backend_id",
                "effective_embedding_backend_metadata",
                "semantic_retrieval_enabled",
                "semantic_retrieval_disabled_reason",
                "semantic_retrieval_lexical_fallback_channels",
            )
            if key in backend_metadata
        },
        "omitted_counts": visible_omissions,
        "pre_render_omitted_counts": pre_render_omissions,
        "mandatory_omissions": dict(metadata.get("mandatory_omissions") or {}),
        "mandatory_core_complete": not any(
            int(value or 0) > 0
            for value in dict(metadata.get("mandatory_omissions") or {}).values()
        ),
        "request_char_count": serialized_request,
        "request_max_chars": int((request_record or {}).get("request_max_chars") or RANKING_REQUEST_MAX_CHARS),
        "request_within_budget": serialized_request is None or serialized_request <= int((request_record or {}).get("request_max_chars") or RANKING_REQUEST_MAX_CHARS),
        "prompt_truncated": bool((request_record or {}).get("prompt_truncated")),
        "prompt_truncation_steps": list((request_record or {}).get("prompt_truncation_steps") or []),
        "visibility_manifest": dict((request_record or {}).get("visibility_manifest") or {}),
    }


# ── prompt construction ────────────────────────────────────────────────────────

def _render_scoring_prompt(
    jd_summary: str,
    candidate_summary: str,
    top_evidence: list[str],
    *,
    prompt_id: str,
    replacement_text: str | None,
) -> str:
    evidence_section = ""
    if top_evidence:
        bullets = "\n".join(f"  - {e}" for e in top_evidence)
        evidence_section = _RANKING_EVIDENCE_HEADING + bullets
    return render_prompt(
        prompt_id,
        {
            "jd_summary": jd_summary,
            "candidate_summary": candidate_summary,
            "evidence_section": evidence_section,
        },
        replacement_text=replacement_text,
    ).text


def build_scoring_prompt(
    jd_summary: str,
    candidate_summary: str,
    top_evidence: list[str],
    *,
    config: dict[str, Any] | None = None,
    _resolved_prompt_id: str | None = None,
    _resolved_replacement_text: str | None = None,
) -> str:
    """Build the structured reranking prompt for one job."""
    prompt_id = _resolved_prompt_id or get_ranking_prompt_id(config or {})
    replacement_text = (
        _resolved_replacement_text
        if _resolved_prompt_id is not None
        else get_prompt_replacement("ranking_ai_score", config)
    )
    return _render_scoring_prompt(
        jd_summary,
        candidate_summary,
        top_evidence,
        prompt_id=prompt_id,
        replacement_text=replacement_text,
    )


# ── response parsing ──────────────────────────────────────────────────────────


def ranking_candidate_facts_fingerprint(profile: dict[str, Any]) -> str:
    """Fingerprint the run-level candidate facts, not the per-job evidence pool."""
    return _stable_json_fingerprint({
        key: value for key, value in profile.items() if not str(key).startswith("_")
    })


def build_ranking_job_input(
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any] | None = None,
    *,
    candidate_facts_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Build bounded ranking-only input; retrieval projection stays separate."""
    policy = _semantic_policy(config)
    suppressed_aliases = suppressed_mandatory_clause_aliases(job.get("mandatory_clauses"))
    if suppressed_aliases:
        job = dict(job)
        for field in (
            "required_skills", "required_skills_canonical", "qualifications", "education_requirements",
            "education", "certification_requirements", "certifications", "employment_constraints",
        ):
            values = job.get(field)
            if isinstance(values, list):
                job[field] = [value for value in values if not is_suppressed_mandatory_alias(value, suppressed_aliases)]


    def bounded(values: Any, limit: int = 8) -> list[str]:
        return _bounded_values(values, limit=limit)

    def canonical_values(
        values: Any,
        limit: int = 8,
        *,
        preserve_full: bool = False,
    ) -> tuple[list[str], list[str]]:
        display: list[str] = []
        canonical: list[str] = []
        seen: set[str] = set()
        for value in list(values or []):
            text = str(value or "").strip() if preserve_full else _bounded_text(value, RANKING_TERM_MAX_CHARS)
            key = _canonical_skill(text, policy)
            if not text or not key or key in seen:
                continue
            seen.add(key)
            display.append(text)
            canonical.append(key)
            if len(display) >= limit:
                break
        return display, canonical

    def mandatory_clause_records(
        values: Any,
        fallback_values: tuple[tuple[str, Any], ...] = (),
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add_record(raw: Any, clause_type: str | None = None) -> None:
            if isinstance(raw, dict):
                if raw.get("source_grounding") == "unverified" or raw.get("required") is False:
                    return
                value = raw.get("value") or raw.get("text") or raw.get("requirement") or raw.get("name")
                current_type = raw.get("clause_type") or raw.get("type") or clause_type or "mandatory"
                normalized = raw.get("normalized_value") or _canonical_skill(value, policy)
                source_span = raw.get("source_span") or raw.get("source_spans")
                required = bool(raw.get("required", True))
            else:
                value = raw
                current_type = clause_type or "mandatory"
                normalized = _canonical_skill(value, policy)
                source_span = None
                required = True
            display = str(value or "").strip()
            normalized_text = str(normalized or "").strip()
            if not display or not normalized_text:
                return
            bounded_span = source_span
            if isinstance(source_span, dict):
                bounded_span = {
                    str(key): item
                    for key, item in source_span.items()
                    if item not in (None, "")
                }
            elif isinstance(source_span, list):
                bounded_span = [
                    dict(item) if isinstance(item, dict) else item
                    for item in source_span
                ]
            clause_id = str(raw.get("clause_id") or "") if isinstance(raw, dict) else ""
            if not clause_id:
                clause_id = f"{str(current_type).strip().lower()}:{_stable_json_fingerprint({'type': current_type, 'value': normalized_text})[:12]}"
            if clause_id in seen:
                return
            seen.add(clause_id)
            record = {
                "clause_id": clause_id,
                "clause_type": str(current_type).strip() or "mandatory",
                "value": display,
                "normalized_value": normalized_text,
                "required": required,
            }
            if bounded_span:
                record["source_span"] = bounded_span
            if isinstance(raw, dict):
                for key in ("occurrence_id", "compound_operator", "child_occurrence_ids", "compound_child", "qualifiers", "scope_kind", "skill_text"):
                    if raw.get(key):
                        record[key] = raw[key]
            records.append(record)

        for value in list(values or []):
            add_record(value)
        for clause_type, values_for_type in fallback_values:
            for value in list(values_for_type or []):
                add_record(value, clause_type)
        return records

    canonical_evidence_pool = profile.get("_projected_evidence_pool")
    if not isinstance(canonical_evidence_pool, list):
        canonical_evidence_pool = project_candidate_evidence(profile)
    source_attested = source_attested_skill_mode(job)
    required_values = list(job.get("required_skills_canonical") or job.get("required_skills") or [])
    technology_values = list(job.get("tech_stack_canonical") or job.get("tech_stack") or [])
    relevance_hints = list(dict.fromkeys([*required_values, *technology_values])) if source_attested else []
    if source_attested:
        # The structured clauses below are the authoritative mandatory facts.
        # Avoid handing the ranking model a second, flattened list of them.
        required_values, technology_values = [], []
    all_required_skills, required_canonical = canonical_values(
        required_values,
        limit=max(8, len(required_values)),
        preserve_full=True,
    )
    all_candidate_skills: list[str] = []
    candidate_skill_keys_seen: set[str] = set()
    for value in flatten_rankable_skills(profile):
        display = str(value).strip()
        canonical = _canonical_skill(display, policy)
        if not display or not canonical or canonical in candidate_skill_keys_seen:
            continue
        candidate_skill_keys_seen.add(canonical)
        all_candidate_skills.append(display)
    all_technology_requirements, technology_canonical = canonical_values(
        technology_values,
        limit=max(8, len(technology_values)),
        preserve_full=True,
    )
    technology_requirements = all_technology_requirements
    preferred_skills, preferred_canonical = canonical_values(
        job.get("preferred_skills_canonical") or job.get("preferred_skills")
    )
    priority_keys: dict[str, int] = {}
    for bucket, values in enumerate((required_canonical, technology_canonical, preferred_canonical)):
        for value in values:
            priority_keys.setdefault(value, bucket)
    for entity in job.get("required_skill_entities") or []:
        if isinstance(entity, dict):
            canonical = ranking_skill_key(entity.get("canonical") or entity.get("raw_text"), policy)
            if canonical:
                if source_attested:
                    priority_keys.setdefault(canonical, 2)
                else:
                    priority_keys[canonical] = 0
    prioritized_candidate_skills = sorted(
        all_candidate_skills,
        key=lambda skill: min(priority_keys.get(_canonical_skill(skill, policy), 3),
                              priority_keys.get(ranking_skill_key(skill, policy), 3)),
    )
    required_skills = all_required_skills
    candidate_skills = prioritized_candidate_skills
    matched_skills = [skill for skill in all_required_skills if compute_must_have_match(
        [skill], all_candidate_skills, {"semantic_policy": policy},
        required_skill_entities=job.get("required_skill_entities"),
    ) == 1.0]
    missing_skills = [skill for skill in all_required_skills if skill not in matched_skills]
    all_candidate_languages = [
        {"name": _bounded_text(item.get("name"), RANKING_TERM_MAX_CHARS), "level": _bounded_text(item.get("level"), RANKING_TERM_MAX_CHARS)}
        for item in list(profile.get("languages") or [])
        if isinstance(item, dict) and _bounded_text(item.get("name"), RANKING_TERM_MAX_CHARS)
    ]
    languages = all_candidate_languages
    def _compact_highlights(entries: Any, *, limit: int = 2, item_chars: int = 160) -> list[str]:
        texts: list[str] = []
        for entry in list(entries or []):
            raw_text = entry.get("text") if isinstance(entry, dict) else entry
            text = _bounded_text(raw_text, item_chars)
            if text and text not in texts:
                texts.append(text)
            if len(texts) >= limit:
                break
        return texts

    all_candidate_employment = []
    for item in list(profile.get("experiences") or []):
        if not isinstance(item, dict):
            continue
        emp_record: dict[str, Any] = {
            "role": _bounded_text(item.get("role"), RANKING_TERM_MAX_CHARS),
            "company": _bounded_text(item.get("company") or item.get("organization"), RANKING_TERM_MAX_CHARS),
            "start": _bounded_text(item.get("start"), 32),
            "end": _bounded_text(item.get("end"), 32),
        }
        highlights = _compact_highlights(item.get("evidence") or item.get("bullets"), limit=2, item_chars=160)
        if highlights:
            emp_record["highlights"] = highlights
        all_candidate_employment.append(emp_record)
    employment = all_candidate_employment
    raw_jd_text = _job_raw_description(job)
    bounded_raw_jd_text, raw_jd_truncated = _bound_raw_job_description(raw_jd_text)
    job_context_terms = [
        *all_required_skills,
        *all_technology_requirements,
        *relevance_hints,
        *preferred_skills,
        *list(job.get("responsibilities") or []),
        str(job.get("title") or ""),
        raw_jd_text[:600] if raw_jd_text else "",
    ]
    all_candidate_projects: list[dict[str, Any]] = []
    for item in list(profile.get("projects") or []):
        if not isinstance(item, dict):
            continue
        project_record: dict[str, Any] = {}
        for dst_key, src_val, cap in (
            ("name", item.get("name") or item.get("title"), RANKING_TERM_MAX_CHARS),
            ("context", item.get("context") or item.get("organization"), RANKING_TERM_MAX_CHARS),
            ("objective", item.get("description") or item.get("objective"), 220),
            ("business_value", item.get("business_value"), 220),
            ("start", item.get("start"), 32),
            ("end", item.get("end"), 32),
        ):
            bounded_val = _bounded_text(src_val, cap)
            if bounded_val:
                project_record[dst_key] = bounded_val
        methods = _bounded_values(item.get("method_tags") or item.get("methods"), limit=6)
        if methods:
            project_record["methods"] = methods
        technologies = _bounded_values(
            list(item.get("technology_tags") or item.get("tech_stack") or item.get("skills") or []),
            limit=RANKING_MAX_SKILLS,
        )
        if technologies:
            project_record["technologies"] = technologies
        achievements = _compact_highlights(item.get("highlights") or item.get("evidence"), limit=3, item_chars=160)
        if achievements:
            project_record["achievements"] = achievements
        if project_record:
            all_candidate_projects.append(project_record)
    mandatory_skill_keys = set(required_canonical) | set(technology_canonical)
    visible_candidate_skill_keys = {
        _canonical_skill(skill, policy)
        for skill in candidate_skills
    }
    job_language_values = [
        value for value in job_language_requirements(job)
        if not is_suppressed_mandatory_alias(value, suppressed_aliases, language=True)
    ]

    mandatory_candidate_skill_keys = {
        _canonical_skill(skill, policy)
        for skill in all_candidate_skills
        if _canonical_skill(skill, policy) in mandatory_skill_keys
    }
    job_clause_input = job.get("mandatory_clauses")
    if source_attested:
        # Keep ranking advisory, but never feed a mismatched model label as
        # the mandatory skill. The exact source witness remains authoritative,
        # with shared scope carried by the verified parent graph.
        source = str(job.get("description_cleaned") or job.get("description") or "")
        job_clause_input = []
        for raw in job.get("mandatory_clauses") or []:
            if (isinstance(raw, dict) and raw.get("source_grounding") == "verified"
                    and raw.get("clause_type") in {"required_skill", "technical"}
                    and (quote := exact_clause_quote(raw, source)) is not None):
                raw = {**raw, "value": quote, "normalized_value": " ".join(quote.casefold().split())}
                if raw.get("skill_text") and not literal_skill_mention(quote, str(raw["skill_text"])):
                    raw.pop("skill_text", None)
            job_clause_input.append(raw)
    job_mandatory_clauses = mandatory_clause_records(
        job_clause_input,
        (
            ("qualification", job.get("qualifications")),
            ("education", job.get("education_requirements") or job.get("education")),
            ("certification", job.get("certification_requirements") or job.get("certifications")),
            ("language", [
                value for value in job_language_values if not is_preferred_job_language(value)
            ]),
            ("employment_constraint", job.get("employment_constraints")),
        ),
    )
    is_enrichment_fallback = str(job.get("enrich_reuse_status") or "").strip() == "enrichment_fallback"
    has_job_identity = _has_mandatory_job_identity(job)
    fallback_unusable = is_enrichment_fallback and (not raw_jd_text or not has_job_identity)
    mandatory_omissions = {
        "job_required_skills": 0,
        "job_technology_requirements": 0,
        "job_language_requirements": 0,
        "job_mandatory_clauses": 0,
        "candidate_required_skills": 0,
        "candidate_languages": 0,
        "candidate_employment": 0,
        "candidate_education": 0,
        "candidate_certifications": 0,
        "candidate_mandatory_clauses": 0,
        "job_enrichment_fallback": int(fallback_unusable),
        **({"job_description_unavailable": 1} if is_enrichment_fallback and not raw_jd_text else {}),
        **({"job_identity_missing": 1} if is_enrichment_fallback and not has_job_identity else {}),
    }
    def requirement_tokens(value: Any) -> set[str]:
        stop_words = {"and", "the", "for", "with", "from", "this", "that", "required", "related"}
        return {
            token
            for token in re.findall(r"[a-z0-9+#]+", str(value or "").casefold())
            if len(token) >= 3 and token not in stop_words
        }

    def record_matches_requirement(
        record: dict[str, str],
        required_values: Any,
        fields: tuple[str, ...],
    ) -> bool:
        record_values = [
            _canonical_skill(record.get(field), policy)
            for field in fields
            if _canonical_skill(record.get(field), policy)
        ]
        record_text = " ".join(record_values)
        record_terms = requirement_tokens(record_text)
        for required_value in list(required_values or []):
            required_key = _canonical_skill(required_value, policy)
            if not required_key:
                continue
            if any(
                candidate == required_key
                or (len(candidate) >= 8 and (candidate in required_key or required_key in candidate))
                for candidate in record_values
            ):
                return True
            required_terms = requirement_tokens(required_value)
            overlap = record_terms & required_terms
            if len(overlap) >= max(2, math.ceil(len(record_terms) * 0.6)):
                return True
        return False

    def prioritize_records(values: Any, required_values: Any, fields: tuple[str, ...]) -> list[dict[str, str]]:
        records: list[dict[str, str]] = []
        for item in list(values or []):
            if not isinstance(item, dict):
                continue
            record = {
                key: _bounded_text(item.get(key), RANKING_TERM_MAX_CHARS)
                for key in fields
                if _bounded_text(item.get(key), RANKING_TERM_MAX_CHARS)
            }
            if record:
                records.append(record)
        return sorted(
            records,
            key=lambda record: (
                0
                if record_matches_requirement(record, required_values, fields)
                else 1
            ),
        )

    education_requirements = list(job.get("education_requirements") or job.get("education") or [])
    certification_requirements = list(job.get("certification_requirements") or job.get("certifications") or [])
    education = prioritize_records(
        profile.get("education"),
        education_requirements,
        ("degree", "field", "institution", "start", "end"),
    )
    certifications = prioritize_records(
        profile.get("certifications"),
        certification_requirements,
        ("name", "issuer", "date", "expires"),
    )
    candidate_mandatory_clauses = mandatory_clause_records(profile.get("mandatory_clauses"))
    mandatory_facts = {
        "education": [
            record for record in education
            if record_matches_requirement(record, education_requirements, ("degree", "field"))
        ],
        "certifications": [
            record for record in certifications
            if record_matches_requirement(record, certification_requirements, ("name", "issuer"))
        ],
        "mandatory_clauses": candidate_mandatory_clauses,
    }
    if all_candidate_projects:
        all_candidate_projects = sorted(
            all_candidate_projects,
            key=lambda proj: (
                0
                if record_matches_requirement(
                    {k: " ".join(v) if isinstance(v, list) else str(v) for k, v in proj.items()},
                    job_context_terms,
                    tuple(proj.keys()),
                )
                else 1
            ),
        )
    requirements = {
        "title": str(job.get("title") or "")[:160],
        "required_skills": required_skills,
        "qualifications": bounded(job.get("qualifications"), limit=16),
        "education_requirements": bounded(education_requirements, limit=16),
        "certification_requirements": bounded(certification_requirements, limit=16),
        "employment_constraints": bounded(job.get("employment_constraints"), limit=16),
        "mandatory_clauses": job_mandatory_clauses,
        "preferred_skills": preferred_skills,
        "seniority": str(job.get("seniority") or ""),
        "job_family": str(job.get("job_family") or ""),
        "domain": str(job.get("domain") or ""),
        "responsibilities": bounded(job.get("responsibilities")),
        "technology_requirements": technology_requirements,
        "language_requirements": [
            str(value).strip()
            for value in job_language_values
            if str(value).strip()
        ],
        "location": {"location_type": str(job.get("location_type") or ""), "actual_location": job.get("actual_location") or job.get("location") or None},
        "years_experience_min": job.get("years_experience_min"),
        "years_experience_max": job.get("years_experience_max"),
        **({
            "skill_relevance_hints": _bounded_values(relevance_hints, limit=24),
            "skill_scope_note": "Skill relevance hints are not independent mandatory requirements or proof. Use source-attested mandatory clauses with their logical operators and qualifiers.",
        } if source_attested else {
            "skill_coverage": {
                "matched": matched_skills[:8],
                "missing": missing_skills[:8],
                "matched_count": len(matched_skills),
                "required_count": len(all_required_skills),
            },
        }),
        **{
            key: _bounded_text(job.get(key), RANKING_TERM_MAX_CHARS)
            for key in ("experience_level", "contract_type", "company_name")
            if _bounded_text(job.get(key), RANKING_TERM_MAX_CHARS)
        },
    }
    # This targeted advisory is part of the rendered JD summary. Only the
    # affected training packet gains the guidance, without changing the
    # default prompt hash or adding screening or numeric ranking rules.
    pathway_context = training_track_ranking_context(job, junior_training_track_context(profile))
    if pathway_context:
        requirements["opportunity_pathway_context"] = pathway_context
    # Reuse the existing bounded ranking review channel. Missing candidate-zone
    # source blocks are NOT asserted to be mandatory requirements, and never
    # gate screening. Ranking receives the actual source words as review data.
    raw_clauses = [row for row in job.get("mandatory_clauses") or [] if isinstance(row, dict)]
    fresh_source = any(row.get("scope_kind") or any(span.get("source_block_id") for span in row.get("source_spans", [])
                                                   if isinstance(span, dict)) for row in raw_clauses)
    review_source = str(job.get("description_cleaned") or job.get("description") or raw_jd_text)
    if source_attested or fresh_source or any(str(w).startswith("coverage_warning:unquoted_candidate_blocks:")
                           for w in job.get("enrichment_diagnostics") or []):
        block_ids = unquoted_candidate_block_ids(review_source, raw_clauses, require_complete=source_attested)
    else:
        block_ids = []
    if job.get("shortlist_extraction_confidence") == "uncertain" or block_ids:
        reasons = bounded(job.get("shortlist_uncertainty_reasons"), limit=4)
        source_clauses = _bounded_values(job.get("shortlist_unverified_source_clauses"), limit=2, item_chars=220)
        if block_ids:
            reasons = ["unquoted_candidate_source_blocks", *reasons][:4]
            blocks = source_blocks(review_source)
            # Do not cut a clause in the middle and detach its qualifiers.
            reviewed_texts = [review_source[blocks[block_id].start:blocks[block_id].end].strip()
                              for block_id in block_ids if blocks[block_id].end - blocks[block_id].start <= 350]
            source_clauses = list(dict.fromkeys([*reviewed_texts, *source_clauses]))[:4]
        requirements["extraction_uncertainty"] = {
            "status": "incomplete_or_unverified",
            "reasons": reasons,
            **({"unquoted_candidate_block_count": len(block_ids),
                "source_review_note": "Unverified source context only; assess its modality and scope. Do not treat every line as mandatory or language as an eligibility gate."}
               if block_ids else {}),
        }
        if source_clauses:
            requirements["unverified_source_clauses"] = source_clauses
    if is_enrichment_fallback and not fallback_unusable:
        requirements["enrichment_status"] = "enrichment_fallback"
        requirements["missing_structured_fields"] = _missing_structured_job_fields(requirements)
        requirements["source_job_description"] = bounded_raw_jd_text
        requirements["source_job_description_truncated"] = raw_jd_truncated
    candidate = {
        "skills": candidate_skills,
        "years_experience": profile.get("years_experience"),
        "target_role": str((profile.get("preferences") or {}).get("target_role") or ""),
        "target_role_families": _bounded_values((profile.get("preferences") or {}).get("role_families"), limit=12),
        "seniority_target": _bounded_text((profile.get("preferences") or {}).get("seniority_target"), RANKING_TERM_MAX_CHARS),
        "languages": languages,
        "employment": employment,
        **({"projects": all_candidate_projects} if all_candidate_projects else {}),
        "education": education,
        "certifications": certifications,
        "mandatory_facts": mandatory_facts,
        "mandatory_clauses": candidate_mandatory_clauses,
    }
    serialized_requirements = json.dumps(requirements, ensure_ascii=False, sort_keys=True)
    serialized_candidate = json.dumps(candidate, ensure_ascii=False, sort_keys=True)
    resolved_prompt_id = get_ranking_prompt_id(config or {})
    resolved_replacement_text = get_prompt_replacement("ranking_ai_score", config)
    def empty_request_size(job_text: str, candidate_text: str) -> int:
        return len(json.dumps({
            "routing_part": "ranking_ai_score",
            "prompt": build_scoring_prompt(
                _bound_job_summary(job_text)[0], _bound_candidate_summary(candidate_text)[0], [], config=config,
                _resolved_prompt_id=resolved_prompt_id,
                _resolved_replacement_text=resolved_replacement_text,
            ),
            "response_mode": "json_object",
            "input_contract_version": RANKING_INPUT_CONTRACT_VERSION,
        }, ensure_ascii=False))

    request_budget = _ranking_request_max_chars(config)
    base_request_size = empty_request_size(serialized_requirements, serialized_candidate)
    def project_evidence(item: dict[str, Any]) -> dict[str, Any]:
        requirement_assessments = item.get("requirement_assessments")
        visible_assessments = []
        if isinstance(requirement_assessments, dict):
            for assessment in requirement_assessments.values():
                if not isinstance(assessment, dict) or not assessment.get("canonical_match"):
                    continue
                requirement = _bounded_text(assessment.get("requirement"), RANKING_TERM_MAX_CHARS)
                if not requirement:
                    continue
                visible_assessments.append({
                    "requirement": requirement,
                    "coverage_state": _bounded_text(assessment.get("coverage_state"), 1),
                    "qualifier_status": _bounded_text(
                        assessment.get("qualifier_status"), RANKING_TERM_MAX_CHARS
                    ),
                    "supporting_qualifiers": _bounded_values(
                        assessment.get("supporting_qualifiers"), limit=RANKING_MAX_SKILLS
                    ),
                    "contradicting_qualifiers": _bounded_values(
                        assessment.get("contradicting_qualifiers"), limit=RANKING_MAX_SKILLS
                    ),
                    "contradiction": bool(assessment.get("contradiction")),
                    "qualifier_failure": bool(assessment.get("qualifier_failure")),
                    "unmet_qualifiers": _bounded_values(
                        assessment.get("unmet_qualifiers"), limit=RANKING_MAX_SKILLS
                    ),
                    "unmet_parts": _bounded_values(assessment.get("unmet_parts"), limit=RANKING_MAX_SKILLS),
                    "professional_evidence_required": bool(
                        assessment.get("professional_evidence_required")
                    ),
                })
        excerpt = build_evidence_excerpt(item, job, semantic_policy=policy)
        return {
            "evidence_id": str(item.get("evidence_id") or ""),
            "kind": str(item.get("kind") or ""),
            "title": _bounded_text(item.get("title"), RANKING_TERM_MAX_CHARS),
            "text": _bounded_text(excerpt, RANKING_EVIDENCE_TEXT_MAX_CHARS),
            "source_section": _bounded_text(item.get("source_section"), RANKING_TERM_MAX_CHARS),
            "parent_id": _bounded_text(item.get("parent_id"), RANKING_TERM_MAX_CHARS),
            "parent_title": _bounded_text(item.get("parent_title"), RANKING_TERM_MAX_CHARS),
            "organization": _bounded_text(item.get("organization"), RANKING_TERM_MAX_CHARS),
            "scoring_context": _bounded_text(excerpt, RANKING_EVIDENCE_TEXT_MAX_CHARS),
            "support_state": _bounded_text(item.get("support_state"), RANKING_TERM_MAX_CHARS),
            "requirement_assessments": visible_assessments,
            "source_refs": _bounded_source_refs(item.get("source_refs"), limit=4),
            "source_ref": _bounded_text(item.get("source_ref"), RANKING_TERM_MAX_CHARS),
            "skills": _bounded_values(item.get("skills"), limit=RANKING_MAX_SKILLS),
        }
    packed_by_id: dict[int, dict[str, Any]] = {}

    def packed_evidence_cost(packed: dict[str, Any]) -> int:
        rendered = "  - " + _ranking_evidence_text(packed) + "\n"
        return len(json.dumps(rendered, ensure_ascii=False)) - 2

    def evidence_cost(item: dict[str, Any]) -> int:
        key = id(item)
        if key not in packed_by_id:
            packed_by_id[key] = project_evidence(item)
        return packed_evidence_cost(packed_by_id[key])

    # Keep normal-size requests on the original evidence budget. Borrow room from
    # optional context when shortlisted proof cannot fit against the original budget.
    heading_cost = len(json.dumps(_RANKING_EVIDENCE_HEADING, ensure_ascii=False)) - 2
    available_for_evidence = max(0, request_budget - base_request_size - heading_cost)
    proof_size = 0
    if base_request_size <= request_budget:
        for row in canonical_evidence_pool:
            if _ranking_priority_proof(row):
                proof_size += evidence_cost(row)
                if proof_size > available_for_evidence:
                    break
    full_context_fits = base_request_size <= request_budget
    using_compact_trial = not full_context_fits or proof_size > available_for_evidence
    trial_budget = available_for_evidence
    if using_compact_trial:
        compact_size = empty_request_size(
            json.dumps(_ranking_required_payload(requirements, _RANKING_OPTIONAL_JOB_FIELDS), ensure_ascii=False, sort_keys=True),
            json.dumps(_ranking_required_payload(candidate, _RANKING_OPTIONAL_CANDIDATE_FIELDS), ensure_ascii=False, sort_keys=True),
        )
        trial_budget = max(0, request_budget - compact_size - heading_cost)

    projected_evidence = select_ranking_evidence(
        canonical_evidence_pool, job, limit=None,
        max_characters=trial_budget, semantic_policy=policy,
        character_cost=evidence_cost,
    )
    if using_compact_trial and full_context_fits:
        # The pool sum only probes for pressure. Use the proof the selector
        # actually picked to decide whether compact context is needed.
        proof_indices = {
            index for index, row in enumerate(projected_evidence) if _ranking_priority_proof(row)
        }
        remaining = available_for_evidence - sum(evidence_cost(projected_evidence[i]) for i in proof_indices)
        if remaining >= 0:
            kept = []
            for index, row in enumerate(projected_evidence):
                if index in proof_indices:
                    kept.append(row)
                elif (cost := evidence_cost(row)) <= remaining:
                    kept.append(row)
                    remaining -= cost
            projected_evidence = kept
    evidence = [
        packed_by_id.get(id(item)) or project_evidence(item)
        for item in projected_evidence
        if isinstance(item, dict)
    ]
    contract_metadata = {
        "version": RANKING_INPUT_CONTRACT_VERSION,
        "semantic_policy_fingerprint": str(policy.get("policy_fingerprint") or ""),
        "canonical_checksums": {
            "job_requirements": _stable_json_fingerprint(requirements),
            "candidate_facts": _stable_json_fingerprint(candidate),
            "job_requirements_complete": _stable_json_fingerprint({
                key: job.get(key)
                for key in (
                    "title", "required_skills", "required_skills_canonical",
                    "preferred_skills", "preferred_skills_canonical", "tech_stack",
                    "tech_stack_canonical", "language_requirements", "required_languages", "languages",
                    "location", "actual_location", "location_type", "years_experience_min",
                    "years_experience_max", "seniority", "job_family", "domain",
                    "responsibilities",
                    "qualifications", "education_requirements", "certification_requirements",
                    "certifications", "employment_constraints", "mandatory_clauses",
                )
                if key in job
            }),
            "candidate_facts_complete": candidate_facts_fingerprint or ranking_candidate_facts_fingerprint(profile),
        },
        "omitted_counts": {
            "candidate_skills": max(0, len(all_candidate_skills) - len(candidate_skills)),
            "evidence": max(0, len(projected_evidence) - len(evidence)),
        },
        "mandatory_omissions": mandatory_omissions,
        "requirement_ids": [
            *[f"required:{index}" for index in range(len(required_skills))],
            *[f"technology:{index}" for index in range(len(technology_requirements))],
            *[f"preferred:{index}" for index in range(len(preferred_skills))],
            *[f"responsibility:{index}" for index in range(len(requirements["responsibilities"]))],
            *[f"mandatory:{record['clause_id']}" for record in job_mandatory_clauses],
        ],
    }
    return {
        "job_requirements": serialized_requirements,
        "candidate_summary": serialized_candidate,
        "candidate_evidence": evidence,
        "contract_metadata": contract_metadata,
        "_ranking_evidence_pool_count": len(canonical_evidence_pool),
        "_ranking_priority_evidence_indices": [
            index for index, item in enumerate(projected_evidence) if _ranking_priority_proof(item)
        ],
        "_resolved_prompt_id": resolved_prompt_id,
        "_resolved_replacement_text": resolved_replacement_text,
    }


def parse_score_response(response_text: str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Parse and validate the model's JSON scoring response.

    Handles:
    - Valid JSON
    - Markdown-fenced JSON (```json ... ```)
    - Legacy fit_label → retained only as migration diagnostics
    - Score must be finite and within [0, 1]
    - Malformed JSON → explicit invalid score state

    Returns:
        Dict with score fields plus optional legacy label diagnostics.
    """
    _defaults: dict[str, Any] = {
        "ai_score": None,
        "legacy_model_fit_label": None,
        "score_reasoning": "",
        "matched_strengths": [],
        "key_risks": [],
        "score_status": SCORE_STATUS_INVALID,
        "failure_code": None,
        "diagnostics": [],
    }

    def _failure(code: str, reasoning: str) -> dict[str, Any]:
        failed = _defaults.copy()
        failed["score_reasoning"] = reasoning
        failed["parser_status"] = code
        failed["failure_code"] = code
        return failed

    # Strip markdown fences if present
    text = response_text.strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", text)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        logger.warning("parse_score_response: malformed JSON — returning defaults")
        return _failure("malformed_json", "Scoring response parse failure: malformed_json")

    if not isinstance(data, dict):
        return _failure("non_object_payload", "Scoring response parse failure: non_object_payload")

    if "ai_score" not in data or data.get("ai_score") is None:
        return _failure("missing_ai_score", "Scoring response parse failure: missing_ai_score")
    if isinstance(data.get("ai_score"), bool):
        return _failure("invalid_ai_score", "Scoring response parse failure: invalid_ai_score")
    try:
        raw_score = float(data["ai_score"])
    except (TypeError, ValueError):
        return _failure("invalid_ai_score", "Scoring response parse failure: invalid_ai_score")
    if not math.isfinite(raw_score) or not 0.0 <= raw_score <= 1.0:
        return _failure("invalid_ai_score", "Scoring response parse failure: invalid_ai_score")
    legacy_label = str(data.get("fit_label") or "").lower().strip()
    metadata_diagnostics: list[dict[str, Any]] = []
    normalized_metadata: dict[str, Any] = {}
    expected_types = {
        "score_reasoning": str,
        "matched_strengths": list,
        "key_risks": list,
    }
    for field, expected_type in expected_types.items():
        if field not in data:
            metadata_diagnostics.append(
                normalize_diagnostic(
                    code="ranking_metadata_missing",
                    source="ranking_parser",
                    facts={"field": field, "expected_type": expected_type.__name__},
                )
            )
            normalized_metadata[field] = "" if expected_type is str else []
            continue
        value = data.get(field)
        if not isinstance(value, expected_type):
            metadata_diagnostics.append(
                normalize_diagnostic(
                    code="ranking_metadata_invalid_type",
                    source="ranking_parser",
                    facts={
                        "field": field,
                        "expected_type": expected_type.__name__,
                        "observed_type": type(value).__name__,
                    },
                )
            )
            normalized_metadata[field] = "" if expected_type is str else []
        else:
            normalized_metadata[field] = value

    return {
        "ai_score": raw_score,
        "legacy_model_fit_label": legacy_label if legacy_label in VALID_FIT_LABELS else None,
        **normalized_metadata,
        "score_status": SCORE_STATUS_VALID,
        "failure_code": None,
        "missing_fields": [
            item["facts"]["field"]
            for item in metadata_diagnostics
            if item["code"] == "ranking_metadata_missing"
        ],
        "diagnostics": metadata_diagnostics,
        "parser_status": "ok",
    }


# ── integration: score one job ────────────────────────────────────────────────

def _execute_ranking_runtime(
    job: dict[str, Any],
    candidate_summary: str,
    top_evidence: list[str],
    config: dict[str, Any],
    *,
    adapter: LlmAdapter | None = None,
    ranking_request: dict[str, Any] | None = None,
    resolved_route: LlmRouting | None = None,
    transport_pool: LlmTransportPool | None = None,
    cancellation_callback: Callable[[], None] | None = None,
) -> LlmRuntimeResult:
    if cancellation_callback is not None:
        cancellation_callback()
    record = ranking_request or build_ranking_request(job, candidate_summary, top_evidence, config, resolved_route=resolved_route)
    request = record["request"]

    def _parser(response: LlmAdapterResponse) -> dict[str, Any]:
        return parse_score_response(response.raw_text, config=config)

    def _validator(value: Any) -> LlmValidationResult:
        required_fields = {
            "ai_score",
            "legacy_model_fit_label",
            "score_reasoning",
            "matched_strengths",
            "key_risks",
            "parser_status",
            "score_status",
            "failure_code",
        }
        errors: list[str] = []
        if not isinstance(value, dict) or not required_fields.issubset(value):
            errors.append("Ranking parser returned invalid contract.")
        elif value.get("score_status") != SCORE_STATUS_VALID:
            errors.append(f"Ranking score is {value.get('score_status')!r}.")
        elif not isinstance(value.get("ai_score"), (int, float)) or isinstance(value.get("ai_score"), bool):
            errors.append("Ranking parser returned no finite numeric ai_score.")
        elif not math.isfinite(float(value["ai_score"])) or not 0.0 <= float(value["ai_score"]) <= 1.0:
            errors.append("Ranking parser returned ai_score outside [0.0, 1.0].")
        is_valid = not errors
        return LlmValidationResult(
            valid=is_valid,
            errors=errors,
            details={},
        )

    return execute_llm_task(
        request,
        parser=_parser,
        validator=_validator,
        adapter=adapter,
        resolved_route=record["route"],
        transport_pool=transport_pool,
        retry_policy=dict((config.get("runtime_inputs") or {}).get("system_settings_snapshot") or {}),
        **({"cancellation_callback": cancellation_callback} if cancellation_callback is not None else {}),
    )


def _ranking_result_to_row(job: dict[str, Any], result: LlmRuntimeResult) -> dict[str, Any]:
    value = dict(result.parsed_value) if isinstance(result.parsed_value, dict) else {}
    failure = result.failure
    if result.status != "succeeded" or failure is not None:
        if failure is None:
            failure = LlmRuntimeFailure(
                stage="validate",
                code="validation_error",
                message="Ranking runtime returned no parsed value.",
            )
        if failure.stage in {"adapter", "routing"}:
            score_status = SCORE_STATUS_UNSCORED
            failure_code = "timeout" if failure.code == "adapter_timeout" else "provider_failure"
        elif failure.stage == "parse":
            score_status = SCORE_STATUS_INVALID
            failure_code = str(value.get("failure_code") or "parser_failure")
        else:
            score_status = SCORE_STATUS_INVALID
            failure_code = str(value.get("failure_code") or "validation_failure")
        value.update(
            {
                "ai_score": None,
                "score_status": score_status,
                "failure_code": failure_code,
                "score_reasoning": str(value.get("score_reasoning") or failure.message),
                "matched_strengths": list(value.get("matched_strengths") or []),
                "key_risks": list(value.get("key_risks") or []),
                "legacy_model_fit_label": None,
                "parser_status": str(value.get("parser_status") or failure.code),
                "retry_eligible": bool(failure.retryable),
            }
        )
    else:
        value["retry_eligible"] = False
    value["job_url"] = str(job.get("job_url", ""))
    for identity_field in ("run_job_id", "raw_job_fingerprint", "source_job_url"):
        if job.get(identity_field) not in (None, ""):
            value[identity_field] = job[identity_field]
    return value


def score_job(
    job: dict[str, Any],
    candidate_summary: str,
    top_evidence: list[str],
    config: dict[str, Any],
    *,
    ranking_request: dict[str, Any] | None = None,
    resolved_route: LlmRouting | None = None,
    transport_pool: LlmTransportPool | None = None,
    cancellation_callback: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Score one job through shared LLM runtime."""
    return _ranking_result_to_row(
        job,
        _execute_ranking_runtime(
            job,
            candidate_summary,
            top_evidence,
            config,
            ranking_request=ranking_request,
            resolved_route=resolved_route,
            transport_pool=transport_pool,
            **({"cancellation_callback": cancellation_callback} if cancellation_callback is not None else {}),
        ),
    )


# ── integration: score shortlist ─────────────────────────────────────────────

def run_ai_scoring(
    shortlist: list[dict[str, Any]],
    candidate_summary: str,
    config: dict[str, Any],
    top_n: int | None = None,
    *,
    runtime_observation_callback: Callable[[dict[str, Any]], None] | None = None,
    ranking_inputs: dict[str, dict[str, Any]] | list[dict[str, Any]] | None = None,
    resolved_route: LlmRouting | None = None,
    transport_pool: LlmTransportPool | None = None,
    cancellation_callback: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    """Score at most top_n shortlisted jobs.

    top_n defaults to config["pipeline"]["ai_score_top_n"] (50 if missing).
    shortlist: list of job dicts from VECTOR_SEARCH (must include job_url and
               structured JD fields). Each item may optionally include
               "top_evidence" (list[str]).
    A prepared input list is aligned to the submitted shortlist, including jobs
    with no reuse identity. Legacy callers may pass an identity-keyed mapping.

    Requires routed OpenAI-compatible provider config and API key.
    """
    effective_top_n = (
        top_n
        if top_n is not None
        else int((config.get("pipeline") or {}).get("ai_score_top_n") or config.get("rerank_top_n", 50))
    )
    ranking_concurrency = get_stage_runtime_concurrency(
        config,
        stage="ranking",
        default=1,
    )
    selected_jobs = shortlist[:effective_top_n]
    if isinstance(ranking_inputs, list) and len(ranking_inputs) != len(shortlist):
        raise ValueError("Prepared ranking inputs must match the submitted shortlist")
    transport_pool = transport_pool or get_llm_transport_pool()

    def _score_single(input_index: int, job: dict[str, Any]) -> dict[str, Any]:
        cancelled: BaseException | None = None

        def check_cancelled() -> None:
            nonlocal cancelled
            if cancellation_callback is not None:
                try:
                    cancellation_callback()
                except BaseException as exc:
                    cancelled = exc
                    raise

        check_cancelled()
        cancel_kwargs = {"cancellation_callback": check_cancelled} if cancellation_callback is not None else {}
        ranking_input_source = job.get("ranking_input") or {}
        if isinstance(ranking_inputs, list):
            ranking_input_source = ranking_inputs[input_index]
        elif ranking_inputs:
            ranking_input_source = next(
                (ranking_inputs[key] for key in job_identity_index_keys(job) if key in ranking_inputs),
                ranking_input_source,
            )
        ranking_input = dict(ranking_input_source)
        resolved_request_snapshot = ranking_input.pop(_RESOLVED_RANKING_REQUEST_KEY, None)
        if "candidate_evidence" in ranking_input:
            top_evidence = list(ranking_input.get("candidate_evidence") or [])
        else:
            top_evidence = list(job.get("top_evidence", []) or [])
        scoring_candidate_summary = str(ranking_input.get("candidate_summary") or candidate_summary)
        try:
            if isinstance(resolved_request_snapshot, dict):
                request_payload = dict(resolved_request_snapshot["request_payload"])
                route_payload = dict(resolved_request_snapshot["route_payload"])
                request_record = {
                    **resolved_request_snapshot,
                    "request": LlmTaskRequest(
                        routing_part=str(request_payload["routing_part"]),
                        prompt=str(request_payload["prompt"]),
                        response_mode=str(request_payload["response_mode"]),
                    ),
                    "route": LlmRouting(**route_payload),
                }
            else:
                request_record = build_ranking_request(job, scoring_candidate_summary, top_evidence, config, ranking_input=ranking_input, resolved_route=resolved_route)
            check_cancelled()
            if runtime_observation_callback is None:
                score_row = score_job(
                    job=job,
                    candidate_summary=scoring_candidate_summary,
                    top_evidence=top_evidence,
                    config=config,
                    ranking_request=request_record,
                    resolved_route=request_record["route"],
                    transport_pool=transport_pool,
                    **cancel_kwargs,
                )
                check_cancelled()
                score_row["ranking_input_diagnostics"] = build_ranking_input_diagnostics(
                    ranking_input,
                    request_record,
                )
                return score_row
            result = _execute_ranking_runtime(
                job, scoring_candidate_summary, top_evidence, config,
                ranking_request=request_record, transport_pool=transport_pool, **cancel_kwargs,
            )
            check_cancelled()
            identity_keys = job_identity_keys(job)
            try:
                runtime_observation_callback(
                    {
                        "contract_version": "llm_runtime_observation_v1",
                        "scope_key": str(
                            job.get("raw_job_fingerprint")
                            or (identity_keys[0] if identity_keys else "")
                        ),
                        "input_index": input_index,
                        "invocation_index": 1,
                        "evidence": project_llm_runtime_evidence(result),
                    }
                )
            except Exception:  # noqa: BLE001
                logger.warning("ranking runtime observation callback failed", exc_info=True)
            score_row = _ranking_result_to_row(job, result)
            score_row["ranking_input_diagnostics"] = build_ranking_input_diagnostics(
                ranking_input,
                request_record,
            )
            return score_row
        except RankingInputBudgetExceeded as exc:
            check_cancelled()
            return {
                "job_url": str(job.get("job_url", "")),
                **{
                    field_name: job[field_name]
                    for field_name in ("run_job_id", "raw_job_fingerprint", "source_job_url")
                    if job.get(field_name) not in (None, "")
                },
                "ai_score": None, "legacy_model_fit_label": None,
                "score_status": SCORE_STATUS_UNSCORED,
                "failure_code": exc.failure_code,
                "retry_eligible": False,
                "score_reasoning": f"Scoring error: {exc}",
                "matched_strengths": [], "key_risks": [],
                "parser_status": exc.failure_code,
                "ranking_input_diagnostics": {
                    "contract_version": RANKING_INPUT_CONTRACT_VERSION,
                    "request_within_budget": False,
                    "request_max_chars": _ranking_request_max_chars(config),
                    "prompt_truncated": True,
                    "prompt_truncation_steps": ["mandatory_core_did_not_fit"],
                    "mandatory_omissions": dict(exc.visibility_manifest.get("mandatory_omissions") or {}),
                    "visibility_manifest": exc.visibility_manifest,
                },
            }
        except Exception as exc:  # noqa: BLE001
            if exc is cancelled:
                raise
            check_cancelled()
            return {
                "job_url": str(job.get("job_url", "")),
                **{
                    field_name: job[field_name]
                    for field_name in ("run_job_id", "raw_job_fingerprint", "source_job_url")
                    if job.get(field_name) not in (None, "")
                },
                "ai_score": None, "legacy_model_fit_label": None,
                "score_status": SCORE_STATUS_UNSCORED,
                "failure_code": "provider_failure",
                "retry_eligible": False,
                "score_reasoning": f"Scoring error: {exc}",
                "matched_strengths": [], "key_risks": [],
                "parser_status": "runtime_exception",
                "ranking_input_diagnostics": build_ranking_input_diagnostics(
                    ranking_input,
                    request_record if "request_record" in locals() else None,
                ),
            }

    if cancellation_callback is not None:
        cancellation_callback()
    scored_by_index: dict[int, dict[str, Any]] = {}
    if ranking_concurrency <= 1:
        for index, job in enumerate(selected_jobs):
            scored_by_index[index] = _score_single(index, job)
    else:
        with ThreadPoolExecutor(max_workers=ranking_concurrency) as executor:
            future_to_index = {}
            try:
                for index, job in enumerate(selected_jobs):
                    if cancellation_callback is not None:
                        cancellation_callback()
                    future_to_index[executor.submit(_score_single, index, job)] = index
                for future in as_completed(future_to_index):
                    scored_by_index[future_to_index[future]] = future.result()
            finally:
                for future in future_to_index:
                    future.cancel()
    if cancellation_callback is not None:
        cancellation_callback()
    return [scored_by_index[i] for i in range(len(selected_jobs))]


# ── integration: persist scores ───────────────────────────────────────────────



def _ensure_local_ai_score_results_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_score_results (
            job_url TEXT PRIMARY KEY,
            ai_score REAL NOT NULL,
            fit_label TEXT NOT NULL,
            score_reasoning TEXT NOT NULL,
            matched_strengths_json TEXT NOT NULL,
            key_risks_json TEXT NOT NULL,
            scored_at TEXT NOT NULL
        )
        """
    )
    conn.commit()



def store_ai_scores(
    scores: list[dict[str, Any]],
    config: dict[str, Any],
) -> None:
    """Insert AI scoring results into local sqlite store."""
    scores = [
        score for score in scores
        if str(score.get("score_status") or SCORE_STATUS_VALID) == SCORE_STATUS_VALID
        and score.get("ai_score") is not None
    ]
    if not scores:
        return

    now = datetime.now(tz=timezone.utc).isoformat()
    db_path = Path(get_local_sqlite_path())
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite_connection(db_path) as conn:
        _ensure_local_ai_score_results_table(conn)
        conn.executemany(
            """
            INSERT INTO ai_score_results(
                job_url,
                ai_score,
                fit_label,
                score_reasoning,
                matched_strengths_json,
                key_risks_json,
                scored_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_url) DO UPDATE SET
                ai_score = excluded.ai_score,
                fit_label = excluded.fit_label,
                score_reasoning = excluded.score_reasoning,
                matched_strengths_json = excluded.matched_strengths_json,
                key_risks_json = excluded.key_risks_json,
                scored_at = excluded.scored_at
            """,
            [
                (
                    str(score["job_url"]),
                    float(score["ai_score"]),
                    str(score.get("legacy_model_fit_label") or ""),
                    str(score.get("score_reasoning") or ""),
                    json.dumps(list(score.get("matched_strengths") or []), ensure_ascii=False),
                    json.dumps(list(score.get("key_risks") or []), ensure_ascii=False),
                    now,
                )
                for score in scores
            ],
        )
        conn.commit()

