"""Regressions for the source-backed Dec 29 enrichment reaudit."""

import hashlib

from fitcv.enrich import merge_scraped_and_enriched, _map_to_run_structured_jobs_row


def clause(value, quote, occurrence_id="one", **kwargs):
    return {"value": value, "source_text": quote, "occurrence_id": occurrence_id, **kwargs}


def test_entity_atom_and_approved_policy_share_canonical_projection():
    source = "Proficiency in Excel and SQL."
    result = merge_scraped_and_enriched({"description": source}, {
        "required_skills": ["Proficiency in Excel and SQL"],
        "required_skill_entities": [
            {"raw_text": "Excel", "canonical": "other stale proposal", "confidence": .97},
            {"raw_text": "SQL", "canonical": "sql", "confidence": .98},
            {"raw_text": "Rust", "canonical": "rust", "confidence": .99},
        ],
    }, {"skill_synonyms": {"excel": "microsoft excel"}})
    assert result["required_skills"] == ["Proficiency in Excel and SQL"]
    assert result["required_skills_canonical"] == ["microsoft excel", "sql"]
    assert {e["canonical"] for e in result["required_skill_entities"]} == {"microsoft excel", "sql"}
    assert all(e["raw_text"] != "Rust" for e in result["required_skill_entities"])
    assert result["semantic_snapshot"]["fields"]["required_skills"] == [
        {"raw_value": "excel", "canonical_value": "microsoft excel"},
        {"raw_value": "sql", "canonical_value": "sql"},
    ]


def test_typed_verified_value_and_generated_punctuation_duplicate():
    source = "Currently enrolled university student"
    fallback = source + "."
    result = merge_scraped_and_enriched({"description": source}, {
        "qualifications": [fallback],
        "mandatory_clauses": [
            clause(source, source, clause_type="qualification"),
            {"clause_id": hashlib.sha256(f"mandatory\0{fallback}".encode()).hexdigest()[:16],
             "value": fallback, "source_text": fallback, "clause_type": "mandatory"},
        ],
    })
    assert len(result["mandatory_clauses"]) == 1
    assert result["mandatory_clauses"][0]["source_grounding"] == "verified"


def test_punctuation_duplicate_keeps_distinct_explicit_occurrences():
    source = "Required: B2. Required: B2."
    clauses = [clause("B2", "B2", "first"), clause("B2.", "B2.", "second")]
    result = merge_scraped_and_enriched({"description": source}, {"mandatory_clauses": clauses})
    assert len(result["mandatory_clauses"]) == 2


def test_modality_repair_preserves_positive_or_graph_and_negation():
    source = (
        "Experience in SQL or Power BI.\n"
        "Erste Erfahrungen im Projektmanagement sind von Vorteil\n"
        "Arbeitszeit: idealerweise ca. 16–20 Stunden pro Woche, flexibel\n"
        "Du benötigst keine Programmierkenntnisse."
    )
    result = merge_scraped_and_enriched({"description": source}, {
        "preferred_skills": ["SQL", "Power BI"],
        "employment_constraints": ["Arbeitszeit: idealerweise ca. 16–20 Stunden pro Woche, flexibel"],
        "qualifications": ["Programming knowledge is not required."],
        "mandatory_clauses": [
            clause("Experience in SQL or Power BI", "Experience in SQL or Power BI", "or", clause_type="required_skill", compound_operator="OR", child_occurrence_ids=["sql", "bi"]),
            clause("SQL", "SQL", "sql", clause_type="required_skill"),
            clause("Power BI", "Power BI", "bi", clause_type="required_skill"),
            clause("Erste Erfahrungen im Projektmanagement sind von Vorteil", "Erste Erfahrungen im Projektmanagement sind von Vorteil", "optional"),
            clause("Arbeitszeit: idealerweise ca. 16–20 Stunden pro Woche, flexibel", "Arbeitszeit: idealerweise ca. 16–20 Stunden pro Woche, flexibel", "hours", clause_type="employment_constraint"),
            clause("Programming knowledge is not required.", "Du benötigst keine Programmierkenntnisse.", "negative", clause_type="qualification"),
        ],
    })
    by_id = {c["occurrence_id"]: c for c in result["mandatory_clauses"] if c.get("occurrence_id")}
    assert all(by_id[k]["required"] for k in ("or", "sql", "bi"))
    for key in ("optional", "hours", "negative"):
        assert by_id[key]["source_grounding"] == "verified"
        assert not by_id[key]["required"]
    assert result["preferred_skills"] == []
    assert result["qualifications"] == []
    assert result["employment_constraints"] == []


def test_shared_inflected_language_strength_and_exact_quote_recovery():
    desc = "Mit sehr guten Deutsch- und guten Englischkenntnissen in Wort und Schrift kommunizieren Sie sicher im Team."
    result = merge_scraped_and_enriched({"description": desc}, {"language_requirements": [
        {"language": "German", "requirement_type": "required", "expected_level": "unspecified", "evidence": [{"source_field": "description", "text": "sehr guten Deutschkenntnissen in Wort und Schrift"}]},
        {"language": "English", "requirement_type": "required", "expected_level": "unspecified", "evidence": [{"source_field": "description", "text": "guten Englischkenntnissen in Wort und Schrift"}]},
    ]})
    by_lang = {r["language"]: r for r in result["language_requirements"]}
    assert by_lang["German"]["qualitative_level"] == "very_good"
    assert by_lang["English"]["qualitative_level"] == "good"
    assert all(e["text"] in desc for r in by_lang.values() for e in r["evidence"])


def test_unverified_language_quote_cannot_invent_level():
    result = merge_scraped_and_enriched({"description": "Our team is located in Berlin."}, {
        "language_requirements": [{"language": "German", "requirement_type": "required", "expected_level": "c2", "evidence": [{"source_field": "description", "text": "German C2 required"}]}],
    })
    requirement = result["language_requirements"][0]
    assert requirement["extraction_status"] == "partial"
    assert requirement["expected_level"] == "unspecified"
    assert requirement["evidence"] == []


def test_coverage_warning_and_metadata_removal_are_nonblocking_and_persisted():
    row = merge_scraped_and_enriched({"description": "Dein Profil\nLaufendes Studium im Bereich Wirtschaft."}, {
        "preferred_skills": ["Your Skills", "Deine Skills", "Skills"],
    })
    assert row["preferred_skills"] == []
    assert row["mandatory_clauses"] == []
    assert row["enrichment_diagnostics"] == ["coverage_warning:requirement_section_without_mandatory_clauses"]
    assert _map_to_run_structured_jobs_row(row, "run")["enrichment_diagnostics"] == row["enrichment_diagnostics"]


def test_contract_change_invalidates_normalized_enrichment_cache(monkeypatch, tmp_path):
    from fitcv import enrich
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    config = {"ai_score_model": "test-model", "skill_synonyms": {"excel": "microsoft excel"}}
    job = {"job_url": "https://example.test/dec29", "title": "Data Analyst", "description": "Proficiency in Excel."}
    new_contract = enrich.build_enrich_contract_fingerprint(config)
    assert new_contract["payload"]["skill_postprocessing_version"] == "canonical_skill_entities_v8"
    with monkeypatch.context() as legacy:
        legacy.setattr(enrich, "ENRICH_CONTRACT_VERSION", "enrich_contract_v4")
        legacy.setattr(enrich, "ENRICH_SKILL_POSTPROCESSING_VERSION", "canonical_skill_entities_v7")
        old_contract = enrich.build_enrich_contract_fingerprint(config)
    assert old_contract["fingerprint"] != new_contract["fingerprint"]
    raw_fingerprint = enrich.build_raw_job_fingerprint(job)["fingerprint"]
    row = {**enrich.merge_scraped_and_enriched(job, {
        "required_skills": ["Proficiency in Excel"],
        "required_skill_entities": [{"raw_text": "Excel", "canonical": "microsoft excel", "confidence": .98}],
    }, config), "raw_job_fingerprint": raw_fingerprint}
    def lookup(contract):
        return enrich.lookup_reusable_structured_jobs([job], config, raw_job_fingerprints={job["job_url"]: raw_fingerprint}, enrich_contract_fingerprint=contract["fingerprint"])
    assert enrich.load_structured_jobs([{**row, "enrich_contract_fingerprint": old_contract["fingerprint"]}], config) == 1
    assert lookup(new_contract) == {}
    assert enrich.load_structured_jobs([{**row, "enrich_contract_fingerprint": new_contract["fingerprint"]}], config) == 1
    assert lookup(new_contract)[job["job_url"]]["required_skills_canonical"] == ["microsoft excel"]


def test_punctuation_duplicate_does_not_remove_verified_fallback_for_unverified_typed_clause():
    source = "Current university student."
    value = "Current university student"
    result = merge_scraped_and_enriched({"description": source}, {
        "qualifications": [source],
        "mandatory_clauses": [clause(value, "Nonexistent source quote", clause_type="education")],
    })
    assert len(result["mandatory_clauses"]) == 2
    assert any(c["source_grounding"] == "verified" and c["value"] == source for c in result["mandatory_clauses"])
