"""
@meta
type: test
scope: unit
domain: admin_ui
covers:
  - shared run lifecycle policy helpers
excludes:
  - live HTTP deployment
tags:
  - fast
  - ci-safe
"""

from __future__ import annotations

import datetime

from fitcv_cp import run_lifecycle
from fitcv_cp.models import JobStageStatus, PipelineRun, ResultBucket, RunStatus
from fitcv_cp.run_lifecycle import (
    can_archive_run,
    can_cancel_run,
    can_retry_run,
    can_unarchive_run,
    cancel_request_target_status,
    is_stale_cancelling,
    run_status_projection,
    timeout_reference_timestamp,
    timeout_transition_for_run,
)

def test_prototype_stage_registry_owns_order_labels_and_aliases() -> None:
    assert [(stage.stage_id, stage.label, stage.ordinal) for stage in run_lifecycle.PROTOTYPE_STAGES] == [
        ("enrichment", "Enrichment", 1),
        ("screening", "Screening", 2),
        ("shortlisting", "Shortlisting", 3),
        ("ranking", "Ranking", 4),
        ("cv-generation", "CV Generation", 5),
    ]
    assert run_lifecycle.HISTORICAL_STAGE_LABELS["cv-analysis"] == "CV Analysis"
    assert run_lifecycle.canonical_stage_id("normalize") == "enrichment"
    assert run_lifecycle.canonical_stage_id("enrich") == "enrichment"
    assert run_lifecycle.canonical_stage_id("rule_filter") == "screening"
    assert run_lifecycle.canonical_stage_id("shortlist") == "shortlisting"
    assert run_lifecycle.canonical_stage_id("ranking") == "ranking"
    assert run_lifecycle.canonical_stage_id("cv_analysis") == "cv-analysis"
    assert run_lifecycle.canonical_stage_id("cv_generation") == "cv-generation"
    assert run_lifecycle.canonical_stage_id("unknown") is None

def test_run_display_status_uses_prototype_labels() -> None:
    for status in (RunStatus.QUEUED, RunStatus.RUNNING):
        assert run_lifecycle.run_display_status(status) == "Running"
    assert run_lifecycle.run_display_status(RunStatus.CANCELLING) == "Cancelling"
    assert run_lifecycle.run_display_status(RunStatus.AWAITING_CONTINUE) == "Awaiting Continue"
    assert run_lifecycle.run_display_status(RunStatus.SUCCEEDED) == "Succeeded"
    assert run_lifecycle.run_display_status(RunStatus.CANCELLED) == "Cancelled"
    assert run_lifecycle.run_display_status(RunStatus.FAILED) == "Failed"

def test_job_result_bucket_is_exhaustive_only_for_evaluated_rows() -> None:
    assert run_lifecycle.result_bucket_for_job_stage(JobStageStatus.PASSED) == ResultBucket.PASSED
    assert run_lifecycle.result_bucket_for_job_stage(JobStageStatus.GENERATED) == ResultBucket.PASSED
    assert run_lifecycle.result_bucket_for_job_stage(JobStageStatus.REVIEW_REQUIRED, has_usable_output=True) == ResultBucket.PASSED
    assert run_lifecycle.result_bucket_for_job_stage(JobStageStatus.REJECTED) == ResultBucket.REJECTED
    assert run_lifecycle.result_bucket_for_job_stage(JobStageStatus.BLOCKED) == ResultBucket.REJECTED
    assert run_lifecycle.result_bucket_for_job_stage(JobStageStatus.FAILED) == ResultBucket.REJECTED
    assert run_lifecycle.result_bucket_for_job_stage(JobStageStatus.REVIEW_REQUIRED) == ResultBucket.REJECTED
    assert run_lifecycle.result_bucket_for_job_stage(JobStageStatus.SKIPPED, skip_is_terminal_rejection=True) == ResultBucket.REJECTED
    assert run_lifecycle.result_bucket_for_job_stage(JobStageStatus.SKIPPED) is None
    assert run_lifecycle.result_bucket_for_job_stage(JobStageStatus.PENDING) is None

def test_terminal_run_decision_preserves_partial_results() -> None:
    assert run_lifecycle.decide_terminal_run(
        orchestration_completed=True, cancelled=False, required_failure=False,
        unresolved_jobs=0, partial_stages=0, usable_results=3,
    ) == (RunStatus.SUCCEEDED, False, "succeeded")
    assert run_lifecycle.decide_terminal_run(
        orchestration_completed=True, cancelled=False, required_failure=False,
        unresolved_jobs=0, partial_stages=1, usable_results=3,
    ) == (RunStatus.SUCCEEDED, True, "partial_completion")
    assert run_lifecycle.decide_terminal_run(
        orchestration_completed=False, cancelled=False, required_failure=True,
        unresolved_jobs=0, partial_stages=0, usable_results=2,
    ) == (RunStatus.FAILED, True, "partial_completion")
    assert run_lifecycle.decide_terminal_run(
        orchestration_completed=True, cancelled=False, required_failure=False,
        unresolved_jobs=1, partial_stages=0, usable_results=0,
    ) == (RunStatus.FAILED, False, "failed")
    assert run_lifecycle.decide_terminal_run(
        orchestration_completed=True, cancelled=True, required_failure=False,
        unresolved_jobs=0, partial_stages=0, usable_results=1,
    ) == (RunStatus.CANCELLED, True, "partial_completion")


def _run(status: RunStatus, **overrides: object) -> PipelineRun:
    created_at = datetime.datetime(2026, 7, 12, 12, 0, tzinfo=datetime.timezone.utc)
    payload = {
        "run_id": "run-1",
        "status": status,
        "triggered_by": "tester",
        "trigger_source": "unit",
        "jobs_path": "data/jobs.json",
        "config_path": ".env.yaml",
        "created_at": created_at,
    }
    payload.update(overrides)
    return PipelineRun(**payload)


def test_run_status_projection_marks_active_and_archived() -> None:
    run = _run(RunStatus.RUNNING, raw_status="worker_busy", archived_at=datetime.datetime.now(datetime.timezone.utc))

    assert run_status_projection(run) == {
        "status": "running",
        "raw_status": "worker_busy",
        "display_status": "worker_busy",
        "is_active": True,
        "is_terminal": False,
        "is_awaiting_continue": False,
        "is_archived": True,
    }


def test_run_status_projection_labels_manual_review_checkpoint() -> None:
    projection = run_status_projection(_run(RunStatus.AWAITING_CONTINUE))

    assert projection["display_status"] == "Awaiting Continue"
    assert projection["is_active"] is False
    assert projection["is_awaiting_continue"] is True


def test_run_status_projection_labels_cancelling_explicitly() -> None:
    projection = run_status_projection(_run(RunStatus.CANCELLING))

    assert projection["display_status"] == "Cancelling"


def test_cancel_retry_archive_and_unarchive_guards() -> None:
    assert can_cancel_run(_run(RunStatus.QUEUED)) is True
    assert can_cancel_run(_run(RunStatus.RUNNING)) is True
    assert can_cancel_run(_run(RunStatus.SUCCEEDED)) is False

    assert can_retry_run(_run(RunStatus.FAILED)) is True
    assert can_retry_run(_run(RunStatus.CANCELLED)) is False
    assert can_retry_run(_run(RunStatus.FAILED, cancel_requested_at=datetime.datetime.now(datetime.timezone.utc))) is False

    assert can_archive_run(_run(RunStatus.SUCCEEDED)) is True
    assert can_archive_run(_run(RunStatus.SUCCEEDED, archived_at=datetime.datetime.now(datetime.timezone.utc))) is False
    assert can_unarchive_run(_run(RunStatus.SUCCEEDED, archived_at=datetime.datetime.now(datetime.timezone.utc))) is True


def test_is_stale_cancelling_uses_start_and_cancel_timestamps() -> None:
    now = datetime.datetime(2026, 7, 12, 12, 5, tzinfo=datetime.timezone.utc)

    queued_cancel = _run(RunStatus.CANCELLING, started_at=None)
    assert is_stale_cancelling(queued_cancel, now=now) is True

    fresh_cancel = _run(
        RunStatus.CANCELLING,
        started_at=now - datetime.timedelta(minutes=10),
        cancel_requested_at=now - datetime.timedelta(minutes=1),
    )
    assert is_stale_cancelling(fresh_cancel, now=now) is False

    stale_cancel = _run(
        RunStatus.CANCELLING,
        started_at=now - datetime.timedelta(minutes=10),
        cancel_requested_at=now - datetime.timedelta(minutes=3),
    )
    assert is_stale_cancelling(stale_cancel, now=now) is True


def test_cancel_target_and_timeout_helpers() -> None:
    queued = _run(RunStatus.QUEUED)
    awaiting = _run(RunStatus.AWAITING_CONTINUE)
    running = _run(RunStatus.RUNNING, started_at=datetime.datetime(2026, 7, 12, 12, 1, tzinfo=datetime.timezone.utc))

    assert cancel_request_target_status(awaiting) == RunStatus.CANCELLED
    assert cancel_request_target_status(queued, cancelled_in_queue=True) == RunStatus.CANCELLED
    assert cancel_request_target_status(queued) == RunStatus.CANCELLING

    assert timeout_reference_timestamp(queued) == queued.created_at
    assert timeout_reference_timestamp(awaiting) == awaiting.created_at
    assert timeout_reference_timestamp(running) == running.started_at
    assert timeout_reference_timestamp(_run(RunStatus.SUCCEEDED)) is None

    assert timeout_transition_for_run(queued, 15) == (
        RunStatus.CANCELLED,
        "Run timed out after waiting more than 15 minute(s) in the queue.",
        None,
    )
    assert timeout_transition_for_run(awaiting, 15) == (
        RunStatus.CANCELLED,
        "Run timed out after waiting more than 15 minute(s) for manual continuation.",
        None,
    )
    assert timeout_transition_for_run(running, 15) == (
        RunStatus.FAILED,
        "Run exceeded the maximum runtime of 15 minute(s).",
        "run_lifecycle_timeout",
    )
