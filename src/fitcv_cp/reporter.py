"""@meta
name: reporter
type: module
domain: runtime
ownership: infrastructure
responsibility:
  - Module metadata placeholder for src.fitcv_cp.reporter.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

import contextlib
from dataclasses import dataclass
import datetime
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any, Optional

import httpx
from fitcv.pipeline_contracts import JOB_OUTCOME_EVENT_STAGE
from fitcv.telemetry import (
    build_trace_context,
    current_trace_context,
    telemetry_export_status,
)
from fitcv_cp.sqlite_store import (
    append_process_event,
    claim_process_event_deliveries,
    record_process_event_delivery,
)
from fitcv_cp.models import (
    ProcessEvent,
    build_process_event,
    sanitize_process_event_value,
)
from fitcv_cp.runtime_contracts import is_truthy_env

logger = logging.getLogger(__name__)
_DELIVERY_REQUEST_TIMEOUT_SECONDS = 5.0
_DELIVERY_LEASE_BUFFER_SECONDS = 1

def _truncate_string(value: str) -> str:
    return str(sanitize_process_event_value(value))


def _redact_and_bound(value: Any, *, depth: int = 0) -> Any:
    return sanitize_process_event_value(value, depth=depth)

def _build_langfuse_rich_io_contract(
    *,
    stage: str,
    level: str,
    message: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if not is_truthy_env(os.environ.get("FITCV_LANGFUSE_RICH_IO_ENABLED")):
        return {
            "status": "disabled",
            "degradation_reason": "langfuse_rich_io_disabled",
            "input": None,
            "output": None,
        }
    stage_lower = stage.lower()
    stage_family = "generic"
    if "normalize" in stage_lower:
        stage_family = "normalize"
    elif "cv_analysis" in stage_lower:
        stage_family = "cv_analysis"
    elif "cv_generation" in stage_lower:
        stage_family = "cv_generation"

    bounded_payload = payload
    rich_input: dict[str, Any] = {
        "stage": stage,
        "stage_family": stage_family,
        "message": message,
        "payload": bounded_payload,
    }
    rich_output: dict[str, Any] = {
        "level": level,
        "event_status": "emitted",
        "stage_family": stage_family,
    }
    latency_ms = payload.get("latency_ms")
    if isinstance(latency_ms, int) and latency_ms >= 0:
        rich_output["latency_ms"] = latency_ms
    usage_payload = payload.get("usage")
    if isinstance(usage_payload, dict):
        rich_output["usage"] = _redact_and_bound(usage_payload)
    cost_payload = payload.get("cost")
    if isinstance(cost_payload, dict):
        rich_output["cost"] = _redact_and_bound(cost_payload)
    elif isinstance(cost_payload, (int, float)):
        rich_output["cost"] = {"total": float(cost_payload), "currency": "usd"}
    elif isinstance(payload.get("cost_usd"), (int, float)):
        rich_output["cost"] = {"total": float(payload["cost_usd"]), "currency": "usd"}

    if stage_family in {"normalize", "cv_analysis", "cv_generation"}:
        input_snapshot = payload.get("input_snapshot")
        output_snapshot = payload.get("output_snapshot")
        if isinstance(input_snapshot, (dict, list)):
            rich_input["input_snapshot"] = _redact_and_bound(input_snapshot)
        if isinstance(output_snapshot, (dict, list)):
            rich_output["output_snapshot"] = _redact_and_bound(output_snapshot)

    return {
        "status": "ready",
        "degradation_reason": None,
        "input": rich_input,
        "output": rich_output,
    }


def _langfuse_explicitly_disabled() -> bool:
    raw = os.environ.get("FITCV_LANGFUSE_ENABLED")
    if raw is None or not str(raw).strip():
        return False
    return not is_truthy_env(raw)


def _langfuse_ingestion_enabled() -> bool:
    if _langfuse_explicitly_disabled():
        return False
    return is_truthy_env(os.environ.get("FITCV_LANGFUSE_RICH_IO_ENABLED"))


def _langfuse_base_url() -> str:
    return str(os.environ.get("FITCV_LANGFUSE_BASE_URL") or "").strip().rstrip("/")


def _build_langfuse_ingestion_headers() -> dict[str, str] | None:
    public_key = str(os.environ.get("FITCV_LANGFUSE_PROJECT_PUBLIC_KEY") or "").strip()
    secret_key = str(os.environ.get("FITCV_LANGFUSE_PROJECT_SECRET_KEY") or "").strip()
    if not public_key or not secret_key:
        return None
    import base64

    token = base64.b64encode(f"{public_key}:{secret_key}".encode("utf-8")).decode("utf-8")
    return {
        "Authorization": f"Basic {token}",
        "Content-Type": "application/json",
    }


def _langfuse_sink_configured() -> bool:
    return (
        _langfuse_ingestion_enabled()
        and _build_langfuse_ingestion_headers() is not None
        and bool(_langfuse_base_url())
    )


def configured_process_event_delivery_sinks() -> tuple[str, ...]:
    """Return configured external telemetry delivery sinks for this process."""
    if _langfuse_sink_configured():
        return ("langfuse",)
    return ()


def has_configured_process_event_delivery_sink() -> bool:
    """Return True when at least one external telemetry delivery sink is configured."""
    return bool(configured_process_event_delivery_sinks())


def _emit_langfuse_native_io(
    *,
    run_id: str,
    stage: str,
    trace_id: str,
    rich_contract: dict[str, Any],
    event: ProcessEvent,
) -> tuple[str, str | None]:
    if not _langfuse_ingestion_enabled():
        return "disabled", "langfuse_rich_io_disabled"
    stage_family = str((rich_contract.get("input") or {}).get("stage_family") or "")
    if stage_family in {"normalize", "cv_analysis", "cv_generation"}:
        return "superseded_by_span_contract", "otel_langfuse_span_contract_active"
    headers = _build_langfuse_ingestion_headers()
    if headers is None:
        return "degraded", "langfuse_credentials_missing"
    if stage_family not in {"generic"}:
        return "not_applicable", None
    base_url = str(os.environ.get("FITCV_LANGFUSE_BASE_URL") or "").strip().rstrip("/")
    if not base_url:
        return "degraded", "langfuse_base_url_missing"
    ingestion_url = f"{base_url}/api/public/ingestion"
    now = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    rich_input = dict(rich_contract.get("input") or {})
    rich_output = dict(rich_contract.get("output") or {})
    batch: list[dict[str, Any]] = [
        {
            "id": str(uuid.uuid4()),
            "timestamp": now,
            "type": "trace-create",
            "body": {
                # Attach rich payloads to the same trace context surfaced in run events.
                "id": trace_id,
                "name": f"{stage}:rich_io",
                "sessionId": run_id,
                "userId": str(os.environ.get("FITCV_LANGFUSE_USER_ID") or "fitcv-control-plane"),
                "input": rich_input,
                "output": rich_output,
                "metadata": {
                    "source_trace_id": trace_id,
                    "stage": stage,
                    "stage_family": stage_family,
                    "rich_io_source": "fitcv-control-plane",
                    "process_event": {
                        "schema_version": event.schema_version,
                        "event_id": event.event_id,
                        "process_type": event.process_type,
                        "process_id": event.process_id,
                        "operation": event.operation,
                        "state": event.state,
                        "level": event.level,
                        "message": event.message,
                        "payload_json": event.payload_json,
                        "diagnostic_refs_json": event.diagnostic_refs_json,
                        "trace_context_json": event.trace_context_json,
                        "recorded_at": event.recorded_at.isoformat(),
                        "event_fingerprint": event.event_fingerprint,
                    },
                },
            },
        }
    ]
    latency_ms = rich_output.get("latency_ms")
    if isinstance(latency_ms, int) and latency_ms > 0:
        end_at = datetime.datetime.now(datetime.timezone.utc)
        start_at = end_at - datetime.timedelta(milliseconds=int(latency_ms))
        batch.append(
            {
                "id": str(uuid.uuid4()),
                "timestamp": now,
                "type": "observation-create",
                "body": {
                    "id": f"{trace_id}:latency",
                    "traceId": trace_id,
                    "name": f"{stage}:rich_io_latency",
                    "type": "SPAN",
                    "startTime": start_at.isoformat().replace("+00:00", "Z"),
                    "endTime": end_at.isoformat().replace("+00:00", "Z"),
                    "level": "DEFAULT",
                    "metadata": {
                        "source_trace_id": trace_id,
                        "stage": stage,
                        "stage_family": stage_family,
                        "latency_source": "payload.latency_ms",
                    },
                },
            }
        )
    body = {
        "batch": batch,
        "metadata": {"source": "fitcv-control-plane"},
    }
    try:
        resp = httpx.post(
            ingestion_url,
            headers=headers,
            json=body,
            timeout=_DELIVERY_REQUEST_TIMEOUT_SECONDS,
        )
        if 200 <= resp.status_code < 300:
            return f"sent:{trace_id}", None
        return "degraded", f"langfuse_ingestion_http_{resp.status_code}"
    except Exception:
        return "degraded", "langfuse_ingestion_failed"


def append_event(event: ProcessEvent, **kwargs: Any) -> dict[str, str]:
    return append_process_event(event, **kwargs)


def _default_process_event_rich_contract(event: ProcessEvent) -> dict[str, Any]:
    payload = json.loads(event.payload_json) if event.payload_json else {}
    return {
        "status": "enabled",
        "degradation_reason": None,
        "input": {
            "stage": event.operation,
            "stage_family": "generic",
            "message": event.message,
            "payload": payload,
        },
        "output": {
            "level": event.level,
            "event_status": event.state,
            "stage_family": "generic",
        },
    }


def deliver_process_event(
    event: ProcessEvent,
    *,
    rich_contract: dict[str, Any] | None = None,
    delivery_claim_id: str | None = None,
) -> tuple[str, str | None]:
    trace_context = json.loads(event.trace_context_json) if event.trace_context_json else {}
    trace_id = str(trace_context.get("trace_id") or event.event_id)
    native_status, native_reason = _emit_langfuse_native_io(
        run_id=event.process_id,
        stage=event.operation,
        trace_id=trace_id,
        rich_contract=rich_contract or _default_process_event_rich_contract(event),
        event=event,
    )
    delivered = native_status.startswith("sent:") or native_status in {
        "disabled",
        "not_applicable",
        "superseded_by_span_contract",
    }
    record_process_event_delivery(
        event.event_id,
        "langfuse",
        "delivered" if delivered else "failed",
        native_reason,
        claim_id=delivery_claim_id,
    )
    return native_status, native_reason


def _stored_rich_contract(event: ProcessEvent) -> dict[str, Any] | None:
    if not event.payload_json:
        return None
    try:
        payload = json.loads(event.payload_json)
    except (TypeError, ValueError):
        return None
    contract = payload.get("langfuse_rich_io")
    return dict(contract) if isinstance(contract, dict) else None


def retry_pending_process_event_deliveries(
    *, limit: int = 20, shutdown_deadline: float | None = None
) -> int:
    delivered_count = 0
    if shutdown_deadline is not None and (
        time.monotonic() + _DELIVERY_REQUEST_TIMEOUT_SECONDS > shutdown_deadline
    ):
        return 0
    lease_seconds = int(
        _DELIVERY_REQUEST_TIMEOUT_SECONDS * max(1, min(int(limit), 100))
        + _DELIVERY_LEASE_BUFFER_SECONDS
    )
    if shutdown_deadline is not None:
        remaining_lease = max(
            1,
            int(shutdown_deadline - time.monotonic()) + _DELIVERY_LEASE_BUFFER_SECONDS,
        )
        lease_seconds = min(lease_seconds, remaining_lease)
    for item in claim_process_event_deliveries(
        limit=limit,
        lease_seconds=lease_seconds,
        sink="langfuse",
    ):
        if shutdown_deadline is not None and (
            time.monotonic() + _DELIVERY_REQUEST_TIMEOUT_SECONDS > shutdown_deadline
        ):
            break
        status, _reason = deliver_process_event(
            item["event"],
            rich_contract=_stored_rich_contract(item["event"]),
            delivery_claim_id=str(item.get("claim_id") or ""),
        )
        if status.startswith("sent:") or status in {
            "disabled",
            "not_applicable",
            "superseded_by_span_contract",
        }:
            delivered_count += 1
    return delivered_count


class ProcessEventDeliveryLoop:
    def __init__(self, *, limit: int = 20, interval_seconds: float = 1.0) -> None:
        self._limit = max(1, min(int(limit), 100))
        self._interval_seconds = max(0.1, float(interval_seconds))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> "ProcessEventDeliveryLoop":
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self
            if not has_configured_process_event_delivery_sink():
                return self
            self._stop.clear()

            def drain() -> None:
                while not self._stop.is_set():
                    try:
                        retry_pending_process_event_deliveries(limit=self._limit)
                    except Exception as exc:
                        logger.warning("Process-event delivery drain failed: %s", exc)
                    self._stop.wait(self._interval_seconds)

            self._thread = threading.Thread(
                target=drain,
                name="fitcv-process-event-delivery",
                daemon=True,
            )
            self._thread.start()
            return self

    def stop(
        self,
        *,
        final_drain: bool = False,
        shutdown_deadline: float | None = None,
    ) -> None:
        if shutdown_deadline is None:
            shutdown_deadline = time.monotonic() + 5.5
        with self._lock:
            thread = self._thread
            self._stop.set()
        if thread is not None:
            thread.join(timeout=max(0.0, shutdown_deadline - time.monotonic()))
            if not thread.is_alive():
                with self._lock:
                    if self._thread is thread:
                        self._thread = None
        if final_drain and (thread is not None or has_configured_process_event_delivery_sink()):
            self._drain_once(shutdown_deadline=shutdown_deadline)

    def _drain_once(self, *, shutdown_deadline: float | None = None) -> None:
        try:
            retry_pending_process_event_deliveries(
                limit=self._limit,
                shutdown_deadline=shutdown_deadline,
            )
        except Exception as exc:
            logger.warning("Final process-event delivery drain failed: %s", exc)


@dataclass
class ProcessEventDeliveryLease:
    """Reference-counted lease for the current process's telemetry delivery loop."""

    loop: Any
    pid: int
    released: bool = False


_DELIVERY_OWNER_LOCK = threading.RLock()
_PROCESS_DELIVERY_PID: int | None = None
_PROCESS_DELIVERY_LOOP: Any = None
_PROCESS_DELIVERY_LEASE_COUNT: int = 0


def _reset_process_delivery_state_after_fork() -> None:
    global _PROCESS_DELIVERY_PID, _PROCESS_DELIVERY_LOOP, _PROCESS_DELIVERY_LEASE_COUNT
    _PROCESS_DELIVERY_PID = None
    _PROCESS_DELIVERY_LOOP = None
    _PROCESS_DELIVERY_LEASE_COUNT = 0


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_process_delivery_state_after_fork)


def get_active_process_event_delivery_loop() -> Any | None:
    """Return the active process-owned telemetry delivery loop, if any."""
    current_pid = os.getpid()
    with _DELIVERY_OWNER_LOCK:
        if _PROCESS_DELIVERY_PID != current_pid:
            return None
        return _PROCESS_DELIVERY_LOOP


def acquire_process_event_delivery_loop(
    *,
    limit: int = 20,
    loop: Any | None = None,
) -> ProcessEventDeliveryLease | None:
    """Acquire or reuse the single process-owned telemetry delivery drainer."""
    global _PROCESS_DELIVERY_PID, _PROCESS_DELIVERY_LOOP, _PROCESS_DELIVERY_LEASE_COUNT
    current_pid = os.getpid()
    with _DELIVERY_OWNER_LOCK:
        if _PROCESS_DELIVERY_PID != current_pid:
            _PROCESS_DELIVERY_PID = None
            _PROCESS_DELIVERY_LOOP = None
            _PROCESS_DELIVERY_LEASE_COUNT = 0
        if _PROCESS_DELIVERY_LOOP is not None:
            _PROCESS_DELIVERY_LEASE_COUNT += 1
            return ProcessEventDeliveryLease(loop=_PROCESS_DELIVERY_LOOP, pid=current_pid)
        if loop is None and not has_configured_process_event_delivery_sink():
            return None
        owned_loop = loop if loop is not None else ProcessEventDeliveryLoop(limit=limit)
        owned_loop.start()
        _PROCESS_DELIVERY_PID = current_pid
        _PROCESS_DELIVERY_LOOP = owned_loop
        _PROCESS_DELIVERY_LEASE_COUNT = 1
        return ProcessEventDeliveryLease(loop=owned_loop, pid=current_pid)


def release_process_event_delivery_loop(
    lease: ProcessEventDeliveryLease | None,
    *,
    final_drain: bool = True,
    shutdown_deadline: float | None = None,
) -> None:
    """Release a telemetry delivery lease and stop the drainer on the last holder."""
    global _PROCESS_DELIVERY_PID, _PROCESS_DELIVERY_LOOP, _PROCESS_DELIVERY_LEASE_COUNT
    if lease is None:
        return
    current_pid = os.getpid()
    loop_to_stop: Any = None
    with _DELIVERY_OWNER_LOCK:
        if lease.released:
            return
        lease.released = True
        if _PROCESS_DELIVERY_PID != current_pid or lease.pid != current_pid:
            return
        if _PROCESS_DELIVERY_LOOP is not lease.loop:
            return
        if _PROCESS_DELIVERY_LEASE_COUNT > 1:
            _PROCESS_DELIVERY_LEASE_COUNT -= 1
            return
        loop_to_stop = _PROCESS_DELIVERY_LOOP
        _PROCESS_DELIVERY_PID = None
        _PROCESS_DELIVERY_LOOP = None
        _PROCESS_DELIVERY_LEASE_COUNT = 0
    if loop_to_stop is not None:
        loop_to_stop.stop(
            final_drain=final_drain,
            shutdown_deadline=shutdown_deadline,
        )


@contextlib.contextmanager
def process_event_delivery_owner(
    *,
    limit: int = 20,
    loop: Any | None = None,
    final_drain: bool = True,
    shutdown_timeout_seconds: float = 5.5,
) -> Iterator[ProcessEventDeliveryLease | None]:
    """Own a single process-level telemetry drainer across a worker/app scope."""
    lease = acquire_process_event_delivery_loop(limit=limit, loop=loop)
    try:
        yield lease
    finally:
        release_process_event_delivery_loop(
            lease,
            final_drain=final_drain,
            shutdown_deadline=time.monotonic() + max(0.0, float(shutdown_timeout_seconds)),
        )


class PipelineReporter:
    def __init__(self, run_id: str) -> None:
        self._run_id = run_id

    def emit(
        self,
        stage: str,
        level: str,
        message: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> None:
        source_payload = dict(payload or {})
        trace_context: dict[str, Any] | None = None
        rich_contract: dict[str, Any] | None = None
        payload_value = dict(source_payload)
        delivery_sinks: tuple[str, ...] = ()
        if stage != JOB_OUTCOME_EVENT_STAGE:
            active_trace_context = current_trace_context()
            trace_context = (
                dict(active_trace_context)
                if active_trace_context is not None
                else build_trace_context(
                    f"run:{self._run_id}:stage:{stage}:message:{message}",
                    emit_otel_span=False,
                )
            )
            payload_value["telemetry_export"] = telemetry_export_status()
            rich_contract = _build_langfuse_rich_io_contract(
                stage=stage,
                level=level,
                message=message,
                payload=source_payload,
            )
            payload_value["langfuse_rich_io"] = rich_contract
            delivery_sinks = configured_process_event_delivery_sinks()
        event = build_process_event(
            process_type="pipeline",
            process_id=self._run_id,
            operation=stage,
            state="recorded",
            level=level,
            message=message,
            payload=payload_value,
            trace_context=trace_context,
        )
        if rich_contract is not None and event.payload_json:
            rich_contract = dict(json.loads(event.payload_json).get("langfuse_rich_io") or {})
        try:
            status = append_event(event, delivery_sinks=delivery_sinks)
            if status.get("persistence_status") != "persisted":
                logger.warning(
                    "Reporter event degraded [run_id=%s stage=%s status=%s reason=%s]",
                    self._run_id,
                    stage,
                    status.get("persistence_status"),
                    status.get("degradation_reason"),
                )
                return
            if status.get("persistence_backend") != "sqlite" or rich_contract is None:
                return
        except Exception as exc:
            logger.warning("Reporter failed to write event: %s", exc)
