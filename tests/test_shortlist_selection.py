from __future__ import annotations

import json
from pathlib import Path

import pytest

from fitcv.contracts import build_requirement_occurrences
from fitcv.shortlist_selection import (
    assess_requirement_occurrences,
    build_coverage_summary,
    build_pareto_fronts,
    build_requirement_aware_rows,
    select_requirement_aware_jobs,
)


def test_occurrences_preserve_duplicate_clauses_and_compound_metadata() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-1",
            "required_skill_entities": [
                {"raw_text": "Python", "canonical": "python", "source_requirement_id": "req-1"},
                {"raw_text": "Python", "canonical": "python", "source_requirement_id": "req-2"},
            ],
            "requirement_occurrences": [
                {
                    "occurrence_id": "compound-1",
                    "category": "required",
                    "source_wording": "Power BI OR Tableau",
                    "compound_operator": "OR",
                    "child_occurrence_ids": ["child-1", "child-2"],
                }
            ],
        }
    )

    assert len(occurrences) == 3
    assert occurrences[0].occurrence_id != occurrences[1].occurrence_id
    compound = next(item for item in occurrences if item.occurrence_id == "compound-1")
    assert compound.compound_operator == "OR"
    assert compound.child_occurrence_ids == ("child-1", "child-2")


def test_projection_maps_support_partial_no_support_unknown_and_contradiction() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-2",
            "requirement_occurrences": [
                {"occurrence_id": "s", "category": "required", "source_wording": "Python"},
                {"occurrence_id": "p", "category": "required", "source_wording": "Azure in production"},
                {"occurrence_id": "transferable", "category": "required", "source_wording": "Power BI"},
                {"occurrence_id": "e", "category": "duties", "source_wording": "Reporting"},
                {"occurrence_id": "u", "category": "preferred", "source_wording": "German"},
                {"occurrence_id": "ns", "category": "required", "source_wording": "Kafka"},
                {"occurrence_id": "q", "category": "required", "source_wording": "Azure in production"},
            ],
        }
    )
    assessments = assess_requirement_occurrences(
        occurrences,
        [
            {"occurrence_id": "s", "support_status": "supported", "evidence_id": "ev-s", "provenance_grade": 3},
            {"occurrence_id": "p", "support_status": "partial", "evidence_id": "ev-p", "qualifier_status": "unverified"},
            {"occurrence_id": "transferable", "support_status": "transferable", "evidence_id": "ev-transferable"},
            {"occurrence_id": "e", "support_status": "unsupported", "reviewed": True},
            {"occurrence_id": "u", "status": "pending", "evidence_id": "ev-u"},
            {"occurrence_id": "ns", "status": "not_selected", "verified": True, "evidence_id": "ev-ns"},
            {"occurrence_id": "q", "support_status": "supported", "qualifier_status": "unverified", "evidence_id": "ev-q"},
            {"occurrence_id": "p", "support_status": "partial", "contradiction": True, "evidence_id": "ev-p2"},
        ]
    )
    by_id = {row["occurrence_id"]: row for row in assessments}

    assert {row["state"] for row in assessments} == {"S", "P", "E", "U"}
    assert by_id["p"]["contradiction"] is True
    assert by_id["transferable"]["state"] == "P"
    assert by_id["s"]["evidence_ids"] == ["ev-s"]

    summary = build_coverage_summary(assessments)
    assert summary["required"]["ratio"] == 0.4
    assert summary["duties"]["ratio"] == 0.0
    assert summary["unknown_rate"] == 1 / 7
    assert summary["confirmed_critical_gaps"] == 1


def test_incomplete_assessment_maps_missing_occurrence_to_unknown() -> None:
    occurrences = build_requirement_occurrences(
        {"job_url": "job-incomplete", "requirement_occurrences": [{"occurrence_id": "req-1", "category": "required", "source_wording": "Python"}]}
    )
    result = assess_requirement_occurrences(occurrences, [], assessment_complete=False)
    assert result[0]["state"] == "U"


def test_requirement_row_keeps_structurally_unassessed_category_unknown() -> None:
    row = build_requirement_aware_rows(
        [{
            "job_url": "job-unassessed-education",
            "education_requirements": [{"requirement_id": "edu-1", "value": "Bachelor's degree"}],
        }],
        {"job-unassessed-education": []},
    )[0]

    assert row["coverage"]["required"]["unknown"] == 1
    assert row["coverage"]["required"]["not_evidenced"] == 0
    assert row["coverage"]["states"][0]["state"] == "U"
    assert row["coverage"]["states"][0]["unknown_classification"] == "structurally_unassessed"
    assert row["coverage"]["states"][0]["retry_reason"] == "unsupported_assessor"
    assert row["coverage"]["assessment_complete"] is False
    assert row["coverage"]["retry_eligible"] is False


def test_requirement_assessment_ids_match_normalized_and_instance_references() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-reference-forms",
            "required_skill_entities": [
                {
                    "raw_text": "Data-driven analytical methods",
                    "canonical": "data_driven_analytical_methods",
                },
                {
                    "raw_text": "Model development and optimization",
                    "canonical": "model_development_and_optimization",
                },
            ],
        }
    )

    assessments = assess_requirement_occurrences(
        occurrences,
        [
            {
                "requirement_id": "required_skill:data-driven analytical methods",
                "support_status": "supported",
                "evidence_id": "ev-data-driven",
            },
            {
                "requirement_id": "required_skill_instance:model development and optimization:abc123",
                "support_status": "supported",
                "evidence_id": "ev-model",
            },
        ],
    )

    assert [item["state"] for item in assessments] == ["S", "S"]


def test_authoritative_identity_mismatch_does_not_fallback_to_duplicate_wording() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-duplicate-wording",
            "requirement_occurrences": [
                {"occurrence_id": "req-a", "category": "required", "source_wording": "Python"},
                {"occurrence_id": "req-b", "category": "required", "source_wording": "Python"},
            ],
        }
    )

    assessments = assess_requirement_occurrences(
        occurrences,
        [
            {"occurrence_id": "req-a", "source_wording": "Python", "support_status": "supported"},
            {"requirement_id": "unrelated", "source_wording": "Python", "support_status": "supported"},
        ]
    )

    by_id = {item["occurrence_id"]: item for item in assessments}
    assert by_id["req-a"]["state"] == "S"
    assert by_id["req-b"]["state"] == "U"


def test_identity_free_wording_fallback_requires_one_top_level_occurrence() -> None:
    duplicate = build_requirement_occurrences(
        {
            "job_url": "job-duplicate-wording",
            "requirement_occurrences": [
                {"occurrence_id": "req-a", "category": "required", "source_wording": "Python"},
                {"occurrence_id": "req-b", "category": "required", "source_wording": "Python"},
            ],
        }
    )
    duplicate_result = assess_requirement_occurrences(
        duplicate,
        [{"source_wording": "Python", "support_status": "supported"}],
    )
    assert [item["state"] for item in duplicate_result] == ["U", "U"]

    unique = build_requirement_occurrences(
        {
            "job_url": "job-unique-wording",
            "requirement_occurrences": [
                {"occurrence_id": "req-a", "category": "required", "source_wording": "Python"},
                {"occurrence_id": "req-b", "category": "required", "source_wording": "Tableau"},
            ],
        }
    )
    unique_result = assess_requirement_occurrences(
        unique,
        [{"source_wording": "Python", "support_status": "supported"}],
    )
    assert [item["state"] for item in unique_result] == ["S", "U"]


def test_mandatory_clause_occurrences_preserve_wording_and_source_span() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-mandatory-clause",
            "mandatory_clauses": [
                {
                    "clause_id": "clause-1",
                    "value": "Enrolled in a quantitative master's programme",
                    "source_spans": [{"source_field": "description", "text": "Enrolled in a quantitative master's programme"}],
                }
            ],
        }
    )

    assert occurrences[0].source_requirement_id == "clause-1"
    assert occurrences[0].source_wording == "Enrolled in a quantitative master's programme"
    assert occurrences[0].source_span == [
        {"source_field": "description", "text": "Enrolled in a quantitative master's programme"}
    ]


def test_requirement_builder_deduplicates_adapter_copy_but_preserves_distinct_explicit_occurrences() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-duplicate-adapter-copy",
            "required_skills": ["Python"],
            "requirement_occurrences": [
                {"occurrence_id": "req-explicit-1", "category": "required", "source_wording": "Python"},
                {"occurrence_id": "req-explicit-2", "category": "required", "source_wording": "Python"},
            ],
        }
    )

    assert [item.occurrence_id for item in occurrences] == ["req-explicit-1", "req-explicit-2"]


def test_requirement_builder_covers_categories_and_deduplicates_source_representations() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-category-adapters",
            "required_skill_entities": [
                {"raw_text": "Python", "source_requirement_id": "skill-1", "source_span": {"start": 10, "end": 16}}
            ],
            "requirement_occurrences": [
                {"occurrence_id": "skill-copy", "category": "required", "source_requirement_id": "skill-1", "source_span": {"start": 10, "end": 16}, "source_wording": "Python"},
                {"occurrence_id": "language-b2", "category": "required", "source_requirement_id": "language-level", "source_span": {"start": 40, "end": 52}, "source_wording": "German", "qualifiers": {"level": "B2"}},
                {"occurrence_id": "language-c1", "category": "required", "source_requirement_id": "language-level", "source_span": {"start": 40, "end": 52}, "source_wording": "German", "qualifiers": {"level": "C1"}},
            ],
            "education_requirements": [{"requirement_id": "edu-1", "value": "Bachelor's degree"}],
            "language_requirements": [{"requirement_id": "lang-1", "value": "German C1"}],
            "qualification_requirements": [{"requirement_id": "qual-1", "value": "Quantitative background"}],
            "certification_requirements": [{"requirement_id": "cert-1", "value": "CFA Level I"}],
            "technical_requirements": [{"requirement_id": "tech-1", "value": "SQL"}],
            "mandatory_clauses": [
                {"clause_id": "clause-1", "value": "Enrolled in a master's programme", "source_span": {"start": 100, "end": 132}, "qualifiers": {"status": "enrolled"}},
                {"clause_id": "clause-2", "value": "Enrolled in a master's programme", "source_span": {"start": 200, "end": 232}, "qualifiers": {"status": "enrolled"}},
            ],
            "responsibilities": ["Prepare reports"],
        }
    )

    assert len(occurrences) == 11
    assert {item.category for item in occurrences} == {"required", "duties"}
    assert [item.source_requirement_id for item in occurrences if item.source_wording == "Enrolled in a master's programme"] == ["clause-1", "clause-2"]
    assert [item.qualifiers["level"] for item in occurrences if item.source_requirement_id == "language-level"] == ["B2", "C1"]


def test_cross_mask_overflow_prefers_positive_partial_support_without_numeric_weight() -> None:
    def make(identity: str, required_active: bool, state: str | None) -> dict:
        return {
            "canonical_job_identity": identity,
            "coverage": {
                "active_core_mask": {"required": required_active, "duties": True},
                "required": {"ratio": 0.0 if required_active else None, "supported": 0, "partial": 0, "total": int(required_active)},
                "duties": {"ratio": 0.0, "supported": int(state == "S"), "partial": int(state == "P"), "total": 1},
                "preferred": {"ratio": 0.0},
                "states": ([{"category": "duties", "state": state}] if state else []),
                "evidence_validity_provenance": 1,
                "confirmed_critical_gaps": 0,
            },
        }

    result = select_requirement_aware_jobs(
        [make("a-no-support", True, None), make("z-partial", False, "P")],
        capacity=1,
    )

    assert result["admitted"][0]["canonical_job_identity"] == "z-partial"


def test_compound_and_or_logic_and_cycle_guard() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-3",
            "requirement_occurrences": [
                {"occurrence_id": "and", "category": "required", "source_wording": "A and B", "compound_operator": "AND", "child_occurrence_ids": ["a", "b"]},
                {"occurrence_id": "a", "category": "required", "source_wording": "A"},
                {"occurrence_id": "b", "category": "required", "source_wording": "B"},
                {"occurrence_id": "or", "category": "required", "source_wording": "C or D", "compound_operator": "OR", "child_occurrence_ids": ["c", "d"]},
                {"occurrence_id": "c", "category": "required", "source_wording": "C"},
                {"occurrence_id": "d", "category": "required", "source_wording": "D"},
            ],
        }
    )
    assessments = assess_requirement_occurrences(
        occurrences,
        [
            {"occurrence_id": "a", "support_status": "supported"},
            {"occurrence_id": "b", "support_status": "partial"},
            {"occurrence_id": "c", "support_status": "unsupported", "reviewed": True},
            {"occurrence_id": "d", "support_status": "supported"},
        ]
    )
    by_id = {row["occurrence_id"]: row for row in assessments}
    assert by_id["and"]["state"] == "P"
    assert by_id["or"]["state"] == "S"


def test_or_provenance_uses_only_the_best_satisfying_alternative() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-or-provenance",
            "requirement_occurrences": [
                {"occurrence_id": "or", "category": "required", "source_wording": "A or B", "compound_operator": "OR", "child_occurrence_ids": ["a", "b"]},
                {"occurrence_id": "a", "category": "required", "source_wording": "A"},
                {"occurrence_id": "b", "category": "required", "source_wording": "B"},
            ],
        }
    )
    assessments = assess_requirement_occurrences(
        occurrences,
        [
            {"occurrence_id": "a", "support_status": "supported", "evidence_id": "ev-a", "provenance_grade": 3},
            {"occurrence_id": "b", "support_status": "partial", "evidence_id": "ev-b", "provenance_grade": 1, "contradiction": True},
        ]
    )
    compound = next(item for item in assessments if item["occurrence_id"] == "or")
    assert compound["state"] == "S"
    assert compound["evidence_ids"] == ["ev-a"]
    assert compound["provenance"] == 3
    assert compound["contradiction"] is False
    assert compound["satisfying_child_ids"] == ["a"]


def test_supported_or_branch_does_not_inherit_failure_from_unused_branch() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-or-failure",
            "requirement_occurrences": [
                {
                    "occurrence_id": "or",
                    "category": "required",
                    "source_wording": "A or B",
                    "compound_operator": "OR",
                    "child_occurrence_ids": ["a", "b"],
                },
                {"occurrence_id": "a", "category": "required", "source_wording": "A"},
                {"occurrence_id": "b", "category": "required", "source_wording": "B"},
            ],
        }
    )

    result = {row["occurrence_id"]: row for row in assess_requirement_occurrences(
        occurrences,
        [
            {"occurrence_id": "a", "support_status": "supported", "evidence_id": "ev-a"},
            {"occurrence_id": "b", "status": "assessment_failed", "failure_derived": True},
        ],
    )}

    assert result["or"]["state"] == "S"
    assert result["or"]["failure_derived"] is False
    assert result["or"]["assessment_complete"] is True
    assert result["or"]["retry_eligible"] is False


def test_equal_or_branches_union_provenance_and_evidence_deterministically() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-or-tie",
            "requirement_occurrences": [
                {
                    "occurrence_id": "or",
                    "category": "required",
                    "source_wording": "A or B",
                    "compound_operator": "OR",
                    "child_occurrence_ids": ["b", "a"],
                },
                {"occurrence_id": "b", "category": "required", "source_wording": "B"},
                {"occurrence_id": "a", "category": "required", "source_wording": "A"},
            ],
        }
    )
    result = {row["occurrence_id"]: row for row in assess_requirement_occurrences(
        occurrences,
        [
            {"occurrence_id": "b", "support_status": "partial", "evidence_id": "ev-b", "provenance_grade": 2},
            {"occurrence_id": "a", "support_status": "partial", "evidence_id": "ev-a", "provenance_grade": 2},
        ],
    )}["or"]

    assert result["satisfying_child_ids"] == ["a", "b"]
    assert result["evidence_ids"] == ["ev-a", "ev-b"]
    assert result["display_representative_occurrence_id"] == "a"


def test_coverage_summary_keeps_only_top_level_states_and_child_diagnostics() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-compound-summary",
            "requirement_occurrences": [
                {"occurrence_id": "and", "category": "required", "source_wording": "A and B", "compound_operator": "AND", "child_occurrence_ids": ["a", "b"]},
                {"occurrence_id": "a", "category": "required", "source_wording": "A"},
                {"occurrence_id": "b", "category": "required", "source_wording": "B"},
            ],
        }
    )
    summary = build_coverage_summary(
        assess_requirement_occurrences(
            occurrences,
            [
                {"occurrence_id": "a", "support_status": "supported", "evidence_id": "ev-a"},
                {"occurrence_id": "b", "support_status": "supported", "evidence_id": "ev-b"},
            ],
        )
    )
    assert [item["occurrence_id"] for item in summary["states"]] == ["and"]
    assert {item["occurrence_id"] for item in summary["compound_diagnostics"]} == {"a", "b"}
    assert summary["total"] == 1


def test_tie_break_ignores_balanced_support_and_assessment_completeness() -> None:
    def make(identity: str, balanced: float, completeness: float) -> dict:
        return {
            "canonical_job_identity": identity,
            "coverage": {
                "active_core_mask": {"required": True, "duties": False},
                "required": {"ratio": 1.0},
                "duties": {"ratio": None},
                "preferred": {"ratio": 0.5},
                "balanced_core_support": balanced,
                "assessment_completeness": completeness,
                "evidence_validity_provenance": 2,
                "confirmed_critical_gaps": 0,
            },
        }

    result = select_requirement_aware_jobs(
        [make("b", 1.0, 1.0), make("a", 0.1, 0.0)],
        capacity=1,
    )
    assert result["admitted"][0]["canonical_job_identity"] == "a"


@pytest.mark.parametrize(
    ("required", "duties"),
    [(None, None), (1.0, None), (None, 1.0), (1.0, 1.0)],
)
def test_core_metric_masks_preserve_na_categories(required: float | None, duties: float | None) -> None:
    def occurrence(category: str, occurrence_id: str) -> dict:
        return {"occurrence_id": occurrence_id, "category": category, "source_wording": occurrence_id}

    raw_occurrences = []
    evidence = []
    if required is not None:
        raw_occurrences.append(occurrence("required", "required"))
        evidence.append({"occurrence_id": "required", "support_status": "supported"})
    if duties is not None:
        raw_occurrences.append(occurrence("duties", "duties"))
        evidence.append({"occurrence_id": "duties", "support_status": "supported"})
    occurrences = build_requirement_occurrences({"job_url": "mask", "requirement_occurrences": raw_occurrences})
    summary = build_coverage_summary(assess_requirement_occurrences(occurrences, evidence))
    assert summary["required"]["active"] is (required is not None)
    assert summary["duties"]["active"] is (duties is not None)
    assert summary["required"]["ratio"] == required
    assert summary["duties"]["ratio"] == duties


def test_pareto_masks_prevent_na_comparisons_and_capacity_keeps_decisions() -> None:
    def row(identity: str, required: float | None, duties: float | None, preferred: float | None = 0.0) -> dict:
        def metric(ratio: float | None) -> dict:
            return {"supported": int(ratio or 0), "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 1 if ratio is not None else 0, "ratio": ratio, "active": ratio is not None}

        return {
            "canonical_job_identity": identity,
            "coverage": {
                "required": metric(required),
                "duties": metric(duties),
                "preferred": metric(preferred),
                "active_core_mask": {"required": required is not None, "duties": duties is not None},
                "balanced_core_support": min(value for value in (required, duties) if value is not None) if any(value is not None for value in (required, duties)) else None,
                "assessment_completeness": 1.0,
                "evidence_validity_provenance": 3,
                "confirmed_critical_gaps": 0,
            },
        }

    rows = [row("b", 1.0, 0.0), row("a", 0.5, 0.5), row("na", 1.0, None), row("c", 0.4, 0.4)]
    fronts = build_pareto_fronts(rows)
    assert {item["canonical_job_identity"] for item in fronts[0]} == {"a", "b", "na"}
    result = select_requirement_aware_jobs(rows, capacity=2)
    assert len(result["admitted"]) == 2
    assert len(result["non_admitted"]) == 2
    assert all("exclusion_reason" in item for item in result["rows"])
    assert result["admission_capacity"] == 2


def test_selector_is_deterministic_under_input_permutation() -> None:
    rows = [
        {"canonical_job_identity": "b", "coverage": {"active_core_mask": {"required": True, "duties": False}, "required": {"ratio": 1.0}, "duties": {"ratio": None}, "preferred": {"ratio": 0.0}, "balanced_core_support": 1.0, "assessment_completeness": 1.0, "evidence_validity_provenance": 2, "confirmed_critical_gaps": 0}},
        {"canonical_job_identity": "a", "coverage": {"active_core_mask": {"required": True, "duties": False}, "required": {"ratio": 1.0}, "duties": {"ratio": None}, "preferred": {"ratio": 0.0}, "balanced_core_support": 1.0, "assessment_completeness": 1.0, "evidence_validity_provenance": 2, "confirmed_critical_gaps": 0}},
    ]
    first = select_requirement_aware_jobs(rows, capacity=1)
    second = select_requirement_aware_jobs(list(reversed(rows)), capacity=1)
    assert [row["canonical_job_identity"] for row in first["rows"]] == [row["canonical_job_identity"] for row in second["rows"]]
    assert first["decision_fingerprint"] == second["decision_fingerprint"]


def test_pareto_front_extraction_remains_acyclic_across_na_masks() -> None:
    def make(identity: str, required: float | None, duties: float | None) -> dict:
        return {
            "canonical_job_identity": identity,
            "coverage": {
                "required": {"ratio": required},
                "duties": {"ratio": duties},
                "active_core_mask": {"required": required is not None, "duties": duties is not None},
                "balanced_core_support": min(value for value in (required, duties) if value is not None),
                "assessment_completeness": 1.0,
                "evidence_validity_provenance": 1,
                "confirmed_critical_gaps": 0,
            },
        }

    rows = [
        make("a", 0.9, 0.2),
        make("b", 0.8, None),
        make("c", 0.7, 0.9),
        make("d", None, 0.8),
    ]
    fronts = build_pareto_fronts(rows)
    assert fronts
    assert {row["canonical_job_identity"] for row in sum(fronts, [])} == {"a", "b", "c", "d"}


def test_tie_break_prefers_evidence_provenance_before_preferred_coverage() -> None:
    def make(identity: str, provenance: int, preferred: float) -> dict:
        return {
            "canonical_job_identity": identity,
            "coverage": {
                "active_core_mask": {"required": True, "duties": False},
                "required": {"ratio": 1.0},
                "duties": {"ratio": None},
                "preferred": {"ratio": preferred},
                "balanced_core_support": 1.0,
                "assessment_completeness": 1.0,
                "evidence_validity_provenance": provenance,
                "confirmed_critical_gaps": 0,
            },
        }

    result = select_requirement_aware_jobs([make("low-evidence", 1, 1.0), make("verified", 3, 0.0)], capacity=1)
    assert result["admitted"][0]["canonical_job_identity"] == "verified"


def test_requirement_aware_admission_fixture_exercises_capacity_overflow() -> None:
    fixture = json.loads(Path("tests/fixtures/requirement_aware_admission_pool.json").read_text())
    rows = fixture["jobs"]

    assert len(rows) > fixture["admission_capacity"]
    assert any(row["legacy_excluded"] and row["label"] == "relevant" for row in rows)
    result = select_requirement_aware_jobs(rows, capacity=fixture["admission_capacity"])

    assert len(result["admitted"]) == 50
    assert len(result["non_admitted"]) == 1
    assert result["non_admitted"][0]["exclusion_reason"] == "capacity_exceeded"


def test_nested_compound_children_are_not_counted_as_active_requirements() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "nested-compound",
            "requirement_occurrences": [
                {
                    "occurrence_id": "outer",
                    "category": "required",
                    "source_wording": "A and (B or C)",
                    "compound_operator": "AND",
                    "child_occurrence_ids": ["leaf-a", "inner"],
                },
                {
                    "occurrence_id": "inner",
                    "category": "required",
                    "source_wording": "B or C",
                    "compound_operator": "OR",
                    "child_occurrence_ids": ["leaf-b", "leaf-c"],
                },
                {"occurrence_id": "leaf-a", "category": "required", "source_wording": "A"},
                {"occurrence_id": "leaf-b", "category": "required", "source_wording": "B"},
                {"occurrence_id": "leaf-c", "category": "required", "source_wording": "C"},
            ],
        }
    )
    assessments = assess_requirement_occurrences(
        occurrences,
        [
            {"occurrence_id": "leaf-a", "support_status": "supported", "evidence_id": "a"},
            {"occurrence_id": "leaf-b", "support_status": "supported", "evidence_id": "b"},
        ],
    )

    summary = build_coverage_summary(assessments)
    assert summary["required"]["total"] == 1
    assert summary["required"]["ratio"] == 1.0


def test_legacy_requirement_coverage_preserves_all_support_evidence_ids() -> None:
    rows = build_requirement_aware_rows(
        [
            {
                "job_url": "legacy-coverage",
                "requirement_occurrences": [
                    {"occurrence_id": "req-1", "category": "duties", "source_wording": "Coordinate stakeholders"}
                ],
                "requirement_coverage": [
                    {
                        "requirement_id": "req-1",
                        "selected_support": "verified",
                        "supporting_evidence_ids": ["ev-a", "ev-b"],
                    }
                ],
            }
        ]
    )

    assert rows[0]["coverage"]["duties"]["ratio"] == 1.0
    assert rows[0]["coverage"]["evidence_validity_provenance"] == 1


def test_existing_category_coverage_merges_with_live_skill_assessment() -> None:
    rows = build_requirement_aware_rows(
        [
            {
                "job_url": "mixed-category-coverage",
                "requirement_occurrences": [
                    {"occurrence_id": "skill-1", "category": "required", "source_wording": "Python"},
                    {
                        "occurrence_id": "education-1",
                        "source_requirement_id": "education-1",
                        "category": "education",
                        "source_wording": "Master's degree",
                    },
                ],
                "requirement_coverage": [
                    {
                        "requirement_id": "education-1",
                        "status": "verified",
                        "supporting_evidence_ids": ["ev-degree"],
                    }
                ],
            }
        ],
        {
            "mixed-category-coverage": [
                {"occurrence_id": "skill-1", "support_status": "supported", "evidence_id": "ev-python"}
            ]
        },
    )

    states = {item["occurrence_id"]: item for item in rows[0]["coverage"]["states"]}
    assert states["skill-1"]["state"] == "S"
    assert states["education-1"]["state"] == "S"
    assert states["education-1"]["evidence_ids"] == ["ev-degree"]



def test_relevant_unverified_remains_unknown_and_lexical_cannot_overwrite_state() -> None:
    rows = build_requirement_aware_rows(
        [
            {
                "job_url": "job-relevance-vs-support",
                "requirement_occurrences": [
                    {"occurrence_id": "rel-only", "category": "required", "source_wording": "Kubernetes"},
                    {"occurrence_id": "verified-with-lex", "category": "required", "source_wording": "Python"},
                    {"occurrence_id": "partial-with-lex", "category": "required", "source_wording": "Azure"},
                    {"occurrence_id": "qfail-with-lex", "category": "required", "source_wording": "SQL"},
                    {"occurrence_id": "contradict-with-lex", "category": "required", "source_wording": "German"},
                ],
                "requirement_coverage": [
                    {"occurrence_id": "rel-only", "selected_support": "relevant_unverified", "evidence_id": "ev-rel"},
                    {"occurrence_id": "verified-with-lex", "support_status": "supported", "selected_support": "relevant_unverified", "qualifier_status": "verified", "evidence_id": "ev-py"},
                    {"occurrence_id": "partial-with-lex", "support_status": "partial", "selected_support": "relevant_unverified", "qualifier_status": "unverified", "evidence_id": "ev-az"},
                    {"occurrence_id": "qfail-with-lex", "support_status": "supported", "selected_support": "relevant_unverified", "qualifier_status": "qualifier_failure", "evidence_id": "ev-sql"},
                    {"occurrence_id": "contradict-with-lex", "support_status": "contradicted", "selected_support": "relevant_unverified", "reviewed": True, "contradiction": True, "evidence_id": "ev-de"},
                ],
            }
        ]
    )

    states = {item["occurrence_id"]: item for item in rows[0]["coverage"]["states"]}
    assert states["rel-only"]["state"] == "U"
    assert states["rel-only"]["unknown_classification"] == "relevant_unverified"
    assert states["rel-only"]["retry_eligible"] is False
    assert states["verified-with-lex"]["state"] == "S"
    assert states["partial-with-lex"]["state"] == "P"
    assert states["qfail-with-lex"]["state"] == "P"
    assert states["qfail-with-lex"]["qualifier_failure"] is True
    assert states["contradict-with-lex"]["state"] == "E"
    assert states["contradict-with-lex"]["contradiction"] is True


def test_missing_review_metadata_remains_unknown_and_explicit_review_completes_e() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-review-provenance",
            "requirement_occurrences": [
                {"occurrence_id": "missing-rev", "category": "required", "source_wording": "Spark"},
                {"occurrence_id": "false-rev", "category": "required", "source_wording": "Flink"},
                {"occurrence_id": "explicit-rev", "category": "required", "source_wording": "Kafka"},
            ],
        }
    )
    assessments = assess_requirement_occurrences(
        occurrences,
        [
            {"occurrence_id": "missing-rev", "support_status": "not_evidenced"},
            {"occurrence_id": "false-rev", "support_status": "unsupported", "reviewed": False},
            {"occurrence_id": "explicit-rev", "support_status": "unsupported", "reviewed": True},
        ],
    )
    by_id = {row["occurrence_id"]: row for row in assessments}

    assert by_id["missing-rev"]["state"] == "U"
    assert by_id["missing-rev"]["assessment_complete"] is False
    assert by_id["missing-rev"]["retry_eligible"] is False
    assert by_id["missing-rev"]["unknown_classification"] == "legacy_unreviewed"
    assert by_id["missing-rev"]["retry_reason"] == "missing_review_provenance"

    assert by_id["false-rev"]["state"] == "U"
    assert by_id["false-rev"]["retry_eligible"] is False

    assert by_id["explicit-rev"]["state"] == "E"
    assert by_id["explicit-rev"]["assessment_complete"] is True
    assert by_id["explicit-rev"]["retry_eligible"] is False
    assert by_id["explicit-rev"]["contradiction"] is False

    rows = build_requirement_aware_rows(
        [
            {
                "job_url": "job-req-cov-missing-reviewed",
                "requirement_occurrences": [
                    {"occurrence_id": "req-no-rev", "category": "required", "source_wording": "Rust"}
                ],
                "requirement_coverage": [
                    {"requirement_id": "req-no-rev", "status": "not_evidenced"}
                ],
            }
        ]
    )
    assert rows[0]["coverage"]["states"][0]["state"] == "U"
    assert rows[0]["coverage"]["states"][0]["retry_eligible"] is False


def test_retry_classification_covers_provider_failure_unsupported_and_exhausted() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-retry-classes",
            "requirement_occurrences": [
                {"occurrence_id": "prov-fail", "category": "required", "source_wording": "Python"},
                {"occurrence_id": "unsupported", "category": "required", "source_wording": "Security clearance"},
                {"occurrence_id": "exhausted", "category": "required", "source_wording": "Docker"},
            ],
        }
    )
    assessments = assess_requirement_occurrences(
        occurrences,
        [
            {"occurrence_id": "prov-fail", "status": "assessment_failed", "provider_failure": True, "attempt_count": 1},
            {"occurrence_id": "unsupported", "unsupported_assessor": True},
            {"occurrence_id": "exhausted", "status": "assessment_failed", "provider_failure": True, "attempt_count": 2},
        ],
        max_attempts=2,
    )
    by_id = {row["occurrence_id"]: row for row in assessments}

    assert by_id["prov-fail"]["state"] == "U"
    assert by_id["prov-fail"]["retry_eligible"] is True
    assert by_id["prov-fail"]["unknown_classification"] == "retryable_failure"
    assert by_id["prov-fail"]["retry_reason"] == "provider_failure"

    assert by_id["unsupported"]["state"] == "U"
    assert by_id["unsupported"]["retry_eligible"] is False
    assert by_id["unsupported"]["unknown_classification"] == "structurally_unassessed"
    assert by_id["unsupported"]["retry_reason"] == "unsupported_assessor"

    assert by_id["exhausted"]["state"] == "U"
    assert by_id["exhausted"]["retry_eligible"] is False
    assert by_id["exhausted"]["unknown_classification"] == "attempt_budget_exhausted"
    assert by_id["exhausted"]["retry_reason"] == "attempt_budget_exhausted"


def test_composite_and_clause_with_unassessed_part_is_partial_and_preserves_denominator() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-composite-and",
            "requirement_occurrences": [
                {
                    "occurrence_id": "and-clause",
                    "category": "required",
                    "source_wording": "Python AND REST APIs",
                    "compound_operator": "AND",
                    "child_occurrence_ids": ["part-py", "part-rest"],
                },
                {"occurrence_id": "part-py", "category": "required", "source_wording": "Python"},
                {"occurrence_id": "part-rest", "category": "required", "source_wording": "REST APIs"},
            ],
        }
    )
    assessments = assess_requirement_occurrences(
        occurrences,
        [{"occurrence_id": "part-py", "support_status": "supported", "evidence_id": "ev-py"}],
    )
    summary = build_coverage_summary(assessments)
    by_id = {row["occurrence_id"]: row for row in assessments}

    assert by_id["and-clause"]["state"] == "P"
    assert by_id["and-clause"]["unmet_child_ids"] == ["part-rest"]
    assert summary["total"] == 1
    assert summary["required"]["total"] == 1
    assert summary["required"]["partial"] == 1
    assert summary["required"]["ratio"] == 0.0


def test_multiple_evidence_items_jointly_support_single_clause_without_inflating_denominator() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-multi-fact",
            "requirement_occurrences": [
                {
                    "occurrence_id": "clause-1",
                    "category": "required",
                    "source_wording": "Python AND REST APIs",
                    "qualifiers": {"parts": ["python", "rest_apis"]},
                }
            ],
        }
    )
    assessments = assess_requirement_occurrences(
        occurrences,
        [
            {"occurrence_id": "clause-1", "support_status": "partial", "supports_parts": ["python"], "evidence_id": "ev-1", "provenance_grade": 3},
            {"occurrence_id": "clause-1", "support_status": "partial", "supports_parts": ["rest_apis"], "evidence_id": "ev-2", "provenance_grade": 2},
        ],
    )
    summary = build_coverage_summary(assessments)

    assert len(summary["states"]) == 1
    assert summary["total"] == 1
    assert summary["states"][0]["state"] == "S"
    assert summary["states"][0]["evidence_ids"] == ["ev-1", "ev-2"]
    assert summary["states"][0]["unmet_parts"] == []
    assert summary["states"][0]["provenance"] == 2


def test_qualified_occurrences_do_not_share_evidence_and_generic_fallback_respects_conflicts() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-qualified-isolation",
            "requirement_occurrences": [
                {
                    "occurrence_id": "occ-academic",
                    "category": "required",
                    "source_requirement_id": "required_skill:python",
                    "source_wording": "Academic Python coursework",
                    "qualifiers": {"experience_context": "academic"},
                },
                {
                    "occurrence_id": "occ-prof",
                    "category": "required",
                    "source_requirement_id": "required_skill:python",
                    "source_wording": "Professional Python experience",
                    "qualifiers": {"experience_context": "professional"},
                },
                {
                    "occurrence_id": "occ-clause-b2",
                    "category": "required",
                    "source_requirement_id": "clause-german-c1",
                    "source_wording": "Fluent German C1",
                    "qualifiers": {"level": "C1"},
                },
            ],
        }
    )
    assessments = assess_requirement_occurrences(
        occurrences,
        [
            {
                "occurrence_id": "occ-academic",
                "requirement_id": "required_skill:python",
                "support_status": "supported",
                "qualifier_status": "verified",
                "evidence_id": "ev-acad",
            },
            {
                "requirement_id": "required_skill:german",
                "canonical_requirement_ids": ["clause-german-c1"],
                "support_status": "supported",
                "qualifiers": {"level": "B2"},
                "evidence_id": "ev-b2",
            },
        ],
    )
    by_id = {row["occurrence_id"]: row for row in assessments}

    assert by_id["occ-academic"]["state"] == "S"
    assert by_id["occ-prof"]["state"] == "U"
    assert by_id["occ-prof"]["evidence_ids"] == []
    assert by_id["occ-clause-b2"]["state"] == "U"


def test_academic_or_project_evidence_is_partial_when_professional_or_duration_qualifiers_unmet() -> None:
    occurrences = build_requirement_occurrences(
        {
            "job_url": "job-partial-qualifiers",
            "requirement_occurrences": [
                {
                    "occurrence_id": "azure-prod-2y",
                    "category": "required",
                    "source_wording": "2 years professional Azure deployment experience",
                    "qualifiers": {"experience_context": "professional", "duration_months": 24},
                },
                {
                    "occurrence_id": "python-prof",
                    "category": "required",
                    "source_wording": "Professional Python experience",
                    "qualifiers": {"experience_context": "professional"},
                },
            ],
        }
    )
    assessments = assess_requirement_occurrences(
        occurrences,
        [
            {
                "occurrence_id": "azure-prod-2y",
                "support_status": "supported",
                "source_section": "projects",
                "evidence_context": "student_project",
                "evidence_id": "ev-azure-student",
            },
            {
                "occurrence_id": "python-prof",
                "support_status": "supported",
                "source_section": "education",
                "evidence_id": "ev-python-acad",
            },
        ],
    )
    by_id = {row["occurrence_id"]: row for row in assessments}

    assert by_id["azure-prod-2y"]["state"] == "P"
    assert set(by_id["azure-prod-2y"]["unmet_qualifiers"]) == {"professional", "duration"}
    assert by_id["python-prof"]["state"] == "P"
    assert by_id["python-prof"]["unmet_qualifiers"] == ["professional"]


def test_global_support_tiers_precede_pareto_front_and_preserve_diagnostics_under_capacity() -> None:
    def make_row(
        identity: str,
        *,
        req_state: str,
        duties_state: str | None,
        req_ratio: float,
        duties_ratio: float | None,
    ) -> dict:
        states = [{"occurrence_id": f"{identity}-req", "category": "required", "state": req_state}]
        if duties_state is not None:
            states.append({"occurrence_id": f"{identity}-dut", "category": "duties", "state": duties_state})
        return {
            "canonical_job_identity": identity,
            "job_url": f"https://example.test/{identity}",
            "coverage": {
                "active_core_mask": {"required": True, "duties": duties_ratio is not None},
                "required": {
                    "supported": int(req_state == "S"),
                    "partial": int(req_state == "P"),
                    "not_evidenced": int(req_state == "E"),
                    "unknown": int(req_state == "U"),
                    "total": 1,
                    "ratio": req_ratio,
                    "active": True,
                },
                "duties": {
                    "supported": int(duties_state == "S") if duties_state else 0,
                    "partial": int(duties_state == "P") if duties_state else 0,
                    "not_evidenced": int(duties_state == "E") if duties_state else 0,
                    "unknown": int(duties_state == "U") if duties_state else 0,
                    "total": 1 if duties_ratio is not None else 0,
                    "ratio": duties_ratio,
                    "active": duties_ratio is not None,
                },
                "preferred": {"ratio": 0.0, "active": False},
                "evidence_validity_provenance": 2,
                "confirmed_critical_gaps": 0,
                "states": states,
            },
        }

    # front1-strong dominates front2-partial (both active_core_mask={T, T}), so front2-partial is Pareto front 2.
    # front1-e-na and front1-u-na have incomparable active_core_mask={T, F}, so both sit on Pareto front 1.
    rows = [
        make_row("front1-e-na", req_state="E", duties_state=None, req_ratio=0.0, duties_ratio=None),
        make_row("front1-u-na", req_state="U", duties_state=None, req_ratio=0.0, duties_ratio=None),
        make_row("front2-partial", req_state="P", duties_state="E", req_ratio=0.0, duties_ratio=0.0),
        make_row("front1-strong", req_state="S", duties_state="S", req_ratio=1.0, duties_ratio=1.0),
    ]

    result = select_requirement_aware_jobs(rows, capacity=3)
    admitted_ids = [row["canonical_job_identity"] for row in result["admitted"]]
    assert admitted_ids == ["front1-strong", "front2-partial", "front1-u-na"]

    by_id = {row["canonical_job_identity"]: row for row in result["rows"]}
    assert by_id["front2-partial"]["pareto_front"] == 2
    assert by_id["front2-partial"]["support_tier"] == "positive_support"
    assert by_id["front1-u-na"]["pareto_front"] == 1
    assert by_id["front1-u-na"]["support_tier"] == "unresolved"
    assert by_id["front1-e-na"]["pareto_front"] == 1
    assert by_id["front1-e-na"]["support_tier"] == "reviewed_no_support"
    assert by_id["front1-e-na"]["admitted"] is False
    assert by_id["front1-e-na"]["exclusion_reason"] == "capacity_exceeded"

    # Permutation invariance holds across support tiers and fronts.
    reversed_result = select_requirement_aware_jobs(list(reversed(rows)), capacity=3)
    assert [row["canonical_job_identity"] for row in reversed_result["rows"]] == [
        row["canonical_job_identity"] for row in result["rows"]
    ]
    assert reversed_result["decision_fingerprint"] == result["decision_fingerprint"]


def test_hard_screening_exclusions_are_not_restored_by_positive_support() -> None:
    rows = build_requirement_aware_rows(
        [
            {
                "job_url": "hard-excluded-strong",
                "hard_excluded": True,
                "filter_disposition": "hard_exclusion",
                "requirement_occurrences": [{"occurrence_id": "r1", "category": "required", "source_wording": "Python"}],
            },
            {
                "job_url": "eligible-unresolved",
                "requirement_occurrences": [{"occurrence_id": "r2", "category": "required", "source_wording": "Go"}],
            },
        ],
        {
            "hard-excluded-strong": [{"occurrence_id": "r1", "support_status": "supported", "evidence_id": "ev-1"}],
            "eligible-unresolved": [],
        },
    )

    result = select_requirement_aware_jobs(rows, capacity=5)
    assert [row["canonical_job_identity"] for row in result["admitted"]] == ["eligible-unresolved"]
    assert [row["canonical_job_identity"] for row in result["non_admitted"]] == ["hard-excluded-strong"]
    assert result["non_admitted"][0]["exclusion_reason"] == "hard_screening_exclusion"


def test_bounded_reassessment_resolving_u_to_support_reenters_admission_under_same_capacity() -> None:
    rows = build_requirement_aware_rows(
        [
            {
                "job_url": "job-retryable-u",
                "_assessment_complete": False,
                "_failure_derived": True,
                "_retry_eligible": True,
                "_assessment_attempts": 1,
                "requirement_occurrences": [{"occurrence_id": "py", "category": "required", "source_wording": "Python"}],
            },
            {
                "job_url": "job-reviewed-e",
                "requirement_occurrences": [{"occurrence_id": "go", "category": "required", "source_wording": "Go"}],
            },
            {
                "job_url": "job-unresolved-u",
                "requirement_occurrences": [{"occurrence_id": "rust", "category": "required", "source_wording": "Rust"}],
            },
        ],
        {
            "job-retryable-u": [{"occurrence_id": "py", "status": "assessment_failed", "provider_failure": True, "attempt_count": 1}],
            "job-reviewed-e": [{"occurrence_id": "go", "support_status": "unsupported", "reviewed": True}],
            "job-unresolved-u": [{"occurrence_id": "rust", "support_status": "relevant_unverified"}],
        },
    )

    calls: list[tuple[str, int]] = []

    def reassess(row: dict, retryable_states: list[dict], attempt: int) -> list[dict]:
        calls.append((row["canonical_job_identity"], attempt))
        return [{"occurrence_id": "py", "support_status": "partial", "evidence_id": "ev-py-retry", "qualifier_status": "unverified"}]

    result = select_requirement_aware_jobs(rows, capacity=1, reassess_fn=reassess, max_attempts=2)

    assert calls == [("job-retryable-u", 2)]
    assert result["admission_capacity"] == 1
    assert len(result["admitted"]) == 1
    assert result["admitted"][0]["canonical_job_identity"] == "job-retryable-u"
    assert result["admitted"][0]["support_tier"] == "positive_support"
    assert result["admitted"][0]["coverage"]["states"][0]["state"] == "P"


def test_bounded_reassessment_does_not_loop_when_attempts_exhausted() -> None:
    rows = build_requirement_aware_rows(
        [
            {
                "job_url": "job-stuck-u",
                "_assessment_complete": False,
                "_failure_derived": True,
                "_retry_eligible": True,
                "_assessment_attempts": 1,
                "requirement_occurrences": [{"occurrence_id": "py", "category": "required", "source_wording": "Python"}],
            },
            {
                "job_url": "job-structural-u",
                "education_requirements": [{"requirement_id": "edu-1", "value": "PhD"}],
            },
        ],
        {
            "job-stuck-u": [{"occurrence_id": "py", "status": "assessment_failed", "provider_failure": True, "attempt_count": 1}],
            "job-structural-u": [],
        },
    )

    calls: list[tuple[str, int]] = []

    def failing_reassess(row: dict, retryable_states: list[dict], attempt: int) -> list[dict]:
        calls.append((row["canonical_job_identity"], attempt))
        return [{"occurrence_id": "py", "status": "assessment_failed", "provider_failure": True, "attempt_count": attempt}]

    result = select_requirement_aware_jobs(rows, capacity=5, reassess_fn=failing_reassess, max_attempts=2)

    assert calls == [("job-stuck-u", 2)]
    stuck = next(row for row in result["rows"] if row["canonical_job_identity"] == "job-stuck-u")
    assert stuck["coverage"]["retry_eligible"] is False
    assert stuck["coverage"]["states"][0]["state"] == "U"
    assert stuck["coverage"]["states"][0]["retry_reason"] == "attempt_budget_exhausted"
    assert stuck["coverage"]["states"][0]["unknown_classification"] == "attempt_budget_exhausted"


def test_row_construction_rejects_stale_incomplete_failure_derived_and_reuses_valid() -> None:
    from fitcv.contracts import build_coverage_fingerprints

    req_occ = [{"occurrence_id": "req-1", "category": "required", "source_wording": "Python"}]
    stale_fp = build_coverage_fingerprints(
        requirement_contract="requirement_occurrence_v1",
        assessment_inputs={"job_identity": "job-stale-fp", "requirements": ["OldSkill"], "requirement_occurrences": req_occ},
        evidence_compatibility=[],
        retrieval_policy={"strategy": "lexical_v1", "top_k": 3},
        support_policy="requirement_aware_v1",
    )
    valid_fp = build_coverage_fingerprints(
        requirement_contract="requirement_occurrence_v1",
        assessment_inputs={"job_identity": "job-valid", "requirements": ["Python"], "requirement_occurrences": req_occ},
        evidence_compatibility=[],
        retrieval_policy={"strategy": "lexical_v1", "top_k": 3},
        support_policy="requirement_aware_v1",
    )

    jobs = [
        {
            "job_url": "job-stale-fp",
            "required_skills": ["Python"],
            "requirement_occurrences": req_occ,
            "coverage_fingerprints": stale_fp,
            "coverage": {
                "states": [{"occurrence_id": "req-1", "category": "required", "state": "S", "assessment_complete": True}],
                "required": {"supported": 1, "partial": 0, "total": 1, "ratio": 1.0, "active": True},
            },
            "requirement_coverage": [{"occurrence_id": "req-1", "support_status": "supported", "evidence_id": "ev-old"}],
        },
        {
            "job_url": "job-incomplete",
            "requirement_occurrences": req_occ,
            "coverage_summary": {"required": {"supported": 1, "total": 1, "ratio": 1.0, "active": True}},
            "requirement_coverage": [{"occurrence_id": "req-1", "support_status": "supported", "evidence_id": "ev-old"}],
        },
        {
            "job_url": "job-failure-derived",
            "requirement_occurrences": req_occ,
            "coverage": {
                "states": [{"occurrence_id": "req-1", "category": "required", "state": "S"}],
                "failure_derived": True,
            },
            "requirement_coverage": [{"occurrence_id": "req-1", "support_status": "supported", "evidence_id": "ev-old"}],
        },
        {
            "job_url": "job-valid",
            "required_skills": ["Python"],
            "requirement_occurrences": req_occ,
            "coverage_fingerprints": valid_fp,
            "coverage": {
                "states": [{"occurrence_id": "req-1", "category": "required", "state": "S", "assessment_complete": True}],
                "required": {"supported": 1, "partial": 0, "total": 1, "ratio": 1.0, "active": True},
                "duties": {"supported": 0, "partial": 0, "total": 0, "ratio": None, "active": False},
                "preferred": {"supported": 0, "partial": 0, "total": 0, "ratio": None, "active": False},
                "active_core_mask": {"required": True, "duties": False},
            },
        },
    ]

    rows = build_requirement_aware_rows(
        jobs,
        {
            "job-stale-fp": [{"occurrence_id": "req-1", "support_status": "unsupported", "reviewed": True}],
            "job-incomplete": [{"occurrence_id": "req-1", "support_status": "unsupported", "reviewed": True}],
            "job-failure-derived": [{"occurrence_id": "req-1", "support_status": "unsupported", "reviewed": True}],
        },
    )
    by_id = {row["canonical_job_identity"]: row for row in rows}

    for rejected_id in ("job-stale-fp", "job-incomplete", "job-failure-derived"):
        assert by_id[rejected_id]["coverage"]["states"][0]["state"] == "E"
        assert "coverage_summary" not in by_id[rejected_id]
        assert "requirement_coverage" not in by_id[rejected_id]
        assert "historical_coverage" in by_id[rejected_id]

    assert by_id["job-valid"]["coverage"]["states"][0]["state"] == "S"
    assert "historical_coverage" not in by_id["job-valid"]


def test_bounded_reassessment_stops_on_structural_exception_and_preserves_prior_evidence() -> None:
    rows = build_requirement_aware_rows(
        [
            {
                "job_url": "job-partial-retry",
                "_assessment_complete": False,
                "_failure_derived": True,
                "_retry_eligible": True,
                "_assessment_attempts": 1,
                "requirement_occurrences": [
                    {"occurrence_id": "r-keep", "category": "required", "source_wording": "Python"},
                    {"occurrence_id": "r-retry", "category": "required", "source_wording": "SQL"},
                ],
            },
            {
                "job_url": "job-structural-stop",
                "_assessment_complete": False,
                "_failure_derived": True,
                "_retry_eligible": True,
                "_assessment_attempts": 1,
                "requirement_occurrences": [
                    {"occurrence_id": "r-struct", "category": "required", "source_wording": "Docker"},
                ],
            },
        ],
        {
            "job-partial-retry": [
                {"occurrence_id": "r-keep", "support_status": "supported", "evidence_id": "ev-keep"},
                {"occurrence_id": "r-retry", "status": "assessment_failed", "provider_failure": True, "attempt_count": 1},
            ],
            "job-structural-stop": [
                {"occurrence_id": "r-struct", "status": "assessment_failed", "provider_failure": True, "attempt_count": 1},
            ],
        },
    )

    calls: list[tuple[str, int]] = []

    def reassess(row: dict, retryable_states: list[dict], attempt: int) -> list[dict]:
        calls.append((row["canonical_job_identity"], attempt))
        if row["canonical_job_identity"] == "job-structural-stop":
            raise ValueError("structural_schema_mismatch")
        return [{"occurrence_id": "r-retry", "support_status": "supported", "evidence_id": "ev-sql"}]

    result = select_requirement_aware_jobs(rows, capacity=1, reassess_fn=reassess, max_attempts=3)
    assert calls == [("job-partial-retry", 2), ("job-structural-stop", 2)]
    assert [row["canonical_job_identity"] for row in result["admitted"]] == ["job-partial-retry"]
    resolved_states = {s["occurrence_id"]: s for s in result["admitted"][0]["coverage"]["states"]}
    assert resolved_states["r-keep"]["state"] == "S"
    assert resolved_states["r-retry"]["state"] == "S"
    structural_row = next(r for r in result["rows"] if r["canonical_job_identity"] == "job-structural-stop")
    assert structural_row["coverage"]["states"][0]["state"] == "U"
    assert structural_row["coverage"]["states"][0]["retry_eligible"] is False
    assert structural_row["coverage"]["states"][0]["unknown_classification"] == "non_retryable_failure"


def test_capacity_boundary_global_tier_order_and_positive_tier_comparison_without_weights() -> None:
    def make(
        identity: str,
        *,
        req_states: list[str],
        duties_states: list[str] | None = None,
    ) -> dict:
        occurrences = [
            {"occurrence_id": f"{identity}-r{i}", "category": "required", "source_wording": f"Req {i}"}
            for i in range(len(req_states))
        ]
        evidence = []
        for i, st in enumerate(req_states):
            occ_id = f"{identity}-r{i}"
            if st == "S":
                evidence.append({"occurrence_id": occ_id, "support_status": "supported", "evidence_id": f"ev-{occ_id}"})
            elif st == "P":
                evidence.append({"occurrence_id": occ_id, "support_status": "transferable", "evidence_id": f"ev-{occ_id}"})
            elif st == "E":
                evidence.append({"occurrence_id": occ_id, "support_status": "unsupported", "reviewed": True})
            else:
                evidence.append({"occurrence_id": occ_id, "support_status": "relevant_unverified"})
        if duties_states is not None:
            for j, st in enumerate(duties_states):
                occ_id = f"{identity}-d{j}"
                occurrences.append({"occurrence_id": occ_id, "category": "duties", "source_wording": f"Duty {j}"})
                if st == "S":
                    evidence.append({"occurrence_id": occ_id, "support_status": "supported", "evidence_id": f"ev-{occ_id}", "evidence_role": "responsibility"})
                elif st == "P":
                    evidence.append({"occurrence_id": occ_id, "support_status": "partial", "evidence_id": f"ev-{occ_id}", "evidence_role": "responsibility"})
                elif st == "E":
                    evidence.append({"occurrence_id": occ_id, "support_status": "unsupported", "reviewed": True})
                else:
                    evidence.append({"occurrence_id": occ_id, "support_status": "relevant_unverified"})
        return build_requirement_aware_rows(
            [{"job_url": identity, "requirement_occurrences": occurrences}],
            {identity: evidence},
        )[0]

    # 1. Global S/P -> U -> E ordering
    tier_rows = [
        make("e-job", req_states=["E"]),
        make("u-job", req_states=["U"]),
        make("p-job", req_states=["P"]),
    ]
    assert [r["canonical_job_identity"] for r in select_requirement_aware_jobs(tier_rows, capacity=2)["admitted"]] == [
        "p-job",
        "u-job",
    ]

    # 2. Full S is never conflated with P
    s_vs_p = [
        make("a-partial-only", req_states=["P"]),
        make("z-full-only", req_states=["S"]),
    ]
    assert [r["canonical_job_identity"] for r in select_requirement_aware_jobs(s_vs_p, capacity=1)["admitted"]] == [
        "z-full-only"
    ]

    # 3. Same-mask: meaningful partial/transferable + responsibility support breaks capacity tie over E
    same_mask = [
        make("a-no-partial", req_states=["S", "E"], duties_states=["E"]),
        make("z-with-partial-and-duties", req_states=["S", "P"], duties_states=["P"]),
    ]
    same_mask_res = select_requirement_aware_jobs(same_mask, capacity=1)
    assert [r["canonical_job_identity"] for r in same_mask_res["admitted"]] == ["z-with-partial-and-duties"]
    assert same_mask_res["admitted"][0]["pareto_front"] == 1

    # 4. Cross-mask: do not mistake strong broad fit's front 2 for a weak
    # single-category job's independent front 1.
    cross_mask = [
        make("best", req_states=["S"] * 4, duties_states=["S"] * 4),
        make("strong", req_states=["S", "S", "S", "P"], duties_states=["S", "S", "S", "P"]),
        make("weak", req_states=["S", "E", "E", "E"]),
    ]
    cross_mask_result = select_requirement_aware_jobs(cross_mask, capacity=2)
    assert [r["canonical_job_identity"] for r in cross_mask_result["admitted"]] == ["best", "strong"]
    assert cross_mask_result["admitted"][1]["pareto_front"] == 2
    assert cross_mask_result["non_admitted"][0]["pareto_front"] == 1

    # 5. No extracted duties is not equivalent to assessed duties with no proof.
    incomplete = [
        make("a-unresolved-duty", req_states=["S"], duties_states=["U"]),
        make("z-no-duties", req_states=["S"]),
    ]
    assert select_requirement_aware_jobs(incomplete, capacity=1)["admitted"][0]["canonical_job_identity"] == "z-no-duties"
    assert select_requirement_aware_jobs(
        [make("a-reviewed-negative", req_states=["E"]), make("z-no-core", req_states=[])], capacity=1
    )["admitted"][0]["canonical_job_identity"] == "z-no-core"



def test_truthful_states_separate_relevance_missing_reviewed_e_and_responsibility_evidence() -> None:
    rows = build_requirement_aware_rows(
        [
            {
                "job_url": "job-truthful",
                "requirement_occurrences": [
                    {"occurrence_id": "req-rel", "category": "required", "source_wording": "Kubernetes"},
                    {"occurrence_id": "req-missing", "category": "required", "source_wording": "Spark"},
                    {"occurrence_id": "req-unreviewed-e", "category": "required", "source_wording": "Scala"},
                    {"occurrence_id": "req-reviewed-e", "category": "required", "source_wording": "Rust"},
                    {"occurrence_id": "req-mandatory-sql", "category": "required", "source_wording": "Build predictive models"},
                    {"occurrence_id": "dut-coord", "category": "duties", "source_wording": "Coordinate analytics"},
                ],
            },
            {
                "job_url": "job-confirmed-excluded",
                "hard_excluded": True,
                "legacy_exclusion_reasons": ["location_type_excluded"],
                "requirement_occurrences": [
                    {"occurrence_id": "req-py", "category": "required", "source_wording": "Python"},
                ],
            },
        ],
        {
            "job-truthful": [
                {"occurrence_id": "req-rel", "support_status": "relevant_unverified", "lexical_only": True, "evidence_id": "ev-rel"},
                {"occurrence_id": "req-unreviewed-e", "support_status": "unsupported"},
                {"occurrence_id": "req-reviewed-e", "support_status": "unsupported", "reviewed": True},
                # Responsibility evidence supports duties without fabricating mandatory requirement fulfillment
                {"occurrence_id": "dut-coord", "support_status": "supported", "evidence_id": "ev-resp", "evidence_role": "responsibility"},
                {"source_wording": "Build predictive models", "support_status": "supported", "evidence_id": "ev-resp-only", "evidence_role": "responsibility"},
            ],
            "job-confirmed-excluded": [
                {"occurrence_id": "req-py", "support_status": "supported", "evidence_id": "ev-py"},
            ],
        },
    )

    truthful_states = {s["occurrence_id"]: s["state"] for s in rows[0]["coverage"]["states"]}
    assert truthful_states["req-rel"] == "U"
    assert truthful_states["req-missing"] == "U"
    assert truthful_states["req-unreviewed-e"] == "U"
    assert truthful_states["req-reviewed-e"] == "E"
    assert truthful_states["req-mandatory-sql"] == "U"
    assert truthful_states["dut-coord"] == "S"

    decision = select_requirement_aware_jobs(rows, capacity=5)
    assert [r["canonical_job_identity"] for r in decision["admitted"]] == ["job-truthful"]
    assert decision["non_admitted"][0]["canonical_job_identity"] == "job-confirmed-excluded"
    assert decision["non_admitted"][0]["exclusion_reason"] == "hard_screening_exclusion"


def test_student_entry_level_role_not_hard_rejected_for_uncertain_seniority_inference() -> None:
    rows = build_requirement_aware_rows(
        [
            {
                "job_url": "working-student-inferred-seniority",
                "title": "Working Student – AI in Strategy",
                "experience_level": "Entry level",
                "seniority": "senior",
                "hard_excluded": True,
                "filter_disposition": "hard_exclusion",
                "legacy_exclusion_reasons": ["seniority_mismatch"],
                "requirement_occurrences": [
                    {"occurrence_id": "req-ai", "category": "required", "source_wording": "AI strategy"}
                ],
            },
            {
                "job_url": "working-student-confirmed-eligibility-fail",
                "title": "Working Student – AI in Strategy",
                "experience_level": "Entry level",
                "hard_excluded": True,
                "filter_disposition": "hard_exclusion",
                "legacy_exclusion_reasons": ["seniority_mismatch", "location_type_excluded"],
                "requirement_occurrences": [
                    {"occurrence_id": "req-ai", "category": "required", "source_wording": "AI strategy"}
                ],
            },
            {
                "job_url": "non-student-seniority-fail",
                "title": "Principal Data Scientist",
                "hard_excluded": True,
                "filter_disposition": "hard_exclusion",
                "legacy_exclusion_reasons": ["seniority_mismatch"],
                "requirement_occurrences": [
                    {"occurrence_id": "req-ai", "category": "required", "source_wording": "AI strategy"}
                ],
            },
        ],
        {
            "working-student-inferred-seniority": [{"occurrence_id": "req-ai", "support_status": "supported", "evidence_id": "ev-1"}],
            "working-student-confirmed-eligibility-fail": [{"occurrence_id": "req-ai", "support_status": "supported", "evidence_id": "ev-2"}],
            "non-student-seniority-fail": [{"occurrence_id": "req-ai", "support_status": "supported", "evidence_id": "ev-3"}],
        },
    )

    decision = select_requirement_aware_jobs(rows, capacity=5)
    assert [r["canonical_job_identity"] for r in decision["admitted"]] == ["working-student-inferred-seniority"]
    assert {r["canonical_job_identity"] for r in decision["non_admitted"]} == {
        "working-student-confirmed-eligibility-fail",
        "non-student-seniority-fail",
    }


def test_admission_respects_confirmed_eligibility_but_not_aggregate_clause_flags() -> None:
    coverage = {
        "required": {"ratio": 1.0},
        "duties": {"ratio": None},
        "confirmed_critical_gaps": 1,
    }
    result = select_requirement_aware_jobs(
        [
            {"job_url": "a-reject", "coverage": coverage, "eligibility_decision": "reject"},
            {"job_url": "b-confirmed", "coverage": coverage, "confirmed_eligibility_failed": True},
            {"job_url": "c-unresolved", "coverage": coverage, "eligibility_decision": "unknown"},
        ],
        capacity=1,
    )
    assert [row["job_url"] for row in result["admitted"]] == ["c-unresolved"]
    assert {row["exclusion_reason"] for row in result["non_admitted"]} == {"hard_screening_exclusion"}


@pytest.mark.parametrize(
    ("positive_state", "core_category"), [("S", "required"), ("P", "required"), ("P", "duties")]
)
def test_cutoff_rescue_never_displaces_clean_positive_support(positive_state, core_category):
    def row(name, states, category="required", **extra):
        wording = ["SQL", "forecasting", "dashboard", "reporting", "analysis"][:len(states)]
        coverage = build_coverage_summary(
            {"category": category, "state": state, "source_wording": word}
            for state, word in zip(states, wording, strict=True)
        )
        return {"job_url": name, "coverage": coverage, **extra}

    clean_short = row("clean-short", ["S"], description="Requirements:\n- SQL")
    clean_broad = row("clean-broad", ["S", "S", "S", "S", "E"])
    clean_last = row("clean-last", [positive_state, "E"], category=core_category)
    omitted = row("omitted", ["S"], description="Required qualifications:\n- SQL\n- Valid driver's licence")
    fallback = row(
        "fallback", [], enrich_reuse_status="enrichment_fallback",
        description="Build forecasting and dashboard tools.",
    )
    weak_fallback = row("weak", [], enrich_reuse_status="enrichment_fallback", description="Forecasting")
    blocked = row(
        "blocked", [], enrich_reuse_status="enrichment_fallback",
        description="Forecasting, dashboard and SQL", eligibility_decision="reject",
    )
    args = {"capacity": 4, "ai_capacity": 3, "candidate_profile_terms": ["forecasting", "dashboard", "SQL"]}
    result = select_requirement_aware_jobs(
        [blocked, fallback, weak_fallback, omitted, clean_broad, clean_last, clean_short], **args
    )
    assert [item["job_url"] for item in result["admitted"][:3]] == ["clean-short", "clean-broad", "clean-last"]
    assert result["uncertain_rescue_count"] == 0

    replaceable = row("clean-unresolved", ["U"])
    rescue_result = select_requirement_aware_jobs(
        [blocked, fallback, weak_fallback, omitted, clean_broad, replaceable, clean_short], **args
    )
    assert [item["job_url"] for item in rescue_result["admitted"]] == [
        "clean-short", "clean-broad", "fallback", "clean-unresolved"
    ]
    assert rescue_result["uncertain_rescue_count"] == 1
    assert rescue_result["admitted"][2]["admission_reason"] == "uncertain_raw_profile_match_reserve"
    by_name = {item["job_url"]: item for item in result["rows"]}
    assert by_name["clean-short"]["shortlist_uncertainty_reasons"] == []
    assert by_name["omitted"]["shortlist_uncertainty_reasons"] == ["raw_required_bullet_not_represented"]
    assert by_name["omitted"]["shortlist_unverified_source_clauses"]
    assert by_name["omitted"]["coverage"]["required"]["ratio"] == 1.0  # Fit is not rewritten.
    assert by_name["blocked"]["exclusion_reason"] == "hard_screening_exclusion"

    tiny_budget = select_requirement_aware_jobs([fallback, clean_short], **{**args, "ai_capacity": 1})
    assert tiny_budget["admitted"][0]["job_url"] == "clean-short"
    assert tiny_budget["uncertain_rescue_count"] == 0
    clean_result = select_requirement_aware_jobs([clean_broad, clean_last, clean_short], **args)
    assert [item["job_url"] for item in clean_result["admitted"]] == ["clean-short", "clean-broad", "clean-last"]
    assert clean_result["uncertain_rescue_count"] == 0


@pytest.mark.parametrize("word", ["license", "licenses", "licence", "licences"])
def test_cutoff_recognizes_license_number_and_spelling_without_false_omissions(word):
    from fitcv.shortlist_selection import _unrepresented_required_bullets

    clause = f"- Valid electrician {word}."
    assert _unrepresented_required_bullets("Requirements:\n" + clause, ["SQL"]) == [clause[2:]]
    assert _unrepresented_required_bullets("Requirements:\n" + clause, ["Valid electrician license"]) == []


@pytest.mark.parametrize(
    ("sql_months", "python_months", "expected", "proof_branch"),
    [
        ([3], [], "P", "sql"),
        ([None], [], "P", "sql"),
        ([13, 12], [], "P", "sql"),  # Unrelated evidence durations are not summed.
        ([3], [24], "S", "python"),
        ([24], [], "S", "sql"),
    ],
)
def test_grounded_or_group_requires_shared_duration(sql_months, python_months, expected, proof_branch) -> None:
    occurrences = build_requirement_occurrences({
        "job_url": "group-duration",
        "requirement_occurrences": [
            {
                "occurrence_id": "group", "category": "required",
                "source_wording": "Two years with SQL or Python",
                "compound_operator": "OR", "child_occurrence_ids": ["sql", "python"],
                "qualifiers": {"duration": {"months": 24, "comparator": "gte"}},
            },
            {"occurrence_id": "sql", "category": "required", "source_wording": "SQL"},
            {"occurrence_id": "python", "category": "required", "source_wording": "Python"},
        ],
    })
    evidence = [
        {
            "occurrence_id": skill, "evidence_id": f"{skill}-{index}",
            "support_status": "supported", "duration_months": months,
            "qualifier_status": "verified", "supporting_qualifiers": ["duration"],
        }
        for skill, durations in (("sql", sql_months), ("python", python_months))
        for index, months in enumerate(durations)
    ]
    coverage = build_coverage_summary(assess_requirement_occurrences(occurrences, evidence))
    parent = coverage["states"][0]
    assert parent["state"] == expected
    assert parent["satisfying_child_ids"] == [proof_branch]
    assert parent["unmet_qualifiers"] == ([] if expected == "S" else ["duration"])
    if sql_months == [None]:
        assert parent["qualifier_failure"] is False
    assert coverage["required"]["ratio"] == (1.0 if expected == "S" else 0.0)


def test_pareto_duplicate_vectors_keep_each_row_and_compare_once_per_mask(monkeypatch) -> None:
    from fitcv import shortlist_selection

    real_compare = shortlist_selection._dominates_metrics
    comparisons = 0

    def counted(left, right):
        nonlocal comparisons
        comparisons += 1
        return real_compare(left, right)

    monkeypatch.setattr(shortlist_selection, "_dominates_metrics", counted)

    def row(url, ratio, required_active=True):
        return {
            "job_url": url,
            "coverage": {
                "active_core_mask": {"required": required_active, "duties": False},
                "required": {"ratio": ratio},
            },
        }

    rows = [row(f"winner-{idx:03}", 1.0) for idx in reversed(range(100))]
    rows += [row("lower", 0.5), row("other-mask", 0.5, required_active=False)]
    fronts = build_pareto_fronts(rows)
    assert [item["job_url"] for item in fronts[0]] == [
        "other-mask", *(f"winner-{idx:03}" for idx in range(100))
    ]
    assert [item["job_url"] for item in fronts[1]] == ["lower"]
    assert comparisons == 1


def test_shared_child_proof_does_not_inherit_the_stricter_parent_globally() -> None:
    def clause(occurrence_id, **kwargs):
        return {"occurrence_id": occurrence_id, "category": "required", "source_wording": occurrence_id, **kwargs}

    occurrences = build_requirement_occurrences({
        "job_url": "two-parents",
        "requirement_occurrences": [
            clause("strict", compound_operator="OR", child_occurrence_ids=["SQL", "Python"],
                   qualifiers={"duration": {"months": 24, "comparator": "gte"}}),
            clause("plain", compound_operator="OR", child_occurrence_ids=["SQL", "R"]),
            clause("SQL"), clause("Python"), clause("R"),
        ],
    })
    coverage = build_coverage_summary(assess_requirement_occurrences(occurrences, [{
        "occurrence_id": "SQL", "evidence_id": "sql", "support_status": "supported", "duration_months": 3,
    }]))
    by_id = {row["occurrence_id"]: row for row in coverage["states"]}
    assert by_id["strict"]["state"] == "P"
    assert by_id["strict"]["unmet_qualifiers"] == ["duration"]
    assert by_id["plain"]["state"] == "S"
    sql = next(row for row in coverage["compound_diagnostics"] if row["occurrence_id"] == "SQL")
    assert sql["state"] == "S"
    assert sql["evidence_findings"][0]["unmet_qualifiers"] == []


def test_unverified_required_group_marks_extraction_uncertain_without_raw_bullets() -> None:
    row = {
        "job_url": "group-uncertain",
        "description": "Use PostgreSQL or MySQL in addition to reporting.",
        "mandatory_clauses": [{
            "required": True, "compound_operator": "OR", "source_grounding": "unverified",
        }],
        "coverage": build_coverage_summary([{
            "occurrence_id": "reporting", "category": "required", "state": "S",
            "source_wording": "Reporting",
        }]),
    }
    result = select_requirement_aware_jobs([row], capacity=1)
    admitted = result["admitted"][0]
    assert admitted["shortlist_extraction_confidence"] == "uncertain"
    assert admitted["shortlist_uncertainty_reasons"] == ["unverified_compound_requirement"]
    assert admitted["coverage"]["required"]["ratio"] == 1.0


@pytest.mark.parametrize(
    ("second_branch", "second_duration", "expected"),
    [("sql", 24, "S"), ("python", 24, "P"), ("sql", 3, "P")],
)
def test_shared_required_parts_combine_only_within_the_same_qualified_branch(
    second_branch, second_duration, expected,
) -> None:
    occurrences = build_requirement_occurrences({
        "job_url": "group-parts",
        "requirement_occurrences": [
            {
                "occurrence_id": "group", "category": "required",
                "source_wording": "SQL or Python with two years of experience in ingestion and testing",
                "compound_operator": "OR", "child_occurrence_ids": ["sql", "python"],
                "qualifiers": {
                    "duration": {"months": 24, "comparator": "gte"},
                    "required_parts": ["ingestion", "testing"],
                },
            },
            {"occurrence_id": "sql", "category": "required", "source_wording": "SQL"},
            {"occurrence_id": "python", "category": "required", "source_wording": "Python"},
        ],
    })
    coverage = build_coverage_summary(assess_requirement_occurrences(occurrences, [
        {"occurrence_id": "sql", "evidence_id": "ingest", "support_status": "partial",
         "supports_parts": ["ingestion"], "duration_months": 24},
        {"occurrence_id": second_branch, "evidence_id": "test", "support_status": "partial",
         "supports_parts": ["testing"], "duration_months": second_duration},
    ]))
    parent = coverage["states"][0]
    assert parent["state"] == expected
    assert coverage["required"]["ratio"] == (1.0 if expected == "S" else 0.0)
    if expected == "S":
        assert parent["evidence_ids"] == ["ingest", "test"]
        assert parent["satisfying_child_ids"] == ["sql"]
    else:
        assert "required_parts" in parent["unmet_qualifiers"]


@pytest.mark.parametrize(
    ("right_operator", "right_duration", "reporting_parts", "expected"),
    [
        ("AND", 24, [], "S"),
        ("OR", 24, [], "P"),
        ("OR", 24, ["ingestion"], "S"),
        ("AND", 3, [], "P"),
    ],
)
def test_shared_parts_combine_across_and_leaves_but_not_or_alternatives(
    right_operator, right_duration, reporting_parts, expected,
) -> None:
    def clause(occurrence_id, **kwargs):
        return {"occurrence_id": occurrence_id, "category": "required", "source_wording": occurrence_id, **kwargs}

    occurrences = build_requirement_occurrences({
        "job_url": "group-parts-path",
        "requirement_occurrences": [
            clause("group", compound_operator="AND", child_occurrence_ids=["reporting", "nested"], qualifiers={
                "duration": {"months": 24, "comparator": "gte"}, "required_parts": ["ingestion", "testing"],
            }),
            clause("nested", compound_operator=right_operator, child_occurrence_ids=["sql", "python"]),
            clause("reporting"), clause("sql"), clause("python"),
        ],
    })
    coverage = build_coverage_summary(assess_requirement_occurrences(occurrences, [
        {"occurrence_id": "reporting", "evidence_id": "rep", "support_status": "supported", "duration_months": 24,
         "supports_parts": reporting_parts},
        {"occurrence_id": "sql", "evidence_id": "ingest", "support_status": "supported", "duration_months": 24,
         "supports_parts": ["ingestion"]},
        {"occurrence_id": "python", "evidence_id": "test", "support_status": "supported",
         "duration_months": right_duration, "supports_parts": ["testing"]},
    ]))
    parent = coverage["states"][0]
    assert parent["state"] == expected
    assert ("required_parts" in parent["unmet_qualifiers"]) is (expected == "P")


def test_leaf_diagnostic_is_independent_of_its_only_strict_parent() -> None:
    occurrences = build_requirement_occurrences({
        "job_url": "strict-only",
        "requirement_occurrences": [
            {"occurrence_id": "group", "category": "required", "source_wording": "Two years of SQL or Python",
             "compound_operator": "OR", "child_occurrence_ids": ["sql", "python"],
             "qualifiers": {"duration": {"months": 24, "comparator": "gte"}}},
            {"occurrence_id": "sql", "category": "required", "source_wording": "SQL"},
            {"occurrence_id": "python", "category": "required", "source_wording": "Python"},
        ],
    })
    coverage = build_coverage_summary(assess_requirement_occurrences(occurrences, [
        {"occurrence_id": "sql", "evidence_id": "sql-evidence", "support_status": "supported", "duration_months": 3},
    ]))
    parent = coverage["states"][0]
    assert parent["state"] == "P"
    assert parent["unmet_qualifiers"] == ["duration"]
    child = next(row for row in coverage["compound_diagnostics"] if row["occurrence_id"] == "sql")
    assert child["state"] == "S"
    assert child["evidence_findings"][0]["unmet_qualifiers"] == []


def test_transferable_leaf_is_not_promoted_by_a_full_and_siblings_parts() -> None:
    occurrences = build_requirement_occurrences({
        "job_url": "group-transferable-parts",
        "requirement_occurrences": [
            {"occurrence_id": "group", "category": "required", "source_wording": "SQL and Python",
             "compound_operator": "AND", "child_occurrence_ids": ["sql", "python"],
             "qualifiers": {"required_parts": ["ingestion", "testing"]}},
            {"occurrence_id": "sql", "category": "required", "source_wording": "SQL"},
            {"occurrence_id": "python", "category": "required", "source_wording": "Python"},
        ],
    })
    coverage = build_coverage_summary(assess_requirement_occurrences(occurrences, [
        {"occurrence_id": "sql", "evidence_id": "ingest", "support_status": "transferable",
         "supports_parts": ["ingestion"]},
        {"occurrence_id": "python", "evidence_id": "test", "support_status": "supported",
         "supports_parts": ["testing"]},
    ]))
    assert coverage["states"][0]["state"] == "P"
    assert coverage["required"]["ratio"] == 0.0
    leaf = next(row for row in coverage["compound_diagnostics"] if row["occurrence_id"] == "sql")
    assert leaf["state"] == "P"


@pytest.mark.parametrize(
    ("operator", "sql_status", "sql_parts", "sql_duration", "expected"),
    [
        ("AND", "partial", ["ingestion"], 24, "S"),
        ("OR", "partial", ["ingestion"], 24, "P"),
        ("AND", "transferable", ["ingestion", "testing"], 24, "P"),
        ("AND", "relevant_unverified", ["ingestion"], 24, "P"),
        ("AND", "partial", [], 24, "P"),
        ("AND", "partial", ["ingestion"], None, "P"),
        ("AND", "partial", ["ingestion"], 3, "P"),
    ],
)
def test_group_combines_only_direct_qualified_named_part_donors(
    operator, sql_status, sql_parts, sql_duration, expected,
) -> None:
    occurrences = build_requirement_occurrences({
        "job_url": "partial-donors",
        "requirement_occurrences": [
            {"occurrence_id": "group", "category": "required", "source_wording": "SQL plus Python",
             "compound_operator": operator, "child_occurrence_ids": ["sql", "python"],
             "qualifiers": {"required_parts": ["ingestion", "testing"],
                            "duration": {"months": 24, "comparator": "gte"}}},
            {"occurrence_id": "sql", "category": "required", "source_wording": "SQL"},
            {"occurrence_id": "python", "category": "required", "source_wording": "Python"},
        ],
    })
    coverage = build_coverage_summary(assess_requirement_occurrences(occurrences, [
        {"occurrence_id": "sql", "evidence_id": "ingest", "support_status": sql_status,
         "supports_parts": sql_parts, "duration_months": sql_duration},
        {"occurrence_id": "python", "evidence_id": "test", "support_status": "partial",
         "supports_parts": ["testing"], "duration_months": 24},
    ]))
    assert coverage["states"][0]["state"] == expected
    assert {row["occurrence_id"]: row for row in coverage["compound_diagnostics"]}["python"]["state"] == "P"


@pytest.mark.parametrize("with_witness", [True, False])
def test_nested_or_checks_its_own_parts_before_pruning_inherited_options(with_witness) -> None:
    def clause(occurrence_id, **kwargs):
        return {"occurrence_id": occurrence_id, "category": "required", "source_wording": occurrence_id, **kwargs}

    ancestor_parts = ["common", *(f"extra-{i:03d}" for i in range(128))]
    decoys = [f"decoy-{i}" for i in range(128)]
    alternatives = [*decoys, "witness"]
    occurrences = build_requirement_occurrences({
        "job_url": "many-nested-or-alternatives",
        "requirement_occurrences": [
            clause("parent", compound_operator="AND", child_occurrence_ids=["choice", "other"],
                   qualifiers={"required_parts": ancestor_parts}),
            clause("choice", compound_operator="OR", child_occurrence_ids=alternatives,
                   qualifiers={"required_parts": ["local-proof"]}),
            clause("other"), *(clause(value) for value in alternatives),
        ],
    })

    def evidence(occurrence_id, parts):
        return {"occurrence_id": occurrence_id, "evidence_id": occurrence_id,
                "support_status": "supported", "supports_parts": parts}

    coverage = build_coverage_summary(assess_requirement_occurrences(occurrences, [
        evidence("other", ancestor_parts),
        *(evidence(decoy, ["common", f"extra-{i:03d}"]) for i, decoy in enumerate(decoys)),
        *([evidence("witness", ["local-proof"])] if with_witness else []),
    ]))
    assert coverage["states"][0]["state"] == ("S" if with_witness else "P")
    assert coverage["required"]["ratio"] == (1.0 if with_witness else 0.0)


def test_pruned_inherited_part_paths_mark_part_search_as_incomplete() -> None:
    def clause(occurrence_id, **kwargs):
        return {"occurrence_id": occurrence_id, "category": "required", "source_wording": occurrence_id, **kwargs}

    ancestor_parts = ["common", *(f"extra-{i:03d}" for i in range(128))]
    decoys = [f"decoy-{i}" for i in range(128)]
    alternatives = [*decoys, "witness"]
    occurrences = build_requirement_occurrences({
        "job_url": "many-valid-inherited-alternatives",
        "requirement_occurrences": [
            clause("parent", compound_operator="AND", child_occurrence_ids=["choice", "other"],
                   qualifiers={"required_parts": [*ancestor_parts, "needed"]}),
            clause("choice", compound_operator="OR", child_occurrence_ids=alternatives,
                   qualifiers={"required_parts": ["local-proof"]}),
            clause("other"), *(clause(value) for value in alternatives),
        ],
    })

    def evidence(occurrence_id, parts):
        return {"occurrence_id": occurrence_id, "evidence_id": occurrence_id,
                "support_status": "supported", "supports_parts": parts}

    coverage = build_coverage_summary(assess_requirement_occurrences(occurrences, [
        evidence("other", ancestor_parts),
        *(evidence(decoy, ["local-proof", "common", f"extra-{i:03d}"]) for i, decoy in enumerate(decoys)),
        evidence("witness", ["local-proof", "needed"]),
    ]))
    parent = coverage["states"][0]
    assert parent["state"] == "P"  # The bounded search cannot establish a full path.
    assert parent["part_path_search_truncated"] is True
    assert "required_parts" not in parent["unmet_qualifiers"]  # Not a confirmed gap.
    assert coverage["compound_diagnostics"][0]["state"] == "S"


def test_shortlist_does_not_carry_obsolete_source_excerpt_into_clean_assessment():
    from fitcv.shortlist_selection import _stamp_extraction_confidence

    row = {
        "shortlist_unverified_source_clauses": ["obsolete posting requirement"],
        "coverage": {
            "required": {"active": True, "supported": 1, "partial": 0, "total": 1, "ratio": 1.0},
            "states": [{"source_wording": "Python", "category": "required"}],
        },
    }
    _stamp_extraction_confidence(row, None, "Required qualifications:\n- Python")
    assert row["shortlist_extraction_confidence"] == "no_uncertainty_signal"
    assert "shortlist_unverified_source_clauses" not in row



def test_degraded_profile_fallback_preserves_capacity_and_hard_conflicts():
    coverage = build_coverage_summary([{"category":"duties", "state":"U", "source_wording":"Some unassessed task"}])
    rows = [
        {"job_url":"a-unrelated", "title":"Cashier", "coverage":coverage},
        {"job_url":"z-target", "title":"Data analyst", "job_family":"analytics", "coverage":coverage, "enrich_reuse_status":"enrichment_fallback", "description":"Apply SQL and Python", "rule_filter_marks":[{"code":"objective_credential_review"}]},
        {"job_url":"b-adjacent", "title":"Market analytics assistant", "coverage":coverage, "description":"Apply Python and SQL"},
        {"job_url":"c-conflict", "title":"Data scientist", "job_family":"analytics", "coverage":coverage, "description":"Apply SQL and Python", "rejection_reasons":["objective_credential_conflict"]},
    ]
    kwargs = {"capacity":2, "candidate_profile_terms":["SQL","Python","market analytics"], "candidate_profile":{"search_preferences":{"role_families":["analytics"],"target_role":"data analyst"}}}
    first = select_requirement_aware_jobs(rows, **kwargs)
    second = select_requirement_aware_jobs(list(reversed(rows)), **kwargs)
    expected = ["z-target", "b-adjacent"]
    assert [row["job_url"] for row in first["admitted"]] == expected
    assert [row["job_url"] for row in second["admitted"]] == expected
    assert first["decision_fingerprint"] == second["decision_fingerprint"]
    assert first["degraded_selection"]["fallback_used"]
    assert first["admitted"][0]["objective_credential_review"]
    assert next(row for row in first["rows"] if row["job_url"]=="c-conflict")["exclusion_reason"] == "hard_screening_exclusion"
    assert all(row["coverage"]["unknown_rate"] == 1.0 for row in first["admitted"])



def test_degraded_selection_recovers_open_ended_internship_from_role_family_alias():
    coverage = build_coverage_summary([{"category":"duties", "state":"U", "source_wording":"Own a project"}])
    rows = [
        {"job_url":"a-unrelated", "title":"Hotel service", "coverage":coverage},
        {"job_url":"z-builder", "title":"Build your own internship", "job_family":"AI engineering", "coverage":coverage},
    ]
    result = select_requirement_aware_jobs(rows, capacity=1,
        candidate_profile_terms=["machine learning", "agentic AI", "prompt engineering"],
        candidate_profile={"search_preferences":{"role_families":["ml_engineering"]}},
        fallback_config={"role_taxonomy":{"canonical_role_by_alias":{"ai engineer":"machine learning engineer"}, "role_family_by_role":{"machine learning engineer":"ml_engineering"}}},
    )
    assert result["admitted"][0]["job_url"] == "z-builder"
    assert result["admitted"][0]["shortlist_fallback_signals"]["inferred_family"] == "ml_engineering"



def test_compound_family_fallback_requires_title_and_skill_corroboration():
    coverage = build_coverage_summary([{"category":"duties", "state":"U", "source_wording":"Some unassessed task"}])
    rows = [
        {"job_url":"lab", "title":"Laboratory analytics", "job_family":"laboratory_analytics", "description":"Operate lab instruments", "coverage":coverage},
        {"job_url":"business", "title":"Business analytics", "job_family":"business_analytics", "description":"Use Python and SQL", "coverage":coverage},
    ]
    result=select_requirement_aware_jobs(rows, capacity=1, candidate_profile_terms=["SQL", "Python"], candidate_profile={"search_preferences":{"role_families":["analytics"]}})
    assert result["admitted"][0]["job_url"] == "business"
    assert result["admitted"][0]["shortlist_fallback_signals"]["role_fit"] == 0.65
    assert result["non_admitted"][0]["shortlist_fallback_signals"]["role_fit"] == 0.0
