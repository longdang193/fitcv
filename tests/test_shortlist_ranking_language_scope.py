"""Ranking-only language proof remains separate from candidate coverage."""

from copy import deepcopy

import pytest

from fitcv.fit_factors import evaluate_language_fit, project_factor_evaluation
from fitcv.pipeline_stage_runner import _stage5_evidence_payload
from fitcv.shortlist_selection import build_requirement_aware_rows, select_requirement_aware_jobs

NORMALIZATION = {
    "met": 1.0, "unmet": 0.0, "unknown_value": 0.5, "not_applicable_value": 0.5,
    "requirement_weights": {"required": 1.0, "preferred": 0.5, "unspecified": 0.5},
}


def _language(language, level, quote, modality="required"):
    return {"language": language, "expected_level": level, "requirement_type": modality,
            "extraction_status": "complete", "evidence": [{"source_field": "description", "text": quote}]}


def _clause(quote, source, wording=None, **extra):
    at = source.index(quote)
    return {
        "clause_id": "lang-1", "occurrence_id": "lang-1", "clause_type": "language_requirement",
        "source_grounding": "verified", "required": True, "value": wording or quote,
        "source_spans": [{"source_field": "description", "text": quote, "start": at, "end": at + len(quote)}],
        **extra,
    }


def _attach_factor(job, level="b1", *, mode="ranking_only", capabilities=None):
    context = {"language_capabilities": capabilities or [{"language": "German", "level": level}],
               "language_inventory_status": "complete"}
    evaluation = evaluate_language_fit(job["language_requirements"], context, NORMALIZATION)
    job["fit_factor_results"] = {
        "language_fit": project_factor_evaluation(evaluation, {"mode": mode, "normalization": NORMALIZATION},
                                                   policy_version="eligibility-v1")
    }
    return job


def _job(level="b1"):
    source = "Required: German B2.\nPython is used for analysis."
    return _attach_factor({
        "job_url": "https://example.test/jobs/a", "title": "Analytics Intern",
        "description_cleaned": source,
        "required_skills": ["Python"],
        "language_requirements": [_language("German", "b2", "German B2")],
        "mandatory_clauses": [_clause("German B2", source, qualifiers={"language": "German", "expected_level": "b2"})],
    }, level)


def _coverage(job):
    return build_requirement_aware_rows([job])[0]["coverage"]


def test_exact_aliases_delegate_once_without_core_proof_or_additional_language_gap():
    job = _job()
    original_factor = deepcopy(job["fit_factor_results"])
    coverage = _coverage(job)
    assert coverage["required"]["total"] == 1
    assert coverage["required"]["unknown"] == 1
    assert coverage["confirmed_critical_gaps"] == 0
    scoped = coverage["ranking_only_language"]
    assert len(scoped) == 1 and scoped[0]["truth"] == "unmet"
    assert scoped[0]["language"] == "German"
    assert len(scoped[0]["occurrences"]) == 2  # typed plus flat, same source and qualifier
    assert {row["state"] for row in coverage["states"] if row["category"] == "ranking_only_language"} == {"U"}
    assert all(not row["evidence_ids"] for row in coverage["states"] if row["category"] == "ranking_only_language")
    row = {**job, "coverage": coverage}
    _, _, gaps, unknowns, _ = _stage5_evidence_payload(row, [])
    assert not gaps and len(unknowns) == 1
    assert job["fit_factor_results"] == original_factor
    assert job["fit_factor_results"]["language_fit"]["eligibility_decision"] == "retain"


def test_language_met_vs_unmet_leaves_core_scores_and_admission_identical():
    first = _job("b1")
    second = _job("c1")
    a, b = [build_requirement_aware_rows([job])[0] for job in (first, second)]
    assert a["coverage"]["required"] == b["coverage"]["required"]
    assert a["coverage"]["ranking_only_language"][0]["truth"] == "unmet"
    assert b["coverage"]["ranking_only_language"][0]["truth"] == "met"
    for row in (a, b):
        result = select_requirement_aware_jobs([row], capacity=1)
        assert result["rows"][0]["admitted"] is True


@pytest.mark.parametrize("change", ["different_level", "different_span", "unverified", "compound", "extra_qualifier", "mixed", "negated"])
def test_nonidentical_or_mixed_typed_clauses_remain_core_unknown(change):
    job = _job()
    clause = job["mandatory_clauses"][0]
    if change == "different_level":
        clause["value"] = "German C1"
    elif change == "different_span":
        clause["source_spans"][0]["start"] += 1
    elif change == "unverified":
        # Explicit unknown grounding remains a structural obligation.
        clause["source_grounding"] = "unknown"
    elif change == "compound":
        clause["compound_operator"] = "AND"
        clause["child_occurrence_ids"] = ["child"]
        job["mandatory_clauses"].append(_clause("German B2", job["description_cleaned"],
            clause_id="child", occurrence_id="child", compound_child=True))
    elif change == "extra_qualifier":
        clause["qualifiers"]["certificate"] = True
    elif change == "mixed":
        clause["value"] = "German B2 and Python"
    elif change == "negated":
        clause["value"] = "German B2 is not required"
    coverage = _coverage(job)
    state = next(s for s in coverage["states"] if s["occurrence_id"] == "lang-1")
    assert state["category"] == "required" and state["state"] == "U"


def test_changed_factor_quote_cannot_delegate_even_if_name_and_level_match():
    job = _job()
    factor = job["fit_factor_results"]["language_fit"]
    factor["evaluation"]["evidence"]["requirements"][0]["evidence"][0]["text"] = "German B2 was not in this source"
    coverage = _coverage(job)
    assert "ranking_only_language" not in coverage


def test_duplicate_ambiguous_raw_language_requirements_not_grouped_by_name_only():
    job = _job()
    job["description_cleaned"] += "\nGerman C1"
    job["language_requirements"].append(_language("German", "c1", "German C1"))
    coverage = _coverage(job)
    assert all(row["category"] != "ranking_only_language" for row in coverage["states"]
               if row["source_requirement_id"] == "language")


def test_disabled_and_gate_modes_keep_original_coverage_contract():
    for mode in ("disabled", "gate_required"):
        job = _attach_factor(_job(), mode=mode)
        assert "ranking_only_language" not in _coverage(job)


def test_distinct_language_or_group_counts_once_and_optional_stays_preferred():
    quote = "French or Spanish B2"
    source = f"{quote}. English is preferred."
    job = {
        "job_url": "https://example.test/jobs/a", "description_cleaned": source,
        "language_requirements": [
            _language("French", "b2", quote), _language("Spanish", "b2", quote),
            _language("English", "unspecified", "English is preferred", "preferred"),
        ],
    }
    _attach_factor(job, capabilities=[{"language": "French", "level": "b2"}, {"language": "English", "level": "b1"}])
    coverage = _coverage(job)
    assert len(coverage["ranking_only_language"]) == 2
    group = next(row for row in coverage["ranking_only_language"] if row["requirement_type"] == "required")
    assert group["truth"] == "met" and len(group["occurrences"]) == 2
    assert len(group["members"]) == 2
    preferred = next(row for row in coverage["ranking_only_language"] if row["requirement_type"] == "preferred")
    assert len(preferred["occurrences"]) == 1 and preferred["occurrences"][0]["source_category"] == "preferred"
    assert coverage["required"]["total"] == coverage["preferred"]["total"] == 0


def test_attested_cefr_range_delegates_typed_and_flat_aliases_once():
    job = _job()
    source = "Required: German B2/C1.\nPython is used for analysis."
    job.update(description_cleaned=source, language_requirements=[_language("German", "b2", "German B2/C1")],
               mandatory_clauses=[_clause("German B2/C1", source, qualifiers={"language": "German", "expected_level": "b2"})])
    _attach_factor(job)
    coverage = _coverage(job)
    assert coverage["required"]["total"] == 1
    assert len(coverage["ranking_only_language"][0]["occurrences"]) == 2


@pytest.mark.parametrize("source", ["No German B2 required.", "German B2 certificate and Python are required.",
    "German B2 is not required.", "German B2 or Python is required.", "Optional: German B2."])
def test_source_context_must_attest_complete_positive_language_requirement(source):
    job = _job()
    job.update(description_cleaned=source, mandatory_clauses=[_clause("German B2", source)])
    _attach_factor(job)
    coverage = _coverage(job)
    assert "ranking_only_language" not in coverage
    assert next(row for row in coverage["states"] if row["occurrence_id"] == "lang-1")["category"] == "required"


def test_stage5_language_proof_filtered_by_occurrence_not_shared_evidence_id():
    job = _job()
    coverage = _coverage(job)
    lang = next(row for row in coverage["states"] if row["occurrence_id"] == "lang-1")
    core = next(row for row in coverage["states"] if row["category"] == "required")
    ref = {"evidence_id": "shared", "content_hash": "hash", "support_status": "supported", "qualifier_status": "supported"}
    evidence = [{**ref, "occurrence_id": lang["occurrence_id"], "requirement_id": lang["occurrence_id"]},
                {**ref, "occurrence_id": core["occurrence_id"], "requirement_id": core["occurrence_id"]},
                {**ref, "evidence_id": "language-only", "requirement_id": lang["occurrence_id"]}]
    actual, qualifiers, _, _, projected = _stage5_evidence_payload({**job, "coverage": coverage}, evidence)
    assert actual == [evidence[1]] and qualifiers == [evidence[1]]
    assert [r["occurrence_id"] for r in projected["evidence_manifest"]["references"]] == [core["occurrence_id"]]


@pytest.mark.parametrize("range_wording", ["German B2 or C1", "German B2-C1", "German B2 to C1"])
def test_attested_range_connectors_are_not_independent_or_alternatives(range_wording):
    source = f"Required: {range_wording}."
    job = _job()
    job.update(description_cleaned=source, language_requirements=[_language("German", "b2", range_wording)],
               mandatory_clauses=[_clause(range_wording, source, qualifiers={"language": "German", "expected_level": "b2"})])
    _attach_factor(job)
    assert _coverage(job)["required"]["total"] == 1


def test_coordinated_language_only_context_keeps_distinct_levels():
    source = "German B2 and English C1."
    job = _job()
    job.update(description_cleaned=source, language_requirements=[_language("German", "b2", "German B2"), _language("English", "c1", "English C1")],
               mandatory_clauses=[_clause("German B2", source)])
    _attach_factor(job)
    cov = _coverage(job)
    assert len(cov["ranking_only_language"]) == 2
    assert cov["required"]["total"] == 1


def test_clipped_qualifier_level_different_range_or_optional_heading_remain_unresolved():
    for source in ("German B2/C1 required.", "German B2 plus a certificate.", "Preferred:\n- English\n- German B2."):
        job = _job()
        job.update(description_cleaned=source, mandatory_clauses=[_clause("German B2", source)])
        _attach_factor(job)
        assert "ranking_only_language" not in _coverage(job)


def test_production_shortlist_and_handoff_filter_legacy_language_proof(monkeypatch):
    from fitcv.contracts import build_stage_6_to_7_handoff
    from fitcv import pipeline_stage_runner as runner
    job = _job()
    core = next(row for row in _coverage(job)["states"] if row["category"] == "required")
    lang_ref = {"occurrence_id": "lang-1", "requirement_id": "lang-1", "evidence_id": "shared", "content_hash": "hash", "support_status": "supported", "qualifier_status": "supported"}
    core_ref = {**lang_ref, "occurrence_id": core["occurrence_id"], "requirement_id": core["occurrence_id"]}
    job["requirement_coverage"] = [lang_ref, core_ref]
    job["evidence"] = [lang_ref, core_ref]
    job["requirement_qualifiers"] = [lang_ref, core_ref]
    monkeypatch.setattr(runner, "build_evidence_projection", lambda profile: {"items": [], "fingerprint": "projection"})
    monkeypatch.setattr(runner, "retrieve_evidence_bundle", lambda *a, **k: {"assessment_candidates": [
        {"evidence_id": "shared", "content_hash": "hash", "requirement_assessments": {
            oid: {"qualified_support": True, "canonical_match": True, "qualifier_status": "supported"}
            for oid in ("lang-1", core["occurrence_id"])}}]})
    admitted, *_ = runner._execute_requirement_aware_shortlist_stage(run_id="scope-review", state={}, profile={"revision": "profile"},
        passed_jobs=[job], config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}}, reporter=None, pipeline_store=object(), persist=False)
    row = admitted[0]
    for key in ("stage5_evidence", "requirement_coverage", "evidence", "requirement_qualifiers", "qualifiers"):
        if key in {"stage5_evidence", "qualifiers"}:
            assert row[key]
        assert all(item["occurrence_id"] == core["occurrence_id"] for item in row.get(key, [])), (key, row.get(key))
    handoff = build_stage_6_to_7_handoff(row)
    assert all(item["occurrence_id"] == core["occurrence_id"] for item in handoff["stage5_evidence"])
    assert all(ref["occurrence_id"] == core["occurrence_id"] for ref in handoff["clause_coverage"]["evidence_manifest"]["references"])
    # Explicit filtered empties must not fall through to legacy source proof.
    empty = build_stage_6_to_7_handoff({**row, "stage5_evidence": [], "qualifiers": [], "gaps": [],
                                      "evidence": [lang_ref], "requirement_qualifiers": [lang_ref], "requirement_gaps": [lang_ref]})
    assert empty["stage5_evidence"] == empty["qualifiers"] == empty["gaps"] == []


def test_positive_and_enumeration_is_independent_but_not_negated_or_wrapped():
    good = "Python and German B2."
    job = _job()
    job.update(description_cleaned=good, mandatory_clauses=[_clause("German B2", good)])
    _attach_factor(job)
    assert _coverage(job)["required"]["total"] == 1
    for source in ("No Python and German B2 required.", "German B2\ncertificate and Python required.", "German B2\nor Python required."):
        job.update(description_cleaned=source, mandatory_clauses=[_clause("German B2", source)])
        _attach_factor(job)
        assert "ranking_only_language" not in _coverage(job)


def test_soft_wrapped_left_negation_and_bare_optional_section_do_not_delegate():
    for source in ("No\nGerman B2 required.", "Preferred skills:\nSQL\nGerman B2.", "Optional qualifications:\n- SQL.\n- German B2."):
        job = _job()
        job.update(description_cleaned=source, mandatory_clauses=[_clause("German B2", source)])
        _attach_factor(job)
        assert "ranking_only_language" not in _coverage(job)
    source = "Preferred skills:\nSQL\nRequired skills:\nGerman B2."
    job = _job()
    job.update(description_cleaned=source, mandatory_clauses=[_clause("German B2", source)])
    _attach_factor(job)
    assert _coverage(job)["ranking_only_language"]


@pytest.mark.parametrize("factor_quote,clause_quote", [("Fluency in English.", "Fluency in English"), ("Fluency in English", "Fluency in English.")])
def test_exact_language_witness_with_optional_terminal_period(factor_quote, clause_quote):
    # Live December 29 Edwards Lifesciences posting: both quotes refer to
    # the exact same source occurrence and the same frozen language factor.
    source = "What you'll need (Required):\nFluency in English.\nWhat else we look for (Preferred):\nMarketing."
    job = _attach_factor({"job_url": "https://example.test/jobs/portfolio", "description_cleaned": source,
        "required_skills": ["Python"], "language_requirements": [_language("English", "unspecified", factor_quote)],
        "mandatory_clauses": [_clause(clause_quote, source, wording="Fluency in English")]},
        capabilities=[{"language": "English", "level": "c1"}])
    coverage = _coverage(job)
    assert coverage["required"]["total"] == 1
    assert len(coverage["ranking_only_language"][0]["occurrences"]) == 2
    assert coverage["ranking_only_language"][0]["truth"] == "met"


@pytest.mark.parametrize(("source", "quote", "wording", "expected"), [
    ("Du hast sehr gute Deutschkenntnisse (mind. C1) in Wort und Schrift",
     "sehr gute Deutschkenntnisse (mind. C1) in Wort und Schrift",
     "Sehr gute Deutschkenntnisse mindestens auf C1-Niveau in Wort und Schrift", "c1"),
    ("F\u00fcr die T\u00e4tigkeit im Verkauf sind gute Deutschkenntnisse (mindestens Sprachniveau B1) erforderlich, "
     "um eine reibungslose Kommunikation mit Kund:innen sicherzustellen.",
     "gute Deutschkenntnisse (mindestens Sprachniveau B1) erforderlich",
     "Gute Deutschkenntnisse mindestens auf Sprachniveau B1", "b1"),
])
def test_real_german_proficiency_grammar_does_not_duplicate_ranking_core(source, quote, wording, expected):
    job = _attach_factor({
        "job_url": "https://example.test/jobs/german-context",
        "description_cleaned": source,
        "mandatory_clauses": [_clause(quote, source, wording=wording)],
        "language_requirements": [_language("German", expected, quote)],
    }, "b1")
    coverage = _coverage(job)
    assert coverage["required"]["total"] == 0
    assert len(coverage["ranking_only_language"][0]["occurrences"]) == 2


def test_separate_required_english_and_preferred_german_same_clause():
    required = "Fluency in written and spoken English"
    preferred = "German language skills as an advantage"
    source = f"{required}, with {preferred}"
    job = _attach_factor({
        "job_url": "https://example.test/jobs/english",
        "description_cleaned": source,
        "mandatory_clauses": [_clause(required, source)],
        "language_requirements": [_language("English", "unspecified", required),
                                  _language("German", "unspecified", preferred, "preferred")],
    }, capabilities=[{"language": "English", "level": "c1"}, {"language": "German", "level": "b1"}])
    coverage = _coverage(job)
    assert coverage["required"]["total"] == coverage["preferred"]["total"] == 0
    assert {(g["language"], g["requirement_type"]) for g in coverage["ranking_only_language"]} == {
        ("English", "required"), ("German", "preferred")}
    # An additional technical qualification may not be erased by that scope adapter.
    job["description_cleaned"] += " and Python is required"
    _attach_factor(job)
    assert _coverage(job)["required"]["total"] > 0


def test_shared_language_only_clause_delegates_both_frozen_factors_but_not_partial_witness():
    quote = "Sehr gute Deutsch- und Englischkenntnisse"
    job = _attach_factor({
        "job_url": "https://example.test/jobs/shared",
        "description_cleaned": quote,
        "mandatory_clauses": [_clause(quote, quote)],
        "language_requirements": [_language("German", "unspecified", quote),
                                  _language("English", "unspecified", quote)],
    }, capabilities=[{"language": "English", "level": "c1"}, {"language": "German", "level": "b1"}])
    coverage = _coverage(job)
    assert coverage["required"]["total"] == 0
    assert {g["language"] for g in coverage["ranking_only_language"]} == {"German", "English"}
    assert all(any(o["occurrence_id"] == "lang-1" for o in g["occurrences"])
               for g in coverage["ranking_only_language"])
    job["language_requirements"].pop()
    _attach_factor(job)
    assert next(row for row in _coverage(job)["states"] if row["occurrence_id"] == "lang-1")["category"] == "required"


@pytest.mark.parametrize(("quote", "wording", "languages"), [
    ("Fluent German and English", "Fluent German", ["German"]),
    ("Fluent German and English and Spanish", "Fluent German and English", ["German", "English"]),
])
def test_shared_witness_cannot_delegate_a_truncated_typed_language_clause(quote, wording, languages):
    job = _attach_factor({
        "job_url": "https://example.test/jobs/partial-language",
        "description_cleaned": quote,
        "mandatory_clauses": [_clause(quote, quote, wording=wording)],
        "language_requirements": [_language(name, "unspecified", quote) for name in languages],
    })
    state = next(row for row in _coverage(job)["states"] if row["occurrence_id"] == "lang-1")
    assert state["category"] == "required" and state["state"] == "U"
