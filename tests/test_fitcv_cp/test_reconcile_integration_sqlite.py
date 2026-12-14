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
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from fitcv_cp.backend_runtime import set_backend_runtime
from fitcv_cp.sqlite_store import append_event, get_events, get_run, get_run_retry_state_events, insert_run, list_run_attempts, claim_run_attempt, list_actionable_runs, startup_control_plane_database
from fitcv_cp.models import PipelineRun, RunEvent, RunStatus
from fitcv_cp.reconciler import QueueProbeResult, _requeue_run, reconcile_abandoned_attempts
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


def test_reconciler_processes_old_stale_attempt_behind_terminal_history() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {
            "FITCV_CP_SQLITE_PATH": str(db_path),
            "FITCV_CP_LOCAL_EVENT_HISTORY_DIR": str(Path(tmpdir) / "event-history"),
        }, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            insert_run(PipelineRun(
                "old-active", RunStatus.RUNNING, "admin", "test", "jobs", "config",
                now - datetime.timedelta(days=2),
            ))
            claim_run_attempt(
                run_id="old-active", attempt_id="old-attempt", owner_token="old-owner",
                worker_id="worker-old", lease_seconds=1,
                now=now - datetime.timedelta(minutes=5), database_path=db_path,
            )
            for index in range(205):
                insert_run(PipelineRun(
                    f"terminal-{index:03}", RunStatus.SUCCEEDED, "admin", "test",
                    "jobs", "config", now - datetime.timedelta(seconds=index),
                ))

            with patch(
                "fitcv_cp.reconciler.get_run_retry_settings",
                return_value=RetrySettings(
                    maximum_attempts=3, initial_backoff_seconds=0, lease_seconds=900,
                    reconciler_interval_seconds=30, error_detail_limit=2048,
                ),
            ), patch(
                "fitcv_cp.reconciler.enqueue_run_with_job_id",
                return_value=("old-active", "retry-old-active-old-attempt"),
            ) as enqueue:
                summary = reconcile_abandoned_attempts(
                    ControlPlaneStore(), now=now,
                    queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
                )

    assert summary.scanned_runs == 1
    assert summary.abandoned_attempts == 1
    assert summary.requeued_attempts == 1
    enqueue.assert_called_once()
    assert enqueue.call_args.kwargs["queue_job_id"] == "retry-old-active-old-attempt"


def test_retry_state_lookup_finds_current_intent_beyond_legacy_event_page() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {
            "FITCV_CP_SQLITE_PATH": str(db_path),
            "FITCV_CP_LOCAL_EVENT_HISTORY_DIR": str(Path(tmpdir) / "event-history"),
        }, clear=False):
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


def test_reconciler_resolves_retry_intent_beyond_legacy_event_page() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fitcv_cp.sqlite3"
        with patch.dict("os.environ", {"FITCV_CP_SQLITE_PATH": str(db_path)}, clear=False):
            startup_control_plane_database(db_path, Path(tmpdir) / "missing-profile.yaml")
            insert_run(PipelineRun("history-run", RunStatus.RUNNING, "admin", "test", "jobs", "config", now))
            claim_run_attempt(
                run_id="history-run", attempt_id="attempt-latest", owner_token="history-owner",
                worker_id="worker-history", lease_seconds=1,
                now=now - datetime.timedelta(minutes=5), database_path=db_path,
            )
            append_event(RunEvent(
                run_id="history-run", event_id="retry-intent-latest",
                stage="run_retry_intent", level="warning", message="publication pending",
                created_at=now - datetime.timedelta(seconds=1),
                payload_json=json.dumps({
                    "attempt_id": "attempt-latest",
                    "queue_job_id": "retry-history-run-attempt-latest",
                    "outcome": "pending",
                }),
            ))
            for index in range(505):
                append_event(RunEvent(
                    run_id="history-run", event_id=f"audit-{index:04}",
                    stage="audit", level="info", message="newer audit event",
                    created_at=now + datetime.timedelta(seconds=index),
                    payload_json=json.dumps({"index": index}),
                ))

            with patch(
                "fitcv_cp.reconciler.get_run_retry_settings",
                return_value=RetrySettings(
                    maximum_attempts=3, initial_backoff_seconds=0, lease_seconds=900,
                    reconciler_interval_seconds=30, error_detail_limit=2048,
                ),
            ), patch("fitcv_cp.reconciler.enqueue_run_with_job_id") as enqueue:
                summary = reconcile_abandoned_attempts(
                    ControlPlaneStore(), now=now,
                    queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
                )

    assert summary.abandoned_attempts == 1
    assert summary.uncertain_attempts == 1
    enqueue.assert_not_called()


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


def test_reconciler_finalizes_persisted_failure_intent_once_after_queue_exit() -> None:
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
            append_event(
                RunEvent(
                    run_id="run-failure-intent",
                    event_id="failure-intent-event",
                    stage="run_attempt_failure_intent",
                    level="error",
                    message="failure intent",
                    created_at=now,
                    payload_json=json.dumps(
                        {
                            "attempt_id": "attempt-failure-intent",
                            "owner_token": "owner-token",
                            "queue_job_id": "queue-failure-intent",
                            "error_classification": "transient",
                            "error_summary": "injected failure",
                        }
                    ),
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

            assert get_run("run-failure-intent").status is RunStatus.FAILED
            assert all(summary.requeued_attempts == 0 for summary in summaries)
            terminal_events = [
                event
                for event in get_events("run-failure-intent")
                if event.stage == "run_attempt"
                and json.loads(event.payload_json or "{}").get("attempt", {}).get("status") == "failed"
            ]
            assert len(terminal_events) == 1
            attempts = list_run_attempts("run-failure-intent", database_path=db_path)
            assert attempts[0]["status"] == "failed"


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




