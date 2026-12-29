"""Source-backed near-copy regressions covering the live Allianz duplicate shape."""

from copy import deepcopy

import pytest

from fitcv.normalize import normalize_batch_with_exclusions
from scripts.fetch_jobs import deduplicate_records


def _pair():
    body = (
        "Werde Teil unseres Teams an unserem modernen Standort in Unterföhring und gestalte die Zukunft mit! "
        "Du unterstützt die Planung von Projekten zur Einführung neuer technischer Lösungen. "
        "Zu deinen Aufgaben zählt die Vorbereitung von Entscheidungen mit aussagekräftigen Analysen. "
        "Du arbeitest mit verschiedenen Fachbereichen und entwickelst zukunftsorientierte Prozesse. "
        "Unsere Highlights Für Dich • Gesundheit & Wohlbefinden: Wir unterstützen deine Entwicklung."
    )
    general = {
        "source": "workingstudentjobs", "title": "Werkstudent KI & Projektmanagement", "companyName": "Acme",
        "companyWebsite": "acme.com", "descriptionStatus": "full", "contractType": "Working Student",
        "workType": "Hybrid", "experienceLevel": "", "publishedAt": "2026-12-28",
    }
    def row(id_, city, lat, lon, target, description):
        return {
            **general, "id": id_, "sourceJobId": id_, "jobUrl": f"https://www.workingstudentjobs.de/jobs/acme-{id_}",
            "applyUrl": target, "location": f"{city}, Bayern, DE", "description": description,
            "sourceRecord": {
                "id": id_, "company": {"name": "Acme", "website_domain": "acme.com"},
                "location": {"city": city, "state_code": "BY", "country_code": "DE", "latitude": lat, "longitude": lon},
            },
        }
    return [
        row("mirror", "Unterföhring", 48.1920628, 11.6401877,
            "https://de.linkedin.com/jobs/view/acme-4506806303", body),
        row("official", "Munich", 48.1371079, 11.5753822,
            "https://careers.acme.com/de/de/job/112460/werkstudent",
            body.replace("Für Dich •", "für Dich: •")),
    ]


def _check_preserved(rows):
    assert len(deduplicate_records(rows)[0]) == len(rows)
    assert len(normalize_batch_with_exclusions(rows)[0]) == len(rows)


def test_same_provider_workplace_copy_has_direct_target_and_exact_source_quote():
    rows = _pair()
    original = deepcopy(rows)
    kept, excluded = deduplicate_records(rows)
    assert [row["sourceJobId"] for row in kept] == ["official"]
    assert excluded[0]["duplicateOf"] == "workingstudentjobs:official"
    assert excluded[0]["reason"] == "corroborated_same_provider_workplace_copy"
    assert excluded[0]["matchingTarget"] == "careers.acme.com:job:112460"
    assert excluded[0]["workplaceSourceQuote"] in rows[0]["description"]
    assert kept[0]["dedupe_workplace_source_quote"] == excluded[0]["workplaceSourceQuote"]
    assert rows == original
    normalized, removed = normalize_batch_with_exclusions(rows)
    assert [row["source_job_id"] for row in normalized] == ["official"]
    assert removed[0]["input_index"] == 0
    assert removed[0]["dedupe_workplace_source_quote"] == excluded[0]["workplaceSourceQuote"]
    assert rows == original


@pytest.mark.parametrize("modification", [
    "distinct_requisitions", "different_employer", "different_title", "different_country", "different_state",
    "far_away", "missing_location_provenance", "wrong_source_id", "different_site_in_body", "multi_site_body", "other_city_alias", "third_city",
    "changed_requirements", "unverified_official_domain", "different_contract", "different_work_mode",
])
def test_same_provider_copy_preserves_uncertain_or_material_variants(modification):
    rows = _pair()
    if modification == "distinct_requisitions":
        rows[0]["applyUrl"] = "https://careers.acme.com/de/de/job/112461/werkstudent"
    elif modification == "different_employer":
        rows[0]["companyName"] = "Different Corp"
    elif modification == "different_title":
        rows[0]["title"] = "Werkstudent KI & Forschung"
    elif modification == "different_country":
        rows[0]["location"] = "Unterföhring, Bayern, AT"
        rows[0]["sourceRecord"]["location"]["country_code"] = "AT"
    elif modification == "different_state":
        rows[0]["sourceRecord"]["location"]["state_code"] = "BW"
    elif modification == "far_away":
        rows[0]["sourceRecord"]["location"]["latitude"] = 52.52
    elif modification == "missing_location_provenance":
        rows[0].pop("sourceRecord")
    elif modification == "wrong_source_id":
        rows[0]["sourceRecord"]["id"] = "unrelated"
    elif modification == "different_site_in_body":
        rows[0]["description"] = rows[0]["description"].replace("Unterföhring", "Munich")
    elif modification == "multi_site_body":
        for row in rows:
            row["description"] = row["description"].replace("Unterföhring", "Unterföhring oder München")
    elif modification == "other_city_alias":
        for row in rows:
            row["description"] += " The role may also be based in Munich."
    elif modification == "third_city":
        for row in rows:
            row["description"] = row["description"].replace("Unterföhring", "Unterföhring und Berlin")
    elif modification == "changed_requirements":
        rows[0]["description"] += " Eine abgeschlossene Promotion ist Voraussetzung."
    elif modification == "unverified_official_domain":
        rows[1]["applyUrl"] = "https://careers.other.com/de/de/job/112460/werkstudent"
    elif modification == "different_contract":
        rows[0]["contractType"] = "Internship"
    elif modification == "different_work_mode":
        rows[0]["workType"] = "Onsite"
    _check_preserved(rows)


def test_same_provider_copy_normalizes_layout_whitespace_around_bullets():
    rows = _pair()
    rows[1]["description"] = rows[1]["description"].replace("Dich: • Gesundheit", "Dich:\n•Gesundheit")
    assert len(deduplicate_records(rows)[0]) == 1
    assert len(normalize_batch_with_exclusions(rows)[0]) == 1


def test_same_provider_copy_preserves_material_word_boundaries():
    rows = _pair()
    rows[0]["description"] += " No SQL experience required."
    rows[1]["description"] += " NoSQL experience required."
    _check_preserved(rows)


@pytest.mark.parametrize("suffix", [
    "bzw. Berlin",
    "beziehungsweise Berlin",
    "sowie Berlin",
    "wahlweise Berlin",
    "und auch Berlin",
    "– alternativ Berlin",
    "(alternativ Berlin)",
    "as well as Berlin",
])
def test_same_provider_copy_preserves_alternative_workplace_wording(suffix):
    rows = _pair()
    for row in rows:
        row["description"] = row["description"].replace("Unterföhring", f"Unterföhring {suffix}")
    _check_preserved(rows)


@pytest.mark.parametrize("field,left,right", [
    ("salary", "€1,500.00/mo", "€2,500.00/mo"),
    ("employment_type", "Part-time", "Full-time"),
    ("job_type", "Temporary", "Permanent"),
    ("employmentType", "Part-time", "Full-time"),
    ("jobType", "Temporary", "Permanent"),
])
def test_same_provider_copy_preserves_conflicting_populated_material_metadata(field, left, right):
    rows = _pair()
    rows[0][field] = left
    rows[1][field] = right
    _check_preserved(rows)


def test_same_provider_copy_allows_unobserved_optional_metadata_and_matching_salary():
    rows = _pair()
    rows[0].update(salary="€1,500.00/mo", employment_type="Part-time")
    rows[1]["salary"] = "€1,500.00/mo"
    for fn in (deduplicate_records, normalize_batch_with_exclusions):
        kept, excluded = fn(rows)
        assert len(kept) == len(excluded) == 1


def _cross_provider_ag_pair():
    body = "The student will support product management processes and monitor results. " * 7
    return [
        {
            "source": "linkedin", "id": "123", "sourceJobId": "123",
            "jobUrl": "https://de.linkedin.com/jobs/view/portfolio-123",
            "title": "Portfolio Student", "description": body, "descriptionStatus": "full",
            "location": "Berlin, Germany", "companyName": "Acme",
        },
        {
            "source": "indeed", "id": "x", "sourceJobId": "x",
            "jobUrl": "https://de.indeed.com/viewjob?jk=x",
            "title": "Portfolio Student", "description": body, "descriptionStatus": "full",
            "location": "Berlin, Germany", "companyName": "Acme AG",
            "applyUrl": "https://careers.acme.com/jobs/123",
        },
    ]


def test_cross_provider_ag_copy_preserves_material_word_boundaries():
    rows = _cross_provider_ag_pair()
    rows[0]["description"] += "No SQL experience required."
    rows[1]["description"] += "NoSQL experience required."
    _check_preserved(rows)


def test_cross_provider_ag_copy_accepts_source_html_recovered_boundaries():
    rows = _cross_provider_ag_pair()
    body = rows[0]["description"]
    rows[0]["description"] = body + "Your responsibilitiesAssist with reporting."
    rows[0]["descriptionHtml"] = f"<p>{body}</p><h2>Your responsibilities</h2><p>Assist with reporting.</p>"
    rows[1]["description"] = body + "Your responsibilities Assist with reporting."
    for fn in (deduplicate_records, normalize_batch_with_exclusions):
        kept, excluded = fn(rows)
        assert len(kept) == len(excluded) == 1


@pytest.mark.parametrize("plain,html_text", [
    ("NoSQL experience required.", "No SQL experience required."),
    ("No SQL experience required.", "NoSQL experience required."),
])
def test_cross_provider_ag_copy_does_not_treat_inline_html_word_boundaries_as_layout(plain, html_text):
    rows = _cross_provider_ag_pair()
    body = rows[0]["description"]
    rows[0]["description"] = body + plain
    rows[0]["descriptionHtml"] = f"<p>{body}{html_text}</p>"
    rows[1]["description"] = body + html_text
    _check_preserved(rows)


def test_cross_provider_ag_copy_rejects_unverified_layout_and_html_that_changes_body():
    rows = _cross_provider_ag_pair()
    body = rows[0]["description"]
    rows[0]["description"] = body + "No SQL experience required."
    rows[1]["description"] = body + "NoSQL experience required."
    # Raw internal-looking layout metadata must not substitute for actual
    # source boundaries, nor may HTML introduce or remove non-space text.
    rows[0]["_enrichment_source_description"] = rows[1]["description"]
    rows[1]["descriptionHtml"] = f"<p>{body}No SQL experience optional.</p>"
    _check_preserved(rows)


def test_cross_provider_ag_copy_allows_only_layout_whitespace_and_case():
    rows = _cross_provider_ag_pair()
    rows[0]["description"] += "SQL experience required."
    rows[1]["description"] += "SQL experience required."
    rows[1]["description"] = rows[1]["description"].upper().replace("PRODUCT MANAGEMENT", "PRODUCT\n  MANAGEMENT")
    for fn in (deduplicate_records, normalize_batch_with_exclusions):
        kept, excluded = fn(rows)
        assert len(kept) == len(excluded) == 1


@pytest.mark.parametrize("field,left,right", [
    ("salary", "€1,500.00/mo", "€2,500.00/mo"),
    ("employment_type", "Part-time", "Full-time"),
    ("contractType", "Internship", "Working Student"),
])
def test_cross_provider_ag_copy_preserves_conflicting_material_metadata(field, left, right):
    rows = _cross_provider_ag_pair()
    rows[0][field] = left
    rows[1][field] = right
    _check_preserved(rows)


def test_fetch_exact_alias_to_workplace_copy_preserves_final_reference_and_largest_bound():
    rows = _pair()
    rows[0]["applicationsCount"] = "30 applicants"
    alias = deepcopy(rows[0])
    alias["jobUrl"] += "-tracked"
    alias["applicationsCount"] = "Over 200 applicants"
    kept, excluded = deduplicate_records([*rows, alias])
    assert [row["sourceJobId"] for row in kept] == ["official"]
    assert {row["duplicateOf"] for row in excluded} == {"workingstudentjobs:official"}
    assert len(excluded) == 2
    assert kept[0]["applicationsCount"] == "Over 200 applicants"
    assert kept[0]["applications_count_bound_source_url"] == alias["jobUrl"]
    normalized, _ = normalize_batch_with_exclusions(kept)
    assert normalized[0]["applications_count_lower_bound"] == 201
    assert normalized[0]["applications_count_bound_source_url"] == alias["jobUrl"]


def test_three_identical_body_rows_never_force_unverified_pair():
    rows = _pair()
    other = deepcopy(rows[1])
    other.update(id="another", sourceJobId="another", jobUrl="https://www.workingstudentjobs.de/jobs/acme-another",
                 applyUrl="https://careers.acme.com/de/de/job/112461/werkstudent")
    other["sourceRecord"]["id"] = "another"
    _check_preserved([*rows, other])


def test_fetch_preserves_provenance_and_strict_applicant_cap_through_verified_cross_provider_merge():
    body = "The student will support product management processes and monitor results. " * 7
    mirror = {
        "source": "linkedin", "id": "123", "sourceJobId": "123", "jobUrl": "https://de.linkedin.com/jobs/view/portfolio-123",
        "title": "Portfolio Student", "description": body, "descriptionStatus": "full",
        "location": "Garching, Bavaria, Germany", "companyName": "Acme GmbH", "applicationsCount": "Over 200 applicants",
    }
    direct = {
        "source": "indeed", "id": "x", "sourceJobId": "x", "jobUrl": "https://de.indeed.com/viewjob?jk=x",
        "title": "Portfolio Student", "description": body.upper(), "descriptionStatus": "full",
        "location": "Garching bei München, Deutschland", "companyName": "Acme", "applyUrl": "https://careers.acme.com/jobs/123",
    }
    kept, excluded = deduplicate_records([mirror, direct])
    assert len(kept) == len(excluded) == 1
    assert kept[0]["source"] == "indeed"
    assert kept[0]["applicationsCount"] == "Over 200 applicants"
    assert kept[0]["applications_count_bound_source_url"] == mirror["jobUrl"]
    normalized, _ = normalize_batch_with_exclusions(kept)
    assert normalized[0]["applications_count_lower_bound"] == 201
    assert normalized[0]["applications_count_bound_source_url"] == mirror["jobUrl"]
    assert excluded[0]["duplicateOf"] == "indeed:x"


def test_legacy_pipeline_dedupe_preserves_different_direct_requisitions_without_apply_link():
    common = {
        "title": "Analytics Intern", "company_name": "Acme", "company_id": "acme",
        "description": "Work with data and support standard reporting tasks. " * 7,
        "location": "Berlin, Germany",
    }
    jobs = [
        {**common, "job_url": "https://careers.acme.com/jobs/123"},
        {**common, "job_url": "https://careers.acme.com/jobs/456"},
    ]
    assert len(normalize_batch_with_exclusions(jobs)[0]) == 2


def test_legacy_pipeline_dedupe_preserves_different_named_employers_without_company_ids():
    common = {"title": "Intern", "description": "Support common internship tasks. " * 10, "location": "Berlin"}
    rows = [
        {**common, "company_name": "One Employer", "job_url": "https://example.test/one"},
        {**common, "company_name": "Another Employer", "job_url": "https://example.test/two"},
    ]
    assert len(normalize_batch_with_exclusions(rows)[0]) == 2
