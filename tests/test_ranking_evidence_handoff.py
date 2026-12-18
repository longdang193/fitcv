"""Regression cases for assessed evidence used by ranking."""

import pytest

from fitcv import ai_score, evidence, pipeline_stage_runner
from fitcv.contracts import build_requirement_occurrences
from fitcv.shortlist_selection import assess_requirement_occurrences


def test_clause_proof_remains_supported_without_transferring_the_verdict():
    requirements = build_requirement_occurrences({"required_skills": ["Python"]})
    occurrence = requirements[0]
    rows = [
        {"evidence_id": "qualified", "support_status": "supported", "reviewed": True},
        {"evidence_id": "limited", "support_status": "partial", "qualifier_status": "contradicted", "reviewed": True},
    ]
    for row in rows:
        row["occurrence_id"] = occurrence.occurrence_id
    states = assess_requirement_occurrences(requirements, rows)
    state = next(state for state in states if state["occurrence_id"] == occurrence.occurrence_id)
    assert state["state"] == "S"
    assert not state["contradiction"]
    projected = [{"evidence_id": row["evidence_id"]} for row in rows]
    assessed = pipeline_stage_runner._annotate_ranking_evidence_from_shortlist_coverage(
        projected, {"states": states},
    )
    assert assessed[0]["requirement_assessments"][occurrence.occurrence_id]["coverage_state"] == "S"
    assert assessed[1]["requirement_assessments"][occurrence.occurrence_id]["coverage_state"] == "P"
    assert assessed[1]["requirement_assessments"][occurrence.occurrence_id]["contradiction"]


def test_ranking_packs_the_bounded_excerpt_and_prioritizes_verified_mandatory_evidence(monkeypatch):
    job = {"title": "Engineer", "company": "Example", "job_url": "https://example.test/1",
           "required_skills": ["Python", "SQL"]}
    original_prompt = ai_score.build_scoring_prompt
    empty_input = ai_score.build_ranking_job_input(job, {"_projected_evidence_pool": []})
    base = original_prompt(empty_input["job_requirements"], empty_input["candidate_summary"], [])
    budget = len(base) + 1150
    monkeypatch.setattr(ai_score, "_ranking_request_max_chars", lambda _: budget)
    row = {
        "evidence_id": "qualified",
        "text": "Used Python in production. " + "Long unrelated source material. " * 300,
        "requirement_assessments": {"req": {
            "requirement": "Professional Python", "category": "required", "coverage_state": "S",
            "canonical_match": True, "qualifier_status": "supported",
        }},
    }
    lexical = {"evidence_id": "lexical", "text": "Studied SQL and Python."}
    result = ai_score.build_ranking_job_input(job, {"_projected_evidence_pool": [lexical, row]})
    assert result["candidate_evidence"][0]["evidence_id"] == "qualified"
    assert "Used Python in production" in result["candidate_evidence"][0]["text"]


@pytest.mark.parametrize(("text", "qualified"), [
    ("Used both Python and SQL in production for 3 years", True),
    ("Used SQL for 3 years and Python for 1 year", False),
    ("Used both Python and SQL but only SQL for 3 years", False),
])
def test_shared_duration_requires_explicit_scope(text, qualified):
    descriptor = {"canonical_skill": "python", "requirement": "3 years of Python",
                  "qualifiers": {"duration": {"months": 36, "comparator": "gte"}}}
    item = {"skills": ["Python", "SQL"], "text": text}
    assert evidence._assess_requirement_support(item, descriptor, {})["qualified_support"] is qualified


def test_ranking_only_receives_item_findings_from_the_satisfying_compound_branches():
    rows = [{"evidence_id": "matched"}, {"evidence_id": "alternative"}]
    coverage = {
        "states": [{"occurrence_id": "parent", "satisfying_child_ids": ["child-s"]}],
        "compound_diagnostics": [
            {"occurrence_id": "child-s", "source_wording": "Python", "category": "required",
             "evidence_findings": [{"evidence_id": "matched", "state": "S"}]},
            {"occurrence_id": "child-e", "source_wording": "R", "category": "required",
             "evidence_findings": [{"evidence_id": "alternative", "state": "E", "contradiction": True}]},
        ],
    }
    annotated = pipeline_stage_runner._annotate_ranking_evidence_from_shortlist_coverage(rows, coverage)
    assert annotated[0]["requirement_assessments"]["child-s"]["coverage_state"] == "S"
    assert "requirement_assessments" not in annotated[1]


def test_authoritative_independent_conflict_is_retained():
    requirements = build_requirement_occurrences({"required_skills": ["Python"]})
    occurrence = requirements[0]
    rows = [
        {"evidence_id": "positive", "support_status": "supported", "reviewed": True},
        {"evidence_id": "independent", "support_status": "contradicted", "contradiction": True,
         "reviewed": True, "provenance_grade": 3},
    ]
    for row in rows:
        row["occurrence_id"] = occurrence.occurrence_id
    state = next(state for state in assess_requirement_occurrences(requirements, rows)
                 if state["occurrence_id"] == occurrence.occurrence_id)
    assert state["state"] == "S"
    assert state["contradiction"]


def _mandatory_evidence(evidence_id, kind, requirement_ids):
    return {
        "evidence_id": evidence_id,
        "text": "SQL Python",
        "requirement_assessments": {
            requirement_id: {
                "category": "required",
                "coverage_state": "S" if kind == "support" else "E",
                "contradiction": kind == "conflict",
            }
            for requirement_id in requirement_ids
        },
    }


@pytest.mark.parametrize(("budget", "expected"), [
    (100, ["proof"]),
    (200, ["proof", "conflict"]),
])
def test_mandatory_support_precedes_more_conflicts_within_request_budget(budget, expected):
    pool = [
        _mandatory_evidence("conflict", "conflict", ["req-1", "req-2", "req-3"]),
        _mandatory_evidence("proof", "support", ["req-1"]),
        {"evidence_id": "lexical", "text": "Python SQL"},
    ]
    selected = evidence.select_ranking_evidence(
        pool, {"required_skills": ["Python", "SQL"]},
        max_characters=budget, character_cost=lambda _: 100,
    )
    assert [item["evidence_id"] for item in selected] == expected


def test_greedy_packing_keeps_new_mandatory_support_ahead_of_conflicts():
    pool = [
        _mandatory_evidence("seed", "support", ["req-1", "req-2"]),
        _mandatory_evidence("conflict", "conflict", ["req-3", "req-4", "req-5"]),
        _mandatory_evidence("proof", "support", ["req-3"]),
    ]
    selected = evidence.select_ranking_evidence(
        pool, {}, max_characters=200, character_cost=lambda _: 100,
    )
    assert [item["evidence_id"] for item in selected] == ["seed", "proof"]


def test_mandatory_conflict_still_precedes_lexical_evidence_when_no_proof_exists():
    pool = [
        _mandatory_evidence("conflict", "conflict", ["req-1"]),
        {"evidence_id": "lexical", "text": "Python SQL Airflow"},
    ]
    selected = evidence.select_ranking_evidence(
        pool, {"required_skills": ["Python", "SQL", "Airflow"]},
        max_characters=100, character_cost=lambda _: 100,
    )
    assert [item["evidence_id"] for item in selected] == ["conflict"]
