from __future__ import annotations

import datetime
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fitcv_cp import sqlite_store
from fitcv_cp.app import create_app
from fitcv_cp.models import PipelineRun, RunStatus


@pytest.fixture
def runs_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    database_path = tmp_path / "runs.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(database_path))
    sqlite_store.initialize_control_plane_database(
        database_path,
        tmp_path / "missing-candidate-profile.yaml",
    )
    return create_app(redis_url="redis://localhost:6379/0"), database_path


def _insert_run(run_id: str, *, status: RunStatus = RunStatus.QUEUED) -> PipelineRun:
    run = PipelineRun(
        run_id=run_id,
        status=status,
        triggered_by="test",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path="config",
        created_at=datetime.datetime.now(datetime.timezone.utc),
    )
    sqlite_store.insert_run(run)
    return run


def _insert_run_bundle(run: PipelineRun) -> str:
    return sqlite_store.create_run_bundle(
        run,
        input_resource={"candidate_profile_name": "Test", "candidate_profile_json": "{}"},
        jobs=[{"title": "Test job", "job_url": "https://example.test/job"}],
    )["run_job_ids"][0]


def _persist_unsupported_run_status(database_path: Path, run_id: str) -> None:
    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute(
            "UPDATE pipeline_runs SET backend_status='future_status' WHERE run_id=?",
            (run_id,),
        )


def test_query_runs_reports_unsupported_persisted_run_status(runs_app: Any) -> None:
    _app, database_path = runs_app
    run = _insert_run("run-invalid-status")
    _persist_unsupported_run_status(database_path, run.run_id)

    with pytest.raises(sqlite_store.UnsupportedPersistedRunValueError) as raised:
        sqlite_store.query_runs(view="all", date_range="all")

    assert raised.value.run_id == run.run_id
    assert raised.value.field == "pipeline_runs.backend_status"


def test_query_runs_reports_unsupported_persisted_job_stage_status(runs_app: Any) -> None:
    _app, database_path = runs_app
    run = PipelineRun(
        run_id="run-invalid-job-stage-status",
        status=RunStatus.AWAITING_CONTINUE,
        triggered_by="test",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path="config",
        created_at=datetime.datetime.now(datetime.timezone.utc),
    )
    run_job_id = _insert_run_bundle(run)
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "UPDATE run_jobs SET current_stage_id='screening' WHERE run_job_id=?",
            (run_job_id,),
        )
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute(
            "INSERT INTO run_job_stage_results(run_job_id, stage_id, status, evidence_json) "
            "VALUES (?, 'screening', 'future_status', '{}')",
            (run_job_id,),
        )

    with pytest.raises(sqlite_store.UnsupportedPersistedRunValueError) as raised:
        sqlite_store.query_runs(view="all", date_range="all")

    assert raised.value.run_id == run.run_id
    assert raised.value.field == "run_job_stage_results.status"


@pytest.mark.parametrize("invalid_value", ["run", "job_stage"])
def test_runs_list_returns_structured_error_for_unsupported_persisted_value(
    runs_app: Any,
    invalid_value: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app, database_path = runs_app
    if invalid_value == "run":
        run = _insert_run("http-invalid-run-status")
        _persist_unsupported_run_status(database_path, run.run_id)
    else:
        run = PipelineRun(
            run_id="http-invalid-job-stage-status",
            status=RunStatus.AWAITING_CONTINUE,
            triggered_by="test",
            trigger_source="test",
            jobs_path="jobs.json",
            config_path="config",
            created_at=datetime.datetime.now(datetime.timezone.utc),
        )
        run_job_id = _insert_run_bundle(run)
        with sqlite3.connect(database_path) as connection:
            connection.execute(
                "UPDATE run_jobs SET current_stage_id='screening' WHERE run_job_id=?",
                (run_job_id,),
            )
            connection.execute("PRAGMA ignore_check_constraints = ON")
            connection.execute(
                "INSERT INTO run_job_stage_results(run_job_id, stage_id, status, evidence_json) "
                "VALUES (?, 'screening', 'future_status', '{}')",
                (run_job_id,),
            )

    response = TestClient(app, raise_server_exceptions=False).get(
        "/runs?view=all&date_range=all"
    )

    assert response.status_code == 500
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"]["code"] == "run_data_invalid"
    assert response.json()["error"]["retryable"] is False
    assert "data" not in response.json()
    assert "future_status" not in response.text
    with sqlite3.connect(database_path) as connection:
        persisted_value = (
            connection.execute(
                "SELECT backend_status FROM pipeline_runs WHERE run_id=?",
                (run.run_id,),
            ).fetchone()[0]
            if invalid_value == "run"
            else connection.execute(
                "SELECT r.status FROM run_job_stage_results r "
                "JOIN run_jobs j ON j.run_job_id=r.run_job_id "
                "WHERE j.run_id=?",
                (run.run_id,),
            ).fetchone()[0]
        )
    assert persisted_value == "future_status"
    field = (
        "pipeline_runs.backend_status"
        if invalid_value == "run"
        else "run_job_stage_results.status"
    )
    assert f"run_id={run.run_id}" in caplog.text
    assert f"field={field}" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text
    assert "future_status" not in caplog.text


def test_runs_list_reports_unexpected_reconciliation_failure(
    runs_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app, _database_path = runs_app
    run = _insert_run("run-reconciliation-failure")
    sqlite_store.update_run_queue_job_id(run.run_id, "queue-reconcile-failure")
    monkeypatch.setattr("fitcv_cp.app.get_queue_job_status", lambda *_args, **_kwargs: "failed")

    def fail_reconciliation(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("unexpected reconciliation failure")

    monkeypatch.setattr("fitcv_cp.app.update_run_status", fail_reconciliation)
    response = TestClient(app, raise_server_exceptions=False).get(
        "/runs?view=all&date_range=all"
    )

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "run_reconciliation_failed"
    assert response.json()["error"]["retryable"] is False
    assert "unexpected reconciliation failure" not in response.text
    assert f"run_id={run.run_id}" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text
    persisted = sqlite_store.get_run(run.run_id)
    assert persisted is not None
    assert persisted.status is RunStatus.QUEUED


def test_runs_list_keeps_sqlite_failures_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(redis_url="redis://localhost:6379/0")

    class BrokenRunStore:
        @staticmethod
        def query_runs(**_kwargs: object) -> None:
            raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("fitcv_cp.app._resolve_run_store", lambda: BrokenRunStore())
    response = TestClient(app, raise_server_exceptions=False).get("/runs")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "run_storage_unavailable"
    assert response.json()["error"]["retryable"] is True
    assert "data" not in response.json()
    assert "database is locked" not in response.text


def test_runs_list_keeps_reconciliation_sqlite_failures_retryable(
    runs_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _database_path = runs_app
    run = _insert_run("run-reconciliation-storage-failure")
    sqlite_store.update_run_queue_job_id(run.run_id, "queue-reconcile-storage-failure")
    monkeypatch.setattr("fitcv_cp.app.get_queue_job_status", lambda *_args, **_kwargs: "failed")

    def fail_persist(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("fitcv_cp.app.update_run_status", fail_persist)
    response = TestClient(app, raise_server_exceptions=False).get("/runs?view=all&date_range=all")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "run_storage_unavailable"
    assert response.json()["error"]["retryable"] is True
    assert "data" not in response.json()
    persisted = sqlite_store.get_run(run.run_id)
    assert persisted is not None
    assert persisted.status is RunStatus.QUEUED
