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
    with pytest.raises(runtime.CvProofPacketTooLarge, match="proof_packet_too_large") as exc:
        runtime._invoke_agent("cv_workflow.compose.v3", {
            "job_title": "Analyst", "job_description": "x" * 200, "candidate_profile": {},
        }, {}, structured=True)
    assert exc.value.facts["prompt_bytes"] > 100
    assert exc.value.facts["limit_bytes"] == 100
    assert exc.value.facts["prompt_id"] == "cv_workflow.compose.v3"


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

def test_occurrence_relation_grouping_is_lossless_including_conflicting_and_paired_ids():
    from collections import Counter
    from copy import deepcopy
    rows = [
        {"occurrence_id": "r1", "requirement_id": "r1", "evidence_id": "e1", "content_hash": "h1",
         "support_status": "supported", "qualifier_status": "supported"},
        {"occurrence_id": "r2", "requirement_id": "r2", "evidence_id": "e1", "content_hash": "h1",
         "support_status": "supported", "qualifier_status": "supported"},
        {"occurrence_id": "r3", "requirement_id": "parentA", "evidence_id": "e1", "content_hash": "h1",
         "support_status": "unknown", "qualifier_status": "unsupported"},
        {"occurrence_id": "r4", "requirement_id": "parentB", "evidence_id": "e1", "content_hash": "h1",
         "support_status": "unknown", "qualifier_status": "unsupported"},
        {"occurrence_id": "r5", "requirement_id": "r5", "evidence_id": "e1", "content_hash": "h2",
         "support_status": "unknown", "qualifier_status": "unsupported"},
        {"occurrence_id": "r6", "evidence_id": "e1", "content_hash": "h1",
         "contradiction": True, "unmet_qualifiers": ["required degree"]},
    ]
    refs = [{"occurrence_id": row["occurrence_id"], "evidence_id": row["evidence_id"],
             "content_hash": row["content_hash"], "evidence_revision": None} for row in rows]
    invalid = [{"id": "unrecognized_shape", "state": "unknown"}]
    original = {"clause_coverage": {"evidence_manifest": {"references": refs, "integrity_complete": True}},
                "analysis_grounding": {"requirement_coverage": [*rows, *invalid]}}
    copy = deepcopy(original)
    _, _, packed = cv_prompt_proof_packet([], {}, original)

    def decode(records):
        for row in records:
            row = dict(row)
            if "occurrence_ids" in row:
                ids = row.pop("occurrence_ids")
                equal = row.pop("requirement_ids_equal_occurrence_ids", False)
                for occurrence in ids:
                    yield {**row, "occurrence_id": occurrence, **({"requirement_id": occurrence} if equal else {})}
            elif "occurrence_links" in row:
                links = row.pop("occurrence_links")
                for link in links:
                    yield {**row, **link}
            elif "evidence_ids" in row:
                for identity in row.pop("evidence_ids"):
                    yield {**row, "evidence_id": identity}
            else:
                yield row

    def bag(records):
        import json
        return Counter(json.dumps(row, sort_keys=True) for row in records)

    assert bag(decode(packed["analysis_grounding"]["requirement_coverage"])) == bag([*rows, *invalid])
    assert bag(decode(packed["clause_coverage"]["evidence_manifest"]["references"])) == bag(refs)
    assert original == copy


def test_repeated_id_list_interning_is_exact_and_shallow_keys_remain_readable():
    ids = ["id" + str(i) for i in range(12)]
    original = {"first": {"evidence_ids": ids}, "second": {"occurrence_ids": ids},
                "different": {"evidence_ids": ids[::-1]}, "short": {"evidence_ids": ["one"]}}
    _, _, packed = cv_prompt_proof_packet([], {}, original)
    ref = packed["first"]["evidence_ids_group"]
    assert packed["second"]["occurrence_ids_group"] == ref
    assert packed["proof_id_groups"][ref] == ids
    assert packed["different"]["evidence_ids"] == ids[::-1]
    assert packed["short"]["evidence_ids"] == ["one"]
    assert original["first"]["evidence_ids"] == ids


def test_many_source_backed_occurrence_links_fit_packet_without_dropping_relations():
    # Live failures: 83Ã¢â‚¬â€œ97 evidence candidates, 800+ links with repeated hashes
    # and identical qualifier facts. Retain all distinct source/requirement IDs.
    refs = []
    requirements = []
    for i in range(96):
        for j in range(24):
            occurrence = f"req-occ:{j:020d}"
            identity = {"occurrence_id": occurrence, "evidence_id": f"ev_profile_fact_{i:032d}",
                        "content_hash": f"{i:064x}", "projection_version": "evidence_projection_v1"}
            refs.append({**identity, "evidence_revision": None})
            requirements.append({**identity, "requirement_id": occurrence, "reviewed": True,
                                 "contradiction": j == 23, "support_status": "unknown", "qualifier_status": "unsupported"})
    context = {"clause_coverage": {"evidence_manifest": {"references": refs}},
               "analysis_grounding": {"requirement_coverage": requirements}}
    _, _, packed = cv_prompt_proof_packet([], {}, context)
    assert len(compact_json(packed).encode("utf-8")) < 180_000
    assert len(compact_json(context).encode("utf-8")) > 640 * 1024
    group_table = packed["proof_id_groups"]
    refs_packed = packed["clause_coverage"]["evidence_manifest"]["references"]
    assert len(refs_packed) == 96
    assert all(len(group_table[row["occurrence_ids_group"]]) == 24 for row in refs_packed)
    coverage = packed["analysis_grounding"]["requirement_coverage"]
    assert sum(len(group_table[row["occurrence_ids_group"]]) if "occurrence_ids_group" in row
               else len(row.get("occurrence_ids", [row.get("occurrence_id")])) for row in coverage) == 96*24
    assert sum(row.get("contradiction") is True for row in coverage) == 96

def test_legacy_prompt_contracts_explain_compacted_proof_fields():
    from fitcv.cv_workflow import runtime
    from fitcv.prompts.renderer import render_prompt

    ids = ["occurrence-" + str(i) for i in range(12)]
    state = {"job_title": "Analyst", "job_description": "Build reports.", "requirement_context": {
        "first": {"evidence_ids": ids},
        "second": {"occurrence_ids": ids},
    }}
    values = runtime._prompt_values(state, {})
    assert '"proof_id_groups"' in values["requirement_context"]
    for prompt_id in ("cv_workflow.compose.v1", "cv_workflow.validate.v1"):
        rendered = render_prompt(prompt_id, values).text
        for field in ("occurrence_links", "requirement_ids_equal_occurrence_ids", "proof_id_groups", "evidence_ids_group"):
            assert f"`{field}`" in rendered
        assert "never a cross-product" in rendered
def test_indexed_profile_refs_reconstruct_exact_original_and_preserve_distinct_provenance():
    from copy import deepcopy
    from fitcv.cv_workflow.proof_packet import compact_cv_profile, index_profile_evidence_refs
    refs = ["identifier-" + str(i) * 40 for i in range(10)]
    profile = {"skills": [
        {"id": f"skill-{i}", "evidence_refs": refs[:i]+refs[i+1:],
         "origin": "derived", "support_status": "unknown" if i == 2 else "supported"}
        for i in range(10)
    ], "projects": [{"evidence_refs": refs[:3]}, {"evidence_refs": refs[:3]}],
        "evidence": [{"text": "Potential skill only", "support_status": "unknown"}]}
    original = deepcopy(profile)
    compact = compact_cv_profile(profile)
    indexed = index_profile_evidence_refs(compact)
    assert "evidence_ref_index" in indexed
    assert len(compact_json(indexed)) < len(compact_json(compact))
    index = indexed.pop("evidence_ref_index")
    assert len(set(index)) == len(index)
    for row in indexed["skills"]:
        row["evidence_refs"] = [index[i] for i in row["evidence_refs"]]
    for key, refs in indexed["evidence_ref_groups"].items():
        indexed["evidence_ref_groups"][key] = [index[i] for i in refs]
    assert indexed == compact
    assert original == profile


def test_index_profile_refs_leaves_small_unknown_or_preexisting_index_formats_unchanged():
    from fitcv.cv_workflow.proof_packet import index_profile_evidence_refs
    for profile in (
        {"skills": [{"evidence_refs": ["one"]}]},
        {"skills": [{"evidence_refs": [7]}] + [{"evidence_refs": ["long-reference"*10]}]*20},
        {"evidence_ref_index": ["existing"], "skills": [{"evidence_refs": [0]}]},
        {"skills": [{"evidence_ref_groups": {"custom": ["other"]}}] + [{"evidence_refs": ["long-reference"*10]}]*20},
    ):
        assert index_profile_evidence_refs(profile) == profile


def test_evidence_row_groups_roundtrip_all_selected_ids_and_negative_qualifiers():
    from copy import deepcopy
    repeated = ["Source-backed tag " + str(i) for i in range(20)]
    source = {"document_id": "d", "locator": "exact" * 25}
    rows = [
        {"evidence_id": f"e{i}", "skills": repeated, "source_ref": source,
         "text": "Exact source text", "support_status": "unknown" if i == 2 else "supported",
         "requirement_assessments": {"r1": {"contradiction": i == 2, "qualifier_status": "unsupported"}}}
        for i in range(8)
    ]
    rows[3]["skills"] = repeated[::-1]
    original = deepcopy(rows)
    ev, sm, ct = cv_prompt_proof_packet(rows, {}, {})
    assert "evidence_field_groups" in ct
    assert ev[3]["skills"] == repeated[::-1]
    for row in ev:
        for field, key in row.pop("field_groups", {}).items():
            row[field] = ct["evidence_field_groups"][key]
    assert ev == original
    assert rows == original
    assert ev[2]["requirement_assessments"]["r1"]["contradiction"] is True
    assert sm == {}


def test_evidence_row_groups_do_not_reinterpret_existing_fields_or_distinct_facts():
    rows = [{"evidence_id": "e1", "field_groups": {"own": "existing"}, "skills": ["x"*200]},
            {"evidence_id": "e2", "skills": ["x"*200]}]
    ev, _, ct = cv_prompt_proof_packet(rows, {}, {})
    assert ev == rows and "evidence_field_groups" not in ct


def test_researcher_does_not_pack_candidate_proof(monkeypatch):
    from fitcv.cv_workflow import runtime

    def unexpected_pack(*args, **kwargs):
        raise AssertionError("JD-only research must not pack candidate evidence")

    class Captured(Exception):
        pass

    def capture(prompt_id, values):
        assert prompt_id == "cv_workflow.research.v1"
        assert values == {"title": "Analyst", "description": "Posting", "job_source_url": "", "job_source_label": ""}
        raise Captured()

    import pytest
    monkeypatch.setattr(runtime, "cv_prompt_proof_packet", unexpected_pack)
    monkeypatch.setattr(runtime, "render_prompt", capture)
    with pytest.raises(Captured):
        runtime._invoke_agent("cv_workflow.research.v1", {"job_title": "Analyst", "job_description": "Posting"}, {}, structured=False)
