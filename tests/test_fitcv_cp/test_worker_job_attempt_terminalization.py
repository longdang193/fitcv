"""@meta
type: test
scope: unit
domain: run_orchestration
covers:
  - fitcv_cp.worker_job attempt terminal event ordering invariants
excludes:
  - live pipeline execution
  - live persistence backends
tags:
  - fast
  - ci-safe
"""

import datetime
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from fitcv_cp.backend_runtime import set_backend_runtime
from fitcv_cp.models import PipelineRun, RunEvent, RunStatus
from fitcv.pipeline import PipelineCancelled
from fitcv_cp.worker_job import (
    _AttemptLeaseController,
    _publish_deferred_reuse_entries_after_commit,
    _persist_shared_progress_snapshot,
    execute_pipeline_run,
)


def test_attempt_release_can_retry_after_transient_store_failure(tmp_path) -> None:
    database_path = tmp_path / "control-plane.sqlite3"
    database_path.touch()
    controller = _AttemptLeaseController(
        run_id="run-release-retry",
        attempt_id="attempt-release-retry",
        owner_token="owner-release-retry",
        worker_id="worker",
        worker_pid=1,
        queue_job_id="queue-release-retry",
        lease_seconds=60,
        database_path=database_path,
    )
    controller._claimed_in_sqlite = True

    with patch(
        "fitcv_cp.worker_job.release_run_attempt",
        side_effect=[sqlite3.OperationalError("database is locked"), {"released": True, "ownership_lost": False}],
    ) as release_attempt:
        first = controller.release(RunStatus.SUCCEEDED.value)
        second = controller.release(RunStatus.SUCCEEDED.value)

    assert first["released"] is False
    assert second["released"] is True
    assert release_attempt.call_count == 2


def test_degraded_progress_commit_prevents_dependent_snapshot_persistence() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="run-degraded-progress",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path="config.yaml",
        created_at=now,
    )
    with (
        patch("fitcv_cp.worker_job.get_run", return_value=run),
        patch(
            "fitcv_cp.worker_job.commit_run_lifecycle_transition",
            return_value={"persistence_status": "degraded", "degradation_reason": "run_revision_conflict"},
        ),
        patch("fitcv_cp.worker_job._build_stage_transition_artifacts_payload", return_value="{}"),
        patch("fitcv_cp.worker_job._summary_has_reached_stage", return_value=True),
        patch("fitcv_cp.worker_job._persist_mapping_suggestions_snapshot") as mapping_snapshot,
        patch("fitcv_cp.worker_job._persist_synonym_proposals_snapshot") as synonym_snapshot,
    ):
        with pytest.raises(RuntimeError, match="progress_snapshot_persistence_failed:run_revision_conflict"):
            _persist_shared_progress_snapshot(
                run_id=run.run_id,
                run_record=run,
                summary={"mapping_suggestions": [{"field": "skills"}]},
                snapshot_at=now,
                client=None,
                run_status=RunStatus.RUNNING,
            )

    mapping_snapshot.assert_not_called()
    synonym_snapshot.assert_not_called()


def test_unchanged_mapping_and_synonym_inputs_are_persisted_once_per_fingerprint() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="run-derived-snapshot-fingerprint",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path="config.yaml",
        created_at=now,
    )
    summary = {"mapping_suggestions": [{"field": "skills", "value": "Python"}]}
    persisted: dict[str, str] = {}
    with (
        patch("fitcv_cp.worker_job.get_run", return_value=run),
        patch(
            "fitcv_cp.worker_job.commit_run_lifecycle_transition",
            return_value={"persistence_status": "persisted"},
        ),
        patch("fitcv_cp.worker_job._build_stage_transition_artifacts_payload", return_value="{}"),
        patch("fitcv_cp.worker_job._summary_has_reached_stage", return_value=True),
        patch("fitcv_cp.worker_job._synonym_propose_enabled_from_run_record", return_value=True),
        patch("fitcv_cp.worker_job._persist_mapping_suggestions_snapshot") as mapping_snapshot,
        patch("fitcv_cp.worker_job._persist_synonym_proposals_snapshot", return_value="persisted") as synonym_snapshot,
    ):
        for _ in range(2):
            _persist_shared_progress_snapshot(
                run_id=run.run_id,
                run_record=run,
                summary=summary,
                snapshot_at=now,
                client=None,
                run_status=RunStatus.RUNNING,
                persisted_snapshot_fingerprints=persisted,
            )
        summary["mapping_suggestions"] = [{"field": "skills", "value": "Python, SQL"}]
        _persist_shared_progress_snapshot(
            run_id=run.run_id,
            run_record=run,
            summary=summary,
            snapshot_at=now,
            client=None,
            run_status=RunStatus.RUNNING,
            persisted_snapshot_fingerprints=persisted,
        )

    assert mapping_snapshot.call_count == 2
    assert synonym_snapshot.call_count == 2


@pytest.mark.parametrize(
    ("expected_status", "expected_scope", "committed_status", "checkpoint_status"),
    [
        (RunStatus.SUCCEEDED, "succeeded", RunStatus.SUCCEEDED, None),
        (RunStatus.AWAITING_CONTINUE, "checkpointed", RunStatus.AWAITING_CONTINUE, "awaiting_continue"),
    ],
)
def test_deferred_reuse_publication_reports_only_durably_eligible_outcomes(
    expected_status: RunStatus,
    expected_scope: str,
    committed_status: RunStatus,
    checkpoint_status: str | None,
) -> None:
    from types import SimpleNamespace

    entries = [{"scope": expected_scope, "stage_id": "ranking"}]
    committed_run = SimpleNamespace(status=committed_status, checkpoint_status=checkpoint_status)
    with (
        patch("fitcv_cp.worker_job.get_run", return_value=committed_run),
        patch("fitcv_cp.worker_job.store_reusable_stage_results", return_value=1) as store_entries,
    ):
        status = _publish_deferred_reuse_entries_after_commit(
            run_id="run-reuse-eligible",
            entries=entries,
            commit_result={"persistence_status": "persisted"},
            expected_status=expected_status,
            expected_scope=expected_scope,
            client=None,
            lease_controller=None,
        )

    assert status == "published"
    store_entries.assert_called_once_with(entries)


def test_deferred_reuse_publication_rejects_uncommitted_and_failed_outcomes() -> None:
    from types import SimpleNamespace

    entries = [{"scope": "succeeded", "stage_id": "ranking"}]
    with (
        patch(
            "fitcv_cp.worker_job.get_run",
            side_effect=[
                SimpleNamespace(status=RunStatus.RUNNING),
                SimpleNamespace(status=RunStatus.FAILED),
                SimpleNamespace(status=RunStatus.CANCELLED),
            ],
        ),
        patch("fitcv_cp.worker_job.store_reusable_stage_results") as store_entries,
    ):
        uncommitted = _publish_deferred_reuse_entries_after_commit(
            run_id="run-reuse-uncommitted",
            entries=entries,
            commit_result={"persistence_status": "degraded"},
            expected_status=RunStatus.SUCCEEDED,
            expected_scope="succeeded",
            client=None,
            lease_controller=None,
        )
        failed = _publish_deferred_reuse_entries_after_commit(
            run_id="run-reuse-failed",
            entries=entries,
            commit_result={"persistence_status": "persisted"},
            expected_status=RunStatus.SUCCEEDED,
            expected_scope="succeeded",
            client=None,
            lease_controller=None,
        )
        cancelled = _publish_deferred_reuse_entries_after_commit(
            run_id="run-reuse-cancelled",
            entries=entries,
            commit_result={"persistence_status": "persisted"},
            expected_status=RunStatus.SUCCEEDED,
            expected_scope="succeeded",
            client=None,
            lease_controller=None,
        )

    assert uncommitted == "ineligible"
    assert failed == "ineligible"
    assert cancelled == "ineligible"
    store_entries.assert_not_called()


def test_deferred_reuse_publication_reports_store_failure_without_raising() -> None:
    from types import SimpleNamespace

    with (
        patch(
            "fitcv_cp.worker_job.get_run",
            return_value=SimpleNamespace(status=RunStatus.SUCCEEDED),
        ),
        patch("fitcv_cp.worker_job.store_reusable_stage_results", side_effect=RuntimeError("store unavailable")),
    ):
        status = _publish_deferred_reuse_entries_after_commit(
            run_id="run-reuse-store-failure",
            entries=[{"scope": "succeeded", "stage_id": "ranking"}],
            commit_result={"persistence_status": "persisted"},
            expected_status=RunStatus.SUCCEEDED,
            expected_scope="succeeded",
            client=None,
            lease_controller=None,
        )

    assert status == "failed"


@pytest.fixture(autouse=True)
def _reset_backend_runtime() -> None:
    set_backend_runtime(None)
    yield
    set_backend_runtime(None)


def test_worker_appends_success_attempt_event_before_marking_run_succeeded() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="r1",
        status=RunStatus.QUEUED,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now,
    )

    timeline: list[tuple[object, ...]] = []

    def _update_run_status(*args, **kwargs):
        _ = kwargs
        status = args[1] if len(args) > 1 else None
        timeline.append(("update", status))
        return {"persistence_status": "persisted", "degradation_reason": "none"}

    def _append_event(event: RunEvent, *args, **kwargs):
        _ = (args, kwargs)
        timeline.append(("append", getattr(event, "stage", None), getattr(event, "message", None)))
        return {"persistence_status": "persisted", "degradation_reason": "none"}

    def _commit_transition(run_id, **kwargs):
        timeline.append(("commit", run_id, kwargs.get("status")))
        return {"persistence_status": "persisted", "degradation_reason": "none"}

    with patch("fitcv_cp.worker_job._get_bq", return_value=MagicMock()):
        with patch("fitcv_cp.worker_job.startup_control_plane_database"):
            with patch("fitcv_cp.worker_job.ensure_control_plane_database"):
                with patch("fitcv_cp.worker_job.get_run", return_value=run):
                    with patch("fitcv_cp.worker_job.run_pipeline", return_value={"summary": {}}):
                        with patch("fitcv_cp.worker_job.append_event", side_effect=_append_event):
                            with patch("fitcv_cp.worker_job.update_run_status", side_effect=_update_run_status):
                                with patch("fitcv_cp.worker_job.commit_run_lifecycle_transition", side_effect=_commit_transition):
                                    with patch("fitcv_cp.worker_job.list_run_job_ids_for_run", return_value=[]):
                                        execute_pipeline_run(
                                            run_id="r1",
                                            jobs_path="data/jobs.json",
                                            config_path=".env.yaml",
                                            attempt_id="a1",
                                            queue_job_id="job-1",
                                        )

    attempt_finished_idx = next(
        (
            idx
            for idx, item in enumerate(timeline)
            if item == ("append", "run_attempt", "Run attempt finished")
        ),
        None,
    )
    run_succeeded_idx = next(
        (
            idx
            for idx, item in enumerate(timeline)
            if item == ("commit", "r1", RunStatus.SUCCEEDED)
        ),
        None,
    )

    assert attempt_finished_idx is not None
    assert run_succeeded_idx is not None
    assert attempt_finished_idx < run_succeeded_idx


def test_current_owner_can_persist_success_terminal_transition() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="r-owner-success",
        status=RunStatus.QUEUED,
        triggered_by="admin",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path="config.yaml",
        created_at=now,
    )
    setattr(run, "row_revision", 7)
    timeline: list[str] = []

    class _Owner:
        _claimed_in_sqlite = True

        def claim(self, **_kwargs):
            return {"claimed": True}

        def start_heartbeat(self):
            pass

        def stop_heartbeat(self):
            pass

        def verify_ownership(self):
            return True

        def renew(self, **_kwargs):
            return True

        def assert_owned(self):
            return None

        def lifecycle_fence_kwargs(self):
            return {
                "expected_attempt_id": "a-success",
                "expected_owner_token": "a-success:test-owner",
            }

        def release(self, status, **_kwargs):
            timeline.append(f"release:{status}")
            return {"released": True, "ownership_lost": False}

    def append(event: RunEvent, **_kwargs):
        if event.stage == "run_attempt":
            timeline.append("attempt-event")
        return {"persistence_status": "persisted"}

    def commit(_run_id, **kwargs):
        timeline.append(f"run:{kwargs['status']}")
        assert kwargs["expected_row_revision"] == 7
        assert kwargs["expected_attempt_id"] == "a-success"
        assert kwargs["expected_owner_token"].startswith("a-success:")
        assert {
            "effective_settings_json",
            "results_export_json",
            "cv_generation_debug_json",
            "settings_used_json",
            "stage_transition_artifacts_json",
        } <= set(kwargs["compatibility_fields"])
        return {"persistence_status": "persisted"}

    with (
        patch("fitcv_cp.worker_job._get_bq", return_value=MagicMock()),
        patch("fitcv_cp.worker_job.resolve_backend_runtime", return_value=MagicMock(backend_type="bigquery", project="p", dataset="d", sqlite_path=None)),
        patch("fitcv_cp.worker_job.set_backend_runtime"),
        patch("fitcv_cp.worker_job.resolve_candidate_profile_path", return_value="profile.yaml"),
        patch("fitcv_cp.worker_job.list_run_job_ids_for_run", return_value=[]),
        patch("fitcv_cp.worker_job.update_run_status", return_value={"persistence_status": "persisted"}),
        patch("fitcv_cp.worker_job.get_run", return_value=run),
        patch("fitcv_cp.worker_job._AttemptLeaseController", return_value=_Owner()),
        patch("fitcv_cp.worker_job.run_pipeline", return_value={"summary": {}}),
        patch("fitcv_cp.worker_job.append_event", side_effect=append),
        patch("fitcv_cp.worker_job.commit_run_lifecycle_transition", side_effect=commit),
        patch("fitcv_cp.worker_job.update_run_results_export") as update_export,
        patch("fitcv_cp.worker_job.update_run_cv_generation_debug") as update_debug,
        patch("fitcv_cp.worker_job.update_run_settings_used") as update_settings,
        patch("fitcv_cp.worker_job.update_run_effective_settings") as update_effective,
    ):
        execute_pipeline_run("r-owner-success", "jobs.json", "config.yaml", attempt_id="a-success", queue_job_id="q-success")

    assert "attempt-event" in timeline
    assert f"run:{RunStatus.SUCCEEDED}" in timeline
    assert timeline.index("attempt-event") < timeline.index(f"run:{RunStatus.SUCCEEDED}")
    assert "release:succeeded" in timeline
    update_export.assert_not_called()
    update_debug.assert_not_called()
    update_settings.assert_not_called()
    update_effective.assert_not_called()


def test_terminal_revision_conflict_resolves_concurrent_cancel() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    running = PipelineRun(
        run_id="run-terminal-cancel-race",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path="config.yaml",
        created_at=now,
    )
    setattr(running, "row_revision", 10)
    cancelling = PipelineRun(
        run_id=running.run_id,
        status=RunStatus.CANCELLING,
        triggered_by="admin",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path="config.yaml",
        created_at=now,
        cancel_requested_at=now,
    )
    setattr(cancelling, "row_revision", 11)
    released: list[str] = []
    commits: list[dict[str, object]] = []

    class _Owner:
        _claimed_in_sqlite = True

        def claim(self, **_kwargs):
            return {"claimed": True}

        def start_heartbeat(self):
            pass

        def stop_heartbeat(self):
            pass

        def verify_ownership(self):
            return True

        def renew(self, **_kwargs):
            return True

        def assert_owned(self):
            return None

        def lifecycle_fence_kwargs(self):
            return {
                "expected_attempt_id": "attempt-cancel-race",
                "expected_owner_token": "attempt-cancel-race:test-owner",
            }

        def release(self, status, **_kwargs):
            released.append(str(status))
            return {"released": True, "ownership_lost": False}

    def commit(_run_id, **kwargs):
        commits.append(kwargs)
        if len(commits) == 1:
            return {"persistence_status": "degraded", "degradation_reason": "run_revision_conflict"}
        return {"persistence_status": "persisted", "degradation_reason": "none"}

    with (
        patch("fitcv_cp.worker_job._get_bq", return_value=MagicMock()),
        patch("fitcv_cp.worker_job.resolve_backend_runtime", return_value=MagicMock(
            backend_type="bigquery", project="p", dataset="d", sqlite_path=None
        )),
        patch("fitcv_cp.worker_job.set_backend_runtime"),
        patch("fitcv_cp.worker_job.resolve_candidate_profile_path", return_value="profile.yaml"),
        patch("fitcv_cp.worker_job.list_run_job_ids_for_run", return_value=[]),
        patch("fitcv_cp.worker_job.update_run_status", return_value={"persistence_status": "persisted"}),
        patch("fitcv_cp.worker_job.get_run", side_effect=[running, running, running, cancelling, cancelling]),
        patch("fitcv_cp.worker_job._AttemptLeaseController", return_value=_Owner()),
        patch("fitcv_cp.worker_job.run_pipeline", return_value={"summary": {}}),
        patch("fitcv_cp.worker_job.append_event", return_value={"persistence_status": "persisted"}),
        patch("fitcv_cp.worker_job.commit_run_lifecycle_transition", side_effect=commit),
        patch("fitcv_cp.worker_job.persist_terminal_run_artifact_mirror"),
    ):
        execute_pipeline_run(
            running.run_id,
            "jobs.json",
            "config.yaml",
            attempt_id="attempt-cancel-race",
            queue_job_id="queue-cancel-race",
        )

    assert [transition["status"] for transition in commits] == [RunStatus.SUCCEEDED, RunStatus.CANCELLED]
    assert commits[0]["expected_row_revision"] == 10
    assert commits[1]["expected_row_revision"] == 11
    assert released == [RunStatus.CANCELLED.value]


def test_failed_cancel_persistence_does_not_release_attempt_owner() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    running = PipelineRun(
        run_id="run-cancel-persist-failure",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path="config.yaml",
        created_at=now,
    )
    released: list[str] = []

    class _Owner:
        _claimed_in_sqlite = True

        def claim(self, **_kwargs):
            return {"claimed": True}

        def start_heartbeat(self):
            pass

        def stop_heartbeat(self):
            pass

        def verify_ownership(self):
            return True

        def renew(self, **_kwargs):
            return True

        def assert_owned(self):
            return None

        def lifecycle_fence_kwargs(self):
            return {
                "expected_attempt_id": "attempt-cancel-persist-failure",
                "expected_owner_token": "attempt-cancel-persist-failure:test-owner",
            }

        def release(self, status, **_kwargs):
            released.append(str(status))
            return {"released": True, "ownership_lost": False}

    with (
        patch("fitcv_cp.worker_job._get_bq", return_value=MagicMock()),
        patch("fitcv_cp.worker_job.resolve_backend_runtime", return_value=MagicMock(
            backend_type="bigquery", project="p", dataset="d", sqlite_path=None
        )),
        patch("fitcv_cp.worker_job.set_backend_runtime"),
        patch("fitcv_cp.worker_job.resolve_candidate_profile_path", return_value="profile.yaml"),
        patch("fitcv_cp.worker_job.list_run_job_ids_for_run", return_value=[]),
        patch("fitcv_cp.worker_job.update_run_status", return_value={"persistence_status": "persisted"}),
        patch("fitcv_cp.worker_job.get_run", side_effect=[running, running, running, running]),
        patch("fitcv_cp.worker_job._AttemptLeaseController", return_value=_Owner()) as controller_mock,
        patch("fitcv_cp.worker_job.run_pipeline", side_effect=PipelineCancelled("cancelled")) as pipeline_mock,
        patch("fitcv_cp.worker_job.append_event", return_value={"persistence_status": "persisted"}),
        patch("fitcv_cp.worker_job.commit_run_lifecycle_transition", return_value={
            "persistence_status": "degraded", "degradation_reason": "database_busy"
        }) as commit_transition,
        patch("fitcv_cp.worker_job.persist_terminal_run_artifact_mirror"),
    ):
        execute_pipeline_run(
            running.run_id,
            "jobs.json",
            "config.yaml",
            attempt_id="attempt-cancel-persist-failure",
            queue_job_id="queue-cancel-persist-failure",
        )

    assert controller_mock.called
    assert pipeline_mock.called
    assert commit_transition.called
    assert released == []


def test_owned_worker_persists_failure_intent_without_releasing_owner() -> None:
    run = PipelineRun(
        run_id="r-owned-failure",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path="config.yaml",
        created_at=datetime.datetime.now(datetime.timezone.utc),
    )
    events: list[RunEvent] = []

    class _Owner:
        _claimed_in_sqlite = True
        ownership_lost_reason = None

        def claim(self, **_kwargs):
            return {"claimed": True}

        def start_heartbeat(self):
            pass

        def stop_heartbeat(self):
            pass

        def verify_ownership(self):
            return True

        def renew(self, **_kwargs):
            return True

        def assert_owned(self):
            return None

        def release(self, *_args, **_kwargs):
            raise AssertionError("failure intent must keep the owner lease")

    def _append(event: RunEvent, **_kwargs):
        events.append(event)
        return {"persistence_status": "persisted"}

    with (
        patch("fitcv_cp.worker_job._get_bq", return_value=MagicMock()),
        patch("fitcv_cp.worker_job.resolve_backend_runtime", return_value=MagicMock(backend_type="bigquery", project="p", dataset="d", sqlite_path=None)),
        patch("fitcv_cp.worker_job.set_backend_runtime"),
        patch("fitcv_cp.worker_job.resolve_candidate_profile_path", return_value="profile.yaml"),
        patch("fitcv_cp.worker_job.startup_control_plane_database"),
        patch("fitcv_cp.worker_job.ensure_control_plane_database"),
        patch("fitcv_cp.worker_job.get_run", return_value=run),
        patch("fitcv_cp.worker_job._AttemptLeaseController", return_value=_Owner()),
        patch("fitcv_cp.worker_job.run_pipeline", side_effect=RuntimeError("boom")),
        patch("fitcv_cp.worker_job.record_run_attempt_failure_intent", return_value={"recorded": True}),
        patch("fitcv_cp.worker_job.append_event", side_effect=_append),
        patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as commit,
    ):
        execute_pipeline_run("r-owned-failure", "jobs.json", "config.yaml", attempt_id="a1", queue_job_id="q1")

    intent = next(event for event in events if event.stage == "run_attempt_failure_intent")
    payload = __import__("json").loads(intent.payload_json)
    assert payload["attempt_id"] == "a1"
    assert payload["owner_token"].startswith("a1:")
    commit.assert_not_called()


def test_owned_worker_does_not_terminalize_when_failure_intent_persistence_fails() -> None:
    class _Owner:
        _claimed_in_sqlite = True
        ownership_lost_reason = None

        def claim(self, **_kwargs):
            return {"claimed": True}

        def start_heartbeat(self):
            pass

        def stop_heartbeat(self):
            pass

        def verify_ownership(self):
            return True

        def renew(self, **_kwargs):
            return True

        def assert_owned(self):
            return None

        def release(self, *_args, **_kwargs):
            raise AssertionError("unpersisted intent must keep the owner lease")

    with (
        patch("fitcv_cp.worker_job._get_bq", return_value=MagicMock()),
        patch("fitcv_cp.worker_job.resolve_backend_runtime", return_value=MagicMock(backend_type="bigquery", project="p", dataset="d", sqlite_path=None)),
        patch("fitcv_cp.worker_job.set_backend_runtime"),
        patch("fitcv_cp.worker_job.resolve_candidate_profile_path", return_value="profile.yaml"),
        patch("fitcv_cp.worker_job.startup_control_plane_database"),
        patch("fitcv_cp.worker_job.ensure_control_plane_database"),
        patch("fitcv_cp.worker_job.get_run", return_value=MagicMock(cancel_requested_at=None)),
        patch("fitcv_cp.worker_job._AttemptLeaseController", return_value=_Owner()),
        patch("fitcv_cp.worker_job.run_pipeline", side_effect=RuntimeError("boom")),
        patch("fitcv_cp.worker_job.record_run_attempt_failure_intent", return_value={"recorded": False, "reason": "db_error"}),
        patch("fitcv_cp.worker_job.append_event", return_value={"persistence_status": "degraded"}),
        patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as commit,
    ):
        execute_pipeline_run("r-unpersisted-intent", "jobs.json", "config.yaml", attempt_id="a2", queue_job_id="q2")

    commit.assert_not_called()


def test_stale_worker_owner_cannot_persist_failure_intent() -> None:
    class _StaleOwner:
        _claimed_in_sqlite = True
        ownership_lost_reason = "owner_token_mismatch"

        def claim(self, **_kwargs):
            return {"claimed": True}

        def start_heartbeat(self):
            pass

        def stop_heartbeat(self):
            pass

        def verify_ownership(self):
            return False

        def renew(self, **_kwargs):
            return False

        def assert_owned(self):
            raise RuntimeError("stale")

    with (
        patch("fitcv_cp.worker_job._get_bq", return_value=MagicMock()),
        patch("fitcv_cp.worker_job.resolve_backend_runtime", return_value=MagicMock(backend_type="bigquery", project="p", dataset="d", sqlite_path=None)),
        patch("fitcv_cp.worker_job.set_backend_runtime"),
        patch("fitcv_cp.worker_job.resolve_candidate_profile_path", return_value="profile.yaml"),
        patch("fitcv_cp.worker_job.get_run", return_value=MagicMock(cancel_requested_at=None)),
        patch("fitcv_cp.worker_job._AttemptLeaseController", return_value=_StaleOwner()),
        patch("fitcv_cp.worker_job.run_pipeline", side_effect=RuntimeError("boom")),
        patch("fitcv_cp.worker_job.append_event") as append_event,
        patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as commit,
    ):
        execute_pipeline_run("r-stale", "jobs.json", "config.yaml", attempt_id="a3", queue_job_id="q3")

    assert not any(
        call.args and getattr(call.args[0], "stage", None) == "run_attempt_failure_intent"
        for call in append_event.call_args_list
    )
    commit.assert_not_called()


def test_owner_change_at_failure_intent_write_emits_no_intent_event() -> None:
    timeline: list[str] = []

    class _Owner:
        _claimed_in_sqlite = True
        ownership_lost_reason = None

        def claim(self, **_kwargs):
            return {"claimed": True}

        def start_heartbeat(self):
            pass

        def stop_heartbeat(self):
            pass

        def verify_ownership(self):
            timeline.append("precheck-owned")
            return True

        def renew(self, **_kwargs):
            return True

        def assert_owned(self):
            return None

    def reject_after_owner_changes(**_kwargs):
        timeline.append("owner-changed-atomic-write-rejected")
        return {"recorded": False, "reason": "ownership_mismatch"}

    with (
        patch("fitcv_cp.worker_job._get_bq", return_value=MagicMock()),
        patch("fitcv_cp.worker_job.resolve_backend_runtime", return_value=MagicMock(backend_type="bigquery", project="p", dataset="d", sqlite_path=None)),
        patch("fitcv_cp.worker_job.set_backend_runtime"),
        patch("fitcv_cp.worker_job.resolve_candidate_profile_path", return_value="profile.yaml"),
        patch("fitcv_cp.worker_job.get_run", return_value=MagicMock(cancel_requested_at=None)),
        patch("fitcv_cp.worker_job._AttemptLeaseController", return_value=_Owner()),
        patch("fitcv_cp.worker_job.run_pipeline", side_effect=RuntimeError("boom")),
        patch("fitcv_cp.worker_job.record_run_attempt_failure_intent", side_effect=reject_after_owner_changes),
        patch("fitcv_cp.worker_job.append_event") as append_event,
        patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as commit,
    ):
        execute_pipeline_run("r-owner-race", "jobs.json", "config.yaml", attempt_id="a-race", queue_job_id="q-race")

    assert timeline.index("precheck-owned") < timeline.index("owner-changed-atomic-write-rejected")
    assert not any(
        call.args and getattr(call.args[0], "stage", None) == "run_attempt_failure_intent"
        for call in append_event.call_args_list
    )
    commit.assert_not_called()


def test_release_attempt_with_retry_recovers_from_transient_failure() -> None:
    from fitcv_cp.worker_job import _release_attempt_with_retry

    controller = MagicMock()
    controller.release.side_effect = [
        {"released": False, "ownership_lost": False},
        {"released": True, "ownership_lost": False},
    ]

    with patch("fitcv_cp.worker_job.time.sleep"):
        result = _release_attempt_with_retry(controller, "paused")

    assert result == {"released": True, "ownership_lost": False}
    assert controller.release.call_count == 2
