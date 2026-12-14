from __future__ import annotations

import datetime
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from fitcv.reuse_law_engine import build_indexed_reuse_envelope, build_indexed_reuse_key
from fitcv_cp.backend_runtime import BackendRuntime, set_backend_runtime
from fitcv_cp import sqlite_store
from fitcv_cp.models import PipelineRun, RunStatus


def _configure_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A prior test may leave the process-wide runtime pointing at another DB;
    # this module intentionally configures storage through the environment.
    set_backend_runtime(None)
    db_path = tmp_path / "fitcv_cp_reuse.sqlite3"
    profile_path = tmp_path / "candidate-profile.yaml"
    profile_path.write_text("name: Test Candidate\n", encoding="utf-8")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    monkeypatch.setenv("FITCV_CANDIDATE_PROFILE_PATH", str(profile_path))
    sqlite_store.initialize_control_plane_database(db_path, profile_path)
    return db_path


def test_configure_db_clears_a_stale_backend_runtime_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale_path = tmp_path / "stale-runtime.sqlite3"
    set_backend_runtime(BackendRuntime(backend_type="sqlite", sqlite_path=str(stale_path)))

    db_path = _configure_db(tmp_path, monkeypatch)

    assert Path(sqlite_store._local_sqlite_path()) == db_path
    assert not stale_path.exists()


def _make_run(run_id: str, status: RunStatus) -> PipelineRun:
    now = datetime.datetime(2026, 4, 1, 12, 0, tzinfo=datetime.timezone.utc)
    return PipelineRun(
        run_id=run_id,
        run_name=f"Run {run_id}",
        status=status,
        status_detail=status.value,
        triggered_by="test",
        trigger_source="test",
        created_at=now,
        started_at=now,
        finished_at=now if status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED} else None,
        jobs_path="jobs.json",
        config_path="config.yaml",
    )


def _insert_run_job(db_path: Path, run_id: str, run_job_id: str, job_url: str = "https://example.com/job/1") -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT INTO run_jobs (
                run_job_id, run_id, source_index, source_fingerprint,
                source_snapshot_json, source_url, title, current_stage_id
            ) VALUES (?, ?, 0, ?, '{}', ?, 'Data Engineer', 'cv-generation')""",
            (run_job_id, run_id, f"src-{run_job_id}", job_url),
        )
        conn.commit()


def _insert_cv_version(
    *,
    version_id: str,
    run_id: str,
    run_job_id: str,
    fingerprint: str | None,
    candidate_identity: str | None,
    config_fingerprint: str | None,
    policy_fingerprint: str | None,
    scope: str | None,
    generation_status: str = "generated",
    submission_clearance: str = "eligible",
    cv_markdown: str = "# Candidate\n## Experience\nBuilt data pipelines.",
    generated_at: str = "2026-04-01T12:05:00+00:00",
) -> None:
    key = (
        build_indexed_reuse_key(
            stage="cv_generation",
            input_fingerprint=fingerprint,
            candidate_identity=candidate_identity,
            config_fingerprint=config_fingerprint,
            policy_fingerprint=policy_fingerprint,
            scope=scope,
        )
        if fingerprint and candidate_identity and config_fingerprint and policy_fingerprint and scope
        else None
    )
    snapshot = (
        {"reuse_identity": build_indexed_reuse_envelope(key)}
        if key is not None
        else (
            {
                "reuse_identity": {
                    k: v
                    for k, v in {
                        "stage": "cv_generation",
                        "input_fingerprint": fingerprint,
                        "candidate_identity": candidate_identity,
                        "config_fingerprint": config_fingerprint,
                        "policy_fingerprint": policy_fingerprint,
                        "scope": scope,
                    }.items()
                    if v is not None
                }
            }
            if any(x is not None for x in (policy_fingerprint, scope))
            else None
        )
    )
    sqlite_store.insert_cv_version_row(
        {
            "version_id": version_id,
            "run_id": run_id,
            "run_job_id": run_job_id,
            "job_url": "https://example.com/job/1",
            "fit_classification": "strong",
            "generated_at": generated_at,
            "generation_status": generation_status,
            "submission_clearance": submission_clearance,
            "cv_generation_model": "test-model",
            "cv_prompt_version": "v1",
            "cv_markdown": cv_markdown,
            "cv_generation_input_fingerprint": fingerprint,
            "cv_generation_reuse_status": "fresh_compute",
            "source_profile_revision": candidate_identity,
            "source_settings_revision": config_fingerprint,
            "input_snapshot_json": snapshot,
            "input_checksum": key.reuse_key if key is not None else None,
        }
    )


def test_schema_creates_reuse_indexes_and_lookup_uses_index_with_zero_ddl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _configure_db(tmp_path, monkeypatch)
    with sqlite3.connect(db_path) as conn:
        cv_indexes = {row[1] for row in conn.execute("PRAGMA index_list(cv_versions)").fetchall()}
        stage_indexes = {row[1] for row in conn.execute("PRAGMA index_list(stage_reuse_entries)").fetchall()}
        assert "ix_cv_versions_reuse_fingerprint" in cv_indexes
        assert "ix_stage_reuse_entries_lookup" in stage_indexes

        cv_plan = " ".join(
            str(row[3])
            for row in conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT version_id
                FROM cv_versions
                WHERE cv_generation_input_fingerprint = 'fp-1'
                  AND generation_status = 'generated'
                  AND submission_clearance = 'eligible'
                ORDER BY generated_at DESC
                LIMIT 1
                """
            ).fetchall()
        )
        assert "ix_cv_versions_reuse_fingerprint" in cv_plan

        stage_plan = " ".join(
            str(row[3])
            for row in conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT reuse_key
                FROM stage_reuse_entries
                WHERE stage_id = 'ranking_ai_score'
                  AND input_fingerprint = 'fp-1'
                  AND result_status = 'valid'
                ORDER BY updated_at DESC
                LIMIT 1
                """
            ).fetchall()
        )
        assert "ix_stage_reuse_entries_lookup" in stage_plan

    statements: list[str] = []
    original_connect = sqlite_store.sqlite3.connect

    def traced_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = original_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite_store.sqlite3, "connect", traced_connect)
    assert sqlite_store.lookup_reusable_cv_versions(["fp-missing"], require_identity_match=True) == {}
    assert (
        sqlite_store.lookup_reusable_stage_results(
            "ranking_ai_score",
            ["fp-missing"],
            candidate_identity="cand-1",
            config_fingerprint="cfg-1",
            policy_fingerprint="pol-1",
            source_scope="succeeded_only",
        )
        == {}
    )
    upper = [stmt.lstrip().upper() for stmt in statements]
    assert not any(stmt.startswith(("CREATE", "ALTER", "DROP")) for stmt in upper)


def test_lookup_reusable_cv_versions_exact_hit_and_all_identity_or_eligibility_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _configure_db(tmp_path, monkeypatch)
    for rid, status in (
        ("run-ok", RunStatus.SUCCEEDED),
        ("run-ckpt", RunStatus.AWAITING_CONTINUE),
        ("run-failed", RunStatus.FAILED),
        ("run-running", RunStatus.RUNNING),
    ):
        sqlite_store.insert_run(_make_run(rid, status))
        _insert_run_job(db_path, rid, f"rj-{rid}")

    _insert_cv_version(
        version_id="cv-hit",
        run_id="run-ok",
        run_job_id="rj-run-ok",
        fingerprint="fp-exact",
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        scope="succeeded",
        generated_at="2026-04-01T12:01:00+00:00",
    )
    # Newer ineligible / out-of-scope versions with same fingerprint must never shadow cv-hit.
    _insert_cv_version(
        version_id="cv-failed-run",
        run_id="run-failed",
        run_job_id="rj-run-failed",
        fingerprint="fp-exact",
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        scope="succeeded",
        generated_at="2026-04-01T12:02:00+00:00",
    )
    _insert_cv_version(
        version_id="cv-running-run",
        run_id="run-running",
        run_job_id="rj-run-running",
        fingerprint="fp-exact",
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        scope="succeeded",
        generated_at="2026-04-01T12:03:00+00:00",
    )
    _insert_cv_version(
        version_id="cv-blocked",
        run_id="run-ok",
        run_job_id="rj-run-ok",
        fingerprint="fp-exact",
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        scope="succeeded",
        submission_clearance="blocked",
        generated_at="2026-04-01T12:04:00+00:00",
    )
    _insert_cv_version(
        version_id="cv-review-req",
        run_id="run-ok",
        run_job_id="rj-run-ok",
        fingerprint="fp-exact",
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        scope="succeeded",
        generation_status="review_required",
        generated_at="2026-04-01T12:05:00+00:00",
    )
    _insert_cv_version(
        version_id="cv-ckpt",
        run_id="run-ckpt",
        run_job_id="rj-run-ckpt",
        fingerprint="fp-ckpt",
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        scope="checkpointed",
    )
    _insert_cv_version(
        version_id="cv-legacy-incomplete",
        run_id="run-ok",
        run_job_id="rj-run-ok",
        fingerprint="fp-legacy",
        candidate_identity="cand-1",
        config_fingerprint=None,
        policy_fingerprint=None,
        scope=None,
    )
    _insert_cv_version(
        version_id="cv-null-fp",
        run_id="run-ok",
        run_job_id="rj-run-ok",
        fingerprint=None,
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        scope="succeeded",
    )

    hit = sqlite_store.lookup_reusable_cv_versions(
        ["fp-exact"],
        limit=1,
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        source_scope="succeeded_only",
        require_identity_match=True,
    )
    assert list(hit) == ["fp-exact"]
    assert hit["fp-exact"]["version_id"] == "cv-hit"

    # Mismatched dimensions -> cache miss
    for overrides in (
        {"fingerprints": ["fp-other"]},
        {"fingerprints": [""]},
        {"candidate_identity": "cand-2"},
        {"candidate_identity": ""},
        {"config_fingerprint": "cfg-2"},
        {"config_fingerprint": ""},
        {"policy_fingerprint": "pol-2"},
        {"policy_fingerprint": ""},
        {"source_scope": ""},
        {"source_scope": "invalid_scope"},
    ):
        kwargs: dict[str, Any] = {
            "fingerprints": ["fp-exact"],
            "limit": 1,
            "candidate_identity": "cand-1",
            "config_fingerprint": "cfg-1",
            "policy_fingerprint": "pol-1",
            "source_scope": "succeeded_only",
            "require_identity_match": True,
        }
        kwargs.update(overrides)
        fps = kwargs.pop("fingerprints")
        assert sqlite_store.lookup_reusable_cv_versions(fps, **kwargs) == {}

    # Checkpointed run is miss for succeeded_only, hit for succeeded_or_checkpointed
    assert (
        sqlite_store.lookup_reusable_cv_versions(
            ["fp-ckpt"],
            limit=1,
            candidate_identity="cand-1",
            config_fingerprint="cfg-1",
            policy_fingerprint="pol-1",
            source_scope="succeeded_only",
            require_identity_match=True,
        )
        == {}
    )
    ckpt_hit = sqlite_store.lookup_reusable_cv_versions(
        ["fp-ckpt"],
        limit=1,
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        source_scope="succeeded_or_checkpointed",
        require_identity_match=True,
    )
    assert ckpt_hit["fp-ckpt"]["version_id"] == "cv-ckpt"

    # Legacy incomplete row remains a cache miss under authoritative identity check
    assert (
        sqlite_store.lookup_reusable_cv_versions(
            ["fp-legacy"],
            limit=1,
            candidate_identity="cand-1",
            config_fingerprint="cfg-1",
            policy_fingerprint="pol-1",
            source_scope="succeeded_or_checkpointed",
            require_identity_match=True,
        )
        == {}
    )


def test_lookup_reusable_cv_versions_tolerates_legacy_minimal_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "legacy_minimal.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE cv_versions (version_id TEXT PRIMARY KEY, cv_generation_input_fingerprint TEXT)")
        conn.execute("INSERT INTO cv_versions VALUES ('v-legacy', 'fp-1')")
        conn.commit()
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    assert sqlite_store.lookup_reusable_cv_versions(["fp-1"]) == {}


def test_store_and_lookup_reusable_stage_results_enforces_all_five_dimensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    sqlite_store.insert_run(_make_run("run-ok", RunStatus.SUCCEEDED))
    sqlite_store.insert_run(_make_run("run-ckpt", RunStatus.AWAITING_CONTINUE))
    sqlite_store.insert_run(_make_run("run-fail", RunStatus.FAILED))

    stored = sqlite_store.store_reusable_stage_entries(
        [
            {
                "stage_id": "ranking_ai_score",
                "input_fingerprint": "fp-1",
                "candidate_identity": "cand-1",
                "config_fingerprint": "cfg-1",
                "policy_fingerprint": "pol-1",
                "scope": "succeeded",
                "source_run_id": "run-ok",
                "result_status": "valid",
                "payload": {"job_url": "https://example.com/1", "ai_score": 0.91},
            },
            {
                "stage_id": "ranking_ai_score",
                "input_fingerprint": "fp-ckpt",
                "candidate_identity": "cand-1",
                "config_fingerprint": "cfg-1",
                "policy_fingerprint": "pol-1",
                "scope": "checkpointed",
                "source_run_id": "run-ckpt",
                "result_status": "valid",
                "payload": {"job_url": "https://example.com/2", "ai_score": 0.77},
            },
            {
                "stage_id": "ranking_ai_score",
                "input_fingerprint": "fp-fail-run",
                "candidate_identity": "cand-1",
                "config_fingerprint": "cfg-1",
                "policy_fingerprint": "pol-1",
                "scope": "succeeded",
                "source_run_id": "run-fail",
                "result_status": "valid",
                "payload": {"job_url": "https://example.com/3", "ai_score": 0.66},
            },
            # Incomplete entries must be ignored on write
            {
                "stage_id": "ranking_ai_score",
                "input_fingerprint": "fp-missing-cand",
                "candidate_identity": "",
                "config_fingerprint": "cfg-1",
                "policy_fingerprint": "pol-1",
                "scope": "succeeded",
                "payload": {"job_url": "https://example.com/4", "ai_score": 0.5},
            },
        ]
    )
    assert stored == 3

    hit = sqlite_store.lookup_reusable_stage_results(
        "ranking_ai_score",
        ["fp-1"],
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        source_scope="succeeded_only",
    )
    assert hit["fp-1"]["payload"]["ai_score"] == 0.91

    # Failed run is always a miss
    assert (
        sqlite_store.lookup_reusable_stage_results(
            "ranking_ai_score",
            ["fp-fail-run"],
            candidate_identity="cand-1",
            config_fingerprint="cfg-1",
            policy_fingerprint="pol-1",
            source_scope="succeeded_or_checkpointed",
        )
        == {}
    )

    # Checkpointed run is miss for succeeded_only, hit for succeeded_or_checkpointed
    assert (
        sqlite_store.lookup_reusable_stage_results(
            "ranking_ai_score",
            ["fp-ckpt"],
            candidate_identity="cand-1",
            config_fingerprint="cfg-1",
            policy_fingerprint="pol-1",
            source_scope="succeeded_only",
        )
        == {}
    )
    assert (
        sqlite_store.lookup_reusable_stage_results(
            "ranking_ai_score",
            ["fp-ckpt"],
            candidate_identity="cand-1",
            config_fingerprint="cfg-1",
            policy_fingerprint="pol-1",
            source_scope="succeeded_or_checkpointed",
        )["fp-ckpt"]["payload"]["ai_score"]
        == 0.77
    )

    # Any missing or mismatched identity dimension is a miss
    for overrides in (
        {"input_fingerprints": ["fp-other"]},
        {"input_fingerprints": [""]},
        {"candidate_identity": "cand-2"},
        {"candidate_identity": ""},
        {"config_fingerprint": "cfg-2"},
        {"config_fingerprint": ""},
        {"policy_fingerprint": "pol-2"},
        {"policy_fingerprint": ""},
        {"source_scope": ""},
        {"source_scope": "unknown"},
    ):
        params: dict[str, Any] = {
            "stage_id": "ranking_ai_score",
            "input_fingerprints": ["fp-1"],
            "candidate_identity": "cand-1",
            "config_fingerprint": "cfg-1",
            "policy_fingerprint": "pol-1",
            "source_scope": "succeeded_only",
        }
        params.update(overrides)
        fps = params.pop("input_fingerprints")
        sid = params.pop("stage_id")
        assert sqlite_store.lookup_reusable_stage_results(sid, fps, **params) == {}


def test_lookup_reusable_stage_results_batches_and_obeys_query_connection_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import math

    _configure_db(tmp_path, monkeypatch)
    sqlite_store.insert_run(_make_run("run-batch-ok", RunStatus.SUCCEEDED))
    n_total = 13
    batch_size = 4
    fps = [f"fp-batch-{idx:02d}" for idx in range(n_total)]
    # Store mixed hits (even indices), plus a stale-identity entry for odd index 1
    entries = []
    for idx, fp in enumerate(fps):
        if idx % 2 == 0:
            entries.append(
                {
                    "stage_id": "ranking_ai_score",
                    "input_fingerprint": fp,
                    "candidate_identity": "cand-1",
                    "config_fingerprint": "cfg-1",
                    "policy_fingerprint": "pol-1",
                    "scope": "succeeded",
                    "source_run_id": "run-batch-ok",
                    "result_status": "valid",
                    "payload": {"job_url": f"https://example.com/{idx}", "ai_score": 0.5 + (idx * 0.01)},
                }
            )
    entries.append(
        {
            "stage_id": "ranking_ai_score",
            "input_fingerprint": fps[1],
            "candidate_identity": "cand-other",
            "config_fingerprint": "cfg-1",
            "policy_fingerprint": "pol-1",
            "scope": "succeeded",
            "source_run_id": "run-batch-ok",
            "result_status": "valid",
            "payload": {"job_url": "https://example.com/1", "ai_score": 0.99},
        }
    )
    sqlite_store.store_reusable_stage_entries(entries)

    connections_opened = 0
    statements: list[str] = []
    original_connect = sqlite_store.sqlite3.connect

    def traced_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        nonlocal connections_opened
        connections_opened += 1
        conn = original_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite_store.sqlite3, "connect", traced_connect)

    # Mixed hit/miss
    mixed = sqlite_store.lookup_reusable_stage_results(
        "ranking_ai_score",
        fps,
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        source_scope="succeeded_only",
        batch_size=batch_size,
    )
    assert set(mixed) == {fp for idx, fp in enumerate(fps) if idx % 2 == 0}
    assert connections_opened == 1
    indexed_queries = [s for s in statements if "FROM stage_reuse_entries" in s]
    fixed_queries = [s for s in statements if "FROM sqlite_master" in s]
    assert len(indexed_queries) <= math.ceil(n_total / batch_size)
    assert len(fixed_queries) <= sqlite_store.RANKING_REUSE_FIXED_QUERY_OVERHEAD

    # All-miss batch
    connections_opened = 0
    statements.clear()
    miss_fps = [f"fp-miss-{idx:02d}" for idx in range(n_total)]
    misses = sqlite_store.lookup_reusable_stage_results(
        "ranking_ai_score",
        miss_fps,
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        source_scope="succeeded_only",
        batch_size=batch_size,
    )
    assert misses == {}
    assert connections_opened == 1
    indexed_queries = [s for s in statements if "FROM stage_reuse_entries" in s]
    fixed_queries = [s for s in statements if "FROM sqlite_master" in s]
    assert len(indexed_queries) == math.ceil(n_total / batch_size)
    assert len(fixed_queries) <= sqlite_store.RANKING_REUSE_FIXED_QUERY_OVERHEAD


def test_ranking_lookup_returns_all_requested_fingerprints_above_legacy_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    sqlite_store.insert_run(_make_run("run-large-ranking", RunStatus.SUCCEEDED))
    fingerprints = [f"fp-large-{index}" for index in range(1001)]
    assert sqlite_store.store_reusable_stage_entries(
        [
            {
                "stage_id": "ranking_ai_score",
                "input_fingerprint": fingerprint,
                "candidate_identity": "cand-large",
                "config_fingerprint": "cfg-large",
                "policy_fingerprint": "pol-large",
                "scope": "succeeded",
                "source_run_id": "run-large-ranking",
                "result_status": "valid",
                "payload": {"ai_score": index / 1001},
            }
            for index, fingerprint in enumerate(fingerprints)
        ]
    ) == len(fingerprints)

    matches = sqlite_store.lookup_reusable_stage_results(
        "ranking_ai_score",
        fingerprints,
        candidate_identity="cand-large",
        config_fingerprint="cfg-large",
        policy_fingerprint="pol-large",
        source_scope="succeeded_only",
        limit=2000,
    )
    assert set(matches) == set(fingerprints)


def test_reuse_write_does_not_run_runtime_ddl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    sqlite_store.insert_run(_make_run("run-no-reuse-ddl", RunStatus.SUCCEEDED))
    statements: list[str] = []
    original_connect = sqlite_store.sqlite3.connect

    def traced_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = original_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite_store.sqlite3, "connect", traced_connect)
    stored = sqlite_store.store_reusable_stage_entries(
        [
            {
                "stage_id": "ranking_ai_score",
                "input_fingerprint": "fp-no-ddl",
                "candidate_identity": "cand-1",
                "config_fingerprint": "cfg-1",
                "policy_fingerprint": "pol-1",
                "scope": "succeeded",
                "source_run_id": "run-no-reuse-ddl",
                "payload": {"ai_score": 0.9},
            }
        ]
    )
    assert stored == 1
    assert not any(
        statement.lstrip().upper().startswith(("CREATE", "ALTER", "DROP"))
        for statement in statements
    )
