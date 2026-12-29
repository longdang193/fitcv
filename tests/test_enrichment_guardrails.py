import json

import pytest

from fitcv import enrich
from fitcv.contracts import build_requirement_occurrences
from fitcv.llm_runtime import LlmAdapterResponse
from fitcv.normalize import deduplicate_near_duplicates, get_enrichment_source_description, normalize_job
from fitcv.runtime_routing import LlmRouting


_ROUTE = LlmRouting(
    provider="openai_compatible", base_url="https://invalid.example/v1",
    wire_api="responses", model="fixture-model", timeout_seconds=2.0,
)


def job_with(description):
    return {
        "source": "linkedin", "job_url": "https://example.test/jobs/one",
        "title": "Data analyst", "company_id": "synthetic-company", "description": description,
    }


@pytest.mark.parametrize(("description", "terms"), [
    ("Ideally: Excel or Power BI", ["Excel", "Power BI"]),
    ("Required skills: Python or R", ["Python", "R"]),
])
def test_optional_or_alternative_source_terms_never_become_independent_gates(description, terms):
    job = job_with(description)
    result = enrich.merge_scraped_and_enriched(job, {"required_skills": terms}, {})
    assert result["required_skills"] == []
    assert result["required_skills_canonical"] == []
    assert result["required_skill_entities"] == []
    assert result["preferred_skills"] == terms
    assert {occ.category for occ in build_requirement_occurrences(result)} <= {"preferred"}


@pytest.mark.parametrize("heading", ["Ideally", "Idealerweise"])
def test_explicit_additive_source_keeps_real_requirements_and_optional_context(heading):
    raw = job_with(f"Required skills:\n- Python\n- SQL\n{heading}:\n- Excel or Power BI")
    normalized = normalize_job(raw)
    result = enrich.merge_scraped_and_enriched(normalized, {}, {})
    assert result["required_skills"] == ["Python", "SQL"]
    assert result["preferred_skills"] == ["Excel", "Power BI"]


@pytest.mark.parametrize("heading", ["Ideally", "Idealerweise"])
def test_optional_heading_scope_is_replaced_by_next_heading(heading):
    raw = job_with(f"{heading}:\n- Python\n- SQL\nRequired skills:\n- SQL\nBenefits:\n- Gym\n- Snacks")
    result = enrich.merge_scraped_and_enriched(normalize_job(raw), {}, {})
    assert result["required_skills"] == ["SQL"]
    assert result["preferred_skills"] == ["Python"]


@pytest.mark.parametrize("heading", ["Our benefits", "Ideally prepared for interviews", "Idealerweise im Homeoffice"])
def test_non_skill_headings_do_not_inherit_optional_scope(heading):
    raw = job_with(f"Required skills:\n- Python\n{heading}:\n- Berlin\n- Hamburg")
    result = enrich.merge_scraped_and_enriched(normalize_job(raw), {}, {})
    assert result["required_skills"] == ["Python"]
    assert result["preferred_skills"] == []


def test_older_cached_optional_heading_is_repaired_on_reuse(monkeypatch, tmp_path):
    job = normalize_job(job_with("Required skills:\n- Python\nIdeally:\n- Excel or Power BI"))
    fingerprint = enrich.build_raw_job_fingerprint(job)["fingerprint"]
    contract = enrich.build_enrich_contract_fingerprint({}, resolved_route=_ROUTE)["fingerprint"]
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "optional-heading.sqlite3"))
    row = enrich.merge_scraped_and_enriched(job, {
        "raw_job_fingerprint": fingerprint,
        "enrich_contract_fingerprint": contract,
    }, {})
    # Simulate the missing preferred facts persisted by the old postprocessor.
    for key in ("preferred_skills", "preferred_skills_canonical", "preferred_skill_entities"):
        row[key] = []
    assert enrich.load_structured_jobs([row], {}) == 1
    restored = enrich.lookup_reusable_structured_jobs(
        [job], {}, raw_job_fingerprints={job["job_url"]: fingerprint}, enrich_contract_fingerprint=contract,
    )[job["job_url"]]
    assert restored["required_skills"] == ["Python"]
    assert restored["preferred_skills"] == ["Excel", "Power BI"]
    assert restored["enrich_reuse_status"] == enrich.REUSED_CACHED_ENRICHMENT_STATUS


@pytest.mark.parametrize("separator", [" \u2022 ", "\n- "])
def test_inline_required_heading_covers_continuation_items_but_not_optional_section(separator):
    raw = job_with(f"Required skills: Python{separator}Java{separator}CI/CD{separator}Ideally: Excel")
    result = enrich.merge_scraped_and_enriched(normalize_job(raw), {}, {})
    assert result["required_skills"] == ["Python", "Java", "CI/CD"]
    assert result["preferred_skills"] == ["Excel"]


@pytest.mark.parametrize("separator", [" / ", "/", " or "])
def test_slash_acronyms_remain_intact_and_explicit_alternatives_stay_nonmandatory(separator):
    raw = job_with(f"Required skills: CI/CD, TCP/IP\nRequired skills: Python{separator}R")
    result = enrich.merge_scraped_and_enriched(
        normalize_job(raw), {"required_skills": ["CI/CD", "Python", "R"]}, {},
    )
    assert result["required_skills"] == ["CI/CD", "TCP/IP"]
    assert result["preferred_skills"] == ["Python", "R"]


def test_prompt_and_saved_clause_offsets_use_source_layout_without_dedupe_drift():
    raw = job_with("Your responsibilities\r\n- Build reports\r\n\r\nMandatory qualifications\r\nClass B driving licence required")
    # The same direct application target establishes that these layout variants
    # are copies, rather than distinct requisitions with matching prose.
    raw["apply_url"] = "https://careers.example.test/jobs/same-posting"
    flat = {**raw, "description": " ".join(raw["description"].split())}
    normalized = normalize_job(raw)
    assert normalized["description"] == flat["description"]
    assert get_enrichment_source_description(normalize_job(normalized)) == raw["description"]
    assert enrich.build_raw_job_fingerprint(normalized) == enrich.build_raw_job_fingerprint(normalize_job(flat))
    assert len(deduplicate_near_duplicates([normalized, {**normalize_job(flat), "job_url": "https://example.test/jobs/two"}])) == 1
    request = enrich.build_enrich_request(normalized, {}, resolved_route=_ROUTE)
    assert raw["description"] in request["request"].prompt
    result = enrich.merge_scraped_and_enriched(normalized, {"qualifications": ["Class B driving licence required"]}, {})
    assert result["description_cleaned"] == raw["description"]
    span = result["mandatory_clauses"][0]["source_spans"][0]
    assert raw["description"][span["start"]:span["end"]] == span["text"]
    assert get_enrichment_source_description({**normalized, "description": "Unrelated altered text"}) == "Unrelated altered text"


@pytest.mark.parametrize(("field", "value"), [
    ("qualifications", ["Class B driving licence required"]),
    ("education", ["Master's degree required"]),
    ("certifications", ["Professional safety license"]),
    ("employment_constraints", ["Must be legally eligible to work in Germany"]),
    ("language_requirements", [{"language": "German", "expected_level": "b2", "requirement_type": "required"}]),
])
def test_successful_mono_fact_enriches_and_reuses_without_retry(monkeypatch, tmp_path, field, value):
    raw = job_with(value[0] if isinstance(value[0], str) else "German language B2 required")
    job = normalize_job(raw)
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fixture.sqlite3"))
    monkeypatch.setattr("fitcv.llm_runtime.resolve_llm_api_key", lambda *_a, **_kw: "fixture")
    attempts = []

    def adapter(request, *_a):
        attempts.append(request)
        return LlmAdapterResponse(adapter="test", runtime_path="test", raw_text=json.dumps({field: value}))

    result = enrich._execute_enrich_runtime(job, {}, adapter=adapter, resolved_route=_ROUTE)
    row = enrich._enrich_result_to_row(job, {}, result)
    assert len(attempts) == 1
    assert row[field]
    assert not enrich._is_semantically_blank_enrichment_row(row)
    fingerprint = enrich.build_raw_job_fingerprint(job)["fingerprint"]
    contract = enrich.build_enrich_contract_fingerprint({}, resolved_route=_ROUTE)["fingerprint"]
    row.update(raw_job_fingerprint=fingerprint, enrich_contract_fingerprint=contract)
    assert enrich.load_structured_jobs([row], {}) == 1
    restored = enrich.lookup_reusable_structured_jobs(
        [job], {}, raw_job_fingerprints={job["job_url"]: fingerprint}, enrich_contract_fingerprint=contract,
    )[job["job_url"]]
    assert restored[field] == row[field]
    assert restored["enrich_reuse_status"] == enrich.REUSED_CACHED_ENRICHMENT_STATUS


def test_malformed_nested_field_elements_do_not_masquerade_as_facts(monkeypatch):
    job = job_with("Join us.")
    monkeypatch.setattr("fitcv.llm_runtime.resolve_llm_api_key", lambda *_a, **_kw: "fixture")

    def adapter(*_a):
        return LlmAdapterResponse(
            adapter="test", runtime_path="test",
            raw_text=json.dumps({
                "qualifications": [{"value": "malformed"}], "education": [[True]],
                "certifications": [False], "employment_constraints": [0],
                "language_requirements": [{}],
            }),
        )

    result = enrich._execute_enrich_runtime(job, {}, adapter=adapter, resolved_route=_ROUTE)
    with pytest.raises(enrich.EnrichRuntimeError) as error:
        enrich._enrich_result_to_row(job, {}, result)
    assert error.value.failure.code == "blank_enrichment"


def test_reuse_distinguishes_heading_layout_without_changing_raw_identity(monkeypatch, tmp_path):
    raw = job_with("Requirements:\nClass B driving licence required")
    job = normalize_job(raw)
    flat = normalize_job({**raw, "description": " ".join(raw["description"].split())})
    equivalent = normalize_job({**raw, "description": raw["description"].replace("\n", "\r\n")})
    fingerprint = enrich.build_raw_job_fingerprint(job)["fingerprint"]
    assert fingerprint == enrich.build_raw_job_fingerprint(flat)["fingerprint"]
    contract = enrich.build_enrich_contract_fingerprint({}, resolved_route=_ROUTE)["fingerprint"]
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "layout.sqlite3"))
    row = enrich.merge_scraped_and_enriched(job, {
        "qualifications": ["Class B driving licence required"],
        "raw_job_fingerprint": fingerprint,
        "enrich_contract_fingerprint": contract,
    }, {})
    assert enrich.load_structured_jobs([row], {}) == 1

    def load(incoming):
        return enrich.lookup_reusable_structured_jobs(
            [incoming], {}, raw_job_fingerprints={job["job_url"]: fingerprint},
            enrich_contract_fingerprint=contract,
        )

    assert load(equivalent)
    assert load(flat) == {}


def test_mixed_malformed_optional_list_and_valid_work_condition_is_still_usable(monkeypatch):
    job = job_with("Must be legally eligible to work in Germany.")
    monkeypatch.setattr("fitcv.llm_runtime.resolve_llm_api_key", lambda *_a, **_kw: "fixture")

    def adapter(*_a):
        return LlmAdapterResponse(
            adapter="test", runtime_path="test",
            raw_text=json.dumps({
                "required_skills": [{"name": "not a scalar requirement"}],
                "employment_constraints": ["Must be legally eligible to work in Germany"],
            }),
        )

    result = enrich._execute_enrich_runtime(job, {}, adapter=adapter, resolved_route=_ROUTE)
    row = enrich._enrich_result_to_row(job, {}, result)
    assert row["employment_constraints"]
    assert row["required_skills"] == []
    assert row["enrichment_diagnostics"] == ["coercion_warning:required_skills:invalid_array_items"]
