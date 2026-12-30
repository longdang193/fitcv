"""@meta
name: enrich
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.location-language-eligibility
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.enrich.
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
import time
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator, Any, Callable, Mapping, NotRequired, TypedDict

from pydantic import BaseModel as _BaseModel, Field as _Field, ValidationError as _ValidationError
from fitcv.requirement_source_blocks import (
    complete_group_scope, quote_matches, render_source_blocks, source_blocks, unique_match, unquoted_candidate_block_ids,
    SOURCE_ATTESTED_SKILL_MODE, source_attested_skill_mode, project_required_skill_entities, noncandidate_source_spans,
)
from fitcv.config import (
    get_enrich_extraction_model,
    get_prompt_replacement,
    get_prompt_replacement_metadata,
    get_stage_runtime_concurrency,
    get_system_initial_backoff_seconds,
    get_system_maximum_attempts,
    load_prompt_task_registry,
    resolve_model_routing_part,
    sqlite_mode_enabled,
)
from fitcv.fit_factors import (
    ACTUAL_LOCATION_EXTRACTION_VERSION,
    LANGUAGE_REQUIREMENT_EXTRACTION_VERSION,
    comparison_key,
    normalize_display_text,
)
from fitcv.candidate import infer_role_family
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
from fitcv.normalize import get_enrichment_source_description
from fitcv.language_requirements import (
    attested_cefr_range_is_preferred,
    attested_cefr_range_minimum,
    canonical_language_name,
    explicit_language_level,
    is_language_skill_fragment,
    language_alternative_group,
    language_mentioned,
    multiple_languages_mentioned,
    qualitative_language_level,
    school_subject_evidence_only,
)
from fitcv.runtime_routing import LlmRouting, resolve_llm_routing
from fitcv.pipeline_stages.common import extract_job_url, job_identity_index_keys
from fitcv.prompts import get_prompt_definition, render_prompt
from fitcv.prompts.loader import load_prompt_template
from fitcv.rule_filter import _get_seniority_ladder, _normalise_seniority
from fitcv.semantic_snapshot import (
    build_semantic_snapshot,
    compile_semantic_policy,
    project_canonical,
    runtime_semantic_map,
)

logger = logging.getLogger(__name__)

_SQLITE_STRUCTURED_JOBS_TABLE = "structured_jobs_cache"
_VERBOSE_REQUIRED_SKILL_MAX_LEN = 80

# ── enum definitions (fallbacks — overridden by taxonomy.yaml via config) ──────

_FALLBACK_LOCATION_TYPES: frozenset[str] = frozenset({"remote", "hybrid", "onsite"})
_FALLBACK_SENIORITY_ENRICH: frozenset[str] = frozenset({"junior", "mid", "senior", "lead"})

@dataclass(frozen=True)
class NormalizationPolicy:
    valid_location_types: frozenset[str]
    valid_seniority_enrich: frozenset[str]
    skill_synonyms: dict[str, str]
    domain_alias_map: dict[str, str]
    role_family_alias_map: dict[str, str]
    role_taxonomy: dict[str, Any]

def _get_valid_location_types(config: dict | None) -> frozenset[str]:
    if config:
        vals = config.get("valid_location_types")
        if vals:
            return frozenset(str(v).lower() for v in vals)
    return _FALLBACK_LOCATION_TYPES


def _get_valid_seniority_enrich(config: dict | None) -> frozenset[str]:
    # Keep the legacy accessor, but make the configured screening ladder authoritative.
    return frozenset(_get_seniority_ladder(config))

def _normalise_enrichment_seniority(value: Any, config: dict | None) -> str | None:
    raw = _normalize_text_item(value)
    return _normalise_seniority(raw, config)

def _build_normalization_policy(config: dict | None) -> NormalizationPolicy:
    cfg = config or {}
    semantic_policy = cfg.get("semantic_policy")
    if not isinstance(semantic_policy, dict):
        semantic_policy = compile_semantic_policy(cfg)
    maps = semantic_policy.get("maps")
    semantic_maps = maps if isinstance(maps, dict) else {}
    skill_synonyms = runtime_semantic_map(semantic_policy, "skill")
    domain_alias_map = semantic_maps.get("domain")
    role_family_alias_map = semantic_maps.get("role_family")
    role_taxonomy = cfg.get("role_taxonomy")
    return NormalizationPolicy(
        valid_location_types=_get_valid_location_types(cfg),
        valid_seniority_enrich=_get_valid_seniority_enrich(cfg),
        skill_synonyms=dict(skill_synonyms) if isinstance(skill_synonyms, dict) else {},
        domain_alias_map=dict(domain_alias_map) if isinstance(domain_alias_map, dict) else {},
        role_family_alias_map=(
            dict(role_family_alias_map) if isinstance(role_family_alias_map, dict) else {}
        ),
        role_taxonomy=role_taxonomy if isinstance(role_taxonomy, dict) else {},
    )

# ── schema: which fields are arrays vs scalars ─────────────────────────────────

_ARRAY_FIELDS: frozenset[str] = frozenset({
    "required_skills",
    "preferred_skills",
    "responsibilities",
    "tech_stack",
    "keywords",
    "qualifications",
    "education",
    "certifications",
    "employment_constraints",
})
_CANONICAL_SKILL_FIELDS: frozenset[str] = frozenset({
    "required_skills",
    "preferred_skills",
})

_SCALAR_FIELDS: frozenset[str] = frozenset({
    "location_type",
    "seniority",
    "domain",
    "job_family",
    "years_experience_min",
    "years_experience_max",
})

_KNOWN_FIELDS: frozenset[str] = _ARRAY_FIELDS | _SCALAR_FIELDS | {"mandatory_clauses"}
_LANGUAGE_CANONICALS: frozenset[str] = frozenset({
    "english",
    "german",
    "french",
    "spanish",
    "italian",
    "dutch",
    "portuguese",
    "polish",
})
_NON_SKILL_CANONICAL_EXACT: frozenset[str] = frozenset({
    "analytical thinking",
    "analytical skills",
    "attention to detail",
    "proactiveness",
    "solution-oriented approach",
    "communication skills",
    "ownership",
    "data presentation",
    "actionable insights",
    "business model analysis",
    "value chain analysis",
    "technical systems understanding",
    "complex operations management",
    "performance driver analysis",
    "telecommunications domain knowledge",
    "mvne domain knowledge",
    "mvno domain knowledge",
    "sme financing",
    "data handling",
    "business case development",
    "benchmarking",
    "strategic analysis",
    "end-to-end project management",
})
_NON_SKILL_PHRASE_MARKERS: tuple[str, ...] = (
    "domain experience",
    "domain knowledge",
    "language",
    "communication",
    "attention to detail",
    "ownership",
    "proactive",
    "solution-oriented",
    "analytical focus",
    "analytical ability",
    "analytical skills",
    "problem-solving",
    "business model",
    "value chain",
    "performance driver",
    "technical systems",
    "complex operations",
    "actionable recommendation",
    "actionable insight",
    "present complex insights",
    "data presentation",
    "high degree of ownership",
    "soft skill",
)


class SkillEntity(TypedDict):
    raw_text: str
    canonical: str
    confidence: float


class SkillEntityOutput(_BaseModel):
    raw_text: str
    canonical: str
    confidence: float | None = None


class MappingSuggestion(TypedDict):
    must_have_skill: str
    matches: bool
    alias: str
    canonical: str
    confidence: float

class FieldMappingSuggestion(TypedDict):
    field: str
    alias: str
    canonical: str
    confidence: float
    matches: bool


class RawJobFingerprintPayload(TypedDict):
    fingerprint_version: str
    job_url: str
    title: str | None
    company_name: str | None
    location: str | None
    description_cleaned: str | None
    prompt_description: NotRequired[str | None]
    sector: NotRequired[str]
    contract_type: str | None
    experience_level: str | None
    source: str | None
    source_location: dict[str, str | None] | None
    source_skills: NotRequired[list[str]]


class RawJobFingerprintResult(TypedDict):
    payload: RawJobFingerprintPayload
    fingerprint: str


class EnrichContractFingerprintPayload(TypedDict):
    contract_version: str
    prompt_id: str
    prompt_version: str
    effective_prompt_sha256: str
    provider: str
    model: str
    response_schema_version: str
    skill_postprocessing_version: str
    actual_location_extraction_version: str
    language_requirement_extraction_version: str


class EnrichContractFingerprintResult(TypedDict):
    payload: EnrichContractFingerprintPayload
    fingerprint: str


RAW_JOB_FINGERPRINT_VERSION = "raw_job_fingerprint_v2"
ENRICH_RESPONSE_SCHEMA_VERSION = "enrichment_output_v2"
ENRICH_SKILL_POSTPROCESSING_VERSION = "canonical_skill_entities_v8"
ENRICH_CONTRACT_VERSION = "enrich_contract_v5"
FRESH_ENRICHMENT_STATUS = "fresh_enrichment"
REUSED_CACHED_ENRICHMENT_STATUS = "reused_cached_enrichment"
ENRICHMENT_FALLBACK_STATUS = "enrichment_fallback"

# ── Markdown fence stripper ───────────────────────────────────────────────────

_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)
_MISSING_STRING_COMMA_RE = re.compile(r'"([^"\\]*(?:\\.[^"\\]*)*)"\s+"([^"\\]*(?:\\.[^"\\]*)*)"')
_DESCRIPTION_SEGMENT_SPLIT_RE = re.compile(r"(?:\r?\n+|[•●▪◦·]+)")
_DESCRIPTION_LIST_SPLIT_RE = re.compile(r"\s*(?:,|;|\||\bund\b|\band\b|\boder\b|\bor\b)\s*", re.IGNORECASE)
_DESCRIPTION_REQUIREMENT_MARKER_RE = re.compile(
    r"\b(?:experience|erfahrung|kenntnis\w*|knowledge|required|must\s+have|you\s+have|du\s+hast|skills)\b",
    re.IGNORECASE,
)
_EXPLICIT_REQUIRED_SKILL_HEADING_RE = re.compile(
    r"(?:required(?:\s+technical)?\s+skills|required|must\s+have(?:\s+skills)?|mandatory(?:\s+technical)?\s+skills"
    r"|zwingend(?:\s+erforderlich)?|erforderliche\s+kenntnisse)",
    re.IGNORECASE,
)
_OPTIONAL_SKILL_RE = re.compile(
    r"\b(?:ideal(?:ly|erweise)?|preferred|optional|nice[ -]to[ -]have|bonus"
    r"|von\s+vorteil|w\u00fcnschenswert|pluspunkt|vorzugsweise|bestenfalls)\b",
    re.IGNORECASE,
)
_ALTERNATIVE_SKILL_RE = re.compile(r"\b(?:or|oder|bzw|alternatively|alternativ)\b|\|", re.IGNORECASE)
# These established terms use slash internally, not to separate alternative skills.
_SKILL_SLASH_RE = re.compile(r"\b(?:CI/CD|TCP/IP|I/O)\b|/", re.IGNORECASE)
_DESCRIPTION_REQUIREMENT_PREFIX_RE = re.compile(
    r"^(?:"
    r"\d+\+?\s*(?:years?|jahre)\s+(?:of\s+)?(?:experience|erfahrung)\s+(?:in|with|im|ins|in der|in dem)?\s*|"
    r"(?:experience|erfahrung|kenntnisse?|knowledge)\s+(?:in|with|mit|im|ins|in der|in dem)?\s*"
    r")",
    re.IGNORECASE,
)
_DESCRIPTION_TRAILING_CONTEXT_RE = re.compile(
    r"\s*[-\u2013\u2014]\s*(?:ideally|ideal|idealerweise|preferred)\b.*$",
    re.IGNORECASE,
)


# Parenthesized examples in a qualification describe alternatives, not
# independently mandatory skills. Preserve only a complete example list.
_DESCRIPTION_EXAMPLE_LIST_RE = re.compile(
    r"\(\s*(?:z\.\s*b\.|zum\s+beispiel|e\.\s*g\.|such\s+as)\s*([^()\r\n]+)\)",
    re.IGNORECASE,
)
_DESCRIPTION_EXAMPLE_SUFFIX_RE = re.compile(
    r"\s*(?:o\.\s*[äa]\.|oder\s+[äa]hnlich\w*|or\s+similar|etc\.?)\s*$",
    re.IGNORECASE,
)


# Contrast introduces a new proposition regardless of its subject. For
# additive/alternative conjunctions and semicolons, reset only at a likely
# independent clause, not at a coordinated technical noun phrase or list.
_DESCRIPTION_CLAUSE_SUBJECT = (
    r"(?:we|our|you|your|they|their|wir|unser\w*|du|dein\w*|sie|ihr\w*"
    r"|candidates?|applicants?|employees?|employers?|colleagues?|customers?"
    r"|bewerber\w*|mitarbeit\w*|besch\u00e4ftigte\w*)\b"
    r"|(?:(?!(?:and|or|und|oder)\b)[\w-]+\s+){1,5}(?:will|would|can|could|may|might|must|shall|should|"
    r"offers?|provides?|receives?|includes?|"
    r"wird|werden|kann|k\u00f6nnen|muss|m\u00fcssen|bietet|bieten)\b"
)
_DESCRIPTION_CLAUSE_BOUNDARY_RE = re.compile(
    r"[.!?](?=\s|$|(?:you|your|we|our|the|this|what|how|benefits|perks|location|about|du|dein\w*|wir|unser\w*|das|die|ihr\w*|vorteile)\b)"
    r"|\b(?:but|aber|sondern|however|jedoch|hingegen|whereas)\b[\s,]*"
    rf"|(?:;\s*|\b(?:and|or|und|oder)\s+)(?=(?:{_DESCRIPTION_CLAUSE_SUBJECT}))",
    re.IGNORECASE,
)
_DESCRIPTION_ABBREVIATION_RE = re.compile(
    r"\b(?:z\.\s*b\.|e\.\s*g\.|i\.\s*e\.|d\.\s*h\.|u\.\s*a\.)", re.IGNORECASE
)
_DESCRIPTION_QUALIFICATION_PREFIX_RE = re.compile(
    r"(?:du\s+(?:hast|bringst|bist\s+vertraut\s+mit|verfügst\s+über)|"
    r"you\s+(?:have|bring|are\s+familiar\s+with|possess|know)|"
    r"familiarity\s+with|proficiency\s+in)\b",
    re.IGNORECASE,
)
# Remaining qualification prose is not a standalone skill list item. The
# local-list fallback is intentionally more conservative than demotion.
_DESCRIPTION_LOCAL_QUALIFIER_RE = re.compile(
    r"\b(?:experiences?|erfahrungen?|ein\s+plus|an\s+advantage|is\s+beneficial)\b",
    re.IGNORECASE,
)
_DESCRIPTION_OPTIONAL_SKILL_HEADING_RE = re.compile(
    r"(?:preferred|optional|nice[ -]to[ -]have|bonus|wünschenswert|von\s+vorteil)"
    r"(?:\s+(?:technical\s+)?(?:skills|qualifications|requirements|kenntnisse))?"
    r"|ideally|idealerweise",
    re.IGNORECASE,
)


def _description_qualification_clauses(segment: str) -> Iterator[tuple[str, bool]]:
    """Yield source clauses plus a flag to clear inherited heading scope."""
    # Preserve offsets while ignoring punctuation inside parentheses and
    # common example abbreviations. Use a non-whitespace placeholder for
    # parentheses so a subject lookahead cannot span an example.
    masked = re.sub(r"\([^()]*\)", lambda m: "\0" * len(m.group()), segment)
    masked = _DESCRIPTION_ABBREVIATION_RE.sub(lambda m: " " * len(m.group()), masked)
    start = 0
    for boundary in _DESCRIPTION_CLAUSE_BOUNDARY_RE.finditer(masked):
        if boundary.start() > start:
            yield segment[start:boundary.start()], start != 0
        start = boundary.end()
    if start < len(segment):
        yield segment[start:], start != 0


def _strip_markdown_fences(text: str) -> str:
    """Strip ```json ... ``` or ``` ... ``` fences if present."""
    match = _FENCE_RE.search(text)
    return match.group(1).strip() if match else text.strip()


def _repair_common_json_issues(text: str) -> str:
    """Repair a small set of common model JSON mistakes before giving up."""
    repaired = text
    while True:
        updated = _MISSING_STRING_COMMA_RE.sub(r'"\1", "\2"', repaired)
        if updated == repaired:
            return repaired
        repaired = updated


# ── field coercion ────────────────────────────────────────────────────────────

def _normalize_enum(value: Any, valid: frozenset[str]) -> str | None:
    if not isinstance(value, str):
        return None
    lowered = value.lower().strip()
    return lowered if lowered in valid else None


def _normalize_text_item(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _get_skill_synonyms(config: dict | None) -> dict[str, str]:
    return _build_normalization_policy(config).skill_synonyms


def _canonicalize_text_item(field_name: str, raw_text: str, config: dict | None) -> str:
    normalized = raw_text.strip().lower()
    if field_name in _CANONICAL_SKILL_FIELDS:
        return _get_skill_synonyms(config).get(normalized, normalized)
    return normalized


def _normalize_array_values(values: list[Any] | None) -> list[str]:
    normalized: list[str] = []
    for value in values or []:
        text = _normalize_text_item(value)
        if text is not None:
            normalized.append(text)
    return normalized


def _build_canonical_list(raw_values: list[str], field_name: str, config: dict | None) -> list[str]:
    return [_canonicalize_text_item(field_name, raw_value, config) for raw_value in raw_values]


def _dedupe_text_values(values: list[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = value.strip().lower()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        deduped.append(value)
    return deduped


def _dedupe_canonical_values(values: list[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = value.strip().lower()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        deduped.append(normalized)
    return deduped


def _normalise_confidence(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        numeric = float(value)
        if 0.0 <= numeric <= 1.0:
            return numeric
    return None


def _canonical_from_entities(entities: list[SkillEntity]) -> list[str]:
    seen: set[str] = set()
    canonical_values: list[str] = []
    for entity in entities:
        canonical = str(entity.get("canonical") or "").strip().lower()
        if not canonical or canonical in seen:
            continue
        seen.add(canonical)
        canonical_values.append(canonical)
    return canonical_values


def _is_generic_ai_concept_overreach(raw_text: str, canonical: str) -> bool:
    raw_lower = raw_text.strip().lower()
    canonical_lower = canonical.strip().lower()
    if canonical_lower not in {"genai", "generative ai"}:
        return False
    return "genai" not in raw_lower and "generative ai" not in raw_lower


def _is_allowed_skill_entity(raw_text: str, canonical: str) -> bool:
    raw_lower = raw_text.strip().lower()
    canonical_lower = canonical.strip().lower()
    if not raw_lower or not canonical_lower:
        return False
    if canonical_language_name(canonical_lower).casefold() in _LANGUAGE_CANONICALS:
        return False
    if canonical_lower in _NON_SKILL_CANONICAL_EXACT:
        return False
    if any(marker in raw_lower or marker in canonical_lower for marker in _NON_SKILL_PHRASE_MARKERS):
        return False
    if _is_generic_ai_concept_overreach(raw_text, canonical):
        return False
    return True


def _is_reusable_skill_alias(raw_text: str, canonical: str) -> bool:
    normalized_alias = raw_text.strip().lower()
    normalized_canonical = canonical.strip().lower()
    if not normalized_alias or not normalized_canonical or normalized_alias == normalized_canonical:
        return False
    if len(normalized_alias) > 40:
        return False
    if len(normalized_alias.split()) > 4:
        return False
    if any(char in normalized_alias for char in ",;:()[]{}"):
        return False
    return True


def _normalise_skill_entities(
    raw_entities: list[Any] | None,
    *,
    config: dict | None,
) -> list[SkillEntity]:
    entities: list[SkillEntity] = []
    for raw_entity in raw_entities or []:
        if not isinstance(raw_entity, dict):
            continue
        raw_text = _normalize_text_item(raw_entity.get("raw_text"))
        canonical_raw = _normalize_text_item(raw_entity.get("canonical"))
        if raw_text is None or canonical_raw is None:
            continue
        canonical = _get_skill_synonyms(config).get(canonical_raw.strip().lower(), canonical_raw.strip().lower())
        if not _is_allowed_skill_entity(raw_text, canonical):
            continue
        confidence = _normalise_confidence(raw_entity.get("confidence"))
        entities.append(
            {
                "raw_text": raw_text,
                "canonical": canonical,
                "confidence": confidence if confidence is not None else 1.0,
            }
        )
    return entities


def _build_skill_entities(
    raw_values: list[str],
    field_name: str,
    config: dict | None,
    *,
    raw_entities: list[Any] | None = None,
) -> list[SkillEntity]:
    if field_name not in {"required_skills", "preferred_skills"}:
        return []
    normalized_entities = _normalise_skill_entities(raw_entities, config=config)
    if normalized_entities:
        return normalized_entities
    fallback_entities: list[SkillEntity] = []
    for raw_value in raw_values:
        normalized_alias = raw_value.strip().lower()
        canonical = _canonicalize_text_item(field_name, raw_value, config)
        if not _is_reusable_skill_alias(raw_value, canonical):
            continue
        if not _is_allowed_skill_entity(raw_value, canonical):
            continue
        fallback_entities.append(
            {
                "raw_text": raw_value,
                "canonical": canonical,
                "confidence": 1.0,
            }
        )
    return fallback_entities


def _build_mapping_suggestions(
    *,
    entities: list[SkillEntity],
) -> list[MappingSuggestion]:
    suggestions: list[MappingSuggestion] = []
    seen_pairs: set[tuple[str, str]] = set()
    for entity in entities:
        raw_value = str(entity.get("raw_text") or "")
        canonical = str(entity.get("canonical") or "").strip().lower()
        normalized_alias = raw_value.strip().lower()
        if not _is_reusable_skill_alias(raw_value, canonical):
            continue
        pair = (normalized_alias, canonical)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        suggestions.append(
            {
                "must_have_skill": canonical,
                "matches": True,
                "alias": normalized_alias,
                "canonical": canonical,
                "confidence": float(entity.get("confidence") or 1.0),
            }
        )
    return suggestions

def _build_field_mapping_suggestions(
    *,
    field: str,
    alias_raw: str | None,
    canonical_raw: str | None,
    config: dict | None = None,
) -> list[FieldMappingSuggestion]:
    alias = str(alias_raw or "").strip().lower()
    canonical = str(canonical_raw or "").strip().lower()
    map_key = "domain_alias_map" if field == "domain" else "role_family_alias_map"
    alias_map = (config or {}).get(map_key)
    if isinstance(alias_map, dict):
        canonical = str(alias_map.get(alias) or canonical).strip().lower()
    if field == "role_family":
        role_taxonomy = (config or {}).get("role_taxonomy") or {}
        known_families: set[str] = set()
        if isinstance(role_taxonomy, dict):
            for family in list((role_taxonomy.get("role_family_neighbors") or {}).keys()):
                normalized = str(family).strip().lower()
                if normalized:
                    known_families.add(normalized)
        if alias and known_families and canonical == alias:
            underscore_candidate = re.sub(r"\s+", "_", alias)
            if underscore_candidate in known_families:
                canonical = underscore_candidate
        if alias == canonical and "_" in alias:
            alias = alias.replace("_", " ")
    if not alias or not canonical or alias == canonical:
        return []
    return [
        {
            "field": field,
            "alias": alias,
            "canonical": canonical,
            "confidence": 1.0,
            "matches": True,
        }
    ]


def _build_array_companions(
    *,
    field_name: str,
    raw_values: list[str],
    config: dict | None,
    raw_entities: list[Any] | None = None,
) -> dict[str, Any]:
    companions: dict[str, Any] = {field_name: raw_values}
    if field_name in _CANONICAL_SKILL_FIELDS:
        skill_entities = _build_skill_entities(
            raw_values,
            field_name,
            config,
            raw_entities=raw_entities,
        )
        companions[f"{field_name}_canonical"] = _canonical_from_entities(skill_entities)
        singular_prefix = "required_skill" if field_name == "required_skills" else "preferred_skill"
        companions[f"{singular_prefix}_entities"] = skill_entities
    return companions


class RequiredSkillsDisplay(TypedDict):
    values: list[str]
    source: str | None


def _parse_required_skill_entities_payload(row: dict[str, Any]) -> list[dict[str, Any]]:
    entities = row.get("required_skill_entities")
    if isinstance(entities, list):
        return [entity for entity in entities if isinstance(entity, dict)]
    raw_json = row.get("required_skill_entities_json")
    if not isinstance(raw_json, str) or not raw_json.strip():
        return []
    try:
        payload = json.loads(raw_json)
    except (TypeError, ValueError):
        return []
    if not isinstance(payload, list):
        return []
    return [entity for entity in payload if isinstance(entity, dict)]


def _is_concise_required_skill_value(value: str) -> bool:
    candidate = str(value or "").strip()
    if not candidate:
        return False
    if len(candidate) > _VERBOSE_REQUIRED_SKILL_MAX_LEN:
        return False
    if ". " in candidate or ":" in candidate or ";" in candidate:
        return False
    if candidate.count(",") >= 2:
        return False
    if "(" in candidate and ")" in candidate and len(candidate) > 60:
        return False
    return True


def _display_values_from_required_skill_entities(row: dict[str, Any]) -> list[str]:
    display_values: list[str] = []
    seen: set[str] = set()
    for entity in _parse_required_skill_entities_payload(row):
        raw_text = str(entity.get("raw_text") or "").strip()
        canonical = str(entity.get("canonical") or "").strip()
        preferred = raw_text if _is_concise_required_skill_value(raw_text) else canonical
        fallback = canonical if preferred == raw_text else raw_text
        for candidate in (preferred, fallback):
            normalized = candidate.strip().lower()
            if not candidate or not normalized or normalized in seen:
                continue
            seen.add(normalized)
            display_values.append(candidate)
            break
    return display_values


def derive_required_skills_display(row: dict[str, Any]) -> RequiredSkillsDisplay:
    required_skills = _normalize_array_values(
        row.get("required_skills") if isinstance(row.get("required_skills"), list) else []
    )
    entity_values = _display_values_from_required_skill_entities(row)
    if required_skills and all(_is_concise_required_skill_value(value) for value in required_skills):
        return {"values": required_skills, "source": "required_skills"}
    if entity_values:
        return {"values": entity_values, "source": "required_skill_entities"}
    if required_skills:
        return {"values": required_skills, "source": "required_skills"}
    tech_stack = _normalize_array_values(row.get("tech_stack") if isinstance(row.get("tech_stack"), list) else [])
    if tech_stack:
        return {"values": tech_stack, "source": "tech_stack"}
    keywords = _normalize_array_values(row.get("keywords") if isinstance(row.get("keywords"), list) else [])
    if keywords:
        return {"values": keywords, "source": "keywords"}
    return {"values": [], "source": None}


def _clean_description_skill_candidate(raw_value: str) -> str:
    cleaned = raw_value.strip()
    cleaned = _DESCRIPTION_REQUIREMENT_PREFIX_RE.sub("", cleaned)
    cleaned = _DESCRIPTION_TRAILING_CONTEXT_RE.sub("", cleaned)
    return cleaned.strip(" -–—:;,.()[]{}")


def _looks_like_description_skill_candidate(candidate: str) -> bool:
    words = re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ0-9+#./&-]+", candidate)
    if not words or len(words) > 4 or ". " in candidate or "(" in candidate or ")" in candidate:
        return False
    lowered = candidate.lower()
    if any(
        marker in lowered
        for marker in (
            "arbeitsweise",
            "priorit",
            "stakeholder",
            "coordinat",
            "set ",
            "setzen",
            "support",
        )
    ):
        return False
    if len(words) == 1:
        token = words[0]
        return bool(re.search(r"[A-Z0-9+#/&-]", token))
    return candidate[0].isupper()


def _parse_description_skill_list(value: str, config: dict | None) -> tuple[list[str], list[str], str]:
    text = _SKILL_SLASH_RE.sub(
        lambda match: "|" if match.group() == "/" else match.group(), value
    )
    parts = [
        _clean_description_skill_candidate(raw)
        for raw in _DESCRIPTION_LIST_SPLIT_RE.split(text)
        if raw.strip()
    ]
    candidates = [
        part for part in parts
        if _looks_like_description_skill_candidate(part)
        and _is_allowed_skill_entity(part, _canonicalize_text_item("required_skills", part, config))
    ]
    return parts, candidates, text


def _is_optional_skill_heading(heading: str) -> bool:
    heading = heading.strip()
    return bool(_DESCRIPTION_OPTIONAL_SKILL_HEADING_RE.fullmatch(heading) or (
        _OPTIONAL_SKILL_RE.search(heading) and _DESCRIPTION_REQUIREMENT_MARKER_RE.search(heading)
    ))


def _is_skill_qualification_prefix(prefix: str, inherited_scope: str | None) -> bool:
    prefix = prefix.strip()
    heading, delimiter, _ = prefix.partition(":")
    scoped_heading = (
        bool(_EXPLICIT_REQUIRED_SKILL_HEADING_RE.fullmatch(heading.strip()) or _is_optional_skill_heading(heading))
        if delimiter else inherited_scope is not None
    )
    return scoped_heading or bool(
        _DESCRIPTION_REQUIREMENT_PREFIX_RE.match(prefix)
        or (delimiter and _DESCRIPTION_REQUIREMENT_PREFIX_RE.fullmatch(heading.strip() + " "))
        or _DESCRIPTION_QUALIFICATION_PREFIX_RE.match(prefix)
        or (_OPTIONAL_SKILL_RE.search(prefix) and _DESCRIPTION_REQUIREMENT_MARKER_RE.search(prefix))
    )


def _description_skill_signals(
    description: str, config: dict | None,
) -> tuple[list[str], list[str], set[str]]:
    """Infer skill signals from complete lists, never fragments of prose."""
    required: list[str] = []
    hints: list[str] = []
    nonmandatory_keys: set[str] = set()
    heading_scope: str | None = None
    for raw_segment in _DESCRIPTION_SEGMENT_SPLIT_RE.split(description):
        inherited_scope = heading_scope
        segment = raw_segment.strip(" -\u2013\u2014\t")
        if not segment:
            continue
        heading, delimiter, body = segment.partition(":")
        optional_marker = bool(_OPTIONAL_SKILL_RE.search(segment))
        if delimiter:
            explicit_required = bool(_EXPLICIT_REQUIRED_SKILL_HEADING_RE.fullmatch(heading.strip()))
            # Scope applies both to the inline body and to following list items.
            heading_scope = "required" if explicit_required else "optional" if _is_optional_skill_heading(heading) else None
            if not body.strip():
                continue
        optional = optional_marker or heading_scope == "optional"
        list_qualification = optional or heading_scope or _DESCRIPTION_REQUIREMENT_MARKER_RE.search(segment)
        has_examples = bool(_DESCRIPTION_EXAMPLE_LIST_RE.search(segment))
        if not list_qualification and not has_examples:
            continue
        # Qualification scope is local to the example's own clause. Only
        # complete, independently qualified lists can supply new hints.
        clauses = None
        if has_examples:
            clauses = list(_description_qualification_clauses(segment))
            for clause, new_clause in clauses:
                local_scope = None if new_clause else inherited_scope
                for example in _DESCRIPTION_EXAMPLE_LIST_RE.finditer(clause):
                    if not _is_skill_qualification_prefix(clause[:example.start()], local_scope):
                        continue
                    text = _DESCRIPTION_EXAMPLE_SUFFIX_RE.sub("", example.group(1).strip())
                    example_parts, example_candidates, _ = _parse_description_skill_list(text, config)
                    if example_candidates and len(example_candidates) == len(example_parts):
                        hints.extend(example_candidates)
                        nonmandatory_keys.update(
                            _canonicalize_text_item("required_skills", part, config) for part in example_candidates
                        )

        if not list_qualification:
            continue
        skill_text = body if delimiter else segment
        parts, candidates, normalized_list = _parse_description_skill_list(skill_text, config)
        alternative = bool(_ALTERNATIVE_SKILL_RE.search(normalized_list))
        required_list = heading_scope == "required" and not (optional or alternative)
        if len(candidates) != len(parts) or not candidates:
            # A segment mixing a complete optional list with unrelated prose
            # may fail the whole-list check. Recheck each qualified clause;
            # only complete local lists may contribute new preferred skills.
            # Partial lists can only demote already-extracted requirements.
            if optional or alternative:
                if clauses is None:
                    clauses = list(_description_qualification_clauses(segment))
                for clause, new_clause in clauses:
                    local_scope = None if new_clause else inherited_scope
                    if not _is_skill_qualification_prefix(clause, local_scope):
                        continue
                    local_heading, local_delimiter, local_body = clause.partition(":")
                    local_parts, local_candidates, local_text = _parse_description_skill_list(local_body if local_delimiter else clause, config)
                    local_optional = bool(_OPTIONAL_SKILL_RE.search(clause)) or (
                        _is_optional_skill_heading(local_heading) if local_delimiter else local_scope == "optional"
                    )
                    if local_optional or _ALTERNATIVE_SKILL_RE.search(local_text):
                        # Only a heading or removable requirement prefix gives
                        # this fallback a standalone list structure. A short
                        # capitalized qualification sentence is not itself a
                        # skill, even if the generic candidate filter accepts it.
                        if local_delimiter:
                            standalone_list = _is_skill_qualification_prefix(local_heading + ":", None)
                        else:
                            standalone_list = local_scope is not None or bool(
                                _DESCRIPTION_REQUIREMENT_PREFIX_RE.match(clause.strip())
                            )
                        if (
                            standalone_list and local_candidates
                            and len(local_candidates) == len(local_parts)
                            and not any(
                                _OPTIONAL_SKILL_RE.search(part) or _DESCRIPTION_REQUIREMENT_MARKER_RE.search(part)
                                or _DESCRIPTION_LOCAL_QUALIFIER_RE.search(part)
                                for part in local_candidates
                            )
                        ):
                            hints.extend(local_candidates)
                        nonmandatory_keys.update(
                            _canonicalize_text_item("required_skills", part, config) for part in local_candidates
                        )
            heading_scope = None
            continue
        if required_list:
            required.extend(candidates)
        else:
            hints.extend(candidates)
            if optional or alternative:
                nonmandatory_keys.update(
                    _canonicalize_text_item("required_skills", part, config) for part in candidates
                )
    return _dedupe_text_values(required), _dedupe_text_values(hints), nonmandatory_keys


def _text_fact_list(value: Any) -> list[str]:
    return [item.strip() for item in value if isinstance(item, str) and item.strip()] if isinstance(value, list) else []


_METADATA_ROLE_WORDS = frozenset({"student", "students", "studierende", "studierender", "studierendes", "werkstudent", "werkstudenten", "intern", "interns", "praktikant", "praktikanten", "skills", "your skills", "deine skills"})
_SKILL_CONFIDENCE_PREFIX = re.compile(r"^(?:confident(?:\s+use)?\s+(?:in|of|with)|proficie[nc]\w*\s+in|sicherer\s+umgang\s+mit|gute\s+kenntnisse\s+(?:in|mit))\s+", re.I)
_SKILL_OPTIONAL_SUFFIX = re.compile(r"\s+(?:skills?\s+(?:are|is)\s+(?:advantageous|preferred|a\s+plus)|kenntnisse\s+(?:sind\s+)?(?:von\s+vorteil|wünschenswert)|von\s+vorteil|wünschenswert|is\s+a\s+plus)$", re.I)
_EXPERIENCE_ENVIRONMENT = re.compile(r"\b(?:dynamisch\w*\s+umfeld|dynamic\s+environment|beruflich\w*\s+umfeld|business\s+environment)\b", re.I)


def _technical_skill_key(value: str, config: dict | None) -> str:
    text = _SKILL_CONFIDENCE_PREFIX.sub("", value.strip())
    text = _SKILL_OPTIONAL_SUFFIX.sub("", text)
    return _canonicalize_text_item("required_skills", text, config)


def _collapse_optional_experience_examples(values: list[str], description: str) -> list[str]:
    """Keep a single optional experience criterion, not four example industries."""
    result = list(values)
    for match in _DESCRIPTION_EXAMPLE_LIST_RE.finditer(description):
        # A domain example list is not a technical skill list. Restrict this
        # repair to explicit optional experience in an environment and require
        # the listed raw skills to correspond to actual examples.
        prefix = description[max(0, match.start() - 260):match.start()]
        prefix = re.split(r"[.!?;\n]", prefix)[-1].strip()
        if not (_OPTIONAL_SKILL_RE.search(prefix) and _EXPERIENCE_ENVIRONMENT.search(prefix)
                and re.search(r"\b(?:erfahrung\w*|experience)\b", prefix, re.I)):
            continue
        examples = {comparison_key(part) for part in re.split(r",|\s+(?:or|oder)\s+", match.group(1)) if part.strip()}
        matched = [item for item in result if comparison_key(item) in examples]
        if len(matched) >= 2:
            result = [item for item in result if item not in matched]
            result.append(f"{prefix} {match.group(0)}")
    return _dedupe_text_values(result)


def _clean_skill_values(
    required: list[str], preferred: list[str], language_requirements: list[dict[str, Any]],
    required_entities: list[Any], config: dict | None, *, source_description: str = "",
) -> tuple[list[str], list[str]]:
    def eligible(value: str) -> bool:
        return comparison_key(value) not in _METADATA_ROLE_WORDS and not is_language_skill_fragment(value, language_requirements)

    required = [value for value in required if eligible(value)]
    preferred = [value for value in preferred if eligible(value)]
    required_keys = {_technical_skill_key(value, config) for value in required}
    # Model-extracted entities retain exact sub-concepts of required phrases
    # such as Excel OR Google Sheets. They must not count again as preferred.
    for entity in required_entities:
        if isinstance(entity, Mapping) and eligible(str(entity.get("raw_text") or "")):
            for key in (entity.get("raw_text"), entity.get("canonical")):
                if isinstance(key, str) and key.strip() and any(
                    re.search(rf"(?<!\w){re.escape(comparison_key(key))}(?!\w)", comparison_key(item)) or
                    _technical_skill_key(key, config) == _technical_skill_key(item, config)
                    for item in required
                ):
                    required_keys.add(_technical_skill_key(key, config))
    preferred = _collapse_optional_experience_examples(preferred, source_description)
    # Preserve the shorter, already-present concept when its optional-scope
    # suffix duplicates another preferred value, e.g. SQL / SQL skills are advantageous.
    preferred_keys = {_technical_skill_key(value, config) for value in preferred if not _SKILL_OPTIONAL_SUFFIX.search(value)}
    preferred = [value for value in preferred if _technical_skill_key(value, config) not in required_keys
                 and not (_SKILL_OPTIONAL_SUFFIX.search(value) and _technical_skill_key(value, config) in preferred_keys)]
    return _dedupe_text_values(required), _dedupe_text_values(preferred)


def _repair_required_skill_signal(
    row: dict[str, Any], config: dict | None, *, source_description: str = "",
) -> dict[str, Any]:
    repaired = dict(row)
    original_required = _text_fact_list(repaired.get("required_skills"))
    original_preferred = _text_fact_list(repaired.get("preferred_skills"))
    explicit, hints, nonmandatory_keys = _description_skill_signals(source_description, config)
    explicit_keys = set(_build_canonical_list(explicit, "required_skills", config))
    demoted_keys = nonmandatory_keys - explicit_keys
    demoted = [item for item in original_required if _canonicalize_text_item("required_skills", item, config) in demoted_keys]
    required = _dedupe_text_values([
        *[item for item in original_required if item not in demoted],
        *explicit,
    ])
    required_keys = set(_build_canonical_list(required, "required_skills", config))
    def new_hint(item: str) -> bool:
        if _canonicalize_text_item("required_skills", item, config) in required_keys:
            return False
        key = comparison_key(_SKILL_OPTIONAL_SUFFIX.sub("", item))
        # Avoid appending fragments of an already retained complete preference
        # (restored HTML boundaries may expose more candidate hint fragments).
        return bool(key) and not any(re.search(rf"(?<!\w){re.escape(key)}(?!\w)", comparison_key(existing))
                                     for existing in original_preferred)

    preferred = _dedupe_text_values([
        *original_preferred,
        *demoted,
        *[item for item in hints if new_hint(item)],
    ])
    language_requirements = repaired.get("language_requirements") or []
    required, preferred = _clean_skill_values(
        required, preferred, language_requirements, repaired.get("required_skill_entities") or [], config,
        source_description=source_description,
    )
    required_skill_quotes = [str(span.get("text") or "") for clause in repaired.get("mandatory_clauses") or []
                             if clause.get("required") is True and clause.get("source_grounding") == "verified"
                             and clause.get("clause_type") == "required_skill" and not clause.get("compound_operator")
                             for span in clause.get("source_spans", []) if span.get("start") is not None]
    # The required OR alternatives belong in the required graph, not in the
    # optional skills list merely because alternatives aren't flat requirements.
    def duplicates_required_quote(value: str) -> bool:
        key = _technical_skill_key(value, config)
        # A plain named concept may be nested inside a verified required
        # phrase, e.g. KPI-Definition and Performance-Messung. Keep a separate
        # optional occurrence if the source explicitly states one elsewhere.
        for quote in required_skill_quotes:
            if _OPTIONAL_SKILL_RE.search(quote):
                continue
            exact = key == _technical_skill_key(quote, config)
            atom = len(value.split()) <= 3 and bool(_source_quote_pattern(value).search(quote))
            if not exact and not atom:
                continue
            distinct_preferred = any(_source_quote_pattern(value).search(line) and _OPTIONAL_SKILL_RE.search(line)
                                     and not _source_quote_pattern(quote).search(line)
                                     for line in source_description.splitlines())
            if not distinct_preferred:
                return True
        return False

    preferred = [value for value in preferred if not duplicates_required_quote(value)]
    for field, entity_field, values, previous in (
        ("required_skills", "required_skill_entities", required, original_required),
        ("preferred_skills", "preferred_skill_entities", preferred, original_preferred),
    ):
        canonical_field = f"{field}_canonical"
        entities = repaired.get(entity_field)
        entities = list(entities) if isinstance(entities, list) else []
        if values != previous or (values and not entities):
            entities = [entity for entity in entities if isinstance(entity, Mapping)
                        and any(comparison_key(entity.get("raw_text", "")) in comparison_key(value) for value in values)
                        and not is_language_skill_fragment(str(entity.get("raw_text") or ""), language_requirements)]
            entities = _build_skill_entities(values, field, config, raw_entities=entities)
        canonical = _text_fact_list(repaired.get(canonical_field))
        if values != previous:
            canonical = _dedupe_canonical_values(_build_canonical_list(values, field, config))
        elif not canonical:
            canonical = _canonical_from_entities(_normalise_skill_entities(entities, config=config))
            if not canonical and values:
                canonical = _dedupe_canonical_values(_build_canonical_list(values, field, config))
        entities = [entity for entity in entities if isinstance(entity, Mapping)
                    and not is_language_skill_fragment(str(entity.get("raw_text") or ""), language_requirements)
                    and comparison_key(entity.get("raw_text", "")) not in _METADATA_ROLE_WORDS]
        repaired.update({field: values, entity_field: entities, canonical_field: canonical})
    surviving_values = [*repaired["required_skills"], *repaired["preferred_skills"]]
    surviving_entities = [*repaired.get("required_skill_entities", []), *repaired.get("preferred_skill_entities", [])]
    surviving_aliases = {comparison_key(value) for value in surviving_values}
    surviving_aliases.update(comparison_key(entity.get("raw_text", "")) for entity in surviving_entities)
    existing_suggestions = [suggestion for suggestion in repaired.get("mapping_suggestions") or []
                            if isinstance(suggestion, Mapping) and comparison_key(suggestion.get("alias", "")) in surviving_aliases]
    built = _build_mapping_suggestions(entities=surviving_entities)
    known_pairs = {(item.get("alias"), item.get("canonical")) for item in existing_suggestions}
    repaired["mapping_suggestions"] = [*existing_suggestions, *(item for item in built if (item.get("alias"), item.get("canonical")) not in known_pairs)]
    return repaired


def _invalid_array_diagnostics(raw: Mapping[str, Any]) -> list[str]:
    return [
        f"coercion_warning:{field}:invalid_array_items"
        for field in sorted(_ARRAY_FIELDS)
        if (value := raw.get(field)) is not None
        and (not isinstance(value, list) or any(not isinstance(item, str) for item in value))
    ]


def _has_description_backed_location(value: Any, description: str) -> bool:
    """Count only extracted components with a matching description witness."""
    fact = _fact_mapping(value)
    if not fact:
        return False
    components = [
        " ".join(component.casefold().split())
        for field in ("city", "region", "country", "remote_scope_value")
        if (component := _fact_text(fact.get(field)))
    ]
    if not components:
        return False
    witnesses = [
        item["text"] for item in _canonical_evidence(fact.get("evidence"))
        if item["source_field"] == "description"
    ]
    if not witnesses:
        return False
    source = " ".join(description.casefold().split())
    for witness in witnesses:
        quote = " ".join(witness.casefold().split())
        if quote and quote in source and any(
            re.search(rf"(?<!\w){re.escape(component)}(?!\w)", quote)
            for component in components
        ):
            return True
    return False


def _is_semantically_blank_enrichment_row(row: dict[str, Any]) -> bool:
    # Sparse does not mean empty: a valid license, work constraint, education or
    # language fact can be the only useful structured result for a short listing.
    if row.get("actual_location_description_backed") is True:
        return False
    if any(_text_fact_list(row.get(field)) for field in _ARRAY_FIELDS):
        return False
    for field in ("required_skill_entities", "preferred_skill_entities"):
        entries = row.get(field)
        if isinstance(entries, list) and any(
            isinstance(item, dict) and _fact_text(item.get("raw_text")) and _fact_text(item.get("canonical"))
            for item in entries
        ):
            return False
    languages = row.get("language_requirements")
    if isinstance(languages, list) and any(
        isinstance(item, dict) and _fact_text(item.get("language")) for item in languages
    ):
        return False
    clauses = row.get("mandatory_clauses")
    if isinstance(clauses, list) and any(
        isinstance(item, dict) and _fact_text(item.get("value"))
        and item.get("source_grounding") != "unverified"
        and isinstance(item.get("source_spans"), list)
        and any(
            isinstance(span, dict) and isinstance(span.get("start"), int)
            and isinstance(span.get("end"), int) and span["end"] > span["start"]
            for span in item["source_spans"]
        )
        for item in clauses
    ):
        return False
    if any(_fact_text(row.get(field)) for field in ("location_type", "seniority", "job_family", "domain")):
        return False
    bounds = normalize_experience_bounds(row.get("years_experience_min"), row.get("years_experience_max"))
    return bounds["min"] is None and bounds["max"] is None


def normalize_experience_bounds(min_value: Any, max_value: Any) -> dict[str, Any]:
    """Normalize optional experience bounds without creating synthetic requirements."""
    diagnostics: list[str] = []

    def parse(value: Any, label: str) -> int | float | None:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if isinstance(value, bool):
            diagnostics.append(f"{label}:invalid_bound")
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            diagnostics.append(f"{label}:invalid_bound")
            return None
        if not math.isfinite(number) or number < 0:
            diagnostics.append(f"{label}:invalid_bound")
            return None
        if number == 0:
            diagnostics.append(f"{label}:zero_bound_ignored")
            return None
        return int(number) if number.is_integer() else number

    minimum = parse(min_value, "min")
    maximum = parse(max_value, "max")
    if minimum is not None and maximum is not None and minimum > maximum:
        minimum = maximum = None
        diagnostics.append("inverted_range")
    return {"min": minimum, "max": maximum, "diagnostics": diagnostics}


def normalize_experience_bounds_in_job(job: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(job)
    bounds = normalize_experience_bounds(job.get("years_experience_min"), job.get("years_experience_max"))
    normalized["years_experience_min"] = bounds["min"]
    normalized["years_experience_max"] = bounds["max"]
    if bounds["diagnostics"]:
        normalized["experience_bounds_diagnostics"] = list(bounds["diagnostics"])
    return normalized


def _coerce_field(key: str, value: Any, config: dict | None = None) -> Any:
    """Coerce a raw LLM value to its canonical Python type."""
    if key in _ARRAY_FIELDS:
        if value is None or not isinstance(value, list):
            return []
        return _text_fact_list(value)

    if key == "mandatory_clauses":
        return value if isinstance(value, list) else []

    if key == "location_type":
        return _normalize_enum(value, _get_valid_location_types(config))

    if key == "seniority":
        return _normalise_enrichment_seniority(value, config)

    if key in ("years_experience_min", "years_experience_max"):
        return normalize_experience_bounds(value, None)["min"]

    if key in ("job_family", "domain"):
        if isinstance(value, str) and value.strip():
            return value.lower().strip()
        return None

    return value


# ── Pydantic model for structured output ─────────────────────────────────────

class ExtractionEvidenceOutput(_BaseModel):
    source_field: str
    text: str


class ActualLocationOutput(_BaseModel):
    raw_text: str | None = None
    city: str | None = None
    region: str | None = None
    country: str | None = None
    remote_scope: str | None = None
    remote_scope_value: str | None = None
    evidence: list[ExtractionEvidenceOutput] = _Field(default_factory=list)


class LanguageRequirementOutput(_BaseModel):
    language: str | None = None
    expected_level: str | None = None
    qualitative_level: str | None = None
    requirement_type: str | None = None
    evidence: list[ExtractionEvidenceOutput] = _Field(default_factory=list)


_REMOTE_SCOPES = frozenset(
    {"unrestricted", "city", "region", "country", "unknown", "not_applicable"}
)
_LANGUAGE_LEVEL_RANK = {
    "unspecified": -1,
    "a1": 0,
    "a2": 1,
    "b1": 2,
    "b2": 3,
    "c1": 4,
    "c2": 5,
    "native": 6,
}
_LANGUAGE_REQUIREMENT_RANK = {"unspecified": 0, "preferred": 1, "required": 2}
_EVIDENCE_SOURCE_FIELDS = frozenset(
    {"location", "description", "title", "provider_component"}
)


def _fact_mapping(value: Any) -> dict[str, Any] | None:
    if isinstance(value, _BaseModel):
        return value.model_dump(mode="python")
    if isinstance(value, dict):
        return value
    return None


def _fact_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = normalize_display_text(value)
    return normalized or None


def _canonical_evidence(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    evidence_by_key: dict[tuple[str, str], dict[str, str]] = {}
    for raw_item in value[:8]:
        item = _fact_mapping(raw_item)
        if item is None:
            continue
        source_field = comparison_key(item.get("source_field", ""))
        text_value = _fact_text(item.get("text"))
        if source_field not in _EVIDENCE_SOURCE_FIELDS or text_value is None:
            continue
        evidence_by_key[(source_field, text_value)] = {
            "source_field": source_field,
            "text": text_value[:500],
        }
    return [evidence_by_key[key] for key in sorted(evidence_by_key)]


def _canonical_actual_location(
    value: Any,
    source_location: Any = None,
) -> dict[str, Any]:
    raw = _fact_mapping(value) or {}
    source = source_location if isinstance(source_location, dict) else {}
    invalid = value is not None and _fact_mapping(value) is None

    normalized: dict[str, str | None] = {}
    for field_name, source_name in (
        ("city", "city_raw"),
        ("region", "region_raw"),
        ("country", "country_raw"),
    ):
        if field_name in raw and raw[field_name] is not None and not isinstance(raw[field_name], str):
            invalid = True
        normalized[field_name] = _fact_text(raw.get(field_name)) or _fact_text(source.get(source_name))

    raw_text = _fact_text(raw.get("raw_text")) or _fact_text(source.get("raw_text")) or ""
    remote_scope_raw = comparison_key(raw.get("remote_scope", ""))
    if remote_scope_raw and remote_scope_raw not in _REMOTE_SCOPES:
        invalid = True
        remote_scope = "unknown"
    else:
        remote_scope = remote_scope_raw or "unknown"
    remote_scope_value = _fact_text(raw.get("remote_scope_value"))
    evidence = _canonical_evidence(raw.get("evidence"))
    source_text = _fact_text(source.get("raw_text"))
    if source_text:
        source_evidence = {
            "source_field": "provider_component",
            "text": source_text[:500],
        }
        if source_evidence not in evidence:
            evidence.append(source_evidence)
            evidence.sort(key=lambda item: (item["source_field"], item["text"]))

    has_components = any(normalized.values())
    has_remote_truth = remote_scope in {"unrestricted", "city", "region", "country"}
    has_any = bool(raw_text or has_components or has_remote_truth or evidence)
    if not has_any:
        extraction_status = "unknown"
    elif invalid or not (has_components or has_remote_truth):
        extraction_status = "partial"
    else:
        extraction_status = "complete"
    return {
        "raw_text": raw_text,
        "city": normalized["city"],
        "region": normalized["region"],
        "country": normalized["country"],
        "remote_scope": remote_scope,
        "remote_scope_value": remote_scope_value,
        "extraction_status": extraction_status,
        "evidence": evidence,
        "extraction_version": ACTUAL_LOCATION_EXTRACTION_VERSION,
    }


def _ground_language_quotes(evidence: list[dict[str, str]], language: str, source: str) -> tuple[list[dict[str, str]], bool]:
    """Use exact description quotations. Only repair an elided/coordinated quote
    when a unique, closely corresponding source clause explicitly names language.
    If evidence is unanchored, retain the requirement as partial, without inventing
    proficiency or asserting a quotation which wasn't in the source.
    """
    if not source:
        return evidence, False
    grounded: list[dict[str, str]] = []
    incomplete = False
    for item in evidence:
        quote = item["text"]
        if item["source_field"] != "description":
            grounded.append(item)
            continue
        matches = list(_source_quote_pattern(quote).finditer(source)) if quote else []
        if matches:
            match = matches[0]
            exact = match.group(0)
            # A quoted bare second conjunct may have lost the shared modifier.
            # Expand only to a short source clause containing both languages,
            # bounded by punctuation or a line break, and with an identifiable
            # qualitative modifier for this language.
            if len(matches) == 1 and qualitative_language_level(exact, language) == "unspecified":
                left = max(source.rfind(char, 0, match.start()) for char in ".!?;\n") + 1
                ends = [i for char in ".!?;\n" if (i := source.find(char, match.end())) >= 0]
                right = min(ends) if ends else len(source)
                candidate = source[left:right].strip()
                if (len(candidate) <= 500 and multiple_languages_mentioned(candidate)
                        and re.search(r"\b(?:und|and|oder|or|sowie)\b|&", candidate, re.I)
                        and qualitative_language_level(candidate, language) != "unspecified"):
                    exact = candidate
            grounded.append({"source_field": "description", "text": exact})
            continue
        # A source-supported coordinated clause may elide the shared German
        # suffix or split the English/German quote. Compare significant stem
        # tokens and demand exactly one matching source segment; do not use a
        # generic fuzzy match across the whole job.
        original_tokens = set(re.findall(r"\w{4,}", comparison_key(quote)))
        candidates: list[str] = []
        for raw in re.split(r"[;\n]|[.!?](?=\s|$)", source):
            candidate = raw.strip()
            if not candidate or len(candidate) > 500 or not language_mentioned(candidate, language):
                continue
            if not multiple_languages_mentioned(candidate) or not re.search(r"\b(?:und|and|oder|or|sowie)\b|&", candidate, re.I):
                continue
            # Coordinate only explicitly language-related evidence, requiring
            # the same qualification/knowledge wording in addition to the name.
            stems = set(re.findall(r"\w{4,}", comparison_key(candidate)))
            common = original_tokens & stems
            comparable = (
                len(common) >= 2 and len(common) / max(1, len(original_tokens)) >= 0.5
            ) or (len(common) >= 1 and re.search(r"(?:kenntnis|kommunizier|kommunikationsst|fluenc|language skills)", quote, re.I)
                  and re.search(r"(?:kenntnis|kommunizier|kommunikationsst|fluenc|language skills)", candidate, re.I)
                  and any(re.search(r"\b" + re.escape(token) + r"\b", candidate, re.I)
                          for token in original_tokens if token not in {"deutsch", "englisch", "english", "german"}))
            if comparable:
                candidates.append(candidate)
        candidates = list(dict.fromkeys(candidates))
        if len(candidates) == 1:
            grounded.append({"source_field": "description", "text": candidates[0]})
        else:
            incomplete = True
    return grounded, incomplete


def _canonical_language_requirements(value: Any, *, source_description: str = "") -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for raw_item in value:
        item = _fact_mapping(raw_item)
        if item is None:
            continue
        language = _fact_text(item.get("language"))
        if language is None:
            continue
        language = canonical_language_name(language)
        language_key = comparison_key(language)
        evidence = _canonical_evidence(item.get("evidence"))
        evidence, incomplete_evidence = _ground_language_quotes(evidence, language, source_description)
        if school_subject_evidence_only(evidence):
            continue
        requirement_type_raw = comparison_key(item.get("requirement_type", "unspecified"))
        expected_level_raw = comparison_key(item.get("expected_level", "unspecified"))
        is_valid_type = requirement_type_raw in _LANGUAGE_REQUIREMENT_RANK
        is_valid_level = expected_level_raw in _LANGUAGE_LEVEL_RANK
        requirement_type = requirement_type_raw if is_valid_type else "unspecified"
        expected_level = expected_level_raw if is_valid_level else "unspecified"
        qualitative = qualitative_language_level(evidence, language)
        range_minimum = attested_cefr_range_minimum(evidence, language)
        if range_minimum is not None:
            # The exact source quote, not the model's scalar or range string,
            # provides a conservative lower threshold for ranking.
            expected_level = range_minimum
            is_valid_level = True
            if attested_cefr_range_is_preferred(evidence, language):
                requirement_type = "preferred"
                is_valid_type = True
        # Do not silently convert qualitative proficiency into an exact CEFR
        # threshold on the model's authority alone. The evaluator can treat
        # the source wording conservatively without fabricating a level.
        if (range_minimum is None and expected_level not in {"unspecified", "native"}
                and not explicit_language_level(evidence, language, expected_level)):
            expected_level = "unspecified"
            is_valid_level = is_valid_level and qualitative != "unspecified"
        if expected_level == "native" and qualitative != "native":
            expected_level = "unspecified"
            is_valid_level = False
        group = grouped.setdefault(
            (language_key, requirement_type),
            {
                "language": language,
                "requirement_type": requirement_type,
                "expected_level": expected_level,
                "invalid": False,
                "evidence": [],
            },
        )
        if language < group["language"]:
            group["language"] = language
        if _LANGUAGE_REQUIREMENT_RANK[requirement_type] > _LANGUAGE_REQUIREMENT_RANK[group["requirement_type"]]:
            group["requirement_type"] = requirement_type
        if _LANGUAGE_LEVEL_RANK[expected_level] > _LANGUAGE_LEVEL_RANK[group["expected_level"]]:
            group["expected_level"] = expected_level
        group["invalid"] = bool(group["invalid"] or incomplete_evidence or not is_valid_type or not is_valid_level or item.get("extraction_status") == "partial")
        group["evidence"].extend(evidence)

    canonical: list[dict[str, Any]] = []
    for language_key, requirement_type in sorted(grouped, key=lambda item: (item[0], item[1])):
        group = grouped[(language_key, requirement_type)]
        evidence_by_key = {
            (item["source_field"], item["text"]): item
            for item in group["evidence"]
        }
        unique_evidence = [evidence_by_key[key] for key in sorted(evidence_by_key)]
        qualitative = qualitative_language_level(unique_evidence, group["language"])
        canonical.append(
            {
                "language": group["language"],
                "expected_level": group["expected_level"],
                "requirement_type": group["requirement_type"],
                "extraction_status": "partial" if group["invalid"] else "complete",
                "evidence": unique_evidence,
                **({"qualitative_level": qualitative} if qualitative != "unspecified" else {}),
                "extraction_version": LANGUAGE_REQUIREMENT_EXTRACTION_VERSION,
            }
        )
    for indices in language_alternative_group(canonical):
        identifier = hashlib.sha256("\0".join(canonical[index]["language"] for index in indices).encode("utf-8")).hexdigest()[:16]
        for index in indices:
            canonical[index]["alternative_group_id"] = identifier
    return canonical


def _remove_language_requirements_from_skills(
    values: list[str],
    language_requirements: list[dict[str, Any]],
) -> list[str]:
    return [value for value in values if not is_language_skill_fragment(value, language_requirements)]


class EnrichmentOutput(_BaseModel):
    """Structured extraction output normalized into stage-owned field semantics."""
    required_skills: list[str] = _Field(default_factory=list)
    preferred_skills: list[str] = _Field(default_factory=list)
    required_skill_entities: list[SkillEntityOutput] = _Field(default_factory=list)
    preferred_skill_entities: list[SkillEntityOutput] = _Field(default_factory=list)
    responsibilities: list[str] = _Field(default_factory=list)
    tech_stack: list[str] = _Field(default_factory=list)
    keywords: list[str] = _Field(default_factory=list)
    qualifications: list[str] = _Field(default_factory=list)
    education: list[str] = _Field(default_factory=list)
    certifications: list[str] = _Field(default_factory=list)
    employment_constraints: list[str] = _Field(default_factory=list)
    mandatory_clauses: list[dict[str, Any]] = _Field(default_factory=list)
    location_type: str | None = None
    seniority: str | None = None
    domain: str | None = None
    job_family: str | None = None
    years_experience_min: int | float | None = None
    years_experience_max: int | float | None = None
    actual_location: ActualLocationOutput | None = None
    language_requirements: list[LanguageRequirementOutput] = _Field(default_factory=list)


def _fallback_clause_key(value: str) -> str:
    # Model flat companions often add a sentence-ending full stop (or a colon)
    # not present in the typed value. This key is only used for identifiable
    # generic fallback records, never for distinct explicit occurrences.
    return re.sub(r"\s+", " ", re.sub(r":(?=\s)|[.!?]+$", " ", comparison_key(value))).strip()


def _canonical_mandatory_clause_records(
    clauses: Any,
    fallback_values: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Normalize mandatory facts before they reach scorer budgeting."""
    records: list[dict[str, Any]] = []
    raw_items = list(clauses) if isinstance(clauses, list) else []
    for item in raw_items:
        if isinstance(item, str):
            item = {"clause_type": "mandatory", "value": item}
        if not isinstance(item, dict):
            continue
        value = _normalize_text_item(item.get("value") or item.get("normalized_value"))
        if not value:
            continue
        clause_type = _normalize_text_item(item.get("clause_type")) or "mandatory"
        source_spans: list[dict[str, Any]] = []
        for raw_span in list(item.get("source_spans") or []):
            if not isinstance(raw_span, dict):
                continue
            span_text = _normalize_text_item(raw_span.get("text"))
            if not span_text:
                continue
            start = raw_span.get("start")
            end = raw_span.get("end")
            try:
                start = int(start) if start is not None else None
                end = int(end) if end is not None else None
            except (TypeError, ValueError):
                start, end = None, None
            source_spans.append(
                {
                    "source_field": _normalize_text_item(raw_span.get("source_field")) or "description",
                    "text": span_text,
                    "start": start,
                    "end": end,
                    **({"source_block_id": raw_span["source_block_id"]} if isinstance(raw_span.get("source_block_id"), str) else {}),
                }
            )
        if not source_spans:
            source_text = _normalize_text_item(item.get("source_text") or item.get("text")) or value
            start = item.get("source_start")
            end = item.get("source_end")
            try:
                start = int(start) if start is not None else None
                end = int(end) if end is not None else None
            except (TypeError, ValueError):
                start, end = None, None
            source_spans = [
                {
                    "source_field": "description",
                    "text": source_text,
                    "start": start,
                    "end": end,
                    **({"source_block_id": item["source_block_id"]} if isinstance(item.get("source_block_id"), str) else {}),
                }
            ]
        clause_id = _normalize_text_item(item.get("clause_id")) or hashlib.sha256(
            f"{clause_type}\0{value}\0{source_spans[0]['text']}".encode("utf-8")
        ).hexdigest()[:16]
        operator = str(item.get("compound_operator") or item.get("operator") or "").strip().upper()
        raw_children = item.get("child_occurrence_ids")
        children = (
            [value.strip() for value in raw_children if isinstance(value, str) and value.strip()]
            if isinstance(raw_children, list | tuple) else []
        )
        occurrence_id = _normalize_text_item(item.get("occurrence_id"))
        qualifiers = item.get("qualifiers")
        records.append(
            {
                "clause_id": clause_id,
                "clause_type": clause_type,
                "value": value,
                "normalized_value": comparison_key(value),
                "required": bool(item.get("required", True)),
                "source_spans": source_spans,
                **({"occurrence_id": occurrence_id} if occurrence_id else {}),
                **({"compound_operator": operator} if operator else {}),
                **({"child_occurrence_ids": children} if children or operator else {}),
                **({"qualifiers": dict(qualifiers)} if isinstance(qualifiers, Mapping) else {}),
                **({"skill_text": item["skill_text"].strip()} if isinstance(item.get("skill_text"), str) and item["skill_text"].strip() else {}),
                **({"scope_kind": item["scope_kind"]} if item.get("scope_kind") in ("candidate", "job_condition", "application_instruction") else {}),
                **({"source_requirement_id": item["source_requirement_id"]}
                   if isinstance(item.get("source_requirement_id"), str) and item["source_requirement_id"].strip() else {}),
            }
        )
    # Cached legacy payloads can already contain generated generic fallback
    # records. Remove only an identifiable generated duplicate of a richer,
    # explicitly supplied source quote; do not discard independent facts.
    explicit_quotes = {
        comparison_key(span["text"]) for record in records if record.get("occurrence_id")
        for span in record["source_spans"]
    }
    records = [record for record in records if not (
        record["clause_type"] == "mandatory" and not record.get("occurrence_id")
        and record["clause_id"] == hashlib.sha256(f"mandatory\0{record['value']}".encode("utf-8")).hexdigest()[:16]
        and record["normalized_value"] in explicit_quotes
    )]
    seen = {str(record["normalized_value"]) for record in records}
    # A translated/expanded group value may differ from its original quote.
    # Do not generate a second flat mandatory fact from that same quote.
    seen.update(comparison_key(span["text"]) for record in records for span in record["source_spans"])
    for value in fallback_values or []:
        normalized = _normalize_text_item(value)
        if not normalized or comparison_key(normalized) in seen:
            continue
        records.append(
            {
                "clause_id": hashlib.sha256(f"mandatory\0{normalized}".encode("utf-8")).hexdigest()[:16],
                "clause_type": "mandatory",
                "value": normalized,
                "normalized_value": comparison_key(normalized),
                "required": True,
                "source_spans": [
                    {"source_field": "description", "text": normalized, "start": None, "end": None}
                ],
            }
        )
        seen.add(comparison_key(normalized))
    return records


_PREFERRED_CLAUSE_SUFFIX_RE = re.compile(
    r"(?:\b(?:sind?|ist|are|is)\s+(?:von Vorteil|w[uü]nschenswert|advantageous|preferred|a plus)|\b(?:von Vorteil|w[uü]nschenswert|nice to have))\s*[.!]?\s*$", re.I,
)
_NEGATED_REQUIREMENT_RE = re.compile(
    r"^(?:Du ben[oö]tigst keine\b[^;.!?]+|(?:No|Keine)\s+[^;.!?]+\s+(?:is required|are required|erforderlich))\s*[.!]?\s*$", re.I,
)
_IDEAL_HOURS_RE = re.compile(r"^(?:Arbeitszeit|Working hours)\s*:\s*(?:idealerweise|ideally)\b[^;!?\n]+[.!]?\s*$", re.I)


def _dedupe_grounded_fallbacks(
    clauses: list[dict[str, Any]], *, source_attested: bool = False,
) -> list[dict[str, Any]]:
    # The punctuation-tolerant check requires the richer occurrence to have
    # passed exact source-span and graph grounding. Never let a model's
    # unverified companion erase a real source-backed fallback.
    verified = {(_fallback_clause_key(str(c["value"])), c.get("required")) for c in clauses
                if c.get("occurrence_id") and c.get("source_grounding") == "verified"}
    # In the experimental route, an identifiable generated fallback may cite
    # just the inner wording of an already verified occurrence. Exact source
    # containment (not semantic/fuzzy similarity) establishes redundancy.
    root_ranges = []
    if source_attested:
        for c in clauses:
            if not c.get("occurrence_id") or c.get("source_grounding") != "verified" or c.get("compound_child"):
                continue
            root_ranges.extend((span["start"], span["end"], c.get("required"))
                               for span in c.get("source_spans") or []
                               if span.get("source_field") == "description"
                               and type(span.get("start")) is int and type(span.get("end")) is int)

    def contained(c):
        spans = c.get("source_spans") or []
        if not source_attested or c.get("source_grounding") != "verified" or len(spans) != 1:
            return False
        span = spans[0]
        if span.get("source_field") != "description" or type(span.get("start")) is not int or type(span.get("end")) is not int:
            return False
        return any(start <= span["start"] < span["end"] <= end and required == c.get("required")
                   for start, end, required in root_ranges)

    return [c for c in clauses if not (
        c.get("clause_type") == "mandatory" and not c.get("occurrence_id") and not c.get("compound_operator")
        and c.get("clause_id") == hashlib.sha256(f"mandatory\0{c['value']}".encode("utf-8")).hexdigest()[:16]
        and ((_fallback_clause_key(str(c["value"])), c.get("required")) in verified or contained(c))
    )]


def _grounded_clause_modalities(clauses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep exact source-backed facts but never enforce a clear standalone preference/negation.

    Do not demote a compound child or mixed sentence; those require a faithful
    graph/qualifier, not a local regex interpretation.
    """
    child_ids = {str(child) for clause in clauses for child in clause.get("child_occurrence_ids", [])}
    for clause in clauses:
        if (clause.get("source_grounding") != "verified" or clause.get("required") is not True
                or clause.get("compound_operator") or str(clause.get("occurrence_id") or clause.get("clause_id")) in child_ids):
            continue
        quotes = [str(span.get("text") or "").strip() for span in clause.get("source_spans", []) if span.get("start") is not None]
        if not quotes or len(quotes) != 1:
            continue
        quote = quotes[0]
        # Avoid broad demotion of an independent requirement preceding an optional example.
        if re.search(r"[;\n]|\b(?:but|aber|mindestens|minimum|at least|required as well)\b", quote, re.I):
            continue
        reason = None
        if _NEGATED_REQUIREMENT_RE.fullmatch(quote):
            reason = "explicitly_not_required"
        elif _PREFERRED_CLAUSE_SUFFIX_RE.search(quote) or _IDEAL_HOURS_RE.fullmatch(quote):
            reason = "explicit_preference"
        if reason:
            clause["required"] = False
            clause["qualifiers"] = {**(clause.get("qualifiers") or {}), "source_modality": reason}
    return clauses


def _source_quote_pattern(text: str) -> re.Pattern[str]:
    """Do not anchor a standalone requirement such as R inside another word."""
    # Match whitespace runs, not absent boundaries, so HTML-derived newlines
    # can anchor a quote copied with spaces while R never matches inside a word.
    pattern = r"\s+".join(re.escape(part) for part in re.split(r"\s+", text))
    if re.match(r"\w", text[0]):
        pattern = r"(?<!\w)" + pattern
    if re.match(r"\w", text[-1]):
        pattern += r"(?!\w)"
    return re.compile(pattern, re.IGNORECASE)


def _source_quote_matches_at(pattern: re.Pattern[str], source: str, start: int, end: int) -> bool:
    candidate = source[start:end]
    left = start + len(candidate) - len(candidate.lstrip())
    right = start + len(candidate.rstrip())
    match = pattern.match(source, left)
    return match is not None and match.end() == right


def _attach_mandatory_clause_spans(
    description: str,
    clauses: list[dict[str, Any]],
    *,
    source_attested: bool = False,
) -> list[dict[str, Any]]:
    source = str(description or "")
    child_ids = {str(child) for clause in clauses for child in clause.get("child_occurrence_ids") or []}
    blocks = source_blocks(source)
    noncandidate = noncandidate_source_spans(source, blocks) if source_attested else None
    attached: list[dict[str, Any]] = []
    supplied_span_ids: set[int] = set()
    for clause in clauses:
        record = dict(clause)
        spans = []
        for span in list(record.get("source_spans") or []):
            span_record = dict(span)
            # This function only has the job description. A span explicitly
            # sourced elsewhere cannot be verified against these offsets.
            if span_record.get("source_field") != "description":
                spans.append({**span_record, "start": None, "end": None})
                continue
            text = str(span_record.get("text") or record.get("value") or "").strip()
            # Repair a provider's child quote which accidentally includes the
            # leading conjunction. That token belongs to the parent relation,
            # not this child's evidence. Never strip a connector outside a group.
            if str(record.get("occurrence_id") or record.get("clause_id")) in child_ids:
                trimmed = re.sub(r"^(?:and|or|und|oder|bzw\.|beziehungsweise)\s+", "", text, flags=re.I)
                if trimmed and trimmed != text:
                    start = span_record.get("start")
                    end = span_record.get("end")
                    if type(start) is int and type(end) is int and 0 <= start <= end <= len(source):
                        original_pattern = _source_quote_pattern(text)
                        if _source_quote_matches_at(original_pattern, source, start, end):
                            # Derive the new exact offset from the same witnessed occurrence.
                            original = source[start:end]
                            trimmed_match = _source_quote_pattern(trimmed).search(original)
                            if trimmed_match is not None:
                                span_record["start"] = start + trimmed_match.start()
                                span_record["end"] = start + trimmed_match.end()
                    text = trimmed
                    span_record["text"] = trimmed
            supplied_start = span_record.get("start")
            supplied_end = span_record.get("end")
            supplied_matches = False
            pattern = _source_quote_pattern(text) if text else None
            if pattern is not None and type(supplied_start) is int and type(supplied_end) is int and (
                0 <= supplied_start <= supplied_end <= len(source)
            ):
                supplied_matches = _source_quote_matches_at(pattern, source, supplied_start, supplied_end)
            block_id = span_record.get("source_block_id")
            block = blocks.get(block_id) if isinstance(block_id, str) else None
            if supplied_matches:
                start, end = supplied_start, supplied_end
                # A persisted/explicit exact offset is authoritative; never
                # let a conflicting provider block move it to another quote.
                if block is not None and not block.start <= start < block.end:
                    block = None
                    span_record.pop("source_block_id", None)
            else:
                located = None
                if pattern is not None and block is not None:
                    located = unique_match(quote_matches(pattern, source, block=block))
                    if located is not None:
                        supplied_matches = True  # explicit source-block witness
                if located is None and pattern is not None:
                    # Unique global quotes recover omitted/mistyped block IDs.
                    # Legacy compound children without a block may provisionally
                    # anchor outside a parent; graph validation resolves them.
                    if block_id is None and str(record.get("occurrence_id") or record.get("clause_id")) in child_ids:
                        located = pattern.search(source)
                    else:
                        located = unique_match(quote_matches(pattern, source))
                    if located is not None:
                        span_record.pop("source_block_id", None)
                        if block_id is not None:
                            actual = next((b for b in blocks.values() if b.start <= located.start() < b.end), None)
                            if actual is not None:
                                span_record["source_block_id"] = actual.block_id
                                supplied_matches = True
                start, end = located.span() if located is not None else (None, None)
            attached_span = {**span_record, "source_field": "description", "start": start, "end": end}
            if start is not None and end is not None:
                attached_span["text"] = source[start:end]
            spans.append(attached_span)
            if supplied_matches:
                supplied_span_ids.add(id(attached_span))
        record["source_spans"] = spans
        record["source_grounding"] = "verified" if any(span["start"] is not None for span in spans) else "unverified"
        if (noncandidate is not None and record.get("required") is True
                and record.get("clause_type") in {"required_skill", "technical", "qualification", "mandatory"}
                and record.get("scope_kind") not in {"job_condition", "application_instruction"}
                and spans and all(type(span.get("start")) is int and type(span.get("end")) is int
                                  and noncandidate(span["start"], span["end"]) for span in spans)):
            # Explicit employer/optional section context is relevance, not a
            # candidate requirement. Retain the source citation for auditing.
            record["required"] = False
            record["qualifiers"] = {**(record.get("qualifiers") or {}), "source_modality": "noncandidate_context"}
        attached.append(record)
    _validate_grounded_clause_graph(attached, source, supplied_span_ids, source_attested=source_attested)
    for record in attached:
        # The provider need not manufacture stable identifiers for standalone
        # source-backed facts. Missing IDs otherwise prevent the typed routes
        # and duplicate-safe flat projection from recognizing the same fact.
        if (record.get("source_grounding") == "verified" and not record.get("occurrence_id")
                and not record.get("compound_operator") and not record.get("child_occurrence_ids")
                # Generated compatibility fallbacks must retain their legacy
                # identity so exact duplicate suppression can still remove them.
                and not (record.get("clause_type") == "mandatory"
                         and record.get("clause_id") == hashlib.sha256(f"mandatory\0{record['value']}".encode("utf-8")).hexdigest()[:16])
                and (source_attested or record.get("scope_kind") or any(span.get("source_block_id") for span in record["source_spans"]))):
            anchored = [(span["start"], span["end"]) for span in record["source_spans"]
                        if type(span.get("start")) is int and type(span.get("end")) is int]
            identity = json.dumps({
                "type": record["clause_type"], "value": record["normalized_value"],
                "source_offsets": anchored, "qualifiers": record.get("qualifiers") or {},
            }, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            record["occurrence_id"] = "req-source:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
    return attached


_COMPOUND_CONNECTOR_GAP = re.compile(
    r"[\s,;()\[\]{}]*(?:(bzw\.|beziehungsweise|and|und|sowie|as\s+well\s+as|(?<=\s)&(?=\s)|or|oder)[\s,;()\[\]{}]*(?:(?:hast|have|hold|bringst)\s+)?)?(?:(?:der|des|dem|den|die|das)\s+)?",
    re.IGNORECASE,
)


# German coordinated words can omit a shared suffix, e.g. Deutsch- und
# Englischkenntnisse. Require the attached hyphen plus an explicit conjunction.
_GERMAN_ELISION_CONNECTOR_GAP = re.compile(r"-[ \t]+(und|oder)[\s,;()\[\]{}]*", re.IGNORECASE)


def _source_compound_operator(source: str, spans: list[tuple[int, int]]) -> str | None:
    """Recognize only a consistent explicit connector between quoted children."""
    ordered = sorted(spans)
    operator: str | None = None
    for (_, previous_end), (start, _) in zip(ordered, ordered[1:]):
        if previous_end > start:
            return None
        separator = source[previous_end:start]
        gap = _COMPOUND_CONNECTOR_GAP.fullmatch(separator) or _GERMAN_ELISION_CONNECTOR_GAP.fullmatch(separator)
        if gap is None:
            return None
        connector = gap.group(1)
        if not connector:
            # Leading commas may belong to a conventional list (A, B and C).
            # A bare separator after a conjunction (A and B, C) does not
            # establish whether the next child belongs to the same group.
            if operator is not None or not re.fullmatch(r",\s*(?:(?:der|des|dem|den|die|das)\s*)?", separator.strip(), re.I):
                return None
            continue
        normalized_connector = re.sub(r"\s+", "", connector.casefold())
        found = "OR" if normalized_connector in {"or", "oder", "bzw.", "beziehungsweise"} else "AND"
        if operator is not None and found != operator:
            return None
        operator = found
    return operator


def _validate_grounded_clause_graph(
    clauses: list[dict[str, Any]], source: str, supplied_span_ids: set[int],
    *, source_attested: bool = False,
) -> None:
    """Reject an invalid connected group without promoting its children to standalone facts."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    edges: dict[str, list[str]] = {}
    invalid: set[str] = set()
    for clause in clauses:
        occurrence_id = str(clause.get("occurrence_id") or clause["clause_id"])
        grouped.setdefault(occurrence_id, []).append(clause)
        operator = clause.get("compound_operator")
        children = clause.get("child_occurrence_ids")
        if operator or children is not None:
            edges[occurrence_id] = list(children or [])
            if operator not in {"AND", "OR"} or len(set(children or [])) < 2:
                invalid.add(occurrence_id)
            elif len(set(children)) != len(children):
                invalid.add(occurrence_id)
        if clause["source_grounding"] == "unverified" or clause.get("required") is False:
            invalid.add(occurrence_id)

    referenced = {child for children in edges.values() for child in children}
    linked = set(edges) | referenced
    for occurrence_id in linked:
        if len(grouped.get(occurrence_id, ())) != 1:
            invalid.add(occurrence_id)
        elif occurrence_id in referenced:
            grouped[occurrence_id][0]["compound_child"] = True

    # A cycle (including self-reference) is unsafe. Kahn's algorithm bounds
    # validation work to the graph size and handles arbitrary provider input.
    parents: dict[str, list[str]] = {}
    outstanding = {node: len(set(edges.get(node, ()))) for node in linked}
    for owner, children in edges.items():
        for child in set(children):
            parents.setdefault(child, []).append(owner)
    ready = [node for node, degree in outstanding.items() if not degree]
    visited = []
    while ready:
        node = ready.pop()
        visited.append(node)
        for parent in parents.get(node, ()):
            outstanding[parent] -= 1
            if outstanding[parent] == 0:
                ready.append(parent)
    invalid.update(node for node, degree in outstanding.items() if degree)

    def bounds(span: Mapping[str, Any]) -> tuple[int, int] | None:
        start, end = span.get("start"), span.get("end")
        if span.get("source_field") == "description" and type(start) is int and type(end) is int:
            if 0 <= start < end <= len(source):
                return start, end
        return None

    # The leaf-first traversal above identifies cycles. Reverse it to resolve
    # a compound child only after its containing parent itself is grounded.
    for node in reversed(visited):
        records = grouped.get(node, ())
        if node not in parents or node in invalid or len(records) != 1:
            continue
        parent_scopes = [
            [offsets for span in grouped[parent][0]["source_spans"] if (offsets := bounds(span)) is not None]
            if len(grouped.get(parent, ())) == 1 and parent not in invalid else []
            for parent in parents[node]
        ]
        if not all(parent_scopes):
            invalid.add(node)
            continue

        def enclosed(start: int, end: int) -> bool:
            return all(any(left <= start < end <= right for left, right in spans) for spans in parent_scopes)

        grounded = False
        for span in records[0]["source_spans"]:
            if span.get("source_field") != "description":
                continue
            existing = bounds(span)
            if id(span) in supplied_span_ids:
                # The provider anchored this exact quote at a valid but
                # different occurrence. Never silently move that citation.
                if existing is not None and enclosed(*existing):
                    grounded = True
                    continue
                invalid.add(node)
                break
            quote = str(span.get("text") or "").strip()
            if not quote:
                continue
            pattern = _source_quote_pattern(quote)
            recovered_matches = {
                match.span()
                for left, right in parent_scopes[0]
                for match in quote_matches(pattern, source, start=left, end=right)
                if enclosed(*match.span())
            }
            recovered = next(iter(recovered_matches)) if len(recovered_matches) == 1 else None
            if recovered is None:
                if existing is not None:
                    invalid.add(node)
                continue
            span["start"], span["end"] = recovered
            span["text"] = source[recovered[0]:recovered[1]]
            grounded = True
        if not grounded:
            invalid.add(node)

    attested_parent_bounds: dict[str, tuple[int, int]] = {}
    for node, child_ids in edges.items():
        if node in invalid or any(child in invalid for child in child_ids):
            continue
        parent = grouped[node][0]
        observed: set[str | None] = set()
        for parent_span in parent["source_spans"]:
            parent_bounds = bounds(parent_span)
            if parent_bounds is None:
                continue
            left, right = parent_bounds
            if (node not in referenced and (source_attested or parent_span.get("source_block_id"))
                    and not complete_group_scope(source, left, right)):
                observed.add(None)
                continue
            child_spans = [
                {
                    offsets
                    for span in grouped[child][0]["source_spans"]
                    if (offsets := bounds(span)) is not None and left <= offsets[0] < offsets[1] <= right
                }
                for child in child_ids
            ]
            if all(len(matches) == 1 for matches in child_spans):
                operator = _source_compound_operator(source, [next(iter(matches)) for matches in child_spans])
                observed.add(operator)
                if source_attested and operator == parent["compound_operator"]:
                    # Keep a deterministic exact witness, not provider-supplied parent wording.
                    attested_parent_bounds[node] = min((left, right), attested_parent_bounds.get(node, (left, right)))
            elif all(child_spans):
                observed.add(None)
        if observed != {parent["compound_operator"]}:
            invalid.add(node)

    pending = list(invalid & linked)
    while pending:
        node = pending.pop()
        for other in [*edges.get(node, ()), *parents.get(node, ())]:
            if other not in invalid:
                invalid.add(other)
                pending.append(other)
    for occurrence_id in linked:
        for clause in grouped.get(occurrence_id, ()):
            clause["occurrence_id"] = occurrence_id
            if occurrence_id in invalid:
                clause["source_grounding"] = "unverified"
            elif occurrence_id in attested_parent_bounds:
                # Only canonicalize after the whole connected graph has passed validation.
                left, right = attested_parent_bounds[occurrence_id]
                clause["value"] = source[left:right]
                clause["normalized_value"] = comparison_key(clause["value"])


def _apply_structured_normalization(
    output: EnrichmentOutput | dict[str, Any],
    config: dict | None,
) -> dict[str, Any]:
    """Convert EnrichmentOutput to a normalized dict preserving existing field semantics.

    Applies the same canonicalization as _coerce_field on the text path:
    - enum fields (location_type, seniority): validated against valid sets, unknown → None
    - domain, job_family: lowercased and stripped
    - list fields: only nonblank textual facts are kept
    """
    raw_location_type = output.get("location_type") if isinstance(output, dict) else output.location_type
    raw_seniority = output.get("seniority") if isinstance(output, dict) else output.seniority
    if isinstance(output, dict):
        # Keep structured-dict behavior aligned with text-path coercion.
        coerced_output = {
            key: _coerce_field(key, value, config)
            for key, value in output.items()
        }
        output = EnrichmentOutput.model_validate(coerced_output)

    bounds = normalize_experience_bounds(output.years_experience_min, output.years_experience_max)
    actual_location = _canonical_actual_location(output.actual_location)
    language_requirements = _canonical_language_requirements(output.language_requirements)
    required_skills = _remove_language_requirements_from_skills(
        _normalize_array_values(output.required_skills),
        language_requirements,
    )
    preferred_skills = _remove_language_requirements_from_skills(
        _normalize_array_values(output.preferred_skills),
        language_requirements,
    )
    responsibilities = _normalize_array_values(output.responsibilities)
    tech_stack = _normalize_array_values(output.tech_stack)
    keywords = _normalize_array_values(output.keywords)
    qualifications = _normalize_array_values(output.qualifications)
    education = _normalize_array_values(output.education)
    certifications = _normalize_array_values(output.certifications)
    employment_constraints = _normalize_array_values(output.employment_constraints)
    mandatory_clauses = _canonical_mandatory_clause_records(
        output.mandatory_clauses,
        [*qualifications, *education, *certifications, *employment_constraints],
    )
    required_skill_entities = _build_skill_entities(
        required_skills,
        "required_skills",
        config,
        raw_entities=[entity.model_dump(mode="python") for entity in output.required_skill_entities],
    )
    preferred_skill_entities = _build_skill_entities(
        preferred_skills,
        "preferred_skills",
        config,
        raw_entities=[entity.model_dump(mode="python") for entity in output.preferred_skill_entities],
    )
    mapping_suggestions = [
        *_build_mapping_suggestions(entities=required_skill_entities),
        *_build_mapping_suggestions(entities=preferred_skill_entities),
    ]
    domain_mapping_suggestions = _build_field_mapping_suggestions(
        field="domain",
        alias_raw=_normalize_text_item(output.domain),
        canonical_raw=output.domain.lower().strip() if output.domain else None,
        config=config,
    )
    role_family_mapping_suggestions = _build_field_mapping_suggestions(
        field="role_family",
        alias_raw=_normalize_text_item(output.job_family),
        canonical_raw=output.job_family.lower().strip() if output.job_family else None,
        config=config,
    )

    return {
        "actual_location": actual_location,
        "language_requirements": language_requirements,
        "location_type_raw": _normalize_text_item(raw_location_type),
        "location_type": _normalize_enum(
            output.location_type, _get_valid_location_types(config)
        ),
        "seniority_raw": _normalize_text_item(raw_seniority),
        "seniority": _normalise_enrichment_seniority(output.seniority, config),
        "domain_raw": output.domain,
        "domain": output.domain.lower().strip() if output.domain else None,
        "job_family_raw": output.job_family,
        "job_family": output.job_family.lower().strip() if output.job_family else None,
        "years_experience_min": bounds["min"],
        "years_experience_max": bounds["max"],
        "experience_bounds_diagnostics": bounds["diagnostics"],
        **_build_array_companions(
            field_name="required_skills",
            raw_values=required_skills,
            config=config,
            raw_entities=required_skill_entities,
        ),
        **_build_array_companions(
            field_name="preferred_skills",
            raw_values=preferred_skills,
            config=config,
            raw_entities=preferred_skill_entities,
        ),
        **_build_array_companions(field_name="responsibilities", raw_values=responsibilities, config=config),
        **_build_array_companions(field_name="tech_stack", raw_values=tech_stack, config=config),
        **_build_array_companions(field_name="keywords", raw_values=keywords, config=config),
        "qualifications": qualifications,
        "education": education,
        "certifications": certifications,
        "employment_constraints": employment_constraints,
        "mandatory_clauses": mandatory_clauses,
        "mapping_suggestions": mapping_suggestions,
        "domain_mapping_suggestions": domain_mapping_suggestions,
        "role_family_mapping_suggestions": role_family_mapping_suggestions,
    }

# ── prompt construction ───────────────────────────────────────────────────────

_EXTRACTION_SCHEMA = """\
{
  "required_skills":      ["list", "of", "required", "skills"],
  "preferred_skills":     ["nice-to-have skills"],
  "required_skill_entities": [
    {"raw_text": "raw requirement phrase", "canonical": "normalized skill", "confidence": 0.95}
  ],
  "preferred_skill_entities": [
    {"raw_text": "raw preferred phrase", "canonical": "normalized skill", "confidence": 0.95}
  ],
  "responsibilities":     ["key responsibilities"],
  "tech_stack":           ["specific tools and technologies"],
  "keywords":             ["searchable keywords"],
  "qualifications":       ["mandatory qualifications"],
  "education":            ["mandatory education requirements"],
  "certifications":       ["mandatory certifications"],
  "employment_constraints": ["mandatory employment constraints"],
  "mandatory_clauses": [
    {
      "clause_type": "required_skill | qualification | education | certification | employment_constraint | mandatory",
      "value": "normalized mandatory fact",
      "required": true,
      "source_text": "short exact quote from the description",
      "occurrence_id": "unique ID for this clause, required for groups and their children",
      "compound_operator": "AND | OR, omit for a leaf",
      "child_occurrence_ids": ["IDs of separately quoted children, omit for a leaf"],
      "qualifiers": {"duration": {"months": 24, "comparator": "gte"}}
    }
  ],
  "actual_location": {
    "raw_text": "display location text or null",
    "city": "city or null",
    "region": "region or null",
    "country": "country or null",
    "remote_scope": "unrestricted | city | region | country | unknown | not_applicable",
    "remote_scope_value": "scope value or null",
    "evidence": [{"source_field": "location | description | provider_component", "text": "short quote"}]
  },
  "language_requirements": [
    {
      "language": "language name",
      "expected_level": "a1 | a2 | b1 | b2 | c1 | c2 | native | unspecified",
      "qualitative_level": "basic | good | very_good | fluent | business_fluent | confident | native | unspecified",
      "requirement_type": "required | preferred | unspecified",
      "evidence": [{"source_field": "description | title | provider_component", "text": "short quote"}]
    }
  ],
  "location_type":        "remote | hybrid | onsite",
  "seniority":            "junior | mid | senior | lead",
  "domain":               "business/industry domain, e.g. banking, fintech, healthcare",
  "job_family":           "role category, e.g. data_engineering, analytics, data_science, ml_engineering",
  "years_experience_min": 0,
  "years_experience_max": null
}"""


_MANDATORY_GROUP_GROUNDING_INSTRUCTIONS = (
    "Preserve explicit AND/OR groups in mandatory_clauses using one quoted parent "
    "and quoted child records. Each child source_text must be a distinct, contiguous, "
    "non-overlapping substring of the parent's source_text, excluding the connector. "
    "For \"Bachelor's or Master's degree in engineering\", quote \"Bachelor's\" and "
    "\"Master's degree in engineering\"; put expanded wording in value, not source_text. "
    "Keep shared conditions in the parent when they apply to every child. "
    "Do not split examples into extra requirements or copy grouped children into the flat required lists. "
    "Supply qualifiers only where the source quote supports them."
)


SOURCE_ATTESTED_PROMPT_ID = "enrich.extraction.source_attested.v2"
_SOURCE_ATTESTATION_SCHEMA_FIELDS = """\
      "source_text": "complete exact source clause (or full constituent for a child), without block labels",
      "source_block_id": "B1, B2, etc.; block where the quote begins, omit if unavailable",
      "scope_kind": "candidate | job_condition | application_instruction",
      "skill_text": "exact concrete skill token or phrase inside a required_skill leaf's source_text; omit otherwise","""
_SOURCE_ATTESTATION_INSTRUCTIONS = (
    "The description has numbered source blocks. Cite source_block_id at the start of each exact quotation; "
    "do not copy [B1] labels into the quote. Include the connective's full constituent (verb, object and modifiers), "
    "not just a noun: for 'Bachelor-Abschluss oder befindest dich aktuell im Master-Studium', "
    "quote 'Bachelor-Abschluss' and 'befindest dich aktuell im Master-Studium'. "
    "If shared scope, examples, slash alternatives, negation, or mixed connectors cannot be split faithfully, "
    "retain one complete unsplit clause; never invent a logical group or promote isolated words. "
    "Scope_kind describes the role of the clause, not candidate eligibility. "
    "Only name skill_text when a single concrete skill anchor appears literally inside the complete skill clause. "
    "Flat skill entities are relevance hints and may be linked to a source occurrence by the application; "
    "they are not independent mandatory facts. Preserve a whole candidate requirement, its proficiency, "
    "examples, and alternatives in mandatory_clauses, rather than emitting example tools as distinct mandatory skills. "
    "Supply qualifiers only where the source quote supports them, and preserve the original wording in value "
    "rather than translating or dropping modality, experience level, duration, discipline or other conditions. "
    "Before returning, walk every line in each candidate requirement zone in order. Retain all distinct source "
    "facts, including previous experience, soft qualifications, and constraints that you cannot type confidently; "
    "use a complete unsplit qualification or mandatory clause instead of omitting it. "
    "Use the identical parent/standalone value wherever a compatibility flat list repeats that fact; "
    "do not paraphrase it differently, and do not duplicate grouped child records."
)


def _effective_extraction_schema(*, source_attested: bool = False) -> str:
    """Return the exact schema and instructions used by the selected prompt."""
    schema = _EXTRACTION_SCHEMA
    instructions = _MANDATORY_GROUP_GROUNDING_INSTRUCTIONS
    if source_attested:
        schema = schema.replace('      "source_text": "short exact quote from the description",',
                                _SOURCE_ATTESTATION_SCHEMA_FIELDS)
        instructions = instructions.removesuffix("Supply qualifiers only where the source quote supports them.") + _SOURCE_ATTESTATION_INSTRUCTIONS
    return f"{schema}\n{instructions}"


def build_extraction_prompt(
    description: str,
    scraped_metadata: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> str:
    """Build a Gemini extraction prompt for structured JD fields.

    The prompt is designed to extract only fields NOT already available in
    the scraped metadata. The LLM is instructed to return valid JSON only.

    Important field definitions embedded in the prompt:
    - job_family = role category (what you do)
    - domain = business/industry domain (what industry you do it in)
    - seniority = normalized from JD TEXT, distinct from scraped experience_level
    """
    metadata_block = json.dumps(scraped_metadata, ensure_ascii=False, indent=2)
    prompt_id = get_enrich_extraction_prompt_id(config)
    source_attested = prompt_id == SOURCE_ATTESTED_PROMPT_ID
    rendered = render_prompt(
        prompt_id,
        {
            "metadata_block": metadata_block,
            "extraction_schema": _effective_extraction_schema(source_attested=source_attested),
            "description": render_source_blocks(description) if source_attested else description,
        },
        replacement_text=get_prompt_replacement("enrich_extraction", config),
    )
    return rendered.text


def get_enrich_extraction_prompt_id(config: dict[str, Any] | None = None) -> str:
    prompt_id = str(
        ((((config or {}).get("prompts") or {}).get("enrich") or {}).get("extraction") or {}
    ).get("prompt_id") or "").strip()
    if prompt_id:
        return prompt_id
    return load_prompt_task_registry()["enrich_extraction"]["prompt_id"]


def get_enrich_prompt_provenance(config: dict[str, Any] | None = None) -> dict[str, Any]:
    prompt_id = get_enrich_extraction_prompt_id(config)
    definition = get_prompt_definition(prompt_id)
    model_name = get_enrich_extraction_model(config or {})
    try:
        provider = str(resolve_model_routing_part("enrich_extraction", model_fallback=model_name).get("provider") or "fitcv_builtin")
    except Exception:
        provider = "fitcv_builtin"
    customization = get_prompt_replacement_metadata("enrich_extraction", config)
    try:
        template_text = load_prompt_template(definition.template_path).replace("\r\n", "\n").replace("\r", "\n")
    except OSError:
        template_text = ""
    replacement = get_prompt_replacement("enrich_extraction", config)
    effective_prompt_sha256 = hashlib.sha256(
        json.dumps({"template": template_text, "replacement": replacement, "extraction_schema": _effective_extraction_schema(source_attested=prompt_id == SOURCE_ATTESTED_PROMPT_ID)}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "prompt_id": definition.prompt_id,
        "prompt_version": definition.version,
        "template_path": str(definition.template_path),
        "effective_prompt_sha256": effective_prompt_sha256,
        "model": model_name,
        "provider": provider,
        "prompt_customized": customization["customized"],
        "prompt_replacement_sha256": customization["replacement_sha256"],
        "prompt_replacement_char_count": customization["replacement_char_count"],
    }


def _normalize_fingerprint_text(value: Any) -> str | None:
    text = _normalize_text_item(value)
    if text is None:
        return None
    return re.sub(r"\s+", " ", text).strip().lower()


def _fingerprint_hash(payload: dict[str, Any]) -> str:
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _normalize_source_location_fingerprint(value: Any) -> dict[str, str | None] | None:
    if not isinstance(value, dict):
        return None
    return {
        key: _normalize_fingerprint_text(value.get(key))
        for key in ("raw_text", "city_raw", "region_raw", "country_raw", "provider")
    }


def _source_skills_for_enrichment(job: dict[str, Any]) -> list[str]:
    metadata = job.get("enrichmentMetadata")
    values = metadata.get("sourceSkills") if isinstance(metadata, dict) else None
    if not isinstance(values, list):
        return []
    skills: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = _normalize_text_item(value)
        key = text.casefold() if text else ""
        if not text or key in seen:
            continue
        seen.add(key)
        skills.append(text)
    return skills

def build_raw_job_fingerprint(job: dict[str, Any]) -> RawJobFingerprintResult:
    payload: RawJobFingerprintPayload = {
        "fingerprint_version": RAW_JOB_FINGERPRINT_VERSION,
        "job_url": str(job.get("job_url") or "").strip(),
        "title": _normalize_fingerprint_text(job.get("title")),
        "company_name": _normalize_fingerprint_text(job.get("company_name")),
        "location": _normalize_fingerprint_text(job.get("location")),
        "description_cleaned": _normalize_fingerprint_text(
            job.get("description_cleaned") or job.get("description")
        ),
        "contract_type": _normalize_fingerprint_text(job.get("contract_type")),
        "experience_level": _normalize_fingerprint_text(job.get("experience_level")),
        "source": _normalize_fingerprint_text(job.get("source")),
        "source_location": _normalize_source_location_fingerprint(
            job.get("source_location")
        ),
    }
    # Preserve cache keys where the old fingerprint already covered the prompt.
    prompt_description = _normalize_fingerprint_text(get_enrichment_source_description(job))
    if prompt_description != payload["description_cleaned"]:
        payload["prompt_description"] = prompt_description
    sector = _normalize_fingerprint_text(job.get("sector"))
    if sector:
        payload["sector"] = sector
    source_skills = _source_skills_for_enrichment(job)
    if source_skills:
        payload["source_skills"] = source_skills
    return {
        "payload": payload,
        "fingerprint": _fingerprint_hash(payload),
    }


def build_enrich_contract_fingerprint(
    config: dict[str, Any] | None = None,
    *,
    resolved_route: LlmRouting | None = None,
) -> EnrichContractFingerprintResult:
    prompt_provenance = get_enrich_prompt_provenance(config)
    route = resolved_route
    if route is None:
        try:
            route = resolve_llm_routing("enrich_extraction", runtime_config=config)
        except Exception:
            route = None
    payload: EnrichContractFingerprintPayload = {
        "contract_version": ENRICH_CONTRACT_VERSION,
        "prompt_id": prompt_provenance["prompt_id"],
        "prompt_version": prompt_provenance["prompt_version"],
        # Prompt provenance retains the path; reuse follows content, not the checkout.
        "effective_prompt_sha256": prompt_provenance["effective_prompt_sha256"],
        "provider": getattr(route, "provider", prompt_provenance["provider"]),
        "model": getattr(route, "model", prompt_provenance["model"]),
        "base_url": getattr(route, "base_url", None),
        "wire_api": getattr(route, "wire_api", None),
        "timeout_seconds": getattr(route, "timeout_seconds", None),
        "temperature": getattr(route, "temperature", None),
        "configuration_revision": getattr(route, "configuration_revision", None),
        "response_schema_version": ENRICH_RESPONSE_SCHEMA_VERSION,
        "skill_postprocessing_version": ENRICH_SKILL_POSTPROCESSING_VERSION,
        "actual_location_extraction_version": ACTUAL_LOCATION_EXTRACTION_VERSION,
        "language_requirement_extraction_version": (
            LANGUAGE_REQUIREMENT_EXTRACTION_VERSION
        ),
    }
    return {
        "payload": payload,
        "fingerprint": _fingerprint_hash(payload),
    }


def build_enrich_request(
    job: dict[str, Any],
    config: dict[str, Any],
    *,
    resolved_route: LlmRouting | None = None,
) -> dict[str, Any]:
    scraped_metadata = {
        "title": job.get("title", ""),
        "experienceLevel": job.get("experience_level", ""),
        "contractType": job.get("contract_type", ""),
        "sector": job.get("sector", ""),
        "location": job.get("location", ""),
    }
    source_skills = _source_skills_for_enrichment(job)
    if source_skills:
        scraped_metadata["sourceSkills"] = source_skills
    prompt = build_extraction_prompt(
        description=get_enrichment_source_description(job),
        scraped_metadata=scraped_metadata,
        config=config,
    )
    route = resolved_route or resolve_llm_routing("enrich_extraction", runtime_config=config)
    request = LlmTaskRequest(routing_part="enrich_extraction", prompt=prompt, response_mode="json_object")
    request_payload = {"routing_part": request.routing_part, "prompt": request.prompt, "response_mode": request.response_mode}
    route_payload = {key: getattr(route, key) for key in ("provider", "base_url", "wire_api", "model", "timeout_seconds", "request_start_interval_secs", "auth_mode", "temperature", "model_record_id", "configuration_revision")}
    return {"request": request, "route": route, "request_payload": request_payload, "route_payload": route_payload, "fingerprint": _fingerprint_hash({"job_url": extract_job_url(job), "request": request_payload, "route": route_payload})}


# ── response parsing ──────────────────────────────────────────────────────────

def parse_extraction_response(response_text: str, config: dict | None = None) -> dict[str, Any]:
    """Parse LLM extraction response with explicit fallback contract.

    Returns:
        {
            "parsed": dict of validated/coerced known fields,
            "errors": list of error strings (empty on full success),
            "raw_response": original response_text unchanged,
        }

    Contract:
        - Strips Markdown code fences before parsing
        - Invalid JSON → parsed = {}, error recorded, no crash
        - Missing field → [] for arrays, None for scalars
        - Unknown keys → silently ignored
        - Null list values → coerced to []
        - Enum fields (location_type, seniority) → lowercased; unrecognized → None
        - job_family, domain → lowercased free strings
    """
    errors: list[str] = []
    policy = _build_normalization_policy(config)
    cleaned = _strip_markdown_fences(response_text)

    try:
        raw: Any = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        repaired = _repair_common_json_issues(cleaned)
        if repaired != cleaned:
            try:
                raw = json.loads(repaired)
            except json.JSONDecodeError:
                raw = None
            else:
                cleaned = repaired
        else:
            raw = None
        if raw is not None:
            pass
        else:
        # Some models sometimes emit malformed JSON
        # (missing commas, trailing commas, etc.). Try json_repair before giving up.
            try:
                from json_repair import repair_json  # type: ignore[import-untyped]
                raw = json.loads(repair_json(cleaned))
            except Exception:
                return {
                    "parsed": {},
                    "errors": [f"JSON parse error: {exc}"],
                    "raw_response": response_text,
                }

    if not isinstance(raw, dict):
        return {
            "parsed": {},
            "errors": ["LLM response was valid JSON but not an object"],
            "raw_response": response_text,
        }

    parsed: dict[str, Any] = {}
    for field in _KNOWN_FIELDS:
        raw_value = raw.get(field)
        parsed[field] = _coerce_field(field, raw_value, config)
    errors.extend(_invalid_array_diagnostics(raw))
    bounds = normalize_experience_bounds(parsed.get("years_experience_min"), parsed.get("years_experience_max"))
    parsed["years_experience_min"] = bounds["min"]
    parsed["years_experience_max"] = bounds["max"]
    parsed["experience_bounds_diagnostics"] = bounds["diagnostics"]
    if isinstance(raw.get("location_type"), str) and raw.get("location_type") and parsed.get("location_type") is None:
        errors.append("coercion_warning:location_type:invalid_enum")
    if isinstance(raw.get("seniority"), str) and raw.get("seniority") and parsed.get("seniority") is None:
        errors.append("coercion_warning:seniority:invalid_enum")

    parsed["location_type_raw"] = _normalize_text_item(raw.get("location_type"))
    parsed["seniority_raw"] = _normalize_text_item(raw.get("seniority"))
    parsed["domain_raw"] = raw.get("domain") if isinstance(raw.get("domain"), str) else None
    parsed["job_family_raw"] = raw.get("job_family") if isinstance(raw.get("job_family"), str) else None

    parsed["language_requirements"] = _canonical_language_requirements(raw.get("language_requirements"))
    for field in ("required_skills", "preferred_skills"):
        parsed[field] = _remove_language_requirements_from_skills(
            list(parsed.get(field) or []), parsed["language_requirements"]
        )
    required_skill_entities = _build_skill_entities(
        list(parsed.get("required_skills") or []),
        "required_skills",
        config,
        raw_entities=raw.get("required_skill_entities") if isinstance(raw.get("required_skill_entities"), list) else None,
    )
    preferred_skill_entities = _build_skill_entities(
        list(parsed.get("preferred_skills") or []),
        "preferred_skills",
        config,
        raw_entities=raw.get("preferred_skill_entities") if isinstance(raw.get("preferred_skill_entities"), list) else None,
    )
    parsed["required_skill_entities"] = required_skill_entities
    parsed["preferred_skill_entities"] = preferred_skill_entities
    parsed["required_skills_canonical"] = _canonical_from_entities(required_skill_entities)
    parsed["preferred_skills_canonical"] = _canonical_from_entities(preferred_skill_entities)
    mapping_suggestions: list[MappingSuggestion] = [
        *_build_mapping_suggestions(entities=required_skill_entities),
        *_build_mapping_suggestions(entities=preferred_skill_entities),
    ]
    domain_mapping_suggestions = _build_field_mapping_suggestions(
        field="domain",
        alias_raw=parsed.get("domain_raw"),
        canonical_raw=parsed.get("domain"),
        config=config or {"domain_alias_map": policy.domain_alias_map},
    )
    role_family_mapping_suggestions = _build_field_mapping_suggestions(
        field="role_family",
        alias_raw=parsed.get("job_family_raw"),
        canonical_raw=parsed.get("job_family"),
        config=config or {"role_family_alias_map": policy.role_family_alias_map, "role_taxonomy": policy.role_taxonomy},
    )
    parsed["mapping_suggestions"] = mapping_suggestions
    parsed["domain_mapping_suggestions"] = domain_mapping_suggestions
    parsed["role_family_mapping_suggestions"] = role_family_mapping_suggestions
    parsed["actual_location"] = _canonical_actual_location(raw.get("actual_location"))
    parsed["mandatory_clauses"] = _canonical_mandatory_clause_records(
        parsed.get("mandatory_clauses"),
        [
            *(parsed.get("qualifications") or []),
            *(parsed.get("education") or []),
            *(parsed.get("certifications") or []),
            *(parsed.get("employment_constraints") or []),
        ],
    )

    return {
        "parsed": parsed,
        "errors": errors,
        "raw_response": response_text,
    }


# ── merge ─────────────────────────────────────────────────────────────────────

def _semantic_skill_values(
    enriched: dict[str, Any],
    raw_field: str,
    entity_field: str,
) -> list[str] | None:
    raw_values = enriched.get(raw_field)
    if not isinstance(raw_values, list):
        return None
    entities = enriched.get(entity_field)
    if not isinstance(entities, list):
        entities = []
    source = str(enriched.get("description_cleaned") or "")
    values: list[str] = []
    for raw in raw_values:
        if not isinstance(raw, str) or not raw.strip():
            continue
        # A provider's atomic entity must be witnessed by both the original
        # requirement and the source description. The approved policy resolves
        # its alias; model-proposed translations remain mapping suggestions.
        atoms = [str(entity["raw_text"]) for entity in entities if isinstance(entity, Mapping)
                 and isinstance(entity.get("raw_text"), str) and entity["raw_text"].strip()
                 and _is_allowed_skill_entity(str(entity["raw_text"]), str(entity.get("canonical") or ""))
                 and _source_quote_pattern(str(entity["raw_text"])).search(raw)
                 and (not source or _source_quote_pattern(str(entity["raw_text"])).search(source))]
        values.extend(atoms or [raw])
    return _dedupe_text_values(values)


def _apply_job_semantic_snapshot(
    merged: dict[str, Any],
    enriched: dict[str, Any],
    config: dict[str, Any],
) -> None:
    policy = config.get("semantic_policy")
    if not isinstance(policy, dict):
        policy = compile_semantic_policy(config)

    raw_fields: dict[str, object] = {}
    for raw_field, entity_field in (
        ("required_skills", "required_skill_entities"),
        ("preferred_skills", "preferred_skill_entities"),
    ):
        values = _semantic_skill_values(enriched, raw_field, entity_field)
        if values is not None:
            raw_fields[raw_field] = values
    for raw_field, snapshot_field in (
        ("domain_raw", "domain"),
        ("job_family_raw", "job_family"),
    ):
        value = enriched.get(raw_field)
        if isinstance(value, str):
            raw_fields[snapshot_field] = value

    snapshot = build_semantic_snapshot(
        "job",
        str(merged.get("raw_job_fingerprint") or merged.get("job_url") or ""),
        raw_fields,
        policy,
    )
    merged["semantic_snapshot"] = snapshot
    for field, target in (
        ("required_skills", "required_skills_canonical"),
        ("preferred_skills", "preferred_skills_canonical"),
        ("domain", "domain"),
        ("job_family", "job_family"),
    ):
        canonical = project_canonical(snapshot, field)
        if canonical is not None:
            merged[target] = canonical

    snapshot_fields = snapshot.get("fields")
    if not isinstance(snapshot_fields, dict):
        return
    for field, entity_field in (
        ("required_skills", "required_skill_entities"),
        ("preferred_skills", "preferred_skill_entities"),
    ):
        field_entities = snapshot_fields.get(field)
        if not isinstance(field_entities, list):
            continue
        canonical_by_raw = {
            str(entity.get("raw_value") or ""): str(entity.get("canonical_value") or "")
            for entity in field_entities
            if isinstance(entity, dict)
        }
        existing = merged.get(entity_field)
        if isinstance(existing, list) and existing:
            merged[entity_field] = [
                {
                    **entity,
                    "canonical": canonical_by_raw.get(
                        str(entity.get("raw_text") or "").strip().lower(),
                        str(entity.get("canonical") or ""),
                    ),
                }
                for entity in existing
                if isinstance(entity, dict) and str(entity.get("raw_text") or "").strip().lower() in canonical_by_raw
            ]

def merge_scraped_and_enriched(
    scraped: dict[str, Any],
    enriched: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Combine scraper metadata and LLM-parsed dict into structured_jobs schema.

    Args:
        scraped:  Normalized scraped job dict (snake_case keys).
        enriched: The `parsed` dict from parse_extraction_response().
        config:   Project config; used for enrichment_version and ai_score_model.

    Returns:
        Merged dict matching fitcv.structured_jobs schema including audit fields.
    """
    cfg = config or {}
    enriched = normalize_experience_bounds_in_job(enriched)
    model = str(enriched.get("enrichment_model") or get_enrich_extraction_model(cfg) or cfg.get("ai_score_model") or "")
    version = str(enriched.get("enrichment_version") or cfg.get("enrichment_version", "v1"))
    source_location = (
        scraped.get("source_location")
        if isinstance(scraped.get("source_location"), dict)
        else None
    )
    actual_location = _canonical_actual_location(
        enriched.get("actual_location"),
        source_location,
    )
    source_description = get_enrichment_source_description(scraped)
    language_requirements = _canonical_language_requirements(enriched.get("language_requirements"), source_description=source_description)
    # Check the model's extracted components before filling gaps from the scraper.
    # A cached negative provenance decision cannot be upgraded by the merged echo.
    location_description_backed = enriched.get("actual_location_description_backed") is not False and (
        _has_description_backed_location(enriched.get("actual_location"), source_description)
    )
    source_attested = (get_enrich_extraction_prompt_id(cfg) == SOURCE_ATTESTED_PROMPT_ID
                       or source_attested_skill_mode(enriched))
    mandatory_clauses = _attach_mandatory_clause_spans(
        source_description,
        _canonical_mandatory_clause_records(
            enriched.get("mandatory_clauses"),
            [
                *_text_fact_list(enriched.get("qualifications")),
                *_text_fact_list(enriched.get("education")),
                *_text_fact_list(enriched.get("certifications")),
                *_text_fact_list(enriched.get("employment_constraints")),
            ],
        ),
        source_attested=source_attested,
    )

    mandatory_clauses = _grounded_clause_modalities(_dedupe_grounded_fallbacks(mandatory_clauses, source_attested=source_attested))
    nonrequired_keys = {_fallback_clause_key(str(clause["value"])) for clause in mandatory_clauses if clause.get("required") is False}
    merged: dict[str, Any] = {
        # ── scraped fields ────────────────────────────────────────────
        "job_url":            scraped.get("job_url", ""),
        "run_job_id":         scraped.get("run_job_id"),
        "title":              scraped.get("title", ""),
        "company_name":       scraped.get("company_name", ""),
        **({"company_name_attribution": dict(scraped["company_name_attribution"])}
           if isinstance(scraped.get("company_name_attribution"), dict) else {}),
        "company_id":         scraped.get("company_id", ""),
        "location":           scraped.get("location", ""),
        "source_location":    source_location,
        "contract_type":      scraped.get("contract_type", ""),
        "experience_level":   scraped.get("experience_level", ""),
        "sector":             scraped.get("sector", ""),
        "salary_min":         scraped.get("salary_min"),
        "salary_max":         scraped.get("salary_max"),
        "salary_currency":    scraped.get("salary_currency"),
        "applications_count": scraped.get("applications_count_int"),
        "published_at":       scraped.get("published_at"),
        # Clause offsets refer to the same source layout the extraction prompt saw.
        "description_cleaned": source_description,
        # ── LLM-enriched fields ───────────────────────────────────────
        "actual_location":     actual_location,
        "actual_location_description_backed": location_description_backed,
        "language_requirements": language_requirements,
        "qualifications": [value for value in _text_fact_list(enriched.get("qualifications")) if _fallback_clause_key(value) not in nonrequired_keys],
        "education": [value for value in _text_fact_list(enriched.get("education")) if _fallback_clause_key(value) not in nonrequired_keys],
        "certifications": [value for value in _text_fact_list(enriched.get("certifications")) if _fallback_clause_key(value) not in nonrequired_keys],
        "employment_constraints": [value for value in _text_fact_list(enriched.get("employment_constraints")) if _fallback_clause_key(value) not in nonrequired_keys],
        "mandatory_clauses": mandatory_clauses,
        "location_type_raw":    enriched.get("location_type_raw"),
        "location_type":        enriched.get("location_type"),
        "seniority_raw":        enriched.get("seniority_raw"),
        "seniority":            enriched.get("seniority"),
        "required_skills":      enriched.get("required_skills", []),
        "required_skills_canonical": enriched.get("required_skills_canonical", []),
        "required_skill_entities": enriched.get("required_skill_entities", []),
        "preferred_skills":     enriched.get("preferred_skills", []),
        "preferred_skills_canonical": enriched.get("preferred_skills_canonical", []),
        "preferred_skill_entities": enriched.get("preferred_skill_entities", []),
        "responsibilities":     enriched.get("responsibilities", []),
        "domain_raw":           enriched.get("domain_raw"),
        "domain":               enriched.get("domain"),
        "tech_stack":           enriched.get("tech_stack", []),
        "years_experience_min": enriched.get("years_experience_min"),
        "years_experience_max": enriched.get("years_experience_max"),
        "keywords":             enriched.get("keywords", []),
        "job_family_raw":       enriched.get("job_family_raw"),
        "job_family":           enriched.get("job_family"),
        "mapping_suggestions":  enriched.get("mapping_suggestions", []),
        "domain_mapping_suggestions": enriched.get("domain_mapping_suggestions", []),
        "role_family_mapping_suggestions": enriched.get("role_family_mapping_suggestions", []),
        # ── audit fields ──────────────────────────────────────────────
        "enrichment_version": version,
        "enrichment_model":   model,
        "enriched_at":        _normalise_enriched_at(enriched.get("enriched_at")) or datetime.now(tz=timezone.utc).isoformat(),
        "raw_job_fingerprint": enriched.get("raw_job_fingerprint"),
        "enrich_contract_fingerprint": enriched.get("enrich_contract_fingerprint"),
        "enrich_reuse_status": enriched.get("enrich_reuse_status"),
    }
    # Seed domain mapping suggestions from scraper sector -> enrich domain when they differ.
    sector_alias = str(scraped.get("sector") or "").strip().lower()
    domain_canonical = str(merged.get("domain") or "").strip().lower()
    if sector_alias and domain_canonical and sector_alias != domain_canonical:
        existing = list(merged.get("domain_mapping_suggestions") or [])
        dedupe_keys = {
            (
                str(item.get("alias") or "").strip().lower(),
                str(item.get("canonical") or "").strip().lower(),
            )
            for item in existing
            if isinstance(item, dict)
        }
        candidate_key = (sector_alias, domain_canonical)
        if candidate_key not in dedupe_keys:
            existing.append(
                {
                    "field": "domain",
                    "alias": sector_alias,
                    "canonical": domain_canonical,
                    "confidence": 1.0,
                    "matches": True,
                }
            )
        merged["domain_mapping_suggestions"] = existing

    # Seed role-family suggestions from title-derived taxonomy family when it
    # differs from the enrich-extracted job_family phrasing.
    role_family_alias = str(merged.get("job_family_raw") or merged.get("job_family") or "").strip().lower()
    role_family_canonical = infer_role_family(
        str(scraped.get("title") or ""),
        config=config,
    )
    if not role_family_alias and role_family_canonical:
        role_family_alias = role_family_canonical.replace("_", " ")
    if role_family_alias == role_family_canonical and "_" in role_family_alias:
        role_family_alias = role_family_alias.replace("_", " ")
    if role_family_alias and role_family_canonical and role_family_alias != role_family_canonical:
        existing_role = list(merged.get("role_family_mapping_suggestions") or [])
        dedupe_role_keys = {
            (
                str(item.get("alias") or "").strip().lower(),
                str(item.get("canonical") or "").strip().lower(),
            )
            for item in existing_role
            if isinstance(item, dict)
        }
        candidate_role_key = (role_family_alias, role_family_canonical)
        if candidate_role_key not in dedupe_role_keys:
            existing_role.append(
                {
                    "field": "role_family",
                    "alias": role_family_alias,
                    "canonical": role_family_canonical,
                    "confidence": 1.0,
                    "matches": True,
                }
            )
        merged["role_family_mapping_suggestions"] = existing_role
    merged = _repair_required_skill_signal(
        merged, config, source_description=source_description
    )
    _apply_job_semantic_snapshot(merged, merged, cfg)
    if source_attested:
        merged["required_skill_proof_mode"] = SOURCE_ATTESTED_SKILL_MODE
        merged["required_skill_entities"] = project_required_skill_entities(merged)
    valid_skill_aliases = {comparison_key(value) for field in ("required_skills", "preferred_skills") for value in merged[field]}
    valid_skill_aliases.update(comparison_key(entity.get("raw_text", "")) for field in ("required_skill_entities", "preferred_skill_entities") for entity in merged[field] if isinstance(entity, Mapping))
    merged["mapping_suggestions"] = [suggestion for suggestion in merged["mapping_suggestions"] if isinstance(suggestion, Mapping) and comparison_key(suggestion.get("alias", "")) in valid_skill_aliases]
    merged["enrichment_diagnostics"] = _enrichment_coverage_diagnostics(
        source_description, mandatory_clauses,
        source_attested=source_attested,
    )
    return merged


_REQUIREMENT_HEADING_RE = re.compile(r"(?:^|\n)\s*(?:dein profil|ihr profil|deine qualifikationen|qualifikationen|anforderungen|das bringst du mit|das bringen sie mit|was du mitbringst|requirements|qualifications|your profile|what you bring)\s*[:\n]", re.I)


def _enrichment_coverage_diagnostics(
    description: str, clauses: list[dict[str, Any]], *, source_attested: bool = False,
) -> list[str]:
    if not description:
        return []
    fresh = source_attested or any(
        clause.get("scope_kind") or any(span.get("source_block_id") for span in clause.get("source_spans", []))
        for clause in clauses
    )
    if fresh:
        gaps = unquoted_candidate_block_ids(description, clauses, require_complete=source_attested)
        if gaps:
            return [f"coverage_warning:unquoted_candidate_blocks:{','.join(gaps)}"]
    if any(clause.get("required") is True for clause in clauses):
        return []
    if _REQUIREMENT_HEADING_RE.search(description):
        return ["coverage_warning:requirement_section_without_mandatory_clauses"]
    return ["coverage_warning:no_mandatory_clauses_extracted"] if len(description) >= 300 else []


def _parse_json_field(raw_value: Any) -> Any:
    if isinstance(raw_value, str) and raw_value.strip():
        try:
            return json.loads(raw_value)
        except json.JSONDecodeError:
            return None
    return None


def _normalise_enriched_at(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        return value
    return str(value)


def _cached_structured_row_to_enriched_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "location_type_raw": row.get("location_type_raw"),
        "location_type": row.get("location_type"),
        "seniority_raw": row.get("seniority_raw"),
        "seniority": row.get("seniority"),
        "required_skills": list(row.get("required_skills") or []),
        "required_skills_canonical": list(row.get("required_skills_canonical") or []),
        "required_skill_entities": _parse_json_field(row.get("required_skill_entities_json")) or [],
        "preferred_skills": list(row.get("preferred_skills") or []),
        "preferred_skills_canonical": list(row.get("preferred_skills_canonical") or []),
        "preferred_skill_entities": _parse_json_field(row.get("preferred_skill_entities_json")) or [],
        "responsibilities": list(row.get("responsibilities") or []),
        "domain_raw": row.get("domain_raw"),
        "domain": row.get("domain"),
        "tech_stack": list(row.get("tech_stack") or []),
        "years_experience_min": normalize_experience_bounds(row.get("years_experience_min"), row.get("years_experience_max"))["min"],
        "years_experience_max": normalize_experience_bounds(row.get("years_experience_min"), row.get("years_experience_max"))["max"],
        "experience_bounds_diagnostics": normalize_experience_bounds(row.get("years_experience_min"), row.get("years_experience_max"))["diagnostics"],
        "keywords": list(row.get("keywords") or []),
        "job_family_raw": row.get("job_family_raw"),
        "job_family": row.get("job_family"),
        "mapping_suggestions": _parse_json_field(row.get("mapping_suggestions_json")) or [],
        "domain_mapping_suggestions": _parse_json_field(row.get("domain_mapping_suggestions_json")) or [],
        "role_family_mapping_suggestions": _parse_json_field(row.get("role_family_mapping_suggestions_json")) or [],
        "enrichment_version": row.get("enrichment_version"),
        "enrichment_model": row.get("enrichment_model"),
        "enriched_at": _normalise_enriched_at(row.get("enriched_at")),
        "raw_job_fingerprint": row.get("raw_job_fingerprint"),
        "enrich_contract_fingerprint": row.get("enrich_contract_fingerprint"),
        "enrich_reuse_status": row.get("enrich_reuse_status"),
        **({"required_skill_proof_mode": row["required_skill_proof_mode"]} if row.get("required_skill_proof_mode") else {}),
    }


def _enrichment_description_lines(description: str) -> tuple[str, ...]:
    # Layout matters to extraction, but spacing within a line and line-ending
    # conventions should not invalidate an otherwise exact enrichment cache hit.
    return tuple(" ".join(line.split()) for line in description.splitlines() if line.strip())


def _verified_clause_identities(row: Mapping[str, Any]) -> set[str]:
    clauses = row.get("mandatory_clauses")
    if not isinstance(clauses, list):
        return set()
    return {
        str(clause.get("occurrence_id") or clause.get("clause_id") or index)
        for index, clause in enumerate(clauses)
        if isinstance(clause, Mapping) and clause.get("source_grounding") == "verified"
    }


def _rebase_grounded_cache_newlines(
    cached_payload: dict[str, Any], old_source: str, new_source: str,
) -> dict[str, Any] | None:
    """Map verified citations across CRLF/LF only, without selecting a new quote."""
    if old_source.replace("\r\n", "\n") != new_source.replace("\r\n", "\n"):
        return None
    old_cr = [match.start() for match in re.finditer(r"\r\n", old_source)]
    new_cr = [match.start() - index for index, match in enumerate(re.finditer(r"\r\n", new_source))]

    def rebase(offset: int) -> int | None:
        removed = bisect_left(old_cr, offset)
        if removed and old_cr[removed - 1] + 1 == offset:
            return None  # Splits a CRLF pair rather than identifying a text boundary.
        normalized = offset - removed
        return normalized + bisect_left(new_cr, normalized)

    clauses = []
    for clause in cached_payload["mandatory_clauses"]:
        if not isinstance(clause, dict):
            return None
        spans = []
        has_anchor = False
        for span in clause.get("source_spans") or []:
            if not isinstance(span, dict):
                return None
            start, end = span.get("start"), span.get("end")
            if start is None and end is None:
                spans.append(span)
                continue
            if (span.get("source_field") != "description" or type(start) is not int
                    or type(end) is not int or not 0 <= start < end <= len(old_source)):
                return None
            text = span.get("text")
            if not isinstance(text, str) or not text or not _source_quote_matches_at(
                _source_quote_pattern(text), old_source, start, end,
            ):
                return None
            new_start, new_end = rebase(start), rebase(end)
            if new_start is None or new_end is None:
                return None
            # Preserve the cited occurrence and match the current source's line endings.
            spans.append({**span, "text": new_source[new_start:new_end].strip(),
                          "start": new_start, "end": new_end})
            has_anchor = True
        if clause.get("source_grounding") == "verified" and not has_anchor:
            return None
        clauses.append({**clause, "source_spans": spans})
    return {**cached_payload, "mandatory_clauses": clauses}


# Two bindings per posting plus one contract fingerprint. Stay below the
# traditional SQLite limit of 999, even when imports contain thousands of jobs.
_ENRICH_REUSE_QUERY_BATCH_SIZE = 200


def _matching_enrichment_cache_rows(
    conn: sqlite3.Connection,
    requested: list[tuple[str, str]],
    contract_fingerprint: str,
) -> Iterator[tuple[str, str | None, str | None, str]]:
    for start in range(0, len(requested), _ENRICH_REUSE_QUERY_BATCH_SIZE):
        chunk = requested[start : start + _ENRICH_REUSE_QUERY_BATCH_SIZE]
        values = ",".join("(?,?)" for _ in chunk)
        yield from conn.execute(
            f"""WITH requested(job_url, raw_fingerprint) AS (VALUES {values})
                SELECT cached.job_url, cached.raw_job_fingerprint,
                       cached.enrich_contract_fingerprint, cached.payload_json
                FROM requested
                JOIN {_SQLITE_STRUCTURED_JOBS_TABLE} AS cached
                  ON cached.job_url = requested.job_url
                 AND COALESCE(cached.raw_job_fingerprint, '') = requested.raw_fingerprint
                 AND COALESCE(cached.enrich_contract_fingerprint, '') = ?""",
            [value for pair in chunk for value in pair] + [contract_fingerprint],
        )


def lookup_reusable_structured_jobs(
    normalized_jobs: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    raw_job_fingerprints: dict[str, str],
    enrich_contract_fingerprint: str,
) -> dict[str, dict[str, Any]]:
    if not normalized_jobs:
        return {}

    normalized_by_url = {
        str(job["job_url"]): job for job in normalized_jobs
        if job.get("job_url") and str(job["job_url"]) in raw_job_fingerprints
    }
    if not normalized_by_url:
        return {}
    requested = [(url, str(raw_job_fingerprints[url] or "")) for url in normalized_by_url]
    reusable_rows: dict[str, dict[str, Any]] = {}
    from fitcv.persistence import sqlite_connection

    with sqlite_connection(_sqlite_path(), timeout=30) as conn:
        _configure_sqlite_connection(conn)
        _ensure_sqlite_structured_jobs_table(conn)
        for job_url, raw_fingerprint, contract_fingerprint, payload_json in _matching_enrichment_cache_rows(
            conn, requested, str(enrich_contract_fingerprint or ""),
        ):
            normalized_job = normalized_by_url[job_url]
            legacy_fingerprintless = not raw_fingerprint or not contract_fingerprint
            if legacy_fingerprintless and _source_skills_for_enrichment(normalized_job):
                continue
            try:
                cached_payload = json.loads(str(payload_json or "{}"))
            except json.JSONDecodeError:
                continue
            if not isinstance(cached_payload, dict):
                continue
            cached_description = cached_payload.get("description_cleaned")
            current_description = get_enrichment_source_description(normalized_job)
            grounded = _verified_clause_identities(cached_payload)
            if grounded and cached_description != current_description:
                # Unlike ordinary spacing changes, newline encoding is safe when
                # every stored citation can be mapped to the same occurrence.
                if not isinstance(cached_description, str):
                    continue
                rebased = _rebase_grounded_cache_newlines(cached_payload, cached_description, current_description)
                if rebased is None:
                    continue
                cached_payload = rebased
            if isinstance(cached_description, str) and cached_description.strip() and (
                _enrichment_description_lines(cached_description) != _enrichment_description_lines(current_description)
            ):
                continue
            merged_row = merge_scraped_and_enriched(
                normalized_job,
                {
                    **cached_payload,
                    "raw_job_fingerprint": raw_job_fingerprints[job_url],
                    "enrich_contract_fingerprint": enrich_contract_fingerprint,
                    "enrich_reuse_status": REUSED_CACHED_ENRICHMENT_STATUS,
                },
                config,
            )
            missing_grounded = grounded - _verified_clause_identities(merged_row)
            if missing_grounded:
                if not source_attested_skill_mode(merged_row):
                    continue
                # Preserve exact cache reuse when the only missing records
                # are generated fallback duplicates that the new verified
                # source roots supersede. Any real source/graph degradation
                # still requires fresh enrichment.
                old_missing = [clause for clause in cached_payload.get("mandatory_clauses") or []
                               if isinstance(clause, dict)
                               and str(clause.get("occurrence_id") or clause.get("clause_id") or "") in missing_grounded]
                deduped = _dedupe_grounded_fallbacks(
                    [*(merged_row.get("mandatory_clauses") or []), *old_missing], source_attested=True,
                )
                if len(old_missing) != len(missing_grounded) or missing_grounded.intersection(
                    _verified_clause_identities({"mandatory_clauses": deduped})
                ):
                    continue
            if _is_semantically_blank_enrichment_row(merged_row):
                continue
            reusable_rows[job_url] = merged_row
    return reusable_rows


# ── integration: LLM call ─────────────────────────────────────────────────────

class EnrichRuntimeError(RuntimeError):
    """Expose normalized runtime failure to stage retry policy."""

    def __init__(self, failure: LlmRuntimeFailure) -> None:
        super().__init__(failure.message)
        self.failure = failure


def _is_item_scoped_recoverable_failure(failure: LlmRuntimeFailure) -> bool:
    return failure.scope == "item" and (
        failure.stage in {"parse", "validate"}
        or (failure.stage == "adapter" and failure.retryable)
    )


def _execute_enrich_runtime(
    job: dict[str, Any],
    config: dict[str, Any],
    *,
    adapter: LlmAdapter | None = None,
    enrich_request: dict[str, Any] | None = None,
    resolved_route: LlmRouting | None = None,
    transport_pool: LlmTransportPool | None = None,
) -> LlmRuntimeResult:
    request_record = enrich_request or build_enrich_request(job, config, resolved_route=resolved_route)
    request = request_record["request"]

    def _parser(response: LlmAdapterResponse) -> dict[str, Any]:
        raw_text = response.raw_text
        try:
            decoded = json.loads(raw_text)
        except (json.JSONDecodeError, ValueError):
            return parse_extraction_response(raw_text, config)
        if not isinstance(decoded, dict):
            return parse_extraction_response(raw_text, config)
        try:
            parsed = _apply_structured_normalization(decoded, config)
        except _ValidationError:
            return parse_extraction_response(raw_text, config)
        errors = _invalid_array_diagnostics(decoded)
        if (
            isinstance(decoded.get("location_type"), str)
            and decoded.get("location_type")
            and parsed.get("location_type") is None
        ):
            errors.append("coercion_warning:location_type:invalid_enum")
        if (
            isinstance(decoded.get("seniority"), str)
            and decoded.get("seniority")
            and parsed.get("seniority") is None
        ):
            errors.append("coercion_warning:seniority:invalid_enum")
        return {"parsed": parsed, "errors": errors, "raw_response": raw_text}

    def _validator(value: Any) -> LlmValidationResult:
        is_valid = (
            isinstance(value, dict)
            and isinstance(value.get("parsed"), dict)
            and isinstance(value.get("errors"), list)
        )
        return LlmValidationResult(
            valid=is_valid,
            errors=[] if is_valid else ["Enrichment parser returned invalid contract."],
            details={},
        )

    return execute_llm_task(
        request,
        parser=_parser,
        validator=_validator,
        adapter=adapter,
        resolved_route=request_record["route"],
        transport_pool=transport_pool,
        retry_policy={"maximum_attempts": 1, "initial_backoff_seconds": 0},
    )


def _enrich_result_to_row(
    job: dict[str, Any],
    config: dict[str, Any],
    result: LlmRuntimeResult,
) -> dict[str, Any]:
    if result.status != "succeeded" or not isinstance(result.parsed_value, dict):
        failure = result.failure or LlmRuntimeFailure(
            stage="validate",
            code="validation_error",
            message="Enrichment runtime returned no parsed value.",
        )
        if failure.stage == "validate" and failure.code == "validation_error":
            failure = LlmRuntimeFailure(
                stage=failure.stage,
                code="enrichment_contract_invalid",
                message=failure.message,
                retryable=failure.retryable,
                http_status=failure.http_status,
                provider_diagnostics=failure.provider_diagnostics,
            )
        raise EnrichRuntimeError(failure)

    if getattr(result.provenance, "routing_part", "") != "enrich_extraction":
        raise EnrichRuntimeError(
            LlmRuntimeFailure(
                stage="validate",
                code="enrichment_routing_mismatch",
                message="Enrichment runtime provenance does not match enrich_extraction.",
            )
        )
    if result.validation is not None and not result.validation.valid:
        raise EnrichRuntimeError(
            LlmRuntimeFailure(
                stage="validate",
                code="enrichment_contract_invalid",
                message="; ".join(result.validation.errors) or "Enrichment result failed validation.",
            )
        )

    extraction = result.parsed_value
    parsed = extraction.get("parsed")
    errors = extraction.get("errors")
    if not isinstance(parsed, dict) or not isinstance(errors, list):
        raise EnrichRuntimeError(
            LlmRuntimeFailure(
                stage="validate",
                code="enrichment_contract_invalid",
                message="Enrichment result must contain parsed and errors fields.",
            )
        )

    diagnostics = [str(error) for error in errors if str(error).startswith("coercion_warning:")]
    fatal_errors = [str(error) for error in errors if not str(error).startswith("coercion_warning:")]
    if fatal_errors:
        raise EnrichRuntimeError(
            LlmRuntimeFailure(
                stage="parse",
                code="malformed_extraction",
                message="; ".join(fatal_errors),
                retryable=True,
            )
        )
    actual_model = getattr(result.provenance, "model", "")
    merged = merge_scraped_and_enriched(job, {**parsed, **({"enrichment_model": actual_model} if actual_model else {})}, config)
    if diagnostics:
        merged["enrichment_diagnostics"] = [*(merged.get("enrichment_diagnostics") or []), *diagnostics]
    if _is_semantically_blank_enrichment_row(merged):
        raise EnrichRuntimeError(
            LlmRuntimeFailure(
                stage="validate",
                code="blank_enrichment",
                message="Enrichment response contained no usable structured fields.",
                retryable=True,
            )
        )
    return merged


def _build_enrichment_fallback_row(
    job: dict[str, Any],
    config: dict[str, Any],
    failure: LlmRuntimeFailure,
    *,
    attempts: int,
) -> dict[str, Any]:
    row = merge_scraped_and_enriched(job, {}, config)
    row.update(
        {
            "enrich_reuse_status": ENRICHMENT_FALLBACK_STATUS,
            "enrichment_failure": {
                "stage": failure.stage,
                "code": failure.code,
                "message": failure.message,
                "retryable": failure.retryable,
                "scope": failure.scope,
                "attempts": attempts,
            },
        }
    )
    return row


def enrich_job(
    job: dict[str, Any], config: dict[str, Any], *,
    enrich_request: dict[str, Any] | None = None,
    resolved_route: LlmRouting | None = None,
    transport_pool: LlmTransportPool | None = None,
) -> dict[str, Any]:
    """Extract structured fields through shared LLM runtime."""
    transport_pool = transport_pool or get_llm_transport_pool()
    result = _execute_enrich_runtime(
        job, config, enrich_request=enrich_request,
        resolved_route=resolved_route, transport_pool=transport_pool,
    )
    return _enrich_result_to_row(job, config, result)


def _enrich_one(
    job: dict[str, Any],
    config: dict[str, Any],
    *,
    job_event_callback: Callable[[dict[str, Any]], None] | None = None,
    runtime_observation_callback: Callable[[dict[str, Any]], None] | None = None,
    input_index: int = 0,
    cancellation_callback: Callable[[], None] | None = None,
    resolved_route: LlmRouting | None = None,
    transport_pool: LlmTransportPool | None = None,
) -> dict[str, Any]:
    """Enrich one job with System-owned fixed-backoff retry semantics."""
    maximum_attempts = get_system_maximum_attempts(config)
    backoff_seconds = get_system_initial_backoff_seconds(config)
    job_url = extract_job_url(job)

    for attempt_number in range(1, maximum_attempts + 1):
        if cancellation_callback is not None:
            cancellation_callback()
        started_at = time.monotonic()
        if job_event_callback and job_url:
            try:
                job_event_callback({"phase": "job_start", "job_url": job_url})
            except Exception:  # noqa: BLE001
                pass
        try:
            request_record = build_enrich_request(job, config, resolved_route=resolved_route)
            if runtime_observation_callback is None:
                try:
                    enriched = enrich_job(
                        job, config, enrich_request=request_record,
                        resolved_route=resolved_route, transport_pool=transport_pool,
                    )
                except TypeError as exc:
                    if "unexpected keyword argument" not in str(exc):
                        raise
                    enriched = enrich_job(job, config)
            else:
                try:
                    result = _execute_enrich_runtime(
                        job, config, enrich_request=request_record,
                        resolved_route=resolved_route, transport_pool=transport_pool,
                    )
                except TypeError as exc:
                    if "unexpected keyword argument" not in str(exc):
                        raise
                    result = _execute_enrich_runtime(job, config)
                try:
                    runtime_observation_callback(
                        {
                            "contract_version": "llm_runtime_observation_v1",
                            "scope_key": str(
                                job.get("raw_job_fingerprint")
                                or build_raw_job_fingerprint(job)["fingerprint"]
                            ),
                            "input_index": input_index,
                            "invocation_index": attempt_number,
                            "evidence": project_llm_runtime_evidence(result),
                        }
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("runtime observation callback failed", exc_info=True)
                enriched = _enrich_result_to_row(job, config, result)
        except EnrichRuntimeError as exc:
            failure = exc.failure
            retryable_rate_limit = (
                failure.stage == "adapter"
                and failure.code == "adapter_http_error"
                and failure.http_status == 429
            )
            retryable_failure = failure.retryable or retryable_rate_limit
            if not _is_item_scoped_recoverable_failure(failure):
                raise
            if attempt_number < maximum_attempts and retryable_failure:
                if backoff_seconds > 0:
                    time.sleep(backoff_seconds)
                continue
            logger.warning(
                "Enrichment fallback for job %r after %d attempts: %s",
                job.get("title") or job.get("job_url"),
                attempt_number,
                failure.message,
            )
            enriched = _build_enrichment_fallback_row(
                job,
                config,
                failure,
                attempts=attempt_number,
            )
            break

        if job_event_callback and job_url:
            try:
                job_event_callback(
                    {
                        "phase": "job_done",
                        "job_url": job_url,
                        "elapsed_secs": int(max(0.0, time.monotonic() - started_at)),
                    }
                )
            except Exception:  # noqa: BLE001
                pass
        return enriched

    if "enriched" in locals():
        if job_event_callback and job_url:
            try:
                job_event_callback(
                    {
                        "phase": "job_done",
                        "job_url": job_url,
                        "elapsed_secs": int(max(0.0, time.monotonic() - started_at)),
                    }
                )
            except Exception:  # noqa: BLE001
                pass
        return enriched
    raise RuntimeError("enrichment attempts exhausted")


def enrich_batch(
    normalized_jobs: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    job_event_callback: Callable[[dict[str, Any]], None] | None = None,
    runtime_observation_callback: Callable[[dict[str, Any]], None] | None = None,
    on_item_complete: Callable[[dict[str, Any]], None] | None = None,
    cancellation_callback: Callable[[], None] | None = None,
    transport_pool: LlmTransportPool | None = None,
) -> list[dict[str, Any]]:
    """Enrich one job per future while returning rows in input order."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    concurrency = get_stage_runtime_concurrency(
        config,
        stage="enrich",
        default=8,
    )
    if not normalized_jobs:
        return []
    transport_pool = transport_pool or get_llm_transport_pool()
    try:
        resolved_route = resolve_llm_routing("enrich_extraction", runtime_config=config)
    except Exception:
        resolved_route = None

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        future_to_idx = {
            executor.submit(
                _enrich_one,
                job,
                config,
                job_event_callback=job_event_callback,
                runtime_observation_callback=runtime_observation_callback,
                input_index=idx,
                cancellation_callback=cancellation_callback,
                resolved_route=resolved_route,
                transport_pool=transport_pool,
            ): idx
            for idx, job in enumerate(normalized_jobs)
        }
        results: list[dict[str, Any] | None] = [None] * len(normalized_jobs)
        try:
            for future in as_completed(future_to_idx):
                if cancellation_callback is not None:
                    cancellation_callback()
                idx = future_to_idx[future]
                row = future.result()
                results[idx] = row
                if on_item_complete is not None:
                    try:
                        on_item_complete(row)
                    except Exception:  # noqa: BLE001
                        logger.warning("on_item_complete callback failed for item %d", idx, exc_info=True)
        except BaseException:
            for future in future_to_idx:
                future.cancel()
            raise
    return [row for row in results if row is not None]


# ── structured-job upsert ─────────────────────────────────────────────────────

_MERGE_COLUMNS = [
    "title", "company_name", "company_id", "location", "contract_type",
    "experience_level", "sector", "salary_min", "salary_max", "salary_currency",
    "applications_count", "published_at", "location_type_raw", "location_type",
    "seniority_raw", "seniority", "required_skills", "required_skills_canonical",
    "required_skill_entities_json", "qualifications", "education", "certifications",
    "employment_constraints", "mandatory_clauses_json", "preferred_skills", "preferred_skills_canonical",
    "preferred_skill_entities_json", "responsibilities", "responsibilities_canonical",
    "domain_raw", "domain", "tech_stack", "tech_stack_canonical",
    "years_experience_min", "years_experience_max", "keywords", "keywords_canonical",
    "job_family_raw", "job_family", "mapping_suggestions_json", "domain_mapping_suggestions_json",
    "role_family_mapping_suggestions_json", "description_cleaned",
    "enrichment_version", "enrichment_model", "enriched_at",
    "raw_job_fingerprint", "enrich_contract_fingerprint", "enrich_reuse_status",
]

_STAGING_SCHEMA_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("job_url", "STRING", "REQUIRED"),
    ("title", "STRING", "NULLABLE"),
    ("company_name", "STRING", "NULLABLE"),
    ("company_id", "STRING", "NULLABLE"),
    ("location", "STRING", "NULLABLE"),
    ("contract_type", "STRING", "NULLABLE"),
    ("experience_level", "STRING", "NULLABLE"),
    ("sector", "STRING", "NULLABLE"),
    ("salary_min", "FLOAT64", "NULLABLE"),
    ("salary_max", "FLOAT64", "NULLABLE"),
    ("salary_currency", "STRING", "NULLABLE"),
    ("applications_count", "INT64", "NULLABLE"),
    ("published_at", "DATE", "NULLABLE"),
    ("location_type_raw", "STRING", "NULLABLE"),
    ("location_type", "STRING", "NULLABLE"),
    ("seniority_raw", "STRING", "NULLABLE"),
    ("seniority", "STRING", "NULLABLE"),
    ("required_skills", "STRING", "REPEATED"),
    ("required_skills_canonical", "STRING", "REPEATED"),
    ("required_skill_entities_json", "STRING", "NULLABLE"),
    ("qualifications", "STRING", "REPEATED"),
    ("education", "STRING", "REPEATED"),
    ("certifications", "STRING", "REPEATED"),
    ("employment_constraints", "STRING", "REPEATED"),
    ("mandatory_clauses_json", "STRING", "NULLABLE"),
    ("preferred_skills", "STRING", "REPEATED"),
    ("preferred_skills_canonical", "STRING", "REPEATED"),
    ("preferred_skill_entities_json", "STRING", "NULLABLE"),
    ("responsibilities", "STRING", "REPEATED"),
    ("responsibilities_canonical", "STRING", "REPEATED"),
    ("domain_raw", "STRING", "NULLABLE"),
    ("domain", "STRING", "NULLABLE"),
    ("tech_stack", "STRING", "REPEATED"),
    ("tech_stack_canonical", "STRING", "REPEATED"),
    ("years_experience_min", "FLOAT64", "NULLABLE"),
    ("years_experience_max", "FLOAT64", "NULLABLE"),
    ("keywords", "STRING", "REPEATED"),
    ("keywords_canonical", "STRING", "REPEATED"),
    ("job_family_raw", "STRING", "NULLABLE"),
    ("job_family", "STRING", "NULLABLE"),
    ("mapping_suggestions_json", "STRING", "NULLABLE"),
    ("domain_mapping_suggestions_json", "STRING", "NULLABLE"),
    ("role_family_mapping_suggestions_json", "STRING", "NULLABLE"),
    ("description_cleaned", "STRING", "NULLABLE"),
    ("enrichment_version", "STRING", "NULLABLE"),
    ("enrichment_model", "STRING", "NULLABLE"),
    ("enriched_at", "TIMESTAMP", "NULLABLE"),
    ("raw_job_fingerprint", "STRING", "NULLABLE"),
    ("enrich_contract_fingerprint", "STRING", "NULLABLE"),
    ("enrich_reuse_status", "STRING", "NULLABLE"),
)

_STRUCTURED_JSON_LIST_FIELDS: tuple[tuple[str, str], ...] = (
    ("required_skill_entities", "required_skill_entities_json"),
    ("mandatory_clauses", "mandatory_clauses_json"),
    ("preferred_skill_entities", "preferred_skill_entities_json"),
    ("mapping_suggestions", "mapping_suggestions_json"),
    ("domain_mapping_suggestions", "domain_mapping_suggestions_json"),
    ("role_family_mapping_suggestions", "role_family_mapping_suggestions_json"),
)

_STRUCTURED_SCHEMA_KEYS: frozenset[str] = frozenset(
    ["job_url", *_MERGE_COLUMNS]
)


def _project_enriched_row(
    row: dict[str, Any],
    *,
    schema_keys: frozenset[str],
    json_list_fields: tuple[tuple[str, str], ...],
    extra_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    mapped: dict[str, Any] = {}
    if extra_fields:
        mapped.update(extra_fields)
    for key in schema_keys:
        if key in row:
            mapped[key] = row[key]
    for source_key, target_key in json_list_fields:
        if source_key in row:
            mapped[target_key] = json.dumps(row.get(source_key, []), ensure_ascii=False)
    return mapped

def _map_to_structured_jobs_row(row: dict[str, Any]) -> dict[str, Any]:
    return _project_enriched_row(
        row,
        schema_keys=_STRUCTURED_SCHEMA_KEYS,
        json_list_fields=_STRUCTURED_JSON_LIST_FIELDS,
    )


def load_structured_jobs(
    enriched: list[dict[str, Any]],
    config: dict[str, Any],
) -> int:
    """Upsert enriched job rows into local sqlite structured-jobs cache."""
    cacheable_rows = [row for row in enriched if not _is_semantically_blank_enrichment_row(row)]
    if not cacheable_rows:
        return 0

    from fitcv.persistence import sqlite_connection

    with sqlite_connection(_sqlite_path(), timeout=30) as conn:
        _configure_sqlite_connection(conn)
        _ensure_sqlite_structured_jobs_table(conn)
        rows = []
        for row in cacheable_rows:
            job_url = str(row.get("job_url") or "").strip()
            if not job_url:
                continue
            rows.append(
                (
                    job_url,
                    str(row.get("raw_job_fingerprint") or ""),
                    str(row.get("enrich_contract_fingerprint") or ""),
                    json.dumps(row, ensure_ascii=False),
                    _normalise_enriched_at(row.get("enriched_at")) or datetime.now(tz=timezone.utc).isoformat(),
                )
            )
        conn.executemany(
            f"""
            INSERT INTO {_SQLITE_STRUCTURED_JOBS_TABLE}
                (job_url, raw_job_fingerprint, enrich_contract_fingerprint, payload_json, enriched_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(job_url) DO UPDATE SET
                raw_job_fingerprint=excluded.raw_job_fingerprint,
                enrich_contract_fingerprint=excluded.enrich_contract_fingerprint,
                payload_json=excluded.payload_json,
                enriched_at=excluded.enriched_at
            """,
            rows,
        )
        conn.commit()
    return len(rows)


# ── run-scoped append ──────────────────────────────────────────────────────────

# Ordered columns for run_structured_jobs (same order as DDL).
_RUN_SCHEMA_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("run_id",               "STRING",    "REQUIRED"),
    ("job_url",              "STRING",    "REQUIRED"),
    ("title",                "STRING",    "NULLABLE"),
    ("company_name",         "STRING",    "NULLABLE"),
    ("location",             "STRING",    "NULLABLE"),
    ("actual_location",      "JSON",      "NULLABLE"),
    ("language_requirements", "JSON",     "NULLABLE"),
    ("contract_type",        "STRING",    "NULLABLE"),
    ("experience_level",     "STRING",    "NULLABLE"),
    ("published_at",         "DATE",      "NULLABLE"),
    ("location_type_raw",    "STRING",    "NULLABLE"),
    ("location_type",        "STRING",    "NULLABLE"),
    ("seniority_raw",        "STRING",    "NULLABLE"),
    ("seniority",            "STRING",    "NULLABLE"),
    ("required_skills",      "STRING",    "REPEATED"),
    ("required_skills_canonical", "STRING", "REPEATED"),
    ("required_skill_entities_json", "STRING", "NULLABLE"),
    ("qualifications", "STRING", "REPEATED"),
    ("education", "STRING", "REPEATED"),
    ("certifications", "STRING", "REPEATED"),
    ("employment_constraints", "STRING", "REPEATED"),
    ("mandatory_clauses_json", "STRING", "NULLABLE"),
    ("preferred_skills",     "STRING",    "REPEATED"),
    ("preferred_skills_canonical", "STRING", "REPEATED"),
    ("preferred_skill_entities_json", "STRING", "NULLABLE"),
    ("responsibilities",     "STRING",    "REPEATED"),
    ("responsibilities_canonical", "STRING", "REPEATED"),
    ("domain_raw",           "STRING",    "NULLABLE"),
    ("domain",               "STRING",    "NULLABLE"),
    ("tech_stack",           "STRING",    "REPEATED"),
    ("tech_stack_canonical", "STRING",    "REPEATED"),
    ("years_experience_min", "FLOAT64",   "NULLABLE"),
    ("years_experience_max", "FLOAT64",   "NULLABLE"),
    ("keywords",             "STRING",    "REPEATED"),
    ("keywords_canonical",   "STRING",    "REPEATED"),
    ("job_family_raw",       "STRING",    "NULLABLE"),
    ("job_family",           "STRING",    "NULLABLE"),
    ("mapping_suggestions_json", "STRING", "NULLABLE"),
    ("domain_mapping_suggestions_json", "STRING", "NULLABLE"),
    ("role_family_mapping_suggestions_json", "STRING", "NULLABLE"),
    ("description_cleaned",  "STRING",    "NULLABLE"),
    ("enrichment_version",   "STRING",    "NULLABLE"),
    ("enrichment_model",     "STRING",    "NULLABLE"),
    ("enriched_at",          "TIMESTAMP", "NULLABLE"),
    ("raw_job_fingerprint",  "STRING",    "NULLABLE"),
    ("enrich_contract_fingerprint", "STRING", "NULLABLE"),
    ("enrich_reuse_status",  "STRING",    "NULLABLE"),
    ("semantic_snapshot",    "JSON",      "NULLABLE"),
)

_RUN_SCHEMA_KEYS: frozenset[str] = frozenset(name for name, _, _ in _RUN_SCHEMA_FIELDS)


def _map_to_run_structured_jobs_row(
    row: dict[str, Any],
    run_id: str,
) -> dict[str, Any]:
    """Project an enriched row into the run_structured_jobs schema, injecting run_id."""
    mapped = _project_enriched_row(
        row,
        schema_keys=_RUN_SCHEMA_KEYS - {"run_id"},
        json_list_fields=_STRUCTURED_JSON_LIST_FIELDS,
        extra_fields={"run_id": run_id},
    )
    if row.get("run_job_id") not in (None, ""):
        mapped["run_job_id"] = row["run_job_id"]
    # The local run payload can retain source attribution without changing the table schema.
    if isinstance(row.get("company_name_attribution"), dict):
        mapped["company_name_attribution"] = dict(row["company_name_attribution"])
    if row.get("enrichment_diagnostics"):
        mapped["enrichment_diagnostics"] = list(row["enrichment_diagnostics"])
    if row.get("required_skill_proof_mode"):
        mapped["required_skill_proof_mode"] = row["required_skill_proof_mode"]
    return mapped


def _run_structured_storage_key(row: dict[str, Any]) -> str:
    for key in job_identity_index_keys(row):
        if key.startswith(("run:", "fp:")):
            return key
    return str(row.get("job_url") or "")


def _ensure_sqlite_run_structured_jobs_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS run_structured_jobs (
            run_id TEXT NOT NULL,
            job_url TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            enriched_at TEXT,
            PRIMARY KEY (run_id, job_url)
        )
        """
    )
    conn.commit()



def load_run_structured_jobs(
    enriched: list[dict[str, Any]],
    run_id: str,
    config: dict[str, Any],
) -> int:
    """Append run-scoped enriched job rows into local sqlite table."""
    rows = [_map_to_run_structured_jobs_row(row, run_id) for row in enriched]
    db_path = _sqlite_path()
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    from fitcv.persistence import sqlite_connection

    with sqlite_connection(db_path) as conn:
        _configure_sqlite_connection(conn)
        _ensure_sqlite_run_structured_jobs_table(conn)
        changes_before_upsert = conn.total_changes
        conn.executemany(
            """
            INSERT INTO run_structured_jobs(run_id, job_url, payload_json, enriched_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(run_id, job_url) DO UPDATE SET
                payload_json = excluded.payload_json,
                enriched_at = excluded.enriched_at
            WHERE payload_json IS NOT excluded.payload_json
               OR enriched_at IS NOT excluded.enriched_at
            """,
            [
                (
                    str(row["run_id"]),
                    _run_structured_storage_key(row),
                    json.dumps(row, ensure_ascii=False),
                    str(row.get("enriched_at") or ""),
                )
                for row in rows
            ],
        )
        run_job_cols = {
            str(col[1] or "")
            for col in conn.execute("PRAGMA table_info(run_jobs)").fetchall()
        }
        if "query_projection_version" in run_job_cols and conn.execute(
            "SELECT 1 FROM pipeline_runs WHERE run_id=? LIMIT 1",
            (run_id,),
        ).fetchone() is not None:
            from fitcv_cp import sqlite_store as cp_sqlite_store

            if conn.total_changes > changes_before_upsert:
                conn.execute(
                    "UPDATE pipeline_runs SET row_revision=row_revision+1 WHERE run_id=?",
                    (run_id,),
                )
            cp_sqlite_store._refresh_run_job_query_projections_in_conn(conn, run_id)
        conn.commit()
    return len(rows)


def _sqlite_path() -> str:
    from fitcv.persistence import get_local_sqlite_path

    return get_local_sqlite_path()


def _configure_sqlite_connection(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=30000;")


def _ensure_sqlite_structured_jobs_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_SQLITE_STRUCTURED_JOBS_TABLE} (
            job_url TEXT PRIMARY KEY,
            raw_job_fingerprint TEXT,
            enrich_contract_fingerprint TEXT,
            payload_json TEXT NOT NULL,
            enriched_at TEXT
        )
        """
    )
