import concurrent.futures
import contextlib
import datetime
import hashlib
import json
import os
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fitcv_cp import sqlite_store
from fitcv_cp.company_catalog import BUNDLED_CATALOG_REVISION
from fitcv_cp.models import PipelineRun, RunEvent, RunStatus


@pytest.fixture(autouse=True)
def _sqlite_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_path = tmp_path / "fitcv_cp.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(database_path))
    monkeypatch.setattr(sqlite_store, "get_backend_runtime", lambda: None)
    original_connection = sqlite_store._sqlite_connection
    original_initializer = sqlite_store.initialize_control_plane_database
    initializing: set[Path] = set()

    def initialized_database(path: Path, *args: Any, **kwargs: Any) -> None:
        resolved = Path(path).resolve()
        initializing.add(resolved)
        try:
            original_initializer(path, *args, **kwargs)
        finally:
            initializing.discard(resolved)

    monkeypatch.setattr(sqlite_store, "initialize_control_plane_database", initialized_database)

    @contextlib.contextmanager
    def initialized_connection(path: Path, *, read_only: bool = False) -> Any:
        resolved = Path(path).resolve()
        if not read_only and resolved not in initializing:
            needs_init = not resolved.exists()
            if resolved.exists():
                with sqlite3.connect(resolved) as probe:
                    version = int(probe.execute("PRAGMA user_version").fetchone()[0])
                    has_tables = probe.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
                    ).fetchone() is not None
                needs_init = version == 0 and not has_tables
            if needs_init:
                initializing.add(resolved)
                try:
                    with original_connection(resolved) as conn:
                        sqlite_store._ensure_control_plane_schema(conn)
                finally:
                    initializing.discard(resolved)
        with original_connection(path, read_only=read_only) as conn:
            yield conn

    monkeypatch.setattr(sqlite_store, "_sqlite_connection", initialized_connection)


def _make_run(run_id: str = "run-1") -> PipelineRun:
    return PipelineRun(
        run_id=run_id,
        status=RunStatus.QUEUED,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=datetime.datetime.now(datetime.timezone.utc),
    )


def _initialize_test_schema_if_needed() -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    if database_path.exists():
        with sqlite_store._sqlite_connection(database_path) as conn:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version != 0:
            return
    with sqlite_store._sqlite_connection(database_path) as conn:
        sqlite_store._ensure_control_plane_schema(conn)


def _insert_run(run: PipelineRun) -> None:
    _initialize_test_schema_if_needed()
    insert = sqlite_store.insert_run
    insert(run)


def test_list_actionable_runs_preserves_frozen_inputs_and_retry_settings() -> None:
    run = _make_run("run-actionable-frozen-settings")
    run.effective_settings_json = json.dumps(
        {"system_settings_snapshot": {"maximum_attempts": 4, "initial_backoff_seconds": 37}}
    )
    _insert_run(run)

    [actionable] = sqlite_store.list_actionable_runs()

    assert actionable.jobs_path == run.jobs_path
    assert actionable.config_path == run.config_path
    assert json.loads(actionable.effective_settings_json or "{}")["system_settings_snapshot"][
        "initial_backoff_seconds"
    ] == 37


def _canonical_job(name: str) -> dict[str, str]:
    return {
        "jobUrl": f"https://jobs.example.test/{name}",
        "title": name,
        "companyName": f"{name} Company",
        "description": f"{name} description",
        "contractType": "full_time",
        "experienceLevel": "mid",
    }


def test_query_shortlist_admission_decisions_returns_admitted_and_excluded_rows() -> None:
    from fitcv.pipeline_store import persist_shortlist_admission_ledger

    database_path = Path(os.environ["FITCV_CP_SQLITE_PATH"])
    sqlite_store.initialize_control_plane_database(database_path, database_path.with_name("missing-profile.yaml"))
    persist_shortlist_admission_ledger(
        [
            {
                "identity": "job-a",
                "job_url": "https://jobs.example.test/a",
                "shortlist_status": "shortlist_admitted",
                "admission_rank": 1,
                "admission_reason": "pareto_front_1",
                "coverage": {"required": {"ratio": 1.0}},
                "evaluation_pool_id": "pool-1",
            },
            {
                "identity": "job-b",
                "job_url": "https://jobs.example.test/b",
                "shortlist_status": "not_admitted",
                "admission_rank": 2,
                "exclusion_reason": "capacity_exceeded",
                "raw_hit_present": False,
                "shortlist_strategy": "core_pareto_evidence_v1",
                "eligibility_policy": "requirement_aware_v1",
                "policy_version": "shortlist_policy_v1",
                "coverage": {"required": {"ratio": 0.5}},
                "evaluation_pool_id": "pool-1",
            },
        ],
        {"shortlist_strategy": "core_pareto_evidence_v1", "evaluation_pool_id": "pool-1"},
        "run-ledger",
        {"pipeline": {"vector_search_top_n": 50}},
    )

    result = sqlite_store.query_shortlist_admission_decisions("run-ledger", page_size=10)

    assert result["total"] == 2
    assert [item["job_identity"] for item in result["items"]] == ["job-a", "job-b"]
    assert result["items"][0]["coverage"]["required"]["ratio"] == 1.0
    assert result["items"][1]["exclusion_reason"] == "capacity_exceeded"
    assert result["items"][1]["raw_hit_present"] == 0
    assert result["items"][1]["admission_rank"] == 2
    assert result["items"][1]["eligibility_policy"] == "requirement_aware_v1"


def test_local_cancel_terminalizes_unclaimed_and_awaiting_runs() -> None:
    queued = _make_run("run-queued-cancel")
    awaiting = _make_run("run-awaiting-cancel")
    awaiting.status = RunStatus.AWAITING_CONTINUE
    _insert_run(queued)
    _insert_run(awaiting)

    assert sqlite_store.request_run_cancel(
        queued.run_id, "admin", RunStatus.CANCELLING.value
    ) is True
    assert sqlite_store.request_run_cancel(
        awaiting.run_id, "admin", RunStatus.CANCELLED.value
    ) is True

    queued_after = sqlite_store.get_run(queued.run_id)
    awaiting_after = sqlite_store.get_run(awaiting.run_id)
    assert queued_after is not None
    assert awaiting_after is not None
    assert queued_after.status is RunStatus.CANCELLED
    assert awaiting_after.status is RunStatus.CANCELLED
    assert queued_after.finished_at is not None
    assert awaiting_after.finished_at is not None
    assert sqlite_store.get_run_detail(queued.run_id)["capabilities"]["cancel"] is False
    assert sqlite_store.get_run_detail(awaiting.run_id)["capabilities"]["cancel"] is False


def test_requirement_resolution_is_profile_and_source_scoped(tmp_path: Path) -> None:
    database_path = tmp_path / "resolution.sqlite3"
    with sqlite3.connect(database_path) as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)

    saved = sqlite_store.save_requirement_resolution(
        {
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "source_profile_fingerprint": "source-a",
            "resolution_key": "required_skill:sql",
            "requirement_instance_id": "required_skill:sql",
            "resolution_action": "RESOLVE_WITH_ANSWER",
            "resolution_payload": {"answer_text": "yes"},
            "actor": "admin",
        },
        database_path=database_path,
    )

    assert saved["resolution_payload"] == {"answer_text": "yes"}
    assert sqlite_store.get_requirement_resolution(
        candidate_profile_id="candidate-1",
        candidate_profile_revision="7",
        source_profile_fingerprint="source-a",
        resolution_key="required_skill:sql",
        requirement_instance_id="required_skill:sql",
        database_path=database_path,
    ) is not None
    assert sqlite_store.get_requirement_resolution(
        candidate_profile_id="candidate-1",
        candidate_profile_revision="8",
        source_profile_fingerprint="source-a",
        resolution_key="required_skill:sql",
        requirement_instance_id="required_skill:sql",
        database_path=database_path,
    ) is None
    listed = sqlite_store.list_requirement_resolutions(
        candidate_profile_id="candidate-1",
        candidate_profile_revision="7",
        source_profile_fingerprint="source-a",
        database_path=database_path,
    )
    assert [item["resolution_id"] for item in listed] == [saved["resolution_id"]]


def test_requirement_resolution_persists_enqueue_intent_in_same_transaction(tmp_path: Path) -> None:
    database_path = tmp_path / "resolution-outbox.sqlite3"
    with sqlite3.connect(database_path) as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)
    saved = sqlite_store.save_requirement_resolution(
        {
            "candidate_profile_id": "candidate-outbox",
            "candidate_profile_revision": "1",
            "source_profile_fingerprint": "source-outbox",
            "resolution_key": "required_skill:sql",
            "requirement_instance_id": "required_skill:sql",
            "resolution_action": "RESOLVE_WITH_ANSWER",
            "resolution_payload": {"answer_text": "yes"},
            "actor": "admin",
            "enqueue_intent": {
                "run_id": "run-outbox",
                "job_url": "https://jobs.example.test/outbox",
                "actor": "admin",
                "note": "review",
                "idempotency_key": "requirement-resolution:outbox",
                "action_id": "requirement-resolution:outbox",
            },
        },
        database_path=database_path,
    )

    intent = sqlite_store.get_requirement_resolution_enqueue_intent(
        saved["resolution_id"], database_path=database_path
    )
    assert intent is not None
    assert intent["status"] == "pending"
    assert intent["run_id"] == "run-outbox"

    sqlite_store.update_requirement_resolution_enqueue_intent(
        intent["intent_id"], status="failed", error_message="queue unavailable", database_path=database_path
    )
    assert sqlite_store.get_requirement_resolution_enqueue_intent(
        saved["resolution_id"], database_path=database_path
    )["error_message"] == "queue unavailable"


def test_requirement_resolution_enqueue_claim_is_single_owner(tmp_path: Path) -> None:
    database_path = tmp_path / "resolution-claim.sqlite3"
    with sqlite3.connect(database_path) as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)
    saved = sqlite_store.save_requirement_resolution(
        {
            "candidate_profile_id": "candidate-claim",
            "candidate_profile_revision": "1",
            "source_profile_fingerprint": "source-claim",
            "resolution_key": "required_skill:sql",
            "requirement_instance_id": "required_skill:sql",
            "resolution_action": "RESOLVE_WITH_ANSWER",
            "resolution_payload": {"answer_text": "yes"},
            "enqueue_intent": {
                "run_id": "run-claim",
                "job_url": "https://jobs.example.test/claim",
                "actor": "admin",
                "idempotency_key": "requirement-resolution:claim",
                "action_id": "requirement-resolution:claim",
            },
        },
        database_path=database_path,
    )
    intent = sqlite_store.get_requirement_resolution_enqueue_intent(
        saved["resolution_id"], database_path=database_path
    )
    assert intent is not None

    def claim(token: str) -> dict[str, Any]:
        return sqlite_store.claim_requirement_resolution_enqueue_intent(
            intent["intent_id"], claim_token=token, database_path=database_path
        ) or {}

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, ["claim-a", "claim-b"]))

    assert sum(bool(item.get("claimed")) for item in claims) == 1
    owner = next(item for item in claims if item.get("claimed"))
    assert sqlite_store.settle_requirement_resolution_enqueue_intent(
        intent["intent_id"],
        claim_token=owner["claim_token"],
        status="enqueued",
        queue_job_id="queue-claim",
        database_path=database_path,
    ) is True
    sqlite_store.update_requirement_resolution_enqueue_intent(
        intent["intent_id"], status="failed", error_message="queue unavailable", database_path=database_path
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        retry_claims = list(pool.map(claim, ["retry-a", "retry-b"]))
    assert sum(bool(item.get("claimed")) for item in retry_claims) == 1


def test_requirement_resolution_competing_writes_are_first_writer_wins(tmp_path: Path) -> None:
    database_path = tmp_path / "resolution-race.sqlite3"
    with sqlite3.connect(database_path) as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)
    barrier = threading.Barrier(2)

    def save(answer: str) -> dict[str, Any]:
        barrier.wait()
        try:
            return sqlite_store.save_requirement_resolution(
                {
                    "candidate_profile_id": "candidate-race",
                    "candidate_profile_revision": "7",
                    "source_profile_fingerprint": "source-race",
                    "resolution_key": "required_skill:sql",
                    "requirement_instance_id": "required_skill:sql",
                    "resolution_action": "RESOLVE_WITH_ANSWER",
                    "resolution_payload": {"answer_text": answer},
                    "actor": answer,
                },
                database_path=database_path,
            )
        except ValueError as exc:
            return {"error": str(exc)}

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, ["winner-a", "winner-b"]))

    stored = sqlite_store.get_requirement_resolution(
        candidate_profile_id="candidate-race",
        candidate_profile_revision="7",
        source_profile_fingerprint="source-race",
        resolution_key="required_skill:sql",
        requirement_instance_id="required_skill:sql",
        database_path=database_path,
    )

    assert stored is not None
    assert stored["resolution_payload"]["answer_text"] in {"winner-a", "winner-b"}
    assert sum(bool(result.get("created")) for result in results) == 1
    assert sum(result.get("error") == "requirement_resolution_conflict" for result in results) == 1
    assert all(
        result.get("resolution_id") == stored["resolution_id"]
        for result in results
        if "resolution_id" in result
    )
    with pytest.raises(ValueError, match="requirement_resolution_conflict"):
        sqlite_store.save_requirement_resolution(
            {
                "candidate_profile_id": "candidate-race",
                "candidate_profile_revision": "7",
                "source_profile_fingerprint": "source-race",
                "resolution_key": "required_skill:sql",
                "requirement_instance_id": "required_skill:sql",
                "resolution_action": "RESOLVE_WITH_ANSWER",
                "resolution_payload": {"answer_text": "different-answer"},
                "actor": "late-writer",
            },
            database_path=database_path,
        )


def test_requirement_resolution_checks_run_job_revision_inside_write_transaction(tmp_path: Path) -> None:
    database_path = tmp_path / "resolution-resource-race.sqlite3"
    run = _make_run("run-resolution-resource-race")
    with sqlite3.connect(database_path) as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)
        sqlite_store._write_normalized_run(conn, run, insert=True)
        conn.execute(
            """INSERT INTO run_jobs (
                run_job_id, run_id, source_index, source_fingerprint,
                source_snapshot_json, title, skills_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                "run-job-resolution-resource-race",
                run.run_id,
                0,
                "source-race",
                json.dumps({"job_url": "https://jobs.example.test/race"}),
                "Race job",
                "[]",
            ),
        )
        conn.commit()

    saved = sqlite_store.save_requirement_resolution(
        {
            "run_job_id": "run-job-resolution-resource-race",
            "expected_row_revision": 1,
            "candidate_profile_id": "candidate-race",
            "candidate_profile_revision": "7",
            "source_profile_fingerprint": "source-race",
            "resolution_key": "required_skill:sql",
            "requirement_instance_id": "required_skill:sql",
            "resolution_action": "RESOLVE_WITH_ANSWER",
            "resolution_payload": {"answer_text": "winner"},
            "actor": "admin",
        },
        database_path=database_path,
    )

    assert saved["created"] is True
    duplicate = sqlite_store.save_requirement_resolution(
        {
            "run_job_id": "run-job-resolution-resource-race",
            "expected_row_revision": 1,
            "candidate_profile_id": "candidate-race",
            "candidate_profile_revision": "7",
            "source_profile_fingerprint": "source-race",
            "resolution_key": "required_skill:sql",
            "requirement_instance_id": "required_skill:sql",
            "resolution_action": "RESOLVE_WITH_ANSWER",
            "resolution_payload": {"answer_text": "winner"},
            "actor": "retry-admin",
        },
        database_path=database_path,
    )
    assert duplicate["created"] is False
    with sqlite3.connect(database_path) as conn:
        assert conn.execute(
            "SELECT row_revision FROM run_jobs WHERE run_job_id=?",
            ("run-job-resolution-resource-race",),
        ).fetchone()[0] == 2
    with pytest.raises(ValueError, match="requirement_resolution_conflict"):
        sqlite_store.save_requirement_resolution(
            {
                "run_job_id": "run-job-resolution-resource-race",
                "expected_row_revision": 1,
                "candidate_profile_id": "candidate-race",
                "candidate_profile_revision": "7",
                "source_profile_fingerprint": "source-race",
                "resolution_key": "required_skill:sql",
                "requirement_instance_id": "required_skill:sql",
                "resolution_action": "RESOLVE_WITH_ANSWER",
                "resolution_payload": {"answer_text": "loser"},
                "actor": "other-admin",
            },
            database_path=database_path,
        )

    with sqlite3.connect(database_path) as conn:
        assert conn.execute(
            "SELECT row_revision FROM run_jobs WHERE run_job_id=?",
            ("run-job-resolution-resource-race",),
        ).fetchone()[0] == 2


def test_requirement_resolution_rejects_stale_pipeline_revision(tmp_path: Path) -> None:
    database_path = tmp_path / "resolution-pipeline-race.sqlite3"
    run = _make_run("run-resolution-pipeline-race")
    with sqlite3.connect(database_path) as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)
        sqlite_store._write_normalized_run(conn, run, insert=True)
        conn.execute(
            """INSERT INTO run_jobs (
                run_job_id, run_id, source_index, source_fingerprint,
                source_snapshot_json, title, skills_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                "run-job-resolution-pipeline-race",
                run.run_id,
                0,
                "source-pipeline-race",
                json.dumps({"job_url": "https://jobs.example.test/pipeline-race"}),
                "Pipeline race job",
                "[]",
            ),
        )
        conn.execute(
            "UPDATE pipeline_runs SET row_revision=row_revision+1 WHERE run_id=?",
            (run.run_id,),
        )
        conn.commit()

    with pytest.raises(ValueError, match="review_resource_stale"):
        sqlite_store.save_requirement_resolution(
            {
                "run_job_id": "run-job-resolution-pipeline-race",
                "expected_row_revision": 1,
                "expected_pipeline_row_revision": 1,
                "candidate_profile_id": "candidate-pipeline-race",
                "candidate_profile_revision": "7",
                "source_profile_fingerprint": "source-pipeline-race",
                "resolution_key": "required_skill:sql",
                "requirement_instance_id": "required_skill:sql",
                "resolution_action": "RESOLVE_WITH_ANSWER",
                "resolution_payload": {"answer_text": "stale"},
                "actor": "admin",
            },
            database_path=database_path,
        )


def test_run_exists_checks_identity_without_reconstructing_pipeline_run() -> None:
    run = _make_run("run-exists")
    _insert_run(run)

    def fail_reconstruction(_row: object) -> None:
        raise AssertionError("run_exists must not reconstruct PipelineRun")

    original = sqlite_store._normalized_run_from_row
    sqlite_store._normalized_run_from_row = fail_reconstruction  # type: ignore[assignment]
    try:
        assert sqlite_store.run_exists(run.run_id) is True
        assert sqlite_store.run_exists("missing-run") is False
    finally:
        sqlite_store._normalized_run_from_row = original


def test_control_plane_schema_initializes_normalized_tables_and_foreign_keys() -> None:
    with sqlite3.connect(":memory:") as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)

        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {
            "api_provider_connections",
            "api_provider_models",
            "api_provider_state",
            "candidate_profiles",
            "candidate_profile_revisions",
            "candidate_profile_creation_attempts",
            "candidate_profile_source_documents",
            "candidate_profile_source_blocks",
            "candidate_profile_baseline_snapshots",
            "candidate_profile_derived_snapshots",
            "candidate_profile_review_batches",
            "configuration_resources",
            "custom_api_providers",
            "integration_migrations",
            "pipeline_runs",
            "run_inputs",
            "run_stage_executions",
            "run_jobs",
            "run_job_stage_results",
            "run_job_result_aggregates",
            "run_job_result_contributions",
            "cv_versions",
            "cv_evaluations",
            "cv_review_events",
            "bookmarks",
            "idempotent_actions",
            "synonym_policy_type_revisions",
            "synonym_policy_state",
            "synonym_policy_drafts",
            "synonym_policy_bundle_revisions",
            "synonym_suggestions",
            "synonym_suggestion_sources",
            "synonym_processing_runs",
            "tracked_companies",
            "scans",
            "scan_inputs",
            "scan_outputs",
            "run_scan_inputs",
        } <= tables
        assert sqlite_store.CONTROL_PLANE_SCHEMA_VERSION == 12
        assert conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_store.CONTROL_PLANE_SCHEMA_VERSION
        assert any(row[2] == "pipeline_runs" and row[6] == "CASCADE" for row in conn.execute("PRAGMA foreign_key_list(run_inputs)"))
        assert any(row[2] == "candidate_profiles" and row[6] == "RESTRICT" for row in conn.execute("PRAGMA foreign_key_list(candidate_profile_revisions)"))
        assert any(row[2] == "run_jobs" and row[6] == "CASCADE" for row in conn.execute("PRAGMA foreign_key_list(bookmarks)"))
        assert any(row[2] == "pipeline_runs" and row[6] == "CASCADE" for row in conn.execute("PRAGMA foreign_key_list(bookmarks)"))
        assert any(row[2] == "scans" and row[6] == "CASCADE" for row in conn.execute("PRAGMA foreign_key_list(scan_inputs)"))
        assert any(row[2] == "scans" and row[6] == "RESTRICT" for row in conn.execute("PRAGMA foreign_key_list(run_scan_inputs)"))
        assert any(row[2] == "synonym_suggestions" and row[6] == "CASCADE" for row in conn.execute("PRAGMA foreign_key_list(synonym_suggestion_sources)"))
        assert any(row[2] == "pipeline_runs" and row[6] == "CASCADE" for row in conn.execute("PRAGMA foreign_key_list(synonym_suggestion_sources)"))

        profile_columns = {row[1]: row for row in conn.execute("PRAGMA table_info(candidate_profiles)")}
        assert profile_columns["profile_name"][3] == 0
        assert "profile_json" not in profile_columns
        assert profile_columns["revision"][3] == 1


def test_concurrent_startup_converges_on_one_initialized_database(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    synonym_paths = {
        synonym_type: tmp_path / f"{synonym_type}.yaml"
        for synonym_type in ("skills", "domain", "role_family")
    }

    def bootstrap() -> None:
        sqlite_store.startup_control_plane_database(
            database_path,
            tmp_path / "missing-profile.yaml",
            synonym_paths=synonym_paths,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda _index: bootstrap(), range(2)))

    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == sqlite_store.CONTROL_PLANE_SCHEMA_VERSION
        assert connection.execute(
            "SELECT COUNT(*) FROM configuration_resources"
        ).fetchone()[0] == 8


def test_control_plane_adds_quality_warnings_to_existing_cv_schema() -> None:
    with sqlite3.connect(":memory:") as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)
        conn.execute("ALTER TABLE cv_versions DROP COLUMN quality_warnings_json")
        conn.execute("ALTER TABLE cv_versions ADD COLUMN warning_envelope_json TEXT")
        conn.commit()

        sqlite_store._ensure_control_plane_schema(conn)

        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(cv_versions)")}
        assert "quality_warnings_json" in columns

        bookmark_columns = {row[1]: row for row in conn.execute("PRAGMA table_info(bookmarks)")}
        assert bookmark_columns["run_id"][3] == 1
        assert bookmark_columns["run_job_id"][3] == 1
        assert "display_snapshot_json" not in bookmark_columns

        run_input_columns = {row[1] for row in conn.execute("PRAGMA table_info(run_inputs)")}
        assert {
            "candidate_profile_revision_id",
            "synonym_policy_bundle_revision_id",
            "synonym_policy_bundle_checksum",
            "synonym_policy_bundle_snapshot_json",
            "run_input_contract_version",
        } <= run_input_columns

        scan_columns = {row[1] for row in conn.execute("PRAGMA table_info(scans)")}
        assert {"queue_job_id", "claim_id", "heartbeat_at", "recovery_state"} <= scan_columns

        idempotency_columns = {row[1] for row in conn.execute("PRAGMA table_info(idempotent_actions)")}
        assert {
            "response_blob",
            "response_media_type",
            "response_filename",
            "response_checksum",
        } <= idempotency_columns

        for table in ("pipeline_runs", "bookmarks", "synonym_suggestions", "synonym_processing_runs"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_tracked_company_and_scan_persist_with_immutable_output() -> None:
    database_path = Path(os.environ["FITCV_CP_SQLITE_PATH"])
    company = sqlite_store.create_tracked_company(
        company_name="Acme Analytics",
        careers_url="https://acme.jobs.personio.de/",
        provider_id="personio",
        provider_label="Personio",
        database_path=database_path,
    )
    reservation = sqlite_store.reserve_idempotent_action(
        "scans:create", "scan-key", "scan-fingerprint"
    )
    scan = sqlite_store.create_scan(
        request={
            "scan_name": "Germany data roles",
            "company_ids": [company["company_id"]],
            "job_titles": ["Data Engineer"],
            "locations": ["Germany"],
            "published_window": "past_7_days",
            "total_rows": 50,
        },
        idempotency_action_id=reservation["action_id"],
        database_path=database_path,
    )

    listed_company = sqlite_store.query_tracked_companies(database_path=database_path)["items"][0]
    assert listed_company == {key: value for key, value in company.items() if key != "provider_config"}
    assert sqlite_store.get_scan_detail(scan["scan_id"], database_path=database_path)["input"]["company_ids"] == [company["company_id"]]
    snapshot = sqlite_store.get_scan_detail(scan["scan_id"], database_path=database_path)["company_snapshots"][0]
    assert list(snapshot) == [
        "snapshot_schema_version",
        "company_id",
        "company_name",
        "careers_url",
        "provider_id",
        "provider_label",
        "provider_config",
        "catalog_id",
        "catalog_source",
        "catalog_revision",
        "tracked_company_row_revision",
    ]
    assert snapshot["provider_config"]["provider_id"] == "personio"

    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "UPDATE tracked_companies SET company_name='Changed', provider_config_json='{}', row_revision=row_revision+1 WHERE company_id=?",
            (company["company_id"],),
        )
        connection.commit()
    unchanged = sqlite_store.get_scan_detail(scan["scan_id"], database_path=database_path)["company_snapshots"][0]
    assert unchanged == snapshot

    sqlite_store.commit_scan_output(
        scan["scan_id"],
        output_json=json.dumps([_canonical_job("Data Engineer")], ensure_ascii=False, indent=2),
        database_path=database_path,
    )
    with pytest.raises(ValueError, match="scan_output_immutable"):
        sqlite_store.commit_scan_output(scan["scan_id"], output_json="[]", database_path=database_path)

    detail = sqlite_store.get_scan_detail(scan["scan_id"], database_path=database_path)
    archived = sqlite_store.transition_scan_lifecycle(
        [{"scan_id": scan["scan_id"], "expected_revision": detail["row_revision"]}],
        target="archived",
        database_path=database_path,
    )["items"][0]
    preview = sqlite_store.preview_delete_archived_scans([scan["scan_id"]], database_path=database_path)
    deleted = sqlite_store.delete_archived_scans(
        [scan["scan_id"]], preview_revision=preview["preview_revision"], database_path=database_path
    )

    assert archived["lifecycle"] == "archived"
    assert deleted == {"deleted_count": 1, "deleted_scan_ids": [scan["scan_id"]]}
    assert sqlite_store.get_scan_detail(scan["scan_id"], database_path=database_path) is None


def test_new_tracked_company_rejects_empty_provider_config() -> None:
    with pytest.raises(ValueError, match="provider_config_invalid"):
        sqlite_store.create_tracked_company(
            company_name="Invalid Config",
            careers_url="https://invalid.jobs.personio.de/",
            provider_id="personio",
            provider_config={},
        )


def _prepare_v6_provider_catalog_fixture(database_path: Path) -> None:
    with sqlite3.connect(database_path) as connection:
        sqlite_store._configure_sqlite_connection(connection)
        sqlite_store._ensure_control_plane_schema(connection)
        connection.execute(
            "DELETE FROM integration_migrations WHERE migration_key=?",
            (sqlite_store.SCAN_PROVIDER_CATALOG_MIGRATION,),
        )
        connection.execute("DROP INDEX IF EXISTS ux_tracked_companies_catalog_identity")
        connection.executemany(
            """
            INSERT INTO tracked_companies (
                company_id, company_name, careers_url, provider_id, provider_label,
                provider_config_json, is_active, is_scannable, row_revision, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 1, 1, 1, '2026-09-08T00:00:00+00:00', '2026-09-08T00:00:00+00:00')
            """,
            [
                ("company-a", "Valid", "https://valid.jobs.personio.de", "personio", "Personio", "{}"),
                ("company-b", "Malformed", "https://malformed.jobs.personio.de", "personio", "Personio", "{}"),
                ("company-z", "Unknown", "https://unknown.example", "unknown", "Unknown", "{}"),
            ],
        )
        connection.execute("PRAGMA user_version = 6")
        connection.commit()


def test_schema_v6_to_v7_backfills_deterministically_and_quarantines_invalid_rows(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv-v6-provider-catalog.sqlite3"
    _prepare_v6_provider_catalog_fixture(database_path)

    with sqlite3.connect(database_path) as connection:
        sqlite_store._configure_sqlite_connection(connection)
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute(
            "UPDATE tracked_companies SET provider_config_json='{' WHERE company_id='company-b'"
        )
        connection.execute("PRAGMA ignore_check_constraints = OFF")
        connection.commit()
        sqlite_store._ensure_control_plane_schema(connection)

        assert connection.execute("PRAGMA user_version").fetchone()[0] == sqlite_store.CONTROL_PLANE_SCHEMA_VERSION
        configs = connection.execute(
            "SELECT company_id, provider_config_json, is_scannable FROM tracked_companies ORDER BY company_id"
        ).fetchall()
        assert configs == [
            ("company-a", '{"schema_version":1,"provider_id":"personio","host":"valid.jobs.personio.de","region":"de","company_slug":"valid"}', 1),
            ("company-b", "{}", 0),
            ("company-z", "{}", 0),
        ]
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name=?",
            ("ux_tracked_companies_catalog_identity",),
        ).fetchone() == ("ux_tracked_companies_catalog_identity",)
        marker = connection.execute(
            "SELECT details_json FROM integration_migrations WHERE migration_key=?",
            (sqlite_store.SCAN_PROVIDER_CATALOG_MIGRATION,),
        ).fetchone()
        assert json.loads(marker[0]) == {
            "backfilled_count": 1,
                "catalog_revision": BUNDLED_CATALOG_REVISION,
            "quarantined_company_ids": ["company-b", "company-z"],
            "source_version": 6,
            "target_version": 7,
        }

    warnings = sqlite_store.list_startup_warnings(database_path=database_path)
    assert len(warnings) == 1
    assert warnings[0]["code"] == "tracked_company_provider_config_backfill_failed"
    assert "company-b,company-z" in warnings[0]["message"]
    assert "provider_config_invalid" in warnings[0]["message"]
    listed = sqlite_store.query_tracked_companies(database_path=database_path)
    assert {item["company_id"] for item in listed["items"]} == {"company-a", "company-b", "company-z"}
    assert all(item.get("provider_config_error") == "provider_config_invalid" for item in listed["items"] if item["company_id"] != "company-a")


def test_schema_v6_to_v7_rerun_is_write_free(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv-v6-provider-catalog-rerun.sqlite3"
    _prepare_v6_provider_catalog_fixture(database_path)
    with sqlite3.connect(database_path) as connection:
        sqlite_store._configure_sqlite_connection(connection)
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute(
            "UPDATE tracked_companies SET provider_config_json='{' WHERE company_id='company-b'"
        )
        connection.execute("PRAGMA ignore_check_constraints = OFF")
        connection.commit()
        sqlite_store._ensure_control_plane_schema(connection)
        rows_before = connection.execute("SELECT * FROM tracked_companies ORDER BY company_id").fetchall()
        warnings_before = connection.execute("SELECT * FROM startup_warnings").fetchall()
        marker_before = connection.execute("SELECT * FROM integration_migrations").fetchall()
        changes_before = connection.total_changes
        sqlite_store._ensure_control_plane_schema(connection)
        assert connection.total_changes == changes_before
        assert connection.execute("SELECT * FROM tracked_companies ORDER BY company_id").fetchall() == rows_before
        assert connection.execute("SELECT * FROM startup_warnings").fetchall() == warnings_before
        assert connection.execute("SELECT * FROM integration_migrations").fetchall() == marker_before


def test_schema_v6_to_v7_failure_rolls_back_marker_rows_and_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_path = tmp_path / "fitcv-v6-provider-catalog-failure.sqlite3"
    _prepare_v6_provider_catalog_fixture(database_path)

    def fail_migration(connection: sqlite3.Connection) -> None:
        connection.execute("CREATE TABLE provider_catalog_should_rollback (id TEXT)")
        raise RuntimeError("injected provider catalog migration failure")

    monkeypatch.setattr(sqlite_store, "_migrate_control_plane_schema_6_to_7", fail_migration)
    with sqlite3.connect(database_path) as connection:
        sqlite_store._configure_sqlite_connection(connection)
        with pytest.raises(RuntimeError, match="injected provider catalog migration failure"):
            sqlite_store._ensure_control_plane_schema(connection)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
        assert connection.execute("SELECT COUNT(*) FROM tracked_companies").fetchone()[0] == 3
        assert connection.execute(
            "SELECT 1 FROM integration_migrations WHERE migration_key=?",
            (sqlite_store.SCAN_PROVIDER_CATALOG_MIGRATION,),
        ).fetchone() is None
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='provider_catalog_should_rollback'"
        ).fetchone() is None
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name=?",
            ("ux_tracked_companies_catalog_identity",),
        ).fetchone() is None


def test_schema_v7_quarantines_only_legacy_catalog_examples(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv-v7-legacy-examples.sqlite3"
    with sqlite3.connect(database_path) as connection:
        sqlite_store._configure_sqlite_connection(connection)
        sqlite_store._ensure_control_plane_schema(connection)
        connection.executemany(
            """
            INSERT INTO tracked_companies (
                company_id, company_name, careers_url, provider_id, provider_label,
                provider_config_json, catalog_id, catalog_source, catalog_revision,
                is_active, is_scannable, row_revision, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, '{}', ?, ?, ?, 1, 1, 1, '2026-09-08T00:00:00+00:00', '2026-09-08T00:00:00+00:00')
            """,
            [
                ("legacy-acme", "ACME", "https://acme.example", "unknown", "Unknown", "company-acme", "bundled", "2026-09-08-v1"),
                ("legacy-ashby", "Renamed sample", "https://ashby.example", "unknown", "Unknown", "company-ashby", "bundled", "2026-09-08-v1"),
                ("legacy-lever", "Lever Example", "https://lever.example", "unknown", "Unknown", "company-lever", "bundled", "2026-09-08-v1"),
                ("legacy-personio", "Personio Example", "https://personio.example", "unknown", "Unknown", "company-personio", "bundled", "2026-09-08-v1"),
                ("legacy-workday", "Workday Example", "https://workday.example", "unknown", "Unknown", "company-workday", "bundled", "2026-09-08-v1"),
                ("approved-acme", "ACME", "https://acme-approved.example", "unknown", "Unknown", "company-approved", "bundled", "2026-09-08-v1"),
                ("custom-acme", "ACME", "https://custom.example", "unknown", "Unknown", None, None, None),
            ],
        )
        connection.execute(
            "UPDATE integration_migrations SET details_json=? WHERE migration_key=?",
            (json.dumps({"source_version": 6, "target_version": 7, "catalog_revision": "2026-09-08-v1"}), sqlite_store.SCAN_PROVIDER_CATALOG_MIGRATION),
        )
        connection.execute(
            "DELETE FROM integration_migrations WHERE migration_key=?",
            (sqlite_store.LEGACY_EXAMPLE_COMPANIES_MIGRATION,),
        )
        connection.commit()

        sqlite_store._ensure_control_plane_schema(connection)
        rows = connection.execute(
            "SELECT company_id, is_active, is_scannable FROM tracked_companies ORDER BY company_id"
        ).fetchall()
        assert rows == [
            ("approved-acme", 1, 1),
            ("custom-acme", 1, 1),
            ("legacy-acme", 0, 0),
            ("legacy-ashby", 0, 0),
            ("legacy-lever", 0, 0),
            ("legacy-personio", 0, 0),
            ("legacy-workday", 0, 0),
        ]

        changes = connection.total_changes
        sqlite_store._ensure_control_plane_schema(connection)
        assert connection.total_changes == changes


def _make_succeeded_scan(database_path: Path, *, name: str) -> dict[str, object]:
    company = sqlite_store.create_tracked_company(
        company_name=f"{name} Company",
        careers_url=f"https://{name}.jobs.personio.de/",
        provider_id="personio",
        provider_label="Personio",
        database_path=database_path,
    )
    reservation = sqlite_store.reserve_idempotent_action(
        "scans:create", f"{name}-key", f"{name}-fingerprint"
    )
    scan = sqlite_store.create_scan(
        request={
            "scan_name": name,
            "company_ids": [company["company_id"]],
            "job_titles": [],
            "locations": [],
            "published_window": "any",
            "total_rows": 50,
        },
        idempotency_action_id=reservation["action_id"],
        database_path=database_path,
    )
    sqlite_store.commit_scan_output(
        str(scan["scan_id"]),
        output_json=json.dumps([_canonical_job(name)], ensure_ascii=False, indent=2),
        database_path=database_path,
    )
    detail = sqlite_store.get_scan_detail(str(scan["scan_id"]), database_path=database_path)
    output = sqlite_store.get_scan_output(str(scan["scan_id"]), database_path=database_path)
    return {**detail, "output_sha256": output["sha256"]}


def _make_queued_scan(database_path: Path, *, name: str) -> dict[str, object]:
    company = sqlite_store.create_tracked_company(
        company_name=f"{name} Company",
        careers_url=f"https://{name}.jobs.personio.de/",
        provider_id="personio",
        provider_label="Personio",
        database_path=database_path,
    )
    reservation = sqlite_store.reserve_idempotent_action(
        "scans:create", f"{name}-key", f"{name}-fingerprint"
    )
    return sqlite_store.create_scan(
        request={
            "scan_name": name,
            "company_ids": [company["company_id"]],
            "job_titles": [],
            "locations": [],
            "published_window": "any",
            "total_rows": 50,
        },
        idempotency_action_id=reservation["action_id"],
        database_path=database_path,
    )


def test_scan_claim_is_single_winner_and_heartbeat_requires_claim() -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    scan = _make_queued_scan(database_path, name="claim")
    scan_id = str(scan["scan_id"])

    assert sqlite_store.claim_scan_execution(scan_id, database_path=database_path)
    assert not sqlite_store.claim_scan_execution(scan_id, database_path=database_path)

    with sqlite3.connect(database_path) as connection:
        claim_id = connection.execute(
            "SELECT claim_id FROM scans WHERE scan_id = ?", (scan_id,)
        ).fetchone()[0]
    assert claim_id
    assert not sqlite_store.update_scan_heartbeat(
        scan_id, claim_id="wrong", database_path=database_path
    )
    assert sqlite_store.update_scan_heartbeat(
        scan_id, claim_id=str(claim_id), database_path=database_path
    )


def test_scan_queue_binding_is_stable_and_conflicts_are_rejected() -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    scan = _make_queued_scan(database_path, name="queue-binding")
    scan_id = str(scan["scan_id"])

    assert sqlite_store.bind_scan_queue_job(
        scan_id, "scan:queue-binding", database_path=database_path
    )
    assert not sqlite_store.bind_scan_queue_job(
        scan_id, "scan:queue-binding", database_path=database_path
    )
    assert sqlite_store.get_scan_queue_job_id(scan_id, database_path=database_path) == "scan:queue-binding"
    with pytest.raises(ValueError, match="scan_queue_binding_conflict"):
        sqlite_store.bind_scan_queue_job(
            scan_id, "scan:other", database_path=database_path
        )


def test_stale_scan_recovery_terminalizes_expired_heartbeat() -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    scan = _make_queued_scan(database_path, name="stale")
    scan_id = str(scan["scan_id"])
    assert sqlite_store.claim_scan_execution(scan_id, database_path=database_path)
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "UPDATE scans SET heartbeat_at=? WHERE scan_id=?",
            ("2020-01-01T00:00:00+00:00", scan_id),
        )
        connection.commit()

    assert sqlite_store.recover_stale_scan_execution(
        scan_id, stale_after_seconds=1, database_path=database_path
    )
    detail = sqlite_store.get_scan_detail(scan_id, database_path=database_path)
    assert detail["execution_status"] == "failed"
    assert detail["failure_code"] == "scan_stale_recovered"
    assert detail["recovery_state"] == "stale_recovered"


def test_scan_output_requires_canonical_bytes_and_rechecks_tampering() -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    scan = _make_queued_scan(database_path, name="integrity")
    output_json = json.dumps([_canonical_job("integrity")], ensure_ascii=False, indent=2)

    with pytest.raises(ValueError, match="scan_output_not_canonical"):
        sqlite_store.commit_scan_output(
            str(scan["scan_id"]), output_json=json.dumps([_canonical_job("integrity")]), database_path=database_path
        )
    sqlite_store.commit_scan_output(
        str(scan["scan_id"]), output_json=output_json, database_path=database_path
    )
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "UPDATE scan_outputs SET output_json = ? WHERE scan_id = ?",
            (output_json.replace("integrity", "tampered"), scan["scan_id"]),
        )
        connection.commit()
    detail = sqlite_store.get_scan_detail(str(scan["scan_id"]), database_path=database_path)
    assert detail["output_integrity_valid"] is False
    assert detail["capabilities"]["use_for_run"] is False
    with pytest.raises(ValueError, match="scan_output_integrity_failed"):
        sqlite_store.get_scan_output(str(scan["scan_id"]), database_path=database_path)


def test_managed_run_input_marker_is_persisted_and_validated() -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    run = _make_run("run-managed-marker")
    jobs = [_canonical_job("managed")]
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "jobs_snapshot_json": json.dumps(jobs),
            "jobs_manifest_json": "{}",
            "run_input_contract_version": "managed_v1",
        },
        jobs=jobs,
    )
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT run_input_contract_version FROM run_inputs WHERE run_id = ?",
            (run.run_id,),
        ).fetchone()[0] == "managed_v1"

    with pytest.raises(ValueError, match="run_input_contract_version_invalid"):
        sqlite_store.create_run_bundle(
            _make_run("run-invalid-marker"),
            input_resource={
                "jobs_snapshot_json": json.dumps(jobs),
                "jobs_manifest_json": "{}",
                "run_input_contract_version": "other",
            },
            jobs=jobs,
        )


def test_create_run_bundle_persists_camel_case_job_url() -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    run = _make_run("run-camel-case-url")
    job = _canonical_job("camel-case-url")

    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "jobs_snapshot_json": json.dumps([job]),
            "jobs_manifest_json": "{}",
        },
        jobs=[job],
    )

    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT source_url FROM run_jobs WHERE run_id = ?",
            (run.run_id,),
        ).fetchone()[0] == job["jobUrl"]


def test_control_plane_schema_upgrades_version_3_without_losing_settings() -> None:
    with sqlite3.connect(":memory:") as conn:
        conn.execute(
            """
            CREATE TABLE pipeline_settings (
                setting_key TEXT NOT NULL,
                setting_value_json TEXT NOT NULL,
                updated_by TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO pipeline_settings VALUES (?, ?, ?, ?)",
            ("pipeline.final_top_n", "7", "test", "2026-07-22T00:00:00+00:00"),
        )
        conn.execute("PRAGMA user_version = 3")
        conn.commit()

        sqlite_store._ensure_control_plane_schema(conn)
        sqlite_store._ensure_control_plane_schema(conn)

        assert conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_store.CONTROL_PLANE_SCHEMA_VERSION


def _create_candidate_profile_v4_fixture(database_path: Path) -> None:
    with sqlite3.connect(database_path) as conn:
        conn.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE candidate_profiles (
                candidate_profile_id TEXT PRIMARY KEY,
                profile_name TEXT COLLATE NOCASE CHECK (
                    profile_name IS NULL OR (length(trim(profile_name)) BETWEEN 1 AND 120)
                ),
                original_filename TEXT NOT NULL CHECK (lower(substr(original_filename, -5)) = '.yaml'),
                media_type TEXT NOT NULL,
                byte_length INTEGER NOT NULL CHECK (byte_length >= 0),
                input_checksum TEXT NOT NULL,
                creation_status TEXT NOT NULL CHECK (creation_status IN ('succeeded', 'failed')),
                lifecycle TEXT NOT NULL DEFAULT 'active' CHECK (lifecycle IN ('active', 'archived')),
                failure_code TEXT,
                failure_message TEXT,
                is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
                sort_order INTEGER NOT NULL DEFAULT 0,
                seed_manifest_revision TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                archived_at TEXT,
                revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0)
            );
            CREATE TABLE candidate_profile_revisions (
                profile_revision_id TEXT PRIMARY KEY,
                candidate_profile_id TEXT NOT NULL REFERENCES candidate_profiles(candidate_profile_id) ON DELETE RESTRICT,
                revision INTEGER NOT NULL CHECK (revision > 0),
                profile_json TEXT NOT NULL CHECK (json_valid(profile_json)),
                checksum TEXT NOT NULL,
                schema_revision TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (candidate_profile_id, revision)
            );
            CREATE TABLE pipeline_runs (
                run_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                archived_at TEXT
            );
            CREATE TABLE run_inputs (
                run_id TEXT PRIMARY KEY REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
                candidate_profile_id TEXT REFERENCES candidate_profiles(candidate_profile_id) ON DELETE RESTRICT,
                candidate_profile_revision_id TEXT REFERENCES candidate_profile_revisions(profile_revision_id) ON DELETE RESTRICT
            );
            """
        )
        rows = [
            (
                "profile-active", None, "active.yaml", "application/yaml", 11, "sha-active",
                "succeeded", "active", None, None, 1, 3, "seed-7", "2026-07-01T00:00:00+00:00",
                "2026-07-02T00:00:00+00:00", None, 4,
            ),
            (
                "profile-archived", "Duplicate", "archived.yaml", "application/yaml", 12, "sha-archived",
                "succeeded", "archived", None, None, 0, 4, None, "2026-07-03T00:00:00+00:00",
                "2026-07-04T00:00:00+00:00", "2026-07-05T00:00:00+00:00", 2,
            ),
            (
                "profile-failed", "Duplicate", "failed.yaml", "application/yaml", 13, "sha-failed",
                "failed", "active", "invalid_profile", "Candidate profile validation failed.", 0, 5, None,
                "2026-07-06T00:00:00+00:00", "2026-07-07T00:00:00+00:00", None, 1,
            ),
        ]
        conn.executemany(
            "INSERT INTO candidate_profiles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        revisions = [
            (
                "revision-active", "profile-active", 1,
                json.dumps({"schema_version": "candidate-profile.v1", "name": "Active"}),
                "revision-sha-active", "candidate-profile.v1", "2026-07-01T00:00:00+00:00",
            ),
            (
                "revision-archived", "profile-archived", 1,
                json.dumps({"schema_version": "candidate-profile.v1", "name": "Archived"}),
                "revision-sha-archived", "candidate-profile.v1", "2026-07-03T00:00:00+00:00",
            ),
            (
                "revision-failed", "profile-failed", 1,
                json.dumps({"schema_version": "candidate-profile.v1", "name": "Failed"}),
                "revision-sha-failed", "candidate-profile.v1", "2026-07-06T00:00:00+00:00",
            ),
        ]
        conn.executemany("INSERT INTO candidate_profile_revisions VALUES (?, ?, ?, ?, ?, ?, ?)", revisions)
        conn.execute("INSERT INTO pipeline_runs VALUES ('run-legacy', '2026-07-08T00:00:00+00:00', NULL)")
        conn.execute("INSERT INTO run_inputs VALUES ('run-legacy', 'profile-active', 'revision-active')")
        conn.execute("PRAGMA user_version = 4")
        conn.commit()


def test_control_plane_schema_migrates_v4_candidate_profiles_without_identity_loss(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv-v4.sqlite3"
    _create_candidate_profile_v4_fixture(database_path)

    with sqlite3.connect(database_path) as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)

        assert conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_store.CONTROL_PLANE_SCHEMA_VERSION
        assert conn.execute(
            "SELECT candidate_profile_id, profile_name, lifecycle, is_default, sort_order, revision "
            "FROM candidate_profiles ORDER BY candidate_profile_id"
        ).fetchall() == [
            ("profile-active", "active", "active", 1, 3, 4),
            ("profile-archived", "Duplicate", "archived", 0, 4, 2),
        ]
        assert conn.execute(
            "SELECT candidate_profile_id, candidate_profile_revision_id FROM run_inputs WHERE run_id='run-legacy'"
        ).fetchone() == ("profile-active", "revision-active")
        assert conn.execute(
            "SELECT attempt_id, creation_status, source_document_id, profile_name FROM candidate_profile_creation_attempts"
        ).fetchall() == [
            ("legacy-attempt-profile-failed", "failed", "legacy-source-profile-failed", "Duplicate")
        ]
        assert conn.execute(
            "SELECT source_bytes, source_available, byte_length, checksum FROM candidate_profile_source_documents"
        ).fetchone() == (None, 0, 13, "sha-failed")
        assert conn.execute(
            "SELECT profile_revision_id FROM candidate_profile_revisions ORDER BY profile_revision_id"
        ).fetchall() == [("revision-active",), ("revision-archived",)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_control_plane_schema_v4_migration_failure_rolls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_path = tmp_path / "fitcv-v4-failure.sqlite3"
    _create_candidate_profile_v4_fixture(database_path)

    def fail_migration(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE migration_should_rollback (id TEXT)")
        raise RuntimeError("injected migration failure")

    monkeypatch.setattr(sqlite_store, "_migrate_candidate_profiles_v4_to_v5", fail_migration)
    with sqlite3.connect(database_path) as conn:
        sqlite_store._configure_sqlite_connection(conn)
        with pytest.raises(RuntimeError, match="injected migration failure"):
            sqlite_store._ensure_control_plane_schema(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM candidate_profiles").fetchone()[0] == 3
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='migration_should_rollback'"
        ).fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_candidate_profile_reconciliation_marks_abandoned_and_purges_expired_source(tmp_path: Path) -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    created = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="Profile",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=b"# Alex\n",
        idempotency_key="create-expired",
        database_path=database_path,
    )
    claimed = sqlite_store.claim_candidate_profile_processing(
        created["attempt_id"], stage="base_mapping", expected_revision=1, lease_seconds=60,
        database_path=database_path,
    )
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=31)
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            "UPDATE candidate_profile_creation_attempts SET lease_expires_at=?, source_purge_after=? WHERE attempt_id=?",
            (past.isoformat(), past.isoformat(), created["attempt_id"]),
        )
        conn.commit()

    summary = sqlite_store.reconcile_candidate_profile_attempts(now=datetime.datetime.now(datetime.timezone.utc), database_path=database_path)

    assert summary == {"abandoned": 1, "purged": 1}
    refreshed = sqlite_store.get_candidate_profile_creation_attempt(created["attempt_id"], database_path=database_path)
    assert refreshed is not None
    assert refreshed["creation_status"] == "failed"
    assert refreshed["failure"]["code"] == "candidate_profile_source_expired"
    assert refreshed["capabilities"]["view_source"] is False
    with pytest.raises(ValueError, match="candidate_profile_source_purged"):
        sqlite_store.get_candidate_profile_source(created["attempt_id"], database_path=database_path)
        assert conn.execute(
            "SELECT setting_value_json FROM pipeline_settings WHERE setting_key = ?",
            ("pipeline.final_top_n",),
        ).fetchone()[0] == "7"
        assert conn.execute(
            "SELECT COUNT(*) FROM configuration_resources"
        ).fetchone()[0] == 6


def test_candidate_profile_get_reconciles_expired_processing_attempt(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    created = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="Profile",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=b"# Alex\n",
        idempotency_key="get-stale-attempt",
        database_path=database_path,
    )
    claimed = sqlite_store.claim_candidate_profile_processing(
        created["attempt_id"], stage="base_mapping", expected_revision=1, lease_seconds=60,
        database_path=database_path,
    )
    expired = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            "UPDATE candidate_profile_creation_attempts SET lease_expires_at=? WHERE attempt_id=?",
            (expired.isoformat(), created["attempt_id"]),
        )
        conn.commit()

    refreshed = sqlite_store.get_candidate_profile_creation_attempt(
        claimed["attempt_id"], database_path=database_path
    )

    assert refreshed is not None
    assert refreshed["creation_status"] == "failed"
    assert refreshed["failure"]["code"] == "candidate_profile_processing_abandoned"
    assert refreshed["capabilities"]["retry"] is True


def test_candidate_profile_retry_resumes_failed_processing_stage(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    created = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="Profile",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=b"# Alex\n",
        idempotency_key="create-retry",
        database_path=database_path,
    )
    claimed = sqlite_store.claim_candidate_profile_processing(
        created["attempt_id"],
        stage="base_mapping",
        expected_revision=created["revision"],
        lease_seconds=60,
        database_path=database_path,
    )
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)
    future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30)
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            "UPDATE candidate_profile_creation_attempts SET lease_expires_at=?, source_purge_after=? WHERE attempt_id=?",
            (past.isoformat(), future.isoformat(), created["attempt_id"]),
        )
        conn.commit()
    sqlite_store.reconcile_candidate_profile_attempts(
        now=datetime.datetime.now(datetime.timezone.utc), database_path=database_path
    )
    failed = sqlite_store.get_candidate_profile_creation_attempt(
        created["attempt_id"], database_path=database_path
    )
    assert failed is not None

    retried = sqlite_store.retry_candidate_profile_creation_attempt(
        created["attempt_id"],
        expected_revision=failed["revision"],
        idempotency_key="retry-1",
        database_path=database_path,
    )

    assert retried["creation_status"] == "extracting_base"
    assert retried["processing"]["stage"] == "base_mapping"
    assert retried["processing"]["claim_id"] != claimed["processing"]["claim_id"]
    assert retried["failure"] is None
    assert sqlite_store.get_candidate_profile_source(
        created["attempt_id"], database_path=database_path
    )["content"] == b"# Alex\n"


def test_candidate_profile_stage_failure_requires_current_claim(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    created = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="Profile",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=b"# Alex\n",
        idempotency_key="create-failure",
        database_path=database_path,
    )
    claimed = sqlite_store.claim_candidate_profile_processing(
        created["attempt_id"], stage="base_mapping", expected_revision=1, lease_seconds=60,
        database_path=database_path,
    )

    with pytest.raises(ValueError, match="candidate_profile_processing_claim_conflict"):
        sqlite_store.fail_candidate_profile_stage(
            created["attempt_id"], claim_id="wrong", expected_revision=2,
            code="candidate_profile_llm_unavailable", message="Model unavailable.",
            retryable=True, stage="base_mapping", database_path=database_path,
        )
    failed = sqlite_store.fail_candidate_profile_stage(
        created["attempt_id"], claim_id=claimed["processing"]["claim_id"], expected_revision=2,
        code="candidate_profile_llm_unavailable", message="Model unavailable.",
        retryable=True, stage="base_mapping", database_path=database_path,
    )

    assert failed["creation_status"] == "failed"
    assert failed["failure"]["code"] == "candidate_profile_llm_unavailable"
    assert failed["capabilities"]["retry"] is True


def test_provider_schema_has_no_secret_bearing_columns() -> None:
    with sqlite3.connect(":memory:") as conn:
        sqlite_store._ensure_control_plane_schema(conn)

        columns = {
            table: {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
            for table in (
                "custom_api_providers",
                "api_provider_connections",
                "api_provider_models",
            )
        }

        assert "credential_account" in columns["api_provider_connections"]
        assert not {
            "api_key",
            "api_key_value",
            "authorization",
            "authorization_header",
            "secret",
        } & set().union(*columns.values())


def test_provider_persistence_enforces_revisions_uniqueness_and_secret_boundary(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    provider = sqlite_store.create_custom_api_provider(
        "provider-1",
        display_name="Local Gateway",
        compatibility="openai",
        database_path=database_path,
    )
    assert provider["revision"] == 1

    provider = sqlite_store.update_custom_api_provider(
        "provider-1",
        display_name="Local Gateway Updated",
        compatibility="openai",
        expected_revision=1,
        database_path=database_path,
    )
    assert provider["revision"] == 2
    with pytest.raises(sqlite_store.ProviderPersistenceRevisionConflict):
        sqlite_store.update_custom_api_provider(
            "provider-1",
            display_name="Stale",
            compatibility="anthropic",
            expected_revision=1,
            database_path=database_path,
        )

    connection = sqlite_store.save_api_provider_connection(
        "provider-1",
        base_url="https://provider.example/v1",
        api_type="responses",
        verification_status="verified",
        verified_at="2026-07-22T12:00:00+00:00",
        credential_account="fitcv/provider/provider-1",
        expected_revision=provider["provider_revision"],
        database_path=database_path,
    )
    assert connection["connection_revision"] == 1
    assert connection["provider_revision"] == 3

    model = sqlite_store.create_api_provider_model(
        "model-record-1",
        provider_id="provider-1",
        model_id="model-alpha",
        validated_connection_revision=1,
        last_tested_at="2026-07-22T12:01:00+00:00",
        expected_revision=connection["provider_revision"],
        database_path=database_path,
    )
    assert model["validation_status"] == "validated"
    with pytest.raises(sqlite3.IntegrityError):
        sqlite_store.create_api_provider_model(
            "model-record-2",
            provider_id="provider-1",
            model_id="model-alpha",
            validated_connection_revision=1,
            last_tested_at="2026-07-22T12:02:00+00:00",
            expected_revision=model["provider_revision"],
            database_path=database_path,
        )

    sqlite_bytes = database_path.read_bytes()
    assert b"credential-secret-canary" not in sqlite_bytes
    assert sqlite_store.list_custom_api_providers(database_path=database_path) == [
        {**provider, "provider_revision": model["provider_revision"]}
    ]
    assert sqlite_store.list_api_provider_models(
        "provider-1", database_path=database_path
    ) == [model]


def test_provider_read_getters_do_not_create_missing_state(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    sqlite_store.initialize_control_plane_database(
        database_path, tmp_path / "missing-profile.yaml"
    )
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "INSERT INTO custom_api_providers "
            "(provider_id, display_name, compatibility, revision, created_at, updated_at) "
            "VALUES ('provider-missing-state', 'Missing State', 'openai', 1, 'now', 'now')"
        )
        connection.commit()

    statements: list[str] = []
    original_connect = sqlite_store.sqlite3.connect
    aggregate_refresh_job_ids: list[object] = []
    original_refresh = sqlite_store._refresh_run_job_result_aggregates_in_conn

    def traced_refresh(conn: sqlite3.Connection, target_run_id: str, **kwargs: object) -> int:
        aggregate_refresh_job_ids.append(kwargs.get("run_job_ids"))
        return original_refresh(conn, target_run_id, **kwargs)

    def traced_connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    original_state = sqlite_store.sqlite3.connect
    try:
        sqlite_store.sqlite3.connect = traced_connect
        provider = sqlite_store.get_custom_api_provider(
            "provider-missing-state", database_path=database_path
        )
        models = sqlite_store.list_api_provider_models(
            "provider-missing-state", database_path=database_path
        )
    finally:
        sqlite_store.sqlite3.connect = original_state

    assert provider is not None
    assert provider["provider_revision"] is None
    assert models == []
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT 1 FROM api_provider_state WHERE provider_id = ?",
            ("provider-missing-state",),
        ).fetchone() is None
    assert not any(
        statement.lstrip().upper().startswith(
            ("BEGIN", "CREATE", "ALTER", "UPDATE", "INSERT", "DELETE")
        )
        for statement in statements
    )


def test_integration_migration_record_is_idempotent(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"

    assert sqlite_store.integration_migration_applied(
        "provider-cutover-v1", database_path=database_path
    ) is False
    first = sqlite_store.record_integration_migration(
        "provider-cutover-v1",
        details={"migrated": 1},
        database_path=database_path,
    )
    second = sqlite_store.record_integration_migration(
        "provider-cutover-v1",
        details={"migrated": 99},
        database_path=database_path,
    )

    assert second == first
    assert sqlite_store.integration_migration_applied(
        "provider-cutover-v1", database_path=database_path
    ) is True


def test_control_plane_schema_allows_duplicate_profile_names_and_enforces_one_active_default() -> None:
    with sqlite3.connect(":memory:") as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)
        row = (
            "candidate-one", "Candidate", "candidate.yaml", "application/yaml", 1, "sha",
            "succeeded", "active", None, None, 1, 1, "seed-v1", "now", "now", None, 1,
        )
        conn.execute(
            """
            INSERT INTO candidate_profiles (
                candidate_profile_id, profile_name, original_filename, media_type, byte_length,
                input_checksum, creation_status, lifecycle, failure_code, failure_message,
                is_default, sort_order, seed_manifest_revision, created_at, updated_at,
                archived_at, revision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            row,
        )
        duplicate_name = list(row)
        duplicate_name[0] = "candidate-two"
        duplicate_name[5] = "sha2"
        duplicate_name[10] = 0
        conn.execute(
            "INSERT INTO candidate_profiles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            duplicate_name,
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE candidate_profiles SET is_default = 1 WHERE candidate_profile_id = 'candidate-two'")


def test_control_plane_schema_enforces_profile_and_synonym_states() -> None:
    with sqlite3.connect(":memory:") as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO candidate_profiles VALUES (
                    'failed-archived', NULL, 'bad.yaml', 'application/yaml', 3, 'sha',
                    'failed', 'archived', 'invalid_yaml', 'Invalid YAML', 0, 0, NULL,
                    'now', 'now', 'now', 1
                )
                """
            )
        conn.execute(
            """
            INSERT INTO synonym_suggestions (
                suggestion_id, synonym_type, alias, canonical, normalized_alias,
                normalized_canonical, concept_key, review_status, policy_effect,
                created_at, updated_at, revision
            ) VALUES (
                'suggestion-absent', 'skills', 'js', 'javascript', 'js',
                'javascript', 'skills:js:javascript', 'pending', 'absent',
                'now', 'now', 1
            )
            """
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO synonym_suggestions (
                    suggestion_id, synonym_type, alias, canonical, normalized_alias,
                    normalized_canonical, concept_key, review_status, policy_effect,
                    created_at, updated_at, revision
                ) VALUES (
                    'suggestion-none', 'skills', 'ts', 'typescript', 'ts',
                    'typescript', 'skills:ts:typescript', 'pending', 'none',
                    'now', 'now', 1
                )
                """
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO synonym_suggestions (
                    suggestion_id, synonym_type, alias, canonical, normalized_alias,
                    normalized_canonical, concept_key, review_status, policy_effect,
                    created_at, updated_at, revision
                ) VALUES (
                    'suggestion-1', 'skills', 'sql', 'structured query language', 'sql',
                    'structured query language', 'skills:sql:structured query language',
                    'pending', 'active', 'now', 'now', 1
                )
                """
            )


def test_control_plane_schema_requires_one_succeeded_idempotent_response_representation() -> None:
    with sqlite3.connect(":memory:") as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)

        conn.execute(
            """
            INSERT INTO idempotent_actions (
                action_id, action_scope, idempotency_key, request_fingerprint, status,
                response_json, created_at, updated_at
            ) VALUES ('json', 'test', 'json', 'sha-json', 'succeeded', '{}', 'now', 'now')
            """
        )
        conn.execute(
            """
            INSERT INTO idempotent_actions (
                action_id, action_scope, idempotency_key, request_fingerprint, status,
                response_blob, response_media_type, response_filename, response_checksum,
                created_at, updated_at
            ) VALUES (
                'binary', 'test', 'binary', 'sha-binary', 'succeeded', X'504B',
                'application/zip', 'backup.zip', 'sha-response', 'now', 'now'
            )
            """
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO idempotent_actions (
                    action_id, action_scope, idempotency_key, request_fingerprint, status,
                    created_at, updated_at
                ) VALUES ('missing', 'test', 'missing', 'sha-missing', 'succeeded', 'now', 'now')
                """
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO idempotent_actions (
                    action_id, action_scope, idempotency_key, request_fingerprint, status,
                    response_json, response_blob, response_media_type, response_filename,
                    response_checksum, created_at, updated_at
                ) VALUES (
                    'both', 'test', 'both', 'sha-both', 'succeeded', '{}', X'504B',
                    'application/zip', 'backup.zip', 'sha-response', 'now', 'now'
                )
                """
            )


def test_control_plane_schema_rejects_unversioned_existing_database() -> None:
    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE local_pipeline_runs (run_id TEXT PRIMARY KEY, run_json TEXT NOT NULL, created_at TEXT NOT NULL)")

        with pytest.raises(sqlite_store.DatabaseSchemaIncompatibleError) as exc_info:
            sqlite_store._ensure_control_plane_schema(conn)

        assert exc_info.value.code == "database_schema_incompatible"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='local_pipeline_runs'"
        ).fetchone() == ("local_pipeline_runs",)
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='candidate_profiles'"
        ).fetchone() is None


def test_control_plane_schema_rejects_previous_version_database() -> None:
    with sqlite3.connect(":memory:") as conn:
        conn.execute(
            "CREATE TABLE cv_evaluations (cv_evaluation_id TEXT PRIMARY KEY)"
        )
        conn.execute("PRAGMA user_version = 2")

        with pytest.raises(sqlite_store.DatabaseSchemaIncompatibleError) as exc_info:
            sqlite_store._ensure_control_plane_schema(conn)

        assert exc_info.value.found_version == 2

def test_initialize_control_plane_database_seeds_profile_catalog(tmp_path: Path) -> None:
    profile_path = tmp_path / "candidate_profile.yaml"
    profile_path.write_text(
        """
name: Ada Candidate
headline: Data leader
contact:
  email: ada@example.com
experiences:
  - id: exp-1
    role: Data Analyst
    company: Example
    bullets: []
education: []
skills:
  - name: SQL
projects: []
achievements: []
preferences:
  seniority_target: senior
  location_types: [remote]
""".strip()
        + "\n",
        encoding="utf-8",
    )
    database_path = tmp_path / "fitcv.sqlite3"

    sqlite_store.initialize_control_plane_database(database_path, profile_path)

    rows = sqlite_store.list_candidate_profiles(database_path=database_path)
    assert [row["candidate_profile_id"] for row in rows] == [
        "candidate-product-data",
        "candidate-analytics",
        "candidate-platform",
    ]
    assert rows[0]["is_default"] is True
    assert all("profile_json" not in row and row["revision"] == 1 for row in rows)
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM candidate_profiles WHERE creation_status = 'succeeded' AND lifecycle = 'active'"
        ).fetchone()[0] == 3
        assert connection.execute("SELECT COUNT(*) FROM candidate_profile_revisions").fetchone()[0] == 3
    assert sqlite_store.list_startup_warnings(database_path=database_path) == []

def test_initialize_control_plane_database_keeps_empty_catalog_with_setup_warning(
    tmp_path: Path,
) -> None:
    profile_path = tmp_path / "candidate_profile.yaml"
    profile_path.write_text("name: invalid\n", encoding="utf-8")
    database_path = tmp_path / "fitcv.sqlite3"

    sqlite_store.initialize_control_plane_database(database_path, profile_path)

    assert sqlite_store.list_candidate_profiles(database_path=database_path) == []
    warnings = sqlite_store.list_startup_warnings(database_path=database_path)
    assert [warning["code"] for warning in warnings] == ["candidate_profile_setup_required"]
    assert "candidate profile" in warnings[0]["message"].lower()
    assert warnings[0]["action"] == "Update candidate_profile.yaml, then reset the database."


def test_candidate_profile_attempt_retains_source_and_uses_revision_cas(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    content = b"# Alex Morgan\n"

    created = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="Analytics Profile",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=content,
        idempotency_key="create-1",
        database_path=database_path,
    )

    assert created["creation_status"] == "uploaded"
    assert created["revision"] == 1
    source = sqlite_store.get_candidate_profile_source(created["attempt_id"], database_path=database_path)
    assert source is not None
    assert source["content"] == content
    assert source["checksum"] == hashlib.sha256(content).hexdigest()

    with pytest.raises(ValueError, match="candidate_profile_revision_conflict"):
        sqlite_store.claim_candidate_profile_processing(
            created["attempt_id"],
            stage="base_mapping",
            expected_revision=2,
            lease_seconds=60,
            database_path=database_path,
        )

    claimed = sqlite_store.claim_candidate_profile_processing(
        created["attempt_id"],
        stage="base_mapping",
        expected_revision=1,
        lease_seconds=60,
        database_path=database_path,
    )
    assert claimed["creation_status"] == "extracting_base"
    assert claimed["revision"] == 2
    assert claimed["processing"]["claim_id"]


def test_candidate_profile_same_source_can_start_multiple_attempts(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    content = b"# Alex Morgan\n"

    first = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="First",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=content,
        idempotency_key="create-repeat-1",
        database_path=database_path,
    )
    second = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="Second",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=content,
        idempotency_key="create-repeat-2",
        database_path=database_path,
    )

    assert first["attempt_id"] != second["attempt_id"]
    assert first["source_document"]["source_document_id"] != second["source_document"]["source_document_id"]
    assert first["source_document"]["checksum"] == second["source_document"]["checksum"]

def test_candidate_profile_stage_publication_requires_claim_and_is_append_only(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    created = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="Analytics Profile",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=b"# Alex Morgan\n",
        idempotency_key="create-publish",
        database_path=database_path,
    )
    claimed = sqlite_store.claim_candidate_profile_processing(
        created["attempt_id"],
        stage="base_mapping",
        expected_revision=created["revision"],
        lease_seconds=60,
        database_path=database_path,
    )
    source_blocks = [
        {
            "block_id": "block-name",
            "kind": "paragraph",
            "locator": {"kind": "markdown_lines", "start": 1, "end": 1},
            "text": "Alex Morgan",
            "checksum": hashlib.sha256(b"Alex Morgan").hexdigest(),
        }
    ]
    result = {
        "document": {"name": "Alex Morgan", "experiences": []},
        "annotations": {"/name": {"origin": "deterministic", "source_block_ids": ["block-name"]}},
        "fingerprint": "baseline-fingerprint-1",
        "runtime_evidence": None,
    }

    with pytest.raises(ValueError, match="candidate_profile_processing_claim_conflict"):
        sqlite_store.publish_candidate_profile_stage_result(
            created["attempt_id"],
            stage="baseline",
            claim_id="wrong-claim",
            expected_revision=claimed["revision"],
            result=result,
            source_blocks=source_blocks,
            database_path=database_path,
        )

    published = sqlite_store.publish_candidate_profile_stage_result(
        created["attempt_id"],
        stage="baseline",
        claim_id=claimed["processing"]["claim_id"],
        expected_revision=claimed["revision"],
        result=result,
        source_blocks=source_blocks,
        database_path=database_path,
    )

    assert published["creation_status"] == "base_review"
    assert published["revision"] == 3
    assert published["processing"]["claim_id"] is None
    assert sqlite_store.get_candidate_profile_source_block(
        created["attempt_id"], "block-name", database_path=database_path
    ) == {
        "source_block_id": "block-name",
        "text": "Alex Morgan",
        "locator": {"kind": "markdown_lines", "start": 1, "end": 1},
        "kind": "paragraph",
        "checksum": hashlib.sha256(b"Alex Morgan").hexdigest(),
    }
    review = sqlite_store.get_candidate_profile_review(
        created["attempt_id"], "baseline", database_path=database_path
    )
    assert review is not None
    assert review["fingerprint"] == "baseline-fingerprint-1"
    assert review["document"]["name"] == "Alex Morgan"
    with sqlite3.connect(database_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_source_blocks").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_baseline_snapshots").fetchone()[0] == 1

    retried = sqlite_store.claim_candidate_profile_processing(
        created["attempt_id"],
        stage="base_mapping",
        expected_revision=published["revision"],
        lease_seconds=60,
        database_path=database_path,
    )
    republished = sqlite_store.publish_candidate_profile_stage_result(
        created["attempt_id"],
        stage="baseline",
        claim_id=retried["processing"]["claim_id"],
        expected_revision=retried["revision"],
        result=result,
        source_blocks=source_blocks,
        database_path=database_path,
    )

    assert republished["creation_status"] == "base_review"
    with sqlite3.connect(database_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_source_blocks").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_baseline_snapshots").fetchone()[0] == 1

    conflicted = sqlite_store.claim_candidate_profile_processing(
        created["attempt_id"],
        stage="base_mapping",
        expected_revision=republished["revision"],
        lease_seconds=60,
        database_path=database_path,
    )
    with pytest.raises(ValueError, match="candidate_profile_source_block_conflict"):
        sqlite_store.publish_candidate_profile_stage_result(
            created["attempt_id"],
            stage="baseline",
            claim_id=conflicted["processing"]["claim_id"],
            expected_revision=conflicted["revision"],
            result=result,
            source_blocks=[{**source_blocks[0], "text": "Changed"}],
            database_path=database_path,
        )


def test_candidate_profile_regeneration_claims_same_stage_without_deleting_draft(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    created = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="Analytics Profile",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=b"# Alex Morgan\n",
        idempotency_key="create-regenerate",
        database_path=database_path,
    )
    claimed = sqlite_store.claim_candidate_profile_processing(
        created["attempt_id"], stage="base_mapping", expected_revision=1, lease_seconds=60,
        database_path=database_path,
    )
    published = sqlite_store.publish_candidate_profile_stage_result(
        created["attempt_id"],
        stage="baseline",
        claim_id=claimed["processing"]["claim_id"],
        expected_revision=claimed["revision"],
        result={
            "document": {"name": "Alex Morgan", "summary": "Original"},
            "annotations": {"/summary": {"regenerable": True, "source_block_ids": []}},
            "fingerprint": "baseline-regenerate-1",
            "runtime_evidence": None,
        },
        source_blocks=[],
        database_path=database_path,
    )

    regenerating = sqlite_store.regenerate_candidate_profile_review(
        created["attempt_id"],
        "baseline",
        expected_revision=published["revision"],
        targets=["/summary"],
        idempotency_key="regenerate-summary",
        database_path=database_path,
    )

    assert regenerating["creation_status"] == "extracting_base"
    assert regenerating["processing"]["stage"] == "base_mapping"
    assert sqlite_store.get_candidate_profile_review(
        created["attempt_id"], "baseline", database_path=database_path
    )["document"]["summary"] == "Original"

    unchanged = sqlite_store.publish_candidate_profile_stage_result(
        created["attempt_id"],
        stage="baseline",
        claim_id=regenerating["processing"]["claim_id"],
        expected_revision=regenerating["revision"],
        result={
            "document": {"name": "Alex Morgan", "summary": "Original"},
            "annotations": {"/summary": {"regenerable": True, "source_block_ids": []}},
            "fingerprint": "baseline-regenerate-1",
            "runtime_evidence": {"status": "succeeded"},
        },
        database_path=database_path,
    )

    assert unchanged["creation_status"] == "base_review"
    assert unchanged["revision"] == 5
    with sqlite3.connect(database_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_baseline_snapshots").fetchone()[0] == 1


def test_undo_candidate_profile_regeneration_restores_latest_review_snapshot(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    created = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="Analytics Profile",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=b"# Alex Morgan\n",
        idempotency_key="create-undo-regeneration",
        database_path=database_path,
    )
    claimed = sqlite_store.claim_candidate_profile_processing(
        created["attempt_id"], stage="base_mapping", expected_revision=1, lease_seconds=60,
        database_path=database_path,
    )
    published = sqlite_store.publish_candidate_profile_stage_result(
        created["attempt_id"],
        stage="baseline",
        claim_id=claimed["processing"]["claim_id"],
        expected_revision=claimed["revision"],
        result={
            "document": {"name": "Alex Morgan", "summary": "Original"},
            "annotations": {"/summary": {"regenerable": True, "source_block_ids": []}},
            "fingerprint": "baseline-undo-original",
            "runtime_evidence": None,
        },
        source_blocks=[],
        database_path=database_path,
    )
    regenerating = sqlite_store.regenerate_candidate_profile_review(
        created["attempt_id"],
        "baseline",
        expected_revision=published["revision"],
        targets=["/summary"],
        idempotency_key="regenerate-before-undo",
        database_path=database_path,
    )
    regenerated = sqlite_store.publish_candidate_profile_stage_result(
        created["attempt_id"],
        stage="baseline",
        claim_id=regenerating["processing"]["claim_id"],
        expected_revision=regenerating["revision"],
        result={
            "document": {"name": "Alex Morgan", "summary": "Regenerated"},
            "annotations": {"/summary": {"regenerable": True, "source_block_ids": []}},
            "fingerprint": "baseline-undo-regenerated",
            "runtime_evidence": {"status": "succeeded"},
        },
        source_blocks=[],
        database_path=database_path,
    )

    assert sqlite_store.get_candidate_profile_review(
        created["attempt_id"], "baseline", database_path=database_path
    )["capabilities"]["undo_regeneration"] is True

    undone = sqlite_store.undo_candidate_profile_regeneration(
        created["attempt_id"],
        "baseline",
        expected_revision=regenerated["revision"],
        idempotency_key="undo-regeneration",
        database_path=database_path,
    )

    assert undone["document"]["summary"] == "Original"
    assert undone["fingerprint"] == "baseline-undo-original"
    assert undone["revision"] == regenerated["revision"] + 1
    assert undone["capabilities"]["undo_regeneration"] is False
    assert sqlite_store.undo_candidate_profile_regeneration(
        created["attempt_id"],
        "baseline",
        expected_revision=regenerated["revision"],
        idempotency_key="undo-regeneration",
        database_path=database_path,
    ) == undone
    with pytest.raises(ValueError, match="candidate_profile_regeneration_undo_unavailable"):
        sqlite_store.undo_candidate_profile_regeneration(
            created["attempt_id"],
            "baseline",
            expected_revision=undone["revision"],
            idempotency_key="undo-regeneration-again",
            database_path=database_path,
        )


def _candidate_profile_v2_review_documents() -> tuple[dict[str, object], dict[str, object]]:
    import yaml

    canonical = yaml.safe_load(Path("data/candidate_profile.v2.sample.yaml").read_text(encoding="utf-8"))
    derived_keys = {"skills", "role_families", "domain_tags", "responsibility_themes"}
    baseline = {
        key: value
        for key, value in canonical.items()
        if key != "schema_version" and key not in derived_keys
    }
    baseline.setdefault("headline", None)
    baseline.setdefault("summary", None)
    derived = {key: canonical.get(key, []) for key in derived_keys}
    return baseline, derived


def _candidate_profile_ready_to_confirm(
    database_path: Path, *, idempotency_prefix: str = ""
) -> tuple[dict[str, object], dict[str, object]]:
    from fitcv_cp.candidate_profile_service import approve_review

    baseline, derived = _candidate_profile_v2_review_documents()
    created = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="Analytics Profile",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=b"# Alex Example\n",
        idempotency_key=f"{idempotency_prefix}create-confirm",
        database_path=database_path,
    )
    claimed = sqlite_store.claim_candidate_profile_processing(
        created["attempt_id"],
        stage="base_mapping",
        expected_revision=created["revision"],
        lease_seconds=60,
        database_path=database_path,
    )
    baseline_approval = approve_review("baseline", baseline, expected_fingerprint=None)
    published = sqlite_store.publish_candidate_profile_stage_result(
        created["attempt_id"],
        stage="baseline",
        claim_id=claimed["processing"]["claim_id"],
        expected_revision=claimed["revision"],
        result={
            "document": baseline,
            "annotations": {},
            "fingerprint": baseline_approval["fingerprint"],
            "runtime_evidence": None,
        },
        source_blocks=[],
        database_path=database_path,
    )
    patched = sqlite_store.patch_candidate_profile_review(
        created["attempt_id"],
        "baseline",
        expected_revision=published["revision"],
        operations=[{"operation": "replace", "path": "/headline", "value": "Analytics Engineer"}],
        idempotency_key=f"{idempotency_prefix}patch-headline",
        database_path=database_path,
    )
    approved_baseline = sqlite_store.approve_candidate_profile_review(
        created["attempt_id"],
        "baseline",
        expected_revision=patched["revision"],
        expected_fingerprint=patched["fingerprint"],
        idempotency_key=f"{idempotency_prefix}approve-baseline",
        database_path=database_path,
    )
    derived_approval = approve_review(
        "derived",
        derived,
        expected_fingerprint=None,
        baseline_fingerprint=patched["fingerprint"],
    )
    published_derived = sqlite_store.publish_candidate_profile_stage_result(
        created["attempt_id"],
        stage="derived",
        claim_id=approved_baseline["processing"]["claim_id"],
        expected_revision=approved_baseline["revision"],
        result={
            "document": derived,
            "annotations": {},
            "fingerprint": derived_approval["fingerprint"],
            "baseline_fingerprint": patched["fingerprint"],
            "runtime_evidence": None,
        },
        database_path=database_path,
    )
    approved_derived = sqlite_store.approve_candidate_profile_review(
        created["attempt_id"],
        "derived",
        expected_revision=published_derived["revision"],
        expected_fingerprint=published_derived["fingerprints"]["derived_draft"],
        expected_baseline_fingerprint=patched["fingerprint"],
        idempotency_key=f"{idempotency_prefix}approve-derived",
        database_path=database_path,
    )
    return approved_derived, patched


def test_candidate_profile_baseline_approval_rejects_empty_evidence_atomically(
    tmp_path: Path,
) -> None:
    from fitcv_cp.candidate_profile_service import _BASELINE_COLLECTIONS, approve_review

    baseline, _ = _candidate_profile_v2_review_documents()
    empty_baseline = dict(baseline)
    for section in _BASELINE_COLLECTIONS:
        empty_baseline[section] = []

    created = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="Empty Evidence Profile",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=b"# Empty Evidence\n",
        idempotency_key="create-empty-evidence",
        database_path=tmp_path / "fitcv_cp.sqlite3",
    )
    claimed = sqlite_store.claim_candidate_profile_processing(
        created["attempt_id"],
        stage="base_mapping",
        expected_revision=created["revision"],
        lease_seconds=60,
        database_path=tmp_path / "fitcv_cp.sqlite3",
    )
    published = sqlite_store.publish_candidate_profile_stage_result(
        created["attempt_id"],
        stage="baseline",
        claim_id=claimed["processing"]["claim_id"],
        expected_revision=claimed["revision"],
        result={
            "document": empty_baseline,
            "annotations": {},
            "fingerprint": approve_review(
                "baseline", empty_baseline, expected_fingerprint=None
            )["fingerprint"],
            "runtime_evidence": None,
        },
        source_blocks=[],
        database_path=tmp_path / "fitcv_cp.sqlite3",
    )
    with sqlite3.connect(tmp_path / "fitcv_cp.sqlite3") as conn:
        before = conn.execute(
            """
            SELECT revision, creation_status, approved_baseline_fingerprint,
                   processing_stage, processing_claim_id, processing_attempt,
                   lease_expires_at, next_action
            FROM candidate_profile_creation_attempts
            WHERE attempt_id=?
            """,
            (created["attempt_id"],),
        ).fetchone()

    with pytest.raises(ValueError, match="candidate_profile_no_evidence"):
        sqlite_store.approve_candidate_profile_review(
            created["attempt_id"],
            "baseline",
            expected_revision=published["revision"],
            expected_fingerprint=published["fingerprints"]["baseline_draft"],
            idempotency_key="approve-empty-evidence",
            database_path=tmp_path / "fitcv_cp.sqlite3",
        )

    with sqlite3.connect(tmp_path / "fitcv_cp.sqlite3") as conn:
        after = conn.execute(
            """
            SELECT revision, creation_status, approved_baseline_fingerprint,
                   processing_stage, processing_claim_id, processing_attempt,
                   lease_expires_at, next_action
            FROM candidate_profile_creation_attempts
            WHERE attempt_id=?
            """,
            (created["attempt_id"],),
        ).fetchone()
        idempotent_rows = conn.execute(
            "SELECT COUNT(*) FROM idempotent_actions WHERE action_scope=? AND idempotency_key=?",
            (
                f"candidate_profile:{created['attempt_id']}:baseline:approve",
                "approve-empty-evidence",
            ),
        ).fetchone()[0]
    assert after == before
    assert idempotent_rows == 0


def test_discard_candidate_profile_creation_attempt_hides_draft_and_preserves_confirmed_profile(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    draft = sqlite_store.create_candidate_profile_creation_attempt(
        profile_name="Disposable Draft",
        original_filename="candidate.md",
        media_type="text/markdown",
        content=b"# Draft\n",
        idempotency_key="create-disposable-draft",
        database_path=database_path,
    )
    assert sqlite_store.query_candidate_profile_creation_attempts(database_path=database_path)["total"] == 1
    discarded = sqlite_store.discard_candidate_profile_creation_attempt(
        draft["attempt_id"],
        expected_revision=draft["revision"],
        idempotency_key="discard-disposable-draft",
        database_path=database_path,
    )
    assert discarded == {"attempt_id": draft["attempt_id"], "discarded": True}
    assert sqlite_store.get_candidate_profile_creation_attempt(draft["attempt_id"], database_path=database_path) is None
    assert sqlite_store.query_candidate_profile_creation_attempts(database_path=database_path)["total"] == 0

    ready, _ = _candidate_profile_ready_to_confirm(database_path)
    with sqlite_store._sqlite_connection(database_path) as conn:
        confirmation = sqlite_store._candidate_profile_confirmation_in_transaction(conn, ready["attempt_id"])
    confirmed = sqlite_store.confirm_candidate_profile_creation_attempt(
        ready["attempt_id"],
        expected_revision=ready["revision"],
        expected_baseline_fingerprint=ready["fingerprints"]["approved_baseline"],
        expected_derived_fingerprint=ready["fingerprints"]["approved_derived"],
        expected_confirmation_fingerprint=confirmation["fingerprint"],
        idempotency_key="confirm-discard-guard",
        database_path=database_path,
    )
    confirmed_attempt = sqlite_store.get_candidate_profile_creation_attempt(
        ready["attempt_id"], database_path=database_path
    )
    assert confirmed_attempt is not None
    with pytest.raises(ValueError, match="candidate_profile_discard_confirmed"):
        sqlite_store.discard_candidate_profile_creation_attempt(
            ready["attempt_id"],
            expected_revision=confirmed_attempt["revision"],
            idempotency_key="discard-confirmed-profile",
            database_path=database_path,
        )
    assert sqlite_store.get_candidate_profile_detail(confirmed["profile_id"], database_path=database_path) is not None
    assert sqlite_store.query_candidate_profile_creation_attempts(database_path=database_path)["total"] == 0


def test_update_candidate_profile_creates_immutable_successor_with_cas_and_replay(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    ready, _ = _candidate_profile_ready_to_confirm(database_path)
    with sqlite_store._sqlite_connection(database_path) as conn:
        confirmation = sqlite_store._candidate_profile_confirmation_in_transaction(conn, ready["attempt_id"])
    confirmed = sqlite_store.confirm_candidate_profile_creation_attempt(
        ready["attempt_id"],
        expected_revision=ready["revision"],
        expected_baseline_fingerprint=ready["fingerprints"]["approved_baseline"],
        expected_derived_fingerprint=ready["fingerprints"]["approved_derived"],
        expected_confirmation_fingerprint=confirmation["fingerprint"],
        idempotency_key="confirm-successor-test",
        database_path=database_path,
    )
    current = sqlite_store.get_candidate_profile_detail(confirmed["profile_id"], database_path=database_path)
    assert current is not None
    canonical = dict(current["profile"]["canonical"])
    canonical["headline"] = "Updated Analytics Engineer"

    updated = sqlite_store.update_candidate_profile(
        confirmed["profile_id"],
        canonical=canonical,
        expected_revision=confirmed["revision"],
        idempotency_key="successor-update",
        profile_name="Updated Analytics Profile",
        database_path=database_path,
    )
    assert updated["revision"] == confirmed["revision"] + 1
    assert updated["profile"]["canonical"]["headline"] == "Updated Analytics Engineer"
    assert sqlite_store.update_candidate_profile(
        confirmed["profile_id"],
        canonical=canonical,
        expected_revision=confirmed["revision"],
        idempotency_key="successor-update",
        profile_name="Updated Analytics Profile",
        database_path=database_path,
    ) == updated

    with pytest.raises(ValueError, match="candidate_profile_revision_conflict"):
        sqlite_store.update_candidate_profile(
            confirmed["profile_id"],
            canonical=canonical,
            expected_revision=confirmed["revision"],
            idempotency_key="stale-successor-update",
            database_path=database_path,
        )

    archived = sqlite_store.transition_candidate_profile_lifecycle(
        confirmed["profile_id"],
        lifecycle="archived",
        expected_revision=updated["revision"],
        database_path=database_path,
    )
    with pytest.raises(ValueError, match="candidate_profile_archived"):
        sqlite_store.update_candidate_profile(
            confirmed["profile_id"],
            canonical=canonical,
            expected_revision=archived["revision"],
            idempotency_key="archived-successor-update",
            database_path=database_path,
        )

    with sqlite3.connect(database_path) as conn:
        revisions = conn.execute(
            "SELECT revision, profile_json FROM candidate_profile_revisions WHERE candidate_profile_id=? ORDER BY revision",
            (confirmed["profile_id"],),
        ).fetchall()
    assert revisions[0][0] == confirmed["revision"]
    assert "Updated Analytics Engineer" not in revisions[0][1]


def test_candidate_profile_lifecycle_preserves_revision_payload_and_run_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    ready, _ = _candidate_profile_ready_to_confirm(database_path)
    with sqlite_store._sqlite_connection(database_path) as conn:
        confirmation = sqlite_store._candidate_profile_confirmation_in_transaction(conn, ready["attempt_id"])
    created = sqlite_store.confirm_candidate_profile_creation_attempt(
        ready["attempt_id"],
        expected_revision=ready["revision"],
        expected_baseline_fingerprint=confirmation["approval_fingerprints"]["baseline"],
        expected_derived_fingerprint=confirmation["approval_fingerprints"]["derived"],
        expected_confirmation_fingerprint=confirmation["fingerprint"],
        idempotency_key="lifecycle-confirm",
        database_path=database_path,
    )
    current = sqlite_store.get_candidate_profile_detail(created["profile_id"], database_path=database_path)
    assert current is not None
    canonical = dict(current["profile"]["canonical"])
    canonical["headline"] = "Updated Analytics Engineer"
    updated = sqlite_store.update_candidate_profile(
        created["profile_id"],
        canonical=canonical,
        expected_revision=created["revision"],
        idempotency_key="lifecycle-update",
        database_path=database_path,
    )
    with sqlite3.connect(database_path) as conn:
        before_lifecycle = conn.execute(
            "SELECT revision, profile_json, checksum FROM candidate_profile_revisions "
            "WHERE candidate_profile_id=? ORDER BY revision",
            (created["profile_id"],),
        ).fetchall()

    archived = sqlite_store.transition_candidate_profile_lifecycle(
        created["profile_id"],
        lifecycle="archived",
        expected_revision=updated["revision"],
        database_path=database_path,
    )
    assert archived["revision"] == updated["revision"] + 1
    assert archived["overview"] == canonical
    assert archived["profile"]["canonical"] == canonical
    assert archived["capabilities"]["use_for_run"] is False

    restored = sqlite_store.transition_candidate_profile_lifecycle(
        created["profile_id"],
        lifecycle="active",
        expected_revision=archived["revision"],
        database_path=database_path,
    )
    assert restored["revision"] == archived["revision"] + 1
    assert restored["overview"] == canonical
    assert restored["profile"]["canonical"] == canonical
    assert restored["capabilities"]["use_for_run"] is True

    archived_again = sqlite_store.transition_candidate_profile_lifecycle(
        created["profile_id"],
        lifecycle="archived",
        expected_revision=restored["revision"],
        database_path=database_path,
    )
    restored_again = sqlite_store.transition_candidate_profile_lifecycle(
        created["profile_id"],
        lifecycle="active",
        expected_revision=archived_again["revision"],
        database_path=database_path,
    )
    assert restored_again["revision"] == restored["revision"] + 2
    assert restored_again["profile"]["canonical"] == canonical
    assert restored_again["capabilities"]["use_for_run"] is True

    with sqlite3.connect(database_path) as conn:
        revisions = conn.execute(
            "SELECT revision, profile_revision_id, profile_json, checksum "
            "FROM candidate_profile_revisions WHERE candidate_profile_id=? ORDER BY revision",
            (created["profile_id"],),
        ).fetchall()
        current_revision = conn.execute(
            "SELECT revision FROM candidate_profiles WHERE candidate_profile_id=?",
            (created["profile_id"],),
        ).fetchone()[0]
    assert current_revision == restored_again["revision"]
    assert [row[0] for row in revisions] == [1, 2, 3, 4, 5, 6]
    assert revisions[0][2:] == before_lifecycle[0][1:]
    assert all(row[2:] == revisions[1][2:] for row in revisions[2:])
    assert restored_again["profile_revision_id"] == revisions[-1][1]

    run = _make_run("run-restored-profile")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(database_path))
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "strict_candidate_profile": True,
            "candidate_profile_id": created["profile_id"],
            "jobs_snapshot_json": "[{\"title\":\"Analyst\"}]",
            "jobs_manifest_json": "{}",
        },
        jobs=[{"title": "Analyst"}],
    )
    with sqlite3.connect(database_path) as conn:
        snapshot = conn.execute(
            "SELECT candidate_profile_id, candidate_profile_revision_id, candidate_profile_revision, "
            "candidate_profile_checksum, candidate_profile_json FROM run_inputs WHERE run_id=?",
            (run.run_id,),
        ).fetchone()
    assert snapshot[:4] == (
        created["profile_id"],
        restored_again["profile_revision_id"],
        restored_again["revision"],
        restored_again["profile"]["checksum"],
    )
    profile_snapshot = json.loads(snapshot[4])
    provenance = profile_snapshot.pop("_runtime_compatibility")
    assert profile_snapshot == canonical
    assert provenance["managed_candidate_profile_provenance"] is True
    assert provenance["candidate_profile_id"] == created["profile_id"]
    assert provenance["candidate_profile_revision"] == restored_again["revision"]
    assert provenance["candidate_profile_checksum"] == restored_again["profile"]["checksum"]


def test_update_candidate_profile_preserves_existing_run_snapshot(tmp_path: Path) -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    ready, _ = _candidate_profile_ready_to_confirm(database_path)
    with sqlite_store._sqlite_connection(database_path) as conn:
        confirmation = sqlite_store._candidate_profile_confirmation_in_transaction(conn, ready["attempt_id"])
    profile = sqlite_store.confirm_candidate_profile_creation_attempt(
        ready["attempt_id"],
        expected_revision=ready["revision"],
        expected_baseline_fingerprint=ready["fingerprints"]["approved_baseline"],
        expected_derived_fingerprint=ready["fingerprints"]["approved_derived"],
        expected_confirmation_fingerprint=confirmation["fingerprint"],
        idempotency_key="confirm-snapshot-test",
        database_path=database_path,
    )
    current = sqlite_store.get_candidate_profile_detail(profile["profile_id"], database_path=database_path)
    assert current is not None
    canonical = dict(current["profile"]["canonical"])
    run = _make_run("run-profile-update-snapshot")
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "strict_candidate_profile": True,
            "candidate_profile_id": profile["profile_id"],
            "jobs_snapshot_json": "[{\"title\":\"Analyst\"}]",
            "jobs_manifest_json": "{}",
        },
        jobs=[{"title": "Analyst"}],
    )
    with sqlite3.connect(database_path) as connection:
        before = connection.execute(
            "SELECT candidate_profile_id, candidate_profile_revision_id, candidate_profile_json FROM run_inputs WHERE run_id=?",
            (run.run_id,),
        ).fetchone()

    canonical["headline"] = "Changed After Run"
    sqlite_store.update_candidate_profile(
        profile["profile_id"],
        canonical=canonical,
        expected_revision=profile["revision"],
        idempotency_key="snapshot-preservation-update",
        database_path=database_path,
    )
    with sqlite3.connect(database_path) as connection:
        after = connection.execute(
            "SELECT candidate_profile_id, candidate_profile_revision_id, candidate_profile_json FROM run_inputs WHERE run_id=?",
            (run.run_id,),
        ).fetchone()
    assert after == before


def test_candidate_profile_attempt_exposes_approval_timestamps(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    ready, _ = _candidate_profile_ready_to_confirm(database_path)

    with sqlite3.connect(database_path) as conn:
        baseline_created_at = conn.execute(
            "SELECT created_at FROM candidate_profile_baseline_snapshots WHERE attempt_id=? AND fingerprint=?",
            (ready["attempt_id"], ready["fingerprints"]["approved_baseline"]),
        ).fetchone()[0]
        derived_created_at = conn.execute(
            "SELECT created_at FROM candidate_profile_derived_snapshots WHERE attempt_id=? AND fingerprint=?",
            (ready["attempt_id"], ready["fingerprints"]["approved_derived"]),
        ).fetchone()[0]

    assert ready["approval_timestamps"] == {
        "baseline": baseline_created_at,
        "derived": derived_created_at,
    }


def test_candidate_profile_review_and_confirmation_are_cas_and_idempotent(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    ready, patched = _candidate_profile_ready_to_confirm(database_path)

    assert ready["creation_status"] == "ready_to_confirm"
    assert ready["fingerprints"]["approved_baseline"] == patched["fingerprint"]
    confirmation = sqlite_store.get_candidate_profile_confirmation(
        ready["attempt_id"], database_path=database_path
    )
    assert confirmation is not None
    confirmed = sqlite_store.confirm_candidate_profile_creation_attempt(
        ready["attempt_id"],
        expected_revision=ready["revision"],
        expected_baseline_fingerprint=confirmation["approval_fingerprints"]["baseline"],
        expected_derived_fingerprint=confirmation["approval_fingerprints"]["derived"],
        expected_confirmation_fingerprint=confirmation["fingerprint"],
        idempotency_key="confirm-1",
        database_path=database_path,
    )
    replay = sqlite_store.confirm_candidate_profile_creation_attempt(
        ready["attempt_id"],
        expected_revision=ready["revision"],
        expected_baseline_fingerprint=confirmation["approval_fingerprints"]["baseline"],
        expected_derived_fingerprint=confirmation["approval_fingerprints"]["derived"],
        expected_confirmation_fingerprint=confirmation["fingerprint"],
        idempotency_key="confirm-1",
        database_path=database_path,
    )
    replay_with_new_key = sqlite_store.confirm_candidate_profile_creation_attempt(
        ready["attempt_id"],
        expected_revision=ready["revision"],
        expected_baseline_fingerprint=confirmation["approval_fingerprints"]["baseline"],
        expected_derived_fingerprint=confirmation["approval_fingerprints"]["derived"],
        expected_confirmation_fingerprint=confirmation["fingerprint"],
        idempotency_key="confirm-2",
        database_path=database_path,
    )

    assert replay["profile_id"] == confirmed["profile_id"] == replay_with_new_key["profile_id"]
    assert confirmed["overview"] == confirmation["profile"]["canonical"]
    with sqlite3.connect(database_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_profiles").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_revisions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_baseline_snapshots").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_derived_snapshots").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_review_batches").fetchone()[0] == 1


def test_candidate_profile_confirmation_failure_is_retryable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    ready, _ = _candidate_profile_ready_to_confirm(database_path)
    confirmation = sqlite_store.get_candidate_profile_confirmation(
        ready["attempt_id"], database_path=database_path
    )
    assert confirmation is not None
    insert_profile = sqlite_store._insert_confirmed_candidate_profile

    def fail_after_profile_insert(*args, **kwargs):
        insert_profile(*args, **kwargs)
        raise RuntimeError("injected confirmation failure")

    monkeypatch.setattr(sqlite_store, "_insert_confirmed_candidate_profile", fail_after_profile_insert)
    with pytest.raises(ValueError, match="candidate_profile_persistence_failed"):
        sqlite_store.confirm_candidate_profile_creation_attempt(
            ready["attempt_id"],
            expected_revision=ready["revision"],
            expected_baseline_fingerprint=confirmation["approval_fingerprints"]["baseline"],
            expected_derived_fingerprint=confirmation["approval_fingerprints"]["derived"],
            expected_confirmation_fingerprint=confirmation["fingerprint"],
            idempotency_key="confirm-failure",
            database_path=database_path,
        )

    with sqlite3.connect(database_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_profiles").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_revisions").fetchone()[0] == 0
        assert conn.execute(
            "SELECT creation_status, profile_id, resume_stage FROM candidate_profile_creation_attempts"
        ).fetchone() == ("failed", None, "confirmation")
        failure = conn.execute(
            "SELECT failure_json FROM candidate_profile_creation_attempts"
        ).fetchone()[0]
        assert json.loads(failure) == {
            "code": "candidate_profile_persistence_failed",
            "message": "Candidate Profile confirmation could not be persisted.",
            "retryable": True,
            "stage": "confirmation",
            "details": "RuntimeError: injected confirmation failure",
        }
        assert conn.execute(
            "SELECT COUNT(*) FROM idempotent_actions WHERE action_scope LIKE '%:confirm'"
        ).fetchone()[0] == 0


def test_candidate_profile_edit_confirmation_failure_is_retryable_with_sqlite_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    ready, _ = _candidate_profile_ready_to_confirm(database_path)
    confirmation = sqlite_store.get_candidate_profile_confirmation(
        ready["attempt_id"], database_path=database_path
    )
    assert confirmation is not None
    profile = sqlite_store.confirm_candidate_profile_creation_attempt(
        ready["attempt_id"],
        expected_revision=ready["revision"],
        expected_baseline_fingerprint=confirmation["approval_fingerprints"]["baseline"],
        expected_derived_fingerprint=confirmation["approval_fingerprints"]["derived"],
        expected_confirmation_fingerprint=confirmation["fingerprint"],
        idempotency_key="confirm-before-edit-failure",
        database_path=database_path,
    )
    edit = sqlite_store.create_candidate_profile_edit_attempt(
        profile["profile_id"], idempotency_key="edit-for-confirm-failure", database_path=database_path
    )
    approved_baseline = sqlite_store.approve_candidate_profile_review(
        edit["attempt_id"],
        "baseline",
        expected_revision=edit["revision"],
        expected_fingerprint=edit["fingerprints"]["baseline_draft"],
        idempotency_key="approve-edit-baseline-for-confirm-failure",
        database_path=database_path,
    )
    approved_derived = sqlite_store.approve_candidate_profile_review(
        edit["attempt_id"],
        "derived",
        expected_revision=approved_baseline["revision"],
        expected_fingerprint=approved_baseline["fingerprints"]["derived_draft"],
        expected_baseline_fingerprint=approved_baseline["fingerprints"]["approved_baseline"],
        idempotency_key="approve-edit-derived-for-confirm-failure",
        database_path=database_path,
    )
    edit_confirmation = sqlite_store.get_candidate_profile_confirmation(
        edit["attempt_id"], database_path=database_path
    )
    assert edit_confirmation is not None

    def fail_with_sqlite_error(*args: object, **kwargs: object) -> str:
        raise sqlite3.IntegrityError("UNIQUE constraint failed: candidate_profiles.candidate_profile_id")

    monkeypatch.setattr(sqlite_store, "_insert_confirmed_candidate_profile", fail_with_sqlite_error)
    with pytest.raises(ValueError, match="candidate_profile_persistence_failed"):
        sqlite_store.confirm_candidate_profile_creation_attempt(
            edit["attempt_id"],
            expected_revision=approved_derived["revision"],
            expected_baseline_fingerprint=edit_confirmation["approval_fingerprints"]["baseline"],
            expected_derived_fingerprint=edit_confirmation["approval_fingerprints"]["derived"],
            expected_confirmation_fingerprint=edit_confirmation["fingerprint"],
            idempotency_key="confirm-edit-failure",
            database_path=database_path,
        )

    failed = sqlite_store.get_candidate_profile_creation_attempt(edit["attempt_id"], database_path=database_path)
    assert failed is not None
    assert failed["creation_status"] == "failed"
    assert failed["revision"] == approved_derived["revision"] + 1
    assert failed["failure"] == {
        "code": "candidate_profile_persistence_failed",
        "message": "Candidate Profile confirmation could not be persisted.",
        "retryable": True,
        "stage": "confirmation",
        "details": "IntegrityError: UNIQUE constraint failed: candidate_profiles.candidate_profile_id",
    }

    retried = sqlite_store.retry_candidate_profile_creation_attempt(
        edit["attempt_id"],
        expected_revision=failed["revision"],
        idempotency_key="retry-edit-confirm-failure",
        database_path=database_path,
    )
    assert retried["creation_status"] == "ready_to_confirm"


def _synonym_policy_paths(tmp_path: Path) -> dict[str, Path]:
    paths = {
        "skills": tmp_path / "skill_synonyms.yaml",
        "domain": tmp_path / "domain_synonyms.yaml",
        "role_family": tmp_path / "role_family_synonyms.yaml",
    }
    paths["skills"].write_text("skill_synonyms:\n  js: javascript\n", encoding="utf-8")
    paths["domain"].write_text(
        "domain_alias_map:\n  fintech: financial services\ndomain_neighbors:\n  data: [analytics]\n",
        encoding="utf-8",
    )
    paths["role_family"].write_text(
        "role_family_alias_map:\n  analyst: data analyst\n",
        encoding="utf-8",
    )
    return paths


def test_initialize_control_plane_database_seeds_active_synonym_bundle_and_defaults(tmp_path: Path) -> None:
    profile_path = tmp_path / "candidate_profile.yaml"
    profile_path.write_text("experiences: []\nskills: []\nprojects: []\nachievements: []\npreferences: {}\n", encoding="utf-8")
    database_path = tmp_path / "fitcv.sqlite3"

    sqlite_store.initialize_control_plane_database(
        database_path,
        profile_path,
        synonym_paths=_synonym_policy_paths(tmp_path),
    )

    bundle = sqlite_store.resolve_active_synonym_bundle(database_path=database_path)
    assert bundle["revision"] == 1
    assert bundle["normalized_bundle"] == {
        "skills": {"js": "javascript"},
        "domain": {"fintech": "financial services"},
        "role_family": {"analyst": "data analyst"},
    }
    assert set(bundle["type_revisions"]) == {"skills", "domain", "role_family"}
    assert all(
        revision["revision"] == 1 and revision["type_revision_id"]
        for revision in bundle["type_revisions"].values()
    )
    with sqlite3.connect(database_path) as connection:
        defaults = dict(connection.execute(
            "SELECT setting_key, json_extract(setting_value_json, '$') FROM pipeline_settings"
        ))
    assert defaults == {
        "synonym_management.apply_approved_enabled": 1,
        "synonym_management.auto_accept_suggestions_enabled": 0,
    }


def test_control_plane_startup_preserves_candidate_profile_referenced_by_run_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_path = tmp_path / "candidate_profile.yaml"
    profile_path.write_text(
        "experiences: []\nskills: []\nprojects: []\nachievements: []\npreferences: {}\n",
        encoding="utf-8",
    )
    database_path = tmp_path / "fitcv.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(database_path))
    sqlite_store.initialize_control_plane_database(database_path, profile_path)
    run = _make_run("run-with-profile-input")
    sqlite_store.insert_run(run, database_path=database_path)

    with sqlite3.connect(database_path) as connection:
        profile_id, profile_name, revision_id, revision, checksum, schema_version, profile_json = connection.execute(
            """SELECT p.candidate_profile_id, p.profile_name, r.profile_revision_id,
                      r.revision, r.checksum, r.schema_revision, r.profile_json
               FROM candidate_profiles p
               JOIN candidate_profile_revisions r USING (candidate_profile_id)
               WHERE p.is_default = 1"""
        ).fetchone()
        connection.execute(
            """INSERT INTO run_inputs (
                   run_id, original_filename, media_type, byte_length, sha256,
                   record_count, jobs_snapshot_json, jobs_manifest_json,
                   candidate_profile_id, candidate_profile_revision_id,
                   candidate_profile_revision, candidate_profile_schema_version,
                   candidate_profile_checksum, candidate_profile_name,
                   candidate_profile_json, settings_revision, settings_snapshot_json,
                   created_at
               ) VALUES (?, 'jobs.json', 'application/json', 2, 'sha256', 0, '[]', '{}',
                         ?, ?, ?, ?, ?, ?, ?, 'settings', '{}', 'now')""",
            (
                run.run_id, profile_id, revision_id, revision, schema_version,
                checksum, profile_name, profile_json,
            ),
        )
        connection.commit()

    sqlite_store.startup_control_plane_database(database_path, profile_path)

    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT candidate_profile_revision_id FROM run_inputs WHERE run_id = ?",
            (run.run_id,),
        ).fetchone() == (revision_id,)


def test_schema_v9_migration_adds_projection_columns_before_score_index(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv-v9.sqlite3"
    sqlite_store.initialize_control_plane_database(
        database_path, tmp_path / "missing-profile.yaml"
    )
    with sqlite_store._sqlite_connection(database_path) as connection:
        connection.execute("DROP INDEX ix_run_jobs_score_sort")
        connection.execute("ALTER TABLE run_jobs DROP COLUMN ai_score")
        connection.execute("PRAGMA user_version = 9")
        connection.commit()

    sqlite_store.initialize_control_plane_database(
        database_path, tmp_path / "missing-profile.yaml"
    )

    with sqlite_store._sqlite_connection(database_path, read_only=True) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == sqlite_store.CONTROL_PLANE_SCHEMA_VERSION
        assert "ai_score" in {
            str(row[1]) for row in connection.execute("PRAGMA table_info(run_jobs)")
        }
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='ix_run_jobs_score_sort'"
        ).fetchone() is not None


def test_invalid_synonym_draft_preserves_active_bundle(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    with sqlite3.connect(database_path) as connection:
        sqlite_store._configure_sqlite_connection(connection)
        sqlite_store._ensure_control_plane_schema(connection)
    sqlite_store.activate_synonym_policy_bundle(
        "skills",
        editor_text="js: javascript\n",
        normalized_policy={"js": "javascript"},
        expected_draft_revision=0,
        expected_active_bundle_revision_id=None,
        database_path=database_path,
    )
    active_before = sqlite_store.resolve_active_synonym_bundle(database_path=database_path)

    draft = sqlite_store.save_synonym_policy_draft(
        "skills",
        editor_text="js:\n",
        normalized_policy=None,
        issues=[{"code": "synonym_missing_canonical", "lines": [1]}],
        expected_draft_revision=1,
        database_path=database_path,
    )

    assert draft["validation_status"] == "invalid"
    assert draft["draft_revision"] == 2
    assert sqlite_store.resolve_active_synonym_bundle(database_path=database_path) == active_before


def test_get_synonym_policy_enriches_stale_conflict_metadata_without_mutation(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    sqlite_store.activate_synonym_policy_bundle(
        "skills",
        editor_text="a: existing\n",
        normalized_policy={"a": "existing"},
        expected_draft_revision=0,
        expected_active_bundle_revision_id=None,
        database_path=database_path,
    )
    stale_issue = {
        "code": "synonym_alias_conflict",
        "message": "Approved mapping is blocked by synonym policy validation.",
        "severity": "error",
        "lines": [],
        "aliases": [],
        "canonicals": [],
    }
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """UPDATE synonym_policy_drafts
               SET editor_text = ?, normalized_policy_json = NULL, issues_json = ?,
                   validation_status = 'invalid', revision = ?, updated_at = ?
               WHERE synonym_type = ?""",
            ("a: new\n", json.dumps([stale_issue]), 9, "legacy", "skills"),
        )
        connection.commit()

    policy = sqlite_store.get_synonym_policy("skills", database_path=database_path)

    assert policy["editor_text"] == "a: new\n"
    assert policy["draft_revision"] == 9
    assert policy["issues"] == [{
        **stale_issue,
        "lines": [1],
        "aliases": ["a"],
        "canonicals": ["existing", "new"],
    }]
    with sqlite3.connect(database_path) as connection:
        stored = connection.execute(
            "SELECT editor_text, issues_json, revision FROM synonym_policy_drafts WHERE synonym_type = ?",
            ("skills",),
        ).fetchone()
    assert stored == ("a: new\n", json.dumps([stale_issue]), 9,)


def test_synonym_policy_activation_uses_draft_and_bundle_compare_and_swap(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    first = sqlite_store.activate_synonym_policy_bundle(
        "skills",
        editor_text="js: javascript\n",
        normalized_policy={"js": "javascript"},
        expected_draft_revision=0,
        expected_active_bundle_revision_id=None,
        database_path=database_path,
    )

    second = sqlite_store.activate_synonym_policy_bundle(
        "domain",
        editor_text="fintech: financial services\n",
        normalized_policy={"fintech": "financial services"},
        expected_draft_revision=0,
        expected_active_bundle_revision_id=first["active_bundle_revision_id"],
        database_path=database_path,
    )

    assert second["active_bundle_revision"] == 2
    assert second["normalized_bundle"]["skills"] == {"js": "javascript"}
    assert second["normalized_bundle"]["domain"] == {"fintech": "financial services"}
    with pytest.raises(sqlite_store.SynonymPolicyRevisionConflict):
        sqlite_store.activate_synonym_policy_bundle(
            "role_family",
            editor_text="analyst: data analyst\n",
            normalized_policy={"analyst": "data analyst"},
            expected_draft_revision=0,
            expected_active_bundle_revision_id=first["active_bundle_revision_id"],
            database_path=database_path,
        )

def test_repair_active_synonym_policy_mirrors_marks_state_in_sync(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    paths = _synonym_policy_paths(tmp_path)
    activated = sqlite_store.activate_synonym_policy_bundle_set(
        {
            "skills": {"ts": "typescript"},
            "domain": {"payments": "financial services"},
            "role_family": {"developer": "software engineer"},
        },
        expected_active_bundle_revision_id=None,
        database_path=database_path,
    )
    assert activated["mirror_status"] == "repair_required"

    repaired = sqlite_store.repair_active_synonym_policy_mirrors(
        database_path=database_path,
        synonym_paths=paths,
    )

    assert repaired["mirror_status"] == "in_sync"
    assert "ts: typescript" in paths["skills"].read_text(encoding="utf-8")
    assert "domain_neighbors:\n  data: [analytics]\n" in paths["domain"].read_text(encoding="utf-8")


def test_ensure_control_plane_database_does_not_rewrite_taxonomy_mirrors(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    candidate_profile_path = tmp_path / "missing-profile.yaml"
    sqlite_store.initialize_control_plane_database(database_path, candidate_profile_path)

    with patch.object(sqlite_store, "repair_active_synonym_policy_mirrors") as repair_mock:
        sqlite_store.ensure_control_plane_database(database_path, candidate_profile_path)

    repair_mock.assert_not_called()


def test_control_plane_startup_recovers_global_journals_once(tmp_path: Path) -> None:
    database_path = tmp_path / "startup.sqlite3"
    profile_path = tmp_path / "missing-profile.yaml"
    sqlite_store.initialize_control_plane_database(database_path, profile_path)
    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")

    with patch.object(sqlite_store, "recover_all_process_event_journals") as recover_all:
        sqlite_store.startup_control_plane_database(database_path, profile_path)
        sqlite_store.startup_control_plane_database(database_path, profile_path)

    recover_all.assert_called_once_with()
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_ordinary_database_compatibility_check_skips_global_recovery_and_setup(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "compatibility.sqlite3"
    profile_path = tmp_path / "missing-profile.yaml"
    sqlite_store.initialize_control_plane_database(database_path, profile_path)

    with patch.object(sqlite_store, "recover_all_process_event_journals") as recover_all, patch.object(
        sqlite_store, "_ensure_process_event_tables"
    ) as ensure_event_tables:
        sqlite_store.ensure_control_plane_database(database_path, profile_path)

    recover_all.assert_not_called()
    ensure_event_tables.assert_not_called()


def test_compatibility_check_requires_explicit_database_initialization(tmp_path: Path) -> None:
    database_path = tmp_path / "not-initialized.sqlite3"

    with pytest.raises(FileNotFoundError, match="startup_control_plane_database"):
        sqlite_store.ensure_control_plane_database(
            database_path,
            tmp_path / "missing-profile.yaml",
        )

    assert not database_path.exists()


def test_sqlite_write_connection_does_not_configure_wal_per_operation(tmp_path: Path) -> None:
    database_path = tmp_path / "ordinary-connection.sqlite3"

    with sqlite_store._sqlite_connection(database_path) as connection:
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]

    assert str(mode).lower() == "delete"

@pytest.mark.parametrize("failure_call", [1, 2, 3])
def test_repair_active_synonym_policy_mirrors_recovers_after_each_replace_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_call: int,
) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    paths = _synonym_policy_paths(tmp_path)
    activated = sqlite_store.activate_synonym_policy_bundle_set(
        {
            "skills": {"ts": "typescript"},
            "domain": {"payments": "financial services"},
            "role_family": {"developer": "software engineer"},
        },
        expected_active_bundle_revision_id=None,
        database_path=database_path,
    )
    real_replace = os.replace
    calls = 0

    def fail_selected_replace(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        nonlocal calls
        calls += 1
        if calls == failure_call:
            raise OSError("replace failed")
        real_replace(source, target)

    monkeypatch.setattr("fitcv_cp.synonym_policy_io.os.replace", fail_selected_replace)
    with pytest.raises(OSError, match="replace failed"):
        sqlite_store.repair_active_synonym_policy_mirrors(
            database_path=database_path,
            synonym_paths=paths,
        )

    failed = sqlite_store.resolve_active_synonym_bundle(database_path=database_path)
    assert failed["bundle_revision_id"] == activated["bundle_revision_id"]
    assert failed["mirror_status"] == "repair_failed"
    monkeypatch.setattr("fitcv_cp.synonym_policy_io.os.replace", real_replace)
    repaired = sqlite_store.repair_active_synonym_policy_mirrors(
        database_path=database_path,
        synonym_paths=paths,
    )
    assert repaired["mirror_status"] == "in_sync"


def test_create_run_bundle_atomically_captures_profile_settings_and_apply_off_bundle(tmp_path: Path) -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    profile = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=b"experiences: []\nskills: []\nprojects: []\nachievements: []\npreferences: {}\n",
        original_filename="profile.yaml",
        profile_name="Candidate",
        database_path=database_path,
    )
    bundle = sqlite_store.activate_synonym_policy_bundle(
        "skills",
        editor_text="js: javascript\n",
        normalized_policy={"js": "javascript"},
        expected_draft_revision=0,
        expected_active_bundle_revision_id=None,
        database_path=database_path,
    )
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "INSERT INTO pipeline_settings VALUES (?, ?, ?, ?)",
            ("synonym_management.apply_approved_enabled", "false", "test", "now"),
        )
        connection.commit()
    run = _make_run("run-snapshot")

    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "strict_candidate_profile": True,
            "candidate_profile_id": profile["profile_id"],
            "jobs_snapshot_json": '[{"title":"Analyst"}]',
            "jobs_manifest_json": "{}",
        },
        jobs=[{"title": "Analyst"}],
    )

    with sqlite3.connect(database_path) as connection:
        row = connection.execute(
            """SELECT candidate_profile_revision_id, settings_snapshot_json,
                      synonym_policy_bundle_revision_id, synonym_policy_bundle_snapshot_json
               FROM run_inputs WHERE run_id = ?""",
            (run.run_id,),
        ).fetchone()
    assert row[0] == profile["profile_revision_id"]
    assert json.loads(row[1])["synonym_management.apply_approved_enabled"] is False
    assert row[2] == bundle["active_bundle_revision_id"]
    assert json.loads(row[3])["approved_mapping_projection"]["skills"] == {}
    detail = sqlite_store.get_run_detail(run.run_id)
    assert detail["input"]["jobs_path"] == run.jobs_path
    assert detail["input"]["jobs_input_source"] == run.jobs_input_source
    assert detail["input"]["jobs_sha256"] == detail["input"]["sha256"]
    assert detail["input"]["candidate_profile"]["profile_id"] == profile["profile_id"]
    assert detail["input"]["candidate_profile"]["revision"] == profile["revision"]


def test_create_run_bundle_rejects_archived_profile_without_run_row(tmp_path: Path) -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    profile = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=b"experiences: []\nskills: []\nprojects: []\nachievements: []\npreferences: {}\n",
        original_filename="profile.yaml",
        profile_name="Candidate",
        database_path=database_path,
    )
    sqlite_store.transition_candidate_profile_lifecycle(
        profile["profile_id"], lifecycle="archived", expected_revision=1, database_path=database_path
    )

    with pytest.raises(sqlite_store.CandidateProfileUnavailableError):
        sqlite_store.create_run_bundle(
            _make_run("run-stale-profile"),
            input_resource={
                "strict_candidate_profile": True,
                "candidate_profile_id": profile["profile_id"],
                "jobs_snapshot_json": '[{"title":"Analyst"}]',
                "jobs_manifest_json": "{}",
            },
            jobs=[{"title": "Analyst"}],
        )
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM pipeline_runs WHERE run_id = 'run-stale-profile'"
        ).fetchone()[0] == 0

def test_create_run_bundle_persists_ordered_scan_provenance_and_blocks_scan_delete() -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    first = _make_succeeded_scan(database_path, name="first")
    second = _make_succeeded_scan(database_path, name="second")
    run = _make_run("run-scan-provenance")
    manifest = {
        "sources": [
            {"type": "upload", "filename": "jobs.json"},
            {"type": "scan", "scan_id": second["scan_id"], "sha256": second["output_sha256"]},
            {"type": "scan", "scan_id": first["scan_id"], "sha256": first["output_sha256"]},
        ]
    }

    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "jobs_snapshot_json": '[{"title":"Upload"}]',
            "jobs_manifest_json": json.dumps(manifest),
        },
        jobs=[{"title": "Upload"}],
    )

    with sqlite3.connect(database_path) as connection:
        rows = connection.execute(
            "SELECT scan_id, source_ordinal, scan_output_sha256 FROM run_scan_inputs WHERE run_id = ? ORDER BY source_ordinal",
            (run.run_id,),
        ).fetchall()
    assert rows == [
        (second["scan_id"], 0, second["output_sha256"]),
        (first["scan_id"], 1, first["output_sha256"]),
    ]

    for scan in (first, second):
        archived = sqlite_store.transition_scan_lifecycle(
            [{"scan_id": scan["scan_id"], "expected_revision": scan["row_revision"]}],
            target="archived",
            database_path=database_path,
        )["items"][0]
        preview = sqlite_store.preview_delete_archived_scans([scan["scan_id"]], database_path=database_path)
        assert preview["referenced_scan_ids"] == [{"scan_id": scan["scan_id"], "run_count": 1}]
        with pytest.raises(ValueError, match="delete_preview_stale"):
            sqlite_store.delete_archived_scans(
                [scan["scan_id"]],
                preview_revision=preview["preview_revision"],
                database_path=database_path,
            )
        assert archived["lifecycle"] == "archived"

def test_create_run_bundle_rolls_back_scan_provenance_and_run_rows_on_job_insert_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_path = Path(sqlite_store._local_sqlite_path())
    scan = _make_succeeded_scan(database_path, name="rollback")
    run = _make_run("run-scan-rollback")
    monkeypatch.setattr(
        sqlite_store.uuid,
        "uuid5",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("job insert failed")),
    )

    with pytest.raises(RuntimeError, match="job insert failed"):
        sqlite_store.create_run_bundle(
            run,
            input_resource={
                "jobs_snapshot_json": '[{"title":"Analyst"}]',
                "jobs_manifest_json": json.dumps(
                    {"sources": [{"type": "scan", "scan_id": scan["scan_id"], "sha256": scan["output_sha256"]}]}
                ),
            },
            jobs=[{"title": "Analyst"}],
        )

    with sqlite3.connect(database_path) as connection:
        for table in ("pipeline_runs", "run_inputs", "run_scan_inputs", "run_jobs"):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (run.run_id,)
            ).fetchone()[0] == 0


def test_synonym_suggestions_aggregate_across_runs_and_preserve_approved_decision() -> None:
    for run_id in ("run-source-1", "run-source-2"):
        _insert_run(_make_run(run_id))

    first = sqlite_store.ingest_synonym_suggestions(
        [{"synonym_type": "skills", "alias": "JS", "canonical": "JavaScript", "run_id": "run-source-1", "evidence": {"text": "JS"}}]
    )
    second = sqlite_store.ingest_synonym_suggestions(
        [{"synonym_type": "skills", "alias": "js", "canonical": "javascript", "run_id": "run-source-2", "evidence": {"text": "js"}}]
    )

    assert first["created_count"] == 1
    assert second["created_count"] == 0
    page = sqlite_store.query_synonym_suggestions(synonym_type="skills", review_status="pending")
    assert page["total"] == 1 and page["items"][0]["source_count"] == 2
    suggestion_id = page["items"][0]["suggestion_id"]
    summary = sqlite_store.apply_synonym_suggestion_action(
        [suggestion_id], action="approve", acted_by="admin"
    )
    assert summary["approved_count"] == 1
    assert sqlite_store.get_synonym_suggestion(suggestion_id)["policy_effect"] == "active"

    sqlite_store.delete_run_synonym_sources("run-source-1")
    sqlite_store.delete_run_synonym_sources("run-source-2")
    assert sqlite_store.get_synonym_suggestion(suggestion_id)["source_count"] == 0


def test_synonym_suggestion_projection_preserves_review_metadata_and_counts() -> None:
    _insert_run(_make_run("run-suggestion-metadata"))
    sqlite_store.ingest_synonym_suggestions([
        {
            "synonym_type": "skills",
            "alias": "JS",
            "canonical": "JavaScript",
            "confidence": 0.91,
            "candidate_canonicals": ["JavaScript", "JavaScript Runtime"],
            "evidence_note": "repeated_alias_mapping",
            "run_id": "run-suggestion-metadata",
            "evidence": {"text": "JS"},
        }
    ])

    page = sqlite_store.query_synonym_suggestions(synonym_type="skills")
    item = page["items"][0]
    assert item["confidence"] == 0.91
    assert item["candidate_canonicals"] == ["JavaScript", "JavaScript Runtime"]
    assert item["evidence_note"] == "repeated_alias_mapping"
    assert page["counts"]["skills"]["pending"] == 1

    detail = sqlite_store.get_synonym_suggestion(item["suggestion_id"])
    assert detail["candidate_canonicals"] == ["JavaScript", "JavaScript Runtime"]


def test_bookmark_projection_includes_current_cv_state_without_rating_fields() -> None:
    run = _make_run("run-bookmark-actions")
    sqlite_store.create_run_bundle(
        run,
        input_resource={"jobs_snapshot_json": '[{"title":"Alpha"}]', "jobs_manifest_json": "{}"},
        jobs=[{"title": "Alpha", "company": "One"}],
    )
    job = sqlite_store.query_run_jobs(run.run_id, page_size=20)["items"][0]
    sqlite_store.set_bookmark(job["run_job_id"])
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            """INSERT INTO run_job_stage_results
               (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
               VALUES (?, 'screening', 'rejected', 'screened_out', 'missing_skill', '{}')""",
            (job["run_job_id"],),
        )
        conn.commit()
    sqlite_store.insert_cv_version_row({
        "version_id": "cv-bookmark-actions",
        "run_job_id": job["run_job_id"],
        "cv_markdown": "# Alpha CV",
        "generation_status": "generated",
    })

    item = sqlite_store.query_bookmarks(page_size=20)["items"][0]
    assert "rating" not in item
    assert "rating_contract_revision" not in item
    assert "rate" not in item["capabilities"]
    assert item["cv_version_id"] == "cv-bookmark-actions"
    assert item["cv_generation_status"] == "generated"
    assert item["cv_available"] == 1
    assert item["stage_id"] == "screening"
    assert item["outcome_code"] == "screened_out"
    assert item["reason_code"] == "missing_skill"
    assert item["result_bucket"] == "rejected"

    sqlite_store.insert_cv_version_row({
        "version_id": "cv-bookmark-actions-failed",
        "run_job_id": job["run_job_id"],
        "generation_status": "generation_failed",
    })
    failed_item = sqlite_store.query_bookmarks(page_size=20)["items"][0]
    assert failed_item["cv_version_id"] == "cv-bookmark-actions-failed"
    assert failed_item["cv_generation_status"] == "generation_failed"
    assert failed_item["cv_available"] == 0


def test_synonym_suggestion_detail_pages_evidence_sources() -> None:
    for index in range(11):
        run_id = f"run-evidence-{index:02d}"
        _insert_run(_make_run(run_id))
        sqlite_store.ingest_synonym_suggestions([
            {
                "synonym_type": "skills",
                "alias": "JS",
                "canonical": "JavaScript",
                "run_id": run_id,
                "evidence": {"signals": [{"text": run_id}]},
            }
        ])

    suggestion_id = sqlite_store.query_synonym_suggestions()["items"][0]["suggestion_id"]
    first = sqlite_store.get_synonym_suggestion(
        suggestion_id, evidence_page=1, evidence_page_size=10
    )
    second = sqlite_store.get_synonym_suggestion(
        suggestion_id, evidence_page=2, evidence_page_size=10
    )

    assert first["source_page"] == {
        "page": 1,
        "page_size": 10,
        "total_items": 11,
        "total_pages": 2,
    }
    assert len(first["sources"]) == 10
    assert len(second["sources"]) == 1
    assert first["sources"][0]["run_id"] != second["sources"][0]["run_id"]
    assert set(first["sources"][0]["evidence"]) == {"signals"}
    assert "evidence_json" not in first["sources"][0]

def test_synonym_approval_rolls_back_policy_and_decision_when_processing_log_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert_run(_make_run("run-atomic-approval"))
    sqlite_store.ingest_synonym_suggestions([
        {
            "synonym_type": "skills",
            "alias": "JS",
            "canonical": "JavaScript",
            "run_id": "run-atomic-approval",
            "evidence": {},
        }
    ])
    suggestion = sqlite_store.query_synonym_suggestions(review_status="pending")["items"][0]
    monkeypatch.setattr(
        sqlite_store,
        "_record_synonym_processing_run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("log failed")),
    )

    with pytest.raises(RuntimeError, match="log failed"):
        sqlite_store.apply_synonym_suggestion_action(
            [suggestion["suggestion_id"]],
            action="approve",
            acted_by="admin",
        )

    assert sqlite_store.get_synonym_suggestion(suggestion["suggestion_id"])["review_status"] == "pending"
    assert sqlite_store.resolve_active_synonym_bundle()["revision"] == 0

def test_synonym_approval_rejects_stale_policy_revision() -> None:
    _insert_run(_make_run("run-stale-approval"))
    sqlite_store.ingest_synonym_suggestions([
        {
            "synonym_type": "skills",
            "alias": "JS",
            "canonical": "JavaScript",
            "run_id": "run-stale-approval",
            "evidence": {},
        }
    ])
    suggestion = sqlite_store.query_synonym_suggestions(review_status="pending")["items"][0]

    with pytest.raises(ValueError, match="revision_conflict"):
        sqlite_store.apply_synonym_suggestion_action(
            [suggestion["suggestion_id"]],
            action="approve",
            acted_by="admin",
            expected_draft_revision=1,
            expected_active_bundle_revision_id=None,
        )

    assert sqlite_store.get_synonym_suggestion(suggestion["suggestion_id"])["review_status"] == "pending"

def test_valid_policy_save_reconciles_matching_approved_blocked_suggestion() -> None:
    _insert_run(_make_run("run-blocked-reconcile"))
    sqlite_store.ingest_synonym_suggestions([
        {"synonym_type": "skills", "alias": "a", "canonical": "b", "run_id": "run-blocked-reconcile", "evidence": {}},
        {"synonym_type": "skills", "alias": "b", "canonical": "a", "run_id": "run-blocked-reconcile", "evidence": {}},
    ])
    items = sqlite_store.query_synonym_suggestions(review_status="pending")["items"]
    sqlite_store.apply_synonym_suggestion_action(
        [item["suggestion_id"] for item in items],
        action="approve",
        acted_by="admin",
    )
    blocked = {item["normalized_alias"]: item for item in sqlite_store.query_synonym_suggestions(review_status="approved")["items"]}
    assert {item["policy_effect"] for item in blocked.values()} == {"blocked"}

    policy = sqlite_store.get_synonym_policy("skills")
    sqlite_store.activate_synonym_policy_bundle(
        "skills",
        editor_text="a: b\n",
        normalized_policy={"a": "b"},
        expected_draft_revision=policy["draft_revision"],
        expected_active_bundle_revision_id=policy["active_bundle_revision_id"],
    )

    assert sqlite_store.get_synonym_suggestion(blocked["a"]["suggestion_id"])["policy_effect"] == "active"
    assert sqlite_store.get_synonym_suggestion(blocked["b"]["suggestion_id"])["policy_effect"] == "blocked"


def test_bulk_synonym_approval_conflict_persists_actionable_issue_metadata() -> None:
    _insert_run(_make_run("run-bulk-conflict-metadata"))
    active = sqlite_store.activate_synonym_policy_bundle(
        "skills",
        editor_text="a: existing\n",
        normalized_policy={"a": "existing"},
        expected_draft_revision=0,
        expected_active_bundle_revision_id=None,
    )
    sqlite_store.ingest_synonym_suggestions([
        {"synonym_type": "skills", "alias": "a", "canonical": "new", "run_id": "run-bulk-conflict-metadata", "evidence": {}},
        {"synonym_type": "skills", "alias": "other", "canonical": "value", "run_id": "run-bulk-conflict-metadata", "evidence": {}},
    ])
    suggestions = sqlite_store.query_synonym_suggestions(review_status="pending")["items"]

    summary = sqlite_store.apply_synonym_suggestion_action(
        [item["suggestion_id"] for item in suggestions],
        action="approve",
        acted_by="admin",
        expected_draft_revision=1,
        expected_active_bundle_revision_id=active["active_bundle_revision_id"],
    )

    assert summary["issue_count"] == 1
    policy = sqlite_store.get_synonym_policy("skills")
    assert policy["editor_text"] == "a: new\nother: value\n"
    assert policy["issues"] == [{
        "code": "synonym_alias_conflict",
        "message": "Approved mapping is blocked by synonym policy validation.",
        "severity": "error",
        "lines": [1],
        "aliases": ["a"],
        "canonicals": ["existing", "new"],
    }]


def test_automation_preflight_skips_conflicts_and_cycles_without_approving_rows() -> None:
    _insert_run(_make_run("run-automation-preflight"))
    sqlite_store.ingest_synonym_suggestions([
        {"synonym_type": "skills", "alias": "same", "canonical": "first", "run_id": "run-automation-preflight", "evidence": {}},
        {"synonym_type": "skills", "alias": "same", "canonical": "second", "run_id": "run-automation-preflight", "evidence": {}},
        {"synonym_type": "skills", "alias": "cycle-a", "canonical": "cycle-b", "run_id": "run-automation-preflight", "evidence": {}},
        {"synonym_type": "skills", "alias": "cycle-b", "canonical": "cycle-a", "run_id": "run-automation-preflight", "evidence": {}},
    ])
    items = sqlite_store.query_synonym_suggestions(synonym_type="skills", review_status="pending")["items"]
    result = sqlite_store.preflight_synonym_suggestion_automation(
        [item["suggestion_id"] for item in items]
    )

    assert result["safe_ids"] == []
    assert {item["reason"] for item in result["skipped"]} == {"alias_conflict", "synonym_cycle"}
    assert all(item["review_status"] == "pending" for item in items)


def test_automation_action_keeps_manual_conflict_rows_pending() -> None:
    _insert_run(_make_run("run-automation-action"))
    active = sqlite_store.activate_synonym_policy_bundle(
        "skills",
        editor_text="same: existing\n",
        normalized_policy={"same": "existing"},
        expected_draft_revision=0,
        expected_active_bundle_revision_id=None,
    )
    sqlite_store.ingest_synonym_suggestions([
        {"synonym_type": "skills", "alias": "same", "canonical": "new", "run_id": "run-automation-action", "evidence": {}},
    ])
    suggestion = sqlite_store.query_synonym_suggestions(synonym_type="skills", review_status="pending")["items"][0]

    summary = sqlite_store.apply_synonym_suggestion_action(
        [suggestion["suggestion_id"]],
        action="approve",
        acted_by="automation",
        automation=True,
        source_operation="synonym-auto:test",
    )

    assert summary["skipped_count"] == 1
    assert sqlite_store.get_synonym_suggestion(suggestion["suggestion_id"])["review_status"] == "pending"
    assert sqlite_store.resolve_active_synonym_bundle()["bundle_revision_id"] == active["active_bundle_revision_id"]


def test_synonym_automation_checkpoint_round_trips_through_processing_history() -> None:
    checkpoint = {
        "operation_id": "synonym-auto:checkpoint",
        "run_id": "run-checkpoint",
        "candidate_ids": ["one", "two"],
        "safe_ids": ["one", "two"],
        "completed_ids": ["one"],
        "skipped_ids": [],
        "failed_ids": [],
        "remaining_ids": ["two"],
        "outcomes": {"approved": ["one"], "active": ["one"]},
    }

    sqlite_store.record_synonym_automation_checkpoint(
        checkpoint["operation_id"], checkpoint
    )

    assert sqlite_store.get_synonym_automation_checkpoint(checkpoint["operation_id"]) == checkpoint


def test_run_source_cleanup_deletes_zero_source_pending_and_declined() -> None:
    _insert_run(_make_run("run-source-cleanup"))
    sqlite_store.ingest_synonym_suggestions([
        {"synonym_type": "domain", "alias": "fintech", "canonical": "financial services", "run_id": "run-source-cleanup", "evidence": {}},
        {"synonym_type": "domain", "alias": "insurtech", "canonical": "insurance", "run_id": "run-source-cleanup", "evidence": {}},
    ])
    items = sqlite_store.query_synonym_suggestions(synonym_type="domain", review_status="pending")["items"]
    sqlite_store.apply_synonym_suggestion_action([items[1]["suggestion_id"]], action="decline", acted_by="admin")

    cleanup = sqlite_store.delete_run_synonym_sources("run-source-cleanup")

    assert cleanup["deleted_suggestion_count"] == 2
    assert sqlite_store.query_synonym_suggestions(synonym_type="domain")["total"] == 0


def test_bookmark_query_selection_and_removal_share_filtered_intersection() -> None:
    run = _make_run("run-bookmark-selection")
    sqlite_store.create_run_bundle(
        run,
        input_resource={"jobs_snapshot_json": '[{"title":"Alpha"},{"title":"Beta"}]', "jobs_manifest_json": "{}"},
        jobs=[{"title": "Alpha", "company": "One"}, {"title": "Beta", "company": "Two"}],
    )
    jobs = sqlite_store.query_run_jobs(run.run_id, page_size=20)["items"]
    for job in jobs:
        sqlite_store.set_bookmark(job["run_job_id"])

    page = sqlite_store.query_bookmarks(search="Alpha", page_size=20)
    selection = sqlite_store.resolve_job_selection(
        [job["run_job_id"] for job in jobs], scope="bookmarks", search="Alpha"
    )
    removed = sqlite_store.remove_bookmarks(
        [job["run_job_id"] for job in jobs], search="Alpha"
    )

    assert page["total"] == 1 and page["items"][0]["title"] == "Alpha"
    assert selection["matched_count"] == 1 and selection["excluded_count"] == 1
    assert removed["removed_count"] == 1
    assert sqlite_store.query_bookmarks(page_size=20)["total"] == 1


def test_delete_archived_runs_reports_bookmark_loss_and_cleans_zero_source_suggestions() -> None:
    run = _make_run("run-delete-counts")
    run.status = RunStatus.SUCCEEDED
    run.archived_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=10)
    sqlite_store.create_run_bundle(
        run,
        input_resource={"jobs_snapshot_json": '[{"title":"Alpha"}]', "jobs_manifest_json": "{}"},
        jobs=[{"title": "Alpha"}],
    )
    job = sqlite_store.query_run_jobs(run.run_id)["items"][0]
    sqlite_store.set_bookmark(job["run_job_id"])
    sqlite_store.ingest_synonym_suggestions([
        {"synonym_type": "skills", "alias": "js", "canonical": "javascript", "run_id": run.run_id, "evidence": {}}
    ])
    sqlite_store.insert_cv_generation_artifact(
        _cv_generation_artifact_row(
            Path("."),
            run_id=run.run_id,
            artifact_id="artifact-delete",
            idempotency_key=f"{run.run_id}:job-cv:attempt-1:markdown",
        )
    )
    sqlite_store.insert_cv_generation_provider_output({
        "attempt_id": "attempt-delete-provider-output",
        "run_id": run.run_id,
        "run_job_id": "job-cv",
        "output_schema": "structured_cv_v1",
        "content_plan_fingerprint": "plan-delete",
        "semantic_fingerprint": "semantic-delete",
        "provider_output": {"sections": {}},
    })

    assert [row["run_id"] for row in sqlite_store.list_cv_generation_artifacts()] == [run.run_id]

    summary = sqlite_store.delete_archived_runs("all", run_ids=[run.run_id])

    assert summary["deleted_count"] == 1
    assert summary["deleted_bookmark_count"] == 1
    assert summary["deleted_synonym_suggestion_count"] == 1
    assert summary["deleted_cv_generation_artifact_count"] == 1
    assert summary["deleted_cv_generation_provider_output_count"] == 1
    assert sqlite_store.list_cv_generation_artifacts(run_id=run.run_id) == []
    assert sqlite_store.get_cv_generation_provider_output("attempt-delete-provider-output") is None

def test_preview_delete_archived_runs_reports_missing_active_and_bookmark_counts() -> None:
    archived = _make_run("run-delete-preview-archived")
    archived.status = RunStatus.SUCCEEDED
    archived.archived_at = datetime.datetime.now(datetime.timezone.utc)
    active = _make_run("run-delete-preview-active")
    sqlite_store.create_run_bundle(
        archived,
        input_resource={"jobs_snapshot_json": '[{"title":"Analyst"}]', "jobs_manifest_json": "{}"},
        jobs=[{"title": "Analyst"}],
    )
    _insert_run(active)
    job = sqlite_store.query_run_jobs(archived.run_id)["items"][0]
    sqlite_store.set_bookmark(job["run_job_id"])

    preview = sqlite_store.preview_delete_archived_runs([
        archived.run_id,
        active.run_id,
        "run-delete-preview-missing",
    ])

    assert preview["eligible_run_ids"] == [archived.run_id]
    assert preview["blocked_run_ids"] == [active.run_id]
    assert preview["missing_run_ids"] == ["run-delete-preview-missing"]
    assert preview["bookmark_count"] == 1
    assert len(preview["state_tokens"]) == 1

def test_delete_archived_runs_rejects_state_change_after_preview() -> None:
    run = _make_run("run-delete-stale")
    run.status = RunStatus.SUCCEEDED
    run.archived_at = datetime.datetime.now(datetime.timezone.utc)
    sqlite_store.create_run_bundle(
        run,
        input_resource={"jobs_snapshot_json": '[{"title":"Analyst"}]', "jobs_manifest_json": "{}"},
        jobs=[{"title": "Analyst"}],
    )
    preview = sqlite_store.preview_delete_archived_runs([run.run_id])
    job = sqlite_store.query_run_jobs(run.run_id)["items"][0]
    sqlite_store.set_bookmark(job["run_job_id"])

    with pytest.raises(ValueError, match="delete_preview_stale"):
        sqlite_store.delete_archived_runs(
            "all",
            run_ids=[run.run_id],
            expected_state_tokens=preview["state_tokens"],
        )

    assert sqlite_store.get_run(run.run_id) is not None

def test_delete_archived_runs_reports_filesystem_cleanup_failure_after_database_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _make_run("run-delete-cleanup-failure")
    run.status = RunStatus.SUCCEEDED
    run.archived_at = datetime.datetime.now(datetime.timezone.utc)
    _insert_run(run)
    monkeypatch.setattr(
        sqlite_store,
        "_cleanup_deleted_run_files",
        lambda _run_id: (_ for _ in ()).throw(OSError("locked")),
    )

    summary = sqlite_store.delete_archived_runs("all", run_ids=[run.run_id])

    assert summary["deleted_run_ids"] == [run.run_id]
    assert summary["filesystem_cleanup_failed_run_ids"] == [run.run_id]
    assert summary["filesystem_cleanup_error_code"] == "run_files_cleanup_failed"
    assert sqlite_store.get_run(run.run_id) is None


def test_candidate_profile_attempts_keep_failed_imports_and_support_lifecycle(tmp_path: Path) -> None:
    database_path = tmp_path / "profiles.sqlite3"
    valid_yaml = b"""
experiences: []
skills: []
projects: []
achievements: []
preferences: {}
""".strip() + b"\n"

    created = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=valid_yaml,
        original_filename=r"C:\uploads\profile.yaml",
        profile_name="  Shared Name  ",
        database_path=database_path,
    )
    duplicate = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=valid_yaml,
        original_filename="second.yaml",
        profile_name="Shared Name",
        database_path=database_path,
    )
    failed = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=b"skills: [",
        original_filename="broken.yaml",
        profile_name="   ",
        database_path=database_path,
    )

    assert created["creation_status"] == "succeeded"
    assert created["profile_name"] == "Shared Name"
    assert created["original_filename"] == "profile.yaml"
    assert created["overview"] is not None and created["failure"] is None
    assert duplicate["profile_id"] != created["profile_id"]
    assert failed["creation_status"] == "failed"
    assert failed["profile_name"] is None
    assert failed["profile_revision_id"] is None
    assert failed["overview"] is None
    assert failed["failure"]["code"] == "invalid_yaml"

    page = sqlite_store.query_candidate_profiles(database_path=database_path)
    assert page["total"] == 3
    assert page["active_count"] == 3 and page["archived_count"] == 0

    archived = sqlite_store.transition_candidate_profile_lifecycle(
        created["profile_id"],
        lifecycle="archived",
        expected_revision=created["revision"],
        database_path=database_path,
    )
    assert archived["lifecycle"] == "archived"
    with pytest.raises(ValueError, match="revision_conflict"):
        sqlite_store.transition_candidate_profile_lifecycle(
            created["profile_id"],
            lifecycle="active",
            expected_revision=created["revision"],
            database_path=database_path,
        )
    with pytest.raises(ValueError, match="profile_transition_unavailable"):
        sqlite_store.transition_candidate_profile_lifecycle(
            failed["profile_id"],
            lifecycle="archived",
            expected_revision=failed["revision"],
            database_path=database_path,
        )


def test_query_candidate_profiles_returns_compact_items_preserving_capabilities_and_detail(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "profiles-compact.sqlite3"
    skills = [f"Skill_{index}_" + ("x" * 64) for index in range(120)]
    yaml_payload = (
        "experiences: []\nprojects: []\nachievements: []\npreferences: {}\nskills:\n"
        + "".join(f"  - {skill}\n" for skill in skills)
    ).encode("utf-8")

    active = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=yaml_payload,
        original_filename="active.yaml",
        profile_name="Active Candidate",
        database_path=database_path,
    )
    archived_created = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=yaml_payload,
        original_filename="archived.yaml",
        profile_name="Archived Candidate",
        database_path=database_path,
    )
    archived = sqlite_store.transition_candidate_profile_lifecycle(
        archived_created["profile_id"],
        lifecycle="archived",
        expected_revision=archived_created["revision"],
        database_path=database_path,
    )
    failed = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=b"skills: [",
        original_filename="failed.yaml",
        profile_name=None,
        database_path=database_path,
    )

    active_page = sqlite_store.query_candidate_profiles(
        view="active", page=1, page_size=50, database_path=database_path
    )
    assert active_page["total"] == 2
    assert active_page["active_count"] == 2
    assert active_page["archived_count"] == 1
    by_id = {item["profile_id"]: item for item in active_page["items"]}
    assert set(by_id) == {active["profile_id"], failed["profile_id"]}
    for item in active_page["items"]:
        assert item["overview"] is None
        assert item["input"] is None
        assert item["profile"] is None

    active_item = by_id[active["profile_id"]]
    assert active_item["display_name"] == "Active Candidate"
    assert active_item["profile_name"] == "Active Candidate"
    assert active_item["revision"] == 1
    assert active_item["lifecycle"] == "active"
    assert active_item["creation_status"] == "succeeded"
    assert active_item["capabilities"] == {
        "inspect": True,
        "archive": True,
        "restore": False,
        "delete": False,
        "use_for_run": True,
    }

    failed_item = by_id[failed["profile_id"]]
    assert failed_item["creation_status"] == "failed"
    assert failed_item["failure"] == {"code": "invalid_yaml", "message": "Profile YAML is invalid."}
    assert failed_item["capabilities"]["use_for_run"] is False
    assert failed_item["capabilities"]["archive"] is False

    archived_page = sqlite_store.query_candidate_profiles(
        view="archived", page=1, page_size=50, database_path=database_path
    )
    assert archived_page["total"] == 1
    archived_item = archived_page["items"][0]
    assert archived_item["profile_id"] == archived["profile_id"]
    assert archived_item["overview"] is None
    assert archived_item["input"] is None
    assert archived_item["profile"] is None
    assert archived_item["capabilities"] == {
        "inspect": True,
        "archive": False,
        "restore": True,
        "delete": True,
        "use_for_run": False,
    }

    detail = sqlite_store.get_candidate_profile_detail(active["profile_id"], database_path=database_path)
    assert detail is not None
    assert detail["overview"] is not None
    assert detail["input"] is not None
    assert detail["profile"] is not None
    assert len(detail["profile"]["canonical"]["skills"]) == 120
    assert detail["overview"] == detail["profile"]["canonical"]


def test_query_candidate_profiles_is_read_only_without_schema_init_or_n_plus_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_path = tmp_path / "profiles-readonly.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(database_path))
    sqlite_store.initialize_control_plane_database(
        database_path, tmp_path / "missing-profile.yaml"
    )
    yaml_payload = b"experiences: []\nprojects: []\nachievements: []\npreferences: {}\nskills:\n  - Python\n"

    # Create staged confirmed profile + legacy active profile + archived referenced profile
    ready, _ = _candidate_profile_ready_to_confirm(database_path)
    confirmation = sqlite_store.get_candidate_profile_confirmation(
        ready["attempt_id"], database_path=database_path
    )
    assert confirmation is not None
    staged = sqlite_store.confirm_candidate_profile_creation_attempt(
        ready["attempt_id"],
        expected_revision=ready["revision"],
        expected_baseline_fingerprint=confirmation["approval_fingerprints"]["baseline"],
        expected_derived_fingerprint=confirmation["approval_fingerprints"]["derived"],
        expected_confirmation_fingerprint=confirmation["fingerprint"],
        idempotency_key="confirm-readonly-staged",
        database_path=database_path,
    )
    legacy_active = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=yaml_payload,
        original_filename="legacy.yaml",
        profile_name="Legacy Active",
        database_path=database_path,
    )
    referenced = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=yaml_payload,
        original_filename="referenced.yaml",
        profile_name="Referenced Archived",
        database_path=database_path,
    )
    sqlite_store.create_run_bundle(
        _make_run("run-readonly-ref"),
        input_resource={
            "strict_candidate_profile": True,
            "candidate_profile_id": referenced["profile_id"],
            "candidate_profile_revision_id": referenced["profile_revision_id"],
            "jobs_snapshot_json": '[{"title":"Analyst"}]',
            "jobs_manifest_json": "{}",
        },
        jobs=[{"title": "Analyst"}],
    )
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            "UPDATE run_inputs SET candidate_profile_id=NULL WHERE run_id=?",
            ("run-readonly-ref",),
        )
        conn.commit()
    archived_ref = sqlite_store.transition_candidate_profile_lifecycle(
        referenced["profile_id"],
        lifecycle="archived",
        expected_revision=referenced["revision"],
        database_path=database_path,
    )

    with sqlite3.connect(database_path) as conn:
        snapshot_before = {
            "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
            "profiles": conn.execute("SELECT COUNT(*) FROM candidate_profiles").fetchone()[0],
            "revisions": conn.execute("SELECT COUNT(*) FROM candidate_profile_revisions").fetchone()[0],
            "runs": conn.execute("SELECT COUNT(*) FROM pipeline_runs").fetchone()[0],
        }

    original_ensure = sqlite_store._ensure_control_plane_schema

    def forbid_schema_init(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("_ensure_control_plane_schema must not run on collection reads")

    statements: list[str] = []
    connect_uris: list[object] = []
    original_connect = sqlite_store.sqlite3.connect

    def traced_connect(database: object, *args: object, **kwargs: object):
        connect_uris.append((database, kwargs.get("uri")))
        connection = original_connect(database, *args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite_store, "_ensure_control_plane_schema", forbid_schema_init)
    monkeypatch.setattr(sqlite_store.sqlite3, "connect", traced_connect)

    active_page = sqlite_store.query_candidate_profiles(
        view="active", page=1, page_size=50, database_path=database_path
    )
    first_call_statements = list(statements)
    statements.clear()

    # Add two more active profiles (outside trace/read-only guard) and verify statement count stays constant (no N+1)
    monkeypatch.setattr(sqlite_store, "_ensure_control_plane_schema", original_ensure)
    monkeypatch.setattr(sqlite_store.sqlite3, "connect", original_connect)
    for idx in range(2):
        sqlite_store.create_candidate_profile_attempt(
            profile_bytes=yaml_payload,
            original_filename=f"extra-{idx}.yaml",
            profile_name=f"Extra {idx}",
            database_path=database_path,
        )
    monkeypatch.setattr(sqlite_store, "_ensure_control_plane_schema", forbid_schema_init)
    monkeypatch.setattr(sqlite_store.sqlite3, "connect", traced_connect)
    active_page_more = sqlite_store.query_candidate_profiles(
        view="active", page=1, page_size=50, database_path=database_path
    )
    second_call_statements = list(statements)
    statements.clear()

    archived_page = sqlite_store.query_candidate_profiles(
        view="archived", page=1, page_size=50, database_path=database_path
    )
    filtered_page = sqlite_store.query_candidate_profiles(
        view="active", status="succeeded", search="Legacy", page=1, page_size=50, database_path=database_path
    )

    all_statements = first_call_statements + second_call_statements + statements
    writes = ("BEGIN", "CREATE", "ALTER", "UPDATE", "INSERT", "DELETE", "REPLACE")
    assert not any(stmt.lstrip().upper().startswith(writes) for stmt in all_statements)
    assert all(isinstance(target, str) and "mode=ro" in target and uri is True for target, uri in connect_uris)
    assert len(first_call_statements) == len(second_call_statements)
    assert not any("profile_json" in stmt and "CASE" not in stmt for stmt in all_statements)

    assert active_page["total"] == 2
    assert active_page["active_count"] == 2
    assert active_page["archived_count"] == 1
    assert active_page_more["total"] == 4
    by_id = {item["profile_id"]: item for item in active_page["items"]}
    assert by_id[staged["profile_id"]]["creation"]["method"] == "staged-hybrid"
    assert by_id[staged["profile_id"]]["creation"]["attempt_id"] == ready["attempt_id"]
    assert by_id[legacy_active["profile_id"]]["creation"]["method"] == "legacy"

    assert archived_page["total"] == 1
    archived_item = archived_page["items"][0]
    assert archived_item["profile_id"] == archived_ref["profile_id"]
    assert archived_item["related_run_count"] == 1
    assert archived_item["capabilities"] == {
        "inspect": True,
        "archive": False,
        "restore": True,
        "delete": False,
        "use_for_run": False,
    }
    assert filtered_page["total"] == 1
    assert filtered_page["items"][0]["profile_id"] == legacy_active["profile_id"]

    with sqlite3.connect(database_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == snapshot_before["user_version"]
        assert conn.execute("SELECT COUNT(*) FROM candidate_profiles").fetchone()[0] == snapshot_before["profiles"] + 2
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_revisions").fetchone()[0] == snapshot_before["revisions"] + 2
        assert conn.execute("SELECT COUNT(*) FROM pipeline_runs").fetchone()[0] == snapshot_before["runs"]


def test_query_candidate_profiles_rejects_incompatible_schema_without_modifying_db(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "incompatible.sqlite3"
    with sqlite3.connect(database_path) as conn:
        conn.execute("CREATE TABLE preserved (value TEXT NOT NULL)")
        conn.execute("INSERT INTO preserved (value) VALUES ('keep')")
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
    before_bytes = database_path.read_bytes()

    with pytest.raises(sqlite_store.DatabaseSchemaIncompatibleError) as exc_info:
        sqlite_store.query_candidate_profiles(database_path=database_path)

    assert exc_info.value.found_version == 2
    assert database_path.read_bytes() == before_bytes
    with sqlite3.connect(database_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("SELECT value FROM preserved").fetchone() == ("keep",)


def test_delete_candidate_profile_removes_unreferenced_archived_profile(tmp_path: Path) -> None:
    database_path = tmp_path / "profiles.sqlite3"
    profile = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=b"experiences: []\nskills: []\nprojects: []\nachievements: []\npreferences: {}\n",
        original_filename="profile.yaml",
        profile_name="Candidate",
        database_path=database_path,
    )
    with pytest.raises(ValueError, match="candidate_profile_delete_requires_archive"):
        sqlite_store.delete_candidate_profile(
            profile["profile_id"], expected_revision=profile["revision"], idempotency_key="delete-active", database_path=database_path,
        )
    archived = sqlite_store.transition_candidate_profile_lifecycle(
        profile["profile_id"], lifecycle="archived", expected_revision=profile["revision"], database_path=database_path,
    )
    with pytest.raises(ValueError, match="candidate_profile_revision_conflict"):
        sqlite_store.delete_candidate_profile(
            profile["profile_id"], expected_revision=profile["revision"], idempotency_key="delete-stale", database_path=database_path,
        )

    deleted = sqlite_store.delete_candidate_profile(
        profile["profile_id"], expected_revision=archived["revision"], idempotency_key="delete-unreferenced", database_path=database_path,
    )

    assert deleted == {"profile_id": profile["profile_id"], "deleted": True}
    assert sqlite_store.delete_candidate_profile(
        profile["profile_id"], expected_revision=archived["revision"], idempotency_key="delete-unreferenced", database_path=database_path,
    ) == deleted
    with pytest.raises(ValueError, match="idempotency_conflict"):
        sqlite_store.delete_candidate_profile(
            profile["profile_id"], expected_revision=archived["revision"] + 1, idempotency_key="delete-unreferenced", database_path=database_path,
        )
    assert sqlite_store.get_candidate_profile_detail(profile["profile_id"], database_path=database_path) is None
    with sqlite3.connect(database_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_revisions").fetchone()[0] == 0


def test_delete_candidate_profile_rejects_referenced_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_path = tmp_path / "profiles.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(database_path))
    profile = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=b"experiences: []\nskills: []\nprojects: []\nachievements: []\npreferences: {}\n",
        original_filename="profile.yaml",
        profile_name="Candidate",
        database_path=database_path,
    )
    sqlite_store.create_run_bundle(
        _make_run("run-profile-delete-reference"),
        input_resource={
            "strict_candidate_profile": True,
            "candidate_profile_id": profile["profile_id"],
            "jobs_snapshot_json": '[{"title":"Analyst"}]',
            "jobs_manifest_json": "{}",
        },
        jobs=[{"title": "Analyst"}],
    )
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            "UPDATE run_inputs SET candidate_profile_id=NULL WHERE run_id=?",
            ("run-profile-delete-reference",),
        )
        conn.commit()
    archived = sqlite_store.transition_candidate_profile_lifecycle(
        profile["profile_id"], lifecycle="archived", expected_revision=profile["revision"], database_path=database_path,
    )

    with pytest.raises(ValueError, match="candidate_profile_delete_referenced"):
        sqlite_store.delete_candidate_profile(
            profile["profile_id"], expected_revision=archived["revision"], idempotency_key="delete-referenced", database_path=database_path,
        )
    retained = sqlite_store.get_candidate_profile_detail(profile["profile_id"], database_path=database_path)
    assert retained is not None
    assert retained["related_run_count"] == 1
    assert retained["capabilities"]["delete"] is False


def test_delete_candidate_profile_cascades_linked_creation_artifacts(tmp_path: Path) -> None:
    database_path = tmp_path / "profiles.sqlite3"
    ready, _ = _candidate_profile_ready_to_confirm(database_path)
    confirmation = sqlite_store.get_candidate_profile_confirmation(
        ready["attempt_id"], database_path=database_path
    )
    assert confirmation is not None
    profile = sqlite_store.confirm_candidate_profile_creation_attempt(
        ready["attempt_id"],
        expected_revision=ready["revision"],
        expected_baseline_fingerprint=confirmation["approval_fingerprints"]["baseline"],
        expected_derived_fingerprint=confirmation["approval_fingerprints"]["derived"],
        expected_confirmation_fingerprint=confirmation["fingerprint"],
        idempotency_key="confirm-delete-cascade",
        database_path=database_path,
    )
    archived = sqlite_store.transition_candidate_profile_lifecycle(
        profile["profile_id"], lifecycle="archived", expected_revision=profile["revision"], database_path=database_path,
    )

    sqlite_store.delete_candidate_profile(
        profile["profile_id"], expected_revision=archived["revision"], idempotency_key="delete-cascade", database_path=database_path,
    )

    assert sqlite_store.get_candidate_profile_creation_attempt(
        ready["attempt_id"], database_path=database_path
    ) is None
    with sqlite3.connect(database_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_source_documents").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_baseline_snapshots").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM candidate_profile_derived_snapshots").fetchone()[0] == 0


def test_candidate_profile_pre_admission_validation_creates_no_rows(tmp_path: Path) -> None:
    database_path = tmp_path / "profiles.sqlite3"

    for filename, payload, error in (
        ("profile.yml", b"skills: []", "profile_file_type_invalid"),
        ("profile.yaml", b"", "profile_file_empty"),
        ("profile.yaml", b"x" * (1024 * 1024 + 1), "profile_file_too_large"),
    ):
        with pytest.raises(ValueError, match=error):
            sqlite_store.create_candidate_profile_attempt(
                profile_bytes=payload,
                original_filename=filename,
                profile_name=None,
                database_path=database_path,
            )

    assert not database_path.exists()
    with pytest.raises(FileNotFoundError):
        sqlite_store.query_candidate_profiles(database_path=database_path)
    assert not database_path.exists()


def test_candidate_profile_unexpected_processing_failure_is_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "fitcv.candidate.load_profile_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("secret parser detail")),
    )

    failed = sqlite_store.create_candidate_profile_attempt(
        profile_bytes=b"skills: []\n",
        original_filename="profile.yaml",
        profile_name=None,
        database_path=tmp_path / "profiles.sqlite3",
    )

    assert failed["creation_status"] == "failed"
    assert failed["failure"] == {
        "code": "profile_processing_failed",
        "message": "Candidate profile could not be processed.",
    }


def test_insert_run_round_trips_from_sqlite() -> None:
    run = _make_run()

    _insert_run(run)
    stored = sqlite_store.get_run(run.run_id)

    assert stored is not None
    assert stored.run_id == run.run_id
    assert stored.status == RunStatus.QUEUED


def test_update_status_and_events_persist() -> None:
    run = _make_run("run-events")
    _insert_run(run)

    result = sqlite_store.update_run_status(
        run.run_id,
        RunStatus.RUNNING,
        None,
        project = "local",
        dataset = "fitcv",
        started_at=datetime.datetime.now(datetime.timezone.utc),
    )
    event = RunEvent(
        run_id=run.run_id,
        event_id=str(uuid.uuid4()),
        stage="enrich",
        level="info",
        message="started",
        created_at=datetime.datetime.now(datetime.timezone.utc),
        payload_json=json.dumps({"attempt": 1}),
    )
    sqlite_store.append_event(event)

    stored = sqlite_store.get_run(run.run_id)
    events = sqlite_store.get_events(run.run_id)

    assert result["persistence_status"] == "persisted"
    assert stored is not None
    assert stored.status == RunStatus.RUNNING
    assert len(events) == 1
    assert json.loads(str(events[0].payload_json)) == {"attempt": 1}


def test_cv_generation_start_event_marks_active_stage_running() -> None:
    run_id = "run-cv-generation-stage-start"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": "Analyst", "job_url": "https://example.com/analyst"}],
    )
    sqlite_store.update_run_status(run_id, RunStatus.RUNNING)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            """UPDATE run_stage_executions
               SET status='skipped', progress_total=30, finished_at='prior-snapshot'
               WHERE run_id=? AND stage_id='cv-generation'""",
            (run_id,),
        )
        conn.commit()

    event = RunEvent(
        run_id=run_id,
        event_id="cv-generation-start-1",
        stage="layer4_cv_generation_started",
        level="info",
        message="CV generation started [item 1/15]",
        created_at=datetime.datetime.now(datetime.timezone.utc),
        payload_json=json.dumps(
            {
                "event_name": "cv_generation_started",
                "input_snapshot": {"generation_index": 0, "generation_total": 15},
                "artifact_refs": {"stage_id": "cv_generation"},
            }
        ),
    )
    sqlite_store.append_event(event)

    with sqlite_store._sqlite_connection(
        Path(sqlite_store._local_sqlite_path()), read_only=True
    ) as conn:
        stage = conn.execute(
            """SELECT status, progress_completed, progress_total, started_at, finished_at
               FROM run_stage_executions WHERE run_id=? AND stage_id='cv-generation'""",
            (run_id,),
        ).fetchone()

    stored_event = sqlite_store.get_events(run_id)[0]
    assert tuple(stage[:3]) == ("running", 0, 15)
    assert stage[3] == stored_event.created_at.isoformat()
    assert stage[4] is None
    detail = sqlite_store.get_run_detail(run_id)
    cv_stage = next(item for item in detail["stages"] if item["stage_id"] == "cv-generation")
    assert cv_stage["status"] == "running"
    assert cv_stage["progress_total"] == 15


def test_enrichment_progress_event_marks_active_stage_running() -> None:
    from dataclasses import replace

    run_id = "run-enrichment-stage-progress"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": "Analyst", "job_url": "https://example.com/analyst"}],
    )
    sqlite_store.update_run_status(run_id, RunStatus.RUNNING)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            """UPDATE run_stage_executions
               SET status='skipped', progress_total=0, finished_at='prior-snapshot'
               WHERE run_id=? AND stage_id='enrichment'""",
            (run_id,),
        )
        conn.commit()

    event = RunEvent(
        run_id=run_id,
        event_id="enrichment-work-progress-1",
        stage="enrich_heartbeat",
        level="info",
        message="Enrich in progress",
        created_at=datetime.datetime.now(datetime.timezone.utc),
        payload_json=json.dumps(
            {"phase": "work_progress", "fresh_jobs_total": 30, "fresh_jobs_completed": 10}
        ),
    )
    sqlite_store.append_event(event)
    for event_id, payload in (
        ("older-progress", {"fresh_jobs_completed": 5}),
        ("invalid-progress", {"fresh_jobs_completed": 31}),
        ("legacy-progress", {}),
    ):
        sqlite_store.append_event(replace(
            event, event_id=event_id,
            payload_json=json.dumps({"phase": "work_progress", "fresh_jobs_total": 30, **payload}),
        ))

    with sqlite_store._sqlite_connection(
        Path(sqlite_store._local_sqlite_path()), read_only=True
    ) as conn:
        stage = conn.execute(
            """SELECT status, progress_completed, progress_total, started_at, finished_at
               FROM run_stage_executions WHERE run_id=? AND stage_id='enrichment'""",
            (run_id,),
        ).fetchone()

    assert tuple(stage[:3]) == ("running", 10, 30)
    stored_event = next(row for row in sqlite_store.get_events(run_id) if row.event_id == event.event_id)
    assert stage[3] == stored_event.created_at.isoformat()
    assert stage[4] is None
    detail = sqlite_store.get_run_detail(run_id)
    enrichment = next(item for item in detail["stages"] if item["stage_id"] == "enrichment")
    assert enrichment["status"] == "running"
    assert enrichment["progress_total"] == 30
    assert enrichment["progress_completed"] == 10


def test_cv_generation_start_event_does_not_reopen_terminal_stage() -> None:
    run_id = "run-cv-generation-stage-terminal"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": "Analyst", "job_url": "https://example.com/analyst"}],
    )
    sqlite_store.update_run_status(run_id, RunStatus.RUNNING)
    finished_at = "2026-12-15T17:00:00+00:00"
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            """UPDATE run_stage_executions
               SET status='succeeded', progress_completed=15, progress_total=15,
                   started_at='2026-12-15T16:00:00+00:00', finished_at=?
               WHERE run_id=? AND stage_id='cv-generation'""",
            (finished_at, run_id),
        )
        conn.commit()

    event = RunEvent(
        run_id=run_id,
        event_id="cv-generation-start-late",
        stage="layer4_cv_generation_started",
        level="info",
        message="CV generation started [item 1/15]",
        created_at=datetime.datetime.now(datetime.timezone.utc),
        payload_json=json.dumps(
            {
                "event_name": "cv_generation_started",
                "input_snapshot": {"generation_index": 0, "generation_total": 15},
                "artifact_refs": {"stage_id": "cv_generation"},
            }
        ),
    )
    sqlite_store.append_event(event)

    with sqlite_store._sqlite_connection(
        Path(sqlite_store._local_sqlite_path()), read_only=True
    ) as conn:
        stage = conn.execute(
            """SELECT status, progress_completed, progress_total, started_at, finished_at
               FROM run_stage_executions WHERE run_id=? AND stage_id='cv-generation'""",
            (run_id,),
        ).fetchone()

    assert tuple(stage) == (
        "succeeded", 15, 15, "2026-12-15T16:00:00+00:00", finished_at
    )


def test_duplicate_cv_generation_start_event_does_not_reopen_skipped_stage() -> None:
    from fitcv_cp.models import build_process_event

    run_id = "run-cv-generation-stage-duplicate"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": "Analyst", "job_url": "https://example.com/analyst"}],
    )
    sqlite_store.update_run_status(run_id, RunStatus.RUNNING)
    event = build_process_event(
        process_type="pipeline",
        process_id=run_id,
        event_id="cv-generation-start-duplicate",
        operation="layer4_cv_generation_started",
        state="progress",
        level="info",
        message="CV generation started [item 1/15]",
        payload={
            "event_name": "cv_generation_started",
            "input_snapshot": {"generation_index": 0, "generation_total": 15},
            "artifact_refs": {"stage_id": "cv_generation"},
        },
    )
    sqlite_store.append_process_event(event)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            """UPDATE run_stage_executions SET status='skipped', finished_at='finished'
               WHERE run_id=? AND stage_id='cv-generation'""",
            (run_id,),
        )
        conn.commit()

    sqlite_store.append_process_event(event)

    with sqlite_store._sqlite_connection(
        Path(sqlite_store._local_sqlite_path()), read_only=True
    ) as conn:
        stage = conn.execute(
            "SELECT status, finished_at FROM run_stage_executions WHERE run_id=? AND stage_id='cv-generation'",
            (run_id,),
        ).fetchone()
    assert tuple(stage) == ("skipped", "finished")


def test_update_status_running_clears_terminal_finished_at_for_replay() -> None:
    run = _make_run("run-replay")
    run.status = RunStatus.SUCCEEDED
    run.finished_at = datetime.datetime.now(datetime.timezone.utc)
    _insert_run(run)

    sqlite_store.update_run_status(
        run.run_id,
        RunStatus.RUNNING,
        started_at=datetime.datetime.now(datetime.timezone.utc),
    )

    stored = sqlite_store.get_run(run.run_id)
    assert stored is not None
    assert stored.status == RunStatus.RUNNING
    assert stored.finished_at is None


def test_terminal_status_invalidates_stale_continuation_projection() -> None:
    run_id = "run-terminal-clears-continuation"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": "Analyst", "job_url": "https://example.com/1"}],
    )
    sqlite_store.update_run_checkpoint(
        run_id,
        checkpoint_status="queued_for_continue",
        next_stage="ranking",
        last_completed_stage="shortlist",
        completed_stages=["normalize", "shortlist"],
        checkpoint_payload_json=json.dumps({"remaining_ids": ["job-1"]}),
    )
    sqlite_store.update_run_stage_transition_artifacts(
        run_id,
        json.dumps(
            {
                "run_id": run_id,
                "status": "awaiting_continue",
                "snapshot_complete": False,
                "degradation_reason": "checkpoint_partial_snapshot",
                "artifacts": {"stages": {"shortlist": {"status": "completed"}}},
            }
        ),
    )

    sqlite_store.update_run_status(
        run_id,
        RunStatus.FAILED,
        finished_at=datetime.datetime.now(datetime.timezone.utc),
        error_stage="ranking",
        error_message="ranking_handoff_incomplete",
    )

    stored = sqlite_store.get_run(run_id)
    assert stored is not None
    assert stored.status is RunStatus.FAILED
    assert stored.checkpoint_status == RunStatus.FAILED.value
    assert stored.next_stage == "ranking"
    assert stored.last_completed_stage == "shortlist"
    stage_projection = json.loads(str(stored.stage_transition_artifacts_json))
    assert stage_projection["status"] == RunStatus.FAILED.value
    assert stage_projection["snapshot_complete"] is False
    assert stage_projection["degradation_reason"] == "terminal_failure"


def test_run_json_updates_and_schema_status_use_sqlite_only_terms() -> None:
    run = _make_run("run-json")
    _insert_run(run)

    sqlite_store.update_run_results_export(
        run.run_id,
        json.dumps({"jobs": [{"job_url": "https://example.com/1"}]}),
        None,
        project = "local",
        dataset = "fitcv",
    )
    sqlite_store.update_run_stage_transition_artifacts(
        run.run_id,
        json.dumps({"artifacts": {"stages": {"enrich": {"status": "completed"}}}}),
        None,
        project = "local",
        dataset = "fitcv",
    )

    stored = sqlite_store.get_run(run.run_id)
    schema_status = sqlite_store.get_pipeline_runs_schema_status(None, project = "local", dataset = "fitcv")

    assert stored is not None
    assert json.loads(str(stored.results_export_json))["jobs"][0]["job_url"] == "https://example.com/1"
    assert schema_status["warning"] == "sqlite_mode_no_remote_schema_check"
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as conn:
        legacy_tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (?, ?)",
                ("local_pipeline_runs", "local_pipeline_run_events"),
            )
        }
    assert legacy_tables == set()


def test_list_filter_results_for_run_decodes_marks_and_reasons() -> None:
    sqlite_store.create_run_bundle(
        _make_run("run-filter"),
        input_resource={"candidate_profile_name": "Profile", "candidate_profile_json": "{}"},
        jobs=[{"title": "Job", "job_url": "https://example.com/job-1"}],
    )
    sqlite_store.replace_filter_results("run-filter", [{
        "job_url": "https://example.com/job-1", "passed": True,
        "reasons": ["matched_required_skills"], "marks": [{"code": "required_skill"}],
    }])

    rows = sqlite_store.list_filter_results_for_run("run-filter")

    assert len(rows) == 1
    assert rows[0]["passed"] is True
    assert rows[0]["reasons"] == ["matched_required_skills"]
    assert rows[0]["marks"] == [{"code": "required_skill"}]


def test_replace_filter_results_accepts_unambiguous_legacy_url_rows() -> None:
    run_id = "run-filter-legacy-url"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": "Job", "job_url": "https://example.com/job-1"}],
    )

    sqlite_store.replace_filter_results(run_id, [{
        "job_url": "https://example.com/job-1",
        "passed": True,
        "reasons": ["matched_required_skills"],
    }])

    rows = sqlite_store.query_run_jobs(run_id, page_size=20, stage="screening")["items"]
    assert rows[0]["run_job_id"]
    assert rows[0]["status"] == "passed"


def test_replace_filter_results_accepts_incoming_fingerprint_without_persisted_snapshot() -> None:
    run_id = "run-filter-incoming-fingerprint"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": "Job", "job_url": "https://example.com/job-1"}],
    )

    sqlite_store.replace_filter_results(run_id, [{
        "job_url": "https://example.com/job-1",
        "raw_job_fingerprint": "incoming-fingerprint",
        "passed": True,
        "reasons": ["matched_required_skills"],
    }])

    rows = sqlite_store.query_run_jobs(run_id, page_size=20, stage="screening")["items"]
    assert rows[0]["status"] == "passed"


def test_local_sqlite_path_uses_control_plane_config_when_env_missing(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FITCV_CP_SQLITE_PATH", raising=False)
    config_path = tmp_path / "config" / "runtime" / "control_plane.yaml"
    config_path.parent.mkdir(parents=True)
    canonical_text = (
        Path(__file__).parents[2] / "config" / "runtime" / "control_plane.yaml"
    ).read_text(encoding="utf-8")
    assert "path: data/fitcv_cp.sqlite3" in canonical_text
    config_path.write_text(
        canonical_text.replace(
            "path: data/fitcv_cp.sqlite3",
            f"path: {(tmp_path / 'from-config.sqlite3').as_posix()}",
        ),
        encoding="utf-8",
    )

    assert Path(sqlite_store._local_sqlite_path()) == tmp_path / "from-config.sqlite3"


def test_query_runs_projects_summary_without_hydrating_full_compatibility_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _make_run("run-summary-projection")
    run.status = RunStatus.SUCCEEDED
    run.completed_stages = ["ranking"]
    run.results_export_json = json.dumps({"summary": "available"})
    _insert_run(run)

    def reject_full_run_hydration(_run_json: str) -> None:
        raise AssertionError("Runs-list projection parsed the full compatibility payload")

    monkeypatch.setattr(sqlite_store, "_pipeline_run_from_json", reject_full_run_hydration)

    item = next(
        item for item in sqlite_store.query_runs(view="all")["items"]
        if item["run_id"] == run.run_id
    )

    assert item["backend_status"] == RunStatus.SUCCEEDED.value
    assert item["capabilities"]["archive"] is True
    assert item["debug_bundle"]["status"] == "available"
    assert item["_reconciliation"]["completed_stages"] == ["ranking"]


def test_query_runs_keeps_debug_bundle_available_for_legacy_stage_artifact_field() -> None:
    run = _make_run("run-legacy-debug-bundle")
    _insert_run(run)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        row = conn.execute(
            "SELECT compatibility_json FROM pipeline_runs WHERE run_id=?", (run.run_id,)
        ).fetchone()
        compatibility = json.loads(str(row[0]))
        compatibility.pop("stage_transition_artifacts_json", None)
        compatibility["stage_artifacts_json"] = '{"legacy":"available"}'
        conn.execute(
            "UPDATE pipeline_runs SET compatibility_json=? WHERE run_id=?",
            (json.dumps(compatibility), run.run_id),
        )
        conn.commit()

    item = next(
        item for item in sqlite_store.query_runs(view="all")["items"]
        if item["run_id"] == run.run_id
    )

    assert item["debug_bundle"]["status"] == "available"


def test_query_runs_keeps_debug_bundle_available_for_legacy_settings_used_field() -> None:
    run = _make_run("run-legacy-settings-debug-bundle")
    _insert_run(run)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        compatibility = {"settings_used_json": '{"legacy":"available"}'}
        conn.execute(
            "UPDATE pipeline_runs SET settings_used_json=NULL, compatibility_json=? WHERE run_id=?",
            (json.dumps(compatibility), run.run_id),
        )
        conn.commit()

    item = next(
        item for item in sqlite_store.query_runs(view="all")["items"]
        if item["run_id"] == run.run_id
    )

    assert item["debug_bundle"]["status"] == "available"


def test_query_runs_is_read_only_after_schema_initialization(monkeypatch: pytest.MonkeyPatch) -> None:
    _insert_run(_make_run("run-read-only"))
    statements: list[str] = []
    original_connect = sqlite_store.sqlite3.connect

    def connect(*args: object, **kwargs: object):
        connection = original_connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite_store.sqlite3, "connect", connect)
    sqlite_store.query_runs(view="all")

    writes = ("CREATE", "ALTER", "UPDATE", "INSERT", "DELETE", "REPLACE")
    assert not any(statement.lstrip().upper().startswith(writes) for statement in statements)


def test_ordinary_control_plane_reads_are_write_free(monkeypatch: pytest.MonkeyPatch) -> None:
    database_path = Path(os.environ["FITCV_CP_SQLITE_PATH"])
    sqlite_store.startup_control_plane_database(database_path, database_path.with_name("missing-profile.yaml"))
    statements: list[str] = []
    original_connect = sqlite_store.sqlite3.connect

    def traced_connect(*args: object, **kwargs: object):
        connection = original_connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite_store.sqlite3, "connect", traced_connect)
    sqlite_store.query_bookmarks(database_path=database_path)
    sqlite_store.query_synonym_suggestions(database_path=database_path)
    sqlite_store.query_scans(database_path=database_path)

    writes = ("BEGIN", "CREATE", "ALTER", "UPDATE", "INSERT", "DELETE", "REPLACE")
    assert not any(statement.lstrip().upper().startswith(writes) for statement in statements)


def test_locked_control_plane_read_fails_visibly(monkeypatch: pytest.MonkeyPatch) -> None:
    def locked_connect(*args: object, **kwargs: object):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sqlite_store.sqlite3, "connect", locked_connect)
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        sqlite_store.query_runs(view="all")


def test_update_run_status_rejects_stale_projection_revision() -> None:
    run = _make_run("run-revision-conflict")
    _insert_run(run)

    result = sqlite_store.update_run_status(
        run.run_id,
        RunStatus.RUNNING,
        expected_row_revision=999,
    )

    assert result["persistence_status"] == "degraded"
    assert result["degradation_reason"] == "run_revision_conflict"
    assert sqlite_store.get_run(run.run_id).status is RunStatus.QUEUED



def test_idempotent_action_replays_same_fingerprint_and_rejects_conflict() -> None:
    first = sqlite_store.reserve_idempotent_action("runs:create", "key-1", "fingerprint-1")
    sqlite_store.complete_idempotent_action(first["action_id"], {"run_id": "run-1"})

    replay = sqlite_store.reserve_idempotent_action("runs:create", "key-1", "fingerprint-1")

    assert replay["replayed"] is True
    assert replay["response"] == {"run_id": "run-1"}
    with pytest.raises(ValueError, match="idempotency_conflict"):
        sqlite_store.reserve_idempotent_action("runs:create", "key-1", "fingerprint-2")


def test_failed_idempotent_action_can_be_reserved_again() -> None:
    first = sqlite_store.reserve_idempotent_action("cv-review", "key-failed", "fingerprint-1")
    sqlite_store.fail_idempotent_action(first["action_id"])

    retry = sqlite_store.reserve_idempotent_action("cv-review", "key-failed", "fingerprint-1")

    assert retry["action_id"] == first["action_id"]
    assert retry["replayed"] is False
    assert retry["status"] == "queued"


def test_failed_idempotent_action_only_one_concurrent_retry_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    first = sqlite_store.reserve_idempotent_action("cv-review", "key-race", "fingerprint-1")
    sqlite_store.fail_idempotent_action(first["action_id"])
    select_barrier = threading.Barrier(2)
    connection_state = threading.local()
    original_connection = sqlite_store._sqlite_connection

    class SynchronizedConnection:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self._connection = connection

        @property
        def row_factory(self) -> Any:
            return self._connection.row_factory

        @row_factory.setter
        def row_factory(self, value: Any) -> None:
            self._connection.row_factory = value

        def execute(self, sql: str, *args: Any) -> Any:
            cursor = self._connection.execute(sql, *args)
            if (
                str(sql).lstrip().startswith(
                    "SELECT * FROM idempotent_actions WHERE action_scope=?"
                )
                and not getattr(connection_state, "synchronized", False)
            ):
                connection_state.synchronized = True
                select_barrier.wait(timeout=5)
            return cursor

        def __getattr__(self, name: str) -> Any:
            return getattr(self._connection, name)

    @contextlib.contextmanager
    def synchronized_connection(path: Path, *, read_only: bool = False) -> Any:
        with original_connection(path, read_only=read_only) as connection:
            yield SynchronizedConnection(connection)

    monkeypatch.setattr(sqlite_store, "_sqlite_connection", synchronized_connection)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: sqlite_store.reserve_idempotent_action(
                    "cv-review", "key-race", "fingerprint-1"
                ),
                range(2),
            )
        )

    assert sorted(result["replayed"] for result in results) == [False, True]


def test_bookmark_is_deleted_with_archived_run() -> None:
    run = _make_run("run-bookmark")
    run.status = RunStatus.SUCCEEDED
    run.archived_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=10)
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json", "media_type": "application/json",
            "jobs_snapshot_json": '[{"title":"Alpha"}]', "jobs_manifest_json": "{}",
            "candidate_profile_name": "Profile", "candidate_profile_json": "{}",
            "settings_revision": "settings-1", "settings_snapshot_json": "{}",
        },
        jobs=[{"title": "Alpha", "job_url": "https://example.com/a"}],
    )
    run_job_id = sqlite_store.query_run_jobs(run.run_id)["items"][0]["run_job_id"]
    sqlite_store.set_bookmark(run_job_id)

    sqlite_store.delete_archived_runs("all", run_ids=[run.run_id])

    assert sqlite_store.list_bookmarks() == []






def test_rule_filter_schema_upgrade_adds_eligibility_columns() -> None:
    db_path = Path(sqlite_store._local_sqlite_path())
    with sqlite_store._sqlite_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE rule_filter_results (
                run_id TEXT NOT NULL,
                job_url TEXT NOT NULL,
                passed INTEGER NOT NULL,
                reasons TEXT NOT NULL,
                marks_json TEXT,
                filtered_at TEXT NOT NULL
            )
            """
        )
        sqlite_store._ensure_local_rule_filter_results_table(conn)
        columns = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(rule_filter_results)").fetchall()
        }

    assert {
        "raw_job_fingerprint",
        "source_job_url",
        "fit_factor_results_json",
        "eligibility_policy_fingerprint",
        "eligibility_decision",
        "eligibility_reason_codes_json",
    }.issubset(columns)


def test_replace_filter_results_round_trips_explicit_eligibility_columns() -> None:
    factor_results = {
        "language_fit": {
            "factor_id": "language_fit",
            "policy_version": "eligibility-v1",
            "mode": "gate_required",
            "eligibility_decision": "reject",
            "ranking_enabled": False,
            "ranking_value": None,
            "diagnostic_code": "language_required_unmet",
            "evaluation": {
                "factor_id": "language_fit",
                "status": "fail",
                "score": 0.0,
                "confidence": 1.0,
                "reason_code": "language_required_unmet",
                "evidence": {},
                "evaluator_version": "language-fit-evaluator-v1",
                "normalizer_version": "language-fit-normalizer-v1",
            },
        }
    }
    sqlite_store.create_run_bundle(
        _make_run("run-eligibility"),
        input_resource={"candidate_profile_name": "Profile", "candidate_profile_json": "{}"},
        jobs=[{"title": "Job", "job_url": "https://example.com/job-1"}],
    )
    sqlite_store.replace_filter_results(
        "run-eligibility",
        [
            {
                "job_url": "https://example.com/job-1",
                "source_job_url": "https://example.com/job-1",
                "raw_job_fingerprint": "raw-1",
                "passed": False,
                "reasons": ["eligibility_language_fit_failed"],
                "marks": [{"code": "legacy_mark"}],
                "filtered_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "fit_factor_results": factor_results,
                "eligibility_policy_fingerprint": "policy-fingerprint",
                "eligibility_decision": "reject",
                "eligibility_reason_codes": ["language_required_unmet"],
            }
        ],
    )

    rows = sqlite_store.list_filter_results_for_run("run-eligibility")

    assert rows[0]["fit_factor_results"] == factor_results
    assert rows[0]["eligibility_policy_fingerprint"] == "policy-fingerprint"
    assert rows[0]["eligibility_decision"] == "reject"
    assert rows[0]["eligibility_reason_codes"] == ["language_required_unmet"]
    assert rows[0]["marks"] == [{"code": "legacy_mark"}]
    assert "fit_factor_results" not in rows[0]["marks"][0]


def test_list_filter_results_for_run_defaults_optional_eligibility_fields() -> None:
    sqlite_store.create_run_bundle(
        _make_run("run-minimal-filter"),
        input_resource={"candidate_profile_name": "Profile", "candidate_profile_json": "{}"},
        jobs=[{"title": "Job", "job_url": "https://example.com/minimal"}],
    )
    sqlite_store.replace_filter_results("run-minimal-filter", [{
        "job_url": "https://example.com/minimal", "passed": True, "reasons": [], "marks": [],
    }])

    rows = sqlite_store.list_filter_results_for_run("run-minimal-filter")

    assert rows[0]["fit_factor_results"] == {}
    assert rows[0]["eligibility_reason_codes"] == []
    assert rows[0]["eligibility_policy_fingerprint"] is None
    assert rows[0]["eligibility_decision"] is None

def test_process_event_ledger_merges_sqlite_and_atomic_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv_cp.models import build_process_event

    monkeypatch.setenv("FITCV_CP_LOCAL_EVENT_HISTORY_DIR", str(tmp_path / "events"))
    first = build_process_event(
        process_type="pipeline",
        process_id="a/b",
        operation="start",
        state="started",
        level="info",
        message="started",
        payload={"attempt": 1},
        event_id="event-1",
    )
    second = build_process_event(
        process_type="pipeline",
        process_id="a:b",
        operation="finish",
        state="succeeded",
        level="info",
        message="finished",
        payload={"attempt": 1},
        event_id="event-2",
    )

    original_insert = sqlite_store._insert_process_event
    sqlite_store.append_process_event(first)
    monkeypatch.setattr(
        sqlite_store,
        "_insert_process_event",
        lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error")),
    )
    result = sqlite_store.append_process_event(second)

    page = sqlite_store.get_process_events("pipeline", "a/b")
    other_page = sqlite_store.get_process_events("pipeline", "a:b")

    assert result["persistence_backend"] == "journal"
    assert [event.event_id for event in page["events"]] == ["event-1"]
    assert other_page["events"] == []
    journal_file = next(sqlite_store._process_event_journal_dir("pipeline", "a:b").glob("*.json"))
    assert other_page["pending_recovery_count"] == 1
    assert journal_file.exists()
    assert sqlite_store._process_event_journal_dir("pipeline", "a/b") != sqlite_store._process_event_journal_dir("pipeline", "a:b")
    monkeypatch.setattr(sqlite_store, "_insert_process_event", original_insert)
    recovered = sqlite_store.recover_process_event_journal("pipeline", "a:b")
    assert recovered["recovered"] == 1
    assert recovered["pending"] == 0
    assert not journal_file.exists()
    assert [event.event_id for event in sqlite_store.get_process_events("pipeline", "a:b")["events"]] == ["event-2"]


def test_process_event_pages_keep_v1_after_and_add_latest_older_pages() -> None:
    from fitcv_cp.models import build_process_event

    timestamp = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
    for event_id in ("event-0", "event-1", "event-2", "event-3"):
        sqlite_store.append_process_event(build_process_event(
            process_type="pipeline", process_id="cursor-pages", operation="step",
            state="progress", level="info", message=event_id, event_id=event_id,
            recorded_at=timestamp,
        ))

    latest = sqlite_store.get_process_events("pipeline", "cursor-pages", limit=2, direction="before")
    assert [event.event_id for event in latest["events"]] == ["event-2", "event-3"]
    assert latest["has_more_before"] is True
    assert latest["after_cursor"]
    older = sqlite_store.get_process_events(
        "pipeline", "cursor-pages", limit=2, cursor=latest["before_cursor"], direction="before"
    )
    assert [event.event_id for event in older["events"]] == ["event-0", "event-1"]
    assert older["before_cursor"] is None
    forward_first = sqlite_store.get_process_events("pipeline", "cursor-pages", limit=2)
    forward_next = sqlite_store.get_process_events(
        "pipeline", "cursor-pages", limit=2, cursor=forward_first["next_cursor"]
    )
    assert [event.event_id for event in forward_first["events"]] == ["event-0", "event-1"]
    assert [event.event_id for event in forward_next["events"]] == ["event-2", "event-3"]
    assert forward_next["next_cursor"] is None


def test_process_event_reads_do_not_initialize_or_replay_journals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv_cp.models import build_process_event

    event = build_process_event(
        process_type="pipeline", process_id="read-only-journal", operation="step",
        state="progress", level="info", message="pending", event_id="read-only-event",
    )
    original_insert = sqlite_store._insert_process_event
    monkeypatch.setattr(
        sqlite_store,
        "_insert_process_event",
        lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error")),
    )
    sqlite_store.append_process_event(event)
    monkeypatch.setattr(sqlite_store, "_insert_process_event", original_insert)
    journal_file = next(sqlite_store._process_event_journal_dir("pipeline", "read-only-journal").glob("*.json"))
    monkeypatch.setattr(
        sqlite_store,
        "_ensure_process_event_tables",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("GET must remain read-only")),
    )

    page = sqlite_store.get_process_events("pipeline", "read-only-journal")

    assert page["events"] == []
    assert page["pending_recovery_count"] == 1
    assert page["total_count"] == 1
    assert journal_file.exists()


def test_process_event_retry_runs_on_subsequent_append_and_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fitcv_cp.models import build_process_event

    monkeypatch.setenv("FITCV_CP_LOCAL_EVENT_HISTORY_DIR", str(tmp_path / "events"))
    sqlite_store.initialize_control_plane_database(
        Path(sqlite_store._local_sqlite_path()), tmp_path / "missing-profile.yaml"
    )
    first = build_process_event(
        process_type="pipeline", process_id="append-recovery", operation="step",
        state="progress", level="info", message="journaled", event_id="journaled-event",
        recorded_at=datetime.datetime(2026, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc),
    )
    second = build_process_event(
        process_type="pipeline", process_id="append-recovery", operation="step",
        state="progress", level="info", message="appended", event_id="appended-event",
        recorded_at=datetime.datetime(2026, 1, 1, 0, 0, 1, tzinfo=datetime.timezone.utc),
    )
    original_insert = sqlite_store._insert_process_event
    monkeypatch.setattr(
        sqlite_store,
        "_insert_process_event",
        lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error")),
    )
    sqlite_store.append_process_event(first)
    monkeypatch.setattr(sqlite_store, "_insert_process_event", original_insert)
    sqlite_store.append_process_event(second)

    journal_dir = sqlite_store._process_event_journal_dir("pipeline", "append-recovery")
    assert list(journal_dir.glob("*.json")) == []
    assert [event.event_id for event in sqlite_store.get_process_events(
        "pipeline", "append-recovery"
    )["events"]] == ["journaled-event", "appended-event"]

    startup_event = build_process_event(
        process_type="pipeline", process_id="startup-recovery", operation="step",
        state="progress", level="info", message="journaled", event_id="startup-event",
    )
    monkeypatch.setattr(
        sqlite_store,
        "_insert_process_event",
        lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error")),
    )
    sqlite_store.append_process_event(startup_event)
    monkeypatch.setattr(sqlite_store, "_insert_process_event", original_insert)
    sqlite_store.startup_control_plane_database(
        Path(sqlite_store._local_sqlite_path()), tmp_path / "missing-profile.yaml"
    )
    assert list(sqlite_store._process_event_journal_dir("pipeline", "startup-recovery").glob("*.json")) == []


def test_process_event_journal_read_tolerates_concurrent_file_removal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("FITCV_CP_LOCAL_EVENT_HISTORY_DIR", str(tmp_path / "events"))
    journal_dir = sqlite_store._process_event_journal_dir("pipeline", "removed-during-read")
    journal_dir.mkdir(parents=True, exist_ok=True)
    journal_path = journal_dir / "event.json"
    journal_path.write_text("{}", encoding="utf-8")
    conflict_dir = journal_dir / "_conflicts"
    conflict_dir.mkdir()
    conflict_path = conflict_dir / "conflict.json"
    conflict_path.write_text("{}", encoding="utf-8")
    original_read_text = Path.read_text

    def remove_before_read(path: Path, *args: object, **kwargs: object) -> str:
        if path in {journal_path, conflict_path}:
            path.unlink()
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", remove_before_read)
    events, conflicts = sqlite_store._read_process_event_journal("pipeline", "removed-during-read")

    assert events == []
    assert conflicts == []


def test_process_event_journal_diagnostic_tolerates_removal_before_stat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("FITCV_CP_LOCAL_EVENT_HISTORY_DIR", str(tmp_path / "events"))
    journal_dir = sqlite_store._process_event_journal_dir("pipeline", "removed-before-stat")
    journal_dir.mkdir(parents=True, exist_ok=True)
    journal_path = journal_dir / "malformed.json"
    journal_path.write_text("not-json", encoding="utf-8")
    original_stat = Path.stat

    def remove_before_stat(path: Path, *args: object, **kwargs: object) -> os.stat_result:
        if path == journal_path:
            path.unlink()
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", remove_before_stat)
    events, conflicts = sqlite_store._read_process_event_journal("pipeline", "removed-before-stat")

    assert events == []
    assert conflicts == []


def test_terminal_run_settlement_retries_pending_process_event_journal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fitcv_cp.models import build_process_event

    monkeypatch.setenv("FITCV_CP_LOCAL_EVENT_HISTORY_DIR", str(tmp_path / "events"))
    run_id = "run-settlement-recovery"
    _create_normalized_run_with_jobs(run_id, [{"title": "Settlement"}])
    event = build_process_event(
        process_type="pipeline", process_id=run_id, operation="finish",
        state="failed", level="error", message="terminal", event_id="terminal-journal-event",
    )
    original_insert = sqlite_store._insert_process_event
    monkeypatch.setattr(
        sqlite_store,
        "_insert_process_event",
        lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error")),
    )
    sqlite_store.append_process_event(event)
    monkeypatch.setattr(sqlite_store, "_insert_process_event", original_insert)

    sqlite_store.update_run_status(
        run_id,
        RunStatus.FAILED,
        finished_at=datetime.datetime.now(datetime.timezone.utc),
    )

    assert list(sqlite_store._process_event_journal_dir("pipeline", run_id).glob("*.json")) == []
    assert [event.event_id for event in sqlite_store.get_process_events("pipeline", run_id)["events"]] == [
        "terminal-journal-event"
    ]


def test_lifecycle_commit_remains_persisted_when_post_commit_journal_recovery_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = "run-terminal-journal-recovery-failure"
    _create_normalized_run_with_jobs(run_id, [{"title": "Settlement"}])

    def fail_recovery(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sqlite_store, "recover_process_event_journal", fail_recovery)

    result = sqlite_store.commit_run_lifecycle_transition(
        run_id,
        status=RunStatus.SUCCEEDED,
        finished_at=datetime.datetime.now(datetime.timezone.utc),
    )

    assert result["persistence_status"] == "persisted"
    assert sqlite_store.get_run(run_id).status == RunStatus.SUCCEEDED


def test_failure_intent_finalization_remains_persisted_when_journal_recovery_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = "run-failure-intent-journal-recovery-failure"
    _create_normalized_run_with_jobs(run_id, [{"title": "Settlement"}])
    claim = sqlite_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="attempt-failure-intent-journal",
        owner_token="owner-failure-intent-journal",
        worker_id="worker",
        worker_pid=1,
        lease_seconds=60,
    )
    assert claim["claimed"] is True

    def fail_recovery(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sqlite_store, "recover_process_event_journal", fail_recovery)

    result = sqlite_store.finalize_run_attempt_failure(
        run_id,
        attempt_id="attempt-failure-intent-journal",
        owner_token="owner-failure-intent-journal",
        finished_at=datetime.datetime.now(datetime.timezone.utc),
        error_message="provider timeout",
    )

    assert result["persistence_status"] == "persisted"
    assert sqlite_store.get_run(run_id).status == RunStatus.FAILED


def test_retryable_failure_intent_finalization_keeps_run_actionable() -> None:
    run_id = "run-retryable-failure-intent"
    _create_normalized_run_with_jobs(run_id, [{"title": "Retry"}])
    claim = sqlite_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="attempt-retryable-failure-intent",
        owner_token="owner-retryable-failure-intent",
        worker_id="worker",
        worker_pid=1,
        lease_seconds=60,
    )
    assert claim["claimed"] is True
    sqlite_store.update_run_status(run_id, RunStatus.RUNNING)

    result = sqlite_store.finalize_run_attempt_failure(
        run_id,
        attempt_id="attempt-retryable-failure-intent",
        owner_token="owner-retryable-failure-intent",
        finished_at=datetime.datetime.now(datetime.timezone.utc),
        error_message="provider timeout",
        terminal_run=False,
    )

    assert result["persistence_status"] == "persisted"
    assert sqlite_store.get_run(run_id).status == RunStatus.RUNNING
    attempt = sqlite_store.list_run_attempts(run_id)[0]
    assert attempt["status"] == "failed"


def test_run_job_pages_return_unfiltered_full_population_cv_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = "run-cv-outcome-totals"
    job_ids = _create_normalized_run_with_jobs(
        run_id, [{"title": f"Job {index}"} for index in range(12)]
    )
    cv_versions = (
        (0, "accepted", "generated"),
        (1, "pdf-failed", "pdf_failed"),
        (2, "review-required", "review_required"),
    )
    for index, version_id, generation_status in cv_versions:
        sqlite_store.insert_cv_version_row({
            "version_id": version_id,
            "run_job_id": job_ids[index],
            "generation_status": generation_status,
            "cv_markdown": f"# {version_id}\n",
        })
    result_rows = (
        (0, "cv-generation", "generated"),
        (1, "cv-generation", "generated"),
        (2, "cv-generation", "review_required"),
        (3, "cv-generation", "failed"),
        (4, "cv-analysis", "passed"),
        (5, "cv-generation", "skipped"),
        (6, "cv-generation", "pending"),
        (7, "shortlisting", "skipped"),
        (8, "ranking", "skipped"),
        (9, "screening", "rejected"),
        (9, "cv-generation", "pending"),
        (10, "ranking", "blocked"),
        (10, "cv-generation", "pending"),
        (11, "enrichment", "failed"),
        (11, "cv-generation", "pending"),
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.executemany(
            "INSERT INTO run_job_stage_results(run_job_id, stage_id, status, evidence_json) "
            "VALUES (?, ?, ?, '{}')",
            [(job_ids[index], stage_id, status) for index, stage_id, status in result_rows],
        )
        sqlite_store._refresh_run_job_result_aggregates_in_conn(
            conn, run_id, run_job_ids=job_ids
        )
        conn.commit()

    expected = {
        "total": 12,
        "passed": 4,
        "rejected": 1,
        "skipped": 6,
        "accepted": 1,
        "review_required": 1,
        "not_validated": 0,
        "pdf_failed": 1,
        "failed": 1,
        "analysis_only": 1,
        "running": 1,
    }
    with sqlite_store._sqlite_connection(
        Path(sqlite_store._local_sqlite_path()), read_only=True
    ) as conn:
        conn.row_factory = sqlite3.Row
        jobs = conn.execute(
            "SELECT * FROM run_jobs WHERE run_id=? ORDER BY source_index", (run_id,)
        ).fetchall()
        rows = conn.execute(
            "SELECT r.* FROM run_job_stage_results r JOIN run_jobs j USING (run_job_id) "
            "WHERE j.run_id=?",
            (run_id,),
        ).fetchall()
        results_by_job = {
            job_id: {str(row["stage_id"]): row for row in rows if str(row["run_job_id"]) == job_id}
            for job_id in job_ids
        }
        legacy_cv_outcomes = sqlite_store._cv_outcome_totals(
            conn, run_id, jobs, results_by_job, set(job_ids[:3])
        )
        sql_cv_outcomes = sqlite_store._cv_outcome_totals_sql(conn, run_id)
    assert legacy_cv_outcomes == sql_cv_outcomes
    assert legacy_cv_outcomes == expected
    monkeypatch.setattr(
        sqlite_store,
        "_cv_outcome_totals_sql",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("maintained CV outcome aggregate should serve valid reads")
        ),
    )
    unfiltered = sqlite_store.query_run_jobs(run_id, page_size=10)
    filtered = sqlite_store.query_run_jobs(
        run_id, page_size=10, search="no matching job", stage="ranking", result_bucket="rejected"
    )

    assert unfiltered["cv_outcomes"] == expected
    assert filtered["items"] == []
    assert filtered["cv_outcomes"] == expected
    from fastapi.testclient import TestClient
    from fitcv_cp.app import create_app

    response = TestClient(create_app(redis_url="redis://localhost:6379/0")).get(
        f"/runs/{run_id}/jobs?page=1&page_size=10&sort=title_asc"
    )
    assert response.status_code == 200
    assert response.json()["meta"]["cv_outcomes"] == expected


@pytest.mark.parametrize(
    ("stage_id", "outcome", "reason_code"),
    [
        ("enrich", "failed", "enrichment_failed"),
        ("rule_filter", "rejected", "screening_rejected"),
    ],
)
def test_sparse_upstream_failure_invalidates_cached_cv_outcome(
    stage_id: str,
    outcome: str,
    reason_code: str,
) -> None:
    run_id = "run-screening-cv-outcome-invalidation"
    run_job_ids = _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "Rejected before ranking", "job_url": "https://example.com/rejected"},
            {"title": "Still awaiting ranking", "job_url": "https://example.com/pending"},
        ],
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.executemany(
            "INSERT INTO run_job_stage_results(run_job_id, stage_id, status, evidence_json) "
            "VALUES (?, 'cv-generation', 'pending', '{}')",
            [(run_job_id,) for run_job_id in run_job_ids],
        )
        sqlite_store._refresh_run_job_result_aggregates_in_conn(conn, run_id)
        conn.commit()
    sqlite_store.persist_pipeline_snapshot(
        run_id,
        {"total_jobs": 2, "export_results": []},
        run_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 12, 14, tzinfo=datetime.timezone.utc),
    )

    initial = sqlite_store.query_run_jobs(run_id, page_size=10)["cv_outcomes"]
    assert initial["running"] == 2

    sqlite_store.persist_pipeline_snapshot(
        run_id,
        {
            "total_jobs": 1,
            "export_results": [{
                "job_url": "https://example.com/rejected",
                "job_outcome": {
                    "job_key": "input:0",
                    "stage": stage_id,
                    "outcome": outcome,
                    "reason_code": reason_code,
                },
            }],
        },
        run_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 12, 14, tzinfo=datetime.timezone.utc),
        stage_delta=True,
    )

    outcomes = sqlite_store.query_run_jobs(run_id, page_size=10)["cv_outcomes"]
    assert outcomes["skipped"] == 1
    assert outcomes["running"] == 1


def test_paged_job_listing_uses_cv_hints_without_draft_inventory_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = "run-cv-list-hints"
    run_job_id = _create_normalized_run_with_jobs(run_id, [{"title": "Accepted CV"}])[0]
    sqlite_store.insert_cv_version_row({
        "version_id": "listed-cv",
        "run_job_id": run_job_id,
        "generation_status": "generated",
        "cv_markdown": "# Listed CV\n",
    })
    monkeypatch.setattr(
        sqlite_store,
        "read_cv_workflow_draft_artifacts",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("paged rows must not inspect drafts")),
    )

    job = sqlite_store.query_run_jobs(run_id)["items"][0]

    assert job["current_cv_version_id"] == "listed-cv"
    assert job["capabilities"]["download_md"] is True
    assert job["capabilities"]["download_zip"] is True


def test_process_event_contract_freezes_sanitizer_and_fingerprint() -> None:
    from fitcv_cp.models import build_process_event

    left = build_process_event(
        process_type="pipeline",
        process_id="run-1",
        operation="enrich",
        state="started",
        level="info",
        message="x" * 600,
        payload={"z": 1, "password_value": "secret", "a": [1] * 25},
        event_id="event-stable",
    )
    right = build_process_event(
        process_type="pipeline",
        process_id="run-1",
        operation="enrich",
        state="started",
        level="info",
        message="x" * 600,
        payload={"a": [1] * 25, "password_value": "different", "z": 1},
        event_id="event-stable",
        recorded_at=left.recorded_at,
    )

    assert left.payload_json == right.payload_json
    assert left.event_fingerprint == right.event_fingerprint
    assert len(left.message) == 514
    assert json.loads(left.payload_json or "{}") ["password_value"] == "[REDACTED]"


def _create_normalized_run_with_jobs(run_id: str, jobs: list[dict[str, object]]) -> list[str]:
    _initialize_test_schema_if_needed()
    run = _make_run(run_id)
    result = sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": json.dumps(jobs),
            "jobs_manifest_json": "{}",
            "candidate_profile_id": "candidate-product-data",
            "candidate_profile_revision": 1,
            "candidate_profile_name": "Product Data Specialist",
            "candidate_profile_json": "{}",
            "settings_revision": "settings-1",
            "settings_snapshot_json": "{}",
        },
        jobs=jobs,
    )
    return list(result["run_job_ids"])


def test_list_run_job_ids_for_run_preserves_source_order() -> None:
    run_id = "run-job-id-order"
    expected = _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "Second", "job_url": "https://example.com/2"},
            {"title": "First", "job_url": "https://example.com/1"},
        ],
    )

    assert sqlite_store.list_run_job_ids_for_run(run_id) == expected


def test_query_run_jobs_recovers_required_skills_from_source_snapshot() -> None:
    run_job_id = _create_normalized_run_with_jobs(
        "run-required-skills-fallback",
        [{"title": "Data Engineer", "required_skills": ["Python", "SQL"]}],
    )[0]
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute("UPDATE run_jobs SET skills_json = '[]' WHERE run_job_id = ?", (run_job_id,))
        conn.commit()

    result = sqlite_store.query_run_jobs("run-required-skills-fallback", page_size=10)

    assert result["items"][0]["skills"] == ["Python", "SQL"]


def test_run_job_skill_projection_respects_source_classification_and_legacy_rows() -> None:
    project = sqlite_store._project_run_job_skills
    assert project(["Python"], {"skills": ["Python"]}, {}) == {
        "skills": [], "skills_display": ["Python"], "skills_display_source": "unclassified",
    }
    assert project(["stale"], {"required_skills": [], "skills": ["stale"]}, {}) == {
        "skills": [], "skills_display": [], "skills_display_source": None,
    }
    assert project(["stale"], {"skills": ["stale"], "skills_display": ["Rust"], "skills_display_source": "preferred_skills"}, {}) == {
        "skills": [], "skills_display": ["Rust"], "skills_display_source": "preferred_skills",
    }
    assert project(["AWS"], {"required_skills_display": ["AWS"], "required_skills_display_source": "tech_stack"}, {}) == {
        "skills": [], "skills_display": ["AWS"], "skills_display_source": "tech_stack",
    }
    assert project(["AWS"], {"skills": ["AWS"]}, {"required_skills": [], "tech_stack": ["Azure"]}) == {
        "skills": [], "skills_display": ["Azure"], "skills_display_source": "tech_stack",
    }


def test_unclassified_legacy_run_jobs_are_searchable_without_being_required() -> None:
    run_id = "run-unclassified-skills"
    job_ids = _create_normalized_run_with_jobs(run_id, [
        {"title": "Legacy role", "skills": ["Python"]},
        {"title": "Classified role", "skills": ["SQL"], "skills_display_source": "required_skills"},
    ])
    rows = {item["run_job_id"]: item for item in sqlite_store.query_run_jobs(run_id, page_size=10)["items"]}
    assert rows[job_ids[0]]["skills"] == []
    assert rows[job_ids[0]]["skills_display"] == ["Python"]
    assert rows[job_ids[0]]["skills_display_source"] == "unclassified"
    assert rows[job_ids[1]]["skills"] == ["SQL"]
    assert rows[job_ids[1]]["skills_display_source"] == "required_skills"
    sqlite_store.set_bookmark(job_ids[0])
    bookmark = sqlite_store.query_bookmarks(page_size=10)["items"][0]
    assert bookmark["skills"] == [] and bookmark["skills_display_source"] == "unclassified"
    assert [x["run_job_id"] for x in sqlite_store.query_run_jobs(run_id, search="python")["items"]] == [job_ids[0]]
    assert sqlite_store.resolve_job_selection(job_ids, scope="run_jobs", run_id=run_id, search="python")["matched_run_job_ids"] == [job_ids[0]]


def test_run_jobs_display_optional_evidence_without_promoting_requirements() -> None:
    from fitcv.enrich import load_run_structured_jobs

    run_id = "run-optional-skills"
    urls = [f"https://example.test/skill-display/{i}" for i in range(4)]
    job_ids = _create_normalized_run_with_jobs(run_id, [
        {"title": f"Job {i}", "job_url": url, "company_name": "Company Source", **({"skills": ["stale generic skill"]} if i == 0 else {})}
        for i, url in enumerate(urls)
    ])
    load_run_structured_jobs([
        {"job_url": urls[0], "company_name": "Canonical Company", "required_skills": [], "tech_stack": ["AWS", "Azure"], "preferred_skills": ["Python"]},
        {"job_url": urls[1], "required_skills": ["SQL"], "tech_stack": ["AWS"]},
        {"job_url": urls[2], "preferred_skills": ["Rust"]},
        {"job_url": urls[3], "keywords": ["General"], "required_skills": []},
    ], run_id, {})
    sqlite_store.set_bookmark(job_ids[0])
    rows = {item["run_job_id"]: item for item in sqlite_store.query_run_jobs(run_id, page_size=10)["items"]}
    assert rows[job_ids[0]]["skills"] == []
    assert rows[job_ids[0]]["skills_display"] == ["AWS", "Azure"]
    assert rows[job_ids[0]]["skills_display_source"] == "tech_stack"
    assert rows[job_ids[0]]["company"] == "Canonical Company"
    assert rows[job_ids[1]]["skills_display_source"] == "required_skills"
    assert rows[job_ids[1]]["skills_display"] == ["SQL"]
    assert rows[job_ids[2]]["skills_display_source"] == "preferred_skills"
    assert rows[job_ids[3]]["skills_display"] == []
    bookmark = sqlite_store.query_bookmarks(page_size=10)["items"][0]
    assert bookmark["skills"] == [] and bookmark["skills_display"] == ["AWS", "Azure"]
    assert bookmark["company"] == "Canonical Company"
    assert sqlite_store.query_bookmarks(search="Canonical Company", page_size=10)["total"] == 1
    for query in ("azure", "canonical company"):
        assert [x["run_job_id"] for x in sqlite_store.query_run_jobs(run_id, search=query)["items"]] == [job_ids[0]]
        assert sqlite_store.resolve_job_selection(job_ids, scope="run_jobs", run_id=run_id, search=query)["matched_run_job_ids"] == [job_ids[0]]
    assert sqlite_store.query_run_jobs(run_id, search="stale generic skill")["items"] == []
    assert sqlite_store.resolve_job_selection(job_ids, scope="run_jobs", run_id=run_id, search="stale generic skill")["matched_run_job_ids"] == []
    # A historical search index lacks the new display fields; use read-only
    # fallback until that run's projection is refreshed by its normal lifecycle.
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute("UPDATE run_jobs SET query_projection_version=1, search_text_normalized=title WHERE run_id=?", (run_id,))
        conn.commit()
    assert [x["run_job_id"] for x in sqlite_store.query_run_jobs(run_id, search="azure")["items"]] == [job_ids[0]]
    assert sqlite_store.query_run_jobs(run_id, search="stale generic skill")["items"] == []
    assert sqlite_store.resolve_job_selection(job_ids, scope="run_jobs", run_id=run_id, search="stale generic skill")["matched_run_job_ids"] == []


def test_query_run_jobs_hydrates_only_requested_page_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = "run-page-first-hydration"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": f"Job {index:02d}", "job_url": f"https://example.com/{index}"} for index in range(25)],
    )
    hydrated_ids: list[str] = []
    original_hydrate = sqlite_store._hydrate_run_job_ids

    def capture_hydration(*args: object, **kwargs: object) -> list[dict[str, object]]:
        hydrated_ids.extend(str(value) for value in args[2])
        return original_hydrate(*args, **kwargs)

    monkeypatch.setattr(sqlite_store, "_hydrate_run_job_ids", capture_hydration)
    result = sqlite_store.query_run_jobs(run_id, page=2, page_size=10)

    assert result["total"] == 25
    assert len(result["items"]) == 10
    assert hydrated_ids == [item["run_job_id"] for item in result["items"]]


def test_job_collections_project_canonical_enrichment_fields() -> None:
    from fitcv.enrich import load_run_structured_jobs

    run_id = "run-canonical-job-fields"
    job_url = "https://jobs.example.test/canonical"
    run_job_id = _create_normalized_run_with_jobs(
        run_id,
        [{"title": "Canonical Job", "company": "Acme", "job_url": job_url}],
    )[0]
    load_run_structured_jobs(
        [{
            "job_url": job_url,
            "location": "Berlin, Germany",
            "location_type": "hybrid",
            "language_requirements": [{"language": "English", "expected_level": "b2"}],
            "seniority": "senior",
            "job_family": "analytics",
            "domain": "fintech",
            "required_skills": ["SQL", "Python"],
            "required_skills_canonical": ["sql", "python"],
        }],
        run_id,
        {},
    )
    sqlite_store.set_bookmark(run_job_id)

    expected = {
        "location": "Berlin, Germany",
        "work_mode": "hybrid",
        "language": "English",
        "seniority": "senior",
        "domain": "fintech",
        "skills": ["sql", "python"],
    }
    run_item = sqlite_store.query_run_jobs(run_id, page_size=10)["items"][0]
    bookmark_item = sqlite_store.query_bookmarks(page_size=10)["items"][0]
    assert run_item["run_job_id"] == run_job_id
    assert {key: run_item[key] for key in expected} == expected
    assert {key: bookmark_item[key] for key in expected} == expected


def test_job_collections_do_not_expose_historical_rating_feedback() -> None:
    run_id = "run-retired-rating-projection"
    run_job_ids = _create_normalized_run_with_jobs(
        run_id, [{"title": "Saved", "job_url": "https://example.com/saved"}]
    )
    sqlite_store.update_run_results_export(
        run_id,
        json.dumps(
            {
                "schema_version": "results_job_ledger_v4",
                "decision_feedback_source": {
                    "schema_version": "decision_feedback_source_v1",
                    "alternatives": [{"alternative_id": "legacy-fp"}],
                },
            }
        ),
    )
    sqlite_store.set_bookmark(run_job_ids[0])

    run_item = sqlite_store.query_run_jobs(run_id, page_size=20)["items"][0]
    bookmark_item = sqlite_store.query_bookmarks(page_size=20)["items"][0]

    assert run_item["bookmarked"] is True
    assert bookmark_item["title"] == "Saved"
    assert "rating" not in run_item
    assert "rating_contract_revision" not in run_item
    assert "rate" not in run_item["capabilities"]
    assert "rating" not in bookmark_item
    assert "rating_contract_revision" not in bookmark_item
    assert "rate" not in bookmark_item["capabilities"]


def test_cancel_normalized_run_terminalizes_open_stages_and_is_idempotent() -> None:
    _create_normalized_run_with_jobs(
        "run-awaiting-cancel-stages", [{"title": "Analyst", "job_url": "https://example.com/1"}]
    )
    sqlite_store.update_run_status("run-awaiting-cancel-stages", RunStatus.AWAITING_CONTINUE)

    assert sqlite_store.request_run_cancel(
        "run-awaiting-cancel-stages", "admin", RunStatus.CANCELLED.value
    ) is True
    cancelled = sqlite_store.get_run("run-awaiting-cancel-stages")
    assert cancelled is not None
    finished_at = cancelled.finished_at
    assert cancelled.status is RunStatus.CANCELLED
    assert finished_at is not None
    assert all(row["status"] == "cancelled" for row in sqlite_store.list_run_stages("run-awaiting-cancel-stages"))

    assert sqlite_store.request_run_cancel(
        "run-awaiting-cancel-stages", "admin", RunStatus.CANCELLED.value
    ) is True
    replayed = sqlite_store.get_run("run-awaiting-cancel-stages")
    assert replayed is not None
    assert replayed.finished_at == finished_at


def test_fresh_cancel_reconciles_counts_display_and_replay() -> None:
    run_id = "run-fresh-cancel-reconcile"
    _create_normalized_run_with_jobs(
        run_id, [{"title": "Analyst", "job_url": "https://example.com/1"}]
    )

    assert sqlite_store.request_run_cancel(
        run_id, "admin", RunStatus.CANCELLING.value
    ) is True

    detail = sqlite_store.get_run_detail(run_id)
    assert detail is not None
    assert detail["backend_status"] == RunStatus.CANCELLED.value
    assert detail["display_status"] == "Cancelled"
    assert detail["counts"] == {
        "total": 1,
        "passed": 0,
        "rejected": 0,
        "skipped": 1,
        "cvs_generated": 0,
    }
    assert detail["integrity_warnings"] == []
    assert detail["capabilities"]["cancel"] is False
    assert sqlite_store.query_run_jobs(run_id)["skipped"] == 1

    assert sqlite_store.request_run_cancel(
        run_id, "admin", RunStatus.CANCELLED.value
    ) is True
    replayed = sqlite_store.get_run_detail(run_id)
    assert replayed is not None
    assert replayed["counts"] == detail["counts"]
    assert replayed["integrity_warnings"] == []


def test_active_run_without_stage_results_does_not_count_unprocessed_jobs_as_rejected() -> None:
    run_id = "run-active-before-stage-results"
    _create_normalized_run_with_jobs(
        run_id, [{"title": "Analyst", "job_url": "https://example.com/active"}]
    )
    sqlite_store.update_run_status(run_id, RunStatus.RUNNING)

    detail = sqlite_store.get_run_detail(run_id)

    assert detail is not None
    assert detail["counts"] == {
        "total": 1,
        "passed": 0,
        "rejected": 0,
        "skipped": 0,
        "cvs_generated": 0,
    }
    listing = sqlite_store.query_runs(page=1, page_size=20)
    listed = next(item for item in listing["items"] if item["run_id"] == run_id)
    assert listed["counts"] == detail["counts"]


def test_active_run_does_not_count_skipped_placeholders_as_completed_stages() -> None:
    run_id = "run-active-skipped-stage-placeholders"
    _create_normalized_run_with_jobs(
        run_id, [{"title": "Analyst", "job_url": "https://example.com/active-stage"}]
    )
    sqlite_store.update_run_status(run_id, RunStatus.RUNNING)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            "UPDATE run_stage_executions SET status='skipped' WHERE run_id=?", (run_id,)
        )
        conn.commit()

    detail = sqlite_store.get_run_detail(run_id)

    assert detail is not None
    assert detail["progress"] == {"completed": 0, "total": 5}
    listing = sqlite_store.query_runs(page=1, page_size=20)
    listed = next(item for item in listing["items"] if item["run_id"] == run_id)
    assert listed["progress"] == detail["progress"]


def test_cancel_before_snapshot_uses_stage_count_progress_units() -> None:
    run_id = "run-cancel-progress-units"
    _create_normalized_run_with_jobs(
        run_id, [{"title": "Analyst", "job_url": "https://example.com/1"}]
    )

    assert sqlite_store.request_run_cancel(
        run_id, "admin", RunStatus.CANCELLING.value
    ) is True

    run = sqlite_store.get_run(run_id)
    detail = sqlite_store.get_run_detail(run_id)
    assert run is not None
    assert detail is not None
    assert run.progress_total == 5
    assert detail["progress"] == {"completed": 5, "total": 5}


def test_query_runs_preserves_stored_progress_without_stage_rows() -> None:
    run = _make_run("run-progress-without-stage-rows")
    run.status = RunStatus.SUCCEEDED
    run.total_jobs = 10
    run.passed_filter = 7
    run.rejected_jobs = 3
    run.progress_completed = 6
    run.progress_total = 6
    _insert_run(run)

    detail = sqlite_store.get_run_detail(run.run_id)
    listing = sqlite_store.query_runs(page=1, page_size=10)
    listed = next(item for item in listing["items"] if item["run_id"] == run.run_id)

    assert detail is not None
    assert detail["progress"] == {"completed": 6, "total": 6}
    assert listed["progress"] == detail["progress"]


def test_worker_cancel_snapshot_reconciles_terminal_counts() -> None:
    run_id = "run-worker-cancel-reconcile"
    _create_normalized_run_with_jobs(
        run_id, [{"title": "Analyst", "job_url": "https://example.com/2"}]
    )
    started_at = datetime.datetime(2026, 9, 2, 12, tzinfo=datetime.timezone.utc)
    sqlite_store.update_run_status(run_id, RunStatus.RUNNING, started_at=started_at)
    assert sqlite_store.request_run_cancel(
        run_id, "admin", RunStatus.CANCELLING.value
    ) is True

    sqlite_store.persist_pipeline_snapshot(
        run_id,
        {},
        run_status=RunStatus.CANCELLED,
        snapshot_at=started_at + datetime.timedelta(minutes=1),
    )

    detail = sqlite_store.get_run_detail(run_id)
    assert detail is not None
    assert detail["backend_status"] == RunStatus.CANCELLED.value
    assert detail["counts"]["skipped"] == 1
    assert detail["integrity_warnings"] == []


def test_timeout_terminalization_reconciles_partial_counts() -> None:
    run_id = "run-timeout-reconcile"
    _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "Analyst", "job_url": "https://example.com/1"},
            {"title": "Engineer", "job_url": "https://example.com/2"},
        ],
    )
    sqlite_store.persist_pipeline_snapshot(
        run_id,
        {
            "total_jobs": 2,
            "completed_stages": ["normalize"],
            "export_results": [
                {
                    "job_url": "https://example.com/1",
                    "job_outcome": {
                        "job_key": "input:0",
                        "stage": "rule_filter",
                        "outcome": "accepted",
                    },
                }
            ],
        },
        run_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime.now(datetime.timezone.utc),
    )

    sqlite_store.update_run_status(
        run_id,
        RunStatus.FAILED,
        finished_at=datetime.datetime.now(datetime.timezone.utc),
        error_message="Run exceeded the maximum runtime.",
        error_stage="run_lifecycle_timeout",
    )

    detail = sqlite_store.get_run_detail(run_id)

    assert detail is not None
    assert detail["counts"] == {
        "total": 2,
        "passed": 1,
        "rejected": 1,
        "skipped": 0,
        "cvs_generated": 0,
    }
    assert detail["integrity_warnings"] == []


def test_query_run_jobs_stage_all_conserves_duplicate_pending_occurrences() -> None:
    _create_normalized_run_with_jobs(
        "run-job-occurrences",
        [
            {"title": "Analyst", "company": "Example", "job_url": "https://example.com/1"},
            {"title": "Analyst", "company": "Example", "job_url": "https://example.com/1"},
        ],
    )

    result = sqlite_store.query_run_jobs(
        "run-job-occurrences", page=1, page_size=50, stage="all", result_bucket="all"
    )

    assert result["total"] == 2
    assert sorted(row["source_index"] for row in result["items"]) == [0, 1]
    assert len({row["run_job_id"] for row in result["items"]}) == 2


def test_settings_used_snapshot_is_visible_from_normalized_run_store() -> None:
    run = _make_run("run-settings-used")
    _insert_run(run)

    sqlite_store.update_run_settings_used(
        run.run_id,
        json.dumps({"run_id": run.run_id, "schema_version": "settings_used_v2"}),
    )

    stored = sqlite_store.get_run(run.run_id)

    assert stored is not None
    assert json.loads(str(stored.settings_used_json))["schema_version"] == "settings_used_v2"


def test_run_summary_conserves_passed_rejected_and_skipped_occurrences() -> None:
    run_id = "run-summary-reconciliation"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": f"Job {index}", "job_url": f"https://example.com/{index}"} for index in range(7)],
    )
    export_results = []
    for index in range(7):
        outcome = "accepted" if index < 3 else "rejected" if index < 6 else "skipped"
        stage = "rule_filter" if index < 6 else "normalize"
        export_results.append(
            {
                "job_url": f"https://example.com/{index}",
                "job_outcome": {
                    "job_key": f"input:{index}",
                    "stage": stage,
                    "outcome": outcome,
                    "reason_code": "near_duplicate_job_posting" if outcome == "skipped" else outcome,
                    "evidence_ref": {"artifact": "results.json"},
                },
            }
        )

    sqlite_store.persist_pipeline_snapshot(
        run_id,
        {
            "total_jobs": 7,
            "passed_filter": 3,
            "ranked": 3,
            "cvs_generated": 0,
            "completed_stages": ["normalize", "enrich", "rule_filter", "shortlist", "ranking"],
            "export_results": export_results,
        },
        run_status=RunStatus.SUCCEEDED,
        snapshot_at=datetime.datetime.now(datetime.timezone.utc),
    )
    sqlite_store.update_run_status(
        run_id,
        RunStatus.SUCCEEDED,
        summary={"total_jobs": 7, "passed_filter": 3},
    )

    detail = sqlite_store.get_run_detail(run_id)
    jobs = sqlite_store.query_run_jobs(run_id, page=1, page_size=50, stage="all", result_bucket="all")

    assert detail is not None
    assert detail["counts"] == {
        "total": 7,
        "passed": 3,
        "rejected": 3,
        "skipped": 1,
        "cvs_generated": 0,
    }
    assert detail["integrity_warnings"] == []
    assert jobs["total"] == 7
    assert jobs["total_evaluated"] == 7
    assert jobs["passed"] == 3
    assert jobs["rejected"] == 3
    assert jobs["skipped"] == 1


def test_run_detail_uses_terminal_counts_at_an_awaiting_checkpoint() -> None:
    run_id = "run-awaiting-count-reconciliation"
    run_job_ids = _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "Generated", "job_url": "https://example.com/generated"},
            {"title": "Rejected", "job_url": "https://example.com/rejected"},
            {"title": "Skipped", "job_url": "https://example.com/skipped"},
        ],
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        for run_job_id, stage_id, status in (
            (run_job_ids[0], "cv-generation", "generated"),
            (run_job_ids[1], "cv-generation", "rejected"),
            (run_job_ids[2], "ranking", "skipped"),
        ):
            conn.execute(
                """INSERT INTO run_job_stage_results
                   (run_job_id, stage_id, status, outcome_code, evidence_json)
                   VALUES (?, ?, ?, ?, '{}')""",
                (run_job_id, stage_id, status, status),
            )
            conn.execute(
                "UPDATE run_jobs SET current_stage_id=? WHERE run_job_id=?",
                (stage_id, run_job_id),
            )
        conn.execute(
            """UPDATE pipeline_runs
               SET backend_status='awaiting_continue', total_jobs=3,
                   passed_jobs=3, rejected_jobs=1, cvs_generated=1
               WHERE run_id=?""",
            (run_id,),
        )
        conn.commit()

    detail = sqlite_store.get_run_detail(run_id)

    assert detail is not None
    assert detail["counts"] == {
        "total": 3,
        "passed": 1,
        "rejected": 1,
        "skipped": 1,
        "cvs_generated": 1,
    }


def test_awaiting_checkpoint_does_not_count_unobserved_normalized_jobs_as_rejected() -> None:
    run_id = "run-awaiting-unobserved-jobs"
    _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "One", "job_url": "https://example.com/one"},
            {"title": "Two", "job_url": "https://example.com/two"},
            {"title": "Three", "job_url": "https://example.com/three"},
        ],
    )
    sqlite_store.update_run_status(
        run_id,
        RunStatus.AWAITING_CONTINUE,
        summary={"total_jobs": 3, "passed_filter": 0},
    )

    detail = sqlite_store.get_run_detail(run_id)

    assert detail is not None
    assert detail["counts"] == {
        "total": 3,
        "passed": 0,
        "rejected": 0,
        "skipped": 3,
        "cvs_generated": 0,
    }


def test_awaiting_checkpoint_persists_terminal_counts_over_stage_summary() -> None:
    run_id = "run-awaiting-count-persistence"
    run_job_ids = _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "Passed", "job_url": "https://example.com/passed"},
            {"title": "Rejected", "job_url": "https://example.com/rejected"},
        ],
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        for run_job_id, status in zip(run_job_ids, ("passed", "rejected")):
            conn.execute(
                """INSERT INTO run_job_stage_results
                   (run_job_id, stage_id, status, outcome_code, evidence_json)
                   VALUES (?, 'screening', ?, ?, '{}')""",
                (run_job_id, status, status),
            )
            conn.execute(
                "UPDATE run_jobs SET current_stage_id='screening' WHERE run_job_id=?",
                (run_job_id,),
            )
        conn.commit()

    sqlite_store.update_run_status(
        run_id,
        RunStatus.AWAITING_CONTINUE,
        summary={"total_jobs": 2, "passed_filter": 2},
    )

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        row = conn.execute(
            "SELECT total_jobs, passed_jobs, rejected_jobs FROM pipeline_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()

    assert row is not None
    assert tuple(row) == (2, 1, 1)


def test_awaiting_checkpoint_preserves_aggregate_total_without_normalized_jobs() -> None:
    run = _make_run("run-awaiting-aggregate-only")
    run.total_jobs = 10
    run.passed_filter = 7
    run.rejected_jobs = 3
    _insert_run(run)

    sqlite_store.update_run_status(
        run.run_id,
        RunStatus.AWAITING_CONTINUE,
        summary={"total_jobs": 0, "passed_filter": 0},
    )

    detail = sqlite_store.get_run_detail(run.run_id)
    assert detail is not None
    assert detail["counts"] == {
        "total": 10,
        "passed": 7,
        "rejected": 3,
        "skipped": 0,
        "cvs_generated": 0,
    }


def test_new_run_progress_ignores_retired_cv_analysis_stage_block() -> None:
    run_id = "run-snapshot-progress-reconciliation"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": "Analyst", "job_url": "https://example.com/analyst"}],
    )
    sqlite_store.persist_pipeline_snapshot(
        run_id,
        {
            "total_jobs": 1,
            "completed_stages": [],
            "stage_transition_artifacts": {
                "stages": {
                    stage_id: {"status": "completed"}
                    for stage_id in (
                        "enrichment",
                        "screening",
                        "shortlisting",
                        "ranking",
                        "cv-generation",
                    )
                }
            },
        },
        run_status=RunStatus.AWAITING_CONTINUE,
        snapshot_at=datetime.datetime.now(datetime.timezone.utc),
    )

    detail = sqlite_store.get_run_detail(run_id)

    assert detail is not None
    assert detail["progress"] == {"completed": 5, "total": 5}


def test_run_detail_reconciles_stale_progress_from_stage_execution_states() -> None:
    run_id = "run-stale-progress-reconciliation"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": "Analyst", "job_url": "https://example.com/analyst"}],
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            """UPDATE pipeline_runs
               SET backend_status='awaiting_continue', progress_completed=0, progress_total=5
               WHERE run_id=?""",
            (run_id,),
        )
        conn.execute(
            """UPDATE run_stage_executions
               SET status='succeeded', progress_completed=1, progress_total=1
               WHERE run_id=?""",
            (run_id,),
        )
        conn.commit()

    detail = sqlite_store.get_run_detail(run_id)

    assert detail is not None
    assert detail["progress"] == {"completed": 5, "total": 5}


def test_run_detail_projects_input_capabilities_and_integrity_warning() -> None:
    run_job_ids = _create_normalized_run_with_jobs(
        "run-detail",
        [{"title": "Analyst", "company": "Example", "job_url": "https://example.com/1"}],
    )
    sqlite_store.update_run_status("run-detail", RunStatus.SUCCEEDED)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            "UPDATE pipeline_runs SET passed_jobs=1, rejected_jobs=0 WHERE run_id='run-detail'"
        )
        conn.execute(
            """UPDATE run_stage_executions SET status='succeeded', passed_count=1,
                      progress_completed=1, progress_total=1 WHERE run_id='run-detail' AND stage_id='screening'"""
        )
        conn.execute(
            """INSERT INTO run_job_stage_results
               (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
               VALUES (?, 'screening', 'rejected', 'screened_out', 'missing_skill', '{}')""",
            (run_job_ids[0],),
        )
        conn.commit()

    detail = sqlite_store.get_run_detail("run-detail")

    assert detail is not None
    assert detail["input"]["original_filename"] == "jobs.json"
    assert detail["input"]["candidate_profile_name"] == "Product Data Specialist"
    assert detail["capabilities"]["inspect"] is True
    assert len(detail["stages"]) == 5
    screening = next(stage for stage in detail["stages"] if stage["stage_id"] == "screening")
    assert screening["results_available"] is True
    assert detail["default_results_stage"] == "screening"
    assert detail["integrity_warnings"][0]["code"] == "run_count_mismatch"


def test_large_run_detail_uses_only_summary_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _make_run("run-detail-large-artifacts")
    run.jobs_input_json = json.dumps([{"title": "Analyst", "job_url": "https://example.com/1"}])
    run.jobs_input_source = "upload"
    run.jobs_input_manifest_json = json.dumps({"source_filenames": ["jobs.json"]})
    run.effective_settings_json = json.dumps({"private": "x" * 1000})
    run.checkpoint_payload_json = json.dumps({"large": "x" * 2_000_000})
    _insert_run(run)

    original = sqlite_store.get_run(run.run_id)
    assert original is not None
    assert original.checkpoint_payload_json == run.checkpoint_payload_json

    def no_full_decode(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("polling must not deserialize the compatibility payload")

    monkeypatch.setattr(sqlite_store, "_pipeline_run_from_json", no_full_decode)
    detail = sqlite_store.get_run_detail(run.run_id)
    assert detail is not None
    assert detail["input"]["jobs_path"] == run.jobs_path
    assert detail["input"]["jobs_input_source"] == "upload"
    assert detail["debug_bundle"]["status"] == "available"
    connection = sqlite_store._sqlite_connection

    @contextlib.contextmanager
    def no_compatibility_reads(*args: Any, **kwargs: Any) -> Any:
        with connection(*args, **kwargs) as conn:
            def authorize(action: int, table: str, column: str, *_unused: Any) -> int:
                if action == sqlite3.SQLITE_READ and table == "pipeline_runs" and column == "compatibility_json":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(authorize)
            try:
                yield conn
            finally:
                conn.set_authorizer(None)

    monkeypatch.setattr(sqlite_store, "_sqlite_connection", no_compatibility_reads)
    assert sqlite_store.get_run_stages(run.run_id) == detail["stages"]
    assert sqlite_store.get_run_stages("missing") is None


@pytest.mark.parametrize("force_legacy", [False, True])
def test_job_pages_do_not_decode_unrelated_run_artifacts(monkeypatch: pytest.MonkeyPatch, force_legacy: bool) -> None:
    run = _make_run("run-job-page-large-artifacts")
    run.jobs_input_json = json.dumps([{"title": "Engineer", "job_url": "https://example.com/1"}])
    run.jobs_input_manifest_json = json.dumps({"source_filenames": ["jobs.json"]})
    run.checkpoint_payload_json = json.dumps({"large": "x" * 2_000_000})
    run.effective_settings_json = json.dumps({"pipeline": {"final_top_n": 7}})
    _insert_run(run)
    before = sqlite_store.query_run_jobs(run.run_id)
    assert before["total"] == 1
    decode = sqlite_store._decode_json_or_none

    def no_full_decode(raw: Any) -> Any:
        if isinstance(raw, str):
            assert '"checkpoint_payload_json"' not in raw
        return decode(raw)

    monkeypatch.setattr(sqlite_store, "_decode_json_or_none", no_full_decode)
    if force_legacy:
        monkeypatch.setattr(sqlite_store, "_run_jobs_projections_ready", lambda *_args, **_kwargs: False)
    after = sqlite_store.query_run_jobs(run.run_id)
    assert after["total"] == 1
    assert after["items"][0]["title"] == "Engineer"
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path()), read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        projection = sqlite_store._read_job_projection_compatibility(conn, run.run_id)
    assert projection is not None
    assert "checkpoint_payload_json" not in projection
    assert sqlite_store._resolve_configured_final_top_n(projection) == 7


@pytest.mark.parametrize("legacy_field", ["results_export_json", "effective_settings_json", "cv_generation_debug_json", "stage_artifacts_json", "settings_used_json"])
def test_run_detail_debug_availability_legacy_fallback(legacy_field: str) -> None:
    run = _make_run("run-detail-legacy-debug")
    _insert_run(run)
    path = Path(sqlite_store._local_sqlite_path())
    with sqlite_store._sqlite_connection(path) as conn:
        conn.execute("UPDATE pipeline_runs SET settings_used_json=NULL, compatibility_json=json_set(compatibility_json, ?, ?) WHERE run_id=?", (f"$.{legacy_field}", "\u2003\t", run.run_id))
        conn.commit()
    assert sqlite_store.get_run_detail(run.run_id)["debug_bundle"]["status"] == "not_ready"
    with sqlite_store._sqlite_connection(path) as conn:
        conn.execute("UPDATE pipeline_runs SET compatibility_json=json_set(compatibility_json, ?, ?) WHERE run_id=?", (f"$.{legacy_field}", "{}", run.run_id))
        conn.commit()
    assert sqlite_store.get_run_detail(run.run_id)["debug_bundle"]["status"] == "available"


def test_run_detail_summarizes_inputs_and_preserves_artifact_snapshots() -> None:
    run = _make_run("run-detail-input-summary")
    run.jobs_input_json = json.dumps([{"title": "Analyst", "job_url": "https://example.com/1"}])
    run.jobs_input_manifest_json = json.dumps(
        {
            "source_filenames": ["jobs.json"],
            "media_type": "application/json",
            "byte_length": 123,
            "sha256": "jobs-sha256",
        }
    )
    run.candidate_profile_source = "candidate-profile-1"
    run.candidate_profile_json = json.dumps(
        {"name": "Candidate", "private_snapshot": "x" * 2000}
    )
    run.effective_settings_json = json.dumps({"private_settings": "x" * 2000})
    _insert_run(run)

    detail = sqlite_store.get_run_detail(run.run_id)
    assert detail is not None
    input_summary = detail["input"]
    assert set(input_summary) == {
        "original_filename",
        "media_type",
        "byte_length",
        "sha256",
        "record_count",
        "jobs_manifest_json",
        "candidate_profile_id",
        "candidate_profile_revision_id",
        "candidate_profile_revision",
        "candidate_profile_schema_version",
        "candidate_profile_checksum",
        "candidate_profile_name",
        "candidate_profile",
        "settings_revision",
        "synonym_policy_bundle_revision_id",
        "synonym_policy_bundle_checksum",
        "run_input_contract_version",
        "jobs_path",
        "jobs_input_source",
        "jobs_sha256",
        "created_at",
    }
    assert input_summary["jobs_manifest_json"] == run.jobs_input_manifest_json
    assert input_summary["candidate_profile"]["name"] == "Candidate"
    assert input_summary["candidate_profile_name"] == "Candidate"
    assert not {
        "jobs_snapshot_json",
        "candidate_profile_json",
        "settings_snapshot_json",
        "synonym_policy_bundle_snapshot_json",
    } & set(input_summary)

    stored_run = sqlite_store.get_run(run.run_id)
    assert stored_run is not None
    assert stored_run.jobs_input_json == run.jobs_input_json
    assert stored_run.candidate_profile_json == run.candidate_profile_json
    assert stored_run.effective_settings_json == run.effective_settings_json


def test_nonterminal_run_detail_omits_terminal_count_warning_and_projects_status() -> None:
    run_id = "run-live-count-projection"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": "Analyst", "company": "Example", "job_url": "https://example.com/live"}],
    )
    sqlite_store.update_run_status(run_id, RunStatus.RUNNING)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute("UPDATE pipeline_runs SET passed_jobs=1, rejected_jobs=0 WHERE run_id=?", (run_id,))
        conn.commit()

    detail = sqlite_store.get_run_detail(run_id)

    assert detail is not None
    assert detail["backend_status"] == RunStatus.RUNNING.value
    assert detail["display_status"] == "Running"
    assert detail["status_detail"] is None
    assert detail["integrity_warnings"] == []


def test_job_query_and_export_share_exhaustive_result_predicate() -> None:
    run_job_ids = _create_normalized_run_with_jobs(
        "run-results",
        [
            {"title": "beta", "company": "Z", "job_url": "https://example.com/2"},
            {"title": "Alpha", "company": "A", "job_url": "https://example.com/1"},
            {"title": "Gamma", "company": "G", "job_url": "https://example.com/3"},
            {"title": "Delta", "company": "D", "job_url": "https://example.com/4"},
        ],
    )
    statuses = ["passed", "rejected", "pending", "skipped"]
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        for run_job_id, status in zip(run_job_ids, statuses):
            evidence = {"skip_is_terminal_rejection": status == "skipped"}
            conn.execute(
                """INSERT INTO run_job_stage_results
                   (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
                   VALUES (?, 'screening', ?, ?, ?, ?)""",
                (run_job_id, status, f"outcome-{status}", f"reason-{status}", json.dumps(evidence)),
            )
        conn.commit()

    page = sqlite_store.query_run_jobs(
        "run-results", stage="screening", result_bucket="all", page=1, page_size=10
    )
    rejected = sqlite_store.query_run_jobs(
        "run-results", stage="screening", result_bucket="rejected", page=1, page_size=10
    )
    filtered = sqlite_store.query_run_jobs(
        "run-results", stage="screening", search="Alpha", result_bucket="all", page=1, page_size=10,
    )
    exported = list(
        sqlite_store.iter_run_jobs_for_export(
            "run-results", stage="screening", result_bucket="rejected"
                )
            )

    assert filtered["total"] == 1
    assert (filtered["total_evaluated"], filtered["passed"], filtered["rejected"], filtered["skipped"]) == (
        page["total_evaluated"], page["passed"], page["rejected"], page["skipped"],
    )
    assert [row["title"] for row in page["items"]] == ["Alpha", "beta", "Delta"]
    assert page["total_evaluated"] == 3
    assert page["passed"] == 1 and page["rejected"] == 2
    assert [row["run_job_id"] for row in rejected["items"]] == [
        row["run_job_id"] for row in exported
    ]
    assert all(row["result_bucket"] == "rejected" for row in exported)

def test_binary_idempotent_action_replays_exact_bytes_and_metadata() -> None:
    reserved = sqlite_store.reserve_idempotent_action("backup", "key-1", "request-sha")
    sqlite_store.complete_idempotent_binary_action(
        reserved["action_id"],
        b"PK\x03\x04payload",
        media_type="application/zip",
        filename="fitcv-synonyms.zip",
    )

    replay = sqlite_store.reserve_idempotent_action("backup", "key-1", "request-sha")

    assert replay["binary_response"] == {
        "content": b"PK\x03\x04payload",
        "media_type": "application/zip",
        "filename": "fitcv-synonyms.zip",
        "checksum": hashlib.sha256(b"PK\x03\x04payload").hexdigest(),
    }


def test_list_run_structured_jobs_is_not_truncated_at_fifty() -> None:
    jobs = [{"title": f"Job {index:03d}"} for index in range(55)]
    _create_normalized_run_with_jobs("run-many", jobs)

    assert len(sqlite_store.list_run_structured_jobs("run-many")) == 55

def test_list_run_structured_jobs_projects_canonical_bookmark_state() -> None:
    from fitcv.enrich import load_run_structured_jobs

    run_job_id = _create_normalized_run_with_jobs(
        "run-structured-bookmark", [{"title": "Bookmarked Job"}]
    )[0]
    load_run_structured_jobs(
        [{"run_job_id": run_job_id, "job_url": "https://example.com/job", "location": "Berlin"}],
        "run-structured-bookmark",
        {},
    )
    sqlite_store.set_bookmark(run_job_id)

    rows = sqlite_store.list_run_structured_jobs("run-structured-bookmark")

    assert rows[0]["run_job_id"] == run_job_id
    assert rows[0]["bookmarked"] is True
    assert rows[0]["location"] == "Berlin"


def test_cv_versions_are_immutable_and_download_verifies_checksum() -> None:
    run_job_id = _create_normalized_run_with_jobs("run-cv-normalized", [{"title": "CV Job"}])[0]
    content = b"# Generated CV\n"
    checksum = __import__("hashlib").sha256(content).hexdigest()
    sqlite_store.insert_cv_version_row(
        {
            "version_id": "cv-1",
            "run_job_id": run_job_id,
            "ordinal": 1,
            "generation_status": "generated",
            "filename": "cv.md",
            "media_type": "text/markdown; charset=utf-8",
            "content_blob": content,
            "content_length": len(content),
            "content_checksum": checksum,
            "created_at": "2026-07-20T10:00:00+00:00",
        }
    )
    sqlite_store.insert_cv_evaluation_row(
        {
            "cv_evaluation_id": "eval-1",
            "cv_version_id": "cv-1",
            "status": "succeeded",
            "fit_classification": "stretch",
            "reason": "Close fit",
            "is_current": True,
        }
    )
    sqlite_store.insert_cv_review_event(
        {
            "review_event_id": "review-1",
            "cv_version_id": "cv-1",
            "cv_evaluation_id": "eval-1",
            "from_state": "none",
            "to_state": "stretch",
            "actor": "system",
            "created_at": "2026-07-20T10:01:00+00:00",
        }
    )

    versions = sqlite_store.list_cv_versions(run_job_id)
    download = sqlite_store.get_cv_download("cv-1")
    preview = sqlite_store.get_cv_preview("cv-1")

    assert versions[0]["evaluation"]["fit_classification"] == "stretch"
    assert versions[0]["review_state"] == "stretch"
    assert download is not None and download["content"] == content
    assert preview is not None and preview["content"] == content
    with pytest.raises(sqlite3.IntegrityError):
        sqlite_store.insert_cv_version_row(
            {"version_id": "cv-1", "run_job_id": run_job_id, "generation_status": "pending"}
        )

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute("UPDATE cv_versions SET content_blob=? WHERE version_id='cv-1'", (b"tampered",))
        conn.commit()
    with pytest.raises(ValueError, match="artifact_integrity_mismatch"):
        sqlite_store.get_cv_download("cv-1")



def test_pdf_failed_cv_keeps_markdown_available_for_review_and_download() -> None:
    run_job_id = _create_normalized_run_with_jobs(
        "run-cv-pdf-failed", [{"title": "PDF Failure Job"}]
    )[0]
    markdown = "# CV retained after renderer failure\n"
    sqlite_store.insert_cv_version_row({
        "version_id": "cv-pdf-failed",
        "run_job_id": run_job_id,
        "generation_status": "pdf_failed",
        "cv_markdown": markdown,
        "pdf_status": "failed",
        "pdf_error_code": "renderer_execution_failed",
    })

    version = sqlite_store.list_cv_versions(run_job_id)[0]
    download = sqlite_store.get_cv_download("cv-pdf-failed")

    assert version["generation_status"] == "pdf_failed"
    assert download is not None and download["content"].decode("utf-8") == markdown
    job = sqlite_store.get_run_job("run-cv-pdf-failed", run_job_id)
    assert job["current_cv_version_id"] == "cv-pdf-failed"
    assert job["capabilities"]["download_md"] is True
    assert job["capabilities"]["download_pdf"] is False
    assert job["capabilities"]["download_zip"] is True

def test_review_required_cv_without_expected_pdf_is_markdown_only() -> None:
    run_job_id = _create_normalized_run_with_jobs(
        "run-cv-review-markdown-only", [{"title": "Review CV"}]
    )[0]
    sqlite_store.insert_cv_version_row({
        "version_id": "cv-review-markdown-only",
        "run_job_id": run_job_id,
        "generation_status": "review_required",
        "cv_markdown": "# Review draft\n",
        "pdf_status": "pending",
    })

    assert sqlite_store.get_cv_pdf_download("cv-review-markdown-only") is None

def test_composer_draft_only_enables_zip_capability(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    run_id = "run-cv-draft-only"
    run_job_id = _create_normalized_run_with_jobs(run_id, [{"title": "Draft only"}])[0]
    from fitcv_cp.run_artifact_contracts import record_cv_workflow_draft

    record_cv_workflow_draft(
        tmp_path / "artifacts" / f"live_run_{run_id}" / "cv" / run_job_id
        / "prompt-first-workflow" / "drafts" / "fingerprint" / "attempt-1",
        "fingerprint",
        "attempt-1",
        1,
        "# Recoverable draft\n",
    )

    job = sqlite_store.get_run_job(run_id, run_job_id)
    assert job["current_cv_version_id"] is None
    assert job["capabilities"]["download_md"] is False
    assert job["capabilities"]["download_zip"] is True

def test_schema_v7_migrates_cv_status_constraint_without_losing_rows() -> None:
    run_job_id = _create_normalized_run_with_jobs(
        "run-cv-schema-v7", [{"title": "Existing CV"}]
    )[0]
    database_path = Path(sqlite_store._local_sqlite_path())
    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        create_sql = str(connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='cv_versions'"
        ).fetchone()[0])
        legacy_sql = create_sql.replace("'review_required', 'pdf_failed', 'validation_failed'", "'review_required', 'validation_failed'")
        legacy_sql = legacy_sql.replace(
            "generation_status NOT IN ('generated', 'review_required', 'pdf_failed')",
            "generation_status NOT IN ('generated', 'review_required')",
        )
        connection.execute("DROP TABLE cv_versions")
        connection.execute(legacy_sql)
        content = b"# Existing CV\n"
        connection.execute(
            """INSERT INTO cv_versions (version_id, run_job_id, generation_status, filename,
                       media_type, content_length, content_checksum, content_blob)
               VALUES (?, ?, 'generated', 'existing.md', 'text/markdown', ?, ?, ?)""",
            ("cv-existing-v7", run_job_id, len(content), hashlib.sha256(content).hexdigest(), content),
        )
        connection.execute("PRAGMA user_version = 7")
        connection.commit()
        connection.execute("PRAGMA foreign_keys = ON")
        sqlite_store._ensure_control_plane_schema(connection)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == sqlite_store.CONTROL_PLANE_SCHEMA_VERSION
        assert connection.execute(
            "SELECT content_blob FROM cv_versions WHERE version_id='cv-existing-v7'"
        ).fetchone()[0] == content
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='ux_cv_versions_idempotency'"
        ).fetchone() is not None

    sqlite_store.insert_cv_version_row({
        "version_id": "cv-new-pdf-failed-v8",
        "run_job_id": run_job_id,
        "generation_status": "pdf_failed",
        "cv_markdown": "# Preserved Markdown\n",
    })
    assert sqlite_store.get_cv_markdown("cv-new-pdf-failed-v8") == "# Preserved Markdown\n"

def test_cv_version_persists_review_state_as_review_event() -> None:
    run_job_id = _create_normalized_run_with_jobs("run-cv-review-state", [{"title": "CV Job"}])[0]
    sqlite_store.insert_cv_version_row(
        {
            "version_id": "cv-review-state-1",
            "run_job_id": run_job_id,
            "generation_status": "review_required",
            "review_state": "manual_required",
            "content_blob": b"# Review required\n",
            "pdf_status": "generated",
            "submission_clearance": "blocked",
        }
    )

    version = sqlite_store.list_cv_versions(run_job_id)[0]

    assert version["generation_status"] == "review_required"
    assert version["review_state"] == "manual_required"
    assert version["submission_clearance"] == "blocked"


def test_cv_pdf_artifact_is_persisted_and_integrity_checked() -> None:
    run_job_id = _create_normalized_run_with_jobs("run-cv-pdf", [{"title": "CV Job"}])[0]
    markdown = b"# Generated CV\n"
    pdf = b"%PDF-1.7\n\xffpersisted\x00\n"
    proof = {
        "render_status": "pass", "renderer_status": "rendered", "page_count": 1,
        "page_fit_status": "pass", "artifact_checksum": hashlib.sha256(pdf).hexdigest(),
        "content_sha256": hashlib.sha256(markdown).hexdigest(), "template_sha256": "c" * 64,
        "render_config_fingerprint": "d" * 64, "renderer_contract_version": "fitcv_native_render_v1",
        "native_page_geometry": "A4",
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
    }
    sqlite_store.insert_cv_version_row(
        {
            "version_id": "cv-pdf-1",
            "run_job_id": run_job_id,
            "ordinal": 1,
            "generation_status": "generated",
            "filename": "cv.md",
            "media_type": "text/markdown; charset=utf-8",
            "content_blob": markdown,
            "quality_warnings_json": json.dumps({
                "artifact_version_id": "cv-pdf-1",
                "content_checksum": hashlib.sha256(markdown).hexdigest(),
                "render_proof": proof,
            }),
            "pdf_filename": "cv-pdf-1.pdf",
            "pdf_media_type": "application/pdf",
            "pdf_content_blob": pdf,
            "pdf_content_length": len(pdf),
            "pdf_content_checksum": hashlib.sha256(pdf).hexdigest(),
        }
    )

    download = sqlite_store.get_cv_pdf_download("cv-pdf-1")
    version = sqlite_store.list_cv_versions(run_job_id)[0]

    assert download is not None
    assert download["content"] == pdf
    assert download["media_type"] == "application/pdf"
    assert download["filename"] == "cv-pdf-1.pdf"
    assert "pdf_content_blob" not in version

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute("UPDATE cv_versions SET pdf_content_blob=? WHERE version_id='cv-pdf-1'", (b"tampered",))
        conn.commit()
    with pytest.raises(ValueError, match="pdf_artifact_integrity_mismatch"):
        sqlite_store.get_cv_pdf_download("cv-pdf-1")

def test_run_job_publishes_last_accepted_cv_while_new_attempt_is_pending() -> None:
    run = _make_run("run-cv-published-version")
    run_job_id = sqlite_store.create_run_bundle(
        run,
        input_resource={"candidate_profile_name": "Profile", "candidate_profile_json": "{}"},
        jobs=[{"title": "CV Job", "job_url": "https://example.com/cv"}],
    )["run_job_ids"][0]
    markdown = b"# Accepted CV\n"
    pdf = b"%PDF-1.7\nverified\n"
    proof = {
        "render_status": "pass", "renderer_status": "rendered", "page_count": 1,
        "page_fit_status": "pass", "artifact_checksum": hashlib.sha256(pdf).hexdigest(),
        "content_sha256": hashlib.sha256(markdown).hexdigest(), "template_sha256": "c" * 64,
        "render_config_fingerprint": "d" * 64, "renderer_contract_version": "fitcv_native_render_v1",
        "native_page_geometry": "A4",
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
    }
    sqlite_store.insert_cv_version_row({
        "version_id": "accepted-cv", "run_job_id": run_job_id, "ordinal": 1,
        "generation_status": "generated", "content_blob": markdown,
        "quality_warnings_json": json.dumps({
            "artifact_version_id": "accepted-cv",
            "content_checksum": hashlib.sha256(markdown).hexdigest(),
            "renderer_identity": {"renderer_contract_version": "fitcv_native_render_v1", "template_sha256": "c" * 64, "render_config_fingerprint": "d" * 64},
            "render_proof": proof,
        }),
        "pdf_content_blob": pdf, "pdf_content_length": len(pdf),
        "pdf_content_checksum": hashlib.sha256(pdf).hexdigest(),
    })
    sqlite_store.insert_cv_version_row({
        "version_id": "pending-cv", "run_job_id": run_job_id, "ordinal": 2,
        "generation_status": "pending",
    })

    job = sqlite_store.get_run_job(run.run_id, run_job_id)

    assert job["current_cv_version_id"] == "accepted-cv"
    assert job["latest_cv_generation_status"] == "pending"
    assert job["capabilities"]["download_md"] is True
    assert job["capabilities"]["download_pdf"] is True
    assert job["capabilities"]["download_zip"] is True

    stale_proof = {**proof, "render_config_fingerprint": "e" * 64}
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as connection:
        connection.execute(
            "UPDATE cv_versions SET quality_warnings_json=? WHERE version_id=?",
            (json.dumps({
                "artifact_version_id": "accepted-cv",
                "content_checksum": hashlib.sha256(markdown).hexdigest(),
                "renderer_identity": {"renderer_contract_version": "fitcv_native_render_v1", "template_sha256": "c" * 64, "render_config_fingerprint": "d" * 64},
            "render_proof": stale_proof,
            }), "accepted-cv"),
        )
        connection.commit()
    stale_job = sqlite_store.get_run_job(run.run_id, run_job_id)
    assert stale_job["capabilities"]["download_md"] is True
    assert stale_job["capabilities"]["download_pdf"] is False
    assert stale_job["capabilities"]["download_zip"] is True
    with pytest.raises(ValueError, match="pdf_render_proof_mismatch"):
        sqlite_store.get_cv_pdf_download("accepted-cv")

def test_cv_pdf_download_rejects_missing_or_mismatched_render_proof() -> None:
    run_job_id = _create_normalized_run_with_jobs("run-cv-pdf-unverified", [{"title": "CV Job"}])[0]
    markdown = b"# Generated CV\n"
    pdf = b"%PDF-1.7\nproof\n"
    sqlite_store.insert_cv_version_row({
        "version_id": "cv-pdf-unverified",
        "run_job_id": run_job_id,
        "generation_status": "generated",
        "content_blob": markdown,
        "pdf_content_blob": pdf,
        "pdf_content_length": len(pdf),
        "pdf_content_checksum": hashlib.sha256(pdf).hexdigest(),
    })
    with pytest.raises(ValueError, match="pdf_render_proof_mismatch"):
        sqlite_store.get_cv_pdf_download("cv-pdf-unverified")


def test_cv_pdf_retry_rejects_proof_for_different_persisted_markdown() -> None:
    run_job_id = _create_normalized_run_with_jobs("run-cv-pdf-retry-proof", [{"title": "CV Job"}])[0]
    markdown = b"# Accepted CV\n"
    old_pdf = b"%PDF-1.7\nretained\n"
    sqlite_store.insert_cv_version_row({
        "version_id": "cv-pdf-retry-proof",
        "run_job_id": run_job_id,
        "generation_status": "pdf_failed",
        "content_blob": markdown,
        "pdf_status": "failed",
        "pdf_content_blob": old_pdf,
        "pdf_content_length": len(old_pdf),
        "pdf_content_checksum": hashlib.sha256(old_pdf).hexdigest(),
        "cv_structured_json": json.dumps({"sections": {}}),
    })
    new_pdf = b"%PDF-1.7\nnew\n"
    identity = {
        "renderer_contract_version": "fitcv_native_render_v1",
        "template_sha256": "c" * 64,
        "render_config_fingerprint": "d" * 64,
    }
    proof = {
        **identity,
        "render_status": "pass",
        "renderer_status": "rendered",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": hashlib.sha256(new_pdf).hexdigest(),
        "content_sha256": hashlib.sha256(b"different markdown").hexdigest(),
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
    }

    with pytest.raises(ValueError, match="cv_pdf_retry_proof_rejected:markdown_hash_mismatch"):
        sqlite_store.attach_cv_pdf_retry(
            "cv-pdf-retry-proof",
            content_checksum=hashlib.sha256(markdown).hexdigest(),
            pdf_content=new_pdf,
            render_acceptance=proof,
            renderer_identity=identity,
        )

    assert sqlite_store.get_cv_download("cv-pdf-retry-proof")["content"] == markdown
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        row = conn.execute(
            "SELECT generation_status, pdf_content_blob FROM cv_versions WHERE version_id=?",
            ("cv-pdf-retry-proof",),
        ).fetchone()
    assert tuple(row) == ("pdf_failed", old_pdf)

def test_cv_lifecycle_persists_pdf_failure_without_losing_markdown() -> None:
    run_job_id = _create_normalized_run_with_jobs("run-cv-lifecycle", [{"title": "CV Job"}])[0]
    content = b"# Generated CV\n"
    sqlite_store.insert_cv_version_row(
        {
            "version_id": "cv-lifecycle-1",
            "run_job_id": run_job_id,
            "generation_status": "generated",
            "content_blob": content,
            "pdf_status": "failed",
            "pdf_error_code": "render_proof_incomplete",
            "pdf_error_message": "missing proof",
            "submission_clearance": "blocked",
        }
    )

    version = sqlite_store.list_cv_versions(run_job_id)[0]

    assert version["generation_status"] == "generated"
    assert version["pdf_status"] == "failed"
    assert version["pdf_error_code"] == "render_proof_incomplete"
    assert version["submission_clearance"] == "eligible"
    assert sqlite_store.get_cv_download("cv-lifecycle-1")["content"] == content


def test_cv_review_approval_can_clear_submission_without_pdf_acceptance() -> None:
    run_job_id = _create_normalized_run_with_jobs("run-cv-clearance", [{"title": "CV Job"}])[0]
    sqlite_store.insert_cv_version_row(
        {
            "version_id": "cv-clearance-1",
            "run_job_id": run_job_id,
            "generation_status": "generated",
            "content_blob": b"# Generated CV\n",
            "pdf_status": "failed",
        }
    )
    sqlite_store.insert_cv_review_event(
        {
            "review_event_id": "review-clearance-1",
            "cv_version_id": "cv-clearance-1",
            "from_state": "manual_required",
            "to_state": "approved",
            "actor": "operator",
            "created_at": "2026-07-20T10:01:00+00:00",
        }
    )

    version = sqlite_store.list_cv_versions(run_job_id)[0]

    assert version["review_state"] == "approved"
    assert version["submission_clearance"] == "eligible"


def test_cv_version_requires_unique_run_job_binding_when_pipeline_omits_id() -> None:
    run_id = "run-cv-boundary"
    job_url = "https://jobs.example.test/cv-boundary"
    run_job_id = _create_normalized_run_with_jobs(
        run_id, [{"title": "cv-boundary", "job_url": job_url}]
    )[0]

    sqlite_store.insert_cv_version_row(
        {
            "version_id": "cv-boundary-1",
            "run_id": run_id,
            "job_url": job_url,
            "generation_status": "review_required",
            "cv_markdown": "# CV\n",
        }
    )

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        stored = conn.execute(
            "SELECT run_job_id FROM cv_versions WHERE version_id=?", ("cv-boundary-1",)
        ).fetchone()

    assert stored[0] == run_job_id
    assert sqlite_store.list_cv_versions(run_job_id)[0]["version_id"] == "cv-boundary-1"

    ambiguous_run_id = "run-cv-ambiguous"
    ambiguous_job_ids = _create_normalized_run_with_jobs(
        ambiguous_run_id,
        [{"title": "cv-ambiguous", "job_url": job_url}] * 2,
    )
    with pytest.raises(ValueError, match="cv_version_run_job_binding_required"):
        sqlite_store.insert_cv_version_row(
            {
                "version_id": "cv-ambiguous-1",
                "run_id": ambiguous_run_id,
                "job_url": job_url,
                "generation_status": "review_required",
                "cv_markdown": "# Ambiguous CV\n",
            }
        )

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        ambiguous = conn.execute(
            "SELECT COUNT(*) FROM cv_versions WHERE version_id=?", ("cv-ambiguous-1",)
        ).fetchone()[0]

    assert len(ambiguous_job_ids) == 2
    assert ambiguous == 0

    sqlite_store.insert_cv_version_row(
        {
            "version_id": "cv-ambiguous-explicit-1",
            "run_id": ambiguous_run_id,
            "run_job_id": ambiguous_job_ids[1],
            "job_url": job_url,
            "generation_status": "review_required",
            "cv_markdown": "# Explicit CV\n",
        }
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        explicit = conn.execute(
            "SELECT run_job_id FROM cv_versions WHERE version_id=?",
            ("cv-ambiguous-explicit-1",),
        ).fetchone()
    assert explicit[0] == ambiguous_job_ids[1]

    with pytest.raises(ValueError, match="cv_version_run_job_binding_required"):
        sqlite_store.insert_cv_version_row(
            {
                "version_id": "cv-unmatched-1",
                "run_id": "run-cv-unmatched",
                "job_url": job_url,
                "generation_status": "review_required",
                "cv_markdown": "# Unmatched CV\n",
            }
        )

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        unmatched = conn.execute(
            "SELECT COUNT(*) FROM cv_versions WHERE version_id=?", ("cv-unmatched-1",)
        ).fetchone()[0]

    assert unmatched == 0


def test_cv_preview_distinguishes_pending_from_missing() -> None:
    run_job_id = _create_normalized_run_with_jobs("run-cv-preview-state", [{"title": "CV Job"}])[0]
    sqlite_store.reserve_cv_regeneration(
        run_job_id,
        version_id="cv-pending",
        idempotency_key="idem-preview",
        action_id="action-preview",
        input_snapshot={"job": {"title": "CV Job"}},
    )

    pending = sqlite_store.get_cv_preview("cv-pending")

    assert pending == {
        "version_id": "cv-pending",
        "generation_status": "pending",
        "preview_available": False,
    }
    assert sqlite_store.get_cv_preview("cv-missing") is None


def test_cv_regeneration_reservation_is_idempotent_and_blocks_concurrent_action() -> None:
    run_job_id = _create_normalized_run_with_jobs("run-cv-reserve", [{"title": "CV Job"}])[0]
    snapshot = {"job": {"title": "CV Job"}, "profile": {"name": "Candidate"}, "settings": {}}

    reserved = sqlite_store.reserve_cv_regeneration(
        run_job_id,
        version_id="cv-reserved-1",
        idempotency_key="idem-1",
        action_id="action-1",
        input_snapshot=snapshot,
    )
    replayed = sqlite_store.reserve_cv_regeneration(
        run_job_id,
        version_id="cv-reserved-other",
        idempotency_key="idem-1",
        action_id="action-other",
        input_snapshot=snapshot,
    )

    assert reserved["generation_status"] == "pending"
    assert replayed["version_id"] == "cv-reserved-1"
    assert replayed["idempotent_replay"] is True
    with pytest.raises(ValueError, match="cv_regeneration_not_allowed:cv-reserved-1"):
        sqlite_store.reserve_cv_regeneration(
            run_job_id,
            version_id="cv-reserved-2",
            idempotency_key="idem-2",
            action_id="action-2",
            input_snapshot=snapshot,
        )


def test_cv_regeneration_completion_preserves_parent_and_creates_new_checksum() -> None:
    run_job_id = _create_normalized_run_with_jobs("run-cv-complete", [{"title": "CV Job"}])[0]
    sqlite_store.insert_cv_version_row(
        {
            "version_id": "cv-parent",
            "run_job_id": run_job_id,
            "generation_status": "generated",
            "content_blob": b"# Parent\n",
            "created_at": "2026-07-20T10:00:00+00:00",
        }
    )
    sqlite_store.reserve_cv_regeneration(
        run_job_id,
        version_id="cv-child",
        parent_cv_version_id="cv-parent",
        idempotency_key="idem-child",
        action_id="action-child",
        input_snapshot={"job": {"title": "CV Job"}},
    )

    sqlite_store.update_cv_version(
        "cv-child",
        generation_status="generated",
        content=b"# Child\n",
        metadata={"fit_classification": "strong", "generator_id": "canonical"},
    )

    versions = sqlite_store.list_cv_versions(run_job_id)
    child = next(row for row in versions if row["version_id"] == "cv-child")
    parent = next(row for row in versions if row["version_id"] == "cv-parent")
    assert child["parent_cv_version_id"] == "cv-parent"
    assert child["content_checksum"] != parent["content_checksum"]
    assert sqlite_store.get_cv_download("cv-parent")["content"] == b"# Parent\n"
    assert sqlite_store.get_cv_download("cv-child")["content"] == b"# Child\n"


def test_process_event_cursor_pages_forward_without_deletion() -> None:
    from fitcv_cp.models import build_process_event

    for index in range(3):
        sqlite_store.append_process_event(
            build_process_event(
                process_type="pipeline",
                process_id="run-cursor",
                operation=f"step-{index}",
                state="progress",
                level="info",
                message=f"event {index}",
                event_id=f"event-{index}",
                recorded_at=datetime.datetime(2026, 7, 20, 10, index, tzinfo=datetime.timezone.utc),
            )
        )

    first = sqlite_store.get_process_events("pipeline", "run-cursor", limit=2)
    second = sqlite_store.get_process_events(
        "pipeline", "run-cursor", limit=2, cursor=first["next_cursor"]
    )
    reloaded = sqlite_store.get_process_events("pipeline", "run-cursor", limit=10)

    assert [event.event_id for event in first["events"]] == ["event-0", "event-1"]
    assert [event.event_id for event in second["events"]] == ["event-2"]
    assert second["next_cursor"] is None
    assert len(reloaded["events"]) == 3


def test_process_event_cursor_is_bound_to_process_resource() -> None:
    from fitcv_cp.models import build_process_event

    for run_id in ("run-cursor-a", "run-cursor-b"):
        sqlite_store.append_process_event(
            build_process_event(
                process_type="pipeline",
                process_id=run_id,
                operation="start",
                state="progress",
                level="info",
                message=run_id,
                event_id=f"{run_id}-event",
                recorded_at=datetime.datetime(2026, 7, 20, 11, 0, tzinfo=datetime.timezone.utc),
            )
        )

    cursor = sqlite_store.get_process_events("pipeline", "run-cursor-a", limit=1)["next_cursor"]
    assert cursor is None

    sqlite_store.append_process_event(
        build_process_event(
            process_type="pipeline",
            process_id="run-cursor-a",
            operation="finish",
                state="succeeded",
            level="info",
            message="done",
            event_id="run-cursor-a-finish",
            recorded_at=datetime.datetime(2026, 7, 20, 11, 1, tzinfo=datetime.timezone.utc),
        )
    )
    cursor = sqlite_store.get_process_events("pipeline", "run-cursor-a", limit=1)["next_cursor"]
    assert cursor is not None

    with pytest.raises(ValueError, match="invalid_cursor"):
        sqlite_store.get_process_events("pipeline", "run-cursor-b", limit=1, cursor=cursor)


def test_debug_bundle_availability_uses_persisted_run_evidence() -> None:
    run = _make_run("run-debug")
    _insert_run(run)
    assert sqlite_store.get_debug_bundle_availability(run.run_id)["status"] == "not_ready"

    sqlite_store.update_run_cv_generation_debug(run.run_id, '{"debug_records": []}')
    available = sqlite_store.get_debug_bundle_availability(run.run_id)
    assert available["status"] == "available"


def test_persist_pipeline_snapshot_preserves_bounded_failure_diagnostic() -> None:
    run_id = "run-generation-failure-diagnostic"
    run_job_id = _create_normalized_run_with_jobs(
        run_id,
        [{"title": "Analyst", "job_url": "https://example.com/failure"}],
    )[0]

    sqlite_store.persist_pipeline_snapshot(
        run_id,
        {
            "total_jobs": 1,
            "passed_filter": 1,
            "ranked": 1,
            "cvs_generated": 0,
            "export_results": [
                {
                    "job_url": "https://example.com/failure",
                    "failure_diagnostic": {
                        "stage": "generation",
                        "code": "adapter_http_error",
                        "source": "cv_generation",
                        "diagnostic_ref": "a1b2c3d4e5f60708",
                        "occurrence_id": "c" * 32,
                        "attempt_count": 2,
                        "exception_type": "ValueError",
                        "provider": {"status": 400, "request_id": "trace-http"},
                    },
                    "job_outcome": {
                        "job_key": "input:0",
                        "stage": "cv-generation",
                        "outcome": "failed",
                        "reason_code": "generation_failed",
                    },
                }
            ],
        },
        run_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc),
    )

    hydrated = sqlite_store.get_run_job(run_id, run_job_id)
    assert hydrated is not None
    assert hydrated["evidence"]["failure_diagnostic"] == {
        "stage": "generation",
        "code": "adapter_http_error",
        "source": "cv_generation",
        "diagnostic_ref": "a1b2c3d4e5f60708",
        "occurrence_id": "c" * 32,
        "attempt_count": 2,
        "exception_type": "ValueError",
        "provider": {"status": 400, "request_id": "trace-http"},
    }

def test_insert_run_with_snapshot_creates_atomic_normalized_bundle() -> None:
    run = _make_run("run-trigger-bundle")
    run.jobs_input_json = json.dumps(
        [{"title": "One", "job_url": "https://example.com/one"}]
    )
    run.jobs_input_manifest_json = json.dumps({"source_filenames": ["jobs.json"]})
    run.candidate_profile_json = json.dumps({"name": "Candidate"})
    run.candidate_profile_source = "candidate-product-data"
    run.effective_settings_json = json.dumps({"pipeline": {"final_top_n": 10}})

    _insert_run(run)

    detail = sqlite_store.get_run_detail(run.run_id)
    assert detail is not None
    assert detail["input"]["record_count"] == 1
    assert len(detail["stages"]) == 5
    assert sqlite_store.query_run_jobs(run.run_id)["total"] == 1


def test_insert_run_persists_explicit_run_name() -> None:
    run = _make_run("run-named")
    run.run_name = "Senior data product search"
    run.jobs_input_json = json.dumps(
        [{"title": "One", "job_url": "https://example.com/one"}]
    )
    run.jobs_input_manifest_json = json.dumps({"source_filenames": ["jobs.json"]})
    run.candidate_profile_json = json.dumps({"name": "Candidate"})
    run.effective_settings_json = "{}"

    _insert_run(run)

    assert sqlite_store.get_run_detail(run.run_id)["run_name"] == "Senior data product search"


def test_insert_run_uses_original_upload_metadata_from_manifest() -> None:
    run = _make_run("run-upload-metadata")
    run.jobs_input_json = json.dumps(
        [{"title": "One", "job_url": "https://example.com/one"}]
    )
    run.jobs_input_manifest_json = json.dumps(
        {
            "source_filenames": ["original.jsonl"],
            "media_type": "application/x-ndjson",
            "byte_length": 123,
            "sha256": "original-sha256",
        }
    )
    run.candidate_profile_json = json.dumps({"name": "Candidate"})
    run.effective_settings_json = "{}"

    _insert_run(run)

    input_resource = sqlite_store.get_run_detail(run.run_id)["input"]
    assert input_resource["original_filename"] == "original.jsonl"
    assert input_resource["media_type"] == "application/x-ndjson"
    assert input_resource["byte_length"] == 123
    assert input_resource["sha256"] == "original-sha256"


def test_insert_run_rejects_empty_snapshot_without_creating_run() -> None:
    run = _make_run("run-empty")
    run.jobs_input_json = "[]"
    run.candidate_profile_json = "{}"
    run.effective_settings_json = "{}"

    with pytest.raises(ValueError, match="jobs_input_empty"):
        _insert_run(run)

    assert sqlite_store.get_run(run.run_id) is None


def test_running_snapshot_clears_stale_finished_at() -> None:
    run_id = "run-stale-finished-at"
    _create_normalized_run_with_jobs(
        run_id, [{"title": "Analyst", "job_url": "https://example.com/1"}]
    )
    finished_at = datetime.datetime(2026, 11, 27, 12, tzinfo=datetime.timezone.utc)

    sqlite_store.update_run_status(run_id, RunStatus.FAILED, finished_at=finished_at)
    sqlite_store.persist_pipeline_snapshot(
        run_id,
        {"total_jobs": 1, "completed_stages": []},
        run_status=RunStatus.RUNNING,
        snapshot_at=finished_at + datetime.timedelta(minutes=1),
    )

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        row = conn.execute(
            "SELECT backend_status, finished_at FROM pipeline_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()

    assert row[0] == RunStatus.RUNNING.value
    assert row[1] is None


def test_persist_pipeline_snapshot_maps_stage_aliases_and_job_outcomes() -> None:
    run_job_id = _create_normalized_run_with_jobs(
        "run-snapshot", [{"title": "Analyst", "job_url": "https://example.com/1"}]
    )[0]
    summary = {
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 0,
        "completed_stages": ["normalize", "enrich", "rule_filter", "shortlist"],
        "last_completed_stage": "shortlist",
        "stage_transition_artifacts": {
            "stages": {
                "enrich": {"status": "completed", "output_counts": {"enriched_jobs": 1}},
                "rule_filter": {"status": "completed", "output_counts": {"passed": 1}},
                "shortlist": {"status": "completed", "output_counts": {"shortlisted": 1}},
            }
        },
        "export_results": [
            {
                "job_url": "https://example.com/1",
                "job_outcome": {
                    "job_key": "input:0",
                    "stage": "ranking",
                    "outcome": "skipped",
                    "reason_code": "not_selected_in_final_ranking",
                    "evidence_ref": {"artifact": "ranking.json"},
                },
            }
        ],
    }

    sqlite_store.persist_pipeline_snapshot(
        "run-snapshot",
        summary,
        run_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc),
    )

    stages = {row["stage_id"]: row for row in sqlite_store.list_run_stages("run-snapshot")}
    assert stages["enrichment"]["status"] == "succeeded"
    assert stages["screening"]["status"] == "succeeded"
    assert stages["shortlisting"]["status"] == "succeeded"
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        rows = conn.execute(
            "SELECT stage_id, status FROM run_job_stage_results WHERE run_job_id=? ORDER BY stage_id",
            (run_job_id,),
        ).fetchall()
    assert ("ranking", "skipped") in rows


def test_stage_delta_falls_back_to_full_reconciliation_and_replay_is_idempotent() -> None:
    run_id = "run-stage-delta-reconcile"
    run_job_id = _create_normalized_run_with_jobs(
        run_id, [{"title": "Analyst", "job_url": "https://example.com/reconcile"}]
    )[0]
    summary = {
        "total_jobs": 1,
        "completed_stages": [],
        "stage_transition_artifacts": {"stages": {}},
        "export_results": [{
            "job_url": "https://example.com/reconcile",
            "job_outcome": {
                "job_key": "input:0",
                "stage": "ranking",
                "outcome": "accepted",
                "reason_code": "eligible",
            },
        }],
    }
    now = datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc)
    sqlite_store.persist_pipeline_snapshot(
        run_id, summary, run_status=RunStatus.RUNNING, snapshot_at=now, stage_delta=True
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        before = conn.execute(
            "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run_id,)
        ).fetchone()[0]
        conn.execute("DELETE FROM run_stage_executions WHERE run_id=? AND stage_id='ranking'", (run_id,))
        conn.execute("DELETE FROM run_job_result_contributions WHERE run_job_id=?", (run_job_id,))
        conn.execute(
            "DELETE FROM run_job_stage_results WHERE run_job_id=? AND stage_id='ranking'", (run_job_id,)
        )

    sqlite_store.persist_pipeline_snapshot(
        run_id, summary, run_status=RunStatus.RUNNING, snapshot_at=now, stage_delta=True
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        repaired_row_revision = conn.execute(
            "SELECT row_revision FROM run_job_stage_results WHERE run_job_id=? AND stage_id='ranking'",
            (run_job_id,),
        ).fetchone()[0]
    sqlite_store.persist_pipeline_snapshot(
        run_id, summary, run_status=RunStatus.RUNNING, snapshot_at=now, stage_delta=True
    )

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        stage_exists = conn.execute(
            "SELECT 1 FROM run_stage_executions WHERE run_id=? AND stage_id='ranking'", (run_id,)
        ).fetchone()
        result = conn.execute(
            "SELECT status, row_revision FROM run_job_stage_results WHERE run_job_id=? AND stage_id='ranking'",
            (run_job_id,),
        ).fetchone()
        aggregate = conn.execute(
            "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run_id,)
        ).fetchone()[0]
        contribution_count = conn.execute(
            "SELECT COUNT(*) FROM run_job_result_contributions WHERE run_id=?", (run_id,)
        ).fetchone()[0]
    assert stage_exists is not None
    assert tuple(result) == ("passed", 1)
    assert result[1] == repaired_row_revision
    assert aggregate == before
    assert contribution_count == 1


def test_sparse_stage_delta_resolves_only_exported_job_indexes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = "run-sparse-stage-delta"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": f"Analyst {index}", "job_url": f"https://example.com/sparse-{index}"}
         for index in range(5)],
    )
    summary = {
        "total_jobs": 5,
        "completed_stages": [],
        "stage_transition_artifacts": {"stages": {}},
        "export_results": [{
            "job_url": "https://example.com/sparse-3",
            "job_outcome": {
                "job_key": "input:3",
                "stage": "ranking",
                "outcome": "accepted",
                "reason_code": "eligible",
            },
        }],
    }
    statements: list[str] = []
    original_connect = sqlite_store.sqlite3.connect
    aggregate_refresh_job_ids: list[object] = []
    original_refresh = sqlite_store._refresh_run_job_result_aggregates_in_conn

    def traced_refresh(conn: sqlite3.Connection, target_run_id: str, **kwargs: object) -> int:
        aggregate_refresh_job_ids.append(kwargs.get("run_job_ids"))
        return original_refresh(conn, target_run_id, **kwargs)

    def traced_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = original_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite_store.sqlite3, "connect", traced_connect)
    monkeypatch.setattr(sqlite_store, "_refresh_run_job_result_aggregates_in_conn", traced_refresh)
    sqlite_store.persist_pipeline_snapshot(
        run_id,
        summary,
        run_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc),
        stage_delta=True,
    )
    job_queries = [
        statement.upper()
        for statement in statements
        if "SELECT RUN_JOB_ID, SOURCE_INDEX, CURRENT_STAGE_ID FROM RUN_JOBS" in statement.upper()
    ]
    assert len(job_queries) == 1
    assert "SOURCE_INDEX IN (3)" in job_queries[0]
    assert len(aggregate_refresh_job_ids) == 1
    assert aggregate_refresh_job_ids[0] is not None
    assert len(aggregate_refresh_job_ids[0]) == 1  # type: ignore[arg-type]


def test_typed_stage_record_delta_matches_full_snapshot_for_screening_updates() -> None:
    direct_run_id = "run-typed-stage-delta-direct"
    fallback_run_id = "run-typed-stage-delta-full"
    jobs = [
        {"title": f"Analyst {index}", "job_url": f"https://example.com/typed-delta-{index}"}
        for index in range(5)
    ]
    direct_job_ids = _create_normalized_run_with_jobs(direct_run_id, jobs)
    _create_normalized_run_with_jobs(fallback_run_id, jobs)
    timestamp = datetime.datetime(2026, 12, 15, 12, tzinfo=datetime.timezone.utc)

    def full_summary(run_id: str, statuses: list[str]) -> dict[str, object]:
        return {
            "total_jobs": len(jobs),
            "completed_stages": ["enrichment", "screening"],
            "stage_transition_artifacts": {"stages": {"screening": {"status": "completed"}}},
            "export_results": [
                {
                    "job_url": job["job_url"],
                    "job_outcome": {
                        "job_key": f"input:{index}",
                        "stage": "screening",
                        "outcome": "rejected" if statuses[index] == "rejected" else "accepted",
                        "reason_code": "policy_rejected" if statuses[index] == "rejected" else None,
                    },
                }
                for index, job in enumerate(jobs)
            ],
        }

    initial_statuses = ["passed"] * len(jobs)
    target_statuses = ["passed"] * len(jobs)
    target_statuses[2] = "rejected"
    for run_id in (direct_run_id, fallback_run_id):
        sqlite_store.persist_pipeline_snapshot(
            run_id,
            full_summary(run_id, initial_statuses),
            run_status=RunStatus.RUNNING,
            snapshot_at=timestamp,
        )

    direct_summary = full_summary(direct_run_id, target_statuses)
    direct_summary["stage_record_deltas"] = [{
        "schema_version": "stage_record_delta.v1",
        "stage_id": "screening",
        "complete": True,
        "record_count": 1,
        "affected_run_job_ids": [direct_job_ids[2]],
        "records": [{
            "run_job_id": direct_job_ids[2],
            "stage_id": "screening",
            "status": "rejected",
            "outcome_code": "rejected",
            "reason_code": "policy_rejected",
            "evidence": {
                "evidence_ref": None,
                "skip_is_terminal_rejection": False,
                "pipeline_status": None,
                "recommendation": None,
                "ranking_fit_label": None,
                "experience_evidence_summary": {},
                "failure_diagnostic": None,
            },
        }],
    }]
    traced_refresh_job_ids: list[object] = []
    original_refresh = sqlite_store._refresh_run_job_result_aggregates_in_conn

    def traced_refresh(conn: sqlite3.Connection, target_run_id: str, **kwargs: object) -> int:
        traced_refresh_job_ids.append(kwargs.get("run_job_ids"))
        return original_refresh(conn, target_run_id, **kwargs)

    with patch.object(sqlite_store, "_refresh_run_job_result_aggregates_in_conn", side_effect=traced_refresh):
        result = sqlite_store.commit_run_lifecycle_transition(
            direct_run_id,
            status=RunStatus.RUNNING,
            snapshot_summary=direct_summary,
            snapshot_stage_delta=True,
            snapshot_status=RunStatus.RUNNING,
            snapshot_at=timestamp + datetime.timedelta(minutes=1),
        )
    assert result["persistence_status"] == "persisted"
    assert traced_refresh_job_ids == [{direct_job_ids[2]}]

    sqlite_store.persist_pipeline_snapshot(
        fallback_run_id,
        full_summary(fallback_run_id, target_statuses),
        run_status=RunStatus.RUNNING,
        snapshot_at=timestamp + datetime.timedelta(minutes=1),
    )

    def persisted_state(run_id: str) -> tuple[list[tuple[object, ...]], str]:
        with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
            rows = conn.execute(
                """SELECT j.source_index, r.status, r.outcome_code, r.reason_code
                   FROM run_jobs j JOIN run_job_stage_results r USING (run_job_id)
                   WHERE j.run_id=? AND r.stage_id='screening' ORDER BY j.source_index""",
                (run_id,),
            ).fetchall()
            aggregate = conn.execute(
                "SELECT stage_totals_json FROM run_job_result_aggregates WHERE run_id=?",
                (run_id,),
            ).fetchone()[0]
        return [tuple(row) for row in rows], str(aggregate)

    direct_state = persisted_state(direct_run_id)
    fallback_state = persisted_state(fallback_run_id)
    assert direct_state == fallback_state


def test_typed_screening_delta_preserves_other_canonical_export_stages() -> None:
    direct_run_id = "run-typed-stage-delta-with-nonscreening"
    fallback_run_id = "run-typed-stage-full-with-nonscreening"
    jobs = [
        {"title": f"Analyst {index}", "job_url": f"https://example.com/mixed-delta-{index}"}
        for index in range(3)
    ]
    direct_job_ids = _create_normalized_run_with_jobs(direct_run_id, jobs)
    _create_normalized_run_with_jobs(fallback_run_id, jobs)
    timestamp = datetime.datetime(2026, 12, 15, 12, tzinfo=datetime.timezone.utc)
    exports = [
        {
            "job_url": jobs[0]["job_url"],
            "run_job_id": direct_job_ids[0],
            "pipeline_status": "rejected_before_enrichment",
            "job_outcome": {
                "job_key": "input:0", "stage": "enrichment", "outcome": "rejected",
                "reason_code": "global_filter",
            },
        },
        {
            "job_url": jobs[1]["job_url"],
            "run_job_id": direct_job_ids[1],
            "pipeline_status": "rejected_after_enrichment",
            "job_outcome": {
                "job_key": "input:1", "stage": "screening", "outcome": "rejected",
                "reason_code": "policy_rejected",
            },
        },
        {
            "job_url": jobs[2]["job_url"],
            "run_job_id": direct_job_ids[2],
            "pipeline_status": "deduplicated_before_enrichment",
            "job_outcome": {
                "job_key": "input:2", "stage": "enrichment", "outcome": "rejected",
                "reason_code": "duplicate_job_url",
            },
        },
    ]

    def full_summary() -> dict[str, object]:
        return {
            "total_jobs": len(jobs),
            "completed_stages": ["normalize", "enrichment", "screening"],
            "stage_transition_artifacts": {"stages": {"screening": {"status": "completed"}}},
            "export_results": exports,
        }

    direct_summary = full_summary()
    direct_summary["stage_record_deltas"] = [{
        "schema_version": "stage_record_delta.v1",
        "stage_id": "screening",
        "complete": True,
        "record_count": 1,
        "affected_run_job_ids": [direct_job_ids[1]],
        "records": [{
            "run_job_id": direct_job_ids[1],
            "stage_id": "screening",
            "status": "rejected",
            "outcome_code": "rejected",
            "reason_code": "policy_rejected",
            "evidence": {
                "evidence_ref": None,
                "skip_is_terminal_rejection": False,
                "pipeline_status": "rejected_after_enrichment",
                "recommendation": None,
                "ranking_fit_label": None,
                "experience_evidence_summary": {},
                "failure_diagnostic": None,
            },
        }],
    }]
    sqlite_store.persist_pipeline_snapshot(
        direct_run_id,
        direct_summary,
        run_status=RunStatus.RUNNING,
        snapshot_at=timestamp,
        stage_delta=True,
    )
    sqlite_store.persist_pipeline_snapshot(
        fallback_run_id,
        full_summary(),
        run_status=RunStatus.RUNNING,
        snapshot_at=timestamp,
    )

    def stage_rows(run_id: str) -> list[tuple[object, ...]]:
        with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
            return [tuple(row) for row in conn.execute(
                """SELECT j.source_index, r.stage_id, r.status, r.outcome_code,
                          r.reason_code, r.evidence_json
                   FROM run_jobs j JOIN run_job_stage_results r USING (run_job_id)
                   WHERE j.run_id=? ORDER BY j.source_index, r.stage_id""",
                (run_id,),
            ).fetchall()]

    assert stage_rows(direct_run_id) == stage_rows(fallback_run_id)


def test_invalid_typed_stage_record_identity_uses_full_snapshot_fallback() -> None:
    run_id = "run-typed-stage-delta-invalid-id"
    fallback_run_id = "run-typed-stage-delta-invalid-id-full"
    jobs = [
        {"title": f"Analyst {index}", "job_url": f"https://example.com/invalid-typed-{index}"}
        for index in range(3)
    ]
    _create_normalized_run_with_jobs(run_id, jobs)
    _create_normalized_run_with_jobs(fallback_run_id, jobs)
    timestamp = datetime.datetime(2026, 12, 15, 12, tzinfo=datetime.timezone.utc)
    summary = {
        "total_jobs": len(jobs),
        "completed_stages": ["enrichment", "screening"],
        "stage_transition_artifacts": {"stages": {"screening": {"status": "completed"}}},
        "export_results": [
            {
                "job_url": job["job_url"],
                "job_outcome": {
                    "job_key": f"input:{index}",
                    "stage": "screening",
                    "outcome": "accepted",
                },
            }
            for index, job in enumerate(jobs)
        ],
        "stage_record_deltas": [{
            "schema_version": "stage_record_delta.v1",
            "stage_id": "screening",
            "complete": True,
            "record_count": 1,
            "affected_run_job_ids": ["job-from-another-run"],
            "records": [{
                "run_job_id": "job-from-another-run",
                "stage_id": "screening",
                "status": "rejected",
                "outcome_code": "rejected",
                "reason_code": "invalid_identity",
                "evidence": {},
            }],
        }],
    }
    invalid_delta_result = sqlite_store.commit_run_lifecycle_transition(
        run_id,
        status=RunStatus.RUNNING,
        snapshot_summary=summary,
        snapshot_stage_delta=True,
        snapshot_status=RunStatus.RUNNING,
        snapshot_at=timestamp,
    )
    assert invalid_delta_result["persistence_status"] == "persisted"
    sqlite_store.persist_pipeline_snapshot(
        fallback_run_id,
        {key: value for key, value in summary.items() if key != "stage_record_deltas"},
        run_status=RunStatus.RUNNING,
        snapshot_at=timestamp,
    )

    def projected_rows(target_run_id: str) -> list[tuple[object, ...]]:
        with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
            return [tuple(row) for row in conn.execute(
                """SELECT j.source_index, r.status, r.outcome_code, r.reason_code
                   FROM run_jobs j JOIN run_job_stage_results r USING (run_job_id)
                   WHERE j.run_id=? AND r.stage_id='screening' ORDER BY j.source_index""",
                (target_run_id,),
            ).fetchall()]

    assert projected_rows(run_id) == projected_rows(fallback_run_id)


def test_typed_stage_delta_with_inconsistent_projection_uses_full_snapshot() -> None:
    run_id = "run-typed-stage-delta-inconsistent"
    fallback_run_id = "run-typed-stage-delta-inconsistent-full"
    jobs = [
        {"title": f"Analyst {index}", "job_url": f"https://example.com/inconsistent-typed-{index}"}
        for index in range(2)
    ]
    run_job_ids = _create_normalized_run_with_jobs(run_id, jobs)
    _create_normalized_run_with_jobs(fallback_run_id, jobs)
    timestamp = datetime.datetime(2026, 12, 15, 12, tzinfo=datetime.timezone.utc)

    def summary(rejected_index: int | None) -> dict[str, object]:
        return {
            "total_jobs": len(jobs),
            "completed_stages": ["enrichment", "screening"],
            "stage_transition_artifacts": {"stages": {"screening": {"status": "completed"}}},
            "export_results": [
                {
                    "job_url": job["job_url"],
                    "job_outcome": {
                        "job_key": f"input:{index}",
                        "stage": "screening",
                        "outcome": "rejected" if rejected_index == index else "accepted",
                        "reason_code": "policy_rejected" if rejected_index == index else None,
                    },
                }
                for index, job in enumerate(jobs)
            ],
        }

    for target_run_id in (run_id, fallback_run_id):
        sqlite_store.persist_pipeline_snapshot(
            target_run_id,
            summary(None),
            run_status=RunStatus.RUNNING,
            snapshot_at=timestamp,
        )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            "DELETE FROM run_job_result_contributions WHERE run_job_id=?",
            (run_job_ids[1],),
        )

    delta_summary = summary(0)
    delta_summary["stage_record_deltas"] = [{
        "schema_version": "stage_record_delta.v1",
        "stage_id": "screening",
        "complete": True,
        "record_count": 1,
        "affected_run_job_ids": [run_job_ids[0]],
        "records": [{
            "run_job_id": run_job_ids[0],
            "stage_id": "screening",
            "status": "rejected",
            "outcome_code": "rejected",
            "reason_code": "policy_rejected",
            "evidence": {"reasons": ["policy_rejected"]},
        }],
    }]
    result = sqlite_store.commit_run_lifecycle_transition(
        run_id,
        status=RunStatus.RUNNING,
        snapshot_summary=delta_summary,
        snapshot_stage_delta=True,
        snapshot_status=RunStatus.RUNNING,
        snapshot_at=timestamp + datetime.timedelta(minutes=1),
    )
    assert result["persistence_status"] == "persisted"
    sqlite_store.persist_pipeline_snapshot(
        fallback_run_id,
        summary(0),
        run_status=RunStatus.RUNNING,
        snapshot_at=timestamp + datetime.timedelta(minutes=1),
    )

    def projection(target_run_id: str) -> tuple[list[tuple[object, ...]], str, int]:
        with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
            rows = conn.execute(
                """SELECT j.source_index, r.status, r.outcome_code, r.reason_code
                   FROM run_jobs j JOIN run_job_stage_results r USING (run_job_id)
                   WHERE j.run_id=? AND r.stage_id='screening' ORDER BY j.source_index""",
                (target_run_id,),
            ).fetchall()
            totals = conn.execute(
                "SELECT stage_totals_json FROM run_job_result_aggregates WHERE run_id=?",
                (target_run_id,),
            ).fetchone()[0]
            contributions = conn.execute(
                "SELECT COUNT(*) FROM run_job_result_contributions WHERE run_id=?",
                (target_run_id,),
            ).fetchone()[0]
        return [tuple(row) for row in rows], str(totals), int(contributions)

    assert projection(run_id) == projection(fallback_run_id)
    assert projection(run_id)[2] == len(jobs)


def test_sparse_stage_delta_without_summary_total_preserves_full_run_total() -> None:
    run_id = "run-sparse-stage-delta-total"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": f"Analyst {index}", "job_url": f"https://example.com/total-{index}"}
         for index in range(5)],
    )
    summary = {
        "completed_stages": [],
        "stage_transition_artifacts": {"stages": {}},
        "export_results": [{
            "job_url": "https://example.com/total-3",
            "job_outcome": {
                "job_key": "input:3",
                "stage": "ranking",
                "outcome": "accepted",
                "reason_code": "eligible",
            },
        }],
    }

    sqlite_store.persist_pipeline_snapshot(
        run_id,
        summary,
        run_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc),
        stage_delta=True,
    )

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        persisted_total = conn.execute(
            "SELECT total_jobs FROM pipeline_runs WHERE run_id=?", (run_id,)
        ).fetchone()[0]
    assert persisted_total == 5


def test_full_snapshot_cancellation_replay_preserves_result_revision() -> None:
    run_id = "run-full-snapshot-cancel-replay"
    _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "Analyst", "job_url": "https://example.com/cancel-1"},
            {"title": "Engineer", "job_url": "https://example.com/cancel-2"},
        ],
    )
    now = datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc)
    summary = {"total_jobs": 2, "completed_stages": [], "export_results": []}
    sqlite_store.persist_pipeline_snapshot(
        run_id, summary, run_status=RunStatus.CANCELLED, snapshot_at=now
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        first_revision = conn.execute(
            "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run_id,)
        ).fetchone()[0]
    sqlite_store.persist_pipeline_snapshot(
        run_id, summary, run_status=RunStatus.CANCELLED, snapshot_at=now
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        cancelled_count = conn.execute(
            "SELECT COUNT(*) FROM run_job_stage_results r JOIN run_jobs j ON j.run_job_id=r.run_job_id "
            "WHERE j.run_id=? AND r.status='skipped' AND r.outcome_code='run_cancelled'",
            (run_id,),
        ).fetchone()[0]
        revision = conn.execute(
            "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run_id,)
        ).fetchone()[0]
        contributions = conn.execute(
            "SELECT COUNT(*) FROM run_job_result_contributions WHERE run_id=?", (run_id,)
        ).fetchone()[0]
    assert cancelled_count > 0
    assert contributions == 2
    assert revision == first_revision


def test_full_snapshot_transition_retries_atomically_and_resumes() -> None:
    run_id = "run-full-snapshot-transition-retry"
    _create_normalized_run_with_jobs(
        run_id, [{"title": "Analyst", "job_url": "https://example.com/retry"}]
    )
    summary = {
        "total_jobs": 1,
        "completed_stages": [],
        "export_results": [{
            "job_url": "https://example.com/retry",
            "job_outcome": {
                "job_key": "input:0",
                "stage": "ranking",
                "outcome": "passed",
            },
        }],
    }
    checkpoint = {
        "checkpoint_status": "queued_for_continue",
        "next_stage": "ranking",
        "last_completed_stage": "shortlist",
        "completed_stages": ["enrich", "shortlist"],
        "checkpoint_payload_json": json.dumps({"remaining_ids": ["job-0"]}),
    }
    transition = {
        "status": RunStatus.AWAITING_CONTINUE,
        "snapshot_summary": summary,
        "snapshot_stage_delta": False,
        "snapshot_status": RunStatus.AWAITING_CONTINUE,
        "snapshot_at": datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc),
        "checkpoint": checkpoint,
    }

    with patch(
        "fitcv_cp.sqlite_store._apply_run_status_in_conn",
        side_effect=RuntimeError("simulated interruption before commit"),
    ), pytest.raises(RuntimeError, match="simulated interruption"):
        sqlite_store.commit_run_lifecycle_transition(run_id, **transition)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM run_job_stage_results WHERE run_job_id IN "
            "(SELECT run_job_id FROM run_jobs WHERE run_id=?)", (run_id,)
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT backend_status FROM pipeline_runs WHERE run_id=?", (run_id,)
        ).fetchone()[0] != RunStatus.AWAITING_CONTINUE.value

    sqlite_store.commit_run_lifecycle_transition(run_id, **transition)
    revision_after_retry = sqlite_store.get_run(run_id).job_result_revision
    sqlite_store.commit_run_lifecycle_transition(run_id, **transition)
    assert sqlite_store.get_run(run_id).job_result_revision == revision_after_retry

    sqlite_store.commit_run_lifecycle_transition(
        run_id,
        status=RunStatus.RUNNING,
        checkpoint={
            "checkpoint_status": None,
            "next_stage": "ranking",
            "last_completed_stage": "shortlist",
            "completed_stages": ["enrich", "shortlist"],
            "checkpoint_payload_json": None,
        },
    )
    resumed = sqlite_store.get_run(run_id)
    assert resumed is not None
    assert resumed.status is RunStatus.RUNNING
    assert resumed.checkpoint_status is None


def test_lifecycle_snapshot_preparation_finishes_before_opening_writer_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = "run-snapshot-prepared-before-connection"
    _create_normalized_run_with_jobs(run_id, [{"title": "Analyst", "job_url": "https://example.com/prep"}])
    summary = {
        "total_jobs": 1,
        "completed_stages": [],
        "export_results": [{
            "job_outcome": {"job_key": "input:0", "stage": "ranking", "outcome": "passed"},
        }],
    }
    expected_revision = sqlite_store.get_run(run_id).row_revision
    preparation_finished = False
    original_prepare = sqlite_store._prepare_pipeline_snapshot
    original_connection = sqlite_store._sqlite_connection
    connection_entry_states: list[bool] = []

    def prepare(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal preparation_finished
        result = original_prepare(*args, **kwargs)
        preparation_finished = True
        return result

    @contextlib.contextmanager
    def track_connection(path: Path, *, read_only: bool = False) -> Any:
        connection_entry_states.append(preparation_finished)
        with original_connection(path, read_only=read_only) as conn:
            yield conn

    monkeypatch.setattr(sqlite_store, "_prepare_pipeline_snapshot", prepare)
    monkeypatch.setattr(sqlite_store, "_sqlite_connection", track_connection)
    result = sqlite_store.commit_run_lifecycle_transition(
        run_id,
        status=RunStatus.RUNNING,
        expected_row_revision=expected_revision,
        snapshot_summary=summary,
        snapshot_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 12, 14, tzinfo=datetime.timezone.utc),
    )

    assert result["persistence_status"] == "persisted"
    assert connection_entry_states == [True]
    committed_revision = sqlite_store.get_run(run_id).row_revision
    stale_result = sqlite_store.commit_run_lifecycle_transition(
        run_id,
        status=RunStatus.RUNNING,
        expected_row_revision=expected_revision,
        snapshot_summary=summary,
        snapshot_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 12, 14, tzinfo=datetime.timezone.utc),
    )
    assert stale_result["degradation_reason"] == "run_revision_conflict"
    assert sqlite_store.get_run(run_id).row_revision == committed_revision


def test_lifecycle_transition_is_fenced_by_current_attempt_owner() -> None:
    run_id = "run-lifecycle-owner-fence"
    _insert_run(_make_run(run_id))
    first = sqlite_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="attempt-old",
        owner_token="token-old",
        worker_id="worker-old",
        worker_pid=1,
        lease_seconds=60,
    )
    assert first["claimed"] is True
    abandoned = sqlite_store.reconcile_abandon_run_attempt(
        run_id=run_id,
        attempt_id="attempt-old",
        require_expired=False,
    )
    assert abandoned["transitioned"] is True
    second = sqlite_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="attempt-new",
        owner_token="token-new",
        worker_id="worker-new",
        worker_pid=2,
        lease_seconds=60,
    )
    assert second["claimed"] is True

    stale_owner_result = sqlite_store.commit_run_lifecycle_transition(
        run_id,
        status=RunStatus.SUCCEEDED,
        expected_attempt_id="attempt-old",
        expected_owner_token="token-old",
    )

    assert stale_owner_result["persistence_status"] == "degraded"
    assert stale_owner_result["degradation_reason"] == "attempt_ownership_lost"
    assert sqlite_store.get_run(run_id).status is RunStatus.QUEUED

    current_owner_result = sqlite_store.commit_run_lifecycle_transition(
        run_id,
        status=RunStatus.SUCCEEDED,
        expected_attempt_id="attempt-new",
        expected_owner_token="token-new",
    )

    assert current_owner_result["persistence_status"] == "persisted"
    assert sqlite_store.get_run(run_id).status is RunStatus.SUCCEEDED


def test_run_cancellation_state_reads_only_requested_timestamp() -> None:
    run = _make_run("run-summary-cancel-state")
    run.status = RunStatus.CANCELLING
    run.cancel_requested_at = datetime.datetime(2026, 12, 15, tzinfo=datetime.timezone.utc)
    _insert_run(run)

    state = sqlite_store.get_run_cancellation_state(run.run_id)

    assert state == {"cancel_requested_at": run.cancel_requested_at.isoformat()}


def test_cv_determinism_projection_avoids_full_run_hydration() -> None:
    prior = _make_run("run-determinism-prior")
    prior.cv_generation_debug_json = json.dumps({"debug_records": [{"status": "accepted"}]})
    prior.effective_settings_json = json.dumps({"unused": "x" * 10000})
    _insert_run(prior)

    with patch(
        "fitcv_cp.sqlite_store._normalized_run_from_row",
        side_effect=AssertionError("full PipelineRun hydration was used"),
    ):
        rows = sqlite_store.list_run_cv_generation_debug_snapshots(
            exclude_run_id="run-determinism-current"
        )

    assert rows == [{
        "run_id": prior.run_id,
        "cv_generation_debug_json": prior.cv_generation_debug_json,
    }]


def test_persist_direct_generation_snapshot_reconciles_disjoint_job_outcomes() -> None:
    run_id = "run-direct-generation-outcomes"
    run_job_ids = _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": f"Analyst {index}", "job_url": f"https://example.com/direct/{index}"}
            for index in range(4)
        ],
    )
    statuses = ["accepted", "rejected", "held", "skipped"]
    summary = {
        "total_jobs": len(run_job_ids),
        "stage_transition_artifacts": {
            "stages": {
                "cv_generation": {"status": "completed", "output_counts": {}}
            }
        },
        "export_results": [
            {
                "job_outcome": {
                    "job_key": f"input:{index}",
                    "stage": "cv-generation",
                    "outcome": status,
                    "reason_code": status,
                }
            }
            for index, status in enumerate(statuses)
        ],
    }

    sqlite_store.persist_pipeline_snapshot(
        run_id,
        summary,
        run_status=RunStatus.SUCCEEDED,
        snapshot_at=datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc),
    )

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        counters = conn.execute(
            "SELECT passed_count, rejected_count, review_required_count, skipped_count "
            "FROM run_stage_executions WHERE run_id=? AND stage_id='cv-generation'",
            (run_id,),
        ).fetchone()
        analysis_rows = conn.execute(
            "SELECT COUNT(*) FROM run_job_stage_results WHERE run_job_id IN "
            "(SELECT run_job_id FROM run_jobs WHERE run_id=?) AND stage_id='cv-analysis'",
            (run_id,),
        ).fetchone()[0]
        outcomes = conn.execute(
            "SELECT status, COUNT(*) FROM run_job_stage_results WHERE run_job_id IN "
            "(SELECT run_job_id FROM run_jobs WHERE run_id=?) AND stage_id='cv-generation' "
            "GROUP BY status",
            (run_id,),
        ).fetchall()

    assert tuple(counters) == (1, 1, 1, 1)
    assert analysis_rows == 0
    assert {status: count for status, count in outcomes} == {
        "generated": 1,
        "rejected": 1,
        "review_required": 1,
        "skipped": 1,
    }


def test_persist_pipeline_snapshot_projects_experience_evidence_summary() -> None:
    run_job_id = _create_normalized_run_with_jobs(
        "run-experience-summary",
        [{"title": "Analyst", "job_url": "https://example.com/experience"}],
    )[0]
    summary = {
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 0,
        "export_results": [
            {
                "job_url": "https://example.com/experience",
                "cv_analysis": {
                    "fit_classification": "stretch",
                    "ranking_fit_label": "skip",
                    "experience_evidence_summary": {
                        "mode": "loose",
                        "gaps": [{"requirement": "commercial experience"}],
                    },
                },
                "job_outcome": {
                    "job_key": "input:0",
                    "stage": "cv-generation",
                    "outcome": "accepted",
                    "reason_code": "ready_for_generation",
                    "evidence_ref": {"artifact": "cv-analysis.json"},
                },
            }
        ],
    }

    sqlite_store.persist_pipeline_snapshot(
        "run-experience-summary",
        summary,
        run_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc),
    )

    hydrated = sqlite_store.get_run_job("run-experience-summary", run_job_id)
    assert hydrated is not None
    assert hydrated["evidence"]["recommendation"] == "stretch"
    assert hydrated["evidence"]["ranking_fit_label"] == "skip"
    assert hydrated["evidence"]["experience_evidence_summary"]["mode"] == "loose"


def test_insert_run_with_snapshot_creates_atomic_normalized_bundle() -> None:
    run = _make_run("run-trigger-bundle")
    run.jobs_input_json = json.dumps(
        [{"title": "One", "job_url": "https://example.com/one"}]
    )
    run.jobs_input_manifest_json = json.dumps({"source_filenames": ["jobs.json"]})
    run.candidate_profile_json = json.dumps({"name": "Candidate"})
    run.candidate_profile_source = "candidate-product-data"
    run.effective_settings_json = json.dumps({"pipeline": {"final_top_n": 10}})

    _insert_run(run)

    detail = sqlite_store.get_run_detail(run.run_id)
    assert detail is not None
    assert detail["input"]["record_count"] == 1
    assert len(detail["stages"]) == 5
    assert sqlite_store.query_run_jobs(run.run_id)["total"] == 1


def test_insert_run_rejects_empty_snapshot_without_creating_run() -> None:
    run = _make_run("run-empty")
    run.jobs_input_json = "[]"
    run.candidate_profile_json = "{}"
    run.effective_settings_json = "{}"

    with pytest.raises(ValueError, match="jobs_input_empty"):
        _insert_run(run)

    assert sqlite_store.get_run(run.run_id) is None


def test_persist_pipeline_snapshot_maps_stage_aliases_and_job_outcomes() -> None:
    run_job_id = _create_normalized_run_with_jobs(
        "run-snapshot", [{"title": "Analyst", "job_url": "https://example.com/1"}]
    )[0]
    summary = {
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 0,
        "completed_stages": ["normalize", "enrich", "rule_filter", "shortlist"],
        "last_completed_stage": "shortlist",
        "stage_transition_artifacts": {
            "stages": {
                "enrich": {"status": "completed", "output_counts": {"enriched_jobs": 1}},
                "rule_filter": {"status": "completed", "output_counts": {"passed": 1}},
                "shortlist": {"status": "completed", "output_counts": {"shortlisted": 1}},
            }
        },
        "export_results": [
            {
                "job_url": "https://example.com/1",
                "job_outcome": {
                    "job_key": "input:0",
                    "stage": "ranking",
                    "outcome": "skipped",
                    "reason_code": "not_selected_in_final_ranking",
                    "evidence_ref": {"artifact": "ranking.json"},
                },
            }
        ],
    }

    sqlite_store.persist_pipeline_snapshot(
        "run-snapshot",
        summary,
        run_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc),
    )

    stages = {row["stage_id"]: row for row in sqlite_store.list_run_stages("run-snapshot")}
    assert stages["enrichment"]["status"] == "succeeded"
    assert stages["screening"]["status"] == "succeeded"
    assert stages["shortlisting"]["status"] == "succeeded"
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        rows = conn.execute(
            "SELECT stage_id, status FROM run_job_stage_results WHERE run_job_id=? ORDER BY stage_id",
            (run_job_id,),
        ).fetchall()
    assert ("ranking", "skipped") in rows


def test_create_candidate_profile_edit_attempt_routes_to_baseline_review(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    ready, _ = _candidate_profile_ready_to_confirm(database_path)
    confirmation = sqlite_store.get_candidate_profile_confirmation(
        ready["attempt_id"], database_path=database_path
    )
    assert confirmation is not None
    profile = sqlite_store.confirm_candidate_profile_creation_attempt(
        ready["attempt_id"],
        expected_revision=ready["revision"],
        expected_baseline_fingerprint=confirmation["approval_fingerprints"]["baseline"],
        expected_derived_fingerprint=confirmation["approval_fingerprints"]["derived"],
        expected_confirmation_fingerprint=confirmation["fingerprint"],
        idempotency_key="confirm-for-edit-test",
        database_path=database_path,
    )
    assert profile["lifecycle"] == "active"
    profile_id = profile["profile_id"]
    assert sqlite_store.get_candidate_profile_detail(profile_id, database_path=database_path)["lifecycle"] == "active"

    edit_attempt = sqlite_store.create_candidate_profile_edit_attempt(
        profile_id,
        idempotency_key="edit-key-1",
        database_path=database_path,
    )

    editing_profile = sqlite_store.get_candidate_profile_detail(profile_id, database_path=database_path)
    assert editing_profile is not None
    assert editing_profile["lifecycle"] == "archived"
    assert editing_profile["revision"] == profile["revision"] + 1

    assert edit_attempt["creation_status"] == "base_review"
    assert edit_attempt["next_action"] == "review_baseline"
    assert edit_attempt["capabilities"]["review_baseline"] is True
    assert edit_attempt["capabilities"]["approve_baseline"] is True
    assert edit_attempt["capabilities"]["discard"] is True

    baseline_review = sqlite_store.get_candidate_profile_review(
        edit_attempt["attempt_id"], "baseline", database_path=database_path
    )
    assert baseline_review is not None
    assert baseline_review["stage"] == "baseline"
    assert edit_attempt["profile_name"] == profile["profile_name"]
    assert baseline_review["capabilities"]["patch"] is True
    assert baseline_review["capabilities"]["approve"] is True

    # Unchanged baseline promotes copied derived claims without starting LLM work.
    approved_base = sqlite_store.approve_candidate_profile_review(
        edit_attempt["attempt_id"],
        "baseline",
        expected_revision=edit_attempt["revision"],
        expected_fingerprint=edit_attempt["fingerprints"]["baseline_draft"],
        idempotency_key="approve-base-edit",
        database_path=database_path,
    )
    assert approved_base["creation_status"] == "derived_review"
    assert approved_base["next_action"] == "review_derived"
    assert approved_base["processing"]["stage"] is None
    derived_review = sqlite_store.get_candidate_profile_review(
        edit_attempt["attempt_id"], "derived", database_path=database_path
    )
    assert derived_review is not None
    assert derived_review["document"] == {
        key: profile["profile"]["canonical"][key]
        for key in ("skills", "role_families", "domain_tags", "responsibility_themes")
    }
    assert derived_review["document"]["skills"][0]["evidence_refs"]

    reopened_baseline = sqlite_store.patch_candidate_profile_review(
        edit_attempt["attempt_id"],
        "baseline",
        expected_revision=approved_base["revision"],
        operations=[{"operation": "replace", "path": "/headline", "value": "Reopened headline"}],
        idempotency_key="patch-baseline-after-derived",
        database_path=database_path,
    )
    assert reopened_baseline["capabilities"]["approve"] is True
    assert reopened_baseline["document"]["headline"] == "Reopened headline"
    assert reopened_baseline["stage"] == "baseline"
    reapproved_base = sqlite_store.approve_candidate_profile_review(
        edit_attempt["attempt_id"],
        "baseline",
        expected_revision=reopened_baseline["revision"],
        expected_fingerprint=reopened_baseline["fingerprint"],
        idempotency_key="approve-baseline-after-derived",
        database_path=database_path,
    )
    assert reapproved_base["creation_status"] == "derived_review"

    reapproved_derived_review = sqlite_store.get_candidate_profile_review(
        edit_attempt["attempt_id"], "derived", database_path=database_path
    )
    assert reapproved_derived_review is not None
    approved_derived = sqlite_store.approve_candidate_profile_review(
        edit_attempt["attempt_id"],
        "derived",
        expected_revision=reapproved_base["revision"],
        expected_fingerprint=reapproved_derived_review["fingerprint"],
        expected_baseline_fingerprint=reapproved_base["fingerprints"]["approved_baseline"],
        idempotency_key="approve-derived-before-reopen",
        database_path=database_path,
    )

    reopened_derived = sqlite_store.patch_candidate_profile_review(
        edit_attempt["attempt_id"],
        "derived",
        expected_revision=approved_derived["revision"],
        operations=[
            {
                "operation": "replace",
                "path": f"/skills/{reapproved_derived_review['document']['skills'][0]['id']}/name",
                "value": "Python 3",
            }
        ],
        idempotency_key="patch-derived-after-confirm-ready",
        database_path=database_path,
    )
    assert reopened_derived["capabilities"]["approve"] is True
    assert reopened_derived["stage"] == "derived"

    discarded = sqlite_store.discard_candidate_profile_creation_attempt(
        edit_attempt["attempt_id"],
        expected_revision=reopened_derived["revision"],
        idempotency_key="discard-edit-1",
        database_path=database_path,
    )
    assert discarded == {"attempt_id": edit_attempt["attempt_id"], "discarded": True}
    restored_profile = sqlite_store.get_candidate_profile_detail(profile_id, database_path=database_path)
    assert restored_profile is not None
    assert restored_profile["lifecycle"] == "active"
    assert restored_profile["revision"] == editing_profile["revision"] + 1

    # Changed baseline reuses copied derived claims and evidence by default.
    changed_edit = sqlite_store.create_candidate_profile_edit_attempt(
        profile_id,
        idempotency_key="edit-key-2",
        database_path=database_path,
    )
    changed_baseline = sqlite_store.patch_candidate_profile_review(
        changed_edit["attempt_id"],
        "baseline",
        expected_revision=changed_edit["revision"],
        operations=[{"operation": "replace", "path": "/headline", "value": "Changed headline"}],
        idempotency_key="patch-edit-baseline",
        database_path=database_path,
    )
    changed_approval = sqlite_store.approve_candidate_profile_review(
        changed_edit["attempt_id"],
        "baseline",
        expected_revision=changed_baseline["revision"],
        expected_fingerprint=changed_baseline["fingerprint"],
        idempotency_key="approve-changed-edit",
        database_path=database_path,
    )
    assert changed_approval["creation_status"] == "derived_review"
    assert changed_approval["next_action"] == "review_derived"
    assert changed_approval["processing"]["stage"] is None
    changed_derived = sqlite_store.get_candidate_profile_review(
        changed_edit["attempt_id"], "derived", database_path=database_path
    )
    assert changed_derived is not None
    assert changed_derived["document"] == derived_review["document"]
    assert changed_derived["document"]["skills"][0]["evidence_refs"]

    sqlite_store.discard_candidate_profile_creation_attempt(
        changed_edit["attempt_id"],
        expected_revision=changed_approval["revision"],
        idempotency_key="discard-edit-2",
        database_path=database_path,
    )

    regenerated_edit = sqlite_store.create_candidate_profile_edit_attempt(
        profile_id,
        idempotency_key="edit-key-3",
        database_path=database_path,
    )
    regenerated_baseline = sqlite_store.patch_candidate_profile_review(
        regenerated_edit["attempt_id"],
        "baseline",
        expected_revision=regenerated_edit["revision"],
        operations=[{"operation": "replace", "path": "/headline", "value": "Regenerate headline"}],
        idempotency_key="patch-edit-baseline-2",
        database_path=database_path,
    )
    regenerated_approval = sqlite_store.approve_candidate_profile_review(
        regenerated_edit["attempt_id"],
        "baseline",
        expected_revision=regenerated_baseline["revision"],
        expected_fingerprint=regenerated_baseline["fingerprint"],
        derived_action="regenerate",
        idempotency_key="approve-regenerated-edit",
        database_path=database_path,
    )
    assert regenerated_approval["creation_status"] == "deriving"
    assert regenerated_approval["next_action"] == "wait"
    assert regenerated_approval["processing"]["stage"] == "derived_claims"


def test_default_candidate_profile_edit_discard_restores_default(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    ready, _ = _candidate_profile_ready_to_confirm(database_path)
    confirmation = sqlite_store.get_candidate_profile_confirmation(
        ready["attempt_id"], database_path=database_path
    )
    assert confirmation is not None
    profile = sqlite_store.confirm_candidate_profile_creation_attempt(
        ready["attempt_id"],
        expected_revision=ready["revision"],
        expected_baseline_fingerprint=confirmation["approval_fingerprints"]["baseline"],
        expected_derived_fingerprint=confirmation["approval_fingerprints"]["derived"],
        expected_confirmation_fingerprint=confirmation["fingerprint"],
        idempotency_key="confirm-default-edit",
        database_path=database_path,
    )
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            "UPDATE candidate_profiles SET is_default=1 WHERE candidate_profile_id=?",
            (profile["profile_id"],),
        )
        conn.commit()

    edit_attempt = sqlite_store.create_candidate_profile_edit_attempt(
        profile["profile_id"], idempotency_key="edit-default", database_path=database_path
    )
    archived = sqlite_store.get_candidate_profile_detail(profile["profile_id"], database_path=database_path)
    assert archived is not None and archived["lifecycle"] == "archived"
    with sqlite3.connect(database_path) as conn:
        assert conn.execute(
            "SELECT is_default FROM candidate_profiles WHERE candidate_profile_id=?",
            (profile["profile_id"],),
        ).fetchone()[0] == 0

    sqlite_store.discard_candidate_profile_creation_attempt(
        edit_attempt["attempt_id"],
        expected_revision=edit_attempt["revision"],
        idempotency_key="discard-default-edit",
        database_path=database_path,
    )
    restored = sqlite_store.get_candidate_profile_detail(profile["profile_id"], database_path=database_path)
    assert restored is not None
    assert restored["lifecycle"] == "active"
    with sqlite3.connect(database_path) as conn:
        assert conn.execute(
            "SELECT is_default FROM candidate_profiles WHERE candidate_profile_id=?",
            (profile["profile_id"],),
        ).fetchone()[0] == 1


def test_candidate_profile_derived_confidence_edit_can_be_approved(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    ready, baseline = _candidate_profile_ready_to_confirm(database_path)
    edited = sqlite_store.patch_candidate_profile_review(
        ready["attempt_id"],
        "derived",
        expected_revision=ready["revision"],
        operations=[
            {"operation": "replace", "path": "/skills/skill_python/confidence", "value": 0.75}
        ],
        idempotency_key="patch-derived-confidence",
        database_path=database_path,
    )
    approved = sqlite_store.approve_candidate_profile_review(
        ready["attempt_id"],
        "derived",
        expected_revision=edited["revision"],
        expected_fingerprint=edited["fingerprint"],
        expected_baseline_fingerprint=baseline["fingerprint"],
        idempotency_key="approve-derived-confidence",
        database_path=database_path,
    )
    assert approved["creation_status"] == "ready_to_confirm"


def test_candidate_profile_derived_add_remove_skill_can_be_approved(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    ready, baseline = _candidate_profile_ready_to_confirm(database_path)
    added = sqlite_store.patch_candidate_profile_review(
        ready["attempt_id"],
        "derived",
        expected_revision=ready["revision"],
        operations=[
            {
                "operation": "add",
                "path": "/skills",
                "value": {
                    "id": "skill_added",
                    "name": "Temporary skill",
                    "confidence": 0.5,
                    "evidence_refs": ["doc_cv_1"],
                    "support_status": "supported",
                    "origin": "manual",
                },
            }
        ],
        idempotency_key="patch-derived-add-skill",
        database_path=database_path,
    )
    removed = sqlite_store.patch_candidate_profile_review(
        ready["attempt_id"],
        "derived",
        expected_revision=added["revision"],
        operations=[{"operation": "remove", "path": "/skills/skill_added"}],
        idempotency_key="patch-derived-remove-skill",
        database_path=database_path,
    )
    approved = sqlite_store.approve_candidate_profile_review(
        ready["attempt_id"],
        "derived",
        expected_revision=removed["revision"],
        expected_fingerprint=removed["fingerprint"],
        expected_baseline_fingerprint=baseline["fingerprint"],
        idempotency_key="approve-derived-add-remove-skill",
        database_path=database_path,
    )
    assert approved["creation_status"] == "ready_to_confirm"


def test_candidate_profile_independent_drafts_can_be_reviewed_and_approved(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"

    first, _ = _candidate_profile_ready_to_confirm(database_path, idempotency_prefix="first-")
    second, _ = _candidate_profile_ready_to_confirm(database_path, idempotency_prefix="second-")

    assert first["attempt_id"] != second["attempt_id"]
    assert first["creation_status"] == second["creation_status"] == "ready_to_confirm"
    assert first["fingerprints"]["approved_baseline"] == second["fingerprints"]["approved_baseline"]
    assert first["fingerprints"]["approved_derived"] == second["fingerprints"]["approved_derived"]


@pytest.mark.parametrize(
    ("date_range", "expected"),
    [("today", "2026-09-13T22:00:00+00:00"), ("24h", "2026-09-13T12:30:00+00:00"),
     ("7d", "2026-09-07T12:30:00+00:00"), ("30d", "2026-08-15T12:30:00+00:00")],
)
def test_date_range_start_boundaries(date_range: str, expected: str) -> None:
    now = datetime.datetime(2026, 9, 14, 12, 30, tzinfo=datetime.timezone.utc)

    assert sqlite_store.date_range_start(date_range, "Europe/Berlin", now=now) == expected


def test_date_range_invalid_timezone_falls_back_to_utc() -> None:
    now = datetime.datetime(2026, 9, 14, 12, 30, tzinfo=datetime.timezone.utc)

    assert sqlite_store.date_range_start("today", "not/a-timezone", now=now) == "2026-09-14T00:00:00+00:00"


def test_query_runs_filters_before_pagination_and_all_preserves_rows() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    recent = _make_run("run-date-recent")
    old = _make_run("run-date-old")
    _insert_run(recent)
    _insert_run(old)
    with sqlite_store._sqlite_connection(Path(os.environ["FITCV_CP_SQLITE_PATH"])) as conn:
        conn.execute("UPDATE pipeline_runs SET created_at=? WHERE run_id=?", ((now - datetime.timedelta(hours=1)).isoformat(), recent.run_id))
        conn.execute("UPDATE pipeline_runs SET created_at=? WHERE run_id=?", ((now - datetime.timedelta(days=2)).isoformat(), old.run_id))
        conn.commit()

    filtered = sqlite_store.query_runs(view="all", date_range="24h", page=1, page_size=10)
    complete = sqlite_store.query_runs(view="all", date_range="all", page=1, page_size=10)

    assert filtered["total"] == 1
    assert [item["run_id"] for item in filtered["items"]] == [recent.run_id]
    assert complete["total"] == 2


def _cv_generation_artifact_row(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "artifact_id": "artifact-1",
        "run_id": "run-cv",
        "run_job_id": "job-cv",
        "job_url": "https://example.test/job",
        "attempt_id": "attempt-1",
        "attempt_number": 1,
        "attempt_kind": "initial",
        "artifact_type": "markdown",
        "artifact_status": "produced",
        "artifact_path": str(tmp_path / "attempt-001.md"),
        "byte_length": 12,
        "content_checksum": hashlib.sha256(b"hello world!").hexdigest(),
        "validation": {"valid": False},
        "render": None,
        "diagnostics": ["validation_failed"],
        "idempotency_key": "run-cv:job-cv:attempt-1:markdown",
    }
    row.update(overrides)
    return row


def test_cv_generation_artifact_schema_and_metadata_only_storage(tmp_path: Path) -> None:
    database_path = tmp_path / "artifacts.sqlite3"
    with sqlite3.connect(database_path) as conn:
        sqlite_store._configure_sqlite_connection(conn)
        sqlite_store._ensure_control_plane_schema(conn)

    row = _cv_generation_artifact_row(tmp_path)
    row["render"] = {
        "render_status": "pass",
        "result_phase": "visibility",
        "renderer_status": "rendered",
        "renderer_contract_version": "fitcv_native_render_v1",
        "page_count": 1,
        "page_fit_status": "pass",
        "native_page_geometry": "A4",
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
        "external_release_status": "pass",
        "record_visibility_status": "pass",
        "artifact_checksum": "a" * 64,
        "content_sha256": "b" * 64,
        "artifact_pdf_id": "pdf-artifact-1",
        "render_proof_rejection_reason": "incomplete_proof",
        "artifact_pdf_path": r"C:\private\candidate.pdf",
        "error_message": "candidate private@example.com",
        "release_manifest": {"candidate": "private@example.com"},
    }
    saved = sqlite_store.insert_cv_generation_artifact(row, database_path=database_path)

    assert saved["artifact_id"] == "artifact-1"
    assert saved["validation"] == {"valid": False}
    assert saved["render"]["page_geometry"] == row["render"]["page_geometry"]
    assert saved["render"]["external_release_status"] == "pass"
    assert saved["render"]["record_visibility_status"] == "pass"
    assert saved["render"]["artifact_pdf_id"] == "pdf-artifact-1"
    assert saved["render"]["render_proof_rejection_reason"] == "incomplete_proof"
    assert saved["render"]["result_phase"] == "visibility"
    assert "artifact_pdf_path" not in saved["render"]
    assert "error_message" not in saved["render"]
    assert "release_manifest" not in saved["render"]
    assert "private@example.com" not in str(saved["render"])
    assert sqlite_store.get_cv_generation_artifact("artifact-1", database_path=database_path) == saved
    with sqlite3.connect(database_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(cv_generation_artifacts)")}
        assert "markdown_text" not in columns
        assert conn.execute("SELECT COUNT(*) FROM cv_generation_artifacts").fetchone()[0] == 1


def test_cv_generation_artifact_preserves_prose_visibility_failure_for_proof_verifier(tmp_path: Path) -> None:
    from fitcv_cp.run_artifact_contracts import verify_render_proof

    database_path = tmp_path / "prose-visibility.sqlite3"
    pdf_bytes = b"%PDF-1.7\nartifact fixture\n"
    render = {
        "renderer_contract_version": "mycvs_external_render_v1",
        "template_sha256": "a" * 64,
        "render_config_fingerprint": "b" * 64,
        "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
        "content_sha256": "c" * 64,
        "render_status": "fail",
        "page_count": 1,
        "page_fit_status": "pass",
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
        "external_release_status": "pass",
        "expected_text_status": "pass",
        "record_visibility_status": "pass",
        "prose_visibility_status": "fail",
    }
    saved = sqlite_store.insert_cv_generation_artifact(
        _cv_generation_artifact_row(tmp_path, render=render), database_path=database_path
    )

    assert saved["render"]["prose_visibility_status"] == "fail"
    verification = verify_render_proof(
        saved["render"], content_checksum="c" * 64, artifact_bytes=pdf_bytes
    )
    assert verification.verified is False
    assert verification.reason == "render_check_failed"
    advisory_only = verify_render_proof(
        {**saved["render"], "render_status": "pass"},
        content_checksum="c" * 64,
        artifact_bytes=pdf_bytes,
    )
    assert advisory_only.verified is True


def test_cv_generation_artifact_idempotent_replay_and_conflict(tmp_path: Path) -> None:
    database_path = tmp_path / "artifacts-idempotency.sqlite3"
    row = _cv_generation_artifact_row(tmp_path)
    first = sqlite_store.insert_cv_generation_artifact(row, database_path=database_path)
    replay = sqlite_store.insert_cv_generation_artifact(
        {**row, "artifact_id": "different-artifact"}, database_path=database_path
    )
    assert replay == first

    with pytest.raises(ValueError, match="cv_generation_artifact_conflict"):
        sqlite_store.insert_cv_generation_artifact(
            {**row, "artifact_path": str(tmp_path / "other.md")}, database_path=database_path
        )


def test_cv_generation_artifact_list_filters_by_run_and_job(tmp_path: Path) -> None:
    database_path = tmp_path / "artifacts-list.sqlite3"
    sqlite_store.insert_cv_generation_artifact(
        _cv_generation_artifact_row(tmp_path), database_path=database_path
    )
    sqlite_store.insert_cv_generation_artifact(
        _cv_generation_artifact_row(
            tmp_path,
            artifact_id="artifact-2",
            attempt_id="attempt-2",
            attempt_number=2,
            attempt_kind="repair",
            artifact_path=str(tmp_path / "attempt-002.md"),
            idempotency_key="run-cv:job-cv:attempt-2:markdown",
        ),
        database_path=database_path,
    )

    rows = sqlite_store.list_cv_generation_artifacts("run-cv", "job-cv", database_path=database_path)
    assert [row["attempt_number"] for row in rows] == [1, 2]

def test_cv_generation_provider_output_is_attempt_scoped_and_immutable(tmp_path: Path) -> None:
    database_path = tmp_path / "provider-output.sqlite3"
    row = {
        "attempt_id": "attempt-provider-1",
        "run_id": "run-cv",
        "run_job_id": "job-cv",
        "output_schema": "structured_cv_v1",
        "content_plan_fingerprint": "plan-1",
        "semantic_fingerprint": "semantic-1",
        "provider_output": {"sections": {"summary": {"text": "Grounded summary"}}},
        "lineage": {"attempt_number": 1},
    }
    saved = sqlite_store.insert_cv_generation_provider_output(row, database_path=database_path)
    assert sqlite_store.get_cv_generation_provider_output(
        "attempt-provider-1", database_path=database_path
    ) == saved
    assert sqlite_store.insert_cv_generation_provider_output(
        row, database_path=database_path
    ) == saved
    with pytest.raises(ValueError, match="cv_generation_provider_output_conflict"):
        sqlite_store.insert_cv_generation_provider_output(
            {**row, "provider_output": {"sections": {"summary": {"text": "Changed"}}}},
            database_path=database_path,
        )


def test_legacy_cv_workflow_drafts_without_inventory_remain_archivable(tmp_path: Path) -> None:
    from fitcv_cp.run_artifact_contracts import read_cv_workflow_draft_artifacts

    artifact_root = tmp_path / "artifacts"
    job_root = artifact_root / "live_run_run-legacy" / "cv" / "job-1"
    attempt = job_root / "prompt-first-workflow" / "drafts" / "fingerprint" / "attempt-1"
    attempt.mkdir(parents=True)
    (attempt / "round-001.md").write_bytes(b"# Retained draft\n")

    artifacts = read_cv_workflow_draft_artifacts(artifact_root, job_root)

    assert artifacts == [("drafts/fingerprint/attempt-1/round-001.md", b"# Retained draft\n")]


def test_schema_v8_migrates_to_v9_and_supports_not_validated_persistence_and_pdf_retry() -> None:
    run_job_id = _create_normalized_run_with_jobs("run-cv-v8-v9", [{"title": "CV Job"}])[0]
    database_path = Path(sqlite_store._local_sqlite_path())
    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        create_sql = str(connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='cv_versions'"
        ).fetchone()[0])
        v8_sql = create_sql.replace(
            "'review_required', 'not_validated', 'pdf_failed', 'validation_failed'",
            "'review_required', 'pdf_failed', 'validation_failed'",
        ).replace(
            "generation_status NOT IN ('generated', 'review_required', 'not_validated', 'pdf_failed')",
            "generation_status NOT IN ('generated', 'review_required', 'pdf_failed')",
        )
        v8_sql = v8_sql.replace("CREATE TABLE cv_versions", 'CREATE TABLE "cv_versions"', 1)
        connection.execute("DROP TABLE cv_versions")
        connection.execute(v8_sql)
        connection.execute("PRAGMA user_version = 8")
        connection.commit()
        connection.execute("PRAGMA foreign_keys = ON")
        sqlite_store._ensure_control_plane_schema(connection)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == sqlite_store.CONTROL_PLANE_SCHEMA_VERSION

    markdown = b"# Unvalidated Candidate\n\n## Summary\nGrounded draft.\n"
    markdown_sha = hashlib.sha256(markdown).hexdigest()
    sqlite_store.insert_cv_version_row({
        "version_id": "cv-not-validated-1",
        "run_job_id": run_job_id,
        "generation_status": "not_validated",
        "content_blob": markdown,
        "pdf_status": "failed",
        "pdf_error_code": "renderer_execution_failed",
        "quality_warnings_json": json.dumps({
            "application_requirements": ["Provide the requested certificate."],
            "application_informational_warnings": ["No degree grade recorded."],
            "application_requirement_assessments": [{"classification": "source_required_review", "message": "Provide the requested certificate."}],
            "last_attempt_failure": {"status": "generation_failed", "code": "proof_packet_too_large", "facts": {"prompt_bytes": 700000}},
            "termination_reason": "validator_technical_failure",
            "termination_context": {
                "reason": "validator_technical_failure",
                "rounds_completed": 3,
                "revision_budget": 3,
            },
        }),
    })

    job = sqlite_store.get_run_job("run-cv-v8-v9", run_job_id)
    assert job["current_cv_version_id"] == "cv-not-validated-1"
    assert job["capabilities"]["download_md"] is True
    assert job["capabilities"]["download_pdf"] is False
    assert job["capabilities"]["download_zip"] is True

    md_download = sqlite_store.get_cv_download("cv-not-validated-1")
    assert md_download is not None
    assert md_download["content"] == markdown
    assert md_download["filename"] == "cv-not-validated-1-not-validated.md"
    assert sqlite_store.get_cv_pdf_download("cv-not-validated-1") is None

    retry_ctx = sqlite_store.get_cv_pdf_retry_context("cv-not-validated-1")
    assert retry_ctx is not None
    assert retry_ctx["content"] == markdown
    assert retry_ctx["content_checksum"] == markdown_sha

    pdf = b"%PDF-1.7\nrecovered not validated\n%%EOF\n"
    identity = {
        "renderer_contract_version": "fitcv_native_render_v1",
        "template_sha256": "c" * 64,
        "render_config_fingerprint": "d" * 64,
    }
    proof = {
        **identity,
        "render_status": "pass",
        "renderer_status": "rendered",
        "page_count": 2,
        "page_fit_status": "fail",
        "artifact_checksum": hashlib.sha256(pdf).hexdigest(),
        "content_sha256": markdown_sha,
        "page_geometry": {"pages": 2, "width": 595.28, "height": 841.89, "rotation": 0},
    }
    updated = sqlite_store.attach_cv_pdf_retry(
        "cv-not-validated-1",
        content_checksum=markdown_sha,
        pdf_content=pdf,
        render_acceptance=proof,
        renderer_identity=identity,
    )
    assert updated["generation_status"] == "not_validated"
    assert updated["outcome_status"] == "not_validated"
    assert updated["pdf_status"] == "generated"
    assert updated["submission_clearance"] == "blocked"
    assert updated["quality_warnings"]["termination_reason"] == "validator_technical_failure"
    assert updated["quality_warnings"]["application_requirements"] == ["Provide the requested certificate."]
    assert updated["quality_warnings"]["application_informational_warnings"] == ["No degree grade recorded."]
    assert updated["quality_warnings"]["application_requirement_assessments"][0]["classification"] == "source_required_review"
    assert updated["quality_warnings"]["last_attempt_failure"]["facts"]["prompt_bytes"] == 700000
    pdf_download = sqlite_store.get_cv_pdf_download("cv-not-validated-1")
    assert pdf_download is not None
    assert pdf_download["content"] == pdf
    assert pdf_download["filename"].endswith("-not-validated.pdf")
    refreshed_job = sqlite_store.get_run_job("run-cv-v8-v9", run_job_id)
    assert refreshed_job["capabilities"]["download_pdf"] is True


def test_run_job_publishes_latest_usable_quality_after_a_later_failed_attempt() -> None:
    run_id = "run-latest-usable-cv"
    run_job_id = _create_normalized_run_with_jobs(run_id, [{"title": "CV Job"}])[0]
    older_markdown = b"# Previously validated CV\n"
    current_markdown = b"# Review required CV\n\n<!-- FITCV VALIDATION REPORT -->\n"
    sqlite_store.insert_cv_version_row({
        "version_id": "cv-older-validated",
        "run_job_id": run_job_id,
        "ordinal": 1,
        "generation_status": "generated",
        "content_blob": older_markdown,
    })
    sqlite_store.insert_cv_version_row({
        "version_id": "cv-current-review-required",
        "run_job_id": run_job_id,
        "ordinal": 2,
        "generation_status": "review_required",
        "content_blob": current_markdown,
        "pdf_status": "failed",
        "pdf_error_code": "renderer_execution_failed",
        "quality_warnings_json": json.dumps({
            "termination_reason": "budget_exhausted",
            "termination_context": {
                "reason": "budget_exhausted",
                "verdict": "REVISE",
                "rounds_completed": 3,
                "revision_budget": 3,
            },
        }),
    })

    current = sqlite_store.get_run_job(run_id, run_job_id)
    assert current["current_cv_version_id"] == "cv-current-review-required"
    assert current["latest_cv_generation_status"] == "review_required"
    assert current["content_quality"] == "review_required"
    assert current["termination_reason"] == "budget_exhausted"
    assert current["termination_context"]["revision_budget"] == 3
    assert current["pdf_status"] == "failed"
    assert current["capabilities"]["download_md"] is True
    assert current["capabilities"]["download_pdf"] is False

    sqlite_store.insert_cv_version_row({
        "version_id": "cv-later-failure",
        "run_job_id": run_job_id,
        "ordinal": 3,
        "generation_status": "generation_failed",
        "error_code": "composer_unavailable",
        "error_message": "Composer unavailable",
    })
    preserved = sqlite_store.get_run_job(run_id, run_job_id)
    assert preserved["current_cv_version_id"] == "cv-current-review-required"
    assert preserved["latest_cv_generation_status"] == "generation_failed"
    assert preserved["latest_cv_attempt_status"] == "generation_failed"
    assert preserved["content_quality"] == "review_required"
    assert preserved["last_attempt_error"] == "composer_unavailable"


def test_run_job_projection_exposes_outside_cutoff_capability_and_manual_selection_audit() -> None:
    run_id = "run-manual-projection"
    run = PipelineRun(
        run_id=run_id,
        status=RunStatus.SUCCEEDED,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=datetime.datetime.now(datetime.timezone.utc),
        effective_settings_json=json.dumps({"pipeline": {"final_top_n": 1}}),
        results_export_json=json.dumps({
            "schema_version": "results_job_ledger_v4",
            "results": [
                {
                    "job_url": "https://example.com/job-1",
                    "raw_job_fingerprint": "fp-1",
                    "pipeline_status": "ranked_with_cv",
                    "rank": 1,
                    "scores": {
                        "ai_score": 0.91,
                        "score_status": "valid",
                        "baseline_fit": 0.91,
                        "baseline_rank": 1,
                        "final_rank": 1,
                    },
                },
                {
                    "job_url": "https://example.com/job-2",
                    "raw_job_fingerprint": "fp-2",
                    "pipeline_status": "scored_not_ranked",
                    "rank": 2,
                    "scores": {
                        "ai_score": 0.74,
                        "score_status": "valid",
                        "baseline_fit": 0.74,
                        "baseline_rank": 2,
                        "final_rank": 2,
                    },
                },
                {
                    "job_url": "https://example.com/job-3",
                    "raw_job_fingerprint": "fp-3",
                    "pipeline_status": "ranking_unavailable",
                    "rank": None,
                    "scores": {
                        "ai_score": None,
                        "score_status": "unscored",
                        "baseline_fit": None,
                        "baseline_rank": None,
                        "final_rank": None,
                    },
                },
            ],
        }),
    )
    jobs = [
        {"job_url": "https://example.com/job-1", "raw_job_fingerprint": "fp-1", "title": "Top 1", "description": "Desc 1"},
        {"job_url": "https://example.com/job-2", "raw_job_fingerprint": "fp-2", "title": "Outside Cutoff 2", "description": "Desc 2"},
        {"job_url": "https://example.com/job-3", "raw_job_fingerprint": "fp-3", "title": "Unscored 3", "description": "Desc 3"},
    ]
    bundle = sqlite_store.create_run_bundle(
        run,
        input_resource={"original_filename": "jobs.json"},
        jobs=jobs,
    )
    job1_id, job2_id, job3_id = bundle["run_job_ids"]
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        for jid, stage_id, status, outcome_code in (
            (job1_id, "ranking", "passed", "ranked"),
            (job2_id, "ranking", "rejected", "scored_not_ranked"),
            (job3_id, "ranking", "rejected", "ranking_unavailable"),
        ):
            conn.execute(
                """INSERT INTO run_job_stage_results (
                    run_job_id, stage_id, status, outcome_code, reason_code,
                    evidence_json, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (jid, stage_id, status, outcome_code, outcome_code, "{}", now_iso, now_iso),
            )
            conn.execute(
                "UPDATE run_jobs SET current_stage_id=? WHERE run_job_id=?",
                (stage_id, jid),
            )
        conn.execute(
            "UPDATE pipeline_runs SET passed_jobs=1, rejected_jobs=2 WHERE run_id=?",
            (run_id,),
        )
        conn.commit()

    job2 = sqlite_store.get_run_job(run_id, job2_id)
    job3 = sqlite_store.get_run_job(run_id, job3_id)
    assert job2 is not None and job3 is not None
    assert job2["baseline_rank"] == 2
    assert job2["final_rank"] == 2
    assert job2["final_top_n"] == 1
    assert job2["outside_final_top_n"] is True
    assert job2["capabilities"]["cv_generate"] is True
    assert job3["outside_final_top_n"] is False
    assert job3["capabilities"]["cv_generate"] is False

    manual_selection = {
        "selected": True,
        "trigger": "manual_outside_top_n",
        "reason": "Direct fit for team priorities",
        "actor": "operator",
        "selected_at": "2026-12-09T18:00:00+00:00",
        "outside_final_top_n": True,
        "configured_final_top_n": 1,
        "baseline_rank": 2,
        "final_rank": 2,
        "ai_score": 0.74,
    }
    sqlite_store.reserve_cv_regeneration(
        job2_id,
        version_id="cv-manual-job2",
        idempotency_key="idem-manual-job2",
        action_id="act-manual-job2",
        input_snapshot={"job": jobs[1], "manual_selection": manual_selection},
    )
    sqlite_store.update_cv_version(
        "cv-manual-job2",
        generation_status="generated",
        content=b"# Manual CV\n",
        metadata={"quality_warnings_json": {"manual_selection": manual_selection}},
    )
    sqlite_store.record_manual_cv_stage_result(
        run_id=run_id,
        run_job_id=job2_id,
        status="generated",
        outcome_code="manual_cv_generated",
        reason_code="manual_outside_top_n",
        manual_selection=manual_selection,
    )

    refreshed = sqlite_store.get_run_job(run_id, job2_id)
    assert refreshed is not None
    assert refreshed["baseline_rank"] == 2
    assert refreshed["final_rank"] == 2
    assert refreshed["ai_score"] == 0.74
    assert refreshed["manual_cv_selection"]["selected"] is True
    assert refreshed["manual_cv_selection"]["reason"] == "Direct fit for team priorities"
    assert refreshed["capabilities"]["cv_generate"] is False
    assert refreshed["capabilities"]["regenerate_cv"] is True
    detail = sqlite_store.get_run_detail(run_id)
    assert detail is not None
    assert detail["integrity_warnings"] == []


def test_query_run_jobs_sql_selection_matches_legacy_and_bounds_payload_decoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv.enrich import load_run_structured_jobs

    run_id = "run-sql-selection-parity"
    jobs: list[dict[str, Any]] = []
    for index in range(35):
        jobs.append(
            {
                "title": f"{'Senior ' if index % 3 == 0 else ''}{'Analytics' if index % 2 == 0 else 'Platform'} Engineer {index:02d}",
                "company": f"Company-{index % 5}",
                "job_url": f"https://jobs.example.test/sql-{index}",
                "raw_job_fingerprint": f"fp-sql-{index}",
                "ai_score": (0.95 - (index % 10) * 0.05) if index % 7 != 0 else None,
                "score_status": "valid" if index % 7 != 0 else "unscored",
                "required_skills": ["Python", "SQL"] if index % 2 == 0 else ["Go"],
                "description": f"UNRELATED_SNAPSHOT_TOKEN_{index:03d}_END",
            }
        )
    run = _make_run(run_id)
    run.status = RunStatus.RUNNING
    run.finished_at = None
    run_job_ids = sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": json.dumps(jobs),
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Candidate",
            "candidate_profile_json": json.dumps({"name": "Candidate"}),
        },
        jobs=jobs,
    )["run_job_ids"]

    load_run_structured_jobs(
        [
            {
                "run_job_id": run_job_ids[index],
                "job_url": f"https://jobs.example.test/sql-{index}",
                "raw_job_fingerprint": f"fp-sql-{index}",
                "location": "Berlin, Germany" if index % 2 == 0 else "Munich, Germany",
                "location_type": "hybrid" if index % 3 == 0 else "onsite",
                "required_skills_canonical": ["python", "sql"] if index % 2 == 0 else ["go"],
                "description": f"ENRICHED_PAYLOAD_MARKER_{index:03d}_END",
            }
            for index in range(35)
        ],
        run_id,
        {},
    )
    sqlite_store.update_run_results_export(
        run_id,
        json.dumps(
            {
                "results": [
                    {
                        "run_job_id": run_job_ids[0],
                        "job_url": "https://jobs.example.test/sql-0",
                        "raw_job_fingerprint": "fp-sql-0",
                        "scores": {"ai_score": 0.99, "score_status": "valid", "baseline_rank": 1, "final_rank": 1},
                    }
                ]
            }
        ),
    )

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        for index, jid in enumerate(run_job_ids):
            if index % 5 == 0:
                conn.execute(
                    """INSERT INTO run_job_stage_results
                       (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
                       VALUES (?, 'cv-generation', 'generated', 'generated', 'ok', ?)""",
                    (jid, json.dumps({"marker": f"EVIDENCE_MARKER_{index:03d}_END"})),
                )
                conn.execute("UPDATE run_jobs SET current_stage_id='cv-generation' WHERE run_job_id=?", (jid,))
            elif index % 5 == 1:
                conn.execute(
                    """INSERT INTO run_job_stage_results
                       (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
                       VALUES (?, 'cv-generation', 'review_required', 'review_required', 'needs_review', ?)""",
                    (jid, json.dumps({"marker": f"EVIDENCE_MARKER_{index:03d}_END"})),
                )
                conn.execute("UPDATE run_jobs SET current_stage_id='cv-generation' WHERE run_job_id=?", (jid,))
            elif index % 5 == 2:
                conn.execute(
                    """INSERT INTO run_job_stage_results
                       (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
                       VALUES (?, 'cv-analysis', 'passed', 'passed', 'fit_ok', ?)""",
                    (jid, json.dumps({"marker": f"EVIDENCE_MARKER_{index:03d}_END"})),
                )
                conn.execute("UPDATE run_jobs SET current_stage_id='cv-analysis' WHERE run_job_id=?", (jid,))
            elif index % 5 == 3:
                conn.execute(
                    """INSERT INTO run_job_stage_results
                       (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
                       VALUES (?, 'screening', 'skipped', 'skipped', 'rule_skip', ?)""",
                    (jid, json.dumps({"skip_is_terminal_rejection": True, "marker": f"EVIDENCE_MARKER_{index:03d}_END"})),
                )
                conn.execute("UPDATE run_jobs SET current_stage_id='screening' WHERE run_job_id=?", (jid,))
            else:
                conn.execute(
                    """INSERT INTO run_job_stage_results
                       (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
                       VALUES (?, 'screening', 'skipped', 'skipped', 'not_reached', ?)""",
                    (jid, json.dumps({"skip_is_terminal_rejection": False, "marker": f"EVIDENCE_MARKER_{index:03d}_END"})),
                )
                conn.execute("UPDATE run_jobs SET current_stage_id='screening' WHERE run_job_id=?", (jid,))
        sqlite_store._refresh_run_job_result_aggregates_in_conn(
            conn, run_id, run_job_ids=run_job_ids
        )
        conn.commit()

    query_cases = [
        {"stage": "all", "result_bucket": "all", "search": "", "sort": "score_desc", "page": 2, "page_size": 10},
        {"stage": "all", "result_bucket": "all", "search": "", "sort": "title_asc", "page": 1, "page_size": 10},
        {"stage": "screening", "result_bucket": "rejected", "search": "rule_skip", "sort": "score_desc", "page": 1, "page_size": 10},
        {
            "stage": "all",
            "result_bucket": "all",
            "search": "Berlin",
            "sort": "score_desc",
            "job_title_include": ["Senior AND Analytics"],
            "job_title_exclude": ["Platform"],
            "page": 1,
            "page_size": 10,
        },
        {"stage": "cv-generation", "result_bucket": "passed", "search": "", "sort": "score_desc", "page": 1, "page_size": 10},
    ]
    for params in query_cases:
        sql_res = sqlite_store.query_run_jobs(run_id, **params)
        with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path()), read_only=True) as conn:
            conn.row_factory = sqlite3.Row
            assert sqlite_store._run_jobs_projections_ready(conn, run_id) is True
            offset = (params["page"] - 1) * params["page_size"]
            legacy_ids, legacy_total, legacy_totals = sqlite_store._select_run_job_ids_legacy(
                conn,
                run_id,
                stage=params["stage"],
                result_bucket=params["result_bucket"],
                search=params["search"],
                sort=params["sort"],
                job_title_include=params.get("job_title_include"),
                job_title_exclude=params.get("job_title_exclude"),
                limit=params["page_size"],
                offset=offset,
            )
        assert [item["run_job_id"] for item in sql_res["items"]] == legacy_ids
        assert sql_res["total"] == legacy_total
        assert sql_res["passed"] == legacy_totals["passed"]
        assert sql_res["rejected"] == legacy_totals["rejected"]
        assert sql_res["skipped"] == legacy_totals["skipped"]
        assert sql_res["cv_outcomes"] == legacy_totals["cv_outcomes"]

    decoded_strings: list[str] = []
    original_loads = json.loads

    def tracking_loads(raw: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(raw, str):
            decoded_strings.append(raw)
        return original_loads(raw, *args, **kwargs)

    monkeypatch.setattr(sqlite_store.json, "loads", tracking_loads)
    paged = sqlite_store.query_run_jobs(run_id, page=2, page_size=10, sort="score_desc")
    page_indices = {
        int(str(item["job_url"] if "job_url" in item else item["source_url"]).rsplit("-", 1)[-1])
        for item in paged["items"]
    }
    assert len(page_indices) == 10
    for non_page_index in set(range(35)) - page_indices:
        assert not any(f"UNRELATED_SNAPSHOT_TOKEN_{non_page_index:03d}_END" in s for s in decoded_strings)
        assert not any(f"ENRICHED_PAYLOAD_MARKER_{non_page_index:03d}_END" in s for s in decoded_strings)
        assert not any(f"EVIDENCE_MARKER_{non_page_index:03d}_END" in s for s in decoded_strings)


def test_query_run_jobs_page_bounded_hydration_avoids_pdf_blob_reads_and_hashing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv_cp.run_artifact_contracts import build_final_cv_evidence_envelope

    run_id = "run-no-pdf-blob-list"
    jobs = [
        {"title": f"CV Role {index:02d}", "job_url": f"https://jobs.example.test/cv-{index}"}
        for index in range(25)
    ]
    run_job_ids = _create_normalized_run_with_jobs(run_id, jobs)
    md_bytes = b"# Candidate CV\n"
    md_sum = hashlib.sha256(md_bytes).hexdigest()
    pdf_bytes = b"%PDF-1.7\n" + (b"A" * 4096)
    pdf_sum = hashlib.sha256(pdf_bytes).hexdigest()

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        for index, jid in enumerate(run_job_ids):
            ver_id = f"ver-pdf-{index:02d}"
            evidence = build_final_cv_evidence_envelope(
                artifact_version_id=ver_id,
                content_checksum=md_sum,
                stored_artifact_version_id=ver_id,
                stored_content_checksum=md_sum,
                run_job_id=jid,
                trace_id=f"trace-{index}",
                render_acceptance={
                    "render_status": "pass",
                    "artifact_checksum": pdf_sum,
                    "artifact_content_sha256": pdf_sum,
                    "content_sha256": md_sum,
                    "artifact_byte_length": len(pdf_bytes),
                    "page_count": 1,
                    "page_geometry": {"pages": 1, "width": 595, "height": 842, "rotation": 0},
                    "renderer_contract_version": "fitcv_native_render_v1",
                    "template_sha256": "0" * 64,
                    "render_config_fingerprint": "1" * 64,
                },
                artifact_bytes=pdf_bytes,
                expected_renderer_identity={
                    "renderer_contract_version": "fitcv_native_render_v1",
                    "template_sha256": "0" * 64,
                    "render_config_fingerprint": "1" * 64,
                },
            )
            conn.execute(
                """INSERT INTO cv_versions (
                    version_id, run_job_id, ordinal, generation_status, created_at,
                    filename, media_type, content_length, content_checksum, content_blob,
                    run_id, job_url, quality_warnings_json, pdf_status, submission_clearance,
                    pdf_filename, pdf_media_type, pdf_content_length, pdf_content_checksum, pdf_content_blob
                ) VALUES (?, ?, 1, 'generated', '2026-02-01T10:00:00+00:00',
                          'cv.md', 'text/markdown; charset=utf-8', ?, ?, ?, ?, ?, ?,
                          'generated', 'eligible', 'cv.pdf', 'application/pdf', ?, ?, ?)""",
                (
                    ver_id,
                    jid,
                    len(md_bytes),
                    md_sum,
                    md_bytes,
                    run_id,
                    jobs[index]["job_url"],
                    json.dumps(evidence),
                    len(pdf_bytes),
                    pdf_sum,
                    pdf_bytes,
                ),
            )
            conn.execute("UPDATE run_jobs SET current_cv_version_id=? WHERE run_job_id=?", (ver_id, jid))
            conn.execute(
                """INSERT INTO run_job_stage_results
                   (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
                   VALUES (?, 'cv-generation', 'generated', 'generated', 'ok', '{}')""",
                (jid,),
            )
        conn.commit()

    traced_sql: list[str] = []
    original_connection = sqlite_store._sqlite_connection

    @contextlib.contextmanager
    def traced_conn(*args: Any, **kwargs: Any) -> Any:
        with original_connection(*args, **kwargs) as conn:
            conn.set_trace_callback(traced_sql.append)
            yield conn

    hashed_payloads: list[bytes] = []
    real_sha256 = hashlib.sha256

    def spying_sha256(data: bytes = b"") -> Any:
        if isinstance(data, (bytes, bytearray, memoryview)) and bytes(data).startswith(b"%PDF-"):
            hashed_payloads.append(bytes(data))
        return real_sha256(data)

    monkeypatch.setattr(sqlite_store, "_sqlite_connection", traced_conn)
    monkeypatch.setattr(hashlib, "sha256", spying_sha256)

    result = sqlite_store.query_run_jobs(run_id, page=2, page_size=10, sort="title_asc")

    assert result["total"] == 25
    assert len(result["items"]) == 10
    assert all(item["capabilities"]["download_md"] is True for item in result["items"])
    assert all(item["capabilities"]["download_pdf"] is True for item in result["items"])
    assert all(item["capabilities"]["retry_pdf"] is False for item in result["items"])
    assert hashed_payloads == []
    assert not any("pdf_content_blob" in stmt.lower() for stmt in traced_sql)
    assert not any("content_blob" in stmt.lower() for stmt in traced_sql)
    cv_queries = [stmt for stmt in traced_sql if "from cv_versions" in stmt.lower() and "where run_job_id in (" in stmt.lower()]
    assert len(cv_queries) == 1
    assert all(item["run_job_id"] in cv_queries[0] for item in result["items"])
    assert not any(jid in cv_queries[0] for jid in run_job_ids if jid not in {item["run_job_id"] for item in result["items"]})

    # Explicit PDF download still reads and verifies the PDF blob.
    download = sqlite_store.get_cv_pdf_download("ver-pdf-00")
    assert download is not None and download["content"] == pdf_bytes


def test_schema_v9_migrates_to_v10_and_backfills_run_job_query_projections(tmp_path: Path) -> None:
    from fitcv.enrich import _ensure_sqlite_run_structured_jobs_table

    db_path = tmp_path / "fitcv_v9.sqlite3"
    run_id = "run-v9-migrate"
    jobs = [
        {"title": "Alpha Role", "job_url": "https://jobs.example.test/v9-a", "raw_job_fingerprint": "fp-v9-a", "ai_score": 0.65, "score_status": "valid"},
        {"title": "Beta Role", "job_url": "https://jobs.example.test/v9-b", "raw_job_fingerprint": "fp-v9-b", "required_skills": ["Rust"]},
    ]
    sqlite_store.initialize_control_plane_database(db_path, tmp_path / "missing-profile.yaml")
    with sqlite_store._sqlite_connection(db_path) as conn:
        _ensure_sqlite_run_structured_jobs_table(conn)
        conn.commit()
    with sqlite_store._sqlite_connection(db_path) as conn:
        # Simulate a v9 database by resetting projection fields and user_version = 9.
        run = _make_run(run_id)
        conn.execute(
            """INSERT INTO pipeline_runs (
                run_id, run_name, backend_status, triggered_by, trigger_source, trigger_mode,
                created_at, settings_revision, compatibility_json
            ) VALUES (?, ?, 'succeeded', 'test', 'test', 'local', ?, 'rev-1', ?)""",
            (
                run_id,
                run.run_name or "V9 Migration Run",
                run.created_at.isoformat(),
                json.dumps(
                    {
                        "run_id": run_id,
                        "status": "succeeded",
                        "results_export_json": json.dumps(
                            {"results": [{"job_url": "https://jobs.example.test/v9-b", "raw_job_fingerprint": "fp-v9-b", "scores": {"ai_score": 0.88, "score_status": "valid"}}]}
                        ),
                    }
                ),
            ),
        )
        for idx, job in enumerate(jobs):
            jid = f"v9-job-{idx}"
            conn.execute(
                """INSERT INTO run_jobs (
                    run_job_id, run_id, source_index, source_fingerprint, source_snapshot_json,
                    source_url, title, skills_json, current_stage_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '[]', 'screening')""",
                (jid, run_id, idx, f"fp-{idx}", json.dumps(job), job["job_url"], job["title"]),
            )
        conn.execute(
            """INSERT INTO run_job_stage_results
               (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json, skip_is_terminal_rejection)
               VALUES ('v9-job-0', 'screening', 'skipped', 'skipped', 'rule_skip', ?, 0)""",
            (json.dumps({"skip_is_terminal_rejection": True}),),
        )
        conn.execute(
            """INSERT INTO run_job_stage_results
               (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json, skip_is_terminal_rejection)
               VALUES ('v9-job-1', 'screening', 'passed', 'passed', 'ok', '{}', 0)"""
        )
        conn.execute(
            """INSERT INTO run_structured_jobs (run_id, job_url, payload_json, enriched_at)
               VALUES (?, 'https://jobs.example.test/v9-a', ?, '2026-02-01T10:00:00+00:00')""",
            (run_id, json.dumps({"job_url": "https://jobs.example.test/v9-a", "location": "Hamburg, Germany"})),
        )
        conn.execute("UPDATE run_jobs SET query_projection_version = 0 WHERE run_id = ?", (run_id,))
        conn.execute("PRAGMA user_version = 9")
        conn.commit()

        with pytest.raises(sqlite_store.DatabaseSchemaIncompatibleError):
            sqlite_store._require_control_plane_schema(conn)

    sqlite_store.initialize_control_plane_database(db_path, tmp_path / "missing-profile.yaml")
    with sqlite_store._sqlite_connection(db_path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == sqlite_store.CONTROL_PLANE_SCHEMA_VERSION
        assert sqlite_store._run_jobs_projections_ready(conn, run_id) is True
        skip_flag = conn.execute(
            "SELECT skip_is_terminal_rejection FROM run_job_stage_results WHERE run_job_id='v9-job-0' AND stage_id='screening'"
        ).fetchone()[0]
        assert int(skip_flag) == 1

    # Query via explicit env override pointing to db_path.
    old_env = os.environ.get("FITCV_CP_SQLITE_PATH")
    os.environ["FITCV_CP_SQLITE_PATH"] = str(db_path)
    try:
        res = sqlite_store.query_run_jobs(run_id, search="Hamburg", sort="score_desc", page=1, page_size=10)
        assert [item["title"] for item in res["items"]] == ["Alpha Role"]
        assert (res["passed"], res["rejected"], res["skipped"]) == (1, 1, 0)
        ordered = sqlite_store.query_run_jobs(run_id, sort="score_desc", page=1, page_size=10)
        assert [item["title"] for item in ordered["items"]] == ["Beta Role", "Alpha Role"]
    finally:
        if old_env is None:
            os.environ.pop("FITCV_CP_SQLITE_PATH", None)
        else:
            os.environ["FITCV_CP_SQLITE_PATH"] = old_env


def test_detach_stale_cv_pdf_blocks_download_and_submission_while_retaining_history() -> None:
    run_job_id = _create_normalized_run_with_jobs("run-detach-stale-pdf", [{"title": "CV Job"}])[0]
    markdown = b"# Candidate\n## Experience\nBuilt reliable pipelines.\n"
    stale_pdf = b"%PDF-1.7\nstale-historical-pdf\n%%EOF\n"
    stale_proof = {
        "render_status": "pass",
        "renderer_status": "rendered",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": hashlib.sha256(stale_pdf).hexdigest(),
        "content_sha256": hashlib.sha256(b"# Different Markdown\n").hexdigest(),
        "template_sha256": "c" * 64,
        "render_config_fingerprint": "d" * 64,
        "renderer_contract_version": "fitcv_native_render_v1",
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
    }
    sqlite_store.insert_cv_version_row(
        {
            "version_id": "cv-stale-detach-1",
            "run_job_id": run_job_id,
            "generation_status": "generated",
            "submission_clearance": "eligible",
            "content_blob": markdown,
            "pdf_status": "generated",
            "pdf_filename": "stale.pdf",
            "pdf_media_type": "application/pdf",
            "pdf_content_blob": stale_pdf,
            "pdf_content_length": len(stale_pdf),
            "pdf_content_checksum": hashlib.sha256(stale_pdf).hexdigest(),
            "quality_warnings_json": json.dumps(
                {
                    "artifact_version_id": "cv-stale-detach-1",
                    "content_checksum": hashlib.sha256(markdown).hexdigest(),
                    "render_proof": stale_proof,
                }
            ),
        }
    )

    detached = sqlite_store.detach_stale_cv_pdf(
        "cv-stale-detach-1",
        reason="pdf_render_proof_mismatch",
        error_message="PDF proof no longer matches canonical Markdown.",
    )
    assert detached is not None
    assert detached["generation_status"] == "pdf_failed"
    assert detached["pdf_status"] == "failed"
    assert detached["submission_clearance"] == "blocked"
    assert detached["pdf_error_code"] == "pdf_render_proof_mismatch"
    assert sqlite_store.get_cv_pdf_download("cv-stale-detach-1") is None
    md_download = sqlite_store.get_cv_download("cv-stale-detach-1")
    assert md_download is not None and md_download["content"] == markdown

    job_state = sqlite_store.get_run_job("run-detach-stale-pdf", run_job_id)
    assert job_state["capabilities"]["download_md"] is True
    assert job_state["capabilities"]["download_pdf"] is False
    assert job_state["capabilities"]["retry_pdf"] is True

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path()), read_only=True) as conn:
        raw_row = conn.execute(
            "SELECT pdf_content_blob, pdf_filename, pdf_media_type, submission_clearance, generation_status FROM cv_versions WHERE version_id=?",
            ("cv-stale-detach-1",),
        ).fetchone()
    assert raw_row is not None
    assert bytes(raw_row[0]) == stale_pdf
    assert raw_row[1] is None and raw_row[2] is None
    assert tuple(raw_row[3:]) == ("blocked", "pdf_failed")


def test_lookup_reusable_cv_versions_pages_past_ineligible_and_duplicate_rows_and_marks_incomplete_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv.reuse_law_engine import build_indexed_reuse_envelope, build_indexed_reuse_key

    run_job_id = _create_normalized_run_with_jobs("run-cv-paging", [{"title": "Paging Job"}])[0]
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute("UPDATE pipeline_runs SET backend_status='succeeded' WHERE run_id='run-cv-paging'")
        conn.commit()
    eligible_key = build_indexed_reuse_key(
        stage="cv_generation",
        input_fingerprint="fp-page-target",
        candidate_identity="cand-target",
        config_fingerprint="cfg-target",
        policy_fingerprint="pol-target",
        scope="succeeded",
    )
    assert eligible_key is not None
    # Insert 1 older eligible legacy row (no pipeline_runs link for run_id='legacy-run', relies on reuse_identity.scope)
    # and 7 newer ineligible / duplicate rows spanning multiple pages of page_size=2.
    large_blob = b"%PDF-1.7\n" + (b"Z" * 16384)
    legacy_md = b"# Legacy Eligible\n## Summary\nOld eligible CV.\n"
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            """INSERT INTO cv_versions (
                version_id, run_id, job_url, generation_status, submission_clearance, generated_at,
                filename, media_type, content_length, content_checksum, content_blob, cv_markdown,
                cv_generation_input_fingerprint, source_profile_revision, source_settings_revision,
                input_snapshot_json, input_checksum, pdf_content_blob, pdf_content_length, pdf_content_checksum
            ) VALUES (?, ?, ?, 'generated', 'eligible', ?, 'legacy.md', 'text/markdown; charset=utf-8', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "cv-eligible-old-legacy",
                "legacy-unlinked-run",
                "https://example.com/legacy",
                "2026-01-01T00:00:00+00:00",
                len(legacy_md),
                hashlib.sha256(legacy_md).hexdigest(),
                legacy_md,
                legacy_md.decode("utf-8"),
                "fp-page-target",
                "cand-target",
                "cfg-target",
                json.dumps({"reuse_identity": build_indexed_reuse_envelope(eligible_key)}),
                eligible_key.reuse_key,
                large_blob,
                len(large_blob),
                hashlib.sha256(large_blob).hexdigest(),
            ),
        )
        conn.commit()
    # Also insert a second eligible row for a duplicate fingerprint when limit=2
    key_dup = build_indexed_reuse_key(
        stage="cv_generation",
        input_fingerprint="fp-dup",
        candidate_identity="cand-target",
        config_fingerprint="cfg-target",
        policy_fingerprint="pol-target",
        scope="succeeded",
    )
    assert key_dup is not None
    for idx in range(3):
        dup_md = f"# Dup {idx}\n## Summary\nDup.\n".encode("utf-8")
        with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
            conn.execute(
                """INSERT INTO cv_versions (
                    version_id, run_job_id, run_id, ordinal, job_url, generation_status, submission_clearance, generated_at,
                    filename, media_type, content_length, content_checksum, content_blob, cv_markdown,
                    cv_generation_input_fingerprint, source_profile_revision, source_settings_revision,
                    input_snapshot_json, input_checksum
                ) VALUES (?, ?, 'run-cv-paging', ?, 'https://example.com/dup', 'generated', 'eligible', ?, 'dup.md', 'text/markdown; charset=utf-8', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    f"cv-dup-{idx}",
                    run_job_id,
                    idx + 1,
                    f"2026-02-01T00:0{idx}:00+00:00",
                    len(dup_md),
                    hashlib.sha256(dup_md).hexdigest(),
                    dup_md,
                    dup_md.decode("utf-8"),
                    "fp-dup",
                    "cand-target",
                    "cfg-target",
                    json.dumps({"reuse_identity": build_indexed_reuse_envelope(key_dup)}),
                    key_dup.reuse_key,
                ),
            )
            conn.commit()
    # 5 newer ineligible rows for fp-page-target (wrong candidate/config/policy/scope)
    for idx in range(5):
        wrong_key = build_indexed_reuse_key(
            stage="cv_generation",
            input_fingerprint="fp-page-target",
            candidate_identity=f"cand-wrong-{idx}",
            config_fingerprint="cfg-target",
            policy_fingerprint="pol-target",
            scope="succeeded",
        )
        assert wrong_key is not None
        wrong_md = b"# Wrong Candidate\n## Summary\nNo.\n"
        with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
            conn.execute(
                """INSERT INTO cv_versions (
                    version_id, run_id, job_url, generation_status, submission_clearance, generated_at,
                    filename, media_type, content_length, content_checksum, content_blob, cv_markdown,
                    cv_generation_input_fingerprint, source_profile_revision, source_settings_revision,
                    input_snapshot_json, input_checksum, pdf_content_blob, pdf_content_length, pdf_content_checksum
                ) VALUES (?, 'legacy-unlinked-run', 'https://example.com/ineligible', 'generated', 'eligible', ?, 'wrong.md', 'text/markdown; charset=utf-8', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    f"cv-ineligible-{idx}",
                    f"2026-03-01T00:0{idx}:00+00:00",
                    len(wrong_md),
                    hashlib.sha256(wrong_md).hexdigest(),
                    wrong_md,
                    wrong_md.decode("utf-8"),
                    "fp-page-target",
                    f"cand-wrong-{idx}",
                    "cfg-target",
                    json.dumps({"reuse_identity": build_indexed_reuse_envelope(wrong_key)}),
                    wrong_key.reuse_key,
                    large_blob,
                    len(large_blob),
                    hashlib.sha256(large_blob).hexdigest(),
                ),
            )
            conn.commit()

    traced_sql: list[str] = []
    original_connect = sqlite_store.sqlite3.connect

    def traced_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = original_connect(*args, **kwargs)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr(sqlite_store.sqlite3, "connect", traced_connect)

    # Even with limit=1 and page_size=2, paging continues past all 5 newer ineligible rows and finds cv-eligible-old-legacy.
    result = sqlite_store.lookup_reusable_cv_versions_with_status(
        ["fp-page-target"],
        limit=1,
        candidate_identity="cand-target",
        config_fingerprint="cfg-target",
        policy_fingerprint="pol-target",
        source_scope="succeeded_only",
        require_identity_match=True,
        page_size=2,
    )
    assert result["lookup_status"] == "complete"
    assert result["scan_cap_reached"] is False
    assert list(result["matches"]) == ["fp-page-target"]
    assert result["matches"]["fp-page-target"]["version_id"] == "cv-eligible-old-legacy"
    assert result["pages_scanned"] >= 3
    # Bounded page memory: page scan queries must not pull pdf_content_blob or cv_markdown.
    scan_queries = [s for s in traced_sql if "FROM cv_versions" in s and "WHERE cv.version_id IN" not in s]
    assert scan_queries
    assert all("pdf_content_blob" not in s.split("FROM")[0] for s in scan_queries)
    assert all("cv_markdown" not in s.split("FROM")[0] for s in scan_queries)

    # Duplicates for fp-dup must not consume limit=2 and hide fp-page-target.
    multi = sqlite_store.lookup_reusable_cv_versions_with_status(
        ["fp-dup", "fp-page-target"],
        limit=2,
        candidate_identity="cand-target",
        config_fingerprint="cfg-target",
        policy_fingerprint="pol-target",
        source_scope="succeeded_only",
        require_identity_match=True,
        page_size=2,
    )
    assert multi["lookup_status"] == "complete"
    assert set(multi["matches"]) == {"fp-dup", "fp-page-target"}
    assert multi["matches"]["fp-dup"]["version_id"] == "cv-dup-2"
    assert multi["matches"]["fp-page-target"]["version_id"] == "cv-eligible-old-legacy"

    # Source exhaustion without match -> complete & source_exhausted=True
    exhausted = sqlite_store.lookup_reusable_cv_versions_with_status(
        ["fp-page-target"],
        limit=1,
        candidate_identity="cand-nonexistent",
        config_fingerprint="cfg-target",
        policy_fingerprint="pol-target",
        source_scope="succeeded_only",
        require_identity_match=True,
        page_size=2,
    )
    assert exhausted["matches"] == {}
    assert exhausted["lookup_status"] == "complete"
    assert exhausted["source_exhausted"] is True
    assert exhausted["scan_cap_reached"] is False

    # Explicit total scan cap reached before exhaustion -> incomplete/unknown, NOT a true miss.
    capped = sqlite_store.lookup_reusable_cv_versions_with_status(
        ["fp-page-target"],
        limit=1,
        candidate_identity="cand-target",
        config_fingerprint="cfg-target",
        policy_fingerprint="pol-target",
        source_scope="succeeded_only",
        require_identity_match=True,
        page_size=2,
        max_scan_rows=4,
    )
    assert capped["matches"] == {}
    assert capped["lookup_status"] == "incomplete"
    assert capped["scan_cap_reached"] is True
    assert capped["source_exhausted"] is False


def test_awaiting_continue_commit_atomically_releases_attempt_for_continuation() -> None:
    run_id = "run-checkpoint-atomic-release"
    _insert_run(_make_run(run_id))
    claimed = sqlite_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="attempt-1",
        owner_token="token-1",
        worker_id="worker-1",
        worker_pid=1,
        lease_seconds=60,
    )
    assert claimed["claimed"] is True

    committed = sqlite_store.commit_run_lifecycle_transition(
        run_id,
        status=RunStatus.AWAITING_CONTINUE,
        expected_attempt_id="attempt-1",
        expected_owner_token="token-1",
        checkpoint={
            "checkpoint_status": "awaiting_continue",
            "next_stage": "ranking",
            "last_completed_stage": "enrich",
            "completed_stages": ["ingest", "enrich"],
            "checkpoint_payload_json": "{}",
        },
    )
    assert committed["persistence_status"] == "persisted"

    # Even before a separate release_run_attempt call completes, continuation can claim a new attempt.
    next_claim = sqlite_store.claim_run_attempt(
        run_id=run_id,
        attempt_id="attempt-2",
        owner_token="token-2",
        worker_id="worker-2",
        worker_pid=2,
        lease_seconds=60,
    )
    assert next_claim["claimed"] is True


def test_list_run_cv_generation_debug_snapshots_respects_recent_limit() -> None:
    base_time = datetime.datetime(2026, 12, 10, tzinfo=datetime.timezone.utc)
    for idx in range(4):
        run = _make_run(f"run-cv-diag-{idx}")
        run.created_at = base_time + datetime.timedelta(hours=idx)
        run.cv_generation_debug_json = json.dumps({"debug_records": [{"idx": idx}]})
        _insert_run(run)

    rows = sqlite_store.list_run_cv_generation_debug_snapshots(
        exclude_run_id="run-cv-diag-current",
        limit=2,
    )
    assert [row["run_id"] for row in rows] == ["run-cv-diag-3", "run-cv-diag-2"]


def test_stage_progress_tracks_adjudicated_cohorts_not_entire_run() -> None:
    run_id = "run-stage-progress-cohorts"
    jobs = [{"title": f"Analyst {i}", "job_url": f"https://example.test/cohort/{i}"} for i in range(10)]
    _create_normalized_run_with_jobs(run_id, jobs)
    outcomes = [
        ("screening", "rejected", "seniority_mismatch"),
        ("screening", "rejected", "seniority_mismatch"),
        *[("shortlisting", "skipped", "not_selected_by_shortlist")] * 3,
        ("ranking", "blocked", "ranking_unavailable"),
        ("ranking", "skipped", "not_selected_in_final_ranking"),
        ("cv-generation", "accepted", "accepted"),
        ("cv-generation", "held", "review_gate_manual_required"),
        ("cv-generation", "blocked", "generation_failed"),
    ]
    blocks = {
        "enrich": {"status": "completed", "input_counts": {"normalized_jobs": 10}, "output_counts": {"enriched_jobs": 10}},
        "rule_filter": {"status": "completed", "input_counts": {"enriched_jobs": 10}, "output_counts": {"passed_jobs": 8, "rejected_jobs": 2}},
        "shortlist": {"status": "completed", "input_counts": {"passed_jobs": 8}, "output_counts": {"scoring_shortlist_jobs": 5}},
        "ranking": {"status": "partial", "input_counts": {"ranking_inputs": 4, "ai_scores": 4},
                    "output_counts": {"ranked_jobs": 3, "final_top_n": 30},
                    "decision_summary": {"valid_count": 3, "unscored_count": 1, "invalid_count": 0},
                    "admission_manifest": {"counts": {"shortlist_admitted": 5, "ai_score_selected": 4}}},
        "cv_generation": {"status": "completed", "input_counts": {"analysis_ready_jobs": 3},
                          "output_counts": {"accepted": 1, "review_required": 1, "generation_failed": 1}},
    }
    summary = {
        "total_jobs": 10, "passed_filter": 8, "ranked": 3, "cvs_generated": 2,
        "completed_stages": list(blocks), "stage_transition_artifacts": {"stages": blocks},
        "export_results": [{"job_url": job["job_url"], "job_outcome": {
            "job_key": f"input:{i}", "stage": stage, "outcome": outcome, "reason_code": reason,
        }} for i, (job, (stage, outcome, reason)) in enumerate(zip(jobs, outcomes))],
    }
    now = datetime.datetime(2026, 12, 22, 12, tzinfo=datetime.timezone.utc)
    sqlite_store.persist_pipeline_snapshot(run_id, summary, run_status=RunStatus.RUNNING, snapshot_at=now)
    def read_rows():
        with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
            return dict((row[0], tuple(row[1:])) for row in conn.execute(
                """SELECT stage_id, progress_completed, progress_total, passed_count, rejected_count,
                          review_required_count, skipped_count, status FROM run_stage_executions WHERE run_id=?""", (run_id,),
            ))
    rows = read_rows()
    assert rows["enrichment"][:2] == (10, 10)
    assert rows["screening"][:2] == (10, 10)
    assert rows["shortlisting"][:2] == (8, 8)
    assert rows["ranking"] == (5, 5, 3, 1, 0, 1, "partial")
    assert rows["cv-generation"] == (3, 3, 1, 1, 1, 0, "succeeded")
    sqlite_store.persist_pipeline_snapshot(run_id, summary, run_status=RunStatus.RUNNING, snapshot_at=now)
    assert read_rows() == rows


def test_stage_cohort_total_preserves_empty_inputs_and_legacy_fallback() -> None:
    assert sqlite_store._stage_job_cohort_total("shortlisting", {"input_counts": {"passed_jobs": 0}}, {}, 424) == 0
    assert sqlite_store._stage_job_cohort_total("ranking", {"input_counts": {"ranking_inputs": True}}, {}, 424) == 424
    assert sqlite_store._stage_job_cohort_total("cv-generation", {}, {}, 424) == 424


def test_failed_ranking_ignores_configured_final_top_n_as_completed_work() -> None:
    prepared = sqlite_store._prepare_pipeline_snapshot("r", {
        "total_jobs": 424,
        "stage_transition_artifacts": {"stages": {"ranking": {
            "status": "failed", "input_counts": {"ai_scores": 2, "ranking_inputs": 50},
            "output_counts": {"ranked_jobs": 0, "final_top_n": 30},
        }}},
    }, datetime.datetime.now(datetime.timezone.utc))
    row = prepared["stage_block_updates"][0]
    assert row[:3] == ("failed", 2, 50)


def test_retired_delivery_history_is_read_only() -> None:
    from fitcv_cp.models import build_process_event
    from fitcv_cp.reporter import PipelineReporter

    event = build_process_event(process_type="pipeline", process_id="old-run", operation="stage", state="recorded", level="info", message="old")
    sqlite_store.append_process_event(event)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute("CREATE TABLE process_event_deliveries (event_id TEXT, sink TEXT, status TEXT, attempt_count INTEGER, next_attempt_at TEXT)")
        conn.execute("INSERT INTO process_event_deliveries VALUES (?, 'langfuse', 'pending', 2, '')", (event.event_id,))
        conn.commit()
    sqlite_store.startup_control_plane_database(Path(sqlite_store._local_sqlite_path()), Path("missing-profile.yaml"))
    PipelineReporter("old-run").emit("stage", "info", "new")
    page = sqlite_store.get_process_events("pipeline", "old-run")
    assert len(page["events"]) == 2
    assert page["deliveries"] == [{"event_id": event.event_id, "sink": "langfuse", "status": "pending", "attempt_count": 2, "next_attempt_at": ""}]
def test_legacy_cv_review_identity_resolves_only_exact_run_job_version(monkeypatch) -> None:
    from fitcv_cp.app_run_support import _load_run_cv_generation_debug_payload, _build_cv_generation_review_required_payload
    from fitcv_cp.review_identity import ensure_review_item_id
    from fitcv_cp.worker_job import _map_review_required_reason_code

    run_id = "legacy-cv-review"
    job_id, second_id = _create_normalized_run_with_jobs(run_id, [
        {"title": "First analyst", "job_url": "https://example.test/a"},
        {"title": "Second analyst", "job_url": "https://example.test/b"},
    ])
    other_id, = _create_normalized_run_with_jobs("other-run", [
        {"title": "Other", "job_url": "https://example.test/c"},
    ])
    sqlite_store.insert_cv_version_row({
        "version_id": "legacy-version", "run_id": run_id, "run_job_id": job_id,
        "job_url": "https://example.test/a", "generation_status": "review_required",
        "cv_markdown": "# Review draft", "submission_clearance": "blocked",
    })
    record = {"status": "review_required", "run_job_id": job_id, "cv_version_id": "legacy-version",
              "review_diagnostics": {"verdict": "REVISE", "reason_code": "budget_exhausted", "revision_count": 3},
              "termination_reason": "budget_exhausted", "attempt_count": 1}
    old_id = ensure_review_item_id(run_id=run_id, record=record, fallback_index=1)
    records = [record, {**record, "review_item_id": "wrong-version", "run_job_id": second_id},
               {**record, "review_item_id": "cross-run", "run_job_id": other_id},
               {"status": "review_required", "run_job_id": second_id, "review_diagnostics": {"reason_code": "validator_review_required"}},
               {**record, "review_item_id": "existing-conflict", "job_url": "https://example.test/other"}]
    run = _make_run(run_id)
    run.cv_generation_debug_json = json.dumps({"debug_records": records})
    original = run.cv_generation_debug_json
    payload = _load_run_cv_generation_debug_payload(run)
    rows = payload["debug_records"]
    assert rows[0]["job_url"] == "https://example.test/a"
    assert rows[0]["job_title"] == "First analyst"
    assert rows[0]["review_item_id"] == old_id
    assert rows[0]["review_required_reason_code"] == "budget_exhausted"
    assert _map_review_required_reason_code(record) == "budget_exhausted"
    assert not rows[1].get("job_url") and not rows[2].get("job_url")
    assert rows[3]["job_url"] == "https://example.test/b"
    assert rows[3]["review_required_reason_code"] == "validator_review_required"
    assert rows[4]["job_url"] == "https://example.test/other" and not rows[4].get("job_title")
    assert run.cv_generation_debug_json == original  # read projection, not a migration or approval
    assert sqlite_store.lookup_cv_debug_job_identities("other-run", [(job_id, "legacy-version")]) == {}
    exported = _build_cv_generation_review_required_payload(run)
    assert exported["rows"][0]["reason_code"] == "budget_exhausted"
    assert exported["rows"][0]["review_diagnostics"]["reason_code"] == "budget_exhausted"
    assert exported["rows"][0]["review_target"] == "cv_output"
    from fitcv_cp import app
    monkeypatch.setattr(app, "_persisted_cv_version_ids_by_job_url", lambda _run: {"https://example.test/a": "legacy-version"})
    queue = app._build_hitl_review_queue(run)["queue_items"]
    item = next(item for item in queue if item["review_item_id"] == old_id)
    assert item["job_url"] == "https://example.test/a" and not item["missing_job_url"]
    assert "Revision budget exhausted" in item["reason"]
    assert app._review_record_for_job(run, "https://example.test/a")["review_item_id"] == old_id
    # URL-only legacy controls must not be enabled for an ambiguous duplicate URL.
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute("UPDATE run_jobs SET source_url=? WHERE run_job_id=?", ("https://example.test/a", second_id))
        conn.commit()
    assert sqlite_store.lookup_cv_debug_job_identities(run_id, [(job_id, "legacy-version")]) == {}



def test_stage_artifact_has_single_canonical_copy_and_terminalizes_legacy_alias() -> None:
    run = _make_run("run-single-stage-artifact")
    artifact = json.dumps({"status": "running", "artifacts": {"stages": {"ranking": {"output_counts": {"final_top_n": 30}}}}, "padding": "x" * 10000})
    run.stage_transition_artifacts_json = artifact
    _insert_run(run)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        raw = json.loads(conn.execute("SELECT compatibility_json FROM pipeline_runs WHERE run_id=?", (run.run_id,)).fetchone()[0])
        assert raw["stage_transition_artifacts_json"] == artifact
        assert "stage_artifacts_json" not in raw
        # A historical alias-only run remains readable and survives terminal update.
        conn.execute("UPDATE pipeline_runs SET compatibility_json=json_set(json_remove(compatibility_json, '$.stage_transition_artifacts_json'), '$.stage_artifacts_json', ?) WHERE run_id=?", (artifact, run.run_id))
        conn.commit()
    assert sqlite_store.get_run(run.run_id).stage_transition_artifacts_json == artifact
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path()), read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        projection = sqlite_store._read_job_projection_compatibility(conn, run.run_id)
    assert sqlite_store._resolve_configured_final_top_n(projection) == 30
    assert "stage_transition_artifacts_json" not in projection
    sqlite_store.update_run_status(run.run_id, RunStatus.FAILED, error_message="fixture")
    stored = json.loads(sqlite_store.get_run(run.run_id).stage_transition_artifacts_json)
    assert stored["status"] == "failed" and stored["padding"] == "x" * 10000
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        raw = json.loads(conn.execute("SELECT compatibility_json FROM pipeline_runs WHERE run_id=?", (run.run_id,)).fetchone()[0])
        assert "stage_artifacts_json" not in raw
    replacement = json.dumps({"artifacts": {"stages": {"ranking": {"output_counts": {"final_top_n": 15}}}}})
    sqlite_store.update_run_stage_transition_artifacts(run.run_id, replacement)
    assert sqlite_store.get_run(run.run_id).stage_transition_artifacts_json == replacement
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        raw = json.loads(conn.execute("SELECT compatibility_json FROM pipeline_runs WHERE run_id=?", (run.run_id,)).fetchone()[0])
        assert "stage_artifacts_json" not in raw


@pytest.mark.parametrize("force_legacy", [False, True])
def test_ranking_final_order_and_stage_owned_fit_projection(monkeypatch: pytest.MonkeyPatch, force_legacy: bool) -> None:
    run = _make_run("run-ranked-language-order")
    run.results_export_json = json.dumps({"results": [
        {"job_url": "https://example.com/a", "scores": {"ai_score": 0.9, "score_status": "valid", "final_score": 0.8, "final_rank": 2}},
        {"job_url": "https://example.com/b", "scores": {"ai_score": 0.85, "score_status": "valid", "final_score": 0.85, "final_rank": 1}},
    ]})
    bundle = sqlite_store.create_run_bundle(run, input_resource={"original_filename": "jobs.json"}, jobs=[
        {"title": "Alpha", "job_url": "https://example.com/a", "company_name": "Verified Co"},
        {"title": "Beta", "job_url": "https://example.com/b"},
    ])
    first, second = bundle["run_job_ids"]
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        for job, rank, ai, score, penalty in ((first, 2, 0.9, 0.8, 0.1), (second, 1, 0.85, 0.85, 0.0)):
            evidence = {"final_rank": rank, "baseline_rank": rank, "ai_score": ai, "ranking_score": score,
                        "ranking_fit_label": "strong", "language_penalty": penalty, "ranking_key_risks": ["German proficiency"] if penalty else []}
            conn.execute("INSERT INTO run_job_stage_results(run_job_id,stage_id,status,outcome_code,reason_code,evidence_json) VALUES(?, 'ranking','passed','ranked','ranked',?)", (job,json.dumps(evidence)))
            conn.execute("UPDATE run_jobs SET current_stage_id='ranking' WHERE run_job_id=?", (job,))
        # Simulate the old canonical company misprojection while preserving source evidence.
        conn.execute("UPDATE run_jobs SET company=NULL WHERE run_job_id=?", (first,))
        conn.commit()
    if force_legacy:
        monkeypatch.setattr(sqlite_store, "_run_jobs_projections_ready", lambda *_args, **_kwargs: False)
    items = sqlite_store.query_run_jobs(run.run_id, stage="ranking", sort="score_desc", page_size=20)["items"]
    assert [item["run_job_id"] for item in items] == [second, first]
    assert items[1]["ranking_fit_label"] == "strong"
    assert items[1]["ranking_score"] == 0.8 and items[1]["ai_score"] == 0.9
    assert items[1]["ranking_key_risks"] == ["German proficiency"] and items[1]["language_penalty"] == 0.1
    sqlite_store.set_bookmark(first)
    bookmarks = sqlite_store.query_bookmarks(search="Verified Co", page_size=20)
    assert bookmarks["total"] == 1 and bookmarks["items"][0]["run_job_id"] == first
