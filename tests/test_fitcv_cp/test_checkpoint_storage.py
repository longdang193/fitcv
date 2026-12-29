"""Large checkpoints keep identical public/replay bytes at the storage boundary."""
from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import zlib

import pytest

from fitcv_cp import sqlite_store
from fitcv_cp import checkpoint_storage as storage
from fitcv_cp.models import RunStatus, build_process_event
from tests.test_fitcv_cp.test_control_plane_storage_efficiency import _configure_db, _make_run


def _large_checkpoint():
    # Keep arbitrary formatting, Unicode, duplicate evidence/aliases, and
    # embedded escape sequences; storage must preserve even the exact bytes.
    evidence = {"content": "Begründung / 日本語\n\\escaped\"quote" * 20000, "ids": ["a", "b"]}
    return json.dumps({"checkpoint_payload": {"shortlist": [evidence], "raw_shortlist": [evidence]},
                       "replay_context": {"input_sha256": "fake-digest"}}, ensure_ascii=False, indent=2)


def _stored(path, run_id):
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT json_extract(compatibility_json, '$.checkpoint_payload_json') "
                            "FROM pipeline_runs WHERE run_id=?", (run_id,)).fetchone()[0]


def test_storage_is_exact_lossless_and_small_or_legacy_strings_are_unchanged():
    raw = _large_checkpoint()
    encoded = storage.encode_checkpoint_for_storage(raw)
    assert encoded.startswith(storage._PREFIX)
    assert len(encoded) < len(raw.encode("utf-8")) / 5
    assert storage.decode_checkpoint_from_storage(encoded) == raw
    assert hashlib.sha256(storage.decode_checkpoint_from_storage(encoded).encode("utf-8")).digest() == hashlib.sha256(raw.encode("utf-8")).digest()
    for legacy in (None, "", "  {}\n", '  {"old":1}', raw, "not valid JSON from an older app"):
        assert storage.decode_checkpoint_from_storage(legacy) == legacy
    for small in (None, "", "  {}\n", '  {"old":1}'):
        assert storage.encode_checkpoint_for_storage(small) == small
    unicode_only = json.dumps({"text": "日" * 100_000}, ensure_ascii=False)
    assert len(unicode_only) < storage._MIN_BYTES < len(unicode_only.encode("utf-8"))
    assert storage.encode_checkpoint_for_storage(unicode_only).startswith(storage._PREFIX)
    assert storage.decode_checkpoint_from_storage(storage.encode_checkpoint_for_storage(unicode_only)) == unicode_only


@pytest.mark.parametrize("mutation", ["digest", "length", "too_large", "truncate", "invalid_base64", "trailing", "bomb", "version"])
def test_corrupt_envelope_is_not_accepted_as_empty_or_unverified_resume(mutation):
    encoded = storage.encode_checkpoint_for_storage(_large_checkpoint())
    length, digest, text = encoded[len(storage._PREFIX):].split(":", maxsplit=2)
    prefix = storage._PREFIX
    if mutation == "digest":
        digest = "0" * 64
    elif mutation == "length":
        length = str(int(length) - 1)
    elif mutation == "too_large":
        length = str(storage._MAX_DECODE_BYTES + 1)
    elif mutation == "truncate":
        text = text[:len(text) // 2 // 4 * 4]
    elif mutation == "invalid_base64":
        text = text[:-1] + "?"
    elif mutation == "trailing":
        text = base64.b64encode(base64.b64decode(text) + b"hidden").decode("ascii")
    elif mutation == "bomb":
        length = str(storage._MIN_BYTES)
        text = base64.b64encode(zlib.compress(b"x" * (storage._MIN_BYTES * 8))).decode("ascii")
    elif mutation == "version":
        prefix = storage._FAMILY + "zlib:v2:"
    with pytest.raises(storage.CheckpointStorageError):
        storage.decode_checkpoint_from_storage(f"{prefix}{length}:{digest}:{text}")


def test_storage_caps_and_unhelpful_or_failed_compression_keep_plain(monkeypatch):
    raw = _large_checkpoint()
    with monkeypatch.context() as m:
        m.setattr(storage, "_MAX_DECODE_BYTES", storage._MIN_BYTES)
        assert storage.encode_checkpoint_for_storage(raw) == raw
    with monkeypatch.context() as m:
        m.setattr(storage.zlib, "compress", lambda raw, **kwargs: raw)
        assert storage.encode_checkpoint_for_storage(raw) == raw
    with monkeypatch.context() as m:
        def fail(*args, **kwargs):
            raise zlib.error("no resources")
        m.setattr(storage.zlib, "compress", fail)
        assert storage.encode_checkpoint_for_storage(raw) == raw


def test_mixed_old_new_rows_every_public_resume_read_and_write_path(tmp_path, monkeypatch):
    path = _configure_db(tmp_path, monkeypatch)
    raw = _large_checkpoint()
    old = _make_run("legacy", status=RunStatus.RUNNING)
    new = _make_run("new", status=RunStatus.RUNNING)
    new.checkpoint_payload_json = raw
    sqlite_store.insert_run(old)
    # Existing version-12 plain field, not migrated in bulk.
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE pipeline_runs SET compatibility_json=json_set(compatibility_json, '$.checkpoint_payload_json', ?) WHERE run_id=?", (raw, old.run_id))
    sqlite_store.insert_run(new)
    assert _stored(path, old.run_id) == raw
    assert _stored(path, new.run_id).startswith(storage._PREFIX)
    assert sqlite_store.get_run(new.run_id).checkpoint_payload_json == raw
    assert {run.run_id: run.checkpoint_payload_json for run in sqlite_store.list_actionable_runs()} == {old.run_id: None, new.run_id: None}
    assert {run.run_id: run.checkpoint_payload_json for run in sqlite_store.list_runs()} == {old.run_id: raw, new.run_id: raw}
    for run in sqlite_store.list_runs(include_compatibility=False):
        assert run.checkpoint_payload_json is None
    # Exercise both independent checkpoint writers, as well as clone insertion.
    patched_raw = raw + "\n"
    assert sqlite_store.update_run_checkpoint(old.run_id, checkpoint_payload_json=patched_raw)["persistence_status"] == "persisted"
    assert _stored(path, old.run_id).startswith(storage._PREFIX)
    assert sqlite_store.get_run(old.run_id).checkpoint_payload_json == patched_raw
    checkpoint = {"checkpoint_status": "running", "next_stage": "ranking", "checkpoint_payload_json": patched_raw}
    assert sqlite_store.commit_run_lifecycle_transition(new.run_id, checkpoint=checkpoint)["persistence_status"] == "persisted"
    assert checkpoint["checkpoint_payload_json"] == patched_raw
    assert sqlite_store.get_run(new.run_id).checkpoint_payload_json == patched_raw
    before = _stored(path, new.run_id)
    assert sqlite_store.update_run_status(new.run_id, RunStatus.RUNNING)["persistence_status"] == "persisted"
    assert _stored(path, new.run_id) == before
    clone = _make_run("clone", status=RunStatus.RUNNING)
    clone.checkpoint_payload_json = sqlite_store.get_run(new.run_id).checkpoint_payload_json
    sqlite_store.insert_run(clone)
    assert sqlite_store.get_run(clone.run_id).checkpoint_payload_json == patched_raw


def test_v12_startup_leaves_existing_checkpoint_and_aggregate_rows_unchanged(tmp_path, monkeypatch):
    path = _configure_db(tmp_path, monkeypatch)
    raw = _large_checkpoint()
    run = _make_run("legacy", status=RunStatus.RUNNING)
    sqlite_store.insert_run(run)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE pipeline_runs SET compatibility_json=json_set(compatibility_json,'$.checkpoint_payload_json',?) WHERE run_id=?", (raw, run.run_id))
        before = conn.execute("SELECT * FROM pipeline_runs WHERE run_id=?", (run.run_id,)).fetchone()
        aggregates = conn.execute("SELECT * FROM run_job_result_aggregates").fetchall()
        conn.execute("PRAGMA user_version=12")
    sqlite_store.initialize_control_plane_database(path, tmp_path / "candidate-profile.yaml")
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 13
        assert conn.execute("SELECT * FROM pipeline_runs WHERE run_id=?", (run.run_id,)).fetchone() == before
        assert conn.execute("SELECT * FROM run_job_result_aggregates").fetchall() == aggregates
    assert sqlite_store.get_run(run.run_id).checkpoint_payload_json == raw
    # Older workers/app binaries using the existing schema gate cannot consume
    # or overwrite encoded rows, even during startup, rather than silently
    # falling back to an empty continuation payload.
    with monkeypatch.context() as m:
        m.setattr(sqlite_store, "CONTROL_PLANE_SCHEMA_VERSION", 12)
        with pytest.raises(sqlite_store.DatabaseSchemaIncompatibleError):
            sqlite_store.get_run(run.run_id)
        with pytest.raises(sqlite_store.DatabaseSchemaIncompatibleError):
            sqlite_store.update_run_checkpoint(run.run_id, checkpoint_payload_json="{}")
        with pytest.raises(sqlite_store.DatabaseSchemaIncompatibleError):
            sqlite_store.initialize_control_plane_database(path, tmp_path / "candidate-profile.yaml")
    assert _stored(path, run.run_id) == raw


def test_corrupt_stored_checkpoint_fails_closed_without_rewriting_run(tmp_path, monkeypatch):
    path = _configure_db(tmp_path, monkeypatch)
    run = _make_run("corrupt", status=RunStatus.RUNNING)
    run.checkpoint_payload_json = _large_checkpoint()
    sqlite_store.insert_run(run)
    bad = _stored(path, run.run_id) + "invalid"
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE pipeline_runs SET compatibility_json=json_set(compatibility_json, '$.checkpoint_payload_json', ?) WHERE run_id=?", (bad, run.run_id))
    with pytest.raises(storage.CheckpointStorageError):
        sqlite_store.get_run(run.run_id)
    assert _stored(path, run.run_id) == bad
    assert sqlite_store.get_run_summary(run.run_id)["backend_status"] == "running"


def test_unrelated_status_event_settings_and_cancellation_dont_run_checkpoint_codec(tmp_path, monkeypatch):
    path = _configure_db(tmp_path, monkeypatch)
    run = _make_run("metadata-only", status=RunStatus.RUNNING)
    raw = _large_checkpoint()
    run.checkpoint_payload_json = raw
    sqlite_store.insert_run(run)
    stored = _stored(path, run.run_id)
    assert stored.startswith(storage._PREFIX)
    with monkeypatch.context() as m:
        def unexpected(*args, **kwargs):
            pytest.fail("metadata-only operation must not invoke the checkpoint codec")
        m.setattr(sqlite_store, "encode_checkpoint_for_storage", unexpected)
        m.setattr(sqlite_store, "decode_checkpoint_from_storage", unexpected)
        assert sqlite_store.get_run_summary(run.run_id)["backend_status"] == "running"
        assert sqlite_store.get_run_detail(run.run_id) is not None
        assert sqlite_store.update_run_status(run.run_id, RunStatus.RUNNING)["persistence_status"] == "persisted"
        assert sqlite_store.update_run_settings_used(run.run_id, '{"setting":"new"}')["persistence_status"] == "persisted"
        sqlite_store.append_process_event(build_process_event(
            process_type="pipeline", process_id=run.run_id, operation="metadata-test", state="recorded",
            level="info", message="No checkpoint change",
        ))
        assert sqlite_store.request_run_cancel(run.run_id, "tester", RunStatus.CANCELLED.value)
    assert _stored(path, run.run_id) == stored
    assert sqlite_store.get_run(run.run_id).checkpoint_payload_json == raw


def test_actual_stage_replay_bootstrap_and_resume_digest_match_plain_checkpoint(tmp_path, monkeypatch):
    from fitcv.pipeline_stage_context import PipelineState
    from fitcv_cp.app import _prepare_stage_replay_bootstrap
    from tests.test_fitcv_cp.test_app import _stage_replay_profile, _stage_replay_record

    path = _configure_db(tmp_path, monkeypatch)
    row = _stage_replay_record()["job_snapshot"]
    evidence = {"job_url": row["job_url"], "grounded_text": "Begründung / 日本語" * 50000}
    payload = {"completed_stage": "ranking", "raw_jobs": [evidence], "normalized": [evidence],
               "shortlist": [evidence], "raw_shortlist": [evidence],
               "ranking_inputs": [row], "ranked": [row], "cv_results": [{"stale": True}]}
    raw = json.dumps({"checkpoint_payload": payload}, ensure_ascii=False)
    run = _make_run("stage-replay", status=RunStatus.SUCCEEDED)
    run.checkpoint_payload_json = raw
    run.last_completed_stage = "ranking"
    run.candidate_profile_json = json.dumps(_stage_replay_profile())
    run.candidate_profile_source = "upload"
    sqlite_store.insert_run(run)
    assert _stored(path, run.run_id).startswith(storage._PREFIX)
    kwargs = {"source_run_id": run.run_id, "start_stage": "cv_generation", "stop_after_stage": None}
    compressed = _prepare_stage_replay_bootstrap(**kwargs)
    restored = PipelineState.from_checkpoint_payload(run_id=run.run_id, checkpoint_payload=json.loads(
        sqlite_store.get_run(run.run_id).checkpoint_payload_json))
    assert restored.completed_stage == "ranking" and restored.raw_shortlist == restored.shortlist == [evidence]
    assert compressed["checkpoint_payload"]["cv_results"] == []
    assert compressed["replay_context"]["ranking_cv_handoffs_by_identity"]
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE pipeline_runs SET compatibility_json=json_set(compatibility_json,'$.checkpoint_payload_json',?) WHERE run_id=?", (raw, run.run_id))
    plain = _prepare_stage_replay_bootstrap(**kwargs)
    assert compressed["checkpoint_payload"] == plain["checkpoint_payload"]
    assert compressed["replay_context"] == plain["replay_context"]


def test_corrupt_checkpoint_does_not_block_reconciliation_or_real_lifecycle_routes(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from fitcv_cp.app import create_app
    from fitcv_cp.reconciler import reconcile_abandoned_attempts

    path = _configure_db(tmp_path, monkeypatch)
    raw = _large_checkpoint()
    run_ids = ("a-corrupt", "b-corrupt-admin", "c-corrupt-bulk", "z-healthy")
    for run_id in run_ids:
        run = _make_run(run_id, status=RunStatus.RUNNING)
        run.checkpoint_payload_json = raw
        sqlite_store.insert_run(run)
    bad = _stored(path, run_ids[0]) + "invalid"
    with sqlite3.connect(path) as conn:
        conn.executemany("UPDATE pipeline_runs SET compatibility_json=json_set(compatibility_json, '$.checkpoint_payload_json', ?) WHERE run_id=?", [(bad, run_id) for run_id in run_ids[:-1]])
    app = create_app(redis_url="redis://localhost:6379/0")
    client = TestClient(app)
    with monkeypatch.context() as m:
        def unexpected(*args, **kwargs):
            pytest.fail("lifecycle metadata must not attempt checkpoint decoding")
        m.setattr(sqlite_store, "decode_checkpoint_from_storage", unexpected)
        m.setattr(sqlite_store, "encode_checkpoint_for_storage", unexpected)
        assert [run.run_id for run in sqlite_store.list_actionable_runs()] == list(run_ids)
        summary = reconcile_abandoned_attempts(app.state.run_store)
        assert summary.scanned_runs == 4
        # No run has a worker attempt, so no queue/provider operation is needed.
        assert client.get("/runs/a-corrupt").status_code == 200
        assert client.post("/runs/a-corrupt/reconcile").status_code == 200
        # The reconcile route may terminalize an orphaned old run. Reset its status
        # without touching the corrupt checkpoint before checking cancellation.
        sqlite_store.update_run_status("a-corrupt", RunStatus.RUNNING)
        assert client.post("/runs/a-corrupt/actions/cancel").status_code == 200
        assert client.post("/admin/runs/b-corrupt-admin/stop").status_code == 200
        assert client.post("/admin/runs/bulk/cancel", json={"run_ids": ["c-corrupt-bulk", "z-healthy"]}, headers={"Idempotency-Key": "cancel-bulk"}).status_code == 200
        for run_id in run_ids[:-1]:
            sqlite_store.update_run_status(run_id, RunStatus.CANCELLED)
        assert client.post("/runs/a-corrupt/actions/archive").status_code == 200
        assert client.post("/runs/a-corrupt/actions/unarchive").status_code == 200
        assert client.post("/admin/runs/b-corrupt-admin/archive").status_code == 200
        assert client.post("/admin/runs/b-corrupt-admin/unarchive").status_code == 200
        assert client.post("/admin/runs/bulk/archive", json={"run_ids": ["c-corrupt-bulk"]}, headers={"Idempotency-Key": "archive-bulk"}).status_code == 200
        assert client.post("/admin/runs/bulk/unarchive", json={"run_ids": ["c-corrupt-bulk"]}, headers={"Idempotency-Key": "unarchive-bulk"}).status_code == 200
    for run_id in run_ids[:-1]:
        assert _stored(path, run_id) == bad
        with pytest.raises(storage.CheckpointStorageError):
            sqlite_store.get_run(run_id)
    assert sqlite_store.get_run("z-healthy").checkpoint_payload_json == raw


def test_worker_rejects_corrupt_envelope_before_any_pipeline_execution(tmp_path, monkeypatch):
    from fitcv_cp import worker_job
    from fitcv_cp.backend_runtime import set_backend_runtime
    from fitcv_cp.retry_policy import classify_exception_for_retry
    from fitcv_cp.store import ControlPlaneStore
    from fitcv_cp.reconciler import reconcile_abandoned_attempts

    set_backend_runtime(None)
    path = _configure_db(tmp_path, monkeypatch)
    run = _make_run("corrupt-worker", status=RunStatus.QUEUED)
    run.checkpoint_payload_json = _large_checkpoint()
    sqlite_store.insert_run(run)
    bad = _stored(path, run.run_id) + "invalid"
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE pipeline_runs SET compatibility_json=json_set(compatibility_json, '$.checkpoint_payload_json', ?) WHERE run_id=?", (bad, run.run_id))
    def unexpected(*args, **kwargs):
        pytest.fail("a corrupt checkpoint must not restart the pipeline")
    monkeypatch.setattr(worker_job, "run_pipeline", unexpected)
    monkeypatch.setattr(worker_job, "load_dotenv_defaults", lambda: None)
    monkeypatch.setattr(worker_job, "resolve_candidate_profile_path", lambda **kwargs: tmp_path / "candidate-profile.yaml")
    try:
        with pytest.raises(storage.CheckpointStorageError) as raised:
            sqlite_store.get_run(run.run_id)
        assert classify_exception_for_retry(raised.value).classification == "permanent"
        worker_job.execute_pipeline_run(run.run_id, run.jobs_path, run.config_path)
        assert sqlite_store.get_run_summary(run.run_id)["backend_status"] == "failed"
        assert _stored(path, run.run_id) == bad
        assert reconcile_abandoned_attempts(ControlPlaneStore()).scanned_runs == 0
    finally:
        set_backend_runtime(None)
