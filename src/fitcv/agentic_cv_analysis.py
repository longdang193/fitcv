"""@meta
name: agentic_cv_analysis
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.agentic_cv_analysis.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any, Literal, TypedDict, cast

from fitcv.candidate import (
    converge_candidate_profile_for_runtime,
    flatten_skills,
    runtime_profile_value,
)
from fitcv.contracts import (
    build_stage_6_to_7_failure,
    deserialize_stage_6_to_7_handoff,
    normalize_analysis_channel_mapping,
    validate_stage_6_to_7_handoff,
)
from fitcv.enrich import normalize_experience_bounds
from fitcv.requirement_source_blocks import exact_clause_quote, source_attested_skill_mode, source_skill_requirement_contexts
from fitcv.cv_requirement_support import generation_requirement_support, skill_requirement_tree
from fitcv.evidence import (
    _assess_requirement_support,
    _assess_responsibility_support,
    _build_support_fragments,
    _support_fragments,
    _descriptor_requirement_ref,
    EXPERIENCE_EVIDENCE_POLICY_VERSION,
    REQUIREMENT_SUPPORT_POLICY_VERSION,
    build_evidence_projection,
    build_required_skill_descriptors,
    build_cv_analysis_input_fingerprint,
    retrieve_evidence,
    retrieve_evidence_bundle,
    resolve_experience_evidence_mode,
    experience_requirement_policy,
    _is_project_evidence,
    _is_professional_experience_evidence,
)
from fitcv.gap_analysis import compute_gap
from fitcv.rule_filter import canonicalize_skill, get_skill_synonyms, _normalise_seniority
from fitcv.pipeline_stages.common import extract_job_url, job_identity_keys
from fitcv.reuse import build_reuse_decision
from fitcv.pipeline_contracts import (
    UncertaintyDisposition,
    build_requirement_uncertainty,
)
from fitcv.late_stage_contract import (
    AnalysisStatus,
    CV_ANALYSIS_BLOCKED_BY_RERANKER_STATUS as BLOCKED_BY_RERANKER_STATUS,
    CV_ANALYSIS_FAILED_STATUS as ANALYSIS_FAILED_STATUS,
    CV_ANALYSIS_HANDOFF_CONTRACT_FAILED_STATUS as HANDOFF_CONTRACT_FAILED_STATUS,
    CV_ANALYSIS_READY_FOR_GENERATION_STATUS as READY_FOR_GENERATION_STATUS,
    CV_ANALYSIS_SKIPPED_FIT_GATE_STATUS as SKIPPED_FIT_GATE_STATUS,
    cv_generation_status_for_analysis_status,
    shortlist_status_for_ranked_job,
    validation_status_for_cv_status,
)
from fitcv.ranking_contract import (
    SCORE_STATUS_VALID,
    normalize_score_state,
    resolve_fit_label_for_row,
)

_FIT_LABEL_ORDER = {"strong", "stretch", "skip"}
FitClassification = Literal["strong", "stretch", "skip"]


class ErrorPayload(TypedDict):
    stage: str
    message: str


class CvAnalysisRecord(TypedDict, total=False):
    raw_job_fingerprint: str
    job_url: str
    job_title: str
    candidate_profile_id: str
    candidate_profile_revision: str
    status: AnalysisStatus
    analysis_input_fingerprint: str | None
    analysis_input_components: dict[str, Any]
    analysis_reuse_status: str
    reuse_decision: dict[str, Any]
    ranking_fit_label: str | None
    fit_classification: FitClassification | None
    decision_chain: dict[str, Any]
    job_snapshot: dict[str, Any]
    evidence_payload: list[dict[str, Any]]
    evidence_used: list[dict[str, Any]]
    evidence_selection_summary: dict[str, Any]
    experience_evidence_summary: dict[str, Any]
    gap_summary: dict[str, Any] | None
    requirement_coverage: list[dict[str, Any]]
    section_confidence_hints: dict[str, str]
    do_not_claim: list[str]
    outcome_reason: ErrorPayload | None
    error: ErrorPayload | None
    cv_analysis_trace: dict[str, Any]
    uncertainties: list[dict[str, Any]]


def extract_job_title(job: dict[str, Any]) -> str:
    return str(job.get("title") or job.get("job_title") or "")


def _valid_stage6_handoff(
    job: Mapping[str, Any], profile: Mapping[str, Any], *, final_top_n: int
) -> dict[str, Any] | None:
    payload = job.get("stage6_to_stage7_handoff")
    if not isinstance(payload, Mapping):
        return None
    try:
        return validate_stage_6_to_7_handoff(
            payload, job=job, profile=profile, final_top_n=final_top_n
        )
    except (TypeError, ValueError):
        return None


def _handoff_failure_record(job: Mapping[str, Any], profile: Mapping[str, Any], code: str) -> dict[str, Any]:
    failure = build_stage_6_to_7_failure(
        job,
        failure_code=code,
        retry_eligible=True,
        checkpoint={"stage": "stage6_to_stage7_handoff", "job_identity": str(job.get("canonical_job_identity") or job.get("job_url") or "")},
        worker_status={"status": HANDOFF_CONTRACT_FAILED_STATUS, "failure_code": code, "retry_eligible": True},
        scope={"job_identity": str(job.get("canonical_job_identity") or job.get("job_url") or ""), "candidate_profile_revision": str(profile.get("revision") or "")},
    )
    return build_cv_analysis_record(
        job=job,
        status=cast(AnalysisStatus, HANDOFF_CONTRACT_FAILED_STATUS),
        analysis_input_fingerprint=None,
        analysis_input_components={},
        analysis_reuse_status="not_run_handoff_contract_failed",
        reuse_decision=build_reuse_decision(decision="blocked", reason_code=code, fingerprint=None, source_artifact_type="cv_analysis"),
        evidence_payload=[],
        evidence_selection_summary={},
        gap_summary=None,
        requirement_coverage=[],
        section_confidence_hints={},
        do_not_claim=[],
        fit_classification=None,
        ranking_fit_label=None,
        candidate_profile_id=str(runtime_profile_value(profile, "candidate_profile_id") or ""),
        candidate_profile_revision=str(runtime_profile_value(profile, "candidate_profile_revision", runtime_profile_value(profile, "revision")) or ""),
        error={"stage": "handoff_contract", "message": code, **failure},
    )

def build_evidence_used(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    debug_evidence: list[dict[str, Any]] = []
    for item in evidence:
        debug_item: dict[str, Any] = {
            "evidence_type": str(item.get("evidence_type") or ""),
            "source_ref": str(item.get("source_ref") or ""),
            "name": str(item.get("name") or ""),
            "matched_channels": list(item.get("matched_channels") or []),
            "selection_reasons": list(item.get("selection_reasons") or []),
        }
        channel_subscores = dict(item.get("channel_subscores") or {})
        semantic_alignment = dict(item.get("semantic_alignment") or {})
        if channel_subscores:
            debug_item["channel_subscores"] = channel_subscores
        if semantic_alignment:
            debug_item["semantic_alignment"] = semantic_alignment
        debug_evidence.append(
            {key: value for key, value in debug_item.items() if value not in ("", None)}
        )
    return debug_evidence


def build_analysis_input_summary(job: dict[str, Any]) -> dict[str, Any]:
    required_skills = list(job.get("required_skills_canonical") or [])
    if not required_skills:
        required_skills = list(job.get("required_skills") or [])

    relevance_hints = required_skills if source_attested_skill_mode(job) else []
    if source_attested_skill_mode(job):
        required_skills = source_skill_requirement_contexts(job)

    preferred_skills = list(job.get("preferred_skills_canonical") or [])
    if not preferred_skills:
        preferred_skills = list(job.get("preferred_skills") or [])

    summary = {
        "required_skills": required_skills,
        "skill_relevance_hints": relevance_hints,
        "preferred_skills": preferred_skills,
        "responsibilities": list(job.get("responsibilities") or []),
        "job_family": str(job.get("job_family") or ""),
        "domain": str(job.get("domain") or ""),
        "location_type": str(job.get("location_type") or ""),
    }
    return {
        key: value
        for key, value in summary.items()
        if value not in (None, "", [])
    }


def _experience_mode_config(config: dict[str, Any], mode: str) -> dict[str, Any]:
    resolved = dict(config)
    evidence_retrieval = dict(resolved.get("evidence_retrieval") or {})
    evidence_retrieval["experience_evidence_mode"] = mode
    resolved["evidence_retrieval"] = evidence_retrieval
    return resolved


def _experience_requirement_descriptors(
    job: dict[str, Any],
    config: dict[str, Any],
) -> list[dict[str, Any]]:
    descriptors = list(build_required_skill_descriptors(job, config))
    seen_ids = {_descriptor_requirement_ref(item) for item in descriptors}
    for entity in list(job.get("responsibility_entities") or []):
        if not isinstance(entity, dict):
            continue
        requirement_id = str(
            entity.get("source_requirement_id")
            or entity.get("requirement_instance_id")
            or entity.get("id")
            or ""
        ).strip()
        requirement = str(
            entity.get("text")
            or entity.get("requirement_text")
            or entity.get("raw_text")
            or ""
        ).strip()
        if not requirement_id or not requirement or requirement_id in seen_ids:
            continue
        descriptors.append(
            {
                "requirement_id": requirement_id,
                "requirement_instance_id": requirement_id,
                "source_requirement_id": requirement_id,
                "requirement": requirement,
                "original_requirements": [requirement],
                "canonical_skill": "",
                "requirement_type": "responsibility",
                "requirement_priority": "must_have",
            }
        )
        seen_ids.add(requirement_id)
    return descriptors


def _experience_evidence_facts(
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    *,
    evidence_projection: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    items = list((evidence_projection or build_evidence_projection(profile)).get("items") or [])
    full_config = _experience_mode_config(config, "full")
    facts: list[dict[str, Any]] = []
    for descriptor in _experience_requirement_descriptors(job, full_config):
        requirement_ref = _descriptor_requirement_ref(descriptor)
        requirement_text = str(descriptor.get("requirement") or "")
        policy = experience_requirement_policy(requirement_text, descriptor)
        capability_ids: list[str] = []
        qualified_ids: list[str] = []
        professional_ids: list[str] = []
        qualified_professional_ids: list[str] = []
        project_ids: list[str] = []
        for item in items:
            evidence_id = str(item.get("evidence_id") or "").strip()
            if not evidence_id:
                continue
            if descriptor.get("requirement_type") == "responsibility":
                # Match exactly the same individual support fragments as
                # Stage 5. Parent metadata and disconnected sentences may
                # overlap for retrieval, but do not jointly attest a duty.
                assessments = [
                    _assess_responsibility_support(
                        requirement_text, str(fragment.get("text") or ""), item, full_config,
                    )
                    for fragment in _support_fragments(item, full_config)
                ]
                capability_match = any(assessment["direct_scope_match"] for assessment in assessments)
                qualified_match = any(assessment["verified_support"] for assessment in assessments)
            else:
                assessment = _assess_requirement_support(item, descriptor, full_config)
                capability_match = bool(assessment.get("canonical_match"))
                qualified_match = bool(assessment.get("qualified_support"))
            if not capability_match:
                continue
            capability_ids.append(evidence_id)
            if qualified_match:
                qualified_ids.append(evidence_id)
            if _is_project_evidence(item):
                project_ids.append(evidence_id)
            if _is_professional_experience_evidence(item):
                professional_ids.append(evidence_id)
                if qualified_match:
                    qualified_professional_ids.append(evidence_id)
        facts.append(
            {
                "requirement_id": requirement_ref,
                "requirement": requirement_text,
                "requirement_type": descriptor.get("requirement_type") or "skill",
                "experience_shaped": bool(policy["experience_shaped"]),
                "explicit_project_acceptance": bool(policy["explicit_project_acceptance"]),
                "gap_reasons": list(policy["gap_reasons"]),
                "capability_evidence_ids": list(dict.fromkeys(capability_ids)),
                "qualified_evidence_ids": list(dict.fromkeys(qualified_ids)),
                "project_evidence_ids": list(dict.fromkeys(project_ids)),
                "professional_evidence_ids": list(dict.fromkeys(professional_ids)),
                "qualified_professional_evidence_ids": list(dict.fromkeys(qualified_professional_ids)),
            }
        )
    return facts


def should_route_loose_experience_review(
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    *,
    evidence_projection: dict[str, Any] | None = None,
) -> bool:
    """Return whether Loose should review a project-backed experience gap."""
    if resolve_experience_evidence_mode(config) != "loose":
        return False
    if not _loose_project_review_allowed(job, profile, config):
        return False
    facts = _experience_evidence_facts(
        job,
        profile,
        config,
        evidence_projection=evidence_projection,
    )
    if not facts or not any(item["experience_shaped"] for item in facts):
        return False
    project_backed_gap = False
    for item in facts:
        capability_ids = list(item["capability_evidence_ids"])
        qualified_ids = list(item["qualified_evidence_ids"])
        if not capability_ids:
            return False
        if item["experience_shaped"] and not item["explicit_project_acceptance"]:
            if item["qualified_professional_evidence_ids"]:
                continue
            if item["project_evidence_ids"]:
                project_backed_gap = True
            else:
                return False
        elif not qualified_ids:
            return False
    return project_backed_gap


def _loose_project_review_allowed(
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
) -> bool:
    """Keep Loose project promotion conservative for senior/professional roles."""
    seniority_values = [
        job.get("seniority"),
        job.get("experience_level"),
        dict(profile.get("preferences") or {}).get("seniority_target"),
    ]
    normalized = {
        _normalise_seniority(str(value), config)
        for value in seniority_values
        if str(value or "").strip()
    }
    if normalized.intersection({"senior", "lead", "manager", "director"}):
        return False
    try:
        if float(profile.get("years_experience")) >= 5.0:
            return False
    except (TypeError, ValueError):
        pass
    for descriptor in _experience_requirement_descriptors(job, _experience_mode_config(config, "full")):
        requirement_text = str(descriptor.get("requirement") or "").casefold()
        policy = experience_requirement_policy(requirement_text, descriptor)
        if policy["experience_shaped"] and re.search(
            r"\b(?:professional|employment|employed|work history)\b",
            requirement_text,
        ) and not policy["explicit_project_acceptance"]:
            return False
    return True


def build_experience_evidence_summary(
    *,
    requirement_coverage: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
    config: dict[str, Any] | None,
) -> dict[str, Any]:
    mode = resolve_experience_evidence_mode(config)
    evidence_by_id = {
        str(item.get("evidence_id") or ""): item
        for item in evidence
        if isinstance(item, dict) and str(item.get("evidence_id") or "")
    }
    capability_supported: list[str] = []
    professional_verified: list[str] = []
    professional_unverified: list[str] = []
    gaps: list[dict[str, Any]] = []
    for row in requirement_coverage:
        if not isinstance(row, dict):
            continue
        requirement_id = str(
            row.get("requirement_instance_id")
            or row.get("requirement_id")
            or row.get("source_requirement_id")
            or ""
        ).strip()
        if not requirement_id:
            continue
        requirement = str(row.get("requirement") or "")
        policy = experience_requirement_policy(requirement, row)
        if row.get("experience_shaped"):
            policy["experience_shaped"] = True
        selected_ids = [
            str(value)
            for value in list(row.get("supporting_evidence_ids") or [])
            if str(value)
        ]
        related_ids = selected_ids or [
            str(item.get("evidence_id") or "")
            for item in evidence
            if isinstance(item, dict)
            and requirement_id in set(str(value) for value in list(item.get("canonical_requirement_ids") or []))
        ]
        project_ids = [
            evidence_id
            for evidence_id in related_ids
            if _is_project_evidence(evidence_by_id.get(evidence_id))
        ]
        professional_ids = [
            evidence_id
            for evidence_id in related_ids
            if _is_professional_experience_evidence(evidence_by_id.get(evidence_id))
        ]
        if str(row.get("selected_support") or "") == "verified" or related_ids:
            capability_supported.append(requirement_id)
        if not policy["experience_shaped"]:
            continue
        resolution_action = str(row.get("resolution_action") or "").strip()
        if (
            row.get("requirement_type") == "professional_experience"
            and str(row.get("selected_support") or "") == "verified"
        ) or (
            professional_ids and str(row.get("selected_support") or "") == "verified"
        ) or (project_ids and policy["explicit_project_acceptance"]):
            professional_verified.append(requirement_id)
        elif resolution_action == "CONFIRM_OMIT":
            continue
        elif resolution_action == "OVERRIDE_BLOCK":
            gaps.append(
                {
                    "requirement_id": requirement_id,
                    "requirement": requirement,
                    "reasons": list(policy["gap_reasons"] or ["unsupported_professional_requirement"]),
                    "evidence_ids": list(dict.fromkeys(project_ids or related_ids)),
                }
            )
        elif project_ids or str(row.get("selected_support") or "") in {
            "relevant_unverified",
            "not_selected",
            "unsupported",
            "contradicted",
        }:
            professional_unverified.append(requirement_id)
            gaps.append(
                {
                    "requirement_id": requirement_id,
                    "requirement": requirement,
                    "reasons": list(policy["gap_reasons"] or ["unsupported_professional_requirement"]),
                    "evidence_ids": list(dict.fromkeys(project_ids or related_ids)),
                }
            )
    return {
        "policy_version": EXPERIENCE_EVIDENCE_POLICY_VERSION,
        "mode": mode,
        "capability": {
            "supported_requirement_ids": list(dict.fromkeys(capability_supported)),
        },
        "professional_experience": {
            "verified_requirement_ids": list(dict.fromkeys(professional_verified)),
            "unverified_requirement_ids": list(dict.fromkeys(professional_unverified)),
        },
        "gaps": gaps,
    }

def _scoped_cv_requirement_decisions(job, requirement_coverage, evidence, config):
    """Project exact compound proof into prewriting gaps and questions.

    Retain leaf coverage for claim provenance and human resolution. A failed
    OR alternative is not independently mandatory when another path suffices.
    For an unresolved group, a professional gap blocks AND if any child
    requires it, and OR only if every possible child requires it.
    """
    summary = build_experience_evidence_summary(
        requirement_coverage=requirement_coverage, evidence=evidence, config=config,
    )
    if not source_attested_skill_mode(job) or not any(
        c.get("compound_operator") for c in job.get("mandatory_clauses") or [] if isinstance(c, dict)
    ):
        return summary, requirement_coverage

    # Stage 5 candidate proof is not the Stage 7 writing budget. Retain its
    # exact scoped evidence for the decision view; the content plan separately
    # checks which evidence was actually selected and approved.
    evidence_ids = {str(item.get("evidence_id") or "") for item in evidence}
    for state in (job.get("clause_coverage") or {}).get("states") or []:
        evidence_ids.update(str(eid) for eid in state.get("evidence_ids") or [])
    analysis = {"requirement_coverage": requirement_coverage}
    states, links, root_of = generation_requirement_support(analysis, job, evidence_ids)
    occurrences, roots = skill_requirement_tree(job)
    by_id = {row.occurrence_id: row for row in occurrences}
    compound_roots = {r.occurrence_id for r in roots if r.child_occurrence_ids}
    if not compound_roots:
        return summary, requirement_coverage
    root_states = {row["occurrence_id"]: row["state"] for row in states}

    # A verified candidate answer can resolve a current leaf even if the
    # original Stage 5 snapshot was unresolved. Use the same scoped evaluator
    # rather than treating an answer about one leaf as proof of all siblings.
    resolved = {str(row.get("resolution_id") or "") for row in requirement_coverage
                if row.get("resolution_action") == "RESOLVE_WITH_ANSWER" and row.get("selected_support") == "verified"}
    if resolved:
        fresh_job = {k: v for k, v in job.items() if k != "clause_coverage"}
        fresh_states, fresh_links, _ = generation_requirement_support(analysis, fresh_job, evidence_ids | resolved)
        for row in fresh_states:
            if row["state"] == "S":
                root_states[row["occurrence_id"]] = "S"
        links = {oid: list(dict.fromkeys([*links.get(oid, []), *fresh_links.get(oid, [])]))
                 for oid in set(links) | set(fresh_links)}

    def satisfied(oid):
        if oid in root_states:
            return root_states[oid] == "S"
        row = by_id.get(oid)
        if row is None:
            return False
        if not row.child_occurrence_ids:
            return bool(links.get(oid))
        if row.qualifiers.get("parts") or row.qualifiers.get("required_parts"):
            return False
        checks = [satisfied(child) for child in row.child_occurrence_ids]
        return any(checks) if row.compound_operator == "OR" else all(checks)

    inactive, alternative_context = set(), {}
    def visit(oid, covered=False, alternative=None):
        row = by_id.get(oid)
        if row is None:
            return
        if row.child_occurrence_ids:
            covered = covered or satisfied(oid)
            if row.compound_operator == "OR":
                alternative = row.source_wording
            for child in row.child_occurrence_ids:
                visit(child, covered, alternative)
        else:
            if covered:
                inactive.add(oid)
            elif alternative:
                alternative_context[oid] = alternative

    def occurrence_id(row):
        return str(row.get("occurrence_id") or row.get("source_requirement_id") or "")

    def descriptor_id(row):
        return str(row.get("requirement_instance_id") or row.get("requirement_id") or row.get("source_requirement_id") or "")

    for oid in compound_roots:
        visit(oid)
    managed = {oid for oid, root in root_of.items() if root in compound_roots}
    managed_refs = {descriptor_id(row): occurrence_id(row) for row in requirement_coverage
                    if occurrence_id(row) in managed}
    professional = summary["professional_experience"]
    gaps_by_leaf = {
        managed_refs[ref] for ref in professional["unverified_requirement_ids"]
        if ref in managed_refs
    }

    source = str(job.get("description_cleaned") or job.get("description") or "")
    clauses = {str(c.get("occurrence_id")): c for c in job.get("mandatory_clauses") or []
               if isinstance(c, dict) and c.get("occurrence_id") and c.get("source_grounding") == "verified"}

    def has_shared_experience_scope(oid, children):
        parent = clauses.get(oid)
        direct = [clauses.get(child) for child in children]
        if (not parent or exact_clause_quote(parent, source) is None
                or not direct or any(c is None or exact_clause_quote(c, source) is None for c in direct)):
            return False
        span = parent["source_spans"][0]
        child_spans = [c["source_spans"][0] for c in direct]
        shared_text = source[span["start"]:min(c["start"] for c in child_spans)] + " " + source[max(c["end"] for c in child_spans):span["end"]]
        policy = experience_requirement_policy(shared_text)
        return policy["experience_shaped"] and not policy["explicit_project_acceptance"]

    def blocked(oid):
        if satisfied(oid):
            return False
        row = by_id.get(oid)
        if row is None or not row.child_occurrence_ids:
            return oid in gaps_by_leaf
        checks = [blocked(child) for child in row.child_occurrence_ids]
        if row.compound_operator == "OR":
            # Preserve an existing professional gap when the exact shared
            # source prefix/suffix requires experience across every branch.
            return all(checks) or (any(checks) and has_shared_experience_scope(oid, row.child_occurrence_ids))
        return any(checks)

    original_gaps = summary["gaps"]
    professional["unverified_requirement_ids"] = [
        ref for ref in professional["unverified_requirement_ids"] if ref not in managed_refs
    ]
    summary["gaps"] = [gap for gap in original_gaps if gap["requirement_id"] not in managed_refs]
    for root in roots:
        oid = root.occurrence_id
        if oid not in compound_roots or not blocked(oid):
            continue
        leaf_gaps = [gap for gap in original_gaps
                     if root_of.get(managed_refs.get(gap["requirement_id"], "")) == oid
                     and managed_refs[gap["requirement_id"]] not in inactive]
        professional["unverified_requirement_ids"].append(oid)
        summary["gaps"].append({
            "requirement_id": oid, "requirement": root.source_wording,
            "reasons": list(dict.fromkeys(reason for gap in leaf_gaps for reason in gap.get("reasons", []))),
            "evidence_ids": list(dict.fromkeys(eid for gap in leaf_gaps for eid in gap.get("evidence_ids", []))),
        })
    summary["source_attested_compound_states"] = [
        {**row, "state": root_states[row["occurrence_id"]]} for row in states
        if row["occurrence_id"] in compound_roots
    ]
    questions = [
        {**row, "alternative_requirement_context": alternative_context[occurrence_id(row)]}
        if occurrence_id(row) in alternative_context else row
        for row in requirement_coverage if occurrence_id(row) not in inactive
    ]
    return summary, questions


def resolve_ranked_job_fit(
    job: dict[str, Any],
    config: dict[str, Any],
    *,
    fit_classification_override: FitClassification | None = None,
) -> FitClassification | None:
    if fit_classification_override in _FIT_LABEL_ORDER:
        return fit_classification_override
    score_state = normalize_score_state(job)
    if score_state["score_status"] != SCORE_STATUS_VALID:
        return None
    resolved_label = resolve_fit_label_for_row(job, config)
    return cast(FitClassification, resolved_label) if resolved_label in _FIT_LABEL_ORDER else None




def _authoritative_ranking_fit_label(
    job: dict[str, Any],
    fit_classification: FitClassification | None,
) -> FitClassification | None:
    del job
    if fit_classification is None:
        return None
    return fit_classification



def _build_cv_analysis_trace_record(
    *,
    job: dict[str, Any],
    status: AnalysisStatus,
    analysis_input_fingerprint: str | None,
    evidence_selection_summary: dict[str, Any] | None,
    requirement_coverage: list[dict[str, Any]] | None,
    section_confidence_hints: dict[str, str] | None,
    error: ErrorPayload | None,
) -> dict[str, Any]:
    identity_keys = job_identity_keys(job)
    canonical_identity = identity_keys[0] if identity_keys else extract_job_title(job)
    normalized_summary = dict(evidence_selection_summary or {})
    selection_policy = dict(normalized_summary.get("selection_policy") or {})
    requirement_gain_weight = selection_policy.get("requirement_gain_weight")
    selected_evidence_count = int(normalized_summary.get("selected_evidence_count") or 0)
    fallback_used = bool(normalized_summary.get("fallback_used", False))
    error_summary = dict(error) if isinstance(error, dict) else None
    trace_status = "degraded" if status == ANALYSIS_FAILED_STATUS else "completed"
    trace_required_skills = list(job.get("required_skills_canonical") or [])
    if not trace_required_skills:
        trace_required_skills = list(job.get("required_skills") or [])

    trace_preferred_skills = list(job.get("preferred_skills_canonical") or [])
    if not trace_preferred_skills:
        trace_preferred_skills = list(job.get("preferred_skills") or [])
    coverage_rows = [
        dict(item)
        for item in list(requirement_coverage or [])
        if isinstance(item, dict)
    ]
    selected_support_ids = list(dict.fromkeys(
        str(evidence_id)
        for item in coverage_rows
        for evidence_id in list(item.get("supporting_evidence_ids") or [])
        if str(evidence_id)
    ))
    verified_count = sum(
        str(item.get("selected_support") or "") == "verified"
        for item in coverage_rows
    )
    return {
        "trace_schema_version": "stage_execution_trace_record_v1",
        "trace_family": "stage_execution_trace",
        "step_id": "cv_analysis",
        "trace_status": trace_status,
        "record_id": canonical_identity,
        "scope_type": "job",
        "scope_key": canonical_identity,
        "status": status,
        "attempts": [
            {
                "attempt_index": 1,
                "attempt_type": "analysis",
                "attempt_status": status,
                "provider_status": "failed" if status == ANALYSIS_FAILED_STATUS else "completed",
            }
        ],
        "input_summary": {
            "analysis_input_fingerprint": analysis_input_fingerprint,
            "required_skills_count": len(trace_required_skills),
            "requirement_count": len(coverage_rows),
            "preferred_skills_count": len(trace_preferred_skills),
            "responsibilities_count": len(list(job.get("responsibilities") or [])),
        },
        "output_summary": {
            "selected_evidence_count": selected_evidence_count,
            "fallback_used": fallback_used,
            "requirement_coverage_count": len(list(requirement_coverage or [])),
            "verified_requirement_count": verified_count,
            "unresolved_requirement_count": max(len(coverage_rows) - verified_count, 0),
            "selected_supporting_evidence_ids": selected_support_ids,
            "requirement_gain_weight": float(
                requirement_gain_weight if requirement_gain_weight is not None else 0.10
            ),
            "section_confidence_present": bool(section_confidence_hints),
        },
        "validation_summary": {
            "status": "not_run",
        },
        "repair_summary": {
            "repair_attempted": False,
            "repair_attempts": 0,
        },
        "error_summary": error_summary,
    }


def build_decision_chain(
    *,
    job: dict[str, Any],
    fit_classification: FitClassification | None,
    cv_analysis_status: str,
    cv_status: str,
    ranking_fit_label: FitClassification | None = None,
) -> dict[str, Any]:
    resolved_ranking_fit_label = (
        ranking_fit_label
        if ranking_fit_label in _FIT_LABEL_ORDER
        else _authoritative_ranking_fit_label(job, fit_classification)
    )
    ranking_fit_source = (
        "baseline_fit_thresholds"
        if resolved_ranking_fit_label is not None
        else "missing_baseline_fit"
    )
    return {
        "shortlist": {
            "status": shortlist_status_for_ranked_job(job),
            "advanced_to_scoring": True,
        },
        "primary_fit": {
            "source": ranking_fit_source,
            "label": resolved_ranking_fit_label,
        },
        "cv_analysis": {
            "status": cv_analysis_status,
            "completed": cv_analysis_status not in {
                "not_run",
                "failed",
                BLOCKED_BY_RERANKER_STATUS,
                HANDOFF_CONTRACT_FAILED_STATUS,
            },
        },
        "cv_generation": {
            "status": cv_status,
            "attempted": cv_status not in {
                "not_applicable",
                "not_attempted",
                SKIPPED_FIT_GATE_STATUS,
            },
        },
        "validation": {
            "status": validation_status_for_cv_status(cv_status),
        },
    }


def build_cv_analysis_record(
    *,
    job: dict[str, Any],
    status: AnalysisStatus,
    analysis_input_fingerprint: str | None,
    analysis_reuse_status: str,
    evidence_payload: list[dict[str, Any]],
    evidence_selection_summary: dict[str, Any] | None,
    gap_summary: dict[str, Any] | None,
    requirement_coverage: list[dict[str, Any]] | None,
    section_confidence_hints: dict[str, str] | None,
    do_not_claim: list[str] | None,
    fit_classification: FitClassification | None,
    ranking_fit_label: FitClassification | None = None,
    error: ErrorPayload | None,
    experience_evidence_summary: dict[str, Any] | None = None,
    analysis_input_components: dict[str, Any] | None = None,
    reuse_decision: dict[str, Any] | None = None,
    uncertainties: list[dict[str, Any]] | None = None,
    candidate_profile_id: str = "",
    candidate_profile_revision: str = "",
    requirement_resolutions: list[dict[str, Any]] | None = None,
) -> CvAnalysisRecord:
    cv_status = cv_generation_status_for_analysis_status(status)
    resolved_reuse_decision = reuse_decision or build_reuse_decision(
        decision=analysis_reuse_status,
        reason_code=analysis_reuse_status,
        fingerprint=analysis_input_fingerprint,
        source_artifact_type="cv_analysis",
    )
    resolved_evidence_payload = _append_resolution_evidence(
        evidence_payload,
        requirement_coverage,
        requirement_resolutions,
    )
    evidence_used = build_evidence_used(resolved_evidence_payload)
    resolved_experience_evidence_summary = dict(
        experience_evidence_summary
        or build_experience_evidence_summary(
            requirement_coverage=list(requirement_coverage or []),
            evidence=resolved_evidence_payload,
            config={
                "cv_analysis": {
                    "experience_evidence_mode": str(
                        (analysis_input_components or {}).get("experience_evidence_mode") or "full"
                    )
                }
            },
        )
    )
    trace_record = _build_cv_analysis_trace_record(
        job=job,
        status=status,
        analysis_input_fingerprint=analysis_input_fingerprint,
        evidence_selection_summary=evidence_selection_summary,
        requirement_coverage=requirement_coverage,
        section_confidence_hints=section_confidence_hints,
        error=error,
    )
    resolved_uncertainties = list(uncertainties if uncertainties is not None else _build_requirement_uncertainties(
        list(requirement_coverage or []),
        evidence_selection_summary,
        requirement_resolutions,
        candidate_profile_id=candidate_profile_id,
        candidate_profile_revision=candidate_profile_revision,
    ))
    for uncertainty in resolved_uncertainties:
        if candidate_profile_id and not str(uncertainty.get("candidate_profile_id") or "").strip():
            uncertainty["candidate_profile_id"] = candidate_profile_id
        if candidate_profile_revision and not str(uncertainty.get("candidate_profile_revision") or "").strip():
            uncertainty["candidate_profile_revision"] = candidate_profile_revision
    return {
        "raw_job_fingerprint": str(job.get("raw_job_fingerprint") or ""),
        "job_url": extract_job_url(job),
        "job_title": extract_job_title(job),
        "status": status,
        "analysis_input_fingerprint": analysis_input_fingerprint,
        "analysis_input_components": dict(analysis_input_components or {}),
        "analysis_reuse_status": analysis_reuse_status,
        "reuse_decision": dict(resolved_reuse_decision),
        "ranking_fit_label": (
            ranking_fit_label
            if ranking_fit_label in _FIT_LABEL_ORDER
            else _authoritative_ranking_fit_label(job, fit_classification)
        ),
        "fit_classification": fit_classification,
        "decision_chain": build_decision_chain(
            job=job,
            fit_classification=fit_classification,
            cv_analysis_status=status,
            cv_status=cv_status,
            ranking_fit_label=ranking_fit_label,
        ),
        "job_snapshot": dict(job),
        "evidence_payload": resolved_evidence_payload,
        "evidence_used": evidence_used,
        "evidence_selection_summary": dict(evidence_selection_summary or {}),
        "experience_evidence_summary": resolved_experience_evidence_summary,
        "candidate_profile_id": candidate_profile_id,
        "candidate_profile_revision": candidate_profile_revision,
        "gap_summary": gap_summary,
        "requirement_coverage": list(requirement_coverage or []),
        "section_confidence_hints": dict(section_confidence_hints or {}),
        "do_not_claim": list(do_not_claim or []),
        "outcome_reason": error if status in {SKIPPED_FIT_GATE_STATUS, BLOCKED_BY_RERANKER_STATUS} else None,
        "error": error if status not in {SKIPPED_FIT_GATE_STATUS, BLOCKED_BY_RERANKER_STATUS} else None,
        "cv_analysis_trace": trace_record,
        "uncertainties": resolved_uncertainties,
        "ranking_cv_handoff": (
            dict(job.get("ranking_cv_handoff"))
            if isinstance(job.get("ranking_cv_handoff"), Mapping)
            else None
        ),
    }


def _build_requirement_uncertainties(
    requirement_coverage: list[dict[str, Any]],
    evidence_selection_summary: dict[str, Any] | None,
    requirement_resolutions: list[dict[str, Any]] | None = None,
    *,
    candidate_profile_id: str = "",
    candidate_profile_revision: str = "",
) -> list[dict[str, Any]]:
    source_fingerprint = str((evidence_selection_summary or {}).get("projection_fingerprint") or "")
    rows: list[dict[str, Any]] = []
    for item in requirement_coverage:
        status = str(item.get("selected_support") or "unsupported").strip().lower()
        resolution_action = str(item.get("resolution_action") or "").strip()
        if status == "verified" or resolution_action == "CONFIRM_OMIT":
            continue
        requirement_ref = str(item.get("requirement_instance_id") or item.get("requirement_id") or "").strip()
        if not requirement_ref:
            continue
        disposition = {
            "not_selected": UncertaintyDisposition.BLOCK_CLAIM,
            "relevant_unverified": UncertaintyDisposition.ASK_CANDIDATE,
            "unsupported": UncertaintyDisposition.AUTO_OMIT,
        }.get(status, UncertaintyDisposition.REVIEW_CONFLICT)
        rows.append(
            build_requirement_uncertainty(
                reason=f"requirement_support_{status}",
                requirement_instance_id=requirement_ref,
                affected_fact=str(item.get("requirement") or item.get("canonical_skill") or requirement_ref),
                question=(
                    f"Alternative within {item['alternative_requirement_context']}: can you confirm experience with "
                    f"{item.get('requirement') or item.get('canonical_skill') or requirement_ref}?"
                    if item.get("alternative_requirement_context") else
                    f"Can you confirm experience with {item.get('requirement') or item.get('canonical_skill') or requirement_ref}?"
                ),
                recommended_disposition=disposition,
                evidence_ids=list(item.get("supporting_evidence_ids") or item.get("pool_supporting_evidence_ids") or []),
                candidate_profile_id=candidate_profile_id,
                candidate_profile_revision=candidate_profile_revision,
                source_profile_fingerprint=source_fingerprint,
                resolution_key=requirement_ref,
            )
        )
    return rows


def _resolution_map(
    requirement_resolutions: list[dict[str, Any]] | None,
) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (
            str(item.get("requirement_instance_id") or "").strip(),
            str(item.get("resolution_key") or "").strip(),
        ): dict(item)
        for item in list(requirement_resolutions or [])
        if isinstance(item, dict)
        and str(item.get("requirement_instance_id") or "").strip()
        and str(item.get("resolution_key") or "").strip()
    }


def _resolution_evidence_metadata(
    resolution_payload: dict[str, Any],
    answer_text: str,
) -> dict[str, str]:
    source_section = str(resolution_payload.get("source_section") or "").strip().lower()
    evidence_type = str(resolution_payload.get("evidence_type") or "").strip().lower()
    if source_section in {"experience", "experiences", "employment", "work_history"}:
        return {"evidence_type": evidence_type or "candidate_resolution", "source_section": source_section}
    if evidence_type == "experience_entry":
        return {"evidence_type": evidence_type, "source_section": source_section or "experiences"}
    explicit_professional_context = re.search(
        r"\b(?:professional|employment|employed|commercial|workplace|production|company|employer|team)\b"
        r"|\b(?:worked|working|served|interned)\s+(?:at|for)\s+[A-Z][\w&.-]+",
        str(answer_text or ""),
    )
    return {
        "evidence_type": evidence_type or "candidate_resolution",
        "source_section": "experiences" if explicit_professional_context else "candidate_resolution",
    }


def _append_resolution_evidence(
    evidence_payload: list[dict[str, Any]],
    requirement_coverage: list[dict[str, Any]] | None,
    requirement_resolutions: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    resolved = [dict(item) for item in list(evidence_payload or []) if isinstance(item, dict)]
    existing_ids = {str(item.get("evidence_id") or "").strip() for item in resolved}
    for item in list(requirement_coverage or []):
        if not isinstance(item, dict) or str(item.get("resolution_action") or "").strip() != "RESOLVE_WITH_ANSWER":
            continue
        resolution_id = str(item.get("resolution_id") or "").strip()
        claim = str(item.get("resolved_fact") or "").strip()
        if not resolution_id or not claim or resolution_id in existing_ids:
            continue
        resolution_payload = dict(item.get("resolution_payload") or {})
        resolved.append(
            {
                "evidence_id": resolution_id,
                **_resolution_evidence_metadata(resolution_payload, claim),
                "text": claim,
                "name": claim,
                "source_refs": [{"type": "candidate_resolution", "resolution_id": resolution_id}],
                "matched_channels": ["candidate_resolution"],
                "selection_reasons": ["profile_scoped_resolution"],
            }
        )
        existing_ids.add(resolution_id)
    return resolved

def _requirement_profile_match(
    descriptor: dict[str, Any],
    gap_summary: dict[str, Any],
    config: dict[str, Any],
) -> str:
    originals = list(descriptor.get("original_requirements") or [])
    original_keys = {str(value).strip().casefold() for value in originals if str(value).strip()}
    matched = {str(value).strip().casefold() for value in list(gap_summary.get("matched") or []) if str(value).strip()}
    missing = {str(value).strip().casefold() for value in list(gap_summary.get("missing") or []) if str(value).strip()}
    partial = list(gap_summary.get("partial") or [])
    canonical_skill = str(descriptor.get("canonical_skill") or "")
    if original_keys & matched:
        return "matched"
    if any(
        str(item.get("required") or "").strip().casefold() in original_keys
        or canonicalize_skill(str(item.get("canonical") or ""), config) == canonical_skill
        for item in partial
        if isinstance(item, dict)
    ):
        return "partial"
    if original_keys & missing:
        return "missing"
    return "missing"


def _support_ids_by_requirement(
    evidence: list[dict[str, Any]],
    requirement_support: dict[str, Any],
    key: str,
    *,
    restrict_to_evidence: bool = False,
) -> dict[str, list[str]]:
    selected_ids = {
        str(item.get("evidence_id") or "")
        for item in evidence
        if str(item.get("evidence_id") or "")
    }
    mapped = requirement_support.get(key)
    if isinstance(mapped, dict):
        return {
            str(requirement_id): list(dict.fromkeys(
                str(value)
                for value in list(evidence_ids or [])
                if not restrict_to_evidence or str(value) in selected_ids
            ))
            for requirement_id, evidence_ids in mapped.items()
        }
    derived: dict[str, list[str]] = {}
    for item in evidence:
        evidence_id = str(item.get("evidence_id") or "")
        if not evidence_id:
            continue
        for requirement_id in list(item.get("supported_requirement_ids") or []):
            derived.setdefault(str(requirement_id), []).append(evidence_id)
    return {key_: list(dict.fromkeys(value)) for key_, value in derived.items()}


def _has_relevant_unverified_support(
    descriptor: dict[str, Any],
    evidence: list[dict[str, Any]],
) -> bool:
    requirement_tokens = {
        token
        for token in str(descriptor.get("canonical_skill") or "").casefold().split()
        if token
    }
    for item in evidence:
        evidence_text = " ".join(
            str(value or "")
            for value in (
                item.get("text"),
                item.get("name"),
                item.get("scoring_context"),
            )
        ).casefold()
        if requirement_tokens and requirement_tokens <= set(evidence_text.split()):
            return True
    return False


def _answer_mentions_requirement(
    answer_text: str,
    descriptor: dict[str, Any],
    config: dict[str, Any],
) -> bool:
    if str(descriptor.get("requirement_type") or "") == "professional_experience":
        return bool(
            re.search(
                r"\b\d+(?:[.,]\d+)?\s*(?:\+\s*)?(?:years?|yrs?|months?)\b",
                str(answer_text or ""),
                re.IGNORECASE,
            )
        )
    canonical_skill = str(descriptor.get("canonical_skill") or "").strip().casefold()
    if not canonical_skill:
        return False
    terms = {canonical_skill}
    for alias, target in get_skill_synonyms(config).items():
        if canonicalize_skill(str(target), config) == canonical_skill:
            terms.add(str(alias).strip().casefold())
    for raw_requirement in list(descriptor.get("original_requirements") or []):
        raw_text = str(raw_requirement or "").strip().casefold()
        if canonical_skill in raw_text:
            terms.add(raw_text)
    normalized_answer = str(answer_text or "").casefold()
    return any(
        re.search(rf"(?<!\w){re.escape(term)}(?!\w)", normalized_answer)
        for term in terms
        if term
    )


def _numeric_experience_value(text: Any) -> float | None:
    match = re.search(
        r"(?<!\w)(\d+(?:[.,]\d+)?)\s*(?:\+\s*)?(years?|yrs?|months?)\b",
        str(text or ""),
        re.IGNORECASE,
    )
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    return value / 12.0 if match.group(2).lower().startswith(("month",)) else value


def _numeric_experience_support(
    descriptor: dict[str, Any],
    value: Any,
) -> bool | None:
    try:
        normalized_value = float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        normalized_value = None
    if normalized_value is None:
        return None
    minimum = descriptor.get("years_experience_min")
    maximum = descriptor.get("years_experience_max")
    if minimum not in (None, "") and normalized_value < float(minimum):
        return False
    if maximum not in (None, "") and normalized_value > float(maximum):
        return False
    return True


def _build_requirement_coverage(
    job: dict[str, Any],
    evidence: list[dict[str, Any]],
    *,
    gap_summary: dict[str, Any],
    evidence_selection_summary: dict[str, Any] | None,
    config: dict[str, Any],
    requirement_resolutions: list[dict[str, Any]] | None = None,
    years_candidate: Any | None = None,
) -> list[dict[str, Any]]:
    descriptors = build_required_skill_descriptors(job, config)
    requirement_support = dict((evidence_selection_summary or {}).get("requirement_support") or {})
    pool_support = _support_ids_by_requirement([], requirement_support, "pool")
    selected_support = _support_ids_by_requirement(
        evidence,
        requirement_support,
        "selected",
        restrict_to_evidence=True,
    )
    responsibility_entities = [
        entity
        for entity in list(job.get("responsibility_entities") or [])
        if isinstance(entity, dict)
    ]
    seen_responsibility_ids = set()
    for entity in responsibility_entities:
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
        if not requirement_id or not requirement_text or requirement_id in seen_responsibility_ids:
            continue
        seen_responsibility_ids.add(requirement_id)
        descriptors.append(
            {
                "requirement_id": requirement_id,
                "requirement_instance_id": requirement_id,
                "source_requirement_id": requirement_id,
                "requirement": requirement_text,
                "original_requirements": [requirement_text],
                "canonical_skill": "",
                "requirement_type": "responsibility",
                "requirement_priority": "must_have",
            }
        )
    years_bounds = normalize_experience_bounds(
        job.get("years_experience_min"),
        job.get("years_experience_max"),
    )
    normalized_min = years_bounds["min"]
    normalized_max = years_bounds["max"]
    if normalized_min is not None or normalized_max is not None:
        if normalized_min is not None and normalized_max is not None:
            requirement_text = f"At least {normalized_min} years and no more than {normalized_max} years of professional experience"
        elif normalized_min is not None:
            requirement_text = f"At least {normalized_min} years of professional experience"
        else:
            requirement_text = f"No more than {normalized_max} years of professional experience"
        if not any(
            str(item.get("requirement_id") or "") == "professional_experience:years"
            for item in descriptors
        ):
            descriptors.append(
                {
                    "requirement_id": "professional_experience:years",
                    "requirement_instance_id": "professional_experience:years",
                    "source_requirement_id": "professional_experience:years",
                    "requirement": requirement_text,
                    "original_requirements": [requirement_text],
                    "canonical_skill": "",
                    "requirement_type": "professional_experience",
                    "requirement_priority": "must_have",
                    "experience_shaped": True,
                    "years_experience_min": normalized_min,
                    "years_experience_max": normalized_max,
                }
            )
    responsibility_support = dict(requirement_support.get("responsibility") or {})
    pool_support.update(
        _support_ids_by_requirement([], responsibility_support, "pool")
    )
    selected_support.update(
        _support_ids_by_requirement(
            evidence,
            responsibility_support,
            "selected",
            restrict_to_evidence=True,
        )
    )
    resolutions = _resolution_map(requirement_resolutions)
    coverage: list[dict[str, Any]] = []
    for descriptor in descriptors:
        requirement_ref = _descriptor_requirement_ref(descriptor)
        selected_ids = list(selected_support.get(requirement_ref) or [])
        pool_ids = list(pool_support.get(requirement_ref) or [])
        if selected_ids:
            selected_status = "verified"
        elif pool_ids:
            selected_status = "not_selected"
        elif _has_relevant_unverified_support(descriptor, evidence):
            selected_status = "relevant_unverified"
        else:
            selected_status = "unsupported"
        if descriptor.get("requirement_type") == "professional_experience":
            numeric_support_ids = [
                str(item.get("evidence_id") or "")
                for item in evidence
                if _is_professional_experience_evidence(item)
                and _numeric_experience_support(
                    descriptor,
                    _numeric_experience_value(
                        " ".join(
                            str(item.get(field) or "")
                            for field in ("text", "name", "role", "business_value", "scoring_context")
                        )
                    ),
                ) is True
            ]
            numeric_support_ids = [item_id for item_id in numeric_support_ids if item_id]
            if numeric_support_ids:
                selected_ids = list(dict.fromkeys([*selected_ids, *numeric_support_ids]))
                selected_status = "verified"
            else:
                profile_support = _numeric_experience_support(
                    descriptor,
                    years_candidate,
                )
                if profile_support is True:
                    selected_status = "verified"
                elif profile_support is False:
                    selected_status = "contradicted"
        resolution = resolutions.get((requirement_ref, requirement_ref))
        if resolution is None:
            resolution = next(
                (
                    item
                    for (resolved_requirement, _), item in resolutions.items()
                    if resolved_requirement == requirement_ref
                ),
                None,
            )
        resolution_action = str((resolution or {}).get("resolution_action") or "").strip()
        resolution_payload = dict((resolution or {}).get("resolution_payload") or {})
        resolution_id = str((resolution or {}).get("resolution_id") or "").strip()
        resolved_fact = str(resolution_payload.get("answer_text") or "").strip()
        if resolution_action == "RESOLVE_WITH_ANSWER" and resolution_id:
            if resolved_fact:
                if descriptor.get("requirement_type") == "professional_experience":
                    numeric_answer_support = _numeric_experience_support(
                        descriptor,
                        _numeric_experience_value(resolved_fact),
                    )
                    assessment = {
                        "qualified_support": numeric_answer_support is True,
                        "qualifier_status": (
                            "supported"
                            if numeric_answer_support is True
                            else "contradicted"
                            if numeric_answer_support is False
                            else "unverified"
                        ),
                    }
                else:
                    answer_skills = (
                        [str(descriptor.get("canonical_skill") or "")]
                        if _answer_mentions_requirement(resolved_fact, descriptor, config)
                        else []
                    )
                    assessment = _assess_requirement_support(
                        {
                            "text": resolved_fact,
                            "skills": answer_skills,
                            **_resolution_evidence_metadata(resolution_payload, resolved_fact),
                            "support_fragments": _build_support_fragments(
                                resolved_fact,
                                answer_skills,
                            ),
                        },
                        descriptor,
                        config,
                    )
                if assessment["qualified_support"]:
                    selected_status = "verified"
                    selected_ids = list(dict.fromkeys([*selected_ids, resolution_id]))
                elif assessment["qualifier_status"] == "contradicted":
                    selected_status = "contradicted"
                else:
                    selected_status = "relevant_unverified"
            else:
                selected_status = "pending"
        elif resolution_action == "CONFIRM_OMIT":
            selected_status = "confirmed_omit"
        coverage.append(
            {
                **descriptor,
                "profile_match": _requirement_profile_match(descriptor, gap_summary, config),
                "retrieval_status": (
                    "completed"
                    if int((evidence_selection_summary or {}).get("deduped_pool_size") or 0) > 0
                    or bool(pool_support)
                    else "no_candidates"
                ),
                "pool_support": "verified" if pool_ids else "unsupported",
                "selected_support": selected_status,
                "pool_supporting_evidence_ids": pool_ids,
                "supporting_evidence_ids": selected_ids,
                "source_refs": [
                    source_ref
                    for source_ref in list(dict.fromkeys(
                        json.dumps(source_ref, sort_keys=True, ensure_ascii=False)
                        for item in evidence
                        if str(item.get("evidence_id") or "") in selected_ids
                        for source_ref in list(item.get("source_refs") or [])
                    ))
                    for source_ref in [json.loads(source_ref)]
                ],
                "support_method": (
                    "human_resolution"
                    if resolution_action in {"RESOLVE_WITH_ANSWER", "CONFIRM_OMIT", "OVERRIDE_BLOCK"}
                    else "responsibility_direct_support"
                    if descriptor.get("requirement_type") == "responsibility" and (selected_ids or pool_ids)
                    else "numeric_experience_bound"
                    if descriptor.get("requirement_type") == "professional_experience" and selected_status == "verified"
                    else "canonical_skill_link"
                    if selected_ids or pool_ids
                    else "none"
                ),
                "support_strength": (
                    "omitted"
                    if selected_status == "confirmed_omit"
                    else "supported"
                    if selected_status == "verified"
                    else "unsupported"
                ),
                "evidence_support_count": len(selected_ids),
                "resolution_id": resolution_id or None,
                "resolution_action": resolution_action or None,
                "resolved_fact": resolved_fact or None,
            }
        )
    return coverage

def _build_section_confidence_hints(
    evidence: list[dict[str, Any]],
    gap_summary: dict[str, Any] | None,
) -> dict[str, str]:
    missing_count = len(list((gap_summary or {}).get("missing") or []))
    evidence_count = len(evidence)
    if evidence_count >= 3 and missing_count == 0:
        level = "high"
    elif evidence_count >= 1:
        level = "medium"
    else:
        level = "low"
    return {
        "summary": level,
        "experience": "high" if evidence_count >= 2 else level,
        "projects": level,
        "skills": "high" if missing_count == 0 else "medium",
    }


def is_generation_ready(record: dict[str, Any]) -> bool:
    return bool(str(record.get("status") or "") == READY_FOR_GENERATION_STATUS)


def _candidate_skill_names(profile: dict[str, Any]) -> list[str]:
    candidate_skills = flatten_skills(profile)
    if candidate_skills:
        return [str(skill) for skill in candidate_skills if str(skill)]
    return [
        str(skill)
        for skill in list(profile.get("skills") or [])
        if skill
    ]


def _compact_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in mapping.items()
        if value not in ({}, [], None)
    }


def _build_evidence_selection_summary(
    evidence_bundle: dict[str, Any],
    evidence: list[dict[str, Any]],
    *,
    fallback_used: bool,
) -> dict[str, Any]:
    return _compact_mapping(
        {
            "source_profile_schema_version": evidence_bundle.get("source_profile_schema_version"),
            "projection_schema_version": evidence_bundle.get("projection_schema_version"),
            "projection_fingerprint": evidence_bundle.get("projection_fingerprint"),
            "channel_counts": normalize_analysis_channel_mapping(
                evidence_bundle.get("channel_counts") or {}
            ),
            "fallback_used": fallback_used,
            "effective_channel_pool_size": int(evidence_bundle.get("effective_channel_pool_size") or 0),
            "merged_pool_size": int(evidence_bundle.get("merged_pool_size") or 0),
            "deduped_pool_size": int(evidence_bundle.get("deduped_pool_size") or 0),
            "selected_evidence_count": len(evidence),
            "selected_evidence_ids": list(evidence_bundle.get("selected_evidence_ids") or []),
            "canonical_evidence_ids": list(evidence_bundle.get("canonical_evidence_ids") or []),
            "retrieved_evidence_ids": list(evidence_bundle.get("retrieved_evidence_ids") or []),
            "unselected_top_candidates": list(evidence_bundle.get("unselected_top_candidates") or []),
            "requirement_support": dict(evidence_bundle.get("requirement_support") or {}),
            "selection_policy": dict(evidence_bundle.get("selection_policy") or {}),
            "hybrid_alignment": normalize_analysis_channel_mapping(
                evidence_bundle.get("hybrid_alignment") or {}
            ),
            "semantic_alignment": dict(evidence_bundle.get("semantic_alignment") or {}),
        }
    )


_REUSABLE_ANALYSIS_STATUSES = {READY_FOR_GENERATION_STATUS, SKIPPED_FIT_GATE_STATUS}
_REUSABLE_RECORD_REQUIRED_FIELDS = frozenset(
    {
        "raw_job_fingerprint",
        "job_url",
        "job_title",
        "status",
        "analysis_input_fingerprint",
        "analysis_input_components",
        "analysis_reuse_status",
        "reuse_decision",
        "ranking_fit_label",
        "fit_classification",
        "decision_chain",
        "job_snapshot",
        "evidence_payload",
        "evidence_used",
        "evidence_selection_summary",
        "gap_summary",
        "requirement_coverage",
        "section_confidence_hints",
        "do_not_claim",
        "outcome_reason",
        "error",
        "cv_analysis_trace",
    }
)


def _build_analysis_input_components(
    payload: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    def _hash(value: Any) -> str:
        seed = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()

    components = {
        "contract_fingerprint": str(payload.get("contract_fingerprint") or ""),
        "profile_payload_hash": _hash(dict(payload.get("profile") or {})),
        "job_payload_hash": _hash(dict(payload.get("job") or {})),
        "candidate_profile_id": str(payload.get("candidate_profile_id") or ""),
        "candidate_profile_revision": str(payload.get("candidate_profile_revision") or ""),
        "candidate_profile_checksum": str(payload.get("candidate_profile_checksum") or ""),
    }
    components["requirement_support_policy_version"] = str(
        payload.get("requirement_support_policy_version")
        or REQUIREMENT_SUPPORT_POLICY_VERSION
    )
    components["experience_evidence_policy_version"] = str(
        payload.get("experience_evidence_policy_version")
        or EXPERIENCE_EVIDENCE_POLICY_VERSION
    )
    components["experience_evidence_mode"] = str(
        resolve_experience_evidence_mode(config)
    )
    components["requirement_resolutions_hash"] = _hash(list(payload.get("requirement_resolutions") or []))
    return components


def _validate_analysis_inputs(
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    top_k: int | None,
) -> None:
    for name, value in (("job", job), ("profile", profile), ("config", config)):
        if not isinstance(value, Mapping):
            raise TypeError(f"{name} must be a mapping")
    if top_k is not None and (isinstance(top_k, bool) or not isinstance(top_k, int)):
        raise TypeError("top_k must be an integer")


def _reuse_rejection_reason(
    reusable_record: dict[str, Any] | None,
    *,
    analysis_input_fingerprint: str,
    analysis_input_components: dict[str, Any],
) -> str | None:
    if not isinstance(reusable_record, dict):
        return "no_reusable_snapshot_match"
    if str(reusable_record.get("status") or "") not in _REUSABLE_ANALYSIS_STATUSES:
        return "reusable_status_not_eligible"
    if not _REUSABLE_RECORD_REQUIRED_FIELDS.issubset(reusable_record):
        return "incomplete_reusable_record"
    prior_components = dict(reusable_record.get("analysis_input_components") or {})
    provenance_fields = (
        "candidate_profile_id",
        "candidate_profile_revision",
        "candidate_profile_checksum",
    )
    if any(not str(analysis_input_components.get(field) or "").strip() for field in provenance_fields):
        return "managed_profile_provenance_missing"
    if any(not str(prior_components.get(field) or "").strip() for field in provenance_fields):
        return "managed_profile_provenance_missing"
    for field in provenance_fields:
        if str(prior_components.get(field) or "") != str(analysis_input_components.get(field) or ""):
            return f"{field}_changed"
    if str(reusable_record.get("analysis_input_fingerprint") or "") != analysis_input_fingerprint:
        return "analysis_input_fingerprint_mismatch"
    if str(prior_components.get("contract_fingerprint") or "") != str(
        analysis_input_components.get("contract_fingerprint") or ""
    ):
        return "contract_fingerprint_changed"
    if str(prior_components.get("requirement_support_policy_version") or "") != REQUIREMENT_SUPPORT_POLICY_VERSION:
        return "requirement_support_policy_version_changed"
    if str(prior_components.get("experience_evidence_policy_version") or EXPERIENCE_EVIDENCE_POLICY_VERSION) != EXPERIENCE_EVIDENCE_POLICY_VERSION:
        return "experience_evidence_policy_version_changed"
    if str(prior_components.get("experience_evidence_mode") or "full") != str(
        analysis_input_components.get("experience_evidence_mode") or "full"
    ):
        return "experience_evidence_mode_changed"
    return None


def _rebuild_reused_record(
    *,
    job: dict[str, Any],
    reusable_record: dict[str, Any],
    analysis_input_fingerprint: str,
    analysis_input_components: dict[str, Any],
    ranking_fit_label: FitClassification | None,
) -> CvAnalysisRecord:
    status = cast(AnalysisStatus, str(reusable_record["status"]))
    fit_value = str(ranking_fit_label or reusable_record.get("fit_classification") or "")
    fit_classification = cast(FitClassification, fit_value) if fit_value in _FIT_LABEL_ORDER else None
    prior_error = (
        reusable_record.get("outcome_reason")
        if status in {SKIPPED_FIT_GATE_STATUS, BLOCKED_BY_RERANKER_STATUS}
        else reusable_record.get("error")
    )
    return build_cv_analysis_record(
        job=job,
        status=status,
        analysis_input_fingerprint=analysis_input_fingerprint,
        analysis_input_components=analysis_input_components,
        analysis_reuse_status="reused_exact_match",
        reuse_decision=build_reuse_decision(
            decision="reused_exact_match",
            reason_code="exact_fingerprint_match",
            fingerprint=analysis_input_fingerprint,
            source_artifact_type="cv_analysis",
        ),
        evidence_payload=list(reusable_record.get("evidence_payload") or []),
        evidence_selection_summary=dict(reusable_record.get("evidence_selection_summary") or {}),
        gap_summary=reusable_record.get("gap_summary"),
        requirement_coverage=list(reusable_record.get("requirement_coverage") or []),
        **({"experience_evidence_summary": reusable_record.get("experience_evidence_summary"),
            "uncertainties": reusable_record.get("uncertainties")} if source_attested_skill_mode(job) else {}),
        section_confidence_hints=dict(reusable_record.get("section_confidence_hints") or {}),
        do_not_claim=list(reusable_record.get("do_not_claim") or []),
        fit_classification=fit_classification,
        ranking_fit_label=ranking_fit_label,
        error=cast(ErrorPayload | None, prior_error),
    )


def analyze_ranked_job(
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    *,
    top_k: int | None = None,
    reusable_record: dict[str, Any] | None = None,
    fit_classification_override: FitClassification | None = None,
    evidence_projection: dict[str, Any] | None = None,
    ranking_cv_handoff: dict[str, Any] | None = None,
) -> CvAnalysisRecord:
    _validate_analysis_inputs(job, profile, config, top_k)
    job = dict(job)
    if isinstance(ranking_cv_handoff, Mapping):
        job["ranking_cv_handoff"] = dict(ranking_cv_handoff)
    stage6_profile = profile
    pipeline_config = config.get("pipeline") if isinstance(config.get("pipeline"), Mapping) else {}
    final_top_n = int(pipeline_config.get("final_top_n", 15))
    authoritative_stage6_handoff = _valid_stage6_handoff(
        job, stage6_profile, final_top_n=final_top_n
    )
    handoff_payload_present = isinstance(job.get("stage6_to_stage7_handoff"), Mapping)
    handoff_expected = (
        handoff_payload_present
        or str(job.get("stage5_admission", {}).get("admitted") if isinstance(job.get("stage5_admission"), Mapping) else "").lower() == "true"
        or (
            isinstance(job.get("final_rank"), int)
            and not isinstance(job.get("final_rank"), bool)
            and int(job.get("final_rank") or 0) >= 1
        )
    )
    if handoff_expected and authoritative_stage6_handoff is None:
        return _handoff_failure_record(
            job,
            stage6_profile,
            "handoff_contract_invalid" if handoff_payload_present else "handoff_missing",
        )
    raw_requirement_resolutions = [
        dict(item)
        for item in list(config.get("_requirement_resolutions") or [])
        if isinstance(item, dict)
    ]
    if raw_requirement_resolutions:
        profile_id = str(runtime_profile_value(profile, "candidate_profile_id") or "").strip()
        profile_revision = str(
            runtime_profile_value(
                profile, "candidate_profile_revision", runtime_profile_value(profile, "revision")
            )
            or ""
        ).strip()
        source_profile_fingerprint = str(
            (evidence_projection or build_evidence_projection(profile)).get("fingerprint") or ""
        ).strip()
        requirement_resolutions = [
            item
            for item in raw_requirement_resolutions
            if str(item.get("candidate_profile_id") or "").strip() == profile_id
            and str(item.get("candidate_profile_revision") or "").strip() == profile_revision
            and str(item.get("source_profile_fingerprint") or "").strip() == source_profile_fingerprint
        ]
    else:
        requirement_resolutions = []
    ranking_fit_label: FitClassification | None = None
    resolved_baseline_fit_label = resolve_fit_label_for_row(job, config)
    analysis_input_fingerprint: str | None = None
    analysis_input_components: dict[str, Any] = {}
    reuse_reason = "no_reusable_snapshot_match"
    evidence: list[dict[str, Any]] = []
    evidence_selection_summary: dict[str, Any] = {}
    gap_summary: dict[str, Any] | None = None
    loose_experience_review = False
    try:
        profile_years_experience = profile.get("years_experience")
        profile = converge_candidate_profile_for_runtime(profile)
        candidate_profile_id = str(runtime_profile_value(profile, "candidate_profile_id") or "")
        candidate_profile_revision = str(
            runtime_profile_value(
                profile, "candidate_profile_revision", runtime_profile_value(profile, "revision")
            )
            or ""
        )
        profile_years_experience = profile.get("years_experience", profile_years_experience)
        ranking_fit_label = resolve_ranked_job_fit(
            job,
            config,
            fit_classification_override=fit_classification_override,
        )
        if ranking_fit_label is None:
            return build_cv_analysis_record(
                job=job,
                status=cast(AnalysisStatus, BLOCKED_BY_RERANKER_STATUS),
                analysis_input_fingerprint=None,
                analysis_input_components={},
                analysis_reuse_status="not_run_ranking_unavailable",
                reuse_decision=build_reuse_decision(
                    decision="not_run_ranking_unavailable",
                    reason_code="ranking_unavailable",
                    fingerprint=None,
                    source_artifact_type="cv_analysis",
                ),
                evidence_payload=[],
                evidence_selection_summary=None,
                gap_summary=None,
                requirement_coverage=[],
                section_confidence_hints={},
                do_not_claim=[],
                fit_classification=ranking_fit_label,
                ranking_fit_label=resolved_baseline_fit_label,
                error={
                    "stage": "ranking",
                    "message": f"Skipped {extract_job_url(job)} before CV analysis (ranking_unavailable)",
                },
            )
        resolved_evidence_projection = evidence_projection or build_evidence_projection(profile)
        loose_experience_review = should_route_loose_experience_review(
            job,
            profile,
            config,
            evidence_projection=resolved_evidence_projection,
        )
        if (
            ranking_fit_label == "skip"
            and not loose_experience_review
            and authoritative_stage6_handoff is None
            and not isinstance(job.get("stage6_to_stage7_handoff"), Mapping)
        ):
            return build_cv_analysis_record(
                job=job,
                status=cast(AnalysisStatus, BLOCKED_BY_RERANKER_STATUS),
                analysis_input_fingerprint=None,
                analysis_input_components={},
                analysis_reuse_status="not_run_reranker_skip",
                reuse_decision=build_reuse_decision(
                    decision="not_run_reranker_skip",
                    reason_code="reranker_blocked_before_analysis",
                    fingerprint=None,
                    source_artifact_type="cv_analysis",
                ),
                evidence_payload=[],
                evidence_selection_summary=None,
                gap_summary=None,
                requirement_coverage=[],
                section_confidence_hints={},
                do_not_claim=[],
                fit_classification=ranking_fit_label,
                ranking_fit_label=resolved_baseline_fit_label,
                error={
                    "stage": "reranker_fit",
                    "message": f"Blocked {extract_job_url(job)} before CV analysis (reranker fit=skip)",
                },
            )

        fingerprint_record = build_cv_analysis_input_fingerprint(
            profile,
            job,
            config,
            evidence_projection=resolved_evidence_projection,
        )
        analysis_input_fingerprint = str(fingerprint_record["fingerprint"])
        analysis_input_components = _build_analysis_input_components(
            dict(fingerprint_record.get("payload") or {}),
            config,
        )
        rejection_reason = _reuse_rejection_reason(
            reusable_record,
            analysis_input_fingerprint=analysis_input_fingerprint,
            analysis_input_components=analysis_input_components,
        )
        if rejection_reason is None:
            return _rebuild_reused_record(
                job=job,
                reusable_record=cast(dict[str, Any], reusable_record),
                analysis_input_fingerprint=analysis_input_fingerprint,
                analysis_input_components=analysis_input_components,
                ranking_fit_label=ranking_fit_label,
            )
        reuse_reason = rejection_reason
        reuse_decision = build_reuse_decision(
            decision="fresh_compute",
            reason_code=reuse_reason,
            fingerprint=analysis_input_fingerprint,
            source_artifact_type="cv_analysis",
        )

        evidence_top_k = int(top_k if top_k is not None else config["pipeline"]["evidence_top_k"])
        evidence_bundle = retrieve_evidence_bundle(
            profile,
            job,
            top_k=evidence_top_k,
            config=config,
            evidence_projection=resolved_evidence_projection,
        )
        evidence = list(evidence_bundle.get("selected_evidence") or [])
        evidence_selection_summary = _build_evidence_selection_summary(
            evidence_bundle,
            evidence,
            fallback_used=False,
        )

        if not evidence:
            evidence = retrieve_evidence(
                profile,
                job,
                top_k=evidence_top_k,
                evidence_projection=resolved_evidence_projection,
            )
            if evidence:
                evidence_selection_summary = _compact_mapping(
                    {
                        "channel_counts": normalize_analysis_channel_mapping(
                            evidence_selection_summary.get("channel_counts") or {}
                        ),
                        "fallback_used": True,
                        "effective_channel_pool_size": int(
                            evidence_selection_summary.get("effective_channel_pool_size") or 0
                        ),
                        "merged_pool_size": max(
                            len(evidence),
                            int(evidence_selection_summary.get("merged_pool_size") or 0),
                        ),
                        "deduped_pool_size": max(
                            len(evidence),
                            int(evidence_selection_summary.get("deduped_pool_size") or 0),
                        ),
                        "selected_evidence_count": len(evidence),
                        "selected_evidence_ids": [
                            str(item.get("evidence_id") or "") for item in evidence
                        ],
                        "canonical_evidence_ids": list(
                            evidence_selection_summary.get("canonical_evidence_ids") or []
                        ),
                        "retrieved_evidence_ids": list(
                            evidence_selection_summary.get("retrieved_evidence_ids") or []
                        ),
                        "unselected_top_candidates": list(
                            evidence_selection_summary.get("unselected_top_candidates") or []
                        ),
                        "requirement_support": dict(
                            evidence_selection_summary.get("requirement_support") or {}
                        ),
                        "selection_policy": dict(
                            evidence_selection_summary.get("selection_policy") or {}
                        ),
                        "hybrid_alignment": normalize_analysis_channel_mapping(
                            evidence_selection_summary.get("hybrid_alignment") or {}
                        ),
                        "semantic_alignment": dict(
                            evidence_selection_summary.get("semantic_alignment") or {}
                        ),
                    }
                )

        normalized_years_bounds = normalize_experience_bounds(
            job.get("years_experience_min"),
            job.get("years_experience_max"),
        )
        gap_summary = compute_gap(
            required_skills=[] if source_attested_skill_mode(job) else job.get("required_skills") or [],
            candidate_skills=_candidate_skill_names(profile),
            years_experience_min=normalized_years_bounds["min"],
            years_experience_max=normalized_years_bounds["max"],
            years_candidate=profile_years_experience,
            config=config,
        )

        fit_classification = resolve_ranked_job_fit(
            job,
            config,
            fit_classification_override=fit_classification_override,
        )
        missing_skills = [
            str(skill) for skill in list((gap_summary or {}).get("missing") or []) if str(skill)
        ]
        requirement_coverage = _build_requirement_coverage(
            job,
            evidence,
            gap_summary=gap_summary,
            evidence_selection_summary=evidence_selection_summary,
            config=config,
            requirement_resolutions=requirement_resolutions,
            years_candidate=profile_years_experience,
        )
        experience_evidence_summary, uncertainty_coverage = _scoped_cv_requirement_decisions(
            job, requirement_coverage, evidence, config,
        )
        uncertainties = _build_requirement_uncertainties(
            uncertainty_coverage, evidence_selection_summary, requirement_resolutions,
            candidate_profile_id=candidate_profile_id, candidate_profile_revision=candidate_profile_revision,
        )
        should_surface_loose = loose_experience_review
        mandatory_professional_gap = (
            resolve_experience_evidence_mode(config) in {"full", "strict"}
            and bool(experience_evidence_summary["professional_experience"].get("unverified_requirement_ids"))
        )
        if fit_classification == "skip" and (loose_experience_review or should_surface_loose):
            fit_classification = "stretch"
        if mandatory_professional_gap or (fit_classification == "skip" and authoritative_stage6_handoff is None and not isinstance(job.get("stage6_to_stage7_handoff"), Mapping)):
            return build_cv_analysis_record(
                job=job,
                status=cast(AnalysisStatus, SKIPPED_FIT_GATE_STATUS),
                analysis_input_fingerprint=analysis_input_fingerprint,
                analysis_input_components=analysis_input_components,
                analysis_reuse_status="fresh_compute",
                reuse_decision=reuse_decision,
                evidence_payload=evidence,
                evidence_selection_summary=evidence_selection_summary,
                gap_summary=gap_summary,
                requirement_coverage=requirement_coverage,
                experience_evidence_summary=experience_evidence_summary,
                uncertainties=uncertainties,
                section_confidence_hints=_build_section_confidence_hints(evidence, gap_summary),
                do_not_claim=missing_skills,
                fit_classification=fit_classification,
                ranking_fit_label=resolved_baseline_fit_label,
                candidate_profile_id=candidate_profile_id,
                candidate_profile_revision=candidate_profile_revision,
                requirement_resolutions=requirement_resolutions,
                error={
                    "stage": "fit_gate",
                    "message": (
                        f"Skipped {extract_job_url(job)} (unresolved professional evidence)"
                        if mandatory_professional_gap
                        else f"Skipped {extract_job_url(job)} (fit=skip)"
                    ),
                },
            )

        return build_cv_analysis_record(
            job=job,
            status=cast(AnalysisStatus, READY_FOR_GENERATION_STATUS),
            analysis_input_fingerprint=analysis_input_fingerprint,
            analysis_input_components=analysis_input_components,
            analysis_reuse_status="fresh_compute",
            reuse_decision=reuse_decision,
            evidence_payload=evidence,
            evidence_selection_summary=evidence_selection_summary,
            experience_evidence_summary=experience_evidence_summary,
            uncertainties=uncertainties,
            gap_summary=gap_summary,
            requirement_coverage=requirement_coverage,
            section_confidence_hints=_build_section_confidence_hints(evidence, gap_summary),
            do_not_claim=missing_skills,
            fit_classification=fit_classification,
            ranking_fit_label=resolved_baseline_fit_label,
            candidate_profile_id=candidate_profile_id,
            candidate_profile_revision=candidate_profile_revision,
            requirement_resolutions=requirement_resolutions,
            error=None,
        )
    except Exception as exc:
        return build_cv_analysis_record(
            job=job,
            status=cast(AnalysisStatus, ANALYSIS_FAILED_STATUS),
            analysis_input_fingerprint=analysis_input_fingerprint,
            analysis_input_components=analysis_input_components,
            analysis_reuse_status="fresh_compute",
            reuse_decision=build_reuse_decision(
                decision="fresh_compute",
                reason_code=reuse_reason if analysis_input_fingerprint else "analysis_runtime_failure",
                fingerprint=analysis_input_fingerprint,
                source_artifact_type="cv_analysis",
            ),
            evidence_payload=evidence,
            evidence_selection_summary=evidence_selection_summary,
            gap_summary=gap_summary,
            requirement_coverage=[],
            section_confidence_hints={},
            do_not_claim=[],
            fit_classification=ranking_fit_label,
            ranking_fit_label=resolved_baseline_fit_label,
            error={
                "stage": "analysis",
                "message": str(exc),
            },
        )
