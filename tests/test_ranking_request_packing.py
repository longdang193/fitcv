import json

import pytest

from fitcv import ai_score
from fitcv.runtime_routing import LlmRouting


_ROUTE = LlmRouting(
    provider="openai_compatible",
    base_url="https://invalid.example/v1",
    wire_api="responses",
    model="test-model",
    timeout_seconds=2.0,
)
_JOB = {
    "title": "Data Engineer",
    "job_url": "https://example.test/jobs/qualified",
    "required_skills": ["Python"],
    "education_requirements": ["Computer Science"],
    "years_experience_min": 3,
    "location_type": "hybrid",
    "actual_location": "Berlin",
}
_PROOF = {
    "evidence_id": "late-qualified-proof",
    "text": "Used Python in production for 3 years; deployed verified reporting.",
    "source_refs": [{"document_id": "fixture-doc", "source_block_id": "fixture-proof"}],
    "support_state": "supported",
    "requirement_assessments": {
        "python-req": {
            "requirement": "Professional Python",
            "category": "required",
            "coverage_state": "S",
            "canonical_match": True,
            "qualifier_status": "supported",
            "supporting_qualifiers": ["3 years"],
        }
    },
}


def _request(job, profile, budget):
    config = {"pipeline": {"ranking_request_max_chars": budget}}
    ranking_input = ai_score.build_ranking_job_input(job, profile, config=config)
    return ranking_input, ai_score.build_ranking_request(
        job, ranking_input["candidate_summary"], [], config,
        ranking_input=ranking_input, resolved_route=_ROUTE,
    )


def test_ordinary_request_keeps_full_context_and_existing_evidence_order():
    profile = {
        "skills": ["Python"],
        "experiences": [{"role": "Data Engineer", "company": "Fictional employer", "start": "2021", "end": "2025"}],
        "projects": [{"name": "Fictional data project", "description": "Python reporting"}],
        "_projected_evidence_pool": [_PROOF],
    }
    source, record = _request({**_JOB, "preferred_skills": ["SQL"]}, profile, 25_000)
    assert record["request"].prompt == ai_score.build_scoring_prompt(
        source["job_requirements"], source["candidate_summary"],
        [ai_score._ranking_evidence_text(row) for row in source["candidate_evidence"]],
    )
    assert record["visibility_manifest"]["candidate"]["omitted_record_counts"] == {}
    assert record["visibility_manifest"]["job"]["omitted_fields"] == []
    assert record["visibility_manifest"]["evidence"]["selected_ids"] == ["late-qualified-proof"]
    assert record["prompt_truncated"] is False


def test_large_profile_cannot_displace_late_qualified_proof():
    job = {**_JOB, "preferred_skills": ["Optional knowledge " + str(i) for i in range(12)]}
    profile = {
        "skills": ["Python"],
        "education": [{"degree": "Master", "field": "Computer Science", "institution": "Fictional University"}],
        "languages": [{"name": "German", "level": "fluent"}],
        "years_experience": 4,
        "experiences": [
            {"role": f"Unrelated role {i}", "company": "Background employer " * 12,
             "bullets": ["Peripheral narrative with repeated escaped text \"quoted\" " * 12]}
            for i in range(75)
        ] + [{"role": "Data Engineer", "company": "Fictional relevant employer", "start": "2021", "end": "2025"}],
        "projects": [
            {"name": f"Unrelated project {i}", "description": "Irrelevant background " * 18}
            for i in range(80)
        ],
        "_projected_evidence_pool": [
            *[{"evidence_id": f"noise-{i}", "text": "Peripheral unrelated background." * 12} for i in range(35)],
            _PROOF,
        ],
    }
    budget = 6500
    source, record = _request(job, profile, budget)
    assert len(source["candidate_summary"]) > budget
    assert source["candidate_evidence"][0]["evidence_id"] == "late-qualified-proof"
    message = record["request"].prompt
    assert "Used Python in production for 3 years" in message
    assert '"source_block_id": "fixture-proof"' in message
    assert "Professional Python" in message and '"supporting_qualifiers": ["3 years"]' in message
    assert "Computer Science" in message and "German" in message and '"years_experience": 4' in message
    assert '"years_experience_min": 3' in message and '"required_skills": ["Python"]' in message
    manifest = record["visibility_manifest"]
    assert manifest["mandatory_core_complete"] is True
    assert manifest["candidate"]["omitted_record_counts"]["employment"] >= 1
    assert manifest["candidate"]["omitted_record_counts"]["projects"] >= 1
    assert set(manifest["candidate"]["omitted_fields"]).isdisjoint(manifest["candidate"]["model_visible_fields"])
    assert manifest["evidence"]["selected_ids"][0] == "late-qualified-proof"
    assert manifest["evidence"]["raw_count"] == 36
    assert manifest["evidence"]["not_selected_count"] > 0
    assert len(json.dumps(record["request_payload"], ensure_ascii=False)) <= budget


def test_irreducible_required_facts_fail_closed_without_claiming_visibility():
    profile = {"skills": ["Python"], "_projected_evidence_pool": [_PROOF]}
    job = {**_JOB, "required_skills": ["Required skill: " + "mandatory qualification " * 500]}
    with pytest.raises(ai_score.RankingInputBudgetExceeded) as error:
        _request(job, profile, 5000)
    manifest = error.value.visibility_manifest
    assert manifest["mandatory_core_complete"] is False
    assert manifest["job"]["model_visible_fields"] == []
    assert manifest["candidate"]["model_visible_fields"] == []
    assert manifest["evidence"]["model_visible_count"] == 0



def test_direct_request_reclaims_context_for_a_late_source_ref_and_reports_actual_ids():
    small = {
        "job_requirements": json.dumps({"title": "Engineer", "required_skills": ["Python"]}),
        "candidate_summary": json.dumps({"skills": ["Python"]}),
        "candidate_evidence": [{**_PROOF, "title": "Qualified source"}],
    }
    reference = ai_score.build_ranking_request({}, "", [], {}, ranking_input=small, resolved_route=_ROUTE)
    budget = len(json.dumps(reference["request_payload"], ensure_ascii=False)) + 25
    source = {
        **small,
        "candidate_summary": json.dumps({
            "skills": ["Python"],
            "employment": [{"role": "Unrelated duties", "highlights": ["Unrelated details" * 100]}],
        }),
        "candidate_evidence": [
            {"evidence_id": "unqualified-first", "title": "Lexical hit", "text": "Weak lexical detail " * 40},
            *small["candidate_evidence"],
        ],
    }
    record = ai_score.build_ranking_request(
        {}, "", [], {"pipeline": {"ranking_request_max_chars": budget}},
        ranking_input=source, resolved_route=_ROUTE,
    )
    diagnostics = ai_score.build_ranking_input_diagnostics(source, record)
    assert diagnostics["selected_evidence_ids"] == ["late-qualified-proof"]
    assert diagnostics["selected_evidence_titles"] == ["Qualified source"]
    assert diagnostics["omitted_evidence_ids"] == ["unqualified-first"]
    assert record["visibility_manifest"]["candidate"]["omitted_fields"] == ["employment"]
    assert len(json.dumps(record["request_payload"], ensure_ascii=False)) <= budget


def test_ranker_sees_uncertain_coverage_and_original_excerpt_without_new_mandatory_clause():
    clause = "A professional engineering licence is required."
    job = {
        **_JOB,
        "shortlist_extraction_confidence": "uncertain",
        "shortlist_uncertainty_reasons": ["raw_required_bullet_not_represented"],
        "shortlist_unverified_source_clauses": [clause],
    }
    source, record = _request(job, {"skills": ["Python"]}, 25000)
    requirements = json.loads(source["job_requirements"])
    assert requirements["extraction_uncertainty"]["status"] == "incomplete_or_unverified"
    assert requirements["unverified_source_clauses"] == [clause]
    assert all(clause not in item["value"] for item in requirements["mandatory_clauses"])
    assert clause in record["request"].prompt


def test_unselected_oversized_proof_does_not_spend_the_full_context_budget():
    profile = {
        "skills": ["Python"],
        "experiences": [{"role": "Data Engineer", "company": "Fictional employer " * 8,
                         "bullets": ["Full optional context " * 18]} for _ in range(5)],
        "projects": [{"name": "Original optional project", "description": "Python reporting"}],
    }
    _, reference = _request(_JOB, {**profile, "_projected_evidence_pool": [_PROOF]}, 25_000)
    budget = len(json.dumps(reference["request_payload"], ensure_ascii=False)) + 35
    oversized = {
        **_PROOF,
        "evidence_id": "unfit-proof",
        "requirement_assessments": {
            f"req-{i}": {**_PROOF["requirement_assessments"]["python-req"],
                        "requirement": f"Required corroboration {i} " + ("source context " * 8)}
            for i in range(100)
        },
    }
    noise = [{"evidence_id": f"weak-{i}", "text": "Python background " * 10} for i in range(30)]
    source, record = _request(_JOB, {**profile, "_projected_evidence_pool": [oversized, *noise, _PROOF]}, budget)
    assert [row["evidence_id"] for row in source["candidate_evidence"]] == ["late-qualified-proof"]
    manifest = record["visibility_manifest"]
    assert manifest["candidate"]["omitted_record_counts"] == {}
    assert manifest["evidence"]["selected_ids"] == ["late-qualified-proof"]
    assert "Original optional project" in record["request"].prompt
    assert len(json.dumps(record["request_payload"], ensure_ascii=False)) <= budget


def test_oversized_mandatory_core_uses_lossless_dense_json_before_rejection():
    job = {"title": "Engineer", "required_skills": [f"Skill {i}  exact" for i in range(500)]}
    profile = {"skills": ["Exact  value", "German"]}
    source = {
        "job_requirements": json.dumps(job, ensure_ascii=False, sort_keys=True),
        "candidate_summary": json.dumps(profile, ensure_ascii=False, sort_keys=True),
        "candidate_evidence": [],
    }
    reference = ai_score.build_ranking_request({}, "", [], {}, ranking_input=source, resolved_route=_ROUTE)
    budget = len(json.dumps(reference["request_payload"], ensure_ascii=False)) - 200
    record = ai_score.build_ranking_request(
        {}, "", [], {"pipeline": {"ranking_request_max_chars": budget}},
        ranking_input=source, resolved_route=_ROUTE,
    )
    assert "mandatory_core:dense_json" in record["prompt_truncation_steps"]
    assert json.dumps(job, ensure_ascii=False, sort_keys=True, separators=(",", ":")) in record["request"].prompt
    assert json.dumps(profile, ensure_ascii=False, sort_keys=True, separators=(",", ":")) in record["request"].prompt
    assert len(json.dumps(record["request_payload"], ensure_ascii=False)) <= budget
    assert record["visibility_manifest"]["mandatory_core_complete"] is True
