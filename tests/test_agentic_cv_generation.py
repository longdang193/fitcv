from unittest.mock import Mock, call

import pytest

from fitcv.agentic_cv_generation import (
    _backfill_required_sections_from_profile,
    _empty_cv_generation_trace,
    _update_efficiency_summary,
    _run_repair_cycle,
)
from unittest.mock import Mock


def test_generation_trace_declares_owned_stage_metrics_and_unavailable_savings() -> None:
    trace = _empty_cv_generation_trace(template_path=None, trace_id="trace-test")
    stages = trace["efficiency_summary"]["stage_timings"]
    assert stages["queue_wait_ms"]["status"] == "unavailable"
    assert stages["queue_wait_ms"]["owner"] == "worker_boundary"
    assert stages["persistence_ms"]["denominator"] == "persisted_artifacts"
    assert trace["efficiency_summary"]["savings"]["tokens_avoided"]["status"] == "unavailable"


def test_generation_trace_measures_provider_latency_without_inventing_other_stages() -> None:
    trace = _empty_cv_generation_trace(template_path=None, trace_id="trace-test")
    trace["attempts"] = [{
        "llm_runtime_evidence": {"provenance": {"latency_ms": 17}},
    }]
    _update_efficiency_summary(
        trace,
        input_metrics={},
        started_at=0,
        status="accepted",
        review_question_count=0,
    )
    assert trace["efficiency_summary"]["stage_timings"]["provider_ms"]["value"] == 17
    assert trace["efficiency_summary"]["stage_timings"]["provider_ms"]["status"] == "measured"
    assert trace["efficiency_summary"]["stage_timings"]["render_ms"]["status"] == "unavailable"


def test_provider_retry_does_not_count_as_local_repair() -> None:
    trace = _empty_cv_generation_trace(template_path=None, trace_id="trace-provider-retry")
    trace["repair_summary"] = {
        "repair_attempted": True,
        "repair_kind": "provider_retry",
    }

    _update_efficiency_summary(
        trace,
        input_metrics={},
        started_at=0,
        status="accepted",
        review_question_count=0,
    )

    savings = trace["efficiency_summary"]["savings"]
    assert savings["local_repair_attempted"] is False
    assert savings["local_repair_succeeded"] is False


def test_quality_review_flags_run_an_explicit_adjustment_and_revalidate() -> None:
    initial_validation = {
        "valid": True,
        "missing_sections": [],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": ["Experience section appears shallow."],
    }
    adjusted_validation = {**initial_validation, "markdown_quality_review_flags": []}
    adjust_executor = Mock(return_value=(
        {"sections": {"experience": [{"bullets": ["Built pipelines.", "Improved reliability."]}]}},
        "# CV\n## Experience\n- Built pipelines.\n- Improved reliability.",
        adjusted_validation,
        {"provider": "adjust"},
    ))

    result_cv, result_markdown, result_validation, repair_attempt, provenance = _run_repair_cycle(
        structured_cv={"sections": {"experience": [{"bullets": ["Built pipelines."]}]}},
        markdown="# CV\n## Experience\n- Built pipelines.",
        validation=initial_validation,
        profile={},
        config={},
        analysis_grounding={},
        retry_executor=Mock(),
        runtime_provenance=None,
        adjust_executor=adjust_executor,
    )

    assert result_cv["sections"]["experience"][0]["bullets"][-1] == "Improved reliability."
    assert "Improved reliability." in result_markdown
    assert result_validation["valid"] is True
    assert repair_attempt["reason"] == "adjust_quality"
    assert repair_attempt["adjustment_attempted"] is True
    assert repair_attempt["adjustment_succeeded"] is True
    assert provenance == {"provider": "adjust"}
    adjust_executor.assert_called_once_with()

def test_adjustment_failure_retains_valid_create_output() -> None:
    validation = {
        "valid": True,
        "missing_sections": [],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": ["Experience section appears shallow."],
    }
    structured_cv = {"sections": {"experience": [{"bullets": ["Built pipelines."]}]}}
    adjust_executor = Mock(side_effect=RuntimeError("adjustment provider unavailable"))

    result_cv, result_markdown, result_validation, repair_attempt, provenance = _run_repair_cycle(
        structured_cv=structured_cv,
        markdown="# CV\n## Experience\n- Built pipelines.",
        validation=validation,
        profile={},
        config={},
        analysis_grounding={},
        retry_executor=Mock(),
        runtime_provenance={"provider": "create"},
        adjust_executor=adjust_executor,
    )

    assert result_cv == structured_cv
    assert result_markdown == "# CV\n## Experience\n- Built pipelines."
    assert result_validation == validation
    assert repair_attempt["adjustment_attempted"] is True
    assert repair_attempt["adjustment_succeeded"] is False
    assert repair_attempt["adjustment_failed"] is True
    assert repair_attempt["adjustment_error"] == "adjustment provider unavailable"
    assert provenance == {"provider": "create"}
    adjust_executor.assert_called_once_with()


def test_invalid_adjustment_retains_valid_create_output() -> None:
    validation = {
        "valid": True,
        "missing_sections": [],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": ["Experience section appears shallow."],
    }
    adjusted_validation = {**validation, "valid": False, "grounding_violations": ["unsupported claim"]}
    structured_cv = {"sections": {"experience": [{"bullets": ["Built pipelines."]}]}}
    adjust_executor = Mock(return_value=(
        {"sections": {"experience": [{"bullets": ["Unsupported claim."]}]}},
        "# CV\n## Experience\n- Unsupported claim.",
        adjusted_validation,
        {"provider": "adjust"},
    ))

    result_cv, result_markdown, result_validation, repair_attempt, provenance = _run_repair_cycle(
        structured_cv=structured_cv,
        markdown="# CV\n## Experience\n- Built pipelines.",
        validation=validation,
        profile={},
        config={},
        analysis_grounding={},
        retry_executor=Mock(),
        runtime_provenance={"provider": "create"},
        adjust_executor=adjust_executor,
    )

    assert result_cv == structured_cv
    assert result_markdown == "# CV\n## Experience\n- Built pipelines."
    assert result_validation == validation
    assert repair_attempt["adjustment_attempted"] is True
    assert repair_attempt["adjustment_succeeded"] is False
    assert repair_attempt["adjustment_failed"] is True
    assert repair_attempt["adjustment_error"] == "adjusted draft failed hard validation"
    assert provenance == {"provider": "create"}
    adjust_executor.assert_called_once_with()


def test_uncertain_validation_stops_for_review_without_retry() -> None:
    retry_executor = Mock()
    validation = {
        "valid": False,
        "missing_sections": [],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": ["ambiguous_section_attribution"],
    }

    _, _, final_validation, repair_attempt, _ = _run_repair_cycle(
        structured_cv=None,
        markdown="# CV",
        validation=validation,
        profile={},
        config={},
        analysis_grounding={},
        retry_executor=retry_executor,
        runtime_provenance=None,
    )

    assert final_validation["valid"] is False
    assert repair_attempt["failure_category"] == "uncertainty"
    assert repair_attempt["review_required"] is True
    retry_executor.assert_not_called()


def test_uncertainty_after_targeted_retry_stops_before_full_regeneration() -> None:
    initial_validation = {
        "valid": False,
        "missing_sections": ["experience"],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": [],
    }
    uncertain_validation = {
        **initial_validation,
        "missing_sections": [],
        "markdown_quality_review_flags": ["ambiguous_section_attribution"],
    }
    retry_executor = Mock(
        return_value=(None, "# retry", uncertain_validation, None)
    )

    _, _, final_validation, repair_attempt, _ = _run_repair_cycle(
        structured_cv=None,
        markdown="# CV",
        validation=initial_validation,
        profile={},
        config={},
        analysis_grounding={},
        retry_executor=retry_executor,
        runtime_provenance=None,
    )

    assert final_validation["valid"] is False
    assert repair_attempt["failure_category"] == "uncertainty"
    assert repair_attempt["review_required"] is True
    assert repair_attempt.get("full_regeneration_attempted") is not True
    retry_executor.assert_called_once_with(["experience"])


def test_uncertainty_after_full_regeneration_stops_for_review(monkeypatch) -> None:
    initial_validation = {
        "valid": False,
        "missing_sections": ["experience"],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": [],
    }
    uncertain_validation = {
        **initial_validation,
        "missing_sections": [],
        "markdown_quality_review_flags": ["ambiguous_section_attribution"],
    }
    retry_executor = Mock(
        side_effect=[
            (None, "# targeted", initial_validation, None),
            (None, "# full", uncertain_validation, None),
        ]
    )
    monkeypatch.setattr(
        "fitcv.agentic_cv_generation._run_generation_validations",
        lambda *args, **kwargs: uncertain_validation,
    )

    _, _, final_validation, repair_attempt, _ = _run_repair_cycle(
        structured_cv=None,
        markdown="# CV",
        validation=initial_validation,
        profile={},
        config={},
        analysis_grounding={},
        retry_executor=retry_executor,
        runtime_provenance=None,
    )

    assert final_validation["valid"] is False
    assert repair_attempt["failure_category"] == "deterministic"
    assert repair_attempt.get("review_required") is not True
    assert repair_attempt["full_regeneration_attempted"] is True



def test_full_regeneration_keeps_previous_artifact_when_final_validation_fails(monkeypatch) -> None:
    initial_validation = {
        "valid": False,
        "missing_sections": ["experience"],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": [],
    }
    regenerated_validation = {**initial_validation, "valid": True, "missing_sections": []}
    final_validation = {**initial_validation, "grounding_violations": ["unsupported_claim"]}
    monkeypatch.setattr(
        "fitcv.agentic_cv_generation._run_generation_validations",
        lambda *args, **kwargs: final_validation,
    )
    previous_cv = None
    regenerated_cv = None
    retry_executor = Mock(
        side_effect=[
            (None, "# targeted", initial_validation, None),
            (regenerated_cv, "# regenerated", regenerated_validation, {"provider": "new"}),
        ]
    )

    result_cv, result_markdown, result_validation, repair_attempt, provenance = _run_repair_cycle(
        structured_cv=previous_cv,
        markdown="# previous",
        validation=initial_validation,
        profile={},
        config={},
        analysis_grounding={},
        retry_executor=retry_executor,
        runtime_provenance={"provider": "old"},
        repair_arm="provider_first",
    )

    assert result_cv is previous_cv
    assert result_markdown == "# targeted"
    assert result_validation is initial_validation
    assert repair_attempt["full_regeneration_succeeded"] is False
    assert provenance == {"provider": "old"}


def test_failed_local_repair_is_preserved_when_provider_retry_succeeds(monkeypatch) -> None:
    validation = {
        "valid": False,
        "missing_sections": ["experience"],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
    }
    structured_cv = {
        "schema_version": "cv_doc_v1",
        "preset": "europass",
        "locale": "en",
        "job_url": "https://example.com/job",
        "fit_classification": "strong",
        "target_role": "Data Engineer",
        "sections": {
            "header": {"name": "Jane Doe"},
            "summary": {"text": "Summary"},
            "experience": [],
            "projects": [],
            "education": [],
            "skills": {"groups": []},
            "certifications": [],
            "publications": [],
            "languages": [],
        },
    }
    monkeypatch.setattr(
        "fitcv.agentic_cv_generation._backfill_required_sections_from_profile",
        lambda **kwargs: (structured_cv, ["experience"]),
    )
    validation_results = iter(
        [
            {**validation, "valid": False},
            {**validation, "valid": True, "missing_sections": []},
        ]
    )
    monkeypatch.setattr(
        "fitcv.agentic_cv_generation._run_generation_validations",
        lambda *args, **kwargs: next(validation_results),
    )

    _, _, final_validation, repair_attempt, _ = _run_repair_cycle(
        structured_cv=structured_cv,
        markdown="# CV",
        validation=validation,
        profile={"experiences": [{"company": "ACME"}]},
        config={},
        analysis_grounding={},
        retry_executor=Mock(return_value=(structured_cv, "# retry", validation, {"provider": "retry"})),
        runtime_provenance=None,
        repair_arm="local_first",
    )

    assert final_validation["valid"] is True
    assert repair_attempt["reason"] == "provider_retry"
    assert repair_attempt["local_repair_attempted"] is True
    assert repair_attempt["local_repair_failed"] is True
    assert repair_attempt["provider_retry_attempted"] is True
    assert repair_attempt["provider_retry_succeeded"] is True


def test_local_backfill_does_not_include_unselected_generated_nested_claims() -> None:
    for section, profile_key, entry, selected_id, expected_bullets in (
        (
            "experience",
            "experiences",
            {
                "id": "exp_shared",
                "role": "Data Analyst",
                "company": "ACME",
                "evidence": [
                    {"id": "ev_exp_shared_selected", "text": "Built SQL pipelines"},
                    {"id": "ev_exp_shared_other", "text": "Processed 999 million records"},
                ],
            },
            "ev_exp_shared_selected",
            ["Built SQL pipelines"],
        ),
        (
            "projects",
            "projects",
            {
                "id": "project_shared",
                "name": "Analytics Platform",
                "evidence": [
                    {"id": "ev_project_shared_selected", "text": "Built SQL pipelines"},
                    {"id": "ev_project_shared_other", "text": "Processed 999 million records"},
                ],
            },
            "ev_project_shared_selected",
            ["Built SQL pipelines"],
        ),
    ):
        repaired, repaired_keys = _backfill_required_sections_from_profile(
            structured_cv={"sections": {section: []}},
            profile={profile_key: [entry]},
            missing_sections=[section],
            selected_evidence_ids=[selected_id],
        )

        assert repaired_keys == [section]
        assert repaired["sections"][section][0]["bullets"] == expected_bullets


def test_absent_selection_preserves_legacy_profile_backfill() -> None:
    repaired, repaired_keys = _backfill_required_sections_from_profile(
        structured_cv={"sections": {"experience": []}},
        profile={
            "experiences": [
                {"company": "ACME", "bullets": ["Built pipelines"]},
            ]
        },
        missing_sections=["experience"],
    )

    assert repaired_keys == ["experience"]
    assert repaired["sections"]["experience"][0]["company"] == "ACME"


def test_explicit_empty_selection_disables_profile_backfill_and_generic_prose() -> None:
    repaired, repaired_keys = _backfill_required_sections_from_profile(
        structured_cv={"sections": {"experience": [], "skills": {"groups": []}}},
        profile={
            "experiences": [{"company": "ACME", "bullets": ["Built pipelines"]}],
            "skills": ["Python"],
        },
        missing_sections=["experience", "skills"],
        selected_evidence_ids=[],
        selection_present=True,
    )

    assert repaired_keys == []
    assert repaired["sections"]["experience"] == []
    assert repaired["sections"]["skills"] == {"groups": []}
    assert "Delivered cross-functional work aligned with business goals." not in str(repaired)


def test_explicit_empty_selection_disables_plain_string_language_backfill() -> None:
    repaired, repaired_keys = _backfill_required_sections_from_profile(
        structured_cv={"sections": {"languages": []}},
        profile={"languages": ["English", "German"]},
        missing_sections=["languages"],
        selected_evidence_ids=[],
        selection_present=True,
    )

    assert repaired_keys == []
    assert repaired["sections"]["languages"] == []


def test_local_backfill_filters_selected_education_before_limit() -> None:
    profile = {
        "education": [
            {"id": "edu-1", "institution": "Other 1", "evidence": [{"id": "ev-1"}]},
            {"id": "edu-2", "institution": "Other 2", "evidence": [{"id": "ev-2"}]},
            {"id": "edu-3", "institution": "ACME University", "evidence": [{"id": "ev-3"}]},
        ]
    }

    repaired, repaired_keys = _backfill_required_sections_from_profile(
        structured_cv={"sections": {"education": []}},
        profile=profile,
        missing_sections=["education"],
        selected_evidence_ids=["ev-3"],
    )

    assert repaired_keys == ["education"]
    assert repaired["sections"]["education"][0]["institution"] == "ACME University"


def test_local_backfill_filters_selected_languages_before_limit() -> None:
    languages = [
        {"id": f"lang-{index}", "name": f"Other {index}", "evidence": [{"id": f"ev-lang-{index}"}]}
        for index in range(1, 7)
    ]
    languages[-1] = {
        "id": "lang-6",
        "name": "German",
        "evidence": [{"id": "ev-lang-6"}],
    }

    repaired, repaired_keys = _backfill_required_sections_from_profile(
        structured_cv={"sections": {"languages": []}},
        profile={"languages": languages},
        missing_sections=["languages"],
        selected_evidence_ids=["ev-lang-6"],
    )

    assert repaired_keys == ["languages"]
    assert repaired["sections"]["languages"] == [{"name": "German", "level": None}]


def test_language_backfill_uses_canonical_proficiency_normalizer() -> None:
    repaired, repaired_keys = _backfill_required_sections_from_profile(
        structured_cv={"sections": {"languages": []}},
        profile={"languages": [
            {"id": "lang-1", "name": "English", "proficiency": "Fluent"},
            {"id": "lang-2", "name": "German", "read": "Intermediate", "write": "Intermediate", "speak": "Intermediate"},
            {"id": "lang-3", "name": "Vietnamese", "native": True},
            {"id": "lang-4", "name": "French"},
        ]},
        missing_sections=["languages"],
    )

    assert repaired_keys == ["languages"]
    assert repaired["sections"]["languages"] == [
        {"name": "English", "level": "Fluent"},
        {"name": "German", "level": "Intermediate"},
        {"name": "Vietnamese", "level": "Native"},
        {"name": "French", "level": None},
    ]

def test_plain_string_skill_requires_selected_projected_evidence() -> None:
    repaired, repaired_keys = _backfill_required_sections_from_profile(
        structured_cv={"sections": {"skills": {"groups": []}}},
        profile={
            "skills": ["Python", "JavaScript"],
            "_projected_evidence_pool": [
                {"evidence_id": "ev_python", "skills": ["Python"]},
                {"evidence_id": "ev_javascript", "skills": ["JavaScript"]},
            ],
        },
        missing_sections=["skills"],
        selected_evidence_ids=["ev_python"],
        selection_present=True,
    )

    assert repaired_keys == ["skills"]
    assert repaired["sections"]["skills"]["groups"][0]["items"] == ["Python"]


@pytest.mark.parametrize(
    ("section", "profile_key", "entries", "selected_id", "expected_name"),
    [
        (
            "experience",
            "experiences",
            [
                {"id": "exp_1", "company": "OTHER-1", "bullets": ["Other work 1"]},
                {"id": "exp_2", "company": "OTHER-2", "bullets": ["Other work 2"]},
                {"id": "exp_3", "company": "OTHER-3", "bullets": ["Other work 3"]},
                {"id": "exp_4", "company": "ACME", "bullets": ["Built SQL pipelines"]},
            ],
            "ev_exp_4_selected",
            "ACME",
        ),
        (
            "projects",
            "projects",
            [
                {"id": "project_1", "name": "OTHER-1", "highlights": ["Other work 1"]},
                {"id": "project_2", "name": "OTHER-2", "highlights": ["Other work 2"]},
                {"id": "project_3", "name": "OTHER-3", "highlights": ["Other work 3"]},
                {"id": "project_4", "name": "ACME", "highlights": ["Built SQL pipelines"]},
            ],
            "ev_project_4_selected",
            "ACME",
        ),
    ],
)
def test_local_backfill_filters_selected_entries_before_limit(
    section, profile_key, entries, selected_id, expected_name
) -> None:
    repaired, repaired_keys = _backfill_required_sections_from_profile(
        structured_cv={"sections": {section: []}},
        profile={profile_key: entries},
        missing_sections=[section],
        selected_evidence_ids=[selected_id],
    )

    assert repaired_keys == [section]
    assert len(repaired["sections"][section]) == 1
    field = "company" if section == "experience" else "name"
    assert repaired["sections"][section][0][field] == expected_name


def test_missing_mandatory_section_uses_local_backfill_before_provider_retry(monkeypatch) -> None:
    validation = {
        "valid": False,
        "missing_sections": ["experience"],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
    }
    monkeypatch.setattr(
        "fitcv.agentic_cv_generation._run_generation_validations",
        lambda *args, **kwargs: {**validation, "valid": True, "missing_sections": []},
    )
    retry_executor = Mock()
    structured_cv = {
        "schema_version": "cv_doc_v1",
        "preset": "europass",
        "locale": "en",
        "job_url": "https://example.com/job",
        "fit_classification": "strong",
        "target_role": "Data Engineer",
        "sections": {
            "header": {"name": "Jane Doe"},
            "summary": {"text": "Summary"},
            "experience": [],
            "projects": [],
            "education": [],
            "skills": {"groups": []},
            "certifications": [],
            "publications": [],
            "languages": [],
        },
    }
    profile = {
        "name": "Jane Doe",
        "experiences": [{"role": "Data Engineer", "company": "ACME", "bullets": ["Built pipelines"]}],
    }

    repaired_cv, _, repaired_validation, repair_attempt, _ = _run_repair_cycle(
        structured_cv=structured_cv,
        markdown="# CV",
        validation=validation,
        profile=profile,
        config={},
        analysis_grounding={},
        retry_executor=retry_executor,
        runtime_provenance=None,
        repair_arm="local_first",
    )

    retry_executor.assert_not_called()
    assert repaired_validation["valid"] is True
    assert repair_attempt["missing_sections"] == ["experience"]
    assert repair_attempt["reason"] == "deterministic_section_backfill"
    assert repaired_cv["sections"]["experience"][0]["company"] == "ACME"


def test_missing_mandatory_section_default_preserves_committed_local_backfill(monkeypatch) -> None:
    validation = {
        "valid": False,
        "missing_sections": ["experience"],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
    }
    monkeypatch.setattr(
        "fitcv.agentic_cv_generation._run_generation_validations",
        lambda *args, **kwargs: {**validation, "valid": True, "missing_sections": []},
    )
    retry_executor = Mock()
    structured_cv = {
        "schema_version": "cv_doc_v1",
        "preset": "europass",
        "locale": "en",
        "job_url": "https://example.com/job",
        "fit_classification": "strong",
        "target_role": "Data Engineer",
        "sections": {
            "header": {"name": "Jane Doe"},
            "summary": {"text": "Summary"},
            "experience": [],
            "projects": [],
            "education": [],
            "skills": {"groups": []},
            "certifications": [],
            "publications": [],
            "languages": [],
        },
    }
    profile = {
        "name": "Jane Doe",
        "experiences": [{"role": "Data Engineer", "company": "ACME", "bullets": ["Built pipelines"]}],
    }

    repaired_cv, _, repaired_validation, repair_attempt, _ = _run_repair_cycle(
        structured_cv=structured_cv,
        markdown="# CV",
        validation=validation,
        profile=profile,
        config={},
        analysis_grounding={},
        retry_executor=retry_executor,
        runtime_provenance=None,
    )

    retry_executor.assert_not_called()
    assert repaired_validation["valid"] is True
    assert repair_attempt["reason"] == "deterministic_section_backfill"
    assert repaired_cv["sections"]["experience"][0]["company"] == "ACME"


def test_local_backfill_uses_only_selected_experience_evidence(monkeypatch) -> None:
    validation = {
        "valid": False,
        "missing_sections": ["experience"],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
    }

    def validate(*args, **kwargs):
        structured_cv = kwargs["structured_cv"]
        companies = {
            item.get("company")
            for item in structured_cv["sections"]["experience"]
        }
        if "Long Hung ITS" in companies:
            return {
                **validation,
                "grounding_violations": ["unsupported employer"],
            }
        return {**validation, "valid": True, "missing_sections": []}

    monkeypatch.setattr(
        "fitcv.agentic_cv_generation._run_generation_validations",
        validate,
    )
    retry_executor = Mock(
        return_value=(
            None,
            "# retry",
            {**validation, "grounding_violations": ["unsupported employer"]},
            None,
        )
    )
    structured_cv = {
        "schema_version": "cv_doc_v1",
        "preset": "europass",
        "locale": "en",
        "job_url": "https://example.com/job",
        "fit_classification": "strong",
        "target_role": "Data Analyst",
        "sections": {
            "header": {"name": "Jane Doe"},
            "summary": {"text": "Summary"},
            "experience": [],
            "projects": [],
            "education": [],
            "skills": {"groups": []},
            "certifications": [],
            "publications": [],
            "languages": [],
        }
    }
    profile = {
        "experiences": [
            {
                "id": "exp_kokuyo_vn_2021_2023",
                "role": "R&D Staff",
                "company": "KOKUYO Vietnam Trading",
                "bullets": ["Improved NPD process"],
            },
            {
                "id": "exp_longhung_pushmax_2019_2021",
                "role": "Brand Marketing Executive",
                "company": "Long Hung ITS",
                "bullets": ["Managed campaigns"],
            },
        ]
    }

    repaired_cv, _, repaired_validation, repair_attempt, _ = _run_repair_cycle(
        structured_cv=structured_cv,
        markdown="# CV",
        validation=validation,
        profile=profile,
        config={},
        analysis_grounding={
            "evidence_selection_summary": {
                "selected_evidence_ids": [
                    "ev_exp_kokuyo_vn_2021_2023_evidence"
                ]
            }
        },
        retry_executor=retry_executor,
        runtime_provenance=None,
        repair_arm="local_first",
    )

    retry_executor.assert_not_called()
    assert repaired_validation["valid"] is True
    assert repair_attempt["reason"] == "deterministic_section_backfill"
    assert [
        item["company"] for item in repaired_cv["sections"]["experience"]
    ] == ["KOKUYO Vietnam Trading"]


def test_local_backfill_uses_selected_nested_evidence_claims(monkeypatch) -> None:
    validation = {
        "valid": False,
        "missing_sections": ["experience"],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
    }

    def validate(*args, **kwargs):
        bullets = kwargs["structured_cv"]["sections"]["experience"][0]["bullets"]
        if bullets == ["Built SQL pipelines"]:
            return {**validation, "valid": True, "missing_sections": []}
        return {**validation, "grounding_violations": ["unselected claim"]}

    monkeypatch.setattr(
        "fitcv.agentic_cv_generation._run_generation_validations",
        validate,
    )
    structured_cv = {
        "schema_version": "cv_doc_v1",
        "preset": "europass",
        "locale": "en",
        "job_url": "https://example.com/job",
        "fit_classification": "strong",
        "target_role": "Data Analyst",
        "sections": {
            "header": {"name": "Jane Doe"},
            "summary": {"text": "Summary"},
            "experience": [],
            "projects": [],
            "education": [],
            "skills": {"groups": []},
            "certifications": [],
            "publications": [],
            "languages": [],
        },
    }
    retry_executor = Mock(
        return_value=(structured_cv, "# retry", validation, None)
    )

    repaired_cv, _, repaired_validation, repair_attempt, _ = _run_repair_cycle(
        structured_cv=structured_cv,
        markdown="# CV",
        validation=validation,
        profile={
            "experiences": [
                {
                    "id": "exp_shared",
                    "role": "Data Analyst",
                    "company": "ACME",
                    "evidence": [
                        {"id": "ev-independent-acme", "text": "Built SQL pipelines"},
                        {"id": "ev-independent-other", "text": "Processed 999 million records"},
                    ],
                }
            ]
        },
        config={},
        analysis_grounding={
            "evidence_selection_summary": {
                "selected_evidence_ids": ["ev-independent-acme"]
            }
        },
        retry_executor=retry_executor,
        runtime_provenance=None,
        repair_arm="local_first",
    )

    retry_executor.assert_not_called()
    assert repaired_validation["valid"] is True
    assert repair_attempt["reason"] == "deterministic_section_backfill"
    assert repaired_cv["sections"]["experience"][0]["bullets"] == [
        "Built SQL pipelines"
    ]


def test_retry_fallback_preserves_selected_evidence_scope(monkeypatch) -> None:
    validation = {
        "valid": False,
        "missing_sections": ["experience"],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
    }
    monkeypatch.setattr(
        "fitcv.agentic_cv_generation._run_generation_validations",
        lambda *args, **kwargs: {**validation, "grounding_violations": ["retry failed"]},
    )
    structured_cv = {
        "schema_version": "cv_doc_v1",
        "preset": "europass",
        "locale": "en",
        "job_url": "https://example.com/job",
        "fit_classification": "strong",
        "target_role": "Data Analyst",
        "sections": {
            "header": {"name": "Jane Doe"},
            "summary": {"text": "Summary"},
            "experience": [],
            "projects": [],
            "education": [],
            "skills": {"groups": []},
            "certifications": [],
            "publications": [],
            "languages": [],
        },
    }
    retry_executor = Mock(return_value=(structured_cv, "# retry", validation, None))

    repaired_cv, _, _, repair_attempt, _ = _run_repair_cycle(
        structured_cv=structured_cv,
        markdown="# CV",
        validation=validation,
        profile={
            "experiences": [
                {
                    "id": "exp_acme",
                    "role": "Data Analyst",
                    "company": "ACME",
                    "bullets": ["Built SQL pipelines"],
                },
                {
                    "id": "exp_other",
                    "role": "Data Analyst",
                    "company": "OTHER",
                    "bullets": ["Processed 999 million records"],
                },
            ]
        },
        config={},
        analysis_grounding={
            "evidence_selection_summary": {
                "selected_evidence_ids": ["ev_exp_acme_selected"]
            }
        },
        retry_executor=retry_executor,
        runtime_provenance=None,
        repair_arm="local_first",
    )

    assert retry_executor.call_args_list == [call(["experience"]), call([])]
    assert repair_attempt["targeted_generation_attempted"] is True
    assert repair_attempt["full_regeneration_attempted"] is True
    assert [
        item["company"] for item in repaired_cv["sections"]["experience"]
    ] == ["ACME"]



def test_build_cv_content_plan_enforces_budgets_on_zero_claims_and_distinguishes_audit_ids() -> None:
    from fitcv.agentic_cv_generation import build_cv_content_plan

    profile = {
        "name": "Test Candidate",
        "experiences": [
            {"id": f"exp-{i}", "role": f"Role {i}", "company": f"Co {i}", "bullets": [f"Did SQL work {i}.{j}" for j in range(6)]}
            for i in range(4)
        ],
        "projects": [
            {"id": f"proj-{i}", "name": f"Project {i}", "highlights": [f"Highlight {i}.{j}" for j in range(5)]}
            for i in range(5)
        ],
        "certifications": [
            {"id": f"cert-{i}", "name": f"Cert {i}", "issuer": "Org", "year": "2025"}
            for i in range(5)
        ],
        "skills": [{"name": f"skill-{i}", "category": "programming"} for i in range(30)],
        "languages": [{"id": "lang-1", "name": "English", "level": "Fluent"}],
    }
    plan = build_cv_content_plan(
        job={"title": "Analytics Engineer", "required_skills": ["SQL"]},
        analysis_record={
            "evidence_payload": [
                {"evidence_id": "raw-ev-1", "text": "Unverified evidence 1"},
                {"evidence_id": "raw-ev-2", "text": "Unverified evidence 2"},
            ],
            "requirement_coverage": [],
            "gap_summary": {"missing_skills": []},
            "ranking_cv_handoff": {"handoff_fingerprint": "handoff-1"},
        },
        profile=profile,
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
    )

    selected = plan["records_selected_for_render"]
    assert len(selected["experience"]) == 2
    assert len(selected["projects"]) == 2
    assert len(selected["certifications"]) == 3
    assert len(selected["skills"]) == 10
    assert len(selected["languages"]) == 1
    assert sum(rec["_bullet_budget"] for rec in selected["experience"]) == 10
    assert sum(rec["_bullet_budget"] for rec in selected["projects"]) == 6
    audit = plan["audit_metadata"]
    assert audit["selected_evidence_ids"] == ["raw-ev-1", "raw-ev-2"]
    assert audit["approved_evidence_ids"] == []
    assert "experience" in audit["selected_record_ids"]


def test_build_cv_content_plan_keeps_sparse_project_profiles_sparse() -> None:
    from fitcv.agentic_cv_generation import build_cv_content_plan

    profile = {
        "name": "Sparse Candidate",
        "projects": [{"id": "proj-only", "name": "Only Project", "highlights": ["Built a useful tool."]}],
    }
    plan = build_cv_content_plan(
        job={"title": "Analyst", "required_skills": ["Python"]},
        analysis_record={
            "evidence_payload": [],
            "requirement_coverage": [],
            "gap_summary": {"missing_skills": []},
            "ranking_cv_handoff": {"handoff_fingerprint": "sparse-projects"},
        },
        profile=profile,
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
    )

    selected = plan["records_selected_for_render"]["projects"]
    assert [item["id"] for item in selected] == ["proj-only"]
    assert "Only Project" in str(selected)
    assert "Project 2" not in str(selected)

def test_project_selection_uses_two_default_and_third_only_for_distinct_claims() -> None:
    from fitcv.agentic_cv_generation import _select_records_for_claims

    records = [{"id": f"p{i}", "name": f"Project {i}"} for i in range(3)]
    select = lambda claims: _select_records_for_claims(
        records,
        claims,
        max_records=3 if claims else 2,
        min_backfill_records=2,
        jd_tokens=set(),
    )
    assert len(select([])) == 2
    one_claim = [{"claim_id": "c1", "canonical_source_id": "p0", "score": 1}]
    assert [row["id"] for row in select(one_claim)] == ["p0", "p1"]
    three_claims = [
        {"claim_id": f"c{i}", "canonical_source_id": f"p{i}", "score": 1}
        for i in range(3)
    ]
    assert [row["id"] for row in select(three_claims)] == ["p0", "p1", "p2"]

def test_diagnose_and_stale_content_plan_rebuilds_under_current_policy() -> None:
    from fitcv.agentic_cv_generation import diagnose_cv_generation_path

    profile = {
        "name": "Alex Example",
        "experiences": [{"id": "exp-1", "role": "Analyst", "company": "Co", "bullets": ["Built reports."]}],
        "projects": [
            {"id": f"proj-{i}", "name": f"Project {i}", "bullets": [f"Built {i}."]}
            for i in range(6)
        ],
        "skills": [{"name": f"Skill {i}"} for i in range(25)],
        "languages": [{"id": "l1", "name": "English", "proficiency": "Fluent"}],
    }
    stale_plan = {
        "schema_version": "cv_content_plan_v1",
        "records_selected_for_render": {
            "experience": profile["experiences"],
            "projects": profile["projects"],
            "skills": profile["skills"],
            "languages": profile["languages"],
        },
    }
    analysis_record = {
        "job_id": "job-1",
        "job_snapshot": {"title": "Analyst", "description": "Python SQL"},
        "content_plan": stale_plan,
        "approved_claims": [],
    }
    config = {"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}}
    diag = diagnose_cv_generation_path(analysis_record, profile, config)
    assert diag["content_plan_source"] == "rebuilt"
    assert diag["content_plan_counts"]["projects"] == 2
    assert diag["content_plan_counts"]["skills"] == 10
    assert diag["content_plan_counts"]["languages"] == 1

def test_experience_selection_backfills_relevant_canonical_records_only() -> None:
    from fitcv.agentic_cv_generation import _select_records_for_claims

    records = [
        {"id": "matched", "role": "Analyst", "bullets": ["Built SQL reporting."]},
        {"id": "relevant", "role": "Engineer", "bullets": ["Automated Python data checks."]},
        {"id": "irrelevant", "role": "Photographer", "bullets": ["Captured studio portraits."], "priority": 1000},
        {"id": "irrelevant-2", "role": "Writer", "bullets": ["Edited travel essays."], "priority": 900},
    ]
    selected = _select_records_for_claims(
        records,
        [{"claim_id": "claim-1", "canonical_source_id": "matched", "score": 1}],
        max_records=3,
        min_backfill_records=3,
        jd_tokens={"sql", "python", "data"},
    )

    assert [row["id"] for row in selected] == ["matched", "relevant"]
