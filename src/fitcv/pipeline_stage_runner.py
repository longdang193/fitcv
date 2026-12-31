"""@meta
name: pipeline_stage_runner
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.location-language-eligibility
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Execute isolated pipeline stage runner helpers used by orchestrator.
inputs:
  - Pipeline state, config, and stage dependency callbacks
outputs:
  - Mutated pipeline state and stage side effects
lifecycle:
  - status: active
"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping

from fitcv.trace_context import local_trace_scope
from fitcv.candidate import flatten_rankable_skills
from fitcv.fit_factors import build_candidate_fit_context
from fitcv.config import (
    resolve_retrieval_strategy,
    resolve_shortlist_policy,
    resolve_shortlist_shadow_enabled,
    resolve_shortlist_strategy,
)
from fitcv.ai_score import (
    build_ranking_input_diagnostics,
    build_ranking_job_input,
    ranking_candidate_facts_fingerprint,
)
from fitcv.evidence import (
    _assess_requirement_support,
    _cv_analysis_policy_settings,
    _semantic_runtime_state,
    _semantic_alignment_settings,
    build_evidence_projection,
    build_required_skill_descriptors,
    resolve_experience_evidence_mode,
    retrieve_evidence_bundle,
)
from fitcv.pipeline_stages.common import extract_job_url, job_identity_keys, primary_job_identity_key
from fitcv.embeddings import embed_shadow_evaluation_pool
from fitcv.embeddings import build_embedding_contract_fingerprint, get_embedding_backend
from fitcv.shortlist_progress import ShortlistProgress
from fitcv.shortlist_structural_proof import StructuralSkillProof
from fitcv.rule_filter import (
    SHORTLIST_ELIGIBILITY_POLICY_VERSION,
    resolve_global_prefilter_settings,
    shortlist_filter_disposition,
)
from fitcv.ranking_contract import (
    ranking_order_for_policy,
    SCORE_STATUS_INVALID,
    SCORE_STATUS_UNSCORED,
    SCORE_STATUS_VALID,
    normalize_score_state,
    ranking_score_result_counts,
)
from fitcv.contracts import (
    SHORTLIST_PROOF_RETRIEVAL_MODE,
    build_coverage_fingerprints,
    build_stage_6_to_7_handoff,
    validate_coverage_fingerprints,
)
from fitcv.runtime_routing import resolve_llm_routing
from fitcv.semantic_snapshot import compile_semantic_policy, semantic_policy_content_fingerprint
from fitcv.vector_search import VECTOR_RETRIEVAL_STRATEGY
from fitcv.shortlist_selection import (
    ADMISSION_CAPACITY,
    DEFAULT_MAX_ASSESSMENT_ATTEMPTS,
    build_requirement_occurrences,
    build_evidence_manifest,
    is_explicit_student_or_entry_level_role,
    iter_scoped_evidence_states,
    shortlist_assessment_job_inputs,
)

def _reuse_stage_enabled(config: dict[str, Any], stage: str) -> bool:
    reuse_block = dict(config.get("reuse") or {})
    stage_block = dict(reuse_block.get(str(stage or "").strip()) or {})
    return bool(stage_block.get("enabled", True))


def _annotate_ranking_evidence_from_shortlist_coverage(
    evidence: list[dict[str, Any]], coverage: Mapping[str, Any] | None
) -> list[dict[str, Any]]:
    """Carry current Stage 5 assessments onto the matching evidence sent to Ranking."""
    state_to_status = {"S": "supported", "P": "partial", "U": "unverified", "E": "unsupported"}
    by_evidence_id: dict[str, dict[str, dict[str, Any]]] = {}
    severity = {"S": 0, "P": 1, "U": 2, "E": 3}
    for _, state in iter_scoped_evidence_states(coverage):
        occurrence_id = str(state.get("occurrence_id") or "").strip()
        requirement = str(state.get("source_wording") or state.get("requirement") or "").strip()
        if not occurrence_id or not requirement:
            continue
        for finding in state.get("evidence_findings") or []:
            if not isinstance(finding, Mapping):
                continue
            evidence_id = str(finding.get("evidence_id") or "").strip()
            state_code = str(finding.get("state") or "").strip().upper()
            if not evidence_id or state_code not in state_to_status:
                continue
            assessment = {
                "requirement": requirement,
                "category": str(state.get("category") or ""),
                "canonical_match": True,
                "coverage_state": state_code,
                "qualifier_status": "contradicted" if finding.get("contradiction") else state_to_status[state_code],
                "contradiction": bool(finding.get("contradiction")),
                "qualifier_failure": bool(finding.get("qualifier_failure")),
                "unmet_qualifiers": list(finding.get("unmet_qualifiers") or []),
            }
            item_assessments = by_evidence_id.setdefault(evidence_id, {})
            previous = item_assessments.get(occurrence_id)
            if previous is not None:
                # A shared leaf can belong to multiple scopes. Keep the more
                # conservative verdict and don't discard either scope's caveats.
                for flag in ("contradiction", "qualifier_failure"):
                    assessment[flag] |= previous[flag]
                assessment["unmet_qualifiers"] = list(dict.fromkeys(
                    [*previous["unmet_qualifiers"], *assessment["unmet_qualifiers"]]
                ))
                state_code = max(previous["coverage_state"], state_code, key=severity.__getitem__)
                assessment["coverage_state"] = state_code
                assessment["qualifier_status"] = (
                    "contradicted" if assessment["contradiction"] else state_to_status[state_code]
                )
            item_assessments[occurrence_id] = assessment
    if not by_evidence_id:
        return evidence
    annotated: list[dict[str, Any]] = []
    for item in evidence:
        evidence_id = str(item.get("evidence_id") or "").strip()
        assessments = by_evidence_id.get(evidence_id)
        if assessments:
            projected = dict(item)
            projected["requirement_assessments"] = {
                **(
                    dict(projected.get("requirement_assessments"))
                    if isinstance(projected.get("requirement_assessments"), Mapping)
                    else {}
                ),
                **assessments,
            }
            annotated.append(projected)
        else:
            annotated.append(item)
    return annotated


def prepare_ranking_job_input(
    job: dict[str, Any],
    profile: dict[str, Any],
    profile_evidence_pool: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    candidate_facts_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Annotate the projected pool, then let the ranking input builder select once."""
    coverage = job.get("coverage") or job.get("coverage_summary")
    evidence = _annotate_ranking_evidence_from_shortlist_coverage(
        profile_evidence_pool, coverage if isinstance(coverage, Mapping) else None
    )
    return build_ranking_job_input(
        job, {**profile, "_projected_evidence_pool": evidence}, config,
        candidate_facts_fingerprint=candidate_facts_fingerprint,
    )


def _filter_ranking_language_evidence(coverage: Mapping[str, Any], items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Keep proof linked to core occurrences; a shared evidence ID is not a scope."""
    states = coverage.get("states") or []
    all_states = [state for state in [*states, *(coverage.get("compound_diagnostics") or [])] if isinstance(state, Mapping)]
    language_ids = {str(state.get("occurrence_id")) for state in all_states
                    if state.get("category") == "ranking_only_language" and state.get("occurrence_id")}
    core_ids = {str(state.get("occurrence_id")) for state in all_states
                if state.get("category") != "ranking_only_language" and state.get("occurrence_id")}
    # A generic source ID is safe to remove only if every matching occurrence
    # belongs to the delegated ranking scope. Never filter by evidence_id: the
    # same candidate evidence can be attached to a genuine core occurrence.
    language_sources = {str(state.get("source_requirement_id")) for state in all_states
                        if state.get("category") == "ranking_only_language" and state.get("source_requirement_id")}
    core_sources = {str(state.get("source_requirement_id")) for state in all_states
                    if state.get("category") != "ranking_only_language" and state.get("source_requirement_id")}
    language_refs = language_ids | (language_sources - core_sources - core_ids)
    def linked_to_language_only(item):
        explicit = {str(item[key]).strip() for key in ("occurrence_id", "requirement_instance_id") if item.get(key)}
        if explicit:
            return bool(explicit & language_refs) and not bool(explicit & core_ids)
        requirement_id = str(item.get("requirement_id") or "").strip()
        if requirement_id in language_ids or requirement_id in core_ids:
            return requirement_id in language_ids
        references = {str(item[key]).strip() for key in ("requirement_id", "source_requirement_id") if item.get(key)}
        if references:
            return bool(references & language_refs) and not bool(references & (core_ids | core_sources))
        related = {str(value).strip() for key in ("requirement_ids", "canonical_requirement_ids", "supported_requirement_ids")
                   for value in (item[key] if isinstance(item.get(key), (list, tuple, set)) else [item.get(key)]) if value}
        return bool(related) and related <= language_refs
    return [dict(item) for item in items if isinstance(item, Mapping) and not linked_to_language_only(item)]


def _stage5_evidence_payload(
    row: Mapping[str, Any], evidence_items: list[dict[str, Any]]
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, Any],
]:
    """Carry admission evidence and final clause outcomes into Stage 6."""
    coverage = row.get("coverage") or row.get("coverage_summary") or {}
    source_items = evidence_items or [dict(item) for item in row.get("requirement_coverage") or [] if isinstance(item, Mapping)]
    states = coverage.get("states") or []
    evidence = _filter_ranking_language_evidence(coverage, source_items)
    qualifiers = [
        item for item in evidence
        if str(item.get("qualifier_status") or "").strip()
    ]
    gaps = [
        dict(state)
        for state in states
        if isinstance(state, Mapping)
        and state.get("category") not in {"ranking_only_language", "job_condition"}
        and (str(state.get("state") or "") == "E" or state.get("contradiction") or state.get("qualifier_failure"))
    ]
    unknowns = [
        dict(state)
        for state in states
        if isinstance(state, Mapping) and state.get("category") not in {"ranking_only_language", "job_condition"}
        and str(state.get("state") or "") == "U"
    ]
    projected_coverage = dict(coverage)
    projected_coverage["evidence_manifest"] = build_evidence_manifest(evidence)
    return evidence, qualifiers, gaps, unknowns, projected_coverage


def _shortlist_assessment_policy(config: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    settings = dict(config)
    semantic_policy = settings.get("semantic_policy")
    # Match the evidence resolver's precedence for precompiled policies.
    if isinstance(semantic_policy, dict):
        policy_fingerprint = semantic_policy_content_fingerprint(semantic_policy)
    else:
        policy_fingerprint = compile_semantic_policy(settings)["policy_fingerprint"]
    return {
        "assessment_version": "per_evidence_v23",
        "execution_mode": SHORTLIST_PROOF_RETRIEVAL_MODE,
        "strategy": resolve_retrieval_strategy(settings),
        "top_k": 3,
        "experience_evidence_mode": resolve_experience_evidence_mode(settings),
        "semantic_alignment": _semantic_alignment_settings(settings),
        "semantic_policy_fingerprint": policy_fingerprint,
        "embedding_contract": build_embedding_contract_fingerprint(settings),
        "selection_policy": _cv_analysis_policy_settings(settings),
    }, resolve_shortlist_policy(settings, strategy="core_pareto_evidence_v1")


def _coverage_fingerprint_components(
    job: Mapping[str, Any],
    identity: str,
    profile: Mapping[str, Any],
    evidence_projection: Mapping[str, Any],
    config: Mapping[str, Any],
    evidence: list[Mapping[str, Any]],
    *,
    assessment_policy: tuple[dict[str, Any], str] | None = None,
) -> dict[str, Any]:
    retrieval_policy, support_policy = assessment_policy or _shortlist_assessment_policy(config)
    return {
        "requirement_contract": "requirement_occurrence_v1",
        "assessment_inputs": {
            **shortlist_assessment_job_inputs(job, identity),
            "candidate_profile_revision": str(profile.get("revision") or ""),
            "evidence_projection_fingerprint": str(evidence_projection.get("fingerprint") or ""),
        },
        "evidence_compatibility": [
            {
                key: item.get(key)
                for key in (
                    "occurrence_id",
                    "evidence_id",
                    "evidence_revision",
                    "revision",
                    "content_hash",
                    "evidence_content_hash",
                    "projection_version",
                )
            }
            for item in evidence
            if isinstance(item, Mapping)
        ],
        "retrieval_policy": {
            **retrieval_policy,
            "observed_semantic_provenance": job.get("semantic_retrieval_provenance"),
        },
        "support_policy": support_policy,
    }


def _semantic_retrieval_provenance(bundle: Mapping[str, Any]) -> dict[str, Any]:
    alignment = bundle.get("semantic_alignment")
    if not isinstance(alignment, Mapping):
        return {"requested_enabled": False, "enabled": False, "status": "not_reported"}
    backend = alignment.get("embedding_backend")
    return {
        "requested_enabled": bool(alignment.get("requested_enabled")),
        "enabled": bool(alignment.get("enabled")),
        **({"execution_mode": alignment["execution_mode"]} if alignment.get("execution_mode") else {}),
        "disabled_reason": alignment.get("disabled_reason"),
        **({"embedding_failure_reason": alignment["embedding_failure_reason"]}
           if alignment.get("embedding_failure_reason") else {}),
        "refreshable_degradation": bool(alignment.get("refreshable_degradation")),
        "lexical_fallback_channels": sorted(str(value) for value in alignment.get("lexical_fallback_channels", [])),
        "embedding_backend": {
            key: backend.get(key)
            for key in ("backend_id", "configured_model", "dimension", "model_revision", "preprocessing_version", "contract_fingerprint")
        } if isinstance(backend, Mapping) else {},
    }


def _semantic_provenance_is_degraded(provenance: Any) -> bool:
    if not isinstance(provenance, Mapping) or not provenance.get("requested_enabled"):
        return False
    if "refreshable_degradation" in provenance:
        return bool(provenance.get("refreshable_degradation"))
    # Older persisted provenance predates the transient/deterministic distinction.
    return bool(
        not provenance.get("enabled")
        or provenance.get("disabled_reason")
        or provenance.get("lexical_fallback_channels")
    )


def _coverage_is_complete(
    coverage: Mapping[str, Any], evidence: list[Mapping[str, Any]], job: Mapping[str, Any] | None = None
) -> bool:
    if "states" not in coverage:
        return False
    states = coverage.get("states") or []
    if not isinstance(states, list):
        return False
    items = [item for item in evidence if isinstance(item, Mapping)]
    if (
        bool(coverage.get("failure_derived"))
        or coverage.get("assessment_complete") is False
        or bool(coverage.get("assessment_failed"))
        or bool(coverage.get("retrieval_failed"))
        or bool(coverage.get("provider_failure"))
    ):
        return False
    if any(
        bool(
            item.get("failure_derived")
            or item.get("assessment_failed")
            or item.get("retrieval_failed")
            or item.get("provider_failure")
        )
        for item in items
    ):
        return False
    if job is not None:
        expected = {
            occurrence.occurrence_id
            for occurrence in build_requirement_occurrences(
                job, job_identity=str(job.get("canonical_job_identity") or job.get("job_url") or "")
            )
        }
        actual = [
            str(state.get("occurrence_id") or "").strip()
            for state in states
            if isinstance(state, Mapping)
        ]
        if (
            len(actual) != len(states)
            or len(actual) != len(set(actual))
            or set(actual) != expected
        ):
            return False
    return all(
        isinstance(state, Mapping)
        and state.get("assessment_complete") is not False
        and not bool(state.get("failure_derived"))
        and not bool(state.get("assessment_failed"))
        and not bool(state.get("retrieval_failed"))
        and not bool(state.get("provider_failure"))
        for state in states
    )


def _classify_assessment_exception(exc: Exception) -> tuple[bool, bool, str]:
    """Return (is_structural, is_unsupported, reason) for an assessment failure."""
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


def requirement_shortlist_progress(
    reporter: Any | None, config: dict[str, Any], jobs: list[dict[str, Any]]
) -> ShortlistProgress:
    # Requirement-aware assessment performs no remote relevance retrieval;
    # vector-only legacy strategies still report their actual embedding backend.
    return ShortlistProgress(reporter, len(jobs), "lexical")


def run_tracked_vector_shortlist(
    profile: dict[str, Any],
    passed_jobs: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    strategy: str,
    top_n: int,
    reporter: Any | None,
    embed_jobs: Callable[..., Any],
    run_vector_search: Callable[..., Any],
    cancellation_check: Callable[[], bool] | None = None,
    cancellation_error_cls: type[Exception] = RuntimeError,
) -> dict[str, Any]:
    uses_vectors = strategy != "lexical_v1"
    backend = get_embedding_backend(config) if uses_vectors else "lexical"
    with ShortlistProgress(reporter, len(passed_jobs), backend) as progress:
        retrieval_config = {**config, "_shortlist_progress": progress} if reporter is not None else config
        if uses_vectors:
            embed_jobs(passed_jobs, retrieval_config)
            if cancellation_check is not None and cancellation_check():
                raise cancellation_error_cls("Cancelled during shortlist embedding")
        result = run_vector_search(
            profile,
            [str(job.get("job_url") or "") for job in passed_jobs],
            retrieval_config,
            top_n=top_n,
            structured_jobs=passed_jobs,
            requested_strategy=strategy,
        )
        progress.processed = len(passed_jobs)
        diagnostics = result.get("diagnostics") or {}
        if uses_vectors and diagnostics.get("fallback_used") and diagnostics.get("effective_strategy") == "lexical_v1":
            progress.lexical_fallback()
        return result


def _execute_requirement_aware_shortlist_stage(
    *,
    run_id: str,
    state: dict[str, Any],
    profile: dict[str, Any],
    passed_jobs: list[dict[str, Any]],
    config: dict[str, Any],
    reporter: Any | None,
    pipeline_store: Any,
    cancellation_check: Callable[[], bool] | None = None,
    cancellation_error_cls: type[Exception] = RuntimeError,
    persist: bool = True,
    reassess_fn: Callable[[dict[str, Any], list[dict[str, Any]], int], Any] | None = None,
    max_attempts: int = DEFAULT_MAX_ASSESSMENT_ATTEMPTS,
    capacity: int | None = None,
    progress: ShortlistProgress | None = None,
) -> tuple[list[dict[str, Any]], str, dict[str, Any], dict[str, Any]]:
    from fitcv.shortlist_selection import (
        build_requirement_aware_rows,
        select_requirement_aware_jobs,
        shadow_rejected_derived_coverage,
    )

    def raise_if_cancelled() -> None:
        if cancellation_check is not None and cancellation_check():
            raise cancellation_error_cls("Cancelled during evidence retrieval")

    retrieval_config = {**config, "_shortlist_assessment": True}
    if cancellation_check is not None:
        retrieval_config["_embedding_cancellation_event"] = cancellation_check
    if progress is not None and progress.reporter is not None:
        retrieval_config["_shortlist_progress"] = progress
    semantic_runtime_state = state.get("_semantic_runtime_state")
    if not isinstance(semantic_runtime_state, dict):
        semantic_runtime_state = _semantic_runtime_state()
        state["_semantic_runtime_state"] = semantic_runtime_state
    if progress is not None:
        progress.bind_embedding_counts(semantic_runtime_state)

    def report_fallback(bundle: Mapping[str, Any]) -> None:
        alignment = bundle.get("semantic_alignment")
        if progress is not None and isinstance(alignment, Mapping) and alignment.get("lexical_fallback_channels"):
            progress.lexical_fallback(alignment.get("embedding_failure_reason"))

    def scoped_skill_descriptors(job: dict[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
        # Only grounded groups can request a qualifier check. Reuse the
        # existing skill-specific fragment assessor rather than treating a
        # role's total duration, or a leaf's generic status, as scoped proof.
        if not any(
            row.get("compound_operator") and row.get("qualifiers")
            for row in job.get("mandatory_clauses") or [] if isinstance(row, Mapping)
        ):
            return {}
        occurrences = {row.occurrence_id: row for row in build_requirement_occurrences(job)}
        leaves = {
            str(row["source_requirement_id"]): row
            for row in build_required_skill_descriptors(job, config)
            if row.get("source_requirement_id")
        }
        descriptors: dict[str, dict[str, dict[str, Any]]] = {}
        for group in occurrences.values():
            qualifiers = {key: value for key, value in group.qualifiers.items() if key not in {"parts", "required_parts"}}
            if not group.child_occurrence_ids or not qualifiers:
                continue
            remaining = list(group.child_occurrence_ids)
            seen = set()
            while remaining:
                child_id = remaining.pop()
                if child_id in seen or child_id not in occurrences:
                    continue
                seen.add(child_id)
                remaining.extend(occurrences[child_id].child_occurrence_ids)
                if child_id in leaves and not occurrences[child_id].child_occurrence_ids:
                    descriptors.setdefault(child_id, {})[group.occurrence_id] = {
                        **leaves[child_id], "qualifiers": qualifiers
                    }
        return descriptors

    def assessment_rows(
        items: Iterable[Mapping[str, Any]],
        *,
        allowed_occurrence_ids: set[str] | None = None,
        scoped_descriptors: dict[str, dict[str, dict[str, Any]]] | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for item in items:
            evidence_id = str(item.get("evidence_id") or "").strip()
            assessments = item.get("requirement_assessments")
            if not isinstance(assessments, Mapping):
                continue
            for requirement_id, assessment in assessments.items():
                if not isinstance(assessment, Mapping):
                    continue
                occurrence_id = str(requirement_id or "").strip()
                if not occurrence_id or (
                    allowed_occurrence_ids is not None
                    and occurrence_id not in allowed_occurrence_ids
                ):
                    continue
                qualifier_status = str(assessment.get("qualifier_status") or "").strip().casefold()
                qualified_support = bool(assessment.get("qualified_support"))
                attributable_partial = not assessment.get("shared_source_scope_unverified") and bool(
                    assessment.get("canonical_match")
                    or assessment.get("attributable_support")
                    or assessment.get("partial_capability")
                )
                explicitly_reviewed_negative = bool(
                    assessment.get("reviewed") is True
                    and (
                        assessment.get("no_support") is True
                        or qualifier_status in {"unsupported", "no_support", "absent"}
                    )
                )
                if assessment.get("no_canonical_match") is True:
                    # The item was in the job-wide pool, but the per-skill
                    # assessor actually found no match. Do not cite it as
                    # relevant to an unrelated requirement.
                    continue
                if qualified_support:
                    support_status, reviewed = "supported", True
                elif attributable_partial:
                    support_status, reviewed = "partial", True
                elif explicitly_reviewed_negative:
                    support_status, reviewed = "unsupported", True
                else:
                    support_status, reviewed = "relevant_unverified", False
                row = {
                    "occurrence_id": occurrence_id,
                    "requirement_id": occurrence_id,
                    "support_status": support_status,
                    "qualifier_status": assessment.get("qualifier_status"),
                    "evidence_id": evidence_id or None,
                    "reviewed": reviewed,
                    "retryable": assessment.get("retryable") is True,
                    "contradiction": qualifier_status == "contradicted",
                    "provenance_grade": 2,
                }
                for key in ("supports_parts", "covered_parts", "required_parts"):
                    if isinstance(assessment.get(key), (list, tuple, set)):
                        row[key] = list(assessment[key])
                if row.get("supports_parts") or row.get("covered_parts"):
                    row["part_support_statuses"] = [
                        assessment[key]
                        for key in ("support_status", "support_state", "coverage_state", "selected_support")
                        if isinstance(assessment.get(key), str)
                    ]
                scoped = (scoped_descriptors or {}).get(occurrence_id)
                if scoped and (qualified_support or attributable_partial):
                    row["group_qualifier_assessments"] = {
                        group_id: _assess_requirement_support(item, descriptor, config)
                        for group_id, descriptor in scoped.items()
                    }
                row.update(
                    {
                        key: item.get(key)
                        for key in (
                            "evidence_revision",
                            "revision",
                            "content_hash",
                            "evidence_content_hash",
                            "projection_version",
                        )
                        if item.get(key) not in (None, "")
                    }
                )
                rows.append(row)
        return rows

    # Match only complete, unqualified enrollment statements on verified
    # education leaves. The source span must independently say the same thing.
    student_label = r"student(?:in|:in|/in|\*in)?"
    enrolled_label = r"(?:eingeschriebene|immatrikulierte)(?:r|:r|/r|\*r)?"
    university = r"(?:hochschule|universit\u00e4t|uni)"
    enrollment_pattern = re.compile(
        r"(?:currently enrolled (?:university student|student|as a student|in a degree program(?:me)?|"
        r"at a (?:university|college)(?: or (?:university|college))?)|"
        r"(?:currently )?enrolled university student|"
        r"currently enrolled at a university; any field of study (?:is eligible|can apply)|"
        rf"{enrolled_label} {student_label}(?: an einer {university}(?: oder {university})?| \(universit\u00e4t oder hochschule\))?|"
        r"eingeschriebene studentin oder eingeschriebener student|"
        rf"als {student_label} eingeschrieben sein|"
        r"als studentin oder student eingeschrieben sein|"
        rf"immatrikulation als {student_label}|"
        rf"(?:aktuell )?an einer {university}(?:(?: oder |/ ?){university})? "
        r"(?:immatrikuliert|eingeschrieben)(?: sein)?|"
        rf"(?:aktuelle )?immatrikulation an einer {university}(?: oder {university})?|"
        rf"immatrikuliert an einer {university}|"
        r"laufendes studium|currently studying|currently pursuing a degree|"
        r"(?:du befindest dich )?im studium, (?:egal welcher fachrichtung|fachrichtung beliebig)|"
        r"sind sie im moment immatrikuliert\?)",
        re.IGNORECASE,
    )

    def simple_enrollment_statement(value: Any) -> bool:
        text = " ".join(str(value or "").split()).casefold().rstrip(".")
        text = re.sub(r"^(?:du bist|sie sind|you are) ", "", text)
        text = re.sub(r" \((?:m/w/d|w/m/d|d/m/w|alle geschlechter)\)$", "", text)
        return bool(enrollment_pattern.fullmatch(text))

    def field_enrollment_options(value: Any) -> tuple[str, ...]:
        """Only explicit current-study alternatives, never comparable-field guesses."""
        text = " ".join(str(value or "").casefold().split()).rstrip(".")
        match = re.fullmatch(r"(?:du bist |sie sind )?in (.+) (?:eingeschrieben|immatrikuliert)", text)
        if not match:
            match = re.fullmatch(r"(?:eingeschrieben|immatrikuliert) in (.+)", text)
        if not match:
            return ()
        fields = tuple(part.strip() for part in re.split(r",\s*|\s+oder\s+", match[1]))
        if len(fields) > 1 and not re.search(r"\boder\b", match[1]):
            return ()
        # Each field must be a complete option. Do not lose temporal, degree
        # level, enrollment-mode, negation, or independent qualification scope.
        unsafe = re.compile(r"\b(?:semester\w*|mindestens|noch|nicht|kein\w*|nur|vollzeit|teilzeit|"
                            r"w\u00e4hrend|bis|ab|schwerpunkt|master|bachelor|phd|doktor\w*|"
                            r"certificate|zertifikat|required|erforderlich|zwingend|must|muss|"
                            r"and|und|with|mit|through|until|remaining|preferably|idealerweise)\b")
        if not all(re.fullmatch(r"[^\W\d_]+(?:[ -][^\W\d_]+){0,7}", field)
                   and not unsafe.search(field) for field in fields):
            return ()
        return fields

    def profile_enrollment_fields(parent: Mapping[str, Any]) -> set[str]:
        # A named part of the actual degree field is evidence, not a degree
        # family/classification inference. No comparable-field equivalence.
        text = " ".join(str(parent.get("field") or "").casefold().split())
        return {part.strip() for part in re.split(r"\s+(?:and|und|&)\s+", text) if part.strip()} | {text}

    def enrollment_span_is_unqualified(
        span: Mapping[str, Any], source: str, independent_clauses: list[Mapping[str, Any]],
        *, partial_current_study: bool = False, field_scoped: bool = False,
    ) -> bool:
        start, end = span.get("start"), span.get("end")
        if (span.get("source_field") != "description"
            or type(start) is not int or type(end) is not int
            or not 0 <= start < end <= len(source)
            or source[start:end] != span.get("text")
            or not (simple_enrollment_statement(span.get("text")) or (field_scoped and field_enrollment_options(span.get("text"))) or (partial_current_study
                and str(span.get("text")).strip().casefold() in {"du bist eingeschrieben", "eingeschrieben"}))):
            return False
        # A verified literal fragment is not necessarily the complete clause.
        # Reject immediate additional scope (discipline, minimum future study,
        # full-time, location, etc.) unless explicitly preferred or illustrative.
        # A trailing keyword check cannot establish positive polarity: e.g.
        # "there is no need to be [currently enrolled in a degree program]"
        # and "a full-time [currently enrolled student]". Accept only a
        # complete neutral/affirmative lead-in on the source line, not an
        # arbitrary truncated substring with unknown left-hand scope.
        preceding, _, prefix = source[:start].rpartition("\n")
        bullet = r"^\s*(?:(?:[-*\u2022\u25aa\u25cf]|\d+[.)])\s*)?"
        prefix = re.sub(bullet, "", prefix.casefold()).strip()
        heading = (r"(?:qualifikation(?:en)?|anforderungen|(?:dein|ihr) profil|your profile|"
                   r"(?:required |minimum )?qualifications|(?:mandatory |minimum )?requirements)\s*:\s*")
        affirmative = (r"(?:(?:du bist|sie sind|du musst|sie m\u00fcssen|you are|you must be|"
                       r"(?:applicants|candidates) must be|must be|we are looking for|we seek)\s*)?"
                       r"(?:(?:a|an)\s*)?")
        if not re.fullmatch(rf"(?:{heading})?{affirmative}", prefix):
            return False

        # Keep obvious optional-section headings from inheriting a mandatory
        # typed leaf merely because its bullet starts on the following line.
        # Stop at the next section boundary, not a random optional word in a
        # previous bullet. This only inspects local source layout.
        optional_heading = (r"(?:preferred|preferably|desirable|optional|nice[ -]to[ -]have|a plus|"
                            r"ideally|idealerweise|vorzugsweise|w\u00fcnschenswert(?:e)?|bevorzugt(?:e|en|er)?|von vorteil|"
                            r"nice[ -]to[ -]haves|wunschprofil|not required|not necessary|nicht erforderlich|keine voraussetzung)"
                            r"(?:\s+(?:qualifications|requirements|skills|experience|kenntnisse|qualifikationen|anforderungen))?\s*:?")
        unsafe_scope = re.compile(
            r"\b(?:not|no|nicht|kein\w*|optional|preferred|preferably|ideally|idealerweise|"
            r"vorzugsweise|nice[ -]to[ -]have|full[- ]time|part[- ]time|vollzeit|doctoral|phd)\b",
        )
        for previous in reversed(preceding.splitlines()):
            previous = previous.strip().casefold()
            if not previous:
                continue
            if re.fullmatch(optional_heading, previous):
                return False
            if previous.endswith(":") or re.match(heading, previous):
                if unsafe_scope.search(previous):
                    return False
                break
            if re.match(r"^[-*\u2022\u25aa\u25cf]\s*|^\d+[.)]\s+", previous):
                continue
            # A non-list line that is not a standalone section label may
            # be a wrapped lead-in. Fail closed on obvious modality/scope.
            if not previous.endswith((".", "!", "?")) and unsafe_scope.search(previous):
                return False
            break
        line_tail, _, following = source[end:].partition("\n")
        tail = line_tail.strip().casefold()
        # Cleaned descriptions may wrap a qualifier onto the following line.
        # Let the existing suffix proof checks see that continuation, but do
        # not read another normal bullet, paragraph, or section as part of
        # this requirement. In particular, a bare next-line parenthesis or
        # "with at least ..." cannot turn a scoped fragment into generic proof.
        next_line = following.split("\n", 1)[0].strip().casefold()
        continuation = re.match(
            r"^(?:[,(;]|\b(?:with|mit|and|und|or|oder|for|fuer|f\u00fcr|"
            r"but|however|aber|jedoch|sowie|bzw|zudem|zus\u00e4tzlich|"
            r"be|is|are|sein|ist|sind|w\u00e4re|w\u00e4ren|"
            r"at least|minimum|mindestens|noch|not|nicht|kein\w*|"
            r"optional|preferred|preferably|ideally|idealerweise|vorzugsweise|remaining|"
            r"von vorteil|w\u00fcnschenswert|"
            r"full[- ]time|part[- ]time|vollzeit|in (?:a|an|one of|einem|einer)|im bereich|an einer)\b)",
            next_line,
        )
        separate_heading = next_line.endswith(":") or re.match(
            r"^(?:preferred|optional|desirable)\s+(?:qualifications|requirements|skills)\s*:", next_line,
        )
        if continuation and not separate_heading and (not tail.strip(".!?") or not tail.startswith((".", "!", "?"))):
            tail = " ".join(part for part in (tail.strip(".!?"), next_line) if part)
        tail = re.sub(r"^\((?:m/w/d|w/m/d|d/m/w|alle geschlechter)\)\s*", "", tail)
        if partial_current_study:
            # The exact positive enrollment fragment and the adjacent study
            # conjunct attest current student status, not the named discipline.
            return bool(re.match(r"^und studierst (?!nicht\b|kein\w*\b)\S", tail))
        if not tail or tail.startswith((".", "!", "?")):
            return not bool(re.match(r"^\.?\s*(?:is not required|not necessary|nicht erforderlich)\b", tail))
        if re.search(r"\b(?:but must|aber muss|zwingend erforderlich)\b", tail):
            return False
        # A separate, source-backed conjunct remains a different requirement
        # (e.g. active enrollment AND a university-mandated internship). Do
        # not make proof of the first depend on satisfaction of the second.
        # Enrollment-related continuation cannot use this exception.
        conjunct = re.fullmatch(r"(?:und|and)\s+(.+)", tail.rstrip(".!?"))
        if conjunct and not re.search(r"enrol|immatrikul|eingeschrie|semester|studier", conjunct[1]):
            for other in independent_clauses:
                for other_span in other.get("source_spans") or []:
                    if not isinstance(other_span, Mapping) or other_span.get("source_field") != "description":
                        continue
                    a, b = other_span.get("start"), other_span.get("end")
                    if (type(a) is int and type(b) is int and end <= a < b <= len(source)
                        and source[a:b] == other_span.get("text")
                        and source[a:b].strip().rstrip(".!?").casefold() == conjunct[1]
                        and source[end:a].strip().casefold() in {"und", "and"}):
                        return True
        # A preference marker alone does not establish that the remaining
        # clause is optional. Only accept a complete, simple preference/example
        # phrase; additional conjuncts, clauses and scope markers need their
        # own evidence rather than inheriting the generic enrollment proof.
        suffix = tail.rstrip(".!?").strip()
        preference = re.fullmatch(
            r"(?:,|[-\u2013\u2014])\s*(?:(?:ideally|idealerweise|vorzugsweise|gern|zum beispiel|for example)\b|z\.\s*b\.)"
            r"\s+([^,;.!?()\d]+)", suffix,
        )
        extra_scope = re.compile(
            r"\b(?:and|und|but|aber|with|mit|for|fuer|für|must|muss|müssen|minimum|mindestens|"
            r"semester\w*|remaining|noch|required|erforderlich|verpflichtend|zwingend|notwendig|mandatory|compulsory|full[- ]time|vollzeit|"
            r"enrol\w*|immatrikuliert|eingeschrieben|remain\w*|bleiben|through|until|bis|during|next|n\u00e4chst\w*|"
            r"available|availability|verf\u00fcgbar|weiterhin|w\u00e4hrend|graduat\w*|matriculat\w*|"
            r"abschluss|studienabschluss|before|after|expected|permit|visa|status|ongoing)\b",
        )
        if preference:
            return not bool(extra_scope.search(preference[1]))
        # A comma-delimited list of preferred fields remains optional; no
        # additional mandatory, temporal, or professional scope may follow.
        preferred_fields = re.fullmatch(r",\s*(?:(?:idealerweise|ideally)\s+in|gern(?:\s+in)?)\s+([^;.!?()\d]+)", suffix)
        if preferred_fields:
            fields = re.split(r"\s*,\s*|\s+(?:or|oder)\s+", preferred_fields[1])
            return not bool(extra_scope.search(preferred_fields[1])) and all(
                re.fullmatch(r"[^\W\d_]+(?:[ /-][^\W\d_]+){0,7}",
                             field.strip().removesuffix("-") if index + 1 < len(fields) else field.strip())
                for index, field in enumerate(fields)
            )
        optional_conjunct = re.fullmatch(
            r",\s*and ([^,;.!?()\d]{1,80}) is (?:an advantage|preferred|optional)", suffix,
        )
        if optional_conjunct:
            return not bool(extra_scope.search(optional_conjunct[1]))
        return bool(re.fullmatch(r";\s*any field of study (?:is eligible|can apply)", suffix))

    def enrollment_assessment_rows(job: Mapping[str, Any], allowed_occurrence_ids: set[str] | None) -> list[dict[str, Any]]:
        active_evidence = [item for item in evidence_projection.get("items") or []
                           if isinstance(item, Mapping) and item.get("kind") == "education_enrollment"
                           and item.get("content_hash") and item.get("source_refs")]
        if not active_evidence:
            return []
        clauses = {str(c.get("occurrence_id") or ""): c for c in job.get("mandatory_clauses") or [] if isinstance(c, Mapping)}
        children = {str(child) for c in clauses.values() for child in c.get("child_occurrence_ids") or []}
        rows = []
        source_text = job.get("description_cleaned") or job.get("description")
        education_parents = {str(item.get("id")): item for item in profile.get("education") or []
                             if isinstance(item, Mapping)}
        occurrences = build_requirement_occurrences(job)
        occurrence_map = {row.occurrence_id: row for row in occurrences}

        def emit_enrollment(oid: str, item: Mapping[str, Any], *, partial: bool = False):
            rows.append({"occurrence_id": oid, "requirement_id": oid,
                    "support_status": "partial" if partial else "supported",
                    "qualifier_status": "unverified" if partial else "verified", "evidence_id": item["evidence_id"],
                    "reviewed": True, "provenance_grade": 2, "evidence_role": "education_enrollment",
                    "content_hash": item["content_hash"], "projection_version": item["projection_version"]})

        if isinstance(source_text, str):
            for occurrence in occurrences:
                c = clauses.get(occurrence.occurrence_id)
                if (not c or c.get("clause_type") != "education" or c.get("source_grounding") != "verified"
                    or occurrence.category != "required" or not occurrence.required or occurrence.qualifiers
                    or occurrence.occurrence_id in children or c.get("compound_child")
                    or occurrence.compound_operator not in (None, "OR")):
                    continue
                options = field_enrollment_options(occurrence.source_wording)
                spans = c.get("source_spans") or []
                if (not options or len(spans) != 1 or not isinstance(spans[0], Mapping)
                    or field_enrollment_options(spans[0].get("text")) != options
                    or not enrollment_span_is_unqualified(spans[0], source_text, [], field_scoped=True)):
                    continue
                parent_span = spans[0]
                for item in active_evidence:
                    parent = education_parents.get(str(item.get("parent_id")), {})
                    matched = profile_enrollment_fields(parent).intersection(options) - {"", "einem vergleichbaren studiengang"}
                    if not matched:
                        continue
                    if not occurrence.child_occurrence_ids:
                        if allowed_occurrence_ids is None or occurrence.occurrence_id in allowed_occurrence_ids:
                            emit_enrollment(occurrence.occurrence_id, item)
                        continue
                    # Scope a proof to its actual OR child. Never claim the
                    # other named options, or an unlocated/forged leaf.
                    for child_id in occurrence.child_occurrence_ids:
                        leaf = clauses.get(child_id, {})
                        child = occurrence_map.get(child_id)
                        leaf_spans = leaf.get("source_spans") or []
                        if (not child or child.qualifiers or child.child_occurrence_ids or not child.required
                            or child.category != "required" or leaf.get("clause_type") != "education"
                            or leaf.get("source_grounding") != "verified"
                            or len(leaf_spans) != 1 or not isinstance(leaf_spans[0], Mapping)
                            or (allowed_occurrence_ids is not None and child_id not in allowed_occurrence_ids)):
                            continue
                        span = leaf_spans[0]
                        a, b = span.get("start"), span.get("end")
                        if (span.get("source_field") == "description" and type(a) is int and type(b) is int
                            and parent_span["start"] <= a < b <= parent_span["end"]
                            and source_text[a:b] == span.get("text")
                            and source_text[a:b].casefold() in matched
                            and field_enrollment_options(child.source_wording) == (source_text[a:b].casefold(),)):
                            emit_enrollment(child_id, item)

        for occurrence in occurrences:
            c = clauses.get(occurrence.occurrence_id)
            partial_current_study = occurrence.source_wording.strip().rstrip(".").casefold() in {"eingeschrieben sein", "eingeschrieben"}
            if (not c or c.get("clause_type") != "education" or c.get("source_grounding") != "verified"
                or occurrence.category != "required" or not occurrence.required or occurrence.qualifiers
                or occurrence.child_occurrence_ids or occurrence.occurrence_id in children
                or c.get("compound_child") or not (simple_enrollment_statement(occurrence.source_wording) or partial_current_study)
                or (allowed_occurrence_ids is not None and occurrence.occurrence_id not in allowed_occurrence_ids)):
                continue
            spans = c.get("source_spans") or []
            source_text = job.get("description_cleaned") or job.get("description")
            independent_clauses = [
                other for other_id, other in clauses.items()
                if other_id != occurrence.occurrence_id and other_id not in children
                and other.get("source_grounding") == "verified"
                and other.get("required") is True
                and other.get("clause_type") in {"employment_constraint", "qualification", "required_skill", "certification"}
                and not other.get("compound_child")
            ]
            if not isinstance(source_text, str) or not spans or not all(
                isinstance(s, Mapping) and enrollment_span_is_unqualified(s, source_text, independent_clauses, partial_current_study=partial_current_study)
                for s in spans
            ):
                continue
            for item in active_evidence:
                emit_enrollment(occurrence.occurrence_id, item, partial=partial_current_study)
        return rows

    def assessment_rows_from_bundle(
        bundle: Mapping[str, Any],
        *,
        job: dict[str, Any],
        allowed_occurrence_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        items = list(
            bundle.get("assessment_candidates")
            or bundle.get("merged_pool")
            or [*(bundle.get("selected_evidence") or []), *(bundle.get("unselected_top_candidates") or [])]
        )
        rows = assessment_rows(
            items, allowed_occurrence_ids=allowed_occurrence_ids, scoped_descriptors=scoped_skill_descriptors(job)
        )
        rows.extend(enrollment_assessment_rows(job, allowed_occurrence_ids))
        rows.extend(assessment_rows(structural_proof.candidates(
            job, skip_ids={row["occurrence_id"] for row in rows
                           if row.get("support_status") in {"supported", "partial"} or row.get("contradiction")},
            allowed_ids=allowed_occurrence_ids,
        ), allowed_occurrence_ids=allowed_occurrence_ids))
        # Assess optional skills separately from the required-skill retrieval
        # channels, so preference evidence never becomes mandatory support.
        identity = str(job.get("canonical_job_identity") or job.get("job_url") or job.get("source_job_id") or "").strip()
        preferred_descriptors = []
        for occurrence in build_requirement_occurrences(job, job_identity=identity):
            if (occurrence.category != "preferred" or occurrence.source_requirement_id == "language"
                or occurrence.child_occurrence_ids
                or (allowed_occurrence_ids is not None and occurrence.occurrence_id not in allowed_occurrence_ids)):
                continue
            for descriptor in build_required_skill_descriptors({"required_skills": [occurrence.source_wording]}, config):
                preferred_descriptors.append({
                    **descriptor,
                    "source_requirement_id": occurrence.occurrence_id,
                    "requirement_type": "preferred_skill",
                    "requirement_priority": "nice_to_have",
                    "qualifiers": {**(descriptor.get("qualifiers") or {}), **occurrence.qualifiers},
                })
        if preferred_descriptors:
            for item in evidence_projection.get("items") or []:
                if not isinstance(item, dict):
                    continue
                optional_assessments = {}
                for descriptor in preferred_descriptors:
                    assessment = _assess_requirement_support(item, descriptor, config)
                    if assessment.get("canonical_match"):
                        optional_assessments[descriptor["source_requirement_id"]] = assessment
                if optional_assessments:
                    rows.extend(assessment_rows([
                        {**item, "requirement_assessments": optional_assessments}
                    ], allowed_occurrence_ids=allowed_occurrence_ids))
        requirement_support = bundle.get("requirement_support")
        responsibility_support = (
            requirement_support.get("responsibility") if isinstance(requirement_support, Mapping) else None
        )
        if not isinstance(responsibility_support, Mapping):
            # Older external adapters used the former top-level shape.
            responsibility_support = bundle.get("responsibility_support")
        if not isinstance(responsibility_support, Mapping):
            return rows
        # Canonical support was computed with this run's policy before any
        # channel cap. Do not lose it to top-k or recompute with a default policy.
        verified_responsibilities = responsibility_support.get("canonical")
        if not isinstance(verified_responsibilities, Mapping):
            verified_responsibilities = responsibility_support.get("pool") or {}
        canonical_refs = {str(item.get("evidence_id") or ""): item for item in evidence_projection.get("items") or []
                          if isinstance(item, Mapping) and item.get("evidence_id")}
        for requirement_id, evidence_ids in verified_responsibilities.items():
            normalized_requirement_id = str(requirement_id or "").strip()
            if not normalized_requirement_id or (
                allowed_occurrence_ids is not None
                and normalized_requirement_id not in allowed_occurrence_ids
            ):
                continue
            for evidence_id in evidence_ids:
                rows.append(
                    {
                        "occurrence_id": normalized_requirement_id,
                        "requirement_id": normalized_requirement_id,
                        "source_requirement_id": normalized_requirement_id,
                        "support_status": "supported",
                        "qualifier_status": "verified",
                        "evidence_id": str(evidence_id),
                        "evidence_role": "responsibility",
                        "reviewed": True,
                        "provenance_grade": 2,
                        **{key: canonical_refs.get(str(evidence_id), {}).get(key)
                           for key in ("content_hash", "evidence_revision", "projection_version")
                           if canonical_refs.get(str(evidence_id), {}).get(key) not in (None, "")},
                    }
                )
        return rows

    evidence_by_job: dict[str, list[dict[str, Any]]] = {}
    evidence_projection = build_evidence_projection(profile)
    structural_proof = StructuralSkillProof(evidence_projection.get("items") or [], config)
    assessment_policy = _shortlist_assessment_policy(config)
    _, support_policy = assessment_policy
    assessment_failures = 0
    assessment_failures_by_job: dict[str, str] = {}
    coverage_reuse_rejections: dict[str, str] = {}
    historical_coverage_by_job: dict[str, dict[str, Any]] = {}
    working_jobs: list[dict[str, Any]] = []
    for processed, job in enumerate(passed_jobs):
        if progress is not None:
            progress.processed = processed
        if cancellation_check is not None and cancellation_check():
            raise cancellation_error_cls("Cancelled during evidence retrieval")
        working_job = dict(job)
        identity = str(working_job.get("canonical_job_identity") or working_job.get("job_url") or "").strip()
        existing_coverage = (
            working_job.get("coverage")
            if isinstance(working_job.get("coverage"), Mapping)
            else working_job.get("coverage_summary")
        )
        existing_provenance = working_job.get("semantic_retrieval_provenance")
        if not isinstance(existing_provenance, Mapping) and isinstance(existing_coverage, Mapping):
            existing_provenance = existing_coverage.get("semantic_retrieval_provenance")
        if isinstance(existing_provenance, Mapping):
            working_job["semantic_retrieval_provenance"] = dict(existing_provenance)
        existing_evidence = [
            item for item in (working_job.get("requirement_coverage") or []) if isinstance(item, Mapping)
        ]
        has_derived_payload = (
            isinstance(existing_coverage, Mapping)
            or bool(existing_evidence)
            or isinstance(working_job.get("coverage_fingerprints"), Mapping)
        )
        if has_derived_payload:
            fingerprints = working_job.get("coverage_fingerprints") or (
                existing_coverage.get("coverage_fingerprints")
                if isinstance(existing_coverage, Mapping)
                else None
            )
            rejection_reason: str | None = None
            if _semantic_provenance_is_degraded(existing_provenance):
                rejection_reason = "prior_semantic_retrieval_degraded_requires_refresh"
            elif not isinstance(fingerprints, Mapping):
                rejection_reason = "coverage_fingerprints_missing"
            else:
                try:
                    validate_coverage_fingerprints(
                        fingerprints,
                        expected_components=_coverage_fingerprint_components(
                            working_job, identity, profile, evidence_projection, config, existing_evidence,
                            assessment_policy=assessment_policy,
                        ),
                    )
                    if not isinstance(existing_coverage, Mapping) or not _coverage_is_complete(
                        existing_coverage, existing_evidence, working_job
                    ):
                        raise ValueError("coverage_incomplete_or_failure_derived")
                    working_job["_assessment_complete"] = True
                    working_job["_failure_derived"] = False
                    working_job["_retry_eligible"] = False
                    evidence_by_job[identity] = []
                    working_jobs.append(working_job)
                    continue
                except (TypeError, ValueError) as exc:
                    rejection_reason = str(exc)
            coverage_reuse_rejections[identity] = rejection_reason
            working_job = shadow_rejected_derived_coverage(working_job, reason=rejection_reason)
            if isinstance(working_job.get("historical_coverage"), Mapping):
                historical_coverage_by_job[identity] = dict(working_job["historical_coverage"])
        try:
            bundle = retrieve_evidence_bundle(
                profile,
                working_job,
                3,
                config=retrieval_config,
                evidence_projection=evidence_projection,
                runtime_state=semantic_runtime_state,
            )
            report_fallback(bundle)
            working_job["semantic_retrieval_provenance"] = _semantic_retrieval_provenance(bundle)
            if cancellation_check is not None and cancellation_check():
                raise cancellation_error_cls("Cancelled during evidence retrieval")
            rows = assessment_rows_from_bundle(bundle, job=working_job)
            evidence_by_job[identity] = rows
            working_job["_assessment_complete"] = True
            working_job["_failure_derived"] = False
            working_job["_retry_eligible"] = False
            working_job["_assessment_attempts"] = 1
            working_job["coverage_fingerprints"] = build_coverage_fingerprints(
                **_coverage_fingerprint_components(
                    working_job, identity, profile, evidence_projection, config, rows, assessment_policy=assessment_policy,
                ),
            )
        except Exception as exc:
            if cancellation_check is not None and cancellation_check():
                raise cancellation_error_cls("Cancelled during evidence retrieval") from exc
            is_structural, is_unsupported, failure_reason = _classify_assessment_exception(exc)
            assessment_failures += 1
            assessment_failures_by_job[identity] = failure_reason
            evidence_by_job[identity] = []
            working_job["_assessment_complete"] = False
            working_job["_failure_derived"] = True
            working_job["_structural_failure"] = is_structural
            working_job["_unsupported_assessor"] = is_unsupported
            working_job["_retry_eligible"] = not is_structural and not is_unsupported
            working_job["_assessment_attempts"] = 1
            working_job["assessment_failure_reason"] = failure_reason
            working_job["coverage_fingerprints"] = build_coverage_fingerprints(
                **_coverage_fingerprint_components(
                    working_job, identity, profile, evidence_projection, config, [], assessment_policy=assessment_policy,
                ),
            )
        working_jobs.append(working_job)

    if progress is not None:
        progress.processed = len(working_jobs)

    if reassess_fn is None and persist:
        def retry_transient_retrieval_failure(
            job: dict[str, Any], retryable_states: list[dict[str, Any]], attempt: int
        ) -> list[dict[str, Any]]:
            del attempt
            if not job.get("_failure_derived"):
                return []
            allowed_occurrence_ids = {
                str(item.get(field) or "").strip()
                for item in retryable_states
                for field in ("occurrence_id", "source_requirement_id", "requirement_id")
                if str(item.get(field) or "").strip()
            }
            if not allowed_occurrence_ids:
                return []
            bundle = retrieve_evidence_bundle(
                profile,
                job,
                3,
                config=retrieval_config,
                evidence_projection=evidence_projection,
                runtime_state=semantic_runtime_state,
            )
            report_fallback(bundle)
            job["semantic_retrieval_provenance"] = _semantic_retrieval_provenance(bundle)
            return assessment_rows_from_bundle(bundle, job=job, allowed_occurrence_ids=allowed_occurrence_ids)

        reassess_fn = retry_transient_retrieval_failure

    rows = build_requirement_aware_rows(
        working_jobs,
        evidence_by_job,
        assessment_complete=True,
    )
    raw_descriptions_by_url: dict[str, str] = {}
    for raw_job in state.get("raw_jobs") or []:
        if not isinstance(raw_job, Mapping):
            continue
        description = raw_job.get("description") or raw_job.get("raw_description")
        if (url := extract_job_url(raw_job)) and isinstance(description, str):
            # Normalization keeps the first row for exact input duplicates.
            # Read raw layout from that same input, never another posting.
            raw_descriptions_by_url.setdefault(url, description)
    ai_capacity = (config.get("pipeline") or {}).get("ai_score_top_n")
    from fitcv.verified_posting_identity import provisional_posting_conflicts

    decision = select_requirement_aware_jobs(
        rows,
        raw_descriptions_by_url=raw_descriptions_by_url,
        posting_conflicts=provisional_posting_conflicts(list(state.get("normalized") or [])),
        reassess_fn=reassess_fn,
        raise_if_cancelled=raise_if_cancelled,
        max_attempts=max_attempts,
        ai_capacity=int(ai_capacity) if ai_capacity is not None else None,
        candidate_profile_terms=flatten_rankable_skills(profile),
        candidate_profile=profile,
        fallback_config=config,
        capacity=(
            capacity
            if capacity is not None
            else int((config.get("pipeline") or {}).get("vector_search_top_n", ADMISSION_CAPACITY))
        ),
    )
    assessment_input = {
        "profile_revision": str(profile.get("revision") or ""),
        "evidence_projection_fingerprint": str(evidence_projection.get("fingerprint") or ""),
        "requirement_contract_version": decision["requirement_contract_version"],
        "retrieval_strategy": resolve_retrieval_strategy(config),
        "execution_mode": SHORTLIST_PROOF_RETRIEVAL_MODE,
        "eligibility_policy": support_policy,
        "eligibility_policy_version": SHORTLIST_ELIGIBILITY_POLICY_VERSION,
        "policy_version": decision["policy_version"],
    }
    assessment_input_fingerprint = hashlib.sha256(
        json.dumps(assessment_input, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    for row in decision["rows"]:
        identity = str(row.get("canonical_job_identity") or row.get("job_url") or "").strip()
        reassessed_evidence = row.pop("_reassessed_evidence", None)
        if isinstance(reassessed_evidence, list):
            evidence_by_job[identity] = reassessed_evidence
            if (row.get("coverage") or {}).get("assessment_complete"):
                fps = build_coverage_fingerprints(
                    **_coverage_fingerprint_components(
                        row, identity, profile, evidence_projection, config, reassessed_evidence, assessment_policy=assessment_policy,
                    ),
                )
                row["coverage_fingerprints"] = fps
                if isinstance(row.get("coverage"), dict):
                    row["coverage"]["coverage_fingerprints"] = fps
    admitted = []
    for row in decision["admitted"]:
        identity = str(row.get("canonical_job_identity") or row.get("job_url") or "").strip()
        stage5_evidence, qualifiers, gaps, unknowns, clause_coverage = _stage5_evidence_payload(
            row,
            list(evidence_by_job.get(identity) or []),
        )
        admitted.append(
            {
                **row,
                # Legacy consumers still inspect these collections. Do not
                # let an explicitly filtered empty Stage 5 list resurrect
                # delegated proof when the job moves into Stage 6/7.
                **{key: _filter_ranking_language_evidence(clause_coverage, row[key])
                   for key in ("requirement_coverage", "evidence", "requirement_qualifiers", "requirement_gaps")
                   if isinstance(row.get(key), list)},
                "coverage": clause_coverage,
                "shortlist_origin": "requirement_aware",
                "shortlist_status": "shortlist_admitted",
                "admission_capacity": decision["admission_capacity"],
                "shortlist_strategy": "core_pareto_evidence_v1",
                "eligibility_policy": support_policy,
                "stage5_admission": {
                    "admitted": True,
                    "status": "admitted",
                    "source": "stage5_shortlist",
                    "strategy": "core_pareto_evidence_v1",
                    "admission_rank": row.get("admission_rank"),
                    "pareto_front": row.get("pareto_front"),
                    "decision_fingerprint": decision.get("decision_fingerprint"),
                },
                "stage5_evidence": stage5_evidence,
                "qualifiers": qualifiers,
                "gaps": gaps,
                "unknowns": unknowns,
                "confirmed_gaps": gaps,
                "confirmed_unknowns": unknowns,
                "clause_coverage": clause_coverage,
            }
        )
    ledger_rows = [
        {
            **row,
            "identity": row.get("canonical_job_identity") or row.get("job_url"),
            "job_url": row.get("job_url"),
            "shortlist_status": "shortlist_admitted" if row.get("admitted") else "not_admitted",
            "raw_hit_present": False,
            "admission_reason": row.get("admission_reason"),
            # decision_json persists coverage, not arbitrary fields on ledger rows.
            "coverage": {
                **(row.get("coverage") or {}),
                "shortlist_extraction_confidence": row.get("shortlist_extraction_confidence"),
                "shortlist_uncertainty_reasons": row.get("shortlist_uncertainty_reasons"),
                "shortlist_raw_profile_match_count": row.get("shortlist_raw_profile_match_count"),
                "shortlist_fallback_signals": row.get("shortlist_fallback_signals"),
                "objective_credential_review": row.get("objective_credential_review", False),
            },
            "exclusion_reason": row.get("exclusion_reason"),
            "shortlist_strategy": "core_pareto_evidence_v1",
            "eligibility_policy": support_policy,
            "policy_version": decision["policy_version"],
            "evaluation_pool_id": decision["evaluation_pool_id"],
            "admission_capacity": decision["admission_capacity"],
        }
        for row in decision["rows"]
    ]
    diagnostics = {
        "shortlist_strategy": "core_pareto_evidence_v1",
        "eligibility_policy": support_policy,
        "eligibility_policy_version": SHORTLIST_ELIGIBILITY_POLICY_VERSION,
        "policy_version": decision["policy_version"],
        "requirement_contract_version": decision["requirement_contract_version"],
        "admission_capacity": decision["admission_capacity"],
        "evaluation_pool_size": len(rows),
        "effective_ai_capacity": decision["effective_ai_capacity"],
        "uncertain_rescue_count": decision["uncertain_rescue_count"],
        "degraded_selection": decision["degraded_selection"],
        "evaluation_pool_id": decision["evaluation_pool_id"],
        "decision_fingerprint": decision["decision_fingerprint"],
        "assessment_fingerprint": decision["assessment_fingerprint"],
        "assessment_input": assessment_input,
        "assessment_input_fingerprint": assessment_input_fingerprint,
        "assessment_failures": assessment_failures,
        "assessment_failures_by_job": assessment_failures_by_job,
        "coverage_reuse_rejections": coverage_reuse_rejections,
        "historical_coverage_by_job": historical_coverage_by_job,
        "reassessment_callback_supported": reassess_fn is not None,
        "assessment_scope": "job_and_occurrence",
        "semantic_alignment_requested": bool(_semantic_alignment_settings(config).get("enabled")),
        "job_vector_retrieval_performed": False,
        "semantic_evidence_embedding_counts": {
            side: {kind: int(semantic_runtime_state.get(f"{side}_embedding_{kind}_count") or 0)
                   for kind in ("fresh", "reused")} for side in ("candidate", "job")
        },
    }
    raise_if_cancelled()
    persist_ledger = getattr(pipeline_store, "store_shortlist_admission_ledger", None)
    if persist and persist_ledger is not None:
        persist_ledger(ledger_rows, diagnostics, run_id, config)
    state["raw_shortlist"] = admitted
    state["shortlist"] = admitted
    state["shortlist_diagnostics"] = diagnostics
    state["shortlist_admission_manifest"] = {
        "contract_version": "shortlist_admission_manifest_v2",
        "strategy": "core_pareto_evidence_v1",
        "eligibility_policy": diagnostics["eligibility_policy"],
        "evaluation_pool_id": decision["evaluation_pool_id"],
        "assessment_fingerprint": decision["assessment_fingerprint"],
        "assessment_input_fingerprint": assessment_input_fingerprint,
        "assessment_failures_by_job": assessment_failures_by_job,
        "coverage_reuse_rejections": coverage_reuse_rejections,
        "historical_coverage_by_job": historical_coverage_by_job,
        "reassessment_callback_supported": reassess_fn is not None,
        "degraded_selection": decision["degraded_selection"],
        "counts": {"eligible": len(rows), "raw_retrieved": 0, "admitted": len(admitted), "not_admitted": len(rows) - len(admitted), "not_returned": 0},
        "job_vector_retrieval_performed": False,
        "semantic_evidence_embedding_counts": diagnostics["semantic_evidence_embedding_counts"],
        "rows": ledger_rows,
    }
    if reporter is not None:
        if decision["degraded_selection"]["fallback_used"]:
            reporter.emit(
                "shortlist_degraded_selection", "warning",
                "Shortlisting used profile relevance fallback because core proof coverage was incomplete",
                decision["degraded_selection"],
            )
        reporter.emit("layer3_shortlist", "info", f"Requirement-aware shortlist: {len(admitted)} admitted")  # type: ignore[union-attr]
    return admitted, "", {}, {}

def execute_normalize_stage(
    *,
    run_id: str,
    jobs_path: str,
    state: dict[str, Any],
    pipeline_store: Any,
    config: dict[str, Any],
    reporter: Any | None,
    parse_jobs_file: Callable[[str], list[dict[str, Any]]],
    normalize_batch: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
    normalize_batch_with_exclusions: Callable[[list[dict[str, Any]]], tuple[Any, list[dict[str, Any]]]],
    prepare_raw_rows: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
) -> None:
    with local_trace_scope("pipeline.normalize", run_id=run_id):
        raw_jobs = parse_jobs_file(jobs_path)
        normalized = normalize_batch(raw_jobs)
        _normalized_with_exclusions, deduplicated_jobs = normalize_batch_with_exclusions(raw_jobs)
        if reporter is not None:
            reporter.emit(  # type: ignore[union-attr]
                "layer1_normalize",
                "info",
                f"Normalization dedupe: kept {len(normalized)} of {len(raw_jobs)} jobs, removed {len(deduplicated_jobs)} duplicate(s)",
            )

        raw_rows = prepare_raw_rows(raw_jobs)
        pipeline_store.load_raw_jobs(raw_rows, config)
        state["raw_jobs"] = raw_jobs
        state["normalized"] = normalized
        state["deduplicated_jobs"] = deduplicated_jobs


def execute_enrich_stage(
    *,
    run_id: str,
    state: dict[str, Any],
    config: dict[str, Any],
    reporter: Any | None,
    pipeline_store: Any,
    cancellation_check: Callable[[], bool] | None,
    cancellation_error_cls: type[Exception],
    enrich_jobs_with_reuse: Callable[..., tuple[list[dict[str, Any]], list[dict[str, Any]]]],
    apply_pre_enrichment_global_filters: Callable[[list[dict[str, Any]], dict[str, Any] | None], dict[str, Any]],
    fresh_enrichment_status: str,
    reused_cached_enrichment_status: str,
) -> None:
    normalized = list(state["normalized"])
    raw_jobs = list(state["raw_jobs"])
    with local_trace_scope("pipeline.enrich", run_id=run_id):
        global_settings = resolve_global_prefilter_settings(config)
        pre_filter = apply_pre_enrichment_global_filters(normalized, global_settings)
        pre_filter_passed_urls: set[str] = set(pre_filter["passed"])
        surviving_normalized = [
            j for j in normalized
            if str(j.get("job_url", "")) in pre_filter_passed_urls
        ]
        pre_filter_rejected_jobs = list(pre_filter["rejected"])
        if reporter is not None:
            n_pre_rejected = len(normalized) - len(surviving_normalized)
            reporter.emit(  # type: ignore[union-attr]
                "layer1b_pre_filter", "info",
                f"Pre-enrichment filter: {len(surviving_normalized)} pass, {n_pre_rejected} rejected",
            )

        if cancellation_check and cancellation_check():
            raise cancellation_error_cls("Cancelled before enrichment")
        enriched, fresh_enriched_rows = enrich_jobs_with_reuse(
            surviving_normalized,
            config,
            pipeline_store=pipeline_store,
        )
        if fresh_enriched_rows:
            pipeline_store.load_structured_jobs(fresh_enriched_rows, config)
        pipeline_store.load_run_structured_jobs(enriched, run_id, config)
        reused_count = sum(
            1 for row in enriched
            if str(row.get("enrich_reuse_status") or "") == reused_cached_enrichment_status
        )
        fresh_count = sum(
            1 for row in enriched
            if str(row.get("enrich_reuse_status") or "") == fresh_enrichment_status
        )
        if reporter is not None:
            reporter.emit(  # type: ignore[union-attr]
                "layer1_jobs", "info",
                (
                    f"Ingested {len(raw_jobs)} jobs, enriched {len(enriched)} "
                    f"(after pre-filter; fresh={fresh_count}, reused={reused_count})"
                ),
            )
        state["pre_filter_rejected_jobs"] = pre_filter_rejected_jobs
        state["enriched"] = enriched


def merge_passed_filter_records(
    enriched_jobs: list[dict[str, Any]],
    filter_result: dict[str, Any],
) -> list[dict[str, Any]]:
    passed_records_by_url = {
        str(item.get("job_url") or ""): item
        for item in filter_result.get("passed_records", [])
        if str(item.get("job_url") or "")
    }
    enriched_by_url = {
        str(job.get("job_url") or ""): job
        for job in enriched_jobs
        if str(job.get("job_url") or "")
    }
    return [
        {
            **enriched_by_url[job_url],
            "marks": [],
            **passed_records_by_url.get(job_url, {}),
        }
        for raw_job_url in filter_result.get("passed", [])
        if (job_url := str(raw_job_url or "")) in enriched_by_url
    ]


def build_recall_safe_evaluation_pool(
    enriched_jobs: list[dict[str, Any]],
    passed_jobs: list[dict[str, Any]],
    rejected_jobs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Retain passed jobs, soft-filter exclusions, and student-role seniority inference rejections."""
    passed_by_url = {
        str(job.get("job_url") or "").strip(): dict(job)
        for job in passed_jobs
        if str(job.get("job_url") or "").strip()
    }
    rejected_by_url = {
        str(item.get("job_url") or "").strip(): dict(item)
        for item in rejected_jobs
        if str(item.get("job_url") or "").strip()
    }
    pool: list[dict[str, Any]] = []
    for source_job in enriched_jobs:
        job_url = str(source_job.get("job_url") or "").strip()
        if not job_url:
            continue
        if job_url in passed_by_url:
            pool.append(
                {
                    **passed_by_url[job_url],
                    "legacy_eligibility": "passed",
                    "legacy_exclusion_reasons": [],
                    "evaluation_pool_reason": "legacy_passed",
                    "eligibility_policy_version": SHORTLIST_ELIGIBILITY_POLICY_VERSION,
                }
            )
            continue
        rejection = rejected_by_url.get(job_url)
        reasons = [str(reason) for reason in (rejection or {}).get("reasons", []) if str(reason)]
        if not reasons:
            continue
        disposition = shortlist_filter_disposition(reasons)
        protected_student_seniority = (
            disposition != "soft_exclusion"
            and "seniority_mismatch" in reasons
            and shortlist_filter_disposition([r for r in reasons if r != "seniority_mismatch"] or ["missing_fit_context"]) == "soft_exclusion"
            and is_explicit_student_or_entry_level_role(source_job)
            and source_job.get("seniority_confirmed") is not True
            and source_job.get("confirmed_eligibility_failed") is not True
        )
        if disposition != "soft_exclusion" and not protected_student_seniority:
            continue
        pool.append(
            {
                **dict(source_job),
                "marks": list((rejection or {}).get("marks") or []),
                "legacy_eligibility": "excluded",
                "legacy_exclusion_reasons": reasons,
                "legacy_excluded": True,
                "evaluation_pool_reason": (
                    "student_role_seniority_protected"
                    if protected_student_seniority
                    else "soft_filter_exclusion"
                ),
                "eligibility_policy_version": SHORTLIST_ELIGIBILITY_POLICY_VERSION,
            }
        )
    return pool

def execute_rule_filter_stage(
    *,
    run_id: str,
    state: dict[str, Any],
    config: dict[str, Any],
    reporter: Any | None,
    pipeline_store: Any,
    load_profile_json_text: Callable[[str], dict[str, Any]],
    load_profile_yaml: Callable[[str], dict[str, Any]],
    flatten_skills: Callable[[dict[str, Any]], list[str]],
    apply_rule_filters: Callable[..., dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    pre_filter_rejected_jobs = list(state["pre_filter_rejected_jobs"])
    enriched = list(state["enriched"])
    with local_trace_scope("pipeline.rule_filter", run_id=run_id):
        runtime_profile_json: str | None = (
            config.get("runtime_inputs", {}).get("candidate_profile_json")
        )
        if runtime_profile_json:
            profile = load_profile_json_text(runtime_profile_json)
        else:
            profile_path: str = str(config["paths"]["candidate_profile"])
            profile = load_profile_yaml(profile_path)
        pipeline_store.load_candidate_profile(profile, config)
        candidate_skill_names = flatten_skills(profile)
        if reporter is not None:
            reporter.emit("layer2_candidate", "info", "Candidate profile loaded")  # type: ignore[union-attr]

        candidate_fit_context = build_candidate_fit_context(
            profile,
            valid_work_modes=list(config.get("valid_location_types") or []),
        )
        filter_result = apply_rule_filters(
            enriched,
            profile["preferences"],
            config,
            candidate_fit_context=candidate_fit_context,
            candidate_profile=profile,
        )
        combined_filter_result = {
            "passed": filter_result["passed"],
            "passed_records": filter_result.get("passed_records", []),
            "rejected": pre_filter_rejected_jobs + filter_result["rejected"],
        }
        passed_jobs = merge_passed_filter_records(enriched, filter_result)
        candidate_filter_rejected_jobs = list(filter_result["rejected"])
        state["recall_safe_evaluation_pool"] = build_recall_safe_evaluation_pool(
            enriched,
            passed_jobs,
            candidate_filter_rejected_jobs,
        )
        pipeline_store.store_filter_results(combined_filter_result, run_id, config)
        if reporter is not None:
            reporter.emit("layer3_filter", "info", f"{len(passed_jobs)} passed rule filter")  # type: ignore[union-attr]
        state["passed_jobs"] = passed_jobs
        state["candidate_filter_rejected_jobs"] = candidate_filter_rejected_jobs
        state["recall_safe_evaluation_pool"] = build_recall_safe_evaluation_pool(
            enriched,
            passed_jobs,
            candidate_filter_rejected_jobs,
        )
    return profile, candidate_skill_names


def execute_shortlist_stage(
    *,
    run_id: str,
    state: dict[str, Any],
    profile: dict[str, Any],
    passed_jobs: list[dict[str, Any]],
    config: dict[str, Any],
    vector_top_n: int,
    reporter: Any | None,
    pipeline_store: Any,
    run_vector_search: Callable[..., Any],
    materialize_scoring_shortlist: Callable[[list[dict[str, Any]], list[dict[str, Any]]], list[dict[str, Any]]],
    unique_job_urls: Callable[[list[dict[str, Any]]], list[str]],
    raw_shortlist_anomaly_urls: Callable[[list[dict[str, Any]], list[dict[str, Any]]], list[str]],
    reassess_fn: Callable[[dict[str, Any], list[dict[str, Any]], int], Any] | None = None,
    max_attempts: int = DEFAULT_MAX_ASSESSMENT_ATTEMPTS,
    capacity: int | None = None,
) -> tuple[list[dict[str, Any]], str, dict[str, Any], dict[str, Any]]:
    evaluation_pool = list(state.get("recall_safe_evaluation_pool") or passed_jobs)
    if resolve_shortlist_strategy(config) == "core_pareto_evidence_v1":
        with local_trace_scope("pipeline.shortlist", run_id=run_id):
            with requirement_shortlist_progress(reporter, config, evaluation_pool) as progress:
                result = _execute_requirement_aware_shortlist_stage(
                    run_id=run_id,
                    state=state,
                    profile=profile,
                    passed_jobs=evaluation_pool,
                    config=config,
                    reporter=reporter,
                    pipeline_store=pipeline_store,
                    reassess_fn=reassess_fn,
                    max_attempts=max_attempts,
                    capacity=capacity,
                    progress=progress,
                )
            pipeline_store.store_shortlist(result[0], config)
            return result
    with local_trace_scope("pipeline.shortlist", run_id=run_id):
        effective_strategy = resolve_retrieval_strategy(config)
        raw_shortlist_result = run_tracked_vector_shortlist(
            profile, passed_jobs, config, strategy=effective_strategy, top_n=vector_top_n,
            reporter=reporter, embed_jobs=pipeline_store.embed_and_store_jobs,
            run_vector_search=run_vector_search,
        )
        raw_shortlist = list(raw_shortlist_result.get("production_rows") or [])
        audit_rows = list(raw_shortlist_result.get("audit_rows") or [])
        shortlist_diagnostics = dict(raw_shortlist_result.get("diagnostics") or {})
        candidate_query_record = dict(raw_shortlist_result.get("candidate_query") or {})

        if resolve_shortlist_shadow_enabled(config):
            shadow_state: dict[str, Any] = {}
            shadow_pool = list(state.get("recall_safe_evaluation_pool") or passed_jobs)
            if effective_strategy != "lexical_v1":
                embed_shadow_evaluation_pool(
                    passed_jobs,
                    shadow_pool,
                    config,
                    pipeline_store.embed_and_store_jobs,
                )
            shadow_legacy_result = run_vector_search(
                profile,
                [str(job.get("job_url") or "") for job in shadow_pool],
                config,
                top_n=vector_top_n,
                structured_jobs=shadow_pool,
                requested_strategy=effective_strategy,
            )
            shadow_legacy_rows = list(shadow_legacy_result.get("production_rows") or [])
            _execute_requirement_aware_shortlist_stage(
                run_id=run_id,
                state=shadow_state,
                profile=profile,
                passed_jobs=shadow_pool,
                config={"pipeline": {**dict(config.get("pipeline") or {}), "shortlist_strategy": "core_pareto_evidence_v1"}},
                reporter=None,
                pipeline_store=SimpleNamespace(store_shortlist=lambda rows, config: None),
                persist=False,
            )
            shadow_manifest = dict(shadow_state.get("shortlist_admission_manifest") or {})
            legacy_ids = {str(row.get("job_url") or "") for row in shadow_legacy_rows}
            shadow_ids = {str(row.get("job_url") or "") for row in shadow_state.get("shortlist") or []}
            shortlist_diagnostics["shadow"] = {
                "authoritative": False,
                "evaluation_pool_source": "state.recall_safe_evaluation_pool" if state.get("recall_safe_evaluation_pool") else "legacy_passed_jobs",
                "evaluation_pool_id": shadow_manifest.get("evaluation_pool_id"),
                "assessment_fingerprint": (shadow_state.get("shortlist_diagnostics") or {}).get("assessment_fingerprint"),
                "legacy_admitted": len(legacy_ids),
                "requirement_aware_admitted": len(shadow_ids),
                "disagreement_count": len(legacy_ids ^ shadow_ids),
                "legacy_excluded": sum(1 for row in shadow_pool if row.get("legacy_excluded")),
            }

        from fitcv.vector_search import (
            build_candidate_query_components,
            build_candidate_query_embedding_contract_fingerprint,
            build_candidate_query_signature_record,
            build_candidate_query_text,
        )

        candidate_query_components = dict(
            candidate_query_record.get("components") or build_candidate_query_components(profile, config)
        )
        candidate_summary = str(
            candidate_query_record.get("text") or build_candidate_query_text(profile, config)
        )
        signature_record = build_candidate_query_signature_record(candidate_query_components)
        contract_record = build_candidate_query_embedding_contract_fingerprint(config)
        candidate_query_debug = {
            "candidate_query_reuse_status": str(
                candidate_query_record.get("candidate_query_reuse_status") or ""
            ),
            "candidate_query_signature": str(
                candidate_query_record.get("candidate_query_signature") or signature_record["signature"]
            ),
            "candidate_query_contract_fingerprint": str(
                candidate_query_record.get("candidate_query_contract_fingerprint")
                or contract_record["fingerprint"]
            ),
        }
        shortlist_fail_fast = bool((config.get("pipeline", {}) or {}).get("shortlist_fail_fast_empty_raw_hits", False))
        if shortlist_fail_fast and passed_jobs and not raw_shortlist:
            raise RuntimeError(
                "Vector shortlist returned zero raw hits for non-empty passed jobs; fail-fast guard active"
            )
        shortlist = materialize_scoring_shortlist(raw_shortlist, passed_jobs)
        pipeline_store.store_shortlist(shortlist, config)
        raw_shortlist_urls = set(unique_job_urls(raw_shortlist))
        shortlist_urls = set(unique_job_urls(shortlist))
        audit_urls = set(unique_job_urls(audit_rows))
        production_rows_by_url = {
            str(row.get("job_url") or "").strip(): row
            for row in shortlist
            if str(row.get("job_url") or "").strip()
        }
        audit_rows_by_url = {
            str(row.get("job_url") or "").strip(): row
            for row in audit_rows
            if str(row.get("job_url") or "").strip()
        }
        retrieval_rows_by_url = {**audit_rows_by_url, **production_rows_by_url}
        shortlist_admission_rows = []
        fusion_fingerprint = str(shortlist_diagnostics.get("fusion_fingerprint") or "")
        effective_strategy = str(shortlist_diagnostics.get("effective_strategy") or "")
        requested_strategy = str(shortlist_diagnostics.get("requested_strategy") or "")
        for input_index, job in enumerate(passed_jobs):
            job_url = str(job.get("job_url") or "").strip()
            retrieval_row = retrieval_rows_by_url.get(job_url) or {}
            is_admitted = job_url in shortlist_urls
            raw_hit_present = job_url in raw_shortlist_urls or job_url in audit_urls
            shortlist_admission_rows.append(
                {
                    "identity": primary_job_identity_key(job) or job_url,
                    "job_url": job_url,
                    "input_index": input_index,
                    "shortlist_status": "shortlist_admitted" if is_admitted else "not_returned_in_raw_hits",
                    "raw_hit_present": raw_hit_present,
                    "audited": job_url in audit_urls,
                    "admission_order": (
                        next(
                            (index for index, row in enumerate(shortlist) if str(row.get("job_url") or "").strip() == job_url),
                            None,
                        )
                        if is_admitted
                        else None
                    ),
                    "shortlist_origin": str(retrieval_row.get("shortlist_origin") or ""),
                    "retrieval_strategy": str(retrieval_row.get("retrieval_strategy") or shortlist_diagnostics.get("effective_strategy") or ""),
                    "vector_rank": retrieval_row.get("vector_rank"),
                    "vector_similarity": retrieval_row.get("vector_similarity"),
                    "lexical_rank": retrieval_row.get("lexical_rank"),
                    "lexical_score": retrieval_row.get("lexical_score"),
                    "requested_strategy": requested_strategy,
                    "effective_strategy": effective_strategy,
                    "fusion_fingerprint": fusion_fingerprint,
                    "admission_reason": "within_fused_cutoff" if is_admitted else None,
                    "exclusion_reason": (
                        "after_fused_cutoff" if job_url in audit_urls else "not_returned_in_raw_hits"
                    ) if not is_admitted else None,
                }
            )
        audit_sample_n = max(0, int((config.get("pipeline") or {}).get("shortlist_audit_sample_n", 0)))

        def bounded_sample(status: str | None = None) -> list[dict[str, Any]]:
            rows = [
                row for row in shortlist_admission_rows
                if status is None or row.get("shortlist_status") == status
            ]
            return sorted(rows, key=lambda row: (str(row.get("job_url") or ""), int(row.get("input_index") or 0)))[:audit_sample_n]

        admitted_sample = bounded_sample("shortlist_admitted")
        below_cutoff_sample = [
            row for row in sorted(
                shortlist_admission_rows,
                key=lambda item: (str(item.get("job_url") or ""), int(item.get("input_index") or 0)),
            )
            if row.get("exclusion_reason") == "after_fused_cutoff"
        ][:audit_sample_n]
        not_returned_sample = bounded_sample("not_returned_in_raw_hits")
        state["shortlist_admission_manifest"] = {
            "contract_version": "shortlist_admission_manifest_v1",
            "counts": {
                "eligible": len(passed_jobs),
                "raw_retrieved": len(raw_shortlist_urls),
                "audited": len(audit_urls),
                "admitted": len(shortlist_urls),
                "after_fused_cutoff": sum(1 for row in shortlist_admission_rows if row.get("exclusion_reason") == "after_fused_cutoff"),
                "not_returned": sum(1 for row in shortlist_admission_rows if row["shortlist_status"] == "not_returned_in_raw_hits"),
            },
            "retrieval": {
                "requested_strategy": shortlist_diagnostics.get("requested_strategy"),
                "effective_strategy": shortlist_diagnostics.get("effective_strategy"),
                "fallback_reason": shortlist_diagnostics.get("fallback_reason"),
                "fusion_fingerprint": shortlist_diagnostics.get("fusion_fingerprint"),
            },
            "sample_limit": audit_sample_n,
            "rows": admitted_sample,
            "admitted_sample": admitted_sample,
            "audit_sample": below_cutoff_sample,
            "not_returned_sample": not_returned_sample,
        }
        persist_ledger = getattr(pipeline_store, "store_shortlist_admission_ledger", None)
        if persist_ledger is not None:
            persist_ledger(shortlist_admission_rows, shortlist_diagnostics, run_id, config)
        raw_shortlist_anomaly_rows = raw_shortlist_anomaly_urls(raw_shortlist, passed_jobs)
        if reporter is not None:
            shortlist_message = f"Vector shortlist: {len(raw_shortlist_urls)} raw hits"
            if raw_shortlist_anomaly_rows:
                shortlist_message += f", {len(raw_shortlist_anomaly_rows)} raw-hit anomalies"
            reporter.emit("layer3_shortlist", "info", shortlist_message)  # type: ignore[union-attr]
        state["raw_shortlist"] = raw_shortlist
        state["shortlist"] = shortlist
        state["shortlist_diagnostics"] = shortlist_diagnostics
        state["_shortlist_audit_rows"] = audit_rows
        state["candidate_query_debug"] = candidate_query_debug
    return raw_shortlist, candidate_summary, candidate_query_components, candidate_query_debug


def _ranking_backfill_plan(
    *,
    initial_count: int,
    final_top_n: int,
    initial_scores: list[dict[str, Any]],
    fresh_attempts: int,
) -> tuple[int, str]:
    # The configured prefix remains the normal budget and sets the fill target.
    # Admit a single small replacement wave: at most 10% rounded up, capped at three.
    target = min(initial_count, final_top_n)
    scored = [(row, normalize_score_state(row)) for row in initial_scores]
    valid = sum(state["score_status"] == SCORE_STATUS_VALID for _, state in scored)
    if valid >= target:
        return 0, "target_covered"
    fresh = [(row, state) for row, state in scored if row.get("ai_score_reuse_status") != "reused_exact_match"]
    fresh_valid = sum(state["score_status"] == SCORE_STATUS_VALID for _, state in fresh)

    def is_local_input_failure(state: Mapping[str, Any]) -> bool:
        # run_ai_scoring emits these codes for local request construction failures,
        # not provider responses. The incomplete-input variant marks a job whose
        # enrichment could not supply a mandatory contract.
        return state["score_status"] == SCORE_STATUS_UNSCORED and state["failure_code"] in {
            "input_budget_exceeded", "mandatory_input_incomplete",
        }

    local_rejections = sum(is_local_input_failure(state) for _, state in fresh)
    provider_attempts = max(0, fresh_attempts - local_rejections)
    # Reuse and preflight rejections say nothing about provider health. If
    # every fresh rejection happened locally, allow one bounded provider probe.
    # Invalid model responses still count against health, as do missing scores.
    if fresh_attempts > 0 and local_rejections == fresh_attempts:
        return 1, "replacement_requested"
    if fresh_valid == 0 or fresh_valid * 2 < provider_attempts:
        return 0, "initial_scoring_unhealthy"
    recoverable = sum(
        state["score_status"] == SCORE_STATUS_INVALID or is_local_input_failure(state) or (
            state["score_status"] != SCORE_STATUS_VALID and bool(row.get("retry_eligible"))
        )
        for row, state in fresh
    )
    if not recoverable:
        return 0, "no_replaceable_score_failures"
    return min(target - valid, recoverable, (initial_count + 9) // 10, 3), "replacement_requested"


def execute_ranking_stage(
    *,
    run_id: str,
    state: dict[str, Any],
    shortlist: list[dict[str, Any]],
    candidate_summary: str,
    profile: dict[str, Any],
    config: dict[str, Any],
    final_top_n: int,
    reporter: Any | None,
    pipeline_store: Any,
    cancellation_check: Callable[[], bool] | None,
    cancellation_error_cls: type[Exception],
    ranking_ai_score_reuse_index: Mapping[str, dict[str, Any]],
    build_ai_score_input_fingerprint: Callable[..., dict[str, Any]],
    extract_job_url: Callable[[dict[str, Any]], str],
    run_ai_scoring: Callable[..., list[dict[str, Any]]],
    build_ranking_features: Callable[..., list[dict[str, Any]]],
    rank_jobs: Callable[..., list[dict[str, Any]]],
    profile_for_projection: dict[str, Any] | None = None,
    evidence_projection: dict[str, Any] | None = None,
    runtime_observation_callback: Callable[[dict[str, Any]], None] | None = None,
    build_reuse_decision_callback: Callable[..., dict[str, Any]] | None = None,
    resolve_llm_routing_callback: Callable[..., Any] | None = None,
    prefetch_ranking_reuse: Callable[[list[str]], Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    def check_cancelled(message: str = "Cancelled during ranking") -> None:
        if cancellation_check is not None and cancellation_check():
            raise cancellation_error_cls(message)

    check_cancelled()
    with local_trace_scope("pipeline.ai_score", run_id=run_id):
        try:
            resolved_route = (
                resolve_llm_routing_callback or resolve_llm_routing
            )("ranking_ai_score", runtime_config=config)
        except Exception:
            resolved_route = None
        ai_top_n = max(0, int(config["pipeline"]["ai_score_top_n"]))
        ranking_reuse_enabled = _reuse_stage_enabled(config, "ranking")
        initial_candidates = list(enumerate(shortlist[:ai_top_n]))
        evidence_projection = evidence_projection or build_evidence_projection(
            profile if profile_for_projection is None else profile_for_projection
        )
        profile_evidence_pool = list(evidence_projection.get("items") or [])
        candidate_facts_fingerprint = ranking_candidate_facts_fingerprint(profile) if initial_candidates else None
        retrieval_metadata = dict(state.get("shortlist_diagnostics") or {})
        ranking_input_diagnostics_by_identity: dict[str, dict[str, Any]] = {}
        ranking_admission_rows: dict[int, dict[str, Any]] = {}
        score_positions: list[int] = []

        def score_batch(
            candidates: list[tuple[int, dict[str, Any]]], *, admission: str,
        ) -> tuple[list[dict[str, Any]], int]:
            fresh_scoring_jobs: list[dict[str, Any]] = []
            fresh_slots: list[tuple[int, str | None]] = []
            scores_by_position: dict[int, dict[str, Any]] = {}
            fresh_ranking_inputs: list[dict[str, Any]] = []
            prepared: list[tuple[int, dict[str, Any], str, str, dict[str, Any]]] = []
            for position, shortlisted_job in candidates:
                check_cancelled("Cancelled during AI scoring preparation")
                ranking_input = prepare_ranking_job_input(
                    shortlisted_job, profile, profile_evidence_pool, config,
                    candidate_facts_fingerprint=candidate_facts_fingerprint,
                )
                identity_key = primary_job_identity_key(shortlisted_job)
                manifest_identity = identity_key or extract_job_url(shortlisted_job)
                manifest_row = ranking_admission_rows[position] = {
                    "identity": manifest_identity,
                    "shortlist_position": position,
                    "job_url": extract_job_url(shortlisted_job),
                    "shortlist_status": "shortlist_admitted",
                    "ai_score_status": "selected",
                    "admission": admission,
                    "score_execution": "pending",
                    "request_fingerprint": "",
                    "ranking_input_diagnostics": {},
                }
                try:
                    fingerprint_record = build_ai_score_input_fingerprint(
                        shortlisted_job,
                        candidate_summary,
                        [],
                        config,
                        ranking_input=ranking_input,
                        resolved_route=resolved_route,
                    )
                except Exception:
                    fingerprint_record = {"fingerprint": ""}
                fingerprint = str(fingerprint_record.get("fingerprint") or "")
                diagnostics = build_ranking_input_diagnostics(
                    ranking_input,
                    fingerprint_record.get("request_record"),
                    retrieval_metadata=retrieval_metadata,
                    semantic_retrieval_provenance=shortlisted_job.get("semantic_retrieval_provenance"),
                )
                if identity_key:
                    ranking_input_diagnostics_by_identity[identity_key] = diagnostics
                manifest_row.update(request_fingerprint=fingerprint, ranking_input_diagnostics=diagnostics)
                prepared.append((position, shortlisted_job, identity_key, fingerprint, ranking_input))

            # Prepare once: the same ranking_input retains the request snapshot
            # used for the fingerprint and is later supplied to the scorer.
            check_cancelled()
            if ranking_reuse_enabled and prefetch_ranking_reuse is not None:
                fingerprints = list(dict.fromkeys(fp for _, _, identity, fp, _ in prepared if identity and fp))
                if fingerprints:
                    prefetch_ranking_reuse(fingerprints)
            check_cancelled()
            for position, shortlisted_job, identity_key, fingerprint, ranking_input in prepared:
                check_cancelled()
                job_url = extract_job_url(shortlisted_job)
                manifest_row = ranking_admission_rows[position]
                reused_ai_row = (
                    ranking_ai_score_reuse_index.get(fingerprint)
                    if ranking_reuse_enabled and identity_key and fingerprint
                    else None
                )
                if reused_ai_row is not None and normalize_score_state(reused_ai_row)["score_status"] != SCORE_STATUS_VALID:
                    reused_ai_row = None
                if reused_ai_row is not None and identity_key:
                    scores_by_position[position] = {
                        **deepcopy(reused_ai_row),
                        "job_url": job_url,
                        **{
                            field_name: shortlisted_job[field_name]
                            for field_name in ("run_job_id", "raw_job_fingerprint", "source_job_url")
                            if shortlisted_job.get(field_name) not in (None, "")
                        },
                        "ai_score_input_fingerprint": fingerprint,
                        "ai_score_reuse_status": "reused_exact_match",
                        "ranking_input_diagnostics": manifest_row["ranking_input_diagnostics"],
                    }
                    manifest_row["score_execution"] = "reused"
                    if build_reuse_decision_callback is not None:
                        scores_by_position[position]["reuse_decision"] = (
                            build_reuse_decision_callback(
                                decision="reused_exact_match",
                                reason_code="exact_fingerprint_match",
                                fingerprint=fingerprint,
                                source_artifact_type="ranking_ai_score",
                            )
                        )
                    continue
                fresh_scoring_jobs.append(shortlisted_job)
                # Reuse needs a stable identity; dispatch only needs the slot
                # in this fresh wave, even with no key or with skipped cache hits.
                fresh_ranking_inputs.append(ranking_input)
                fresh_slots.append((position, fingerprint if identity_key else None))
                manifest_row["score_execution"] = "fresh"

            check_cancelled()
            fresh_ai_scores = (
                run_ai_scoring(
                    fresh_scoring_jobs,
                    candidate_summary,
                    config,
                    top_n=len(fresh_scoring_jobs),
                    **(
                        {"runtime_observation_callback": runtime_observation_callback}
                        if runtime_observation_callback is not None
                        else {}
                    ),
                    resolved_route=resolved_route,
                    **({"cancellation_callback": check_cancelled} if cancellation_check is not None else {}),
                    ranking_inputs=fresh_ranking_inputs,
                )
                if fresh_scoring_jobs
                else []
            )
            check_cancelled()
            # The scorer preserves submission order even when workers
            # finish out of order. An inconsistent legacy/custom batch
            # cannot be paired positionally: keep only unique identity matches.
            if len(fresh_ai_scores) == len(fresh_slots):
                matched_scores = dict(enumerate(fresh_ai_scores))
            else:
                source_keys = [set(job_identity_keys(job)) for job in fresh_scoring_jobs]
                matches_by_slot: dict[int, list[dict[str, Any]]] = {}
                for row in fresh_ai_scores:
                    keys = set(job_identity_keys(row))
                    matching = [index for index, ids in enumerate(source_keys) if ids & keys]
                    if len(matching) == 1:
                        matches_by_slot.setdefault(matching[0], []).append(row)
                matched_scores = {index: rows[0] for index, rows in matches_by_slot.items() if len(rows) == 1}
            for index, (source_job, (position, fingerprint)) in enumerate(zip(fresh_scoring_jobs, fresh_slots, strict=True)):
                ai_row = matched_scores.get(index)
                if ai_row is None:
                    ranking_admission_rows[position].update(
                        score_execution="failed", score_status=SCORE_STATUS_UNSCORED,
                        failure_code="score_result_unmatched", retry_eligible=False,
                    )
                    continue
                score_row = scores_by_position[position] = {
                    **ai_row,
                    **{
                        field_name: source_job[field_name]
                        for field_name in ("run_job_id", "raw_job_fingerprint", "source_job_url")
                        if source_job.get(field_name) not in (None, "")
                    },
                    "job_url": extract_job_url(source_job),
                    "ai_score_input_fingerprint": fingerprint,
                    "ai_score_reuse_status": "fresh_compute" if ranking_reuse_enabled else "reuse_disabled",
                }
                if build_reuse_decision_callback is not None:
                    score_row["reuse_decision"] = build_reuse_decision_callback(
                        decision="fresh_compute" if ranking_reuse_enabled else "reuse_disabled",
                        reason_code="no_reusable_snapshot_match" if ranking_reuse_enabled else "stage_reuse_disabled",
                        fingerprint=fingerprint,
                        source_artifact_type="ranking_ai_score",
                    )

            ai_scores = []
            for position, _ in candidates:
                score_row = scores_by_position.get(position)
                if score_row is None:
                    continue
                ai_scores.append(score_row)
                score_positions.append(position)
                manifest_row = ranking_admission_rows[position]
                score_status = normalize_score_state(score_row)["score_status"]
                manifest_row.update(
                    score_status=score_status,
                    failure_code=score_row.get("failure_code"),
                    retry_eligible=bool(score_row.get("retry_eligible", False)),
                    score_execution=(
                        "invalid" if score_status == "invalid"
                        else "failed" if score_status == "unscored"
                        else manifest_row["score_execution"]
                    ),
                    ranking_input_diagnostics=deepcopy(
                        score_row.get("ranking_input_diagnostics") or manifest_row["ranking_input_diagnostics"]
                    ),
                )
            return ai_scores, len(fresh_scoring_jobs)

        ai_scores, fresh_attempts = score_batch(initial_candidates, admission="initial_prefix")
        backfill_budget, backfill_outcome = _ranking_backfill_plan(
            initial_count=len(initial_candidates),
            final_top_n=final_top_n,
            initial_scores=ai_scores,
            fresh_attempts=fresh_attempts,
        )
        backfill_candidates: list[tuple[int, dict[str, Any]]] = []
        if backfill_budget:
            seen = {row["identity"] for row in ranking_admission_rows.values()}
            for position, job in enumerate(shortlist[ai_top_n:], start=ai_top_n):
                identity = primary_job_identity_key(job) or extract_job_url(job)
                if not identity or identity in seen:
                    continue
                seen.add(identity)
                backfill_candidates.append((position, job))
                if len(backfill_candidates) == backfill_budget:
                    break
            if backfill_candidates:
                replacement_scores, _ = score_batch(backfill_candidates, admission="backfill")
                ai_scores.extend(replacement_scores)
                backfill_outcome = "attempted"
            else:
                backfill_outcome = "no_remaining_candidates"
        check_cancelled()
        ai_score_candidates = [*initial_candidates, *backfill_candidates]
        ranking_admission_rows.update(
            {
                position: {
                    "identity": primary_job_identity_key(job) or extract_job_url(job),
                    "shortlist_position": position,
                    "job_url": extract_job_url(job),
                    "shortlist_status": "shortlist_admitted",
                    "ai_score_status": "not-selected-by-ai-cutoff",
                    "score_execution": "not-attempted",
                }
                for position, job in enumerate(shortlist[ai_top_n:], start=ai_top_n)
                if position not in ranking_admission_rows
            }
        )
        state["ranking_admission_manifest"] = {
            "contract_version": "ranking_admission_manifest_v1",
            "counts": {
                "shortlist_admitted": len(shortlist),
                "ai_score_selected": len(ai_score_candidates),
                "initial_ai_score_selected": len(initial_candidates),
                "backfill_ai_score_selected": len(backfill_candidates),
                "not_selected_by_ai_cutoff": max(0, len(shortlist) - len(ai_score_candidates)),
                "fresh": sum(1 for row in ranking_admission_rows.values() if row.get("score_execution") == "fresh"),
                "reused": sum(1 for row in ranking_admission_rows.values() if row.get("score_execution") == "reused"),
                "failed": sum(1 for row in ranking_admission_rows.values() if row.get("score_execution") == "failed"),
                "invalid": sum(1 for row in ranking_admission_rows.values() if row.get("score_execution") == "invalid"),
            },
            "backfill": {"budget": backfill_budget, "outcome": backfill_outcome},
            "rows": [ranking_admission_rows[position] for position in sorted(ranking_admission_rows)],
        }
        reused_ai_count = sum(
            1 for row in ai_scores
            if str(row.get("ai_score_reuse_status") or "") == "reused_exact_match"
        )
        fresh_ai_count = sum(
            1 for row in ai_scores
            if str(row.get("ai_score_reuse_status") or "") == "fresh_compute"
        )
        if reporter is not None:
            counts = ranking_score_result_counts(ai_scores)
            reporter.emit("layer3_ai_score", "info", f"AI scoring finished: {counts['ai_score_valid_count']}/{len(ai_scores)} valid scores")  # type: ignore[union-attr]

    with local_trace_scope("pipeline.ranking", run_id=run_id):
        check_cancelled()
        # Positions are meaningful only for this feature join. Do not write
        # them into score rows or reinterpret them as durable job identities.
        ranking_inputs = build_ranking_features(
            shortlist,
            [
                {**score_row, "_ranking_shortlist_position": position}
                for position, score_row in zip(score_positions, ai_scores, strict=True)
            ],
            profile,
            config,
        )
        for feature in ranking_inputs:
            feature.pop("_ranking_shortlist_position", None)
        ranked = rank_jobs(
            ranking_inputs,
            top_n=final_top_n,
            ranking_order_version=ranking_order_for_policy(config.get("ranking_policy") or dict(config.get("ranking_contract") or {}).get("ranking_policy") or {}),
        )
        # Keep a single explicit, additive boundary into Stage 7.
        handoffs = []
        for row in ranked:
            if row.get("final_rank") is None or int(row.get("final_rank") or 0) > final_top_n:
                continue
            check_cancelled()
            handoff = build_stage_6_to_7_handoff(row, profile=profile)
            row["stage6_to_stage7_handoff"] = handoff
            handoffs.append(handoff)
        check_cancelled()
        pipeline_store.store_final_ranking(ranked, config)
        state["stage6_to_stage7_handoffs"] = handoffs
        if reporter is not None:
            reporter.emit("layer3_ranking", "info", f"Final ranking: top {len(ranked)} jobs")  # type: ignore[union-attr]
        state["ai_scores"] = ai_scores
        state["ranking_inputs"] = ranking_inputs
        state["ranking_input_diagnostics_by_identity"] = ranking_input_diagnostics_by_identity
        state["ranked"] = ranked
    return ai_scores, ranking_inputs


def emit_cv_generation_result_event(
    *,
    reporter: Any | None,
    bounded_event_payload_builder: Callable[..., dict[str, Any]],
    job: dict[str, Any],
    fit: str,
    authoritative_ranking_fit_label: Callable[[dict[str, Any], str], str],
    status: str,
    attempt_count: int = 1,
    retry_count: int = 0,
    latency_ms: int | None = None,
    usage: dict[str, Any] | None = None,
    cost: dict[str, Any] | None = None,
    reuse_status: str | None = None,
    reused_cv_version_id: str | None = None,
) -> None:
    if reporter is None:
        return
    effective_reuse_status = str(reuse_status or "").strip() or "fresh_compute"
    effective_reused_cv_version_id = str(reused_cv_version_id or "").strip()
    reporter.emit(
        "layer4_cv_generation_result",
        "info",
        f"CV generation result for {job.get('job_url')}: {status}",
        bounded_event_payload_builder(
            event_name="cv_generation_result",
            event_family="decision",
            source_stage="cv_generation",
            event_status="completed",
            job_url=str(job.get("job_url") or ""),
            deterministic_outcome=str(status or ""),
            fallback_used=False,
            input_snapshot={
                "ranking_fit_label": authoritative_ranking_fit_label(job, fit),
                "fit_classification": fit,
            },
            output_snapshot={
                "status": str(status or ""),
                "attempt_count": int(attempt_count),
                "retry_count": int(retry_count),
                "reuse_status": effective_reuse_status,
                "reused_cv_version_id": effective_reused_cv_version_id,
                "reuse_status_flat": effective_reuse_status,
                "reused_cv_version_id_flat": effective_reused_cv_version_id,
            },
            artifact_refs={"stage_id": "cv_generation"},
            latency_ms=latency_ms,
            usage=usage,
            cost=cost,
        ),
    )  # type: ignore[union-attr]
