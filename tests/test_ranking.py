"""
@meta
type: test
scope: unit
domain: ranking
covers:
  - ranking behavior
excludes:
  - live reranker APIs
tags:
  - fast
  - ci-safe
"""

from typing import Any

import pytest
import fitcv.ranking as ranking_module
import fitcv.ranking_contract as ranking_contract

from fitcv.ranking import (
    compute_declared_preference_fit_details,
    compute_must_have_match,
    compute_ranking_runtime_diagnostics,
    compute_seniority_fit,
    compute_title_relevance,
    rank_jobs,
    store_final_ranking,
)
from fitcv.ranking_contract import AI_ONLY_RANKING_ORDER_VERSION



def test_canonicalization_helpers_resolve_domain_and_role_family_aliases() -> None:
    config = {
        "domain_alias_map": {"fintech": "financial services"},
        "role_family_alias_map": {"bi analyst": "analytics"},
    }
    assert ranking_module._canonical_domain("FinTech", config) == "financial services"
    assert ranking_module._canonical_role_family("BI Analyst", config) == "analytics"

def test_domain_neighbors_helper_normalizes_values() -> None:
    config = {
        "domain_neighbors": {
            "Financial Services": ["FinTech", "Banking"],
        }
    }
    neighbors = ranking_module._domain_neighbors(config)
    assert neighbors["financial services"] == frozenset({"fintech", "banking"})


# ── compute_must_have_match ───────────────────────────────────────────────────

def test_compute_must_have_match_ratio():
    score = compute_must_have_match(
        job_skills=["SQL", "Python", "BigQuery"],
        candidate_skills=["SQL", "BigQuery"],
    )
    assert abs(score - (2 / 3)) < 0.001


def test_compute_must_have_match_synonym_canonicalization():
    """GCP == Google Cloud via synonym map."""
    config = {"skill_synonyms": {"gcp": "google cloud"}}
    score = compute_must_have_match(
        job_skills=["Google Cloud"],
        candidate_skills=["GCP"],
        config=config,
    )
    assert score == 1.0


def test_compute_must_have_match_empty_job_skills():
    """No required skills → neutral 0.5 (not a penalty)."""
    assert compute_must_have_match(job_skills=[], candidate_skills=["SQL"]) == 0.5


def test_compute_must_have_match_empty_candidate_skills():
    """Candidate has no skills → 0.0 (cannot satisfy any requirement)."""
    assert compute_must_have_match(job_skills=["SQL"], candidate_skills=[]) == 0.0


def test_compute_must_have_match_case_insensitive():
    score = compute_must_have_match(job_skills=["bigquery"], candidate_skills=["BigQuery"])
    assert score == 1.0


# ── compute_seniority_fit ─────────────────────────────────────────────────────

def test_compute_seniority_fit():
    cfg = {"seniority": {"ladder": ["entry", "mid", "senior"]}}
    assert compute_seniority_fit("mid", "mid", cfg) == 1.0
    assert compute_seniority_fit("entry", "mid", cfg) == 0.5  # target=mid, job=entry (distance 1)
    assert compute_seniority_fit("entry", "senior", cfg) == 0.0  # target=senior, job=entry (distance 2)
    assert compute_seniority_fit(None, "mid", cfg) == 0.5  # unknown target
    assert compute_seniority_fit("mid", None, cfg) == 0.5  # unknown job


# ── compute_title_relevance ───────────────────────────────────────────────────

def test_compute_title_relevance():
    # overlap = 2 (data, engineer) / len(target)=2 → 1.0
    assert compute_title_relevance("Data Engineer", "Data Engineer") == 1.0
    assert compute_title_relevance("Senior Data Engineer", "Data Engineer") == 1.0
    # overlap = 1 (engineer) / len(target)=2 → 0.5
    assert compute_title_relevance("Software Engineer", "Data Engineer") == 0.5
    # overlap = 0 → 0.0
    assert compute_title_relevance("Product Manager", "Data Engineer") == 0.0
    # missing → 0.5 neutral
    assert compute_title_relevance(None, "Data") == 0.5
    assert compute_title_relevance("Data", None) == 0.5


def test_compute_title_relevance_uses_semantic_role_alignment() -> None:
    config = {
        "role_taxonomy": {
            "canonical_role_by_alias": {
                "business intelligence analyst": "data analyst",
                "data analyst": "data analyst",
                "analytics engineer": "analytics engineer",
                "data engineer": "data engineer",
                "machine learning engineer": "machine learning engineer",
            },
            "role_family_by_role": {
                "data analyst": "analytics",
                "analytics engineer": "data_engineering",
                "data engineer": "data_engineering",
                "machine learning engineer": "ml_engineering",
            },
            "role_family_neighbors": {
                "analytics": ("data_science",),
                "data_engineering": ("ml_engineering",),
                "ml_engineering": ("data_engineering",),
            },
        }
    }
    assert compute_title_relevance("Business Intelligence Analyst", "Data Analyst", config=config) == 1.0
    assert compute_title_relevance("Analytics Engineer", "Data Engineer", config=config) == 1.0
    assert compute_title_relevance("Machine Learning Engineer", "Data Analyst", config=config) == 0.0


def _declared_preference_config(**extra: object) -> dict[str, object]:
    return {
        "ranking_policy": {
            "declared_preference_component_weights": {
                "domain": 0.5,
                "role_family": 0.3,
                "work_mode": 0.2,
            }
        },
        **extra,
    }


def test_compute_declared_preference_fit_uses_canonical_components() -> None:
    details = compute_declared_preference_fit_details(
        {"domain": "fintech", "location_type": "remote"},
        {"domains": ["fintech"], "location_types": ["remote"]},
        _declared_preference_config(),
    )

    assert details["score"] == pytest.approx(0.85)
    assert details["components"] == {
        "domain": 1.0,
        "role_family": 0.5,
        "work_mode": 1.0,
    }
    assert details["match_details"]["work_mode"] == "exact"


def test_compute_declared_preference_fit_uses_aliases_and_neighbors() -> None:
    details = compute_declared_preference_fit_details(
        {"domain": "banking", "job_family": "BI Analyst", "location_type": "onsite"},
        {"domains": ["financial services"], "role_families": ["analytics"]},
        _declared_preference_config(
            domain_alias_map={"banking": "banking"},
            domain_neighbors={"financial services": ["banking"]},
            role_family_alias_map={"bi analyst": "analytics"},
        ),
    )

    assert details["components"]["domain"] == pytest.approx(0.7)
    assert details["components"]["role_family"] == pytest.approx(1.0)
    assert details["match_details"]["domain"] == "neighbor"
    assert details["canonical_values"]["job"]["work_mode"] == "onsite"


def test_compute_declared_preference_fit_requires_policy_weights() -> None:
    with pytest.raises(ValueError, match="declared_preference_component_weights"):
        compute_declared_preference_fit_details({}, {}, {})


def test_rank_jobs_sorts_descending():
    jobs = [
        {"job_url": "u1", "raw_job_fingerprint": "f1", "baseline_fit": 0.5},
        {"job_url": "u2", "raw_job_fingerprint": "f2", "baseline_fit": 0.9},
    ]
    ranked = rank_jobs(jobs, top_n=2)
    assert ranked[0]["job_url"] == "u2"


def test_rank_jobs_respects_top_n():
    jobs = [
        {"job_url": "u1", "raw_job_fingerprint": "f1", "baseline_fit": 0.9},
        {"job_url": "u2", "raw_job_fingerprint": "f2", "baseline_fit": 0.8},
        {"job_url": "u3", "raw_job_fingerprint": "f3", "baseline_fit": 0.7},
    ]
    ranked = rank_jobs(jobs, top_n=2)
    assert len(ranked) == 2


def test_rank_jobs_breaks_ties_by_fingerprint_then_url():
    jobs = [
        {"job_url": "u2", "raw_job_fingerprint": "f2", "baseline_fit": 0.8},
        {"job_url": "u3", "raw_job_fingerprint": "f1", "baseline_fit": 0.8},
        {"job_url": "u1", "raw_job_fingerprint": "f1", "baseline_fit": 0.8},
    ]
    ranked = rank_jobs(jobs, top_n=3)
    assert [row["job_url"] for row in ranked] == ["u1", "u3", "u2"]


def test_rank_jobs_assigns_baseline_rank():
    jobs = [
        {"job_url": "u1", "raw_job_fingerprint": "f1", "baseline_fit": 0.5},
        {"job_url": "u2", "raw_job_fingerprint": "f2", "baseline_fit": 0.9},
    ]
    ranked = rank_jobs(jobs, top_n=2)
    assert ranked[0]["baseline_rank"] == 1
    assert ranked[1]["baseline_rank"] == 2


def test_rank_jobs_keeps_canonical_ai_order_and_ignores_historical_preference_fields() -> None:
    jobs = [
        {
            "job_url": "u1", "raw_job_fingerprint": "f1", "baseline_fit": 0.9,
            "normalized_embedding": [1.0, 0.0], "personalized_rank_score": -100.0,
            "preference_policy_snapshot_id": "historical-snapshot",
        },
        {
            "job_url": "u2", "raw_job_fingerprint": "f2", "baseline_fit": 0.8,
            "normalized_embedding": [-1.0, 0.0], "personalized_rank_score": 100.0,
            "preference_policy_snapshot_id": "historical-snapshot",
        },
    ]

    ranked = rank_jobs(jobs, top_n=2, ranking_order_version=AI_ONLY_RANKING_ORDER_VERSION)

    assert [row["job_url"] for row in ranked] == ["u1", "u2"]
    assert [row["baseline_rank"] for row in ranked] == [1, 2]
    assert [row["final_rank"] for row in ranked] == [1, 2]
    assert all("personalized_rank" not in row for row in ranked)
    assert all("preference_policy_snapshot_id" not in row for row in ranked)


def test_compute_ranking_runtime_diagnostics_counts_fallback_and_taxonomy_drift() -> None:
    diagnostics = compute_ranking_runtime_diagnostics(
        [
            {
                "normalized_factors": {
                    "must_have_match": {"missing_default_applied": True},
                    "title_relevance": {"missing_default_applied": False},
                    "seniority_fit": {"missing_default_applied": False},
                    "declared_preference_fit": {"missing_default_applied": True},
                    "location_fit": {"missing_default_applied": False},
                    "language_fit": {"missing_default_applied": False},
                },
                "declared_preference_fit_match_details": {
                    "domain": "none",
                    "role_family": "neighbor",
                    "work_mode": "exact",
                },
            },
            {
                "normalized_factors": {
                    factor_id: {"missing_default_applied": False}
                    for factor_id in ranking_contract.STRUCTURED_FACTOR_IDS
                },
                "declared_preference_fit_match_details": {
                    "domain": "exact",
                    "role_family": "neutral",
                    "work_mode": "neutral",
                },
            },
        ]
    )
    assert diagnostics["missing_feature_fallbacks"]["total_applied"] == 2
    assert diagnostics["missing_feature_fallbacks"]["by_feature"]["must_have_match"]["count"] == 1
    assert diagnostics["missing_feature_fallbacks"]["by_feature"]["declared_preference_fit"]["count"] == 1
    assert diagnostics["taxonomy_drift"]["domain_unmatched_count"] == 1
    assert diagnostics["taxonomy_drift"]["role_family_unmatched_count"] == 0
    assert diagnostics["taxonomy_drift"]["neighbor_match_count"] == 1
    assert diagnostics["taxonomy_drift"]["active_comparisons"] == 3
    assert diagnostics["taxonomy_drift"]["unmatched_total"] == 1
    assert diagnostics["taxonomy_drift"]["unmatched_rate"] == pytest.approx(1 / 3)
    # alert threshold is added at pipeline aggregation level, not ranking helper level




def test_eligibility_artifacts_do_not_change_ranking_order_or_fit_labels() -> None:
    baseline_jobs = [
        {
            "job_url": "u1",
            "raw_job_fingerprint": "f1",
            "baseline_fit": 0.8,
            "baseline_fit_label": "strong",
            "score_status": "valid",
            "ai_score": 0.8,
        },
        {
            "job_url": "u2",
            "raw_job_fingerprint": "f2",
            "baseline_fit": 0.6,
            "baseline_fit_label": "stretch",
            "score_status": "valid",
            "ai_score": 0.6,
        },
    ]
    artifact = {
        "fit_factor_results": {
            "location_fit": {"ranking_enabled": True, "ranking_value": 0.0},
            "language_fit": {"ranking_enabled": True, "ranking_value": 1.0},
        },
        "eligibility_policy_fingerprint": "policy-fingerprint",
        "eligibility_decision": "retain",
        "eligibility_reason_codes": ["location_no_match"],
    }

    baseline = rank_jobs(baseline_jobs, top_n=2)
    with_artifacts = rank_jobs(
        [{**job, **artifact} for job in baseline_jobs],
        top_n=2,
    )

    assert [job["job_url"] for job in with_artifacts] == [
        job["job_url"] for job in baseline
    ]
    assert [job["baseline_fit"] for job in with_artifacts] == [
        job["baseline_fit"] for job in baseline
    ]
    assert [job["baseline_fit_label"] for job in with_artifacts] == [
        job["baseline_fit_label"] for job in baseline
    ]


def _ranking_v2_policy() -> dict[str, object]:
    return {
        "policy_version": "ranking-v2",
        "normalizer_version": "absolute-fit-v1",
        "active_baseline_mode": "holistic_ai_only",
        "baseline_weights": {"holistic_ai_fit": 1.0, "structured_fit": 0.0},
        "structured_factor_weights": {
            "must_have_match": 0.30,
            "title_relevance": 0.20,
            "seniority_fit": 0.15,
            "declared_preference_fit": 0.15,
            "location_fit": 0.10,
            "language_fit": 0.10,
        },
        "declared_preference_component_weights": {
            "domain": 0.50,
            "role_family": 0.30,
            "work_mode": 0.20,
        },
        "missing_value_defaults": {
            "holistic_ai_fit": 0.0,
            "must_have_match": 0.5,
            "title_relevance": 0.5,
            "seniority_fit": 0.5,
            "declared_preference_fit": 0.5,
            "location_fit": 0.5,
            "language_fit": 0.5,
        },
        "fit_label_thresholds": {"strong": 0.70, "stretch": 0.40},
        "label_migration_gate": {
            "maximum_total_label_migration_rate": 0.10,
            "maximum_strong_skip_crossings": 0,
        },
    }


def test_ranking_v2_contract_builds_one_effective_policy_fingerprint() -> None:
    context = ranking_contract.build_ranking_contract_context(
        _ranking_v2_policy(),
        eligibility_policy={
            "policy_version": "eligibility-v1",
            "factors": {
                "location_fit": {"mode": "ranking_only"},
                "language_fit": {"mode": "hard_gate"},
            },
        },
        eligibility_policy_fingerprint="eligibility-fingerprint",
    )

    assert set(context["effective_structured_factor_weights"]) == {
        "must_have_match",
        "title_relevance",
        "seniority_fit",
        "declared_preference_fit",
        "location_fit",
    }
    assert sum(context["effective_structured_factor_weights"].values()) == pytest.approx(1.0)
    assert len(context["ranking_contract_fingerprint"]) == 64
    assert "baseline_policy_fingerprint" not in context


def test_ranking_v2_rejects_non_holistic_baseline_weights() -> None:
    policy = _ranking_v2_policy()
    policy["baseline_weights"] = {"holistic_ai_fit": 0.8, "structured_fit": 0.2}

    with pytest.raises(ValueError, match="active_baseline_mode is holistic_ai_only"):
        ranking_contract.validate_ranking_policy(policy)


def test_build_baseline_result_is_absolute_and_vector_independent() -> None:
    context = ranking_contract.build_ranking_contract_context(
        _ranking_v2_policy(),
        eligibility_policy={
            "policy_version": "eligibility-v1",
            "factors": {
                "location_fit": {"mode": "ranking_only"},
                "language_fit": {"mode": "ranking_only"},
            },
        },
        eligibility_policy_fingerprint="eligibility-fingerprint",
    )
    result = ranking_contract.build_baseline_result(
        holistic_ai_fit=0.72,
        structured_factors={
            "must_have_match": 1.0,
            "title_relevance": 0.5,
            "seniority_fit": 0.5,
            "declared_preference_fit": 0.5,
            "location_fit": 0.0,
            "language_fit": 1.0,
        },
        context=context,
    )

    assert result["baseline_fit"] == pytest.approx(0.72)
    assert result["baseline_fit_label"] == "strong"
    assert result["normalized_factors"]["location_fit"]["effective_weight"] == 0.10
    assert "vector_similarity" not in result["normalized_factors"]


def test_build_baseline_result_uses_policy_default_for_missing_holistic_ai_fit() -> None:
    context = ranking_contract.build_ranking_contract_context(
        _ranking_v2_policy(),
        eligibility_policy={
            "policy_version": "eligibility-v1",
            "factors": {
                "location_fit": {"mode": "ranking_only"},
                "language_fit": {"mode": "ranking_only"},
            },
        },
        eligibility_policy_fingerprint="eligibility-fingerprint",
    )

    result = ranking_contract.build_baseline_result(
        holistic_ai_fit=None,
        structured_factors={},
        context=context,
    )

    assert result["holistic_ai_fit"] is None
    assert result["holistic_ai_fit_missing_default_applied"] is False
    assert result["score_status"] == "unscored"
    assert result["baseline_fit"] is None
    assert result["baseline_fit_label"] is None


def test_rank_jobs_uses_stable_fingerprint_before_url() -> None:
    jobs = [
        {"job_url": "same", "raw_job_fingerprint": "b", "baseline_fit": 0.8},
        {"job_url": "same", "raw_job_fingerprint": "a", "baseline_fit": 0.8},
    ]

    ranked = rank_jobs(jobs, top_n=2)

    assert [row["raw_job_fingerprint"] for row in ranked] == ["a", "b"]
    assert [row["baseline_rank"] for row in ranked] == [1, 2]


def test_rank_jobs_rejects_missing_stable_fingerprint() -> None:
    with pytest.raises(ValueError, match="raw_job_fingerprint"):
        rank_jobs([{"job_url": "u1", "baseline_fit": 0.8}], top_n=1)


def test_legacy_adapter_normalizes_equivalent_values_and_rejects_conflicts() -> None:
    adapted = ranking_contract.adapt_legacy_ranking_row(
        {
            "job_url": "u1",
            "raw_job_fingerprint": "fp1",
            "baseline_fit": 0.7,
            "final_score": "0.70",
            "baseline_fit_label": "strong",
            "fit_label": " Strong ",
            "baseline_rank": 1,
            "final_rank": "1",
        }
    )
    assert adapted["baseline_fit"] == 0.7
    assert adapted["baseline_fit_label"] == "strong"
    assert "final_score" not in adapted

    with pytest.raises(ValueError, match="conflicting"):
        ranking_contract.adapt_legacy_ranking_row(
            {"baseline_fit": 0.7, "final_score": 0.6}
        )

def test_legacy_adapter_preserves_missing_numeric_ranking_values() -> None:
    adapted = ranking_contract.adapt_legacy_ranking_row(
        {
            "job_url": "u1",
            "raw_job_fingerprint": "fp1",
            "baseline_fit": None,
            "baseline_fit_label": None,
            "baseline_rank": None,
        }
    )

    assert adapted["baseline_fit"] is None
    assert adapted["baseline_fit_label"] == ""
    assert adapted["baseline_rank"] is None


def test_label_migration_summary_reports_crossings_and_insufficient_evidence() -> None:
    failed = ranking_contract.build_label_migration_summary(
        [
            {"legacy_model_fit_label": "strong", "baseline_fit_label": "skip"},
            {"legacy_model_fit_label": "stretch", "baseline_fit_label": "stretch"},
        ],
        _ranking_v2_policy()["label_migration_gate"],
    )
    assert failed["status"] == "failed"
    assert failed["strong_skip_crossings"] == 1

    insufficient = ranking_contract.build_label_migration_summary(
        [{"baseline_fit_label": "strong"}],
        _ranking_v2_policy()["label_migration_gate"],
    )
    assert insufficient["status"] == "insufficient_evidence"


def test_execute_ranking_stage_supports_top_30_ai_only_order_and_unrestricted_complementary_evidence() -> None:
    from unittest.mock import MagicMock, patch
    from fitcv.contracts import validate_stage_6_to_7_handoff
    from fitcv.pipeline import build_ranking_features
    from fitcv.pipeline_stage_runner import execute_ranking_stage
    from fitcv.ranking_contract import AI_ONLY_RANKING_ORDER_VERSION

    shortlist = [
        {
            "job_url": f"https://example.com/jobs/{idx}",
            "raw_job_fingerprint": f"fp-{idx:02d}",
            "title": "Applied AI Engineer",
            "required_skills": ["Python", "SQL"],
            "tech_stack": ["FastAPI"],
            "responsibilities": ["Collaborate with strategy stakeholders"],
        }
        for idx in range(1, 36)
    ]
    profile = {
        "schema_version": "candidate-profile.v2",
        "name": "Alex Morgan",
        "_runtime_compatibility": {
            "candidate_profile_id": "prof-1",
            "candidate_profile_revision": "rev-1",
        },
        "source_documents": [
            {
                "id": "doc-1",
                "origin": "uploaded",
                "filename": "cv.pdf",
                "media_type": "application/pdf",
                "sha256": "a" * 64,
            }
        ],
        "skills": [
            {"id": "s1", "name": "Python", "origin": "user", "confidence": 1.0, "support_status": "supported", "evidence_refs": ["ev-1"]},
            {"id": "s2", "name": "SQL", "origin": "user", "confidence": 1.0, "support_status": "supported", "evidence_refs": ["ev-2"]},
        ],
        "experiences": [
            {
                "id": "exp-1",
                "role": "Data Analyst",
                "company": "Acme",
                "source_refs": [{"document_id": "doc-1"}],
                "evidence": [
                    {"id": "ev-2", "kind": "work_achievement", "text": "Built SQL reporting pipelines.", "source_refs": [{"document_id": "doc-1"}]},
                    {"id": "ev-3", "kind": "work_responsibility", "text": "Collaborated with strategy stakeholders on KPI reviews.", "source_refs": [{"document_id": "doc-1"}]},
                ],
            }
        ],
        "projects": [
            {
                "id": "proj-1",
                "name": "AI Service",
                "description": "Serve ML models cleanly.",
                "business_value": "Reduced inference latency.",
                "source_refs": [{"document_id": "doc-1"}],
                "evidence": [
                    {"id": "ev-1", "kind": "academic_project", "text": "Implemented Python FastAPI inference endpoints.", "source_refs": [{"document_id": "doc-1"}]},
                ],
            }
        ],
        "education": [],
        "achievements": [],
        "certifications": [],
        "volunteering": [],
        "languages": [],
        "role_families": [],
        "domain_tags": [],
        "responsibility_themes": [],
    }
    config = {
        "pipeline": {"ai_score_top_n": 50, "final_top_n": 30},
        "reuse": {"ranking": {"enabled": False}},
        "ranking_contract": {
            "ranking_policy": _ranking_v2_policy(),
            "effective_structured_factor_weights": {
                "must_have_match": 0.30,
                "title_relevance": 0.20,
                "seniority_fit": 0.15,
                "declared_preference_fit": 0.15,
                "location_fit": 0.10,
                "language_fit": 0.10,
            },
            "ranking_contract_fingerprint": "rc-fp",
        },
        "ranking_policy": _ranking_v2_policy(),
    }
    captured_inputs: dict[str, Any] = {}

    def fake_score(jobs: list[dict[str, Any]], *_args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        captured_inputs["ranking_inputs"] = kwargs["ranking_inputs"]
        rows = []
        for index, job in enumerate(jobs, start=1):
            if index == 2:
                rows.append({"job_url": job["job_url"], "raw_job_fingerprint": job["raw_job_fingerprint"], "ai_score": None, "score_status": "unscored", "failure_code": "provider_failure"})
            elif index == 4:
                rows.append({"job_url": job["job_url"], "raw_job_fingerprint": job["raw_job_fingerprint"], "ai_score": None, "score_status": "invalid", "failure_code": "malformed_json"})
            else:
                rows.append({"job_url": job["job_url"], "raw_job_fingerprint": job["raw_job_fingerprint"], "ai_score": round(0.95 - (index * 0.01), 4), "score_status": "valid"})
        return rows

    state: dict[str, Any] = {}
    with patch("fitcv.pipeline_stage_runner.resolve_llm_routing", return_value=None):
        execute_ranking_stage(
            run_id="run-top30",
            state=state,
            shortlist=shortlist,
            candidate_summary="candidate",
            profile=profile,
            config=config,
            final_top_n=30,
            reporter=None,
            pipeline_store=MagicMock(),
            cancellation_check=None,
            cancellation_error_cls=RuntimeError,
            ranking_ai_score_reuse_index={},
            build_ai_score_input_fingerprint=lambda *_a, **_k: {"fingerprint": "fp"},
            extract_job_url=lambda row: row["job_url"],
            run_ai_scoring=fake_score,
            build_ranking_features=build_ranking_features,
            rank_jobs=rank_jobs,
        )

    assert len(state["ranked"]) == 30
    assert [row["final_rank"] for row in state["ranked"]] == list(range(1, 31))
    assert all(row["baseline_rank"] == row["final_rank"] for row in state["ranked"])
    assert all(row["ranking_order_version"] == AI_ONLY_RANKING_ORDER_VERSION for row in state["ranked"])
    assert all(row["score_status"] == "valid" for row in state["ranked"])
    assert len(state["stage6_to_stage7_handoffs"]) == 30
    for handoff in state["stage6_to_stage7_handoffs"]:
        validate_stage_6_to_7_handoff(handoff, profile=profile, final_top_n=30)

    first_identity = "fp:fp-01"
    assert len(captured_inputs["ranking_inputs"]) == len(shortlist)
    assert len(captured_inputs["ranking_inputs"][0]["candidate_evidence"]) == 3
    assert state["ranking_input_diagnostics_by_identity"][first_identity]["selected_evidence_count"] == 3


def test_ranking_feature_join_uses_dispatch_slot_without_inventing_an_identity():
    from fitcv.pipeline import build_ranking_features

    shortlist = [
        {"title": "SQL Analyst", "job_url": "https://example.test/1", "run_job_id": "duplicate",
         "raw_job_fingerprint": "sql-fp", "vector_rank": 1},
        {"title": "Anonymous Python Engineer", "vector_rank": 2},
        {"title": "Python Engineer", "job_url": "https://example.test/3", "run_job_id": "duplicate",
         "raw_job_fingerprint": "python-fp", "vector_rank": 3},
    ]
    scores = [
        {"run_job_id": "duplicate", "ai_score": 0.21, "score_status": "valid", "_ranking_shortlist_position": 0},
        {"ai_score": 0.6, "score_status": "valid", "_ranking_shortlist_position": 1},
        {"run_job_id": "duplicate", "ai_score": 0.79, "score_status": "valid", "_ranking_shortlist_position": 2},
    ]
    policy = _ranking_v2_policy()
    config = {
        "ranking_policy": policy,
        "ranking_contract": {
            "ranking_policy": policy,
            "effective_structured_factor_weights": policy["structured_factor_weights"],
            "ranking_contract_fingerprint": "test-contract",
        },
    }
    features = build_ranking_features(shortlist, scores, {}, config)
    assert [(row["raw_job_fingerprint"], row["title"], row["vector_rank"], row["ai_score"]) for row in features] == [
        ("sql-fp", "SQL Analyst", 1, 0.21), ("python-fp", "Python Engineer", 3, 0.79),
    ]
    assert all("_ranking_shortlist_position" not in row for row in features)


def test_atomized_skills_and_explicit_alternatives_remain_diagnostic() -> None:
    assert compute_must_have_match(["Proficiency in Microsoft Excel"], ["Excel"]) == 1.0
    assert compute_must_have_match(["MS Office", "Excel", "PowerPoint", "Word"], ["microsoft excel", "microsoft powerpoint"]) == 0.5
    assert compute_must_have_match(["SQL and Excel"], ["Excel"]) == 0.5
    assert compute_must_have_match(["Excel or Google Sheets"], ["microsoft excel"]) == 1.0
    assert compute_must_have_match(["Sicherer Umgang mit MS Office, insbesondere PowerPoint und Excel"],
        ["microsoft excel", "microsoft powerpoint"], required_skill_entities=[
            {"canonical": "ms office", "raw_text": "MS Office"},
            {"canonical": "microsoft powerpoint", "raw_text": "PowerPoint"},
            {"canonical": "microsoft excel", "raw_text": "Excel"},
        ]) == pytest.approx(2/3)
    assert compute_seniority_fit("entry", "junior") == 1.0
    assert compute_title_relevance("Build your own internship", "Data Analyst", job_family="ai engineering", preferred_role_families=["ml_engineering"]) == 0.75


def test_bounded_language_penalty_changes_rank_without_gating() -> None:
    policy = _ranking_v2_policy()
    policy.update(active_baseline_mode="holistic_ai_with_language_penalty", required_language_gap_max_penalty=0.1)
    eligibility = {"factors": {"location_fit": {"mode": "ranking_only"}, "language_fit": {"mode": "ranking_only"}}}
    context = ranking_contract.build_ranking_contract_context(policy, eligibility_policy=eligibility, eligibility_policy_fingerprint="e")
    assert context["ranking_order_version"] == ranking_contract.AI_LANGUAGE_ADJUSTED_RANKING_ORDER_VERSION
    def baseline(score, gap, context_override=context):
        return ranking_contract.build_baseline_result(holistic_ai_fit=score, structured_factors={"language_fit": 0.0, "must_have_match": 0.0}, context=context_override, required_language_gap_fraction=gap)
    missing = baseline(0.72, None)
    assert missing["baseline_fit"] == pytest.approx(.72)
    assert missing["language_penalty"] == 0.0
    gap = baseline(0.76, 1.0)
    assert gap["holistic_ai_fit"] == .76
    assert gap["baseline_fit"] == pytest.approx(.66)
    assert gap["baseline_fit_label"] == "stretch"
    assert gap["language_penalty"] == .1
    assert baseline(0.76, .5)["baseline_fit"] == pytest.approx(.71)
    assert baseline(None, 1.0)["baseline_fit"] is None
    assert baseline(.02, 1.0)["baseline_fit"] == 0.0
    jobs = [{**missing, "raw_job_fingerprint": "a", "job_url": "a"}, {**gap, "raw_job_fingerprint": "b", "job_url": "b"}]
    assert [row["job_url"] for row in rank_jobs(jobs, 2)] == ["a", "b"]
    legacy = ranking_contract.build_ranking_contract_context(_ranking_v2_policy(), eligibility_policy=eligibility, eligibility_policy_fingerprint="e")
    assert baseline(.76, 1.0, legacy)["baseline_fit"] == .76
    disabled = ranking_contract.build_ranking_contract_context(policy, eligibility_policy={"factors": {"location_fit": {"mode": "ranking_only"}, "language_fit": {"mode": "disabled"}}}, eligibility_policy_fingerprint="e")
    assert baseline(.76, 1.0, disabled)["baseline_fit"] == .76
    with pytest.raises(ValueError, match="must not exceed"):
        ranking_contract.validate_ranking_policy({**policy, "required_language_gap_max_penalty": .5})


def test_authoritative_score_fields_export_ranked_and_outside_cutoff() -> None:
    from fitcv.pipeline import _build_export_results
    policy = _ranking_v2_policy()
    ranked = {"job_url":"https://example.com/1", "run_job_id":"r1", "title":"Data analyst", "ai_score":.8, "baseline_fit":.7, "baseline_rank":1, "final_rank":1, "score_status":"valid", "key_risks":["Required language gap"], "score_reasoning":"Relevant analytics", "language_penalty":.1, "required_language_gap_fraction":1.0}
    outside = {**ranked, "job_url":"https://example.com/2", "run_job_id":"r2", "title":"Adjacent role", "ai_score":.69, "baseline_fit":.64, "baseline_rank":2, "final_rank":2, "language_penalty":.05, "required_language_gap_fraction":.5}
    jobs = [ranked, outside]
    artifacts = {"stages":{}}
    exported = _build_export_results(raw_jobs=jobs, enriched=jobs, deduplicated_jobs=[], pre_filter_rejected=[], candidate_filter_rejected=[], passed_jobs=jobs, raw_shortlist=jobs, shortlist_for_scoring=jobs, ranking_inputs=jobs, ranked=[ranked], cv_analysis_results=[], cv_results=[], cv_generation_debug_records=[], vector_search_top_n=2, run_id="run-rank", stage_transition_artifacts=artifacts, config={"ranking_policy":policy}, completed_boundary="ranking")
    records = {record["job_url"]:record for stage in artifacts["stages"].values() for record in stage.get("outcome_evidence_records",[])}
    assert records[ranked["job_url"]]["ranking_fit_label"] == "strong"
    assert records[outside["job_url"]]["ranking_fit_label"] == "stretch"
    assert records[outside["job_url"]]["final_rank"] == 2
    assert records[ranked["job_url"]]["ai_score"] == .8
    assert records[ranked["job_url"]]["ranking_score"] == .7
    assert records[ranked["job_url"]]["ranking_key_risks"] == ["Required language gap"]
    assert records[ranked["job_url"]]["language_penalty"] == .1
    exported_scores = {row["job_url"]: row["scores"] for row in exported}
    assert exported_scores[ranked["job_url"]]["language_penalty"] == .1
    assert exported_scores[outside["job_url"]]["required_language_gap_fraction"] == .5
    assert exported_scores[ranked["job_url"]]["ranking_key_risks"] == ["Required language gap"]



def test_localized_analytics_diagnostic_matches_identical_skill_and_role() -> None:
    assert compute_must_have_match(["Datenanalyse"], ["data analysis"], required_skill_entities=[
        {"canonical": "data analysis", "raw_text": "Erste Erfahrung in der Datenanalyse"}]) == 1.0
    assert compute_must_have_match(["Erste Erfahrung mit Datenanalyse", "Kenntnisse in KPI-Definition und Performance-Messung"],
                                   ["data analysis"]) == pytest.approx(1/3)
    assert compute_title_relevance("Praktikant:in für Strategische Projekte & Business Analytics", "Data Analyst",
                                   job_family="business_analytics") == 1.0
