"""@meta
name: evidence
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.evidence.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

"""Evidence retrieval and final evidence selection for CV analysis.

Public API
----------
normalise_evidence_item  : convert a raw profile entry to the canonical evidence schema
score_evidence_item      : compatibility skill-support score for one evidence item
retrieve_evidence_bundle : retrieve channel pools, merge/dedupe, and select final evidence
retrieve_evidence        : compatibility wrapper that returns final selected evidence only
store_evidence_selection : persist selected evidence to local sqlite store
"""

import copy
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from fitcv.candidate import (
    converge_candidate_profile_for_runtime,
    flatten_skills,
    managed_candidate_profile_provenance,
)
from fitcv.config import get_embedding_model, normalize_embedding_config, normalize_evidence_retrieval_config
from fitcv.shortlist_progress import shortlist_embedding_activity
from fitcv.semantic_snapshot import (
    build_semantic_snapshot,
    compile_semantic_policy,
    project_alias_equivalence,
    runtime_semantic_map,
)
from fitcv.contracts import (
    ANALYSIS_CHANNEL_IDS,
    CV_ANALYSIS_REUSE_SCHEMA_VERSION,
    DOMAIN_ALIGNMENT_CHANNEL,
    REQUIRED_SKILL_SUPPORT_CHANNEL,
    RESPONSIBILITY_ALIGNMENT_CHANNEL,
    ROLE_ALIGNMENT_CHANNEL,
    SHORTLIST_PROOF_RETRIEVAL_MODE,
    SHORTLIST_SEMANTIC_DEFERRED_REASON,
    build_requirement_occurrences,
)
from fitcv.embeddings import (
    SEMANTIC_EMBEDDING_BACKENDS,
    build_embedding_backend_metadata,
    build_embedding_contract_fingerprint,
    build_embedding_request_identity,
    generate_embedding_with_metadata,
    get_embedding_backend,
    prepare_embedding_request_text,
    validate_embedding_vector,
)
from fitcv.ranking import _normalize_text, _role_family_neighbors, infer_role_family
from fitcv.rule_filter import canonicalize_skill
from fitcv.requirement_source_blocks import (
    compound_shared_scope_unverified, complete_group_scope, exact_clause_quote, literal_skill_mention,
    SOURCE_ATTESTED_SCOPE_REVISION, source_attested_skill_mode, verified_skill_leaves,
)


def bounded_term_values(
    values: Any,
    *,
    limit: int = 8,
    max_chars: int = 160,
) -> list[str]:
    """Return stable, first-seen, case-insensitively deduplicated terms."""
    result: list[str] = []
    seen: set[str] = set()
    for value in list(values or []):
        text = " ".join(str(value or "").split())[:max_chars].strip()
        key = text.casefold()
        if not text or key in seen:
            continue
        seen.add(key)
        result.append(text)
        if len(result) >= limit:
            break
    return result

REQUIREMENT_SUPPORT_POLICY_VERSION = "requirement-support-v8"
EXPERIENCE_EVIDENCE_POLICY_VERSION = "experience-evidence-v1"
EXPERIENCE_EVIDENCE_MODES = frozenset({"loose", "full", "strict"})
_QUALIFIER_CONTEXT_TERMS = (
    "enterprise",
    "production",
    "cloud",
    "classroom",
    "training",
    "on-prem",
    "on premise",
    "real_time",
)
_QUALIFIER_CONTEXT_ALIASES = {
    "enterprise": ("enterprise", "unternehmensumfeld"),
    "production": ("production", "produktion", "produktionsumgebung"),
    "commercial": ("commercial", "business"),
    "professional": ("professional", "workplace"),
    "cloud": ("cloud",),
    "classroom": ("classroom",),
    "training": ("training",),
    "on-prem": ("on-prem", "on premise"),
    "real_time": ("real time", "real-time", "echtzeit"),
}
_QUALIFIER_NEGATION_TERMS = (
    "no",
    "not",
    "never",
    "without",
    "haven't",
    "didn't",
    "kein",
    "keine",
    "keinen",
    "nicht",
    "nie",
    "ohne",
)


SKILL_OVERLAP_WEIGHT: float = 0.70
BUSINESS_VALUE_WEIGHT: float = 0.30
EVIDENCE_PROJECTION_SCHEMA_VERSION = "candidate-evidence.v1"
EVIDENCE_SECTIONS = (
    "experiences",
    "education",
    "projects",
    "achievements",
    "certifications",
    "volunteering",
)
RETRIEVAL_CHANNELS = ANALYSIS_CHANNEL_IDS
DEFAULT_CHANNEL_POOL_SIZE = 4
DEFAULT_SEMANTIC_ALIGNMENT_ENABLED = False
DEFAULT_REQUIRED_SKILL_LEXICAL_WEIGHT = 0.70
DEFAULT_REQUIRED_SKILL_SEMANTIC_WEIGHT = 0.30
DEFAULT_ROLE_LEXICAL_WEIGHT = 0.60
DEFAULT_ROLE_SEMANTIC_WEIGHT = 0.40
DEFAULT_RESPONSIBILITY_LEXICAL_WEIGHT = 0.25
DEFAULT_RESPONSIBILITY_SEMANTIC_WEIGHT = 0.75
DEFAULT_DOMAIN_LEXICAL_WEIGHT = 0.40
DEFAULT_DOMAIN_SEMANTIC_WEIGHT = 0.60
SEMANTIC_METHOD_DISABLED = "disabled"
SEMANTIC_METHOD_EMBEDDING = "embedding_similarity"
SEMANTIC_METHOD_LEXICAL = "lexical_similarity"
ROLE_ALIGNMENT_NEIGHBOR_SCORE = 0.75

_UUID_NAMESPACE = uuid.NAMESPACE_OID
DEFAULT_EXPERIENCE_ENTRY_TOP_K = 2
DEFAULT_PROJECT_ENTRY_TOP_K = 2
DEFAULT_ACHIEVEMENT_TOP_K = 1
DEFAULT_BULLETS_PER_EXPERIENCE = 2
DEFAULT_HIGHLIGHTS_PER_PROJECT = 2
DEFAULT_STACK_LINES_PER_PROJECT = 2
_CANDIDATE_EMBEDDING_CACHE_MAX = 512
_SEMANTIC_RUNTIME_EMBEDDING_CACHE_MAX = 512
# A run commonly retains hundreds of shared document vectors plus thousands
# of query vectors. Give the LRU room for recurring job texts without making
# the per-job memo or process-wide candidate cache unbounded.
_SEMANTIC_RUN_VECTOR_CACHE_MAX = 2048
_SEMANTIC_RUN_REQUEST_CACHE_MAX = 2048
_CANDIDATE_EMBEDDING_CACHE: OrderedDict[str, "_CachedEvidenceEmbedding"] = OrderedDict()
_CANDIDATE_EMBEDDING_CACHE_LOCK = threading.Lock()
_INFLIGHT_EMBEDDINGS: dict[str, Future["_EvidenceEmbeddingOutcome"]] = {}
_INFLIGHT_EMBEDDINGS_LOCK = threading.Lock()
_STOPWORDS = {
    "a",
    "an",
    "and",
    "for",
    "in",
    "of",
    "on",
    "or",
    "the",
    "to",
    "with",
}


@dataclass(frozen=True)
class SelectionQuotas:
    experience_entry_top_k: int = DEFAULT_EXPERIENCE_ENTRY_TOP_K
    project_entry_top_k: int = DEFAULT_PROJECT_ENTRY_TOP_K
    achievement_top_k: int = DEFAULT_ACHIEVEMENT_TOP_K

    def as_dict(self) -> dict[str, int]:
        return {
            "experience_entry_top_k": int(self.experience_entry_top_k),
            "project_entry_top_k": int(self.project_entry_top_k),
            "achievement_top_k": int(self.achievement_top_k),
        }


@dataclass(frozen=True)
class SelectionTrimming:
    bullets_per_experience: int = DEFAULT_BULLETS_PER_EXPERIENCE
    highlights_per_project: int = DEFAULT_HIGHLIGHTS_PER_PROJECT
    stack_lines_per_project: int = DEFAULT_STACK_LINES_PER_PROJECT

    def as_dict(self) -> dict[str, int]:
        return {
            "bullets_per_experience": int(self.bullets_per_experience),
            "highlights_per_project": int(self.highlights_per_project),
            "stack_lines_per_project": int(self.stack_lines_per_project),
        }


@dataclass(frozen=True)
class SelectionPolicy:
    channel_weights: dict[str, float]
    multi_channel_bonus: float
    type_weight_factor: float
    residual_score_factor: float
    new_type_bonus: float
    same_type_penalty: float
    requirement_gain_weight: float
    quotas: SelectionQuotas
    trimming: SelectionTrimming

    def as_dict(self) -> dict[str, Any]:
        return {
            "channel_weights": {str(key): float(value) for key, value in self.channel_weights.items()},
            "multi_channel_bonus": float(self.multi_channel_bonus),
            "type_weight_factor": float(self.type_weight_factor),
            "residual_score_factor": float(self.residual_score_factor),
            "new_type_bonus": float(self.new_type_bonus),
            "same_type_penalty": float(self.same_type_penalty),
            "requirement_gain_weight": float(self.requirement_gain_weight),
            "quotas": self.quotas.as_dict(),
            "trimming": self.trimming.as_dict(),
        }


@dataclass(frozen=True)
class SemanticAlignmentSettings:
    enabled: bool
    model: str
    required_skill_lexical_weight: float
    required_skill_semantic_weight: float
    role_lexical_weight: float
    role_semantic_weight: float
    responsibility_lexical_weight: float
    responsibility_semantic_weight: float
    domain_lexical_weight: float
    domain_semantic_weight: float
    channel_pool_size: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "model": str(self.model),
            "required_skill_lexical_weight": float(self.required_skill_lexical_weight),
            "required_skill_semantic_weight": float(self.required_skill_semantic_weight),
            "role_lexical_weight": float(self.role_lexical_weight),
            "role_semantic_weight": float(self.role_semantic_weight),
            "responsibility_lexical_weight": float(self.responsibility_lexical_weight),
            "responsibility_semantic_weight": float(self.responsibility_semantic_weight),
            "domain_lexical_weight": float(self.domain_lexical_weight),
            "domain_semantic_weight": float(self.domain_semantic_weight),
            "channel_pool_size": int(self.channel_pool_size),
        }


def _selection_policy_model(config: dict[str, Any] | None) -> SelectionPolicy:
    selection_policy: dict[str, Any] = {}
    if isinstance(config, dict):
        normalized = normalize_evidence_retrieval_config(config)
        selection_policy = dict((normalized.get("evidence_retrieval") or {}).get("selection_policy") or {})
    channel_weights = dict(selection_policy.get("channel_weights") or {})
    quotas = dict(selection_policy.get("quotas") or {})
    trimming = dict(selection_policy.get("trimming") or {})
    requirement_gain_weight = selection_policy.get("requirement_gain_weight")
    return SelectionPolicy(
        channel_weights={
            REQUIRED_SKILL_SUPPORT_CHANNEL: float(channel_weights.get(REQUIRED_SKILL_SUPPORT_CHANNEL, 0.40)),
            RESPONSIBILITY_ALIGNMENT_CHANNEL: float(channel_weights.get(RESPONSIBILITY_ALIGNMENT_CHANNEL, 0.30)),
            ROLE_ALIGNMENT_CHANNEL: float(channel_weights.get(ROLE_ALIGNMENT_CHANNEL, 0.15)),
            DOMAIN_ALIGNMENT_CHANNEL: float(channel_weights.get(DOMAIN_ALIGNMENT_CHANNEL, 0.15)),
        },
        multi_channel_bonus=float(selection_policy.get("multi_channel_bonus", 0.05)),
        type_weight_factor=float(selection_policy.get("type_weight_factor", 0.10)),
        residual_score_factor=float(selection_policy.get("residual_score_factor", 0.05)),
        new_type_bonus=float(selection_policy.get("new_type_bonus", 0.03)),
        same_type_penalty=float(selection_policy.get("same_type_penalty", 0.02)),
        requirement_gain_weight=float(
            requirement_gain_weight if requirement_gain_weight is not None else 0.10
        ),
        quotas=SelectionQuotas(
            experience_entry_top_k=int(quotas.get("experience_entry_top_k", DEFAULT_EXPERIENCE_ENTRY_TOP_K)),
            project_entry_top_k=int(quotas.get("project_entry_top_k", DEFAULT_PROJECT_ENTRY_TOP_K)),
            achievement_top_k=int(quotas.get("achievement_top_k", DEFAULT_ACHIEVEMENT_TOP_K)),
        ),
        trimming=SelectionTrimming(
            bullets_per_experience=int(trimming.get("bullets_per_experience", DEFAULT_BULLETS_PER_EXPERIENCE)),
            highlights_per_project=int(trimming.get("highlights_per_project", DEFAULT_HIGHLIGHTS_PER_PROJECT)),
            stack_lines_per_project=int(trimming.get("stack_lines_per_project", DEFAULT_STACK_LINES_PER_PROJECT)),
        ),
    )


def _cv_analysis_policy_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    return _selection_policy_model(config).as_dict()


def _normalize_optional_text(value: Any) -> str:
    return str(value or "").strip()




def _canonicalize_json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): _canonicalize_json_value(value[key])
            for key in sorted(value)
        }
    if isinstance(value, list):
        return [_canonicalize_json_value(item) for item in value]
    if isinstance(value, tuple):
        return [_canonicalize_json_value(item) for item in value]
    if isinstance(value, set):
        return sorted(_canonicalize_json_value(item) for item in value)
    if isinstance(value, str):
        return value.strip()
    return value


def _stable_json_fingerprint(payload: dict[str, Any]) -> str:
    payload_json = json.dumps(
        _canonicalize_json_value(payload),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()


def _normalize_text_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    normalized: list[str] = []
    seen_values: set[str] = set()
    for value in values:
        text = _normalize_optional_text(value)
        if not text:
            continue
        lowered = text.lower()
        if lowered in seen_values:
            continue
        seen_values.add(lowered)
        normalized.append(text)
    return normalized


def _canonicalize_terms(values: list[str]) -> list[str]:
    canonical: list[str] = []
    seen_terms: set[str] = set()
    for value in values:
        normalized = _normalize_text(value)
        if not normalized or normalized in seen_terms:
            continue
        seen_terms.add(normalized)
        canonical.append(normalized)
    return canonical


def _canonicalize_term_set(values: list[str]) -> set[str]:
    return set(_canonicalize_terms(values))


def _build_evidence_id(*parts: str) -> str:
    seed = "|".join(_normalize_optional_text(part) for part in parts)
    return str(uuid.uuid5(_UUID_NAMESPACE, seed))


def _extract_canonical_entities(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    extracted: list[str] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        canonical = _normalize_optional_text(value.get("canonical"))
        if canonical:
            extracted.append(canonical)
    return extracted


def _parse_duration_qualifier(text: str) -> dict[str, Any] | None:
    normalized = _normalize_optional_text(text).casefold().replace(",", ".")
    match = re.search(
        r"\b(?:(at\s+least|minimum|mindestens|more\s+than|mehr\s+als|"
        r"less\s+than|under|weniger\s+als|at\s+most|no\s+more\s+than|"
        r"not\s+more\s+than|no\s+less\s+than|not\s+less\s+than)\s+)?"
        r"(\d+(?:\.\d+)?)\s*(\+|plus)?\s*(years?|yrs?|jahre|jahren|"
        r"months?|monate|monat)\b",
        normalized,
    )
    if not match:
        return None
    prefix = str(match.group(1) or "").strip()
    comparator = "gte"
    if prefix in {"more than", "mehr als"}:
        comparator = "gt"
    elif prefix in {"less than", "under", "weniger als"}:
        comparator = "lt"
    elif prefix in {"at most", "no more than", "not more than"}:
        comparator = "lte"
    if match.group(3) or prefix in {"at least", "minimum", "mindestens", "no less than", "not less than"}:
        comparator = "gte"
    unit = match.group(4)
    amount = float(match.group(2))
    result = {
        "comparator": comparator,
        "months": int(round(amount * (12 if unit.startswith(("year", "yr", "jahr")) else 1))),
    }
    if re.search(
        r"\b(?:not|never|without|kein(?:e|en)?|nicht|nie|ohne)\b",
        normalized[max(0, match.start() - 48):match.start()],
    ):
        result["negated"] = True
    return result


def _parse_requirement_qualifiers(text: str) -> dict[str, Any]:
    normalized = _normalize_optional_text(text).casefold()
    qualifiers: dict[str, Any] = {}
    duration = _parse_duration_qualifier(normalized)
    if duration:
        qualifiers["duration"] = duration
    context = [
        term
        for term, aliases in _QUALIFIER_CONTEXT_ALIASES.items()
        if any(re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", normalized) for alias in aliases)
    ]
    if context:
        qualifiers["context"] = {"all_of": sorted(set(context))}
    level_match = re.search(
        r"(?<!\w)(b[12]|c[12]|beginner|intermediate|advanced|"
        r"grundkenntnisse|fortgeschrittene(?:n|r)?)(?!\w)",
        normalized,
    )
    if level_match:
        qualifiers["level"] = {"value": level_match.group(1)}
    return qualifiers


_EXPERIENCE_REQUIREMENT_MARKERS = (
    "commercial",
    "employment",
    "leadership",
    "owned",
    "ownership",
    "professional",
    "production",
    "senior",
    "tenure",
    "years of experience",
    "year of experience",
    "previous experience",
    "workplace",
)
_WRITTEN_DURATION_MARKER = re.compile(
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|several)\s+years?\b"
)
_PROJECT_ACCEPTANCE_MARKERS = (
    "academic project",
    "academic projects",
    "coursework",
    "student project",
    "student projects",
    "project experience",
    "projects accepted",
    "projects considered",
)


def _project_acceptance_is_affirmed(text: str, marker: str) -> bool:
    normalized = _normalize_optional_text(text).casefold()
    match = re.search(rf"(?<!\w){re.escape(marker)}(?!\w)", normalized)
    if not match:
        return False
    context = normalized[max(0, match.start() - 48):match.end() + 48]
    return not bool(
        re.search(
            r"\b(?:do\s+not|does\s+not|don't|doesn't|not|never|without|no|"
            r"insufficient|rejected|reject|not\s+accepted|not\s+considered|"
            r"do\s+not\s+count|does\s+not\s+count|don't\s+count)\b",
            context,
        )
    )


def experience_requirement_policy(
    requirement_text: str,
    descriptor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized = _normalize_optional_text(requirement_text).casefold()
    qualifiers = dict((descriptor or {}).get("qualifiers") or _parse_requirement_qualifiers(requirement_text))
    reasons = [
        marker
        for marker in _EXPERIENCE_REQUIREMENT_MARKERS
        if marker in normalized
    ]
    if "duration" in qualifiers:
        reasons.append("duration")
    if any(term in set(dict(qualifiers.get("context") or {}).get("all_of") or []) for term in ("production", "enterprise")):
        reasons.append("context")
    if _WRITTEN_DURATION_MARKER.search(normalized):
        reasons.append("duration")
    return {
        "experience_shaped": bool(reasons),
        "explicit_project_acceptance": any(
            _project_acceptance_is_affirmed(normalized, marker)
            for marker in _PROJECT_ACCEPTANCE_MARKERS
        ),
        "gap_reasons": list(dict.fromkeys(reasons)),
    }


def _is_project_evidence(item: dict[str, Any] | None) -> bool:
    metadata = item or {}
    evidence_type = str(metadata.get("evidence_type") or "").strip().lower()
    source_section = str(metadata.get("source_section") or "").strip().lower()
    return evidence_type == "project_entry" or (
        evidence_type == "candidate_evidence" and source_section == "projects"
    )


def _is_professional_experience_evidence(item: dict[str, Any] | None) -> bool:
    metadata = item or {}
    evidence_type = str(metadata.get("evidence_type") or "").strip().lower()
    source_section = str(metadata.get("source_section") or "").strip().lower()
    return evidence_type == "experience_entry" or source_section in {
        "experience",
        "experiences",
        "employment",
        "work_history",
    }


def _strict_professional_evidence_required(
    requirement_text: str,
    item: dict[str, Any] | None,
    config: dict[str, Any] | None,
    descriptor: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    policy = experience_requirement_policy(requirement_text, descriptor)
    required = (
        policy["experience_shaped"]
        and resolve_experience_evidence_mode(config) == "strict"
        and not policy["explicit_project_acceptance"]
        and not _is_professional_experience_evidence(item)
    )
    return policy, required


def _strip_requirement_qualifiers(text: str) -> str:
    stripped = _normalize_optional_text(text).casefold()
    stripped = re.sub(
        r"\b(?:(?:at\s+least|minimum|mindestens|more\s+than|mehr\s+als|"
        r"less\s+than|under|weniger\s+als|at\s+most|no\s+more\s+than|"
        r"not\s+more\s+than|no\s+less\s+than|not\s+less\s+than)\s+)?"
        r"\d+(?:[.,]\d+)?\s*(?:\+|plus)?\s*(?:years?|yrs?|jahre|jahren|"
        r"months?|monate|monat)\b",
        " ",
        stripped,
    )
    stripped = re.sub(
        r"\b(?:in|with|for|from|used|use|experience|experienced|kenntnisse|erfahrung)\b",
        " ",
        stripped,
    )
    for aliases in _QUALIFIER_CONTEXT_ALIASES.values():
        for term in aliases:
            stripped = re.sub(rf"(?<!\w){re.escape(term)}(?!\w)", " ", stripped)
    stripped = re.sub(
        r"\b(?:b[12]|c[12]|beginner|intermediate|advanced|"
        r"grundkenntnisse|fortgeschrittene(?:n|r)?)\b",
        " ",
        stripped,
    )
    return re.sub(r"\s+", " ", stripped).strip(" ,;:-")


def _requirement_instance_id(
    *,
    canonical_skill: str,
    requirement: str,
    qualifiers: dict[str, Any],
    ordinal: int,
    duplicate_count: int,
) -> str | None:
    if not qualifiers and duplicate_count == 1:
        return None
    digest = _stable_json_fingerprint(
        {
            "canonical_skill": canonical_skill,
            "requirement": _normalize_optional_text(requirement).casefold(),
            "qualifiers": qualifiers,
            "ordinal": ordinal,
        }
    )[:12]
    return f"required_skill_instance:{canonical_skill}:{digest}"


def _descriptor_requirement_ref(descriptor: dict[str, Any]) -> str:
    return str(
        descriptor.get("source_requirement_id")
        or descriptor.get("requirement_instance_id")
        or descriptor.get("requirement_id")
        or ""
    )


# These expressions identify an introductory capability requirement, not a
# proficiency, years-of-experience or professional-context waiver. Preserve
# the original wording and its parsed qualifiers; never split an unverified
# conjunction or treat a phrase's individually mentioned tools as full proof.
_INTRODUCTORY_SKILL_PREFIX = re.compile(
    r"^(?:practical foundations in|basic understanding of|basic knowledge of|"
    r"initial experience (?:with|in)|first experience (?:with|in)|"
    r"erste erfahrung(?:en)? (?:mit|in(?: der| dem)?)|kenntnisse in|"
    r"grundverständnis von)\s+", re.IGNORECASE,
)
_TYPED_SKILL_ALIASES = {
    "datenanalyse": "data analysis",
    "künstliche intelligenz": "artificial intelligence",
    "cloud services": "cloud computing",
    "version control tools such as git": "version control",
}
_BASIC_CONCEPT_EXAMPLES = {
    # A directly demonstrated use of the named example proves elementary
    # understanding of this concept, not arbitrary tools or advanced DevOps.
    "basic understanding of version control tools such as git": ("git",),
    "basic understanding of cloud services": ("azure machine learning", "google bigquery"),
}


def _typed_skill_canonical(requirement: str, canonical: str, config: dict[str, Any] | None) -> str:
    normalized = _normalize_optional_text(requirement).casefold().strip(" .;:")
    concept = _INTRODUCTORY_SKILL_PREFIX.sub("", normalized).strip()
    # Explicit compound leaves have already been separated by the source
    # contract. A remaining unparsed compound must not become one skill.
    if re.search(r"\b(?:and|or|und|oder)\b|[,/;]", concept):
        return canonicalize_skill(concept, config)
    chosen = _TYPED_SKILL_ALIASES.get(concept)
    if chosen is None and concept != normalized:
        # If the entity already provides a specific canonical name, retain
        # it. Otherwise take only the exact residual capability name.
        original = _normalize_optional_text(canonical).casefold()
        chosen = canonical if original and original not in {normalized, _strip_requirement_qualifiers(normalized)} else concept
    if chosen is None:
        chosen = _TYPED_SKILL_ALIASES.get(_normalize_optional_text(canonical).casefold(), canonical)
    return canonicalize_skill(chosen or requirement, config)


def source_attested_skill_value_matches(job, leaf, quote, config=None):
    """Treat the exact source witness, not provider paraphrase, as proof identity.

    Accept orthographic normalization, trusted whole-skill aliases, and the
    literal shared prefix/suffix of a verified compound parent. Never let a
    matching anchor establish a different extracted value or invented scope.
    """
    def wording(value):
        return " ".join(str(value or "").casefold().split()).rstrip(" .!?;")

    def neutral_subject(value):
        return re.sub(r"^(?:you are|you have|du bist|du hast|sie sind|sie haben)\s+", "", wording(value))

    value = wording(leaf.get("value") or quote)
    witness = wording(quote)
    if not value or not witness:
        return False
    if value == witness or neutral_subject(value) == neutral_subject(witness):
        return True

    # Whole-string taxonomy aliases are authorized configuration, not a
    # fuzzy semantic rewrite. Restrict this to a bare source skill.
    anchor = wording(leaf.get("skill_text") or _strip_requirement_qualifiers(quote))
    if witness == anchor and canonicalize_skill(value, config) == canonicalize_skill(witness, config):
        return True

    if not leaf.get("compound_child"):
        return False
    oid = str(leaf.get("occurrence_id") or "")
    description = str(job.get("description_cleaned") or job.get("description") or "")
    clauses = {
        str(c.get("occurrence_id")): c for c in job.get("mandatory_clauses") or []
        if isinstance(c, dict) and c.get("occurrence_id") and c.get("source_grounding") == "verified"
    }
    parents = [c for c in clauses.values() if oid in (c.get("child_occurrence_ids") or [])]
    if len(parents) != 1 or exact_clause_quote(parents[0], description) is None:
        return False
    parent = parents[0]
    direct = [clauses.get(str(cid)) for cid in parent.get("child_occurrence_ids") or []]
    if not direct or any(c is None or exact_clause_quote(c, description) is None for c in direct):
        return False
    parent_span = parent["source_spans"][0]
    spans = [c["source_spans"][0] for c in direct]
    prefix = description[parent_span["start"]:min(s["start"] for s in spans)]
    suffix = description[max(s["end"] for s in spans):parent_span["end"]]
    return value in {wording(prefix + quote), wording(quote + suffix), wording(prefix + quote + suffix)}


def build_required_skill_descriptors(
    job_context: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    entities = [
        entity for entity in list(job_context.get("required_skill_entities") or [])
        if isinstance(entity, dict)
    ]
    raw_skills = [str(value).strip() for value in list(job_context.get("required_skills") or []) if str(value).strip()]
    canonical_skills = [
        str(value).strip()
        for value in list(job_context.get("required_skills_canonical") or [])
        if str(value).strip()
    ]
    pairs: list[tuple[str, str, str]] = []
    if entities:
        pairs = [
            (
                str(entity.get("raw_text") or entity.get("canonical") or "").strip(),
                canonicalize_skill(
                    str(
                        entity.get("canonical")
                        or _strip_requirement_qualifiers(
                            str(entity.get("raw_text") or "")
                        )
                        or entity.get("raw_text")
                        or ""
                    ).strip(),
                    config,
                ),
                str(entity.get("source_requirement_id") or "").strip(),
            )
            for entity in entities
            if str(entity.get("raw_text") or entity.get("canonical") or "").strip()
        ]
    elif raw_skills:
        pairs = [
            (
                raw_skill,
                canonicalize_skill(
                    _strip_requirement_qualifiers(raw_skill) or raw_skill,
                    config,
                ),
                "",
            )
            for raw_skill in raw_skills
        ]
    else:
        pairs = [
            (canonical, canonicalize_skill(canonical, config), "")
            for canonical in canonical_skills
        ]

    source_attested = source_attested_skill_mode(job_context)
    prepared: list[tuple[str, str, dict[str, Any], str]] = []
    # Flat extracted concepts are retrieval hints in the experimental mode,
    # regardless of whether a provider guessed a source ID. Only the exact
    # source-attested clause can create an assessable descriptor.
    for original, canonical, source_requirement_id in (() if source_attested else pairs):
        canonical_skill = _typed_skill_canonical(original, canonical or original, config)
        if not canonical_skill:
            continue
        requirement = original or canonical_skill
        prepared.append(
            (
                requirement,
                canonical_skill,
                _parse_requirement_qualifiers(requirement),
                source_requirement_id,
            )
        )

    scoped_ids: set[str] = set()
    if source_attested:
        source = str(job_context.get("description_cleaned") or job_context.get("description") or "")
        for leaf, quote in verified_skill_leaves(job_context):
            if not source_attested_skill_value_matches(job_context, leaf, quote, config):
                continue
            occurrence_id = str(leaf["occurrence_id"])
            hint = str(leaf.get("skill_text") or "").strip()
            if hint and not literal_skill_mention(quote, hint):
                continue
            anchor = hint or _strip_requirement_qualifiers(quote)
            canonical = canonicalize_skill(anchor, config)
            if not canonical:
                continue
            requirement = str(leaf.get("value") or quote).strip()
            span = leaf["source_spans"][0]
            is_bare = " ".join(quote.casefold().split()).rstrip(".!?") == " ".join(anchor.casefold().split()).rstrip(".!?")
            if not leaf.get("compound_child"):
                # The existing structural assessor handles longer standalone
                # skill claims and suite components against their full source.
                if not is_bare or not complete_group_scope(source, span["start"], span["end"]):
                    continue
            else:
                # A child within a valid group inherits the parent's scope.
                # If that shared scope isn't represented by typed qualifiers,
                # a bare matching candidate skill is partial, never full.
                if not is_bare or compound_shared_scope_unverified(job_context, occurrence_id):
                    scoped_ids.add(occurrence_id)
            qualifiers = {**_parse_requirement_qualifiers(quote), **_parse_requirement_qualifiers(requirement),
                          **(leaf.get("qualifiers") or {})}
            prepared.append((requirement, canonical, qualifiers, occurrence_id))

    for leaf in (() if source_attested else job_context.get("mandatory_clauses") or []):
        if (
            not isinstance(leaf, dict)
            or leaf.get("source_grounding") != "verified"
            or leaf.get("required") is False
            or leaf.get("compound_operator")
            or leaf.get("clause_type") not in {"required_skill", "technical"}
            # Newly extracted source-anchored standalone facts are matched by
            # StructuralSkillProof against the complete clause and exact skill
            # anchor. Keep the ordinary path for legacy and compound leaves.
            or leaf.get("scope_kind") in {"job_condition", "application_instruction"}
            or (leaf.get("skill_text") and not leaf.get("compound_child"))
        ):
            continue
        requirement = str(leaf.get("value") or "").strip()
        occurrence_id = str(leaf.get("occurrence_id") or "").strip()
        # Reuse an exact source entity's canonical concept when available.
        # The authoritative leaf still receives its own occurrence reference.
        aliases = {skill for wording, skill, _, _ in prepared
                   if _normalize_optional_text(wording).casefold().rstrip(" .;:")
                   == _normalize_optional_text(requirement).casefold().rstrip(" .;:")}
        canonical = _typed_skill_canonical(
            requirement, next(iter(aliases)) if len(aliases) == 1 else _strip_requirement_qualifiers(requirement), config,
        )
        if canonical and occurrence_id:
            qualifiers = _parse_requirement_qualifiers(requirement)
            if isinstance(leaf.get("qualifiers"), dict):
                qualifiers.update(leaf["qualifiers"])
            prepared.append((requirement, canonical, qualifiers, occurrence_id))

    grouped: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    group_order: list[tuple[str, str, str, str]] = []
    for requirement, canonical_skill, qualifiers, source_requirement_id in prepared:
        key = (
            canonical_skill,
            _normalize_optional_text(requirement).casefold(),
            _stable_json_fingerprint(qualifiers),
            source_requirement_id,
        )
        group = grouped.setdefault(
            key,
            {
                "requirement": requirement,
                "canonical_skill": canonical_skill,
                "qualifiers": qualifiers,
                "source_requirement_id": source_requirement_id,
                "original_requirements": [],
            },
        )
        if requirement not in group["original_requirements"]:
            group["original_requirements"].append(requirement)
        if key not in group_order:
            group_order.append(key)

    canonical_group_counts: dict[str, int] = {}
    for key in group_order:
        canonical_group_counts[key[0]] = canonical_group_counts.get(key[0], 0) + 1
    sorted_groups = sorted(group_order)
    descriptors: list[dict[str, Any]] = []
    for key in group_order:
        group = grouped[key]
        requirement = str(group["requirement"])
        canonical_skill = str(group["canonical_skill"])
        qualifiers = dict(group["qualifiers"])
        ordinal = sorted_groups.index(key) + 1
        requirement_id = f"required_skill:{canonical_skill}"
        descriptor = {
            "requirement_id": requirement_id,
            "requirement": requirement,
            "canonical_skill": canonical_skill,
            "original_requirements": list(group["original_requirements"]),
            "requirement_type": "required_skill",
            "requirement_priority": "must_have",
        }
        examples = _BASIC_CONCEPT_EXAMPLES.get(_normalize_optional_text(requirement).casefold().rstrip(" .;:"), ())
        if examples:
            descriptor["support_skill_alternatives"] = [canonicalize_skill(value, config) for value in examples]
        if group["source_requirement_id"]:
            descriptor["source_requirement_id"] = str(group["source_requirement_id"])
        if qualifiers:
            descriptor["qualifiers"] = qualifiers
        if group["source_requirement_id"] in scoped_ids:
            descriptor["shared_source_scope_unverified"] = True
        instance_id = _requirement_instance_id(
            canonical_skill=canonical_skill,
            requirement=requirement,
            qualifiers=qualifiers,
            ordinal=ordinal,
            duplicate_count=canonical_group_counts[canonical_skill],
        )
        if instance_id:
            descriptor["requirement_instance_id"] = instance_id
        descriptors.append(descriptor)
    return descriptors


def _tokenize(value: str) -> set[str]:
    normalized = _normalize_text(value)
    if not normalized:
        return set()
    return {
        token
        for token in normalized.split()
        if len(token) > 1 and token not in _STOPWORDS
    }


def _overlap_ratio(lhs: set[str], rhs: set[str]) -> float:
    if not lhs or not rhs:
        return 0.0
    return len(lhs & rhs) / len(rhs)


def _clamp_score(value: float) -> float:
    return max(0.0, min(float(value), 1.0))


def _cosine_similarity(
    lhs: Sequence[float], rhs: Sequence[float],
    *, norms: OrderedDict[int, tuple[Sequence[float], float]] | None = None,
) -> float:
    if not lhs or not rhs or len(lhs) != len(rhs):
        return 0.0
    numerator = sum(left * right for left, right in zip(lhs, rhs, strict=False))
    def norm(vector: Sequence[float]) -> float:
        if norms is not None and isinstance(vector, tuple):
            cached = norms.get(id(vector))
            if cached is not None and cached[0] is vector:
                norms.move_to_end(id(vector))
                return cached[1]
            result = math.sqrt(sum(value * value for value in vector))
            # Keep the vector alive with the norm, preventing object-ID reuse.
            _remember_lru(norms, id(vector), (vector, result), _SEMANTIC_RUNTIME_EMBEDDING_CACHE_MAX)
            return result
        return math.sqrt(sum(value * value for value in vector))

    lhs_norm = norm(lhs)
    rhs_norm = norm(rhs)
    if lhs_norm <= 0.0 or rhs_norm <= 0.0:
        return 0.0
    return _clamp_score(numerator / (lhs_norm * rhs_norm))


def _semantic_alignment_settings_model(config: dict[str, Any] | None) -> SemanticAlignmentSettings:
    semantic_alignment: dict[str, Any] = {}
    if isinstance(config, dict):
        normalized = normalize_evidence_retrieval_config(config)
        retrieval_config = dict(normalized.get("evidence_retrieval") or {})
        semantic_alignment = dict(retrieval_config.get("semantic_alignment") or {})
    return SemanticAlignmentSettings(
        enabled=bool(
            semantic_alignment.get("enabled", DEFAULT_SEMANTIC_ALIGNMENT_ENABLED)
            if isinstance(config, dict)
            else False
        ),
        model=str(semantic_alignment.get("model") or get_embedding_model(config or {})),
        required_skill_lexical_weight=float(
            semantic_alignment.get(
                "required_skill_lexical_weight",
                DEFAULT_REQUIRED_SKILL_LEXICAL_WEIGHT,
            )
        ),
        required_skill_semantic_weight=float(
            semantic_alignment.get(
                "required_skill_semantic_weight",
                DEFAULT_REQUIRED_SKILL_SEMANTIC_WEIGHT,
            )
        ),
        role_lexical_weight=float(
            semantic_alignment.get(
                "role_lexical_weight",
                DEFAULT_ROLE_LEXICAL_WEIGHT,
            )
        ),
        role_semantic_weight=float(
            semantic_alignment.get(
                "role_semantic_weight",
                DEFAULT_ROLE_SEMANTIC_WEIGHT,
            )
        ),
        responsibility_lexical_weight=float(
            semantic_alignment.get(
                "responsibility_lexical_weight",
                DEFAULT_RESPONSIBILITY_LEXICAL_WEIGHT,
            )
        ),
        responsibility_semantic_weight=float(
            semantic_alignment.get(
                "responsibility_semantic_weight",
                DEFAULT_RESPONSIBILITY_SEMANTIC_WEIGHT,
            )
        ),
        domain_lexical_weight=float(
            semantic_alignment.get("domain_lexical_weight", DEFAULT_DOMAIN_LEXICAL_WEIGHT)
        ),
        domain_semantic_weight=float(
            semantic_alignment.get("domain_semantic_weight", DEFAULT_DOMAIN_SEMANTIC_WEIGHT)
        ),
        channel_pool_size=int(
            semantic_alignment.get("channel_pool_size", DEFAULT_CHANNEL_POOL_SIZE)
        ),
    )


def _semantic_alignment_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    return _semantic_alignment_settings_model(config).as_dict()


def resolve_experience_evidence_mode(config: dict[str, Any] | None) -> str:
    normalized = normalize_evidence_retrieval_config(config)
    value = str((normalized.get("evidence_retrieval") or {}).get("experience_evidence_mode") or "full").strip().lower()
    return value if value in EXPERIENCE_EVIDENCE_MODES else "full"


def _cv_analysis_profile_payload(profile: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "skills": list(profile.get("skills") or []),
        "years_experience": profile.get("years_experience"),
        "preferences": dict(profile.get("preferences") or {}),
        "experiences": list(profile.get("experiences") or []),
        "education": list(profile.get("education") or []),
        "projects": list(profile.get("projects") or []),
        "achievements": list(profile.get("achievements") or []),
        "certifications": list(profile.get("certifications") or []),
        "volunteering": list(profile.get("volunteering") or []),
    }
    return {
        key: value
        for key, value in payload.items()
        if value not in (None, "", [], {})
    }


def build_cv_analysis_contract_fingerprint(config: dict[str, Any]) -> dict[str, Any]:
    semantic_settings = _semantic_alignment_settings(config)
    payload = {
        "schema_version": CV_ANALYSIS_REUSE_SCHEMA_VERSION,
        "requirement_support_policy_version": REQUIREMENT_SUPPORT_POLICY_VERSION,
        "experience_evidence_policy_version": EXPERIENCE_EVIDENCE_POLICY_VERSION,
        "experience_evidence_mode": resolve_experience_evidence_mode(config),
        "evidence_top_k": int(config.get("pipeline", {}).get("evidence_top_k", 0) or 0),
        "semantic_alignment": semantic_settings,
        "selection_policy": _cv_analysis_policy_settings(config),
        "fit_label_thresholds": dict(
            (config.get("ranking_policy") or {}).get("fit_label_thresholds") or {}
        ),
        "role_taxonomy": dict(config.get("role_taxonomy") or {}),
    }
    if semantic_settings.get("enabled"):
        payload["embedding_contract"] = build_embedding_contract_fingerprint(config)
    return {
        "payload": payload,
        "fingerprint": _stable_json_fingerprint(payload),
    }


def build_cv_analysis_input_fingerprint(
    profile: dict[str, Any],
    job_context: dict[str, Any] | list[str],
    config: dict[str, Any],
    *,
    evidence_projection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    semantic_policy = config.get("semantic_policy")
    if not isinstance(semantic_policy, dict):
        semantic_policy = compile_semantic_policy(config)
    raw_required_skills = (
        sorted(str(value) for value in list(job_context.get("required_skills") or []))
        if isinstance(job_context, dict)
        else sorted(str(value) for value in list(job_context))
    )
    raw_preferred_skills = (
        sorted(str(value) for value in list(job_context.get("preferred_skills") or []))
        if isinstance(job_context, dict)
        else []
    )
    candidate_snapshot = build_semantic_snapshot(
        "candidate",
        "cv-analysis-candidate",
        {"candidate_skills": flatten_skills(profile)},
        semantic_policy,
    )
    required_snapshot = build_semantic_snapshot(
        "criteria",
        "cv-analysis-required",
        {"must_have_skills": raw_required_skills},
        semantic_policy,
    )
    preferred_snapshot = build_semantic_snapshot(
        "criteria",
        "cv-analysis-preferred",
        {"must_have_skills": raw_preferred_skills},
        semantic_policy,
    )
    semantic_alias_equivalence = {
        "candidate_skills": project_alias_equivalence(
            candidate_snapshot, "candidate_skills", semantic_policy
        ),
        "required_skills": project_alias_equivalence(
            required_snapshot, "must_have_skills", semantic_policy
        ),
        "preferred_skills": project_alias_equivalence(
            preferred_snapshot, "must_have_skills", semantic_policy
        ),
    }
    coerced_job_context = _coerce_job_context(job_context)
    requirement_descriptors = build_required_skill_descriptors(
        dict(job_context) if isinstance(job_context, dict) else {"required_skills": list(job_context)},
        config,
    )
    job_payload = {
        "raw_job_fingerprint": str(coerced_job_context.get("raw_job_fingerprint") or ""),
        "job_title": str(coerced_job_context.get("job_title") or ""),
        "job_family": str(coerced_job_context.get("job_family") or ""),
        "domain": str(coerced_job_context.get("domain") or ""),
        "required_skills": list(coerced_job_context.get("required_skills") or []),
        "preferred_skills": list(coerced_job_context.get("preferred_skills") or []),
        "responsibilities": list(coerced_job_context.get("responsibilities") or []),
        "years_experience_min": job_context.get("years_experience_min") if isinstance(job_context, dict) else None,
        "years_experience_max": job_context.get("years_experience_max") if isinstance(job_context, dict) else None,
        "fit_label": str(job_context.get("fit_label") or "") if isinstance(job_context, dict) else "",
        "baseline_fit": job_context.get("baseline_fit") if isinstance(job_context, dict) else None,
        "baseline_fit_label": str(job_context.get("baseline_fit_label") or "") if isinstance(job_context, dict) else "",
        "score_status": str(job_context.get("score_status") or "") if isinstance(job_context, dict) else "",
        **({
            "required_skill_proof_mode": job_context["required_skill_proof_mode"],
            "source_skill_clauses": list(job_context.get("mandatory_clauses") or []),
            "source_attested_scope_revision": SOURCE_ATTESTED_SCOPE_REVISION,
        } if isinstance(job_context, dict) and source_attested_skill_mode(job_context) else {}),
        "requirement_descriptors": [
            {
                key: value
                for key, value in descriptor.items()
                if key != "original_requirements"
            }
            for descriptor in sorted(
                requirement_descriptors,
                key=_descriptor_requirement_ref,
            )
        ],
    }
    payload = {
        "requirement_support_policy_version": REQUIREMENT_SUPPORT_POLICY_VERSION,
        **managed_candidate_profile_provenance(profile),
        "profile": _cv_analysis_profile_payload(profile),
        "requirement_resolutions": [
            {
                key: value
                for key, value in dict(item).items()
                if key in {
                    "candidate_profile_id",
                    "candidate_profile_revision",
                    "source_profile_fingerprint",
                    "resolution_key",
                    "requirement_instance_id",
                    "resolution_action",
                    "resolution_payload",
                }
            }
            for item in sorted(
                list(config.get("_requirement_resolutions") or []),
                key=lambda value: (
                    str(value.get("resolution_key") or ""),
                    str(value.get("requirement_instance_id") or ""),
                ),
            )
            if isinstance(item, dict)
        ],
        "evidence_projection_fingerprint": str(
            (evidence_projection or build_evidence_projection(profile)).get("fingerprint") or ""
        ),
        "semantic_alias_equivalence": semantic_alias_equivalence,
        "job": {
            key: value
            for key, value in job_payload.items()
            if value not in (None, "", [], {})
        },
        "contract_fingerprint": build_cv_analysis_contract_fingerprint(config)["fingerprint"],
    }
    return {
        "payload": payload,
        "fingerprint": _stable_json_fingerprint(payload),
    }


def snapshot_evidence_embedding_cache(runtime_state: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Take a bounded, read-only snapshot of successful embeddings, not failure state."""
    cache = (runtime_state or {}).get("embedding_cache")
    return MappingProxyType(dict(cache) if isinstance(cache, Mapping) else {})


def _semantic_runtime_state(
    *, inherited_embedding_cache: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "embedding_cache": OrderedDict(),
        "_prepared_embedding_requests": OrderedDict(),
        "_inherited_embedding_cache": inherited_embedding_cache,
        "deterministic_input_rejections": OrderedDict(),
        "semantic_backend_id": None,
        "semantic_backend_metadata": {},
        "semantic_backend_failed": False,
        "semantic_backend_failure_count": 0,
        "semantic_refreshable_failure": False,
        "semantic_item_rejection_count": 0,
        "semantic_input_rejection_count": 0,
        "candidate_embedding_fresh_count": 0,
        "candidate_embedding_reused_count": 0,
        "job_embedding_fresh_count": 0,
        "job_embedding_reused_count": 0,
    }


def _semantic_job_runtime_state(run_state: dict[str, Any]) -> dict[str, Any]:
    """Share run operations and caches while isolating one job's scoring provenance."""
    return {
        "_run_state": run_state,
        "embedding_cache": run_state["embedding_cache"],
        "semantic_backend_id": None,
        "semantic_backend_metadata": {},
        "semantic_backend_failed": bool(run_state.get("semantic_backend_failed")),
        "semantic_refreshable_failure": False,
        "semantic_unavailable_channels": set(),
        "semantic_successful_channels": set(),
        "semantic_matches": [],
        "semantic_item_rejection_count": 0,
        "semantic_input_rejection_count": 0,
        "semantic_input_diagnostics": [],
        "candidate_embedding_fresh_count": 0,
        "candidate_embedding_reused_count": 0,
        "job_embedding_fresh_count": 0,
        "job_embedding_reused_count": 0,
    }


def _semantic_run_state(runtime_state: dict[str, Any]) -> dict[str, Any]:
    run_state = runtime_state.get("_run_state")
    return run_state if isinstance(run_state, dict) else runtime_state


def _semantic_backend_failed(runtime_state: dict[str, Any]) -> bool:
    return bool(_semantic_run_state(runtime_state).get("semantic_backend_failed"))


def _increment_semantic_count(runtime_state: dict[str, Any], key: str) -> None:
    runtime_state[key] = int(runtime_state.get(key) or 0) + 1
    run_state = _semantic_run_state(runtime_state)
    if run_state is not runtime_state:
        run_state[key] = int(run_state.get(key) or 0) + 1


def _semantic_reuse_state(runtime_state: dict[str, Any]) -> dict[str, str]:
    candidate_fresh = int(runtime_state.get("candidate_embedding_fresh_count") or 0)
    candidate_reused = int(runtime_state.get("candidate_embedding_reused_count") or 0)
    job_fresh = int(runtime_state.get("job_embedding_fresh_count") or 0)
    job_reused = int(runtime_state.get("job_embedding_reused_count") or 0)

    def _status_for(fresh_count: int, reused_count: int) -> str:
        if fresh_count > 0 and reused_count > 0:
            return "mixed_fresh_and_reused"
        if fresh_count > 0:
            return "fresh_embedding"
        if reused_count > 0:
            return "reused_cached_embedding"
        return "not_requested"

    return {
        "candidate_evidence": _status_for(candidate_fresh, candidate_reused),
        "job_context": _status_for(job_fresh, job_reused),
    }


def _semantic_embedding_counts(runtime_state: dict[str, Any]) -> dict[str, dict[str, int]]:
    return {
        "candidate_evidence": {
            "fresh": int(runtime_state.get("candidate_embedding_fresh_count") or 0),
            "reused": int(runtime_state.get("candidate_embedding_reused_count") or 0),
        },
        "job_context": {
            "fresh": int(runtime_state.get("job_embedding_fresh_count") or 0),
            "reused": int(runtime_state.get("job_embedding_reused_count") or 0),
        },
    }


def _semantic_methods(
    enabled: bool,
    lexical_fallback_channels: set[str] | None = None,
    effective_semantic_channels: set[str] | None = None,
) -> dict[str, str]:
    unavailable = lexical_fallback_channels or set()
    return {
        channel: (
            SEMANTIC_METHOD_LEXICAL
            if channel in unavailable
            else SEMANTIC_METHOD_EMBEDDING
            if enabled and (effective_semantic_channels is None or channel in effective_semantic_channels)
            else SEMANTIC_METHOD_DISABLED
        )
        for channel in (
            REQUIRED_SKILL_SUPPORT_CHANNEL,
            ROLE_ALIGNMENT_CHANNEL,
            RESPONSIBILITY_ALIGNMENT_CHANNEL,
            DOMAIN_ALIGNMENT_CHANNEL,
        )
    }


@dataclass(frozen=True, slots=True)
class _CachedEvidenceEmbedding:
    vector: tuple[float, ...]
    contract_fingerprint: str


@dataclass(frozen=True, slots=True)
class _EvidenceEmbeddingOutcome:
    vector: tuple[float, ...] | None
    metadata: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class _EvidenceEmbeddingRequest:
    key: str
    prepared_text: str
    contract_fingerprint: str
    expected_dimension: int


def _remember_lru(cache: OrderedDict[Any, Any], key: Any, value: Any, limit: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


def _run_vector_cache_limit(dimension: int) -> int:
    # Bound the increase in resident vector data to the default 768-dimension
    # budget. Higher-dimensional models retain at least the original limit.
    return max(_SEMANTIC_RUNTIME_EMBEDDING_CACHE_MAX, min(
        _SEMANTIC_RUN_VECTOR_CACHE_MAX,
        (_SEMANTIC_RUN_VECTOR_CACHE_MAX * 768) // max(1, dimension),
    ))


def _prepare_evidence_embedding_request(
    text: str, config: dict[str, Any], model_name: str, role: str
) -> _EvidenceEmbeddingRequest | None:
    backend = get_embedding_backend(config)
    if backend not in SEMANTIC_EMBEDDING_BACKENDS:
        return None
    prepared_text = prepare_embedding_request_text(text, {**config, "_embedding_request_role": role})
    contract = build_embedding_contract_fingerprint(config, configured_model=model_name, backend=backend)
    return _EvidenceEmbeddingRequest(
        key=build_embedding_request_identity(config, prepared_text, role=role, model_name=model_name),
        prepared_text=prepared_text,
        contract_fingerprint=str(contract["fingerprint"]),
        expected_dimension=int(contract["payload"]["embedding_dimension"]),
    )


def _compatible_evidence_embedding(
    cached: Any, request: _EvidenceEmbeddingRequest,
) -> _CachedEvidenceEmbedding | None:
    if (
        isinstance(cached, _CachedEvidenceEmbedding)
        and cached.contract_fingerprint == request.contract_fingerprint
        and len(cached.vector) == request.expected_dimension
    ):
        return cached
    return None


def _embed_text_cached(
    text: str,
    *,
    config: dict[str, Any],
    model_name: str,
    runtime_state: dict[str, Any],
    cache_namespace: str,
    immutable: bool = False,
) -> Sequence[float]:
    normalized_text = " ".join(str(text).split()).strip()
    if not normalized_text:
        return []
    run_state = _semantic_run_state(runtime_state)
    role = "document" if cache_namespace == "candidate" else "query"
    # Reuse prepared identities across jobs only within the exact embedding
    # contract (including instruction, role and vector-space revision). Direct
    # standalone callers without a fixed contract continue to prepare locally.
    requests = runtime_state.get("_embedding_requests")
    request_key = (runtime_state.get("_embedding_request_scope"), role, model_name, normalized_text)
    request = requests.get(request_key) if requests is not None else None
    if request is None:
        request = _prepare_evidence_embedding_request(normalized_text, config, model_name, role)
        if request is None:
            return []
        if requests is not None:
            _remember_lru(requests, request_key, request, _SEMANTIC_RUN_REQUEST_CACHE_MAX)
    else:
        requests.move_to_end(request_key)
    cache_key = request.key
    embedding_cache = run_state["embedding_cache"]
    cached = _compatible_evidence_embedding(embedding_cache.get(cache_key), request)
    if cached is not None:
        embedding_cache.move_to_end(cache_key)
    else:
        inherited = run_state.get("_inherited_embedding_cache")
        if inherited is not None:
            cached = _compatible_evidence_embedding(inherited.get(cache_key), request)
        if cached is None and cache_namespace == "candidate":
            with _CANDIDATE_EMBEDDING_CACHE_LOCK:
                cached = _compatible_evidence_embedding(_CANDIDATE_EMBEDDING_CACHE.get(cache_key), request)
                if cached is not None:
                    _CANDIDATE_EMBEDDING_CACHE.move_to_end(cache_key)
        if cached is not None:
            _remember_lru(embedding_cache, cache_key, cached, _run_vector_cache_limit(request.expected_dimension))
    if cached is not None:
        _increment_semantic_count(runtime_state, f"{cache_namespace}_embedding_reused_count")
        return cached.vector if immutable else list(cached.vector)

    rejected = run_state.get("deterministic_input_rejections", {}).get(cache_key)
    if isinstance(rejected, dict):
        rejections = run_state["deterministic_input_rejections"]
        if isinstance(rejections, OrderedDict):
            rejections.move_to_end(cache_key)
        _increment_semantic_count(runtime_state, "semantic_input_rejection_count")
        diagnostics = runtime_state.setdefault("semantic_input_diagnostics", [])
        diagnostics.append(copy.deepcopy(rejected.get("input_diagnostics") or {}))
        del diagnostics[:-20]
        return []
    if run_state.get("semantic_backend_failed"):
        runtime_state["semantic_refreshable_failure"] = bool(run_state.get("semantic_refreshable_failure"))
        if run_state.get("semantic_backend_failure_reason"):
            runtime_state["semantic_backend_failure_reason"] = run_state["semantic_backend_failure_reason"]
        return []

    semantic = (normalize_embedding_config(config).get("evidence_retrieval") or {}).get("semantic_alignment") or {}
    owner = False
    with _INFLIGHT_EMBEDDINGS_LOCK:
        in_flight = _INFLIGHT_EMBEDDINGS.get(cache_key)
        if in_flight is None:
            in_flight = Future()
            _INFLIGHT_EMBEDDINGS[cache_key] = in_flight
            owner = True
    if owner:
        try:
            request_config = {
                **config,
                "_embedding_request_role": role,
                "_embedding_instruction_applied": True,
            }
            with shortlist_embedding_activity(request_config):
                embedding_result = generate_embedding_with_metadata(request.prepared_text, request_config, model_name=model_name)
            diagnostics = dict(embedding_result)
            vector = validate_embedding_vector(
                diagnostics.pop("embedding", None), expected_dimension=request.expected_dimension,
            )
            outcome = _EvidenceEmbeddingOutcome(
                tuple(vector) if vector is not None else None, MappingProxyType(diagnostics),
            )
            in_flight.set_result(outcome)
        except BaseException as exc:
            in_flight.set_exception(exc)
            raise
        finally:
            with _INFLIGHT_EMBEDDINGS_LOCK:
                _INFLIGHT_EMBEDDINGS.pop(cache_key, None)
    else:
        try:
            wait_timeout = max(0.1, min(float(semantic.get("request_timeout_seconds", 20.0)), 120.0))
        except (TypeError, ValueError):
            wait_timeout = 20.0
        wait_deadline = time.monotonic() + wait_timeout
        cancellation_signal = config.get("_embedding_cancellation_event")
        while True:
            if cancellation_signal is not None and bool(
                cancellation_signal() if callable(cancellation_signal) else cancellation_signal.is_set()
            ):
                runtime_state["semantic_waiter_cancelled_count"] = int(
                    runtime_state.get("semantic_waiter_cancelled_count") or 0
                ) + 1
                return []
            remaining = wait_deadline - time.monotonic()
            if remaining <= 0:
                runtime_state["semantic_waiter_timeout_count"] = int(
                    runtime_state.get("semantic_waiter_timeout_count") or 0
                ) + 1
                return []
            try:
                outcome = in_flight.result(timeout=min(0.1, remaining))
                break
            except FutureTimeoutError:
                continue
    embedding_result = outcome.metadata
    actual_backend_id = str(embedding_result.get("backend_id") or "")
    runtime_state["semantic_backend_id"] = actual_backend_id
    metadata = {
        key: embedding_result.get(key)
        for key in (
            "backend_id",
            "configured_model",
            "dimension",
            "model_revision",
            "preprocessing_version",
            "contract_fingerprint",
        )
    }
    runtime_state["semantic_backend_metadata"] = metadata
    run_state["semantic_backend_id"] = actual_backend_id
    run_state["semantic_backend_metadata"] = metadata
    input_diagnostics = embedding_result.get("input_diagnostics")
    if isinstance(input_diagnostics, dict) and input_diagnostics.get("truncated"):
        diagnostics = runtime_state.setdefault("semantic_input_diagnostics", [])
        diagnostics.append(copy.deepcopy(input_diagnostics))
        del diagnostics[:-20]
    vector = outcome.vector
    if vector is None:
        failure_scope = str(embedding_result.get("failure_scope") or "item")
        if failure_scope in {"backend", "request"}:
            run_state["semantic_backend_failure_count"] = int(
                run_state.get("semantic_backend_failure_count") or 0
            ) + 1
            failure_reason = str(embedding_result.get("failure_reason") or "")
            if failure_reason != "cancelled":
                # Preserve only stable, credential-safe classes, not raw provider text.
                detail = embedding_result.get("failure_detail_code")
                code = "embedding_credential_missing" if detail == "embedding_credential_missing" else (
                    failure_reason if failure_reason in {
                        "credential_error", "configuration_error", "timeout", "connection_error",
                        "rate_limited", "provider_failure", "token_count_unavailable",
                    } else "embedding_backend_unavailable"
                )
                run_state["semantic_backend_failure_reason"] = code
                runtime_state["semantic_backend_failure_reason"] = code
                run_state["semantic_refreshable_failure"] = True
                runtime_state["semantic_refreshable_failure"] = True
            try:
                failure_budget = max(1, min(int(semantic.get("failure_budget", 3)), 20))
            except (TypeError, ValueError):
                failure_budget = 3
            if failure_scope == "backend" or (
                failure_scope == "request"
                and embedding_result.get("failure_reason") == "cancelled"
            ) or int(run_state["semantic_backend_failure_count"]) >= failure_budget:
                run_state["semantic_backend_failed"] = True
                runtime_state["semantic_backend_failed"] = True
        elif failure_scope == "input":
            _increment_semantic_count(runtime_state, "semantic_input_rejection_count")
            input_diagnostics = runtime_state.setdefault("semantic_input_diagnostics", [])
            input_diagnostics.append(copy.deepcopy(embedding_result.get("input_diagnostics") or {}))
            del input_diagnostics[:-20]
            if embedding_result.get("failure_reason") == "input_exceeds_token_limit":
                rejections = run_state.setdefault("deterministic_input_rejections", OrderedDict())
                rejections[cache_key] = {
                    "failure_reason": "input_exceeds_token_limit",
                    "input_diagnostics": copy.deepcopy(embedding_result.get("input_diagnostics") or {}),
                }
                if isinstance(rejections, OrderedDict):
                    rejections.move_to_end(cache_key)
                    while len(rejections) > _SEMANTIC_RUNTIME_EMBEDDING_CACHE_MAX:
                        rejections.popitem(last=False)
        else:
            _increment_semantic_count(runtime_state, "semantic_item_rejection_count")
        return []
    if actual_backend_id not in SEMANTIC_EMBEDDING_BACKENDS:
        run_state["semantic_backend_failed"] = True
        runtime_state["semantic_backend_failed"] = True
        return []
    response_contract = str(embedding_result.get("contract_fingerprint") or "")
    if response_contract == request.contract_fingerprint:
        # Validate once at the provider boundary. Both process-local caches
        # share immutable storage; callers continue to receive their own list.
        record = _CachedEvidenceEmbedding(vector, response_contract)
        _remember_lru(embedding_cache, cache_key, record, _run_vector_cache_limit(request.expected_dimension))
        if cache_namespace == "candidate":
            with _CANDIDATE_EMBEDDING_CACHE_LOCK:
                _remember_lru(_CANDIDATE_EMBEDDING_CACHE, cache_key, record, _CANDIDATE_EMBEDDING_CACHE_MAX)
    _increment_semantic_count(runtime_state, f"{cache_namespace}_embedding_fresh_count")
    return vector if immutable else list(vector)


def _context_terms(job_context: dict[str, Any]) -> list[str]:
    terms: list[str] = []
    terms.extend(list(job_context.get("required_skills") or []))
    terms.extend(list(job_context.get("preferred_skills") or []))
    title = _normalize_optional_text(job_context.get("job_title"))
    if title:
        terms.append(title)
    domain = _normalize_optional_text(job_context.get("domain"))
    if domain:
        terms.append(domain)
    job_family = _normalize_optional_text(job_context.get("job_family"))
    if job_family:
        terms.append(job_family)
    terms.extend(list(job_context.get("responsibilities") or []))
    return terms


def _job_context_tokens(job_context: dict[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for value in _context_terms(job_context):
        tokens |= _tokenize(value)
    return tokens


def _coerce_job_context(job_context: dict[str, Any] | list[str]) -> dict[str, Any]:
    if isinstance(job_context, list):
        required_skills = _canonicalize_terms(job_context)
        return {
            "raw_job_fingerprint": "",
            "job_url": "",
            "job_title": "",
            "job_family": "",
            "domain": "",
            "required_skills": required_skills,
            "preferred_skills": [],
            "responsibilities": [],
            "context_tokens": set().union(*(_tokenize(skill) for skill in required_skills)) if required_skills else set(),
        }

    required_skills = _canonicalize_terms(
        _extract_canonical_entities(job_context.get("required_skill_entities"))
        or list(job_context.get("required_skills_canonical") or [])
        or list(job_context.get("required_skills") or [])
    )
    preferred_skills = _canonicalize_terms(
        _extract_canonical_entities(job_context.get("preferred_skill_entities"))
        or list(job_context.get("preferred_skills_canonical") or [])
        or list(job_context.get("preferred_skills") or [])
    )
    responsibilities = _normalize_text_list(job_context.get("responsibilities"))
    context: dict[str, Any] = {
        "raw_job_fingerprint": _normalize_optional_text(job_context.get("raw_job_fingerprint")),
        "job_url": _normalize_optional_text(job_context.get("job_url")),
        "job_title": _normalize_optional_text(job_context.get("title") or job_context.get("job_title")),
        "job_family": _normalize_optional_text(job_context.get("job_family")),
        "domain": _normalize_optional_text(job_context.get("domain")),
        "required_skills": required_skills,
        "required_skills_canonical": required_skills,
        "required_skill_entities": list(job_context.get("required_skill_entities") or []),
        "responsibility_entities": [
            dict(entity)
            for entity in list(job_context.get("responsibility_entities") or [])
            if isinstance(entity, dict)
        ],
        "preferred_skills": preferred_skills,
        "responsibilities": responsibilities,
    }
    context["context_tokens"] = _job_context_tokens(context)
    return context


def _preferred_evidence_id(raw: dict[str, Any], fallback_id: str) -> str:
    explicit_id = _normalize_optional_text(raw.get("id"))
    return explicit_id or fallback_id


def _job_domain_text(job_context: dict[str, Any]) -> str:
    return " ".join(
        part
        for part in (
            _normalize_text(job_context.get("domain")),
            _normalize_text(job_context.get("job_family")),
        )
        if part
    )


def _job_required_skill_texts(job_context: dict[str, Any]) -> list[str]:
    required_skills = [skill for skill in list(job_context.get("required_skills") or []) if skill]
    if not required_skills:
        return []
    texts = list(required_skills)
    combined = " ".join(required_skills)
    if combined and combined not in texts:
        texts.append(combined)
    return texts


def _item_required_skill_text(item: dict[str, Any]) -> str:
    parts = [
        *[_normalize_text(value) for value in list(item.get("skills") or [])],
        _normalize_text(item.get("name")),
        _normalize_text(item.get("scoring_context")),
    ]
    return " ".join(part for part in parts if part)


def _job_role_texts(job_context: dict[str, Any]) -> list[str]:
    parts = [
        _normalize_text(job_context.get("job_title")),
        _normalize_text(job_context.get("job_family")),
    ]
    texts = [part for part in parts if part]
    combined = " ".join(texts)
    if combined and combined not in texts:
        texts.append(combined)
    return texts


def _item_role_text(item: dict[str, Any]) -> str:
    parts = [
        _normalize_text(item.get("role") or item.get("name")),
        _normalize_text(item.get("role_family")),
        _normalize_text(item.get("scoring_context")),
    ]
    return " ".join(part for part in parts if part)


def _item_domain_text(item: dict[str, Any]) -> str:
    scoring_context = _normalize_text(item.get("scoring_context"))
    if scoring_context:
        return scoring_context
    return " ".join(
        part
        for part in [
            _normalize_text(item.get("name")),
            *[_normalize_text(value) for value in list(item.get("domain_tags") or [])],
        ]
        if part
    )


def _item_responsibility_text(item: dict[str, Any]) -> str:
    scoring_context = _normalize_text(item.get("scoring_context"))
    if scoring_context:
        return scoring_context
    return " ".join(
        part
        for part in [_normalize_text(value) for value in list(item.get("responsibility_themes") or [])]
        if part
    )


def _semantic_similarity(
    *,
    job_texts: list[str],
    item_text: str,
    config: dict[str, Any],
    model_name: str,
    runtime_state: dict[str, Any],
    match_detail: dict[str, Any] | None = None,
) -> float | None:
    if not item_text or not job_texts:
        return None
    candidate_cache = runtime_state.get("_semantic_candidate_vectors")
    candidate_key = (model_name, item_text)
    item_vector = candidate_cache.get(candidate_key) if candidate_cache is not None else None
    if item_vector is not None:
        _increment_semantic_count(runtime_state, "candidate_embedding_reused_count")
    else:
        item_vector = _embed_text_cached(
            item_text,
            config=config,
            model_name=model_name,
            runtime_state=runtime_state,
            cache_namespace="candidate",
            immutable=True,
        )
        if item_vector and candidate_cache is not None:
            _remember_lru(candidate_cache, candidate_key, item_vector, _SEMANTIC_RUNTIME_EMBEDDING_CACHE_MAX)
    if not item_vector:
        return None
    best_score: float | None = None
    for job_text in job_texts:
        if not job_text:
            continue
        query_cache = runtime_state.get("_semantic_query_vectors")
        query_key = (model_name, " ".join(str(job_text).split()).strip())
        job_vector = query_cache.get(query_key) if query_cache is not None else None
        if job_vector is not None:
            _increment_semantic_count(runtime_state, "job_embedding_reused_count")
        else:
            job_vector = _embed_text_cached(
                job_text, config=config, model_name=model_name, runtime_state=runtime_state,
                cache_namespace="job", immutable=True,
            )
            if job_vector and query_cache is not None:
                _remember_lru(query_cache, query_key, job_vector, _SEMANTIC_RUNTIME_EMBEDDING_CACHE_MAX)
        if not job_vector:
            return None
        score = _cosine_similarity(item_vector, job_vector, norms=runtime_state.get("_embedding_norms"))
        if best_score is None or score > best_score:
            best_score = score
            if match_detail is not None:
                match_detail["matched_query_text"] = job_text
    return _clamp_score(best_score) if best_score is not None else None


def normalise_evidence_item(
    raw: dict[str, Any],
    evidence_type: str,
    source_ref: str,
) -> dict[str, Any]:
    """Convert a raw profile entry into the canonical evidence item schema."""
    name = _normalize_optional_text(raw.get("name") or raw.get("text"))
    business_value = _normalize_optional_text(raw.get("business_value"))
    skills = _normalize_text_list(raw.get("skills"))
    domain_tags = _canonicalize_terms(_normalize_text_list(raw.get("domain_tags")))
    responsibility_themes = _canonicalize_terms(_normalize_text_list(raw.get("responsibility_themes")))
    role_family = _normalize_text(raw.get("role_family")) or None

    evidence_id = _preferred_evidence_id(raw, _build_evidence_id(evidence_type, source_ref, name))
    return {
        "evidence_id": evidence_id,
        "evidence_type": evidence_type,
        "name": name,
        "skills": skills,
        "business_value": business_value,
        "score": 0.0,
        "source_ref": source_ref,
        "domain_tags": domain_tags,
        "responsibility_themes": responsibility_themes,
        "role_family": role_family,
        "scoring_context": " ".join(part for part in (name, business_value, *domain_tags, *responsibility_themes) if part),
    }

_INVENTORY_MODALITY = re.compile(
    r"\b(?:no|not|never|without|or|only|optional\w*|future|planned|planning|propos\w*|"
    r"consider\w*|intend\w*|learn\w*|hypothetical|possible|potential|unused|unfamiliar|lack\w*|excluded|unsupported|unverified|alternative\w*|"
    r"nicht|kein\w*|ohne|oder|geplant|zuk\w*nftig)\b", re.I,
)
_INVENTORY_ATOM = re.compile(r"[A-Za-z][A-Za-z0-9._+#-]{0,47}")


def _attested_inventory_atoms(
    parent: dict[str, Any], evidence: dict[str, Any], uploaded_ids: set[str], blocked_skills: set[str],
) -> set[str] | None:
    """Recover literal tool names only from a source-backed, atomic stack row.

    A technology inventory is not proof of duration, proficiency or applied
    professional experience. Unstructured descriptions and alternatives stay
    on the existing evidence path.
    """
    text = _normalize_optional_text(evidence.get("text"))
    if (evidence.get("kind") != "project_highlight"
            or evidence.get("title") != "Technology stack"
            or not str(evidence.get("id") or "").startswith("project_technology_")
            or text not in _normalize_text_list(parent.get("technology_tags"))):
        return None
    def uploaded_refs(record: dict[str, Any]) -> set[str]:
        return {str(ref.get("document_id") or "") for ref in record.get("source_refs") or []
                if isinstance(ref, dict)} & uploaded_ids
    if not uploaded_refs(parent).intersection(uploaded_refs(evidence)):
        return None
    if _INVENTORY_MODALITY.search(text):
        return None
    label, sep, values = text.partition(":")
    if sep and not re.fullmatch(r"[A-Za-z][A-Za-z0-9 /&-]{0,79}", label.strip()):
        return None
    atoms = [value.strip() for value in (values if sep else label).split(",")]
    if not 1 <= len(atoms) <= 12 or not all(_INVENTORY_ATOM.fullmatch(atom) for atom in atoms):
        return None
    return {canonicalize_skill(atom) for atom in atoms} - blocked_skills


def project_candidate_evidence(profile: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten every canonical nested evidence item through one runtime path."""
    cached = profile.get("_projected_evidence_pool")
    if isinstance(cached, list):
        return copy.deepcopy(cached)
    canonical = converge_candidate_profile_for_runtime(profile)
    linked_claims: dict[str, dict[str, list[str]]] = {
        section: {} for section in ("skills", "role_families", "domain_tags", "responsibility_themes")
    }
    for section, by_evidence in linked_claims.items():
        for claim in canonical.get(section) or []:
            if claim.get("support_status") != "supported":
                continue
            name = _normalize_optional_text(claim.get("name"))
            if not name:
                continue
            for evidence_id in claim.get("evidence_refs") or []:
                by_evidence.setdefault(str(evidence_id), []).append(name)

    uploaded_ids = {str(doc.get("id") or "") for doc in canonical.get("source_documents") or []
                    if isinstance(doc, dict) and doc.get("origin") == "uploaded"}
    blocked_skills = {canonicalize_skill(str(claim.get("name") or ""))
                      for claim in canonical.get("skills") or [] if claim.get("support_status") != "supported"}
    projected: list[dict[str, Any]] = []
    for section in EVIDENCE_SECTIONS:
        for parent in canonical.get(section) or []:
            parent_id = str(parent["id"])
            degree_title = " ".join(
                value
                for value in (
                    _normalize_optional_text(parent.get("degree")),
                    _normalize_optional_text(parent.get("field")),
                )
                if value
            )
            parent_title = _normalize_optional_text(
                parent.get("title")
                or parent.get("name")
                or parent.get("role")
                or degree_title
            )
            organization = _normalize_optional_text(
                parent.get("company")
                or parent.get("institution")
                or parent.get("issuer")
                or parent.get("organization")
                or parent.get("context")
            )
            # A canonical parent record can attest active study independently of
            # any course or thesis. Only explicitly ongoing university degree
            # records with uploaded-source references qualify; no inferred dates.
            if section == "education" and parent.get("end") == "Present" and parent.get("start") and organization:
                uploaded_ids = {str(doc.get("id") or "") for doc in canonical.get("source_documents") or []
                                if isinstance(doc, dict) and doc.get("origin") == "uploaded"}
                refs = [ref for ref in parent.get("source_refs") or []
                        if isinstance(ref, dict) and str(ref.get("document_id") or "") in uploaded_ids]
                degree = _normalize_optional_text(parent.get("degree"))
                is_university = re.search(r"\b(?:university|universität|hochschule)\b", organization, re.IGNORECASE)
                is_degree = re.fullmatch(r"(?:master|bachelor)(?:[’']s)?(?: degree| of [\w &-]+)?|[mb]\.?\s*(?:sc|a|eng)\.?", degree, re.IGNORECASE)
                if refs and is_university and is_degree:
                    status_text = f"Ongoing university study: {degree_title} at {organization} ({parent['start']} – Present)."
                    enrollment_item = {
                        "schema_version": EVIDENCE_PROJECTION_SCHEMA_VERSION,
                        "evidence_id": _build_evidence_id("education_parent_enrollment", parent_id),
                        "kind": "education_enrollment", "title": "Ongoing university study",
                        "text": status_text, "source_section": section,
                        "parent_id": parent_id, "parent_title": parent_title or None, "organization": organization,
                        "location": _normalize_optional_text(parent.get("location")) or None,
                        "start": parent["start"], "end": parent["end"], "role_family": None,
                        "domain_tags": [], "responsibility_themes": [], "skills": [], "source_refs": copy.deepcopy(refs),
                        "scoring_context": status_text, "evidence_type": "candidate_evidence",
                        "name": "Ongoing university study", "business_value": status_text, "score": 0.0,
                        "source_ref": f"{section}/{parent_id}", "role": parent_title, "company": organization,
                    }
                    enrollment_item["support_fragments"] = []
                    projected.append(enrollment_item)
            for evidence in parent.get("evidence") or []:
                evidence_id = str(evidence["id"])
                skills = sorted(set(linked_claims["skills"].get(evidence_id, [])), key=str.casefold)
                role_families = sorted(
                    set(linked_claims["role_families"].get(evidence_id, [])), key=str.casefold
                )
                domain_tags = sorted(
                    set(linked_claims["domain_tags"].get(evidence_id, [])), key=str.casefold
                )
                responsibility_themes = sorted(
                    set(linked_claims["responsibility_themes"].get(evidence_id, [])), key=str.casefold
                )
                title = _normalize_optional_text(evidence.get("title"))
                text = _normalize_optional_text(evidence.get("text"))
                inventory_atoms = _attested_inventory_atoms(parent, evidence, uploaded_ids, blocked_skills) if section == "projects" else None
                if inventory_atoms is not None:
                    # The exact stack line, not all project-level linked
                    # claims, is the evidence for each listed technology.
                    skills = sorted(inventory_atoms)
                parent_context_terms = (
                    _normalize_optional_text(parent.get("description")),
                    _normalize_optional_text(parent.get("business_value")),
                    *_normalize_text_list(parent.get("method_tags")),
                    *_normalize_text_list(parent.get("capability_tags")),
                    *_normalize_text_list(parent.get("technology_tags")),
                    *_normalize_text_list(parent.get("domain_tags")),
                    *_normalize_text_list(parent.get("responsibility_themes")),
                )
                scoring_context = " ".join(
                    dict.fromkeys(
                        value
                        for value in (
                            text,
                            title,
                            *skills,
                            parent_title,
                            organization,
                            _normalize_optional_text(parent.get("location")),
                            *role_families,
                            *domain_tags,
                            *responsibility_themes,
                            *parent_context_terms,
                        )
                        if value
                    )
                )
                projected.append(
                    {
                        "schema_version": EVIDENCE_PROJECTION_SCHEMA_VERSION,
                        "evidence_id": evidence_id,
                        "kind": str(evidence["kind"]),
                        "title": title or None,
                        "text": text,
                        "support_fragments": _build_support_fragments(text, skills),
                        "source_section": section,
                        "parent_id": parent_id,
                        "parent_title": parent_title or None,
                        "organization": organization or None,
                        "location": _normalize_optional_text(parent.get("location")) or None,
                        "start": evidence.get("start") or parent.get("start"),
                        "end": evidence.get("end") or parent.get("end"),
                        "role_family": role_families[0] if role_families else None,
                        "domain_tags": domain_tags,
                        "responsibility_themes": responsibility_themes,
                        "skills": skills,
                        **({"literal_inventory_only": True} if inventory_atoms is not None else {}),
                        "source_refs": copy.deepcopy(evidence.get("source_refs") or []),
                        "scoring_context": scoring_context,
                        "evidence_type": "candidate_evidence",
                        "name": title or text,
                        "business_value": text,
                        "score": 0.0,
                        "source_ref": f"{section}/{parent_id}/evidence/{evidence_id}",
                        "role": parent_title,
                        "company": organization,
                    }
                )
    for source_document in canonical.get("source_documents") or []:
        for block in source_document.get("residual_source_blocks") or []:
            if not isinstance(block, dict) or not str(block.get("text") or "").strip():
                continue
            block_id = str(block.get("block_id") or "")
            residual_item = {
                    "schema_version": EVIDENCE_PROJECTION_SCHEMA_VERSION,
                    "evidence_id": _stable_json_fingerprint({"residual": block_id, "text": block.get("text")})[:24],
                    "kind": "source_residual",
                    "title": None,
                    "text": _normalize_optional_text(block.get("text")),
                    "source_section": "source_residual",
                    "parent_id": str(source_document.get("id") or ""),
                    "parent_title": None,
                    "organization": None,
                    "location": None,
                    "start": None,
                    "end": None,
                    "role_family": None,
                    "domain_tags": [],
                    "responsibility_themes": [],
                    "skills": [],
                    "source_refs": [
                        {
                            "document_id": str(
                                block.get("document_id")
                                or source_document.get("id")
                                or ""
                            ),
                            "locator": copy.deepcopy(block.get("locator") or {}),
                            "source_block_id": block_id,
                        }
                    ],
                    "scoring_context": _normalize_optional_text(block.get("text")),
                    "evidence_type": "candidate_source_residual",
                    "name": _normalize_optional_text(block.get("text")),
                    "business_value": _normalize_optional_text(block.get("text")),
                    "score": 0.0,
                    "source_ref": f"source_documents/{source_document.get('id')}/residual/{block_id}",
                    "role": None,
                    "company": None,
                }
            residual_item["support_fragments"] = []
            projected.append(residual_item)
    for item in projected:
        # Bind references to the actual canonical projected record, including
        # text, source locations, evidence fragments and supported skill links.
        # A transient scoring field is not part of proof identity. No synthetic
        # revision is invented for evidence without one.
        item["content_hash"] = _stable_json_fingerprint({key: value for key, value in item.items() if key != "score"})
        item["projection_version"] = "evidence_projection_v1"
    return projected


def build_evidence_projection(profile: dict[str, Any]) -> dict[str, Any]:
    items = project_candidate_evidence(profile)
    return {
        "items": items,
        "fingerprint": _stable_json_fingerprint(
            {
                "schema_version": EVIDENCE_PROJECTION_SCHEMA_VERSION,
                "items": items,
            }
        ),
    }


_RANKING_CHANNEL_WEIGHTS = {
    "required": 5.0,
    "technology": 4.0,
    "responsibilities": 3.0,
    "preferred": 2.0,
    "context": 1.0,
}
_HORIZONTAL_WHITESPACE_RE = re.compile(r"[^\S\r\n]+")
_SEARCHABLE_BOUNDARY_DISALLOWED_RE = re.compile(r"[^a-z0-9+#.!?;\r\n]+")
_SEARCHABLE_PLAIN_DISALLOWED_RE = re.compile(r"[^a-z0-9+#]+")
_SEARCHABLE_SPACE_RE = re.compile(r"[ \t\f\v]+")
_TERM_SEGMENT_SPLIT_RE = re.compile(r"[\r\n.!?;]+")
_QUALIFIER_NEGATION_RE = re.compile(
    r"(?<!\w)(?:" + "|".join(re.escape(neg) for neg in _QUALIFIER_NEGATION_TERMS) + r")(?!\w)",
    re.IGNORECASE,
)
_IRREGULAR_PRESENT_TOKENS = {
    "built": "build",
    "led": "lead",
    "ran": "run",
}


@dataclass(frozen=True)
class _PreparedTermVariant:
    searchable: str
    boundary_pattern: re.Pattern[str] | None
    term_tokens: tuple[str, ...]
    negation_patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class _PreparedChannelContext:
    channels: dict[str, list[str]]
    variants_by_term: dict[str, tuple[str, ...]]
    prepared_variants: dict[str, _PreparedTermVariant]


def select_ranking_evidence(
    evidence_pool: list[dict[str, Any]],
    job: dict[str, Any],
    *,
    limit: int | None = None,
    max_characters: int | None = None,
    semantic_policy: dict[str, Any] | None = None,
    character_cost: Callable[[dict[str, Any]], int] | None = None,
) -> list[dict[str, Any]]:
    """Select bounded, deterministic, job-relevant complementary evidence from projected pool."""
    if (limit is not None and limit <= 0) or not evidence_pool:
        return []

    use_prepared_channel_scorer = (
        score_evidence_item_by_channel is _DEFAULT_SCORE_EVIDENCE_ITEM_BY_CHANNEL
    )
    prepared_context = (
        _prepare_channel_scoring_context(job, semantic_policy)
        if use_prepared_channel_scorer
        else None
    )

    scored: list[dict[str, Any]] = []
    item_tokens: list[frozenset[str]] = []
    item_sections: list[str] = []
    item_parents: list[tuple[str, str]] = []
    item_evidence_ids: list[str] = []
    item_character_costs: list[int] = []
    item_residual_scores: list[float] = []
    item_coverage_pairs: list[tuple[tuple[str, str], ...]] = []
    item_coverage_gains: list[float] = []
    item_reviewed_pairs: list[frozenset[tuple[str, str]]] = []
    term_to_item_weights: dict[tuple[str, str], list[tuple[int, float]]] = {}

    for index, item in enumerate(evidence_pool):
        if prepared_context is not None:
            channel_score = _score_evidence_item_by_channel_with_context(
                item,
                prepared_context,
            )
        else:
            channel_score = score_evidence_item_by_channel(
                item,
                job,
                semantic_policy=semantic_policy,
            )
        coverage = channel_score["coverage"]
        compatibility_score = score_evidence_item(
            item,
            [
                *coverage["required"],
                *coverage["technology"],
                *coverage["responsibilities"],
                *coverage["context"],
            ],
        )
        score_value = float(channel_score["score"]) + float(compatibility_score) * 0.1
        scored_item = {
            **item,
            "score": score_value,
            "channel_coverage": coverage,
            "support_state": str(item.get("support_state") or "unverified"),
            "relevance_state": channel_score["relevance_state"],
        }
        scored.append(scored_item)

        # Reuse normalized search text from channel scoring and tokenize each item once.
        item_text = channel_score.get("text")
        if not isinstance(item_text, str):
            item_text = _evidence_search_text(item)
        item_tokens.append(frozenset(_tokenize(item_text)))
        item_character_costs.append(
            character_cost(scored_item) if character_cost is not None
            else max(240, len(item_text) + len(str(item.get("evidence_id") or "")) + 180)
        )
        assessments = item.get("requirement_assessments") or {}
        item_reviewed_pairs.append(frozenset(
            (str(occurrence), "conflict" if assessment.get("contradiction") else "support")
            for occurrence, assessment in assessments.items()
            if isinstance(assessment, dict)
            and assessment.get("category") in {"required", "mandatory"}
            and (assessment.get("coverage_state") == "S" or assessment.get("contradiction"))
        ) if isinstance(assessments, dict) else frozenset())

        item_section = str(scored_item.get("source_section") or "")
        item_sections.append(item_section)
        item_parents.append((item_section, str(scored_item.get("parent_id") or "")))
        item_evidence_ids.append(str(scored_item.get("evidence_id") or ""))
        item_residual_scores.append(score_value * 0.01)

        initial_gain = 0.0
        pair_weights_for_item: dict[tuple[str, str], float] = {}
        for channel, terms in (coverage or {}).items():
            weight = _RANKING_CHANNEL_WEIGHTS[channel]
            for term in terms:
                pair = (channel, term)
                initial_gain += weight
                pair_weights_for_item[pair] = pair_weights_for_item.get(pair, 0.0) + weight
        for pair, total_weight in pair_weights_for_item.items():
            term_to_item_weights.setdefault(pair, []).append((index, total_weight))
        item_coverage_pairs.append(tuple(pair_weights_for_item))
        item_coverage_gains.append(initial_gain)

    def reviewed_priority(pairs: frozenset[tuple[str, str]]) -> tuple[int, int]:
        # A collection of local conflicts must not displace proof of a mandatory
        # clause. Keep conflicts ahead of lexical-only evidence once proof fits.
        supports = sum(kind == "support" for _, kind in pairs)
        return -supports, -(len(pairs) - supports)

    budget = None if max_characters is None else max(0, int(max_characters))
    eligible = [
        idx for idx, cost in enumerate(item_character_costs)
        if budget is None or cost <= budget
    ]
    if not eligible:
        return []
    first_idx = min(
        eligible,
        key=lambda idx: (
            *reviewed_priority(item_reviewed_pairs[idx]),
            -len(list((scored[idx].get("channel_coverage") or {}).get("required") or [])),
            -len(list((scored[idx].get("channel_coverage") or {}).get("technology") or [])),
            -float(scored[idx].get("score") or 0.0),
            item_evidence_ids[idx],
        ),
    )
    selected = [scored[first_idx]]
    selected_characters = item_character_costs[first_idx]
    remaining = [idx for idx in eligible if idx != first_idx]
    last_selected_idx = first_idx

    covered: set[tuple[str, str]] = set()
    covered_reviewed: set[tuple[str, str]] = set()
    selected_parents: set[tuple[str, str]] = set()
    selected_sections: set[str] = set()
    max_overlaps = [0.0] * len(scored)

    while remaining and (limit is None or len(selected) < limit):
        # Incrementally update covered terms, diversity sets, and pairwise max overlap
        # using only the newly selected item.
        for pair in item_coverage_pairs[last_selected_idx]:
            if pair not in covered:
                covered.add(pair)
                for rem_idx, weight in term_to_item_weights.get(pair, ()):
                    item_coverage_gains[rem_idx] -= weight
        covered_reviewed.update(item_reviewed_pairs[last_selected_idx])
        chosen_parent = item_parents[last_selected_idx]
        if chosen_parent[1].strip():
            selected_parents.add(chosen_parent)
        chosen_section = item_sections[last_selected_idx]
        if chosen_section.strip():
            selected_sections.add(chosen_section)
        chosen_tokens = item_tokens[last_selected_idx]
        if chosen_tokens:
            chosen_len = len(chosen_tokens)
            for rem_idx in remaining:
                current_max = max_overlaps[rem_idx]
                if current_max >= 1.0:
                    continue
                rem_tokens = item_tokens[rem_idx]
                if not rem_tokens:
                    continue
                intersection = len(chosen_tokens & rem_tokens)
                if intersection:
                    overlap = intersection / (chosen_len + len(rem_tokens) - intersection)
                    if overlap > current_max:
                        max_overlaps[rem_idx] = overlap

        best_pos = 0
        best_key: tuple[int, int, float, str] | None = None
        for pos, rem_idx in enumerate(remaining):
            if budget is not None and selected_characters + item_character_costs[rem_idx] > budget:
                continue
            item_section = item_sections[rem_idx]
            item_parent = item_parents[rem_idx]
            diversity_bonus = (
                (0.25 if item_parent[1] and item_parent not in selected_parents else 0.0)
                + (0.25 if item_section and item_section not in selected_sections else 0.0)
            )
            total_gain = (
                item_coverage_gains[rem_idx]
                + diversity_bonus
                - 2.0 * max_overlaps[rem_idx]
                + item_residual_scores[rem_idx]
            )
            candidate_key = (
                *reviewed_priority(item_reviewed_pairs[rem_idx] - covered_reviewed),
                -total_gain,
                item_evidence_ids[rem_idx],
            )
            if best_key is None or candidate_key < best_key:
                best_key = candidate_key
                best_pos = pos
        if best_key is None:
            break
        best_idx = remaining.pop(best_pos)
        selected.append(scored[best_idx])
        selected_characters += item_character_costs[best_idx]
        last_selected_idx = best_idx

    return selected


def build_profile_evidence_pool(profile: dict[str, Any]) -> list[dict[str, Any]]:
    """Project profile evidence once for ranking callers."""
    return project_candidate_evidence(profile)


def _sort_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        items,
        key=lambda item: (
            -float(item.get("score") or 0.0),
            str(item.get("evidence_id") or ""),
        ),
    )


def _normalise_experience_entry(
    experience: dict[str, Any],
    *,
    experience_index: int,
) -> dict[str, Any]:
    role = _normalize_optional_text(experience.get("role"))
    company = _normalize_optional_text(experience.get("company"))
    name = " — ".join(part for part in (role, company) if part)
    source_ref = f"experiences[{experience_index}]"

    bullet_texts: list[str] = []
    support_fragments: list[dict[str, Any]] = []
    aggregated_skills: list[str] = []
    seen_skills: set[str] = set()
    for bullet in experience.get("bullets") or []:
        if not isinstance(bullet, dict):
            continue
        text = _normalize_optional_text(bullet.get("text") or bullet.get("name"))
        if text:
            bullet_texts.append(text)
        bullet_skills = _normalize_text_list(bullet.get("skills"))
        if text or bullet_skills:
            support_fragments.append({"text": text, "skills": bullet_skills})
        for skill in bullet_skills:
            if skill not in seen_skills:
                seen_skills.add(skill)
                aggregated_skills.append(skill)

    domain_tags = _canonicalize_terms(_normalize_text_list(experience.get("domain_tags")))
    responsibility_themes = _canonicalize_terms(_normalize_text_list(experience.get("responsibility_themes")))
    role_family = _normalize_text(experience.get("role_family")) or infer_role_family(role)
    scoring_parts = [role, company, *bullet_texts, *domain_tags, *responsibility_themes]
    evidence_id = _preferred_evidence_id(
        experience,
        _build_evidence_id("experience_entry", source_ref, name),
    )
    return {
        "evidence_id": evidence_id,
        "evidence_type": "experience_entry",
        "name": name,
        "role": role,
        "company": company,
        "location": _normalize_optional_text(experience.get("location")) or None,
        "start": _normalize_optional_text(experience.get("start")) or None,
        "end": _normalize_optional_text(experience.get("end")) or None,
        "skills": aggregated_skills,
        "bullets": bullet_texts,
        "business_value": " ".join(bullet_texts),
        "score": 0.0,
        "source_ref": source_ref,
        "role_family": role_family,
        "domain_tags": domain_tags,
        "responsibility_themes": responsibility_themes,
        "support_fragments": support_fragments,
        "scoring_context": " ".join(part for part in scoring_parts if part),
    }

def _build_project_scoring_context(
    *,
    name: str,
    business_value: str,
    tech_stack: list[str],
    highlights: list[str],
    domain_tags: list[str],
    responsibility_themes: list[str],
) -> str:
    parts: list[str] = [name]
    if business_value:
        parts.append(business_value)
    parts.extend(tech_stack)
    parts.extend(highlights)
    parts.extend(domain_tags)
    parts.extend(responsibility_themes)
    return " ".join(parts)


def _project_fragment_skills(text: str, skills: list[str]) -> list[str]:
    normalized = text.casefold()
    return [
        skill
        for skill in skills
        if re.search(rf"(?<!\w){re.escape(skill.casefold())}(?!\w)", normalized)
    ]


def _normalise_project_entry(
    project: dict[str, Any],
    *,
    project_index: int,
) -> dict[str, Any]:
    name = _normalize_optional_text(project.get("name"))
    source_ref = f"projects[{project_index}]"
    business_value = _normalize_optional_text(project.get("business_value"))
    tech_stack = _normalize_text_list(project.get("tech_stack"))
    highlights = _normalize_text_list(project.get("highlights"))
    skills = _normalize_text_list(project.get("skills"))
    domain_tags = _canonicalize_terms(_normalize_text_list(project.get("domain_tags")))
    responsibility_themes = _canonicalize_terms(_normalize_text_list(project.get("responsibility_themes")))
    support_fragments = [
        {"text": value, "skills": _project_fragment_skills(value, skills)}
        for value in (*highlights, *tech_stack)
        if value
    ]
    evidence_id = _preferred_evidence_id(
        project,
        _build_evidence_id("project_entry", source_ref, name),
    )
    scoring_context = _build_project_scoring_context(
        name=name,
        business_value=business_value,
        tech_stack=tech_stack,
        highlights=highlights,
        domain_tags=domain_tags,
        responsibility_themes=responsibility_themes,
    )
    return {
        "evidence_id": evidence_id,
        "evidence_type": "project_entry",
        "name": name,
        "duration": _normalize_optional_text(project.get("duration")) or None,
        "url": _normalize_optional_text(project.get("url")) or None,
        "skills": skills,
        "tech_stack": tech_stack,
        "business_value": business_value,
        "highlights": highlights,
        "scoring_context": scoring_context,
        "score": 0.0,
        "source_ref": source_ref,
        "role_family": infer_role_family(name),
        "domain_tags": domain_tags,
        "responsibility_themes": responsibility_themes,
        "support_fragments": support_fragments,
    }


def score_evidence_item(item: dict[str, Any], jd_skills: list[str]) -> float:
    """Compute a weighted score in [0.0, 1.0] for one normalised evidence item."""
    item_skills = _canonicalize_term_set(list(item.get("skills") or []))
    jd_lower = _canonicalize_term_set(jd_skills)
    jd_tokens = set().union(*(_tokenize(term) for term in jd_skills)) if jd_skills else set()

    if jd_lower and item_skills:
        skill_ratio = len(item_skills & jd_lower) / len(jd_lower)
    else:
        skill_ratio = 0.0

    biz_value = _tokenize(str(item.get("scoring_context") or item.get("business_value") or ""))
    if jd_tokens and biz_value:
        biz_ratio = min(len(biz_value & jd_tokens) / len(jd_tokens), 1.0)
    else:
        biz_ratio = 0.0

    return (
        SKILL_OVERLAP_WEIGHT * skill_ratio
        + BUSINESS_VALUE_WEIGHT * biz_ratio
    )


def _semantic_skill_alias_index(
    semantic_policy: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, list[str]]] | None:
    if not isinstance(semantic_policy, dict):
        return None
    skill_map = runtime_semantic_map(semantic_policy, "skill")
    if not isinstance(skill_map, dict):
        return None
    aliases_by_canonical: dict[str, list[str]] = {}
    for alias, mapped in skill_map.items():
        if str(alias).strip():
            aliases_by_canonical.setdefault(str(mapped).casefold(), []).append(str(alias))
    return skill_map, aliases_by_canonical


def _semantic_term_variants(
    term: str,
    semantic_policy: dict[str, Any] | None,
    *,
    _alias_index: tuple[dict[str, Any], dict[str, list[str]]] | None = None,
) -> list[str]:
    normalized = str(term or "").strip()
    if not normalized:
        return []
    variants = [normalized]
    resolved_index = _alias_index if _alias_index is not None else _semantic_skill_alias_index(semantic_policy)
    if resolved_index is None:
        return variants
    skill_map, aliases_by_canonical = resolved_index
    canonical = str(skill_map.get(normalized.casefold()) or normalized.casefold())
    variants.extend(aliases_by_canonical.get(canonical, ()))
    return list(dict.fromkeys(variants))


def _ranking_requirement_channels(
    job: dict[str, Any],
    semantic_policy: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    def exhaustive(values: Any) -> list[str]:
        raw_values = list(values or [])
        return bounded_term_values(raw_values, limit=max(len(raw_values), 8))

    required = exhaustive(
        job.get("required_skills_canonical") or job.get("required_skills")
    )
    preferred = exhaustive(
        job.get("preferred_skills_canonical") or job.get("preferred_skills")
    )
    technology = exhaustive(
        job.get("tech_stack_canonical") or job.get("tech_stack")
    )
    responsibilities = exhaustive(job.get("responsibilities"))
    context = [
        value
        for value in (
            str(job.get("title") or ""),
            str(job.get("job_family") or ""),
            str(job.get("domain") or ""),
        )
        if value.strip()
    ]
    if not (required or preferred or technology or responsibilities):
        raw_description = str(
            job.get("description_cleaned")
            or job.get("description")
            or job.get("job_description")
            or job.get("raw_description")
            or ""
        ).strip()
        if raw_description:
            raw_terms = [
                token
                for token in re.findall(r"[A-Za-z0-9+#][A-Za-z0-9+#._-]*", raw_description)
                if len(token) >= 2 and token.casefold() not in _STOPWORDS
            ]
            context = bounded_term_values([*context, *raw_terms], limit=32)
    return {
        "required": required,
        "preferred": preferred,
        "technology": technology,
        "responsibilities": responsibilities,
        "context": context,
    }


def _evidence_search_text(item: dict[str, Any]) -> str:
    parts = [
        _normalize_optional_text(value)
        for value in (
            item.get("title"),
            item.get("parent_title"),
            item.get("organization"),
            item.get("role"),
            item.get("scoring_context"),
            item.get("text"),
            *list(item.get("skills") or []),
            *list(item.get("tech_stack") or []),
        )
    ]
    return "\n".join(
        _HORIZONTAL_WHITESPACE_RE.sub(" ", part).strip()
        for part in parts
        if part
    ).strip()


def _jaccard_token_sets(
    left_tokens: set[str] | frozenset[str],
    right_tokens: set[str] | frozenset[str],
) -> float:
    """Return Jaccard similarity for pre-tokenized token sets."""
    if not left_tokens and not right_tokens:
        return 0.0
    intersection = len(left_tokens & right_tokens)
    if not intersection:
        return 0.0
    union = len(left_tokens) + len(right_tokens) - intersection
    return intersection / union


def _jaccard_tokens(left: str, right: str) -> float:
    return _jaccard_token_sets(_tokenize(left), _tokenize(right))


def _searchable_term_text(value: str, *, preserve_boundaries: bool = False) -> str:
    disallowed = (
        _SEARCHABLE_BOUNDARY_DISALLOWED_RE
        if preserve_boundaries
        else _SEARCHABLE_PLAIN_DISALLOWED_RE
    )
    cleaned = disallowed.sub(" ", str(value or "").lower())
    return _SEARCHABLE_SPACE_RE.sub(" ", cleaned).strip()


def _normalize_present_token(token: str) -> str:
    irregular = _IRREGULAR_PRESENT_TOKENS.get(token)
    if irregular is not None:
        return irregular
    if len(token) > 5 and token.endswith("ing"):
        return token[:-3]
    if len(token) > 4 and token.endswith("ed"):
        return token[:-2]
    if len(token) > 4 and token.endswith("s"):
        return token[:-1]
    return token


def _prepare_term_variant(variant: str) -> _PreparedTermVariant:
    searchable_variant = _searchable_term_text(variant, preserve_boundaries=True)
    boundary_pattern = (
        re.compile(rf"(?<![a-z0-9]){re.escape(searchable_variant)}(?![a-z0-9])")
        if searchable_variant
        else None
    )
    term_tokens = (
        tuple(_normalize_present_token(token) for token in searchable_variant.split())
        if searchable_variant
        else ()
    )
    aliases = _QUALIFIER_CONTEXT_ALIASES.get(variant, (variant,))
    negation_patterns = tuple(
        re.compile(rf"(?<!\w){re.escape(alias)}(?!\w)", re.IGNORECASE)
        for alias in aliases
    )
    return _PreparedTermVariant(
        searchable=searchable_variant,
        boundary_pattern=boundary_pattern,
        term_tokens=term_tokens,
        negation_patterns=negation_patterns,
    )


def _prepare_channel_scoring_context(
    job: dict[str, Any],
    semantic_policy: dict[str, Any] | None = None,
) -> _PreparedChannelContext:
    """Precompute requirement channels, semantic variants, and match patterns for one job."""
    channels = _ranking_requirement_channels(job, semantic_policy)
    alias_index = _semantic_skill_alias_index(semantic_policy)
    variants_by_term: dict[str, tuple[str, ...]] = {}
    prepared_variants: dict[str, _PreparedTermVariant] = {}
    for terms in channels.values():
        for term in terms:
            if term in variants_by_term:
                continue
            variants = tuple(_semantic_term_variants(term, semantic_policy, _alias_index=alias_index))
            variants_by_term[term] = variants
            for variant in variants:
                if variant not in prepared_variants:
                    prepared_variants[variant] = _prepare_term_variant(variant)
    return _PreparedChannelContext(
        channels=channels,
        variants_by_term=variants_by_term,
        prepared_variants=prepared_variants,
    )


def _is_negated_term_prepared(
    folded_text: str,
    negation_patterns: tuple[re.Pattern[str], ...],
) -> bool:
    matches = [
        match
        for pattern in negation_patterns
        for match in pattern.finditer(folded_text)
    ]
    if not matches:
        return False

    def negated_at(match: re.Match[str]) -> bool:
        sentence_start = max(
            folded_text.rfind(".", 0, match.start()),
            folded_text.rfind("!", 0, match.start()),
            folded_text.rfind("?", 0, match.start()),
            folded_text.rfind("\n", 0, match.start()),
        ) + 1
        prefix = folded_text[max(sentence_start, match.start() - 48):match.start()]
        return bool(_QUALIFIER_NEGATION_RE.search(prefix))

    return all(negated_at(match) for match in matches)


def _term_is_present(text: str, term: str) -> bool:
    searchable_text = _searchable_term_text(text, preserve_boundaries=True)
    searchable_term = _searchable_term_text(term, preserve_boundaries=True)
    if not searchable_term:
        return False
    if re.search(
        rf"(?<![a-z0-9]){re.escape(searchable_term)}(?![a-z0-9])",
        searchable_text,
    ):
        return True
    term_tokens = [_normalize_present_token(token) for token in searchable_term.split()]
    if len(term_tokens) < 2:
        return False
    for segment in _TERM_SEGMENT_SPLIT_RE.split(searchable_text):
        text_tokens = [_normalize_present_token(token) for token in segment.split()]
        term_index = 0
        for text_token in text_tokens:
            if text_token == term_tokens[term_index]:
                term_index += 1
                if term_index == len(term_tokens):
                    return True
    return False


def _score_evidence_item_by_channel_with_context(
    item: dict[str, Any],
    context: _PreparedChannelContext,
) -> dict[str, Any]:
    text = _evidence_search_text(item)
    searchable_text = _searchable_term_text(text, preserve_boundaries=True)
    folded_text = _normalize_optional_text(text).casefold()
    segment_tokens: list[list[str]] | None = None
    variant_match_cache: dict[str, bool] = {}

    def variant_matches(variant: str) -> bool:
        cached = variant_match_cache.get(variant)
        if cached is not None:
            return cached
        nonlocal segment_tokens
        prepared = context.prepared_variants[variant]
        present = False
        if prepared.boundary_pattern is not None:
            if prepared.boundary_pattern.search(searchable_text):
                present = True
            elif len(prepared.term_tokens) >= 2:
                if segment_tokens is None:
                    segment_tokens = [
                        [_normalize_present_token(token) for token in segment.split()]
                        for segment in _TERM_SEGMENT_SPLIT_RE.split(searchable_text)
                    ]
                term_tokens = prepared.term_tokens
                target_len = len(term_tokens)
                for text_tokens in segment_tokens:
                    term_index = 0
                    for text_token in text_tokens:
                        if text_token == term_tokens[term_index]:
                            term_index += 1
                            if term_index == target_len:
                                present = True
                                break
                    if present:
                        break
        matched = present and not _is_negated_term_prepared(
            folded_text,
            prepared.negation_patterns,
        )
        variant_match_cache[variant] = matched
        return matched

    coverage = {
        channel: [
            term
            for term in terms
            if any(variant_matches(variant) for variant in context.variants_by_term[term])
        ]
        for channel, terms in context.channels.items()
    }
    score = sum(_RANKING_CHANNEL_WEIGHTS[channel] for channel, terms in coverage.items() if terms)
    return {
        "coverage": coverage,
        "score": score,
        "text": text,
        "relevance_state": "relevant" if any(coverage.values()) else "unmatched",
        "support_state": str(item.get("support_state") or "unverified"),
    }


def score_evidence_item_by_channel(
    item: dict[str, Any],
    job: dict[str, Any],
    *,
    semantic_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return deterministic weighted requirement-channel coverage."""
    return _score_evidence_item_by_channel_with_context(
        item,
        _prepare_channel_scoring_context(job, semantic_policy),
    )


_DEFAULT_SCORE_EVIDENCE_ITEM_BY_CHANNEL = score_evidence_item_by_channel


def build_evidence_excerpt(
    item: dict[str, Any],
    job: dict[str, Any],
    *,
    limit: int = 400,
    semantic_policy: dict[str, Any] | None = None,
) -> str:
    """Keep requirement-bearing source sentences visible within the text cap."""
    raw_text = str(item.get("text") or item.get("scoring_context") or "").strip()
    if not raw_text or len(raw_text) <= limit:
        return raw_text
    terms = [
        term
        for values in _ranking_requirement_channels(job, semantic_policy).values()
        for term in values
        if str(term).strip()
    ]
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+|\n+", raw_text) if part.strip()]
    normalized_terms = [str(term).strip() for term in terms if str(term).strip()]

    def fit_sentence(sentence: str) -> str:
        if len(sentence) <= limit:
            return sentence
        ranked_terms = sorted(
            normalized_terms,
            key=lambda term: (
                -max(
                    (sentence.casefold().find(variant.casefold()) for variant in _semantic_term_variants(term, semantic_policy)),
                    default=-1,
                ),
                len(term),
            ),
        )
        match_start = -1
        for term in ranked_terms:
            for variant in _semantic_term_variants(term, semantic_policy):
                match_start = sentence.casefold().find(variant.casefold())
                if match_start >= 0:
                    break
            if match_start >= 0:
                break
        if match_start < 0:
            return sentence[:limit]
        window_start = max(0, min(match_start - 120, len(sentence) - limit))
        return sentence[window_start:window_start + limit].strip()
    ranked = sorted(
        enumerate(sentences),
        key=lambda pair: (
            -sum(
                any(
                    _term_is_present(_normalize_text(pair[1]), variant)
                    for variant in _semantic_term_variants(term, semantic_policy)
                )
                for term in terms
            ),
            pair[0],
        ),
    )
    selected: list[str] = []
    for _, sentence in ranked:
        candidate_sentence = fit_sentence(sentence)
        candidate = " ".join([*selected, candidate_sentence]).strip()
        if len(candidate) <= limit:
            selected.append(candidate_sentence)
    if not selected:
        return fit_sentence(raw_text)
    return " ".join(selected)


def _collect_experience_entries(profile: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for experience_index, experience in enumerate(profile.get("experiences") or []):
        if not isinstance(experience, dict):
            continue
        items.append(
            _normalise_experience_entry(
                experience,
                experience_index=experience_index,
            )
        )
    return items


def _collect_project_entries(profile: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for project_index, project in enumerate(profile.get("projects") or []):
        if not isinstance(project, dict):
            continue
        items.append(
            _normalise_project_entry(
                project,
                project_index=project_index,
            )
        )
    return items


def _collect_achievement_entries(profile: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for achievement_index, achievement in enumerate(profile.get("achievements") or []):
        if not isinstance(achievement, dict):
            continue
        items.append(
            normalise_evidence_item(
                achievement,
                "achievement",
                f"achievements[{achievement_index}]",
            )
        )
    return items


def _text_overlap_score(text: str, reference_terms: list[str]) -> int:
    lowered_text = _normalize_text(text)
    return sum(1 for term in reference_terms if _normalize_text(term) in lowered_text)


def _select_relevant_texts(values: list[str], reference_terms: list[str], limit: int) -> list[str]:
    if limit <= 0 or not values:
        return []
    ranked = sorted(
        enumerate(values),
        key=lambda pair: (-_text_overlap_score(pair[1], reference_terms), pair[0]),
    )
    selected = [values[index] for index, _ in ranked[:limit]]
    return selected


def _trim_selected_project_entry(
    item: dict[str, Any],
    reference_terms: list[str],
    *,
    policy: dict[str, Any],
) -> dict[str, Any]:
    trimmed = dict(item)
    trimming = dict(policy.get("trimming") or {})
    trimmed["tech_stack"] = _select_relevant_texts(
        list(item.get("tech_stack") or []),
        reference_terms,
        int(trimming.get("stack_lines_per_project", DEFAULT_STACK_LINES_PER_PROJECT)),
    )
    trimmed["highlights"] = _select_relevant_texts(
        list(item.get("highlights") or []),
        reference_terms,
        int(trimming.get("highlights_per_project", DEFAULT_HIGHLIGHTS_PER_PROJECT)),
    )
    return trimmed


def _trim_selected_experience_entry(
    item: dict[str, Any],
    reference_terms: list[str],
    *,
    policy: dict[str, Any],
) -> dict[str, Any]:
    trimmed = dict(item)
    trimming = dict(policy.get("trimming") or {})
    trimmed["bullets"] = _select_relevant_texts(
        list(item.get("bullets") or []),
        reference_terms,
        int(trimming.get("bullets_per_experience", DEFAULT_BULLETS_PER_EXPERIENCE)),
    )
    return trimmed


def _collect_base_items(profile: dict[str, Any]) -> list[dict[str, Any]]:
    return project_candidate_evidence(profile)


def _select_budgeted_items(
    *,
    top_k: int,
    reference_terms: list[str],
    experience_items: list[dict[str, Any]],
    project_items: list[dict[str, Any]],
    achievement_items: list[dict[str, Any]],
    policy: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if top_k <= 0:
        return []
    effective_policy = policy or _cv_analysis_policy_settings(None)
    quotas = dict(effective_policy.get("quotas") or {})

    selected: list[dict[str, Any]] = []
    selected_ids: set[str] = set()
    remaining_slots = top_k

    minimum_experience = 1 if experience_items and remaining_slots > 0 else 0
    minimum_projects = 1 if project_items and remaining_slots > minimum_experience else 0
    reserved_experience = minimum_experience
    remaining_slots -= minimum_experience
    reserved_projects = minimum_projects
    remaining_slots -= minimum_projects

    additional_experience = min(
        max(int(quotas.get("experience_entry_top_k", DEFAULT_EXPERIENCE_ENTRY_TOP_K)) - reserved_experience, 0),
        len(experience_items) - reserved_experience,
        remaining_slots,
    )
    reserved_experience += max(additional_experience, 0)
    remaining_slots -= max(additional_experience, 0)

    additional_projects = min(
        max(int(quotas.get("project_entry_top_k", DEFAULT_PROJECT_ENTRY_TOP_K)) - reserved_projects, 0),
        len(project_items) - reserved_projects,
        remaining_slots,
    )
    reserved_projects += max(additional_projects, 0)
    remaining_slots -= max(additional_projects, 0)

    reserved_achievements = min(
        int(quotas.get("achievement_top_k", DEFAULT_ACHIEVEMENT_TOP_K)),
        len(achievement_items),
        remaining_slots,
    )
    remaining_slots -= reserved_achievements

    for items, limit in (
        (experience_items, reserved_experience),
        (project_items, reserved_projects),
        (achievement_items, reserved_achievements),
        ):
        for item in items[:limit]:
            selected_item = item
            if str(item.get("evidence_type") or "") == "project_entry":
                selected_item = _trim_selected_project_entry(item, reference_terms, policy=effective_policy)
            if str(item.get("evidence_type") or "") == "experience_entry":
                selected_item = _trim_selected_experience_entry(item, reference_terms, policy=effective_policy)
            selected.append(selected_item)
            selected_ids.add(str(item["evidence_id"]))

    if remaining_slots > 0:
        fallback_pool = _sort_items(
            [
                item
                for item in [*experience_items, *project_items, *achievement_items]
                if str(item["evidence_id"]) not in selected_ids
            ]
        )
        for item in fallback_pool[:remaining_slots]:
            selected_item = item
            if str(item.get("evidence_type") or "") == "project_entry":
                selected_item = _trim_selected_project_entry(item, reference_terms, policy=effective_policy)
            if str(item.get("evidence_type") or "") == "experience_entry":
                selected_item = _trim_selected_experience_entry(item, reference_terms, policy=effective_policy)
            selected.append(selected_item)

    return _sort_items(selected)


def _retrieve_evidence_legacy(
    profile: dict[str, Any],
    jd_skills: list[str],
    top_k: int,
) -> list[dict[str, Any]]:
    experience_items = _collect_experience_entries(profile)
    project_items = _collect_project_entries(profile)
    achievement_items = _collect_achievement_entries(profile)

    for item in [*experience_items, *project_items, *achievement_items]:
        item["score"] = score_evidence_item(item, jd_skills)

    return _select_budgeted_items(
        top_k=top_k,
        reference_terms=jd_skills,
        experience_items=_sort_items(experience_items),
        project_items=_sort_items(project_items),
        achievement_items=_sort_items(achievement_items),
    )


def _item_role_family(item: dict[str, Any]) -> str | None:
    explicit_family = _normalize_text(item.get("role_family"))
    if explicit_family:
        return explicit_family
    role_text = _normalize_optional_text(item.get("role") or item.get("name"))
    inferred_family = infer_role_family(role_text)
    return inferred_family


def _score_required_skill_support(item: dict[str, Any], job_context: dict[str, Any]) -> float:
    required_skills = _canonicalize_term_set(list(job_context.get("required_skills") or []))
    if not required_skills:
        return 0.0
    item_skills = _canonicalize_term_set(list(item.get("skills") or []))
    context_tokens = _tokenize(str(item.get("scoring_context") or ""))
    return max(
        _overlap_ratio(item_skills, required_skills),
        _overlap_ratio(context_tokens, required_skills),
    )


def _score_required_skill_support_components(
    item: dict[str, Any],
    job_context: dict[str, Any],
    *,
    config: dict[str, Any] | None,
    semantic_settings: dict[str, Any],
    runtime_state: dict[str, Any],
) -> dict[str, float]:
    return _score_channel_components(
        item,
        job_context,
        config=config,
        semantic_settings=semantic_settings,
        runtime_state=runtime_state,
        lexical_score_fn=_score_required_skill_support,
        semantic_job_texts_fn=_job_required_skill_texts,
        semantic_item_text_fn=_item_required_skill_text,
        lexical_weight_key="required_skill_lexical_weight",
        semantic_weight_key="required_skill_semantic_weight",
    )


def _score_role_alignment(
    item: dict[str, Any],
    job_context: dict[str, Any],
    *,
    config: dict[str, Any] | None = None,
) -> float:
    job_title = _normalize_optional_text(job_context.get("job_title"))
    job_family = _normalize_text(job_context.get("job_family")) or infer_role_family(job_title)
    item_family = _item_role_family(item)

    family_score = 0.0
    if job_family and item_family:
        if job_family == item_family:
            family_score = 1.0
        elif item_family in _role_family_neighbors(config).get(job_family, frozenset()):
            family_score = ROLE_ALIGNMENT_NEIGHBOR_SCORE

    lexical_score = _overlap_ratio(
        _tokenize(_normalize_optional_text(item.get("role") or item.get("name"))),
        _tokenize(job_title),
    )
    return max(family_score, lexical_score)


def _score_role_alignment_components(
    item: dict[str, Any],
    job_context: dict[str, Any],
    *,
    config: dict[str, Any] | None,
    semantic_settings: dict[str, Any],
    runtime_state: dict[str, Any],
) -> dict[str, float]:
    return _score_channel_components(
        item,
        job_context,
        config=config,
        semantic_settings=semantic_settings,
        runtime_state=runtime_state,
        lexical_score_fn=lambda item_, job_context_: _score_role_alignment(item_, job_context_, config=config),
        semantic_job_texts_fn=_job_role_texts,
        semantic_item_text_fn=_item_role_text,
        lexical_weight_key="role_lexical_weight",
        semantic_weight_key="role_semantic_weight",
    )


def _score_domain_alignment_lexical(item: dict[str, Any], job_context: dict[str, Any]) -> float:
    domain_terms = _canonicalize_term_set(
        [
            _normalize_optional_text(job_context.get("domain")),
            _normalize_optional_text(job_context.get("job_family")),
        ]
    )
    if not domain_terms:
        return 0.0
    item_domain_tags = _canonicalize_term_set(list(item.get("domain_tags") or []))
    if item_domain_tags:
        return max(
            _overlap_ratio(item_domain_tags, domain_terms),
            _overlap_ratio(domain_terms, item_domain_tags),
        )
    return _overlap_ratio(_tokenize(str(item.get("scoring_context") or "")), domain_terms)


def _score_responsibility_alignment_lexical(item: dict[str, Any], job_context: dict[str, Any]) -> float:
    responsibilities = list(job_context.get("responsibilities") or [])
    if not responsibilities:
        return 0.0
    responsibility_tokens = set().union(*(_tokenize(text) for text in responsibilities))
    if not responsibility_tokens:
        return 0.0
    theme_tokens = set().union(*(_tokenize(theme) for theme in item.get("responsibility_themes") or []))
    context_tokens = _tokenize(str(item.get("scoring_context") or ""))
    return max(
        _overlap_ratio(theme_tokens, responsibility_tokens),
        _overlap_ratio(context_tokens, responsibility_tokens),
    )


def _hybrid_score(lexical_score: float, semantic_score: float, lexical_weight: float, semantic_weight: float) -> float:
    return _clamp_score((lexical_score * lexical_weight) + (semantic_score * semantic_weight))


def _score_components(
    lexical_score: float,
    semantic_score: float | None,
    *,
    lexical_weight: float,
    semantic_weight: float,
) -> dict[str, Any]:
    return {
        "lexical": round(lexical_score, 6),
        "semantic": round(semantic_score, 6) if semantic_score is not None else None,
        "combined": round(
            lexical_score if semantic_score is None else _hybrid_score(
                lexical_score, semantic_score, lexical_weight, semantic_weight
            ),
            6,
        ),
    }

def _effective_channel_weights(
    semantic_settings: dict[str, Any],
    *,
    lexical_weight_key: str,
    semantic_weight_key: str,
) -> tuple[float, float]:
    if bool(semantic_settings.get("enabled")):
        return (
            float(semantic_settings[lexical_weight_key]),
            float(semantic_settings[semantic_weight_key]),
        )
    # Semantic alignment is disabled, so channel scoring must be lexical-only.
    return (1.0, 0.0)


def _score_channel_components(
    item: dict[str, Any],
    job_context: dict[str, Any],
    *,
    config: dict[str, Any] | None,
    semantic_settings: dict[str, Any],
    runtime_state: dict[str, Any],
    lexical_score_fn: Any,
    semantic_job_texts_fn: Any,
    semantic_item_text_fn: Any,
    lexical_weight_key: str,
    semantic_weight_key: str,
) -> dict[str, Any]:
    lexical_score = float(lexical_score_fn(item, job_context))
    semantic_score: float | None = None
    channel_key = {
        "required_skill_lexical_weight": REQUIRED_SKILL_SUPPORT_CHANNEL,
        "role_lexical_weight": ROLE_ALIGNMENT_CHANNEL,
        "responsibility_lexical_weight": RESPONSIBILITY_ALIGNMENT_CHANNEL,
        "domain_lexical_weight": DOMAIN_ALIGNMENT_CHANNEL,
    }.get(lexical_weight_key)
    unavailable_channels = runtime_state.get("semantic_unavailable_channels") or set()
    lexical_weight, semantic_weight = _effective_channel_weights(
        semantic_settings,
        lexical_weight_key=lexical_weight_key,
        semantic_weight_key=semantic_weight_key,
    )
    if semantic_settings["enabled"] and config is not None and channel_key not in unavailable_channels:
        job_texts = [str(value) for value in semantic_job_texts_fn(job_context) if value and str(value).strip()]
        if not job_texts:
            # There is no comparison to attempt. This is not a provider fallback.
            return _score_components(lexical_score, None, lexical_weight=1.0, semantic_weight=0.0)
        match_detail: dict[str, Any] = {}
        semantic_score = _semantic_similarity(
            job_texts=job_texts,
            item_text=str(semantic_item_text_fn(item)),
            config=config,
            model_name=str(semantic_settings["model"]),
            runtime_state=runtime_state,
            match_detail=match_detail,
        )
        if semantic_score is not None:
            if channel_key in RETRIEVAL_CHANNELS:
                runtime_state.setdefault("semantic_successful_channels", set()).add(channel_key)
            query_text = str(match_detail.get("matched_query_text") or "")
            matching_requirement_ids = [
                str(
                    descriptor.get("source_requirement_id")
                    or descriptor.get("requirement_instance_id")
                    or descriptor.get("requirement_id")
                    or ""
                )
                for descriptor in list(job_context.get("requirement_descriptors") or [])
                if query_text and query_text.casefold() == str(descriptor.get("requirement") or "").casefold()
            ]
            match_detail.update({
                "evidence_id": str(item.get("evidence_id") or "") or None,
                "comparison_id": channel_key,
                "requirement_ids": sorted(value for value in matching_requirement_ids if value),
                "similarity": round(float(semantic_score), 6),
            })
            semantic_matches = runtime_state.setdefault("semantic_matches", [])
            semantic_matches.append(match_detail)
            del semantic_matches[:-100]
        elif semantic_score is None:
            if channel_key:
                runtime_state.setdefault("semantic_unavailable_channels", set()).add(channel_key)
            lexical_weight, semantic_weight = (1.0, 0.0)
    return _score_components(
        lexical_score,
        semantic_score,
        lexical_weight=lexical_weight,
        semantic_weight=semantic_weight,
    )


def _score_domain_alignment_components(
    item: dict[str, Any],
    job_context: dict[str, Any],
    *,
    config: dict[str, Any] | None,
    semantic_settings: dict[str, Any],
    runtime_state: dict[str, Any],
) -> dict[str, float]:
    return _score_channel_components(
        item,
        job_context,
        config=config,
        semantic_settings=semantic_settings,
        runtime_state=runtime_state,
        lexical_score_fn=_score_domain_alignment_lexical,
        semantic_job_texts_fn=lambda ctx: [_job_domain_text(ctx)],
        semantic_item_text_fn=_item_domain_text,
        lexical_weight_key="domain_lexical_weight",
        semantic_weight_key="domain_semantic_weight",
    )


def _score_responsibility_alignment_components(
    item: dict[str, Any],
    job_context: dict[str, Any],
    *,
    config: dict[str, Any] | None,
    semantic_settings: dict[str, Any],
    runtime_state: dict[str, Any],
) -> dict[str, float]:
    return _score_channel_components(
        item,
        job_context,
        config=config,
        semantic_settings=semantic_settings,
        runtime_state=runtime_state,
        lexical_score_fn=_score_responsibility_alignment_lexical,
        semantic_job_texts_fn=lambda ctx: list(ctx.get("responsibilities") or []),
        semantic_item_text_fn=_item_responsibility_text,
        lexical_weight_key="responsibility_lexical_weight",
        semantic_weight_key="responsibility_semantic_weight",
    )


def _channel_score_components(
    item: dict[str, Any],
    channel: str,
    job_context: dict[str, Any],
    *,
    config: dict[str, Any] | None,
    semantic_settings: dict[str, Any],
    runtime_state: dict[str, Any],
) -> dict[str, float]:
    channel_scorers = {
        REQUIRED_SKILL_SUPPORT_CHANNEL: _score_required_skill_support_components,
        ROLE_ALIGNMENT_CHANNEL: _score_role_alignment_components,
        DOMAIN_ALIGNMENT_CHANNEL: _score_domain_alignment_components,
        RESPONSIBILITY_ALIGNMENT_CHANNEL: _score_responsibility_alignment_components,
    }
    scorer = channel_scorers.get(channel)
    if scorer is not None:
        return scorer(
            item,
            job_context,
            config=config,
            semantic_settings=semantic_settings,
            runtime_state=runtime_state,
        )
    return {"lexical": 0.0, "semantic": 0.0, "combined": 0.0}


def _channel_rationale(channel: str, item: dict[str, Any], job_context: dict[str, Any]) -> list[str]:
    def _required_skill_rationale() -> list[str]:
        required_skills = _canonicalize_term_set(list(job_context.get("required_skills") or []))
        item_skills = _canonicalize_term_set(list(item.get("skills") or []))
        matched = sorted(required_skills & item_skills)
        return matched[:3]

    def _role_rationale() -> list[str]:
        item_family = _item_role_family(item)
        job_family = _normalize_text(job_context.get("job_family"))
        reasons: list[str] = []
        if item_family and job_family and item_family == job_family:
            reasons.append(f"role_family:{job_family}")
        role_name = _normalize_optional_text(item.get("role") or item.get("name"))
        if role_name:
            reasons.append(role_name)
        return reasons[:3]

    def _domain_rationale() -> list[str]:
        matched_domains = sorted(
            _canonicalize_term_set(list(item.get("domain_tags") or []))
            & _canonicalize_term_set(
                [
                    _normalize_optional_text(job_context.get("domain")),
                    _normalize_optional_text(job_context.get("job_family")),
                ]
            )
        )
        return matched_domains[:3]

    def _responsibility_rationale() -> list[str]:
        themes = [str(theme) for theme in list(item.get("responsibility_themes") or []) if theme]
        if themes:
            return themes[:3]
        return _select_relevant_texts(
            list(item.get("bullets") or item.get("highlights") or []),
            list(job_context.get("responsibilities") or []),
            1,
        )
    rationale_resolvers = {
        REQUIRED_SKILL_SUPPORT_CHANNEL: _required_skill_rationale,
        ROLE_ALIGNMENT_CHANNEL: _role_rationale,
        DOMAIN_ALIGNMENT_CHANNEL: _domain_rationale,
        RESPONSIBILITY_ALIGNMENT_CHANNEL: _responsibility_rationale,
    }
    resolver = rationale_resolvers.get(channel)
    if resolver is None:
        return []
    return resolver()


def _select_channel_candidates(
    *,
    items: list[dict[str, Any]],
    channel: str,
    job_context: dict[str, Any],
    pool_size: int,
    config: dict[str, Any] | None,
    semantic_settings: dict[str, Any],
    runtime_state: dict[str, Any],
    force_lexical: bool = False,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    scoring_settings = dict(semantic_settings)
    if force_lexical:
        scoring_settings["enabled"] = False
    for item in items:
        channel_subscore = _channel_score_components(
            item,
            channel,
            job_context,
            config=config,
            semantic_settings=scoring_settings,
            runtime_state=runtime_state,
        )
        channel_score = float(channel_subscore["combined"])
        if channel_score <= 0.0:
            continue
        candidates.append(
            {
                **item,
                "channel": channel,
                "channel_score": channel_score,
                "channel_subscore": channel_subscore,
            }
        )
    selected = sorted(
        candidates,
        key=lambda item: (
            -float(item.get("channel_score") or 0.0),
            str(item.get("evidence_id") or ""),
        ),
    )[:pool_size]
    # Rationales are output metadata, not scoring inputs. Build them only for
    # candidates that survive the cap.
    for item in selected:
        item["channel_rationale"] = _channel_rationale(channel, item, job_context)
    return selected


def _merge_channel_pools(channel_pools: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    merged_by_id: dict[str, dict[str, Any]] = {}
    for channel, pool in channel_pools.items():
        for item in pool:
            evidence_id = str(item.get("evidence_id") or "")
            if not evidence_id:
                continue
            existing = merged_by_id.get(evidence_id)
            if existing is None:
                merged_by_id[evidence_id] = {
                    key: value
                    for key, value in item.items()
                    if key not in {"channel", "channel_score", "channel_subscore", "channel_rationale"}
                }
                existing = merged_by_id[evidence_id]
                existing["matched_channels"] = []
                existing["channel_scores"] = {}
                existing["channel_subscores"] = {}
                existing["channel_rationales"] = {}
            matched_channels = list(existing.get("matched_channels") or [])
            if channel not in matched_channels:
                matched_channels.append(channel)
            existing["matched_channels"] = matched_channels
            channel_scores = dict(existing.get("channel_scores") or {})
            channel_scores[channel] = float(item.get("channel_score") or 0.0)
            existing["channel_scores"] = channel_scores
            channel_subscores = dict(existing.get("channel_subscores") or {})
            channel_subscores[channel] = dict(item.get("channel_subscore") or {})
            existing["channel_subscores"] = channel_subscores
            channel_rationales = dict(existing.get("channel_rationales") or {})
            channel_rationales[channel] = list(item.get("channel_rationale") or [])
            existing["channel_rationales"] = channel_rationales
    return sorted(
        merged_by_id.values(),
        key=lambda item: (
            -sum(float(score) for score in dict(item.get("channel_scores") or {}).values()),
            -len(list(item.get("matched_channels") or [])),
            str(item.get("evidence_id") or ""),
        ),
    )


def _is_negated_term(text: str, term: str) -> bool:
    normalized = _normalize_optional_text(text).casefold()
    aliases = _QUALIFIER_CONTEXT_ALIASES.get(term, (term,))
    matches = [
        match
        for alias in aliases
        for match in re.finditer(rf"(?<!\w){re.escape(alias)}(?!\w)", normalized, re.IGNORECASE)
    ]
    if not matches:
        return False

    def negated_at(match: re.Match[str]) -> bool:
        sentence_start = max(
            normalized.rfind(".", 0, match.start()),
            normalized.rfind("!", 0, match.start()),
            normalized.rfind("?", 0, match.start()),
            normalized.rfind("\n", 0, match.start()),
        ) + 1
        prefix = normalized[max(sentence_start, match.start() - 48):match.start()]
        return any(
            re.search(rf"(?<!\w){re.escape(negation)}(?!\w)", prefix, re.IGNORECASE)
            for negation in _QUALIFIER_NEGATION_TERMS
        )

    return all(negated_at(match) for match in matches)


def _term_present(text: str, term: str) -> bool:
    normalized = _normalize_optional_text(text).casefold()
    return any(
        re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", normalized)
        for alias in _QUALIFIER_CONTEXT_ALIASES.get(term, (term,))
    )


def _build_support_fragments(text: str, skills: list[str]) -> list[dict[str, Any]]:
    fragments = [
        fragment.strip(" ,;:-")
        for fragment in re.split(r"(?<=[.!?;])\s+|[\r\n]+", _normalize_optional_text(text))
        if fragment.strip(" ,;:-")
    ]
    result: list[dict[str, Any]] = []
    for fragment in fragments:
        matched_skills = {
            canonicalize_skill(skill)
            for skill in skills
            if re.search(rf"(?<!\w){re.escape(_normalize_optional_text(skill))}(?!\w)", fragment, re.IGNORECASE)
        }
        result.append({"text": fragment, "skills": sorted(matched_skills)})
    return result


def _support_fragments(item: dict[str, Any], config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    stored = item.get("support_fragments")
    if isinstance(stored, list) and all(isinstance(fragment, dict) for fragment in stored):
        return copy.deepcopy(stored)
    source_text = _normalize_optional_text(item.get("text"))
    skills = [str(skill) for skill in list(item.get("skills") or []) if str(skill).strip()]
    fragments = _build_support_fragments(source_text, skills)
    if config:
        for fragment in fragments:
            fragment["skills"] = sorted(
                {canonicalize_skill(skill, config) for skill in fragment.get("skills") or []}
            )
    return fragments


def _evidence_text(item: dict[str, Any]) -> str:
    return _normalize_optional_text(item.get("text"))


_RESPONSIBILITY_PREPOSITIONS = frozenset({
    "about", "across", "at", "by", "during", "for", "from", "in", "into", "on",
    "through", "using", "with", "within",
})
_RESPONSIBILITY_GRAMMAR_WORDS = frozenset({
    "a", "an", "and", "are", "be", "because", "but", "can", "for", "from",
    "have", "higher", "in", "is", "it", "more", "of", "on", "or", "prior",
    "s", "than", "that", "the", "their", "to", "we", "would", "you", "your",
    "including",
})

# Broad equivalences are relevance/transfer candidates, not duty proof.
# A common action/domain (or parent title) cannot supply a missing scoped
# action, object, tool, process, or responsibility in the source fragment.
_RESPONSIBILITY_PROOF_RULES = (
    {
        "requirement": r"\b(reach\s+for\s+a?\s*tool|claude\s+code)\b",
        "actions": ("build", "create", "coordinate", "develop", "use", "automate"),
        "objects": ("tool", "framework", "workflow", "automation", "ai coding agents", "tool access"),
    },
    {
        "requirement": r"\b(check\s+twice|nearly\s+right|accurate|high[- ]quality)\b",
        "actions": ("check", "verify", "verification", "validation", "test", "review", "quality assurance"),
        "objects": ("work", "result", "data", "quality", "accuracy", "accepted"),
    },
    {
        "requirement": r"(?=.*\bms\s+office\b)(?=.*\b(?:online[- ]systems?|online[- ]systemen?|databases?|datenbanken?)\b)",
        "actions": ("use", "conduct", "build", "transform", "analyze", "work", "prepare", "prepared", "report", "reported"),
        "objects": ("microsoft excel", "excel", "microsoft powerpoint", "powerpoint", "office", "sql", "bigquery", "database", "analytics"),
    },
    {
        "requirement": r"\bproblem[- ]solving\b",
        "actions": ("conduct", "identify", "evaluate", "refine", "support", "improve", "develop", "validate"),
        "objects": ("research", "need", "concept", "workflow", "process", "product"),
    },
    {
        "requirement": r"\bbachelor(?:['’�]s)?\s+degree\b",
        "actions": ("bachelor degree",),
        "objects": ("supply chain management", "international business", "economics", "finance", "data", "engineering", "science", "mathematics"),
        "source_section": "education",
    },
    {
        "requirement": r"\bstakeholder\s+management\b",
        "actions": ("support", "coordinate", "manage", "collaborate", "develop"),
        "objects": ("stakeholder", "interdepartmental", "cross-functional", "coordination", "sop"),
    },
    {
        "requirement": r"\btake\s+responsibility|practical\s+approach\b",
        "actions": ("design", "execute", "conduct", "manage", "develop", "launch"),
        "objects": ("research", "study", "project", "product", "launch", "decision"),
    },
    {
        "requirement": r"\banalytical|detail-focused|organise\s+information|accurate",
        "actions": ("analyze", "conduct", "manage", "review", "validate", "produce", "data analyst"),
        "objects": ("data", "research", "quality", "qa", "performance", "reporting", "power bi", "dashboard"),
    },
    {
        "requirement": r"\bexecutive\s+search|recruitment|professional\s+environment|previous\s+experience",
        "actions": ("conduct", "manage", "develop", "research", "work"),
        "objects": ("research", "product", "professional", "experience", "environment", "market"),
    },
)


def _responsibility_stem(token: str) -> str:
    token = token.casefold()
    if token in {"built", "created", "creating", "used", "led"}:
        return {"built": "build", "created": "create", "creating": "create", "used": "use", "led": "lead"}[token]
    # Match the ordinary inflections of common evidence actions. The
    # suffix stemmer below already strips -ed/-ing from these forms.
    if token in {"manage", "analyze", "prepare", "provide", "coordinate", "execute",
                 "derive", "schedule", "improve", "validate"}:
        return token[:-1]
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith("ing") and len(token) > 5:
        return token[:-3]
    if token.endswith("ed") and len(token) > 4:
        return token[:-2]
    if token.endswith("es") and len(token) > 4:
        return token[:-2]
    if token.endswith("s") and len(token) > 3:
        return token[:-1]
    return token


def _responsibility_tokens(text: str) -> set[str]:
    return {
        _responsibility_stem(token)
        for token in re.findall(r"[^\W_]+", _normalize_optional_text(text).casefold())
        if token not in _STOPWORDS
        and token not in _RESPONSIBILITY_GRAMMAR_WORDS
        and token not in _RESPONSIBILITY_PREPOSITIONS
    }


def _responsibility_parts(text: str) -> tuple[str, set[str], set[str]]:
    normalized = _normalize_optional_text(text).casefold()
    # Numeric duration is assessed separately by the existing comparator.
    # Do NOT discard everything after a preposition: that is often the
    # actual duty scope ("dashboards in Grafana", "support the team in KYC").
    content = re.sub(
        r"\b(?:(?:at\s+least|minimum|mindestens|more\s+than|mehr\s+als|"
        r"less\s+than|under|weniger\s+als|at\s+most|no\s+more\s+than|"
        r"not\s+more\s+than|no\s+less\s+than|not\s+less\s+than)\s+)?"
        r"\d+(?:[.,]\d+)?\s*(?:\+|plus)?\s*(?:years?|yrs?|jahre|jahren|"
        r"months?|monate|monat)\b",
        " ",
        normalized,
    )
    core = [
        token
        for token in re.findall(r"[^\W_]+", content)
        if token not in _STOPWORDS
        and token not in _RESPONSIBILITY_GRAMMAR_WORDS
        and token not in _RESPONSIBILITY_PREPOSITIONS
    ]
    qualifiers = {
        term
        for term in _QUALIFIER_CONTEXT_TERMS
        if any(re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", normalized) for alias in _QUALIFIER_CONTEXT_ALIASES.get(term, (term,)))
    }
    action = _responsibility_stem(core[0]) if core else ""
    objects = {_responsibility_stem(token) for token in core[1:]}
    return action, objects, qualifiers


def _responsibility_constraints(text: str) -> dict[str, Any]:
    normalized = _normalize_optional_text(text).casefold()
    tokens = re.findall(r"[^\W_]+", normalized)
    action, objects, qualifiers = _responsibility_parts(text)
    duration = _parse_duration_qualifier(normalized)
    entity_tokens: set[str] = set()
    domain_tokens: set[str] = set()
    domain_concepts: list[set[str]] = []
    tail_stops = {
        "and", "at", "daily", "for", "in", "least", "more", "no", "or",
        "prior", "recently", "than", "the", "to", "with", "without",
    }
    for index, token in enumerate(tokens):
        is_degree_domain = token == "in" and "degree" in tokens[:index]
        is_entity_marker = token in {"using", "with", "use"} or (
            token == "in" and index > 0 and tokens[index - 1] == "experience"
        )
        if not is_entity_marker and not is_degree_domain:
            continue
        if is_degree_domain:
            degree_tail = re.search(r"\bdegree\b.*?\bin\s+(.+?)(?:;|$)", normalized)
            alternatives = re.split(
                r"\s*(?:,|\bor\b|\band\b)\s*",
                degree_tail.group(1) if degree_tail else "",
            )
            for alternative in alternatives:
                concept = {
                    _responsibility_stem(value)
                    for value in re.findall(r"[a-z0-9]+", alternative)
                    if value not in _STOPWORDS
                    and value not in _RESPONSIBILITY_GRAMMAR_WORDS
                    and value not in {"related", "field"}
                }
                if concept:
                    domain_concepts.append(concept)
                    domain_tokens.update(concept)
            continue
        tail = tokens[index + 1 :]
        cut = next(
            (position for position, value in enumerate(tail) if value in tail_stops or value.isdigit()),
            len(tail),
        )
        target = {
            _responsibility_stem(value)
            for value in tail[:cut]
            if value not in _STOPWORDS
            and value not in _RESPONSIBILITY_GRAMMAR_WORDS
        }
        entity_tokens.update(target)
    if duration and not entity_tokens:
        entity_tokens.update(objects)
    level = _parse_requirement_qualifiers(normalized).get("level", {}).get("value")
    level_tokens = {_responsibility_stem(str(level))} if level else set()
    return {
        "action": action,
        "objects": objects,
        "qualifiers": qualifiers,
        "entity_tokens": entity_tokens,
        "domain_tokens": domain_tokens,
        "domain_concepts": domain_concepts,
        "level_tokens": level_tokens,
        "duration": duration,
    }


def _related_education_domain_match(
    requirement_text: str,
    domain_concepts: list[set[str]],
    evidence_tokens: set[str],
) -> bool:
    if "related field" not in _normalize_optional_text(requirement_text).casefold():
        return False
    related_groups = (
        {"business", "busines", "economic", "finance", "account", "commerce", "management"},
        {"data", "engineer", "mathematic", "statistic", "computer", "technology", "informatics"},
    )
    return any(
        concept & group and evidence_tokens & group
        for concept in domain_concepts
        for group in related_groups
    )


def _responsibility_term_aliases(term: str) -> tuple[str, ...]:
    variants = [term, f"{term}ing", f"{term}ed", f"{term}s"]
    if term.endswith("e"):
        variants.extend((f"{term}d", f"{term[:-1]}ing"))
    variants.extend({"build": ("built",), "lead": ("led",)}.get(term, ()))
    return tuple(dict.fromkeys(variants))


def _responsibility_is_negated(text: str, terms: set[str]) -> bool:
    normalized = _normalize_optional_text(text).casefold()
    negation = r"(?:no|not|never|without|haven't|didn't|kein|keine|keinen|nicht)"
    for term in terms:
        aliases = "|".join(re.escape(alias) for alias in _responsibility_term_aliases(term))
        if re.search(rf"(?<!\w){negation}\b.{{0,48}}\b(?:{aliases})(?!\w)", normalized):
            return True
    return False


def _responsibility_alias_present(text: str, aliases: tuple[str, ...]) -> bool:
    normalized = _normalize_optional_text(text).casefold()
    tokens = {_responsibility_stem(token) for token in re.findall(r"[a-z0-9]+", normalized)}
    return any(
        (
            all(_responsibility_stem(token) in tokens for token in alias.split())
            if " " in alias
            else _responsibility_stem(alias) in tokens
        )
        for alias in aliases
    )


def _responsibility_rule_support(
    requirement_text: str,
    evidence_text: str,
    evidence_metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    metadata = evidence_metadata or {}
    proof_text = " ".join(
        [
            evidence_text,
            *(str(metadata.get(field) or "") for field in ("name", "title", "role", "business_value")),
        ]
    )
    candidate_match = False
    contextual_match = False
    for rule in _RESPONSIBILITY_PROOF_RULES:
        if not re.search(str(rule["requirement"]), _normalize_optional_text(requirement_text).casefold()):
            continue
        source_section = str(rule.get("source_section") or "")
        if source_section and str(metadata.get("source_section") or "") != source_section:
            continue
        action_match = _responsibility_alias_present(proof_text, tuple(rule["actions"]))
        object_match = _responsibility_alias_present(proof_text, tuple(rule["objects"]))
        if not (action_match and object_match):
            continue
        candidate_match = True
        # For an assigned context (rather than a loose retrieval candidate),
        # require action/object evidence in the source fragment. Educational
        # parent metadata may provide the degree context of coursework; it
        # still cannot prove the degree or complete duty.
        contextual_text = evidence_text
        if source_section == "education":
            contextual_text += " " + " ".join(str(metadata.get(field) or "") for field in ("role", "title"))
        if (
            _responsibility_alias_present(contextual_text, tuple(rule["actions"]))
            and _responsibility_alias_present(contextual_text, tuple(rule["objects"]))
        ):
            contextual_match = True
            break
    return {"candidate_match": candidate_match, "contextual_match": contextual_match}


def _experience_responsibility_scopes(text: str) -> list[set[str]] | None:
    """Only explicit experience qualifications allow alternative domains.

    A duty containing "recruitment" or "experience" in its tail is not an
    experience qualification. Commas stand for alternatives only in an
    explicit OR list; conjunctive scope within an alternative is retained.
    """
    match = re.match(
        r"^(?:(?:previous|prior|initial|first|relevant|practical|professional)\s+)?"
        r"experience\s+(?:in|with)\s+(.+)$",
        _normalize_optional_text(text).casefold(),
    )
    if not match:
        return None
    tail = re.split(
        r"\b(?:would be beneficial|is (?:desirable|beneficial|preferred|not essential)|"
        r"but is not essential)\b",
        match.group(1),
        maxsplit=1,
    )[0]
    alternatives = re.split(r"\s*(?:,|\bor\b)\s*", tail) if re.search(r"\bor\b", tail) else [tail]
    scopes = []
    for alternative in alternatives:
        _, objects, _ = _responsibility_parts("experience " + alternative)
        scope = objects - {"another"}
        if scope:
            scopes.append(scope)
    return scopes


_RESPONSIBILITY_ACTION_STEMS = frozenset(
    _responsibility_stem(value)
    for value in ("experience", "conduct", "manage", "develop", "research", "work",
                  "build", "use", "create", "implement", "analyze", "deploy", "support",
                  "coordinate", "lead", "perform", "execute", "design", "participate",
                  "monitor", "audit", "review", "test", "maintain", "schedule", "present",
                  "report", "collect", "check", "prepare", "apply", "validate",
                  "investigate", "identify", "launch", "provide", "improve", "derive")
)


def _direct_experience_action(evidence_text: str) -> bool:
    # Capability metadata alone does not establish performed work. Accept
    # an explicit experience assertion or a concrete action in the actual
    # evidence statement, with the complete requested domain checked below.
    action, _, _ = _responsibility_parts(evidence_text)
    return action in _RESPONSIBILITY_ACTION_STEMS and _responsibility_action_attested(evidence_text, action)


def _responsibility_action_clauses(text: str) -> list[str]:
    """Split only clear new coordinated actions, not object/skill lists.

    A single action such as "build dashboards in Grafana" must not borrow
    Grafana or a duration from a disconnected action in the same sentence.
    Preserve shared-object verbs ("built and deployed dashboards") and
    lists such as "market and competitor research".
    """
    normalized = _normalize_optional_text(text)
    clauses: list[str] = []
    start = 0
    for match in re.finditer(
        r"(?:[,;]\s*(?:(?:and|but)\s+)?|\b(?:and|but|whereas|while)\s+)"
        r"(?=(?:also\s+)?(?P<verb>[^\W\d_]+)\b)",
        normalized,
        re.IGNORECASE,
    ):
        verb = match.group("verb").casefold()
        if verb.endswith("ing") or _responsibility_stem(verb) not in _RESPONSIBILITY_ACTION_STEMS:
            continue
        _, preceding_objects, _ = _responsibility_parts(normalized[start:match.start()])
        if not preceding_objects:
            continue
        clauses.append(normalized[start:match.start()].strip())
        start = match.end()
    clauses.append(normalized[start:].strip())
    return clauses


def _responsibility_action_attested(text: str, action: str) -> bool:
    """Reject explicit prospective action, not actual work with future effects."""
    normalized = _normalize_optional_text(text).casefold()
    prospective = re.compile(
        r"\b(?:will|would|could|may|might|should|"
        r"plan(?:ned|ning)?\s+to|intend(?:ed|ing)?\s+to|"
        r"propos(?:e|ed|ing)\s+to|expect(?:ed|ing)?\s+to|"
        r"aim(?:ed|ing)?\s+to|hope(?:d|s)?\s+to|"
        r"learn(?:ed|ing)?\s+to|interested\s+in)\s+(?:\w+\s+){0,3}$"
    )
    for match in re.finditer(r"[^\W\d_]+", normalized):
        if _responsibility_stem(match.group()) != action:
            continue
        prefix = normalized[max(0, match.start() - 96):match.start()]
        if prospective.search(prefix):
            continue
        if re.search(r"\b(?:if needed|if required|if requested)\b", normalized[match.end():]):
            continue
        return True
    return False


def _assess_responsibility_statement(
    requirement_text: str,
    evidence_text: str,
    evidence_metadata: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    constraints = _responsibility_constraints(requirement_text)
    action = str(constraints["action"])
    objects = set(constraints["objects"])
    qualifiers = set(constraints["qualifiers"])
    evidence_tokens = _responsibility_tokens(evidence_text)
    action_match = bool(action) and _responsibility_action_attested(evidence_text, action)
    object_overlap = objects & evidence_tokens
    # An objectless/action-only match cannot establish a concrete duty.
    object_match = bool(objects) and objects <= evidence_tokens
    qualifier_status = "satisfied" if all(
        _term_present(evidence_text, qualifier) for qualifier in qualifiers
    ) else "unverified"
    entity_tokens = set(constraints["entity_tokens"])
    domain_concepts = list(constraints["domain_concepts"])
    level_tokens = set(constraints["level_tokens"])
    entity_match = not entity_tokens or entity_tokens <= evidence_tokens
    requirement_normalized = _normalize_optional_text(requirement_text).casefold()
    evidence_normalized = _normalize_optional_text(evidence_text).casefold()
    source_section = str((evidence_metadata or {}).get("source_section") or "")
    domain_match = (
        not domain_concepts
        or any(concept <= evidence_tokens for concept in domain_concepts)
    )
    if not domain_match and source_section == "education":
        domain_match = _related_education_domain_match(
            requirement_text,
            domain_concepts,
            evidence_tokens,
        )
    level_match = not level_tokens or level_tokens <= evidence_tokens
    level_domain_match = domain_match and level_match
    duration = constraints["duration"]
    evidence_duration = _parse_duration_qualifier(evidence_text)
    duration_match = (
        True
        if not duration
        else _duration_satisfies(duration, evidence_duration or {}) is True
    )
    # Credential domains are separately parsed alternatives, not duties.
    # Require the degree itself in the actual evidence, never its parent title.
    degree = re.match(r"^(?:a\s+)?(bachelor|master)(?:['’]?s)?\s+degree\b", requirement_normalized)
    if degree:
        action_match = (
            (not source_section or source_section == "education")
            and bool(re.search(rf"\b{degree.group(1)}(?:['’]?s)?\s+degree\b", evidence_normalized))
            and not re.search(
                r"\b(?:expected|planned|anticipated|prospective|future|will earn)\b",
                evidence_normalized,
            )
        )
        object_match = bool(action_match and domain_match)
        # Parsed degree-domain alternatives, not a bag of all listed fields.
        if domain_concepts:
            entity_match = domain_match
    scopes = _experience_responsibility_scopes(requirement_text)
    if scopes is not None:
        action_match = _direct_experience_action(evidence_text)
        entity_match = any(scope <= evidence_tokens for scope in scopes)
        object_match = entity_match

    rule_support = _responsibility_rule_support(requirement_text, evidence_text, evidence_metadata)
    candidate_match = (action_match and bool(object_overlap)) or bool(rule_support["candidate_match"])
    # Broad lexical equivalences remain candidates for retrieval/transfer
    # only. They must never overwrite exact action, object or scope proof.
    direct_scope_match = bool(
        action_match and object_match and entity_match and level_domain_match
        and source_section != "certifications"
    )
    candidate_match = candidate_match or direct_scope_match
    contradicted = _responsibility_is_negated(
        evidence_text,
        {term for term in (action, *objects, *qualifiers) if term},
    )
    direct_scope_match = direct_scope_match and not contradicted
    verified_support = (
        direct_scope_match
        and duration_match
        and qualifier_status == "satisfied"
    )
    policy, professional_evidence_required = _strict_professional_evidence_required(
        requirement_text,
        evidence_metadata,
        config,
    )
    if professional_evidence_required:
        verified_support = False
    # These legacy relevance rules can point to useful transferable/context
    # evidence (including partial skill components and related coursework).
    # They do not prove the requested duty or its missing scope.
    contextual_match = (
        bool(rule_support["contextual_match"])
        and not contradicted and entity_match and duration_match and level_domain_match
        and qualifier_status == "satisfied" and not professional_evidence_required
    )
    return {
        "candidate_match": candidate_match,
        "contextual_match": contextual_match,
        "direct_scope_match": direct_scope_match,
        "action_match": action_match,
        "object_match": object_match,
        "entity_match": entity_match,
        "duration_match": duration_match,
        "level_domain_match": level_domain_match,
        "qualifier_status": "contradicted" if contradicted else qualifier_status,
        "contradicted": contradicted,
        "verified_support": verified_support,
        "professional_evidence_required": professional_evidence_required,
        "experience_gap_reasons": policy["gap_reasons"] if professional_evidence_required else [],
    }


def _assess_responsibility_support(
    requirement_text: str,
    evidence_text: str,
    evidence_metadata: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    assessment = _assess_responsibility_statement(
        requirement_text, evidence_text, evidence_metadata, config,
    )
    # A compound source still requires every term and qualifier together.
    # For single-action duties, use the actual action-local clause rather
    # than assembling a proof from unrelated coordinated actions.
    clauses = _responsibility_action_clauses(evidence_text)
    if len(clauses) <= 1 or len(_responsibility_action_clauses(requirement_text)) > 1:
        return assessment
    scoped = [
        _assess_responsibility_statement(requirement_text, clause, evidence_metadata, config)
        for clause in clauses
    ]
    best = max(
        scoped,
        key=lambda item: (
            item["verified_support"], item["direct_scope_match"], item["candidate_match"],
        ),
    )
    # Never use this split to erase a contradiction in the original evidence.
    if assessment["contradicted"]:
        best = {**best, "contradicted": True, "qualifier_status": "contradicted",
                "direct_scope_match": False, "verified_support": False}
    return {
        **best,
        "candidate_match": assessment["candidate_match"] or any(item["candidate_match"] for item in scoped),
        "contextual_match": not assessment["contradicted"] and assessment["contextual_match"],
    }


def _duration_satisfies(required: dict[str, Any], evidence: dict[str, Any]) -> bool | None:
    if evidence.get("negated"):
        return None
    required_months = int(required.get("months") or 0)
    evidence_months = int(evidence.get("months") or 0)
    if not required_months or not evidence_months:
        return None

    def interval(value: dict[str, Any]) -> tuple[tuple[int, bool] | None, tuple[int, bool] | None]:
        months = int(value.get("months") or 0)
        comparator = str(value.get("comparator") or "gte")
        if comparator == "gt":
            return (months, False), None
        if comparator == "lt":
            return None, (months, False)
        if comparator == "lte":
            return None, (months, True)
        return (months, True), None

    required_lower, required_upper = interval(required)
    evidence_lower, evidence_upper = interval(evidence)
    if required_lower:
        if evidence_lower is None or evidence_lower[0] < required_lower[0]:
            return False
        if evidence_lower[0] == required_lower[0] and not required_lower[1] and evidence_lower[1]:
            return False
    if required_upper:
        if evidence_upper is None or evidence_upper[0] > required_upper[0]:
            return False
        if evidence_upper[0] == required_upper[0] and not required_upper[1] and evidence_upper[1]:
            return False
    return True


def _explicit_shared_skill_duration(
    text: str, skills: set[str], target: str,
) -> str:
    """Recover a duration only from the explicit "both X and Y ... for N years" form."""
    if len(skills) != 2 or target not in skills:
        return ""
    left, right = sorted(re.escape(value) for value in skills)
    match = re.search(
        rf"\bboth\s+(?:{left}\s+and\s+{right}|{right}\s+and\s+{left})(?!\w)"
        r"(?P<scope>[^,;.!?]*?\bfor\s+\d+(?:\.\d+)?\s*(?:\+\s*)?(?:years?|yrs?|months?)\b)",
        text,
        re.IGNORECASE,
    )
    if match is None or _parse_duration_qualifier(text[:match.start("scope")]):
        return ""
    if re.search(r"\b(?:only|whereas|while|but|respectively|and)\b", match["scope"], re.IGNORECASE):
        return ""
    return match.group(0)


def _assess_requirement_support(
    item: dict[str, Any],
    descriptor: dict[str, Any],
    config: dict[str, Any] | None,
) -> dict[str, Any]:
    canonical_skill = str(descriptor.get("canonical_skill") or "")
    accepted_skills = {canonical_skill, *descriptor.get("support_skill_alternatives", ())}
    canonical_match = any(
        canonicalize_skill(str(skill), config) in accepted_skills
        for skill in list(item.get("skills") or [])
        if str(skill).strip()
    )
    assessment: dict[str, Any] = {
        "requirement": str(descriptor.get("requirement") or "").strip(),
        "canonical_match": canonical_match,
        "qualifier_status": "unverified",
        "qualified_support": False,
        "supporting_qualifiers": [],
        "contradicting_qualifiers": [],
    }
    if not canonical_match:
        return {**assessment, "no_canonical_match": True}

    qualifiers = dict(descriptor.get("qualifiers") or {})
    if item.get("literal_inventory_only") and (
        qualifiers or experience_requirement_policy(str(descriptor.get("requirement") or ""), descriptor)["experience_shaped"]
    ):
        # A stack declaration establishes the named technology, but not
        # the additional scope of an experience/proficiency requirement.
        policy, professional_required = _strict_professional_evidence_required(
            str(descriptor.get("requirement") or ""), item, config, descriptor,
        )
        return {**assessment, "professional_evidence_required": professional_required,
                "experience_gap_reasons": policy["gap_reasons"] if professional_required else []}
    fragments = _support_fragments(item, config)
    if qualifiers:
        scoped = []
        for fragment in fragments:
            skills = {canonicalize_skill(str(skill), config) for skill in fragment.get("skills") or []}
            if canonical_skill not in skills:
                continue
            if len(skills) == 1:
                scoped.append(fragment)
            elif "duration" in qualifiers:
                shared_text = _explicit_shared_skill_duration(
                    str(fragment.get("text") or ""), skills, canonical_skill,
                )
                if shared_text and not _is_negated_term(str(fragment.get("text") or ""), canonical_skill):
                    scoped.append({"text": shared_text, "skills": [canonical_skill]})
        fragments = scoped
        if not fragments:
            return assessment
    else:
        # Use the actually attested concept/example when checking negation.
        attested = [canonicalize_skill(str(skill), config) for skill in item.get("skills") or []]
        fragments = [{"text": _evidence_text(item), "skills": [skill]}
                     for skill in dict.fromkeys(attested) if skill in accepted_skills]

    fragment_assessments: list[dict[str, Any]] = []
    for fragment in fragments:
        text = _normalize_optional_text(fragment.get("text"))
        supporting: list[str] = []
        contradicting: list[str] = []
        if not qualifiers and any(_is_negated_term(text, skill) for skill in fragment.get("skills") or [canonical_skill]):
            contradicting.append("skill")
        duration = qualifiers.get("duration")
        if isinstance(duration, dict):
            result = _duration_satisfies(duration, _parse_duration_qualifier(text) or {})
            if result is True:
                supporting.append("duration")
            elif result is False:
                contradicting.append("duration")
        context = qualifiers.get("context")
        if isinstance(context, dict):
            for term in list(context.get("all_of") or []):
                term = str(term).casefold()
                if _is_negated_term(text, term):
                    contradicting.append(f"context:{term}")
                elif _term_present(text, term):
                    supporting.append(f"context:{term}")
        level = qualifiers.get("level")
        if isinstance(level, dict):
            value = str(level.get("value") or "").casefold()
            if value and _is_negated_term(text, value):
                contradicting.append("level")
            elif value and re.search(rf"(?<!\w){re.escape(value)}(?!\w)", text.casefold()):
                supporting.append("level")
        required_qualifier_count = sum(
            len(list(value.get("all_of") or [])) if isinstance(value, dict) and "all_of" in value else 1
            for value in qualifiers.values()
        )
        status = "contradicted" if contradicting else (
            "supported" if len(supporting) == required_qualifier_count else "unverified"
        )
        fragment_assessments.append(
            {
                "qualifier_status": status,
                "supporting_qualifiers": list(dict.fromkeys(supporting)),
                "contradicting_qualifiers": list(dict.fromkeys(contradicting)),
            }
        )
        if status == "supported":
            assessment["qualified_support"] = True
    assessment["qualifier_status"] = (
        "supported"
        if assessment["qualified_support"]
        else "contradicted"
        if any(fragment["qualifier_status"] == "contradicted" for fragment in fragment_assessments)
        else "unverified"
    )
    assessment["fragment_assessments"] = fragment_assessments
    assessment["supporting_qualifiers"] = list(dict.fromkeys(
        qualifier
        for fragment in fragment_assessments
        for qualifier in fragment["supporting_qualifiers"]
    ))
    assessment["contradicting_qualifiers"] = list(dict.fromkeys(
        qualifier
        for fragment in fragment_assessments
        for qualifier in fragment["contradicting_qualifiers"]
    ))
    policy, professional_evidence_required = _strict_professional_evidence_required(
        str(descriptor.get("requirement") or ""),
        item,
        config,
        descriptor,
    )
    if professional_evidence_required:
        assessment["qualified_support"] = False
        if assessment["qualifier_status"] == "supported":
            assessment["qualifier_status"] = "unverified"
    if descriptor.get("shared_source_scope_unverified"):
        # A skill mention under an unmodeled shared requirement cannot attest
        # that requirement, even when the candidate knows the bare skill.
        assessment["shared_source_scope_unverified"] = True
        if assessment["qualified_support"]:
            assessment["qualified_support"] = False
            assessment["qualifier_status"] = "unverified"
    assessment["professional_evidence_required"] = professional_evidence_required
    assessment["experience_gap_reasons"] = policy["gap_reasons"] if professional_evidence_required else []
    return assessment


def _annotate_requirement_support(
    items: list[dict[str, Any]],
    descriptors: list[dict[str, Any]],
    config: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    for item in items:
        canonical_ids: list[str] = []
        supported_ids: list[str] = []
        assessments: dict[str, dict[str, Any]] = {}
        for descriptor in descriptors:
            requirement_ref = _descriptor_requirement_ref(descriptor)
            assessment = _assess_requirement_support(item, descriptor, config)
            assessments[requirement_ref] = assessment
            if assessment["canonical_match"]:
                canonical_ids.append(requirement_ref)
            if assessment["qualified_support"]:
                supported_ids.append(requirement_ref)
        item["canonical_requirement_ids"] = list(dict.fromkeys(canonical_ids))
        item["supported_requirement_ids"] = list(dict.fromkeys([
            *supported_ids,
            *list(item.get("responsibility_requirement_ids") or []),
        ]))
        item["requirement_assessments"] = assessments
        statuses = [str(value.get("qualifier_status") or "unverified") for value in assessments.values()]
        item["support_state"] = (
            "supported"
            if "supported" in statuses
            else "contradicted"
            if "contradicted" in statuses
            else "unverified"
        )
    return items


def _requirement_support_map(
    items: list[dict[str, Any]],
    field: str = "supported_requirement_ids",
) -> dict[str, list[str]]:
    support: dict[str, list[str]] = {}
    for item in items:
        evidence_id = str(item.get("evidence_id") or "")
        if not evidence_id:
            continue
        for requirement_id in list(item.get(field) or []):
            support.setdefault(str(requirement_id), []).append(evidence_id)
    return {key: list(dict.fromkeys(value)) for key, value in support.items()}


def _responsibility_support_maps(
    items: list[dict[str, Any]],
    entities: list[dict[str, Any]],
    config: dict[str, Any] | None = None,
    *,
    include_context: bool = False,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    support: dict[str, list[str]] = {}
    context: dict[str, list[str]] = {}
    if not entities:
        return support, context
    # Reuse the same fragment extraction across every duty in this job.
    fragments_by_item = [(item, _support_fragments(item, config)) for item in items]
    for entity in entities:
        requirement_id = str(
            entity.get("source_requirement_id")
            or entity.get("requirement_instance_id")
            or entity.get("id")
            or ""
        ).strip()
        requirement_text = str(
            entity.get("text")
            or entity.get("requirement_text")
            or entity.get("raw_text")
            or ""
        ).strip()
        if not requirement_id or not requirement_text:
            continue
        for item, fragments in fragments_by_item:
            evidence_id = str(item.get("evidence_id") or "").strip()
            if not evidence_id:
                continue
            contextual_match = False
            for fragment in fragments:
                assessment = _assess_responsibility_support(
                    requirement_text, str(fragment.get("text") or ""), item, config,
                )
                if assessment["verified_support"]:
                    support.setdefault(requirement_id, []).append(evidence_id)
                    break
                contextual_match = contextual_match or assessment["contextual_match"]
            else:
                if include_context and contextual_match:
                    context.setdefault(requirement_id, []).append(evidence_id)
    return (
        {key: list(dict.fromkeys(value)) for key, value in support.items()},
        {key: list(dict.fromkeys(value)) for key, value in context.items()},
    )


def _responsibility_support_map(
    items: list[dict[str, Any]], entities: list[dict[str, Any]],
    config: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    return _responsibility_support_maps(items, entities, config)[0]


def _annotate_responsibility_support(
    items: list[dict[str, Any]],
    entities: list[dict[str, Any]],
    config: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    support, context = _responsibility_support_maps(
        items, entities, config, include_context=not bool((config or {}).get("_shortlist_assessment")),
    )
    evidence_to_context: dict[str, list[str]] = {}
    for requirement_id, evidence_ids in context.items():
        for evidence_id in evidence_ids:
            evidence_to_context.setdefault(evidence_id, []).append(requirement_id)
    evidence_to_requirements: dict[str, list[str]] = {}
    for requirement_id, evidence_ids in support.items():
        for evidence_id in evidence_ids:
            evidence_to_requirements.setdefault(evidence_id, []).append(requirement_id)
    for item in items:
        evidence_id = str(item.get("evidence_id") or "")
        responsibility_ids = list(dict.fromkeys(evidence_to_requirements.get(evidence_id, [])))
        item["responsibility_requirement_ids"] = responsibility_ids
        item["contextual_requirement_ids"] = list(dict.fromkeys(evidence_to_context.get(evidence_id, [])))
        item["supported_requirement_ids"] = list(dict.fromkeys([
            *list(item.get("supported_requirement_ids") or []),
            *responsibility_ids,
        ]))
        if responsibility_ids and str(item.get("support_state") or "unverified") == "unverified":
            item["support_state"] = "supported"
    return support


def _base_selection_score(item: dict[str, Any], *, policy: dict[str, Any]) -> float:
    channel_weights = dict(policy.get("channel_weights") or {})
    channel_scores = dict(item.get("channel_scores") or {})
    weighted_score = sum(
        float(channel_scores.get(channel) or 0.0) * float(channel_weights.get(channel, 0.0))
        for channel in RETRIEVAL_CHANNELS
    )
    matched_channels = list(item.get("matched_channels") or [])
    multi_channel_bonus = max(len(matched_channels) - 1, 0) * float(policy.get("multi_channel_bonus", 0.0))
    return weighted_score + multi_channel_bonus


def _selection_requirement_ids(item: dict[str, Any]) -> set[str]:
    """Evidence selection may consider context; proof consumers never use it."""
    return {
        str(value)
        for field in ("supported_requirement_ids", "contextual_requirement_ids")
        for value in list(item.get(field) or [])
    }


def _coverage_gain(
    item: dict[str, Any],
    covered_channel_scores: dict[str, float],
    covered_requirement_ids: set[str],
    *,
    policy: dict[str, Any],
) -> float:
    channel_weights = dict(policy.get("channel_weights") or {})
    channel_scores = dict(item.get("channel_scores") or {})
    channel_gain = sum(
        max(float(channel_scores.get(channel) or 0.0) - covered_channel_scores.get(channel, 0.0), 0.0)
        * float(channel_weights.get(channel, 0.0))
        for channel in RETRIEVAL_CHANNELS
    )
    requirement_gain = len(
        _selection_requirement_ids(item) - covered_requirement_ids
    ) * float(policy.get("requirement_gain_weight", 0.0))
    return channel_gain + requirement_gain


def _selection_reasons(item: dict[str, Any]) -> list[str]:
    channel_scores = dict(item.get("channel_scores") or {})
    ordered_channels = sorted(
        list(item.get("matched_channels") or []),
        key=lambda channel: (-float(channel_scores.get(channel) or 0.0), channel),
    )
    return ordered_channels[:3]


def _reference_terms(job_context: dict[str, Any]) -> list[str]:
    terms: list[str] = []
    terms.extend(list(job_context.get("required_skills") or []))
    terms.extend(list(job_context.get("preferred_skills") or []))
    terms.extend(list(job_context.get("responsibilities") or []))
    title = _normalize_optional_text(job_context.get("job_title"))
    if title:
        terms.append(title)
    domain = _normalize_optional_text(job_context.get("domain"))
    if domain:
        terms.append(domain)
    job_family = _normalize_optional_text(job_context.get("job_family"))
    if job_family:
        terms.append(job_family)
    return terms


def _finalize_selected_item(item: dict[str, Any], job_context: dict[str, Any], *, policy: dict[str, Any]) -> dict[str, Any]:
    reference_terms = _reference_terms(job_context)
    finalized = dict(item)
    if str(item.get("evidence_type") or "") == "project_entry":
        finalized = _trim_selected_project_entry(finalized, reference_terms, policy=policy)
    if str(item.get("evidence_type") or "") == "experience_entry":
        finalized = _trim_selected_experience_entry(finalized, reference_terms, policy=policy)
    return finalized


def _debug_candidate_sample(item: dict[str, Any]) -> dict[str, Any]:
    sample: dict[str, Any] = {
        "evidence_id": str(item.get("evidence_id") or ""),
        "evidence_type": str(item.get("evidence_type") or ""),
        "source_ref": str(item.get("source_ref") or ""),
        "name": str(item.get("name") or ""),
        "matched_channels": list(item.get("matched_channels") or []),
        "selection_reasons": list(item.get("selection_reasons") or []),
        "selection_score": round(float(item.get("selection_score") or 0.0), 6),
        "supported_requirement_ids": list(item.get("supported_requirement_ids") or []),
    }
    channel_subscores = dict(item.get("channel_subscores") or {})
    if channel_subscores:
        sample["channel_subscores"] = channel_subscores
    return {
        key: value
        for key, value in sample.items()
        if value not in ("", None, [], {})
    }


def _select_final_evidence(
    merged_pool: list[dict[str, Any]],
    *,
    top_k: int,
    job_context: dict[str, Any],
    policy: dict[str, Any],
) -> list[dict[str, Any]]:
    if top_k <= 0:
        return []

    selected: list[dict[str, Any]] = []
    covered_channel_scores = {channel: 0.0 for channel in RETRIEVAL_CHANNELS}
    covered_requirement_ids: set[str] = set()
    covered_verified_ids: set[str] = set()
    remaining = list(merged_pool)
    while remaining and len(selected) < top_k:
        ranked: list[tuple[int, int, float, float, str, int]] = []
        for index, item in enumerate(remaining):
            coverage_gain = _coverage_gain(
                item,
                covered_channel_scores,
                covered_requirement_ids,
                policy=policy,
            )
            new_requirement_count = len(_selection_requirement_ids(item) - covered_requirement_ids)
            new_verified_count = len(
                set(str(value) for value in list(item.get("supported_requirement_ids") or []))
                - covered_verified_ids
            )
            dynamic_score = (
                coverage_gain
                + (_base_selection_score(item, policy=policy) * float(policy.get("residual_score_factor", 0.0)))
            )
            ranked.append((
                new_verified_count if float(policy.get("requirement_gain_weight", 0.0)) > 0.0 else 0,
                new_requirement_count if float(policy.get("requirement_gain_weight", 0.0)) > 0.0 else 0,
                dynamic_score,
                coverage_gain,
                str(item.get("evidence_id") or ""),
                index,
            ))
        if not ranked:
            break
        _, _, best_score, best_coverage_gain, _, best_index = min(
            ranked,
            key=lambda value: (-value[0], -value[1], -value[2], -value[3], value[4]),
        )
        if best_coverage_gain <= 0.0:
            break
        chosen = dict(remaining.pop(best_index))
        channel_scores = dict(chosen.get("channel_scores") or {})
        for channel in RETRIEVAL_CHANNELS:
            covered_channel_scores[channel] = max(
                covered_channel_scores[channel],
                float(channel_scores.get(channel) or 0.0),
            )
        covered_requirement_ids.update(_selection_requirement_ids(chosen))
        covered_verified_ids.update(
            str(value) for value in list(chosen.get("supported_requirement_ids") or [])
        )
        chosen["selection_score"] = round(best_score, 6)
        chosen["selection_reasons"] = _selection_reasons(chosen)
        selected.append(_finalize_selected_item(chosen, job_context, policy=policy))
    return selected


def _recover_verified_supporters(
    selected: list[dict[str, Any]],
    merged_pool: list[dict[str, Any]],
    canonical_items: list[dict[str, Any]],
    descriptors: list[dict[str, Any]],
    *,
    top_k: int,
    job_context: dict[str, Any],
    policy: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[str]]:
    if (
        top_k <= 0
        or float(policy.get("requirement_gain_weight", 0.0)) <= 0.0
    ):
        return selected, []
    selected_ids = {str(item.get("evidence_id") or "") for item in selected}
    recovered_ids: list[str] = []
    requirement_ids = [_descriptor_requirement_ref(descriptor) for descriptor in descriptors]
    requirement_ids.extend(
        str(entity.get("source_requirement_id") or entity.get("requirement_instance_id") or entity.get("id") or "").strip()
        for entity in list(job_context.get("responsibility_entities") or [])
        if isinstance(entity, dict)
    )
    candidate_items = {
        str(item.get("evidence_id") or ""): item
        for item in [*canonical_items, *merged_pool]
        if str(item.get("evidence_id") or "")
    }
    for requirement_id in dict.fromkeys(value for value in requirement_ids if value):
        if any(requirement_id in list(item.get("supported_requirement_ids") or []) for item in selected):
            continue
        candidates = [
            item for item in candidate_items.values()
            if str(item.get("evidence_id") or "") not in selected_ids
            and requirement_id in list(item.get("supported_requirement_ids") or [])
        ]
        if not candidates:
            continue
        candidate = max(
            candidates,
            key=lambda item: (
                _base_selection_score(item, policy=policy),
                str(item.get("evidence_id") or ""),
            ),
        )
        recovered = _finalize_selected_item(dict(candidate), job_context, policy=policy)
        recovered["selection_reasons"] = list(dict.fromkeys([
            "verified_requirement_recovery",
            *_selection_reasons(recovered),
        ]))
        recovered["selection_score"] = round(_base_selection_score(candidate, policy=policy), 6)
        if len(selected) >= top_k:
            covered_before = set().union(*(
                set(str(value) for value in list(item.get("supported_requirement_ids") or []))
                for item in selected
            ))
            candidate_support = set(str(value) for value in list(recovered.get("supported_requirement_ids") or []))
            removable = [
                item
                for item in selected
                if covered_before <= (
                    set().union(*(
                        set(str(value) for value in list(other.get("supported_requirement_ids") or []))
                        for other in selected
                        if other is not item
                    ))
                    | candidate_support
                )
            ]
            if not removable:
                continue
            victim = min(
                removable,
                key=lambda item: (
                    float(item.get("selection_score") or 0.0),
                    str(item.get("evidence_id") or ""),
                ),
            )
            selected.remove(victim)
            selected_ids.remove(str(victim.get("evidence_id") or ""))
        selected.append(recovered)
        selected_ids.add(str(recovered.get("evidence_id") or ""))
        recovered_ids.append(str(recovered.get("evidence_id") or ""))
    return selected, recovered_ids


def _top_unselected_candidates(
    merged_pool: list[dict[str, Any]],
    selected_evidence: list[dict[str, Any]],
    *,
    limit: int = 3,
    policy: dict[str, Any],
) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    selected_ids = {
        str(item.get("evidence_id") or "")
        for item in selected_evidence
        if str(item.get("evidence_id") or "")
    }
    unselected = [
        item for item in merged_pool
        if str(item.get("evidence_id") or "") not in selected_ids
    ]
    ranked_unselected = sorted(
        unselected,
        key=lambda item: (
            -float(item.get("selection_score") or _base_selection_score(item, policy=policy)),
            -len(list(item.get("matched_channels") or [])),
            str(item.get("evidence_id") or ""),
        ),
    )
    return [_debug_candidate_sample(item) for item in ranked_unselected[:limit]]


@dataclass
class _EvidenceSelectionEngine:
    job_context: dict[str, Any]
    policy: dict[str, Any]
    top_k: int

    def run(
        self,
        channel_pools: dict[str, list[dict[str, Any]]],
        *,
        canonical_items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        merged_pool = _merge_channel_pools(channel_pools)
        selected_evidence = _select_final_evidence(
            merged_pool,
            top_k=self.top_k,
            job_context=self.job_context,
            policy=self.policy,
        )
        selected_evidence, recovered_ids = _recover_verified_supporters(
            selected_evidence,
            merged_pool,
            canonical_items,
            list(self.job_context.get("requirement_descriptors") or []),
            top_k=self.top_k,
            job_context=self.job_context,
            policy=self.policy,
        )
        unselected_top_candidates = _top_unselected_candidates(
            merged_pool,
            selected_evidence,
            policy=self.policy,
        )
        return {
            "merged_pool": merged_pool,
            "selected_evidence": selected_evidence,
            "recovered_evidence_ids": recovered_ids,
            "unselected_top_candidates": unselected_top_candidates,
        }


def _build_retrieve_evidence_bundle_payload(
    *,
    channel_pools: dict[str, list[dict[str, Any]]],
    semantic_settings: dict[str, Any],
    semantic_alignment: dict[str, Any],
    selection_policy: dict[str, Any],
    selected_evidence: list[dict[str, Any]],
    canonical_items: list[dict[str, Any]],
    merged_pool: list[dict[str, Any]],
    unselected_top_candidates: list[dict[str, Any]],
    source_profile_schema_version: str,
    projection_fingerprint: str,
    responsibility_support: dict[str, dict[str, list[str]]] | None = None,
    recovered_evidence_ids: list[str] | None = None,
    include_diagnostics: bool = False,
) -> dict[str, Any]:
    required_skill_lexical_weight, required_skill_semantic_weight = _effective_channel_weights(
        semantic_settings,
        lexical_weight_key="required_skill_lexical_weight",
        semantic_weight_key="required_skill_semantic_weight",
    )
    role_lexical_weight, role_semantic_weight = _effective_channel_weights(
        semantic_settings,
        lexical_weight_key="role_lexical_weight",
        semantic_weight_key="role_semantic_weight",
    )
    responsibility_lexical_weight, responsibility_semantic_weight = _effective_channel_weights(
        semantic_settings,
        lexical_weight_key="responsibility_lexical_weight",
        semantic_weight_key="responsibility_semantic_weight",
    )
    domain_lexical_weight, domain_semantic_weight = _effective_channel_weights(
        semantic_settings,
        lexical_weight_key="domain_lexical_weight",
        semantic_weight_key="domain_semantic_weight",
    )
    canonical_requirement_support = _requirement_support_map(canonical_items, "canonical_requirement_ids")
    pool_requirement_support = _requirement_support_map(merged_pool)
    selected_requirement_support = _requirement_support_map(selected_evidence)
    canonical_qualified_support = _requirement_support_map(canonical_items)
    pool_qualified_support = _requirement_support_map(merged_pool)
    selected_qualified_support = _requirement_support_map(selected_evidence)
    responsibility_canonical = dict((responsibility_support or {}).get("canonical") or {})
    responsibility_pool = dict((responsibility_support or {}).get("pool") or {})
    responsibility_selected = dict((responsibility_support or {}).get("selected") or {})

    def _pair_ids(mapping: dict[str, list[str]]) -> list[str]:
        return sorted(
            f"{requirement_id}::{evidence_id}"
            for requirement_id, evidence_ids in mapping.items()
            for evidence_id in evidence_ids
            if requirement_id and evidence_id
        )

    canonical_count = sum(
        bool(str(item.get("evidence_id") or "")) for item in canonical_items
    )
    candidate_count = sum(
        bool(str(item.get("evidence_id") or "")) for item in merged_pool
    )
    requirement_ids = set(
        set((responsibility_support or {}).get("requirement_ids") or [])
        | set(responsibility_canonical)
        | set(responsibility_pool)
        | set(responsibility_selected)
    )

    def _pair_count(mapping: dict[str, list[str]]) -> int:
        return sum(
            1
            for requirement_id, evidence_ids in mapping.items()
            if requirement_id
            for evidence_id in evidence_ids
            if evidence_id
        )

    stage_traces = {
        "schema_version": "fitcv.evidence_stage_trace.v1",
        "counts": {
            "canonical_pool": len(requirement_ids) * canonical_count,
            "candidate_retrieval": len(requirement_ids) * candidate_count,
            "verification": _pair_count(responsibility_pool),
            "qualification": _pair_count(pool_qualified_support),
            "selection": _pair_count(selected_qualified_support),
            "assignment": _pair_count(responsibility_selected),
        },
    }
    if include_diagnostics:
        canonical_ids = sorted(
            str(item.get("evidence_id") or "")
            for item in canonical_items
            if str(item.get("evidence_id") or "")
        )
        candidate_ids = sorted(
            str(item.get("evidence_id") or "")
            for item in merged_pool
            if str(item.get("evidence_id") or "")
        )
        ordered_requirement_ids = sorted(requirement_ids)
        canonical_pairs = sorted(
            f"{requirement_id}::{evidence_id}"
            for requirement_id in ordered_requirement_ids
            for evidence_id in canonical_ids
        )
        candidate_pairs = sorted(
            f"{requirement_id}::{evidence_id}"
            for requirement_id in ordered_requirement_ids
            for evidence_id in candidate_ids
        )
        verification_pairs = _pair_ids(responsibility_pool)
        qualification_pairs = _pair_ids(pool_qualified_support)
        selection_pairs = _pair_ids(selected_qualified_support)
        assignment_pairs = _pair_ids(responsibility_selected)
        stage_traces.update({
            "canonical_pool": canonical_pairs,
            "candidate_retrieval": candidate_pairs,
            "verification": verification_pairs,
            "qualification": qualification_pairs,
            "selection": selection_pairs,
            "assignment": assignment_pairs,
        })
    return {
        "source_profile_schema_version": source_profile_schema_version,
        "projection_schema_version": EVIDENCE_PROJECTION_SCHEMA_VERSION,
        "projection_fingerprint": projection_fingerprint,
        "selected_evidence": selected_evidence,
        "selected_evidence_ids": [str(item.get("evidence_id") or "") for item in selected_evidence],
        "canonical_evidence_ids": [str(item.get("evidence_id") or "") for item in canonical_items],
        "retrieved_evidence_ids": [str(item.get("evidence_id") or "") for item in merged_pool],
        # Coverage assessment must see the retrieved pool; compact selection is separate.
        "assessment_candidates": [dict(item) for item in merged_pool],
        "channel_counts": {
            channel: len(channel_pools.get(channel, []))
            for channel in RETRIEVAL_CHANNELS
        },
        "effective_channel_pool_size": int(semantic_settings["channel_pool_size"]),
        "merged_pool_size": sum(len(pool) for pool in channel_pools.values()),
        "deduped_pool_size": len(merged_pool),
        "selected_evidence_count": len(selected_evidence),
        "recovered_evidence_ids": list(recovered_evidence_ids or []),
        "unselected_top_candidates": unselected_top_candidates,
        "stage_traces": stage_traces,
        "requirement_support": {
            "canonical": canonical_requirement_support,
            "pool": pool_requirement_support,
            "selected": selected_requirement_support,
            "qualified": {
                "canonical": canonical_qualified_support,
                "pool": pool_qualified_support,
                "selected": selected_qualified_support,
            },
            "responsibility": dict(responsibility_support or {}),
        },
        "hybrid_alignment": {
            "required_skill_support": {
                "lexical_weight": round(required_skill_lexical_weight, 6),
                "semantic_weight": round(required_skill_semantic_weight, 6),
            },
            "role_alignment": {
                "lexical_weight": round(role_lexical_weight, 6),
                "semantic_weight": round(role_semantic_weight, 6),
            },
            "responsibility": {
                "lexical_weight": round(responsibility_lexical_weight, 6),
                "semantic_weight": round(responsibility_semantic_weight, 6),
            },
            "domain": {
                "lexical_weight": round(domain_lexical_weight, 6),
                "semantic_weight": round(domain_semantic_weight, 6),
            },
        },
        "semantic_alignment": semantic_alignment,
        "selection_policy": selection_policy,
    }


def _shortlist_assessment_candidates(
    merged_pool: list[dict[str, Any]], canonical_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Retain every attested finding regardless of the retrieval pool cap."""
    merged_ids = {str(item.get("evidence_id") or "") for item in merged_pool}
    candidates = [dict(item) for item in merged_pool]
    for item in canonical_items:
        evidence_id = str(item.get("evidence_id") or "")
        if not evidence_id or evidence_id in merged_ids:
            continue
        assessments = {
            key: value for key, value in (item.get("requirement_assessments") or {}).items()
            if isinstance(value, Mapping) and (
                value.get("qualified_support") or value.get("canonical_match")
                or value.get("attributable_support") or value.get("partial_capability")
                or value.get("qualifier_status") == "contradicted"
                or (value.get("reviewed") is True and (
                    value.get("no_support") is True
                    or value.get("qualifier_status") in {"unsupported", "no_support", "absent"}
                ))
            )
        }
        if assessments or item.get("responsibility_requirement_ids"):
            # Items outside the relevance pool contribute only real findings;
            # an unrelated descriptor is not new relevance evidence.
            candidates.append({**item, "requirement_assessments": assessments})
    return candidates


def retrieve_evidence_bundle(
    profile: dict[str, Any],
    job_context: dict[str, Any] | list[str],
    top_k: int,
    *,
    config: dict[str, Any] | None = None,
    evidence_projection: dict[str, Any] | None = None,
    runtime_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Retrieve evidence via separate channels, then merge/dedupe/select."""
    started_at = time.perf_counter()
    coerced_job_context = _coerce_job_context(job_context)
    coerced_job_context["config"] = config
    coerced_job_context["requirement_descriptors"] = build_required_skill_descriptors(
        dict(job_context) if isinstance(job_context, dict) else {"required_skills": list(job_context)},
        config,
    )
    shortlist_proof = isinstance(job_context, dict) and bool((config or {}).get("_shortlist_assessment"))
    resolved_projection = evidence_projection or build_evidence_projection(profile)
    base_items = copy.deepcopy(list(resolved_projection.get("items") or []))
    source_profile_schema_version = str(profile.get("schema_version") or "candidate-profile.v1")
    projection_fingerprint = str(resolved_projection.get("fingerprint") or "")
    _annotate_requirement_support(
        base_items,
        list(coerced_job_context.get("requirement_descriptors") or []),
        config,
    )
    responsibility_entities = list(coerced_job_context.get("responsibility_entities") or [])
    if shortlist_proof:
        # Shortlist coverage is keyed by the exact occurrence contract, not the
        # often-absent enrichment responsibility entity list. This covers plain
        # strings and explicit duty occurrences without changing stored jobs.
        identity = str(job_context.get("canonical_job_identity") or job_context.get("job_url") or job_context.get("source_job_id") or "").strip()
        responsibility_entities = [
            {"id": duty.occurrence_id, "text": duty.source_wording}
            for duty in build_requirement_occurrences(job_context, job_identity=identity)
            if duty.category == "duties" and not duty.child_occurrence_ids and not duty.qualifiers
        ]
        coerced_job_context["responsibility_entities"] = responsibility_entities
    canonical_responsibility_support = _annotate_responsibility_support(
        base_items,
        responsibility_entities,
        config,
    )
    canonical_items = base_items if shortlist_proof else copy.deepcopy(base_items)
    selection_policy = _cv_analysis_policy_settings(config)
    semantic_settings = _semantic_alignment_settings(config)
    semantic_requested = bool(semantic_settings["enabled"])
    semantic_disabled_reason = None
    if shortlist_proof:
        # Stage 5 measures attested proof, not similarity. Lexical relevance
        # keeps its bounded context pool; configured embeddings remain active
        # in downstream CV retrieval and are not changed in the user's config.
        semantic_settings["enabled"] = False
        if semantic_requested:
            semantic_disabled_reason = SHORTLIST_SEMANTIC_DEFERRED_REASON
    elif semantic_requested and get_embedding_backend(config or {}) not in SEMANTIC_EMBEDDING_BACKENDS:
        semantic_settings["enabled"] = False
        semantic_disabled_reason = "non_semantic_embedding_backend"
    run_state = runtime_state if runtime_state is not None else _semantic_runtime_state()
    runtime_state = _semantic_job_runtime_state(run_state)
    if semantic_settings["enabled"] and config is not None:
        contract = build_embedding_contract_fingerprint(config, configured_model=str(semantic_settings["model"]))
        runtime_state["_embedding_request_scope"] = (
            contract["fingerprint"], bool(config.get("_embedding_instruction_applied")),
        )
        runtime_state["_embedding_requests"] = run_state.setdefault("_prepared_embedding_requests", OrderedDict())
    runtime_state["_embedding_norms"] = OrderedDict()
    runtime_state["_semantic_query_vectors"] = OrderedDict()
    runtime_state["_semantic_candidate_vectors"] = OrderedDict()

    def _build_channel_pools() -> dict[str, list[dict[str, Any]]]:
        return {
            channel: _select_channel_candidates(
                items=base_items,
                channel=channel,
                job_context=coerced_job_context,
                pool_size=int(semantic_settings["channel_pool_size"]),
                config=config,
                semantic_settings=semantic_settings,
                runtime_state=runtime_state,
            )
            for channel in RETRIEVAL_CHANNELS
        }

    channel_pools = _build_channel_pools()
    if runtime_state.get("semantic_unavailable_channels"):
        for channel in sorted(runtime_state["semantic_unavailable_channels"]):
            channel_pools[channel] = _select_channel_candidates(
                items=base_items,
                channel=channel,
                job_context=coerced_job_context,
                pool_size=int(semantic_settings["channel_pool_size"]),
                config=config,
                semantic_settings=semantic_settings,
                runtime_state=runtime_state,
                force_lexical=True,
            )
    if resolve_experience_evidence_mode(config) == "loose":
        loose_candidates = [
            {
                **item,
                "channel": REQUIRED_SKILL_SUPPORT_CHANNEL,
                "channel_score": 1.0,
                "channel_subscore": {"loose_capability_support": 1.0},
                "channel_rationale": ["loose_capability_support"],
            }
            for item in base_items
            if item.get("canonical_requirement_ids")
            and any(
                experience_requirement_policy(
                    str(descriptor.get("requirement") or ""),
                    descriptor,
                )["experience_shaped"]
                for descriptor in list(coerced_job_context.get("requirement_descriptors") or [])
                if _descriptor_requirement_ref(descriptor)
                in set(str(value) for value in list(item.get("canonical_requirement_ids") or []))
            )
        ]
        if loose_candidates:
            channel_pools[REQUIRED_SKILL_SUPPORT_CHANNEL] = sorted(
                [*channel_pools.get(REQUIRED_SKILL_SUPPORT_CHANNEL, []), *loose_candidates],
                key=lambda item: (
                    -float(item.get("channel_score") or 0.0),
                    str(item.get("evidence_id") or ""),
                ),
            )[: int(semantic_settings["channel_pool_size"])]
    # Reserve one scoped evidence candidate per entity. Contextual assignments
    # use a separate channel and never outrank verified support reservations.
    seen_requirement_candidate_ids: set[str] = set()
    covered_requirement_ids: set[str] = set()
    reservation_channels = [("requirement_support", "responsibility_requirement_ids", "verified_requirement")]
    if not shortlist_proof:
        reservation_channels.append(("responsibility_context", "contextual_requirement_ids", "contextual_requirement"))
    for channel, field, reason in reservation_channels:
        candidates: list[dict[str, Any]] = []
        for entity in responsibility_entities:
            requirement_id = str(
                entity.get("source_requirement_id")
                or entity.get("requirement_instance_id")
                or entity.get("id")
                or ""
            ).strip()
            if not requirement_id or requirement_id in covered_requirement_ids:
                continue
            candidate = next((item for item in base_items if requirement_id in item.get(field, [])), None)
            evidence_id = str((candidate or {}).get("evidence_id") or "")
            if candidate is None or not evidence_id:
                continue
            covered_requirement_ids.add(requirement_id)
            if evidence_id in seen_requirement_candidate_ids:
                continue
            reserved = dict(candidate)
            reserved["channel"] = channel
            reserved["channel_score"] = 1.0
            reserved["channel_subscore"] = {reason: 1.0}
            reserved["channel_rationale"] = [requirement_id]
            candidates.append(reserved)
            seen_requirement_candidate_ids.add(evidence_id)
        if candidates:
            channel_pools[channel] = candidates
    if shortlist_proof:
        # Selection, proof recovery into a CV word budget, and responsibility
        # reassessment of the selected subset are downstream concerns. For the
        # shortlist keep the exact annotation and bounded lexical context.
        merged_pool = _merge_channel_pools(channel_pools)
        return {
            "assessment_candidates": _shortlist_assessment_candidates(merged_pool, canonical_items),
            "requirement_support": {"responsibility": {"canonical": canonical_responsibility_support}},
            "semantic_alignment": {
                "execution_mode": SHORTLIST_PROOF_RETRIEVAL_MODE,
                "requested_enabled": semantic_requested,
                "enabled": False,
                "disabled_reason": semantic_disabled_reason,
                "refreshable_degradation": False,
                "lexical_fallback_channels": [],
                "embedding_counts": _semantic_embedding_counts(runtime_state),
                "embedding_backend": (
                    build_embedding_backend_metadata(config or {}, configured_model=str(semantic_settings["model"]))
                    if semantic_requested else {"backend_id": "disabled", "configured_model": str(semantic_settings["model"])}
                ),
            },
        }
    selection_engine = _EvidenceSelectionEngine(
        job_context=coerced_job_context,
        policy=selection_policy,
        top_k=top_k,
    )
    selection_result = selection_engine.run(channel_pools, canonical_items=canonical_items)
    merged_pool = list(selection_result["merged_pool"])
    selected_evidence = list(selection_result["selected_evidence"])
    pool_support, pool_context = _responsibility_support_maps(
        merged_pool, responsibility_entities, config, include_context=True,
    )
    selected_support, selected_context = _responsibility_support_maps(
        selected_evidence, responsibility_entities, config, include_context=True,
    )
    responsibility_support = {
        "canonical": canonical_responsibility_support,
        "pool": pool_support,
        "selected": selected_support,
        "requirement_ids": sorted(
            str(entity.get("source_requirement_id") or entity.get("requirement_instance_id") or entity.get("id") or "").strip()
            for entity in responsibility_entities
            if isinstance(entity, dict)
            and str(entity.get("source_requirement_id") or entity.get("requirement_instance_id") or entity.get("id") or "").strip()
        ),
    }
    unavailable_channels = set(runtime_state.get("semantic_unavailable_channels") or [])
    successful_channels = {
        str(channel)
        for channel in (runtime_state.get("semantic_successful_channels") or set())
        if str(channel) in RETRIEVAL_CHANNELS
    }
    effective_semantic_channels = successful_channels - unavailable_channels
    effective_semantic_enabled = bool(semantic_settings["enabled"] and effective_semantic_channels)
    semantic_alignment = {
        "enabled": effective_semantic_enabled,
        "requested_enabled": semantic_requested,
        "disabled_reason": semantic_disabled_reason
        or ("embedding_backend_unavailable" if _semantic_backend_failed(runtime_state) and not effective_semantic_enabled else None)
        or ("no_semantic_comparisons_available" if semantic_requested and not effective_semantic_enabled else None),
        "refreshable_degradation": bool(runtime_state.get("semantic_refreshable_failure")),
        **({"embedding_failure_reason": runtime_state["semantic_backend_failure_reason"]}
           if unavailable_channels and runtime_state.get("semantic_backend_failure_reason") else {}),
        "semantic_methods": _semantic_methods(
            effective_semantic_enabled,
            unavailable_channels,
            effective_semantic_channels=effective_semantic_channels,
        ),
        "reuse_state": _semantic_reuse_state(runtime_state),
        "embedding_counts": _semantic_embedding_counts(runtime_state),
        "match_provenance": [
            {
                "evidence_id": match.get("evidence_id"),
                "comparison_id": match.get("comparison_id"),
                "requirement_ids": list(match.get("requirement_ids") or []),
                "similarity": match.get("similarity"),
            }
            for match in list(runtime_state.get("semantic_matches") or [])[-100:]
        ],
        "item_rejection_count": int(runtime_state.get("semantic_item_rejection_count") or 0),
        "input_rejection_count": int(runtime_state.get("semantic_input_rejection_count") or 0),
        "input_diagnostics": list(runtime_state.get("semantic_input_diagnostics") or [])[-20:],
        "lexical_fallback_channels": sorted(runtime_state.get("semantic_unavailable_channels") or []),
        "embedding_backend": dict(
            runtime_state.get("semantic_backend_metadata")
            or (
                build_embedding_backend_metadata(
                    config or {},
                    configured_model=str(semantic_settings["model"]),
                )
                if semantic_requested
                else {
                    "backend_id": "disabled",
                    "configured_model": str(semantic_settings["model"]),
                    "dimension": None,
                    "contract_fingerprint": None,
                }
            )
        ),
    }
    for item in selected_evidence:
        item["semantic_alignment"] = dict(semantic_alignment)
    merged_ids = {str(item.get("evidence_id") or "") for item in merged_pool}
    verified_support_candidates = [
        dict(item)
        for item in canonical_items
        if str(item.get("evidence_id") or "") not in merged_ids
        and (
            item.get("supported_requirement_ids")
            or item.get("responsibility_requirement_ids")
        )
    ]
    assessment_candidates = [
        *(dict(item) for item in merged_pool),
        *verified_support_candidates,
    ]
    payload = _build_retrieve_evidence_bundle_payload(
        channel_pools=channel_pools,
        semantic_settings=semantic_settings,
        semantic_alignment=semantic_alignment,
        selection_policy=selection_policy,
        selected_evidence=selected_evidence,
        canonical_items=canonical_items,
        merged_pool=merged_pool,
        unselected_top_candidates=list(selection_result["unselected_top_candidates"]),
        source_profile_schema_version=source_profile_schema_version,
        projection_fingerprint=projection_fingerprint,
        responsibility_support=responsibility_support,
        recovered_evidence_ids=list(selection_result.get("recovered_evidence_ids") or []),
        include_diagnostics=bool(
            ((config or {}).get("cv_analysis") or {}).get("diagnostics", {}).get("full_stage_traces", False)
        ),
    )
    payload["assessment_candidates"] = assessment_candidates
    payload["responsibility_context"] = {
        "canonical": _requirement_support_map(canonical_items, "contextual_requirement_ids"),
        "pool": pool_context,
        "selected": selected_context,
    }
    def _pair_count(mapping: dict[str, list[str]]) -> int:
        return sum(len(list(values or [])) for values in mapping.values())

    payload["runtime_telemetry"] = {
        "schema_version": "fitcv.evidence_runtime_telemetry.v1",
        "retrieval_latency_ms": round((time.perf_counter() - started_at) * 1000, 3),
        "counts": {
            "canonical": len(canonical_items),
            "candidate": len(merged_pool),
            "verified": _pair_count(dict(responsibility_support.get("pool") or {})),
            "selected": len(selected_evidence),
            "assigned": _pair_count(dict(responsibility_support.get("selected") or {})),
            "uncovered": sum(
                1
                for requirement_id in list(responsibility_support.get("requirement_ids") or [])
                if not (responsibility_support.get("selected") or {}).get(requirement_id)
            ),
        },
        "embedding_counts": dict(semantic_alignment.get("embedding_counts") or {}),
    }
    return payload


def retrieve_evidence(
    profile: dict[str, Any],
    job_context: dict[str, Any] | list[str] | None = None,
    top_k: int = 0,
    *,
    jd_skills: list[str] | None = None,
    evidence_projection: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Compatibility wrapper that returns the selected evidence list only."""
    if jd_skills is not None or isinstance(job_context, list) or job_context is None:
        resolved_skills = list(jd_skills or job_context or [])
        return _retrieve_evidence_legacy(profile, resolved_skills, top_k)

    resolved_context: dict[str, Any] | list[str]
    resolved_context = job_context
    return list(
        retrieve_evidence_bundle(
            profile,
            resolved_context,
            top_k,
            evidence_projection=evidence_projection,
        ).get("selected_evidence")
        or []
    )


def _local_sqlite_path() -> str:
    from fitcv.persistence import get_local_sqlite_path

    return get_local_sqlite_path()



def _ensure_local_evidence_selections_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS evidence_selections (
            job_url TEXT NOT NULL,
            evidence_id TEXT NOT NULL,
            evidence_type TEXT NOT NULL,
            name TEXT NOT NULL,
            skills_json TEXT NOT NULL,
            business_value TEXT NOT NULL,
            score REAL NOT NULL,
            source_ref TEXT NOT NULL,
            selected_at TEXT NOT NULL,
            PRIMARY KEY (job_url, evidence_id)
        )
        """
    )
    conn.commit()



@dataclass(frozen=True)
class EvidenceSelectionRecord:
    job_url: str
    evidence_id: str
    evidence_type: str
    name: str
    skills: list[str]
    business_value: str
    score: float
    source_ref: str
    selected_at: str


def _normalize_evidence_selection_records(
    job_url: str,
    evidence: list[dict[str, Any]],
    *,
    selected_at: str,
) -> list[EvidenceSelectionRecord]:
    return [
        EvidenceSelectionRecord(
            job_url=str(job_url),
            evidence_id=str(item["evidence_id"]),
            evidence_type=str(item["evidence_type"]),
            name=str(item["name"]),
            skills=list(item.get("skills") or []),
            business_value=str(item.get("business_value") or ""),
            score=float(item.get("selection_score") or item.get("score") or 0.0),
            source_ref=str(item["source_ref"]),
            selected_at=selected_at,
        )
        for item in evidence
    ]


def _record_to_sqlite_params(record: EvidenceSelectionRecord) -> tuple[str, str, str, str, str, str, float, str, str]:
    return (
        record.job_url,
        record.evidence_id,
        record.evidence_type,
        record.name,
        json.dumps(record.skills, ensure_ascii=False),
        record.business_value,
        record.score,
        record.source_ref,
        record.selected_at,
    )



def _persist_selection_sqlite(records: list[EvidenceSelectionRecord]) -> None:
    db_path = Path(_local_sqlite_path())
    db_path.parent.mkdir(parents=True, exist_ok=True)
    from fitcv.persistence import sqlite_connection

    with sqlite_connection(db_path) as conn:
        _ensure_local_evidence_selections_table(conn)
        conn.executemany(
            """
            INSERT INTO evidence_selections(
                job_url,
                evidence_id,
                evidence_type,
                name,
                skills_json,
                business_value,
                score,
                source_ref,
                selected_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_url, evidence_id) DO UPDATE SET
                evidence_type = excluded.evidence_type,
                name = excluded.name,
                skills_json = excluded.skills_json,
                business_value = excluded.business_value,
                score = excluded.score,
                source_ref = excluded.source_ref,
                selected_at = excluded.selected_at
            """,
            [_record_to_sqlite_params(record) for record in records],
        )
        conn.commit()

def store_evidence_selection(
    job_url: str,
    evidence: list[dict[str, Any]],
    config: dict[str, Any],
) -> None:
    """Insert evidence selection rows into local sqlite store."""
    if not evidence:
        return

    now = datetime.now(tz=timezone.utc).isoformat()
    records = _normalize_evidence_selection_records(
        job_url,
        evidence,
        selected_at=now,
    )
    _persist_selection_sqlite(records)
