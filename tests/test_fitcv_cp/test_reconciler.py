"""@meta
type: test
scope: unit
domain: run_orchestration
covers:
  - fitcv_cp.reconciler reconcile_abandoned_attempts
tags:
  - fast
  - ci-safe
"""

import datetime
import json
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

import pytest

from fitcv_cp import reconciler
from fitcv_cp.models import PipelineRun, RunEvent, RunStatus
from fitcv_cp.reconciler import QueueProbeResult, _requeue_run, reconcile_abandoned_attempts
from fitcv_cp.run_artifact_contracts import run_attempt_payload_v1
from fitcv_cp.retry_settings import RetrySettings


class _ControlledRetryTimer:
    """Unit tests advance retry time explicitly; never run outside their mocks."""

    def __init__(self, interval, function):
        self.interval = interval
        self.function = function
        self.daemon = False
        self.started = False
        self.cancelled = False

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True


@pytest.fixture(autouse=True)
def _isolated_deferred_retry_wakeups(monkeypatch):
    # The fake stores below deliberately outlive a single reconcile pass, but
    # their retry callbacks must not outlive the test. A real daemon timer can
    # otherwise execute against a different test's queue mock several seconds
    # later. Keep scheduler bookkeeping isolated as well as the fake clock.
    pending = {}
    monkeypatch.setattr(reconciler, "_DEFERRED_RETRY_TIMERS", pending)
    monkeypatch.setattr(reconciler.threading, "Timer", _ControlledRetryTimer)
    yield
    for run_id, attempt_id in list(pending):
        reconciler._cancel_deferred_retry_wakeup(run_id, attempt_id)
    assert not pending


@dataclass
class _FakeStore:
    runs: list[PipelineRun]
    events_by_run_id: dict[str, list[RunEvent]]
    appended: list[RunEvent]
    status_updates: list[tuple[str, RunStatus]]
    candidate_reconciliations: list[datetime.datetime] = field(default_factory=list)

    def list_runs(self, *, limit: int = 50, include_archived: bool = False, archived_only: bool = False):
        _ = (limit, include_archived, archived_only)
        return list(self.runs)

    def get_events(self, run_id: str):
        return list(self.events_by_run_id.get(run_id, []))

    def append_event(self, event: RunEvent):
        self.appended.append(event)
        self.events_by_run_id.setdefault(event.run_id, []).append(event)
        return {"persistence_status": "persisted", "degradation_reason": "none"}

    def update_run_status(self, run_id: str, status, **kwargs):
        _ = kwargs
        self.status_updates.append((run_id, status))
        return {"persistence_status": "persisted", "degradation_reason": "none"}

    def reconcile_candidate_profile_attempts(self, *, now: datetime.datetime):
        self.candidate_reconciliations.append(now)
        return {"abandoned": 2, "purged": 1}


def test_reconcile_abandoned_attempts_includes_candidate_profile_recovery() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    store = _FakeStore(runs=[], events_by_run_id={}, appended=[], status_updates=[])

    summary = reconcile_abandoned_attempts(store, now=now)

    assert store.candidate_reconciliations == [now]
    assert summary.candidate_profile_abandoned_attempts == 2
    assert summary.candidate_profile_purged_sources == 1


def test_sqlite_failure_intent_uses_reconciler_retry_policy_after_owner_exit() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="r-failure-intent-retry",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="worker",
        jobs_path="jobs.json",
        config_path="config.yaml",
        created_at=now,
        queue_job_id="queue-job",
    )
    store = _FakeStore(runs=[run], events_by_run_id={}, appended=[], status_updates=[])
    store.list_actionable_runs = lambda: [run]
    attempt = {
        "attempt_id": "attempt-failed",
        "source": "sqlite",
        "status": "running",
        "owner_token": "owner-token",
        "worker_pid": 42,
        "queue_job_id": "queue-job",
        "lease_expires_at": now - datetime.timedelta(seconds=1),
        "failure_intent": {
            "attempt_id": "attempt-failed",
            "owner_token": "owner-token",
            "queue_job_id": "queue-job",
            "error_classification": "transient",
            "error_summary": "provider timeout",
        },
    }
    with (
        patch(
            "fitcv_cp.reconciler.get_run_retry_settings",
            return_value=RetrySettings(
                maximum_attempts=3,
                initial_backoff_seconds=0,
                lease_seconds=900,
                reconciler_interval_seconds=30,
                error_detail_limit=2048,
            ),
        ),
        patch("fitcv_cp.reconciler._load_merged_attempts", return_value=[attempt]),
        patch("fitcv_cp.reconciler._sqlite_path_for_store", return_value=Path("fake.sqlite")),
        patch(
            "fitcv_cp.reconciler.sqlite_store.finalize_run_attempt_failure",
            return_value={"persistence_status": "persisted"},
        ) as finalize_failure,
        patch("fitcv_cp.reconciler.sqlite_store.get_run", return_value=run),
        patch("fitcv_cp.reconciler._requeue_run", return_value="accepted") as requeue,
    ):
        summary = reconcile_abandoned_attempts(
            store,
            now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("terminal"),
        )

    assert finalize_failure.called, summary
    assert finalize_failure.call_args.kwargs["terminal_run"] is False
    requeue.assert_called_once()
    assert requeue.call_args.kwargs["attempt_id"] == "attempt-failed"
    assert summary.requeued_attempts == 1
    assert summary.terminal_failed_runs == 0


def test_event_only_retryable_failure_intent_defers_without_failing_run_first() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun("r-event-failure", RunStatus.RUNNING, "admin", "worker", "jobs", "config", now)
    store = _FakeStore([run], {run.run_id: []}, [], [])
    attempt = {
        "attempt_id": "event-a1", "source": "events", "status": "running",
        "owner_token": None, "queue_job_id": "inline-job",
        "lease_expires_at": now - datetime.timedelta(seconds=1),
        "failure_intent": {
            "attempt_id": "event-a1", "queue_job_id": "inline-job",
            "error_classification": "transient", "error_summary": "temporary failure",
        },
    }
    settings = RetrySettings(3, 10, 900, 30, 2048)
    with patch("fitcv_cp.reconciler.get_run_retry_settings", return_value=settings), \
         patch("fitcv_cp.reconciler._load_merged_attempts", return_value=[attempt]), \
         patch("fitcv_cp.reconciler.enqueue_run_with_job_id") as enqueue:
        result = reconcile_abandoned_attempts(
            store, now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("terminal"),
        )

    assert result.requeued_attempts == 0
    assert [status for _run_id, status in store.status_updates] == [RunStatus.QUEUED]
    assert any(event.stage == "run_retry_deferred" for event in store.appended)
    enqueue.assert_not_called()
    timer = reconciler._DEFERRED_RETRY_TIMERS[(run.run_id, "event-a1")]
    assert isinstance(timer, _ControlledRetryTimer)
    assert timer.started and timer.interval == 10.0


def test_retry_publication_does_not_schedule_after_fresh_cancellation() -> None:
    from fitcv_cp.reconciler import _requeue_run

    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun("r-cancel-race", RunStatus.RUNNING, "admin", "worker", "jobs", "config", now)
    cancelled = PipelineRun(
        "r-cancel-race", RunStatus.CANCELLED, "admin", "worker", "jobs", "config", now,
        cancel_requested_at=now,
    )
    store = _FakeStore([run], {}, [], [])
    with patch("fitcv_cp.reconciler._sqlite_path_for_store", return_value=Path("fake.sqlite")), \
         patch("fitcv_cp.reconciler.sqlite_store.get_run", return_value=cancelled), \
         patch("fitcv_cp.reconciler.enqueue_run_with_job_id") as enqueue:
        outcome = _requeue_run(
            store, run, attempt_id="a1", initial_backoff_seconds=0,
            now=now, queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        )
    assert outcome == "rejected"
    enqueue.assert_not_called()


def test_local_executor_busy_rejects_retry_and_allows_stable_id_resubmission() -> None:
    from fitcv_cp.local_app import LocalAppBusyError

    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun("r-local-busy", RunStatus.RUNNING, "admin", "worker", "jobs", "config", now)
    store = _FakeStore([run], {}, [], [])
    with patch(
        "fitcv_cp.reconciler.enqueue_run_with_job_id",
        side_effect=[LocalAppBusyError("busy"), (run.run_id, "retry-r-local-busy-a1")],
    ) as enqueue:
        first = _requeue_run(
            store, run, attempt_id="a1", initial_backoff_seconds=0,
            now=now, queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        )
        second = _requeue_run(
            store, run, attempt_id="a1", initial_backoff_seconds=0,
            now=now + datetime.timedelta(seconds=1),
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        )

    assert first == "rejected"
    assert second == "accepted"
    assert enqueue.call_count == 2
    outcomes = [
        json.loads(event.payload_json)["outcome"]
        for event in store.appended
        if event.stage == "run_retry_publication"
    ]
    assert outcomes == ["rejected", "accepted"]


def test_reconcile_abandoned_attempts_marks_failed_when_retry_disabled() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="r1",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now,
    )
    payload = run_attempt_payload_v1(
        attempt_id="a1",
        status=RunStatus.RUNNING.value,
        lease_expires_at=now - datetime.timedelta(seconds=1),
    )
    store = _FakeStore(
        runs=[run],
        events_by_run_id={
            "r1": [
                RunEvent(
                    run_id="r1",
                    event_id="ev-1",
                    stage="run_attempt",
                    level="info",
                    message="start",
                    created_at=now - datetime.timedelta(seconds=10),
                    payload_json=json.dumps(payload, ensure_ascii=False),
                )
            ]
        },
        appended=[],
        status_updates=[],
    )

    with patch(
        "fitcv_cp.reconciler.get_run_retry_settings",
        return_value=RetrySettings(
            maximum_attempts=1,
            initial_backoff_seconds=10,
            lease_seconds=900,
            reconciler_interval_seconds=30,
            error_detail_limit=2048,
        ),
    ):
        summary = reconcile_abandoned_attempts(store, now=now)
    assert summary.abandoned_attempts == 1
    assert summary.terminal_failed_runs == 1
    assert store.status_updates[0][1] == RunStatus.FAILED


def test_reconcile_abandoned_attempts_requeues_when_retry_enabled() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="r1",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now,
    )
    payload = run_attempt_payload_v1(
        attempt_id="a1",
        status=RunStatus.RUNNING.value,
        lease_expires_at=now - datetime.timedelta(seconds=1),
    )
    store = _FakeStore(
        runs=[run],
        events_by_run_id={
            "r1": [
                RunEvent(
                    run_id="r1",
                    event_id="ev-1",
                    stage="run_attempt",
                    level="info",
                    message="start",
                    created_at=now - datetime.timedelta(seconds=10),
                    payload_json=json.dumps(payload, ensure_ascii=False),
                )
            ]
        },
        appended=[],
        status_updates=[],
    )

    with patch(
        "fitcv_cp.reconciler.get_run_retry_settings",
        return_value=RetrySettings(
            maximum_attempts=3,
            initial_backoff_seconds=10,
            lease_seconds=900,
            reconciler_interval_seconds=30,
            error_detail_limit=2048,
        ),
    ):
        with patch("fitcv_cp.reconciler.time.sleep") as sleep_mock, patch(
            "fitcv_cp.reconciler.enqueue_run_with_job_id",
            return_value=("r1", "retry-r1-a1"),
        ) as enqueue_mock:
            summary = reconcile_abandoned_attempts(store, now=now)

    assert summary.abandoned_attempts == 1
    assert summary.requeued_attempts == 0
    assert any(event.stage == "run_retry_deferred" for event in store.appended)
    sleep_mock.assert_not_called()
    enqueue_mock.assert_not_called()


def test_retry_backoff_is_durable_nonblocking_and_rechecked_on_later_passes() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun("r-backoff", RunStatus.RUNNING, "admin", "test", "jobs", "config", now)
    store = _FakeStore(runs=[run], events_by_run_id={}, appended=[], status_updates=[])
    enqueue = patch(
        "fitcv_cp.reconciler.enqueue_run_with_job_id",
        return_value=(run.run_id, "retry-r-backoff-a1"),
    )
    with enqueue as enqueue_mock:
        assert _requeue_run(
            store, run, attempt_id="a1", initial_backoff_seconds=10,
            now=now, queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        ) == "deferred"
        assert _requeue_run(
            store, run, attempt_id="a1", initial_backoff_seconds=10,
            now=now + datetime.timedelta(seconds=5),
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        ) == "deferred"
        assert enqueue_mock.call_count == 0
        assert _requeue_run(
            store, run, attempt_id="a1", initial_backoff_seconds=10,
            now=now + datetime.timedelta(seconds=10),
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        ) == "accepted"
    assert enqueue_mock.call_count == 1
    assert enqueue_mock.call_args.kwargs["queue_job_id"] == "retry-r-backoff-a1"


def test_deferred_retry_does_not_block_unrelated_retryable_run() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    runs = [
        PipelineRun(run_id, RunStatus.RUNNING, "admin", "test", "jobs", "config", now)
        for run_id in ("r-deferred", "r-next")
    ]
    events_by_run_id: dict[str, list[RunEvent]] = {}
    for run in runs:
        events_by_run_id[run.run_id] = [
            RunEvent(
                run_id=run.run_id,
                event_id=f"start-{run.run_id}",
                stage="run_attempt",
                level="info",
                message="attempt started",
                created_at=now - datetime.timedelta(minutes=1),
                payload_json=json.dumps(run_attempt_payload_v1(
                    attempt_id=f"attempt-{run.run_id}",
                    status=RunStatus.RUNNING.value,
                    lease_expires_at=now - datetime.timedelta(seconds=1),
                )),
            )
        ]
    future = now + datetime.timedelta(seconds=30)
    events_by_run_id["r-deferred"].append(RunEvent(
        run_id="r-deferred",
        event_id="already-deferred",
        stage="run_retry_deferred",
        level="info",
        message="backoff pending",
        created_at=now - datetime.timedelta(seconds=1),
        payload_json=json.dumps({
            "attempt_id": "attempt-r-deferred",
            "not_before": future.isoformat(),
        }),
    ))
    store = _FakeStore(runs=runs, events_by_run_id=events_by_run_id, appended=[], status_updates=[])

    with patch(
        "fitcv_cp.reconciler.get_run_retry_settings",
        return_value=RetrySettings(
            maximum_attempts=3,
            initial_backoff_seconds=10,
            lease_seconds=900,
            reconciler_interval_seconds=30,
            error_detail_limit=2048,
        ),
    ), patch("fitcv_cp.reconciler.time.sleep") as sleep_mock:
        summary = reconcile_abandoned_attempts(
            store, now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        )

    assert summary.scanned_runs == 2
    assert summary.abandoned_attempts == 2
    assert any(
        event.run_id == "r-next" and event.stage == "run_retry_deferred"
        for event in store.appended
    )
    sleep_mock.assert_not_called()






def test_reconcile_abandoned_attempts_requeues_once_for_duplicate_expired_attempts() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="r1",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now,
    )
    first_started = now - datetime.timedelta(minutes=30)
    second_started = now - datetime.timedelta(minutes=10)
    payloads = [
        run_attempt_payload_v1(
            attempt_id="a1",
            status=RunStatus.RUNNING.value,
            lease_started_at=first_started,
            lease_expires_at=first_started + datetime.timedelta(minutes=5),
        ),
        run_attempt_payload_v1(
            attempt_id="a2",
            status=RunStatus.RUNNING.value,
            lease_started_at=second_started,
            lease_expires_at=second_started + datetime.timedelta(minutes=5),
        ),
    ]
    store = _FakeStore(
        runs=[run],
        events_by_run_id={
            "r1": [
                RunEvent(
                    run_id="r1",
                    event_id=f"ev-{index}",
                    stage="run_attempt",
                    level="info",
                    message="start",
                    created_at=started,
                    payload_json=json.dumps(payload, ensure_ascii=False),
                )
                for index, (started, payload) in enumerate(
                    [(first_started, payloads[0]), (second_started, payloads[1])],
                    start=1,
                )
            ]
        },
        appended=[],
        status_updates=[],
    )

    with patch(
        "fitcv_cp.reconciler.get_run_retry_settings",
        return_value=RetrySettings(
            maximum_attempts=3,
            initial_backoff_seconds=0,
            lease_seconds=900,
            reconciler_interval_seconds=30,
            error_detail_limit=2048,
        ),
    ), patch("fitcv_cp.reconciler.enqueue_run_with_job_id") as enqueue_mock:
        summary = reconcile_abandoned_attempts(store, now=now)

    assert summary.abandoned_attempts == 2
    assert summary.requeued_attempts == 1
    enqueue_mock.assert_called_once()

    terminal_attempts = [
        json.loads(event.payload_json)["attempt"]
        for event in store.appended
        if event.stage == "run_attempt"
    ]
    assert {attempt["attempt_id"] for attempt in terminal_attempts} == {"a1", "a2"}
    retry_flags = {
        attempt["attempt_id"]: attempt["retry"]["eligible"]
        for attempt in terminal_attempts
    }
    assert retry_flags == {"a1": False, "a2": True}


def test_reconcile_abandoned_attempts_honors_cancel_request_and_blocks_retry() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="r1",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now,
        cancel_requested_at=now - datetime.timedelta(seconds=5),
        cancel_requested_by="admin",
    )
    payload = run_attempt_payload_v1(
        attempt_id="a1",
        status=RunStatus.RUNNING.value,
        lease_expires_at=now - datetime.timedelta(seconds=1),
    )
    store = _FakeStore(
        runs=[run],
        events_by_run_id={
            "r1": [
                RunEvent(
                    run_id="r1",
                    event_id="ev-1",
                    stage="run_attempt",
                    level="info",
                    message="start",
                    created_at=now - datetime.timedelta(seconds=10),
                    payload_json=json.dumps(payload, ensure_ascii=False),
                )
            ]
        },
        appended=[],
        status_updates=[],
    )

    with patch(
        "fitcv_cp.reconciler.get_run_retry_settings",
        return_value=RetrySettings(
            maximum_attempts=3,
            initial_backoff_seconds=10,
            lease_seconds=900,
            reconciler_interval_seconds=30,
            error_detail_limit=2048,
        ),
    ):
        with patch("fitcv_cp.reconciler.enqueue_run_with_job_id") as enqueue_mock:
            summary = reconcile_abandoned_attempts(store, now=now)

    assert summary.abandoned_attempts == 1
    assert summary.requeued_attempts == 0
    assert summary.terminal_failed_runs == 0
    assert store.status_updates[0][1] == RunStatus.CANCELLED
    enqueue_mock.assert_not_called()


def test_reconcile_keeps_quiet_active_and_missing_lease_uncertain_runs_alive() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    quiet_run = PipelineRun(
        run_id="r-quiet",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now - datetime.timedelta(minutes=20),
    )
    uncertain_run = PipelineRun(
        run_id="r-missing-lease",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now - datetime.timedelta(minutes=20),
    )
    store = _FakeStore(
        runs=[quiet_run, uncertain_run],
        events_by_run_id={
            "r-quiet": [
                RunEvent(
                    run_id="r-quiet",
                    event_id="ev-q",
                    stage="run_attempt",
                    level="info",
                    message="start",
                    created_at=now - datetime.timedelta(minutes=19),
                    payload_json=json.dumps(
                        run_attempt_payload_v1(
                            attempt_id="aq",
                            status=RunStatus.RUNNING.value,
                            lease_expires_at=now + datetime.timedelta(minutes=5),
                        ),
                        ensure_ascii=False,
                    ),
                )
            ],
            "r-missing-lease": [
                RunEvent(
                    run_id="r-missing-lease",
                    event_id="ev-u",
                    stage="run_attempt",
                    level="info",
                    message="start",
                    created_at=now - datetime.timedelta(minutes=19),
                    payload_json=json.dumps(
                        run_attempt_payload_v1(
                            attempt_id="au",
                            status=RunStatus.RUNNING.value,
                            lease_expires_at=None,
                        ),
                        ensure_ascii=False,
                    ),
                )
            ],
        },
        appended=[],
        status_updates=[],
    )

    with patch(
        "fitcv_cp.reconciler.get_run_retry_settings",
        return_value=RetrySettings(
            maximum_attempts=3,
            initial_backoff_seconds=0,
            lease_seconds=900,
            reconciler_interval_seconds=30,
            error_detail_limit=2048,
        ),
    ), patch("fitcv_cp.reconciler.enqueue_run_with_job_id") as enqueue_mock:
        summary = reconcile_abandoned_attempts(store, now=now)

    assert summary.quiet_active_attempts == 1
    assert summary.uncertain_attempts == 1
    assert summary.abandoned_attempts == 0
    assert summary.requeued_attempts == 0
    assert summary.terminal_failed_runs == 0
    assert store.status_updates == []
    enqueue_mock.assert_not_called()
    assert len(store.appended) == 1
    assert store.appended[0].stage == "run_reconcile_diagnostic"


def test_reconcile_skips_requeue_when_atomic_abandon_sees_fresh_renewal() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="r-race",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now - datetime.timedelta(minutes=10),
    )
    store = _FakeStore(
        runs=[run],
        events_by_run_id={
            "r-race": [
                RunEvent(
                    run_id="r-race",
                    event_id="ev-r1",
                    stage="run_attempt",
                    level="info",
                    message="start",
                    created_at=now - datetime.timedelta(minutes=10),
                    payload_json=json.dumps(
                        run_attempt_payload_v1(
                            attempt_id="ar1",
                            status=RunStatus.RUNNING.value,
                            lease_expires_at=now - datetime.timedelta(seconds=5),
                        ),
                        ensure_ascii=False,
                    ),
                )
            ]
        },
        appended=[],
        status_updates=[],
    )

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
        "fitcv_cp.reconciler._abandon_attempt_in_sqlite",
        return_value={"transitioned": False, "reason": "lease_not_expired"},
    ), patch("fitcv_cp.reconciler.enqueue_run_with_job_id") as enqueue_mock:
        summary = reconcile_abandoned_attempts(store, now=now)

    assert summary.quiet_active_attempts == 1
    assert summary.abandoned_attempts == 0
    assert summary.requeued_attempts == 0
    assert store.appended == []
    assert store.status_updates == []
    enqueue_mock.assert_not_called()


def _retry_test_store(run: PipelineRun) -> _FakeStore:
    return _FakeStore(
        runs=[run],
        events_by_run_id={run.run_id: []},
        appended=[],
        status_updates=[],
    )


def test_retry_publication_confirmed_rejection_is_recorded_separately() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun("r-reject", RunStatus.RUNNING, "admin", "test", "jobs", "config", now)
    store = _retry_test_store(run)
    with patch(
        "fitcv_cp.reconciler.enqueue_run_with_job_id",
        side_effect=[ValueError("invalid job"), (run.run_id, "retry-r-reject-a-reject")],
    ) as enqueue:
        outcome = _requeue_run(
            store,
            run,
            attempt_id="a-reject",
            initial_backoff_seconds=0,
            now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        )
        retry_outcome = _requeue_run(
            store,
            run,
            attempt_id="a-reject",
            initial_backoff_seconds=0,
            now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        )
    assert outcome == "rejected"
    assert enqueue.call_count == 2
    assert enqueue.call_args.kwargs["queue_job_id"] == "retry-r-reject-a-reject"
    publication = [event for event in store.appended if event.stage == "run_retry_publication"]
    assert [json.loads(event.payload_json)["outcome"] for event in publication] == [
        "rejected",
        "accepted",
    ]

    assert retry_outcome == "accepted"


def test_retry_intent_persistence_failure_prevents_queue_publication() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun("r-no-intent", RunStatus.RUNNING, "admin", "test", "jobs", "config", now)
    store = _retry_test_store(run)
    store.append_event = lambda _event: {"persistence_status": "degraded"}
    with patch("fitcv_cp.reconciler.enqueue_run_with_job_id") as enqueue:
        outcome = _requeue_run(
            store,
            run,
            attempt_id="a-no-intent",
            initial_backoff_seconds=0,
            now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        )
    assert outcome == "uncertain"
    enqueue.assert_not_called()


def test_retry_timeout_with_unavailable_lookup_stays_uncertain_without_republish() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun("r-uncertain", RunStatus.RUNNING, "admin", "test", "jobs", "config", now)
    store = _retry_test_store(run)
    with patch("fitcv_cp.reconciler.enqueue_run_with_job_id", side_effect=TimeoutError("response lost")) as enqueue:
        outcome = _requeue_run(
            store,
            run,
            attempt_id="a-uncertain",
            initial_backoff_seconds=0,
            now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("disconnected"),
        )
        assert outcome == "uncertain"
        outcome = _requeue_run(
            store,
            run,
            attempt_id="a-uncertain",
            initial_backoff_seconds=0,
            now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("disconnected"),
        )
    assert outcome == "uncertain"
    enqueue.assert_called_once()
    publications = [event for event in store.appended if event.stage == "run_retry_publication"]
    assert [json.loads(event.payload_json)["outcome"] for event in publications] == ["uncertain"]


def test_retry_timeout_missing_lookup_stays_uncertain_and_does_not_republish() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun("r-missing", RunStatus.RUNNING, "admin", "test", "jobs", "config", now)
    store = _retry_test_store(run)
    with patch("fitcv_cp.reconciler.enqueue_run_with_job_id", side_effect=TimeoutError("response lost")) as enqueue:
        outcome = _requeue_run(
            store,
            run,
            attempt_id="a-missing",
            initial_backoff_seconds=0,
            now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        )
        retry_outcome = _requeue_run(
            store,
            run,
            attempt_id="a-missing",
            initial_backoff_seconds=0,
            now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        )
    assert outcome == "uncertain"
    assert retry_outcome == "uncertain"
    enqueue.assert_called_once()
    publications = [event for event in store.appended if event.stage == "run_retry_publication"]
    assert [json.loads(event.payload_json)["outcome"] for event in publications] == ["uncertain"]


def test_persisted_pending_or_uncertain_retry_with_missing_lookup_is_not_republished() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    for recorded_outcome in ("pending", "uncertain"):
        run = PipelineRun(
            f"r-{recorded_outcome}", RunStatus.RUNNING, "admin", "test", "jobs", "config", now
        )
        store = _retry_test_store(run)
        store.events_by_run_id[run.run_id].append(
            RunEvent(
                run_id=run.run_id,
                event_id=f"intent-{recorded_outcome}",
                stage="run_retry_intent",
                level="warning",
                message="Retry publication pending",
                created_at=now,
                payload_json=json.dumps(
                    {
                        "attempt_id": f"a-{recorded_outcome}",
                        "queue_job_id": f"retry-{run.run_id}-a-{recorded_outcome}",
                        "outcome": "pending",
                    }
                ),
            )
        )
        if recorded_outcome == "uncertain":
            store.events_by_run_id[run.run_id].append(
                RunEvent(
                    run_id=run.run_id,
                    event_id="publication-uncertain",
                    stage="run_retry_publication",
                    level="warning",
                    message="Retry queue publication uncertain",
                    created_at=now,
                    payload_json=json.dumps(
                        {
                            "attempt_id": f"a-{recorded_outcome}",
                            "queue_job_id": f"retry-{run.run_id}-a-{recorded_outcome}",
                            "outcome": "uncertain",
                        }
                    ),
                )
            )

        with patch("fitcv_cp.reconciler.enqueue_run_with_job_id") as enqueue:
            outcome = _requeue_run(
                store,
                run,
                attempt_id=f"a-{recorded_outcome}",
                initial_backoff_seconds=0,
                now=now,
                queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
            )

        assert outcome == "uncertain"
        enqueue.assert_not_called()


def test_accepted_retry_is_not_republished_during_duplicate_reconciliation() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun("r-duplicate", RunStatus.RUNNING, "admin", "test", "jobs", "config", now)
    store = _retry_test_store(run)
    with patch("fitcv_cp.reconciler.enqueue_run_with_job_id", return_value=(run.run_id, "retry-r-duplicate-a-duplicate")) as enqueue:
        first = _requeue_run(
            store,
            run,
            attempt_id="a-duplicate",
            initial_backoff_seconds=0,
            now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("active"),
        )
        second = _requeue_run(
            store,
            run,
            attempt_id="a-duplicate",
            initial_backoff_seconds=0,
            now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("active"),
        )
    assert first == second == "accepted"
    enqueue.assert_called_once()
    assert enqueue.call_args.kwargs["queue_job_id"] == "retry-r-duplicate-a-duplicate"


def test_retry_metadata_cas_preserves_replacement_worker_completion() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun("r-replaced", RunStatus.RUNNING, "admin", "test", "jobs", "config", now)
    run.row_revision = 7
    store = _retry_test_store(run)

    def reject_stale_transition(*_args, **_kwargs):
        run.status = RunStatus.SUCCEEDED
        return {"persistence_status": "degraded", "degradation_reason": "run_revision_conflict"}

    store.commit_run_lifecycle_transition = reject_stale_transition
    with patch("fitcv_cp.reconciler.enqueue_run_with_job_id", return_value=(run.run_id, "retry-r-replaced-a-replaced")):
        outcome = _requeue_run(
            store,
            run,
            attempt_id="a-replaced",
            initial_backoff_seconds=0,
            now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("active"),
        )
    assert outcome == "accepted_pending"
    assert run.status is RunStatus.SUCCEEDED
    assert store.status_updates == []


def test_deferred_retry_clears_stale_queue_binding_and_sets_queued() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="r-stale-binding",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now - datetime.timedelta(minutes=5),
        queue_job_id="stale-rq-job-1",
    )
    payload = run_attempt_payload_v1(
        attempt_id="a-stale-1",
        status=RunStatus.RUNNING.value,
        lease_expires_at=now - datetime.timedelta(seconds=5),
        rq_job_id="stale-rq-job-1",
    )
    store = _FakeStore(
        runs=[run],
        events_by_run_id={
            "r-stale-binding": [
                RunEvent(
                    run_id="r-stale-binding",
                    event_id="ev-start",
                    stage="run_attempt",
                    level="info",
                    message="start",
                    created_at=now - datetime.timedelta(minutes=1),
                    payload_json=json.dumps(payload, ensure_ascii=False),
                )
            ]
        },
        appended=[],
        status_updates=[],
    )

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
        patch("fitcv_cp.reconciler.enqueue_run_with_job_id") as enqueue_mock,
    ):
        summary = reconcile_abandoned_attempts(
            store,
            now=now,
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        )

    assert summary.abandoned_attempts == 1
    assert summary.requeued_attempts == 0
    assert run.status is RunStatus.QUEUED
    assert run.queue_job_id == ""
    enqueue_mock.assert_not_called()


def test_deferred_retry_schedules_wakeup_and_publishes_without_page_access() -> None:
    now = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=15)
    run = PipelineRun(
        run_id="r-wakeup",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now - datetime.timedelta(minutes=5),
        queue_job_id="stale-wakeup-job",
    )
    payload = run_attempt_payload_v1(
        attempt_id="a-wakeup-1",
        status=RunStatus.RUNNING.value,
        lease_expires_at=now - datetime.timedelta(seconds=1),
        rq_job_id="stale-wakeup-job",
    )
    store = _FakeStore(
        runs=[run],
        events_by_run_id={
            "r-wakeup": [
                RunEvent(
                    run_id="r-wakeup",
                    event_id="ev-start",
                    stage="run_attempt",
                    level="info",
                    message="start",
                    created_at=now - datetime.timedelta(minutes=1),
                    payload_json=json.dumps(payload, ensure_ascii=False),
                )
            ]
        },
        appended=[],
        status_updates=[],
    )

    scheduled: list[tuple[float, object]] = []

    class _FakeTimer(_ControlledRetryTimer):
        def start(self):
            super().start()
            scheduled.append((self.interval, self.function))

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
        patch("fitcv_cp.reconciler.threading.Timer", _FakeTimer),
        patch(
            "fitcv_cp.reconciler.enqueue_run_with_job_id",
            return_value=("r-wakeup", "retry-r-wakeup-a-wakeup-1"),
        ) as enqueue_mock,
    ):
        probe = lambda *_args, **_kwargs: QueueProbeResult("missing")
        summary = reconcile_abandoned_attempts(store, now=now, queue_probe=probe)
        assert summary.abandoned_attempts == 1
        assert summary.requeued_attempts == 0
        assert len(scheduled) == 1
        assert scheduled[0][0] == 10.0
        enqueue_mock.assert_not_called()

        # Simulate the scheduled timer firing at eligible time without any manual pass.
        scheduled[0][1]()

    enqueue_mock.assert_called_once()
    assert enqueue_mock.call_args.kwargs["queue_job_id"] == "retry-r-wakeup-a-wakeup-1"
    assert run.status is RunStatus.QUEUED
    assert run.queue_job_id == "retry-r-wakeup-a-wakeup-1"


def test_deferred_queued_attempt_without_queue_binding_publishes_after_deadline() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="r-unbound-deferred",
        status=RunStatus.QUEUED,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now - datetime.timedelta(minutes=5),
        queue_job_id="",
    )
    abandoned_payload = run_attempt_payload_v1(
        attempt_id="a-unbound-1",
        status="abandoned",
        lease_expires_at=now - datetime.timedelta(seconds=30),
    )
    not_before = now + datetime.timedelta(seconds=10)
    store = _FakeStore(
        runs=[run],
        events_by_run_id={
            "r-unbound-deferred": [
                RunEvent(
                    run_id="r-unbound-deferred",
                    event_id="ev-abandoned",
                    stage="run_attempt",
                    level="warning",
                    message="abandoned",
                    created_at=now - datetime.timedelta(seconds=10),
                    payload_json=json.dumps(abandoned_payload, ensure_ascii=False),
                ),
                RunEvent(
                    run_id="r-unbound-deferred",
                    event_id="ev-deferred",
                    stage="run_retry_deferred",
                    level="info",
                    message="deferred",
                    created_at=now,
                    payload_json=json.dumps(
                        {"attempt_id": "a-unbound-1", "not_before": not_before.isoformat()},
                        ensure_ascii=False,
                    ),
                ),
            ]
        },
        appended=[],
        status_updates=[],
    )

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
            return_value=("r-unbound-deferred", "retry-r-unbound-deferred-a-unbound-1"),
        ) as enqueue_mock,
    ):
        before_deadline = reconcile_abandoned_attempts(
            store,
            now=now + datetime.timedelta(seconds=5),
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        )
        assert before_deadline.requeued_attempts == 0
        enqueue_mock.assert_not_called()

        after_deadline = reconcile_abandoned_attempts(
            store,
            now=now + datetime.timedelta(seconds=10),
            queue_probe=lambda *_args, **_kwargs: QueueProbeResult("missing"),
        )

    assert after_deadline.requeued_attempts == 1
    enqueue_mock.assert_called_once()
    assert enqueue_mock.call_args.kwargs["queue_job_id"] == "retry-r-unbound-deferred-a-unbound-1"
    assert run.queue_job_id == "retry-r-unbound-deferred-a-unbound-1"
