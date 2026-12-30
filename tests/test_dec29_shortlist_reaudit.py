from pathlib import Path
from collections import OrderedDict
from copy import deepcopy

import pytest
import yaml

from fitcv import evidence
from fitcv.contracts import build_requirement_occurrences
from fitcv.pipeline_stage_runner import _execute_requirement_aware_shortlist_stage
from fitcv.pipeline_stage_artifacts import build_shortlist_stage_block
from fitcv.shortlist_selection import build_coverage_summary, select_requirement_aware_jobs, validate_evidence_manifest


def _clause(occurrence_id, value, **kw):
    return {"clause_id": "source-" + occurrence_id, "occurrence_id": occurrence_id,
            "value": value, "required": True, "source_grounding": "verified",
            "clause_type": "required_skill", **kw}


def _job(url, title, clauses, entities=(), **kw):
    return {"job_url": url, "title": title, "mandatory_clauses": clauses,
            "required_skill_entities": list(entities), **kw}


def _run(profile, jobs, **config):
    state = {}
    admitted, *_ = _execute_requirement_aware_shortlist_stage(
        run_id="audit-regression", state=state, profile=profile, passed_jobs=jobs,
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"},
                "evidence_retrieval": {"semantic_alignment": {"enabled": False}}, **config},
        reporter=None, pipeline_store=object(), persist=False,
    )
    return admitted, state


def _profile():
    return yaml.safe_load(Path("data/candidate_profile.v2.sample.yaml").read_text(encoding="utf-8"))


def test_source_grounded_and_leaves_resolve_same_exact_tool_proof():
    profile = _profile()
    root = _clause("skill-1", "Practical foundations in Python and SQL", compound_operator="AND", child_occurrence_ids=["skill-1a", "skill-1b"])
    leaves = [_clause("skill-1a", "Practical foundations in Python", compound_child=True),
              _clause("skill-1b", "Practical foundations in SQL", compound_child=True)]
    job = _job("mb-energy", "Data Engineering internship", [root, *leaves], [{"raw_text": "Python", "canonical": "python"}, {"raw_text": "SQL", "canonical": "sql"}])
    admitted, state = _run(profile, [job])
    by_id = {row["occurrence_id"]: row for row in admitted[0]["coverage"]["states"]}
    assert by_id["skill-1"]["state"] == "S"
    assert state["shortlist_admission_manifest"]["counts"]["raw_retrieved"] == 0
    assert by_id["skill-1"]["evidence_ids"]
    incomplete_job = deepcopy(job)
    incomplete_job["job_url"] = "missing-tool"
    incomplete_job["mandatory_clauses"][0]["value"] = "Practical foundations in Python and Kubernetes"
    incomplete_job["mandatory_clauses"][2]["value"] = "Practical foundations in Kubernetes"
    incomplete_job["required_skill_entities"][1] = {"raw_text": "Kubernetes", "canonical": "kubernetes"}
    incomplete, _ = _run(profile, [incomplete_job])
    by_id = {row["occurrence_id"]: row for row in incomplete[0]["coverage"]["states"]}
    assert by_id["skill-1"]["state"] != "S"


def test_german_initial_data_experience_is_one_typed_occurrence():
    profile = _profile()
    # Synthetic direct evidence avoids inferring experience from a title.
    profile["_projected_evidence_pool"] = [{"evidence_id": "direct", "skills": ["data analysis"],
        "source_section": "experiences", "text": "Performed data analysis on sales records", "scoring_context": "Performed data analysis on sales records"}]
    phrase = "Erste Erfahrung mit Datenanalyse"
    job = _job("enpal", "Automation & Data Analytics intern", [_clause("skill-analysis", phrase)], [{"raw_text": phrase, "canonical": phrase}])
    assert len(build_requirement_occurrences(job)) == 1
    admitted, _ = _run(profile, [job])
    states = admitted[0]["coverage"]["states"]
    assert [(r["occurrence_id"], r["state"]) for r in states] == [("skill-analysis", "S")]
    # A flat ambiguous compound may not be satisfied by its single extracted token.
    ambiguous = _job("compound", "Analytics intern", [_clause("skill-ambiguous", "Python and Kubernetes")], [{"raw_text": "Python and Kubernetes", "canonical": "python"}])
    assert evidence.build_required_skill_descriptors(ambiguous)[0]["canonical_skill"] != "python"


def test_projected_and_responsibility_references_carry_real_content_hashes():
    profile = _profile()
    projection = evidence.build_evidence_projection(profile)
    item = next(i for i in projection["items"] if i["evidence_id"] == "ev_exp_reporting_automation")
    assert item["content_hash"] == evidence._stable_json_fingerprint({k: v for k, v in item.items() if k not in {"score", "content_hash", "projection_version"}})
    changed = deepcopy(profile)
    changed["experiences"][0]["evidence"][0]["text"] += " Additional context."
    replacement = next(i for i in evidence.build_evidence_projection(changed)["items"] if i["evidence_id"] == item["evidence_id"])
    assert replacement["content_hash"] != item["content_hash"]
    job = _job("proof", "Analytics", [_clause("sql-leaf", "SQL")], responsibilities=["Automated recurring sales reports"])
    admitted, _ = _run(profile, [job])
    manifest = admitted[0]["clause_coverage"]["evidence_manifest"]
    assert manifest["integrity_complete"] and manifest["references"]
    validate_evidence_manifest(manifest, admitted[0]["stage5_evidence"])
    assert any(r["content_hash"] == item["content_hash"] for r in manifest["references"])
    assert any(row.get("evidence_role") == "responsibility" and row.get("content_hash") for row in admitted[0]["stage5_evidence"])


def test_bilingual_profile_relevance_and_training_track_are_not_hard_gates():
    coverage = build_coverage_summary([{"category": "duties", "state": "U", "source_wording": "Unassessed task"}])
    jobs = [{"job_url": "school", "title": "2027 Dualer Student Data Science (B. Sc.)", "job_family": "data_science", "coverage": coverage},
            {"job_url": "analytics", "title": "Praktikant KI und Datenanalyse", "description": "Datenanalyse mit Excel und PowerPoint", "coverage": coverage},
            {"job_url": "cashier", "title": "Kassiererin", "coverage": coverage}]
    profile = {"education": [{"degree": "Bachelor's Degree"}], "search_preferences": {"target_role": "data analyst", "role_families": ["analytics", "data_science"], "seniority_target": "junior"}}
    result = select_requirement_aware_jobs(jobs, capacity=2, candidate_profile_terms=["data analysis", "agentic ai", "microsoft excel", "microsoft powerpoint"], candidate_profile=profile)
    rows = {r["job_url"]: r for r in result["rows"]}
    assert rows["analytics"]["shortlist_fallback_signals"]["raw_matched_skills"] == ["data analysis", "microsoft excel", "microsoft powerpoint"]
    assert rows["school"]["shortlist_fallback_signals"]["training_track_penalty"] > 0
    assert rows["analytics"]["admission_rank"] < rows["cashier"]["admission_rank"]
    assert rows["school"]["admitted"]  # soft relevance, never a hard rejection


def test_proof_only_admission_does_not_claim_vector_hits():
    admitted = {"job_url": "admitted", "title": "Analytics"}
    excluded = {"job_url": "excluded", "title": "Retail"}
    diagnostics = {"shortlist_strategy": "core_pareto_evidence_v1", "semantic_evidence_embedding_counts": {"candidate": {"fresh": 2, "reused": 3}}}
    def build(**kwargs): return kwargs
    b = build_shortlist_stage_block(shortlist_reached=True, passed_jobs=[admitted, excluded],
        raw_shortlist=[admitted], raw_shortlist_urls={"admitted"}, shortlist=[admitted], audit_rows=[],
        shortlist_diagnostics=diagnostics, shortlist_embedding_reuse_counts={"embedding_total_jobs": 2},
        candidate_summary="", shortlist_candidate_query_components={}, shortlist_candidate_query_debug={},
        shortlist_quality_metrics={}, vector_top_n=50, stage_block_not_reached_builder=lambda _: {},
        stage_block_builder=build, sample_rows_builder=lambda rows, fn: [fn(r) for r in rows], sample_strings_builder=list,
        job_sample_builder=dict, shortlist_row_sample_builder=dict, extract_job_url=lambda x: x["job_url"],
        extract_job_title=lambda x: x["title"], shortlist_admission_manifest={"strategy": "core_pareto_evidence_v1"})
    assert b["output_counts"]["raw_vector_hits"] == 0
    assert not b["production_retrieval_rows"]
    assert b["output_counts"]["scoring_shortlist_jobs"] == 1
    assert b["decision_summary"]["semantic_evidence_embedding_counts"] == diagnostics["semantic_evidence_embedding_counts"]
    assert b["dropped_or_changed_sample"][0]["change_type"] == "not_admitted"


def test_query_vectors_reused_without_repeated_embedding_cache_lookup(monkeypatch):
    calls = []
    def cached(text, **kw):
        calls.append((kw["cache_namespace"], text))
        return [1.0, 0.0]
    monkeypatch.setattr(evidence, "_embed_text_cached", cached)
    state = evidence._semantic_runtime_state()
    state["_semantic_query_vectors"] = OrderedDict()
    for _ in range(10):
        assert evidence._semantic_similarity(job_texts=["SQL"], item_text="proof", config={}, model_name="mock", runtime_state=state) == 1.0
    assert calls.count(("job", "SQL")) == 1
    assert state["job_embedding_reused_count"] == 9


def test_active_university_enrollment_has_parent_provenance_and_no_scope_guessing():
    profile = _profile()
    projected = evidence.project_candidate_evidence(profile)
    status = next(item for item in projected if item.get("kind") == "education_enrollment")
    parent = profile["education"][0]
    assert status["source_ref"] == "education/" + parent["id"]
    assert status["source_refs"] == parent["source_refs"]
    assert status["evidence_id"] not in {row["id"] for row in parent["evidence"]}
    assert status["content_hash"] and status["end"] == "Present"
    def job(wording, source=None, **kw):
        c = dict(clause_id="enrollment-source", occurrence_id="enroll", value=wording, clause_type="education",
                 required=True, source_grounding="verified", source_spans=[{"source_field": "description", "start": 0,
                 "end": len(source or wording), "text": source or wording}])
        c.update(kw)
        return _job("source-" + wording, "Data internship", [c], description_cleaned=source or wording)
    cases = [job("Currently enrolled university student"),
             job("Eingeschriebene:r Student:in", "Du bist eingeschriebene:r Student:in"),
             job("Currently enrolled university student", "You are currently enrolled university student in engineering"),
             job("Currently enrolled university student", qualifiers={"minimum_semester": 3}),
             job("Currently enrolled PhD student"), job("Completed master's degree"),
             job("Currently enrolled in a specific discipline"), job("Currently enrolled university student", source_grounding="unverified")]
    for i, case in enumerate(cases):
        case["job_url"] = f"enroll-{i}"
    admitted, _ = _run(profile, cases)
    by_url = {row["job_url"]: row for row in admitted}
    for i, case in enumerate(cases):
        coverage = by_url[case["job_url"]]["coverage"]["states"]
        if i < 2:
            assert coverage[0]["state"] == "S"
            assert coverage[0]["evidence_ids"] == [status["evidence_id"]]
            record = by_url[case["job_url"]]
            manifest = record["clause_coverage"]["evidence_manifest"]
            assert manifest["integrity_complete"]
            validate_evidence_manifest(manifest, record["stage5_evidence"])
        else:
            assert not any(row["state"] == "S" for row in coverage)
    inactive = deepcopy(profile)
    inactive["education"][0]["end"] = "2025-01"
    assert not any(item.get("kind") == "education_enrollment" for item in evidence.project_candidate_evidence(inactive))



def test_verified_independent_education_leaf_suppresses_only_legacy_string_projection():
    text = "Eingeschriebener Student (m/w/d)"
    clause = _clause("edu-1", text, clause_type="education", source_spans=[
        {"source_field": "description", "text": text, "start": 0, "end": len(text)}
    ])
    job = _job("enroll-duplicate", "Data internship", [clause], description_cleaned=text, education=[text])
    admitted, _ = _run(_profile(), [job])
    assert [(s["occurrence_id"], s["state"]) for s in admitted[0]["coverage"]["states"]] == [("edu-1", "S")]
    assert len(build_requirement_occurrences(job)) == 1

    # Legacy structured evidence with its own identity or scope is not a
    # duplicate merely because it shares wording.
    structured = deepcopy(job)
    structured["education"] = [{"occurrence_id": "independent", "value": text, "qualifiers": {"minimum_semester": 3}}]
    assert len(build_requirement_occurrences(structured)) == 2

    qualified = deepcopy(job)
    qualified["mandatory_clauses"][0]["qualifiers"] = {"minimum_semester": 3}
    assert len(build_requirement_occurrences(qualified)) == 2
    unverified = deepcopy(job)
    unverified["mandatory_clauses"][0]["source_grounding"] = "unverified"
    assert not build_requirement_occurrences(unverified)

    forged = deepcopy(job)
    forged["description_cleaned"] = "Not currently enrolled."
    admitted, _ = _run(_profile(), [forged])
    assert not any(s["state"] == "S" for s in admitted[0]["coverage"]["states"])


def test_local_candidate_vector_reuse_preserves_comparison_accounting(monkeypatch):
    calls = []
    def cached(text, **kw):
        calls.append((kw["cache_namespace"], text))
        return [1.0, 0.0]
    monkeypatch.setattr(evidence, "_embed_text_cached", cached)
    state = evidence._semantic_runtime_state()
    state["_semantic_candidate_vectors"] = OrderedDict()
    state["_semantic_query_vectors"] = OrderedDict()
    for _ in range(10):
        detail = {}
        assert evidence._semantic_similarity(job_texts=["SQL"], item_text="proof", config={},
            model_name="mock", runtime_state=state, match_detail=detail) == 1.0
        assert detail["matched_query_text"] == "SQL"
    assert calls == [("candidate", "proof"), ("job", "SQL")]
    assert state["candidate_embedding_reused_count"] == state["job_embedding_reused_count"] == 9



def test_structural_alias_keeps_same_text_in_distinct_categories_or_source_spans():
    text = "Completed state examination"
    clause = _clause("qual-1", text, clause_type="qualification", source_spans=[
        {"source_field": "description", "text": text, "start": 0, "end": len(text)}
    ])
    duplicate = _job("structural", "Intern", [clause], qualifications=[text])
    assert len(build_requirement_occurrences(duplicate)) == 1
    duplicate["certifications"] = [text]
    assert len(build_requirement_occurrences(duplicate)) == 2
    other = deepcopy(clause)
    other["occurrence_id"] = "qual-2"
    other["source_spans"][0].update(start=len(text)+1, end=2*len(text)+1)
    duplicate["mandatory_clauses"].append(other)
    assert len(build_requirement_occurrences(duplicate)) == 3



def test_unqualified_enrollment_variants_and_truncated_scope_use_literal_source():
    cases = [
        ("Currently enrolled in a degree program", "laufendes Studium", "laufendes Studium, z. B. BWL oder Informatik", "S"),
        ("Immatrikulation an einer Hochschule", "Immatrikuliert an einer Hochschule", "Immatrikuliert an einer Hochschule, gern Wirtschaft, Wirtschaftsinformatik oder Ähnliches", "S"),
        ("Immatrikulation an einer Hochschule", "Immatrikuliert an einer Hochschule", "Immatrikuliert an einer Hochschule, gern Wirtschaft, noch zwei Semester", "U"),
        ("Immatrikulation an einer Hochschule", "Immatrikuliert an einer Hochschule", "Immatrikuliert an einer Hochschule, gern Wirtschaft, mindestens 2 Semester", "U"),
        ("Immatrikulation an einer Hochschule", "Immatrikuliert an einer Hochschule", "Immatrikuliert an einer Hochschule, gern Wirtschaft, Vollzeit zwingend", "U"),
        ("Immatrikulierte*r Student*in", "Du bist immatrikulierte*r Student*in", "Du bist immatrikulierte*r Student*in", "S"),
        ("Currently enrolled at a university or college", "Du bist aktuell an einer Hochschule oder Universität immatrikuliert", "Du bist aktuell an einer Hochschule oder Universität immatrikuliert, idealerweise in BWL", "S"),
        ("Currently enrolled university student", "Currently enrolled university student", "Currently enrolled university student (Business; law is an advantage).", "U"),
        ("Immatrikulierte*r Student*in", "Du bist immatrikulierte*r Student*in", "Du bist immatrikulierte*r Student*in mit dem Schwerpunkt Online Marketing", "U"),
        ("Eingeschriebener Student", "Du bist eingeschriebener Student", "Du bist eingeschriebener Student und studierst noch mindestens 2 Semester.", "U"),
        ("Eingeschriebener Student", "Du bist eingeschriebener Student", "Idealerweise: Du bist eingeschriebener Student", "U"),
        ("Currently enrolled university student", "Currently enrolled university student", "Currently enrolled university student is not required.", "U"),
        ("Currently enrolled university student", "Currently enrolled university student", "Not Currently enrolled university student.", "U"),
        ("Currently enrolled in a degree program", "Currently enrolled in a degree program", "Currently enrolled in a degree program, ideally in engineering, with at least two semesters remaining.", "U"),
        ("Currently enrolled in a degree program", "Currently enrolled in a degree program", "Currently enrolled in a degree program, ideally in engineering and with at least two semesters remaining.", "U"),
        ("Eingeschriebener Student", "Du bist eingeschriebener Student", "Du bist eingeschriebener Student, idealerweise in BWL, mit mindestens zwei verbleibenden Semestern.", "U"),
        ("Currently enrolled university student", "Currently enrolled university student", "Currently enrolled university student; any field of study can apply; minimum two semesters remaining.", "U"),
        ("Currently enrolled university student", "Currently enrolled university student", "Currently enrolled university student, and full-time enrollment is required, experience is preferred.", "U"),
        ("Currently enrolled in a degree program", "Currently enrolled in a degree program", "Currently enrolled in a degree program, ideally in engineering.", "S"),
        ("Currently enrolled university student", "Currently enrolled university student", "Currently enrolled university student, and full-time enrollment is required and experience is preferred.", "U"),
        ("Currently enrolled university student", "Currently enrolled university student", "Currently enrolled university student, and experience is preferred.", "S"),
        ("Currently enrolled university student", "Currently enrolled university student", "Currently enrolled university student; any field of study can apply.", "S"),
        ("Currently enrolled in a degree program", "currently enrolled in a degree program", "There is no need to be currently enrolled in a degree program.", "U"),
        ("Currently enrolled student", "currently enrolled student", "You do not have to be a currently enrolled student.", "U"),
        ("Currently enrolled student", "currently enrolled student", "Preferably a currently enrolled student.", "U"),
        ("Currently enrolled student", "currently enrolled student", "We are looking for a full-time currently enrolled student.", "U"),
        ("Currently enrolled student", "currently enrolled student", "Applicants must be a doctoral currently enrolled student.", "U"),
        ("Currently enrolled student", "Currently enrolled student", "Preferred qualifications:\n- SQL\n- Currently enrolled student", "U"),
        ("Currently enrolled student", "Currently enrolled student", "Preferably:\nCurrently enrolled student", "U"),
        ("Currently enrolled student", "Currently enrolled student", "Not required:\nCurrently enrolled student", "U"),
        ("Currently enrolled student", "Currently enrolled student", "Full-time enrollment:\nCurrently enrolled student", "U"),
        ("Currently enrolled student", "Currently enrolled student", "Currently enrolled student\n(preferred but not required)", "U"),
        ("Currently enrolled student", "Currently enrolled student", "Currently enrolled student\nwith at least two semesters remaining", "U"),
        ("Currently enrolled student", "Currently enrolled student", "Currently enrolled student.\n(not required)", "U"),
        ("Currently enrolled student", "Currently enrolled student", "Currently enrolled student\nMinimum two semesters remaining", "U"),
        ("Currently enrolled student", "Currently enrolled student", "Currently enrolled student\nand must remain enrolled for two semesters", "U"),
        ("Currently enrolled student", "Currently enrolled student", "Currently enrolled student\n- SQL skills", "S"),
        ("Currently enrolled student", "Currently enrolled student", "Currently enrolled student\nYour responsibilities:\nImprove data quality", "S"),
        ("Currently enrolled student", "Currently enrolled student", "Currently enrolled student\nPreferred qualifications: SQL", "S"),
        ("Currently enrolled student", "Currently enrolled student", "Currently enrolled student\n\nwith a separate paragraph", "S"),
        ("Currently enrolled student", "Currently enrolled student", "Currently enrolled student\n(m/w/d)", "S"),
        ("Currently enrolled student", "currently enrolled student", "You do not have to be a\ncurrently enrolled student.", "U"),
        ("Currently enrolled student", "currently enrolled student", "Applicants must be a full-time\ncurrently enrolled student.", "U"),
        ("Currently enrolled student", "currently enrolled student", "You must be a currently enrolled student.", "S"),
        ("Currently enrolled student", "currently enrolled student", "We are looking for a currently enrolled student.", "S"),
        ("Currently enrolled in a degree program", "laufendes Studium", "Qualifikation: laufendes Studium, z. B. BWL oder Informatik", "S"),
        ("Currently enrolled student", "Currently enrolled student", "Required qualifications:\n- SQL\n- Currently enrolled student", "S"),
        ("Eingeschriebener Student", "eingeschriebener Student", "- Du bist eingeschriebener Student.", "S"),
    ]
    jobs = []
    for i, (wording, quote, source, _) in enumerate(cases):
        start = source.index(quote)
        clause = _clause("edu", wording, clause_type="education", source_spans=[
            {"source_field": "description", "text": quote, "start": start, "end": start+len(quote)}
        ])
        jobs.append(_job(f"variant-{i}", "Data intern", [clause], description_cleaned=source))
    admitted, _ = _run(_profile(), jobs)
    states = {row["job_url"]: row["coverage"]["states"][0]["state"] for row in admitted}
    assert [states[f"variant-{i}"] for i in range(len(cases))] == [case[-1] for case in cases]



@pytest.mark.parametrize("separator", [" ", "\n"])
def test_separate_verified_conjunct_does_not_invalidate_enrollment_atom(separator):
    quote = "Du bist an einer Hochschule eingeschrieben"
    internship = "musst ein mindestens 4 Monate langes Pflichtpraktikum absolvieren"
    source = f"{quote}{separator}und {internship}."
    first = _clause("edu", "An einer Hochschule eingeschrieben sein", clause_type="education", source_spans=[
        {"source_field": "description", "text": quote, "start": 0, "end": len(quote)}
    ])
    start = source.index(internship)
    second = _clause("internship", internship, clause_type="employment_constraint", source_spans=[
        {"source_field": "description", "text": internship, "start": start, "end": start+len(internship)}
    ])
    job = _job("conjunct", "Data internship", [first, second], description_cleaned=source)
    admitted, _ = _run(_profile(), [job])
    states = {s["occurrence_id"]: s["state"] for s in admitted[0]["coverage"]["states"]}
    assert states == {"edu": "S", "internship": "U"}
    job["mandatory_clauses"].pop()
    admitted, _ = _run(_profile(), [job])
    assert admitted[0]["coverage"]["states"][0]["state"] == "U"


def test_structural_skill_route_is_source_complete_and_never_promotes_proficiency():
    profile = _profile()
    cases = [
        ("Python", "Python", "qualification", "S"),
        ("Sicherer Umgang mit Python", "Sicherer Umgang mit Python", "qualification", "P"),
        ("Python", "No Python required", "qualification", "U"),
        ("Python", "Python and Kubernetes", "qualification", "U"),
        ("Python", "Python", "employment_constraint", "U"),
        ("Sicherer Umgang mit Kubernetes", "Sicherer Umgang mit Kubernetes", "qualification", "U"),
        ("Currently studying", "Currently studying", "education", "S"),
        ("Currently studying", "Currently studying engineering", "education", "U"),
    ]
    jobs = []
    for i, (wording, source, kind, expected) in enumerate(cases):
        span_at = source.index(wording) if wording in source else 0
        clause = _clause(f"case-{i}", wording, clause_type=kind,
            source_spans=[{"source_field": "description", "start": span_at, "end": span_at + len(wording), "text": wording}])
        jobs.append(_job(f"structural-{i}", "Analyst internship", [clause], description_cleaned=source))
    admitted, _ = _run(profile, jobs)
    results = {row["job_url"]: row["coverage"]["states"][0] for row in admitted}
    for i, (_, _, _, expected) in enumerate(cases):
        assert results[f"structural-{i}"]["state"] == expected, results[f"structural-{i}"]


def test_job_condition_is_neutral_but_availability_remains_unknown():
    cases = ["Praktikumsdauer von 6 Monaten", "Must be available for six months", "Befristung bis 30.06.2027", "Proof of enrollment"]
    jobs = [_job(f"condition-{i}", "Analyst internship", [_clause(f"c{i}", word, clause_type="employment_constraint", source_spans=[{"source_field": "description", "start": 0, "end": len(word), "text": word}])], description_cleaned=word) for i, word in enumerate(cases)]
    admitted, _ = _run(_profile(), jobs)
    for job in admitted:
        i = int(job["job_url"].split("-")[-1])
        state = job["coverage"]["states"][0]
        assert state["state"] == "U"
        if i in (0, 2):
            assert state["category"] == "job_condition" and state["candidate_availability"] == "unknown"
            assert job["coverage"]["required"]["total"] == 0
        else:
            assert state["category"] == "required"


def test_structural_proof_does_not_infer_compound_optional_or_unavailable_evidence():
    from fitcv.shortlist_structural_proof import StructuralSkillProof, project_job_conditions
    proof = StructuralSkillProof(evidence.build_evidence_projection(_profile())["items"], {})
    for source, wording, more in [
        ("Preferred qualifications:\n- SQL\n- Python", "Python", {}),
        ("Python or other tools", "Python", {}),
        ("Python", "Python", {"compound_child": True}),
        ("Python", "Python", {"required": False}),
        ("Python", "Python", {"source_grounding": "unverified"}),
    ]:
        start = source.index(wording)
        clause = _clause("skill", wording, clause_type="qualification", source_spans=[{"source_field": "description", "start": start, "end": start + len(wording), "text": wording}])
        clause.update(more)
        assert not list(proof.candidates(_job("control", "Analyst", [clause], description_cleaned=source)))
    text = "Praktikumsdauer von 6 Monaten"
    clause = _clause("condition", text, clause_type="employment_constraint", qualifiers={"duration": {"months": 12, "comparator": "eq"}}, source_spans=[{"source_field": "description", "start": 0, "end": len(text), "text": text}])
    state = {"occurrence_id": "condition", "category": "required", "state": "U"}
    assert project_job_conditions(_job("control", "Analyst", [clause], description_cleaned=text), [state]) == [state]


def test_legacy_skill_alias_same_located_proficiency_is_not_double_counted():
    source = "Du bist sicher in Python.\nSicher in Python"
    typed = _clause("skill", "Sicherer Umgang mit Python", source_spans=[{"source_field": "description", "start": 0, "end": 25, "text": source[:25]}])
    # The unnumbered legacy row is a fragment of the typed affirmative sentence.
    legacy = {"clause_id": "legacy", "clause_type": "mandatory", "required": True, "source_grounding": "verified", "value": "Sicher in Python", "source_spans": [{"source_field": "description", "start": 8, "end": 24, "text": source[8:24]}]}
    job = _job("same", "Analyst", [typed, legacy], description_cleaned=source)
    assert len(build_requirement_occurrences(job)) == 1
    independent = deepcopy(job)
    independent["mandatory_clauses"][1]["source_spans"] = [{"source_field": "description", "start": 26, "end": len(source), "text": source[26:]}]
    assert len(build_requirement_occurrences(independent)) == 2
    changed = deepcopy(job)
    changed["mandatory_clauses"][0]["value"] = "Sicherer Umgang mit SQL"
    assert len(build_requirement_occurrences(changed)) == 2


def test_current_study_partial_retains_discipline_and_optional_field_list():
    profile = _profile()
    cases = [
        ("Eingeschrieben sein", "Du bist eingeschrieben", " und studierst Informatik", "P"),
        ("Eingeschrieben sein", "Du bist eingeschrieben", "", "U"),
        ("Eingeschrieben sein", "Du bist eingeschrieben", " und studierst nicht Informatik", "U"),
        ("Eingeschriebene/r Student/in", "Du bist eingeschriebene/r Student/in", ", idealerweise in Marketing, Kommunikation oder BWL.", "S"),
        ("Eingeschriebene/r Student/in", "Du bist eingeschriebene/r Student/in", ", idealerweise in Marketing, aber mindestens vier Semester.", "U"),
    ]
    jobs = [_job(f"study-{i}", "Analyst internship", [_clause(f"study{i}", word, clause_type="education", source_spans=[{"source_field": "description", "start": 0, "end": len(span), "text": span}])], description_cleaned=span+tail) for i,(word,span,tail,_) in enumerate(cases)]
    admitted, _ = _run(profile,jobs)
    for job in admitted:
        i = int(job["job_url"].split("-")[-1])
        assert job["coverage"]["states"][0]["state"] == cases[i][-1], job["coverage"]["states"]


def test_structural_skill_question_and_postposed_negation_are_not_proof():
    from fitcv.shortlist_structural_proof import StructuralSkillProof
    proof = StructuralSkillProof(evidence.build_evidence_projection(_profile())["items"], {})
    for source, quote in [("Python. Not required", "Python."), ("Python?", "Python?")]:
        clause = _clause("skill", "Python", clause_type="qualification", source_spans=[{"source_field": "description", "start": 0, "end": len(quote), "text": quote}])
        assert not list(proof.candidates(_job("control", "Analyst", [clause], description_cleaned=source)))


def test_soft_wrapped_skill_fragments_and_optional_heading_do_not_prove_core():
    profile = _profile()
    sources = ["Python\nand Kubernetes", "Python\nis not required", "Preferred skills:\n- Python", "Optional qualifications:\nSQL\nPython"]
    jobs = []
    for i, source in enumerate(sources):
        start = source.index("Python")
        cl = _clause(f"wrapped-{i}", "Python", clause_type="qualification", source_spans=[{"source_field": "description", "start": start, "end": start+6, "text": "Python"}])
        jobs.append(_job(f"wrapped-{i}", "Analyst internship", [cl], description_cleaned=source))
    admitted, _ = _run(profile, jobs)
    assert all(row["coverage"]["states"][0]["state"] == "U" for row in admitted), [(row["job_url"],row["coverage"]["states"][0]["state"]) for row in admitted]


def test_wrapped_job_duration_does_not_remove_candidate_availability_obligation():
    word = "Praktikumsdauer von 6 Monaten"
    source = word + "\nund du musst sechs Monate verfuegbar sein"
    clause = _clause("duration", word, clause_type="employment_constraint", source_spans=[{"source_field": "description", "start": 0, "end": len(word), "text": word}])
    admitted, _ = _run(_profile(), [_job("availability", "Analyst internship", [clause], description_cleaned=source)])
    state = admitted[0]["coverage"]["states"][0]
    assert state["category"] == "required" and state["state"] == "U"


def test_preferred_field_list_cannot_swallow_mandatory_remaining_enrollment_duration():
    word = "Currently enrolled university student"
    source = word + ", ideally in engineering, enrolled through next summer"
    clause = _clause("enroll-remain", word, clause_type="education", source_spans=[{"source_field": "description", "start": 0, "end": len(word), "text": word}])
    admitted, _ = _run(_profile(), [_job("enrollment-remaining", "Analyst internship", [clause], description_cleaned=source)])
    assert admitted[0]["coverage"]["states"][0]["state"] == "U"


def test_structural_source_boundary_preserves_independent_bullets_and_rejects_wrapped_proficiency():
    examples = [
        ("Requirements:\n- Python\n- Kubernetes", "S"),
        ("Python.\nKubernetes", "S"),
        ("Preferred skills:\n- SQL.\n- Python", "U"),
        ("Python\nprofessional experience required", "U"),
        ("No\nPython required", "U"),
    ]
    jobs = []
    for i, (source, expected) in enumerate(examples):
        start = source.index("Python")
        clause = _clause(f"boundary-{i}", "Python", clause_type="qualification", source_spans=[{"source_field": "description", "start": start, "end": start+6, "text": "Python"}])
        jobs.append(_job(f"boundary-{i}", "Analyst internship", [clause], description_cleaned=source))
    admitted, _ = _run(_profile(), jobs)
    for row in admitted:
        i = int(row["job_url"].split("-")[-1])
        assert row["coverage"]["states"][0]["state"] == examples[i][1], row["coverage"]["states"]


def test_bounded_preferred_fields_preserve_real_lists_without_other_required_scope():
    word = "Currently enrolled university student"
    examples = [(", ideally in engineering, economics or business administration", "S"),
                (", idealerweise in Gestaltung, Grafik- oder Kommunikationsdesign", "S"),
                (", ideally in engineering, graduating after summer", "U"),
                (", ideally in engineering, valid work permit", "U"),
                (", ideally in engineering enrolled through summer", "U")]
    jobs = [_job(f"field-{i}", "Analyst internship", [_clause(f"field-{i}", word, clause_type="education", source_spans=[{"source_field": "description", "start": 0, "end": len(word), "text": word}])], description_cleaned=word+suffix) for i,(suffix,_) in enumerate(examples)]
    admitted, _ = _run(_profile(), jobs)
    for row in admitted:
        i = int(row["job_url"].split("-")[-1])
        assert row["coverage"]["states"][0]["state"] == examples[i][1]


def test_verified_enrollment_generic_qualification_alias_is_not_a_second_root():
    text = "Eingeschriebener Student (Universit\u00e4t oder Hochschule)"
    wording = "Eingeschriebener Student an einer Universit\u00e4t oder Hochschule"
    clause = _clause("edu-1", wording, clause_type="education", source_spans=[
        {"source_field": "description", "text": text, "start": 0, "end": len(text)}])
    job = _job("enroll-generic-alias", "Intern", [clause], description_cleaned=text,
               education=[wording], qualifications=[wording])
    admitted, _ = _run(_profile(), [job])
    assert [(s["state"], s["occurrence_id"]) for s in admitted[0]["coverage"]["states"]] == [("S", "edu-1")]
    job["qualifications"] = [{"occurrence_id": "independent", "value": wording,
                              "qualifiers": {"minimum_semester": 3}}]
    assert len(build_requirement_occurrences(job)) == 2


@pytest.mark.parametrize(("quote", "wording", "qualifiers"), [
    ("Startdatum: fr\u00fchestens ab 15.02.2027", "Start fr\u00fchestens am 15.02.2027", {}),
    ("Dauer: 6 Monate", "Internship duration of 6 months", {"duration": {"months": 6, "comparator": "eq"}}),
    ("Arbeitszeit: Vollzeit", "Full-time working hours", {}),
])
def test_legacy_job_label_paraphrases_stay_advisory(quote, wording, qualifiers):
    clause = _clause("cond", wording, clause_type="employment_constraint", qualifiers=qualifiers, source_spans=[
        {"source_field": "description", "text": quote, "start": 0, "end": len(quote)}])
    job = _job("label", "Intern", [clause], description_cleaned=quote)
    admitted, _ = _run(_profile(), [job])
    state = admitted[0]["coverage"]["states"][0]
    assert state["category"] == "job_condition" and state["candidate_availability"] == "unknown"
    # Exact same quoted label may not erase an independent candidate-availability statement.
    job["mandatory_clauses"][0]["value"] = wording + " and candidate must be available"
    admitted, _ = _run(_profile(), [job])
    assert admitted[0]["coverage"]["states"][0]["category"] == "required"


def test_current_business_analytics_field_attests_exact_named_enrollment_option():
    profile = _profile()
    profile["education"][0]["field"] = "Operations Research and Business Analytics"
    source = ("Du bist in Wirtschaftsinformatik, Business Analytics, "
              "Data Science oder einem vergleichbaren Studiengang eingeschrieben.")
    wording = ("Eingeschrieben in Wirtschaftsinformatik, Business Analytics, "
               "Data Science oder einem vergleichbaren Studiengang")

    def c(oid, text, quote, **extra):
        start = source.index(quote)
        return _clause(oid, text, clause_type="education", source_spans=[
            {"source_field": "description", "text": quote, "start": start, "end": start+len(quote)}], **extra)

    plain = _job("field-plain", "Intern", [c("education", wording, source)], description_cleaned=source)
    options = ["Wirtschaftsinformatik", "Business Analytics", "Data Science", "einem vergleichbaren Studiengang"]
    children = [c(f"leaf-{i}", f"Eingeschrieben in {x}", x, compound_child=True) for i, x in enumerate(options)]
    compound = _job("field-or", "Intern", [c("education", wording, source, compound_operator="OR",
                    child_occurrence_ids=[f"leaf-{i}" for i in range(len(options))]), *children],
                    description_cleaned=source)
    admitted, _ = _run(profile, [plain, compound])
    by_url = {j["job_url"]: j for j in admitted}
    assert by_url["field-plain"]["coverage"]["required"]["supported"] == 1
    assert by_url["field-or"]["coverage"]["required"]["supported"] == 1
    states = {row["occurrence_id"]: row for row in by_url["field-or"]["coverage"]["states"]}
    assert states["education"]["satisfying_child_ids"] == ["leaf-1"]
    assert {row["occurrence_id"] for row in by_url["field-or"]["stage5_evidence"]
            if row.get("evidence_role") == "education_enrollment"} == {"leaf-1"}
    # No support from an inactive degree, a field substring, a comparable-field
    # inference, or a clipped source describing minimum remaining enrollment.
    unrelated = deepcopy(profile)
    unrelated["education"][0]["field"] = "Business Analytics Management"
    admitted, _ = _run(unrelated, [plain])
    assert admitted[0]["coverage"]["required"]["supported"] == 0
    plain["description_cleaned"] = source.rstrip(".") + " und zwar mindestens noch zwei Semester."
    plain["mandatory_clauses"][0]["source_spans"][0].update(text=source.rstrip("."), end=len(source)-1)
    admitted, _ = _run(profile, [plain])
    assert admitted[0]["coverage"]["required"]["supported"] == 0
    # Commas alone cannot turn multiple mandatory disciplines into alternatives.
    ambiguous = "Du bist in Business Analytics, Data Science eingeschrieben."
    plain["description_cleaned"] = ambiguous
    plain["mandatory_clauses"][0].update(value="Eingeschrieben in Business Analytics, Data Science",
        source_spans=[{"source_field": "description", "text": ambiguous, "start": 0, "end": len(ambiguous)}])
    admitted, _ = _run(profile, [plain])
    assert admitted[0]["coverage"]["required"]["supported"] == 0


def test_verified_deterministic_v1_mandatory_fallback_and_flat_qualification_share_one_root():
    from hashlib import sha256
    quote = "Strong interest in Generative AI"
    clause = {"clause_id": sha256(f"mandatory\0{quote}".encode()).hexdigest()[:16],
              "clause_type": "mandatory", "value": quote, "required": True,
              "source_grounding": "verified",
              "source_spans": [{"source_field": "description", "text": quote, "start": 0, "end": len(quote)}]}
    job = _job("generic-projection", "Intern", [clause], description_cleaned=quote, qualifications=[quote])
    assert len(build_requirement_occurrences(job)) == 1
    # A repeated phrase at a distinct source occurrence is not uniquely linked.
    job["description_cleaned"] += "\n" + quote
    assert len(build_requirement_occurrences(job)) == 2


@pytest.mark.parametrize(("quote", "continuation", "expected"), [
    ("In Business Analytics eingeschrieben", "sein ist nicht erforderlich.", "U"),
    ("Eingeschrieben in Business Analytics", "ist von Vorteil.", "U"),
    ("Du bist in Business Analytics eingeschrieben", "aber ab sofort auch Vollzeit verf\u00fcgbar.", "U"),
    ("Du bist in Business Analytics eingeschrieben", "sowie mindestens zwei weitere Semester.", "U"),
    ("Eingeschrieben in Business Analytics", "w\u00e4re w\u00fcnschenswert.", "U"),
    ("Eingeschrieben in Business Analytics", "nicht erforderlich.", "U"),
    ("Eingeschrieben in Business Analytics", "von Vorteil.", "U"),
    ("Currently enrolled university student", "is not required.", "U"),
    ("Du bist in Business Analytics eingeschrieben", "- SQL-Kenntnisse", "S"),
    ("Du bist in Business Analytics eingeschrieben", "Deine Aufgaben:", "S"),
    ("Du bist in Business Analytics eingeschrieben", "", "S"),
])
def test_field_enrollment_wrapped_scope_remains_complete(quote, continuation, expected):
    profile = _profile()
    profile["education"][0]["field"] = "Operations Research and Business Analytics"
    source = quote + ("\n" + continuation if continuation else "")
    clause = _clause("edu", quote, clause_type="education", source_spans=[
        {"source_field": "description", "text": quote, "start": 0, "end": len(quote)}])
    admitted, _ = _run(profile, [_job("field-wrap", "Intern", [clause], description_cleaned=source)])
    assert admitted[0]["coverage"]["states"][0]["state"] == expected


def test_preferred_field_enrollment_heading_keeps_core_unknown():
    profile = _profile()
    profile["education"][0]["field"] = "Business Analytics"
    quote = "Eingeschrieben in Business Analytics"
    prefix = "Bevorzugt:\n- "
    clause = _clause("edu", quote, clause_type="education", source_spans=[
        {"source_field": "description", "text": quote, "start": len(prefix), "end": len(prefix)+len(quote)}])
    admitted, _ = _run(profile, [_job("field-pref", "Intern", [clause], description_cleaned=prefix+quote)])
    assert admitted[0]["coverage"]["states"][0]["state"] == "U"


@pytest.mark.parametrize(("quote", "wording", "prefix", "suffix", "expected"), [
    ("Dauer: 6 Monate", "Praktikumsdauer von 6 Monaten", "", "\nlang muss der Bewerber verf\u00fcgbar sein.", "required"),
    ("Startdatum: fr\u00fchestens ab 15.02.2027", "Start fr\u00fchestens am 15.02.2027",
     "", "\naber bereits im Januar verf\u00fcgbar sein.", "required"),
    ("Dauer: 6 Monate", "Praktikumsdauer von 6 Monaten", "Bevorzugt:\n- ", "", "required"),
    ("Dauer: 6 Monate", "Praktikumsdauer von 6 Monaten", "", "\nm\u00f6glich.", "required"),
    ("Dauer: 6 Monate", "Praktikumsdauer von 6 Monaten", "", "\n- SQL-Kenntnisse", "job_condition"),
    ("Startdatum: fr\u00fchestens ab 15.02.2027", "Start fr\u00fchestens am 15.02.2027",
     "", "", "job_condition"),
])
def test_legacy_job_labels_require_complete_nonoptional_source_scope(quote, wording, prefix, suffix, expected):
    clause = _clause("cond", wording, clause_type="employment_constraint", source_spans=[
        {"source_field": "description", "text": quote, "start": len(prefix), "end": len(prefix)+len(quote)}])
    job = _job("label-wrap", "Intern", [clause], description_cleaned=prefix+quote+suffix)
    admitted, _ = _run(_profile(), [job])
    assert admitted[0]["coverage"]["states"][0]["category"] == expected
