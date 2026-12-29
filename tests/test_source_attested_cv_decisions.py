"""Source-attested compound decisions at the actual strict Stage 7 gate."""
from pathlib import Path

import pytest
import yaml

from fitcv.agentic_cv_analysis import analyze_ranked_job
from fitcv.pipeline_stage_runner import build_stage_6_to_7_handoff
from test_source_attested_requirements import clause, job, run


def analyze_compound(clauses, source, *, mode="strict"):
    profile = yaml.safe_load(Path("data/candidate_profile.v2.sample.yaml").read_text(encoding="utf-8"))
    ranked = run(job(source, clauses))
    ranked.update(baseline_fit=.8, baseline_fit_label="strong", ranking_fit_label="strong",
                  ai_score=.8, score_status="valid", final_rank=1, baseline_rank=1)
    ranked["stage6_to_stage7_handoff"] = build_stage_6_to_7_handoff(ranked, profile=profile)
    config = {"pipeline": {"evidence_top_k": 3},
              "ranking_policy": {"fit_label_thresholds": {"strong": .7, "stretch": .4}},
              "cv_analysis": {"experience_evidence_mode": mode},
              "evidence_retrieval": {"semantic_alignment": {"enabled": False}}}
    return ranked, analyze_ranked_job(ranked, profile, config)


@pytest.mark.parametrize("mode", ["strict", "full"])
@pytest.mark.parametrize("op,connector,expected", [("OR", "or", "ready_for_generation"), ("AND", "and", "skipped_fit_gate")])
def test_stage7_professional_gate_obeys_source_compound(op, connector, expected, mode):
    source = f"Python {connector} professional experience with Kubernetes"
    ranked, result = analyze_compound([
        clause("root", source, compound_operator=op, child_occurrence_ids=["py", "kube"]),
        clause("py", "Python", kind="required_skill", skill="Python"),
        clause("kube", "professional experience with Kubernetes", kind="required_skill", skill="Kubernetes"),
    ], source, mode=mode)
    assert ranked["clause_coverage"]["required"]["supported"] == int(op == "OR")
    assert result["status"] == expected
    gaps = result["experience_evidence_summary"]["professional_experience"]["unverified_requirement_ids"]
    assert bool(gaps) == (op == "AND")
    if op == "OR":
        assert not result["uncertainties"]
        assert any(r["source_requirement_id"] == "kube" and r["selected_support"] != "verified"
                   for r in result["requirement_coverage"])


@pytest.mark.parametrize("other,blocked", [("Rust", False), ("professional experience with Rust", True)])
def test_unresolved_or_only_professional_gate_if_all_paths_require_it(other, blocked):
    source = f"{other} or professional experience with Kubernetes"
    ranked, result = analyze_compound([
        clause("root", source, compound_operator="OR", child_occurrence_ids=["rust", "kube"]),
        clause("rust", other, kind="required_skill", skill="Rust"),
        clause("kube", "professional experience with Kubernetes", kind="required_skill", skill="Kubernetes"),
    ], source)
    assert ranked["clause_coverage"]["required"]["supported"] == 0
    assert (result["status"] == "skipped_fit_gate") == blocked
    assert result["uncertainties"]
    assert any("alternative" in row["question"].lower() for row in result["uncertainties"])


def test_satisfied_nested_or_does_not_block_independent_and_gap():
    source = "(Python or professional experience with Kubernetes) and Rust"
    ranked, result = analyze_compound([
        clause("root", source, compound_operator="AND", child_occurrence_ids=["alternative", "rust"]),
        clause("alternative", "Python or professional experience with Kubernetes", compound_operator="OR", child_occurrence_ids=["py", "kube"]),
        clause("py", "Python", kind="required_skill", skill="Python"),
        clause("kube", "professional experience with Kubernetes", kind="required_skill", skill="Kubernetes"),
        clause("rust", "Rust", kind="required_skill", skill="Rust"),
    ], source)
    assert ranked["clause_coverage"]["required"]["partial"] == 1
    assert result["status"] == "ready_for_generation"
    assert not result["experience_evidence_summary"]["professional_experience"]["unverified_requirement_ids"]
    assert {row["affected_fact"] for row in result["uncertainties"]} == {"Rust"}


def test_shared_professional_scope_is_not_waived_by_bare_alternative_label():
    source = "Professional experience with Rust or Kubernetes"
    rust = clause("rust", "Rust", kind="required_skill", skill="Rust")
    rust["value"] = "Professional experience with Rust"
    ranked, result = analyze_compound([
        clause("root", source, compound_operator="OR", child_occurrence_ids=["rust", "kube"]),
        rust, clause("kube", "Kubernetes", kind="required_skill", skill="Kubernetes"),
    ], source)
    assert ranked["clause_coverage"]["required"]["supported"] == 0
    assert result["status"] == "skipped_fit_gate"
