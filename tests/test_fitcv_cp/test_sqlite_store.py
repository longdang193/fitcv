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

from fitcv.preference_policy import (
    build_policy_snapshot_identity,
    build_preference_optimization_run_id,
    build_training_run_identity,
)
from fitcv_cp import sqlite_store
from fitcv_cp.company_catalog import BUNDLED_CATALOG_REVISION
from fitcv_cp.models import PipelineRun, RunEvent, RunStatus


@pytest.fixture(autouse=True)
def _sqlite_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv_cp.sqlite3"))
    monkeypatch.setattr(sqlite_store, "get_backend_runtime", lambda: None)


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
    sqlite_store.insert_run(queued)
    sqlite_store.insert_run(awaiting)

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
    sqlite_store.insert_run(run)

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
            "cv_versions",
            "cv_evaluations",
            "cv_review_events",
            "bookmarks",
            "run_job_interest",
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
        assert sqlite_store.CONTROL_PLANE_SCHEMA_VERSION == 9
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
        sqlite_store.ensure_control_plane_database(
            database_path,
            tmp_path / "missing-profile.yaml",
            synonym_paths=synonym_paths,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda _index: bootstrap(), range(2)))

    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 9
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

        assert connection.execute("PRAGMA user_version").fetchone()[0] == 9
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

        assert conn.execute("PRAGMA user_version").fetchone()[0] == 9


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

        assert conn.execute("PRAGMA user_version").fetchone()[0] == 9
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
        sqlite_store.insert_run(_make_run(run_id))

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
    sqlite_store.insert_run(_make_run("run-suggestion-metadata"))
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


def test_bookmark_projection_includes_interest_and_current_cv_state() -> None:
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
    sqlite_store.set_run_job_interest(
        job["run_job_id"], 4,
        rating_contract_revision="application-interest-v1",
        action_id="interest-action",
    )
    sqlite_store.insert_cv_version_row({
        "version_id": "cv-bookmark-actions",
        "run_job_id": job["run_job_id"],
        "cv_markdown": "# Alpha CV",
        "generation_status": "generated",
    })

    item = sqlite_store.query_bookmarks(page_size=20)["items"][0]
    assert item["rating"] == 4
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
        sqlite_store.insert_run(_make_run(run_id))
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
    sqlite_store.insert_run(_make_run("run-atomic-approval"))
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
    sqlite_store.insert_run(_make_run("run-stale-approval"))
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
    sqlite_store.insert_run(_make_run("run-blocked-reconcile"))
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
    sqlite_store.insert_run(_make_run("run-bulk-conflict-metadata"))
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
    sqlite_store.insert_run(_make_run("run-automation-preflight"))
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
    sqlite_store.insert_run(_make_run("run-automation-action"))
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
    sqlite_store.insert_run(_make_run("run-source-cleanup"))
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
    sqlite_store.insert_run(active)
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
    sqlite_store.insert_run(run)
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

    sqlite_store.insert_run(run)
    stored = sqlite_store.get_run(run.run_id)

    assert stored is not None
    assert stored.run_id == run.run_id
    assert stored.status == RunStatus.QUEUED


def test_update_status_and_events_persist() -> None:
    run = _make_run("run-events")
    sqlite_store.insert_run(run)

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

def test_update_status_running_clears_terminal_finished_at_for_replay() -> None:
    run = _make_run("run-replay")
    run.status = RunStatus.SUCCEEDED
    run.finished_at = datetime.datetime.now(datetime.timezone.utc)
    sqlite_store.insert_run(run)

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
    sqlite_store.insert_run(run)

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


def _training_row() -> dict[str, object]:
    result = {"status": "candidate_created", "preference_vector": [0.1, -0.1]}
    row: dict[str, object] = {
        "schema_version": "inverse_training_run_v1",
        "domain_id": "ranking_v1",
        "status": "candidate_created",
        "cohort_fingerprint": "cohort",
        "event_watermark": 2,
        "edge_set_fingerprint": "edges",
        "rating_scale_version": "application-interest-v1",
        "compiler_version": "preference-compiler-v1",
        "compiler_policy_fingerprint": "compiler",
        "decision_learning_policy_fingerprint": "decision",
        "optimizer_policy_fingerprint": "optimizer",
        "activation_policy_fingerprint": "activation",
        "baseline_policy_fingerprint": "baseline",
        "ranking_contract_fingerprint": "ranking",
        "embedding_model": "model",
        "embedding_contract_fingerprint": "embedding",
        "embedding_dimension": 2,
        "learned_alpha": 0.05,
        "parent_policy_kind": "zero_residual",
        "parent_policy_ref": "zero_residual:baseline",
        "problem_fingerprint": "problem",
        "evaluation_fingerprint": "evaluation",
        "result_json": result,
    }
    row["training_run_id"] = build_training_run_identity(row)
    return row


def _snapshot_row(training_run_id: str, *, vector: list[float], suffix: str = "") -> dict[str, object]:
    row: dict[str, object] = {
        "schema_version": "ranking_policy_snapshot_v1",
        "domain_id": "ranking_v1",
        "status": "candidate",
        "runtime_contract_fingerprint": "runtime",
        "baseline_policy_fingerprint": "baseline",
        "ranking_contract_fingerprint": "ranking",
        "embedding_model": "model",
        "embedding_contract_fingerprint": "embedding",
        "embedding_dimension": 2,
        "learned_alpha": 0.05,
        "preference_vector_norm_bound": 1.0,
        "parent_policy_kind": "zero_residual",
        "parent_policy_ref": "zero_residual:baseline",
        "preference_vector_json": vector,
        "preference_vector_fingerprint": f"vector{suffix}",
        "training_run_id": training_run_id,
        "event_watermark": 2,
        "cohort_fingerprint": "cohort",
        "edge_set_fingerprint": "edges",
        "rating_scale_version": "application-interest-v1",
        "compiler_version": "preference-compiler-v1",
        "compiler_policy_fingerprint": "compiler",
        "decision_learning_policy_fingerprint": "decision",
        "optimizer_policy_fingerprint": "optimizer",
        "activation_policy_fingerprint": "activation",
        "problem_fingerprint": "problem",
        "solver_metadata_json": {"solver": "CLARABEL"},
        "evaluation_version": "episode-grouped-v1",
        "evaluation_fingerprint": "evaluation",
        "evaluation_json": {"passed": True},
    }
    fingerprint, snapshot_id = build_policy_snapshot_identity(row)
    row["payload_fingerprint"] = fingerprint
    row["policy_snapshot_id"] = snapshot_id
    return row


def _snapshot_row_for_runtime(
    training: dict[str, object],
    *,
    runtime_contract_fingerprint: str,
    vector: list[float],
    suffix: str,
) -> dict[str, object]:
    row = _snapshot_row(str(training["training_run_id"]), vector=vector, suffix=suffix)
    row["runtime_contract_fingerprint"] = runtime_contract_fingerprint
    row["event_watermark"] = training["event_watermark"]
    row.pop("payload_fingerprint")
    row.pop("policy_snapshot_id")
    fingerprint, snapshot_id = build_policy_snapshot_identity(row)
    row["payload_fingerprint"] = fingerprint
    row["policy_snapshot_id"] = snapshot_id
    return row


def _optimization_projection_row(training: dict[str, object]) -> dict[str, object]:
    return {
        "settings_revision": "settings-revision-1",
        "ranking_mode": "personalized",
        "personalization_strength": 0.05,
        "evidence_head_fingerprint": "evidence-head-1",
        "event_watermark": int(training["event_watermark"]),
        "source_rating_event_ids": ["rating-event-1"],
        "rating_evidence_rows": [
            {
                "source_rating_event_id": "rating-event-1",
                "run_id": "run-1",
                "alternative_id": "alternative-1",
                "job_label": "Data Analyst at Example",
                "source_job_url": "https://example.com/job-1",
                "displayed_rank": 1,
                "baseline_fit": 0.8,
                "baseline_fit_label": "Strong",
                "rating": 5,
                "rated_at": "2026-07-23T08:00:00+00:00",
            }
        ],
    }


def _persist_candidate_attempt(
    training: dict[str, object], snapshot: dict[str, object] | None
) -> dict[str, object]:
    return sqlite_store.persist_candidate_attempt(
        training,
        snapshot,
        _optimization_projection_row(training),
    )


def _reset_preference_projection_migration(conn: sqlite3.Connection) -> None:
    conn.execute(
        "DELETE FROM integration_migrations WHERE migration_key = ?",
        (sqlite_store._PREFERENCE_OPTIMIZATION_PROJECTION_MIGRATION,),
    )
    conn.execute(
        "DELETE FROM pipeline_settings WHERE setting_key IN (?, ?)",
        (
            "preference_optimization.ranking_mode",
            "preference_optimization.personalization_strength",
        ),
    )
    conn.execute("DROP INDEX IF EXISTS one_active_ranking_policy_per_domain")
    conn.execute("DROP TABLE IF EXISTS preference_optimization_runs")
    conn.commit()


def _activation_provenance(**overrides: str) -> dict[str, str]:
    return {
        "current_runtime_contract_fingerprint": "runtime",
        "current_compiler_policy_fingerprint": "compiler",
        "current_decision_learning_policy_fingerprint": "decision",
        "current_optimizer_policy_fingerprint": "optimizer",
        "current_activation_policy_fingerprint": "activation",
        **overrides,
    }


def test_preference_projection_migration_backfills_legacy_run_and_defaults() -> None:
    db_path = Path(sqlite_store._local_sqlite_path())
    training = _training_row()
    training["created_at"] = "2026-07-23T08:00:00+00:00"
    with sqlite_store._sqlite_connection(db_path) as conn:
        sqlite_store._ensure_local_preference_policy_tables(conn)
        original_user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        _reset_preference_projection_migration(conn)
        sqlite_store._insert_policy_row(
            conn,
            "inverse_training_runs",
            sqlite_store._TRAINING_COLUMNS,
            training,
        )
        sqlite_store._apply_preference_optimization_projection_migration(conn)

        public_id = build_preference_optimization_run_id(str(training["training_run_id"]))
        row = conn.execute(
            "SELECT historical_snapshot_status, settings_revision, "
            "source_rating_event_ids_json, rating_evidence_rows_json "
            "FROM preference_optimization_runs WHERE preference_optimization_run_id = ?",
            (public_id,),
        ).fetchone()
        settings = dict(
            conn.execute(
                "SELECT setting_key, setting_value_json FROM pipeline_settings "
                "WHERE setting_key LIKE 'preference_optimization.%'"
            ).fetchall()
        )

        assert row == ("legacy_unavailable", None, "[]", "[]")
        assert json.loads(settings["preference_optimization.ranking_mode"]) == "baseline"
        assert json.loads(
            settings["preference_optimization.personalization_strength"]
        ) == pytest.approx(0.05)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == original_user_version
        assert conn.execute(
            "SELECT 1 FROM integration_migrations WHERE migration_key = ?",
            (sqlite_store._PREFERENCE_OPTIMIZATION_PROJECTION_MIGRATION,),
        ).fetchone() is not None


def test_preference_projection_migration_keeps_compatible_active_and_retires_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = Path(sqlite_store._local_sqlite_path())
    training = _training_row()
    training["created_at"] = "2026-07-23T08:00:00+00:00"
    compatible = _snapshot_row(
        str(training["training_run_id"]), vector=[0.1, -0.1], suffix="-compatible"
    )
    compatible.update(
        status="active",
        runtime_contract_fingerprint="runtime-compatible",
        created_at="2026-07-23T08:00:00+00:00",
        activated_at="2026-07-23T08:01:00+00:00",
    )
    incompatible = _snapshot_row(
        str(training["training_run_id"]), vector=[-0.1, 0.1], suffix="-incompatible"
    )
    incompatible.update(
        status="active",
        runtime_contract_fingerprint="runtime-incompatible",
        created_at="2026-07-23T08:00:30+00:00",
        activated_at="2026-07-23T08:02:00+00:00",
    )
    monkeypatch.setattr(
        sqlite_store,
        "_snapshot_matches_current_preference_runtime",
        lambda snapshot, context: snapshot["runtime_contract_fingerprint"]
        == "runtime-compatible",
    )

    with sqlite_store._sqlite_connection(db_path) as conn:
        sqlite_store._ensure_local_preference_policy_tables(conn)
        _reset_preference_projection_migration(conn)
        sqlite_store._insert_policy_row(
            conn,
            "inverse_training_runs",
            sqlite_store._TRAINING_COLUMNS,
            training,
        )
        sqlite_store._insert_policy_row(
            conn,
            "ranking_policy_snapshots",
            sqlite_store._SNAPSHOT_COLUMNS,
            compatible,
        )
        sqlite_store._insert_policy_row(
            conn,
            "ranking_policy_snapshots",
            sqlite_store._SNAPSHOT_COLUMNS,
            incompatible,
        )
        conn.execute(
            "CREATE UNIQUE INDEX one_active_ranking_policy "
            "ON ranking_policy_snapshots (domain_id, runtime_contract_fingerprint) "
            "WHERE status = 'active'"
        )
        conn.commit()

        sqlite_store._apply_preference_optimization_projection_migration(conn)

        statuses = dict(
            conn.execute(
                "SELECT policy_snapshot_id, status FROM ranking_policy_snapshots"
            ).fetchall()
        )
        settings = dict(
            conn.execute(
                "SELECT setting_key, setting_value_json FROM pipeline_settings "
                "WHERE setting_key LIKE 'preference_optimization.%'"
            ).fetchall()
        )
        assert statuses[str(compatible["policy_snapshot_id"])] == "active"
        assert statuses[str(incompatible["policy_snapshot_id"])] == "retired"
        assert json.loads(settings["preference_optimization.ranking_mode"]) == "personalized"
        assert json.loads(
            settings["preference_optimization.personalization_strength"]
        ) == pytest.approx(0.05)
        assert conn.execute(
            "SELECT COUNT(*) FROM policy_activation_events "
            "WHERE reason_code = 'domain_single_active_migration'"
        ).fetchone()[0] == 1
        indexes = {
            row[1] for row in conn.execute("PRAGMA index_list(ranking_policy_snapshots)")
        }
        assert "one_active_ranking_policy" not in indexes
        assert "one_active_ranking_policy_per_domain" in indexes


def test_preference_projection_migration_failure_is_atomic() -> None:
    db_path = Path(sqlite_store._local_sqlite_path())
    malformed = _training_row()
    malformed["training_run_id"] = "bad-training-id"
    malformed["created_at"] = "2026-07-23T08:00:00+00:00"
    with sqlite_store._sqlite_connection(db_path) as conn:
        sqlite_store._ensure_local_preference_policy_tables(conn)
        _reset_preference_projection_migration(conn)
        sqlite_store._insert_policy_row(
            conn,
            "inverse_training_runs",
            sqlite_store._TRAINING_COLUMNS,
            malformed,
        )
        conn.commit()

        with pytest.raises(ValueError, match="training_run_id"):
            sqlite_store._apply_preference_optimization_projection_migration(conn)

        assert conn.execute(
            "SELECT 1 FROM integration_migrations WHERE migration_key = ?",
            (sqlite_store._PREFERENCE_OPTIMIZATION_PROJECTION_MIGRATION,),
        ).fetchone() is None
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'preference_optimization_runs'"
        ).fetchone() is None
        assert conn.execute(
            "SELECT COUNT(*) FROM pipeline_settings "
            "WHERE setting_key LIKE 'preference_optimization.%'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT status FROM inverse_training_runs WHERE training_run_id = ?",
            (malformed["training_run_id"],),
        ).fetchone()[0] == "candidate_created"


def test_preference_policy_schema_enforces_immutable_payload_and_one_active() -> None:
    training = _training_row()
    sqlite_store.persist_inverse_training_result(training)
    first = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1], suffix="-a")
    second = _snapshot_row(str(training["training_run_id"]), vector=[-0.1, 0.1], suffix="-b")
    sqlite_store.insert_ranking_policy_candidate(first)
    sqlite_store.insert_ranking_policy_candidate(second)

    sqlite_store.activate_ranking_policy_candidate(
        str(first["policy_snapshot_id"]),
        expected_parent_ref="zero_residual:baseline",
        acted_by="operator",
        **_activation_provenance(),
    )

    db_path = Path(sqlite_store._local_sqlite_path())
    with sqlite_store._sqlite_connection(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE ranking_policy_snapshots SET learned_alpha = 0.1 WHERE policy_snapshot_id = ?",
                (first["policy_snapshot_id"],),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE ranking_policy_snapshots SET status = 'active' WHERE policy_snapshot_id = ?",
                (second["policy_snapshot_id"],),
            )


def test_preference_policy_lifecycle_is_atomic_and_auditable() -> None:
    training = _training_row()
    sqlite_store.persist_inverse_training_result(training)
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])
    sqlite_store.insert_ranking_policy_candidate(snapshot)

    activated = sqlite_store.activate_ranking_policy_candidate(
        str(snapshot["policy_snapshot_id"]),
        expected_parent_ref="zero_residual:baseline",
        acted_by="operator",
        **_activation_provenance(),
    )
    resolved = sqlite_store.resolve_active_ranking_policy("ranking_v1", "runtime")
    inspected = sqlite_store.inspect_ranking_policy_lifecycle("ranking_v1")

    assert activated["status"] == "active"
    assert resolved is not None
    assert resolved["policy_snapshot_id"] == snapshot["policy_snapshot_id"]
    assert [event["action"] for event in inspected["events"]] == ["activate"]

    rolled_back = sqlite_store.rollback_ranking_policy(
        "ranking_v1",
        expected_active=str(snapshot["policy_snapshot_id"]),
        target="zero_residual",
        acted_by="operator",
    )

    assert rolled_back["status"] == "zero_residual"
    assert sqlite_store.resolve_active_ranking_policy("ranking_v1", "runtime") is None


def test_activation_marks_candidate_stale_when_evidence_head_changed() -> None:
    training = _training_row()
    training["result_json"] = {
        **training["result_json"],
        "evidence_head_fingerprint": "head-before",
    }
    training["training_run_id"] = build_training_run_identity(training)
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])
    _persist_candidate_attempt(training, snapshot)

    with pytest.raises(ValueError, match="candidate evidence changed"):
        sqlite_store.activate_ranking_policy_candidate(
            str(snapshot["policy_snapshot_id"]),
            expected_parent_ref="zero_residual:baseline",
            evidence_head_fingerprint="head-after",
            acted_by="operator",
            **_activation_provenance(),
        )

    lifecycle = sqlite_store.inspect_ranking_policy_lifecycle("ranking_v1")
    assert lifecycle["snapshots"][0]["status"] == "stale"
    assert lifecycle["events"][0]["reason_code"] == "evidence_changed"
    assert sqlite_store.resolve_active_ranking_policy("ranking_v1", "runtime") is None


@pytest.mark.parametrize(
    ("changed_field", "reason_code", "message"),
    (
        (
            "current_runtime_contract_fingerprint",
            "runtime_contract_changed",
            "candidate runtime contract changed",
        ),
        (
            "current_compiler_policy_fingerprint",
            "compiler_policy_changed",
            "candidate compiler policy changed",
        ),
        (
            "current_activation_policy_fingerprint",
            "activation_policy_changed",
            "candidate activation policy changed",
        ),
        (
            "current_optimizer_policy_fingerprint",
            "optimizer_policy_changed",
            "candidate optimizer policy changed",
        ),
        (
            "current_decision_learning_policy_fingerprint",
            "decision_learning_policy_changed",
            "candidate decision learning policy changed",
        ),
    ),
)
def test_activation_marks_candidate_stale_when_current_provenance_changed(
    changed_field: str,
    reason_code: str,
    message: str,
) -> None:
    training = _training_row()
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])
    _persist_candidate_attempt(training, snapshot)

    with pytest.raises(ValueError, match=message):
        sqlite_store.activate_ranking_policy_candidate(
            str(snapshot["policy_snapshot_id"]),
            expected_parent_ref="zero_residual:baseline",
            acted_by="operator",
            **_activation_provenance(**{changed_field: "changed"}),
        )

    lifecycle = sqlite_store.inspect_ranking_policy_lifecycle("ranking_v1")
    assert lifecycle["snapshots"][0]["status"] == "stale"
    assert lifecycle["events"][0]["reason_code"] == reason_code


def test_concurrent_sibling_activation_has_one_winner() -> None:
    training = _training_row()
    sqlite_store.persist_inverse_training_result(training)
    snapshots = [
        _snapshot_row(str(training["training_run_id"]), vector=vector, suffix=suffix)
        for vector, suffix in (([0.1, -0.1], "-a"), ([-0.1, 0.1], "-b"))
    ]
    for snapshot in snapshots:
        sqlite_store.insert_ranking_policy_candidate(snapshot)

    def activate(snapshot_id: str) -> str:
        try:
            sqlite_store.activate_ranking_policy_candidate(
                snapshot_id,
                expected_parent_ref="zero_residual:baseline",
                acted_by="operator",
                **_activation_provenance(),
            )
        except ValueError as exc:
            return str(exc)
        return "active"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(
            executor.map(activate, [str(snapshot["policy_snapshot_id"]) for snapshot in snapshots])
        )

    lifecycle = sqlite_store.inspect_ranking_policy_lifecycle("ranking_v1")
    assert sorted(outcomes) == ["active", "candidate parent changed"]
    assert [row["status"] for row in lifecycle["snapshots"]].count("active") == 1
    assert [row["status"] for row in lifecycle["snapshots"]].count("stale") == 1


def test_activation_event_failure_rolls_back_candidate_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    training = _training_row()
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])
    _persist_candidate_attempt(training, snapshot)
    monkeypatch.setattr(
        sqlite_store,
        "_append_policy_event",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("event failed")),
    )

    with pytest.raises(RuntimeError, match="event failed"):
        sqlite_store.activate_ranking_policy_candidate(
            str(snapshot["policy_snapshot_id"]),
            expected_parent_ref="zero_residual:baseline",
            acted_by="operator",
            **_activation_provenance(),
        )

    lifecycle = sqlite_store.inspect_ranking_policy_lifecycle("ranking_v1")
    assert lifecycle["snapshots"][0]["status"] == "candidate"
    assert lifecycle["events"] == []


def test_rollback_restores_exact_learned_snapshot_then_zero_residual() -> None:
    training = _training_row()
    sqlite_store.persist_inverse_training_result(training)
    first = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1], suffix="-a")
    sqlite_store.insert_ranking_policy_candidate(first)
    sqlite_store.activate_ranking_policy_candidate(
        str(first["policy_snapshot_id"]),
        expected_parent_ref="zero_residual:baseline",
        acted_by="operator",
        **_activation_provenance(),
    )
    second = _snapshot_row(str(training["training_run_id"]), vector=[-0.1, 0.1], suffix="-b")
    second["parent_policy_kind"] = "learned"
    second["parent_policy_ref"] = f"learned:{first['policy_snapshot_id']}"
    fingerprint, snapshot_id = build_policy_snapshot_identity(second)
    second["payload_fingerprint"] = fingerprint
    second["policy_snapshot_id"] = snapshot_id
    sqlite_store.insert_ranking_policy_candidate(second)
    sqlite_store.activate_ranking_policy_candidate(
        str(second["policy_snapshot_id"]),
        expected_parent_ref=str(second["parent_policy_ref"]),
        acted_by="operator",
        **_activation_provenance(),
    )

    sqlite_store.rollback_ranking_policy(
        "ranking_v1",
        expected_active=str(second["policy_snapshot_id"]),
        target=str(first["policy_snapshot_id"]),
        acted_by="operator",
    )
    restored = sqlite_store.resolve_active_ranking_policy("ranking_v1", "runtime")

    assert restored is not None
    assert restored["payload_fingerprint"] == first["payload_fingerprint"]
    assert restored["preference_vector_json"] == first["preference_vector_json"]

    sqlite_store.rollback_ranking_policy(
        "ranking_v1",
        expected_active=str(first["policy_snapshot_id"]),
        target="zero_residual",
        acted_by="operator",
    )
    assert sqlite_store.resolve_active_ranking_policy("ranking_v1", "runtime") is None

def test_training_and_candidate_insert_is_atomic_and_idempotent() -> None:
    training = _training_row()
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])

    first = _persist_candidate_attempt(training, snapshot)
    second = _persist_candidate_attempt(training, snapshot)

    assert first == second
    lifecycle = sqlite_store.inspect_ranking_policy_lifecycle("ranking_v1")
    assert len(lifecycle["training_runs"]) == 1
    assert len(lifecycle["snapshots"]) == 1


def test_preference_optimization_projection_is_persisted_and_immutable() -> None:
    training = _training_row()
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])

    persisted = _persist_candidate_attempt(training, snapshot)
    public_id = build_preference_optimization_run_id(str(training["training_run_id"]))

    assert persisted["optimization_run"]["preference_optimization_run_id"] == public_id
    assert sqlite_store.list_preference_optimization_runs()[0][
        "preference_optimization_run_id"
    ] == public_id
    assert sqlite_store.get_preference_optimization_run(public_id)[
        "policy_snapshot_id"
    ] == snapshot["policy_snapshot_id"]

    db_path = Path(sqlite_store._local_sqlite_path())
    with sqlite_store._sqlite_connection(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable optimization run"):
            conn.execute(
                "UPDATE preference_optimization_runs SET settings_revision = 'changed' "
                "WHERE preference_optimization_run_id = ?",
                (public_id,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="optimization run history"):
            conn.execute(
                "DELETE FROM preference_optimization_runs "
                "WHERE preference_optimization_run_id = ?",
                (public_id,),
            )


def test_preference_optimization_projection_rejects_duplicate_source_events_atomically() -> None:
    training = _training_row()
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])
    projection = _optimization_projection_row(training)
    projection["source_rating_event_ids"] = ["rating-event-1", "rating-event-1"]

    with pytest.raises(ValueError, match="ordered unique"):
        sqlite_store.persist_candidate_attempt(training, snapshot, projection)

    assert sqlite_store.list_preference_optimization_runs() == []
    assert sqlite_store.inspect_ranking_policy_lifecycle("ranking_v1")["training_runs"] == []


def test_preference_optimization_hide_is_idempotent_and_directly_traceable() -> None:
    training = _training_row()
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])
    persisted = _persist_candidate_attempt(training, snapshot)
    public_id = str(persisted["optimization_run"]["preference_optimization_run_id"])

    first = sqlite_store.hide_preference_optimization_run(public_id)
    second = sqlite_store.hide_preference_optimization_run(public_id)

    assert first == second
    assert first["hidden_at"] is not None
    assert first["hidden_by"] == "local_workspace"
    assert sqlite_store.list_preference_optimization_runs() == []
    assert sqlite_store.get_preference_optimization_run(public_id)["hidden_at"] == first["hidden_at"]
    events = sqlite_store.get_process_events("optimization", "ranking_v1")["events"]
    assert [event.operation for event in events].count("optimization_run_hidden") == 1


def test_preference_optimization_hide_blocks_active_policy_owner() -> None:
    training = _training_row()
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])
    persisted = _persist_candidate_attempt(training, snapshot)
    sqlite_store.activate_ranking_policy_candidate(
        str(snapshot["policy_snapshot_id"]),
        expected_parent_ref="zero_residual:baseline",
        acted_by="operator",
        **_activation_provenance(),
    )

    with pytest.raises(ValueError, match="active_policy_must_be_inactivated"):
        sqlite_store.hide_preference_optimization_run(
            str(persisted["optimization_run"]["preference_optimization_run_id"])
        )

    assert len(sqlite_store.list_preference_optimization_runs()) == 1


def test_public_run_activation_replaces_incompatible_domain_active_policy() -> None:
    first_training = _training_row()
    first_snapshot = _snapshot_row_for_runtime(
        first_training,
        runtime_contract_fingerprint="runtime-old",
        vector=[0.1, -0.1],
        suffix="-old",
    )
    first = _persist_candidate_attempt(first_training, first_snapshot)["optimization_run"]
    sqlite_store.activate_preference_optimization_run(
        str(first["preference_optimization_run_id"]),
        expected_parent_ref="zero_residual:baseline",
        **_activation_provenance(current_runtime_contract_fingerprint="runtime-old"),
    )

    second_training = _training_row()
    second_training["event_watermark"] = 3
    second_training.pop("training_run_id")
    second_training["training_run_id"] = build_training_run_identity(second_training)
    second_snapshot = _snapshot_row_for_runtime(
        second_training,
        runtime_contract_fingerprint="runtime-new",
        vector=[-0.1, 0.1],
        suffix="-new",
    )
    second = _persist_candidate_attempt(second_training, second_snapshot)["optimization_run"]

    activated = sqlite_store.activate_preference_optimization_run(
        str(second["preference_optimization_run_id"]),
        expected_parent_ref="zero_residual:baseline",
        **_activation_provenance(current_runtime_contract_fingerprint="runtime-new"),
    )

    lifecycle = sqlite_store.inspect_ranking_policy_lifecycle(
        "ranking_v1", runtime_contract_fingerprint="runtime-new"
    )
    assert activated["policy_status"] == "active"
    assert lifecycle["domain_active_snapshot"]["policy_snapshot_id"] == second_snapshot[
        "policy_snapshot_id"
    ]
    assert lifecycle["compatible_active_snapshot"]["policy_snapshot_id"] == second_snapshot[
        "policy_snapshot_id"
    ]
    assert sqlite_store.resolve_active_ranking_policy("ranking_v1", "runtime-old") is None
    assert sqlite_store.resolve_active_ranking_policy("ranking_v1", "runtime-new") is not None
    assert sqlite_store.get_preference_optimization_run(
        str(first["preference_optimization_run_id"])
    )["policy_status"] == "retired"
    assert {event["acted_by"] for event in lifecycle["events"]} == {"local_workspace"}


def test_public_run_activation_rejects_hidden_run_without_mutation() -> None:
    training = _training_row()
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])
    run = _persist_candidate_attempt(training, snapshot)["optimization_run"]
    public_id = str(run["preference_optimization_run_id"])
    sqlite_store.hide_preference_optimization_run(public_id)

    with pytest.raises(ValueError, match="optimization_run_hidden"):
        sqlite_store.activate_preference_optimization_run(
            public_id,
            expected_parent_ref="zero_residual:baseline",
            **_activation_provenance(),
        )

    assert sqlite_store.get_preference_optimization_run(public_id)["policy_status"] == "candidate"


def test_public_run_inactivation_is_fixed_target_and_preserves_ranking_mode() -> None:
    training = _training_row()
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])
    run = _persist_candidate_attempt(training, snapshot)["optimization_run"]
    public_id = str(run["preference_optimization_run_id"])
    sqlite_store.activate_preference_optimization_run(
        public_id,
        expected_parent_ref="zero_residual:baseline",
        **_activation_provenance(),
    )
    db_path = Path(sqlite_store._local_sqlite_path())
    with sqlite_store._sqlite_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO pipeline_settings "
            "(setting_key, setting_value_json, updated_by, updated_at) VALUES (?, ?, ?, ?)",
            (
                "preference_optimization.ranking_mode",
                json.dumps("personalized"),
                "test",
                "2026-07-23T08:00:00+00:00",
            ),
        )
        conn.commit()

    result = sqlite_store.inactivate_preference_optimization_run(
        public_id,
        expected_active_snapshot_id=str(snapshot["policy_snapshot_id"]),
    )

    assert result["policy_status"] == "retired"
    assert sqlite_store.resolve_active_ranking_policy("ranking_v1", "runtime") is None
    lifecycle = sqlite_store.inspect_ranking_policy_lifecycle("ranking_v1")
    assert lifecycle["events"][-1]["reason_code"] == "manual_inactivation"
    assert lifecycle["events"][-1]["acted_by"] == "local_workspace"
    with sqlite_store._sqlite_connection(db_path) as conn:
        mode = conn.execute(
            "SELECT setting_value_json FROM pipeline_settings "
            "WHERE setting_key = 'preference_optimization.ranking_mode' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()[0]
    assert json.loads(mode) == "personalized"


def test_lifecycle_distinguishes_domain_active_from_compatible_active() -> None:
    training = _training_row()
    snapshot = _snapshot_row_for_runtime(
        training,
        runtime_contract_fingerprint="runtime-old",
        vector=[0.1, -0.1],
        suffix="-old",
    )
    run = _persist_candidate_attempt(training, snapshot)["optimization_run"]
    sqlite_store.activate_preference_optimization_run(
        str(run["preference_optimization_run_id"]),
        expected_parent_ref="zero_residual:baseline",
        **_activation_provenance(current_runtime_contract_fingerprint="runtime-old"),
    )

    lifecycle = sqlite_store.inspect_ranking_policy_lifecycle(
        "ranking_v1", runtime_contract_fingerprint="runtime-new"
    )

    assert lifecycle["domain_active_snapshot"]["policy_snapshot_id"] == snapshot[
        "policy_snapshot_id"
    ]
    assert lifecycle["compatible_active_snapshot"] is None
    assert sqlite_store.resolve_active_ranking_policy("ranking_v1", "runtime-new") is None


def test_reject_exact_retry_does_not_append_second_event_and_reason_conflicts() -> None:
    training = _training_row()
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])
    _persist_candidate_attempt(training, snapshot)

    sqlite_store.reject_ranking_policy_candidate(
        str(snapshot["policy_snapshot_id"]), acted_by="operator", reason="bad_metrics"
    )
    sqlite_store.reject_ranking_policy_candidate(
        str(snapshot["policy_snapshot_id"]), acted_by="operator", reason="bad_metrics"
    )
    with pytest.raises(ValueError, match="conflicting rejection reason"):
        sqlite_store.reject_ranking_policy_candidate(
            str(snapshot["policy_snapshot_id"]), acted_by="operator", reason="other"
        )

    lifecycle = sqlite_store.inspect_ranking_policy_lifecycle("ranking_v1")
    assert [event["action"] for event in lifecycle["events"]] == ["reject"]


def test_cv_version_lookup_and_markdown_round_trip() -> None:
    run_job_id = _create_normalized_run_with_jobs(
        "run-cv", [{"title": "CV Job", "job_url": "https://example.com/job-1"}]
    )[0]
    row = {
        "version_id": "ver-1",
        "run_id": "run-cv",
        "job_url": "https://example.com/job-1",
        "fit_classification": "strong",
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "cv_generation_model": "gpt-test",
        "cv_prompt_version": "v1",
        "cv_schema_version": "cv_doc_v1",
        "cv_structured_json": json.dumps({"schema_version": "cv_doc_v1"}),
        "cv_markdown": "# CV",
        "cv_generation_input_fingerprint": "fp-1",
        "cv_generation_reuse_status": "new",
    }

    sqlite_store.insert_cv_version_row(row)

    rows = sqlite_store.list_cvs_for_run("run-cv")
    indexed = sqlite_store.lookup_reusable_cv_versions(["fp-1"], limit=10)
    markdown = sqlite_store.get_cv_markdown("ver-1")

    assert len(rows) == 1
    assert rows[0]["version_id"] == "ver-1"
    assert indexed["fp-1"]["version_id"] == "ver-1"
    assert markdown == "# CV"


def test_cv_version_quality_warnings_round_trip() -> None:
    run_job_id = _create_normalized_run_with_jobs(
        "run-cv-warnings", [{"title": "Warning Job", "job_url": "https://example.com/warning"}]
    )[0]
    pdf_bytes = b"%PDF-1.7\nquality warning fixture\n"
    envelope = {
        "contract_version": "1",
        "artifact_version_id": "cv-warning-1",
        "content_checksum": hashlib.sha256(b"# Warning CV").hexdigest(),
        "outcome": "warning",
        "warnings": ["missing_nonessential_requirement"],
        "trace_id": "trace-warning-1",
        "trim_count": 1,
        "render_proof": {
            "render_status": "pass",
            "renderer_status": "rendered",
            "page_count": 1,
            "page_fit_status": "pass",
            "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
            "content_sha256": hashlib.sha256(b"# Warning CV").hexdigest(),
            "template_sha256": "c" * 64,
            "render_config_fingerprint": "d" * 64,
            "renderer_contract_version": "fitcv_native_render_v1",
            "native_page_geometry": "A4",
            "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
        },
    }
    sqlite_store.insert_cv_version_row({
        "version_id": "cv-warning-1",
        "run_job_id": run_job_id,
        "generation_status": "generated",
        "cv_markdown": "# Warning CV",
        "content_checksum": hashlib.sha256(b"# Warning CV").hexdigest(),
        "pdf_content_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
        "pdf_content_blob": pdf_bytes,
        "quality_warnings_json": json.dumps(envelope),
    })

    version = sqlite_store.list_cv_versions(run_job_id)[0]
    assert version["quality_warnings"]["evidence_state"] == "passed"
    assert version["quality_warnings"]["trace_id"] == envelope["trace_id"]
    assert version["quality_warnings"]["render_proof"] == {
        **envelope["render_proof"],
        "result_phase": "complete",
    }
    assert version["quality_warnings"]["render_proof"]["page_geometry"] == envelope["render_proof"]["page_geometry"]
    assert version["quality_warnings"]["outcome"] == envelope["outcome"]
    assert version["quality_warnings"]["warnings"] == envelope["warnings"]
    assert version["outcome_status"] == "generated"
    assert version["evidence_state"] == "passed"


def test_cv_version_projection_marks_unbound_warning_evidence_missing() -> None:
    run_job_id = _create_normalized_run_with_jobs(
        "run-cv-missing-evidence", [{"title": "Legacy Job", "job_url": "https://example.com/legacy"}]
    )[0]
    sqlite_store.insert_cv_version_row({
        "version_id": "cv-legacy-review",
        "run_job_id": run_job_id,
        "generation_status": "review_required",
        "cv_markdown": "# Legacy CV",
        "quality_warnings_json": json.dumps({
            "contract_version": "1",
            "artifact_version_id": "wrong-version",
            "content_checksum": "wrong-checksum",
            "evidence_state": "passed",
            "outcome": "warning",
            "warnings": ["legacy_review"],
        }),
    })

    version = sqlite_store.list_cv_versions(run_job_id)[0]
    assert version["quality_warnings"]["evidence_state"] == "missing"
    assert version["outcome_status"] == "review_required"
    assert version["evidence_state"] == "missing"


def test_delete_archived_runs_prunes_old_rows_only() -> None:
    old_run = _make_run("run-old")
    recent_run = _make_run("run-recent")
    active_run = _make_run("run-active")
    now = datetime.datetime.now(datetime.timezone.utc)
    old_run.archived_at = now - datetime.timedelta(days=10)
    old_run.archived_by = "admin"
    old_run.status = RunStatus.SUCCEEDED
    recent_run.archived_at = now - datetime.timedelta(days=1)
    recent_run.archived_by = "admin"
    recent_run.status = RunStatus.SUCCEEDED

    for run in (old_run, recent_run, active_run):
        sqlite_store.insert_run(run)

    summary = sqlite_store.delete_archived_runs(older_than_days=5)

    assert summary["deleted_count"] == 1
    assert sqlite_store.get_run("run-old") is None
    assert sqlite_store.get_run("run-recent") is not None
    assert sqlite_store.get_run("run-active") is not None

def test_insert_run_uses_normalized_pipeline_runs_without_legacy_json_table() -> None:
    run = _make_run("run-normalized")

    sqlite_store.insert_run(run)

    database_path = Path(sqlite_store._local_sqlite_path())
    with sqlite3.connect(database_path) as connection:
        tables = {
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "pipeline_runs" in tables
        assert "local_pipeline_runs" not in tables
        assert connection.execute(
            "SELECT backend_status FROM pipeline_runs WHERE run_id = ?", (run.run_id,)
        ).fetchone() == ("queued",)

def test_create_run_bundle_is_atomic_and_creates_five_stages_and_stable_jobs() -> None:
    run = _make_run("run-bundle")
    jobs = [
        {"title": "zeta", "company": "Z", "job_url": "https://example.com/z"},
        {"title": "Alpha", "company": "A", "job_url": "https://example.com/a"},
    ]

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
            "candidate_profile_json": json.dumps({"preferences": {}}),
            "settings_revision": "settings-1",
            "settings_snapshot_json": "{}",
        },
        jobs=jobs,
    )

    assert result["run_id"] == run.run_id
    assert len(result["run_job_ids"]) == 2
    assert len(set(result["run_job_ids"])) == 2
    assert [row["stage_id"] for row in sqlite_store.list_run_stages(run.run_id)] == [
        "enrichment", "screening", "shortlisting", "ranking", "cv-generation"
    ]
    assert [row["title"] for row in sqlite_store.query_run_jobs(run.run_id)["items"]] == [
        "Alpha", "zeta"
    ]



def test_cv_generation_filter_includes_analysis_without_double_counting() -> None:
    run = _make_run("run-combined-cv-stage")
    created = sqlite_store.create_run_bundle(
        run,
        input_resource={"candidate_profile_name": "Profile", "candidate_profile_json": "{}"},
        jobs=[
            {"title": "Analysis only", "job_url": "https://example.com/analysis"},
            {"title": "Generated", "job_url": "https://example.com/generated"},
        ],
    )
    analysis_id, generated_id = created["run_job_ids"]
    with sqlite3.connect(sqlite_store._local_sqlite_path()) as connection:
        for run_job_id, stage_id, status in (
            (analysis_id, "cv-analysis", "passed"),
            (generated_id, "cv-analysis", "passed"),
            (generated_id, "cv-generation", "generated"),
        ):
            connection.execute(
                """INSERT INTO run_job_stage_results
                   (run_job_id, stage_id, status, evidence_json)
                   VALUES (?, ?, ?, '{}')
                   ON CONFLICT(run_job_id, stage_id) DO UPDATE SET status=excluded.status""",
                (run_job_id, stage_id, status),
            )
        connection.commit()

    combined = sqlite_store.query_run_jobs(run.run_id, page_size=20, stage="cv-generation")
    analysis = sqlite_store.query_run_jobs(run.run_id, page_size=20, stage="cv-analysis")
    sqlite_store.set_bookmark(analysis_id)
    bookmarked_generation = sqlite_store.query_bookmarks(stage="cv-generation", page_size=20)

    assert combined["total"] == 2
    assert {item["title"] for item in combined["items"]} == {"Analysis only", "Generated"}
    assert next(item for item in combined["items"] if item["title"] == "Generated")["stage_id"] == "cv-generation"
    assert analysis["total"] == 2
    assert next(item for item in analysis["items"] if item["title"] == "Analysis only")["stage_summaries"][-2:] == [
        {"stage_id": "cv-analysis", "status": "passed"},
        {"stage_id": "cv-generation", "status": "pending"},
    ]
    assert bookmarked_generation["total"] == 1
    assert bookmarked_generation["items"][0]["stage_id"] == "cv-analysis"
    assert bookmarked_generation["items"][0]["stage_summaries"][-2:] == [
        {"stage_id": "cv-analysis", "status": "passed"},
        {"stage_id": "cv-generation", "status": "pending"},
    ]


def test_legacy_cv_analysis_history_remains_readable_and_resume_safe() -> None:
    run = _make_run("run-legacy-cv-analysis")
    created = sqlite_store.create_run_bundle(
        run,
        input_resource={"candidate_profile_name": "Profile", "candidate_profile_json": "{}"},
        jobs=[{"title": "Legacy analyst", "job_url": "https://example.com/legacy"}],
    )
    run_job_id = created["run_job_ids"][0]
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            "UPDATE run_stage_executions SET ordinal=6 WHERE run_id=? AND stage_id='cv-generation'",
            (run.run_id,),
        )
        conn.execute(
            """INSERT OR IGNORE INTO run_stage_executions
               (run_id, stage_id, ordinal, status, error_code)
               VALUES (?, 'cv-analysis', 5, 'pending', NULL)""",
            (run.run_id,),
        )
        conn.execute(
            """UPDATE run_stage_executions SET status='failed', error_code='legacy_failure'
               WHERE run_id=? AND stage_id='cv-analysis'""",
            (run.run_id,),
        )
        conn.execute(
            """INSERT INTO run_job_stage_results
               (run_job_id, stage_id, status, outcome_code, evidence_json)
               VALUES (?, 'cv-analysis', 'failed', 'legacy_failure', ?)""",
            (run_job_id, json.dumps({"historical": True})),
        )
        conn.commit()

    before = sqlite_store.get_run_detail(run.run_id)
    assert before is not None
    assert before["progress"]["total"] == 6
    assert next(stage for stage in before["stages"] if stage["stage_id"] == "cv-analysis")["label"] == "CV Analysis"
    listed = next(
        item for item in sqlite_store.query_runs(page=1, page_size=20)["items"]
        if item["run_id"] == run.run_id
    )
    assert listed["progress"]["total"] == 6
    legacy_rows = sqlite_store.query_run_jobs(run.run_id, page_size=20, stage="cv-analysis")
    assert legacy_rows["total"] == 1
    assert legacy_rows["items"][0]["stage_id"] == "cv-analysis"

    sqlite_store.persist_pipeline_snapshot(
        run.run_id,
        {
            "total_jobs": 1,
            "completed_stages": ["cv-analysis", "cv-generation"],
            "stage_transition_artifacts": {
                "stages": {
                    "cv-analysis": {"status": "completed"},
                    "cv-generation": {"status": "completed"},
                }
            },
            "export_results": [
                {
                    "job_outcome": {
                        "job_key": "input:0",
                        "stage": "cv-analysis",
                        "outcome": "accepted",
                    }
                },
                {
                    "job_outcome": {
                        "job_key": "input:0",
                        "stage": "cv-generation",
                        "outcome": "accepted",
                    }
                },
            ],
        },
        run_status=RunStatus.RUNNING,
        snapshot_at=datetime.datetime(2026, 12, 7, tzinfo=datetime.timezone.utc),
    )

    stages = {row["stage_id"]: row for row in sqlite_store.list_run_stages(run.run_id)}
    assert len(stages) == 6
    assert stages["cv-analysis"]["status"] == "failed"
    assert stages["cv-analysis"]["error_code"] == "legacy_failure"
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        legacy_result = conn.execute(
            "SELECT status, outcome_code, evidence_json FROM run_job_stage_results "
            "WHERE run_job_id=? AND stage_id='cv-analysis'",
            (run_job_id,),
        ).fetchone()
        generation_result = conn.execute(
            "SELECT status FROM run_job_stage_results "
            "WHERE run_job_id=? AND stage_id='cv-generation'",
            (run_job_id,),
        ).fetchone()
    assert tuple(legacy_result) == ("failed", "legacy_failure", json.dumps({"historical": True}))
    assert tuple(generation_result) == ("generated",)
    after = sqlite_store.get_run(run.run_id)
    assert after is not None
    assert after.progress_total == 6

def test_query_run_jobs_sorts_by_valid_score_before_pagination() -> None:
    run = _make_run("run-score-sort")
    jobs = [
        {"title": "Alpha", "job_url": "https://example.com/a", "ai_score": 0.2},
        {"title": "Zulu", "job_url": "https://example.com/z", "ai_score": 0.9},
        {"title": "No Score", "job_url": "https://example.com/n", "score_status": "unscored"},
    ]
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": json.dumps(jobs),
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Profile",
            "candidate_profile_json": "{}",
            "settings_revision": "settings-1",
            "settings_snapshot_json": "{}",
        },
        jobs=jobs,
    )

    assert [row["title"] for row in sqlite_store.query_run_jobs(run.run_id)["items"]] == [
        "Zulu", "Alpha", "No Score"
    ]
    assert [row["title"] for row in sqlite_store.query_run_jobs(run.run_id, sort="title_asc")["items"]] == [
        "Alpha", "No Score", "Zulu"
    ]


def test_query_run_jobs_applies_title_include_and_exclude_filters_before_counts() -> None:
    run = _make_run("run-title-filters")
    jobs = [
        {"title": "Working Student – AI Analytics", "job_url": "https://example.com/ai"},
        {"title": "Duales Studium – AI Engineering", "job_url": "https://example.com/duales"},
        {"title": "Retail Analytics Intern", "job_url": "https://example.com/retail"},
        {"title": "AI/ML Engineer", "job_url": "https://example.com/ml"},
    ]
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": json.dumps(jobs),
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Profile",
            "candidate_profile_json": "{}",
            "settings_revision": "settings-1",
            "settings_snapshot_json": "{}",
        },
        jobs=jobs,
    )

    result = sqlite_store.query_run_jobs(
        run.run_id,
        page_size=20,
        stage="all",
        job_title_include=["AI"],
        job_title_exclude=["duales"],
    )
    assert [row["title"] for row in result["items"]] == [
        "AI/ML Engineer", "Working Student – AI Analytics"
    ]
    assert result["total"] == 2

    exported = list(sqlite_store.iter_run_jobs_for_export(
        run.run_id,
        stage="all",
        job_title_include=["AI"],
        job_title_exclude=["duales"],
    ))
    assert {row["title"] for row in exported} == {
        "AI/ML Engineer", "Working Student – AI Analytics"
    }


def test_query_and_export_support_boolean_title_expressions() -> None:
    run = _make_run("run-boolean-title-filters")
    jobs = [
        {"title": "AI Analytics Engineer", "job_url": "https://example.com/ai-analytics"},
        {"title": "AI Engineer", "job_url": "https://example.com/ai"},
        {"title": "Business Analytics Manager", "job_url": "https://example.com/business-analytics"},
        {"title": "Business Operations Manager", "job_url": "https://example.com/business-ops"},
    ]
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": json.dumps(jobs),
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Profile",
            "candidate_profile_json": "{}",
            "settings_revision": "settings-1",
            "settings_snapshot_json": "{}",
        },
        jobs=jobs,
    )

    page_and = sqlite_store.query_run_jobs(
        run.run_id,
        page_size=20,
        stage="all",
        sort="title_asc",
        job_title_include=['"AI" AND "Analytics"'],
    )
    page_or = sqlite_store.query_run_jobs(
        run.run_id,
        stage="all",
        sort="title_asc",
        page_size=20,
        job_title_include=['"AI" OR "Business Analytics"'],
        job_title_exclude=['"Business Operations"'],
    )
    exported_or = list(sqlite_store.iter_run_jobs_for_export(
        run.run_id,
        stage="all",
        sort="title_asc",
        job_title_include=['"AI" OR "Business Analytics"'],
        job_title_exclude=['"Business Operations"'],
    ))

    assert [row["title"] for row in page_and["items"]] == ["AI Analytics Engineer"]
    expected_or_titles = [
        "AI Analytics Engineer",
        "AI Engineer",
        "Business Analytics Manager",
    ]
    assert [row["title"] for row in page_or["items"]] == expected_or_titles
    assert [row["title"] for row in exported_or] == expected_or_titles


def test_query_and_export_preserve_duplicate_url_occurrences() -> None:
    run_id = "run-duplicate-url-occurrences"
    run_job_ids = _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "AI Analyst", "job_url": "https://example.com/same", "marker": "first"},
            {"title": "AI Engineer", "job_url": "https://example.com/same", "marker": "second"},
        ],
    )

    page = sqlite_store.query_run_jobs(
        run_id,
        page_size=20,
        stage="all",
        job_title_include=["AI"],
    )
    exported = list(
        sqlite_store.iter_run_jobs_for_export(
            run_id,
            stage="all",
            job_title_include=["AI"],
        )
    )

    assert len(run_job_ids) == 2
    assert [row["run_job_id"] for row in page["items"]] == [row["run_job_id"] for row in exported]
    assert [row["source_snapshot"]["marker"] for row in exported] == ["first", "second"]


def test_query_uses_stable_identity_before_url_for_structured_and_export_payloads() -> None:
    from fitcv.enrich import load_run_structured_jobs

    run_id = "run-stable-identity-hydration"
    run_job_ids = _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "AI Analyst", "job_url": "https://example.com/same"},
            {"title": "AI Engineer", "job_url": "https://example.com/same"},
        ],
    )
    load_run_structured_jobs(
        [{
            "run_job_id": run_job_ids[0],
            "job_url": "https://example.com/same",
            "location": "Only the analyst row",
            "ai_score": 0.1,
        }],
        run_id,
        {},
    )
    sqlite_store.update_run_results_export(
        run_id,
        json.dumps({
            "results": [
                {"run_job_id": run_job_ids[0], "job_url": "https://example.com/same", "ai_score": 0.1},
                {"run_job_id": run_job_ids[1], "job_url": "https://example.com/same", "ai_score": 0.9},
            ]
        }),
    )

    rows = sqlite_store.query_run_jobs(run_id, page_size=20, stage="all")["items"]

    rows_by_id = {row["run_job_id"]: row for row in rows}
    assert rows_by_id[run_job_ids[0]]["location"] == "Only the analyst row"
    assert rows_by_id[run_job_ids[1]]["location"] != "Only the analyst row"
    assert rows_by_id[run_job_ids[0]]["ai_score"] == 0.1
    assert rows_by_id[run_job_ids[1]]["ai_score"] == 0.9


def test_structured_hydration_preserves_duplicate_url_occurrences() -> None:
    from fitcv.enrich import load_run_structured_jobs

    run_id = "run-duplicate-structured-occurrences"
    run_job_ids = _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "First", "job_url": "https://example.com/same"},
            {"title": "Second", "job_url": "https://example.com/same"},
        ],
    )
    load_run_structured_jobs(
        [
            {"run_job_id": run_job_ids[0], "job_url": "https://example.com/same", "location": "First location"},
            {"run_job_id": run_job_ids[1], "job_url": "https://example.com/same", "location": "Second location"},
        ],
        run_id,
        {},
    )

    rows = sqlite_store.query_run_jobs(run_id, page_size=20, stage="all")["items"]
    rows_by_id = {row["run_job_id"]: row for row in rows}
    assert rows_by_id[run_job_ids[0]]["location"] == "First location"
    assert rows_by_id[run_job_ids[1]]["location"] == "Second location"


def test_stable_identity_does_not_fall_back_to_legacy_url_payload() -> None:
    from fitcv.enrich import load_run_structured_jobs

    run_id = "run-no-legacy-url-fallback"
    run_job_ids = _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "First", "job_url": "https://example.com/same"},
            {"title": "Second", "job_url": "https://example.com/same"},
        ],
    )
    load_run_structured_jobs([], run_id, {})
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            """
            INSERT INTO run_structured_jobs(run_id, job_url, payload_json, enriched_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                run_id,
                "https://example.com/same",
                json.dumps({"job_url": "https://example.com/same", "location": "legacy"}),
                "",
            ),
        )
        conn.commit()

    rows = sqlite_store.query_run_jobs(run_id, page_size=20, stage="all")["items"]
    rows_by_id = {row["run_job_id"]: row for row in rows}
    assert rows_by_id[run_job_ids[0]]["location"] != "legacy"
    assert rows_by_id[run_job_ids[1]]["location"] != "legacy"


def test_structured_fingerprint_does_not_cross_hydrate_duplicate_occurrences() -> None:
    from fitcv.enrich import load_run_structured_jobs

    run_id = "run-duplicate-fingerprint-structured"
    run_job_ids = _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "First", "job_url": "https://example.com/same"},
            {"title": "Second", "job_url": "https://example.com/same"},
        ],
    )
    shared_fingerprint = "shared-fingerprint"
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        for run_job_id in run_job_ids:
            snapshot = json.loads(
                conn.execute(
                    "SELECT source_snapshot_json FROM run_jobs WHERE run_job_id=?",
                    (run_job_id,),
                ).fetchone()[0]
            )
            snapshot["raw_job_fingerprint"] = shared_fingerprint
            conn.execute(
                "UPDATE run_jobs SET source_snapshot_json=? WHERE run_job_id=?",
                (json.dumps(snapshot), run_job_id),
            )
        conn.commit()
    load_run_structured_jobs(
        [{
            "run_job_id": run_job_ids[0],
            "job_url": "https://example.com/same",
            "raw_job_fingerprint": shared_fingerprint,
            "location": "First only",
        }],
        run_id,
        {},
    )

    rows = sqlite_store.query_run_jobs(run_id, page_size=20, stage="all")["items"]
    rows_by_id = {row["run_job_id"]: row for row in rows}
    assert rows_by_id[run_job_ids[0]]["location"] == "First only"
    assert rows_by_id[run_job_ids[1]]["location"] != "First only"


def test_export_hydrates_selected_jobs_in_bounded_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = "run-export-hydration-batches"
    _create_normalized_run_with_jobs(
        run_id,
        [{"title": f"Job {index:03d}", "job_url": f"https://example.com/{index}"} for index in range(450)],
    )
    original_hydrate = sqlite_store._hydrate_run_job_ids
    batch_sizes: list[int] = []

    def capture_batch_size(*args: object, **kwargs: object) -> list[dict[str, object]]:
        run_job_ids = args[2]
        batch_sizes.append(len(run_job_ids))
        return original_hydrate(*args, **kwargs)

    monkeypatch.setattr(sqlite_store, "_hydrate_run_job_ids", capture_batch_size)

    exported = list(sqlite_store.iter_run_jobs_for_export(run_id, stage="all"))

    assert len(exported) == 450
    assert len(batch_sizes) > 1
    assert max(batch_sizes) <= 200


def test_export_selection_and_hydration_share_one_read_snapshot() -> None:
    run_id = "run-export-selection-snapshot"
    run_job_ids = _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "Passed Job", "job_url": "https://example.com/passed"},
            {"title": "Rejected Job", "job_url": "https://example.com/rejected"},
        ],
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        for run_job_id in run_job_ids:
            conn.execute(
                """INSERT INTO run_job_stage_results
                   (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (run_job_id, "screening", "passed", "passed", "eligible", "{}"),
            )
        conn.commit()

    exported_iterator = sqlite_store.iter_run_jobs_for_export(
        run_id,
        stage="screening",
        result_bucket="passed",
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            "UPDATE run_job_stage_results SET status=? WHERE stage_id=?",
            ("rejected", "screening"),
        )
        conn.commit()

    exported = list(exported_iterator)

    assert [row["result_bucket"] for row in exported] == ["passed", "passed"]


def test_approve_all_synonym_suggestions_uses_cross_type_revision_snapshot() -> None:
    for run_id in ("run-approve-all-skills", "run-approve-all-domain"):
        sqlite_store.insert_run(_make_run(run_id))
    sqlite_store.ingest_synonym_suggestions([
        {"synonym_type": "skills", "alias": "JS", "canonical": "JavaScript", "run_id": "run-approve-all-skills", "evidence": {}},
        {"synonym_type": "domain", "alias": "BI", "canonical": "Business Intelligence", "run_id": "run-approve-all-domain", "evidence": {}},
    ])
    expected = {}
    for synonym_type in ("skills", "domain"):
        policy = sqlite_store.get_synonym_policy(synonym_type)
        expected[synonym_type] = {
            "expected_draft_revision": policy["draft_revision"],
            "expected_active_bundle_revision_id": policy["active_bundle_revision_id"],
        }

    summary = sqlite_store.approve_all_synonym_suggestions(
        synonym_type=None,
        search="",
        expected_revisions=expected,
        acted_by="admin",
    )

    assert summary["selected_count"] == 2
    assert summary["approved_count"] == 2
    assert summary["blocked_count"] == 0
    assert sqlite_store.query_synonym_suggestions(review_status="pending")["total"] == 0
    assert {item["policy_effect"] for item in sqlite_store.query_synonym_suggestions(review_status="approved")["items"]} == {"active"}


def test_approve_all_synonym_suggestions_rejects_stale_cross_type_revision() -> None:
    sqlite_store.insert_run(_make_run("run-approve-all-stale"))
    sqlite_store.ingest_synonym_suggestions([
        {"synonym_type": "skills", "alias": "JS", "canonical": "JavaScript", "run_id": "run-approve-all-stale", "evidence": {}},
    ])
    with pytest.raises(ValueError, match="revision_conflict"):
        sqlite_store.approve_all_synonym_suggestions(
            expected_revisions={"skills": {
                "expected_draft_revision": 999,
                "expected_active_bundle_revision_id": None,
            }},
            acted_by="admin",
        )
    assert sqlite_store.query_synonym_suggestions(review_status="pending")["total"] == 1


def test_query_runs_searches_normalized_public_fields() -> None:
    run = _make_run("run-search-id")
    run.run_name = "Straße Run"
    run.candidate_profile_source = "Profile Identity"
    sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "Ｆｉｌｅ.JSON",
            "media_type": "application/json",
            "jobs_snapshot_json": json.dumps([{"title": "Job", "job_url": "https://example.test/job"}]),
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Profile Name",
            "candidate_profile_json": json.dumps({"name": "Profile Name"}),
            "settings_revision": "settings-1",
            "settings_snapshot_json": "{}",
        },
        jobs=[{"title": "Job", "job_url": "https://example.test/job"}],
    )

    assert sqlite_store.query_runs(search="  ｓｔｒａｓｓｅ  ") ["total"] == 1
    assert sqlite_store.query_runs(search=" file.json ")["total"] == 1
    assert sqlite_store.query_runs(search="profile identity")["total"] == 1


def test_query_runs_counts_search_matches_across_views_and_pages() -> None:
    def add_run(run_id: str, *, archived: bool, matches: bool) -> None:
        run = _make_run(run_id)
        run.run_name = "Matching Run" if matches else "Other Run"
        if archived:
            run.status = RunStatus.SUCCEEDED
            run.archived_at = datetime.datetime(2026, 9, 1, tzinfo=datetime.timezone.utc)
        sqlite_store.create_run_bundle(
            run,
            input_resource={
                "original_filename": f"{run_id}.json",
                "media_type": "application/json",
                "jobs_snapshot_json": json.dumps([{"title": "Job", "job_url": f"https://example.test/{run_id}"}]),
                "jobs_manifest_json": "{}",
                "candidate_profile_name": "Profile",
                "candidate_profile_json": json.dumps({"name": "Profile"}),
                "settings_revision": "settings-1",
                "settings_snapshot_json": "{}",
            },
            jobs=[{"title": "Job", "job_url": f"https://example.test/{run_id}"}],
        )

    add_run("run-match-active-1", archived=False, matches=True)
    add_run("run-match-active-2", archived=False, matches=True)
    add_run("run-match-archived", archived=True, matches=True)
    add_run("run-other-active", archived=False, matches=False)

    active = sqlite_store.query_runs(view="active", search="matching", page=2)
    archived = sqlite_store.query_runs(view="archived", search="matching")
    all_runs = sqlite_store.query_runs(view="all", search="matching")

    assert active["items"] == []
    assert active["total"] == 2
    assert active["active_count"] == 2
    assert active["archived_count"] == 1
    assert archived["total"] == 1
    assert archived["active_count"] == 2
    assert archived["archived_count"] == 1
    assert all_runs["total"] == 3
    assert all_runs["active_count"] == 2
    assert all_runs["archived_count"] == 1


def test_query_runs_escapes_literal_like_wildcards() -> None:
    for run_id, run_name in (("run-percent", "100% match"), ("run-underscore", "under_score")):
        run = _make_run(run_id)
        run.run_name = run_name
        sqlite_store.insert_run(run)

    assert sqlite_store.query_runs(search="100% match")["total"] == 1
    assert sqlite_store.query_runs(search="under_score")["total"] == 1
    assert sqlite_store.query_runs(search="100")["total"] == 1


def test_query_runs_includes_reconciliation_projection_for_large_pages() -> None:
    sqlite_store.insert_run(_make_run("run-projection-inputs"))

    result = sqlite_store.query_runs(view="all", page=1, page_size=500)

    assert result["page_size"] == 500
    reconciliation = result["items"][0]["_reconciliation"]
    assert reconciliation["row_revision"] == 1
    assert reconciliation["queue_job_id"] is None
    assert reconciliation["has_events"] is False


def test_query_runs_projects_summary_without_hydrating_full_compatibility_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _make_run("run-summary-projection")
    run.status = RunStatus.SUCCEEDED
    run.completed_stages = ["ranking"]
    run.results_export_json = json.dumps({"summary": "available"})
    sqlite_store.insert_run(run)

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
    sqlite_store.insert_run(run)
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
    sqlite_store.insert_run(run)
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
    sqlite_store.insert_run(_make_run("run-read-only"))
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
    sqlite_store.ensure_control_plane_database(database_path, database_path.with_name("missing-profile.yaml"))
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
    sqlite_store.insert_run(run)

    result = sqlite_store.update_run_status(
        run.run_id,
        RunStatus.RUNNING,
        expected_row_revision=999,
    )

    assert result["persistence_status"] == "degraded"
    assert result["degradation_reason"] == "run_revision_conflict"
    assert sqlite_store.get_run(run.run_id).status is RunStatus.QUEUED


def test_process_event_delivery_claims_are_atomic_and_expire() -> None:
    from fitcv_cp.models import build_process_event

    event = build_process_event(
        process_type="pipeline",
        process_id="run-delivery-claims",
        operation="pipeline_start",
        state="recorded",
        level="info",
        message="started",
    )
    sqlite_store.append_process_event(event, delivery_sinks=("langfuse",))

    first = sqlite_store.claim_process_event_deliveries(limit=1, lease_seconds=30, worker_id="worker-a")
    second = sqlite_store.claim_process_event_deliveries(limit=1, lease_seconds=30, worker_id="worker-b")
    assert len(first) == 1
    assert second == []
    assert sqlite_store.append_process_event(event, delivery_sinks=("langfuse",))["persistence_status"] == "persisted"

    assert sqlite_store.record_process_event_delivery(
        event.event_id, "langfuse", "failed", "timeout", claim_id=first[0]["claim_id"]
    ) is True
    assert sqlite_store.record_process_event_delivery(
        event.event_id, "langfuse", "delivered", None, claim_id=first[0]["claim_id"]
    ) is False
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute(
            "UPDATE process_event_deliveries SET next_attempt_at=? WHERE event_id=? AND sink=?",
            ("2000-01-01T00:00:00+00:00", event.event_id, "langfuse"),
        )
        conn.commit()
    reclaimed = sqlite_store.claim_process_event_deliveries(limit=1, lease_seconds=1, worker_id="worker-c")
    assert len(reclaimed) == 1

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

def _decision_records(*, target_alternative: str = "job-1"):
    from fitcv.decision_feedback import (
        DecisionAlternative,
        DecisionEpisode,
        DecisionRatingEvent,
        RatingEventType,
        RatingValue,
    )

    now = datetime.datetime(2026, 7, 16, tzinfo=datetime.timezone.utc)
    episode = DecisionEpisode(
        episode_id="episode-1",
        domain_id="ranking_v1",
        run_id="run-feedback",
        preference_context_fingerprint="preference",
        qualification_context_fingerprint="qualification",
        ranking_contract_fingerprint="ranking",
        embedding_contract_fingerprint="embedding",
        baseline_policy_fingerprint="baseline",
        embedding_model="model",
        embedding_dimension=2,
        rating_scale_version="application-interest-v1",
        candidate_set_fingerprint="candidates",
        source_stage_artifact_fingerprint="source",
        created_at=now,
    )
    alternatives = (
        DecisionAlternative(
            episode_id=episode.episode_id,
            alternative_id="job-1",
            displayed_rank=1,
            baseline_fit=0.9,
            baseline_fit_label="strong",
            normalized_embedding_json="[1.0,0.0]",
            embedding_vector_fingerprint="vector",
            source_job_url="https://example.test/1",
            shortlist_origin="vector_search",
            created_at=now,
        ),
    )
    event = DecisionRatingEvent(
        event_sequence=None,
        event_id=str(uuid.uuid4()),
        episode_id=episode.episode_id,
        alternative_id=target_alternative,
        event_type=RatingEventType.SET_RATING,
        rating=RatingValue.FOUR,
        rating_scale_version=episode.rating_scale_version,
        acted_by="local_operator",
        created_at=now,
    )
    return episode, alternatives, event


def test_decision_feedback_ledger_is_atomic_ordered_and_append_only() -> None:
    from dataclasses import replace
    from fitcv.decision_feedback import RatingValue

    episode, alternatives, event = _decision_records()
    sqlite_store.materialize_episode_and_append_rating(episode, alternatives, event)
    _, _, second = _decision_records()
    later = episode.created_at + datetime.timedelta(minutes=1)
    repeated_episode = replace(episode, created_at=later)
    repeated_alternatives = tuple(replace(item, created_at=later) for item in alternatives)
    second = replace(second, event_id=str(uuid.uuid4()), rating=RatingValue.FIVE, created_at=later)
    sqlite_store.materialize_episode_and_append_rating(repeated_episode, repeated_alternatives, second)

    events = sqlite_store.list_decision_rating_events_for_run("run-feedback")
    assert [item.event_sequence for item in events] == [1, 2]
    assert [int(item.rating) for item in events if item.rating is not None] == [4, 5]

    db_path = Path(sqlite_store._local_sqlite_path())
    with sqlite_store._sqlite_connection(db_path) as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE decision_rating_events SET acted_by = 'other'")


def test_decision_feedback_first_write_rolls_back_on_unknown_alternative() -> None:
    episode, alternatives, event = _decision_records(target_alternative="missing")
    with pytest.raises(ValueError, match="unknown decision alternative"):
        sqlite_store.materialize_episode_and_append_rating(episode, alternatives, event)

    db_path = Path(sqlite_store._local_sqlite_path())
    with sqlite_store._sqlite_connection(db_path) as conn:
        sqlite_store._ensure_local_decision_feedback_tables(conn)
        assert conn.execute("SELECT COUNT(*) FROM decision_episodes").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM decision_episode_alternatives").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM decision_rating_events").fetchone()[0] == 0

def test_decision_evidence_head_characterization_and_request_loading() -> None:
    from dataclasses import replace

    from fitcv.shortlist_runtime import build_contract_fingerprint

    episode, alternatives, event = _decision_records()
    event = replace(event, event_id="event-fixed")
    sqlite_store.materialize_episode_and_append_rating(episode, alternatives, event)

    expected_payload = {
        "schema_version": "decision_evidence_head_v1",
        "domain_id": "ranking_v1",
        "event_watermark": 1,
        "episodes": [
            {
                "episode_id": "episode-1",
                "domain_id": "ranking_v1",
                "preference_context_fingerprint": "preference",
                "qualification_context_fingerprint": "qualification",
                "ranking_contract_fingerprint": "ranking",
                "embedding_contract_fingerprint": "embedding",
                "baseline_policy_fingerprint": "baseline",
                "embedding_model": "model",
                "embedding_dimension": 2,
                "rating_scale_version": "application-interest-v1",
                "candidate_set_fingerprint": "candidates",
                "source_stage_artifact_fingerprint": "source",
                "alternatives": [
                    {
                        "alternative_id": "job-1",
                        "displayed_rank": 1,
                        "baseline_fit": 0.9,
                        "baseline_fit_label": "strong",
                        "normalized_embedding": [1.0, 0.0],
                        "embedding_vector_fingerprint": "vector",
                        "shortlist_origin": "vector_search",
                    }
                ],
                "events": [
                    {
                        "event_sequence": 1,
                        "event_id": "event-fixed",
                        "episode_id": "episode-1",
                        "alternative_id": "job-1",
                        "event_type": "set_rating",
                        "rating": 4,
                        "rating_scale_version": "application-interest-v1",
                    }
                ],
            }
        ],
    }
    head = sqlite_store.get_decision_evidence_head("ranking_v1")
    assert head == {
        **expected_payload,
        "evidence_head_fingerprint": build_contract_fingerprint(expected_payload),
    }

    request = sqlite_store.load_inverse_optimization_request("ranking_v1")
    assert request.schema_version == "inverse_optimization_request_v1"
    assert request.event_watermark == 1
    assert len(request.episodes) == 1
    training_episode = request.episodes[0]
    assert training_episode.episode.run_id == "run-feedback"
    assert training_episode.alternatives[0].source_job_url == "https://example.test/1"
    assert training_episode.events[0].acted_by == "local_operator"
    assert training_episode.events_loaded_through_sequence == 1
    assert training_episode.evaluation_context is None


def test_inverse_request_marks_every_episode_loaded_through_global_watermark() -> None:
    from dataclasses import replace

    first_episode, first_alternatives, first_event = _decision_records()
    sqlite_store.materialize_episode_and_append_rating(
        first_episode, first_alternatives, first_event
    )

    second_episode = replace(
        first_episode,
        episode_id="episode-2",
        run_id="run-feedback-2",
    )
    second_alternatives = tuple(
        replace(alternative, episode_id=second_episode.episode_id)
        for alternative in first_alternatives
    )
    second_event = replace(
        first_event,
        event_id=str(uuid.uuid4()),
        episode_id=second_episode.episode_id,
    )
    sqlite_store.materialize_episode_and_append_rating(
        second_episode, second_alternatives, second_event
    )

    request = sqlite_store.load_inverse_optimization_request("ranking_v1")

    assert request.event_watermark == 2
    assert {
        item.events_loaded_through_sequence for item in request.episodes
    } == {request.event_watermark}


def test_policy_lifecycle_inspection_limits_in_sql_and_marks_rollback_eligibility() -> None:
    first_training = _training_row()
    first_snapshot = _snapshot_row(str(first_training["training_run_id"]), vector=[0.1, -0.1])
    first = _persist_candidate_attempt(first_training, first_snapshot)["snapshot"]
    sqlite_store.activate_ranking_policy_candidate(
        str(first["policy_snapshot_id"]),
        expected_parent_ref=str(first["parent_policy_ref"]),
        acted_by="operator",
        **_activation_provenance(),
    )

    second_training = _training_row()
    second_training["problem_fingerprint"] = "problem-2"
    second_training["training_run_id"] = build_training_run_identity(second_training)
    second_snapshot = _snapshot_row(
        str(second_training["training_run_id"]), vector=[0.2, -0.2], suffix="-2"
    )
    second_snapshot["parent_policy_kind"] = "learned"
    second_snapshot["parent_policy_ref"] = f"learned:{first['policy_snapshot_id']}"
    second_snapshot["payload_fingerprint"], second_snapshot["policy_snapshot_id"] = (
        build_policy_snapshot_identity(second_snapshot)
    )
    second = _persist_candidate_attempt(second_training, second_snapshot)["snapshot"]
    sqlite_store.activate_ranking_policy_candidate(
        str(second["policy_snapshot_id"]),
        expected_parent_ref=str(second["parent_policy_ref"]),
        acted_by="operator",
        **_activation_provenance(),
    )

    inspected = sqlite_store.inspect_ranking_policy_lifecycle("ranking_v1", limit=1)
    assert len(inspected["training_runs"]) == 1
    assert len(inspected["snapshots"]) == 1
    assert len(inspected["events"]) == 1
    assert inspected["snapshots"][0]["policy_snapshot_id"] == second["policy_snapshot_id"]
    assert inspected["active_snapshot"]["policy_snapshot_id"] == second["policy_snapshot_id"]

    unbounded = sqlite_store.inspect_ranking_policy_lifecycle("ranking_v1")
    first_row = next(
        row for row in unbounded["snapshots"]
        if row["policy_snapshot_id"] == first["policy_snapshot_id"]
    )
    assert first_row["rollback_eligible"] is True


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
    )
    second = build_process_event(
        process_type="pipeline", process_id="append-recovery", operation="step",
        state="progress", level="info", message="appended", event_id="appended-event",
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
    sqlite_store.ensure_control_plane_database(
        Path(sqlite_store._local_sqlite_path()), tmp_path / "missing-profile.yaml"
    )
    assert list(sqlite_store._process_event_journal_dir("pipeline", "startup-recovery").glob("*.json")) == []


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


def test_run_job_pages_return_unfiltered_full_population_cv_outcomes() -> None:
    run_id = "run-cv-outcome-totals"
    job_ids = _create_normalized_run_with_jobs(
        run_id, [{"title": f"Job {index}"} for index in range(9)]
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
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.executemany(
            "INSERT INTO run_job_stage_results(run_job_id, stage_id, status, evidence_json) "
            "VALUES (?, ?, ?, '{}')",
            [(job_ids[index], stage_id, status) for index, stage_id, status in result_rows],
        )
        conn.commit()

    expected = {
        "total": 9,
        "passed": 4,
        "rejected": 1,
        "skipped": 3,
        "accepted": 1,
        "review_required": 1,
        "not_validated": 0,
        "pdf_failed": 1,
        "failed": 1,
        "analysis_only": 1,
        "running": 1,
    }
    unfiltered = sqlite_store.query_run_jobs(run_id, page_size=10)
    filtered = sqlite_store.query_run_jobs(
        run_id, page_size=10, search="no matching job", stage="ranking", result_bucket="rejected"
    )

    assert unfiltered["cv_outcomes"] == expected
    assert filtered["items"] == []
    assert filtered["cv_outcomes"] == expected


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


def test_candidate_attempt_process_event_is_atomic(monkeypatch: pytest.MonkeyPatch) -> None:
    training = _training_row()
    snapshot = _snapshot_row(str(training["training_run_id"]), vector=[0.1, -0.1])

    persisted = _persist_candidate_attempt(training, snapshot)
    page = sqlite_store.get_process_events("optimization", "ranking_v1")

    assert persisted["snapshot"] is not None
    assert [(event.operation, event.state) for event in page["events"]] == [("candidate_create", "succeeded")]

    failing_training = _training_row()
    failing_training["event_watermark"] = 3
    failing_training.pop("training_run_id")
    failing_training["training_run_id"] = build_training_run_identity(failing_training)
    failing_snapshot = _snapshot_row(str(failing_training["training_run_id"]), vector=[0.2, -0.2], suffix="-atomic")
    original_insert = sqlite_store._insert_process_event
    monkeypatch.setattr(
        sqlite_store,
        "_insert_process_event",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("event failed")),
    )
    with pytest.raises(RuntimeError, match="event failed"):
        _persist_candidate_attempt(failing_training, failing_snapshot)
    monkeypatch.setattr(sqlite_store, "_insert_process_event", original_insert)

    lifecycle = sqlite_store.inspect_ranking_policy_lifecycle("ranking_v1")
    assert len(lifecycle["training_runs"]) == 1
    assert len(lifecycle["snapshots"]) == 1


def _create_normalized_run_with_jobs(run_id: str, jobs: list[dict[str, object]]) -> list[str]:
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


def test_job_collections_expose_rate_only_for_decision_feedback_alternatives() -> None:
    run_id = "run-rate-capabilities"
    run_job_ids = _create_normalized_run_with_jobs(
        run_id,
        [
            {"title": "Eligible", "job_url": "https://example.com/eligible"},
            {"title": "Ineligible", "job_url": "https://example.com/ineligible"},
        ],
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        for run_job_id, fingerprint in zip(run_job_ids, ("eligible-fp", "ineligible-fp")):
            row = conn.execute(
                "SELECT source_snapshot_json FROM run_jobs WHERE run_job_id=?", (run_job_id,)
            ).fetchone()
            snapshot = json.loads(str(row[0]))
            snapshot["raw_job_fingerprint"] = fingerprint
            conn.execute(
                "UPDATE run_jobs SET source_snapshot_json=? WHERE run_job_id=?",
                (json.dumps(snapshot), run_job_id),
            )
        conn.commit()
    sqlite_store.update_run_results_export(
        run_id,
        json.dumps(
            {
                "schema_version": "results_job_ledger_v4",
                "decision_feedback_source": {
                    "schema_version": "decision_feedback_source_v1",
                    "alternatives": [{"alternative_id": "eligible-fp"}],
                },
            }
        ),
    )
    for run_job_id in run_job_ids:
        sqlite_store.set_bookmark(run_job_id)

    run_items = {
        item["title"]: item
        for item in sqlite_store.query_run_jobs(run_id, page_size=20)["items"]
    }
    bookmark_items = {
        item["title"]: item
        for item in sqlite_store.query_bookmarks(page_size=20)["items"]
    }

    assert run_items["Eligible"]["capabilities"]["rate"] is True
    assert run_items["Ineligible"]["capabilities"]["rate"] is False
    assert bookmark_items["Eligible"]["capabilities"]["rate"] is True
    assert bookmark_items["Ineligible"]["capabilities"]["rate"] is False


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
    sqlite_store.insert_run(run)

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
    sqlite_store.insert_run(run)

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
    sqlite_store.insert_run(run)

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
    sqlite_store.insert_run(run)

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
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 9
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
    sqlite_store.insert_run(run)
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

    sqlite_store.insert_run(run)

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

    sqlite_store.insert_run(run)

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

    sqlite_store.insert_run(run)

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
        sqlite_store.insert_run(run)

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

    sqlite_store.insert_run(run)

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
        sqlite_store.insert_run(run)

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
    sqlite_store.insert_run(recent)
    sqlite_store.insert_run(old)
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
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 9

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
