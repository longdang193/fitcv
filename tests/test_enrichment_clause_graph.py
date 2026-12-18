"""Regression cases for source-grounded mandatory requirement groups."""

import json

from fitcv.ai_score import build_ranking_job_input
from fitcv.contracts import build_requirement_occurrences
from fitcv.enrich import merge_scraped_and_enriched, parse_extraction_response
from fitcv.shortlist_selection import assess_requirement_occurrences, build_coverage_summary


def _parsed_job(description, clauses, **fields):
    extraction = {"mandatory_clauses": clauses, **fields}
    result = parse_extraction_response(json.dumps(extraction), {})
    assert not result["errors"]
    return merge_scraped_and_enriched(
        {"job_url": "https://example.test/driver", "title": "Field worker", "description": description},
        result["parsed"],
        {},
    )


def test_qualification_or_licence_remains_one_requirement_from_enrichment_through_ranking():
    first = "a Class B driving licence"
    second = "a recognised field-service qualification"
    quote = f"Must hold {first} or {second}."
    job = _parsed_job(
        quote,
        [
            {"occurrence_id": "choice", "value": "Licence or qualification", "source_text": quote,
             "compound_operator": "OR", "child_occurrence_ids": ["licence", "qualification"]},
            {"occurrence_id": "licence", "value": first, "source_text": first, "clause_type": "certification"},
            {"occurrence_id": "qualification", "value": second, "source_text": second,
             "clause_type": "qualification", "qualifiers": {"recognized": True}},
        ],
        certifications=[first],
        qualifications=[second],
    )
    clauses = job["mandatory_clauses"]
    assert all(clause["source_grounding"] == "verified" for clause in clauses)
    occurrences = build_requirement_occurrences(job)
    assert {row.occurrence_id for row in occurrences} == {"choice", "licence", "qualification"}
    assert next(row for row in occurrences if row.occurrence_id == "qualification").qualifiers == {"recognized": True}
    coverage = build_coverage_summary(assess_requirement_occurrences(occurrences, [{
        "occurrence_id": "licence", "evidence_id": "candidate-licence",
        "support_status": "supported", "reviewed": True,
    }]))
    assert coverage["required"]["total"] == coverage["required"]["supported"] == 1
    ranking_requirements = json.loads(build_ranking_job_input(job, {})["job_requirements"])
    assert not ranking_requirements.get("certification_requirements")
    assert not ranking_requirements.get("qualifications")
    group = next(row for row in ranking_requirements["mandatory_clauses"] if row["occurrence_id"] == "choice")
    assert group["compound_operator"] == "OR"
    assert group["child_occurrence_ids"] == ["licence", "qualification"]


def test_unlocated_provider_quote_loses_false_offsets_and_cannot_be_a_hard_fact():
    invented = "Must hold a forklift licence"
    job = _parsed_job("Operate the warehouse equipment.", [
        {"clause_id": "invented", "value": invented, "source_text": invented,
         "source_start": 0, "source_end": 24, "clause_type": "certification"},
    ], certifications=[invented])
    clause = job["mandatory_clauses"][0]
    assert clause["source_grounding"] == "unverified"
    assert clause["source_spans"][0]["start"] is None
    assert clause["source_spans"][0]["end"] is None
    assert not build_requirement_occurrences(job)
    ranking_requirements = json.loads(build_ranking_job_input(job, {})["job_requirements"])
    assert not ranking_requirements.get("mandatory_clauses")
    assert not ranking_requirements.get("certification_requirements")


def test_missing_group_branch_cannot_promote_a_remaining_alternative():
    leaf = "a Class B driving licence"
    quote = f"Must hold {leaf} or a qualification."
    job = _parsed_job(quote, [
        {"occurrence_id": "choice", "value": quote, "source_text": quote,
         "compound_operator": "OR", "child_occurrence_ids": ["licence", "unknown"]},
        {"occurrence_id": "licence", "value": leaf, "source_text": leaf},
    ], qualifications=[leaf])
    assert len(job["mandatory_clauses"]) == 2
    assert all(clause["source_grounding"] == "unverified" for clause in job["mandatory_clauses"])
    assert not build_requirement_occurrences(job)


def test_unrelated_child_quote_elsewhere_in_description_does_not_validate_a_group():
    first = "a Class B driving licence"
    parent = f"Must hold {first} or a qualification."
    unrelated = "Discount on commercial forklift training."
    job = _parsed_job(parent + " " + unrelated, [
        {"occurrence_id": "choice", "value": parent, "source_text": parent,
         "compound_operator": "OR", "child_occurrence_ids": ["licence", "perk"]},
        {"occurrence_id": "licence", "value": first, "source_text": first},
        {"occurrence_id": "perk", "value": unrelated, "source_text": unrelated},
    ])
    assert all(clause["source_grounding"] == "unverified" for clause in job["mandatory_clauses"])
    assert not build_requirement_occurrences(job)


def test_grounded_technical_or_leaf_can_match_profile_without_a_flat_mandatory_skill():
    from fitcv.evidence import retrieve_evidence_bundle

    quote = "Required: Python or R."
    job = _parsed_job(quote, [
        {"occurrence_id": "choice", "value": quote, "source_text": quote,
         "compound_operator": "OR", "child_occurrence_ids": ["python", "r"]},
        {"occurrence_id": "python", "value": "Python", "source_text": "Python", "clause_type": "required_skill"},
        {"occurrence_id": "r", "value": "R", "source_text": "R", "clause_type": "required_skill"},
    ])
    item = {
        "evidence_id": "candidate-python", "kind": "experience", "source_section": "experiences",
        "text": "Built Python tools", "skills": ["Python"],
    }
    bundle = retrieve_evidence_bundle({}, job, 3, evidence_projection={"items": [item]})
    assertions = [row for row in bundle["assessment_candidates"] if row["evidence_id"] == item["evidence_id"]]
    assert assertions[0]["requirement_assessments"]["python"]["qualified_support"]
    assert not assertions[0]["requirement_assessments"]["r"]["qualified_support"]


def test_empty_graph_fields_do_not_turn_an_ordinary_grounded_clause_into_an_invalid_group():
    quote = "Must hold a Class B driving licence."
    job = _parsed_job(quote, [
        {"occurrence_id": "licence", "value": quote, "source_text": quote,
         "compound_operator": None, "child_occurrence_ids": []},
    ])
    assert job["mandatory_clauses"][0]["source_grounding"] == "verified"
    assert len(build_requirement_occurrences(job)) == 1


def test_repeated_child_must_be_grounded_inside_the_parent_not_elsewhere():
    repeated = "a Class B driving licence"
    other = "a field qualification"
    earlier = f"We offer training for {repeated}. "
    parent = f"Must hold {repeated} or {other}."
    start_inside = len(earlier) + parent.index(repeated)
    start_outside = earlier.index(repeated)
    description = earlier + parent

    def group_for(start):
        return _parsed_job(description, [
            {"occurrence_id": "choice", "value": parent, "source_text": parent,
             "compound_operator": "OR", "child_occurrence_ids": ["licence", "qualification"]},
            {"occurrence_id": "licence", "value": repeated, "source_text": repeated,
             "source_start": start, "source_end": start + len(repeated)},
            {"occurrence_id": "qualification", "value": other, "source_text": other},
        ])

    misplaced = group_for(start_outside)
    assert all(record["source_grounding"] == "unverified" for record in misplaced["mandatory_clauses"])
    assert not build_requirement_occurrences(misplaced)

    correct = group_for(start_inside)
    assert all(record["source_grounding"] == "verified" for record in correct["mandatory_clauses"])
    assert {clause.occurrence_id for clause in build_requirement_occurrences(correct)} == {
        "choice", "licence", "qualification"
    }


def test_group_cannot_claim_an_identical_child_quote_from_a_different_field():
    first = "a driving licence"
    other = "a qualification"
    parent = f"Must hold {first} or {other}."
    job = _parsed_job(parent, [
        {"occurrence_id": "choice", "value": parent, "source_text": parent,
         "compound_operator": "OR", "child_occurrence_ids": ["licence", "qualification"]},
        {"occurrence_id": "licence", "value": first, "source_spans": [
            {"source_field": "title", "text": first,
             "start": parent.index(first), "end": parent.index(first) + len(first)}
        ]},
        {"occurrence_id": "qualification", "value": other, "source_text": other},
    ])
    assert all(record["source_grounding"] == "unverified" for record in job["mandatory_clauses"])
    assert not build_requirement_occurrences(job)


def test_effective_prompt_and_reuse_fingerprint_both_cover_graph_instructions(monkeypatch):
    from fitcv import enrich

    before_prompt = enrich.build_extraction_prompt("Requirement: Python.", {})
    before_hash = enrich.get_enrich_prompt_provenance()["effective_prompt_sha256"]
    before_contract = enrich.build_enrich_contract_fingerprint({})["fingerprint"]
    revision = "Ground each repeated quote using its exact occurrence."
    original = enrich._MANDATORY_GROUP_GROUNDING_INSTRUCTIONS
    monkeypatch.setattr(enrich, "_MANDATORY_GROUP_GROUNDING_INSTRUCTIONS", f"{original} {revision}")

    assert revision not in before_prompt
    assert revision in enrich.build_extraction_prompt("Requirement: Python.", {})
    assert enrich.get_enrich_prompt_provenance()["effective_prompt_sha256"] != before_hash
    assert enrich.build_enrich_contract_fingerprint({})["fingerprint"] != before_contract
