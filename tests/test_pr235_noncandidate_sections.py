"""Regression controls for PR #235 noncandidate section zoning."""
import json

import pytest

from fitcv.ai_score import build_ranking_job_input
from test_source_attested_requirements import clause, job, run


def skill(oid, text, block=None, **kw):
    row = clause(oid, text, block, kind="required_skill", skill=text, **kw)
    if block is None:
        row.pop("source_block_id")
    return row


@pytest.mark.parametrize("source", [
    "What we offer: Python, SQL\nRequirements: Kubernetes",
    "What we offer:\nPython\nSQL\nRequirements:\nKubernetes",
    "Responsibilities\n- Python\n- SQL\nYour profile\nKubernetes",
    "Wir bieten: Python, SQL\nAnforderungen: Kubernetes",
    "About us\nPython\nSQL\nRequirements:\nKubernetes",
])
def test_known_noncandidate_sections_do_not_inflate_core(source):
    j = job(source, [skill("py", "Python"), skill("sql", "SQL"), skill("k8s", "Kubernetes")],
            required_skills=["Python", "SQL", "Kubernetes"])
    result = run(j)
    assert result["coverage"]["required"]["total"] == 1
    assert result["coverage"]["required"]["supported"] == 0
    ranking = json.loads(build_ranking_job_input(j, {})["job_requirements"])
    assert [row["value"] for row in ranking["mandatory_clauses"]] == ["Kubernetes"]


def test_same_skill_in_candidate_zone_keeps_its_own_occurrence():
    source = "What we offer:\nPython\nRequirements:\nPython"
    j = job(source, [skill("offer", "Python", "B2"), skill("need", "Python", "B4")])
    result = run(j)
    assert result["coverage"]["required"]["total"] == 1
    assert result["coverage"]["required"]["supported"] == 1
    assert [s["occurrence_id"] for s in result["coverage"]["states"]] == ["need"]


def test_unknown_heading_does_not_hard_gate_candidate_extraction():
    source = "What we offer:\nFlexible hours\nOther technical details:\nPython"
    j = job(source, [skill("py", "Python")])
    assert run(j)["coverage"]["required"]["total"] == 1


def test_explicit_candidate_requirement_under_other_heading_is_not_discarded():
    source = "Responsibilities:\nCandidates must have Python"
    j = job(source, [skill("py", "Python")])
    assert run(j)["coverage"]["required"]["total"] == 1


def test_inline_group_in_offers_is_not_mandatory():
    source = "What we offer: Python or SQL\nRequirements: Kubernetes"
    j = job(source, [clause("group", "Python or SQL", "B1", compound_operator="OR", child_occurrence_ids=["py", "sql"]),
                     skill("py", "Python"), skill("sql", "SQL"), skill("k8s", "Kubernetes")])
    assert run(j)["coverage"]["required"]["total"] == 1


def test_inline_mixed_clause_preserves_explicit_candidate_requirement():
    source = "What we offer: Python, SQL; candidates must know Kubernetes."
    j = job(source, [skill("py", "Python"), skill("sql", "SQL"), skill("k8s", "Kubernetes")])
    assert run(j)["coverage"]["required"]["total"] == 1


def test_unquoted_inline_candidate_block_is_advisory():
    j = job("What we offer: Python\nRequirements: Kubernetes", [skill("py", "Python")])
    ranking = json.loads(build_ranking_job_input(j, {})["job_requirements"])
    assert "Requirements: Kubernetes" in ranking["unverified_source_clauses"]
    assert "coverage_warning:unquoted_candidate_blocks:B2" in j["enrichment_diagnostics"]


def test_unknown_inline_heading_does_not_inherit_other_zone():
    j = job("What we offer:\nFlexible hours\nOther technical details: Python", [skill("py", "Python")])
    assert run(j)["coverage"]["required"]["total"] == 1


def test_noncandidate_zone_respects_candidate_clause_after_semicolon():
    j = job("What we offer: Python, SQL; Requirements: Kubernetes", [
        skill("py", "Python"), skill("sql", "SQL"), skill("k8s", "Kubernetes")])
    assert run(j)["coverage"]["required"]["total"] == 1


def test_explicit_wrapped_candidate_clause_survives_other_zone():
    j = job("Responsibilities:\nCandidates must have\nPython", [skill("py", "Python")])
    assert run(j)["coverage"]["required"]["total"] == 1


def test_legacy_noncandidate_zoning_is_unchanged():
    from fitcv.enrich import merge_scraped_and_enriched, parse_extraction_response
    parsed = parse_extraction_response(json.dumps({"mandatory_clauses": [skill("py", "Python", "B2")]}), {})
    j = merge_scraped_and_enriched({"description": "What we offer:\nPython"}, parsed["parsed"], {})
    assert j["mandatory_clauses"][0]["required"] is True
    assert "required_skill_proof_mode" not in j


def test_noncandidate_exact_citations_and_ids_survive_rehydration():
    from fitcv.enrich import merge_scraped_and_enriched
    source = "What we offer:\nPython or SQL\nRequirements:\nKubernetes"
    j = job(source, [clause("group", "Python or SQL", "B2", compound_operator="OR", child_occurrence_ids=["py", "sql"]),
                     skill("py", "Python"), skill("sql", "SQL"), skill("k8s", "Kubernetes")])
    cached = merge_scraped_and_enriched({"job_url": j["job_url"], "description": source}, j, {})
    assert cached["mandatory_clauses"] == j["mandatory_clauses"]
    assert run(cached)["coverage"]["required"]["total"] == 1
