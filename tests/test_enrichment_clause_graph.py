"""Regression cases for source-grounded mandatory requirement groups."""

import ast
import json

import pytest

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
        offset = {} if start is None else {"source_start": start, "source_end": start + len(repeated)}
        return _parsed_job(description, [
            {"occurrence_id": "choice", "value": parent, "source_text": parent,
             "compound_operator": "OR", "child_occurrence_ids": ["licence", "qualification"]},
            {"occurrence_id": "licence", "value": repeated, "source_text": repeated,
             **offset},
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

    for unlocated in (None, -1):
        recovered = group_for(unlocated)
        records = recovered["mandatory_clauses"]
        assert all(record["source_grounding"] == "verified" for record in records)
        licence = next(record for record in records if record["occurrence_id"] == "licence")
        assert licence["source_spans"][0]["start"] == start_inside
        assert licence["source_spans"][0]["end"] == start_inside + len(repeated)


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


@pytest.mark.parametrize("field", ["required_skill_entities", "other_requirements"])
@pytest.mark.parametrize("wording_field", ["source_wording", "normalized_value"])
def test_flat_mapped_alias_cannot_promote_a_verified_group_child(field, wording_field):
    first = "a Class B driving licence"
    other = "a field qualification"
    quote = f"Must hold {first} or {other}."
    job = _parsed_job(quote, [
        {"occurrence_id": "choice", "value": quote, "source_text": quote,
         "compound_operator": "OR", "child_occurrence_ids": ["licence", "qualification"]},
        {"occurrence_id": "licence", "value": first, "source_text": first},
        {"occurrence_id": "qualification", "value": other, "source_text": other},
    ])
    job[field] = [{wording_field: first}]
    assert {row.occurrence_id for row in build_requirement_occurrences(job)} == {
        "choice", "licence", "qualification",
    }


def test_nested_clause_offsets_recover_from_outermost_verified_parent_first():
    nested = "Python and SQL"
    relation = f"Must know {nested} or R."
    earlier = f"Optional workshop: {nested}. "
    job = _parsed_job(earlier + relation, [
        {"occurrence_id": "python", "value": "Python", "source_text": "Python"},
        {"occurrence_id": "sql", "value": "SQL", "source_text": "SQL"},
        {"occurrence_id": "nested", "value": nested, "source_text": nested,
         "compound_operator": "AND", "child_occurrence_ids": ["python", "sql"]},
        {"occurrence_id": "r", "value": "R", "source_text": "R."},
        {"occurrence_id": "group", "value": relation, "source_text": relation,
         "compound_operator": "OR", "child_occurrence_ids": ["nested", "r"]},
    ])
    nodes = {record["occurrence_id"]: record for record in job["mandatory_clauses"]}
    assert all(record["source_grounding"] == "verified" for record in nodes.values())
    assert nodes["nested"]["source_spans"][0]["start"] == len(earlier) + relation.index(nested)
    assert nodes["python"]["source_spans"][0]["start"] == len(earlier) + relation.index("Python")
    assert nodes["sql"]["source_spans"][0]["start"] == len(earlier) + relation.index("SQL")


def test_old_enrichment_reuse_identity_cannot_bypass_offset_recovery(monkeypatch):
    from fitcv import enrich

    current = enrich.build_enrich_contract_fingerprint()
    # Persisted pre-fix rows do not say whether their outside offset was
    # originally supplied or derived; reusing them would lose that distinction.
    monkeypatch.setattr(enrich, "ENRICH_CONTRACT_VERSION", "enrich_contract_v2")
    old = enrich.build_enrich_contract_fingerprint()
    assert current["payload"]["contract_version"] != "enrich_contract_v2"
    assert current["fingerprint"] != old["fingerprint"]


def test_alias_suppression_uses_surfaced_wording_not_conflicting_raw_text():
    leaf = "a Class B driving licence"
    other = "a field qualification"
    quote = f"Must hold {leaf} or {other}."
    job = _parsed_job(quote, [
        {"occurrence_id": "choice", "value": quote, "source_text": quote,
         "compound_operator": "OR", "child_occurrence_ids": ["licence", "qualification"]},
        {"occurrence_id": "licence", "value": leaf, "source_text": leaf},
        {"occurrence_id": "qualification", "value": other, "source_text": other},
    ])
    job["other_requirements"] = [
        {"normalized_value": leaf, "raw_text": "Different raw text"},
        {"normalized_value": "Independent first-aid training", "raw_text": leaf},
    ]
    assert {row.source_wording for row in build_requirement_occurrences(job)} == {
        quote, leaf, other, "Independent first-aid training",
    }


def test_overlapping_quote_recovers_inside_both_enclosing_parent_spans():
    job = _parsed_job("first ra ra ra second", [
        {"occurrence_id": "left", "value": "first ra ra ra", "source_text": "first ra ra ra",
         "compound_operator": "AND", "child_occurrence_ids": ["shared", "first"]},
        {"occurrence_id": "right", "value": "ra ra second", "source_text": "ra ra second",
         "compound_operator": "AND", "child_occurrence_ids": ["shared", "second"]},
        {"occurrence_id": "shared", "value": "ra ra", "source_text": "ra ra"},
        {"occurrence_id": "first", "value": "first", "source_text": "first"},
        {"occurrence_id": "second", "value": "second", "source_text": "second"},
    ])
    clauses = {row["occurrence_id"]: row for row in job["mandatory_clauses"]}
    # Occurrence offsets can be recovered, but the source does not prove AND.
    assert all(row["source_grounding"] == "unverified" for row in clauses.values())
    assert clauses["shared"]["source_spans"][0]["start"] == 9
    assert clauses["shared"]["source_spans"][0]["end"] == 14


def test_persisted_group_source_wording_matches_normalized_alias_unless_separately_anchored():
    leaf = "a Class B driving licence"
    visible = "must be licensed to drive"
    other = "a field qualification"
    quote = f"Must hold {leaf} or {other}."
    independent = "Independently anchored licence"
    description = f"{quote} {independent}."
    job = _parsed_job(description, [
        {"occurrence_id": "choice", "value": quote, "source_text": quote,
         "compound_operator": "OR", "child_occurrence_ids": ["licence", "qualification"]},
        {"occurrence_id": "licence", "value": leaf, "source_text": leaf},
        {"occurrence_id": "qualification", "value": other, "source_text": other},
    ])
    record = next(clause for clause in job["mandatory_clauses"] if clause["occurrence_id"] == "licence")
    record["source_wording"] = visible
    witness = record["source_spans"][0]
    job["qualifications"] = [
        {"source_wording": "Unanchored flat rewrite", "normalized_value": visible},
        {"source_wording": "Same anchored clause", "normalized_value": visible,
         "source_span": {"start": witness["start"], "end": witness["end"]}},
        {"source_wording": independent, "normalized_value": visible,
         "source_span": {"start": description.index(independent), "end": description.index(independent) + len(independent)}},
        {"source_wording": "Distinct qualification range", "normalized_value": visible,
         "qualifiers": {"duration": {"months": 24, "comparator": "gte"}}},
    ]
    standalone = {row.source_wording for row in build_requirement_occurrences(job)}
    assert "Unanchored flat rewrite" not in standalone
    assert "Same anchored clause" not in standalone
    assert {"Independently anchored licence", "Distinct qualification range"} <= standalone
    ranking = json.loads(build_ranking_job_input(job, {})["job_requirements"])
    assert len(ranking["qualifications"]) == 2


def _language_or_job(**fields):
    quote = "Required: German B2 or English B2."
    return _parsed_job(
        quote + (
            " French C1 is a separate requirement. Spanish B1 is preferred. "
            "German C1 for public speaking. German B2 is also needed for site visits."
        ),
        [
            {"occurrence_id": "choice", "value": quote, "source_text": quote,
             "compound_operator": "OR", "child_occurrence_ids": ["german-b2", "english-b2"]},
            {"occurrence_id": "german-b2", "value": "German B2", "source_text": "German B2"},
            {"occurrence_id": "english-b2", "value": "English B2", "source_text": "English B2"},
        ],
        **fields,
    )


def _language_fact(language, level, kind, quote):
    return {"language": language, "expected_level": level, "requirement_type": kind,
            "evidence": [{"source_field": "description", "text": quote}]}


def test_grouped_structured_languages_are_filtered_but_required_and_preferred_stay_visible():
    quote = "Required: German B2 or English B2."
    job = _language_or_job(language_requirements=[
        _language_fact("German", "b2", "required", quote),
        _language_fact("English", "b2", "required", "English B2"),
        _language_fact("French", "c1", "required", "French C1 is a separate requirement."),
        _language_fact("Spanish", "b1", "preferred", "Spanish B1 is preferred."),
    ])
    occurrences = build_requirement_occurrences(job)
    flat = {row.source_wording: row.category for row in occurrences if row.source_requirement_id == "language"}
    assert flat == {"French": "required", "Spanish": "preferred"}
    ranking = json.loads(build_ranking_job_input(job, {})["job_requirements"])
    visible = [ast.literal_eval(value) for value in ranking["language_requirements"]]
    assert {(row["language"], row["expected_level"], row["requirement_type"]) for row in visible} == {
        ("French", "c1", "required"), ("Spanish", "b1", "preferred"),
    }
    assert not [row for row in ranking["mandatory_clauses"] if row["clause_type"] == "language"]


def test_language_with_independent_evidence_or_distinct_cefr_level_is_not_an_alias():
    quote = "Required: German B2 or English B2."
    job = _language_or_job(language_requirements=[
        _language_fact("German", "b2", "required", quote),
        _language_fact("German", "c1", "required", "German C1 for public speaking."),
        _language_fact("English", "b2", "required", "English B2"),
        _language_fact("English", "b2", "preferred", "English B2"),
    ])
    # The canonical enrichment row merges both required German mentions; evidence and C1 survive.
    assert len(next(row for row in job["language_requirements"] if row["language"] == "German")["evidence"]) == 2
    ranking = json.loads(build_ranking_job_input(job, {})["job_requirements"])
    visible = [ast.literal_eval(value) for value in ranking["language_requirements"]]
    assert {(row["language"], row["expected_level"], row["requirement_type"]) for row in visible} == {
        ("German", "c1", "required"), ("English", "b2", "preferred"),
    }
    assert not [row for row in ranking["mandatory_clauses"] if row["clause_type"] == "language"]
    occurrences = build_requirement_occurrences(job)
    assert {(row.source_wording, row.category) for row in occurrences if row.source_requirement_id == "language"} == {
        ("German", "required"), ("English", "preferred"),
    }


@pytest.mark.parametrize("language_field", ["language_requirements", "required_languages", "languages"])
def test_filtered_primary_languages_never_resurrect_a_legacy_fallback(language_field):
    job = _language_or_job()
    job["languages"] = ["Not the primary field"]
    job[language_field] = ["German B2", "English B2"]
    assert {row.occurrence_id for row in build_requirement_occurrences(job) if row.required} == {
        "choice", "german-b2", "english-b2",
    }
    ranking = json.loads(build_ranking_job_input(job, {})["job_requirements"])
    assert not ranking["language_requirements"]
    assert not [row for row in ranking["mandatory_clauses"] if row["clause_type"] == "language"]


def test_ranker_keeps_unrelated_legacy_required_language_and_omits_preferred_mandatory_copy():
    job = _language_or_job()
    job["required_languages"] = [
        "German B2", "English B2", "French C1",
        {"value": "Spanish B1", "requirement_type": "preferred"},
    ]
    ranking = json.loads(build_ranking_job_input(job, {})["job_requirements"])
    assert "French C1" in ranking["language_requirements"]
    assert ast.literal_eval(ranking["language_requirements"][-1])["requirement_type"] == "preferred"
    assert [row["value"] for row in ranking["mandatory_clauses"] if row["clause_type"] == "language"] == ["French C1"]


def test_same_cefr_language_with_an_extra_independently_sourced_mention_stays_required():
    quote = "Required: German B2 or English B2."
    job = _language_or_job(language_requirements=[
        _language_fact("German", "b2", "required", quote),
        _language_fact("German", "b2", "required", "German B2 is also needed for site visits."),
    ])
    assert any(row.source_wording == "German" and row.required for row in build_requirement_occurrences(job))
    ranking = json.loads(build_ranking_job_input(job, {})["job_requirements"])
    [row] = ranking["language_requirements"]
    assert ast.literal_eval(row)["expected_level"] == "b2"


@pytest.mark.parametrize(("connector", "operator", "verified"), [
    ("and", "OR", False),
    ("or", "AND", False),
    ("and/or", "OR", False),
    ("/", "OR", False),
    ("and", "AND", True),
    ("or", "OR", True),
    ("und", "AND", True),
    ("oder", "OR", True),
    ("sowie", "AND", True),
    ("as well as", "AND", True),
    ("&", "AND", True),
    ("sowie", "OR", False),
    ("&", "OR", False),
])
def test_source_connectors_confirm_or_withhold_compound_grounding(connector, operator, verified):
    first, other = "a Class B driving licence", "a field qualification"
    quote = f"Must hold {first} {connector} {other}."
    job = _parsed_job(quote, [
        {"occurrence_id": "choice", "value": quote, "source_text": quote,
         "compound_operator": operator, "child_occurrence_ids": ["licence", "qualification"]},
        {"occurrence_id": "licence", "value": first, "source_text": first},
        {"occurrence_id": "qualification", "value": other, "source_text": other},
    ], qualifications=[first, other])
    expected = "verified" if verified else "unverified"
    assert all(row["source_grounding"] == expected for row in job["mandatory_clauses"])
    occurrences = build_requirement_occurrences(job)
    if not verified:
        assert not any(row.required for row in occurrences)
    else:
        coverage = build_coverage_summary(assess_requirement_occurrences(occurrences, [{
            "occurrence_id": "licence", "evidence_id": "candidate-licence",
            "support_status": "supported", "reviewed": True,
        }]))
        assert coverage["required"]["total"] == 1
        assert coverage["required"]["supported"] == (1 if operator == "OR" else 0)


def test_scoped_grounded_cache_rejects_source_or_operator_degradation(monkeypatch, tmp_path):
    from fitcv import enrich

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "jobs.sqlite3"))
    first, other = "a Class B driving licence", "a field qualification"
    quote = f"Must hold {first} and {other}."
    job = {"job_url": "https://example.test/driver", "title": "Field worker", "description": quote}
    grounded = _parsed_job(quote, [
        {"occurrence_id": "choice", "value": quote, "source_text": quote,
         "compound_operator": "AND", "child_occurrence_ids": ["licence", "qualification"]},
        {"occurrence_id": "licence", "value": first, "source_text": first},
        {"occurrence_id": "qualification", "value": other, "source_text": other},
    ], responsibilities=["Drive to site"])
    changed = {**job, "description": quote.replace("hold ", "hold  ")}
    fingerprint = enrich.build_raw_job_fingerprint(job)["fingerprint"]
    assert fingerprint == enrich.build_raw_job_fingerprint(changed)["fingerprint"]

    def reuse(sources):
        return enrich.lookup_reusable_structured_jobs(
            sources, {}, raw_job_fingerprints={job["job_url"]: fingerprint},
            enrich_contract_fingerprint="probe-v1",
        )

    grounded.update(raw_job_fingerprint=fingerprint, enrich_contract_fingerprint="probe-v1")
    assert enrich.load_structured_jobs([grounded], {}) == 1
    assert job["job_url"] in reuse([job])
    assert not reuse([changed])

    outdated_clauses = [
        {**row, "compound_operator": "OR"} if row["occurrence_id"] == "choice" else row
        for row in grounded["mandatory_clauses"]
    ]
    assert enrich.load_structured_jobs([{**grounded, "mandatory_clauses": outdated_clauses}], {}) == 1
    assert not reuse([job])

    assert enrich.load_structured_jobs([{**grounded, "mandatory_clauses": []}], {}) == 1
    assert job["job_url"] in reuse([changed])


@pytest.mark.parametrize("old_nl,new_nl", [("\n", "\r\n"), ("\r\n", "\n")])
def test_grounded_cache_rebases_newline_encoding_without_moving_repeated_quote(monkeypatch, tmp_path, old_nl, new_nl):
    from fitcv import enrich

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "jobs.sqlite3"))
    base = "Requirements:\nClass B driving licence\nNotes:\nClass B driving licence"
    old, new = (base.replace("\n", ending) for ending in (old_nl, new_nl))
    phrase = "Class B driving licence"
    quote = f"Notes:{old_nl}{phrase}"
    quote_start, phrase_start = old.index(quote), old.rindex(phrase)
    grounded = _parsed_job(old, [
        {"occurrence_id": "repeated", "value": phrase, "source_text": phrase,
         "source_start": phrase_start, "source_end": phrase_start + len(phrase)},
        {"occurrence_id": "multiline", "value": "A verified citation", "source_text": quote,
         "source_start": quote_start, "source_end": quote_start + len(quote)},
    ], responsibilities=["Drive to site"])
    assert all(row["source_grounding"] == "verified" for row in grounded["mandatory_clauses"])
    url = grounded["job_url"]
    job = {"job_url": url, "title": grounded["title"], "description": new}
    fingerprint = enrich.build_raw_job_fingerprint(job)["fingerprint"]
    grounded.update(raw_job_fingerprint=fingerprint, enrich_contract_fingerprint="probe-v1")
    assert enrich.load_structured_jobs([grounded], {}) == 1

    def reuse():
        return enrich.lookup_reusable_structured_jobs(
            [job], {}, raw_job_fingerprints={url: fingerprint},
            enrich_contract_fingerprint="probe-v1",
        )

    cached = reuse()[url]
    spans = {row["occurrence_id"]: row["source_spans"][0] for row in cached["mandatory_clauses"]}
    assert spans["repeated"]["start"] == new.rindex(phrase) != new.index(phrase)
    assert spans["multiline"]["text"] == f"Notes:{new_nl}{phrase}"
    for span in spans.values():
        assert new[span["start"]:span["end"]] == span["text"]

    # Do not let a bad saved offset silently select a different occurrence.
    bad = grounded["mandatory_clauses"][0]["source_spans"][0]
    bad["start"] -= 1
    bad["end"] -= 1
    assert enrich.load_structured_jobs([grounded], {}) == 1
    assert not reuse()


def test_newline_rebase_rejects_legacy_offset_inside_a_different_word():
    from fitcv import enrich

    source = "Requirements:\nR"
    legacy = {"mandatory_clauses": [{
        "source_grounding": "verified",
        "source_spans": [{"source_field": "description", "text": "R", "start": 0, "end": 1}],
    }]}
    assert enrich._rebase_grounded_cache_newlines(legacy, source, source.replace("\n", "\r\n")) is None


@pytest.mark.parametrize(("gaps", "operator", "verified"), [
    ((" and ", ", "), "AND", False),
    ((" or ", ", "), "OR", False),
    ((", ", " and "), "AND", True),
    ((", ", ", and "), "AND", True),
    ((", ", ", or "), "OR", True),
    ((" und ", " und "), "AND", True),
    ((" ", " and "), "AND", False),
    ((", ", ", "), "AND", False),
])
def test_three_child_connector_list_grounding(gaps, operator, verified):
    children = ("a driving licence", "a field qualification", "a safety certificate")
    quote = f"Must hold {children[0]}{gaps[0]}{children[1]}{gaps[1]}{children[2]}."
    job = _parsed_job(quote, [
        {"occurrence_id": "group", "value": quote, "source_text": quote,
         "compound_operator": operator, "child_occurrence_ids": ["one", "two", "three"]},
        *[
            {"occurrence_id": identity, "value": child, "source_text": child}
            for identity, child in zip(("one", "two", "three"), children, strict=True)
        ],
    ], qualifications=list(children))
    assert {row["source_grounding"] for row in job["mandatory_clauses"]} == {
        "verified" if verified else "unverified"
    }
    assert any(row.required for row in build_requirement_occurrences(job)) is verified


def test_unspaced_ampersand_does_not_split_an_abbreviation():
    from fitcv.enrich import _source_compound_operator

    assert _source_compound_operator("R&D", [(0, 1), (2, 3)]) is None


def test_prompt_distinguishes_literal_child_quotes_from_normalized_values():
    from fitcv.enrich import build_extraction_prompt

    quote = "Bachelor's or Master's degree in engineering"
    prompt = build_extraction_prompt(quote, {})
    assert "non-overlapping substring of the parent's source_text" in prompt
    assert "put expanded wording in value, not source_text" in prompt

    job = _parsed_job(quote, [
        {"occurrence_id": "degree", "value": quote, "source_text": quote,
         "compound_operator": "OR", "child_occurrence_ids": ["bachelor", "master"]},
        {"occurrence_id": "bachelor", "value": "Bachelor's degree in engineering", "source_text": "Bachelor's"},
        {"occurrence_id": "master", "value": "Master's degree in engineering", "source_text": "Master's degree in engineering"},
    ])
    assert all(record["source_grounding"] == "verified" for record in job["mandatory_clauses"])


@pytest.mark.parametrize(("connector", "expected"), [("- und ", "AND"), ("- oder ", "OR"), (" - ", None)])
def test_german_elided_suffix_preserves_explicit_coordination(connector, expected):
    from fitcv.enrich import _source_compound_operator

    first, second = "Deutsch", "Englischkenntnisse"
    source = f"{first}{connector}{second}"
    assert _source_compound_operator(source, [(0, len(first)), (len(first + connector), len(source))]) == expected
