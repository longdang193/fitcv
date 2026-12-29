"""@meta
name: reconciler
type: module
domain: run_orchestration
ownership: infrastructure
responsibility:
  - Reconcile abandoned run attempts (crash / lost worker) into deterministic next action.
  - Correlate persisted attempt ownership/liveness with queue state before terminalizing or requeuing.
  - Enforce bounded retry policy using SSOT-first attempt state and events.
inputs:
  - Run store (SQLite-backed) + current time + queue probe.
outputs:
  - SSOT updates: attempt terminal events, diagnostics, run terminalization, and/or re-enqueue.
lifecycle:
  - status: active
"""

from __future__ import annotations

import datetime
import inspect
import json
import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from fitcv_cp import sqlite_store
from fitcv_cp.models import RunEvent, RunStatus
from fitcv_cp.queue import _INLINE_JOB_STATUS, enqueue_run_with_job_id
from fitcv_cp.retry_settings import get_run_retry_settings
from fitcv_cp.run_artifact_contracts import decode_run_attempt_payload_or_none, run_attempt_payload_v1
from fitcv_cp.run_lifecycle import can_reconcile_abandoned_attempts
from fitcv_cp.runtime_contracts import normalize_orchestration_status
from fitcv_cp.store import ControlPlaneStore, RunStore


@dataclass(frozen=True)
class QueueProbeResult:
    state: str  # "active" | "terminal" | "missing" | "disconnected" | "uncertain"
    raw_status: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class ReconcileSummary:
    scanned_runs: int
    abandoned_attempts: int
    requeued_attempts: int
    terminal_failed_runs: int
    candidate_profile_abandoned_attempts: int = 0
    candidate_profile_purged_sources: int = 0
    quiet_active_attempts: int = 0
    uncertain_attempts: int = 0
    disconnected_queue_attempts: int = 0
    lost_ownership_attempts: int = 0


_DEFERRED_RETRY_TIMERS_LOCK = threading.Lock()
_DEFERRED_RETRY_TIMERS: dict[tuple[str, str], threading.Timer] = {}


def _cancel_deferred_retry_wakeup(run_id: str, attempt_id: str) -> None:
    key = (str(run_id), str(attempt_id))
    with _DEFERRED_RETRY_TIMERS_LOCK:
        existing = _DEFERRED_RETRY_TIMERS.pop(key, None)
    if existing is not None:
        existing.cancel()


def _schedule_deferred_retry_wakeup(
    store: RunStore,
    *,
    run_id: str,
    attempt_id: str,
    delay_seconds: float,
    queue_probe: Callable[..., QueueProbeResult] | None,
) -> None:
    key = (str(run_id), str(attempt_id))
    delay = max(0.0, float(delay_seconds))
    timer_holder: list[threading.Timer] = []

    def _on_backoff_elapsed() -> None:
        with _DEFERRED_RETRY_TIMERS_LOCK:
            current = _DEFERRED_RETRY_TIMERS.get(key)
            if timer_holder and current is timer_holder[0]:
                _DEFERRED_RETRY_TIMERS.pop(key, None)
        try:
            reconcile_abandoned_attempts(store, queue_probe=queue_probe)
        except Exception:
            pass

    timer = threading.Timer(delay, _on_backoff_elapsed)
    timer.daemon = True
    timer_holder.append(timer)
    with _DEFERRED_RETRY_TIMERS_LOCK:
        previous = _DEFERRED_RETRY_TIMERS.pop(key, None)
        _DEFERRED_RETRY_TIMERS[key] = timer
    if previous is not None:
        previous.cancel()
    timer.start()


def _commit_run_queued_state(
    store: RunStore,
    run: Any,
    *,
    queue_job_id: str,
    error_message: str,
) -> bool:
    db_path = _sqlite_path_for_store(store)
    if db_path is not None:
        fresh_run = sqlite_store.get_run_metadata(run.run_id, database_path=db_path)
        if fresh_run is None or getattr(fresh_run, "cancel_requested_at", None) is not None:
            return False
        run = fresh_run
    expected_revision = getattr(run, "row_revision", None)
    lifecycle_commit = getattr(store, "commit_run_lifecycle_transition", None)
    if callable(lifecycle_commit) and expected_revision is not None:
        result = lifecycle_commit(
            run.run_id,
            status=RunStatus.QUEUED,
            queue_job_id=queue_job_id,
            error_message=error_message,
            expected_row_revision=expected_revision,
        )
        if isinstance(result, dict) and result.get("persistence_status") not in {None, "persisted"}:
            return False
    else:
        store.update_run_status(
            run.run_id,
            RunStatus.QUEUED,
            queue_job_id=queue_job_id,
            error_message=error_message,
        )
    try:
        run.status = RunStatus.QUEUED
        run.queue_job_id = queue_job_id
        if expected_revision is not None:
            run.row_revision = int(expected_revision) + 1
    except AttributeError:
        pass
    return True


def _utc_datetime(value: datetime.datetime | None = None) -> datetime.datetime:
    current = value or datetime.datetime.now(datetime.timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=datetime.timezone.utc)
    return current.astimezone(datetime.timezone.utc)


def _parse_iso_or_none(value: Any) -> datetime.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return _utc_datetime(parsed)


def probe_queue_job_state(
    queue_job_id: str,
    *,
    redis_url: str | None = None,
    worker_pid: int | None = None,
) -> QueueProbeResult:
    """Inspect queue execution state without collapsing disconnected errors into missing."""
    job_id = str(queue_job_id or "").strip()
    if not job_id:
        return QueueProbeResult(state="missing", raw_status="missing")
    inline_status = _INLINE_JOB_STATUS.get(job_id)
    if inline_status is not None:
        normalized = normalize_orchestration_status(inline_status)
        if normalized in {"queued", "started", "deferred"}:
            return QueueProbeResult(state="active", raw_status=normalized)
        if normalized in {"finished", "failed", "cancelled"}:
            return QueueProbeResult(state="terminal", raw_status=normalized)
        return QueueProbeResult(state="uncertain", raw_status=normalized)
    if job_id.startswith("inline-"):
        if worker_pid is not None and worker_pid == os.getpid():
            return QueueProbeResult(
                state="missing",
                raw_status="missing",
                detail="inline_job_missing_in_owning_process",
            )
        return QueueProbeResult(
            state="uncertain",
            raw_status="missing",
            detail="inline_job_process_local",
        )

    effective_redis_url = str(redis_url or os.environ.get("REDIS_URL") or "").strip()
    if not effective_redis_url:
        return QueueProbeResult(
            state="disconnected",
            raw_status="disconnected",
            detail="redis_url_unconfigured",
        )

    try:
        import redis
        from rq.exceptions import NoSuchJobError
        from rq.job import Job

        conn = redis.from_url(effective_redis_url)
        try:
            job = Job.fetch(job_id, connection=conn)
        except NoSuchJobError:
            return QueueProbeResult(state="missing", raw_status="missing")
        raw = normalize_orchestration_status(str(job.get_status(refresh=True) or "unknown"))
    except Exception as exc:
        if isinstance(exc, (ConnectionError, TimeoutError, OSError)) or "redis" in type(exc).__module__.lower():
            return QueueProbeResult(
                state="disconnected",
                raw_status="disconnected",
                detail=str(exc),
            )
        return QueueProbeResult(
            state="uncertain",
            raw_status="unknown",
            detail=str(exc),
        )

    if raw in {"queued", "started", "deferred"}:
        return QueueProbeResult(state="active", raw_status=raw)
    if raw in {"finished", "failed", "cancelled"}:
        return QueueProbeResult(state="terminal", raw_status=raw)
    return QueueProbeResult(state="uncertain", raw_status=raw)


def _invoke_queue_probe(
    queue_probe: Callable[..., QueueProbeResult],
    queue_job_id: str,
    *,
    worker_pid: int | None,
) -> QueueProbeResult:
    try:
        params = inspect.signature(queue_probe).parameters
    except (TypeError, ValueError):
        params = {}
    if "worker_pid" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        result = queue_probe(queue_job_id, worker_pid=worker_pid)
    else:
        result = queue_probe(queue_job_id)
    if isinstance(result, QueueProbeResult):
        return result
    raw = normalize_orchestration_status(str(result or "unknown"))
    if raw in {"queued", "started", "deferred"}:
        return QueueProbeResult(state="active", raw_status=raw)
    if raw in {"finished", "failed", "cancelled"}:
        return QueueProbeResult(state="terminal", raw_status=raw)
    if raw == "missing":
        return QueueProbeResult(state="missing", raw_status=raw)
    if raw == "disconnected":
        return QueueProbeResult(state="disconnected", raw_status=raw)
    return QueueProbeResult(state="uncertain", raw_status=raw)


def _local_sqlite_attempt_owner_exited(attempt: dict[str, Any]) -> bool:
    """Prove a local SQLite worker process has exited when its queue is unavailable."""
    if attempt.get("source") != "sqlite":
        return False
    worker_pid = attempt.get("worker_pid")
    if not isinstance(worker_pid, int) or worker_pid <= 0:
        return False
    worker_host, separator, worker_pid_text = str(attempt.get("worker_id") or "").rpartition(":")
    if not separator or worker_pid_text != str(worker_pid):
        return False
    local_host = str(os.environ.get("HOSTNAME") or socket.gethostname() or "local").strip()
    if not local_host or worker_host.casefold() != local_host.casefold():
        return False
    try:
        os.kill(worker_pid, 0)
    except PermissionError:
        return False
    except OSError:
        return True
    return False


def _sqlite_path_for_store(store: RunStore) -> Path | None:
    if not isinstance(store, ControlPlaneStore):
        return None
    runtime = store.backend_runtime
    if runtime is not None and str(runtime.sqlite_path or "").strip():
        path = Path(str(runtime.sqlite_path))
        return path if path.exists() else None
    try:
        path = Path(sqlite_store._local_sqlite_path())
    except Exception:
        return None
    return path if path.exists() else None


def _load_sqlite_attempts(store: RunStore, run_id: str) -> list[dict[str, Any]]:
    custom_fn = getattr(store, "list_run_attempts", None)
    if callable(custom_fn):
        return list(custom_fn(run_id))
    db_path = _sqlite_path_for_store(store)
    if db_path is None:
        return []
    try:
        return sqlite_store.list_run_attempts(run_id, database_path=db_path)
    except (FileNotFoundError, sqlite_store.DatabaseSchemaIncompatibleError):
        return []


def _load_merged_attempts(
    store: RunStore,
    run_id: str,
) -> list[dict[str, Any]]:
    sqlite_rows = _load_sqlite_attempts(store, run_id)
    state_reader = getattr(store, "get_run_reconciliation_events", None)
    db_path = _sqlite_path_for_store(store)
    if callable(state_reader):
        events = list(state_reader(run_id))
    elif db_path is not None:
        events = sqlite_store.get_run_reconciliation_events(run_id, database_path=db_path)
    elif not sqlite_rows:
        # Compatibility path for non-SQLite RunStore implementations when
        # normalized attempt state is unavailable.
        events = store.get_events(run_id)
    else:
        events = []
    latest_event_by_attempt: dict[str, tuple[datetime.datetime, dict[str, Any]]] = {}
    recorded_diag_codes: dict[str, set[str]] = {}
    failure_intents: dict[str, dict[str, Any]] = {}
    for event in events:
        if event.stage == "run_attempt_failure_intent" and event.payload_json:
            try:
                intent_payload = json.loads(event.payload_json)
            except (TypeError, ValueError):
                intent_payload = None
            if isinstance(intent_payload, dict) and intent_payload.get("attempt_id"):
                failure_intents[str(intent_payload["attempt_id"])] = intent_payload
            continue
        if event.stage == "run_reconcile_diagnostic" and event.payload_json:
            try:
                diag_payload = json.loads(event.payload_json)
            except (TypeError, ValueError):
                diag_payload = None
            if isinstance(diag_payload, dict):
                diag_attempt_id = str(diag_payload.get("attempt_id") or "").strip()
                diag_code = str(diag_payload.get("diagnostic_code") or "").strip()
                if diag_attempt_id and diag_code:
                    recorded_diag_codes.setdefault(diag_attempt_id, set()).add(diag_code)
            continue
        payload = decode_run_attempt_payload_or_none(event.payload_json)
        if payload is None:
            continue
        attempt = payload.get("attempt") if isinstance(payload, dict) else None
        if not isinstance(attempt, dict):
            continue
        attempt_id = str(attempt.get("attempt_id") or "").strip()
        if not attempt_id:
            continue
        created_at = _utc_datetime(event.created_at)
        prior = latest_event_by_attempt.get(attempt_id)
        if prior is None or created_at >= prior[0]:
            latest_event_by_attempt[attempt_id] = (created_at, attempt)

    sqlite_by_attempt = {str(row["attempt_id"]): row for row in sqlite_rows}

    merged: list[dict[str, Any]] = []
    all_attempt_ids = set(latest_event_by_attempt) | set(sqlite_by_attempt)
    for attempt_id in all_attempt_ids:
        row = sqlite_by_attempt.get(attempt_id)
        event_pair = latest_event_by_attempt.get(attempt_id)
        event_attempt = event_pair[1] if event_pair is not None else {}
        event_created = event_pair[0] if event_pair is not None else None
        if row is not None:
            lease_started = _parse_iso_or_none(row.get("lease_started_at")) or event_created
            lease_expires = _parse_iso_or_none(row.get("lease_expires_at"))
            heartbeat_at = _parse_iso_or_none(row.get("heartbeat_at"))
            merged.append(
                {
                    "attempt_id": attempt_id,
                    "source": "sqlite",
                    "status": str(row.get("status") or "").strip().lower(),
                    "owner_token": row.get("owner_token"),
                    "worker_id": row.get("worker_id"),
                    "worker_pid": row.get("worker_pid"),
                    "queue_job_id": row.get("queue_job_id") or event_attempt.get("rq_job_id"),
                    "lease_started_at": lease_started,
                    "heartbeat_at": heartbeat_at,
                    "lease_expires_at": lease_expires,
                    "created_at": _parse_iso_or_none(row.get("created_at")) or lease_started,
                    "last_diagnostic_code": row.get("last_diagnostic_code"),
                    "last_diagnostic_message": row.get("last_diagnostic_message"),
                    "recorded_diag_codes": recorded_diag_codes.get(attempt_id, set()),
                    "failure_intent": failure_intents.get(attempt_id),
                }
            )
        else:
            lease_started = _parse_iso_or_none(event_attempt.get("lease_started_at")) or event_created
            lease_expires = _parse_iso_or_none(event_attempt.get("lease_expires_at"))
            heartbeat_at = _parse_iso_or_none(event_attempt.get("heartbeat_at"))
            worker_pid_raw = event_attempt.get("worker_pid")
            worker_pid = int(worker_pid_raw) if isinstance(worker_pid_raw, int) else None
            merged.append(
                {
                    "attempt_id": attempt_id,
                    "source": "event",
                    "status": str(event_attempt.get("status") or "").strip().lower(),
                    "owner_token": event_attempt.get("owner_token"),
                    "worker_id": event_attempt.get("worker_id"),
                    "worker_pid": worker_pid,
                    "queue_job_id": event_attempt.get("rq_job_id"),
                    "lease_started_at": lease_started,
                    "heartbeat_at": heartbeat_at,
                    "lease_expires_at": lease_expires,
                    "created_at": event_created or lease_started,
                    "last_diagnostic_code": None,
                    "last_diagnostic_message": None,
                    "recorded_diag_codes": recorded_diag_codes.get(attempt_id, set()),
                    "failure_intent": failure_intents.get(attempt_id),
                }
            )

    epoch = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    merged.sort(
        key=lambda item: (
            item["lease_started_at"] or item["created_at"] or epoch,
            item["created_at"] or epoch,
            item["attempt_id"],
        )
    )
    return merged


def _record_retryable_diagnostic(
    store: RunStore,
    *,
    run_id: str,
    attempt: dict[str, Any],
    diagnostic_code: str,
    message: str,
    now: datetime.datetime,
    queue_job_id: str | None = None,
    probe: QueueProbeResult | None = None,
) -> None:
    attempt_id = str(attempt["attempt_id"])
    if attempt.get("last_diagnostic_code") == "worker_failure_intent":
        # Keep the durable failure payload intact until owner-exit recovery.
        return
    already_recorded = (
        attempt.get("last_diagnostic_code") == diagnostic_code
        or diagnostic_code in attempt.get("recorded_diag_codes", set())
    )
    db_path = _sqlite_path_for_store(store)
    if db_path is not None and attempt.get("source") == "sqlite":
        try:
            res = sqlite_store.record_run_attempt_diagnostic(
                run_id=run_id,
                attempt_id=attempt_id,
                diagnostic_code=diagnostic_code,
                diagnostic_message=message,
                now=now,
                database_path=db_path,
            )
            if res.get("previous_diagnostic_code") == diagnostic_code:
                already_recorded = True
        except (FileNotFoundError, sqlite_store.DatabaseSchemaIncompatibleError):
            pass
    if already_recorded:
        return
    store.append_event(
        RunEvent(
            run_id=run_id,
            event_id=str(uuid.uuid4()),
            stage="run_reconcile_diagnostic",
            level="warning",
            message=message,
            created_at=now,
            payload_json=json.dumps(
                {
                    "attempt_id": attempt_id,
                    "diagnostic_code": diagnostic_code,
                    "retryable": True,
                    "queue_job_id": queue_job_id,
                    "queue_state": probe.state if probe is not None else None,
                    "queue_raw_status": probe.raw_status if probe is not None else None,
                    "queue_detail": probe.detail if probe is not None else None,
                },
                ensure_ascii=False,
            ),
        )
    )


def _requeue_run(
    store: RunStore,
    run: Any,
    *,
    attempt_id: str,
    initial_backoff_seconds: int,
    now: datetime.datetime,
    queue_probe: Callable[..., QueueProbeResult],
    on_deferred: Callable[[datetime.datetime], None] | None = None,
) -> str:
    db_path = _sqlite_path_for_store(store)
    if db_path is not None:
        fresh_run = sqlite_store.get_run_metadata(run.run_id, database_path=db_path)
        if fresh_run is None or getattr(fresh_run, "cancel_requested_at", None) is not None:
            return "rejected"
        run = fresh_run
    stable_job_id = f"retry-{run.run_id}-{attempt_id}"
    prior = None
    pending_intent = False
    deferred_until = None
    retry_state_reader = getattr(store, "get_run_retry_state_events", None)
    retry_db_path = _sqlite_path_for_store(store)
    if callable(retry_state_reader):
        retry_events = retry_state_reader(run.run_id, attempt_id)
    elif retry_db_path is not None:
        retry_events = sqlite_store.get_run_retry_state_events(
            run.run_id, attempt_id, database_path=retry_db_path
        )
    else:
        retry_events = store.get_events(run.run_id)
    for event in retry_events:
        if event.stage == "run_retry_deferred" and event.payload_json:
            try:
                value = json.loads(event.payload_json)
            except (TypeError, ValueError):
                value = None
            if isinstance(value, dict) and value.get("attempt_id") == attempt_id:
                deferred_until = _parse_iso_or_none(value.get("not_before"))
            continue
        if event.stage == "run_retry_intent" and event.payload_json:
            try:
                value = json.loads(event.payload_json)
            except (TypeError, ValueError):
                value = None
            if isinstance(value, dict) and value.get("attempt_id") == attempt_id:
                pending_intent = True
            continue
        if event.stage != "run_retry_publication" or not event.payload_json:
            continue
        try:
            value = json.loads(event.payload_json)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict) and value.get("attempt_id") == attempt_id:
            prior = value

    if deferred_until is not None and deferred_until > now:
        if (
            getattr(run, "status", None) != RunStatus.QUEUED
            or str(getattr(run, "queue_job_id", None) or "").strip()
        ):
            _commit_run_queued_state(
                store,
                run,
                queue_job_id="",
                error_message="retry_backoff_deferred",
            )
        if on_deferred is not None:
            on_deferred(deferred_until)
        return "deferred"
    if deferred_until is None and not pending_intent and prior is None and initial_backoff_seconds > 0:
        not_before = now + datetime.timedelta(seconds=initial_backoff_seconds)
        result = store.append_event(
            RunEvent(
                run_id=run.run_id,
                event_id=str(uuid.uuid4()),
                stage="run_retry_deferred",
                level="info",
                message="Retry deferred until backoff expires",
                created_at=now,
                payload_json=json.dumps(
                    {"attempt_id": attempt_id, "not_before": not_before.isoformat()},
                    ensure_ascii=False,
                ),
            )
        )
        if not isinstance(result, dict) or result.get("persistence_status") != "persisted":
            raise RuntimeError("retry_backoff_persistence_failed")
        _commit_run_queued_state(
            store,
            run,
            queue_job_id="",
            error_message="retry_backoff_deferred",
        )
        if on_deferred is not None:
            on_deferred(not_before)
        return "deferred"

    def record(outcome: str, detail: str | None = None) -> None:
        result = store.append_event(
            RunEvent(
                run_id=run.run_id,
                event_id=str(uuid.uuid4()),
                stage="run_retry_publication",
                level="warning" if outcome in {"rejected", "uncertain"} else "info",
                message=f"Retry queue publication {outcome}",
                created_at=now,
                payload_json=json.dumps(
                    {
                        "attempt_id": attempt_id,
                        "queue_job_id": stable_job_id,
                        "outcome": outcome,
                        "detail": detail,
                    },
                    ensure_ascii=False,
                ),
            )
        )
        if not isinstance(result, dict) or result.get("persistence_status") != "persisted":
            raise RuntimeError("retry_publication_metadata_persistence_failed")

    if (prior and prior.get("outcome") in {"accepted", "uncertain"}) or pending_intent:
        probe = _invoke_queue_probe(queue_probe, stable_job_id, worker_pid=None)
        if prior and prior.get("outcome") == "accepted":
            accepted = True
        elif probe.state in {"active", "terminal"}:
            record("accepted", "resolved_by_stable_job_lookup")
            accepted = True
        elif probe.state == "missing" and not (prior and prior.get("outcome") == "rejected"):
            if not prior:
                record("uncertain", "stable_job_lookup_missing_after_pending_intent")
            return "uncertain"
        elif probe.state == "missing":
            try:
                enqueue_result = enqueue_run_with_job_id(
                    jobs_path=str(getattr(run, "jobs_path", "")),
                    config_path=str(getattr(run, "config_path", "")),
                    triggered_by="reconciler",
                    run_id=run.run_id,
                    queue_job_id=stable_job_id,
                )
                returned_job_id = (
                    str(enqueue_result[1]).strip()
                    if isinstance(enqueue_result, tuple) and len(enqueue_result) > 1
                    else ""
                )
                if returned_job_id and returned_job_id != stable_job_id:
                    record("uncertain", f"stable_job_id_mismatch:{returned_job_id}")
                    return "uncertain"
                accepted = True
            except (TypeError, ValueError) as exc:
                record("rejected", str(exc))
                return "rejected"
            except Exception as exc:
                from fitcv_cp.local_app import LocalAppBusyError

                if isinstance(exc, LocalAppBusyError):
                    record("rejected", str(exc))
                    return "rejected"
                retry_probe = _invoke_queue_probe(queue_probe, stable_job_id, worker_pid=None)
                if retry_probe.state in {"active", "terminal"}:
                    accepted = True
                    record("accepted", "resolved_by_stable_job_lookup")
                else:
                    record("uncertain", str(exc))
                    return "uncertain"
        else:
            return "uncertain"
    else:
        try:
            # The pending intent is durable before queue publication.
            intent_result = store.append_event(
                RunEvent(
                    run_id=run.run_id,
                    event_id=str(uuid.uuid4()),
                    stage="run_retry_intent",
                    level="warning",
                    message="Retry publication pending",
                    created_at=now,
                    payload_json=json.dumps(
                        {"attempt_id": attempt_id, "queue_job_id": stable_job_id, "outcome": "pending"},
                        ensure_ascii=False,
                    ),
                )
            )
            if not isinstance(intent_result, dict) or intent_result.get("persistence_status") != "persisted":
                return "uncertain"
        except Exception:
            return "uncertain"
        try:
            enqueue_result = enqueue_run_with_job_id(
                jobs_path=str(getattr(run, "jobs_path", "")),
                config_path=str(getattr(run, "config_path", "")),
                triggered_by="reconciler",
                run_id=run.run_id,
                queue_job_id=stable_job_id,
            )
            returned_job_id = (
                str(enqueue_result[1]).strip()
                if isinstance(enqueue_result, tuple) and len(enqueue_result) > 1
                else ""
            )
            if returned_job_id and returned_job_id != stable_job_id:
                record("uncertain", f"stable_job_id_mismatch:{returned_job_id}")
                return "uncertain"
            accepted = True
        except (TypeError, ValueError) as exc:
            record("rejected", str(exc))
            return "rejected"
        except Exception as exc:
            from fitcv_cp.local_app import LocalAppBusyError

            if isinstance(exc, LocalAppBusyError):
                record("rejected", str(exc))
                return "rejected"
            probe = _invoke_queue_probe(queue_probe, stable_job_id, worker_pid=None)
            if probe.state in {"active", "terminal"}:
                accepted = True
                record("accepted", "resolved_by_stable_job_lookup")
            elif probe.state == "missing":
                record("uncertain", "stable_job_lookup_missing_after_uncertain_publish")
                return "uncertain"
            else:
                record("uncertain", str(exc))
                return "uncertain"

    if not accepted:
        return "rejected"
    if not prior or prior.get("outcome") != "accepted":
        try:
            record("accepted")
        except Exception:
            return "accepted_pending"

    if not _commit_run_queued_state(
        store,
        run,
        queue_job_id=stable_job_id,
        error_message="requeued_after_abandoned_attempt",
    ):
        return "accepted_pending"
    return "accepted"


def _abandon_attempt_in_sqlite(
    store: RunStore,
    *,
    run_id: str,
    attempt: dict[str, Any],
    target_status: str,
    now: datetime.datetime,
    require_expired: bool,
    diagnostic_code: str,
    diagnostic_message: str,
) -> dict[str, Any]:
    if attempt.get("source") != "sqlite":
        return {"transitioned": True, "reason": "event_only"}
    db_path = _sqlite_path_for_store(store)
    if db_path is None:
        return {"transitioned": True, "reason": "no_sqlite_path"}
    try:
        return sqlite_store.reconcile_abandon_run_attempt(
            run_id=run_id,
            attempt_id=str(attempt["attempt_id"]),
            target_status=target_status,
            now=now,
            require_expired=require_expired,
            diagnostic_code=diagnostic_code,
            diagnostic_message=diagnostic_message,
            database_path=db_path,
        )
    except (FileNotFoundError, sqlite_store.DatabaseSchemaIncompatibleError):
        return {"transitioned": True, "reason": "schema_fallback"}


def reconcile_abandoned_attempts(
    store: RunStore,
    *,
    now: datetime.datetime | None = None,
    queue_probe: Callable[..., QueueProbeResult] | None = None,
) -> ReconcileSummary:
    """Reconcile expired or lost-ownership running attempts when queue state proves abandonment.

    Semantics:
    - Quiet-active: an attempt with a valid non-expired lease/heartbeat stays active even with no recent events.
    - Uncertain: missing/unparseable lease evidence or an active/unknown queue job preserves the current run state and records a retryable diagnostic.
    - Disconnected queue: unreachable queue backend preserves the current run state and records a retryable diagnostic.
    - Expired / lost ownership: only when both persisted attempt state and connected queue state (or absent queue binding) prove no worker remains responsible does reconciliation transition the attempt and retry/terminalize atomically without duplicate execution.
    """

    now = _utc_datetime(now)
    probe_fn = queue_probe or probe_queue_job_state
    scanned_runs = 0
    abandoned_attempts = 0
    requeued_attempts = 0
    terminal_failed_runs = 0
    quiet_active_attempts = 0
    uncertain_attempts = 0
    disconnected_queue_attempts = 0
    lost_ownership_attempts = 0

    actionable_runs = getattr(store, "list_actionable_runs", None)
    if callable(actionable_runs):
        runs = actionable_runs()
    else:
        db_path = _sqlite_path_for_store(store)
        runs = sqlite_store.list_actionable_runs(database_path=db_path) if db_path is not None else store.list_runs(
            limit=200, include_archived=False, archived_only=False
        )
    for run in runs:
        scanned_runs += 1
        if not can_reconcile_abandoned_attempts(run):
            continue

        attempts = _load_merged_attempts(store, run.run_id)
        if not attempts:
            continue

        # A worker writes this intent while it still owns the attempt, then exits.
        # Finalize only after the queue confirms that the owning job is terminal
        # (or, for an unbound job, after the lease expires).
        failure_intents: dict[str, dict[str, Any]] = {
            str(attempt["attempt_id"]): attempt["failure_intent"]
            for attempt in attempts
            if isinstance(attempt.get("failure_intent"), dict)
        }

        # SQLite attempt state is authoritative. History events remain a
        # compatibility source for intents recorded by older workers.
        for attempt in attempts:
            if attempt.get("last_diagnostic_code") != "worker_failure_intent":
                continue
            try:
                intent = json.loads(str(attempt.get("last_diagnostic_message") or ""))
            except (TypeError, ValueError):
                continue
            if isinstance(intent, dict):
                intent.setdefault("attempt_id", attempt["attempt_id"])
                intent["owner_token"] = attempt.get("owner_token")
                intent.setdefault("queue_job_id", attempt.get("queue_job_id"))
                failure_intents[str(attempt["attempt_id"])] = intent

        settings = get_run_retry_settings(run)
        cancel_requested = getattr(run, "cancel_requested_at", None) is not None
        attempt_count = len(attempts)

        latest_attempt = attempts[-1]
        failure_intent = failure_intents.get(str(latest_attempt["attempt_id"]))
        if (
            failure_intent is not None
            and latest_attempt.get("source") == "sqlite"
            and failure_intent.get("owner_token")
            and failure_intent.get("owner_token") != latest_attempt.get("owner_token")
        ):
            failure_intent = None
        if failure_intent is not None and not cancel_requested:
            queue_job_id = str(
                failure_intent.get("queue_job_id") or latest_attempt.get("queue_job_id") or ""
            ).strip() or None
            lease_expired = latest_attempt.get("lease_expires_at") is not None and latest_attempt["lease_expires_at"] < now
            probe = (
                _invoke_queue_probe(probe_fn, queue_job_id, worker_pid=latest_attempt.get("worker_pid"))
                if queue_job_id
                else None
            )
            process_exited = (
                probe is not None and probe.state == "terminal"
            ) or (
                probe is not None and probe.state == "missing" and lease_expired
            ) or (probe is None and lease_expired)
            if not process_exited:
                if probe is not None and probe.state in {"disconnected", "uncertain"}:
                    _record_retryable_diagnostic(
                        store,
                        run_id=run.run_id,
                        attempt=latest_attempt,
                        diagnostic_code="failure_intent_owner_exit_uncertain",
                        message="Failure intent is persisted; waiting for confirmed owner exit.",
                        now=now,
                        queue_job_id=queue_job_id,
                        probe=probe,
                    )
                continue

            expected_revision = getattr(run, "row_revision", None)
            error_message = str(failure_intent.get("error_summary") or "worker_failure")
            classification = str(failure_intent.get("error_classification") or "unknown").strip().lower()
            retryable = classification in {"transient", "unknown"} and attempt_count < settings.maximum_attempts
            if latest_attempt.get("source") == "sqlite" and latest_attempt.get("owner_token"):
                db_path = _sqlite_path_for_store(store)
                if db_path is None:
                    continue
                try:
                    result = sqlite_store.finalize_run_attempt_failure(
                        run.run_id,
                        attempt_id=str(latest_attempt["attempt_id"]),
                        owner_token=str(latest_attempt["owner_token"]),
                        finished_at=now,
                        error_message=error_message,
                        expected_row_revision=expected_revision,
                        terminal_run=not retryable,
                        database_path=db_path,
                    )
                except (FileNotFoundError, sqlite_store.DatabaseSchemaIncompatibleError):
                    continue
                if result.get("persistence_status") != "persisted":
                    continue
            elif not retryable and callable(getattr(store, "commit_run_lifecycle_transition", None)) and expected_revision is not None:
                result = store.commit_run_lifecycle_transition(
                    run.run_id,
                    status=RunStatus.FAILED,
                    finished_at=now,
                    error_message=error_message,
                    expected_row_revision=expected_revision,
                )
                if isinstance(result, dict) and result.get("persistence_status") not in {None, "persisted"}:
                    continue
            elif not retryable and getattr(run, "status", None) in {RunStatus.QUEUED, RunStatus.RUNNING}:
                store.update_run_status(
                    run.run_id,
                    RunStatus.FAILED,
                    finished_at=now,
                    error_message=str(failure_intent.get("error_summary") or "worker_failure"),
                )
            elif not retryable:
                continue

            store.append_event(
                RunEvent(
                    run_id=run.run_id,
                    event_id=str(uuid.uuid4()),
                    stage="run_attempt",
                    level="error",
                    message="Run attempt failure finalized after owner exit",
                    created_at=now,
                    payload_json=json.dumps(
                        run_attempt_payload_v1(
                            attempt_id=str(latest_attempt["attempt_id"]),
                            status=RunStatus.FAILED.value,
                            finished_at=now,
                            error_classification=str(failure_intent.get("error_classification") or "unknown"),
                            error_summary=str(failure_intent.get("error_summary") or "worker_failure"),
                        ),
                        ensure_ascii=False,
                    ),
                )
            )
            if retryable:
                retry_run = run
                if latest_attempt.get("source") == "sqlite":
                    retry_run = sqlite_store.get_run_metadata(run.run_id, database_path=db_path) or run
                publication = _requeue_run(
                    store,
                    retry_run,
                    attempt_id=str(latest_attempt["attempt_id"]),
                    initial_backoff_seconds=settings.initial_backoff_seconds,
                    now=now,
                    queue_probe=probe_fn,
                    on_deferred=lambda not_before, _run_id=run.run_id, _attempt_id=str(latest_attempt["attempt_id"]): _schedule_deferred_retry_wakeup(
                        store,
                        run_id=_run_id,
                        attempt_id=_attempt_id,
                        delay_seconds=(not_before - now).total_seconds(),
                        queue_probe=queue_probe,
                    ),
                )
                if publication == "accepted":
                    _cancel_deferred_retry_wakeup(run.run_id, str(latest_attempt["attempt_id"]))
                    requeued_attempts += 1
                elif publication != "deferred":
                    _cancel_deferred_retry_wakeup(run.run_id, str(latest_attempt["attempt_id"]))
                    uncertain_attempts += 1
            else:
                terminal_failed_runs += 1
            continue

        running_attempts = [a for a in attempts if a["status"] == RunStatus.RUNNING.value]
        active_running = [
            a
            for a in running_attempts
            if a["lease_expires_at"] is not None and a["lease_expires_at"] >= now
        ]
        uncertain_lease_running = [
            a for a in running_attempts if a["lease_expires_at"] is None
        ]
        expired_running = [
            a
            for a in running_attempts
            if a["lease_expires_at"] is not None and a["lease_expires_at"] < now
        ]

        if active_running:
            quiet_active_attempts += len(active_running)
            for stale in expired_running:
                transition = _abandon_attempt_in_sqlite(
                    store,
                    run_id=run.run_id,
                    attempt=stale,
                    target_status="superseded",
                    now=now,
                    require_expired=True,
                    diagnostic_code="superseded_by_active_attempt",
                    diagnostic_message="Superseded by active attempt on same run",
                )
                if transition.get("transitioned"):
                    abandoned_attempts += 1
                    store.append_event(
                        RunEvent(
                            run_id=run.run_id,
                            event_id=str(uuid.uuid4()),
                            stage="run_attempt",
                            level="warning",
                            message="Run attempt superseded by active owner",
                            created_at=now,
                            payload_json=json.dumps(
                                run_attempt_payload_v1(
                                    attempt_id=stale["attempt_id"],
                                    status="abandoned",
                                    finished_at=now,
                                    error_classification="transient",
                                    error_summary="abandoned_lease_expired_superseded",
                                    retry_eligible=False,
                                ),
                                ensure_ascii=False,
                            ),
                        )
                    )
            continue

        if uncertain_lease_running:
            uncertain_attempts += len(uncertain_lease_running)
            _record_retryable_diagnostic(
                store,
                run_id=run.run_id,
                attempt=uncertain_lease_running[-1],
                diagnostic_code="ownership_uncertain",
                message="Attempt lease expiration missing; preserving run state for retryable reconciliation.",
                now=now,
                queue_job_id=uncertain_lease_running[-1].get("queue_job_id")
                or getattr(run, "queue_job_id", None),
            )
            continue

        if expired_running:
            newest_expired = expired_running[-1]
            effective_queue_job_id = str(
                newest_expired.get("queue_job_id")
                or getattr(run, "queue_job_id", None)
                or ""
            ).strip() or None
            if effective_queue_job_id:
                probe = _invoke_queue_probe(
                    probe_fn,
                    effective_queue_job_id,
                    worker_pid=newest_expired.get("worker_pid"),
                )
                if probe.state == "disconnected":
                    if cancel_requested and _local_sqlite_attempt_owner_exited(newest_expired):
                        probe = QueueProbeResult(
                            state="terminal",
                            raw_status="local_owner_exited",
                            detail="The cancelled run's local SQLite owner process no longer exists.",
                        )
                    else:
                        disconnected_queue_attempts += 1
                        _record_retryable_diagnostic(
                            store,
                            run_id=run.run_id,
                            attempt=newest_expired,
                            diagnostic_code="queue_disconnected",
                            message=(
                                f"Queue backend unreachable while checking job {effective_queue_job_id}; "
                                "preserving run state."
                            ),
                            now=now,
                            queue_job_id=effective_queue_job_id,
                            probe=probe,
                        )
                        continue
                if probe.state in {"active", "uncertain"}:
                    uncertain_attempts += 1
                    diag_code = (
                        "queue_job_still_active"
                        if probe.state == "active"
                        else "ownership_uncertain"
                    )
                    _record_retryable_diagnostic(
                        store,
                        run_id=run.run_id,
                        attempt=newest_expired,
                        diagnostic_code=diag_code,
                        message=(
                            f"Queue state ({probe.raw_status or probe.state}) does not prove abandonment "
                            f"for job {effective_queue_job_id}; preserving run state."
                        ),
                        now=now,
                        queue_job_id=effective_queue_job_id,
                        probe=probe,
                    )
                    continue

            transitioned_any = False
            for item in expired_running:
                attempt_id = str(item["attempt_id"])
                is_newest = attempt_id == str(newest_expired["attempt_id"])
                sqlite_target = (
                    RunStatus.CANCELLED.value
                    if cancel_requested
                    else ("abandoned" if is_newest else "superseded")
                )
                diag_summary = (
                    "cancel_requested_lease_expired"
                    if cancel_requested
                    else (
                        "abandoned_lease_expired"
                        if is_newest
                        else "abandoned_lease_expired_superseded"
                    )
                )
                transition = _abandon_attempt_in_sqlite(
                    store,
                    run_id=run.run_id,
                    attempt=item,
                    target_status=sqlite_target,
                    now=now,
                    require_expired=True,
                    diagnostic_code=diag_summary,
                    diagnostic_message="Run attempt lease expired and queue confirmed no active worker.",
                )
                if not transition.get("transitioned"):
                    if is_newest and transition.get("reason") == "lease_not_expired":
                        quiet_active_attempts += 1
                    continue

                transitioned_any = True
                abandoned_attempts += 1
                if cancel_requested:
                    store.append_event(
                        RunEvent(
                            run_id=run.run_id,
                            event_id=str(uuid.uuid4()),
                            stage="run_attempt",
                            level="info",
                            message="Run attempt cancelled (cancel requested; lease expired)",
                            created_at=now,
                            payload_json=json.dumps(
                                run_attempt_payload_v1(
                                    attempt_id=attempt_id,
                                    status=RunStatus.CANCELLED.value,
                                    finished_at=now,
                                    error_classification="canceled",
                                    error_summary="cancel_requested_lease_expired",
                                    retry_eligible=False,
                                ),
                                ensure_ascii=False,
                            ),
                        )
                    )
                    continue

                store.append_event(
                    RunEvent(
                        run_id=run.run_id,
                        event_id=str(uuid.uuid4()),
                        stage="run_attempt",
                        level="error",
                        message="Run attempt abandoned (lease expired)",
                        created_at=now,
                        payload_json=json.dumps(
                            run_attempt_payload_v1(
                                attempt_id=attempt_id,
                                status="abandoned",
                                finished_at=now,
                                error_classification="transient",
                                error_summary=diag_summary,
                                retry_eligible=is_newest,
                            ),
                            ensure_ascii=False,
                        ),
                    )
                )

                if not is_newest:
                    continue

                if attempt_count >= settings.maximum_attempts:
                    store.update_run_status(
                        run.run_id,
                        RunStatus.FAILED,
                        finished_at=now,
                        error_message="max_attempts_exhausted_abandoned",
                    )
                    terminal_failed_runs += 1
                    continue

                publication = _requeue_run(
                    store,
                    run,
                    attempt_id=str(newest_expired["attempt_id"]),
                    initial_backoff_seconds=settings.initial_backoff_seconds,
                    now=now,
                    queue_probe=probe_fn,
                    on_deferred=lambda not_before, _run_id=run.run_id, _attempt_id=str(newest_expired["attempt_id"]): _schedule_deferred_retry_wakeup(
                        store,
                        run_id=_run_id,
                        attempt_id=_attempt_id,
                        delay_seconds=(not_before - now).total_seconds(),
                        queue_probe=queue_probe,
                    ),
                )
                if publication == "accepted":
                    _cancel_deferred_retry_wakeup(run.run_id, str(newest_expired["attempt_id"]))
                    requeued_attempts += 1
                elif publication != "deferred":
                    _cancel_deferred_retry_wakeup(run.run_id, str(newest_expired["attempt_id"]))
                    uncertain_attempts += 1

            if cancel_requested and transitioned_any:
                store.update_run_status(
                    run.run_id,
                    RunStatus.CANCELLED,
                    finished_at=now,
                    error_message="cancel_requested_lease_expired",
                )
            continue

        # No active/expired `running` attempt exists. Check for lost/released ownership
        # when the run itself is still active (RUNNING, or QUEUED with a dead queue job).
        newest = attempts[-1]
        if newest["status"] in {RunStatus.SUCCEEDED.value, RunStatus.CANCELLED.value}:
            continue
        retry_queue_job_id = None
        deferred_until: datetime.datetime | None = None
        has_retry_state = False
        retry_state_reader = getattr(store, "get_run_retry_state_events", None)
        retry_db_path = _sqlite_path_for_store(store)
        if callable(retry_state_reader):
            retry_events = retry_state_reader(run.run_id, str(newest["attempt_id"]))
        elif retry_db_path is not None:
            retry_events = sqlite_store.get_run_retry_state_events(
                run.run_id, str(newest["attempt_id"]), database_path=retry_db_path
            )
        else:
            retry_events = store.get_events(run.run_id)
        for event in retry_events:
            if event.stage == "run_retry_deferred" and event.payload_json:
                try:
                    deferred_payload = json.loads(event.payload_json)
                except (TypeError, ValueError):
                    deferred_payload = None
                if isinstance(deferred_payload, dict) and deferred_payload.get("attempt_id") == newest["attempt_id"]:
                    deferred_until = _parse_iso_or_none(deferred_payload.get("not_before"))
                    has_retry_state = True
                continue
            if event.stage == "run_retry_intent" and event.payload_json:
                try:
                    intent_payload = json.loads(event.payload_json)
                except (TypeError, ValueError):
                    intent_payload = None
                if isinstance(intent_payload, dict) and intent_payload.get("attempt_id") == newest["attempt_id"]:
                    has_retry_state = True
                continue
            if event.stage != "run_retry_publication" or not event.payload_json:
                continue
            try:
                retry_publication = json.loads(event.payload_json)
            except (TypeError, ValueError):
                continue
            if (
                isinstance(retry_publication, dict)
                and retry_publication.get("attempt_id") == newest["attempt_id"]
            ):
                has_retry_state = True
                if retry_publication.get("outcome") == "accepted":
                    retry_queue_job_id = str(retry_publication.get("queue_job_id") or "").strip() or None
        if deferred_until is not None and deferred_until > now:
            if not cancel_requested:
                if (
                    getattr(run, "status", None) != RunStatus.QUEUED
                    or str(getattr(run, "queue_job_id", None) or "").strip()
                ):
                    _commit_run_queued_state(
                        store,
                        run,
                        queue_job_id="",
                        error_message="retry_backoff_deferred",
                    )
                _schedule_deferred_retry_wakeup(
                    store,
                    run_id=run.run_id,
                    attempt_id=str(newest["attempt_id"]),
                    delay_seconds=(deferred_until - now).total_seconds(),
                    queue_probe=queue_probe,
                )
                continue
        run_queue_job_id = str(
            retry_queue_job_id or getattr(run, "queue_job_id", None) or newest.get("queue_job_id") or ""
        ).strip() or None
        if run.status == RunStatus.QUEUED:
            if not run_queue_job_id and not has_retry_state:
                continue
            if run_queue_job_id:
                probe = _invoke_queue_probe(
                    probe_fn,
                    run_queue_job_id,
                    worker_pid=newest.get("worker_pid"),
                )
                if probe.state == "disconnected":
                    disconnected_queue_attempts += 1
                    _record_retryable_diagnostic(
                        store,
                        run_id=run.run_id,
                        attempt=newest,
                        diagnostic_code="queue_disconnected",
                        message=(
                            f"Queue backend unreachable while checking queued job {run_queue_job_id}; "
                            "preserving queued state."
                        ),
                        now=now,
                        queue_job_id=run_queue_job_id,
                        probe=probe,
                    )
                    continue
                if probe.state in {"active", "uncertain"}:
                    continue
        elif run_queue_job_id:
            probe = _invoke_queue_probe(
                probe_fn,
                run_queue_job_id,
                worker_pid=newest.get("worker_pid"),
            )
            if probe.state == "disconnected":
                disconnected_queue_attempts += 1
                _record_retryable_diagnostic(
                    store,
                    run_id=run.run_id,
                    attempt=newest,
                    diagnostic_code="queue_disconnected",
                    message=(
                        f"Queue backend unreachable while verifying lost ownership for job {run_queue_job_id}; "
                        "preserving run state."
                    ),
                    now=now,
                    queue_job_id=run_queue_job_id,
                    probe=probe,
                )
                continue
            if probe.state in {"active", "uncertain"}:
                uncertain_attempts += 1
                diag_code = (
                    "queue_job_still_active"
                    if probe.state == "active"
                    else "ownership_uncertain"
                )
                _record_retryable_diagnostic(
                    store,
                    run_id=run.run_id,
                    attempt=newest,
                    diagnostic_code=diag_code,
                    message=(
                        f"Queue state ({probe.raw_status or probe.state}) remains active or uncertain "
                        f"for job {run_queue_job_id}; preserving run state."
                    ),
                    now=now,
                    queue_job_id=run_queue_job_id,
                    probe=probe,
                )
                continue

        lost_ownership_attempts += 1
        if cancel_requested:
            store.update_run_status(
                run.run_id,
                RunStatus.CANCELLED,
                finished_at=now,
                error_message="cancel_requested_ownership_lost",
            )
        elif attempt_count >= settings.maximum_attempts:
            store.update_run_status(
                run.run_id,
                RunStatus.FAILED,
                finished_at=now,
                error_message="max_attempts_exhausted_abandoned",
            )
            terminal_failed_runs += 1
        else:
            publication = _requeue_run(
                store,
                run,
                attempt_id=str(newest["attempt_id"]),
                initial_backoff_seconds=settings.initial_backoff_seconds,
                now=now,
                queue_probe=probe_fn,
                on_deferred=lambda not_before, _run_id=run.run_id, _attempt_id=str(newest["attempt_id"]): _schedule_deferred_retry_wakeup(
                    store,
                    run_id=_run_id,
                    attempt_id=_attempt_id,
                    delay_seconds=(not_before - now).total_seconds(),
                    queue_probe=queue_probe,
                ),
            )
            if publication == "accepted":
                _cancel_deferred_retry_wakeup(run.run_id, str(newest["attempt_id"]))
                requeued_attempts += 1
            elif publication != "deferred":
                _cancel_deferred_retry_wakeup(run.run_id, str(newest["attempt_id"]))
                uncertain_attempts += 1

    candidate_summary = store.reconcile_candidate_profile_attempts(now=now)
    return ReconcileSummary(
        scanned_runs=scanned_runs,
        abandoned_attempts=abandoned_attempts,
        requeued_attempts=requeued_attempts,
        terminal_failed_runs=terminal_failed_runs,
        candidate_profile_abandoned_attempts=int(candidate_summary.get("abandoned") or 0),
        candidate_profile_purged_sources=int(candidate_summary.get("purged") or 0),
        quiet_active_attempts=quiet_active_attempts,
        uncertain_attempts=uncertain_attempts,
        disconnected_queue_attempts=disconnected_queue_attempts,
        lost_ownership_attempts=lost_ownership_attempts,
    )

