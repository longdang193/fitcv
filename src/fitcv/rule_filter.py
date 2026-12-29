"""@meta
name: rule_filter
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.location-language-eligibility
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.rule_filter.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""


import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from datetime import datetime, timezone
from typing import Any, Mapping

from fitcv.contracts import is_suppressed_mandatory_alias, suppressed_mandatory_clause_aliases
from fitcv.fit_factors import (
    CandidateFitContext,
    build_candidate_fit_context,
    compile_fit_factor_evaluator,
)
from fitcv.normalize import parse_applications_count, parse_applications_count_lower_bound
from fitcv.semantic_snapshot import compile_semantic_policy, resolve_semantic_value
from fitcv.screening_prerequisites import assess_objective_prerequisites


logger = logging.getLogger(__name__)

RULE_FILTER_SIGNALS: tuple[dict[str, Any], ...] = (
    {"code": "seniority_mismatch", "label": "Seniority mismatch", "default_selected": True},
    {"code": "missing_fit_context", "label": "Missing fit context", "default_selected": True},
    {"code": "location_type_excluded", "label": "Location type excluded", "default_selected": True},
    {"code": "contract_type_excluded", "label": "Contract type excluded", "default_selected": True},
    {"code": "experience_level_excluded", "label": "Experience level excluded", "default_selected": True},
    {"code": "must_have_skill_missing", "label": "Missing must-have skills", "default_selected": False},
    {"code": "domain_not_preferred", "label": "Domain not preferred", "default_selected": False},
    {"code": "title_not_included", "label": "Title does not match inclusion keywords", "default_selected": False},
    {"code": "title_excluded", "label": "Title matches exclusion keywords", "default_selected": False},
)

RULE_FILTER_SIGNAL_LABELS: dict[str, str] = {
    str(item["code"]): str(item["label"]) for item in RULE_FILTER_SIGNALS
}
DEFAULT_SELECTED_RULE_FILTERS: list[str] = [
    str(item["code"]) for item in RULE_FILTER_SIGNALS if bool(item["default_selected"])
]
KNOWN_RULE_FILTER_SIGNAL_CODES: set[str] = set(RULE_FILTER_SIGNAL_LABELS)
SHORTLIST_ELIGIBILITY_POLICY_VERSION = "shortlist_eligibility_matrix_v1"
SHORTLIST_SOFT_FILTER_REASONS = frozenset(
    {"missing_fit_context", "must_have_skill_missing", "domain_not_preferred"}
)


def shortlist_filter_disposition(reasons: list[str] | tuple[str, ...] | set[str]) -> str:
    """Classify rule-filter reasons for requirement-aware evaluation pooling."""
    normalized = {str(reason).strip() for reason in reasons if str(reason).strip()}
    if normalized and normalized.issubset(SHORTLIST_SOFT_FILTER_REASONS):
        return "soft_exclusion"
    return "hard_exclusion"


# ── built-in fallbacks (used when config is not passed) ───────────────────────
# Kept here so unit tests that don't inject config still pass.

_FALLBACK_SENIORITY_LADDER: list[str] = [
    "intern", "entry", "associate", "mid", "senior", "lead", "manager", "director",
]

_FALLBACK_SENIORITY_ALIASES: dict[str, str] = {
    "junior": "entry", "jr": "entry", "sr": "senior",
    "staff": "lead", "principal": "lead", "vp": "director", "vice president": "director",
}

_FALLBACK_SKILL_SYNONYMS: dict[str, str] = {
    "gcp": "google cloud", "google cloud platform": "google cloud",
    "ga4": "google analytics", "google analytics (ga4)": "google analytics",
    "bigquery": "google bigquery", "big query": "google bigquery",
    "k8s": "kubernetes", "aws": "amazon web services", "azure": "microsoft azure",
    "ml": "machine learning", "bigquery ml": "machine learning", "nlp": "natural language processing",
    "gemini": "genai", "vertex ai": "genai",
    "llm": "genai", "llms": "genai", "large language models": "genai",
    "rag": "genai", "prompt engineering": "genai", "vector databases": "genai",
    "postgres": "postgresql", "pg": "postgresql",
    "powerbi": "power bi", "github": "git", "git / github": "git",
}


# ── config helpers ────────────────────────────────────────────────────────────


def _normalized_string_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip().lower() for item in value if str(item).strip()]
    return []


def normalize_title_keywords(values: Any) -> list[str]:
    """Return ordered, case-folded title expressions without empty duplicates."""
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values if isinstance(values, (list, tuple)) else ():
        expression = " ".join(str(value or "").split()).casefold()
        if expression and expression not in seen:
            seen.add(expression)
            normalized.append(expression)
    return normalized


@lru_cache(maxsize=256)
def _title_keyword_pattern(keyword: str) -> re.Pattern[str]:
    escaped = re.escape(keyword).replace(r"\ ", r"\s+")
    return re.compile(rf"(?<!\w){escaped}(?!\w)", re.IGNORECASE)


@dataclass(frozen=True)
class _TitleExpression:
    operator: str
    value: str | tuple["_TitleExpression", "_TitleExpression"]


def _title_operator_at(expression: str, index: int, operator: str) -> bool:
    end = index + len(operator)
    if expression[index:end].casefold() != operator.casefold():
        return False
    before = expression[index - 1] if index else ""
    after = expression[end] if end < len(expression) else ""
    return (
        (not before or not (before.isalnum() or before == "_"))
        and (not after or not (after.isalnum() or after == "_"))
    )


def _tokenize_title_expression(expression: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    buffer: list[str] = []

    def flush_buffer() -> None:
        value = " ".join("".join(buffer).split()).casefold()
        buffer.clear()
        if value:
            tokens.append(("term", value))

    index = 0
    while index < len(expression):
        character = expression[index]
        if character == '"':
            flush_buffer()
            index += 1
            quoted: list[str] = []
            while index < len(expression):
                if expression[index] == "\\" and index + 1 < len(expression):
                    quoted.append(expression[index + 1])
                    index += 2
                    continue
                if expression[index] == '"':
                    index += 1
                    break
                quoted.append(expression[index])
                index += 1
            value = " ".join("".join(quoted).split()).casefold()
            if value:
                tokens.append(("term", value))
            continue
        if character == ",":
            flush_buffer()
            tokens.append(("or", "OR"))
            index += 1
            continue
        if character == "(":
            flush_buffer()
            tokens.append(("left_paren", character))
            index += 1
            continue
        if character == ")":
            flush_buffer()
            tokens.append(("right_paren", character))
            index += 1
            continue
        if _title_operator_at(expression, index, "AND"):
            flush_buffer()
            tokens.append(("and", "AND"))
            index += 3
            continue
        if _title_operator_at(expression, index, "OR"):
            flush_buffer()
            tokens.append(("or", "OR"))
            index += 2
            continue
        buffer.append(character)
        index += 1
    flush_buffer()
    return tokens


class _TitleExpressionParser:
    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self._tokens = tokens
        self._position = 0

    def parse(self) -> _TitleExpression | None:
        if not self._tokens:
            return None
        expression = self._parse_or()
        if expression is None or self._position != len(self._tokens):
            return None
        return expression

    def _parse_or(self) -> _TitleExpression | None:
        expression = self._parse_and()
        while expression is not None and self._peek_kind() == "or":
            self._position += 1
            right = self._parse_and()
            if right is None:
                return None
            expression = _TitleExpression("or", (expression, right))
        return expression

    def _parse_and(self) -> _TitleExpression | None:
        expression = self._parse_primary()
        while expression is not None and self._peek_kind() == "and":
            self._position += 1
            right = self._parse_primary()
            if right is None:
                return None
            expression = _TitleExpression("and", (expression, right))
        return expression

    def _parse_primary(self) -> _TitleExpression | None:
        kind, value = self._peek()
        if kind == "term":
            self._position += 1
            return _TitleExpression("term", value)
        if kind != "left_paren":
            return None
        self._position += 1
        expression = self._parse_or()
        if expression is None or self._peek_kind() != "right_paren":
            return None
        self._position += 1
        return expression

    def _peek(self) -> tuple[str, str]:
        if self._position >= len(self._tokens):
            return ("end", "")
        return self._tokens[self._position]

    def _peek_kind(self) -> str:
        return self._peek()[0]


@lru_cache(maxsize=256)
def _parse_title_expression(expression: str) -> _TitleExpression | None:
    return _TitleExpressionParser(_tokenize_title_expression(expression)).parse()


def _evaluate_title_expression(
    expression: _TitleExpression,
    title_text: str,
) -> tuple[bool, str | None]:
    if expression.operator == "term":
        keyword = str(expression.value)
        matched = _title_keyword_pattern(keyword).search(title_text) is not None
        return matched, keyword if matched else None

    left, right = expression.value
    left_passed, left_match = _evaluate_title_expression(left, title_text)
    if expression.operator == "and":
        if not left_passed:
            return False, None
        right_passed, right_match = _evaluate_title_expression(right, title_text)
        return right_passed, left_match or right_match if right_passed else None
    if left_passed:
        return True, left_match
    return _evaluate_title_expression(right, title_text)


def evaluate_title_filter(
    title: Any,
    *,
    include_keywords: Any = None,
    exclude_keywords: Any = None,
) -> dict[str, Any]:
    """Evaluate title expressions with quoted phrases and AND/OR operators."""
    title_text = " ".join(str(title or "").split())
    includes = normalize_title_keywords(include_keywords)
    excludes = normalize_title_keywords(exclude_keywords)
    matched_exclusion: tuple[str, str | None] | None = None
    for expression_text in excludes:
        expression = _parse_title_expression(expression_text)
        if expression is None:
            continue
        passed, matched = _evaluate_title_expression(expression, title_text)
        if passed:
            matched_exclusion = (expression_text, matched)
            break
    if matched_exclusion:
        return {
            "passed": False,
            "reason_code": "title_excluded",
            "matched_keyword": matched_exclusion[1] or matched_exclusion[0],
            "title": title_text,
        }
    if includes:
        matched_inclusion: tuple[str, str | None] | None = None
        for expression_text in includes:
            expression = _parse_title_expression(expression_text)
            if expression is None:
                continue
            passed, matched = _evaluate_title_expression(expression, title_text)
            if passed:
                matched_inclusion = (expression_text, matched)
                break
        if matched_inclusion is None:
            return {
                "passed": False,
                "reason_code": "title_not_included",
                "required_keywords": includes,
                "title": title_text,
            }
        return {
            "passed": True,
            "matched_keyword": matched_inclusion[1] or matched_inclusion[0],
            "title": title_text,
        }
    return {"passed": True, "title": title_text}


def _safe_int(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback

def _get_seniority_ladder(config: dict[str, Any] | None) -> list[str]:
    """Return the ordered seniority ladder from config, or the built-in fallback."""
    if config:
        seniority = config.get("seniority", {})
        if isinstance(seniority, dict) and seniority.get("ladder"):
            return list(seniority["ladder"])
    return _FALLBACK_SENIORITY_LADDER


def _get_seniority_aliases(config: dict[str, Any] | None) -> dict[str, str]:
    """Return the seniority alias map from config, or the built-in fallback."""
    if config:
        seniority = config.get("seniority", {})
        if isinstance(seniority, dict) and seniority.get("aliases"):
            return {str(k).lower(): str(v).lower() for k, v in seniority["aliases"].items()}
    return _FALLBACK_SENIORITY_ALIASES


def get_skill_synonyms(config: dict[str, Any] | None) -> dict[str, str]:
    """Return compiled skill mappings for compatibility callers."""
    policy = (config or {}).get("semantic_policy")
    if not isinstance(policy, dict):
        policy = compile_semantic_policy(config or {"skill_synonyms": _FALLBACK_SKILL_SYNONYMS})
    maps = policy.get("maps")
    skill_map = maps.get("skill") if isinstance(maps, dict) else None
    return dict(skill_map) if isinstance(skill_map, dict) else dict(_FALLBACK_SKILL_SYNONYMS)

def _get_preferred_domains(prefs: dict[str, Any]) -> list[str]:
    domains = _normalized_string_list(prefs.get("domains"))
    if domains:
        return domains
    return _normalized_string_list(prefs.get("preferred_domains"))


def _get_excluded_contract_types(prefs: dict[str, Any]) -> list[str]:
    return _normalized_string_list(prefs.get("exclude_contract_types"))


def _get_selected_rule_filter_codes(config: dict[str, Any] | None) -> set[str]:
    rule_filter_cfg = (config or {}).get("rule_filter")
    selected_filters = (
        rule_filter_cfg.get("selected_filters")
        if isinstance(rule_filter_cfg, dict)
        else None
    )
    if config is not None and "rule_filter.selected_filters" in config:
        selected_filters = config["rule_filter.selected_filters"]
    if not isinstance(selected_filters, list) or not selected_filters:
        return set(DEFAULT_SELECTED_RULE_FILTERS)

    normalized = {
        str(item).strip()
        for item in selected_filters
        if str(item).strip() in KNOWN_RULE_FILTER_SIGNAL_CODES
    }
    return normalized or set(DEFAULT_SELECTED_RULE_FILTERS)


# ── seniority normalisation ───────────────────────────────────────────────────

def _normalise_seniority(
    raw: str | None,
    config: dict[str, Any] | None = None,
) -> str | None:
    """Map raw seniority string to a canonical ladder value, or None if unknown."""
    if not raw:
        return None
    ladder = _get_seniority_ladder(config)
    aliases = _get_seniority_aliases(config)
    lowered = raw.strip().lower()
    mapped = aliases.get(lowered, lowered)
    return mapped if mapped in ladder else None


def check_seniority(
    job: dict[str, Any],
    prefs: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> bool:
    """Return True if the job seniority is within ±1 step of the target.

    Rules:
    - target ± 1 step → pass
    - target + 2 or more → reject (too senior)
    - target - 2 or more → reject (too junior)
    - unknown seniority (None / unrecognised) → pass with warning
    """
    target_raw = prefs.get("seniority_target", "")
    if not str(target_raw or "").strip():
        return True
    ladder = _get_seniority_ladder(config)
    job_raw = job.get("seniority")

    target = _normalise_seniority(target_raw, config)
    job_seniority = _normalise_seniority(job_raw, config)

    if target is None:
        logger.warning("Unknown seniority_target '%s' in preferences — skipping check", target_raw)
        return True
    if job_seniority is None:
        logger.warning("Job '%s' has unknown seniority '%s' — keeping", job.get("job_url"), job_raw)
        return True

    target_idx = ladder.index(target)
    job_idx = ladder.index(job_seniority)
    return -1 <= (job_idx - target_idx) <= 1


# ── skill canonicalisation ────────────────────────────────────────────────────

def canonicalize_skill(skill: str, config: dict[str, Any] | None = None) -> str:
    """Return the canonical form of a skill name (lower-cased, synonym-resolved)."""
    policy = (config or {}).get("semantic_policy")
    if not isinstance(policy, dict):
        policy = compile_semantic_policy(config or {"skill_synonyms": _FALLBACK_SKILL_SYNONYMS})
    return resolve_semantic_value(skill, "skill", policy)


# ── individual checks ─────────────────────────────────────────────────────────

def check_location_type(job: dict[str, Any], prefs: dict[str, Any]) -> bool:
    """Return True if job location_type matches any preferred type.

    Empty preferred_locations = no preference → accept everything.
    """
    allowed = _normalized_string_list(prefs.get("location_types"))
    if not allowed:
        return True
    location_type = str(job.get("location_type") or "").lower()
    if not location_type:
        return True
    return location_type in allowed


def check_fit_context(job: dict[str, Any], prefs: dict[str, Any]) -> bool:
    """Return True when at least one normalized fit-context field exists."""
    del prefs
    return any(
        str(job.get(field_name) or "").strip()
        for field_name in ("location_type", "seniority", "job_family", "domain")
    )

def check_contract_type(job: dict[str, Any], prefs: dict[str, Any]) -> bool:
    """Return True if job contract_type is permitted by include/exclude prefs."""
    contract_type = str(job.get("contract_type") or "").lower()
    excluded = _get_excluded_contract_types(prefs)
    if excluded and contract_type in excluded:
        return False

    allowed = _normalized_string_list(prefs.get("contract_types"))
    if not allowed:
        return True
    return contract_type in allowed


def check_experience_level(job: dict[str, Any], prefs: dict[str, Any]) -> bool:
    """Return True if job experience_level is NOT in the exclusion list.

    experience_level (raw LinkedIn label) is used for exclusion only.
    seniority (LLM-normalised) is the primary signal — handled by check_seniority.
    """
    excluded = _normalized_string_list(prefs.get("exclude_experience_levels"))
    experience_level = str(job.get("experience_level") or "").lower()
    if experience_level == "entry level":
        return True
    return experience_level not in excluded


def check_must_have_skills(
    job: dict[str, Any],
    prefs: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> bool:
    """Return True if all must-have skills appear in the job's required_skills.

    Uses the synonym map (from config or built-in fallback) and case-insensitive
    comparison before checking overlap.
    """
    must_haves = prefs.get("must_have_skills", [])
    if not must_haves:
        return True
    canonical_job_skills = job.get("required_skills_canonical")
    if isinstance(canonical_job_skills, list) and canonical_job_skills:
        job_skills = canonical_job_skills
    else:
        job_skills = job.get("required_skills") or []
    job_skills_canonical = {
        _canonicalise_skill(s, config) for s in job_skills
    }
    return all(_canonicalise_skill(skill, config) in job_skills_canonical for skill in must_haves)


def _compute_missing_must_have_skills(
    job: dict[str, Any],
    prefs: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> list[str]:
    must_haves = list(prefs.get("must_have_skills") or [])
    if not must_haves:
        return []
    canonical_job_skills = job.get("required_skills_canonical")
    if isinstance(canonical_job_skills, list) and canonical_job_skills:
        job_skills = canonical_job_skills
    else:
        job_skills = job.get("required_skills") or []
    job_skills_canonical = {
        _canonicalise_skill(str(skill), config)
        for skill in job_skills
    }
    missing: list[str] = []
    for skill in must_haves:
        canonical_skill = _canonicalise_skill(str(skill), config)
        if canonical_skill not in job_skills_canonical:
            missing.append(canonical_skill)
    return missing


def _build_rule_filter_mark(
    reason_code: str,
    job: dict[str, Any],
    prefs: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if reason_code == "must_have_skill_missing":
        missing_skills = _compute_missing_must_have_skills(job, prefs, config)
        return {
            "code": reason_code,
            "message": "Missing must-have skills",
            "details": {
                "missing_skills": missing_skills,
                "missing_count": len(missing_skills),
            },
        }
    if reason_code == "domain_not_preferred":
        return {
            "code": reason_code,
            "message": "Job domain is outside preferred domains",
            "details": {
                "job_domain": str(job.get("domain") or "").lower(),
                "preferred_domains": _get_preferred_domains(prefs),
            },
        }
    if reason_code in {"title_not_included", "title_excluded"}:
        title_result = evaluate_title_filter(
            job.get("title") or job.get("job_title"),
            include_keywords=prefs.get("job_title_include_keywords") or prefs.get("job_titles"),
            exclude_keywords=prefs.get("job_title_exclude_keywords") or prefs.get("excluded_job_titles"),
        )
        return {
            "code": reason_code,
            "message": RULE_FILTER_SIGNAL_LABELS[reason_code],
            "details": {
                key: value
                for key, value in title_result.items()
                if key not in {"passed", "reason_code"}
            },
        }
    return {
        "code": reason_code,
        "message": RULE_FILTER_SIGNAL_LABELS.get(reason_code, reason_code.replace("_", " ")),
    }


def check_freshness(
    job: dict[str, Any],
    global_settings: dict[str, Any] | None = None,
) -> bool:
    """Return True if published_at is within the admin-configured max_age_days window.

    Reads max_age_days from global_settings (admin-managed). Falls back to 30 days
    if not configured. Does NOT read prefs.max_age_days — freshness is a global
    admin-managed filter, not a candidate preference.

    Missing or unparseable published_at → pass (fail open).
    """
    if global_settings is not None:
        max_age = _safe_int(global_settings.get("global_job_filters.max_age_days", 30), 30)
    else:
        max_age = 30
    published_at = job.get("published_at")
    if not published_at:
        return True
    try:
        if isinstance(published_at, str):
            pub_date = datetime.fromisoformat(published_at.split("T")[0]).replace(tzinfo=timezone.utc)
        else:
            pub_date = published_at
        return (datetime.now(tz=timezone.utc) - pub_date).days <= max_age
    except (ValueError, TypeError):
        logger.warning("Could not parse published_at '%s' — keeping job", published_at)
        return True


def check_applicant_count(
    job: dict[str, Any],
    global_settings: dict[str, Any],
) -> bool:
    """Return True if applications_count is within the admin-configured threshold.

    NULL applications_count → pass (fail open).
    No configured threshold → pass (filter disabled).
    """
    max_count = global_settings.get("global_job_filters.applications_count_max")
    if max_count is None:
        return True
    # Legacy integers represent "over 200" as 200; use the precise lower
    # bound when source text is available, including older normalized rows.
    count = job.get("applications_count_lower_bound")
    if count is None:
        legacy = job.get("applications_count_int")
        raw = str(job.get("applications_count") or "")
        bound = parse_applications_count_lower_bound(raw)
        # Respect an explicitly supplied parsed count; repair only the
        # recognizable legacy strict-bound representation of the same text.
        if legacy is None or (bound is not None and legacy == parse_applications_count(raw) and bound > legacy):
            count = bound
        else:
            count = legacy
    if count is None:
        count = job.get("applications_count")
    if count is None:
        return True  # fail open
    try:
        return int(count) <= int(max_count)
    except (ValueError, TypeError):
        return True  # unparseable — fail open


def check_domain_preference(job: dict[str, Any], prefs: dict[str, Any]) -> bool:
    """Return True if the job domain matches any preferred domain.

    Empty preferred_domains = no preference → accept everything.
    """
    preferred = _get_preferred_domains(prefs)
    if not preferred:
        return True
    job_family = str(job.get("job_family") or "").lower()
    if job_family and job_family in preferred:
        return True
    domain = str(job.get("domain") or "").lower()
    if not domain:
        return True
    return domain in preferred


# ── pre-enrichment global filter orchestrator ─────────────────────────────────

def resolve_global_prefilter_settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Resolve frozen managed-run (flat) and CLI (nested) global filter settings.

    Flattened control-plane values take precedence when both forms are present;
    unrelated configuration never silently enables a disabled filter.
    """
    config = config or {}
    nested = config.get("global_job_filters")
    settings = {
        f"global_job_filters.{key}": value
        for key, value in (nested.items() if isinstance(nested, Mapping) else ())
        if key in {"max_age_days", "applications_count_max"}
    }
    for key in ("global_job_filters.max_age_days", "global_job_filters.applications_count_max"):
        if key in config:
            settings[key] = config[key]
    return settings



# Do not exclude employment with training benefits or paid apprenticeships.
# Require independently corroborating source signals: a training provider,
# a course funding voucher, and an offer of learning/instruction rather than
# performing a job. These literal patterns are deliberately narrow.
def is_training_only_listing(job: Mapping[str, Any]) -> bool:
    source = str(job.get("description_cleaned") or job.get("description") or "")
    return bool(
        re.search(r"\b(?:zertifizierter\s+bildungsträger|certified\s+training\s+provider)\b", source, re.I)
        and re.search(r"\b(?:bildungsgutschein|training\s+voucher)\b", source, re.I)
        and re.search(r"\b(?:teilnehmende\b.{0,400}\b(?:vorbereiten|vor)|das\s+wirst\s+du\s+lernen|online[- ]unterricht)\b", source, re.I | re.S)
        and re.search(r"\b(?:weiterbildung|training\s+course)\b", source, re.I)
        and not re.search(r"\b(?:wir\s+stellen\s+dich\s+ein|wir\s+suchen\s+dich\s+als|we\s+are\s+hiring|employment\s+contract|arbeitsvertrag)\b", source, re.I)
    )


def apply_pre_enrichment_global_filters(
    jobs: list[dict[str, Any]],
    global_settings: dict[str, Any] | None,
) -> dict[str, list]:
    """Apply admin-managed pre-enrichment global filters.

    Uses only ingest/normalization fields (applications_count_int, published_at).
    Runs before enrich_batch so rejected jobs do not consume LLM/API budget.

    Returns the same shape as apply_rule_filters:
        {"passed": [job_url, ...], "rejected": [{"job_url": ..., "reasons": [...]}, ...]}

    When global_settings is None or empty, age/count filters are disabled;
    a proven non-vacancy course is still not an employment opportunity.
    """
    global_settings = resolve_global_prefilter_settings(global_settings)
    checks: list[tuple[str, Any]] = [("non_vacancy_training", lambda j: not is_training_only_listing(j))]
    if global_settings:
        checks.extend([
            ("job_too_stale", lambda j: check_freshness(j, global_settings)),
            ("applications_count_exceeded", lambda j: check_applicant_count(j, global_settings)),
        ])

    passed: list[str] = []
    rejected: list[dict[str, Any]] = []
    for job in jobs:
        url = str(job.get("job_url", ""))
        failed = [reason for reason, fn in checks if not fn(job)]
        if failed:
            rejected.append({"job_url": url, "reasons": failed})
        else:
            passed.append(url)

    return {"passed": passed, "rejected": rejected}


# ── orchestrator ──────────────────────────────────────────────────────────────

# Bare German "intern" means internal, not an internship. Only a clear role
# pattern (or explicit contract/experience metadata) overrides inferred seniority.
_EARLY_CAREER_WORDS = re.compile(
    r"\b(?:working[\s_-]+student|student(?:ische[rn]?)?|werkstudent(?:in)?|"
    r"internship|praktik(?:um|ant(?:in)?)|entry[\s_-]+level|graduate)\b", re.I
)
_ENGLISH_INTERN_ROLE = re.compile(
    r"(?:^intern(?:\s+(?:[a-z][a-z-]+)|\s*[-–—:/,(]|$)|"
    r"\b(?:marketing|engineering|research|finance|software|data|product|sales|business|"
    r"operations|strategy|design|analyst|technical|graduate|ai|science|summer|sdr)\s+intern\b)", re.I
)
_GERMAN_INTERNAL_TITLE = re.compile(
    r"(?:[-–—]\s*intern\s*$|\bintern\s+(?:im|in der|in den|für|bei)\b|"
    r"\b(?:oberarzt|facharzt|chefarzt|arzt|geräteführer|fahrer)\b)", re.I
)


def is_explicit_early_career_role(job: Mapping[str, Any]) -> bool:
    """Identify a genuine early-career job; share the guard with recall logic."""
    title = str(job.get("title") or job.get("job_title") or "").replace("_", " ").strip()
    metadata = " ".join(
        str(job.get(field) or "") for field in
        ("role_category", "employment_category", "experience_level")
    ).replace("_", " ")
    if _EARLY_CAREER_WORDS.search(title):
        return True
    if _GERMAN_INTERNAL_TITLE.search(title):
        return False
    if _EARLY_CAREER_WORDS.search(metadata) or re.fullmatch(r"\s*intern\s*", metadata, re.I):
        return True
    return bool(_ENGLISH_INTERN_ROLE.search(title))


def apply_rule_filters(
    jobs: list[dict[str, Any]],
    prefs: dict[str, Any],
    config: dict[str, Any] | None = None,
    global_settings: dict[str, Any] | None = None,
    *,
    candidate_fit_context: CandidateFitContext | None = None,
    candidate_profile: Mapping[str, Any] | None = None,
) -> dict[str, list]:
    """Apply deterministic policy checks and optional eligibility factors."""
    job_urls = [str(job.get("job_url") or "").strip() for job in jobs]
    if any(not job_url for job_url in job_urls):
        raise ValueError("rule-filter input requires a non-empty canonical job_url")
    if len(set(job_urls)) != len(job_urls):
        raise ValueError("rule-filter input requires unique canonical job_url values")

    eligibility_policy = (config or {}).get("eligibility_policy")
    if eligibility_policy is not None and candidate_fit_context is None:
        candidate_fit_context = build_candidate_fit_context(
            {"preferences": prefs},
            valid_work_modes=list((config or {}).get("valid_location_types") or []),
        )

    evaluate_eligibility = (
        compile_fit_factor_evaluator(eligibility_policy, candidate_fit_context)
        if eligibility_policy is not None and candidate_fit_context is not None
        else None
    )

    checks: list[tuple[str, Any]] = [
        ("seniority_mismatch", lambda job, preferences: check_seniority(job, preferences, config)),
        ("missing_fit_context", check_fit_context),
        ("location_type_excluded", check_location_type),
        ("contract_type_excluded", check_contract_type),
        ("experience_level_excluded", check_experience_level),
        (
            "must_have_skill_missing",
            lambda job, preferences: check_must_have_skills(job, preferences, config),
        ),
        ("domain_not_preferred", check_domain_preference),
    ]

    selected_filter_codes = _get_selected_rule_filter_codes(config)
    passed: list[str] = []
    passed_records: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for job in jobs:
        reasons: list[str] = []
        marks: list[dict[str, Any]] = []
        eligibility_fields: dict[str, Any] = {}
        title_result = evaluate_title_filter(
            job.get("title") or job.get("job_title"),
            include_keywords=prefs.get("job_title_include_keywords") or prefs.get("job_titles"),
            exclude_keywords=prefs.get("job_title_exclude_keywords") or prefs.get("excluded_job_titles"),
        )
        if not title_result["passed"]:
            reasons.append(str(title_result["reason_code"]))
            marks.append(_build_rule_filter_mark(str(title_result["reason_code"]), job, prefs, config))
        if evaluate_eligibility is not None:
            languages = job.get("language_requirements")
            deferred = 0
            if isinstance(languages, list) and languages and job.get("mandatory_clauses"):
                aliases = suppressed_mandatory_clause_aliases(job["mandatory_clauses"])
                if aliases:
                    independent = [
                        item for item in languages
                        if not is_suppressed_mandatory_alias(item, aliases, language=True)
                    ]
                    deferred = len(languages) - len(independent)
                    languages = independent
            eligibility = evaluate_eligibility(
                actual_location=job.get("actual_location"),
                language_requirements=languages,
                deferred_language_aliases=deferred,
            )
            eligibility_fields = dict(eligibility)
            reasons.extend(
                sorted(
                    f"eligibility_{factor_id}_failed"
                    for factor_id, factor_result in eligibility["fit_factor_results"].items()
                    if factor_result["eligibility_decision"] == "reject"
                )
            )

        if is_training_only_listing(job):
            reasons.append("non_vacancy_training")
        early_career_category = is_explicit_early_career_role(job)
        for prerequisite in assess_objective_prerequisites(job, candidate_profile):
            marks.append(prerequisite)
            if prerequisite["code"] == "objective_credential_conflict" and prerequisite["code"] not in reasons:
                reasons.append(prerequisite["code"])
        for reason_code, check_fn in checks:
            if check_fn(job, prefs):
                continue
            if reason_code == "seniority_mismatch" and early_career_category:
                # Explicit early-career categories outweigh a seniority value
                # inferred from broad responsibilities; keep that signal diagnostic.
                marks.append(_build_rule_filter_mark(reason_code, job, prefs, config))
                continue
            if (
                reason_code == "missing_fit_context"
                and str(job.get("enrich_reuse_status") or "") == "enrichment_fallback"
                and str(job.get("description_cleaned") or job.get("description") or "").strip()
            ):
                marks.append(
                    {
                        "code": "enrichment_fallback",
                        "message": "Structured enrichment failed; raw job text remains available for retrieval.",
                        "details": {"original_reason": reason_code},
                    }
                )
                continue
            if reason_code in selected_filter_codes:
                reasons.append(reason_code)
            else:
                marks.append(_build_rule_filter_mark(reason_code, job, prefs, config))

        exp_level = str(job.get("experience_level") or "").lower()
        seniority = _normalise_seniority(job.get("seniority"), config)
        if exp_level in ("entry level", "internship") and seniority not in (
            None,
            "entry",
            "intern",
        ):
            logger.info(
                "Conflict: experience_level='%s', seniority='%s' for job '%s'",
                job.get("experience_level"),
                job.get("seniority"),
                job.get("job_url"),
            )

        job_url = str(job.get("job_url") or "")
        record = {
            "job_url": job_url,
            "raw_job_fingerprint": job.get("raw_job_fingerprint"),
            "source_job_url": job.get("source_job_url") or job_url,
            "marks": marks,
            **eligibility_fields,
        }
        if reasons:
            rejected.append({**record, "reasons": reasons})
        else:
            passed.append(job_url)
            passed_records.append(record)

    return {"passed": passed, "passed_records": passed_records, "rejected": rejected}

# ── integration: persist local filter results ────────────────────────────────

def store_filter_results(
    result: dict[str, list],
    run_id: str,
    config: dict[str, Any],
) -> None:
    """Build domain rows and delegate SQLite ownership."""
    del config
    now = datetime.now(tz=timezone.utc).isoformat()
    rows: list[dict[str, Any]] = []
    passed_records_by_url = {
        str(item.get("job_url") or ""): item
        for item in result.get("passed_records", [])
        if str(item.get("job_url") or "")
    }
    for raw_job_url in result.get("passed", []):
        job_url = str(raw_job_url or "")
        record = passed_records_by_url.get(job_url) or {}
        rows.append(
            {
                "job_url": job_url,
                "source_job_url": record.get("source_job_url") or job_url,
                "raw_job_fingerprint": record.get("raw_job_fingerprint"),
                "passed": True,
                "reasons": [],
                "marks": list(record.get("marks") or []),
                "filtered_at": now,
                "fit_factor_results": dict(record.get("fit_factor_results") or {}),
                "eligibility_policy_fingerprint": record.get(
                    "eligibility_policy_fingerprint"
                ),
                "eligibility_decision": record.get("eligibility_decision"),
                "eligibility_reason_codes": list(
                    record.get("eligibility_reason_codes") or []
                ),
            }
        )
    for item in result.get("rejected", []):
        rows.append(
            {
                "job_url": str(item.get("job_url") or ""),
                "source_job_url": item.get("source_job_url") or item.get("job_url"),
                "raw_job_fingerprint": item.get("raw_job_fingerprint"),
                "passed": False,
                "reasons": list(item.get("reasons") or []),
                "marks": list(item.get("marks") or []),
                "filtered_at": now,
                "fit_factor_results": dict(item.get("fit_factor_results") or {}),
                "eligibility_policy_fingerprint": item.get(
                    "eligibility_policy_fingerprint"
                ),
                "eligibility_decision": item.get("eligibility_decision"),
                "eligibility_reason_codes": list(
                    item.get("eligibility_reason_codes") or []
                ),
            }
        )

    from fitcv_cp import sqlite_store as cp_sqlite_store

    cp_sqlite_store.replace_filter_results(run_id, rows)

def _get_skill_synonyms(config: dict[str, Any] | None) -> dict[str, str]:
    """Backward-compatible private alias for legacy imports."""
    return get_skill_synonyms(config)


def _canonicalise_skill(skill: str, config: dict[str, Any] | None = None) -> str:
    """Backward-compatible private alias for legacy imports."""
    return canonicalize_skill(skill, config)

