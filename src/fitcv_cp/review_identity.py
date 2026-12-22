"""@meta
name: review_identity
type: module
domain: operator_control_plane
ownership: infrastructure
responsibility:
  - Provide deterministic identity helpers for review-required CV records.
inputs:
  - run_id and review record payload fields
outputs:
  - stable review_item_id values for queue/action normalization
lifecycle:
  - status: active
"""

from __future__ import annotations

import hashlib
import sqlite3
import json
from typing import Any

TERMINAL_REVIEW_RESOLUTION_STATUSES = {
    "approved_as_is",
    "rejected",
    "regenerated_and_accepted",
    "regenerated_and_rejected",
    "resolved_with_answer",
    "resolved",
    "confirmed_omit",
    "override_block",
}

def normalize_review_resolution_status(action_name: Any, explicit_status: Any) -> str:
    normalized_explicit = str(explicit_status or "").strip().lower()
    if normalized_explicit:
        return normalized_explicit
    normalized_action = str(action_name or "").strip().lower()
    if normalized_action in {"approve", "approve_as_is"}:
        return "approved_as_is"
    if normalized_action == "reject":
        return "rejected"
    if normalized_action == "regenerate_once":
        return "regeneration_requested"
    if normalized_action == "resolve_with_answer":
        return "resolved_with_answer"
    if normalized_action == "confirm_omit":
        return "confirmed_omit"
    if normalized_action == "override_block":
        return "override_block"
    return "pending"


def normalize_review_item_id(value: Any) -> str | None:
    raw = str(value or "").strip()
    return raw or None


def build_review_item_id(
    *,
    run_id: str,
    record: dict[str, Any],
    fallback_index: int | None = None,
) -> str:
    """Build a deterministic review item id from stable record fields.

    The identity intentionally avoids volatile fields (timestamps, regenerated
    drafts) so legacy rows can be deterministically derived at read time.
    """
    payload = {
        "run_id": str(run_id or "").strip(),
        "job_url": str(record.get("job_url") or "").strip(),
        "job_title": str(record.get("job_title") or "").strip(),
        "rank": int(record.get("rank") or 0),
        "attempt_count": int(record.get("attempt_count") or 0),
        "fallback_index": int(fallback_index or 0),
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"ri_{digest[:20]}"


def ensure_review_item_id(
    *,
    run_id: str,
    record: dict[str, Any],
    fallback_index: int | None = None,
) -> str:
    existing = normalize_review_item_id(record.get("review_item_id"))
    if existing is not None:
        record["review_item_id"] = existing
        return existing
    generated = build_review_item_id(run_id=run_id, record=record, fallback_index=fallback_index)
    record["review_item_id"] = generated
    return generated


def is_review_resolution_pending(resolution_status: Any) -> bool:
    normalized = normalize_review_resolution_status(None, resolution_status)
    return normalized not in TERMINAL_REVIEW_RESOLUTION_STATUSES


def map_review_required_reason_code(record: dict[str, Any]) -> str:
    explicit_code = str(record.get("review_required_reason_code") or "").strip()
    from fitcv.pipeline_contracts import ReviewRequiredReasonCode, is_review_required_reason_code

    if is_review_required_reason_code(explicit_code):
        return explicit_code
    review = record.get("review_diagnostics")
    if isinstance(review, dict):
        reason = str(review.get("reason_code") or "").strip()
        if is_review_required_reason_code(reason):
            return reason
    termination = str(record.get("termination_reason") or "").strip()
    if termination in {ReviewRequiredReasonCode.BUDGET_EXHAUSTED.value, ReviewRequiredReasonCode.VALIDATOR_REVIEW_REQUIRED.value}:
        return termination
    error = dict(record.get("error") or {})
    raw_code = str(
        error.get("diagnostic_code")
        or error.get("code")
        or (dict(record.get("diagnostic_registry") or {}).get("primary_code") or "")
    ).strip().lower().replace("-", "_")
    facts = error.get("facts") if isinstance(error.get("facts"), dict) else {}
    typed_map = {
        "unsupported_requirement_gap": ReviewRequiredReasonCode.UNSUPPORTED_REQUIREMENT_GAP,
        "provider_timeout": ReviewRequiredReasonCode.TIMEOUT,
        "timeout": ReviewRequiredReasonCode.TIMEOUT,
        "provider_error": ReviewRequiredReasonCode.PROVIDER_RESPONSE_UNUSABLE,
        "provider_response_unusable": ReviewRequiredReasonCode.PROVIDER_RESPONSE_UNUSABLE,
        "empty_output": ReviewRequiredReasonCode.EMPTY_OUTPUT,
        "template_violation": ReviewRequiredReasonCode.TEMPLATE_CONTRACT_VIOLATION,
        "markdown_structure_violation": ReviewRequiredReasonCode.QUALITY_GATE_FAILED,
        "estimated_length_exceeded": ReviewRequiredReasonCode.QUALITY_GATE_FAILED,
        "validation_failed": ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED,
        "invalid_section_order": ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED,
        "unsupported_skill_claim": ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED,
        "skill_projection_mismatch": ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED,
        "page_fit_failed": ReviewRequiredReasonCode.FINAL_ARTIFACT_ACCEPTANCE_FAILED,
        "pdf_render_failed": ReviewRequiredReasonCode.FINAL_ARTIFACT_ACCEPTANCE_FAILED,
        "persistence_failed": ReviewRequiredReasonCode.PERSISTENCE_FAILED,
        "cv_persistence_failed": ReviewRequiredReasonCode.PERSISTENCE_FAILED,
    }
    if raw_code:
        mapped = typed_map.get(raw_code)
        if mapped is not None:
            return mapped.value
        fact_reason = str(facts.get("review_required_reason_code") or facts.get("reason_code") or "").strip()
        if is_review_required_reason_code(fact_reason):
            return fact_reason
        # Do not let an unknown typed code be reclassified from mutable display text.
        return ReviewRequiredReasonCode.MANUAL_REVIEW_OTHER.value
    stage = str(error.get("stage") or "").strip().lower()
    message = str(error.get("message") or record.get("operator_note") or "").strip().lower()
    if "unsupported requirements require review" in message:
        return ReviewRequiredReasonCode.UNSUPPORTED_REQUIREMENT_GAP.value
    if stage == "markdown_quality_review" or "markdown quality" in message:
        return ReviewRequiredReasonCode.QUALITY_GATE_FAILED.value
    if stage == "validation" or "validation failed" in message or "guardrail" in message:
        return ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED.value
    if "insufficient evidence" in message or "evidence coverage" in message:
        return ReviewRequiredReasonCode.EVIDENCE_COVERAGE_INSUFFICIENT.value
    if stage in {"provider", "llm"} or "provider" in message or "response unusable" in message:
        return ReviewRequiredReasonCode.PROVIDER_RESPONSE_UNUSABLE.value
    return ReviewRequiredReasonCode.MANUAL_REVIEW_OTHER.value


def hydrate_legacy_review_job_identity(run_id: str, records: list[dict[str, Any]]) -> None:
    """Fill missing display identity only from the same run and exact durable job/version.

    Preserve previously persisted review item IDs and never guess from rank, URL, or order.
    The caller owns its records; historical storage is not mutated.
    """
    if not run_id:
        return
    missing = []
    for index, record in enumerate(records):
        job_id = str(record.get("run_job_id") or "").strip()
        if not job_id or (str(record.get("job_url") or "").strip() and str(record.get("job_title") or "").strip()):
            continue
        if str(record.get("status") or "").strip() == "review_required":
            # Maintain the legacy deterministic ID before adding formerly absent fields.
            ensure_review_item_id(run_id=run_id, record=record, fallback_index=index + 1)
        missing.append((record, job_id, str(record.get("cv_version_id") or "").strip()))
    if not missing:
        return
    from fitcv_cp.sqlite_store import lookup_cv_debug_job_identities

    try:
        identities = lookup_cv_debug_job_identities(run_id, [(job_id, version_id) for _, job_id, version_id in missing])
    except (OSError, sqlite3.Error, RuntimeError):
        # Legacy/unavailable normalized storage: retain unresolved records safely.
        return
    for record, job_id, version_id in missing:
        identity = identities.get((job_id, version_id))
        if not identity:
            continue
        source_url = str(identity.get("job_url") or "").strip()
        existing_url = str(record.get("job_url") or "").strip()
        if existing_url and existing_url != source_url:
            continue
        if source_url and not existing_url:
            record["job_url"] = source_url
        if not str(record.get("job_title") or "").strip() and identity.get("job_title"):
            record["job_title"] = identity["job_title"]
