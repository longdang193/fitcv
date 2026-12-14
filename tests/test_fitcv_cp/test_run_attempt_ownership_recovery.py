"""@meta
type: test
scope: integration
domain: run_orchestration
covers:
  - fitcv_cp.worker_job renewable attempt ownership and fencing
  - fitcv_cp.reconciler quiet-active, expired, uncertain, disconnected-queue, lost-ownership, and duplicate-execution semantics
  - fitcv_cp.sqlite_store run_attempts durable ownership storage
excludes:
  - live Redis / external LLM providers
tags:
  - fast
  - ci-safe
"""

from __future__ import annotations

import datetime
import json
import sqlite3
import threading
import time
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from fitcv_cp import run_attempt_store, sqlite_store
from fitcv_cp.backend_runtime import set_backend_runtime
from fitcv_cp.models import PipelineRun, RunEvent, RunStatus
from fitcv_cp.reconciler import (
    QueueProbeResult,
    probe_queue_job_state,
    reconcile_abandoned_attempts,
)
from fitcv_cp.retry_settings import RetrySettings
from fitcv_cp.run_artifact_contracts import run_attempt_payload_v1
from fitcv_cp.store import ControlPlaneStore
from fitcv_cp.worker_job import execute_pipeline_run


@pytest.fixture(autouse=True)
def _isolated_sqlite_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    set_backend_runtime(None)
    db_path = tmp_path / "attempt-ownership.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    sqlite_store.startup_control_plane_database(
        db_path, tmp_path / "missing-candidate-profile.yaml"
    )
    yield db_path
    set_backend_runtime(None)


def _retry_settings(
    *,
    maximum_attempts: int = 3,
    initial_backoff_seconds: int = 0,
    lease_seconds: float | int = 60,
) -> RetrySettings:
    return RetrySettings(
        maximum_attempts=maximum_attempts,
        initial_backoff_seconds=initial_backoff_seconds,
        lease_seconds=lease_seconds,  # type: ignore[arg-type]
        reconciler_interval_seconds=30,
        error_detail_limit=2048,
    )


@pytest.fixture
def _tiny_jobs_file(tmp_path: Path) -> str:
    jobs_file = tmp_path / "tiny-jobs.json"
    jobs_file.write_text(
        json.dumps(
            [
                {
                    "title": "Data Engineer",
                    "company": "Example",
                    "job_url": "https://example.test/jobs/1",
                    "description": "Python and SQL pipelines.",
                }
            ]
        ),
        encoding="utf-8",
    )
    return str(jobs_file)


def _insert_test_run(
    run_id: str,
    *,
    status: RunStatus = RunStatus.QUEUED,
    queue_job_id: str | None = None,
    created_at: datetime.datetime | None = None,
    jobs_path: str = "data/jobs.json",
) -> PipelineRun:
    now = created_at or datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id=run_id,
        status=status,
        triggered_by="tester",
        trigger_source="test",
        jobs_path=jobs_path,
        config_path=".env.yaml",
        created_at=now,
        started_at=now if status == RunStatus.RUNNING else None,
        queue_job_id=queue_job_id,
    )
    sqlite_store.insert_run(run)
    return run


class _NoopDeliveryLoop:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def start(self) -> "_NoopDeliveryLoop":
        return self

    def stop(self, *args, **kwargs) -> None:
        pass


def test_sqlite_store_facade_exports_run_attempt_persistence() -> None:
    assert sqlite_store.claim_run_attempt is run_attempt_store.claim_run_attempt
    assert sqlite_store.renew_run_attempt_lease is run_attempt_store.renew_run_attempt_lease
    assert sqlite_store.verify_run_attempt_ownership is run_attempt_store.verify_run_attempt_ownership
    assert sqlite_store.release_run_attempt is run_attempt_store.release_run_attempt
    assert sqlite_store.list_run_attempts is run_attempt_store.list_run_attempts


def test_sqlite_run_attempts_claim_renew_and_prevent_dual_active_owners(
    _isolated_sqlite_db: Path,
) -> None:
    now = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)
    claim_a = sqlite_store.claim_run_attempt(
        run_id="run-1",
        attempt_id="a1",
        owner_token="tok-1",
        worker_id="host:101",
        worker_pid=101,
        queue_job_id="rq-1",
        lease_seconds=30,
        now=now,
        database_path=_isolated_sqlite_db,
    )
    assert claim_a["claimed"] is True
    assert claim_a["attempt"]["status"] == "running"
    assert claim_a["attempt"]["renewal_count"] == 0

    # Idempotent re-claim by same owner succeeds.
    reclaim_a = sqlite_store.claim_run_attempt(
        run_id="run-1",
        attempt_id="a1",
        owner_token="tok-1",
        worker_id="host:101",
        lease_seconds=30,
        now=now,
        database_path=_isolated_sqlite_db,
    )
    assert reclaim_a["claimed"] is True
    assert reclaim_a["reason"] == "reclaimed"

    # Second worker attempt on the same run is blocked while a1 is active.
    claim_b = sqlite_store.claim_run_attempt(
        run_id="run-1",
        attempt_id="a2",
        owner_token="tok-2",
        worker_id="host:102",
        worker_pid=102,
        queue_job_id="rq-2",
        lease_seconds=30,
        now=now + datetime.timedelta(seconds=1),
        database_path=_isolated_sqlite_db,
    )
    assert claim_b["claimed"] is False
    assert claim_b["reason"] == "active_owner_exists"
    assert claim_b["active_attempt"]["attempt_id"] == "a1"

    # Renewing with matching owner_token advances heartbeat, lease_expires_at, and count.
    renew_res = sqlite_store.renew_run_attempt_lease(
        run_id="run-1",
        attempt_id="a1",
        owner_token="tok-1",
        lease_seconds=30,
        now=now + datetime.timedelta(seconds=10),
        database_path=_isolated_sqlite_db,
    )
    assert renew_res["renewed"] is True
    assert renew_res["ownership_lost"] is False
    assert renew_res["attempt"]["renewal_count"] == 1
    assert renew_res["attempt"]["heartbeat_at"] == (now + datetime.timedelta(seconds=10)).isoformat()

    # Wrong owner_token cannot renew or release.
    wrong_renew = sqlite_store.renew_run_attempt_lease(
        run_id="run-1",
        attempt_id="a1",
        owner_token="wrong-tok",
        lease_seconds=30,
        now=now + datetime.timedelta(seconds=12),
        database_path=_isolated_sqlite_db,
    )
    assert wrong_renew["renewed"] is False
    assert wrong_renew["ownership_lost"] is True
    assert wrong_renew["reason"] == "owner_token_mismatch"

    # Reconciler refuses to abandon while lease is not expired.
    not_expired = sqlite_store.reconcile_abandon_run_attempt(
        run_id="run-1",
        attempt_id="a1",
        now=now + datetime.timedelta(seconds=20),
        require_expired=True,
        database_path=_isolated_sqlite_db,
    )
    assert not_expired["transitioned"] is False
    assert not_expired["reason"] == "lease_not_expired"


def test_quiet_active_worker_renews_liveness_independently_and_stays_alive(
    _isolated_sqlite_db: Path,
    _tiny_jobs_file: str,
) -> None:
    run_id = "run-quiet-active"
    _insert_test_run(run_id, status=RunStatus.QUEUED, queue_job_id="rq-quiet-1", jobs_path=_tiny_jobs_file)
    entered_pipeline = threading.Event()
    release_pipeline = threading.Event()
    reconcile_results: list = []

    def _quiet_slow_pipeline(**kwargs):
        _ = kwargs
        entered_pipeline.set()
        # Quiet phase: no events emitted and no cancellation_check calls for 0.8s,
        # exceeding the 0.35s lease window. Background heartbeat must keep it alive.
        assert release_pipeline.wait(timeout=5.0)
        return {
            "run_id": run_id,
            "total_jobs": 1,
            "passed_filter": 1,
            "ranked": 1,
            "cvs_generated": 0,
        }

    with (
        patch("fitcv_cp.reporter.ProcessEventDeliveryLoop", _NoopDeliveryLoop),
        patch(
            "fitcv_cp.retry_settings.get_run_retry_settings",
            return_value=_retry_settings(lease_seconds=0.35),
        ),
        patch("fitcv_cp.worker_job.run_pipeline", side_effect=_quiet_slow_pipeline),
        patch("fitcv_cp.worker_job.persist_terminal_run_artifact_mirror"),
    ):
        worker_thread = threading.Thread(
            target=execute_pipeline_run,
            kwargs={
                "run_id": run_id,
                "jobs_path": _tiny_jobs_file,
                "config_path": ".env.yaml",
                "attempt_id": "attempt-quiet-1",
                "queue_job_id": "rq-quiet-1",
            },
        )
        worker_thread.start()
        assert entered_pipeline.wait(timeout=5.0)

        # Wait past initial 0.35s lease so background heartbeat must have renewed it.
        time.sleep(0.65)
        store = ControlPlaneStore()
        summary = reconcile_abandoned_attempts(
            store,
            now=datetime.datetime.now(datetime.timezone.utc),
            queue_probe=lambda _job_id: QueueProbeResult(state="active", raw_status="started"),
        )
        reconcile_results.append(summary)
        release_pipeline.set()
        worker_thread.join(timeout=5.0)

    assert len(reconcile_results) == 1
    summary = reconcile_results[0]
    assert summary.quiet_active_attempts == 1
    assert summary.abandoned_attempts == 0
    assert summary.requeued_attempts == 0
    assert summary.terminal_failed_runs == 0

    final_run = sqlite_store.get_run(run_id)
    assert final_run is not None
    assert final_run.status is RunStatus.SUCCEEDED

    attempts = sqlite_store.list_run_attempts(run_id, database_path=_isolated_sqlite_db)
    assert len(attempts) == 1
    assert attempts[0]["status"] == "succeeded"
    assert attempts[0]["renewal_count"] >= 1
    assert attempts[0]["liveness_source"] == "worker_heartbeat"

    # Console event stream was not spammed with heartbeat renewal events.
    renewal_events = [
        ev
        for ev in sqlite_store.get_events(run_id)
        if ev.stage == "run_attempt" and "renewed" in ev.message.lower()
    ]
    assert renewal_events == []


def test_reconciler_recovers_expired_attempt_only_when_queue_confirms_no_worker(
    _isolated_sqlite_db: Path,
) -> None:
    now = datetime.datetime(2026, 12, 13, 12, 30, tzinfo=datetime.timezone.utc)
    run_id = "run-expired-1"
    _insert_test_run(run_id, status=RunStatus.RUNNING, queue_job_id="rq-dead-1", created_at=now)
    sqlite_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="a-expired-1",
        owner_token="tok-exp-1",
        worker_id="host:201",
        worker_pid=201,
        queue_job_id="rq-dead-1",
        lease_seconds=60,
        now=now - datetime.timedelta(minutes=5),
        database_path=_isolated_sqlite_db,
    )

    store = ControlPlaneStore()
    with (
        patch("fitcv_cp.reconciler.get_run_retry_settings", return_value=_retry_settings(maximum_attempts=3)),
        patch(
            "fitcv_cp.reconciler.enqueue_run_with_job_id",
            return_value=(run_id, "retry-run-expired-1-a-expired-1"),
        ) as enqueue_mock,
    ):
        summary = reconcile_abandoned_attempts(
            store,
            now=now,
            queue_probe=lambda _job_id: QueueProbeResult(state="terminal", raw_status="failed"),
        )

    assert summary.abandoned_attempts == 1
    assert summary.requeued_attempts == 1
    assert summary.terminal_failed_runs == 0
    enqueue_mock.assert_called_once()

    updated_run = sqlite_store.get_run(run_id)
    assert updated_run is not None
    assert updated_run.status is RunStatus.QUEUED
    assert updated_run.queue_job_id == "retry-run-expired-1-a-expired-1"

    attempts = sqlite_store.list_run_attempts(run_id, database_path=_isolated_sqlite_db)
    assert attempts[0]["status"] == "abandoned"


def test_failure_intent_write_is_fenced_by_attempt_run_token_and_running_status(
    _isolated_sqlite_db: Path,
) -> None:
    now = datetime.datetime(2026, 12, 14, 12, 0, tzinfo=datetime.timezone.utc)
    run_id = "run-failure-intent-fence"
    _insert_test_run(run_id, status=RunStatus.RUNNING, created_at=now)
    run_attempt_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="attempt-failure-intent-fence",
        owner_token="owner-current",
        worker_id="host:301",
        now=now,
        database_path=_isolated_sqlite_db,
    )

    recorded = run_attempt_store.record_run_attempt_failure_intent(
        run_id=run_id,
        attempt_id="attempt-failure-intent-fence",
        owner_token="owner-current",
        diagnostic_message=json.dumps({"error_summary": "boom"}),
        now=now,
        database_path=_isolated_sqlite_db,
    )
    assert recorded["recorded"] is True

    with sqlite3.connect(_isolated_sqlite_db) as conn:
        conn.execute(
            "UPDATE run_attempts SET owner_token = ? WHERE attempt_id = ?",
            ("owner-replacement", "attempt-failure-intent-fence"),
        )
        conn.commit()
    stale_write = run_attempt_store.record_run_attempt_failure_intent(
        run_id=run_id,
        attempt_id="attempt-failure-intent-fence",
        owner_token="owner-current",
        diagnostic_message=json.dumps({"error_summary": "stale"}),
        now=now,
        database_path=_isolated_sqlite_db,
    )
    assert stale_write["recorded"] is False
    attempt = sqlite_store.list_run_attempts(run_id, database_path=_isolated_sqlite_db)[0]
    assert attempt["owner_token"] == "owner-replacement"
    assert json.loads(attempt["last_diagnostic_message"])["error_summary"] == "boom"


def test_durable_failure_intent_reconciles_once_after_owner_exit(
    _isolated_sqlite_db: Path,
) -> None:
    now = datetime.datetime(2026, 12, 14, 12, 10, tzinfo=datetime.timezone.utc)
    run_id = "run-failure-intent-recovery"
    _insert_test_run(run_id, status=RunStatus.RUNNING, queue_job_id="rq-failed-intent", created_at=now)
    run_attempt_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="attempt-failure-intent-recovery",
        owner_token="owner-failure-intent",
        worker_id="host:302",
        queue_job_id="rq-failed-intent",
        lease_seconds=60,
        now=now - datetime.timedelta(minutes=5),
        database_path=_isolated_sqlite_db,
    )
    run_attempt_store.record_run_attempt_failure_intent(
        run_id=run_id,
        attempt_id="attempt-failure-intent-recovery",
        owner_token="owner-failure-intent",
        diagnostic_message=json.dumps({
            "attempt_id": "attempt-failure-intent-recovery",
            "queue_job_id": "rq-failed-intent",
            "error_classification": "permanent",
            "error_summary": "worker exploded",
        }),
        now=now - datetime.timedelta(minutes=4),
        database_path=_isolated_sqlite_db,
    )
    store = ControlPlaneStore()
    probe = lambda _job_id: QueueProbeResult(state="terminal", raw_status="failed")

    summary = reconcile_abandoned_attempts(store, now=now, queue_probe=probe)
    assert summary.terminal_failed_runs == 1
    assert summary.requeued_attempts == 0
    run = sqlite_store.get_run(run_id)
    assert run is not None and run.status is RunStatus.FAILED
    attempt = sqlite_store.list_run_attempts(run_id, database_path=_isolated_sqlite_db)[0]
    assert attempt["status"] == "failed"
    assert attempt["last_diagnostic_code"] == "worker_failure_intent_finalized"

    second = reconcile_abandoned_attempts(store, now=now, queue_probe=probe)
    assert second.terminal_failed_runs == 0
    assert second.requeued_attempts == 0
    events = [event for event in store.get_events(run_id) if event.message == "Run attempt failure finalized after owner exit"]
    assert len(events) == 1


def test_failure_intent_finalization_persistence_failure_is_retryable(
    _isolated_sqlite_db: Path,
) -> None:
    now = datetime.datetime(2026, 12, 14, 12, 20, tzinfo=datetime.timezone.utc)
    run_id = "run-failure-intent-finalize-retry"
    _insert_test_run(run_id, status=RunStatus.RUNNING, queue_job_id="rq-failed-retry", created_at=now)
    run_attempt_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="attempt-failure-intent-retry",
        owner_token="owner-retry",
        worker_id="host:303",
        queue_job_id="rq-failed-retry",
        lease_seconds=60,
        now=now - datetime.timedelta(minutes=5),
        database_path=_isolated_sqlite_db,
    )
    run_attempt_store.record_run_attempt_failure_intent(
        run_id=run_id,
        attempt_id="attempt-failure-intent-retry",
        owner_token="owner-retry",
        diagnostic_message=json.dumps({"error_summary": "retry me"}),
        now=now - datetime.timedelta(minutes=4),
        database_path=_isolated_sqlite_db,
    )
    store = ControlPlaneStore()
    probe = lambda _job_id: QueueProbeResult(state="terminal", raw_status="failed")
    real_finalize = sqlite_store.finalize_run_attempt_failure
    with patch(
        "fitcv_cp.reconciler.sqlite_store.finalize_run_attempt_failure",
        return_value={"persistence_status": "degraded", "degradation_reason": "injected"},
    ):
        first = reconcile_abandoned_attempts(store, now=now, queue_probe=probe)
    assert first.terminal_failed_runs == 0
    run = sqlite_store.get_run(run_id)
    assert run is not None and run.status is RunStatus.RUNNING
    assert sqlite_store.list_run_attempts(run_id, database_path=_isolated_sqlite_db)[0]["status"] == "running"

    with patch("fitcv_cp.reconciler.sqlite_store.finalize_run_attempt_failure", side_effect=real_finalize):
        retried = reconcile_abandoned_attempts(store, now=now, queue_probe=probe)
    assert retried.terminal_failed_runs == 1
    run = sqlite_store.get_run(run_id)
    assert run is not None and run.status is RunStatus.FAILED
    assert sqlite_store.list_run_attempts(run_id, database_path=_isolated_sqlite_db)[0]["status"] == "failed"


def test_reconciler_preserves_uncertain_attempts_and_records_retryable_diagnostic(
    _isolated_sqlite_db: Path,
) -> None:
    now = datetime.datetime(2026, 12, 13, 12, 40, tzinfo=datetime.timezone.utc)
    run_id = "run-uncertain-1"
    _insert_test_run(run_id, status=RunStatus.RUNNING, queue_job_id="rq-active-1", created_at=now)
    sqlite_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="a-uncertain-1",
        owner_token="tok-unc-1",
        worker_id="host:301",
        worker_pid=301,
        queue_job_id="rq-active-1",
        lease_seconds=60,
        now=now - datetime.timedelta(minutes=5),
        database_path=_isolated_sqlite_db,
    )

    store = ControlPlaneStore()
    with (
        patch("fitcv_cp.reconciler.get_run_retry_settings", return_value=_retry_settings(maximum_attempts=3)),
        patch("fitcv_cp.reconciler.enqueue_run_with_job_id") as enqueue_mock,
    ):
        first = reconcile_abandoned_attempts(
            store,
            now=now,
            queue_probe=lambda _job_id: QueueProbeResult(state="active", raw_status="started"),
        )
        second = reconcile_abandoned_attempts(
            store,
            now=now + datetime.timedelta(seconds=30),
            queue_probe=lambda _job_id: QueueProbeResult(state="active", raw_status="started"),
        )

    assert first.uncertain_attempts == 1
    assert first.abandoned_attempts == 0
    assert first.requeued_attempts == 0
    assert second.uncertain_attempts == 1
    enqueue_mock.assert_not_called()

    preserved = sqlite_store.get_run(run_id)
    assert preserved is not None
    assert preserved.status is RunStatus.RUNNING

    attempts = sqlite_store.list_run_attempts(run_id, database_path=_isolated_sqlite_db)
    assert attempts[0]["status"] == "running"
    assert attempts[0]["last_diagnostic_code"] == "queue_job_still_active"

    # Diagnostic event is recorded once (deduplicated across repeated ticks).
    diag_events = [
        ev for ev in sqlite_store.get_events(run_id) if ev.stage == "run_reconcile_diagnostic"
    ]
    assert len(diag_events) == 1
    diag_payload = json.loads(diag_events[0].payload_json or "{}")
    assert diag_payload["diagnostic_code"] == "queue_job_still_active"
    assert diag_payload["retryable"] is True


def test_probe_queue_job_state_distinguishes_disconnected_missing_and_inline() -> None:
    # Inline job missing in another PID is uncertain, not missing.
    inline_other_pid = probe_queue_job_state("inline-other-123", worker_pid=999999999)
    assert inline_other_pid.state == "uncertain"

    # Redis ConnectionError yields disconnected, never missing.
    fake_redis = types.SimpleNamespace(
        from_url=lambda _url: object(),
        exceptions=types.SimpleNamespace(RedisError=RuntimeError),
    )

    class _NoSuchJobError(Exception):
        pass

    fake_rq_exceptions = types.SimpleNamespace(NoSuchJobError=_NoSuchJobError)
    fake_rq_job_disconnected = types.SimpleNamespace(
        Job=types.SimpleNamespace(
            fetch=MagicMock(side_effect=ConnectionError("redis down"))
        )
    )
    with patch.dict(
        "sys.modules",
        {
            "redis": fake_redis,
            "rq.exceptions": fake_rq_exceptions,
            "rq.job": fake_rq_job_disconnected,
        },
    ):
        disconnected = probe_queue_job_state("rq-job-1", redis_url="redis://localhost:6379/0")
    assert disconnected.state == "disconnected"

    fake_rq_job_missing = types.SimpleNamespace(
        Job=types.SimpleNamespace(
            fetch=MagicMock(side_effect=_NoSuchJobError("missing"))
        )
    )
    with patch.dict(
        "sys.modules",
        {
            "redis": fake_redis,
            "rq.exceptions": fake_rq_exceptions,
            "rq.job": fake_rq_job_missing,
        },
    ):
        missing = probe_queue_job_state("rq-job-1", redis_url="redis://localhost:6379/0")
    assert missing.state == "missing"


def test_probe_queue_job_state_reads_process_local_status_for_bound_run_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv_cp import queue as queue_module

    queue_job_id = "run:b76b16ea-348a-4903-8617-d398041d92f9"
    monkeypatch.setitem(queue_module._INLINE_JOB_STATUS, queue_job_id, "finished")

    result = probe_queue_job_state(queue_job_id, worker_pid=__import__("os").getpid())

    assert result.state == "terminal"
    assert result.raw_status == "finished"


def test_reconciler_preserves_state_on_disconnected_queue_then_recovers_on_reconnect(
    _isolated_sqlite_db: Path,
) -> None:
    now = datetime.datetime(2026, 12, 13, 12, 50, tzinfo=datetime.timezone.utc)
    run_id = "run-disconnected-1"
    _insert_test_run(run_id, status=RunStatus.RUNNING, queue_job_id="rq-disc-1", created_at=now)
    sqlite_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="a-disc-1",
        owner_token="tok-disc-1",
        worker_id="host:401",
        worker_pid=401,
        queue_job_id="rq-disc-1",
        lease_seconds=60,
        now=now - datetime.timedelta(minutes=5),
        database_path=_isolated_sqlite_db,
    )

    store = ControlPlaneStore()
    with (
        patch("fitcv_cp.reconciler.get_run_retry_settings", return_value=_retry_settings(maximum_attempts=3)),
        patch(
            "fitcv_cp.reconciler.enqueue_run_with_job_id",
            return_value=(run_id, "retry-run-disconnected-1-a-disc-1"),
        ) as enqueue_mock,
    ):
        disconnected_summary = reconcile_abandoned_attempts(
            store,
            now=now,
            queue_probe=lambda _job_id: QueueProbeResult(
                state="disconnected",
                raw_status="disconnected",
                detail="redis connection refused",
            ),
        )
        assert disconnected_summary.disconnected_queue_attempts == 1
        assert disconnected_summary.abandoned_attempts == 0
        assert disconnected_summary.requeued_attempts == 0
        enqueue_mock.assert_not_called()
        assert sqlite_store.get_run(run_id).status is RunStatus.RUNNING

        diag_events = [
            ev for ev in sqlite_store.get_events(run_id) if ev.stage == "run_reconcile_diagnostic"
        ]
        assert len(diag_events) == 1
        assert json.loads(diag_events[0].payload_json or "{}")["diagnostic_code"] == "queue_disconnected"

        # Once queue reconnects and reports missing job, recovery executes once.
        reconnected_summary = reconcile_abandoned_attempts(
            store,
            now=now + datetime.timedelta(seconds=30),
            queue_probe=lambda _job_id: QueueProbeResult(state="missing", raw_status="missing"),
        )
        assert reconnected_summary.abandoned_attempts == 1
        assert reconnected_summary.requeued_attempts == 1
        enqueue_mock.assert_called_once()
        assert sqlite_store.get_run(run_id).status is RunStatus.QUEUED


def test_worker_fences_and_aborts_cleanly_after_lost_ownership(
    _isolated_sqlite_db: Path,
    _tiny_jobs_file: str,
) -> None:
    run_id = "run-lost-owner-1"
    _insert_test_run(run_id, status=RunStatus.QUEUED, queue_job_id="rq-lost-1", jobs_path=_tiny_jobs_file)

    def _pipeline_losing_ownership(**kwargs):
        cancellation_check = kwargs["cancellation_check"]
        # Simulate external abandonment while worker is paused/slow, then
        # a replacement attempt claiming the run.
        with sqlite3.connect(_isolated_sqlite_db) as conn:
            conn.execute(
                "UPDATE run_attempts SET status='abandoned', updated_at='2026-12-13T12:55:00+00:00' "
                "WHERE attempt_id='attempt-stale-1'"
            )
            conn.commit()
        sqlite_store.claim_run_attempt(
            run_id=run_id,
            attempt_id="attempt-replacement-2",
            owner_token="tok-replacement-2",
            worker_id="host:502",
            worker_pid=502,
            queue_job_id="rq-lost-2",
            lease_seconds=120,
            database_path=_isolated_sqlite_db,
        )
        sqlite_store.update_run_status(run_id, RunStatus.QUEUED, error_message="requeued_after_abandoned_attempt")
        # Next cooperative check must raise AttemptOwnershipLostError (not return True -> Cancelled).
        cancellation_check()
        return {"run_id": run_id, "total_jobs": 1, "passed_filter": 1, "ranked": 1, "cvs_generated": 0}

    with (
        patch("fitcv_cp.reporter.ProcessEventDeliveryLoop", _NoopDeliveryLoop),
        patch("fitcv_cp.retry_settings.get_run_retry_settings", return_value=_retry_settings(lease_seconds=60)),
        patch("fitcv_cp.worker_job.run_pipeline", side_effect=_pipeline_losing_ownership),
        patch("fitcv_cp.worker_job.persist_terminal_run_artifact_mirror"),
    ):
        execute_pipeline_run(
            run_id=run_id,
            jobs_path=_tiny_jobs_file,
            config_path=".env.yaml",
            attempt_id="attempt-stale-1",
            queue_job_id="rq-lost-1",
        )

    # Replacement attempt remains active and stale worker did not mark run SUCCEEDED/FAILED/CANCELLED.
    refreshed = sqlite_store.get_run(run_id)
    assert refreshed is not None
    assert refreshed.status is RunStatus.QUEUED

    attempts = sqlite_store.list_run_attempts(run_id, database_path=_isolated_sqlite_db)
    by_id = {a["attempt_id"]: a for a in attempts}
    assert by_id["attempt-stale-1"]["status"] == "abandoned"
    assert by_id["attempt-replacement-2"]["status"] == "running"

    lost_events = [
        ev for ev in sqlite_store.get_events(run_id) if ev.stage == "run_attempt_ownership_lost"
    ]
    assert len(lost_events) == 1


def test_reconciler_recovers_lost_ownership_without_double_requeuing_queued_retry(
    _isolated_sqlite_db: Path,
) -> None:
    now = datetime.datetime(2026, 12, 13, 13, 0, tzinfo=datetime.timezone.utc)
    run_id = "run-lost-reconcile"
    _insert_test_run(run_id, status=RunStatus.RUNNING, queue_job_id="rq-gone-1", created_at=now)
    sqlite_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="a-released-1",
        owner_token="tok-rel-1",
        worker_id="host:601",
        worker_pid=601,
        queue_job_id="rq-gone-1",
        lease_seconds=60,
        now=now - datetime.timedelta(minutes=2),
        database_path=_isolated_sqlite_db,
    )
    sqlite_store.release_run_attempt(
        run_id=run_id,
        attempt_id="a-released-1",
        owner_token="tok-rel-1",
        status="paused",
        now=now - datetime.timedelta(minutes=1),
        database_path=_isolated_sqlite_db,
    )

    store = ControlPlaneStore()
    with (
        patch("fitcv_cp.reconciler.get_run_retry_settings", return_value=_retry_settings(maximum_attempts=3)),
        patch(
            "fitcv_cp.reconciler.enqueue_run_with_job_id",
            return_value=(run_id, "retry-run-lost-reconcile-a-released-1"),
        ) as enqueue_mock,
    ):
        recovered = reconcile_abandoned_attempts(
            store,
            now=now,
            queue_probe=lambda _job_id: QueueProbeResult(state="missing", raw_status="missing"),
        )
        assert recovered.lost_ownership_attempts == 1
        assert recovered.requeued_attempts == 1
        enqueue_mock.assert_called_once()

        # On next tick while run is QUEUED and its stable retry job is active, do not double-requeue.
        second = reconcile_abandoned_attempts(
            store,
            now=now + datetime.timedelta(seconds=10),
            queue_probe=lambda _job_id: QueueProbeResult(state="active", raw_status="queued"),
        )
        assert second.requeued_attempts == 0
        enqueue_mock.assert_called_once()


def test_concurrent_duplicate_worker_execution_is_prevented(
    _isolated_sqlite_db: Path,
    _tiny_jobs_file: str,
) -> None:
    run_id = "run-dup-exec-1"
    _insert_test_run(run_id, status=RunStatus.QUEUED, queue_job_id="rq-dup-1", jobs_path=_tiny_jobs_file)
    entered = threading.Event()
    release = threading.Event()
    pipeline_calls: list[str] = []

    def _guarded_pipeline(**kwargs):
        _ = kwargs
        pipeline_calls.append(threading.current_thread().name)
        entered.set()
        assert release.wait(timeout=5.0)
        return {"run_id": run_id, "total_jobs": 1, "passed_filter": 1, "ranked": 1, "cvs_generated": 0}

    with (
        patch("fitcv_cp.reporter.ProcessEventDeliveryLoop", _NoopDeliveryLoop),
        patch("fitcv_cp.retry_settings.get_run_retry_settings", return_value=_retry_settings(lease_seconds=60)),
        patch("fitcv_cp.worker_job.run_pipeline", side_effect=_guarded_pipeline),
        patch("fitcv_cp.worker_job.persist_terminal_run_artifact_mirror"),
    ):
        worker_a = threading.Thread(
            name="worker-a",
            target=execute_pipeline_run,
            kwargs={
                "run_id": run_id,
                "jobs_path": _tiny_jobs_file,
                "config_path": ".env.yaml",
                "attempt_id": "a-primary",
                "queue_job_id": "rq-dup-1",
            },
        )
        worker_a.start()
        assert entered.wait(timeout=5.0)

        # Duplicate worker starts on the same run while worker_a owns it.
        execute_pipeline_run(
            run_id=run_id,
            jobs_path=_tiny_jobs_file,
            config_path=".env.yaml",
            attempt_id="a-duplicate",
            queue_job_id="rq-dup-2",
        )
        release.set()
        worker_a.join(timeout=5.0)

    assert pipeline_calls == ["worker-a"]
    final_run = sqlite_store.get_run(run_id)
    assert final_run is not None
    assert final_run.status is RunStatus.SUCCEEDED

    rejected_events = [
        ev for ev in sqlite_store.get_events(run_id) if ev.stage == "run_attempt_rejected"
    ]
    assert len(rejected_events) == 1
    assert json.loads(rejected_events[0].payload_json or "{}")["attempt_id"] == "a-duplicate"
