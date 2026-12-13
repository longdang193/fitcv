"""@meta
name: queue
type: module
domain: runtime
ownership: infrastructure
responsibility:
  - Module metadata placeholder for src.fitcv_cp.queue.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

import importlib
import multiprocessing
import os
import sys
import threading
import time
import types
import uuid
from datetime import datetime, timezone
from typing import Optional

from fitcv_cp.runtime_contracts import (
    is_truthy_env,
    normalize_orchestration_status,
    parse_bounded_float_env,
)
# Set spawn context BEFORE rq is imported — rq's scheduler module uses
# get_context('fork') at import time, which fails on Windows.
_orig_get_context = multiprocessing.get_context
_spawn_ctx = _orig_get_context("spawn")


def _patched_get_context(method: str):
    if method == "fork":
        return _spawn_ctx
    return _orig_get_context(method)


multiprocessing.get_context = _patched_get_context

# Pre-load a stub for rq.scheduler BEFORE any rq sub-module is imported.
# rq/worker/__init__.py → rq/worker/base.py executes
#   "from ..scheduler import RQScheduler" at module scope.
# By injecting a stub into sys.modules first, Python finds it there and
# returns it instead of executing the real module body (which would hit the
# unpatched get_context).
_rq_scheduler_stub = types.ModuleType("rq.scheduler")
_rq_scheduler_stub.ForkProcess = _spawn_ctx.Process
_rq_scheduler_stub.RQScheduler = object  # placeholder; replaced below
sys.modules["rq.scheduler"] = _rq_scheduler_stub

import redis
from rq import Queue
from rq.job import Retry

# Remove the stub so reload() can re-import the real module from disk.
sys.modules.pop("rq.scheduler", None)
import rq.scheduler as _real_scheduler_mod
_real_scheduler = importlib.reload(_real_scheduler_mod)
_rq_scheduler_stub.ForkProcess = _real_scheduler.ForkProcess
_rq_scheduler_stub.RQScheduler = _real_scheduler.RQScheduler
from rq.job import Job

_QUEUES_BY_REDIS_URL: dict[str, Queue] = {}
_INLINE_JOB_STATUS: dict[str, str] = {}


def _normalized_redis_url(redis_url: str) -> str:
    return str(redis_url or "").strip() or "redis://redis:6379/0"


def _inline_execution_enabled() -> bool:
    return is_truthy_env(os.environ.get("FITCV_CP_INLINE_EXECUTION"))


def _inline_start_delay_seconds() -> float:
    return parse_bounded_float_env(
        os.environ.get("FITCV_CP_INLINE_START_DELAY_SECONDS", "0.05"),
        default=0.05,
        minimum=0.0,
        maximum=1.0,
    )


def _enqueue_inline_after_delay(
    target: object,
    args: tuple[object, ...],
    queue_job_id: str | None = None,
) -> str:
    queue_job_id = str(queue_job_id or f"inline-{uuid.uuid4()}")
    _INLINE_JOB_STATUS[queue_job_id] = "queued"
    if is_truthy_env(os.environ.get("FITCV_LOCAL_MODE")):
        from fitcv_cp.local_app import LocalAppBusyError, get_local_job_executor

        try:
            get_local_job_executor().submit(target, queue_job_id, *args)
        except LocalAppBusyError:
            _INLINE_JOB_STATUS[queue_job_id] = "rejected_busy"
            raise
        return queue_job_id
    thread = threading.Thread(
        target=target,
        args=(queue_job_id, *args),
        daemon=True,
    )
    thread.start()
    return queue_job_id


def _run_inline_job(
    job_id: str,
    run_id: str,
    jobs_path: str,
    config_path: str,
    attempt_id: str | None = None,
) -> None:
    from fitcv_cp import worker_job  # noqa: F401
    from fitcv_cp.sqlite_store import append_event, get_run, update_run_status
    from fitcv_cp.models import RunEvent, RunStatus

    from fitcv_cp.retry_settings import get_run_retry_settings

    try:
        run = get_run(run_id)
    except Exception:
        run = None
    settings = get_run_retry_settings(run)
    _INLINE_JOB_STATUS[job_id] = "started"
    for attempt_index in range(settings.maximum_attempts):
        current_attempt_id = attempt_id if attempt_index == 0 and attempt_id else str(uuid.uuid4())
        try:
            worker_job.execute_pipeline_run(
                run_id=run_id,
                jobs_path=jobs_path,
                config_path=config_path,
                attempt_id=current_attempt_id,
                queue_job_id=job_id,
            )
            _INLINE_JOB_STATUS[job_id] = "finished"
            return
        except Exception as exc:
            if attempt_index + 1 < settings.maximum_attempts:
                if settings.initial_backoff_seconds > 0:
                    time.sleep(settings.initial_backoff_seconds)
                continue
            _INLINE_JOB_STATUS[job_id] = "failed"
            update_run_status(
                run_id,
                RunStatus.FAILED,
                finished_at=datetime.now(timezone.utc),
                error_message=f"Inline execution failed: {exc}",
                error_stage="inline_execution",
            )
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="inline_execution",
                    level="error",
                    message=f"Inline execution failed: {exc}",
                    created_at=datetime.now(timezone.utc),
                )
            )


def _run_inline_job_after_delay(
    job_id: str,
    run_id: str,
    jobs_path: str,
    config_path: str,
    attempt_id: str | None = None,
) -> None:
    delay_seconds = _inline_start_delay_seconds()
    if delay_seconds > 0:
        time.sleep(delay_seconds)
    if attempt_id is None:
        _run_inline_job(job_id, run_id, jobs_path, config_path)
        return
    _run_inline_job(job_id, run_id, jobs_path, config_path, attempt_id)

def _run_inline_cv_regenerate_once(
    job_id: str,
    run_id: str,
    job_url: str,
    actor: str,
    note: str | None,
    cv_version_id: str | None,
    parent_cv_version_id: str | None,
    idempotency_key: str | None,
    action_id: str | None,
) -> None:
    from fitcv_cp import worker_job  # noqa: F401

    _INLINE_JOB_STATUS[job_id] = "started"
    try:
        worker_job.execute_cv_regenerate_once(
            run_id=run_id,
            job_url=job_url,
            actor=actor,
            note=note,
            cv_version_id=cv_version_id,
            parent_cv_version_id=parent_cv_version_id,
            idempotency_key=idempotency_key,
            action_id=action_id,
        )
        _INLINE_JOB_STATUS[job_id] = "finished"
    except ValueError as exc:
        # Test harness can enqueue inline follow-up work after mocked run scope ends.
        # Treat missing run as terminal/no-op instead of leaking thread exceptions.
        if str(exc) == "run_not_found":
            _INLINE_JOB_STATUS[job_id] = "missing_run"
            return
        _INLINE_JOB_STATUS[job_id] = "failed"
        raise
    except Exception:
        _INLINE_JOB_STATUS[job_id] = "failed"
        raise

def _run_inline_cv_regenerate_once_after_delay(
    job_id: str,
    run_id: str,
    job_url: str,
    actor: str,
    note: str | None,
    cv_version_id: str | None,
    parent_cv_version_id: str | None,
    idempotency_key: str | None,
    action_id: str | None,
) -> None:
    delay_seconds = _inline_start_delay_seconds()
    if delay_seconds > 0:
        time.sleep(delay_seconds)
    _run_inline_cv_regenerate_once(
        job_id=job_id,
        run_id=run_id,
        job_url=job_url,
        actor=actor,
        note=note,
        cv_version_id=cv_version_id,
        parent_cv_version_id=parent_cv_version_id,
        idempotency_key=idempotency_key,
        action_id=action_id,
    )


def _run_inline_manual_cv_generation(
    job_id: str,
    run_id: str,
    run_job_id: str,
    job_url: str,
    reason: str,
    actor: str,
    cv_version_id: str | None,
    idempotency_key: str | None,
    action_id: str | None,
) -> None:
    from fitcv_cp import worker_job  # noqa: F401

    _INLINE_JOB_STATUS[job_id] = "started"
    try:
        worker_job.execute_manual_cv_generation(
            run_id=run_id,
            run_job_id=run_job_id,
            job_url=job_url,
            reason=reason,
            actor=actor,
            cv_version_id=cv_version_id,
            idempotency_key=idempotency_key,
            action_id=action_id,
        )
        _INLINE_JOB_STATUS[job_id] = "finished"
    except ValueError as exc:
        if str(exc) == "run_not_found":
            _INLINE_JOB_STATUS[job_id] = "missing_run"
            return
        _INLINE_JOB_STATUS[job_id] = "failed"
        raise
    except Exception:
        _INLINE_JOB_STATUS[job_id] = "failed"
        raise


def _run_inline_manual_cv_generation_after_delay(
    job_id: str,
    run_id: str,
    run_job_id: str,
    job_url: str,
    reason: str,
    actor: str,
    cv_version_id: str | None,
    idempotency_key: str | None,
    action_id: str | None,
) -> None:
    delay_seconds = _inline_start_delay_seconds()
    if delay_seconds > 0:
        time.sleep(delay_seconds)
    _run_inline_manual_cv_generation(
        job_id=job_id,
        run_id=run_id,
        run_job_id=run_job_id,
        job_url=job_url,
        reason=reason,
        actor=actor,
        cv_version_id=cv_version_id,
        idempotency_key=idempotency_key,
        action_id=action_id,
    )


def get_queue(redis_url: str = "redis://redis:6379/0") -> Queue:
    normalized = _normalized_redis_url(redis_url)
    queue = _QUEUES_BY_REDIS_URL.get(normalized)
    if queue is None:
        conn = redis.from_url(normalized)
        queue = Queue("fitcv", connection=conn)
        _QUEUES_BY_REDIS_URL[normalized] = queue
    return queue


def enqueue_run_with_job_id(
    jobs_path: str,
    config_path: str,
    triggered_by: str,
    redis_url: str = "redis://redis:6379/0",
    run_id: Optional[str] = None,
    queue_job_id: str | None = None,
) -> tuple[str, str]:
    """Enqueue a pipeline run. Returns (run_id, rq_job_id)."""
    _ = triggered_by  # backward-compatible placeholder; intentionally unused in queue transport.
    if run_id is None:
        run_id = str(uuid.uuid4())
    requested_queue_job_id = str(queue_job_id or "").strip() or None
    if _inline_execution_enabled():
        if requested_queue_job_id and requested_queue_job_id in _INLINE_JOB_STATUS:
            return run_id, requested_queue_job_id
        job_id = _enqueue_inline_after_delay(
            _run_inline_job_after_delay,
            (run_id, jobs_path, config_path, str(uuid.uuid4())),
            queue_job_id=requested_queue_job_id,
        )
        return run_id, job_id
    retry: Retry | None = None

    from fitcv_cp.retry_settings import get_run_retry_settings

    try:
        run = get_run(run_id)
    except Exception:
        run = None
    settings = get_run_retry_settings(run)
    if settings.maximum_attempts > 1:
        retry = Retry(
            max=settings.maximum_attempts - 1,
            interval=settings.initial_backoff_seconds,
        )


    from fitcv_cp import worker_job  # noqa: F401
    q = get_queue(redis_url)
    if requested_queue_job_id and q.fetch_job(requested_queue_job_id) is not None:
        return run_id, requested_queue_job_id
    job = q.enqueue(
        worker_job.execute_pipeline_run,
        run_id=run_id,
        jobs_path=jobs_path,
        config_path=config_path,
        job_timeout=3600,
        retry=retry,
        **({"job_id": requested_queue_job_id} if requested_queue_job_id else {}),
    )
    return run_id, job.id


def enqueue_run(
    jobs_path: str,
    config_path: str,
    triggered_by: str,
    redis_url: str = "redis://redis:6379/0",
    run_id: Optional[str] = None,
) -> str:
    """Enqueue a pipeline run. Returns the run_id (backward-compatible wrapper)."""
    run_id, _job_id = enqueue_run_with_job_id(
        jobs_path=jobs_path,
        config_path=config_path,
        triggered_by=triggered_by,
        redis_url=redis_url,
        run_id=run_id,
    )
    return run_id

def _run_inline_scan(job_id: str, scan_id: str) -> None:
    try:
        from fitcv_cp.scan_worker import execute_scan

        execute_scan(scan_id)
        _INLINE_JOB_STATUS[job_id] = "finished"
    except Exception:
        _INLINE_JOB_STATUS[job_id] = "failed"
        raise

def enqueue_scan_with_job_id(
    scan_id: str, redis_url: str = "redis://redis:6379/0"
) -> str:
    from fitcv_cp import sqlite_store

    try:
        existing_job_id = sqlite_store.get_scan_queue_job_id(scan_id)
    except sqlite_store.DatabaseSchemaIncompatibleError:
        existing_job_id = None
    if existing_job_id:
        return existing_job_id
    job_id = f"scan-{scan_id}"
    if _inline_execution_enabled():
        from fitcv_cp.local_app import get_local_job_executor

        _INLINE_JOB_STATUS[job_id] = "queued"
        try:
            get_local_job_executor().submit(_run_inline_scan, job_id, scan_id)
            try:
                sqlite_store.bind_scan_queue_job(scan_id, job_id)
            except (ValueError, sqlite_store.DatabaseSchemaIncompatibleError) as exc:
                if isinstance(exc, sqlite_store.DatabaseSchemaIncompatibleError):
                    return job_id
                if str(exc) != "scan_not_found":
                    raise
        except Exception:
            _INLINE_JOB_STATUS.pop(job_id, None)
            raise
        return job_id
    from fitcv_cp import scan_worker

    job = get_queue(redis_url).enqueue(
        scan_worker.execute_scan,
        scan_id=scan_id,
        job_id=job_id,
        job_timeout=3600,
    )
    queue_job_id = str(job.id)
    try:
        sqlite_store.bind_scan_queue_job(scan_id, queue_job_id)
    except (ValueError, sqlite_store.DatabaseSchemaIncompatibleError) as exc:
        if isinstance(exc, sqlite_store.DatabaseSchemaIncompatibleError):
            return queue_job_id
        if str(exc) != "scan_not_found":
            raise
    return queue_job_id


def _run_inline_candidate_profile_stage(
    job_id: str,
    attempt_id: str,
    stage: str,
    claim_id: str,
    expected_revision: int,
    targets: list[str] | None,
) -> None:
    from fitcv_cp.candidate_profile_service import execute_candidate_profile_stage

    _INLINE_JOB_STATUS[job_id] = "started"
    try:
        execute_candidate_profile_stage(
            attempt_id=attempt_id,
            stage=stage,
            claim_id=claim_id,
            expected_revision=expected_revision,
            targets=targets,
        )
        _INLINE_JOB_STATUS[job_id] = "finished"
    except Exception:
        _INLINE_JOB_STATUS[job_id] = "failed"
        raise


def enqueue_candidate_profile_stage(
    *,
    attempt_id: str,
    stage: str,
    claim_id: str,
    expected_revision: int,
    targets: list[str] | None = None,
    redis_url: str = "redis://redis:6379/0",
) -> str:
    job_id = f"candidate-profile-{attempt_id}-{stage}-{claim_id}"
    if _inline_execution_enabled():
        return _enqueue_inline_after_delay(
            _run_inline_candidate_profile_stage,
            (attempt_id, stage, claim_id, expected_revision, targets),
        )
    from fitcv_cp.candidate_profile_service import execute_candidate_profile_stage

    job = get_queue(redis_url).enqueue(
        execute_candidate_profile_stage,
        attempt_id=attempt_id,
        stage=stage,
        claim_id=claim_id,
        expected_revision=expected_revision,
        targets=targets,
        job_id=job_id,
        job_timeout=1800,
    )
    return str(job.id)

def enqueue_cv_regenerate_once_with_job_id(
    *,
    run_id: str,
    job_url: str,
    actor: str,
    note: str | None = None,
    cv_version_id: str | None = None,
    parent_cv_version_id: str | None = None,
    idempotency_key: str | None = None,
    action_id: str | None = None,
    redis_url: str = "redis://redis:6379/0",
) -> str:
    """Enqueue a bounded regenerate-once CV review job. Returns rq_job_id."""
    if _inline_execution_enabled():
        queue_job_id = _enqueue_inline_after_delay(
            _run_inline_cv_regenerate_once_after_delay,
            (
                run_id,
                job_url,
                actor,
                note,
                cv_version_id,
                parent_cv_version_id,
                idempotency_key,
                action_id,
            ),
        )
        return queue_job_id
    from fitcv_cp import worker_job  # noqa: F401

    q = get_queue(redis_url)
    job = q.enqueue(
        worker_job.execute_cv_regenerate_once,
        run_id=run_id,
        job_url=job_url,
        actor=actor,
        note=note,
        cv_version_id=cv_version_id,
        parent_cv_version_id=parent_cv_version_id,
        idempotency_key=idempotency_key,
        action_id=action_id,
        job_timeout=1800,
    )
    return str(job.id)


def enqueue_manual_cv_generation_with_job_id(
    *,
    run_id: str,
    run_job_id: str,
    job_url: str,
    reason: str,
    actor: str,
    cv_version_id: str | None = None,
    idempotency_key: str | None = None,
    action_id: str | None = None,
    redis_url: str = "redis://redis:6379/0",
) -> str:
    """Enqueue a manual Stage 7 CV generation job for a ranked outside-cutoff job."""
    if _inline_execution_enabled():
        return _enqueue_inline_after_delay(
            _run_inline_manual_cv_generation_after_delay,
            (
                run_id,
                run_job_id,
                job_url,
                reason,
                actor,
                cv_version_id,
                idempotency_key,
                action_id,
            ),
        )
    from fitcv_cp import worker_job  # noqa: F401

    q = get_queue(redis_url)
    job = q.enqueue(
        worker_job.execute_manual_cv_generation,
        run_id=run_id,
        run_job_id=run_job_id,
        job_url=job_url,
        reason=reason,
        actor=actor,
        cv_version_id=cv_version_id,
        idempotency_key=idempotency_key,
        action_id=action_id,
        job_timeout=1800,
    )
    return str(job.id)


def cancel_queued_run(queue_job_id: str, redis_url: str = "redis://redis:6379/0") -> bool:
    """Attempt to cancel a queued RQ job before the worker claims it.

    Returns True if the job was successfully cancelled/removed.
    Returns False if the job was already claimed, missing, or not cancelable.
    """
    if queue_job_id.startswith("inline-"):
        state = _INLINE_JOB_STATUS.get(queue_job_id)
        if state == "queued":
            _INLINE_JOB_STATUS[queue_job_id] = "cancelled"
            return True
        return False
    from rq.exceptions import NoSuchJobError

    conn = redis.from_url(redis_url)
    try:
        job = Job.fetch(queue_job_id, connection=conn)
        job.cancel()
        return True
    except (NoSuchJobError, Exception):
        return False

def get_queue_job_status(queue_job_id: str, redis_url: str = "redis://redis:6379/0") -> str:
    """Return canonical queue job status for orchestration adapter usage."""
    if queue_job_id.startswith("inline-"):
        return normalize_orchestration_status(_INLINE_JOB_STATUS.get(queue_job_id, "missing"))
    from rq.exceptions import NoSuchJobError

    conn = redis.from_url(redis_url)
    try:
        job = Job.fetch(queue_job_id, connection=conn)
        return normalize_orchestration_status(str(job.get_status(refresh=True) or "unknown"))
    except NoSuchJobError:
        return normalize_orchestration_status("missing")
    except Exception:
        return normalize_orchestration_status("unknown")


def run_simple_worker(
    redis_url: str = "redis://redis:6379/0",
    *,
    queue_name: str = "fitcv",
    worker_cls: type[object] | None = None,
) -> None:
    """Run one RQ SimpleWorker process owning a single telemetry drainer."""
    from rq import SimpleWorker

    from fitcv_cp.reporter import process_event_delivery_owner

    conn = redis.from_url(_normalized_redis_url(redis_url))
    queue = Queue(queue_name, connection=conn)
    selected_worker_cls = worker_cls or SimpleWorker
    worker = selected_worker_cls([queue], connection=conn)
    with process_event_delivery_owner(limit=20):
        worker.work()

