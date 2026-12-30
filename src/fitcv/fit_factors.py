"""@meta
name: fit_factors
type: utility
domain: eligibility
ownership: feature
capabilities:
  - cv_system.location-language-eligibility
responsibility:
  - Validate and fingerprint eligibility policy.
  - Adapt candidate profile facts and evaluate symmetric fit factors.
inputs:
  - Candidate profile, canonical job facts, eligibility policy
outputs:
  - Deterministic JSON-safe factor and eligibility records
lifecycle:
  - status: active
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from typing import Any, Callable, Literal, TypedDict, cast

from fitcv.contracts import is_suppressed_mandatory_alias, suppressed_mandatory_clause_aliases
from fitcv.language_requirements import (
    attested_cefr_range_is_preferred, attested_cefr_range_minimum, canonical_language_name, explicit_language_level,
    has_language_alternative, language_alternative_group, language_only_requirement_wording, mentioned_language_names,
    qualitative_language_level,
)

FactorId = Literal["location_fit", "language_fit"]
EvaluationStatus = Literal["pass", "fail", "unknown", "not_applicable"]
PolicyMode = Literal["disabled", "ranking_only", "gate_required"]
EligibilityDecision = Literal["retain", "reject"]
LanguageLevel = Literal["a1", "a2", "b1", "b2", "c1", "c2", "native", "unknown"]
LanguageSource = Literal["native", "level", "read_write_speak", "unknown"]

ELIGIBILITY_POLICY_VERSION = "eligibility-v1"
ACTUAL_LOCATION_EXTRACTION_VERSION = "actual-location-extraction-v1"
LANGUAGE_REQUIREMENT_EXTRACTION_VERSION = "language-requirement-extraction-v2"
LOCATION_FIT_EVALUATOR_VERSION = "location-fit-evaluator-v1"
LANGUAGE_FIT_EVALUATOR_VERSION = "language-fit-evaluator-v5"
LOCATION_FIT_NORMALIZER_VERSION = "location-fit-normalizer-v1"
LANGUAGE_FIT_NORMALIZER_VERSION = "language-fit-normalizer-v1"

_FACTOR_IDS: tuple[FactorId, ...] = ("language_fit", "location_fit")
_POLICY_MODES = frozenset({"disabled", "ranking_only", "gate_required"})
_EVALUATION_STATUSES = frozenset({"pass", "fail", "unknown", "not_applicable"})
_LOCATION_NORMALIZATION_KEYS = frozenset(
    {
        "exact_city",
        "exact_region",
        "exact_country",
        "remote_unrestricted",
        "no_match",
        "unknown_value",
        "not_applicable_value",
    }
)
_LANGUAGE_NORMALIZATION_KEYS = frozenset(
    {"met", "unmet", "unknown_value", "not_applicable_value", "requirement_weights"}
)
_REQUIREMENT_TYPES = frozenset({"required", "preferred", "unspecified"})
_EXTRACTION_STATUSES = frozenset({"complete", "partial", "unknown"})
_LEVEL_ORDER = {"a1": 0, "a2": 1, "b1": 2, "b2": 3, "c1": 4, "c2": 5, "native": 6}
_WHITESPACE_RE = re.compile(r"\s+")
_LOCATION_TOKEN_RE = re.compile(r"[,;]")


class LanguageCapability(TypedDict):
    language: str
    level: LanguageLevel
    source: LanguageSource


class CandidateFitContext(TypedDict):
    preferred_locations: list[str]
    preferred_work_modes: list[str]
    language_inventory_status: Literal["complete", "unknown"]
    language_capabilities: list[LanguageCapability]
    diagnostic_codes: list[str]


class FactorEvaluation(TypedDict):
    factor_id: FactorId
    status: EvaluationStatus
    score: float | None
    confidence: float
    reason_code: str
    evidence: dict[str, Any]
    evaluator_version: str
    normalizer_version: str


class FactorPolicyResult(TypedDict):
    factor_id: FactorId
    policy_version: str
    mode: PolicyMode
    eligibility_decision: EligibilityDecision
    ranking_enabled: bool
    ranking_value: float | None
    diagnostic_code: str
    evaluation: FactorEvaluation


class EligibilityResult(TypedDict):
    fit_factor_results: dict[FactorId, FactorPolicyResult]
    eligibility_policy_fingerprint: str
    eligibility_decision: EligibilityDecision
    eligibility_reason_codes: list[str]


def _require_mapping(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{path} must be a mapping")
    return {str(key): item for key, item in value.items()}


def _require_exact_keys(mapping: dict[str, Any], expected: frozenset[str], path: str) -> None:
    actual = frozenset(mapping)
    unknown = sorted(actual - expected)
    missing = sorted(expected - actual)
    if unknown:
        raise ValueError(f"{path} contains unknown keys: {', '.join(unknown)}")
    if missing:
        raise ValueError(f"{path} is missing keys: {', '.join(missing)}")


def _bounded_number(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{path} must be numeric")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{path} must be finite")
    if not 0.0 <= normalized <= 1.0:
        raise ValueError(f"{path} must be inside [0, 1]")
    return normalized


def validate_eligibility_policy(raw_policy: Any) -> dict[str, Any]:
    policy = _require_mapping(raw_policy, "eligibility_policy")
    _require_exact_keys(policy, frozenset({"policy_version", "factors"}), "eligibility_policy")
    if policy["policy_version"] != ELIGIBILITY_POLICY_VERSION:
        raise ValueError(
            f"eligibility_policy.policy_version must be {ELIGIBILITY_POLICY_VERSION}"
        )

    factors = _require_mapping(policy["factors"], "eligibility_policy.factors")
    if frozenset(factors) != frozenset(_FACTOR_IDS):
        raise ValueError("eligibility_policy.factors must contain exactly location_fit and language_fit")

    validated_factors: dict[str, Any] = {}
    for factor_id in _FACTOR_IDS:
        factor = _require_mapping(factors[factor_id], f"eligibility_policy.factors.{factor_id}")
        _require_exact_keys(
            factor,
            frozenset({"mode", "normalization"}),
            f"eligibility_policy.factors.{factor_id}",
        )
        mode = str(factor["mode"])
        if mode not in _POLICY_MODES:
            raise ValueError(f"eligibility_policy.factors.{factor_id}.mode is invalid")
        normalization = _require_mapping(
            factor["normalization"],
            f"eligibility_policy.factors.{factor_id}.normalization",
        )
        expected_keys = (
            _LOCATION_NORMALIZATION_KEYS
            if factor_id == "location_fit"
            else _LANGUAGE_NORMALIZATION_KEYS
        )
        _require_exact_keys(
            normalization,
            expected_keys,
            f"eligibility_policy.factors.{factor_id}.normalization",
        )
        validated_normalization: dict[str, Any] = {}
        for key, value in normalization.items():
            if key == "requirement_weights":
                weights = _require_mapping(
                    value,
                    "eligibility_policy.factors.language_fit.normalization.requirement_weights",
                )
                _require_exact_keys(
                    weights,
                    _REQUIREMENT_TYPES,
                    "eligibility_policy.factors.language_fit.normalization.requirement_weights",
                )
                validated_weights = {
                    weight_name: _bounded_number(weight_value, f"requirement_weights.{weight_name}")
                    for weight_name, weight_value in weights.items()
                }
                required_weight = validated_weights["required"]
                if required_weight <= 0.0 or required_weight < max(validated_weights.values()):
                    raise ValueError("required requirement weight must be positive and not below other weights")
                validated_normalization[key] = validated_weights
            else:
                validated_normalization[key] = _bounded_number(
                    value,
                    f"eligibility_policy.factors.{factor_id}.normalization.{key}",
                )
        if factor_id == "location_fit":
            ordered = (
                validated_normalization["exact_city"],
                validated_normalization["exact_region"],
                validated_normalization["exact_country"],
                validated_normalization["no_match"],
            )
            if not all(left >= right for left, right in zip(ordered, ordered[1:])):
                raise ValueError("location normalization ordering is invalid")
        validated_factors[factor_id] = {
            "mode": mode,
            "normalization": validated_normalization,
        }

    return {
        "policy_version": ELIGIBILITY_POLICY_VERSION,
        "factors": {
            "location_fit": validated_factors["location_fit"],
            "language_fit": validated_factors["language_fit"],
        },
    }


def fingerprint_eligibility_policy(raw_policy: Any) -> str:
    return _fingerprint_validated_eligibility_policy(validate_eligibility_policy(raw_policy))


def _fingerprint_validated_eligibility_policy(policy: dict[str, Any]) -> str:
    payload = json.dumps(
        policy,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _display_text(value: Any) -> str:
    return _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFKC", str(value))).strip()


def _comparison_key(value: Any) -> str:
    return _display_text(value).casefold()


def normalize_display_text(value: Any) -> str:
    return _display_text(value)


def comparison_key(value: Any) -> str:
    return _comparison_key(value)

def _unique_display_values(values: list[Any], *, split_locations: bool = False) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for value in values:
        candidates = _LOCATION_TOKEN_RE.split(str(value)) if split_locations else [str(value)]
        for candidate in candidates:
            display = _display_text(candidate)
            key = _comparison_key(display)
            if not key:
                continue
            previous = normalized.get(key)
            if previous is None or display < previous:
                normalized[key] = display
    return normalized


def _candidate_level(entry: dict[str, Any]) -> tuple[LanguageLevel, LanguageSource]:
    if entry.get("native") is True:
        return "native", "native"
    explicit_level = _comparison_key(entry.get("level", ""))
    if explicit_level in _LEVEL_ORDER:
        return cast(LanguageLevel, explicit_level), "level"
    dimensions = [_comparison_key(entry.get(key, "")) for key in ("read", "write", "speak")]
    if all(level in _LEVEL_ORDER for level in dimensions):
        minimum = min(dimensions, key=_LEVEL_ORDER.__getitem__)
        return cast(LanguageLevel, minimum), "read_write_speak"
    return "unknown", "unknown"


def build_candidate_fit_context(
    profile: Any,
    *,
    valid_work_modes: list[str] | tuple[str, ...] | set[str] | frozenset[str],
) -> CandidateFitContext:
    profile_mapping = profile if isinstance(profile, dict) else {}
    preferences = profile_mapping.get("preferences")
    preference_mapping = preferences if isinstance(preferences, dict) else {}

    raw_locations = preference_mapping.get("locations")
    location_values = raw_locations if isinstance(raw_locations, list) else []
    raw_work_modes = preference_mapping.get("location_types")
    work_mode_values = raw_work_modes if isinstance(raw_work_modes, list) else []
    work_mode_keys = {_comparison_key(value) for value in valid_work_modes if _comparison_key(value)}
    preferred_locations_by_key = _unique_display_values(location_values, split_locations=True)
    preferred_locations = [
        preferred_locations_by_key[key]
        for key in sorted(preferred_locations_by_key)
        if key not in work_mode_keys
    ]
    preferred_work_modes_by_key = _unique_display_values(work_mode_values)
    preferred_work_modes = [preferred_work_modes_by_key[key] for key in sorted(preferred_work_modes_by_key)]

    diagnostic_codes: list[str] = []
    if "languages" not in profile_mapping:
        inventory_status: Literal["complete", "unknown"] = "unknown"
        language_entries: list[Any] = []
        diagnostic_codes.append("candidate_languages_absent")
    elif not isinstance(profile_mapping["languages"], list):
        inventory_status = "unknown"
        language_entries = []
        diagnostic_codes.append("candidate_languages_malformed")
    else:
        inventory_status = "complete"
        language_entries = profile_mapping["languages"]

    capabilities_by_key: dict[str, LanguageCapability] = {}
    for raw_entry in language_entries:
        if not isinstance(raw_entry, dict):
            diagnostic_codes.append("candidate_language_entry_malformed")
            continue
        language = canonical_language_name(raw_entry.get("name", ""))
        language_key = _comparison_key(language)
        if not language_key:
            diagnostic_codes.append("candidate_language_name_missing")
            continue
        level, source = _candidate_level(raw_entry)
        capability: LanguageCapability = {
            "language": language,
            "level": level,
            "source": source,
        }
        previous = capabilities_by_key.get(language_key)
        previous_rank = _LEVEL_ORDER.get(previous["level"], -1) if previous else -1
        current_rank = _LEVEL_ORDER.get(level, -1)
        if previous is None or current_rank > previous_rank or (
            current_rank == previous_rank and language < previous["language"]
        ):
            capabilities_by_key[language_key] = capability

    return {
        "preferred_locations": preferred_locations,
        "preferred_work_modes": preferred_work_modes,
        "language_inventory_status": inventory_status,
        "language_capabilities": [capabilities_by_key[key] for key in sorted(capabilities_by_key)],
        "diagnostic_codes": sorted(set(diagnostic_codes)),
    }


def _factor_evaluation(
    *,
    factor_id: FactorId,
    status: EvaluationStatus,
    score: float | None,
    confidence: float,
    reason_code: str,
    evidence: dict[str, Any],
) -> FactorEvaluation:
    if status not in _EVALUATION_STATUSES:
        raise ValueError("invalid evaluation status")
    if score is not None:
        score = _bounded_number(score, "factor_evaluation.score")
    confidence = _bounded_number(confidence, "factor_evaluation.confidence")
    return {
        "factor_id": factor_id,
        "status": status,
        "score": score,
        "confidence": confidence,
        "reason_code": reason_code,
        "evidence": evidence,
        "evaluator_version": (
            LOCATION_FIT_EVALUATOR_VERSION
            if factor_id == "location_fit"
            else LANGUAGE_FIT_EVALUATOR_VERSION
        ),
        "normalizer_version": (
            LOCATION_FIT_NORMALIZER_VERSION
            if factor_id == "location_fit"
            else LANGUAGE_FIT_NORMALIZER_VERSION
        ),
    }


def evaluate_location_fit(
    actual_location: Any,
    candidate_context: CandidateFitContext,
    normalization: Any,
) -> FactorEvaluation:
    rules = _require_mapping(normalization, "location_fit.normalization")
    preferences = candidate_context.get("preferred_locations", [])
    if not preferences:
        return _factor_evaluation(
            factor_id="location_fit",
            status="not_applicable",
            score=None,
            confidence=1.0,
            reason_code="location_not_applicable",
            evidence={"preferred_locations": []},
        )
    if not isinstance(actual_location, dict):
        return _factor_evaluation(
            factor_id="location_fit",
            status="unknown",
            score=None,
            confidence=0.0,
            reason_code="location_unknown",
            evidence={"diagnostic": "actual_location_malformed"},
        )

    extraction_status = _comparison_key(actual_location.get("extraction_status", "unknown"))
    if extraction_status not in _EXTRACTION_STATUSES:
        extraction_status = "unknown"
    remote_scope = _comparison_key(actual_location.get("remote_scope", ""))
    if remote_scope == "unrestricted" and extraction_status == "complete":
        return _factor_evaluation(
            factor_id="location_fit",
            status="pass",
            score=_bounded_number(rules["remote_unrestricted"], "remote_unrestricted"),
            confidence=1.0,
            reason_code="location_remote_unrestricted",
            evidence={"match_type": "remote_unrestricted"},
        )

    preference_keys = {_comparison_key(value) for value in preferences}
    matches: list[tuple[float, str, str]] = []
    for field_name, score_key in (
        ("city", "exact_city"),
        ("region", "exact_region"),
        ("country", "exact_country"),
    ):
        display = _display_text(actual_location.get(field_name, ""))
        if display and _comparison_key(display) in preference_keys:
            matches.append(
                (_bounded_number(rules[score_key], score_key), field_name, display)
            )
    if matches:
        score, field_name, display = max(matches, key=lambda item: (item[0], item[1], item[2]))
        return _factor_evaluation(
            factor_id="location_fit",
            status="pass",
            score=score,
            confidence=1.0 if extraction_status == "complete" else 0.75,
            reason_code=f"location_exact_{field_name}",
            evidence={"match_type": f"exact_{field_name}", "matched_value": display},
        )
    if extraction_status == "complete":
        return _factor_evaluation(
            factor_id="location_fit",
            status="fail",
            score=_bounded_number(rules["no_match"], "no_match"),
            confidence=1.0,
            reason_code="location_no_match",
            evidence={"preferred_locations": list(preferences)},
        )
    return _factor_evaluation(
        factor_id="location_fit",
        status="unknown",
        score=None,
        confidence=0.0,
        reason_code="location_unknown",
        evidence={"extraction_status": extraction_status},
    )


def _qualitative_truth(level: str, qualifier: str) -> str:
    """Interpret only defensible extremes, not exact CEFR equivalence.

    Good/confident at intermediate proficiency is ambiguous. Explicit CEFR
    requirements are assessed separately and take precedence over this policy.
    """
    if level not in _LEVEL_ORDER:
        return "unknown"
    if qualifier == "native":
        return "met" if level == "native" else "unknown" if level == "c2" else "unmet"
    if qualifier in {"fluent", "business_fluent", "very_good", "confident"}:
        if level in {"c1", "c2", "native"}:
            return "met"
        if level in {"a1", "a2"} or (level == "b1" and qualifier in {"fluent", "business_fluent", "very_good"}):
            return "unmet"
        return "unknown"
    if qualifier == "good":
        return "met" if level in {"b2", "c1", "c2", "native"} else "unknown"
    if qualifier == "basic":
        return "met"
    return "unknown"


def _verified_expected_language_level(row: dict[str, Any], language: str) -> str:
    expected = _comparison_key(row.get("expected_level", "unspecified"))
    evidence = row.get("evidence")
    if not evidence:
        return expected  # legacy typed requirements with no source quote
    minimum = attested_cefr_range_minimum(evidence, language)
    if minimum is not None:
        return minimum
    levels = [level for level in _LEVEL_ORDER if level != "native" and explicit_language_level(evidence, language, level)]
    if len(levels) == 1:
        return levels[0]
    if len(levels) > 1:
        return "unspecified"  # do not invent a minimum for ambiguous ranges
    if expected == "native" and qualitative_language_level(evidence, language) == "native":
        return "native"
    return "unspecified"


def _language_truth(
    requirement: Any,
    candidate_context: CandidateFitContext,
) -> tuple[str, str, str]:
    if not isinstance(requirement, dict):
        return "unknown", "unspecified", ""
    requirement_type = _comparison_key(requirement.get("requirement_type", "unspecified"))
    if requirement_type not in _REQUIREMENT_TYPES:
        requirement_type = "unspecified"
    language = canonical_language_name(requirement.get("language", ""))
    expected_level = _verified_expected_language_level(requirement, language)
    if attested_cefr_range_is_preferred(requirement.get("evidence"), language):
        requirement_type = "preferred"
    extraction_status = _comparison_key(requirement.get("extraction_status", "unknown"))
    if extraction_status != "complete" or not language:
        return "unknown", requirement_type, language
    if expected_level not in {*_LEVEL_ORDER, "unspecified"}:
        return "unknown", requirement_type, language
    # Generic references to additional/other languages cannot establish a gap.
    if _comparison_key(language) in {
        "other languages", "other language", "additional foreign language", "foreign language",
        "second european language", "another language", "weitere sprachen", "weitere sprachkenntnisse",
        "fremdsprachen", "weitere fremdsprache",
    }:
        return "unknown", requirement_type, language
    capabilities = {
        _comparison_key(canonical_language_name(capability["language"])): capability
        for capability in candidate_context.get("language_capabilities", [])
    }
    capability = capabilities.get(_comparison_key(language))
    if capability is None:
        truth = "unmet" if candidate_context.get("language_inventory_status") == "complete" else "unknown"
        return truth, requirement_type, language
    candidate_level = capability["level"]
    if candidate_level == "unknown":
        return "unknown", requirement_type, language
    if expected_level == "unspecified":
        qualitative = qualitative_language_level(requirement.get("evidence"), language)
        truth = _qualitative_truth(candidate_level, qualitative)
        # A bare preferred language without a proficiency qualifier is a
        # stated preference, not an unverified minimum. Presence is sufficient.
        if qualitative == "unspecified" and requirement_type == "preferred":
            truth = "met"
    else:
        truth = "met" if _LEVEL_ORDER[candidate_level] >= _LEVEL_ORDER[expected_level] else "unmet"
    return truth, requirement_type, language


def _group_language_truths(requirements: list[Any], context: CandidateFitContext) -> list[dict[str, Any]]:
    """Count explicitly alternative languages once, preserve all source members.

    OR is inferred only from shared source evidence, never from mere list order.
    Overlapping alternatives are kept indeterminate rather than collapsing
    a potentially conjunctive expression into a single permissive OR.
    """
    rows = [item if isinstance(item, dict) else {} for item in requirements]
    alternatives = language_alternative_group(rows)
    unique_alternatives = list(dict.fromkeys(alternatives))
    ambiguous: set[int] = set()
    for index, first in enumerate(unique_alternatives):
        for second in unique_alternatives[index + 1:]:
            if set(first) & set(second):
                ambiguous.update(first)
                ambiguous.update(second)
    groups: list[set[int]] = [{i} for i in range(len(rows))]
    for alternative in unique_alternatives:
        if ambiguous.intersection(alternative):
            continue
        groups = [g for g in groups if not g.intersection(alternative)]
        groups.append(set(alternative))
    outcomes: list[dict[str, Any]] = []
    for group in sorted(groups, key=min):
        members = []
        for index in sorted(group):
            row = rows[index]
            truth, requirement_type, language = _language_truth(row, context)
            if index in ambiguous or (
                len(group) == 1 and truth == "unmet"
                and has_language_alternative(row.get("evidence"), language)
            ):
                # A source disjunction requires an assessed peer; do not make
                # an omitted/ambiguously grouped alternative a confirmed gap.
                truth = "unknown"
            members.append({
                "language": language,
                "requirement_type": requirement_type,
                "truth": truth,
                "expected_level": _verified_expected_language_level(row, language),
                "qualitative_level": qualitative_language_level(row.get("evidence"), language),
                "evidence": row.get("evidence") or [],
            })
        if len(members) == 1:
            outcomes.append(members[0])
        else:
            truths = {member["truth"] for member in members}
            truth = "met" if "met" in truths else "unknown" if "unknown" in truths else "unmet"
            outcomes.append({
                "language": " / ".join(member["language"] for member in members),
                "requirement_type": members[0]["requirement_type"],
                "truth": truth,
                "alternative_members": members,
            })
    return outcomes


def _offset_language_witness(span: Any) -> tuple[int, int, str] | None:
    """A description witness with verified absolute character coordinates."""
    if not isinstance(span, dict) or span.get("source_field") != "description":
        return None
    start, end, quote = span.get("start"), span.get("end"), span.get("text")
    if (type(start) is int and type(end) is int and isinstance(quote, str)
            and 0 <= start < end and len(quote) == end - start):
        return start, end, quote
    return None


def _attested_and_language_member(
    requirement: dict[str, Any], parent: dict[str, Any], child: dict[str, Any],
) -> bool:
    """Link an already retained fact to its contained AND child.

    Alias suppression may omit one sibling because the typed language name
    differs from the quote (e.g. German vs. "fließend Deutsch"). Recover only
    a homogeneous, source-verified AND: the retained fact and the exact child
    must share the same bounded parent witness and its proficiency scope.
    """
    language = canonical_language_name(requirement.get("language"))
    if not language or (requirement.get("occurrence_id")
                        and requirement["occurrence_id"] != child.get("occurrence_id")):
        return False
    if requirement.get("qualifiers") and requirement["qualifiers"] != child.get("qualifiers"):
        return False
    parent_spans = parent.get("source_spans") or []
    if not isinstance(parent_spans, list) or len(parent_spans) != 1:
        return False
    parent_witness = _offset_language_witness(parent_spans[0])
    if parent_witness is None:
        return False
    base, limit, text = parent_witness
    if not language_only_requirement_wording(text, language, allow_coordinated=True):
        return False
    contained = []
    for span in child.get("source_spans") or []:
        witness = _offset_language_witness(span)
        if witness is None:
            return False
        start, end, quote = witness
        if not (base <= start < end <= limit and text[start - base:end - base] == quote
                and language_only_requirement_wording(quote, language)):
            return False
        contained.append((start, end))
    if not contained:
        return False
    evidence = requirement.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        return False
    for span in evidence:
        if not isinstance(span, dict) or span.get("source_field") != "description":
            return False
        quote = span.get("text")
        if not isinstance(quote, str) or not quote:
            return False
        offset = text.find(quote)
        if offset < 0 or offset != text.rfind(quote):
            return False
        start, end = base + offset, base + offset + len(quote)
        if ((span.get("start") is not None or span.get("end") is not None)
                and _offset_language_witness(span) != (start, end, quote)):
            return False
        if not any(start <= left < right <= end for left, right in contained):
            return False
        if not language_only_requirement_wording(quote, language, allow_coordinated=True):
            return False
    # Don't infer the same requirement merely from a language name when an
    # omitted level or modifier would alter the scope of the retained fact.
    return (_verified_expected_language_level(requirement, language)
            == _verified_expected_language_level({"evidence": [text]}, language)
            and qualitative_language_level(evidence, language) == qualitative_language_level(text, language))


def ranking_language_alias_projection(
    requirements: list[dict[str, Any]], clauses: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], int]:
    """Restore only source-verified, wholly language AND/OR groups for ranking.

    Screening suppresses flat aliases to keep compound requirements atomic.
    A separate ranking-only assessment can recover exact typed language facts,
    but must not turn a mixed, unverified or ambiguous OR into a hard gap.
    """
    aliases = suppressed_mandatory_clause_aliases(clauses)
    suppressed = {
        index for index, row in enumerate(requirements)
        if is_suppressed_mandatory_alias(row, aliases, language=True)
    }
    if not suppressed:
        return requirements, 0
    # An occurrence must resolve to one unique row. Duplicate IDs are ambiguous.
    by_id: dict[str, list[dict[str, Any]]] = {}
    child_reference_count: dict[str, int] = {}
    for row in clauses:
        for child in row.get("child_occurrence_ids") or []:
            if isinstance(child, str):
                child_reference_count[child] = child_reference_count.get(child, 0) + 1
        identity = str(row.get("occurrence_id") or row.get("clause_id") or "")
        if identity:
            by_id.setdefault(identity, []).append(row)
    restored: set[int] = set()
    alternatives = language_alternative_group(requirements)
    for parent in clauses:
        operator = str(parent.get("compound_operator") or "").upper()
        children = parent.get("child_occurrence_ids") or []
        if (operator not in {"AND", "OR"} or not isinstance(children, list)
            or len(children) < 2 or not all(isinstance(child, str) for child in children)
            or len(set(children)) != len(children)
            or any(child_reference_count.get(child) != 1 for child in children)
            or parent.get("required") is not True or parent.get("source_grounding") != "verified"):
            continue
        child_rows = [by_id[child][0] for child in children if len(by_id.get(child, [])) == 1]
        if len(child_rows) != len(children) or any(
            child.get("required") is not True or child.get("source_grounding") != "verified"
            or child.get("compound_operator") or child.get("child_occurrence_ids") for child in child_rows
        ):
            continue
        matched_children: dict[int, dict[str, Any]] = {}
        for child in child_rows:
            child_aliases = {key: [alias for alias in values if alias.clause is child]
                             for key, values in aliases.items()}
            matches = [index for index, requirement in enumerate(requirements)
                       if (index in suppressed and is_suppressed_mandatory_alias(
                           requirement, child_aliases, language=True
                       )) or (index not in suppressed and operator == "AND"
                              and _attested_and_language_member(requirement, parent, child))]
            if len(matches) != 1 or matches[0] in matched_children:
                break
            matched_children[matches[0]] = child
        members = set(matched_children)
        if len(members) != len(child_rows):
            continue
        member_languages = {canonical_language_name(requirements[i].get("language")).casefold() for i in members}
        if len(member_languages) != len(members):
            continue
        if members - suppressed:
            # Mixed recovery proves each child against the same single parent
            # witness. Do not silently restore an incomplete language group.
            # The retained-member matcher has validated this exact span.
            if mentioned_language_names(parent["source_spans"][0]["text"]) != member_languages:
                continue
            if any(not _attested_and_language_member(requirements[index], parent, matched_children[index])
                   for index in members & suppressed):
                continue
        if any(requirements[i].get("extraction_status") != "complete"
               or requirements[i].get("requirement_type") != "required" for i in members):
            continue
        # Reject overlapping references to another ambiguous/unverified group.
        valid_rows = {id(parent), *(id(child) for child in child_rows)}
        outside_aliases = {key: [alias for alias in values if id(alias.clause) not in valid_rows]
                           for key, values in aliases.items()}
        if any(is_suppressed_mandatory_alias(requirements[i], outside_aliases, language=True) for i in members):
            continue
        overlapping_alternatives = {tuple(sorted(group)) for group in alternatives if members.intersection(group)}
        if operator == "OR" and overlapping_alternatives != {tuple(sorted(members))}:
            continue  # only source-attested language alternatives count once
        if operator == "AND" and overlapping_alternatives:
            continue  # conflicting flat grouping; leave it indeterminate
        restored.update(members & suppressed)
    retained = [row for index, row in enumerate(requirements) if index not in suppressed or index in restored]
    return retained, len(suppressed - restored)


def recover_ranking_language_factor(
    language_result: dict[str, Any], language_requirements: Any, mandatory_clauses: Any,
    candidate_context: CandidateFitContext, eligibility_policy: dict[str, Any],
) -> dict[str, Any]:
    """Improve the ranking-only projection without changing screening eligibility."""
    deferred = dict(dict(language_result.get("evaluation") or {}).get("evidence") or {}).get("deferred_language_aliases")
    if language_result.get("mode") != "ranking_only" or not deferred:
        return language_result
    if not isinstance(language_requirements, list) or not all(isinstance(row, dict) for row in language_requirements):
        return language_result
    if not isinstance(mandatory_clauses, list) or not all(isinstance(row, dict) for row in mandatory_clauses):
        return language_result
    retained, remaining = ranking_language_alias_projection(language_requirements, mandatory_clauses)
    if remaining >= int(deferred):
        return language_result
    factor_policy = dict(dict(eligibility_policy.get("factors") or {}).get("language_fit") or {})
    if factor_policy.get("mode") != "ranking_only":
        return language_result
    evaluation = evaluate_language_fit(retained, candidate_context, factor_policy["normalization"],
                                       deferred_language_aliases=remaining)
    evaluation["evidence"]["restored_ranking_language_aliases"] = int(deferred) - remaining
    return dict(project_factor_evaluation(evaluation, factor_policy, policy_version=str(eligibility_policy["policy_version"])))


def evaluate_language_fit(
    language_requirements: Any,
    candidate_context: CandidateFitContext,
    normalization: Any,
    *,
    deferred_language_aliases: int = 0,
) -> FactorEvaluation:
    rules = _require_mapping(normalization, "language_fit.normalization")
    if not isinstance(language_requirements, list):
        return _factor_evaluation(
            factor_id="language_fit", status="unknown", score=None,
            confidence=0.0, reason_code="language_requirements_unknown",
            evidence={"diagnostic": "language_requirements_malformed"},
        )
    if not language_requirements:
        return _factor_evaluation(
            factor_id="language_fit",
            status="unknown" if deferred_language_aliases else "not_applicable",
            score=None,
            confidence=0.0 if deferred_language_aliases else 1.0,
            reason_code="language_clause_assessment_deferred" if deferred_language_aliases else "language_not_applicable",
            evidence={"requirements": [], **(
                {"deferred_language_aliases": deferred_language_aliases} if deferred_language_aliases else {}
            )},
        )
    weights = _require_mapping(rules["requirement_weights"], "requirement_weights")
    outcomes = _group_language_truths(language_requirements, candidate_context)
    weighted_score = 0.0
    total_weight = 0.0
    required_unmet_count = required_count = 0
    required_unknown = False
    confirmed_count = 0
    for outcome in outcomes:
        truth = outcome["truth"]
        requirement_type = outcome["requirement_type"]
        weight = _bounded_number(weights[requirement_type], f"requirement_weights.{requirement_type}")
        value_key = "unknown_value" if truth == "unknown" else truth
        value = _bounded_number(rules[value_key], f"language_fit.normalization.{value_key}")
        weighted_score += weight * value
        total_weight += weight
        confirmed_count += int(truth != "unknown")
        if requirement_type == "required":
            required_count += 1
            required_unmet_count += int(truth == "unmet")
            required_unknown = required_unknown or truth == "unknown"
        outcome.update(weight=weight, value=value)
    if required_unmet_count:
        status: EvaluationStatus = "fail"
        reason_code = "language_required_unmet"
    elif required_unknown:
        status = "unknown"
        reason_code = "language_required_unknown"
    elif deferred_language_aliases:
        status = "unknown"
        reason_code = "language_clause_assessment_deferred"
    else:
        status = "pass"
        reason_code = "language_requirements_satisfied"
    outcomes.sort(key=lambda item: (_comparison_key(item["language"]), str(item["requirement_type"])))
    # Unknown required groups remain in the denominator to avoid punishing
    # absence of evidence; deferred aliases are not presumed to be gaps.
    return _factor_evaluation(
        factor_id="language_fit", status=status,
        score=weighted_score / total_weight if total_weight > 0 else None,
        confidence=confirmed_count / len(outcomes), reason_code=reason_code,
        evidence={
            "requirements": outcomes,
            "required_group_count": required_count,
            "required_unmet_group_count": required_unmet_count,
            "required_language_gap_fraction": required_unmet_count / required_count if required_count else 0.0,
            **({"deferred_language_aliases": deferred_language_aliases} if deferred_language_aliases else {}),
        },
    )


def project_factor_evaluation(
    evaluation: FactorEvaluation,
    factor_policy: Any,
    *,
    policy_version: str,
) -> FactorPolicyResult:
    policy = _require_mapping(factor_policy, "factor_policy")
    mode_raw = str(policy.get("mode", ""))
    if mode_raw not in _POLICY_MODES:
        raise ValueError("factor policy mode is invalid")
    mode = cast(PolicyMode, mode_raw)
    normalization = _require_mapping(policy.get("normalization"), "factor_policy.normalization")
    status = evaluation["status"]
    decision: EligibilityDecision = (
        "reject" if mode == "gate_required" and status == "fail" else "retain"
    )
    ranking_enabled = mode == "ranking_only"
    ranking_value: float | None = None
    if ranking_enabled:
        if status in {"pass", "fail"}:
            ranking_value = evaluation["score"]
        elif status == "unknown":
            ranking_value = _bounded_number(normalization["unknown_value"], "unknown_value")
        else:
            ranking_value = _bounded_number(
                normalization["not_applicable_value"],
                "not_applicable_value",
            )
    return {
        "factor_id": evaluation["factor_id"],
        "policy_version": policy_version,
        "mode": mode,
        "eligibility_decision": decision,
        "ranking_enabled": ranking_enabled,
        "ranking_value": ranking_value,
        "diagnostic_code": evaluation["reason_code"],
        "evaluation": cast(FactorEvaluation, dict(evaluation)),
    }


def evaluate_fit_factors(
    *,
    actual_location: Any,
    language_requirements: Any,
    candidate_context: CandidateFitContext,
    eligibility_policy: Any,
) -> EligibilityResult:
    """@capability cv_system.location-language-eligibility"""
    return compile_fit_factor_evaluator(eligibility_policy, candidate_context)(
        actual_location=actual_location, language_requirements=language_requirements,
    )


def compile_fit_factor_evaluator(
    eligibility_policy: Any, candidate_context: CandidateFitContext,
) -> Callable[..., EligibilityResult]:
    """Prepare policy and its fingerprint once for an entire screening batch."""
    policy = validate_eligibility_policy(eligibility_policy)
    fingerprint = _fingerprint_validated_eligibility_policy(policy)
    def evaluate(
        *, actual_location: Any, language_requirements: Any, deferred_language_aliases: int = 0,
    ) -> EligibilityResult:
        return _evaluate_fit_factors(
            actual_location=actual_location,
            language_requirements=language_requirements,
            candidate_context=candidate_context,
            policy=policy,
            policy_fingerprint=fingerprint,
            deferred_language_aliases=deferred_language_aliases,
        )

    return evaluate


def _evaluate_fit_factors(
    *,
    actual_location: Any,
    language_requirements: Any,
    candidate_context: CandidateFitContext,
    policy: dict[str, Any],
    policy_fingerprint: str,
    deferred_language_aliases: int = 0,
) -> EligibilityResult:
    factors = cast(dict[str, dict[str, Any]], policy["factors"])
    evaluations: dict[FactorId, FactorEvaluation] = {
        "language_fit": evaluate_language_fit(
            language_requirements,
            candidate_context,
            factors["language_fit"]["normalization"],
            deferred_language_aliases=deferred_language_aliases,
        ),
        "location_fit": evaluate_location_fit(
            actual_location,
            candidate_context,
            factors["location_fit"]["normalization"],
        ),
    }
    results: dict[FactorId, FactorPolicyResult] = {
        factor_id: project_factor_evaluation(
            evaluations[factor_id],
            factors[factor_id],
            policy_version=cast(str, policy["policy_version"]),
        )
        for factor_id in _FACTOR_IDS
    }
    decision: EligibilityDecision = (
        "reject"
        if any(result["eligibility_decision"] == "reject" for result in results.values())
        else "retain"
    )
    reason_codes = sorted(
        {
            result["diagnostic_code"]
            for result in results.values()
            if result["evaluation"]["status"] in {"fail", "unknown"}
        }
    )
    return {
        "fit_factor_results": results,
        "eligibility_policy_fingerprint": policy_fingerprint,
        "eligibility_decision": decision,
        "eligibility_reason_codes": reason_codes,
    }