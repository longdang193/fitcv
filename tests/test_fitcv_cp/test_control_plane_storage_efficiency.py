from __future__ import annotations

import ast
import datetime
import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from fitcv_cp import sqlite_store
from fitcv_cp.app import create_app
from fitcv_cp.models import PipelineRun, RunStatus, build_process_event


DDL_PREFIXES = ("CREATE ", "ALTER ", "DROP ", "PRAGMA USER_VERSION =")


def _configure_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "control-plane.db"
    profile_path = tmp_path / "candidate-profile.yaml"
    profile_path.write_text("name: Test Candidate\n", encoding="utf-8")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    monkeypatch.setenv("FITCV_CANDIDATE_PROFILE_PATH", str(profile_path))
    sqlite_store.initialize_control_plane_database(db_path, profile_path)
    return db_path


def _make_run(
    run_id: str,
    *,
    status: RunStatus = RunStatus.QUEUED,
    archived_at: datetime.datetime | None = None,
    large_compat_pad: str = "",
) -> PipelineRun:
    now = datetime.datetime(2026, 4, 1, 12, 0, tzinfo=datetime.timezone.utc)
    return PipelineRun(
        run_id=run_id,
        run_name=f"Run {run_id}",
        status=status,
        created_at=now,
        triggered_by="tester",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path="config.yaml",
        archived_at=archived_at,
        jobs_input_json=json.dumps([{"title": "Backend Engineer", "job_url": f"https://example.com/{run_id}"}]),
        settings_used_json=json.dumps({"pad": large_compat_pad}) if large_compat_pad else json.dumps({"mode": "strict"}),
        cv_generation_debug_json=json.dumps({"debug_pad": large_compat_pad}) if large_compat_pad else None,
        synonym_proposals_json=json.dumps({"proposals": [{"term": "py", "canonical": "python"}]}),
        effective_settings_json=json.dumps({"limit": 10}),
        stage_transition_artifacts_json=json.dumps({"stages": {"enrichment": {"status": "completed"}}}),
        total_jobs=2,
        passed_filter=1,
        rejected_jobs=1,
        cvs_generated=0,
    )


def _trace_statements(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    statements: list[str] = []
    original_connect = sqlite_store.sqlite3.connect

    def traced_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = original_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite_store.sqlite3, "connect", traced_connect)
    return statements


def test_sqlite_store_has_no_shadowed_top_level_definitions() -> None:
    source = Path(sqlite_store.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    seen: dict[str, list[int]] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            seen.setdefault(node.name, []).append(node.lineno)
    duplicates = {name: lines for name, lines in seen.items() if len(lines) > 1}
    assert duplicates == {}


def test_routine_process_events_and_cv_reuse_lookup_execute_zero_ddl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-zero-ddl", status=RunStatus.RUNNING)
    sqlite_store.insert_run(run)

    statements = _trace_statements(monkeypatch)

    event = build_process_event(
        process_type="pipeline",
        process_id=run.run_id,
        operation="stage_start",
        state="started",
        level="info",
        message="Started stage",
    )
    sqlite_store.append_process_event(event)
    reusable = sqlite_store.lookup_reusable_cv_versions(["missing-fingerprint"])
    assert reusable == {}
    sqlite_store.update_run_checkpoint(
        run.run_id,
        checkpoint_status="running",
        next_stage="scoring",
        last_completed_stage="filtering",
        completed_stages=["enrichment", "filtering"],
        checkpoint_payload_json=json.dumps({"stage": "filtering"}),
    )
    sqlite_store.update_run_status(run.run_id, RunStatus.RUNNING, progress_completed=2, progress_total=5)
    sqlite_store.persist_pipeline_snapshot(
        run.run_id,
        {"total_jobs": 2, "passed_filter": 1, "rejected_jobs": 1, "completed_stages": ["filtering"]},
        run_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 4, 1, 12, 5, tzinfo=datetime.timezone.utc),
    )

    upper = [stmt.lstrip().upper() for stmt in statements]
    assert not any(stmt.startswith(DDL_PREFIXES) for stmt in upper)
    assert db_path.exists()


def test_lookup_reusable_cv_versions_tolerates_unbootstrapped_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "missing.db"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    assert sqlite_store.lookup_reusable_cv_versions(["abc"]) == {}
    assert not db_path.exists()

    empty_db = tmp_path / "empty.db"
    sqlite3.connect(empty_db).close()
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(empty_db))
    assert sqlite_store.lookup_reusable_cv_versions(["abc"]) == {}


def test_lightweight_run_summaries_and_active_checks_avoid_compatibility_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    pad = "X" * 2048
    active_run = _make_run("run-summary-active", status=RunStatus.AWAITING_CONTINUE, large_compat_pad=pad)
    done_run = _make_run("run-summary-done", status=RunStatus.SUCCEEDED, large_compat_pad=pad)
    archived_run = _make_run(
        "run-summary-archived",
        status=RunStatus.FAILED,
        archived_at=datetime.datetime(2026, 4, 2, 12, 0, tzinfo=datetime.timezone.utc),
        large_compat_pad=pad,
    )
    for item in (active_run, done_run, archived_run):
        sqlite_store.insert_run(item)

    statements = _trace_statements(monkeypatch)
    assert sqlite_store.has_active_runs() is True
    assert sqlite_store.list_active_run_ids() == ["run-summary-active"]
    assert sqlite_store.list_active_run_ids(include_archived=True) == ["run-summary-active"]

    summary = sqlite_store.get_run_summary("run-summary-active")
    assert summary is not None
    assert summary["run_id"] == "run-summary-active"
    assert summary["backend_status"] == RunStatus.AWAITING_CONTINUE.value
    assert summary["counts"]["total"] == 1

    summaries = sqlite_store.list_run_summaries(limit=10)
    assert {item["run_id"] for item in summaries} == {"run-summary-active", "run-summary-done"}

    compat_omitted = sqlite_store.list_runs(limit=10, include_compatibility=False)
    assert all(item.cv_generation_debug_json is None for item in compat_omitted)
    assert all(item.stage_transition_artifacts_json is None for item in compat_omitted)

    select_queries = [stmt for stmt in statements if "FROM pipeline_runs" in stmt]
    assert select_queries
    assert all("compatibility_json" not in stmt for stmt in select_queries)

    full_runs = sqlite_store.list_runs(limit=10, include_compatibility=True)
    by_id = {item.run_id: item for item in full_runs}
    assert json.loads(by_id["run-summary-active"].cv_generation_debug_json or "{}")["debug_pad"] == pad
    assert sqlite_store.get_run("run-summary-active").synonym_proposals_json is not None


def test_events_endpoint_skips_delivery_and_conflict_row_hydration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-bounded-events", status=RunStatus.RUNNING)
    sqlite_store.insert_run(run)

    events = [
        build_process_event(
            process_type="pipeline",
            process_id=run.run_id,
            operation=f"op_{idx}",
            state="succeeded",
            level="info",
            message=f"Event {idx}",
            recorded_at=datetime.datetime(2026, 4, 1, 12, 0, idx, tzinfo=datetime.timezone.utc),
        )
        for idx in range(3)
    ]
    for ev in events:
        sqlite_store.append_process_event(ev)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute("CREATE TABLE process_event_deliveries (event_id TEXT, sink TEXT, status TEXT)")
        conn.executemany("INSERT INTO process_event_deliveries VALUES (?, 'ui', 'pending')", [(ev.event_id,) for ev in events])
        conn.commit()

    journal_dir = sqlite_store._process_event_journal_dir("pipeline", run.run_id)
    conflict_dir = journal_dir / "_conflicts"
    journal_dir.mkdir(parents=True, exist_ok=True)
    conflict_dir.mkdir(parents=True, exist_ok=True)
    unrecovered = build_process_event(
        process_type="pipeline",
        process_id=run.run_id,
        operation="op_pending",
        state="started",
        level="info",
        message="Unrecovered journal event",
        recorded_at=datetime.datetime(2026, 4, 1, 12, 1, tzinfo=datetime.timezone.utc),
    )
    sqlite_store._write_process_event_journal(unrecovered)
    (conflict_dir / "conflict.json").write_text(
        json.dumps(
            {
                "conflict_id": "conf-1",
                "process_type": "pipeline",
                "process_id": run.run_id,
                "event_id": unrecovered.event_id,
                "reason": "fingerprint_mismatch",
                "evidence_json": "{}",
                "recorded_at": "2026-04-01T12:01:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    # Direct store call still preserves default full compatibility shape.
    full = sqlite_store.get_process_events("pipeline", run.run_id, limit=2)
    assert full["deliveries"]
    assert len(full["integrity_conflicts"]) == 1
    assert full["integrity_conflict_count"] == 1
    assert full["pending_recovery_count"] == 1
    assert full["total_count"] == 4

    statements = _trace_statements(monkeypatch)
    app = create_app(redis_url="redis://localhost:6379/0")
    client = TestClient(app)
    resp = client.get(f"/runs/{run.run_id}/events", params={"limit": 2, "direction": "before"})
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["data"]) == 2
    assert body["meta"]["total_count"] == 4
    assert body["meta"]["pending_recovery_count"] == 1
    assert body["meta"]["integrity_conflicts"] == 1
    assert body["meta"]["has_more_before"] is True
    assert body["meta"]["before_cursor"] is not None

    assert not any("process_event_deliveries" in stmt for stmt in statements)
    assert any("COUNT(*) FROM process_event_integrity_conflicts" in stmt for stmt in statements)
    assert not any(
        "SELECT * FROM process_event_integrity_conflicts" in stmt for stmt in statements
    )


def test_recover_all_process_event_journals_ignores_disappearing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    valid = build_process_event(
        process_type="pipeline",
        process_id="run-recover-vanish",
        operation="stage_done",
        state="succeeded",
        level="info",
        message="Recovered",
    )
    sqlite_store._write_process_event_journal(valid)

    racing = build_process_event(
        process_type="pipeline",
        process_id="run-vanishing-midscan",
        operation="stage_done",
        state="succeeded",
        level="info",
        message="Disappears mid-scan",
    )
    sqlite_store._write_process_event_journal(racing)
    racing_path = sqlite_store._process_event_journal_file(racing)

    original_read_text = Path.read_text

    def racing_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self == racing_path:
            raise FileNotFoundError(self)
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", racing_read_text)

    summary = sqlite_store.recover_all_process_event_journals()
    assert summary["recovered"] >= 1
    recovered = sqlite_store.get_process_events("pipeline", "run-recover-vanish")
    assert [item.event_id for item in recovered["events"]] == [valid.event_id]


def test_narrow_lifecycle_writes_preserve_compatibility_json_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-narrow-writes", status=RunStatus.QUEUED)
    run.results_export_json = json.dumps({"csv": "preserved"})
    sqlite_store.insert_run(run)

    statements = _trace_statements(monkeypatch)
    assert sqlite_store.update_run_queue_job_id(
        run.run_id, "rq-1", orchestration_backend="rq", orchestration_run_id="rq-1"
    )["persistence_status"] == "persisted"
    assert sqlite_store.update_run_orchestration_binding(
        run.run_id, queue_job_id="rq-2", orchestration_backend="prefect", orchestration_run_id="pf-2"
    )["persistence_status"] == "persisted"
    assert sqlite_store.update_run_status(
        run.run_id, RunStatus.RUNNING, progress_completed=1, progress_total=5
    )["persistence_status"] == "persisted"
    assert sqlite_store.update_run_cv_generation_debug(
        run.run_id, json.dumps({"generated_count": 2})
    )["persistence_status"] == "persisted"
    assert sqlite_store.update_run_checkpoint(
        run.run_id,
        checkpoint_status="running",
        next_stage="cv-generation",
        last_completed_stage="scoring",
        completed_stages=["enrichment", "filtering", "scoring"],
        checkpoint_payload_json=json.dumps({"phase": "cv"}),
    )["persistence_status"] == "persisted"
    assert sqlite_store.update_run_status(
        run.run_id, RunStatus.SUCCEEDED, progress_completed=5, progress_total=5
    )["persistence_status"] == "persisted"
    sqlite_store.archive_run(run.run_id, "admin")
    assert sqlite_store.get_run_summary(run.run_id)["archived_at"] is not None
    sqlite_store.unarchive_run(run.run_id)
    assert sqlite_store.get_run_summary(run.run_id)["archived_at"] is None

    pipeline_updates = [
        stmt for stmt in statements if stmt.lstrip().upper().startswith("UPDATE PIPELINE_RUNS")
    ]
    assert pipeline_updates
    # Verify status, queue binding, archive, and unarchive SQL statements never rewrote compatibility_json.
    non_compat_updates = [
        stmt for stmt in pipeline_updates if "SET compatibility_json" not in stmt
    ]
    assert len(non_compat_updates) >= 5

    loaded = sqlite_store.get_run(run.run_id)
    assert loaded.queue_job_id == "rq-2"
    assert loaded.orchestration_backend == "prefect"
    assert json.loads(loaded.results_export_json or "{}") == {"csv": "preserved"}
    assert json.loads(loaded.cv_generation_debug_json or "{}") == {"generated_count": 2}
    assert json.loads(loaded.synonym_proposals_json or "{}")["proposals"][0]["canonical"] == "python"
    assert json.loads(loaded.checkpoint_payload_json or "{}") == {"phase": "cv"}
    assert db_path.exists()


def test_job_result_aggregates_and_revision_track_result_replacements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-result-revision", status=RunStatus.RUNNING)
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "byte_length": len(run.jobs_input_json or ""),
            "sha256": "abc",
            "jobs_snapshot_json": run.jobs_input_json or "[]",
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
            "settings_revision": "rev-1",
            "settings_snapshot_json": run.settings_used_json or "{}",
        },
        jobs=[
            {"title": "Backend Engineer", "job_url": "https://example.com/1"},
            {"title": "Platform Engineer", "job_url": "https://example.com/2"},
        ],
    )

    initial = sqlite_store.get_run_summary(run.run_id)
    assert initial is not None
    initial_revision = initial["job_result_revision"]
    sqlite_store.update_run_effective_settings(run.run_id, json.dumps({"limit": 20}))
    assert sqlite_store.get_run_summary(run.run_id)["job_result_revision"] == initial_revision

    def replace_results(first_passed: bool) -> None:
        sqlite_store.replace_filter_results(
            run.run_id,
            [
                {
                    "job_url": "https://example.com/1",
                    "passed": first_passed,
                    "reasons": ["changed"],
                },
                {
                    "job_url": "https://example.com/2",
                    "passed": True,
                    "reasons": [],
                },
            ],
        )

    replace_results(True)
    first_revision = sqlite_store.get_run_summary(run.run_id)["job_result_revision"]
    replace_results(False)
    second_revision = sqlite_store.get_run_summary(run.run_id)["job_result_revision"]
    assert second_revision > first_revision

    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        run_job_ids = [
            str(row[0])
            for row in conn.execute(
                "SELECT run_job_id FROM run_jobs WHERE run_id=? ORDER BY source_index",
                (run.run_id,),
            )
        ]
    generated = sqlite_store.reserve_cv_regeneration(
        run_job_ids[0],
        version_id="cv-generated-parity",
        idempotency_key="cv-generated-parity-key",
        action_id="cv-generated-parity-action",
        input_snapshot={"test": "mixed aggregate parity"},
    )
    sqlite_store.update_cv_version(
        generated["version_id"], generation_status="generated", content=b"generated cv"
    )
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        conn.execute(
            """INSERT INTO run_job_stage_results (
                   run_job_id, stage_id, status, outcome_code, evidence_json
               ) VALUES (?, 'cv-analysis', 'passed', 'legacy-analysis', '{}')""",
            (run_job_ids[1],),
        )
        sqlite_store._refresh_run_job_result_aggregates_in_conn(
            conn, run.run_id, run_job_ids=[run_job_ids[1]]
        )
        aggregate = conn.execute(
            "SELECT cv_outcomes_json FROM run_job_result_aggregates WHERE run_id=?",
            (run.run_id,),
        ).fetchone()
        mixed_cv_outcomes = json.loads(aggregate[0])
        assert mixed_cv_outcomes == sqlite_store._cv_outcome_totals_sql(conn, run.run_id)
        batched = sqlite_store._run_job_result_contributions(conn, run.run_id, run_job_ids)
        legacy = {
            job_id: sqlite_store._run_job_result_contribution(conn, run.run_id, job_id)
            for job_id in run_job_ids
        }
        assert batched == legacy
        assert mixed_cv_outcomes["accepted"] == 1
        assert mixed_cv_outcomes["analysis_only"] == 1
        mixed_revision = int(
            conn.execute(
                "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?",
                (run.run_id,),
            ).fetchone()[0]
        )
        sqlite_store._refresh_run_job_result_aggregates_in_conn(
            conn, run.run_id, run_job_ids=run_job_ids
        )
        assert int(
            conn.execute(
                "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?",
                (run.run_id,),
            ).fetchone()[0]
        ) == mixed_revision
    second_revision = mixed_revision

    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        aggregate = conn.execute(
            "SELECT stage_totals_json, cv_outcomes_json FROM run_job_result_aggregates WHERE run_id=?",
            (run.run_id,),
        ).fetchone()
        assert aggregate is not None
        stage_totals = json.loads(aggregate[0])
        cv_outcomes = json.loads(aggregate[1])
        assert stage_totals["screening"] == {"passed": 1, "rejected": 1}
        assert cv_outcomes == sqlite_store._cv_outcome_totals_sql(conn, run.run_id)

    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        conn.execute("DELETE FROM run_job_result_aggregates WHERE run_id=?", (run.run_id,))
    sqlite_store.initialize_control_plane_database(
        tmp_path / "control-plane.db", tmp_path / "candidate-profile.yaml"
    )
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        backfilled = conn.execute(
            "SELECT stage_totals_json, cv_outcomes_json FROM run_job_result_aggregates WHERE run_id=?",
            (run.run_id,),
        ).fetchone()
        assert backfilled is not None
        assert json.loads(backfilled[0]) == stage_totals
        assert json.loads(backfilled[1]) == cv_outcomes
    assert sqlite_store.get_run_summary(run.run_id)["job_result_revision"] == second_revision

    client = TestClient(create_app(redis_url="redis://localhost:6379/0"))
    run_detail = client.get(f"/runs/{run.run_id}").json()["data"]
    jobs_page = client.get(f"/runs/{run.run_id}/jobs").json()["meta"]
    assert run_detail["job_result_revision"] == second_revision
    assert jobs_page["job_result_revision"] == second_revision


def test_single_job_cv_mutation_refreshes_only_that_job_contribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-single-job-aggregate", status=RunStatus.RUNNING)
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "byte_length": len(run.jobs_input_json or ""),
            "sha256": "abc",
            "jobs_snapshot_json": run.jobs_input_json or "[]",
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
            "settings_revision": "rev-1",
            "settings_snapshot_json": run.settings_used_json or "{}",
        },
        jobs=[
            {"title": f"Engineer {index}", "job_url": f"https://example.com/{index}"}
            for index in range(12)
        ],
    )
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        target_job_id = str(
            conn.execute(
                "SELECT run_job_id FROM run_jobs WHERE run_id=? ORDER BY source_index LIMIT 1",
                (run.run_id,),
            ).fetchone()[0]
        )
    reserved = sqlite_store.reserve_cv_regeneration(
        target_job_id,
        version_id="cv-single-job",
        idempotency_key="cv-single-job-key",
        action_id="cv-single-job-action",
        input_snapshot={"test": "single job refresh"},
    )
    sqlite_store.insert_cv_evaluation_row(
        {
            "cv_evaluation_id": "evaluation-single-job",
            "cv_version_id": reserved["version_id"],
            "status": "pending",
            "is_current": True,
        }
    )

    visited_jobs: list[str] = []
    original_contribution = sqlite_store._run_job_result_contribution

    def track_contribution(conn: sqlite3.Connection, run_id: str, run_job_id: str):
        visited_jobs.append(run_job_id)
        return original_contribution(conn, run_id, run_job_id)

    monkeypatch.setattr(sqlite_store, "_run_job_result_contribution", track_contribution)
    statements = _trace_statements(monkeypatch)
    sqlite_store.update_cv_evaluation(
        "evaluation-single-job",
        status="succeeded",
        fit_classification="strong",
        score=0.9,
    )

    assert visited_jobs == [target_job_id]
    aggregate_reads = [
        statement.lower()
        for statement in statements
        if "from run_jobs" in statement.lower()
        and "where run_id=" in statement.lower()
        and "run_job_id=" not in statement.lower()
    ]
    assert aggregate_reads == []


@pytest.mark.parametrize("damage", ["missing", "invalid"])
def test_query_run_jobs_falls_back_when_cv_aggregate_is_unavailable_or_invalid(
    damage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-cv-aggregate-fallback", status=RunStatus.RUNNING)
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": run.jobs_input_json or "[]",
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
        },
        jobs=[
            {"title": "Accepted", "job_url": "https://example.com/accepted"},
            {"title": "Pending", "job_url": "https://example.com/pending"},
        ],
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        expected = sqlite_store._cv_outcome_totals_sql(conn, run.run_id)
        if damage == "missing":
            conn.execute("DELETE FROM run_job_result_aggregates WHERE run_id=?", (run.run_id,))
        else:
            conn.execute(
                "UPDATE run_job_result_aggregates SET cv_outcomes_json='{}' WHERE run_id=?",
                (run.run_id,),
            )
        conn.commit()

    fallback_calls: list[str] = []
    original = sqlite_store._cv_outcome_totals_sql

    def track_fallback(conn: sqlite3.Connection, run_id: str, **kwargs: object):
        fallback_calls.append(run_id)
        return original(conn, run_id, **kwargs)

    monkeypatch.setattr(sqlite_store, "_cv_outcome_totals_sql", track_fallback)
    result = sqlite_store.query_run_jobs(run.run_id, page=1, page_size=10, sort="title_asc")

    assert fallback_calls == [run.run_id]
    assert result["cv_outcomes"] == expected
    assert [item["title"] for item in result["items"]] == ["Accepted", "Pending"]


def test_commit_run_lifecycle_transition_is_atomic_and_batches_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-atomic-transition", status=RunStatus.RUNNING)
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "byte_length": len(run.jobs_input_json or ""),
            "sha256": "abc",
            "jobs_snapshot_json": run.jobs_input_json or "[]",
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
            "settings_revision": "rev-1",
            "settings_snapshot_json": run.settings_used_json or "{}",
        },
        jobs=[
            {"title": "Backend Engineer", "company": "Acme", "job_url": "https://example.com/1"},
            {"title": "Platform Engineer", "company": "Beta", "job_url": "https://example.com/2"},
        ],
    )

    ev = build_process_event(
        process_type="pipeline",
        process_id=run.run_id,
        operation="run_awaiting_continue",
        state="succeeded",
        level="info",
        message="Awaiting operator decision",
    )
    res = sqlite_store.commit_run_lifecycle_transition(
        run.run_id,
        status=RunStatus.AWAITING_CONTINUE,
        progress_completed=3,
        progress_total=5,
        snapshot_summary={
            "total_jobs": 2,
            "passed_filter": 1,
            "rejected_jobs": 1,
            "completed_stages": ["enrichment", "screening", "shortlisting", "ranking"],
            "export_results": [
                {
                    "job_outcome": {"job_key": "input:0", "stage": "ranking", "outcome": "accepted"},
                    "pipeline_status": "passed",
                },
                {
                    "job_outcome": {"job_key": "input:1", "stage": "ranking", "outcome": "rejected"},
                    "pipeline_status": "rejected",
                },
            ],
        },
        checkpoint={
            "checkpoint_status": "awaiting_continue",
            "next_stage": "cv-generation",
            "last_completed_stage": "ranking",
            "checkpoint_payload_json": json.dumps({"phase": "paused"}),
        },
        event=ev,
    )
    assert res["persistence_status"] == "persisted"

    detail = sqlite_store.get_run_detail(run.run_id)
    assert detail is not None
    assert detail["backend_status"] == RunStatus.AWAITING_CONTINUE.value
    assert detail["counts"]["total"] == 2
    assert detail["counts"]["passed"] == 1
    assert detail["counts"]["rejected"] == 1
    assert any(item.event_id == ev.event_id for item in sqlite_store.get_events(run.run_id))

    # Failure during the same transaction must roll back prior writes (event / snapshot / status).
    monkeypatch.setattr(
        sqlite_store,
        "_apply_run_status_in_conn",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("injected checkpoint failure")),
    )
    bad_ev = build_process_event(
        process_type="pipeline",
        process_id=run.run_id,
        operation="should_rollback",
        state="failed",
        level="error",
        message="Must not commit",
    )
    with pytest.raises(RuntimeError, match="injected checkpoint failure"):
        sqlite_store.commit_run_lifecycle_transition(
            run.run_id,
            status=RunStatus.SUCCEEDED,
            checkpoint={"next_stage": "cv-generation"},
            event=bad_ev,
        )

    assert sqlite_store.get_run_summary(run.run_id)["backend_status"] == RunStatus.AWAITING_CONTINUE.value
    assert not any(item.event_id == bad_ev.event_id for item in sqlite_store.get_events(run.run_id))


def test_terminal_lifecycle_commit_refreshes_export_projection_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-atomic-export-projection", status=RunStatus.RUNNING)
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": run.jobs_input_json or "[]",
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
        },
        jobs=[{"title": "Backend Engineer", "company": "Acme", "job_url": "https://example.com/atomic"}],
    )
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        before_revision = int(conn.execute(
            "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run.run_id,)
        ).fetchone()[0])
        conn.execute(
            "UPDATE run_jobs SET query_projection_version=0 WHERE run_id=?", (run.run_id,)
        )
        conn.execute(
            "UPDATE pipeline_runs SET results_export_dirty=1 WHERE run_id=?", (run.run_id,)
        )
        conn.commit()

    result = sqlite_store.commit_run_lifecycle_transition(
        run.run_id,
        status=RunStatus.SUCCEEDED,
        finished_at=datetime.datetime.now(datetime.timezone.utc),
        compatibility_fields={
            "results_export_json": json.dumps({
                "results": [{
                    "job_url": "https://example.com/atomic",
                    "job_outcome": {"job_key": "input:0", "stage": "ranking", "outcome": "accepted"},
                }]
            }),
        },
    )

    assert result["persistence_status"] == "persisted"
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        projection_version, dirty, revision = conn.execute(
            "SELECT query_projection_version, results_export_dirty, job_result_revision "
            "FROM run_jobs JOIN pipeline_runs USING (run_id) WHERE pipeline_runs.run_id=?",
            (run.run_id,),
        ).fetchone()
    assert projection_version == 1
    assert dirty == 0
    assert revision == before_revision + 1


def test_unchanged_export_skips_projection_refresh_until_marked_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-export-refresh-dirty-gate", status=RunStatus.RUNNING)
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": run.jobs_input_json or "[]",
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
        },
        jobs=[{"title": "Backend Engineer", "company": "Acme", "job_url": "https://example.com/export-gate"}],
    )
    export_json = json.dumps({"results": [{
        "job_url": "https://example.com/export-gate",
        "job_outcome": {"job_key": "input:0", "stage": "ranking", "outcome": "accepted"},
    }]})
    original_refresh = sqlite_store._refresh_run_job_query_projections_in_conn
    refresh_calls = 0

    def count_refresh(*args, **kwargs):
        nonlocal refresh_calls
        refresh_calls += 1
        return original_refresh(*args, **kwargs)

    monkeypatch.setattr(sqlite_store, "_refresh_run_job_query_projections_in_conn", count_refresh)
    transition = {
        "status": RunStatus.SUCCEEDED,
        "compatibility_fields": {"results_export_json": export_json},
    }
    assert sqlite_store.commit_run_lifecycle_transition(run.run_id, **transition)["persistence_status"] == "persisted"
    assert sqlite_store.commit_run_lifecycle_transition(run.run_id, **transition)["persistence_status"] == "persisted"
    assert refresh_calls == 1

    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        conn.execute("UPDATE pipeline_runs SET results_export_dirty=1 WHERE run_id=?", (run.run_id,))
        conn.commit()
    assert sqlite_store.commit_run_lifecycle_transition(run.run_id, **transition)["persistence_status"] == "persisted"
    assert refresh_calls == 2


def test_standalone_export_update_skips_unchanged_projection_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-export-update-refresh-gate", status=RunStatus.RUNNING)
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": run.jobs_input_json or "[]",
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
        },
        jobs=[{"title": "Backend Engineer", "company": "Acme", "job_url": "https://example.com/export-update-gate"}],
    )
    export_json = json.dumps({"results": [{
        "job_url": "https://example.com/export-update-gate",
        "job_outcome": {"job_key": "input:0", "stage": "ranking", "outcome": "accepted"},
    }]})
    original_refresh = sqlite_store._refresh_run_job_query_projections_in_conn
    refresh_calls = 0
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        initial_result_revision = int(conn.execute(
            "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run.run_id,)
        ).fetchone()[0])

    def count_refresh(*args, **kwargs):
        nonlocal refresh_calls
        refresh_calls += 1
        return original_refresh(*args, **kwargs)

    monkeypatch.setattr(sqlite_store, "_refresh_run_job_query_projections_in_conn", count_refresh)
    assert sqlite_store.update_run_results_export(run.run_id, export_json)["persistence_status"] == "persisted"
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        after_changed_export = int(conn.execute(
            "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run.run_id,)
        ).fetchone()[0])
    assert after_changed_export == initial_result_revision + 1
    equivalent_export = json.dumps(json.loads(export_json), indent=2)
    assert sqlite_store.update_run_results_export(run.run_id, equivalent_export)["persistence_status"] == "persisted"
    assert refresh_calls == 1
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        assert int(conn.execute(
            "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run.run_id,)
        ).fetchone()[0]) == after_changed_export

    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        conn.execute("UPDATE pipeline_runs SET results_export_dirty=1 WHERE run_id=?", (run.run_id,))
        conn.commit()
    assert sqlite_store.update_run_results_export(run.run_id, equivalent_export)["persistence_status"] == "persisted"
    assert refresh_calls == 2


def test_stage_delta_transition_updates_only_changed_results_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-stage-delta", status=RunStatus.RUNNING)
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": run.jobs_input_json or "[]",
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
        },
        jobs=[
            {"title": "Backend Engineer", "job_url": "https://example.com/1"},
            {"title": "Platform Engineer", "job_url": "https://example.com/2"},
        ],
    )
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        first_job_id = str(
            conn.execute(
                "SELECT run_job_id FROM run_jobs WHERE run_id=? ORDER BY source_index LIMIT 1",
                (run.run_id,),
            ).fetchone()[0]
        )
    generated_cv = sqlite_store.reserve_cv_regeneration(
        first_job_id,
        version_id="cv-stage-delta-reuse",
        idempotency_key="cv-stage-delta-reuse-key",
        action_id="cv-stage-delta-reuse-action",
        input_snapshot={"test": "stage delta CV outcome reuse"},
    )
    sqlite_store.update_cv_version(
        generated_cv["version_id"], generation_status="generated", content=b"generated cv"
    )

    def summary(first_outcome: str) -> dict[str, object]:
        return {
            "total_jobs": 2,
            "passed_filter": 1,
            "rejected_jobs": 1,
            "stage_transition_artifacts": {
                "stages": {"screening": {"status": "completed", "output_counts": {"passed": 1}}}
            },
            "export_results": [
                {
                    "job_outcome": {
                        "job_key": f"input:{index}",
                        "stage": "screening",
                        "outcome": first_outcome if index == 0 else "rejected",
                        "reason_code": "delta-test",
                    }
                }
                for index in range(2)
            ],
        }

    timestamp = datetime.datetime(2026, 12, 13, tzinfo=datetime.timezone.utc)
    sqlite_store.persist_pipeline_snapshot(
        run.run_id, summary("accepted"), run_status=RunStatus.RUNNING, snapshot_at=timestamp
    )
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        rows_before = conn.execute(
            """SELECT j.source_index, r.status, r.row_revision
               FROM run_job_stage_results r JOIN run_jobs j USING (run_job_id)
               WHERE j.run_id=? AND r.stage_id='screening' ORDER BY j.source_index""",
            (run.run_id,),
        ).fetchall()
        result_revision_before = conn.execute(
            "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run.run_id,)
        ).fetchone()[0]
    assert [(row[0], row[1]) for row in rows_before] == [(0, "passed"), (1, "rejected")]

    before_summary = sqlite_store.get_run_summary(run.run_id)
    before_checkpoint = sqlite_store.get_run(run.run_id).checkpoint_status
    original_checkpoint = sqlite_store._apply_run_status_in_conn
    monkeypatch.setattr(
        sqlite_store,
        "_apply_run_status_in_conn",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("delta checkpoint failure")),
    )
    with pytest.raises(RuntimeError, match="delta checkpoint failure"):
        sqlite_store.commit_run_lifecycle_transition(
            run.run_id,
            status=RunStatus.AWAITING_CONTINUE,
            snapshot_summary=summary("rejected"),
            snapshot_stage_delta=True,
            snapshot_status=RunStatus.AWAITING_CONTINUE,
            snapshot_at=timestamp + datetime.timedelta(minutes=1),
            checkpoint={"checkpoint_status": "awaiting_continue", "next_stage": "ranking"},
        )
    monkeypatch.setattr(sqlite_store, "_apply_run_status_in_conn", original_checkpoint)
    assert sqlite_store.get_run_summary(run.run_id)["backend_status"] == before_summary["backend_status"]
    assert sqlite_store.get_run(run.run_id).checkpoint_status == before_checkpoint

    changed_subset_statements = _trace_statements(monkeypatch)
    result = sqlite_store.commit_run_lifecycle_transition(
        run.run_id,
        status=RunStatus.AWAITING_CONTINUE,
        snapshot_summary=summary("rejected"),
        snapshot_stage_delta=True,
        snapshot_status=RunStatus.AWAITING_CONTINUE,
        snapshot_at=timestamp + datetime.timedelta(minutes=1),
        checkpoint={"checkpoint_status": "awaiting_continue", "next_stage": "ranking"},
    )
    assert result["persistence_status"] == "persisted"
    persisted = sqlite_store.get_run(run.run_id)
    assert persisted.status is RunStatus.AWAITING_CONTINUE
    assert persisted.checkpoint_status == "awaiting_continue"
    assert persisted.next_stage == "ranking"

    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        rows_after = conn.execute(
            """SELECT j.source_index, r.status, r.row_revision
               FROM run_job_stage_results r JOIN run_jobs j USING (run_job_id)
               WHERE j.run_id=? AND r.stage_id='screening' ORDER BY j.source_index""",
            (run.run_id,),
        ).fetchall()
        result_revision_after = conn.execute(
            "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run.run_id,)
        ).fetchone()[0]
    assert rows_after[0][1] == "rejected"
    assert rows_after[0][2] == rows_before[0][2] + 1
    assert rows_after[1] == rows_before[1]
    assert result_revision_after == result_revision_before + 1
    changed_sql = [statement.strip().lower() for statement in changed_subset_statements]
    cv_outcome_queries = [
        statement for statement in changed_sql if "with filtered_jobs as" in statement
    ]
    assert len(cv_outcome_queries) == 1
    assert "run_job_id in (select value from json_each(" in cv_outcome_queries[0]
    assert not any("group by r.stage_id" in statement for statement in changed_sql)
    assert sum(statement.startswith("begin immediate") for statement in changed_sql) == 1
    assert len(changed_sql) <= 60
    assert sum(
        "select run_job_id, current_stage_id, current_cv_version_id" in statement
        for statement in changed_sql
    ) == 1
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        stored_cv_outcomes = json.loads(
            conn.execute(
                "SELECT cv_outcomes_json FROM run_job_result_aggregates WHERE run_id=?",
                (run.run_id,),
            ).fetchone()[0]
        )
        assert stored_cv_outcomes == sqlite_store._cv_outcome_totals_sql(conn, run.run_id)

    # Replaying an identical normalized snapshot must not reread every result
    # contribution or rewrite the stage counters and contribution rows.
    statements = _trace_statements(monkeypatch)
    repeated_at = timestamp + datetime.timedelta(minutes=2)
    repeated = sqlite_store.commit_run_lifecycle_transition(
        run.run_id,
        status=RunStatus.AWAITING_CONTINUE,
        snapshot_summary=summary("rejected"),
        snapshot_stage_delta=True,
        snapshot_status=RunStatus.AWAITING_CONTINUE,
        snapshot_at=repeated_at,
        checkpoint={"checkpoint_status": "awaiting_continue", "next_stage": "ranking"},
    )
    assert repeated["persistence_status"] == "persisted"
    normalized_statements = [statement.strip().lower() for statement in statements]
    assert sum(statement.startswith("begin immediate") for statement in normalized_statements) == 1
    assert len(normalized_statements) <= 40
    assert not any(
        "group by r.stage_id" in statement
        or "update run_stage_executions set passed_count" in statement
        or "insert into run_job_result_contributions" in statement
        or "insert or ignore into run_job_stage_results" in statement
        or "insert into run_job_stage_results" in statement
        or "update run_jobs set current_stage_id" in statement
        for statement in normalized_statements
    )

    persisted = sqlite_store.get_run(run.run_id)
    assert persisted.status is RunStatus.AWAITING_CONTINUE
    assert persisted.checkpoint_status == "awaiting_continue"
    assert persisted.next_stage == "ranking"
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        aggregate_json = conn.execute(
            "SELECT stage_totals_json FROM run_job_result_aggregates WHERE run_id=?",
            (run.run_id,),
        ).fetchone()[0]
        stage_counts = conn.execute(
            """SELECT passed_count, rejected_count, review_required_count, skipped_count
               FROM run_stage_executions WHERE run_id=? AND stage_id='screening'""",
            (run.run_id,),
        ).fetchone()
        current_stages = conn.execute(
            "SELECT current_stage_id FROM run_jobs WHERE run_id=? ORDER BY source_index",
            (run.run_id,),
        ).fetchall()
        final_result_revision = conn.execute(
            "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run.run_id,)
        ).fetchone()[0]
    assert json.loads(aggregate_json) == {
        "enrichment": {"passed": 2},
        "screening": {"rejected": 2},
    }
    assert tuple(stage_counts) == (0, 2, 0, 0)
    assert [row[0] for row in current_stages] == ["screening", "screening"]
    assert final_result_revision == result_revision_after


def test_stage_delta_repairs_incomplete_projection_through_full_snapshot_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-stage-delta-incomplete", status=RunStatus.RUNNING)
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": run.jobs_input_json or "[]",
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
        },
        jobs=[
            {"title": "Backend Engineer", "job_url": "https://example.com/1"},
            {"title": "Platform Engineer", "job_url": "https://example.com/2"},
        ],
    )
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        conn.execute(
            "DELETE FROM run_job_result_contributions WHERE run_job_id = "
            "(SELECT run_job_id FROM run_jobs WHERE run_id=? ORDER BY source_index LIMIT 1)",
            (run.run_id,),
        )

    summary = {
        "total_jobs": 2,
        "stage_transition_artifacts": {"stages": {}},
        "export_results": [
            {
                "job_outcome": {
                    "job_key": f"input:{index}",
                    "stage": "screening",
                    "outcome": "accepted",
                    "reason_code": "fallback-test",
                }
            }
            for index in range(2)
        ],
    }
    statements = _trace_statements(monkeypatch)
    result = sqlite_store.commit_run_lifecycle_transition(
        run.run_id,
        status=RunStatus.RUNNING,
        snapshot_summary=summary,
        snapshot_stage_delta=True,
        snapshot_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 12, 13, tzinfo=datetime.timezone.utc),
    )

    assert result["persistence_status"] == "persisted"
    assert not any("group by r.stage_id" in statement.lower() for statement in statements)
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        contribution_count = conn.execute(
            "SELECT COUNT(*) FROM run_job_result_contributions WHERE run_id=?", (run.run_id,)
        ).fetchone()[0]
        stage_counts = conn.execute(
            """SELECT passed_count, rejected_count, review_required_count, skipped_count
               FROM run_stage_executions WHERE run_id=? AND stage_id='screening'""",
            (run.run_id,),
        ).fetchone()
    assert contribution_count == 2
    assert tuple(stage_counts) == (2, 0, 0, 0)


@pytest.mark.parametrize("with_snapshot", [False, True])
def test_lifecycle_transition_updates_pipeline_run_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_snapshot: bool
) -> None:
    _configure_db(tmp_path, monkeypatch)
    run = _make_run(f"run-single-lifecycle-update-{with_snapshot}", status=RunStatus.RUNNING)
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": run.jobs_input_json or "[]",
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
        },
        jobs=[
            {"title": "Backend Engineer", "job_url": "https://example.com/1"},
            {"title": "Platform Engineer", "job_url": "https://example.com/2"},
        ],
    )
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        conn.executescript(
            """
            CREATE TABLE lifecycle_update_observations (
                previous_revision INTEGER, next_revision INTEGER,
                previous_result_revision INTEGER, next_result_revision INTEGER
            );
            CREATE TRIGGER observe_lifecycle_update AFTER UPDATE ON pipeline_runs
            BEGIN
                INSERT INTO lifecycle_update_observations VALUES (
                    OLD.row_revision, NEW.row_revision,
                    OLD.job_result_revision, NEW.job_result_revision
                );
            END;
            """
        )
        before = conn.execute(
            "SELECT row_revision, job_result_revision FROM pipeline_runs WHERE run_id=?",
            (run.run_id,),
        ).fetchone()

    kwargs: dict[str, object] = {
        "status": RunStatus.AWAITING_CONTINUE,
        "checkpoint": {
            "checkpoint_status": "awaiting_continue",
            "next_stage": "ranking",
            "last_completed_stage": "screening",
            "completed_stages": ["enrich", "screening"],
            "checkpoint_payload_json": json.dumps({"remaining": ["job-1"]}),
        },
        "compatibility_fields": {"results_export_json": json.dumps({"transition": True})},
    }
    if with_snapshot:
        kwargs.update(
            snapshot_summary={
                "total_jobs": 2,
                "completed_stages": ["screening"],
                "stage_transition_artifacts": {
                    "stages": {"screening": {"status": "completed"}}
                },
                "export_results": [
                    {
                        "job_outcome": {
                            "job_key": "input:0",
                            "stage": "screening",
                            "outcome": "accepted",
                        }
                    }
                ],
            },
            snapshot_stage_delta=True,
            snapshot_status=RunStatus.AWAITING_CONTINUE,
        )

    assert sqlite_store.commit_run_lifecycle_transition(run.run_id, **kwargs)["persistence_status"] == "persisted"
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        observed = conn.execute(
            "SELECT previous_revision, next_revision, previous_result_revision, next_result_revision "
            "FROM lifecycle_update_observations"
        ).fetchall()
    assert len(observed) == 1
    assert observed[0][1] == before[0] + 1
    # Export and snapshot changes are committed as one logical lifecycle
    # transition, so either path advances the public result revision once.
    assert observed[0][3] == before[1] + 1

    persisted = sqlite_store.get_run(run.run_id)
    assert persisted is not None
    assert persisted.status is RunStatus.AWAITING_CONTINUE
    assert persisted.checkpoint_status == "awaiting_continue"
    assert persisted.completed_stages == ["enrich", "screening"]
    assert persisted.results_export_json == json.dumps({"transition": True})


def test_lifecycle_snapshot_conflict_and_failure_roll_back_all_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-lifecycle-conflict-rollback", status=RunStatus.RUNNING)
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": run.jobs_input_json or "[]",
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
        },
        jobs=[{"title": "Backend Engineer", "job_url": "https://example.com/1"}],
    )
    transition: dict[str, object] = {
        "status": RunStatus.AWAITING_CONTINUE,
        "expected_row_revision": 999,
        "snapshot_summary": {
            "total_jobs": 1,
            "completed_stages": [],
            "stage_transition_artifacts": {"stages": {}},
            "export_results": [
                {"job_outcome": {"job_key": "input:0", "stage": "ranking", "outcome": "accepted"}}
            ],
        },
        "snapshot_stage_delta": True,
        "checkpoint": {"checkpoint_status": "awaiting_continue", "next_stage": "ranking"},
    }
    conflict = sqlite_store.commit_run_lifecycle_transition(run.run_id, **transition)
    assert conflict["persistence_status"] == "degraded"
    assert conflict["degradation_reason"] == "run_revision_conflict"
    assert sqlite_store.get_run(run.run_id).status is RunStatus.RUNNING
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM run_job_stage_results WHERE run_job_id IN "
            "(SELECT run_job_id FROM run_jobs WHERE run_id=?)", (run.run_id,)
        ).fetchone()[0] == 0

    transition.pop("expected_row_revision")
    monkeypatch.setattr(
        sqlite_store,
        "_apply_run_status_in_conn",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("final lifecycle write failed")),
    )
    with pytest.raises(RuntimeError, match="final lifecycle write failed"):
        sqlite_store.commit_run_lifecycle_transition(run.run_id, **transition)
    assert sqlite_store.get_run(run.run_id).status is RunStatus.RUNNING
    assert sqlite_store.get_run(run.run_id).checkpoint_status is None
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM run_job_stage_results WHERE run_job_id IN "
            "(SELECT run_job_id FROM run_jobs WHERE run_id=?)", (run.run_id,)
        ).fetchone()[0] == 0


def _trace_in_lock_statements(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    trace: dict[str, list[str]] = {"all": [], "in_lock": []}
    original_connect = sqlite_store.sqlite3.connect

    def traced_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = original_connect(*args, **kwargs)
        state = {"in_lock": False}

        def on_stmt(stmt: str) -> None:
            normalized = stmt.lstrip().upper()
            trace["all"].append(stmt)
            if normalized.startswith("BEGIN IMMEDIATE"):
                state["in_lock"] = True
                return
            if state["in_lock"] and normalized.startswith(("COMMIT", "ROLLBACK")):
                state["in_lock"] = False
                return
            if state["in_lock"] and not normalized.startswith("PRAGMA"):
                trace["in_lock"].append(stmt)

        conn.set_trace_callback(on_stmt)
        return conn

    monkeypatch.setattr(sqlite_store.sqlite3, "connect", traced_connect)
    return trace


def test_export_transaction_prepares_projections_before_writer_lock_and_preserves_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv.enrich import _ensure_sqlite_run_structured_jobs_table

    db_path = _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-export-prelock-prep", status=RunStatus.RUNNING)
    jobs = [
        {
            "title": f"Backend Engineer {idx:02d}",
            "company": f"Acme {idx % 5}",
            "job_url": f"https://example.com/export-prep/{idx:02d}",
            "raw_job_fingerprint": f"fp-export-{idx:02d}",
            "ai_score": round(0.95 - idx * 0.01, 4),
            "score_status": "valid",
        }
        for idx in range(20)
    ]
    created = sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": json.dumps(jobs),
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
        },
        jobs=jobs,
    )
    run_job_ids = created["run_job_ids"]
    with sqlite3.connect(db_path) as conn:
        _ensure_sqlite_run_structured_jobs_table(conn)
        conn.executemany(
            "INSERT INTO run_structured_jobs (run_id, job_url, payload_json, enriched_at) VALUES (?, ?, ?, ?)",
            [
                (
                    run.run_id,
                    jobs[idx]["job_url"],
                    json.dumps({
                        "run_job_id": run_job_ids[idx],
                        "job_url": jobs[idx]["job_url"],
                        "raw_job_fingerprint": jobs[idx]["raw_job_fingerprint"],
                        "location": "Berlin, Germany",
                        "required_skills_canonical": ["python", "sql"],
                        "ai_score": jobs[idx]["ai_score"],
                        "score_status": "valid",
                    }),
                    "2026-12-15T10:00:00+00:00",
                )
                for idx in range(len(jobs))
            ],
        )
        conn.commit()

    def build_export(score_offset: float) -> str:
        return json.dumps({
            "results": [
                {
                    "job_url": job["job_url"],
                    "raw_job_fingerprint": job["raw_job_fingerprint"],
                    "scores": {
                        "ai_score": round(job["ai_score"] - score_offset, 4),
                        "score_status": "valid",
                    },
                    "job_outcome": {
                        "job_key": f"input:{idx}",
                        "stage": "ranking",
                        "outcome": "passed",
                    },
                }
                for idx, job in enumerate(jobs)
            ]
        })

    # 1. Direct export update prepares projections before acquiring BEGIN IMMEDIATE.
    trace = _trace_in_lock_statements(monkeypatch)
    first_export = build_export(0.05)
    result = sqlite_store.update_run_results_export(run.run_id, first_export)
    assert result["persistence_status"] == "persisted"
    in_lock_selects = [s for s in trace["in_lock"] if s.lstrip().upper().startswith("SELECT")]
    assert len(in_lock_selects) <= 3
    assert not any("FROM RUN_JOBS WHERE RUN_ID" in s.upper() and "COUNT(*)" not in s.upper() for s in in_lock_selects)
    assert not any("PAYLOAD_JSON FROM RUN_STRUCTURED_JOBS" in s.upper() for s in in_lock_selects)
    assert not any("SELECT COMPATIBILITY_JSON FROM PIPELINE_RUNS" in s.upper() for s in in_lock_selects)

    page_after_prepared = sqlite_store.query_run_jobs(run.run_id, page=1, page_size=20, sort="score_desc")
    assert page_after_prepared["items"][0]["ai_score"] == pytest.approx(0.90)

    # Verify equivalence against an in-lock full projection rebuild.
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        sqlite_store._refresh_run_job_query_projections_in_conn(conn, run.run_id)
        conn.commit()
    page_after_full_rebuild = sqlite_store.query_run_jobs(run.run_id, page=1, page_size=20, sort="score_desc")
    assert [
        (item["run_job_id"], item["ai_score"], item["score_status"])
        for item in page_after_prepared["items"]
    ] == [
        (item["run_job_id"], item["ai_score"], item["score_status"])
        for item in page_after_full_rebuild["items"]
    ]

    # 2. Lifecycle commit with results_export_json also prepares projections before lock.
    lifecycle_trace = _trace_in_lock_statements(monkeypatch)
    lifecycle_export = build_export(0.10)
    lifecycle_res = sqlite_store.commit_run_lifecycle_transition(
        run.run_id,
        status=RunStatus.RUNNING,
        compatibility_fields={"results_export_json": lifecycle_export},
    )
    assert lifecycle_res["persistence_status"] == "persisted"
    lifecycle_in_lock_selects = [
        s for s in lifecycle_trace["in_lock"] if s.lstrip().upper().startswith("SELECT")
    ]
    assert len(lifecycle_in_lock_selects) <= 4
    assert not any("FROM RUN_JOBS WHERE RUN_ID" in s.upper() and "COUNT(*)" not in s.upper() for s in lifecycle_in_lock_selects)
    assert not any("PAYLOAD_JSON FROM RUN_STRUCTURED_JOBS" in s.upper() for s in lifecycle_in_lock_selects)
    assert sqlite_store.query_run_jobs(run.run_id, page=1, page_size=20, sort="score_desc")["items"][0]["ai_score"] == pytest.approx(0.85)

    # 3. Concurrent modification after pre-lock preparation safely falls back in-lock.
    orig_prepare = sqlite_store._prepare_export_projection_state

    def stale_prepare(target_db_path: Path, target_run_id: str, target_export_json: str):
        prepped = orig_prepare(target_db_path, target_run_id, target_export_json)
        with sqlite3.connect(target_db_path) as conn:
            conn.execute(
                "UPDATE pipeline_runs SET row_revision=row_revision+1 WHERE run_id=?",
                (target_run_id,),
            )
            conn.commit()
        return prepped

    monkeypatch.setattr(sqlite_store, "_prepare_export_projection_state", stale_prepare)
    fallback_export = build_export(0.15)
    assert sqlite_store.update_run_results_export(run.run_id, fallback_export)["persistence_status"] == "persisted"
    assert sqlite_store.query_run_jobs(run.run_id, page=1, page_size=20, sort="score_desc")["items"][0]["ai_score"] == pytest.approx(0.80)

    # 4. Compatibility edge cases: missing run and malformed export JSON.
    missing_res = sqlite_store.update_run_results_export("missing-run-id", fallback_export)
    assert missing_res["persistence_status"] == "degraded"
    assert missing_res["degradation_reason"] == "run_not_found"
    assert sqlite_store.update_run_results_export(run.run_id, "not-valid-json")["persistence_status"] == "persisted"


def test_structured_payload_update_fences_stale_prepared_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv.enrich import _ensure_sqlite_run_structured_jobs_table, load_run_structured_jobs

    db_path = _configure_db(tmp_path, monkeypatch)
    run = _make_run("run-structured-payload-projection-fence", status=RunStatus.RUNNING)
    job = {
        "title": "Backend Engineer",
        "company": "Example Co",
        "job_url": "https://example.com/structured-payload-fence",
        "raw_job_fingerprint": "fp-structured-payload-fence",
    }
    created = sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": json.dumps([job]),
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Test Candidate",
            "candidate_profile_json": "{}",
        },
        jobs=[job],
    )
    run_job_id = created["run_job_ids"][0]
    with sqlite3.connect(db_path) as conn:
        _ensure_sqlite_run_structured_jobs_table(conn)

    timestamp = "2026-12-15T10:00:00+00:00"
    structured = {
        "run_job_id": run_job_id,
        "job_url": job["job_url"],
        "raw_job_fingerprint": job["raw_job_fingerprint"],
        "location": "Rome, Italy",
        "required_skills_canonical": ["python"],
        "enriched_at": timestamp,
    }
    load_run_structured_jobs([structured], run.run_id, {})
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE run_jobs SET search_text_normalized='stale projection' WHERE run_job_id=?",
            (run_job_id,),
        )
        conn.commit()
    export_json = json.dumps({
        "results": [{
            "job_url": job["job_url"],
            "raw_job_fingerprint": job["raw_job_fingerprint"],
            "job_outcome": {"job_key": "input:0", "stage": "ranking", "outcome": "accepted"},
        }]
    })
    prepare = sqlite_store._prepare_export_projection_state

    def update_payload_after_preparation(target_db_path: Path, target_run_id: str, target_export: str):
        prepared = prepare(target_db_path, target_run_id, target_export)
        load_run_structured_jobs(
            [{**structured, "location": "Lyon, Italy"}],
            run.run_id,
            {},
        )
        return prepared

    monkeypatch.setattr(sqlite_store, "_prepare_export_projection_state", update_payload_after_preparation)
    result = sqlite_store.update_run_results_export(run.run_id, export_json)
    assert result["persistence_status"] == "persisted"

    with sqlite3.connect(db_path) as conn:
        search_text = str(conn.execute(
            "SELECT search_text_normalized FROM run_jobs WHERE run_job_id=?",
            (run_job_id,),
        ).fetchone()[0])
    assert "lyon" in search_text
    assert "rome" not in search_text


def test_cancellation_state_poll_bounds_queries_payload_and_matches_get_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _configure_db(tmp_path, monkeypatch)
    assert sqlite_store.get_run_cancellation_state("nonexistent-run") is None

    run = _make_run("run-cancel-poll-bounds", status=RunStatus.RUNNING, large_compat_pad="z" * 24000)
    sqlite_store.insert_run(run)

    original_connect = sqlite_store.sqlite3.connect

    def measure_call(fn):
        selects: list[str] = []
        payload_bytes = 0

        class CountingCursor(sqlite3.Cursor):
            def execute(self, sql, parameters=()):
                self._last_sql = sql
                return super().execute(sql, parameters)

            def fetchone(self):
                nonlocal payload_bytes
                row = super().fetchone()
                if row is not None and "pipeline_runs" in (getattr(self, "_last_sql", "") or "").lower():
                    payload_bytes += sum(
                        len(v.encode("utf-8")) if isinstance(v, str) else len(v) if isinstance(v, (bytes, bytearray)) else 8
                        for v in tuple(row)
                        if v is not None
                    )
                return row

        class CountingConnection(sqlite3.Connection):
            def cursor(self, factory=None):
                return super().cursor(factory or CountingCursor)

            def execute(self, sql, parameters=(), /):
                return self.cursor().execute(sql, parameters)

        def tracked_connect(*args, **kwargs):
            kwargs.setdefault("factory", CountingConnection)
            conn = original_connect(*args, **kwargs)
            conn.set_trace_callback(
                lambda stmt: selects.append(stmt) if stmt.lstrip().upper().startswith("SELECT") else None
            )
            return conn

        monkeypatch.setattr(sqlite_store.sqlite3, "connect", tracked_connect)
        try:
            result = fn()
        finally:
            monkeypatch.setattr(sqlite_store.sqlite3, "connect", original_connect)
        return result, selects, payload_bytes

    _, full_selects, full_bytes = measure_call(lambda: sqlite_store.get_run(run.run_id))
    assert len(full_selects) <= 2
    assert full_bytes > 20000

    monkeypatch.setattr(
        sqlite_store,
        "_normalized_run_from_row",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected full hydration")),
    )
    unset_state, unset_selects, unset_bytes = measure_call(
        lambda: sqlite_store.get_run_cancellation_state(run.run_id)
    )
    assert unset_state == {"cancel_requested_at": None}
    assert len(unset_selects) <= 2
    assert unset_bytes <= 256

    cancel_ts = "2026-12-15T11:00:00+00:00"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE pipeline_runs SET compatibility_json = json_set(compatibility_json, '$.cancel_requested_at', ?) WHERE run_id=?",
            (cancel_ts, run.run_id),
        )
        conn.commit()
    set_state, set_selects, set_bytes = measure_call(
        lambda: sqlite_store.get_run_cancellation_state(run.run_id)
    )
    assert set_state == {"cancel_requested_at": cancel_ts}
    assert len(set_selects) <= 2
    assert set_bytes <= 256

    # Compatibility: invalid JSON compatibility_json fails safe as None without raising.
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.execute("UPDATE pipeline_runs SET compatibility_json = 'not-json' WHERE run_id=?", (run.run_id,))
        conn.commit()
    assert sqlite_store.get_run_cancellation_state(run.run_id) == {"cancel_requested_at": None}


def test_cv_determinism_history_projection_bounds_queries_and_skips_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _configure_db(tmp_path, monkeypatch)
    base_time = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
    for idx in range(55):
        run = _make_run(f"run-det-hist-{idx:03d}", status=RunStatus.SUCCEEDED, large_compat_pad="p" * 8192)
        run.created_at = base_time + datetime.timedelta(minutes=idx)
        run.cv_generation_debug_json = json.dumps({"debug_records": [{"idx": idx, "status": "accepted"}]})
        sqlite_store.insert_run(run)

    # Empty-string debug payloads should not consume slots in the bounded 50-run window.
    empty_run = _make_run("run-det-empty", status=RunStatus.SUCCEEDED)
    empty_run.created_at = base_time + datetime.timedelta(minutes=100)
    empty_run.cv_generation_debug_json = "   "
    sqlite_store.insert_run(empty_run)

    current_run = _make_run("run-det-current", status=RunStatus.RUNNING)
    current_run.created_at = base_time + datetime.timedelta(minutes=101)
    current_run.cv_generation_debug_json = json.dumps({"debug_records": [{"idx": 999}]})
    sqlite_store.insert_run(current_run)

    statements = _trace_statements(monkeypatch)
    monkeypatch.setattr(
        sqlite_store,
        "_normalized_run_from_row",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected full hydration")),
    )
    snapshots = sqlite_store.list_run_cv_generation_debug_snapshots(
        exclude_run_id="run-det-current",
        limit=50,
    )
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 1
    assert len(snapshots) == 50
    assert all(row["run_id"] not in {"run-det-current", "run-det-empty"} for row in snapshots)
    assert snapshots[0]["run_id"] == "run-det-hist-054"
    assert snapshots[-1]["run_id"] == "run-det-hist-005"
