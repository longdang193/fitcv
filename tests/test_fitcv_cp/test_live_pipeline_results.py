"""Contract coverage from a pipeline boundary through SQLite to run-detail reads."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from fitcv.pipeline import _build_stage_progress_summary
from fitcv_cp import sqlite_store
from fitcv_cp.models import PipelineRun, RunStatus


def test_results_become_queryable_at_their_stage_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "live-results.sqlite"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(database))
    monkeypatch.setattr(sqlite_store, "get_backend_runtime", lambda: None)
    with sqlite_store._sqlite_connection(database) as conn:
        sqlite_store._ensure_control_plane_schema(conn)
    now = datetime.now(timezone.utc)
    run_id = "live-boundaries"
    raw_jobs = [
        {"title": "Engineer", "company": "Example", "job_url": "https://example.com/1"},
        {"title": "Analyst", "company": "Example", "job_url": "https://example.com/2"},
    ]
    run = PipelineRun(
        run_id=run_id,
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="jobs.json",
        config_path=".env.yaml",
        created_at=now,
    )
    bundle = sqlite_store.create_run_bundle(run, input_resource={}, jobs=raw_jobs)
    jobs = [
        {**raw, "run_job_id": job_id, "input_job_index": index}
        for index, (raw, job_id) in enumerate(zip(raw_jobs, bundle["run_job_ids"], strict=True))
    ]
    state = {"raw_jobs": jobs, "normalized": jobs}

    def persist(boundary: str):
        summary = _build_stage_progress_summary(
            run_id=run_id, last_completed_stage=boundary, state=state, profile={}, config={}
        )
        sqlite_store.persist_pipeline_snapshot(
            run_id, summary, run_status=RunStatus.RUNNING, snapshot_at=now,
            stage_delta="export_results" in summary,
        )
        return sqlite_store.get_run_detail(run_id)

    detail = persist("normalize")
    assert detail["progress"] == {"completed": 0, "total": 5}
    assert detail["default_results_stage"] == "enrichment"
    assert [row["status"] for row in detail["stages"]] == ["running"] + ["pending"] * 4
    assert all(row["started_at"] is None for row in detail["stages"][1:])

    first, second = jobs
    rank = {**first, "score_status": "valid", "ai_score": 0.9}
    for completed, visible, new_state, buckets in [
        ("enrich", "enrichment", {"enriched": jobs}, {"passed": 2, "rejected": 0}),
        ("rule_filter", "screening", {
            "passed_jobs": [first],
            "candidate_filter_rejected_jobs": [{**second, "reject_reasons": ["role_mismatch"]}],
        }, {"passed": 1, "rejected": 1}),
        ("shortlist", "shortlisting", {"raw_shortlist": [first], "shortlist": [first]}, {"passed": 1, "rejected": 0}),
        ("ranking", "ranking", {"ranking_inputs": [rank], "ranked": [rank]}, {"passed": 1, "rejected": 0}),
    ]:
        state.update(new_state)
        detail = persist(completed)
        assert detail["default_results_stage"] == visible
        stage = next(row for row in detail["stages"] if row["stage_id"] == visible)
        assert detail["progress"] == {"completed": stage["ordinal"], "total": 5}
        assert stage["status"] == "succeeded"
        assert stage["results_available"] is True
        assert stage["recomputed_counts"] == buckets
        assert detail["stages"][stage["ordinal"]]["status"] == "running"
        for future in detail["stages"][stage["ordinal"] :]:
            assert future["results_available"] is False
        results = sqlite_store.query_run_jobs(run_id, stage=visible, result_bucket="passed")
        assert results["total"] == len(results["items"]) == buckets["passed"]
