"""@meta
type: test
scope: integration
domain: run_orchestration
covers:
  - reconcile_abandoned_attempts end-to-end sqlite SSOT events
excludes:
  - live redis worker execution
  - live remote database
tags:
  - fast
  - ci-safe
"""

import datetime
import json
import socket
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from fitcv_cp import sqlite_store
from fitcv_cp.backend_runtime import set_backend_runtime
from fitcv_cp.sqlite_store import append_event, get_events, get_run, get_run_reconciliation_events, get_run_retry_state_events, insert_run, list_run_attempts, claim_run_attempt, list_actionable_runs, startup_control_plane_database
from fitcv_cp.models import PipelineRun, RunEvent, RunStatus
from fitcv_cp.reconciler import QueueProbeResult, _load_merged_attempts, _load_sqlite_attempts, _requeue_run, reconcile_abandoned_attempts
from fitcv_cp.run_attempt_store import record_run_attempt_failure_intent
from fitcv_cp.retry_settings import RetrySettings
from fitcv_cp.run_artifact_contracts import run_attempt_payload_v1
from fitcv_cp.store import ControlPlaneStore


def setup_function(_function) -> None:
    set_backend_runtime(None)


def teardown_function(_function) -> None:
    set_backend_runtime(None)


def test_reconciler_sqlite_requeues_and_marks_queued() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {"FITCV_CP_SQLITE_PATH": str(db_path)}, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            run = PipelineRun(
                run_id="r1",
                status=RunStatus.RUNNING,
                triggered_by="admin",
                trigger_source="ui",
                jobs_path="data/jobs.json",
                config_path=".env.yaml",
                created_at=now,
            )
            insert_run(run, )

            payload = run_attempt_payload_v1(
                attempt_id="a1",
                status=RunStatus.RUNNING.value,
                lease_expires_at=now - datetime.timedelta(seconds=1),
            )
            append_event(
                RunEvent(
                    run_id="r1",
                    event_id="e1",
                    stage="run_attempt",
                    level="info",
                    message="start",
                    created_at=now - datetime.timedelta(seconds=10),
                    payload_json=json.dumps(payload, ensure_ascii=False),
                ),
                client = None,
                project = "local",
                dataset = "local",
            )

            store = ControlPlaneStore()
            with patch(
                "fitcv_cp.reconciler.get_run_retry_settings",
                return_value=RetrySettings(
                    maximum_attempts=3,
                    initial_backoff_seconds=0,
                    lease_seconds=900,
                    reconciler_interval_seconds=30,
                    error_detail_limit=2048,
                ),
            ):
                with patch("fitcv_cp.reconciler.time.sleep"), patch(
                    "fitcv_cp.reconciler.enqueue_run_with_job_id",
                    return_value=("r1", "retry-r1-a1"),
                ):
                    summary = reconcile_abandoned_attempts(
                        store, now=now,
                        queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
                    )

                assert summary.requeued_attempts == 1

            refreshed = get_run("r1", )
            assert refreshed is not None
            assert refreshed.status == RunStatus.QUEUED


def test_actionable_run_lookup_ignores_more_than_200_newer_terminal_runs() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {"FITCV_CP_SQLITE_PATH": str(db_path)}, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            old_active = PipelineRun(
                "old-active", RunStatus.RUNNING, "admin", "test", "jobs", "config",
                now - datetime.timedelta(days=2),
            )
            insert_run(old_active)
            for index in range(205):
                insert_run(PipelineRun(
                    f"terminal-{index:03}", RunStatus.SUCCEEDED, "admin", "test",
                    "jobs", "config", now - datetime.timedelta(seconds=index),
                ))

            actionable = list_actionable_runs(database_path=db_path)

    assert [run.run_id for run in actionable] == ["old-active"]


def test_retry_state_lookup_finds_current_intent_beyond_legacy_event_page() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {"FITCV_CP_SQLITE_PATH": str(db_path)}, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            insert_run(PipelineRun("history-run", RunStatus.RUNNING, "admin", "test", "jobs", "config", now))
            for index in range(505):
                append_event(RunEvent(
                    run_id="history-run", event_id=f"audit-{index:04}",
                    stage="audit", level="info", message="old audit event",
                    created_at=now + datetime.timedelta(microseconds=index),
                    payload_json=json.dumps({"index": index}),
                ))
            append_event(RunEvent(
                run_id="history-run", event_id="deferred-latest",
                stage="run_retry_deferred", level="info", message="deferred",
                created_at=now + datetime.timedelta(seconds=1),
                payload_json=json.dumps({"attempt_id": "attempt-latest", "not_before": (now + datetime.timedelta(seconds=30)).isoformat()}),
            ))

            events = get_run_retry_state_events("history-run", "attempt-latest", database_path=db_path)

    assert len(events) == 1
    assert events[0].event_id == "deferred-latest"


def test_normalized_attempts_do_not_materialize_legacy_reconciliation_history() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {"FITCV_CP_SQLITE_PATH": str(db_path)}, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            insert_run(PipelineRun("normalized-first", RunStatus.RUNNING, "admin", "test", "jobs", "config", now))
            claim_run_attempt(
                run_id="normalized-first",
                attempt_id="normalized-attempt",
                owner_token="owner",
                worker_id="worker",
                worker_pid=123,
                queue_job_id="job-1",
                lease_seconds=60,
                now=now,
                database_path=db_path,
            )
            for index in range(505):
                append_event(RunEvent(
                    run_id="normalized-first",
                    event_id=f"unrelated-audit-{index:04}",
                    stage="audit",
                    level="info",
                    message="unrelated audit history",
                    created_at=now + datetime.timedelta(seconds=index),
                    payload_json=json.dumps({"index": index}),
                ))

            calls = []
            original_attempt_loader = _load_sqlite_attempts
            with (
                patch(
                    "fitcv_cp.reconciler._load_sqlite_attempts",
                    side_effect=lambda *args: (
                        calls.append("attempts"), original_attempt_loader(*args)
                    )[1],
                ),
                patch(
                    "fitcv_cp.reconciler.sqlite_store.get_run_reconciliation_events",
                    side_effect=lambda *_args, **_kwargs: (calls.append("events"), [])[1],
                ),
            ):
                attempts = _load_merged_attempts(ControlPlaneStore(), "normalized-first")

    assert calls == ["attempts", "events"]
    assert [attempt["attempt_id"] for attempt in attempts] == ["normalized-attempt"]
    assert attempts[0]["source"] == "sqlite"


def test_legacy_reconciliation_events_are_latest_per_missing_attempt_and_bounded() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {"FITCV_CP_SQLITE_PATH": str(db_path)}, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            insert_run(PipelineRun("legacy-events", RunStatus.RUNNING, "admin", "test", "jobs", "config", now))
            claim_run_attempt(
                run_id="legacy-events",
                attempt_id="normalized-attempt",
                owner_token="owner",
                worker_id="worker",
                worker_pid=123,
                queue_job_id="job-1",
                lease_seconds=60,
                now=now,
                database_path=db_path,
            )
            append_event(RunEvent(
                run_id="legacy-events",
                event_id="normalized-attempt-event",
                stage="run_attempt",
                level="info",
                message="covered by normalized state",
                created_at=now,
                payload_json=json.dumps(run_attempt_payload_v1(
                    attempt_id="normalized-attempt",
                    status="running",
                    lease_expires_at=(now + datetime.timedelta(seconds=60)).isoformat(),
                )),
            ))
            for index in range(25):
                append_event(RunEvent(
                    run_id="legacy-events",
                    event_id=f"legacy-attempt-{index:03}",
                    stage="run_attempt",
                    level="info",
                    message="legacy attempt state",
                    created_at=now + datetime.timedelta(seconds=index),
                    payload_json=json.dumps(run_attempt_payload_v1(
                        attempt_id="legacy-attempt",
                        status="running" if index < 24 else "abandoned",
                        lease_expires_at=(now - datetime.timedelta(seconds=1)).isoformat(),
                    )),
                ))
            events = get_run_reconciliation_events("legacy-events", database_path=db_path)
            attempts = _load_merged_attempts(ControlPlaneStore(), "legacy-events")

    assert len(events) == 1
    assert events[0].event_id == "legacy-attempt-024"
    payload = json.loads(events[0].payload_json or "{}")
    assert payload["attempt"]["status"] == "abandoned"
    assert {attempt["attempt_id"] for attempt in attempts} == {
        "normalized-attempt", "legacy-attempt"
    }
    assert next(item for item in attempts if item["attempt_id"] == "legacy-attempt")["status"] == "abandoned"




def test_retry_not_before_survives_new_sqlite_store_connections() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun("persisted-backoff", RunStatus.RUNNING, "admin", "test", "jobs", "config", now)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {"FITCV_CP_SQLITE_PATH": str(db_path)}, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            insert_run(run)
            first_store = ControlPlaneStore()
            with patch("fitcv_cp.reconciler.enqueue_run_with_job_id") as enqueue:
                assert _requeue_run(
                    first_store, run, attempt_id="attempt-1", initial_backoff_seconds=10,
                    now=now, queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
                ) == "deferred"
                enqueue.assert_not_called()

                restarted_store = ControlPlaneStore()
                assert _requeue_run(
                    restarted_store, run, attempt_id="attempt-1", initial_backoff_seconds=10,
                    now=now + datetime.timedelta(seconds=5),
                    queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
                ) == "deferred"
                enqueue.assert_not_called()

                with patch(
                    "fitcv_cp.reconciler.enqueue_run_with_job_id",
                    return_value=(run.run_id, "retry-persisted-backoff-attempt-1"),
                ) as enqueue:
                    outcome = _requeue_run(
                        ControlPlaneStore(), run, attempt_id="attempt-1",
                        initial_backoff_seconds=10,
                        now=now + datetime.timedelta(seconds=10),
                        queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
                    )

    assert outcome == "accepted"
    enqueue.assert_called_once()
    assert enqueue.call_args.kwargs["queue_job_id"] == "retry-persisted-backoff-attempt-1"


def test_reconciler_sqlite_requeues_once_for_duplicate_expired_attempts() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {"FITCV_CP_SQLITE_PATH": str(db_path)}, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            run = PipelineRun(
                run_id="r1",
                status=RunStatus.RUNNING,
                triggered_by="admin",
                trigger_source="ui",
                jobs_path="data/jobs.json",
                config_path=".env.yaml",
                created_at=now,
            )
            insert_run(run)

            for attempt_id, started_at in (
                ("a1", now - datetime.timedelta(minutes=30)),
                ("a2", now - datetime.timedelta(minutes=10)),
            ):
                append_event(
                    RunEvent(
                        run_id="r1",
                        event_id=f"event-{attempt_id}",
                        stage="run_attempt",
                        level="info",
                        message="start",
                        created_at=started_at,
                        payload_json=json.dumps(
                            run_attempt_payload_v1(
                                attempt_id=attempt_id,
                                status=RunStatus.RUNNING.value,
                                lease_started_at=started_at,
                                lease_expires_at=started_at + datetime.timedelta(minutes=5),
                            ),
                            ensure_ascii=False,
                        ),
                    ),
                    client=None,
                    project="local",
                    dataset="local",
                )

            store = ControlPlaneStore()
            with patch(
                "fitcv_cp.reconciler.get_run_retry_settings",
                return_value=RetrySettings(
                    maximum_attempts=3,
                    initial_backoff_seconds=0,
                    lease_seconds=900,
                    reconciler_interval_seconds=30,
                    error_detail_limit=2048,
                ),
            ), patch(
                "fitcv_cp.reconciler.enqueue_run_with_job_id",
                return_value=("r1", "retry-r1-a2"),
            ) as enqueue_mock:
                summary = reconcile_abandoned_attempts(store, now=now)

            assert summary.abandoned_attempts == 2
            assert summary.requeued_attempts == 1
            enqueue_mock.assert_called_once()
            assert get_run("r1").status == RunStatus.QUEUED


def test_reconciler_requeues_persisted_transient_failure_intent_once_after_queue_exit() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {"FITCV_CP_SQLITE_PATH": str(db_path)}, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            insert_run(
                PipelineRun(
                    run_id="run-failure-intent",
                    status=RunStatus.RUNNING,
                    triggered_by="worker",
                    trigger_source="test",
                    jobs_path="jobs.json",
                    config_path="config.yaml",
                    created_at=now,
                )
            )
            claim_run_attempt(
                run_id="run-failure-intent",
                attempt_id="attempt-failure-intent",
                owner_token="owner-token",
                worker_id="worker-1",
                worker_pid=123,
                queue_job_id="queue-failure-intent",
                lease_seconds=600,
                now=now,
                database_path=db_path,
            )
            record_run_attempt_failure_intent(
                run_id="run-failure-intent",
                attempt_id="attempt-failure-intent",
                owner_token="owner-token",
                diagnostic_message=json.dumps(
                    {
                        "attempt_id": "attempt-failure-intent",
                        "owner_token": "owner-token",
                        "queue_job_id": "queue-failure-intent",
                        "error_classification": "transient",
                        "error_summary": "injected failure",
                    }
                ),
                now=now,
                database_path=db_path,
            )
            for index in range(505):
                append_event(
                    RunEvent(
                        run_id="run-failure-intent",
                        event_id=f"audit-after-failure-{index:04}",
                        stage="audit",
                        level="info",
                        message="newer audit event",
                        created_at=now + datetime.timedelta(seconds=index + 1),
                        payload_json=json.dumps({"index": index}),
                    )
                )
            store = ControlPlaneStore()
            with patch(
                "fitcv_cp.reconciler.get_run_retry_settings",
                return_value=RetrySettings(
                    maximum_attempts=3,
                    initial_backoff_seconds=0,
                    lease_seconds=600,
                    reconciler_interval_seconds=30,
                    error_detail_limit=2048,
                ),
            ):
                summaries = []
                for _ in range(2):
                    summaries.append(
                        reconcile_abandoned_attempts(
                            store,
                            now=now,
                            queue_probe=lambda _job_id, **_kwargs: QueueProbeResult(
                                state="terminal", raw_status="failed"
                            ),
                        )
                    )

            run = get_run("run-failure-intent")
            assert run is not None
            assert run.status is RunStatus.QUEUED
            assert run.queue_job_id == "retry-run-failure-intent-attempt-failure-intent"
            assert [summary.requeued_attempts for summary in summaries] == [1, 1]
            with sqlite_store._sqlite_connection(db_path, read_only=True) as conn:
                terminal_events = conn.execute(
                    """SELECT event_id FROM process_events
                       WHERE process_type='pipeline' AND process_id=? AND operation='run_attempt'
                         AND json_valid(payload_json)
                         AND json_extract(payload_json, '$.attempt.attempt_id')=?
                         AND json_extract(payload_json, '$.attempt.status')='failed'""",
                    ("run-failure-intent", "attempt-failure-intent"),
                ).fetchall()
            assert len(terminal_events) == 1
            attempts = list_run_attempts("run-failure-intent", database_path=db_path)
            assert attempts[0]["status"] == "failed"


@pytest.mark.parametrize(
    ("worker_host", "expect_cancelled"),
    [("local-test-host", True), ("remote-test-host", False)],
)
def test_reconciler_honors_cancel_after_local_owner_exit_is_proven(
    worker_host: str, expect_cancelled: bool
) -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {"FITCV_CP_SQLITE_PATH": str(db_path)}, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            started_at = now - datetime.timedelta(minutes=6)
            insert_run(
                PipelineRun(
                    run_id="run-cancelled-failure-intent",
                    status=RunStatus.RUNNING,
                    triggered_by="worker",
                    trigger_source="test",
                    jobs_path="jobs.json",
                    config_path="config.yaml",
                    created_at=started_at,
                    started_at=started_at,
                )
            )
            claim_run_attempt(
                run_id="run-cancelled-failure-intent",
                attempt_id="attempt-cancelled-failure-intent",
                owner_token="owner-token",
                worker_id=f"{worker_host}:123",
                worker_pid=123,
                queue_job_id="queue-cancelled-failure-intent",
                lease_seconds=1,
                now=started_at,
                database_path=db_path,
            )
            record_run_attempt_failure_intent(
                run_id="run-cancelled-failure-intent",
                attempt_id="attempt-cancelled-failure-intent",
                owner_token="owner-token",
                diagnostic_message=json.dumps(
                    {
                        "attempt_id": "attempt-cancelled-failure-intent",
                        "owner_token": "owner-token",
                        "queue_job_id": "queue-cancelled-failure-intent",
                        "error_classification": "transient",
                        "error_summary": "injected failure",
                    }
                ),
                now=started_at,
                database_path=db_path,
            )
            sqlite_store.request_run_cancel(
                "run-cancelled-failure-intent", "admin", RunStatus.CANCELLING.value
            )

            with patch.dict("os.environ", {"HOSTNAME": "local-test-host"}), patch(
                "socket.gethostname", return_value="local-test-host"
            ), patch("fitcv_cp.reconciler.os.kill", side_effect=ProcessLookupError):
                summary = reconcile_abandoned_attempts(
                    ControlPlaneStore(),
                    now=now,
                    queue_probe=lambda _job_id, **_kwargs: QueueProbeResult(
                        state="disconnected", raw_status="disconnected"
                    ),
                )

            expected_status = RunStatus.CANCELLED if expect_cancelled else RunStatus.CANCELLING
            assert get_run("run-cancelled-failure-intent").status is expected_status
            assert summary.terminal_failed_runs == 0
            attempts = list_run_attempts("run-cancelled-failure-intent", database_path=db_path)
            assert attempts[0]["status"] == (
                "cancelled" if expect_cancelled else "running"
            )


def test_reconciler_sqlite_backoff_preserves_eligibility_and_auto_publishes() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {"FITCV_CP_SQLITE_PATH": str(db_path)}, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            insert_run(
                PipelineRun(
                    run_id="r-local-backoff",
                    status=RunStatus.RUNNING,
                    triggered_by="admin",
                    trigger_source="local",
                    jobs_path="data/jobs.json",
                    config_path=".env.yaml",
                    created_at=now - datetime.timedelta(minutes=5),
                    queue_job_id="stale-rq-job",
                )
            )
            claim_run_attempt(
                run_id="r-local-backoff",
                attempt_id="a1",
                owner_token="tok-1",
                worker_id="worker-1",
                worker_pid=999,
                queue_job_id="stale-rq-job",
                lease_seconds=1,
                now=now - datetime.timedelta(seconds=10),
                database_path=db_path,
            )

            enqueued = threading.Event()
            reconcile_done = threading.Event()

            def _fake_enqueue(*_args, **kwargs):
                enqueued.set()
                return (kwargs["run_id"], kwargs["queue_job_id"])

            store = ControlPlaneStore()
            orig_reconcile_cp = store.reconcile_candidate_profile_attempts

            def _track_reconcile_done(*, now):
                try:
                    return orig_reconcile_cp(now=now)
                finally:
                    if enqueued.is_set():
                        reconcile_done.set()

            store.reconcile_candidate_profile_attempts = _track_reconcile_done
            with (
                patch(
                    "fitcv_cp.reconciler.get_run_retry_settings",
                    return_value=RetrySettings(
                        maximum_attempts=3,
                        initial_backoff_seconds=1,
                        lease_seconds=900,
                        reconciler_interval_seconds=30,
                        error_detail_limit=2048,
                    ),
                ),
                patch(
                    "fitcv_cp.reconciler.enqueue_run_with_job_id",
                    side_effect=_fake_enqueue,
                ) as enqueue_mock,
            ):
                summary = reconcile_abandoned_attempts(
                    store,
                    queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
                )
                assert summary.abandoned_attempts == 1
                assert summary.requeued_attempts == 0

                during_backoff = get_run("r-local-backoff")
                assert during_backoff is not None
                assert during_backoff.status is RunStatus.QUEUED
                assert not (during_backoff.queue_job_id or "").strip()

                assert reconcile_done.wait(timeout=5.0), "deferred retry did not auto-publish after backoff"
                enqueue_mock.assert_called_once()
                assert enqueue_mock.call_args.kwargs["queue_job_id"] == "retry-r-local-backoff-a1"

            after_backoff = get_run("r-local-backoff")
            assert after_backoff is not None
            assert after_backoff.status is RunStatus.QUEUED
            assert after_backoff.queue_job_id == "retry-r-local-backoff-a1"


def test_reconciler_sqlite_deferred_queued_unbound_attempt_publishes_after_deadline() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {"FITCV_CP_SQLITE_PATH": str(db_path)}, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            insert_run(
                PipelineRun(
                    run_id="r-queued-unbound",
                    status=RunStatus.QUEUED,
                    triggered_by="admin",
                    trigger_source="local",
                    jobs_path="data/jobs.json",
                    config_path=".env.yaml",
                    created_at=now - datetime.timedelta(minutes=5),
                    queue_job_id="",
                )
            )
            append_event(
                RunEvent(
                    run_id="r-queued-unbound",
                    event_id="ev-abandoned-unbound",
                    stage="run_attempt",
                    level="warning",
                    message="abandoned",
                    created_at=now - datetime.timedelta(seconds=30),
                    payload_json=json.dumps(
                        run_attempt_payload_v1(
                            attempt_id="a-unbound",
                            status="abandoned",
                            lease_expires_at=now - datetime.timedelta(seconds=45),
                        ),
                        ensure_ascii=False,
                    ),
                )
            )
            append_event(
                RunEvent(
                    run_id="r-queued-unbound",
                    event_id="ev-deferred-unbound",
                    stage="run_retry_deferred",
                    level="info",
                    message="deferred",
                    created_at=now,
                    payload_json=json.dumps(
                        {
                            "attempt_id": "a-unbound",
                            "not_before": (now + datetime.timedelta(seconds=10)).isoformat(),
                        },
                        ensure_ascii=False,
                    ),
                )
            )

            store = ControlPlaneStore()
            with (
                patch(
                    "fitcv_cp.reconciler.get_run_retry_settings",
                    return_value=RetrySettings(
                        maximum_attempts=3,
                        initial_backoff_seconds=10,
                        lease_seconds=900,
                        reconciler_interval_seconds=30,
                        error_detail_limit=2048,
                    ),
                ),
                patch(
                    "fitcv_cp.reconciler.enqueue_run_with_job_id",
                    return_value=("r-queued-unbound", "retry-r-queued-unbound-a-unbound"),
                ) as enqueue_mock,
            ):
                before = reconcile_abandoned_attempts(
                    store,
                    now=now + datetime.timedelta(seconds=5),
                    queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
                )
                assert before.requeued_attempts == 0
                enqueue_mock.assert_not_called()

                after = reconcile_abandoned_attempts(
                    store,
                    now=now + datetime.timedelta(seconds=10),
                    queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
                )
                assert after.requeued_attempts == 1
                enqueue_mock.assert_called_once()
                assert enqueue_mock.call_args.kwargs["queue_job_id"] == "retry-r-queued-unbound-a-unbound"

            refreshed = get_run("r-queued-unbound")
            assert refreshed is not None
            assert refreshed.status is RunStatus.QUEUED
            assert refreshed.queue_job_id == "retry-r-queued-unbound-a-unbound"




