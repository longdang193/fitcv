"""Provisional conflicts share shortlist capacity, not source identity."""
from copy import deepcopy

import pytest

from fitcv.normalize import normalize_batch_with_exclusions
from fitcv.shortlist_selection import build_coverage_summary, select_requirement_aware_jobs
from fitcv.verified_posting_identity import provisional_posting_conflicts

BODY = " ".join(["We need a data analyst to build Python reporting workflows and maintain the data pipeline."] * 8)


def postings():
    a = {"job_url": "https://linkedin.com/jobs/view/123", "source": "linkedin", "source_provider": "linkedin", "source_job_id": "123",
         "company_name": "Example AG", "title": "Analytics Intern", "description": BODY,
         "source_location": {"city_raw": "Garching", "country_raw": "DE"}, "work_type": "hybrid", "contract_type": "Full-time"}
    b = {**a, "job_url": "https://indeed.com/viewjob?jk=abc", "source": "indeed", "source_provider": "indeed", "source_job_id": "abc",
         "apply_url": "https://careers.example.test/jobs/123", "contract_type": "Teilzeit",
         "source_location": {"city_raw": "Garching bei München", "country_raw": "DE"}}
    return a, b


def test_conflicting_postings_remain_distinct_raw_records_with_a_provisional_group():
    a, b = postings()
    kept, excluded = normalize_batch_with_exclusions([a, b])
    assert len(kept) == 2 and not excluded
    before = deepcopy(kept)
    conflicts = provisional_posting_conflicts(kept)
    assert kept == before and len(conflicts) == 2
    group = conflicts[a["job_url"]]
    assert group == conflicts[b["job_url"]]
    assert group["status"] == "possible_duplicate_conflicting_metadata"
    assert group["direct_posting_url"] == b["apply_url"]
    assert {v for x in group["conflicting_fields"] for obs in x["observations"] for v in obs["values"]} == {"Full-time", "Teilzeit"}
    assert provisional_posting_conflicts(list(reversed(kept))) == conflicts


@pytest.mark.parametrize("changes", [
    {"company_name": "Different AG"},
    {"title": "Other job"},
    {"description": BODY + " Mandatory Java."},
    {"source_location": {"city_raw": "Berlin", "country_raw": "DE"}},
    {"source_provider": "linkedin"},
    {"apply_url": ""},
    {"apply_url": "https://careers.example.test/careers"},
    {"work_type": "onsite"},
    {"contract_type": "Full-time"},
])
def test_conflict_pair_never_groups_unattested_identity_or_compatible_records(changes):
    a, b = postings()
    assert not provisional_posting_conflicts([a, {**b, **changes}])


def test_different_direct_requisitions_or_three_way_collision_stay_independent():
    a, b = postings()
    assert not provisional_posting_conflicts([{**a, "apply_url": "https://careers.example.test/jobs/456"}, b])
    assert not provisional_posting_conflicts([a, b, {**b, "job_url": "https://indeed.com/viewjob?jk=def"}])


def _row(url, state="S", **kw):
    return {"job_url": url, "canonical_job_identity": url, "title": "Data analyst",
            "coverage": build_coverage_summary([{"occurrence_id": "one", "category": "required", "state": state,
                                                    "source_wording": "Python", "provenance": 2}]), **kw}


def test_evaluated_sources_share_one_capacity_slot_without_losing_conflict_data():
    a, b = postings()
    conflicts = provisional_posting_conflicts([a, b])
    rows = [_row(a["job_url"]), _row(b["job_url"]), _row("https://example.test/jobs/independent", "P")]
    before = deepcopy(rows)
    decision = select_requirement_aware_jobs(rows, capacity=2, posting_conflicts=conflicts)
    assert rows == before
    assert len(decision["rows"]) == 3 and len(decision["admitted"]) == 2
    assert "https://example.test/jobs/independent" in {r["job_url"] for r in decision["admitted"]}
    deferred = next(r for r in decision["rows"] if r["exclusion_reason"] == "provisional_posting_conflict")
    info = deferred["coverage"]["provisional_posting_conflict"]
    assert info["quota_deferred"] and info["representative_job_url"] in {r["job_url"] for r in decision["admitted"]}
    assert info["conflicting_fields"]
    assert deferred["coverage"]["required"]["supported"] == 1
    assert [r["admission_rank"] for r in decision["rows"]] == [1, 2, 3]
    assert select_requirement_aware_jobs(list(reversed(rows)), capacity=2, posting_conflicts=conflicts)["decision_fingerprint"] == decision["decision_fingerprint"]


def test_sole_eligible_source_remains_eligible_independent_of_conflicting_peer():
    a, b = postings()
    conflicts = provisional_posting_conflicts([a, b])
    decision = select_requirement_aware_jobs([_row(a["job_url"]), _row("other", "P")], capacity=1, posting_conflicts=conflicts)
    assert decision["admitted"][0]["job_url"] == a["job_url"]
    assert not decision["admitted"][0]["coverage"]["provisional_posting_conflict"]["quota_deferred"]
