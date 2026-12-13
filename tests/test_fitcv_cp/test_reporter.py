"""
@meta
type: test
scope: unit
domain: admin_ui
covers:
  - control-plane reporting behavior
excludes:
  - live remote database or queue integrations
tags:
  - fast
  - ci-safe
"""

import datetime
import json
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from fitcv_cp import reporter as reporter_module
from fitcv_cp.reporter import PipelineReporter, ProcessEventDeliveryLoop


@pytest.fixture(autouse=True)
def _isolate_telemetry_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "FITCV_LANGFUSE_ENABLED",
        "FITCV_LANGFUSE_RICH_IO_ENABLED",
        "FITCV_LANGFUSE_PROJECT_PUBLIC_KEY",
        "FITCV_LANGFUSE_PROJECT_SECRET_KEY",
        "FITCV_LANGFUSE_BASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    reporter_module._reset_process_delivery_state_after_fork()
    yield
    reporter_module._reset_process_delivery_state_after_fork()


def _configure_langfuse_sink(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FITCV_LANGFUSE_RICH_IO_ENABLED", "true")
    monkeypatch.setenv("FITCV_LANGFUSE_PROJECT_PUBLIC_KEY", "public")
    monkeypatch.setenv("FITCV_LANGFUSE_PROJECT_SECRET_KEY", "secret")
    monkeypatch.setenv("FITCV_LANGFUSE_BASE_URL", "https://langfuse.invalid")


def test_reporter_emits_event():
    """@proves admin_control_plane_core.pipelinereporter-integration
    @proves run_lifecycle_controls.full-audit-trail-in-pipeline-run-events
    """
    reporter = PipelineReporter(run_id="r1")
    with patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("pipeline_start", "info", "Run started")
    append_mock.assert_called_once()


def test_reporter_does_not_retry_pending_deliveries_on_emission() -> None:
    reporter = PipelineReporter(run_id="r1")
    with patch("fitcv_cp.reporter.retry_pending_process_event_deliveries") as retry_mock, \
         patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}):
        reporter.emit("job_outcome", "info", "done")

    retry_mock.assert_not_called()


def test_reporter_persists_local_event_without_bq():
    """@proves admin_control_plane_core.pipelinereporter-integration"""
    reporter = PipelineReporter(run_id="r1")
    with patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("pipeline_start", "info", "ok")
    append_mock.assert_called_once()


def test_delivery_loop_final_drain_completes_before_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_langfuse_sink(monkeypatch)
    calls: list[int] = []
    with patch(
        "fitcv_cp.reporter.retry_pending_process_event_deliveries",
        side_effect=lambda *, limit, shutdown_deadline: calls.append(limit) or 0,
    ):
        ProcessEventDeliveryLoop(limit=20).stop(final_drain=True)
    assert calls == [20]


def test_delivery_loop_shutdown_deadline_does_not_wait_for_slow_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_langfuse_sink(monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    calls: list[float | None] = []

    def slow_retry(*, limit: int, shutdown_deadline: float | None = None) -> int:
        calls.append(shutdown_deadline)
        if shutdown_deadline is not None:
            return 0
        entered.set()
        release.wait(2)
        return 0

    with patch("fitcv_cp.reporter.retry_pending_process_event_deliveries", side_effect=slow_retry):
        loop = ProcessEventDeliveryLoop(limit=20, interval_seconds=0.1).start()
        assert entered.wait(1)
        started = time.monotonic()
        loop.stop(final_drain=True, shutdown_deadline=started + 0.05)
        elapsed = time.monotonic() - started
    release.set()
    if loop._thread is not None:
        loop._thread.join(timeout=1)
    assert elapsed < 0.5
    assert len(calls) == 2
    assert calls[0] is None
    assert calls[1] is not None


def test_final_drain_skips_claim_when_request_timeout_exceeds_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv_cp import reporter

    _configure_langfuse_sink(monkeypatch)
    with patch.object(reporter, "claim_process_event_deliveries") as claim_mock, patch.object(
        reporter, "deliver_process_event"
    ) as deliver_mock:
        started = time.monotonic()
        deadline = started + 0.2
        ProcessEventDeliveryLoop(limit=20).stop(
            final_drain=True,
            shutdown_deadline=deadline,
        )
        elapsed = time.monotonic() - started

    assert elapsed <= 0.5
    claim_mock.assert_not_called()
    deliver_mock.assert_not_called()


def test_retry_uses_stored_rich_contract(tmp_path, monkeypatch) -> None:
    from fitcv_cp import reporter

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    monkeypatch.setenv("FITCV_LANGFUSE_RICH_IO_ENABLED", "true")
    contract = {
        "status": "ready",
        "degradation_reason": None,
        "input": {"stage": "normalize", "payload": {"source": "stored"}},
        "output": {"event_status": "emitted"},
    }
    event = reporter.build_process_event(
        process_type="pipeline",
        process_id="run-rich-contract",
        operation="normalize",
        state="recorded",
        level="info",
        message="done",
        payload={"langfuse_rich_io": contract},
    )
    reporter.append_event(event, delivery_sinks=("langfuse",))
    seen: list[dict[str, object] | None] = []
    with patch.object(
        reporter,
        "deliver_process_event",
        side_effect=lambda event, *, rich_contract, delivery_claim_id: seen.append(rich_contract) or ("degraded", "failed"),
    ):
        assert reporter.retry_pending_process_event_deliveries(limit=1) == 0
    assert seen == [contract]


def test_remote_delivery_failure_stays_outside_emit_and_marks_retryable(tmp_path, monkeypatch) -> None:
    from fitcv_cp import reporter

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    monkeypatch.setenv("FITCV_LANGFUSE_RICH_IO_ENABLED", "true")
    monkeypatch.setenv("FITCV_LANGFUSE_PROJECT_PUBLIC_KEY", "public")
    monkeypatch.setenv("FITCV_LANGFUSE_PROJECT_SECRET_KEY", "secret")
    monkeypatch.setenv("FITCV_LANGFUSE_BASE_URL", "https://langfuse.invalid")
    monkeypatch.setattr(reporter.httpx, "post", lambda **_kwargs: (_ for _ in ()).throw(TimeoutError("timeout")))

    reporter.PipelineReporter("run-remote-failure").emit("pipeline_start", "info", "started")
    assert reporter.retry_pending_process_event_deliveries(limit=1) == 0

    with sqlite3.connect(tmp_path / "fitcv.sqlite3") as conn:
        status = conn.execute(
            "SELECT status FROM process_event_deliveries WHERE event_id IN "
            "(SELECT event_id FROM process_events WHERE process_id=?)",
            ("run-remote-failure",),
        ).fetchone()
    assert status == ("failed",)


def _obsolete_test_reporter_payload_serialized():
    """@proves admin_control_plane_core.pipelinereporter-integration"""
    reporter = PipelineReporter(run_id="r1")
    with patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("layer3_filter", "error", "timeout", payload={"retries": 3})
    event = append_mock.call_args.args[0]
    assert event.level == "error"
    assert "retries" in str(event.payload_json or "")
    payload = json.loads(str(event.payload_json or "{}"))
    telemetry_export = dict(payload.get("telemetry_export") or {})
    trace_context = dict(payload.get("trace_context") or {})
    assert telemetry_export.get("status") in {"disabled", "degraded", "export_enabled"}
    assert str(trace_context.get("trace_id") or "").strip()
    assert str(trace_context.get("span_id") or "").strip()
    assert str(trace_context.get("parent_span_id") or "").strip()


def _obsolete_test_reporter_langfuse_rich_io_disabled_by_default():
    reporter = PipelineReporter(run_id="r1")
    with patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("pipeline_start", "info", "ok")
    event = append_mock.call_args[0][0]
    payload = json.loads(str(event.payload_json or "{}"))
    rich = dict(payload.get("langfuse_rich_io") or {})
    native = dict(payload.get("langfuse_rich_io_native") or {})
    assert rich.get("status") == "disabled"
    assert rich.get("degradation_reason") == "langfuse_rich_io_disabled"
    assert native.get("status") == "disabled"


def _obsolete_test_reporter_langfuse_rich_io_redacts_and_truncates(monkeypatch):
    monkeypatch.setenv("FITCV_LANGFUSE_RICH_IO_ENABLED", "true")
    reporter = PipelineReporter(run_id="r1")
    long_text = "x" * 700
    payload = {
        "api_key": "abc-123",
        "nested": {
            "password": "super-secret",
            "notes": long_text,
        },
    }
    with patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("cv_analysis", "info", long_text, payload=payload)
    event = append_mock.call_args[0][0]
    emitted = json.loads(str(event.payload_json or "{}"))
    rich = dict(emitted.get("langfuse_rich_io") or {})
    assert rich.get("status") == "ready"
    rich_input = dict(rich.get("input") or {})
    rich_payload = dict(rich_input.get("payload") or {})
    assert rich_payload.get("api_key") == "[REDACTED]"
    nested = dict(rich_payload.get("nested") or {})
    assert nested.get("password") == "[REDACTED]"
    assert str(nested.get("notes") or "").endswith("...[truncated]")


def _obsolete_test_reporter_langfuse_rich_io_stage_specific_snapshots(monkeypatch):
    monkeypatch.setenv("FITCV_LANGFUSE_RICH_IO_ENABLED", "true")
    reporter = PipelineReporter(run_id="r1")
    payload = {
        "input_snapshot": {"total_jobs": 7, "token": "abc"},
        "output_snapshot": {"passed_filter": 2},
    }
    with patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("layer4_cv_analysis", "info", "cv analysis complete", payload=payload)
    event = append_mock.call_args[0][0]
    emitted = json.loads(str(event.payload_json or "{}"))
    rich = dict(emitted.get("langfuse_rich_io") or {})
    native = dict(emitted.get("langfuse_rich_io_native") or {})
    rich_input = dict(rich.get("input") or {})
    rich_output = dict(rich.get("output") or {})
    assert rich_input.get("stage_family") == "cv_analysis"
    snapshot_in = dict(rich_input.get("input_snapshot") or {})
    assert snapshot_in.get("token") == "abc"
    snapshot_out = dict(rich_output.get("output_snapshot") or {})
    assert snapshot_out.get("passed_filter") == 2
    assert native.get("status") == "superseded_by_span_contract"


def _obsolete_test_reporter_langfuse_rich_io_native_sent(monkeypatch):
    monkeypatch.setenv("FITCV_LANGFUSE_RICH_IO_ENABLED", "true")
    monkeypatch.setenv("FITCV_LANGFUSE_PROJECT_PUBLIC_KEY", "pk-local")
    monkeypatch.setenv("FITCV_LANGFUSE_PROJECT_SECRET_KEY", "sk-local")
    monkeypatch.setenv("FITCV_LANGFUSE_BASE_URL", "http://localhost:3000")
    monkeypatch.setenv("FITCV_LANGFUSE_ENABLED", "true")
    reporter = PipelineReporter(run_id="r1")
    payload = {"latency_ms": 250}
    post_response = MagicMock()
    post_response.status_code = 200
    with patch("fitcv_cp.reporter.httpx.post", return_value=post_response) as post_mock, \
         patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("layer1b_pre_filter", "info", "pre-filter done", payload=payload)
    event = append_mock.call_args[0][0]
    emitted = json.loads(str(event.payload_json or "{}"))
    native = dict(emitted.get("langfuse_rich_io_native") or {})
    assert native.get("status").startswith("sent:")
    assert native.get("degradation_reason") is None
    post_mock.assert_called_once()


def _obsolete_test_reporter_langfuse_rich_io_native_emits_observation_for_latency(monkeypatch):
    monkeypatch.setenv("FITCV_LANGFUSE_RICH_IO_ENABLED", "true")
    monkeypatch.setenv("FITCV_LANGFUSE_PROJECT_PUBLIC_KEY", "pk-local")
    monkeypatch.setenv("FITCV_LANGFUSE_PROJECT_SECRET_KEY", "sk-local")
    monkeypatch.setenv("FITCV_LANGFUSE_BASE_URL", "http://localhost:3000")
    reporter = PipelineReporter(run_id="r1")
    payload = {
        "latency_ms": 1234,
        "input_snapshot": {"ranked_jobs": 2},
        "output_snapshot": {"ready_for_generation": 1},
    }
    with patch("fitcv_cp.reporter.httpx.post") as post_mock, \
         patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}):
        reporter.emit("layer4_cv_analysis", "info", "analysis complete", payload=payload)
    post_mock.assert_not_called()


def test_reporter_langfuse_rich_io_coerces_scalar_cost(monkeypatch):
    monkeypatch.setenv("FITCV_LANGFUSE_RICH_IO_ENABLED", "true")
    reporter = PipelineReporter(run_id="r1")
    with patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("layer4_cv_generation_result", "info", "generated", payload={"cost_usd": 0.123})
    event = append_mock.call_args[0][0]
    emitted = json.loads(str(event.payload_json or "{}"))
    rich = dict(emitted.get("langfuse_rich_io") or {})
    rich_output = dict(rich.get("output") or {})
    assert rich_output.get("cost") == {"total": 0.123, "currency": "usd"}


def test_reporter_keeps_job_outcome_payload_minimal() -> None:
    reporter = PipelineReporter(run_id="r1")
    payload = {
        "job_key": "input:0",
        "stage": "cv_analysis",
        "outcome": "blocked",
        "reason_code": "reranker_fit_below_threshold",
        "outcome_fingerprint": "sha256:outcome",
        "evidence_ref": {
            "artifact": "cv_analysis.json",
            "fingerprint": "sha256:evidence",
            "record_key": "input:0",
        },
    }

    with patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("job_outcome", "info", "input:0 blocked", payload=payload)

    event = append_mock.call_args.args[0]
    assert json.loads(str(event.payload_json or "{}")) == payload

def _obsolete_test_reporter_reuses_active_trace_context_when_available():
    reporter = PipelineReporter(run_id="r1")
    active_context = {
        "trace_id": "a" * 32,
        "span_id": "b" * 16,
        "parent_span_id": "c" * 16,
    }
    with patch("fitcv_cp.reporter.current_trace_context", return_value=active_context), \
         patch("fitcv_cp.reporter.build_trace_context") as build_trace_context_mock, \
         patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("pipeline_start", "info", "ok")
    build_trace_context_mock.assert_not_called()
    event = append_mock.call_args[0][0]
    emitted = json.loads(str(event.payload_json or "{}"))
    assert emitted.get("trace_context") == active_context


def _obsolete_test_reporter_uses_bounded_fallback_without_emitting_span_when_no_active_context():
    reporter = PipelineReporter(run_id="r1")
    fallback_context = {
        "trace_id": "d" * 32,
        "span_id": "e" * 16,
        "parent_span_id": "f" * 16,
    }
    with patch("fitcv_cp.reporter.current_trace_context", return_value=None), \
         patch("fitcv_cp.reporter.build_trace_context", return_value=fallback_context) as build_trace_context_mock, \
         patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("pipeline_start", "info", "ok")
    build_trace_context_mock.assert_called_once_with(
        "run:r1:stage:pipeline_start:message:ok",
        emit_otel_span=False,
    )
    event = append_mock.call_args[0][0]
    emitted = json.loads(str(event.payload_json or "{}"))
    assert emitted.get("trace_context") == fallback_context




def test_reporter_persists_without_native_remote_delivery(monkeypatch) -> None:
    from fitcv_cp import reporter

    calls = []
    monkeypatch.setattr(reporter, "append_process_event", lambda event, **kwargs: calls.append(("persist", event)) or {"persistence_status": "persisted", "persistence_backend": "sqlite"})
    monkeypatch.setattr(reporter, "current_trace_context", lambda: {"trace_id": "trace"})
    monkeypatch.setattr(reporter, "telemetry_export_status", lambda: {"status": "enabled"})

    reporter.PipelineReporter("run-1").emit("enrich", "info", "started", {"attempt": 1})

    assert [call[0] for call in calls] == ["persist"]
    persisted = calls[0][1]
    assert persisted.process_type == "pipeline"
    assert persisted.process_id == "run-1"
    assert persisted.operation == "enrich"
    assert persisted.trace_context_json == '{"trace_id":"trace"}'


def test_durable_pending_delivery_retries_and_succeeds_after_failure(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv_cp import reporter, sqlite_store

    db_path = tmp_path / "fitcv.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    _configure_langfuse_sink(monkeypatch)
    profile_path = tmp_path / "candidate_profile.yaml"
    profile_path.write_text("experiences: []\nskills: []\nprojects: []\nachievements: []\npreferences: {}\n", encoding="utf-8")
    sqlite_store.startup_control_plane_database(db_path, profile_path)

    attempts = {"count": 0}

    def flaky_post(*_args, **_kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise TimeoutError("transient timeout")
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(reporter.httpx, "post", flaky_post)

    reporter.PipelineReporter("run-durable-retry").emit("pipeline_start", "info", "started")
    assert reporter.retry_pending_process_event_deliveries(limit=5) == 0

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT status, attempt_count, lease_id FROM process_event_deliveries WHERE event_id IN "
            "(SELECT event_id FROM process_events WHERE process_id=?)",
            ("run-durable-retry",),
        ).fetchone()
        assert row == ("failed", 1, None)
        conn.execute(
            "UPDATE process_event_deliveries SET next_attempt_at = ?",
            (datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc).isoformat(),),
        )
        conn.commit()

    assert reporter.retry_pending_process_event_deliveries(limit=5) == 1
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT status, attempt_count, lease_id FROM process_event_deliveries WHERE event_id IN "
            "(SELECT event_id FROM process_events WHERE process_id=?)",
            ("run-durable-retry",),
        ).fetchone()
    assert row == ("delivered", 2, None)


@pytest.mark.parametrize(
    "env_overrides",
    [
        {},
        {
            "FITCV_LANGFUSE_ENABLED": "false",
            "FITCV_LANGFUSE_RICH_IO_ENABLED": "true",
            "FITCV_LANGFUSE_PROJECT_PUBLIC_KEY": "pk",
            "FITCV_LANGFUSE_PROJECT_SECRET_KEY": "sk",
            "FITCV_LANGFUSE_BASE_URL": "https://langfuse.invalid",
        },
        {
            "FITCV_LANGFUSE_RICH_IO_ENABLED": "true",
            "FITCV_LANGFUSE_BASE_URL": "https://langfuse.invalid",
        },
        {
            "FITCV_LANGFUSE_RICH_IO_ENABLED": "true",
            "FITCV_LANGFUSE_PROJECT_PUBLIC_KEY": "pk",
            "FITCV_LANGFUSE_PROJECT_SECRET_KEY": "sk",
        },
    ],
)
def test_disabled_sink_skips_polling_final_drain_and_delivery_enqueue(
    tmp_path, monkeypatch: pytest.MonkeyPatch, env_overrides: dict[str, str]
) -> None:
    from fitcv_cp import reporter, sqlite_store

    db_path = tmp_path / "idle.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    profile_path = tmp_path / "candidate_profile.yaml"
    profile_path.write_text("experiences: []\nskills: []\nprojects: []\nachievements: []\npreferences: {}\n", encoding="utf-8")
    sqlite_store.startup_control_plane_database(db_path, profile_path)
    for key, value in env_overrides.items():
        monkeypatch.setenv(key, value)

    assert reporter.has_configured_process_event_delivery_sink() is False
    assert reporter.configured_process_event_delivery_sinks() == ()

    with patch.object(reporter, "claim_process_event_deliveries") as claim_mock, patch.object(
        reporter, "retry_pending_process_event_deliveries"
    ) as retry_mock:
        loop = reporter.ProcessEventDeliveryLoop(limit=20, interval_seconds=0.1).start()
        assert loop.is_running is False
        assert loop._thread is None
        loop.stop(final_drain=True)
        assert reporter.acquire_process_event_delivery_loop(limit=20) is None
        assert reporter.get_active_process_event_delivery_loop() is None

    claim_mock.assert_not_called()
    retry_mock.assert_not_called()

    reporter.PipelineReporter("run-idle-sink").emit("pipeline_start", "info", "started")
    with sqlite3.connect(db_path) as conn:
        events_count = conn.execute(
            "SELECT COUNT(*) FROM process_events WHERE process_id=?",
            ("run-idle-sink",),
        ).fetchone()[0]
        deliveries_count = conn.execute(
            "SELECT COUNT(*) FROM process_event_deliveries",
        ).fetchone()[0]
    assert events_count == 1
    assert deliveries_count == 0


def test_single_drainer_ownership_shared_across_concurrent_runs(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv_cp import reporter, sqlite_store, worker_job
    from fitcv_cp.backend_runtime import set_backend_runtime
    from fitcv_cp.models import PipelineRun, RunStatus

    db_path = tmp_path / "concurrent.sqlite3"
    jobs_path = tmp_path / "jobs.json"
    jobs_path.write_text('[{"title":"Engineer","company":"Acme","job_url":"https://example.test/1","description":"Python"}]', encoding="utf-8")
    profile_path = tmp_path / "candidate_profile.yaml"
    profile_path.write_text("experiences: []\nskills: []\nprojects: []\nachievements: []\npreferences: {}\n", encoding="utf-8")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    _configure_langfuse_sink(monkeypatch)
    set_backend_runtime(None)
    sqlite_store.startup_control_plane_database(db_path, profile_path)

    for run_id in ("run-conc-1", "run-conc-2"):
        sqlite_store.insert_run(
            PipelineRun(
                run_id=run_id,
                status=RunStatus.QUEUED,
                triggered_by="tester",
                trigger_source="test",
                jobs_path=str(jobs_path),
                config_path=".env.yaml",
                created_at=datetime.datetime.now(datetime.timezone.utc),
            )
        )

    lifecycle_events: list[str] = []

    class TrackingLoop:
        def __init__(self, *, limit: int) -> None:
            self.limit = limit
            lifecycle_events.append("init")

        def start(self) -> "TrackingLoop":
            lifecycle_events.append("start")
            return self

        def stop(self, *, final_drain: bool = False, shutdown_deadline: float | None = None) -> None:
            lifecycle_events.append(f"stop:{final_drain}")

    barrier = threading.Barrier(2)
    observed_loops: list[object] = []

    def stub_run_pipeline(**kwargs):
        observed_loops.append(reporter.get_active_process_event_delivery_loop())
        barrier.wait(timeout=5.0)
        return {
            "run_id": kwargs["run_id"],
            "total_jobs": 1,
            "passed_filter": 1,
            "ranked": 1,
            "cvs_generated": 0,
        }

    with patch.object(reporter, "ProcessEventDeliveryLoop", TrackingLoop), patch.object(
        worker_job, "run_pipeline", side_effect=stub_run_pipeline
    ), patch.object(worker_job, "persist_terminal_run_artifact_mirror"):
        t1 = threading.Thread(
            target=worker_job.execute_pipeline_run,
            kwargs={"run_id": "run-conc-1", "jobs_path": str(jobs_path), "config_path": ".env.yaml"},
        )
        t2 = threading.Thread(
            target=worker_job.execute_pipeline_run,
            kwargs={"run_id": "run-conc-2", "jobs_path": str(jobs_path), "config_path": ".env.yaml"},
        )
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

    assert lifecycle_events == ["init", "start", "stop:True"]
    assert len(observed_loops) == 2
    assert observed_loops[0] is not None
    assert observed_loops[0] is observed_loops[1]
    assert reporter.get_active_process_event_delivery_loop() is None


def test_queue_simple_worker_owns_single_drainer_across_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv_cp import queue as queue_module
    from fitcv_cp import reporter

    _configure_langfuse_sink(monkeypatch)
    lifecycle_events: list[str] = []

    class TrackingLoop:
        def __init__(self, *, limit: int) -> None:
            lifecycle_events.append(f"init:{limit}")

        def start(self) -> "TrackingLoop":
            lifecycle_events.append("start")
            return self

        def stop(self, *, final_drain: bool = False, shutdown_deadline: float | None = None) -> None:
            lifecycle_events.append(f"stop:{final_drain}")

    class FakeSimpleWorker:
        def __init__(self, queues, connection=None) -> None:
            self.queues = queues
            self.connection = connection

        def work(self) -> None:
            outer = reporter.get_active_process_event_delivery_loop()
            assert outer is not None
            lease1 = reporter.acquire_process_event_delivery_loop(limit=20)
            assert lease1 is not None and lease1.loop is outer
            reporter.release_process_event_delivery_loop(lease1, final_drain=True)
            assert reporter.get_active_process_event_delivery_loop() is outer

    with patch.object(reporter, "ProcessEventDeliveryLoop", TrackingLoop), patch.object(
        queue_module.redis, "from_url", return_value=object()
    ), patch.object(queue_module, "Queue", return_value=object()):
        queue_module.run_simple_worker("redis://localhost:6379/0", worker_cls=FakeSimpleWorker)

    assert lifecycle_events == ["init:20", "start", "stop:True"]
    assert reporter.get_active_process_event_delivery_loop() is None


def test_bounded_shutdown_bounds_unattempted_claim_lease(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv_cp import reporter, sqlite_store

    db_path = tmp_path / "bounded-lease.sqlite3"
    profile_path = tmp_path / "candidate_profile.yaml"
    profile_path.write_text("experiences: []\nskills: []\nprojects: []\nachievements: []\npreferences: {}\n", encoding="utf-8")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    _configure_langfuse_sink(monkeypatch)
    sqlite_store.startup_control_plane_database(db_path, profile_path)

    for idx in range(2):
        reporter.PipelineReporter("run-bounded-lease").emit("pipeline_start", "info", f"msg-{idx}")

    recorded_leases: list[int] = []
    real_claim = reporter.claim_process_event_deliveries

    def spying_claim(**kwargs):
        recorded_leases.append(int(kwargs["lease_seconds"]))
        return real_claim(**kwargs)

    monkeypatch.setattr(reporter, "claim_process_event_deliveries", spying_claim)
    monkeypatch.setattr(
        reporter.httpx,
        "post",
        lambda *_args, **_kwargs: time.sleep(0.35) or SimpleNamespace(status_code=503),
    )

    deadline = time.monotonic() + 5.2
    delivered = reporter.retry_pending_process_event_deliveries(limit=20, shutdown_deadline=deadline)
    assert delivered == 0
    assert len(recorded_leases) == 1
    assert recorded_leases[0] <= 7


def test_artifact_availability_not_delayed_by_slow_or_failing_telemetry(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv_cp import reporter, sqlite_store, worker_job
    from fitcv_cp.backend_runtime import set_backend_runtime
    from fitcv_cp.models import PipelineRun, RunStatus

    db_path = tmp_path / "artifacts-fast.sqlite3"
    jobs_path = tmp_path / "jobs.json"
    jobs_path.write_text('[{"title":"Engineer","company":"Acme","job_url":"https://example.test/1","description":"Python"}]', encoding="utf-8")
    profile_path = tmp_path / "candidate_profile.yaml"
    profile_path.write_text("experiences: []\nskills: []\nprojects: []\nachievements: []\npreferences: {}\n", encoding="utf-8")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    _configure_langfuse_sink(monkeypatch)
    set_backend_runtime(None)
    sqlite_store.startup_control_plane_database(db_path, profile_path)

    sqlite_store.insert_run(
        PipelineRun(
            run_id="run-fast-artifacts",
            status=RunStatus.QUEUED,
            triggered_by="tester",
            trigger_source="test",
            jobs_path=str(jobs_path),
            config_path=".env.yaml",
            created_at=datetime.datetime.now(datetime.timezone.utc),
        )
    )

    unblock_http = threading.Event()
    http_entered = threading.Event()

    def hanging_post(*_args, **_kwargs):
        http_entered.set()
        unblock_http.wait(timeout=5.0)
        raise TimeoutError("langfuse hung")

    monkeypatch.setattr(reporter.httpx, "post", hanging_post)

    def stub_run_pipeline(**kwargs):
        kwargs["reporter"].emit("pipeline_start", "info", "Run started")
        return {
            "run_id": kwargs["run_id"],
            "total_jobs": 1,
            "passed_filter": 1,
            "ranked": 1,
            "cvs_generated": 1,
            "results_export": [
                {
                    "job_url": "https://example.test/1",
                    "title": "Engineer",
                    "company": "Acme",
                    "baseline_fit": 0.9,
                    "baseline_fit_label": "strong",
                }
            ],
            "cv_generation_debug_records": [
                {
                    "job_url": "https://example.test/1",
                    "status": "accepted",
                    "markdown_final": "# Tailored CV\n\n- Python\n",
                    "structured_cv_final": {"name": "Candidate"},
                }
            ],
        }

    with reporter.process_event_delivery_owner(
        limit=20, final_drain=True, shutdown_timeout_seconds=0.1
    ):
        with patch.object(worker_job, "run_pipeline", side_effect=stub_run_pipeline), patch.object(
            worker_job, "persist_terminal_run_artifact_mirror"
        ):
            started = time.monotonic()
            worker_job.execute_pipeline_run(
                run_id="run-fast-artifacts",
                jobs_path=str(jobs_path),
                config_path=".env.yaml",
            )
            elapsed = time.monotonic() - started

        # Successful run status and CV/export artifacts must be immediately available
        # without waiting for slow/failing telemetry HTTP.
        assert elapsed < 1.5
        persisted_run = sqlite_store.get_run("run-fast-artifacts")
        assert persisted_run is not None
        assert persisted_run.status is RunStatus.SUCCEEDED
        assert persisted_run.cv_generation_debug_json
        assert "Tailored CV" in persisted_run.cv_generation_debug_json
        assert persisted_run.results_export_json

    unblock_http.set()
    if http_entered.is_set():
        # Wait briefly for daemon HTTP stub thread to unwind cleanly after test release.
        time.sleep(0.05)
