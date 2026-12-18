"""Ranking safety and request reuse through the real request and scoring paths."""

from contextlib import nullcontext
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from fitcv import ai_score, pipeline_stage_runner as runner
from fitcv.runtime_routing import LlmRouting

_ROUTE = LlmRouting("openai_compatible", "https://invalid.example/v1", "responses", "test", 2.0)


class _Cancelled(RuntimeError):
    pass


def _jobs(count):
    return [
        {
            "run_job_id": f"job-{i}", "raw_job_fingerprint": f"source-{i}",
            "job_url": f"https://example.test/jobs/{i}", "title": f"SQL analyst {i}",
            "required_skills": ["SQL"],
        }
        for i in range(count)
    ]


def _stage(
    *, jobs, state, score, prefetch=None, fingerprint=None, cancel=None,
    rank=None, persist=None, reuse=None,
):
    return runner.execute_ranking_stage(
        run_id="offline-rank", state=state, shortlist=jobs,
        candidate_summary="", profile={"skills": ["SQL"]},
        config={"pipeline": {"ai_score_top_n": len(jobs)}}, final_top_n=len(jobs),
        reporter=None, pipeline_store=SimpleNamespace(store_final_ranking=persist or (lambda *_: None)),
        observe_span=lambda *a, **k: nullcontext(), set_span_attributes=lambda *_: None,
        cancellation_check=cancel, cancellation_error_cls=_Cancelled,
        ranking_ai_score_reuse_index={} if reuse is None else reuse,
        build_ai_score_input_fingerprint=fingerprint or ai_score.build_ai_score_input_fingerprint,
        extract_job_url=lambda job: job.get("job_url", ""), run_ai_scoring=score,
        build_ranking_features=lambda *_: [], rank_jobs=rank or (lambda *_a, **_kw: []),
        evidence_projection={"items": []}, resolve_llm_routing_callback=lambda *_a, **_kw: _ROUTE,
        prefetch_ranking_reuse=prefetch,
    )


def test_prefetch_and_dispatch_use_one_exact_request_per_job(monkeypatch):
    jobs = _jobs(3)
    # This optional compatibility field must not override the freshly prepared stage request.
    jobs[0]["ranking_input"] = {"job_requirements": "old input must not be sent"}
    prepared, packed, dispatched, prefetches = [], [], [], []
    original_prepare = runner.prepare_ranking_job_input
    original_request = ai_score.build_ranking_request

    def prepare(job, *args, **kwargs):
        prepared.append(job["run_job_id"])
        return original_prepare(job, *args, **kwargs)

    def pack(job, *args, **kwargs):
        result = original_request(job, *args, **kwargs)
        packed.append((job["run_job_id"], result["request"].prompt))
        return result

    def score_job(*, job, ranking_request, **_kwargs):
        assert prefetches and len(prefetches[0]) == len(jobs)
        dispatched.append((job["run_job_id"], ranking_request["request"].prompt))
        return {**job, "ai_score": 0.6, "score_status": "valid"}

    monkeypatch.setattr(runner, "prepare_ranking_job_input", prepare)
    monkeypatch.setattr(ai_score, "build_ranking_request", pack)
    monkeypatch.setattr(ai_score, "score_job", score_job)
    state = {}
    _stage(jobs=jobs, state=state, score=ai_score.run_ai_scoring, prefetch=prefetches.append)
    assert prepared == [job["run_job_id"] for job in jobs]
    assert len(packed) == len(dispatched) == len(jobs)
    assert packed == dispatched
    assert len(prefetches) == 1
    assert all("old input must not be sent" not in prompt for _, prompt in dispatched)
    assert prefetches[0] == [
        item["request_fingerprint"] for item in state["ranking_admission_manifest"]["rows"]
    ]


@pytest.mark.parametrize("observation", [False, True])
@pytest.mark.parametrize("concurrency", [1, 2])
def test_ranking_propagates_cancel_and_skips_waiting_scoring_jobs(monkeypatch, observation, concurrency):
    cancelled, gate = Event(), Lock()
    started, observed = [], []

    def check():
        if cancelled.is_set():
            raise _Cancelled("ranking cancelled")

    def execute(_request, *, cancellation_callback=None, **_kwargs):
        assert cancellation_callback is not None
        with gate:
            cancellation_callback()
            started.append("dispatched")
            cancelled.set()
        cancellation_callback()
        pytest.fail("cancellation callback returned")

    monkeypatch.setattr(ai_score, "execute_llm_task", execute)
    monkeypatch.setattr(ai_score, "get_stage_runtime_concurrency", lambda *_a, **_k: concurrency)
    with pytest.raises(_Cancelled, match="ranking cancelled"):
        ai_score.run_ai_scoring(
            _jobs(10), "candidate", {}, resolved_route=_ROUTE,
            runtime_observation_callback=observed.append if observation else None,
            cancellation_callback=check,
        )
    assert started == ["dispatched"]
    assert not observed


def test_cancellation_after_ranking_does_not_publish_results():
    cancelled = False
    state, written = {}, []

    def rank(*_a, **_kw):
        nonlocal cancelled
        cancelled = True
        return []

    with pytest.raises(_Cancelled, match="Cancelled during ranking"):
        _stage(
            jobs=_jobs(1), state=state,
            score=lambda batch, *_a, **_k: [{**batch[0], "ai_score": 0.6, "score_status": "valid"}],
            cancel=lambda: cancelled, rank=rank, persist=lambda *_: written.append(True),
        )
    assert not written
    assert "ranked" not in state
    assert "stage6_to_stage7_handoffs" not in state


def test_identityless_score_dispatches_its_prepared_request_after_cache_hits(monkeypatch):
    jobs = _jobs(3)
    jobs[1] = {
        "title": "Anonymous SQL analyst", "required_skills": ["SQL"],
        "ranking_input": {"job_requirements": "old input must not be sent"},
    }
    packed, dispatched, prefetched = [], [], []
    reuse, fingerprints = {}, []
    original_pack = ai_score.build_ranking_request

    def pack(job, *args, **kwargs):
        record = original_pack(job, *args, **kwargs)
        packed.append((job["title"], record["request"].prompt))
        return record

    def fingerprint(job, *args, **kwargs):
        record = ai_score.build_ai_score_input_fingerprint(job, *args, **kwargs)
        key = record["fingerprint"]
        fingerprints.append(key)
        if job is jobs[0]:
            reuse[key] = {"ai_score": 0.6, "score_status": "valid"}
        return record

    def score_job(*, job, ranking_request, **_kwargs):
        dispatched.append((job["title"], ranking_request["request"].prompt))
        return {"job_url": job.get("job_url", ""), "ai_score": 0.7, "score_status": "valid"}

    monkeypatch.setattr(ai_score, "build_ranking_request", pack)
    monkeypatch.setattr(ai_score, "score_job", score_job)
    state = {}
    _stage(
        jobs=jobs, state=state, score=ai_score.run_ai_scoring, prefetch=prefetched.append,
        fingerprint=fingerprint, reuse=reuse,
    )
    assert [title for title, _ in packed] == [job["title"] for job in jobs]
    assert dispatched == packed[1:]
    assert "Anonymous SQL analyst" in dispatched[0][1]
    assert "old input must not be sent" not in dispatched[0][1]
    assert prefetched == [[fingerprints[0], fingerprints[2]]]
    assert state["ranking_admission_manifest"]["counts"]["reused"] == 1


def test_identityless_jobs_keep_distinct_scores_and_admission_outcomes(monkeypatch):
    known = _jobs(1)[0]
    jobs = [
        {"title": "Anonymous SQL analyst", "required_skills": ["SQL"]},
        known,
        {"title": "Anonymous Python engineer", "required_skills": ["Python"]},
    ]
    reuse, fingerprints, prefetched = {}, [], []

    def fingerprint(job, *args, **kwargs):
        record = ai_score.build_ai_score_input_fingerprint(job, *args, **kwargs)
        fingerprints.append(record["fingerprint"])
        if job is known:
            reuse[record["fingerprint"]] = {"ai_score": 0.6, "score_status": "valid"}
        return record

    def score_job(*, job, **_kwargs):
        if job is jobs[0]:
            return {"job_url": "", "ai_score": None, "score_status": "unscored", "failure_code": "timeout"}
        assert job is jobs[2]
        return {"job_url": "", "ai_score": 0.79, "score_status": "valid"}

    monkeypatch.setattr(ai_score, "score_job", score_job)
    state = {}
    scores, _ = _stage(
        jobs=jobs, state=state, score=ai_score.run_ai_scoring,
        fingerprint=fingerprint, prefetch=prefetched.append, reuse=reuse,
    )
    assert [row["ai_score"] for row in scores] == [None, 0.6, 0.79]
    assert [row.get("ai_score_input_fingerprint") for row in scores] == [None, fingerprints[1], None]
    assert prefetched == [[fingerprints[1]]]
    assert all("_ranking_shortlist_position" not in row for row in scores)
    manifest = state["ranking_admission_manifest"]
    assert [
        (row["shortlist_position"], row["identity"], row["score_execution"], row.get("failure_code"))
        for row in manifest["rows"]
    ] == [
        (0, "", "failed", "timeout"),
        (1, "run:job-0", "reused", None),
        (2, "", "fresh", None),
    ]


def test_duplicate_identity_does_not_replace_prepared_score_metadata(monkeypatch):
    jobs = _jobs(2)
    jobs[1]["run_job_id"] = jobs[0]["run_job_id"]
    fingerprints = []

    def fingerprint(job, *args, **kwargs):
        record = ai_score.build_ai_score_input_fingerprint(job, *args, **kwargs)
        fingerprints.append(record["fingerprint"])
        return record

    def score_job(*, job, **_kwargs):
        return {"job_url": job["job_url"], "ai_score": 0.21 if job is jobs[0] else 0.79, "score_status": "valid"}

    monkeypatch.setattr(ai_score, "score_job", score_job)
    state = {}
    scores, _ = _stage(jobs=jobs, state=state, score=ai_score.run_ai_scoring, fingerprint=fingerprint)
    assert [row["ai_score"] for row in scores] == [0.21, 0.79]
    assert [row["raw_job_fingerprint"] for row in scores] == [job["raw_job_fingerprint"] for job in jobs]
    assert [row["ai_score_input_fingerprint"] for row in scores] == fingerprints
    assert [row["request_fingerprint"] for row in state["ranking_admission_manifest"]["rows"]] == fingerprints


def test_incomplete_custom_batch_never_guesses_anonymous_score_positions():
    known = _jobs(1)[0]
    jobs = [{"title": "Anonymous SQL"}, known, {"title": "Anonymous Python"}]
    state = {}

    def incomplete_score(_jobs, *_args, **_kwargs):
        return [
            {"job_url": known["job_url"], "ai_score": 0.6, "score_status": "valid"},
            {"job_url": "", "ai_score": 0.79, "score_status": "valid"},
        ]

    scores, _ = _stage(jobs=jobs, state=state, score=incomplete_score)
    assert [(row["job_url"], row["ai_score"]) for row in scores] == [(known["job_url"], 0.6)]
    assert [row.get("failure_code") for row in state["ranking_admission_manifest"]["rows"]] == [
        "score_result_unmatched", None, "score_result_unmatched",
    ]
