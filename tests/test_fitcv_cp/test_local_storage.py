"""
@meta
type: test
scope: unit
domain: fitcv_local_storage
covers:
  - atomic bootstrap persistence
  - packaged data-root layout
  - narrow routing overlay validation
excludes:
  - Windows shell folder selection
tags:
  - fast
  - ci-safe
"""

from __future__ import annotations

import json
import hashlib
import os
import sqlite3
import zipfile
from pathlib import Path

import pytest
import yaml

from fitcv.config import validate_local_controller_overlay
from fitcv_cp.local_storage import (
    BootstrapError,
    activate_local_storage,
    create_backup_archive,
    load_pending_operation,
    reset_local_database,
    relocate_data_root,
    restore_backup_archive,
    load_bootstrap,
    migrate_packaged_local_integration_state,
    validate_data_root_destination,
    write_pending_operation,
    write_bootstrap,
)
from fitcv_cp.backend_runtime import set_backend_runtime
from fitcv_cp.settings_store import (
    load_llm_configuration,
    load_prompt_configurations,
    load_system_settings,
)
from fitcv_cp.sqlite_store import initialize_control_plane_database
from fitcv_cp.store import ControlPlaneStore


_LOCAL_ENV_KEYS = (
    "FITCV_CP_SQLITE_PATH",
    "FITCV_LOCAL_DATA_ROOT",
    "FITCV_LOCAL_CONTROLLER_OVERLAY_PATH",
    "FITCV_LOCAL_CANDIDATE_PROFILE_PATH",
    "FITCV_LOCAL_ARTIFACTS_PATH",
    "FITCV_LOCAL_EXPORTS_PATH",
    "FITCV_LOCAL_LOGS_PATH",
    "FITCV_LOCAL_BACKUPS_PATH",
    "FITCV_LOCAL_UPLOADS_PATH",
    "FITCV_LOCAL_TEMP_PATH",
)


@pytest.fixture(autouse=True)
def _restore_local_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _LOCAL_ENV_KEYS:
        monkeypatch.setenv(key, os.environ.get(key, ""))


def test_activate_local_storage_creates_expected_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    paths = activate_local_storage(app_version="1.2.3")

    assert paths.data_root == tmp_path / "local" / "FitCV" / "data"
    assert paths.sqlite_path == paths.data_root / "fitcv.sqlite3"
    assert paths.controller_overlay_path == paths.data_root / "config" / "local_controller_overlay.yaml"
    assert paths.candidate_profile_path.exists()
    assert paths.controller_overlay_path.read_text(encoding="utf-8") == "version: 1\n"
    assert json.loads(paths.bootstrap_path.read_text(encoding="utf-8")) == {
        "version": 1,
        "data_root": str(paths.data_root),
        "last_application_version": "1.2.3",
    }
    assert os.environ["FITCV_CP_SQLITE_PATH"] == str(paths.sqlite_path)


def test_write_bootstrap_replace_failure_preserves_previous_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap_path = tmp_path / "bootstrap.json"
    write_bootstrap(bootstrap_path, tmp_path / "old", "1")
    previous = bootstrap_path.read_bytes()
    monkeypatch.setattr("fitcv_cp.local_storage.os.replace", lambda *_: (_ for _ in ()).throw(OSError("boom")))

    with pytest.raises(OSError, match="boom"):
        write_bootstrap(bootstrap_path, tmp_path / "new", "2")

    assert bootstrap_path.read_bytes() == previous


def test_load_bootstrap_rejects_malformed_json(tmp_path: Path) -> None:
    bootstrap_path = tmp_path / "bootstrap.json"
    bootstrap_path.write_text("{broken", encoding="utf-8")

    with pytest.raises(BootstrapError, match="malformed"):
        load_bootstrap(bootstrap_path)

def test_pending_operation_accepts_database_reset(tmp_path: Path) -> None:
    path = tmp_path / "pending-operation.json"

    write_pending_operation(path, {"operation": "reset_database"})

    assert load_pending_operation(path) == {"version": 1, "operation": "reset_database"}


def test_validate_controller_overlay_rejects_unsupported_keys() -> None:
    with pytest.raises(ValueError, match="unsupported keys"):
        validate_local_controller_overlay({"version": 1, "data_backend": {}})


def test_validate_data_root_destination_rejects_relative_path() -> None:
    with pytest.raises(ValueError, match="absolute"):
        validate_data_root_destination(Path("relative"))


def test_validate_data_root_destination_rejects_source_root(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="different"):
        validate_data_root_destination(tmp_path, source_root=tmp_path)


def test_reinstall_reuses_root_without_overwriting_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    first = activate_local_storage(app_version="1")
    first.candidate_profile_path.write_text("user-owned\n", encoding="utf-8")

    second = activate_local_storage(app_version="2")

    assert second.data_root == first.data_root
    assert second.candidate_profile_path.read_text(encoding="utf-8") == "user-owned\n"


def test_explicit_data_root_updates_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    chosen = tmp_path / "chosen"

    paths = activate_local_storage(app_version="1", data_root=chosen)

    assert paths.data_root == chosen
    assert load_bootstrap(paths.bootstrap_path)["data_root"] == str(chosen)


def test_activation_does_not_write_under_bundle_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle_root = tmp_path / "bundle"
    (bundle_root / "data").mkdir(parents=True)
    (bundle_root / "data" / "candidate_profile.template.yaml").write_text(
        "name: Candidate\n", encoding="utf-8"
    )
    marker = bundle_root / "read-only-marker.txt"
    marker.write_text("unchanged", encoding="utf-8")
    before = {path.relative_to(bundle_root): path.read_bytes() for path in bundle_root.rglob("*") if path.is_file()}
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    activate_local_storage(app_version="1", bundle_root=bundle_root)

    after = {path.relative_to(bundle_root): path.read_bytes() for path in bundle_root.rglob("*") if path.is_file()}
    assert after == before

def test_backup_archive_restores_sqlite_and_user_configuration(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    paths = __import__("fitcv_cp.local_storage", fromlist=["_paths"])._paths(
        tmp_path / "bootstrap.json", source
    )
    paths.controller_overlay_path.parent.mkdir(parents=True)
    paths.candidate_profile_path.write_text("name: User\n", encoding="utf-8")
    paths.controller_overlay_path.write_text("version: 1\n", encoding="utf-8")
    paths.logs_path.mkdir()
    (paths.logs_path / "secret.log").write_text("api-key-canary", encoding="utf-8")
    with sqlite3.connect(paths.sqlite_path) as connection:
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('kept')")
    archive = create_backup_archive(paths, tmp_path / "backup.fitcv.zip", app_version="1.2.3")

    restored = restore_backup_archive(archive, tmp_path / "restored")

    with sqlite3.connect(restored.sqlite_path) as connection:
        assert connection.execute("SELECT value FROM sample").fetchone() == ("kept",)
    assert restored.candidate_profile_path.read_text(encoding="utf-8") == "name: User\n"
    with zipfile.ZipFile(archive) as bundle:
        manifest = json.loads(bundle.read("manifest.json"))
        names = set(bundle.namelist())
    assert manifest["format"] == "fitcv-backup.v1"
    assert manifest["app_version"] == "1.2.3"
    assert "logs/secret.log" not in names
    assert all(not name.endswith(("-wal", "-shm")) for name in names)

def test_reset_local_database_archives_then_retires_matched_sqlite_set(tmp_path: Path) -> None:
    paths = __import__("fitcv_cp.local_storage", fromlist=["_paths"])._paths(
        tmp_path / "bootstrap.json", tmp_path / "data"
    )
    paths.data_root.mkdir()
    paths.backups_path.mkdir()
    paths.temporary_path.mkdir()
    paths.candidate_profile_path.write_text("name: User\n", encoding="utf-8")
    connection = sqlite3.connect(paths.sqlite_path)
    connection.execute("CREATE TABLE sample (value TEXT)")
    connection.execute("INSERT INTO sample VALUES ('kept')")
    connection.commit()
    connection.close()
    Path(f"{paths.sqlite_path}-wal").write_bytes(b"wal-evidence")
    Path(f"{paths.sqlite_path}-shm").write_bytes(b"shm-evidence")

    evidence = reset_local_database(paths, app_version="1.2.3")

    assert evidence.archive_path.exists()
    assert not paths.sqlite_path.exists()
    assert not Path(f"{paths.sqlite_path}-wal").exists()
    assert not Path(f"{paths.sqlite_path}-shm").exists()
    assert (evidence.retired_directory / "fitcv.sqlite3").exists()
    assert (evidence.retired_directory / "fitcv.sqlite3-wal").read_bytes() == b"wal-evidence"
    assert (evidence.retired_directory / "fitcv.sqlite3-shm").read_bytes() == b"shm-evidence"

def test_reset_local_database_stops_before_retirement_when_backup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = __import__("fitcv_cp.local_storage", fromlist=["_paths"])._paths(
        tmp_path / "bootstrap.json", tmp_path / "data"
    )
    paths.data_root.mkdir()
    paths.backups_path.mkdir()
    paths.temporary_path.mkdir()
    connection = sqlite3.connect(paths.sqlite_path)
    connection.execute("CREATE TABLE sample (value TEXT)")
    connection.commit()
    connection.close()
    monkeypatch.setattr(
        "fitcv_cp.local_storage.create_backup_archive",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("backup failed")),
    )

    with pytest.raises(OSError, match="backup failed"):
        reset_local_database(paths, app_version="1.2.3")

    assert paths.sqlite_path.exists()

def test_restore_rejects_path_traversal(tmp_path: Path) -> None:
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../escape.txt", "bad")

    with pytest.raises(ValueError, match="unsafe path"):
        restore_backup_archive(archive, tmp_path / "restore")

def test_restore_rejects_checksum_drift(tmp_path: Path) -> None:
    archive = tmp_path / "bad-checksum.zip"
    manifest = {
        "format": "fitcv-backup.v1",
        "data_layout_version": 1,
        "db_schema_version": 0,
        "files": [{"path": "candidate_profile.yaml", "size": 4, "sha256": "0" * 64}],
    }
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("manifest.json", json.dumps(manifest))
        bundle.writestr("candidate_profile.yaml", "user")

    with pytest.raises(ValueError, match="checksum"):
        restore_backup_archive(archive, tmp_path / "restore")

def _make_backup_source(tmp_path: Path):
    from fitcv_cp.local_storage import local_storage_paths

    paths = local_storage_paths(tmp_path / "bootstrap.json", tmp_path / "data")
    paths.data_root.mkdir()
    with sqlite3.connect(paths.sqlite_path) as connection:
        connection.execute("CREATE TABLE sample (value BLOB)")
        connection.execute("INSERT INTO sample VALUES (zeroblob(12000))")
        connection.execute("PRAGMA user_version=7")
    return paths


def _write_test_backup(archive, files, *, schema_version=7, declared=None):
    if declared is None:
        declared = [
            {"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in files
        ]
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("manifest.json", json.dumps({
            "format": "fitcv-backup.v1",
            "data_layout_version": 1,
            "db_schema_version": schema_version,
            "files": declared,
        }))
        for name, data in files:
            bundle.writestr(name, data)


def test_backup_zip64_streaming_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv_cp import local_storage

    paths = _make_backup_source(tmp_path)
    run = paths.artifacts_path / "run-id"
    run.mkdir(parents=True)
    (run / "result.json").write_bytes(b"result" * 2048)
    # Force ZIP64 with kilobytes rather than allocating a multi-gigabyte fixture.
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 1024)
    monkeypatch.setattr(local_storage, "BACKUP_CHUNK_BYTES", 128)
    original_read = zipfile.ZipFile.read

    def reject_unbounded_payload_read(bundle, name, *args, **kwargs):
        assert getattr(name, "filename", name) == "manifest.json"
        return original_read(bundle, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "read", reject_unbounded_payload_read)
    archive = create_backup_archive(
        paths, tmp_path / "zip64.fitcv.zip", app_version="test", completed_run_ids={"run-id"},
    )
    restored = restore_backup_archive(archive, tmp_path / "restored", current_db_schema_version=7)
    with sqlite3.connect(restored.sqlite_path) as connection:
        assert connection.execute("SELECT length(value) FROM sample").fetchone() == (12000,)
    assert (restored.artifacts_path / "run-id/result.json").read_bytes() == b"result" * 2048
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.getinfo("fitcv.sqlite3").extract_version == 45


@pytest.mark.parametrize("names", [
    ["artifacts/run/../file"],
    ["artifacts/run/./file"],
    ["artifacts/run//file"],
    ["artifacts/run/file:stream"],
    ["artifacts/run/NUL.txt"],
    ["artifacts/run/trailing."],
    ["artifacts/run/trailing "],
    ["artifacts/run/file", "artifacts/RUN/other"],
    ["artifacts/run/file", "artifacts/run/FILE"],
    ["artifacts/run/file", "artifacts/run/file/child"],
    ["config/other.yaml"],
    ["logs/secret.txt"],
])
def test_restore_rejects_nonportable_and_unowned_paths(tmp_path: Path, names: list[str]) -> None:
    archive = tmp_path / "bad.fitcv.zip"
    _write_test_backup(archive, [(name, b"data") for name in names])
    target = tmp_path / "restore"
    with pytest.raises(ValueError):
        restore_backup_archive(archive, target)
    assert not target.exists()
    assert not list(tmp_path.glob("fitcv-restore-*"))


def test_restore_rejects_actual_schema_mismatch(tmp_path: Path) -> None:
    paths = _make_backup_source(tmp_path)
    archive = tmp_path / "bad.fitcv.zip"
    _write_test_backup(archive, [("fitcv.sqlite3", paths.sqlite_path.read_bytes())], schema_version=1)
    target = tmp_path / "restore"
    with pytest.raises(ValueError, match="schema does not match"):
        restore_backup_archive(archive, target, current_db_schema_version=1)
    assert not target.exists()


def test_restore_rejects_corrupt_sqlite_with_valid_digest(tmp_path: Path) -> None:
    archive = tmp_path / "bad.fitcv.zip"
    _write_test_backup(archive, [("fitcv.sqlite3", b"not a database")])
    target = tmp_path / "restore"
    with pytest.raises(ValueError, match="invalid"):
        restore_backup_archive(archive, target)
    assert not target.exists()


def test_restore_rejects_duplicate_declarations(tmp_path: Path) -> None:
    paths = _make_backup_source(tmp_path)
    payload = paths.sqlite_path.read_bytes()
    entry = {"path": "fitcv.sqlite3", "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
    archive = tmp_path / "bad.fitcv.zip"
    _write_test_backup(archive, [("fitcv.sqlite3", payload)], declared=[entry, entry])
    target = tmp_path / "restore"
    with pytest.raises(ValueError, match="duplicate entry"):
        restore_backup_archive(archive, target)
    assert not target.exists()


def test_backup_enforces_restore_limits_before_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv_cp import local_storage

    paths = _make_backup_source(tmp_path)
    archive = tmp_path / "limited.fitcv.zip"
    monkeypatch.setattr(local_storage, "MAX_BACKUP_MEMBER_BYTES", 1024)
    with pytest.raises(ValueError, match="size limit"):
        create_backup_archive(paths, archive, app_version="test")
    assert not archive.exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_restore_rejects_oversized_manifest_before_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv_cp import local_storage

    archive = tmp_path / "bad.fitcv.zip"
    _write_test_backup(archive, [])
    monkeypatch.setattr(local_storage, "MAX_BACKUP_MANIFEST_BYTES", 16)
    with pytest.raises(ValueError, match="manifest exceeds size"):
        restore_backup_archive(archive, tmp_path / "restore")


def test_restore_does_not_replace_existing_destination(tmp_path: Path) -> None:
    paths = _make_backup_source(tmp_path)
    archive = create_backup_archive(paths, tmp_path / "backup.fitcv.zip", app_version="test")
    target = tmp_path / "restore"
    target.mkdir()
    marker = target / "keep.txt"
    marker.write_text("unchanged", encoding="utf-8")
    with pytest.raises(ValueError, match="must not already exist"):
        restore_backup_archive(archive, target)
    assert marker.read_text(encoding="utf-8") == "unchanged"


def test_pending_operation_is_atomic_and_versioned(tmp_path: Path) -> None:
    path = tmp_path / "pending.json"

    write_pending_operation(path, {"operation": "relocate", "destination": str(tmp_path / "new")})

    assert load_pending_operation(path) == {
        "version": 1,
        "operation": "relocate",
        "destination": str(tmp_path / "new"),
    }

def test_cold_relocation_preserves_source_and_uses_sqlite_snapshot(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "config").mkdir()
    (source / "candidate_profile.yaml").write_text("name: User\n", encoding="utf-8")
    (source / "config" / "local_routing_overlay.yaml").write_text("version: 1\n", encoding="utf-8")
    with sqlite3.connect(source / "fitcv.sqlite3") as connection:
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('kept')")

    destination = relocate_data_root(source, tmp_path / "destination")

    assert source.exists()
    assert (source / "fitcv.sqlite3").exists()
    with sqlite3.connect(destination / "fitcv.sqlite3") as connection:
        assert connection.execute("SELECT value FROM sample").fetchone() == ("kept",)


def _integration_migration_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    local_storage = __import__("fitcv_cp.local_storage", fromlist=["_paths"])
    data_root = tmp_path / "data"
    paths = local_storage._paths(tmp_path / "bootstrap.json", data_root)
    for directory in (
        data_root,
        paths.controller_overlay_path.parent,
        paths.artifacts_path,
        paths.exports_path,
        paths.logs_path,
        paths.backups_path,
        paths.uploads_path,
        paths.temporary_path,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FITCV_LOCAL_MODE", "1")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(paths.sqlite_path))
    monkeypatch.setenv("FITCV_LOCAL_CONTROLLER_OVERLAY_PATH", str(paths.controller_overlay_path))
    set_backend_runtime(None)
    initialize_control_plane_database(paths.sqlite_path, paths.candidate_profile_path)
    return paths


def test_integration_migration_imports_legacy_state_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _integration_migration_paths(tmp_path, monkeypatch)
    long_addendum = "x" * 3900
    paths.controller_overlay_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "providers": {
                    "openai_compatible": {
                        "base_url": "https://example.test/v1",
                        "auth_mode": "required",
                        "wire_api": "responses",
                        "timeout_seconds": 30,
                    }
                },
                "model_routing": {
                    "parts": {
                        task_id: {
                            "provider": "openai_compatible",
                            "model": "legacy-model",
                        }
                        for task_id in (
                            "enrich_extraction",
                            "ranking_ai_score",
                            "cv_generation_structured_write",
                            "synonym_triage_recommendation",
                        )
                    }
                },
                "prompts": {
                    "additional_instructions": {
                        "enrich_extraction": "Keep the legacy instruction.",
                        "ranking_ai_score": long_addendum,
                    }
                },
                "fitcv_cp": {
                    "retry": {
                        "enabled": True,
                        "max_attempts": 5,
                        "backoff_seconds": [7, 20],
                        "lease_seconds": 900,
                        "reconciler_interval_seconds": 0,
                        "error_details_max_chars": 25000,
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    paths.onboarding_state_path.write_text(
        json.dumps(
            {
                "version": 1,
                "current_step": "review",
                "complete": True,
                "profile_configured": True,
                "provider_id": "openai_compatible",
                "provider_test_ok": True,
            }
        ),
        encoding="utf-8",
    )
    credentials = {"openai_compatible": "secret-canary"}
    monkeypatch.setattr(
        "fitcv_cp.local_credentials.get_credential",
        lambda provider_id: credentials.get(provider_id, ""),
    )
    monkeypatch.setattr(
        "fitcv_cp.local_credentials.set_credential",
        lambda provider_id, value: credentials.__setitem__(provider_id, value),
    )
    monkeypatch.setattr(
        "fitcv_cp.local_credentials.delete_credential",
        lambda provider_id: credentials.pop(provider_id, None),
    )

    first = migrate_packaged_local_integration_state(paths)
    target_provider_id = "custom-legacy-" + hashlib.sha256(
        b"openai_compatible"
    ).hexdigest()[:12]
    store = ControlPlaneStore()
    provider = store.get_api_provider_connection(target_provider_id)
    models = store.list_api_provider_models(target_provider_id)
    llm = load_llm_configuration()
    prompts = load_prompt_configurations()
    system = load_system_settings()
    revisions = (llm["revision"], prompts["enrich_extraction"]["revision"], system["revision"])

    system_before_second = load_system_settings()
    second = migrate_packaged_local_integration_state(paths)
    system_after_second = load_system_settings()

    assert first["status"] == "applied"
    assert second["status"] == "already_applied"
    assert system_after_second == system_before_second
    assert provider is not None and provider["verification_status"] == "not_configured"
    assert len(models) == 1 and models[0]["validation_status"] == "needs_retest"
    assert llm["default_model_ref"] == models[0]["model_record_id"]
    assert llm["tasks"]["enrich_extraction"]["model_ref"] == models[0]["model_record_id"]
    assert "Keep the legacy instruction.\n\nReturn ONLY" in prompts["enrich_extraction"]["replacement_text"]
    assert prompts["ranking_ai_score"]["migration_state"] == "clean"
    assert len(prompts["ranking_ai_score"]["replacement_text"]) > 4000
    assert system["maximum_attempts"] == 5
    assert system["initial_backoff_seconds"] == 7
    assert system["reconciler_interval_seconds"] == 30
    assert yaml.safe_load(paths.controller_overlay_path.read_text(encoding="utf-8")) == {"version": 1}
    assert json.loads(paths.onboarding_state_path.read_text(encoding="utf-8")) == {
        "version": 1,
        "current_step": "review",
        "complete": True,
        "profile_configured": True,
    }
    assert "openai_compatible" not in credentials
    assert credentials[target_provider_id] == "secret-canary"
    assert revisions == (
        load_llm_configuration()["revision"],
        load_prompt_configurations()["enrich_extraction"]["revision"],
        load_system_settings()["revision"],
    )


@pytest.mark.parametrize(
    ("backoff_seconds", "expected_initial_backoff"),
    [([7, 20], 7), ([1, 20], 1)],
)
def test_integration_migration_maps_legacy_backoff_to_initial_scalar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backoff_seconds: list[int],
    expected_initial_backoff: int,
) -> None:
    paths = _integration_migration_paths(tmp_path, monkeypatch)
    paths.controller_overlay_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "fitcv_cp": {
                    "retry": {
                        "enabled": True,
                        "max_attempts": 5,
                        "backoff_seconds": backoff_seconds,
                        "lease_seconds": 900,
                        "reconciler_interval_seconds": 0,
                        "error_details_max_chars": 25000,
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    migrate_packaged_local_integration_state(paths)

    system = load_system_settings()
    assert {
        key: system[key]
        for key in (
            "maximum_attempts",
            "initial_backoff_seconds",
            "lease_seconds",
            "reconciler_interval_seconds",
            "error_detail_limit",
        )
    } == {
        "maximum_attempts": 5,
        "initial_backoff_seconds": expected_initial_backoff,
        "lease_seconds": 900,
        "reconciler_interval_seconds": 30,
        "error_detail_limit": 25000,
    }


def test_integration_migration_rejects_empty_backoff_without_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _integration_migration_paths(tmp_path, monkeypatch)
    paths.controller_overlay_path.write_text(
        "version: 1\nfitcv_cp:\n  retry:\n    enabled: true\n    max_attempts: 5\n    backoff_seconds: []\n",
        encoding="utf-8",
    )
    source_before = paths.controller_overlay_path.read_bytes()
    system_before = load_system_settings()

    with pytest.raises(ValueError):
        migrate_packaged_local_integration_state(paths)

    assert paths.controller_overlay_path.read_bytes() == source_before
    assert load_system_settings() == system_before
    assert not ControlPlaneStore().integration_migration_applied(
        "packaged_local_complete_integration_v1"
    )
    assert not paths.integration_migration_error_path.exists()


def test_integration_migration_materializes_canonical_route_and_env_credential(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _integration_migration_paths(tmp_path, monkeypatch)
    paths.controller_overlay_path.write_text("version: 1\n", encoding="utf-8")
    credentials: dict[str, str] = {}
    monkeypatch.setenv("FITCV_LLM_API_KEY", "env-key-canary")
    monkeypatch.setattr(
        "fitcv_cp.local_credentials.get_credential",
        lambda provider_id: credentials.get(provider_id, ""),
    )
    monkeypatch.setattr(
        "fitcv_cp.local_credentials.set_credential",
        lambda provider_id, value: credentials.__setitem__(provider_id, value),
    )
    monkeypatch.setattr(
        "fitcv_cp.local_credentials.delete_credential",
        lambda provider_id: credentials.pop(provider_id, None),
    )

    result = migrate_packaged_local_integration_state(paths)
    target_provider_id = "custom-legacy-" + hashlib.sha256(
        b"openai_compatible"
    ).hexdigest()[:12]
    store = ControlPlaneStore()
    connection = store.get_api_provider_connection(target_provider_id)
    models = store.list_api_provider_models(target_provider_id)
    llm = load_llm_configuration()

    assert result["status"] == "applied"
    assert connection is not None
    assert connection["base_url"] == "http://127.0.0.1:20128/v1"
    assert connection["api_type"] == "responses"
    assert len(models) == 1
    assert models[0]["model_id"] == "cx/gpt-5.6-luna"
    assert llm["default_model_ref"] == models[0]["model_record_id"]
    assert llm["tasks"]["cv_generation_structured_write"]["model_ref"] == models[0]["model_record_id"]
    assert credentials == {target_provider_id: "env-key-canary"}


@pytest.mark.parametrize("failure_point", ["after_system_patch", "after_source_cleanup", "before_marker"])
def test_integration_migration_rolls_back_revisioned_settings_and_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
) -> None:
    paths = _integration_migration_paths(tmp_path, monkeypatch)
    paths.controller_overlay_path.write_text(
        "version: 1\nfitcv_cp:\n  retry:\n"
        "    enabled: true\n    max_attempts: 5\n"
        "    backoff_seconds: [7, 20]\n    lease_seconds: 900\n"
        "    reconciler_interval_seconds: 0\n    error_details_max_chars: 25000\n",
        encoding="utf-8",
    )
    paths.onboarding_state_path.write_text(
        '{"version": 1, "complete": false, "provider_id": "legacy"}\n',
        encoding="utf-8",
    )
    source_overlay_before = paths.controller_overlay_path.read_bytes()
    source_onboarding_before = paths.onboarding_state_path.read_bytes()
    system_before = load_system_settings()
    r0 = int(system_before["revision"])

    if failure_point == "after_system_patch":
        from fitcv_cp import local_storage

        original = local_storage.patch_system_settings
        calls = 0

        def fail_after_patch(changes: dict[str, int], *, expected_revision: int) -> dict[str, object]:
            nonlocal calls
            calls += 1
            result = original(changes, expected_revision=expected_revision)
            if calls == 1:
                raise RuntimeError(failure_point)
            return result

        monkeypatch.setattr(local_storage, "patch_system_settings", fail_after_patch)
    elif failure_point == "after_source_cleanup":
        from fitcv_cp import local_storage

        original = local_storage.write_controller_overlay

        def fail_after_cleanup(*args: object, **kwargs: object) -> dict[str, object]:
            result = original(*args, **kwargs)
            raise RuntimeError(failure_point)

        monkeypatch.setattr(local_storage, "write_controller_overlay", fail_after_cleanup)
    else:
        def fail_before_marker(self: ControlPlaneStore, *args: object, **kwargs: object) -> None:
            raise RuntimeError(failure_point)

        monkeypatch.setattr(ControlPlaneStore, "record_integration_migration", fail_before_marker)

    with pytest.raises(RuntimeError, match=failure_point):
        migrate_packaged_local_integration_state(paths)

    restored = load_system_settings()
    r1 = r0 + 1
    assert restored["revision"] == r1 + 1
    assert {
        key: restored[key]
        for key in (
            "maximum_attempts",
            "initial_backoff_seconds",
            "lease_seconds",
            "reconciler_interval_seconds",
            "error_detail_limit",
        )
    } == {
        key: system_before[key]
        for key in (
            "maximum_attempts",
            "initial_backoff_seconds",
            "lease_seconds",
            "reconciler_interval_seconds",
            "error_detail_limit",
        )
    }
    assert paths.controller_overlay_path.read_bytes() == source_overlay_before
    assert paths.onboarding_state_path.read_bytes() == source_onboarding_before
    assert not ControlPlaneStore().integration_migration_applied(
        "packaged_local_complete_integration_v1"
    )
    assert json.loads(paths.integration_migration_error_path.read_text(encoding="utf-8")) == {
        "error": failure_point,
        "migration_key": "packaged_local_complete_integration_v1",
    }
