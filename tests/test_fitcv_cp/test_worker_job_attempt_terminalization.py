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
from unittest.mock import MagicMock, patch

import pytest

from fitcv_cp.backend_runtime import set_backend_runtime
from fitcv_cp.models import PipelineRun, RunEvent, RunStatus
from fitcv_cp.worker_job import execute_pipeline_run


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

        def release(self, status, **_kwargs):
            timeline.append(f"release:{status}")
            return {"released": True, "ownership_lost": False}

    def append(event: RunEvent, **_kwargs):
        if event.stage == "run_attempt":
            timeline.append("attempt-event")
        return {"persistence_status": "persisted"}

    def commit(_run_id, **kwargs):
        timeline.append(f"run:{kwargs['status']}")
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
        patch("fitcv_cp.worker_job.update_run_results_export"),
        patch("fitcv_cp.worker_job.update_run_cv_generation_debug"),
        patch("fitcv_cp.worker_job.update_run_settings_used"),
        patch("fitcv_cp.worker_job.update_run_effective_settings"),
    ):
        execute_pipeline_run("r-owner-success", "jobs.json", "config.yaml", attempt_id="a-success", queue_job_id="q-success")

    assert "attempt-event" in timeline
    assert f"run:{RunStatus.SUCCEEDED}" in timeline
    assert timeline.index("attempt-event") < timeline.index(f"run:{RunStatus.SUCCEEDED}")
    assert "release:succeeded" in timeline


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
