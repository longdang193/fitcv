"""@meta
name: contracts
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.contracts.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping

from fitcv.candidate import canonical_candidate_checksum, runtime_profile_value
from fitcv.language_requirements import attested_cefr_range_levels
from fitcv.requirement_source_blocks import exact_clause_quote, literal_skill_mention, source_attested_skill_mode


RANKING_AI_SCORE_PROMPT_SCHEMA_VERSION = "ranking_ai_score_prompt_v2"
STRUCTURED_CV_SCHEMA_VERSION = "cv_doc_v1"
CV_ANALYSIS_REUSE_SCHEMA_VERSION = "cv_analysis_reuse_v3"
FINAL_ARTIFACT_CONTRACT_VERSION = "fitcv.final_artifact.v1"
TRACE_CONTRACT_VERSION = "fitcv.trace.v1"
EFFICIENCY_CONTRACT_VERSION = "fitcv.efficiency.v1"
STAGE_TRANSITION_ARTIFACTS_PIPELINE_SCHEMA_VERSION = "stage_transition_artifacts_v8"
STAGE_TRANSITION_ARTIFACTS_RUN_SCHEMA_VERSION = "stage_transition_artifacts_run_v1"
STAGE_TRANSITION_ARTIFACTS_STAGE_SCHEMA_VERSION = "stage_transition_artifacts_stage_v1"
MAPPING_SUGGESTIONS_SCHEMA_VERSION = "mapping_suggestions_v1"
MAPPING_SUGGESTIONS_AGGREGATE_SCHEMA_VERSION = "mapping_suggestions_aggregate_v1"
SETTINGS_USED_SCHEMA_VERSION = "settings_used_v2"
SYNONYM_PROPOSALS_SCHEMA_VERSION = "synonym_proposals_v1"
SYNONYM_PROPOSALS_QUEUE_SCHEMA_VERSION = "synonym_proposals_queue_v1"
STAGE_6_TO_7_HANDOFF_SCHEMA_VERSION = "fitcv.stage6_to_stage7_handoff.v1"
STAGE_6_TO_7_TECHNICAL_FAILURE_SCHEMA_VERSION = "fitcv.stage6_to_stage7_technical_failure.v1"
COVERAGE_FINGERPRINT_SCHEMA_VERSION = "fitcv.coverage_fingerprint.v1"

REQUIRED_SKILL_SUPPORT_CHANNEL = "required_skill_support"
ROLE_ALIGNMENT_CHANNEL = "role_alignment"
DOMAIN_ALIGNMENT_CHANNEL = "domain_alignment"
RESPONSIBILITY_ALIGNMENT_CHANNEL = "responsibility_alignment"


@dataclass(frozen=True)
class AnalysisChannelDefinition:
    channel_id: str
    display_label: str
    intended_usage: str


@dataclass(frozen=True)
class Stage6To7Handoff:
    """Versioned, additive input contract for CV analysis/generation."""

    job_identity: str
    job_url: str
    jd_reference: Mapping[str, Any]
    stage5_admission: Mapping[str, Any]
    stage5_evidence: tuple[Mapping[str, Any], ...]
    qualifiers: tuple[Mapping[str, Any], ...]
    gaps: tuple[Mapping[str, Any], ...]
    confirmed_gaps: tuple[Mapping[str, Any], ...]
    confirmed_unknowns: tuple[Mapping[str, Any], ...]
    clause_coverage: Mapping[str, Any]
    score_status: str
    ai_score: float | None
    baseline_rank: int | None
    final_rank: int | None
    candidate_profile_id: str
    candidate_profile_revision: str
    contract_versions: Mapping[str, str]
    fingerprints: Mapping[str, str]
    model_provenance: Mapping[str, Any]
    strategy_provenance: Mapping[str, Any]
    created_at: str | None = None
    schema_version: str = STAGE_6_TO_7_HANDOFF_SCHEMA_VERSION
    ranking_cv_handoff: Mapping[str, Any] | None = None
    manual_selection: Mapping[str, Any] | None = None
    handoff_fingerprint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "job_identity": self.job_identity,
            "job_url": self.job_url,
            "jd_reference": dict(self.jd_reference),
            "stage5_admission": dict(self.stage5_admission),
            "stage5_evidence": [dict(item) for item in self.stage5_evidence],
            "qualifiers": [dict(item) for item in self.qualifiers],
            "gaps": [dict(item) for item in self.gaps],
            "confirmed_gaps": [dict(item) for item in self.confirmed_gaps],
            "confirmed_unknowns": [dict(item) for item in self.confirmed_unknowns],
            "clause_coverage": dict(self.clause_coverage),
            "score_status": self.score_status,
            "ai_score": self.ai_score,
            "baseline_rank": self.baseline_rank,
            "final_rank": self.final_rank,
            "candidate_profile_id": self.candidate_profile_id,
            "candidate_profile_revision": self.candidate_profile_revision,
            "contract_versions": dict(self.contract_versions),
            "fingerprints": dict(self.fingerprints),
            "model_provenance": dict(self.model_provenance),
            "strategy_provenance": dict(self.strategy_provenance),
            "created_at": self.created_at,
            **({"ranking_cv_handoff": dict(self.ranking_cv_handoff)} if self.ranking_cv_handoff is not None else {}),
            **({"manual_selection": dict(self.manual_selection)} if self.manual_selection is not None else {}),
            **({"handoff_fingerprint": self.handoff_fingerprint} if self.handoff_fingerprint else {}),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any], *, allow_legacy: bool = True) -> "Stage6To7Handoff":
        raw = dict(payload or {})
        schema_version = str(raw.get("schema_version") or "").strip()
        if schema_version and schema_version != STAGE_6_TO_7_HANDOFF_SCHEMA_VERSION and not allow_legacy:
            raise ValueError(f"Unsupported Stage 6 -> Stage 7 handoff schema: {schema_version}")
        required = ("job_identity", "job_url", "candidate_profile_revision")
        missing = [key for key in required if not str(raw.get(key) or "").strip()]
        if not isinstance(raw.get("jd_reference"), Mapping):
            missing.append("jd_reference")
        if not isinstance(raw.get("stage5_admission"), Mapping):
            missing.append("stage5_admission")
        if missing:
            raise ValueError(f"Incomplete Stage 6 -> Stage 7 handoff: {sorted(set(missing))}")
        def _mappings(key: str) -> tuple[Mapping[str, Any], ...]:
            value = raw.get(key) or []
            return tuple(dict(item) for item in value if isinstance(item, Mapping)) if isinstance(value, list) else ()
        score = raw.get("ai_score")
        try:
            normalized_score = float(score) if score is not None else None
        except (TypeError, ValueError):
            normalized_score = None
        return cls(
            job_identity=str(raw.get("job_identity") or raw.get("job_url") or ""),
            job_url=str(raw.get("job_url") or ""),
            jd_reference=dict(raw.get("jd_reference") or {}),
            stage5_admission=dict(raw.get("stage5_admission") or {}),
            stage5_evidence=_mappings("stage5_evidence"),
            qualifiers=_mappings("qualifiers"),
            gaps=_mappings("gaps"),
            confirmed_gaps=_mappings("confirmed_gaps") or _mappings("gaps"),
            confirmed_unknowns=_mappings("confirmed_unknowns") or _mappings("unknowns"),
            clause_coverage=dict(raw.get("clause_coverage") or raw.get("coverage") or {}),
            score_status=str(raw.get("score_status") or "unscored"),
            ai_score=normalized_score,
            baseline_rank=int(raw["baseline_rank"]) if raw.get("baseline_rank") is not None else None,
            final_rank=int(raw["final_rank"]) if raw.get("final_rank") is not None else None,
            candidate_profile_id=str(raw.get("candidate_profile_id") or ""),
            candidate_profile_revision=str(raw.get("candidate_profile_revision") or ""),
            contract_versions={str(k): str(v) for k, v in dict(raw.get("contract_versions") or {}).items()},
            fingerprints={str(k): str(v) for k, v in dict(raw.get("fingerprints") or {}).items()},
            model_provenance=dict(raw.get("model_provenance") or {}),
            strategy_provenance=dict(raw.get("strategy_provenance") or {}),
            created_at=str(raw.get("created_at") or "") or None,
            schema_version=STAGE_6_TO_7_HANDOFF_SCHEMA_VERSION,
            ranking_cv_handoff=dict(raw.get("ranking_cv_handoff")) if isinstance(raw.get("ranking_cv_handoff"), Mapping) else None,
            manual_selection=dict(raw.get("manual_selection")) if isinstance(raw.get("manual_selection"), Mapping) else None,
            handoff_fingerprint=str(raw.get("handoff_fingerprint") or "") or None,
        )


def _canonicalize_for_hash(value: Any) -> Any:
    """Canonicalize semantic payloads while preserving explicit nulls."""
    if isinstance(value, Mapping):
        return {str(key): _canonicalize_for_hash(value[key]) for key in sorted(value, key=str)}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = {_canonical_json(_canonicalize_for_hash(item)): _canonicalize_for_hash(item) for item in value}
        return [items[key] for key in sorted(items)]
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(_canonicalize_for_hash(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _handoff_payload_for_hash(payload: Mapping[str, Any]) -> dict[str, Any]:
    canonical = dict(payload)
    canonical.pop("handoff_fingerprint", None)
    return canonical


def stage_6_to_7_handoff_sha256(payload: Mapping[str, Any]) -> str:
    """Return the deterministic fingerprint for the additive Stage 6 handoff."""
    return hashlib.sha256(_canonical_json(_handoff_payload_for_hash(payload)).encode("utf-8")).hexdigest()


def validate_stage_6_to_7_handoff(
    payload: Mapping[str, Any],
    *,
    job: Mapping[str, Any] | None = None,
    profile: Mapping[str, Any] | None = None,
    require_fingerprint: bool = True,
    final_top_n: int | None = None,
) -> dict[str, Any]:
    """Validate the Stage 6 admission boundary without applying fit policy."""
    handoff = deserialize_stage_6_to_7_handoff(payload, allow_legacy=True)
    if not handoff:
        raise ValueError("handoff_missing")
    if handoff.get("schema_version") != STAGE_6_TO_7_HANDOFF_SCHEMA_VERSION:
        raise ValueError("handoff_schema_version_invalid")
    if str(handoff.get("score_status") or "") != "valid":
        raise ValueError("handoff_score_status_invalid")
    score = handoff.get("ai_score")
    if score is None or not isinstance(score, (int, float)) or isinstance(score, bool) or not math.isfinite(float(score)):
        raise ValueError("handoff_score_invalid")
    rank = handoff.get("final_rank")
    rank_limit = 15 if final_top_n is None else final_top_n
    manual_selection = handoff.get("manual_selection")
    manual_selected = isinstance(manual_selection, Mapping) and manual_selection.get("selected") is True
    if manual_selected:
        if not str(manual_selection.get("reason") or "").strip():
            raise ValueError("handoff_manual_selection_reason_missing")
        if (
            isinstance(rank_limit, bool)
            or not isinstance(rank_limit, int)
            or rank_limit < 1
            or isinstance(rank, bool)
            or not isinstance(rank, int)
            or rank <= rank_limit
        ):
            raise ValueError("handoff_final_rank_invalid")
    elif (
        isinstance(rank_limit, bool)
        or not isinstance(rank_limit, int)
        or rank_limit < 1
        or isinstance(rank, bool)
        or not isinstance(rank, int)
        or not 1 <= rank <= rank_limit
    ):
        raise ValueError("handoff_final_rank_invalid")
    admission = handoff.get("stage5_admission")
    if not isinstance(admission, Mapping) or (admission.get("admitted") is not True and str(admission.get("status") or "") not in {"admitted", "passed"}):
        raise ValueError("handoff_admission_invalid")
    for field in ("job_identity", "job_url", "candidate_profile_revision"):
        if not str(handoff.get(field) or "").strip():
            raise ValueError(f"handoff_{field}_missing")
    if not isinstance(handoff.get("jd_reference"), Mapping) or not handoff["jd_reference"]:
        raise ValueError("handoff_jd_reference_missing")
    if not isinstance(handoff.get("contract_versions"), Mapping) or not any(str(v).strip() for v in handoff["contract_versions"].values()):
        raise ValueError("handoff_contract_versions_missing")
    if not isinstance(handoff.get("model_provenance"), Mapping) or not isinstance(handoff.get("strategy_provenance"), Mapping):
        raise ValueError("handoff_provenance_missing")
    if require_fingerprint:
        fingerprint = str(handoff.get("handoff_fingerprint") or "").strip()
        if not fingerprint or fingerprint != stage_6_to_7_handoff_sha256(handoff):
            raise ValueError("handoff_fingerprint_conflict")
    if job is not None:
        job_url = str(job.get("job_url") or job.get("source_job_url") or "").strip()
        if job_url and job_url != str(handoff.get("job_url") or "").strip():
            raise ValueError("handoff_job_identity_conflict")
        expected_identity = str(job.get("canonical_job_identity") or job.get("job_identity") or job_url).strip()
        if expected_identity and expected_identity != str(handoff.get("job_identity") or "").strip() and expected_identity != str(handoff.get("job_url") or "").strip():
            raise ValueError("handoff_job_identity_conflict")
    if profile is not None:
        revision = str(runtime_profile_value(profile, "candidate_profile_revision", runtime_profile_value(profile, "revision")) or "").strip()
        if revision and revision != str(handoff.get("candidate_profile_revision") or "").strip():
            raise ValueError("handoff_profile_revision_conflict")
        profile_id = str(runtime_profile_value(profile, "candidate_profile_id") or "").strip()
        if profile_id and str(handoff.get("candidate_profile_id") or "").strip() not in {"", profile_id}:
            raise ValueError("handoff_profile_id_conflict")
    ranking_payload = handoff.get("ranking_cv_handoff")
    if isinstance(ranking_payload, Mapping):
        from fitcv.ranking_contract import ranking_cv_handoff_sha256, validate_ranking_cv_handoff
        ranking = validate_ranking_cv_handoff(ranking_payload)
        supplied = str(ranking_payload.get("handoff_fingerprint") or "").strip()
        if supplied and supplied != ranking_cv_handoff_sha256(ranking):
            raise ValueError("ranking_handoff_fingerprint_conflict")
        identity = str(ranking.get("canonical_job_identity") or "").strip()
        if identity and identity not in {str(handoff.get("job_identity") or "").strip(), str(handoff.get("job_url") or "").strip()}:
            raise ValueError("ranking_handoff_identity_conflict")
    return handoff


@dataclass(frozen=True)
class Stage6To7TechnicalFailure:
    job_identity: str
    failure_code: str
    terminal: bool
    retry_eligible: bool
    checkpoint: Mapping[str, Any]
    worker_status: Mapping[str, Any]
    scope: Mapping[str, Any]
    status: str = "handoff_contract_failed"
    schema_version: str = STAGE_6_TO_7_TECHNICAL_FAILURE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {"schema_version": self.schema_version, "status": self.status, "job_identity": self.job_identity, "failure_code": self.failure_code, "terminal": self.terminal, "retry_eligible": self.retry_eligible, "checkpoint": dict(self.checkpoint), "worker_status": dict(self.worker_status), "scope": dict(self.scope)}


def build_stage_6_to_7_failure(
    job: Mapping[str, Any] | None = None,
    *,
    failure_code: str = "handoff_missing",
    retry_eligible: bool = True,
    checkpoint: Mapping[str, Any] | None = None,
    worker_status: Mapping[str, Any] | None = None,
    scope: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    identity = str((job or {}).get("canonical_job_identity") or (job or {}).get("job_identity") or (job or {}).get("job_url") or "").strip()
    return Stage6To7TechnicalFailure(identity, str(failure_code), True, bool(retry_eligible), checkpoint or {"stage": "stage6_to_stage7_handoff", "scope": identity}, worker_status or {"status": "handoff_contract_failed", "failure_code": str(failure_code), "retry_eligible": bool(retry_eligible)}, scope or {"job_identity": identity, "handoff_fingerprint": str((job or {}).get("handoff_fingerprint") or "")}).to_dict()


def build_coverage_fingerprints(
    requirement_contract: Any = None,
    assessment_inputs: Any = None,
    evidence_compatibility: Any = None,
    retrieval_policy: Any = None,
    support_policy: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    components = {
        "requirement_contract": requirement_contract if requirement_contract is not None else kwargs.get("requirement_contract_version"),
        "assessment_inputs": assessment_inputs if assessment_inputs is not None else kwargs.get("assessment_input"),
        "evidence_compatibility": evidence_compatibility if evidence_compatibility is not None else kwargs.get("evidence_compatibility_version"),
        "retrieval_policy": retrieval_policy if retrieval_policy is not None else kwargs.get("retrieval_policy"),
        "support_policy": support_policy if support_policy is not None else kwargs.get("support_policy"),
    }
    fingerprints = {name: hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest() for name, value in components.items()}
    payload = {"schema_version": COVERAGE_FINGERPRINT_SCHEMA_VERSION, "components": components, "fingerprints": fingerprints}
    payload["fingerprint"] = hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
    return payload


def validate_coverage_fingerprints(
    payload: Mapping[str, Any],
    *,
    expected_components: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(payload, Mapping) or payload.get("schema_version") != COVERAGE_FINGERPRINT_SCHEMA_VERSION:
        raise ValueError("coverage_fingerprint_schema_invalid")
    components = payload.get("components")
    fingerprints = payload.get("fingerprints")
    if not isinstance(components, Mapping) or not isinstance(fingerprints, Mapping):
        raise ValueError("coverage_fingerprint_components_missing")
    names = ("requirement_contract", "assessment_inputs", "evidence_compatibility", "retrieval_policy", "support_policy")
    expected = {name: hashlib.sha256(_canonical_json(components.get(name)).encode("utf-8")).hexdigest() for name in names}
    if dict(fingerprints) != expected:
        raise ValueError("coverage_fingerprint_component_mismatch")
    if expected_components is not None:
        for name in names:
            if _canonical_json(components.get(name)) != _canonical_json(expected_components.get(name)):
                raise ValueError(f"coverage_fingerprint_{name}_stale")
    canonical = dict(payload)
    supplied = canonical.pop("fingerprint", None)
    if not supplied or supplied != hashlib.sha256(_canonical_json(canonical).encode("utf-8")).hexdigest():
        raise ValueError("coverage_fingerprint_mismatch")
    return dict(payload)

def build_stage_6_to_7_handoff(
    row: Mapping[str, Any],
    *,
    profile: Mapping[str, Any] | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Build the smallest lossless Stage 6 handoff without recomputing admission."""
    stage5_evidence = row.get("stage5_evidence", row.get("evidence")) or []
    qualifiers = row.get("qualifiers", row.get("requirement_qualifiers")) or []
    gaps = row.get("gaps", row.get("requirement_gaps")) or []
    confirmed_gaps = row.get("confirmed_gaps") or gaps
    confirmed_unknowns = row.get("confirmed_unknowns") or row.get("unknowns") or []
    clause_coverage = row.get("clause_coverage") or row.get("coverage") or row.get("coverage_summary") or {}
    profile_revision = row.get("candidate_profile_revision") or runtime_profile_value(
        profile or {},
        "candidate_profile_revision",
        runtime_profile_value(profile or {}, "revision"),
    )
    if not str(profile_revision or "").strip() and profile:
        profile_checksum = runtime_profile_value(profile or {}, "checksum") or canonical_candidate_checksum(dict(profile))
        profile_revision = f"checksum:{profile_checksum}"
    handoff = Stage6To7Handoff(
        job_identity=str(row.get("job_identity") or row.get("canonical_job_identity") or row.get("job_url") or row.get("raw_job_fingerprint") or ""),
        job_url=str(row.get("job_url") or ""),
        jd_reference={key: row.get(key) for key in ("job_url", "job_id", "source_job_id", "title", "company_name", "source_provider") if row.get(key) not in (None, "")},
        stage5_admission=dict(row.get("stage5_admission") or {"admitted": True, "status": "admitted", "source": "stage5_shortlist"}),
        stage5_evidence=tuple(item for item in stage5_evidence if isinstance(item, Mapping)),
        qualifiers=tuple(item for item in qualifiers if isinstance(item, Mapping)),
        gaps=tuple(item for item in gaps if isinstance(item, Mapping)),
        confirmed_gaps=tuple(item for item in confirmed_gaps if isinstance(item, Mapping)),
        confirmed_unknowns=tuple(item for item in confirmed_unknowns if isinstance(item, Mapping)),
        clause_coverage=dict(clause_coverage) if isinstance(clause_coverage, Mapping) else {},
        score_status=str(row.get("score_status") or "unscored"),
        ai_score=float(row["ai_score"]) if row.get("ai_score") is not None else None,
        baseline_rank=int(row["baseline_rank"]) if row.get("baseline_rank") is not None else None,
        final_rank=int(row["final_rank"]) if row.get("final_rank") is not None else None,
        candidate_profile_id=str(row.get("candidate_profile_id") or runtime_profile_value(profile or {}, "candidate_profile_id") or ""),
        candidate_profile_revision=str(profile_revision or ""),
        contract_versions={"ranking": str(row.get("ranking_contract_version") or row.get("ranking_policy_version") or "ranking_score_v1"), "shortlist": str(row.get("shortlist_contract_version") or row.get("admission_contract_version") or SHORTLIST_REQUIREMENT_CONTRACT_VERSION)},
        fingerprints={key: str(row.get(key) or "") for key in ("raw_job_fingerprint", "ranking_contract_fingerprint", "eligibility_policy_fingerprint") if str(row.get(key) or "")},
        model_provenance=dict(row.get("model_provenance") or {"provider": row.get("ai_provider"), "model": row.get("ai_model") or row.get("model"), "prompt_version": row.get("prompt_version")}),
        strategy_provenance=dict(row.get("strategy_provenance") or {"ranking_policy_version": row.get("ranking_policy_version"), "ranking_order_version": row.get("ranking_order_version")}),
        created_at=created_at,
        ranking_cv_handoff=dict(row.get("ranking_cv_handoff")) if isinstance(row.get("ranking_cv_handoff"), Mapping) else None,
        manual_selection=dict(row.get("manual_selection")) if isinstance(row.get("manual_selection"), Mapping) else None,
    )
    payload = handoff.to_dict()
    payload["handoff_fingerprint"] = stage_6_to_7_handoff_sha256(payload)
    return payload


def deserialize_stage_6_to_7_handoff(payload: Mapping[str, Any] | None, *, allow_legacy: bool = True) -> dict[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    return Stage6To7Handoff.from_dict(payload, allow_legacy=allow_legacy).to_dict()


ANALYSIS_CHANNEL_DEFINITIONS = {
    REQUIRED_SKILL_SUPPORT_CHANNEL: AnalysisChannelDefinition(
        channel_id=REQUIRED_SKILL_SUPPORT_CHANNEL,
        display_label="Required Skill Support",
        intended_usage="Use as grounding for concrete technical and skill claims.",
    ),
    ROLE_ALIGNMENT_CHANNEL: AnalysisChannelDefinition(
        channel_id=ROLE_ALIGNMENT_CHANNEL,
        display_label="Role Alignment",
        intended_usage="Use to shape summary positioning and headline alignment.",
    ),
    DOMAIN_ALIGNMENT_CHANNEL: AnalysisChannelDefinition(
        channel_id=DOMAIN_ALIGNMENT_CHANNEL,
        display_label="Domain Alignment",
        intended_usage="Use only for grounded business-context and domain familiarity claims.",
    ),
    RESPONSIBILITY_ALIGNMENT_CHANNEL: AnalysisChannelDefinition(
        channel_id=RESPONSIBILITY_ALIGNMENT_CHANNEL,
        display_label="Responsibility Alignment",
        intended_usage="Use to support experience bullets around similar work and outcomes.",
    ),
}

ANALYSIS_CHANNEL_IDS = tuple(ANALYSIS_CHANNEL_DEFINITIONS.keys())

ANALYSIS_CHANNEL_ALIASES = {
    "responsibility": RESPONSIBILITY_ALIGNMENT_CHANNEL,
    "domain": DOMAIN_ALIGNMENT_CHANNEL,
}


def canonical_analysis_channel_id(channel_id: str) -> str:
    normalized = str(channel_id or "").strip()
    if not normalized:
        return normalized
    return ANALYSIS_CHANNEL_ALIASES.get(normalized, normalized)


def normalize_analysis_channel_mapping(mapping: Mapping[str, Any] | None) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for raw_key, value in dict(mapping or {}).items():
        canonical_key = canonical_analysis_channel_id(str(raw_key))
        if not canonical_key:
            continue
        if canonical_key in normalized and isinstance(normalized[canonical_key], dict) and isinstance(value, Mapping):
            merged = dict(normalized[canonical_key])
            merged.update(dict(value))
            normalized[canonical_key] = merged
            continue
        normalized[canonical_key] = value
    return normalized

# Shared ingest/normalize/tracker contracts
SCRAPER_CAMEL_TO_SNAKE: dict[str, str] = {
    "jobUrl": "job_url",
    "postedTime": "posted_time",
    "publishedAt": "published_at",
    "companyName": "company_name",
    "companyUrl": "company_url",
    "companyId": "company_id",
    "applicationsCount": "applications_count",
    "contractType": "contract_type",
    "experienceLevel": "experience_level",
    "workType": "work_type",
    "posterFullName": "poster_full_name",
    "posterProfileUrl": "poster_profile_url",
    "applyUrl": "apply_url",
    "applyType": "apply_type",
}

REQUIRED_SCRAPER_FIELDS: tuple[str, ...] = (
    "jobUrl",
    "title",
    "companyName",
    "description",
    "contractType",
    "experienceLevel",
)

REQUIRED_INDEED_FIELDS: tuple[str, ...] = (
    "url",
    "title",
    "description",
)

CANONICAL_JOB_METADATA_FIELDS: tuple[str, ...] = (
    "source_provider",
    "source_job_id",
    "description_source",
    "description_complete",
)

DEFAULT_APPLICATION_STATUSES: tuple[str, ...] = (
    "applied",
    "not_applied",
    "interview",
    "rejected",
    "no_response",
)


SHORTLIST_REQUIREMENT_CONTRACT_VERSION = "requirement_occurrence_v1"
SHORTLIST_PROOF_RETRIEVAL_MODE = "shortlist_proof"
SHORTLIST_SEMANTIC_DEFERRED_REASON = "semantic_relevance_deferred_to_cv"
SHORTLIST_DECISION_ENVELOPE_VERSION = "shortlist_decision_envelope_v1"


@dataclass(frozen=True)
class RequirementOccurrence:
    occurrence_id: str
    category: str
    required: bool
    source_requirement_id: str | None
    source_span: Any
    source_wording: str
    qualifiers: Mapping[str, Any]
    compound_operator: str | None = None
    child_occurrence_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "occurrence_id": self.occurrence_id,
            "category": self.category,
            "required": self.required,
            "source_requirement_id": self.source_requirement_id,
            "source_span": self.source_span,
            "source_wording": self.source_wording,
            "qualifiers": dict(self.qualifiers),
            "compound_operator": self.compound_operator,
            "child_occurrence_ids": list(self.child_occurrence_ids),
        }


def _stable_requirement_occurrence_id(
    *,
    job_identity: str,
    category: str,
    index: int,
    source_requirement_id: str | None,
    source_span: Any,
    source_wording: str,
) -> str:
    payload = json.dumps(
        {
            "job_identity": job_identity,
            "category": category,
            "index": index,
            "source_requirement_id": source_requirement_id,
            "source_span": source_span,
            "source_wording": source_wording,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return f"req-occ:{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:20]}"


def mandatory_clause_alias_key(value: Any) -> str:
    """Compare verbatim flat aliases without merging semantically distinct clauses."""
    if isinstance(value, Mapping):
        # Match the wording emitted by add_values before considering legacy
        # fields, not another alias that the occurrence would never display.
        wording = value.get(
            "source_wording",
            value.get("value") or value.get("normalized_value") or value.get("language") or value.get("text"),
        )
        value = (
            wording or value.get("raw_text") or value.get("requirement")
            or value.get("name") or value.get("text") or value.get("canonical")
        )
    return " ".join(str(value or "").casefold().split()).rstrip(" .:;")


def _source_spans(value: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    result: list[Mapping[str, Any]] = []
    for field in ("source_span", "source_spans", "evidence"):
        spans = value.get(field)
        if isinstance(spans, Mapping):
            result.append(spans)
        elif isinstance(spans, (list, tuple)):
            result.extend(span for span in spans if isinstance(span, Mapping))
    return result


def _span_offsets(span: Mapping[str, Any]) -> tuple[int, int] | None:
    start, end = span.get("start"), span.get("end")
    return (start, end) if type(start) is int and type(end) is int and 0 <= start < end else None


@dataclass(frozen=True)
class _MandatoryClauseAlias:
    clause: Mapping[str, Any]
    witnesses: tuple[Mapping[str, Any], ...]


def _same_alias_witness(span: Mapping[str, Any], witness: Mapping[str, Any]) -> bool:
    if (span.get("source_field") or "description") != (witness.get("source_field") or "description"):
        return False
    quote = mandatory_clause_alias_key(span.get("text"))
    witness_quote = mandatory_clause_alias_key(witness.get("text"))
    offsets = _span_offsets(span)
    if offsets is not None:
        return offsets == _span_offsets(witness) and (not quote or not witness_quote or quote == witness_quote)
    return bool(quote and quote == witness_quote)


def suppressed_mandatory_clause_aliases(
    clauses: Any, *, include_verified_skill_leaves: bool = False,
) -> dict[str, list[_MandatoryClauseAlias]]:
    """Index duplicate aliases, preserving source and compound boundaries.

    Coverage can opt into verified standalone skill leaves because its typed
    assessor resolves those exact occurrence IDs; other consumers keep the
    established suppression policy.
    """
    if not isinstance(clauses, list):
        return {}
    rows = [row for row in clauses if isinstance(row, Mapping)]
    linked = {str(child) for row in rows for child in row.get("child_occurrence_ids") or []
              if isinstance(child, str)}
    parents_by_child: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        if row.get("source_grounding") != "unverified":
            for child in row.get("child_occurrence_ids") or []:
                if isinstance(child, str):
                    parents_by_child.setdefault(child, []).extend(_source_spans(row))
    aliases: dict[str, list[_MandatoryClauseAlias]] = {}
    for row in rows:
        if (
            row.get("source_grounding") == "unverified"
            or row.get("required") is False
            or row.get("compound_operator")
            or row.get("compound_child")
            or str(row.get("occurrence_id") or row.get("clause_id") or "") in linked
            or (include_verified_skill_leaves
                and row.get("source_grounding") == "verified"
                and row.get("clause_type") in {"required_skill", "technical"}
                and bool(row.get("occurrence_id")))
        ):
            keys = {
                mandatory_clause_alias_key(value)
                for value in (row.get("source_wording"), row.get("value"), row.get("normalized_value"),
                              *(span.get("text") for span in _source_spans(row)))
            }
            clause_id = str(row.get("occurrence_id") or row.get("clause_id") or "")
            alias = _MandatoryClauseAlias(row, tuple([*_source_spans(row), *parents_by_child.get(clause_id, ())]))
            for key in keys - {""}:
                aliases.setdefault(key, []).append(alias)
    return aliases


_LANGUAGE_LEVEL = re.compile(r"\b(?:[abc][12]|native|fluent|intermediate|basic)\b", re.IGNORECASE)


def is_preferred_job_language(value: Any) -> bool:
    return isinstance(value, Mapping) and (
        value.get("required") is False
        or str(value.get("requirement_type") or value.get("category") or "").strip().casefold()
        in {"preferred", "nice_to_have", "nice-to-have"}
    )


def job_language_requirements(job: Mapping[str, Any]) -> list[Any]:
    """Choose one modern or legacy source before suppression can make it empty."""
    for field in ("language_requirements", "required_languages", "languages"):
        values = job.get(field)
        if isinstance(values, list) and values:
            return values
    return []


def is_suppressed_mandatory_alias(
    value: Any, aliases: Mapping[str, list[_MandatoryClauseAlias]], *, language: bool = False,
) -> bool:
    """Suppress only exact aliases that don't carry independent scope or qualifiers."""
    if not aliases or (language and is_preferred_job_language(value)):
        return False

    record = value if isinstance(value, Mapping) else {}
    flat_spans = _source_spans(record)
    level = str(record.get("expected_level") or record.get("level") or "").strip()
    language_name = record.get("language") or record.get("name")
    keys = [mandatory_clause_alias_key(value), mandatory_clause_alias_key(record.get("normalized_value"))]
    if language:
        # Structured enrichment keeps the level separate from the language name.
        if language_name and level.casefold() not in {"", "unspecified"}:
            keys.append(mandatory_clause_alias_key(f"{language_name} {level}"))

    flat_levels = {match.casefold() for key in [*keys, level] for match in _LANGUAGE_LEVEL.findall(key)} if language else set()
    qualifiers = record.get("qualifiers")
    for key in set(keys) - {""}:
        for alias in aliases.get(key, ()):
            clause = alias.clause
            if record.get("occurrence_id") and record.get("occurrence_id") != clause.get("occurrence_id"):
                continue
            if qualifiers and qualifiers != clause.get("qualifiers"):
                continue
            clause_spans = _source_spans(clause)
            if language and flat_levels:
                clause_levels = {
                    match.casefold()
                    for text in (clause.get("source_wording"), clause.get("value"), clause.get("normalized_value"),
                                 *(span.get("text") for span in clause_spans))
                    for match in _LANGUAGE_LEVEL.findall(str(text or ""))
                }
                if flat_levels != clause_levels:
                    continue
            if not all(
                any(_same_alias_witness(span, witness) for witness in alias.witnesses)
                for span in flat_spans
                if _span_offsets(span) is not None or span.get("text")
            ):
                continue
            return True
    if language and language_name:
        # A scalar lower threshold derived from a quoted range is still the
        # same requirement, not an independent flat language fact. Preserve
        # exact source-witness suppression when a typed child retains the
        # whole range (e.g. German B2/C1, canonical expected_level=b2).
        # Never widen matching to a different range, language, or source.
        flat_range = attested_cefr_range_levels(flat_spans, str(language_name))
        if flat_range and level.casefold() in {"", "unspecified", *flat_range}:
            seen: set[int] = set()
            for group in aliases.values():
                for alias in group:
                    clause = alias.clause
                    if id(clause) in seen:
                        continue
                    seen.add(id(clause))
                    # An OR parent between levels of this same language is
                    # itself a range, not an alternative to the language.
                    # Only suppress an actual child occurrence here.
                    if clause.get("compound_child") is not True or clause.get("compound_operator"):
                        continue
                    if record.get("occurrence_id") and record.get("occurrence_id") != clause.get("occurrence_id"):
                        continue
                    if qualifiers and qualifiers != clause.get("qualifiers"):
                        continue
                    if not all(
                        any(_same_alias_witness(span, witness) for witness in alias.witnesses)
                        for span in flat_spans
                        if _span_offsets(span) is not None or span.get("text")
                    ):
                        continue
                    if attested_cefr_range_levels(_source_spans(clause), str(language_name)) == flat_range:
                        return True
    return False


def build_requirement_occurrences(
    job: Mapping[str, Any],
    *,
    job_identity: str | None = None,
) -> list[RequirementOccurrence]:
    """Adapt job-specific requirements into one stable, duplicate-safe contract."""
    identity = str(job_identity or job.get("job_url") or job.get("source_job_id") or "job").strip()
    raw_items: list[dict[str, Any]] = []
    explicit = job.get("requirement_occurrences")
    if isinstance(explicit, list):
        raw_items.extend(
            {**dict(item), "_occurrence_source": "explicit"}
            for item in explicit
            if isinstance(item, Mapping)
        )

    suppressed_aliases = suppressed_mandatory_clause_aliases(job.get("mandatory_clauses"))
    skill_aliases = suppressed_mandatory_clause_aliases(
        job.get("mandatory_clauses"), include_verified_skill_leaves=True,
    )

    # An unlocated legacy structural string list is a projection, not a second
    # requirement when the same independent typed leaf has a verified
    # source anchor. Keep structured legacy records with independent scope,
    # typed children/parents, qualifiers, and genuinely distinct occurrences.
    raw_clauses = job.get("mandatory_clauses")
    clauses = [row for row in raw_clauses if isinstance(row, Mapping)] if isinstance(raw_clauses, list) else []
    linked_structural_ids = {
        str(child) for row in clauses for child in row.get("child_occurrence_ids") or []
    }
    standalone_structural_wordings = {
        (str(row.get("clause_type")), mandatory_clause_alias_key(row))
        for row in clauses
        if row.get("clause_type") in {"education", "qualification", "certification"}
        and row.get("source_grounding") == "verified"
        and row.get("required") is True
        and bool(row.get("occurrence_id"))
        and str(row.get("occurrence_id")) not in linked_structural_ids
        and not row.get("compound_operator")
        and not row.get("compound_child")
        and not row.get("child_occurrence_ids")
        and not row.get("qualifiers")
        and any(
            span.get("source_field") == "description"
            and _span_offsets(span) is not None
            and bool(mandatory_clause_alias_key(span.get("text")))
            for span in _source_spans(row)
        )
    }

    # A legacy unnumbered mandatory row may be the exact same source
    # sentence as a typed skill, omitting only an affirmative subject/punctuation.
    # Keep distinct typed occurrences and independently scoped qualifiers.
    source = job.get("description_cleaned") or job.get("description")
    def located_skill_quote(row):
        spans = _source_spans(row)
        if len(spans) != 1 or not isinstance(source, str):
            return None
        span = spans[0]
        offsets = _span_offsets(span)
        if (span.get("source_field") != "description" or offsets is None
                or source[offsets[0]:offsets[1]] != span.get("text")):
            return None
        wording = re.sub(r"^(?:du bist|you are) ", "", mandatory_clause_alias_key(span["text"]))
        return offsets, wording

    def same_skill_wording(row, quote):
        def strip_prefix(wording):
            return re.sub(r"^(?:sicherer umgang mit|sicher in) ", "proficiency: ", wording)
        return bool(quote and strip_prefix(mandatory_clause_alias_key(row)) == strip_prefix(quote[1]))

    typed_skill_quotes = [located_skill_quote(row) for row in clauses
                         if row.get("clause_type") in {"required_skill", "technical"}
                         and row.get("occurrence_id") and row.get("occurrence_id") not in linked_structural_ids
                         and row.get("required") is True and row.get("source_grounding") == "verified"
                         and not (row.get("qualifiers") or row.get("compound_operator") or row.get("compound_child") or row.get("child_occurrence_ids"))
                         and same_skill_wording(row, located_skill_quote(row))]

    def legacy_skill_alias(row):
        if (row.get("clause_type") not in {"mandatory", "qualification"} or row.get("occurrence_id")
                or row.get("required") is not True or row.get("source_grounding") != "verified"
                or row.get("qualifiers") or row.get("compound_operator") or row.get("compound_child") or row.get("child_occurrence_ids")):
            return False
        quote = located_skill_quote(row)
        if quote is None or quote[1] != mandatory_clause_alias_key(row):
            return False
        matches = [w for w in typed_skill_quotes if w and w[1] == quote[1]
                   and w[0][0] <= quote[0][0] < quote[0][1] <= w[0][1]]
        return len(matches) == 1

    source_attested = source_attested_skill_mode(job)
    source_root_quotes = [
        quote for row in clauses
        if row.get("occurrence_id") and row.get("source_grounding") == "verified"
        and row.get("required") is True and not row.get("compound_child")
        and (quote := exact_clause_quote(row, source or ""))
    ] if source_attested else []

    # A plain qualification string can also be the legacy projection of a
    # uniquely located education/mandatory clause. Preserve genuinely distinct
    # typed records and ambiguous source scope; only suppress a generic string
    # with exactly matching unqualified wording and an exact source witness.
    generic_qualification_aliases: dict[str, int] = {}
    if not source_attested and isinstance(source, str):
        clause_wording_counts = Counter(mandatory_clause_alias_key(row) for row in clauses)
        for row in clauses:
            quote = exact_clause_quote(row, source)
            key = mandatory_clause_alias_key(row)
            if (key and quote and source.count(quote) == 1
                    and clause_wording_counts[key] == 1
                    and row.get("clause_type") in {"education", "mandatory"}
                    and (row.get("occurrence_id") or (
                        row.get("clause_type") == "mandatory"
                        and mandatory_clause_alias_key(quote) == key
                        and row.get("clause_id") == hashlib.sha256(
                            f"mandatory\0{row.get('value')}".encode("utf-8")
                        ).hexdigest()[:16]))
                    and row.get("required") is True
                    and row.get("source_grounding") == "verified"
                    and row.get("occurrence_id") not in linked_structural_ids
                    and not (row.get("compound_operator") or row.get("compound_child")
                             or row.get("child_occurrence_ids") or row.get("qualifiers"))):
                generic_qualification_aliases[key] = generic_qualification_aliases.get(key, 0) + 1

    def add_values(values: Any, category: str, default_source: str) -> None:
        if not isinstance(values, list):
            return
        for value in values:
            if default_source == "mandatory_clause":
                if isinstance(value, Mapping) and (
                    value.get("source_grounding") == "unverified" or value.get("required") is False
                    or legacy_skill_alias(value)
                ):
                    continue
            elif (source_attested and default_source in {"education", "qualification", "certification"}
                  and isinstance(value, str) and any(literal_skill_mention(quote, value) for quote in source_root_quotes)):
                # The flat compatibility text is an exact substring of an
                # already verified root, not an independent candidate fact.
                continue
            elif (default_source == "qualification" and isinstance(value, str)
                  and generic_qualification_aliases.get(mandatory_clause_alias_key(value)) == 1):
                continue
            elif (default_source in {"education", "qualification", "certification"}
                  and isinstance(value, str) and mandatory_clause_alias_key(value)
                  and (default_source, mandatory_clause_alias_key(value)) in standalone_structural_wordings):
                continue
            elif default_source in {"required_skill", "education", "qualification", "certification", "technical",
                                    "other_requirement", "language"}:
                if is_suppressed_mandatory_alias(
                    value, skill_aliases if default_source in {"required_skill", "technical"} else suppressed_aliases,
                    language=default_source == "language",
                ):
                    continue
            if isinstance(value, Mapping):
                item = dict(value)
                item.setdefault("_occurrence_source", default_source)
                item.setdefault("category", category)
                if default_source == "language" and is_preferred_job_language(item):
                    item["category"] = "preferred"
                item.setdefault(
                    "source_wording",
                    item.get("value")
                    or item.get("normalized_value")
                    or item.get("language")
                    or item.get("text")
                    or "",
                )
                if item.get("source_span") is None and item.get("source_spans") is not None:
                    item["source_span"] = item.get("source_spans")
            else:
                item = {
                    "category": category,
                    "source_wording": str(value),
                    "_occurrence_source": default_source,
                }
            if not item.get("source_requirement_id"):
                item["source_requirement_id"] = str(
                    item.get("requirement_id") or item.get("clause_id") or ""
                ).strip()
            if not item.get("source_requirement_id"):
                wording = str(
                    item.get("source_wording")
                    or item.get("raw_text")
                    or item.get("name")
                    or ""
                ).strip()
                if default_source in {"required_skill", "preferred_skill"} and wording:
                    canonical = (
                        str(item.get("canonical") or wording)
                        .strip()
                        .casefold()
                        .replace("-", "_")
                        .replace(" ", "_")
                    )
                    item["source_requirement_id"] = f"{default_source}:{canonical}"
                else:
                    item["source_requirement_id"] = default_source
            raw_items.append(item)

    if not source_attested:
        add_values(job.get("required_skill_entities"), "required", "required_skill")
        if not job.get("required_skill_entities"):
            add_values(job.get("required_skills") or job.get("required_skills_canonical"), "required", "required_skill")
    add_values(job.get("responsibility_entities") or job.get("responsibilities"), "duties", "responsibility")
    add_values(job.get("mandatory_clauses"), "required", "mandatory_clause")
    add_values(job_language_requirements(job), "required", "language")
    add_values(
        job.get("education_requirements") or job.get("required_education") or job.get("education"),
        "required",
        "education",
    )
    add_values(
        job.get("qualification_requirements") or job.get("required_qualifications") or job.get("qualifications"),
        "required",
        "qualification",
    )
    add_values(
        job.get("certification_requirements") or job.get("required_certifications") or job.get("certifications"),
        "required",
        "certification",
    )
    if not source_attested:
        add_values(job.get("technical_requirements") or job.get("required_technical_skills"), "required", "technical")
    add_values(job.get("preferred_skill_entities"), "preferred", "preferred_skill")
    if not job.get("preferred_skill_entities"):
        add_values(job.get("preferred_skills") or job.get("preferred_skills_canonical"), "preferred", "preferred_skill")
    add_values(job.get("other_requirements"), "required", "other_requirement")

    occurrences: list[RequirementOccurrence] = []
    occurrence_sources: list[str] = []
    compound_member_ids = {
        str(child) for raw in raw_items for child in raw.get("child_occurrence_ids") or []
        if isinstance(child, str)
    }
    for index, raw in enumerate(raw_items):
        category = str(raw.get("category") or "required").strip().lower()
        if category in {"must_have", "must-have", "required_skill", "mandatory"}:
            category = "required"
        elif category in {"responsibility", "responsibilities", "duty"}:
            category = "duties"
        elif category in {"nice_to_have", "nice-to-have", "preferred_skill"}:
            category = "preferred"
        elif category in {
            "education", "qualification", "qualifications", "certification",
            "certifications", "language", "technical", "mandatory_clause",
            "other_requirement",
        }:
            category = "required"
        wording = str(
            raw.get("source_wording")
            or raw.get("raw_text")
            or raw.get("requirement")
            or raw.get("name")
            or raw.get("text")
            or ""
        ).strip()
        source_id = str(raw.get("source_requirement_id") or raw.get("requirement_id") or "").strip() or None
        source_span = raw.get("source_span")
        qualifiers = raw.get("qualifiers") if isinstance(raw.get("qualifiers"), Mapping) else {}
        compound_operator = str(raw.get("compound_operator") or raw.get("operator") or "").strip().upper() or None
        children = tuple(str(value).strip() for value in raw.get("child_occurrence_ids") or [] if str(value).strip())
        occurrence_id = str(raw.get("occurrence_id") or "").strip() or _stable_requirement_occurrence_id(
            job_identity=identity,
            category=category,
            index=index,
            source_requirement_id=source_id,
            source_span=source_span,
            source_wording=wording,
        )
        occurrences.append(
            RequirementOccurrence(
                occurrence_id=occurrence_id,
                category=category,
                required=bool(raw.get("required", category != "preferred")),
                source_requirement_id=source_id,
                source_span=source_span,
                source_wording=wording,
                qualifiers=dict(qualifiers),
                compound_operator=compound_operator,
                child_occurrence_ids=children,
            )
        )
        occurrence_sources.append(str(raw.get("_occurrence_source") or "explicit"))
    # Extraction and enrichment can expose the same clause through multiple
    # adapters. Collapse only records with matching authoritative identity/span
    # and qualifiers; repeated wording at distinct source spans remains distinct.
    deduplicated: list[RequirementOccurrence] = []
    seen_occurrence_ids: set[str] = set()
    seen_sources: list[tuple[str, str, str, str, str, str]] = []
    for occurrence, occurrence_source in zip(occurrences, occurrence_sources, strict=True):
        span_key = (
            json.dumps(
                occurrence.source_span,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                default=str,
            )
            if occurrence.source_span is not None
            else ""
        )
        qualifiers_key = json.dumps(occurrence.qualifiers, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
        wording_key = " ".join(occurrence.source_wording.casefold().split())
        identity_key = occurrence.source_requirement_id or ""
        if identity_key in {
            "responsibility", "mandatory_clause", "language", "education",
            "qualification", "certification", "technical", "other_requirement",
        }:
            identity_key = ""
        duplicate = occurrence.occurrence_id in seen_occurrence_ids
        if (
            not duplicate
            and not occurrence.compound_operator
            and occurrence.occurrence_id not in compound_member_ids
            and (identity_key or span_key)
        ):
            for prior_identity, prior_span, prior_category, prior_qualifiers, prior_wording, prior_source in seen_sources:
                same_identity = bool(
                    identity_key
                    and identity_key == prior_identity
                    and (not span_key or not prior_span or span_key == prior_span)
                )
                same_span = bool(span_key and span_key == prior_span)
                same_unlocated_wording = bool(
                    wording_key
                    and wording_key == prior_wording
                    and (occurrence_source != "explicit" or prior_source != "explicit")
                    and not (identity_key and prior_identity and identity_key != prior_identity)
                    and not (span_key and prior_span and span_key != prior_span)
                )
                if (
                    (same_identity or same_span or same_unlocated_wording)
                    and occurrence.category == prior_category
                    and qualifiers_key == prior_qualifiers
                ):
                    duplicate = True
                    break
        if duplicate:
            continue
        deduplicated.append(occurrence)
        seen_occurrence_ids.add(occurrence.occurrence_id)
        seen_sources.append(
            (identity_key, span_key, occurrence.category, qualifiers_key, wording_key, occurrence_source)
        )
    return deduplicated
