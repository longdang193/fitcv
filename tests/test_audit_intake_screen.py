"""Regression tests for the actual December 28 intake/screening audit findings."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from fitcv.normalize import normalize_batch_with_exclusions
from fitcv.pipeline_stage_runner import execute_enrich_stage, execute_rule_filter_stage
from fitcv.rule_filter import (
    apply_pre_enrichment_global_filters,
    apply_rule_filters,
    is_explicit_early_career_role,
    resolve_global_prefilter_settings,
)
from fitcv.screening_prerequisites import assess_objective_prerequisites
from fitcv.verified_posting_identity import posting_target


def _job(title="Data analysis internship", **overrides):
    return {"job_url": "https://example.test/jobs/a", "title": title, "seniority": "entry", "location_type": "onsite", "job_family": "analytics", **overrides}


def _profile(**overrides):
    return {
        "preferences": {"seniority_target": "junior"},
        "education": [
            {"degree": "Master of Science", "field": "Business Analytics", "start": "2024-10", "end": "Present"},
            {"degree": "Bachelor's Degree", "field": "International Business", "start": "2015-09", "end": "2019-09"},
        ],
        "experiences": [
            {"company": "A", "role": "Analyst", "start": "2019-06", "end": "2021-06"},
            {"company": "B", "role": "Analyst", "start": "2021-09", "end": "2023-09"},
        ],
        **overrides,
    }


def _clause(quote, *, required=True, verified=True, kind="qualification", **extra):
    return {"required": required, "clause_type": kind, "source_grounding": "verified" if verified else "unverified", "source_spans": [{"source_field": "description", "text": quote}], **extra}


def _screen(job, profile=None):
    profile = _profile() if profile is None else profile
    return apply_rule_filters([job], profile.get("preferences", {}), candidate_profile=profile)


def _source_job(title, quote, **clause_overrides):
    return _job(title, description_cleaned=quote, mandatory_clauses=[_clause(quote, **clause_overrides)])


def _paired_jobs():
    return [
        {"source": "linkedin", "sourceJobId": "4504788398", "run_job_id": "r1", "job_url": "https://de.linkedin.com/jobs/view/ai-internship-4504788398", "title": "Praktikant KI", "description": "Build models. Learn tools.", "location": "Neu-Isenburg, Hesse, Germany", "company_name": "Acme", "contract_type": "Full-time"},
        {"source": "workingstudentjobs", "sourceJobId": "local-id", "run_job_id": "r2", "job_url": "https://www.workingstudentjobs.de/jobs/acme-123", "apply_url": "https://www.linkedin.com/jobs/view/4504788398?trk=mirror", "title": "Praktikant KI", "description": "• Build models. • Learn tools.", "location": "Neu-Isenburg, Hessen, DE", "company_name": "Acme", "contract_type": "Internship", "published_at": "2026-12-28"},
    ]


def test_frozen_flat_global_settings_override_nested_and_reject_before_enrichment():
    older = (datetime.now(timezone.utc) - timedelta(days=40)).date().isoformat()
    jobs = [_job(job_url="stale", published_at=older), _job(job_url="active", applications_count_int=300), _job(job_url="unknown")]
    config = {"global_job_filters": {"max_age_days": 90, "applications_count_max": 500}, "global_job_filters.max_age_days": 30, "global_job_filters.applications_count_max": 200}
    resolved = resolve_global_prefilter_settings(config)
    assert resolved == {"global_job_filters.max_age_days": 30, "global_job_filters.applications_count_max": 200}
    direct = apply_pre_enrichment_global_filters(jobs, config)
    assert direct["passed"] == ["unknown"]
    assert {row["job_url"]: row["reasons"] for row in direct["rejected"]} == {"stale": ["job_too_stale"], "active": ["applications_count_exceeded"]}
    assert apply_pre_enrichment_global_filters(jobs, {"pipeline": {"anything": True}})["passed"] == ["stale", "active", "unknown"]
    called = []
    state = {"normalized": jobs, "raw_jobs": jobs}
    def fake_enrich(normalized, *_args, **_kwargs):
        called.extend(normalized)
        return normalized, []
    execute_enrich_stage(run_id="synthetic", state=state, config=config, reporter=None, pipeline_store=SimpleNamespace(load_run_structured_jobs=lambda *_: None), cancellation_check=None, cancellation_error_cls=RuntimeError, enrich_jobs_with_reuse=fake_enrich, apply_pre_enrichment_global_filters=apply_pre_enrichment_global_filters, fresh_enrichment_status="fresh", reused_cached_enrichment_status="cached")
    assert [row["job_url"] for row in called] == ["unknown"]
    assert state["pre_filter_rejected_jobs"] == direct["rejected"]


@pytest.mark.parametrize("title", ["Oberarzt (m/w/d) Intern im Zentrum", "Zweiwegebaggerfahrer (m/w/d) – intern", "IT-Projektleiter - intern"])
def test_german_internal_title_is_not_english_internship(title):
    job = _job(title, seniority="senior", experience_level="Internship")
    assert not is_explicit_early_career_role(job)
    assert _screen(job)["rejected"][0]["reasons"] == ["seniority_mismatch"]


@pytest.mark.parametrize("title", ["Intern Data Analyst", "AI Intern (m/f/d)", "Data Science Intern", "Werkstudent:in Datenanalyse", "Praktikant*in im Einkauf", "Graduate Sales Associate"])
def test_explicit_early_career_title_remains_protected(title):
    assert is_explicit_early_career_role(_job(title))
    assert _screen(_job(title, seniority="senior"))["passed"]


def test_exact_linkedin_target_cross_provider_keeps_one_and_preserves_input_lineage():
    jobs = _paired_jobs()
    kept, excluded = normalize_batch_with_exclusions(jobs)
    assert [row["run_job_id"] for row in kept] == ["r2"]
    assert len(excluded) == 1 and excluded[0]["input_index"] == 0
    assert excluded[0]["duplicate_of_run_job_id"] == "r2"
    assert excluded[0]["dedupe_match_kind"] == "verified_cross_provider_target"
    assert excluded[0]["dedupe_matching_target"] == "linkedin:job:4504788398"
    assert jobs[0]["description"] == "Build models. Learn tools."


def test_same_employer_requisition_locale_variants_merge_but_distinct_ids_do_not():
    jobs = _paired_jobs()
    jobs[0].update(job_url="https://source.example.test/jobs/1", apply_url="https://careers.allianz.com/de/de/job/112513/Working-Student-Real-Assets", location="Munich, Germany")
    jobs[1].update(job_url="https://mirror.example.test/jobs/2", apply_url="https://careers.allianz.com/global/en/job/112513", location="München, Deutschland")
    assert posting_target(jobs[0]["apply_url"]) == posting_target(jobs[1]["apply_url"])
    assert len(normalize_batch_with_exclusions(jobs)[0]) == 1
    jobs[1]["apply_url"] = "https://careers.allianz.com/global/en/job/112514"
    assert len(normalize_batch_with_exclusions(jobs)[0]) == 2


@pytest.mark.parametrize("field,value", [("location", "Berlin, DE"), ("location", "Neu-Isenburg, United States"), ("company_name", "Other Employer"), ("description", "Build models and sell products."), ("source", "linkedin")])
def test_posting_identity_preserves_material_variations(field, value):
    jobs = _paired_jobs()
    jobs[1][field] = value
    assert len(normalize_batch_with_exclusions(jobs)[0]) == 2


def test_generic_careers_home_is_not_a_requisition_identifier():
    jobs = _paired_jobs()
    for i, job in enumerate(jobs):
        job.update(job_url=f"https://site{i}.example.test/jobs/{i}", apply_url="https://acme.example.test/careers", description="Same generic posting", location="Berlin, DE")
    assert posting_target(jobs[0]["apply_url"]) is None
    assert len(normalize_batch_with_exclusions(jobs)[0]) == 2


def test_safe_employer_attribution_requires_source_name_official_host_and_named_donor():
    jobs = [
        {"source_provider": "workingstudentjobs", "source_job_id": "a", "job_url": "https://wsj.example.test/jobs/a", "title": "Working Student Domain Operations", "description": "At IONOS, build web solutions.", "location": "Karlsruhe, DE", "company_name": "IONOS", "company_id": "provider-ionos"},
        {"source_provider": "indeed", "source_job_id": "b", "job_url": "https://de.indeed.com/viewjob?jk=b", "title": "Working Student Domain Operations", "description": "At IONOS, grow Europe’s cloud team.", "location": "Karlsruhe, Deutschland", "company_name": "", "apply_url": "https://jobs.ionos.de/career/all-jobs/detailed-view/5089407101"},
    ]
    kept, excluded = normalize_batch_with_exclusions(jobs)
    assert not excluded and len(kept) == 2
    mirror = kept[1]
    assert mirror["company_name"] == "IONOS"
    assert mirror["company_name_attribution"]["source_quote"] == "At IONOS"
    assert mirror.get("company_id") != "provider-ionos"
    assert not jobs[1]["company_name"]
    jobs[1]["description"] = "The leading generic tech firm."
    assert not normalize_batch_with_exclusions(jobs)[0][1].get("company_name")


def test_source_verified_current_phd_stage_conflict_and_unknown_review():
    quote = "a PhD student in Economics or a related field"
    job = _source_job("PhD Economics Internship", quote, kind="education")
    result = _screen(job)
    assert result["rejected"][0]["reasons"] == ["objective_credential_conflict"]
    detail = result["rejected"][0]["marks"][0]["details"]
    assert detail["requirement"] == "current_doctorate_enrolment"
    assert detail["source_quote"] == quote
    unknown = _screen(job, _profile(education=[]))
    assert unknown["passed_records"][0]["marks"][0]["code"] == "objective_credential_review"
    possible = _profile(education=[*_profile()["education"], {"degree":"PhD", "field":"Economics"}])
    assert _screen(job, possible)["passed"]


def test_source_alternatives_and_preferred_or_unverified_requirement_do_not_hard_gate():
    quote = "a PhD student or a master's student"
    job = _source_job("Research Internship", quote, kind="education", compound_operator="OR")
    assert _screen(job)["passed"]
    quote = "a PhD student in Economics"
    unverified = _source_job("Research Internship", quote, kind="education", verified=False)
    assert _screen(unverified)["passed_records"][0]["marks"][0]["code"] == "objective_credential_review"
    for description in ("Only a Bachelor's student wanted.", "Ideally: " + quote, quote + " is not required"):
        bad = {**unverified, "description_cleaned": description, "mandatory_clauses": [_clause(quote, kind="education")]}
        assert _screen(bad)["passed_records"][0]["marks"] == []


def test_pharmacy_credential_absence_is_review_and_general_related_degree_is_not_gate():
    q = "Abgeschlossenes 2. Staatsexamen der Fachrichtung Pharmazie"
    job = _source_job("Pharmaziepraktikant", q, kind="education")
    assert _screen(job)["passed_records"][0]["marks"][0]["details"]["requirement"] == "pharmacy_second_state_exam"
    q = "Degree in business, analytics or related discipline"
    assert _screen(_source_job("Business Analyst", q, kind="education"))["passed_records"][0]["marks"] == []


def test_mandatory_internship_and_work_authorization_unconfirmed_review_not_reject():
    quote = "A mandatory internship prescribed by your university's study or examination regulations."
    job = _source_job("Mandatory internship", quote, kind="employment_constraint")
    assert _screen(job)["passed_records"][0]["marks"][0]["details"]["requirement"] == "mandatory_internship"
    quote = "A work permit for Germany."
    job = _source_job("Build your own Internship", quote, kind="employment_constraint")
    assert _screen(job)["passed_records"][0]["marks"][0]["details"]["requirement"] == "work_authorization"
    assert _screen(job, _profile(preferences={"seniority_target": "junior", "work_authorized": True}))["passed_records"][0]["marks"] == []


def test_school_pupil_role_with_source_anchored_condition_excludes_current_university_student():
    q = "In deiner Schulzeit musst du ein 2-3 wöchiges Praktikum absolvieren oder du möchtest die Schulferien für ein Praktikum nutzen."
    job = _source_job("Schülerpraktikum in der IT", q, kind="education", compound_operator="OR")
    assert _screen(job)["rejected"][0]["marks"][0]["details"]["requirement"] == "current_school_enrolment"


def test_total_professional_cap_uses_nonoverlap_and_does_not_count_scoped_cap_as_total():
    q = "Less than two years of professional experience"
    job = _source_job("Trainee – Commercial graduate", q)
    result = _screen(job)
    assert result["rejected"][0]["marks"][0]["details"]["requirement"] == "maximum_total_professional_experience"
    overlapping = _profile(experiences=[{"company": "A", "role": "Analyst", "start": "2020-01", "end": "2021-06"}, {"company": "B", "role": "Analyst", "start": "2020-03", "end": "2021-06"}])
    assert _screen(job, overlapping)["passed"]
    unknown = _screen(job, _profile(experiences=[]))
    assert unknown["passed_records"][0]["marks"][0]["code"] == "objective_credential_review"
    q = "Up to three years of work experience in a startup, consulting, venture capital, or similar field"
    assert _screen(_source_job("Associate Strategy", q))["passed_records"][0]["marks"][0]["details"]["requirement"] == "maximum_scoped_professional_experience"


def test_german_language_clause_not_reclassified_as_objective_credential():
    quote = "Fließende Deutschkenntnisse auf C1-Niveau erforderlich"
    job = _source_job("Data Analyst", quote)
    assert assess_objective_prerequisites(job, _profile(languages=[{"name": "German", "level": "B1"}])) == []
    assert _screen(job)["passed"]


def test_screening_entry_receives_run_profile_and_preserves_conflict_and_review_records():
    rejected = _source_job("PhD Economics Internship", "a PhD student in Economics or a related field", kind="education")
    uncertain = _source_job("Research Internship", "A mandatory internship prescribed by your university's study or examination regulations", kind="employment_constraint")
    uncertain["job_url"] = "https://example.test/jobs/b"
    state = {"pre_filter_rejected_jobs": [], "enriched": [rejected, uncertain]}
    records = []
    profile = _profile()
    execute_rule_filter_stage(run_id="synthetic", state=state, config={"runtime_inputs": {"candidate_profile_json": "fixture"}}, reporter=None, pipeline_store=SimpleNamespace(load_candidate_profile=lambda *_: None, store_filter_results=lambda result, *_: records.append(result)), load_profile_json_text=lambda _: profile, load_profile_yaml=lambda _: profile, flatten_skills=lambda _: [], apply_rule_filters=apply_rule_filters)
    assert records[0]["rejected"][0]["reasons"] == ["objective_credential_conflict"]
    assert state["passed_jobs"][0]["marks"][0]["code"] == "objective_credential_review"
    assert [row["job_url"] for row in state["recall_safe_evaluation_pool"]] == [uncertain["job_url"]]


def test_production_pipeline_stops_after_real_prefilter_and_objective_screen(monkeypatch, tmp_path):
    """Use production run_pipeline, with only external enrichment/persistence mocked."""
    import json
    from fitcv import pipeline

    present = datetime.now(timezone.utc).date().isoformat()
    stale = (datetime.now(timezone.utc) - timedelta(days=40)).date().isoformat()
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps([
        {"source": "linkedin", "sourceJobId": "123", "jobUrl": "https://example.test/jobs/a", "title": "Old posting", "publishedAt": stale, "description": "Old posting."},
        {"source": "linkedin", "sourceJobId": "124", "jobUrl": "https://example.test/jobs/b", "title": "PhD Economics Internship", "publishedAt": present, "description": "a PhD student in Economics or a related field"},
        {"source": "linkedin", "sourceJobId": "125", "jobUrl": "https://example.test/jobs/c", "title": "Data Analyst", "publishedAt": present, "description": "Analyze data."},
    ]), encoding="utf-8")
    seen = []
    def fake_enrich(jobs, _config, **_kwargs):
        seen.extend(job["job_url"] for job in jobs)
        enriched = []
        for job in jobs:
            row = {**job, "seniority": "entry", "location_type": "onsite", "job_family": "analytics", "description_cleaned": job["description"], "mandatory_clauses": []}
            if row["title"].startswith("PhD"):
                row["mandatory_clauses"] = [_clause(row["description"], kind="education")]
            enriched.append(row)
        return enriched, []
    for name in ("load_raw_jobs", "load_candidate_profile", "load_structured_jobs", "load_run_structured_jobs"):
        monkeypatch.setattr(pipeline, name, lambda *_args, **_kwargs: None)
    results = []
    monkeypatch.setattr(pipeline, "store_filter_results", lambda result, *_args, **_kwargs: results.append(result))
    monkeypatch.setattr(pipeline, "_enrich_jobs_with_reuse", fake_enrich)
    monkeypatch.setattr(pipeline, "load_profile_json_text", lambda _: _profile())
    monkeypatch.setattr(pipeline, "flatten_skills", lambda _: [])
    summary = pipeline.run_pipeline(str(path), config={"global_job_filters.max_age_days": 30, "runtime_inputs": {"candidate_profile_json": "fixture"}, "pipeline": {"vector_search_top_n": 1, "final_top_n": 1}}, run_id="offline-fixture", run_job_ids=["r1", "r2", "r3"], stop_after_stage="rule_filter")
    assert summary["last_completed_stage"] == "rule_filter"
    assert seen == ["https://example.test/jobs/b", "https://example.test/jobs/c"]
    assert results[0]["passed"] == ["https://example.test/jobs/c"]
    assert {row["job_url"]: row["reasons"] for row in results[0]["rejected"]} == {
        "https://example.test/jobs/a": ["job_too_stale"],
        "https://example.test/jobs/b": ["objective_credential_conflict"],
    }


def test_dated_duplicate_does_not_lose_freshness_to_undated_named_mirror():
    jobs = _paired_jobs()
    jobs[1].update(company_name="", published_at="2023-04-13")
    kept, excluded = normalize_batch_with_exclusions(jobs)
    assert len(kept) == len(excluded) == 1
    assert kept[0]["run_job_id"] == "r2"
    assert kept[0]["company_name"] == "Acme"
    assert kept[0]["company_name_attribution"]["source"] == "verified_same_requisition_named_provider"
    assert kept[0]["published_at"] == "2023-04-13"
    assert apply_pre_enrichment_global_filters(kept, {"global_job_filters.max_age_days": 30})["rejected"][0]["reasons"] == ["job_too_stale"]



def test_objective_prerequisite_confirmation_blocks_submission_not_cv_content():
    from fitcv.screening_prerequisites import objective_prerequisite_confirmation_messages
    from fitcv_cp.worker_job import _cv_review_state
    from fitcv.shortlist_selection import is_explicit_student_or_entry_level_role

    job = _source_job("Pflichtpraktikum Marketing", "Nachweis eines Pflichtpraktikums erforderlich")
    marks = assess_objective_prerequisites(job, _profile())
    job["marks"] = marks
    requirements = objective_prerequisite_confirmation_messages(job, _profile())
    assert len(requirements) == 1 and "Pflichtpraktikum" in requirements[0]
    for fit in ("strong", "stretch"):
        assert _cv_review_state(fit_classification=fit, generation_status="generated", has_content=True, has_application_requirements=True) == "manual_required"
    assert objective_prerequisite_confirmation_messages(_source_job("Internship", "Fluent German required"), _profile()) == []
    assert not is_explicit_student_or_entry_level_role(_job("Oberarzt (m/w/d) Intern im Zentrum", seniority="senior", experience_level="Internship"))
    assert is_explicit_student_or_entry_level_role(_job("Data Science Intern"))


def test_exact_live_phd_field_and_year_alternatives_do_not_remove_credential():
    quote = "a PhD student in Economics or a related field, in your third year or later"
    job = _source_job("PhD Economics Internship", quote, kind="education")
    assert _screen(job)["rejected"][0]["marks"][0]["details"]["requirement"] == "current_doctorate_enrolment"
    optional = _source_job("Internship", "a PhD student or a master's student, in your third year or later", kind="education", compound_operator="OR")
    assert _screen(optional)["passed"]


def _live_phd_field_or_job():
    """Exact source anchoring and child geometry from live Zalando source 241."""
    quote = "a PhD student in Economics or a related field, in your third year or later"
    return _job("PhD Economics Internship", description_cleaned=quote, mandatory_clauses=[
        _clause(quote, kind="education", occurrence_id="edu-1",
                value="PhD student in Economics or a related field, in the third year or later",
                compound_operator="OR", child_occurrence_ids=["edu-1a", "edu-1b"]),
        _clause("in Economics", kind="education", occurrence_id="edu-1a",
                value="PhD student in Economics", compound_child=True),
        _clause("a related field", kind="education", occurrence_id="edu-1b",
                value="PhD student in a related field", compound_child=True),
        _clause("in your third year or later", kind="education", occurrence_id="edu-2",
                value="At least in the third year of the PhD"),
    ])


def test_live_phd_field_or_requires_shared_doctoral_enrolment():
    job = _live_phd_field_or_job()
    result = _screen(job)
    mark = result["rejected"][0]["marks"][0]
    assert mark["code"] == "objective_credential_conflict"
    assert mark["details"]["requirement"] == "current_doctorate_enrolment"
    assert mark["details"]["source_quote"] == job["description_cleaned"]
    no_profile = _screen(job, _profile(education=[]))
    assert no_profile["passed_records"][0]["marks"][0]["code"] == "objective_credential_review"
    possible = _profile(education=[*_profile()["education"], {"degree": "PhD", "field": "Economics"}])
    assert _screen(job, possible)["passed_records"][0]["marks"][0]["code"] == "objective_credential_review"
    current_phd = _profile(education=[{"degree": "PhD", "field": "Economics", "end": "Present"}])
    assert _screen(job, current_phd)["passed_records"][0]["marks"][0]["details"]["requirement"] == "current_doctorate_year"


@pytest.mark.parametrize("shape", ["master", "split", "extra_or", "trailing", "preceding", "trailing_parenthetical", "preceding_parenthetical", "multi_span", "parent_multi_span", "missing", "unknown", "preferred", "unverified_parent", "negated"])
def test_doctoral_or_does_not_invent_proof_for_other_or_incomplete_alternatives(shape):
    job = _live_phd_field_or_job()
    parent, first, second, _ = job["mandatory_clauses"]
    if shape == "master":
        quote = "a PhD student in Economics or a master's student"
        job["description_cleaned"] = quote
        parent["source_spans"][0]["text"] = quote
        second["source_spans"][0]["text"] = "a master's student"
        second["value"] = "Master's student"
    elif shape == "split":
        parent["source_spans"][0]["text"] = "a PhD student in Economics"
    elif shape == "extra_or":
        quote = job["description_cleaned"] + " or equivalent industry experience"
        job["description_cleaned"] = quote
        parent["source_spans"][0]["text"] = quote
    elif shape == "trailing":
        job["description_cleaned"] += " or equivalent industry experience"
    elif shape == "preceding":
        job["description_cleaned"] = "A master's student or " + job["description_cleaned"]
    elif shape == "trailing_parenthetical":
        job["description_cleaned"] += " (or a master's student with relevant experience)"
    elif shape == "preceding_parenthetical":
        job["description_cleaned"] = "A master's student or (" + job["description_cleaned"] + ")"
    elif shape == "parent_multi_span":
        alternative = "Candidates with a master's degree and relevant work experience may also apply"
        job["description_cleaned"] += ". " + alternative
        parent["source_spans"].append({"source_field": "description", "text": alternative})
    elif shape == "multi_span":
        job["description_cleaned"] += ". Applicants with a master's degree are welcome."
        second["source_spans"].append({"source_field": "description", "text": "a master's degree"})
    elif shape == "missing":
        job["mandatory_clauses"].remove(second)
    elif shape == "unknown":
        second["source_grounding"] = "unverified"
    elif shape == "preferred":
        job["description_cleaned"] = "Ideally: " + job["description_cleaned"]
    elif shape == "unverified_parent":
        parent["source_grounding"] = "unverified"
    elif shape == "negated":
        job["description_cleaned"] += " is not required"
    result = _screen(job)
    assert result["passed"]
    marks = result["passed_records"][0]["marks"]
    if shape == "unverified_parent":
        assert marks[0]["code"] == "objective_credential_review"
    else:
        assert not marks


_PHD_SCOPE_TEST_QUOTE = "a PhD student in Statistics or a related field"


def _production_phd_scope_job(description, *, occurrence="first"):
    from fitcv.enrich import merge_scraped_and_enriched

    quote = _PHD_SCOPE_TEST_QUOTE
    start = description.index(quote) if occurrence == "first" else description.rindex(quote)

    def clause(value, text, occurrence_id, **kwargs):
        left = description.index(text, start)
        record = _clause(text, kind="education", occurrence_id=occurrence_id, value=value, **kwargs)
        record["source_spans"][0].update(start=left, end=left + len(text))
        return record

    job = merge_scraped_and_enriched(
        _job("Statistics internship", description=description),
        {"seniority": "entry", "mandatory_clauses": [
            clause(quote, quote, "parent", compound_operator="OR", child_occurrence_ids=["field", "related"]),
            clause("PhD student in Statistics", "in Statistics", "field"),
            clause("PhD student in a related field", "a related field", "related"),
        ]},
    )
    # Exercise the actual enrichment graph verifier, rather than fabricating
    # verified metadata on an otherwise impossible source geometry.
    assert len(job["mandatory_clauses"]) == 3
    assert all(clause["source_grounding"] == "verified" and clause["required"] is True
               for clause in job["mandatory_clauses"])
    assert job["mandatory_clauses"][0]["source_spans"][0]["start"] == start
    return job


@pytest.mark.parametrize("description", [
    "You do not need to be {q}.",
    "It is not necessary to be {q}.",
    "Preferred qualifications: {q}.",
    "Preferred qualifications\n- Familiarity with Python\n- {q}\n- SQL",
    "Preferred qualifications:\n- You are {q}.",
    "Preferred qualifications:\n- Currently {q}.",
    "You are {q} (preferred but not required).",
    "You are {q} (optional).",
    "You are {q}\n(optional).",
    "You are {q}. We also consider master's students.",
    "You are {q}. Applicants with equivalent professional experience may apply.",
    "You are {q}. Applicants with a master's degree can also apply.",
    "You are {q}. Applicants without a PhD may apply.",
    "You are {q}. Applicants without a Ph.D. may apply.",
    "You are {q}. Non-doctoral candidates are welcome.",
    "You are {q} or a master's student.",
    "You are {q} (or a master's student).",
    "Our last intern was {q}.",
])
def test_shared_phd_scope_does_not_exclude_on_optional_or_alternative_source(description):
    job = _production_phd_scope_job(description.format(q=_PHD_SCOPE_TEST_QUOTE))
    assert _screen(job)["passed"]
    assert assess_objective_prerequisites(job, _profile()) == []


@pytest.mark.parametrize("description", [
    "You are {q}.",
    "Applicants must be {q}.",
    "Preferred qualifications:\n- Applicants must be {q}.",
    "Applicants must be {q}. Candidates must also hold a master's degree.",
    "Applicants must be {q}. Python or equivalent research experience is required.",
    "REQUIRED QUALIFICATIONS\n- {q}\n- Research experience\n\nPREFERRED\n- Familiarity with Python",
    "Preferred qualifications\n- Python\n\nREQUIRED QUALIFICATIONS\n- {q}",
])
def test_shared_phd_scope_retains_actual_mandatory_requirement(description):
    job = _production_phd_scope_job(description.format(q=_PHD_SCOPE_TEST_QUOTE))
    assert _screen(job)["rejected"][0]["reasons"] == ["objective_credential_conflict"]


def test_repeated_phd_quote_uses_verified_occurrence_not_first_text_match():
    q = _PHD_SCOPE_TEST_QUOTE
    optional_second = _production_phd_scope_job(
        f"Our last intern was {q}. Optional: {q}.", occurrence="last"
    )
    assert _screen(optional_second)["passed"]
    mandatory_second = _production_phd_scope_job(
        f"Optional: {q}. Mandatory: {q}.", occurrence="last"
    )
    assert _screen(mandatory_second)["rejected"][0]["reasons"] == ["objective_credential_conflict"]


def test_repeated_phd_quote_without_offsets_cannot_establish_shared_proof():
    q = _PHD_SCOPE_TEST_QUOTE
    job = _production_phd_scope_job(f"You are {q}. Optional: {q}.")
    for clause in job["mandatory_clauses"]:
        for span in clause["source_spans"]:
            span.pop("start")
            span.pop("end")
    assert _screen(job)["passed"]


def test_shared_phd_invalid_supplied_offset_cannot_fall_back_to_another_occurrence():
    q = _PHD_SCOPE_TEST_QUOTE
    job = _production_phd_scope_job(f"You are {q}.")
    parent = job["mandatory_clauses"][0]["source_spans"][0]
    parent["start"] += 1
    assert _screen(job)["passed"]


def test_fos_school_placement_requires_school_stage_and_title_only_is_review():
    job = _source_job("FOS-Praktikant (m/w/d) – Marketing", "Praxisplatz für Dein FOS-Jahrespraktikum", kind="employment_constraint")
    assert _screen(job)["rejected"][0]["reasons"] == ["objective_credential_conflict"]
    result = _screen(_job("Schülerpraktikum Industriemechaniker", description_cleaned="Explore our workshop."))
    assert result["passed_records"][0]["marks"][0]["code"] == "objective_credential_review"


def test_mandatory_internship_label_slash_is_topic_not_alternative():
    job = _source_job("Pflichtpraktikum (m/w/d) Brand Management/ Social Media", "Pflichtpraktikant:in", kind="employment_constraint")
    marks = _screen(job)["passed_records"][0]["marks"]
    assert marks[0]["details"]["requirement"] == "mandatory_internship"
    mixed = _job("Pflichtpraktikum oder freiwilliges Praktikum", description_cleaned="pflichtpraktikum oder freiwilliges praktikum")
    assert not _screen(mixed)["passed_records"][0]["marks"]


def test_new_degree_and_stale_cohort_mark_review_not_hard_gate():
    job = _source_job("Berufsbegleitende:r Student:in M.Eng. Informationstechnologie", "Start: Januar 2025 (Wintersemester)", kind="employment_constraint")
    marks = _screen(job)["passed_records"][0]["marks"]
    assert {m["details"]["requirement"] for m in marks} == {"new_degree_program_intent", "stale_cohort_start"}
    assert all(m["code"] == "objective_credential_review" for m in marks)
    job = _job("2027 Dualer Student (m/w/d) Data Science (B. Sc.)")
    assert _screen(job)["passed_records"][0]["marks"][0]["details"]["requirement"] == "new_degree_program_intent"


def test_training_course_not_vacancy_but_employee_training_benefit_is_safe():
    course = _job("KI-Manager (m/w/d)", description="Als zertifizierter Bildungsträger bereiten wir Teilnehmende praxisnah auf den Beruf vor. Die Weiterbildung wird über einen Bildungsgutschein finanziert. 100 % Online-Unterricht. Das wirst du lernen.")
    vacancy = _job("KI-Engineer", job_url="https://example.test/jobs/b", description="Wir suchen dich als KI Engineer. Weiterbildung und Bildungsgutschein möglich.")
    assert apply_pre_enrichment_global_filters([course, vacancy], {})["rejected"] == [{"job_url": course["job_url"], "reasons": ["non_vacancy_training"]}]
    assert _screen(course)["rejected"][0]["reasons"] == ["non_vacancy_training"]
    assert _screen(vacancy)["passed"]


def test_nested_linkedin_source_preserves_metadata_and_strict_bound():
    from fitcv.normalize import normalize_job
    raw = {"id": "123", "jobUrl": "https://de.linkedin.com/jobs/view/analyst-123", "source": "linkedin", "sourceJobId": "123", "title": "Data Analyst", "description": "Build models.", "publishedAt": "", "sourceRecord": {"id": "123", "postedDate": "2026-12-28T00:00:00.000Z", "applicationsCount": "Over 200 applicants"}}
    out = normalize_job(raw)
    assert out["published_at"] == "2026-12-28"
    assert out["applications_count_int"] == 200 and out["applications_count_lower_bound"] == 201
    assert apply_pre_enrichment_global_filters([out], {"global_job_filters.applications_count_max": 200, "global_job_filters.max_age_days": 100000})["rejected"][0]["reasons"] == ["applications_count_exceeded"]
    raw["sourceRecord"]["id"] = "other"
    now = normalize_job(raw)
    assert not now.get("published_at") and now["applications_count_lower_bound"] is None


def _mirror_pair(city1="Garching, Bavaria, Germany", city2="Garching bei München, Deutschland"):
    description = "The student will support product management processes and monitor results. " * 7
    return [
        {"id": "123", "source": "linkedin", "jobUrl": "https://de.linkedin.com/jobs/view/portfolio-123", "title": "Portfolio Student", "description": description, "location": city1, "companyName": "Acme GmbH", "publishedAt": "2026-12-28", "applicationsCount": "Over 200 applicants"},
        {"id": "x", "source": "indeed", "jobUrl": "https://de.indeed.com/viewjob?jk=x", "title": "Portfolio Student", "description": description.upper(), "location": city2, "companyName": "Acme", "publishedAt": "2026-12-27", "applyUrl": "https://careers.acme.com/jobs/123"},
    ]


def test_corroborated_exact_copy_singleton_quota_keeps_direct_link_and_source_count():
    kept, excluded = normalize_batch_with_exclusions(_mirror_pair())
    assert len(kept) == len(excluded) == 1
    assert excluded[0]["dedupe_match_kind"] == "corroborated_cross_provider_exact_copy"
    assert kept[0]["apply_url"] == "https://careers.acme.com/jobs/123"
    assert kept[0]["applications_count_lower_bound"] == 201
    assert kept[0]["applications_count_bound_source_url"] == excluded[0]["job_url"]


@pytest.mark.parametrize("field,value", [("applyUrl", "https://careers.acme.com/jobs/456"), ("location", "München, Germany"), ("companyName", "Other Employer"), ("description", "Different content " * 30)])
def test_exact_copy_quota_does_not_merge_conflicting_requisition_or_location(field, value):
    jobs = _mirror_pair()
    jobs[0][field] = value
    assert len(normalize_batch_with_exclusions(jobs)[0]) == 2


@pytest.mark.parametrize("suffix,conflict", [
    (", in your third year or later", True),
    (", in the third year or later.", True),
    (", in your third year or later or a master's student", False),
    (", in your third year or later (optional)", False),
    (", in your third year or later\nis not required", False),
    (", in your third year or later\n(or a master's student)", False),
    (", in your third year or later\nPreferred qualifications: Python", True),
])
def test_fresh_live_phd_parent_quote_omits_year_suffix(suffix, conflict):
    source = "WE’D LOVE TO MEET YOU IF YOU ARE\n\n" + _PHD_SCOPE_TEST_QUOTE + suffix
    job = _production_phd_scope_job(source)
    # The verified parent includes the field OR, not the adjacent year condition.
    result = _screen(job)
    assert bool(result["rejected"]) is conflict
    if conflict:
        assert result["rejected"][0]["reasons"] == ["objective_credential_conflict"]

# Synthetic equivalents of shared current-enrollment status with a list of
# academic fields. The source span geometry is verified by production enrichment.
_PURSUIT_TEXT = "Are currently pursuing a PhD in geology, atmospheric science, cartography, or a closely related field."
_PURSUIT_FIELDS = ["geology", "atmospheric science", "cartography", "a closely related field"]
_PURSUIT_PROFILE = {"preferences": {}, "education": [{"degree": "Master of Arts", "end": "Present"}]}


def _pursuit_job(source, quote=_PURSUIT_TEXT, fields=_PURSUIT_FIELDS, *, compound=True):
    from fitcv.enrich import merge_scraped_and_enriched

    start = source.index(quote)

    def clause(value, text, occurrence_id, **kwargs):
        left = source.index(text, start)
        record = _clause(text, kind="education", occurrence_id=occurrence_id, value=value, **kwargs)
        record["source_spans"][0].update(start=left, end=left + len(text))
        return record

    children = [f"field-{i}" for i in range(len(fields))]
    parent = clause(quote, quote, "parent", **(
        {"compound_operator": "OR", "child_occurrence_ids": children} if compound else {}
    ))
    records = [parent] + ([
        clause(f"Current PhD enrolment in {field}", field, child)
        for field, child in zip(fields, children)
    ] if compound else [])
    job = merge_scraped_and_enriched(
        _job("Research internship", description=source),
        {"seniority": "entry", "mandatory_clauses": records},
    )
    return job


@pytest.mark.parametrize("compound", [True, False])
def test_current_pursuit_shared_field_list_hard_gates_only_known_conflict(compound):
    job = _pursuit_job("You should apply if you\n" + _PURSUIT_TEXT, compound=compound)
    assert job["mandatory_clauses"][0]["source_grounding"] == "verified"
    if compound:
        assert len(job["mandatory_clauses"]) == 5
    result = _screen(job, _PURSUIT_PROFILE)
    assert result["rejected"][0]["reasons"] == ["objective_credential_conflict"]
    assert result["rejected"][0]["marks"][0]["details"]["requirement"] == "current_doctorate_enrolment"

    unknown = _screen(job, {"preferences": {}, "education": []})
    assert unknown["passed_records"][0]["marks"][0]["code"] == "objective_credential_review"
    possible = {"preferences": {}, "education": [
        {"degree": "Master of Arts", "end": "Present"}, {"degree": "PhD", "end": ""},
    ]}
    assert _screen(job, possible)["passed_records"][0]["marks"][0]["code"] == "objective_credential_review"
    doctoral = {"preferences": {}, "education": [{"degree": "PhD", "end": "Present"}]}
    assert _screen(job, doctoral)["passed"]
    assert assess_objective_prerequisites(job, doctoral) == []


@pytest.mark.parametrize("source", [
    "Preferred qualifications:\n- " + _PURSUIT_TEXT,
    "Preferred qualifications:\n- Research interests\n- " + _PURSUIT_TEXT,
    "Our last interns " + _PURSUIT_TEXT,
    _PURSUIT_TEXT + " Applicants with a master's degree may also apply.",
    _PURSUIT_TEXT + " Applicants without a PhD may apply.",
    _PURSUIT_TEXT + " (optional).",
    _PURSUIT_TEXT + "\n(not required).",
])
@pytest.mark.parametrize("compound", [True, False])
def test_current_pursuit_does_not_hard_gate_unproven_modality(source, compound):
    job = _pursuit_job(source, compound=compound)
    result = _screen(job, _PURSUIT_PROFILE)
    assert result["passed"]
    assert not assess_objective_prerequisites(job, _PURSUIT_PROFILE)


@pytest.mark.parametrize("quote,fields", [
    ("Are currently pursuing a PhD in geology, a master's degree, or a closely related field.",
     ["geology", "a master's degree", "a closely related field"]),
    ("Are currently pursuing a PhD in geology, equivalent professional experience, or a closely related field.",
     ["geology", "equivalent professional experience", "a closely related field"]),
    ("Are currently pursuing a PhD in geology or a master's degree in cartography.",
     ["geology", "a master's degree in cartography"]),
])
def test_current_pursuit_never_treats_degree_or_experience_as_field_only_or(quote, fields):
    job = _pursuit_job(quote, quote, fields)
    assert _screen(job, _PURSUIT_PROFILE)["passed"]


def test_current_pursuit_partial_alternative_graph_does_not_prove_shared_status():
    job = _pursuit_job(_PURSUIT_TEXT)
    job["mandatory_clauses"][2]["source_grounding"] = "unverified"
    assert _screen(job, _PURSUIT_PROFILE)["passed"]


def test_current_pursuit_without_field_list_and_negation_controls():
    quote = "Currently pursuing a PhD in ecology"
    required = _source_job("Research internship", quote, kind="education")
    assert _screen(required, _PURSUIT_PROFILE)["rejected"][0]["reasons"] == ["objective_credential_conflict"]
    negated = {**required, "description_cleaned": "You do not need to be " + quote}
    assert _screen(negated, _PURSUIT_PROFILE)["passed"]
    optional = {**required, "description_cleaned": "Preferred qualifications:\n- " + quote}
    assert _screen(optional, _PURSUIT_PROFILE)["passed"]
    unverified = _source_job("Research internship", quote, kind="education", verified=False)
    assert _screen(unverified, _PURSUIT_PROFILE)["passed_records"][0]["marks"][0]["code"] == "objective_credential_review"
