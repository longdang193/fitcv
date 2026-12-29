from fitcv.cv_workflow.proof_packet import cv_prompt_proof_packet, compact_json


def test_proof_packet_deduplicates_diagnostics_without_losing_source_or_negative_findings():
    row = {"evidence_id": "e1", "text": "Observed result", "support_fragments": ["Exact wording"],
           "semantic_alignment": {"enabled": True, "match_provenance": ["diagnostic"] * 50},
           "requirement_assessments": {"req": {"qualifier_status": "unsupported", "contradicting_qualifiers": ["q"]}}}
    evidence = [row]
    coverage = {"states": [{"source_wording": "Requirement R", "state": "U", "qualifiers": {"level": "C1"},
        "evidence_findings": [
            {"evidence_id": "e1", "state": "U", "contradiction": False, "unmet_qualifiers": []},
            {"evidence_id": "e2", "state": "U", "contradiction": False, "unmet_qualifiers": []},
            {"evidence_id": "e3", "state": "U", "contradiction": True, "unmet_qualifiers": ["q"]}]}],
        "coverage_fingerprints": {"diagnostic": "a" * 500},
        "evidence_manifest": {"integrity_complete": False, "invalid_references": [
            {"index": 1, "reason": "missing_hash", "occurrence_id": "r", "evidence_id": "e1"},
            {"index": 2, "reason": "missing_hash", "occurrence_id": "r", "evidence_id": "e2"}]}}
    summary = {"ranking_conflicting_evidence_ids": ["e3"], "ranking_evidence_qualifier_gaps": {"q": "missing"}}
    context = {"gap_summary": {"confirmed_gaps": ["r"], "confirmed_unknowns": ["r2"], "clause_coverage": coverage},
        "clause_coverage": coverage, "analysis_grounding": {"evidence_used": evidence, "evidence_payload": evidence,
        "clause_coverage": coverage, "evidence_selection_summary": summary, "requirement_coverage": [{"id": "r3"}]}}
    original = compact_json([evidence, summary, context])
    ev, sm, ct = cv_prompt_proof_packet(evidence, summary, context)
    assert ev[0]["text"] == row["text"] and ev[0]["support_fragments"] == row["support_fragments"]
    assert ev[0]["requirement_assessments"] == row["requirement_assessments"]
    assert "semantic_alignment" not in ev[0]
    assert ct["semantic_retrieval_health"] == [{"enabled": True}]
    assert sm == summary and ct["gap_summary"]["confirmed_gaps"] == ["r"]
    assert ct["gap_summary"]["confirmed_unknowns"] == ["r2"]
    assert "clause_coverage" not in ct["gap_summary"]
    assert ct["analysis_grounding"] == {"requirement_coverage": [{"id": "r3"}]}
    findings = ct["clause_coverage"]["states"][0]["evidence_findings"]
    assert findings == [{"state": "U", "contradiction": False, "unmet_qualifiers": [], "evidence_ids": ["e1", "e2"]},
                        {"state": "U", "contradiction": True, "unmet_qualifiers": ["q"], "evidence_ids": ["e3"]}]
    manifest = ct["clause_coverage"]["evidence_manifest"]
    assert manifest["integrity_complete"] is False and manifest["invalid_reference_count"] == 2
    assert manifest["invalid_references"] == [{"reason": "missing_hash", "occurrence_id": "r", "evidence_ids": ["e1", "e2"]}]
    assert len(compact_json([ev, sm, ct])) < len(original) // 2
    # Neither saved proof nor original evidence is mutated.
    assert compact_json([evidence, summary, context]) == original


def test_proof_packet_preserves_nonduplicate_evidence_and_requirements():
    ev, _, ct = cv_prompt_proof_packet([{"evidence_id": "a", "text": "one"}], {}, {
        "analysis_grounding": {"evidence_payload": [{"evidence_id": "a", "text": "different"}],
                               "clause_coverage": {"state": "F"}},
        "clause_coverage": {"state": "S"},
    })
    assert ev[0]["text"] == "one"
    assert ct["analysis_grounding"]["evidence_payload"][0]["text"] == "different"
    assert ct["analysis_grounding"]["clause_coverage"] == {"state": "F"}


def test_oversized_proof_packet_fails_before_provider(monkeypatch):
    import pytest
    from fitcv.cv_workflow import runtime
    from fitcv import llm_runtime
    monkeypatch.setattr(runtime, "MAX_CV_PROMPT_BYTES", 100)
    def forbid_provider(*args, **kwargs):
        pytest.fail("oversized prompts must not invoke a provider")
    monkeypatch.setattr(llm_runtime, "execute_llm_task", forbid_provider)
    with pytest.raises(runtime.CvWorkflowTechnicalError, match="proof_packet_too_large"):
        runtime._invoke_agent("cv_workflow.compose.v3", {
            "job_title": "Analyst", "job_description": "x" * 200, "candidate_profile": {},
        }, {}, structured=True)


def test_certificate_focus_allowlist_uses_record_local_topics_only():
    from fitcv.cv_workflow.template import CvSourceCatalog
    source = {"certifications": [
        {"id": "c1", "name": "Power BI", "issuer": "Example", "evidence": [
            {"id": "e1", "kind": "certification_proof", "text": "Power BI"}]},
        {"id": "c2", "name": "Course", "issuer": "Example", "focus_topics": ["Exact recorded topic"]},
    ], "skills": [{"name": "DAX", "evidence_refs": ["e1"], "support_status": "supported"}]}
    policy = CvSourceCatalog(source, {}).section_policy()
    assert policy["certificate_allowed_focus_topics"] == [
        {"certificate": "Power BI", "allowed_topics": []},
        {"certificate": "Course", "allowed_topics": ["Exact recorded topic"]},
    ]


def test_profile_reference_interning_preserves_all_facts_and_reference_order():
    from copy import deepcopy
    from fitcv.cv_workflow.proof_packet import compact_cv_profile
    profile = {"skills": [{"name": "A", "evidence_refs": ["id2", "id1"]},
                           {"name": "B", "evidence_refs": ["id2", "id1"]},
                           {"name": "C", "evidence_refs": ["id3"]}],
               "projects": [{"evidence_refs": ["id1", "id2"], "text": "Exact fact"}]}
    before = deepcopy(profile)
    compact = compact_cv_profile(profile)
    assert compact["evidence_ref_groups"] == {"refs_1": ["id2", "id1"]}
    assert compact["skills"] == [{"name": "A", "evidence_refs_group": "refs_1"},
                                 {"name": "B", "evidence_refs_group": "refs_1"},
                                 {"name": "C", "evidence_refs": ["id3"]}]
    assert compact["projects"] == profile["projects"] and profile == before


def test_exact_gap_membership_survives_deduplicated_coverage_copy():
    state = {"occurrence_id": "r1", "state": "U", "source_wording": "Requirement"}
    different = {"occurrence_id": "r2", "state": "F", "source_wording": "Not identical"}
    context = {"clause_coverage": {"states": [state, {**different, "state": "U"}]},
               "gap_summary": {"confirmed_unknowns": [state], "confirmed_gaps": [different]}}
    _, _, packed = cv_prompt_proof_packet([], {}, context)
    assert packed["gap_summary"]["confirmed_unknowns"] == [{"occurrence_id": "r1", "coverage_ref": "clause_coverage.states"}]
    assert packed["gap_summary"]["confirmed_gaps"] == [different]
    assert packed["clause_coverage"]["states"][0] == state
