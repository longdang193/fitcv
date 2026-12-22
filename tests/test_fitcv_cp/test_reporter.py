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
import json
from unittest.mock import patch

import pytest

from fitcv_cp.reporter import PipelineReporter

def test_reporter_emits_event():
    """@proves admin_control_plane_core.pipelinereporter-integration
    @proves run_lifecycle_controls.full-audit-trail-in-pipeline-run-events
    """
    reporter = PipelineReporter(run_id="r1")
    with patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("pipeline_start", "info", "Run started")
    append_mock.assert_called_once()


def test_reporter_persists_local_event_without_bq():
    """@proves admin_control_plane_core.pipelinereporter-integration"""
    reporter = PipelineReporter(run_id="r1")
    with patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        reporter.emit("pipeline_start", "info", "ok")
    append_mock.assert_called_once()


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


def test_reporter_ignores_legacy_export_environment_and_persists_locally(tmp_path, monkeypatch):
    import httpx
    import sqlite3
    from fitcv_cp import sqlite_store
    from fitcv.trace_context import local_trace_scope
    import threading

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    monkeypatch.setenv("FITCV_OTEL_ENABLED", "true")
    monkeypatch.setenv("FITCV_OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.invalid/v1/traces")
    monkeypatch.setenv("FITCV_LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("FITCV_LANGFUSE_RICH_IO_ENABLED", "true")
    monkeypatch.setenv("FITCV_LANGFUSE_BASE_URL", "http://collector.invalid")
    monkeypatch.setenv("FITCV_LANGFUSE_PROJECT_PUBLIC_KEY", "test-public")
    monkeypatch.setenv("FITCV_LANGFUSE_PROJECT_SECRET_KEY", "test-secret")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("unexpected remote delivery"))
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("unexpected HTTP request"))

    monkeypatch.setattr(threading.Thread, "start", lambda *a, **k: pytest.fail("unexpected background thread"))
    payload = {"latency_ms": 600, "usage": {"input_tokens": 30}, "result": "accepted"}
    with local_trace_scope("worker", run_id="run-local") as root:
        with local_trace_scope("generation", run_id="run-local") as child:
            PipelineReporter("run-local").emit("cv_generation", "info", "completed", payload)
    page = sqlite_store.get_process_events("pipeline", "run-local")
    event = page["events"][0]
    assert json.loads(event.payload_json) == payload
    assert json.loads(event.trace_context_json) == child
    assert child["trace_id"] == root["trace_id"]
    assert child["parent_span_id"] == root["span_id"]
    assert page["deliveries"] == []
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='process_event_deliveries'").fetchone() is None


def test_local_trace_context_restored_on_exception_and_is_run_scoped():
    from fitcv.trace_context import build_trace_context, current_trace_context, local_trace_scope

    fallback = build_trace_context("seed")
    assert fallback == build_trace_context("seed")
    assert current_trace_context() is None
    with local_trace_scope("root", run_id="run-a") as first:
        with pytest.raises(RuntimeError):
            with local_trace_scope("child", run_id="run-a"):
                raise RuntimeError("failed stage")
        assert current_trace_context() == first
        with local_trace_scope("root", run_id="run-b") as nested:
            assert nested["trace_id"] != first["trace_id"]
            assert nested["parent_span_id"] == "0" * 16
        assert current_trace_context() == first
    with local_trace_scope("root", run_id="run-b") as second:
        assert first["trace_id"] != second["trace_id"]
    assert current_trace_context() is None
