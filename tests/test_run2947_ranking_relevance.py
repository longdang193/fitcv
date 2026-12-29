"""Run 2947 relevance regressions: no proof promotion or hard filtering."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from fitcv import ai_score
from fitcv.candidate import canonicalize_role_title, infer_role_family
from fitcv.config import _normalize_role_taxonomy
from fitcv.ranking import (
    compute_declared_preference_fit_details,
    compute_title_relevance,
    junior_training_track_context,
    training_track_ranking_context,
)
from fitcv.runtime_routing import LlmRouting
from fitcv.shortlist_selection import build_coverage_summary, select_requirement_aware_jobs

ROOT = Path(__file__).resolve().parents[1]
PREFS = {"target_role": "data analyst", "role_families": ["analytics", "data_engineering"],
         "seniority_target": "junior", "location_types": ["hybrid"]}
PROFILE = {"search_preferences": PREFS, "education": [{"degree": "Master of Science"}]}
TERMS = ["quality assurance", "quality management", "assurance processes", "business development",
         "product development", "Python", "SQL", "data analysis"]
ROUTE = LlmRouting(provider="openai_compatible", base_url="https://invalid.example/v1",
                   wire_api="responses", model="fixture", timeout_seconds=2.0)


def _select(rows, capacity, *, profile=PROFILE):
    coverage = build_coverage_summary(
        [{"category": "duties", "state": "U", "source_wording": "Unassessed task"}]
    )
    return select_requirement_aware_jobs(
        [{**row, "coverage": coverage} for row in rows], capacity=capacity,
        candidate_profile_terms=TERMS, candidate_profile=profile
    )


def test_generic_family_words_never_substitute_for_role_or_skill_evidence():
    rows = [
        {"job_url": "pharma", "title": "Pharmaziepraktikum (6 Monate)", "job_family": "quality_assurance"},
        {"job_url": "generic", "title": "Quality Assurance Intern", "job_family": "quality_assurance"},
        {"job_url": "actual-tool", "title": "Working student", "description": "Use SQL"},
        {"job_url": "target", "title": "Data Analyst"},
    ]
    chosen = _select(rows, 2)
    assert [row["job_url"] for row in chosen["admitted"]] == ["target", "actual-tool"]
    evidence = {row["job_url"]: row["shortlist_fallback_signals"] for row in chosen["rows"]}
    assert evidence["pharma"]["family_terms"] == ["assurance", "quality"]
    assert evidence["pharma"]["score"] == 0.
    assert evidence["generic"]["score"] == 0.
    assert not evidence["pharma"]["relevance_corroborated"]
    assert evidence["actual-tool"]["raw_matched_skills"] == ["sql"]
    assert evidence["target"]["role_fit"] == 1.
    # This is ordering, not a screening gate: the same weak jobs remain
    # selectable where capacity is available.
    all_rows = _select(rows, 4)
    assert len(all_rows["admitted"]) == 4
    assert all(row["coverage"]["unknown_rate"] == 1. for row in all_rows["admitted"])


def test_declared_target_title_words_are_still_useful_without_retrieval():
    rows = [
        {"job_url": "generic", "title": "Quality Assurance Operations", "job_family": "quality_assurance"},
        {"job_url": "direct", "title": "Data Analytics Internship", "job_family": "custom_family"},
    ]
    result = _select(rows, 1)
    assert result["admitted"][0]["job_url"] == "direct"
    assert result["admitted"][0]["shortlist_fallback_signals"]["target_title_terms"] == ["analytics", "data"]


def test_business_analyst_same_title_recovers_consistent_diagnostic_family():
    taxonomy = _normalize_role_taxonomy(
        yaml.safe_load((ROOT / "config/taxonomy/taxonomy.yaml").read_text(encoding="utf-8"))["role_taxonomy"]
    )
    config = {"role_taxonomy": taxonomy, "ranking_policy":
              yaml.safe_load((ROOT / "config/policy/ranking.yaml").read_text(encoding="utf-8"))["ranking_policy"]}
    title = "Werkstudent Business Analyst - Voice- & Chatbot sowie KI-Anwendungen - Düsseldorf"
    assert canonicalize_role_title(title, config) == "business analyst"
    assert infer_role_family("Business Development Representative", config=config) is None
    diagnoses = [
        (compute_title_relevance(title, "data analyst", preferred_role_families=PREFS["role_families"],
                                 job_family=label, config=config),
         compute_declared_preference_fit_details(
             {"title": title, "job_family": label, "location_type": "hybrid"}, PREFS, config)["score"])
        for label in ("business_analytics", "business_analysis")
    ]
    assert diagnoses == [(1., diagnoses[0][1]), (1., diagnoses[0][1])]


@pytest.mark.parametrize("title", [
    "Duales Studium Wirtschaftsinformatik (B.Sc.) – Schwerpunkt SAP Data Engineering & Analytics (m/w/d)",
    "2027 Dualer Student Data Science (B. Sc.)",
    "Abiturientenprogramm Handelsfachwirt",
    "Dual Study Program in Mechanical Engineering – 2027",
])
def test_training_pathway_context_provenance_and_rendered_request(title):
    job = {"title": title, "job_url": "https://example.test/dual", "job_family": "data_engineering",
           "required_skills": ["Python"]}
    candidate = junior_training_track_context(PROFILE)
    advisory = training_track_ranking_context(job, candidate)
    assert advisory["source_field"] == "title"
    assert advisory["source_excerpt"] in title
    assert advisory["candidate_context"]["recorded_tertiary_studies"] == "Master of Science"
    config = {"pipeline": {"ranking_request_max_chars": 6500}}
    profile = {**PROFILE, "_projected_evidence_pool": [], "skills": ["Python"]}
    packed = ai_score.build_ranking_job_input(job, profile, config)
    payload = json.loads(packed["job_requirements"])
    assert payload["opportunity_pathway_context"] == advisory
    record = ai_score.build_ranking_request(
        job, packed["candidate_summary"], [], config, ranking_input=packed, resolved_route=ROUTE,
    )
    prompt = record["request"].prompt
    assert "Technical skill overlap alone does not establish strong role fit" in prompt
    assert "do not infer ineligibility or hard-reject" in prompt
    assert "opportunity_pathway_context" in record["visibility_manifest"]["job"]["model_visible_fields"]
    assert record["visibility_manifest"]["mandatory_core_complete"] is True
    assert len(prompt) < 6500
    selected = _select([job], 1)
    assert selected["admitted"][0]["shortlist_fallback_signals"]["training_track_penalty"] == .28


@pytest.mark.parametrize(("title", "description"), [
    ("Working Student Data Analyst", "We offer a Duales Studium as well as internship training"),
    ("Werkstudent Training & Development", "Support Ausbildung zum Fachinformatiker"),
    ("Duales Studium Machine Learning (M.Sc.)", ""),
    ("Duales Masterstudium Informatik", ""),
    ("Praktikant im Bereich Ausbildung und Entwicklung", ""),
])
def test_other_employment_or_explicit_graduate_path_does_not_get_training_penalty(title, description):
    job = {"job_url": "normal", "title": title, "description": description}
    assert training_track_ranking_context(job, junior_training_track_context(PROFILE)) is None
    selected = _select([job], 1)
    assert selected["admitted"][0]["shortlist_fallback_signals"]["training_track_penalty"] == 0.
    packed = ai_score.build_ranking_job_input(job, {**PROFILE, "_projected_evidence_pool": []})
    assert "opportunity_pathway_context" not in json.loads(packed["job_requirements"])


def test_no_assumption_about_willingness_or_new_entrant_preferences():
    job = {"job_url": "dual", "title": "Duales Studium Informatik B.Sc."}
    for profile in (
        {"search_preferences": PREFS},
        {**PROFILE, "search_preferences": {"target_role": "data analyst"}},
        {**PROFILE, "search_preferences": {**PREFS, "target_role": "Duales Studium Data Engineering"}},
    ):
        assert junior_training_track_context(profile) is None
        assert _select([job], 1, profile=profile)["admitted"][0]["shortlist_fallback_signals"]["training_track_penalty"] == 0.

def test_conflicting_contract_metadata_is_not_a_confirmed_training_pathway():
    job = {"job_url": "conflict", "title": "Working Student Data Analyst", "contract_type": "Duales Studium"}
    assert training_track_ranking_context(job, junior_training_track_context(PROFILE)) is None
    assert _select([job], 1)["admitted"][0]["shortlist_fallback_signals"]["training_track_penalty"] == 0.
