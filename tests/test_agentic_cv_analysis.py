"""
@meta
type: test
scope: unit
domain: cv_analysis
covers:
  - canonical CV-analysis statuses, identity, reuse, evidence, gap, and failure envelopes
excludes:
  - provider network calls
  - persistence
tags:
  - fast
  - ci-safe
"""

from unittest.mock import patch
from pathlib import Path

import yaml
import pytest

from fitcv.agentic_cv_analysis import (
    _answer_mentions_requirement,
    _build_requirement_coverage,
    _build_requirement_uncertainties,
    analyze_ranked_job,
    build_analysis_input_summary,
    extract_job_url,
    resolve_ranked_job_fit,
    should_route_loose_experience_review,
)
from fitcv.contracts import CV_ANALYSIS_REUSE_SCHEMA_VERSION
from fitcv.evidence import (
    REQUIREMENT_SUPPORT_POLICY_VERSION,
    build_cv_analysis_input_fingerprint,
    build_required_skill_descriptors,
)
from fitcv.pipeline_stage_runner import build_stage_6_to_7_handoff


def _job() -> dict:
    return {
        "job_url": "https://example.com/job/1",
        "title": "Data Analyst",
        "baseline_fit": 0.8,
        "baseline_fit_label": "strong",
        "required_skills": ["SQL", "Python"],
        "preferred_skills": [],
        "responsibilities": ["Build dashboards"],
    }


def _profile() -> dict:
    return {
        "name": "Candidate",
        "skills": [{"name": "SQL"}],
        "years_experience": 4,
        "experiences": [],
        "projects": [],
        "_runtime_compatibility": {
            "managed_candidate_profile_provenance": True,
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "candidate_profile_checksum": "profile-checksum-1",
        },
    }


def _config() -> dict:
    return {
        "pipeline": {"evidence_top_k": 3},
        "ranking_policy": {"fit_label_thresholds": {"strong": 0.7, "stretch": 0.4}},
    }


def _stage6_handoff_job(*, job_url: str | None = None, profile_revision: str = "7") -> tuple[dict, dict]:
    profile = {**_profile(), "candidate_profile_id": "candidate-1", "revision": profile_revision}
    job = {
        **_job(),
        "job_url": job_url or _job()["job_url"],
        "baseline_fit": 0.1,
        "baseline_fit_label": "skip",
        "ranking_fit_label": "skip",
        "ai_score": 0.8,
        "score_status": "valid",
        "baseline_rank": 1,
        "final_rank": 1,
        "stage5_admission": {"admitted": True, "status": "admitted"},
    }
    job["stage6_to_stage7_handoff"] = build_stage_6_to_7_handoff(job, profile=profile)
    return job, profile


def test_valid_stage6_handoff_allows_final_top15_job_into_generation() -> None:
    job, profile = _stage6_handoff_job()

    result = analyze_ranked_job(job, profile, _config())

    assert result["status"] == "ready_for_generation"
    assert result["ranking_fit_label"] == "skip"
    assert result["candidate_profile_revision"] == "7"


def test_out_of_range_legacy_rank_without_handoff_is_not_generation_eligible() -> None:
    job = {**_job(), "final_rank": 16}

    result = analyze_ranked_job(job, _profile(), _config())

    assert result["status"] == "handoff_contract_failed"
    assert result["error"]["failure_code"] == "handoff_missing"


def test_valid_stage6_handoff_does_not_bypass_mandatory_professional_gap() -> None:
    job, profile = _stage6_handoff_job()
    job["required_skills"] = ["Power BI commercial experience"]
    job["stage6_to_stage7_handoff"] = build_stage_6_to_7_handoff(job, profile=profile)
    profile["skills"] = [{"name": "Power BI"}]
    profile["experiences"] = []
    profile["projects"] = []

    result = analyze_ranked_job(
        job,
        profile,
        {**_config(), "cv_analysis": {"experience_evidence_mode": "strict"}},
    )

    assert result["status"] == "skipped_fit_gate"
    assert result["fit_classification"] == "skip"

def test_incomplete_stage6_handoff_is_technical_failure_and_not_generation_eligible() -> None:
    job, profile = _stage6_handoff_job()
    job["stage6_to_stage7_handoff"].pop("candidate_profile_revision", None)

    result = analyze_ranked_job(job, profile, _config())

    assert result["status"] == "handoff_contract_failed"
    assert result["decision_chain"]["cv_analysis"] == {
        "status": "handoff_contract_failed",
        "completed": False,
    }
    assert result["decision_chain"]["cv_generation"] == {
        "status": "not_attempted",
        "attempted": False,
    }


@pytest.mark.parametrize(
    "mutate",
    [
        lambda job: job["stage6_to_stage7_handoff"].update({"job_url": "https://example.com/job/mismatch"}),
        lambda job: job["stage6_to_stage7_handoff"].update({"final_rank": 16}),
        lambda job: job["stage6_to_stage7_handoff"].update({"stage5_admission": {"admitted": False}}),
    ],
)
def test_invalid_stage6_handoff_does_not_bypass_fit_gate(mutate) -> None:
    job, profile = _stage6_handoff_job()
    mutate(job)

    result = analyze_ranked_job(job, profile, _config())

    assert result["status"] == "handoff_contract_failed"


def test_responsibility_experience_facts_require_same_attested_fragment():
    from fitcv.agentic_cv_analysis import _experience_evidence_facts

    job = {"responsibility_entities": [
        {"source_requirement_id": "tool", "text": "Build dashboards in Grafana"},
        {"source_requirement_id": "research", "text": "Conduct market and competitor research"},
    ]}
    items = [
        {"evidence_id": "wrong-tool", "text": "Built dashboards in Power BI.", "name": "Grafana dashboards"},
        {"evidence_id": "cross-fragment", "text": "Built dashboards in Power BI. Reviewed Grafana permissions."},
        {"evidence_id": "future", "text": "Planned to conduct market and competitor research."},
        {"evidence_id": "direct", "text": "Conducted market and competitor research."},
    ]
    facts = _experience_evidence_facts(job, {}, {}, evidence_projection={"items": items})
    by_id = {fact["requirement_id"]: fact for fact in facts}
    assert by_id["tool"]["capability_evidence_ids"] == []
    assert by_id["tool"]["qualified_evidence_ids"] == []
    assert by_id["research"]["capability_evidence_ids"] == ["direct"]
    assert by_id["research"]["qualified_evidence_ids"] == ["direct"]


def test_responsibility_direct_support_reaches_requirement_coverage() -> None:
    job = {
        "responsibilities": ["Build SQL pipelines"],
        "responsibility_entities": [
            {"source_requirement_id": "req-responsibility", "text": "Build SQL pipelines"},
        ],
    }
    coverage = _build_requirement_coverage(
        job,
        [{"evidence_id": "ev-sql", "source_refs": []}],
        gap_summary={},
        evidence_selection_summary={
            "deduped_pool_size": 1,
            "requirement_support": {
                "responsibility": {
                    "pool": {"req-responsibility": ["ev-sql"]},
                    "selected": {"req-responsibility": ["ev-sql"]},
                }
            },
        },
        config={},
    )

    assert coverage[0]["requirement_type"] == "responsibility"
    assert coverage[0]["selected_support"] == "verified"
    assert coverage[0]["support_method"] == "responsibility_direct_support"
    assert coverage[0]["supporting_evidence_ids"] == ["ev-sql"]


def test_contextual_selection_cannot_become_stage7_direct_support() -> None:
    from fitcv.evidence import retrieve_evidence_bundle

    job = {
        "responsibilities": ["Support stakeholder management."],
        "responsibility_entities": [{"source_requirement_id": "req-duty", "text": "Support stakeholder management."}],
    }
    item = {"evidence_id": "transfer", "schema_version": "candidate-evidence.v1", "kind": "project",
            "source_section": "projects", "text": "Supported SOP development and interdepartmental coordination.",
            "scoring_context": "Supported SOP development and interdepartmental coordination."}
    profile = {"schema_version": "candidate-profile.v2", "_projected_evidence_pool": [item]}
    bundle = retrieve_evidence_bundle(profile, job, top_k=1, config={})
    assert bundle["responsibility_context"]["selected"] == {"req-duty": ["transfer"]}
    assert bundle["requirement_support"]["responsibility"]["selected"] == {}
    result = _build_requirement_coverage(job, bundle["selected_evidence"], gap_summary={},
                                         evidence_selection_summary=bundle, config={})[0]
    assert result["selected_support"] != "verified"
    assert result["support_method"] == "none"
    assert result["supporting_evidence_ids"] == []
    assert result["evidence_support_count"] == 0


def test_loose_routes_project_backed_experience_gap_as_stretch() -> None:
    profile = {
        "name": "Candidate",
        "skills": [{"name": "Power BI"}],
        "experiences": [],
        "projects": [
            {
                "name": "Sales dashboard",
                "skills": ["Power BI"],
                "highlights": ["Built a Power BI dashboard from sales data."],
            }
        ],
    }
    job = {
        "job_url": "https://example.com/job/loose",
        "title": "BI Analyst",
        "baseline_fit": 0.2,
        "baseline_fit_label": "skip",
        "required_skills": ["Power BI commercial experience"],
    }
    config = {
        **_config(),
        "cv_analysis": {"experience_evidence_mode": "loose"},
    }

    assert should_route_loose_experience_review(job, profile, config) is True
    result = analyze_ranked_job(job, profile, config)

    assert result["status"] == "ready_for_generation"
    assert result["ranking_fit_label"] == "skip"
    assert result["fit_classification"] == "stretch"
    assert result["experience_evidence_summary"]["mode"] == "loose"
    assert result["experience_evidence_summary"]["gaps"]


def test_loose_does_not_route_project_gap_for_senior_target() -> None:
    profile = {
        "skills": [{"name": "Power BI"}],
        "years_experience": 2,
        "preferences": {"seniority_target": "senior"},
        "experiences": [],
        "projects": [{"name": "Sales dashboard", "skills": ["Power BI"]}],
    }
    job = {
        "job_url": "https://example.com/job/senior",
        "title": "Senior BI Analyst",
        "seniority": "senior",
        "baseline_fit": 0.2,
        "required_skills": ["Power BI commercial experience"],
    }
    config = {**_config(), "cv_analysis": {"experience_evidence_mode": "loose"}}

    assert should_route_loose_experience_review(job, profile, config) is False


def test_full_and_strict_keep_unresolved_project_experience_blocked() -> None:
    profile = {
        "skills": [{"name": "Power BI"}],
        "experiences": [],
        "projects": [
            {
                "name": "Sales dashboard",
                "skills": ["Power BI"],
                "highlights": ["Built a Power BI dashboard from sales data."],
            }
        ],
    }
    job = {
        "job_url": "https://example.com/job/blocked",
        "title": "BI Analyst",
        "baseline_fit": 0.2,
        "baseline_fit_label": "skip",
        "required_skills": ["Power BI commercial experience"],
    }
    for mode in ("full", "strict"):
        result = analyze_ranked_job(
            job,
            profile,
            {**_config(), "cv_analysis": {"experience_evidence_mode": mode}},
        )
        assert result["status"] == "blocked_by_reranker_fit"
        assert result["fit_classification"] == "skip"


@pytest.mark.parametrize("mode", ["full", "strict"])
def test_numeric_experience_bounds_use_candidate_years_for_gate(mode: str) -> None:
    job = {
        "job_url": "https://example.com/job/years",
        "title": "Data Analyst",
        "baseline_fit": 0.8,
        "baseline_fit_label": "strong",
        "required_skills": [],
        "years_experience_min": 4,
        "years_experience_max": 6,
    }
    profile = {**_profile(), "years_experience": 5}

    result = analyze_ranked_job(
        job,
        profile,
        {**_config(), "cv_analysis": {"experience_evidence_mode": mode}},
    )

    years_row = next(
        row for row in result["requirement_coverage"]
        if row["requirement_id"] == "professional_experience:years"
    )
    assert years_row["selected_support"] == "verified"
    assert "professional_experience:years" in result["experience_evidence_summary"]["professional_experience"]["verified_requirement_ids"]
    assert result["status"] == "ready_for_generation"


def test_zero_default_experience_minimum_does_not_create_fit_gate() -> None:
    profile = {**_profile()}
    profile.pop("years_experience", None)
    job = {
        **_job(),
        "years_experience_min": 0,
        "years_experience_max": None,
    }

    result = analyze_ranked_job(job, profile, _config())

    assert result["status"] == "ready_for_generation"
    assert not any(
        row["requirement_id"] == "professional_experience:years"
        for row in result["requirement_coverage"]
    )
    assert result["experience_evidence_summary"]["professional_experience"] == {
        "verified_requirement_ids": [],
        "unverified_requirement_ids": [],
    }


def test_numeric_experience_resolution_verifies_without_canonical_skill() -> None:
    job = {
        "required_skills": [],
        "years_experience_min": 4,
        "years_experience_max": 6,
    }
    coverage = _build_requirement_coverage(
        job,
        [],
        gap_summary={},
        evidence_selection_summary={},
        config={"cv_analysis": {"experience_evidence_mode": "strict"}},
        requirement_resolutions=[{
            "resolution_id": "years-resolution",
            "requirement_instance_id": "professional_experience:years",
            "resolution_key": "professional_experience:years",
            "resolution_action": "RESOLVE_WITH_ANSWER",
            "resolution_payload": {"answer_text": "I have 5 years of professional experience."},
        }],
    )

    assert coverage[0]["selected_support"] == "verified"
    assert coverage[0]["supporting_evidence_ids"] == ["years-resolution"]


def test_extract_job_url_accepts_indeed_url_alias() -> None:
    assert extract_job_url(
        {
            "url": "https://de.indeed.com/viewjob?jk=indeed123",
            "jobUrl": "https://employer.example/apply/indeed123",
        }
    ) == (
        "https://de.indeed.com/viewjob?jk=indeed123"
    )


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_emits_extended_analysis_fields(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {"fingerprint": "analysis::1"}
    mock_bundle.return_value = {
        "source_profile_schema_version": "candidate-profile.v2",
        "projection_schema_version": "candidate-evidence.v1",
        "projection_fingerprint": "projection::1",
        "selected_evidence": [{"evidence_id": "exp-1", "evidence_type": "experience_entry"}],
        "channel_counts": {"required_skill_support": 1},
        "merged_pool_size": 1,
        "deduped_pool_size": 1,
        "effective_channel_pool_size": 1,
    }
    mock_gap.return_value = {"matched": ["SQL"], "missing": ["Python"]}

    result = analyze_ranked_job(_job(), _profile(), _config())

    assert result["status"] == "ready_for_generation"
    assert "requirement_coverage" in result
    assert any(item["requirement"] == "Python" for item in result["requirement_coverage"])
    assert result["do_not_claim"] == ["Python"]
    assert result["section_confidence_hints"]["experience"] in {"medium", "high"}


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_accepts_prior_review_fit_without_ranking_score(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {"fingerprint": "analysis::review"}
    mock_bundle.return_value = {
        "selected_evidence": [],
        "channel_counts": {},
        "merged_pool_size": 0,
        "deduped_pool_size": 0,
        "effective_channel_pool_size": 0,
    }
    mock_gap.return_value = {"matched": [], "missing": []}
    job = {"job_url": "https://example.com/review", "required_skills": []}

    result = analyze_ranked_job(
        job,
        _profile(),
        _config(),
        fit_classification_override="stretch",
    )

    assert result["fit_classification"] == "stretch"
    assert result["status"] != "blocked_by_reranker_fit"


def test_analyze_ranked_job_reuses_supplied_projection_without_rebuilding() -> None:
    projection = {
        "items": [],
        "fingerprint": "projection::shared",
    }
    config = _config()
    config["cv_analysis"] = {"experience_evidence_mode": "full"}
    config["_requirement_resolutions"] = [{"candidate_profile_id": "other-candidate"}]

    with (
        patch("fitcv.agentic_cv_analysis.build_evidence_projection", side_effect=AssertionError("projection rebuilt")),
        patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle", return_value={"selected_evidence": []}),
        patch("fitcv.agentic_cv_analysis.compute_gap", return_value={"matched": [], "missing": []}),
    ):
        result = analyze_ranked_job(
            {**_job(), "baseline_fit_label": "strong"},
            _profile(),
            config,
            evidence_projection=projection,
        )

    assert result["status"] in {"ready_for_generation", "skipped_fit_gate"}


@patch("fitcv.agentic_cv_analysis.retrieve_evidence")
@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
@patch("fitcv.agentic_cv_analysis.build_evidence_projection")
def test_analyze_ranked_job_applies_profile_scoped_resolution(
    mock_projection,
    mock_fingerprint,
    mock_bundle,
    mock_gap,
    mock_retrieve,
) -> None:
    mock_projection.return_value = {"fingerprint": "projection::resolution"}
    mock_fingerprint.return_value = {"fingerprint": "analysis::resolution"}
    mock_bundle.return_value = {
        "projection_fingerprint": "projection::resolution",
        "selected_evidence": [],
        "selected_evidence_ids": [],
    }
    mock_retrieve.return_value = []
    mock_gap.return_value = {"matched": ["SQL"], "missing": ["Python"]}
    profile = {**_profile(), "candidate_profile_id": "candidate-1", "revision": "7"}
    config = {
        **_config(),
        "_requirement_resolutions": [
            {
                "resolution_id": "resolution-1",
                "candidate_profile_id": "candidate-1",
                "candidate_profile_revision": "7",
                "source_profile_fingerprint": "projection::resolution",
                "resolution_key": "required_skill:python",
                "requirement_instance_id": "required_skill:python",
                "resolution_action": "RESOLVE_WITH_ANSWER",
                "resolution_payload": {"answer_text": "Used Python for four years."},
            }
        ],
    }

    result = analyze_ranked_job(_job(), profile, config)

    python_row = next(item for item in result["requirement_coverage"] if item["requirement"] == "Python")
    assert python_row["selected_support"] == "verified"
    assert python_row["resolution_id"] == "resolution-1"
    assert python_row["supporting_evidence_ids"] == ["resolution-1"]
    assert any(item["evidence_id"] == "resolution-1" for item in result["evidence_payload"])
    assert all(item["affected_fact"] != "Python" for item in result["uncertainties"])


@patch("fitcv.agentic_cv_analysis.retrieve_evidence")
@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
@patch("fitcv.agentic_cv_analysis.build_evidence_projection")
def test_strict_resolution_requires_and_accepts_explicit_professional_context(
    mock_projection,
    mock_fingerprint,
    mock_bundle,
    mock_gap,
    mock_retrieve,
) -> None:
    mock_projection.return_value = {"fingerprint": "projection::strict-resolution"}
    mock_fingerprint.return_value = {"fingerprint": "analysis::strict-resolution"}
    mock_bundle.return_value = {"selected_evidence": [], "selected_evidence_ids": []}
    mock_retrieve.return_value = []
    mock_gap.return_value = {"matched": [], "missing": ["Python professional experience"]}
    profile = {**_profile(), "candidate_profile_id": "candidate-1", "revision": "7"}
    job = {
        **_job(),
        "required_skills": ["Python professional experience"],
        "required_skill_entities": [
            {"raw_text": "Python professional experience", "canonical": "python"}
        ],
    }
    requirement_id = build_required_skill_descriptors(job, _config())[0]["requirement_instance_id"]

    def analyze(answer_text: str) -> dict:
        return analyze_ranked_job(
            job,
            profile,
            {
                **_config(),
                "cv_analysis": {"experience_evidence_mode": "strict"},
                "_requirement_resolutions": [{
                    "resolution_id": "strict-resolution",
                    "candidate_profile_id": "candidate-1",
                    "candidate_profile_revision": "7",
                    "source_profile_fingerprint": "projection::strict-resolution",
                    "resolution_key": requirement_id,
                    "requirement_instance_id": requirement_id,
                    "resolution_action": "RESOLVE_WITH_ANSWER",
                    "resolution_payload": {"answer_text": answer_text},
                }],
            },
        )

    assert analyze("Used Python for four years")["requirement_coverage"][0]["selected_support"] in {
        "relevant_unverified",
        "unsupported",
    }
    assert analyze(
        "Used Python for four years with classmates in an academic project."
    )["requirement_coverage"][0]["selected_support"] in {
        "relevant_unverified",
        "unsupported",
    }
    assert analyze("Used Python in professional employment at Acme for four years.")["requirement_coverage"][0]["selected_support"] == "verified"


@patch("fitcv.agentic_cv_analysis.retrieve_evidence")
@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
@patch("fitcv.agentic_cv_analysis.build_evidence_projection")
def test_candidate_resolution_answer_uses_requirement_qualifiers(
    mock_projection,
    mock_fingerprint,
    mock_bundle,
    mock_gap,
    mock_retrieve,
) -> None:
    mock_projection.return_value = {"fingerprint": "projection::resolution-qualifiers"}
    mock_fingerprint.return_value = {"fingerprint": "analysis::resolution-qualifiers"}
    mock_bundle.return_value = {
        "projection_fingerprint": "projection::resolution-qualifiers",
        "selected_evidence": [],
        "selected_evidence_ids": [],
    }
    mock_retrieve.return_value = []
    mock_gap.return_value = {"matched": [], "missing": ["3 years production Python"]}
    profile = {**_profile(), "candidate_profile_id": "candidate-1", "revision": "7"}
    job = {
        **_job(),
        "required_skills": ["3 years production Python"],
        "required_skill_entities": [
            {"raw_text": "3 years production Python", "canonical": "python"}
        ],
    }
    requirement_instance_id = build_required_skill_descriptors(job, _config())[0][
        "requirement_instance_id"
    ]

    for answer_text, expected_status in (
        ("No production Python experience.", "contradicted"),
        ("Python classroom training.", "relevant_unverified"),
        ("", "pending"),
    ):
        config = {
            **_config(),
            "_requirement_resolutions": [
                {
                    "resolution_id": "resolution-qualifier",
                    "candidate_profile_id": "candidate-1",
                    "candidate_profile_revision": "7",
                    "source_profile_fingerprint": "projection::resolution-qualifiers",
                    "resolution_key": requirement_instance_id,
                    "requirement_instance_id": requirement_instance_id,
                    "resolution_action": "RESOLVE_WITH_ANSWER",
                    "resolution_payload": {"answer_text": answer_text},
                }
            ],
        }

        result = analyze_ranked_job(job, profile, config)

        python_row = result["requirement_coverage"][0]
        assert python_row["selected_support"] == expected_status


@patch("fitcv.agentic_cv_analysis.retrieve_evidence")
@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
@patch("fitcv.agentic_cv_analysis.build_evidence_projection")
def test_candidate_resolution_does_not_transfer_qualifiers_between_skills(
    mock_projection,
    mock_fingerprint,
    mock_bundle,
    mock_gap,
    mock_retrieve,
) -> None:
    mock_projection.return_value = {"fingerprint": "projection::resolution-cross-skill"}
    mock_fingerprint.return_value = {"fingerprint": "analysis::resolution-cross-skill"}
    mock_bundle.return_value = {
        "projection_fingerprint": "projection::resolution-cross-skill",
        "selected_evidence": [],
        "selected_evidence_ids": [],
    }
    mock_retrieve.return_value = []
    mock_gap.return_value = {"matched": [], "missing": ["3 years production SQL"]}
    profile = {**_profile(), "candidate_profile_id": "candidate-1", "revision": "7"}
    job = {
        **_job(),
        "required_skills": ["3 years production SQL"],
        "required_skill_entities": [
            {"raw_text": "3 years production SQL", "canonical": "sql"}
        ],
    }
    requirement_instance_id = build_required_skill_descriptors(job, _config())[0][
        "requirement_instance_id"
    ]
    config = {
        **_config(),
        "_requirement_resolutions": [
            {
                "resolution_id": "resolution-cross-skill",
                "candidate_profile_id": "candidate-1",
                "candidate_profile_revision": "7",
                "source_profile_fingerprint": "projection::resolution-cross-skill",
                "resolution_key": requirement_instance_id,
                "requirement_instance_id": requirement_instance_id,
                "resolution_action": "RESOLVE_WITH_ANSWER",
                "resolution_payload": {
                    "answer_text": "5 years production Python; SQL classroom exercises"
                },
            }
        ],
    }

    result = analyze_ranked_job(job, profile, config)

    assert result["requirement_coverage"][0]["selected_support"] == "relevant_unverified"


@patch("fitcv.agentic_cv_analysis.retrieve_evidence")
@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
@patch("fitcv.agentic_cv_analysis.build_evidence_projection")
def test_candidate_resolution_answer_must_name_required_skill(
    mock_projection,
    mock_fingerprint,
    mock_bundle,
    mock_gap,
    mock_retrieve,
) -> None:
    mock_projection.return_value = {"fingerprint": "projection::resolution-skill"}
    mock_fingerprint.return_value = {"fingerprint": "analysis::resolution-skill"}
    mock_bundle.return_value = {
        "projection_fingerprint": "projection::resolution-skill",
        "selected_evidence": [],
        "selected_evidence_ids": [],
    }
    mock_retrieve.return_value = []
    mock_gap.return_value = {"matched": [], "missing": ["SQL"]}
    profile = {**_profile(), "candidate_profile_id": "candidate-1", "revision": "7"}
    job = {
        **_job(),
        "required_skills": ["SQL"],
        "required_skill_entities": [{"raw_text": "SQL", "canonical": "sql"}],
    }
    requirement_id = build_required_skill_descriptors(job, _config())[0]["requirement_id"]

    def analyze(answer_text: str) -> dict:
        return analyze_ranked_job(
            job,
            profile,
            {
                **_config(),
                "_requirement_resolutions": [{
                    "resolution_id": "resolution-skill",
                    "candidate_profile_id": "candidate-1",
                    "candidate_profile_revision": "7",
                    "source_profile_fingerprint": "projection::resolution-skill",
                    "resolution_key": requirement_id,
                    "requirement_instance_id": requirement_id,
                    "resolution_action": "RESOLVE_WITH_ANSWER",
                    "resolution_payload": {"answer_text": answer_text},
                }],
            },
        )

    assert analyze("Used SQL for four years.")["requirement_coverage"][0]["selected_support"] == "verified"
    assert analyze("Python experience.")["requirement_coverage"][0]["selected_support"] == "relevant_unverified"
    assert analyze("I do not have SQL experience.")["requirement_coverage"][0]["selected_support"] == "contradicted"

def test_candidate_resolution_answer_matches_literal_requirement_text() -> None:
    assert _answer_mentions_requirement(
        "Golang experience.",
        {"canonical_skill": "go", "original_requirements": ["Golang"]},
        _config(),
    ) is True


@patch("fitcv.agentic_cv_analysis.retrieve_evidence")
@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
@patch("fitcv.agentic_cv_analysis.build_evidence_projection")
def test_resolution_actions_remain_fail_closed(
    mock_projection,
    mock_fingerprint,
    mock_bundle,
    mock_gap,
    mock_retrieve,
) -> None:
    mock_projection.return_value = {"fingerprint": "projection::resolution-actions"}
    mock_fingerprint.return_value = {"fingerprint": "analysis::resolution-actions"}
    mock_bundle.return_value = {
        "projection_fingerprint": "projection::resolution-actions",
        "selected_evidence": [],
        "selected_evidence_ids": [],
    }
    mock_retrieve.return_value = []
    mock_gap.return_value = {"matched": [], "missing": ["SQL"]}
    profile = {**_profile(), "candidate_profile_id": "candidate-1", "revision": "7"}
    job = {**_job(), "required_skills": ["SQL"]}
    requirement_id = build_required_skill_descriptors(job, _config())[0]["requirement_id"]

    def analyze(
        action: str,
        answer_text: str = "",
        experience_mode: str = "full",
    ) -> dict:
        return analyze_ranked_job(
            job,
            profile,
            {
                **_config(),
                "cv_analysis": {"experience_evidence_mode": experience_mode},
                "_requirement_resolutions": [
                    {
                        "resolution_id": f"resolution-{action.lower()}",
                        "candidate_profile_id": "candidate-1",
                        "candidate_profile_revision": "7",
                        "source_profile_fingerprint": "projection::resolution-actions",
                        "resolution_key": requirement_id,
                        "requirement_instance_id": requirement_id,
                        "resolution_action": action,
                        "resolution_payload": {"answer_text": answer_text},
                    }
                ],
            },
        )

    confirmed_omit = analyze("CONFIRM_OMIT")["requirement_coverage"][0]
    assert confirmed_omit["selected_support"] == "confirmed_omit"
    assert confirmed_omit["support_strength"] == "omitted"
    assert confirmed_omit["supporting_evidence_ids"] == []

    for experience_mode in ("full", "strict"):
        override_result = analyze("OVERRIDE_BLOCK", experience_mode=experience_mode)
        override_block = override_result["requirement_coverage"][0]
        assert override_block["selected_support"] == "unsupported"
        assert override_block["supporting_evidence_ids"] == []
        assert override_result["status"] == "ready_for_generation"
        assert override_result["experience_evidence_summary"]["professional_experience"]["unverified_requirement_ids"] == []

    contradicted = analyze("RESOLVE_WITH_ANSWER", "I do not have SQL experience.")["requirement_coverage"][0]
    assert contradicted["selected_support"] == "contradicted"


def test_requirement_uncertainty_carries_profile_identity_at_creation() -> None:
    rows = _build_requirement_uncertainties(
        [
            {
                "requirement_instance_id": "required_skill_instance:python:1",
                "requirement": "Python",
                "selected_support": "unsupported",
            }
        ],
        {"projection_fingerprint": "projection-1"},
        [],
        candidate_profile_id="candidate-1",
        candidate_profile_revision="7",
    )

    assert rows[0]["candidate_profile_id"] == "candidate-1"
    assert rows[0]["candidate_profile_revision"] == "7"
    assert rows[0]["source_profile_fingerprint"] == "projection-1"


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_converges_legacy_profile_before_evidence(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {"fingerprint": "analysis::legacy"}
    mock_bundle.return_value = {
        "source_profile_schema_version": "candidate-profile.v2",
        "selected_evidence": [],
    }
    mock_gap.return_value = {"matched": ["SQL"], "missing": []}
    profile = {
        "name": "Legacy Candidate",
        "experiences": [
            {
                "id": "exp_1",
                "role": "Data Engineer",
                "company": "Example",
                "bullets": [{"text": "Built SQL pipelines.", "skills": ["SQL"]}],
            }
        ],
        "education": [{"id": "edu_1", "degree": "MSc", "institution": "Example", "gpa": "1.0"}],
        "projects": [],
        "achievements": [{"id": "ach_1", "text": "Improved reporting", "category": "performance", "evidence_refs": ["exp_1"]}],
        "certifications": [],
        "volunteering": [],
        "languages": [{"id": "lang_1", "name": "English", "native": False}],
        "skills": [{"id": "skill_1", "name": "SQL", "category": "Data", "level": "advanced", "years": 5, "evidence_refs": ["exp_1"]}],
        "interests": [],
        "preferences": {},
    }

    result = analyze_ranked_job(_job(), profile, _config())

    assert result["status"] == "ready_for_generation"
    assert mock_bundle.called
    assert mock_bundle.call_args.args[0]["schema_version"] == "candidate-profile.v2"


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_preserves_bundle_evidence_summary_fields(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {"fingerprint": "analysis::2"}
    mock_bundle.return_value = {
        "source_profile_schema_version": "candidate-profile.v2",
        "projection_schema_version": "candidate-evidence.v1",
        "projection_fingerprint": "projection::1",
        "selected_evidence": [{"evidence_id": "exp-1", "evidence_type": "experience_entry"}],
        "selected_evidence_ids": ["exp-1"],
        "channel_counts": {"required_skill_support": 1},
        "merged_pool_size": 2,
        "deduped_pool_size": 1,
        "effective_channel_pool_size": 3,
        "hybrid_alignment": {"responsibility": {"lexical_weight": 0.25, "semantic_weight": 0.75}},
        "semantic_alignment": {"enabled": True},
    }
    mock_gap.return_value = {"matched": ["SQL"], "missing": []}

    result = analyze_ranked_job(_job(), _profile(), _config())
    summary = result["evidence_selection_summary"]

    assert summary["fallback_used"] is False
    assert summary["selected_evidence_count"] == 1
    assert summary["selected_evidence_ids"] == ["exp-1"]
    assert summary["source_profile_schema_version"] == "candidate-profile.v2"
    assert summary["projection_schema_version"] == "candidate-evidence.v1"
    assert summary["projection_fingerprint"] == "projection::1"
    assert summary["merged_pool_size"] == 2
    assert summary["deduped_pool_size"] == 1
    assert summary["hybrid_alignment"]["responsibility_alignment"] == {
        "lexical_weight": 0.25,
        "semantic_weight": 0.75,
    }


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_ignores_retired_cv_analysis_sleep(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {"fingerprint": "analysis::3"}
    mock_bundle.return_value = {
        "selected_evidence": [{"evidence_id": "exp-1", "evidence_type": "experience_entry"}],
        "channel_counts": {"required_skill_support": 1},
        "merged_pool_size": 1,
        "deduped_pool_size": 1,
        "effective_channel_pool_size": 1,
    }
    mock_gap.return_value = {"matched": ["SQL"], "missing": []}
    config = _config()
    config["stage_runtime"] = {"cv_analysis": {"sleep_secs": 0.3}}

    analyze_ranked_job(_job(), _profile(), config)




def test_resolve_ranked_job_fit_recomputes_persisted_label_from_numeric_score() -> None:
    base_job = _job()
    base_job["baseline_fit_label"] = "stretch"
    base_job["fit_label"] = "skip"
    base_job["ai_score"] = 0.99
    job_a = dict(base_job)
    job_b = dict(base_job)
    job_a["matched_strengths"] = ["SQL"]
    job_a["key_risks"] = ["Missing Spark"]
    job_b["matched_strengths"] = ["Different"]
    job_b["key_risks"] = ["Different"]

    assert resolve_ranked_job_fit(job_a, _config()) == "strong"
    assert resolve_ranked_job_fit(job_b, _config()) == "strong"


def test_resolve_ranked_job_fit_derives_from_baseline_score_then_marks_missing_score_unknown() -> None:
    assert resolve_ranked_job_fit({"baseline_fit": 0.55}, _config()) == "stretch"
    assert resolve_ranked_job_fit({"ai_score": 0.99, "fit_label": "strong"}, _config()) is None

def test_build_analysis_input_summary_prefers_canonical_skill_lists_when_available() -> None:
    summary = build_analysis_input_summary(
        {
            "required_skills": ["SQL", "Python scripting"],
            "required_skills_canonical": ["sql", "python"],
            "preferred_skills": ["Airflow orchestration"],
            "preferred_skills_canonical": ["apache airflow"],
            "responsibilities": ["Build dashboards"],
            "job_family": "analytics",
        }
    )

    assert summary["required_skills"] == ["sql", "python"]
    assert summary["preferred_skills"] == ["apache airflow"]


def test_build_analysis_input_summary_falls_back_to_raw_skills_when_canonical_missing() -> None:
    summary = build_analysis_input_summary(
        {
            "required_skills": ["SQL", "Python"],
            "preferred_skills": ["Airflow"],
            "responsibilities": ["Build dashboards"],
        }
    )

    assert summary["required_skills"] == ["SQL", "Python"]
    assert summary["preferred_skills"] == ["Airflow"]
@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_trace_input_summary_prefers_canonical_skill_counts(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {"fingerprint": "analysis::trace-counts"}
    mock_bundle.return_value = {
        "selected_evidence": [{"evidence_id": "exp-1", "evidence_type": "experience_entry"}],
        "channel_counts": {"required_skill_support": 1},
        "merged_pool_size": 1,
        "deduped_pool_size": 1,
        "effective_channel_pool_size": 1,
    }
    mock_gap.return_value = {"matched": ["SQL"], "missing": []}

    job = _job()
    job["required_skills"] = ["SQL", "Python", "Spark"]
    job["required_skills_canonical"] = ["sql"]
    job["preferred_skills"] = ["Airflow", "dbt"]
    job["preferred_skills_canonical"] = ["apache airflow"]

    result = analyze_ranked_job(job, _profile(), _config())
    input_summary = result["cv_analysis_trace"]["input_summary"]

    assert input_summary["required_skills_count"] == 1
    assert input_summary["preferred_skills_count"] == 1

    job["required_skills_canonical"] = []
    job["preferred_skills_canonical"] = []
    fallback_result = analyze_ranked_job(job, _profile(), _config())
    fallback_input_summary = fallback_result["cv_analysis_trace"]["input_summary"]

    assert fallback_input_summary["required_skills_count"] == 3
    assert fallback_input_summary["preferred_skills_count"] == 2

def _complete_reusable_record() -> dict:
    job = _job()
    job["raw_job_fingerprint"] = "raw-job-1"
    return {
        "raw_job_fingerprint": "raw-job-1",
        "job_url": job["job_url"],
        "job_title": job["title"],
        "status": "ready_for_generation",
        "analysis_input_fingerprint": "analysis::reuse",
        "analysis_input_components": {
            "contract_fingerprint": "contract::1",
            "profile_payload_hash": "profile::1",
            "job_payload_hash": "job::1",
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "candidate_profile_checksum": "profile-checksum-1",
            "requirement_support_policy_version": REQUIREMENT_SUPPORT_POLICY_VERSION,
        },
        "analysis_reuse_status": "fresh_compute",
        "reuse_decision": {"decision": "fresh_compute"},
        "ranking_fit_label": "strong",
        "fit_classification": "strong",
        "decision_chain": {},
        "job_snapshot": dict(job),
        "evidence_payload": [{"evidence_id": "exp-1", "evidence_type": "experience_entry"}],
        "evidence_used": [{"evidence_type": "experience_entry"}],
        "evidence_selection_summary": {"selected_evidence_count": 1, "fallback_used": False},
        "gap_summary": {"matched": ["SQL"], "missing": ["Python"]},
        "requirement_coverage": [],
        "section_confidence_hints": {"experience": "medium"},
        "do_not_claim": ["Python"],
        "outcome_reason": None,
        "error": None,
        "cv_analysis_trace": {"step_id": "cv_analysis"},
    }


def test_cv_analysis_fingerprint_uses_raw_identity_not_mutable_url() -> None:
    job_a = _job()
    job_a["raw_job_fingerprint"] = "raw-job-1"
    job_b = dict(job_a)
    job_b["job_url"] = "https://destination.example.com/job/1"

    fingerprint_a = build_cv_analysis_input_fingerprint(_profile(), job_a, _config())
    fingerprint_b = build_cv_analysis_input_fingerprint(_profile(), job_b, _config())

    assert CV_ANALYSIS_REUSE_SCHEMA_VERSION == "cv_analysis_reuse_v3"
    assert fingerprint_a["fingerprint"] == fingerprint_b["fingerprint"]
    assert fingerprint_a["payload"]["job"]["raw_job_fingerprint"] == "raw-job-1"
    assert "job_url" not in fingerprint_a["payload"]["job"]


def test_cv_analysis_fingerprint_changes_when_evidence_bearing_sections_change() -> None:
    profile_a = _profile()
    profile_b = _profile()
    profile_a["education"] = [{"id": "edu-1", "degree": "MSc", "institution": "Example"}]
    profile_b["education"] = [{"id": "edu-1", "degree": "PhD", "institution": "Example"}]
    profile_a["certifications"] = [{"id": "cert-1", "name": "SQL", "issuer": "Example"}]
    profile_b["certifications"] = [{"id": "cert-1", "name": "Python", "issuer": "Example"}]
    profile_a["volunteering"] = [{"id": "vol-1", "organization": "Data Club", "role": "Mentor"}]
    profile_b["volunteering"] = [{"id": "vol-1", "organization": "Open Data", "role": "Mentor"}]

    fingerprint_a = build_cv_analysis_input_fingerprint(profile_a, _job(), _config())
    fingerprint_b = build_cv_analysis_input_fingerprint(profile_b, _job(), _config())

    assert fingerprint_a["fingerprint"] != fingerprint_b["fingerprint"]


def test_cv_analysis_fingerprint_uses_only_managed_profile_provenance() -> None:
    managed = build_cv_analysis_input_fingerprint(_profile(), _job(), _config())
    unmanaged = _profile()
    unmanaged.pop("_runtime_compatibility")
    unmanaged.update(
        {
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "candidate_profile_checksum": "profile-checksum-1",
        }
    )

    assert managed["payload"]["candidate_profile_id"] == "candidate-1"
    assert managed["payload"]["candidate_profile_revision"] == "7"
    assert managed["payload"]["candidate_profile_checksum"] == "profile-checksum-1"
    unmanaged_fingerprint = build_cv_analysis_input_fingerprint(unmanaged, _job(), _config())
    assert unmanaged_fingerprint["payload"]["candidate_profile_id"] is None
    assert unmanaged_fingerprint["payload"]["candidate_profile_revision"] is None
    assert unmanaged_fingerprint["payload"]["candidate_profile_checksum"] is None
    revision_only = _profile()
    revision_only["_runtime_compatibility"]["candidate_profile_revision"] = "8"
    revision_only_fingerprint = build_cv_analysis_input_fingerprint(revision_only, _job(), _config())
    assert revision_only_fingerprint["payload"]["candidate_profile_checksum"] == managed["payload"]["candidate_profile_checksum"]
    assert revision_only_fingerprint["fingerprint"] != managed["fingerprint"]


def test_real_canonical_profile_emits_requirement_coverage_without_mocks() -> None:
    profile = yaml.safe_load(
        Path("data/candidate_profile.v2.sample.yaml").read_text(encoding="utf-8")
    )
    job = {
        "job_url": "https://example.com/job/live-probe",
        "title": "Data Analyst",
        "baseline_fit": 0.8,
        "baseline_fit_label": "strong",
        "required_skills": ["SQL", "Python"],
        "required_skill_entities": [
            {"raw_text": "SQL", "canonical": "sql"},
            {"raw_text": "Python", "canonical": "python"},
        ],
        "preferred_skills": [],
        "responsibilities": ["Build dashboards"],
    }
    result = analyze_ranked_job(
        job,
        profile,
        {
            "pipeline": {"evidence_top_k": 2},
            "ranking_policy": {"fit_label_thresholds": {"strong": 0.7, "stretch": 0.4}},
            "cv_analysis": {
                "semantic_alignment": {"enabled": False},
                "selection_policy": {"requirement_gain_weight": 0.10},
            },
        },
    )

    assert result["status"] == "ready_for_generation"
    assert {
        str(row["canonical_skill"]): row["selected_support"]
        for row in result["requirement_coverage"]
    } == {"sql": "verified", "python": "verified"}


def _canonical_requirement_profile(text: str, skill: str) -> dict:
    profile = yaml.safe_load(
        Path("data/candidate_profile.v2.sample.yaml").read_text(encoding="utf-8")
    )
    profile["education"] = []
    profile["projects"] = []
    profile["achievements"] = []
    profile["certifications"] = []
    profile["volunteering"] = []
    evidence = profile["experiences"][0]["evidence"][0]
    evidence["text"] = text
    evidence["source_refs"] = [{"document_id": "doc_cv_1"}]
    profile["skills"] = [
        {
            "id": "skill_requirement",
            "name": skill,
            "origin": "extracted_explicit",
            "confidence": 0.99,
            "support_status": "supported",
            "evidence_refs": [evidence["id"]],
        }
    ]
    return profile


def test_canonical_requirement_coverage_does_not_leak_qualifiers_across_fragments() -> None:
    result = analyze_ranked_job(
        {
            "job_url": "https://example.com/job/production-sql",
            "title": "Data Analyst",
            "baseline_fit": 0.8,
            "baseline_fit_label": "strong",
            "required_skills": ["3 years production SQL"],
            "required_skill_entities": [
                {"raw_text": "3 years production SQL", "canonical": "sql"}
            ],
            "preferred_skills": [],
            "responsibilities": [],
        },
        _canonical_requirement_profile(
            "5 years production Python; SQL classroom exercises",
            "SQL",
        ),
        {
            "pipeline": {"evidence_top_k": 2},
            "ranking_policy": {"fit_label_thresholds": {"strong": 0.7, "stretch": 0.4}},
            "cv_analysis": {"semantic_alignment": {"enabled": False}},
        },
    )

    assert result["requirement_coverage"][0]["selected_support"] != "verified"


def test_canonical_requirement_coverage_keeps_qualified_skill_support() -> None:
    result = analyze_ranked_job(
        {
            "job_url": "https://example.com/job/production-sql",
            "title": "Data Analyst",
            "baseline_fit": 0.8,
            "baseline_fit_label": "strong",
            "required_skills": ["3 years production SQL"],
            "required_skill_entities": [
                {"raw_text": "3 years production SQL", "canonical": "sql"}
            ],
            "preferred_skills": [],
            "responsibilities": [],
        },
        _canonical_requirement_profile(
            "4 years production SQL; Python classroom training",
            "SQL",
        ),
        {
            "pipeline": {"evidence_top_k": 2},
            "ranking_policy": {"fit_label_thresholds": {"strong": 0.7, "stretch": 0.4}},
            "cv_analysis": {"semantic_alignment": {"enabled": False}},
        },
    )

    assert result["requirement_coverage"][0]["selected_support"] == "verified"


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_requirement_coverage_does_not_infer_support_from_profile_match(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {"fingerprint": "analysis::support"}
    mock_bundle.return_value = {
        "selected_evidence": [{
            "evidence_id": "ev-java",
            "skills": ["Java"],
            "channel_scores": {"required_skill_support": 0.8},
        }],
        "requirement_support": {"pool": {}, "selected": {}},
    }
    mock_gap.return_value = {"matched": ["SQL"], "partial": [], "missing": []}

    result = analyze_ranked_job(
        {**_job(), "required_skills": ["SQL"], "required_skill_entities": [{"raw_text": "SQL", "canonical": "sql"}]},
        _profile(),
        _config(),
    )

    row = result["requirement_coverage"][0]
    assert row["profile_match"] == "matched"
    assert row["selected_support"] == "unsupported"
    assert row["support_strength"] == "unsupported"
    assert row["evidence_support_count"] == 0


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_requirement_coverage_preserves_partial_and_keeps_requirement_instances(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {"fingerprint": "analysis::partial"}
    mock_bundle.return_value = {
        "selected_evidence": [],
        "requirement_support": {"pool": {}, "selected": {}},
    }
    mock_gap.return_value = {
        "matched": [],
        "partial": [{"required": "Python programming", "candidate": "Python", "canonical": "python"}],
        "missing": [],
    }

    result = analyze_ranked_job(
        {
            **_job(),
            "required_skills": ["Python programming", "Python"],
            "required_skills_canonical": ["python", "python"],
            "required_skill_entities": [
                {"raw_text": "Python programming", "canonical": "python"},
                {"raw_text": "Python", "canonical": "python"},
            ],
        },
        _profile(),
        _config(),
    )

    assert len(result["requirement_coverage"]) == 2
    assert [row["profile_match"] for row in result["requirement_coverage"]] == ["partial", "partial"]
    assert {row["requirement"] for row in result["requirement_coverage"]} == {
        "Python programming",
        "Python",
    }
    assert all(row.get("requirement_instance_id") for row in result["requirement_coverage"])


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_requirement_coverage_marks_relevant_without_canonical_link_as_unverified(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {"fingerprint": "analysis::relevant"}
    mock_bundle.return_value = {
        "deduped_pool_size": 1,
        "selected_evidence": [{
            "evidence_id": "ev-relevant",
            "skills": ["Java"],
            "channel_scores": {"required_skill_support": 0.8},
            "scoring_context": "SQL dashboard reporting",
        }],
        "requirement_support": {"pool": {}, "selected": {}},
    }
    mock_gap.return_value = {"matched": [], "partial": [], "missing": ["SQL"]}

    result = analyze_ranked_job(
        {**_job(), "required_skills": ["SQL"], "required_skill_entities": [{"raw_text": "SQL", "canonical": "sql"}]},
        _profile(),
        _config(),
    )

    assert result["requirement_coverage"][0]["selected_support"] == "relevant_unverified"


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_requirement_coverage_drops_support_ids_not_present_after_selection(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {"fingerprint": "analysis::trim"}
    mock_bundle.return_value = {
        "deduped_pool_size": 2,
        "selected_evidence": [{"evidence_id": "ev-selected", "skills": ["Java"]}],
        "requirement_support": {
            "pool": {"required_skill:sql": ["ev-trimmed"]},
            "selected": {"required_skill:sql": ["ev-trimmed"]},
        },
    }
    mock_gap.return_value = {"matched": ["SQL"], "partial": [], "missing": []}

    result = analyze_ranked_job(
        {**_job(), "required_skills": ["SQL"], "required_skill_entities": [{"raw_text": "SQL", "canonical": "sql"}]},
        _profile(),
        _config(),
    )

    row = result["requirement_coverage"][0]
    assert row["selected_support"] == "not_selected"
    assert row["supporting_evidence_ids"] == []


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_emits_canonical_identity_and_reuse_fields(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {
        "fingerprint": "analysis::canonical",
        "payload": {
            "profile": {"name": "Candidate"},
            "job": {"raw_job_fingerprint": "raw-job-1"},
            "contract_fingerprint": "contract::1",
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "candidate_profile_checksum": "profile-checksum-1",
        },
    }
    mock_bundle.return_value = {"selected_evidence": []}
    mock_gap.return_value = {"matched": ["SQL"], "missing": ["Python"]}
    job = _job()
    job["raw_job_fingerprint"] = "raw-job-1"

    result = analyze_ranked_job(job, _profile(), _config())

    assert result["raw_job_fingerprint"] == "raw-job-1"
    assert result["analysis_input_components"]["contract_fingerprint"] == "contract::1"
    assert result["reuse_decision"]["decision"] == "fresh_compute"
    assert result["cv_analysis_trace"]["record_id"] == "fp:raw-job-1"
    assert result["cv_analysis_trace"]["scope_key"] == "fp:raw-job-1"


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_rebuilds_complete_exact_reuse_without_analysis(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {
        "fingerprint": "analysis::reuse",
        "payload": {
            "profile": {"name": "Candidate"},
            "job": {"raw_job_fingerprint": "raw-job-1"},
            "contract_fingerprint": "contract::1",
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "candidate_profile_checksum": "profile-checksum-1",
        },
    }
    job = _job()
    job["raw_job_fingerprint"] = "raw-job-1"
    job["job_url"] = "https://destination.example.com/job/1"

    result = analyze_ranked_job(
        job,
        _profile(),
        _config(),
        reusable_record=_complete_reusable_record(),
    )

    assert result["analysis_reuse_status"] == "reused_exact_match"
    assert result["reuse_decision"]["reason_code"] == "exact_fingerprint_match"
    assert result["job_url"] == job["job_url"]
    assert result["job_snapshot"] == job
    assert result["cv_analysis_trace"]["record_id"] == "fp:raw-job-1"
    mock_bundle.assert_not_called()
    mock_gap.assert_not_called()


@pytest.mark.parametrize(
    ("changed_field", "changed_value", "expected_reason"),
    [
        ("candidate_profile_revision", "8", "candidate_profile_revision_changed"),
        ("candidate_profile_id", "candidate-2", "candidate_profile_id_changed"),
        ("candidate_profile_checksum", "profile-checksum-2", "candidate_profile_checksum_changed"),
    ],
)
@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_recomputes_when_managed_profile_provenance_changes(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
    changed_field,
    changed_value,
    expected_reason,
) -> None:
    profile = _profile()
    profile["_runtime_compatibility"][changed_field] = changed_value
    mock_fingerprint.return_value = {
        "fingerprint": "analysis::changed-profile",
        "payload": {
            "profile": {"name": "Candidate"},
            "job": {"raw_job_fingerprint": "raw-job-1"},
            "contract_fingerprint": "contract::1",
            "candidate_profile_id": profile["_runtime_compatibility"]["candidate_profile_id"],
            "candidate_profile_revision": profile["_runtime_compatibility"]["candidate_profile_revision"],
            "candidate_profile_checksum": profile["_runtime_compatibility"]["candidate_profile_checksum"],
        },
    }
    mock_bundle.return_value = {"selected_evidence": []}
    mock_gap.return_value = {"matched": ["SQL"], "missing": []}
    job = _job()
    job["raw_job_fingerprint"] = "raw-job-1"

    result = analyze_ranked_job(
        job,
        profile,
        _config(),
        reusable_record=_complete_reusable_record(),
    )

    assert result["analysis_reuse_status"] == "fresh_compute"
    assert result["reuse_decision"]["reason_code"] == expected_reason
    assert result["analysis_input_components"][changed_field] == changed_value
    mock_bundle.assert_called_once()
    mock_gap.assert_called_once()


def test_analyze_ranked_job_rejects_historical_record_without_managed_profile_provenance() -> None:
    reusable_record = _complete_reusable_record()
    reusable_record["analysis_input_components"] = {
        key: value
        for key, value in reusable_record["analysis_input_components"].items()
        if not key.startswith("candidate_profile_")
    }

    with patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle") as mock_bundle, patch(
        "fitcv.agentic_cv_analysis.compute_gap"
    ) as mock_gap:
        mock_bundle.return_value = {"selected_evidence": []}
        mock_gap.return_value = {"matched": ["SQL"], "missing": []}
        result = analyze_ranked_job(
            _job(),
            _profile(),
            _config(),
            reusable_record=reusable_record,
        )

    assert result["analysis_reuse_status"] == "fresh_compute"
    assert result["reuse_decision"]["reason_code"] == "managed_profile_provenance_missing"
    mock_bundle.assert_called_once()
    mock_gap.assert_called_once()


@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_preserves_mode_on_exact_reuse(
    mock_fingerprint,
    mock_bundle,
) -> None:
    mock_fingerprint.return_value = {
        "fingerprint": "analysis::reuse-loose",
        "payload": {
            "profile": {"name": "Candidate"},
            "job": {"raw_job_fingerprint": "raw-job-1"},
            "contract_fingerprint": "contract::loose",
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "candidate_profile_checksum": "profile-checksum-1",
        },
    }
    reusable_record = _complete_reusable_record()
    reusable_record["analysis_input_fingerprint"] = "analysis::reuse-loose"
    reusable_record["analysis_input_components"]["contract_fingerprint"] = "contract::loose"
    reusable_record["analysis_input_components"]["experience_evidence_mode"] = "loose"
    config = {**_config(), "cv_analysis": {"experience_evidence_mode": "loose"}}
    job = _job()
    job["raw_job_fingerprint"] = "raw-job-1"

    result = analyze_ranked_job(
        job,
        _profile(),
        config,
        reusable_record=reusable_record,
    )

    assert result["analysis_reuse_status"] == "reused_exact_match"
    assert result["analysis_input_components"]["experience_evidence_mode"] == "loose"
    assert result["experience_evidence_summary"]["mode"] == "loose"
    mock_bundle.assert_not_called()


@patch("fitcv.agentic_cv_analysis.retrieve_evidence")
@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
@patch("fitcv.agentic_cv_analysis.build_evidence_projection")
def test_analyze_ranked_job_recomputes_v5_snapshot_after_support_policy_change(
    mock_projection,
    mock_fingerprint,
    mock_bundle,
    mock_gap,
    mock_retrieve,
) -> None:
    mock_projection.return_value = {"fingerprint": "projection::stale-policy"}
    mock_fingerprint.return_value = {
        "fingerprint": "analysis::stale-policy",
        "payload": {
            "contract_fingerprint": "contract::1",
            "requirement_support_policy_version": REQUIREMENT_SUPPORT_POLICY_VERSION,
        },
    }
    mock_bundle.return_value = {
        "projection_fingerprint": "projection::stale-policy",
        "selected_evidence": [],
        "selected_evidence_ids": [],
    }
    mock_retrieve.return_value = []
    mock_gap.return_value = {"matched": [], "missing": ["3 years production SQL"]}
    profile = {**_profile(), "candidate_profile_id": "candidate-1", "revision": "7"}
    job = {
        **_job(),
        "required_skills": ["3 years production SQL"],
        "required_skill_entities": [
            {"raw_text": "3 years production SQL", "canonical": "sql"}
        ],
    }
    requirement_instance_id = build_required_skill_descriptors(job, _config())[0][
        "requirement_instance_id"
    ]
    config = {
        **_config(),
        "_requirement_resolutions": [
            {
                "resolution_id": "resolution-stale-policy",
                "candidate_profile_id": "candidate-1",
                "candidate_profile_revision": "7",
                "source_profile_fingerprint": "projection::stale-policy",
                "resolution_key": requirement_instance_id,
                "requirement_instance_id": requirement_instance_id,
                "resolution_action": "RESOLVE_WITH_ANSWER",
                "resolution_payload": {
                    "answer_text": "5 years production Python; SQL classroom exercises"
                },
            }
        ],
    }
    reusable_record = _complete_reusable_record()
    reusable_record["analysis_input_fingerprint"] = "analysis::stale-policy"
    reusable_record["analysis_input_components"]["requirement_support_policy_version"] = "requirement-support-v5"
    reusable_record["requirement_coverage"] = [
        {"requirement": "3 years production SQL", "selected_support": "verified"}
    ]

    result = analyze_ranked_job(
        job,
        profile,
        config,
        reusable_record=reusable_record,
    )

    assert result["analysis_reuse_status"] == "fresh_compute"
    assert result["requirement_coverage"][0]["selected_support"] == "relevant_unverified"


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_recomputes_incomplete_reuse_candidate(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {
        "fingerprint": "analysis::reuse",
        "payload": {
            "profile": {"name": "Candidate"},
            "job": {"raw_job_fingerprint": "raw-job-1"},
            "contract_fingerprint": "contract::1",
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "candidate_profile_checksum": "profile-checksum-1",
        },
    }
    mock_bundle.return_value = {"selected_evidence": []}
    mock_gap.return_value = {"matched": ["SQL"], "missing": []}
    incomplete = _complete_reusable_record()
    incomplete.pop("cv_analysis_trace")
    job = _job()
    job["raw_job_fingerprint"] = "raw-job-1"

    result = analyze_ranked_job(
        job,
        _profile(),
        _config(),
        reusable_record=incomplete,
    )

    assert result["analysis_reuse_status"] == "fresh_compute"
    assert result["reuse_decision"]["reason_code"] == "incomplete_reusable_record"
    mock_bundle.assert_called_once()
    mock_gap.assert_called_once()


@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_converts_fingerprint_failure_to_record(mock_fingerprint) -> None:
    mock_fingerprint.side_effect = RuntimeError("fingerprint failed")
    job = _job()
    job["raw_job_fingerprint"] = "raw-job-1"

    result = analyze_ranked_job(job, _profile(), _config())

    assert result["status"] == "analysis_failed"
    assert result["analysis_input_fingerprint"] is None
    assert result["error"] == {"stage": "analysis", "message": "fingerprint failed"}
    assert result["cv_analysis_trace"]["record_id"] == "fp:raw-job-1"

@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_reuses_skipped_fit_gate_record(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {
        "fingerprint": "analysis::reuse",
        "payload": {
            "profile": {"name": "Candidate"},
            "job": {"raw_job_fingerprint": "raw-job-1"},
            "contract_fingerprint": "contract::1",
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "candidate_profile_checksum": "profile-checksum-1",
        },
    }
    reusable_record = _complete_reusable_record()
    reusable_record.update(
        {
            "status": "skipped_fit_gate",
            "fit_classification": "skip",
            "outcome_reason": {"stage": "fit_gate", "message": "cached skip"},
            "error": None,
        }
    )
    job = _job()
    job["raw_job_fingerprint"] = "raw-job-1"

    result = analyze_ranked_job(job, _profile(), _config(), reusable_record=reusable_record)

    assert result["status"] == "skipped_fit_gate"
    assert result["analysis_reuse_status"] == "reused_exact_match"
    assert result["outcome_reason"] == {"stage": "fit_gate", "message": "cached skip"}
    assert result["error"] is None
    mock_bundle.assert_not_called()
    mock_gap.assert_not_called()


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_recomputes_all_ineligible_reuse_candidates(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {
        "fingerprint": "analysis::reuse",
        "payload": {
            "profile": {"name": "Candidate"},
            "job": {"raw_job_fingerprint": "raw-job-1"},
            "contract_fingerprint": "contract::1",
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "candidate_profile_checksum": "profile-checksum-1",
        },
    }
    mock_bundle.return_value = {"selected_evidence": []}
    mock_gap.return_value = {"matched": ["SQL"], "missing": []}
    candidates: list[tuple[dict, str]] = []

    failed = _complete_reusable_record()
    failed["status"] = "analysis_failed"
    candidates.append((failed, "reusable_status_not_eligible"))

    blocked = _complete_reusable_record()
    blocked["status"] = "blocked_by_reranker_fit"
    candidates.append((blocked, "reusable_status_not_eligible"))

    mismatched = _complete_reusable_record()
    mismatched["analysis_input_fingerprint"] = "analysis::old"
    candidates.append((mismatched, "analysis_input_fingerprint_mismatch"))

    fingerprintless = _complete_reusable_record()
    fingerprintless["analysis_input_fingerprint"] = None
    candidates.append((fingerprintless, "analysis_input_fingerprint_mismatch"))

    contract_mismatch = _complete_reusable_record()
    contract_mismatch["analysis_input_components"] = {
        **contract_mismatch["analysis_input_components"],
        "contract_fingerprint": "contract::old",
    }
    candidates.append((contract_mismatch, "contract_fingerprint_changed"))

    job = _job()
    job["raw_job_fingerprint"] = "raw-job-1"
    for candidate, expected_reason in candidates:
        result = analyze_ranked_job(job, _profile(), _config(), reusable_record=candidate)
        assert result["analysis_reuse_status"] == "fresh_compute"
        assert result["reuse_decision"]["reason_code"] == expected_reason

    assert mock_bundle.call_count == len(candidates)
    assert mock_gap.call_count == len(candidates)


def test_cv_analysis_fingerprint_distinguishes_duplicate_url_by_raw_identity() -> None:
    job_a = _job()
    job_a["raw_job_fingerprint"] = "raw-job-1"
    job_b = dict(job_a)
    job_b["raw_job_fingerprint"] = "raw-job-2"

    fingerprint_a = build_cv_analysis_input_fingerprint(_profile(), job_a, _config())
    fingerprint_b = build_cv_analysis_input_fingerprint(_profile(), job_b, _config())

    assert fingerprint_a["fingerprint"] != fingerprint_b["fingerprint"]


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_uses_url_identity_when_raw_fingerprint_missing(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {
        "fingerprint": "analysis::url-fallback",
        "payload": {
            "profile": {"name": "Candidate"},
            "job": {"job_title": "Data Analyst"},
            "contract_fingerprint": "contract::1",
        },
    }
    mock_bundle.return_value = {"selected_evidence": []}
    mock_gap.return_value = {"matched": ["SQL"], "missing": []}

    result = analyze_ranked_job(_job(), _profile(), _config())

    assert result["raw_job_fingerprint"] == ""
    assert result["cv_analysis_trace"]["record_id"] == "url:https://example.com/job/1"
    assert result["cv_analysis_trace"]["scope_key"] == "url:https://example.com/job/1"


@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
@patch("fitcv.agentic_cv_analysis.resolve_ranked_job_fit")
def test_analyze_ranked_job_converts_reranker_resolution_failure_to_record(
    mock_resolve_fit,
    mock_fingerprint,
) -> None:
    mock_resolve_fit.side_effect = RuntimeError("reranker resolution failed")

    result = analyze_ranked_job(_job(), _profile(), _config())

    assert result["status"] == "analysis_failed"
    assert result["error"] == {"stage": "analysis", "message": "reranker resolution failed"}
    mock_fingerprint.assert_not_called()


@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_compatibility_label_does_not_change_semantics(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    mock_fingerprint.return_value = {
        "fingerprint": "analysis::parity",
        "payload": {
            "profile": {"name": "Candidate"},
            "job": {"job_title": "Data Analyst"},
            "contract_fingerprint": "contract::1",
        },
    }
    mock_bundle.return_value = {
        "selected_evidence": [{"evidence_id": "exp-1", "evidence_type": "experience_entry"}]
    }
    mock_gap.return_value = {"matched": ["SQL"], "missing": ["Python"]}
    builtin_config = _config()
    builtin_config["cv"] = {"agentic_late_stage": {"enabled": False}}
    compatibility_config = _config()
    compatibility_config["cv"] = {"agentic_late_stage": {"enabled": True}}

    builtin_result = analyze_ranked_job(_job(), _profile(), builtin_config)
    compatibility_result = analyze_ranked_job(_job(), _profile(), compatibility_config)

    assert builtin_result == compatibility_result

@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_ignores_contradictory_persisted_skip_label(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
) -> None:
    job = _job()
    job["baseline_fit_label"] = "skip"

    result = analyze_ranked_job(job, _profile(), _config())

    assert result["status"] == "ready_for_generation"
    mock_fingerprint.assert_called_once()
    mock_bundle.assert_called_once()
    mock_gap.assert_called_once()


@patch("fitcv.agentic_cv_analysis.resolve_ranked_job_fit", side_effect=["strong", "skip"])
@patch("fitcv.agentic_cv_analysis.compute_gap")
@patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle")
@patch("fitcv.agentic_cv_analysis.build_cv_analysis_input_fingerprint")
def test_analyze_ranked_job_emits_fresh_skipped_fit_gate_record(
    mock_fingerprint,
    mock_bundle,
    mock_gap,
    mock_resolve_fit,
) -> None:
    mock_fingerprint.return_value = {
        "fingerprint": "analysis::skip",
        "payload": {
            "profile": {"name": "Candidate"},
            "job": {"job_title": "Data Analyst"},
            "contract_fingerprint": "contract::1",
        },
    }
    mock_bundle.return_value = {"selected_evidence": []}
    mock_gap.return_value = {"matched": [], "missing": ["SQL", "Python"]}

    result = analyze_ranked_job(_job(), _profile(), _config())

    assert result["status"] == "skipped_fit_gate"
    assert result["analysis_reuse_status"] == "fresh_compute"
    assert result["outcome_reason"]["stage"] == "fit_gate"
    assert result["error"] is None
    assert mock_resolve_fit.call_count == 2
