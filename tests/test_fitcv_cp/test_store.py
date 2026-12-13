import datetime

import pytest

from fitcv_cp import sqlite_store
from fitcv_cp.models import PipelineRun, RunStatus
from fitcv_cp.models import RunEvent
from fitcv_cp.store import ControlPlaneStore


def _run() -> PipelineRun:
    return PipelineRun(
        run_id="rid-1",
        status=RunStatus.QUEUED,
        triggered_by="tester",
        trigger_source="web",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=datetime.datetime.now(datetime.timezone.utc),
    )


def test_control_plane_store_uses_injected_insert_fn() -> None:
    captured: dict[str, object] = {}

    def _insert(run):
        captured["run"] = run

    store = ControlPlaneStore(insert_run_fn=_insert)
    store.insert_run(_run())
    assert isinstance(captured["run"], PipelineRun)


@pytest.mark.parametrize(
    ("method_name", "field_name", "args", "kwargs", "expected"),
    [
        ("query_tracked_companies", "query_tracked_companies_fn", (), {"page": 1}, {"data": []}),
        ("create_tracked_company", "create_tracked_company_fn", (), {"company_name": "Acme"}, {"company_id": "company-1"}),
        ("create_scan", "create_scan_fn", (), {"request": {"company_ids": ["company-1"]}}, {"scan_id": "scan-1"}),
        ("query_scans", "query_scans_fn", (), {"page": 1}, {"data": []}),
        ("get_scan_detail", "get_scan_detail_fn", ("scan-1",), {}, {"scan_id": "scan-1"}),
        ("request_scan_cancel", "request_scan_cancel_fn", ("scan-1",), {"expected_revision": 1}, {"scan_id": "scan-1"}),
        ("commit_scan_output", "commit_scan_output_fn", ("scan-1",), {"output_json": "[]"}, {"scan_id": "scan-1"}),
        ("get_scan_output", "get_scan_output_fn", ("scan-1",), {}, {"output_json": "[]"}),
        ("query_scan_jobs", "query_scan_jobs_fn", ("scan-1",), {"page": 1}, {"data": []}),
        ("transition_scan_lifecycle", "transition_scan_lifecycle_fn", ([{"scan_id": "scan-1"}],), {"target": "archived"}, {"data": []}),
        ("preview_delete_archived_scans", "preview_delete_archived_scans_fn", (["scan-1"],), {}, {"eligible_scan_ids": ["scan-1"]}),
        ("delete_archived_scans", "delete_archived_scans_fn", (["scan-1"],), {"preview_revision": "rev"}, {"deleted_count": 1}),
    ],
)
def test_control_plane_store_dispatches_scan_overrides(
    method_name: str,
    field_name: str,
    args: tuple[object, ...],
    kwargs: dict[str, object],
    expected: dict[str, object],
) -> None:
    captured: dict[str, object] = {}

    def override(*call_args: object, **call_kwargs: object) -> dict[str, object]:
        captured["args"] = call_args
        captured["kwargs"] = call_kwargs
        return expected

    store = ControlPlaneStore(**{field_name: override})

    assert getattr(store, method_name)(*args, **kwargs) == expected
    assert captured == {"args": args, "kwargs": kwargs}


def test_control_plane_store_scan_default_uses_sqlite_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sqlite_store, "query_scans", lambda **kwargs: {"items": [], **kwargs})

    assert ControlPlaneStore().query_scans(page=1) == {"items": [], "page": 1}


def test_control_plane_store_uses_injected_provider_registry_fn() -> None:
    store = ControlPlaneStore(
        list_custom_api_providers_fn=lambda: [{"provider_id": "provider-1"}]
    )

    assert store.list_custom_api_providers() == [{"provider_id": "provider-1"}]


def test_control_plane_store_uses_injected_binding_fn() -> None:
    captured: dict[str, object] = {}

    def _binding(run_id, *, queue_job_id, orchestration_backend, orchestration_run_id):
        captured["run_id"] = run_id
        captured["queue_job_id"] = queue_job_id
        captured["backend"] = orchestration_backend
        captured["backend_run_id"] = orchestration_run_id
        return {"persistence_status": "persisted", "degradation_reason": "none"}

    store = ControlPlaneStore(update_run_orchestration_binding_fn=_binding)
    store.update_run_orchestration_binding(
        "rid-1",
        queue_job_id="q1",
        orchestration_backend="inline",
        orchestration_run_id="inline-1",
    )
    assert captured["run_id"] == "rid-1"
    assert captured["queue_job_id"] == "q1"
    assert captured["backend"] == "inline"


def test_control_plane_store_uses_injected_get_run_fn() -> None:
    run = _run()

    def _get(run_id):
        assert run_id == run.run_id
        return run

    store = ControlPlaneStore(get_run_fn=_get)
    result = store.get_run(run.run_id)
    assert result is run


def test_control_plane_store_uses_injected_update_status_fn() -> None:
    captured: dict[str, object] = {}

    def _update(run_id, status, **kwargs):
        captured["run_id"] = run_id
        captured["status"] = status
        captured["kwargs"] = kwargs
        return {"persistence_status": "persisted", "degradation_reason": "none"}

    store = ControlPlaneStore(update_run_status_fn=_update)
    store.update_run_status("rid-1", RunStatus.RUNNING, started_at=datetime.datetime.now(datetime.timezone.utc))
    assert captured["run_id"] == "rid-1"
    assert captured["status"] == RunStatus.RUNNING


def test_control_plane_store_uses_injected_lifecycle_transition_fn() -> None:
    captured: dict[str, object] = {}

    def _transition(run_id, **kwargs):
        captured["run_id"] = run_id
        captured["kwargs"] = kwargs
        return {"persistence_status": "persisted", "degradation_reason": "none"}

    store = ControlPlaneStore(commit_run_lifecycle_transition_fn=_transition)
    result = store.commit_run_lifecycle_transition(
        "rid-1",
        status=RunStatus.SUCCEEDED,
        checkpoint={"checkpoint_status": "completed"},
    )

    assert captured == {
        "run_id": "rid-1",
        "kwargs": {
            "status": RunStatus.SUCCEEDED,
            "checkpoint": {"checkpoint_status": "completed"},
        },
    }
    assert result["persistence_status"] == "persisted"


def test_control_plane_store_uses_injected_archive_fn() -> None:
    captured: dict[str, object] = {}

    def _archive(run_id, archived_by):
        captured["run_id"] = run_id
        captured["archived_by"] = archived_by

    store = ControlPlaneStore(archive_run_fn=_archive)
    store.archive_run("rid-1", "admin")
    assert captured["run_id"] == "rid-1"
    assert captured["archived_by"] == "admin"


def test_control_plane_store_uses_injected_delete_archived_runs_fn() -> None:
    captured: dict[str, object] = {}

    def _delete_archived_runs(older_than_days, run_ids=None):
        captured["older_than_days"] = older_than_days
        captured["run_ids"] = run_ids
        return {"deleted_count": 2, "deleted_run_ids": ["rid-1", "rid-2"]}

    store = ControlPlaneStore(delete_archived_runs_fn=_delete_archived_runs)
    result = store.delete_archived_runs(30, ["run-old-archived"])
    assert captured["older_than_days"] == 30
    assert captured["run_ids"] == ["run-old-archived"]
    assert result["deleted_count"] == 2


def test_control_plane_store_uses_injected_cv_read_fns() -> None:
    def _list_cvs(run_id):
        assert run_id == "rid-1"
        return [{"version_id": "v1"}]

    def _get_md(version_id):
        assert version_id == "v1"
        return "# CV"

    store = ControlPlaneStore(
        list_cvs_for_run_fn=_list_cvs,
        get_cv_markdown_fn=_get_md,
    )
    rows = store.list_cvs_for_run("rid-1")
    assert rows == [{"version_id": "v1"}]
    assert store.get_cv_markdown("v1") == "# CV"


def test_control_plane_store_uses_injected_cv_regeneration_write_fns() -> None:
    calls: list[tuple[str, object]] = []

    def _reserve(run_job_id, **kwargs):
        calls.append(("reserve", (run_job_id, kwargs)))
        return {"version_id": kwargs["version_id"]}

    def _update_version(version_id, **kwargs):
        calls.append(("version", (version_id, kwargs)))
        return {"version_id": version_id, "generation_status": kwargs["generation_status"]}

    def _update_evaluation(evaluation_id, **kwargs):
        calls.append(("evaluation", (evaluation_id, kwargs)))
        return {"cv_evaluation_id": evaluation_id, "status": kwargs["status"]}

    store = ControlPlaneStore(
        reserve_cv_regeneration_fn=_reserve,
        update_cv_version_fn=_update_version,
        update_cv_evaluation_fn=_update_evaluation,
    )

    assert store.reserve_cv_regeneration(
        "job-1",
        version_id="cv-2",
        idempotency_key="key-1",
        action_id="action-1",
        input_snapshot={},
    )["version_id"] == "cv-2"
    assert store.update_cv_version("cv-2", generation_status="running")["generation_status"] == "running"
    assert store.update_cv_evaluation("eval-1", status="running")["status"] == "running"
    assert [name for name, _payload in calls] == ["reserve", "version", "evaluation"]


def test_control_plane_store_uses_injected_run_job_lookup_fn() -> None:
    store = ControlPlaneStore(
        get_run_job_fn=lambda run_id, run_job_id: {
            "run_id": run_id,
            "run_job_id": run_job_id,
        }
    )

    assert store.get_run_job("run-1", "job-1") == {
        "run_id": "run-1",
        "run_job_id": "job-1",
    }


def test_control_plane_store_uses_injected_pipeline_runs_schema_status_fn() -> None:
    def _schema_status():
        return {"status": "complete", "missing_columns": [], "warning": None}

    store = ControlPlaneStore(get_pipeline_runs_schema_status_fn=_schema_status)
    status = store.get_pipeline_runs_schema_status()
    assert status["status"] == "complete"


def test_control_plane_store_uses_injected_event_and_snapshot_write_fns() -> None:
    captured: dict[str, object] = {}

    def _append(event):
        captured["event_id"] = event.event_id
        return {"persistence_status": "persisted", "degradation_reason": "none"}

    def _effective(run_id, effective_settings_json):
        captured["effective_run_id"] = run_id
        captured["effective_json"] = effective_settings_json
        return {"persistence_status": "persisted", "degradation_reason": "none"}

    def _synonyms(run_id, synonym_proposals_json):
        captured["syn_run_id"] = run_id
        return {"persistence_status": "persisted", "degradation_reason": ""}

    def _cv_debug(run_id, cv_generation_debug_json):
        captured["cv_debug_run_id"] = run_id
        return {"persistence_status": "persisted", "degradation_reason": "none"}

    def _insert_cv(row):
        captured["cv_row_version_id"] = row.get("version_id")
        return []

    store = ControlPlaneStore(
        append_event_fn=_append,
        update_run_effective_settings_fn=_effective,
        update_run_synonym_proposals_fn=_synonyms,
        update_run_cv_generation_debug_fn=_cv_debug,
        insert_cv_version_row_fn=_insert_cv,
    )
    event = RunEvent(
        run_id="rid-1",
        event_id="ev-1",
        stage="test",
        level="info",
        message="ok",
        created_at=datetime.datetime.now(datetime.timezone.utc),
    )
    response = store.append_event(event)
    store.update_run_effective_settings("rid-1", "{}")
    store.update_run_synonym_proposals("rid-1", "{}")
    store.update_run_cv_generation_debug("rid-1", "{}")
    store.insert_cv_version_row({"version_id": "v1"})

    assert response["persistence_status"] == "persisted"
    assert captured["effective_run_id"] == "rid-1"
    assert captured["syn_run_id"] == "rid-1"
    assert captured["cv_debug_run_id"] == "rid-1"
    assert captured["cv_row_version_id"] == "v1"


def test_control_plane_store_lists_run_attempt_payloads_from_events() -> None:
    import json as _json

    from fitcv_cp.run_artifact_contracts import run_attempt_payload_v1

    now = datetime.datetime.now(datetime.timezone.utc)
    attempt_payload = run_attempt_payload_v1(attempt_id="a1", status="running")
    store = ControlPlaneStore(
        get_events_fn=lambda run_id: [
            RunEvent(
                run_id=run_id,
                event_id="ev-1",
                stage="test",
                level="info",
                message="ok",
                created_at=now,
                payload_json=_json.dumps(attempt_payload),
            )
        ],
    )

    payloads = store.list_run_attempt_payloads("rid-1")
    assert len(payloads) == 1
    assert payloads[0]["attempt"]["attempt_id"] == "a1"


def test_control_plane_store_delegates_prototype_resources_and_actions() -> None:
    store = ControlPlaneStore(
        create_run_bundle_fn=lambda run, **kwargs: {"run_id": run.run_id, **kwargs},
        query_runs_fn=lambda **kwargs: {"items": [kwargs]},
        list_run_stages_fn=lambda run_id: [{"run_id": run_id}],
        query_run_jobs_fn=lambda run_id, **kwargs: {"items": [{"run_id": run_id, **kwargs}]},
        set_bookmark_fn=lambda run_job_id: {"run_job_id": run_job_id},
        clear_bookmark_fn=lambda run_job_id: {"cleared": run_job_id},
        reserve_idempotent_action_fn=lambda scope, key, fingerprint: {
            "scope": scope, "key": key, "fingerprint": fingerprint
        },
    )
    run = _run()

    assert store.create_run_bundle(run, input_resource={}, jobs=[])["run_id"] == "rid-1"
    assert store.query_runs(view="active", page=1, page_size=20)["items"][0]["view"] == "active"
    assert store.list_run_stages("run-1")[0]["run_id"] == "run-1"
    assert store.query_run_jobs("run-1", page=1, page_size=10)["items"][0]["page_size"] == 10
    assert store.set_bookmark("job-1")["run_job_id"] == "job-1"
    assert store.clear_bookmark("job-1")["cleared"] == "job-1"
    assert store.reserve_idempotent_action("runs:create", "key", "fp")["fingerprint"] == "fp"


def test_control_plane_store_delegates_remaining_prototype_store_contracts() -> None:
    captured: dict[str, object] = {}
    store = ControlPlaneStore(
        list_candidate_profiles_fn=lambda: [{"candidate_profile_id": "candidate-1"}],
        get_candidate_profile_fn=lambda profile_id: {"candidate_profile_id": profile_id},
        query_candidate_profiles_fn=lambda **kwargs: {"items": [kwargs]},
        create_candidate_profile_attempt_fn=lambda **kwargs: {"profile_id": kwargs["original_filename"]},
        get_candidate_profile_detail_fn=lambda profile_id: {"profile_id": profile_id},
        query_candidate_profile_runs_fn=lambda profile_id, **kwargs: {"items": [{"profile_id": profile_id, **kwargs}]},
        transition_candidate_profile_lifecycle_fn=lambda profile_id, **kwargs: {"profile_id": profile_id, **kwargs},
        get_run_detail_fn=lambda run_id: {"run_id": run_id},
        iter_run_jobs_for_export_fn=lambda run_id, **kwargs: iter([{"run_id": run_id, **kwargs}]),
        list_bookmarks_fn=lambda: [{"bookmark_id": "bookmark-1"}],
        complete_idempotent_action_fn=lambda action_id, response: captured.update(
            {"action_id": action_id, "response": response}
        ),
        list_cv_versions_fn=lambda run_job_id: [{"run_job_id": run_job_id}],
        insert_cv_evaluation_row_fn=lambda row: {**row, "stored": True},
        insert_cv_review_event_fn=lambda row: {**row, "stored": True},
        get_cv_download_fn=lambda version_id: {"version_id": version_id, "content": b"# CV"},
        get_debug_bundle_availability_fn=lambda run_id: {"run_id": run_id, "status": "available"},
    )

    assert store.list_candidate_profiles()[0]["candidate_profile_id"] == "candidate-1"
    assert store.get_candidate_profile("candidate-1")["candidate_profile_id"] == "candidate-1"
    assert store.query_candidate_profiles(view="active")["items"][0]["view"] == "active"
    assert store.create_candidate_profile_attempt(
        profile_bytes=b"x", original_filename="profile.yaml", profile_name=None
    )["profile_id"] == "profile.yaml"
    assert store.get_candidate_profile_detail("profile-1")["profile_id"] == "profile-1"
    assert store.query_candidate_profile_runs("profile-1", page=2)["items"][0]["page"] == 2
    assert store.transition_candidate_profile_lifecycle(
        "profile-1", lifecycle="archived", expected_revision=1
    )["lifecycle"] == "archived"
    assert store.get_run_detail("run-1")["run_id"] == "run-1"
    assert list(store.iter_run_jobs_for_export("run-1", stage="screening"))[0]["stage"] == "screening"
    assert store.list_bookmarks()[0]["bookmark_id"] == "bookmark-1"
    store.complete_idempotent_action("action-1", {"ok": True})
    assert captured == {"action_id": "action-1", "response": {"ok": True}}
    assert store.list_cv_versions("job-1")[0]["run_job_id"] == "job-1"
    assert store.insert_cv_evaluation_row({"cv_evaluation_id": "eval-1"})["stored"] is True
    assert store.insert_cv_review_event({"review_event_id": "review-1"})["stored"] is True
    assert store.get_cv_download("cv-1")["content"] == b"# CV"
    assert store.get_debug_bundle_availability("run-1")["status"] == "available"
