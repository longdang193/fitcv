"""Regression controls for source-attested proof identity."""
import pytest

from test_source_attested_requirements import clause, job, run
from fitcv.evidence import build_required_skill_descriptors


@pytest.mark.parametrize("value", ["Kubernetes", "Python and Kubernetes", "advanced Python"])
def test_value_cannot_invent_a_skill_or_qualifier_when_source_is_bare(value):
    record = clause("py", "Python", kind="required_skill", skill="Python")
    record["value"] = value
    j = job("Python", [record])
    assert not build_required_skill_descriptors(j, {})
    result = run(j)
    assert result["coverage"]["required"]["supported"] == 0
    assert result["coverage"]["required"]["partial"] == 0


def test_structural_skill_anchor_cannot_prove_different_extracted_meaning():
    record = clause("py", "Experience with Python", kind="required_skill", skill="Python")
    record["value"] = "Experience with Kubernetes"
    result = run(job("Experience with Python", [record]))
    assert result["coverage"]["required"]["supported"] == 0
    assert result["coverage"]["required"]["partial"] == 0


def test_mislabeled_compound_child_does_not_inherit_matching_evidence():
    source = "Python and Kubernetes"
    py = clause("py", "Python", kind="required_skill", skill="Python")
    py["value"] = "Rust"
    j = job(source, [
        clause("group", source, compound_operator="AND", child_occurrence_ids=["py", "kube"]),
        py, clause("kube", "Kubernetes", kind="required_skill", skill="Kubernetes"),
    ])
    result = run(j)
    assert result["coverage"]["required"]["supported"] == 0
    assert result["coverage"]["required"]["partial"] == 0
    assert not any(d.get("source_requirement_id") == "py" for d in build_required_skill_descriptors(j, {}))


def test_source_value_whitespace_case_punctuation_are_not_semantic_mismatch():
    record = clause("py", "Python", kind="required_skill", skill="Python")
    record["value"] = "PYTHON."
    j = job("Python", [record])
    assert build_required_skill_descriptors(j, {})
    assert run(j)["coverage"]["required"]["supported"] == 1


def test_literal_shared_compound_scope_is_not_rejected_as_invented_meaning():
    source = "Confident in Python or Kubernetes"
    py = clause("py", "Python", kind="required_skill", skill="Python")
    py["value"] = "Confident in Python"
    kube = clause("kube", "Kubernetes", kind="required_skill", skill="Kubernetes")
    kube["value"] = "Confident in Kubernetes"
    j = job(source, [
        clause("group", source, compound_operator="OR", child_occurrence_ids=["py", "kube"]), py, kube,
    ])
    descriptors = build_required_skill_descriptors(j, {})
    assert {d["source_requirement_id"] for d in descriptors} == {"py", "kube"}
    assert all(d.get("shared_source_scope_unverified") for d in descriptors)
    assert run(j)["coverage"]["required"]["supported"] == 0


def test_trusted_whole_skill_alias_keeps_bare_source_proof():
    record = clause("excel", "Excel", kind="required_skill", skill="Excel")
    record["value"] = "Microsoft Excel"
    j = job("Excel", [record])
    cfg = {"skill_synonyms": {"excel": "microsoft excel"}}
    descriptors = build_required_skill_descriptors(j, cfg)
    assert len(descriptors) == 1
    assert descriptors[0]["canonical_skill"] == "microsoft excel"


def test_code_symbol_substring_is_not_a_literal_structural_anchor():
    from fitcv.shortlist_structural_proof import StructuralSkillProof
    source = "Experience with C++"
    j = job(source, [clause("cpp", source, kind="required_skill", skill="C")])
    item = {"evidence_id": "c", "content_hash": "fixture",
            "source_refs": [{"document_id": "fixture"}], "skills": ["C"],
            "text": "C programming"}
    assert not list(StructuralSkillProof([item], {}).candidates(j))


def test_ranking_uses_exact_skill_source_not_misleading_provider_label():
    import json
    from fitcv.ai_score import build_ranking_job_input
    record = clause("py", "Python", kind="required_skill", skill="Python")
    record["value"] = "Kubernetes"
    j = job("Python", [record])
    ranking = json.loads(build_ranking_job_input(j, {})["job_requirements"])
    assert [r["value"] for r in ranking["mandatory_clauses"]] == ["Python"]


def test_ranking_discards_nonliteral_skill_hint():
    import json
    from fitcv.ai_score import build_ranking_job_input
    j = job("Kubernetes", [clause("kube", "Kubernetes", kind="required_skill", skill="Python")])
    data = json.loads(build_ranking_job_input(j, {})["job_requirements"])
    assert data["mandatory_clauses"][0]["value"] == "Kubernetes"
    assert "skill_text" not in data["mandatory_clauses"][0]
    assert not build_required_skill_descriptors(j, {})
