from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from fitcv import pipeline_stage_runner
from fitcv.pipeline_stage_context import PipelineState
from fitcv.ranking import rank_jobs


def _stage(
    monkeypatch, *, initial=3, target=None, total=9, overrides=None, reuse=None, duplicate=False,
    prepare=None,
):
    monkeypatch.setattr(pipeline_stage_runner, "prepare_ranking_job_input", prepare or (lambda *a, **k: {}))
    monkeypatch.setattr(pipeline_stage_runner, "build_ranking_input_diagnostics", lambda *a, **k: {})
    monkeypatch.setattr(pipeline_stage_runner, "build_stage_6_to_7_handoff", lambda job, **kw: {"job_url": job["job_url"]})
    shortlist = [
        {"run_job_id": str(i), "raw_job_fingerprint": f"fixture-{i}", "job_url": f"https://example.test/{i}"}
        for i in range(total)
    ]
    if duplicate:
        shortlist.insert(initial + 1, shortlist[initial])
    calls = []

    def score(batch, *_a, top_n, **_kw):
        assert len(batch) == top_n
        calls.append([int(job["run_job_id"]) for job in batch])
        return [
            {
                **job,
                "ai_score": (int(job["run_job_id"]) + 10) / 100,
                "score_status": "valid",
                **(overrides or {}).get(int(job["run_job_id"]), {}),
            } for job in batch
        ]

    def build_features(_shortlist, scores, *_a):
        return [{**row, "baseline_fit": row.get("ai_score")} for row in scores]

    state = {}
    pipeline_stage_runner.execute_ranking_stage(
        run_id="offline-rank", state=state, shortlist=shortlist,
        candidate_summary="", profile={}, config={"pipeline": {"ai_score_top_n": initial}},
        final_top_n=target if target is not None else initial, reporter=None,
        pipeline_store=SimpleNamespace(store_final_ranking=lambda *_a: None),
        observe_span=lambda *a, **k: nullcontext(), set_span_attributes=lambda *a: None,
        cancellation_check=None, cancellation_error_cls=RuntimeError,
        ranking_ai_score_reuse_index=reuse or {},
        build_ai_score_input_fingerprint=lambda job, *a, **k: {"fingerprint": str(job["run_job_id"])},
        extract_job_url=lambda job: job["job_url"], run_ai_scoring=score,
        build_ranking_features=build_features, rank_jobs=rank_jobs,
        evidence_projection={"items": []}, resolve_llm_routing_callback=lambda *a, **k: None,
    )
    return calls, state


_INVALID = {"ai_score": None, "score_status": "invalid", "failure_code": "invalid_ai_score"}
_TEMPORARY = {"ai_score": None, "score_status": "unscored", "failure_code": "timeout", "retry_eligible": True}
_HARD = {"ai_score": None, "score_status": "unscored", "failure_code": "provider_failure", "retry_eligible": False}


@pytest.mark.parametrize("failure", [_INVALID, _TEMPORARY])
def test_one_missing_score_is_backfilled_and_ranked_by_actual_ai_score(monkeypatch, failure):
    calls, state = _stage(monkeypatch, overrides={1: failure})
    assert calls == [[0, 1, 2], [3]]
    assert [row["run_job_id"] for row in state["ranked"]] == ["3", "2", "0"]
    manifest = state["ranking_admission_manifest"]
    assert manifest["backfill"] == {"budget": 1, "outcome": "attempted"}
    assert manifest["counts"]["backfill_ai_score_selected"] == 1
    assert manifest["rows"][1]["failure_code"] == failure["failure_code"]
    assert manifest["rows"][3]["admission"] == "backfill"
    assert manifest["rows"][3]["request_fingerprint"] == "3"
    assert manifest["rows"][4]["score_execution"] == "not-attempted"
    restored = PipelineState.from_checkpoint_payload(run_id="offline-rank", checkpoint_payload=state)
    assert restored.ranking_admission_manifest == manifest
    assert [row["run_job_id"] for row in restored.ranked] == ["3", "2", "0"]


def test_no_backfill_when_enough_scores_to_fill_or_prefix_intentionally_smaller(monkeypatch):
    for target, failures in [(2, {1: _INVALID}), (8, {})]:
        calls, state = _stage(monkeypatch, target=target, overrides=failures)
        assert calls == [[0, 1, 2]]
        assert state["ranking_admission_manifest"]["backfill"]["outcome"] == "target_covered"


@pytest.mark.parametrize("fresh_failures", [range(3), range(2)])
def test_reserve_not_spent_on_broad_scoring_failure(monkeypatch, fresh_failures):
    calls, state = _stage(monkeypatch, overrides={i: _TEMPORARY for i in fresh_failures})
    assert calls == [[0, 1, 2]]
    assert state["ranking_admission_manifest"]["backfill"]["outcome"] == "initial_scoring_unhealthy"


def test_reused_valid_scores_do_not_mask_a_fresh_provider_outage(monkeypatch):
    calls, state = _stage(monkeypatch, overrides={2: _TEMPORARY}, reuse={
        "0": {"ai_score": 0.14, "score_status": "valid"},
        "1": {"ai_score": 0.15, "score_status": "valid"},
    })
    assert calls == [[2]]
    assert state["ranking_admission_manifest"]["backfill"]["outcome"] == "initial_scoring_unhealthy"


def test_nonretryable_provider_error_does_not_spend_reserve(monkeypatch):
    calls, state = _stage(monkeypatch, overrides={1: _HARD})
    assert calls == [[0, 1, 2]]
    assert state["ranking_admission_manifest"]["backfill"]["outcome"] == "no_replaceable_score_failures"


def test_backfill_reuses_exact_valid_score_at_zero_provider_cost(monkeypatch):
    calls, state = _stage(monkeypatch, overrides={1: _INVALID}, reuse={
        "3": {"ai_score": 0.18, "score_status": "valid"},
    })
    assert calls == [[0, 1, 2]]
    assert state["ranked"][0]["run_job_id"] == "3"
    assert state["ranked"][0]["ai_score_reuse_status"] == "reused_exact_match"
    assert state["ranking_admission_manifest"]["rows"][3]["score_execution"] == "reused"


def test_backfill_is_at_most_three_distinct_jobs_and_never_chains(monkeypatch):
    calls, state = _stage(monkeypatch, initial=40, total=50, duplicate=True, overrides={
        **{i: _INVALID for i in range(10)}, 41: _TEMPORARY,
    })
    assert calls == [list(range(40)), [40, 41, 42]]
    assert len(state["ranked"]) == 32
    assert state["ranking_admission_manifest"]["backfill"] == {"budget": 3, "outcome": "attempted"}


def test_zero_prefix_is_not_scored(monkeypatch):
    calls, state = _stage(monkeypatch, initial=0, target=4)
    assert calls == []
    assert state["ranked"] == []



def _valid_exact_hits(count):
    return {str(i): {"ai_score": 0.1, "score_status": "valid"} for i in range(count)}


@pytest.mark.parametrize("code", ["input_budget_exceeded", "mandatory_input_incomplete"])
def test_one_local_input_rejection_with_nine_exact_hits_allows_one_backfill(monkeypatch, code):
    failure = {"ai_score": None, "score_status": "unscored", "failure_code": code}
    calls, state = _stage(monkeypatch, initial=10, total=13, overrides={9: failure}, reuse=_valid_exact_hits(9))
    assert calls == [[9], [10]]
    assert len(state["ranked"]) == 10
    assert state["ranking_admission_manifest"]["backfill"] == {"budget": 1, "outcome": "attempted"}


@pytest.mark.parametrize("failure", [
    _TEMPORARY,
    {"ai_score": None, "score_status": "unscored", "failure_code": "provider_failure", "retry_eligible": True},
    _HARD,
])
def test_nine_hits_do_not_mask_unconfirmed_provider_timeout_rate_limit_or_credentials(monkeypatch, failure):
    calls, state = _stage(monkeypatch, initial=10, total=13, overrides={9: failure}, reuse=_valid_exact_hits(9))
    assert calls == [[9]]
    assert state["ranking_admission_manifest"]["backfill"]["outcome"] == "initial_scoring_unhealthy"



@pytest.mark.parametrize("failure", [
    {"ai_score": None, "score_status": "invalid", "failure_code": "malformed_json"},
    {"ai_score": None, "score_status": "invalid", "failure_code": "non_object_payload"},
    {"ai_score": None, "score_status": "invalid", "failure_code": "missing_ai_score"},
    {"ai_score": 1.5, "score_status": "valid"},
    _INVALID,
])
def test_nine_hits_do_not_mask_invalid_model_output(monkeypatch, failure):
    calls, state = _stage(monkeypatch, initial=10, total=13, overrides={9: failure}, reuse=_valid_exact_hits(9))
    assert calls == [[9]]
    assert len(state["ranked"]) == 9
    assert state["ranking_admission_manifest"]["backfill"]["outcome"] == "initial_scoring_unhealthy"


def test_two_fresh_candidate_failures_not_treated_as_isolated(monkeypatch):
    calls, state = _stage(monkeypatch, initial=10, total=13, overrides={8: _INVALID, 9: _INVALID}, reuse=_valid_exact_hits(8))
    assert calls == [[8, 9]]
    assert state["ranking_admission_manifest"]["backfill"]["outcome"] == "initial_scoring_unhealthy"


def test_equal_bundled_caps_have_no_reserve_even_after_a_replaceable_failure(monkeypatch):
    calls, state = _stage(monkeypatch, initial=50, total=50, target=50, overrides={8: _INVALID})
    assert calls == [list(range(50))]
    assert len(state["ranked"]) == 49
    assert state["ranking_admission_manifest"]["backfill"] == {"budget": 1, "outcome": "no_remaining_candidates"}



@pytest.mark.parametrize("code", ["input_budget_exceeded", "mandatory_input_incomplete"])
@pytest.mark.parametrize("total", [1, 3])
def test_sole_local_rejection_without_reuse_only_backfills_when_overflow_exists(monkeypatch, code, total):
    failure = {"ai_score": None, "score_status": "unscored", "failure_code": code}
    calls, state = _stage(monkeypatch, initial=1, total=total, overrides={0: failure})
    if total > 1:
        assert calls == [[0], [1]]
        assert [row["run_job_id"] for row in state["ranked"]] == ["1"]
        assert state["ranking_admission_manifest"]["backfill"] == {"budget": 1, "outcome": "attempted"}
    else:
        assert calls == [[0]]
        assert state["ranked"] == []
        assert state["ranking_admission_manifest"]["backfill"] == {"budget": 1, "outcome": "no_remaining_candidates"}


@pytest.mark.parametrize("failure", [_INVALID, _TEMPORARY, _HARD])
def test_sole_nonlocal_failure_without_reuse_does_not_open_reserve(monkeypatch, failure):
    calls, state = _stage(monkeypatch, initial=1, total=3, overrides={0: failure})
    assert calls == [[0]]
    assert state["ranked"] == []
    assert state["ranking_admission_manifest"]["backfill"]["outcome"] == "initial_scoring_unhealthy"


def test_multiple_local_rejections_without_fresh_success_allow_one_probe(monkeypatch):
    failure = {"ai_score": None, "score_status": "unscored", "failure_code": "input_budget_exceeded"}
    calls, state = _stage(monkeypatch, initial=2, total=4, overrides={0: failure, 1: failure})
    assert calls == [[0, 1], [2]]
    assert [row["run_job_id"] for row in state["ranked"]] == ["2"]
    assert state["ranking_admission_manifest"]["backfill"] == {"budget": 1, "outcome": "attempted"}


def test_multiple_preflight_rejections_allow_only_one_probe_without_provider_health(monkeypatch):
    local = {"ai_score": None, "score_status": "unscored", "failure_code": "input_budget_exceeded"}
    calls, state = _stage(monkeypatch, initial=10, total=13, overrides={8: local, 9: local}, reuse=_valid_exact_hits(8))
    assert calls == [[8, 9], [10]]
    assert len(state["ranked"]) == 9
    assert state["ranking_admission_manifest"]["backfill"] == {"budget": 1, "outcome": "attempted"}


def test_preflight_rejections_do_not_dilute_successful_provider_attempts(monkeypatch):
    local = {"ai_score": None, "score_status": "unscored", "failure_code": "mandatory_input_incomplete"}
    calls, state = _stage(monkeypatch, initial=10, total=13, overrides={7: local, 8: local}, reuse=_valid_exact_hits(7))
    assert calls == [[7, 8, 9], [10]]
    assert state["ranking_admission_manifest"]["backfill"] == {"budget": 1, "outcome": "attempted"}


def test_local_rejection_does_not_excuse_a_provider_timeout(monkeypatch):
    local = {"ai_score": None, "score_status": "unscored", "failure_code": "input_budget_exceeded"}
    calls, state = _stage(monkeypatch, initial=10, total=13, overrides={8: local, 9: _TEMPORARY}, reuse=_valid_exact_hits(8))
    assert calls == [[8, 9]]
    assert state["ranking_admission_manifest"]["backfill"]["outcome"] == "initial_scoring_unhealthy"


def test_ranking_reuses_candidate_facts_fingerprint_across_initial_and_backfill(monkeypatch):
    from fitcv import ai_score

    checksum = ai_score.ranking_candidate_facts_fingerprint
    expected = checksum({})
    stage_hashes, fallback_hashes, dispatched = [], [], []
    prepare_ranking_job_input = pipeline_stage_runner.prepare_ranking_job_input

    def counted(profile):
        stage_hashes.append(profile)
        return checksum(profile)

    def counted_fallback(profile):
        fallback_hashes.append(profile)
        return checksum(profile)

    def prepare(job, *args, **kwargs):
        result = prepare_ranking_job_input(job, *args, **kwargs)
        dispatched.append(result["contract_metadata"]["canonical_checksums"]["candidate_facts_complete"])
        return result

    monkeypatch.setattr(pipeline_stage_runner, "ranking_candidate_facts_fingerprint", counted)
    monkeypatch.setattr(ai_score, "ranking_candidate_facts_fingerprint", counted_fallback)
    calls, _ = _stage(monkeypatch, overrides={1: _INVALID}, prepare=prepare)
    assert calls == [[0, 1, 2], [3]]
    assert len(stage_hashes) == 1
    assert not fallback_hashes
    assert dispatched == [expected] * 4
