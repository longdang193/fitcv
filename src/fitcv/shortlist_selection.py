"""Deterministic requirement-aware shortlist coverage and admission."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from typing import Any, Callable, Iterable, Iterator, Mapping

from fitcv.contracts import (
    SHORTLIST_PROOF_RETRIEVAL_MODE,
    SHORTLIST_SEMANTIC_DEFERRED_REASON,
    SHORTLIST_REQUIREMENT_CONTRACT_VERSION,
    RequirementOccurrence,
    build_coverage_fingerprints,
    build_requirement_occurrences,
    validate_coverage_fingerprints,
)

from fitcv.requirement_source_blocks import SOURCE_ATTESTED_SCOPE_REVISION, source_attested_skill_mode
from fitcv.shortlist_structural_proof import project_job_conditions
from fitcv.shortlist_non_core import (
    project_ranking_language_scope,
    ranking_language_scope_summary,
)


COVERAGE_STATES = frozenset({"S", "P", "E", "U"})
ADMISSION_CAPACITY = 50
DEFAULT_MAX_ASSESSMENT_ATTEMPTS = 2
SHORTLIST_POLICY_VERSION = "shortlist_policy_v6"
SUPPORT_TIER_LABELS = {
    0: "positive_support",
    1: "unresolved",
    2: "reviewed_no_support",
}
_UNASSESSED_STRUCTURAL_SOURCES = frozenset(
    {
        "education",
        "language",
        "qualification",
        "certification",
        "technical",
        "mandatory_clause",
        "other_requirement",
    }
)
_UNASSESSED_STRUCTURAL_FIELDS = (
    "education_requirements",
    "required_education",
    "education",
    "required_languages",
    "language_requirements",
    "qualification_requirements",
    "required_qualifications",
    "qualifications",
    "certification_requirements",
    "required_certifications",
    "certifications",
    "technical_requirements",
    "required_technical_skills",
    "mandatory_clauses",
    "other_requirements",
)
_ASSESSED_SOURCE_FIELDS = (
    "required_skill_entities",
    "required_skills",
    "required_skills_canonical",
    "responsibility_entities",
    "responsibilities",
    "preferred_skill_entities",
    "preferred_skills",
    "preferred_skills_canonical",
    "requirement_occurrences",
)
_PROFESSIONAL_CONTEXT_VALUES = frozenset(
    {"professional", "commercial", "production", "industry", "work", "enterprise", "employment"}
)
_ACADEMIC_PROJECT_VALUES = frozenset(
    {"academic", "student_project", "student", "project", "projects", "education", "classroom", "coursework", "volunteering"}
)
_HARD_SCREENING_DISPOSITIONS = frozenset(
    {"hard_exclusion", "hard_filter_exclusion", "screening_excluded", "hard_excluded"}
)
_HARD_SCREENING_STATUSES = frozenset(
    {"excluded", "hard_excluded", "hard_exclusion", "rejected", "failed"}
)
_DERIVED_COVERAGE_FIELDS = (
    "coverage",
    "coverage_summary",
    "requirement_coverage",
    "coverage_fingerprints",
    "clause_coverage",
    "stage5_evidence",
    "gaps",
    "unknowns",
    "confirmed_gaps",
    "confirmed_unknowns",
    "qualifiers",
)


def is_explicit_student_or_entry_level_role(job: Mapping[str, Any]) -> bool:
    """Return True when explicit job metadata identifies a student or entry-level role."""
    from fitcv.rule_filter import is_explicit_early_career_role

    return is_explicit_early_career_role(job)


def shadow_rejected_derived_coverage(
    job: Mapping[str, Any],
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    """Shadow rejected derived coverage on a working copy while preserving historical records."""
    clean = dict(job)
    snapshot: dict[str, Any] = {}
    if isinstance(clean.get("historical_coverage"), Mapping):
        snapshot.update(dict(clean["historical_coverage"]))
    for key in _DERIVED_COVERAGE_FIELDS:
        if key in clean:
            snapshot[key] = clean.pop(key)
    if reason:
        snapshot["rejection_reason"] = reason
    if snapshot:
        clean["historical_coverage"] = snapshot
    clean["_coverage_reuse_rejected"] = True
    return clean


def _norm(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def _has_explicit_review(item: Mapping[str, Any], status: str) -> bool:
    """Return True only when explicit review provenance confirms completion."""
    if item.get("reviewed") is False:
        return False
    if item.get("reviewed") is True:
        return True
    if _norm(item.get("review_status")) in {"reviewed", "completed", "complete"}:
        return True
    if item.get("assessment_complete") is True:
        return True
    if status == "reviewed_no_support" and item.get("reviewed") is None:
        return True
    return False


def _extract_duration_months(value: Any) -> tuple[int | None, str]:
    if isinstance(value, Mapping):
        months = value.get("months")
        if months is None and value.get("years") is not None:
            try:
                months = int(round(float(value["years"]) * 12))
            except (TypeError, ValueError):
                months = None
        try:
            parsed = int(months) if months is not None else None
        except (TypeError, ValueError):
            parsed = None
        return parsed, _norm(value.get("comparator") or "gte") or "gte"
    try:
        return (int(value), "gte") if value is not None else (None, "gte")
    except (TypeError, ValueError):
        return (None, "gte")


def _duration_satisfies(required_months: int, comparator: str, actual_months: int) -> bool:
    if comparator == "gt":
        return actual_months > required_months
    if comparator == "lt":
        return actual_months < required_months
    if comparator == "lte":
        return actual_months <= required_months
    return actual_months >= required_months


def _requires_professional_context(qualifiers: Mapping[str, Any]) -> bool:
    if qualifiers.get("professional") is True:
        return True
    for key in ("experience_context", "context", "environment", "setting", "work_context"):
        value = qualifiers.get(key)
        if isinstance(value, Mapping):
            terms = {_norm(v) for v in (value.get("all_of") or value.get("any_of") or [])}
            if terms & _PROFESSIONAL_CONTEXT_VALUES:
                return True
        elif isinstance(value, (list, tuple, set)):
            if {_norm(v) for v in value} & _PROFESSIONAL_CONTEXT_VALUES:
                return True
        elif _norm(value) in _PROFESSIONAL_CONTEXT_VALUES:
            return True
    for key in ("all_of",):
        value = qualifiers.get(key)
        if isinstance(value, (list, tuple, set)) and ({_norm(v) for v in value} & _PROFESSIONAL_CONTEXT_VALUES):
            return True
    return False


def _evaluate_qualifiers(
    item: Mapping[str, Any],
    occurrence: RequirementOccurrence | None,
) -> tuple[bool, list[str], bool]:
    """Evaluate clause qualifiers against an evidence item without upgrading unmet qualifiers."""
    qualifier_status = _norm(item.get("qualifier_status"))
    unmet: list[str] = [
        str(q) for q in (item.get("unmet_qualifiers") or []) if str(q).strip()
    ]
    contradicting = [
        str(q) for q in (item.get("contradicting_qualifiers") or []) if str(q).strip()
    ]
    unmet.extend(contradicting)
    qualifier_contradiction = qualifier_status == "contradicted" or bool(contradicting)

    if qualifier_status in {
        "qualifier_only",
        "qualifier_only_support",
        "unverified",
        "unmet",
        "missing",
        "not_met",
        "partial",
        "qualifier_failure",
        "failed",
        "contradicted",
    }:
        if not unmet:
            unmet.append("qualifier")

    occ_qualifiers = dict(occurrence.qualifiers or {}) if occurrence is not None else {}
    if not occ_qualifiers:
        deduped = list(dict.fromkeys(unmet))
        return (not deduped and not qualifier_contradiction, deduped, qualifier_contradiction)

    explicit_verified = qualifier_status in {"verified", "satisfied", "supported", "confirmed"}
    supporting_qualifiers = {_norm(q) for q in (item.get("supporting_qualifiers") or []) if str(q).strip()}
    item_qualifiers = item.get("qualifiers") if isinstance(item.get("qualifiers"), Mapping) else {}

    item_source = _norm(item.get("source_section") or item.get("source_type"))
    item_context = _norm(
        item.get("evidence_context")
        or item.get("experience_context")
        or item.get("context")
        or item_qualifiers.get("experience_context")
        or item_qualifiers.get("context")
    )
    is_academic_or_project = bool(
        item.get("academic_only")
        or item.get("project_only")
        or item_source in _ACADEMIC_PROJECT_VALUES
        or item_context in _ACADEMIC_PROJECT_VALUES
    )
    is_professional_item = bool(
        item.get("professional_verified") is True
        or item_context in _PROFESSIONAL_CONTEXT_VALUES
        or item_source in {"experience", "employment", "work", "professional"}
    )

    if _requires_professional_context(occ_qualifiers):
        if is_academic_or_project or not (is_professional_item or (explicit_verified and not is_academic_or_project)):
            unmet.append("professional")

    req_duration_raw = (
        occ_qualifiers.get("duration")
        if occ_qualifiers.get("duration") is not None
        else occ_qualifiers.get("duration_months")
    )
    req_months, req_comp = _extract_duration_months(req_duration_raw)
    if req_months is None and (occ_qualifiers.get("min_years") is not None or occ_qualifiers.get("years") is not None):
        try:
            years_val = float(occ_qualifiers.get("min_years") or occ_qualifiers.get("years") or 0)
            if years_val > 0:
                req_months = int(round(years_val * 12))
                req_comp = "gte"
        except (TypeError, ValueError):
            req_months = None
    if req_months is not None and req_months > 0:
        actual_raw = (
            item.get("duration_months")
            if item.get("duration_months") is not None
            else item.get("experience_months")
            if item.get("experience_months") is not None
            else item_qualifiers.get("duration")
            if item_qualifiers.get("duration") is not None
            else item_qualifiers.get("duration_months")
        )
        actual_months, _ = _extract_duration_months(actual_raw)
        if actual_months is None and item.get("years") is not None:
            try:
                actual_months = int(round(float(item["years"]) * 12))
            except (TypeError, ValueError):
                actual_months = None
        if actual_months is not None:
            if not _duration_satisfies(req_months, req_comp, actual_months):
                unmet.append("duration")
                qualifier_contradiction = True
        elif not (explicit_verified or "duration" in supporting_qualifiers):
            unmet.append("duration")

    if "level" in occ_qualifiers:
        req_lvl_raw = occ_qualifiers["level"]
        req_lvl = _norm(req_lvl_raw.get("value") if isinstance(req_lvl_raw, Mapping) else req_lvl_raw)
        actual_lvl = _norm(item.get("level") or item_qualifiers.get("level"))
        if actual_lvl:
            if req_lvl and actual_lvl != req_lvl:
                unmet.append("level")
        elif req_lvl and not (explicit_verified or "level" in supporting_qualifiers):
            unmet.append("level")

    handled_keys = {
        "professional",
        "experience_context",
        "context",
        "environment",
        "setting",
        "work_context",
        "all_of",
        "parts",
        "required_parts",
        "duration",
        "duration_months",
        "min_years",
        "years",
        "level",
    }
    for key, val in occ_qualifiers.items():
        norm_key = _norm(key)
        if norm_key in handled_keys:
            continue
        if norm_key in {_norm(u) for u in unmet}:
            continue
        item_val = item.get(key) if item.get(key) is not None else item_qualifiers.get(key)
        if item_val is not None:
            if _norm(item_val) != _norm(val):
                unmet.append(str(key))
        elif not (explicit_verified or norm_key in supporting_qualifiers):
            unmet.append(str(key))

    deduped = list(dict.fromkeys(unmet))
    if qualifier_status in {"qualifier_failure", "failed", "contradicted"} and not deduped:
        deduped.append("qualifier")
    return (not deduped and not qualifier_contradiction, deduped, qualifier_contradiction)


def _assess_evidence_item(
    item: Mapping[str, Any],
    occurrence: RequirementOccurrence | None = None,
) -> tuple[str, list[str], bool]:
    """Map one evidence item to (S/P/E/U, unmet_qualifiers, qualifier_contradiction)."""
    support_status = _norm(item.get("support_status") or item.get("support_state"))
    qualifier_status = _norm(item.get("qualifier_status"))
    coverage_state = _norm(item.get("coverage_state") or item.get("shortlist_state"))
    raw_status = _norm(item.get("status"))
    selected_support = _norm(item.get("selected_support"))
    status = coverage_state or support_status or raw_status or selected_support

    if (
        item.get("assessment_failed")
        or item.get("retrieval_failed")
        or item.get("failure_derived")
        or item.get("provider_failure")
    ):
        return "U", [], False
    if item.get("unsupported_assessor") or item.get("assessor_supported") is False:
        return "U", [], False
    if status in {
        "u",
        "unknown",
        "pending",
        "unresolved",
        "assessment_failed",
        "retrieval_failed",
        "failure",
        "provider_failure",
        "unsupported_assessor",
        "relevant_unverified",
        "relevance_only",
        "lexical_match",
        "lexical_only",
    }:
        return "U", [], False
    if status == "unverified":
        if item.get("canonical_match") or item.get("attributable_support") or item.get("partial_capability"):
            _, unmet, q_contradiction = _evaluate_qualifiers(item, occurrence)
            return "P", unmet, q_contradiction
        return "U", [], False
    if item.get("pending") or item.get("unresolved"):
        return "U", [], False
    if (item.get("lexical_only") or item.get("relevance_only")) and not (
        item.get("verified")
        or item.get("verified_support")
        or item.get("canonical_match")
        or support_status
        in {"supported", "verified", "qualified", "confirmed", "partial", "transferable", "transferable_support", "transferable_evidence"}
    ):
        return "U", [], False

    if status in {"e", "unsupported", "no_support", "not_evidenced", "reviewed_no_support", "absent", "contradicted", "contradiction"} or item.get("no_support"):
        if _has_explicit_review(item, status):
            return "E", [], status in {"contradicted", "contradiction"}
        return "U", [], False

    if status == "not_selected":
        if (
            item.get("verified")
            or item.get("verified_support")
            or support_status in {"verified", "supported", "qualified", "confirmed"}
        ):
            status = "supported"
        else:
            return "U", [], False

    if status in {"transferable", "transferable_support", "transferable_evidence"}:
        if item.get("verified") is False or item.get("transferability_verified") is False:
            return "U", [], False
        _, unmet, q_contradiction = _evaluate_qualifiers(item, occurrence)
        return "P", unmet, q_contradiction

    if status in {"p", "partial", "qualifier_only", "qualifier_only_support", "partial_support", "technical_partial"}:
        if item.get("reviewed") is False and not (
            item.get("verified") or item.get("canonical_match") or item.get("evidence_id")
        ):
            return "U", [], False
        _, unmet, q_contradiction = _evaluate_qualifiers(item, occurrence)
        return "P", unmet, q_contradiction

    if status in {"s", "supported", "verified", "qualified", "confirmed"}:
        all_met, unmet, q_contradiction = _evaluate_qualifiers(item, occurrence)
        if not all_met or item.get("contradiction") or item.get("contradicted") or qualifier_status in {
            "qualifier_failure",
            "failed",
            "contradicted",
        }:
            return "P", unmet, q_contradiction
        return "S", [], False

    if item.get("reviewed") and item.get("no_support"):
        return "E", [], False
    return "U", [], False


def _state_for_evidence(
    item: Mapping[str, Any],
    occurrence: RequirementOccurrence | None = None,
) -> str:
    state, _, _ = _assess_evidence_item(item, occurrence)
    return state


def _is_contradiction(item: Mapping[str, Any]) -> bool:
    return bool(
        item.get("contradiction")
        or item.get("contradicted")
        or _norm(item.get("qualifier_status")) in {"contradicted", "qualifier_failure", "failed"}
        or _norm(item.get("support_status")) in {"contradicted", "qualifier_failure"}
        or _norm(item.get("status")) in {"contradicted", "contradiction"}
    )


def _provenance(item: Mapping[str, Any]) -> int:
    value = item.get("provenance_grade", item.get("evidence_validity_provenance", item.get("provenance")))
    if isinstance(value, bool):
        return int(value)
    try:
        return max(0, min(3, int(value)))
    except (TypeError, ValueError):
        return 1 if item.get("evidence_id") else 0


def _requirement_reference_variants(value: Any) -> set[str]:
    reference = str(value or "").strip().casefold()
    if not reference:
        return set()
    normalized = reference.replace("-", "_").replace(" ", "_")
    variants = {reference, normalized}
    if normalized.startswith("required_skill_instance:"):
        skill_reference = normalized.split(":", 1)[1].rsplit(":", 1)[0]
        variants.add(f"required_skill:{skill_reference}")
    return variants


_INSTANCE_ID_FIELDS = ("occurrence_id", "requirement_instance_id")
_SOURCE_ID_FIELDS = ("source_requirement_id", "requirement_id")
_AUTHORITATIVE_ID_FIELDS = (
    *_INSTANCE_ID_FIELDS,
    *_SOURCE_ID_FIELDS,
)
_RELATED_ID_FIELDS = (
    "requirement_ids",
    "canonical_requirement_ids",
    "supported_requirement_ids",
)


def _field_variants(item: Mapping[str, Any], fields: tuple[str, ...]) -> set[str]:
    values: list[Any] = []
    for key in fields:
        raw = item.get(key)
        if isinstance(raw, (list, tuple, set)):
            values.extend(raw)
        elif raw:
            values.append(raw)
    return {
        variant
        for value in values
        for variant in _requirement_reference_variants(value)
    }


def _authoritative_reference_variants(item: Mapping[str, Any]) -> set[str]:
    return _field_variants(item, (*_AUTHORITATIVE_ID_FIELDS, *_RELATED_ID_FIELDS))


def _matches(
    item: Mapping[str, Any],
    occurrence: RequirementOccurrence,
    *,
    wording_is_unique: bool = False,
    all_occurrence_ids: set[str] | None = None,
) -> bool:
    item_category = _norm(item.get("category") or item.get("source_category"))
    if (
        item_category == "duties"
        or _norm(item.get("evidence_role")) == "responsibility"
        or item.get("responsibility_only")
    ) and occurrence.category == "required":
        return False

    occ_instance_variants = _requirement_reference_variants(occurrence.occurrence_id)
    occ_source_variants = (
        _requirement_reference_variants(occurrence.source_requirement_id)
        if occurrence.source_requirement_id
        else set()
    )
    occ_all_variants = occ_instance_variants | occ_source_variants

    instance_variants = _field_variants(item, _INSTANCE_ID_FIELDS)
    if instance_variants:
        if instance_variants & occ_instance_variants:
            return True
        known_instances = {
            variant
            for occ_id in (all_occurrence_ids or set())
            for variant in _requirement_reference_variants(occ_id)
        }
        # An occurrence-specific ID belonging to another occurrence or distinct from
        # this occurrence's authoritative ID must not leak via generic concept refs.
        if (
            not (instance_variants & known_instances)
            and (instance_variants & occ_source_variants)
            and (
                occurrence.occurrence_id.startswith("req-occ:")
                or not bool(known_instances & instance_variants)
            )
        ):
            # When the item's explicit occurrence_id is actually a generic skill/source ref
            # (e.g., pipeline_stage_runner sets occurrence_id=requirement_id="required_skill:x"),
            # allow matching only if no distinct occurrence claimed that exact ID.
            return True
        return False

    source_variants = _field_variants(item, _SOURCE_ID_FIELDS)
    if source_variants:
        if source_variants & occ_all_variants:
            return True
        # An explicit non-matching source/requirement identity must not fall back to generic concepts.
        return False

    related_variants = _field_variants(item, _RELATED_ID_FIELDS)
    if related_variants:
        return bool(related_variants & occ_all_variants)

    wording = _norm(item.get("requirement") or item.get("source_wording"))
    return bool(wording_is_unique and wording and wording == _norm(occurrence.source_wording))


def _combine(states: list[str], operator: str | None) -> str:
    if not states:
        return "U"
    if operator == "AND":
        if all(state == "S" for state in states):
            return "S"
        if any(state in {"S", "P"} for state in states):
            return "P"
        if any(state == "U" for state in states):
            return "U"
        return "E"
    if operator == "OR":
        if any(state == "S" for state in states):
            return "S"
        if any(state == "P" for state in states):
            return "P"
        if any(state == "U" for state in states):
            return "U"
        return "E"
    if "S" in states:
        return "S"
    if "P" in states:
        return "P"
    if "U" in states:
        return "U"
    return "E"


def _is_structurally_unsupported(
    occurrence: RequirementOccurrence,
    unsupported_occurrence_ids: set[str],
) -> bool:
    if occurrence.occurrence_id in unsupported_occurrence_ids:
        return True
    source_id = _norm(occurrence.source_requirement_id)
    if source_id in _UNASSESSED_STRUCTURAL_SOURCES:
        return True
    return any(source_id.startswith(f"{prefix}:") for prefix in _UNASSESSED_STRUCTURAL_SOURCES)


def _classify_unknown(
    *,
    occurrence: RequirementOccurrence,
    matches: list[Mapping[str, Any]],
    item_failure: bool,
    assessment_complete: bool,
    retry_eligible: bool | None,
    attempts_used: int,
    max_attempts: int,
    unsupported_occurrence_ids: set[str],
    failure_reason: str | None = None,
    structural_failure: bool = False,
    unsupported_assessor: bool = False,
) -> tuple[bool, str, str]:
    """Classify an unresolved U occurrence into retryable vs structural/legacy/exhausted."""
    structurally_unsupported = _is_structurally_unsupported(occurrence, unsupported_occurrence_ids)
    explicit_unsupported = unsupported_assessor or any(
        bool(item.get("unsupported_assessor"))
        or item.get("assessor_supported") is False
        or _norm(item.get("status") or item.get("support_status")) == "unsupported_assessor"
        for item in matches
    )
    if explicit_unsupported or (structurally_unsupported and not matches and not item_failure):
        return False, "structurally_unassessed", failure_reason or "unsupported_assessor"

    explicit_exhausted = any(
        bool(item.get("retry_exhausted"))
        or (item.get("attempts_remaining") is not None and int(item.get("attempts_remaining") or 0) <= 0)
        for item in matches
    )
    if item_failure:
        if structural_failure or any(
            item.get("retryable") is False or item.get("permanent_failure") or item.get("structural_failure")
            for item in matches
        ):
            return False, "non_retryable_failure", failure_reason or "non_retryable_failure"
        if explicit_exhausted or attempts_used >= max_attempts:
            return False, "attempt_budget_exhausted", "attempt_budget_exhausted"
        if retry_eligible is False:
            return False, "non_retryable_failure", failure_reason or "non_retryable_failure"
        reason = next(
            (
                str(item.get("failure_reason") or item.get("error_code") or "").strip()
                for item in matches
                if item.get("failure_reason") or item.get("error_code")
            ),
            "",
        )
        if not reason and any(bool(item.get("provider_failure")) for item in matches):
            reason = "provider_failure"
        return True, "retryable_failure", reason or failure_reason or "transient_assessment_failure"

    if explicit_exhausted:
        return False, "attempt_budget_exhausted", "attempt_budget_exhausted"

    if matches:
        # Check for legacy/unreviewed items without a retryable failure.
        for item in matches:
            status = _norm(
                item.get("coverage_state")
                or item.get("shortlist_state")
                or item.get("support_status")
                or item.get("support_state")
                or item.get("status")
                or item.get("selected_support")
            )
            if status == "relevant_unverified" or item.get("lexical_only") or item.get("relevance_only"):
                if item.get("retryable") is True and attempts_used < max_attempts:
                    return True, "retryable_pending", "relevant_unverified_retryable"
                return False, "relevant_unverified", "unverified_relevance"
            if status in {"e", "unsupported", "no_support", "not_evidenced", "absent", "contradicted", "contradiction"} and not _has_explicit_review(item, status):
                if item.get("retryable") is True and attempts_used < max_attempts:
                    return True, "retryable_unreviewed", "missing_review_provenance"
                return False, "legacy_unreviewed", "missing_review_provenance"
            if status == "unverified":
                if item.get("retryable") is True and attempts_used < max_attempts:
                    return True, "retryable_unverified", "unverified_support"
                return False, "legacy_unreviewed", "unverified_support"
        if any(item.get("retryable") is False for item in matches):
            return False, "non_retryable_unresolved", "non_retryable"
        if attempts_used >= max_attempts:
            return False, "attempt_budget_exhausted", "attempt_budget_exhausted"
        if any(
            _norm(item.get("status") or item.get("support_status")) in {"pending", "unresolved"}
            or item.get("pending")
            or item.get("unresolved")
            or item.get("retryable") is True
            for item in matches
        ):
            return True, "retryable_pending", "pending_assessment"
        return False, "legacy_unreviewed", "unresolved_without_retryable_failure"

    # No matching evidence item: retryable only when assessment did not complete and budget remains.
    if retry_eligible is False:
        return False, "structurally_unassessed", "no_assessment_evidence"
    if (not assessment_complete or retry_eligible is True) and attempts_used < max_attempts:
        return True, "retryable_unassessed", "assessment_not_completed"
    if attempts_used >= max_attempts:
        return False, "attempt_budget_exhausted", "attempt_budget_exhausted"
    return False, "structurally_unassessed", "no_assessment_evidence"


def _required_clause_parts(
    occurrence: RequirementOccurrence,
    matches: list[Mapping[str, Any]],
) -> set[str]:
    parts: set[str] = set()
    raw_occ_parts = occurrence.qualifiers.get("parts") or occurrence.qualifiers.get("required_parts")
    if isinstance(raw_occ_parts, (list, tuple, set)):
        parts.update(_norm(p) for p in raw_occ_parts if _norm(p))
    for item in matches:
        raw_item_parts = item.get("required_parts")
        if isinstance(raw_item_parts, (list, tuple, set)):
            parts.update(_norm(p) for p in raw_item_parts if _norm(p))
    return parts


def _supported_clause_parts(matches: list[Mapping[str, Any]], item_states: list[str]) -> set[str]:
    covered: set[str] = set()
    for item, item_state in zip(matches, item_states):
        if item_state not in {"S", "P"}:
            continue
        for part in item.get("supports_parts") or item.get("covered_parts") or []:
            norm_part = _norm(part)
            if norm_part:
                covered.add(norm_part)
    return covered


def _is_direct_named_part_donor(item: Mapping[str, Any], state: str) -> bool:
    # P is also produced by transferable, qualifier-only and unverified
    # evidence. Only direct partial evidence with an attributable named part
    # can supply part of an AND path in place of full leaf support.
    statuses = {
        _norm(item.get(key))
        for key in (
            "support_status", "support_state", "coverage_state", "shortlist_state",
            "status", "selected_support",
        )
    }
    original_statuses = item.get("part_support_statuses")
    if isinstance(original_statuses, (list, tuple, set)):
        statuses.update(_norm(value) for value in original_statuses)
    return (
        state in {"S", "P"}
        and bool(item.get("evidence_id"))
        and bool(item.get("supports_parts") or item.get("covered_parts"))
        and (state == "S" or bool(statuses & {"p", "partial", "partial_support", "technical_partial"}))
        and not statuses & {
            "transferable", "transferable_support", "transferable_evidence",
            "qualifier_only", "qualifier_only_support", "unverified", "relevant_unverified",
            "lexical_match", "lexical_only", "relevance_only", "unknown", "u",
        }
        and not (item.get("lexical_only") or item.get("relevance_only"))
    )

def assess_requirement_occurrences(
    occurrences: Iterable[RequirementOccurrence],
    evidence: Iterable[Mapping[str, Any]],
    *,
    assessment_complete: bool = True,
    failure_derived: bool = False,
    retry_eligible: bool | None = None,
    max_attempts: int = DEFAULT_MAX_ASSESSMENT_ATTEMPTS,
    attempts_used: int | None = None,
    unsupported_occurrence_ids: Iterable[str] | None = None,
    failure_reason: str | None = None,
    structural_failure: bool = False,
    unsupported_assessor: bool = False,
) -> list[dict[str, Any]]:
    occurrence_list = list(occurrences)
    evidence_list = list(evidence)
    unsupported_ids = {str(x).strip() for x in (unsupported_occurrence_ids or []) if str(x).strip()}
    by_id = {item.occurrence_id: item for item in occurrence_list}
    all_occurrence_ids = set(by_id)
    compound_child_ids = {
        child_id
        for occurrence in occurrence_list
        for child_id in occurrence.child_occurrence_ids
    }
    top_level_occurrences = [
        occurrence
        for occurrence in occurrence_list
        if occurrence.occurrence_id not in compound_child_ids
    ]
    wording_counts: dict[str, int] = defaultdict(int)
    for occurrence in top_level_occurrences:
        wording = _norm(occurrence.source_wording)
        if wording:
            wording_counts[wording] += 1
    results: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}
    bounded_max_attempts = max(1, int(max_attempts))
    parts_by_scope = {
        row.occurrence_id: frozenset((row.occurrence_id, part) for part in _required_clause_parts(row, []))
        for row in occurrence_list if row.child_occurrence_ids
    }

    def remember(
        key: tuple[str, tuple[str, ...]], result: dict[str, Any]
    ) -> dict[str, Any]:
        results[key] = result
        return result

    def combine_part_paths(
        children: list[dict[str, Any]],
        operator: str | None,
        shared_parts: frozenset[tuple[str, str]],
    ) -> tuple[set[frozenset[tuple[str, str]]], bool]:
        # Keep distinct alternatives independent. Bound synthetic path growth:
        # dropping options may miss proof, but cannot create unsupported proof.
        limit = 128
        truncated = any(child.get("part_path_search_truncated") for child in children)
        if operator != "AND":
            # An OR path either completes this scope by itself or it cannot
            # proceed. Check every retained child path before limiting the
            # options passed to ancestors; their extra parts cannot substitute.
            options = {
                parts - shared_parts
                for child in children
                for parts in child["_part_paths"]
                if shared_parts <= parts
            }
            truncated |= len(options) > limit
            return set(sorted(options, key=lambda parts: (-len(parts), sorted(parts)))[:limit]), truncated
        options: set[frozenset[tuple[str, str]]] = {frozenset()}
        for child in children:
            merged = {left | right for left in options for right in child["_part_paths"]}
            truncated |= len(merged) > limit
            options = set(sorted(merged, key=lambda parts: (-len(parts), sorted(parts)))[:limit])
            if not options:
                break
        return {parts - shared_parts for parts in options if shared_parts <= parts}, truncated

    def assess(
        occurrence: RequirementOccurrence,
        stack: tuple[str, ...] = (),
        scopes: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        key = (occurrence.occurrence_id, scopes)
        if key in results:
            return results[key]
        if occurrence.occurrence_id in stack:
            raise ValueError(f"compound requirement cycle at {occurrence.occurrence_id}")
        children = [by_id[child_id] for child_id in occurrence.child_occurrence_ids if child_id in by_id]
        if children:
            child_scopes = (*scopes, occurrence.occurrence_id) if occurrence.qualifiers else scopes
            child_results = [
                assess(child, (*stack, occurrence.occurrence_id), child_scopes) for child in children
            ]
            state = _combine([str(result["state"]) for result in child_results], occurrence.compound_operator)
            shared_parts = parts_by_scope[occurrence.occurrence_id]
            viable, part_path_search_truncated = combine_part_paths(
                child_results, occurrence.compound_operator, shared_parts
            )
            if shared_parts and viable:
                state = "S"
            elif shared_parts and state in {"S", "P"}:
                state = "P"
            if occurrence.compound_operator == "OR":
                if shared_parts and viable:
                    satisfying_paths = [
                        result for result in child_results
                        if any(shared_parts <= parts for parts in result["_part_paths"])
                    ]
                else:
                    best_rank = max({"S": 3, "P": 2, "E": 1, "U": 1}.get(str(result["state"]), 1) for result in child_results)
                    satisfying_paths = [
                        result
                        for result in child_results
                        if {"S": 3, "P": 2, "E": 1, "U": 1}.get(str(result["state"]), 1) == best_rank
                    ]
            else:
                satisfying_paths = child_results
            evidence_ids = sorted({evidence_id for result in satisfying_paths for evidence_id in result["evidence_ids"]})
            contradiction = any(result["contradiction"] for result in satisfying_paths)
            qualifier_failure = any(result["qualifier_failure"] for result in satisfying_paths)
            if occurrence.compound_operator == "OR" and state != "S":
                # A deficient alternative is not a group-wide disqualifier
                # when another alternative is unresolved or only lacks proof.
                contradiction = all(result["contradiction"] for result in child_results)
                qualifier_failure = all(result["qualifier_failure"] for result in child_results)
            provenance = min((int(result["provenance"]) for result in satisfying_paths), default=0)
            # A supported OR branch is authoritative; unused failed branches do not
            # downgrade the compound. If no supported branch qualifies, preserve
            # failure-derived uncertainty from the full branch set.
            failure_results = satisfying_paths if state in {"S", "P"} else child_results
            child_failure = any(bool(result.get("failure_derived")) for result in failure_results)
            unmet_child_ids = (
                sorted(result["occurrence_id"] for result in child_results if result["state"] != "S")
                if occurrence.compound_operator == "AND" and state != "S"
                else []
            )
            unmet_qualifiers = sorted(
                {
                    q
                    for result in satisfying_paths
                    for q in (result.get("unmet_qualifiers") or [])
                }
            )
            if shared_parts and not viable and state == "P" and not part_path_search_truncated:
                unmet_qualifiers = sorted({*unmet_qualifiers, "required_parts"})
            compound_retry_eligible = (
                any(bool(result.get("retry_eligible")) for result in failure_results)
                if state == "U" or child_failure
                else False
            )
            retry_reason = (
                next((result.get("retry_reason") for result in failure_results if result.get("retry_reason")), None)
                if state == "U"
                else None
            )
            unknown_classification = (
                next(
                    (result.get("unknown_classification") for result in failure_results if result.get("unknown_classification")),
                    None,
                )
                if state == "U"
                else None
            )
            result = {
                "occurrence_id": occurrence.occurrence_id,
                "category": occurrence.category,
                "source_wording": occurrence.source_wording,
                "source_requirement_id": occurrence.source_requirement_id,
                "qualifiers": dict(occurrence.qualifiers),
                "state": state,
                "evidence_ids": evidence_ids,
                "contradiction": contradiction,
                "qualifier_failure": qualifier_failure,
                "unmet_qualifiers": unmet_qualifiers,
                "unmet_child_ids": unmet_child_ids,
                "provenance": provenance,
                "compound_child": occurrence.occurrence_id in compound_child_ids,
                "compound_operator": occurrence.compound_operator,
                "_part_paths": viable,
                "_selected_children": satisfying_paths,
                "part_path_search_truncated": part_path_search_truncated,
                "satisfying_child_ids": sorted(result["occurrence_id"] for result in satisfying_paths),
                "display_representative_occurrence_id": min((result["occurrence_id"] for result in satisfying_paths), default=occurrence.occurrence_id),
                "failure_derived": child_failure,
                "assessment_complete": not child_failure and all(bool(result.get("assessment_complete", True)) for result in failure_results),
                "retry_eligible": compound_retry_eligible,
                "retry_reason": retry_reason,
                "unknown_classification": unknown_classification,
                "attempts_used": max((int(result.get("attempts_used") or 0) for result in failure_results), default=0),
            }
            return remember(key, result)

        matches = [
            item
            for item in evidence_list
            if _matches(
                item,
                occurrence,
                wording_is_unique=(
                    occurrence.occurrence_id not in compound_child_ids
                    and wording_counts.get(_norm(occurrence.source_wording), 0) == 1
                ),
                all_occurrence_ids=all_occurrence_ids,
            )
        ]
        assessed_items = []
        for item in matches:
            item_state, unmet, qualifier_conflict = _assess_evidence_item(item, occurrence)
            if scopes and item_state in {"S", "P"}:
                # A verification stamp for the leaf does not verify its
                # ancestor's requirements. Require attributable evidence
                # facts for each shared qualifier; never sum evidence durations.
                scoped_item = {
                    k: v for k, v in item.items() if k not in {"qualifier_status", "supporting_qualifiers"}
                }
                for scope in scopes:
                    scope_occurrence = by_id[scope]
                    scoped_assessments = item.get("group_qualifier_assessments")
                    verified = scoped_assessments.get(scope) if isinstance(scoped_assessments, Mapping) else None
                    if isinstance(verified, Mapping):
                        met = verified.get("qualified_support") is True
                        conflict = verified.get("qualifier_status") == "contradicted"
                        missing = [] if met else list(
                            verified.get("contradicting_qualifiers") or scope_occurrence.qualifiers
                        )
                    else:
                        met, missing, conflict = _evaluate_qualifiers(scoped_item, scope_occurrence)
                    if not met:
                        item_state = "P"
                        unmet = sorted(set(unmet) | set(missing))
                        qualifier_conflict |= conflict
            assessed_items.append((item_state, unmet, qualifier_conflict))
        states = [entry[0] for entry in assessed_items]
        item_failure = failure_derived or any(
            bool(
                item.get("failure_derived")
                or item.get("assessment_failed")
                or item.get("retrieval_failed")
                or item.get("provider_failure")
            )
            for item in matches
        )
        # E requires an occurrence-matched, reviewed no-support result. A
        # missing category adapter or identity mismatch is not such a result.
        if item_failure or not matches:
            state = "U"
        else:
            state = _combine(states, None)

        required_parts = _required_clause_parts(occurrence, matches)
        covered_parts = _supported_clause_parts(matches, states)
        unmet_parts = sorted(required_parts - covered_parts)
        if required_parts and not item_failure and matches:
            if covered_parts >= required_parts and not any(entry[1] for entry, st in zip(assessed_items, states) if st in {"S", "P"}):
                state = "S"
            elif covered_parts:
                state = "P"

        wanted_parts = set().union(*(parts_by_scope[scope] for scope in scopes))
        part_paths: set[frozenset[tuple[str, str]]] = set()
        if not item_failure and state in {"S", "P"}:
            if wanted_parts or required_parts:
                qualified_states = [
                    "U" if (
                        unmet or conflict or _is_contradiction(item)
                        or not _is_direct_named_part_donor(item, item_state)
                    ) else item_state
                    for item, (item_state, unmet, conflict) in zip(matches, assessed_items)
                ]
                qualified_parts = _supported_clause_parts(matches, qualified_states)
                supplied_parts = frozenset(key for key in wanted_parts if key[1] in qualified_parts)
                # A direct named part can combine with another qualified
                # AND leaf, but the standalone leaf still reports P.
                if required_parts <= qualified_parts and (state == "S" or supplied_parts):
                    part_paths.add(supplied_parts)
            elif state == "S":
                part_paths.add(frozenset())

        if state == "S":
            unmet_qualifiers: list[str] = []
        elif state == "P":
            supporting_unmet = [entry[1] for entry, st in zip(assessed_items, states) if st == "P"]
            unmet_qualifiers = sorted({q for sublist in supporting_unmet for q in sublist})
        else:
            unmet_qualifiers = sorted({q for entry in assessed_items for q in entry[1]})

        item_attempts = max(
            (int(item.get("attempt_count") or item.get("attempts_used") or 0) for item in matches),
            default=0,
        )
        effective_attempts = (
            attempts_used
            if attempts_used is not None
            else (item_attempts if item_attempts > 0 else (1 if (item_failure or matches or not assessment_complete) else 0))
        )

        if state in {"S", "P", "E"}:
            occ_complete = True
            occ_retry_eligible = False
            unknown_classification: str | None = None
            retry_reason: str | None = None
        else:
            occ_complete = False
            occ_retry_eligible, unknown_classification, retry_reason = _classify_unknown(
                occurrence=occurrence,
                matches=matches,
                item_failure=item_failure,
                assessment_complete=assessment_complete,
                retry_eligible=retry_eligible,
                attempts_used=effective_attempts,
                max_attempts=bounded_max_attempts,
                unsupported_occurrence_ids=unsupported_ids,
                failure_reason=failure_reason,
                structural_failure=structural_failure,
                unsupported_assessor=unsupported_assessor,
            )

        provenance_items = (
            [item for item, st in zip(matches, states) if st == state]
            if state in {"S", "P"} and any(st == state for st in states)
            else matches
        )
        item_findings = [
            {
                "evidence_id": str(item["evidence_id"]),
                "state": item_state,
                "contradiction": _is_contradiction(item) or qualifier_conflict,
                "qualifier_failure": qualifier_conflict or _norm(item.get("qualifier_status"))
                in {"contradicted", "qualifier_failure", "failed"},
                "unmet_qualifiers": item_unmet,
            }
            for item, (item_state, item_unmet, qualifier_conflict) in zip(matches, assessed_items)
            if item.get("evidence_id")
        ]
        # A local project that fails a qualifier does not refute another record
        # which proves it. Only explicit, independently sourced authoritative
        # contradictions survive at clause level once full proof exists.
        proof_ids = {
            row["evidence_id"] for row in item_findings
            if row["state"] == "S" or (row["state"] == "P" and not row["contradiction"])
        }
        conflict_items = [
            (item, qualifier_conflict)
            for item, (_, _, qualifier_conflict) in zip(matches, assessed_items)
            if state != "S" or (
                item.get("reviewed") is True
                and item.get("evidence_id")
                and str(item["evidence_id"]) not in proof_ids
                and _provenance(item) == 3
                and (item.get("contradiction") is True or item.get("contradicted") is True)
            )
        ]
        result = {
            "occurrence_id": occurrence.occurrence_id,
            "category": occurrence.category,
            "source_wording": occurrence.source_wording,
            "source_requirement_id": occurrence.source_requirement_id,
            "qualifiers": dict(occurrence.qualifiers),
            "state": state,
            "evidence_findings": item_findings,
            # A positive occurrence verdict is backed only by the evidence that
            # individually reached that state. Other matched records may be
            # unresolved or reviewed negatives and must not inherit S/P.
            "evidence_ids": sorted(
                {
                    str(item.get("evidence_id") or "")
                    for item, item_state in zip(matches, states)
                    if item.get("evidence_id")
                    and (state not in {"S", "P"} or item_state in {"S", "P"})
                }
            ),
            "contradiction": any(_is_contradiction(item) or conflict for item, conflict in conflict_items),
            "qualifier_failure": any(
                _norm(item.get("qualifier_status")) in {"contradicted", "qualifier_failure", "failed"}
                or conflict
                for item, conflict in conflict_items
            ),
            "unmet_qualifiers": unmet_qualifiers,
            "unmet_parts": unmet_parts,
            "_part_paths": part_paths,
            "provenance": min((_provenance(item) for item in provenance_items), default=0),
            "compound_child": occurrence.occurrence_id in compound_child_ids,
            "failure_derived": item_failure,
            "assessment_complete": bool(occ_complete and assessment_complete and not item_failure),
            "retry_eligible": bool(occ_retry_eligible),
            "retry_reason": retry_reason,
            "unknown_classification": unknown_classification,
            "attempts_used": effective_attempts,
        }
        return remember(key, result)

    def selected_leaf_findings(root: dict[str, Any]) -> list[dict[str, Any]]:
        pending = list(reversed(root["_selected_children"]))
        visited: set[int] = set()
        findings: list[dict[str, Any]] = []
        while pending:
            row = pending.pop()
            if id(row) in visited:
                continue
            visited.add(id(row))
            if "_selected_children" in row:
                pending.extend(reversed(row["_selected_children"]))
            elif row.get("evidence_findings"):
                findings.append({
                    key: row[key]
                    for key in ("occurrence_id", "source_wording", "category", "evidence_findings")
                })
        return findings

    # Display diagnostics remain unscoped. Only the findings from the actual
    # selected branches, with their inherited qualifiers, may go to Ranking.
    output = []
    for occurrence in occurrence_list:
        result = assess(occurrence)
        row = {key: value for key, value in result.items() if not key.startswith("_")}
        if "_selected_children" in result and occurrence.occurrence_id not in compound_child_ids:
            row["scoped_evidence_findings"] = selected_leaf_findings(result)
        output.append(row)
    return output


def iter_scoped_evidence_states(
    coverage: Mapping[str, Any] | None,
) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """Yield the top-level requirement and applicable item assessment state."""
    for root in (coverage or {}).get("states") or []:
        if not isinstance(root, Mapping):
            continue
        if root.get("compound_operator") or "satisfying_child_ids" in root:
            # Historical display diagnostics cannot establish inherited qualifiers.
            for leaf in root.get("scoped_evidence_findings") or []:
                if isinstance(leaf, Mapping):
                    yield root, leaf
        else:
            yield root, root


def build_evidence_manifest(
    evidence: Iterable[Mapping[str, Any]],
    *,
    max_items: int | None = None,
    projection_version: str = "evidence_projection_v1",
) -> dict[str, Any]:
    """Build a bounded display manifest plus a complete integrity reference set."""
    refs: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    invalid_references: list[dict[str, Any]] = []
    for index, item in enumerate(evidence):
        if not isinstance(item, Mapping):
            invalid_references.append({"index": index, "reason": "reference_not_mapping"})
            continue
        evidence_id = str(item.get("evidence_id") or "").strip()
        occurrence_id = str(item.get("occurrence_id") or item.get("requirement_id") or "").strip()
        if not evidence_id or not occurrence_id:
            invalid_references.append(
                {
                    "index": index,
                    "reason": "reference_identity_missing",
                    "occurrence_id": occurrence_id or None,
                    "evidence_id": evidence_id or None,
                }
            )
            continue
        explicit_occurrence_ids = {
            str(item.get(key) or "").strip()
            for key in ("occurrence_id", "requirement_instance_id")
            if str(item.get(key) or "").strip()
        }
        if len(explicit_occurrence_ids) > 1:
            invalid_references.append(
                {"index": index, "reason": "occurrence_identity_conflict", "occurrence_ids": sorted(explicit_occurrence_ids)}
            )
            continue
        revision = str(item.get("evidence_revision") or item.get("revision") or "").strip()
        content_hash = str(item.get("content_hash") or item.get("evidence_content_hash") or "").strip()
        if not revision and not content_hash:
            invalid_references.append(
                {"index": index, "reason": "evidence_revision_or_content_hash_missing", "occurrence_id": occurrence_id, "evidence_id": evidence_id}
            )
            continue
        key = (occurrence_id, evidence_id, revision, content_hash)
        refs[key] = {
            "occurrence_id": occurrence_id,
            "evidence_id": evidence_id,
            "evidence_revision": revision or None,
            "content_hash": content_hash or None,
            "projection_version": projection_version,
        }
    ordered = [refs[key] for key in sorted(refs)]
    limit = max_items if max_items is not None else len(ordered)
    overflow = max(0, len(ordered) - max(0, int(limit)))
    return {
        "schema_version": "shortlist_evidence_manifest_v1",
        "projection_version": projection_version,
        "references": ordered,
        "display_references": ordered[:max(0, int(limit))],
        "overflow": overflow,
        "invalid_references": invalid_references,
        "integrity_complete": overflow == 0 and not invalid_references,
    }


def validate_evidence_manifest(
    manifest: Mapping[str, Any],
    evidence: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    if str(manifest.get("schema_version") or "") != "shortlist_evidence_manifest_v1":
        raise ValueError("evidence_manifest_schema_invalid")
    references = manifest.get("references")
    display_references = manifest.get("display_references")
    invalid_references = manifest.get("invalid_references")
    if not isinstance(references, list) or not isinstance(display_references, list):
        raise ValueError("evidence_manifest_references_missing")
    if invalid_references:
        raise ValueError("evidence_manifest_reference_invalid")
    try:
        overflow = int(manifest.get("overflow") or 0)
    except (TypeError, ValueError):
        raise ValueError("evidence_manifest_overflow") from None
    if overflow < 0 or overflow > 0 or manifest.get("integrity_complete") is not True:
        raise ValueError("evidence_manifest_overflow")
    seen: set[tuple[str, str, str, str]] = set()
    for ref in references:
        if not isinstance(ref, Mapping):
            raise ValueError("evidence_manifest_reference_invalid")
        key = tuple(str(ref.get(name) or "") for name in ("occurrence_id", "evidence_id", "evidence_revision", "content_hash"))
        if not key[0] or not key[1] or key in seen:
            raise ValueError("evidence_manifest_reference_conflict")
        seen.add(key)
    if display_references != references[: len(display_references)]:
        raise ValueError("evidence_manifest_display_reference_conflict")
    if evidence is not None:
        expected = build_evidence_manifest(evidence, projection_version=str(manifest.get("projection_version") or ""))
        if expected.get("references") != references:
            raise ValueError("evidence_manifest_reference_stale")
    return dict(manifest)


def validate_shortlist_coverage_fingerprints(
    coverage: Mapping[str, Any],
    *,
    expected_components: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload = coverage.get("coverage_fingerprints") or coverage.get("fingerprints")
    if not isinstance(payload, Mapping):
        raise ValueError("coverage_fingerprints_missing")
    return validate_coverage_fingerprints(payload, expected_components=expected_components)


def _category_summary(results: list[Mapping[str, Any]], category: str) -> dict[str, Any]:
    values = [
        result
        for result in results
        if str(result.get("category") or "") == category
        and not result.get("compound_child")
    ]
    counts = {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0}
    for result in values:
        state = str(result.get("state") or "U")
        counts[{"S": "supported", "P": "partial", "E": "not_evidenced", "U": "unknown"}.get(state, "unknown")] += 1
    total = len(values)
    return {**counts, "total": total, "ratio": (counts["supported"] / total if total else None), "active": bool(total)}


def build_coverage_summary(results: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows = [dict(result) for result in results]
    top_level_rows = [row for row in rows if not row.get("compound_child")]
    compound_diagnostics = [row for row in rows if row.get("compound_child")]
    categories = {category: _category_summary(rows, category) for category in ("required", "duties", "preferred")}
    active_core = [categories[category] for category in ("required", "duties") if categories[category]["active"]]
    ranking_language = ranking_language_scope_summary(top_level_rows)
    active_results = [
        result
        for result in top_level_rows
        if str(result.get("category") or "") in {"required", "duties", "preferred"}
    ]
    total = len(active_results)
    supported = sum(str(result.get("state")) == "S" for result in active_results)
    partial = sum(str(result.get("state")) == "P" for result in active_results)
    not_evidenced = sum(str(result.get("state")) == "E" for result in active_results)
    unknown = sum(str(result.get("state")) == "U" for result in active_results)
    failure_derived = any(bool(result.get("failure_derived")) for result in rows)
    assessment_complete = all(bool(result.get("assessment_complete", True)) for result in rows)
    retry_eligible = any(bool(result.get("retry_eligible")) for result in rows)
    retry_reasons = sorted(
        {
            str(result["retry_reason"])
            for result in top_level_rows
            if result.get("retry_reason")
        }
    )
    unknown_classifications = sorted(
        {
            str(result["unknown_classification"])
            for result in top_level_rows
            if result.get("unknown_classification")
        }
    )
    return {
        "required": categories["required"],
        "duties": categories["duties"],
        "preferred": categories["preferred"],
        "active_core_mask": {"required": categories["required"]["active"], "duties": categories["duties"]["active"]},
        "balanced_core_support": min((float(metric["ratio"]) for metric in active_core), default=None),
        "assessment_completeness": ((supported + partial + not_evidenced) / total if total else 1.0),
        "assessment_complete": assessment_complete,
        "failure_derived": failure_derived,
        "retry_eligible": retry_eligible,
        "retry_reasons": retry_reasons,
        "unknown_classifications": unknown_classifications,
        "unknown_rate": (unknown / total if total else 0.0),
        "evidence_validity_provenance": min((int(result.get("provenance") or 0) for result in top_level_rows if str(result.get("category") or "") in {"required", "duties"}), default=0),
        "confirmed_critical_gaps": len({
            str(result.get("occurrence_id"))
            for result in top_level_rows
            if str(result.get("category") or "") in {"required", "duties"}
            and (result.get("contradiction") or result.get("qualifier_failure"))
        }),
        "total": total,
        "states": top_level_rows,
        "compound_diagnostics": compound_diagnostics,
        **({"ranking_only_language": ranking_language} if ranking_language else {}),
        **({"job_conditions": [row for row in top_level_rows if row.get("category") == "job_condition"]}
           if any(row.get("category") == "job_condition" for row in top_level_rows) else {}),
    }


def _ratio(summary: Mapping[str, Any], category: str) -> float | None:
    value = (summary.get(category) or {}).get("ratio")
    return None if value is None else float(value)


def _category_metrics(summary: Mapping[str, Any], category: str) -> tuple[float, float] | None:
    """Return (full_support_ratio, positive_support_ratio) keeping S distinct from P."""
    full = _ratio(summary, category)
    if full is None:
        return None
    metric = summary.get(category) or {}
    total = int(metric.get("total") or 0) if isinstance(metric, Mapping) else 0
    if total > 0:
        positive = (int(metric.get("supported") or 0) + int(metric.get("partial") or 0)) / total
    else:
        positive = full
    return (full, max(full, positive))


def _dominance_inputs(
    row: Mapping[str, Any],
) -> tuple[Any, tuple[tuple[float, float] | None, ...]]:
    coverage = row.get("coverage") or row.get("coverage_summary") or {}
    return coverage.get("active_core_mask"), tuple(
        _category_metrics(coverage, category) for category in ("required", "duties")
    )


def _dominates_metrics(
    left: tuple[tuple[float, float] | None, ...],
    right: tuple[tuple[float, float] | None, ...],
) -> bool:
    better = False
    for lhs, rhs in zip(left, right, strict=True):
        if lhs is None or rhs is None:
            if lhs != rhs:
                return False
            continue
        if not (lhs[0] >= rhs[0] and lhs[1] >= rhs[1]):
            return False
        better = better or lhs != rhs
    return better


def dominates(lhs: Mapping[str, Any], rhs: Mapping[str, Any]) -> bool:
    left_mask, left = _dominance_inputs(lhs)
    right_mask, right = _dominance_inputs(rhs)
    return left_mask == right_mask and _dominates_metrics(left, right)


def build_pareto_fronts(rows: Iterable[Mapping[str, Any]]) -> list[list[dict[str, Any]]]:
    copied = [dict(row) for row in rows]
    # Actual masks are tiny boolean maps. Group by equality (as dominates
    # does), so equal vectors need to participate in depth calculation once.
    groups: list[tuple[Any, dict[tuple[tuple[float, float] | None, ...], list[int]]]] = []
    for index, row in enumerate(copied):
        mask, metrics = _dominance_inputs(row)
        for group_mask, vectors in groups:
            if mask == group_mask:
                break
        else:
            vectors = {}
            groups.append((mask, vectors))
        vectors.setdefault(metrics, []).append(index)

    depths = [0] * len(copied)
    for _, vectors in groups:
        order = sorted(
            vectors,
            key=lambda metrics: tuple(metric or (float("-inf"), float("-inf")) for metric in metrics),
            reverse=True,
        )
        # All strict dominators precede the vector in descending order.
        prior: list[tuple[tuple[tuple[float, float] | None, ...], int]] = []
        for metrics in order:
            depth = 0
            for other, other_depth in prior:
                if other_depth >= depth and _dominates_metrics(other, metrics):
                    depth = other_depth + 1
            prior.append((metrics, depth))
            for index in vectors[metrics]:
                depths[index] = depth

    fronts: list[list[dict[str, Any]]] = [[] for _ in range(max(depths, default=-1) + 1)]
    for row, depth in zip(copied, depths, strict=True):
        fronts[depth].append(row)
    for front in fronts:
        front.sort(key=lambda row: str(row.get("canonical_job_identity") or row.get("job_url") or ""))
    return fronts


def _extract_exclusion_reasons(row: Mapping[str, Any]) -> list[str]:
    reasons: list[str] = []
    for key in (
        "legacy_exclusion_reasons",
        "exclusion_reasons",
        "rejection_reasons",
        "rule_filter_reasons",
        "screening_exclusion_reasons",
        "reasons",
    ):
        raw = row.get(key)
        if isinstance(raw, (list, tuple, set)):
            reasons.extend(str(item).strip() for item in raw if str(item).strip())
    return reasons


def _has_objective_credential_review(row: Mapping[str, Any]) -> bool:
    return any(
        isinstance(mark, Mapping) and mark.get("code") == "objective_credential_review"
        for field in ("rule_filter_marks", "marks")
        for mark in (row.get(field) or [])
    )


def _is_hard_screening_excluded(row: Mapping[str, Any]) -> bool:
    """Return True if an authoritative Screening hard constraint excluded this job."""
    if (
        row.get("confirmed_eligibility_failed") is True
        or row.get("screening_confirmed_exclusion") is True
        or _norm(row.get("eligibility_decision")) == "reject"
        or "objective_credential_conflict" in {_norm(reason) for reason in _extract_exclusion_reasons(row)}
    ):
        return True
    excluded = bool(
        row.get("hard_excluded") is True
        or row.get("screening_excluded") is True
        or row.get("screening_hard_excluded") is True
        or row.get("rule_filter_passed") is False
        or row.get("screening_passed") is False
    )
    if not excluded:
        for key in (
            "filter_disposition",
            "shortlist_filter_disposition",
            "eligibility_disposition",
            "screening_disposition",
            "evaluation_pool_reason",
        ):
            if _norm(row.get(key)) in _HARD_SCREENING_DISPOSITIONS:
                excluded = True
                break
    if not excluded:
        for key in ("screening_status", "rule_filter_status", "eligibility_status"):
            if _norm(row.get(key)) in _HARD_SCREENING_STATUSES:
                excluded = True
                break
    if not excluded:
        return False

    if (
        row.get("seniority_confirmed") is not True
        and row.get("confirmed_eligibility_failed") is not True
        and row.get("screening_confirmed_exclusion") is not True
        and is_explicit_student_or_entry_level_role(row)
    ):
        reasons = [_norm(r) for r in _extract_exclusion_reasons(row)]
        soft_or_seniority = {"seniority_mismatch", "missing_fit_context", "must_have_skill_missing", "domain_not_preferred"}
        if reasons and "seniority_mismatch" in reasons and all(r in soft_or_seniority for r in reasons):
            return False
    return True


def _support_tier(row: Mapping[str, Any]) -> tuple[int, str]:
    """Return global support tier (0=positive S/P, 1=unresolved U, 2=reviewed E)."""
    coverage = row.get("coverage") or row.get("coverage_summary") or {}
    active_mask = coverage.get("active_core_mask") or {}
    core_states = [
        state
        for state in (coverage.get("states") or [])
        if isinstance(state, Mapping)
        and not state.get("compound_child")
        and str(state.get("category") or "required") in {"required", "duties"}
    ]
    if any(str(state.get("state") or "") in {"S", "P"} for state in core_states):
        return 0, SUPPORT_TIER_LABELS[0]

    for category in ("required", "duties"):
        metric = coverage.get(category) or {}
        if not isinstance(metric, Mapping):
            continue
        is_active = bool(active_mask.get(category)) if category in active_mask else (metric.get("ratio") is not None or int(metric.get("total") or 0) > 0)
        if not is_active:
            continue
        if int(metric.get("supported") or 0) + int(metric.get("partial") or 0) > 0:
            return 0, SUPPORT_TIER_LABELS[0]
        ratio = metric.get("ratio")
        if ratio is not None and float(ratio) > 0.0:
            return 0, SUPPORT_TIER_LABELS[0]

    if not any(_category_metrics(coverage, category) is not None for category in ("required", "duties")):
        # No extracted core clauses is insufficient evidence, not a reviewed rejection.
        return 1, SUPPORT_TIER_LABELS[1]
    if any(str(state.get("state") or "") == "U" for state in core_states):
        return 1, SUPPORT_TIER_LABELS[1]
    if coverage.get("assessment_complete") is False or bool(coverage.get("failure_derived")):
        return 1, SUPPORT_TIER_LABELS[1]
    if float(coverage.get("unknown_rate") or 0.0) > 0.0:
        return 1, SUPPORT_TIER_LABELS[1]
    for category in ("required", "duties"):
        metric = coverage.get(category) or {}
        if not isinstance(metric, Mapping):
            continue
        if int(metric.get("unknown") or 0) > 0:
            return 1, SUPPORT_TIER_LABELS[1]
        is_active = bool(active_mask.get(category)) if category in active_mask else (int(metric.get("total") or 0) > 0)
        if is_active and int(metric.get("total") or 0) > 0 and int(metric.get("not_evidenced") or 0) == 0 and not any(
            str(state.get("state") or "") == "E" for state in core_states
        ):
            return 1, SUPPORT_TIER_LABELS[1]

    return 2, SUPPORT_TIER_LABELS[2]


# This is only an extraction check. Raw text never becomes a canonical clause
# or an eligibility verdict; the conservative parser can legitimately miss it.
_RAW_JD_CHAR_LIMIT = 12_000
_RAW_JD_LINE_LIMIT = 160
_REQUIRED_HEADING = re.compile(
    r"(?:requirements|required qualifications|required skills|mandatory requirements|"
    r"minimum qualifications|must[- ]haves?|anforderungen|voraussetzungen|muss[- ]kriterien)",
    re.IGNORECASE,
)
_RAW_BULLET = re.compile(r"^(?:[-*•▪]|\d+[.)])\s+(.+)$")
_RAW_WORD = re.compile(r"[^\W_]+[+#]*")
_RAW_STOP_WORDS = frozenset({
    "a", "an", "and", "of", "or", "to", "the", "with", "for", "in", "are", "is", "must",
    "required", "mandatory", "have", "at", "least", "experience", "knowledge", "skills",
    "und", "oder", "mit", "in", "von", "eine", "einen", "ein", "sind", "erforderlich", "kenntnisse",
})
_MANDATORY_DETAIL = re.compile(
    r"\b(?:licen[cs]es?|permits?|clearances?|authori[sz]ation|visa|führerschein|"
    r"arbeitserlaubnis|sicherheitsüberprüfung)\b"
)


def _raw_words(text: str) -> set[str]:
    return {
        "license" if token in {"license", "licenses", "licence", "licences"} else token
        for token in _RAW_WORD.findall(text.casefold())
    } - _RAW_STOP_WORDS


def _mandatory_details(text: str) -> set[str]:
    return {
        "license" if detail in {"license", "licenses", "licence", "licences"} else
        detail.replace("authorisation", "authorization")
        for detail in _MANDATORY_DETAIL.findall(text.casefold())
    }


def _unrepresented_required_bullets(text: str, core_wording: list[str]) -> list[str]:
    core_tokens = {_words for wording in core_wording if (_words := frozenset(_raw_words(wording)))}
    core_details = _mandatory_details(" ".join(core_wording))
    observed: set[frozenset[str]] = set()
    unmatched: list[str] = []
    in_requirements = False
    for raw_line in text.splitlines()[:_RAW_JD_LINE_LIMIT]:
        line = raw_line.strip()
        if not line:
            continue
        if _REQUIRED_HEADING.fullmatch(line.strip("#*: ").strip()):
            in_requirements = True
            continue
        bullet = _RAW_BULLET.fullmatch(line)
        if bullet is None:
            in_requirements = False
            continue
        if not in_requirements:
            continue
        clause = bullet[1]
        if _mandatory_details(clause) - core_details:
            return [clause[:220]]
        terms = frozenset(_raw_words(clause))
        if terms:
            observed.add(terms)
            if len(unmatched) < 2 and not any(existing <= terms or terms <= existing for existing in core_tokens):
                unmatched.append(clause[:220])
    # A lexical difference alone is not concrete evidence of an omission:
    # allow paraphrases unless structural cardinality corroborates it.
    return unmatched if len(observed) > len(core_tokens) else []


def _raw_profile_pattern(terms: Iterable[str], *, limit: int = 120) -> re.Pattern[str] | None:
    normalized = sorted({
        " ".join(term.casefold().split())
        for term in terms
        if isinstance(term, str) and 2 <= len(term.strip()) <= 80
    }, key=lambda value: (-len(value), value))[:limit]
    if not normalized:
        return None
    alternatives = "|".join(re.escape(term).replace(r"\ ", r"[ \t]+") for term in normalized)
    return re.compile(rf"(?<![\w+#])(?:{alternatives})(?![\w+#])")


def _stamp_extraction_confidence(
    row: dict[str, Any], profile_pattern: re.Pattern[str] | None, raw_description: str | None,
) -> None:
    coverage = row.get("coverage") or row.get("coverage_summary") or {}
    wording = [
        str(state.get("source_wording") or state.get("requirement") or "")
        for state in coverage.get("states") or []
        if isinstance(state, Mapping) and str(state.get("category") or "") in {"required", "duties"}
    ]
    text = str(
        raw_description or row.get("raw_description") or row.get("description")
        or row.get("description_cleaned") or ""
    )[
        :_RAW_JD_CHAR_LIMIT
    ]
    reasons = []
    if row.get("enrich_reuse_status") == "enrichment_fallback":
        reasons.append("enrichment_fallback")
    if any(
        isinstance(clause, Mapping)
        and clause.get("required") is True
        and clause.get("compound_operator") in ("AND", "OR")
        and clause.get("source_grounding") == "unverified"
        for clause in row.get("mandatory_clauses") or []
    ):
        reasons.append("unverified_compound_requirement")
    snippets: list[str] = []
    if all(_category_metrics(coverage, category) is None for category in ("required", "duties")):
        reasons.append("no_extracted_core_clauses")
    elif wording and (snippets := _unrepresented_required_bullets(text, wording)):
        reasons.append("raw_required_bullet_not_represented")
    if snippets:
        row["shortlist_unverified_source_clauses"] = snippets
    else:
        row.pop("shortlist_unverified_source_clauses", None)
    row["shortlist_extraction_confidence"] = "uncertain" if reasons else "no_uncertainty_signal"
    row["shortlist_uncertainty_reasons"] = reasons
    row["shortlist_raw_profile_match_count"] = (
        len({" ".join(match.group().split()) for match in profile_pattern.finditer(text.casefold())})
        if reasons and profile_pattern is not None
        else 0
    )


# Conservative bilingual relevance aliases. These are not requirement proof;
# they only align the fallback's weak lexical signal to the profile vocabulary.
_FALLBACK_SKILL_ALIASES = {
    "datenanalyse": "data analysis", "datenmodellierung": "data modeling",
    "datenqualität": "data quality", "datenvisualisierung": "data visualization",
    "berichtswesen": "reporting", "prozessoptimierung": "process improvement",
    "prozessautomatisierung": "workflow automation",
    "workflow-automatisierung": "workflow automation",
    "excel": "microsoft excel", "powerpoint": "microsoft powerpoint",
}
_FALLBACK_TITLE_ALIASES = (
    (r"\bkünstliche[rn]? intelligenz\b|\bki\b", "ai"),
    (r"\bdatenanaly(?:se|tik)\b", "data analysis"),
    (r"\bdatenwissenschaft(?:en)?\b", "data science"),
    (r"\bdatenvisualisierung\b", "data visualization"),
    (r"\bautomatisierung\b", "automation"),
    (r"\bstrategie\b", "strategy"),
    (r"\bprozessoptimierung\b", "process improvement"),
)
_TRAINING_TRACK_TITLE = re.compile(
    r"\b(?:abiturientenprogramm|fos[- ]praktik\w*|dualer?\s+student\w*|"
    r"duales studium|berufsbegleitende\w*[: ]+r?\s*student\w*|"
    r"werde fachinformatiker\w*|ausbildung zum|ausbildung zur)\b", re.IGNORECASE,
)


def _fallback_title_text(title: str) -> str:
    normalized = title.casefold()
    for pattern, replacement in _FALLBACK_TITLE_ALIASES:
        normalized = re.sub(pattern, replacement, normalized)
    return normalized


def _shortlist_fallback_context(
    profile: Mapping[str, Any], terms: Iterable[str], config: Mapping[str, Any],
) -> dict[str, Any]:
    from fitcv.candidate import infer_role_family
    from fitcv.semantic_snapshot import compile_semantic_policy, resolve_semantic_value, runtime_semantic_map

    policy = config.get("semantic_policy")
    if not isinstance(policy, Mapping):
        policy = compile_semantic_policy(config)
    preferences = profile.get("search_preferences") or {}
    def role(value: object) -> str:
        return _norm(resolve_semantic_value(value, "role_family", policy))
    target_role = str(preferences.get("target_role") or "")
    target_families = {role(value) for value in preferences.get("role_families") or [] if value}
    if target_role:
        target_families.add(role(infer_role_family(target_role, config=dict(config))))
    target_families.discard("")
    related_families = set()
    neighbors = (config.get("role_taxonomy") or {}).get("role_family_neighbors") or {}
    for family, values in neighbors.items():
        canonical = role(family)
        resolved = {role(value) for value in values} if isinstance(values, (list, tuple)) else set()
        if canonical in target_families:
            related_families.update(resolved)
        elif resolved & target_families:
            related_families.add(canonical)
    historical_families = {
        role(value.get("name")) if isinstance(value, Mapping) else role(value)
        for value in profile.get("role_families") or []
        if not isinstance(value, Mapping) or str(value.get("support_status") or "supported") == "supported"
    }
    concrete_terms = {str(value).strip().casefold() for value in terms if str(value).strip()}
    supported = {resolve_semantic_value(value, "skill", policy) for value in concrete_terms}
    aliases = dict(runtime_semantic_map(policy, "skill"))
    bilingual = {alias: resolve_semantic_value(skill, "skill", policy)
                 for alias, skill in _FALLBACK_SKILL_ALIASES.items()
                 if resolve_semantic_value(skill, "skill", policy) in supported}
    lexical_terms = concrete_terms | supported | {str(alias) for alias, target in aliases.items() if target in supported} | set(bilingual)
    # Title words appearing in several independent profile skills or the
    # declared role preferences provide a weak relevance signal, never proof.
    tokens = Counter(token for value in concrete_terms for token in set(re.findall(r"[^\W_]+", value)))
    target_tokens = set(re.findall(r"[^\W_]+", " ".join([target_role, *sorted(target_families)]).casefold()))
    stop = {"and", "the", "for", "with", "from", "und", "der", "die", "das", "microsoft", "google", "skills", "work", "working"}
    title_tokens = {word for word, count in tokens.items() if count >= 2} | target_tokens
    title_tokens = {word for word in title_tokens if (len(word) >= 3 or word in {"ai", "ml", "bi", "ki"}) and word not in stop}
    return {
        "policy": policy, "role": role, "target_families": target_families,
        "related_families": related_families, "historical_families": historical_families,
        "pattern": _raw_profile_pattern(lexical_terms, limit=512), "title_tokens": title_tokens,
        "bilingual_skill_aliases": bilingual,
        # A school-leaver or new-degree training track is lower relevance to
        # an already tertiary-educated candidate targeting a junior job. This
        # is deliberately a soft signal, never an eligibility gate.
        "prioritize_junior_work": bool(target_families) and str(preferences.get("seniority_target") or "").casefold() == "junior"
        and any(re.search(r"\b(?:bachelor|master|phd|doctorate)\b", str(row.get("degree") or ""), re.IGNORECASE)
                for row in profile.get("education") or [] if isinstance(row, Mapping)),
        "config": dict(config),
    }


def _shortlist_fallback_signals(row: Mapping[str, Any], context: Mapping[str, Any], raw_description: str | None) -> dict[str, Any]:
    from fitcv.candidate import infer_role_family
    from fitcv.semantic_snapshot import resolve_semantic_value

    title = str(row.get("title") or row.get("job_title") or "")
    explicit = row.get("job_family") or row.get("role_family")
    family = context["role"](explicit or infer_role_family(title, config=context["config"]))
    # Prefer the declared family, but retain an independently inferred title
    # family (e.g. "business analytics") when enrichment used a custom label.
    normalized_title = _fallback_title_text(title)
    title_family = context["role"](infer_role_family(normalized_title, config=context["config"]))
    inferred_family = context["role"](infer_role_family(str(explicit or "").replace("_", " "), config=context["config"]))
    families = {family, title_family, inferred_family} - {""}
    role_fit = 1.0 if families & context["target_families"] else (
        0.75 if families & context["related_families"] else 0.55 if families & context["historical_families"] else 0.0
    )
    title_hits = sorted(set(re.findall(r"[^\W_]+", normalized_title)) & context["title_tokens"])
    family_hits = sorted(set(re.findall(r"[^\W_]+", family)) & context["title_tokens"])
    pattern = context["pattern"]
    def lexical_matches(value: str) -> set[str]:
        if pattern is None:
            return set()
        normalized = [" ".join(match.group().split()) for match in pattern.finditer(value.casefold())]
        return {context["bilingual_skill_aliases"].get(term) or resolve_semantic_value(term, "skill", context["policy"]) for term in normalized}
    coverage = row.get("coverage") or row.get("coverage_summary") or {}
    core = [state for state in coverage.get("states") or [] if isinstance(state, Mapping) and not state.get("compound_child") and state.get("category") in {"required", "duties"}]
    scope_hits = lexical_matches(" ".join(str(state.get("source_wording") or "") for state in core))
    raw_hits = lexical_matches(str(raw_description or row.get("raw_description") or row.get("description") or row.get("description_cleaned") or "")[:_RAW_JD_CHAR_LIMIT])
    positive = sum(1.0 if state.get("state") == "S" else 0.5 if state.get("state") == "P" else 0.0 for state in core)
    preferred = coverage.get("preferred") or {}
    preferred_positive = min(1.0, (int(preferred.get("supported") or 0) + 0.5 * int(preferred.get("partial") or 0)) / 3)
    # An enriched compound family (e.g. business_analytics) may be a useful
    # adjacent role even without a configured alias. Require corroboration by
    # title AND candidate skills, not merely a generic shared family word.
    if not role_fit and (scope_hits or raw_hits):
        title_words = set(re.findall(r"[^\W_]+", normalized_title))
        if any(
            family.endswith("_" + target) and set(target.split("_")) <= title_words
            for target in context["target_families"]
        ):
            role_fit = 0.65
    # Raw overlap is deliberately weaker than role/title fit, scoped overlaps
    # and verified positive evidence. Unknown states are not negative evidence.
    # Non-descriptive postings (e.g. open-ended internship titles) can still
    # have a meaningful enriched family. Require more than a generic single word.
    family_signal = 0.8 if len(family_hits) >= 2 else 0.0
    title_signal = max(min(1.0, len(title_hits) / 3), family_signal)
    role_or_title = max(role_fit, 0.7 * title_signal)
    training_track_penalty = 0.28 if context.get("prioritize_junior_work") and (
        _TRAINING_TRACK_TITLE.search(title) or re.search(r"\b(?:duales studium|berufsausbildung)\b", str(row.get("contract_type") or ""), re.IGNORECASE)
    ) else 0.0
    score = (
        0.40 * role_or_title + 0.12 * title_signal
        + 0.20 * min(1.0, len(scope_hits) / 4)
        + 0.10 * min(1.0, len(raw_hits) / 6)
        + 0.15 * min(1.0, positive / 4) + 0.03 * preferred_positive
        - 0.15 * min(2, int(coverage.get("confirmed_critical_gaps") or 0))
        - training_track_penalty
    )
    return {
        "score": round(score, 6), "role_fit": role_fit, "job_family": family, "title_family": title_family,
        "title_terms": title_hits, "family_terms": family_hits, "inferred_family": inferred_family,
        "scoped_matched_skills": sorted(scope_hits), "raw_matched_skills": sorted(raw_hits),
        "observed_core_support_weight": positive,
        "training_track_penalty": training_track_penalty,
    }


def _degraded_shortlist_selection(rows: list[dict[str, Any]]) -> dict[str, Any]:
    semantic_fallback_count = 0
    high_unknown_count = 0
    for row in rows:
        provenance = row.get("semantic_retrieval_provenance") or {}
        if isinstance(provenance, Mapping) and provenance.get("requested_enabled"):
            intentionally_deferred = (
                provenance.get("execution_mode") == SHORTLIST_PROOF_RETRIEVAL_MODE
                and provenance.get("disabled_reason") == SHORTLIST_SEMANTIC_DEFERRED_REASON
                and not provenance.get("refreshable_degradation")
                and not provenance.get("lexical_fallback_channels")
            )
            if not intentionally_deferred and (not provenance.get("enabled") or provenance.get("lexical_fallback_channels")):
                semantic_fallback_count += 1
        coverage = row.get("coverage") or row.get("coverage_summary") or {}
        core_metrics = [coverage.get(category) or {} for category in ("required", "duties")]
        total = sum(int(metric.get("total") or 0) for metric in core_metrics)
        unknown = sum(int(metric.get("unknown") or 0) for metric in core_metrics)
        if not total or unknown * 2 >= total:
            high_unknown_count += 1
    count = len(rows)
    reasons = []
    if count and semantic_fallback_count * 2 >= count:
        reasons.append("semantic_retrieval_degraded")
    if count and high_unknown_count * 2 >= count:
        reasons.append("majority_core_coverage_unresolved")
    return {"enabled": bool(reasons), "reasons": reasons, "semantic_fallback_jobs": semantic_fallback_count, "high_unknown_core_jobs": high_unknown_count, "evaluated_jobs": count}


def _reserve_uncertain_slot(ordered: list[dict[str, Any]], ai_cutoff: int) -> dict[str, Any] | None:
    # Preserve the primary slot and avoid promoting weak/unsupported rows or
    # taking a second rescue when a plausible uncertain job already gets scored.
    if not 2 <= ai_cutoff < len(ordered):
        return None
    plausible = [
        (index, row)
        for index, row in enumerate(ordered)
        if row["shortlist_extraction_confidence"] == "uncertain"
        and row["shortlist_raw_profile_match_count"] >= 2
        and row["support_tier"] != "reviewed_no_support"
    ]
    if not plausible or plausible[0][0] < ai_cutoff:
        return None
    def has_clean_positive_support(row: Mapping[str, Any]) -> bool:
        # Keep the guard aligned with admission: both verified full support
        # and attributable partial core support make a clean row positive.
        return (
            row["shortlist_extraction_confidence"] != "uncertain"
            and row["support_tier"] == SUPPORT_TIER_LABELS[0]
        )

    replacement_index = next(
        (index for index in range(ai_cutoff - 1, 0, -1) if not has_clean_positive_support(ordered[index])),
        None,
    )
    if replacement_index is None:
        return None
    index, _ = max(plausible, key=lambda pair: pair[1]["shortlist_raw_profile_match_count"])
    rescued = ordered.pop(index)
    displaced = ordered[replacement_index]
    ordered[replacement_index] = rescued
    ordered.insert(ai_cutoff, displaced)
    return rescued


def _sort_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    coverage = row.get("coverage") or row.get("coverage_summary") or {}
    preferred = _ratio(coverage, "preferred")
    # Front depths are assigned within a category mask and cannot be compared
    # across masks. Use mean observed coverage at the global cutoff. An absent
    # category contributes no denominator; unresolved clauses in an active
    # category still do. Strict dominance within a mask improves this key.
    metrics = [
        metric
        for category in ("required", "duties")
        if (metric := _category_metrics(coverage, category)) is not None
    ]
    denominator = len(metrics) or 1
    return (
        -sum(full for full, _ in metrics) / denominator,
        -sum(positive for _, positive in metrics) / denominator,
        -len(metrics),
        -int(coverage.get("evidence_validity_provenance") or 0),
        int(coverage.get("confirmed_critical_gaps") or 0),
        -(preferred if preferred is not None else -1.0),
        str(row.get("canonical_job_identity") or row.get("job_url") or ""),
    )


def _exhaust_retry_budget(coverage: Mapping[str, Any]) -> dict[str, Any]:
    """Mark any remaining retry-eligible U states as budget-exhausted without looping."""
    updated_states: list[dict[str, Any]] = []
    for state in coverage.get("states") or []:
        if not isinstance(state, Mapping):
            continue
        entry = dict(state)
        if str(entry.get("state") or "") == "U" and entry.get("retry_eligible"):
            entry["retry_eligible"] = False
            entry["retry_reason"] = entry.get("retry_reason") or "attempt_budget_exhausted"
            entry["unknown_classification"] = "attempt_budget_exhausted"
        updated_states.append(entry)
    if updated_states:
        rebuilt = build_coverage_summary([*updated_states, *(coverage.get("compound_diagnostics") or [])])
        if isinstance(coverage.get("coverage_fingerprints"), Mapping):
            rebuilt["coverage_fingerprints"] = dict(coverage["coverage_fingerprints"])
        return rebuilt
    copy = dict(coverage)
    copy["retry_eligible"] = False
    reasons = set(copy.get("retry_reasons") or [])
    reasons.add("attempt_budget_exhausted")
    copy["retry_reasons"] = sorted(reasons)
    return copy


def _is_reassessment_structural_exception(exc: Exception) -> tuple[bool, bool, str]:
    is_unsupported = bool(
        getattr(exc, "unsupported_assessor", False)
        or getattr(exc, "assessor_supported", None) is False
    )
    retryable_attr = getattr(exc, "retryable", None)
    if retryable_attr is True and not is_unsupported:
        is_structural = False
    elif (
        retryable_attr is False
        or getattr(exc, "permanent_failure", False)
        or getattr(exc, "permanent", False)
        or getattr(exc, "structural", False)
        or is_unsupported
        or isinstance(exc, (TypeError, ValueError, KeyError, AttributeError, LookupError, NotImplementedError))
    ):
        is_structural = True
    else:
        is_structural = False
    reason = str(
        getattr(exc, "failure_reason", None)
        or getattr(exc, "error_code", None)
        or type(exc).__name__
    ).strip() or type(exc).__name__
    return is_structural, is_unsupported, reason


def _merge_reassessment_evidence(
    prior_evidence: list[dict[str, Any]],
    new_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Preserve prior non-failure evidence for unaffected requirements when adding reassessed items."""
    if not prior_evidence:
        return [dict(item) for item in new_items if isinstance(item, Mapping)]
    replaced_refs: set[str] = set()
    for item in new_items:
        if isinstance(item, Mapping):
            replaced_refs.update(_authoritative_reference_variants(item))
    kept_prior = [
        dict(item)
        for item in prior_evidence
        if isinstance(item, Mapping)
        and not (
            item.get("failure_derived")
            or item.get("assessment_failed")
            or item.get("retrieval_failed")
            or item.get("provider_failure")
        )
        and (
            not replaced_refs
            or not (_authoritative_reference_variants(item) & replaced_refs)
        )
    ]
    return [*kept_prior, *[dict(item) for item in new_items if isinstance(item, Mapping)]]


def _apply_bounded_reassessment_to_row(
    row: dict[str, Any],
    reassess_fn: Callable[[dict[str, Any], list[dict[str, Any]], int], Any],
    *,
    max_attempts: int,
    raise_if_cancelled: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Run bounded reassessment on a single row without expanding capacity or looping."""
    current = dict(row)
    prior_evidence = list(current.pop("_reassessment_prior_evidence", None) or [])
    bounded_max = max(1, int(max_attempts))
    coverage = current.get("coverage") or current.get("coverage_summary") or {}
    initial_states = [s for s in (coverage.get("states") or []) if isinstance(s, Mapping)]
    attempts = max(
        [
            int(current.get("reassessment_attempts") or 0),
            *(int(s.get("attempts_used") or 0) for s in initial_states),
        ]
    )
    identity = str(current.get("canonical_job_identity") or current.get("job_url") or current.get("source_job_id") or "").strip()
    while attempts < bounded_max:
        coverage = current.get("coverage") or current.get("coverage_summary") or {}
        states = [dict(s) for s in (coverage.get("states") or []) if isinstance(s, Mapping)]
        retryable_states = [
            s
            for s in states
            if str(s.get("state") or "") == "U"
            and bool(s.get("retry_eligible"))
            and int(s.get("attempts_used") or 0) < bounded_max
        ]
        if not retryable_states and not bool(coverage.get("retry_eligible")):
            break
        if raise_if_cancelled is not None:
            raise_if_cancelled()
        attempts += 1
        try:
            outcome = reassess_fn(current, retryable_states, attempts)
        except Exception as exc:
            if raise_if_cancelled is not None:
                raise_if_cancelled()
            is_structural, is_unsupported, reason = _is_reassessment_structural_exception(exc)
            occurrences = build_requirement_occurrences(current, job_identity=identity)
            assessments = assess_requirement_occurrences(
                occurrences,
                prior_evidence,
                assessment_complete=False,
                failure_derived=True,
                retry_eligible=(not is_structural and not is_unsupported and attempts < bounded_max),
                max_attempts=bounded_max,
                attempts_used=attempts,
                failure_reason=reason,
                structural_failure=is_structural,
                unsupported_assessor=is_unsupported,
            )
            current["coverage"] = build_coverage_summary(project_job_conditions(current, project_ranking_language_scope(current, assessments)))
            current["reassessment_attempts"] = attempts
            if is_structural or is_unsupported:
                break
            continue
        if raise_if_cancelled is not None:
            raise_if_cancelled()
        if outcome is None:
            continue
        if isinstance(outcome, Mapping) and isinstance(outcome.get("coverage"), Mapping):
            current = {**current, **dict(outcome), "coverage": dict(outcome["coverage"])}
        elif isinstance(outcome, Mapping) and "states" in outcome and "required" in outcome:
            current["coverage"] = dict(outcome)
        elif isinstance(outcome, (list, tuple)) or (isinstance(outcome, Mapping) and isinstance(outcome.get("evidence"), list)):
            evidence_items = list(outcome["evidence"]) if isinstance(outcome, Mapping) else list(outcome)
            merged_evidence = _merge_reassessment_evidence(prior_evidence, evidence_items)
            prior_evidence = merged_evidence
            occurrences = build_requirement_occurrences(current, job_identity=identity)
            assessments = assess_requirement_occurrences(
                occurrences,
                merged_evidence,
                assessment_complete=True,
                failure_derived=False,
                retry_eligible=False,
                max_attempts=bounded_max,
                attempts_used=attempts,
            )
            current["coverage"] = build_coverage_summary(project_job_conditions(current, project_ranking_language_scope(current, assessments)))
            current["_reassessed_evidence"] = merged_evidence
        current["reassessment_attempts"] = attempts
        new_cov = current.get("coverage") or {}
        if not bool(new_cov.get("retry_eligible")):
            break
    final_cov = current.get("coverage") or current.get("coverage_summary") or {}
    if bool(final_cov.get("retry_eligible")) and attempts >= bounded_max:
        current["coverage"] = _exhaust_retry_budget(final_cov)
    current["reassessment_attempts"] = attempts
    return current


def select_requirement_aware_jobs(
    rows: Iterable[Mapping[str, Any]],
    *,
    capacity: int = ADMISSION_CAPACITY,
    ai_capacity: int | None = None,
    candidate_profile_terms: Iterable[str] = (),
    candidate_profile: Mapping[str, Any] | None = None,
    fallback_config: Mapping[str, Any] | None = None,
    raw_descriptions_by_url: Mapping[str, str] | None = None,
    posting_conflicts: Mapping[str, Mapping[str, Any]] | None = None,
    reassess_fn: Callable[[dict[str, Any], list[dict[str, Any]], int], Any] | None = None,
    max_attempts: int = DEFAULT_MAX_ASSESSMENT_ATTEMPTS,
    raise_if_cancelled: Callable[[], None] | None = None,
) -> dict[str, Any]:
    if capacity < 0:
        raise ValueError("capacity must be non-negative")
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    source_rows = [dict(row) for row in rows]
    hard_excluded_rows: list[dict[str, Any]] = []
    eligible_rows: list[dict[str, Any]] = []
    for row in source_rows:
        if _is_hard_screening_excluded(row):
            hard_excluded_rows.append(row)
        else:
            eligible_rows.append(row)

    if reassess_fn is not None:
        eligible_rows = [
            _apply_bounded_reassessment_to_row(
                row, reassess_fn, max_attempts=max_attempts, raise_if_cancelled=raise_if_cancelled
            )
            for row in eligible_rows
        ]
    else:
        for row in eligible_rows:
            row.pop("_reassessment_prior_evidence", None)

    evaluation_pool_id = hashlib.sha256(
        json.dumps(
            sorted(
                (
                    {
                        "canonical_job_identity": row.get("canonical_job_identity") or row.get("job_url"),
                        "job_url": row.get("job_url"),
                    }
                    for row in eligible_rows
                ),
                key=lambda item: (str(item["canonical_job_identity"] or ""), str(item["job_url"] or "")),
            ),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    profile_terms = list(candidate_profile_terms)
    profile_pattern = _raw_profile_pattern(profile_terms)
    degradation = _degraded_shortlist_selection(eligible_rows)
    use_fallback = degradation["enabled"] and candidate_profile is not None
    degradation["fallback_used"] = use_fallback
    fallback_context = (_shortlist_fallback_context(candidate_profile, profile_terms, fallback_config or {})
                        if use_fallback and candidate_profile is not None else {})
    fronts = build_pareto_fronts(eligible_rows)
    with_front: list[dict[str, Any]] = []
    for front_number, front in enumerate(fronts, start=1):
        for row in front:
            tier_index, tier_label = _support_tier(row)
            row["pareto_front"] = front_number
            row["support_tier"] = tier_label
            row["objective_credential_review"] = _has_objective_credential_review(row)
            raw_url = str(row.get("source_job_url") or row.get("job_url") or "").strip()
            _stamp_extraction_confidence(row, profile_pattern, (raw_descriptions_by_url or {}).get(raw_url))
            uncertain = row["shortlist_extraction_confidence"] == "uncertain"
            # Retain exact coverage/fit diagnostics while protecting clean
            # positive evidence from an apparently perfect incomplete extract.
            if use_fallback:
                signals = _shortlist_fallback_signals(row, fallback_context, (raw_descriptions_by_url or {}).get(raw_url))
                row["shortlist_fallback_signals"] = signals
                # Explicit reviewed negatives still rank below unresolved rows;
                # uncertainty alone must never demote a relevant uncertain job
                # behind irrelevant jobs whose extraction merely looked clean.
                row["_admission_order"] = (tier_index == 2, -signals["score"], tier_index, uncertain)
            else:
                row["_admission_order"] = (max(tier_index, int(uncertain)), uncertain)
            with_front.append(row)

    ordered_eligible = sorted(with_front, key=lambda row: (*row.pop("_admission_order"), *_sort_key(row)))
    effective_ai_capacity = max(0, min(capacity, capacity if ai_capacity is None else ai_capacity))
    # Both sources remain evaluated; only one member of a corroborated
    # conflict group can occupy a shortlist slot. The highest-ranked eligible
    # member represents the group, not a resolution of the metadata conflict.
    representatives: dict[str, str] = {}
    quota_candidates, deferred = [], []
    for prior_rank, row in enumerate(ordered_eligible, start=1):
        url = str(row.get("job_url") or "")
        conflict = (posting_conflicts or {}).get(url)
        group_id = str((conflict or {}).get("group_id") or "")
        if not group_id:
            quota_candidates.append(row)
            continue
        representative = representatives.setdefault(group_id, url)
        row["coverage"] = {**(row.get("coverage") or {}), "provisional_posting_conflict": {
            **conflict, "representative_job_url": representative,
            "quota_deferred": representative != url, "pre_quota_rank": prior_rank,
        }}
        (deferred if representative != url else quota_candidates).append(row)
    rescued = None if use_fallback else _reserve_uncertain_slot(quota_candidates, effective_ai_capacity)
    admitted = quota_candidates[:capacity]
    ordered_eligible = [*quota_candidates, *deferred]
    admitted_ids = {id(row) for row in admitted}
    deferred_ids = {id(row) for row in deferred}
    for rank, row in enumerate(ordered_eligible, start=1):
        row["admission_rank"] = rank
        row["admitted"] = id(row) in admitted_ids
        row["admission_reason"] = (
            "uncertain_raw_profile_match_reserve" if row is rescued else
            ("within_degraded_relevance_cutoff" if use_fallback else "within_core_coverage_cutoff") if row["admitted"] else None
        )
        row["exclusion_reason"] = (None if row["admitted"] else
                                   "provisional_posting_conflict" if id(row) in deferred_ids else
                                   "capacity_exceeded")

    hard_excluded_rows.sort(key=lambda row: str(row.get("canonical_job_identity") or row.get("job_url") or ""))
    for row in hard_excluded_rows:
        row["pareto_front"] = None
        row["support_tier"] = "hard_screening_exclusion"
        row["admission_rank"] = None
        row["admitted"] = False
        row["admission_reason"] = None
        row["exclusion_reason"] = "hard_screening_exclusion"

    ordered = [*ordered_eligible, *hard_excluded_rows]
    assessment_payload = [
        {
            "canonical_job_identity": row.get("canonical_job_identity") or row.get("job_url"),
            "states": [
                {
                    **{key: state.get(key)
                       for key in ("occurrence_id", "state", "contradiction", "qualifier_failure", "evidence_ids", "provenance")},
                    **({"ranking_language_factor": state["ranking_language_factor"]}
                       if state.get("ranking_language_factor") else {}),
                }
                for state in (row.get("coverage") or {}).get("states", [])
            ],
        }
        for row in ordered
    ]
    assessment_fingerprint = hashlib.sha256(
        json.dumps(assessment_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    fingerprint_payload = [
        {
            key: row.get(key)
            for key in (
                "canonical_job_identity", "job_url", "admitted", "admission_rank", "pareto_front", "support_tier",
                "admission_reason", "exclusion_reason", "shortlist_extraction_confidence", "shortlist_uncertainty_reasons",
                "shortlist_fallback_signals", "objective_credential_review",
            )
        }
        for row in ordered
    ]
    fingerprint = hashlib.sha256(json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {
        "strategy": "core_pareto_evidence_v1",
        "admission_capacity": capacity,
        "effective_ai_capacity": effective_ai_capacity,
        "uncertain_rescue_count": int(rescued is not None),
        "degraded_selection": degradation,
        "rows": ordered,
        "admitted": admitted,
        "non_admitted": [row for row in ordered if not row["admitted"]],
        "front_count": len(fronts),
        "evaluation_pool_id": evaluation_pool_id,
        "decision_fingerprint": fingerprint,
        "assessment_fingerprint": assessment_fingerprint,
        "policy_version": SHORTLIST_POLICY_VERSION,
        "requirement_contract_version": SHORTLIST_REQUIREMENT_CONTRACT_VERSION,
    }


def _structural_unsupported_occurrence_ids(job: Mapping[str, Any], identity: str) -> set[str]:
    """Identify occurrences originating solely from unassessed structural job adapters."""
    structural_subset = {
        field: job[field]
        for field in _UNASSESSED_STRUCTURAL_FIELDS
        if job.get(field) is not None
    }
    if not structural_subset:
        return set()
    assessed_subset = {
        field: job[field]
        for field in _ASSESSED_SOURCE_FIELDS
        if job.get(field) is not None
    }
    assessed_keys = {
        (occ.source_requirement_id or "", _norm(occ.source_wording))
        for occ in build_requirement_occurrences(assessed_subset, job_identity=identity)
    }
    unsupported: set[str] = set()
    for occ in build_requirement_occurrences(structural_subset, job_identity=identity):
        if (occ.source_requirement_id or "", _norm(occ.source_wording)) in assessed_keys:
            continue
        unsupported.add(occ.occurrence_id)
    # Re-map by (category, source_requirement_id, source_wording) onto the full job occurrence IDs
    # because _stable_requirement_occurrence_id includes index.
    structural_keys = {
        (occ.category, occ.source_requirement_id or "", _norm(occ.source_wording), json.dumps(occ.qualifiers, sort_keys=True, default=str))
        for occ in build_requirement_occurrences(structural_subset, job_identity=identity)
        if occ.occurrence_id in unsupported
    }
    full_occurrences = build_requirement_occurrences(job, job_identity=identity)
    return {
        occ.occurrence_id
        for occ in full_occurrences
        if (occ.category, occ.source_requirement_id or "", _norm(occ.source_wording), json.dumps(occ.qualifiers, sort_keys=True, default=str)) in structural_keys
    }


def shortlist_assessment_job_inputs(job: Mapping[str, Any], identity: str) -> dict[str, Any]:
    """The job-side values used by evidence retrieval and requirement adaptation."""
    fields = (
        "raw_job_fingerprint", "job_family", "domain",
        "required_skill_entities", "required_skills_canonical", "required_skill_proof_mode",
        "preferred_skill_entities", "preferred_skills_canonical", "responsibility_entities",
        "language_requirements", "required_languages", "languages",
        "education_requirements", "required_education", "education",
        "qualification_requirements", "required_qualifications", "qualifications",
        "certification_requirements", "required_certifications", "certifications",
        "technical_requirements", "required_technical_skills", "other_requirements",
    )
    return {
        "job_identity": identity,
        "requirements": job.get("required_skills") or [],
        "responsibilities": job.get("responsibilities") or [],
        "preferred_skills": job.get("preferred_skills") or [],
        "requirement_occurrences": job.get("requirement_occurrences") or [],
        "mandatory_clauses": job.get("mandatory_clauses") or [],
        "job_context": {
            "title": job.get("title") or job.get("job_title") or "",
            **{field: job[field] for field in fields if job.get(field)},
            **({"source_attested_scope_revision": SOURCE_ATTESTED_SCOPE_REVISION} if source_attested_skill_mode(job) else {}),
            **({"ranking_language_factor": job["fit_factor_results"]["language_fit"]}
               if isinstance(job.get("fit_factor_results"), Mapping)
               and isinstance(job["fit_factor_results"].get("language_fit"), Mapping) else {}),
        },
    }


def _coverage_is_valid_for_reuse(
    job: Mapping[str, Any],
    identity: str,
    coverage: Mapping[str, Any] | None,
    *,
    expected_components: Mapping[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Validate stored coverage completeness, failure status, and fingerprints."""
    if job.get("_coverage_reuse_rejected") or job.get("coverage_reuse_rejected"):
        return False, "coverage_reuse_rejected"

    fingerprints = job.get("coverage_fingerprints") or (
        coverage.get("coverage_fingerprints") if isinstance(coverage, Mapping) else None
    )
    if expected_components is not None and fingerprints is None:
        return False, "coverage_fingerprints_missing"
    if fingerprints is not None:
        if not isinstance(fingerprints, Mapping):
            return False, "coverage_fingerprint_invalid"
        try:
            validate_coverage_fingerprints(fingerprints, expected_components=expected_components)
        except (TypeError, ValueError) as exc:
            return False, str(exc)
        if expected_components is None:
            components = fingerprints.get("components")
            assessment_inputs = components.get("assessment_inputs") if isinstance(components, Mapping) else None
            if isinstance(assessment_inputs, Mapping):
                current_inputs = shortlist_assessment_job_inputs(job, identity)
                for key, current_value in current_inputs.items():
                    if key in assessment_inputs and json.dumps(
                        assessment_inputs[key], sort_keys=True, default=str,
                    ) != json.dumps(current_value, sort_keys=True, default=str):
                        return False, "coverage_fingerprint_assessment_inputs_stale"

    if not isinstance(coverage, Mapping):
        return False, "coverage_missing"
    if "states" not in coverage or not isinstance(coverage.get("states"), list):
        return False, "coverage_incomplete"
    if not coverage.get("states") and build_requirement_occurrences(job, job_identity=identity):
        return False, "coverage_incomplete"
    expected_occurrence_ids = {
        occurrence.occurrence_id
        for occurrence in build_requirement_occurrences(job, job_identity=identity)
    }
    actual_occurrence_ids = [
        str(state.get("occurrence_id") or "").strip()
        for state in coverage.get("states") or []
        if isinstance(state, Mapping)
    ]
    if (
        len(actual_occurrence_ids) != len(coverage.get("states") or [])
        or len(actual_occurrence_ids) != len(set(actual_occurrence_ids))
        or set(actual_occurrence_ids) != expected_occurrence_ids
    ):
        return False, "coverage_incomplete"
    if (
        bool(coverage.get("failure_derived"))
        or coverage.get("assessment_complete") is False
        or bool(coverage.get("assessment_failed"))
        or bool(coverage.get("retrieval_failed"))
        or bool(coverage.get("provider_failure"))
    ):
        return False, "coverage_incomplete_or_failure_derived"
    for state in coverage.get("states") or []:
        if (
            not isinstance(state, Mapping)
            or state.get("assessment_complete") is False
            or bool(state.get("failure_derived"))
            or bool(state.get("assessment_failed"))
            or bool(state.get("retrieval_failed"))
            or bool(state.get("provider_failure"))
        ):
            return False, "coverage_incomplete_or_failure_derived"
    for item in job.get("requirement_coverage") or []:
        if isinstance(item, Mapping) and (
            item.get("failure_derived")
            or item.get("assessment_failed")
            or item.get("retrieval_failed")
            or item.get("provider_failure")
        ):
            return False, "coverage_incomplete_or_failure_derived"
    return True, None


def build_requirement_aware_rows(
    jobs: Iterable[Mapping[str, Any]],
    evidence_by_job: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
    *,
    assessment_complete: bool = True,
    reassess_fn: Callable[[Mapping[str, Any], list[dict[str, Any]], int], Any] | None = None,
    max_attempts: int = DEFAULT_MAX_ASSESSMENT_ATTEMPTS,
    expected_components_by_job: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    evidence_map = evidence_by_job or {}
    expected_map = expected_components_by_job or {}
    rows: list[dict[str, Any]] = []
    bounded_max = max(1, int(max_attempts))
    for job in jobs:
        working_job = dict(job)
        identity = str(working_job.get("canonical_job_identity") or working_job.get("job_url") or working_job.get("source_job_id") or "").strip()
        expected_components = expected_map.get(identity)
        existing_coverage = (
            working_job.get("coverage")
            if isinstance(working_job.get("coverage"), Mapping)
            else working_job.get("coverage_summary")
        )
        if isinstance(existing_coverage, Mapping):
            valid, rejection_reason = _coverage_is_valid_for_reuse(
                working_job,
                identity,
                existing_coverage,
                expected_components=expected_components,
            )
            if valid:
                rows.append({**working_job, "canonical_job_identity": identity, "coverage": dict(existing_coverage)})
                continue
            working_job = shadow_rejected_derived_coverage(working_job, reason=rejection_reason)
        elif (
            working_job.get("_coverage_reuse_rejected")
            or working_job.get("coverage_reuse_rejected")
            or working_job.get("coverage_fingerprints") is not None
        ):
            valid, rejection_reason = _coverage_is_valid_for_reuse(
                working_job,
                identity,
                None,
                expected_components=expected_components,
            )
            if not valid and rejection_reason != "coverage_missing":
                working_job = shadow_rejected_derived_coverage(working_job, reason=rejection_reason)

        occurrences = build_requirement_occurrences(working_job, job_identity=identity)
        unsupported_ids = _structural_unsupported_occurrence_ids(working_job, identity)
        job_evidence = list(evidence_map.get(identity, []))
        if isinstance(working_job.get("requirement_coverage"), list):
            for item in working_job.get("requirement_coverage"):
                if not isinstance(item, Mapping):
                    continue
                requirement_id = (
                    item.get("occurrence_id")
                    or item.get("requirement_instance_id")
                    or item.get("requirement_id")
                    or item.get("source_requirement_id")
                )
                explicit_status = _norm(
                    item.get("coverage_state")
                    or item.get("shortlist_state")
                    or item.get("support_status")
                    or item.get("support_state")
                    or item.get("status")
                )
                selected_support = _norm(item.get("selected_support"))
                status = explicit_status or selected_support
                if status in {"qualifier_only", "qualifier_only_support"}:
                    support_status = "qualifier_only"
                elif status == "relevant_unverified":
                    support_status = "relevant_unverified"
                else:
                    support_status = status or "unknown"
                evidence_ids = [
                    str(evidence_id).strip()
                    for evidence_id in (
                        list(item.get("supporting_evidence_ids") or [])
                        + list(item.get("pool_supporting_evidence_ids") or [])
                        + list(item.get("evidence_refs") or [])
                    )
                    if str(evidence_id).strip()
                ] or [str(item.get("evidence_id") or "").strip()]
                for evidence_id in dict.fromkeys(evidence_ids):
                    projected: dict[str, Any] = {
                        "occurrence_id": requirement_id,
                        "requirement_id": item.get("requirement_id"),
                        "support_status": support_status,
                        "qualifier_status": item.get("qualifier_status"),
                        "evidence_id": evidence_id or None,
                        "reviewed": item.get("reviewed"),
                        "verified": item.get("verified") if "verified" in item else status in {"verified", "not_selected"},
                        "contradiction": item.get("contradicted") or item.get("contradiction"),
                    }
                    for passthrough_key in (
                        "review_status",
                        "assessment_complete",
                        "canonical_match",
                        "qualified_support",
                        "qualifiers",
                        "supporting_qualifiers",
                        "unmet_qualifiers",
                        "contradicting_qualifiers",
                        "source_section",
                        "source_type",
                        "evidence_context",
                        "experience_context",
                        "duration_months",
                        "years",
                        "level",
                        "supports_parts",
                        "required_parts",
                        "retryable",
                        "attempt_count",
                        "attempts_used",
                        "retry_exhausted",
                        "unsupported_assessor",
                        "assessor_supported",
                        "failure_derived",
                        "assessment_failed",
                        "retrieval_failed",
                        "provider_failure",
                        "failure_reason",
                    ):
                        if passthrough_key in item:
                            projected[passthrough_key] = item.get(passthrough_key)
                    job_evidence.append(projected)
        row_complete = bool(working_job.get("_assessment_complete", assessment_complete))
        row_failure = bool(working_job.get("_failure_derived", False))
        row_retry = working_job.get("_retry_eligible", None if row_complete else True)
        row_attempts = working_job.get("_assessment_attempts")
        row_failure_reason = str(working_job.get("assessment_failure_reason") or "").strip() or None
        row_structural = bool(working_job.get("_structural_failure", False))
        row_unsupported = bool(working_job.get("_unsupported_assessor", False))
        assessments = assess_requirement_occurrences(
            occurrences,
            job_evidence,
            assessment_complete=row_complete,
            failure_derived=row_failure,
            retry_eligible=bool(row_retry) if row_retry is not None else None,
            max_attempts=bounded_max,
            attempts_used=int(row_attempts) if row_attempts is not None else None,
            unsupported_occurrence_ids=unsupported_ids,
            failure_reason=row_failure_reason,
            structural_failure=row_structural,
            unsupported_assessor=row_unsupported,
        )
        attempts = (
            int(row_attempts)
            if row_attempts is not None
            else max((int(s.get("attempts_used") or 0) for s in assessments), default=0)
        )
        if reassess_fn is not None:
            while attempts < bounded_max:
                retryable = [
                    state
                    for state in assessments
                    if not state.get("compound_child")
                    and str(state.get("state") or "") == "U"
                    and bool(state.get("retry_eligible"))
                ]
                if not retryable:
                    break
                attempts += 1
                try:
                    reassessed = reassess_fn(working_job, retryable, attempts)
                except Exception as exc:
                    is_structural, is_unsupported, reason = _is_reassessment_structural_exception(exc)
                    assessments = assess_requirement_occurrences(
                        occurrences,
                        job_evidence,
                        assessment_complete=False,
                        failure_derived=True,
                        retry_eligible=(not is_structural and not is_unsupported and attempts < bounded_max),
                        max_attempts=bounded_max,
                        attempts_used=attempts,
                        unsupported_occurrence_ids=unsupported_ids,
                        failure_reason=reason,
                        structural_failure=is_structural,
                        unsupported_assessor=is_unsupported,
                    )
                    if is_structural or is_unsupported:
                        break
                    continue
                if reassessed is None:
                    assessments = assess_requirement_occurrences(
                        occurrences,
                        job_evidence,
                        assessment_complete=row_complete,
                        failure_derived=row_failure,
                        retry_eligible=bool(row_retry) if row_retry is not None else None,
                        max_attempts=bounded_max,
                        attempts_used=attempts,
                        unsupported_occurrence_ids=unsupported_ids,
                        failure_reason=row_failure_reason,
                        structural_failure=row_structural,
                        unsupported_assessor=row_unsupported,
                    )
                    continue
                if isinstance(reassessed, (list, tuple)):
                    job_evidence = _merge_reassessment_evidence(job_evidence, list(reassessed))
                elif isinstance(reassessed, Mapping) and isinstance(reassessed.get("evidence"), list):
                    job_evidence = _merge_reassessment_evidence(job_evidence, list(reassessed["evidence"]))
                assessments = assess_requirement_occurrences(
                    occurrences,
                    job_evidence,
                    assessment_complete=True,
                    failure_derived=False,
                    retry_eligible=False,
                    max_attempts=bounded_max,
                    attempts_used=attempts,
                    unsupported_occurrence_ids=unsupported_ids,
                )
        coverage = build_coverage_summary(project_job_conditions(working_job, project_ranking_language_scope(working_job, assessments)))
        if attempts >= bounded_max and coverage.get("retry_eligible"):
            coverage = _exhaust_retry_budget(coverage)
        coverage_fingerprints = working_job.get("coverage_fingerprints")
        if isinstance(coverage_fingerprints, Mapping):
            coverage["coverage_fingerprints"] = dict(coverage_fingerprints)
        row_out = {**working_job, "canonical_job_identity": identity, "coverage": coverage}
        if attempts > 0:
            row_out["reassessment_attempts"] = attempts
        if coverage.get("retry_eligible") and job_evidence:
            row_out["_reassessment_prior_evidence"] = [dict(item) for item in job_evidence if isinstance(item, Mapping)]
        rows.append(row_out)
    return rows
