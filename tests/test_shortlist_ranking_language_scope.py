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
