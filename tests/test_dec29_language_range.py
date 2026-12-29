"""Regressions for source-attested language levels and compound requirements."""

import copy
from pathlib import Path

import pytest
import yaml

from fitcv.enrich import merge_scraped_and_enriched
from fitcv.contracts import is_suppressed_mandatory_alias, suppressed_mandatory_clause_aliases
from fitcv.fit_factors import (
    build_candidate_fit_context, compile_fit_factor_evaluator, evaluate_fit_factors,
    recover_ranking_language_factor,
)
from fitcv.language_requirements import attested_cefr_range_minimum
from fitcv.pipeline import build_ranking_features
from fitcv.ranking_contract import build_ranking_contract_context

ROOT = Path(__file__).resolve().parents[1]
ELIGIBILITY = yaml.safe_load(
    (ROOT / "config/policy/eligibility.yaml").read_text(encoding="utf-8")
)["eligibility_policy"]
RANKING = yaml.safe_load(
    (ROOT / "config/policy/ranking.yaml").read_text(encoding="utf-8")
)["ranking_policy"]


def requirement(quote, *, name="German", level="unspecified", kind="required"):
    return {"language": name, "expected_level": level, "requirement_type": kind,
            "extraction_status": "complete",
            "evidence": [{"source_field": "description", "text": quote}]}


def factors(requirements, german="B1", english="C1"):
    policy = copy.deepcopy(ELIGIBILITY)
    policy["factors"]["language_fit"]["mode"] = "ranking_only"
    profile = {"languages": [{"name": "German", "level": german},
                             {"name": "English", "level": english}]}
    context = build_candidate_fit_context(profile, valid_work_modes=[])
    fit = evaluate_fit_factors(actual_location={}, language_requirements=requirements,
                               candidate_context=context, eligibility_policy=policy)
    return fit, profile, policy


def test_attested_range_replays_ranking_entrypoint() -> None:
    quote = "Deutsch B2/C1"
    before = requirement(quote)
    merged = merge_scraped_and_enriched(
        {"job_url": "https://example.test/rv", "description": "Qualifikationen\n• Deutsch B2/C1\n\nZusätzliche Informationen"},
        {"language_requirements": [before]},
    )
    after = merged["language_requirements"]
    assert after[0]["expected_level"] == "b2"
    assert after[0]["extraction_status"] == "complete"
    assert after[0]["evidence"][0]["text"] == quote
    # Fresh and already-canonical persisted requirements both yield the fix.
    for requirements in ([before], after):
        # A model may also emit an unverified OR parent over levels
        # of German itself. It is not a mixed language/credential alternative.
        clauses = [
            {"occurrence_id": "lang-1", "value": "Deutschkenntnisse auf B2- oder C1-Niveau",
             "required": True, "source_grounding": "unverified", "compound_operator": "OR",
             "child_occurrence_ids": ["lang-1a", "lang-1b"],
             "source_spans": [{"source_field": "description", "text": quote, "start": 968, "end": 981}]},
        ]
        aliases = suppressed_mandatory_clause_aliases(clauses)
        assert not any(is_suppressed_mandatory_alias(req, aliases, language=True) for req in requirements)
        screened, profile, policy = factors(requirements)
        assert screened["eligibility_decision"] == "retain"
        evaluation = screened["fit_factor_results"]["language_fit"]["evaluation"]
        assert evaluation["reason_code"] == "language_required_unmet"
        assert evaluation["evidence"]["required_language_gap_fraction"] == 1
        config = {"eligibility_policy": policy, "ranking_policy": RANKING,
                  "ranking_contract": build_ranking_contract_context(
                      RANKING, eligibility_policy=policy, eligibility_policy_fingerprint="fixture"),
                  "valid_location_types": []}
        ranked = build_ranking_features(
            [{"job_url": "https://example.test/rv", "run_job_id": "fixture-range",
              "title": "Werkstudent (m/w/d)", "raw_job_fingerprint": "fixture",
              "language_requirements": requirements, **screened}],
            [{"run_job_id": "fixture-range", "ai_score": .62, "score_status": "valid"}],
            profile, config,
        )[0]
        assert ranked["baseline_fit"] == pytest.approx(.52)
        assert ranked["language_penalty"] == .1
        assert ranked["eligibility_decision"] == "retain"


@pytest.mark.parametrize("quote,minimum", [
    ("Deutsch B2/C1", "b2"),
    ("German C1/B2", "b2"),
    ("Deutsch auf B2-C1", "b2"),
    ("German B2 to C1", "b2"),
    ("German between B2 and C1", "b2"),
    ("Deutschkenntnisse zwischen B2 und C1", "b2"),
    ("German B2 or C1", "b2"),
    ("B2/C1 German", "b2"),
    ("German B1/B2/C1", "b1"),
    ("German B2/C1 and English C1", "b2"),
    ("German B2/C1 or English B2/C2", "b2"),
    ("German B2/C1 and B1 English", "b2"),
])
def test_attested_range_lower_bound(quote, minimum):
    assert attested_cefr_range_minimum(quote, "German") == minimum


@pytest.mark.parametrize("quote", [
    "German B2 and C1 English",
    "German B2 spoken, C1 written",
    "German B2/C1, C1 in German writing",
    "German B2/C1 no requirement",
    "German skills; English B2/C1",
    "German B2/C1 English",  # both names could own the range
    "German fluency",
    "German B2 or English C1",
    ["German B2/C1", "German C1"],
])
def test_ambiguous_ranges_are_not_invented(quote):
    assert attested_cefr_range_minimum(quote, "German") is None


@pytest.mark.parametrize("level", ["unspecified", "C1", "B2/C1"])
def test_enrichment_normalizes_only_attested_range(level):
    quote = "Deutsch B2/C1"
    merged = merge_scraped_and_enriched({"description": quote},
                                        {"language_requirements": [requirement(quote, level=level)]})
    assert merged["language_requirements"][0]["expected_level"] == "b2"
    assert merged["language_requirements"][0]["extraction_status"] == "complete"
    mismatch = merge_scraped_and_enriched({"description": "Deutsch erforderlich"},
                                          {"language_requirements": [requirement(quote, level=level)]})
    assert mismatch["language_requirements"][0]["expected_level"] == "unspecified"
    assert mismatch["language_requirements"][0]["extraction_status"] == "partial"


@pytest.mark.parametrize("quote,kind,german,gap", [
    ("German B1/B2", "required", "B1", 0),
    ("German B2/C1", "required", "B1", 1),
    ("German B2/C1", "required", "B2", 0),
    ("German B2/C1", "preferred", "B1", 0),
    ("German B2 spoken, C1 written", "required", "B1", 0),
])
def test_required_vs_preferred_and_ambiguous(quote, kind, german, gap):
    result, *_ = factors([requirement(quote, kind=kind)], german=german)
    assert result["eligibility_decision"] == "retain"
    eval_ = result["fit_factor_results"]["language_fit"]["evaluation"]
    assert eval_["evidence"]["required_language_gap_fraction"] == gap


@pytest.mark.parametrize("quote,english,expected_groups,gap", [
    ("German B2/C1 or English C1", "C1", 1, 0),
    ("German B2/C1 or English C1", "B1", 1, 1),
    ("German B2/C1 or C1 English", "C1", 1, 0),
    ("German B2/C1 and English C1", "C1", 2, .5),
    ("English C1 or German B2/C1", "C1", 1, 0),
])
def test_language_or_vs_and_with_level_range(quote, english, expected_groups, gap):
    requirements = [requirement(quote), requirement(quote, name="English")]
    result, *_ = factors(requirements, english=english)
    assert result["eligibility_decision"] == "retain"
    evidence = result["fit_factor_results"]["language_fit"]["evaluation"]["evidence"]
    assert evidence["required_group_count"] == expected_groups
    assert evidence["required_language_gap_fraction"] == gap


def test_unextracted_language_alternative_is_not_a_confirmed_gap():
    result, *_ = factors([requirement("German B2/C1 or English C1")])
    evaluation = result["fit_factor_results"]["language_fit"]["evaluation"]
    assert evaluation["status"] == "unknown"
    assert evaluation["evidence"]["required_language_gap_fraction"] == 0

@pytest.mark.parametrize("operator,gap", [("AND", .5), ("OR", 0.)])
def test_verified_typed_compound_is_recovered_only_for_ranking(operator, gap):
    quote = f"German B2/C1 {operator.lower()} English C1"
    requirements = [requirement(quote, level="b2"), requirement(quote, name="English", level="c1")]
    clauses = [
        {"occurrence_id": "parent", "value": quote, "required": True,
         "source_grounding": "verified", "compound_operator": operator,
         "child_occurrence_ids": ["lang-de", "lang-en"],
         "source_spans": [{"source_field": "description", "text": quote}]},
        *[
            {"occurrence_id": identifier, "value": text, "required": True,
             "source_grounding": "verified", "compound_child": True,
             "source_spans": [{"source_field": "description", "text": text}]}
            for identifier, text in (("lang-de", "German B2/C1"), ("lang-en", "English C1"))
        ],
    ]
    _, profile, policy = factors(requirements)
    context = build_candidate_fit_context(profile, valid_work_modes=[])
    aliases = suppressed_mandatory_clause_aliases(clauses)
    independent = [row for row in requirements if not is_suppressed_mandatory_alias(row, aliases, language=True)]
    assert independent == []
    screened = compile_fit_factor_evaluator(policy, context)(
        actual_location={}, language_requirements=independent, deferred_language_aliases=len(requirements)-len(independent))
    before = screened["fit_factor_results"]["language_fit"]
    assert before["evaluation"]["status"] == "unknown"
    recovered = recover_ranking_language_factor(before, requirements, clauses, context, policy)
    assert recovered["eligibility_decision"] == "retain"
    assert recovered["evaluation"]["evidence"]["required_language_gap_fraction"] == gap
    assert recovered["evaluation"]["evidence"]["restored_ranking_language_aliases"] == 2
    clauses[1]["source_grounding"] = "unverified"
    assert recover_ranking_language_factor(before, requirements, clauses, context, policy) is before

def test_range_alias_requires_exact_language_witness():
    quote = "German B2/C1 or degree in IT"
    # The German child is not an independent required language.
    clauses = [
        {"occurrence_id": "parent", "value": quote, "required": True,
         "source_grounding": "verified", "compound_operator": "OR",
         "child_occurrence_ids": ["lang-de", "degree"],
         "source_spans": [{"source_field": "description", "text": quote}]},
        {"occurrence_id": "lang-de", "value": "German B2/C1", "required": True,
         "source_grounding": "verified", "compound_child": True,
         "source_spans": [{"source_field": "description", "text": "German B2/C1"}]},
        {"occurrence_id": "degree", "value": "degree in IT", "required": True,
         "source_grounding": "verified", "compound_child": True,
         "source_spans": [{"source_field": "description", "text": "degree in IT"}]},
    ]
    req = requirement(quote, level="b2")
    aliases = suppressed_mandatory_clause_aliases(clauses)
    assert is_suppressed_mandatory_alias(req, aliases, language=True)
    assert not is_suppressed_mandatory_alias(requirement("German B2/C2", level="b2"), aliases, language=True)
    assert not is_suppressed_mandatory_alias(requirement("German B2/C1 unrelated", level="b2"), aliases, language=True)
    assert not is_suppressed_mandatory_alias(requirement(quote, level="b2", kind="preferred"), aliases, language=True)
    _, profile, policy = factors([req])
    context = build_candidate_fit_context(profile, valid_work_modes=[])
    screened = compile_fit_factor_evaluator(policy, context)(
        actual_location={}, language_requirements=[], deferred_language_aliases=1)
    before = screened["fit_factor_results"]["language_fit"]
    assert recover_ranking_language_factor(before, [req], clauses, context, policy) is before

@pytest.mark.parametrize("quote", ["German B2/C1 preferred", "Deutsch B2/C1 von Vorteil"])
def test_explicit_optionality_not_promoted_by_model(quote):
    req = requirement(quote, kind="required")
    merged = merge_scraped_and_enriched({"description": quote}, {"language_requirements": [req]})
    assert merged["language_requirements"][0]["requirement_type"] == "preferred"
    for row in [req, merged["language_requirements"][0]]:
        result, *_ = factors([row])
        evidence = result["fit_factor_results"]["language_fit"]["evaluation"]["evidence"]
        assert evidence["required_language_gap_fraction"] == 0
        assert evidence["required_group_count"] == 0


@pytest.mark.parametrize("quote", [
    "German B2/C1 essential; prior experience with Python preferred",
    "German B2/C1; Python preferred",
    "German B2/C1 and experience with Python preferred",
])
def test_unrelated_preference_does_not_downgrade_required_range(quote):
    req = requirement(quote, kind="required")
    merged = merge_scraped_and_enriched({"description": quote}, {"language_requirements": [req]})
    assert merged["language_requirements"][0]["requirement_type"] == "required"
    for row in [req, merged["language_requirements"][0]]:
        result, *_ = factors([row])
        assert result["fit_factor_results"]["language_fit"]["evaluation"]["evidence"]["required_language_gap_fraction"] == 1


def test_satisfied_extracted_language_alternative_remains_met():
    result, *_ = factors([requirement("German B2/C1 or English C1")], german="B2")
    evaluation = result["fit_factor_results"]["language_fit"]["evaluation"]
    assert evaluation["status"] == "pass"
    assert evaluation["evidence"]["required_language_gap_fraction"] == 0


@pytest.mark.parametrize("alternative,separate_quote,missing_peer", [
    ("German B2/C1 or English C1", False, False),
    ("German B2 or English C1", False, False),
    ("German B2/C1 or English C1", True, False),
    ("German B2/C1 or English C1", False, True),
    ("German B2/C1 or English C1", True, True),
])
def test_independent_mandatory_language_survives_disjunction(alternative, separate_quote, missing_peer):
    independent = "German B2 required for client contact"
    description = f"{alternative}; {independent}"
    german = requirement(alternative if separate_quote else description, level="b2")
    if separate_quote:
        german["evidence"].append({"source_field": "description", "text": independent})
    rows = [german]
    if not missing_peer:
        rows.append(requirement(alternative if separate_quote else description, name="English", level="c1"))
    canonical = merge_scraped_and_enriched({"description": description}, {"language_requirements": rows})["language_requirements"]
    assert all("alternative_group_id" not in row for row in canonical)
    screened, profile, policy = factors(canonical)
    assert screened["eligibility_decision"] == "retain"
    eval_ = screened["fit_factor_results"]["language_fit"]["evaluation"]
    gap = 1.0 if missing_peer else 0.5
    assert eval_["status"] == "fail"
    assert eval_["evidence"]["required_language_gap_fraction"] == gap
    config = {"eligibility_policy": policy, "ranking_policy": RANKING,
              "ranking_contract": build_ranking_contract_context(
                  RANKING, eligibility_policy=policy, eligibility_policy_fingerprint="fixture"),
              "valid_location_types": []}
    ranked = build_ranking_features(
        [{"job_url": "https://example.test/independent-language", "run_job_id": "fixture-independent",
          "title": "Data Intern", "raw_job_fingerprint": "fixture",
          "language_requirements": canonical, **screened}],
        [{"run_job_id": "fixture-independent", "ai_score": .62, "score_status": "valid"}],
        profile, config,
    )[0]
    assert ranked["language_penalty"] == pytest.approx(.1 * gap)
    assert ranked["baseline_fit"] == pytest.approx(.62 - .1 * gap)
    assert ranked["eligibility_decision"] == "retain"


def test_independent_english_does_not_make_german_disjunct_mandatory():
    quote = "German B2/C1 or English C1; English C1 required for customer contact"
    result, *_ = factors([requirement(quote), requirement(quote, name="English")])
    evidence = result["fit_factor_results"]["language_fit"]["evaluation"]["evidence"]
    assert evidence["required_language_gap_fraction"] == 0
