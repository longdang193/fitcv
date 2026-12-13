import json
from unittest.mock import MagicMock, patch
import pytest

from fitcv.ranking_contract import build_ranking_cv_handoff
from fitcv_cp import sqlite_store
from fitcv_cp.backend_runtime import set_backend_runtime
from fitcv_cp.models import RunStatus
from fitcv_cp.worker_job import _stage_technical_failure, execute_pipeline_run


@pytest.fixture(autouse=True)
def _isolate_worker_database(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    set_backend_runtime(None)
    database_path = tmp_path / "fitcv-cp.sqlite3"
    monkeypatch.setenv("FITCV_CP_DATA_BACKEND", "sqlite")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(database_path))
    sqlite_store.initialize_control_plane_database(database_path, tmp_path / "candidate-profile.yaml")
    yield
    set_backend_runtime(None)


def _valid_handoff_items():
    return [
        {
            **build_ranking_cv_handoff(
                {
                    "canonical_job_identity": f"job-{index}",
                    "job_qualifiers": {},
                    "baseline_rank": index,
                    "ai_score": 0.8,
                    "score_status": "valid",
                    "disposition": "rankable",
                    "retry_eligible": False,
                    "candidate_profile_revision": "profile-r1",
                    "ranking_order_version": "ai-only-v1",
                    "ranking_policy_version": "ranking-v2",
                    "source_provenance": {"source": "test"},
                },
                candidate_profile_revision="profile-r1",
                ranking_order_version="ai-only-v1",
                ranking_policy_version="ranking-v2",
                source_provenance={"source": "test"},
            ),
            "handoff_status": "complete",
        }
        for index in (1, 2)
    ]

def _summary(*, ranking_status="completed", generation_status="completed", generation_records=None):
    return {
        "run_id": "run-terminalization",
        "total_jobs": 2,
        "passed_filter": 2,
        "ranked": 2,
        "cvs_generated": 0,
        "cv_generation_debug_records": list(generation_records or []),
        "stage_transition_artifacts": {
            "schema_version": "stage_transition_artifacts_v8",
            "stages": {
                "ranking": {
                    "status": ranking_status,
                    "decision_summary": {},
                    "output_counts": {"ranked_jobs": 2},
                    "ranking_cv_handoff": {
                        "status": "complete",
                        "items": _valid_handoff_items(),
                    },
                    "selected_ranking_identities": ["job-1", "job-2"],
                },
                "cv_analysis": {
                    "status": "completed",
                    "decision_summary": {},
                    "output_counts": {"analysis_failed": 0},
                },
                "cv_generation": {
                    "status": generation_status,
                    "decision_summary": {},
                    "output_counts": {
                        "accepted": 0,
                        "review_required": 0,
                        "validation_failed": 0,
                        "generation_failed": sum(
                            1 for row in generation_records or []
                            if row.get("status") == "generation_failed"
                        ),
                        "persistence_failed": 0,
                    },
                },
            },
        },
    }


def test_item_generation_failure_is_not_a_terminal_run_failure():
    failure = _stage_technical_failure(
        _summary(
            generation_records=[
                {"status": "accepted"},
                {"status": "generation_failed", "error": {"scope": "item"}},
            ]
        )
    )

    assert failure is None

def test_legacy_failed_generation_stage_does_not_promote_item_failure_to_run_failure():
    summary = _summary(
        generation_status="failed",
        generation_records=[{"status": "generation_failed", "error": {"scope": "item"}}],
    )

    assert _stage_technical_failure(summary) is None

def test_shared_generation_failure_is_a_terminal_run_failure():
    failure = _stage_technical_failure(
        _summary(
            generation_records=[
                {"status": "accepted"},
                {"status": "generation_failed", "error": {"scope": "shared", "code": "provider_store_unavailable"}},
            ]
        )
    )

    assert failure == {"failure_code": "provider_store_unavailable", "stage": "cv_generation"}


def test_partial_ranking_with_usable_rows_is_not_a_terminal_technical_failure():
    failure = _stage_technical_failure(_summary(ranking_status="partial"))

    assert failure is None


def test_partial_ranking_without_usable_rows_is_a_terminal_technical_failure():
    summary = _summary(ranking_status="partial")
    summary["stage_transition_artifacts"]["stages"]["ranking"]["output_counts"]["ranked_jobs"] = 0

    assert _stage_technical_failure(summary) == {
        "failure_code": "ranking_partial",
        "stage": "ranking",
    }

def test_partial_ranking_with_persistence_failure_is_terminal():
    summary = _summary(ranking_status="partial")
    summary["stage_transition_artifacts"]["stages"]["ranking"]["output_counts"]["persistence_failed"] = 1

    assert _stage_technical_failure(summary) == {
        "failure_code": "persistence_failed",
        "stage": "ranking",
    }



def test_partial_ranking_with_decision_failure_code_is_terminal():
    summary = _summary(ranking_status="partial")
    summary["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"] = {
        "failure_code": "persistence_failed",
    }

    assert _stage_technical_failure(summary) == {
        "failure_code": "persistence_failed",
        "stage": "ranking",
    }


def test_partial_ranking_with_mismatched_handoff_fails_closed():
    summary = _summary(ranking_status="partial")
    summary["stage_transition_artifacts"]["stages"]["ranking"]["selected_ranking_identities"] = [
        "job-1", "job-other"
    ]

    assert _stage_technical_failure(summary) == {
        "failure_code": "ranking_handoff_incomplete",
        "stage": "ranking",
    }

def test_partial_ranking_with_missing_handoff_fails_closed():
    summary = _summary(ranking_status="partial")
    summary["stage_transition_artifacts"]["stages"]["ranking"].pop("ranking_cv_handoff")

    assert _stage_technical_failure(summary) == {
        "failure_code": "ranking_handoff_incomplete",
        "stage": "ranking",
    }


def test_direct_partial_ranking_with_complete_handoff_is_resumable():
    summary = _summary(ranking_status="partial")

    assert _stage_technical_failure(summary) is None


def test_direct_ranking_failure_with_positive_counts_is_terminal():
    summary = _summary(ranking_status="failed")

    assert _stage_technical_failure(summary) == {
        "failure_code": "ranking_failed",
        "stage": "ranking",
    }


def test_complete_generation_with_review_required_is_not_a_technical_failure():
    assert _stage_technical_failure(
        _summary(
            generation_records=[{"status": "review_required"}],
        )
    ) is None


def test_worker_persists_item_failure_without_failing_run():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.run_mode = "run_all"
    mock_run.checkpoint_payload_json = '{"checkpoint_payload":{"resume_token":"preserve"}}'
    summary = _summary(
        ranking_status="partial",
        generation_records=[
            {"status": "accepted"},
            {"status": "generation_failed", "error": {"scope": "item", "code": "routing_invalid"}},
        ],
    )
    summary["cvs_generated"] = 1
    summary["stage_transition_artifacts"]["stages"]["cv_generation"]["output_counts"]["accepted"] = 1

    with patch("fitcv_cp.worker_job.run_pipeline", return_value=summary), \
        patch("fitcv_cp.worker_job._get_bq", return_value=client), \
        patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
        patch("fitcv_cp.worker_job.update_run_status") as update_status, \
        patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as commit_transition, \
        patch("fitcv_cp.worker_job.update_run_checkpoint") as update_checkpoint, \
        patch("fitcv_cp.worker_job.update_run_progress") as update_progress, \
        patch("fitcv_cp.worker_job.update_run_cv_generation_debug") as update_debug:
        execute_pipeline_run(
            run_id="run-terminalization",
            jobs_path="data/sample_jobs.json",
            config_path=".env.yaml",
        )

    assert commit_transition.call_args.kwargs["status"] == RunStatus.SUCCEEDED
    assert commit_transition.call_args.kwargs["checkpoint"]["checkpoint_status"] == "completed"
    update_status.assert_called_once()
    assert update_status.call_args.args[1] == RunStatus.RUNNING
    debug_payload = json.loads(update_debug.call_args.args[1])
    persisted_records = debug_payload.get("debug_records") or debug_payload.get("cv_generation_debug_records") or []
    assert any(record.get("status") == "generation_failed" for record in persisted_records)
    update_progress.assert_not_called()


def test_mixed_terminal_cv_outcomes_settle_run_and_keep_review_unresolved():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.run_mode = "run_all"
    mock_run.checkpoint_payload_json = None
    records = [
        {"status": "accepted", "job_url": "https://example.com/generated"},
        {"status": "pdf_failed", "job_url": "https://example.com/pdf-failed"},
        {
            "status": "review_required",
            "job_url": "https://example.com/review-required",
            "error": {"stage": "validation", "message": "review needed"},
        },
        {
            "status": "generation_failed",
            "job_url": "https://example.com/failed",
            "error": {"scope": "item", "code": "provider_error"},
        },
    ]
    summary = _summary(generation_records=records)
    summary["cvs_generated"] = 1
    summary["stage_transition_artifacts"]["stages"]["cv_generation"]["output_counts"].update(
        {"accepted": 1, "pdf_failed": 1, "review_required": 1, "generation_failed": 1}
    )

    with patch("fitcv_cp.worker_job.run_pipeline", return_value=summary), \
        patch("fitcv_cp.worker_job._get_bq", return_value=client), \
        patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
        patch("fitcv_cp.worker_job.update_run_status") as update_status, \
        patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as commit_transition, \
        patch("fitcv_cp.worker_job.update_run_checkpoint") as update_checkpoint, \
        patch("fitcv_cp.worker_job.update_run_cv_generation_debug") as update_debug:
        execute_pipeline_run(
            run_id="run-mixed-terminal-outcomes",
            jobs_path="data/sample_jobs.json",
            config_path=".env.yaml",
        )

    final_transition = commit_transition.call_args
    assert final_transition.kwargs["status"] == RunStatus.SUCCEEDED
    assert final_transition.kwargs["finished_at"] is not None
    assert final_transition.kwargs["checkpoint"]["checkpoint_status"] == "awaiting_review"
    debug_payload = json.loads(update_debug.call_args.args[1])
    persisted_records = debug_payload.get("debug_records") or []
    review_record = next(
        record
        for record in persisted_records
        if record.get("job_url") == "https://example.com/review-required"
    )
    assert review_record["status"] == "review_required"
    assert int(final_transition.kwargs["summary"]["review_required_remaining"]) == 1
    outcome_counts = final_transition.kwargs["summary"]["stage_transition_artifacts"]["stages"]["cv_generation"]["output_counts"]
    assert outcome_counts["accepted"] == 1
    assert outcome_counts["pdf_failed"] == 1
    assert outcome_counts["review_required"] == 1
    assert outcome_counts["generation_failed"] == 1
    assert final_transition.kwargs["summary"]["cv_generation_debug_records"] == records

def test_manual_checkpoint_continues_after_partial_ranking_with_usable_rows():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.run_mode = "manual_staged"
    mock_run.next_stage = "ranking"
    mock_run.last_completed_stage = "shortlist"
    mock_run.completed_stages = ["normalize", "enrich", "rule_filter", "shortlist"]
    mock_run.checkpoint_payload_json = '{"checkpoint_payload":{"resume_token":"preserve"}}'
    summary = _summary(ranking_status="partial")
    summary.update(
        {
            "paused_after_stage": "ranking",
            "next_stage": "cv_generation",
            "last_completed_stage": "ranking",
            "completed_stages": [
                "normalize",
                "enrich",
                "rule_filter",
                "shortlist",
                "ranking",
            ],
        }
    )

    with patch("fitcv_cp.worker_job.run_pipeline", return_value=summary), \
        patch("fitcv_cp.worker_job._get_bq", return_value=client), \
        patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
        patch("fitcv_cp.worker_job.update_run_status") as update_status, \
        patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as commit_transition, \
        patch("fitcv_cp.worker_job.update_run_checkpoint") as update_checkpoint:
        execute_pipeline_run(
            run_id="run-manual-partial-ranking",
            jobs_path="data/sample_jobs.json",
            config_path=".env.yaml",
        )

    transition = commit_transition.call_args.kwargs
    assert transition["status"] == RunStatus.AWAITING_CONTINUE
    checkpoint = transition["checkpoint"]
    assert checkpoint["checkpoint_status"] == "awaiting_continue"
    assert checkpoint["next_stage"] == "cv_generation"
    assert checkpoint["last_completed_stage"] == "ranking"


def test_manual_checkpoint_required_persistence_failure_is_terminal():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.run_mode = "manual_staged"
    mock_run.next_stage = "ranking"
    mock_run.last_completed_stage = "shortlist"
    mock_run.completed_stages = ["normalize", "enrich", "rule_filter", "shortlist"]
    mock_run.checkpoint_payload_json = None
    summary = _summary(ranking_status="partial")
    summary.update(
        {
            "paused_after_stage": "ranking",
            "next_stage": "cv_analysis",
            "last_completed_stage": "ranking",
            "completed_stages": [
                "normalize",
                "enrich",
                "rule_filter",
                "shortlist",
                "ranking",
            ],
        }
    )

    with patch("fitcv_cp.worker_job.run_pipeline", return_value=summary), \
        patch("fitcv_cp.worker_job._get_bq", return_value=client), \
        patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
        patch("fitcv_cp.worker_job.update_run_status") as update_status, \
        patch(
            "fitcv_cp.worker_job.commit_run_lifecycle_transition",
            side_effect=[RuntimeError("stage artifact store unavailable"), {}],
        ) as commit_transition, \
        patch("fitcv_cp.worker_job.update_run_checkpoint") as update_checkpoint, \
        patch("fitcv_cp.worker_job.update_run_stage_transition_artifacts"):
        execute_pipeline_run(
            run_id="run-checkpoint-persistence-failure",
            jobs_path="data/sample_jobs.json",
            config_path=".env.yaml",
        )

    failed_transition = commit_transition.call_args.kwargs
    assert failed_transition["status"] == RunStatus.FAILED
    assert failed_transition["error_stage"] == "ranking"
    assert failed_transition["error_message"] == "checkpoint_persistence_failed"
    assert failed_transition["checkpoint"]["checkpoint_status"] == "failed"


def test_worker_preserves_success_for_complete_valid_zero_work():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.run_mode = "run_all"
    mock_run.checkpoint_payload_json = None
    summary = _summary(generation_records=[])
    summary["ranked"] = 0
    summary["stage_transition_artifacts"]["stages"]["ranking"]["output_counts"] = {"ranked_jobs": 0}
    summary["stage_transition_artifacts"]["stages"]["cv_generation"]["output_counts"] = {
        "accepted": 0,
        "review_required": 0,
        "validation_failed": 0,
        "generation_failed": 0,
        "persistence_failed": 0,
    }

    with patch("fitcv_cp.worker_job.run_pipeline", return_value=summary), \
        patch("fitcv_cp.worker_job._get_bq", return_value=client), \
        patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
        patch("fitcv_cp.worker_job.update_run_status"), \
        patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as commit_transition:
        execute_pipeline_run(
            run_id="run-zero-work",
            jobs_path="data/sample_jobs.json",
            config_path=".env.yaml",
        )

    assert commit_transition.call_args.kwargs["status"] == RunStatus.SUCCEEDED
