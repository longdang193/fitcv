"""
@meta
type: test
scope: unit
domain: eligibility
covers:
  - eligibility policy validation and fingerprinting
  - candidate fit-context adaptation
  - symmetric location and language factor evaluation
  - shared policy projection
excludes:
  - pipeline orchestration and persistence
tags:
  - fast
  - ci-safe
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Callable
from typing import Any

import pytest

from fitcv.fit_factors import (
    EvaluationStatus,
    FactorEvaluation,
    FactorId,
    build_candidate_fit_context,
    evaluate_fit_factors,
    evaluate_language_fit,
    evaluate_location_fit,
    fingerprint_eligibility_policy,
    project_factor_evaluation,
    validate_eligibility_policy,
)


ELIGIBILITY_POLICY: dict[str, Any] = {
    "policy_version": "eligibility-v1",
    "factors": {
        "location_fit": {
            "mode": "ranking_only",
            "normalization": {
                "exact_city": 1.0,
                "exact_region": 0.8,
                "exact_country": 0.6,
                "remote_unrestricted": 1.0,
                "no_match": 0.0,
                "unknown_value": 0.5,
                "not_applicable_value": 0.5,
            },
        },
        "language_fit": {
            "mode": "ranking_only",
            "normalization": {
                "met": 1.0,
                "unmet": 0.0,
                "unknown_value": 0.5,
                "not_applicable_value": 0.5,
                "requirement_weights": {
                    "required": 1.0,
                    "preferred": 0.5,
                    "unspecified": 0.5,
                },
            },
        },
    },
}


def test_validate_eligibility_policy_accepts_exact_phase_one_shape() -> None:
    assert validate_eligibility_policy(ELIGIBILITY_POLICY) == ELIGIBILITY_POLICY


@pytest.mark.parametrize(  # type: ignore[misc]
    ("mutator", "message"),
    [
        (lambda policy: policy.update(extra=True), "unknown"),
        (lambda policy: policy["factors"].pop("language_fit"), "exactly"),
        (
            lambda policy: policy["factors"]["location_fit"].update(mode="sometimes"),
            "mode",
        ),
        (
            lambda policy: policy["factors"]["location_fit"]["normalization"].update(
                exact_city=math.nan
            ),
            "finite",
        ),
        (
            lambda policy: policy["factors"]["location_fit"]["normalization"].update(
                exact_city=0.2,
                exact_region=0.8,
            ),
            "ordering",
        ),
        (
            lambda policy: policy["factors"]["language_fit"]["normalization"][
                "requirement_weights"
            ].update(required=0.4, preferred=0.5),
            "required",
        ),
    ],
)
def test_validate_eligibility_policy_rejects_invalid_contract(
    mutator: Callable[[dict[str, Any]], object],
    message: str,
) -> None:
    policy = copy.deepcopy(ELIGIBILITY_POLICY)
    mutator(policy)

    with pytest.raises(ValueError, match=message):
        validate_eligibility_policy(policy)


def test_policy_fingerprint_is_order_invariant_and_golden() -> None:
    reordered = {
        "factors": {
            "language_fit": copy.deepcopy(ELIGIBILITY_POLICY["factors"]["language_fit"]),
            "location_fit": copy.deepcopy(ELIGIBILITY_POLICY["factors"]["location_fit"]),
        },
        "policy_version": "eligibility-v1",
    }

    expected = "3f26909a8b2e0eb492c3b9026b1326b5424026a0a65cf561a59b073ff5a7d953"
    assert fingerprint_eligibility_policy(ELIGIBILITY_POLICY) == expected
    assert fingerprint_eligibility_policy(reordered) == expected


def test_candidate_context_is_deterministic_and_separates_work_modes() -> None:
    profile: dict[str, Any] = {
        "preferences": {
            "locations": [" München ; Berlin ", "Remote", "Berlin"],
            "location_types": ["Hybrid", "remote", "Hybrid"],
        },
        "languages": [
            {"name": "English", "read": "C2", "write": "B2", "speak": "C1"},
            {"name": "German", "level": "B2"},
            {"name": "Vietnamese", "native": True},
            {"name": "French", "read": "B1", "write": "A2"},
            {"name": "German", "level": "C1"},
        ],
    }

    context = build_candidate_fit_context(
        profile,
        valid_work_modes=["remote", "hybrid", "onsite"],
    )

    assert context == {
        "preferred_locations": ["Berlin", "München"],
        "preferred_work_modes": ["Hybrid", "remote"],
        "language_inventory_status": "complete",
        "language_capabilities": [
            {"language": "English", "level": "b2", "source": "read_write_speak"},
            {"language": "French", "level": "unknown", "source": "unknown"},
            {"language": "German", "level": "c1", "source": "level"},
            {"language": "Vietnamese", "level": "native", "source": "native"},
        ],
        "diagnostic_codes": [],
    }
    assert json.dumps(context, ensure_ascii=False, sort_keys=True) == json.dumps(
        build_candidate_fit_context(
            {
                **profile,
                "preferences": {
                    "locations": list(reversed(profile["preferences"]["locations"])),
                    "location_types": list(
                        reversed(profile["preferences"]["location_types"])
                    ),
                },
                "languages": list(reversed(profile["languages"])),
            },
            valid_work_modes=["onsite", "hybrid", "remote"],
        ),
        ensure_ascii=False,
        sort_keys=True,
    )


@pytest.mark.parametrize(  # type: ignore[misc]
    ("profile", "expected_status", "expected_diagnostic"),
    [
        ({}, "unknown", "candidate_languages_absent"),
        ({"languages": None}, "unknown", "candidate_languages_malformed"),
        ({"languages": []}, "complete", None),
    ],
)
def test_candidate_language_inventory_presence_contract(
    profile: dict[str, object],
    expected_status: str,
    expected_diagnostic: str | None,
) -> None:
    context = build_candidate_fit_context(profile, valid_work_modes=[])
    assert context["language_inventory_status"] == expected_status
    if expected_diagnostic is None:
        assert context["diagnostic_codes"] == []
    else:
        assert expected_diagnostic in context["diagnostic_codes"]


@pytest.mark.parametrize(  # type: ignore[misc]
    ("actual_location", "expected_status", "expected_score", "expected_reason"),
    [
        ({"extraction_status": "unknown"}, "unknown", None, "location_unknown"),
        (
            {"remote_scope": "unrestricted", "extraction_status": "complete"},
            "pass",
            1.0,
            "location_remote_unrestricted",
        ),
        (
            {"city": "Berlin", "country": "Germany", "extraction_status": "complete"},
            "pass",
            1.0,
            "location_exact_city",
        ),
        (
            {"city": "Hamburg", "country": "Germany", "extraction_status": "complete"},
            "fail",
            0.0,
            "location_no_match",
        ),
    ],
)
def test_location_evaluator_returns_total_absolute_results(
    actual_location: dict[str, object],
    expected_status: str,
    expected_score: float | None,
    expected_reason: str,
) -> None:
    context = build_candidate_fit_context(
        {"preferences": {"locations": ["Berlin"]}, "languages": []},
        valid_work_modes=["remote", "hybrid", "onsite"],
    )
    result = evaluate_location_fit(
        actual_location,
        context,
        ELIGIBILITY_POLICY["factors"]["location_fit"]["normalization"],
    )
    assert result["status"] == expected_status
    assert result["score"] == expected_score
    assert result["reason_code"] == expected_reason


def test_location_evaluator_returns_not_applicable_without_preferences() -> None:
    context = build_candidate_fit_context(
        {"preferences": {"locations": []}, "languages": []},
        valid_work_modes=["remote"],
    )
    result = evaluate_location_fit(
        {"city": "Berlin", "extraction_status": "complete"},
        context,
        ELIGIBILITY_POLICY["factors"]["location_fit"]["normalization"],
    )
    assert result["status"] == "not_applicable"
    assert result["score"] is None


def test_language_evaluator_fails_only_confirmed_required_unmet() -> None:
    context = build_candidate_fit_context(
        {"languages": [{"name": "English", "level": "B2"}]},
        valid_work_modes=[],
    )
    requirements = [
        {
            "language": "English",
            "expected_level": "C1",
            "requirement_type": "required",
            "extraction_status": "complete",
        },
        {
            "language": "German",
            "expected_level": "B2",
            "requirement_type": "preferred",
            "extraction_status": "complete",
        },
    ]

    result = evaluate_language_fit(
        requirements,
        context,
        ELIGIBILITY_POLICY["factors"]["language_fit"]["normalization"],
    )

    assert result["status"] == "fail"
    assert result["score"] == pytest.approx(0.0)
    assert result["reason_code"] == "language_required_unmet"


def test_language_evaluator_keeps_partial_required_requirement_unknown() -> None:
    context = build_candidate_fit_context({"languages": []}, valid_work_modes=[])
    result = evaluate_language_fit(
        [
            {
                "language": "German",
                "expected_level": "B2",
                "requirement_type": "required",
                "extraction_status": "partial",
            }
        ],
        context,
        ELIGIBILITY_POLICY["factors"]["language_fit"]["normalization"],
    )
    assert result["status"] == "unknown"
    assert result["score"] == pytest.approx(0.5)


def test_language_evaluator_uses_weighted_score_without_preferred_gate_failure() -> None:
    context = build_candidate_fit_context(
        {"languages": [{"name": "English", "level": "C1"}]},
        valid_work_modes=[],
    )
    result = evaluate_language_fit(
        [
            {
                "language": "English",
                "expected_level": "B2",
                "requirement_type": "required",
                "extraction_status": "complete",
            },
            {
                "language": "German",
                "expected_level": "B2",
                "requirement_type": "preferred",
                "extraction_status": "complete",
            },
        ],
        context,
        ELIGIBILITY_POLICY["factors"]["language_fit"]["normalization"],
    )
    assert result["status"] == "pass"
    assert result["score"] == pytest.approx(2.0 / 3.0)


@pytest.mark.parametrize("factor_id", ["location_fit", "language_fit"])  # type: ignore[misc]
@pytest.mark.parametrize("status", ["pass", "fail", "unknown", "not_applicable"])  # type: ignore[misc]
@pytest.mark.parametrize("mode", ["disabled", "ranking_only", "gate_required"])  # type: ignore[misc]
def test_projection_table_is_shared_and_exhaustive(
    factor_id: FactorId,
    status: EvaluationStatus,
    mode: str,
) -> None:
    evaluation: FactorEvaluation = {
        "factor_id": factor_id,
        "status": status,
        "score": 0.8 if status in {"pass", "fail"} else None,
        "confidence": 1.0,
        "reason_code": f"{factor_id}_{status}",
        "evidence": {},
        "evaluator_version": "test-v1",
        "normalizer_version": "test-v1",
    }
    result = project_factor_evaluation(
        evaluation,
        {
            "mode": mode,
            "normalization": {"unknown_value": 0.4, "not_applicable_value": 0.6},
        },
        policy_version="eligibility-v1",
    )

    assert result["eligibility_decision"] == (
        "reject" if mode == "gate_required" and status == "fail" else "retain"
    )
    assert result["ranking_enabled"] is (mode == "ranking_only")
    expected_ranking_value = None
    if mode == "ranking_only":
        expected_ranking_value = {
            "pass": 0.8,
            "fail": 0.8,
            "unknown": 0.4,
            "not_applicable": 0.6,
        }[status]
    assert result["ranking_value"] == expected_ranking_value


def test_evaluate_fit_factors_aggregates_one_symmetric_artifact() -> None:
    """@proves cv_system.location-language-eligibility"""
    policy = copy.deepcopy(ELIGIBILITY_POLICY)
    policy["factors"]["language_fit"]["mode"] = "gate_required"
    context = build_candidate_fit_context(
        {
            "preferences": {"locations": ["Berlin"]},
            "languages": [{"name": "English", "level": "B2"}],
        },
        valid_work_modes=["remote", "hybrid", "onsite"],
    )

    result = evaluate_fit_factors(
        actual_location={
            "city": "Berlin",
            "country": "Germany",
            "extraction_status": "complete",
        },
        language_requirements=[
            {
                "language": "English",
                "expected_level": "C1",
                "requirement_type": "required",
                "extraction_status": "complete",
            }
        ],
        candidate_context=context,
        eligibility_policy=policy,
    )

    assert list(result["fit_factor_results"]) == ["language_fit", "location_fit"]
    assert result["eligibility_decision"] == "reject"
    assert result["eligibility_reason_codes"] == ["language_required_unmet"]
    assert result["eligibility_policy_fingerprint"] == fingerprint_eligibility_policy(policy)
def test_localized_language_qualitative_and_grouped_alternatives() -> None:
    context = build_candidate_fit_context({"languages": [
        {"name": "English", "level": "C1"}, {"name": "Deutsch", "level": "B1"},
    ]}, valid_work_modes=[])
    def req(language, text, kind="required", level="unspecified"):
        return {"language": language, "expected_level": level, "requirement_type": kind,
                "extraction_status": "complete", "evidence": [{"text": text}]}
    rules = ELIGIBILITY_POLICY["factors"]["language_fit"]["normalization"]
    result = evaluate_language_fit([
        req("Englisch", "Englisch fließend in Wort und Schrift"),
        req("Spanisch", "Spanisch- und/oder Deutschkenntnisse von Vorteil", "preferred"),
        req("Deutsch", "Spanisch- und/oder Deutschkenntnisse von Vorteil", "preferred"),
    ], context, rules)
    assert result["status"] == "pass"
    assert result["score"] == pytest.approx(1.0)
    assert result["evidence"]["required_language_gap_fraction"] == 0
    assert len(result["evidence"]["requirements"]) == 2
    result = evaluate_language_fit([
        req("German", "Sehr gute Deutschkenntnisse in Wort und Schrift"),
        req("Englisch", "Fluent English"),
    ], context, rules)
    assert result["status"] == "fail"
    assert result["evidence"]["required_language_gap_fraction"] == pytest.approx(0.5)
    german = next(x for x in result["evidence"]["requirements"] if x["language"] == "German")
    assert german["expected_level"] == "unspecified" and german["qualitative_level"] == "very_good"
    assert german["evidence"][0]["text"].startswith("Sehr gute")
    for vague in ("Deutsch erforderlich", "Gute Deutschkenntnisse", "Du schreibst sicher auf Deutsch"):
        result = evaluate_language_fit([req("Deutsch", vague)], context, rules)
        assert result["status"] == "unknown"
        assert result["evidence"]["required_language_gap_fraction"] == 0
    either = "German or English at C1 level"
    result = evaluate_language_fit([
        req("German", either, level="c1"), req("English", either, level="c1"),
    ], context, rules)
    assert result["status"] == "pass"
    assert result["evidence"]["required_group_count"] == 1
    both = "German and English at C1 level"
    result = evaluate_language_fit([
        req("German", both, level="c1"), req("English", both, level="c1"),
    ], context, rules)
    assert result["status"] == "fail"
    assert result["evidence"]["required_group_count"] == 2

    inferred = evaluate_language_fit([req("Deutsch", "Deutsch erforderlich", level="c1")], context, rules)
    assert inferred["status"] == "unknown"
    generic = evaluate_language_fit([req("Additional foreign language", "Additional foreign language required")], context, rules)
    assert generic["status"] == "unknown"



def _compound_ranking_languages(operator: str = "AND") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    quote = f"Fluency in German {operator.lower()} English"
    requirements = [
        {"language": language, "expected_level": "unspecified", "requirement_type": "required",
         "extraction_status": "complete", "evidence": [{"source_field": "description", "text": quote}]}
        for language in ("German", "English")
    ]
    parent = {"occurrence_id": "parent", "value": quote, "required": True, "source_grounding": "verified",
              "compound_operator": operator, "child_occurrence_ids": ["lang-de", "lang-en"],
              "source_spans": [{"source_field": "description", "text": quote}]}
    children = [{"occurrence_id": identifier, "value": f"Fluency in {language}", "required": True,
                 "source_grounding": "verified", "compound_child": True,
                 "source_spans": [{"source_field": "description", "text": language}]}
                for language, identifier in (("German", "lang-de"), ("English", "lang-en"))]
    return requirements, [parent, *children]


@pytest.mark.parametrize(("operator", "expected_gap", "required_count"), [("AND", .5, 2), ("OR", 0., 1)])
def test_ranking_only_recovers_verified_language_compound(operator, expected_gap, required_count) -> None:
    from fitcv.fit_factors import recover_ranking_language_factor

    requirements, clauses = _compound_ranking_languages(operator)
    candidate_context = build_candidate_fit_context({"languages": [{"name": "German", "level": "B1"},
                                                                   {"name": "English", "level": "C1"}]}, valid_work_modes=[])
    normalization = ELIGIBILITY_POLICY["factors"]["language_fit"]["normalization"]
    screened = evaluate_language_fit([], candidate_context, normalization, deferred_language_aliases=2)
    before = dict(project_factor_evaluation(screened, ELIGIBILITY_POLICY["factors"]["language_fit"], policy_version="eligibility-v1"))
    recovered = recover_ranking_language_factor(before, requirements, clauses, candidate_context, ELIGIBILITY_POLICY)
    assert screened["status"] == "unknown" and screened["evidence"]["requirements"] == []
    assert recovered["eligibility_decision"] == "retain"  # never a hard gate
    evidence = recovered["evaluation"]["evidence"]
    assert evidence["required_language_gap_fraction"] == expected_gap
    assert evidence["required_group_count"] == required_count
    assert evidence["restored_ranking_language_aliases"] == 2
    assert before["evaluation"]["evidence"]["deferred_language_aliases"] == 2


@pytest.mark.parametrize("mutation", ["mixed", "unverified", "overlap", "incomplete", "ambiguous_or"])
def test_ranking_language_projection_keeps_ambiguous_groups_deferred(mutation) -> None:
    from fitcv.fit_factors import ranking_language_alias_projection

    requirements, clauses = _compound_ranking_languages("OR" if mutation == "ambiguous_or" else "AND")
    if mutation == "mixed":
        clauses[0]["child_occurrence_ids"].append("degree")
        clauses.append({"occurrence_id": "degree", "required": True, "source_grounding": "verified", "value": "degree in IT", "compound_child": True})
    elif mutation == "unverified":
        clauses[1]["source_grounding"] = "unverified"
    elif mutation == "overlap":
        clauses.append({**clauses[0], "occurrence_id": "other-parent", "source_grounding": "unverified"})
    elif mutation == "incomplete":
        requirements[1]["extraction_status"] = "partial"
    elif mutation == "ambiguous_or":
        clauses[0]["compound_operator"] = "AND"  # source text explicitly OR
    retained, deferred = ranking_language_alias_projection(requirements, clauses)
    assert not retained and deferred == 2


def test_deferred_language_recovery_does_not_change_gate_required_mode() -> None:
    from fitcv.fit_factors import recover_ranking_language_factor
    requirements, clauses = _compound_ranking_languages()
    context = build_candidate_fit_context({"languages": [{"name": "German", "level": "B1"}]}, valid_work_modes=[])
    before = {"mode": "gate_required", "evaluation": {"evidence": {"deferred_language_aliases": 2}}}
    assert recover_ranking_language_factor(before, requirements, clauses, context, ELIGIBILITY_POLICY) is before



def test_ranking_feature_entrypoint_penalizes_verified_deferred_and_without_rejecting() -> None:
    import yaml
    from pathlib import Path
    from fitcv.pipeline import build_ranking_features
    from fitcv.ranking_contract import build_ranking_contract_context

    requirements, clauses = _compound_ranking_languages("AND")
    profile = {"languages": [{"name": "German", "level": "B1"}, {"name": "English", "level": "C1"}]}
    context = build_candidate_fit_context(profile, valid_work_modes=[])
    normalization = ELIGIBILITY_POLICY["factors"]["language_fit"]["normalization"]
    screened = evaluate_language_fit([], context, normalization, deferred_language_aliases=2)
    screened_result = dict(project_factor_evaluation(screened, ELIGIBILITY_POLICY["factors"]["language_fit"], policy_version="eligibility-v1"))
    policy = yaml.safe_load((Path(__file__).resolve().parents[1] / "config/policy/ranking.yaml").read_text(encoding="utf-8"))["ranking_policy"]
    config = {"eligibility_policy": ELIGIBILITY_POLICY, "ranking_policy": policy,
              "ranking_contract": build_ranking_contract_context(policy, eligibility_policy=ELIGIBILITY_POLICY,
                                eligibility_policy_fingerprint="fixture"), "valid_location_types": []}
    shortlisted = {"title": "Product Intern", "job_url": "https://example.test/avelios", "run_job_id": "row-1",
                   "raw_job_fingerprint": "fixture", "language_requirements": requirements, "mandatory_clauses": clauses,
                   "eligibility_decision": "retain", "fit_factor_results": {"language_fit": screened_result}}
    result = build_ranking_features([shortlisted], [{"run_job_id": "row-1", "ai_score": .62, "score_status": "valid"}], profile, config)[0]
    assert result["ai_score"] == .62
    assert result["baseline_fit"] == pytest.approx(.57)
    assert result["language_penalty"] == .05
    assert result["required_language_gap_fraction"] == .5
    assert result["eligibility_decision"] == "retain"
    assert shortlisted["fit_factor_results"]["language_fit"]["diagnostic_code"] == "language_clause_assessment_deferred"
