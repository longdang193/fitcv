"""Source-block extraction and typed proof through actual production entry points."""
import json
from pathlib import Path

import pytest
import yaml

from fitcv.contracts import build_requirement_occurrences
from fitcv.enrich import build_extraction_prompt, merge_scraped_and_enriched, parse_extraction_response
from fitcv.pipeline_stage_runner import _execute_requirement_aware_shortlist_stage
from fitcv.requirement_source_blocks import render_source_blocks, source_blocks
from fitcv.shortlist_selection import validate_evidence_manifest


def clause(oid, text, block="B1", *, kind="qualification", skill=None, scope="candidate", **kw):
    return {"occurrence_id": oid, "value": text, "source_text": text, "source_block_id": block,
            "clause_type": kind, "scope_kind": scope,
            **({"skill_text": skill} if skill else {}), **kw}


def job(source, clauses, **fields):
    result = parse_extraction_response(json.dumps({"mandatory_clauses": clauses, **fields}), {})
    assert not result["errors"]
    return merge_scraped_and_enriched(
        {"job_url": "https://example.test/jobs/123", "title": "Analytics internship", "description": source},
        result["parsed"], {"prompts": {"enrich": {"extraction": {"prompt_id": "enrich.extraction.source_attested.v2"}}}},
    )


def run(j):
    profile = yaml.safe_load(Path("data/candidate_profile.v2.sample.yaml").read_text(encoding="utf-8"))
    state = {}
    admitted, *_ = _execute_requirement_aware_shortlist_stage(
        run_id="typed-source", state=state, profile=profile, passed_jobs=[j],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"},
                "evidence_retrieval": {"semantic_alignment": {"enabled": False}}},
        reporter=None, pipeline_store=object(), persist=False,
    )
    assert admitted
    return admitted[0]


def test_prompt_lines_are_not_source_text_and_crlf_offsets_stay_exact():
    source = "Requirements:\r\n\r\nPython\r\nSQL"
    assert render_source_blocks(source) == "[B1] Requirements:\r\n\r\n[B2] Python\r\n[B3] SQL"
    assert [source[b.start:b.end] for b in source_blocks(source).values()] == ["Requirements:", "Python", "SQL"]
    assert "[B2] Python" not in build_extraction_prompt(source, {})
    config = {"prompts": {"enrich": {"extraction": {"prompt_id": "enrich.extraction.source_attested.v2"}}}}
    assert "[B2] Python" in build_extraction_prompt(source, {}, config)
    row = job(source, [clause("sql", "SQL", "B3", kind="required_skill", skill="SQL")])
    span = row["mandatory_clauses"][0]["source_spans"][0]
    assert span["start"] == source.index("SQL") and source[span["start"]:span["end"]] == "SQL"
    assert span["source_block_id"] == "B3"


def test_repeated_quote_is_disambiguated_by_source_block_not_first_hit():
    source = "Preferred:\nPython\nRequirements:\nPython"
    row = job(source, [clause("required", "Python", "B4", kind="required_skill", skill="Python")])
    assert row["mandatory_clauses"][0]["source_spans"][0]["start"] == source.rindex("Python")
    ambiguous = job(source, [clause("ambiguous", "Python", "B99", kind="required_skill", skill="Python")])
    assert ambiguous["mandatory_clauses"][0]["source_grounding"] == "unverified"


def test_wrong_block_recovers_unique_literal_only():
    source = "Requirements:\nPython\nSQL"
    row = job(source, [clause("sql", "SQL", "B2", kind="required_skill", skill="SQL")])
    assert row["mandatory_clauses"][0]["source_grounding"] == "verified"
    assert row["mandatory_clauses"][0]["source_spans"][0]["source_block_id"] == "B3"
    bad = job(source, [clause("sql", "R", "B2", kind="required_skill", skill="R")])
    assert bad["mandatory_clauses"][0]["source_grounding"] == "unverified"


def test_actual_alternative_with_full_constituents_retains_group_and_shared_scope():
    source = "Du hast einen Bachelor-Abschluss mit Top-Noten oder befindest dich aktuell im Gap Year oder im Master-Studium."
    rows = [
        clause("group", source, kind="education", compound_operator="OR", child_occurrence_ids=["degree", "gap", "master"]),
        clause("degree", "einen Bachelor-Abschluss mit Top-Noten", kind="education"),
        clause("gap", "befindest dich aktuell im Gap Year", kind="employment_constraint"),
        clause("master", "im Master-Studium", kind="education"),
    ]
    j = job(source, rows)
    assert all(c["source_grounding"] == "verified" for c in j["mandatory_clauses"])
    assert len(build_requirement_occurrences(j)) == 4
    assert "Top-Noten" in j["mandatory_clauses"][1]["value"]


@pytest.mark.parametrize("source,block", [
    ("No Python or SQL required", "B1"),
    ("Python or SQL and Kubernetes", "B1"),
    ("Preferred skills:\nPython or SQL", "B2"),
    ("Python or SQL\nis not required", "B1"),
])
def test_fresh_group_cannot_attest_truncated_or_optional_scope(source, block):
    j = job(source, [
        clause("group", "Python or SQL", block, compound_operator="OR", child_occurrence_ids=["py", "sql"]),
        clause("py", "Python", block, kind="required_skill", skill="Python"),
        clause("sql", "SQL", block, kind="required_skill", skill="SQL"),
    ])
    assert all(c["source_grounding"] == "unverified" for c in j["mandatory_clauses"])


@pytest.mark.parametrize("operator,connector,expected", [("AND", "and", "P"), ("OR", "or", "S")])
def test_grounded_groups_preserve_existing_and_or_candidate_proof(operator, connector, expected):
    source = f"Python {connector} Kubernetes"
    j = job(source, [
        clause("group", source, compound_operator=operator, child_occurrence_ids=["py", "kube"]),
        clause("py", "Python", kind="required_skill", skill="Python"),
        clause("kube", "Kubernetes", kind="required_skill", skill="Kubernetes"),
    ])
    result = run(j)
    assert next(s for s in result["coverage"]["states"] if s["occurrence_id"] == "group")["state"] == expected


def test_literal_skill_hint_reuses_typed_candidate_fact_without_proving_qualifier():
    quote = "Practical experience developing reproducible pipelines with Python"
    j = job(quote, [clause("py", quote, kind="required_skill", skill="Python")],
            required_skills=[quote], required_skill_entities=[{"raw_text": quote, "canonical": "python", "confidence": 0.99}])
    result = run(j)
    required = [s for s in result["coverage"]["states"] if s["category"] == "required"]
    assert len(required) == 1
    assert required[0]["occurrence_id"] == "py" and required[0]["state"] == "P"
    assert required[0]["evidence_ids"]
    validate_evidence_manifest(result["clause_coverage"]["evidence_manifest"], result["stage5_evidence"])


@pytest.mark.parametrize("source,quote,skill", [
    ("No Python required", "Python", "Python"),
    ("Python or SQL and Kubernetes", "Python", "Python"),
    ("Python and Kubernetes", "Python and Kubernetes", "Python"),
    ("Experience with Tableau", "Experience with Tableau", "Python"),
    ("Preferred skills:\nPython", "Python", "Python"),
    ("Interest in Python", "Interest in Python", "Python"),
])
def test_malformed_or_scoped_skill_hint_does_not_create_any_positive_proof(source, quote, skill):
    block = "B2" if "\n" in source else "B1"
    result = run(job(source, [clause("py", quote, block, kind="required_skill", skill=skill)]))
    assert not any(s["state"] in {"S", "P"} for s in result["coverage"]["states"] if s["category"] == "required")


def test_job_condition_is_delegated_but_availability_is_not_proven():
    quote = "Arbeitsort: Vor Ort"
    result = run(job(quote, [clause("term", quote, kind="employment_constraint", scope="job_condition")]))
    assert result["coverage"]["required"]["total"] == 0
    assert result["coverage"]["job_conditions"][0]["candidate_availability"] == "unknown"


def test_candidate_availability_cannot_be_delegated_by_provider_scope_label():
    source = "Start ab Februar 2027, du musst sechs Monate verfuegbar sein"
    result = run(job(source, [clause("term", "Start ab Februar 2027", kind="employment_constraint", scope="job_condition")]))
    assert result["coverage"]["required"]["unknown"] == 1
    assert not result["coverage"].get("job_conditions")


def test_unquoted_candidate_lines_are_advisory_not_new_requirements():
    source = "Dein Profil\nPython\nErste Auslandserfahrungen gesammelt\nArbeitsumfeld & Benefits\nFlexible hours"
    j = job(source, [clause("py", "Python", "B2", kind="required_skill", skill="Python")])
    assert j["enrichment_diagnostics"] == ["coverage_warning:unquoted_candidate_blocks:B3"]
    assert {r.occurrence_id for r in build_requirement_occurrences(j)} == {"py"}


@pytest.mark.parametrize("quote", ["We use Python in our stack", "Experience selling Python courses"])
def test_skill_mention_or_unrelated_action_does_not_establish_skill_proof(quote):
    result = run(job(quote, [clause("py", quote, kind="required_skill", skill="Python")]))
    assert result["coverage"]["required"]["unknown"] == 1


@pytest.mark.parametrize("quote,value", [
    ("Startdatum: fruehestens ab 15.03.2027", "Startdatum fruehestens ab 15.03.2027"),
    ("Dauer: 6 Monate", "Dauer 6 Monate"),
    ("Arbeitszeit: Vollzeit", "Arbeitszeit Vollzeit"),
])
def test_role_labels_preserve_separate_availability(quote, value):
    quote = quote.replace("fruehestens", "frühestens")
    value = value.replace("fruehestens", "frühestens")
    c = clause("term", quote, kind="employment_constraint", scope="job_condition")
    c["value"] = value
    j = run(job(quote, [c]))
    assert j["coverage"]["required"]["total"] == 0
    assert j["coverage"]["job_conditions"][0]["candidate_availability"] == "unknown"


def test_skill_hint_does_not_remove_existing_suite_component_partial_support():
    quote = "Sicherer Umgang mit MS Office, insbesondere Excel und PowerPoint"
    from fitcv.shortlist_structural_proof import StructuralSkillProof

    j = job(quote, [clause("office", quote, kind="required_skill", skill="MS Office")])
    item = {"evidence_id": "excel-fixture", "content_hash": "fixture",
            "source_refs": [{"document_id": "fixture"}], "skills": ["Microsoft Excel"],
            "text": "Built reporting dashboards using Microsoft Excel"}
    candidates = list(StructuralSkillProof([item], {}).candidates(j))
    assert len(candidates) == 1
    assessment = candidates[0]["requirement_assessments"]["office"]
    assert assessment["canonical_match"] and not assessment["qualified_support"]


def test_unquoted_candidate_line_is_visible_to_existing_ranking_review_channel():
    from fitcv.ai_score import build_ranking_job_input

    source = "Qualifikationen\nPython\nErste Auslandserfahrungen gesammelt\nZusätzliche Informationen\nFlexible hours"
    j = job(source, [clause("py", "Python", "B2", kind="required_skill", skill="Python")])
    data = json.loads(build_ranking_job_input(j, {})["job_requirements"])
    assert data["unverified_source_clauses"] == ["Erste Auslandserfahrungen gesammelt"]
    assert data["extraction_uncertainty"]["unquoted_candidate_block_count"] == 1
    assert data["mandatory_clauses"][0]["scope_kind"] == "candidate"
    assert all(c["value"] != "Erste Auslandserfahrungen gesammelt" for c in data["mandatory_clauses"])


def test_experimental_prompt_is_opt_in_and_cache_contracts_are_distinct():
    from fitcv.enrich import get_enrich_prompt_provenance, build_enrich_contract_fingerprint

    config = {"prompts": {"enrich": {"extraction": {"prompt_id": "enrich.extraction.source_attested.v2"}}}}
    baseline = get_enrich_prompt_provenance({})
    pilot = get_enrich_prompt_provenance(config)
    assert baseline["prompt_id"] == "enrich.extraction.v1"
    assert pilot["prompt_id"] == "enrich.extraction.source_attested.v2"
    assert baseline["effective_prompt_sha256"] != pilot["effective_prompt_sha256"]
    assert build_enrich_contract_fingerprint({})["fingerprint"] != build_enrich_contract_fingerprint(config)["fingerprint"]

def test_missing_provider_occurrence_id_is_derived_from_exact_source_and_routes_proof():
    source = "Qualifikationen:\nCurrently enrolled university student"
    c = clause("unused", "Currently enrolled university student", "B2", kind="education")
    c.pop("occurrence_id")
    j = job(source, [c], education=["Currently enrolled university student"])
    record = j["mandatory_clauses"][0]
    assert record["occurrence_id"].startswith("req-source:")
    assert job(source, [c])["mandatory_clauses"][0]["occurrence_id"] == record["occurrence_id"]
    assert len(build_requirement_occurrences(j)) == 1
    assert run(j)["coverage"]["required"]["supported"] == 1


def test_missing_id_on_job_label_is_derived_and_candidate_availability_stays_unknown():
    c = clause("unused", "Startdatum: ab sofort", kind="employment_constraint", scope="job_condition")
    c.pop("occurrence_id")
    result = run(job("Startdatum: ab sofort", [c]))
    assert result["coverage"]["required"]["total"] == 0
    assert result["coverage"]["job_conditions"][0]["candidate_availability"] == "unknown"


def test_repeated_fresh_identical_wording_in_distinct_blocks_has_distinct_generated_ids():
    source = "Python\nPython"
    a, b = clause("unused", "Python", "B1", kind="required_skill", skill="Python"), clause("unused", "Python", "B2", kind="required_skill", skill="Python")
    a.pop("occurrence_id")
    b.pop("occurrence_id")
    rows = job(source, [a,b])["mandatory_clauses"]
    assert rows[0]["occurrence_id"] != rows[1]["occurrence_id"]


def test_unlinked_flat_skills_are_only_relevance_not_mandatory_proof():
    from fitcv.evidence import build_required_skill_descriptors
    from fitcv.ai_score import build_ranking_job_input
    from fitcv.agentic_cv_analysis import build_analysis_input_summary
    from fitcv.requirement_source_blocks import SOURCE_ATTESTED_SKILL_MODE

    j = job("Our team uses Python and Excel every day.", [],
            required_skills=["Python", "Excel"],
            required_skill_entities=[{"raw_text": "Python", "canonical": "python", "confidence": .99},
                                     {"raw_text": "Excel", "canonical": "excel", "confidence": .99}])
    assert j["required_skill_proof_mode"] == SOURCE_ATTESTED_SKILL_MODE
    assert {e["proof_role"] for e in j["required_skill_entities"]} == {"relevance_only"}
    assert not [r for r in build_requirement_occurrences(j) if r.category == "required"]
    assert build_required_skill_descriptors(j, {}) == []
    result = run(j)
    assert result["coverage"]["required"]["total"] == 0
    ranking = json.loads(build_ranking_job_input(j, {})["job_requirements"])
    assert "skill_coverage" not in ranking
    assert ranking["skill_relevance_hints"]
    summary = build_analysis_input_summary(j)
    assert "required_skills" not in summary and summary["skill_relevance_hints"]


@pytest.mark.parametrize("operator,connector,expected", [("AND", "and", "P"), ("OR", "or", "S")])
def test_flat_group_children_project_without_minting_new_roots(operator, connector, expected):
    from fitcv.requirement_source_blocks import source_skill_requirement_contexts
    source = f"Python {connector} Kubernetes"
    j = job(source, [
        clause("group", source, compound_operator=operator, child_occurrence_ids=["py", "kube"]),
        clause("py", "Python", kind="required_skill", skill="Python"),
        clause("kube", "Kubernetes", kind="required_skill", skill="Kubernetes"),
    ], required_skills=["Python", "Kubernetes", "Excel"], required_skill_entities=[{"raw_text": v, "canonical": v, "confidence": .99} for v in ("Python", "Kubernetes", "Excel")])
    assert {r.occurrence_id for r in build_requirement_occurrences(j)} == {"group", "py", "kube"}
    projections = {e["raw_text"].lower(): (e.get("proof_role"), e.get("source_requirement_id")) for e in j["required_skill_entities"]}
    assert projections["python"] == ("source_projection", "py")
    assert projections["kubernetes"] == ("source_projection", "kube")
    assert projections["excel"] == ("relevance_only", None)
    result = run(j)
    assert result["coverage"]["required"]["total"] == 1
    assert next(s for s in result["coverage"]["states"] if s["occurrence_id"] == "group")["state"] == expected
    assert source_skill_requirement_contexts(j) == [source]


def test_bare_verified_python_is_single_root_with_proof_and_cache_marker():
    from fitcv.enrich import _cached_structured_row_to_enriched_payload, _map_to_run_structured_jobs_row
    from fitcv.requirement_source_blocks import source_attested_skill_mode
    j = job("Python", [clause("py", "Python", kind="required_skill", skill="Python")],
            required_skills=["Python"], required_skill_entities=[{"raw_text": "Python", "canonical": "python", "confidence": .99}])
    assert j["required_skill_entities"][0]["source_requirement_id"] == "py"
    assert run(j)["coverage"]["required"]["supported"] == 1
    stored = _map_to_run_structured_jobs_row(j, "test")
    assert source_attested_skill_mode(stored)
    assert source_attested_skill_mode(_cached_structured_row_to_enriched_payload(stored))


def test_qualified_suite_does_not_promote_example_tools_to_required_roots():
    source = "Sicherer Umgang mit MS Office, insbesondere Excel und PowerPoint"
    j = job(source, [clause("office", source, kind="required_skill", skill="MS Office")],
            required_skills=["MS Office", "Excel", "PowerPoint"], required_skill_entities=[{"raw_text": v, "canonical": v, "confidence": .99} for v in ("MS Office", "Excel", "PowerPoint")])
    assert {r.occurrence_id for r in build_requirement_occurrences(j)} == {"office"}
    assert len(j["required_skill_entities"]) == 3
    assert all(e.get("source_requirement_id") == "office" for e in j["required_skill_entities"])
    assert run(j)["coverage"]["required"]["total"] == 1


def test_unmodeled_shared_scope_cannot_be_proved_by_bare_alternative():
    source = "Experience with Python or Kubernetes"
    j = job(source, [
        clause("group", source, compound_operator="OR", child_occurrence_ids=["py", "kube"]),
        clause("py", "Python", kind="required_skill", skill="Python"),
        clause("kube", "Kubernetes", kind="required_skill", skill="Kubernetes"),
    ], required_skills=["Python", "Kubernetes"])
    result = run(j)
    assert result["coverage"]["required"]["supported"] == 0
    assert result["coverage"]["required"]["unknown"] == 1
    assert result["coverage"]["states"][0]["evidence_ids"]


def test_ambiguous_or_substring_projections_never_guess_source_ids():
    from fitcv.requirement_source_blocks import project_required_skill_entities
    j = job("Python\nPython\nNoSQL and C++", [
        clause("p1", "Python", "B1", kind="required_skill", skill="Python"),
        clause("p2", "Python", "B2", kind="required_skill", skill="Python"),
        clause("compound", "NoSQL and C++", "B3", kind="technical"),
    ])
    j["required_skill_entities"] = [{"raw_text": value, "source_requirement_id": "invented"} for value in ["Python", "SQL", "C", "NoSQL"]]
    result = project_required_skill_entities(j)
    by_name = {r["raw_text"]: r for r in result}
    for v in ("Python", "SQL", "C"):
        assert by_name[v]["proof_role"] == "relevance_only"
        assert "source_requirement_id" not in by_name[v]
    assert by_name["NoSQL"]["source_requirement_id"] == "compound"


def test_legacy_flat_skill_behavior_is_not_activated_by_provider_metadata():
    from fitcv.evidence import build_required_skill_descriptors
    from fitcv.requirement_source_blocks import source_attested_skill_mode
    source = "Python"
    p = parse_extraction_response(json.dumps({"mandatory_clauses": [], "required_skills": ["Python"]}), {})["parsed"]
    j = merge_scraped_and_enriched({"job_url": "https://example.test/legacy", "description": source}, p, {})
    assert not source_attested_skill_mode(j)
    assert build_required_skill_descriptors(j, {})
    j["required_skill_entities"] = [{"raw_text": "Python", "proof_role": "relevance_only"}]
    assert not source_attested_skill_mode(j)


def test_unique_projection_can_nominate_source_anchor_but_not_prove_experience():
    from fitcv.shortlist_structural_proof import StructuralSkillProof
    source = "Erste Erfahrung in der Datenanalyse"
    j = job(source, [clause("analysis", source, kind="required_skill")],
            required_skills=["Datenanalyse"], required_skill_entities=[{"raw_text": "Datenanalyse", "canonical": "Datenanalyse", "confidence": .99}])
    item = {"evidence_id": "analysis-fixture", "content_hash": "fixture",
            "source_refs": [{"document_id": "fixture"}], "skills": ["Datenanalyse"],
            "text": "Datenanalyse"}
    candidates = list(StructuralSkillProof([item], {}).candidates(j))
    assert len(candidates) == 1
    proof = candidates[0]["requirement_assessments"]["analysis"]
    assert proof["canonical_match"] and not proof["qualified_support"]


def test_cv_analysis_fingerprint_distinguishes_projection_mode_even_without_descriptors():
    from fitcv.evidence import build_cv_analysis_input_fingerprint
    profile = yaml.safe_load(Path("data/candidate_profile.v2.sample.yaml").read_text(encoding="utf-8"))
    j = job("Our team uses Python.", [], required_skills=["Python"])
    legacy = {key: value for key, value in j.items() if key != "required_skill_proof_mode"}
    first = build_cv_analysis_input_fingerprint(profile, legacy, {})
    second = build_cv_analysis_input_fingerprint(profile, j, {})
    assert first["fingerprint"] != second["fingerprint"]
    assert second["payload"]["job"]["required_skill_proof_mode"]


def test_truncated_legacy_skill_clause_remains_unknown_despite_linked_skill():
    source = "Erste Erfahrung in der Datenanalyse (z. B. mit Excel, Python, SQL oder BI-Tools) sowie idealerweise Kontakte."
    j = job(source, [clause("analysis", "Erste Erfahrung in der Datenanalyse", kind="required_skill")],
            required_skills=["Datenanalyse"], required_skill_entities=[{"raw_text": "Datenanalyse", "canonical": "Datenanalyse", "confidence": .99}])
    assert run(j)["coverage"]["required"]["supported"] == 0


def test_duration_upper_bound_is_not_requirement_negation_in_real_eligibility_group():
    source = ("Das Praktikum ist nur möglich, wenn Sie aktuell immatrikuliert sind, "
              "sich in einer Weiterbildung befinden, deren integraler Bestandteil die Absolvierung eines Praktikums ist "
              "oder der Studienabschluss zu Beginn des Praktikums nicht länger als 6 Monate zurückliegt.")
    j = job(source, [
        clause("group", source, kind="education", compound_operator="OR", child_occurrence_ids=["enrolled", "training", "grad"]),
        clause("enrolled", "Sie aktuell immatrikuliert sind", kind="education"),
        clause("training", "sich in einer Weiterbildung befinden, deren integraler Bestandteil die Absolvierung eines Praktikums ist", kind="education"),
        clause("grad", "der Studienabschluss zu Beginn des Praktikums nicht länger als 6 Monate zurückliegt",
               kind="education", qualifiers={"duration": {"months": 6, "comparator": "lte"}}),
    ])
    assert all(c["source_grounding"] == "verified" for c in j["mandatory_clauses"])
    assert len(build_requirement_occurrences(j)) == 4


@pytest.mark.parametrize("comparison", ["not more than 6 months", "no more than 6 months", "not less than 2 years", "nicht länger als 6 Monate", "nicht mehr als 6 Monate"])
def test_explicit_numeric_comparison_not_a_negated_requirement(comparison):
    from fitcv.requirement_source_blocks import complete_group_scope
    text = f"Enrollment or graduation {comparison} ago"
    assert complete_group_scope(text, 0, len(text))
    negative = f"No Python or SQL required, {comparison}"
    assert not complete_group_scope(negative, 0, len(negative))


def test_required_or_before_independent_optional_proposition_keeps_source_group():
    source = "Confident in Excel or Google Sheets; Jira, Confluence, Python, or SQL skills are advantageous."
    j = job(source, [
        clause("group", "Confident in Excel or Google Sheets", kind="required_skill", compound_operator="OR", child_occurrence_ids=["excel", "sheets"]),
        clause("excel", "Excel", kind="required_skill", skill="Excel"),
        clause("sheets", "Google Sheets", kind="required_skill", skill="Google Sheets"),
    ], required_skills=["Excel", "Google Sheets"], required_skill_entities=[{"raw_text": v, "canonical": v, "confidence": .99} for v in ("Excel", "Google Sheets")])
    assert all(c["source_grounding"] == "verified" for c in j["mandatory_clauses"])
    assert run(j)["coverage"]["required"]["total"] == 1
    from fitcv.requirement_source_blocks import verified_skill_leaves
    assert {c["occurrence_id"] for c, _ in verified_skill_leaves(j)} == {"excel", "sheets"}
    assert all(e.get("source_requirement_id") in {"excel", "sheets"} for e in j["required_skill_entities"])


@pytest.mark.parametrize("text,quote", [
    ("Python or SQL; and Kubernetes", "Python or SQL"),
    ("Python or SQL; is not required", "Python or SQL"),
    ("Python or SQL; these skills are advantageous.", "Python or SQL"),
    ("Python or SQL; Python skills are advantageous.", "Python or SQL"),
    ("Python or SQL; Jira skills are required.", "Python or SQL"),
    ("No Python or SQL required; Jira skills are advantageous.", "No Python or SQL required"),
    ("Preferred skills:\nPython or SQL; Jira skills are advantageous.", "Python or SQL"),
    ("Python or SQL; Jira skills are advantageous. You must hold a certificate.", "Python or SQL"),
])
def test_semicolon_context_still_rejects_truncated_or_nonmandatory_scope(text, quote):
    from fitcv.requirement_source_blocks import complete_group_scope
    start = text.index(quote)
    assert not complete_group_scope(text, start, start + len(quote))


def test_generated_fallback_within_verified_complete_source_is_not_second_requirement():
    source = "Sie sind eine kreative Persönlichkeit, der es Freude bereitet, Themen aufzubereiten"
    fallback = "Kreative Persönlichkeit, der es Freude bereitet, Themen aufzubereiten"
    j = job(source, [clause("full", source)], qualifications=[fallback])
    assert len(j["mandatory_clauses"]) == 1
    assert j["mandatory_clauses"][0]["occurrence_id"] == "full"
    assert len([r for r in build_requirement_occurrences(j) if r.category == "required"]) == 1


def test_unverified_or_distinct_source_does_not_erase_fallback():
    source = "Sie sind eine kreative Persönlichkeit.\nEigeninitiative."
    j = job(source, [clause("full", "Sie sind eine kreative Persönlichkeit", "B1")],
            qualifications=["Eigeninitiative"])
    assert {c["value"] for c in j["mandatory_clauses"]} == {"Sie sind eine kreative Persönlichkeit", "Eigeninitiative"}
    j = job("Sie sind eine kreative Persönlichkeit.\nSie sind eine kreative Persönlichkeit.",
            [clause("full", "Sie sind eine kreative Persönlichkeit", "B99")],
            qualifications=["Kreative Persönlichkeit"])
    assert len(j["mandatory_clauses"]) == 2
    assert j["mandatory_clauses"][0]["source_grounding"] == "unverified"


def test_cache_reuses_verified_source_after_only_synthetic_duplicate_removed(monkeypatch, tmp_path):
    from fitcv import enrich
    source = "Sie sind eine kreative Persönlichkeit, der es Freude bereitet, Themen aufzubereiten"
    fallback = "Kreative Persönlichkeit, der es Freude bereitet, Themen aufzubereiten"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "source-cache.sqlite3"))
    cfg = {"prompts": {"enrich": {"extraction": {"prompt_id": enrich.SOURCE_ATTESTED_PROMPT_ID}}}}
    raw = {"job_url": "https://example.test/jobs/123", "title": "Analytics internship", "description": source}
    implementation = enrich._dedupe_grounded_fallbacks
    with monkeypatch.context() as old:
        old.setattr(enrich, "_dedupe_grounded_fallbacks", lambda rows, **_: implementation(rows, source_attested=False))
        cached = job(source, [clause("full", source)], qualifications=[fallback])
    assert len(cached["mandatory_clauses"]) == 2
    assert all(c["source_grounding"] == "verified" for c in cached["mandatory_clauses"])
    fingerprint = enrich.build_raw_job_fingerprint(raw)["fingerprint"]
    cached.update(raw_job_fingerprint=fingerprint, enrich_contract_fingerprint="source-v2")
    assert enrich.load_structured_jobs([cached], cfg) == 1
    result = enrich.lookup_reusable_structured_jobs([raw], cfg, raw_job_fingerprints={raw["job_url"]: fingerprint},
                                                     enrich_contract_fingerprint="source-v2")
    assert len(result[raw["job_url"]]["mandatory_clauses"]) == 1
    assert result[raw["job_url"]]["mandatory_clauses"][0]["occurrence_id"] == "full"


def test_scope_revision_only_changes_experimental_assessment_fingerprints(monkeypatch):
    from fitcv import shortlist_selection, evidence
    profile = yaml.safe_load(Path("data/candidate_profile.v2.sample.yaml").read_text(encoding="utf-8"))
    experimental = job("Python", [clause("py", "Python", kind="required_skill", skill="Python")])
    legacy = {key: value for key, value in experimental.items() if key != "required_skill_proof_mode"}
    first = shortlist_selection.shortlist_assessment_job_inputs(experimental, "job")
    legacy_first = shortlist_selection.shortlist_assessment_job_inputs(legacy, "job")
    first_analysis = evidence.build_cv_analysis_input_fingerprint(profile, experimental, {})
    legacy_analysis = evidence.build_cv_analysis_input_fingerprint(profile, legacy, {})
    monkeypatch.setattr(shortlist_selection, "SOURCE_ATTESTED_SCOPE_REVISION", "scope_v1")
    monkeypatch.setattr(evidence, "SOURCE_ATTESTED_SCOPE_REVISION", "scope_v1")
    assert first != shortlist_selection.shortlist_assessment_job_inputs(experimental, "job")
    assert legacy_first == shortlist_selection.shortlist_assessment_job_inputs(legacy, "job")
    assert first_analysis["fingerprint"] != evidence.build_cv_analysis_input_fingerprint(profile, experimental, {})["fingerprint"]
    assert legacy_analysis["fingerprint"] == evidence.build_cv_analysis_input_fingerprint(profile, legacy, {})["fingerprint"]
