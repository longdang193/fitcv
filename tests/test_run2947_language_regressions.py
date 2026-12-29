"""Run 2947ef77 language-ranking regression fixtures (public JD wording only)."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from fitcv.enrich import merge_scraped_and_enriched
from fitcv.fit_factors import (
    build_candidate_fit_context,
    evaluate_language_fit,
    project_factor_evaluation,
    ranking_language_alias_projection,
)
from fitcv.language_requirements import explicit_language_level, qualitative_language_level
from fitcv.pipeline import build_ranking_features
from fitcv.ranking_contract import build_ranking_contract_context

ROOT = Path(__file__).resolve().parents[1]
POLICY = yaml.safe_load((ROOT / "config/policy/eligibility.yaml").read_text(encoding="utf-8"))["eligibility_policy"]
RANKING = yaml.safe_load((ROOT / "config/policy/ranking.yaml").read_text(encoding="utf-8"))["ranking_policy"]
PROFILE = {"languages": [{"name": "English", "level": "C1"}, {"name": "German", "level": "B1"}]}


def _requirement(language, quote, level="unspecified"):
    return {"language": language, "expected_level": level, "requirement_type": "required",
            "extraction_status": "complete", "evidence": [{"source_field": "description", "text": quote}]}


def _saved_compound(quote, english_quote, german_quote, english_child, german_child):
    start = 100

    def span(text):
        offset = start + quote.index(text)
        return {"source_field": "description", "text": text, "start": offset, "end": offset + len(text)}

    requirements = [_requirement("English", english_quote), _requirement("German", german_quote)]
    clauses = [
        {"occurrence_id": "parent", "value": "Fluent German and English", "required": True,
         "source_grounding": "verified", "compound_operator": "AND", "child_occurrence_ids": ["de", "en"],
         "source_spans": [span(quote)]},
        {"occurrence_id": "de", "value": "Fließende Deutschkenntnisse", "required": True,
         "source_grounding": "verified", "compound_child": True, "source_spans": [span(german_child)]},
        {"occurrence_id": "en", "value": "Fließende Englischkenntnisse", "required": True,
         "source_grounding": "verified", "compound_child": True, "source_spans": [span(english_child)]},
    ]
    return requirements, clauses


GOOD_BANK = "Du sprichst fließend Deutsch und English"


@pytest.mark.parametrize(("quote", "english_quote", "german_quote", "english_child", "german_child"), [
    (GOOD_BANK, GOOD_BANK, "Du sprichst fließend Deutsch", "English", "fließend Deutsch"),
    ("You speak fluent English and German.", "You speak fluent English", "You speak fluent English and German.",
     "fluent English", "German"),
    ("Fluent German and English, both written and spoken", "Fluent German and English, both written and spoken",
     "Fluent German and English, both written and spoken", "English", "Fluent German"),
])
def test_mixed_retained_and_deferred_verified_and_restores_both_languages(
        quote, english_quote, german_quote, english_child, german_child):
    requirements, clauses = _saved_compound(quote, english_quote, german_quote, english_child, german_child)
    retained, deferred = ranking_language_alias_projection(requirements, clauses)
    assert retained == requirements
    assert deferred == 0


def test_good_bank_saved_ranking_replay_does_not_double_language_gap():
    # The persisted Good Bank German quote is the verb-inclusive prefix, not
    # identical to the child span. The English quote is the complete parent.
    requirements, clauses = _saved_compound(
        GOOD_BANK, GOOD_BANK, "Du sprichst fließend Deutsch", "English", "fließend Deutsch"
    )
    ctx = build_candidate_fit_context(PROFILE, valid_work_modes=[])
    normalization = POLICY["factors"]["language_fit"]["normalization"]
    screened = evaluate_language_fit([requirements[1]], ctx, normalization, deferred_language_aliases=1)
    before = dict(project_factor_evaluation(screened, POLICY["factors"]["language_fit"], policy_version="eligibility-v1"))
    config = {"eligibility_policy": POLICY, "ranking_policy": RANKING, "valid_location_types": [],
              "ranking_contract": build_ranking_contract_context(
                  RANKING, eligibility_policy=POLICY, eligibility_policy_fingerprint="fixture")}
    job = {"title": "Qualitätsmanagement - Pflichtpraktikum", "job_url": "https://example.test/good-bank",
           "run_job_id": "public-fixture", "raw_job_fingerprint": "fixture",
           "language_requirements": requirements, "mandatory_clauses": clauses,
           "eligibility_decision": "retain", "fit_factor_results": {"language_fit": before}}
    out = build_ranking_features(
        [job], [{"run_job_id": "public-fixture", "ai_score": .43, "score_status": "valid"}], PROFILE, config
    )[0]
    assert out["ai_score"] == .43
    assert out["language_penalty"] == .05
    assert out["baseline_fit"] == pytest.approx(.38)
    assert out["eligibility_decision"] == "retain"
    assert before["evaluation"]["evidence"]["required_language_gap_fraction"] == 1.


@pytest.mark.parametrize("mutation", ["outside_child", "outside_suppressed_child", "unexpected_source", "mixed_scope", "unverified",
                                       "partial", "independent_witness", "or"])
def test_mixed_restore_only_for_attested_and_scope(mutation):
    quote = GOOD_BANK
    if mutation == "mixed_scope":
        quote += " und Python"
    requirements, clauses = _saved_compound(
        quote, quote, "Du sprichst fließend Deutsch", "English", "fließend Deutsch"
    )
    if mutation == "outside_child":
        clauses[1]["source_spans"][0]["start"] += 200
        clauses[1]["source_spans"][0]["end"] += 200
    elif mutation == "outside_suppressed_child":
        clauses[2]["source_spans"][0]["start"] += 200
        clauses[2]["source_spans"][0]["end"] += 200
    elif mutation == "unexpected_source":
        clauses[1]["source_spans"][0]["source_field"] = "title"
    elif mutation == "unverified":
        clauses[1]["source_grounding"] = "unverified"
    elif mutation == "partial":
        requirements[1]["extraction_status"] = "partial"
    elif mutation == "independent_witness":
        requirements[1]["evidence"].append({"source_field": "description", "text": "Deutsch B2 separat"})
    elif mutation == "or":
        clauses[0]["compound_operator"] = "OR"
    retained, deferred = ranking_language_alias_projection(requirements, clauses)
    assert retained == [requirements[1]]
    assert deferred == 1


def test_ampersand_coordinates_shared_language_proficiency():
    quote = "Gute Deutsch- & Englischkenntnisse"
    assert qualitative_language_level(quote, "German") == "good"
    assert qualitative_language_level(quote, "English") == "good"
    assert qualitative_language_level("Sehr gute Deutsch- & gute Englischkenntnisse", "English") == "good"
    ctx = build_candidate_fit_context(PROFILE, valid_work_modes=[])
    requirements = [_requirement("English", quote), _requirement("German", quote)]
    result = evaluate_language_fit(requirements, ctx, POLICY["factors"]["language_fit"]["normalization"])
    assert [r["truth"] for r in result["evidence"]["requirements"]] == ["met", "unknown"]
    assert result["evidence"]["required_language_gap_fraction"] == 0.0


def test_bounded_source_typo_attests_english_b2_for_fresh_enrichment():
    quote = "gute Englischkenntinsse (mind. B2)"
    assert explicit_language_level(quote, "English", "b2")
    assert qualitative_language_level(quote, "English") == "good"
    assert not explicit_language_level("gute Englischkenntinssssse (mind. B2)", "English", "b2")
    assert not explicit_language_level("gute Englischkenntinsse; Deutsch C1", "English", "c1")
    assert explicit_language_level(
        "Sehr gute Deutschkenntnisse (mind. C1), gute Englischkenntinsse (mind. B2)", "English", "b2"
    )
    merged = merge_scraped_and_enriched(
        {"job_url": "https://example.test/tchibo", "description": quote},
        {"language_requirements": [_requirement("English", quote, "b2")]},
    )
    assert merged["language_requirements"][0]["expected_level"] == "b2"
    assert merged["language_requirements"][0]["extraction_status"] == "complete"
    assert merged["language_requirements"][0]["evidence"][0]["text"] == quote



def test_ampersand_expands_exact_clipped_source_quote_on_enrichment():
    quote = "Gute Deutsch- & Englischkenntnisse"
    merged = merge_scraped_and_enriched(
        {"job_url": "https://example.test/biotronik", "description": quote},
        {"language_requirements": [_requirement("English", "Englischkenntnisse")]},
    )
    english = merged["language_requirements"][0]
    assert english["evidence"][0]["text"] == quote
    assert english["qualitative_level"] == "good"

@pytest.mark.parametrize(
    ("quote", "basic", "advanced"),
    [
        ("Basic English & German C1 required", "English", "German"),
        ("Basic German & English C1 (mandatory)", "German", "English"),
        ("Basic English and German C1 required", "English", "German"),
        ("Good English & German C1 required", "English", "German"),
    ],
)
def test_distinct_qualifications_do_not_share_peer_cefr(quote, basic, advanced):
    assert not explicit_language_level(quote, basic, "c1")
    assert explicit_language_level(quote, advanced, "c1")
    assert qualitative_language_level(quote, advanced) == "unspecified"
    ctx = build_candidate_fit_context(
        {"languages": [{"name": "English", "level": "B1"}, {"name": "German", "level": "B1"}]},
        valid_work_modes=[],
    )
    result = evaluate_language_fit(
        [_requirement(basic, quote), _requirement(advanced, quote)], ctx,
        POLICY["factors"]["language_fit"]["normalization"],
    )
    assert result["evidence"]["required_group_count"] == 2
    assert result["evidence"]["required_language_gap_fraction"] == .5


@pytest.mark.parametrize(
    ("quote", "fluent", "independent"),
    [
        ("Fluent English & German is optional", "English", "German"),
        ("Fluent German & English is optional", "German", "English"),
        ("Fluent English and German is optional", "English", "German"),
    ],
)
def test_singular_modality_prevents_inheriting_peer_qualifier(quote, fluent, independent):
    assert qualitative_language_level(quote, fluent) == "fluent"
    assert qualitative_language_level(quote, independent) == "unspecified"


def test_explicit_shared_coordination_remains_valid():
    for quote in ("German & English at C1 level", "German and English at C1 level"):
        assert explicit_language_level(quote, "German", "c1")
        assert explicit_language_level(quote, "English", "c1")
    assert qualitative_language_level("Fluent English & German required", "German") == "fluent"
    assert qualitative_language_level("Fluent English and German are required", "German") == "fluent"

def test_optional_peer_does_not_inherit_required_language_gap():
    quote = "Fluent English & German is optional"
    german = {**_requirement("German", quote), "requirement_type": "preferred"}
    ctx = build_candidate_fit_context(PROFILE, valid_work_modes=[])
    result = evaluate_language_fit(
        [_requirement("English", quote), german], ctx, POLICY["factors"]["language_fit"]["normalization"]
    )
    assert result["evidence"]["required_group_count"] == 1
    assert result["evidence"]["required_language_gap_fraction"] == 0.
    by_language = {row["language"]: row for row in result["evidence"]["requirements"]}
    assert by_language["German"]["truth"] == "met"
    assert by_language["German"]["qualitative_level"] == "unspecified"


def test_bliro_shared_qualification_retains_same_saved_language_gap():
    quote = "Very good German and English (C1 or above)."
    ctx = build_candidate_fit_context(PROFILE, valid_work_modes=[])
    result = evaluate_language_fit(
        [_requirement("English", quote, "c1"), _requirement("German", quote, "c1")],
        ctx, POLICY["factors"]["language_fit"]["normalization"],
    )
    assert result["evidence"]["required_group_count"] == 2
    assert result["evidence"]["required_language_gap_fraction"] == .5

def test_mixed_and_parent_with_omitted_third_language_remains_deferred():
    quote = GOOD_BANK + " und Spanisch"
    requirements, clauses = _saved_compound(
        quote, quote, "Du sprichst fließend Deutsch", "English", "fließend Deutsch"
    )
    retained, deferred = ranking_language_alias_projection(requirements, clauses)
    assert retained == [requirements[1]]
    assert deferred == 1

    # A fully represented three-language conjunction can recover without
    # inventing a missing requirement.
    offset = 100 + quote.index("Spanisch")
    requirements.append(_requirement("Spanish", quote))
    clauses[0]["child_occurrence_ids"].append("es")
    clauses.append(
        {"occurrence_id": "es", "value": "Fluent Spanish", "required": True,
         "source_grounding": "verified", "compound_child": True,
         "source_spans": [{"source_field": "description", "text": "Spanisch",
                           "start": offset, "end": offset + len("Spanisch")}]}
    )
    retained, deferred = ranking_language_alias_projection(requirements, clauses)
    assert retained == requirements
    assert deferred == 0
