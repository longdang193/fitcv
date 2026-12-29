"""Tests for fitcv.ai_score — all pure unit tests (no cloud calls)."""

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import fitcv.ai_score as ai_score_module
from fitcv.ai_score import (
    RankingInputBudgetExceeded,
    RankingInputIncomplete,
    build_ai_score_contract_fingerprint,
    build_ranking_input_diagnostics,
    build_ranking_job_input,
    build_ranking_request,
    build_scoring_prompt,
    parse_score_response,
    run_ai_scoring,
)


# ── helpers ───────────────────────────────────────────────────────────────────

_VALID_RESPONSE = json.dumps({
    "ai_score": 0.85,
    "fit_label": "strong",
    "score_reasoning": "Candidate has SQL, Python, and BigQuery experience matching JD.",
    "matched_strengths": ["SQL", "Python", "BigQuery"],
    "key_risks": [],
})


def test_ranking_ai_prompt_v2_requests_score_without_fit_label() -> None:
    prompt = build_scoring_prompt(
        jd_summary="DE role",
        candidate_summary="candidate",
        top_evidence=[],
    )

    assert '"ai_score"' in prompt
    assert "fit_label" not in prompt
    assert "strong_threshold" not in prompt
    assert "stretch_threshold" not in prompt


def test_parse_score_response_keeps_legacy_label_diagnostic_only() -> None:
    result = parse_score_response(_VALID_RESPONSE)

    assert "fit_label" not in result
    assert result["legacy_model_fit_label"] == "strong"


def test_ai_score_contract_fingerprint_excludes_fit_thresholds() -> None:
    base = {
        "ai_score_model": "cx/test-model",
        "prompts": {"ranking": {"ai_score": {"prompt_id": "ranking.ai_score.v2"}}},
    }
    first = build_ai_score_contract_fingerprint(
        {**base, "fit_label_thresholds": {"strong": 0.7, "stretch": 0.4}}
    )
    second = build_ai_score_contract_fingerprint(
        {**base, "fit_label_thresholds": {"strong": 0.9, "stretch": 0.8}}
    )

    assert first == second
    assert "strong_threshold" not in first["payload"]
    assert "stretch_threshold" not in first["payload"]


# ── build_scoring_prompt ──────────────────────────────────────────────────────

def test_build_scoring_prompt_includes_jd_summary() -> None:
    prompt = build_scoring_prompt(
        jd_summary="Data Engineer role requiring SQL, Python",
        candidate_summary="3 years experience in SQL, Python, BigQuery",
        top_evidence=["Built GA4 pipeline reducing latency 40%"],
    )
    assert "Data Engineer" in prompt
    assert "SQL" in prompt


def test_build_scoring_prompt_includes_candidate_summary() -> None:
    prompt = build_scoring_prompt(
        jd_summary="DE role",
        candidate_summary="3 years experience in SQL, Python, BigQuery",
        top_evidence=[],
    )
    assert "BigQuery" in prompt or "3 years" in prompt


def test_build_scoring_prompt_includes_score_in_rubric() -> None:
    prompt = build_scoring_prompt(
        jd_summary="DE role",
        candidate_summary="candidate",
        top_evidence=[],
    )
    assert "score" in prompt.lower()


def test_build_scoring_prompt_includes_rubric_range() -> None:
    """Rubric range 0.0-1.0 must appear in prompt."""
    prompt = build_scoring_prompt(
        jd_summary="DE role",
        candidate_summary="candidate",
        top_evidence=[],
    )
    assert "0.0" in prompt or "1.0" in prompt


def test_build_scoring_prompt_excludes_fit_labels() -> None:
    prompt = build_scoring_prompt(
        jd_summary="DE role",
        candidate_summary="candidate",
        top_evidence=[],
    )
    assert "fit_label" not in prompt


def test_build_scoring_prompt_includes_top_evidence() -> None:
    prompt = build_scoring_prompt(
        jd_summary="DE role",
        candidate_summary="candidate",
        top_evidence=["Built GA4 pipeline reducing latency 40%"],
    )
    assert "GA4" in prompt


def test_build_scoring_prompt_contains_required_skills_in_rubric() -> None:
    prompt = build_scoring_prompt(
        jd_summary="DE role",
        candidate_summary="mid-level engineer",
        top_evidence=[],
    )
    assert "required-skill" in prompt.lower()


def test_build_scoring_prompt_makes_preferences_secondary() -> None:
    prompt = build_scoring_prompt(
        jd_summary="Analytics role",
        candidate_summary="candidate",
        top_evidence=[],
    )
    assert "secondary" in prompt.lower()
    assert "preferences" in prompt.lower()


def test_build_scoring_prompt_contains_seniority_in_rubric() -> None:
    prompt = build_scoring_prompt(
        jd_summary="DE role",
        candidate_summary="mid-level engineer",
        top_evidence=[],
    )
    assert "seniority" in prompt.lower()


def test_build_scoring_prompt_specifies_json_output() -> None:
    """Prompt must tell model to return JSON only, no prose."""
    prompt = build_scoring_prompt(
        jd_summary="DE role",
        candidate_summary="candidate",
        top_evidence=[],
    )
    assert "json" in prompt.lower()


def test_build_scoring_prompt_ignores_ranking_threshold_config() -> None:
    prompt = build_scoring_prompt(
        jd_summary="DE role",
        candidate_summary="candidate",
        top_evidence=[],
        config={"fit_label_thresholds": {"strong": 0.8, "stretch": 0.55}},
    )
    assert "0.8" not in prompt
    assert "0.55" not in prompt


def test_build_scoring_prompt_empty_evidence_does_not_crash() -> None:
    prompt = build_scoring_prompt(
        jd_summary="DE role",
        candidate_summary="candidate",
        top_evidence=[],
    )
    assert isinstance(prompt, str)
    assert len(prompt) > 0


# ── parse_score_response ──────────────────────────────────────────────────────

def test_parse_score_response_valid_json() -> None:
    result = parse_score_response(_VALID_RESPONSE)
    assert result["ai_score"] == 0.85
    assert result["legacy_model_fit_label"] == "strong"
    assert result["matched_strengths"] == ["SQL", "Python", "BigQuery"]
    assert isinstance(result["key_risks"], list)


def test_parse_score_response_returns_all_required_keys() -> None:
    result = parse_score_response(_VALID_RESPONSE)
    assert {
        "ai_score",
        "legacy_model_fit_label",
        "score_reasoning",
        "matched_strengths",
        "key_risks",
    } <= set(result.keys())


def test_parse_score_response_score_clamped_below_upper_bound() -> None:
    raw = json.dumps({
        "ai_score": 1.5, "fit_label": "strong",
        "score_reasoning": "", "matched_strengths": [], "key_risks": [],
    })
    result = parse_score_response(raw)
    assert result["ai_score"] is None
    assert result["score_status"] == "invalid"
    assert result["failure_code"] == "invalid_ai_score"


def test_parse_score_response_score_clamped_above_lower_bound() -> None:
    raw = json.dumps({
        "ai_score": -0.5, "fit_label": "skip",
        "score_reasoning": "", "matched_strengths": [], "key_risks": [],
    })
    result = parse_score_response(raw)
    assert result["ai_score"] is None
    assert result["score_status"] == "invalid"
    assert result["failure_code"] == "invalid_ai_score"


def test_parse_score_response_bad_fit_label_dropped() -> None:
    raw = json.dumps({
        "ai_score": 0.3, "fit_label": "maybe",
        "score_reasoning": "", "matched_strengths": [], "key_risks": [],
    })
    result = parse_score_response(raw)
    assert result["legacy_model_fit_label"] is None


def test_parse_score_response_malformed_json_is_unscored() -> None:
    result = parse_score_response("not json at all")
    assert result["ai_score"] is None
    assert result["score_status"] == "invalid"
    assert result["failure_code"] == "malformed_json"
    assert result["legacy_model_fit_label"] is None
    assert result["score_reasoning"] == "Scoring response parse failure: malformed_json"
    assert result["parser_status"] == "malformed_json"
    assert result["matched_strengths"] == []
    assert result["key_risks"] == []


def test_parse_score_response_markdown_fenced_json() -> None:
    """Model sometimes wraps response in ```json ... ``` fences."""
    raw = '```json\n{"ai_score": 0.75, "fit_label": "strong", "score_reasoning": "good", "matched_strengths": [], "key_risks": []}\n```'
    result = parse_score_response(raw)
    assert result["ai_score"] == 0.75
    assert result["legacy_model_fit_label"] == "strong"


def test_parse_score_response_does_not_derive_fit_label() -> None:
    raw = json.dumps({
        "ai_score": 0.8,
        "score_reasoning": "good match",
        "matched_strengths": ["SQL"],
        "key_risks": [],
    })
    result = parse_score_response(raw)
    assert result["legacy_model_fit_label"] is None

def test_parse_score_response_keeps_score_when_explanatory_metadata_is_missing() -> None:
    result = parse_score_response(json.dumps({"ai_score": 0.8}))

    assert result["ai_score"] == 0.8
    assert result["score_status"] == "valid"
    assert result["score_reasoning"] == ""
    assert result["matched_strengths"] == []
    assert result["key_risks"] == []
    assert result["missing_fields"] == ["score_reasoning", "matched_strengths", "key_risks"]
    assert [item["code"] for item in result["diagnostics"]] == [
        "ranking_metadata_missing",
        "ranking_metadata_missing",
        "ranking_metadata_missing",
    ]
    assert all(item["blocking"] is False for item in result["diagnostics"])


def test_parse_score_response_normalizes_malformed_explanatory_metadata_without_changing_score() -> None:
    result = parse_score_response(json.dumps({
        "ai_score": 0.7,
        "score_reasoning": {"text": "good match"},
        "matched_strengths": "SQL",
        "key_risks": None,
    }))

    assert result["ai_score"] == 0.7
    assert result["score_status"] == "valid"
    assert result["score_reasoning"] == ""
    assert result["matched_strengths"] == []
    assert result["key_risks"] == []
    assert [item["facts"]["field"] for item in result["diagnostics"]] == [
        "score_reasoning",
        "matched_strengths",
        "key_risks",
    ]
    assert all(item["code"] == "ranking_metadata_invalid_type" for item in result["diagnostics"])


@pytest.mark.parametrize(
    ("payload", "failure_code"),
    [
        ({}, "missing_ai_score"),
        ({"ai_score": None}, "missing_ai_score"),
        ({"ai_score": "NaN"}, "invalid_ai_score"),
        ({"ai_score": True}, "invalid_ai_score"),
    ],
)
def test_parse_score_response_invalid_scores_are_not_fit(payload: dict[str, Any], failure_code: str) -> None:
    result = parse_score_response(json.dumps(payload))
    assert result["ai_score"] is None
    assert result["score_status"] == "invalid"
    assert result["failure_code"] == failure_code


def test_parse_score_response_preserves_valid_zero() -> None:
    result = parse_score_response(json.dumps({
        "ai_score": 0.0,
        "score_reasoning": "no match",
        "matched_strengths": [],
        "key_risks": ["missing experience"],
    }))
    assert result["ai_score"] == 0.0
    assert result["score_status"] == "valid"
    assert result["failure_code"] is None


def test_build_ranking_job_input_is_bounded_and_uses_supplied_projection() -> None:
    profile = {
        "skills": [{"name": "SQL"}, {"name": "Python"}],
        "_projected_evidence_pool": [
            {"evidence_id": "ev-1", "kind": "experience", "title": "SQL", "text": "Built SQL pipelines."},
        ],
    }
    job = {
        "title": "Data Engineer",
        "required_skills": ["SQL", "Airflow"],
        "years_experience_min": 3,
        "years_experience_max": 6,
    }

    with patch("fitcv.evidence.project_candidate_evidence", side_effect=AssertionError("projection rebuilt")):
        result = build_ranking_job_input(job, profile)

    requirements = json.loads(result["job_requirements"])
    assert requirements["years_experience_min"] == 3
    assert requirements["years_experience_max"] == 6
    assert requirements["skill_coverage"] == {
        "matched": ["SQL"],
        "missing": ["Airflow"],
        "matched_count": 1,
        "required_count": 2,
    }
    assert result["candidate_evidence"][0]["evidence_id"] == "ev-1"


def test_build_ranking_job_input_preserves_mandatory_clause_facts_and_spans() -> None:
    result = build_ranking_job_input(
        {
            "title": "Data Engineer",
            "required_skills": ["Python"],
            "qualifications": ["Bachelor's degree in computer science"],
            "education_requirements": ["Bachelor's degree"],
            "certification_requirements": ["AWS Certified Solutions Architect"],
            "employment_constraints": ["Must be eligible to work in the US"],
            "mandatory_clauses": [{
                "clause_id": "education:1",
                "clause_type": "education",
                "value": "Bachelor's degree in computer science",
                "normalized_value": "bachelor's degree in computer science",
                "required": True,
                "source_span": {"start": 42, "end": 82, "quote": "Bachelor's degree in computer science"},
            }],
        },
        {"skills": [{"name": "Python"}]},
    )

    requirements = json.loads(result["job_requirements"])
    assert requirements["qualifications"] == ["Bachelor's degree in computer science"]
    assert requirements["certification_requirements"] == ["AWS Certified Solutions Architect"]
    assert requirements["employment_constraints"] == ["Must be eligible to work in the US"]
    assert requirements["mandatory_clauses"][0]["source_span"]["quote"] == "Bachelor's degree in computer science"
    assert "mandatory:education:1" in result["contract_metadata"]["requirement_ids"]


def test_fallback_enrichment_with_usable_raw_jd_and_identity_is_scorable() -> None:
    ranking_input = build_ranking_job_input(
        {
            "job_url": "https://example.com/jobs/fallback-usable",
            "title": "Applied AI Working Student",
            "experience_level": "Internship",
            "contract_type": "Working student",
            "enrich_reuse_status": "enrichment_fallback",
            "description_cleaned": "Support applied AI prototypes using Python, LLM APIs, and business KPI analysis. Academic or independent projects welcome.",
        },
        {"skills": [{"name": "Python"}]},
    )

    assert ranking_input["contract_metadata"]["mandatory_omissions"]["job_enrichment_fallback"] == 0
    requirements = json.loads(ranking_input["job_requirements"])
    assert requirements["enrichment_status"] == "enrichment_fallback"
    assert "source_job_description" in requirements
    assert "applied AI prototypes" in requirements["source_job_description"]
    assert "required_skills" in requirements["missing_structured_fields"]
    assert requirements["required_skills"] == []
    assert requirements["experience_level"] == "Internship"
    assert requirements["contract_type"] == "Working student"

    route = SimpleNamespace(
        provider="openai_compatible",
        base_url="https://provider.example/v1",
        wire_api="responses",
        model="test-model",
        timeout_seconds=12.0,
        request_start_interval_secs=0.0,
        auth_mode="env",
        temperature=0.0,
        model_record_id="model-record",
        configuration_revision="config-revision",
    )
    request = build_ranking_request(
        {},
        ranking_input["candidate_summary"],
        [],
        {},
        ranking_input=ranking_input,
        resolved_route=route,
    )
    assert "applied AI prototypes" in request["request"].prompt
    assert "missing_structured_fields" in request["request"].prompt


def test_fallback_raw_jd_is_bounded_and_preserves_both_source_ends() -> None:
    description = "Opening requirement. " + ("Middle description. " * 900) + "Final required qualification."
    ranking_input = build_ranking_job_input(
        {
            "job_url": "https://example.com/jobs/fallback-long",
            "title": "Applied AI Working Student",
            "enrich_reuse_status": "enrichment_fallback",
            "description": description,
        },
        {"skills": [{"name": "Python"}]},
    )

    requirements = json.loads(ranking_input["job_requirements"])
    source_text = requirements["source_job_description"]
    assert len(source_text) <= ai_score_module.RANKING_RAW_JD_MAX_CHARS
    assert source_text.startswith("Opening requirement.")
    assert "Final required qualification." in source_text
    assert "Middle of source job description omitted" in source_text
    assert requirements["source_job_description_truncated"] is True
    route = SimpleNamespace(
        provider="openai_compatible",
        base_url="https://provider.example/v1",
        wire_api="responses",
        model="test-model",
        timeout_seconds=12.0,
        request_start_interval_secs=0.0,
        auth_mode="env",
        temperature=0.0,
        model_record_id="model-record",
        configuration_revision="config-revision",
    )
    request = build_ranking_request(
        {},
        ranking_input["candidate_summary"],
        [],
        {},
        ranking_input=ranking_input,
        resolved_route=route,
    )
    assert "Final required qualification." in request["request"].prompt
    assert "Middle of source job description omitted" in request["request"].prompt


def test_ranking_input_preserves_complementary_evidence_for_request_budgeting(monkeypatch) -> None:
    pool = [{"evidence_id": f"ev-{index}", "text": f"Candidate evidence {index}"} for index in range(40)]
    observed: dict = {}

    monkeypatch.setattr(ai_score_module, "project_candidate_evidence", lambda _profile: pool)

    def select(evidence_pool, _job, *, limit, max_characters=None, semantic_policy=None, character_cost=None):
        observed["pool_count"] = len(evidence_pool)
        observed["limit"] = limit
        observed["max_characters"] = max_characters
        return evidence_pool if limit is None else evidence_pool[:limit]

    monkeypatch.setattr(ai_score_module, "select_ranking_evidence", select)
    ranking_input = build_ranking_job_input(
        {
            "job_url": "https://example.com/jobs/evidence-bound",
            "title": "Applied AI Working Student",
            "description": "Build applied AI prototypes with Python.",
        },
        {"skills": ["Python"]},
        {
            "semantic_policy": {
                "schema_version": "semantic_policy_v2",
                "resolver_contract_version": "semantic_resolver_v2",
                "maps": {"skill": {}, "domain": {}, "role_family": {}},
            }
        },
    )

    assert observed["pool_count"] == 40
    assert observed["limit"] is None
    assert observed["max_characters"] > 0
    assert len(ranking_input["candidate_evidence"]) == 40


def test_fallback_enrichment_without_usable_jd_or_identity_is_unscored() -> None:
    missing_jd_input = build_ranking_job_input(
        {
            "job_url": "https://example.com/jobs/fallback-empty",
            "enrich_reuse_status": "enrichment_fallback",
            "description_cleaned": "   ",
        },
        {"skills": []},
    )
    with pytest.raises(RankingInputIncomplete, match="mandatory ranking facts"):
        build_ranking_request(
            {},
            missing_jd_input["candidate_summary"],
            [],
            {},
            ranking_input=missing_jd_input,
        )

    missing_identity_input = build_ranking_job_input(
        {
            "enrich_reuse_status": "enrichment_fallback",
            "description_cleaned": "Requirements: German C1 and AWS certification",
        },
        {"skills": []},
    )
    with pytest.raises(RankingInputIncomplete, match="mandatory ranking facts"):
        build_ranking_request(
            {},
            missing_identity_input["candidate_summary"],
            [],
            {},
            ranking_input=missing_identity_input,
        )


def test_job_relevant_late_certification_is_preserved_in_mandatory_facts() -> None:
    required_certification = "AWS Certified Solutions Architect"
    profile = {
        "certifications": [
            {"name": f"Unrelated {index}", "issuer": "Issuer"}
            for index in range(1, 5)
        ] + [{"name": required_certification, "issuer": "Amazon"}],
    }
    ranking_input = build_ranking_job_input(
        {"certification_requirements": [required_certification]},
        profile,
    )

    candidate = json.loads(ranking_input["candidate_summary"])
    assert candidate["certifications"][0]["name"] == required_certification
    assert candidate["mandatory_facts"]["certifications"][0]["name"] == required_certification


def test_late_education_and_certification_match_ordinary_requirement_wording() -> None:
    profile = {
        "education": [
            {"degree": f"Unrelated {index}", "field": "History", "institution": "Example University"}
            for index in range(15)
        ] + [{"degree": "Bachelor of Science", "field": "Computer Science", "institution": "Example University"}],
        "certifications": [
            {"name": f"Unrelated {index}", "issuer": "Issuer"}
            for index in range(15)
        ] + [{"name": "AWS Certified Solutions Architect", "issuer": "Amazon"}],
    }
    ranking_input = build_ranking_job_input(
        {
            "education_requirements": ["Bachelor's degree in Computer Science or a related field"],
            "certification_requirements": ["AWS Certified Solutions Architect certification required"],
        },
        profile,
    )

    candidate = json.loads(ranking_input["candidate_summary"])
    assert candidate["education"][0]["field"] == "Computer Science"
    assert candidate["certifications"][0]["name"] == "AWS Certified Solutions Architect"
    assert candidate["mandatory_facts"]["education"]
    assert candidate["mandatory_facts"]["certifications"]


def test_request_refuses_to_hide_the_only_attributable_evidence() -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="config",
    )
    requirement = "Mandatory requirement " + ("context " * 3_000)
    ranking_input = {
        "job_requirements": json.dumps({
            "mandatory_clauses": [{
                "clause_id": "qualification-1",
                "clause_type": "qualification",
                "value": requirement,
                "normalized_value": requirement.casefold(),
                "required": True,
            }],
        }),
        "candidate_summary": "candidate",
        "candidate_evidence": [{
            "evidence_id": "ev-source",
            "title": "Source-backed project",
            "text": "Built the required system.",
            "source_ref": "cv:page-1",
        }],
    }

    with pytest.raises(RankingInputBudgetExceeded):
        build_ranking_request(
            {},
            "candidate",
            [],
            {},
            ranking_input=ranking_input,
            resolved_route=route,
        )


def test_build_ranking_request_preserves_long_mandatory_clause_before_budgeting() -> None:
    requirement = "Bachelor's degree in computer science with German C1 is mandatory for this role."
    quote = requirement + " " + ("Additional context. " * 8)
    job = {
        "mandatory_clauses": [{
            "clause_id": "qualification-1",
            "clause_type": "qualification",
            "value": requirement,
            "normalized_value": requirement.casefold(),
            "required": True,
            "source_span": {"start": 0, "end": len(quote), "quote": quote},
        }],
    }
    ranking_input = build_ranking_job_input(job, {"skills": []})
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="config",
    )

    request = build_ranking_request(
        job,
        ranking_input["candidate_summary"],
        [],
        {},
        ranking_input=ranking_input,
        resolved_route=route,
    )

    requirements = json.loads(ranking_input["job_requirements"])
    assert requirements["mandatory_clauses"][0]["value"] == requirement
    assert requirements["mandatory_clauses"][0]["source_span"]["quote"] == quote
    assert requirement in request["request"].prompt
    assert quote in request["request"].prompt
    assert request["visibility_manifest"]["mandatory_core_complete"] is True


def test_build_ranking_job_input_preserves_mandatory_skills_before_request_budgeting() -> None:
    from fitcv.ai_score import build_ranking_job_input

    profile = {
        "skills": [{"name": f"Skill {index}"} for index in range(1, 10)],
        "_projected_evidence_pool": [],
    }
    job = {
        "required_skills": [f"Skill {index}" for index in range(1, 10)],
    }

    result = build_ranking_job_input(job, profile)
    requirements = json.loads(result["job_requirements"])

    assert len(requirements["required_skills"]) == 9
    assert len(requirements["skill_coverage"]["matched"]) == 8
    assert requirements["skill_coverage"]["matched_count"] == 9
    assert requirements["skill_coverage"]["required_count"] == 9
    assert requirements["skill_coverage"]["missing"] == []


def test_build_ranking_job_input_prioritizes_late_required_technology_skills() -> None:
    profile = {
        "skills": [{"name": f"Skill {index}"} for index in range(1, 10)]
        + [{"name": "agentic ai"}, {"name": "OpenAI"}],
        "_projected_evidence_pool": [
            {
                "evidence_id": "ev-agent",
                "kind": "project_highlight",
                "title": "LightRSI",
                "text": "Built a Claude Code host integration.",
                "parent_title": "LightRSI",
                "organization": "Personal project",
                "scoring_context": "Claude Code host integration and OpenAI-compatible APIs",
                "skills": ["agentic ai", "OpenAI"],
            }
        ],
    }
    job = {
        "required_skills": ["agentic ai"],
        "tech_stack_canonical": ["OpenAI"],
    }

    result = build_ranking_job_input(job, profile)
    requirements = json.loads(result["job_requirements"])

    assert requirements["technology_requirements"] == ["OpenAI"]
    assert requirements["skill_coverage"]["matched_count"] == 1
    assert requirements["skill_coverage"]["required_count"] == 1
    assert json.loads(result["candidate_summary"])["skills"][:2] == ["agentic ai", "OpenAI"]
    assert result["candidate_evidence"][0]["parent_title"] == "LightRSI"
    assert result["candidate_evidence"][0]["skills"] == ["agentic ai", "OpenAI"]


def test_build_ranking_request_serializes_bounded_evidence_context_into_prompt() -> None:
    route = SimpleNamespace(
        provider="openai_compatible",
        base_url="https://provider.example/v1",
        wire_api="responses",
        model="test-model",
        timeout_seconds=12.0,
        request_start_interval_secs=0.0,
        auth_mode="env",
        temperature=0.0,
        model_record_id="model-record",
        configuration_revision="config-revision",
    )
    request = build_ranking_request(
        {},
        "candidate",
        [],
        {},
        ranking_input={
            "job_requirements": "OpenAI agent builder",
            "candidate_summary": "candidate",
            "candidate_evidence": [
                {
                    "title": "LightRSI",
                    "parent_title": "LightRSI",
                    "organization": "Personal project",
                    "scoring_context": "Claude Code host integration and OpenAI-compatible APIs",
                    "skills": ["agentic ai", "OpenAI"],
                    "text": "Built the host integration.",
                }
            ],
        },
        resolved_route=route,
    )

    assert "Claude Code host integration" in request["request"].prompt
    assert "OpenAI" in request["request"].prompt


def test_ranking_input_diagnostics_are_bounded_and_track_the_final_request() -> None:
    profile = {
        "skills": [{"name": f"Skill {index}"} for index in range(1, 10)],
        "_projected_evidence_pool": [
            {"evidence_id": "ev-1", "parent_title": "Project One", "text": "One"},
            {"evidence_id": "ev-2", "parent_title": "Project Two", "text": "Two"},
            {"evidence_id": "ev-3", "parent_title": "Project Three", "text": "Three"},
        ],
    }
    ranking_input = build_ranking_job_input(
        {"required_skills": ["Skill 1"]},
        profile,
    )
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="config-revision",
    )
    request = build_ranking_request(
        {}, "candidate", [], {}, ranking_input=ranking_input, resolved_route=route,
    )
    diagnostics = build_ranking_input_diagnostics(ranking_input, request)

    assert diagnostics["contract_version"] == "ranking_input_v3"
    assert diagnostics["selected_evidence_count"] == 3
    assert diagnostics["selected_evidence_ids"] == ["ev-1", "ev-2", "ev-3"]
    assert diagnostics["omitted_evidence_ids"] == []
    assert diagnostics["candidate_skill_count"] == 9
    assert diagnostics["request_within_budget"] is True
    assert ai_score_module.RANKING_REQUEST_MAX_CHARS == 25_000
    assert len(json.dumps(request["request_payload"], ensure_ascii=False)) <= ai_score_module.RANKING_REQUEST_MAX_CHARS


def test_ranking_input_does_not_reject_nine_mandatory_skills_before_budgeting() -> None:
    required_skills = [f"Required Skill {index}" for index in range(1, 10)]
    job = {"job_url": "https://example.com/over-budget", "required_skills": required_skills}
    profile = {"skills": [{"name": skill} for skill in required_skills]}
    ranking_input = build_ranking_job_input(job, profile)

    assert ranking_input["contract_metadata"]["mandatory_omissions"]["job_required_skills"] == 0
    assert ranking_input["contract_metadata"]["mandatory_omissions"]["candidate_required_skills"] == 0
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="config",
    )
    request = build_ranking_request(
        job,
        ranking_input["candidate_summary"],
        [],
        {},
        ranking_input=ranking_input,
        resolved_route=route,
    )
    assert request["visibility_manifest"]["mandatory_core_complete"] is True
    assert len(json.dumps(request["request_payload"], ensure_ascii=False)) <= ai_score_module.RANKING_REQUEST_MAX_CHARS


def test_ranking_request_preserves_full_mandatory_requirement_text() -> None:
    required_skill = "Kubernetes " + ("production-cluster " * 12)
    job = {"job_url": "https://example.com/kubernetes", "required_skills": [required_skill]}
    ranking_input = build_ranking_job_input(job, {"skills": [{"name": required_skill}]})
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="config",
    )

    request = build_ranking_request(
        job,
        ranking_input["candidate_summary"],
        [],
        {},
        ranking_input=ranking_input,
        resolved_route=route,
    )

    required_text = required_skill.strip()
    assert required_text in ranking_input["job_requirements"]
    assert required_text in request["request"].prompt
    assert request["visibility_manifest"]["mandatory_core_complete"] is True


def test_ranking_request_renders_one_evidence_excerpt_with_metadata() -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="config",
    )
    excerpt = "UNIQUE_EVIDENCE_PASSAGE"
    request = build_ranking_request(
        {},
        "candidate",
        [],
        {},
        ranking_input={
            "job_requirements": "OpenAI agent builder",
            "candidate_summary": "candidate",
            "candidate_evidence": [{
                "evidence_id": "ev-1",
                "text": excerpt,
                "scoring_context": excerpt,
                "support_state": "supported",
            }],
        },
        resolved_route=route,
    )

    assert request["request"].prompt.count(excerpt) == 1


def test_ranking_request_preserves_structured_source_provenance() -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="config",
    )
    request = build_ranking_request(
        {},
        "candidate",
        [],
        {},
        ranking_input={
            "job_requirements": "OpenAI agent builder",
            "candidate_summary": "candidate",
            "candidate_evidence": [{
                "evidence_id": "ev-residual",
                "text": "Residual source evidence",
                "source_refs": [{
                    "document_id": "doc_cv",
                    "source_block_id": "block_7",
                    "locator": {"page": 3, "paragraph": 2},
                }],
            }],
        },
        resolved_route=route,
    )

    assert '"source_block_id": "block_7"' in request["request"].prompt
    assert '"page": 3' in request["request"].prompt


def test_ranking_request_keeps_candidate_skills_and_languages_when_facts_overflow() -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="configuration",
    )
    candidate_summary = json.dumps(
        {
            "skills": [f"Skill {index}" for index in range(1, 9)],
            "languages": [{"name": "German", "level": "professional"}] * 8,
            "employment": [{"role": "Data Engineer", "company": "Example" * 40}] * 8,
            "education": [{"degree": "MSc", "field": "Computer Science" * 20}] * 4,
            "certifications": [{"name": "Certification", "issuer": "Issuer" * 20}] * 4,
            "years_experience": 4,
            "target_role": "Data Engineer",
        },
        ensure_ascii=False,
    )
    request = build_ranking_request(
        {},
        candidate_summary,
        [],
        {},
        ranking_input={"job_requirements": "Build data systems", "candidate_summary": candidate_summary},
        resolved_route=route,
    )

    assert '"Skill 1"' in request["request"].prompt
    assert "German" in request["request"].prompt
    assert '"Data Engineer"' in request["request"].prompt
    assert "Computer ScienceComputer Science" in request["request"].prompt
    assert '"Certification"' in request["request"].prompt
    assert request["prompt_truncated"] is False
    assert len(json.dumps(request["request_payload"], ensure_ascii=False)) <= ai_score_module.RANKING_REQUEST_MAX_CHARS


def test_ranking_request_rejects_prompt_exceeding_25000_char_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="configuration",
    )
    assert ai_score_module.RANKING_REQUEST_MAX_CHARS == 25_000
    monkeypatch.setattr(ai_score_module, "build_scoring_prompt", lambda *args, **kwargs: "x" * 25_001)

    with pytest.raises(RankingInputBudgetExceeded, match="25,000"):
        build_ranking_request(
            {},
            "candidate",
            [],
            {},
            ranking_input={"job_requirements": "job", "candidate_summary": "candidate", "candidate_evidence": []},
            resolved_route=route,
        )


def test_ranking_request_uses_configured_character_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="configuration",
    )
    monkeypatch.setattr(ai_score_module, "build_scoring_prompt", lambda *args, **kwargs: "x" * 25_001)

    request = build_ranking_request(
        {},
        "candidate",
        [],
        {"pipeline": {"ranking_request_max_chars": 26_000}},
        ranking_input={"job_requirements": "job", "candidate_summary": "candidate", "candidate_evidence": []},
        resolved_route=route,
    )

    assert request["request_max_chars"] == 26_000
    assert len(json.dumps(request["request_payload"], ensure_ascii=False)) <= 26_000
    assert build_ai_score_contract_fingerprint({})["fingerprint"] != build_ai_score_contract_fingerprint(
        {"pipeline": {"ranking_request_max_chars": 26_000}}
    )["fingerprint"]


def test_ranking_request_resolves_custom_prompt_once_across_budget_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv.prompts.loader import load_prompt_template
    from fitcv.prompts.registry import get_prompt_definition

    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="config",
    )
    default_text = load_prompt_template(
        get_prompt_definition("ranking.ai_score.v2").template_path
    )
    replacement = default_text.replace(
        "Return JSON only", "Apply the customized ranking guidance.\n\nReturn JSON only", 1
    )
    prompt_config = {
        "prompts": {"ranking": {"ai_score": {"prompt_id": "ranking.ai_score.v2"}}}
    }
    monkeypatch.setattr(ai_score_module, "RANKING_REQUEST_MAX_CHARS", 3_000)
    rendered_prompts: list[str] = []
    original_renderer = ai_score_module.render_prompt

    def track_render(*args: Any, **kwargs: Any) -> Any:
        rendered = original_renderer(*args, **kwargs)
        rendered_prompts.append(rendered.text)
        return rendered

    with patch("fitcv.ai_score.get_prompt_replacement", return_value=replacement) as replacement_lookup, patch(
        "fitcv.ai_score.get_ranking_prompt_id", wraps=ai_score_module.get_ranking_prompt_id
    ) as prompt_id_lookup, patch(
        "fitcv.ai_score.render_prompt", side_effect=track_render
    ) as prompt_renderer:
        request = build_ranking_request(
            {"job_url": "https://example.com/job"},
            "candidate summary",
            [],
            prompt_config,
            ranking_input={
                "job_requirements": "Role requirements",
                "candidate_summary": "Candidate identity and experience",
                "candidate_evidence": [
                    {"evidence_id": f"ev-{index}", "text": "relevant evidence " * 24}
                    for index in range(10)
                ],
            },
            resolved_route=route,
        )

    assert request["request"].prompt.count("Apply the customized ranking guidance.") == 1
    assert request["request"].prompt == rendered_prompts[-1]
    assert request["prompt_truncated"] is True
    assert len(request["visibility_manifest"]["evidence"]["selected_ids"]) < 10
    assert prompt_renderer.call_count > 1
    assert all(call.kwargs["replacement_text"] == replacement for call in prompt_renderer.call_args_list)
    assert replacement_lookup.call_count == 1
    assert prompt_id_lookup.call_count == 1


def test_ranking_request_falls_back_to_zero_optional_evidence_and_keeps_canonical_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="config",
    )
    canonical_evidence = [
        {"evidence_id": "ev-first", "text": "First canonical fact", "support_state": "supported"},
        {"evidence_id": "ev-second", "text": "Second canonical fact", "support_state": "partial"},
    ]
    rendered_contexts: list[tuple[str, str, list[str]]] = []

    def render_prompt(jd: str, candidate: str, evidence: list[str], **_kwargs: Any) -> str:
        rendered_contexts.append((jd, candidate, evidence))
        return "x" * 25_001 if evidence else "MANDATORY_ROLE_CANDIDATE_IDENTITY_SOURCE_CONTEXT"

    monkeypatch.setattr(
        ai_score_module,
        "build_scoring_prompt",
        render_prompt,
    )

    request = build_ranking_request(
        {"job_url": "https://example.com/job"},
        "candidate",
        [],
        {},
        ranking_input={
            "job_requirements": "Role and mandatory skills",
            "candidate_summary": "Candidate identity and relevant facts",
            "candidate_evidence": canonical_evidence,
        },
        resolved_route=route,
    )
    diagnostics = build_ranking_input_diagnostics(
        {"candidate_evidence": canonical_evidence}, request,
    )

    assert request["request"].prompt == "MANDATORY_ROLE_CANDIDATE_IDENTITY_SOURCE_CONTEXT"
    assert (
        "Role and mandatory skills",
        "Candidate identity and relevant facts",
        [],
    ) in rendered_contexts
    assert request["bounded_ranking_input"]["candidate_evidence"] == canonical_evidence
    assert diagnostics["omitted_evidence_ids"] == ["ev-first", "ev-second"]


def test_fingerprint_request_is_reused_for_scoring_after_budget_reduction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route = SimpleNamespace(
        provider="openai_compatible",
        base_url="https://provider.example/v1",
        wire_api="responses",
        model="test-model",
        timeout_seconds=12.0,
        request_start_interval_secs=0.0,
        auth_mode="env",
        temperature=0.0,
        model_record_id="model-record",
        configuration_revision="config-revision",
    )
    ranking_input = {
        "job_requirements": json.dumps({"title": "AI Engineer", "required_skills": ["Python"]}),
        "candidate_summary": json.dumps({"skills": ["Python"], "projects": [{"name": "A"}, {"name": "B"}]}),
        "candidate_evidence": [{"evidence_id": "ev-1", "text": "Relevant evidence"}],
    }
    render_calls: list[tuple[str, str, list[str]]] = []

    def render(jd: str, candidate: str, evidence: list[str], **_kwargs: Any) -> str:
        render_calls.append((jd, candidate, evidence))
        if evidence:
            return "x" * 1_001
        return f"resolved-{len(render_calls)}:{jd}:{candidate}:{'|'.join(evidence)}"

    monkeypatch.setattr(ai_score_module, "build_scoring_prompt", render)
    monkeypatch.setattr(ai_score_module, "RANKING_REQUEST_MAX_CHARS", 1_000)
    fingerprint_record = ai_score_module.build_ai_score_input_fingerprint(
        {"job_url": "https://example.com/job"},
        "candidate",
        [],
        {},
        ranking_input=ranking_input,
        resolved_route=route,
    )
    serialized_prompt = fingerprint_record["payload"]["prompt"]
    serialized_request = fingerprint_record["payload"]["request"]
    scored_prompts: list[str] = []
    scored_requests: list[dict[str, Any]] = []

    def score_job(*, ranking_request: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        scored_prompts.append(ranking_request["request"].prompt)
        scored_requests.append(ranking_request["request_payload"])
        return {"job_url": "https://example.com/job", "ai_score": 0.8, "score_status": "valid"}

    monkeypatch.setattr(ai_score_module, "score_job", score_job)
    rows = ai_score_module.run_ai_scoring(
        [{"job_url": "https://example.com/job"}],
        "candidate",
        {},
        ranking_inputs={"url:https://example.com/job": ranking_input},
        resolved_route=route,
    )

    assert len(render_calls) > 1  # The resolver removed optional evidence after preserving core context.
    assert scored_prompts == [serialized_prompt]
    assert scored_requests == [serialized_request]
    assert ranking_input["_resolved_ranking_request"]["request_payload"] == serialized_request
    assert "_resolved_ranking_request" not in rows[0]
    assert rows[0]["score_status"] == "valid"


def test_ranking_request_rejects_unbounded_custom_prompt_overflow(monkeypatch: pytest.MonkeyPatch) -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="configuration",
    )
    noisy = ('"\\\n' * 5_000)
    monkeypatch.setattr(ai_score_module, "build_scoring_prompt", lambda *args, **kwargs: noisy)
    with pytest.raises(ValueError, match="mandatory"):
        build_ranking_request(
            {},
            noisy,
            [],
            {},
            ranking_input={"job_requirements": noisy, "candidate_summary": noisy, "candidate_evidence": []},
            resolved_route=route,
        )


def test_ranking_input_diagnostics_include_bounded_visible_requirements_and_backend() -> None:
    ranking_input = {
        "candidate_summary": json.dumps({"skills": [f"Skill {index}" for index in range(1, 12)]}),
        "candidate_evidence": [{"evidence_id": "ev-1", "title": "Project", "text": "Evidence"}],
        "contract_metadata": {
            "version": "ranking_input_v3",
            "requirement_ids": [f"required:{index}" for index in range(100)],
            "canonical_checksums": {"candidate_facts": "candidate-checksum"},
        },
    }

    diagnostics = build_ranking_input_diagnostics(
        ranking_input,
        {
            "request_payload": {"prompt": "bounded"},
            "prompt_truncated": True,
            "prompt_truncation_steps": ["candidate_facts:field_aware_bound"],
        },
        retrieval_metadata={
            "retrieval_strategy": "lexical_v1",
            "effective_strategy": "lexical_v1",
            "backend_id": "disabled",
            "effective_embedding_backend_metadata": {"backend_id": "disabled", "dimension": 0},
        },
    )

    assert diagnostics["visible_candidate_skills"] == [f"Skill {index}" for index in range(1, 9)]
    assert diagnostics["bounded_requirement_ids"] == [f"required:{index}" for index in range(32)]
    assert diagnostics["effective_retrieval_metadata"] == {
        "retrieval_strategy": "lexical_v1",
        "effective_strategy": "lexical_v1",
        "backend_id": "disabled",
        "effective_embedding_backend_metadata": {"backend_id": "disabled", "dimension": 0},
    }


def test_ranking_job_input_dedupes_aliases_and_keeps_required_priority() -> None:
    policy = {
        "schema_version": "semantic_policy_v2",
        "resolver_contract_version": "semantic_resolver_v2",
        "maps": {"skill": {"py": "python", "python": "python"}, "domain": {}, "role_family": {}},
    }
    result = build_ranking_job_input(
        {
            "required_skills": ["C"],
            "tech_stack": [f"Tool {index}" for index in range(1, 6)],
            "preferred_skills": ["C"],
        },
        {"skills": [{"name": value} for value in ["Python", "py", "C", *[f"Tool {index}" for index in range(1, 6)]]]},
        {"semantic_policy": policy},
    )

    selected = json.loads(result["candidate_summary"])["skills"]
    assert selected[0] == "C"
    assert sum(value.casefold() in {"python", "py"} for value in selected) == 1


def test_explicit_empty_candidate_evidence_does_not_fall_back_to_legacy_evidence() -> None:
    route = SimpleNamespace(
        provider="openai_compatible",
        base_url="https://provider.example/v1",
        wire_api="responses",
        model="test-model",
        timeout_seconds=12.0,
        request_start_interval_secs=0.0,
        auth_mode="env",
        temperature=0.0,
        model_record_id="model-record",
        configuration_revision="config-revision",
    )

    request = build_ranking_request(
        {},
        "candidate",
        ["legacy evidence must not be used"],
        {},
        ranking_input={
            "job_requirements": "OpenAI agent builder",
            "candidate_summary": "candidate",
            "candidate_evidence": [],
        },
        resolved_route=route,
    )

    assert "legacy evidence must not be used" not in request["request"].prompt


def test_score_job_uses_shared_runtime_contract() -> None:
    from unittest.mock import patch

    from fitcv.ai_score import _execute_ranking_runtime, score_job
    from fitcv.llm_runtime import LlmAdapterResponse
    from fitcv.runtime_routing import LlmRouting

    route = LlmRouting(
        provider="openai_compatible",
        base_url="https://provider.example/v1",
        wire_api="responses",
        model="cx/test-model",
        timeout_seconds=12.0,
    )
    captured: dict[str, object] = {}

    def adapter(request, routing, api_key):
        captured["request"] = request
        return LlmAdapterResponse(
            raw_text=(
                '{"ai_score":0.8,"fit_label":"strong","score_reasoning":"good",'
                '"matched_strengths":[],"key_risks":[]}'
            ),
            adapter="fake",
            runtime_path="test",
        )

    job = {"job_url": "http://test.url/1", "title": "Data Engineer"}
    with (
        patch("fitcv.llm_runtime.resolve_llm_routing", return_value=route),
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
    ):
        runtime_result = _execute_ranking_runtime(
            job,
            "candidate summary",
            [],
            {},
            adapter=adapter,
        )

    with patch("fitcv.ai_score._execute_ranking_runtime", return_value=runtime_result):
        result = score_job(job, "candidate summary", [], {})

    request = captured["request"]
    assert request.routing_part == "ranking_ai_score"
    assert request.response_mode == "json_object"
    assert result["job_url"] == "http://test.url/1"
    assert result["ai_score"] == 0.8


def test_execute_ranking_runtime_hands_off_the_finalized_request_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv.ai_score import _execute_ranking_runtime
    from fitcv.llm_runtime import LlmTaskRequest

    route = SimpleNamespace(provider="test", base_url="https://provider.example", wire_api="responses", model="test")
    finalized = LlmTaskRequest(
        routing_part="ranking_ai_score",
        prompt="exact finalized ranking prompt",
        response_mode="json_object",
    )
    ranking_request = {"request": finalized, "route": route}
    captured: dict[str, Any] = {}
    expected_result = object()

    def execute(request: Any, **kwargs: Any) -> object:
        captured["request"] = request
        captured.update(kwargs)
        return expected_result

    monkeypatch.setattr(ai_score_module, "execute_llm_task", execute)
    config = {"runtime_inputs": {"system_settings_snapshot": {"maximum_attempts": 3}}}

    result = _execute_ranking_runtime(
        {"job_url": "https://example.com/job"},
        "candidate",
        [],
        config,
        ranking_request=ranking_request,
    )

    assert result is expected_result
    assert captured["request"] is finalized
    assert captured["request"].prompt == "exact finalized ranking prompt"
    assert captured["resolved_route"] is route
    assert captured["retry_policy"] == {"maximum_attempts": 3}

def test_run_ai_scoring_prefers_nested_pipeline_top_n_over_legacy_flat_key() -> None:
    from fitcv.ai_score import run_ai_scoring

    shortlist = [
        {"job_url": "https://example.com/1"},
        {"job_url": "https://example.com/2"},
        {"job_url": "https://example.com/3"},
    ]

    with patch("fitcv.ai_score.score_job") as mock_score_job, patch.object(time, "sleep"):
        mock_score_job.side_effect = lambda **kwargs: {
            "job_url": kwargs["job"]["job_url"],
            "ai_score": 0.5,
            "fit_label": "stretch",
            "score_reasoning": "ok",
            "matched_strengths": [],
            "key_risks": [],
        }
        results = run_ai_scoring(
            shortlist=shortlist,
            candidate_summary="candidate",
            config={
                "pipeline": {"ai_score_top_n": 1},
                "rerank_top_n": 3,
                "rerank_sleep_secs": 0.0,
            },
        )

    assert len(results) == 1
    assert mock_score_job.call_count == 1
    assert results[0]["job_url"] == "https://example.com/1"

def test_run_ai_scoring_ignores_retired_ranking_sleep_settings() -> None:
    from fitcv.ai_score import run_ai_scoring

    shortlist = [
        {"job_url": "https://example.com/1"},
        {"job_url": "https://example.com/2"},
    ]
    sleep_calls: list[float] = []

    with patch("fitcv.ai_score.score_job") as mock_score_job, patch.object(time, "sleep") as mock_sleep:
        mock_score_job.side_effect = lambda **kwargs: {
            "job_url": kwargs["job"]["job_url"],
            "ai_score": 0.5,
            "fit_label": "stretch",
            "score_reasoning": "ok",
            "matched_strengths": [],
            "key_risks": [],
        }
        mock_sleep.side_effect = lambda secs: sleep_calls.append(float(secs))
        run_ai_scoring(
            shortlist=shortlist,
            candidate_summary="candidate",
            config={
                "pipeline": {"ai_score_top_n": 2},
                "rerank_sleep_secs": 0.9,
                "stage_runtime": {"ranking": {"sleep_secs": 0.2}},
            },
        )

    assert sleep_calls == []


def test_run_ai_scoring_parallel_path_preserves_input_order() -> None:
    from fitcv.ai_score import run_ai_scoring

    shortlist = [
        {"job_url": "https://example.com/1"},
        {"job_url": "https://example.com/2"},
        {"job_url": "https://example.com/3"},
    ]

    def _slow_score_job(*, job: dict[str, Any], **_: Any) -> dict[str, Any]:
        if job["job_url"].endswith("/1"):
            time.sleep(0.03)
        elif job["job_url"].endswith("/2"):
            time.sleep(0.01)
        return {
            "job_url": job["job_url"],
            "ai_score": 0.5,
            "fit_label": "stretch",
            "score_reasoning": "ok",
            "matched_strengths": [],
            "key_risks": [],
        }

    with patch("fitcv.ai_score.score_job", side_effect=_slow_score_job):
        results = run_ai_scoring(
            shortlist=shortlist,
            candidate_summary="candidate",
            config={
                "pipeline": {"ai_score_top_n": 3},
                "stage_runtime": {"ranking": {"concurrency": 3, "sleep_secs": 0.0}},
            },
        )

    assert [row["job_url"] for row in results] == [job["job_url"] for job in shortlist]


def test_run_ai_scoring_parallel_path_isolates_runtime_exceptions() -> None:
    from fitcv.ai_score import run_ai_scoring

    shortlist = [
        {"job_url": "https://example.com/1"},
        {"job_url": "https://example.com/2"},
    ]

    def _score_or_fail(*, job: dict[str, Any], **_: Any) -> dict[str, Any]:
        if job["job_url"].endswith("/2"):
            raise RuntimeError("boom")
        return {
            "job_url": job["job_url"],
            "ai_score": 0.8,
            "legacy_model_fit_label": "strong",
            "score_reasoning": "ok",
            "matched_strengths": [],
            "key_risks": [],
        }

    with patch("fitcv.ai_score.score_job", side_effect=_score_or_fail):
        results = run_ai_scoring(
            shortlist=shortlist,
            candidate_summary="candidate",
            config={
                "pipeline": {"ai_score_top_n": 2},
                "stage_runtime": {"ranking": {"concurrency": 2, "sleep_secs": 0.0}},
            },
        )

    assert results[0]["job_url"] == "https://example.com/1"
    assert results[0]["legacy_model_fit_label"] == "strong"
    assert results[1]["job_url"] == "https://example.com/2"
    assert results[1]["legacy_model_fit_label"] is None
    assert results[1]["parser_status"] == "runtime_exception"

def test_run_ai_scoring_parallel_path_overlaps_workers_when_sleep_zero() -> None:
    from fitcv.ai_score import run_ai_scoring

    shortlist = [
        {"job_url": "https://example.com/1"},
        {"job_url": "https://example.com/2"},
    ]
    barrier = threading.Barrier(2)

    def _score_with_barrier(*, job: dict[str, Any], **_: Any) -> dict[str, Any]:
        barrier.wait(timeout=0.5)
        return {
            "job_url": job["job_url"],
            "ai_score": 0.6,
            "fit_label": "stretch",
            "score_reasoning": "ok",
            "matched_strengths": [],
            "key_risks": [],
        }

    with patch("fitcv.ai_score.score_job", side_effect=_score_with_barrier):
        results = run_ai_scoring(
            shortlist=shortlist,
            candidate_summary="candidate",
            config={
                "pipeline": {"ai_score_top_n": 2},
                "stage_runtime": {"ranking": {"concurrency": 2, "sleep_secs": 0.0}},
            },
        )

    assert len(results) == 2

def test_run_ai_scoring_parallel_path_does_not_pace_executor_submission() -> None:
    from fitcv.ai_score import run_ai_scoring

    shortlist = [
        {"job_url": "https://example.com/1"},
        {"job_url": "https://example.com/2"},
        {"job_url": "https://example.com/3"},
    ]
    sleep_calls: list[float] = []

    with patch("fitcv.ai_score.score_job") as mock_score_job, patch.object(time, "sleep") as mock_sleep:
        mock_score_job.side_effect = lambda **kwargs: {
            "job_url": kwargs["job"]["job_url"],
            "ai_score": 0.5,
            "fit_label": "stretch",
            "score_reasoning": "ok",
            "matched_strengths": [],
            "key_risks": [],
        }
        mock_sleep.side_effect = lambda secs: sleep_calls.append(float(secs))
        run_ai_scoring(
            shortlist=shortlist,
            candidate_summary="candidate",
            config={
                "pipeline": {"ai_score_top_n": 3},
                "stage_runtime": {"ranking": {"concurrency": 3, "sleep_secs": 0.2}},
            },
        )

    assert sleep_calls == []


# ── store_ai_scores ───────────────────────────────────────────────────────────


def test_run_ai_scoring_submits_one_future_per_item() -> None:
    from fitcv.ai_score import run_ai_scoring
    from concurrent.futures import ThreadPoolExecutor as RealThreadPoolExecutor

    shortlist = [{"job_url": f"https://example.com/{index}"} for index in range(4)]
    sleep_calls: list[float] = []
    submissions: list[tuple[Any, ...]] = []

    class RecordingThreadPoolExecutor:
        def __init__(self, *, max_workers: int) -> None:
            self.executor = RealThreadPoolExecutor(max_workers=max_workers)

        def __enter__(self):
            self.executor.__enter__()
            return self

        def __exit__(self, *args: Any) -> None:
            self.executor.__exit__(*args)

        def submit(self, fn: Any, *args: Any):
            submissions.append(args)
            return self.executor.submit(fn, *args)

    with patch("fitcv.ai_score.score_job") as mock_score_job, \
         patch.object(time, "sleep") as mock_sleep, \
         patch("fitcv.ai_score.ThreadPoolExecutor", RecordingThreadPoolExecutor):
        mock_score_job.side_effect = lambda **kwargs: {
            "job_url": kwargs["job"]["job_url"],
            "ai_score": 0.5,
            "fit_label": "stretch",
            "score_reasoning": "ok",
            "matched_strengths": [],
            "key_risks": [],
        }
        mock_sleep.side_effect = lambda secs: sleep_calls.append(float(secs))
        results = run_ai_scoring(
            shortlist=shortlist,
            candidate_summary="candidate",
            config={
                "pipeline": {"ai_score_top_n": 4},
                "stage_runtime": {
                    "ranking": {"batch_size": 2, "concurrency": 2, "sleep_secs": 0.2}
                },
            },
        )

    assert [row["job_url"] for row in results] == [job["job_url"] for job in shortlist]
    assert len(submissions) == len(shortlist)
    assert all(len(args) == 2 and isinstance(args[0], int) and isinstance(args[1], dict) for args in submissions)
    assert sleep_calls == []


def test_store_ai_scores_writes_sqlite_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv.ai_score import store_ai_scores

    db_path = tmp_path / "fitcv_cp.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))

    scores = [
        {
            "job_url": "https://example.com/job-1",
            "ai_score": 0.91,
            "legacy_model_fit_label": "strong",
            "score_reasoning": "Strong SQL and Python fit",
            "matched_strengths": ["SQL", "Python"],
            "key_risks": ["No dbt"],
        },
        {
            "job_url": "https://example.com/job-2",
            "ai_score": 0.55,
            "legacy_model_fit_label": "stretch",
            "score_reasoning": "Partial analytics overlap",
            "matched_strengths": ["Looker"],
            "key_risks": [],
        },
    ]

    store_ai_scores(scores, config={})

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT job_url, ai_score, fit_label, score_reasoning,
                   matched_strengths_json, key_risks_json
            FROM ai_score_results
            ORDER BY job_url
            """
        ).fetchall()

    assert len(rows) == 2
    assert rows[0][0] == "https://example.com/job-1"
    assert float(rows[0][1]) == 0.91
    assert rows[0][2] == "strong"
    assert json.loads(str(rows[0][4])) == ["SQL", "Python"]
    assert json.loads(str(rows[0][5])) == ["No dbt"]
    assert rows[1][0] == "https://example.com/job-2"
    assert float(rows[1][1]) == 0.55
    assert rows[1][2] == "stretch"
    assert json.loads(str(rows[1][4])) == ["Looker"]
    assert json.loads(str(rows[1][5])) == []



# ── integration tests ─────────────────────────────────────────────────────────

@pytest.mark.integration
def test_score_job_integration(config: dict) -> None:
    """Integration — calls routed OpenAI-compatible scoring provider and returns a parsed score."""
    from fitcv.ai_score import score_job
    job = {
        "job_url": "http://test.url/1",
        "title": "Data Engineer",
        "required_skills": ["SQL", "Python"],
        "seniority": "mid",
        "job_family": "data_engineering",
        "responsibilities": ["Build pipelines", "Write tests"],
    }
    result = score_job(
        job=job,
        candidate_summary="Experienced data engineer with 4 years SQL and Python.",
        top_evidence=["Built GA4 pipeline reducing latency 40%."],
        config=config,
    )
    assert 0.0 <= result["ai_score"] <= 1.0
    assert "fit_label" not in result
"""
@meta
type: test
scope: unit
domain: ranking
covers:
  - AI scoring behavior
excludes:
  - live model calls
tags:
  - fast
  - ci-safe
"""


def test_execute_ranking_runtime_keeps_empty_output_stage_owned() -> None:
    from unittest.mock import patch

    from fitcv.ai_score import _execute_ranking_runtime
    from fitcv.llm_runtime import LlmAdapterResponse
    from fitcv.runtime_routing import LlmRouting

    route = LlmRouting(
        provider="openai_compatible",
        base_url="https://provider.example/v1",
        wire_api="responses",
        model="cx/test-model",
        timeout_seconds=12.0,
    )
    captured: dict[str, object] = {}

    def adapter(request, routing, api_key):
        captured["request"] = request
        return LlmAdapterResponse(raw_text="", adapter="fake", runtime_path="test")

    with (
        patch("fitcv.llm_runtime.resolve_llm_routing", return_value=route),
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
    ):
        result = _execute_ranking_runtime(
            {"job_url": "https://example.com/1", "title": "Data Engineer"},
            "candidate",
            [],
            {},
            adapter=adapter,
        )

    request = captured["request"]
    assert request.routing_part == "ranking_ai_score"
    assert request.response_mode == "json_object"
    assert result.status == "failed"
    assert result.failure.code == "validation_error"
    assert result.parsed_value["score_status"] == "invalid"


def test_run_ai_scoring_emits_stable_runtime_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv.ai_score import run_ai_scoring
    from fitcv.llm_runtime import LlmRuntimeProvenance, LlmRuntimeResult, LlmValidationResult

    runtime_result = LlmRuntimeResult(
        status="succeeded",
        parsed_value={
            "ai_score": 0.9,
            "legacy_model_fit_label": "strong",
            "score_reasoning": "match",
            "matched_strengths": [],
            "key_risks": [],
            "parser_status": "ok",
        },
        validation=LlmValidationResult(valid=True, errors=[], details={}),
        failure=None,
        provenance=LlmRuntimeProvenance(
            routing_part="ranking_ai_score",
            runtime_path="test",
            adapter="fake",
            provider="test",
            model="test",
            wire_api="responses",
            attempt_count=1,
            response_id=None,
            trace_id=None,
            latency_ms=1,
        ),
        adapter_response=None,
    )
    monkeypatch.setattr("fitcv.ai_score._execute_ranking_runtime", lambda *args, **kwargs: runtime_result)
    observations: list[dict[str, Any]] = []

    rows = run_ai_scoring(
        [{"job_url": "https://example.com/jobs/1", "raw_job_fingerprint": "raw-1"}],
        "candidate",
        {"stage_runtime": {"ranking": {"sleep_secs": 0}}},
        runtime_observation_callback=observations.append,
    )

    assert rows[0]["job_url"] == "https://example.com/jobs/1"
    assert observations == [
        {
            "contract_version": "llm_runtime_observation_v1",
            "scope_key": "raw-1",
            "input_index": 0,
            "invocation_index": 1,
            "evidence": {
                "contract_version": "llm_runtime_evidence_v1",
                "status": "succeeded",
                "provenance": {
                    "routing_part": "ranking_ai_score",
                    "runtime_path": "test",
                    "adapter": "fake",
                    "provider": "test",
                    "model": "test",
                    "wire_api": "responses",
                    "attempt_count": 1,
                    "response_id": None,
                    "trace_id": None,
                    "latency_ms": 1,
                    "model_record_id": None,
                    "configuration_revision": None,
                    "temperature": None,
                },
                "failure": None,
            },
        }
    ]


def test_run_ai_scoring_ignores_runtime_observation_callback_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv.ai_score import run_ai_scoring
    from fitcv.llm_runtime import LlmRuntimeProvenance, LlmRuntimeResult, LlmValidationResult

    runtime_result = LlmRuntimeResult(
        status="succeeded",
        parsed_value={
            "ai_score": 0.9,
            "legacy_model_fit_label": "strong",
            "score_reasoning": "match",
            "matched_strengths": [],
            "key_risks": [],
            "parser_status": "ok",
        },
        validation=LlmValidationResult(valid=True, errors=[], details={}),
        failure=None,
        provenance=LlmRuntimeProvenance(
            routing_part="ranking_ai_score",
            runtime_path="test",
            adapter="fake",
            provider="test",
            model="test",
            wire_api="responses",
            attempt_count=1,
            response_id=None,
            trace_id=None,
            latency_ms=1,
        ),
        adapter_response=None,
    )
    monkeypatch.setattr("fitcv.ai_score._execute_ranking_runtime", lambda *args, **kwargs: runtime_result)

    def fail_observation(_: dict[str, Any]) -> None:
        raise RuntimeError("observation sink unavailable")

    rows = run_ai_scoring(
        [{"job_url": "https://example.com/jobs/1"}],
        "candidate",
        {"stage_runtime": {"ranking": {"sleep_secs": 0}}},
        runtime_observation_callback=fail_observation,
    )

    assert rows[0]["ai_score"] == 0.9
    assert rows[0]["job_url"] == "https://example.com/jobs/1"


def test_build_scoring_prompt_uses_full_replacement() -> None:
    from fitcv.prompts.loader import load_prompt_template
    from fitcv.prompts.registry import get_prompt_definition

    default_text = load_prompt_template(
        get_prompt_definition("ranking.ai_score.v2").template_path
    )
    replacement = default_text.replace("Return JSON only", "Penalize unsupported claims.\n\nReturn JSON only", 1)
    with patch("fitcv.ai_score.get_prompt_replacement", return_value=replacement):
        prompt = build_scoring_prompt(
            jd_summary="Data Analyst",
            candidate_summary="SQL",
            top_evidence=[],
            config={"prompts": {"ranking": {"ai_score": {"prompt_id": "ranking.ai_score.v2"}}}},
        )

    assert prompt.count("Penalize unsupported claims.") == 1
    assert prompt.index("Penalize unsupported claims.") < prompt.index("Return JSON only")

def test_ai_score_contract_fingerprint_uses_hash_only_prompt_customization() -> None:
    raw = "Private ranking guidance"
    with patch(
        "fitcv.ai_score.get_prompt_replacement_metadata",
        return_value={
            "customized": True,
            "replacement_sha256": __import__("hashlib").sha256(raw.encode("utf-8")).hexdigest(),
            "replacement_char_count": len(raw),
        },
    ):
        record = build_ai_score_contract_fingerprint(
            {
                "ai_score_model": "cx/test-model",
                "prompts": {"ranking": {"ai_score": {"prompt_id": "ranking.ai_score.v2"}}},
            }
        )

    assert record["payload"]["prompt_customized"] is True
    assert record["payload"]["prompt_replacement_char_count"] == len(raw)
    assert raw not in str(record)


def test_observation_toggle_keeps_identical_model_input(monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv.ai_score import run_ai_scoring
    from fitcv.llm_runtime import LlmRuntimeProvenance, LlmRuntimeResult, LlmValidationResult
    from fitcv.runtime_routing import LlmRouting

    route = LlmRouting("test", "https://test.example", "responses", "model-a", 12.0)
    captured: list[tuple[str, str, str]] = []
    result = LlmRuntimeResult(
        status="succeeded", parsed_value={"ai_score": .5, "legacy_model_fit_label": None,
        "score_reasoning": "ok", "matched_strengths": [], "key_risks": [], "parser_status": "ok"},
        validation=LlmValidationResult(True, [], {}), failure=None,
        provenance=LlmRuntimeProvenance("ranking_ai_score", "test", "fake", "test", "model-a", "responses", 1, None, None, 1),
        adapter_response=None,
    )

    def execute(*args: Any, **kwargs: Any) -> LlmRuntimeResult:
        request = kwargs["ranking_request"]["request"]
        captured.append((request.prompt, request.routing_part, request.response_mode))
        return result

    monkeypatch.setattr("fitcv.ai_score._execute_ranking_runtime", execute)
    job = {"job_url": "u", "title": "Data Engineer", "required_skills": ["SQL"]}
    run_ai_scoring([job], "candidate", {}, resolved_route=route)
    run_ai_scoring([job], "candidate", {}, runtime_observation_callback=lambda _: None, resolved_route=route)
    assert captured[0] == captured[1]


def test_ranking_stage_freezes_route_until_next_invocation(monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv.pipeline_stage_runner import execute_ranking_stage
    from fitcv.runtime_routing import LlmRouting

    first = LlmRouting("test", "https://one.example", "responses", "model-one", 10.0, temperature=.1)
    second = LlmRouting("test", "https://two.example", "responses", "model-two", 20.0, temperature=.9)
    config = {"pipeline": {"ai_score_top_n": 2}, "reuse": {"ranking": {"enabled": False}}}
    seen: list[tuple[str, str, float]] = []

    def fingerprint(job: dict[str, Any], *_: Any, **kwargs: Any) -> dict[str, str]:
        route = kwargs["resolved_route"]
        seen.append(("fingerprint", route.model, route.temperature))
        config["changed"] = True
        return {"fingerprint": job["job_url"]}

    def score(jobs: list[dict[str, Any]], *_: Any, **kwargs: Any) -> list[dict[str, Any]]:
        route = kwargs["resolved_route"]
        seen.extend(("execute", route.model, route.temperature) for _ in jobs)
        return [{"job_url": job["job_url"], "ai_score": .5} for job in jobs]

    class Store:
        def store_final_ranking(self, *_: Any) -> None: pass

    def invoke(job_url: str) -> None:
        execute_ranking_stage(
            run_id="r", state={}, shortlist=[{"job_url": job_url}], candidate_summary="candidate", profile={},
            config=config, final_top_n=1, reporter=None, pipeline_store=Store(),
            cancellation_check=None, cancellation_error_cls=RuntimeError,
            ranking_ai_score_reuse_index={}, build_ai_score_input_fingerprint=fingerprint, extract_job_url=lambda job: job["job_url"],
            run_ai_scoring=score, build_ranking_features=lambda *_a, **_k: [], rank_jobs=lambda *_a, **_k: [],
        )

    monkeypatch.setattr("fitcv.pipeline_stage_runner.resolve_llm_routing", lambda *_a, **_k: first if len(seen) < 2 else second)
    invoke("one")
    assert seen == [("fingerprint", "model-one", .1), ("execute", "model-one", .1)]
    invoke("two")
    assert seen[-2:] == [("fingerprint", "model-two", .9), ("execute", "model-two", .9)]


def test_stage_runner_recomputes_invalid_cached_score(monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv.pipeline_stage_runner import execute_ranking_stage
    from fitcv.runtime_routing import LlmRouting

    calls: list[str] = []
    route = LlmRouting("test", "https://test.example", "responses", "model", 10.0)

    class Store:
        def store_final_ranking(self, *_: Any) -> None: pass

    monkeypatch.setattr("fitcv.pipeline_stage_runner.resolve_llm_routing", lambda *_a, **_k: route)
    execute_ranking_stage(
        run_id="r", state={}, shortlist=[{"job_url": "u"}], candidate_summary="candidate", profile={},
        config={"pipeline": {"ai_score_top_n": 1}, "reuse": {"ranking": {"enabled": True}}}, final_top_n=1,
        reporter=None, pipeline_store=Store(),
        cancellation_check=None, cancellation_error_cls=RuntimeError,
        ranking_ai_score_reuse_index={"fp": {"job_url": "u", "ai_score": "malformed", "score_status": "invalid"}},
        build_ai_score_input_fingerprint=lambda *_a, **_k: {"fingerprint": "fp"}, extract_job_url=lambda job: job["job_url"],
        run_ai_scoring=lambda jobs, *_a, **_k: calls.extend(["recomputed"]) or [{"job_url": jobs[0]["job_url"], "ai_score": .5}],
        build_ranking_features=lambda *_a, **_k: [], rank_jobs=lambda *_a, **_k: [],
    )
    assert calls == ["recomputed"]


def test_ranking_stage_persists_selected_evidence_and_scorer_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv.pipeline_stage_runner import execute_ranking_stage

    captured: dict[str, Any] = {}

    class Store:
        def store_final_ranking(self, *_: Any) -> None:
            return None

    job = {
        "job_url": "https://example.com/agent-role",
        "title": "AI Agent Builder",
        "required_skills_canonical": ["Python", "OpenAI"],
        "tech_stack_canonical": ["OpenAI"],
        "responsibilities": ["Build agent workflows"],
    }
    profile = {
        "skills": [{"name": "Python"}, {"name": "OpenAI"}],
        "projects": [
            {
                "id": "agent-project",
                "name": "Agent Platform",
                "skills": ["Python", "OpenAI"],
                "tech_stack": ["OpenAI"],
                "highlights": ["Built agent workflows with OpenAI APIs."],
            }
        ],
    }

    def score(jobs: list[dict[str, Any]], *_args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        captured["ranking_inputs"] = kwargs["ranking_inputs"]
        return [{"job_url": jobs[0]["job_url"], "ai_score": 0.8, "score_status": "valid"}]

    state: dict[str, Any] = {
        "shortlist_diagnostics": {
            "requested_strategy": "lexical_v1",
            "effective_strategy": "lexical_v1",
            "backend_id": "structured_jobs_lexical",
        }
    }
    execute_ranking_stage(
        run_id="run-1",
        state=state,
        shortlist=[job],
        candidate_summary="Candidate builder",
        profile=profile,
        config={"pipeline": {"ai_score_top_n": 1}, "reuse": {"ranking": {"enabled": False}}},
        final_top_n=1,
        reporter=None,
        pipeline_store=Store(),
        cancellation_check=None,
        cancellation_error_cls=RuntimeError,
        ranking_ai_score_reuse_index={},
        build_ai_score_input_fingerprint=lambda *_args, **_kwargs: {"fingerprint": "fp"},
        extract_job_url=lambda row: row["job_url"],
        run_ai_scoring=score,
        build_ranking_features=lambda *_args, **_kwargs: [],
        rank_jobs=lambda *_args, **_kwargs: [],
    )

    identity = "url:https://example.com/agent-role"
    assert len(captured["ranking_inputs"]) == 1
    assert captured["ranking_inputs"][0]["candidate_evidence"]
    assert state["ranking_input_diagnostics_by_identity"][identity]["selected_evidence_ids"]
    assert state["ranking_admission_manifest"]["counts"]["ai_score_selected"] == 1
    assert state["ranking_admission_manifest"]["rows"][0]["score_execution"] == "fresh"
    assert state["ranking_admission_manifest"]["rows"][0]["request_fingerprint"] == "fp"


def test_route_resolution_failure_maps_to_provider_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv.ai_score import run_ai_scoring

    monkeypatch.setattr("fitcv.ai_score.resolve_llm_routing", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("routing unavailable")))
    rows = run_ai_scoring([{"job_url": "u"}], "candidate", {})
    assert rows[0]["failure_code"] == "provider_failure"
    assert rows[0]["score_status"] == "unscored"


def test_build_ranking_job_input_and_request_preserve_more_than_two_complementary_items_and_project_context() -> None:
    profile = {
        "schema_version": "candidate-profile.v2",
        "name": "Alex Morgan",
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
            {"id": "s1", "name": "Python", "origin": "user", "confidence": 1.0, "support_status": "supported", "evidence_refs": ["ev-proj-1"]},
            {"id": "s2", "name": "SQL", "origin": "user", "confidence": 1.0, "support_status": "supported", "evidence_refs": ["ev-exp-1"]},
            {"id": "s3", "name": "Strategy", "origin": "user", "confidence": 1.0, "support_status": "supported", "evidence_refs": ["ev-exp-2"]},
        ],
        "experiences": [
            {
                "id": "exp-1",
                "role": "Working Student Data Analyst",
                "company": "Retail Corp",
                "start": "2024-01",
                "end": "2025-06",
                "source_refs": [{"document_id": "doc-1"}],
                "evidence": [
                    {
                        "id": "ev-exp-1",
                        "kind": "work_achievement",
                        "title": "SQL reporting",
                        "text": "Built SQL KPI pipelines for weekly business reviews.",
                        "source_refs": [{"document_id": "doc-1", "source_block_id": "b1"}],
                    },
                    {
                        "id": "ev-exp-2",
                        "kind": "work_responsibility",
                        "title": "Stakeholder strategy",
                        "text": "Translated stakeholder strategy questions into actionable AI rollout metrics.",
                        "source_refs": [{"document_id": "doc-1", "source_block_id": "b2"}],
                    },
                ],
            }
        ],
        "projects": [
            {
                "id": "proj-1",
                "name": "Applied AI Triage",
                "context": "University AI Lab",
                "description": "Automate customer support triage with grounded LLM workflows.",
                "method_tags": ["RAG", "Prompt evaluation"],
                "business_value": "Cut manual triage latency by 45% across pilot workflows.",
                "technology_tags": ["Python", "FastAPI"],
                "source_refs": [{"document_id": "doc-1"}],
                "evidence": [
                    {
                        "id": "ev-proj-1",
                        "kind": "academic_project",
                        "title": "LLM classifier",
                        "text": "Implemented Python FastAPI RAG evaluation achieving 92% routing accuracy.",
                        "source_refs": [{"document_id": "doc-1", "source_block_id": "b3"}],
                    },
                    {
                        "id": "ev-proj-2",
                        "kind": "academic_project",
                        "title": "Evaluation suite",
                        "text": "Designed offline regression suite measuring cost and precision trade-offs.",
                        "source_refs": [{"document_id": "doc-1", "source_block_id": "b4"}],
                    },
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
    job = {
        "job_url": "https://example.com/jobs/applied-ai-ws",
        "title": "Working Student Applied AI & Business Strategy",
        "experience_level": "Internship",
        "contract_type": "Working student",
        "required_skills": ["Python", "SQL", "Strategy"],
        "tech_stack": ["FastAPI"],
        "responsibilities": ["Translate stakeholder strategy into AI prototypes"],
    }
    ranking_input = build_ranking_job_input(job, profile)
    assert len(ranking_input["candidate_evidence"]) == 4

    candidate_payload = json.loads(ranking_input["candidate_summary"])
    assert candidate_payload["projects"][0]["name"] == "Applied AI Triage"
    assert "Automate customer support triage" in candidate_payload["projects"][0]["objective"]
    assert candidate_payload["projects"][0]["methods"] == ["RAG", "Prompt evaluation"]
    assert "45%" in candidate_payload["projects"][0]["business_value"]
    assert candidate_payload["employment"][0]["highlights"]

    route = SimpleNamespace(
        provider="openai_compatible",
        base_url="https://provider.example/v1",
        wire_api="responses",
        model="test-model",
        timeout_seconds=12.0,
        request_start_interval_secs=0.0,
        auth_mode="env",
        temperature=0.0,
        model_record_id="model-record",
        configuration_revision="config-revision",
    )
    request = build_ranking_request(
        job,
        ranking_input["candidate_summary"],
        [],
        {},
        ranking_input=ranking_input,
        resolved_route=route,
    )
    diagnostics = build_ranking_input_diagnostics(ranking_input, request)

    assert request["visibility_manifest"]["evidence"]["model_visible_count"] == 4
    assert diagnostics["selected_evidence_count"] == 4
    assert len(diagnostics["selected_evidence_ids"]) == 4
    assert diagnostics["omitted_evidence_ids"] == []
    assert len(json.dumps(request["request_payload"], ensure_ascii=False)) <= 25_000
    assert "Automate customer support triage" in request["request"].prompt
    assert "Cut manual triage latency by 45%" in request["request"].prompt


def test_ranking_request_truncation_diagnostics_identify_omitted_evidence_under_25000_budget() -> None:
    route = SimpleNamespace(
        provider="openai_compatible",
        base_url="https://provider.example/v1",
        wire_api="responses",
        model="test-model",
        timeout_seconds=12.0,
        request_start_interval_secs=0.0,
        auth_mode="env",
        temperature=0.0,
        model_record_id="model-record",
        configuration_revision="config-revision",
    )
    large_evidence = [
        {
            "evidence_id": f"ev-{idx}",
            "kind": "project_highlight",
            "title": f"Evidence {idx}",
            "text": f"Evidence {idx} detail " + ("impact " * 55),
            "source_ref": f"projects[{idx}]",
        }
        for idx in range(1, 81)
    ]
    ranking_input = {
        "job_requirements": json.dumps({"title": "AI Engineer", "required_skills": ["Python"]}),
        "candidate_summary": json.dumps({"skills": ["Python"]}),
        "candidate_evidence": large_evidence,
    }

    request = build_ranking_request(
        {"job_url": "https://example.com/jobs/budget-evidence"},
        ranking_input["candidate_summary"],
        [],
        {},
        ranking_input=ranking_input,
        resolved_route=route,
    )
    diagnostics = build_ranking_input_diagnostics(ranking_input, request)

    assert len(json.dumps(request["request_payload"], ensure_ascii=False)) <= 25_000
    assert request["prompt_truncated"] is True
    assert request["visibility_manifest"]["evidence"]["omitted_count"] > 0
    assert len(request["visibility_manifest"]["evidence"]["omitted_ids"]) == request["visibility_manifest"]["evidence"]["omitted_count"]
    assert diagnostics["omitted_evidence_ids"] == request["visibility_manifest"]["evidence"]["omitted_ids"]
    assert diagnostics["selected_evidence_ids"] == request["visibility_manifest"]["evidence"]["selected_ids"]
    assert set(diagnostics["selected_evidence_ids"]).isdisjoint(set(diagnostics["omitted_evidence_ids"]))


def test_ranking_request_reduces_optional_evidence_before_relevant_context(monkeypatch: pytest.MonkeyPatch) -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="configuration",
    )
    monkeypatch.setattr(ai_score_module, "RANKING_REQUEST_MAX_CHARS", 5_000)
    job_requirements = {
        "title": "Applied AI Strategy Working Student",
        "required_skills": ["Python", "Strategy"],
        "responsibilities": [
            "Own the principal responsibility for AI strategy research.",
            "Translate stakeholder needs into tested prototypes.",
        ],
    }
    candidate_summary = {
        "skills": ["Python", "Strategy"],
        "employment": [{
            "role": "Data Analyst",
            "company": "Example GmbH",
            "highlights": ["Delivered professional achievement: reduced reporting effort by 35%."],
        }],
        "projects": [
            {
                "name": "Support Triage Project",
                "objective": "Automate support triage with grounded AI workflows.",
                "methods": ["RAG", "offline evaluation"],
                "achievements": ["Reached 92% routing accuracy."],
                "business_value": "Reduced manual triage time by 45%.",
            },
            {
                "name": "Strategy Evaluation Project",
                "objective": "Evaluate AI rollout choices against business constraints.",
                "methods": ["stakeholder analysis", "cost modeling"],
                "achievements": ["Presented a prioritized implementation roadmap."],
                "business_value": "Focused investment on the highest-value use cases.",
            },
        ],
    }
    evidence = [
        {
            "evidence_id": f"ev-{index}",
            "title": f"Retrieved item {index}",
            "text": ("Repeated lower-contribution retrieval detail " * 24),
        }
        for index in range(6)
    ]
    ranking_input = {
        "job_requirements": json.dumps(job_requirements),
        "candidate_summary": json.dumps(candidate_summary),
        "candidate_evidence": evidence,
    }

    request = build_ranking_request(
        {"job_url": "https://example.com/jobs/context-priority"},
        ranking_input["candidate_summary"],
        [],
        {},
        ranking_input=ranking_input,
        resolved_route=route,
    )
    prompt = request["request"].prompt
    manifest = request["visibility_manifest"]["evidence"]

    assert len(json.dumps(request["request_payload"], ensure_ascii=False)) <= 5_000
    assert request["prompt_truncated"] is True
    assert manifest["selected_ids"]
    assert manifest["omitted_ids"]
    assert manifest["selected_ids"] == [f"ev-{index}" for index in range(len(manifest["selected_ids"]))]
    for substantive_fact in (
        "Support Triage Project",
        "Automate support triage",
        "offline evaluation",
        "92% routing accuracy",
        "Reduced manual triage time by 45%",
        "Strategy Evaluation Project",
        "highest-value use cases",
        "reduced reporting effort by 35%",
        "principal responsibility for AI strategy research",
        "tested prototypes",
    ):
        assert substantive_fact in prompt


def test_ranking_request_keeps_late_source_responsibility_before_optional_evidence() -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="configuration",
    )
    principal_responsibility = "Own the principal responsibility for AI strategy portfolio prioritization."
    description = "Role overview and context. " + ("Source-backed job detail. " * 310) + principal_responsibility
    job_requirements = {
        "title": "Working Student, AI Strategy",
        "required_skills": ["Python", "strategy"],
        "source_job_description": description,
    }
    candidate_summary = {
        "skills": ["Python", "strategy"],
        "projects": [{
            "name": "AI Strategy Project",
            "objective": "Prioritize practical AI investments.",
            "methods": ["stakeholder analysis", "cost modeling"],
            "achievements": ["Produced a prioritized roadmap."],
            "business_value": "Focused investment on feasible use cases.",
        }],
        "employment": [{
            "role": "Analyst",
            "company": "Example GmbH",
            "highlights": ["Delivered a professional achievement in reporting."],
        }],
    }
    evidence = [
        {"evidence_id": f"retrieved-{index}", "title": f"Retrieved item {index}",
         "text": "Optional retrieval detail. " * 150}
        for index in range(32)
    ]
    ranking_input = {
        "job_requirements": json.dumps(job_requirements),
        "candidate_summary": json.dumps(candidate_summary),
        "candidate_evidence": evidence,
    }

    request = build_ranking_request(
        {"job_url": "https://example.com/jobs/ai-strategy"},
        ranking_input["candidate_summary"], [], {},
        ranking_input=ranking_input,
        resolved_route=route,
    )

    prompt = request["request"].prompt
    assert len(json.dumps(request["request_payload"], ensure_ascii=False)) <= 25_000
    assert principal_responsibility in prompt
    assert "AI Strategy Project" in prompt
    assert "professional achievement in reporting" in prompt
    assert request["visibility_manifest"]["evidence"]["omitted_ids"]


def test_ranking_prompt_keeps_mixed_requirement_support_and_contradiction() -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="configuration",
    )
    job = {"job_url": "https://example.com/mixed", "title": "Analyst", "required_skills": ["Python"]}
    profile = {
        "skills": ["Python"],
        "_projected_evidence_pool": [{
            "evidence_id": "ev-mixed",
            "title": "Python project",
            "text": "Applied Python in a university project without professional experience.",
            "scoring_context": "Applied Python in a university project without professional experience.",
            "support_state": "supported",
            "requirement_assessments": {
                "requirement-1": {
                    "requirement": "Python experience",
                    "canonical_match": True,
                    "coverage_state": "P",
                    "qualifier_status": "supported",
                    "supporting_qualifiers": ["context:academic project"],
                    "contradicting_qualifiers": [],
                },
                "requirement-2": {
                    "requirement": "Professional industry experience",
                    "canonical_match": True,
                    "qualifier_status": "contradicted",
                    "supporting_qualifiers": [],
                    "contradicting_qualifiers": ["context:professional"],
                },
            },
        }],
    }
    ranking_input = build_ranking_job_input(job, profile)

    request = build_ranking_request(
        job,
        ranking_input["candidate_summary"], [], {},
        ranking_input=ranking_input,
        resolved_route=route,
    )
    prompt = request["request"].prompt

    assert "Python experience" in prompt
    assert '"qualifier_status": "supported"' in prompt
    assert '"coverage_state": "P"' in prompt
    assert "Professional industry experience" in prompt
    assert '"qualifier_status": "contradicted"' in prompt
    assert "context:professional" in prompt


def test_ranking_request_retains_all_selected_evidence_when_full_context_fits() -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="configuration",
    )
    evidence = [
        {"evidence_id": f"complement-{index}", "title": f"Evidence {index}", "text": f"Distinct supporting fact {index}."}
        for index in range(5)
    ]
    ranking_input = {
        "job_requirements": json.dumps({"title": "Applied AI Analyst", "responsibilities": ["Evaluate AI opportunities."]}),
        "candidate_summary": json.dumps({"skills": ["Python"], "projects": [{"name": "Applied AI evaluation"}]}),
        "candidate_evidence": evidence,
    }

    request = build_ranking_request(
        {"job_url": "https://example.com/jobs/full-evidence"},
        ranking_input["candidate_summary"],
        [],
        {},
        ranking_input=ranking_input,
        resolved_route=route,
    )

    assert request["prompt_truncated"] is False
    assert request["visibility_manifest"]["evidence"]["selected_ids"] == [item["evidence_id"] for item in evidence]
    assert request["visibility_manifest"]["evidence"]["omitted_ids"] == []
    assert all(f"Distinct supporting fact {index}" in request["request"].prompt for index in range(5))


def test_ranking_request_keeps_all_candidate_projects_when_request_fits() -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="configuration",
    )
    candidate_projects = [
        {
            "name": f"Relevant Project {index}",
            "objective": f"Objective {index}: preserve the source-backed product outcome. " + ("Customer outcomes " * 24),
            "methods": [f"Method {index}A", f"Method {index}B"],
            "achievements": [f"Achievement {index}: improved customer outcomes. " + ("Measured impact " * 12)],
            "business_value": f"Business value {index}: measurable revenue impact. " + ("Investment value " * 12),
        }
        for index in range(1, 7)
    ]
    candidate_summary = json.dumps({"skills": ["Python"], "projects": candidate_projects})
    ranking_input = {
        "job_requirements": json.dumps({"title": "AI Strategy Analyst", "responsibilities": ["Own principal strategy analysis."]}),
        "candidate_summary": candidate_summary,
        "candidate_evidence": [
            {"evidence_id": f"ev-{index}", "text": "Retrieved optional detail " * 8}
            for index in range(12)
        ],
    }
    request = build_ranking_request(
        {"job_url": "https://example.com/jobs/all-projects"},
        candidate_summary,
        [],
        {},
        ranking_input=ranking_input,
        resolved_route=route,
    )

    assert len(json.dumps(request["request_payload"], ensure_ascii=False)) <= ai_score_module.RANKING_REQUEST_MAX_CHARS
    assert all(f"Relevant Project {index}" in request["request"].prompt for index in range(1, 7))


def test_ranking_request_bounds_budget_reduction_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="configuration",
    )
    monkeypatch.setattr(ai_score_module, "RANKING_REQUEST_MAX_CHARS", 1_000)
    render_calls: list[list[str]] = []

    def render(_job: str, _candidate: str, evidence: list[str], **_kwargs: Any) -> str:
        render_calls.append(list(evidence))
        return "x" * (500 + len(evidence) * 100)

    monkeypatch.setattr(ai_score_module, "build_scoring_prompt", render)
    evidence = [{"evidence_id": f"ev-{index}", "text": "relevant evidence"} for index in range(32)]

    request = build_ranking_request(
        {},
        "candidate",
        [],
        {},
        ranking_input={
            "job_requirements": json.dumps({"title": "AI Engineer", "preferred_skills": ["Optional"]}),
            "candidate_summary": json.dumps({"skills": ["Python"], "projects": [{"name": "Project A"}, {"name": "Project B"}]}),
            "candidate_evidence": evidence,
        },
        resolved_route=route,
    )

    assert request["visibility_manifest"]["evidence"]["model_visible_count"] == 3
    assert request["visibility_manifest"]["evidence"]["selected_ids"] == [f"ev-{index}" for index in range(3)]
    assert len(render_calls) <= 8
    next_payload = {
        **request["request_payload"],
        "prompt": "x" * (500 + 4 * 100),
    }
    assert len(json.dumps(next_payload, ensure_ascii=False)) > ai_score_module.RANKING_REQUEST_MAX_CHARS


def test_ranking_request_preserves_context_before_adding_optional_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route = SimpleNamespace(
        provider="openai_compatible", base_url="https://provider.example/v1", wire_api="responses",
        model="test-model", timeout_seconds=12.0, request_start_interval_secs=0.0,
        auth_mode="env", temperature=0.0, model_record_id="model-record", configuration_revision="configuration",
    )
    monkeypatch.setattr(ai_score_module, "RANKING_REQUEST_MAX_CHARS", 1_200)
    render_calls: list[tuple[bool, int]] = []

    def render(job: str, _candidate: str, evidence: list[str], **_kwargs: Any) -> str:
        has_optional_context = "preferred_skills" in json.loads(job)
        render_calls.append((has_optional_context, len(evidence)))
        return "x" * (500 + (650 if has_optional_context else 0) + len(evidence) * 10)

    monkeypatch.setattr(ai_score_module, "build_scoring_prompt", render)
    evidence = [{"evidence_id": f"ev-{index}", "text": f"Fact {index}"} for index in range(5)]

    request = build_ranking_request(
        {},
        "candidate",
        [],
        {},
        ranking_input={
            "job_requirements": json.dumps({"title": "AI Engineer", "preferred_skills": ["Optional"]}),
            "candidate_summary": json.dumps({"skills": ["Python"]}),
            "candidate_evidence": evidence,
        },
        resolved_route=route,
    )

    assert render_calls[0] == (True, 5)
    assert render_calls[-1] == (False, 5)
    assert request["visibility_manifest"]["job"]["omitted_fields"] == ["preferred_skills"]
    assert request["visibility_manifest"]["evidence"]["selected_ids"] == [item["evidence_id"] for item in evidence]


def test_run_ai_scoring_scores_enrichment_fallback_with_usable_raw_jd_and_rejects_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_score_job(*, job: dict[str, Any], ranking_request: dict[str, Any], **_: Any) -> dict[str, Any]:
        calls.append(ranking_request["request"].prompt)
        return {
            "job_url": job["job_url"],
            "ai_score": 0.78,
            "legacy_model_fit_label": None,
            "score_reasoning": "Raw JD aligns with candidate Python and project evidence.",
            "matched_strengths": ["Python"],
            "key_risks": ["Structured skills unavailable"],
            "score_status": "valid",
            "failure_code": None,
            "parser_status": "ok",
        }

    monkeypatch.setattr(ai_score_module, "score_job", fake_score_job)
    jobs = [
        {
            "job_url": "https://example.com/jobs/usable-fallback",
            "title": "AI Intern",
            "enrich_reuse_status": "enrichment_fallback",
            "description_cleaned": "We welcome students with academic or independent Python ML projects.",
        },
        {
            "job_url": "https://example.com/jobs/empty-fallback",
            "title": "AI Intern",
            "enrich_reuse_status": "enrichment_fallback",
            "description_cleaned": "",
        },
    ]

    results = run_ai_scoring(jobs, json.dumps({"skills": ["Python"]}), {})

    assert len(calls) == 1
    assert "We welcome students with academic or independent Python ML projects." in calls[0]
    assert results[0]["score_status"] == "valid"
    assert results[0]["ai_score"] == pytest.approx(0.78)
    assert results[1]["score_status"] == "unscored"
    assert results[1]["failure_code"] == "mandatory_input_incomplete"


def test_ranking_prompt_v2_rubric_is_role_sensitive_and_honors_accepted_evidence() -> None:
    prompt = build_scoring_prompt(
        jd_summary="Working Student Applied AI & Strategy",
        candidate_summary="Projects with objectives, methods, business value",
        top_evidence=[],
    )
    lowered = prompt.lower()
    for phrase in (
        "interdisciplinary",
        "applied ai",
        "business",
        "strategy",
        "internship",
        "working-student",
        "entry-level",
        "academic",
        "independent",
        "transferable",
        "business value",
        "objectives",
        "methods",
        "achievements",
    ):
        assert phrase in lowered
    assert "fit_label" not in lowered



def test_ranking_diagnostics_count_render_omissions_not_only_projection_omissions() -> None:
    diagnostics = build_ranking_input_diagnostics({
        "candidate_summary": json.dumps({"skills": ["SQL", "Python"]}),
        "candidate_evidence": [{"evidence_id": "ev1"}, {"evidence_id": "ev2"}],
        "contract_metadata": {"omitted_counts": {"candidate_skills": 1, "evidence": 0}},
    }, {"visibility_manifest": {"candidate": {"model_visible_fields": ["skills"], "omitted_record_counts": {"skills": 1}},
        "evidence": {"model_visible_count": 1, "visible_indices": [0], "selected_ids": ["ev1"],
                     "omitted_ids": ["ev2"], "omitted_count": 1}}})
    assert diagnostics["omitted_counts"] == {"candidate_skills": 2, "evidence": 1}
    assert diagnostics["pre_render_omitted_counts"] == {"candidate_skills": 1, "evidence": 0}
    assert diagnostics["candidate_skill_count_in_prompt"] == 1
    assert diagnostics["omitted_evidence_count"] == 1



def test_ranking_diagnostics_use_requirement_aware_per_job_observed_backend() -> None:
    diagnostics = build_ranking_input_diagnostics({}, retrieval_metadata={"assessment_input": {"retrieval_strategy": "hybrid_rrf_v1"}},
        semantic_retrieval_provenance={"enabled": True, "disabled_reason": None, "lexical_fallback_channels": [],
            "embedding_backend": {"backend_id": "google_gemini", "configured_model": "gemini-embedding-001",
                                  "dimension": 768, "unrelated_field": "discard"}})
    metadata = diagnostics["effective_retrieval_metadata"]
    assert metadata["retrieval_strategy"] == "hybrid_rrf_v1"
    assert metadata["semantic_retrieval_enabled"] is True
    assert metadata["effective_embedding_backend_metadata"] == {"backend_id": "google_gemini", "configured_model": "gemini-embedding-001", "dimension": 768}
