"""Offline regressions for the December 28 production enrichment audit."""

import json

from fitcv.enrich import (
    _apply_structured_normalization,
    build_raw_job_fingerprint,
    merge_scraped_and_enriched,
    parse_extraction_response,
)
from fitcv.language_requirements import canonical_language_name, qualitative_language_level
from fitcv.normalize import get_enrichment_source_description, normalize_job


def _clause(identifier, value, quote, **kwargs):
    return {"occurrence_id": identifier, "value": value, "source_text": quote, **kwargs}


def test_html_restores_only_verified_layout_and_span_boundaries():
    raw = {
        "id": "1", "jobUrl": "https://de.linkedin.com/jobs/view/1", "title": "Data Analytics Intern",
        "description": "Dein ProfilKenntnisse in KPI-Definition und Performance-MessungVerständnis für Geschäftsprozesse",
        "descriptionHtml": "<h2>Dein Profil</h2><ul><li>Kenntnisse in <b>KPI</b>-Definition und Performance-Messung</li><li>Verständnis für Geschäftsprozesse</li></ul>",
        "companyName": "Enpal", "location": "Berlin, Germany",
    }
    normalized = normalize_job(raw)
    source = get_enrichment_source_description(normalized)
    assert source == "Dein Profil\nKenntnisse in KPI-Definition und Performance-Messung\nVerständnis für Geschäftsprozesse"
    quote = "Kenntnisse in KPI-Definition und Performance-Messung"
    merged = merge_scraped_and_enriched(normalized, {"mandatory_clauses": [_clause("kpi", quote, quote)]})
    clause = merged["mandatory_clauses"][0]
    assert clause["source_grounding"] == "verified"
    span = clause["source_spans"][0]
    assert merged["description_cleaned"][span["start"]:span["end"]] == quote
    assert build_raw_job_fingerprint(normalized)["fingerprint"] != build_raw_job_fingerprint({**normalized, "descriptionHtml": ""})["fingerprint"]
    changed = {**normalized, "descriptionHtml": "<li>Python</li>"}
    assert get_enrichment_source_description(changed) == normalized["description"]


def test_html_never_adds_hidden_or_changed_content():
    raw = {"description": "OneTwo", "descriptionHtml": "<p>One</p><script>hidden</script><li>Two</li>"}
    assert get_enrichment_source_description(raw) == "One\nTwo"
    assert get_enrichment_source_description({**raw, "descriptionHtml": "<p>One</p><li>Unrelated</li>"}) == "OneTwo"


def test_german_compound_bzw_and_duplicate_flat_fallback():
    source = "Laufendes Studium in Wirtschaft bzw. großes Interesse an Datenanalyse"
    clauses = [
        _clause("choice", "Study or interest", source, compound_operator="OR", child_occurrence_ids=["study", "interest"]),
        _clause("study", "Study in business", "Laufendes Studium in Wirtschaft", clause_type="education"),
        _clause("interest", "Interest in analytics", "großes Interesse an Datenanalyse", clause_type="qualification"),
    ]
    out = merge_scraped_and_enriched({"description": source}, {"mandatory_clauses": clauses, "education": [source]})
    assert len(out["mandatory_clauses"]) == 3
    assert all(c["source_grounding"] == "verified" for c in out["mandatory_clauses"])


def test_nested_group_repair_does_not_invent_alternatives():
    source = "Laufendes Studium in Wirtschaft, Data Science oder vergleichbar oder hast ein starkes Interesse."
    education = "Laufendes Studium in Wirtschaft, Data Science oder vergleichbar"
    clauses = [
        _clause("choice", "Study or interest", source, compound_operator="OR", child_occurrence_ids=["study", "interest"]),
        _clause("study", education, education, compound_operator="OR", child_occurrence_ids=["business", "data", "similar"]),
        _clause("business", "Business", "Wirtschaft"),
        _clause("data", "Data Science", "Data Science"),
        _clause("similar", "Comparable field", "oder vergleichbar"),
        _clause("interest", "Interest", "ein starkes Interesse"),
    ]
    out = merge_scraped_and_enriched({"description": source}, {"mandatory_clauses": clauses})
    assert all(c["source_grounding"] == "verified" for c in out["mandatory_clauses"])
    bad = merge_scraped_and_enriched({"description": source}, {"mandatory_clauses": [
        {**clauses[0], "compound_operator": "AND"}, *clauses[1:]],
    })
    assert all(c["source_grounding"] == "unverified" for c in bad["mandatory_clauses"])


def test_language_aliases_qualitative_level_and_shared_optional_alternatives():
    optional = "Spanisch- und/oder Deutschkenntnisse von Vorteil"
    data = {
        "language_requirements": [
            {"language": "Englisch", "expected_level": "C1", "requirement_type": "required", "evidence": [{"source_field": "description", "text": "Englisch fließend in Wort und Schrift"}]},
            {"language": "Deutsch", "expected_level": "unspecified", "requirement_type": "preferred", "evidence": [{"source_field": "description", "text": optional}]},
            {"language": "Spanisch", "expected_level": "unspecified", "requirement_type": "preferred", "evidence": [{"source_field": "description", "text": optional}]},
        ],
        "preferred_skills": ["Deutsch", "English Kenntnisse in Wort", "Schrift", "Python"],
    }
    for result in (_apply_structured_normalization(data, {}), parse_extraction_response(json.dumps(data), {})["parsed"]):
        language = {item["language"]: item for item in result["language_requirements"]}
        assert language["English"]["expected_level"] == "unspecified"
        assert language["English"]["qualitative_level"] == "fluent"
        assert language["German"]["alternative_group_id"] == language["Spanish"]["alternative_group_id"]
        assert language["German"]["requirement_type"] == "preferred"
        assert result["preferred_skills"] == ["Python"]
        assert canonical_language_name("Deutsch") == "German"
        assert qualitative_language_level("Sehr gute Deutsch- und Englischkenntnisse in Wort und Schrift", "English") == "very_good"
        assert qualitative_language_level("Sehr gute Deutschkenntnisse sowie gute Englischkenntnisse", "English") == "good"
        assert qualitative_language_level("German is a strong advantage", "German") == "unspecified"


def test_skill_scope_preserves_required_or_and_removes_duplicate_optional_metadata():
    description = "Confident in Excel or Google Sheets; Jira, Confluence, Python or SQL skills are advantageous. Work experience: Students."
    row = merge_scraped_and_enriched({"description": description}, {
        "required_skills": ["Confident in Excel or Google Sheets"],
        "required_skill_entities": [{"raw_text": "Excel", "canonical": "microsoft excel"}, {"raw_text": "Google Sheets", "canonical": "google sheets"}],
        "preferred_skills": ["Jira", "Confluence", "Python", "SQL", "Confident in Excel", "Google Sheets", "SQL skills are advantageous", "Students"],
    })
    assert row["required_skills"] == ["Confident in Excel or Google Sheets"]
    assert row["preferred_skills"] == ["Jira", "Confluence", "Python", "SQL"]


def test_optional_experience_examples_are_one_preference():
    desc = "Deine Erfahrung: Du hast idealerweise bereits erste praktische Erfahrung in einem dynamischen Umfeld gesammelt (z. B. Managementberatung, Investment Banking, Venture Capital oder Top-Tier-Startup)."
    result = merge_scraped_and_enriched({"description": desc}, {"preferred_skills": ["Managementberatung", "Investment Banking", "Venture Capital", "Top-Tier-Startup"]})
    assert len(result["preferred_skills"]) == 1
    assert "dynamischen Umfeld" in result["preferred_skills"][0]
    assert "Venture Capital" in result["preferred_skills"][0]


def test_school_marks_are_not_language_proficiency():
    model = {"language_requirements": [
        {"language": "English", "expected_level": "unspecified", "requirement_type": "required", "evidence": [{"source_field": "description", "text": "gute schulische Leistungen in Mathematik, Physik und Englisch"}]},
    ]}
    result = _apply_structured_normalization(model, {})
    assert result["language_requirements"] == []



def test_source_company_attribution_persists_in_local_run_payload() -> None:
    from fitcv.enrich import _map_to_run_structured_jobs_row

    proof = {"source": "direct_employer_host_own_source_quote_and_named_provider", "source_quote": "At IONOS", "apply_hostname": "jobs.ionos.de", "donor_job_url": "https://example.test/verified"}
    mapped = _map_to_run_structured_jobs_row({"job_url": "https://example.test/record", "company_name": "IONOS", "company_name_attribution": proof}, "run")
    assert mapped["company_name"] == "IONOS" and mapped["company_name_attribution"] == proof
    assert mapped["company_name_attribution"] is not proof
    assert "company_name_attribution" not in _map_to_run_structured_jobs_row({"job_url": "https://example.test/other", "company_name": ""}, "run")
