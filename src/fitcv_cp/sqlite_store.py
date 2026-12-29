"""@meta
name: sqlite_store
type: module
domain: runtime
ownership: infrastructure
responsibility:
  - SQLite-only control-plane store helpers.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

from __future__ import annotations

import datetime
import dataclasses
import base64
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, Callable, Optional
from urllib.parse import quote

from fitcv.candidate_ingest import CandidateIngestError, validate_candidate_source_upload
from fitcv.persistence import get_local_sqlite_path
from fitcv.shortlist_runtime import build_contract_fingerprint
from fitcv.ranking_contract import normalize_score_state
from fitcv.rule_filter import evaluate_title_filter, normalize_title_keywords
from fitcv.reuse_law_engine import (
    build_indexed_reuse_key,
    eligible_source_scopes,
    verify_indexed_reuse_candidate,
)
from fitcv.pipeline_stages.common import job_identity_index_keys, job_identity_keys
from fitcv_cp.backend_runtime import get_backend_runtime
from fitcv_cp.checkpoint_storage import decode_checkpoint_from_storage, encode_checkpoint_for_storage
from fitcv_cp.candidate_profile_seeds import build_candidate_profile_seeds
from fitcv_cp.company_catalog import BUNDLED_CATALOG_REVISION, BUNDLED_COMPANY_CATALOG, validate_catalog
from fitcv.job_sources import JobSourceError, build_trusted_provider_config, validate_trusted_provider_config
from fitcv.candidate import (
    attach_managed_candidate_profile_provenance,
    canonical_candidate_checksum,
    validate_candidate_profile_v2,
)
from fitcv_cp.models import (
    JobStageStatus,
    PipelineRun,
    ProcessEvent,
    ProcessEventIntegrityConflict,
    ResultBucket,
    RunEvent,
    RunStatus,
    build_process_event,
)
from fitcv_cp.run_lifecycle import (
    HISTORICAL_STAGE_LABELS,
    PROTOTYPE_STAGES,
    canonical_stage_id,
    can_archive_run,
    can_cancel_run,
    can_unarchive_run,
    decide_terminal_run,
    job_stage_status_from_outcome,
    result_bucket_for_job_stage,
    run_display_status,
    run_stage_status_from_pipeline,
)
from fitcv_cp.sqlite_run_job_selection import (
    stage_selection_cte_and_join_sql as _stage_selection_cte_and_join_sql,
)
from fitcv_cp.run_artifact_contracts import (
    _sanitized_render_acceptance,
    build_final_cv_evidence_envelope,
    read_cv_workflow_draft_artifacts,
)

DATE_RANGE_VALUES = {"today", "24h", "7d", "30d", "all"}


def normalize_date_range(value: str | None) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in DATE_RANGE_VALUES else "today"


def date_range_start(
    value: str | None,
    timezone_name: str | None = None,
    *,
    now: datetime.datetime | None = None,
) -> str | None:
    date_range = normalize_date_range(value)
    if date_range == "all":
        return None
    current = now or datetime.datetime.now(datetime.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=datetime.timezone.utc)
    current = current.astimezone(datetime.timezone.utc)
    if date_range == "today":
        try:
            from zoneinfo import ZoneInfo

            local_now = current.astimezone(ZoneInfo(str(timezone_name or "UTC")))
        except (TypeError, ValueError, KeyError):
            local_now = current
        start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(datetime.timezone.utc)
    else:
        hours = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30}[date_range]
        start = current - datetime.timedelta(hours=hours)
    return start.isoformat()
from fitcv_cp.scan_contracts import derive_scan_capabilities, resolve_publication_cutoff
from fitcv.ingest import canonicalize_jobs
from fitcv_cp.synonym_policy_io import (
    compile_global_synonym_map,
    load_global_synonym_map,
    parse_synonym_editor_text,
    repair_synonym_policy_mirrors,
)

logger = logging.getLogger(__name__)

PersistenceResult = dict[str, str]

_PIPELINE_RUNS_UPDATE_RETRY_ATTEMPTS = 3
_PIPELINE_RUNS_UPDATE_RETRY_DELAY_SECONDS = 0.25
_EVENT_APPEND_RETRY_ATTEMPTS = 3
_EVENT_APPEND_RETRY_DELAY_SECONDS = 0.2
_DEGRADATION_REASON_NONE = "none"
_SQLITE_OPEN_RETRY_ATTEMPTS = 3
_SQLITE_OPEN_RETRY_DELAY_SECONDS = 0.2
CONTROL_PLANE_SCHEMA_VERSION = 13
_CV_PDF_STATUSES = {"pending", "generated", "failed"}
_CV_SUBMISSION_CLEARANCES = {"blocked", "eligible"}
_USABLE_CV_GENERATION_STATUSES = frozenset({"generated", "review_required", "not_validated", "pdf_failed"})


def _quality_labeled_filename(filename: str, generation_status: str) -> str:
    tag = {
        "review_required": "review-required",
        "not_validated": "not-validated",
        "pdf_failed": "pdf-failed",
    }.get(str(generation_status or "").strip())
    if not tag:
        return filename
    dot_index = filename.rfind(".")
    stem = filename[:dot_index] if dot_index > 0 else filename
    ext = filename[dot_index:] if dot_index > 0 else ""
    normalized_stem = stem.lower()
    if normalized_stem.endswith(f"-{tag}") or normalized_stem.endswith(f"_{tag.replace('-', '_')}"):
        return filename
    return f"{stem}-{tag}{ext}"


def _cv_filename_status(row: sqlite3.Row, *, pdf_verified: bool) -> str:
    quality = _decode_json_or_none(row["quality_warnings_json"])
    outcome = str((quality or {}).get("outcome") or "").strip()
    status = str(row["generation_status"] or "")
    if status == "pdf_failed":
        return ("review_required" if outcome == "review_required" else "not_validated" if outcome == "not_validated" else "generated") if pdf_verified else status
    return {"accepted": "generated"}.get(outcome, outcome or status)
SCAN_PROVIDER_CATALOG_MIGRATION = "fitcv_scan_provider_catalog_v1"
LEGACY_EXAMPLE_COMPANIES_MIGRATION = "fitcv_legacy_example_companies_v1"
RUN_HISTORY_MIGRATION_ID = "fitcv_run_history_v1"
_RUN_HISTORY_RUNS_TABLE = "local_pipeline_runs"
_RUN_HISTORY_EVENTS_TABLE = "local_pipeline_run_events"
_CANDIDATE_PROFILE_MAX_BYTES = 1024 * 1024
_CANDIDATE_PROFILE_LEASE_SECONDS = 15 * 60

class DatabaseSchemaIncompatibleError(RuntimeError):
    code = "database_schema_incompatible"

    def __init__(self, found_version: int) -> None:
        self.found_version = found_version
        super().__init__(
            f"Database schema is incompatible: found version {found_version}, expected {CONTROL_PLANE_SCHEMA_VERSION}."
        )

class SynonymPolicyRevisionConflict(RuntimeError):
    pass

class CandidateProfileUnavailableError(RuntimeError):
    pass


class ProviderPersistenceRevisionConflict(RuntimeError):
    pass


def _ensure_cv_lifecycle_columns(conn: sqlite3.Connection) -> None:
    columns = {
        str(row[1] or "")
        for row in conn.execute("PRAGMA table_info(cv_versions)").fetchall()
    }
    if "pdf_status" not in columns:
        conn.execute(
            "ALTER TABLE cv_versions ADD COLUMN pdf_status TEXT NOT NULL DEFAULT 'pending'"
        )
    if "pdf_error_code" not in columns:
        conn.execute("ALTER TABLE cv_versions ADD COLUMN pdf_error_code TEXT")
    if "pdf_error_message" not in columns:
        conn.execute("ALTER TABLE cv_versions ADD COLUMN pdf_error_message TEXT")
    if "submission_clearance" not in columns:
        conn.execute(
            "ALTER TABLE cv_versions ADD COLUMN submission_clearance TEXT NOT NULL DEFAULT 'blocked'"
        )
    if "pdf_filename" not in columns:
        conn.execute("ALTER TABLE cv_versions ADD COLUMN pdf_filename TEXT")
    if "pdf_media_type" not in columns:
        conn.execute("ALTER TABLE cv_versions ADD COLUMN pdf_media_type TEXT")
    if "pdf_content_length" not in columns:
        conn.execute("ALTER TABLE cv_versions ADD COLUMN pdf_content_length INTEGER")
    if "pdf_content_checksum" not in columns:
        conn.execute("ALTER TABLE cv_versions ADD COLUMN pdf_content_checksum TEXT")
    if "pdf_content_blob" not in columns:
        conn.execute("ALTER TABLE cv_versions ADD COLUMN pdf_content_blob BLOB")


def _ensure_run_attempts_table(conn: sqlite3.Connection) -> None:
    """Create durable run-attempt ownership and liveness table."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS run_attempts (
            attempt_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            owner_token TEXT NOT NULL,
            worker_id TEXT NOT NULL,
            worker_pid INTEGER,
            queue_job_id TEXT,
            status TEXT NOT NULL CHECK (
                status IN ('running', 'paused', 'succeeded', 'failed', 'cancelled', 'abandoned', 'superseded')
            ),
            lease_started_at TEXT NOT NULL,
            heartbeat_at TEXT NOT NULL,
            lease_expires_at TEXT NOT NULL,
            released_at TEXT,
            finished_at TEXT,
            renewal_count INTEGER NOT NULL DEFAULT 0 CHECK (renewal_count >= 0),
            liveness_source TEXT NOT NULL DEFAULT 'worker_claim',
            last_diagnostic_code TEXT,
            last_diagnostic_message TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CHECK (length(trim(attempt_id)) > 0),
            CHECK (length(trim(run_id)) > 0),
            CHECK (length(trim(owner_token)) > 0),
            CHECK (length(trim(worker_id)) > 0)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_run_attempts_run_status
            ON run_attempts(run_id, status, lease_expires_at DESC, updated_at DESC)
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_run_attempts_active_run
            ON run_attempts(run_id)
            WHERE status = 'running'
        """
    )


def _ensure_stage_reuse_schema_objects(conn: sqlite3.Connection) -> None:
    """Create indexed stage-reuse table and CV reuse fingerprint index."""
    cv_columns = {
        str(row[1] or "")
        for row in conn.execute("PRAGMA table_info(cv_versions)").fetchall()
    }
    if {
        "cv_generation_input_fingerprint",
        "generation_status",
        "submission_clearance",
        "generated_at",
    } <= cv_columns:
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS ix_cv_versions_reuse_fingerprint
                ON cv_versions(
                    cv_generation_input_fingerprint,
                    generation_status,
                    submission_clearance,
                    generated_at DESC
                )
                WHERE cv_generation_input_fingerprint IS NOT NULL
            """
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stage_reuse_entries (
            reuse_key TEXT PRIMARY KEY,
            stage_id TEXT NOT NULL,
            input_fingerprint TEXT NOT NULL,
            candidate_identity TEXT NOT NULL,
            config_fingerprint TEXT NOT NULL,
            policy_fingerprint TEXT NOT NULL,
            scope TEXT NOT NULL,
            source_run_id TEXT,
            result_status TEXT NOT NULL DEFAULT 'valid',
            payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CHECK (length(trim(stage_id)) > 0),
            CHECK (length(trim(input_fingerprint)) > 0),
            CHECK (length(trim(candidate_identity)) > 0),
            CHECK (length(trim(config_fingerprint)) > 0),
            CHECK (length(trim(policy_fingerprint)) > 0),
            CHECK (length(trim(scope)) > 0)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_stage_reuse_entries_lookup
            ON stage_reuse_entries(
                stage_id,
                input_fingerprint,
                result_status,
                updated_at DESC
            )
        """
    )


def _legacy_profile_name(profile_name: Any, original_filename: Any) -> str:
    return str(profile_name or "").strip() or Path(str(original_filename or "")).stem.strip() or "Unnamed profile"


def _migrate_candidate_profiles_v4_to_v5(conn: sqlite3.Connection) -> None:
    profiles = conn.execute(
        "SELECT * FROM candidate_profiles ORDER BY candidate_profile_id"
    ).fetchall()
    columns = [str(row[1]) for row in conn.execute("PRAGMA table_info(candidate_profiles)")]
    records = [dict(zip(columns, row)) for row in profiles]
    succeeded = [record for record in records if record["creation_status"] == "succeeded"]
    failed = [record for record in records if record["creation_status"] == "failed"]
    revision_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM candidate_profile_revisions WHERE candidate_profile_id IN "
            "(SELECT candidate_profile_id FROM candidate_profiles WHERE creation_status='succeeded')"
        ).fetchone()[0]
    )
    run_links = (
        conn.execute(
            "SELECT run_id, candidate_profile_id, candidate_profile_revision_id FROM run_inputs ORDER BY run_id"
        ).fetchall()
        if "run_inputs" in {
            str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        else []
    )
    conn.execute(
        """
        CREATE TABLE candidate_profiles_v5 (
            candidate_profile_id TEXT PRIMARY KEY,
            profile_name TEXT COLLATE NOCASE CHECK (
                profile_name IS NULL OR (length(trim(profile_name)) BETWEEN 1 AND 120)
            ),
            original_filename TEXT NOT NULL,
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
            revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
            CHECK (
                (creation_status = 'succeeded' AND failure_code IS NULL AND failure_message IS NULL)
                OR
                (creation_status = 'failed' AND failure_code IS NOT NULL AND failure_message IS NOT NULL)
            ),
            CHECK (creation_status != 'failed' OR lifecycle = 'active'),
            CHECK (
                (lifecycle = 'active' AND archived_at IS NULL)
                OR
                (lifecycle = 'archived' AND archived_at IS NOT NULL)
            ),
            CHECK (is_default = 0 OR (creation_status = 'succeeded' AND lifecycle = 'active'))
        )
        """
    )
    for record in succeeded:
        conn.execute(
            """
            INSERT INTO candidate_profiles_v5 (
                candidate_profile_id, profile_name, original_filename, media_type, byte_length,
                input_checksum, creation_status, lifecycle, failure_code, failure_message,
                is_default, sort_order, seed_manifest_revision, created_at, updated_at,
                archived_at, revision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["candidate_profile_id"],
                _legacy_profile_name(record["profile_name"], record["original_filename"]),
                record["original_filename"],
                record["media_type"],
                record["byte_length"],
                record["input_checksum"],
                record["creation_status"],
                record["lifecycle"],
                record["failure_code"],
                record["failure_message"],
                record["is_default"],
                record["sort_order"],
                record["seed_manifest_revision"],
                record["created_at"],
                record["updated_at"],
                record["archived_at"],
                record["revision"],
            ),
        )
    for record in failed:
        profile_id = str(record["candidate_profile_id"])
        attempt_id = f"legacy-attempt-{profile_id}"
        source_document_id = f"legacy-source-{profile_id}"
        failure = {
            "code": str(record["failure_code"] or "candidate_profile_legacy_upload_failed"),
            "message": str(record["failure_message"] or "Legacy Candidate Profile upload failed."),
            "retryable": False,
            "stage": "legacy_direct_upload",
            "migration_source_id": profile_id,
        }
        conn.execute(
            """
            INSERT INTO candidate_profile_creation_attempts (
                attempt_id, profile_name, creation_status, revision, source_document_id,
                processing_attempt, failure_json, next_action, source_purge_after,
                created_at, updated_at
            ) VALUES (?, ?, 'failed', 1, ?, 0, ?, 'new_upload', ?, ?, ?)
            """,
            (
                attempt_id,
                _legacy_profile_name(record["profile_name"], record["original_filename"]),
                source_document_id,
                json.dumps(failure, sort_keys=True, separators=(",", ":")),
                record["updated_at"],
                record["created_at"],
                record["updated_at"],
            ),
        )
        conn.execute(
            """
            INSERT INTO candidate_profile_source_documents (
                source_document_id, attempt_id, original_filename, media_type, byte_length,
                checksum, source_bytes, source_available, purged_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, 0, ?, ?)
            """,
            (
                source_document_id,
                attempt_id,
                record["original_filename"],
                record["media_type"],
                record["byte_length"],
                record["input_checksum"],
                record["updated_at"],
                record["created_at"],
            ),
        )
        conn.execute(
            "DELETE FROM candidate_profile_revisions WHERE candidate_profile_id = ?",
            (profile_id,),
        )
    conn.execute("DROP TABLE candidate_profiles")
    conn.execute("ALTER TABLE candidate_profiles_v5 RENAME TO candidate_profiles")
    conn.execute(
        """
        CREATE UNIQUE INDEX ux_candidate_profiles_active_default
        ON candidate_profiles(is_default)
        WHERE creation_status = 'succeeded' AND lifecycle = 'active' AND is_default = 1
        """
    )
    if int(conn.execute("SELECT COUNT(*) FROM candidate_profiles").fetchone()[0]) != len(succeeded):
        raise RuntimeError("candidate_profile_migration_count_mismatch")
    if int(conn.execute("SELECT COUNT(*) FROM candidate_profile_revisions").fetchone()[0]) != revision_count:
        raise RuntimeError("candidate_profile_migration_revision_count_mismatch")
    if len({str(record["candidate_profile_id"]) for record in succeeded}) != len(succeeded):
        raise RuntimeError("candidate_profile_migration_identity_mismatch")
    if run_links != conn.execute(
        "SELECT run_id, candidate_profile_id, candidate_profile_revision_id FROM run_inputs ORDER BY run_id"
    ).fetchall():
        raise RuntimeError("candidate_profile_migration_run_link_mismatch")
    if conn.execute("PRAGMA foreign_key_check").fetchall():
        raise RuntimeError("candidate_profile_migration_foreign_key_mismatch")


def _is_transient_sqlite_open_error(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).strip().lower()
    return "unable to open database file" in message or "disk i/o error" in message


def _is_sqlite_lock_error(exc: sqlite3.OperationalError) -> bool:
    return "database is locked" in str(exc).strip().lower()


def _local_sqlite_path() -> str:
    runtime = get_backend_runtime()
    if runtime is not None and str(runtime.sqlite_path or "").strip():
        return str(runtime.sqlite_path).strip()
    return str(get_local_sqlite_path())

def _configure_sqlite_connection(conn: sqlite3.Connection) -> None:
    def _safe_pragma(sql: str, label: str) -> None:
        try:
            conn.execute(sql)
        except sqlite3.OperationalError as exc:
            if _is_transient_sqlite_open_error(exc):
                logger.warning("sqlite %s pragma skipped due to transient open failure: %s", label, exc)
                return
            if _is_sqlite_lock_error(exc):
                raise
            raise

    _safe_pragma("PRAGMA synchronous=NORMAL;", "synchronous")
    _safe_pragma("PRAGMA busy_timeout=30000;", "busy_timeout")
    _safe_pragma("PRAGMA foreign_keys=ON;", "foreign_keys")

def _ensure_run_inputs_snapshot_columns(conn: sqlite3.Connection) -> None:
    columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(run_inputs)")
    }
    for column in (
        "candidate_profile_schema_version",
        "candidate_profile_checksum",
        "run_input_contract_version",
    ):
        if column not in columns:
            conn.execute(f"ALTER TABLE run_inputs ADD COLUMN {column} TEXT")


def _ensure_run_history_migration_tables(conn: sqlite3.Connection) -> None:
    schema = """
        CREATE TABLE IF NOT EXISTS run_history_migration_ledger (
            migration_id TEXT NOT NULL,
            source_table TEXT NOT NULL,
            source_identity TEXT NOT NULL,
            source_fingerprint TEXT NOT NULL,
            disposition TEXT NOT NULL CHECK (disposition IN ('inserted', 'equal', 'conflict', 'degraded', 'quarantined')),
            canonical_id TEXT,
            error_code TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (migration_id, source_table, source_identity, source_fingerprint)
        );
        CREATE INDEX IF NOT EXISTS ix_run_history_migration_identity
            ON run_history_migration_ledger(migration_id, source_table, source_identity);
        CREATE TABLE IF NOT EXISTS run_history_migration_quarantine (
            migration_id TEXT NOT NULL,
            source_table TEXT NOT NULL,
            source_identity TEXT NOT NULL,
            source_fingerprint TEXT NOT NULL,
            reason TEXT NOT NULL,
            raw_payload BLOB,
            created_at TEXT NOT NULL,
            PRIMARY KEY (migration_id, source_table, source_identity, source_fingerprint, reason)
        );
        CREATE INDEX IF NOT EXISTS ix_run_history_quarantine_identity
            ON run_history_migration_quarantine(migration_id, source_table, source_identity);
        """
    for statement in schema.split(";"):
        if statement.strip():
            conn.execute(statement)

def _ensure_scan_execution_columns(conn: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(scans)")}
    definitions = {
        "queue_job_id": "TEXT",
        "claim_id": "TEXT",
        "heartbeat_at": "TEXT",
        "recovery_state": "TEXT NOT NULL DEFAULT 'none'",
    }
    for column, definition in definitions.items():
        if column not in columns:
            conn.execute(f"ALTER TABLE scans ADD COLUMN {column} {definition}")


def _persist_initial_profile_state(
    conn: sqlite3.Connection,
    candidate_profiles: list[dict[str, Any]],
    startup_warning: dict[str, str] | None,
) -> None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn.execute("DELETE FROM startup_warnings WHERE code = 'candidate_profile_setup_required'")
    for row in candidate_profiles:
        profile_json = str(row["profile_json"])
        profile_revision_id = f"{row['candidate_profile_id']}:1"
        conn.execute(
            """
            INSERT OR IGNORE INTO candidate_profiles (
                candidate_profile_id, profile_name, original_filename, media_type, byte_length,
                input_checksum, creation_status, lifecycle, failure_code, failure_message,
                is_default, sort_order, seed_manifest_revision, created_at, updated_at,
                archived_at, revision
            ) VALUES (?, ?, ?, ?, ?, ?, 'succeeded', 'active', NULL, NULL, ?, ?, ?, ?, ?, NULL, 1)
            """,
            (
                row["candidate_profile_id"],
                row["name"],
                "candidate_profile.yaml",
                "application/yaml",
                len(profile_json.encode("utf-8")),
                row["checksum"],
                int(row["is_default"]),
                row["sort_order"],
                row["seed_manifest_revision"],
                now,
                now,
            ),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO candidate_profile_revisions (
                profile_revision_id, candidate_profile_id, revision, profile_json,
                checksum, schema_revision, created_at
            ) VALUES (?, ?, 1, ?, ?, ?, ?)
            """,
            (
                profile_revision_id,
                row["candidate_profile_id"],
                profile_json,
                row["checksum"],
                row["seed_manifest_revision"],
                now,
            ),
        )
    if startup_warning is not None:
        conn.execute(
            "INSERT INTO startup_warnings (code, message, action, created_at) VALUES (?, ?, ?, ?)",
            (startup_warning["code"], startup_warning["message"], startup_warning["action"], now),
        )


def _migrate_control_plane_schema_6_to_7(conn: sqlite3.Connection) -> None:
    migration_row = conn.execute(
        "SELECT details_json FROM integration_migrations WHERE migration_key = ?",
        (SCAN_PROVIDER_CATALOG_MIGRATION,),
    ).fetchone()
    if migration_row is not None:
        details = json.loads(str(migration_row[0]))
        if details.get("target_version") != 7 or not str(details.get("catalog_revision") or "").strip():
            raise RuntimeError("scan provider catalog migration marker is invalid")
        return

    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(tracked_companies)")}
    additions = (
        ("provider_config_json", "TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(provider_config_json) AND json_type(provider_config_json) = 'object')"),
        ("catalog_id", "TEXT"),
        ("catalog_source", "TEXT"),
        ("catalog_revision", "TEXT"),
    )
    for column, definition in additions:
        if column not in columns:
            conn.execute(f"ALTER TABLE tracked_companies ADD COLUMN {column} {definition}")

    quarantined: list[str] = []
    backfilled = 0
    rows = conn.execute(
        "SELECT company_id, provider_id, careers_url, provider_config_json FROM tracked_companies ORDER BY company_id ASC"
    ).fetchall()
    for row in rows:
        company_id = str(row[0])
        raw_config = str(row[3] or "{}")
        try:
            existing = json.loads(raw_config)
            if not isinstance(existing, dict):
                raise ValueError("provider_config_not_object")
            if existing:
                validate_trusted_provider_config(existing)
            config = build_trusted_provider_config(
                provider_id=str(row[1]), careers_url=str(row[2])
            )
            if existing and dict(existing) != config:
                raise ValueError("provider_config_mismatch")
            config_json = json.dumps(config, ensure_ascii=False, separators=(",", ":"))
            conn.execute(
                "UPDATE tracked_companies SET provider_config_json = ?, is_scannable = 1 WHERE company_id = ?",
                (config_json, company_id),
            )
            backfilled += 1
        except (JobSourceError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
            quarantined.append(company_id)
            conn.execute(
                "UPDATE tracked_companies SET provider_config_json = '{}', is_scannable = 0 WHERE company_id = ?",
                (company_id,),
            )
            logger.warning("tracked company provider config quarantined: company_id=%s code=%s", company_id, getattr(exc, "code", "provider_config_invalid"))

    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_tracked_companies_catalog_identity ON tracked_companies(catalog_source, catalog_id) WHERE catalog_source IS NOT NULL AND catalog_id IS NOT NULL"
    )
    warning_ids = ",".join(sorted(quarantined))
    if quarantined:
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        conn.execute(
            "INSERT OR REPLACE INTO startup_warnings (code, message, action, created_at) VALUES (?, ?, ?, ?)",
            (
                "tracked_company_provider_config_backfill_failed",
                f"Quarantined company IDs: {warning_ids}; error_code=provider_config_invalid",
                "Review quarantined tracked companies before scanning.",
                now,
            ),
        )
    details = {
        "source_version": 6,
        "target_version": 7,
        "backfilled_count": backfilled,
        "quarantined_company_ids": sorted(quarantined),
        "catalog_revision": BUNDLED_CATALOG_REVISION,
    }
    conn.execute(
        "INSERT INTO integration_migrations (migration_key, details_json, completed_at) VALUES (?, ?, ?)",
        (
            SCAN_PROVIDER_CATALOG_MIGRATION,
            json.dumps(details, sort_keys=True, separators=(",", ":")),
            datetime.datetime.now(datetime.timezone.utc).isoformat(),
        ),
    )



def _quarantine_legacy_example_companies(conn: sqlite3.Connection) -> None:
    if conn.execute(
        "SELECT 1 FROM integration_migrations WHERE migration_key = ?",
        (LEGACY_EXAMPLE_COMPANIES_MIGRATION,),
    ).fetchone() is not None:
        return

    legacy_catalog_ids = (
        "company-acme",
        "company-ashby",
        "company-lever",
        "company-personio",
        "company-workday",
    )
    placeholders = ",".join("?" for _ in legacy_catalog_ids)
    rows = conn.execute(
        f"""SELECT company_id FROM tracked_companies
            WHERE is_active = 1 AND catalog_source = 'bundled'
              AND catalog_id IN ({placeholders})""",
        legacy_catalog_ids,
    ).fetchall()
    company_ids = sorted(str(row[0]) for row in rows)
    if company_ids:
        conn.executemany(
            "UPDATE tracked_companies SET is_active = 0, is_scannable = 0 WHERE company_id = ?",
            [(company_id,) for company_id in company_ids],
        )
    conn.execute(
        """INSERT INTO integration_migrations (migration_key, details_json, completed_at)
           VALUES (?, ?, ?)""",
        (
            LEGACY_EXAMPLE_COMPANIES_MIGRATION,
            json.dumps({"quarantined_company_ids": company_ids}, sort_keys=True, separators=(",", ":")),
            datetime.datetime.now(datetime.timezone.utc).isoformat(),
        ),
    )


def _migrate_control_plane_schema_7_to_8(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='cv_versions'"
    ).fetchone()
    if row is None:
        return
    create_sql = str(row[0] or "")
    if "'pdf_failed'" in create_sql:
        return
    updated_sql = create_sql.replace(
        "'review_required', 'validation_failed'",
        "'review_required', 'pdf_failed', 'validation_failed'",
        1,
    ).replace(
        "generation_status NOT IN ('generated', 'review_required')",
        "generation_status NOT IN ('generated', 'review_required', 'pdf_failed')",
        1,
    )
    if updated_sql == create_sql:
        raise RuntimeError("cv_versions generation_status constraint migration failed")
    dependent_sql = [
        str(item[0])
        for item in conn.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name='cv_versions' "
            "AND type IN ('index', 'trigger') AND sql IS NOT NULL"
        ).fetchall()
    ]
    columns = [
        str(item[1]) for item in conn.execute("PRAGMA table_info(cv_versions)").fetchall()
    ]
    column_list = ", ".join(f'"{column}"' for column in columns)
    conn.execute(updated_sql.replace("CREATE TABLE cv_versions", "CREATE TABLE cv_versions_v8", 1))
    conn.execute(
        f"INSERT INTO cv_versions_v8 ({column_list}) "
        f"SELECT {column_list} FROM cv_versions"
    )
    conn.execute("DROP TABLE cv_versions")
    conn.execute("ALTER TABLE cv_versions_v8 RENAME TO cv_versions")
    for statement in dependent_sql:
        conn.execute(statement)


def _migrate_control_plane_schema_8_to_9(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='cv_versions'"
    ).fetchone()
    if row is None:
        return
    create_sql = str(row[0] or "")
    if "'not_validated'" in create_sql:
        return
    updated_sql = create_sql.replace(
        "'review_required', 'pdf_failed', 'validation_failed'",
        "'review_required', 'not_validated', 'pdf_failed', 'validation_failed'",
        1,
    ).replace(
        "generation_status NOT IN ('generated', 'review_required', 'pdf_failed')",
        "generation_status NOT IN ('generated', 'review_required', 'not_validated', 'pdf_failed')",
        1,
    )
    if updated_sql == create_sql:
        raise RuntimeError("cv_versions not_validated constraint migration failed")
    dependent_sql = [
        str(item[0])
        for item in conn.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name='cv_versions' "
            "AND type IN ('index', 'trigger') AND sql IS NOT NULL"
        ).fetchall()
    ]
    columns = [
        str(item[1]) for item in conn.execute("PRAGMA table_info(cv_versions)").fetchall()
    ]
    column_list = ", ".join(f'"{column}"' for column in columns)
    renamed_sql, replacements = re.subn(
        r'(?i)^(CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)(?:"cv_versions"|`cv_versions`|\[cv_versions\]|cv_versions)(?=\s|\()',
        r"\1cv_versions_v9",
        updated_sql,
        count=1,
    )
    if replacements != 1:
        raise RuntimeError("cv_versions table declaration migration failed")
    conn.execute(renamed_sql)
    conn.execute(
        f"INSERT INTO cv_versions_v9 ({column_list}) "
        f"SELECT {column_list} FROM cv_versions"
    )
    conn.execute("DROP TABLE cv_versions")
    conn.execute("ALTER TABLE cv_versions_v9 RENAME TO cv_versions")
    for statement in dependent_sql:
        conn.execute(statement)


def _ensure_run_job_query_projection_columns(
    conn: sqlite3.Connection,
    *,
    existing_version: int,
) -> None:
    pipeline_run_columns = {
        str(row[1] or "")
        for row in conn.execute("PRAGMA table_info(pipeline_runs)").fetchall()
    }
    if "projected_structured_count" not in pipeline_run_columns:
        conn.execute(
            "ALTER TABLE pipeline_runs ADD COLUMN projected_structured_count INTEGER NOT NULL DEFAULT 0"
        )
    if "results_export_dirty" not in pipeline_run_columns:
        conn.execute(
            "ALTER TABLE pipeline_runs ADD COLUMN results_export_dirty INTEGER NOT NULL DEFAULT 0"
        )

    run_job_columns = {
        str(row[1] or "")
        for row in conn.execute("PRAGMA table_info(run_jobs)").fetchall()
    }
    for column, definition in (
        ("ai_score", "REAL"),
        ("score_status", "TEXT"),
        ("search_text_normalized", "TEXT NOT NULL DEFAULT ''"),
        ("title_sort_key", "TEXT NOT NULL DEFAULT ''"),
        ("query_projection_version", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in run_job_columns:
            conn.execute(f"ALTER TABLE run_jobs ADD COLUMN {column} {definition}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_run_jobs_score_sort "
        "ON run_jobs(run_id, (ai_score IS NULL), ai_score DESC, title_sort_key, source_url, run_job_id)"
    )

    stage_result_columns = {
        str(row[1] or "")
        for row in conn.execute("PRAGMA table_info(run_job_stage_results)").fetchall()
    }
    if "skip_is_terminal_rejection" not in stage_result_columns:
        conn.execute(
            "ALTER TABLE run_job_stage_results ADD COLUMN skip_is_terminal_rejection INTEGER NOT NULL DEFAULT 0"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_run_job_stage_results_stage_status "
        "ON run_job_stage_results(stage_id, run_job_id, status)"
    )
    skip_truthy_sql = """(
        NEW.evidence_json IS NOT NULL
        AND json_valid(NEW.evidence_json)
        AND (
            json_type(NEW.evidence_json, '$.skip_is_terminal_rejection') = 'true'
            OR (
                json_type(NEW.evidence_json, '$.skip_is_terminal_rejection') IN ('integer', 'real')
                AND json_extract(NEW.evidence_json, '$.skip_is_terminal_rejection') != 0
            )
            OR (
                json_type(NEW.evidence_json, '$.skip_is_terminal_rejection') = 'text'
                AND length(json_extract(NEW.evidence_json, '$.skip_is_terminal_rejection')) > 0
            )
        )
    )"""
    conn.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_run_job_stage_results_skip_ins
        AFTER INSERT ON run_job_stage_results
        WHEN NEW.status = 'skipped' AND NEW.skip_is_terminal_rejection = 0 AND {skip_truthy_sql}
        BEGIN
            UPDATE run_job_stage_results
            SET skip_is_terminal_rejection = 1
            WHERE run_job_id = NEW.run_job_id AND stage_id = NEW.stage_id;
        END
        """
    )
    conn.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_run_job_stage_results_skip_upd
        AFTER UPDATE OF status, evidence_json ON run_job_stage_results
        WHEN (
            CASE WHEN NEW.status = 'skipped' AND {skip_truthy_sql} THEN 1 ELSE 0 END
        ) != NEW.skip_is_terminal_rejection
        BEGIN
            UPDATE run_job_stage_results
            SET skip_is_terminal_rejection = CASE
                WHEN NEW.status = 'skipped' AND {skip_truthy_sql} THEN 1 ELSE 0 END
            WHERE run_job_id = NEW.run_job_id AND stage_id = NEW.stage_id;
        END
        """
    )

    if existing_version < 10:
        skipped_rows = conn.execute(
            "SELECT run_job_id, stage_id, evidence_json FROM run_job_stage_results WHERE status = 'skipped'"
        ).fetchall()
        updates = [
            (_extract_skip_is_terminal_rejection(row[2]), row[0], row[1])
            for row in skipped_rows
        ]
        if updates:
            conn.executemany(
                "UPDATE run_job_stage_results SET skip_is_terminal_rejection = ? WHERE run_job_id = ? AND stage_id = ?",
                updates,
            )

    if {"run_job_id", "run_id", "source_snapshot_json", "query_projection_version"} <= run_job_columns or existing_version < 10:
        unprojected_run_ids = [
            str(row[0])
            for row in conn.execute(
                "SELECT DISTINCT run_id FROM run_jobs WHERE query_projection_version < 1"
            ).fetchall()
        ]
        for run_id in unprojected_run_ids:
            _refresh_run_job_query_projections_in_conn(conn, run_id)


def _ensure_control_plane_schema(
    conn: sqlite3.Connection,
    *,
    candidate_profiles: list[dict[str, Any]] | None = None,
    startup_warning: dict[str, str] | None = None,
) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    existing_tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if version not in {0, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, CONTROL_PLANE_SCHEMA_VERSION} or (version == 0 and existing_tables):
        raise DatabaseSchemaIncompatibleError(version)
    validate_catalog(tuple(record.as_dict() for record in BUNDLED_COMPANY_CATALOG))
    if version >= 12 and "integration_migrations" in existing_tables:
        marker = conn.execute(
            "SELECT details_json FROM integration_migrations WHERE migration_key = ?",
            (SCAN_PROVIDER_CATALOG_MIGRATION,),
        ).fetchone()
        if marker is not None:
            details = json.loads(str(marker[0]))
            if details.get("target_version") != 7 or not str(details.get("catalog_revision") or "").strip():
                raise RuntimeError("scan provider catalog migration marker is invalid")
    schema = """
    CREATE TABLE IF NOT EXISTS candidate_profiles (
        candidate_profile_id TEXT PRIMARY KEY,
        profile_name TEXT COLLATE NOCASE CHECK (profile_name IS NULL OR (length(trim(profile_name)) BETWEEN 1 AND 120)),
        original_filename TEXT NOT NULL,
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
        revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
        CHECK (
            (creation_status = 'succeeded' AND failure_code IS NULL AND failure_message IS NULL)
            OR
            (creation_status = 'failed' AND failure_code IS NOT NULL AND failure_message IS NOT NULL)
        ),
        CHECK (creation_status != 'failed' OR lifecycle = 'active'),
        CHECK (
            (lifecycle = 'active' AND archived_at IS NULL)
            OR
            (lifecycle = 'archived' AND archived_at IS NOT NULL)
        ),
        CHECK (is_default = 0 OR (creation_status = 'succeeded' AND lifecycle = 'active'))
    );
    CREATE UNIQUE INDEX IF NOT EXISTS ux_candidate_profiles_active_default
        ON candidate_profiles(is_default)
        WHERE creation_status = 'succeeded' AND lifecycle = 'active' AND is_default = 1;

    CREATE TABLE IF NOT EXISTS candidate_profile_revisions (
        profile_revision_id TEXT PRIMARY KEY,
        candidate_profile_id TEXT NOT NULL REFERENCES candidate_profiles(candidate_profile_id) ON DELETE RESTRICT,
        revision INTEGER NOT NULL CHECK (revision > 0),
        profile_json TEXT NOT NULL CHECK (json_valid(profile_json)),
        checksum TEXT NOT NULL,
        schema_revision TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (candidate_profile_id, revision)
    );

    CREATE TABLE IF NOT EXISTS candidate_profile_creation_attempts (
        attempt_id TEXT PRIMARY KEY,
        profile_name TEXT NOT NULL COLLATE NOCASE CHECK (length(trim(profile_name)) BETWEEN 1 AND 120),
        creation_status TEXT NOT NULL CHECK (creation_status IN ('uploaded', 'extracting_base', 'base_review', 'deriving', 'derived_review', 'ready_to_confirm', 'succeeded', 'failed')),
        revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
        source_document_id TEXT NOT NULL UNIQUE,
        processing_stage TEXT,
        processing_claim_id TEXT,
        processing_attempt INTEGER NOT NULL DEFAULT 0 CHECK (processing_attempt >= 0),
        lease_expires_at TEXT,
        extraction_fingerprint TEXT,
        baseline_fingerprint TEXT,
        approved_baseline_fingerprint TEXT,
        derived_fingerprint TEXT,
        approved_derived_fingerprint TEXT,
        confirmation_fingerprint TEXT,
        failure_json TEXT CHECK (failure_json IS NULL OR json_valid(failure_json)),
        resume_stage TEXT,
        next_action TEXT NOT NULL,
        source_purge_after TEXT NOT NULL,
        profile_id TEXT REFERENCES candidate_profiles(candidate_profile_id) ON DELETE RESTRICT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS candidate_profile_source_documents (
        source_document_id TEXT PRIMARY KEY,
        attempt_id TEXT NOT NULL UNIQUE REFERENCES candidate_profile_creation_attempts(attempt_id) ON DELETE CASCADE,
        original_filename TEXT NOT NULL,
        media_type TEXT NOT NULL,
        byte_length INTEGER NOT NULL CHECK (byte_length >= 0),
        checksum TEXT NOT NULL,
        source_bytes BLOB,
        source_available INTEGER NOT NULL DEFAULT 1 CHECK (source_available IN (0, 1)),
        purged_at TEXT,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS candidate_profile_source_blocks (
        source_block_id TEXT PRIMARY KEY,
        attempt_id TEXT NOT NULL REFERENCES candidate_profile_creation_attempts(attempt_id) ON DELETE CASCADE,
        source_document_id TEXT NOT NULL REFERENCES candidate_profile_source_documents(source_document_id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL CHECK (ordinal > 0),
        kind TEXT NOT NULL,
        locator_json TEXT NOT NULL CHECK (json_valid(locator_json)),
        text TEXT NOT NULL,
        checksum TEXT NOT NULL,
        UNIQUE (attempt_id, ordinal)
    );

    CREATE TABLE IF NOT EXISTS candidate_profile_baseline_snapshots (
        snapshot_id TEXT PRIMARY KEY,
        attempt_id TEXT NOT NULL REFERENCES candidate_profile_creation_attempts(attempt_id) ON DELETE CASCADE,
        fingerprint TEXT NOT NULL,
        document_json TEXT NOT NULL CHECK (json_valid(document_json)),
        annotations_json TEXT NOT NULL CHECK (json_valid(annotations_json)),
        runtime_evidence_json TEXT CHECK (runtime_evidence_json IS NULL OR json_valid(runtime_evidence_json)),
        approved INTEGER NOT NULL DEFAULT 0 CHECK (approved IN (0, 1)),
        created_at TEXT NOT NULL,
        UNIQUE (attempt_id, fingerprint)
    );

    CREATE TABLE IF NOT EXISTS candidate_profile_derived_snapshots (
        snapshot_id TEXT PRIMARY KEY,
        attempt_id TEXT NOT NULL REFERENCES candidate_profile_creation_attempts(attempt_id) ON DELETE CASCADE,
        baseline_fingerprint TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        document_json TEXT NOT NULL CHECK (json_valid(document_json)),
        annotations_json TEXT NOT NULL CHECK (json_valid(annotations_json)),
        runtime_evidence_json TEXT CHECK (runtime_evidence_json IS NULL OR json_valid(runtime_evidence_json)),
        approved INTEGER NOT NULL DEFAULT 0 CHECK (approved IN (0, 1)),
        created_at TEXT NOT NULL,
        UNIQUE (attempt_id, fingerprint)
    );

    CREATE TABLE IF NOT EXISTS candidate_profile_review_batches (
        review_batch_id TEXT PRIMARY KEY,
        attempt_id TEXT NOT NULL REFERENCES candidate_profile_creation_attempts(attempt_id) ON DELETE CASCADE,
        stage TEXT NOT NULL CHECK (stage IN ('baseline', 'derived')),
        expected_revision INTEGER NOT NULL,
        operations_json TEXT NOT NULL CHECK (json_valid(operations_json)),
        result_fingerprint TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS startup_warnings (
        code TEXT PRIMARY KEY,
        message TEXT NOT NULL,
        action TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS pipeline_runs (
        run_id TEXT PRIMARY KEY,
        run_name TEXT NOT NULL CHECK (length(run_name) <= 120),
        backend_status TEXT NOT NULL CHECK (backend_status IN ('queued', 'running', 'awaiting_continue', 'cancelling', 'cancelled', 'succeeded', 'failed')),
        status_detail TEXT,
        triggered_by TEXT NOT NULL,
        trigger_source TEXT NOT NULL,
        trigger_mode TEXT NOT NULL,
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        archived_at TEXT,
        archived_by TEXT,
        queue_job_id TEXT,
        orchestration_backend TEXT,
        orchestration_run_id TEXT,
        total_jobs INTEGER NOT NULL DEFAULT 0 CHECK (total_jobs >= 0),
        passed_jobs INTEGER NOT NULL DEFAULT 0 CHECK (passed_jobs >= 0),
        rejected_jobs INTEGER NOT NULL DEFAULT 0 CHECK (rejected_jobs >= 0),
          settings_used_json TEXT,
        cvs_generated INTEGER NOT NULL DEFAULT 0 CHECK (cvs_generated >= 0),
        progress_completed INTEGER NOT NULL DEFAULT 0 CHECK (progress_completed >= 0),
        progress_total INTEGER NOT NULL DEFAULT 0 CHECK (progress_total >= 0),
        settings_revision TEXT NOT NULL,
        warning_json TEXT,
        error_code TEXT,
        error_message TEXT,
        partial_completion INTEGER NOT NULL DEFAULT 0 CHECK (partial_completion IN (0, 1)),
        search_text_normalized TEXT NOT NULL DEFAULT '',
        projected_structured_count INTEGER NOT NULL DEFAULT 0 CHECK (projected_structured_count >= 0),
        results_export_dirty INTEGER NOT NULL DEFAULT 0 CHECK (results_export_dirty IN (0, 1)),
        row_revision INTEGER NOT NULL DEFAULT 1 CHECK (row_revision > 0),
        job_result_revision INTEGER NOT NULL DEFAULT 0 CHECK (job_result_revision >= 0),
        compatibility_json TEXT NOT NULL CHECK (json_valid(compatibility_json)),
        CHECK (finished_at IS NULL OR backend_status IN ('cancelled', 'succeeded', 'failed')),
        CHECK (archived_at IS NULL OR backend_status NOT IN ('queued', 'running', 'awaiting_continue', 'cancelling'))
    );

    CREATE TABLE IF NOT EXISTS run_job_result_aggregates (
        run_id TEXT PRIMARY KEY REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
        stage_totals_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(stage_totals_json)),
        cv_outcomes_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(cv_outcomes_json)),
        result_fingerprint TEXT NOT NULL DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS run_job_result_contributions (
        run_job_id TEXT PRIMARY KEY REFERENCES run_jobs(run_job_id) ON DELETE CASCADE,
        run_id TEXT NOT NULL REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
        stage_totals_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(stage_totals_json)),
        cv_outcomes_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(cv_outcomes_json)),
        result_fingerprint TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS ix_pipeline_runs_created ON pipeline_runs(created_at DESC, run_id DESC);
    CREATE INDEX IF NOT EXISTS ix_pipeline_runs_archived ON pipeline_runs(archived_at, created_at DESC);

    CREATE TABLE IF NOT EXISTS run_inputs (
        run_id TEXT PRIMARY KEY REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
        original_filename TEXT NOT NULL,
        media_type TEXT NOT NULL,
        byte_length INTEGER NOT NULL CHECK (byte_length >= 0),
        sha256 TEXT NOT NULL,
        record_count INTEGER NOT NULL CHECK (record_count >= 0),
        jobs_snapshot_json TEXT NOT NULL CHECK (json_valid(jobs_snapshot_json)),
        jobs_manifest_json TEXT NOT NULL CHECK (json_valid(jobs_manifest_json)),
        candidate_profile_id TEXT REFERENCES candidate_profiles(candidate_profile_id) ON DELETE RESTRICT,
        candidate_profile_revision_id TEXT REFERENCES candidate_profile_revisions(profile_revision_id) ON DELETE RESTRICT,
        candidate_profile_revision INTEGER,
        candidate_profile_schema_version TEXT,
        candidate_profile_checksum TEXT,
        candidate_profile_name TEXT NOT NULL,
        candidate_profile_json TEXT NOT NULL CHECK (json_valid(candidate_profile_json)),
        settings_revision TEXT NOT NULL,
        settings_snapshot_json TEXT NOT NULL CHECK (json_valid(settings_snapshot_json)),
        synonym_policy_bundle_revision_id TEXT REFERENCES synonym_policy_bundle_revisions(bundle_revision_id) ON DELETE RESTRICT,
        synonym_policy_bundle_checksum TEXT,
        synonym_policy_bundle_snapshot_json TEXT CHECK (
            synonym_policy_bundle_snapshot_json IS NULL OR json_valid(synonym_policy_bundle_snapshot_json)
        ),
        run_input_contract_version TEXT,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS tracked_companies (
        company_id TEXT PRIMARY KEY,
        company_name TEXT NOT NULL COLLATE NOCASE CHECK (length(trim(company_name)) BETWEEN 1 AND 120),
        careers_url TEXT NOT NULL COLLATE NOCASE UNIQUE,
        provider_id TEXT NOT NULL,
        provider_label TEXT,
        provider_config_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(provider_config_json) AND json_type(provider_config_json) = 'object'),
        catalog_id TEXT,
        catalog_source TEXT,
        catalog_revision TEXT,
        is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        is_scannable INTEGER NOT NULL DEFAULT 1 CHECK (is_scannable IN (0, 1)),
        row_revision INTEGER NOT NULL DEFAULT 1 CHECK (row_revision > 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS ix_tracked_companies_active_name
        ON tracked_companies(is_active, is_scannable, company_name COLLATE NOCASE, company_id);

    CREATE TABLE IF NOT EXISTS scans (
        scan_id TEXT PRIMARY KEY,
        scan_name TEXT NOT NULL CHECK (length(scan_name) <= 120),
        execution_status TEXT NOT NULL CHECK (execution_status IN ('queued', 'running', 'cancelling', 'succeeded', 'failed', 'cancelled')),
        lifecycle TEXT NOT NULL DEFAULT 'active' CHECK (lifecycle IN ('active', 'archived')),
        row_revision INTEGER NOT NULL DEFAULT 1 CHECK (row_revision > 0),
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        archived_at TEXT,
        cancel_requested_at TEXT,
        queue_job_id TEXT,
        claim_id TEXT,
        heartbeat_at TEXT,
        recovery_state TEXT NOT NULL DEFAULT 'none',
        rerun_of_scan_id TEXT REFERENCES scans(scan_id) ON DELETE SET NULL,
        failure_code TEXT,
        failure_message TEXT,
        progress_completed INTEGER NOT NULL DEFAULT 0 CHECK (progress_completed >= 0),
        progress_total INTEGER NOT NULL DEFAULT 0 CHECK (progress_total >= 0),
        CHECK ((lifecycle = 'active' AND archived_at IS NULL) OR (lifecycle = 'archived' AND archived_at IS NOT NULL)),
        CHECK (archived_at IS NULL OR execution_status IN ('succeeded', 'failed', 'cancelled'))
    );
    CREATE INDEX IF NOT EXISTS ix_scans_lifecycle_created
        ON scans(lifecycle, created_at DESC, scan_id DESC);

    CREATE TABLE IF NOT EXISTS scan_inputs (
        scan_id TEXT PRIMARY KEY REFERENCES scans(scan_id) ON DELETE CASCADE,
        input_json TEXT NOT NULL CHECK (json_valid(input_json)),
        company_snapshots_json TEXT NOT NULL CHECK (json_valid(company_snapshots_json)),
        publication_cutoff TEXT,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS scan_outputs (
        scan_id TEXT PRIMARY KEY REFERENCES scans(scan_id) ON DELETE CASCADE,
        output_json TEXT NOT NULL CHECK (json_valid(output_json) AND json_type(output_json) = 'array'),
        sha256 TEXT NOT NULL,
        byte_length INTEGER NOT NULL CHECK (byte_length >= 0),
        record_count INTEGER NOT NULL CHECK (record_count >= 0),
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS run_scan_inputs (
        run_id TEXT NOT NULL REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
        scan_id TEXT NOT NULL REFERENCES scans(scan_id) ON DELETE RESTRICT,
        source_ordinal INTEGER NOT NULL CHECK (source_ordinal >= 0),
        scan_output_sha256 TEXT NOT NULL,
        PRIMARY KEY (run_id, scan_id),
        UNIQUE (run_id, source_ordinal)
    );

    CREATE TABLE IF NOT EXISTS run_stage_executions (
        run_id TEXT NOT NULL REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
        stage_id TEXT NOT NULL CHECK (stage_id IN ('enrichment', 'screening', 'shortlisting', 'ranking', 'cv-analysis', 'cv-generation')),
        ordinal INTEGER NOT NULL CHECK (ordinal BETWEEN 1 AND 6),
        status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'succeeded', 'warning', 'partial', 'failed', 'cancelled', 'skipped')),
        progress_completed INTEGER NOT NULL DEFAULT 0 CHECK (progress_completed >= 0),
        progress_total INTEGER NOT NULL DEFAULT 0 CHECK (progress_total >= 0),
        passed_count INTEGER NOT NULL DEFAULT 0 CHECK (passed_count >= 0),
        rejected_count INTEGER NOT NULL DEFAULT 0 CHECK (rejected_count >= 0),
        review_required_count INTEGER NOT NULL DEFAULT 0 CHECK (review_required_count >= 0),
        skipped_count INTEGER NOT NULL DEFAULT 0 CHECK (skipped_count >= 0),
        started_at TEXT,
        finished_at TEXT,
        duration_ms INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
        warning_json TEXT,
        error_code TEXT,
        error_message TEXT,
        evidence_reference TEXT,
        row_revision INTEGER NOT NULL DEFAULT 1 CHECK (row_revision > 0),
        PRIMARY KEY (run_id, stage_id),
        UNIQUE (run_id, ordinal)
    );

    CREATE TABLE IF NOT EXISTS run_jobs (
        run_job_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
        source_index INTEGER NOT NULL CHECK (source_index >= 0),
        source_fingerprint TEXT NOT NULL,
        source_snapshot_json TEXT NOT NULL CHECK (json_valid(source_snapshot_json)),
        source_url TEXT,
        title TEXT NOT NULL,
        company TEXT,
        location TEXT,
        work_mode TEXT,
        language TEXT,
        seniority TEXT,
        role_family TEXT,
        domain TEXT,
        skills_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(skills_json)),
        ai_score REAL,
        score_status TEXT,
        search_text_normalized TEXT NOT NULL DEFAULT '',
        title_sort_key TEXT NOT NULL DEFAULT '',
        query_projection_version INTEGER NOT NULL DEFAULT 0 CHECK (query_projection_version >= 0),
        current_stage_id TEXT,
        current_cv_version_id TEXT,
        current_cv_evaluation_id TEXT,
        row_revision INTEGER NOT NULL DEFAULT 1 CHECK (row_revision > 0),
        UNIQUE (run_id, source_index)
    );
    CREATE INDEX IF NOT EXISTS ix_run_jobs_title ON run_jobs(run_id, title COLLATE NOCASE, run_job_id);
    CREATE INDEX IF NOT EXISTS ix_run_jobs_fingerprint ON run_jobs(source_fingerprint);

    CREATE TABLE IF NOT EXISTS run_job_stage_results (
        run_job_id TEXT NOT NULL REFERENCES run_jobs(run_job_id) ON DELETE CASCADE,
        stage_id TEXT NOT NULL CHECK (stage_id IN ('enrichment', 'screening', 'shortlisting', 'ranking', 'cv-analysis', 'cv-generation')),
        status TEXT NOT NULL CHECK (status IN ('pending', 'passed', 'rejected', 'blocked', 'skipped', 'failed', 'review_required', 'generated')),
        outcome_code TEXT,
        reason_code TEXT,
        evidence_json TEXT CHECK (evidence_json IS NULL OR json_valid(evidence_json)),
        skip_is_terminal_rejection INTEGER NOT NULL DEFAULT 0 CHECK (skip_is_terminal_rejection IN (0, 1)),
        started_at TEXT,
        finished_at TEXT,
        row_revision INTEGER NOT NULL DEFAULT 1 CHECK (row_revision > 0),
        PRIMARY KEY (run_job_id, stage_id)
    );
    CREATE INDEX IF NOT EXISTS ix_run_job_stage_results_stage_status ON run_job_stage_results(stage_id, run_job_id, status);

    CREATE TABLE IF NOT EXISTS cv_versions (
        version_id TEXT PRIMARY KEY,
        run_job_id TEXT REFERENCES run_jobs(run_job_id) ON DELETE CASCADE,
        parent_cv_version_id TEXT REFERENCES cv_versions(version_id),
        ordinal INTEGER,
        generation_status TEXT NOT NULL DEFAULT 'pending' CHECK (generation_status IN ('pending', 'running', 'generated', 'review_required', 'not_validated', 'pdf_failed', 'validation_failed', 'generation_failed', 'persistence_failed', 'cancelled')),
        created_at TEXT,
        started_at TEXT,
        finished_at TEXT,
        duration_ms INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
        generator_id TEXT,
        model_id TEXT,
        prompt_id TEXT,
        schema_id TEXT,
        source_profile_revision TEXT,
        source_settings_revision TEXT,
        input_snapshot_json TEXT CHECK (input_snapshot_json IS NULL OR json_valid(input_snapshot_json)),
        input_checksum TEXT,
        filename TEXT,
        media_type TEXT,
        content_length INTEGER CHECK (content_length IS NULL OR content_length >= 0),
        content_checksum TEXT,
        content_blob BLOB,
        storage_path TEXT,
        error_code TEXT,
        error_message TEXT,
        action_id TEXT,
        idempotency_key TEXT,
        run_id TEXT,
        job_url TEXT,
        fit_classification TEXT,
        generated_at TEXT,
        cv_generation_model TEXT,
        cv_prompt_version TEXT,
        cv_schema_version TEXT,
        cv_structured_json TEXT,
        cv_markdown TEXT,
        cv_generation_input_fingerprint TEXT,
        cv_generation_reuse_status TEXT,
        quality_warnings_json TEXT CHECK (quality_warnings_json IS NULL OR json_valid(quality_warnings_json)),
        pdf_status TEXT NOT NULL DEFAULT 'pending' CHECK (pdf_status IN ('pending', 'generated', 'failed')),
        pdf_error_code TEXT,
        pdf_error_message TEXT,
        submission_clearance TEXT NOT NULL DEFAULT 'blocked' CHECK (submission_clearance IN ('blocked', 'eligible')),
        pdf_filename TEXT,
        pdf_media_type TEXT,
        pdf_content_length INTEGER CHECK (pdf_content_length IS NULL OR pdf_content_length >= 0),
        pdf_content_checksum TEXT,
        pdf_content_blob BLOB,
        UNIQUE (run_job_id, ordinal),
        CHECK (generation_status NOT IN ('generated', 'review_required', 'not_validated', 'pdf_failed') OR (content_blob IS NOT NULL AND content_checksum IS NOT NULL AND content_length IS NOT NULL))
    );
    CREATE UNIQUE INDEX IF NOT EXISTS ux_cv_versions_idempotency
        ON cv_versions(run_job_id, idempotency_key) WHERE idempotency_key IS NOT NULL;

    CREATE TABLE IF NOT EXISTS cv_validation_quarantine (
        quarantine_id TEXT PRIMARY KEY,
        run_id TEXT,
        job_url TEXT,
        attempt_id TEXT,
        version_id TEXT,
        parent_version_id TEXT,
        availability TEXT NOT NULL CHECK (availability IN ('complete', 'partial', 'unavailable')),
        structured_cv_json TEXT CHECK (structured_cv_json IS NULL OR json_valid(structured_cv_json)),
        markdown_text TEXT,
        validation_json TEXT CHECK (validation_json IS NULL OR json_valid(validation_json)),
        diagnostics_json TEXT NOT NULL CHECK (json_valid(diagnostics_json)),
        fingerprints_json TEXT CHECK (fingerprints_json IS NULL OR json_valid(fingerprints_json)),
        trace_ref TEXT,
        checksums_json TEXT CHECK (checksums_json IS NULL OR json_valid(checksums_json)),
        idempotency_key TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL,
        immutable INTEGER NOT NULL DEFAULT 1 CHECK (immutable = 1),
        CHECK (availability != 'complete' OR (structured_cv_json IS NOT NULL AND markdown_text IS NOT NULL)),
        CHECK (availability != 'partial' OR (structured_cv_json IS NOT NULL OR markdown_text IS NOT NULL)),
        CHECK (availability = 'unavailable' OR structured_cv_json IS NOT NULL OR markdown_text IS NOT NULL)
    );
    CREATE INDEX IF NOT EXISTS ix_cv_validation_quarantine_run ON cv_validation_quarantine(run_id, created_at);
    CREATE INDEX IF NOT EXISTS ix_cv_validation_quarantine_job ON cv_validation_quarantine(job_url, created_at);

    CREATE TABLE IF NOT EXISTS cv_generation_artifacts (
        artifact_id TEXT PRIMARY KEY,
        run_id TEXT,
        run_job_id TEXT,
        job_url TEXT,
        attempt_id TEXT NOT NULL,
        attempt_number INTEGER NOT NULL CHECK (attempt_number > 0),
        attempt_kind TEXT NOT NULL CHECK (attempt_kind IN ('initial', 'repair', 'merge', 'regeneration', 'trim')),
        parent_artifact_id TEXT,
        artifact_type TEXT NOT NULL CHECK (artifact_type IN ('markdown', 'pdf')),
        artifact_status TEXT NOT NULL CHECK (artifact_status IN ('produced', 'invalid', 'failed', 'unavailable')),
        artifact_path TEXT,
        byte_length INTEGER CHECK (byte_length IS NULL OR byte_length >= 0),
        content_checksum TEXT,
        validation_json TEXT CHECK (validation_json IS NULL OR json_valid(validation_json)),
        render_json TEXT CHECK (render_json IS NULL OR json_valid(render_json)),
        diagnostics_json TEXT NOT NULL CHECK (json_valid(diagnostics_json)),
        idempotency_key TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL,
        immutable INTEGER NOT NULL DEFAULT 1 CHECK (immutable = 1),
        CHECK (artifact_status IN ('failed', 'unavailable') OR artifact_path IS NOT NULL)
    );
    CREATE INDEX IF NOT EXISTS ix_cv_generation_artifacts_run
        ON cv_generation_artifacts(run_id, created_at);
    CREATE INDEX IF NOT EXISTS ix_cv_generation_artifacts_job
        ON cv_generation_artifacts(run_job_id, created_at);

    CREATE TABLE IF NOT EXISTS cv_evaluations (
        cv_evaluation_id TEXT PRIMARY KEY,
        cv_version_id TEXT NOT NULL REFERENCES cv_versions(version_id) ON DELETE CASCADE,
        status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'succeeded', 'failed')),
        fit_classification TEXT CHECK (fit_classification IS NULL OR fit_classification IN ('strong', 'stretch', 'skip')),
        score REAL,
        reason TEXT,
        evidence_json TEXT CHECK (evidence_json IS NULL OR json_valid(evidence_json)),
        evaluator_id TEXT,
        model_id TEXT,
        prompt_id TEXT,
        schema_id TEXT,
        started_at TEXT,
        finished_at TEXT,
        error_code TEXT,
        error_message TEXT,
        retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
        next_retry_at TEXT,
        is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
        CHECK (status != 'succeeded' OR fit_classification IS NOT NULL)
    );
    CREATE UNIQUE INDEX IF NOT EXISTS ux_cv_evaluations_current
        ON cv_evaluations(cv_version_id) WHERE is_current = 1;

    CREATE TABLE IF NOT EXISTS cv_review_events (
        review_event_id TEXT PRIMARY KEY,
        cv_version_id TEXT NOT NULL REFERENCES cv_versions(version_id) ON DELETE CASCADE,
        cv_evaluation_id TEXT REFERENCES cv_evaluations(cv_evaluation_id) ON DELETE SET NULL,
        from_state TEXT CHECK (from_state IS NULL OR from_state IN ('none', 'stretch', 'manual_required', 'approved', 'rejected')),
        to_state TEXT NOT NULL CHECK (to_state IN ('none', 'stretch', 'manual_required', 'approved', 'rejected')),
        actor TEXT NOT NULL,
        note TEXT,
        action_id TEXT,
        idempotency_key TEXT,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS requirement_resolutions (
        resolution_id TEXT PRIMARY KEY,
        candidate_profile_id TEXT NOT NULL,
        candidate_profile_revision TEXT NOT NULL,
        source_profile_fingerprint TEXT NOT NULL,
        resolution_key TEXT NOT NULL,
        requirement_instance_id TEXT NOT NULL,
        resolution_action TEXT NOT NULL CHECK (resolution_action IN ('RESOLVE_WITH_ANSWER', 'CONFIRM_OMIT', 'OVERRIDE_BLOCK')),
        resolution_payload_json TEXT NOT NULL CHECK (json_valid(resolution_payload_json)),
        actor TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (candidate_profile_id, candidate_profile_revision, source_profile_fingerprint, resolution_key, requirement_instance_id)
    );
    CREATE INDEX IF NOT EXISTS ix_requirement_resolutions_lookup
        ON requirement_resolutions(candidate_profile_id, candidate_profile_revision, source_profile_fingerprint, resolution_key, requirement_instance_id);

    CREATE TABLE IF NOT EXISTS requirement_resolution_enqueue_intents (
        intent_id TEXT PRIMARY KEY,
        resolution_id TEXT NOT NULL UNIQUE REFERENCES requirement_resolutions(resolution_id) ON DELETE CASCADE,
        run_id TEXT NOT NULL,
        job_url TEXT NOT NULL,
        actor TEXT NOT NULL,
        note TEXT,
        idempotency_key TEXT NOT NULL UNIQUE,
        action_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'enqueued', 'failed')),
        queue_job_id TEXT,
        error_message TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS ix_requirement_resolution_enqueue_intents_status
        ON requirement_resolution_enqueue_intents(status, updated_at);

    CREATE TABLE IF NOT EXISTS bookmarks (
        bookmark_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
        run_job_id TEXT NOT NULL REFERENCES run_jobs(run_job_id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (run_job_id)
    );
    CREATE INDEX IF NOT EXISTS ix_bookmarks_run_created
        ON bookmarks(run_id, created_at DESC, bookmark_id);

    CREATE TABLE IF NOT EXISTS synonym_policy_type_revisions (
        type_revision_id TEXT PRIMARY KEY,
        synonym_type TEXT NOT NULL CHECK (synonym_type IN ('skills', 'domain', 'role_family')),
        revision INTEGER NOT NULL CHECK (revision > 0),
        editor_text TEXT NOT NULL,
        normalized_policy_json TEXT NOT NULL CHECK (json_valid(normalized_policy_json)),
        checksum TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (synonym_type, revision),
        UNIQUE (synonym_type, checksum)
    );

    CREATE TABLE IF NOT EXISTS synonym_policy_drafts (
        synonym_type TEXT PRIMARY KEY CHECK (synonym_type IN ('skills', 'domain', 'role_family')),
        editor_text TEXT NOT NULL,
        normalized_policy_json TEXT CHECK (normalized_policy_json IS NULL OR json_valid(normalized_policy_json)),
        issues_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(issues_json)),
        validation_status TEXT NOT NULL CHECK (validation_status IN ('valid', 'invalid')),
        base_type_revision_id TEXT REFERENCES synonym_policy_type_revisions(type_revision_id) ON DELETE RESTRICT,
        revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
        updated_at TEXT NOT NULL,
        CHECK (
            (validation_status = 'valid' AND normalized_policy_json IS NOT NULL)
            OR validation_status = 'invalid'
        )
    );

    CREATE TABLE IF NOT EXISTS synonym_policy_bundle_revisions (
        bundle_revision_id TEXT PRIMARY KEY,
        revision INTEGER NOT NULL UNIQUE CHECK (revision > 0),
        skills_type_revision_id TEXT NOT NULL REFERENCES synonym_policy_type_revisions(type_revision_id) ON DELETE RESTRICT,
        domain_type_revision_id TEXT NOT NULL REFERENCES synonym_policy_type_revisions(type_revision_id) ON DELETE RESTRICT,
        role_family_type_revision_id TEXT NOT NULL REFERENCES synonym_policy_type_revisions(type_revision_id) ON DELETE RESTRICT,
        bundle_checksum TEXT NOT NULL UNIQUE,
        normalized_bundle_json TEXT NOT NULL CHECK (json_valid(normalized_bundle_json)),
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS synonym_policy_state (
        state_id INTEGER PRIMARY KEY CHECK (state_id = 1),
        active_bundle_revision_id TEXT REFERENCES synonym_policy_bundle_revisions(bundle_revision_id) ON DELETE RESTRICT,
        mirror_status TEXT NOT NULL DEFAULT 'in_sync' CHECK (mirror_status IN ('in_sync', 'repair_required', 'repair_failed')),
        mirror_error_code TEXT,
        revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
        updated_at TEXT NOT NULL,
        CHECK (mirror_status = 'repair_failed' OR mirror_error_code IS NULL)
    );

    CREATE TABLE IF NOT EXISTS synonym_suggestions (
        suggestion_id TEXT PRIMARY KEY,
        synonym_type TEXT NOT NULL CHECK (synonym_type IN ('skills', 'domain', 'role_family')),
        alias TEXT NOT NULL,
        canonical TEXT NOT NULL,
        normalized_alias TEXT NOT NULL,
        normalized_canonical TEXT NOT NULL,
        concept_key TEXT NOT NULL UNIQUE,
        confidence REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
        evidence_note TEXT,
        candidate_canonicals_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(candidate_canonicals_json)),
        review_status TEXT NOT NULL CHECK (review_status IN ('pending', 'approved', 'declined')),
        policy_effect TEXT NOT NULL DEFAULT 'absent' CHECK (policy_effect IN ('absent', 'active', 'blocked')),
        decided_at TEXT,
        decided_by TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
        UNIQUE (synonym_type, normalized_alias, normalized_canonical),
        CHECK (
            (review_status = 'approved' AND policy_effect IN ('active', 'blocked'))
            OR
            (review_status IN ('pending', 'declined') AND policy_effect = 'absent')
        )
    );
    CREATE INDEX IF NOT EXISTS ix_synonym_suggestions_queue
        ON synonym_suggestions(synonym_type, review_status, updated_at DESC, suggestion_id);

    CREATE TABLE IF NOT EXISTS synonym_suggestion_sources (
        suggestion_id TEXT NOT NULL REFERENCES synonym_suggestions(suggestion_id) ON DELETE CASCADE,
        run_id TEXT NOT NULL REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
        evidence_json TEXT NOT NULL CHECK (json_valid(evidence_json)),
        occurrence_count INTEGER NOT NULL DEFAULT 1 CHECK (occurrence_count > 0),
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        PRIMARY KEY (suggestion_id, run_id)
    );

    CREATE TABLE IF NOT EXISTS synonym_processing_runs (
        processing_run_id TEXT PRIMARY KEY,
        processed_at TEXT NOT NULL,
        total_processed INTEGER NOT NULL CHECK (total_processed >= 0),
        approved_count INTEGER NOT NULL CHECK (approved_count >= 0),
        declined_count INTEGER NOT NULL CHECK (declined_count >= 0),
        pending_count INTEGER NOT NULL CHECK (pending_count >= 0),
        successfully_added_count INTEGER NOT NULL CHECK (successfully_added_count >= 0),
        source_operation TEXT NOT NULL,
        issue_count INTEGER NOT NULL DEFAULT 0 CHECK (issue_count >= 0),
        summary_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(summary_json))
    );
    CREATE INDEX IF NOT EXISTS ix_synonym_processing_runs_processed
        ON synonym_processing_runs(processed_at DESC, processing_run_id);

    CREATE TABLE IF NOT EXISTS pipeline_settings (
        setting_key TEXT NOT NULL,
        setting_value_json TEXT NOT NULL,
        updated_by TEXT,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS custom_api_providers (
        provider_id TEXT PRIMARY KEY,
        display_name TEXT NOT NULL COLLATE NOCASE CHECK (length(trim(display_name)) BETWEEN 1 AND 120),
        compatibility TEXT NOT NULL CHECK (compatibility IN ('openai', 'anthropic')),
        revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (display_name)
    );

    CREATE TABLE IF NOT EXISTS api_provider_connections (
        provider_id TEXT PRIMARY KEY,
        base_url TEXT,
        api_type TEXT NOT NULL,
        verification_status TEXT NOT NULL CHECK (verification_status IN ('verified', 'not_configured')),
        verified_at TEXT,
        connection_revision INTEGER NOT NULL CHECK (connection_revision > 0),
        credential_account TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK (
            (verification_status = 'verified' AND verified_at IS NOT NULL)
            OR
            (verification_status = 'not_configured' AND verified_at IS NULL)
        )
    );

    CREATE TABLE IF NOT EXISTS api_provider_state (
        provider_id TEXT PRIMARY KEY,
        revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS api_provider_models (
        model_record_id TEXT PRIMARY KEY,
        provider_id TEXT NOT NULL,
        model_id TEXT NOT NULL CHECK (length(trim(model_id)) BETWEEN 1 AND 255),
        validation_status TEXT NOT NULL CHECK (validation_status IN ('validated', 'needs_retest')),
        validated_connection_revision INTEGER CHECK (validated_connection_revision > 0),
        last_tested_at TEXT,
        last_test_error_code TEXT CHECK (last_test_error_code IS NULL OR length(last_test_error_code) <= 120),
        revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (provider_id, model_id),
        CHECK (
            validation_status != 'validated'
            OR
            (validated_connection_revision IS NOT NULL AND last_tested_at IS NOT NULL AND last_test_error_code IS NULL)
        )
    );

    CREATE TABLE IF NOT EXISTS configuration_resources (
        resource_name TEXT PRIMARY KEY,
        resource_json TEXT NOT NULL CHECK (json_valid(resource_json)),
        revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS integration_migrations (
        migration_key TEXT PRIMARY KEY,
        details_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(details_json)),
        completed_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS idempotent_actions (
        action_id TEXT PRIMARY KEY,
        action_scope TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
        response_json TEXT CHECK (response_json IS NULL OR json_valid(response_json)),
        response_blob BLOB,
        response_media_type TEXT,
        response_filename TEXT,
        response_checksum TEXT,
        error_json TEXT CHECK (error_json IS NULL OR json_valid(error_json)),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (action_scope, idempotency_key),
        CHECK (
            status != 'succeeded'
            OR
            (
                response_json IS NOT NULL
                AND response_blob IS NULL
                AND response_media_type IS NULL
                AND response_filename IS NULL
                AND response_checksum IS NULL
            )
            OR
            (
                response_json IS NULL
                AND response_blob IS NOT NULL
                AND response_media_type IS NOT NULL
                AND response_filename IS NOT NULL
                AND response_checksum IS NOT NULL
            )
        )
    );
    """
    foreign_keys_disabled = version in {4, 7, 8}
    if foreign_keys_disabled:
        conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for statement in schema.split(";"):
            if statement.strip():
                conn.execute(statement)
        stage_execution_columns = {
            str(row[1] or "")
            for row in conn.execute("PRAGMA table_info(run_stage_executions)").fetchall()
        }
        for column in ("review_required_count", "skipped_count"):
            if column not in stage_execution_columns:
                conn.execute(
                    f"ALTER TABLE run_stage_executions ADD COLUMN {column} "
                    "INTEGER NOT NULL DEFAULT 0 CHECK (" + column + " >= 0)"
                )
        pipeline_run_columns = {
            str(row[1] or "")
            for row in conn.execute("PRAGMA table_info(pipeline_runs)").fetchall()
        }
        if "job_result_revision" not in pipeline_run_columns:
            conn.execute(
                "ALTER TABLE pipeline_runs ADD COLUMN job_result_revision INTEGER NOT NULL DEFAULT 0"
            )
        if "settings_used_json" not in pipeline_run_columns:
            conn.execute("ALTER TABLE pipeline_runs ADD COLUMN settings_used_json TEXT")
        if "search_text_normalized" not in pipeline_run_columns:
            conn.execute("ALTER TABLE pipeline_runs ADD COLUMN search_text_normalized TEXT NOT NULL DEFAULT ''")
            pipeline_run_columns.add("search_text_normalized")
        synonym_columns = {
            str(row[1] or "")
            for row in conn.execute("PRAGMA table_info(synonym_suggestions)").fetchall()
        }
        if "confidence" not in synonym_columns:
            conn.execute("ALTER TABLE synonym_suggestions ADD COLUMN confidence REAL")
        if "evidence_note" not in synonym_columns:
            conn.execute("ALTER TABLE synonym_suggestions ADD COLUMN evidence_note TEXT")
        if "candidate_canonicals_json" not in synonym_columns:
            conn.execute(
                "ALTER TABLE synonym_suggestions ADD COLUMN candidate_canonicals_json TEXT NOT NULL DEFAULT '[]'"
            )
        cv_version_columns = {
            str(row[1] or "")
            for row in conn.execute("PRAGMA table_info(cv_versions)").fetchall()
        }
        if "quality_warnings_json" not in cv_version_columns:
            conn.execute("ALTER TABLE cv_versions ADD COLUMN quality_warnings_json TEXT")
            if "warning_envelope_json" in cv_version_columns:
                conn.execute(
                    "UPDATE cv_versions SET quality_warnings_json=warning_envelope_json "
                    "WHERE quality_warnings_json IS NULL"
                )
            _ensure_cv_validation_quarantine_table(conn)
        _ensure_cv_generation_artifacts_table(conn)
        _ensure_cv_lifecycle_columns(conn)
        _ensure_run_inputs_snapshot_columns(conn)
        _ensure_scan_execution_columns(conn)
        _ensure_run_history_migration_tables(conn)
        _ensure_process_event_tables(conn, migrate_legacy=False)
        if version == 6:
            _migrate_control_plane_schema_6_to_7(conn)
        if version == 7:
            _migrate_control_plane_schema_7_to_8(conn)
        if version in {6, 7, 8}:
            _migrate_control_plane_schema_8_to_9(conn)
        _ensure_run_job_query_projection_columns(conn, existing_version=version)
        _ensure_run_job_result_aggregates(conn, existing_version=version)
        _quarantine_legacy_example_companies(conn)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_tracked_companies_catalog_identity "
            "ON tracked_companies(catalog_source, catalog_id) "
            "WHERE catalog_source IS NOT NULL AND catalog_id IS NOT NULL"
        )
        _ensure_stage_reuse_schema_objects(conn)
        _ensure_run_attempts_table(conn)
        if version == 4:
            _migrate_candidate_profiles_v4_to_v5(conn)
        if candidate_profiles is not None:
            _persist_initial_profile_state(conn, candidate_profiles, startup_warning)
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        from fitcv_cp.settings_store import CONFIGURATION_RESOURCE_DEFAULTS

        conn.executemany(
            """
            INSERT OR IGNORE INTO configuration_resources (
                resource_name, resource_json, revision, updated_at
            ) VALUES (?, ?, 1, ?)
            """,
            [
                (
                    resource_name,
                    json.dumps(value, sort_keys=True, separators=(",", ":")),
                    now,
                )
                for resource_name, value in CONFIGURATION_RESOURCE_DEFAULTS.items()
            ],
        )
        for key, value in (
            ("synonym_management.apply_approved_enabled", True),
            ("synonym_management.auto_accept_suggestions_enabled", False),
        ):
            if conn.execute(
                "SELECT 1 FROM pipeline_settings WHERE setting_key = ? LIMIT 1",
                (key,),
            ).fetchone() is None:
                conn.execute(
                    "INSERT INTO pipeline_settings VALUES (?, ?, ?, ?)",
                    (key, json.dumps(value), "system", now),
                )
        if {"run_name", "compatibility_json", "search_text_normalized"} <= pipeline_run_columns:
            for row in conn.execute(
                "SELECT run_id FROM pipeline_runs WHERE search_text_normalized = ''"
            ).fetchall():
                _refresh_run_search_projection(conn, str(row[0]))
        conn.execute(f"PRAGMA user_version = {CONTROL_PLANE_SCHEMA_VERSION}")
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        if foreign_keys_disabled:
            conn.execute("PRAGMA foreign_keys = ON")


def _require_control_plane_schema(conn: sqlite3.Connection) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version != CONTROL_PLANE_SCHEMA_VERSION:
        raise DatabaseSchemaIncompatibleError(version)
    required_tables = {
        "api_provider_state",
        "configuration_resources",
        "pipeline_runs",
        "pipeline_settings",
    }
    existing_tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    missing = required_tables - existing_tables
    if missing:
        raise RuntimeError(f"control-plane schema is incomplete: {sorted(missing)}")


def resolve_candidate_profile_path(
    candidate_profile_path: Path | str | None = None,
    *,
    config_path: Path | str | None = None,
) -> Path:
    if candidate_profile_path is not None:
        return Path(candidate_profile_path)
    from fitcv.config import load_config

    configured = str(
        dict(load_config(config_path).get("paths") or {}).get("candidate_profile") or ""
    ).strip()
    if not configured:
        raise ValueError("paths.candidate_profile must be configured")
    return Path(configured)


def _policy_checksum(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

def _policy_editor_text(mappings: dict[str, str]) -> str:
    return "".join(f"{alias}: {canonical}\n" for alias, canonical in sorted(mappings.items()))


def _build_synonym_policy_blocked_issue(
    *,
    error: ValueError,
    merged: dict[str, str],
    conflicting_aliases: set[str],
    requested: dict[str, str],
    requested_canonicals: dict[str, set[str]],
) -> dict[str, Any]:
    affected_aliases = sorted(conflicting_aliases or requested)
    return {
        "code": "synonym_cycle" if "cycle" in str(error).lower() else "synonym_alias_conflict",
        "message": "Approved mapping is blocked by synonym policy validation.",
        "severity": "error",
        "lines": [
            line_number
            for line_number, (alias, _canonical) in enumerate(sorted(merged.items()), start=1)
            if alias in affected_aliases
        ],
        "aliases": affected_aliases,
        "canonicals": sorted({
            canonical
            for alias in affected_aliases
            for canonical in requested_canonicals.get(alias, set())
        }),
    }


def _normalize_synonym_policy_issues(
    issues: list[Any],
    *,
    editor_text: str,
) -> list[dict[str, Any]]:
    alias_lines: dict[str, list[int]] = {}
    for line_number, raw_line in enumerate(editor_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        alias = line.split(":", 1)[0].strip().casefold()
        if alias:
            alias_lines.setdefault(alias, []).append(line_number)

    normalized: list[dict[str, Any]] = []
    for raw_issue in issues:
        issue = dict(raw_issue) if isinstance(raw_issue, dict) else {}
        aliases = sorted({str(value).strip() for value in issue.get("aliases", []) if str(value).strip()})
        canonicals = sorted({str(value).strip() for value in issue.get("canonicals", []) if str(value).strip()})
        lines = sorted({int(value) for value in issue.get("lines", []) if isinstance(value, int) and value > 0})
        if not lines:
            lines = sorted({line for alias in aliases for line in alias_lines.get(alias.casefold(), [])})
        if not lines and editor_text.strip():
            lines = [1]
        code = str(issue.get("code") or "synonym_policy_validation")
        message = str(issue.get("message") or "Approved mapping is blocked by synonym policy validation.")
        normalized.append({
            **issue,
            "code": code,
            "message": message,
            "severity": "error",
            "lines": lines,
            "aliases": aliases,
            "canonicals": canonicals,
        })
    return normalized


def _seed_synonym_policy_bundle(conn: sqlite3.Connection, policies: dict[str, dict[str, str]]) -> None:
    if conn.execute("SELECT active_bundle_revision_id FROM synonym_policy_state WHERE state_id = 1").fetchone():
        return
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    type_ids: dict[str, str] = {}
    for synonym_type in ("skills", "domain", "role_family"):
        normalized = dict(sorted((policies.get(synonym_type) or {}).items()))
        checksum = _policy_checksum(normalized)
        type_revision_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"synonym-policy:{synonym_type}:1:{checksum}"))
        type_ids[synonym_type] = type_revision_id
        editor_text = _policy_editor_text(normalized)
        conn.execute(
            "INSERT INTO synonym_policy_type_revisions VALUES (?, ?, 1, ?, ?, ?, ?)",
            (type_revision_id, synonym_type, editor_text, json.dumps(normalized), checksum, now),
        )
        conn.execute(
            "INSERT INTO synonym_policy_drafts VALUES (?, ?, ?, '[]', 'valid', ?, 1, ?)",
            (synonym_type, editor_text, json.dumps(normalized), type_revision_id, now),
        )
    bundle = {synonym_type: dict(sorted((policies.get(synonym_type) or {}).items())) for synonym_type in type_ids}
    bundle_checksum = _policy_checksum(bundle)
    bundle_revision_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"synonym-bundle:1:{bundle_checksum}"))
    conn.execute(
        "INSERT INTO synonym_policy_bundle_revisions VALUES (?, 1, ?, ?, ?, ?, ?, ?)",
        (
            bundle_revision_id,
            type_ids["skills"],
            type_ids["domain"],
            type_ids["role_family"],
            bundle_checksum,
            json.dumps(bundle),
            now,
        ),
    )
    conn.execute(
        "INSERT INTO synonym_policy_state VALUES (1, ?, 'in_sync', NULL, 1, ?)",
        (bundle_revision_id, now),
    )

def initialize_control_plane_database(
    database_path: Path,
    candidate_profile_path: Path,
    *,
    synonym_paths: dict[str, Path] | None = None,
) -> None:
    warning: dict[str, str] | None = None
    try:
        from fitcv.candidate import load_profile_text

        base_profile = load_profile_text(candidate_profile_path.read_text(encoding="utf-8"))
        candidate_profiles = build_candidate_profile_seeds(base_profile)
    except (OSError, UnicodeError, ValueError) as exc:
        candidate_profiles = []
        warning = {
            "code": "candidate_profile_setup_required",
            "message": f"Candidate profile could not be loaded: {exc}",
            "action": "Update candidate_profile.yaml, then reset the database.",
        }
    paths = synonym_paths or {}
    policies = {
        synonym_type: load_global_synonym_map(
            synonym_type,
            path=paths.get(synonym_type),
        )
        for synonym_type in ("skills", "domain", "role_family")
    }
    with _sqlite_connection(database_path) as conn:
        _ensure_control_plane_schema(
            conn,
            candidate_profiles=candidate_profiles,
            startup_warning=warning,
        )
        _ensure_process_event_tables(conn)
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        _seed_synonym_policy_bundle(conn, policies)
        conn.commit()

    _configure_sqlite_wal(database_path)


_STARTED_CONTROL_PLANE_DATABASES: set[tuple[int, str]] = set()
_CONTROL_PLANE_STARTUP_LOCK = threading.Lock()


def _configure_sqlite_wal(database_path: Path) -> None:
    with _sqlite_connection(database_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")


def startup_control_plane_database(
    database_path: Path,
    candidate_profile_path: Path,
    *,
    synonym_paths: dict[str, Path] | None = None,
) -> None:
    """Initialize shared SQLite state and recover journals once per process/database."""
    key = (os.getpid(), str(database_path.resolve()))
    with _CONTROL_PLANE_STARTUP_LOCK:
        if key in _STARTED_CONTROL_PLANE_DATABASES:
            return
        initialize_control_plane_database(
            database_path,
            candidate_profile_path,
            synonym_paths=synonym_paths,
        )
        recover_all_process_event_journals()
        _STARTED_CONTROL_PLANE_DATABASES.add(key)


def ensure_control_plane_database(
    database_path: Path,
    candidate_profile_path: Path,
    *,
    synonym_paths: dict[str, Path] | None = None,
) -> None:
    if not database_path.exists():
        raise FileNotFoundError(
            f"control-plane database is not initialized: {database_path}; "
            "call startup_control_plane_database at process startup"
        )
    with _sqlite_connection(database_path) as conn:
        _require_control_plane_schema(conn)

def _synonym_policy_resource(conn: sqlite3.Connection, synonym_type: str) -> dict[str, Any]:
    conn.row_factory = sqlite3.Row
    draft = conn.execute(
        "SELECT * FROM synonym_policy_drafts WHERE synonym_type = ?",
        (synonym_type,),
    ).fetchone()
    state = conn.execute(
        "SELECT active_bundle_revision_id, revision, mirror_status, mirror_error_code FROM synonym_policy_state WHERE state_id = 1"
    ).fetchone()
    active_type = None
    if state and state["active_bundle_revision_id"]:
        column = {
            "skills": "skills_type_revision_id",
            "domain": "domain_type_revision_id",
            "role_family": "role_family_type_revision_id",
        }[synonym_type]
        active_type = conn.execute(
            f"""SELECT tr.* FROM synonym_policy_bundle_revisions br
                JOIN synonym_policy_type_revisions tr ON tr.type_revision_id = br.{column}
                WHERE br.bundle_revision_id = ?""",
            (state["active_bundle_revision_id"],),
        ).fetchone()
    issues = json.loads(draft["issues_json"]) if draft else []
    if draft and active_type and issues:
        active_mapping = json.loads(active_type["normalized_policy_json"])
        conflicts: list[tuple[int, str, str, str]] = []
        for line_number, raw_line in enumerate(str(draft["editor_text"]).splitlines(), start=1):
            parsed = parse_synonym_editor_text(synonym_type, raw_line)
            for alias, canonical in parsed["mappings"].items():
                active_canonical = active_mapping.get(alias)
                if active_canonical is not None and active_canonical != canonical:
                    conflicts.append((line_number, alias, canonical, active_canonical))
        if conflicts:
            conflict_lines = sorted({item[0] for item in conflicts})
            conflict_aliases = sorted({item[1] for item in conflicts})
            conflict_canonicals = sorted({
                canonical
                for _line, _alias, canonical, active_canonical in conflicts
                for canonical in (canonical, active_canonical)
            })
            issues = [
                {
                    **issue,
                    "lines": conflict_lines,
                    "aliases": conflict_aliases,
                    "canonicals": conflict_canonicals,
                }
                if (
                    isinstance(issue, dict)
                    and issue.get("code") == "synonym_alias_conflict"
                    and not any(issue.get(key) for key in ("lines", "aliases", "canonicals"))
                )
                else issue
                for issue in issues
            ]
    issues = _normalize_synonym_policy_issues(
        issues,
        editor_text=str(draft["editor_text"]) if draft else "",
    )
    return {
        "synonym_type": synonym_type,
        "editor_text": str(draft["editor_text"]) if draft else (_policy_editor_text(json.loads(active_type["normalized_policy_json"])) if active_type else ""),
        "normalized_policy": json.loads(draft["normalized_policy_json"]) if draft and draft["normalized_policy_json"] else None,
        "issues": issues,
        "validation_status": str(draft["validation_status"]) if draft else "valid",
        "draft_revision": int(draft["revision"]) if draft else 0,
        "active_type_revision_id": str(active_type["type_revision_id"]) if active_type else None,
        "active_type_revision": int(active_type["revision"]) if active_type else 0,
        "active_bundle_revision_id": str(state["active_bundle_revision_id"]) if state and state["active_bundle_revision_id"] else None,
        "active_bundle_revision": int(state["revision"]) if state else 0,
        "mirror_status": str(state["mirror_status"]) if state else "in_sync",
        "mirror_error_code": state["mirror_error_code"] if state else None,
    }

def get_synonym_policy(
    synonym_type: str,
    *,
    database_path: Path | None = None,
) -> dict[str, Any]:
    if synonym_type not in {"skills", "domain", "role_family"}:
        raise ValueError(f"unsupported synonym type: {synonym_type}")
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        return _synonym_policy_resource(conn, synonym_type)

def save_synonym_policy_draft(
    synonym_type: str,
    *,
    editor_text: str,
    normalized_policy: dict[str, str] | None,
    issues: list[dict[str, Any]],
    expected_draft_revision: int,
    database_path: Path | None = None,
) -> dict[str, Any]:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT revision FROM synonym_policy_drafts WHERE synonym_type = ?",
            (synonym_type,),
        ).fetchone()
        current_revision = int(current[0]) if current else 0
        if current_revision != int(expected_draft_revision):
            conn.rollback()
            raise SynonymPolicyRevisionConflict("Synonym policy draft changed since last read")
        active = _synonym_policy_resource(conn, synonym_type)
        revision = current_revision + 1
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        conn.execute(
            """INSERT INTO synonym_policy_drafts (
                    synonym_type, editor_text, normalized_policy_json, issues_json,
                    validation_status, base_type_revision_id, revision, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(synonym_type) DO UPDATE SET
                    editor_text=excluded.editor_text,
                    normalized_policy_json=excluded.normalized_policy_json,
                    issues_json=excluded.issues_json,
                    validation_status=excluded.validation_status,
                    base_type_revision_id=excluded.base_type_revision_id,
                    revision=excluded.revision,
                    updated_at=excluded.updated_at""",
            (
                synonym_type,
                editor_text,
                json.dumps(normalized_policy) if normalized_policy is not None else None,
                json.dumps(issues),
                "valid" if not issues else "invalid",
                active["active_type_revision_id"],
                revision,
                now,
            ),
        )
        conn.commit()
        return _synonym_policy_resource(conn, synonym_type)

def resolve_active_synonym_bundle(*, database_path: Path | None = None) -> dict[str, Any]:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT br.*, ps.mirror_status, ps.mirror_error_code,
                      skills.revision AS skills_type_revision,
                      domain.revision AS domain_type_revision,
                      role_family.revision AS role_family_type_revision
               FROM synonym_policy_state ps
               JOIN synonym_policy_bundle_revisions br
                 ON br.bundle_revision_id = ps.active_bundle_revision_id
               JOIN synonym_policy_type_revisions skills
                 ON skills.type_revision_id = br.skills_type_revision_id
               JOIN synonym_policy_type_revisions domain
                 ON domain.type_revision_id = br.domain_type_revision_id
               JOIN synonym_policy_type_revisions role_family
                 ON role_family.type_revision_id = br.role_family_type_revision_id
               WHERE ps.state_id = 1"""
        ).fetchone()
    if row is None:
        return {
            "bundle_revision_id": None,
            "revision": 0,
            "bundle_checksum": None,
            "normalized_bundle": {"skills": {}, "domain": {}, "role_family": {}},
            "type_revisions": {},
            "mirror_status": "in_sync",
            "mirror_error_code": None,
        }
    return {
        "bundle_revision_id": str(row["bundle_revision_id"]),
        "revision": int(row["revision"]),
        "bundle_checksum": str(row["bundle_checksum"]),
        "normalized_bundle": json.loads(row["normalized_bundle_json"]),
        "type_revisions": {
            "skills": {
                "type_revision_id": str(row["skills_type_revision_id"]),
                "revision": int(row["skills_type_revision"]),
            },
            "domain": {
                "type_revision_id": str(row["domain_type_revision_id"]),
                "revision": int(row["domain_type_revision"]),
            },
            "role_family": {
                "type_revision_id": str(row["role_family_type_revision_id"]),
                "revision": int(row["role_family_type_revision"]),
            },
        },
        "mirror_status": str(row["mirror_status"]),
        "mirror_error_code": row["mirror_error_code"],
    }

def repair_active_synonym_policy_mirrors(
    *,
    database_path: Path | None = None,
    synonym_paths: dict[str, Path] | None = None,
) -> dict[str, Any]:
    path = database_path or Path(_local_sqlite_path())
    active = resolve_active_synonym_bundle(database_path=path)
    try:
        repair_synonym_policy_mirrors(active["normalized_bundle"], paths=synonym_paths)
    except (OSError, UnicodeError, ValueError):
        with _sqlite_connection(path) as conn:
            _require_control_plane_schema(conn)
            conn.execute(
                """UPDATE synonym_policy_state
                   SET mirror_status='repair_failed', mirror_error_code=?, updated_at=?
                   WHERE state_id=1""",
                (
                    "synonym_mirror_repair_failed",
                    datetime.datetime.now(datetime.timezone.utc).isoformat(),
                ),
            )
            conn.commit()
        raise
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.execute(
            """UPDATE synonym_policy_state
               SET mirror_status='in_sync', mirror_error_code=NULL, updated_at=?
               WHERE state_id=1""",
            (datetime.datetime.now(datetime.timezone.utc).isoformat(),),
        )
        conn.commit()
    return resolve_active_synonym_bundle(database_path=path)

def _activate_synonym_policy_bundle_in_transaction(
    conn: sqlite3.Connection,
    synonym_type: str,
    *,
    editor_text: str,
    normalized_policy: dict[str, str],
    expected_draft_revision: int,
    expected_active_bundle_revision_id: str | None,
) -> dict[str, Any]:
    draft = conn.execute(
        "SELECT revision FROM synonym_policy_drafts WHERE synonym_type = ?",
        (synonym_type,),
    ).fetchone()
    draft_revision = int(draft["revision"]) if draft else 0
    state = conn.execute("SELECT * FROM synonym_policy_state WHERE state_id = 1").fetchone()
    active_bundle_id = str(state["active_bundle_revision_id"]) if state and state["active_bundle_revision_id"] else None
    if draft_revision != int(expected_draft_revision) or active_bundle_id != expected_active_bundle_revision_id:
        raise SynonymPolicyRevisionConflict("Synonym policy changed since last read")
    active_bundle = conn.execute(
        "SELECT * FROM synonym_policy_bundle_revisions WHERE bundle_revision_id = ?",
        (active_bundle_id,),
    ).fetchone() if active_bundle_id else None
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    type_ids: dict[str, str] = {}
    bundle_maps = {"skills": {}, "domain": {}, "role_family": {}}
    if active_bundle:
        bundle_maps = json.loads(active_bundle["normalized_bundle_json"])
        type_ids = {
            "skills": str(active_bundle["skills_type_revision_id"]),
            "domain": str(active_bundle["domain_type_revision_id"]),
            "role_family": str(active_bundle["role_family_type_revision_id"]),
        }
    for current_type in ("skills", "domain", "role_family"):
        if current_type in type_ids:
            continue
        empty_checksum = _policy_checksum({})
        empty_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"synonym-policy:{current_type}:1:{empty_checksum}"))
        conn.execute(
            "INSERT OR IGNORE INTO synonym_policy_type_revisions VALUES (?, ?, 1, '', '{}', ?, ?)",
            (empty_id, current_type, empty_checksum, now),
        )
        type_ids[current_type] = empty_id
    normalized = dict(sorted(normalized_policy.items()))
    checksum = _policy_checksum(normalized)
    existing_type = conn.execute(
        "SELECT type_revision_id, revision FROM synonym_policy_type_revisions WHERE synonym_type = ? AND checksum = ?",
        (synonym_type, checksum),
    ).fetchone()
    if existing_type:
        type_revision_id = str(existing_type["type_revision_id"])
    else:
        next_type_revision = int(conn.execute(
            "SELECT COALESCE(MAX(revision), 0) + 1 FROM synonym_policy_type_revisions WHERE synonym_type = ?",
            (synonym_type,),
        ).fetchone()[0])
        type_revision_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO synonym_policy_type_revisions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (type_revision_id, synonym_type, next_type_revision, editor_text, json.dumps(normalized), checksum, now),
        )
    type_ids[synonym_type] = type_revision_id
    bundle_maps[synonym_type] = normalized
    bundle_checksum = _policy_checksum(bundle_maps)
    existing_bundle = conn.execute(
        "SELECT bundle_revision_id, revision FROM synonym_policy_bundle_revisions WHERE bundle_checksum = ?",
        (bundle_checksum,),
    ).fetchone()
    if existing_bundle:
        bundle_revision_id = str(existing_bundle["bundle_revision_id"])
        bundle_revision = int(existing_bundle["revision"])
    else:
        bundle_revision = int(conn.execute(
            "SELECT COALESCE(MAX(revision), 0) + 1 FROM synonym_policy_bundle_revisions"
        ).fetchone()[0])
        bundle_revision_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO synonym_policy_bundle_revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                bundle_revision_id,
                bundle_revision,
                type_ids["skills"],
                type_ids["domain"],
                type_ids["role_family"],
                bundle_checksum,
                json.dumps(bundle_maps),
                now,
            ),
        )
    conn.execute(
        """INSERT INTO synonym_policy_drafts VALUES (?, ?, ?, '[]', 'valid', ?, ?, ?)
           ON CONFLICT(synonym_type) DO UPDATE SET
             editor_text=excluded.editor_text,
             normalized_policy_json=excluded.normalized_policy_json,
             issues_json='[]', validation_status='valid',
             base_type_revision_id=excluded.base_type_revision_id,
             revision=excluded.revision, updated_at=excluded.updated_at""",
        (synonym_type, editor_text, json.dumps(normalized), type_revision_id, draft_revision + 1, now),
    )
    state_revision = int(state["revision"]) + 1 if state else 1
    conn.execute(
        """INSERT INTO synonym_policy_state VALUES (1, ?, 'repair_required', NULL, ?, ?)
           ON CONFLICT(state_id) DO UPDATE SET
             active_bundle_revision_id=excluded.active_bundle_revision_id,
             mirror_status='repair_required', mirror_error_code=NULL,
             revision=excluded.revision, updated_at=excluded.updated_at""",
        (bundle_revision_id, state_revision, now),
    )
    for alias, canonical in normalized.items():
        conn.execute(
            """UPDATE synonym_suggestions
               SET policy_effect='active', updated_at=?, revision=revision + 1
               WHERE synonym_type=? AND normalized_alias=? AND normalized_canonical=?
                 AND review_status='approved' AND policy_effect='blocked'""",
            (now, synonym_type, alias, canonical),
        )
    return {
        "active_bundle_revision_id": bundle_revision_id,
        "active_bundle_revision": bundle_revision,
        "bundle_checksum": bundle_checksum,
        "normalized_bundle": bundle_maps,
    }

def activate_synonym_policy_bundle(
    synonym_type: str,
    *,
    editor_text: str,
    normalized_policy: dict[str, str],
    expected_draft_revision: int,
    expected_active_bundle_revision_id: str | None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    if synonym_type not in {"skills", "domain", "role_family"}:
        raise ValueError(f"unsupported synonym type: {synonym_type}")
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = _activate_synonym_policy_bundle_in_transaction(
                conn,
                synonym_type,
                editor_text=editor_text,
                normalized_policy=normalized_policy,
                expected_draft_revision=expected_draft_revision,
                expected_active_bundle_revision_id=expected_active_bundle_revision_id,
            )
        except Exception:
            conn.rollback()
            raise
        conn.commit()
    result["policy"] = get_synonym_policy(synonym_type, database_path=path)
    return result

def activate_synonym_policy_bundle_set(
    policies: dict[str, dict[str, str]],
    *,
    expected_active_bundle_revision_id: str | None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    normalized = {
        synonym_type: compile_global_synonym_map(synonym_type, policies.get(synonym_type) or {})
        for synonym_type in ("skills", "domain", "role_family")
    }
    path = database_path or Path(_local_sqlite_path())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        state = conn.execute("SELECT * FROM synonym_policy_state WHERE state_id = 1").fetchone()
        active_id = str(state["active_bundle_revision_id"]) if state and state["active_bundle_revision_id"] else None
        if active_id != expected_active_bundle_revision_id:
            conn.rollback()
            raise SynonymPolicyRevisionConflict("Synonym policy changed since backup was inspected")
        type_ids: dict[str, str] = {}
        for synonym_type, mapping in normalized.items():
            checksum = _policy_checksum(mapping)
            existing = conn.execute(
                "SELECT type_revision_id FROM synonym_policy_type_revisions WHERE synonym_type = ? AND checksum = ?",
                (synonym_type, checksum),
            ).fetchone()
            if existing:
                type_revision_id = str(existing[0])
            else:
                revision = int(conn.execute(
                    "SELECT COALESCE(MAX(revision), 0) + 1 FROM synonym_policy_type_revisions WHERE synonym_type = ?",
                    (synonym_type,),
                ).fetchone()[0])
                type_revision_id = str(uuid.uuid4())
                conn.execute(
                    "INSERT INTO synonym_policy_type_revisions VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (type_revision_id, synonym_type, revision, _policy_editor_text(mapping), json.dumps(mapping), checksum, now),
                )
            type_ids[synonym_type] = type_revision_id
            draft = conn.execute(
                "SELECT revision FROM synonym_policy_drafts WHERE synonym_type = ?",
                (synonym_type,),
            ).fetchone()
            next_draft_revision = int(draft[0]) + 1 if draft else 1
            conn.execute(
                """INSERT INTO synonym_policy_drafts VALUES (?, ?, ?, '[]', 'valid', ?, ?, ?)
                   ON CONFLICT(synonym_type) DO UPDATE SET
                     editor_text=excluded.editor_text,
                     normalized_policy_json=excluded.normalized_policy_json,
                     issues_json='[]', validation_status='valid',
                     base_type_revision_id=excluded.base_type_revision_id,
                     revision=excluded.revision, updated_at=excluded.updated_at""",
                (synonym_type, _policy_editor_text(mapping), json.dumps(mapping), type_revision_id, next_draft_revision, now),
            )
        bundle_checksum = _policy_checksum(normalized)
        existing_bundle = conn.execute(
            "SELECT bundle_revision_id, revision FROM synonym_policy_bundle_revisions WHERE bundle_checksum = ?",
            (bundle_checksum,),
        ).fetchone()
        if existing_bundle:
            bundle_revision_id, bundle_revision = str(existing_bundle[0]), int(existing_bundle[1])
        else:
            bundle_revision = int(conn.execute(
                "SELECT COALESCE(MAX(revision), 0) + 1 FROM synonym_policy_bundle_revisions"
            ).fetchone()[0])
            bundle_revision_id = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO synonym_policy_bundle_revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (bundle_revision_id, bundle_revision, type_ids["skills"], type_ids["domain"], type_ids["role_family"], bundle_checksum, json.dumps(normalized), now),
            )
        state_revision = int(state["revision"]) + 1 if state else 1
        conn.execute(
            """INSERT INTO synonym_policy_state VALUES (1, ?, 'repair_required', NULL, ?, ?)
               ON CONFLICT(state_id) DO UPDATE SET
                 active_bundle_revision_id=excluded.active_bundle_revision_id,
                 mirror_status='repair_required', mirror_error_code=NULL,
                 revision=excluded.revision, updated_at=excluded.updated_at""",
            (bundle_revision_id, state_revision, now),
        )
        conn.commit()
    return resolve_active_synonym_bundle(database_path=path)

def _normalized_synonym_pair(synonym_type: str, alias: str, canonical: str) -> tuple[str, str]:
    compiled = compile_global_synonym_map(synonym_type, {alias: canonical})
    return next(iter(compiled.items()), ("", ""))

def ingest_synonym_suggestions(
    suggestions: list[dict[str, Any]],
    *,
    database_path: Path | None = None,
) -> dict[str, Any]:
    path = database_path or Path(_local_sqlite_path())
    active = resolve_active_synonym_bundle(database_path=path)["normalized_bundle"]
    created_count = 0
    source_count = 0
    suppressed_count = 0
    suggestion_ids: list[str] = []
    actionable_suggestion_ids: list[str] = []
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        for item in suggestions:
            synonym_type = str(item.get("synonym_type") or "").strip()
            if synonym_type not in {"skills", "domain", "role_family"}:
                raise ValueError("unsupported_synonym_type")
            alias = str(item.get("alias") or "").strip()
            canonical = str(item.get("canonical") or "").strip()
            normalized_alias, normalized_canonical = _normalized_synonym_pair(
                synonym_type, alias, canonical
            )
            if not normalized_alias or not normalized_canonical:
                raise ValueError("invalid_synonym_suggestion")
            if (active.get(synonym_type) or {}).get(normalized_alias) == normalized_canonical:
                suppressed_count += 1
                continue
            raw_confidence = item.get("confidence")
            confidence = (
                float(raw_confidence)
                if isinstance(raw_confidence, (int, float))
                and not isinstance(raw_confidence, bool)
                and 0 <= float(raw_confidence) <= 1
                else None
            )
            candidate_canonicals = list(dict.fromkeys(
                str(value).strip()
                for value in item.get("candidate_canonicals") or []
                if str(value).strip()
            ))
            evidence_note = str(item.get("evidence_note") or "").strip() or None
            concept_key = _policy_checksum(
                [synonym_type, normalized_alias, normalized_canonical]
            )
            existing = conn.execute(
                "SELECT suggestion_id, review_status FROM synonym_suggestions WHERE concept_key = ?",
                (concept_key,),
            ).fetchone()
            if existing:
                suggestion_id = str(existing[0])
                review_status = str(existing[1])
                conn.execute(
                    """UPDATE synonym_suggestions
                       SET updated_at = ?, revision = revision + 1,
                           confidence = COALESCE(?, confidence),
                           evidence_note = COALESCE(?, evidence_note),
                           candidate_canonicals_json = CASE WHEN ? IS NULL THEN candidate_canonicals_json ELSE ? END
                       WHERE suggestion_id = ?""",
                    (
                        now,
                        confidence,
                        evidence_note,
                        json.dumps(candidate_canonicals) if candidate_canonicals else None,
                        json.dumps(candidate_canonicals) if candidate_canonicals else None,
                        suggestion_id,
                    ),
                )
            else:
                suggestion_id = str(uuid.uuid4())
                review_status = "pending"
                conn.execute(
                    """INSERT INTO synonym_suggestions (
                        suggestion_id, synonym_type, alias, canonical, normalized_alias,
                        normalized_canonical, concept_key, confidence, evidence_note,
                        candidate_canonicals_json, review_status, policy_effect,
                        decided_at, decided_by, created_at, updated_at, revision
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'absent', NULL, NULL, ?, ?, 1)""",
                    (
                        suggestion_id, synonym_type, alias, canonical, normalized_alias,
                        normalized_canonical, concept_key, confidence, evidence_note,
                        json.dumps(candidate_canonicals), now, now,
                    ),
                )
                created_count += 1
            suggestion_ids.append(suggestion_id)
            if review_status in {"pending", "declined"}:
                actionable_suggestion_ids.append(suggestion_id)
            run_id = str(item.get("run_id") or "").strip()
            if run_id:
                evidence_json = json.dumps(item.get("evidence") or {}, ensure_ascii=False)
                conn.execute(
                    """INSERT INTO synonym_suggestion_sources (
                        suggestion_id, run_id, evidence_json, occurrence_count, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, 1, ?, ?)
                    ON CONFLICT(suggestion_id, run_id) DO UPDATE SET
                        evidence_json=excluded.evidence_json,
                        occurrence_count=synonym_suggestion_sources.occurrence_count + 1,
                        last_seen_at=excluded.last_seen_at""",
                    (suggestion_id, run_id, evidence_json, now, now),
                )
                source_count += 1
        conn.commit()
    return {
        "created_count": created_count,
        "source_count": source_count,
        "suppressed_count": suppressed_count,
        "suggestion_ids": list(dict.fromkeys(suggestion_ids)),
        "actionable_suggestion_ids": list(dict.fromkeys(actionable_suggestion_ids)),
    }

def query_synonym_suggestions(
    *,
    synonym_type: str | None = None,
    review_status: str | None = None,
    search: str = "",
    page: int = 1,
    page_size: int = 20,
    sort: str = "updated_desc",
    database_path: Path | None = None,
) -> dict[str, Any]:
    if page_size not in {10, 20, 50, 100, 500}:
        raise ValueError("page_size must be 10, 20, 50, 100, or 500")
    if sort != "updated_desc":
        raise ValueError("synonym_sort_invalid")
    clauses: list[str] = []
    params: list[Any] = []
    if synonym_type:
        clauses.append("s.synonym_type = ?")
        params.append(synonym_type)
    if review_status:
        clauses.append("s.review_status = ?")
        params.append("pending" if review_status == "deferred" else review_status)
    if search.strip():
        clauses.append("(s.alias LIKE ? COLLATE NOCASE OR s.canonical LIKE ? COLLATE NOCASE)")
        params.extend([f"%{search.strip()}%", f"%{search.strip()}%"])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    path = database_path or Path(_local_sqlite_path())
    with _provider_store_connection(path, write=False) as conn:
        conn.row_factory = sqlite3.Row
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM synonym_suggestions s {where}", params
        ).fetchone()[0])
        rows = conn.execute(
            f"""SELECT s.*, COUNT(src.run_id) AS source_count
                FROM synonym_suggestions s
                LEFT JOIN synonym_suggestion_sources src ON src.suggestion_id = s.suggestion_id
                {where}
                GROUP BY s.suggestion_id
                ORDER BY s.updated_at DESC, s.suggestion_id
                LIMIT ? OFFSET ?""",
            (*params, page_size, (max(1, page) - 1) * page_size),
        ).fetchall()
        count_rows = conn.execute(
            """SELECT synonym_type, review_status, COUNT(*) AS count
               FROM synonym_suggestions
               GROUP BY synonym_type, review_status"""
        ).fetchall()
    counts = {
        synonym_type: {"pending": 0, "approved": 0, "declined": 0, "total": 0}
        for synonym_type in ("skills", "domain", "role_family")
    }
    for count_row in count_rows:
        synonym_type = str(count_row["synonym_type"])
        status = str(count_row["review_status"])
        if synonym_type in counts and status in counts[synonym_type]:
            value = int(count_row["count"])
            counts[synonym_type][status] = value
            counts[synonym_type]["total"] += value
    items = [dict(row) for row in rows]
    for item in items:
        item["candidate_canonicals"] = json.loads(item.pop("candidate_canonicals_json") or "[]")
    return {
        "items": items,
        "total": total,
        "page": max(1, page),
        "page_size": page_size,
        "counts": counts,
    }

def get_synonym_suggestion(
    suggestion_id: str,
    *,
    evidence_page: int = 1,
    evidence_page_size: int = 20,
    database_path: Path | None = None,
) -> dict[str, Any] | None:
    if evidence_page_size not in {10, 20, 50}:
        raise ValueError("page_size must be 10, 20, or 50")
    evidence_page = max(1, evidence_page)
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        row = conn.execute(
            """SELECT s.*, COUNT(src.run_id) AS source_count
               FROM synonym_suggestions s
               LEFT JOIN synonym_suggestion_sources src ON src.suggestion_id = s.suggestion_id
               WHERE s.suggestion_id = ? GROUP BY s.suggestion_id""",
            (suggestion_id,),
        ).fetchone()
        if row is None:
            return None
        source_total = int(conn.execute(
            "SELECT COUNT(*) FROM synonym_suggestion_sources WHERE suggestion_id = ?",
            (suggestion_id,),
        ).fetchone()[0])
        sources = conn.execute(
            """SELECT src.run_id, src.evidence_json, src.occurrence_count,
                      src.first_seen_at, src.last_seen_at, run.run_name,
                      run.backend_status AS run_status, run.created_at AS run_created_at
               FROM synonym_suggestion_sources src
               LEFT JOIN pipeline_runs run ON run.run_id = src.run_id
               WHERE src.suggestion_id = ?
               ORDER BY src.last_seen_at DESC, src.run_id
               LIMIT ? OFFSET ?""",
            (
                suggestion_id,
                evidence_page_size,
                (evidence_page - 1) * evidence_page_size,
            ),
        ).fetchall()
    resource = dict(row)
    resource["candidate_canonicals"] = json.loads(
        resource.pop("candidate_canonicals_json") or "[]"
    )
    resource["sources"] = []
    for source in sources:
        source_resource = dict(source)
        source_resource["evidence"] = json.loads(source_resource.pop("evidence_json"))
        resource["sources"].append(source_resource)
    resource["source_page"] = {
        "page": evidence_page,
        "page_size": evidence_page_size,
        "total_items": source_total,
        "total_pages": (source_total + evidence_page_size - 1) // evidence_page_size,
    }
    return resource

def _record_synonym_processing_run(
    conn: sqlite3.Connection,
    *,
    action: str,
    total: int,
    approved: int = 0,
    declined: int = 0,
    pending: int = 0,
    added: int = 0,
    issues: int = 0,
    source_operation: str | None = None,
    summary_extra: dict[str, Any] | None = None,
) -> str:
    processing_run_id = str(uuid.uuid4())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    summary = {
        "action": action, "total_processed": total, "approved": approved,
        "declined": declined, "pending": pending, "successfully_added": added,
    }
    if summary_extra:
        summary.update(summary_extra)
    conn.execute(
        "INSERT INTO synonym_processing_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (processing_run_id, now, total, approved, declined, pending, added,
         source_operation or action, issues, json.dumps(summary)),
    )
    conn.execute(
        """DELETE FROM synonym_processing_runs WHERE processing_run_id IN (
               SELECT processing_run_id FROM synonym_processing_runs
               ORDER BY processed_at DESC, processing_run_id DESC LIMIT -1 OFFSET 1000
           )"""
    )
    return processing_run_id


def _synonym_cycle_nodes(mapping: dict[str, str]) -> set[str]:
    cycle_nodes: set[str] = set()
    for start in mapping:
        path: list[str] = []
        positions: dict[str, int] = {}
        current: str | None = start
        while current in mapping and current not in positions:
            positions[current] = len(path)
            path.append(current)
            current = mapping[current]
        if current in positions:
            cycle_nodes.update(path[positions[current]:])
    return cycle_nodes


def preflight_synonym_suggestion_automation(
    suggestion_ids: list[str], *, database_path: Path | None = None
) -> dict[str, Any]:
    ids = list(dict.fromkeys(str(value).strip() for value in suggestion_ids if str(value).strip()))
    if not ids:
        return {"safe_ids": [], "skipped": [], "mapping_set": []}
    path = database_path or Path(_local_sqlite_path())
    placeholders = ",".join("?" for _ in ids)
    with _provider_store_connection(path, write=False) as conn:
        rows = conn.execute(
            f"SELECT suggestion_id, synonym_type, normalized_alias, normalized_canonical, review_status "
            f"FROM synonym_suggestions WHERE suggestion_id IN ({placeholders})",
            ids,
        ).fetchall()
        if len(rows) != len(ids):
            raise ValueError("synonym_suggestion_not_found")
        types = {str(row["synonym_type"]) for row in rows}
        if len(types) != 1:
            raise ValueError("mixed_synonym_types")
        synonym_type = next(iter(types))
        active = resolve_active_synonym_bundle(database_path=path)["normalized_bundle"]
        before = dict(active.get(synonym_type) or {})

    by_alias: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        by_alias.setdefault(str(row["normalized_alias"]), []).append(row)
    conflicting_ids: set[str] = set()
    requested: dict[str, str] = {}
    for alias, alias_rows in by_alias.items():
        canonicals = {str(row["normalized_canonical"]) for row in alias_rows}
        if len(canonicals) > 1:
            conflicting_ids.update(str(row["suggestion_id"]) for row in alias_rows)
            continue
        canonical = next(iter(canonicals))
        if alias in before and before[alias] != canonical:
            conflicting_ids.update(str(row["suggestion_id"]) for row in alias_rows)
            continue
        requested[alias] = canonical

    merged = dict(before)
    merged.update(requested)
    cycle_nodes = _synonym_cycle_nodes(merged)
    cycle_ids = {
        str(row["suggestion_id"])
        for row in rows
        if str(row["normalized_alias"]) in cycle_nodes
    }
    skipped_ids = conflicting_ids | cycle_ids
    skipped = [
        {
            "suggestion_id": str(row["suggestion_id"]),
            "reason": "synonym_cycle" if str(row["suggestion_id"]) in cycle_ids else "alias_conflict",
        }
        for row in rows
        if str(row["suggestion_id"]) in skipped_ids
    ]
    safe_ids = [
        str(row["suggestion_id"])
        for row in rows
        if str(row["suggestion_id"]) not in skipped_ids
        and str(row["review_status"]) in {"pending", "declined"}
    ]
    safe_mapping = dict(before)
    for row in rows:
        if str(row["suggestion_id"]) in safe_ids:
            safe_mapping[str(row["normalized_alias"])] = str(row["normalized_canonical"])
    try:
        compile_global_synonym_map(synonym_type, safe_mapping)
    except ValueError as exc:
        reason = "synonym_cycle" if "cycle" in str(exc).lower() else "alias_conflict"
        skipped = [
            {"suggestion_id": str(row["suggestion_id"]), "reason": reason}
            for row in rows
            if str(row["suggestion_id"]) in safe_ids
        ] + skipped
        safe_ids = []
    return {
        "safe_ids": safe_ids,
        "skipped": skipped,
        "mapping_set": [
            {
                "suggestion_id": str(row["suggestion_id"]),
                "synonym_type": synonym_type,
                "alias": str(row["normalized_alias"]),
                "canonical": str(row["normalized_canonical"]),
            }
            for row in rows
        ],
    }


def record_synonym_automation_checkpoint(
    operation_id: str, checkpoint: dict[str, Any], *, database_path: Path | None = None
) -> str:
    outcomes = dict(checkpoint.get("outcomes") or {})
    summary = {
        "automation_checkpoint": checkpoint,
        "processed_ids": list(checkpoint.get("completed_ids") or [])
        + list(checkpoint.get("skipped_ids") or [])
        + list(checkpoint.get("failed_ids") or []),
        "approved_ids": list(outcomes.get("approved") or []),
        "active_ids": list(outcomes.get("active") or []),
        "blocked_ids": list(outcomes.get("blocked") or []),
        "skipped_ids": list(checkpoint.get("skipped_ids") or []),
        "failed_ids": list(checkpoint.get("failed_ids") or []),
        "remaining_ids": list(checkpoint.get("remaining_ids") or []),
    }
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        processing_run_id = _record_synonym_processing_run(
            conn,
            action="automation_checkpoint",
            total=len(summary["processed_ids"]),
            approved=len(summary["approved_ids"]),
            pending=len(summary["remaining_ids"]),
            added=len(summary["active_ids"]),
            issues=len(summary["failed_ids"]),
            source_operation=operation_id,
            summary_extra=summary,
        )
        conn.commit()
    return processing_run_id


def get_synonym_automation_checkpoint(
    operation_id: str, *, database_path: Path | None = None
) -> dict[str, Any] | None:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        row = conn.execute(
            "SELECT summary_json FROM synonym_processing_runs WHERE source_operation = ? "
            "ORDER BY processed_at DESC, processing_run_id DESC LIMIT 1",
            (operation_id,),
        ).fetchone()
    if row is None:
        return None
    try:
        summary = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    checkpoint = summary.get("automation_checkpoint")
    return checkpoint if isinstance(checkpoint, dict) else None

def apply_synonym_suggestion_action(
    suggestion_ids: list[str],
    *,
    action: str,
    acted_by: str,
    expected_draft_revision: int | None = None,
    expected_active_bundle_revision_id: str | None = None,
    automation: bool = False,
    source_operation: str | None = None,
    automation_checkpoint: dict[str, Any] | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    ids = list(dict.fromkeys(str(value).strip() for value in suggestion_ids if str(value).strip()))
    if not ids:
        raise ValueError("selection_required")
    if len(ids) > 1000:
        raise ValueError("selection_too_large")
    if action not in {"approve", "decline", "clear"}:
        raise ValueError("invalid_synonym_action")
    path = database_path or Path(_local_sqlite_path())
    placeholders = ",".join("?" for _ in ids)
    with _provider_store_connection(path, write=True) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                f"SELECT * FROM synonym_suggestions WHERE suggestion_id IN ({placeholders})",
                ids,
            ).fetchall()
            if len(rows) != len(ids):
                raise ValueError("synonym_suggestion_not_found")
            types = {str(row["synonym_type"]) for row in rows}
            if len(types) != 1:
                raise ValueError("mixed_synonym_types")
            synonym_type = next(iter(types))
            statuses = {str(row["review_status"]) for row in rows}
            if action == "decline" and statuses != {"pending"}:
                raise ValueError("invalid_synonym_transition")
            if action == "approve" and not statuses.issubset({"pending", "declined"}):
                raise ValueError("invalid_synonym_transition")

            added = 0
            policy_effect = "absent"
            issue_count = 0
            automation_skipped_ids: list[str] = []
            if action == "approve":
                policy = _synonym_policy_resource(conn, synonym_type)
                if expected_draft_revision is not None and (
                    int(policy["draft_revision"]) != int(expected_draft_revision)
                    or policy["active_bundle_revision_id"] != expected_active_bundle_revision_id
                ):
                    raise ValueError("revision_conflict")
                state = conn.execute(
                    "SELECT active_bundle_revision_id FROM synonym_policy_state WHERE state_id = 1"
                ).fetchone()
                active_bundle_id = str(state[0]) if state and state[0] else None
                active_row = conn.execute(
                    "SELECT normalized_bundle_json FROM synonym_policy_bundle_revisions WHERE bundle_revision_id = ?",
                    (active_bundle_id,),
                ).fetchone() if active_bundle_id else None
                active_bundle = json.loads(active_row[0]) if active_row else {
                    "skills": {}, "domain": {}, "role_family": {}
                }
                before = dict(active_bundle.get(synonym_type) or {})
                merged = dict(before)
                requested: dict[str, str] = {}
                requested_canonicals: dict[str, set[str]] = {}
                conflicting_aliases: set[str] = set()
                conflict = False
                for row in rows:
                    alias = str(row["normalized_alias"])
                    canonical = str(row["normalized_canonical"])
                    requested_canonicals.setdefault(alias, set()).add(canonical)
                    if alias in requested and requested[alias] != canonical:
                        conflict = True
                        conflicting_aliases.add(alias)
                    if alias in before and before[alias] != canonical:
                        conflict = True
                        conflicting_aliases.add(alias)
                        requested_canonicals[alias].add(before[alias])
                    requested[alias] = canonical
                    merged[alias] = canonical
                editor_text = _policy_editor_text(merged)
                try:
                    if conflict:
                        raise ValueError("synonym alias conflict")
                    compiled = compile_global_synonym_map(synonym_type, merged)
                    _activate_synonym_policy_bundle_in_transaction(
                        conn,
                        synonym_type,
                        editor_text=editor_text,
                        normalized_policy=compiled,
                        expected_draft_revision=int(policy["draft_revision"]),
                        expected_active_bundle_revision_id=policy["active_bundle_revision_id"],
                    )
                    policy_effect = "active"
                    added = sum(
                        1 for alias, canonical in requested.items()
                        if before.get(alias) != canonical
                    )
                except ValueError as exc:
                    if automation:
                        policy_effect = "absent"
                        issue_count = 1
                        automation_skipped_ids = list(ids)
                        if automation_checkpoint is not None:
                            automation_checkpoint = {
                                **automation_checkpoint,
                                "skipped_ids": list(dict.fromkeys(
                                    [*(automation_checkpoint.get("skipped_ids") or []), *ids]
                                )),
                            }
                    else:
                        issue_count = 1
                        policy_effect = "blocked"
                        issue = _build_synonym_policy_blocked_issue(
                            error=exc,
                            merged=merged,
                            conflicting_aliases=conflicting_aliases,
                            requested=requested,
                            requested_canonicals=requested_canonicals,
                        )
                        conn.execute(
                            """INSERT INTO synonym_policy_drafts (
                                   synonym_type, editor_text, normalized_policy_json, issues_json,
                                   validation_status, base_type_revision_id, revision, updated_at
                               ) VALUES (?, ?, NULL, ?, 'invalid', ?, ?, ?)
                               ON CONFLICT(synonym_type) DO UPDATE SET
                                 editor_text=excluded.editor_text,
                                 normalized_policy_json=NULL,
                                 issues_json=excluded.issues_json,
                                 validation_status='invalid',
                                 base_type_revision_id=excluded.base_type_revision_id,
                                 revision=excluded.revision,
                                 updated_at=excluded.updated_at""",
                            (
                                synonym_type,
                                editor_text,
                                json.dumps([issue]),
                                policy["active_type_revision_id"],
                                int(policy["draft_revision"]) + 1,
                                datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            ),
                        )
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            if action == "clear":
                conn.execute(
                    f"DELETE FROM synonym_suggestions WHERE suggestion_id IN ({placeholders})",
                    ids,
                )
            else:
                update_ids = [item for item in ids if item not in automation_skipped_ids]
                if not update_ids:
                    update_ids = []
                if not update_ids:
                    processing_run_id = _record_synonym_processing_run(
                        conn, action=action, total=len(ids), pending=len(ids), issues=issue_count,
                        source_operation=source_operation,
                        summary_extra={"automation_checkpoint": automation_checkpoint}
                        if automation_checkpoint else None,
                    )
                    conn.commit()
                    return {
                        "processing_run_id": processing_run_id,
                        "processed_count": len(ids),
                        "approved_count": 0,
                        "declined_count": 0,
                        "successfully_added_count": 0,
                        "issue_count": issue_count,
                        "skipped_count": len(automation_skipped_ids),
                    }
                conn.execute(
                    f"""UPDATE synonym_suggestions SET review_status = ?, policy_effect = ?,
                        decided_at = ?, decided_by = ?, updated_at = ?, revision = revision + 1
                        WHERE suggestion_id IN ({placeholders})""",
                    (
                        "approved" if action == "approve" else "declined",
                        policy_effect if action == "approve" else "absent",
                        now,
                        acted_by,
                        now,
                        *update_ids,
                    ),
                )
            processing_run_id = _record_synonym_processing_run(
                conn, action=action, total=len(ids),
                approved=len(ids) - len(automation_skipped_ids) if action == "approve" else 0,
                declined=len(ids) if action == "decline" else 0,
                pending=len(automation_checkpoint.get("remaining_ids") or []) if automation_checkpoint else 0,
                added=added, issues=issue_count,
                source_operation=source_operation,
                summary_extra={"automation_checkpoint": automation_checkpoint}
                if automation_checkpoint else None,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {
        "processing_run_id": processing_run_id,
        "processed_count": len(ids),
        "approved_count": len(ids) - len(automation_skipped_ids) if action == "approve" else 0,
        "declined_count": len(ids) if action == "decline" else 0,
        "successfully_added_count": added,
        "issue_count": issue_count,
        "skipped_count": len(automation_skipped_ids),
    }


def approve_all_synonym_suggestions(
    *,
    synonym_type: str | None = None,
    search: str = "",
    expected_revisions: dict[str, dict[str, Any]] | None = None,
    acted_by: str,
    database_path: Path | None = None,
) -> dict[str, Any]:
    if synonym_type is not None and synonym_type not in {"skills", "domain", "role_family"}:
        raise ValueError("unsupported synonym type")
    expected_revisions = expected_revisions or {}
    clauses = ["review_status = 'pending'"]
    params: list[Any] = []
    if synonym_type:
        clauses.append("synonym_type = ?")
        params.append(synonym_type)
    if search.strip():
        clauses.append("(alias LIKE ? COLLATE NOCASE OR canonical LIKE ? COLLATE NOCASE)")
        params.extend([f"%{search.strip()}%", f"%{search.strip()}%"])
    where = " AND ".join(clauses)
    path = database_path or Path(_local_sqlite_path())
    with _provider_store_connection(path, write=True) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                f"SELECT * FROM synonym_suggestions WHERE {where} ORDER BY updated_at, suggestion_id",
                params,
            ).fetchall()
            grouped: dict[str, list[sqlite3.Row]] = {}
            for row in rows:
                grouped.setdefault(str(row["synonym_type"]), []).append(row)

            for current_type in grouped:
                expected = expected_revisions.get(current_type)
                policy = _synonym_policy_resource(conn, current_type)
                if not isinstance(expected, dict) or (
                    int(policy["draft_revision"]) != int(expected.get("expected_draft_revision", -1))
                    or policy["active_bundle_revision_id"] != expected.get("expected_active_bundle_revision_id")
                ):
                    raise ValueError("revision_conflict")

            safe_by_type: dict[str, tuple[list[str], int, dict[str, str]]] = {}
            blocked_by_type: dict[str, tuple[list[str], dict[str, Any], dict[str, str]]] = {}
            for current_type, type_rows in grouped.items():
                policy = _synonym_policy_resource(conn, current_type)
                active_id = policy["active_bundle_revision_id"]
                active_row = conn.execute(
                    "SELECT normalized_bundle_json FROM synonym_policy_bundle_revisions WHERE bundle_revision_id = ?",
                    (active_id,),
                ).fetchone() if active_id else None
                active_bundle = json.loads(active_row[0]) if active_row else {
                    "skills": {}, "domain": {}, "role_family": {}
                }
                before = dict(active_bundle.get(current_type) or {})
                merged = dict(before)
                requested: dict[str, str] = {}
                conflicting_aliases: set[str] = set()
                requested_canonicals: dict[str, set[str]] = {}
                for row in type_rows:
                    alias = str(row["normalized_alias"])
                    canonical = str(row["normalized_canonical"])
                    requested_canonicals.setdefault(alias, set()).add(canonical)
                    if alias in requested and requested[alias] != canonical:
                        conflicting_aliases.add(alias)
                    if alias in before and before[alias] != canonical:
                        conflicting_aliases.add(alias)
                    requested[alias] = canonical
                    merged[alias] = canonical
                try:
                    compiled = compile_global_synonym_map(current_type, merged)
                except ValueError as exc:
                    blocked_by_type[current_type] = (
                        [str(row["suggestion_id"]) for row in type_rows],
                        _build_synonym_policy_blocked_issue(
                            error=exc,
                            merged=merged,
                            conflicting_aliases=conflicting_aliases,
                            requested=requested,
                            requested_canonicals=requested_canonicals,
                        ),
                        merged,
                    )
                    continue
                if conflicting_aliases:
                    blocked_by_type[current_type] = (
                        [str(row["suggestion_id"]) for row in type_rows],
                        _build_synonym_policy_blocked_issue(
                            error=ValueError("synonym alias conflict"),
                            merged=merged,
                            conflicting_aliases=conflicting_aliases,
                            requested=requested,
                            requested_canonicals=requested_canonicals,
                        ),
                        merged,
                    )
                    continue
                safe_by_type[current_type] = (
                    [str(row["suggestion_id"]) for row in type_rows],
                    sum(1 for alias, canonical in requested.items() if before.get(alias) != canonical),
                    compiled,
                )

            for current_type, (type_ids, _added, normalized_policy) in safe_by_type.items():
                policy = _synonym_policy_resource(conn, current_type)
                _activate_synonym_policy_bundle_in_transaction(
                    conn,
                    current_type,
                    editor_text=_policy_editor_text(normalized_policy),
                    normalized_policy=normalized_policy,
                    expected_draft_revision=int(policy["draft_revision"]),
                    expected_active_bundle_revision_id=policy["active_bundle_revision_id"],
                )
                placeholders = ",".join("?" for _ in type_ids)
                now = datetime.datetime.now(datetime.timezone.utc).isoformat()
                conn.execute(
                    f"UPDATE synonym_suggestions SET review_status='approved', policy_effect='active', decided_at=?, decided_by=?, updated_at=?, revision=revision + 1 WHERE suggestion_id IN ({placeholders})",
                    (now, acted_by, now, *type_ids),
                )

            blocked_ids: list[str] = []
            for current_type, (type_ids, issue, merged) in blocked_by_type.items():
                blocked_ids.extend(type_ids)
                policy = _synonym_policy_resource(conn, current_type)
                conn.execute(
                    """INSERT INTO synonym_policy_drafts (
                           synonym_type, editor_text, normalized_policy_json, issues_json,
                           validation_status, base_type_revision_id, revision, updated_at
                       ) VALUES (?, ?, NULL, ?, 'invalid', ?, ?, ?)
                       ON CONFLICT(synonym_type) DO UPDATE SET
                         editor_text=excluded.editor_text,
                         normalized_policy_json=NULL,
                         issues_json=excluded.issues_json,
                         validation_status='invalid',
                         base_type_revision_id=excluded.base_type_revision_id,
                         revision=excluded.revision,
                         updated_at=excluded.updated_at""",
                    (
                        current_type,
                        _policy_editor_text(merged),
                        json.dumps([issue]),
                        policy["active_type_revision_id"],
                        int(policy["draft_revision"]) + 1,
                        datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    ),
                )
                placeholders = ",".join("?" for _ in type_ids)
                now = datetime.datetime.now(datetime.timezone.utc).isoformat()
                conn.execute(
                    f"UPDATE synonym_suggestions SET review_status='approved', policy_effect='blocked', decided_at=?, decided_by=?, updated_at=?, revision=revision + 1 WHERE suggestion_id IN ({placeholders})",
                    (now, acted_by, now, *type_ids),
                )

            processing_run_id = _record_synonym_processing_run(
                conn,
                action="approve_all",
                total=len(rows),
                approved=len(rows),
                added=sum(value[1] for value in safe_by_type.values()),
                issues=len(blocked_by_type),
                summary_extra={
                    "selected_count": len(rows),
                    "blocked_count": len(blocked_ids),
                    "blocked_by_type": {
                        current_type: issue for current_type, (_ids, issue, _merged) in blocked_by_type.items()
                    },
                },
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {
        "processing_run_id": processing_run_id,
        "selected_count": len(rows),
        "approved_count": len(rows),
        "blocked_count": len(blocked_ids),
        "successfully_added_count": sum(value[1] for value in safe_by_type.values()),
        "issue_count": len(blocked_by_type),
    }

def query_synonym_processing_runs(
    *, page: int = 1, page_size: int = 20, database_path: Path | None = None
) -> dict[str, Any]:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        total = int(conn.execute("SELECT COUNT(*) FROM synonym_processing_runs").fetchone()[0])
        rows = conn.execute(
            "SELECT * FROM synonym_processing_runs ORDER BY processed_at DESC, processing_run_id DESC LIMIT ? OFFSET ?",
            (page_size, (max(1, page) - 1) * page_size),
        ).fetchall()
    return {"items": [dict(row) for row in rows], "total": total, "page": max(1, page), "page_size": page_size}

def delete_run_synonym_sources(
    run_id: str, *, database_path: Path | None = None
) -> dict[str, int]:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        deleted_sources = conn.execute(
            "DELETE FROM synonym_suggestion_sources WHERE run_id = ?", (run_id,)
        ).rowcount
        deleted_suggestions = conn.execute(
            """DELETE FROM synonym_suggestions
               WHERE review_status IN ('pending', 'declined')
                 AND NOT EXISTS (
                   SELECT 1 FROM synonym_suggestion_sources src
                   WHERE src.suggestion_id = synonym_suggestions.suggestion_id
                 )"""
        ).rowcount
        conn.commit()
    return {"deleted_source_count": deleted_sources, "deleted_suggestion_count": deleted_suggestions}


def list_candidate_profiles(
    *, database_path: Path | None = None, active_only: bool = True
) -> list[dict[str, Any]]:
    path = database_path or Path(_local_sqlite_path())
    where = "WHERE cp.creation_status = 'succeeded' AND cp.lifecycle = 'active'" if active_only else ""
    with _sqlite_connection(path) as conn:
        rows = conn.execute(
            f"""
            SELECT cp.candidate_profile_id, cp.profile_name, '',
                   CASE WHEN cp.creation_status = 'succeeded' AND cp.lifecycle = 'active' THEN 1 ELSE 0 END,
                   cp.is_default, cp.updated_at, cp.revision, cp.sort_order,
                   pr.checksum, cp.seed_manifest_revision
            FROM candidate_profiles AS cp
            LEFT JOIN candidate_profile_revisions AS pr
              ON pr.candidate_profile_id = cp.candidate_profile_id
             AND pr.revision = cp.revision
            {where}
            ORDER BY cp.sort_order, cp.profile_name COLLATE NOCASE, cp.candidate_profile_id
            """
        ).fetchall()
    keys = (
        "candidate_profile_id", "name", "description", "is_active", "is_default",
        "updated_at", "revision", "sort_order", "checksum", "seed_manifest_revision",
    )
    return [
        {**dict(zip(keys, row)), "is_active": bool(row[3]), "is_default": bool(row[4])}
        for row in rows
    ]


def get_candidate_profile(
    candidate_profile_id: str, *, database_path: Path | None = None
) -> dict[str, Any] | None:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        row = conn.execute(
            """
            SELECT cp.candidate_profile_id, cp.profile_name, pr.profile_json,
                   cp.revision, pr.checksum, pr.profile_revision_id,
                   cp.creation_status, cp.lifecycle,
                   CASE WHEN cp.creation_status = 'succeeded' AND cp.lifecycle = 'active' THEN 1 ELSE 0 END
            FROM candidate_profiles AS cp
            JOIN candidate_profile_revisions AS pr
              ON pr.candidate_profile_id = cp.candidate_profile_id
             AND pr.revision = cp.revision
            WHERE cp.candidate_profile_id = ?
            """,
            (candidate_profile_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "candidate_profile_id": row[0],
        "name": row[1],
        "profile": json.loads(row[2]),
        "revision": row[3],
        "checksum": row[4],
        "profile_revision_id": row[5],
        "creation_status": row[6],
        "lifecycle": row[7],
        "is_active": bool(row[8]),
    }


def _candidate_profile_attempt_resource(conn: sqlite3.Connection, attempt_id: str) -> dict[str, Any] | None:
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """SELECT a.*, d.original_filename, d.media_type, d.byte_length, d.checksum, d.source_available,
                  (SELECT created_at FROM candidate_profile_baseline_snapshots
                   WHERE attempt_id=a.attempt_id AND fingerprint=a.approved_baseline_fingerprint) AS baseline_approved_at,
                  (SELECT created_at FROM candidate_profile_derived_snapshots
                   WHERE attempt_id=a.attempt_id AND fingerprint=a.approved_derived_fingerprint) AS derived_approved_at
           FROM candidate_profile_creation_attempts a
           JOIN candidate_profile_source_documents d ON d.source_document_id = a.source_document_id
           WHERE a.attempt_id = ?""",
        (attempt_id,),
    ).fetchone()
    if row is None:
        return None
    failure = json.loads(row["failure_json"]) if row["failure_json"] else None
    status = str(row["creation_status"])
    return {
        "attempt_id": row["attempt_id"],
        "profile_name": row["profile_name"],
        "creation_status": status,
        "revision": int(row["revision"]),
        "source_document": {
            "source_document_id": row["source_document_id"],
            "original_filename": row["original_filename"],
            "media_type": row["media_type"],
            "byte_length": int(row["byte_length"]),
            "checksum": row["checksum"],
            "source_available": bool(row["source_available"]),
        },
        "processing": {
            "stage": row["processing_stage"],
            "claim_id": row["processing_claim_id"],
            "attempt": int(row["processing_attempt"]),
            "lease_expires_at": row["lease_expires_at"],
        },
        "source_purge_after": row["source_purge_after"],
        "fingerprints": {
            "extraction": row["extraction_fingerprint"],
            "baseline_draft": row["baseline_fingerprint"],
            "approved_baseline": row["approved_baseline_fingerprint"],
            "derived_draft": row["derived_fingerprint"],
            "approved_derived": row["approved_derived_fingerprint"],
            "confirmation": row["confirmation_fingerprint"],
        },
        "approval_timestamps": {
            "baseline": row["baseline_approved_at"],
            "derived": row["derived_approved_at"],
        },
        "failure": failure,
        "next_action": row["next_action"],
        "capabilities": {
            "view_source": bool(row["source_available"]),
            "review_baseline": status == "base_review",
            "approve_baseline": status == "base_review",
            "review_derived": status == "derived_review",
            "approve_derived": status == "derived_review",
            "confirm": status == "ready_to_confirm",
            "retry": status == "failed" and bool(failure and failure.get("retryable")),
            "discard": status != "succeeded",
        },
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def create_candidate_profile_creation_attempt(
    *, profile_name: str, original_filename: str, media_type: str, content: bytes,
    idempotency_key: str, database_path: Path | None = None,
) -> dict[str, Any]:
    normalized_name = profile_name.strip()
    if not normalized_name:
        raise ValueError("candidate_profile_name_required")
    try:
        validate_candidate_source_upload(original_filename, media_type, content)
    except CandidateIngestError as exc:
        code = {
            "candidate_profile_unsupported_source": "candidate_profile_file_type_invalid",
            "candidate_profile_media_mismatch": "candidate_profile_file_media_mismatch",
            "candidate_profile_empty_source": "candidate_profile_file_empty",
            "candidate_profile_source_too_large": "candidate_profile_file_too_large",
            "candidate_profile_unsafe_filename": "candidate_profile_file_unsafe",
        }.get(exc.code, exc.code)
        raise ValueError(code) from exc
    path = database_path or Path(_local_sqlite_path())
    checksum = hashlib.sha256(content).hexdigest()
    request_fingerprint = hashlib.sha256(json.dumps([normalized_name, original_filename, media_type, checksum], separators=(",", ":")).encode()).hexdigest()
    now = datetime.datetime.now(datetime.timezone.utc)
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        existing = conn.execute("SELECT request_fingerprint, response_json FROM idempotent_actions WHERE action_scope='candidate_profile_create' AND idempotency_key=?", (idempotency_key,)).fetchone()
        if existing is not None:
            if existing["request_fingerprint"] != request_fingerprint:
                raise ValueError("idempotency_conflict")
            return json.loads(existing["response_json"])
        attempt_id = f"attempt_{uuid.uuid4().hex}"
        document_id = f"doc_{attempt_id.removeprefix('attempt_')}"
        timestamp = now.isoformat()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO candidate_profile_creation_attempts
               (attempt_id, profile_name, creation_status, revision, source_document_id, next_action, source_purge_after, created_at, updated_at)
               VALUES (?, ?, 'uploaded', 1, ?, 'process_baseline', ?, ?, ?)""",
            (attempt_id, normalized_name, document_id, (now + datetime.timedelta(days=30)).isoformat(), timestamp, timestamp),
        )
        conn.execute(
            """INSERT INTO candidate_profile_source_documents
               (source_document_id, attempt_id, original_filename, media_type, byte_length, checksum, source_bytes, source_available, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)""",
            (document_id, attempt_id, original_filename, media_type, len(content), checksum, content, timestamp),
        )
        resource = _candidate_profile_attempt_resource(conn, attempt_id)
        assert resource is not None
        conn.execute(
            """INSERT INTO idempotent_actions
               (action_id, action_scope, idempotency_key, request_fingerprint, status, response_json, created_at, updated_at)
               VALUES (?, 'candidate_profile_create', ?, ?, 'succeeded', ?, ?, ?)""",
            (f"action_{uuid.uuid4().hex}", idempotency_key, request_fingerprint, json.dumps(resource), timestamp, timestamp),
        )
        conn.commit()
        return resource


def get_candidate_profile_creation_attempt(attempt_id: str, *, database_path: Path | None = None) -> dict[str, Any] | None:
    path = database_path or Path(_local_sqlite_path())
    reconcile_candidate_profile_attempts(database_path=path)
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        return _candidate_profile_attempt_resource(conn, attempt_id)


def query_candidate_profile_creation_attempts(*, database_path: Path | None = None, **_kwargs: Any) -> dict[str, Any]:
    path = database_path or Path(_local_sqlite_path())
    reconcile_candidate_profile_attempts(database_path=path)
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        ids = [
            str(row[0])
            for row in conn.execute(
                "SELECT attempt_id FROM candidate_profile_creation_attempts WHERE creation_status != 'succeeded' ORDER BY created_at DESC"
            )
        ]
        items = [_candidate_profile_attempt_resource(conn, attempt_id) for attempt_id in ids]
    return {"items": [item for item in items if item is not None], "total": len(items)}


def discard_candidate_profile_creation_attempt(
    attempt_id: str,
    *,
    expected_revision: int,
    idempotency_key: str,
    database_path: Path | None = None,
) -> dict[str, Any]:
    scope = f"candidate_profile:{attempt_id}:discard"
    request_fingerprint = _candidate_profile_request_fingerprint(
        {"expected_revision": expected_revision}
    )
    path = database_path or Path(_local_sqlite_path())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            replay = _candidate_profile_idempotent_replay(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                conn.rollback()
                return replay
            attempt = conn.execute(
                "SELECT revision, creation_status, profile_id FROM candidate_profile_creation_attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if attempt is None:
                raise ValueError("candidate_profile_attempt_not_found")
            if int(attempt["revision"]) != expected_revision:
                raise ValueError("candidate_profile_revision_conflict")
            if attempt["creation_status"] == "succeeded":
                raise ValueError("candidate_profile_discard_confirmed")
            parent_profile_id = str(attempt["profile_id"] or "")
            if parent_profile_id:
                parent = conn.execute(
                    "SELECT lifecycle, revision FROM candidate_profiles WHERE candidate_profile_id=?",
                    (parent_profile_id,),
                ).fetchone()
                if parent is not None and parent["lifecycle"] == "archived":
                    restore_default = conn.execute(
                        """SELECT 1
                           FROM candidate_profiles
                           WHERE creation_status='succeeded' AND lifecycle='active' AND is_default=1
                           LIMIT 1"""
                    ).fetchone() is None
                    parent_revision = int(parent["revision"])
                    revision = conn.execute(
                        """SELECT profile_json, checksum, schema_revision
                           FROM candidate_profile_revisions
                           WHERE candidate_profile_id=? AND revision=?""",
                        (parent_profile_id, parent_revision),
                    ).fetchone()
                    if revision is None:
                        raise ValueError("candidate_profile_revision_missing")
                    conn.execute(
                        """INSERT INTO candidate_profile_revisions (
                               profile_revision_id, candidate_profile_id, revision,
                               profile_json, checksum, schema_revision, created_at
                           ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (
                            f"profile_revision_{uuid.uuid4().hex}",
                            parent_profile_id,
                            parent_revision + 1,
                            revision["profile_json"],
                            revision["checksum"],
                            revision["schema_revision"],
                            now,
                        ),
                    )
                    conn.execute(
                        """UPDATE candidate_profiles
                           SET lifecycle='active', archived_at=NULL, updated_at=?, revision=?, is_default=?
                           WHERE candidate_profile_id=? AND lifecycle='archived' AND revision=?""",
                        (now, parent_revision + 1, int(restore_default), parent_profile_id, parent_revision),
                    )
                    if conn.execute("SELECT changes()").fetchone()[0] != 1:
                        raise ValueError("revision_conflict")
            conn.execute("DELETE FROM candidate_profile_creation_attempts WHERE attempt_id=?", (attempt_id,))
            response = {"attempt_id": attempt_id, "discarded": True}
            _record_candidate_profile_idempotent_result(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                response=response,
                now=now,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return response


def create_candidate_profile_edit_attempt(
    profile_id: str,
    *,
    idempotency_key: str,
    database_path: Path | None = None,
) -> dict[str, Any]:
    path = database_path or Path(_local_sqlite_path())
    scope = f"candidate_profile:{profile_id}:edit"
    request_fingerprint = _candidate_profile_request_fingerprint({"profile_id": profile_id})
    current = datetime.datetime.now(datetime.timezone.utc)
    now = current.isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            replay = _candidate_profile_idempotent_replay(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                conn.rollback()
                return replay
            row = conn.execute(
                """
                SELECT cp.*, pr.profile_json
                FROM candidate_profiles AS cp
                LEFT JOIN candidate_profile_revisions AS pr
                  ON pr.candidate_profile_id = cp.candidate_profile_id
                 AND pr.revision = cp.revision
                WHERE cp.candidate_profile_id = ?
                """,
                (profile_id,),
            ).fetchone()
            if row is None:
                raise ValueError("profile_not_found")
            if row["lifecycle"] != "active":
                raise ValueError("candidate_profile_archived")
            if row["creation_status"] != "succeeded":
                raise ValueError("candidate_profile_edit_unavailable")

            current_revision = int(row["revision"])
            profile_revision = conn.execute(
                """SELECT profile_json, checksum, schema_revision
                   FROM candidate_profile_revisions
                   WHERE candidate_profile_id=? AND revision=?""",
                (profile_id, current_revision),
            ).fetchone()
            if profile_revision is None:
                raise ValueError("candidate_profile_revision_missing")
            conn.execute(
                """INSERT INTO candidate_profile_revisions (
                       profile_revision_id, candidate_profile_id, revision,
                       profile_json, checksum, schema_revision, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    f"profile_revision_{uuid.uuid4().hex}",
                    profile_id,
                    current_revision + 1,
                    profile_revision["profile_json"],
                    profile_revision["checksum"],
                    profile_revision["schema_revision"],
                    now,
                ),
            )
            conn.execute(
                """UPDATE candidate_profiles
                   SET lifecycle='archived', archived_at=?, updated_at=?, revision=?, is_default=0
                   WHERE candidate_profile_id=? AND lifecycle='active' AND revision=?""",
                (now, now, current_revision + 1, profile_id, current_revision),
            )
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                raise ValueError("revision_conflict")

            from fitcv_cp.candidate_profile_service import (
                _split_canonical,
                _canonical_annotations,
                _fingerprint,
                _BASELINE_COLLECTIONS,
            )

            canonical = json.loads(row["profile_json"]) if row["profile_json"] else {}
            baseline, derived = _split_canonical(canonical)
            if not baseline.get("source_documents"):
                baseline["source_documents"] = [
                    {
                        "id": "doc-upload",
                        "filename": row["original_filename"] or f"profile-{profile_id}.yaml",
                        "media_type": row["media_type"] or "application/yaml",
                        "sha256": "0" * 64,
                        "parser": {"name": "fitcv-profile-edit", "version": "v2"},
                    }
                ]
            for section in _BASELINE_COLLECTIONS:
                for idx, entry in enumerate(baseline.get(section) or []):
                    if not isinstance(entry, dict):
                        continue
                    if not entry.get("id"):
                        entry["id"] = f"{section[:4]}_{idx+1}"
                    if "evidence" in entry:
                        if not isinstance(entry["evidence"], list) or not entry["evidence"]:
                            entry["evidence"] = [
                                {
                                    "id": f"ev_{entry['id']}_1",
                                    "kind": "work_achievement" if section == "experiences" else "certification_proof" if section == "certifications" else "other",
                                    "title": str(entry.get("role") or entry.get("title") or entry.get("name") or "Evidence"),
                                    "start": str(entry.get("start") or ""),
                                    "end": str(entry.get("end") or ""),
                                    "text": str(entry.get("summary") or entry.get("description") or f"Record for {entry['id']}"),
                                    "source_refs": [],
                                }
                            ]
                        else:
                            for ev_idx, ev in enumerate(entry["evidence"]):
                                if isinstance(ev, dict) and not ev.get("id"):
                                    ev["id"] = f"ev_{entry['id']}_{ev_idx+1}"

            annotations = _canonical_annotations(baseline)
            baseline_fp = _fingerprint(baseline)
            derived_annotations: dict[str, Any] = {}
            derived_runtime_evidence = None
            source_attempt = conn.execute(
                """
                SELECT attempt_id, approved_derived_fingerprint
                FROM candidate_profile_creation_attempts
                WHERE profile_id=? AND creation_status='succeeded'
                ORDER BY updated_at DESC LIMIT 1
                """,
                (profile_id,),
            ).fetchone()
            if source_attempt is not None and source_attempt["approved_derived_fingerprint"]:
                source_derived = conn.execute(
                    """
                    SELECT document_json, annotations_json, runtime_evidence_json
                    FROM candidate_profile_derived_snapshots
                    WHERE attempt_id=? AND fingerprint=?
                    """,
                    (source_attempt["attempt_id"], source_attempt["approved_derived_fingerprint"]),
                ).fetchone()
                if source_derived is not None:
                    derived = json.loads(source_derived["document_json"])
                    derived_annotations = json.loads(source_derived["annotations_json"])
                    derived_runtime_evidence = (
                        json.loads(source_derived["runtime_evidence_json"])
                        if source_derived["runtime_evidence_json"]
                        else None
                    )
            derived_fp = _fingerprint(derived)

            attempt_id = f"attempt_{uuid.uuid4().hex}"
            source_document_id = f"doc_{attempt_id.removeprefix('attempt_')}"
            profile_name = str(row["profile_name"] or "Candidate Profile")
            original_filename = str(row["original_filename"] or f"profile-{profile_id}.yaml")
            media_type = str(row["media_type"] or "application/yaml")
            source_bytes = json.dumps(canonical, ensure_ascii=False, indent=2).encode("utf-8")
            purge_after = (current + datetime.timedelta(days=30)).isoformat()

            conn.execute(
                """
                INSERT INTO candidate_profile_creation_attempts (
                    attempt_id, profile_name, creation_status, revision, source_document_id,
                    next_action, baseline_fingerprint, derived_fingerprint, source_purge_after, profile_id,
                    created_at, updated_at
                ) VALUES (?, ?, 'base_review', 1, ?, 'review_baseline', ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    profile_name,
                    source_document_id,
                    baseline_fp,
                    derived_fp,
                    purge_after,
                    profile_id,
                    now,
                    now,
                ),
            )

            conn.execute(
                """
                INSERT INTO candidate_profile_source_documents (
                    source_document_id, attempt_id, original_filename, media_type, byte_length,
                    checksum, source_bytes, source_available, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    source_document_id,
                    attempt_id,
                    original_filename,
                    media_type,
                    len(source_bytes),
                    hashlib.sha256(source_bytes).hexdigest(),
                    source_bytes,
                    now,
                ),
            )

            snapshot_id = f"snapshot_{uuid.uuid4().hex}"
            conn.execute(
                """
                INSERT INTO candidate_profile_baseline_snapshots (
                    snapshot_id, attempt_id, fingerprint, document_json, annotations_json,
                    runtime_evidence_json, approved, created_at
                ) VALUES (?, ?, ?, ?, ?, NULL, 0, ?)
                """,
                (
                    snapshot_id,
                    attempt_id,
                    baseline_fp,
                    json.dumps(baseline, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    json.dumps(annotations, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    now,
                ),
            )

            conn.execute(
                """
                INSERT INTO candidate_profile_derived_snapshots (
                    snapshot_id, attempt_id, baseline_fingerprint, fingerprint,
                    document_json, annotations_json, runtime_evidence_json, approved, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    f"snapshot_{uuid.uuid4().hex}",
                    attempt_id,
                    baseline_fp,
                    derived_fp,
                    json.dumps(derived, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    json.dumps(derived_annotations, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    (
                        json.dumps(derived_runtime_evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                        if derived_runtime_evidence is not None
                        else None
                    ),
                    now,
                ),
            )

            conn.execute(
                """
                INSERT INTO candidate_profile_source_blocks (
                    source_block_id, attempt_id, source_document_id, ordinal, kind,
                    locator_json, text, checksum
                )
                SELECT
                    'sb_edit_' || substr(source_block_id, 1, 12) || '_' || ordinal,
                    ?,
                    ?,
                    ordinal,
                    kind,
                    locator_json,
                    text,
                    checksum
                FROM candidate_profile_source_blocks
                WHERE attempt_id = (
                    SELECT attempt_id FROM candidate_profile_creation_attempts
                    WHERE profile_id = ? AND creation_status = 'succeeded' LIMIT 1
                )
                """,
                (attempt_id, source_document_id, profile_id),
            )

            response = _candidate_profile_attempt_resource(conn, attempt_id)
            assert response is not None
            _record_candidate_profile_idempotent_result(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                response=response,
                now=now,
            )
            conn.commit()
            return response
        except Exception:
            conn.rollback()
            raise


def get_candidate_profile_source(attempt_id: str, *, database_path: Path | None = None) -> dict[str, Any] | None:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        row = conn.execute("SELECT original_filename, media_type, checksum, source_bytes, source_available FROM candidate_profile_source_documents WHERE attempt_id=?", (attempt_id,)).fetchone()
        if row is None:
            return None
        if not row[4] or row[3] is None:
            raise ValueError("candidate_profile_source_purged")
        return {"filename": row[0], "media_type": row[1], "checksum": row[2], "content": bytes(row[3])}


def _register_candidate_profile_source_blocks(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    source_document_id: str,
    source_blocks: list[dict[str, Any]],
) -> None:
    for ordinal, block in enumerate(source_blocks, start=1):
        stored = (
            block.get("source_block_id") or block.get("block_id"),
            source_document_id,
            str(block.get("kind") or "text"),
            json.dumps(block.get("locator") or {}, sort_keys=True, separators=(",", ":")),
            str(block.get("text") or ""),
            str(block.get("checksum") or hashlib.sha256(str(block.get("text") or "").encode("utf-8")).hexdigest()),
        )
        existing = conn.execute(
            """
            SELECT source_block_id, source_document_id, kind, locator_json, text, checksum
            FROM candidate_profile_source_blocks WHERE attempt_id=? AND ordinal=?
            """,
            (attempt_id, ordinal),
        ).fetchone()
        if existing is not None:
            if tuple(existing) != stored:
                raise ValueError("candidate_profile_source_block_conflict")
            continue
        conn.execute(
            """
            INSERT INTO candidate_profile_source_blocks (
                source_block_id, attempt_id, source_document_id, ordinal, kind,
                locator_json, text, checksum
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (stored[0], attempt_id, stored[1], ordinal, *stored[2:]),
        )


def register_candidate_profile_source_blocks(
    attempt_id: str,
    *,
    source_blocks: list[dict[str, Any]],
    database_path: Path | None = None,
) -> None:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            attempt = conn.execute(
                "SELECT source_document_id FROM candidate_profile_creation_attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if attempt is None:
                raise ValueError("candidate_profile_attempt_not_found")
            _register_candidate_profile_source_blocks(
                conn,
                attempt_id=attempt_id,
                source_document_id=str(attempt["source_document_id"]),
                source_blocks=source_blocks,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def get_candidate_profile_source_block(
    attempt_id: str,
    source_block_id: str,
    *,
    database_path: Path | None = None,
) -> dict[str, Any] | None:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        row = conn.execute(
            """
            SELECT source_block_id, text, locator_json, kind, checksum
            FROM candidate_profile_source_blocks
            WHERE attempt_id=? AND source_block_id=?
            """,
            (attempt_id, source_block_id),
        ).fetchone()
    if row is None:
        return None
    return {
        "source_block_id": row[0],
        "text": row[1],
        "locator": json.loads(row[2]),
        "kind": row[3],
        "checksum": row[4],
    }


def _candidate_profile_snapshot_table(stage: str) -> tuple[str, str]:
    if stage == "baseline":
        return "candidate_profile_baseline_snapshots", "baseline_fingerprint"
    if stage == "derived":
        return "candidate_profile_derived_snapshots", "derived_fingerprint"
    raise ValueError("candidate_profile_transition_invalid")


def get_candidate_profile_review(
    attempt_id: str,
    stage: str,
    *,
    database_path: Path | None = None,
) -> dict[str, Any] | None:
    table, fingerprint_column = _candidate_profile_snapshot_table(stage)
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        attempt = conn.execute(
            f"SELECT revision, creation_status, {fingerprint_column} AS fingerprint FROM candidate_profile_creation_attempts WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()
        if attempt is None:
            return None
        if not attempt["fingerprint"]:
            raise ValueError("candidate_profile_invalid_transition")
        snapshot = conn.execute(
            f"SELECT document_json, annotations_json, runtime_evidence_json FROM {table} WHERE attempt_id=? AND fingerprint=?",
            (attempt_id, attempt["fingerprint"]),
        ).fetchone()
        expected_status = "base_review" if stage == "baseline" else "derived_review"
        editable = attempt["creation_status"] == expected_status
        latest_batch = conn.execute(
            """SELECT operations_json FROM candidate_profile_review_batches
               WHERE attempt_id=? AND stage=? ORDER BY rowid DESC LIMIT 1""",
            (attempt_id, stage),
        ).fetchone()
        latest_operations = json.loads(latest_batch["operations_json"]) if latest_batch else None
        undo_regeneration = editable and isinstance(latest_operations, dict) and "regeneration_targets" in latest_operations
    if snapshot is None:
        raise RuntimeError("candidate_profile_snapshot_missing")
    return {
        "attempt_id": attempt_id,
        "stage": stage,
        "revision": int(attempt["revision"]),
        "fingerprint": attempt["fingerprint"],
        "document": json.loads(snapshot["document_json"]),
        "annotations": json.loads(snapshot["annotations_json"]),
        "runtime_evidence": (
            json.loads(snapshot["runtime_evidence_json"])
            if snapshot["runtime_evidence_json"]
            else None
        ),
        "validation": {"field_errors": []},
        "capabilities": {
            "patch": editable,
            "regenerate_all": editable,
            "undo_regeneration": undo_regeneration,
            "approve": editable,
        },
    }


def publish_candidate_profile_stage_result(
    attempt_id: str,
    *,
    stage: str,
    claim_id: str,
    expected_revision: int,
    result: dict[str, Any],
    source_blocks: list[dict[str, Any]] | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    table, fingerprint_column = _candidate_profile_snapshot_table(stage)
    processing_stage = "base_mapping" if stage == "baseline" else "derived_claims"
    path = database_path or Path(_local_sqlite_path())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            attempt = conn.execute(
                """
                SELECT revision, processing_stage, processing_claim_id, source_document_id
                FROM candidate_profile_creation_attempts WHERE attempt_id=?
                """,
                (attempt_id,),
            ).fetchone()
            if attempt is None:
                raise ValueError("candidate_profile_attempt_not_found")
            if int(attempt["revision"]) != expected_revision:
                raise ValueError("candidate_profile_revision_conflict")
            if attempt["processing_stage"] != processing_stage or attempt["processing_claim_id"] != claim_id:
                raise ValueError("candidate_profile_processing_claim_conflict")
            if stage == "baseline":
                _register_candidate_profile_source_blocks(
                    conn,
                    attempt_id=attempt_id,
                    source_document_id=str(attempt["source_document_id"]),
                    source_blocks=source_blocks or [],
                )
            snapshot_id = f"snapshot_{uuid.uuid4().hex}"
            values: list[Any] = [
                snapshot_id,
                attempt_id,
            ]
            columns = ["snapshot_id", "attempt_id"]
            if stage == "derived":
                columns.append("baseline_fingerprint")
                values.append(str(result.get("baseline_fingerprint") or ""))
            columns.extend(
                ["fingerprint", "document_json", "annotations_json", "runtime_evidence_json", "created_at"]
            )
            values.extend(
                [
                    str(result["fingerprint"]),
                    json.dumps(result["document"], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    json.dumps(result.get("annotations") or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    (
                        json.dumps(result["runtime_evidence"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                        if result.get("runtime_evidence") is not None
                        else None
                    ),
                    now,
                ]
            )
            conn.execute(
                f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)}) "
                "ON CONFLICT(attempt_id, fingerprint) DO NOTHING",
                values,
            )
            updates = [
                "creation_status=?",
                "revision=revision+1",
                f"{fingerprint_column}=?",
                "processing_stage=NULL",
                "processing_claim_id=NULL",
                "lease_expires_at=NULL",
                "failure_json=NULL",
                "resume_stage=NULL",
                "next_action=?",
                "updated_at=?",
            ]
            params: list[Any] = [
                "base_review" if stage == "baseline" else "derived_review",
                str(result["fingerprint"]),
                "review_baseline" if stage == "baseline" else "review_derived",
                now,
            ]
            if stage == "baseline":
                extraction_fingerprint = result.get("extraction_fingerprint")
                if extraction_fingerprint is None and source_blocks is not None:
                    extraction_fingerprint = hashlib.sha256(
                        json.dumps(source_blocks, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                    ).hexdigest()
                updates.append("extraction_fingerprint=?")
                params.append(extraction_fingerprint)
            params.append(attempt_id)
            conn.execute(
                f"UPDATE candidate_profile_creation_attempts SET {', '.join(updates)} WHERE attempt_id=?",
                params,
            )
            resource = _candidate_profile_attempt_resource(conn, attempt_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    assert resource is not None
    return resource


def _candidate_profile_request_fingerprint(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _candidate_profile_idempotent_replay(
    conn: sqlite3.Connection,
    *,
    scope: str,
    idempotency_key: str,
    request_fingerprint: str,
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT request_fingerprint, response_json FROM idempotent_actions WHERE action_scope=? AND idempotency_key=?",
        (scope, idempotency_key),
    ).fetchone()
    if row is None:
        return None
    if row[0] != request_fingerprint:
        raise ValueError("idempotency_conflict")
    return json.loads(row[1])


def _record_candidate_profile_idempotent_result(
    conn: sqlite3.Connection,
    *,
    scope: str,
    idempotency_key: str,
    request_fingerprint: str,
    response: dict[str, Any],
    now: str,
) -> None:
    conn.execute(
        """
        INSERT INTO idempotent_actions (
            action_id, action_scope, idempotency_key, request_fingerprint,
            status, response_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'succeeded', ?, ?, ?)
        """,
        (
            f"action_{uuid.uuid4().hex}",
            scope,
            idempotency_key,
            request_fingerprint,
            json.dumps(response, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            now,
            now,
        ),
    )


def _candidate_profile_snapshot(
    conn: sqlite3.Connection,
    attempt_id: str,
    stage: str,
    fingerprint: str,
) -> dict[str, Any]:
    table, _ = _candidate_profile_snapshot_table(stage)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        f"SELECT document_json, annotations_json, runtime_evidence_json, "
        f"{'baseline_fingerprint' if stage == 'derived' else 'NULL AS baseline_fingerprint'} "
        f"FROM {table} WHERE attempt_id=? AND fingerprint=?",
        (attempt_id, fingerprint),
    ).fetchone()
    if row is None:
        raise RuntimeError("candidate_profile_snapshot_missing")
    return {
        "document": json.loads(row["document_json"]),
        "annotations": json.loads(row["annotations_json"]),
        "runtime_evidence": json.loads(row["runtime_evidence_json"]) if row["runtime_evidence_json"] else None,
        "baseline_fingerprint": row["baseline_fingerprint"],
    }


def _candidate_profile_review_resource_in_transaction(
    conn: sqlite3.Connection,
    attempt_id: str,
    stage: str,
) -> dict[str, Any]:
    _, fingerprint_column = _candidate_profile_snapshot_table(stage)
    conn.row_factory = sqlite3.Row
    attempt = conn.execute(
        f"SELECT revision, creation_status, {fingerprint_column} AS fingerprint FROM candidate_profile_creation_attempts WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if attempt is None:
        raise ValueError("candidate_profile_attempt_not_found")
    snapshot = _candidate_profile_snapshot(conn, attempt_id, stage, str(attempt["fingerprint"] or ""))
    expected_status = "base_review" if stage == "baseline" else "derived_review"
    editable = attempt["creation_status"] == expected_status
    latest_batch = conn.execute(
        """SELECT operations_json FROM candidate_profile_review_batches
           WHERE attempt_id=? AND stage=? ORDER BY rowid DESC LIMIT 1""",
        (attempt_id, stage),
    ).fetchone()
    latest_operations = json.loads(latest_batch["operations_json"]) if latest_batch else None
    undo_regeneration = editable and isinstance(latest_operations, dict) and "regeneration_targets" in latest_operations
    return {
        "attempt_id": attempt_id,
        "stage": stage,
        "revision": int(attempt["revision"]),
        "fingerprint": attempt["fingerprint"],
        "document": snapshot["document"],
        "annotations": snapshot["annotations"],
        "runtime_evidence": snapshot["runtime_evidence"],
        "validation": {"field_errors": []},
        "capabilities": {
            "patch": editable,
            "regenerate_all": editable,
            "undo_regeneration": undo_regeneration,
            "approve": editable,
        },
    }


def patch_candidate_profile_review(
    attempt_id: str,
    stage: str,
    *,
    expected_revision: int,
    operations: list[dict[str, Any]],
    idempotency_key: str,
    database_path: Path | None = None,
) -> dict[str, Any]:
    from fitcv_cp.candidate_profile_service import apply_review_operations, approve_review

    table, fingerprint_column = _candidate_profile_snapshot_table(stage)
    scope = f"candidate_profile:{attempt_id}:{stage}:patch"
    request_fingerprint = _candidate_profile_request_fingerprint(
        {"expected_revision": expected_revision, "operations": operations}
    )
    path = database_path or Path(_local_sqlite_path())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            replay = _candidate_profile_idempotent_replay(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                conn.rollback()
                return replay
            attempt = conn.execute(
                f"SELECT revision, creation_status, {fingerprint_column} AS fingerprint FROM candidate_profile_creation_attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if attempt is None:
                raise ValueError("candidate_profile_attempt_not_found")
            if int(attempt["revision"]) != expected_revision:
                raise ValueError("candidate_profile_revision_conflict")
            editable_statuses = {"base_review", "derived_review", "ready_to_confirm"} if stage == "baseline" else {"derived_review", "ready_to_confirm"}
            if attempt["creation_status"] not in editable_statuses:
                raise ValueError("candidate_profile_invalid_transition")
            current = _candidate_profile_snapshot(conn, attempt_id, stage, str(attempt["fingerprint"]))
            document = apply_review_operations(stage, current["document"], operations)
            approval = approve_review(
                stage,
                document,
                expected_fingerprint=None,
                baseline_fingerprint=current["baseline_fingerprint"],
            )
            fingerprint = str(approval["fingerprint"])
            columns = ["snapshot_id", "attempt_id"]
            values: list[Any] = [f"snapshot_{uuid.uuid4().hex}", attempt_id]
            if stage == "derived":
                columns.append("baseline_fingerprint")
                values.append(current["baseline_fingerprint"])
            columns.extend(
                ["fingerprint", "document_json", "annotations_json", "runtime_evidence_json", "created_at"]
            )
            values.extend(
                [
                    fingerprint,
                    json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    json.dumps(current["annotations"], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    (
                        json.dumps(current["runtime_evidence"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                        if current["runtime_evidence"] is not None
                        else None
                    ),
                    now,
                ]
            )
            conn.execute(
                f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)}) "
                "ON CONFLICT(attempt_id, fingerprint) DO NOTHING",
                values,
            )
            conn.execute(
                """
                INSERT INTO candidate_profile_review_batches (
                    review_batch_id, attempt_id, stage, expected_revision,
                    operations_json, result_fingerprint, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"review_{uuid.uuid4().hex}",
                    attempt_id,
                    stage,
                    expected_revision,
                    json.dumps(operations, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    fingerprint,
                    now,
                ),
            )
            if stage == "baseline":
                conn.execute(
                    """
                    UPDATE candidate_profile_creation_attempts
                    SET revision=revision+1, baseline_fingerprint=?, approved_baseline_fingerprint=NULL,
                        approved_derived_fingerprint=NULL,
                        confirmation_fingerprint=NULL, creation_status='base_review',
                        next_action='review_baseline', updated_at=?
                    WHERE attempt_id=?
                    """,
                    (fingerprint, now, attempt_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE candidate_profile_creation_attempts
                    SET revision=revision+1, derived_fingerprint=?, approved_derived_fingerprint=NULL,
                        confirmation_fingerprint=NULL, creation_status='derived_review',
                        next_action='review_derived', updated_at=?
                    WHERE attempt_id=?
                    """,
                    (fingerprint, now, attempt_id),
                )
            response = _candidate_profile_review_resource_in_transaction(conn, attempt_id, stage)
            _record_candidate_profile_idempotent_result(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                response=response,
                now=now,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return response


def regenerate_candidate_profile_review(
    attempt_id: str,
    stage: str,
    *,
    expected_revision: int,
    targets: list[str],
    idempotency_key: str,
    database_path: Path | None = None,
) -> dict[str, Any]:
    from fitcv_cp.candidate_profile_service import resolve_regeneration_targets

    _, fingerprint_column = _candidate_profile_snapshot_table(stage)
    scope = f"candidate_profile:{attempt_id}:{stage}:regenerate"
    request_fingerprint = _candidate_profile_request_fingerprint(
        {"expected_revision": expected_revision, "targets": targets}
    )
    path = database_path or Path(_local_sqlite_path())
    current = datetime.datetime.now(datetime.timezone.utc)
    now = current.isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            replay = _candidate_profile_idempotent_replay(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                conn.rollback()
                return replay
            attempt = conn.execute(
                f"SELECT revision, creation_status, {fingerprint_column} AS fingerprint FROM candidate_profile_creation_attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if attempt is None:
                raise ValueError("candidate_profile_attempt_not_found")
            if int(attempt["revision"]) != expected_revision:
                raise ValueError("candidate_profile_revision_conflict")
            if attempt["creation_status"] != ("base_review" if stage == "baseline" else "derived_review"):
                raise ValueError("candidate_profile_invalid_transition")
            snapshot = _candidate_profile_snapshot(conn, attempt_id, stage, str(attempt["fingerprint"]))
            resolved_targets = resolve_regeneration_targets(snapshot["annotations"], targets)
            processing_stage = "base_mapping" if stage == "baseline" else "derived_claims"
            conn.execute(
                """
                INSERT INTO candidate_profile_review_batches (
                    review_batch_id, attempt_id, stage, expected_revision,
                    operations_json, result_fingerprint, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"review_{uuid.uuid4().hex}",
                    attempt_id,
                    stage,
                    expected_revision,
                    json.dumps(
                        {"regeneration_targets": list(resolved_targets)},
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    attempt["fingerprint"],
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE candidate_profile_creation_attempts
                SET creation_status=?, revision=revision+1, processing_stage=?,
                    processing_claim_id=?, processing_attempt=processing_attempt+1,
                    lease_expires_at=?, next_action='wait', updated_at=?
                WHERE attempt_id=?
                """,
                (
                    "extracting_base" if stage == "baseline" else "deriving",
                    processing_stage,
                    f"claim_{uuid.uuid4().hex}",
                    (current + datetime.timedelta(seconds=_CANDIDATE_PROFILE_LEASE_SECONDS)).isoformat(),
                    now,
                    attempt_id,
                ),
            )
            response = _candidate_profile_attempt_resource(conn, attempt_id)
            assert response is not None
            _record_candidate_profile_idempotent_result(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                response=response,
                now=now,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return response


def undo_candidate_profile_regeneration(
    attempt_id: str,
    stage: str,
    *,
    expected_revision: int,
    idempotency_key: str,
    database_path: Path | None = None,
) -> dict[str, Any]:
    _, fingerprint_column = _candidate_profile_snapshot_table(stage)
    scope = f"candidate_profile:{attempt_id}:{stage}:undo-regeneration"
    request_fingerprint = _candidate_profile_request_fingerprint(
        {"expected_revision": expected_revision}
    )
    path = database_path or Path(_local_sqlite_path())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            replay = _candidate_profile_idempotent_replay(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                conn.rollback()
                return replay
            attempt = conn.execute(
                f"SELECT revision, creation_status, {fingerprint_column} AS fingerprint "
                "FROM candidate_profile_creation_attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if attempt is None:
                raise ValueError("candidate_profile_attempt_not_found")
            if int(attempt["revision"]) != expected_revision:
                raise ValueError("candidate_profile_revision_conflict")
            if attempt["creation_status"] != ("base_review" if stage == "baseline" else "derived_review"):
                raise ValueError("candidate_profile_invalid_transition")
            batch = conn.execute(
                """SELECT review_batch_id, operations_json, result_fingerprint
                   FROM candidate_profile_review_batches
                   WHERE attempt_id=? AND stage=? ORDER BY rowid DESC LIMIT 1""",
                (attempt_id, stage),
            ).fetchone()
            operations = json.loads(batch["operations_json"]) if batch is not None else None
            if not isinstance(operations, dict) or "regeneration_targets" not in operations:
                raise ValueError("candidate_profile_regeneration_undo_unavailable")
            restored_fingerprint = str(batch["result_fingerprint"])
            _candidate_profile_snapshot(conn, attempt_id, stage, restored_fingerprint)
            if stage == "baseline":
                conn.execute(
                    """UPDATE candidate_profile_creation_attempts
                       SET revision=revision+1, baseline_fingerprint=?, approved_baseline_fingerprint=NULL,
                           derived_fingerprint=NULL, approved_derived_fingerprint=NULL,
                           confirmation_fingerprint=NULL, creation_status='base_review',
                           next_action='review_baseline', updated_at=?
                       WHERE attempt_id=?""",
                    (restored_fingerprint, now, attempt_id),
                )
            else:
                conn.execute(
                    """UPDATE candidate_profile_creation_attempts
                       SET revision=revision+1, derived_fingerprint=?, approved_derived_fingerprint=NULL,
                           confirmation_fingerprint=NULL, creation_status='derived_review',
                           next_action='review_derived', updated_at=?
                       WHERE attempt_id=?""",
                    (restored_fingerprint, now, attempt_id),
                )
            conn.execute(
                """INSERT INTO candidate_profile_review_batches (
                       review_batch_id, attempt_id, stage, expected_revision,
                       operations_json, result_fingerprint, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    f"review_{uuid.uuid4().hex}",
                    attempt_id,
                    stage,
                    expected_revision,
                    json.dumps({"undo_regeneration": batch["review_batch_id"]}, separators=(",", ":")),
                    restored_fingerprint,
                    now,
                ),
            )
            response = _candidate_profile_review_resource_in_transaction(conn, attempt_id, stage)
            _record_candidate_profile_idempotent_result(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                response=response,
                now=now,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return response


def approve_candidate_profile_review(
    attempt_id: str,
    stage: str,
    *,
    expected_revision: int,
    expected_fingerprint: str,
    idempotency_key: str,
    expected_baseline_fingerprint: str | None = None,
    derived_action: str = "reuse",
    database_path: Path | None = None,
) -> dict[str, Any]:
    _, fingerprint_column = _candidate_profile_snapshot_table(stage)
    scope = f"candidate_profile:{attempt_id}:{stage}:approve"
    request_fingerprint = _candidate_profile_request_fingerprint(
        {
            "expected_revision": expected_revision,
            "expected_fingerprint": expected_fingerprint,
            "expected_baseline_fingerprint": expected_baseline_fingerprint,
            "derived_action": derived_action,
        }
    )
    path = database_path or Path(_local_sqlite_path())
    current = datetime.datetime.now(datetime.timezone.utc)
    now = current.isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            replay = _candidate_profile_idempotent_replay(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                conn.rollback()
                return replay
            attempt = conn.execute(
                f"SELECT revision, creation_status, {fingerprint_column} AS fingerprint, approved_baseline_fingerprint FROM candidate_profile_creation_attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if attempt is None:
                raise ValueError("candidate_profile_attempt_not_found")
            if int(attempt["revision"]) != expected_revision:
                raise ValueError("candidate_profile_revision_conflict")
            if attempt["creation_status"] != ("base_review" if stage == "baseline" else "derived_review"):
                raise ValueError("candidate_profile_invalid_transition")
            if attempt["fingerprint"] != expected_fingerprint:
                raise ValueError("candidate_profile_fingerprint_conflict")
            if stage == "baseline" and derived_action not in {"reuse", "regenerate"}:
                raise ValueError("candidate_profile_derived_action_invalid")
            if stage == "derived" and attempt["approved_baseline_fingerprint"] != expected_baseline_fingerprint:
                raise ValueError("candidate_profile_fingerprint_conflict")
            if stage == "baseline":
                from fitcv_cp.candidate_profile_service import _evidence_ids

                baseline_snapshot = _candidate_profile_snapshot(
                    conn,
                    attempt_id,
                    "baseline",
                    expected_fingerprint,
                )
                if not _evidence_ids(baseline_snapshot["document"]):
                    raise ValueError("candidate_profile_no_evidence")
                preserved_derived = None
                if derived_action == "reuse":
                    preserved_derived = conn.execute(
                        """
                        SELECT baseline_fingerprint, fingerprint
                        FROM candidate_profile_derived_snapshots
                        WHERE attempt_id=? AND fingerprint=(
                            SELECT derived_fingerprint
                            FROM candidate_profile_creation_attempts
                            WHERE attempt_id=?
                        )
                        """,
                        (attempt_id, attempt_id),
                    ).fetchone()
                if preserved_derived is not None:
                    if preserved_derived["baseline_fingerprint"] != expected_fingerprint:
                        conn.execute(
                            """
                            UPDATE candidate_profile_derived_snapshots
                            SET baseline_fingerprint=?
                            WHERE attempt_id=? AND fingerprint=?
                            """,
                            (expected_fingerprint, attempt_id, preserved_derived["fingerprint"]),
                        )
                    conn.execute(
                        """
                        UPDATE candidate_profile_creation_attempts
                        SET revision=revision+1, approved_baseline_fingerprint=?,
                            approved_derived_fingerprint=NULL, confirmation_fingerprint=NULL,
                            creation_status='derived_review', processing_stage=NULL,
                            processing_claim_id=NULL, lease_expires_at=NULL,
                            next_action='review_derived', updated_at=?
                        WHERE attempt_id=?
                        """,
                        (expected_fingerprint, now, attempt_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE candidate_profile_creation_attempts
                        SET revision=revision+1, approved_baseline_fingerprint=?,
                            creation_status='deriving', processing_stage='derived_claims',
                            processing_claim_id=?, processing_attempt=processing_attempt+1,
                            lease_expires_at=?, next_action='wait', updated_at=?
                        WHERE attempt_id=?
                        """,
                        (
                            expected_fingerprint,
                            f"claim_{uuid.uuid4().hex}",
                            (current + datetime.timedelta(seconds=_CANDIDATE_PROFILE_LEASE_SECONDS)).isoformat(),
                            now,
                            attempt_id,
                        ),
                    )
            else:
                conn.execute(
                    """
                    UPDATE candidate_profile_creation_attempts
                    SET revision=revision+1, approved_derived_fingerprint=?,
                        creation_status='ready_to_confirm', confirmation_fingerprint=NULL,
                        next_action='confirm', updated_at=?
                    WHERE attempt_id=?
                    """,
                    (expected_fingerprint, now, attempt_id),
                )
            response = _candidate_profile_attempt_resource(conn, attempt_id)
            assert response is not None
            _record_candidate_profile_idempotent_result(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                response=response,
                now=now,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return response


def _candidate_profile_confirmation_in_transaction(
    conn: sqlite3.Connection,
    attempt_id: str,
) -> dict[str, Any]:
    from fitcv_cp.candidate_profile_service import assemble_confirmation

    conn.row_factory = sqlite3.Row
    attempt = conn.execute(
        """
        SELECT profile_name, revision, creation_status,
               approved_baseline_fingerprint, approved_derived_fingerprint
        FROM candidate_profile_creation_attempts WHERE attempt_id=?
        """,
        (attempt_id,),
    ).fetchone()
    if attempt is None:
        raise ValueError("candidate_profile_attempt_not_found")
    if attempt["creation_status"] not in {"ready_to_confirm", "succeeded"}:
        raise ValueError("candidate_profile_invalid_transition")
    baseline_fingerprint = str(attempt["approved_baseline_fingerprint"] or "")
    derived_fingerprint = str(attempt["approved_derived_fingerprint"] or "")
    if not baseline_fingerprint or not derived_fingerprint:
        raise ValueError("candidate_profile_invalid_transition")
    baseline = _candidate_profile_snapshot(conn, attempt_id, "baseline", baseline_fingerprint)
    derived = _candidate_profile_snapshot(conn, attempt_id, "derived", derived_fingerprint)
    confirmation = assemble_confirmation(
        str(attempt["profile_name"]),
        {"stage": "baseline", "document": baseline["document"], "fingerprint": baseline_fingerprint},
        {
            "stage": "derived",
            "document": derived["document"],
            "fingerprint": derived_fingerprint,
            "baseline_fingerprint": derived["baseline_fingerprint"],
        },
    )
    return {"attempt_id": attempt_id, "revision": int(attempt["revision"]), **confirmation}


def get_candidate_profile_confirmation(
    attempt_id: str,
    *,
    database_path: Path | None = None,
) -> dict[str, Any] | None:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        if conn.execute(
            "SELECT 1 FROM candidate_profile_creation_attempts WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone() is None:
            return None
        return _candidate_profile_confirmation_in_transaction(conn, attempt_id)


def _insert_confirmed_candidate_profile(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    confirmation: dict[str, Any],
    now: str,
) -> str:
    conn.row_factory = sqlite3.Row
    source = conn.execute(
        """
        SELECT a.profile_name, d.original_filename, d.media_type, d.byte_length, d.checksum
        FROM candidate_profile_creation_attempts a
        JOIN candidate_profile_source_documents d ON d.attempt_id=a.attempt_id
        WHERE a.attempt_id=?
        """,
        (attempt_id,),
    ).fetchone()
    if source is None:
        raise ValueError("candidate_profile_attempt_not_found")
    profile_id = f"profile_{uuid.uuid4().hex}"
    profile_revision_id = f"profile_revision_{uuid.uuid4().hex}"
    canonical = confirmation["profile"]["canonical"]
    conn.execute(
        """
        INSERT INTO candidate_profiles (
            candidate_profile_id, profile_name, original_filename, media_type, byte_length,
            input_checksum, creation_status, lifecycle, failure_code, failure_message,
            is_default, sort_order, seed_manifest_revision, created_at, updated_at,
            archived_at, revision
        ) VALUES (?, ?, ?, ?, ?, ?, 'succeeded', 'active', NULL, NULL, 0, 0, NULL, ?, ?, NULL, 1)
        """,
        (
            profile_id,
            source["profile_name"],
            source["original_filename"],
            source["media_type"],
            source["byte_length"],
            source["checksum"],
            now,
            now,
        ),
    )
    conn.execute(
        """
        INSERT INTO candidate_profile_revisions (
            profile_revision_id, candidate_profile_id, revision, profile_json,
            checksum, schema_revision, created_at
        ) VALUES (?, ?, 1, ?, ?, ?, ?)
        """,
        (
            profile_revision_id,
            profile_id,
            json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            confirmation["profile"]["checksum"],
            confirmation["profile"]["schema_version"],
            now,
        ),
    )
    return profile_id


def _record_candidate_profile_confirmation_failure(
    path: Path,
    attempt_id: str,
    *,
    now: str,
    cause: BaseException | None = None,
) -> None:
    failure = {
        "code": "candidate_profile_persistence_failed",
        "message": "Candidate Profile confirmation could not be persisted.",
        "retryable": True,
        "stage": "confirmation",
    }
    if cause is not None:
        failure["details"] = f"{type(cause).__name__}: {cause}"
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                UPDATE candidate_profile_creation_attempts
                SET creation_status='failed', revision=revision+1, failure_json=?,
                    resume_stage='confirmation', next_action='retry', updated_at=?
                WHERE attempt_id=? AND creation_status='ready_to_confirm'
                """,
                (json.dumps(failure, sort_keys=True, separators=(",", ":")), now, attempt_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def confirm_candidate_profile_creation_attempt(
    attempt_id: str,
    *,
    expected_revision: int,
    expected_baseline_fingerprint: str,
    expected_derived_fingerprint: str,
    expected_confirmation_fingerprint: str,
    idempotency_key: str,
    database_path: Path | None = None,
) -> dict[str, Any]:
    request_fingerprint = _candidate_profile_request_fingerprint(
        {
            "attempt_id": attempt_id,
            "expected_baseline_fingerprint": expected_baseline_fingerprint,
            "expected_derived_fingerprint": expected_derived_fingerprint,
            "expected_confirmation_fingerprint": expected_confirmation_fingerprint,
        }
    )
    scope = f"candidate_profile:{attempt_id}:confirm"
    path = database_path or Path(_local_sqlite_path())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            replay = _candidate_profile_idempotent_replay(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                conn.rollback()
                return replay
            attempt = conn.execute(
                "SELECT revision, creation_status, profile_id FROM candidate_profile_creation_attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if attempt is None:
                raise ValueError("candidate_profile_attempt_not_found")
            confirmation = _candidate_profile_confirmation_in_transaction(conn, attempt_id)
            if confirmation["approval_fingerprints"]["baseline"] != expected_baseline_fingerprint:
                raise ValueError("candidate_profile_fingerprint_conflict")
            if confirmation["approval_fingerprints"]["derived"] != expected_derived_fingerprint:
                raise ValueError("candidate_profile_fingerprint_conflict")
            if confirmation["fingerprint"] != expected_confirmation_fingerprint:
                raise ValueError("candidate_profile_fingerprint_conflict")
            if attempt["creation_status"] == "succeeded" and attempt["profile_id"]:
                response = _candidate_profile_resource(conn, str(attempt["profile_id"]))
                assert response is not None
            else:
                if int(attempt["revision"]) != expected_revision:
                    raise ValueError("candidate_profile_revision_conflict")
                parent_profile_id = str(attempt["profile_id"]) if attempt["profile_id"] else None
                profile_id = _insert_confirmed_candidate_profile(
                    conn,
                    attempt_id=attempt_id,
                    confirmation=confirmation,
                    now=now,
                )
                if parent_profile_id:
                    conn.execute(
                        """
                        UPDATE candidate_profiles
                        SET lifecycle='archived', archived_at=?, updated_at=?, revision=revision+1
                        WHERE candidate_profile_id=? AND lifecycle='active'
                        """,
                        (now, now, parent_profile_id),
                    )
                conn.execute(
                    """
                    UPDATE candidate_profile_creation_attempts
                    SET creation_status='succeeded', revision=revision+1, profile_id=?,
                        confirmation_fingerprint=?, next_action='view_profile', updated_at=?
                    WHERE attempt_id=?
                    """,
                    (profile_id, confirmation["fingerprint"], now, attempt_id),
                )
                response = _candidate_profile_resource(conn, profile_id)
                assert response is not None
            _record_candidate_profile_idempotent_result(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                response=response,
                now=now,
            )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            if not isinstance(exc, ValueError):
                try:
                    _record_candidate_profile_confirmation_failure(path, attempt_id, now=now, cause=exc)
                except Exception:
                    logger.exception("Could not retain Candidate Profile confirmation failure for %s", attempt_id)
                raise ValueError("candidate_profile_persistence_failed") from exc
            raise
    return response


def retry_candidate_profile_creation_attempt(
    attempt_id: str,
    *,
    expected_revision: int,
    idempotency_key: str,
    database_path: Path | None = None,
) -> dict[str, Any]:
    scope = f"candidate_profile:{attempt_id}:retry"
    request_fingerprint = _candidate_profile_request_fingerprint(
        {"expected_revision": expected_revision}
    )
    path = database_path or Path(_local_sqlite_path())
    current = datetime.datetime.now(datetime.timezone.utc)
    now = current.isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            replay = _candidate_profile_idempotent_replay(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                conn.rollback()
                return replay
            attempt = conn.execute(
                """
                SELECT revision, creation_status, failure_json, resume_stage
                FROM candidate_profile_creation_attempts WHERE attempt_id=?
                """,
                (attempt_id,),
            ).fetchone()
            if attempt is None:
                raise ValueError("candidate_profile_attempt_not_found")
            if int(attempt["revision"]) != expected_revision:
                raise ValueError("candidate_profile_revision_conflict")
            failure = json.loads(attempt["failure_json"]) if attempt["failure_json"] else {}
            stage = str(attempt["resume_stage"] or "")
            if attempt["creation_status"] != "failed" or not failure.get("retryable"):
                raise ValueError("candidate_profile_invalid_transition")
            if stage not in {"base_mapping", "derived_claims", "confirmation"}:
                raise ValueError("candidate_profile_invalid_transition")
            if stage == "confirmation":
                conn.execute(
                    """
                    UPDATE candidate_profile_creation_attempts
                    SET creation_status='ready_to_confirm', revision=revision+1,
                        failure_json=NULL, resume_stage=NULL, next_action='confirm', updated_at=?
                    WHERE attempt_id=?
                    """,
                    (now, attempt_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE candidate_profile_creation_attempts
                    SET creation_status=?, revision=revision+1, processing_stage=?,
                        processing_claim_id=?, processing_attempt=processing_attempt+1,
                        lease_expires_at=?, failure_json=NULL, resume_stage=NULL,
                        next_action='wait', updated_at=?
                    WHERE attempt_id=?
                    """,
                    (
                        "extracting_base" if stage == "base_mapping" else "deriving",
                        stage,
                        f"claim_{uuid.uuid4().hex}",
                        (current + datetime.timedelta(seconds=_CANDIDATE_PROFILE_LEASE_SECONDS)).isoformat(),
                        now,
                        attempt_id,
                    ),
                )
            response = _candidate_profile_attempt_resource(conn, attempt_id)
            assert response is not None
            _record_candidate_profile_idempotent_result(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                response=response,
                now=now,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return response


def claim_candidate_profile_processing(
    attempt_id: str, *, stage: str, expected_revision: int, lease_seconds: int,
    database_path: Path | None = None,
) -> dict[str, Any]:
    if stage not in {"base_mapping", "derived_claims"}:
        raise ValueError("candidate_profile_transition_invalid")
    path = database_path or Path(_local_sqlite_path())
    now = datetime.datetime.now(datetime.timezone.utc)
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT revision FROM candidate_profile_creation_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        if row is None:
            raise ValueError("candidate_profile_attempt_not_found")
        if int(row[0]) != expected_revision:
            raise ValueError("candidate_profile_revision_conflict")
        conn.execute(
            """UPDATE candidate_profile_creation_attempts
               SET creation_status=?, revision=revision+1, processing_stage=?, processing_claim_id=?,
                   processing_attempt=processing_attempt+1, lease_expires_at=?, next_action='wait', updated_at=?
               WHERE attempt_id=?""",
            (
                "extracting_base" if stage == "base_mapping" else "deriving", stage,
                f"claim_{uuid.uuid4().hex}", (now + datetime.timedelta(seconds=lease_seconds)).isoformat(),
                now.isoformat(), attempt_id,
            ),
        )
        resource = _candidate_profile_attempt_resource(conn, attempt_id)
        conn.commit()
    assert resource is not None
    return resource


def fail_candidate_profile_stage(
    attempt_id: str,
    *,
    claim_id: str,
    expected_revision: int,
    code: str,
    message: str,
    retryable: bool,
    stage: str,
    database_path: Path | None = None,
) -> dict[str, Any]:
    path = database_path or Path(_local_sqlite_path())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            attempt = conn.execute(
                "SELECT revision, processing_claim_id, processing_stage FROM candidate_profile_creation_attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if attempt is None:
                raise ValueError("candidate_profile_attempt_not_found")
            if int(attempt["revision"]) != expected_revision:
                raise ValueError("candidate_profile_revision_conflict")
            if attempt["processing_claim_id"] != claim_id or attempt["processing_stage"] != stage:
                raise ValueError("candidate_profile_processing_claim_conflict")
            failure = {
                "code": code,
                "message": message,
                "retryable": bool(retryable),
                "stage": stage,
            }
            conn.execute(
                """
                UPDATE candidate_profile_creation_attempts
                SET creation_status='failed', revision=revision+1, failure_json=?,
                    resume_stage=?, processing_stage=NULL, processing_claim_id=NULL,
                    lease_expires_at=NULL, next_action=?, updated_at=?
                WHERE attempt_id=?
                """,
                (
                    json.dumps(failure, sort_keys=True, separators=(",", ":")),
                    stage if retryable else None,
                    "retry" if retryable else "new_upload",
                    now,
                    attempt_id,
                ),
            )
            resource = _candidate_profile_attempt_resource(conn, attempt_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    assert resource is not None
    return resource


def reconcile_candidate_profile_attempts(
    *, now: datetime.datetime | None = None, database_path: Path | None = None
) -> dict[str, int]:
    current = now or datetime.datetime.now(datetime.timezone.utc)
    path = database_path or Path(_local_sqlite_path())
    abandoned = 0
    purged = 0
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        expired_claims = conn.execute(
            """SELECT attempt_id, processing_stage FROM candidate_profile_creation_attempts
               WHERE processing_claim_id IS NOT NULL AND lease_expires_at < ?
                 AND creation_status IN ('extracting_base', 'deriving')""",
            (current.isoformat(),),
        ).fetchall()
        for attempt_id, stage in expired_claims:
            failure = {
                "code": "candidate_profile_processing_abandoned",
                "message": "Processing lease expired.",
                "retryable": True,
                "stage": stage,
            }
            conn.execute(
                """UPDATE candidate_profile_creation_attempts
                   SET creation_status='failed', revision=revision+1, failure_json=?, resume_stage=?,
                       processing_stage=NULL, processing_claim_id=NULL, lease_expires_at=NULL,
                       next_action='retry', updated_at=? WHERE attempt_id=?""",
                (json.dumps(failure), stage, current.isoformat(), attempt_id),
            )
            abandoned += 1
        expired_sources = conn.execute(
            """SELECT a.attempt_id FROM candidate_profile_creation_attempts a
               JOIN candidate_profile_source_documents d ON d.attempt_id=a.attempt_id
               WHERE a.source_purge_after < ? AND a.creation_status != 'succeeded' AND d.source_available=1""",
            (current.isoformat(),),
        ).fetchall()
        for (attempt_id,) in expired_sources:
            conn.execute("DELETE FROM candidate_profile_source_blocks WHERE attempt_id=?", (attempt_id,))
            conn.execute("DELETE FROM candidate_profile_review_batches WHERE attempt_id=?", (attempt_id,))
            conn.execute("DELETE FROM candidate_profile_baseline_snapshots WHERE attempt_id=?", (attempt_id,))
            conn.execute("DELETE FROM candidate_profile_derived_snapshots WHERE attempt_id=?", (attempt_id,))
            conn.execute(
                "UPDATE candidate_profile_source_documents SET source_bytes=NULL, source_available=0, purged_at=? WHERE attempt_id=?",
                (current.isoformat(), attempt_id),
            )
            failure = {
                "code": "candidate_profile_source_expired",
                "message": "Inactive Candidate Profile source expired.",
                "retryable": False,
                "stage": "source_retention",
            }
            conn.execute(
                """UPDATE candidate_profile_creation_attempts
                   SET creation_status='failed', revision=revision+1, failure_json=?, resume_stage=NULL,
                       next_action='new_upload', updated_at=? WHERE attempt_id=?""",
                (json.dumps(failure), current.isoformat(), attempt_id),
            )
            purged += 1
        conn.commit()
    return {"abandoned": abandoned, "purged": purged}


def _build_candidate_profile_resource_dict(
    row: sqlite3.Row,
    *,
    related_run_count: int,
    attempt_id: str | None,
    profile: dict[str, Any] | None,
    has_profile: bool,
    include_detail: bool,
) -> dict[str, Any]:
    """Assemble a Candidate Profile resource dict from a joined SQLite row."""
    display_name = row["profile_name"] or Path(row["original_filename"]).stem or "Unnamed profile"
    succeeded = row["creation_status"] == "succeeded"
    active = row["lifecycle"] == "active"
    return {
        "profile_id": row["candidate_profile_id"],
        "profile_name": row["profile_name"],
        "display_name": display_name,
        "original_filename": row["original_filename"],
        "creation": {
            "attempt_id": attempt_id,
            "source_format": Path(row["original_filename"]).suffix.lstrip(".").upper() or "YAML",
            "method": "staged-hybrid" if attempt_id else "legacy",
        },
        "creation_status": row["creation_status"],
        "lifecycle": row["lifecycle"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "archived_at": row["archived_at"],
        "profile_revision_id": row["profile_revision_id"],
        "failure": (
            {"code": row["failure_code"], "message": row["failure_message"]}
            if row["failure_code"]
            else None
        ),
        "related_run_count": related_run_count,
        "capabilities": {
            "inspect": True,
            "archive": succeeded and active,
            "restore": succeeded and not active,
            "delete": succeeded and not active and related_run_count == 0,
            "use_for_run": succeeded and active and has_profile,
        },
        "revision": row["revision"],
        "overview": profile if include_detail else None,
        "input": (
            {
                "original_filename": row["original_filename"],
                "checksum": row["input_checksum"],
                "byte_length": row["byte_length"],
                "media_type": row["media_type"],
            }
            if include_detail
            else None
        ),
        "profile": (
            {
                "profile_revision_id": row["profile_revision_id"],
                "revision": int(row["profile_revision"]),
                "checksum": row["profile_checksum"],
                "schema_version": row["schema_revision"],
                "canonical": profile,
            }
            if include_detail and profile is not None
            else None
        ),
    }


def _candidate_profile_resource(
    conn: sqlite3.Connection,
    profile_id: str,
    *,
    include_detail: bool = True,
) -> dict[str, Any] | None:
    """Build a Candidate Profile API resource, omitting large payloads when ``include_detail`` is false."""
    conn.row_factory = sqlite3.Row
    revision_columns = (
        "pr.profile_json, pr.checksum AS profile_checksum, pr.schema_revision"
        if include_detail
        else """
            CASE
                WHEN pr.profile_json IS NOT NULL
                 AND trim(pr.profile_json) != ''
                 AND lower(trim(pr.profile_json)) != 'null'
                THEN 1
                ELSE 0
            END AS has_profile
        """
    )
    row = conn.execute(
        f"""
        SELECT cp.*, pr.profile_revision_id, pr.revision AS profile_revision,
               {revision_columns}
        FROM candidate_profiles AS cp
        LEFT JOIN candidate_profile_revisions AS pr
          ON pr.candidate_profile_id = cp.candidate_profile_id
               AND pr.revision = cp.revision
        WHERE cp.candidate_profile_id = ?
        """,
        (profile_id,),
    ).fetchone()
    if row is None:
        return None
    profile = (
        (json.loads(row["profile_json"]) if row["profile_json"] else None)
        if include_detail
        else None
    )
    has_profile = profile is not None if include_detail else bool(row["has_profile"])
    related_run_count = int(
        conn.execute(
            """SELECT COUNT(*) FROM run_inputs WHERE candidate_profile_id=?
               OR candidate_profile_revision_id IN (
                   SELECT profile_revision_id FROM candidate_profile_revisions
                   WHERE candidate_profile_id=?
               )""",
            (profile_id, profile_id),
        ).fetchone()[0]
    )
    attempt_row = conn.execute(
        "SELECT attempt_id FROM candidate_profile_creation_attempts WHERE profile_id=?",
        (profile_id,),
    ).fetchone()
    attempt_id = str(attempt_row[0]) if attempt_row is not None else None
    return _build_candidate_profile_resource_dict(
        row,
        related_run_count=related_run_count,
        attempt_id=attempt_id,
        profile=profile,
        has_profile=has_profile,
        include_detail=include_detail,
    )


def create_candidate_profile_attempt(
    *,
    profile_bytes: bytes,
    original_filename: str,
    profile_name: str | None,
    media_type: str = "application/yaml",
    database_path: Path | None = None,
) -> dict[str, Any]:
    safe_filename = Path(str(original_filename or "").replace("\\", "/")).name
    if not safe_filename.lower().endswith(".yaml"):
        raise ValueError("profile_file_type_invalid")
    if not profile_bytes:
        raise ValueError("profile_file_empty")
    if len(profile_bytes) > _CANDIDATE_PROFILE_MAX_BYTES:
        raise ValueError("profile_file_too_large")
    normalized_name = str(profile_name or "").strip() or None
    if normalized_name is not None and len(normalized_name) > 120:
        raise ValueError("profile_name_too_long")

    profile_id = f"profile-{uuid.uuid4().hex}"
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    input_checksum = hashlib.sha256(profile_bytes).hexdigest()
    failure_code: str | None = None
    failure_message: str | None = None
    profile: dict[str, Any] | None = None
    try:
        raw_text = profile_bytes.decode("utf-8")
        from fitcv.candidate import load_profile_text

        profile = load_profile_text(raw_text, format_hint="yaml")
    except UnicodeDecodeError:
        failure_code, failure_message = "invalid_utf8", "Profile file must use UTF-8 encoding."
    except ValueError as exc:
        failure_code = "invalid_yaml" if "Invalid YAML" in str(exc) else "invalid_profile"
        failure_message = "Profile YAML is invalid." if failure_code == "invalid_yaml" else "Candidate profile validation failed."
    except Exception:
        failure_code = "profile_processing_failed"
        failure_message = "Candidate profile could not be processed."

    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO candidate_profiles (
                candidate_profile_id, profile_name, original_filename, media_type, byte_length,
                input_checksum, creation_status, lifecycle, failure_code, failure_message,
                is_default, sort_order, created_at, updated_at, archived_at, revision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, 0, 0, ?, ?, NULL, 1)
            """,
            (
                profile_id,
                normalized_name,
                safe_filename,
                media_type,
                len(profile_bytes),
                input_checksum,
                "succeeded" if profile is not None else "failed",
                failure_code,
                failure_message,
                now,
                now,
            ),
        )
        if profile is not None:
            profile_json = json.dumps(profile, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO candidate_profile_revisions (
                    profile_revision_id, candidate_profile_id, revision, profile_json,
                    checksum, schema_revision, created_at
                ) VALUES (?, ?, 1, ?, ?, 'candidate-profile.v1', ?)
                """,
                (
                    f"profile-revision-{uuid.uuid4().hex}",
                    profile_id,
                    profile_json,
                    hashlib.sha256(profile_json.encode("utf-8")).hexdigest(),
                    now,
                ),
            )
        conn.commit()
        resource = _candidate_profile_resource(conn, profile_id)
    assert resource is not None
    return resource


def get_candidate_profile_detail(
    profile_id: str, *, database_path: Path | None = None
) -> dict[str, Any] | None:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        return _candidate_profile_resource(conn, profile_id)


def query_candidate_profiles(
    *,
    view: str = "active",
    status: str | None = None,
    search: str = "",
    page: int = 1,
    page_size: int = 20,
    sort: str = "created_desc",
    database_path: Path | None = None,
) -> dict[str, Any]:
    if view not in {"active", "archived"}:
        raise ValueError("profile_view_invalid")
    if status not in {None, "succeeded", "failed"}:
        raise ValueError("profile_status_invalid")
    if page_size not in {10, 20, 50}:
        raise ValueError("page_size must be 10, 20, or 50")
    if sort != "created_desc":
        raise ValueError("profile_sort_invalid")
    path = database_path or Path(_local_sqlite_path())
    current_page = max(1, page)
    with _sqlite_connection(path, read_only=True) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        params: list[Any] = [view]
        where = ["cp.lifecycle = ?"]
        if status:
            where.append("cp.creation_status = ?")
            params.append(status)
        normalized_search = search.strip().casefold()
        if normalized_search:
            where.append(
                "lower(cp.candidate_profile_id || ' ' || coalesce(cp.profile_name, '') || ' ' || cp.original_filename) LIKE ?"
            )
            params.append(f"%{normalized_search}%")
        clause = " AND ".join(where)
        counts = conn.execute(
            f"""
            SELECT
                SUM(cp.lifecycle = 'active') AS active_count,
                SUM(cp.lifecycle = 'archived') AS archived_count,
                SUM(CASE WHEN {clause} THEN 1 ELSE 0 END) AS filtered_total
            FROM candidate_profiles AS cp
            """,
            params,
        ).fetchone()
        rows = conn.execute(
            f"""
            WITH page_profiles AS (
                SELECT cp.*
                FROM candidate_profiles AS cp
                WHERE {clause}
                ORDER BY cp.created_at DESC, cp.candidate_profile_id DESC
                LIMIT ? OFFSET ?
            ),
            related_run_pairs AS (
                SELECT ri.candidate_profile_id AS profile_id, ri.run_id
                FROM run_inputs AS ri
                WHERE ri.candidate_profile_id IN (SELECT candidate_profile_id FROM page_profiles)
                UNION
                SELECT all_pr.candidate_profile_id AS profile_id, ri.run_id
                FROM candidate_profile_revisions AS all_pr
                JOIN run_inputs AS ri
                  ON ri.candidate_profile_revision_id = all_pr.profile_revision_id
                WHERE all_pr.candidate_profile_id IN (SELECT candidate_profile_id FROM page_profiles)
            ),
            related_runs AS (
                SELECT profile_id, COUNT(*) AS related_run_count
                FROM related_run_pairs
                GROUP BY profile_id
            ),
            creation_attempts AS (
                SELECT profile_id, MIN(attempt_id) AS attempt_id
                FROM candidate_profile_creation_attempts
                WHERE profile_id IN (SELECT candidate_profile_id FROM page_profiles)
                GROUP BY profile_id
            )
            SELECT
                page_cp.*,
                pr.profile_revision_id,
                pr.revision AS profile_revision,
                CASE
                    WHEN pr.profile_json IS NOT NULL
                     AND trim(pr.profile_json) != ''
                     AND lower(trim(pr.profile_json)) != 'null'
                    THEN 1
                    ELSE 0
                END AS has_profile,
                COALESCE(rr.related_run_count, 0) AS related_run_count,
                ca.attempt_id AS attempt_id
            FROM page_profiles AS page_cp
            LEFT JOIN candidate_profile_revisions AS pr
              ON pr.candidate_profile_id = page_cp.candidate_profile_id
             AND pr.revision = page_cp.revision
            LEFT JOIN related_runs AS rr
              ON rr.profile_id = page_cp.candidate_profile_id
            LEFT JOIN creation_attempts AS ca
              ON ca.profile_id = page_cp.candidate_profile_id
            ORDER BY page_cp.created_at DESC, page_cp.candidate_profile_id DESC
            """,
            (*params, page_size, (current_page - 1) * page_size),
        ).fetchall()
        items = [
            _build_candidate_profile_resource_dict(
                row,
                related_run_count=int(row["related_run_count"] or 0),
                attempt_id=str(row["attempt_id"]) if row["attempt_id"] is not None else None,
                profile=None,
                has_profile=bool(row["has_profile"]),
                include_detail=False,
            )
            for row in rows
        ]
    return {
        "items": items,
        "total": int(counts["filtered_total"] or 0) if counts is not None else 0,
        "active_count": int(counts["active_count"] or 0) if counts is not None else 0,
        "archived_count": int(counts["archived_count"] or 0) if counts is not None else 0,
        "page": current_page,
        "page_size": page_size,
    }


def transition_candidate_profile_lifecycle(
    profile_id: str,
    *,
    lifecycle: str,
    expected_revision: int,
    database_path: Path | None = None,
) -> dict[str, Any]:
    if lifecycle not in {"active", "archived"}:
        raise ValueError("profile_lifecycle_invalid")
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT creation_status, lifecycle, revision FROM candidate_profiles WHERE candidate_profile_id = ?",
                (profile_id,),
            ).fetchone()
            if row is None:
                raise ValueError("profile_not_found")
            if int(row["revision"]) != expected_revision:
                raise ValueError("revision_conflict")
            if row["creation_status"] != "succeeded":
                raise ValueError("profile_transition_unavailable")
            if row["lifecycle"] != lifecycle:
                current_revision = int(row["revision"])
                revision = conn.execute(
                    """SELECT profile_json, checksum, schema_revision
                       FROM candidate_profile_revisions
                       WHERE candidate_profile_id=? AND revision=?""",
                    (profile_id, current_revision),
                ).fetchone()
                if revision is None:
                    raise ValueError("candidate_profile_revision_missing")
                now = datetime.datetime.now(datetime.timezone.utc).isoformat()
                conn.execute(
                    """INSERT INTO candidate_profile_revisions (
                           profile_revision_id, candidate_profile_id, revision,
                           profile_json, checksum, schema_revision, created_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        f"profile_revision_{uuid.uuid4().hex}",
                        profile_id,
                        current_revision + 1,
                        revision["profile_json"],
                        revision["checksum"],
                        revision["schema_revision"],
                        now,
                    ),
                )
                conn.execute(
                    """UPDATE candidate_profiles
                       SET lifecycle = ?, archived_at = ?, updated_at = ?, revision = ?
                       WHERE candidate_profile_id = ? AND revision = ?""",
                    (
                        lifecycle,
                        now if lifecycle == "archived" else None,
                        now,
                        current_revision + 1,
                        profile_id,
                        current_revision,
                    ),
                )
                if conn.execute("SELECT changes()").fetchone()[0] != 1:
                    raise ValueError("revision_conflict")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        resource = _candidate_profile_resource(conn, profile_id)
    assert resource is not None
    return resource


def delete_candidate_profile(
    profile_id: str,
    *,
    expected_revision: int,
    idempotency_key: str,
    database_path: Path | None = None,
) -> dict[str, Any]:
    scope = f"candidate_profile:{profile_id}:delete"
    request_fingerprint = _candidate_profile_request_fingerprint(
        {"expected_revision": expected_revision}
    )
    path = database_path or Path(_local_sqlite_path())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            replay = _candidate_profile_idempotent_replay(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                conn.rollback()
                return replay
            profile = conn.execute(
                """SELECT creation_status, lifecycle, revision FROM candidate_profiles
                   WHERE candidate_profile_id=?""",
                (profile_id,),
            ).fetchone()
            if profile is None:
                raise ValueError("profile_not_found")
            if int(profile["revision"]) != expected_revision:
                raise ValueError("candidate_profile_revision_conflict")
            if profile["creation_status"] != "succeeded" or profile["lifecycle"] != "archived":
                raise ValueError("candidate_profile_delete_requires_archive")
            if conn.execute(
                """SELECT 1 FROM run_inputs WHERE candidate_profile_id=?
                   OR candidate_profile_revision_id IN (
                       SELECT profile_revision_id FROM candidate_profile_revisions
                       WHERE candidate_profile_id=?
                   ) LIMIT 1""",
                (profile_id, profile_id),
            ).fetchone() is not None:
                raise ValueError("candidate_profile_delete_referenced")
            conn.execute("DELETE FROM candidate_profile_creation_attempts WHERE profile_id=?", (profile_id,))
            conn.execute("DELETE FROM candidate_profile_revisions WHERE candidate_profile_id=?", (profile_id,))
            conn.execute("DELETE FROM candidate_profiles WHERE candidate_profile_id=?", (profile_id,))
            response = {"profile_id": profile_id, "deleted": True}
            _record_candidate_profile_idempotent_result(
                conn,
                scope=scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                response=response,
                now=now,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return response




def update_candidate_profile(
    profile_id: str,
    *,
    canonical: dict[str, Any],
    expected_revision: int,
    idempotency_key: str,
    profile_name: str | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    errors = validate_candidate_profile_v2(canonical)
    if errors:
        raise ValueError("candidate_profile_validation_failed")
    scope = f"candidate_profile:{profile_id}:update"
    request_fingerprint = _candidate_profile_request_fingerprint(
        {"canonical": canonical, "expected_revision": expected_revision, "profile_name": profile_name}
    )
    path = database_path or Path(_local_sqlite_path())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            replay = _candidate_profile_idempotent_replay(
                conn, scope=scope, idempotency_key=idempotency_key, request_fingerprint=request_fingerprint
            )
            if replay is not None:
                conn.rollback()
                return replay
            row = conn.execute(
                "SELECT creation_status, lifecycle, revision, profile_name FROM candidate_profiles WHERE candidate_profile_id=?",
                (profile_id,),
            ).fetchone()
            if row is None:
                raise ValueError("profile_not_found")
            if int(row["revision"]) != expected_revision:
                raise ValueError("candidate_profile_revision_conflict")
            if row["creation_status"] != "succeeded":
                raise ValueError("candidate_profile_update_unavailable")
            if row["lifecycle"] != "active":
                raise ValueError("candidate_profile_archived")
            next_revision = expected_revision + 1
            revision_id = f"profile_revision_{uuid.uuid4().hex}"
            checksum = canonical_candidate_checksum(canonical)
            conn.execute(
                """INSERT INTO candidate_profile_revisions (
                    profile_revision_id, candidate_profile_id, revision, profile_json,
                    checksum, schema_revision, created_at
                ) VALUES (?, ?, ?, ?, ?, 'candidate-profile.v2', ?)""",
                (
                    revision_id, profile_id, next_revision,
                    json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    checksum, now,
                ),
            )
            conn.execute(
                """UPDATE candidate_profiles
                   SET profile_name=COALESCE(?, profile_name), updated_at=?, revision=?
                   WHERE candidate_profile_id=? AND lifecycle='active' AND creation_status='succeeded' AND revision=?""",
                (profile_name.strip() if profile_name and profile_name.strip() else None, now, next_revision, profile_id, expected_revision),
            )
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                raise ValueError("candidate_profile_revision_conflict")
            response = _candidate_profile_resource(conn, profile_id)
            assert response is not None
            _record_candidate_profile_idempotent_result(
                conn, scope=scope, idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint, response=response, now=now,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return response


def query_candidate_profile_runs(
    profile_id: str,
    *,
    page: int = 1,
    page_size: int = 20,
    database_path: Path | None = None,
) -> dict[str, Any]:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        total = int(
            conn.execute(
                """SELECT COUNT(*) FROM run_inputs WHERE candidate_profile_id=?
                   OR candidate_profile_revision_id IN (
                       SELECT profile_revision_id FROM candidate_profile_revisions
                       WHERE candidate_profile_id=?
                   )""",
                (profile_id, profile_id),
            ).fetchone()[0]
        )
        rows = conn.execute(
            """
            SELECT r.run_id, r.run_name, r.backend_status, r.created_at
            FROM run_inputs AS i
            JOIN pipeline_runs AS r ON r.run_id = i.run_id
            WHERE i.candidate_profile_id = ?
               OR i.candidate_profile_revision_id IN (
                   SELECT profile_revision_id FROM candidate_profile_revisions
                   WHERE candidate_profile_id=?
               )
            ORDER BY r.created_at DESC, r.run_id DESC
            LIMIT ? OFFSET ?
            """,
            (profile_id, profile_id, page_size, (max(1, page) - 1) * page_size),
        ).fetchall()
    return {"items": [dict(row) for row in rows], "total": total, "page": max(1, page), "page_size": page_size}


def list_startup_warnings(*, database_path: Path | None = None) -> list[dict[str, str]]:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        rows = conn.execute(
            "SELECT code, message, action, created_at FROM startup_warnings ORDER BY code"
        ).fetchall()
    return [
        {"code": row[0], "message": row[1], "action": row[2], "created_at": row[3]}
        for row in rows
    ]


def _is_sqlite_malformed_error(exc: BaseException) -> bool:
    return "database disk image is malformed" in str(exc).strip().lower()

def _sqlite_auto_rotate_enabled() -> bool:
    return str(os.environ.get("FITCV_CP_SQLITE_AUTO_ROTATE_ON_MALFORMED") or "").strip().lower() in {"1", "true", "yes"}


def _rotate_corrupt_sqlite_artifacts(db_path: Path) -> None:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        if not candidate.exists():
            continue
        rotated = candidate.with_name(f"{candidate.name}.corrupt.{stamp}")
        try:
            candidate.replace(rotated)
        except OSError as exc:
            logger.warning("sqlite recovery rotate failed [%s]: %s", candidate, exc)
        else:
            logger.warning("sqlite recovery rotated corrupt artifact: %s", candidate)


@contextmanager
def _sqlite_connection(db_path: Path, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
    if not read_only:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn: sqlite3.Connection | None = None
    for attempt in range(_SQLITE_OPEN_RETRY_ATTEMPTS):
        try:
            if read_only:
                if not db_path.exists():
                    raise FileNotFoundError(db_path)
                uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
                conn = sqlite3.connect(uri, timeout=30, uri=True)
                conn.execute("PRAGMA busy_timeout=30000;")
                conn.execute("PRAGMA foreign_keys=ON;")
            else:
                conn = sqlite3.connect(db_path, timeout=30)
                _configure_sqlite_connection(conn)
            break
        except sqlite3.OperationalError as exc:
            if (
                (_is_transient_sqlite_open_error(exc) or _is_sqlite_lock_error(exc))
                and attempt < (_SQLITE_OPEN_RETRY_ATTEMPTS - 1)
            ):
                if conn is not None:
                    conn.close()
                    conn = None
                time.sleep(_SQLITE_OPEN_RETRY_DELAY_SECONDS)
                continue
            raise
        except sqlite3.DatabaseError as exc:
            if attempt == 0 and _is_sqlite_malformed_error(exc) and _sqlite_auto_rotate_enabled():
                logger.warning("sqlite malformed DB detected; rotating artifacts for recovery: %s", db_path)
                _rotate_corrupt_sqlite_artifacts(db_path)
                continue
            raise
    if conn is None:
        raise RuntimeError(f"failed to open sqlite connection: {db_path}")
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def open_readonly_snapshot(database_path: Path) -> Iterator[sqlite3.Connection]:
    """Open checkpointed SQLite path in one read-only transaction."""
    path = Path(database_path).resolve()
    sidecars = (Path(f"{path}-wal"), Path(f"{path}-shm"))
    if any(candidate.exists() for candidate in sidecars):
        raise RuntimeError("readonly_snapshot_requires_checkpointed_database")
    before = {
        candidate: hashlib.sha256(candidate.read_bytes()).digest()
        for candidate in (path, *sidecars)
        if candidate.exists()
    }
    if path not in before:
        raise FileNotFoundError(path)
    uri = f"file:{quote(path.as_posix(), safe='/:')}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, timeout=30, uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            conn.rollback()
    finally:
        conn.close()
        after = {
            candidate: hashlib.sha256(candidate.read_bytes()).digest()
            for candidate in (path, *sidecars)
            if candidate.exists()
        }
        if before != after:
            raise RuntimeError("readonly_snapshot_source_changed")


@contextmanager
def _provider_store_connection(
    database_path: Path | None = None, *, write: bool = False
) -> Iterator[sqlite3.Connection]:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path, read_only=not write) as conn:
        if write:
            _require_control_plane_schema(conn)
        else:
            _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        yield conn

@contextmanager
def _scan_store_connection(
    database_path: Path | None = None, *, write: bool = False
) -> Iterator[sqlite3.Connection]:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path, read_only=not write) as conn:
        if write:
            _require_control_plane_schema(conn)
        else:
            _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        yield conn

def _scan_resource(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    input_row = conn.execute("SELECT * FROM scan_inputs WHERE scan_id = ?", (row["scan_id"],)).fetchone()
    output_row = conn.execute("SELECT * FROM scan_outputs WHERE scan_id = ?", (row["scan_id"],)).fetchone()
    referenced_count = int(conn.execute("SELECT COUNT(*) FROM run_scan_inputs WHERE scan_id = ?", (row["scan_id"],)).fetchone()[0])
    integrity_valid = False
    output_manifest = None
    if output_row is not None:
        raw = str(output_row["output_json"]).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        try:
            canonical = canonicalize_jobs(json.loads(str(output_row["output_json"])))
        except (TypeError, ValueError, json.JSONDecodeError):
            canonical = None
        integrity_valid = bool(
            canonical is not None
            and canonical.json_text == str(output_row["output_json"])
            and digest == str(output_row["sha256"])
            and len(raw) == int(output_row["byte_length"])
            and len(canonical.jobs) == int(output_row["record_count"])
        )
        output_manifest = {
            "sha256": str(output_row["sha256"]),
            "byte_length": int(output_row["byte_length"]),
            "record_count": int(output_row["record_count"]),
        }
    capabilities = derive_scan_capabilities(
        execution_status=str(row["execution_status"]),
        lifecycle=str(row["lifecycle"]),
        output_manifest_exists=output_row is not None,
        output_integrity_valid=integrity_valid,
        output_record_count=int(output_row["record_count"]) if output_row is not None else None,
        cancellation_requested=row["cancel_requested_at"] is not None,
        referenced_by_run=referenced_count > 0,
    ).model_dump()
    try:
        logical_input = json.loads(str(input_row["input_json"])) if input_row is not None else {}
        companies = json.loads(str(input_row["company_snapshots_json"])) if input_row is not None else []
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("scan_snapshot_integrity_failed") from exc
    if not isinstance(logical_input, dict) or not isinstance(companies, list) or any(
        not isinstance(company, dict) for company in companies
    ):
        raise ValueError("scan_snapshot_integrity_failed")
    return {
        "scan_id": str(row["scan_id"]),
        "scan_name": str(row["scan_name"]),
        "execution_status": str(row["execution_status"]),
        "lifecycle": str(row["lifecycle"]),
        "row_revision": int(row["row_revision"]),
        "created_at": str(row["created_at"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "archived_at": row["archived_at"],
        "cancel_requested_at": row["cancel_requested_at"],
        "queue_job_id": row["queue_job_id"],
        "heartbeat_at": row["heartbeat_at"],
        "recovery_state": row["recovery_state"],
        "rerun_of_scan_id": row["rerun_of_scan_id"],
        "failure_code": row["failure_code"],
        "failure_message": row["failure_message"],
        "progress_completed": int(row["progress_completed"]),
        "progress_total": int(row["progress_total"]),
        "company_count": len(companies),
        "company_snapshots": companies,
        "input": logical_input,
        "publication_cutoff": input_row["publication_cutoff"] if input_row is not None else None,
        "output_record_count": int(output_row["record_count"]) if output_row is not None else None,
        "output_integrity_valid": integrity_valid,
        "output_manifest": output_manifest,
        "referenced_by_run": referenced_count > 0,
        "warnings": [],
        "capabilities": capabilities,
    }

def query_tracked_companies(
    *, search: str = "", page: int = 1, page_size: int = 20, database_path: Path | None = None
) -> dict[str, Any]:
    if page_size not in {10, 20, 50, 100}:
        raise ValueError("page_size_invalid")
    needle = f"%{search.strip()}%"
    where = "WHERE is_active = 1"
    params: list[Any] = []
    if search.strip():
        where += " AND (company_name LIKE ? COLLATE NOCASE OR provider_id LIKE ? COLLATE NOCASE OR careers_url LIKE ? COLLATE NOCASE)"
        params.extend([needle, needle, needle])
    with _scan_store_connection(database_path) as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM tracked_companies {where}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM tracked_companies {where} ORDER BY company_name COLLATE NOCASE, company_id LIMIT ? OFFSET ?",
            (*params, page_size, (max(1, page) - 1) * page_size),
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                config = json.loads(str(item.pop("provider_config_json") or "{}"))
                validate_trusted_provider_config(config)
            except (JobSourceError, IndexError, TypeError, ValueError, json.JSONDecodeError):
                item["provider_config_error"] = "provider_config_invalid"
            items.append(item)
        return {"items": items, "total": total}


def query_company_catalog(
    *, search: str = "", provider_id: str = "", page: int = 1, page_size: int = 20,
    database_path: Path | None = None,
) -> dict[str, Any]:
    if page < 1 or page_size not in {10, 20, 50, 100}:
        raise ValueError("catalog_pagination_invalid")
    needle = search.strip().casefold()
    provider_filter = provider_id.strip().casefold()
    records = [record.as_dict() for record in BUNDLED_COMPANY_CATALOG]
    for record in records:
        record.pop("provider_config", None)
    records = [
        record for record in records
        if (not provider_filter or record["provider_id"].casefold() == provider_filter)
        and (not needle or needle in f"{record['company_name']} {record['provider_id']} {record['careers_url']}".casefold())
    ]
    with _scan_store_connection(database_path) as conn:
        tracked = {
            (str(row["catalog_source"]), str(row["catalog_id"])): str(row["company_id"])
            for row in conn.execute(
                "SELECT catalog_source, catalog_id, company_id FROM tracked_companies "
                "WHERE catalog_source IS NOT NULL AND catalog_id IS NOT NULL"
            )
        }
    for record in records:
        key = (str(record["catalog_source"]), str(record["catalog_id"]))
        record["is_tracked"] = key in tracked
        record["tracked_company_id"] = tracked.get(key)
    offset = (page - 1) * page_size
    return {"items": records[offset:offset + page_size], "total": len(records), "page": page, "page_size": page_size}

def _tracked_company_resource(row: sqlite3.Row) -> dict[str, Any]:
    return {
        key: row[key]
        for key in (
            "company_id", "company_name", "careers_url", "provider_id", "provider_label",
            "catalog_id", "catalog_source", "catalog_revision",
            "row_revision", "created_at", "updated_at",
        )
    }

def track_company_from_catalog(
    *, catalog_id: str, idempotency_key: str, request_fingerprint: str,
) -> dict[str, Any]:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        try:
            _require_control_plane_schema(conn)
        except ValueError as exc:
            raise ValueError("provider_config_invalid") from exc
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            try:
                records = validate_catalog(tuple(record.as_dict() for record in BUNDLED_COMPANY_CATALOG))
            except (JobSourceError, TypeError, ValueError) as exc:
                raise ValueError("provider_config_invalid") from exc
            matches = [record for record in records if record.catalog_id == catalog_id]
            if not matches:
                raise ValueError("company_catalog_not_found")
            catalog = matches[0]
            if catalog.discovery_only:
                raise ValueError("company_catalog_discovery_only")

            action = conn.execute(
                "SELECT * FROM idempotent_actions WHERE action_scope=? AND idempotency_key=?",
                ("company-catalog:track", idempotency_key),
            ).fetchone()
            if action is not None:
                if str(action["request_fingerprint"]) != request_fingerprint:
                    raise ValueError("idempotency_conflict")
                if str(action["status"]) != "succeeded":
                    raise ValueError("idempotency_in_progress")
                try:
                    stored = json.loads(str(action["response_json"]))
                    resource = stored["data"]
                    company_id = str(resource["company_id"])
                except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise RuntimeError("tracked_company_persistence_failed") from exc
                if conn.execute(
                    "SELECT 1 FROM tracked_companies WHERE company_id=?", (company_id,)
                ).fetchone() is None:
                    raise RuntimeError("tracked_company_persistence_failed")
                conn.rollback()
                return {"resource": resource, "created": False}

            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            action_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO idempotent_actions (
                    action_id, action_scope, idempotency_key, request_fingerprint,
                    status, created_at, updated_at
                ) VALUES (?, 'company-catalog:track', ?, ?, 'queued', ?, ?)
                """,
                (action_id, idempotency_key, request_fingerprint, now, now),
            )

            existing = conn.execute(
                "SELECT * FROM tracked_companies WHERE catalog_source=? AND catalog_id=?",
                (catalog.catalog_source, catalog.catalog_id),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["company_name"]) != catalog.company_name
                    or str(existing["careers_url"]).rstrip("/") != catalog.careers_url
                    or str(existing["provider_id"]) != catalog.provider_id
                ):
                    raise ValueError("catalog_company_already_tracked")
                raw_config = json.loads(str(existing["provider_config_json"] or "{}"))
                validate_trusted_provider_config(raw_config)
                resource = _tracked_company_resource({**dict(existing), "provider_config": raw_config})
                response = {"data": resource}
                conn.execute(
                    "UPDATE idempotent_actions SET status='succeeded', response_json=?, updated_at=? WHERE action_id=?",
                    (json.dumps(response, sort_keys=True), now, action_id),
                )
                conn.commit()
                return {"resource": resource, "created": False}

            provider_config = dict(validate_trusted_provider_config(catalog.provider_config or {}))
            company_id = f"company-{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO tracked_companies (
                    company_id, company_name, careers_url, provider_id, provider_label,
                    provider_config_json, catalog_id, catalog_source, catalog_revision,
                    is_active, is_scannable, row_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, 1, ?, ?)
                """,
                (
                    company_id, catalog.company_name, catalog.careers_url, catalog.provider_id,
                    catalog.provider_label, json.dumps(provider_config, ensure_ascii=False, separators=(",", ":")),
                    catalog.catalog_id, catalog.catalog_source, catalog.catalog_revision, now, now,
                ),
            )
            row = conn.execute("SELECT * FROM tracked_companies WHERE company_id=?", (company_id,)).fetchone()
            if row is None:
                raise RuntimeError("tracked_company_persistence_failed")
            resource = _tracked_company_resource({**dict(row), "provider_config": dict(provider_config)})
            response = {"data": resource}
            conn.execute(
                "UPDATE idempotent_actions SET status='succeeded', response_json=?, updated_at=? WHERE action_id=?",
                (json.dumps(response, sort_keys=True), now, action_id),
            )
            conn.commit()
            return {"resource": resource, "created": True}
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise

def get_scan_queue_job_id(scan_id: str, *, database_path: Path | None = None) -> str | None:
    with _scan_store_connection(database_path) as conn:
        row = conn.execute(
            "SELECT queue_job_id FROM scans WHERE scan_id = ?", (scan_id,)
        ).fetchone()
    return str(row[0]) if row is not None and row[0] else None

def bind_scan_queue_job(
    scan_id: str, queue_job_id: str, *, database_path: Path | None = None
) -> bool:
    normalized_job_id = str(queue_job_id or "").strip()
    if not normalized_job_id:
        raise ValueError("scan_queue_job_id_required")
    with _scan_store_connection(database_path, write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT queue_job_id FROM scans WHERE scan_id = ?", (scan_id,)
            ).fetchone()
            if row is None:
                raise ValueError("scan_not_found")
            existing = str(row[0] or "").strip()
            if existing and existing != normalized_job_id:
                raise ValueError("scan_queue_binding_conflict")
            if existing == normalized_job_id:
                conn.commit()
                return False
            cursor = conn.execute(
                """
                UPDATE scans
                SET queue_job_id=?, recovery_state='enqueued', row_revision=row_revision+1
                WHERE scan_id=? AND (queue_job_id IS NULL OR queue_job_id=?)
                """,
                (normalized_job_id, scan_id, normalized_job_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return cursor.rowcount == 1

def get_scan_claim_id(scan_id: str, *, database_path: Path | None = None) -> str | None:
    with _scan_store_connection(database_path) as conn:
        row = conn.execute(
            "SELECT claim_id FROM scans WHERE scan_id = ?", (scan_id,)
        ).fetchone()
    return str(row[0]) if row is not None and row[0] else None

def create_tracked_company(
    *, company_name: str, careers_url: str, provider_id: str, provider_label: str | None = None,
    database_path: Path | None = None, **_extra: Any,
) -> dict[str, Any]:
    provider_config = _extra.get("provider_config")
    catalog_id = _extra.get("catalog_id")
    catalog_source = _extra.get("catalog_source")
    catalog_revision = _extra.get("catalog_revision")
    if catalog_id is None and (catalog_source is not None or catalog_revision is not None):
        raise ValueError("catalog_provenance_invalid")
    if catalog_id is not None:
        catalog_matches = [record for record in BUNDLED_COMPANY_CATALOG if record.catalog_id == catalog_id]
        if len(catalog_matches) != 1:
            raise ValueError("catalog_company_not_found")
        catalog = catalog_matches[0]
        if catalog.discovery_only:
            raise ValueError("catalog_company_discovery_only")
        supplied_config = provider_config if provider_config is not None else build_trusted_provider_config(
            provider_id=provider_id, careers_url=careers_url
        )
        if (
            company_name.strip() != catalog.company_name
            or careers_url.strip().rstrip("/") != catalog.careers_url
            or provider_id.strip() != catalog.provider_id
            or dict(supplied_config) != dict(catalog.provider_config or {})
        ):
            raise ValueError("catalog_company_identity_conflict")
        catalog_source = catalog.catalog_source
        catalog_revision = catalog.catalog_revision
    if provider_config is None:
        try:
            provider_config = build_trusted_provider_config(
                provider_id=provider_id, careers_url=careers_url
            )
        except (JobSourceError, TypeError, ValueError) as exc:
            raise ValueError("provider_config_invalid") from exc
    try:
        provider_config = validate_trusted_provider_config(provider_config)
        derived_config = build_trusted_provider_config(
            provider_id=provider_id, careers_url=careers_url
        )
        if dict(provider_config) != derived_config:
            raise ValueError("provider_config_mismatch")
    except (JobSourceError, IndexError, TypeError, ValueError) as exc:
        raise ValueError("provider_config_invalid") from exc
    provider_config_json = json.dumps(provider_config, ensure_ascii=False, separators=(",", ":"))
    company_id = f"company-{uuid.uuid4().hex[:12]}"
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    try:
        with _scan_store_connection(database_path, write=True) as conn:
            conn.execute(
                """
                INSERT INTO tracked_companies (
                    company_id, company_name, careers_url, provider_id, provider_label,
                    provider_config_json, catalog_id, catalog_source, catalog_revision,
                    is_active, is_scannable, row_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, 1, ?, ?)
                """,
                (company_id, company_name.strip(), careers_url.strip(), provider_id.strip(), provider_label,
                 provider_config_json, catalog_id, catalog_source, catalog_revision, now, now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM tracked_companies WHERE company_id = ?", (company_id,)).fetchone()
    except sqlite3.IntegrityError as exc:
        if "careers_url" in str(exc).lower() or "unique" in str(exc).lower():
            raise ValueError("tracked_company_url_conflict") from exc
        raise
    result = dict(row)
    result["provider_config"] = json.loads(result.pop("provider_config_json"))
    return result


def _build_company_snapshot(row: sqlite3.Row) -> dict[str, Any]:
    raw_config = str(row["provider_config_json"] or "{}")
    try:
        config = json.loads(raw_config)
        if not isinstance(config, dict):
            raise ValueError("provider_config_not_object")
        if not config:
            config = build_trusted_provider_config(
                provider_id=str(row["provider_id"]), careers_url=str(row["careers_url"])
            )
        validate_trusted_provider_config(config)
    except (JobSourceError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("tracked_company_provider_config_invalid") from exc
    return {
        "snapshot_schema_version": "scan-company.v2",
        "company_id": str(row["company_id"]),
        "company_name": str(row["company_name"]),
        "careers_url": str(row["careers_url"]),
        "provider_id": str(row["provider_id"]),
        "provider_label": row["provider_label"],
        "provider_config": json.loads(json.dumps(config, ensure_ascii=False, separators=(",", ":"))),
        "catalog_id": row["catalog_id"],
        "catalog_source": row["catalog_source"],
        "catalog_revision": row["catalog_revision"],
        "tracked_company_row_revision": int(row["row_revision"]),
    }

def create_scan(
    *, request: dict[str, Any], rerun_of_scan_id: str | None = None,
    idempotency_action_id: str | None = None, database_path: Path | None = None,
) -> dict[str, Any]:
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            if idempotency_action_id:
                action = conn.execute("SELECT * FROM idempotent_actions WHERE action_id = ?", (idempotency_action_id,)).fetchone()
                if action is None:
                    raise ValueError("idempotency_action_not_found")
                response = json.loads(action["response_json"]) if action["response_json"] else None
                if isinstance(response, dict) and response.get("scan_id"):
                    existing = conn.execute("SELECT * FROM scans WHERE scan_id = ?", (response["scan_id"],)).fetchone()
                    if existing is not None:
                        conn.rollback()
                        return _scan_resource(conn, existing)
            company_ids = list(request.get("company_ids") or [])
            placeholders = ",".join("?" for _ in company_ids)
            rows = conn.execute(
                f"SELECT * FROM tracked_companies WHERE company_id IN ({placeholders}) AND is_active = 1 AND is_scannable = 1",
                company_ids,
            ).fetchall() if company_ids else []
            by_id = {str(row["company_id"]): row for row in rows}
            if len(by_id) != len(company_ids):
                raise ValueError("tracked_company_unavailable")
            companies = [_build_company_snapshot(by_id[company_id]) for company_id in company_ids]
            now_dt = datetime.datetime.now(datetime.timezone.utc)
            now = now_dt.isoformat()
            scan_id = f"scan-{uuid.uuid4().hex[:12]}"
            scan_name = str(request.get("scan_name") or f"Scan {scan_id[5:]}")
            cutoff = resolve_publication_cutoff(str(request.get("published_window") or "any"), now_dt)
            conn.execute(
                "INSERT INTO scans (scan_id, scan_name, execution_status, lifecycle, created_at, rerun_of_scan_id) VALUES (?, ?, 'queued', 'active', ?, ?)",
                (scan_id, scan_name, now, rerun_of_scan_id),
            )
            conn.execute(
                "INSERT INTO scan_inputs VALUES (?, ?, ?, ?, ?)",
                (scan_id, json.dumps(request, ensure_ascii=False, separators=(",", ":")), json.dumps(companies, ensure_ascii=False, separators=(",", ":")), cutoff.isoformat() if cutoff else None, now),
            )
            if idempotency_action_id:
                conn.execute(
                    "UPDATE idempotent_actions SET response_json = ?, updated_at = ? WHERE action_id = ?",
                    (json.dumps({"scan_id": scan_id}, separators=(",", ":")), now, idempotency_action_id),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    detail = get_scan_detail(scan_id, database_path=path)
    if detail is None:
        raise RuntimeError("scan_persistence_failed")
    return detail

def get_scan_detail(scan_id: str, *, database_path: Path | None = None) -> dict[str, Any] | None:
    with _scan_store_connection(database_path) as conn:
        row = conn.execute("SELECT * FROM scans WHERE scan_id = ?", (scan_id,)).fetchone()
        return _scan_resource(conn, row) if row is not None else None

def query_scans(
    *, lifecycle: str = "active", execution_status: str | None = None, usable_for_run: bool | None = None,
    search: str = "", page: int = 1, page_size: int = 20, date_range: str = "all",
    timezone: str | None = None, database_path: Path | None = None,
) -> dict[str, Any]:
    start = date_range_start(date_range, timezone)
    clauses = ["lifecycle = ?"]
    params: list[Any] = [lifecycle]
    if start is not None:
        clauses.append("created_at >= ?")
        params.append(start)
    with _scan_store_connection(database_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM scans WHERE {' AND '.join(clauses)} ORDER BY created_at DESC, scan_id DESC",
            params,
        ).fetchall()
        resources = [_scan_resource(conn, row) for row in rows]
    needle = search.strip().casefold()
    resources = [row for row in resources if (not execution_status or row["execution_status"] == execution_status) and (usable_for_run is None or row["capabilities"]["use_for_run"] is usable_for_run) and (not needle or needle in row["scan_id"].casefold() or needle in row["scan_name"].casefold())]
    return {"items": resources[(max(1, page) - 1) * page_size : max(1, page) * page_size], "total": len(resources)}

def request_scan_cancel(
    scan_id: str, *, expected_revision: int | None = None, database_path: Path | None = None
) -> dict[str, Any]:
    with _scan_store_connection(database_path, write=True) as conn:
        row = conn.execute("SELECT * FROM scans WHERE scan_id = ?", (scan_id,)).fetchone()
        if row is None:
            raise ValueError("scan_not_found")
        resource = _scan_resource(conn, row)
        if expected_revision is not None and expected_revision != resource["row_revision"]:
            raise ValueError("scan_revision_conflict")
        if not resource["capabilities"]["cancel"]:
            raise ValueError("scan_not_cancellable")
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        conn.execute("UPDATE scans SET execution_status='cancelling', cancel_requested_at=?, row_revision=row_revision+1 WHERE scan_id=?", (now, scan_id))
        conn.commit()
    return get_scan_detail(scan_id, database_path=database_path) or {}

def claim_scan_execution(scan_id: str, *, database_path: Path | None = None) -> bool:
    with _scan_store_connection(database_path, write=True) as conn:
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        claim_id = f"claim-{uuid.uuid4().hex}"
        conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = conn.execute(
                """
                UPDATE scans
                SET execution_status='running', started_at=?, claim_id=?, heartbeat_at=?, recovery_state='claimed', row_revision=row_revision+1
                WHERE scan_id=? AND execution_status='queued' AND lifecycle='active'
                """,
                (now, claim_id, now, scan_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return cursor.rowcount == 1

def update_scan_heartbeat(
    scan_id: str, *, claim_id: str, database_path: Path | None = None
) -> bool:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _scan_store_connection(database_path, write=True) as conn:
        cursor = conn.execute(
            "UPDATE scans SET heartbeat_at=? WHERE scan_id=? AND execution_status='running' AND claim_id=?",
            (now, scan_id, claim_id),
        )
        conn.commit()
        return cursor.rowcount == 1

def recover_stale_scan_execution(
    scan_id: str, *, stale_after_seconds: int = 300, database_path: Path | None = None
) -> bool:
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        seconds=max(1, int(stale_after_seconds))
    )
    with _scan_store_connection(database_path, write=True) as conn:
        cursor = conn.execute(
            """
            UPDATE scans
            SET execution_status='failed', failure_code='scan_stale_recovered',
                failure_message='Scan worker heartbeat expired.', finished_at=?,
                claim_id=NULL, heartbeat_at=NULL, recovery_state='stale_recovered',
                row_revision=row_revision+1
            WHERE scan_id=? AND execution_status='running'
              AND heartbeat_at IS NOT NULL AND heartbeat_at < ?
            """,
            (
                datetime.datetime.now(datetime.timezone.utc).isoformat(),
                scan_id,
                cutoff.isoformat(),
            ),
        )
        conn.commit()
    return cursor.rowcount == 1

def fail_scan_execution(
    scan_id: str, *, error_code: str, error_message: str, database_path: Path | None = None
) -> dict[str, Any]:
    with _scan_store_connection(database_path, write=True) as conn:
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        conn.execute(
            "UPDATE scans SET execution_status='failed', failure_code=?, failure_message=?, finished_at=?, heartbeat_at=NULL, claim_id=NULL, recovery_state='failed', row_revision=row_revision+1 WHERE scan_id=? AND execution_status IN ('queued','running','cancelling')",
            (error_code[:120], error_message[:1000], now, scan_id),
        )
        conn.commit()
    return get_scan_detail(scan_id, database_path=database_path) or {}

def cancel_scan_execution(scan_id: str, *, database_path: Path | None = None) -> dict[str, Any]:
    with _scan_store_connection(database_path, write=True) as conn:
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        conn.execute(
            "UPDATE scans SET execution_status='cancelled', finished_at=?, heartbeat_at=NULL, claim_id=NULL, recovery_state='cancelled', row_revision=row_revision+1 WHERE scan_id=? AND execution_status='cancelling'",
            (now, scan_id),
        )
        conn.commit()
    return get_scan_detail(scan_id, database_path=database_path) or {}

def commit_scan_output(scan_id: str, *, output_json: str, database_path: Path | None = None) -> dict[str, Any]:
    try:
        jobs = json.loads(output_json)
        canonical = canonicalize_jobs(jobs)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("scan_output_invalid") from exc
    if canonical.json_text != output_json:
        raise ValueError("scan_output_not_canonical")
    raw = output_json.encode("utf-8")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _scan_store_connection(database_path, write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM scans WHERE scan_id = ?", (scan_id,)).fetchone()
            if row is None:
                raise ValueError("scan_not_found")
            if conn.execute("SELECT 1 FROM scan_outputs WHERE scan_id = ?", (scan_id,)).fetchone():
                raise ValueError("scan_output_immutable")
            if str(row["execution_status"]) in {"succeeded", "failed", "cancelled", "cancelling"}:
                raise ValueError("scan_terminal")
            conn.execute(
                "INSERT INTO scan_outputs VALUES (?, ?, ?, ?, ?, ?)",
                (scan_id, output_json, canonical.sha256, len(raw), len(canonical.jobs), now),
            )
            conn.execute(
                "UPDATE scans SET execution_status='succeeded', finished_at=?, heartbeat_at=NULL, claim_id=NULL, recovery_state='completed', row_revision=row_revision+1 WHERE scan_id=?",
                (now, scan_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return get_scan_detail(scan_id, database_path=database_path) or {}

def get_scan_output(scan_id: str, *, database_path: Path | None = None) -> dict[str, Any] | None:
    with _scan_store_connection(database_path) as conn:
        scan = conn.execute("SELECT execution_status FROM scans WHERE scan_id = ?", (scan_id,)).fetchone()
        if scan is None:
            return None
        output = conn.execute("SELECT * FROM scan_outputs WHERE scan_id = ?", (scan_id,)).fetchone()
        if output is None:
            raise ValueError("scan_output_not_ready" if scan["execution_status"] in {"queued", "running", "cancelling"} else "scan_output_unavailable")
        raw = str(output["output_json"]).encode("utf-8")
        try:
            canonical = canonicalize_jobs(json.loads(str(output["output_json"])))
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("scan_output_integrity_failed") from exc
        if (
            canonical.json_text != str(output["output_json"])
            or canonical.sha256 != str(output["sha256"])
            or len(raw) != int(output["byte_length"])
            or len(canonical.jobs) != int(output["record_count"])
        ):
            raise ValueError("scan_output_integrity_failed")
        return {"output_json": str(output["output_json"]), "sha256": str(output["sha256"]), "byte_length": int(output["byte_length"]), "record_count": int(output["record_count"])}

def query_scan_jobs(
    scan_id: str, *, page: int = 1, page_size: int = 20, database_path: Path | None = None
) -> dict[str, Any]:
    output = get_scan_output(scan_id, database_path=database_path)
    if output is None:
        raise ValueError("scan_not_found")
    jobs = json.loads(output["output_json"])
    return {"items": jobs[(max(1, page) - 1) * page_size : max(1, page) * page_size], "total": len(jobs)}

def transition_scan_lifecycle(
    items: list[dict[str, Any]], *, target: str, database_path: Path | None = None
) -> dict[str, Any]:
    if target not in {"active", "archived"}:
        raise ValueError("scan_lifecycle_invalid")
    with _scan_store_connection(database_path, write=True) as conn:
        resources: list[dict[str, Any]] = []
        for item in items:
            row = conn.execute("SELECT * FROM scans WHERE scan_id = ?", (item["scan_id"],)).fetchone()
            if row is None:
                raise ValueError("scan_not_found")
            resource = _scan_resource(conn, row)
            if resource["row_revision"] != int(item["expected_revision"]):
                raise ValueError("scan_revision_conflict")
            capability = "archive" if target == "archived" else "unarchive"
            if not resource["capabilities"][capability]:
                raise ValueError(f"scan_not_{capability}able")
            resources.append(resource)
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        for resource in resources:
            conn.execute(
                "UPDATE scans SET lifecycle=?, archived_at=?, row_revision=row_revision+1 WHERE scan_id=?",
                (target, now if target == "archived" else None, resource["scan_id"]),
            )
        conn.commit()
    return {"items": [get_scan_detail(resource["scan_id"], database_path=database_path) for resource in resources]}

def _scan_delete_preview(conn: sqlite3.Connection, scan_ids: list[str]) -> dict[str, Any]:
    eligible: list[str] = []
    referenced: list[dict[str, Any]] = []
    blocked: list[str] = []
    missing: list[str] = []
    revisions: list[tuple[str, int]] = []
    for scan_id in scan_ids:
        row = conn.execute("SELECT * FROM scans WHERE scan_id = ?", (scan_id,)).fetchone()
        if row is None:
            missing.append(scan_id)
            continue
        resource = _scan_resource(conn, row)
        revisions.append((scan_id, resource["row_revision"]))
        count = int(conn.execute("SELECT COUNT(*) FROM run_scan_inputs WHERE scan_id = ?", (scan_id,)).fetchone()[0])
        if count:
            referenced.append({"scan_id": scan_id, "run_count": count})
        elif resource["capabilities"]["delete"]:
            eligible.append(scan_id)
        else:
            blocked.append(scan_id)
    fingerprint = hashlib.sha256(json.dumps({"scan_ids": scan_ids, "revisions": revisions, "eligible": eligible, "referenced": referenced, "blocked": blocked, "missing": missing}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"requested_scan_ids": list(scan_ids), "eligible_scan_ids": eligible, "referenced_scan_ids": referenced, "blocked_scan_ids": blocked, "missing_scan_ids": missing, "preview_revision": fingerprint}

def preview_delete_archived_scans(scan_ids: list[str], *, database_path: Path | None = None) -> dict[str, Any]:
    with _scan_store_connection(database_path) as conn:
        return _scan_delete_preview(conn, scan_ids)

def delete_archived_scans(
    scan_ids: list[str], *, preview_revision: str, database_path: Path | None = None
) -> dict[str, Any]:
    with _scan_store_connection(database_path, write=True) as conn:
        preview = _scan_delete_preview(conn, scan_ids)
        if preview["preview_revision"] != preview_revision or preview["referenced_scan_ids"] or preview["blocked_scan_ids"] or preview["missing_scan_ids"]:
            raise ValueError("delete_preview_stale")
        conn.executemany("DELETE FROM scans WHERE scan_id = ?", [(scan_id,) for scan_id in preview["eligible_scan_ids"]])
        conn.commit()
    return {"deleted_count": len(preview["eligible_scan_ids"]), "deleted_scan_ids": preview["eligible_scan_ids"]}


def _provider_state_revision(conn: sqlite3.Connection, provider_id: str) -> int | None:
    row = conn.execute(
        "SELECT revision FROM api_provider_state WHERE provider_id = ?",
        (provider_id,),
    ).fetchone()
    return None if row is None else int(row[0])


def _provider_database_exists(database_path: Path | None) -> bool:
    return (database_path or Path(_local_sqlite_path())).exists()


def _ensure_provider_state(conn: sqlite3.Connection, provider_id: str) -> int:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn.execute(
        "INSERT OR IGNORE INTO api_provider_state (provider_id, revision, updated_at) VALUES (?, 1, ?)",
        (provider_id, now),
    )
    row = conn.execute(
        "SELECT revision FROM api_provider_state WHERE provider_id = ?",
        (provider_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError("provider state did not persist")
    return int(row["revision"])


def _require_provider_revision(
    conn: sqlite3.Connection, provider_id: str, expected_revision: int
) -> int:
    revision = _provider_state_revision(conn, provider_id)
    if revision is None:
        if expected_revision not in {0, 1}:
            raise ProviderPersistenceRevisionConflict("provider changed since last read")
        return _ensure_provider_state(conn, provider_id)
    if revision != expected_revision:
        raise ProviderPersistenceRevisionConflict("provider changed since last read")
    return revision


def _bump_provider_revision(conn: sqlite3.Connection, provider_id: str) -> int:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn.execute(
        "UPDATE api_provider_state SET revision = revision + 1, updated_at = ? WHERE provider_id = ?",
        (now, provider_id),
    )
    return _ensure_provider_state(conn, provider_id)


def get_api_provider_revision(
    provider_id: str, *, database_path: Path | None = None
) -> int:
    if not _provider_database_exists(database_path):
        return 0
    with _provider_store_connection(database_path) as conn:
        return _provider_state_revision(conn, provider_id) or 0


def list_custom_api_providers(*, database_path: Path | None = None) -> list[dict[str, Any]]:
    if not _provider_database_exists(database_path):
        return []
    with _provider_store_connection(database_path) as conn:
        rows = conn.execute(
            """
            SELECT providers.*, state.revision AS provider_revision
            FROM custom_api_providers AS providers
            LEFT JOIN api_provider_state AS state USING (provider_id)
            ORDER BY providers.display_name, providers.provider_id
            """
        ).fetchall()
    return [dict(row) for row in rows]


def get_custom_api_provider(
    provider_id: str, *, database_path: Path | None = None
) -> dict[str, Any] | None:
    if not _provider_database_exists(database_path):
        return None
    with _provider_store_connection(database_path) as conn:
        row = conn.execute(
            "SELECT * FROM custom_api_providers WHERE provider_id = ?",
            (provider_id,),
        ).fetchone()
        if row is not None:
            result = dict(row)
            result["provider_revision"] = _provider_state_revision(conn, provider_id)
            return result
    return None


def create_custom_api_provider(
    provider_id: str,
    *,
    display_name: str,
    compatibility: str,
    database_path: Path | None = None,
) -> dict[str, Any]:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _provider_store_connection(database_path, write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO custom_api_providers (
                provider_id, display_name, compatibility, revision, created_at, updated_at
            ) VALUES (?, ?, ?, 1, ?, ?)
            """,
            (provider_id, display_name, compatibility, now, now),
        )
        _ensure_provider_state(conn, provider_id)
        conn.commit()
    result = get_custom_api_provider(provider_id, database_path=database_path)
    if result is None:
        raise RuntimeError("custom provider insert did not persist")
    return result


def update_custom_api_provider(
    provider_id: str,
    *,
    display_name: str,
    compatibility: str,
    expected_revision: int,
    database_path: Path | None = None,
) -> dict[str, Any]:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _provider_store_connection(database_path, write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_provider_revision(conn, provider_id, expected_revision)
        cursor = conn.execute(
            """
            UPDATE custom_api_providers
            SET display_name = ?, compatibility = ?, revision = revision + 1, updated_at = ?
            WHERE provider_id = ?
            """,
            (display_name, compatibility, now, provider_id),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise ProviderPersistenceRevisionConflict("custom provider changed since last read")
        _bump_provider_revision(conn, provider_id)
        conn.commit()
    result = get_custom_api_provider(provider_id, database_path=database_path)
    if result is None:
        raise KeyError(provider_id)
    return result


def delete_custom_api_provider(
    provider_id: str,
    *,
    expected_revision: int,
    database_path: Path | None = None,
) -> None:
    with _provider_store_connection(database_path, write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_provider_revision(conn, provider_id, expected_revision)
        cursor = conn.execute("DELETE FROM custom_api_providers WHERE provider_id = ?", (provider_id,))
        if cursor.rowcount != 1:
            conn.rollback()
            raise ProviderPersistenceRevisionConflict("custom provider changed since last read")
        conn.commit()


def delete_custom_api_provider_bundle(
    provider_id: str,
    *,
    expected_revision: int,
    database_path: Path | None = None,
) -> None:
    with _provider_store_connection(database_path, write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_provider_revision(conn, provider_id, expected_revision)
        if conn.execute("SELECT 1 FROM custom_api_providers WHERE provider_id = ?", (provider_id,)).fetchone() is None:
            raise KeyError(provider_id)
        conn.execute("DELETE FROM api_provider_models WHERE provider_id = ?", (provider_id,))
        conn.execute("DELETE FROM api_provider_connections WHERE provider_id = ?", (provider_id,))
        conn.execute("DELETE FROM custom_api_providers WHERE provider_id = ?", (provider_id,))
        conn.execute("DELETE FROM api_provider_state WHERE provider_id = ?", (provider_id,))
        conn.commit()


def get_api_provider_connection(
    provider_id: str, *, database_path: Path | None = None
) -> dict[str, Any] | None:
    if not _provider_database_exists(database_path):
        return None
    with _provider_store_connection(database_path) as conn:
        row = conn.execute(
            "SELECT * FROM api_provider_connections WHERE provider_id = ?",
            (provider_id,),
        ).fetchone()
        if row is not None:
            result = dict(row)
            result["provider_revision"] = _provider_state_revision(conn, provider_id)
            return result
    return None


def save_api_provider_connection(
    provider_id: str,
    *,
    base_url: str | None,
    api_type: str,
    verification_status: str,
    verified_at: str | None,
    credential_account: str,
    expected_revision: int,
    database_path: Path | None = None,
) -> dict[str, Any]:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _provider_store_connection(database_path, write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_provider_revision(conn, provider_id, expected_revision)
        current = conn.execute(
            "SELECT connection_revision, created_at FROM api_provider_connections WHERE provider_id = ?",
            (provider_id,),
        ).fetchone()
        current_revision = int(current["connection_revision"]) if current is not None else None
        revision = (current_revision or 0) + 1
        created_at = str(current["created_at"]) if current is not None else now
        conn.execute(
            """
            INSERT INTO api_provider_connections (
                provider_id, base_url, api_type, verification_status, verified_at,
                connection_revision, credential_account, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider_id) DO UPDATE SET
                base_url = excluded.base_url,
                api_type = excluded.api_type,
                verification_status = excluded.verification_status,
                verified_at = excluded.verified_at,
                connection_revision = excluded.connection_revision,
                credential_account = excluded.credential_account,
                updated_at = excluded.updated_at
            """,
            (
                provider_id,
                base_url,
                api_type,
                verification_status,
                verified_at,
                revision,
                credential_account,
                created_at,
                now,
            ),
        )
        if current_revision is not None:
            conn.execute(
                """
                UPDATE api_provider_models
                SET validation_status = 'needs_retest', revision = revision + 1, updated_at = ?
                WHERE provider_id = ?
                """,
                (now, provider_id),
            )
        _bump_provider_revision(conn, provider_id)
        conn.commit()
    result = get_api_provider_connection(provider_id, database_path=database_path)
    if result is None:
        raise RuntimeError("provider connection write did not persist")
    return result


def delete_api_provider_connection(
    provider_id: str,
    *,
    expected_revision: int,
    database_path: Path | None = None,
) -> None:
    with _provider_store_connection(database_path, write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_provider_revision(conn, provider_id, expected_revision)
        cursor = conn.execute(
            "DELETE FROM api_provider_connections WHERE provider_id = ?",
            (provider_id,),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise ProviderPersistenceRevisionConflict("provider connection changed since last read")
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        conn.execute(
            """
            UPDATE api_provider_models
            SET validation_status = 'needs_retest', revision = revision + 1, updated_at = ?
            WHERE provider_id = ?
            """,
            (now, provider_id),
        )
        _bump_provider_revision(conn, provider_id)
        conn.commit()


def list_api_provider_models(
    provider_id: str, *, database_path: Path | None = None
) -> list[dict[str, Any]]:
    if not _provider_database_exists(database_path):
        return []
    with _provider_store_connection(database_path) as conn:
        provider_revision = _provider_state_revision(conn, provider_id)
        rows = conn.execute(
            "SELECT * FROM api_provider_models WHERE provider_id = ? ORDER BY model_id, model_record_id",
            (provider_id,),
        ).fetchall()
    return [{**dict(row), "provider_revision": provider_revision} for row in rows]


def get_api_provider_model(
    model_record_id: str, *, database_path: Path | None = None
) -> dict[str, Any] | None:
    if not _provider_database_exists(database_path):
        return None
    with _provider_store_connection(database_path) as conn:
        row = conn.execute(
            "SELECT * FROM api_provider_models WHERE model_record_id = ?",
            (model_record_id,),
        ).fetchone()
        if row is not None:
            result = dict(row)
            result["provider_revision"] = _provider_state_revision(conn, str(row["provider_id"]))
            return result
    return None


def create_api_provider_model(
    model_record_id: str,
    *,
    provider_id: str,
    model_id: str,
    validated_connection_revision: int,
    last_tested_at: str,
    expected_revision: int,
    database_path: Path | None = None,
) -> dict[str, Any]:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _provider_store_connection(database_path, write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_provider_revision(conn, provider_id, expected_revision)
        conn.execute(
            """
            INSERT INTO api_provider_models (
                model_record_id, provider_id, model_id, validation_status,
                validated_connection_revision, last_tested_at, last_test_error_code,
                revision, created_at, updated_at
            ) VALUES (?, ?, ?, 'validated', ?, ?, NULL, 1, ?, ?)
            """,
            (
                model_record_id,
                provider_id,
                model_id,
                validated_connection_revision,
                last_tested_at,
                now,
                now,
            ),
        )
        _bump_provider_revision(conn, provider_id)
        conn.commit()
    result = get_api_provider_model(model_record_id, database_path=database_path)
    if result is None:
        raise RuntimeError("provider model insert did not persist")
    return result


def update_api_provider_model(
    model_record_id: str,
    *,
    validation_status: str,
    validated_connection_revision: int | None,
    last_tested_at: str | None,
    last_test_error_code: str | None,
    expected_revision: int,
    database_path: Path | None = None,
) -> dict[str, Any]:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _provider_store_connection(database_path, write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT provider_id FROM api_provider_models WHERE model_record_id = ?",
            (model_record_id,),
        ).fetchone()
        if row is None:
            raise KeyError(model_record_id)
        provider_id = str(row["provider_id"])
        _require_provider_revision(conn, provider_id, expected_revision)
        cursor = conn.execute(
            """
            UPDATE api_provider_models
            SET validation_status = ?, validated_connection_revision = ?, last_tested_at = ?,
                last_test_error_code = ?, revision = revision + 1, updated_at = ?
            WHERE model_record_id = ?
            """,
            (
                validation_status,
                validated_connection_revision,
                last_tested_at,
                last_test_error_code,
                now,
                model_record_id,
            ),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise ProviderPersistenceRevisionConflict("provider model changed since last read")
        _bump_provider_revision(conn, provider_id)
        conn.commit()
    result = get_api_provider_model(model_record_id, database_path=database_path)
    if result is None:
        raise KeyError(model_record_id)
    return result


def delete_api_provider_model(
    model_record_id: str,
    *,
    expected_revision: int,
    database_path: Path | None = None,
) -> None:
    with _provider_store_connection(database_path, write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT provider_id FROM api_provider_models WHERE model_record_id = ?",
            (model_record_id,),
        ).fetchone()
        if row is None:
            raise KeyError(model_record_id)
        provider_id = str(row["provider_id"])
        _require_provider_revision(conn, provider_id, expected_revision)
        cursor = conn.execute(
            "DELETE FROM api_provider_models WHERE model_record_id = ?",
            (model_record_id,),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise ProviderPersistenceRevisionConflict("provider model changed since last read")
        _bump_provider_revision(conn, provider_id)
        conn.commit()


def integration_migration_applied(
    migration_key: str, *, database_path: Path | None = None
) -> bool:
    path = database_path or Path(_local_sqlite_path())
    if not path.exists():
        return False
    with _provider_store_connection(database_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM integration_migrations WHERE migration_key = ?",
            (migration_key,),
        ).fetchone()
    return row is not None


def record_integration_migration(
    migration_key: str,
    *,
    details: dict[str, Any],
    database_path: Path | None = None,
) -> dict[str, Any]:
    completed_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _provider_store_connection(database_path, write=True) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO integration_migrations (
                migration_key, details_json, completed_at
            ) VALUES (?, ?, ?)
            """,
            (
                migration_key,
                json.dumps(details, sort_keys=True, separators=(",", ":")),
                completed_at,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM integration_migrations WHERE migration_key = ?",
            (migration_key,),
        ).fetchone()
    if row is None:
        raise RuntimeError("integration migration record did not persist")
    result = dict(row)
    result["details"] = json.loads(result.pop("details_json"))
    return result


def _ensure_cv_generation_artifacts_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cv_generation_artifacts (
            artifact_id TEXT PRIMARY KEY,
            run_id TEXT, run_job_id TEXT, job_url TEXT,
            attempt_id TEXT NOT NULL, attempt_number INTEGER NOT NULL CHECK (attempt_number > 0),
            attempt_kind TEXT NOT NULL CHECK (attempt_kind IN ('initial', 'repair', 'merge', 'regeneration', 'trim')),
            parent_artifact_id TEXT,
            artifact_type TEXT NOT NULL CHECK (artifact_type IN ('markdown', 'pdf')),
            artifact_status TEXT NOT NULL CHECK (artifact_status IN ('produced', 'invalid', 'failed', 'unavailable')),
            artifact_path TEXT, byte_length INTEGER CHECK (byte_length IS NULL OR byte_length >= 0),
            content_checksum TEXT,
            validation_json TEXT CHECK (validation_json IS NULL OR json_valid(validation_json)),
            render_json TEXT CHECK (render_json IS NULL OR json_valid(render_json)),
            diagnostics_json TEXT NOT NULL CHECK (json_valid(diagnostics_json)),
            provider_id TEXT, model TEXT, input_fingerprint TEXT,
            idempotency_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
            immutable INTEGER NOT NULL DEFAULT 1 CHECK (immutable = 1),
            CHECK (artifact_status IN ('failed', 'unavailable') OR artifact_path IS NOT NULL)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_cv_generation_artifacts_run ON cv_generation_artifacts(run_id, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_cv_generation_artifacts_job ON cv_generation_artifacts(run_job_id, created_at)"
    )
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(cv_generation_artifacts)")}
    for name in ("provider_id", "model", "input_fingerprint"):
        if name not in columns:
            conn.execute(f"ALTER TABLE cv_generation_artifacts ADD COLUMN {name} TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cv_generation_provider_outputs (
            attempt_id TEXT PRIMARY KEY,
            run_id TEXT, run_job_id TEXT,
            output_schema TEXT NOT NULL,
            content_plan_fingerprint TEXT NOT NULL,
            semantic_fingerprint TEXT NOT NULL,
            content_checksum TEXT NOT NULL,
            provider_output_json TEXT NOT NULL CHECK (json_valid(provider_output_json)),
            lineage_json TEXT NOT NULL CHECK (json_valid(lineage_json)),
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_cv_generation_provider_outputs_job ON cv_generation_provider_outputs(run_id, run_job_id)"
    )

def _ensure_cv_validation_quarantine_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cv_validation_quarantine (
            quarantine_id TEXT PRIMARY KEY,
            run_id TEXT, job_url TEXT, attempt_id TEXT, version_id TEXT, parent_version_id TEXT,
            availability TEXT NOT NULL CHECK (availability IN ('complete', 'partial', 'unavailable')),
            structured_cv_json TEXT CHECK (structured_cv_json IS NULL OR json_valid(structured_cv_json)),
            markdown_text TEXT,
            validation_json TEXT CHECK (validation_json IS NULL OR json_valid(validation_json)),
            diagnostics_json TEXT NOT NULL CHECK (json_valid(diagnostics_json)),
            fingerprints_json TEXT CHECK (fingerprints_json IS NULL OR json_valid(fingerprints_json)),
            trace_ref TEXT,
            checksums_json TEXT CHECK (checksums_json IS NULL OR json_valid(checksums_json)),
            idempotency_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
            immutable INTEGER NOT NULL DEFAULT 1 CHECK (immutable = 1),
            CHECK (availability != 'complete' OR (structured_cv_json IS NOT NULL AND markdown_text IS NOT NULL)),
            CHECK (availability != 'partial' OR (structured_cv_json IS NOT NULL OR markdown_text IS NOT NULL)),
            CHECK (availability = 'unavailable' OR structured_cv_json IS NOT NULL OR markdown_text IS NOT NULL)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_cv_validation_quarantine_run ON cv_validation_quarantine(run_id, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_cv_validation_quarantine_job ON cv_validation_quarantine(job_url, created_at)")


def _ensure_local_cv_versions_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cv_versions (
            version_id TEXT PRIMARY KEY,
            run_id TEXT,
            job_url TEXT,
            fit_classification TEXT,
            generated_at TEXT,
            cv_generation_model TEXT,
            cv_prompt_version TEXT,
            cv_schema_version TEXT,
            cv_structured_json TEXT,
            cv_markdown TEXT,
            cv_generation_input_fingerprint TEXT,
            cv_generation_reuse_status TEXT,
            quality_warnings_json TEXT CHECK (quality_warnings_json IS NULL OR json_valid(quality_warnings_json)),
            pdf_status TEXT NOT NULL DEFAULT 'pending',
            pdf_error_code TEXT,
            pdf_error_message TEXT,
            submission_clearance TEXT NOT NULL DEFAULT 'blocked'
        )
        """
    )
    existing_columns = {
        str(row[1] or "")
        for row in conn.execute("PRAGMA table_info(cv_versions)").fetchall()
    }
    if "cv_generation_input_fingerprint" not in existing_columns:
        conn.execute(
            "ALTER TABLE cv_versions ADD COLUMN cv_generation_input_fingerprint TEXT"
        )
    if "cv_generation_reuse_status" not in existing_columns:
        conn.execute(
            "ALTER TABLE cv_versions ADD COLUMN cv_generation_reuse_status TEXT"
        )
    if "quality_warnings_json" not in existing_columns:
        conn.execute("ALTER TABLE cv_versions ADD COLUMN quality_warnings_json TEXT")
        if "warning_envelope_json" in existing_columns:
            conn.execute(
                "UPDATE cv_versions SET quality_warnings_json=warning_envelope_json "
                "WHERE quality_warnings_json IS NULL"
            )
    if "pdf_status" not in existing_columns:
        conn.execute("ALTER TABLE cv_versions ADD COLUMN pdf_status TEXT NOT NULL DEFAULT 'pending'")
    if "pdf_error_code" not in existing_columns:
        conn.execute("ALTER TABLE cv_versions ADD COLUMN pdf_error_code TEXT")
    if "pdf_error_message" not in existing_columns:
        conn.execute("ALTER TABLE cv_versions ADD COLUMN pdf_error_message TEXT")
    if "submission_clearance" not in existing_columns:
        conn.execute(
            "ALTER TABLE cv_versions ADD COLUMN submission_clearance TEXT NOT NULL DEFAULT 'blocked'"
        )
    _ensure_cv_validation_quarantine_table(conn)
    _ensure_cv_generation_artifacts_table(conn)

def _ensure_local_rule_filter_results_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rule_filter_results (
            run_id TEXT NOT NULL,
            job_url TEXT NOT NULL,
            passed INTEGER NOT NULL,
            reasons TEXT NOT NULL,
            marks_json TEXT,
            filtered_at TEXT NOT NULL,
            raw_job_fingerprint TEXT,
            source_job_url TEXT,
            fit_factor_results_json TEXT,
            eligibility_policy_fingerprint TEXT,
            eligibility_decision TEXT,
            eligibility_reason_codes_json TEXT
        )
        """
    )
    existing_columns = {
        str(row[1] or "")
        for row in conn.execute("PRAGMA table_info(rule_filter_results)").fetchall()
    }
    if "raw_job_fingerprint" not in existing_columns:
        conn.execute("ALTER TABLE rule_filter_results ADD COLUMN raw_job_fingerprint TEXT")
    if "source_job_url" not in existing_columns:
        conn.execute("ALTER TABLE rule_filter_results ADD COLUMN source_job_url TEXT")
    for column_name in (
        "fit_factor_results_json",
        "eligibility_policy_fingerprint",
        "eligibility_decision",
        "eligibility_reason_codes_json",
    ):
        if column_name not in existing_columns:
            conn.execute(
                f"ALTER TABLE rule_filter_results ADD COLUMN {column_name} TEXT"
            )

def _encode_filter_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _pipeline_run_to_json(run: PipelineRun, *, preserved_checkpoint: Any = ...) -> str:
    payload = dataclasses.asdict(run)
    payload["status"] = run.status.value
    payload["checkpoint_payload_json"] = (encode_checkpoint_for_storage(run.checkpoint_payload_json)
                                          if preserved_checkpoint is ... else preserved_checkpoint)
    # Persist one canonical stage artifact. The deserializer still accepts the
    # legacy stage_artifacts_json alias for historical rows.
    for field_name in (
        "created_at",
        "started_at",
        "finished_at",
        "cancel_requested_at",
        "archived_at",
    ):
        value = payload.get(field_name)
        if isinstance(value, datetime.datetime):
            payload[field_name] = value.isoformat()
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)

def _parse_dt(value: Any) -> Optional[datetime.datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        return None

def _decode_json_or_none(raw: Any) -> Any:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None
    return None

def _decode_json_list(raw: Any) -> list[Any]:
    parsed = _decode_json_or_none(raw)
    return parsed if isinstance(parsed, list) else []

def _decode_reason_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        parsed = _decode_json_or_none(raw)
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    return []

def _coerce_int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None

def _terminalize_stage_transition_artifacts(
    raw_payload: str | None, status: RunStatus
) -> str | None:
    payload = _decode_json_or_none(raw_payload)
    if not isinstance(payload, dict):
        return raw_payload
    terminal_payload = dict(payload)
    terminal_payload.update(
        {
            "status": status.value,
            "snapshot_complete": False,
            "degradation_reason": "terminal_failure",
        }
    )
    return json.dumps(terminal_payload, ensure_ascii=False, sort_keys=True)


def _persistence_result(status: str, reason: str = _DEGRADATION_REASON_NONE) -> PersistenceResult:
    return {"persistence_status": status, "degradation_reason": reason}

_PIPELINE_RUNS_JSON_FIELDS = {
    "cv_generation_debug_json",
    "effective_settings_json",
    "mapping_suggestions_json",
    "results_export_json",
    "settings_used_json",
    "stage_transition_artifacts_json",
    "synonym_proposals_json",
}

_PIPELINE_RUNS_MISSING_COLUMN_POLICY: dict[str, PersistenceResult] = {
    "synonym_proposals_json": _persistence_result(
        "bundle_only_degraded", "missing_synonym_proposals_json_column"
    ),
    "results_export_json": _persistence_result(
        "bundle_only_degraded", "missing_results_export_json_column"
    ),
    "cv_generation_debug_json": _persistence_result(
        "bundle_only_degraded", "missing_cv_generation_debug_json_column"
    ),
    "stage_transition_artifacts_json": _persistence_result(
        "bundle_only_degraded", "missing_stage_transition_artifacts_json_column"
    ),
    "settings_used_json": _persistence_result(
        "bundle_only_degraded", "missing_settings_used_json_column"
    ),
    "mapping_suggestions_json": _persistence_result(
        "bundle_only_degraded", "missing_mapping_suggestions_json_column"
    ),
    "effective_settings_json": _persistence_result(
        "bundle_only_degraded", "missing_effective_settings_json_column"
    ),
}

def _validate_pipeline_runs_json_field_name(field_name: str) -> None:
    normalized = str(field_name or "").strip()
    if normalized not in _PIPELINE_RUNS_JSON_FIELDS:
        raise ValueError(
            f"Unexpected pipeline_runs JSON field name: {field_name!r}. "
            f"Expected one of: {sorted(_PIPELINE_RUNS_JSON_FIELDS)}"
        )

def _update_pipeline_run_json_field_with_result(
    *,
    run_id: str,
    field_name: str,
    field_value: str,
    client: Any | None = None,
    local_mutator: Callable[[PipelineRun], PipelineRun] | None = None,
    missing_column_result: PersistenceResult | None = None,
) -> PersistenceResult:
    _validate_pipeline_runs_json_field_name(field_name)
    return _update_run_compatibility_field(run_id, field_name, field_value)

def _pipeline_run_from_json(run_json: str, *, include_checkpoint: bool = True) -> Optional[PipelineRun]:
    try:
        payload = json.loads(run_json)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    raw_status = str(payload.get("raw_status") or "").strip().lower()
    status_value = str(payload.get("status") or "").strip().lower()
    try:
        status = RunStatus(status_value)
        raw_status_value: str | None = raw_status or None
    except ValueError:
        status = RunStatus.FAILED
        raw_status_value = raw_status or status_value or None
    return PipelineRun(
        run_id=str(payload.get("run_id") or ""),
        status=status,
        triggered_by=str(payload.get("triggered_by") or ""),
        trigger_source=str(payload.get("trigger_source") or ""),
        jobs_path=str(payload.get("jobs_path") or ""),
        config_path=str(payload.get("config_path") or ""),
        created_at=_parse_dt(payload.get("created_at")) or datetime.datetime.now(datetime.timezone.utc),
        started_at=_parse_dt(payload.get("started_at")),
        finished_at=_parse_dt(payload.get("finished_at")),
        total_jobs=payload.get("total_jobs"),
        passed_filter=payload.get("passed_filter"),
          rejected_jobs=payload.get("rejected_jobs"),
        ranked=payload.get("ranked"),
        cvs_generated=payload.get("cvs_generated"),
        error_message=payload.get("error_message"),
        error_stage=payload.get("error_stage"),
        effective_settings_json=payload.get("effective_settings_json"),
        results_export_json=payload.get("results_export_json"),
        cv_generation_debug_json=payload.get("cv_generation_debug_json"),
        stage_transition_artifacts_json=(
            payload.get("stage_transition_artifacts_json")
            or payload.get("stage_artifacts_json")
        ),
        settings_used_json=payload.get("settings_used_json"),
        mapping_suggestions_json=payload.get("mapping_suggestions_json"),
        synonym_proposals_json=payload.get("synonym_proposals_json"),
        run_mode=str(payload.get("run_mode") or "run_all"),
        checkpoint_status=payload.get("checkpoint_status"),
        next_stage=payload.get("next_stage"),
        last_completed_stage=payload.get("last_completed_stage"),
        completed_stages=list(payload.get("completed_stages") or []) or None,
        checkpoint_payload_json=(decode_checkpoint_from_storage(payload.get("checkpoint_payload_json"))
                                 if include_checkpoint else None),
        jobs_input_source=payload.get("jobs_input_source"),
        jobs_input_json=payload.get("jobs_input_json"),
        jobs_input_manifest_json=payload.get("jobs_input_manifest_json"),
        candidate_profile_source=payload.get("candidate_profile_source"),
        candidate_profile_json=payload.get("candidate_profile_json"),
        queue_job_id=payload.get("queue_job_id"),
        orchestration_backend=payload.get("orchestration_backend"),
        orchestration_run_id=payload.get("orchestration_run_id"),
        cancel_requested_at=_parse_dt(payload.get("cancel_requested_at")),
        cancel_requested_by=payload.get("cancel_requested_by"),
        archived_at=_parse_dt(payload.get("archived_at")),
        archived_by=payload.get("archived_by"),
        raw_status=raw_status_value,
    )

def _require_process_event_tables(conn: sqlite3.Connection) -> None:
    """Verify process-event tables exist on an initialized DB without running DDL."""
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version == CONTROL_PLANE_SCHEMA_VERSION:
        existing_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN ("
                "'process_events', 'process_event_integrity_conflicts', "
                "'process_event_migrations')"
            ).fetchone()[0]
        )
        if existing_count == 3:
            return
    elif version != 0:
        raise DatabaseSchemaIncompatibleError(version)
    _ensure_process_event_tables(conn)


def _ensure_process_event_tables(
    conn: sqlite3.Connection,
    *,
    migrate_legacy: bool = True,
) -> None:
    for statement in (
        """
        CREATE TABLE IF NOT EXISTS process_events (
            schema_version TEXT NOT NULL,
            event_id TEXT PRIMARY KEY,
            process_type TEXT NOT NULL,
            process_id TEXT NOT NULL,
            operation TEXT NOT NULL,
            state TEXT NOT NULL,
            level TEXT NOT NULL,
            message TEXT NOT NULL,
            payload_json TEXT,
            diagnostic_refs_json TEXT,
            trace_context_json TEXT,
            recorded_at TEXT NOT NULL,
            event_fingerprint TEXT NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS process_events_process_order
            ON process_events(process_type, process_id, recorded_at, event_id)
        """,
        """
        CREATE TABLE IF NOT EXISTS process_event_integrity_conflicts (
            conflict_id TEXT PRIMARY KEY,
            process_type TEXT NOT NULL,
            process_id TEXT NOT NULL,
            event_id TEXT,
            reason TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS process_event_conflicts_process_order
            ON process_event_integrity_conflicts(process_type, process_id, recorded_at, conflict_id)
        """,
        """
        CREATE TABLE IF NOT EXISTS process_event_migrations (
            migration_id TEXT PRIMARY KEY,
            completed_at TEXT NOT NULL,
            source_row_count INTEGER NOT NULL,
            source_fingerprint TEXT NOT NULL
        )
        """,
        """
        CREATE TRIGGER IF NOT EXISTS process_events_immutable_update
        BEFORE UPDATE ON process_events BEGIN
            SELECT RAISE(ABORT, 'process_events are immutable');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS process_events_immutable_delete
        BEFORE DELETE ON process_events BEGIN
            SELECT RAISE(ABORT, 'process_events are immutable');
        END
        """,
    ):
        conn.execute(statement)
    if migrate_legacy:
        _migrate_legacy_process_events(conn)


def _process_event_record(event: ProcessEvent) -> dict[str, Any]:
    payload = dataclasses.asdict(event)
    payload["recorded_at"] = event.recorded_at.isoformat()
    return payload


def _process_event_from_record(record: dict[str, Any]) -> ProcessEvent:
    timestamp = datetime.datetime.fromisoformat(str(record["recorded_at"]))
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=datetime.timezone.utc)
    event = ProcessEvent(
        schema_version=str(record["schema_version"]),
        event_id=str(record["event_id"]),
        process_type=str(record["process_type"]),
        process_id=str(record["process_id"]),
        operation=str(record["operation"]),
        state=str(record["state"]),
        level=str(record["level"]),
        message=str(record["message"]),
        payload_json=record.get("payload_json"),
        diagnostic_refs_json=record.get("diagnostic_refs_json"),
        trace_context_json=record.get("trace_context_json"),
        recorded_at=timestamp.astimezone(datetime.timezone.utc),
        event_fingerprint=str(record["event_fingerprint"]),
    )
    rebuilt = build_process_event(
        process_type=event.process_type,
        process_id=event.process_id,
        operation=event.operation,
        state=event.state,
        level=event.level,
        message=event.message,
        payload=_decode_json_or_none(event.payload_json),
        diagnostic_refs=_decode_json_or_none(event.diagnostic_refs_json),
        trace_context=_decode_json_or_none(event.trace_context_json),
        event_id=event.event_id,
        recorded_at=event.recorded_at,
    )
    if rebuilt.event_fingerprint != event.event_fingerprint:
        raise ValueError("process event fingerprint mismatch")
    return event


def _insert_process_event(
    conn: sqlite3.Connection,
    event: ProcessEvent,
    *,
    raise_on_conflict: bool = False,
) -> str:
    existing = conn.execute(
        "SELECT event_fingerprint FROM process_events WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    if existing is not None:
        if str(existing[0]) == event.event_fingerprint:
            return "equal"
        conflict = ProcessEventIntegrityConflict(
            conflict_id=str(uuid.uuid4()),
            process_type=event.process_type,
            process_id=event.process_id,
            event_id=event.event_id,
            reason="fingerprint_mismatch",
            evidence_json=json.dumps(
                {
                    "existing_fingerprint": str(existing[0]),
                    "incoming_fingerprint": event.event_fingerprint,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            recorded_at=datetime.datetime.now(datetime.timezone.utc),
        )
        conn.execute(
            """
            INSERT INTO process_event_integrity_conflicts(
                conflict_id, process_type, process_id, event_id, reason, evidence_json, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conflict.conflict_id,
                conflict.process_type,
                conflict.process_id,
                conflict.event_id,
                conflict.reason,
                conflict.evidence_json,
                conflict.recorded_at.isoformat(),
            ),
        )
        if raise_on_conflict:
            raise ValueError("process event fingerprint conflict")
        return "conflict"
    record = _process_event_record(event)
    conn.execute(
        """
        INSERT INTO process_events(
            schema_version, event_id, process_type, process_id, operation, state, level,
            message, payload_json, diagnostic_refs_json, trace_context_json, recorded_at,
            event_fingerprint
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(record[key] for key in (
            "schema_version", "event_id", "process_type", "process_id", "operation",
            "state", "level", "message", "payload_json", "diagnostic_refs_json",
            "trace_context_json", "recorded_at", "event_fingerprint"
        )),
    )
    return "inserted"


def _migrate_legacy_process_events(conn: sqlite3.Connection) -> None:
    migration_id = "local_pipeline_run_events_to_process_events_v1"
    if conn.execute(
        "SELECT 1 FROM process_event_migrations WHERE migration_id = ?",
        (migration_id,),
    ).fetchone():
        return
    table_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'local_pipeline_run_events'"
    ).fetchone()
    rows: list[sqlite3.Row] = []
    if table_exists:
        previous_factory = conn.row_factory
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT run_id, event_id, stage, level, message, payload_json, created_at
            FROM local_pipeline_run_events
            ORDER BY created_at, rowid
            """
        ).fetchall()
        conn.row_factory = previous_factory
        for row in rows:
            payload = _decode_json_or_none(row["payload_json"])
            if payload is None and row["payload_json"] is not None:
                payload = {"legacy_payload_json": str(row["payload_json"])}
            event = build_process_event(
                process_type="pipeline",
                process_id=str(row["run_id"]),
                operation=str(row["stage"]),
                state="recorded",
                level=str(row["level"]),
                message=str(row["message"]),
                payload=payload,
                event_id=str(row["event_id"]),
                recorded_at=datetime.datetime.fromisoformat(str(row["created_at"])),
            )
            _insert_process_event(conn, event)
    source_identity = [
        [str(row["run_id"]), str(row["event_id"]), str(row["created_at"])]
        for row in rows
    ]
    conn.execute(
        """
        INSERT INTO process_event_migrations(
            migration_id, completed_at, source_row_count, source_fingerprint
        ) VALUES (?, ?, ?, ?)
        """,
        (
            migration_id,
            datetime.datetime.now(datetime.timezone.utc).isoformat(),
            len(rows),
            hashlib.sha256(
                json.dumps(source_identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
        ),
    )


def _process_event_journal_dir(process_type: str, process_id: str) -> Path:
    identity = json.dumps(
        [str(process_type), str(process_id)],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return _local_event_history_dir() / hashlib.sha256(identity).hexdigest()


def _process_event_journal_file(event: ProcessEvent) -> Path:
    event_name = hashlib.sha256(event.event_id.encode("utf-8")).hexdigest()
    return _process_event_journal_dir(event.process_type, event.process_id) / f"{event_name}.json"


def _write_json_atomically(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_process_event_journal(event: ProcessEvent) -> None:
    path = _process_event_journal_file(event)
    if path.exists():
        existing = _process_event_from_record(json.loads(path.read_text(encoding="utf-8")))
        if existing.event_fingerprint == event.event_fingerprint:
            return
        conflict_path = path.parent / "_conflicts" / f"{uuid.uuid4().hex}.json"
        _write_json_atomically(
            conflict_path,
            {
                "conflict_id": conflict_path.stem,
                "process_type": event.process_type,
                "process_id": event.process_id,
                "event_id": event.event_id,
                "reason": "fingerprint_mismatch",
                "evidence_json": json.dumps(
                    {
                        "existing_fingerprint": existing.event_fingerprint,
                        "incoming_fingerprint": event.event_fingerprint,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                "recorded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            },
        )
        raise ValueError("process event journal fingerprint conflict")
    _write_json_atomically(path, _process_event_record(event))


def _read_process_event_journal(
    process_type: str, process_id: str
) -> tuple[list[tuple[ProcessEvent, Path]], list[ProcessEventIntegrityConflict]]:
    directory = _process_event_journal_dir(process_type, process_id)
    events: list[tuple[ProcessEvent, Path]] = []
    conflicts: list[ProcessEventIntegrityConflict] = []
    if not directory.exists():
        return events, conflicts
    for path in sorted(directory.glob("*.json")):
        try:
            events.append((_process_event_from_record(json.loads(path.read_text(encoding="utf-8"))), path))
        except FileNotFoundError:
            # Recovery may unlink the journal entry after glob() enumerates it.
            continue
        except Exception as exc:
            try:
                modified_at = datetime.datetime.fromtimestamp(path.stat().st_mtime, datetime.timezone.utc)
            except FileNotFoundError:
                # The malformed file was concurrently recovered/removed; it is no longer diagnostic.
                continue
            conflicts.append(ProcessEventIntegrityConflict(
                conflict_id=f"journal:{path.name}",
                process_type=process_type,
                process_id=process_id,
                event_id=None,
                reason="journal_malformed",
                evidence_json=json.dumps({"file": path.name, "error": str(exc)}, sort_keys=True),
                recorded_at=modified_at,
            ))
    conflict_dir = directory / "_conflicts"
    if conflict_dir.exists():
        for path in sorted(conflict_dir.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                conflicts.append(ProcessEventIntegrityConflict(
                    conflict_id=str(record["conflict_id"]),
                    process_type=str(record["process_type"]),
                    process_id=str(record["process_id"]),
                    event_id=record.get("event_id"),
                    reason=str(record["reason"]),
                    evidence_json=str(record["evidence_json"]),
                    recorded_at=datetime.datetime.fromisoformat(str(record["recorded_at"])),
                ))
            except FileNotFoundError:
                continue
            except Exception as exc:
                try:
                    modified_at = datetime.datetime.fromtimestamp(path.stat().st_mtime, datetime.timezone.utc)
                except FileNotFoundError:
                    continue
                conflicts.append(ProcessEventIntegrityConflict(
                    conflict_id=f"journal-conflict:{path.name}",
                    process_type=process_type,
                    process_id=process_id,
                    event_id=None,
                    reason="journal_malformed",
                    evidence_json=json.dumps({"file": path.name, "error": str(exc)}, sort_keys=True),
                    recorded_at=modified_at,
                ))
    return events, conflicts


def recover_process_event_journal(process_type: str, process_id: str) -> dict[str, Any]:
    db_path = Path(_local_sqlite_path())
    journal_events, conflicts = _read_process_event_journal(process_type, process_id)
    journal_dir = _process_event_journal_dir(process_type, process_id)
    pending_count = sum(1 for _ in journal_dir.glob("*.json")) if journal_dir.exists() else 0
    diagnostics = [
        {"conflict_id": conflict.conflict_id, "reason": conflict.reason}
        for conflict in conflicts
    ]
    if not journal_events or not db_path.exists():
        return {"recovered": 0, "pending": pending_count, "diagnostics": diagnostics}
    replayed: list[Path] = []
    with _sqlite_connection(db_path) as conn:
        conn.row_factory = sqlite3.Row
        _require_process_event_tables(conn)
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        for event, path in journal_events:
            try:
                disposition = _insert_process_event(conn, event)
                if disposition in {"inserted", "equal"}:
                    replayed.append(path)
                else:
                    diagnostics.append({"event_id": event.event_id, "reason": "fingerprint_conflict"})
            except Exception as exc:
                logger.warning(
                    "process event journal recovery failed for process_type=%s process_id=%s event_id=%s: %s",
                    process_type,
                    process_id,
                    event.event_id,
                    exc,
                )
                diagnostics.append({"event_id": event.event_id, "reason": type(exc).__name__})
                continue
        conn.commit()
    for path in replayed:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "process event journal cleanup deferred for process_type=%s process_id=%s file=%s: %s",
                process_type,
                process_id,
                path.name,
                exc,
            )
            diagnostics.append({"event_id": path.stem, "reason": type(exc).__name__})
    return {
        "recovered": len(replayed),
        "pending": sum(1 for _ in journal_dir.glob("*.json")) if journal_dir.exists() else 0,
        "diagnostics": diagnostics,
    }


def recover_all_process_event_journals() -> dict[str, int]:
    root = _local_event_history_dir()
    recovered = pending = 0
    if not root.exists():
        return {"recovered": 0, "pending": 0}
    for path in root.glob("*/*.json"):
        try:
            event = _process_event_from_record(json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            continue
        except Exception:
            pending += 1
            continue
        if path.parent.name != _process_event_journal_dir(event.process_type, event.process_id).name:
            pending += 1
            continue
        result = recover_process_event_journal(event.process_type, event.process_id)
        recovered += result["recovered"]
        pending += result["pending"]
    return {"recovered": recovered, "pending": pending}


def append_process_event(
    event: ProcessEvent,
    *,
    conn: sqlite3.Connection | None = None,
    raise_on_conflict: bool = False,
) -> dict[str, str]:
    def apply_active_stage_event(conn: sqlite3.Connection) -> None:
        if event.process_type != "pipeline":
            return
        payload = _decode_json_or_none(event.payload_json)
        if not isinstance(payload, dict):
            return
        stage_id: str | None = None
        event_total = 0
        event_completed = None
        if event.operation == "layer4_cv_generation_started":
            artifact_refs = payload.get("artifact_refs")
            input_snapshot = payload.get("input_snapshot")
            if (
                payload.get("event_name") != "cv_generation_started"
                or not isinstance(artifact_refs, dict)
                or str(artifact_refs.get("stage_id") or "") != "cv_generation"
                or not isinstance(input_snapshot, dict)
            ):
                return
            stage_id = "cv-generation"
            try:
                event_total = int(input_snapshot.get("generation_total") or 0)
            except (TypeError, ValueError):
                event_total = 0
        elif event.operation == "enrich_heartbeat":
            if str(payload.get("phase") or "").strip().lower() not in {
                "work_start", "batch_start", "work_progress", "batch_progress"
            }:
                return
            stage_id = "enrichment"
            try:
                event_total = int(payload.get("fresh_jobs_total") or 0)
            except (TypeError, ValueError):
                event_total = 0
            completed = payload.get("fresh_jobs_completed")
            if type(completed) is int and 0 <= completed <= event_total:
                event_completed = completed
        else:
            return

        row = conn.execute(
            """SELECT p.backend_status, s.status, s.progress_completed, s.progress_total,
                      s.started_at, s.finished_at
               FROM pipeline_runs p
               JOIN run_stage_executions s ON s.run_id=p.run_id
               WHERE p.run_id=? AND s.stage_id=?""",
            (event.process_id, stage_id),
        ).fetchone()
        if row is None or str(row[0]) not in {"queued", "running", "cancelling"}:
            return
        stage_status = str(row[1])
        if stage_status not in {"pending", "skipped", "running"}:
            return

        recorded_at = event.recorded_at.isoformat()
        next_completed = 0 if stage_status == "skipped" else int(row[2] or 0)
        next_total = event_total if event_total > 0 else int(row[3] or 0)
        if event_completed is not None:
            next_completed = max(next_completed, event_completed)
        if stage_id == "enrichment":
            next_total = max(next_total, next_completed)
        next_started_at = recorded_at if stage_status == "skipped" else str(row[4] or recorded_at)
        next_finished_at = None if stage_status == "skipped" else row[5]
        if (
            stage_status == "running"
            and next_completed == int(row[2] or 0)
            and next_total == int(row[3] or 0)
            and next_started_at == row[4]
            and next_finished_at == row[5]
        ):
            return
        conn.execute(
            """UPDATE run_stage_executions
               SET status='running', progress_completed=?, progress_total=?,
                   started_at=?, finished_at=?, row_revision=row_revision+1
               WHERE run_id=? AND stage_id=?
                 AND status IN ('pending', 'skipped', 'running')""",
            (
                next_completed,
                next_total,
                next_started_at,
                next_finished_at,
                event.process_id,
                stage_id,
            ),
        )

    if conn is not None:
        _require_process_event_tables(conn)
        disposition = _insert_process_event(
            conn, event, raise_on_conflict=raise_on_conflict
        )
        if disposition == "inserted":
            apply_active_stage_event(conn)
        return {
            "persistence_status": "persisted" if disposition != "conflict" else "failed",
            "degradation_reason": "none" if disposition != "conflict" else "event_fingerprint_conflict",
            "persistence_backend": "sqlite",
        }
    db_path = Path(_local_sqlite_path())
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with _sqlite_connection(db_path) as local_conn:
            _require_process_event_tables(local_conn)
            disposition = _insert_process_event(
                local_conn,
                event,
                raise_on_conflict=raise_on_conflict,
            )
            if disposition == "inserted":
                apply_active_stage_event(local_conn)
            local_conn.commit()
    except Exception as exc:
        logger.warning(
            "process event sqlite persistence degraded for process_type=%s process_id=%s: %s",
            event.process_type,
            event.process_id,
            exc,
        )
        try:
            _write_process_event_journal(event)
            return {
                "persistence_status": "persisted",
                "degradation_reason": "sqlite_event_insert_failed",
                "persistence_backend": "journal",
            }
        except Exception as file_exc:
            logger.warning(
                "process event journal persistence degraded for process_type=%s process_id=%s: %s",
                event.process_type,
                event.process_id,
                file_exc,
            )
            return {
                "persistence_status": "failed",
                "degradation_reason": "event_insert_failed_no_local_fallback",
                "persistence_backend": "none",
            }
    try:
        recover_process_event_journal(event.process_type, event.process_id)
    except Exception as exc:
        logger.warning(
            "process event journal recovery deferred for process_type=%s process_id=%s: %s",
            event.process_type,
            event.process_id,
            exc,
        )
    return {
        "persistence_status": "persisted" if disposition != "conflict" else "failed",
        "degradation_reason": "none" if disposition != "conflict" else "event_fingerprint_conflict",
        "persistence_backend": "sqlite",
    }


def get_process_events(
    process_type: str,
    process_id: str,
    *,
    limit: int = 200,
    cursor: str | None = None,
    direction: str = "after",
    include_deliveries: bool = True,
    include_conflicts: bool = True,
) -> dict[str, Any]:
    normalized_limit = max(1, min(int(limit), 500))
    if direction not in {"after", "before"}:
        raise ValueError("invalid_direction")
    db_path = Path(_local_sqlite_path())
    if not db_path.exists():
        return {"events": [], "integrity_conflicts": [], "integrity_conflict_count": 0, "deliveries": [],
                "total_count": 0, "next_cursor": None, "before_cursor": None, "after_cursor": None,
                "pending_recovery_count": 0}
    cursor_key: tuple[datetime.datetime, str] | None = None
    if cursor:
        try:
            padding = "=" * (-len(cursor) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(cursor + padding).decode("utf-8"))
            if (
                not isinstance(decoded, dict)
                or decoded.get("v") != 1
                or decoded.get("process_type") != process_type
                or decoded.get("process_id") != process_id
                or not str(decoded.get("event_id") or "").strip()
            ):
                raise ValueError("invalid_cursor")
            cursor_key = (
                datetime.datetime.fromisoformat(str(decoded["recorded_at"])),
                str(decoded["event_id"]),
            )
        except (KeyError, TypeError, ValueError, UnicodeError) as exc:
            raise ValueError("invalid_cursor") from exc
    def encode_cursor(row: sqlite3.Row) -> str:
        payload = json.dumps({"v": 1, "process_type": process_type, "process_id": process_id,
                              "recorded_at": str(row["recorded_at"]), "event_id": str(row["event_id"])},
                             sort_keys=True, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")

    journal_dir = _process_event_journal_dir(process_type, process_id)
    with _sqlite_connection(db_path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        total_count = int(conn.execute(
            "SELECT COUNT(*) FROM process_events WHERE process_type=? AND process_id=?",
            (process_type, process_id),
        ).fetchone()[0])
        if include_conflicts:
            conflicts = [ProcessEventIntegrityConflict(
                conflict_id=str(row["conflict_id"]), process_type=process_type, process_id=process_id,
                event_id=row["event_id"], reason=str(row["reason"]), evidence_json=str(row["evidence_json"]),
                recorded_at=datetime.datetime.fromisoformat(str(row["recorded_at"])),
            ) for row in conn.execute(
                "SELECT * FROM process_event_integrity_conflicts WHERE process_type=? AND process_id=? ORDER BY recorded_at, conflict_id",
                (process_type, process_id),
            ).fetchall()]
            db_conflict_count = len(conflicts)
        else:
            conflicts = []
            db_conflict_count = int(conn.execute(
                "SELECT COUNT(*) FROM process_event_integrity_conflicts WHERE process_type=? AND process_id=?",
                (process_type, process_id),
            ).fetchone()[0])
        # Historical rows remain readable; new databases have no delivery queue.
        if include_deliveries and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='process_event_deliveries'"
        ).fetchone():
            deliveries = [dict(row) for row in conn.execute(
                "SELECT d.* FROM process_event_deliveries d JOIN process_events e ON e.event_id=d.event_id "
                "WHERE e.process_type=? AND e.process_id=? ORDER BY d.event_id, d.sink",
                (process_type, process_id),
            ).fetchall()]
        else:
            deliveries = []
        clause = ""
        params: list[Any] = [process_type, process_id]
        if cursor_key is not None:
            operator = "<" if direction == "before" else ">"
            clause = f" AND (recorded_at {operator} ? OR (recorded_at=? AND event_id {operator} ?))"
            params.extend((cursor_key[0].isoformat(), cursor_key[0].isoformat(), cursor_key[1]))
        order = "DESC" if direction == "before" else "ASC"
        page_rows = conn.execute(
            f"SELECT * FROM process_events WHERE process_type=? AND process_id=?{clause} "
            f"ORDER BY recorded_at {order}, event_id {order} LIMIT ?",
            (*params, normalized_limit + 1),
        ).fetchall()

        if journal_dir.exists():
            journal_events, journal_conflicts = _read_process_event_journal(process_type, process_id)
            journal_ids = list(dict.fromkeys(event.event_id for event, _path in journal_events))
            persisted_journal_ids: set[str] = set()
            for offset in range(0, len(journal_ids), 500):
                batch = journal_ids[offset:offset + 500]
                placeholders = ",".join("?" for _ in batch)
                persisted_journal_ids.update(
                    str(row[0]) for row in conn.execute(
                        f"SELECT event_id FROM process_events WHERE event_id IN ({placeholders})", batch
                    ).fetchall()
                )
            total_count += sum(event_id not in persisted_journal_ids for event_id in journal_ids)
            if journal_conflicts:
                journal_conflict_ids = list(dict.fromkeys(c.conflict_id for c in journal_conflicts))
                persisted_conflict_ids: set[str] = set()
                for offset in range(0, len(journal_conflict_ids), 500):
                    batch = journal_conflict_ids[offset:offset + 500]
                    placeholders = ",".join("?" for _ in batch)
                    persisted_conflict_ids.update(
                        str(row[0]) for row in conn.execute(
                            "SELECT conflict_id FROM process_event_integrity_conflicts "
                            f"WHERE process_type=? AND process_id=? AND conflict_id IN ({placeholders})",
                            (process_type, process_id, *batch),
                        ).fetchall()
                    )
                unpersisted_conflicts = [
                    conflict for conflict in journal_conflicts if conflict.conflict_id not in persisted_conflict_ids
                ]
                if include_conflicts:
                    conflicts.extend(unpersisted_conflicts)
                integrity_conflict_count = db_conflict_count + len(unpersisted_conflicts)
            else:
                integrity_conflict_count = db_conflict_count
            pending_count = sum(1 for _ in journal_dir.glob("*.json")) if journal_dir.exists() else 0
        else:
            integrity_conflict_count = db_conflict_count
            pending_count = 0

    has_more = len(page_rows) > normalized_limit
    bounded_rows = page_rows[:normalized_limit]
    if direction == "before":
        bounded_rows.reverse()
    page_events = [_process_event_from_record(dict(row)) for row in bounded_rows]
    after_cursor = encode_cursor(bounded_rows[-1]) if bounded_rows else None
    next_cursor = encode_cursor(bounded_rows[-1]) if direction == "after" and has_more and bounded_rows else None
    before_cursor = encode_cursor(bounded_rows[0]) if direction == "before" and has_more and bounded_rows else None
    return {
        "events": page_events,
        "integrity_conflicts": sorted(conflicts, key=lambda item: (item.recorded_at, item.conflict_id)) if include_conflicts else [],
        "integrity_conflict_count": integrity_conflict_count,
        "deliveries": deliveries,
        "total_count": total_count,
        "next_cursor": next_cursor,
        "before_cursor": before_cursor,
        "after_cursor": after_cursor,
        "has_more_before": bool(direction == "before" and has_more),
        "has_more_after": bool(direction == "after" and has_more),
        "pending_recovery_count": pending_count,
    }


def _local_event_history_dir() -> Path:
    raw = str(
        os.environ.get("FITCV_CP_LOCAL_EVENT_HISTORY_DIR")
        or "data/fitcv_cp_event_history"
    ).strip()
    return Path(raw)


def _local_event_history_file(run_id: str) -> Path:
    safe_run_id = "".join(ch for ch in str(run_id) if ch.isalnum() or ch in {"-", "_"})
    return _local_event_history_dir() / f"{safe_run_id}.jsonl"


def append_event(event: RunEvent, *_compat_args: Any, **_compat_kwargs: Any) -> dict[str, str]:
    payload = _decode_json_or_none(event.payload_json)
    if payload is None and event.payload_json is not None:
        payload = {"legacy_payload_json": str(event.payload_json)}
    process_event = build_process_event(
        process_type="pipeline",
        process_id=event.run_id,
        operation=event.stage,
        state="recorded",
        level=event.level,
        message=event.message,
        payload=payload,
        event_id=event.event_id,
    )
    return append_process_event(process_event)


def get_pipeline_run_row_revision(run_id: str) -> int | None:
    with _sqlite_connection(Path(_local_sqlite_path()), read_only=True) as conn:
        row = conn.execute(
            "SELECT row_revision FROM pipeline_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
    return int(row[0]) if row is not None else None


def update_run_settings_used(
    run_id: str,
    settings_used_json: str,
    *_compat_args: Any,
    **_compat_kwargs: Any,
) -> PersistenceResult:
    """Persist the immutable run-scoped settings-used snapshot."""
    return _update_pipeline_run_json_field_with_result(
        run_id=run_id,
        field_name="settings_used_json",
        field_value=settings_used_json,
        local_mutator=lambda existing: dataclasses.replace(
            existing, settings_used_json=settings_used_json
        ),
    )


def update_run_mapping_suggestions(
    run_id: str,
    mapping_suggestions_json: str,
    *_compat_args: Any,
    **_compat_kwargs: Any,
) -> PersistenceResult:
    """Persist the immutable run-scoped mapping suggestions snapshot."""
    return _update_pipeline_run_json_field_with_result(
        run_id=run_id,
        field_name="mapping_suggestions_json",
        field_value=mapping_suggestions_json,
        local_mutator=lambda existing: dataclasses.replace(
            existing, mapping_suggestions_json=mapping_suggestions_json
        ),
    )


def _legacy_run_event_rows(page: dict[str, Any]) -> list[RunEvent]:
    return [
        RunEvent(
            run_id=event.process_id,
            event_id=event.event_id,
            stage=event.operation,
            level=event.level,
            message=event.message,
            created_at=event.recorded_at,
            payload_json=event.payload_json,
        )
        for event in page["events"]
    ]


def get_events(run_id: str, *_compat_args: Any, **_compat_kwargs: Any) -> list[RunEvent]:
    page = get_process_events(
        "pipeline", run_id, limit=500, include_deliveries=False, include_conflicts=False,
    )
    return _legacy_run_event_rows(page)


def get_all_run_events(run_id: str) -> list[RunEvent]:
    """Export all committed events using the same read-only cursor as the UI."""
    events: list[RunEvent] = []
    cursor: str | None = None
    while True:
        page = get_process_events(
            "pipeline", run_id, limit=500, cursor=cursor, direction="after",
            include_deliveries=False, include_conflicts=False,
        )
        events.extend(_legacy_run_event_rows(page))
        next_cursor = page.get("next_cursor")
        if not next_cursor:
            # Canonical reads count pending journal entries but do not expose
            # uncommitted bodies. Never force recovery from a read/export path.
            if page.get("pending_recovery_count") and len(events) < int(page.get("total_count") or 0):
                logger.warning("[run_id=%s] Event export contains committed events; journal recovery remains pending", run_id)
            return events
        if next_cursor == cursor:
            raise RuntimeError("run_event_export_cursor_not_advanced")
        cursor = str(next_cursor)


def get_run_retry_state_events(
    run_id: str, attempt_id: str, *, database_path: Path | None = None
) -> list[RunEvent]:
    """Fetch current retry decisions for one attempt without paging audit history."""
    path = database_path or Path(_local_sqlite_path())
    if not path.exists():
        return []
    with _sqlite_connection(path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT process_id, event_id, operation, level, message, recorded_at, payload_json
               FROM process_events
               WHERE process_type='pipeline' AND process_id=?
                 AND operation IN ('run_retry_intent','run_retry_publication','run_retry_deferred')
                 AND CASE WHEN json_valid(payload_json)
                          THEN json_extract(payload_json, '$.attempt_id') END=?
               ORDER BY recorded_at, event_id""",
            (run_id, attempt_id),
        ).fetchall()
    return [
        RunEvent(
            run_id=str(row["process_id"]), event_id=str(row["event_id"]),
            stage=str(row["operation"]), level=str(row["level"]),
            message=str(row["message"]),
            created_at=datetime.datetime.fromisoformat(str(row["recorded_at"])),
            payload_json=row["payload_json"],
        )
        for row in rows
    ]


def get_run_reconciliation_events(
    run_id: str, *, database_path: Path | None = None
) -> list[RunEvent]:
    """Fetch latest event state only for attempts missing normalized rows."""
    path = database_path or Path(_local_sqlite_path())
    if not path.exists():
        return []
    with _sqlite_connection(path, read_only=True) as conn:
        rows = conn.execute(
            """WITH ranked_events AS (
                   SELECT process_id, event_id, operation, level, message, recorded_at, payload_json,
                          CASE WHEN operation='run_attempt'
                               THEN json_extract(payload_json, '$.attempt.attempt_id')
                               ELSE json_extract(payload_json, '$.attempt_id') END AS attempt_id,
                          ROW_NUMBER() OVER (
                              PARTITION BY operation,
                                  CASE WHEN operation='run_attempt'
                                       THEN json_extract(payload_json, '$.attempt.attempt_id')
                                       ELSE json_extract(payload_json, '$.attempt_id') END
                              ORDER BY recorded_at DESC, event_id DESC
                          ) AS event_rank
                   FROM process_events
                   WHERE process_type='pipeline' AND process_id=?
                     AND operation IN (
                         'run_attempt', 'run_attempt_failure_intent', 'run_reconcile_diagnostic'
                     )
                     AND json_valid(payload_json)
               )
               SELECT e.process_id, e.event_id, e.operation, e.level, e.message,
                      e.recorded_at, e.payload_json
               FROM ranked_events AS e
               WHERE e.event_rank=1 AND e.attempt_id IS NOT NULL
                 AND NOT EXISTS (
                     SELECT 1 FROM run_attempts AS a
                     WHERE a.run_id=? AND a.attempt_id=e.attempt_id
                 )
               ORDER BY e.recorded_at DESC, e.event_id DESC""",
            (run_id, run_id),
        ).fetchall()
    return [
        RunEvent(
            run_id=str(row[0]), event_id=str(row[1]), stage=str(row[2]),
            level=str(row[3]), message=str(row[4]),
            created_at=datetime.datetime.fromisoformat(str(row[5])), payload_json=row[6],
        )
        for row in rows
    ]


def _resolve_effective_reuse_scope(
    source_run_status: Any,
    stored_scope: Any,
) -> str:
    """Resolve authoritative source scope from run status when linked, else stored scope."""
    run_status = str(source_run_status or "").strip().lower()
    if run_status:
        if run_status == "succeeded":
            return "succeeded"
        if run_status == "awaiting_continue":
            return "checkpointed"
        return ""
    return str(stored_scope or "").strip().lower()


def _sql_run_scope_predicate(source_scope: str | None, *, run_alias: str = "pr") -> str | None:
    """Return SQL filter for pipeline_runs lifecycle eligibility, or None if invalid scope."""
    normalized = str(source_scope or "succeeded_or_checkpointed").strip().lower()
    if normalized in {"succeeded_only", "succeeded"}:
        return f"({run_alias}.run_id IS NULL OR {run_alias}.backend_status = 'succeeded')"
    if normalized == "succeeded_or_checkpointed":
        return f"({run_alias}.run_id IS NULL OR {run_alias}.backend_status IN ('succeeded', 'awaiting_continue'))"
    if normalized in {"checkpointed", "awaiting_continue"}:
        return f"({run_alias}.run_id IS NULL OR {run_alias}.backend_status = 'awaiting_continue')"
    return None


DEFAULT_CV_REUSE_PAGE_SIZE = 100
DEFAULT_RANKING_REUSE_BATCH_SIZE = 100
RANKING_REUSE_FIXED_QUERY_OVERHEAD = 1
_CV_REUSE_FP_CHUNK_SIZE = 400
_UNSET_CURSOR = object()


def _verify_cv_reuse_candidate_row(
    row_dict: dict[str, Any],
    *,
    candidate_identity: str | None,
    config_fingerprint: str | None,
    policy_fingerprint: str | None,
    source_scope: str | None,
    effective_scope_policy: str,
    allowed_scopes: tuple[str, ...],
    require_identity_match: bool,
) -> dict[str, Any] | None:
    fingerprint = str(row_dict.get("cv_generation_input_fingerprint") or "").strip()
    if not fingerprint:
        return None
    input_snapshot = _decode_json_or_none(row_dict.get("input_snapshot_json"))
    reuse_identity = (
        dict(input_snapshot.get("reuse_identity") or {})
        if isinstance(input_snapshot, dict) and isinstance(input_snapshot.get("reuse_identity"), dict)
        else {}
    )
    effective_scope = _resolve_effective_reuse_scope(
        row_dict.get("source_run_status"),
        reuse_identity.get("scope"),
    )
    row_candidate_identity = str(
        reuse_identity.get("candidate_identity")
        or row_dict.get("source_profile_revision")
        or ""
    ).strip()
    row_config_fingerprint = str(
        reuse_identity.get("config_fingerprint")
        or row_dict.get("source_settings_revision")
        or ""
    ).strip()
    row_policy_fingerprint = str(reuse_identity.get("policy_fingerprint") or "").strip()

    if require_identity_match:
        expected_key = build_indexed_reuse_key(
            stage="cv_generation",
            input_fingerprint=fingerprint,
            candidate_identity=candidate_identity,
            config_fingerprint=config_fingerprint,
            policy_fingerprint=policy_fingerprint,
            scope=effective_scope_policy,
        )
        matched, _reason = verify_indexed_reuse_candidate(
            expected_key,
            {
                "stage": str(reuse_identity.get("stage") or "cv_generation"),
                "input_fingerprint": fingerprint,
                "candidate_identity": row_candidate_identity,
                "config_fingerprint": row_config_fingerprint,
                "policy_fingerprint": row_policy_fingerprint,
                "scope": effective_scope,
                "generation_status": row_dict.get("generation_status"),
            },
            allowed_scopes=allowed_scopes,
            allowed_statuses=("generated",),
        )
        if not matched:
            return None
    else:
        if candidate_identity is not None and row_candidate_identity != str(candidate_identity).strip():
            return None
        if config_fingerprint is not None and row_config_fingerprint != str(config_fingerprint).strip():
            return None
        if policy_fingerprint is not None and row_policy_fingerprint != str(policy_fingerprint).strip():
            return None
        if source_scope is not None:
            if not effective_scope or effective_scope not in allowed_scopes:
                return None
        elif row_dict.get("source_run_status") is not None and effective_scope not in allowed_scopes:
            return None

    return {
        "input_snapshot": input_snapshot if isinstance(input_snapshot, dict) else None,
        "reuse_identity": {
            **reuse_identity,
            "stage": str(reuse_identity.get("stage") or "cv_generation"),
            "input_fingerprint": fingerprint,
            "candidate_identity": row_candidate_identity,
            "config_fingerprint": row_config_fingerprint,
            "policy_fingerprint": row_policy_fingerprint,
            "scope": effective_scope,
        },
    }


def lookup_reusable_cv_versions_with_status(
    fingerprints: list[str],
    *_compat_args: Any,
    limit: int = 500,
    candidate_identity: str | None = None,
    config_fingerprint: str | None = None,
    policy_fingerprint: str | None = None,
    source_scope: str | None = None,
    require_identity_match: bool = False,
    page_size: int = DEFAULT_CV_REUSE_PAGE_SIZE,
    max_scan_rows: int | None = None,
    **_compat_kwargs: Any,
) -> dict[str, Any]:
    """Select eligible reusable CV versions across bounded keyset pages with explicit cap status."""
    normalized = list(
        dict.fromkeys(
            str(item or "").strip() for item in fingerprints if str(item or "").strip()
        )
    )
    empty_result = {
        "matches": {},
        "lookup_status": "complete",
        "source_exhausted": True,
        "scan_cap_reached": False,
        "rows_scanned": 0,
        "pages_scanned": 0,
    }
    if not normalized:
        return empty_result
    if candidate_identity is not None and not str(candidate_identity).strip():
        return empty_result
    if config_fingerprint is not None and not str(config_fingerprint).strip():
        return empty_result
    if policy_fingerprint is not None and not str(policy_fingerprint).strip():
        return empty_result
    if source_scope is not None and not eligible_source_scopes(source_scope):
        return empty_result
    if require_identity_match and not (
        str(candidate_identity or "").strip()
        and str(config_fingerprint or "").strip()
        and str(policy_fingerprint or "").strip()
        and eligible_source_scopes(source_scope)
    ):
        return empty_result

    effective_scope_policy = str(source_scope or "succeeded_or_checkpointed").strip().lower()
    allowed_scopes = eligible_source_scopes(effective_scope_policy)
    if not allowed_scopes:
        return empty_result

    db_path = Path(_local_sqlite_path())
    if not db_path.exists():
        return empty_result
    resolved_limit = max(1, min(int(limit or 500), 1000))
    target_distinct = min(resolved_limit, len(normalized))
    resolved_page_size = max(1, min(int(page_size or DEFAULT_CV_REUSE_PAGE_SIZE), 500))
    resolved_max_scan = int(max_scan_rows) if max_scan_rows is not None and int(max_scan_rows) > 0 else None

    rows_scanned = 0
    pages_scanned = 0
    scan_cap_reached = False
    source_exhausted = True
    matched_version_ids: list[str] = []
    matched_meta_by_version_id: dict[str, tuple[str, dict[str, Any]]] = {}
    matched_fingerprints: set[str] = set()
    hydrated: dict[str, dict[str, Any]] = {}

    with _sqlite_connection(db_path, read_only=True) as conn:
        present_tables = {
            str(row[0] or "")
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('cv_versions', 'pipeline_runs')"
            ).fetchall()
        }
        if "cv_versions" not in present_tables:
            return empty_result
        cv_columns = {
            str(row[1] or "")
            for row in conn.execute("PRAGMA table_info(cv_versions)").fetchall()
        }
        required_cv_columns = {
            "version_id",
            "cv_generation_input_fingerprint",
            "generation_status",
            "submission_clearance",
            "cv_markdown",
        }
        if not (required_cv_columns <= cv_columns):
            return empty_result
        has_pipeline_runs = "pipeline_runs" in present_tables
        scope_predicate = _sql_run_scope_predicate(effective_scope_policy) if has_pipeline_runs else None
        if has_pipeline_runs and scope_predicate is None:
            return empty_result

        scan_select_parts = [
            "cv.version_id",
            "cv.run_id",
            "cv.generated_at",
            "cv.cv_generation_input_fingerprint",
            "cv.generation_status",
            "cv.submission_clearance",
            "cv.source_profile_revision" if "source_profile_revision" in cv_columns else "NULL AS source_profile_revision",
            "cv.source_settings_revision" if "source_settings_revision" in cv_columns else "NULL AS source_settings_revision",
            "cv.input_snapshot_json" if "input_snapshot_json" in cv_columns else "NULL AS input_snapshot_json",
            "cv.input_checksum" if "input_checksum" in cv_columns else "NULL AS input_checksum",
            "pr.backend_status AS source_run_status" if has_pipeline_runs else "NULL AS source_run_status",
        ]
        join_sql = "LEFT JOIN pipeline_runs pr ON pr.run_id = cv.run_id" if has_pipeline_runs else ""
        conn.row_factory = sqlite3.Row

        for chunk_start in range(0, len(normalized), _CV_REUSE_FP_CHUNK_SIZE):
            if len(matched_fingerprints) >= target_distinct:
                break
            fp_chunk = normalized[chunk_start : chunk_start + _CV_REUSE_FP_CHUNK_SIZE]
            base_where_parts = [
                f"cv.cv_generation_input_fingerprint IN ({','.join('?' for _ in fp_chunk)})",
                "cv.cv_generation_input_fingerprint IS NOT NULL",
                "trim(cv.cv_generation_input_fingerprint) != ''",
                "cv.generation_status = 'generated'",
                "cv.submission_clearance = 'eligible'",
                "cv.cv_markdown IS NOT NULL",
                "trim(cv.cv_markdown) != ''",
            ]
            if scope_predicate:
                base_where_parts.append(scope_predicate)

            cursor_generated_at: Any = _UNSET_CURSOR
            cursor_version_id: str | None = None
            while len(matched_fingerprints) < target_distinct:
                if resolved_max_scan is not None:
                    remaining_budget = resolved_max_scan - rows_scanned
                    if remaining_budget <= 0:
                        scan_cap_reached = True
                        source_exhausted = False
                        break
                    fetch_limit = min(resolved_page_size, remaining_budget)
                else:
                    fetch_limit = resolved_page_size

                where_parts = list(base_where_parts)
                params: list[Any] = list(fp_chunk)
                if cursor_generated_at is not _UNSET_CURSOR and cursor_version_id is not None:
                    if cursor_generated_at is None:
                        where_parts.append("(cv.generated_at IS NULL AND cv.version_id < ?)")
                        params.append(cursor_version_id)
                    else:
                        where_parts.append(
                            "((cv.generated_at < ?) OR (cv.generated_at = ? AND cv.version_id < ?) OR cv.generated_at IS NULL)"
                        )
                        params.extend([cursor_generated_at, cursor_generated_at, cursor_version_id])
                params.append(fetch_limit)

                page_rows = conn.execute(
                    f"""
                    SELECT {", ".join(scan_select_parts)}
                    FROM cv_versions cv
                    {join_sql}
                    WHERE {" AND ".join(where_parts)}
                    ORDER BY cv.generated_at DESC, cv.version_id DESC
                    LIMIT ?
                    """,
                    tuple(params),
                ).fetchall()
                pages_scanned += 1
                rows_scanned += len(page_rows)
                if not page_rows:
                    break

                for row in page_rows:
                    row_dict = dict(row)
                    fingerprint = str(row_dict.get("cv_generation_input_fingerprint") or "").strip()
                    if not fingerprint or fingerprint in matched_fingerprints:
                        continue
                    verified_meta = _verify_cv_reuse_candidate_row(
                        row_dict,
                        candidate_identity=candidate_identity,
                        config_fingerprint=config_fingerprint,
                        policy_fingerprint=policy_fingerprint,
                        source_scope=source_scope,
                        effective_scope_policy=effective_scope_policy,
                        allowed_scopes=allowed_scopes,
                        require_identity_match=require_identity_match,
                    )
                    if verified_meta is None:
                        continue
                    vid = str(row_dict["version_id"])
                    matched_fingerprints.add(fingerprint)
                    matched_version_ids.append(vid)
                    matched_meta_by_version_id[vid] = (fingerprint, verified_meta)
                    if len(matched_fingerprints) >= target_distinct:
                        break

                if len(matched_fingerprints) >= target_distinct:
                    break
                if len(page_rows) < fetch_limit:
                    break
                if resolved_max_scan is not None and rows_scanned >= resolved_max_scan:
                    scan_cap_reached = True
                    source_exhausted = False
                    break
                last_row = page_rows[-1]
                cursor_generated_at = last_row["generated_at"]
                cursor_version_id = str(last_row["version_id"])

            if scan_cap_reached:
                break

        if matched_version_ids:
            select_parts = [
                "cv.version_id",
                "cv.run_id",
                "cv.job_url",
                "cv.fit_classification",
                "cv.generated_at",
                "cv.cv_generation_model",
                "cv.cv_prompt_version",
                "cv.cv_schema_version",
                "cv.cv_structured_json",
                "cv.cv_markdown",
                "cv.cv_generation_input_fingerprint",
                "cv.cv_generation_reuse_status",
                "cv.quality_warnings_json",
                "cv.generation_status",
                "cv.submission_clearance",
                "cv.source_profile_revision" if "source_profile_revision" in cv_columns else "NULL AS source_profile_revision",
                "cv.source_settings_revision" if "source_settings_revision" in cv_columns else "NULL AS source_settings_revision",
                "cv.input_snapshot_json" if "input_snapshot_json" in cv_columns else "NULL AS input_snapshot_json",
                "cv.input_checksum" if "input_checksum" in cv_columns else "NULL AS input_checksum",
                "cv.content_checksum" if "content_checksum" in cv_columns else "NULL AS content_checksum",
                "cv.pdf_status" if "pdf_status" in cv_columns else "'pending' AS pdf_status",
                "cv.pdf_content_length" if "pdf_content_length" in cv_columns else "NULL AS pdf_content_length",
                "cv.pdf_content_checksum" if "pdf_content_checksum" in cv_columns else "NULL AS pdf_content_checksum",
                "cv.pdf_content_blob" if "pdf_content_blob" in cv_columns else "NULL AS pdf_content_blob",
                "pr.backend_status AS source_run_status" if has_pipeline_runs else "NULL AS source_run_status",
            ]
            rows_by_id = {
                str(r["version_id"]): dict(r)
                for r in conn.execute(
                    f"""
                    SELECT {", ".join(select_parts)}
                    FROM cv_versions cv
                    {join_sql}
                    WHERE cv.version_id IN ({",".join("?" for _ in matched_version_ids)})
                    """,
                    tuple(matched_version_ids),
                ).fetchall()
            }
            for vid in matched_version_ids:
                row_dict = rows_by_id.get(vid)
                if row_dict is None:
                    continue
                fingerprint, verified_meta = matched_meta_by_version_id[vid]
                row_dict["cv_structured"] = _decode_json_or_none(row_dict.get("cv_structured_json"))
                row_dict["quality_warnings"] = _decode_json_or_none(row_dict.get("quality_warnings_json"))
                row_dict["input_snapshot"] = verified_meta["input_snapshot"]
                row_dict["reuse_identity"] = verified_meta["reuse_identity"]
                hydrated[fingerprint] = row_dict

    if len(hydrated) >= target_distinct:
        source_exhausted = False
        scan_cap_reached = False

    return {
        "matches": hydrated,
        "lookup_status": "incomplete" if scan_cap_reached else "complete",
        "source_exhausted": source_exhausted,
        "scan_cap_reached": scan_cap_reached,
        "rows_scanned": rows_scanned,
        "pages_scanned": pages_scanned,
    }


def lookup_reusable_cv_versions(
    fingerprints: list[str],
    *_compat_args: Any,
    limit: int = 500,
    candidate_identity: str | None = None,
    config_fingerprint: str | None = None,
    policy_fingerprint: str | None = None,
    source_scope: str | None = None,
    require_identity_match: bool = False,
    page_size: int = DEFAULT_CV_REUSE_PAGE_SIZE,
    max_scan_rows: int | None = None,
    **_compat_kwargs: Any,
) -> dict[str, dict[str, Any]]:
    return lookup_reusable_cv_versions_with_status(
        fingerprints,
        limit=limit,
        candidate_identity=candidate_identity,
        config_fingerprint=config_fingerprint,
        policy_fingerprint=policy_fingerprint,
        source_scope=source_scope,
        require_identity_match=require_identity_match,
        page_size=page_size,
        max_scan_rows=max_scan_rows,
    )["matches"]


def store_reusable_stage_entries(
    entries: list[dict[str, Any]],
    *_compat_args: Any,
    **_compat_kwargs: Any,
) -> int:
    """Persist validated indexed stage reuse entries keyed by 5-dimension reuse identity."""
    if not entries:
        return 0
    db_path = Path(_local_sqlite_path())
    if not db_path.exists():
        return 0
    prepared: list[tuple[str, str, str, str, str, str, str, str | None, str, str, str, str]] = []
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            continue
        result_status = str(entry.get("result_status") or "valid").strip().lower()
        if not result_status:
            continue
        key = build_indexed_reuse_key(
            stage=str(entry.get("stage_id") or entry.get("stage") or ""),
            input_fingerprint=str(entry.get("input_fingerprint") or ""),
            candidate_identity=str(entry.get("candidate_identity") or ""),
            config_fingerprint=str(entry.get("config_fingerprint") or ""),
            policy_fingerprint=str(entry.get("policy_fingerprint") or ""),
            scope=str(entry.get("scope") or ""),
        )
        if key is None:
            continue
        prepared.append(
            (
                key.reuse_key,
                key.stage,
                key.input_fingerprint,
                key.candidate_identity,
                key.config_fingerprint,
                key.policy_fingerprint,
                key.scope,
                str(entry.get("source_run_id") or "").strip() or None,
                result_status,
                json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                now,
                now,
            )
        )
    if not prepared:
        return 0
    with _sqlite_connection(db_path) as conn:
        has_table = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'stage_reuse_entries' LIMIT 1"
            ).fetchone()
            is not None
        )
        if not has_table:
            # Reuse schema objects are installed by startup/migration. Creating
            # them here adds DDL and writer-lock work to ordinary reuse writes.
            return 0
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(
                """
                INSERT INTO stage_reuse_entries (
                    reuse_key, stage_id, input_fingerprint, candidate_identity,
                    config_fingerprint, policy_fingerprint, scope, source_run_id,
                    result_status, payload_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(reuse_key) DO UPDATE SET
                    source_run_id=excluded.source_run_id,
                    result_status=excluded.result_status,
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                """,
                prepared,
            )
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    return len(prepared)


def lookup_reusable_stage_results(
    stage_id: str,
    input_fingerprints: list[str],
    *,
    candidate_identity: str | None = None,
    config_fingerprint: str | None = None,
    policy_fingerprint: str | None = None,
    source_scope: str | None = None,
    allowed_statuses: tuple[str, ...] = ("valid",),
    limit: int = 500,
    batch_size: int = DEFAULT_RANKING_REUSE_BATCH_SIZE,
) -> dict[str, dict[str, Any]]:
    """Perform bounded batched indexed lookup of reusable stage results matching all 5 identity dimensions.

    Query budget for N unique fingerprints and batch size B (1 <= B <= 500):
    at most ceil(N / B) indexed stage_reuse_entries queries plus RANKING_REUSE_FIXED_QUERY_OVERHEAD (1)
    table-discovery query over a single read-only SQLite connection.
    """
    stage_val = str(stage_id or "").strip()
    normalized = list(
        dict.fromkeys(
            str(item or "").strip()
            for item in input_fingerprints
            if str(item or "").strip()
        )
    )
    cand_val = str(candidate_identity or "").strip()
    cfg_val = str(config_fingerprint or "").strip()
    pol_val = str(policy_fingerprint or "").strip()
    scope_val = str(source_scope or "").strip().lower()
    allowed_scopes = eligible_source_scopes(scope_val)
    statuses = tuple(
        dict.fromkeys(str(item or "").strip().lower() for item in allowed_statuses if str(item or "").strip())
    )
    if (
        not stage_val
        or not normalized
        or not cand_val
        or not cfg_val
        or not pol_val
        or not allowed_scopes
        or not statuses
    ):
        return {}
    db_path = Path(_local_sqlite_path())
    if not db_path.exists():
        return {}
    # The requested fingerprint set is the natural bound. A fixed 1,000-row
    # ceiling silently drops valid identities from larger resumed runs.
    resolved_limit = max(1, min(int(limit or 500), len(normalized)))
    resolved_batch_size = max(1, min(int(batch_size or DEFAULT_RANKING_REUSE_BATCH_SIZE), 500))

    results: dict[str, dict[str, Any]] = {}
    with _sqlite_connection(db_path, read_only=True) as conn:
        present_tables = {
            str(row[0] or "")
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('stage_reuse_entries', 'pipeline_runs')"
            ).fetchall()
        }
        if "stage_reuse_entries" not in present_tables:
            return {}
        has_pipeline_runs = "pipeline_runs" in present_tables
        scope_predicate = _sql_run_scope_predicate(scope_val) if has_pipeline_runs else None
        if has_pipeline_runs and scope_predicate is None:
            return {}
        conn.row_factory = sqlite3.Row
        st_placeholders = ",".join("?" for _ in statuses)
        join_sql = "LEFT JOIN pipeline_runs pr ON pr.run_id = s.source_run_id" if has_pipeline_runs else ""
        select_run_cols = (
            "pr.backend_status AS source_run_status"
            if has_pipeline_runs
            else "NULL AS source_run_status"
        )
        scope_clause = f"AND {scope_predicate}" if scope_predicate else ""

        for batch_start in range(0, len(normalized), resolved_batch_size):
            if len(results) >= resolved_limit:
                break
            batch = normalized[batch_start : batch_start + resolved_batch_size]
            fp_placeholders = ",".join("?" for _ in batch)
            batch_sql_limit = min(max(len(batch) * max(len(statuses) * 2, 4), 4), 2000)
            rows = conn.execute(
                f"""
                SELECT
                    s.reuse_key,
                    s.stage_id,
                    s.input_fingerprint,
                    s.candidate_identity,
                    s.config_fingerprint,
                    s.policy_fingerprint,
                    s.scope,
                    s.source_run_id,
                    s.result_status,
                    s.payload_json,
                    s.created_at,
                    s.updated_at,
                    {select_run_cols}
                FROM stage_reuse_entries s
                {join_sql}
                WHERE s.stage_id = ?
                  AND s.input_fingerprint IN ({fp_placeholders})
                  AND s.candidate_identity = ?
                  AND s.config_fingerprint = ?
                  AND s.policy_fingerprint = ?
                  AND s.result_status IN ({st_placeholders})
                  {scope_clause}
                ORDER BY s.updated_at DESC, s.reuse_key DESC
                LIMIT ?
                """,
                (stage_val, *batch, cand_val, cfg_val, pol_val, *statuses, batch_sql_limit),
            ).fetchall()

            for row in rows:
                row_dict = dict(row)
                fp = str(row_dict.get("input_fingerprint") or "").strip()
                if not fp or fp in results:
                    continue
                effective_scope = _resolve_effective_reuse_scope(
                    row_dict.get("source_run_status"),
                    row_dict.get("scope"),
                )
                expected = build_indexed_reuse_key(
                    stage=stage_val,
                    input_fingerprint=fp,
                    candidate_identity=cand_val,
                    config_fingerprint=cfg_val,
                    policy_fingerprint=pol_val,
                    scope=scope_val,
                )
                matched, _reason = verify_indexed_reuse_candidate(
                    expected,
                    {
                        "stage_id": row_dict.get("stage_id"),
                        "input_fingerprint": fp,
                        "candidate_identity": row_dict.get("candidate_identity"),
                        "config_fingerprint": row_dict.get("config_fingerprint"),
                        "policy_fingerprint": row_dict.get("policy_fingerprint"),
                        "scope": effective_scope,
                        "result_status": row_dict.get("result_status"),
                    },
                    allowed_scopes=allowed_scopes,
                    allowed_statuses=statuses,
                )
                if not matched:
                    continue
                payload = _decode_json_or_none(row_dict.get("payload_json"))
                if not isinstance(payload, dict):
                    continue
                results[fp] = {
                    "reuse_key": str(row_dict.get("reuse_key") or ""),
                    "stage_id": stage_val,
                    "input_fingerprint": fp,
                    "candidate_identity": str(row_dict.get("candidate_identity") or ""),
                    "config_fingerprint": str(row_dict.get("config_fingerprint") or ""),
                    "policy_fingerprint": str(row_dict.get("policy_fingerprint") or ""),
                    "scope": effective_scope,
                    "source_run_id": row_dict.get("source_run_id"),
                    "result_status": str(row_dict.get("result_status") or ""),
                    "payload": payload,
                    "created_at": row_dict.get("created_at"),
                    "updated_at": row_dict.get("updated_at"),
                }
                if len(results) >= resolved_limit:
                    break
    return results




def insert_application_tracker_row(
    row: dict[str, Any],
    *_compat_args: Any,
    **_compat_kwargs: Any,
) -> list[Any]:
    db_path = Path(_local_sqlite_path())
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _sqlite_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS application_tracker (
                tracker_id TEXT PRIMARY KEY,
                job_url TEXT,
                cv_version_id TEXT,
                status TEXT,
                notes TEXT,
                updated_at TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO application_tracker (
                tracker_id,
                job_url,
                cv_version_id,
                status,
                notes,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                str(row.get("tracker_id") or ""),
                str(row.get("job_url") or ""),
                str(row.get("cv_version_id") or "") or None,
                str(row.get("status") or ""),
                str(row.get("notes") or ""),
                str(row.get("updated_at") or ""),
            ),
        )
        conn.commit()
    return []


def _run_name(run: PipelineRun) -> str:
    return (
        str(getattr(run, "run_name", "") or "").strip()
        or Path(str(run.jobs_path or "")).stem
        or run.run_id
    )[:120]


def _normalize_run_search_text(*values: Any) -> str:
    return unicodedata.normalize("NFKC", " ".join(str(value or "") for value in values)).casefold()


def _run_search_text_from_values(
    *, run_id: Any, run_name: Any, original_filename: Any = None,
    candidate_profile_id: Any = None, candidate_profile_name: Any = None,
    candidate_profile_source: Any = None,
) -> str:
    return _normalize_run_search_text(
        run_id, run_name, original_filename, candidate_profile_id,
        candidate_profile_name, candidate_profile_source,
    )


def _refresh_run_search_projection(conn: sqlite3.Connection, run_id: str) -> None:
    row = conn.execute(
        """
        SELECT p.run_id, p.run_name, p.compatibility_json,
               i.original_filename, i.candidate_profile_id, i.candidate_profile_name
        FROM pipeline_runs p LEFT JOIN run_inputs i ON i.run_id = p.run_id
        WHERE p.run_id=?
        """,
        (run_id,),
    ).fetchone()
    if row is None:
        return
    compatibility = _decode_json_or_none(row[2]) or {}
    conn.execute(
        "UPDATE pipeline_runs SET search_text_normalized=? WHERE run_id=?",
        (
            _run_search_text_from_values(
                run_id=row[0], run_name=row[1],
                original_filename=row[3],
                candidate_profile_id=row[4],
                candidate_profile_name=row[5],
                candidate_profile_source=compatibility.get("candidate_profile_source"),
            ),
            run_id,
        ),
    )


def _settings_revision(run: PipelineRun) -> str:
    payload = str(run.effective_settings_json or run.settings_used_json or "{}")
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _write_normalized_run(conn: sqlite3.Connection, run: PipelineRun, *, insert: bool, preserved_checkpoint: Any = ...) -> None:
    values = (
        _run_name(run), run.status.value, run.status_detail, run.triggered_by, run.trigger_source,
        run.run_mode, run.created_at.isoformat(), run.started_at.isoformat() if run.started_at else None,
        run.finished_at.isoformat() if run.finished_at else None,
        run.archived_at.isoformat() if run.archived_at else None, run.archived_by, run.queue_job_id,
        run.orchestration_backend, run.orchestration_run_id, int(run.total_jobs or 0),
        int(run.passed_filter or 0),
        int(
            run.rejected_jobs
            if run.rejected_jobs is not None
            else max(0, int(run.total_jobs or 0) - int(run.passed_filter or 0))
        ),
        int(run.cvs_generated or 0), int(run.progress_completed or 0),
        int(run.progress_total or len(PROTOTYPE_STAGES)), run.settings_used_json, _settings_revision(run), run.warning_json,
        run.error_stage, run.error_message, int(bool(run.partial_completion)),
        _pipeline_run_to_json(run, preserved_checkpoint=preserved_checkpoint), run.run_id,
    )
    if insert:
        conn.execute(
            """
            INSERT INTO pipeline_runs (
                run_name, backend_status, status_detail, triggered_by, trigger_source, trigger_mode,
                created_at, started_at, finished_at, archived_at, archived_by, queue_job_id,
                orchestration_backend, orchestration_run_id, total_jobs, passed_jobs, rejected_jobs,
                cvs_generated, progress_completed, progress_total, settings_used_json, settings_revision, warning_json,
                error_code, error_message, partial_completion, compatibility_json, run_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            values,
        )
        _refresh_run_search_projection(conn, run.run_id)
        return
    conn.execute(
        """
        UPDATE pipeline_runs SET
            run_name=?, backend_status=?, status_detail=?, triggered_by=?, trigger_source=?, trigger_mode=?,
            created_at=?, started_at=?, finished_at=?, archived_at=?, archived_by=?, queue_job_id=?,
            orchestration_backend=?, orchestration_run_id=?, total_jobs=?, passed_jobs=?, rejected_jobs=?,
            cvs_generated=?, progress_completed=?, progress_total=?, settings_used_json=?, settings_revision=?, warning_json=?,
            error_code=?, error_message=?, partial_completion=?, compatibility_json=?, row_revision=row_revision+1
        WHERE run_id=?
        """,
        values,
    )
    _refresh_run_search_projection(conn, run.run_id)


_RUN_SUMMARY_COLUMNS = (
    "run_id, run_name, backend_status, status_detail, triggered_by, trigger_source, "
    "trigger_mode, created_at, started_at, finished_at, archived_at, archived_by, "
    "queue_job_id, orchestration_backend, orchestration_run_id, total_jobs, passed_jobs, "
    "rejected_jobs, cvs_generated, progress_completed, progress_total, warning_json, "
    "error_code, error_message, partial_completion, row_revision, job_result_revision"
)

_ACTIVE_RUN_STATUS_SQL = "('queued', 'running', 'awaiting_continue', 'cancelling')"


def _normalized_run_summary_from_row(row: sqlite3.Row) -> PipelineRun:
    run = PipelineRun(
        run_id=str(row["run_id"]),
        run_name=str(row["run_name"]),
        status=RunStatus(str(row["backend_status"])),
        status_detail=row["status_detail"],
        triggered_by=str(row["triggered_by"] or ""),
        trigger_source=str(row["trigger_source"] or ""),
        run_mode=str(row["trigger_mode"] or "run_all"),
        jobs_path="",
        config_path="",
        created_at=_parse_dt(row["created_at"]) or datetime.datetime.now(datetime.timezone.utc),
        started_at=_parse_dt(row["started_at"]),
        finished_at=_parse_dt(row["finished_at"]),
        archived_at=_parse_dt(row["archived_at"]),
        archived_by=row["archived_by"],
        queue_job_id=row["queue_job_id"],
        orchestration_backend=row["orchestration_backend"],
        orchestration_run_id=row["orchestration_run_id"],
        total_jobs=int(row["total_jobs"] or 0),
        passed_filter=int(row["passed_jobs"] or 0),
        rejected_jobs=int(row["rejected_jobs"] or 0),
        cvs_generated=int(row["cvs_generated"] or 0),
        progress_completed=int(row["progress_completed"] or 0),
        progress_total=int(row["progress_total"] or 0),
        warning_json=row["warning_json"],
        error_stage=row["error_code"],
        error_message=row["error_message"],
        partial_completion=bool(row["partial_completion"]),
        job_result_revision=int(row["job_result_revision"] or 0),
    )
    setattr(run, "row_revision", int(row["row_revision"]))
    return run


def _run_summary_dict_from_row(row: sqlite3.Row) -> dict[str, Any]:
    status = RunStatus(str(row["backend_status"]))
    total_jobs = int(row["total_jobs"] or 0)
    passed_jobs = int(row["passed_jobs"] or 0)
    rejected_jobs = int(row["rejected_jobs"] or 0)
    return {
        "run_id": str(row["run_id"]),
        "run_name": str(row["run_name"]),
        "backend_status": status.value,
        "display_status": run_display_status(status),
        "status_detail": row["status_detail"],
        "triggered_by": str(row["triggered_by"] or ""),
        "trigger_source": str(row["trigger_source"] or ""),
        "run_mode": str(row["trigger_mode"] or "run_all"),
        "created_at": str(row["created_at"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "archived_at": row["archived_at"],
        "archived_by": row["archived_by"],
        "queue_job_id": row["queue_job_id"],
        "orchestration_backend": row["orchestration_backend"],
        "orchestration_run_id": row["orchestration_run_id"],
        "counts": {
            "total": total_jobs,
            "passed": passed_jobs,
            "rejected": rejected_jobs,
            "skipped": max(0, total_jobs - passed_jobs - rejected_jobs),
            "cvs_generated": int(row["cvs_generated"] or 0),
        },
        "progress": {
            "completed": int(row["progress_completed"] or 0),
            "total": int(row["progress_total"] or 0),
        },
        "warnings": _json_dict(row["warning_json"]),
        "errors": {"code": row["error_code"], "message": row["error_message"]},
        "partial_completion": bool(row["partial_completion"]),
        "row_revision": int(row["row_revision"]),
        "job_result_revision": int(row["job_result_revision"] or 0),
    }


def _normalized_run_from_row(row: sqlite3.Row, *, include_checkpoint: bool = True) -> PipelineRun | None:
    run = _pipeline_run_from_json(str(row["compatibility_json"]), include_checkpoint=include_checkpoint)
    if run is None:
        return None
    run.status = RunStatus(str(row["backend_status"]))
    run.run_name = str(row["run_name"])
    run.started_at = _parse_dt(row["started_at"])
    run.finished_at = _parse_dt(row["finished_at"])
    run.archived_at = _parse_dt(row["archived_at"])
    run.archived_by = row["archived_by"]
    run.queue_job_id = row["queue_job_id"]
    run.orchestration_backend = row["orchestration_backend"]
    run.orchestration_run_id = row["orchestration_run_id"]
    run.total_jobs = int(row["total_jobs"])
    run.passed_filter = int(row["passed_jobs"])
    run.rejected_jobs = int(row["rejected_jobs"])
    run.settings_used_json = row["settings_used_json"] or run.settings_used_json
    run.cvs_generated = int(row["cvs_generated"])
    run.error_stage = row["error_code"]
    run.error_message = row["error_message"]
    run.status_detail = row["status_detail"]
    run.warning_json = row["warning_json"]
    run.partial_completion = bool(row["partial_completion"])
    run.progress_completed = int(row["progress_completed"])
    run.progress_total = int(row["progress_total"])
    run.job_result_revision = int(row["job_result_revision"] or 0)
    setattr(run, "row_revision", int(row["row_revision"]))
    return run


def insert_run(run: PipelineRun, *_compat_args: Any, **_compat_kwargs: Any) -> None:
    if str(run.jobs_input_json or "").strip():
        try:
            jobs = json.loads(str(run.jobs_input_json))
        except (TypeError, ValueError) as exc:
            raise ValueError("jobs_input_invalid") from exc
        if not isinstance(jobs, list):
            raise ValueError("jobs_input_invalid")
        if not jobs:
            raise ValueError("jobs_input_empty")
        manifest = _json_dict(run.jobs_input_manifest_json)
        source_filenames = list(manifest.get("source_filenames") or [])
        profile = _json_dict(run.candidate_profile_json)
        create_run_bundle(
            run,
            input_resource={
                "original_filename": str(source_filenames[0] if source_filenames else Path(run.jobs_path).name),
                "media_type": str(manifest.get("media_type") or "application/json"),
                "byte_length": manifest.get("byte_length"),
                "sha256": manifest.get("sha256"),
                "jobs_snapshot_json": str(run.jobs_input_json),
                "jobs_manifest_json": str(run.jobs_input_manifest_json or "{}"),
                "candidate_profile_id": (
                    run.candidate_profile_source
                    if str(run.candidate_profile_source or "").startswith("candidate-")
                    else None
                ),
                "candidate_profile_revision": profile.get("revision"),
                "candidate_profile_name": str(profile.get("name") or profile.get("headline") or "Candidate Profile"),
                "candidate_profile_json": str(run.candidate_profile_json or "{}"),
                "settings_revision": _settings_revision(run),
                "settings_snapshot_json": str(run.effective_settings_json or "{}"),
            },
            jobs=[dict(job) for job in jobs if isinstance(job, dict)],
        )
        return
    stored_checkpoint = encode_checkpoint_for_storage(run.checkpoint_payload_json)
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        _require_control_plane_schema(conn)
        _require_process_event_tables(conn)
        _write_normalized_run(conn, dataclasses.replace(run), insert=True, preserved_checkpoint=stored_checkpoint)
        conn.commit()


def get_run(run_id: str, *_compat_args: Any, **_compat_kwargs: Any) -> Optional[PipelineRun]:
    path = Path(_local_sqlite_path())
    if not path.exists():
        return None
    with _sqlite_connection(path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        row = conn.execute("SELECT * FROM pipeline_runs WHERE run_id = ?", (run_id,)).fetchone()
    return _normalized_run_from_row(row) if row is not None else None


def get_run_metadata(run_id: str, *, database_path: Path | None = None) -> PipelineRun | None:
    """Hydrate lifecycle metadata without decoding or validating the checkpoint payload."""
    path = database_path or Path(_local_sqlite_path())
    if not path.exists():
        return None
    with _sqlite_connection(path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        row = conn.execute("SELECT * FROM pipeline_runs WHERE run_id = ?", (run_id,)).fetchone()
    return _normalized_run_from_row(row, include_checkpoint=False) if row is not None else None


def get_run_cancellation_state(run_id: str) -> dict[str, Any] | None:
    """Read only the persisted cancel request used by the worker poll loop."""
    path = Path(_local_sqlite_path())
    if not path.exists():
        return None
    with _sqlite_connection(path, read_only=True) as conn:
        _require_control_plane_schema(conn)
        row = conn.execute(
            """SELECT CASE WHEN json_valid(compatibility_json)
                       THEN json_extract(compatibility_json, '$.cancel_requested_at') END
                       AS cancel_requested_at
               FROM pipeline_runs WHERE run_id = ?""",
            (run_id,),
        ).fetchone()
    if row is None:
        return None
    return {"cancel_requested_at": row[0]}


def list_run_cv_generation_debug_snapshots(
    *, exclude_run_id: str | None = None, limit: int | None = 50
) -> list[dict[str, str]]:
    """Project only bounded recent historical CV debug snapshots for determinism checks."""
    path = Path(_local_sqlite_path())
    if not path.exists():
        return []
    clauses = [
        "json_valid(compatibility_json)",
        "json_type(compatibility_json, '$.cv_generation_debug_json') = 'text'",
        "length(trim(json_extract(compatibility_json, '$.cv_generation_debug_json'))) > 0",
    ]
    params: list[Any] = []
    if exclude_run_id:
        clauses.append("run_id <> ?")
        params.append(exclude_run_id)
    sql = (
        "SELECT run_id, json_extract(compatibility_json, '$.cv_generation_debug_json') "
        "AS cv_generation_debug_json FROM pipeline_runs WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at DESC, run_id DESC"
    )
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(1, int(limit)))
    with _sqlite_connection(path, read_only=True) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [
        {"run_id": str(row[0]), "cv_generation_debug_json": str(row[1])}
        for row in rows
        if row[1] is not None
    ]


def run_exists(run_id: str, *_compat_args: Any, **_compat_kwargs: Any) -> bool:
    path = Path(_local_sqlite_path())
    if not path.exists():
        return False
    with _sqlite_connection(path, read_only=True) as conn:
        _require_control_plane_schema(conn)
        return conn.execute(
            "SELECT 1 FROM pipeline_runs WHERE run_id = ? LIMIT 1", (run_id,)
        ).fetchone() is not None


def get_run_summary(run_id: str) -> dict[str, Any] | None:
    """Read operational summary columns and only the cancellation timestamp from compatibility data."""
    path = Path(_local_sqlite_path())
    if not path.exists():
        return None
    with _sqlite_connection(path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        row = conn.execute(
            f"SELECT {_RUN_SUMMARY_COLUMNS} FROM pipeline_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    return _run_summary_dict_from_row(row) if row is not None else None


def list_run_summaries(
    *,
    limit: int = 50,
    include_archived: bool = False,
    archived_only: bool = False,
) -> list[dict[str, Any]]:
    """List operational run summaries without decoding compatibility or artifact payloads."""
    path = Path(_local_sqlite_path())
    if not path.exists():
        return []
    where = "WHERE archived_at IS NOT NULL" if archived_only else "" if include_archived else "WHERE archived_at IS NULL"
    with _sqlite_connection(path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        rows = conn.execute(
            f"SELECT {_RUN_SUMMARY_COLUMNS} FROM pipeline_runs {where} ORDER BY created_at DESC, run_id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [_run_summary_dict_from_row(row) for row in rows]


def has_active_runs(*, include_archived: bool = False) -> bool:
    """Return True if any non-terminal active run exists without hydrating run objects."""
    path = Path(_local_sqlite_path())
    if not path.exists():
        return False
    archive_clause = "" if include_archived else " AND archived_at IS NULL"
    with _sqlite_connection(path, read_only=True) as conn:
        _require_control_plane_schema(conn)
        return conn.execute(
            f"SELECT 1 FROM pipeline_runs WHERE backend_status IN {_ACTIVE_RUN_STATUS_SQL}{archive_clause} LIMIT 1"
        ).fetchone() is not None


def list_active_run_ids(*, include_archived: bool = False, limit: int = 500) -> list[str]:
    """Return run_ids of active non-terminal runs without hydrating full run objects."""
    path = Path(_local_sqlite_path())
    if not path.exists():
        return []
    archive_clause = "" if include_archived else " AND archived_at IS NULL"
    with _sqlite_connection(path, read_only=True) as conn:
        _require_control_plane_schema(conn)
        rows = conn.execute(
            f"SELECT run_id FROM pipeline_runs WHERE backend_status IN {_ACTIVE_RUN_STATUS_SQL}{archive_clause} "
            "ORDER BY created_at DESC, run_id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [str(row[0]) for row in rows]


def list_actionable_runs(*, database_path: Path | None = None) -> list[PipelineRun]:
    """Hydrate active lifecycle metadata without validating restart payloads."""
    path = database_path or Path(_local_sqlite_path())
    if not path.exists():
        return []
    with _sqlite_connection(path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        rows = conn.execute(
            "SELECT compatibility_json, backend_status, run_name, started_at, finished_at, "
            "archived_at, archived_by, queue_job_id, orchestration_backend, "
            "orchestration_run_id, total_jobs, passed_jobs, rejected_jobs, settings_used_json, "
            "cvs_generated, error_code, error_message, status_detail, warning_json, "
            "partial_completion, progress_completed, progress_total, job_result_revision, "
            "row_revision FROM pipeline_runs "
            f"WHERE archived_at IS NULL AND backend_status IN {_ACTIVE_RUN_STATUS_SQL} "
            "ORDER BY created_at, run_id"
        ).fetchall()
    return [run for row in rows if (run := _normalized_run_from_row(row, include_checkpoint=False)) is not None]


def list_runs(
    *_compat_args: Any,
    limit: int = 50,
    include_archived: bool = False,
    archived_only: bool = False,
    include_compatibility: bool = True,
    **_compat_kwargs: Any,
) -> list[PipelineRun]:
    path = Path(_local_sqlite_path())
    if not path.exists():
        return []
    where = "WHERE archived_at IS NOT NULL" if archived_only else "" if include_archived else "WHERE archived_at IS NULL"
    columns = "*" if include_compatibility else _RUN_SUMMARY_COLUMNS
    with _sqlite_connection(path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        rows = conn.execute(
            f"SELECT {columns} FROM pipeline_runs {where} ORDER BY created_at DESC, run_id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    if not include_compatibility:
        return [_normalized_run_summary_from_row(row) for row in rows]
    return [run for row in rows if (run := _normalized_run_from_row(row)) is not None]


def _mutate_normalized_run(run_id: str, mutate: Callable[[PipelineRun], PipelineRun]) -> bool:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        row = conn.execute("SELECT * FROM pipeline_runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return False
        run = _normalized_run_from_row(row)
        if run is None:
            return False
        _write_normalized_run(conn, mutate(run), insert=False)
        conn.commit()
        return True


def _apply_run_status_in_conn(
    conn: sqlite3.Connection,
    run_id: str,
    status: RunStatus,
    *,
    started_at: Optional[datetime.datetime] = None,
    finished_at: Optional[datetime.datetime] = None,
    summary: Optional[dict[str, Any]] = None,
    error_message: Optional[str] = None,
    error_stage: Optional[str] = None,
    queue_job_id: str | None = None,
    clear_finished_at: bool = False,
    clear_started_at: bool = False,
    clear_error: bool = False,
    partial_completion: bool | None = None,
    progress_completed: int | None = None,
    progress_total: int | None = None,
    expected_row_revision: int | None = None,
    reset_stage_progress: bool = False,
    snapshot_fields: dict[str, Any] | None = None,
    checkpoint: dict[str, Any] | None = None,
    compatibility_fields: dict[str, Any] | None = None,
    job_result_revision_delta: int = 0,
    prepared_export_projection: dict[str, Any] | None = None,
) -> PersistenceResult:
    row = conn.execute(
        """SELECT run_id, backend_status, status_detail, started_at, finished_at,
                  error_code, error_message, partial_completion,
                  progress_completed, progress_total, total_jobs, passed_jobs,
                  rejected_jobs, cvs_generated, row_revision, compatibility_json,
                  CASE WHEN json_valid(compatibility_json)
                       THEN json_extract(compatibility_json, '$.results_export_json') END
                       AS prior_results_export_json,
                  results_export_dirty
           FROM pipeline_runs WHERE run_id = ?""",
        (run_id,),
    ).fetchone()
    if row is None:
        return _persistence_result("degraded", "run_not_found")
    if expected_row_revision is not None and int(row["row_revision"]) != int(expected_row_revision):
        return _persistence_result("degraded", "run_revision_conflict")

    next_started_at = row["started_at"]
    if started_at is not None:
        next_started_at = started_at.isoformat()
    if clear_started_at:
        next_started_at = None

    next_finished_at = row["finished_at"]
    if status is RunStatus.RUNNING:
        next_finished_at = None
    if finished_at is not None:
        next_finished_at = finished_at.isoformat()
    if clear_finished_at:
        next_finished_at = None

    next_error_message = None if clear_error else row["error_message"]
    next_error_stage = None if clear_error else row["error_code"]
    if error_message is not None:
        next_error_message = error_message
    if error_stage is not None:
        next_error_stage = error_stage

    next_partial = bool(partial_completion) if partial_completion is not None else bool(row["partial_completion"])
    next_progress_completed = (
        max(0, int(progress_completed)) if progress_completed is not None else int(row["progress_completed"] or 0)
    )
    next_progress_total = (
        max(0, int(progress_total))
        if progress_total is not None
        else int(row["progress_total"] or len(PROTOTYPE_STAGES))
    )
    stored_total_jobs = int(row["total_jobs"] or 0)
    stored_passed_jobs = int(row["passed_jobs"] or 0)
    stored_rejected_jobs = int(row["rejected_jobs"] or 0)
    next_total_jobs = stored_total_jobs
    next_passed_jobs = stored_passed_jobs
    next_rejected_jobs = stored_rejected_jobs
    next_cvs_generated = int(row["cvs_generated"] or 0)
    next_status_detail = row["status_detail"]
    ranked_value: int | None = None
    if summary:
        if summary.get("total_jobs") is not None:
            next_total_jobs = int(summary["total_jobs"])
        if summary.get("passed_filter") is not None and status not in {
            RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED
        }:
            next_passed_jobs = int(summary["passed_filter"])
        if summary.get("cvs_generated") is not None:
            next_cvs_generated = int(summary["cvs_generated"])
        if summary.get("ranked") is not None:
            ranked_value = int(summary["ranked"])

    if snapshot_fields:
        next_total_jobs = int(snapshot_fields.get("total_jobs", next_total_jobs))
        next_passed_jobs = int(snapshot_fields.get("passed_jobs", next_passed_jobs))
        next_rejected_jobs = int(snapshot_fields.get("rejected_jobs", next_rejected_jobs))
        next_cvs_generated = int(snapshot_fields.get("cvs_generated", next_cvs_generated))
        next_progress_completed = int(snapshot_fields.get("progress_completed", next_progress_completed))
        next_progress_total = int(snapshot_fields.get("progress_total", next_progress_total))
        next_partial = bool(snapshot_fields.get("partial_completion", next_partial))
        next_status_detail = str(snapshot_fields.get("status_detail", next_status_detail))
        snapshot_finished_at = snapshot_fields.get("finished_at")
        if snapshot_finished_at is not None:
            next_finished_at = row["finished_at"] or snapshot_finished_at

    if status is RunStatus.AWAITING_CONTINUE:
        terminal_counts = _terminal_counts_for_run(
            conn,
            run_id,
            None,
            stored_total=stored_total_jobs,
            stored_passed=stored_passed_jobs,
            stored_rejected=stored_rejected_jobs,
        )
        normalized_job_count = int(
            conn.execute("SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (run_id,)).fetchone()[0]
        )
        next_total_jobs = normalized_job_count or stored_total_jobs or next_total_jobs
        next_passed_jobs = terminal_counts["passed"]
        next_rejected_jobs = terminal_counts["rejected"]
        next_progress_total = len(PROTOTYPE_STAGES)

    terminal_result_job_ids: list[str] = []
    if status in {RunStatus.FAILED, RunStatus.CANCELLED}:
        effective_finished = finished_at or datetime.datetime.now(datetime.timezone.utc)
        terminal_job_status = (
            JobStageStatus.SKIPPED if status is RunStatus.CANCELLED else JobStageStatus.FAILED
        )
        terminal_result_job_ids = _materialize_terminal_job_results(
            conn,
            run_id,
            effective_finished,
            job_status=terminal_job_status,
            outcome_code="run_cancelled" if status is RunStatus.CANCELLED else "run_failed",
        )
        terminal_counts = _recomputed_terminal_counts(conn, run_id, None)
        total_jobs = int(
            conn.execute("SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (run_id,)).fetchone()[0]
        )
        if total_jobs:
            next_total_jobs = total_jobs
            next_passed_jobs = terminal_counts["passed"]
            next_rejected_jobs = terminal_counts["rejected"]
            next_partial = bool(next_partial or terminal_counts["passed"] or terminal_counts["rejected"])
            next_progress_completed = len(PROTOTYPE_STAGES)
            next_progress_total = len(PROTOTYPE_STAGES)
        conn.execute(
            """UPDATE run_stage_executions
               SET status=?, finished_at=COALESCE(finished_at, ?), row_revision=row_revision+1
               WHERE run_id=? AND status IN ('pending','running')""",
            (
                "cancelled" if status is RunStatus.CANCELLED else "failed",
                effective_finished.isoformat(),
                run_id,
            ),
        )

    if reset_stage_progress:
        conn.execute(
            """UPDATE run_stage_executions
               SET status='pending', progress_completed=0, progress_total=0,
                   passed_count=0, rejected_count=0, started_at=NULL, finished_at=NULL,
                   warning_json=NULL, error_code=NULL, error_message=NULL,
                   evidence_reference=NULL, row_revision=row_revision+1
               WHERE run_id=?""",
            (run_id,),
        )

    if status in {RunStatus.FAILED, RunStatus.CANCELLED}:
        job_result_revision_delta += _refresh_run_job_result_aggregates_in_conn(
            conn,
            run_id,
            run_job_ids=terminal_result_job_ids,
            defer_revision_update=True,
        )

    compat_assignments: list[str] = []
    compat_params: list[Any] = []
    canonical_stage_artifact_updated = False
    if status in {RunStatus.FAILED, RunStatus.CANCELLED}:
        raw_stage_artifacts = conn.execute(
            """SELECT COALESCE(NULLIF(json_extract(compatibility_json, '$.stage_transition_artifacts_json'), ''),
                               json_extract(compatibility_json, '$.stage_artifacts_json'))
               FROM pipeline_runs WHERE run_id=?""",
            (run_id,),
        ).fetchone()[0]
        terminal_stage_artifacts = _terminalize_stage_transition_artifacts(raw_stage_artifacts, status)
        compat_assignments.extend(["'$.checkpoint_status'", "?"])
        compat_params.append(status.value)
        if error_stage is not None:
            compat_assignments.extend(["'$.next_stage'", "?"])
            compat_params.append(error_stage)
        compat_assignments.extend(
            [
                "'$.stage_transition_artifacts_json'",
                "?",
            ]
        )
        compat_params.append(terminal_stage_artifacts)
        canonical_stage_artifact_updated = True
    if ranked_value is not None:
        compat_assignments.extend(["'$.ranked'", "?"])
        compat_params.append(ranked_value)

    compat_json_updates: dict[str, Any] = {}
    if checkpoint is not None:
        completed_stages = checkpoint.get("completed_stages")
        compat_json_updates.update({
            "checkpoint_status": checkpoint.get("checkpoint_status"),
            "next_stage": checkpoint.get("next_stage"),
            "last_completed_stage": checkpoint.get("last_completed_stage"),
            "completed_stages": json.dumps(completed_stages, ensure_ascii=False)
            if completed_stages is not None else None,
            "checkpoint_payload_json": checkpoint.get("checkpoint_payload_json"),
        })
    if compatibility_fields:
        for field_name in compatibility_fields:
            _validate_pipeline_runs_json_field_name(field_name)
        compat_json_updates.update(compatibility_fields)
    refresh_export_projection = False
    export_projection_structured_count: int | None = None
    prepared_export_proj_for_conn: dict[str, Any] | None = None
    if "results_export_json" in compat_json_updates:
        next_export_json = compat_json_updates["results_export_json"]
        if not isinstance(next_export_json, str):
            next_export_json = json.dumps(next_export_json, ensure_ascii=False, sort_keys=True, default=str)
        compat_json_updates["results_export_json"] = next_export_json
        current_export_json = (
            str(row["prior_results_export_json"])
            if row["prior_results_export_json"] is not None
            else None
        )
        current_dirty = bool(row["results_export_dirty"])
        prepped_matches_row = (
            prepared_export_projection is not None
            and int(row["row_revision"]) == prepared_export_projection["prelock_row_revision"]
            and current_export_json == prepared_export_projection["previous_export_json"]
            and current_dirty == prepared_export_projection["prelock_dirty"]
        )
        if prepped_matches_row:
            export_results_changed = bool(prepared_export_projection["export_results_changed"])
            prepared_export_proj_for_conn = prepared_export_projection["prepared_projection"]
        else:
            export_results_changed, _ = _export_results_changed(
                current_export_json, next_export_json
            )
        refresh_export_projection = export_results_changed or current_dirty
        if refresh_export_projection:
            if prepared_export_proj_for_conn is not None:
                export_projection_structured_count = int(
                    prepared_export_proj_for_conn["structured_stats"][0]
                )
            else:
                export_projection_structured_count = _structured_stats_in_conn(conn, run_id)[0]
        if export_results_changed:
            # Snapshot rows and their serialized export may both change in the
            # same lifecycle transaction. Count that as one revision event.
            job_result_revision_delta = max(job_result_revision_delta, 1)
    for field_name, field_value in compat_json_updates.items():
        compat_assignments.extend([
            f"'$.{field_name}'",
            "json(?)" if field_name == "completed_stages" and field_value is not None else "?",
        ])
        compat_params.append(field_value)
        if field_name == "stage_transition_artifacts_json":
            canonical_stage_artifact_updated = True

    settings_used = compat_json_updates.get("settings_used_json")
    effective_settings = compat_json_updates.get("effective_settings_json")
    extra_assignments: list[str] = []
    extra_params: list[Any] = []
    if queue_job_id is not None:
        extra_assignments.append("queue_job_id = ?")
        extra_params.append(queue_job_id)
    if export_projection_structured_count is not None:
        extra_assignments.extend(["projected_structured_count = ?", "results_export_dirty = 0"])
        extra_params.append(export_projection_structured_count)
    if "settings_used_json" in compat_json_updates:
        extra_assignments.extend([
            "settings_used_json = ?",
            "settings_revision = CASE WHEN length(trim(COALESCE(json_extract(compatibility_json, '$.effective_settings_json'), ''))) > 0 "
            "THEN settings_revision ELSE ? END",
        ])
        extra_params.extend([
            settings_used,
            hashlib.sha256(str(settings_used or "{}").encode("utf-8")).hexdigest(),
        ])
    elif "effective_settings_json" in compat_json_updates:
        extra_assignments.append("settings_revision = ?")
        extra_params.append(hashlib.sha256(str(effective_settings or "{}").encode("utf-8")).hexdigest())

    compat_sql = (
        (f", compatibility_json = json_remove(json_set(compatibility_json, {', '.join(compat_assignments)}), '$.stage_artifacts_json')"
         if canonical_stage_artifact_updated
         else f", compatibility_json = json_set(compatibility_json, {', '.join(compat_assignments)})")
        if compat_assignments
        else ""
    )
    if job_result_revision_delta:
        extra_assignments.append("job_result_revision = job_result_revision + ?")
        extra_params.append(int(job_result_revision_delta))
    extra_sql = f", {', '.join(extra_assignments)}" if extra_assignments else ""
    conn.execute(
        f"""
        UPDATE pipeline_runs SET
            backend_status = ?,
            started_at = ?,
            finished_at = ?,
            error_code = ?,
            error_message = ?,
            partial_completion = ?,
            progress_completed = ?,
            progress_total = ?,
            status_detail = ?,
            total_jobs = ?,
            passed_jobs = ?,
            rejected_jobs = ?,
            cvs_generated = ?,
            row_revision = row_revision + 1
            {compat_sql}{extra_sql}
        WHERE run_id = ?
        """,
        (
            status.value,
            next_started_at,
            next_finished_at,
            next_error_stage,
            next_error_message,
            int(next_partial),
            next_progress_completed,
            next_progress_total,
            next_status_detail,
            next_total_jobs,
            next_passed_jobs,
            next_rejected_jobs,
            next_cvs_generated,
            *compat_params,
            *extra_params,
            run_id,
        ),
    )
    if refresh_export_projection:
        actual_structured_count = _refresh_run_job_query_projections_in_conn(
            conn,
            run_id,
            update_run=False,
            _prepared_projection=prepared_export_proj_for_conn,
        )
        if (
            export_projection_structured_count is None
            or actual_structured_count != export_projection_structured_count
        ):
            conn.execute(
                "UPDATE pipeline_runs SET projected_structured_count=?, results_export_dirty=0 WHERE run_id=?",
                (actual_structured_count, run_id),
            )
    return _persistence_result("persisted")


def update_run_status(
    run_id: str,
    status: RunStatus,
    *_compat_args: Any,
    started_at: Optional[datetime.datetime] = None,
    finished_at: Optional[datetime.datetime] = None,
    summary: Optional[dict[str, Any]] = None,
    error_message: Optional[str] = None,
    error_stage: Optional[str] = None,
    clear_finished_at: bool = False,
    clear_started_at: bool = False,
    clear_error: bool = False,
    partial_completion: bool | None = None,
    progress_completed: int | None = None,
    progress_total: int | None = None,
    expected_row_revision: int | None = None,
    **_compat_kwargs: Any,
) -> PersistenceResult:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        result = _apply_run_status_in_conn(
            conn,
            run_id,
            status,
            started_at=started_at,
            finished_at=finished_at,
            summary=summary,
            error_message=error_message,
            error_stage=error_stage,
            clear_finished_at=clear_finished_at,
            clear_started_at=clear_started_at,
            clear_error=clear_error,
            partial_completion=partial_completion,
            progress_completed=progress_completed,
            progress_total=progress_total,
            expected_row_revision=expected_row_revision,
            reset_stage_progress=bool(_compat_kwargs.get("reset_stage_progress")),
        )
        if result["persistence_status"] != "persisted":
            conn.rollback()
            return result
        conn.commit()
    if status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}:
        recover_process_event_journal("pipeline", run_id)
    return result


def _apply_run_checkpoint_in_conn(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    checkpoint_status: Optional[str] = None,
    next_stage: Optional[str] = None,
    last_completed_stage: Optional[str] = None,
    completed_stages: Optional[list[str]] = None,
    checkpoint_payload_json: Optional[str] = None,
) -> PersistenceResult:
    completed_json = (
        json.dumps(list(completed_stages), ensure_ascii=False)
        if completed_stages is not None
        else None
    )
    updated = conn.execute(
        """
        UPDATE pipeline_runs SET
            compatibility_json = json_set(
                compatibility_json,
                '$.checkpoint_status', ?,
                '$.next_stage', ?,
                '$.last_completed_stage', ?,
                '$.completed_stages', CASE WHEN ? IS NULL THEN NULL ELSE json(?) END,
                '$.checkpoint_payload_json', ?
            ),
            row_revision = row_revision + 1
        WHERE run_id = ?
        """,
        (
            checkpoint_status,
            next_stage,
            last_completed_stage,
            completed_json,
            completed_json,
            checkpoint_payload_json,
            run_id,
        ),
    ).rowcount
    if not updated:
        return _persistence_result("degraded", "run_not_found")
    return _persistence_result("persisted")


def update_run_checkpoint(run_id: str, *_compat_args: Any, **kwargs: Any) -> PersistenceResult:
    # Compress before acquiring the writer lock; large checkpoints are a
    # normal stage transition, not a reason to block unrelated readers/writers.
    checkpoint_payload_json = encode_checkpoint_for_storage(kwargs.get("checkpoint_payload_json"))
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        result = _apply_run_checkpoint_in_conn(
            conn,
            run_id,
            checkpoint_status=kwargs.get("checkpoint_status"),
            next_stage=kwargs.get("next_stage"),
            last_completed_stage=kwargs.get("last_completed_stage"),
            completed_stages=kwargs.get("completed_stages"),
            checkpoint_payload_json=checkpoint_payload_json,
        )
        if result["persistence_status"] != "persisted":
            conn.rollback()
            return result
        conn.commit()
    return result


def update_run_progress(run_id: str, *_compat_args: Any, **kwargs: Any) -> PersistenceResult:
    return update_run_checkpoint(
        run_id,
        last_completed_stage=kwargs.get("last_completed_stage"),
        completed_stages=kwargs.get("completed_stages"),
        checkpoint_status=None,
        next_stage=None,
        checkpoint_payload_json=None,
    )


def commit_run_lifecycle_transition(
    run_id: str,
    *,
    status: RunStatus | None = None,
    started_at: Optional[datetime.datetime] = None,
    finished_at: Optional[datetime.datetime] = None,
    summary: Optional[dict[str, Any]] = None,
    error_message: Optional[str] = None,
    error_stage: Optional[str] = None,
    queue_job_id: str | None = None,
    clear_finished_at: bool = False,
    clear_started_at: bool = False,
    clear_error: bool = False,
    partial_completion: bool | None = None,
    progress_completed: int | None = None,
    progress_total: int | None = None,
    expected_row_revision: int | None = None,
    expected_attempt_id: str | None = None,
    expected_owner_token: str | None = None,
    reset_stage_progress: bool = False,
    checkpoint: dict[str, Any] | None = None,
    snapshot_summary: dict[str, Any] | None = None,
    snapshot_stage_delta: bool = False,
    snapshot_status: RunStatus | None = None,
    snapshot_at: datetime.datetime | None = None,
    compatibility_fields: dict[str, Any] | None = None,
    event: ProcessEvent | None = None,
) -> PersistenceResult:
    """Commit one logical run lifecycle/checkpoint/snapshot transition in one transaction."""
    if (expected_attempt_id is None) != (expected_owner_token is None):
        raise ValueError("expected_attempt_id and expected_owner_token must be provided together")
    if checkpoint is not None:
        checkpoint = {
            **checkpoint,
            "checkpoint_payload_json": encode_checkpoint_for_storage(checkpoint.get("checkpoint_payload_json")),
        }
    prepared_snapshot = (
        _prepare_pipeline_snapshot(run_id, snapshot_summary, snapshot_at or datetime.datetime.now(datetime.timezone.utc))
        if snapshot_summary is not None else None
    )
    db_path = Path(_local_sqlite_path())
    prepared_compat_fields = dict(compatibility_fields) if compatibility_fields else None
    prepared_export_projection: dict[str, Any] | None = None
    if prepared_compat_fields and "results_export_json" in prepared_compat_fields:
        next_export_json = prepared_compat_fields["results_export_json"]
        if not isinstance(next_export_json, str):
            next_export_json = json.dumps(
                next_export_json, ensure_ascii=False, sort_keys=True, default=str
            )
            prepared_compat_fields["results_export_json"] = next_export_json
        prepared_export_projection = _prepare_export_projection_state(
            db_path, run_id, next_export_json
        )
    with _sqlite_connection(db_path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        if event is not None:
            _require_process_event_tables(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if expected_row_revision is not None:
                row = conn.execute(
                    "SELECT row_revision FROM pipeline_runs WHERE run_id = ?", (run_id,)
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return _persistence_result("degraded", "run_not_found")
                if int(row["row_revision"]) != int(expected_row_revision):
                    conn.rollback()
                    return _persistence_result("degraded", "run_revision_conflict")

            if expected_attempt_id is not None and expected_owner_token is not None:
                _ensure_run_attempts_table(conn)
                attempt = conn.execute(
                    "SELECT owner_token, status FROM run_attempts WHERE run_id = ? AND attempt_id = ?",
                    (run_id, expected_attempt_id),
                ).fetchone()
                if (
                    attempt is None
                    or str(attempt["status"]) != "running"
                    or str(attempt["owner_token"]) != expected_owner_token
                ):
                    conn.rollback()
                    return _persistence_result("degraded", "attempt_ownership_lost")

            snapshot_fields: dict[str, Any] | None = None
            result_revision_delta = 0
            if snapshot_summary is not None:
                effective_snapshot_status = snapshot_status or status
                if effective_snapshot_status is None:
                    row = conn.execute(
                        "SELECT backend_status FROM pipeline_runs WHERE run_id = ?", (run_id,)
                    ).fetchone()
                    if row is None:
                        conn.rollback()
                        return _persistence_result("degraded", "run_not_found")
                    effective_snapshot_status = RunStatus(str(row["backend_status"]))
                snapshot_fields = persist_pipeline_snapshot(
                    run_id,
                    snapshot_summary,
                    run_status=effective_snapshot_status,
                    snapshot_at=snapshot_at or datetime.datetime.now(datetime.timezone.utc),
                    _conn=conn,
                    stage_delta=snapshot_stage_delta,
                    defer_run_update=True,
                    _prepared_snapshot=prepared_snapshot,
                )
                result_revision_delta = int(snapshot_fields.pop("_job_result_revision_delta", 0))

            if status is not None or checkpoint is not None or compatibility_fields or snapshot_fields:
                if status is None:
                    row = conn.execute(
                        "SELECT backend_status FROM pipeline_runs WHERE run_id = ?", (run_id,)
                    ).fetchone()
                    if row is None:
                        conn.rollback()
                        return _persistence_result("degraded", "run_not_found")
                    status = RunStatus(str(row["backend_status"]))
                status_result = _apply_run_status_in_conn(
                    conn,
                    run_id,
                    status,
                    started_at=started_at,
                    finished_at=finished_at,
                    summary=summary,
                    error_message=error_message,
                    error_stage=error_stage,
                    queue_job_id=queue_job_id,
                    clear_finished_at=clear_finished_at,
                    clear_started_at=clear_started_at,
                    clear_error=clear_error,
                    partial_completion=partial_completion,
                    progress_completed=progress_completed,
                    progress_total=progress_total,
                    expected_row_revision=expected_row_revision,
                    reset_stage_progress=reset_stage_progress,
                    snapshot_fields=snapshot_fields,
                    checkpoint=checkpoint,
                    compatibility_fields=prepared_compat_fields,
                    job_result_revision_delta=result_revision_delta,
                    prepared_export_projection=prepared_export_projection,
                )
                if status_result["persistence_status"] != "persisted":
                    conn.rollback()
                    return status_result

            if (
                status == RunStatus.AWAITING_CONTINUE
                and expected_attempt_id is not None
                and expected_owner_token is not None
            ):
                released_iso = (
                    snapshot_at or datetime.datetime.now(datetime.timezone.utc)
                ).astimezone(datetime.timezone.utc).isoformat()
                conn.execute(
                    """UPDATE run_attempts
                       SET status = 'paused',
                           released_at = COALESCE(released_at, ?),
                           updated_at = ?
                       WHERE attempt_id = ? AND run_id = ? AND owner_token = ? AND status = 'running'""",
                    (released_iso, released_iso, expected_attempt_id, run_id, expected_owner_token),
                )

            if event is not None:
                _insert_process_event(conn, event)

            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    if status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}:
        try:
            recover_process_event_journal("pipeline", run_id)
        except Exception:
            logger.warning(
                "[run_id=%s] Post-commit process event journal recovery deferred",
                run_id,
                exc_info=True,
            )
    return _persistence_result("persisted")


def finalize_run_attempt_failure(
    run_id: str,
    *,
    attempt_id: str,
    owner_token: str,
    finished_at: datetime.datetime,
    error_message: str,
    expected_row_revision: int | None = None,
    terminal_run: bool = True,
    database_path: Path | None = None,
) -> PersistenceResult:
    """Finalize an intent-bearing attempt after owner exit, optionally terminalizing its run."""
    db_path = database_path or Path(_local_sqlite_path())
    current_iso = finished_at.isoformat()
    with _sqlite_connection(db_path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            attempt = conn.execute(
                "SELECT * FROM run_attempts WHERE attempt_id = ? AND run_id = ?",
                (attempt_id, run_id),
            ).fetchone()
            if attempt is None:
                conn.rollback()
                return _persistence_result("degraded", "attempt_not_found")
            if str(attempt["owner_token"]) != owner_token:
                conn.rollback()
                return _persistence_result("degraded", "owner_token_mismatch")
            if str(attempt["status"]) != "running":
                conn.rollback()
                return _persistence_result("degraded", f"attempt_{attempt['status']}")

            if terminal_run:
                status_result = _apply_run_status_in_conn(
                    conn,
                    run_id,
                    RunStatus.FAILED,
                    finished_at=finished_at,
                    error_message=error_message,
                    expected_row_revision=expected_row_revision,
                )
                if status_result["persistence_status"] != "persisted":
                    conn.rollback()
                    return status_result
            changed = conn.execute(
                """UPDATE run_attempts
                   SET status = 'failed', released_at = ?, finished_at = ?,
                       last_diagnostic_code = 'worker_failure_intent_finalized',
                       last_diagnostic_message = ?, updated_at = ?
                   WHERE attempt_id = ? AND run_id = ? AND owner_token = ? AND status = 'running'""",
                (current_iso, current_iso, error_message, current_iso, attempt_id, run_id, owner_token),
            ).rowcount
            if changed != 1:
                conn.rollback()
                return _persistence_result("degraded", "attempt_transition_conflict")
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    try:
        recover_process_event_journal("pipeline", run_id)
    except Exception:
        logger.warning(
            "[run_id=%s] Post-commit process event journal recovery deferred after failure finalization",
            run_id,
            exc_info=True,
        )
    return _persistence_result("persisted")


def create_run_bundle(
    run: PipelineRun,
    *,
    input_resource: dict[str, Any],
    jobs: list[dict[str, Any]],
    _conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    from fitcv_cp.run_lifecycle import PROTOTYPE_STAGES

    stored_checkpoint = encode_checkpoint_for_storage(run.checkpoint_payload_json)
    connection_context = (
        nullcontext(_conn)
        if _conn is not None
        else _sqlite_connection(Path(_local_sqlite_path()))
    )
    owns_transaction = _conn is None
    with connection_context as conn:
        if owns_transaction:
            _require_control_plane_schema(conn)
            _require_process_event_tables(conn)
            conn.commit()
        try:
            if owns_transaction:
                conn.execute("BEGIN IMMEDIATE")
            strict_profile = bool(input_resource.get("strict_candidate_profile"))
            profile_id = str(input_resource.get("candidate_profile_id") or "").strip()
            if strict_profile:
                profile_row = conn.execute(
                    """SELECT cp.candidate_profile_id, cp.profile_name, cp.revision,
                                                              pr.profile_revision_id, pr.profile_json, pr.checksum,
                                pr.schema_revision
                       FROM candidate_profiles cp
                       JOIN candidate_profile_revisions pr
                         ON pr.candidate_profile_id = cp.candidate_profile_id
               AND pr.revision = cp.revision
                       WHERE cp.candidate_profile_id = ?
                         AND cp.creation_status = 'succeeded'
                         AND cp.lifecycle = 'active'
                         AND pr.revision = cp.revision""",
                    (profile_id,),
                ).fetchone()
                if profile_row is None:
                    raise CandidateProfileUnavailableError("candidate_profile_unavailable")
                input_resource = {
                    **input_resource,
                    "candidate_profile_id": profile_row[0],
                    "candidate_profile_name": str(profile_row[1] or ""),
                    "candidate_profile_revision": int(profile_row[2]),
                    "candidate_profile_revision_id": str(profile_row[3]),
                    "candidate_profile_json": str(profile_row[4]),
                    "candidate_profile_checksum": str(profile_row[5]),
                    "candidate_profile_schema_version": str(profile_row[6]),
                }
                managed_profile = attach_managed_candidate_profile_provenance(
                    json.loads(str(profile_row[4])),
                    candidate_profile_id=profile_row[0],
                    revision=profile_row[2],
                    checksum=profile_row[5],
                )
                input_resource["candidate_profile_json"] = json.dumps(
                    managed_profile,
                    ensure_ascii=False,
                    sort_keys=True,
                )
                run.candidate_profile_json = input_resource["candidate_profile_json"]
                run_config = _json_dict(run.effective_settings_json)
                runtime_inputs = dict(run_config.get("runtime_inputs") or {})
                runtime_inputs["candidate_profile_json"] = run.candidate_profile_json
                run_config["runtime_inputs"] = runtime_inputs
                run.effective_settings_json = json.dumps(run_config, ensure_ascii=False)

                from fitcv_cp.settings_schema import merge_and_validate_settings
                from fitcv_cp.settings_store import settings_revision

                settings_overrides: dict[str, Any] = {}
                for setting_key, setting_value_json in conn.execute(
                    "SELECT setting_key, setting_value_json FROM pipeline_settings ORDER BY rowid"
                ).fetchall():
                    try:
                        settings_overrides[str(setting_key)] = json.loads(setting_value_json)
                    except (TypeError, ValueError):
                        continue
                effective_settings = merge_and_validate_settings({}, current_settings=settings_overrides)
                active_bundle_row = conn.execute(
                    """SELECT br.bundle_revision_id, br.bundle_checksum, br.normalized_bundle_json
                       FROM synonym_policy_state ps
                       JOIN synonym_policy_bundle_revisions br
                         ON br.bundle_revision_id = ps.active_bundle_revision_id
                       WHERE ps.state_id = 1"""
                ).fetchone()
                active_bundle = (
                    json.loads(active_bundle_row[2])
                    if active_bundle_row is not None
                    else {"skills": {}, "domain": {}, "role_family": {}}
                )
                approved_projection = (
                    active_bundle
                    if bool(effective_settings["synonym_management.apply_approved_enabled"])
                    else {"skills": {}, "domain": {}, "role_family": {}}
                )
                run_config = _json_dict(run.effective_settings_json)
                run_config.update(effective_settings)
                run_config["skill_synonyms"] = approved_projection["skills"]
                run_config["domain_alias_map"] = approved_projection["domain"]
                run_config["role_family_alias_map"] = approved_projection["role_family"]
                run.effective_settings_json = json.dumps(run_config, ensure_ascii=False)
                bundle_snapshot = {
                    "normalized_bundle": active_bundle,
                    "approved_mapping_projection": approved_projection,
                }
                input_resource = {
                    **input_resource,
                    "settings_revision": settings_revision(effective_settings),
                    "settings_snapshot_json": json.dumps(effective_settings, ensure_ascii=False),
                    "synonym_policy_bundle_revision_id": active_bundle_row[0] if active_bundle_row else None,
                    "synonym_policy_bundle_checksum": active_bundle_row[1] if active_bundle_row else None,
                    "synonym_policy_bundle_snapshot_json": json.dumps(bundle_snapshot, ensure_ascii=False),
                }
            run.total_jobs = len(jobs)
            _write_normalized_run(conn, run, insert=True, preserved_checkpoint=stored_checkpoint)
            jobs_json = str(input_resource.get("jobs_snapshot_json") or json.dumps(jobs))
            byte_length = input_resource.get("byte_length")
            if byte_length is None:
                byte_length = len(jobs_json.encode("utf-8"))
            sha256 = str(input_resource.get("sha256") or "").strip()
            if not sha256:
                sha256 = hashlib.sha256(jobs_json.encode("utf-8")).hexdigest()
            candidate_profile_revision_id = input_resource.get("candidate_profile_revision_id")
            candidate_profile_id = (
                input_resource.get("candidate_profile_id")
                if candidate_profile_revision_id
                else None
            )
            run_input_contract_version = input_resource.get("run_input_contract_version")
            if run_input_contract_version not in {None, "managed_v1"}:
                raise ValueError("run_input_contract_version_invalid")
            conn.execute(
                """
                INSERT INTO run_inputs (
                    run_id, original_filename, media_type, byte_length, sha256, record_count,
                    jobs_snapshot_json, jobs_manifest_json, candidate_profile_id,
                    candidate_profile_revision_id, candidate_profile_revision,
                    candidate_profile_schema_version, candidate_profile_checksum,
                    candidate_profile_name, candidate_profile_json, settings_revision,
                    settings_snapshot_json, synonym_policy_bundle_revision_id,
                    synonym_policy_bundle_checksum, synonym_policy_bundle_snapshot_json,
                    run_input_contract_version,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run.run_id,
                    str(input_resource.get("original_filename") or Path(run.jobs_path).name),
                    str(input_resource.get("media_type") or "application/json"),
                    int(byte_length),
                    sha256,
                    len(jobs),
                    jobs_json,
                    str(input_resource.get("jobs_manifest_json") or "{}"),
                    candidate_profile_id,
                    candidate_profile_revision_id,
                    input_resource.get("candidate_profile_revision"),
                    input_resource.get("candidate_profile_schema_version"),
                    input_resource.get("candidate_profile_checksum"),
                    str(input_resource.get("candidate_profile_name") or ""),
                    str(input_resource.get("candidate_profile_json") or "{}"),
                    str(input_resource.get("settings_revision") or _settings_revision(run)),
                    str(input_resource.get("settings_snapshot_json") or "{}"),
                    input_resource.get("synonym_policy_bundle_revision_id"),
                    input_resource.get("synonym_policy_bundle_checksum"),
                    input_resource.get("synonym_policy_bundle_snapshot_json"),
                    run_input_contract_version,
                    run.created_at.isoformat(),
                ),
            )
            manifest = json.loads(str(input_resource.get("jobs_manifest_json") or "{}"))
            scan_sources = [source for source in manifest.get("sources", []) if isinstance(source, dict) and source.get("type") == "scan"]
            for ordinal, source in enumerate(scan_sources):
                conn.execute(
                    "INSERT INTO run_scan_inputs (run_id, scan_id, source_ordinal, scan_output_sha256) VALUES (?, ?, ?, ?)",
                    (run.run_id, str(source["scan_id"]), ordinal, str(source.get("sha256") or "")),
                )
            conn.executemany(
                "INSERT INTO run_stage_executions (run_id, stage_id, ordinal, status) VALUES (?, ?, ?, 'pending')",
                [(run.run_id, stage.stage_id, stage.ordinal) for stage in PROTOTYPE_STAGES],
            )
            export_payload = _decode_json_or_none(run.results_export_json)
            export_by_identity = _identity_payload_index(
                export_payload.get("results", []) if isinstance(export_payload, dict) else []
            )
            run_job_ids: list[str] = []
            for index, job in enumerate(jobs):
                source_json = json.dumps(job, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                run_job_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{run.run_id}:{index}:{source_json}"))
                run_job_ids.append(run_job_id)
                raw_skills = (
                    job.get("skills")
                    or job.get("required_skills")
                    or job.get("required_skills_canonical")
                    or job.get("required_skills_display")
                    or job.get("must_have_skills")
                    or []
                )
                job_fields_for_projection = {
                    "run_job_id": run_job_id,
                    "source_url": job.get("job_url") or job.get("jobUrl") or job.get("url"),
                    "title": str(job.get("title") or "Untitled"),
                    "company": job.get("company"),
                    "location": job.get("location"),
                    "work_mode": job.get("work_mode"),
                    "language": job.get("language"),
                    "seniority": job.get("seniority"),
                    "role_family": job.get("role_family"),
                    "domain": job.get("domain"),
                }
                job_identity = {
                    "run_job_id": run_job_id,
                    "job_url": str(job_fields_for_projection["source_url"] or "").strip(),
                    "raw_job_fingerprint": job.get("raw_job_fingerprint") if isinstance(job, dict) else None,
                }
                export_row = _identity_payload_for_job(export_by_identity, job_identity) if export_by_identity else {}
                proj = _compute_run_job_projection_fields(
                    job_fields=job_fields_for_projection,
                    raw_skills=raw_skills,
                    source_snapshot=job,
                    canonical={},
                    export_row=export_row,
                )
                conn.execute(
                    """INSERT INTO run_jobs (
                        run_job_id, run_id, source_index, source_fingerprint, source_snapshot_json,
                        source_url, title, company, location, work_mode, language, seniority,
                        role_family, domain, skills_json,
                        ai_score, score_status, search_text_normalized, title_sort_key, query_projection_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 2)""",
                    (
                        run_job_id,
                        run.run_id,
                        index,
                        hashlib.sha256(source_json.encode("utf-8")).hexdigest(),
                        source_json,
                        job_fields_for_projection["source_url"],
                        job_fields_for_projection["title"],
                        job_fields_for_projection["company"],
                        job_fields_for_projection["location"],
                        job_fields_for_projection["work_mode"],
                        job_fields_for_projection["language"],
                        job_fields_for_projection["seniority"],
                        job_fields_for_projection["role_family"],
                        job_fields_for_projection["domain"],
                        json.dumps(raw_skills),
                        proj["ai_score"],
                        proj["score_status"],
                        proj["search_text_normalized"],
                        proj["title_sort_key"],
                    ),
                )
            _refresh_run_search_projection(conn, run.run_id)
            conn.execute(
                "UPDATE pipeline_runs SET projected_structured_count=0, results_export_dirty=0 WHERE run_id=?",
                (run.run_id,),
            )
            _refresh_run_job_result_aggregates_in_conn(
                conn, run.run_id, run_job_ids=run_job_ids
            )
            if owns_transaction:
                conn.commit()
        except Exception:
            if owns_transaction:
                conn.rollback()
            raise
    return {"run_id": run.run_id, "run_job_ids": run_job_ids}


def _run_history_canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _run_history_fingerprint(value: Any) -> str:
    return hashlib.sha256(_run_history_canonical_json(value).encode("utf-8")).hexdigest()


def _run_history_raw_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, memoryview):
        return value.tobytes()
    return str(value or "").encode("utf-8")


def _run_history_raw_text(value: Any) -> str | None:
    raw = _run_history_raw_bytes(value)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _run_history_json_value(value: Any) -> tuple[Any, bool]:
    if isinstance(value, (dict, list, str, int, float, bool)) or value is None:
        if not isinstance(value, (str, bytes, memoryview)):
            return value, False
    text = _run_history_raw_text(value)
    if text is None:
        return {"legacy_payload_json_base64": base64.b64encode(_run_history_raw_bytes(value)).decode("ascii")}, True
    try:
        return json.loads(text), False
    except (TypeError, ValueError, json.JSONDecodeError):
        return {"legacy_payload_json": text}, True


def _run_history_json_text(value: Any, fallback: str) -> str:
    text = _run_history_raw_text(value)
    if text is not None:
        try:
            json.loads(text)
            return text
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    return fallback


def _run_history_timestamp(value: Any, fallback: Any = None) -> datetime.datetime:
    parsed = value if isinstance(value, datetime.datetime) else _parse_dt(value)
    if parsed is None:
        parsed = fallback if isinstance(fallback, datetime.datetime) else _parse_dt(fallback)
    if parsed is None:
        parsed = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _run_history_optional_timestamp(value: Any) -> datetime.datetime | None:
    if value is None or not str(value).strip():
        return None
    return _run_history_timestamp(value)


def _run_history_nonnegative_int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value)) if value is not None else default
    except (TypeError, ValueError):
        return default


def _run_history_table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone() is not None


def _run_history_ledger_has_exact(
    conn: sqlite3.Connection,
    migration_id: str,
    source_table: str,
    source_identity: str,
    source_fingerprint: str,
) -> bool:
    if not _run_history_table_exists(conn, "run_history_migration_ledger"):
        return False
    return conn.execute(
        """
        SELECT 1
        FROM run_history_migration_ledger
        WHERE migration_id=? AND source_table=? AND source_identity=? AND source_fingerprint=?
        LIMIT 1
        """,
        (migration_id, source_table, source_identity, source_fingerprint),
    ).fetchone() is not None


def _run_history_ledger_has_other_fingerprint(
    conn: sqlite3.Connection,
    migration_id: str,
    source_table: str,
    source_identity: str,
    source_fingerprint: str,
) -> bool:
    if not _run_history_table_exists(conn, "run_history_migration_ledger"):
        return False
    return conn.execute(
        """
        SELECT 1
        FROM run_history_migration_ledger
        WHERE migration_id=? AND source_table=? AND source_identity=? AND source_fingerprint<>?
        LIMIT 1
        """,
        (migration_id, source_table, source_identity, source_fingerprint),
    ).fetchone() is not None


def _run_history_record_ledger(
    conn: sqlite3.Connection,
    *,
    migration_id: str,
    source_table: str,
    source_identity: str,
    source_fingerprint: str,
    disposition: str,
    canonical_id: str | None = None,
    error_code: str | None = None,
) -> None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn.execute(
        """
        INSERT OR IGNORE INTO run_history_migration_ledger(
            migration_id, source_table, source_identity, source_fingerprint,
            disposition, canonical_id, error_code, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            migration_id,
            source_table,
            source_identity,
            source_fingerprint,
            disposition,
            canonical_id,
            error_code,
            now,
            now,
        ),
    )


def _run_history_quarantine(
    conn: sqlite3.Connection,
    *,
    migration_id: str,
    source_table: str,
    source_identity: str,
    source_fingerprint: str,
    reason: str,
    raw_payload: bytes | None,
) -> None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn.execute(
        """
        INSERT OR IGNORE INTO run_history_migration_quarantine(
            migration_id, source_table, source_identity, source_fingerprint,
            reason, raw_payload, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            migration_id,
            source_table,
            source_identity,
            source_fingerprint,
            reason,
            raw_payload,
            now,
        ),
    )


def _run_history_source_run_fingerprint(
    run_id: str,
    created_at: str,
    raw_run_json: bytes,
) -> str:
    return _run_history_fingerprint(
        {
            "source_table": _RUN_HISTORY_RUNS_TABLE,
            "run_id": run_id,
            "created_at": created_at,
            "run_json_b64": base64.b64encode(raw_run_json).decode("ascii"),
        }
    )


def _run_history_source_event_fingerprint(row: sqlite3.Row, has_event_fingerprint: bool) -> str:
    if has_event_fingerprint:
        existing = str(row["event_fingerprint"] or "").strip()
        if existing:
            return existing
    payload_json = _run_history_raw_text(row["payload_json"])
    if payload_json is None:
        payload_json = {"base64": base64.b64encode(_run_history_raw_bytes(row["payload_json"])).decode("ascii")}
    return _run_history_fingerprint(
        {
            "source_table": _RUN_HISTORY_EVENTS_TABLE,
            "run_id": str(row["run_id"] or ""),
            "event_id": str(row["event_id"] or ""),
            "stage": str(row["stage"] or ""),
            "level": str(row["level"] or ""),
            "message": str(row["message"] or ""),
            "payload_json": payload_json,
            "created_at": str(row["created_at"] or ""),
        }
    )


def _run_history_pipeline_run(
    run_id: str,
    payload: dict[str, Any],
    source_created_at: str,
) -> tuple[PipelineRun, str | None]:
    status_text = str(payload.get("status") or "").strip().lower()
    try:
        status = RunStatus(status_text)
        status_error = None
    except ValueError:
        status = RunStatus.FAILED
        status_error = "unknown_run_status" if status_text else None
    created_at = _run_history_timestamp(payload.get("created_at"), source_created_at)
    total_jobs = payload.get("total_jobs")
    passed_filter = payload.get("passed_filter")
    rejected_jobs = payload.get("rejected_jobs")
    if rejected_jobs is None:
        rejected_jobs = max(0, _run_history_nonnegative_int(total_jobs) - _run_history_nonnegative_int(passed_filter))
    run = PipelineRun(
        run_id=run_id,
        status=status,
        triggered_by=str(payload.get("triggered_by") or "legacy"),
        trigger_source=str(payload.get("trigger_source") or "legacy"),
        jobs_path=str(payload.get("jobs_path") or "legacy_unknown"),
        config_path=str(payload.get("config_path") or "legacy_unknown"),
        created_at=created_at,
        run_name=str(payload.get("run_name") or Path(str(payload.get("jobs_path") or "")).stem or run_id),
        started_at=_run_history_optional_timestamp(payload.get("started_at")),
        finished_at=_run_history_optional_timestamp(payload.get("finished_at")),
        total_jobs=_run_history_nonnegative_int(total_jobs),
        passed_filter=_run_history_nonnegative_int(passed_filter),
        rejected_jobs=_run_history_nonnegative_int(rejected_jobs),
        ranked=_run_history_nonnegative_int(payload.get("ranked")),
        cvs_generated=_run_history_nonnegative_int(payload.get("cvs_generated")),
        error_message=payload.get("error_message"),
        error_stage=payload.get("error_stage"),
        effective_settings_json=payload.get("effective_settings_json"),
        results_export_json=payload.get("results_export_json"),
        cv_generation_debug_json=payload.get("cv_generation_debug_json"),
        stage_transition_artifacts_json=(payload.get("stage_transition_artifacts_json") or payload.get("stage_artifacts_json")),
        settings_used_json=payload.get("settings_used_json"),
        mapping_suggestions_json=payload.get("mapping_suggestions_json"),
        synonym_proposals_json=payload.get("synonym_proposals_json"),
        run_mode=str(payload.get("run_mode") or "run_all"),
        checkpoint_status=payload.get("checkpoint_status"),
        next_stage=payload.get("next_stage"),
        last_completed_stage=payload.get("last_completed_stage"),
        completed_stages=list(payload.get("completed_stages") or []) if isinstance(payload.get("completed_stages"), list) else None,
        checkpoint_payload_json=decode_checkpoint_from_storage(payload.get("checkpoint_payload_json")),
        jobs_input_source=payload.get("jobs_input_source"),
        jobs_input_json=payload.get("jobs_input_json") if isinstance(payload.get("jobs_input_json"), str) else (
            _run_history_canonical_json(payload["jobs_input_json"]) if payload.get("jobs_input_json") is not None else None
        ),
        jobs_input_manifest_json=payload.get("jobs_input_manifest_json") if isinstance(payload.get("jobs_input_manifest_json"), str) else (
            _run_history_canonical_json(payload["jobs_input_manifest_json"]) if payload.get("jobs_input_manifest_json") is not None else None
        ),
        candidate_profile_source=payload.get("candidate_profile_source"),
        candidate_profile_json=payload.get("candidate_profile_json") if isinstance(payload.get("candidate_profile_json"), str) else (
            _run_history_canonical_json(payload["candidate_profile_json"]) if payload.get("candidate_profile_json") is not None else None
        ),
        queue_job_id=payload.get("queue_job_id"),
        orchestration_backend=payload.get("orchestration_backend"),
        orchestration_run_id=payload.get("orchestration_run_id"),
        cancel_requested_at=_run_history_optional_timestamp(payload.get("cancel_requested_at")),
        cancel_requested_by=payload.get("cancel_requested_by"),
        archived_at=_run_history_optional_timestamp(payload.get("archived_at")),
        archived_by=payload.get("archived_by"),
        raw_status=str(payload.get("raw_status") or "") or None,
        status_detail=payload.get("status_detail"),
        warning_json=payload.get("warning_json"),
        partial_completion=bool(payload.get("partial_completion")),
        progress_completed=_run_history_nonnegative_int(payload.get("progress_completed")),
        progress_total=_run_history_nonnegative_int(payload.get("progress_total")),
    )
    if run.run_name:
        run.run_name = run.run_name[:120]
    if run.status not in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}:
        run.finished_at = None
        run.archived_at = None
    return run, status_error


def _run_history_canonical_run_matches(row: sqlite3.Row, run: PipelineRun) -> bool:
    comparisons = (
        (str(row["run_name"]), _run_name(run)),
        (str(row["backend_status"]), run.status.value),
        (row["status_detail"], run.status_detail),
        (str(row["triggered_by"]), run.triggered_by),
        (str(row["trigger_source"]), run.trigger_source),
        (str(row["trigger_mode"]), run.run_mode),
        (_run_history_timestamp(row["created_at"]).isoformat(), run.created_at.isoformat()),
        (_run_history_timestamp(row["started_at"]).isoformat() if row["started_at"] else None, run.started_at.isoformat() if run.started_at else None),
        (_run_history_timestamp(row["finished_at"]).isoformat() if row["finished_at"] else None, run.finished_at.isoformat() if run.finished_at else None),
        (_run_history_timestamp(row["archived_at"]).isoformat() if row["archived_at"] else None, run.archived_at.isoformat() if run.archived_at else None),
        (row["archived_by"], run.archived_by),
        (int(row["total_jobs"]), _run_history_nonnegative_int(run.total_jobs)),
        (int(row["passed_jobs"]), _run_history_nonnegative_int(run.passed_filter)),
        (int(row["rejected_jobs"]), _run_history_nonnegative_int(run.rejected_jobs)),
        (int(row["cvs_generated"]), _run_history_nonnegative_int(run.cvs_generated)),
        (row["settings_used_json"], run.settings_used_json),
        (row["error_code"], run.error_stage),
        (row["error_message"], run.error_message),
    )
    return all(left == right for left, right in comparisons)


def _run_history_stage_updates(run: PipelineRun) -> list[tuple[str, str, str]]:
    completed = {
        canonical_stage_id(str(stage))
        for stage in (run.completed_stages or [])
        if canonical_stage_id(str(stage))
    }
    last_completed = canonical_stage_id(str(run.last_completed_stage or ""))
    if last_completed:
        completed.add(last_completed)
    current = canonical_stage_id(str(run.next_stage or ""))
    error_stage = canonical_stage_id(str(run.error_stage or ""))
    active = run.status in {
        RunStatus.QUEUED,
        RunStatus.RUNNING,
        RunStatus.AWAITING_CONTINUE,
        RunStatus.CANCELLING,
    }
    terminal = run.status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}
    updates: list[tuple[str, str, str]] = []
    for stage in PROTOTYPE_STAGES:
        if stage.stage_id in completed:
            status = "succeeded"
            derived = "false"
        elif active and stage.stage_id == current:
            status = "running"
            derived = "false"
        elif terminal and run.status is RunStatus.FAILED and stage.stage_id == error_stage:
            status = "failed"
            derived = "false"
        elif terminal:
            status = "skipped"
            derived = "true"
        else:
            status = "pending"
            derived = "true"
        evidence = _run_history_canonical_json({"legacy": {"is_derived": derived == "true", "source": _RUN_HISTORY_RUNS_TABLE}})
        updates.append((stage.stage_id, status, evidence))
    return updates


def _run_history_jobs(run: PipelineRun) -> tuple[list[dict[str, Any]], bool, str, str]:
    raw_jobs = run.jobs_input_json
    jobs_value, jobs_malformed = _run_history_json_value(raw_jobs)
    jobs = [dict(job) for job in jobs_value if isinstance(job, dict)] if isinstance(jobs_value, list) else []
    jobs_json = _run_history_json_text(raw_jobs, "[]") if isinstance(jobs_value, list) else "[]"
    manifest_value, manifest_malformed = _run_history_json_value(run.jobs_input_manifest_json)
    manifest = manifest_value if isinstance(manifest_value, dict) else {}
    manifest_json = _run_history_json_text(run.jobs_input_manifest_json, "{}") if isinstance(manifest_value, dict) else "{}"
    return jobs, jobs_malformed or manifest_malformed or not isinstance(jobs_value, list), jobs_json, manifest_json


def _run_history_backfill_run_bundle(
    conn: sqlite3.Connection,
    run: PipelineRun,
    *,
    compatibility_payload: dict[str, Any],
) -> None:
    source_run = dataclasses.replace(run)
    jobs, _, jobs_json, manifest_json = _run_history_jobs(source_run)
    manifest_value = json.loads(manifest_json)
    if isinstance(manifest_value, dict) and isinstance(manifest_value.get("sources"), list):
        manifest_value = {
            **manifest_value,
            "sources": [
                source for source in manifest_value["sources"]
                if not isinstance(source, dict) or source.get("type") != "scan"
            ],
        }
        manifest_json = _run_history_canonical_json(manifest_value)
    source_filenames = manifest_value.get("source_filenames") if isinstance(manifest_value, dict) else None
    original_filename = str((source_filenames or [""])[0] if isinstance(source_filenames, list) and source_filenames else "")
    original_filename = original_filename or Path(source_run.jobs_path).name or "historical-unknown"
    profile_json = _run_history_json_text(source_run.candidate_profile_json, "{}")
    settings_json = _run_history_json_text(source_run.effective_settings_json or source_run.settings_used_json, "{}")
    byte_length = manifest_value.get("byte_length") if isinstance(manifest_value, dict) else None
    if byte_length is None:
        byte_length = len(_run_history_raw_bytes(source_run.jobs_input_json))
    sha256 = str(manifest_value.get("sha256") or "") if isinstance(manifest_value, dict) else ""
    if not sha256:
        sha256 = hashlib.sha256(_run_history_raw_bytes(source_run.jobs_input_json)).hexdigest()
    input_resource = {
        "original_filename": original_filename,
        "media_type": str(manifest_value.get("media_type") or "application/json") if isinstance(manifest_value, dict) else "application/json",
        "byte_length": _run_history_nonnegative_int(byte_length),
        "sha256": sha256,
        "jobs_snapshot_json": jobs_json,
        "jobs_manifest_json": manifest_json,
        "candidate_profile_name": "Historical unknown",
        "candidate_profile_json": profile_json,
        "settings_revision": _settings_revision(source_run),
        "settings_snapshot_json": settings_json,
    }
    create_run_bundle(source_run, input_resource=input_resource, jobs=jobs, _conn=conn)
    normalized = json.loads(_pipeline_run_to_json(source_run))
    normalized.update(compatibility_payload)
    conn.execute(
        """
        UPDATE pipeline_runs
        SET total_jobs=?, passed_jobs=?, rejected_jobs=?, progress_completed=?, progress_total=?,
            compatibility_json=?
        WHERE run_id=?
        """,
        (
            _run_history_nonnegative_int(run.total_jobs, len(jobs)),
            _run_history_nonnegative_int(run.passed_filter),
            _run_history_nonnegative_int(run.rejected_jobs),
            (
                len(PROTOTYPE_STAGES)
                if run.status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}
                else min(
                    len(PROTOTYPE_STAGES),
                    sum(
                        canonical_stage_id(str(stage_id)) is not None
                        for stage_id in (run.completed_stages or [])
                    ),
                )
            ),
            len(PROTOTYPE_STAGES),
            _run_history_canonical_json(normalized),
            run.run_id,
        ),
    )
    for stage_id, status, evidence in _run_history_stage_updates(run):
        conn.execute(
            """
            UPDATE run_stage_executions
            SET status=?, progress_completed=?, progress_total=?, error_code=?, error_message=?, evidence_reference=?
            WHERE run_id=? AND stage_id=?
            """,
            (
                status,
                _run_history_nonnegative_int(run.progress_completed) if status == "running" else 0,
                _run_history_nonnegative_int(run.progress_total) if status == "running" else 0,
                run.error_stage if status == "failed" else None,
                run.error_message if status == "failed" else None,
                evidence,
                run.run_id,
                stage_id,
            ),
        )


def _run_history_process_run(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    migration_id: str,
    dry_run: bool,
) -> tuple[str, str | None]:
    run_id = str(row["run_id"] or "").strip()
    raw_bytes = _run_history_raw_bytes(row["run_json"])
    source_created_at = str(row["created_at"] or "")
    source_fingerprint = _run_history_source_run_fingerprint(run_id, source_created_at, raw_bytes)
    source_identity = f"run_id:{run_id}" if run_id else f"rowid:{row['source_rowid']}"
    if not run_id:
        if not dry_run:
            _run_history_record_ledger(
                conn,
                migration_id=migration_id,
                source_table=_RUN_HISTORY_RUNS_TABLE,
                source_identity=source_identity,
                source_fingerprint=source_fingerprint,
                disposition="quarantined",
                error_code="run_id_missing",
            )
            _run_history_quarantine(
                conn,
                migration_id=migration_id,
                source_table=_RUN_HISTORY_RUNS_TABLE,
                source_identity=source_identity,
                source_fingerprint=source_fingerprint,
                reason="run_id_missing",
                raw_payload=raw_bytes,
            )
        return "quarantined", "run_id_missing"
    if _run_history_ledger_has_other_fingerprint(conn, migration_id, _RUN_HISTORY_RUNS_TABLE, source_identity, source_fingerprint):
        if not dry_run:
            _run_history_record_ledger(
                conn,
                migration_id=migration_id,
                source_table=_RUN_HISTORY_RUNS_TABLE,
                source_identity=source_identity,
                source_fingerprint=source_fingerprint,
                disposition="conflict",
                canonical_id=run_id,
                error_code="source_fingerprint_conflict",
            )
            _run_history_quarantine(
                conn,
                migration_id=migration_id,
                source_table=_RUN_HISTORY_RUNS_TABLE,
                source_identity=source_identity,
                source_fingerprint=source_fingerprint,
                reason="source_fingerprint_conflict",
                raw_payload=raw_bytes,
            )
        return "conflict", "source_fingerprint_conflict"
    raw_text = _run_history_raw_text(row["run_json"])
    payload_value, malformed = _run_history_json_value(row["run_json"])
    payload = payload_value if isinstance(payload_value, dict) and not malformed else {}
    payload_run_id = str(payload.get("run_id") or "").strip()
    run, status_error = _run_history_pipeline_run(run_id, payload, source_created_at)
    error_code = "malformed_run_json" if malformed else status_error
    _, input_degraded, _, _ = _run_history_jobs(run)
    if not error_code and input_degraded:
        error_code = "malformed_run_input"
    if payload_run_id and payload_run_id != run_id:
        error_code = "run_id_mismatch"
    compatibility = json.loads(_pipeline_run_to_json(run))
    compatibility["legacy_run"] = payload if not malformed else (
        {"raw_run_json": raw_text} if raw_text is not None else {"raw_run_json_base64": base64.b64encode(raw_bytes).decode("ascii")}
    )
    compatibility["legacy"] = {
        "is_backfilled": True,
        "unknown_fields": sorted(key for key in payload if key not in {field.name for field in dataclasses.fields(PipelineRun)}),
        "degraded": bool(error_code),
    }
    canonical_row = conn.execute("SELECT * FROM pipeline_runs WHERE run_id=?", (run_id,)).fetchone()
    if canonical_row is not None:
        disposition = "equal" if not malformed and _run_history_canonical_run_matches(canonical_row, run) else "conflict"
        if not dry_run:
            _run_history_record_ledger(
                conn,
                migration_id=migration_id,
                source_table=_RUN_HISTORY_RUNS_TABLE,
                source_identity=source_identity,
                source_fingerprint=source_fingerprint,
                disposition=disposition,
                canonical_id=run_id,
                error_code=None if disposition == "equal" else "canonical_run_conflict",
            )
            if disposition == "conflict":
                _run_history_quarantine(
                    conn,
                    migration_id=migration_id,
                    source_table=_RUN_HISTORY_RUNS_TABLE,
                    source_identity=source_identity,
                    source_fingerprint=source_fingerprint,
                    reason="canonical_run_conflict",
                    raw_payload=raw_bytes,
                )
        return disposition, None if disposition == "equal" else "canonical_run_conflict"
    if not dry_run:
        _run_history_backfill_run_bundle(conn, run, compatibility_payload=compatibility)
        _run_history_record_ledger(
            conn,
            migration_id=migration_id,
            source_table=_RUN_HISTORY_RUNS_TABLE,
            source_identity=source_identity,
            source_fingerprint=source_fingerprint,
            disposition="degraded" if error_code else "inserted",
            canonical_id=run_id,
            error_code=error_code,
        )
        if error_code:
            _run_history_quarantine(
                conn,
                migration_id=migration_id,
                source_table=_RUN_HISTORY_RUNS_TABLE,
                source_identity=source_identity,
                source_fingerprint=source_fingerprint,
                reason=error_code,
                raw_payload=raw_bytes,
            )
    return ("degraded" if error_code else "inserted"), error_code


def _run_history_process_event(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    migration_id: str,
    dry_run: bool,
    has_event_fingerprint: bool,
) -> tuple[str, str | None]:
    run_id = str(row["run_id"] or "").strip()
    event_id = str(row["event_id"] or "").strip()
    source_identity = f"rowid:{row['source_rowid']}"
    source_fingerprint = _run_history_source_event_fingerprint(row, has_event_fingerprint)
    raw_payload = _run_history_raw_bytes(row["payload_json"])
    if _run_history_ledger_has_other_fingerprint(conn, migration_id, _RUN_HISTORY_EVENTS_TABLE, source_identity, source_fingerprint):
        if not dry_run:
            _run_history_record_ledger(
                conn,
                migration_id=migration_id,
                source_table=_RUN_HISTORY_EVENTS_TABLE,
                source_identity=source_identity,
                source_fingerprint=source_fingerprint,
                disposition="conflict",
                canonical_id=event_id or None,
                error_code="source_fingerprint_conflict",
            )
            _run_history_quarantine(
                conn,
                migration_id=migration_id,
                source_table=_RUN_HISTORY_EVENTS_TABLE,
                source_identity=source_identity,
                source_fingerprint=source_fingerprint,
                reason="source_fingerprint_conflict",
                raw_payload=raw_payload,
            )
        return "conflict", "source_fingerprint_conflict"
    if not run_id or not event_id or not _run_history_table_exists(conn, _RUN_HISTORY_RUNS_TABLE) or conn.execute(
        "SELECT 1 FROM local_pipeline_runs WHERE run_id=? LIMIT 1", (run_id,)
    ).fetchone() is None:
        error_code = "orphan_event" if run_id else "run_id_missing"
        if not dry_run:
            _run_history_record_ledger(
                conn,
                migration_id=migration_id,
                source_table=_RUN_HISTORY_EVENTS_TABLE,
                source_identity=source_identity,
                source_fingerprint=source_fingerprint,
                disposition="quarantined",
                canonical_id=event_id or None,
                error_code=error_code,
            )
            _run_history_quarantine(
                conn,
                migration_id=migration_id,
                source_table=_RUN_HISTORY_EVENTS_TABLE,
                source_identity=source_identity,
                source_fingerprint=source_fingerprint,
                reason=error_code,
                raw_payload=raw_payload,
            )
        return "quarantined", error_code
    payload, payload_malformed = _run_history_json_value(row["payload_json"])
    recorded_at = _run_history_timestamp(row["created_at"])
    event = build_process_event(
        process_type="pipeline",
        process_id=run_id,
        operation=str(row["stage"] or "legacy"),
        state="recorded",
        level=str(row["level"] or "info"),
        message=str(row["message"] or ""),
        payload=payload,
        event_id=event_id,
        recorded_at=recorded_at,
    )
    canonical = conn.execute(
        "SELECT event_fingerprint FROM process_events WHERE event_id=?",
        (event_id,),
    ).fetchone() if _run_history_table_exists(conn, "process_events") else None
    if dry_run:
        disposition = "equal" if canonical is not None and str(canonical[0]) == event.event_fingerprint else "conflict" if canonical is not None else "inserted"
    else:
        disposition = _insert_process_event(conn, event)
    error_code = "malformed_payload_json" if payload_malformed else None
    if not dry_run:
        _run_history_record_ledger(
            conn,
            migration_id=migration_id,
            source_table=_RUN_HISTORY_EVENTS_TABLE,
            source_identity=source_identity,
            source_fingerprint=source_fingerprint,
            disposition=disposition,
            canonical_id=event_id,
            error_code=error_code if disposition == "inserted" else "event_fingerprint_conflict" if disposition == "conflict" else None,
        )
        if payload_malformed:
            _run_history_quarantine(
                conn,
                migration_id=migration_id,
                source_table=_RUN_HISTORY_EVENTS_TABLE,
                source_identity=source_identity,
                source_fingerprint=source_fingerprint,
                reason="malformed_payload_json",
                raw_payload=raw_payload,
            )
    return disposition, error_code if disposition == "inserted" else "event_fingerprint_conflict" if disposition == "conflict" else None


def _run_history_source_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table_name})")}


def _run_history_process_sources(
    conn: sqlite3.Connection,
    *,
    source_table: str,
    batch_size: int,
    migration_id: str,
    dry_run: bool,
) -> dict[str, int]:
    summary = {"scanned": 0, "processed": 0, "inserted": 0, "equal": 0, "conflict": 0, "degraded": 0, "quarantined": 0}
    if not _run_history_table_exists(conn, source_table):
        return summary
    has_event_fingerprint = source_table == _RUN_HISTORY_EVENTS_TABLE and "event_fingerprint" in _run_history_source_columns(conn, source_table)
    last_rowid = 0
    while summary["processed"] < batch_size:
        if source_table == _RUN_HISTORY_RUNS_TABLE:
            rows = conn.execute(
                "SELECT rowid AS source_rowid, run_id, run_json, created_at FROM local_pipeline_runs WHERE rowid>? ORDER BY rowid LIMIT ?",
                (last_rowid, batch_size),
            ).fetchall()
        else:
            event_columns = "rowid AS source_rowid, run_id, event_id, stage, level, message, payload_json, created_at"
            if has_event_fingerprint:
                event_columns += ", event_fingerprint"
            rows = conn.execute(
                f"SELECT {event_columns} FROM local_pipeline_run_events WHERE rowid>? ORDER BY rowid LIMIT ?",
                (last_rowid, batch_size),
            ).fetchall()
        if not rows:
            break
        last_rowid = int(rows[-1]["source_rowid"])
        for row in rows:
            summary["scanned"] += 1
            if source_table == _RUN_HISTORY_RUNS_TABLE:
                raw_bytes = _run_history_raw_bytes(row["run_json"])
                source_identity = f"run_id:{str(row['run_id'] or '').strip()}" if str(row["run_id"] or "").strip() else f"rowid:{row['source_rowid']}"
                fingerprint = _run_history_source_run_fingerprint(str(row["run_id"] or "").strip(), str(row["created_at"] or ""), raw_bytes)
            else:
                source_identity = f"rowid:{row['source_rowid']}"
                fingerprint = _run_history_source_event_fingerprint(row, has_event_fingerprint)
            if _run_history_ledger_has_exact(conn, migration_id, source_table, source_identity, fingerprint):
                continue
            if summary["processed"] >= batch_size:
                break
            summary["processed"] += 1
            if not dry_run:
                conn.execute("BEGIN IMMEDIATE")
            try:
                disposition, _ = (
                    _run_history_process_run(conn, row, migration_id=migration_id, dry_run=dry_run)
                    if source_table == _RUN_HISTORY_RUNS_TABLE
                    else _run_history_process_event(conn, row, migration_id=migration_id, dry_run=dry_run, has_event_fingerprint=has_event_fingerprint)
                )
                summary[disposition] += 1
                if not dry_run:
                    conn.commit()
            except Exception:
                if not dry_run and conn.in_transaction:
                    conn.rollback()
                raise
    return summary


def backfill_legacy_run_history(
    database_path: Path | str,
    *,
    batch_size: int = 100,
    dry_run: bool = False,
    migration_id: str = RUN_HISTORY_MIGRATION_ID,
) -> dict[str, Any]:
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    path = Path(database_path)
    if not path.exists():
        raise FileNotFoundError(path)
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        if dry_run:
            if not _run_history_table_exists(conn, "pipeline_runs"):
                raise DatabaseSchemaIncompatibleError(int(conn.execute("PRAGMA user_version").fetchone()[0]))
        else:
            _require_control_plane_schema(conn)
            _ensure_process_event_tables(conn, migrate_legacy=False)
            conn.commit()
        runs = _run_history_process_sources(
            conn,
            source_table=_RUN_HISTORY_RUNS_TABLE,
            batch_size=batch_size,
            migration_id=migration_id,
            dry_run=dry_run,
        )
        events = _run_history_process_sources(
            conn,
            source_table=_RUN_HISTORY_EVENTS_TABLE,
            batch_size=batch_size,
            migration_id=migration_id,
            dry_run=dry_run,
        )
    return {
        "migration_id": migration_id,
        "database": str(path),
        "dry_run": dry_run,
        "runs": runs,
        "events": events,
    }


def get_run_history_migration_status(
    database_path: Path | str,
    *,
    migration_id: str = RUN_HISTORY_MIGRATION_ID,
) -> dict[str, Any]:
    path = Path(database_path)
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        source_counts = {}
        for table_name in (_RUN_HISTORY_RUNS_TABLE, _RUN_HISTORY_EVENTS_TABLE):
            source_counts[table_name] = int(conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]) if _run_history_table_exists(conn, table_name) else 0
        ledger_rows = []
        if _run_history_table_exists(conn, "run_history_migration_ledger"):
            ledger_rows = [dict(row) for row in conn.execute(
                "SELECT migration_id, source_table, source_identity, source_fingerprint, disposition, canonical_id, error_code, created_at, updated_at FROM run_history_migration_ledger WHERE migration_id=? ORDER BY source_table, source_identity, source_fingerprint",
                (migration_id,),
            ).fetchall()]
    dispositions: dict[str, int] = {}
    for row in ledger_rows:
        key = f"{row['source_table']}:{row['disposition']}"
        dispositions[key] = dispositions.get(key, 0) + 1
    return {
        "migration_id": migration_id,
        "source_counts": source_counts,
        "ledger_count": len(ledger_rows),
        "dispositions": dispositions,
        "ledger": ledger_rows,
    }


def list_run_stages(run_id: str) -> list[dict[str, Any]]:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM run_stage_executions WHERE run_id=? ORDER BY ordinal",
            (run_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def query_runs(
    *,
    view: str = "active",
    search: str = "",
    page: int = 1,
    page_size: int = 20,
    date_range: str = "all",
    timezone: str | None = None,
) -> dict[str, Any]:
    if page_size not in {10, 20, 50, 100, 500}:
        raise ValueError("page_size must be 10, 20, 50, 100, or 500")
    if view not in {"active", "archived", "all"}:
        raise ValueError("view must be active, archived, or all")
    normalized_search = _normalize_run_search_text(search).strip()
    start = date_range_start(date_range, timezone)
    escaped_search = normalized_search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    search_clauses: list[str] = []
    params: list[Any] = []
    if normalized_search:
        search_clauses.append("p.search_text_normalized LIKE ? ESCAPE '\\'")
        params.append(f"%{escaped_search}%")
    search_predicate = " AND ".join(search_clauses) or "1=1"
    count_clauses = list(search_clauses)
    count_params = list(params)
    if start is not None:
        count_clauses.append("p.created_at >= ?")
        count_params.append(start)
    count_predicate = " AND ".join(count_clauses) or "1=1"
    clauses = list(search_clauses)
    if view == "active":
        clauses.append("p.archived_at IS NULL")
    elif view == "archived":
        clauses.append("p.archived_at IS NOT NULL")
    if start is not None:
        clauses.append("p.created_at >= ?")
        params.append(start)
    predicate = " AND ".join(clauses) or "1=1"
    projection = """
        p.run_id,
        p.run_name,
        p.backend_status,
        p.status_detail,
        p.created_at,
        p.started_at,
        p.finished_at,
        p.archived_at,
        p.queue_job_id,
        p.total_jobs,
        p.passed_jobs,
        p.rejected_jobs,
        p.cvs_generated,
        p.progress_completed,
        p.progress_total,
        p.settings_used_json,
        p.warning_json,
        p.error_code,
        p.error_message,
        p.partial_completion,
        p.row_revision,
        json_extract(p.compatibility_json, '$.completed_stages') AS completed_stages_json,
        CASE WHEN
            length(trim(COALESCE(p.settings_used_json, ''))) > 0
            OR length(trim(COALESCE(json_extract(p.compatibility_json, '$.results_export_json'), ''))) > 0
            OR length(trim(COALESCE(json_extract(p.compatibility_json, '$.effective_settings_json'), ''))) > 0
            OR length(trim(COALESCE(json_extract(p.compatibility_json, '$.cv_generation_debug_json'), ''))) > 0
            OR length(trim(COALESCE(json_extract(p.compatibility_json, '$.stage_transition_artifacts_json'), ''))) > 0
            OR length(trim(COALESCE(json_extract(p.compatibility_json, '$.stage_artifacts_json'), ''))) > 0
            OR length(trim(COALESCE(json_extract(p.compatibility_json, '$.settings_used_json'), ''))) > 0
            THEN 1 ELSE 0
        END AS debug_bundle_available,
        i.original_filename AS input_original_filename,
        i.candidate_profile_id AS input_candidate_profile_id,
        i.candidate_profile_name AS input_candidate_profile_name,
        EXISTS (
            SELECT 1 FROM process_events e
            WHERE e.process_type = 'pipeline' AND e.process_id = p.run_id
        ) AS reconciliation_has_events
    """
    db_path = Path(_local_sqlite_path())
    with _sqlite_connection(db_path, read_only=db_path.exists()) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        counts = conn.execute(
            f"""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN p.archived_at IS NULL THEN 1 ELSE 0 END) AS active_count,
                   SUM(CASE WHEN p.archived_at IS NOT NULL THEN 1 ELSE 0 END) AS archived_count
            FROM pipeline_runs p
                WHERE {count_predicate}
                """,
                count_params,
        ).fetchone()
        visible_total = conn.execute(
            f"SELECT COUNT(*) FROM pipeline_runs p WHERE {predicate}", params
        ).fetchone()[0]
        page_number = max(1, int(page))
        offset = (page_number - 1) * page_size
        rows = conn.execute(
            f"""
            SELECT {projection}
            FROM pipeline_runs p
            LEFT JOIN run_inputs i ON i.run_id = p.run_id
            WHERE {predicate}
            ORDER BY p.created_at DESC, p.run_id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, page_size, offset),
        ).fetchall()
        page_run_ids = [str(row["run_id"]) for row in rows]
        stage_row_count_by_run_id: dict[str, int] = {}
        stage_completed_count_by_run_id: dict[str, int] = {}
        job_counts_by_run_id: dict[str, tuple[int, int, int, int]] = {}
        if page_run_ids:
            run_placeholders = ",".join("?" for _ in page_run_ids)
            for stage_row in conn.execute(
                f"""SELECT s.run_id,
                           COUNT(s.stage_id) AS total_stages,
                           SUM(CASE
                                   WHEN p.backend_status IN ('queued','running','cancelling','awaiting_continue')
                                       AND s.status='skipped' THEN 0
                                   WHEN s.status IN ('succeeded','warning','partial','failed','cancelled','skipped')
                                       THEN 1 ELSE 0
                               END) AS completed_stages
                    FROM run_stage_executions s
                    JOIN pipeline_runs p ON p.run_id=s.run_id
                    WHERE s.run_id IN ({run_placeholders})
                    GROUP BY s.run_id""",
                page_run_ids,
            ).fetchall():
                rid = str(stage_row["run_id"])
                stage_row_count_by_run_id[rid] = int(stage_row["total_stages"] or 0)
                stage_completed_count_by_run_id[rid] = int(stage_row["completed_stages"] or 0)
            for job_agg in conn.execute(
                f"""SELECT
                        j.run_id,
                        COUNT(*) AS job_count,
                        COUNT(r.run_job_id) AS evidence_count,
                        SUM(CASE
                            WHEN r.status IN ('passed','generated') THEN 1
                            WHEN r.status = 'review_required' AND EXISTS (
                                SELECT 1 FROM cv_versions v
                                WHERE v.run_job_id = j.run_job_id
                                  AND v.generation_status IN ('generated','review_required','not_validated','pdf_failed')
                                  AND v.content_length > 0 AND v.content_checksum IS NOT NULL
                            ) THEN 1
                            ELSE 0
                        END) AS passed_count,
                        SUM(CASE
                            WHEN r.status IN ('rejected','blocked','failed') THEN 1
                            WHEN r.status = 'skipped' AND r.skip_is_terminal_rejection = 1 THEN 1
                            WHEN r.status = 'review_required' AND NOT EXISTS (
                                SELECT 1 FROM cv_versions v
                                WHERE v.run_job_id = j.run_job_id
                                  AND v.generation_status IN ('generated','review_required','not_validated','pdf_failed')
                                  AND v.content_length > 0 AND v.content_checksum IS NOT NULL
                            ) THEN 1
                            ELSE 0
                        END) AS rejected_count
                    FROM run_jobs j
                    LEFT JOIN run_job_stage_results r
                      ON r.run_job_id = j.run_job_id AND r.stage_id = j.current_stage_id
                    WHERE j.run_id IN ({run_placeholders})
                    GROUP BY j.run_id""",
                page_run_ids,
            ).fetchall():
                job_counts_by_run_id[str(job_agg["run_id"])] = (
                    int(job_agg["job_count"] or 0),
                    int(job_agg["evidence_count"] or 0),
                    int(job_agg["passed_count"] or 0),
                    int(job_agg["rejected_count"] or 0),
                )
        terminal_counts_by_run_id: dict[str, dict[str, int]] = {}
        progress_completed_by_run_id: dict[str, int] = {}
        progress_total_by_run_id: dict[str, int] = {}
        for row in rows:
            rid = str(row["run_id"])
            job_count, evidence_count, passed_count, rejected_count = job_counts_by_run_id.get(
                rid, (0, 0, 0, 0)
            )
            if job_count > 0 and (
                evidence_count == job_count
                or str(row["backend_status"]) == RunStatus.AWAITING_CONTINUE.value
            ):
                terminal_counts_by_run_id[rid] = {
                    "passed": passed_count,
                    "rejected": rejected_count,
                    "skipped": max(0, job_count - passed_count - rejected_count),
                }
            elif (
                job_count > 0
                and str(row["backend_status"])
                in {RunStatus.QUEUED.value, RunStatus.RUNNING.value, RunStatus.CANCELLING.value}
            ):
                terminal_counts_by_run_id[rid] = {
                    "passed": passed_count,
                    "rejected": rejected_count,
                    "skipped": 0,
                }
            else:
                stored_total = max(0, int(row["total_jobs"] or 0))
                stored_passed = max(0, int(row["passed_jobs"] or 0))
                stored_rejected = max(0, int(row["rejected_jobs"] or 0))
                terminal_counts_by_run_id[rid] = {
                    "passed": stored_passed,
                    "rejected": stored_rejected,
                    "skipped": max(0, stored_total - stored_passed - stored_rejected),
                }
            stage_total = stage_row_count_by_run_id.get(rid, 0)
            progress_completed_by_run_id[rid] = (
                stage_completed_count_by_run_id.get(rid, 0)
                if stage_total
                else int(row["progress_completed"])
            )
            progress_total_by_run_id[rid] = stage_total if stage_total else int(row["progress_total"])

    def list_projection(row: sqlite3.Row) -> dict[str, Any] | None:
        status = RunStatus(str(row["backend_status"]))
        created_at = _parse_dt(row["created_at"]) or datetime.datetime.now(datetime.timezone.utc)
        started_at = _parse_dt(row["started_at"])
        finished_at = _parse_dt(row["finished_at"])
        archived_at = _parse_dt(row["archived_at"])
        completed_stages_raw = row["completed_stages_json"]
        try:
            parsed_completed_stages = json.loads(str(completed_stages_raw)) if completed_stages_raw else []
        except (TypeError, ValueError):
            parsed_completed_stages = []
        completed_stages = (
            [str(stage) for stage in parsed_completed_stages]
            if isinstance(parsed_completed_stages, list)
            else []
        )
        run = PipelineRun(
            run_id=str(row["run_id"]),
            status=status,
            triggered_by="",
            trigger_source="",
            jobs_path="",
            config_path="",
            created_at=created_at,
            queue_job_id=row["queue_job_id"],
            total_jobs=int(row["total_jobs"]),
            archived_at=archived_at,
            completed_stages=completed_stages or None,
            results_export_json="available" if bool(row["debug_bundle_available"]) else None,
        )
        total_jobs = int(row["total_jobs"])
        terminal_counts = terminal_counts_by_run_id.get(
            run.run_id, {"passed": 0, "rejected": 0, "skipped": 0}
        )
        return {
            "run_id": run.run_id,
            "run_name": str(row["run_name"]),
            "backend_status": run.status.value,
            "display_status": run_display_status(run.status),
            "status_detail": row["status_detail"],
            "created_at": created_at.isoformat(),
            "started_at": started_at.isoformat() if started_at else None,
            "finished_at": finished_at.isoformat() if finished_at else None,
            "archived_at": archived_at.isoformat() if archived_at else None,
            "counts": {
                "total": total_jobs,
                "passed": terminal_counts["passed"],
                "rejected": terminal_counts["rejected"],
                "skipped": terminal_counts["skipped"],
                "cvs_generated": int(row["cvs_generated"]),
            },
            "progress": {
                "completed": progress_completed_by_run_id.get(
                    run.run_id, int(row["progress_completed"])
                ),
                "total": progress_total_by_run_id.get(
                    run.run_id, int(row["progress_total"])
                ),
            },
            "warnings": _json_dict(row["warning_json"]),
            "errors": {"code": row["error_code"], "message": row["error_message"]},
            "partial_completion": bool(row["partial_completion"]),
            "input": {
                "original_filename": row["input_original_filename"],
                "candidate_profile_id": row["input_candidate_profile_id"],
                "candidate_profile_name": row["input_candidate_profile_name"],
            },
            "capabilities": _run_capabilities(run),
            "integrity_warnings": [],
            "debug_bundle": _debug_bundle_projection(run),
            "links": {},
            "_reconciliation": {
                "queue_job_id": run.queue_job_id,
                "row_revision": int(row["row_revision"]),
                "has_events": bool(row["reconciliation_has_events"]),
                "completed_stages": list(run.completed_stages or []),
            },
        }

    items = [item for row in rows if (item := list_projection(row)) is not None]
    page_number = max(1, int(page))
    return {
        "items": items,
        "total": int(visible_total or 0),
        "active_count": int(counts["active_count"] or 0),
        "archived_count": int(counts["archived_count"] or 0),
        "page": page_number,
        "page_size": page_size,
    }


def query_shortlist_admission_decisions(
    run_id: str,
    *,
    page: int = 1,
    page_size: int = 50,
    search: str = "",
) -> dict[str, Any]:
    """Return the complete shortlist decision envelope, including exclusions."""
    if page_size not in {10, 20, 50, 100}:
        raise ValueError("page_size must be 10, 20, 50, or 100")
    page_number = max(1, int(page))
    pattern = f"%{str(search or '').strip()}%"
    with _sqlite_connection(Path(_local_sqlite_path()), read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        table_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shortlist_admission_ledger'"
        ).fetchone()
        if table_exists is None:
            return {"items": [], "total": 0, "page": page_number, "page_size": page_size}
        where = "run_id = ? AND (job_url LIKE ? OR job_identity LIKE ?)"
        params: list[Any] = [run_id, pattern, pattern]
        total = int(conn.execute(f"SELECT COUNT(*) FROM shortlist_admission_ledger WHERE {where}", params).fetchone()[0])
        offset = (page_number - 1) * page_size
        rows = conn.execute(
            f"SELECT * FROM shortlist_admission_ledger WHERE {where} ORDER BY admitted DESC, admission_rank ASC, job_identity ASC LIMIT ? OFFSET ?",
            [*params, page_size, offset],
        ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        raw_decision = item.get("decision_json")
        if raw_decision:
            try:
                item["coverage"] = json.loads(raw_decision)
            except (TypeError, ValueError):
                item["coverage"] = None
        items.append(item)
    return {"items": items, "total": total, "page": page_number, "page_size": page_size}


def reserve_idempotent_action(scope: str, key: str, fingerprint: str) -> dict[str, Any]:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM idempotent_actions WHERE action_scope=? AND idempotency_key=?",
            (scope, key),
        ).fetchone()
        if row is not None:
            if row["request_fingerprint"] != fingerprint:
                raise ValueError("idempotency_conflict")
            if row["status"] == "failed":
                now = datetime.datetime.now(datetime.timezone.utc).isoformat()
                claimed = conn.execute(
                    "UPDATE idempotent_actions SET status='queued', response_json=NULL, updated_at=? WHERE action_id=? AND status='failed'",
                    (now, row["action_id"]),
                )
                conn.commit()
                if claimed.rowcount == 1:
                    return {
                        "action_id": row["action_id"],
                        "status": "queued",
                        "replayed": False,
                        "response": None,
                        "binary_response": None,
                    }
                row = conn.execute(
                    "SELECT * FROM idempotent_actions WHERE action_scope=? AND idempotency_key=?",
                    (scope, key),
                ).fetchone()
            return {
                "action_id": row["action_id"],
                "status": row["status"],
                "replayed": True,
                "response": json.loads(row["response_json"]) if row["response_json"] else None,
                "binary_response": {
                    "content": bytes(row["response_blob"]),
                    "media_type": str(row["response_media_type"]),
                    "filename": str(row["response_filename"]),
                    "checksum": str(row["response_checksum"]),
                } if row["response_blob"] is not None else None,
            }
        action_id = str(uuid.uuid4())
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO idempotent_actions (
                action_id, action_scope, idempotency_key, request_fingerprint,
                status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'queued', ?, ?)
            """,
            (action_id, scope, key, fingerprint, now, now),
        )
        conn.commit()
    return {
        "action_id": action_id,
        "status": "queued",
        "replayed": False,
        "response": None,
        "binary_response": None,
    }


def complete_idempotent_action(action_id: str, response: dict[str, Any]) -> None:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.execute(
            "UPDATE idempotent_actions SET status='succeeded', response_json=?, updated_at=? WHERE action_id=?",
            (json.dumps(response, sort_keys=True), datetime.datetime.now(datetime.timezone.utc).isoformat(), action_id),
        )
        conn.commit()


def fail_idempotent_action(action_id: str) -> None:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.execute(
            "UPDATE idempotent_actions SET status='failed', response_json=NULL, updated_at=? WHERE action_id=?",
            (datetime.datetime.now(datetime.timezone.utc).isoformat(), action_id),
        )
        conn.commit()


def set_bookmark(run_job_id: str) -> dict[str, Any]:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        job = conn.execute("SELECT * FROM run_jobs WHERE run_job_id=?", (run_job_id,)).fetchone()
        if job is None:
            raise ValueError("job_not_found")
        snapshot = {key: job[key] for key in ("title", "company", "location", "source_url")}
        bookmark_id = str(uuid.uuid4())
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO bookmarks (bookmark_id, run_id, run_job_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(run_job_id) DO UPDATE SET updated_at = excluded.updated_at
            """,
            (bookmark_id, job["run_id"], run_job_id, now, now),
        )
        bookmark_id = str(
            conn.execute(
                "SELECT bookmark_id FROM bookmarks WHERE run_job_id = ?", (run_job_id,)
            ).fetchone()[0]
        )
        conn.commit()
    return {"bookmark_id": bookmark_id, "run_job_id": run_job_id, "display_snapshot": snapshot}

def complete_idempotent_binary_action(
    action_id: str,
    content: bytes,
    *,
    media_type: str,
    filename: str,
) -> None:
    checksum = hashlib.sha256(content).hexdigest()
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.execute(
            """UPDATE idempotent_actions
               SET status='succeeded', response_json=NULL, response_blob=?,
                   response_media_type=?, response_filename=?, response_checksum=?, updated_at=?
               WHERE action_id=?""",
            (
                content,
                media_type,
                filename,
                checksum,
                datetime.datetime.now(datetime.timezone.utc).isoformat(),
                action_id,
            ),
        )
        conn.commit()


def clear_bookmark(run_job_id: str) -> dict[str, Any]:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        cursor = conn.execute("DELETE FROM bookmarks WHERE run_job_id=?", (run_job_id,))
        conn.commit()
    return {"cleared": bool(cursor.rowcount)}


def list_bookmarks() -> list[dict[str, Any]]:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT b.*, j.source_fingerprint, j.title, j.company, j.location, j.source_url
            FROM bookmarks AS b
            JOIN run_jobs AS j ON j.run_job_id = b.run_job_id
            ORDER BY b.created_at DESC, b.bookmark_id
            """
        ).fetchall()
    return [
        {
            **dict(row),
            "display_snapshot": {
                key: row[key] for key in ("title", "company", "location", "source_url")
            },
        }
        for row in rows
    ]


def list_run_job_ids_for_run(run_id: str) -> list[str]:
    with _sqlite_connection(Path(_local_sqlite_path()), read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT run_job_id FROM run_jobs WHERE run_id=? ORDER BY source_index",
            (run_id,),
        ).fetchall()
    return [str(row["run_job_id"]) for row in rows]

def _bookmark_filter_sql(
    *, search: str, stage: str | None, result: str | None
) -> tuple[list[str], list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if search.strip():
        clauses.append(
            "(j.title LIKE ? COLLATE NOCASE OR COALESCE(NULLIF(j.company, ''), "
            "json_extract(j.source_snapshot_json, '$.company_name'), "
            "json_extract(j.source_snapshot_json, '$.companyName'), '') LIKE ? COLLATE NOCASE "
            "OR j.search_text_normalized LIKE ? COLLATE NOCASE)"
        )
        params.extend([f"%{search.strip()}%"] * 3)
    if stage:
        clauses.append(
            "EXISTS (SELECT 1 FROM run_job_stage_results sr WHERE sr.run_job_id = j.run_job_id AND sr.stage_id = ?)"
        )
        params.append(stage)
    if result:
        clauses.append(
            "EXISTS (SELECT 1 FROM run_job_stage_results sr WHERE sr.run_job_id = j.run_job_id AND sr.result_bucket = ?)"
        )
        params.append(result)
    return clauses, params

def query_bookmarks(
    *,
    search: str = "",
    stage: str | None = None,
    result: str | None = None,
    page: int = 1,
    page_size: int = 20,
    sort: str = "bookmarked_desc",
    date_range: str = "today",
    timezone: str | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    if page_size not in {10, 20, 50}:
        raise ValueError("page_size must be 10, 20, or 50")
    if sort != "bookmarked_desc":
        raise ValueError("bookmark_sort_invalid")
    path = database_path or Path(_local_sqlite_path())
    start = date_range_start(date_range, timezone)
    date_clause = " AND b.created_at >= ?" if start is not None else ""
    date_params = (start,) if start is not None else ()
    with _provider_store_connection(path, write=False) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""SELECT b.bookmark_id, b.created_at AS bookmarked_at,
                       r.run_id, r.run_name, j.*,
                       cv.version_id AS cv_version_id,
                       cv.generation_status AS cv_generation_status,
                       CASE WHEN cv.generation_status IN ('generated', 'review_required', 'not_validated', 'pdf_failed')
                            AND cv.content_checksum IS NOT NULL
                            AND cv.content_length IS NOT NULL THEN 1 ELSE 0 END AS cv_available
                FROM bookmarks b
                JOIN run_jobs j ON j.run_job_id=b.run_job_id
                JOIN pipeline_runs r ON r.run_id=b.run_id
                LEFT JOIN cv_versions cv ON cv.version_id=j.current_cv_version_id
                WHERE 1=1{date_clause}
                 ORDER BY b.created_at DESC, b.bookmark_id"""
            , date_params
        ).fetchall()
    raw_items = [dict(row) for row in rows]
    projection_by_job: dict[str, dict[str, Any]] = {}
    for run_id in {str(item["run_id"]) for item in raw_items}:
        projected, _totals = _filtered_run_job_rows(
            run_id,
            stage=stage,
            result_bucket=result,
            search=search,
            database_path=path,
        )
        projection_by_job.update({str(item["run_job_id"]): item for item in projected})
    items = []
    for item in raw_items:
        projection = projection_by_job.get(str(item["run_job_id"]))
        if projection is None:
            continue
        item["source_snapshot"] = json.loads(item.pop("source_snapshot_json"))
        item.pop("skills_json")
        for internal_col in ("search_text_normalized", "title_sort_key", "query_projection_version"):
            item.pop(internal_col, None)
        for key in (
            "company",
            "location",
            "work_mode",
            "language",
            "seniority",
            "role_family",
            "domain",
            "skills",
            "skills_display",
            "skills_display_source",
            "stage_id",
            "status",
            "outcome_code",
            "reason_code",
            "evidence",
            "result_bucket",
            "stage_summaries",
        ):
            item[key] = projection[key]
        item["capabilities"] = projection["capabilities"]
        item["cv_available"] = int(item["cv_available"])
        items.append(item)
    total = len(items)
    offset = (max(1, page) - 1) * page_size
    return {"items": items[offset:offset + page_size], "total": total, "page": max(1, page), "page_size": page_size}

def resolve_job_selection(
    run_job_ids: list[str],
    *,
    scope: str,
    run_id: str | None = None,
    search: str = "",
    stage: str | None = None,
    result: str | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    selected = list(dict.fromkeys(str(value).strip() for value in run_job_ids if str(value).strip()))
    if not selected:
        raise ValueError("selection_required")
    if len(selected) > 5000:
        raise ValueError("selection_too_large")
    clauses, params = _bookmark_filter_sql(search="", stage=stage, result=result)
    if scope == "bookmarks":
        from_sql = "bookmarks b JOIN run_jobs j ON j.run_job_id=b.run_job_id"
    elif scope == "run_jobs" and run_id:
        from_sql = "run_jobs j"
        clauses.append("j.run_id = ?")
        params.append(run_id)
    else:
        raise ValueError("invalid_selection_scope")
    placeholders = ",".join("?" for _ in selected)
    clauses.append(f"j.run_job_id IN ({placeholders})")
    params.extend(selected)
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT j.run_job_id, j.run_id FROM {from_sql} WHERE {' AND '.join(clauses)}",
            params,
        ).fetchall()
        normalized_search = search.strip().casefold()
        if normalized_search:
            ids_by_run: dict[str, list[str]] = {}
            for row in rows:
                ids_by_run.setdefault(str(row["run_id"]), []).append(str(row["run_job_id"]))
            matched = set()
            for matched_run, ids in ids_by_run.items():
                for item in _hydrate_run_job_ids(conn, matched_run, ids, stage=stage):
                    searchable = _build_run_job_search_text(
                        title=item.get("title"), company=item.get("company"),
                        location=item.get("location"), work_mode=item.get("work_mode"),
                        language=item.get("language"), seniority=item.get("seniority"),
                        role_family=item.get("role_family"), domain=item.get("domain"),
                        skills=item.get("skills_display", []),
                    ) + " " + str(item.get("outcome_code") or "").casefold() + " " + str(item.get("reason_code") or "").casefold()
                    if normalized_search in searchable:
                        matched.add(str(item["run_job_id"]))
        else:
            matched = {str(row["run_job_id"]) for row in rows}
    matched_ids = [value for value in selected if value in matched]
    excluded_ids = [value for value in selected if value not in matched]
    return {
        "selected_count": len(selected),
        "matched_count": len(matched_ids),
        "excluded_count": len(excluded_ids),
        "matched_run_job_ids": matched_ids,
        "excluded_run_job_ids": excluded_ids,
    }

def remove_bookmarks(
    run_job_ids: list[str],
    *,
    search: str = "",
    stage: str | None = None,
    result: str | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    path = database_path or Path(_local_sqlite_path())
    selection = resolve_job_selection(
        run_job_ids, scope="bookmarks", search=search, stage=stage, result=result,
        database_path=path,
    )
    matched = selection["matched_run_job_ids"]
    if matched:
        placeholders = ",".join("?" for _ in matched)
        with _sqlite_connection(path) as conn:
            conn.execute(f"DELETE FROM bookmarks WHERE run_job_id IN ({placeholders})", matched)
            conn.commit()
    return {**selection, "removed_count": len(matched)}

def list_selected_jobs(
    run_job_ids: list[str],
    *,
    bookmarks_only: bool = False,
    database_path: Path | None = None,
) -> list[dict[str, Any]]:
    ids = list(dict.fromkeys(run_job_ids))
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    bookmark_join = "JOIN bookmarks b ON b.run_job_id=j.run_job_id" if bookmarks_only else ""
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""SELECT r.run_id, r.run_name, j.* FROM run_jobs j
                JOIN pipeline_runs r ON r.run_id=j.run_id
                {bookmark_join}
                WHERE j.run_job_id IN ({placeholders})""",
            ids,
        ).fetchall()
    by_id = {str(row["run_job_id"]): dict(row) for row in rows}
    return [by_id[value] for value in ids if value in by_id]


def archive_run(run_id: str, archived_by: str, *_compat_args: Any, **_compat_kwargs: Any) -> None:
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE pipeline_runs SET archived_at=?, archived_by=?, row_revision=row_revision+1 WHERE run_id=?",
            (now_iso, archived_by, run_id),
        )
        conn.commit()


def unarchive_run(run_id: str, *_compat_args: Any, **_compat_kwargs: Any) -> None:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE pipeline_runs SET archived_at=NULL, archived_by=NULL, row_revision=row_revision+1 WHERE run_id=?",
            (run_id,),
        )
        conn.commit()


def request_run_cancel(
    run_id: str,
    requested_by: str,
    new_status: str,
    *_compat_args: Any,
    **_compat_kwargs: Any,
) -> bool:
    """Record cancellation and finish runs that have no worker to do it."""
    now = datetime.datetime.now(datetime.timezone.utc)

    def mutate(run: PipelineRun) -> PipelineRun:
        if run.status in {RunStatus.CANCELLED, RunStatus.SUCCEEDED, RunStatus.FAILED}:
            return run
        terminalize = new_status == RunStatus.CANCELLED.value or (
            run.status is RunStatus.QUEUED and run.started_at is None
        )
        return dataclasses.replace(
            run,
            status=RunStatus.CANCELLED if terminalize else RunStatus(new_status),
            cancel_requested_at=now,
            cancel_requested_by=requested_by,
            finished_at=now if terminalize else run.finished_at,
        )

    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT *, json_extract(compatibility_json, '$.checkpoint_payload_json') AS stored_checkpoint "
            "FROM pipeline_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            conn.rollback()
            return False
        # Cancellation updates metadata only: preserve the exact stored string
        # without reading/recompressing its resume bytes, even if it is corrupt.
        run = _normalized_run_from_row(row, include_checkpoint=False)
        if run is None:
            conn.rollback()
            return False
        updated = mutate(run)
        terminal_result_job_ids: list[str] = []
        if updated.status is RunStatus.CANCELLED:
            terminal_result_job_ids = _materialize_cancelled_job_results(conn, run_id, now)
            terminal_counts = _recomputed_terminal_counts(
                conn, run_id, _usable_cv_job_ids(conn, run_id, metadata_only=True)
            )
            total_jobs = int(
                conn.execute(
                    "SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (run_id,)
                ).fetchone()[0]
            )
            usable_results = int(
                conn.execute(
                    """SELECT COUNT(*) FROM run_job_stage_results r
                       JOIN run_jobs j ON j.run_job_id=r.run_job_id
                       WHERE j.run_id=? AND r.status IN ('passed','generated','review_required')""",
                    (run_id,),
                ).fetchone()[0]
            )
            partial_completion = bool(run.partial_completion or usable_results > 0)
            updated = dataclasses.replace(
                updated,
                total_jobs=total_jobs,
                passed_filter=terminal_counts["passed"],
                rejected_jobs=terminal_counts["rejected"],
                partial_completion=partial_completion,
                progress_completed=len(PROTOTYPE_STAGES),
                progress_total=len(PROTOTYPE_STAGES),
                status_detail="partial_completion" if partial_completion else RunStatus.CANCELLED.value,
            )
        _write_normalized_run(conn, updated, insert=False, preserved_checkpoint=row["stored_checkpoint"])
        if updated.status is RunStatus.CANCELLED and run.status not in {
            RunStatus.CANCELLED, RunStatus.SUCCEEDED, RunStatus.FAILED
        }:
            conn.execute(
                """UPDATE run_stage_executions
                   SET status='cancelled', finished_at=COALESCE(finished_at, ?), row_revision=row_revision+1
                   WHERE run_id=? AND status IN ('pending','running')""",
                (now.isoformat(), run_id),
            )
        if updated.status is RunStatus.CANCELLED:
            _refresh_run_job_result_aggregates_in_conn(
                conn, run_id, run_job_ids=terminal_result_job_ids
            )
        conn.commit()
        return True


def preview_delete_archived_runs(run_ids: list[str]) -> dict[str, Any]:
    requested = list(dict.fromkeys(str(value).strip() for value in run_ids if str(value).strip()))
    if not requested:
        raise ValueError("selection_required")
    if len(requested) > 5000:
        raise ValueError("selection_too_large")
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        return _delete_archived_run_state(conn, requested)

def _delete_archived_run_state(
    conn: sqlite3.Connection,
    requested: list[str],
) -> dict[str, Any]:
    placeholders = ",".join("?" for _ in requested)
    rows = conn.execute(
        f"""SELECT r.run_id, r.archived_at,
                   COUNT(DISTINCT b.bookmark_id) AS bookmark_count,
                   COUNT(DISTINCT src.suggestion_id) AS synonym_source_count
            FROM pipeline_runs r
            LEFT JOIN bookmarks b ON b.run_id = r.run_id
            LEFT JOIN synonym_suggestion_sources src ON src.run_id = r.run_id
            WHERE r.run_id IN ({placeholders})
            GROUP BY r.run_id, r.archived_at""",
        requested,
    ).fetchall()
    by_id = {str(row["run_id"]): row for row in rows}
    eligible = [run_id for run_id in requested if run_id in by_id and by_id[run_id]["archived_at"]]
    blocked = [run_id for run_id in requested if run_id in by_id and not by_id[run_id]["archived_at"]]
    missing = [run_id for run_id in requested if run_id not in by_id]
    return {
        "requested_run_ids": requested,
        "eligible_run_ids": eligible,
        "blocked_run_ids": blocked,
        "missing_run_ids": missing,
        "bookmark_count": sum(int(by_id[run_id]["bookmark_count"]) for run_id in eligible),
        "state_tokens": [
            _policy_checksum({
                "run_id": run_id,
                "archived_at": by_id[run_id]["archived_at"],
                "bookmark_count": int(by_id[run_id]["bookmark_count"]),
                "synonym_source_count": int(by_id[run_id]["synonym_source_count"]),
            })
            for run_id in eligible
        ],
    }

def _cleanup_deleted_run_files(run_id: str) -> None:
    legacy_event_file = _local_event_history_file(run_id)
    legacy_event_file.unlink(missing_ok=True)
    journal_dir = _process_event_journal_dir("pipeline", run_id)
    if journal_dir.exists():
        shutil.rmtree(journal_dir)
    artifact_root = Path("artifacts").resolve()
    artifact_dir = (artifact_root / f"live_run_{run_id}").resolve()
    if artifact_dir.parent != artifact_root:
        raise OSError("run artifact path is outside artifact root")
    if artifact_dir.exists():
        shutil.rmtree(artifact_dir)

def delete_archived_runs(
    older_than_days: int | str,
    *_compat_args: Any,
    run_ids: list[str] | None = None,
    expected_state_tokens: list[str] | None = None,
    **_compat_kwargs: Any,
) -> dict[str, Any]:
    cutoff = None
    if older_than_days != "all":
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=int(older_than_days))
    requested = list(dict.fromkeys(str(value).strip() for value in (run_ids or []) if str(value).strip()))
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        state = _delete_archived_run_state(conn, requested) if requested else None
        if state is not None and expected_state_tokens is not None:
            if (
                state["blocked_run_ids"]
                or state["missing_run_ids"]
                or state["state_tokens"] != list(expected_state_tokens)
            ):
                conn.rollback()
                raise ValueError("delete_preview_stale")
        if requested:
            rows = conn.execute(
                "SELECT run_id, archived_at FROM pipeline_runs WHERE run_id IN ({})".format(
                    ",".join("?" for _ in requested)
                ),
                requested,
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT run_id, archived_at FROM pipeline_runs WHERE archived_at IS NOT NULL"
            ).fetchall()
        eligible = [
            str(row["run_id"])
            for row in rows
            if row["archived_at"]
            and (cutoff is None or datetime.datetime.fromisoformat(str(row["archived_at"])) <= cutoff)
        ]
        if requested:
            found = {str(row["run_id"]) for row in rows}
            not_found = [value for value in requested if value not in found]
            blocked = [value for value in requested if value in found and value not in eligible]
            if not_found or blocked:
                conn.rollback()
                return {
                    "requested_run_ids": requested,
                    "deleted_count": 0,
                    "deleted_run_ids": [],
                    "not_found_run_ids": not_found,
                    "blocked_run_ids": blocked,
                }
        bookmark_count = 0
        if eligible:
            placeholders = ",".join("?" for _ in eligible)
            bookmark_count = int(conn.execute(
                f"SELECT COUNT(*) FROM bookmarks WHERE run_id IN ({placeholders})", eligible
            ).fetchone()[0])
        deleted_cv_generation_artifacts = 0
        deleted_cv_generation_provider_outputs = 0
        if eligible:
            placeholders = ",".join("?" for _ in eligible)
            if (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_attempts'"
                ).fetchone()
                is not None
            ):
                conn.execute(
                    f"DELETE FROM run_attempts WHERE run_id IN ({placeholders})",
                    eligible,
                )
            deleted_cv_generation_provider_outputs = int(conn.execute(
                f"DELETE FROM cv_generation_provider_outputs WHERE run_id IN ({placeholders})",
                eligible,
            ).rowcount)
            deleted_cv_generation_artifacts = int(
                conn.execute(
                    f"DELETE FROM cv_generation_artifacts WHERE run_id IN ({placeholders})",
                    eligible,
                ).rowcount
            )
        conn.executemany("DELETE FROM pipeline_runs WHERE run_id=?", [(value,) for value in eligible])
        deleted_suggestions = conn.execute(
            """DELETE FROM synonym_suggestions
               WHERE review_status IN ('pending', 'declined')
                 AND NOT EXISTS (
                   SELECT 1 FROM synonym_suggestion_sources src
                   WHERE src.suggestion_id = synonym_suggestions.suggestion_id
                 )"""
        ).rowcount
        conn.commit()
    cleanup_failed_run_ids: list[str] = []
    for run_id in eligible:
        try:
            _cleanup_deleted_run_files(run_id)
        except OSError:
            cleanup_failed_run_ids.append(run_id)
    return {
        "requested_run_ids": requested,
        "deleted_count": len(eligible),
        "deleted_run_ids": eligible,
        "not_found_run_ids": [],
        "blocked_run_ids": [],
        "deleted_bookmark_count": bookmark_count,
        "deleted_synonym_suggestion_count": deleted_suggestions,
        "deleted_cv_generation_artifact_count": deleted_cv_generation_artifacts,
        "deleted_cv_generation_provider_output_count": deleted_cv_generation_provider_outputs,
        "filesystem_cleanup_failed_run_ids": cleanup_failed_run_ids,
        "filesystem_cleanup_error_code": (
            "run_files_cleanup_failed" if cleanup_failed_run_ids else None
        ),
    }


from fitcv_cp.run_attempt_store import (
    _parse_run_attempt_iso,
    _run_attempt_lease_delta,
    _run_attempt_row_to_dict,
    _run_attempt_utc,
    _run_attempts_table_exists,
    claim_run_attempt,
    list_run_attempts,
    record_run_attempt_diagnostic,
    reconcile_abandon_run_attempt,
    release_run_attempt,
    renew_run_attempt_lease,
    verify_run_attempt_ownership,
)

def update_run_queue_job_id(
    run_id: str,
    queue_job_id: str,
    *_args: Any,
    orchestration_backend: str | None = None,
    orchestration_run_id: str | None = None,
    **_kwargs: Any,
) -> PersistenceResult:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        updated = conn.execute(
            """UPDATE pipeline_runs
               SET queue_job_id=?, orchestration_backend=?, orchestration_run_id=?,
                   row_revision=row_revision+1
               WHERE run_id=?""",
            (queue_job_id, orchestration_backend, orchestration_run_id, run_id),
        ).rowcount
        if not updated:
            conn.rollback()
            return _persistence_result("degraded", "run_not_found")
        conn.commit()
    return _persistence_result("persisted")


def update_run_orchestration_binding(
    run_id: str,
    *_args: Any,
    queue_job_id: str | None,
    orchestration_backend: str | None,
    orchestration_run_id: str | None,
    **_kwargs: Any,
) -> PersistenceResult:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        updated = conn.execute(
            """UPDATE pipeline_runs
               SET queue_job_id=?, orchestration_backend=?, orchestration_run_id=?,
                   row_revision=row_revision+1
               WHERE run_id=?""",
            (queue_job_id, orchestration_backend, orchestration_run_id, run_id),
        ).rowcount
        if not updated:
            conn.rollback()
            return _persistence_result("degraded", "run_not_found")
        conn.commit()
    return _persistence_result("persisted")


def _apply_run_compatibility_field_in_conn(
    conn: sqlite3.Connection,
    run_id: str,
    field_name: str,
    value: Any,
    *,
    expected_row_revision: int | None = None,
    projected_structured_count: int | None = None,
    clear_results_export_dirty: bool = False,
    job_result_revision_delta: int = 0,
) -> PersistenceResult:
    _validate_pipeline_runs_json_field_name(field_name)
    json_update = f"json_set(compatibility_json, '$.{field_name}', ?)"
    if field_name == "stage_transition_artifacts_json":
        json_update = f"json_remove({json_update}, '$.stage_artifacts_json')"
    assignments = [f"compatibility_json = {json_update}"]
    params: list[Any] = [value]
    if field_name == "settings_used_json":
        assignments.append("settings_used_json = ?")
        params.append(value)
        assignments.append(
            "settings_revision = CASE WHEN length(trim(COALESCE(json_extract(compatibility_json, '$.effective_settings_json'), ''))) > 0 "
            "THEN settings_revision ELSE ? END"
        )
        params.append(hashlib.sha256(str(value or "{}").encode("utf-8")).hexdigest())
    elif field_name == "effective_settings_json":
        assignments.append("settings_revision = ?")
        params.append(hashlib.sha256(str(value or "{}").encode("utf-8")).hexdigest())
    if projected_structured_count is not None:
        assignments.append("projected_structured_count = ?")
        params.append(int(projected_structured_count))
    if clear_results_export_dirty:
        assignments.append("results_export_dirty = 0")
    if job_result_revision_delta:
        assignments.append("job_result_revision = job_result_revision + ?")
        params.append(int(job_result_revision_delta))
    assignments.append("row_revision = row_revision + 1")

    where_clause = "run_id = ?"
    params.append(run_id)
    if expected_row_revision is not None:
        where_clause = "run_id = ? AND row_revision = ?"
        params.append(int(expected_row_revision))

    updated = conn.execute(
        f"UPDATE pipeline_runs SET {', '.join(assignments)} WHERE {where_clause}",
        params,
    ).rowcount
    if not updated:
        if expected_row_revision is not None and conn.execute(
            "SELECT 1 FROM pipeline_runs WHERE run_id = ? LIMIT 1", (run_id,)
        ).fetchone() is not None:
            return _persistence_result("degraded", "run_revision_conflict")
        return _persistence_result("degraded", "run_not_found")
    return _persistence_result("persisted")


def _update_run_compatibility_field(run_id: str, field_name: str, value: Any) -> PersistenceResult:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        result = _apply_run_compatibility_field_in_conn(conn, run_id, field_name, value)
        if result["persistence_status"] != "persisted":
            conn.rollback()
            return result
        conn.commit()
    return result


def update_run_results_export(run_id: str, results_export_json: str, *_args: Any, **_kwargs: Any) -> PersistenceResult:
    db_path = Path(_local_sqlite_path())
    prepped = _prepare_export_projection_state(db_path, run_id, results_export_json)

    with _sqlite_connection(db_path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            run_row = conn.execute(
                """SELECT row_revision,
                          CASE WHEN json_valid(compatibility_json)
                               THEN json_extract(compatibility_json, '$.results_export_json') END
                               AS results_export_json,
                          results_export_dirty
                   FROM pipeline_runs WHERE run_id=?""",
                (run_id,),
            ).fetchone()
            if run_row is None:
                conn.rollback()
                return _persistence_result("degraded", "run_not_found")
            current_export_json = (
                str(run_row["results_export_json"])
                if run_row["results_export_json"] is not None
                else None
            )
            current_dirty = bool(run_row["results_export_dirty"])
            prepped_matches_row = (
                prepped is not None
                and int(run_row["row_revision"]) == prepped["prelock_row_revision"]
                and current_export_json == prepped["previous_export_json"]
                and current_dirty == prepped["prelock_dirty"]
            )
            prepared_proj: dict[str, Any] | None = None
            if prepped_matches_row:
                export_results_changed = bool(prepped["export_results_changed"])
                prepared_proj = prepped["prepared_projection"]
            else:
                # Concurrent export write after pre-lock preparation; recompute safely in-lock.
                export_results_changed, _ = _export_results_changed(
                    current_export_json, results_export_json
                )
            refresh_export_projection = export_results_changed or current_dirty
            precomputed_structured_count = (
                int(prepared_proj["structured_stats"][0])
                if refresh_export_projection and prepared_proj is not None
                else None
            )
            result = _apply_run_compatibility_field_in_conn(
                conn,
                run_id,
                "results_export_json",
                results_export_json,
                projected_structured_count=precomputed_structured_count,
                clear_results_export_dirty=(
                    refresh_export_projection and precomputed_structured_count is not None
                ),
                job_result_revision_delta=1 if export_results_changed else 0,
            )
            if result["persistence_status"] != "persisted":
                conn.rollback()
                return result
            if refresh_export_projection:
                actual_structured_count = _refresh_run_job_query_projections_in_conn(
                    conn,
                    run_id,
                    update_run=False,
                    _prepared_projection=prepared_proj,
                )
                if (
                    precomputed_structured_count is None
                    or actual_structured_count != precomputed_structured_count
                ):
                    conn.execute(
                        "UPDATE pipeline_runs SET projected_structured_count=?, results_export_dirty=0 WHERE run_id=?",
                        (actual_structured_count, run_id),
                    )
            conn.commit()
            return result
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def update_run_stage_transition_artifacts(
    run_id: str, stage_transition_artifacts_json: str, *_args: Any, **_kwargs: Any
) -> PersistenceResult:
    return _update_run_compatibility_field(
        run_id, "stage_transition_artifacts_json", stage_transition_artifacts_json
    )


def update_run_effective_settings(
    run_id: str, effective_settings_json: str, *_args: Any, **_kwargs: Any
) -> PersistenceResult:
    return _update_run_compatibility_field(run_id, "effective_settings_json", effective_settings_json)


def update_run_synonym_proposals(
    run_id: str, synonym_proposals_json: str, *_args: Any, **_kwargs: Any
) -> PersistenceResult:
    return _update_run_compatibility_field(run_id, "synonym_proposals_json", synonym_proposals_json)


def update_run_cv_generation_debug(
    run_id: str,
    cv_generation_debug_json: str,
    *_args: Any,
    expected_row_revision: int | None = None,
    **_kwargs: Any,
) -> PersistenceResult:
    if expected_row_revision is None:
        return _update_run_compatibility_field(run_id, "cv_generation_debug_json", cv_generation_debug_json)
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        result = _apply_run_compatibility_field_in_conn(
            conn,
            run_id,
            "cv_generation_debug_json",
            cv_generation_debug_json,
            expected_row_revision=expected_row_revision,
        )
        if result["persistence_status"] != "persisted":
            conn.rollback()
            return result
        conn.commit()
    return result


def get_pipeline_runs_schema_status(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    path = Path(_local_sqlite_path())
    if not path.exists():
        return {"backend": "sqlite", "schema_version": 0, "compatible": True}
    with _sqlite_connection(path) as conn:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    return {
        "backend": "sqlite",
        "schema_version": version,
        "expected_schema_version": CONTROL_PLANE_SCHEMA_VERSION,
        "compatible": version == CONTROL_PLANE_SCHEMA_VERSION,
        "warning": "sqlite_mode_no_remote_schema_check",
    }


def list_filter_results_for_run(
    run_id: str, *_args: Any, **_kwargs: Any
) -> list[dict[str, Any]]:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT j.run_job_id, j.source_url AS job_url, r.status, r.reason_code,
                      r.outcome_code, r.evidence_json, r.finished_at
               FROM run_jobs j
               JOIN run_job_stage_results r ON r.run_job_id = j.run_job_id
               WHERE j.run_id = ? AND r.stage_id = 'screening'
               ORDER BY j.title COLLATE NOCASE, j.run_job_id""",
            (run_id,),
        ).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows:
        evidence = json.loads(row["evidence_json"] or "{}")
        results.append(
            {
                "run_job_id": row["run_job_id"],
                "job_url": row["job_url"],
                "source_job_url": evidence.get("source_job_url") or row["job_url"],
                "raw_job_fingerprint": evidence.get("raw_job_fingerprint"),
                "passed": row["status"] == "passed",
                "reasons": evidence.get("reasons", []),
                "marks": evidence.get("marks", []),
                "fit_factor_results": evidence.get("fit_factor_results", {}),
                "eligibility_policy_fingerprint": evidence.get("eligibility_policy_fingerprint"),
                "eligibility_decision": evidence.get("eligibility_decision"),
                "eligibility_reason_codes": evidence.get("eligibility_reason_codes", []),
                "filtered_at": row["finished_at"],
            }
        )
    return results


def replace_filter_results(run_id: str, rows: list[dict[str, Any]]) -> None:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        jobs = conn.execute(
            "SELECT run_job_id, source_url, source_snapshot_json FROM run_jobs WHERE run_id=?",
            (run_id,),
        ).fetchall()
        job_by_identity: dict[str, str] = {}
        legacy_job_ids_by_url: dict[str, list[str]] = {}
        for job in jobs:
            try:
                source_snapshot = json.loads(str(job["source_snapshot_json"] or "{}"))
            except (TypeError, json.JSONDecodeError):
                source_snapshot = {}
            identity = {
                "run_job_id": job["run_job_id"],
                "job_url": job["source_url"],
                "raw_job_fingerprint": source_snapshot.get("raw_job_fingerprint")
                if isinstance(source_snapshot, dict)
                else None,
            }
            for key in job_identity_index_keys(identity):
                job_by_identity.setdefault(key, str(job["run_job_id"]))
            for key in job_identity_keys(identity):
                if key.startswith("url:"):
                    legacy_job_ids_by_url.setdefault(key, []).append(str(job["run_job_id"]))
        affected_job_ids = {
            str(row[0])
            for row in conn.execute(
                """SELECT run_job_id FROM run_job_stage_results
                   WHERE stage_id='screening' AND run_job_id IN
                     (SELECT run_job_id FROM run_jobs WHERE run_id=?)""",
                (run_id,),
            ).fetchall()
        }
        conn.execute(
            "DELETE FROM run_job_stage_results WHERE stage_id='screening' AND run_job_id IN (SELECT run_job_id FROM run_jobs WHERE run_id=?)",
            (run_id,),
        )
        for row in rows:
            row_identity_keys = job_identity_index_keys(row)
            run_job_id = next(
                (
                    job_by_identity[key]
                    for key in row_identity_keys
                    if key in job_by_identity
                ),
                None,
            )
            if run_job_id is None and not str(row.get("run_job_id") or "").strip():
                matching_job_ids = sorted(
                    {
                        job_id
                        for key in job_identity_keys(row)
                        if key.startswith("url:")
                        for job_id in legacy_job_ids_by_url.get(key, [])
                    }
                )
                if len(matching_job_ids) == 1:
                    run_job_id = matching_job_ids[0]
            if run_job_id is None:
                raise ValueError("job_not_found")
            affected_job_ids.add(run_job_id)
            evidence = {
                "source_job_url": row.get("source_job_url") or row.get("job_url"),
                "raw_job_fingerprint": row.get("raw_job_fingerprint"),
                "reasons": row.get("reasons") or [],
                "marks": row.get("marks") or [],
                "fit_factor_results": row.get("fit_factor_results") or {},
                "eligibility_policy_fingerprint": row.get("eligibility_policy_fingerprint"),
                "eligibility_decision": row.get("eligibility_decision"),
                "eligibility_reason_codes": row.get("eligibility_reason_codes") or [],
            }
            conn.execute(
                """INSERT INTO run_job_stage_results (
                    run_job_id, stage_id, status, reason_code, evidence_json, finished_at
                ) VALUES (?, 'screening', ?, ?, ?, ?)""",
                (
                    run_job_id,
                    "passed" if row.get("passed") else "rejected",
                    (row.get("reasons") or [None])[0],
                    json.dumps(evidence, sort_keys=True),
                    str(row.get("filtered_at") or datetime.datetime.now(datetime.timezone.utc).isoformat()),
                ),
            )
        _refresh_run_job_result_aggregates_in_conn(
            conn, run_id, run_job_ids=affected_job_ids
        )
        conn.commit()


def _json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    try:
        decoded = json.loads(str(value or "{}"))
    except (TypeError, ValueError):
        return {}
    return dict(decoded) if isinstance(decoded, dict) else {}


def _run_capabilities(run: PipelineRun) -> dict[str, bool]:
    return {
        "inspect": True,
        "cancel": can_cancel_run(run),
        "archive": can_archive_run(run),
        "unarchive": can_unarchive_run(run),
        "delete": can_unarchive_run(run),
        "export": int(run.total_jobs or 0) > 0,
    }


def _usable_cv_job_ids(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    metadata_only: bool = False,
) -> set[str]:
    artifact_clause = (
        "AND v.content_length > 0 AND v.content_checksum IS NOT NULL"
        if metadata_only
        else "AND v.content_blob IS NOT NULL AND v.content_length = length(v.content_blob) "
             "AND v.content_checksum IS NOT NULL"
    )
    return {
        str(row[0])
        for row in conn.execute(
            f"""SELECT DISTINCT v.run_job_id
               FROM cv_versions v
               JOIN run_jobs j ON j.run_job_id = v.run_job_id
               WHERE j.run_id = ?
                 AND v.generation_status IN ('generated', 'review_required', 'not_validated', 'pdf_failed')
                 {artifact_clause}""",
            (run_id,),
        ).fetchall()
        if row[0]
    }


def _job_result_bucket(
    status: str,
    *,
    run_job_id: str,
    evidence: dict[str, Any],
    usable_cv_job_ids: set[str],
) -> ResultBucket | None:
    return result_bucket_for_job_stage(
        JobStageStatus(status),
        has_usable_output=run_job_id in usable_cv_job_ids,
        skip_is_terminal_rejection=bool(evidence.get("skip_is_terminal_rejection")),
    )


def _recomputed_terminal_counts(
    conn: sqlite3.Connection,
    run_id: str,
    usable_cv_job_ids: set[str] | None = None,
) -> dict[str, int]:
    if usable_cv_job_ids is None:
        row = conn.execute(
            """SELECT
                   SUM(CASE
                       WHEN r.status IN ('passed', 'generated') THEN 1
                       WHEN r.status = 'review_required' AND EXISTS (
                           SELECT 1 FROM cv_versions v
                           WHERE v.run_job_id = j.run_job_id
                             AND v.generation_status IN ('generated','review_required','not_validated','pdf_failed')
                             AND v.content_length > 0 AND v.content_checksum IS NOT NULL
                       ) THEN 1
                       ELSE 0
                   END) AS passed_count,
                   SUM(CASE
                       WHEN r.status IN ('rejected', 'blocked', 'failed') THEN 1
                       WHEN r.status = 'skipped' AND r.skip_is_terminal_rejection = 1 THEN 1
                       WHEN r.status = 'review_required' AND NOT EXISTS (
                           SELECT 1 FROM cv_versions v
                           WHERE v.run_job_id = j.run_job_id
                             AND v.generation_status IN ('generated','review_required','not_validated','pdf_failed')
                             AND v.content_length > 0 AND v.content_checksum IS NOT NULL
                       ) THEN 1
                       ELSE 0
                   END) AS rejected_count,
                   SUM(CASE
                       WHEN r.status = 'skipped' AND r.skip_is_terminal_rejection = 0 THEN 1
                       ELSE 0
                   END) AS skipped_count
               FROM run_jobs j
               JOIN run_job_stage_results r
                 ON r.run_job_id = j.run_job_id AND j.current_stage_id = r.stage_id
               WHERE j.run_id = ?""",
            (run_id,),
        ).fetchone()
        return {
            "passed": int(row[0] or 0) if row is not None else 0,
            "rejected": int(row[1] or 0) if row is not None else 0,
            "skipped": int(row[2] or 0) if row is not None else 0,
        }
    counts = {"passed": 0, "rejected": 0, "skipped": 0}
    rows = conn.execute(
        """SELECT r.run_job_id, r.status, r.skip_is_terminal_rejection
           FROM run_jobs j
           JOIN run_job_stage_results r
             ON r.run_job_id=j.run_job_id AND j.current_stage_id=r.stage_id
           WHERE j.run_id=?""",
        (run_id,),
    ).fetchall()
    for row in rows:
        status = str(row["status"])
        bucket = result_bucket_for_job_stage(
            JobStageStatus(status),
            has_usable_output=str(row["run_job_id"]) in usable_cv_job_ids,
            skip_is_terminal_rejection=bool(row["skip_is_terminal_rejection"]),
        )
        if bucket is not None:
            counts[bucket.value] += 1
        elif status == JobStageStatus.SKIPPED.value:
            counts["skipped"] += 1
    return counts


def _terminal_counts_for_run(
    conn: sqlite3.Connection,
    run_id: str,
    usable_cv_job_ids: set[str] | None,
    *,
    stored_total: int,
    stored_passed: int,
    stored_rejected: int,
) -> dict[str, int]:
    agg = conn.execute(
        """SELECT COUNT(*) AS job_count,
                  COUNT(r.run_job_id) AS evidence_count
           FROM run_jobs j
           LEFT JOIN run_job_stage_results r
             ON r.run_job_id=j.run_job_id AND j.current_stage_id=r.stage_id
           WHERE j.run_id=?""",
        (run_id,),
    ).fetchone()
    job_count = int(agg[0] or 0) if agg is not None else 0
    evidence_count = int(agg[1] or 0) if agg is not None else 0
    backend_status = conn.execute(
        "SELECT backend_status FROM pipeline_runs WHERE run_id=?", (run_id,)
    ).fetchone()
    if (
        job_count > 0
        and evidence_count < job_count
        and backend_status is not None
        and backend_status[0] in {
            RunStatus.QUEUED.value,
            RunStatus.RUNNING.value,
            RunStatus.CANCELLING.value,
        }
    ):
        # Summary counters may be initialized as total-minus-passed before the
        # pipeline has produced per-job evidence. Do not expose that placeholder
        # as a final rejection count while the owner is still processing jobs.
        return _recomputed_terminal_counts(conn, run_id, usable_cv_job_ids)
    if job_count > 0 and (
        evidence_count == job_count
        or (backend_status is not None and backend_status[0] == RunStatus.AWAITING_CONTINUE.value)
    ):
        counts = _recomputed_terminal_counts(conn, run_id, usable_cv_job_ids)
        counts["skipped"] = max(0, job_count - counts["passed"] - counts["rejected"])
        return counts
    total = max(0, int(stored_total or 0))
    passed = max(0, int(stored_passed or 0))
    rejected = max(0, int(stored_rejected or 0))
    return {
        "passed": passed,
        "rejected": rejected,
        "skipped": max(0, total - passed - rejected),
    }


def _materialize_terminal_job_results(
    conn: sqlite3.Connection,
    run_id: str,
    finished_at: datetime.datetime,
    *,
    job_status: JobStageStatus,
    outcome_code: str,
) -> list[str]:
    stage_order = {stage.stage_id: stage.ordinal for stage in PROTOTYPE_STAGES}
    jobs = conn.execute(
        "SELECT run_job_id, current_stage_id FROM run_jobs WHERE run_id=?",
        (run_id,),
    ).fetchall()
    result_rows = conn.execute(
        """SELECT r.run_job_id, r.stage_id, r.status
           FROM run_job_stage_results r
           JOIN run_jobs j ON j.run_job_id = r.run_job_id
           WHERE j.run_id = ?""",
        (run_id,),
    ).fetchall()
    results_by_job: dict[str, dict[str, str]] = {}
    for row in result_rows:
        results_by_job.setdefault(str(row["run_job_id"]), {})[str(row["stage_id"])] = str(row["status"])

    finished_iso = finished_at.isoformat()
    evidence_json = json.dumps({outcome_code: True}, sort_keys=True)
    stage_id_updates: list[tuple[str, str]] = []
    inserts: list[tuple[str, str, str, str, str, str, str]] = []
    updates: list[tuple[str, str, str, str, str, str, str]] = []
    changed_job_ids: set[str] = set()

    for job in jobs:
        run_job_id = str(job["run_job_id"])
        stage_id = str(job["current_stage_id"] or "").strip()
        existing = results_by_job.get(run_job_id, {})
        if not stage_id:
            stage_id = max(existing, key=lambda value: stage_order.get(value, 0), default=PROTOTYPE_STAGES[0].stage_id)
            stage_id_updates.append((stage_id, run_job_id))
            changed_job_ids.add(run_job_id)
        current_status = existing.get(stage_id)
        if current_status is None:
            inserts.append((
                run_job_id, stage_id, job_status.value, outcome_code, outcome_code,
                evidence_json, finished_iso,
            ))
            changed_job_ids.add(run_job_id)
        elif current_status in {JobStageStatus.PENDING.value, "running"}:
            updates.append((
                job_status.value, outcome_code, outcome_code, evidence_json,
                finished_iso, run_job_id, stage_id,
            ))
            changed_job_ids.add(run_job_id)

    if stage_id_updates:
        conn.executemany(
            "UPDATE run_jobs SET current_stage_id=?, row_revision=row_revision+1 WHERE run_job_id=?",
            stage_id_updates,
        )
    if inserts:
        conn.executemany(
            """INSERT INTO run_job_stage_results
               (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json, finished_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            inserts,
        )
    if updates:
        conn.executemany(
            """UPDATE run_job_stage_results
               SET status=?, outcome_code=?, reason_code=?,
                   evidence_json=?, finished_at=COALESCE(finished_at, ?), row_revision=row_revision+1
               WHERE run_job_id=? AND stage_id=?""",
            updates,
        )
    return sorted(changed_job_ids)


def _materialize_cancelled_job_results(
    conn: sqlite3.Connection,
    run_id: str,
    finished_at: datetime.datetime,
) -> list[str]:
    return _materialize_terminal_job_results(
        conn,
        run_id,
        finished_at,
        job_status=JobStageStatus.SKIPPED,
        outcome_code="run_cancelled",
    )


def _project_run_stages(conn: sqlite3.Connection, run_id: str) -> tuple[list[dict[str, Any]], bool]:
    """Project normalized stage rows without reading run compatibility artifacts."""
    stage_rows = conn.execute(
        "SELECT * FROM run_stage_executions WHERE run_id=? ORDER BY ordinal", (run_id,)
    ).fetchall()
    stage_agg_rows = conn.execute(
        """SELECT
               r.stage_id,
               SUM(
                   CASE
                       WHEN r.status IN ('passed', 'generated') THEN 1
                       WHEN r.status = 'review_required' AND EXISTS (
                           SELECT 1 FROM cv_versions v
                           WHERE v.run_job_id = r.run_job_id
                             AND v.generation_status IN ('generated','review_required','not_validated','pdf_failed')
                             AND v.content_length > 0 AND v.content_checksum IS NOT NULL
                       ) THEN 1
                       ELSE 0
                   END
               ) AS passed_count,
               SUM(
                   CASE
                       WHEN r.status IN ('rejected', 'blocked', 'failed') THEN 1
                       WHEN r.status = 'skipped' AND r.skip_is_terminal_rejection = 1 THEN 1
                       WHEN r.status = 'review_required' AND NOT EXISTS (
                           SELECT 1 FROM cv_versions v
                           WHERE v.run_job_id = r.run_job_id
                             AND v.generation_status IN ('generated','review_required','not_validated','pdf_failed')
                             AND v.content_length > 0 AND v.content_checksum IS NOT NULL
                       ) THEN 1
                       ELSE 0
                   END
               ) AS rejected_count,
               COUNT(*) AS result_count
           FROM run_job_stage_results r
           JOIN run_jobs j ON j.run_job_id = r.run_job_id
           WHERE j.run_id = ?
           GROUP BY r.stage_id""",
        (run_id,),
    ).fetchall()
    has_stage_results = bool(stage_agg_rows)
    agg_by_stage = {
        str(agg["stage_id"]): {
            "passed": int(agg["passed_count"] or 0),
            "rejected": int(agg["rejected_count"] or 0),
            "result_count": int(agg["result_count"] or 0),
        }
        for agg in stage_agg_rows
    }
    projected_stages: list[dict[str, Any]] = []
    stage_spec_by_id = {stage.stage_id: stage for stage in PROTOTYPE_STAGES}
    for stage_row in stage_rows:
        stage_id = str(stage_row["stage_id"])
        stage_agg = agg_by_stage.get(stage_id, {"passed": 0, "rejected": 0, "result_count": 0})
        passed = stage_agg["passed"]
        rejected = stage_agg["rejected"]
        stage = dict(stage_row)
        spec = stage_spec_by_id.get(stage_id)
        stage.update(
            {
                "label": spec.label if spec is not None else HISTORICAL_STAGE_LABELS[stage_id],
                "warnings": _json_dict(stage.pop("warning_json", None)),
                "results_available": stage_agg["result_count"] > 0,
                "recomputed_counts": {"passed": passed, "rejected": rejected},
            }
        )
        projected_stages.append(stage)

    return projected_stages, has_stage_results


def get_run_stages(run_id: str) -> list[dict[str, Any]] | None:
    path = Path(_local_sqlite_path())
    if not path.exists():
        return None
    with _sqlite_connection(path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        _require_control_plane_schema(conn)
        if conn.execute("SELECT 1 FROM pipeline_runs WHERE run_id=?", (run_id,)).fetchone() is None:
            return None
        stages, _ = _project_run_stages(conn, run_id)
        return stages


# SQLite trim defaults to ASCII space, whereas the existing artifact predicate
# uses Python str.strip(). Keep identical whitespace semantics on legacy rows.
_RUN_DETAIL_WHITESPACE = "".join(chr(cp) for cp in range(0x3100) if chr(cp).isspace())


def get_run_detail(run_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
    path = Path(_local_sqlite_path())
    if not path.exists():
        return None
    with _sqlite_connection(path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        _require_control_plane_schema(conn)
        run_row = conn.execute(
            f"""SELECT {_RUN_SUMMARY_COLUMNS},
                       json_extract(compatibility_json, '$.jobs_path') AS jobs_path,
                       json_extract(compatibility_json, '$.jobs_input_source') AS jobs_input_source,
                       CASE
                           WHEN length(trim(COALESCE(NULLIF(settings_used_json, ''),
                               json_extract(compatibility_json, '$.settings_used_json')), :ws)) > 0 THEN 1
                           WHEN length(trim(json_extract(compatibility_json, '$.results_export_json'), :ws)) > 0 THEN 1
                           WHEN length(trim(json_extract(compatibility_json, '$.effective_settings_json'), :ws)) > 0 THEN 1
                           WHEN length(trim(json_extract(compatibility_json, '$.cv_generation_debug_json'), :ws)) > 0 THEN 1
                           WHEN length(trim(COALESCE(NULLIF(json_extract(compatibility_json, '$.stage_transition_artifacts_json'), ''),
                               json_extract(compatibility_json, '$.stage_artifacts_json')), :ws)) > 0 THEN 1
                           ELSE 0
                       END AS has_debug_evidence
                FROM pipeline_runs WHERE run_id=:run_id AND json_type(compatibility_json)='object'""",
            {"run_id": run_id, "ws": _RUN_DETAIL_WHITESPACE},
        ).fetchone()
        if run_row is None:
            return None
        input_row = conn.execute(
            """SELECT original_filename, media_type, byte_length, sha256, record_count,
                      jobs_manifest_json, candidate_profile_id, candidate_profile_revision_id,
                      candidate_profile_revision, candidate_profile_schema_version,
                      candidate_profile_checksum, candidate_profile_name, settings_revision,
                      synonym_policy_bundle_revision_id, synonym_policy_bundle_checksum,
                      run_input_contract_version, created_at
               FROM run_inputs WHERE run_id=?""",
            (run_id,),
        ).fetchone()
        projected_stages, has_stage_results = _project_run_stages(conn, run_id)
        terminal_counts = _terminal_counts_for_run(
            conn,
            run_id,
            None,
            stored_total=run_row["total_jobs"],
            stored_passed=run_row["passed_jobs"],
            stored_rejected=run_row["rejected_jobs"],
        )
        warning_counts = (
            _recomputed_terminal_counts(conn, run_id, None)
            if has_stage_results
            else terminal_counts
        )

    run = _normalized_run_summary_from_row(run_row)
    run.jobs_path = str(run_row["jobs_path"] or "")
    run.jobs_input_source = run_row["jobs_input_source"]
    active_run = run.status in {
        RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.CANCELLING, RunStatus.AWAITING_CONTINUE
    }
    default_results_stage = next(
        (
            str(stage["stage_id"])
            for stage in reversed(projected_stages)
            if stage["results_available"]
        ),
        next(
            (stage["stage_id"] for stage in projected_stages if stage["status"] == "running"),
            PROTOTYPE_STAGES[0 if active_run else -1].stage_id,
        ),
    )

    terminal_stage_statuses = {
        "succeeded", "warning", "partial", "failed", "cancelled", "skipped"
    }
    recomputed_progress_completed = sum(
        str(stage_row["status"]) in terminal_stage_statuses
        and not (active_run and str(stage_row["status"]) == "skipped")
        for stage_row in projected_stages
    )
    integrity_warnings: list[dict[str, Any]] = []
    stored_counts = {
        "passed": int(run_row["passed_jobs"]),
        "rejected": int(run_row["rejected_jobs"]),
        "skipped": int(run_row["total_jobs"]) - int(run_row["passed_jobs"]) - int(run_row["rejected_jobs"]),
    }
    if run.status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED} and stored_counts != warning_counts:
        integrity_warnings.append(
            {
                "code": "run_count_mismatch",
                "stored": stored_counts,
                "recomputed": warning_counts,
            }
        )
    input_payload = dict(input_row) if input_row is not None else None
    if input_payload is not None:
        input_payload["jobs_path"] = str(run.jobs_path or "") or None
        input_payload["jobs_input_source"] = run.jobs_input_source
        input_payload["jobs_sha256"] = input_payload.get("sha256")
        profile_identity = {
            "profile_id": input_payload.get("candidate_profile_id"),
            "revision_id": input_payload.get("candidate_profile_revision_id"),
            "revision": input_payload.get("candidate_profile_revision"),
            "schema_version": input_payload.get("candidate_profile_schema_version"),
            "checksum": input_payload.get("candidate_profile_checksum"),
            "name": input_payload.get("candidate_profile_name"),
        }
        if any(value is not None and value != "" for value in profile_identity.values()):
            input_payload["candidate_profile"] = profile_identity
    return {
        "run_id": run.run_id,
        "job_result_revision": int(run_row["job_result_revision"] or 0),
        "run_name": str(run_row["run_name"]),
        "backend_status": run.status.value,
        "display_status": run_display_status(run.status),
        "status_detail": run_row["status_detail"],
        "created_at": run.created_at.isoformat(),
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "archived_at": run.archived_at.isoformat() if run.archived_at else None,
        "counts": {
            "total": int(run_row["total_jobs"]),
            "passed": terminal_counts["passed"],
            "rejected": terminal_counts["rejected"],
            "skipped": terminal_counts["skipped"],
            "cvs_generated": int(run_row["cvs_generated"]),
        },
        "progress": {
            "completed": recomputed_progress_completed if projected_stages else int(run_row["progress_completed"]),
            "total": len(projected_stages) if projected_stages else int(run_row["progress_total"]),
        },
        "warnings": _json_dict(run_row["warning_json"]),
        "errors": {
            "code": run_row["error_code"],
            "message": run_row["error_message"],
        },
        "partial_completion": bool(run_row["partial_completion"]),
        "input": input_payload,
        "stages": projected_stages,
        "default_results_stage": default_results_stage,
        "capabilities": _run_capabilities(run),
        "integrity_warnings": integrity_warnings,
        "debug_bundle": _debug_bundle_projection(run, has_evidence=bool(run_row["has_debug_evidence"])),
        "links": {},
    }


def _normalise_job_skill_values(value: Any) -> list[str]:
    values = value if isinstance(value, list) else [value]
    normalized: list[str] = []
    for skill in values:
        if isinstance(skill, dict):
            skill = skill.get("canonical") or skill.get("name") or skill.get("skill") or skill.get("title")
        if isinstance(skill, str):
            normalized.extend(part.strip() for part in skill.replace(";", ",").split(",") if part.strip())
        elif skill is not None and str(skill).strip():
            normalized.append(str(skill).strip())
    return normalized


def _project_run_job_skills(
    raw_skills: Any, source_snapshot: Any, canonical: Mapping[str, Any]
) -> dict[str, Any]:
    """Required skills stay separate from optional technology evidence."""
    required = _normalise_job_skill_values(canonical.get("required_skills_canonical"))
    if not required:
        required = _normalise_job_skill_values(canonical.get("required_skills"))
    canonical_owns_required = any(canonical.get(field) is not None for field in ("required_skills_canonical", "required_skills"))
    snapshot = source_snapshot if isinstance(source_snapshot, dict) else {}
    source_classification = snapshot.get("skills_display_source", "")
    legacy_display_source = snapshot.get("required_skills_display_source", "")
    owns_required = False
    if not required and not canonical_owns_required and source_classification in ("", "required_skills"):
        explicit_fields = ["required_skills", "required_skills_canonical", "must_have_skills"]
        if legacy_display_source in ("required_skills", "required_skill_entities"):
            explicit_fields.append("required_skills_display")
        for field in explicit_fields:
            required = _normalise_job_skill_values(snapshot.get(field))
            if required:
                break
        owns_required = any(snapshot.get(field) is not None for field in explicit_fields)
        if not required and not owns_required and source_classification == "required_skills":
            required = (_normalise_job_skill_values(snapshot.get("skills_display"))
                        or _normalise_job_skill_values(snapshot.get("skills"))
                        or _normalise_job_skill_values(raw_skills))
    if required:
        return {"skills": required, "skills_display": required, "skills_display_source": "required_skills"}
    technology = _normalise_job_skill_values(canonical.get("tech_stack"))
    if technology:
        return {"skills": [], "skills_display": technology, "skills_display_source": "tech_stack"}
    preferred = _normalise_job_skill_values(canonical.get("preferred_skills_canonical")) or _normalise_job_skill_values(canonical.get("preferred_skills"))
    if preferred:
        return {"skills": [], "skills_display": preferred, "skills_display_source": "preferred_skills"}
    # Labelled optional fields in a legacy source snapshot remain optional.
    if source_classification in ("tech_stack", "preferred_skills", "unclassified"):
        optional = _normalise_job_skill_values(snapshot.get("skills_display"))
        if optional:
            return {"skills": [], "skills_display": optional, "skills_display_source": source_classification}
    if legacy_display_source in ("tech_stack", "preferred_skills", "keywords"):
        optional = _normalise_job_skill_values(snapshot.get("required_skills_display"))
        if optional:
            return {"skills": [], "skills_display": optional, "skills_display_source": "unclassified" if legacy_display_source == "keywords" else legacy_display_source}
    # skills_json was historically populated from several generic and explicit
    # fields. Without source classification it cannot attest mandatory status.
    if not canonical_owns_required and not owns_required and source_classification == "" and legacy_display_source == "":
        unclassified = (_normalise_job_skill_values(snapshot.get("skills_display"))
                        or _normalise_job_skill_values(snapshot.get("required_skills_display"))
                        or _normalise_job_skill_values(snapshot.get("skills"))
                        or _normalise_job_skill_values(raw_skills))
        if unclassified:
            return {"skills": [], "skills_display": unclassified, "skills_display_source": "unclassified"}
    return {"skills": [], "skills_display": [], "skills_display_source": None}


def _project_run_job_company(canonical: Mapping[str, Any], source_snapshot: Any) -> Any:
    return canonical.get("company_name") or (
        source_snapshot.get("company_name") or source_snapshot.get("companyName") or source_snapshot.get("company")
        if isinstance(source_snapshot, dict) else None
    )


# Version two adds labelled enrichment evidence and company_name to search.
# Retain the fast unfiltered selector for already-projected historical runs.
_RUN_JOB_SEARCH_PROJECTION_VERSION = 2


_RUN_JOB_NON_EXPORT_FIELDS = frozenset({
    "source_snapshot_json",
    "skills_json",
    "search_text_normalized",
    "title_sort_key",
    "query_projection_version",
})


def _extract_skip_is_terminal_rejection(evidence_value: Any) -> int:
    if isinstance(evidence_value, Mapping):
        return 1 if bool(evidence_value.get("skip_is_terminal_rejection")) else 0
    return 1 if bool(_json_dict(evidence_value).get("skip_is_terminal_rejection")) else 0


def _build_run_job_search_text(
    *,
    title: Any,
    company: Any,
    location: Any,
    work_mode: Any,
    language: Any,
    seniority: Any,
    role_family: Any,
    domain: Any,
    skills: list[str],
) -> str:
    return " ".join(
        str(value or "")
        for value in (
            title,
            company,
            location,
            work_mode,
            language,
            seniority,
            role_family,
            domain,
            " ".join(str(item) for item in skills),
        )
    ).casefold()


def _compute_run_job_projection_fields(
    *,
    job_fields: Mapping[str, Any],
    raw_skills: Any,
    source_snapshot: Any,
    canonical: Mapping[str, Any],
    export_row: Mapping[str, Any],
) -> dict[str, Any]:
    skill_fields = _project_run_job_skills(raw_skills, source_snapshot, canonical)
    effective = dict(job_fields)
    actual_location = canonical.get("actual_location")
    canonical_location = canonical.get("location")
    if not canonical_location and isinstance(actual_location, dict):
        canonical_location = actual_location.get("raw_text") or ", ".join(
            str(actual_location.get(field_name)).strip()
            for field_name in ("city", "region", "country")
            if str(actual_location.get(field_name) or "").strip()
        ) or None
    for field_name, value in {
        "company": _project_run_job_company(canonical, source_snapshot),
        "location": canonical_location,
        "work_mode": canonical.get("location_type"),
        "language": _language_display(canonical.get("language_requirements")),
        "seniority": canonical.get("seniority"),
        "role_family": canonical.get("job_family"),
        "domain": canonical.get("domain"),
    }.items():
        if not effective.get(field_name) and value not in (None, "", [], {}):
            effective[field_name] = value
    score_state = _score_state_for_job(source_snapshot, canonical, export_row)
    return {
        "ai_score": score_state["ai_score"],
        "score_status": score_state["score_status"],
        "search_text_normalized": _build_run_job_search_text(
            title=effective.get("title"),
            company=effective.get("company"),
            location=effective.get("location"),
            work_mode=effective.get("work_mode"),
            language=effective.get("language"),
            seniority=effective.get("seniority"),
            role_family=effective.get("role_family"),
            domain=effective.get("domain"),
            skills=skill_fields["skills_display"],
        ),
        "title_sort_key": str(effective.get("title") or "").casefold(),
    }


def _decode_results_export_signature(payload: str | None) -> tuple[Any, str]:
    parsed = _decode_json_or_none(payload)
    results = parsed.get("results") if isinstance(parsed, dict) else None
    return parsed, json.dumps(results, ensure_ascii=False, sort_keys=True, default=str)


def _export_results_changed(
    previous_export_json: str | None, next_export_json: str
) -> tuple[bool, Any]:
    if previous_export_json == next_export_json:
        return False, None
    if previous_export_json is None:
        return True, None
    next_parsed, next_sig = _decode_results_export_signature(next_export_json)
    _, prev_sig = _decode_results_export_signature(previous_export_json)
    return prev_sig != next_sig, next_parsed


def _structured_stats_in_conn(conn: sqlite3.Connection, run_id: str) -> tuple[int, str, int]:
    try:
        row = conn.execute(
            """SELECT COUNT(*), COALESCE(MAX(enriched_at), ''), COALESCE(SUM(length(payload_json)), 0)
               FROM run_structured_jobs WHERE run_id=?""",
            (run_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return (0, "", 0)
    if row is None:
        return (0, "", 0)
    return (int(row[0] or 0), str(row[1] or ""), int(row[2] or 0))


def _compute_run_job_projection_updates(
    jobs: list[Any],
    structured_by_identity: dict[str, dict[str, Any]],
    export_by_identity: dict[str, dict[str, Any]],
) -> list[tuple[Any, ...]]:
    updates: list[tuple[Any, ...]] = []
    for row in jobs:
        run_job_id = str(row[0])
        source_url = row[1]
        skills_raw = json.loads(str(row[10] or "[]"))
        source_snapshot = json.loads(str(row[11]))
        job_identity = {
            "run_job_id": run_job_id,
            "job_url": str(source_url or "").strip(),
            "raw_job_fingerprint": source_snapshot.get("raw_job_fingerprint")
            if isinstance(source_snapshot, dict)
            else None,
        }
        canonical = _identity_payload_for_job(
            structured_by_identity,
            job_identity,
            allow_legacy_url_fallback=True,
        )
        export_row = _identity_payload_for_job(export_by_identity, job_identity)
        proj = _compute_run_job_projection_fields(
            job_fields={
                "title": row[2],
                "company": row[3],
                "location": row[4],
                "work_mode": row[5],
                "language": row[6],
                "seniority": row[7],
                "role_family": row[8],
                "domain": row[9],
            },
            raw_skills=skills_raw,
            source_snapshot=source_snapshot,
            canonical=canonical,
            export_row=export_row,
        )
        next_tuple = (
            proj["ai_score"],
            proj["score_status"],
            proj["search_text_normalized"],
            proj["title_sort_key"],
            _RUN_JOB_SEARCH_PROJECTION_VERSION,
        )
        current_tuple = (
            row[12],
            row[13],
            row[14],
            row[15],
            int(row[16] or 0),
        )
        if next_tuple != current_tuple:
            updates.append((*next_tuple[:4], run_job_id))
    return updates


def _prepare_export_projection_state(
    db_path: Path, run_id: str, results_export_json: str
) -> dict[str, Any] | None:
    """Prepare export change detection and run-job query projections before opening a write lock."""
    if not db_path.exists():
        return None
    with _sqlite_connection(db_path, read_only=True) as read_conn:
        read_conn.row_factory = sqlite3.Row
        _require_control_plane_schema(read_conn)
        run_row = read_conn.execute(
            """SELECT row_revision, results_export_dirty,
                      CASE WHEN json_valid(compatibility_json)
                           THEN json_extract(compatibility_json, '$.results_export_json') END
                           AS results_export_json
               FROM pipeline_runs WHERE run_id=?""",
            (run_id,),
        ).fetchone()
        if run_row is None:
            return None
        previous_export_json = (
            str(run_row["results_export_json"])
            if run_row["results_export_json"] is not None
            else None
        )
        prelock_dirty = bool(run_row["results_export_dirty"])
        prelock_row_revision = int(run_row["row_revision"])
        export_results_changed, next_parsed = _export_results_changed(
            previous_export_json, results_export_json
        )

        if not export_results_changed and not prelock_dirty:
            return {
                "prelock_row_revision": prelock_row_revision,
                "prelock_dirty": False,
                "previous_export_json": previous_export_json,
                "export_results_changed": False,
                "prepared_projection": None,
            }

        if next_parsed is None:
            next_parsed = _decode_json_or_none(results_export_json)
        jobs = read_conn.execute(
            """SELECT run_job_id, source_url, title, company, location, work_mode,
                      language, seniority, role_family, domain, skills_json, source_snapshot_json,
                      ai_score, score_status, search_text_normalized, title_sort_key,
                      query_projection_version
               FROM run_jobs WHERE run_id=?""",
            (run_id,),
        ).fetchall()
        try:
            structured_rows = read_conn.execute(
                "SELECT job_url, payload_json, enriched_at FROM run_structured_jobs WHERE run_id=?",
                (run_id,),
            ).fetchall()
        except sqlite3.OperationalError:
            structured_rows = []
        structured_count = len(structured_rows)
        max_enriched_at = max((str(r[2] or "") for r in structured_rows), default="")
        structured_payload_chars = sum(len(str(r[1] or "")) for r in structured_rows)
        structured_by_identity = (
            _index_structured_payload_rows(read_conn, run_id, structured_rows)
            if structured_count > 0
            else {}
        )
        export_by_identity = _identity_payload_index(
            next_parsed.get("results", []) if isinstance(next_parsed, dict) else []
        )
        changed_updates = _compute_run_job_projection_updates(
            jobs, structured_by_identity, export_by_identity
        )
        return {
            "prelock_row_revision": prelock_row_revision,
            "prelock_dirty": prelock_dirty,
            "previous_export_json": previous_export_json,
            "export_results_changed": export_results_changed,
            "prepared_projection": {
                "job_count": len(jobs),
                "structured_stats": (
                    structured_count,
                    max_enriched_at,
                    structured_payload_chars,
                ),
                "changed_updates": changed_updates,
            },
        }


def _refresh_run_job_query_projections_in_conn(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    update_run: bool = True,
    _prepared_projection: dict[str, Any] | None = None,
) -> int:
    if _prepared_projection is not None:
        job_count = int(
            conn.execute("SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (run_id,)).fetchone()[0]
        )
        struct_stats = _structured_stats_in_conn(conn, run_id)
        if (
            job_count == _prepared_projection["job_count"]
            and struct_stats == _prepared_projection["structured_stats"]
        ):
            updates = _prepared_projection["changed_updates"]
            if updates:
                conn.executemany(
                    """UPDATE run_jobs
                       SET ai_score=?, score_status=?, search_text_normalized=?, title_sort_key=?,
                           query_projection_version=2
                       WHERE run_job_id=?""",
                    updates,
                )
            if update_run:
                conn.execute(
                    "UPDATE pipeline_runs SET projected_structured_count=?, results_export_dirty=0 WHERE run_id=?",
                    (struct_stats[0], run_id),
                )
            return int(struct_stats[0])

    jobs = conn.execute(
        """SELECT run_job_id, source_url, title, company, location, work_mode,
                  language, seniority, role_family, domain, skills_json, source_snapshot_json,
                  ai_score, score_status, search_text_normalized, title_sort_key,
                  query_projection_version
           FROM run_jobs WHERE run_id=?""",
        (run_id,),
    ).fetchall()
    try:
        structured_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM run_structured_jobs WHERE run_id=?",
                (run_id,),
            ).fetchone()[0]
        )
    except sqlite3.OperationalError:
        structured_count = 0
    structured_by_identity = _run_structured_payloads(conn, run_id) if structured_count > 0 else {}
    run_row = conn.execute(
        "SELECT compatibility_json FROM pipeline_runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    compatibility = _decode_json_or_none(run_row[0]) if run_row is not None else None
    export_payload = _decode_json_or_none(
        compatibility.get("results_export_json") if isinstance(compatibility, dict) else None
    )
    export_by_identity = _identity_payload_index(
        export_payload.get("results", []) if isinstance(export_payload, dict) else []
    )
    updates = _compute_run_job_projection_updates(
        jobs, structured_by_identity, export_by_identity
    )
    if updates:
        conn.executemany(
            """UPDATE run_jobs
               SET ai_score=?, score_status=?, search_text_normalized=?, title_sort_key=?,
                   query_projection_version=2
               WHERE run_job_id=?""",
            updates,
        )
    if update_run:
        conn.execute(
            "UPDATE pipeline_runs SET projected_structured_count=?, results_export_dirty=0 WHERE run_id=?",
            (structured_count, run_id),
        )
    return structured_count


def _index_structured_payload_rows(
    conn: sqlite3.Connection,
    run_id: str,
    rows: list[Any],
) -> dict[str, dict[str, Any]]:
    payloads: dict[str, dict[str, Any]] = {}
    stable_payloads: dict[str, list[dict[str, Any]]] = {}
    legacy_url_payloads: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        try:
            payload = json.loads(str(row[1] or "{}"))
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            identity = {
                **payload,
                "job_url": payload.get("job_url") or row[0],
            }
            identity_keys = job_identity_keys(identity)
            if any(key.startswith(("run:", "fp:")) for key in identity_keys):
                for key in job_identity_index_keys(identity):
                    stable_payloads.setdefault(key, []).append(payload)
            else:
                for key in identity_keys:
                    if key.startswith("url:"):
                        legacy_url_payloads.setdefault(key, []).append(payload)
    for key, candidates in stable_payloads.items():
        if len(candidates) == 1:
            payloads[key] = candidates[0]
    if legacy_url_payloads:
        run_url_counts: dict[str, int] = {}
        try:
            run_job_rows = conn.execute(
                "SELECT source_url FROM run_jobs WHERE run_id=?",
                (run_id,),
            ).fetchall()
        except sqlite3.OperationalError:
            run_job_rows = []
        for run_job_row in run_job_rows:
            for key in job_identity_keys({"job_url": run_job_row[0]}):
                if key.startswith("url:"):
                    run_url_counts[key] = run_url_counts.get(key, 0) + 1
        for key, candidates in legacy_url_payloads.items():
            if len(candidates) == 1 and run_url_counts.get(key) == 1:
                payloads[key] = candidates[0]
    return payloads


def _run_structured_payloads(conn: sqlite3.Connection, run_id: str) -> dict[str, dict[str, Any]]:
    try:
        rows = conn.execute(
            "SELECT job_url, payload_json FROM run_structured_jobs WHERE run_id=?",
            (run_id,),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return _index_structured_payload_rows(conn, run_id, rows)


def _run_structured_payloads_for_jobs(
    conn: sqlite3.Connection,
    run_id: str,
    jobs: list[sqlite3.Row],
    source_snapshots_by_id: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    if not jobs:
        return {}
    try:
        key_rows = conn.execute(
            "SELECT job_url FROM run_structured_jobs WHERE run_id=?",
            (run_id,),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    if not key_rows:
        return {}
    page_run_keys: set[str] = set()
    page_fp_keys: set[str] = set()
    page_url_keys: set[str] = set()
    for job_row in jobs:
        job_id = str(job_row["run_job_id"] or "").strip()
        if job_id:
            page_run_keys.add(f"run:{job_id}")
        snapshot = source_snapshots_by_id.get(job_id)
        if isinstance(snapshot, dict):
            fp = str(snapshot.get("raw_job_fingerprint") or "").strip()
            if fp:
                page_fp_keys.add(f"fp:{fp}")
        for key in job_identity_keys({
            "job_url": job_row["source_url"],
            **(snapshot if isinstance(snapshot, dict) else {}),
        }):
            if key.startswith("url:"):
                page_url_keys.add(key)
    matched_storage_keys: list[str] = []
    for (raw_key,) in key_rows:
        storage_key = str(raw_key or "")
        if storage_key in page_run_keys or storage_key in page_fp_keys:
            matched_storage_keys.append(storage_key)
            continue
        if any(
            key in page_url_keys
            for key in job_identity_keys({"job_url": storage_key})
            if key.startswith("url:")
        ):
            matched_storage_keys.append(storage_key)
    if not matched_storage_keys:
        return {}
    placeholders = ",".join("?" for _ in matched_storage_keys)
    rows = conn.execute(
        f"SELECT job_url, payload_json FROM run_structured_jobs WHERE run_id=? AND job_url IN ({placeholders})",
        (run_id, *matched_storage_keys),
    ).fetchall()
    return _index_structured_payload_rows(conn, run_id, rows)


def _identity_payload_index(payloads: Any) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    stable_payloads: dict[str, list[dict[str, Any]]] = {}
    legacy_url_payloads: dict[str, list[dict[str, Any]]] = {}
    values = payloads if isinstance(payloads, list) else []
    for payload in values:
        if not isinstance(payload, dict):
            continue
        identity = {
            **payload,
            "job_url": payload.get("job_url")
            or payload.get("source_job_url")
            or payload.get("source_url"),
        }
        identity_keys = job_identity_keys(identity)
        if any(key.startswith(("run:", "fp:")) for key in identity_keys):
            for key in job_identity_index_keys(identity):
                stable_payloads.setdefault(key, []).append(payload)
        else:
            for key in identity_keys:
                if key.startswith("url:"):
                    legacy_url_payloads.setdefault(key, []).append(payload)
    for key, candidates in stable_payloads.items():
        if len(candidates) == 1:
            indexed[key] = candidates[0]
    for key, candidates in legacy_url_payloads.items():
        if len(candidates) == 1:
            indexed[key] = candidates[0]
    return indexed


def _run_job_identity(job_row: sqlite3.Row, source_snapshot: Any) -> dict[str, Any]:
    return {
        "run_job_id": str(job_row["run_job_id"] or "").strip(),
        "job_url": str(job_row["source_url"] or "").strip(),
        "raw_job_fingerprint": source_snapshot.get("raw_job_fingerprint")
        if isinstance(source_snapshot, dict)
        else None,
    }


def _identity_payload_for_job(
    payloads: dict[str, dict[str, Any]],
    job_identity: dict[str, Any],
    *,
    allow_legacy_url_fallback: bool = False,
) -> dict[str, Any]:
    run_job_id = str(job_identity.get("run_job_id") or "").strip()
    if run_job_id:
        run_payload = payloads.get(f"run:{run_job_id}")
        if run_payload:
            return run_payload
        for key in job_identity_index_keys(job_identity):
            if not key.startswith("fp:") or key not in payloads:
                continue
            payload = payloads[key]
            payload_run_job_id = str(payload.get("run_job_id") or "").strip()
            if not payload_run_job_id or payload_run_job_id == run_job_id:
                return payload
        if not allow_legacy_url_fallback:
            return {}
        for key in job_identity_keys(job_identity):
            if not key.startswith("url:") or key not in payloads:
                continue
            payload = payloads[key]
            if not any(
                identity_key.startswith(("run:", "fp:"))
                for identity_key in job_identity_keys(payload)
            ):
                return payload
        return {}
    for key in job_identity_index_keys(job_identity):
        if key in payloads:
            return payloads[key]
    if not allow_legacy_url_fallback and any(
        key.startswith(("run:", "fp:"))
        for key in job_identity_keys(job_identity)
    ):
        return {}
    for key in job_identity_keys(job_identity):
        if not key.startswith("url:") or key not in payloads:
            continue
        payload = payloads[key]
        if not any(
            identity_key.startswith(("run:", "fp:"))
            for identity_key in job_identity_keys(payload)
        ):
            return payload
    return {}


def _score_state_for_job(*payloads: Any) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        nested_scores = payload.get("scores")
        if isinstance(nested_scores, dict):
            merged.update(nested_scores)
        merged.update(payload)
    return normalize_score_state(merged)


def _ranking_score_state(job_results: Mapping[str, sqlite3.Row], *payloads: Any) -> dict[str, Any]:
    ranking = job_results.get("ranking")
    evidence = _json_dict(ranking["evidence_json"]) if ranking is not None else {}
    if "ai_score" in evidence or "score_status" in evidence:
        return normalize_score_state(evidence)
    return _score_state_for_job(*payloads)


def _positive_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 1 else None


def _read_job_projection_compatibility(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    """Project only the export ledger and scalar cutoff, not the full artifact/settings blobs."""
    row = conn.execute(
        """WITH payload AS MATERIALIZED (
               SELECT json_extract(compatibility_json, '$.results_export_json') AS results_export_json,
                      COALESCE(NULLIF(json_extract(compatibility_json, '$.stage_transition_artifacts_json'), ''),
                               json_extract(compatibility_json, '$.stage_artifacts_json')) AS stage_artifacts,
                      json_extract(compatibility_json, '$.effective_settings_json') AS effective_settings,
                      json_extract(compatibility_json, '$.settings_used_json') AS settings_used
               FROM pipeline_runs WHERE run_id=?
           )
           SELECT results_export_json,
                  CASE WHEN json_valid(stage_artifacts) THEN
                      COALESCE(json_extract(stage_artifacts, '$.artifacts.stages.ranking.output_counts.final_top_n'),
                               json_extract(stage_artifacts, '$.stages.ranking.output_counts.final_top_n'))
                  END AS stage_final_top_n,
                  CASE WHEN json_valid(effective_settings) THEN
                      COALESCE(json_extract(effective_settings, '$.pipeline.final_top_n'),
                               json_extract(effective_settings, '$."pipeline.final_top_n"'))
                  END AS effective_final_top_n,
                  CASE WHEN json_valid(settings_used) THEN
                      COALESCE(json_extract(settings_used, '$.pipeline.final_top_n'),
                               json_extract(settings_used, '$.effective_settings.pipeline.final_top_n'),
                               json_extract(settings_used, '$."pipeline.final_top_n"'))
                  END AS settings_final_top_n
           FROM payload""",
        (run_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _resolve_configured_final_top_n(run_compatibility: dict[str, Any] | None) -> int:
    if isinstance(run_compatibility, dict):
        for projected_key in ("stage_final_top_n", "effective_final_top_n", "settings_final_top_n"):
            top_n = _positive_int_or_none(run_compatibility.get(projected_key))
            if top_n is not None:
                return top_n
        stage_artifacts = _decode_json_or_none(run_compatibility.get("stage_transition_artifacts_json"))
        if isinstance(stage_artifacts, dict):
            artifacts_root = stage_artifacts.get("artifacts") if isinstance(stage_artifacts.get("artifacts"), dict) else stage_artifacts
            ranking_block = (artifacts_root.get("stages") or {}).get("ranking") if isinstance(artifacts_root.get("stages"), dict) else None
            if isinstance(ranking_block, dict):
                output_counts = ranking_block.get("output_counts") if isinstance(ranking_block.get("output_counts"), dict) else {}
                top_n = _positive_int_or_none(output_counts.get("final_top_n"))
                if top_n is not None:
                    return top_n
        for settings_key in ("effective_settings_json", "settings_used_json"):
            settings = _decode_json_or_none(run_compatibility.get(settings_key))
            if isinstance(settings, dict):
                pipeline_cfg = settings.get("pipeline")
                if isinstance(pipeline_cfg, dict):
                    top_n = _positive_int_or_none(pipeline_cfg.get("final_top_n"))
                    if top_n is not None:
                        return top_n
    return 15


def _has_usable_manual_cv_inputs(
    job_fields: Mapping[str, Any],
    source_snapshot: Mapping[str, Any] | Any,
    canonical: Mapping[str, Any],
    export_row: Mapping[str, Any] | Any,
) -> bool:
    snapshot = source_snapshot if isinstance(source_snapshot, Mapping) else {}
    export = export_row if isinstance(export_row, Mapping) else {}
    job_url = str(
        job_fields.get("source_url")
        or snapshot.get("job_url")
        or snapshot.get("jobUrl")
        or snapshot.get("url")
        or export.get("job_url")
        or ""
    ).strip()
    if not job_url:
        return False
    identity = str(
        canonical.get("canonical_job_identity")
        or canonical.get("raw_job_fingerprint")
        or snapshot.get("canonical_job_identity")
        or snapshot.get("raw_job_fingerprint")
        or export.get("raw_job_fingerprint")
        or ""
    ).strip()
    if not identity:
        return False
    has_description = any(
        str(source.get(key) or "").strip()
        for source in (canonical, snapshot)
        for key in ("description", "job_description", "description_cleaned", "raw_description")
    )
    if has_description:
        return True
    has_title = any(
        str(source.get(key) or "").strip()
        for source in (job_fields, canonical, snapshot)
        for key in ("title", "job_title")
    )
    has_requirements = any(
        source.get(key)
        for source in (canonical, snapshot)
        for key in ("required_skills", "responsibilities", "requirements")
    )
    return bool(has_title and has_requirements)


def _ranking_stage_projection(
    job_results: Mapping[str, sqlite3.Row], export_row: Mapping[str, Any] | Any,
    fallback_evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    ranking = job_results.get("ranking")
    evidence = _json_dict(ranking["evidence_json"]) if ranking is not None else {}
    export = export_row if isinstance(export_row, Mapping) else {}
    scores = export.get("scores") if isinstance(export.get("scores"), Mapping) else {}
    # The ranker's decision, not a later CV analysis, owns its label and score.
    label = (evidence.get("ranking_fit_label") or scores.get("fit_label") or scores.get("baseline_fit_label")
             or (fallback_evidence or {}).get("ranking_fit_label"))
    ranking_score = evidence.get("ranking_score")
    if ranking_score is None:
        ranking_score = scores.get("final_score", scores.get("baseline_fit"))
    result = {"ranking_fit_label": label, "ranking_score": ranking_score}
    for key in ("ranking_score_reasoning", "ranking_key_risks", "required_language_gap_fraction", "language_penalty", "objective_credential_marks"):
        if key in evidence:
            result[key] = evidence[key]
    return result


def _extract_run_job_ranking_and_manual_state(
    *,
    job_row: sqlite3.Row,
    job_fields: Mapping[str, Any],
    source_snapshot: Mapping[str, Any] | Any,
    canonical: Mapping[str, Any],
    export_row: Mapping[str, Any] | Any,
    score_state: Mapping[str, Any],
    cv_state: Mapping[str, Any],
    job_results: Mapping[str, sqlite3.Row],
    configured_final_top_n: int,
) -> dict[str, Any]:
    export = export_row if isinstance(export_row, Mapping) else {}
    export_scores = export.get("scores") if isinstance(export.get("scores"), Mapping) else {}
    ranking_result = job_results.get("ranking")
    ranking_evidence = _json_dict(ranking_result["evidence_json"]) if ranking_result is not None else {}
    baseline_rank = (
        _positive_int_or_none(ranking_evidence.get("baseline_rank"))
        or _positive_int_or_none(export_scores.get("baseline_rank"))
        or _positive_int_or_none(export.get("rank"))
        or _positive_int_or_none(canonical.get("baseline_rank"))
        or _positive_int_or_none(source_snapshot.get("baseline_rank") if isinstance(source_snapshot, Mapping) else None)
    )
    final_rank = (
        _positive_int_or_none(ranking_evidence.get("final_rank"))
        or _positive_int_or_none(export_scores.get("final_rank"))
        or _positive_int_or_none(export.get("rank"))
        or _positive_int_or_none(canonical.get("final_rank"))
        or _positive_int_or_none(source_snapshot.get("final_rank") if isinstance(source_snapshot, Mapping) else None)
        or (baseline_rank if score_state.get("score_status") == "valid" else None)
    )
    outside_final_top_n = bool(
        score_state.get("score_status") == "valid"
        and score_state.get("ai_score") is not None
        and final_rank is not None
        and final_rank > configured_final_top_n
    )
    manual_selection = None
    cv_gen_row = job_results.get("cv-generation")
    if cv_gen_row is not None:
        gen_evidence = _json_dict(cv_gen_row["evidence_json"])
        if isinstance(gen_evidence.get("manual_selection"), dict) and gen_evidence["manual_selection"].get("selected") is True:
            manual_selection = dict(gen_evidence["manual_selection"])
    if manual_selection is None and isinstance(cv_state.get("manual_selection"), dict):
        if cv_state["manual_selection"].get("selected") is True:
            manual_selection = dict(cv_state["manual_selection"])
    if manual_selection is not None and cv_state.get("current_cv_version_id") and not manual_selection.get("cv_version_id"):
        manual_selection["cv_version_id"] = cv_state.get("current_cv_version_id")
    latest_attempt_status = str(cv_state.get("latest_cv_attempt_status") or "").strip().lower()
    has_existing_cv = bool(job_row["current_cv_version_id"]) or latest_attempt_status in {"pending", "running"}
    can_manual_generate = (
        outside_final_top_n
        and not has_existing_cv
        and _has_usable_manual_cv_inputs(job_fields, source_snapshot, canonical, export)
    )
    return {
        "baseline_rank": baseline_rank,
        "final_rank": final_rank,
        "final_top_n": configured_final_top_n,
        "outside_final_top_n": outside_final_top_n,
        "manual_cv_selection": manual_selection,
        "can_manual_generate": can_manual_generate,
    }


def _language_display(value: Any) -> str | None:
    values = value if isinstance(value, list) else [value]
    languages: list[str] = []
    for requirement in values:
        if isinstance(requirement, dict):
            requirement = requirement.get("language")
        if isinstance(requirement, str) and requirement.strip() and requirement.strip() not in languages:
            languages.append(requirement.strip())
    return ", ".join(languages) or None


def _filtered_run_job_rows(
    run_id: str,
    *,
    stage: str | None,
    result_bucket: str | None,
    search: str,
    job_title_include: list[str] | None = None,
    job_title_exclude: list[str] | None = None,
    database_path: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    if stage not in {None, "all", *(item.stage_id for item in PROTOTYPE_STAGES), *HISTORICAL_STAGE_LABELS}:
        raise ValueError("stage must be all or a canonical stage id")
    if result_bucket not in {None, "all", "passed", "rejected", "skipped"}:
        raise ValueError("result_bucket must be all, passed, rejected, or skipped")
    with _sqlite_connection(database_path or Path(_local_sqlite_path()), read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        jobs = conn.execute(
            "SELECT * FROM run_jobs WHERE run_id=? ORDER BY title COLLATE NOCASE, run_job_id",
            (run_id,),
        ).fetchall()
        result_rows = conn.execute(
            """SELECT r.* FROM run_job_stage_results r
               JOIN run_jobs j ON j.run_job_id=r.run_job_id
               WHERE j.run_id=?""",
            (run_id,),
        ).fetchall()
        bookmark_rows = conn.execute(
            "SELECT * FROM bookmarks WHERE run_id=? AND run_job_id IS NOT NULL", (run_id,)
        ).fetchall()
        run_compatibility = _read_job_projection_compatibility(conn, run_id)
        structured_by_identity = _run_structured_payloads(conn, run_id)
        usable_cv_job_ids = _usable_cv_job_ids(conn, run_id)
        cv_publication_by_job = {
            str(job["run_job_id"]): _cv_publication_state(conn, str(job["run_job_id"]))
            for job in jobs
        }

    results_by_job: dict[str, dict[str, sqlite3.Row]] = {}
    for result_row in result_rows:
        results_by_job.setdefault(str(result_row["run_job_id"]), {})[
            str(result_row["stage_id"])
        ] = result_row
    bookmarks = {str(row["run_job_id"]): dict(row) for row in bookmark_rows}
    configured_final_top_n = _resolve_configured_final_top_n(run_compatibility)
    run_payload = _decode_json_or_none(
        run_compatibility.get("results_export_json")
        if isinstance(run_compatibility, dict)
        else None
    )
    export_by_identity = _identity_payload_index(
        run_payload.get("results", []) if isinstance(run_payload, dict) else []
    )
    projected: list[dict[str, Any]] = []
    totals = {"passed": 0, "rejected": 0, "skipped": 0}
    normalized_search = search.strip().casefold()
    for job_row in jobs:
        run_job_id = str(job_row["run_job_id"])
        cv_state = cv_publication_by_job.get(run_job_id, {})
        job_results = results_by_job.get(run_job_id, {})
        selected_result: sqlite3.Row | None = None
        selected_category: str | None = None
        selected_evidence: dict[str, Any] = {}
        if stage not in {None, "all"}:
            candidate_stage_ids = (
                [stage, "cv-analysis"] if stage == "cv-generation" else [stage]
            )
        else:
            current_stage_id = str(job_row["current_stage_id"] or "").strip()
            candidate_stage_ids = [current_stage_id] if current_stage_id else []
            candidate_stage_ids.extend(
                item.stage_id
                for item in reversed(PROTOTYPE_STAGES)
                if item.stage_id not in candidate_stage_ids
            )
        for stage_id in candidate_stage_ids:
            result_row = job_results.get(str(stage_id))
            if result_row is None:
                continue
            evidence = _json_dict(result_row["evidence_json"])
            bucket = _job_result_bucket(
                str(result_row["status"]),
                run_job_id=run_job_id,
                evidence=evidence,
                usable_cv_job_ids=usable_cv_job_ids,
            )
            category = (
                "skipped"
                if str(result_row["status"]) == JobStageStatus.SKIPPED.value and bucket is None
                else bucket.value if bucket is not None else None
            )
            if stage in {None, "all"} or category is not None:
                selected_result = result_row
                selected_category = category
                selected_evidence = evidence
                break
        if stage not in {None, "all"} and selected_category is None:
            continue
        skills = _normalise_job_skill_values(json.loads(str(job_row["skills_json"] or "[]")))
        source_snapshot = json.loads(str(job_row["source_snapshot_json"]))
        job_identity = _run_job_identity(job_row, source_snapshot)
        canonical = _identity_payload_for_job(
            structured_by_identity,
            job_identity,
            allow_legacy_url_fallback=True,
        )
        export_row = _identity_payload_for_job(export_by_identity, job_identity)
        score_state = _ranking_score_state(
            job_results,
            source_snapshot,
            canonical,
            export_row,
        )
        exported_cv_analysis = (
            export_row.get("cv_analysis")
            if isinstance(export_row, dict) and isinstance(export_row.get("cv_analysis"), dict)
            else {}
        )
        if exported_cv_analysis:
            selected_evidence = {
                **selected_evidence,
                "recommendation": selected_evidence.get("recommendation")
                or exported_cv_analysis.get("fit_classification"),
                "ranking_fit_label": selected_evidence.get("ranking_fit_label")
                or exported_cv_analysis.get("ranking_fit_label"),
                "experience_evidence_summary": selected_evidence.get(
                    "experience_evidence_summary"
                )
                or exported_cv_analysis.get("experience_evidence_summary")
                or {},
            }
        skill_fields = _project_run_job_skills(skills, source_snapshot, canonical)
        job_fields = {
            key: job_row[key]
            for key in job_row.keys()
            if key not in _RUN_JOB_NON_EXPORT_FIELDS
        }
        actual_location = canonical.get("actual_location")
        canonical_location = canonical.get("location")
        if not canonical_location and isinstance(actual_location, dict):
            canonical_location = actual_location.get("raw_text") or ", ".join(
                str(actual_location.get(field_name)).strip()
                for field_name in ("city", "region", "country")
                if str(actual_location.get(field_name) or "").strip()
            ) or None
        canonical_fields = {
            "company": _project_run_job_company(canonical, source_snapshot),
            "location": canonical_location,
            "work_mode": canonical.get("location_type"),
            "language": _language_display(canonical.get("language_requirements")),
            "seniority": canonical.get("seniority"),
            "role_family": canonical.get("job_family"),
            "domain": canonical.get("domain"),
        }
        for field_name, value in canonical_fields.items():
            if not job_fields.get(field_name) and value not in (None, "", [], {}):
                job_fields[field_name] = value
        outcome_code = selected_result["outcome_code"] if selected_result is not None else None
        reason_code = selected_result["reason_code"] if selected_result is not None else None
        if selected_category in totals:
            totals[selected_category] += 1
        searchable = " ".join(
            str(value or "")
            for value in (
                job_fields["title"], job_fields["company"], job_fields["location"], job_fields["work_mode"],
                job_fields["language"], job_fields["seniority"], job_fields["role_family"], job_fields["domain"],
                " ".join(str(item) for item in skill_fields["skills_display"]), outcome_code, reason_code,
            )
        ).casefold()
        if normalized_search and normalized_search not in searchable:
            continue
        if not evaluate_title_filter(
            job_fields.get("title"),
            include_keywords=job_title_include,
            exclude_keywords=job_title_exclude,
        )["passed"]:
            continue
        bookmark = bookmarks.get(run_job_id)
        ranking_manual = _extract_run_job_ranking_and_manual_state(
            job_row=job_row,
            job_fields=job_fields,
            source_snapshot=source_snapshot,
            canonical=canonical,
            export_row=export_row,
            score_state=score_state,
            cv_state=cv_state,
            job_results=job_results,
            configured_final_top_n=configured_final_top_n,
        )
        projected.append(
            {
                **job_fields,
                "current_cv_version_id": cv_state.get("current_cv_version_id"),
                "latest_cv_generation_status": cv_state.get("latest_cv_generation_status"),
                "latest_cv_attempt_status": cv_state.get("latest_cv_attempt_status"),
                "content_quality": cv_state.get("content_quality"),
                "pdf_status": cv_state.get("pdf_status"),
                "pdf_error_code": cv_state.get("pdf_error_code"),
                "pdf_error_message": cv_state.get("pdf_error_message"),
                "termination_reason": cv_state.get("termination_reason"),
                "termination_context": cv_state.get("termination_context"),
                "last_attempt_error": cv_state.get("last_attempt_error"),
                "source_snapshot": source_snapshot,
                **skill_fields,
                "ai_score": score_state["ai_score"],
                "score_status": score_state["score_status"],
                **_ranking_stage_projection(job_results, export_row, selected_evidence),
                "baseline_rank": ranking_manual["baseline_rank"],
                "final_rank": ranking_manual["final_rank"],
                "final_top_n": ranking_manual["final_top_n"],
                "outside_final_top_n": ranking_manual["outside_final_top_n"],
                "manual_cv_selection": ranking_manual["manual_cv_selection"],
                "stage_id": selected_result["stage_id"] if selected_result is not None else None,
                "status": selected_result["status"] if selected_result is not None else "pending",
                "outcome_code": outcome_code,
                "reason_code": reason_code,
                "evidence": selected_evidence,
                "result_bucket": selected_category,
                "stage_summaries": [
                    {
                        "stage_id": stage_id,
                        "status": job_results[stage_id]["status"] if stage_id in job_results else "pending",
                    }
                    for stage_id in (
                        [item.stage_id for item in PROTOTYPE_STAGES[:-1]]
                        + [stage_id for stage_id in HISTORICAL_STAGE_LABELS if stage_id in job_results]
                        + [PROTOTYPE_STAGES[-1].stage_id]
                    )
                ],
                "bookmarked": bookmark is not None,
                "bookmark_id": bookmark["bookmark_id"] if bookmark else None,
                "capabilities": {
                    "bookmark": True,
                    "download_cv": bool(dict(cv_state.get("capabilities") or {}).get("download_md")),
                    **dict(cv_state.get("capabilities") or {}),
                    "regenerate_cv": bool(job_row["current_cv_version_id"]),
                    "cv_generate": ranking_manual["can_manual_generate"],
                },
            }
        )
    filtered = (
        projected
        if result_bucket in {None, "all"}
        else [row for row in projected if row["result_bucket"] == result_bucket]
    )
    return filtered, totals


def _run_jobs_projections_ready(conn: sqlite3.Connection, run_id: str, *, search: bool = False) -> bool:
    run_row = conn.execute(
        "SELECT projected_structured_count, results_export_dirty FROM pipeline_runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if run_row is None:
        return True
    if int(run_row["results_export_dirty"] or 0) != 0:
        return False
    if (
        conn.execute(
            "SELECT 1 FROM run_jobs WHERE run_id=? AND query_projection_version < ? LIMIT 1",
            (run_id, _RUN_JOB_SEARCH_PROJECTION_VERSION if search else 1),
        ).fetchone()
        is not None
    ):
        return False
    try:
        structured_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM run_structured_jobs WHERE run_id=?",
                (run_id,),
            ).fetchone()[0]
        )
    except sqlite3.OperationalError:
        structured_count = 0
    return structured_count == int(run_row["projected_structured_count"] or 0)


_SQL_SELECTED_CATEGORY_EXPR = """CASE
  WHEN sr.status IN ('passed', 'generated') THEN 'passed'
  WHEN sr.status = 'review_required' THEN
    CASE WHEN EXISTS (
      SELECT 1 FROM cv_versions v
      WHERE v.run_job_id = j.run_job_id
        AND v.generation_status IN ('generated', 'review_required', 'not_validated', 'pdf_failed')
        AND v.content_length > 0
        AND v.content_checksum IS NOT NULL
    ) THEN 'passed' ELSE 'rejected' END
  WHEN sr.status IN ('rejected', 'blocked', 'failed') THEN 'rejected'
  WHEN sr.status = 'skipped' AND sr.skip_is_terminal_rejection = 1 THEN 'rejected'
  WHEN sr.status = 'skipped' THEN 'skipped'
  ELSE NULL
END"""


def _cv_outcome_totals_sql(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    run_job_id: str | None = None,
    run_job_ids: Iterable[str] | None = None,
    by_job: bool = False,
) -> dict[str, int] | dict[str, dict[str, int]]:
    outcomes = {
        key: 0
        for key in (
            "total", "passed", "rejected", "skipped", "accepted", "review_required",
            "not_validated", "pdf_failed", "failed", "analysis_only", "running",
        )
    }
    selected_job_ids = list(dict.fromkeys(str(value) for value in (run_job_ids or ()) if str(value)))
    rows = conn.execute(
        f"""WITH filtered_jobs AS (
             SELECT j.* FROM run_jobs j
             WHERE j.run_id = ? AND (? IS NULL OR j.run_job_id = ?)
               AND (? = 0 OR j.run_job_id IN (SELECT value FROM json_each(?)))
           ),
           latest_cv AS (
             SELECT run_job_id, generation_status, pdf_status
             FROM (
               SELECT v.run_job_id, v.generation_status, v.pdf_status,
                      ROW_NUMBER() OVER (
                        PARTITION BY v.run_job_id
                        ORDER BY v.ordinal DESC, v.created_at DESC, v.version_id DESC
                      ) AS version_rank
               FROM cv_versions v JOIN filtered_jobs j ON j.run_job_id=v.run_job_id
             ) WHERE version_rank=1
           ),
           cv_base AS (
             SELECT
               j.run_job_id,
               CASE
                 WHEN r_gen.run_job_id IS NOT NULL AND (r_gen.status != 'pending' OR r_ana.run_job_id IS NULL)
                   THEN r_gen.stage_id
                 WHEN r_ana.run_job_id IS NOT NULL
                   THEN r_ana.stage_id
                 ELSE r_gen.stage_id
               END AS selected_stage_id,
               CASE
                 WHEN r_gen.run_job_id IS NOT NULL AND (r_gen.status != 'pending' OR r_ana.run_job_id IS NULL)
                   THEN r_gen.status
                 WHEN r_ana.run_job_id IS NOT NULL
                   THEN r_ana.status
                 ELSE COALESCE(r_gen.status, 'pending')
               END AS result_status,
               CASE
                 WHEN r_gen.run_job_id IS NOT NULL AND (r_gen.status != 'pending' OR r_ana.run_job_id IS NULL)
                   THEN r_gen.skip_is_terminal_rejection
                 WHEN r_ana.run_job_id IS NOT NULL
                   THEN r_ana.skip_is_terminal_rejection
                 ELSE COALESCE(r_gen.skip_is_terminal_rejection, 0)
               END AS skip_is_terminal_rejection,
               EXISTS (
                 SELECT 1 FROM cv_versions v
                 WHERE v.run_job_id = j.run_job_id
                   AND v.generation_status IN ('generated', 'review_required', 'not_validated', 'pdf_failed')
                   AND v.content_length > 0
                   AND v.content_checksum IS NOT NULL
               ) AS has_usable_cv,
               (
                 (
                   r_gen.run_job_id IS NULL
                   AND r_ana.run_job_id IS NULL
                 AND latest_cv.run_job_id IS NULL
                   AND EXISTS (
                     SELECT 1 FROM run_job_stage_results r_nr
                     WHERE r_nr.run_job_id = j.run_job_id
                     AND r_nr.stage_id IN ('enrichment', 'screening', 'shortlisting', 'ranking')
                     AND r_nr.status IN ('rejected', 'blocked', 'failed', 'skipped')
                   )
                 )
                 OR (
                   r_gen.status = 'pending'
                   AND (r_ana.run_job_id IS NULL OR r_ana.status = 'pending')
                   AND latest_cv.run_job_id IS NULL
                   AND EXISTS (
                     SELECT 1 FROM run_job_stage_results r_prev
                     WHERE r_prev.run_job_id = j.run_job_id
                       AND r_prev.stage_id IN ('enrichment', 'screening', 'shortlisting', 'ranking')
                       AND r_prev.status IN ('rejected', 'blocked', 'failed', 'skipped')
                   )
                 )
               ) AS cv_not_reached,
               COALESCE(latest_cv.generation_status, '') AS generation_status,
               COALESCE(latest_cv.pdf_status, '') AS pdf_status
             FROM filtered_jobs j
             LEFT JOIN latest_cv ON latest_cv.run_job_id=j.run_job_id
             LEFT JOIN run_job_stage_results r_gen
               ON r_gen.run_job_id = j.run_job_id AND r_gen.stage_id = 'cv-generation'
             LEFT JOIN run_job_stage_results r_ana
               ON r_ana.run_job_id = j.run_job_id AND r_ana.stage_id = 'cv-analysis'
           ),
           cv_classified AS (
             SELECT
               *,
               CASE
                 WHEN result_status IN ('passed', 'generated') THEN 'passed'
                 WHEN result_status = 'review_required' THEN CASE WHEN has_usable_cv THEN 'passed' ELSE 'rejected' END
                 WHEN result_status IN ('rejected', 'blocked', 'failed') THEN 'rejected'
                 WHEN result_status = 'skipped' AND skip_is_terminal_rejection = 1 THEN 'rejected'
                 ELSE NULL
               END AS result_bucket
             FROM cv_base
           )
           SELECT {"run_job_id, " if by_job else ""}category, bucket, COUNT(*) AS cnt
           FROM (
             SELECT
               run_job_id,
               CASE
                 WHEN result_status IN ('running', 'queued', 'cancelling')
                   OR generation_status IN ('running', 'queued', 'cancelling') THEN 'running'
                 WHEN result_status = 'skipped' THEN 'skipped'
                 WHEN cv_not_reached THEN 'skipped'
                 WHEN result_status = 'pdf_failed' OR generation_status = 'pdf_failed' THEN 'pdf_failed'
                 WHEN generation_status = 'not_validated' OR result_status = 'not_validated' THEN 'not_validated'
                 WHEN result_status = 'review_required' OR generation_status = 'review_required' THEN 'review_required'
                 WHEN result_status IN ('failed', 'rejected', 'blocked')
                   OR generation_status IN ('generation_failed', 'validation_failed', 'persistence_failed') THEN 'failed'
                 WHEN pdf_status = 'failed' THEN 'pdf_failed'
                 WHEN result_status IN ('generated', 'accepted')
                   OR generation_status = 'generated' OR has_usable_cv THEN 'accepted'
                 WHEN result_status = 'pending' THEN 'running'
                 WHEN selected_stage_id = 'cv-analysis' THEN 'analysis_only'
                 WHEN result_bucket = 'passed' OR result_status = 'passed' THEN 'accepted'
                 WHEN result_bucket = 'rejected' THEN 'failed'
                 ELSE 'running'
               END AS category,
               CASE
                 WHEN result_status IN ('running', 'queued', 'cancelling')
                   OR generation_status IN ('running', 'queued', 'cancelling') THEN NULL
                 WHEN result_status = 'skipped' THEN NULL
                 WHEN cv_not_reached THEN NULL
                 WHEN result_status = 'pdf_failed' OR generation_status = 'pdf_failed' THEN 'passed'
                 WHEN generation_status = 'not_validated' OR result_status = 'not_validated' THEN
                   CASE WHEN has_usable_cv OR result_bucket = 'passed' THEN 'passed' ELSE 'rejected' END
                 WHEN result_status = 'review_required' OR generation_status = 'review_required' THEN
                   CASE WHEN has_usable_cv OR result_bucket = 'passed' THEN 'passed' ELSE 'rejected' END
                 WHEN result_status IN ('failed', 'rejected', 'blocked')
                   OR generation_status IN ('generation_failed', 'validation_failed', 'persistence_failed') THEN 'rejected'
                 WHEN pdf_status = 'failed' THEN 'passed'
                 WHEN result_status IN ('generated', 'accepted')
                   OR generation_status = 'generated' OR has_usable_cv THEN 'passed'
                 WHEN result_status = 'pending' THEN NULL
                 WHEN selected_stage_id = 'cv-analysis' THEN
                   CASE WHEN result_bucket = 'rejected' THEN 'rejected' ELSE 'passed' END
                 WHEN result_bucket = 'passed' OR result_status = 'passed' THEN 'passed'
                 WHEN result_bucket = 'rejected' THEN 'rejected'
                 ELSE NULL
               END AS bucket
             FROM cv_classified
           )
           GROUP BY {"run_job_id, " if by_job else ""}category, bucket""",
        (
            run_id,
            run_job_id,
            run_job_id,
            int(bool(selected_job_ids)),
            json.dumps(selected_job_ids),
        ),
    ).fetchall()
    if by_job:
        by_job_outcomes = {job_id: dict(outcomes) for job_id in selected_job_ids}
        for row in rows:
            job_outcomes = by_job_outcomes.setdefault(str(row[0]), dict(outcomes))
            category, bucket, count = row[1], row[2], int(row[3] or 0)
            job_outcomes["total"] += count
            if category in job_outcomes:
                job_outcomes[str(category)] += count
            if bucket in {"passed", "rejected"}:
                job_outcomes[str(bucket)] += count
        return by_job_outcomes
    for row in rows:
        category = str(row[0])
        bucket = row[1]
        count = int(row[2] or 0)
        outcomes["total"] += count
        if category in outcomes:
            outcomes[category] += count
        if bucket in {"passed", "rejected"}:
            outcomes[str(bucket)] += count
    return outcomes


def _read_run_job_cv_outcome_aggregate(
    conn: sqlite3.Connection, run_id: str
) -> dict[str, int] | None:
    """Return a complete maintained CV summary, or None to use the legacy calculation."""
    row = conn.execute(
        "SELECT cv_outcomes_json FROM run_job_result_aggregates WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    outcomes = _decode_json_or_none(row[0])
    keys = (
        "total", "passed", "rejected", "skipped", "accepted", "review_required",
        "not_validated", "pdf_failed", "failed", "analysis_only", "running",
    )
    if not isinstance(outcomes, dict) or set(outcomes) != set(keys):
        return None
    if any(type(outcomes[key]) is not int or outcomes[key] < 0 for key in keys):
        return None
    classified_total = sum(
        outcomes[key]
        for key in (
            "skipped", "accepted", "review_required", "not_validated", "pdf_failed",
            "failed", "analysis_only", "running",
        )
    )
    if classified_total != outcomes["total"]:
        return None
    return {key: outcomes[key] for key in keys}


def _run_job_result_contribution(
    conn: sqlite3.Connection, run_id: str, run_job_id: str
) -> dict[str, Any] | None:
    job = conn.execute(
        """SELECT run_job_id, current_stage_id, current_cv_version_id,
                  current_cv_evaluation_id FROM run_jobs
           WHERE run_id=? AND run_job_id=?""",
        (run_id, run_job_id),
    ).fetchone()
    if job is None:
        return None
    stages = [
        tuple(row)
        for row in conn.execute(
            """SELECT run_job_id, stage_id, status, outcome_code, reason_code,
                      evidence_json, skip_is_terminal_rejection
               FROM run_job_stage_results WHERE run_job_id=? ORDER BY stage_id""",
            (run_job_id,),
        ).fetchall()
    ]
    stage_totals: dict[str, dict[str, int]] = {}
    for row in stages:
        stage_totals.setdefault(str(row[1]), {})[str(row[2])] = 1
    versions = [
        tuple(row)
        for row in conn.execute(
            """SELECT version_id, run_job_id, ordinal, generation_status, pdf_status,
                      content_length, content_checksum, pdf_content_length,
                      pdf_content_checksum, submission_clearance
               FROM cv_versions WHERE run_job_id=? ORDER BY ordinal, version_id""",
            (run_job_id,),
        ).fetchall()
    ]
    evaluations = [
        tuple(row)
        for row in conn.execute(
            """SELECT e.cv_evaluation_id, e.cv_version_id, e.status,
                      e.fit_classification, e.score, e.reason, e.evidence_json,
                      e.error_code, e.is_current
               FROM cv_evaluations e JOIN cv_versions v ON v.version_id=e.cv_version_id
               WHERE v.run_job_id=? ORDER BY e.cv_version_id, e.cv_evaluation_id""",
            (run_job_id,),
        ).fetchall()
    ]
    cv_outcomes = _cv_outcome_totals_sql(conn, run_id, run_job_id=run_job_id)
    fingerprint = hashlib.sha256(
        json.dumps(
            {"job": tuple(job), "stages": stages, "cv_versions": versions,
             "cv_evaluations": evaluations},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    return {
        "stage_totals": stage_totals,
        "cv_outcomes": cv_outcomes,
        "result_fingerprint": fingerprint,
    }


def _adjust_result_totals(
    totals: dict[str, Any], contribution: dict[str, Any], sign: int
) -> None:
    for stage_id, statuses in dict(contribution.get("stage_totals") or {}).items():
        bucket = totals.setdefault(str(stage_id), {})
        for status, count in dict(statuses).items():
            next_count = int(bucket.get(str(status), 0)) + sign * int(count)
            if next_count > 0:
                bucket[str(status)] = next_count
            else:
                bucket.pop(str(status), None)
        if not bucket:
            totals.pop(str(stage_id), None)


def _adjust_cv_totals(totals: dict[str, int], contribution: dict[str, Any], sign: int) -> None:
    for key, count in dict(contribution.get("cv_outcomes") or {}).items():
        totals[str(key)] = int(totals.get(str(key), 0)) + sign * int(count)


def _execute_values_in_chunks(
    conn: sqlite3.Connection,
    prefix: str,
    row_template: str,
    suffix: str,
    rows: Iterable[tuple[Any, ...]],
    *,
    chunk_size: int = 100,
) -> None:
    values = list(rows)
    for offset in range(0, len(values), chunk_size):
        batch = values[offset : offset + chunk_size]
        sql = prefix + ",".join(row_template for _ in batch) + suffix
        params = tuple(value for row in batch for value in row)
        conn.execute(sql, params)


def _run_job_result_contributions(
    conn: sqlite3.Connection,
    run_id: str,
    run_job_ids: Iterable[str],
    *,
    cv_outcomes_by_job: Mapping[str, dict[str, int]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Build result contributions with a fixed number of queries for a changed subset."""
    job_ids = list(dict.fromkeys(str(value) for value in run_job_ids if str(value)))
    if not job_ids:
        return {}
    ids_json = json.dumps(job_ids)
    jobs = {
        str(row[0]): tuple(row)
        for row in conn.execute(
            """SELECT run_job_id, current_stage_id, current_cv_version_id,
                      current_cv_evaluation_id FROM run_jobs
               WHERE run_id=? AND run_job_id IN (SELECT value FROM json_each(?))""",
            (run_id, ids_json),
        ).fetchall()
    }
    stages: dict[str, list[tuple[Any, ...]]] = {job_id: [] for job_id in job_ids}
    for row in conn.execute(
        """SELECT run_job_id, stage_id, status, outcome_code, reason_code,
                  evidence_json, skip_is_terminal_rejection
           FROM run_job_stage_results
           WHERE run_job_id IN (SELECT value FROM json_each(?))
           ORDER BY run_job_id, stage_id""",
        (ids_json,),
    ).fetchall():
        stages.setdefault(str(row[0]), []).append(tuple(row))
    versions: dict[str, list[tuple[Any, ...]]] = {job_id: [] for job_id in job_ids}
    for row in conn.execute(
        """SELECT version_id, run_job_id, ordinal, generation_status, pdf_status,
                  content_length, content_checksum, pdf_content_length,
                  pdf_content_checksum, submission_clearance
           FROM cv_versions WHERE run_job_id IN (SELECT value FROM json_each(?))
           ORDER BY run_job_id, ordinal, version_id""",
        (ids_json,),
    ).fetchall():
        versions.setdefault(str(row[1]), []).append(tuple(row))
    evaluations: dict[str, list[tuple[Any, ...]]] = {job_id: [] for job_id in job_ids}
    for row in conn.execute(
        """SELECT v.run_job_id, e.cv_evaluation_id, e.cv_version_id, e.status,
                  e.fit_classification, e.score, e.reason, e.evidence_json,
                  e.error_code, e.is_current
           FROM cv_evaluations e JOIN cv_versions v ON v.version_id=e.cv_version_id
           WHERE v.run_job_id IN (SELECT value FROM json_each(?))
           ORDER BY v.run_job_id, e.cv_version_id, e.cv_evaluation_id""",
        (ids_json,),
    ).fetchall():
        evaluations.setdefault(str(row[0]), []).append(tuple(row[1:]))
    if cv_outcomes_by_job is not None and all(
        job_id in cv_outcomes_by_job for job_id in job_ids
    ):
        cv_outcomes = cv_outcomes_by_job
    else:
        cv_outcomes = _cv_outcome_totals_sql(
            conn, run_id, run_job_ids=job_ids, by_job=True
        )
        assert isinstance(cv_outcomes, dict)
    contributions: dict[str, dict[str, Any]] = {}
    for job_id, job in jobs.items():
        job_stages = stages.get(job_id, [])
        job_versions = versions.get(job_id, [])
        job_evaluations = evaluations.get(job_id, [])
        stage_totals: dict[str, dict[str, int]] = {}
        for row in job_stages:
            stage_totals.setdefault(str(row[1]), {})[str(row[2])] = 1
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "job": job,
                    "stages": job_stages,
                    "cv_versions": job_versions,
                    "cv_evaluations": job_evaluations,
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        contributions[job_id] = {
            "stage_totals": stage_totals,
            "cv_outcomes": cv_outcomes.get(job_id, {}),
            "result_fingerprint": fingerprint,
        }
    return contributions


def _refresh_run_job_result_aggregates_in_conn(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    run_job_ids: Iterable[str] | None = None,
    seed_only: bool = False,
    defer_revision_update: bool = False,
    reuse_cv_outcomes: bool = False,
) -> int:
    """Apply per-job result deltas; ``None`` is reserved for reconciliation/backfill."""
    previous = conn.execute(
        """SELECT stage_totals_json, cv_outcomes_json, result_fingerprint
           FROM run_job_result_aggregates WHERE run_id=?""",
        (run_id,),
    ).fetchone()
    stage_totals = _decode_json_or_none(previous[0]) if previous else {}
    cv_outcomes = _decode_json_or_none(previous[1]) if previous else {}
    stage_totals = dict(stage_totals) if isinstance(stage_totals, dict) else {}
    cv_outcomes = dict(cv_outcomes) if isinstance(cv_outcomes, dict) else {}
    changed = False
    fingerprint = str(previous[2] or "") if previous else ""

    if run_job_ids is None:
        # Full replacement is intentionally limited to schema backfill and explicit repair.
        job_ids = [str(row[0]) for row in conn.execute(
            "SELECT run_job_id FROM run_jobs WHERE run_id=? ORDER BY run_job_id", (run_id,)
        ).fetchall()]
        conn.execute("DELETE FROM run_job_result_contributions WHERE run_id=?", (run_id,))
        stage_totals, cv_outcomes = {}, {}
        fingerprints: list[tuple[str, str]] = []
        contributions = _run_job_result_contributions(conn, run_id, job_ids)
        contribution_rows: list[tuple[str, str, str, str, str]] = []
        for job_id in job_ids:
            contribution = contributions.get(job_id)
            if contribution is None:
                continue
            _adjust_result_totals(stage_totals, contribution, 1)
            _adjust_cv_totals(cv_outcomes, contribution, 1)
            fingerprints.append((job_id, str(contribution["result_fingerprint"])))
            contribution_rows.append(
                (
                    job_id,
                    run_id,
                    json.dumps(contribution["stage_totals"], sort_keys=True, separators=(",", ":")),
                    json.dumps(contribution["cv_outcomes"], sort_keys=True, separators=(",", ":")),
                    str(contribution["result_fingerprint"]),
                )
            )
        if contribution_rows:
            _execute_values_in_chunks(
                conn,
                """INSERT INTO run_job_result_contributions
                   (run_job_id, run_id, stage_totals_json, cv_outcomes_json, result_fingerprint)
                   VALUES """,
                "(?, ?, ?, ?, ?)",
                "",
                contribution_rows,
            )
        fingerprint = hashlib.sha256(
            json.dumps(fingerprints, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        changed = previous is not None and str(previous[2] or "") != fingerprint
    else:
        affected_job_ids = list(
            dict.fromkeys(str(value) for value in run_job_ids if str(value))
        )
        affected_ids_json = json.dumps(affected_job_ids)
        old_contributions = {
            str(row[0]): {
                "stage_totals": _decode_json_or_none(row[1]) or {},
                "cv_outcomes": _decode_json_or_none(row[2]) or {},
                "result_fingerprint": str(row[3] or ""),
            }
            for row in conn.execute(
                """SELECT run_job_id, stage_totals_json, cv_outcomes_json, result_fingerprint
                   FROM run_job_result_contributions
                   WHERE run_id=? AND run_job_id IN (SELECT value FROM json_each(?))""",
                (run_id, affected_ids_json),
            ).fetchall()
        }
        reusable_cv_outcomes = (
            {
                job_id: old["cv_outcomes"]
                for job_id, old in old_contributions.items()
            }
            if reuse_cv_outcomes
            else None
        )
        new_contributions = (
            {
                affected_job_ids[0]: contribution
            }
            if len(affected_job_ids) == 1
            and not reuse_cv_outcomes
            and (
                contribution := _run_job_result_contribution(
                    conn, run_id, affected_job_ids[0]
                )
            ) is not None
            else _run_job_result_contributions(
                conn,
                run_id,
                affected_job_ids,
                cv_outcomes_by_job=reusable_cv_outcomes,
            )
        )
        deltas: list[tuple[str, str]] = []
        contribution_upserts: list[tuple[str, str, str, str, str]] = []
        contribution_deletes: list[str] = []
        for job_id in affected_job_ids:
            old = old_contributions.get(job_id)
            new = new_contributions.get(job_id)
            if old is not None and new is not None and old["result_fingerprint"] == new["result_fingerprint"]:
                continue
            if old is not None:
                _adjust_result_totals(stage_totals, old, -1)
                _adjust_cv_totals(cv_outcomes, old, -1)
            if new is not None:
                _adjust_result_totals(stage_totals, new, 1)
                _adjust_cv_totals(cv_outcomes, new, 1)
                contribution_upserts.append(
                    (
                        job_id,
                        run_id,
                        json.dumps(new["stage_totals"], sort_keys=True, separators=(",", ":")),
                        json.dumps(new["cv_outcomes"], sort_keys=True, separators=(",", ":")),
                        str(new["result_fingerprint"]),
                    )
                )
            else:
                contribution_deletes.append(job_id)
            changed = True
            deltas.append((job_id, str(new["result_fingerprint"]) if new else "<deleted>"))
        if contribution_upserts:
            _execute_values_in_chunks(
                conn,
                """INSERT INTO run_job_result_contributions
                     (run_job_id, run_id, stage_totals_json, cv_outcomes_json, result_fingerprint)
                   VALUES """,
                "(?, ?, ?, ?, ?)",
                """ ON CONFLICT(run_job_id) DO UPDATE SET run_id=excluded.run_id,
                     stage_totals_json=excluded.stage_totals_json,
                     cv_outcomes_json=excluded.cv_outcomes_json,
                     result_fingerprint=excluded.result_fingerprint""",
                contribution_upserts,
            )
        if contribution_deletes:
            conn.executemany(
                "DELETE FROM run_job_result_contributions WHERE run_id=? AND run_job_id=?",
                [(run_id, job_id) for job_id in contribution_deletes],
            )
        if changed:
            fingerprint = hashlib.sha256(
                (fingerprint + json.dumps(deltas, separators=(",", ":"))).encode("utf-8")
            ).hexdigest()

    conn.execute(
        """INSERT INTO run_job_result_aggregates
             (run_id, stage_totals_json, cv_outcomes_json, result_fingerprint)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(run_id) DO UPDATE SET
             stage_totals_json=excluded.stage_totals_json,
             cv_outcomes_json=excluded.cv_outcomes_json,
             result_fingerprint=excluded.result_fingerprint""",
        (run_id,
         json.dumps(stage_totals, sort_keys=True, separators=(",", ":")),
         json.dumps(cv_outcomes, sort_keys=True, separators=(",", ":")), fingerprint),
    )
    if changed and not seed_only and not defer_revision_update:
        conn.execute(
            "UPDATE pipeline_runs SET job_result_revision=job_result_revision+1 WHERE run_id=?",
            (run_id,),
        )
    row = conn.execute(
        "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run_id,)
    ).fetchone()
    if defer_revision_update:
        return int(changed and not seed_only)
    return int(row[0] or 0) if row else 0


def _ensure_run_job_result_aggregates(
    conn: sqlite3.Connection, *, existing_version: int
) -> None:
    columns = {str(row[1] or "") for row in conn.execute("PRAGMA table_info(pipeline_runs)")}
    if "job_result_revision" not in columns:
        conn.execute(
            "ALTER TABLE pipeline_runs ADD COLUMN job_result_revision INTEGER NOT NULL DEFAULT 0"
        )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS run_job_result_aggregates (
             run_id TEXT PRIMARY KEY REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
             stage_totals_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(stage_totals_json)),
             cv_outcomes_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(cv_outcomes_json)),
             result_fingerprint TEXT NOT NULL DEFAULT '')"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS run_job_result_contributions (
             run_job_id TEXT PRIMARY KEY REFERENCES run_jobs(run_job_id) ON DELETE CASCADE,
             run_id TEXT NOT NULL REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
             stage_totals_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(stage_totals_json)),
             cv_outcomes_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(cv_outcomes_json)),
             result_fingerprint TEXT NOT NULL DEFAULT '')"""
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS ix_run_job_result_contributions_run
           ON run_job_result_contributions(run_id, run_job_id)"""
    )
    # The v12 aggregate migration is unrelated to v13 checkpoint encoding.
    # Do not rebuild existing aggregates during a format-only startup upgrade.
    if existing_version < 12:
        run_ids = [str(row[0]) for row in conn.execute("SELECT run_id FROM pipeline_runs").fetchall()]
    else:
        run_ids = [str(row[0]) for row in conn.execute(
            """SELECT r.run_id FROM pipeline_runs r
               LEFT JOIN run_job_result_aggregates a ON a.run_id=r.run_id
               WHERE a.run_id IS NULL OR EXISTS (
                 SELECT 1 FROM run_jobs j LEFT JOIN run_job_result_contributions c
                   ON c.run_job_id=j.run_job_id WHERE j.run_id=r.run_id AND c.run_job_id IS NULL
               )"""
        ).fetchall()]
    for run_id in run_ids:
        _refresh_run_job_result_aggregates_in_conn(conn, run_id, seed_only=True)


def _select_run_job_ids_sql(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    stage: str | None,
    result_bucket: str | None,
    search: str,
    sort: str,
    job_title_include: list[str] | None = None,
    job_title_exclude: list[str] | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> tuple[list[str], int, dict[str, Any]]:
    stage_cte_sql, stage_join_sql, stage_params = _stage_selection_cte_and_join_sql(stage, run_id)
    totals = {"passed": 0, "rejected": 0, "skipped": 0}
    total_rows = conn.execute(
        f"""{stage_cte_sql}
            SELECT selected_category, COUNT(*) AS cnt
            FROM (
              SELECT {_SQL_SELECTED_CATEGORY_EXPR} AS selected_category
              FROM run_jobs j
              {stage_join_sql}
              WHERE j.run_id = ?
            )
            WHERE selected_category IS NOT NULL
            GROUP BY selected_category""",
        (*stage_params, run_id),
    ).fetchall()
    for row in total_rows:
        category = str(row[0])
        if category in totals:
            totals[category] = int(row[1] or 0)
    totals["cv_outcomes"] = (
        _read_run_job_cv_outcome_aggregate(conn, run_id)
        or _cv_outcome_totals_sql(conn, run_id)
    )

    where_clauses = ["j.run_id = ?"]
    where_params: list[Any] = [run_id]
    normalized_search = search.strip().casefold()
    if normalized_search:
        escaped_search = (
            normalized_search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        where_clauses.append(
            "(j.search_text_normalized || ' ' || COALESCE(LOWER(sr.outcome_code), '') "
            "|| ' ' || COALESCE(LOWER(sr.reason_code), '')) LIKE ? ESCAPE '\\'"
        )
        where_params.append(f"%{escaped_search}%")

    includes = normalize_title_keywords(job_title_include)
    excludes = normalize_title_keywords(job_title_exclude)
    use_title_udf = bool(includes or excludes)
    if use_title_udf:
        where_clauses.append("_fitcv_title_matches(j.title) = 1")
        conn.create_function(
            "_fitcv_title_matches",
            1,
            lambda title_val: 1
            if evaluate_title_filter(
                title_val,
                include_keywords=includes,
                exclude_keywords=excludes,
            )["passed"]
            else 0,
            deterministic=True,
        )
    if result_bucket not in {None, "all"}:
        where_clauses.append(f"({_SQL_SELECTED_CATEGORY_EXPR}) = ?")
        where_params.append(result_bucket)

    where_sql = " AND ".join(where_clauses)
    ranking_join_sql = ""
    score_order = "(j.ai_score IS NULL) ASC, j.ai_score DESC, j.title_sort_key ASC, COALESCE(j.source_url, '') ASC, j.run_job_id ASC"
    if sort == "score_desc" and stage in {None, "all", "ranking", "cv-analysis", "cv-generation"}:
        # The ranking evidence is indexed by (run_job_id, stage_id), so no
        # large compatibility blob is loaded just to order a page.
        ranking_join_sql = "LEFT JOIN run_job_stage_results rr ON rr.run_job_id=j.run_job_id AND rr.stage_id='ranking'"
        rank = "CASE WHEN json_type(rr.evidence_json, '$.final_rank')='integer' AND json_extract(rr.evidence_json, '$.final_rank') > 0 THEN json_extract(rr.evidence_json, '$.final_rank') END"
        score_order = f"({rank} IS NULL) ASC, {rank} ASC, {score_order}"
    order_sql = "j.title COLLATE NOCASE ASC, j.run_job_id ASC" if sort == "title_asc" else score_order
    try:
        if limit is None:
            rows = conn.execute(
                f"""{stage_cte_sql}
                    SELECT j.run_job_id
                    FROM run_jobs j
                    {stage_join_sql}
                    {ranking_join_sql}
                    WHERE {where_sql}
                    ORDER BY {order_sql}""",
                (*stage_params, *where_params),
            ).fetchall()
            selected_ids = [str(row[0]) for row in rows]
            return selected_ids, len(selected_ids), totals
        total_matching = int(
            conn.execute(
                f"""{stage_cte_sql}
                    SELECT COUNT(*)
                    FROM run_jobs j
                    {stage_join_sql}
                    WHERE {where_sql}""",
                (*stage_params, *where_params),
            ).fetchone()[0]
        )
        if total_matching == 0 or offset >= total_matching:
            return [], total_matching, totals
        rows = conn.execute(
            f"""{stage_cte_sql}
                SELECT j.run_job_id
                FROM run_jobs j
                {stage_join_sql}
                {ranking_join_sql}
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?""",
            (*stage_params, *where_params, limit, offset),
        ).fetchall()
        return [str(row[0]) for row in rows], total_matching, totals
    finally:
        if use_title_udf:
            conn.create_function("_fitcv_title_matches", 1, None)


def _select_run_job_ids(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    stage: str | None,
    result_bucket: str | None,
    search: str,
    sort: str,
    job_title_include: list[str] | None = None,
    job_title_exclude: list[str] | None = None,
    selection_context: dict[str, Any] | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> tuple[list[str], int, dict[str, Any]]:
    if stage not in {None, "all", *(item.stage_id for item in PROTOTYPE_STAGES), *HISTORICAL_STAGE_LABELS}:
        raise ValueError("stage must be all or a canonical stage id")
    if result_bucket not in {None, "all", "passed", "rejected", "skipped"}:
        raise ValueError("result_bucket must be all, passed, rejected, or skipped")
    if sort not in {"score_desc", "title_asc"}:
        raise ValueError("sort must be score_desc or title_asc")
    if _run_jobs_projections_ready(conn, run_id, search=bool(search.strip())):
        return _select_run_job_ids_sql(
            conn,
            run_id,
            stage=stage,
            result_bucket=result_bucket,
            search=search,
            sort=sort,
            job_title_include=job_title_include,
            job_title_exclude=job_title_exclude,
            limit=limit,
            offset=offset,
        )
    return _select_run_job_ids_legacy(
        conn,
        run_id,
        stage=stage,
        result_bucket=result_bucket,
        search=search,
        sort=sort,
        job_title_include=job_title_include,
        job_title_exclude=job_title_exclude,
        selection_context=selection_context,
        limit=limit,
        offset=offset,
    )


def _select_run_job_ids_legacy(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    stage: str | None,
    result_bucket: str | None,
    search: str,
    sort: str,
    job_title_include: list[str] | None = None,
    job_title_exclude: list[str] | None = None,
    selection_context: dict[str, Any] | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> tuple[list[str], int, dict[str, Any]]:
    jobs = conn.execute(
        "SELECT * FROM run_jobs WHERE run_id=? ORDER BY title COLLATE NOCASE, run_job_id",
        (run_id,),
    ).fetchall()
    result_rows = conn.execute(
        """SELECT r.* FROM run_job_stage_results r
           JOIN run_jobs j ON j.run_job_id=r.run_job_id
           WHERE j.run_id=?""",
        (run_id,),
    ).fetchall()
    structured_by_identity = _run_structured_payloads(conn, run_id)
    compatibility = _read_job_projection_compatibility(conn, run_id)
    export_payload = _decode_json_or_none(
        compatibility.get("results_export_json") if isinstance(compatibility, dict) else None
    )
    export_by_identity = _identity_payload_index(
        export_payload.get("results", []) if isinstance(export_payload, dict) else []
    )
    usable_cv_job_ids = _usable_cv_job_ids(conn, run_id, metadata_only=True)
    results_by_job: dict[str, dict[str, sqlite3.Row]] = {}
    for result_row in result_rows:
        results_by_job.setdefault(str(result_row["run_job_id"]), {})[
            str(result_row["stage_id"])
        ] = result_row
    if selection_context is not None:
        selection_context.update({
            "run_id": run_id,
            "jobs_by_id": {str(row["run_job_id"]): row for row in jobs},
            "results_by_job": results_by_job,
            "structured_by_identity": structured_by_identity,
            "export_by_identity": export_by_identity,
            "usable_cv_job_ids": usable_cv_job_ids,
            "run_payload": export_payload,
            "run_compatibility": compatibility,
        })
    cv_outcomes = _cv_outcome_totals(
        conn,
        run_id,
        jobs,
        results_by_job,
        usable_cv_job_ids,
    )
    normalized_search = search.strip().casefold()
    selected_ids: list[str] = []
    sort_fields: dict[str, tuple[int | None, float | None, str, str]] = {}
    totals = {"passed": 0, "rejected": 0, "skipped": 0}
    for job_row in jobs:
        run_job_id = str(job_row["run_job_id"])
        job_results = results_by_job.get(run_job_id, {})
        selected_result: sqlite3.Row | None = None
        selected_category: str | None = None
        selected_evidence: dict[str, Any] = {}
        candidate_stage_ids = (
            [stage, "cv-analysis"]
            if stage == "cv-generation"
            else [stage]
            if stage not in {None, "all"}
            else [str(job_row["current_stage_id"] or "").strip()]
            + [
                item.stage_id
                for item in reversed(PROTOTYPE_STAGES)
                if item.stage_id != str(job_row["current_stage_id"] or "").strip()
            ]
        )
        for stage_id in candidate_stage_ids:
            if not stage_id:
                continue
            result_row = job_results.get(str(stage_id))
            if result_row is None:
                continue
            evidence = _json_dict(result_row["evidence_json"])
            bucket = _job_result_bucket(
                str(result_row["status"]),
                run_job_id=run_job_id,
                evidence=evidence,
                usable_cv_job_ids=usable_cv_job_ids,
            )
            category = (
                "skipped"
                if str(result_row["status"]) == JobStageStatus.SKIPPED.value and bucket is None
                else bucket.value if bucket is not None else None
            )
            if stage in {None, "all"} or category is not None:
                selected_result, selected_category, selected_evidence = result_row, category, evidence
                break
        if stage not in {None, "all"} and selected_category is None:
            continue
        skills = _normalise_job_skill_values(json.loads(str(job_row["skills_json"] or "[]")))
        source_snapshot = json.loads(str(job_row["source_snapshot_json"]))
        job_identity = _run_job_identity(job_row, source_snapshot)
        canonical = _identity_payload_for_job(
            structured_by_identity,
            job_identity,
            allow_legacy_url_fallback=True,
        )
        export_row = _identity_payload_for_job(export_by_identity, job_identity)
        score_state = _ranking_score_state(
            job_results,
            source_snapshot,
            canonical,
            export_row,
        )
        skill_fields = _project_run_job_skills(skills, source_snapshot, canonical)
        job_fields = {
            key: job_row[key]
            for key in job_row.keys()
            if key not in _RUN_JOB_NON_EXPORT_FIELDS
        }
        actual_location = canonical.get("actual_location")
        canonical_location = canonical.get("location")
        if not canonical_location and isinstance(actual_location, dict):
            canonical_location = actual_location.get("raw_text") or ", ".join(
                str(actual_location.get(field_name)).strip()
                for field_name in ("city", "region", "country")
                if str(actual_location.get(field_name) or "").strip()
            ) or None
        for field_name, value in {
            "company": _project_run_job_company(canonical, source_snapshot),
            "location": canonical_location,
            "work_mode": canonical.get("location_type"),
            "language": _language_display(canonical.get("language_requirements")),
            "seniority": canonical.get("seniority"),
            "role_family": canonical.get("job_family"),
            "domain": canonical.get("domain"),
        }.items():
            if not job_fields.get(field_name) and value not in (None, "", [], {}):
                job_fields[field_name] = value
        outcome_code = selected_result["outcome_code"] if selected_result is not None else None
        reason_code = selected_result["reason_code"] if selected_result is not None else None
        searchable = " ".join(
            str(value or "")
            for value in (
                job_fields["title"], job_fields["company"], job_fields["location"], job_fields["work_mode"],
                job_fields["language"], job_fields["seniority"], job_fields["role_family"], job_fields["domain"],
                " ".join(str(item) for item in skill_fields["skills_display"]), outcome_code, reason_code,
            )
        ).casefold()
        if selected_category in totals:
            totals[selected_category] += 1
        if normalized_search and normalized_search not in searchable:
            continue
        if not evaluate_title_filter(
            job_fields.get("title"),
            include_keywords=job_title_include,
            exclude_keywords=job_title_exclude,
        )["passed"]:
            continue
        if result_bucket not in {None, "all"} and selected_category != result_bucket:
            continue
        selected_ids.append(run_job_id)
        ranked_stage = job_results.get("ranking")
        rank = None
        if ranked_stage is not None and stage in {None, "all", "ranking", "cv-analysis", "cv-generation"}:
            rank = _positive_int_or_none(_json_dict(ranked_stage["evidence_json"]).get("final_rank"))
        sort_fields[run_job_id] = (
            rank,
            score_state["ai_score"],
            str(job_fields.get("title") or "").casefold(),
            str(job_fields.get("source_url") or job_fields.get("job_url") or ""),
        )
    if sort == "score_desc":
        selected_ids.sort(
            key=lambda job_id: (
                sort_fields[job_id][0] is None,
                sort_fields[job_id][0] or 0,
                sort_fields[job_id][1] is None,
                -(sort_fields[job_id][1] or 0.0) if sort_fields[job_id][1] is not None else 0.0,
                sort_fields[job_id][2],
                sort_fields[job_id][3],
                job_id,
            )
        )
    totals["cv_outcomes"] = cv_outcomes
    total_matching = len(selected_ids)
    if limit is not None:
        return selected_ids[offset:offset + limit], total_matching, totals
    return selected_ids, total_matching, totals


def _cv_outcome_totals(
    conn: sqlite3.Connection,
    run_id: str,
    jobs: list[sqlite3.Row],
    results_by_job: dict[str, dict[str, sqlite3.Row]],
    usable_cv_job_ids: set[str],
) -> dict[str, int]:
    outcomes = {
        key: 0
        for key in (
            "total", "passed", "rejected", "skipped", "accepted", "review_required",
            "not_validated", "pdf_failed", "failed", "analysis_only", "running",
        )
    }
    if not jobs:
        return outcomes
    job_ids = [str(row["run_job_id"]) for row in jobs]
    placeholders = ",".join("?" for _ in job_ids)
    latest_cv = {
        str(row["run_job_id"]): row
        for row in conn.execute(
            f"""SELECT v.run_job_id, v.generation_status, v.pdf_status
                FROM cv_versions v
                WHERE v.run_job_id IN ({placeholders}) AND v.version_id=(
                    SELECT latest.version_id FROM cv_versions latest
                    WHERE latest.run_job_id=v.run_job_id
                    ORDER BY latest.ordinal DESC, latest.created_at DESC, latest.version_id DESC LIMIT 1
                )""",
            job_ids,
        ).fetchall()
    }
    outcomes["total"] = len(jobs)
    for job in jobs:
        job_id = str(job["run_job_id"])
        stages = results_by_job.get(job_id, {})
        generation = stages.get("cv-generation")
        analysis = stages.get("cv-analysis")
        selected = generation
        if selected is None or (
            str(selected["status"]) == JobStageStatus.PENDING.value
            and analysis is not None
        ):
            selected = analysis or selected
        result_status = str(selected["status"] or "pending") if selected is not None else "pending"
        evidence = _json_dict(selected["evidence_json"]) if selected is not None else {}
        result_bucket = _job_result_bucket(
            result_status,
            run_job_id=job_id,
            evidence=evidence,
            usable_cv_job_ids=usable_cv_job_ids,
        )
        cv_row = latest_cv.get(job_id)
        generation_status = str(cv_row["generation_status"] or "") if cv_row is not None else ""
        pdf_status = str(cv_row["pdf_status"] or "") if cv_row is not None else ""
        prior_stage_did_not_pass = any(
            stage_id in {"enrichment", "screening", "shortlisting", "ranking"}
            and str(stage_row["status"]) in {"rejected", "blocked", "failed", "skipped"}
            for stage_id, stage_row in stages.items()
        )
        cv_not_reached = (
            generation is None
            and analysis is None
            and cv_row is None
            and any(
                stage_id in {"enrichment", "screening", "shortlisting", "ranking"}
                and str(stage_row["status"]) in {"rejected", "blocked", "failed", "skipped"}
                for stage_id, stage_row in stages.items()
            )
        ) or (
            generation is not None
            and str(generation["status"]) == JobStageStatus.PENDING.value
            and (analysis is None or str(analysis["status"]) == JobStageStatus.PENDING.value)
            and cv_row is None
            and prior_stage_did_not_pass
        )
        review_required = result_status == JobStageStatus.REVIEW_REQUIRED.value or generation_status == "review_required"
        is_failed = result_status in {"failed", "rejected", "blocked"} or generation_status in {
            "generation_failed", "validation_failed", "persistence_failed",
        }
        if result_status in {"running", "queued", "cancelling"} or generation_status in {"running", "queued", "cancelling"}:
            category, bucket = "running", None
        elif result_status == "skipped":
            category, bucket = "skipped", None
        elif cv_not_reached:
            category, bucket = "skipped", None
        elif result_status == "pdf_failed" or generation_status == "pdf_failed":
            category, bucket = "pdf_failed", "passed"
        elif generation_status == "not_validated" or result_status == "not_validated":
            category = "not_validated"
            bucket = "passed" if job_id in usable_cv_job_ids or result_bucket is ResultBucket.PASSED else "rejected"
        elif review_required:
            category = "review_required"
            bucket = "passed" if job_id in usable_cv_job_ids or result_bucket is ResultBucket.PASSED else "rejected"
        elif is_failed:
            category, bucket = "failed", "rejected"
        elif pdf_status == "failed":
            category, bucket = "pdf_failed", "passed"
        elif result_status in {"generated", "accepted"} or generation_status == "generated" or job_id in usable_cv_job_ids:
            category, bucket = "accepted", "passed"
        elif result_status == "pending":
            category, bucket = "running", None
        elif selected is not None and str(selected["stage_id"]) == "cv-analysis":
            category = "analysis_only"
            bucket = "rejected" if result_bucket is ResultBucket.REJECTED else "passed"
        elif result_bucket is ResultBucket.PASSED or result_status == "passed":
            category, bucket = "accepted", "passed"
        elif result_bucket is ResultBucket.REJECTED:
            category, bucket = "failed", "rejected"
        else:
            category, bucket = "running", None
        outcomes[category] += 1
        if bucket in {"passed", "rejected"}:
            outcomes[bucket] += 1
    return outcomes


def _hydrate_run_job_ids(
    conn: sqlite3.Connection,
    run_id: str,
    run_job_ids: list[str],
    *,
    stage: str | None = None,
    selection_context: dict[str, Any] | None = None,
    legacy_draft_fallback: bool = False,
) -> list[dict[str, Any]]:
    if not run_job_ids:
        return []
    placeholders = ",".join("?" for _ in run_job_ids)
    selected_context = (
        selection_context
        if selection_context is not None and selection_context.get("run_id") == run_id and "jobs_by_id" in selection_context
        else None
    )
    jobs = (
        [selected_context["jobs_by_id"][job_id] for job_id in run_job_ids if job_id in selected_context["jobs_by_id"]]
        if selected_context is not None
        else conn.execute(
            f"SELECT * FROM run_jobs WHERE run_id=? AND run_job_id IN ({placeholders})",
            (run_id, *run_job_ids),
        ).fetchall()
    )
    bookmark_rows = conn.execute(
        f"SELECT * FROM bookmarks WHERE run_id=? AND run_job_id IN ({placeholders})",
        (run_id, *run_job_ids),
    ).fetchall()
    cv_rows = conn.execute(
        f"SELECT version_id, run_job_id, ordinal, generation_status, created_at, content_length, "
        f"content_checksum, quality_warnings_json, input_snapshot_json, pdf_status, pdf_error_code, pdf_error_message, "
        f"pdf_content_length, pdf_content_checksum, error_code FROM cv_versions "
        f"WHERE run_job_id IN ({placeholders}) ORDER BY run_job_id ASC, ordinal DESC, created_at DESC, version_id DESC",
        run_job_ids,
    ).fetchall()
    cv_rows_by_job: dict[str, list[sqlite3.Row]] = {}
    for cv_row in cv_rows:
        cv_rows_by_job.setdefault(str(cv_row["run_job_id"]), []).append(cv_row)
    source_snapshots_by_id = {
        str(row["run_job_id"]): json.loads(str(row["source_snapshot_json"]))
        for row in jobs
    }
    structured_by_identity = (
        selected_context["structured_by_identity"]
        if selected_context is not None
        else _run_structured_payloads_for_jobs(conn, run_id, jobs, source_snapshots_by_id)
    )
    usable_cv_job_ids = (
        selected_context["usable_cv_job_ids"]
        if selected_context is not None
        else {
            str(row["run_job_id"])
            for row in cv_rows
            if str(row["generation_status"] or "") in _USABLE_CV_GENERATION_STATUSES
            and int(row["content_length"] or 0) > 0
            and bool(row["content_checksum"])
        }
    )
    if selected_context is not None:
        results_by_job = {
            job_id: selected_context["results_by_job"].get(job_id, {})
            for job_id in run_job_ids
        }
    else:
        result_rows = conn.execute(
            f"SELECT r.* FROM run_job_stage_results r WHERE r.run_job_id IN ({placeholders})",
            run_job_ids,
        ).fetchall()
        results_by_job: dict[str, dict[str, sqlite3.Row]] = {}
        for result_row in result_rows:
            results_by_job.setdefault(str(result_row["run_job_id"]), {})[
                str(result_row["stage_id"])
            ] = result_row
    bookmarks = {str(row["run_job_id"]): dict(row) for row in bookmark_rows}
    if selected_context is not None:
        run_payload = selected_context["run_payload"]
        run_compatibility = selected_context.get("run_compatibility")
    else:
        run_compatibility = _read_job_projection_compatibility(conn, run_id)
        run_payload = _decode_json_or_none(
            run_compatibility.get("results_export_json")
            if isinstance(run_compatibility, dict)
            else None
        )
    configured_final_top_n = _resolve_configured_final_top_n(run_compatibility)
    export_by_identity = _identity_payload_index(
        run_payload.get("results", []) if isinstance(run_payload, dict) else []
    )
    projected: list[dict[str, Any]] = []
    jobs_by_id = {str(row["run_job_id"]): row for row in jobs}
    for run_job_id in run_job_ids:
        job_row = jobs_by_id.get(run_job_id)
        if job_row is None:
            continue
        job_results = results_by_job.get(run_job_id, {})
        selected_result = None
        selected_category = None
        selected_evidence: dict[str, Any] = {}
        current_stage_id = str(job_row["current_stage_id"] or "").strip()
        candidate_stage_ids = (
            [stage, "cv-analysis"]
            if stage == "cv-generation"
            else [stage]
            if stage not in {None, "all"}
            else ([current_stage_id] if current_stage_id else [])
            + [item.stage_id for item in reversed(PROTOTYPE_STAGES) if item.stage_id != current_stage_id]
        )
        for stage_id in candidate_stage_ids:
            result_row = job_results.get(stage_id)
            if result_row is None:
                continue
            evidence = _json_dict(result_row["evidence_json"])
            bucket = _job_result_bucket(str(result_row["status"]), run_job_id=run_job_id, evidence=evidence, usable_cv_job_ids=usable_cv_job_ids)
            selected_result, selected_evidence = result_row, evidence
            selected_category = "skipped" if str(result_row["status"]) == JobStageStatus.SKIPPED.value and bucket is None else bucket.value if bucket is not None else None
            break
        cv_state = _cv_publication_state_from_rows(
            conn,
            run_job_id,
            cv_rows_by_job.get(run_job_id, []),
            legacy_draft_fallback=(legacy_draft_fallback or (
                str(selected_result["status"] if selected_result is not None else "")
                == JobStageStatus.REVIEW_REQUIRED.value
            )),
        )
        skills = _normalise_job_skill_values(json.loads(str(job_row["skills_json"] or "[]")))
        source_snapshot = source_snapshots_by_id[run_job_id]
        job_identity = _run_job_identity(job_row, source_snapshot)
        canonical = _identity_payload_for_job(
            structured_by_identity,
            job_identity,
            allow_legacy_url_fallback=True,
        )
        export_row = _identity_payload_for_job(export_by_identity, job_identity)
        score_state = _ranking_score_state(
            job_results,
            source_snapshot,
            canonical,
            export_row,
        )
        skill_fields = _project_run_job_skills(skills, source_snapshot, canonical)
        job_fields = {key: job_row[key] for key in job_row.keys() if key not in _RUN_JOB_NON_EXPORT_FIELDS}
        actual_location = canonical.get("actual_location")
        canonical_location = canonical.get("location")
        if not canonical_location and isinstance(actual_location, dict):
            canonical_location = actual_location.get("raw_text") or ", ".join(str(actual_location.get(field_name)).strip() for field_name in ("city", "region", "country") if str(actual_location.get(field_name) or "").strip()) or None
        for field_name, value in {"company": _project_run_job_company(canonical, source_snapshot), "location": canonical_location, "work_mode": canonical.get("location_type"), "language": _language_display(canonical.get("language_requirements")), "seniority": canonical.get("seniority"), "role_family": canonical.get("job_family"), "domain": canonical.get("domain")}.items():
            if not job_fields.get(field_name) and value not in (None, "", [], {}):
                job_fields[field_name] = value
        bookmark = bookmarks.get(run_job_id)
        ranking_manual = _extract_run_job_ranking_and_manual_state(
            job_row=job_row,
            job_fields=job_fields,
            source_snapshot=source_snapshot,
            canonical=canonical,
            export_row=export_row,
            score_state=score_state,
            cv_state=cv_state,
            job_results=job_results,
            configured_final_top_n=configured_final_top_n,
        )
        projected.append({
            **job_fields,
            "current_cv_version_id": cv_state.get("current_cv_version_id"),
            "latest_cv_generation_status": cv_state.get("latest_cv_generation_status"),
            "latest_cv_attempt_status": cv_state.get("latest_cv_attempt_status"),
            "content_quality": cv_state.get("content_quality"),
            "pdf_status": cv_state.get("pdf_status"),
            "pdf_error_code": cv_state.get("pdf_error_code"),
            "pdf_error_message": cv_state.get("pdf_error_message"),
            "termination_reason": cv_state.get("termination_reason"),
            "termination_context": cv_state.get("termination_context"),
            "last_attempt_error": cv_state.get("last_attempt_error"),
            "source_snapshot": source_snapshot, **skill_fields,
            "ai_score": score_state["ai_score"],
            "score_status": score_state["score_status"],
            **_ranking_stage_projection(job_results, export_row, selected_evidence),
            "baseline_rank": ranking_manual["baseline_rank"],
            "final_rank": ranking_manual["final_rank"],
            "final_top_n": ranking_manual["final_top_n"],
            "outside_final_top_n": ranking_manual["outside_final_top_n"],
            "manual_cv_selection": ranking_manual["manual_cv_selection"],
            "stage_id": selected_result["stage_id"] if selected_result is not None else None,
            "status": selected_result["status"] if selected_result is not None else "pending",
            "outcome_code": selected_result["outcome_code"] if selected_result is not None else None,
            "reason_code": selected_result["reason_code"] if selected_result is not None else None,
            "evidence": selected_evidence, "result_bucket": selected_category,
            "recommendation": selected_evidence.get("recommendation"),
            "experience_evidence_summary": selected_evidence.get(
                "experience_evidence_summary"
            ) or {},
            "stage_summaries": [
                {"stage_id": stage_id, "status": job_results[stage_id]["status"] if stage_id in job_results else "pending"}
                for stage_id in (
                    [item.stage_id for item in PROTOTYPE_STAGES[:-1]]
                    + [stage_id for stage_id in HISTORICAL_STAGE_LABELS if stage_id in job_results]
                    + [PROTOTYPE_STAGES[-1].stage_id]
                )
            ],
            "bookmarked": bookmark is not None, "bookmark_id": bookmark["bookmark_id"] if bookmark else None,
            "capabilities": {
                "bookmark": True,
                "download_cv": bool(dict(cv_state.get("capabilities") or {}).get("download_md")),
                **dict(cv_state.get("capabilities") or {}),
                "regenerate_cv": bool(job_row["current_cv_version_id"]),
                "cv_generate": ranking_manual["can_manual_generate"],
                "review_cv": str(selected_result["status"] if selected_result is not None else "").strip() == "review_required",
            },
            "review_capability": {
                "available": str(selected_result["status"] if selected_result is not None else "").strip() == "review_required",
                "pending_count": 1 if str(selected_result["status"] if selected_result is not None else "").strip() == "review_required" else 0,
            },
        })
    return projected


def query_run_jobs(
    run_id: str,
    *,
    page: int = 1,
    page_size: int = 10,
    search: str = "",
    stage: str | None = None,
    result_bucket: str | None = None,
    sort: str = "score_desc",
    job_title_include: list[str] | None = None,
    job_title_exclude: list[str] | None = None,
) -> dict[str, Any]:
    if page_size not in {10, 20, 50}:
        raise ValueError("page_size must be 10, 20, or 50")
    page_number = max(1, int(page))
    database_path = Path(_local_sqlite_path())
    with _sqlite_connection(database_path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute("BEGIN")
        revision_row = conn.execute(
            "SELECT job_result_revision FROM pipeline_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        offset = (page_number - 1) * page_size
        selection_context: dict[str, Any] = {}
        page_ids, total_matching, totals = _select_run_job_ids(
            conn,
            run_id,
            stage=stage,
            result_bucket=result_bucket,
            search=search,
            sort=sort,
            job_title_include=job_title_include,
            job_title_exclude=job_title_exclude,
            selection_context=selection_context,
            limit=page_size,
            offset=offset,
        )
        rows = _hydrate_run_job_ids(
            conn,
            run_id,
            page_ids,
            stage=stage,
            selection_context=selection_context,
        )
    return {
        "items": rows,
        "total": total_matching,
        "cv_outcomes": totals["cv_outcomes"],
        "total_evaluated": totals["passed"] + totals["rejected"] + totals["skipped"],
        "passed": totals["passed"],
        "rejected": totals["rejected"],
        "skipped": totals["skipped"],
        "page": page_number,
        "page_size": page_size,
        "job_result_revision": int(revision_row[0] or 0) if revision_row is not None else 0,
    }


def lookup_cv_debug_job_identities(
    run_id: str, identities: list[tuple[str, str]],
) -> dict[tuple[str, str], dict[str, str]]:
    """Resolve legacy debug identity from normalized job rows, scoped to this run.

    If the record names a CV version, require that exact version to belong to the job.
    """
    requested = list(dict.fromkeys((job_id, version_id) for job_id, version_id in identities if job_id))
    if not requested:
        return {}
    path = Path(_local_sqlite_path())
    if not path.exists():
        return {}
    result: dict[tuple[str, str], dict[str, str]] = {}
    with _sqlite_connection(path, read_only=True) as conn:
        _require_control_plane_schema(conn)
        for start in range(0, len(requested), 400):
            batch = requested[start:start + 400]
            placeholders = ",".join("(?, ?)" for _ in batch)
            rows = conn.execute(
                f"WITH requested(job_id, version_id) AS (VALUES {placeholders}) "
                "SELECT requested.job_id, requested.version_id, j.source_url, j.title "
                "FROM requested JOIN run_jobs j ON j.run_job_id=requested.job_id AND j.run_id=? "
                "LEFT JOIN cv_versions v ON v.version_id=requested.version_id "
                "AND v.run_id=j.run_id AND v.run_job_id=j.run_job_id "
                "WHERE (requested.version_id='' OR (v.version_id IS NOT NULL AND "
                "(v.job_url IS NULL OR v.job_url='' OR v.job_url=j.source_url))) "
                "AND NOT EXISTS (SELECT 1 FROM run_jobs other WHERE other.run_id=j.run_id "
                "AND other.source_url=j.source_url AND other.run_job_id<>j.run_job_id)",
                (*[value for pair in batch for value in pair], run_id),
            )
            for job_id, version_id, url, title in rows:
                result[(str(job_id), str(version_id))] = {"job_url": str(url or ""), "job_title": str(title or "")}
    return result


def get_run_job(run_id: str, run_job_id: str) -> dict[str, Any] | None:
    with _sqlite_connection(Path(_local_sqlite_path()), read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        row = conn.execute(
            "SELECT 1 FROM run_jobs WHERE run_id=? AND run_job_id=?",
            (run_id, run_job_id),
        ).fetchone()
        # Bound the legacy draft-artifact inventory check to this single-job lookup.
        return _hydrate_run_job_ids(
            conn, run_id, [run_job_id], legacy_draft_fallback=True
        )[0] if row else None


_RUN_JOB_EXPORT_HYDRATION_BATCH_SIZE = 200


class _RunJobExportIterator(Iterator[dict[str, Any]]):
    def __init__(
        self,
        database_path: Path,
        run_id: str,
        *,
        stage: str,
        result_bucket: str,
        search: str,
        sort: str,
        job_title_include: list[str] | None,
        job_title_exclude: list[str] | None,
    ) -> None:
        self._connection_context = _sqlite_connection(database_path, read_only=True)
        self._connection = self._connection_context.__enter__()
        self._closed = False
        self._run_id = run_id
        self._stage = stage
        self._selected_ids: list[str] = []
        self._offset = 0
        self._batch_rows: list[dict[str, Any]] = []
        self._batch_index = 0
        try:
            self._connection.row_factory = sqlite3.Row
            _require_control_plane_schema(self._connection)
            self._connection.execute("BEGIN")
            self._selected_ids, _total_matching, _totals = _select_run_job_ids(
                self._connection,
                run_id,
                stage=stage,
                result_bucket=result_bucket,
                search=search,
                sort=sort,
                job_title_include=job_title_include,
                job_title_exclude=job_title_exclude,
            )
            if not self._selected_ids and self._connection.execute(
                "SELECT 1 FROM pipeline_runs WHERE run_id=?",
                (run_id,),
            ).fetchone() is None:
                raise RuntimeError(f"run not found: {run_id}")
        except BaseException:
            self.close()
            raise

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return self

    def __next__(self) -> dict[str, Any]:
        if self._closed:
            raise StopIteration
        try:
            while self._batch_index >= len(self._batch_rows):
                if self._offset >= len(self._selected_ids):
                    self.close()
                    raise StopIteration
                batch_ids = self._selected_ids[
                    self._offset:self._offset + _RUN_JOB_EXPORT_HYDRATION_BATCH_SIZE
                ]
                self._offset += len(batch_ids)
                rows_by_id = {
                    str(row.get("run_job_id") or ""): row
                    for row in _hydrate_run_job_ids(
                        self._connection,
                        self._run_id,
                        batch_ids,
                        stage=self._stage,
                    )
                }
                self._batch_rows = [
                    rows_by_id[run_job_id]
                    for run_job_id in batch_ids
                    if run_job_id in rows_by_id
                ]
                self._batch_index = 0
            row = self._batch_rows[self._batch_index]
            self._batch_index += 1
            return row
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._connection_context.__exit__(None, None, None)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def iter_run_jobs_for_export(
    run_id: str,
    *,
    stage: str = "all",
    result_bucket: str = "all",
    search: str = "",
    sort: str = "score_desc",
    job_title_include: list[str] | None = None,
    job_title_exclude: list[str] | None = None,
) -> Iterator[dict[str, Any]]:
    database_path = Path(_local_sqlite_path())
    return _RunJobExportIterator(
        database_path,
        run_id,
        stage=stage,
        result_bucket=result_bucket,
        search=search,
        sort=sort,
        job_title_include=job_title_include,
        job_title_exclude=job_title_exclude,
    )


def list_run_structured_jobs(
    run_id: str, *_args: Any, **_kwargs: Any
) -> list[dict[str, Any]]:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT j.run_job_id, j.source_url, j.title, j.source_snapshot_json,
                      CASE WHEN b.bookmark_id IS NULL THEN 0 ELSE 1 END AS bookmarked
               FROM run_jobs j
               LEFT JOIN bookmarks b ON b.run_job_id=j.run_job_id
               WHERE j.run_id=? ORDER BY j.title COLLATE NOCASE, j.run_job_id""",
            (run_id,),
        ).fetchall()
        structured_by_identity = _run_structured_payloads(conn, run_id)

    result: list[dict[str, Any]] = []
    for row in rows:
        source_snapshot = json.loads(str(row["source_snapshot_json"] or "{}"))
        payload = _identity_payload_for_job(
            structured_by_identity,
            _run_job_identity(row, source_snapshot),
            allow_legacy_url_fallback=True,
        )
        result.append(
            {
                **(payload or source_snapshot),
                "run_job_id": row["run_job_id"],
                "bookmarked": bool(row["bookmarked"]),
            }
        )
    return result


_CV_VERSION_PROJECTION_COLUMNS = (
    "version_id, run_job_id, parent_cv_version_id, ordinal, generation_status, "
    "created_at, started_at, finished_at, duration_ms, generator_id, model_id, "
    "prompt_id, schema_id, source_profile_revision, source_settings_revision, "
    "input_snapshot_json, input_checksum, filename, media_type, content_length, "
    "content_checksum, storage_path, error_code, error_message, action_id, "
    "idempotency_key, run_id, job_url, fit_classification, generated_at, "
    "cv_generation_model, cv_prompt_version, cv_schema_version, cv_structured_json, "
    "cv_markdown, cv_generation_input_fingerprint, cv_generation_reuse_status, "
    "quality_warnings_json, pdf_status, pdf_error_code, pdf_error_message, "
    "submission_clearance, pdf_filename, pdf_media_type, pdf_content_length, "
    "pdf_content_checksum, pdf_content_blob"
)
_CV_EVALUATION_PROJECTION_COLUMNS = (
    "cv_evaluation_id, cv_version_id, status, fit_classification, score, reason, "
    "evidence_json, evaluator_id, model_id, prompt_id, schema_id, started_at, "
    "finished_at, error_code, error_message, retry_count, next_retry_at, is_current"
)
_CV_REVIEW_EVENT_PROJECTION_COLUMNS = (
    "review_event_id, cv_version_id, cv_evaluation_id, from_state, to_state, actor, "
    "note, action_id, idempotency_key, created_at"
)


def _cv_projection(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    evaluation_row: sqlite3.Row | None = None,
    review_row: sqlite3.Row | None = None,
    load_related: bool = True,
) -> dict[str, Any]:
    if load_related and evaluation_row is None:
        evaluation_row = conn.execute(
            f"""SELECT {_CV_EVALUATION_PROJECTION_COLUMNS} FROM cv_evaluations
               WHERE cv_version_id=? AND is_current=1 LIMIT 1""",
            (row["version_id"],),
        ).fetchone()
    if load_related and review_row is None:
        review_row = conn.execute(
            f"""SELECT {_CV_REVIEW_EVENT_PROJECTION_COLUMNS} FROM cv_review_events WHERE cv_version_id=?
               ORDER BY created_at DESC, review_event_id DESC LIMIT 1""",
            (row["version_id"],),
        ).fetchone()
    item = dict(row)
    pdf_artifact_bytes = item.get("pdf_content_blob")
    item.pop("content_blob", None)
    item.pop("pdf_content_blob", None)
    item["cv_structured"] = _decode_json_or_none(item.get("cv_structured_json"))
    raw_quality_warnings = _decode_json_or_none(item.get("quality_warnings_json"))
    quality_warnings = build_final_cv_evidence_envelope(
        artifact_version_id=item.get("version_id"),
        content_checksum=item.get("content_checksum"),
        stored_artifact_version_id=(raw_quality_warnings or {}).get("artifact_version_id")
        if isinstance(raw_quality_warnings, dict)
        else None,
        stored_content_checksum=(raw_quality_warnings or {}).get("content_checksum")
        if isinstance(raw_quality_warnings, dict)
        else None,
        run_job_id=item.get("run_job_id"),
        trace_id=(raw_quality_warnings or {}).get("trace_id") if isinstance(raw_quality_warnings, dict) else None,
        render_acceptance=(raw_quality_warnings or {}).get("render_proof")
        if isinstance(raw_quality_warnings, dict) and isinstance(raw_quality_warnings.get("render_proof"), dict)
        else (raw_quality_warnings or {}).get("render_acceptance")
        if isinstance(raw_quality_warnings, dict)
        else None,
        artifact_bytes=bytes(pdf_artifact_bytes) if pdf_artifact_bytes is not None else None,
        expected_renderer_identity=(raw_quality_warnings or {}).get("renderer_identity")
        if isinstance(raw_quality_warnings, dict)
        and isinstance(raw_quality_warnings.get("renderer_identity"), dict)
        else None,
        trim_count=(raw_quality_warnings or {}).get("trim_count", 0)
        if isinstance(raw_quality_warnings, dict)
        else 0,
        outcome=(raw_quality_warnings or {}).get("outcome")
        if isinstance(raw_quality_warnings, dict)
        else None,
        warnings=(raw_quality_warnings or {}).get("warnings")
        if isinstance(raw_quality_warnings, dict)
        else None,
    )
    if isinstance(raw_quality_warnings, dict):
        for field in (
            "termination_reason",
            "termination_context",
            "verdict",
            "revision_count",
            "revision_budget",
            "manual_selection",
            "application_requirements",
            "application_informational_warnings",
            "application_requirement_assessments",
            "last_attempt_failure",
        ):
            if raw_quality_warnings.get(field) is not None:
                quality_warnings[field] = raw_quality_warnings[field]
    item["quality_warnings"] = quality_warnings
    input_snapshot_decoded = _decode_json_or_none(item.get("input_snapshot_json"))
    manual_selection = (
        raw_quality_warnings.get("manual_selection")
        if isinstance(raw_quality_warnings, dict) and isinstance(raw_quality_warnings.get("manual_selection"), dict)
        else input_snapshot_decoded.get("manual_selection")
        if isinstance(input_snapshot_decoded, dict) and isinstance(input_snapshot_decoded.get("manual_selection"), dict)
        else None
    )
    if manual_selection is not None:
        item["manual_selection"] = dict(manual_selection)
    evidence_state = (
        str(quality_warnings.get("evidence_state") or "missing")
        if isinstance(quality_warnings, dict)
        else "missing"
    )
    native_status = str(item.get("generation_status") or "")
    item["outcome_status"] = (
        "generated"
        if native_status == "generated"
        else "failed"
        if native_status in {"validation_failed", "generation_failed", "pdf_failed", "persistence_failed"}
        else "pending"
        if native_status in {"pending", "running"}
        else "review_required"
        if native_status == "review_required"
        else "not_validated"
        if native_status == "not_validated"
        else "missing"
    )
    item["failure_code"] = item.get("error_code") if item["outcome_status"] == "failed" else None
    item["evidence_state"] = evidence_state
    item["evaluation"] = dict(evaluation_row) if evaluation_row is not None else None
    item["review_state"] = str(review_row["to_state"]) if review_row is not None else "none"
    item["pdf_status"] = str(item.get("pdf_status") or "pending")
    item["submission_clearance"] = (
        "eligible"
        if (
            native_status == "generated"
            and item["review_state"] in {"none", "approved"}
        )
        else "blocked"
    )
    item["capabilities"] = {
        "download": (
            item.get("generation_status") in _USABLE_CV_GENERATION_STATUSES
            and item.get("content_checksum") is not None
            and item.get("content_length") is not None
        ),
        "preview": (
            item.get("generation_status") in _USABLE_CV_GENERATION_STATUSES
            and item.get("content_checksum") is not None
            and item.get("content_length") is not None
            and str(item.get("media_type") or "").split(";", 1)[0].lower()
            in {"text/markdown", "text/plain"}
        ),
        "regenerate": bool(item.get("run_job_id")),
    }
    return item


def _cv_pdf_metadata_available(
    row: sqlite3.Row,
    *,
    raw_quality_warnings: Any,
) -> bool:
    if str(row["pdf_status"] or "").strip().lower() == "failed":
        return False
    pdf_length = int(row["pdf_content_length"] or 0)
    pdf_checksum = str(row["pdf_content_checksum"] or "").strip().lower()
    if pdf_length <= 0 or not pdf_checksum:
        return False
    envelope = build_final_cv_evidence_envelope(
        artifact_version_id=row["version_id"],
        content_checksum=row["content_checksum"],
        stored_artifact_version_id=raw_quality_warnings.get("artifact_version_id")
        if isinstance(raw_quality_warnings, dict)
        else None,
        stored_content_checksum=raw_quality_warnings.get("content_checksum")
        if isinstance(raw_quality_warnings, dict)
        else None,
        run_job_id=row["run_job_id"] if "run_job_id" in row.keys() else None,
        trace_id=raw_quality_warnings.get("trace_id") if isinstance(raw_quality_warnings, dict) else None,
        render_acceptance=raw_quality_warnings.get("render_proof")
        if isinstance(raw_quality_warnings, dict) and isinstance(raw_quality_warnings.get("render_proof"), dict)
        else raw_quality_warnings.get("render_acceptance")
        if isinstance(raw_quality_warnings, dict)
        else None,
        artifact_bytes=None,
        expected_renderer_identity=raw_quality_warnings.get("renderer_identity")
        if isinstance(raw_quality_warnings, dict)
        and isinstance(raw_quality_warnings.get("renderer_identity"), dict)
        else None,
        trim_count=raw_quality_warnings.get("trim_count", 0)
        if isinstance(raw_quality_warnings, dict)
        else 0,
        outcome=raw_quality_warnings.get("outcome") if isinstance(raw_quality_warnings, dict) else None,
        warnings=raw_quality_warnings.get("warnings") if isinstance(raw_quality_warnings, dict) else None,
    )
    render_proof = envelope.get("render_proof")
    proof_byte_length = render_proof.get("artifact_byte_length") if isinstance(render_proof, dict) else None
    return (
        envelope.get("evidence_state") != "missing"
        and envelope.get("render_proof_rejection_reason") == "missing_pdf_bytes"
        and pdf_checksum == str(envelope.get("artifact_checksum") or "").strip().lower()
        and proof_byte_length in (None, pdf_length)
    )


def _cv_publication_state_from_rows(
    conn: sqlite3.Connection,
    run_job_id: str,
    rows: list[sqlite3.Row],
    *,
    legacy_draft_fallback: bool = False,
) -> dict[str, Any]:
    latest_status = str(rows[0]["generation_status"] or "") if rows else None
    has_archive_artifact = any(
        (int(row["content_length"] or 0) > 0 and bool(row["content_checksum"]))
        or (int(row["pdf_content_length"] or 0) > 0 and bool(row["pdf_content_checksum"]))
        for row in rows
    )
    selected_version_id = None
    selected_status = latest_status
    selected_pdf_valid = False
    selected_pdf_status = None
    selected_pdf_error_code = None
    selected_pdf_error_message = None
    selected_quality: dict[str, Any] = {}
    for row in rows:
        status = str(row["generation_status"] or "")
        md_available = (
            status in _USABLE_CV_GENERATION_STATUSES
            and int(row["content_length"] or 0) > 0
            and bool(row["content_checksum"])
        )
        if md_available:
            quality = _decode_json_or_none(row["quality_warnings_json"])
            selected_version_id = str(row["version_id"])
            selected_status = status
            selected_pdf_valid = _cv_pdf_metadata_available(row, raw_quality_warnings=quality)
            selected_pdf_status = str(row["pdf_status"] or "pending")
            selected_pdf_error_code = row["pdf_error_code"]
            selected_pdf_error_message = row["pdf_error_message"]
            selected_quality = quality if isinstance(quality, dict) else {}
            break
    if not rows and legacy_draft_fallback:
        run_row = conn.execute(
            "SELECT run_id FROM run_jobs WHERE run_job_id=?", (run_job_id,)
        ).fetchone()
    else:
        run_row = None
    termination_context = selected_quality.get("termination_context")
    termination_reason = selected_quality.get("termination_reason")
    latest_attempt_error = None
    latest_attempt_status = latest_status
    if rows and selected_version_id == str(rows[0]["version_id"]):
        retained_attempt = selected_quality.get("last_attempt_failure")
        if isinstance(retained_attempt, dict) and retained_attempt.get("status") == "generation_failed":
            latest_attempt_status = "generation_failed"
            latest_attempt_error = str(retained_attempt.get("code") or "later_attempt_failed_preserved_previous")
    if (
        selected_version_id
        and rows
        and str(rows[0]["version_id"]) != selected_version_id
        and latest_status in {"generation_failed", "validation_failed", "persistence_failed"}
    ):
        latest_attempt_error = str(rows[0]["error_code"] or "later_attempt_failed_preserved_previous")
    if run_row is not None:
        artifact_root = Path("artifacts").resolve()
        job_artifact_root = (
            artifact_root / f"live_run_{run_row[0]}" / "cv" / run_job_id
        )
        try:
            has_archive_artifact = has_archive_artifact or bool(
                read_cv_workflow_draft_artifacts(artifact_root, job_artifact_root)
            )
        except (OSError, ValueError):
            pass
    latest_manual_selection = None
    if rows:
        latest_quality = _decode_json_or_none(rows[0]["quality_warnings_json"])
        latest_snapshot = _decode_json_or_none(rows[0]["input_snapshot_json"])
        if isinstance(latest_quality, dict) and isinstance(latest_quality.get("manual_selection"), dict):
            latest_manual_selection = dict(latest_quality["manual_selection"])
        elif isinstance(latest_snapshot, dict) and isinstance(latest_snapshot.get("manual_selection"), dict):
            latest_manual_selection = dict(latest_snapshot["manual_selection"])
    return {
        "current_cv_version_id": selected_version_id,
        "latest_cv_generation_status": latest_status,
        "latest_cv_attempt_status": latest_attempt_status,
        "content_quality": {
            "generated": "validated",
            "pdf_failed": "validated",
            "review_required": "review_required",
            "not_validated": "not_validated",
        }.get(str(selected_status or "")),
        "pdf_status": selected_pdf_status,
        "pdf_error_code": selected_pdf_error_code,
        "pdf_error_message": selected_pdf_error_message,
        "termination_reason": termination_reason,
        "termination_context": termination_context,
        "last_attempt_error": latest_attempt_error,
        "manual_selection": (
            dict(selected_quality["manual_selection"])
            if isinstance(selected_quality.get("manual_selection"), dict)
            else latest_manual_selection
        ),
        "capabilities": {
            "download_md": selected_version_id is not None,
            "download_pdf": selected_pdf_valid,
            "retry_pdf": selected_version_id is not None and not selected_pdf_valid,
            "download_zip": has_archive_artifact,
        },
    }


def _cv_publication_state(
    conn: sqlite3.Connection,
    run_job_id: str,
    *,
    legacy_draft_fallback: bool = False,
) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT version_id, run_job_id, ordinal, generation_status, created_at, content_length, "
        "content_checksum, quality_warnings_json, input_snapshot_json, pdf_status, pdf_error_code, pdf_error_message, "
        "pdf_content_length, pdf_content_checksum, error_code FROM cv_versions "
        "WHERE run_job_id=? ORDER BY ordinal DESC, created_at DESC, version_id DESC",
        (run_job_id,),
    ).fetchall()
    return _cv_publication_state_from_rows(
        conn,
        run_job_id,
        rows,
        legacy_draft_fallback=legacy_draft_fallback,
    )


def _batch_cv_projections(
    conn: sqlite3.Connection,
    rows: list[sqlite3.Row],
) -> list[dict[str, Any]]:
    if not rows:
        return []
    version_ids = [str(row["version_id"]) for row in rows]
    placeholders = ",".join("?" for _ in version_ids)
    evaluations = {
        str(row["cv_version_id"]): row
        for row in conn.execute(
            f"""SELECT cv_evaluation_id, cv_version_id, status, fit_classification,
                       score, reason, evidence_json, evaluator_id, model_id, prompt_id,
                       schema_id, started_at, finished_at, error_code, error_message,
                       retry_count, next_retry_at, is_current
                FROM cv_evaluations
                WHERE is_current=1 AND cv_version_id IN ({placeholders})""",
            version_ids,
        ).fetchall()
    }
    reviews: dict[str, sqlite3.Row] = {}
    for review in conn.execute(
        f"""SELECT review_event_id, cv_version_id, cv_evaluation_id, from_state,
                   to_state, actor, note, action_id, idempotency_key, created_at
            FROM cv_review_events
            WHERE cv_version_id IN ({placeholders})
            ORDER BY created_at DESC, review_event_id DESC""",
        version_ids,
    ).fetchall():
        reviews.setdefault(str(review["cv_version_id"]), review)
    return [
        _cv_projection(
            conn,
            row,
            evaluation_row=evaluations.get(str(row["version_id"])),
            review_row=reviews.get(str(row["version_id"])),
            load_related=False,
        )
        for row in rows
    ]


def _quarantine_json(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


_ARTIFACT_METADATA_LIMIT = 4096
_ARTIFACT_VALIDATION_KEYS = {
    "valid", "missing_sections", "failed_rule_ids", "first_failing_section_key",
    "status", "quality_flags", "markdown_quality_review_flags", "diagnostic_code",
    "validation_execution_failed", "attempt_type", "retry_reason", "validation_outcome",
}
_ARTIFACT_RENDER_KEYS = {
    "render_status", "result_phase", "renderer_status", "page_count", "page_fit_status", "page_geometry",
    "native_page_geometry", "artifact_checksum", "artifact_content_sha256", "content_sha256",
    "artifact_byte_length", "template_sha256", "render_config_fingerprint",
    "renderer_contract_version", "renderer_strategy", "renderer_path", "converter_revision",
    "stylesheet_revision", "artifact_id", "artifact_pdf_id", "artifact_markdown_id",
    "diagnostic_code", "error_code", "render_proof_status", "render_proof_rejection_reason",
    "source_markdown_artifact_id", "source_markdown_checksum",
    "reference_layout_status", "reference_pdf_sha256", "reference_layout_fingerprint",
    "external_release_status", "expected_text_status", "record_visibility_status",
    "prose_visibility_status",
    "source_markdown_artifact_id", "source_markdown_checksum",
}


def _bounded_artifact_metadata(value: Any, *, allowed_keys: set[str] | None = None) -> Any:
    if value is None:
        return None
    if isinstance(value, dict):
        output: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if allowed_keys is not None and name not in allowed_keys:
                continue
            if name.lower() in {"prompt", "messages", "api_key", "authorization", "content", "markdown", "structured_cv", "payload", "exception", "error_message"}:
                continue
            clean = _bounded_artifact_metadata(item)
            if clean is not None:
                output[name] = clean
        return output
    if isinstance(value, (list, tuple)):
        return [_bounded_artifact_metadata(item) for item in list(value)[:32]]
    if isinstance(value, (str, int, float, bool)):
        return value if not isinstance(value, str) else value[:256]
    return str(type(value).__name__)


def _artifact_metadata_json(value: Any, *, allowed_keys: set[str] | None = None) -> str:
    clean = _bounded_artifact_metadata(value, allowed_keys=allowed_keys)
    encoded = _quarantine_json(clean)
    if len(encoded) <= _ARTIFACT_METADATA_LIMIT:
        return encoded
    return _quarantine_json({"truncated": True})


def insert_cv_generation_artifact(row: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
    artifact_id = str(row.get("artifact_id") or uuid.uuid4()).strip()
    attempt_id = str(row.get("attempt_id") or "").strip()
    if not attempt_id: raise ValueError("attempt_id is required")
    artifact_type = str(row.get("artifact_type") or "").strip().lower()
    if artifact_type not in {"markdown", "pdf"}: raise ValueError("artifact_type is invalid")
    attempt_kind = str(row.get("attempt_kind") or "").strip().lower()
    if attempt_kind not in {"initial", "repair", "merge", "regeneration", "trim"}: raise ValueError("attempt_kind is invalid")
    status = str(row.get("artifact_status") or "produced").strip().lower()
    if status not in {"produced", "invalid", "failed", "unavailable"}: raise ValueError("artifact_status is invalid")
    attempt_number = int(row.get("attempt_number") or 1)
    if attempt_number < 1: raise ValueError("attempt_number is invalid")
    path_value = str(row.get("artifact_path") or "").strip() or None
    if status in {"produced", "invalid"} and not path_value: raise ValueError("artifact_path is required for produced artifacts")
    idempotency_key = str(row.get("idempotency_key") or "").strip()
    if not idempotency_key: raise ValueError("idempotency_key is required")
    diagnostics = row.get("diagnostics") if row.get("diagnostics") is not None else []
    validation = row.get("validation")
    raw_render = row.get("render")
    render = _sanitized_render_acceptance(raw_render) if isinstance(raw_render, dict) else raw_render
    created_at = str(row.get("created_at") or datetime.datetime.now(datetime.timezone.utc).isoformat())
    payload = {
        "artifact_id": artifact_id, "run_id": str(row.get("run_id") or "").strip() or None,
        "run_job_id": str(row.get("run_job_id") or "").strip() or None,
        "job_url": str(row.get("job_url") or "").strip() or None, "attempt_id": attempt_id,
        "attempt_number": attempt_number, "attempt_kind": attempt_kind,
        "parent_artifact_id": str(row.get("parent_artifact_id") or "").strip() or None,
        "artifact_type": artifact_type, "artifact_status": status, "artifact_path": path_value,
        "byte_length": int(row["byte_length"]) if row.get("byte_length") is not None else None,
        "content_checksum": str(row.get("content_checksum") or "").strip() or None,
        "validation": validation, "render": render, "diagnostics": diagnostics,
        "provider_id": str(row.get("provider_id") or "").strip() or None,
        "model": str(row.get("model") or "").strip() or None,
        "input_fingerprint": str(row.get("input_fingerprint") or "").strip() or None,
        "idempotency_key": idempotency_key, "created_at": created_at,
    }
    db_path = Path(_kwargs.get("database_path") or _local_sqlite_path())
    with _sqlite_connection(db_path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        existing = conn.execute("SELECT * FROM cv_generation_artifacts WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
        if existing is not None:
            existing_payload = _decode_cv_generation_artifact_row(existing)
            comparable = ("run_id", "run_job_id", "attempt_id", "attempt_number", "attempt_kind", "parent_artifact_id", "artifact_type", "artifact_path", "byte_length", "content_checksum")
            if any(existing_payload.get(key) != payload.get(key) for key in comparable):
                raise ValueError("cv_generation_artifact_conflict")
            status_rank = {"produced": 0, "unavailable": 1, "invalid": 2, "failed": 3}
            existing_status = str(existing_payload.get("artifact_status") or "produced")
            merged_status = max((existing_status, payload["artifact_status"]), key=lambda item: status_rank.get(item, 0))
            merged_validation = existing_payload.get("validation")
            if validation is not None:
                merged_validation = {**(merged_validation or {}), **dict(validation)} if isinstance(validation, dict) else validation
            merged_render = existing_payload.get("render")
            if render is not None:
                merged_render = {**(merged_render or {}), **dict(render)} if isinstance(render, dict) else render
            merged_diagnostics = []
            for item in [*(existing_payload.get("diagnostics") or []), *(diagnostics or [])]:
                if item not in merged_diagnostics:
                    merged_diagnostics.append(item)
            if validation is not None or render is not None or diagnostics or merged_status != existing_status:
                conn.execute(
                    "UPDATE cv_generation_artifacts SET validation_json = ?, render_json = ?, diagnostics_json = ?, artifact_status = ? WHERE idempotency_key = ?",
                    (_artifact_metadata_json(merged_validation, allowed_keys=_ARTIFACT_VALIDATION_KEYS), _artifact_metadata_json(merged_render, allowed_keys=_ARTIFACT_RENDER_KEYS), _artifact_metadata_json(merged_diagnostics), merged_status, idempotency_key),
                )
                conn.commit()
                existing = conn.execute("SELECT * FROM cv_generation_artifacts WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            return _decode_cv_generation_artifact_row(existing)
        conn.execute("""INSERT OR IGNORE INTO cv_generation_artifacts (artifact_id, run_id, run_job_id, job_url, attempt_id, attempt_number, attempt_kind, parent_artifact_id, artifact_type, artifact_status, artifact_path, byte_length, content_checksum, validation_json, render_json, diagnostics_json, provider_id, model, input_fingerprint, idempotency_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (payload["artifact_id"], payload["run_id"], payload["run_job_id"], payload["job_url"], payload["attempt_id"], payload["attempt_number"], payload["attempt_kind"], payload["parent_artifact_id"], payload["artifact_type"], payload["artifact_status"], payload["artifact_path"], payload["byte_length"], payload["content_checksum"], _artifact_metadata_json(validation, allowed_keys=_ARTIFACT_VALIDATION_KEYS), _artifact_metadata_json(render, allowed_keys=_ARTIFACT_RENDER_KEYS), _artifact_metadata_json(diagnostics), payload["provider_id"], payload["model"], payload["input_fingerprint"], payload["idempotency_key"], payload["created_at"]))
        conn.commit()
        stored = conn.execute("SELECT * FROM cv_generation_artifacts WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
    return _decode_cv_generation_artifact_row(stored)

def _decode_cv_generation_artifact_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    get = row.get if isinstance(row, dict) else row.__getitem__
    return {"artifact_id": get("artifact_id"), "run_id": get("run_id"), "run_job_id": get("run_job_id"), "job_url": get("job_url"), "attempt_id": get("attempt_id"), "attempt_number": int(get("attempt_number")), "attempt_kind": get("attempt_kind"), "parent_artifact_id": get("parent_artifact_id"), "artifact_type": get("artifact_type"), "artifact_status": get("artifact_status"), "artifact_path": get("artifact_path"), "byte_length": get("byte_length"), "content_checksum": get("content_checksum"), "validation": _decode_json_or_none(get("validation_json")), "render": _decode_json_or_none(get("render_json")), "diagnostics": _decode_json_or_none(get("diagnostics_json")) or [], "provider_id": get("provider_id") if "provider_id" in row.keys() else None, "model": get("model") if "model" in row.keys() else None, "input_fingerprint": get("input_fingerprint") if "input_fingerprint" in row.keys() else None, "idempotency_key": get("idempotency_key"), "created_at": get("created_at")}

def get_cv_generation_artifact(artifact_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
    db_path = Path(_kwargs.get("database_path") or _local_sqlite_path())
    with _sqlite_connection(db_path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        row = conn.execute("SELECT * FROM cv_generation_artifacts WHERE artifact_id = ?", (str(artifact_id),)).fetchone()
    return _decode_cv_generation_artifact_row(row) if row is not None else None

def list_cv_generation_artifacts(run_id: str | None = None, run_job_id: str | None = None, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
    db_path = Path(_kwargs.get("database_path") or _local_sqlite_path())
    with _sqlite_connection(db_path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        clauses, params = [], []
        if run_id: clauses.append("run_id = ?"); params.append(str(run_id))
        if run_job_id: clauses.append("run_job_id = ?"); params.append(str(run_job_id))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = conn.execute("SELECT * FROM cv_generation_artifacts" + where + " ORDER BY created_at, artifact_id", params).fetchall()
    return [_decode_cv_generation_artifact_row(row) for row in rows]

def insert_cv_generation_provider_output(row: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
    output = row.get("provider_output")
    attempt_id = str(row.get("attempt_id") or "").strip()
    required = ("output_schema", "content_plan_fingerprint", "semantic_fingerprint")
    if not attempt_id or not isinstance(output, dict) or any(not str(row.get(key) or "").strip() for key in required):
        raise ValueError("provider_output_identity_invalid")
    output_json = _quarantine_json(output)
    checksum = hashlib.sha256(output_json.encode("utf-8")).hexdigest()
    payload = {
        "attempt_id": attempt_id,
        "run_id": row.get("run_id"),
        "run_job_id": row.get("run_job_id"),
        "output_schema": str(row["output_schema"]),
        "content_plan_fingerprint": str(row["content_plan_fingerprint"]),
        "semantic_fingerprint": str(row["semantic_fingerprint"]),
        "content_checksum": checksum,
        "provider_output_json": output_json,
        "lineage_json": _quarantine_json(row.get("lineage") or {}),
        "created_at": str(row.get("created_at") or datetime.datetime.now(datetime.timezone.utc).isoformat()),
    }
    db_path = Path(_kwargs.get("database_path") or _local_sqlite_path())
    with _sqlite_connection(db_path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute(
            """INSERT OR IGNORE INTO cv_generation_provider_outputs
            (attempt_id, run_id, run_job_id, output_schema, content_plan_fingerprint,
             semantic_fingerprint, content_checksum, provider_output_json, lineage_json, created_at)
            VALUES (:attempt_id, :run_id, :run_job_id, :output_schema, :content_plan_fingerprint,
             :semantic_fingerprint, :content_checksum, :provider_output_json, :lineage_json, :created_at)""",
            payload,
        )
        conn.commit()
        stored = conn.execute(
            "SELECT * FROM cv_generation_provider_outputs WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
    result = _decode_cv_generation_provider_output(stored)
    if any(result.get(key) != payload.get(key) for key in (
        "run_id", "run_job_id", "content_checksum", "output_schema",
        "semantic_fingerprint", "content_plan_fingerprint",
    )):
        raise ValueError("cv_generation_provider_output_conflict")
    if result.get("lineage") != _decode_json_or_none(payload["lineage_json"]):
        raise ValueError("cv_generation_provider_output_conflict")
    return result

def _decode_cv_generation_provider_output(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    get = row.get if isinstance(row, dict) else row.__getitem__
    raw_output = str(get("provider_output_json"))
    if hashlib.sha256(raw_output.encode("utf-8")).hexdigest() != str(get("content_checksum")):
        raise ValueError("cv_generation_provider_output_checksum_mismatch")
    provider_output = _decode_json_or_none(raw_output)
    if not isinstance(provider_output, dict):
        raise ValueError("cv_generation_provider_output_invalid")
    return {
        "attempt_id": get("attempt_id"), "run_id": get("run_id"), "run_job_id": get("run_job_id"),
        "output_schema": get("output_schema"), "content_plan_fingerprint": get("content_plan_fingerprint"),
        "semantic_fingerprint": get("semantic_fingerprint"), "content_checksum": get("content_checksum"),
        "provider_output": provider_output,
        "lineage": _decode_json_or_none(get("lineage_json")) or {}, "created_at": get("created_at"),
    }

def get_cv_generation_provider_output(attempt_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
    db_path = Path(_kwargs.get("database_path") or _local_sqlite_path())
    with _sqlite_connection(db_path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        row = conn.execute("SELECT * FROM cv_generation_provider_outputs WHERE attempt_id = ?", (str(attempt_id),)).fetchone()
    return _decode_cv_generation_provider_output(row) if row is not None else None

def find_cv_generation_provider_output(semantic_fingerprint: str, *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
    fingerprint = str(semantic_fingerprint or "").strip()
    if not fingerprint:
        return None
    db_path = Path(_kwargs.get("database_path") or _local_sqlite_path())
    with _sqlite_connection(db_path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        rows = conn.execute(
            "SELECT * FROM cv_generation_provider_outputs WHERE semantic_fingerprint = ? ORDER BY created_at DESC",
            (fingerprint,),
        ).fetchall()
    corrupt = False
    for row in rows:
        try:
            return _decode_cv_generation_provider_output(row)
        except (TypeError, ValueError, json.JSONDecodeError):
            corrupt = True
    if corrupt:
        raise ValueError("cv_generation_provider_output_corrupt")
    return None

def insert_cv_validation_quarantine(row: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise TypeError("quarantine row must be a mapping")
    quarantine_id = str(row.get("quarantine_id") or row.get("id") or uuid.uuid4().hex).strip()
    structured = row.get("structured_cv", row.get("structured_cv_final"))
    markdown = row.get("markdown", row.get("markdown_final"))
    availability = str(row.get("availability") or ("complete" if structured is not None and markdown is not None else "partial" if structured is not None or markdown is not None else "unavailable")).strip().lower()
    if availability not in {"complete", "partial", "unavailable"}:
        raise ValueError("invalid quarantine availability")
    if availability == "complete" and (structured is None or markdown is None):
        raise ValueError("complete quarantine requires both draft representations")
    if availability == "partial" and structured is None and markdown is None:
        raise ValueError("partial quarantine requires an available draft")
    idempotency_key = str(row.get("idempotency_key") or f"{row.get('run_id','')}:{row.get('attempt_id','')}:{quarantine_id}").strip()
    created_at = str(row.get("created_at") or datetime.datetime.now(datetime.timezone.utc).isoformat())
    payload = {
        "quarantine_id": quarantine_id, "run_id": row.get("run_id"), "job_url": row.get("job_url"),
        "attempt_id": row.get("attempt_id"), "version_id": row.get("version_id"), "parent_version_id": row.get("parent_version_id"),
        "availability": availability, "structured_cv": structured, "markdown": markdown,
        "validation": row.get("validation", row.get("validation_snapshot")),
        "diagnostics": row.get("diagnostics") or ([row.get("diagnostic")] if row.get("diagnostic") else []),
        "fingerprints": row.get("fingerprints") or {}, "trace_ref": row.get("trace_ref"),
        "checksums": row.get("checksums") or {}, "idempotency_key": idempotency_key, "created_at": created_at,
    }
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        _require_control_plane_schema(conn)
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            INSERT OR IGNORE INTO cv_validation_quarantine (
                quarantine_id, run_id, job_url, attempt_id, version_id, parent_version_id,
                availability, structured_cv_json, markdown_text, validation_json,
                diagnostics_json, fingerprints_json, trace_ref, checksums_json,
                idempotency_key, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                quarantine_id, row.get("run_id"), row.get("job_url"), row.get("attempt_id"),
                row.get("version_id"), row.get("parent_version_id"), availability,
                json.dumps(structured, ensure_ascii=False, sort_keys=True) if structured is not None else None,
                markdown, _quarantine_json(payload["validation"]), _quarantine_json(payload["diagnostics"]),
                _quarantine_json(payload["fingerprints"]), row.get("trace_ref"),
                _quarantine_json(payload["checksums"]), idempotency_key, created_at,
            ),
        )
        conn.commit()
        stored = conn.execute(
            "SELECT * FROM cv_validation_quarantine WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
    return _decode_cv_validation_quarantine_row(stored)


def _decode_cv_validation_quarantine_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    get = row.get if isinstance(row, dict) else row.__getitem__
    return {"quarantine_id": get("quarantine_id"), "run_id": get("run_id"), "job_url": get("job_url"), "attempt_id": get("attempt_id"), "version_id": get("version_id"), "parent_version_id": get("parent_version_id"), "availability": get("availability"), "structured_cv": json.loads(get("structured_cv_json")) if get("structured_cv_json") else None, "markdown": get("markdown_text"), "validation": _decode_json_or_none(get("validation_json")), "diagnostics": _decode_json_or_none(get("diagnostics_json")) or [], "fingerprints": _decode_json_or_none(get("fingerprints_json")) or {}, "trace_ref": get("trace_ref"), "checksums": _decode_json_or_none(get("checksums_json")) or {}, "idempotency_key": get("idempotency_key"), "created_at": get("created_at")}


def get_cv_validation_quarantine(quarantine_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        row = conn.execute("SELECT * FROM cv_validation_quarantine WHERE quarantine_id=?", (str(quarantine_id),)).fetchone()
    return _decode_cv_validation_quarantine_row(row) if row is not None else None


def list_cv_validation_quarantines(run_id: str | None = None, job_url: str | None = None, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        clauses, params = [], []
        if run_id:
            clauses.append("run_id=?"); params.append(str(run_id))
        if job_url:
            clauses.append("job_url=?"); params.append(str(job_url))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute("SELECT * FROM cv_validation_quarantine" + where + " ORDER BY created_at DESC, quarantine_id DESC", params).fetchall()
    return [_decode_cv_validation_quarantine_row(row) for row in rows]


insert_quarantined_cv_draft = insert_cv_validation_quarantine
get_quarantined_cv_draft = get_cv_validation_quarantine
list_quarantined_cv_drafts = list_cv_validation_quarantines


def list_cv_versions(run_job_id: str, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""SELECT {_CV_VERSION_PROJECTION_COLUMNS} FROM cv_versions WHERE run_job_id=?
               ORDER BY ordinal DESC, created_at DESC, version_id DESC""",
            (run_job_id,),
        ).fetchall()
        return _batch_cv_projections(conn, rows)


def list_cvs_for_run(run_id: str, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""SELECT {_CV_VERSION_PROJECTION_COLUMNS} FROM cv_versions WHERE run_id=?
               ORDER BY created_at DESC, ordinal DESC, version_id DESC""",
            (run_id,),
        ).fetchall()
        return _batch_cv_projections(conn, rows)


def insert_cv_version_row(row: dict[str, Any], *_args: Any, **_kwargs: Any) -> list[Any]:
    version_id = str(row.get("version_id") or "").strip()
    if not version_id:
        raise ValueError("version_id is required")
    run_job_id = str(row.get("run_job_id") or "").strip() or None
    markdown = str(row.get("cv_markdown") or "")
    content_value = row.get("content_blob")
    content = (
        bytes(content_value)
        if isinstance(content_value, (bytes, bytearray, memoryview))
        else markdown.encode("utf-8") if markdown else None
    )
    generation_status = str(
        row.get("generation_status") or ("generated" if content is not None else "pending")
    )
    content_checksum = str(row.get("content_checksum") or "").strip() or (
        hashlib.sha256(content).hexdigest() if content is not None else None
    )
    content_length = row.get("content_length")
    if content is not None:
        actual_checksum = hashlib.sha256(content).hexdigest()
        if content_checksum != actual_checksum:
            raise ValueError("artifact_integrity_mismatch")
        if content_length is not None and int(content_length) != len(content):
            raise ValueError("artifact_integrity_mismatch")
        content_length = len(content)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        run_id = str(row.get("run_id") or "").strip() or None
        job_url = str(row.get("job_url") or "").strip() or None
        ordinal = row.get("ordinal")
        if run_job_id is None and run_id is not None and job_url is not None:
            jobs = conn.execute(
                """SELECT run_job_id FROM run_jobs
                   WHERE run_id=? AND source_url=?
                   ORDER BY source_index""",
                (run_id, job_url),
            ).fetchall()
            if len(jobs) == 1:
                run_job_id = str(jobs[0]["run_job_id"])
            elif jobs or conn.execute(
                "SELECT 1 FROM pipeline_runs WHERE run_id=? LIMIT 1", (run_id,)
            ).fetchone() is not None or conn.execute(
                "SELECT 1 FROM run_jobs LIMIT 1"
            ).fetchone() is not None:
                raise ValueError("cv_version_run_job_binding_required")
        if run_job_id is not None:
            job = conn.execute(
                "SELECT run_id, source_url FROM run_jobs WHERE run_job_id=?", (run_job_id,)
            ).fetchone()
            if job is None:
                raise ValueError("job_not_found")
            run_id = run_id or str(job["run_id"])
            job_url = job_url or job["source_url"]
            if ordinal is None:
                ordinal = int(
                    conn.execute(
                        "SELECT COALESCE(MAX(ordinal), 0) + 1 FROM cv_versions WHERE run_job_id=?",
                        (run_job_id,),
                    ).fetchone()[0]
                )
            parent_id = str(row.get("parent_cv_version_id") or "").strip() or None
            if parent_id is not None:
                parent = conn.execute(
                    "SELECT run_job_id FROM cv_versions WHERE version_id=?", (parent_id,)
                ).fetchone()
                if parent is None or str(parent[0] or "") != run_job_id:
                    raise ValueError("parent_cv_version_invalid")
        existing = conn.execute(
            """SELECT run_job_id, run_id, job_url, content_checksum, content_length
               FROM cv_versions WHERE version_id=? LIMIT 1""",
            (version_id,),
        ).fetchone()
        if existing is not None:
            bindings_match = all(
                not expected or not existing[key] or str(existing[key]) == expected
                for key, expected in (
                    ("run_job_id", run_job_id),
                    ("run_id", run_id),
                    ("job_url", job_url),
                )
            )
            if bindings_match and str(existing["content_checksum"] or "") == str(content_checksum or "") and (
                existing["content_length"] is None or content_length is None or int(existing["content_length"]) == int(content_length)
            ):
                review_state = str(row.get("review_state") or "").strip()
                if review_state in {"stretch", "manual_required"} and conn.execute(
                    "SELECT 1 FROM cv_review_events WHERE cv_version_id=? LIMIT 1",
                    (version_id,),
                ).fetchone() is None:
                    conn.execute(
                        """INSERT INTO cv_review_events (
                            review_event_id, cv_version_id, cv_evaluation_id, from_state,
                            to_state, actor, note, action_id, idempotency_key, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            str(uuid.uuid4()), version_id, None, "none", review_state,
                            "system", row.get("review_note") or "CV generation requires review.",
                            row.get("action_id"), row.get("idempotency_key"), now,
                        ),
                    )
                    conn.commit()
                return []
            raise sqlite3.IntegrityError("UNIQUE constraint failed: cv_versions.version_id")
        placeholders = ", ".join("?" for _ in range(48))
        conn.execute(
            f"""INSERT INTO cv_versions (
                version_id, run_job_id, parent_cv_version_id, ordinal, generation_status,
                created_at, started_at, finished_at, duration_ms, generator_id, model_id,
                prompt_id, schema_id, source_profile_revision, source_settings_revision,
                input_snapshot_json, input_checksum, filename, media_type, content_length,
                content_checksum, content_blob, storage_path, error_code, error_message,
                action_id, idempotency_key, run_id, job_url, fit_classification, generated_at,
                cv_generation_model, cv_prompt_version, cv_schema_version, cv_structured_json,
                cv_markdown, cv_generation_input_fingerprint, cv_generation_reuse_status, quality_warnings_json,
                pdf_status, pdf_error_code, pdf_error_message, submission_clearance,
                pdf_filename, pdf_media_type, pdf_content_length, pdf_content_checksum, pdf_content_blob
            ) VALUES ({placeholders})""",
            (
                version_id, run_job_id, row.get("parent_cv_version_id"), ordinal, generation_status,
                row.get("created_at") or row.get("generated_at") or now, row.get("started_at"),
                row.get("finished_at") or row.get("generated_at"), row.get("duration_ms"),
                row.get("generator_id"), row.get("model_id") or row.get("cv_generation_model"),
                row.get("prompt_id") or row.get("cv_prompt_version"),
                row.get("schema_id") or row.get("cv_schema_version"),
                row.get("source_profile_revision"), row.get("source_settings_revision"),
                json.dumps(row.get("input_snapshot_json"), sort_keys=True)
                if isinstance(row.get("input_snapshot_json"), dict)
                else row.get("input_snapshot_json"),
                row.get("input_checksum"), row.get("filename") or f"{version_id}.md",
                row.get("media_type") or "text/markdown; charset=utf-8", content_length,
                content_checksum, content, row.get("storage_path"), row.get("error_code"),
                row.get("error_message"), row.get("action_id"), row.get("idempotency_key"),
                run_id, job_url, row.get("fit_classification"), row.get("generated_at") or now,
                row.get("cv_generation_model"), row.get("cv_prompt_version"),
                row.get("cv_schema_version"), row.get("cv_structured_json"), markdown or None,
                row.get("cv_generation_input_fingerprint"), row.get("cv_generation_reuse_status"),
                 row.get("quality_warnings_json"), row.get("pdf_status") or "pending",
                 row.get("pdf_error_code"), row.get("pdf_error_message"),
                 row.get("submission_clearance") or "blocked",
                 row.get("pdf_filename"), row.get("pdf_media_type"),
                 row.get("pdf_content_length"), row.get("pdf_content_checksum"), row.get("pdf_content_blob"),
            ),
        )
        if run_job_id is not None:
            conn.execute(
                """UPDATE run_jobs SET current_cv_version_id=?, row_revision=row_revision+1
                   WHERE run_job_id=?""",
                (version_id, run_job_id),
            )
        review_state = str(row.get("review_state") or "").strip()
        if review_state in {"stretch", "manual_required"}:
            conn.execute(
                """INSERT INTO cv_review_events (
                    review_event_id, cv_version_id, cv_evaluation_id, from_state,
                    to_state, actor, note, action_id, idempotency_key, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()), version_id, None, "none", review_state,
                    "system", row.get("review_note") or "CV generation requires review.",
                    row.get("action_id"), row.get("idempotency_key"), now,
                ),
            )
        if run_id is not None and run_job_id is not None:
            _refresh_run_job_result_aggregates_in_conn(
                conn, run_id, run_job_ids=[run_job_id]
            )
        conn.commit()
    return []


def reserve_cv_regeneration(
    run_job_id: str,
    *,
    version_id: str,
    idempotency_key: str,
    action_id: str,
    input_snapshot: dict[str, Any],
    parent_cv_version_id: str | None = None,
    source_profile_revision: str | None = None,
    source_settings_revision: str | None = None,
) -> dict[str, Any]:
    normalized_job_id = str(run_job_id or "").strip()
    normalized_version_id = str(version_id or "").strip()
    normalized_key = str(idempotency_key or "").strip()
    if not normalized_job_id or not normalized_version_id or not normalized_key:
        raise ValueError("run_job_id, version_id, and idempotency_key are required")
    snapshot_json = json.dumps(input_snapshot, sort_keys=True, separators=(",", ":"))
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        try:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute(
                "SELECT run_id, source_url FROM run_jobs WHERE run_job_id=?", (normalized_job_id,)
            ).fetchone()
            if job is None:
                raise ValueError("job_not_found")
            existing = conn.execute(
                "SELECT * FROM cv_versions WHERE run_job_id=? AND idempotency_key=?",
                (normalized_job_id, normalized_key),
            ).fetchone()
            if existing is not None:
                conn.commit()
                return {**_cv_projection(conn, existing), "idempotent_replay": True}
            active = conn.execute(
                """SELECT version_id FROM cv_versions WHERE run_job_id=?
                   AND generation_status IN ('pending','running')
                   ORDER BY created_at DESC, version_id DESC LIMIT 1""",
                (normalized_job_id,),
            ).fetchone()
            if active is not None:
                raise ValueError(f"cv_regeneration_not_allowed:{active['version_id']}")
            parent_id = str(parent_cv_version_id or "").strip() or None
            if parent_id is not None:
                parent = conn.execute(
                    "SELECT run_job_id FROM cv_versions WHERE version_id=?", (parent_id,)
                ).fetchone()
                if parent is None or str(parent["run_job_id"] or "") != normalized_job_id:
                    raise ValueError("parent_cv_version_invalid")
            ordinal = int(
                conn.execute(
                    "SELECT COALESCE(MAX(ordinal), 0) + 1 FROM cv_versions WHERE run_job_id=?",
                    (normalized_job_id,),
                ).fetchone()[0]
            )
            conn.execute(
                """INSERT INTO cv_versions (
                       version_id, run_job_id, parent_cv_version_id, ordinal, generation_status,
                       created_at, source_profile_revision, source_settings_revision,
                       input_snapshot_json, input_checksum, filename, media_type,
                       action_id, idempotency_key, run_id, job_url
                   ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, 'text/markdown; charset=utf-8', ?, ?, ?, ?)""",
                (
                    normalized_version_id,
                    normalized_job_id,
                    parent_id,
                    ordinal,
                    now,
                    source_profile_revision,
                    source_settings_revision,
                    snapshot_json,
                    hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest(),
                    f"{normalized_version_id}.md",
                    str(action_id or "").strip() or None,
                    normalized_key,
                    str(job["run_id"]),
                    job["source_url"],
                ),
            )
            conn.execute(
                "UPDATE run_jobs SET current_cv_version_id=?, row_revision=row_revision+1 WHERE run_job_id=?",
                (normalized_version_id, normalized_job_id),
            )
            _refresh_run_job_result_aggregates_in_conn(
                conn, str(job["run_id"]), run_job_ids=[normalized_job_id]
            )
            row = conn.execute(
                "SELECT * FROM cv_versions WHERE version_id=?", (normalized_version_id,)
            ).fetchone()
            conn.commit()
            return {**_cv_projection(conn, row), "idempotent_replay": False}
        except Exception:
            conn.rollback()
            raise


def update_cv_version(
    version_id: str,
    *,
    generation_status: str,
    content: bytes | None = None,
    metadata: dict[str, Any] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    terminal_statuses = {
        "generated", "review_required", "not_validated", "pdf_failed", "validation_failed", "generation_failed",
        "persistence_failed", "cancelled",
    }
    normalized_status = str(generation_status or "").strip()
    if normalized_status not in {"running", *terminal_statuses}:
        raise ValueError("generation_status_invalid")
    metadata = dict(metadata or {})
    content_bytes = bytes(content) if content is not None else None
    pdf_content = metadata.get("pdf_content_blob")
    pdf_bytes = bytes(pdf_content) if pdf_content is not None else None
    if normalized_status in _USABLE_CV_GENERATION_STATUSES and not content_bytes:
        raise ValueError("generated_content_required")
    pdf_status = metadata.get("pdf_status")
    if pdf_status is not None and str(pdf_status).strip() not in _CV_PDF_STATUSES:
        raise ValueError("pdf_status_invalid")
    submission_clearance = metadata.get("submission_clearance")
    if submission_clearance is not None and str(submission_clearance).strip() not in _CV_SUBMISSION_CLEARANCES:
        raise ValueError("submission_clearance_invalid")
    now = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now.isoformat()
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM cv_versions WHERE version_id=?", (version_id,)
            ).fetchone()
            if existing is None:
                raise ValueError("cv_not_found")
            current_status = str(existing["generation_status"])
            if current_status in terminal_statuses:
                raise ValueError("cv_version_immutable")
            if current_status == "pending" and normalized_status not in {"running", *terminal_statuses}:
                raise ValueError("cv_generation_transition_invalid")
            if current_status == "running" and normalized_status == "running":
                conn.commit()
                return _cv_projection(conn, existing)
            checksum = hashlib.sha256(content_bytes).hexdigest() if content_bytes is not None else None
            started_at = str(existing["started_at"] or "") or now_iso
            duration_ms = (
                max(0, int((now - datetime.datetime.fromisoformat(started_at)).total_seconds() * 1000))
                if normalized_status in terminal_statuses else None
            )
            conn.execute(
                """UPDATE cv_versions SET generation_status=?, started_at=?, finished_at=?,
                       duration_ms=?, generator_id=COALESCE(?, generator_id),
                       model_id=COALESCE(?, model_id), prompt_id=COALESCE(?, prompt_id),
                       schema_id=COALESCE(?, schema_id), content_length=?, content_checksum=?,
                       content_blob=?, error_code=?, error_message=?, fit_classification=COALESCE(?, fit_classification),
                       generated_at=?, cv_generation_model=COALESCE(?, cv_generation_model),
                       cv_prompt_version=COALESCE(?, cv_prompt_version),
                       cv_schema_version=COALESCE(?, cv_schema_version),
                       cv_structured_json=COALESCE(?, cv_structured_json), cv_markdown=COALESCE(?, cv_markdown),
                       cv_generation_input_fingerprint=COALESCE(?, cv_generation_input_fingerprint),
                       cv_generation_reuse_status=COALESCE(?, cv_generation_reuse_status),
                       quality_warnings_json=COALESCE(?, quality_warnings_json),
                       pdf_status=COALESCE(?, pdf_status),
                       pdf_error_code=COALESCE(?, pdf_error_code),
                       pdf_error_message=COALESCE(?, pdf_error_message),
                       submission_clearance=COALESCE(?, submission_clearance),
                       pdf_filename=COALESCE(?, pdf_filename),
                       pdf_media_type=COALESCE(?, pdf_media_type),
                       pdf_content_length=COALESCE(?, pdf_content_length),
                       pdf_content_checksum=COALESCE(?, pdf_content_checksum),
                       pdf_content_blob=COALESCE(?, pdf_content_blob)
                   WHERE version_id=?""",
                (
                    normalized_status,
                    started_at,
                    now_iso if normalized_status in terminal_statuses else None,
                    duration_ms,
                    metadata.get("generator_id"), metadata.get("model_id"), metadata.get("prompt_id"),
                    metadata.get("schema_id"), len(content_bytes) if content_bytes is not None else None,
                    checksum, content_bytes, error_code, error_message,
                    metadata.get("fit_classification"),
                    now_iso if normalized_status in _USABLE_CV_GENERATION_STATUSES else None,
                    metadata.get("cv_generation_model"), metadata.get("cv_prompt_version"),
                    metadata.get("cv_schema_version"),
                    json.dumps(metadata.get("cv_structured_json"), sort_keys=True)
                    if isinstance(metadata.get("cv_structured_json"), dict)
                    else metadata.get("cv_structured_json"),
                    content_bytes.decode("utf-8") if content_bytes is not None else None,
                    metadata.get("cv_generation_input_fingerprint"),
                    metadata.get("cv_generation_reuse_status"),
                    json.dumps(metadata.get("quality_warnings_json"), sort_keys=True)
                    if isinstance(metadata.get("quality_warnings_json"), dict)
                    else metadata.get("quality_warnings_json"),
                    str(pdf_status).strip() if pdf_status is not None else None,
                    metadata.get("pdf_error_code"), metadata.get("pdf_error_message"),
                    str(submission_clearance).strip() if submission_clearance is not None else None,
                    metadata.get("pdf_filename"), metadata.get("pdf_media_type"),
                    len(pdf_bytes) if pdf_bytes is not None else None,
                    hashlib.sha256(pdf_bytes).hexdigest() if pdf_bytes is not None else None,
                    pdf_bytes,
                    version_id,
                ),
            )
            row = conn.execute("SELECT * FROM cv_versions WHERE version_id=?", (version_id,)).fetchone()
            if row is not None and row["run_job_id"]:
                affected_run = conn.execute(
                    "SELECT run_id FROM run_jobs WHERE run_job_id=?", (row["run_job_id"],)
                ).fetchone()
                if affected_run is not None:
                    _refresh_run_job_result_aggregates_in_conn(
                        conn, str(affected_run[0]), run_job_ids=[str(row["run_job_id"])]
                    )
            conn.commit()
            return _cv_projection(conn, row)
        except Exception:
            conn.rollback()
            raise


def insert_cv_evaluation_row(row: dict[str, Any]) -> dict[str, Any]:
    evaluation_id = str(row.get("cv_evaluation_id") or "").strip()
    version_id = str(row.get("cv_version_id") or "").strip()
    if not evaluation_id or not version_id:
        raise ValueError("cv_evaluation_id and cv_version_id are required")
    is_current = bool(row.get("is_current", True))
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        if is_current:
            conn.execute(
                "UPDATE cv_evaluations SET is_current=0 WHERE cv_version_id=?", (version_id,)
            )
        conn.execute(
            """INSERT INTO cv_evaluations (
                cv_evaluation_id, cv_version_id, status, fit_classification, score, reason,
                evidence_json, evaluator_id, model_id, prompt_id, schema_id, started_at,
                finished_at, error_code, error_message, retry_count, next_retry_at, is_current
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                evaluation_id, version_id, row.get("status") or "pending",
                row.get("fit_classification"), row.get("score"), row.get("reason"),
                json.dumps(row.get("evidence_json"), sort_keys=True)
                if isinstance(row.get("evidence_json"), dict)
                else row.get("evidence_json"),
                row.get("evaluator_id"), row.get("model_id"), row.get("prompt_id"),
                row.get("schema_id"), row.get("started_at"), row.get("finished_at"),
                row.get("error_code"), row.get("error_message"), int(row.get("retry_count") or 0),
                row.get("next_retry_at"), int(is_current),
            ),
        )
        if is_current:
            conn.execute(
                """UPDATE run_jobs SET current_cv_evaluation_id=?, row_revision=row_revision+1
                   WHERE current_cv_version_id=?""",
                (evaluation_id, version_id),
            )
        affected_run = conn.execute(
            """SELECT j.run_id, j.run_job_id FROM cv_versions v JOIN run_jobs j ON j.run_job_id=v.run_job_id
               WHERE v.version_id=?""", (version_id,)
        ).fetchone()
        if affected_run is not None:
            _refresh_run_job_result_aggregates_in_conn(
                conn, str(affected_run[0]), run_job_ids=[str(affected_run[1])]
            )
        conn.commit()
    return dict(row)


def update_cv_evaluation(
    cv_evaluation_id: str,
    *,
    status: str,
    fit_classification: str | None = None,
    score: float | None = None,
    reason: str | None = None,
    evidence: dict[str, Any] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    retry_count: int = 0,
    next_retry_at: str | None = None,
) -> dict[str, Any]:
    normalized_status = str(status or "").strip()
    if normalized_status not in {"running", "succeeded", "failed"}:
        raise ValueError("evaluation_status_invalid")
    if normalized_status == "succeeded" and fit_classification not in {"strong", "stretch", "skip"}:
        raise ValueError("fit_classification_invalid")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        cursor = conn.execute(
            """UPDATE cv_evaluations SET status=?, fit_classification=?, score=?, reason=?,
                   evidence_json=?, finished_at=?, error_code=?, error_message=?, retry_count=?,
                   next_retry_at=? WHERE cv_evaluation_id=?""",
            (
                normalized_status,
                fit_classification,
                score,
                reason,
                json.dumps(evidence, sort_keys=True) if evidence is not None else None,
                now if normalized_status in {"succeeded", "failed"} else None,
                error_code,
                error_message,
                max(0, int(retry_count)),
                next_retry_at,
                cv_evaluation_id,
            ),
        )
        if not cursor.rowcount:
            raise ValueError("evaluation_not_found")
        row = conn.execute(
            "SELECT * FROM cv_evaluations WHERE cv_evaluation_id=?", (cv_evaluation_id,)
        ).fetchone()
        affected_run = conn.execute(
            """SELECT j.run_id, j.run_job_id FROM cv_versions v JOIN run_jobs j ON j.run_job_id=v.run_job_id
               WHERE v.version_id=?""", (row["cv_version_id"],)
        ).fetchone()
        if affected_run is not None:
            _refresh_run_job_result_aggregates_in_conn(
                conn, str(affected_run[0]), run_job_ids=[str(affected_run[1])]
            )
        conn.commit()
        return dict(row)


def insert_cv_review_event(row: dict[str, Any]) -> dict[str, Any]:
    created_at = str(row.get("created_at") or datetime.datetime.now(datetime.timezone.utc).isoformat())
    to_state = str(row.get("to_state") or "").strip()
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.execute(
            """INSERT INTO cv_review_events (
                review_event_id, cv_version_id, cv_evaluation_id, from_state, to_state,
                actor, note, action_id, idempotency_key, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row.get("review_event_id"), row.get("cv_version_id"),
                row.get("cv_evaluation_id"), row.get("from_state"), row.get("to_state"),
                row.get("actor"), row.get("note"), row.get("action_id"),
                row.get("idempotency_key"), created_at,
            ),
        )
        conn.execute(
            """UPDATE cv_versions
               SET submission_clearance=CASE
                   WHEN generation_status='generated' AND ? IN ('none', 'approved')
                   THEN 'eligible' ELSE 'blocked' END
               WHERE version_id=?""",
            (to_state, row.get("cv_version_id")),
        )
        affected_run = conn.execute(
            """SELECT run_id, run_job_id FROM cv_versions WHERE version_id=?""",
            (row.get("cv_version_id"),),
        ).fetchone()
        if affected_run is not None and affected_run[0] and affected_run[1]:
            _refresh_run_job_result_aggregates_in_conn(
                conn, str(affected_run[0]), run_job_ids=[str(affected_run[1])]
            )
        conn.commit()
    return {**row, "created_at": created_at}


def save_requirement_resolution(row: dict[str, Any], *, database_path: Path | None = None) -> dict[str, Any]:
    now = str(row.get("updated_at") or row.get("created_at") or datetime.datetime.now(datetime.timezone.utc).isoformat())
    resolution_id = str(row.get("resolution_id") or uuid.uuid4())
    payload = row.get("resolution_payload")
    payload_json = str(row.get("resolution_payload_json") or json.dumps(payload if isinstance(payload, dict) else {}, sort_keys=True))
    values = (
        resolution_id,
        str(row.get("candidate_profile_id") or ""),
        str(row.get("candidate_profile_revision") or ""),
        str(row.get("source_profile_fingerprint") or ""),
        str(row.get("resolution_key") or ""),
        str(row.get("requirement_instance_id") or ""),
        str(row.get("resolution_action") or ""),
        payload_json,
        str(row.get("actor") or "system"),
        str(row.get("created_at") or now),
        now,
    )
    with _sqlite_connection(database_path or Path(_local_sqlite_path())) as conn:
        conn.execute("BEGIN IMMEDIATE")
        run_job_id = str(row.get("run_job_id") or "").strip()
        expected_row_revision = row.get("expected_row_revision")
        expected_pipeline_row_revision = row.get("expected_pipeline_row_revision")
        try:
            insert_result = conn.execute(
                """INSERT INTO requirement_resolutions (
                    resolution_id, candidate_profile_id, candidate_profile_revision,
                    source_profile_fingerprint, resolution_key, requirement_instance_id,
                    resolution_action, resolution_payload_json, actor, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                 ON CONFLICT(candidate_profile_id, candidate_profile_revision, source_profile_fingerprint, resolution_key, requirement_instance_id)
                 DO NOTHING""",
                values,
            )
            conn.row_factory = sqlite3.Row
            result = conn.execute(
                """SELECT * FROM requirement_resolutions
                   WHERE candidate_profile_id=? AND candidate_profile_revision=?
                     AND source_profile_fingerprint=? AND resolution_key=?
                     AND requirement_instance_id=?""",
                values[1:6],
            ).fetchone()
            if insert_result.rowcount != 1 and result is not None:
                existing_payload = _decode_json_or_none(result["resolution_payload_json"]) or {}
                if (
                    str(result["resolution_action"] or "") != str(row.get("resolution_action") or "")
                    or existing_payload != (payload if isinstance(payload, dict) else {})
                ):
                    raise ValueError("requirement_resolution_conflict")
                if isinstance(row.get("enqueue_intent"), dict) and expected_pipeline_row_revision is not None:
                    pipeline_revision = conn.execute(
                        "SELECT row_revision FROM pipeline_runs WHERE run_id=?",
                        (str(row.get("run_id") or "").strip(),),
                    ).fetchone()
                    if pipeline_revision is None or int(pipeline_revision[0]) != int(expected_pipeline_row_revision):
                        raise ValueError("review_resource_stale")
                if isinstance(row.get("enqueue_intent"), dict) and run_job_id and expected_row_revision is not None:
                    job_revision = conn.execute(
                        "SELECT row_revision FROM run_jobs WHERE run_job_id=?",
                        (run_job_id,),
                    ).fetchone()
                    if job_revision is None or int(job_revision[0]) != int(expected_row_revision):
                        raise ValueError("review_resource_stale")
            if insert_result.rowcount == 1:
                if expected_pipeline_row_revision is not None:
                    pipeline_revision = conn.execute(
                        "SELECT row_revision FROM pipeline_runs WHERE run_id=?",
                        (str(row.get("run_id") or "").strip(),),
                    ).fetchone()
                    if pipeline_revision is None or int(pipeline_revision[0]) != int(expected_pipeline_row_revision):
                        raise ValueError("review_resource_stale")
                if run_job_id and expected_row_revision is not None:
                    updated = conn.execute(
                        """UPDATE run_jobs
                           SET row_revision=row_revision+1
                         WHERE run_job_id=? AND row_revision=?""",
                        (run_job_id, int(expected_row_revision)),
                    )
                    if updated.rowcount != 1:
                        raise ValueError("review_resource_stale")
                if expected_pipeline_row_revision is not None:
                    updated = conn.execute(
                        """UPDATE pipeline_runs SET row_revision=row_revision+1
                           WHERE run_id=? AND row_revision=?""",
                        (str(row.get("run_id") or "").strip(), int(expected_pipeline_row_revision)),
                    )
                    if updated.rowcount != 1:
                        raise ValueError("review_resource_stale")
                enqueue_intent = row.get("enqueue_intent")
                if isinstance(enqueue_intent, dict):
                    intent_now = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    conn.execute(
                        """INSERT INTO requirement_resolution_enqueue_intents (
                            intent_id, resolution_id, run_id, job_url, actor, note,
                            idempotency_key, action_id, status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                        (
                            str(enqueue_intent.get("intent_id") or uuid.uuid4()),
                            resolution_id,
                            str(enqueue_intent.get("run_id") or row.get("run_id") or ""),
                            str(enqueue_intent.get("job_url") or ""),
                            str(enqueue_intent.get("actor") or row.get("actor") or "system"),
                            str(enqueue_intent.get("note") or "") or None,
                            str(enqueue_intent.get("idempotency_key") or ""),
                            str(enqueue_intent.get("action_id") or ""),
                            intent_now,
                            intent_now,
                        ),
                    )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    result_dict = dict(result) if result else {"resolution_id": resolution_id}
    result_dict["resolution_payload"] = _decode_json_or_none(result_dict.get("resolution_payload_json")) or {}
    result_dict["created"] = bool(insert_result.rowcount == 1)
    return result_dict


def get_requirement_resolution_enqueue_intent(
    resolution_id: str,
    *,
    database_path: Path | None = None,
) -> dict[str, Any] | None:
    with _sqlite_connection(database_path or Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM requirement_resolution_enqueue_intents WHERE resolution_id=?",
            (str(resolution_id),),
        ).fetchone()
    return dict(row) if row is not None else None


def claim_requirement_resolution_enqueue_intent(
    intent_id: str,
    *,
    claim_token: str | None = None,
    database_path: Path | None = None,
) -> dict[str, Any] | None:
    now = datetime.datetime.now(datetime.timezone.utc)
    stored_claim = f"claim:{claim_token or uuid.uuid4()}"
    stale_before = (now - datetime.timedelta(minutes=10)).isoformat()
    with _sqlite_connection(database_path or Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        updated = conn.execute(
            """UPDATE requirement_resolution_enqueue_intents
                  SET queue_job_id=?, updated_at=?
                WHERE intent_id=?
                  AND (
                    status IN ('pending', 'failed')
                    AND (
                        queue_job_id IS NULL
                        OR (queue_job_id LIKE 'claim:%' AND updated_at < ?)
                    )
                  )""",
            (stored_claim, now.isoformat(), str(intent_id), stale_before),
        )
        row = conn.execute(
            "SELECT * FROM requirement_resolution_enqueue_intents WHERE intent_id=?",
            (str(intent_id),),
        ).fetchone()
        conn.commit()
    if row is None:
        return None
    result = dict(row)
    result["claimed"] = updated.rowcount == 1
    result["claim_token"] = stored_claim
    return result


def settle_requirement_resolution_enqueue_intent(
    intent_id: str,
    *,
    claim_token: str,
    status: str,
    queue_job_id: str | None = None,
    error_message: str | None = None,
    database_path: Path | None = None,
) -> bool:
    if status not in {"enqueued", "failed"}:
        raise ValueError("invalid_enqueue_intent_settlement_status")
    with _sqlite_connection(database_path or Path(_local_sqlite_path())) as conn:
        updated = conn.execute(
            """UPDATE requirement_resolution_enqueue_intents
                  SET status=?, queue_job_id=?, error_message=?, updated_at=?
                WHERE intent_id=? AND queue_job_id=?""",
            (
                status,
                queue_job_id if status == "enqueued" else None,
                error_message,
                datetime.datetime.now(datetime.timezone.utc).isoformat(),
                str(intent_id),
                str(claim_token),
            ),
        )
        conn.commit()
    return updated.rowcount == 1


def update_requirement_resolution_enqueue_intent(
    intent_id: str,
    *,
    status: str,
    queue_job_id: str | None = None,
    error_message: str | None = None,
    database_path: Path | None = None,
) -> None:
    if status not in {"pending", "enqueued", "failed"}:
        raise ValueError("invalid_enqueue_intent_status")
    with _sqlite_connection(database_path or Path(_local_sqlite_path())) as conn:
        updated_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        if status == "failed" and queue_job_id is None:
            conn.execute(
                """UPDATE requirement_resolution_enqueue_intents
                   SET status=?, queue_job_id=NULL, error_message=?, updated_at=?
                   WHERE intent_id=?""",
                (status, error_message, updated_at, str(intent_id)),
            )
        else:
            conn.execute(
                """UPDATE requirement_resolution_enqueue_intents
                   SET status=?, queue_job_id=COALESCE(?, queue_job_id),
                       error_message=?, updated_at=?
                   WHERE intent_id=?""",
                (status, queue_job_id, error_message, updated_at, str(intent_id)),
            )
        conn.commit()


def get_requirement_resolution(
    *,
    candidate_profile_id: str,
    candidate_profile_revision: str,
    source_profile_fingerprint: str,
    resolution_key: str,
    requirement_instance_id: str,
    database_path: Path | None = None,
    **_kwargs: Any,
) -> dict[str, Any] | None:
    with _sqlite_connection(database_path or Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT * FROM requirement_resolutions
               WHERE candidate_profile_id=? AND candidate_profile_revision=?
                 AND source_profile_fingerprint=? AND resolution_key=?
                 AND requirement_instance_id=?""",
            (
                candidate_profile_id,
                candidate_profile_revision,
                source_profile_fingerprint,
                resolution_key,
                requirement_instance_id,
            ),
        ).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["resolution_payload"] = _decode_json_or_none(result.get("resolution_payload_json")) or {}
    return result


def list_requirement_resolutions(
    *,
    candidate_profile_id: str,
    candidate_profile_revision: str,
    source_profile_fingerprint: str,
    database_path: Path | None = None,
    **_kwargs: Any,
) -> list[dict[str, Any]]:
    with _sqlite_connection(database_path or Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT * FROM requirement_resolutions
               WHERE candidate_profile_id=? AND candidate_profile_revision=?
                 AND source_profile_fingerprint=?
               ORDER BY resolution_key, requirement_instance_id""",
            (candidate_profile_id, candidate_profile_revision, source_profile_fingerprint),
        ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["resolution_payload"] = _decode_json_or_none(item.get("resolution_payload_json")) or {}
        result.append(item)
    return result


def _get_cv_download(
    version_id: str,
    *,
    allowed_statuses: frozenset[str],
) -> dict[str, Any] | None:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM cv_versions WHERE version_id=?", (version_id,)
        ).fetchone()
        if row is None or str(row["generation_status"]) not in allowed_statuses:
            return None
        projected = _cv_projection(conn, row)
    content = bytes(row["content_blob"] or b"")
    if (
        not content
        or int(row["content_length"] or -1) != len(content)
        or str(row["content_checksum"] or "") != hashlib.sha256(content).hexdigest()
    ):
        raise ValueError("artifact_integrity_mismatch")
    return {
        "version_id": version_id,
        "generation_status": str(row["generation_status"]),
        "quality_status": _cv_filename_status(row, pdf_verified=projected.get("evidence_state") == "passed"),
        "content": content,
        "content_length": len(content),
        "content_checksum": str(row["content_checksum"]),
        "media_type": str(row["media_type"] or "text/markdown; charset=utf-8"),
        "filename": _quality_labeled_filename(
            str(row["filename"] or f"{version_id}.md"),
            _cv_filename_status(row, pdf_verified=projected.get("evidence_state") == "passed"),
        ),
    }


def get_cv_download(version_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
    return _get_cv_download(version_id, allowed_statuses=_USABLE_CV_GENERATION_STATUSES)


def get_cv_archive_download(version_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
    return _get_cv_download(
        version_id,
        allowed_statuses=_USABLE_CV_GENERATION_STATUSES,
    )



def get_cv_pdf_download(version_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM cv_versions WHERE version_id=?", (version_id,)
        ).fetchone()
        if row is None or str(row["generation_status"]) not in {"generated", "review_required", "not_validated", "pdf_failed"}:
            return None
        projected = _cv_projection(conn, row)
    content = bytes(row["pdf_content_blob"] or b"")
    if not content:
        return None
    if str(row["pdf_status"] or "").strip().lower() == "failed":
        return None
    if (
        not content
        or int(row["pdf_content_length"] or -1) != len(content)
        or str(row["pdf_content_checksum"] or "") != hashlib.sha256(content).hexdigest()
    ):
        raise ValueError("pdf_artifact_integrity_mismatch")
    if str(projected.get("evidence_state") or "") != "passed":
        raise ValueError("pdf_render_proof_mismatch")
    return {
        "version_id": version_id,
        "generation_status": str(row["generation_status"]),
        "quality_status": _cv_filename_status(row, pdf_verified=True),
        "content": content,
        "content_length": len(content),
        "content_checksum": str(row["pdf_content_checksum"]),
        "media_type": str(row["pdf_media_type"] or "application/pdf"),
        "filename": _quality_labeled_filename(
            str(row["pdf_filename"] or f"{version_id}.pdf"),
            _cv_filename_status(row, pdf_verified=True),
        ),
    }


def detach_stale_cv_pdf(
    version_id: str,
    *,
    reason: str = "pdf_render_proof_mismatch",
    error_message: str | None = None,
) -> dict[str, Any] | None:
    """Detach stale PDF from current/downloadable/submittable state while preserving historical bytes."""
    normalized_id = str(version_id or "").strip()
    if not normalized_id:
        return None
    bounded_reason = "".join(
        ch if ch.isalnum() or ch in "._:-" else "_" for ch in str(reason or "pdf_render_proof_mismatch").strip()
    )[:64] or "pdf_render_proof_mismatch"
    bounded_message = " ".join(str(error_message or "Stale PDF proof no longer matches canonical Markdown.").split())[:240]
    db_path = Path(_local_sqlite_path())
    if not db_path.exists():
        return None
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sqlite_connection(db_path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM cv_versions WHERE version_id=?", (normalized_id,)
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            current_status = str(row["generation_status"] or "")
            next_status = "pdf_failed" if current_status == "generated" else current_status
            raw_quality = _decode_json_or_none(row["quality_warnings_json"])
            updated_quality = dict(raw_quality) if isinstance(raw_quality, dict) else {}
            updated_quality.pop("render_proof", None)
            updated_quality.pop("render_acceptance", None)
            updated_quality["evidence_state"] = "missing"
            updated_quality["detached_stale_pdf"] = {
                "reason": bounded_reason,
                "detached_at": now_iso,
                "historical_pdf_checksum": str(row["pdf_content_checksum"] or "") or None,
            }
            conn.execute(
                """UPDATE cv_versions
                   SET generation_status=?,
                       pdf_status='failed',
                       pdf_error_code=?,
                       pdf_error_message=?,
                       pdf_filename=NULL,
                       pdf_media_type=NULL,
                       submission_clearance='blocked',
                       quality_warnings_json=?
                   WHERE version_id=?""",
                (
                    next_status,
                    bounded_reason,
                    bounded_message,
                    json.dumps(updated_quality, ensure_ascii=False, sort_keys=True),
                    normalized_id,
                ),
            )
            if row["run_id"] and row["run_job_id"]:
                _refresh_run_job_result_aggregates_in_conn(
                    conn, str(row["run_id"]), run_job_ids=[str(row["run_job_id"])]
                )
            updated = conn.execute(
                "SELECT * FROM cv_versions WHERE version_id=?", (normalized_id,)
            ).fetchone()
            conn.commit()
            return _cv_projection(conn, updated) if updated is not None else None
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def get_cv_pdf_retry_context(version_id: str) -> dict[str, Any] | None:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM cv_versions WHERE version_id=?", (version_id,)
        ).fetchone()
        if (
            row is not None
            and str(row["generation_status"]) in {"generated", "review_required", "not_validated"}
            and str(row["pdf_status"] or "pending") != "failed"
            and _cv_projection(conn, row).get("evidence_state") == "passed"
        ):
            raise ValueError("cv_pdf_retry_not_needed")
    if row is None:
        return None
    if str(row["generation_status"]) not in _USABLE_CV_GENERATION_STATUSES:
        raise ValueError("cv_pdf_retry_not_allowed")
    content = bytes(row["content_blob"] or b"")
    checksum = hashlib.sha256(content).hexdigest() if content else ""
    if (
        not content
        or int(row["content_length"] or -1) != len(content)
        or str(row["content_checksum"] or "") != checksum
    ):
        raise ValueError("artifact_integrity_mismatch")
    quality = _decode_json_or_none(row["quality_warnings_json"])
    return {
        "version_id": version_id,
        "run_id": str(row["run_id"] or ""),
        "run_job_id": str(row["run_job_id"] or ""),
        "generation_status": str(row["generation_status"]),
        "content": content,
        "content_checksum": checksum,
        "cv_structured": _decode_json_or_none(row["cv_structured_json"]),
        "trace_id": quality.get("trace_id") if isinstance(quality, dict) else None,
    }


def attach_cv_pdf_retry(
    version_id: str,
    *,
    content_checksum: str,
    pdf_content: bytes,
    render_acceptance: dict[str, Any],
    renderer_identity: dict[str, Any],
) -> dict[str, Any]:
    pdf_bytes = bytes(pdf_content)
    if not pdf_bytes.startswith(b"%PDF-"):
        raise ValueError("cv_pdf_retry_pdf_invalid")
    expected_checksum = str(content_checksum or "").strip().lower()
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM cv_versions WHERE version_id=?", (version_id,)
            ).fetchone()
            if row is None:
                raise ValueError("cv_not_found")
            current_generation_status = str(row["generation_status"])
            if current_generation_status not in _USABLE_CV_GENERATION_STATUSES:
                raise ValueError("cv_pdf_retry_not_allowed")
            if (
                current_generation_status in {"generated", "review_required", "not_validated"}
                and str(row["pdf_status"] or "pending") != "failed"
                and _cv_projection(conn, row).get("evidence_state") == "passed"
            ):
                raise ValueError("cv_pdf_retry_not_needed")
            content = bytes(row["content_blob"] or b"")
            actual_checksum = hashlib.sha256(content).hexdigest() if content else ""
            if (
                not content
                or int(row["content_length"] or -1) != len(content)
                or str(row["content_checksum"] or "") != actual_checksum
                or actual_checksum != expected_checksum
            ):
                raise ValueError("cv_markdown_changed_during_pdf_retry")
            quality = _decode_json_or_none(row["quality_warnings_json"])
            quality = quality if isinstance(quality, dict) else {}
            evidence = build_final_cv_evidence_envelope(
                artifact_version_id=version_id,
                content_checksum=actual_checksum,
                stored_artifact_version_id=version_id,
                stored_content_checksum=actual_checksum,
                run_job_id=str(row["run_job_id"] or ""),
                trace_id=quality.get("trace_id"),
                render_acceptance=render_acceptance,
                artifact_bytes=pdf_bytes,
                expected_renderer_identity=renderer_identity,
                trim_count=quality.get("trim_count", 0),
                outcome=quality.get("outcome"),
                warnings=quality.get("warnings"),
            )
            for field in (
                "termination_reason",
                "termination_context",
                "verdict",
                "revision_count",
                "revision_budget",
                "application_requirements",
                "application_informational_warnings",
                "application_requirement_assessments",
                "last_attempt_failure",
            ):
                if quality.get(field) is not None:
                    evidence[field] = quality[field]
            if evidence["evidence_state"] != "passed":
                raise ValueError(
                    f"cv_pdf_retry_proof_rejected:{evidence.get('render_proof_rejection_reason') or 'incomplete_proof'}"
                )
            review = conn.execute(
                f"SELECT {_CV_REVIEW_EVENT_PROJECTION_COLUMNS} FROM cv_review_events "
                "WHERE cv_version_id=? ORDER BY created_at DESC, review_event_id DESC LIMIT 1",
                (version_id,),
            ).fetchone()
            review_state = str(review["to_state"]) if review is not None else "none"
            next_generation_status = (
                "generated" if current_generation_status == "pdf_failed" else current_generation_status
            )
            conn.execute(
                """UPDATE cv_versions SET generation_status=?, pdf_status='generated',
                       pdf_error_code=NULL, pdf_error_message=NULL, pdf_filename=?, pdf_media_type='application/pdf',
                       pdf_content_length=?, pdf_content_checksum=?, pdf_content_blob=?,
                       quality_warnings_json=?, submission_clearance=? WHERE version_id=?""",
                (
                    next_generation_status,
                    str(row["pdf_filename"] or f"fitcv-cv-{version_id}.pdf"),
                    len(pdf_bytes),
                    hashlib.sha256(pdf_bytes).hexdigest(),
                    pdf_bytes,
                    json.dumps(evidence, ensure_ascii=False, sort_keys=True),
                "eligible" if next_generation_status == "generated" and review_state in {"none", "approved"} else "blocked",
                    version_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM cv_versions WHERE version_id=?", (version_id,)
            ).fetchone()
            conn.commit()
            return _cv_projection(conn, updated)
        except Exception:
            conn.rollback()
            raise

def get_cv_preview(version_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM cv_versions WHERE version_id=?", (version_id,)
        ).fetchone()
    if row is None:
        return None
    status = str(row["generation_status"])
    if status not in _USABLE_CV_GENERATION_STATUSES:
        return {
            "version_id": version_id,
            "generation_status": status,
            "preview_available": False,
        }
    media_type = str(row["media_type"] or "text/markdown; charset=utf-8")
    if media_type.split(";", 1)[0].lower() not in {"text/markdown", "text/plain"}:
        return {
            "version_id": version_id,
            "generation_status": status,
            "preview_available": False,
            "reason": "unsupported_media_type",
        }
    content = bytes(row["content_blob"] or b"")
    if (
        not content
        or int(row["content_length"] or -1) != len(content)
        or str(row["content_checksum"] or "") != hashlib.sha256(content).hexdigest()
    ):
        raise ValueError("artifact_integrity_mismatch")
    return {
        "version_id": version_id,
        "content": content,
        "content_length": len(content),
        "content_checksum": str(row["content_checksum"]),
        "media_type": media_type,
        "filename": str(row["filename"] or f"{version_id}.md"),
        "preview_available": True,
    }


def get_cv_markdown(version_id: str, *_args: Any, **_kwargs: Any) -> str | None:
    download = get_cv_archive_download(version_id)
    if download is None:
        return None
    return bytes(download["content"]).decode("utf-8")


def _debug_bundle_projection(run: PipelineRun, *, has_evidence: bool | None = None) -> dict[str, Any]:
    evidence_fields = (
        run.results_export_json,
        run.settings_used_json,
        run.effective_settings_json,
        run.cv_generation_debug_json,
        run.stage_transition_artifacts_json,
    )
    if has_evidence is None:
        has_evidence = any(str(value or "").strip() for value in evidence_fields)
    if has_evidence:
        return {"run_id": run.run_id, "status": "available", "reason": None, "action": "download"}
    if run.status in {RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.AWAITING_CONTINUE, RunStatus.CANCELLING}:
        return {"run_id": run.run_id, "status": "not_ready", "reason": "run_in_progress", "action": "wait"}
    return {"run_id": run.run_id, "status": "unavailable", "reason": "artifact_not_available", "action": "inspect_console"}


def get_debug_bundle_availability(
    run_id: str, *_args: Any, **_kwargs: Any
) -> dict[str, Any]:
    run = get_run(run_id)
    if run is None:
        return {
            "run_id": run_id,
            "status": "unavailable",
            "reason": "run_not_found",
            "action": None,
        }
    return _debug_bundle_projection(run)


def record_manual_cv_stage_result(
    *,
    run_id: str,
    run_job_id: str,
    status: str,
    outcome_code: str,
    reason_code: str | None = None,
    manual_selection: dict[str, Any] | None = None,
    recommendation: str | None = None,
    experience_evidence_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist Stage 7 cv-generation outcome for a manual selection without altering ranking."""
    normalized_status = str(status or "").strip()
    mapped_stage_status = {
        "generated": JobStageStatus.GENERATED.value,
        "accepted": JobStageStatus.GENERATED.value,
        "review_required": JobStageStatus.REVIEW_REQUIRED.value,
        "not_validated": JobStageStatus.GENERATED.value,
        "pdf_failed": JobStageStatus.GENERATED.value,
        "validation_failed": JobStageStatus.REJECTED.value,
        "generation_failed": JobStageStatus.BLOCKED.value,
        "persistence_failed": JobStageStatus.BLOCKED.value,
        "pending": JobStageStatus.PENDING.value,
        "failed": JobStageStatus.FAILED.value,
        "blocked": JobStageStatus.BLOCKED.value,
        "rejected": JobStageStatus.REJECTED.value,
    }.get(normalized_status)
    if mapped_stage_status is None:
        raise ValueError(f"invalid_manual_cv_stage_status:{normalized_status}")
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    evidence: dict[str, Any] = {
        "skip_is_terminal_rejection": False,
        "manual_selection": dict(manual_selection or {}),
    }
    if recommendation:
        evidence["recommendation"] = recommendation
    if experience_evidence_summary:
        evidence["experience_evidence_summary"] = dict(experience_evidence_summary)
    with _sqlite_connection(Path(_local_sqlite_path())) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        try:
            conn.execute("BEGIN IMMEDIATE")
            run_row = conn.execute(
                "SELECT run_id, total_jobs, passed_jobs, rejected_jobs FROM pipeline_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if run_row is None:
                raise ValueError("run_not_found")
            job_row = conn.execute(
                "SELECT run_job_id FROM run_jobs WHERE run_id=? AND run_job_id=?",
                (run_id, run_job_id),
            ).fetchone()
            if job_row is None:
                raise ValueError("job_not_found")
            conn.execute(
                """INSERT INTO run_job_stage_results (
                    run_job_id, stage_id, status, outcome_code, reason_code,
                    evidence_json, started_at, finished_at
                ) VALUES (?, 'cv-generation', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_job_id, stage_id) DO UPDATE SET
                    status=excluded.status,
                    outcome_code=excluded.outcome_code,
                    reason_code=excluded.reason_code,
                    evidence_json=excluded.evidence_json,
                    finished_at=excluded.finished_at,
                    row_revision=run_job_stage_results.row_revision+1""",
                (
                    run_job_id,
                    mapped_stage_status,
                    outcome_code,
                    reason_code,
                    json.dumps(evidence, sort_keys=True),
                    now_iso,
                    None if mapped_stage_status == JobStageStatus.PENDING.value else now_iso,
                ),
            )
            conn.execute(
                "UPDATE run_jobs SET current_stage_id='cv-generation', row_revision=row_revision+1 WHERE run_job_id=?",
                (run_job_id,),
            )
            counts = conn.execute(
                """SELECT
                     SUM(r.status IN ('passed','generated')),
                     SUM(r.status IN ('rejected','blocked','failed')),
                     SUM(r.status = 'review_required'),
                     SUM(r.status = 'skipped'),
                     COUNT(*)
                   FROM run_job_stage_results r
                   JOIN run_jobs j ON j.run_job_id=r.run_job_id
                   WHERE j.run_id=? AND r.stage_id='cv-generation'""",
                (run_id,),
            ).fetchone()
            conn.execute(
                """UPDATE run_stage_executions
                   SET passed_count=?, rejected_count=?, review_required_count=?, skipped_count=?,
                       progress_completed=MAX(progress_completed, ?), row_revision=row_revision+1
                   WHERE run_id=? AND stage_id='cv-generation'""",
                (
                    int(counts[0] or 0),
                    int(counts[1] or 0),
                    int(counts[2] or 0),
                    int(counts[3] or 0),
                    int(counts[4] or 0),
                    run_id,
                ),
            )
            usable_cv_job_ids = _usable_cv_job_ids(conn, run_id, metadata_only=True)
            terminal_counts = _terminal_counts_for_run(
                conn,
                run_id,
                usable_cv_job_ids,
                stored_total=run_row["total_jobs"],
                stored_passed=run_row["passed_jobs"],
                stored_rejected=run_row["rejected_jobs"],
            )
            conn.execute(
                """UPDATE pipeline_runs
                   SET passed_jobs=?, rejected_jobs=?, cvs_generated=?, row_revision=row_revision+1
                   WHERE run_id=?""",
                (
                    terminal_counts["passed"],
                    terminal_counts["rejected"],
                    len(usable_cv_job_ids),
                    run_id,
                ),
            )
            _refresh_run_job_result_aggregates_in_conn(
                conn, run_id, run_job_ids=[run_job_id]
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {
        "run_id": run_id,
        "run_job_id": run_job_id,
        "stage_id": "cv-generation",
        "status": mapped_stage_status,
        "outcome_code": outcome_code,
    }


def _stage_snapshot_projection_is_consistent(
    conn: sqlite3.Connection, run_id: str
) -> bool:
    """Check the run-scoped projections required by the incremental snapshot writer."""
    expected_stage_ids = {stage.stage_id for stage in PROTOTYPE_STAGES}
    stage_rows = conn.execute(
        "SELECT stage_id FROM run_stage_executions WHERE run_id=?", (run_id,)
    ).fetchall()
    if {str(row[0]) for row in stage_rows} != expected_stage_ids:
        return False

    job_count = int(
        conn.execute("SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (run_id,)).fetchone()[0]
    )
    contribution_count = int(
        conn.execute(
            """SELECT COUNT(*) FROM run_job_result_contributions c
               JOIN run_jobs j ON j.run_job_id=c.run_job_id WHERE j.run_id=?""",
            (run_id,),
        ).fetchone()[0]
    )
    if contribution_count != job_count:
        return False
    aggregate_row = conn.execute(
        "SELECT stage_totals_json FROM run_job_result_aggregates WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if aggregate_row is None:
        return False

    # Compare the lightweight stage projection with the normalized aggregate,
    # whose per-job contributions are checked above. Recounting every result
    # row here turns each no-op snapshot into a population scan.
    aggregate_totals = _decode_json_or_none(aggregate_row[0])
    if not isinstance(aggregate_totals, dict):
        return False
    stored_counts = {
        str(row[0]): tuple(int(value or 0) for value in row[1:])
        for row in conn.execute(
            """SELECT stage_id, passed_count, rejected_count,
                      review_required_count, skipped_count
               FROM run_stage_executions WHERE run_id=?""",
            (run_id,),
        ).fetchall()
    }
    for stage_id in expected_stage_ids:
        totals = aggregate_totals.get(stage_id)
        totals = totals if isinstance(totals, dict) else {}
        expected = (
            sum(int(totals.get(status, 0) or 0) for status in ("passed", "generated")),
            sum(int(totals.get(status, 0) or 0) for status in ("rejected", "blocked", "failed")),
            int(totals.get("review_required", 0) or 0),
            int(totals.get("skipped", 0) or 0),
        )
        if stored_counts.get(stage_id, (0, 0, 0, 0)) != expected:
            return False
    return True


def _stage_job_cohort_total(
    stage_id: str, block: dict[str, Any], stage_blocks: dict[str, Any], run_total: int
) -> int:
    """Use the job cohort entering this stage, not the entire run input count.

    Ranking accounts for shortlist admissions including scoring-cutoff skips;
    visible CV Generation accounts for ranked jobs including internal gate skips.
    Old snapshots without explicit cohort metadata retain their legacy total.
    """
    def count(value: Any) -> int | None:
        return value if type(value) is int and value >= 0 else None

    def preceding_output(canonical_id: str, key: str) -> int | None:
        for raw_id, previous in stage_blocks.items():
            if canonical_stage_id(str(raw_id)) == canonical_id and isinstance(previous, dict):
                return count(dict(previous.get("output_counts") or {}).get(key))
        return None

    inputs = dict(block.get("input_counts") or {})
    input_key = {
        "enrichment": "normalized_jobs",
        "screening": "enriched_jobs",
        "shortlisting": "passed_jobs",
        "ranking": "ranking_inputs",
        "cv-generation": "analysis_ready_jobs",
    }.get(stage_id)
    total = count(inputs.get(input_key)) if input_key is not None else None
    if stage_id == "ranking":
        admission_counts = dict(dict(block.get("admission_manifest") or {}).get("counts") or {})
        admitted = count(admission_counts.get("shortlist_admitted"))
        if admitted is None:
            admitted = preceding_output("shortlisting", "scoring_shortlist_jobs")
        if admitted is not None:
            total = admitted
    elif stage_id == "cv-generation":
        ranked = preceding_output("ranking", "ranked_jobs")
        if ranked is not None:
            total = ranked
    return total if total is not None else run_total


def _prepare_pipeline_snapshot(run_id: str, summary: dict[str, Any], snapshot_at: datetime.datetime) -> dict[str, Any]:
    snapshot_iso = snapshot_at.isoformat()
    active_stage_ids = {stage.stage_id for stage in PROTOTYPE_STAGES}
    completed_stage_ids = {
        canonical
        for raw_stage_id in list(summary.get("completed_stages") or [])
        # Normalization is an internal step, not a completed Enrichment stage.
        if str(raw_stage_id).strip() != "normalize"
        and (canonical := canonical_stage_id(str(raw_stage_id))) in active_stage_ids
    }
    stage_artifacts = dict(summary.get("stage_transition_artifacts") or {})
    if isinstance(stage_artifacts.get("artifacts"), dict):
        stage_artifacts = dict(stage_artifacts["artifacts"])
    stage_blocks = dict(stage_artifacts.get("stages") or {})
    export_results = [
        dict(row) for row in list(summary.get("export_results") or []) if isinstance(row, dict)
    ]
    stage_ordinal = {stage.stage_id: stage.ordinal for stage in PROTOTYPE_STAGES}
    cv_outcome_stage_ids = {
        "enrichment", "screening", "shortlisting", "ranking", "cv-analysis", "cv-generation"
    }
    summary_total_jobs = int(summary.get("total_jobs") or 0)

    # Precompute serialized stage and job-stage payloads before opening the write lock.
    stage_block_updates: list[tuple[Any, ...]] = []
    for raw_stage_id, block_value in stage_blocks.items():
        stage_id = canonical_stage_id(str(raw_stage_id))
        if stage_id not in active_stage_ids or not isinstance(block_value, dict):
            continue
        block = dict(block_value)
        stage_status = run_stage_status_from_pipeline(str(block.get("status") or ""))
        if str(raw_stage_id).strip() == "normalize" and stage_status.value not in {"failed", "cancelled"}:
            continue
        if stage_status.value == "pending":
            # Future placeholders carry no execution state and must not overwrite live rows.
            continue
        output_counts = dict(block.get("output_counts") or {})
        progress_total = _stage_job_cohort_total(stage_id, block, stage_blocks, summary_total_jobs)
        progress_completed = (
            progress_total
            if stage_status.value in {"succeeded", "warning"}
            else min(progress_total, max([0, *[int(value) for value in output_counts.values() if isinstance(value, int)]]))
        )
        if stage_id == "ranking" and stage_status.value in {"partial", "failed"}:
            # The ranking artifact uses partial/failed for unavailable scores,
            # even after a complete decision pass. Require the score census.
            decision = dict(block.get("decision_summary") or {})
            counts = [decision.get(key) for key in ("valid_count", "unscored_count", "invalid_count")]
            score_rows = dict(block.get("input_counts") or {}).get("ai_scores")
            # Never mistake final_top_n (a configured limit) for work completed.
            progress_completed = min(progress_total, score_rows) if type(score_rows) is int and score_rows >= 0 else 0
            if (
                type(score_rows) is int
                and score_rows > 0
                and all(type(value) is int and value >= 0 for value in counts)
                and sum(counts) == score_rows
            ):
                progress_completed = progress_total
        stage_block_updates.append(
            (
                stage_status.value,
                progress_completed,
                progress_total,
                snapshot_iso,
                stage_status.value,
                snapshot_iso,
                json.dumps(block.get("warnings"), sort_keys=True)
                if block.get("warnings") is not None else None,
                block.get("error_code"),
                block.get("error_message"),
                json.dumps(block.get("evidence_ref"), sort_keys=True)
                if block.get("evidence_ref") is not None else None,
                run_id,
                stage_id,
            )
        )
    completed_stage_updates = [
        (summary_total_jobs, summary_total_jobs, snapshot_iso, snapshot_iso, run_id, stage_id)
        for stage_id in completed_stage_ids
    ]

    prepared_export_entries: list[tuple[int, str, str, Any, Any, str]] = []
    for result_row in export_results:
        outcome = dict(result_row.get("job_outcome") or {})
        job_key = str(outcome.get("job_key") or "")
        if not job_key.startswith("input:"):
            continue
        try:
            source_index = int(job_key.split(":", 1)[1])
        except ValueError:
            continue
        stage_id = canonical_stage_id(str(outcome.get("stage") or ""))
        if stage_id not in stage_ordinal:
            continue
        cv_analysis = (
            result_row.get("cv_analysis")
            if isinstance(result_row.get("cv_analysis"), dict)
            else {}
        )
        job_status = job_stage_status_from_outcome(
            str(outcome.get("outcome") or ""), stage_id
        )
        evidence = {
            "evidence_ref": outcome.get("evidence_ref"),
            "skip_is_terminal_rejection": False,
            "pipeline_status": result_row.get("pipeline_status"),
            "recommendation": (
                result_row.get("fit_classification")
                or result_row.get("recommendation")
                or cv_analysis.get("fit_classification")
            ),
            "ranking_fit_label": result_row.get("ranking_fit_label")
            or cv_analysis.get("ranking_fit_label"),
            "experience_evidence_summary": result_row.get("experience_evidence_summary")
            or cv_analysis.get("experience_evidence_summary")
            or {},
            "failure_diagnostic": result_row.get("failure_diagnostic"),
        }
        prepared_export_entries.append(
            (
                source_index,
                stage_id,
                job_status.value,
                outcome.get("outcome"),
                outcome.get("reason_code"),
                json.dumps(evidence, sort_keys=True),
            )
        )

    return {
        'snapshot_iso': snapshot_iso,
        'active_stage_ids': active_stage_ids,
        'completed_stage_ids': completed_stage_ids,
        'stage_artifacts': stage_artifacts,
        'stage_blocks': stage_blocks,
        'export_results': export_results,
        'stage_ordinal': stage_ordinal,
        'cv_outcome_stage_ids': cv_outcome_stage_ids,
        'summary_total_jobs': summary_total_jobs,
        'stage_block_updates': stage_block_updates,
        'completed_stage_updates': completed_stage_updates,
        'prepared_export_entries': prepared_export_entries,
        'prepared_export_source_indexes': tuple(
            sorted({entry[0] for entry in prepared_export_entries})
        ),
        'stage_record_deltas': (
            summary.get('stage_record_deltas')
            if isinstance(summary.get('stage_record_deltas'), list)
            else None
        ),
    }


def _resolve_stage_record_deltas_in_conn(
    conn: sqlite3.Connection,
    run_id: str,
    stage_record_deltas: Any,
    *,
    active_stage_ids: set[str],
) -> list[tuple[int, str, str, Any, Any, str]] | None:
    """Validate producer-owned stage deltas and resolve identities inside the writer transaction."""
    if not isinstance(stage_record_deltas, list) or len(stage_record_deltas) != 1:
        return None
    delta = stage_record_deltas[0]
    if not isinstance(delta, dict):
        return None
    stage_id = str(delta.get("stage_id") or "").strip()
    if (
        delta.get("schema_version") != "stage_record_delta.v1"
        or delta.get("complete") is not True
        or stage_id != "screening"
        or stage_id not in active_stage_ids
    ):
        return None
    affected_values = delta.get("affected_run_job_ids")
    records = delta.get("records")
    if not isinstance(affected_values, list) or not affected_values or not isinstance(records, list):
        return None
    affected_ids = [str(value or "").strip() for value in affected_values]
    if any(not value for value in affected_ids) or len(set(affected_ids)) != len(affected_ids):
        return None
    if (
        not records
        or len(records) != len(affected_ids)
        or delta.get("record_count") != len(records)
    ):
        return None

    normalized_records: list[tuple[str, str, str, Any, Any, str]] = []
    seen_record_ids: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            return None
        run_job_id = str(record.get("run_job_id") or "").strip()
        record_stage_id = str(record.get("stage_id") or "").strip()
        status = str(record.get("status") or "").strip()
        outcome_code = record.get("outcome_code")
        reason_code = record.get("reason_code")
        evidence = record.get("evidence")
        if (
            not run_job_id
            or run_job_id in seen_record_ids
            or record_stage_id != stage_id
            or status not in {"passed", "rejected"}
            or not isinstance(outcome_code, str)
            or (reason_code is not None and not isinstance(reason_code, str))
            or not isinstance(evidence, dict)
        ):
            return None
        if status == "passed" and (
            outcome_code not in {"accepted", "advanced"} or reason_code not in {None, "advanced"}
        ):
            return None
        if status == "rejected" and outcome_code != "rejected":
            return None
        seen_record_ids.add(run_job_id)
        normalized_records.append(
            (
                run_job_id,
                stage_id,
                status,
                outcome_code,
                reason_code,
                json.dumps(evidence, ensure_ascii=False, sort_keys=True),
            )
        )
    if seen_record_ids != set(affected_ids):
        return None

    jobs_by_id: dict[str, int] = {}
    for start in range(0, len(affected_ids), 500):
        batch = affected_ids[start : start + 500]
        placeholders = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"SELECT run_job_id, source_index FROM run_jobs WHERE run_id=? "
            f"AND run_job_id IN ({placeholders})",
            (run_id, *batch),
        ).fetchall()
        jobs_by_id.update({str(row[0]): int(row[1]) for row in rows})
    if set(jobs_by_id) != set(affected_ids):
        return None
    return [
        (jobs_by_id[run_job_id], stage_id, status, outcome_code, reason_code, evidence_json)
        for run_job_id, stage_id, status, outcome_code, reason_code, evidence_json in normalized_records
    ]


def persist_pipeline_snapshot(
    run_id: str,
    summary: dict[str, Any],
    *,
    run_status: RunStatus,
    snapshot_at: datetime.datetime,
    _conn: sqlite3.Connection | None = None,
    stage_delta: bool = False,
    defer_run_update: bool = False,
    _prepared_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    prepared_snapshot = _prepared_snapshot or _prepare_pipeline_snapshot(run_id, summary, snapshot_at)
    snapshot_iso = prepared_snapshot['snapshot_iso']
    active_stage_ids = prepared_snapshot['active_stage_ids']
    completed_stage_ids = prepared_snapshot['completed_stage_ids']
    stage_artifacts = prepared_snapshot['stage_artifacts']
    stage_blocks = prepared_snapshot['stage_blocks']
    export_results = prepared_snapshot['export_results']
    stage_ordinal = prepared_snapshot['stage_ordinal']
    cv_outcome_stage_ids = prepared_snapshot['cv_outcome_stage_ids']
    summary_total_jobs = prepared_snapshot['summary_total_jobs']
    stage_block_updates = prepared_snapshot['stage_block_updates']
    completed_stage_updates = prepared_snapshot['completed_stage_updates']
    prepared_export_entries = prepared_snapshot['prepared_export_entries']
    prepared_export_source_indexes = prepared_snapshot.get(
        'prepared_export_source_indexes',
        tuple(sorted({entry[0] for entry in prepared_export_entries})),
    )
    stage_record_deltas = prepared_snapshot.get('stage_record_deltas')
    owns_transaction = _conn is None
    connection_context = (
        nullcontext(_conn)
        if _conn is not None
        else _sqlite_connection(Path(_local_sqlite_path()))
    )
    with connection_context as conn:
        if owns_transaction:
            conn.row_factory = sqlite3.Row
            _require_control_plane_schema(conn)
        run_row = conn.execute(
            """SELECT run_id, total_jobs, passed_jobs, rejected_jobs
               FROM pipeline_runs WHERE run_id=?""",
            (run_id,),
        ).fetchone()
        if run_row is None:
            raise ValueError("run_not_found")
        try:
            if owns_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if stage_delta and stage_record_deltas is not None:
                resolved_delta_entries = _resolve_stage_record_deltas_in_conn(
                    conn,
                    run_id,
                    stage_record_deltas,
                    active_stage_ids=active_stage_ids,
                )
                projections_consistent = _stage_snapshot_projection_is_consistent(conn, run_id)
                canonical_screening_entries = {
                    entry[0]: entry for entry in prepared_export_entries if entry[1] == "screening"
                }
                delta_screening_entries = (
                    {entry[0]: entry for entry in resolved_delta_entries}
                    if resolved_delta_entries is not None
                    else {}
                )
                delta_matches_canonical_screening = (
                    bool(delta_screening_entries)
                    and set(delta_screening_entries).issubset(canonical_screening_entries)
                    and all(
                        delta_screening_entries[source_index] == canonical_screening_entries[source_index]
                        for source_index in delta_screening_entries
                    )
                )
                if (
                    resolved_delta_entries is None
                    or not projections_consistent
                    or not delta_matches_canonical_screening
                ):
                    stage_delta = False
                else:
                    prepared_export_entries = [
                        *[entry for entry in prepared_export_entries if entry[1] != "screening"],
                        *resolved_delta_entries,
                    ]
                    prepared_export_source_indexes = tuple(
                        sorted({entry[0] for entry in prepared_export_entries})
                    )
            elif stage_delta and not _stage_snapshot_projection_is_consistent(conn, run_id):
                # Incremental writes assume the normalized stage and aggregate projections
                # are already complete. Fall back to the canonical rebuild when an older
                # or interrupted writer left either projection partial.
                stage_delta = False
            if not stage_delta:
                for stage in PROTOTYPE_STAGES:
                    conn.execute(
                        """INSERT OR IGNORE INTO run_stage_executions
                           (run_id, stage_id, ordinal, status)
                           VALUES (?, ?, ?, 'pending')""",
                        (run_id, stage.stage_id, stage.ordinal),
                    )
            if stage_block_updates:
                changed_stage_block_updates: list[tuple[Any, ...]] = []
                for values in stage_block_updates:
                    (
                        status_value, progress_completed, progress_total,
                        started_at, terminal_status, finished_at, warning_json,
                        error_code, error_message, evidence_reference, update_run_id,
                        stage_id,
                    ) = values
                    existing = conn.execute(
                        """SELECT status, progress_completed, progress_total, started_at,
                                  finished_at, warning_json, error_code, error_message,
                                  evidence_reference
                           FROM run_stage_executions WHERE run_id=? AND stage_id=?""",
                        (update_run_id, stage_id),
                    ).fetchone()
                    if existing is None:
                        continue
                    next_started = existing[3] or started_at
                    next_finished = (
                        (existing[4] or finished_at)
                        if terminal_status in {"succeeded", "warning", "partial", "failed", "cancelled", "skipped"}
                        else existing[4]
                    )
                    next_values = (
                        status_value, progress_completed, progress_total, next_started,
                        next_finished, warning_json, error_code, error_message,
                        evidence_reference,
                    )
                    if tuple(existing) != next_values:
                        changed_stage_block_updates.append(values)
                stage_block_updates = changed_stage_block_updates
            if stage_block_updates:
                conn.executemany(
                    """UPDATE run_stage_executions SET status=?, progress_completed=?,
                       progress_total=?, started_at=COALESCE(started_at, ?),
                       finished_at=CASE WHEN ? IN ('succeeded','warning','partial','failed','cancelled','skipped')
                                        THEN COALESCE(finished_at, ?) ELSE finished_at END,
                       warning_json=?, error_code=?, error_message=?, evidence_reference=?,
                       row_revision=row_revision+1
                       WHERE run_id=? AND stage_id=?""",
                    stage_block_updates,
                )
            if completed_stage_updates:
                conn.executemany(
                    """UPDATE run_stage_executions SET status='succeeded',
                       progress_completed=CASE WHEN progress_total > 0 THEN progress_total ELSE ? END,
                       progress_total=CASE WHEN progress_total > 0 THEN progress_total ELSE ? END,
                       started_at=COALESCE(started_at, ?), finished_at=COALESCE(finished_at, ?),
                       row_revision=row_revision+1
                       WHERE run_id=? AND stage_id=? AND status IN ('pending','running')""",
                    completed_stage_updates,
                )
            next_stage_id = canonical_stage_id(str(summary.get("next_stage") or ""))
            if (
                run_status is RunStatus.RUNNING
                and next_stage_id in active_stage_ids
                and next_stage_id not in completed_stage_ids
            ):
                conn.execute(
                    """UPDATE run_stage_executions SET status='running',
                       started_at=COALESCE(started_at, ?), finished_at=NULL,
                       row_revision=row_revision+1
                       WHERE run_id=? AND stage_id=? AND status IN ('pending','skipped')""",
                    (snapshot_iso, run_id, next_stage_id),
                )

            if stage_delta:
                # Sparse stage snapshots carry only changed input indexes. Resolve
                # those identities with bounded indexed reads instead of loading
                # every job in the run into Python.
                job_rows = []
                for start in range(0, len(prepared_export_source_indexes), 500):
                    source_index_batch = prepared_export_source_indexes[start : start + 500]
                    if not source_index_batch:
                        continue
                    placeholders = ",".join("?" for _ in source_index_batch)
                    job_rows.extend(
                        conn.execute(
                            f"SELECT run_job_id, source_index, current_stage_id FROM run_jobs "
                            f"WHERE run_id=? AND source_index IN ({placeholders})",
                            (run_id, *source_index_batch),
                        ).fetchall()
                    )
            else:
                job_rows = conn.execute(
                    "SELECT run_job_id, source_index, current_stage_id FROM run_jobs WHERE run_id=?",
                    (run_id,),
                ).fetchall()
            jobs_by_index = {int(row["source_index"]): str(row["run_job_id"]) for row in job_rows}
            current_stage_by_job_id = {
                str(row["run_job_id"]): str(row["current_stage_id"] or "") for row in job_rows
            }

            exported_job_ids = list(
                dict.fromkeys(
                    jobs_by_index[source_index]
                    for source_index, *_ in prepared_export_entries
                    if source_index in jobs_by_index
                )
            )
            existing_result_rows: dict[tuple[str, str], tuple[Any, ...]] = {}
            if exported_job_ids:
                placeholders = ",".join("?" for _ in exported_job_ids)
                existing_result_rows = {
                    (str(row[0]), str(row[1])): tuple(row[2:])
                    for row in conn.execute(
                        f"""SELECT run_job_id, stage_id, status, outcome_code, reason_code, evidence_json
                            FROM run_job_stage_results
                            WHERE run_job_id IN ({placeholders})""",
                        exported_job_ids,
                    ).fetchall()
                }

            prior_stage_rows: list[tuple[str, str, str, str]] = []
            terminal_stage_rows: list[tuple[str, str, str, Any, Any, str, str, str]] = []
            current_stage_updates: list[tuple[str, str]] = []
            affected_result_job_ids: set[str] = set()
            cv_outcomes_may_change = False
            for source_index, stage_id, job_status_val, outcome_val, reason_val, evidence_json in prepared_export_entries:
                run_job_id = jobs_by_index.get(source_index)
                if run_job_id is None:
                    continue
                final_ordinal = stage_ordinal[stage_id]
                for prior_stage in PROTOTYPE_STAGES:
                    if prior_stage.ordinal >= final_ordinal:
                        break
                    if "cv_analysis" not in stage_blocks and prior_stage.stage_id == "cv-analysis":
                        continue
                    prior_key = (run_job_id, prior_stage.stage_id)
                    if prior_key not in existing_result_rows:
                        prior_stage_rows.append(
                            (run_job_id, prior_stage.stage_id, snapshot_iso, snapshot_iso)
                        )
                        affected_result_job_ids.add(run_job_id)
                        if prior_stage.stage_id in cv_outcome_stage_ids:
                            cv_outcomes_may_change = True
                terminal_key = (run_job_id, stage_id)
                expected_terminal = (
                    job_status_val, outcome_val, reason_val, evidence_json
                )
                if existing_result_rows.get(terminal_key) != expected_terminal:
                    terminal_stage_rows.append(
                        (
                            run_job_id,
                            stage_id,
                            job_status_val,
                            outcome_val,
                            reason_val,
                            evidence_json,
                            snapshot_iso,
                            snapshot_iso,
                        )
                    )
                    affected_result_job_ids.add(run_job_id)
                    if stage_id in cv_outcome_stage_ids:
                        cv_outcomes_may_change = True
                if current_stage_by_job_id.get(run_job_id) != stage_id:
                    current_stage_updates.append((stage_id, run_job_id))

            if prior_stage_rows:
                conn.executemany(
                    """INSERT OR IGNORE INTO run_job_stage_results
                       (run_job_id, stage_id, status, outcome_code, reason_code,
                        evidence_json, started_at, finished_at)
                       VALUES (?, ?, 'passed', 'advanced', NULL, '{}', ?, ?)""",
                    prior_stage_rows,
                )
            if terminal_stage_rows:
                conn.executemany(
                    """INSERT INTO run_job_stage_results (
                        run_job_id, stage_id, status, outcome_code, reason_code,
                        evidence_json, started_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_job_id, stage_id) DO UPDATE SET
                        status=excluded.status, outcome_code=excluded.outcome_code,
                        reason_code=excluded.reason_code, evidence_json=excluded.evidence_json,
                        finished_at=excluded.finished_at, row_revision=run_job_stage_results.row_revision+1
                    WHERE run_job_stage_results.status IS NOT excluded.status
                       OR run_job_stage_results.outcome_code IS NOT excluded.outcome_code
                       OR run_job_stage_results.reason_code IS NOT excluded.reason_code
                       OR run_job_stage_results.evidence_json IS NOT excluded.evidence_json""",
                    terminal_stage_rows,
                )
            if current_stage_updates:
                conn.executemany(
                    "UPDATE run_jobs SET current_stage_id=?, row_revision=row_revision+1 WHERE run_job_id=?",
                    current_stage_updates,
                )

            if run_status is RunStatus.CANCELLED:
                cv_outcomes_may_change = True
                affected_result_job_ids.update(
                    _materialize_cancelled_job_results(conn, run_id, snapshot_at)
                )

            should_update_stage_counts = not stage_delta or bool(affected_result_job_ids)
            run_total_jobs = max(0, int(run_row["total_jobs"] or 0))
            all_result_jobs_changed = run_total_jobs > 0 and (
                len(affected_result_job_ids) == run_total_jobs
            )
            result_revision_delta = _refresh_run_job_result_aggregates_in_conn(
                conn,
                run_id,
                run_job_ids=(
                    None
                    if not stage_delta or all_result_jobs_changed
                    else affected_result_job_ids
                ),
                defer_revision_update=True,
                reuse_cv_outcomes=(
                    stage_delta and not all_result_jobs_changed and not cv_outcomes_may_change
                ),
            )
            aggregate_row = conn.execute(
                "SELECT stage_totals_json FROM run_job_result_aggregates WHERE run_id=?",
                (run_id,),
            ).fetchone()
            aggregate_stage_totals = (
                _decode_json_or_none(aggregate_row[0]) if aggregate_row else {}
            )
            aggregate_stage_totals = (
                aggregate_stage_totals if isinstance(aggregate_stage_totals, dict) else {}
            )
            grouped_stage_counts = {}
            if should_update_stage_counts:
                for stage_id, raw_totals in aggregate_stage_totals.items():
                    totals = raw_totals if isinstance(raw_totals, dict) else {}
                    grouped_stage_counts[str(stage_id)] = (
                        sum(int(totals.get(key, 0) or 0) for key in ("passed", "generated")),
                        sum(int(totals.get(key, 0) or 0) for key in ("rejected", "blocked", "failed")),
                        int(totals.get("review_required", 0) or 0),
                        int(totals.get("skipped", 0) or 0),
                        sum(int(count or 0) for count in totals.values()),
                    )
            stage_count_updates = [
                (*grouped_stage_counts.get(stage.stage_id, (0, 0, 0, 0, 0)), run_id, stage.stage_id)
                for stage in PROTOTYPE_STAGES
            ] if should_update_stage_counts else []
            stage_count_sql = """UPDATE run_stage_executions SET passed_count=?, rejected_count=?,
                   review_required_count=?, skipped_count=?,
                   progress_completed=MAX(progress_completed, ?),
                   progress_total=MAX(progress_total, ?), row_revision=row_revision+1
                   WHERE run_id=? AND stage_id=?"""
            stage_count_sql += """ AND (passed_count IS NOT ? OR rejected_count IS NOT ?
                OR review_required_count IS NOT ? OR skipped_count IS NOT ?
                OR progress_completed < ? OR progress_total < ?)"""
            stage_count_updates = [
                (*values[:5], values[4], *values[5:], *values[:4], values[4], values[4])
                for values in stage_count_updates
            ]
            if stage_count_updates:
                conn.executemany(stage_count_sql, stage_count_updates)

            terminal_counts = _terminal_counts_for_run(
                conn,
                run_id,
                None,
                stored_total=run_row["total_jobs"],
                stored_passed=run_row["passed_jobs"],
                stored_rejected=run_row["rejected_jobs"],
            )

            terminal = run_status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}
            if terminal:
                unresolved_stage_status = (
                    "cancelled" if run_status == RunStatus.CANCELLED else
                    "failed" if run_status == RunStatus.FAILED else "skipped"
                )
                conn.execute(
                    """UPDATE run_stage_executions SET status=?, finished_at=COALESCE(finished_at, ?),
                       row_revision=row_revision+1
                       WHERE run_id=? AND status IN ('pending','running')""",
                    (unresolved_stage_status, snapshot_iso, run_id),
                )
            usable_results = int(
                conn.execute(
                    """SELECT COUNT(*) FROM run_job_stage_results r
                       JOIN run_jobs j ON j.run_job_id=r.run_job_id
                       WHERE j.run_id=? AND r.status IN ('passed','generated','review_required')""",
                    (run_id,),
                ).fetchone()[0]
            )
            stage_summary_row = conn.execute(
                """SELECT
                       COUNT(*) AS stage_count,
                       SUM(status = 'partial') AS partial_stage_count,
                       SUM(status IN ('succeeded','warning','partial','failed','cancelled','skipped')) AS completed_stage_count
                   FROM run_stage_executions WHERE run_id=?""",
                (run_id,),
            ).fetchone()
            stage_count = int(stage_summary_row[0] or 0) if stage_summary_row else 0
            partial_stage_count = int(stage_summary_row[1] or 0) if stage_summary_row else 0
            completed_stage_count = int(stage_summary_row[2] or 0) if stage_summary_row else 0
            _decision_status, partial_completion, status_detail = decide_terminal_run(
                orchestration_completed=run_status == RunStatus.SUCCEEDED,
                cancelled=run_status == RunStatus.CANCELLED,
                required_failure=run_status == RunStatus.FAILED,
                unresolved_jobs=0,
                partial_stages=partial_stage_count,
                usable_results=usable_results,
            )
            total_jobs = summary_total_jobs or int(run_row[1] or 0) or len(jobs_by_index)
            passed_jobs = terminal_counts["passed"]
            if not defer_run_update:
                conn.execute(
                    """UPDATE pipeline_runs SET backend_status=?, finished_at=CASE
                       WHEN ? IN ('cancelled','succeeded','failed') THEN COALESCE(finished_at, ?)
                       ELSE NULL END, total_jobs=?, passed_jobs=?,
                       rejected_jobs=?, cvs_generated=?, progress_completed=?, progress_total=?,
                       partial_completion=?, status_detail=?, job_result_revision=job_result_revision+?,
                       row_revision=row_revision+1
                       WHERE run_id=?""",
                    (
                        run_status.value,
                        run_status.value,
                        snapshot_iso,
                        total_jobs,
                        passed_jobs,
                        terminal_counts["rejected"],
                        int(summary.get("cvs_generated") or 0),
                        completed_stage_count,
                        max(len(PROTOTYPE_STAGES), stage_count),
                        int(partial_completion if terminal else False),
                        status_detail if terminal else run_status.value,
                        result_revision_delta,
                        run_id,
                    ),
                )
            if owns_transaction:
                conn.commit()
        except Exception:
            if owns_transaction:
                conn.rollback()
            raise
    if defer_run_update:
        return {
            "run_id": run_id,
            "status": run_status.value,
            "total_jobs": total_jobs,
            "passed_jobs": passed_jobs,
            "rejected_jobs": terminal_counts["rejected"],
            "cvs_generated": int(summary.get("cvs_generated") or 0),
            "progress_completed": completed_stage_count,
            "progress_total": max(len(PROTOTYPE_STAGES), stage_count),
            "partial_completion": bool(partial_completion if terminal else False),
            "status_detail": status_detail if terminal else run_status.value,
            "finished_at": snapshot_iso if terminal else None,
            "_job_result_revision_delta": result_revision_delta,
        }
    return {"run_id": run_id, "status": run_status.value}
