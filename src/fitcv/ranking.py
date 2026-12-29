"""@meta
name: ranking
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.ranking.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

import re
from typing import Any, Mapping

from fitcv.candidate import canonicalize_role_title, infer_role_family
from fitcv.ranking_contract import (
    AI_ONLY_RANKING_ORDER_VERSION,
    SCORE_STATUS_VALID,
    STRUCTURED_FACTOR_IDS,
    normalize_score_state,
)
from fitcv.semantic_snapshot import compile_semantic_policy, resolve_semantic_value

SUPPORTED_RANKING_FEATURES = STRUCTURED_FACTOR_IDS


def _normalize_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9_]+", " ", value.lower())).strip()

def _canonical_domain(value: str | None, config: dict[str, Any] | None = None) -> str:
    policy = (config or {}).get("semantic_policy")
    if not isinstance(policy, dict):
        policy = compile_semantic_policy(config or {})
    return resolve_semantic_value(value, "domain", policy)

def _canonical_role_family(value: str | None, config: dict[str, Any] | None = None) -> str:
    policy = (config or {}).get("semantic_policy")
    if not isinstance(policy, dict):
        policy = compile_semantic_policy(config or {})
    canonical = resolve_semantic_value(value, "role_family", policy)
    known_aliases = {"ai engineering": "ml_engineering", "ai_engineering": "ml_engineering",
                     "machine learning engineering": "ml_engineering", "machine_learning_engineering": "ml_engineering",
                     "data analytics": "analytics", "data_analytics": "analytics",
                     "business analytics": "analytics", "business_analytics": "analytics",
                     "business intelligence": "analytics", "business_intelligence": "analytics"}
    return known_aliases.get(canonical, canonical)

# Explicit new-degree, school-leaver or vocational-training pathways, not
# an incidental mention of training in an ordinary employment description.
_TRAINING_TRACK_TITLE = re.compile(
    r"^\s*(?:20\d{2}\s*[-:/]?\s*)?(?:abiturientenprogramm|fos[- ]praktik\w*|"
    r"dualer?\s+student\w*|duales studium|dual study program(?:me)?|"
    r"berufsbegleitende\w*[: ]+r?\s*student\w*|werde fachinformatiker\w*|"
    r"ausbildung zum|ausbildung zur)\b",
    re.IGNORECASE,
)
_GRADUATE_TRACK_TITLE = re.compile(
    r"\b(?:master(?:studium|and\w*)?|m\.?\s*sc\.?|mba|phd|doctorat\w*)\b", re.IGNORECASE,
)
_TERTIARY_STUDY = re.compile(r"\b(?:bachelor|master|phd|doctorate)\b", re.IGNORECASE)


def junior_training_track_context(profile: Mapping[str, Any]) -> dict[str, str] | None:
    """Retain the actual candidate facts supporting a pathway relevance hint."""
    preferences = profile.get("search_preferences") or profile.get("preferences") or {}
    if (str(preferences.get("seniority_target") or "").casefold() != "junior"
            or not (preferences.get("target_role") or preferences.get("role_families"))
            or _TRAINING_TRACK_TITLE.search(str(preferences.get("target_role") or ""))):
        return None
    degree = next((str(row.get("degree") or "") for row in profile.get("education") or []
                   if isinstance(row, Mapping) and _TERTIARY_STUDY.search(str(row.get("degree") or ""))), "")
    if not degree:
        return None
    return {"recorded_tertiary_studies": degree, "seniority_target": "junior"}


def training_track_ranking_context(
    job: Mapping[str, Any], candidate_context: Mapping[str, str] | None,
) -> dict[str, Any] | None:
    """Source-backed soft relevance context, never a screening requirement."""
    if not candidate_context:
        return None
    title = str(job.get("title") or job.get("job_title") or "")
    if _GRADUATE_TRACK_TITLE.search(title):
        return None  # do not label a stated postgraduate pathway undergraduate
    if match := _TRAINING_TRACK_TITLE.search(title):
        source_field, source_excerpt = "title", match.group(0).strip()
    elif re.search(r"\b(?:werkstudent\w*|working student|praktikant\w*|intern(?:ship)?)\b", title, re.IGNORECASE):
        return None  # conflicting contract metadata cannot override an employment title
    elif match := re.search(r"^\s*(?:duales studium|berufsausbildung)\s*$",
                            str(job.get("contract_type") or ""), re.IGNORECASE):
        source_field, source_excerpt = "contract_type", match.group(0).strip()
    else:
        return None
    return {
        "pathway": "new_degree_or_vocational_training",
        "source_field": source_field,
        "source_excerpt": source_excerpt,
        "candidate_context": dict(candidate_context),
        "ranking_guidance": (
            "Assess this study/training pathway separately from junior employment. "
            "Technical skill overlap alone does not establish strong role fit for this pathway. "
            "Willingness to pursue another track is unknown; do not infer ineligibility or hard-reject."
        ),
    }


def _resolved_job_role_family(
    job_title: str | None, job_family: str | None, config: dict[str, Any] | None,
) -> str:
    """Use known title evidence to recover an unrecognized enriched family."""
    resolved = _canonical_role_family(
        infer_role_family(job_title, explicit_family=job_family, config=config), config
    )
    title_family = _canonical_role_family(infer_role_family(job_title, config=config), config)
    known = {"analytics", "data_science", "data_engineering", "ml_engineering"}
    return title_family if resolved not in known and title_family in known else resolved


def _domain_neighbors(config: dict[str, Any] | None = None) -> dict[str, frozenset[str]]:
    raw_neighbors = (config or {}).get("domain_neighbors")
    if not isinstance(raw_neighbors, dict):
        return {}
    return {
        _normalize_text(str(domain)): frozenset(
            _normalize_text(str(neighbor))
            for neighbor in neighbors
            if _normalize_text(str(neighbor))
        )
        for domain, neighbors in raw_neighbors.items()
        if isinstance(neighbors, (list, tuple))
    }


def _role_family_neighbors(config: dict[str, Any] | None = None) -> dict[str, frozenset[str]]:
    raw_neighbors = ((config or {}).get("role_taxonomy") or {}).get("role_family_neighbors")
    if not isinstance(raw_neighbors, dict):
        return {}
    return {
        _normalize_text(str(family)): frozenset(
            _normalize_text(str(neighbor))
            for neighbor in neighbors
            if _normalize_text(str(neighbor))
        )
        for family, neighbors in raw_neighbors.items()
        if isinstance(neighbors, (list, tuple))
    }





# ── feature computation ───────────────────────────────────────────────────────

# Narrow aliases for identical skills/terms and tools observed in canonical candidate inventories. Broad
# suites are deliberately not aliases for an individual application.
_SKILL_TOOL_ALIASES = {
    "excel": "microsoft excel", "ms excel": "microsoft excel", "microsoft excel": "microsoft excel",
    "powerpoint": "microsoft powerpoint", "ms powerpoint": "microsoft powerpoint", "microsoft powerpoint": "microsoft powerpoint",
    "word": "microsoft word", "ms word": "microsoft word", "microsoft word": "microsoft word",
    "ms office": "microsoft office", "microsoft office": "microsoft office",
    "datenanalyse": "data analysis", "data analysis": "data analysis",
    "power bi": "microsoft power bi", "microsoft power bi": "microsoft power bi",
    "office 365": "microsoft 365", "microsoft 365": "microsoft 365",
}
_SKILL_CLAUSE_PREFIX = re.compile(
    r"^(?:proficiency in|knowledge of|experience (?:with|in|using)|"
    r"(?:strong|good|basic|advanced) (?:knowledge of|skills? in)|"
    r"(?:sicher\w*|gut\w*)\s+umgang\s+mit|(?:(?:erste|praktische)\s+)?erfahrung\s+(?:mit|in(?:\s+der)?)|"
    r"(?:(?:gut\w*|grundlegend\w*)\s+)?kenntnisse\s+in)\s+",
    re.I,
)
_SKILL_CONJUNCTION = re.compile(r"\s*(?:,|\band\b|\bund\b|\bparticularly\b|\bespecially\b|\binsbesondere\b)\s*", re.I)
_SKILL_ALTERNATIVE = re.compile(r"\s+(?:(?:and|und)\s*/\s*)?(?:or|oder)\s+", re.I)


def ranking_skill_key(value: Any, policy: dict[str, Any]) -> str:
    text = " ".join(str(value or "").casefold().split())
    text = _SKILL_CLAUSE_PREFIX.sub("", text).strip(" .;,")
    return _SKILL_TOOL_ALIASES.get(text, resolve_semantic_value(text, "skill", policy))


def _mentions_skill(text: str, atom: str) -> bool:
    if not atom:
        return False
    names = {atom, *(name for name, canonical in _SKILL_TOOL_ALIASES.items() if canonical == atom)}
    return any(re.search(rf"(?<![\w+#]){re.escape(name)}(?![\w+#])", text, re.I) for name in names)


def compute_must_have_match(
    job_skills: list[str],
    candidate_skills: list[str],
    config: dict[str, Any] | None = None,
    *,
    required_skill_entities: list[dict[str, Any]] | None = None,
) -> float:
    """Diagnostic skill presence, not a proof of qualification or tenure.

    Use source-backed atoms when available, retain unresolved prose clauses,
    and score explicit alternatives once instead of requiring both options.
    """
    if not job_skills:
        return 0.5
    if not candidate_skills:
        return 0.0
    policy = (config or {}).get("semantic_policy")
    if not isinstance(policy, dict):
        policy = compile_semantic_policy(config or {})
    cands = {ranking_skill_key(skill, policy) for skill in candidate_skills}
    entities = [
        (ranking_skill_key(entity.get("canonical") or entity.get("raw_text"), policy),
         ranking_skill_key(entity.get("raw_text"), policy))
        for entity in required_skill_entities or []
        if isinstance(entity, dict) and (entity.get("canonical") or entity.get("raw_text"))
    ]
    direct_units: set[str] = set()
    alternative_units: set[tuple[tuple[str, ...], ...]] = set()
    def atoms_for_clause(clause: str) -> set[str]:
        clause_atom = ranking_skill_key(clause, policy)
        if clause_atom in cands:
            return {clause_atom}
        bound = {atom for atom, raw in entities if _mentions_skill(clause, atom) or _mentions_skill(clause, raw)}
        # Split only explicit conjunctions. Keep unrepresented fragments in the
        # denominator instead of treating a single matching atom as the whole
        # clause. A missing atom is diagnostic, not a hard eligibility finding.
        parts = [part for part in _SKILL_CONJUNCTION.split(clause) if part.strip()]
        if len(parts) > 1:
            return set().union(*(atoms_for_clause(part) for part in parts))
        return bound or ({clause_atom} if clause_atom else set())
    for clause in job_skills:
        alternatives = _SKILL_ALTERNATIVE.split(str(clause))
        if len(alternatives) > 1:
            # Keep grouped in the denominator once; each alternative can contain
            # multiple required atoms and receives only its supported fraction.
            groups = tuple(sorted(tuple(sorted(atoms_for_clause(part))) for part in alternatives if part.strip()))
            if groups:
                alternative_units.add(groups)
        else:
            direct_units.update(atoms_for_clause(str(clause)))
    denominator = len(direct_units) + len(alternative_units)
    if not denominator:
        return 0.5
    matched = len(direct_units & cands) + sum(
        max((len(set(group) & cands) / len(group) for group in groups if group), default=0.0)
        for groups in alternative_units
    )
    return matched / denominator


def ranking_seniority_for_job(job: dict[str, Any]) -> str | None:
    """Use explicit internship role evidence rather than generic junior enum.

    Do not turn a trainee or heterogeneous student/intern posting into an
    internship based solely on a source-board experience label.
    """
    seniority = str(job.get("seniority") or "").casefold() or None
    if seniority not in {None, "entry", "junior", "jr", "intern"}:
        return seniority
    title = str(job.get("title") or job.get("job_title") or "").casefold()
    if re.search(r"\b(?:trainee|working\s+student|werkstudent\w*)\b", title):
        return seniority
    internship_title = re.search(r"\b(?:internship|intern|\w*praktikant\w*|\w*praktikum)\b", title)
    contract = str(job.get("contract_type") or "").casefold()
    if internship_title or contract == "internship":
        return "intern"
    return seniority


def compute_seniority_fit(
    job_seniority: str | None,
    target_seniority: str | None,
    config: dict[str, Any] | None = None,
) -> float:
    """Map seniority closeness to a score in [0.0, 1.0].

    Rules:
    - exact match: 1.0
    - off by ±1 step: 0.5
    - off by ±2+ steps: 0.0
    - unknown (either side): 0.5 (neutral)
    """
    if not job_seniority or not target_seniority:
        return 0.5

    ladder = (config or {}).get("seniority", {}).get("ladder", [])
    if not ladder:
        # Fallback if config is missing
        ladder = ["intern", "entry", "associate", "mid", "senior", "lead", "manager", "director"]

    aliases = {"junior": "entry", "jr": "entry", "sr": "senior"}
    aliases.update((config or {}).get("seniority", {}).get("aliases", {}))
    job_level = str(job_seniority).casefold()
    target_level = str(target_seniority).casefold()
    try:
        job_idx = ladder.index(aliases.get(job_level, job_level))
        tgt_idx = ladder.index(aliases.get(target_level, target_level))
    except ValueError:
        return 0.5

    diff = abs(job_idx - tgt_idx)
    if diff == 0:
        return 1.0
    if diff == 1:
        return 0.5
    return 0.0


def compute_title_relevance(
    job_title: str | None,
    candidate_target_role: str | None,
    *,
    job_family: str | None = None,
    config: dict[str, Any] | None = None,
    preferred_role_families: list[str] | None = None,
) -> float:
    """Compute semantic role alignment between target role and job title.

    Prefer deterministic role-family normalization when possible, then fall back
    to lexical token overlap. The exposed score remains bounded in [0.0, 1.0].
    """
    if not job_title or not candidate_target_role:
        return 0.5

    target_family = infer_role_family(candidate_target_role, config=config)
    resolved_job_family = _resolved_job_role_family(job_title, job_family, config)
    target_family = _canonical_role_family(target_family, config)
    preferred = {_canonical_role_family(value, config) for value in preferred_role_families or []}
    neighbors = _role_family_neighbors(config)
    if target_family and resolved_job_family:
        if target_family == resolved_job_family:
            return 1.0
        if resolved_job_family in neighbors.get(target_family, frozenset()) or resolved_job_family in preferred:
            return 0.75
        return 0.0

    canonical_target_role = canonicalize_role_title(candidate_target_role, config)
    canonical_job_role = canonicalize_role_title(job_title, config)
    if canonical_target_role and canonical_job_role:
        return 1.0 if canonical_target_role == canonical_job_role else 0.0

    tgt_tokens = set(candidate_target_role.lower().split())
    job_tokens = set(job_title.lower().split())

    if not tgt_tokens:
        return 0.5

    matched = len(tgt_tokens & job_tokens)
    return matched / len(tgt_tokens)


def _normalized_preferences(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [_normalize_text(str(value)) for value in values if _normalize_text(str(value))]


def _preference_dimension_score(job_value: str | None, preferred_values: list[str]) -> float:
    if not preferred_values:
        return 0.5
    normalized_job_value = _normalize_text(job_value)
    if not normalized_job_value:
        return 0.0
    return 1.0 if normalized_job_value in preferred_values else 0.0

def _preference_neighbor_score(config: dict[str, Any] | None = None) -> float:
    raw_score = (config or {}).get("preference_fit_neighbor_score")
    if raw_score is None:
        return 0.7
    try:
        score = float(raw_score)
    except (TypeError, ValueError):
        return 0.7
    return max(0.0, min(1.0, score))

def _preference_dimension_score_with_neighbors(
    *,
    job_value: str,
    preferred_values: list[str],
    neighbors: dict[str, frozenset[str]] | None = None,
    neighbor_score: float = 0.7,
) -> tuple[float, str]:
    if not preferred_values:
        return 0.5, "neutral"
    if not job_value:
        return 0.0, "none"
    if job_value in preferred_values:
        return 1.0, "exact"
    neighbor_map = neighbors or {}
    preferred_set = set(preferred_values)
    for preferred in preferred_set:
        if job_value in neighbor_map.get(preferred, frozenset()):
            return neighbor_score, "neighbor"
        if preferred in neighbor_map.get(job_value, frozenset()):
            return neighbor_score, "neighbor"
    return 0.0, "none"


def compute_declared_preference_fit_details(
    job: dict[str, Any],
    prefs: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ranking_policy = dict((config or {}).get("ranking_policy") or {})
    configured_weights = ranking_policy.get("declared_preference_component_weights")
    if not isinstance(configured_weights, dict):
        raise ValueError("ranking_policy.declared_preference_component_weights is required")
    weights = {
        key: float(configured_weights[key])
        for key in ("domain", "role_family", "work_mode")
    }
    pref_domains = [_canonical_domain(value, config) for value in _normalized_preferences(prefs.get("domains", []))]
    pref_role_families = [_canonical_role_family(value, config) for value in _normalized_preferences(prefs.get("role_families", []))]
    pref_work_modes = _normalized_preferences(prefs.get("location_types", []))
    domain_neighbors = _domain_neighbors(config)
    role_family_neighbors = _role_family_neighbors(config)
    neighbor_score = _preference_neighbor_score(config)

    if not (pref_domains or pref_role_families or pref_work_modes):
        return {
            "score": 0.5,
            "weights": weights,
            "components": {
                "domain": 0.5,
                "role_family": 0.5,
                "work_mode": 0.5,
            },
            "match_details": {
                "domain": "neutral",
                "role_family": "neutral",
                "work_mode": "neutral",
            },
        }

    canonical_domain = _canonical_domain(str(job.get("domain") or ""), config)
    canonical_role_family = _resolved_job_role_family(
        str(job.get("title") or job.get("job_title") or ""), str(job.get("job_family") or ""), config
    )
    domain_score, domain_match_type = _preference_dimension_score_with_neighbors(
        job_value=canonical_domain,
        preferred_values=[value for value in pref_domains if value],
        neighbors=domain_neighbors,
        neighbor_score=neighbor_score,
    )
    role_family_score, role_family_match_type = _preference_dimension_score_with_neighbors(
        job_value=canonical_role_family,
        preferred_values=[value for value in pref_role_families if value],
        neighbors=role_family_neighbors,
        neighbor_score=neighbor_score,
    )
    work_mode_score = _preference_dimension_score(
        str(job.get("location_type") or ""),
        pref_work_modes,
    )
    components = {
        "domain": domain_score,
        "role_family": role_family_score,
        "work_mode": work_mode_score,
    }
    work_mode_match_type = (
        "neutral"
        if not pref_work_modes
        else ("exact" if work_mode_score == 1.0 else "none")
    )
    score = sum(components[key] * weights[key] for key in weights)
    return {
        "score": score,
        "weights": weights,
        "components": components,
        "match_details": {
            "domain": domain_match_type,
            "role_family": role_family_match_type,
            "work_mode": work_mode_match_type,
        },
        "canonical_values": {
            "job": {
                "domain": canonical_domain,
                "role_family": canonical_role_family,
                "work_mode": _normalize_text(str(job.get("location_type") or "")),
            },
            "preferences": {
                "domains": [value for value in pref_domains if value],
                "role_families": [value for value in pref_role_families if value],
                "work_modes": [value for value in pref_work_modes if value],
            },
        },
    }




# ── composite score ───────────────────────────────────────────────────────────



# ── sorting and ranking ───────────────────────────────────────────────────────

def rank_jobs(
    jobs: list[dict[str, Any]],
    top_n: int,
    *,
    ranking_order_version: str | None = None,
) -> list[dict[str, Any]]:
    """Rank valid AI-scored jobs using the canonical deterministic AI order."""
    scored_jobs: list[dict[str, Any]] = []
    for job in jobs:
        if not str(job.get("raw_job_fingerprint") or "").strip():
            raise ValueError("ranking row requires raw_job_fingerprint")
        score_state = normalize_score_state(job)
        job["score_status"] = score_state["score_status"]
        job["failure_code"] = score_state["failure_code"]
        if score_state["score_status"] != SCORE_STATUS_VALID or job.get("baseline_fit") is None:
            continue
        scored_jobs.append(job)
    sorted_jobs = sorted(
        scored_jobs,
        key=lambda j: (
            -float(j["baseline_fit"]),
            str(j["raw_job_fingerprint"]),
            str(j.get("job_url") or ""),
        ),
    )
    for index, job in enumerate(sorted_jobs, start=1):
        job["baseline_rank"] = index
        job["final_rank"] = index
        if ranking_order_version is not None:
            job["ranking_order_version"] = str(ranking_order_version)
        for key in (
            "personalized_rank",
            "preference_residual",
            "personalized_rank_score",
            "personalized_display_score",
            "score_was_clipped",
            "preference_policy_snapshot_id",
            "preference_vector_fingerprint",
            "preference_runtime_contract_fingerprint",
            "preference_policy_resolution_status",
        ):
            job.pop(key, None)
    return sorted_jobs[:top_n]


# ── integration: persist results ─────────────────────────────────────────────

def store_final_ranking(
    ranked_jobs: list[dict[str, Any]],
    config: dict[str, Any],
) -> None:
    """Ranking persistence is trimmed from live SQLite product path."""
    if not ranked_jobs:
        return
def compute_ranking_runtime_diagnostics(
    ranking_inputs: list[dict[str, Any]],
    *,
    supported_features: tuple[str, ...] = SUPPORTED_RANKING_FEATURES,
) -> dict[str, Any]:
    total_rows = len(ranking_inputs)
    by_feature: dict[str, dict[str, float]] = {}
    total_applied = 0

    for feature_name in supported_features:
        count = 0
        for row in ranking_inputs:
            factor = dict((row.get("normalized_factors") or {}).get(feature_name) or {})
            if bool(factor.get("missing_default_applied")):
                count += 1
        total_applied += count
        by_feature[feature_name] = {
            "count": count,
            "rate": (float(count) / float(total_rows)) if total_rows > 0 else 0.0,
        }

    domain_unmatched_count = 0
    role_family_unmatched_count = 0
    neighbor_match_count = 0
    active_comparisons = 0
    unmatched_total = 0

    for row in ranking_inputs:
        match_details = row.get("declared_preference_fit_match_details")
        if not isinstance(match_details, dict):
            continue
        for key in ("domain", "role_family"):
            state = str(match_details.get(key) or "").strip().lower()
            if state == "neutral":
                continue
            active_comparisons += 1
            if state == "neighbor":
                neighbor_match_count += 1
            elif state == "none":
                unmatched_total += 1
                if key == "domain":
                    domain_unmatched_count += 1
                elif key == "role_family":
                    role_family_unmatched_count += 1

    return {
        "missing_feature_fallbacks": {
            "total_applied": total_applied,
            "total_rows": total_rows,
            "by_feature": by_feature,
        },
        "taxonomy_drift": {
            "domain_unmatched_count": domain_unmatched_count,
            "role_family_unmatched_count": role_family_unmatched_count,
            "neighbor_match_count": neighbor_match_count,
            "active_comparisons": active_comparisons,
            "unmatched_total": unmatched_total,
            "unmatched_rate": (float(unmatched_total) / float(active_comparisons)) if active_comparisons > 0 else 0.0,
        },
    }






