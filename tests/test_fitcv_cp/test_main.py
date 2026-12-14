"""
@meta
type: test
scope: unit
domain: control_plane_startup
covers:
  - backend-resolved startup mode selection
excludes:
  - live GCP connectivity
tags:
  - fast
  - ci-safe
"""

from __future__ import annotations

import asyncio
import importlib
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fitcv_cp import sqlite_store
from fitcv_cp.backend_runtime import BackendRuntime


@pytest.fixture(autouse=True)
def _temporary_startup_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "startup.sqlite3"))
    monkeypatch.delenv("FITCV_LOCAL_MODE", raising=False)


def _candidate_profile(path: Path) -> None:
    path.write_text(
        """
name: Test Candidate
headline: Data leader
contact:
  email: test@example.com
experiences: []
education: []
skills: []
projects: []
achievements: []
preferences:
  seniority_target: senior
  location_types: [remote]
""".strip()
        + "\n",
        encoding="utf-8",
    )


def _assert_control_plane_database(database_path: Path) -> None:
    required_tables = {
        "candidate_profiles",
        "candidate_profile_revisions",
        "pipeline_runs",
        "run_inputs",
        "scans",
        "scan_outputs",
        "run_scan_inputs",
        "run_stage_executions",
        "run_jobs",
        "run_job_stage_results",
    }
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == sqlite_store.CONTROL_PLANE_SCHEMA_VERSION
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert required_tables <= tables




def _configure_source_build(
    module: Any,
    monkeypatch: pytest.MonkeyPatch,
    database_path: Path,
    candidate_profile_path: Path,
) -> None:
    runtime = BackendRuntime(backend_type="sqlite", sqlite_path=str(database_path))
    monkeypatch.setattr(module, "resolve_backend_runtime", lambda: runtime)
    monkeypatch.setattr(
        module,
        "load_config",
        lambda: {"paths": {"candidate_profile": str(candidate_profile_path)}},
        raising=False,
    )
    monkeypatch.setattr(
        module,
        "resolve_candidate_profile_path",
        lambda: candidate_profile_path,
        raising=False,
    )
    monkeypatch.setattr(
        "fitcv_cp.reporter.retry_pending_process_event_deliveries",
        lambda *, limit: 0,
    )


def _reload_main_module(monkeypatch: pytest.MonkeyPatch) -> Any:
    sys.modules.pop("fitcv_cp.main", None)
    return importlib.import_module("fitcv_cp.main")


def _capture_app_lifespan(module: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, dict[str, Any]]:
    application = SimpleNamespace(state=SimpleNamespace())
    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        module,
        "create_app",
        lambda **kwargs: captured.update(kwargs) or application,
    )
    return application, captured


def _start_app_lifespan(application: Any, captured: dict[str, Any]) -> None:
    async def start() -> None:
        async with captured["lifespan"](application):
            pass

    asyncio.run(start())


def test_build_app_uses_sqlite_runtime_without_remote_client(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _reload_main_module(monkeypatch)

    captured: dict[str, Any] = {}

    def _fake_create_app(*, redis_url: str, backend_runtime: Any = None, lifespan: Any = None) -> str:
        captured["redis_url"] = redis_url
        captured["backend_runtime"] = backend_runtime
        captured["lifespan"] = lifespan
        return "ok"

    monkeypatch.setattr(module, "create_app", _fake_create_app)

    result = module.build_app()

    assert result == "ok"
    assert captured["backend_runtime"].backend_type == "sqlite"
    assert callable(captured["lifespan"])


def test_build_app_lifespan_owns_delivery_loop_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _reload_main_module(monkeypatch)
    calls: list[object] = []

    class FakeDeliveryLoop:
        def __init__(self, *, limit: int) -> None:
            calls.append(("init", limit))

        def start(self) -> None:
            calls.append("start")

        def stop(self, *, final_drain: bool, shutdown_deadline: float) -> None:
            calls.append(("stop", final_drain, shutdown_deadline))

    application = SimpleNamespace(state=SimpleNamespace())
    captured: dict[str, Any] = {}

    def fake_create_app(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return application

    monkeypatch.setattr("fitcv_cp.reporter.ProcessEventDeliveryLoop", FakeDeliveryLoop)
    monkeypatch.setattr("fitcv.llm_runtime.close_ranking_transport_pool", lambda: calls.append("close"))
    monkeypatch.setattr(
        module,
        "startup_control_plane_database",
        lambda database, profile: calls.append(("startup", database, profile)),
    )
    monkeypatch.setattr(
        "fitcv_cp.reconciler.reconcile_abandoned_attempts",
        lambda store: calls.append(("reconcile", store)),
    )
    monkeypatch.setattr(module, "create_app", fake_create_app)

    assert module.build_app() is application
    assert calls == [("init", 20)]

    async def exercise_lifespan() -> None:
        application.state.run_store = object()
        async with captured["lifespan"](application):
            assert calls[0] == ("init", 20)
            assert calls[1][0] == "startup"
            assert calls[2] == ("reconcile", application.state.run_store)
            assert calls[3] == "start"

    asyncio.run(exercise_lifespan())
    assert calls[4][0:2] == ("stop", True)
    assert calls[5] == "close"


def test_build_app_does_not_retry_pending_process_event_deliveries_synchronously(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _reload_main_module(monkeypatch)
    calls: list[int] = []

    monkeypatch.setattr(
        "fitcv_cp.reporter.retry_pending_process_event_deliveries",
        lambda *, limit: calls.append(limit) or 0,
    )
    monkeypatch.setattr(module, "create_app", lambda **_kwargs: "ok")

    assert module.build_app() == "ok"
    assert calls == []


def test_build_app_always_uses_sqlite_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _reload_main_module(monkeypatch)

    monkeypatch.setattr(
        module,
        "resolve_backend_runtime",
        lambda: BackendRuntime(
            backend_type="sqlite",
            sqlite_path=str(tmp_path / "fitcv_cp.sqlite3"),
        ),
    )

    captured: dict[str, Any] = {}

    def _fake_create_app(*, redis_url: str, backend_runtime: Any = None, lifespan: Any = None) -> str:
        captured["backend_runtime"] = backend_runtime
        return "ok"

    monkeypatch.setattr(module, "create_app", _fake_create_app)

    assert module.build_app() == "ok"
    assert captured["backend_runtime"].backend_type == "sqlite"

def test_build_app_defaults_to_inline_when_no_redis_url_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _reload_main_module(monkeypatch)

    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("FITCV_CP_INLINE_EXECUTION", raising=False)
    monkeypatch.setattr(
        module,
        "load_dotenv_defaults",
        lambda: module.os.environ.setdefault("FITCV_CP_INLINE_EXECUTION", "false"),
    )

    captured: dict[str, Any] = {}

    def _fake_create_app(*, redis_url: str, backend_runtime: Any = None, lifespan: Any = None) -> str:
        captured["redis_url"] = redis_url
        captured["backend_runtime"] = backend_runtime
        return "ok"

    monkeypatch.setattr(module, "create_app", _fake_create_app)

    assert module.build_app() == "ok"
    assert captured["backend_runtime"].backend_type == "sqlite"
    assert module.os.environ["FITCV_CP_INLINE_EXECUTION"] == "1"

def test_build_app_ignores_deprecated_langgraph_route_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FITCV_LANGGRAPH_PROVIDER", "stale-provider")
    monkeypatch.setenv("FITCV_LANGGRAPH_MODEL", "stale-model")
    monkeypatch.setenv("FITCV_LANGGRAPH_OVERRIDE_STRICT", "true")

    module = _reload_main_module(monkeypatch)

    assert module.app is not None


def test_source_build_app_bootstraps_missing_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _reload_main_module(monkeypatch)
    database_path = tmp_path / "source.sqlite3"
    candidate_profile_path = tmp_path / "candidate_profile.yaml"
    _candidate_profile(candidate_profile_path)
    _configure_source_build(module, monkeypatch, database_path, candidate_profile_path)
    application, captured = _capture_app_lifespan(module, monkeypatch)

    assert module.build_app() is application
    assert not database_path.exists()
    _start_app_lifespan(application, captured)

    _assert_control_plane_database(database_path)


def test_source_build_app_initializes_empty_schema_zero_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _reload_main_module(monkeypatch)
    database_path = tmp_path / "empty.sqlite3"
    candidate_profile_path = tmp_path / "candidate_profile.yaml"
    _candidate_profile(candidate_profile_path)
    sqlite3.connect(database_path).close()
    _configure_source_build(module, monkeypatch, database_path, candidate_profile_path)
    application, captured = _capture_app_lifespan(module, monkeypatch)

    assert module.build_app() is application
    _start_app_lifespan(application, captured)

    _assert_control_plane_database(database_path)


def test_source_build_app_keeps_current_database_initialization_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _reload_main_module(monkeypatch)
    database_path = tmp_path / "current.sqlite3"
    candidate_profile_path = tmp_path / "candidate_profile.yaml"
    _candidate_profile(candidate_profile_path)
    _configure_source_build(module, monkeypatch, database_path, candidate_profile_path)
    synonym_paths = {
        synonym_type: tmp_path / f"{synonym_type}.yaml"
        for synonym_type in ("skills", "domain", "role_family")
    }
    startup_calls: list[tuple[Path, Path]] = []
    monkeypatch.setattr(
        module,
        "startup_control_plane_database",
        lambda database, profile: startup_calls.append((database, profile))
        or sqlite_store.startup_control_plane_database(
            database, profile, synonym_paths=synonym_paths
        ),
    )
    application, captured = _capture_app_lifespan(module, monkeypatch)

    assert module.build_app() is application
    _start_app_lifespan(application, captured)
    with sqlite3.connect(database_path) as connection:
        tables_before = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall()
    _start_app_lifespan(application, captured)
    _assert_control_plane_database(database_path)
    assert startup_calls == [(database_path, candidate_profile_path)] * 2
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall() == tables_before


def test_source_build_app_rejects_nonempty_schema_zero_before_create_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _reload_main_module(monkeypatch)
    database_path = tmp_path / "incompatible.sqlite3"
    candidate_profile_path = tmp_path / "candidate_profile.yaml"
    _candidate_profile(candidate_profile_path)
    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE preserved (value TEXT NOT NULL)")
    _configure_source_build(module, monkeypatch, database_path, candidate_profile_path)
    application, captured = _capture_app_lifespan(module, monkeypatch)

    assert module.build_app() is application
    with pytest.raises(sqlite_store.DatabaseSchemaIncompatibleError):
        _start_app_lifespan(application, captured)

    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'preserved'"
        ).fetchone() is not None


def test_source_build_app_rejects_newer_schema_without_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _reload_main_module(monkeypatch)
    database_path = tmp_path / "newer.sqlite3"
    candidate_profile_path = tmp_path / "candidate_profile.yaml"
    _candidate_profile(candidate_profile_path)
    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE preserved (value TEXT NOT NULL)")
        connection.execute("PRAGMA user_version = 999")
    _configure_source_build(module, monkeypatch, database_path, candidate_profile_path)
    application, captured = _capture_app_lifespan(module, monkeypatch)

    assert module.build_app() is application
    with pytest.raises(sqlite_store.DatabaseSchemaIncompatibleError):
        _start_app_lifespan(application, captured)

    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 999
        assert connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name = 'preserved'"
        ).fetchone() == ("preserved", "CREATE TABLE preserved (value TEXT NOT NULL)")


def test_source_build_app_propagates_non_openable_database_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _reload_main_module(monkeypatch)
    database_path = tmp_path / "database-directory"
    candidate_profile_path = tmp_path / "candidate_profile.yaml"
    _candidate_profile(candidate_profile_path)
    database_path.mkdir()
    _configure_source_build(module, monkeypatch, database_path, candidate_profile_path)
    application, captured = _capture_app_lifespan(module, monkeypatch)

    assert module.build_app() is application
    with pytest.raises(sqlite3.OperationalError):
        _start_app_lifespan(application, captured)


def test_source_bootstrap_runs_before_create_app_and_uses_configured_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _reload_main_module(monkeypatch)
    database_path = tmp_path / "ordered.sqlite3"
    candidate_profile_path = tmp_path / "configured-profile.yaml"
    _candidate_profile(candidate_profile_path)
    _configure_source_build(module, monkeypatch, database_path, candidate_profile_path)
    calls: list[tuple[str, Path, Path] | str] = []
    application, captured = _capture_app_lifespan(module, monkeypatch)
    monkeypatch.setattr(
        module,
        "startup_control_plane_database",
        lambda database, profile: calls.append(("startup", database, profile)),
    )

    assert module.build_app() is application
    assert calls == []
    _start_app_lifespan(application, captured)
    assert calls == [("startup", database_path, candidate_profile_path)]


def test_local_build_app_bootstraps_fresh_database_after_storage_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _reload_main_module(monkeypatch)
    database_path = tmp_path / "local.sqlite3"
    candidate_profile_path = tmp_path / "candidate_profile.yaml"
    _candidate_profile(candidate_profile_path)
    _configure_source_build(module, monkeypatch, database_path, candidate_profile_path)
    monkeypatch.setenv("FITCV_LOCAL_MODE", "1")
    calls: list[tuple[str, Path, Path] | str] = []
    monkeypatch.setattr(
        "fitcv_cp.local_storage.activate_local_storage",
        lambda: calls.append("activate"),
    )

    application, captured = _capture_app_lifespan(module, monkeypatch)
    monkeypatch.setattr(
        module,
        "startup_control_plane_database",
        lambda database, profile: calls.append(("startup", database, profile))
        or sqlite_store.startup_control_plane_database(database, profile),
    )

    assert not database_path.exists()
    assert module.build_app() is application
    assert calls == ["activate"]
    _start_app_lifespan(application, captured)
    assert calls == ["activate", ("startup", database_path, candidate_profile_path)]
    _assert_control_plane_database(database_path)

def test_local_build_app_applies_packaged_integration_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _reload_main_module(monkeypatch)
    database_path = tmp_path / "local_migrated.sqlite3"
    candidate_profile_path = tmp_path / "candidate_profile.yaml"
    _candidate_profile(candidate_profile_path)
    _configure_source_build(module, monkeypatch, database_path, candidate_profile_path)
    monkeypatch.setenv("FITCV_LOCAL_MODE", "1")

    calls: list[str] = []
    fake_paths = object()

    monkeypatch.setattr(
        "fitcv_cp.local_storage.activate_local_storage",
        lambda: calls.append("activate") or fake_paths,
    )
    monkeypatch.setattr(
        module,
        "startup_control_plane_database",
        lambda _db, _profile: calls.append("startup"),
    )
    monkeypatch.setattr(
        "fitcv_cp.local_storage.migrate_packaged_local_integration_state",
        lambda paths: calls.append(f"migrate:{paths is fake_paths}"),
    )
    application, captured = _capture_app_lifespan(module, monkeypatch)

    assert module.build_app() is application
    assert calls == ["activate"]
    _start_app_lifespan(application, captured)
    assert calls == ["activate", "startup", "migrate:True"]


def test_build_app_lifespan_shares_single_drainer_and_skips_thread_when_sink_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv_cp import reporter

    for key in (
        "FITCV_LANGFUSE_ENABLED",
        "FITCV_LANGFUSE_RICH_IO_ENABLED",
        "FITCV_LANGFUSE_PROJECT_PUBLIC_KEY",
        "FITCV_LANGFUSE_PROJECT_SECRET_KEY",
        "FITCV_LANGFUSE_BASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    reporter._reset_process_delivery_state_after_fork()

    module = _reload_main_module(monkeypatch)
    database_path = tmp_path / "shared-drainer.sqlite3"
    candidate_profile_path = tmp_path / "candidate_profile.yaml"
    _candidate_profile(candidate_profile_path)
    _configure_source_build(module, monkeypatch, database_path, candidate_profile_path)
    application, captured = _capture_app_lifespan(module, monkeypatch)

    assert module.build_app() is application
    owned_loop = application.state.process_event_delivery_loop

    async def exercise_idle_lifespan() -> None:
        async with captured["lifespan"](application):
            assert owned_loop.is_running is False
            assert reporter.get_active_process_event_delivery_loop() is owned_loop
            inline_lease = reporter.acquire_process_event_delivery_loop(limit=20)
            assert inline_lease is not None
            assert inline_lease.loop is owned_loop
            reporter.release_process_event_delivery_loop(inline_lease, final_drain=True)
            assert reporter.get_active_process_event_delivery_loop() is owned_loop

    asyncio.run(exercise_idle_lifespan())
    assert reporter.get_active_process_event_delivery_loop() is None
    reporter._reset_process_delivery_state_after_fork()
