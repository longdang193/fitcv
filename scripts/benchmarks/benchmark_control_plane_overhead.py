"""Repeatable fixed-data baseline benchmark for control-plane storage & LLM transport overhead.

Covers:
  - Storage reads: query_run_jobs (unfiltered & filtered pages with CV PDF blobs),
    get_process_events (Console pagination with deliveries, conflicts, and journal files),
    get_run_detail, and list_runs.
  - Storage writes: update_run_status and persist_pipeline_snapshot with BEGIN IMMEDIATE
    write-lock duration and DDL/statement counts.
  - LLM transport: multi-stage workload (ranking via run_ai_scoring, enrichment via enrich_job,
    and CV workflow via cv_workflow.runtime._invoke_agent) against a local mock HTTP server,
    measuring httpx.Client creations, closures, and accepted TCP connections.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import platform
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
import tracemalloc
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


def _percentile(values: list[float], percentile: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    position = (len(ordered) - 1) * percentile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * weight


def _value_byte_length(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, (bytes, bytearray, memoryview)):
        return len(value)
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, (int, float)):
        return 8
    return len(str(value).encode("utf-8"))


class _TrackedCursor(sqlite3.Cursor):
    def _record_rows(self, rows: list[Any]) -> None:
        conn = self.connection
        if not isinstance(conn, _TrackedConnection):
            return
        conn._metrics["rows_returned"] += len(rows)
        if conn._lock_started_at is not None:
            conn._metrics["in_lock_rows_returned"] += len(rows)
        col_names = [str(desc[0] or "") for desc in (self.description or ())]
        pdf_idx = col_names.index("pdf_content_blob") if "pdf_content_blob" in col_names else -1
        for row in rows:
            try:
                values = tuple(row)
            except TypeError:
                values = (row,)
            row_bytes = sum(_value_byte_length(v) for v in values)
            conn._metrics["payload_bytes_returned"] += row_bytes
            if conn._lock_started_at is not None:
                conn._metrics["in_lock_payload_bytes_returned"] += row_bytes
            if 0 <= pdf_idx < len(values):
                conn._metrics["pdf_blob_bytes_returned"] += _value_byte_length(values[pdf_idx])

    def fetchone(self) -> Any:
        row = super().fetchone()
        if row is not None:
            self._record_rows([row])
        return row

    def fetchmany(self, size: int | None = None) -> list[Any]:
        rows = super().fetchmany(size) if size is not None else super().fetchmany()
        if rows:
            self._record_rows(rows)
        return rows

    def fetchall(self) -> list[Any]:
        rows = super().fetchall()
        if rows:
            self._record_rows(rows)
        return rows

    def __next__(self) -> Any:
        row = super().__next__()
        self._record_rows([row])
        return row


class _TrackedConnection(sqlite3.Connection):
    def __init__(self, *args: Any, metrics: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._metrics = metrics
        self._lock_started_at: float | None = None
        super().set_trace_callback(self._on_trace)

    def cursor(self, factory: Any = None) -> sqlite3.Cursor:
        return super().cursor(factory or _TrackedCursor)

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        normalized = sql.lstrip().upper()
        if normalized.startswith("BEGIN IMMEDIATE"):
            started = time.perf_counter()
            cursor = self.cursor().execute(sql, parameters)
            acquired = time.perf_counter()
            self._metrics["writer_wait_ms_total"] += (acquired - started) * 1000.0
            self._metrics["writer_wait_ms_max"] = max(
                self._metrics["writer_wait_ms_max"], (acquired - started) * 1000.0
            )
            self._lock_started_at = acquired
            return cursor
        cursor = self.cursor().execute(sql, parameters)
        if normalized.startswith(("COMMIT", "ROLLBACK")):
            self._finish_write_lock()
        return cursor

    def commit(self) -> None:
        super().commit()
        self._finish_write_lock()

    def rollback(self) -> None:
        super().rollback()
        self._finish_write_lock()

    def _finish_write_lock(self) -> None:
        if self._lock_started_at is None:
            return
        elapsed_ms = (time.perf_counter() - self._lock_started_at) * 1000.0
        self._metrics["begin_immediate_locks"] += 1
        self._metrics["write_lock_ms_total"] += elapsed_ms
        self._metrics["write_lock_ms_max"] = max(self._metrics["write_lock_ms_max"], elapsed_ms)
        self._lock_started_at = None

    def executemany(self, sql: str, seq_of_parameters: Any, /) -> sqlite3.Cursor:
        return self.cursor().executemany(sql, seq_of_parameters)

    def set_trace_callback(self, callback: Any) -> None:
        # Preserve internal measurement trace callback if callers do not install one.
        if callback is None:
            super().set_trace_callback(self._on_trace)
        else:
            def _combined(stmt: str) -> None:
                self._on_trace(stmt)
                callback(stmt)
            super().set_trace_callback(_combined)

    def _on_trace(self, statement: str) -> None:
        normalized = statement.lstrip().upper()
        self._metrics["sql_statements_total"] += 1
        if normalized.startswith("PRAGMA"):
            self._metrics["sql_pragma_statements"] += 1
        else:
            self._metrics["sql_statements_non_pragma"] += 1
        if normalized.startswith(("CREATE ", "ALTER ", "DROP ")):
            self._metrics["sql_ddl_statements"] += 1
        elif normalized.startswith("SELECT"):
            self._metrics["sql_select_statements"] += 1
            if self._lock_started_at is not None:
                self._metrics["in_lock_sql_select_statements"] += 1
        elif normalized.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")):
            self._metrics["sql_dml_statements"] += 1
            if self._lock_started_at is not None:
                self._metrics["in_lock_sql_dml_statements"] += 1



@contextmanager
def _measure_sqlite(sqlite_store: Any) -> Iterator[dict[str, Any]]:
    metrics: dict[str, Any] = {
        "connections_opened": 0,
        "sql_statements_total": 0,
        "sql_statements_non_pragma": 0,
        "sql_pragma_statements": 0,
        "sql_ddl_statements": 0,
        "sql_select_statements": 0,
        "sql_dml_statements": 0,
        "rows_returned": 0,
        "payload_bytes_returned": 0,
        "pdf_blob_bytes_returned": 0,
        "in_lock_sql_select_statements": 0,
        "in_lock_sql_dml_statements": 0,
        "in_lock_rows_returned": 0,
        "in_lock_payload_bytes_returned": 0,
        "begin_immediate_locks": 0,
        "writer_wait_ms_total": 0.0,
        "writer_wait_ms_max": 0.0,
        "write_lock_ms_total": 0.0,
        "write_lock_ms_max": 0.0,
    }
    original_connect = sqlite_store.sqlite3.connect

    def tracked_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        metrics["connections_opened"] += 1
        kwargs.setdefault("factory", lambda *cargs, **ckwargs: _TrackedConnection(*cargs, metrics=metrics, **ckwargs))
        return original_connect(*args, **kwargs)

    sqlite_store.sqlite3.connect = tracked_connect  # type: ignore[method-assign]
    tracemalloc.start()
    started = time.perf_counter()
    try:
        yield metrics
    finally:
        metrics["latency_ms"] = (time.perf_counter() - started) * 1000.0
        _current, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        metrics["peak_memory_bytes"] = peak_bytes
        sqlite_store.sqlite3.connect = original_connect  # type: ignore[method-assign]


def _synthetic_jobs(size: int) -> list[dict[str, Any]]:
    titles = (
        "Analytics Data Engineer",
        "Senior Backend Engineer",
        "Retail Analytics Intern",
        "AI Platform Engineer",
        "Product Operations Analyst",
    )
    locations = ("Berlin, Germany", "Munich, Germany", "Remote, EU", "Hamburg, Germany")
    return [
        {
            "title": f"{titles[idx % len(titles)]} #{idx:04d}",
            "job_url": f"https://jobs.benchmark.test/job/{idx:05d}",
            "company": f"Benchmark Corp {idx % 20}",
            "location": locations[idx % len(locations)],
            "work_mode": "hybrid" if idx % 2 == 0 else "remote",
            "language": "English",
            "seniority": "mid" if idx % 3 else "senior",
            "role_family": "engineering",
            "domain": "analytics",
            "required_skills": ["Python", "SQL", "FastAPI", "SQLite"],
            "raw_job_fingerprint": f"fp-{idx:05d}",
            "ai_score": round(0.95 - (idx % 100) * 0.005, 4),
            "score_status": "valid",
            "description": f"Synthetic fixed benchmark description for job {idx}. " * 8,
        }
        for idx in range(size)
    ]


def _seed_storage_db(
    sqlite_store: Any,
    db_path: Path,
    event_history_dir: Path,
    *,
    run_sizes: list[int],
    pdf_blob_bytes: int,
    cv_jobs_per_run: int,
    console_event_count: int,
    console_delivery_count: int,
    console_conflict_count: int,
    console_journal_count: int,
) -> dict[str, Any]:
    from fitcv.enrich import _ensure_sqlite_run_structured_jobs_table
    from fitcv_cp.models import PipelineRun, RunStatus
    from fitcv_cp.run_artifact_contracts import build_final_cv_evidence_envelope

    os.environ["FITCV_CP_SQLITE_PATH"] = str(db_path)
    os.environ["FITCV_CP_LOCAL_EVENT_HISTORY_DIR"] = str(event_history_dir)
    sqlite_store.initialize_control_plane_database(
        db_path,
        db_path.with_name("missing-candidate-profile.yaml"),
    )

    base_time = datetime.datetime(2026, 1, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
    pdf_payload = b"%PDF-1.4\n" + (b"0123456789ABCDEF" * max(1, (pdf_blob_bytes - 9) // 16))
    pdf_checksum = hashlib.sha256(pdf_payload).hexdigest()
    md_payload = b"# Synthetic CV\n\n- Experience in Python and SQL\n"
    md_checksum = hashlib.sha256(md_payload).hexdigest()

    run_ids: dict[int, str] = {}
    for offset, size in enumerate(run_sizes):
        run_id = f"bench-run-{size}"
        run_ids[size] = run_id
        jobs = _synthetic_jobs(size)
        export_results = [
            {
                "job_url": job["job_url"],
                "raw_job_fingerprint": job["raw_job_fingerprint"],
                "pipeline_status": "generated" if idx < cv_jobs_per_run else ("passed" if idx % 2 == 0 else "rejected"),
                "scores": {
                    "ai_score": job["ai_score"],
                    "score_status": "valid",
                    "baseline_rank": idx + 1,
                    "final_rank": idx + 1,
                },
                "job_outcome": {
                    "job_key": f"input:{idx}",
                    "stage": "cv_generation" if idx < cv_jobs_per_run else "screening",
                    "outcome": "generated" if idx < cv_jobs_per_run else ("passed" if idx % 2 == 0 else "rejected"),
                    "reason_code": "bench_ok",
                },
            }
            for idx, job in enumerate(jobs)
        ]
        run = PipelineRun(
            run_id=run_id,
            run_name=f"Benchmark Run {size}",
            status=RunStatus.SUCCEEDED,
            triggered_by="benchmark",
            trigger_source="benchmark",
            jobs_path="benchmark.json",
            config_path="benchmark.yaml",
            created_at=base_time + datetime.timedelta(minutes=offset),
            started_at=base_time + datetime.timedelta(minutes=offset),
            finished_at=base_time + datetime.timedelta(minutes=offset, seconds=30),
            total_jobs=size,
            passed_filter=size // 2,
            rejected_jobs=size - (size // 2),
            cvs_generated=min(size, cv_jobs_per_run),
            progress_completed=7,
            progress_total=7,
            results_export_json=json.dumps({"results": export_results}),
            settings_used_json=json.dumps({"pipeline": {"final_top_n": cv_jobs_per_run}}),
        )
        created = sqlite_store.create_run_bundle(
            run,
            input_resource={
                "original_filename": f"jobs-{size}.json",
                "media_type": "application/json",
                "jobs_snapshot_json": json.dumps(jobs),
                "jobs_manifest_json": "{}",
                "candidate_profile_name": "Benchmark Profile",
                "candidate_profile_json": json.dumps({"name": "Benchmark"}),
                "settings_revision": "bench-rev-1",
                "settings_snapshot_json": json.dumps({"pipeline": {"final_top_n": cv_jobs_per_run}}),
            },
            jobs=jobs,
        )
        run_job_ids = created["run_job_ids"]
        with sqlite_store._sqlite_connection(db_path) as conn:
            _ensure_sqlite_run_structured_jobs_table(conn)
            conn.executemany(
                """INSERT INTO run_job_stage_results
                   (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json, started_at, finished_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        run_job_id,
                        "cv-generation" if idx < cv_jobs_per_run else "screening",
                        "generated" if idx < cv_jobs_per_run else ("passed" if idx % 2 == 0 else "rejected"),
                        "generated" if idx < cv_jobs_per_run else ("passed" if idx % 2 == 0 else "rejected"),
                        "bench_reason",
                        json.dumps({"skip_is_terminal_rejection": False, "recommendation": "strong_fit"}),
                        base_time.isoformat(),
                        base_time.isoformat(),
                    )
                    for idx, run_job_id in enumerate(run_job_ids)
                ],
            )
            conn.executemany(
                "UPDATE run_jobs SET current_stage_id=? WHERE run_job_id=?",
                [
                    ("cv-generation" if idx < cv_jobs_per_run else "screening", run_job_id)
                    for idx, run_job_id in enumerate(run_job_ids)
                ],
            )
            conn.executemany(
                """INSERT INTO run_structured_jobs
                   (run_id, job_url, payload_json, enriched_at)
                   VALUES (?, ?, ?, ?)""",
                [
                    (
                        run_id,
                        jobs[idx]["job_url"],
                        json.dumps({
                            "run_job_id": run_job_id,
                            "job_url": jobs[idx]["job_url"],
                            "raw_job_fingerprint": jobs[idx]["raw_job_fingerprint"],
                            "location": jobs[idx]["location"],
                            "location_type": jobs[idx]["work_mode"],
                            "seniority": jobs[idx]["seniority"],
                            "job_family": jobs[idx]["role_family"],
                            "domain": jobs[idx]["domain"],
                            "required_skills_canonical": ["python", "sql"],
                            "ai_score": jobs[idx]["ai_score"],
                            "score_status": "valid",
                        }),
                        base_time.isoformat(),
                    )
                    for idx, run_job_id in enumerate(run_job_ids)
                ],
            )
            for idx in range(min(size, cv_jobs_per_run)):
                run_job_id = run_job_ids[idx]
                version_id = f"cv-{size}-{idx:03d}"
                evidence = build_final_cv_evidence_envelope(
                    artifact_version_id=version_id,
                    content_checksum=md_checksum,
                    stored_artifact_version_id=version_id,
                    stored_content_checksum=md_checksum,
                    run_job_id=run_job_id,
                    trace_id=f"trace-{idx}",
                    render_acceptance={
                        "render_status": "pass",
                        "artifact_checksum": pdf_checksum,
                        "artifact_content_sha256": pdf_checksum,
                        "content_sha256": md_checksum,
                        "artifact_byte_length": len(pdf_payload),
                        "page_count": 1,
                        "page_geometry": {"pages": 1, "width": 595, "height": 842, "rotation": 0},
                        "renderer_contract_version": "fitcv_native_render_v1",
                        "template_sha256": "0" * 64,
                        "render_config_fingerprint": "1" * 64,
                    },
                    artifact_bytes=pdf_payload,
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
                    ) VALUES (?, ?, 1, 'generated', ?, ?, 'text/markdown; charset=utf-8', ?, ?, ?, ?, ?, ?, 'generated', 'eligible', ?, 'application/pdf', ?, ?, ?)""",
                    (
                        version_id,
                        run_job_id,
                        base_time.isoformat(),
                        f"{version_id}.md",
                        len(md_payload),
                        md_checksum,
                        md_payload,
                        run_id,
                        jobs[idx]["job_url"],
                        json.dumps(evidence),
                        f"{version_id}.pdf",
                        len(pdf_payload),
                        pdf_checksum,
                        pdf_payload,
                    ),
                )
                conn.execute(
                    "UPDATE run_jobs SET current_cv_version_id=? WHERE run_job_id=?",
                    (version_id, run_job_id),
                )
            conn.commit()

    # Keep a pristine normalized run for the stage-delta comparison. The query
    # workload above intentionally edits stage rows directly to model its fixture;
    # those edits invalidate the aggregate projection required by delta writes.
    snapshot_run_id = "bench-snapshot-stage-delta-500"
    snapshot_jobs = _synthetic_jobs(500)
    snapshot_run = PipelineRun(
        run_id=snapshot_run_id,
        run_name="Benchmark Snapshot Paths 500",
        status=RunStatus.RUNNING,
        triggered_by="benchmark",
        trigger_source="benchmark",
        jobs_path="benchmark.json",
        config_path="benchmark.yaml",
        created_at=base_time,
        started_at=base_time,
        total_jobs=500,
        progress_completed=0,
        progress_total=7,
    )
    sqlite_store.create_run_bundle(
        snapshot_run,
        input_resource={
            "original_filename": "jobs-snapshot-500.json",
            "media_type": "application/json",
            "jobs_snapshot_json": json.dumps(snapshot_jobs),
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Benchmark Profile",
            "candidate_profile_json": json.dumps({"name": "Benchmark"}),
            "settings_revision": "bench-rev-1",
            "settings_snapshot_json": json.dumps({"pipeline": {"final_top_n": 10}}),
        },
        jobs=snapshot_jobs,
    )

    # Seed Console events, deliveries, SQLite conflicts, and pending journal files on the largest run
    console_run_id = run_ids[max(run_sizes)]
    with sqlite_store._sqlite_connection(db_path) as conn:
        sqlite_store._ensure_process_event_tables(conn)
        for idx in range(console_event_count):
            event_id = f"bench-evt-{idx:05d}"
            recorded_dt = base_time + datetime.timedelta(seconds=idx)
            ev = sqlite_store.build_process_event(
                process_type="pipeline",
                process_id=console_run_id,
                operation="ranking",
                state="recorded",
                level="info",
                message=f"Benchmark event {idx}",
                payload={"idx": idx, "detail": "synthetic console event payload"},
                event_id=event_id,
                recorded_at=recorded_dt,
            )
            sqlite_store._insert_process_event(conn, ev)
            if idx < console_delivery_count:
                # Simulate historical delivery records without any runtime exporter.
                conn.execute("CREATE TABLE IF NOT EXISTS process_event_deliveries (event_id TEXT, sink TEXT, status TEXT)")
                conn.execute("INSERT INTO process_event_deliveries VALUES (?, 'legacy', 'pending')", (event_id,))
        for c_idx in range(console_conflict_count):
            recorded = (base_time + datetime.timedelta(seconds=c_idx)).isoformat()
            conn.execute(
                """INSERT INTO process_event_integrity_conflicts (
                    conflict_id, process_type, process_id, event_id, reason, evidence_json, recorded_at
                ) VALUES (?, 'pipeline', ?, ?, 'fingerprint_mismatch', ?, ?)""",
                (
                    f"bench-conflict-{c_idx:04d}",
                    console_run_id,
                    f"bench-evt-{c_idx:05d}",
                    json.dumps({"existing": "a", "incoming": "b", "blob": "x" * 256}),
                    recorded,
                ),
            )
        conn.commit()

    journal_dir = sqlite_store._process_event_journal_dir("pipeline", console_run_id)
    journal_dir.mkdir(parents=True, exist_ok=True)
    for j_idx in range(console_journal_count):
        ev = sqlite_store.build_process_event(
            process_type="pipeline",
            process_id=console_run_id,
            operation="enrichment",
            state="recorded",
            level="info",
            message=f"Pending journal event {j_idx}",
            payload={"journal_idx": j_idx},
            event_id=f"bench-journal-evt-{j_idx:04d}",
            recorded_at=base_time + datetime.timedelta(seconds=console_event_count + j_idx),
        )
        sqlite_store._write_process_event_journal(ev)

    return {
        "run_ids": run_ids,
        "snapshot_run_id": snapshot_run_id,
        "console_run_id": console_run_id,
        "pdf_blob_bytes_actual": len(pdf_payload),
    }


def _summarize_runs(samples: list[dict[str, Any]]) -> dict[str, Any]:
    latencies = [float(s["latency_ms"]) for s in samples]
    memories = [int(s["peak_memory_bytes"]) for s in samples]
    locks = [float(s["write_lock_ms_total"]) for s in samples]
    return {
        "measured": True,
        "iterations": len(samples),
        "latency_ms": {
            "p50": round(_percentile(latencies, 0.50), 3),
            "p95": round(_percentile(latencies, 0.95), 3),
            "min": round(min(latencies), 3),
            "max": round(max(latencies), 3),
        },
        "writer_lock_ms": {
            "p50": round(_percentile(locks, 0.50), 3),
            "p95": round(_percentile(locks, 0.95), 3),
            "max": round(max(locks), 3),
        },
        "peak_memory_bytes": {
            "median": int(statistics.median(memories)),
            "max": max(memories),
        },
        "sql_statements_total": int(statistics.median(s["sql_statements_total"] for s in samples)),
        "sql_statements_non_pragma": int(statistics.median(s["sql_statements_non_pragma"] for s in samples)),
        "sql_pragma_statements": int(statistics.median(s["sql_pragma_statements"] for s in samples)),
        "sql_ddl_statements": int(statistics.median(s["sql_ddl_statements"] for s in samples)),
        "sql_select_statements": int(statistics.median(s["sql_select_statements"] for s in samples)),
        "sql_dml_statements": int(statistics.median(s["sql_dml_statements"] for s in samples)),
        "sqlite_rows_returned": int(statistics.median(s["rows_returned"] for s in samples)),
        "sqlite_payload_bytes_returned": int(statistics.median(s["payload_bytes_returned"] for s in samples)),
        "pdf_blob_bytes_returned": int(statistics.median(s["pdf_blob_bytes_returned"] for s in samples)),
        "connections_opened": int(statistics.median(s["connections_opened"] for s in samples)),
        "begin_immediate_locks": int(statistics.median(s["begin_immediate_locks"] for s in samples)),
        "write_lock_ms": {
            "p50": round(_percentile(locks, 0.50), 3),
            "p95": round(_percentile(locks, 0.95), 3),
            "max": round(max(locks), 3),
        },
        "writer_wait_ms": {
            "p50": round(_percentile([float(s["writer_wait_ms_total"]) for s in samples], 0.50), 3),
            "p95": round(_percentile([float(s["writer_wait_ms_total"]) for s in samples], 0.95), 3),
            "max": round(max(float(s["writer_wait_ms_max"]) for s in samples), 3),
        },
    }


def _explain_query_plan(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[str]:
    rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    return [str(row[3]) for row in rows]


def _db_page_stats(sqlite_store: Any, db_path: Path) -> dict[str, int]:
    with sqlite_store._sqlite_connection(db_path, read_only=True) as conn:
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    return {
        "page_count": page_count,
        "page_size": page_size,
        "db_bytes": page_count * page_size,
    }


def _benchmark_ranking_reuse_batches(
    sqlite_store: Any,
    *,
    source_run_id: str,
    unique_count: int,
    batch_sizes: tuple[int, ...] = (50, 100, 200),
    warmups: int,
    iterations: int,
) -> dict[str, Any]:
    """Measure batched ranking reuse lookup query/connection budgets across batch sizes."""
    cand_id = "bench-cand-1"
    cfg_fp = "bench-cfg-1"
    pol_fp = "bench-pol-1"
    seeded_fps = [hashlib.sha256(f"bench-rank-hit:{idx}".encode("utf-8")).hexdigest() for idx in range(unique_count)]
    missed_fps = [hashlib.sha256(f"bench-rank-miss:{idx}".encode("utf-8")).hexdigest() for idx in range(unique_count)]
    sqlite_store.store_reusable_stage_entries(
        [
            {
                "stage_id": "ranking_ai_score",
                "input_fingerprint": fp,
                "candidate_identity": cand_id,
                "config_fingerprint": cfg_fp,
                "policy_fingerprint": pol_fp,
                "scope": "succeeded",
                "source_run_id": source_run_id,
                "result_status": "valid",
                "payload": {
                    "job_url": f"https://jobs.example.test/bench/{idx}",
                    "ai_score": 0.85,
                    "fit_label": "strong",
                    "score_status": "valid",
                },
            }
            for idx, fp in enumerate(seeded_fps)
        ]
    )
    half = unique_count // 2
    scenarios: dict[str, list[str]] = {
        "all_hit": list(seeded_fps),
        "mixed": [*seeded_fps[:half], *missed_fps[half:]],
        "all_miss": list(missed_fps),
    }
    fixed_overhead = int(getattr(sqlite_store, "RANKING_REUSE_FIXED_QUERY_OVERHEAD", 1))
    results: dict[str, Any] = {}
    for batch_size in batch_sizes:
        max_indexed = math.ceil(unique_count / batch_size)
        for scenario_name, fps in scenarios.items():
            for _ in range(warmups):
                sqlite_store.lookup_reusable_stage_results(
                    "ranking_ai_score",
                    fps,
                    candidate_identity=cand_id,
                    config_fingerprint=cfg_fp,
                    policy_fingerprint=pol_fp,
                    source_scope="succeeded",
                    limit=unique_count,
                    batch_size=batch_size,
                )
            samples: list[dict[str, Any]] = []
            matched_count = 0
            for _ in range(iterations):
                with _measure_sqlite(sqlite_store) as m:
                    found = sqlite_store.lookup_reusable_stage_results(
                        "ranking_ai_score",
                        fps,
                        candidate_identity=cand_id,
                        config_fingerprint=cfg_fp,
                        policy_fingerprint=pol_fp,
                        source_scope="succeeded",
                        limit=unique_count,
                        batch_size=batch_size,
                    )
                matched_count = len(found)
                samples.append(m)
            summary = _summarize_runs(samples)
            select_count = int(statistics.median(s["sql_select_statements"] for s in samples))
            total_budget = max_indexed + fixed_overhead
            results[f"n_{unique_count}_b_{batch_size}_{scenario_name}"] = {
                **summary,
                "unique_fingerprints": unique_count,
                "batch_size": batch_size,
                "max_indexed_queries_budget": max_indexed,
                "fixed_overhead_queries": fixed_overhead,
                "max_total_select_budget": total_budget,
                "sql_select_statements": select_count,
                "estimated_indexed_queries": max(0, select_count - fixed_overhead),
                "matched_entries": matched_count,
                "within_budget": bool(summary["connections_opened"] <= 1 and select_count <= total_budget),
            }
    return results


def _benchmark_ranking_reuse_preparation(
    sqlite_store: Any,
    *,
    unique_count: int,
    warmups: int,
    iterations: int,
) -> dict[str, Any]:
    """Measure production ranking fingerprint collection and indexed lookup."""
    from fitcv.ai_score import build_ai_score_input_fingerprint
    from fitcv.evidence import build_evidence_projection
    from fitcv.pipeline import _IndexedRankingReuseMapping
    from fitcv.pipeline_stage_runner import prepare_ranking_job_input
    from fitcv.runtime_routing import LlmRouting

    candidate_identity = "bench-cand-1"
    config_fingerprint = "bench-cfg-1"
    policy_fingerprint = "bench-pol-1"
    evidence_items = [
        {
            "schema_version": "candidate-evidence.v1",
            "evidence_id": f"bench-evidence-{idx}",
            "kind": "work_achievement",
            "title": f"Data pipeline project {idx}",
            "text": f"Built Python and SQL data pipelines for production analytics project {idx}.",
            "source_section": "experiences",
            "parent_id": f"bench-experience-{idx}",
            "source_refs": [{"document_id": "synthetic-benchmark-cv"}],
            "evidence_type": "candidate_evidence",
            "name": f"Data pipeline project {idx}",
            "skills": ["Python", "SQL", "data pipelines"],
            "scoring_context": f"Data Engineer production analytics Python SQL pipelines project {idx}",
            "business_value": "Automated reliable analytics delivery",
            "role": "Data Engineer",
            "company": "Example Analytics",
        }
        for idx in range(4)
    ]
    profile = {
        "schema_version": "candidate-profile.v2",
        "name": "Benchmark Candidate",
        "headline": "Data Engineer",
        "skills": [{"name": "Python"}, {"name": "SQL"}, {"name": "Data pipelines"}],
        "years_experience": 8,
        "experiences": [],
        "projects": [],
        "_projected_evidence_pool": evidence_items,
    }
    config = {"pipeline": {"ai_score_top_n": unique_count}, "ranking": {"version": "benchmark-v1"}}
    evidence_projection = build_evidence_projection(profile)
    shortlist = [
        {
            "job_url": f"https://jobs.example.test/benchmark/{idx}",
            "job_title": "Senior Data Engineer",
            "required_skills": ["Python", "SQL", f"data system {idx}"],
            "description": f"Build and operate production data pipelines, benchmark role {idx}.",
            "coverage": {"matched_skills": ["Python", "SQL"]},
        }
        for idx in range(unique_count)
    ]
    # Use the same per-job preparation and exact request fingerprint as the
    # ranking stage. The synthetic route is fingerprinted but never invoked.
    route = LlmRouting("openai_compatible", "https://benchmark.invalid/v1", "responses", "benchmark", 1.0)
    candidate_summary = "Benchmark candidate: senior data engineer with Python, SQL, and production pipeline experience."
    evidence_pool = list(evidence_projection.get("items") or [])
    fingerprint_samples: list[float] = []
    fingerprints: list[str] = []
    for sample_index in range(warmups + iterations):
        started = time.perf_counter()
        prepared_inputs = [prepare_ranking_job_input(job, profile, evidence_pool, config) for job in shortlist]
        fingerprints = list(dict.fromkeys(
            build_ai_score_input_fingerprint(
                job, candidate_summary, [], config, ranking_input=prepared, resolved_route=route,
            )["fingerprint"]
            for job, prepared in zip(shortlist, prepared_inputs, strict=True)
        ))
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if sample_index >= warmups:
            fingerprint_samples.append(elapsed_ms)
    sqlite_store.store_reusable_stage_entries(
        [
            {
                "stage_id": "ranking_ai_score",
                "input_fingerprint": fingerprint,
                "candidate_identity": candidate_identity,
                "config_fingerprint": config_fingerprint,
                "policy_fingerprint": policy_fingerprint,
                "scope": "succeeded",
                "source_run_id": "bench-run-100",
                "result_status": "valid",
                "payload": {
                    "ai_score_input_fingerprint": fingerprint,
                    "ai_score": 0.85,
                    "fit_label": "strong",
                    "score_status": "valid",
                },
            }
            for fingerprint in fingerprints
        ]
    )
    resumed_count = unique_count // 2
    resumed_rows = [
        {
            "ai_score_input_fingerprint": fingerprint,
            "candidate_identity": candidate_identity,
            "config_fingerprint": config_fingerprint,
            "policy_fingerprint": policy_fingerprint,
            "scope": "succeeded",
            "ai_score_row": {
                "ai_score_input_fingerprint": fingerprint,
                "ai_score": 0.85,
                "fit_label": "strong",
                "score_status": "valid",
            },
        }
        for fingerprint in fingerprints[:resumed_count]
    ]
    results: dict[str, Any] = {}
    for scenario, start_stage, snapshot_rows in (
        ("fresh", "normalize", []),
        ("resumed", "ranking", resumed_rows),
        ("ranking_only", "ranking", []),
    ):
        samples: list[dict[str, Any]] = []
        matched_count = 0
        for sample_index in range(warmups + iterations):
            calls = {"count": 0}

            def lookup(*args: Any, **kwargs: Any) -> Any:
                calls["count"] += 1
                return sqlite_store.lookup_reusable_stage_results(*args, **kwargs)

            def prepare() -> tuple[int, int]:
                mapping = _IndexedRankingReuseMapping(
                    snapshot_rows=snapshot_rows,
                    candidate_identity=candidate_identity,
                    config_fingerprint=config_fingerprint,
                    policy_fingerprint=policy_fingerprint,
                    source_scope="succeeded",
                    lookup_fn=lookup,
                    batch_size=100,
                )
                indexed = mapping.prefetch(fingerprints)
                return len(mapping._snapshot_by_fp), len(indexed)

            if sample_index < warmups:
                prepare()
                continue
            fingerprint_elapsed_ms = fingerprint_samples[sample_index - warmups]
            pipeline_started = time.perf_counter()
            with _measure_sqlite(sqlite_store) as metrics:
                snapshot_count, matched_count = prepare()
            pipeline_elapsed_ms = (time.perf_counter() - pipeline_started) * 1000.0
            metrics["preparation_calls"] = calls["count"]
            metrics["input_fingerprints"] = unique_count
            metrics["snapshot_fingerprints"] = snapshot_count
            metrics["ranking_fingerprint_evidence_ms"] = fingerprint_elapsed_ms
            metrics["pipeline_lookup_mapping_ms"] = pipeline_elapsed_ms
            metrics["ranking_preparation_plus_lookup_total_ms"] = fingerprint_elapsed_ms + pipeline_elapsed_ms
            samples.append(metrics)
        metric_summary = _summarize_runs(samples)
        results[scenario] = {
            **metric_summary,
            "ranking_fingerprint_evidence_ms": {
                "p50": round(_percentile([float(sample["ranking_fingerprint_evidence_ms"]) for sample in samples], 0.50), 3),
                "p95": round(_percentile([float(sample["ranking_fingerprint_evidence_ms"]) for sample in samples], 0.95), 3),
                "max": round(max(float(sample["ranking_fingerprint_evidence_ms"]) for sample in samples), 3),
            },
            "pipeline_lookup_mapping_ms": {
                "p50": round(_percentile([float(sample["pipeline_lookup_mapping_ms"]) for sample in samples], 0.50), 3),
                "p95": round(_percentile([float(sample["pipeline_lookup_mapping_ms"]) for sample in samples], 0.95), 3),
                "max": round(max(float(sample["pipeline_lookup_mapping_ms"]) for sample in samples), 3),
            },
            "ranking_preparation_plus_lookup_total_ms": {
                "p50": round(_percentile([float(sample["ranking_preparation_plus_lookup_total_ms"]) for sample in samples], 0.50), 3),
                "p95": round(_percentile([float(sample["ranking_preparation_plus_lookup_total_ms"]) for sample in samples], 0.95), 3),
                "max": round(max(float(sample["ranking_preparation_plus_lookup_total_ms"]) for sample in samples), 3),
            },
            "production_boundary": "prepare_ranking_job_input and build_ai_score_input_fingerprint, then _IndexedRankingReuseMapping.prefetch",
            "pipeline_start_stage": start_stage,
            "unique_input_fingerprints": unique_count,
            "ranking_shortlist_jobs": len(shortlist),
            "candidate_profile_evidence_items": len(evidence_projection.get("items") or []),
            "collected_fingerprints": len(fingerprints),
            "snapshot_fingerprints": resumed_count if scenario == "resumed" else 0,
            "matched_entries": matched_count,
            "preparation_calls": int(statistics.median(sample["preparation_calls"] for sample in samples)),
            "fingerprints_prepared": int(statistics.median(sample["input_fingerprints"] for sample in samples)),
        }
    return results


def _benchmark_snapshot_paths(
    sqlite_store: Any,
    *,
    run_id: str,
    job_count: int,
    warmups: int,
    iterations: int,
) -> dict[str, Any]:
    """Compare atomic worker stage deltas with the full-snapshot compatibility writer."""
    from fitcv_cp.models import RunStatus

    timestamp = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    summary = {
        "total_jobs": job_count,
        "passed_filter": job_count // 2,
        "rejected_jobs": job_count - (job_count // 2),
        "completed_stages": ["enrichment", "screening"],
        "stage_transition_artifacts": {
            "stages": {"screening": {"status": "completed", "output_counts": {"passed": job_count // 2}}}
        },
        "export_results": [
            {
                "job_url": f"https://jobs.benchmark.test/job/{idx:05d}",
                "pipeline_status": "passed" if idx % 2 == 0 else "rejected",
                "job_outcome": {
                    "job_key": f"input:{idx}",
                    "stage": "screening",
                    "outcome": "passed" if idx % 2 == 0 else "rejected",
                    "reason_code": "bench_snapshot",
                },
            }
            for idx in range(job_count)
        ],
    }

    def apply_result_revision(revision: int) -> None:
        # Alternate every job's persisted outcome on each call so every measured
        # write has 500 actual result changes instead of replaying an identical snapshot.
        outcome_a, outcome_b = ("passed", "rejected") if revision % 2 == 0 else ("rejected", "passed")
        for idx, row in enumerate(summary["export_results"]):
            outcome = outcome_a if idx % 2 == 0 else outcome_b
            row["pipeline_status"] = outcome
            row["job_outcome"]["outcome"] = outcome

    mutation_revision = 0

    def persist_changed_revision(persist: Any) -> None:
        nonlocal mutation_revision
        apply_result_revision(mutation_revision)
        persist()
        mutation_revision += 1

    def atomic_stage_delta() -> None:
        result = sqlite_store.commit_run_lifecycle_transition(
            run_id,
            status=RunStatus.RUNNING,
            progress_completed=2,
            progress_total=7,
            snapshot_summary=summary,
            snapshot_stage_delta=True,
            snapshot_status=RunStatus.RUNNING,
            snapshot_at=timestamp,
        )
        if result.get("persistence_status") != "persisted":
            raise RuntimeError(f"atomic stage-delta persistence failed: {result}")

    def full_snapshot_compatibility() -> None:
        sqlite_store.persist_pipeline_snapshot(
            run_id,
            summary,
            run_status=RunStatus.RUNNING,
            snapshot_at=timestamp,
            stage_delta=False,
        )

    paths = {
        "atomic_worker_stage_delta": atomic_stage_delta,
        "full_snapshot_compatibility": full_snapshot_compatibility,
    }
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        if not sqlite_store._stage_snapshot_projection_is_consistent(conn, run_id):
            raise RuntimeError("controlled snapshot run is not eligible for atomic stage-delta persistence")
    measurements: dict[str, Any] = {}
    semantic_rows: dict[str, list[tuple[str, str, str]]] = {}
    for path_name, persist in paths.items():
        mutation_revision = 0
        for _ in range(warmups):
            persist_changed_revision(persist)
        samples: list[dict[str, Any]] = []
        for _ in range(iterations):
            with _measure_sqlite(sqlite_store) as metrics:
                persist_changed_revision(persist)
            samples.append(metrics)
        measurements[path_name] = _summarize_runs(samples)

        page_size = 50
        first_page = sqlite_store.query_run_jobs(
            run_id, page=1, page_size=page_size, stage="all", result_bucket="all", sort="score_desc"
        )
        items = list(first_page["items"])
        for page in range(2, math.ceil(job_count / page_size) + 1):
            items.extend(
                sqlite_store.query_run_jobs(
                    run_id,
                    page=page,
                    page_size=page_size,
                    stage="all",
                    result_bucket="all",
                    sort="score_desc",
                )["items"]
            )
        semantic_rows[path_name] = sorted(
            (
                str(item.get("run_job_id") or ""),
                str(item.get("stage_id") or ""),
                str(item.get("status") or item.get("pipeline_status") or "").lower(),
            )
            for item in items
        )
        measurements[path_name]["returned_jobs_for_semantics"] = len(items)
        measurements[path_name]["matched_jobs_for_semantics"] = int(first_page["total"])

    unchanged_replay: dict[str, Any] = {}
    for path_name, persist in paths.items():
        samples = []
        for _ in range(iterations):
            with _measure_sqlite(sqlite_store) as metrics:
                persist()
            samples.append(metrics)
        unchanged_replay[path_name] = _summarize_runs(samples)

    delta_metrics = measurements["atomic_worker_stage_delta"]
    compatibility_metrics = measurements["full_snapshot_compatibility"]
    measurements["result_semantics"] = {
        "changed_result_mutation_volume_per_write": job_count,
        "measured_writes_per_path": iterations,
        "unchanged_replay_measured_separately": True,
        "atomic_worker_stage_delta": {
            "matched_jobs": delta_metrics.pop("matched_jobs_for_semantics"),
            "returned_jobs": delta_metrics.pop("returned_jobs_for_semantics"),
        },
        "full_snapshot_compatibility": {
            "matched_jobs": compatibility_metrics.pop("matched_jobs_for_semantics"),
            "returned_jobs": compatibility_metrics.pop("returned_jobs_for_semantics"),
        },
        "read_model_projection_matches": semantic_rows["atomic_worker_stage_delta"]
        == semantic_rows["full_snapshot_compatibility"],
    }
    valid_counts = all(
        result["matched_jobs"] == job_count and result["returned_jobs"] == job_count
        for result in measurements["result_semantics"].values()
        if isinstance(result, dict)
    )
    if not valid_counts or not measurements["result_semantics"]["read_model_projection_matches"]:
        raise AssertionError(f"snapshot path result semantics differ: {measurements['result_semantics']}")
    measurements["unchanged_replay"] = unchanged_replay
    return measurements


def _measure_snapshot_call(sqlite_store: Any, persist: Any) -> dict[str, Any]:
    """Measure snapshot preparation before the measured lifecycle writer opens its DB connection."""
    original_connection = sqlite_store._sqlite_connection
    call_started = time.perf_counter()
    metrics: dict[str, Any] = {}
    owner_thread = threading.get_ident()

    @contextmanager
    def timed_connection(*args: Any, **kwargs: Any) -> Iterator[Any]:
        if threading.get_ident() == owner_thread and "snapshot_preparation_ms" not in metrics:
            metrics["snapshot_preparation_ms"] = (time.perf_counter() - call_started) * 1000.0
        with original_connection(*args, **kwargs) as conn:
            yield conn

    sqlite_store._sqlite_connection = timed_connection
    try:
        with _measure_sqlite(sqlite_store) as sql_metrics:
            persist()
        metrics.update(sql_metrics)
        return metrics
    finally:
        sqlite_store._sqlite_connection = original_connection


def _benchmark_snapshot_change_workloads(
    sqlite_store: Any,
    *,
    run_ids: dict[int, str],
    warmups: int,
    iterations: int,
    concurrent_activity: bool,
    heartbeat_run_id: str,
) -> dict[str, Any]:
    """Measure sparse, mixed, and full atomic lifecycle snapshot changes."""
    from fitcv_cp.models import RunStatus

    results: dict[str, Any] = {}
    for size, run_id in run_ids.items():
        for density, fraction in (("sparse", 0.01), ("mixed", 0.50), ("full", 1.0)):
            changed_count = max(1, int(size * fraction))
            baseline = [
                {
                    "job_url": f"https://jobs.benchmark.test/job/{idx:05d}",
                    "pipeline_status": "passed" if idx % 2 == 0 else "rejected",
                    "job_outcome": {
                        "job_key": f"input:{idx}",
                        "stage": "screening",
                        "outcome": "passed" if idx % 2 == 0 else "rejected",
                        "reason_code": "bench_snapshot",
                    },
                }
                for idx in range(size)
            ]
            summary = {
                "total_jobs": size,
                "passed_filter": size // 2,
                "rejected_jobs": size - size // 2,
                "completed_stages": ["enrichment", "screening"],
                "stage_transition_artifacts": {
                    "stages": {"screening": {"status": "completed", "output_counts": {"passed": size // 2}}}
                },
                "export_results": baseline,
            }
            run_row = sqlite_store.get_run(run_id)
            if run_row is None:
                raise RuntimeError(f"benchmark run missing: {run_id}")
            expected_revision = int(run_row.row_revision)
            snapshot_index = 0

            def persist_changed_snapshot() -> None:
                nonlocal expected_revision, snapshot_index
                for idx in range(changed_count):
                    row = baseline[idx]
                    outcome = "rejected" if (idx + snapshot_index) % 2 == 0 else "passed"
                    row["pipeline_status"] = outcome
                    row["job_outcome"]["outcome"] = outcome
                result = sqlite_store.commit_run_lifecycle_transition(
                    run_id,
                    status=RunStatus.RUNNING,
                    expected_row_revision=expected_revision,
                    snapshot_summary=summary,
                    snapshot_status=RunStatus.RUNNING,
                    snapshot_at=datetime.datetime.now(datetime.timezone.utc),
                    snapshot_stage_delta=False,
                )
                if result.get("persistence_status") != "persisted":
                    raise RuntimeError(f"benchmark lifecycle snapshot failed: {result}")
                expected_revision += 1
                snapshot_index += 1

            for _ in range(warmups):
                persist_changed_snapshot()

            stop_activity = threading.Event()
            activity_counts = {"reader_queries": 0, "heartbeat_updates": 0, "errors": 0}

            def activity_loop() -> None:
                while not stop_activity.is_set():
                    try:
                        sqlite_store.get_run_detail(run_id)
                        activity_counts["reader_queries"] += 1
                        sqlite_store.update_run_status(heartbeat_run_id, RunStatus.RUNNING)
                        activity_counts["heartbeat_updates"] += 1
                    except Exception:
                        activity_counts["errors"] += 1
                    stop_activity.wait(0.002)

            activity_thread = None
            if concurrent_activity:
                activity_thread = threading.Thread(target=activity_loop, daemon=True)
                activity_thread.start()
            try:
                samples = [_measure_snapshot_call(sqlite_store, persist_changed_snapshot) for _ in range(iterations)]
            finally:
                stop_activity.set()
                if activity_thread is not None:
                    activity_thread.join(timeout=5)
            summary_metrics = _summarize_runs(samples)
            summary_metrics["snapshot_preparation_ms"] = {
                "p50": round(_percentile([float(sample["snapshot_preparation_ms"]) for sample in samples], 0.50), 3),
                "p95": round(_percentile([float(sample["snapshot_preparation_ms"]) for sample in samples], 0.95), 3),
                "max": round(max(float(sample["snapshot_preparation_ms"]) for sample in samples), 3),
                "boundary": "call entry through completion of pure preparation before first SQLite connection",
            }
            summary_metrics["workload"] = {
                "run_jobs": size,
                "change_density": density,
                "changed_rows_per_write": changed_count,
                "materialized_result_rows": size,
                "transaction_path": "commit_run_lifecycle_transition",
            }
            summary_metrics["concurrent_activity"] = {
                "enabled": concurrent_activity,
                **activity_counts,
            }
            results[f"size_{size}_{density}"] = summary_metrics
    return results


def _benchmark_true_sparse_snapshot_densities(
    sqlite_store: Any,
    *,
    run_sizes: list[int],
    warmups: int,
    iterations: int,
) -> dict[str, Any]:
    """Measure storage handling of synthetic sparse/full exports on normalized runs.

    The changed export rows are constructed by this benchmark. The live
    pipeline stage-progress summary does not provide export_results, so this
    measures commit_run_lifecycle_transition's storage path, not worker callback
    scheduling or end-to-end worker progress persistence.
    """
    from fitcv_cp.models import PipelineRun, RunStatus

    base_time = datetime.datetime(2026, 1, 2, 12, 0, 0, tzinfo=datetime.timezone.utc)
    densities = (("pct_1", 0.01), ("pct_10", 0.10), ("pct_50", 0.50), ("pct_100", 1.0))
    paths = (
        ("full_export_delta_false", False, False),
        ("full_export_delta_true", True, False),
        ("sparse_export_delta_true", True, True),
    )
    results: dict[str, Any] = {}

    def _make_export_row(idx: int, outcome: str) -> dict[str, Any]:
        return {
            "job_url": f"https://jobs.benchmark.test/sparse/{idx:05d}",
            "pipeline_status": outcome,
            "job_outcome": {
                "job_key": f"input:{idx}",
                "stage": "screening",
                "outcome": outcome,
                "reason_code": "bench_sparse_density",
            },
        }

    def _seed_normalized_run(run_id: str, size: int) -> list[dict[str, Any]]:
        jobs = _synthetic_jobs(size)
        run = PipelineRun(
            run_id=run_id,
            run_name=f"Sparse Density {run_id}",
            status=RunStatus.RUNNING,
            triggered_by="benchmark",
            trigger_source="benchmark",
            jobs_path="benchmark.json",
            config_path="benchmark.yaml",
            created_at=base_time,
            started_at=base_time,
            total_jobs=size,
            progress_completed=0,
            progress_total=7,
        )
        sqlite_store.create_run_bundle(
            run,
            input_resource={
                "original_filename": f"jobs-{run_id}.json",
                "media_type": "application/json",
                "jobs_snapshot_json": json.dumps(jobs),
                "jobs_manifest_json": "{}",
                "candidate_profile_name": "Benchmark Profile",
                "candidate_profile_json": json.dumps({"name": "Benchmark"}),
                "settings_revision": "bench-rev-1",
                "settings_snapshot_json": json.dumps({"pipeline": {"final_top_n": 10}}),
            },
            jobs=jobs,
        )
        initial_rows = [
            _make_export_row(idx, "passed" if idx % 2 == 0 else "rejected")
            for idx in range(size)
        ]
        initial_summary = {
            "total_jobs": size,
            "passed_filter": size // 2,
            "rejected_jobs": size - (size // 2),
            "completed_stages": ["enrichment", "screening"],
            "stage_transition_artifacts": {
                "stages": {"screening": {"status": "completed", "output_counts": {"passed": size // 2}}}
            },
            "export_results": initial_rows,
        }
        init_res = sqlite_store.commit_run_lifecycle_transition(
            run_id,
            status=RunStatus.RUNNING,
            snapshot_summary=initial_summary,
            snapshot_stage_delta=False,
            snapshot_status=RunStatus.RUNNING,
            snapshot_at=base_time,
        )
        if init_res.get("persistence_status") != "persisted":
            raise RuntimeError(f"initial sparse snapshot seed failed: {init_res}")
        return initial_rows

    def _read_projection_state(run_id: str, size: int) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        page_size = 50
        for page in range(1, math.ceil(size / page_size) + 1):
            items.extend(
                sqlite_store.query_run_jobs(
                    run_id, page=page, page_size=page_size, stage="all", result_bucket="all", sort="score_desc"
                )["items"]
            )
        with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path()), read_only=True) as conn:
            stage_rows = conn.execute(
                """SELECT stage_id, passed_count, rejected_count, review_required_count, skipped_count
                   FROM run_stage_executions WHERE run_id=? ORDER BY ordinal""",
                (run_id,),
            ).fetchall()
            agg_row = conn.execute(
                "SELECT stage_totals_json, cv_outcomes_json FROM run_job_result_aggregates WHERE run_id=?",
                (run_id,),
            ).fetchone()
        return {
            "job_outcomes": sorted(
                (int(item.get("source_index") or 0), str(item.get("stage_id") or ""), str(item.get("status") or ""))
                for item in items
            ),
            "stage_counts": [tuple(row) for row in stage_rows],
            "aggregate_totals": json.loads(agg_row[0]) if agg_row and agg_row[0] else {},
            "cv_outcomes": json.loads(agg_row[1]) if agg_row and agg_row[1] else {},
        }

    for size in run_sizes:
        for density_name, fraction in densities:
            changed_count = min(size, max(1, int(round(size * fraction))))
            equivalence_states: dict[str, dict[str, Any]] = {}
            for path_name, stage_delta_flag, sparse_export in paths:
                run_id = f"bench-sparse-{size}-{density_name}-{path_name}"
                baseline_rows = _seed_normalized_run(run_id, size)
                with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path()), read_only=True) as conn:
                    if not sqlite_store._stage_snapshot_projection_is_consistent(conn, run_id):
                        raise RuntimeError(f"run {run_id} projection inconsistent before sparse density benchmark")

                run_row = sqlite_store.get_run(run_id)
                if run_row is None:
                    raise RuntimeError(f"missing seeded sparse benchmark run {run_id}")
                expected_revision = int(run_row.row_revision)
                mutation_index = 0

                def persist_density_step() -> None:
                    nonlocal expected_revision, mutation_index
                    changed_rows: list[dict[str, Any]] = []
                    for idx in range(changed_count):
                        outcome = "rejected" if (idx + mutation_index) % 2 == 0 else "passed"
                        row = _make_export_row(idx, outcome)
                        baseline_rows[idx] = row
                        changed_rows.append(row)
                    export_payload = changed_rows if sparse_export else baseline_rows
                    summary = {
                        "total_jobs": size,
                        "passed_filter": size // 2,
                        "rejected_jobs": size - (size // 2),
                        "completed_stages": ["enrichment", "screening"],
                        "stage_transition_artifacts": {
                            "stages": {"screening": {"status": "completed", "output_counts": {"passed": size // 2}}}
                        },
                        "export_results": export_payload,
                    }
                    result = sqlite_store.commit_run_lifecycle_transition(
                        run_id,
                        status=RunStatus.RUNNING,
                        expected_row_revision=expected_revision,
                        snapshot_summary=summary,
                        snapshot_status=RunStatus.RUNNING,
                        snapshot_at=base_time + datetime.timedelta(seconds=mutation_index + 1),
                        snapshot_stage_delta=stage_delta_flag,
                    )
                    if result.get("persistence_status") != "persisted":
                        raise RuntimeError(f"sparse density write failed ({path_name}): {result}")
                    expected_revision += 1
                    mutation_index += 1

                for _ in range(warmups):
                    persist_density_step()
                samples = [_measure_snapshot_call(sqlite_store, persist_density_step) for _ in range(iterations)]
                equivalence_states[path_name] = _read_projection_state(run_id, size)
                summary_metrics = _summarize_runs(samples)
                summary_metrics["snapshot_preparation_ms"] = {
                    "p50": round(_percentile([float(s["snapshot_preparation_ms"]) for s in samples], 0.50), 3),
                    "p95": round(_percentile([float(s["snapshot_preparation_ms"]) for s in samples], 0.95), 3),
                    "max": round(max(float(s["snapshot_preparation_ms"]) for s in samples), 3),
                    "boundary": "call entry through completion of pure preparation before first SQLite connection",
                }
                summary_metrics["workload"] = {
                    "run_jobs": size,
                    "change_density": density_name,
                    "changed_rows_per_write": changed_count,
                    "materialized_export_rows": changed_count if sparse_export else size,
                    "snapshot_stage_delta": stage_delta_flag,
                    "sparse_export_subset": sparse_export,
                }
                results[f"size_{size}_{density_name}_{path_name}"] = summary_metrics

            base_state = equivalence_states["full_export_delta_false"]
            equiv = {
                "full_export_delta_true_matches": equivalence_states["full_export_delta_true"] == base_state,
                "sparse_export_delta_true_matches": equivalence_states["sparse_export_delta_true"] == base_state,
            }
            if not all(equiv.values()):
                raise AssertionError(f"sparse snapshot density equivalence mismatch for size={size} {density_name}: {equiv}")
            results[f"size_{size}_{density_name}_equivalence"] = equiv
    return results


def _benchmark_resumed_ranking_coverage(
    sqlite_store: Any,
    *,
    source_run_id: str,
    unique_count: int,
    warmups: int,
    iterations: int,
) -> dict[str, Any]:
    """Measure resumed ranking reuse resolution across 0%, 25%, 50%, and 100% checkpoint coverage."""
    from fitcv.pipeline import _IndexedRankingReuseMapping

    cand_id = "bench-cov-cand-1"
    cfg_fp = "bench-cov-cfg-1"
    pol_fp = "bench-cov-pol-1"
    fingerprints = [
        hashlib.sha256(f"bench-resumed-cov:{idx}".encode("utf-8")).hexdigest()
        for idx in range(unique_count)
    ]
    sqlite_store.store_reusable_stage_entries(
        [
            {
                "stage_id": "ranking_ai_score",
                "input_fingerprint": fp,
                "candidate_identity": cand_id,
                "config_fingerprint": cfg_fp,
                "policy_fingerprint": pol_fp,
                "scope": "succeeded",
                "source_run_id": source_run_id,
                "result_status": "valid",
                "payload": {
                    "ai_score_input_fingerprint": fp,
                    "ai_score": 0.85,
                    "fit_label": "strong",
                    "score_status": "valid",
                },
            }
            for fp in fingerprints
        ]
    )

    results: dict[str, Any] = {}
    for coverage_pct in (0, 25, 50, 100):
        snapshot_count = int(round(unique_count * (coverage_pct / 100.0)))
        snapshot_rows = [
            {
                "ai_score_input_fingerprint": fp,
                "candidate_identity": cand_id,
                "config_fingerprint": cfg_fp,
                "policy_fingerprint": pol_fp,
                "scope": "succeeded",
                "ai_score_row": {
                    "ai_score_input_fingerprint": fp,
                    "ai_score": 0.85,
                    "fit_label": "strong",
                    "score_status": "valid",
                },
            }
            for fp in fingerprints[:snapshot_count]
        ]
        samples: list[dict[str, Any]] = []
        last_counts: dict[str, int] = {}
        for sample_index in range(warmups + iterations):
            lookup_stats = {"calls": 0, "fps_requested": 0}

            def lookup(*args: Any, **kwargs: Any) -> Any:
                lookup_stats["calls"] += 1
                if len(args) > 1 and isinstance(args[1], (list, tuple)):
                    lookup_stats["fps_requested"] += len(args[1])
                return sqlite_store.lookup_reusable_stage_results(*args, **kwargs)

            def run_once() -> dict[str, int]:
                mapping = _IndexedRankingReuseMapping(
                    snapshot_rows=snapshot_rows,
                    candidate_identity=cand_id,
                    config_fingerprint=cfg_fp,
                    policy_fingerprint=pol_fp,
                    source_scope="succeeded",
                    lookup_fn=lookup,
                    batch_size=100,
                )
                mapping.prefetch(fingerprints)
                hits = 0
                misses = 0
                for fp in fingerprints:
                    if mapping.get(fp) is not None:
                        hits += 1
                    else:
                        misses += 1
                return {"hits": hits, "misses": misses}

            if sample_index < warmups:
                run_once()
                continue
            with _measure_sqlite(sqlite_store) as m:
                last_counts = run_once()
            m["preparation_calls"] = lookup_stats["calls"]
            m["indexed_lookup_fingerprints_requested"] = lookup_stats["fps_requested"]
            samples.append(m)

        summary = _summarize_runs(samples)
        requested_to_db = int(statistics.median(s["indexed_lookup_fingerprints_requested"] for s in samples))
        results[f"coverage_{coverage_pct}pct"] = {
            **summary,
            "coverage_pct": coverage_pct,
            "unique_input_fingerprints": unique_count,
            "snapshot_fingerprints": snapshot_count,
            "preparation_calls": int(statistics.median(s["preparation_calls"] for s in samples)),
            "indexed_lookup_fingerprints_requested": requested_to_db,
            "verified_checkpoint_hits_excluded_from_db": max(0, unique_count - requested_to_db),
            "lookup_completeness": {
                "requested": unique_count,
                "hit": last_counts.get("hits", 0),
                "miss": last_counts.get("misses", 0),
                "unresolved": 0,
                "complete": last_counts.get("hits", 0) == unique_count,
            },
        }
    return results


def _benchmark_ranking_identity_cardinality(
    sqlite_store: Any,
    *,
    succeeded_run_id: str,
    running_run_id: str,
    warmups: int,
    iterations: int,
) -> dict[str, Any]:
    """Measure ranking lookup under identity-variant cardinality and result-limit bounds."""
    cand_target = "bench-card-cand-target"
    cfg_target = "bench-card-cfg-target"
    pol_target = "bench-card-pol-target"

    variant_results: dict[str, Any] = {}
    variant_fp_count = 100
    for variants_per_fp in (1, 10, 25):
        stage_id = f"ranking_ai_score_card_{variants_per_fp}"
        fps = [
            hashlib.sha256(f"bench-card:{variants_per_fp}:{idx}".encode("utf-8")).hexdigest()
            for idx in range(variant_fp_count)
        ]
        entries: list[dict[str, Any]] = []
        for idx, fp in enumerate(fps):
            entries.append(
                {
                    "stage_id": stage_id,
                    "input_fingerprint": fp,
                    "candidate_identity": cand_target,
                    "config_fingerprint": cfg_target,
                    "policy_fingerprint": pol_target,
                    "scope": "succeeded",
                    "source_run_id": succeeded_run_id,
                    "result_status": "valid",
                    "payload": {
                        "ai_score_input_fingerprint": fp,
                        "ai_score": 0.88,
                        "fit_label": "strong",
                        "score_status": "valid",
                    },
                }
            )
            for v_idx in range(1, variants_per_fp):
                is_running = v_idx % 4 == 0
                entries.append(
                    {
                        "stage_id": stage_id,
                        "input_fingerprint": fp,
                        "candidate_identity": cand_target if v_idx % 3 != 1 else f"other-cand-{v_idx}",
                        "config_fingerprint": cfg_target if v_idx % 3 != 2 else f"other-cfg-{v_idx}",
                        "policy_fingerprint": pol_target if v_idx % 3 != 0 else f"other-pol-{v_idx}",
                        "scope": "checkpointed" if is_running else "succeeded",
                        "source_run_id": running_run_id if is_running else succeeded_run_id,
                        "result_status": "valid",
                        "payload": {
                            "ai_score_input_fingerprint": fp,
                            "ai_score": 0.42,
                            "fit_label": "weak",
                            "score_status": "valid",
                        },
                    }
                )
        sqlite_store.store_reusable_stage_entries(entries)

        for _ in range(warmups):
            sqlite_store.lookup_reusable_stage_results(
                stage_id,
                fps,
                candidate_identity=cand_target,
                config_fingerprint=cfg_target,
                policy_fingerprint=pol_target,
                source_scope="succeeded",
                limit=variant_fp_count,
                batch_size=100,
            )
        samples: list[dict[str, Any]] = []
        matched_count = 0
        for _ in range(iterations):
            with _measure_sqlite(sqlite_store) as m:
                found = sqlite_store.lookup_reusable_stage_results(
                    stage_id,
                    fps,
                    candidate_identity=cand_target,
                    config_fingerprint=cfg_target,
                    policy_fingerprint=pol_target,
                    source_scope="succeeded",
                    limit=variant_fp_count,
                    batch_size=100,
                )
            matched_count = len(found)
            samples.append(m)

        with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path()), read_only=True) as conn:
            placeholders = ",".join("?" for _ in fps[:5])
            plan = _explain_query_plan(
                conn,
                f"""
                SELECT s.reuse_key, s.stage_id, s.input_fingerprint
                FROM stage_reuse_entries s
                LEFT JOIN pipeline_runs pr ON pr.run_id = s.source_run_id
                WHERE s.stage_id = ?
                  AND s.input_fingerprint IN ({placeholders})
                  AND s.candidate_identity = ?
                  AND s.config_fingerprint = ?
                  AND s.policy_fingerprint = ?
                  AND s.result_status IN ('valid')
                  AND (pr.run_id IS NULL OR pr.backend_status = 'succeeded')
                ORDER BY s.updated_at DESC, s.reuse_key DESC
                LIMIT ?
                """,
                (stage_id, *fps[:5], cand_target, cfg_target, pol_target, 200),
            )

        variant_results[f"variants_{variants_per_fp}"] = {
            **_summarize_runs(samples),
            "variants_per_fingerprint": variants_per_fp,
            "total_rows_for_stage": len(entries),
            "requested_fingerprints": variant_fp_count,
            "matched_entries": matched_count,
            "lookup_completeness": {
                "requested": variant_fp_count,
                "hit": matched_count,
                "miss": variant_fp_count - matched_count,
                "unresolved": 0,
                "complete": matched_count == variant_fp_count,
            },
            "query_plan": plan,
        }

    # Result-bound / truncation boundary across 999, 1000, 1001, 2000 fingerprints
    bounds_stage = "ranking_ai_score_bounds"
    max_bound = 2000
    bound_hits = [
        hashlib.sha256(f"bench-bound-hit:{idx}".encode("utf-8")).hexdigest()
        for idx in range(max_bound)
    ]
    bound_misses = [
        hashlib.sha256(f"bench-bound-miss:{idx}".encode("utf-8")).hexdigest()
        for idx in range(max_bound)
    ]
    sqlite_store.store_reusable_stage_entries(
        [
            {
                "stage_id": bounds_stage,
                "input_fingerprint": fp,
                "candidate_identity": cand_target,
                "config_fingerprint": cfg_target,
                "policy_fingerprint": pol_target,
                "scope": "succeeded",
                "source_run_id": succeeded_run_id,
                "result_status": "valid",
                "payload": {
                    "ai_score_input_fingerprint": fp,
                    "ai_score": 0.85,
                    "fit_label": "strong",
                    "score_status": "valid",
                },
            }
            for fp in bound_hits
        ]
    )
    bound_results: dict[str, Any] = {}
    for count in (999, 1000, 1001, 2000):
        half = count // 2
        for scenario_name, fps, expected_hits in (
            ("all_hit", bound_hits[:count], count),
            ("mixed", [*bound_hits[:half], *bound_misses[half:count]], half),
        ):
            for _ in range(warmups):
                sqlite_store.lookup_reusable_stage_results(
                    bounds_stage,
                    fps,
                    candidate_identity=cand_target,
                    config_fingerprint=cfg_target,
                    policy_fingerprint=pol_target,
                    source_scope="succeeded",
                    limit=count,
                    batch_size=100,
                )
            samples = []
            matched_count = 0
            for _ in range(iterations):
                with _measure_sqlite(sqlite_store) as m:
                    found = sqlite_store.lookup_reusable_stage_results(
                        bounds_stage,
                        fps,
                        candidate_identity=cand_target,
                        config_fingerprint=cfg_target,
                        policy_fingerprint=pol_target,
                        source_scope="succeeded",
                        limit=count,
                        batch_size=100,
                    )
                matched_count = len(found)
                samples.append(m)
            truncated = max(0, expected_hits - matched_count)
            bound_results[f"n_{count}_{scenario_name}"] = {
                **_summarize_runs(samples),
                "requested_fingerprints": count,
                "requested_limit": count,
                "expected_hits": expected_hits,
                "matched_entries": matched_count,
                "missing_or_truncated_hits": truncated,
                "lookup_completeness": {
                    "status": "complete" if truncated == 0 else "truncated_at_limit",
                    "requested": count,
                    "hit": matched_count,
                    "expected_hit": expected_hits,
                    "unresolved_not_reported_by_api": truncated,
                },
            }

    # Incomplete newer run vs eligible older run check
    shadow_stage = "ranking_ai_score_shadow_check"
    shadow_fps = [
        hashlib.sha256(f"bench-shadow:{idx}".encode("utf-8")).hexdigest()
        for idx in range(10)
    ]
    sqlite_store.store_reusable_stage_entries(
        [
            {
                "stage_id": shadow_stage,
                "input_fingerprint": fp,
                "candidate_identity": cand_target,
                "config_fingerprint": cfg_target,
                "policy_fingerprint": pol_target,
                "scope": "succeeded",
                "source_run_id": succeeded_run_id,
                "result_status": "valid",
                "payload": {"ai_score": 0.90, "score_status": "valid"},
            }
            for fp in shadow_fps
        ]
    )
    sqlite_store.store_reusable_stage_entries(
        [
            {
                "stage_id": shadow_stage,
                "input_fingerprint": fp,
                "candidate_identity": cand_target,
                "config_fingerprint": cfg_target,
                "policy_fingerprint": pol_target,
                "scope": "checkpointed",
                "source_run_id": running_run_id,
                "result_status": "valid",
                "payload": {"ai_score": 0.10, "score_status": "valid"},
            }
            for fp in shadow_fps
        ]
    )
    shadow_found = sqlite_store.lookup_reusable_stage_results(
        shadow_stage,
        shadow_fps,
        candidate_identity=cand_target,
        config_fingerprint=cfg_target,
        policy_fingerprint=pol_target,
        source_scope="succeeded",
        limit=10,
        batch_size=100,
    )

    return {
        "variants": variant_results,
        "completeness_bounds": bound_results,
        "incomplete_run_shadowing": {
            "requested_fingerprints": len(shadow_fps),
            "matched_entries": len(shadow_found),
            "older_eligible_preserved": len(shadow_found) == len(shadow_fps),
        },
    }


def _benchmark_cv_history_variants(
    sqlite_store: Any,
    *,
    pdf_blob_bytes: int,
    warmups: int,
    iterations: int,
) -> dict[str, Any]:
    """Measure CV reuse lookup across historical ineligible variants, scan caps, legacy rows, and batching."""
    from fitcv.reuse_law_engine import build_indexed_reuse_envelope, build_indexed_reuse_key
    from fitcv_cp.models import PipelineRun, RunStatus

    prev_path = os.environ.get("FITCV_CP_SQLITE_PATH")
    base_time = datetime.datetime(2026, 2, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
    cand_target = "cv-cand-target"
    cfg_target = "cv-cfg-target"
    pol_target = "cv-pol-target"
    pdf_payload = b"%PDF-1.4\n" + (b"0123456789ABCDEF" * max(1, (pdf_blob_bytes - 9) // 16))
    pdf_checksum = hashlib.sha256(pdf_payload).hexdigest()

    try:
        with tempfile.TemporaryDirectory(prefix="fitcv-cv-hist-bench-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            db_path = tmp_path / "cv_history_bench.sqlite3"
            os.environ["FITCV_CP_SQLITE_PATH"] = str(db_path)
            sqlite_store.initialize_control_plane_database(
                db_path, tmp_path / "missing-profile.yaml"
            )

            succeeded_run_id = "cv-hist-succeeded"
            running_run_id = "cv-hist-running"
            for r_id, status in ((succeeded_run_id, RunStatus.SUCCEEDED), (running_run_id, RunStatus.RUNNING)):
                jobs = [{"title": "Engineer", "job_url": f"https://jobs.benchmark.test/{r_id}/0"}]
                bundle = sqlite_store.create_run_bundle(
                    PipelineRun(
                        run_id=r_id,
                        run_name=r_id,
                        status=status,
                        triggered_by="benchmark",
                        trigger_source="benchmark",
                        jobs_path="benchmark.json",
                        config_path="benchmark.yaml",
                        created_at=base_time,
                    ),
                    input_resource={
                        "original_filename": f"{r_id}.json",
                        "media_type": "application/json",
                        "jobs_snapshot_json": json.dumps(jobs),
                        "jobs_manifest_json": "{}",
                        "candidate_profile_name": "Bench",
                        "candidate_profile_json": "{}",
                    },
                    jobs=jobs,
                )
                if r_id == succeeded_run_id:
                    succeeded_job_id = bundle["run_job_ids"][0]
                else:
                    running_job_id = bundle["run_job_ids"][0]

            ordinal_by_job: dict[str, int] = {}

            def _insert_cv_row(
                conn: sqlite3.Connection,
                *,
                version_id: str,
                run_id: str,
                run_job_id: str,
                fingerprint: str,
                generated_at: datetime.datetime,
                candidate_identity: str | None,
                config_fingerprint: str | None,
                policy_fingerprint: str | None,
                legacy: bool = False,
            ) -> None:
                ordinal = ordinal_by_job.get(run_job_id, 0) + 1
                ordinal_by_job[run_job_id] = ordinal
                input_snapshot_json: str | None = None
                input_checksum: str | None = None
                if not legacy:
                    key = build_indexed_reuse_key(
                        stage="cv_generation",
                        input_fingerprint=fingerprint,
                        candidate_identity=candidate_identity,
                        config_fingerprint=config_fingerprint,
                        policy_fingerprint=policy_fingerprint,
                        scope="succeeded",
                    )
                    if key is not None:
                        input_checksum = key.reuse_key
                        input_snapshot_json = json.dumps(
                            {"reuse_identity": build_indexed_reuse_envelope(key)},
                            sort_keys=True,
                        )
                md_text = f"# Benchmark CV {version_id}\n\n- Python & SQL\n"
                md_bytes = md_text.encode("utf-8")
                md_checksum = hashlib.sha256(md_bytes).hexdigest()
                conn.execute(
                    """INSERT INTO cv_versions (
                        version_id, run_job_id, ordinal, generation_status, created_at, generated_at,
                        filename, media_type, content_length, content_checksum, content_blob,
                        run_id, job_url, cv_markdown, cv_generation_input_fingerprint,
                        submission_clearance, source_profile_revision, source_settings_revision,
                        input_snapshot_json, input_checksum,
                        pdf_status, pdf_content_length, pdf_content_checksum, pdf_content_blob
                    ) VALUES (?, ?, ?, 'generated', ?, ?, ?, 'text/markdown; charset=utf-8', ?, ?, ?, ?, ?, ?, ?, 'eligible', ?, ?, ?, ?, 'generated', ?, ?, ?)""",
                    (
                        version_id,
                        run_job_id,
                        ordinal,
                        generated_at.isoformat(),
                        generated_at.isoformat(),
                        f"{version_id}.md",
                        len(md_bytes),
                        md_checksum,
                        md_bytes,
                        run_id,
                        f"https://jobs.benchmark.test/{version_id}",
                        md_text,
                        fingerprint,
                        candidate_identity,
                        config_fingerprint,
                        input_snapshot_json,
                        input_checksum,
                        len(pdf_payload),
                        pdf_checksum,
                        pdf_payload,
                    ),
                )

            with sqlite_store._sqlite_connection(db_path) as conn:
                # 1. Ineligible variant tiers (0, 25, 150) before an older eligible row
                variant_fps: dict[int, str] = {}
                for ineligible_count in (0, 25, 150):
                    fp = hashlib.sha256(f"cv-hist-variants:{ineligible_count}".encode("utf-8")).hexdigest()
                    variant_fps[ineligible_count] = fp
                    for idx in range(ineligible_count):
                        is_running = idx % 4 == 0
                        _insert_cv_row(
                            conn,
                            version_id=f"cv-inelig-{ineligible_count}-{idx:03d}",
                            run_id=running_run_id if is_running else succeeded_run_id,
                            run_job_id=running_job_id if is_running else succeeded_job_id,
                            fingerprint=fp,
                            generated_at=base_time + datetime.timedelta(minutes=idx + 10),
                            candidate_identity=cand_target if idx % 3 != 0 else f"other-cand-{idx}",
                            config_fingerprint=cfg_target if idx % 3 != 1 else f"other-cfg-{idx}",
                            policy_fingerprint=pol_target if idx % 3 != 2 else f"other-pol-{idx}",
                        )
                    _insert_cv_row(
                        conn,
                        version_id=f"cv-elig-{ineligible_count}",
                        run_id=succeeded_run_id,
                        run_job_id=succeeded_job_id,
                        fingerprint=fp,
                        generated_at=base_time,
                        candidate_identity=cand_target,
                        config_fingerprint=cfg_target,
                        policy_fingerprint=pol_target,
                    )

                # 2. Legacy unprojected rows
                legacy_fp = hashlib.sha256(b"cv-legacy-unprojected").hexdigest()
                for idx in range(25):
                    _insert_cv_row(
                        conn,
                        version_id=f"cv-legacy-inelig-{idx:03d}",
                        run_id=succeeded_run_id,
                        run_job_id=succeeded_job_id,
                        fingerprint=legacy_fp,
                        generated_at=base_time + datetime.timedelta(minutes=idx + 1),
                        candidate_identity=f"other-cand-{idx}",
                        config_fingerprint=cfg_target,
                        policy_fingerprint=None,
                        legacy=True,
                    )
                _insert_cv_row(
                    conn,
                    version_id="cv-legacy-elig",
                    run_id=succeeded_run_id,
                    run_job_id=succeeded_job_id,
                    fingerprint=legacy_fp,
                    generated_at=base_time,
                    candidate_identity=cand_target,
                    config_fingerprint=cfg_target,
                    policy_fingerprint=None,
                    legacy=True,
                )

                # 3. Batch of 20 target fingerprints (each with 5 newer ineligible variants)
                batch_fps: list[str] = []
                for b_idx in range(20):
                    fp = hashlib.sha256(f"cv-batch-{b_idx}".encode("utf-8")).hexdigest()
                    batch_fps.append(fp)
                    for v_idx in range(5):
                        _insert_cv_row(
                            conn,
                            version_id=f"cv-batch-inelig-{b_idx}-{v_idx}",
                            run_id=succeeded_run_id,
                            run_job_id=succeeded_job_id,
                            fingerprint=fp,
                            generated_at=base_time + datetime.timedelta(minutes=v_idx + 1),
                            candidate_identity=f"other-cand-{v_idx}",
                            config_fingerprint=cfg_target,
                            policy_fingerprint=pol_target,
                        )
                    _insert_cv_row(
                        conn,
                        version_id=f"cv-batch-elig-{b_idx}",
                        run_id=succeeded_run_id,
                        run_job_id=succeeded_job_id,
                        fingerprint=fp,
                        generated_at=base_time,
                        candidate_identity=cand_target,
                        config_fingerprint=cfg_target,
                        policy_fingerprint=pol_target,
                    )
                conn.commit()

            with sqlite_store._sqlite_connection(db_path, read_only=True) as conn:
                cv_scan_plan = _explain_query_plan(
                    conn,
                    """
                    SELECT cv.version_id, cv.run_id, cv.generated_at, cv.cv_generation_input_fingerprint
                    FROM cv_versions cv
                    LEFT JOIN pipeline_runs pr ON pr.run_id = cv.run_id
                    WHERE cv.cv_generation_input_fingerprint IN (?)
                      AND cv.cv_generation_input_fingerprint IS NOT NULL
                      AND trim(cv.cv_generation_input_fingerprint) != ''
                      AND cv.generation_status = 'generated'
                      AND cv.submission_clearance = 'eligible'
                      AND cv.cv_markdown IS NOT NULL
                      AND trim(cv.cv_markdown) != ''
                      AND (pr.run_id IS NULL OR pr.backend_status IN ('succeeded', 'awaiting_continue'))
                    ORDER BY cv.generated_at DESC, cv.version_id DESC
                    LIMIT ?
                    """,
                    (variant_fps[150], 25),
                )

            ineligible_results: dict[str, Any] = {}
            for ineligible_count, fp in variant_fps.items():
                for _ in range(warmups):
                    sqlite_store.lookup_reusable_cv_versions_with_status(
                        [fp],
                        limit=1,
                        candidate_identity=cand_target,
                        config_fingerprint=cfg_target,
                        policy_fingerprint=pol_target,
                        source_scope="succeeded_or_checkpointed",
                        require_identity_match=True,
                        page_size=25,
                    )
                samples: list[dict[str, Any]] = []
                last_res: dict[str, Any] = {}
                for _ in range(iterations):
                    with _measure_sqlite(sqlite_store) as m:
                        last_res = sqlite_store.lookup_reusable_cv_versions_with_status(
                            [fp],
                            limit=1,
                            candidate_identity=cand_target,
                            config_fingerprint=cfg_target,
                            policy_fingerprint=pol_target,
                            source_scope="succeeded_or_checkpointed",
                            require_identity_match=True,
                            page_size=25,
                        )
                    samples.append(m)
                ineligible_results[f"ineligible_{ineligible_count}"] = {
                    **_summarize_runs(samples),
                    "ineligible_variants": ineligible_count,
                    "page_size": 25,
                    "rows_scanned": int(last_res.get("rows_scanned") or 0),
                    "pages_scanned": int(last_res.get("pages_scanned") or 0),
                    "lookup_status": str(last_res.get("lookup_status") or ""),
                    "source_exhausted": bool(last_res.get("source_exhausted")),
                    "scan_cap_reached": bool(last_res.get("scan_cap_reached")),
                    "matched_entries": len(last_res.get("matches") or {}),
                    "query_plan": cv_scan_plan,
                }

            # Scan-cap exhaustion on 150-ineligible fingerprint
            cap_samples: list[dict[str, Any]] = []
            cap_res: dict[str, Any] = {}
            for _ in range(warmups):
                sqlite_store.lookup_reusable_cv_versions_with_status(
                    [variant_fps[150]],
                    limit=1,
                    candidate_identity=cand_target,
                    config_fingerprint=cfg_target,
                    policy_fingerprint=pol_target,
                    source_scope="succeeded_or_checkpointed",
                    require_identity_match=True,
                    page_size=25,
                    max_scan_rows=50,
                )
            for _ in range(iterations):
                with _measure_sqlite(sqlite_store) as m:
                    cap_res = sqlite_store.lookup_reusable_cv_versions_with_status(
                        [variant_fps[150]],
                        limit=1,
                        candidate_identity=cand_target,
                        config_fingerprint=cfg_target,
                        policy_fingerprint=pol_target,
                        source_scope="succeeded_or_checkpointed",
                        require_identity_match=True,
                        page_size=25,
                        max_scan_rows=50,
                    )
                cap_samples.append(m)
            scan_cap_result = {
                **_summarize_runs(cap_samples),
                "ineligible_variants": 150,
                "max_scan_rows": 50,
                "page_size": 25,
                "rows_scanned": int(cap_res.get("rows_scanned") or 0),
                "pages_scanned": int(cap_res.get("pages_scanned") or 0),
                "lookup_status": str(cap_res.get("lookup_status") or ""),
                "source_exhausted": bool(cap_res.get("source_exhausted")),
                "scan_cap_reached": bool(cap_res.get("scan_cap_reached")),
                "matched_entries": len(cap_res.get("matches") or {}),
            }

            # Legacy unprojected check
            legacy_results: dict[str, Any] = {}
            for req_match in (True, False):
                leg_samples: list[dict[str, Any]] = []
                leg_res: dict[str, Any] = {}
                for _ in range(iterations):
                    with _measure_sqlite(sqlite_store) as m:
                        leg_res = sqlite_store.lookup_reusable_cv_versions_with_status(
                            [legacy_fp],
                            limit=1,
                            candidate_identity=cand_target,
                            config_fingerprint=cfg_target,
                            policy_fingerprint=pol_target if req_match else None,
                            source_scope="succeeded_or_checkpointed",
                            require_identity_match=req_match,
                            page_size=25,
                        )
                    leg_samples.append(m)
                legacy_results[f"require_identity_match_{str(req_match).lower()}"] = {
                    **_summarize_runs(leg_samples),
                    "rows_scanned": int(leg_res.get("rows_scanned") or 0),
                    "pages_scanned": int(leg_res.get("pages_scanned") or 0),
                    "lookup_status": str(leg_res.get("lookup_status") or ""),
                    "matched_entries": len(leg_res.get("matches") or {}),
                }

            # Sequential single-candidate vs batched SQLite lookup
            seq_samples: list[dict[str, Any]] = []
            seq_matched = 0
            seq_rows_scanned = 0
            seq_pages_scanned = 0
            for _ in range(warmups):
                for fp in batch_fps:
                    sqlite_store.lookup_reusable_cv_versions_with_status(
                        [fp],
                        limit=1,
                        candidate_identity=cand_target,
                        config_fingerprint=cfg_target,
                        policy_fingerprint=pol_target,
                        source_scope="succeeded_or_checkpointed",
                        require_identity_match=True,
                        page_size=25,
                    )
            for _ in range(iterations):
                seq_matched = 0
                seq_rows_scanned = 0
                seq_pages_scanned = 0
                with _measure_sqlite(sqlite_store) as m:
                    for fp in batch_fps:
                        r = sqlite_store.lookup_reusable_cv_versions_with_status(
                            [fp],
                            limit=1,
                            candidate_identity=cand_target,
                            config_fingerprint=cfg_target,
                            policy_fingerprint=pol_target,
                            source_scope="succeeded_or_checkpointed",
                            require_identity_match=True,
                            page_size=25,
                        )
                        seq_matched += len(r.get("matches") or {})
                        seq_rows_scanned += int(r.get("rows_scanned") or 0)
                        seq_pages_scanned += int(r.get("pages_scanned") or 0)
                seq_samples.append(m)

            batch_samples: list[dict[str, Any]] = []
            batch_res: dict[str, Any] = {}
            for _ in range(warmups):
                sqlite_store.lookup_reusable_cv_versions_with_status(
                    batch_fps,
                    limit=len(batch_fps),
                    candidate_identity=cand_target,
                    config_fingerprint=cfg_target,
                    policy_fingerprint=pol_target,
                    source_scope="succeeded_or_checkpointed",
                    require_identity_match=True,
                    page_size=100,
                )
            for _ in range(iterations):
                with _measure_sqlite(sqlite_store) as m:
                    batch_res = sqlite_store.lookup_reusable_cv_versions_with_status(
                        batch_fps,
                        limit=len(batch_fps),
                        candidate_identity=cand_target,
                        config_fingerprint=cfg_target,
                        policy_fingerprint=pol_target,
                        source_scope="succeeded_or_checkpointed",
                        require_identity_match=True,
                        page_size=100,
                    )
                batch_samples.append(m)

            return {
                "database_stats": _db_page_stats(sqlite_store, db_path),
                "ineligible_variants": ineligible_results,
                "scan_cap_exhaustion": scan_cap_result,
                "legacy_unprojected_rows": legacy_results,
                "sequential_vs_batched_20_candidates": {
                    "sequential_single_calls": {
                        **_summarize_runs(seq_samples),
                        "candidate_count": len(batch_fps),
                        "rows_scanned": seq_rows_scanned,
                        "pages_scanned": seq_pages_scanned,
                        "matched_entries": seq_matched,
                    },
                    "batched_single_call": {
                        **_summarize_runs(batch_samples),
                        "candidate_count": len(batch_fps),
                        "rows_scanned": int(batch_res.get("rows_scanned") or 0),
                        "pages_scanned": int(batch_res.get("pages_scanned") or 0),
                        "lookup_status": str(batch_res.get("lookup_status") or ""),
                        "matched_entries": len(batch_res.get("matches") or {}),
                    },
                },
            }
    finally:
        if prev_path is None:
            os.environ.pop("FITCV_CP_SQLITE_PATH", None)
        else:
            os.environ["FITCV_CP_SQLITE_PATH"] = prev_path


def _benchmark_reconciliation_event_growth(
    sqlite_store: Any,
    *,
    warmups: int,
    iterations: int,
) -> dict[str, Any]:
    """Measure reconcile_abandoned_attempts scaling as process event history grows."""
    from fitcv_cp import reconciler
    from fitcv_cp.backend_runtime import BackendRuntime, set_backend_runtime
    from fitcv_cp.models import PipelineRun, RunEvent, RunStatus
    from fitcv_cp.reconciler import QueueProbeResult, reconcile_abandoned_attempts
    from fitcv_cp.store import ControlPlaneStore

    prev_path = os.environ.get("FITCV_CP_SQLITE_PATH")
    now = datetime.datetime(2026, 3, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
    results: dict[str, Any] = {}

    try:
        for event_count in (50, 500, 1500):
            with tempfile.TemporaryDirectory(prefix=f"fitcv-reconcile-{event_count}-") as tmp_dir:
                tmp_path = Path(tmp_dir)
                db_path = tmp_path / "reconcile_bench.sqlite3"
                os.environ["FITCV_CP_SQLITE_PATH"] = str(db_path)
                set_backend_runtime(None)
                sqlite_store.initialize_control_plane_database(
                    db_path, tmp_path / "missing-profile.yaml"
                )
                run_id = f"reconcile-run-{event_count}"
                sqlite_store.insert_run(
                    PipelineRun(
                        run_id=run_id,
                        run_name=f"Reconcile {event_count}",
                        status=RunStatus.RUNNING,
                        triggered_by="benchmark",
                        trigger_source="benchmark",
                        jobs_path="bench.json",
                        config_path="bench.yaml",
                        created_at=now - datetime.timedelta(minutes=30),
                        started_at=now - datetime.timedelta(minutes=30),
                    )
                )
                sqlite_store.claim_run_attempt(
                    run_id=run_id,
                    attempt_id=f"attempt-{event_count}",
                    owner_token=f"owner-{event_count}",
                    worker_id="worker-bench-1",
                    worker_pid=12345,
                    queue_job_id=f"rq-bench-{event_count}",
                    lease_seconds=3600,
                    now=now - datetime.timedelta(minutes=5),
                    database_path=db_path,
                )
                with sqlite_store._sqlite_connection(db_path) as conn:
                    sqlite_store._ensure_process_event_tables(conn)
                    for idx in range(event_count):
                        ev = sqlite_store.build_process_event(
                            process_type="pipeline",
                            process_id=run_id,
                            operation="enrichment_progress",
                            state="recorded",
                            level="info",
                            message=f"Progress event {idx}",
                            payload={"idx": idx, "detail": "reconcile growth payload"},
                            event_id=f"rec-evt-{event_count}-{idx:05d}",
                            recorded_at=now - datetime.timedelta(seconds=event_count - idx),
                        )
                        sqlite_store._insert_process_event(conn, ev)
                    conn.commit()

                store = ControlPlaneStore(
                    backend_runtime=BackendRuntime(backend_type="sqlite", sqlite_path=str(db_path))
                )
                orig_get_events = store.get_events
                event_call_counter = {"count": 0}

                def counted_get_events(rid: str) -> Any:
                    event_call_counter["count"] += 1
                    return orig_get_events(rid)

                store.get_events = counted_get_events  # type: ignore[method-assign]
                for _ in range(warmups):
                    reconcile_abandoned_attempts(
                        store,
                        now=now,
                        queue_probe=lambda *_a, **_kw: QueueProbeResult("active", "started"),
                    )
                samples: list[dict[str, Any]] = []
                last_summary = None
                for _ in range(iterations):
                    event_call_counter["count"] = 0
                    with _measure_sqlite(sqlite_store) as m:
                        last_summary = reconcile_abandoned_attempts(
                            store,
                            now=now,
                            queue_probe=lambda *_a, **_kw: QueueProbeResult("active", "started"),
                        )
                    m["get_events_calls"] = event_call_counter["count"]
                    samples.append(m)

                results[f"events_{event_count}"] = {
                    **_summarize_runs(samples),
                    "event_count": event_count,
                    "get_events_calls": int(statistics.median(s["get_events_calls"] for s in samples)),
                    "database_stats": _db_page_stats(sqlite_store, db_path),
                    "reconcile_counters": {
                        "scanned_runs": last_summary.scanned_runs if last_summary else 0,
                        "quiet_active_attempts": last_summary.quiet_active_attempts if last_summary else 0,
                        "abandoned_attempts": last_summary.abandoned_attempts if last_summary else 0,
                        "requeued_attempts": last_summary.requeued_attempts if last_summary else 0,
                        "terminal_failed_runs": last_summary.terminal_failed_runs if last_summary else 0,
                        "uncertain_attempts": last_summary.uncertain_attempts if last_summary else 0,
                    },
                }

        # Deterministic check: legacy failure-intent event older than the 500-event console page
        with tempfile.TemporaryDirectory(prefix="fitcv-reconcile-beyond-page-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            db_path = tmp_path / "reconcile_beyond_page.sqlite3"
            os.environ["FITCV_CP_SQLITE_PATH"] = str(db_path)
            set_backend_runtime(None)
            sqlite_store.initialize_control_plane_database(
                db_path, tmp_path / "missing-profile.yaml"
            )
            run_id = "reconcile-legacy-beyond-500"
            attempt_id = "attempt-legacy-500"
            sqlite_store.insert_run(
                PipelineRun(
                    run_id=run_id,
                    run_name="Legacy Intent Beyond Page",
                    status=RunStatus.RUNNING,
                    triggered_by="benchmark",
                    trigger_source="benchmark",
                    jobs_path="bench.json",
                    config_path="bench.yaml",
                    created_at=now - datetime.timedelta(minutes=60),
                    started_at=now - datetime.timedelta(minutes=60),
                )
            )
            sqlite_store.claim_run_attempt(
                run_id=run_id,
                attempt_id=attempt_id,
                owner_token="owner-legacy-500",
                worker_id="worker-legacy-1",
                worker_pid=12345,
                queue_job_id="rq-legacy-500",
                lease_seconds=10,
                now=now - datetime.timedelta(minutes=30),
                database_path=db_path,
            )
            sqlite_store.append_event(
                RunEvent(
                    run_id=run_id,
                    event_id="legacy-failure-intent-0",
                    stage="run_attempt_failure_intent",
                    level="error",
                    message="Legacy failure intent before 600 newer events",
                    created_at=now - datetime.timedelta(minutes=20),
                    payload_json=json.dumps(
                        {
                            "attempt_id": attempt_id,
                            "owner_token": "owner-legacy-500",
                            "queue_job_id": "rq-legacy-500",
                            "error_classification": "transient",
                            "error_summary": "worker_crashed_legacy_intent",
                        }
                    ),
                )
            )
            with sqlite_store._sqlite_connection(db_path) as conn:
                sqlite_store._ensure_process_event_tables(conn)
                for idx in range(600):
                    ev = sqlite_store.build_process_event(
                        process_type="pipeline",
                        process_id=run_id,
                        operation="noise_event",
                        state="recorded",
                        level="info",
                        message=f"Newer event {idx}",
                        payload={"idx": idx},
                        event_id=f"noise-evt-{idx:04d}",
                        recorded_at=now - datetime.timedelta(seconds=600 - idx),
                    )
                    sqlite_store._insert_process_event(conn, ev)
                conn.commit()

            store = ControlPlaneStore(
                backend_runtime=BackendRuntime(backend_type="sqlite", sqlite_path=str(db_path))
            )
            orig_get_events = store.get_events
            get_events_calls = {"count": 0}

            def counted_legacy_get_events(rid: str) -> Any:
                get_events_calls["count"] += 1
                return orig_get_events(rid)

            store.get_events = counted_legacy_get_events  # type: ignore[method-assign]
            from fitcv_cp.retry_settings import RetrySettings

            orig_enqueue = reconciler.enqueue_run_with_job_id
            orig_sleep = reconciler.time.sleep
            orig_retry_settings = reconciler.get_run_retry_settings
            reconciler.enqueue_run_with_job_id = lambda **_kw: (run_id, f"retry-{run_id}-{attempt_id}")  # type: ignore[assignment]
            reconciler.time.sleep = lambda *_a, **_kw: None  # type: ignore[assignment]
            reconciler.get_run_retry_settings = lambda *_a, **_kw: RetrySettings(  # type: ignore[assignment]
                maximum_attempts=3,
                initial_backoff_seconds=0,
                lease_seconds=900,
                reconciler_interval_seconds=30,
                error_detail_limit=2048,
            )
            try:
                with _measure_sqlite(sqlite_store) as m:
                    legacy_summary = reconcile_abandoned_attempts(
                        store,
                        now=now,
                        queue_probe=lambda *_a, **_kw: QueueProbeResult("terminal", "failed"),
                    )
            finally:
                reconciler.enqueue_run_with_job_id = orig_enqueue
                reconciler.time.sleep = orig_sleep
                reconciler.get_run_retry_settings = orig_retry_settings

            refreshed_run = sqlite_store.get_run(run_id)
            results["legacy_event_beyond_page_limit"] = {
                **_summarize_runs([m]),
                "event_count_after_intent": 600,
                "get_events_calls": get_events_calls["count"],
                "legacy_failure_intent_observed": bool(
                    refreshed_run is not None
                    and refreshed_run.error_message == "worker_crashed_legacy_intent"
                ),
                "resulting_run_status": refreshed_run.status.value if refreshed_run is not None else None,
                "resulting_error_message": refreshed_run.error_message if refreshed_run is not None else None,
                "reconcile_counters": {
                    "scanned_runs": legacy_summary.scanned_runs,
                    "abandoned_attempts": legacy_summary.abandoned_attempts,
                    "requeued_attempts": legacy_summary.requeued_attempts,
                    "terminal_failed_runs": legacy_summary.terminal_failed_runs,
                    "uncertain_attempts": legacy_summary.uncertain_attempts,
                },
            }
    finally:
        set_backend_runtime(None)
        if prev_path is None:
            os.environ.pop("FITCV_CP_SQLITE_PATH", None)
        else:
            os.environ["FITCV_CP_SQLITE_PATH"] = prev_path
    return results


def _benchmark_schema_statements(
    sqlite_store: Any,
    *,
    warmups: int,
    iterations: int,
) -> dict[str, Any]:
    """Measure DDL, pragma, query, and lock statements on routine operations against initialized storage."""
    from fitcv_cp.backend_runtime import BackendRuntime, set_backend_runtime
    from fitcv_cp.models import PipelineRun, RunStatus
    from fitcv_cp.reconciler import QueueProbeResult, reconcile_abandoned_attempts
    from fitcv_cp.store import ControlPlaneStore

    prev_path = os.environ.get("FITCV_CP_SQLITE_PATH")
    now = datetime.datetime(2026, 3, 2, 12, 0, 0, tzinfo=datetime.timezone.utc)
    results: dict[str, Any] = {}

    try:
        with tempfile.TemporaryDirectory(prefix="fitcv-schema-stmt-bench-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            db_path = tmp_path / "schema_stmt_bench.sqlite3"
            os.environ["FITCV_CP_SQLITE_PATH"] = str(db_path)
            set_backend_runtime(None)
            sqlite_store.initialize_control_plane_database(
                db_path, tmp_path / "missing-profile.yaml"
            )

            run_id = "schema-bench-run"
            jobs = _synthetic_jobs(50)
            sqlite_store.create_run_bundle(
                PipelineRun(
                    run_id=run_id,
                    run_name="Schema Statement Bench",
                    status=RunStatus.RUNNING,
                    triggered_by="benchmark",
                    trigger_source="benchmark",
                    jobs_path="bench.json",
                    config_path="bench.yaml",
                    created_at=now,
                    started_at=now,
                    total_jobs=50,
                ),
                input_resource={
                    "original_filename": "jobs.json",
                    "media_type": "application/json",
                    "jobs_snapshot_json": json.dumps(jobs),
                    "jobs_manifest_json": "{}",
                    "candidate_profile_name": "Bench",
                    "candidate_profile_json": "{}",
                },
                jobs=jobs,
            )
            sqlite_store.claim_run_attempt(
                run_id=run_id,
                attempt_id="schema-bench-attempt",
                owner_token="owner-schema-bench",
                worker_id="worker-schema-1",
                worker_pid=12345,
                queue_job_id="rq-schema-bench",
                lease_seconds=3600,
                now=now,
                database_path=db_path,
            )
            init_summary = {
                "total_jobs": 50,
                "completed_stages": ["screening"],
                "stage_transition_artifacts": {"stages": {"screening": {"status": "completed"}}},
                "export_results": [
                    {
                        "job_url": jobs[idx]["job_url"],
                        "pipeline_status": "passed",
                        "job_outcome": {"job_key": f"input:{idx}", "stage": "screening", "outcome": "passed"},
                    }
                    for idx in range(50)
                ],
            }
            sqlite_store.commit_run_lifecycle_transition(
                run_id,
                status=RunStatus.RUNNING,
                snapshot_summary=init_summary,
                snapshot_stage_delta=False,
                snapshot_status=RunStatus.RUNNING,
                snapshot_at=now,
            )

            stage_fps = [hashlib.sha256(f"schema-fp-{i}".encode("utf-8")).hexdigest() for i in range(10)]
            stage_entries = [
                {
                    "stage_id": "ranking_ai_score",
                    "input_fingerprint": fp,
                    "candidate_identity": "cand-schema",
                    "config_fingerprint": "cfg-schema",
                    "policy_fingerprint": "pol-schema",
                    "scope": "succeeded",
                    "source_run_id": run_id,
                    "result_status": "valid",
                    "payload": {"ai_score": 0.8, "score_status": "valid"},
                }
                for fp in stage_fps
            ]
            store = ControlPlaneStore(
                backend_runtime=BackendRuntime(backend_type="sqlite", sqlite_path=str(db_path))
            )

            step_idx = 0

            def op_store_stage() -> None:
                sqlite_store.store_reusable_stage_entries(stage_entries)

            def op_lookup_stage() -> None:
                sqlite_store.lookup_reusable_stage_results(
                    "ranking_ai_score",
                    stage_fps,
                    candidate_identity="cand-schema",
                    config_fingerprint="cfg-schema",
                    policy_fingerprint="pol-schema",
                    source_scope="succeeded",
                    limit=10,
                )

            def op_lookup_cv() -> None:
                sqlite_store.lookup_reusable_cv_versions_with_status(
                    stage_fps,
                    limit=10,
                    candidate_identity="cand-schema",
                    config_fingerprint="cfg-schema",
                    policy_fingerprint="pol-schema",
                    source_scope="succeeded_or_checkpointed",
                    require_identity_match=True,
                )

            def op_lifecycle_status() -> None:
                nonlocal step_idx
                step_idx += 1
                sqlite_store.commit_run_lifecycle_transition(
                    run_id,
                    status=RunStatus.RUNNING,
                    progress_completed=step_idx % 7,
                    progress_total=7,
                    checkpoint={"checkpoint_status": "running", "next_stage": "ranking"},
                )

            def op_lifecycle_sparse_snapshot() -> None:
                nonlocal step_idx
                step_idx += 1
                outcome = "rejected" if step_idx % 2 == 0 else "passed"
                sqlite_store.commit_run_lifecycle_transition(
                    run_id,
                    status=RunStatus.RUNNING,
                    snapshot_summary={
                        "total_jobs": 50,
                        "completed_stages": ["screening"],
                        "stage_transition_artifacts": {"stages": {"screening": {"status": "completed"}}},
                        "export_results": [
                            {
                                "job_url": jobs[idx]["job_url"],
                                "pipeline_status": outcome,
                                "job_outcome": {
                                    "job_key": f"input:{idx}",
                                    "stage": "screening",
                                    "outcome": outcome,
                                },
                            }
                            for idx in range(5)
                        ],
                    },
                    snapshot_stage_delta=True,
                    snapshot_status=RunStatus.RUNNING,
                    snapshot_at=now + datetime.timedelta(seconds=step_idx),
                )

            def op_update_status() -> None:
                nonlocal step_idx
                step_idx += 1
                sqlite_store.update_run_status(
                    run_id, RunStatus.RUNNING, progress_completed=step_idx % 7, progress_total=7
                )

            def op_reconcile() -> None:
                reconcile_abandoned_attempts(
                    store,
                    now=now,
                    queue_probe=lambda *_a, **_kw: QueueProbeResult("active", "started"),
                )

            operations = (
                ("store_reusable_stage_entries", op_store_stage),
                ("lookup_reusable_stage_results", op_lookup_stage),
                ("lookup_reusable_cv_versions_with_status", op_lookup_cv),
                ("commit_run_lifecycle_transition_status", op_lifecycle_status),
                ("commit_run_lifecycle_transition_sparse_snapshot", op_lifecycle_sparse_snapshot),
                ("update_run_status", op_update_status),
                ("reconcile_abandoned_attempts", op_reconcile),
            )
            for op_name, op_fn in operations:
                for _ in range(warmups):
                    op_fn()
                samples: list[dict[str, Any]] = []
                for _ in range(iterations):
                    with _measure_sqlite(sqlite_store) as m:
                        op_fn()
                    samples.append(m)
                results[op_name] = _summarize_runs(samples)
    finally:
        set_backend_runtime(None)
        if prev_path is None:
            os.environ.pop("FITCV_CP_SQLITE_PATH", None)
        else:
            os.environ["FITCV_CP_SQLITE_PATH"] = prev_path
    return results


class _MockLlmServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, _MockLlmHandler)
        self.accepted_tcp_connections = 0
        self.requests_received = 0
        self.lock = threading.Lock()

    def get_request(self) -> Any:
        request, address = super().get_request()
        with self.lock:
            self.accepted_tcp_connections += 1
        return request, address

    def handle_error(self, request: Any, client_address: Any) -> None:
        return


class _MockLlmHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body_bytes = self.rfile.read(length)
        req_text = body_bytes.decode("utf-8", errors="ignore")
        with self.server.lock:
            self.server.requests_received += 1

        if "score_reasoning" in req_text or "ai_score" in req_text:
            text_payload = json.dumps({
                "ai_score": 0.84,
                "legacy_model_fit_label": "strong",
                "score_reasoning": "Benchmark mock score.",
                "matched_strengths": ["Python", "SQL"],
                "key_risks": [],
            })
        elif "verdict" in req_text and "corrections" in req_text:
            text_payload = json.dumps({
                "verdict": "PASS",
                "corrections": [],
                "warnings": [],
            })
        elif "required_skills" in req_text or "enrich_extraction" in req_text or "location_type" in req_text:
            text_payload = json.dumps({
                "location": "Berlin, Germany",
                "location_type": "hybrid",
                "language_requirements": [{"language": "English", "expected_level": "B2"}],
                "seniority": "mid",
                "job_family": "engineering",
                "domain": "analytics",
                "required_skills": ["Python", "SQL"],
                "nice_to_have_skills": [],
                "responsibilities": ["Build reliable backend systems."],
            })
        else:
            text_payload = "# Tailored CV\n\n## Experience\n- Built Python and SQL pipelines.\n"

        payload = json.dumps({
            "id": f"resp-{uuid.uuid4().hex[:8]}",
            "output": [{"content": [{"text": text_payload}]}],
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args: Any) -> None:
        return


def _benchmark_llm_transport(*, calls_per_stage: int, warmups: int, iterations: int) -> dict[str, Any]:
    import httpx
    from fitcv import ai_score, enrich, llm_runtime, runtime_routing
    from fitcv.cv_workflow import runtime as cv_workflow_runtime
    from fitcv.runtime_routing import LlmRouting

    server = _MockLlmServer(("127.0.0.1", 0))
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}/v1"
    route = LlmRouting(
        provider="openai_compatible",
        base_url=base_url,
        wire_api="responses",
        model="benchmark-model",
        timeout_seconds=5.0,
        request_start_interval_secs=0.0,
        auth_mode="required",
    )
    config = {
        "pipeline": {"ai_score_top_n": calls_per_stage, "concurrency": {"ranking": 1}},
        "cv_generation_model": "benchmark-model",
        "runtime_inputs": {
            "llm_configuration_snapshot": {
                "revision": 1,
                "tasks": {
                    part: {
                        "provider": "openai_compatible",
                        "base_url": base_url,
                        "wire_api": "responses",
                        "model": "benchmark-model",
                        "timeout_seconds": 5.0,
                        "temperature": 0.0,
                    }
                    for part in (
                        "ranking_ai_score",
                        "enrich_extraction",
                        "cv_generation_structured_write",
                    )
                },
            },
            "system_settings_snapshot": {"maximum_attempts": 1, "initial_backoff_seconds": 0},
        },
    }
    sample_jobs = [
        {
            "title": f"Backend Engineer #{i}",
            "company": "Benchmark Corp",
            "job_url": f"https://jobs.benchmark.test/llm/{i}",
            "description": "Python and SQL data engineering role.",
            "required_skills": ["Python", "SQL"],
            "top_evidence": ["5 years Python and SQL experience"],
        }
        for i in range(calls_per_stage)
    ]
    workflow_state = {
        "job_title": "Backend Engineer",
        "job_description": "Python and SQL data engineering role.",
        "job_review": "Focus on Python and SQL.",
        "candidate_profile": {"name": "Bench Candidate", "summary": "Engineer"},
        "cv_markdown": "# Bench Candidate\n\n- Python & SQL",
        "check_errors": [],
        "corrections": [],
        "revision_count": 0,
        "selected_evidence": ["Python experience"],
        "evidence_selection_summary": {},
        "requirement_context": {},
        "job_source_url": "https://jobs.benchmark.test/llm/0",
        "job_source_label": "Bench",
    }

    original_client_cls = httpx.Client
    original_resolve_route = runtime_routing.resolve_llm_routing
    prev_api_key = os.environ.get("FITCV_LLM_API_KEY")
    os.environ["FITCV_LLM_API_KEY"] = "benchmark-key"
    runtime_routing.resolve_llm_routing = lambda *_args, **_kwargs: route  # type: ignore[assignment]

    stage_results: dict[str, Any] = {}
    try:
        for stage_name in ("ranking_run_ai_scoring", "enrich_enrich_job", "cv_workflow_invoke_agent"):
            latencies: list[float] = []
            peaks: list[int] = []
            clients_created_runs: list[int] = []
            clients_closed_runs: list[int] = []
            tcp_accepted_runs: list[int] = []
            http_reqs_runs: list[int] = []

            for sample_index in range(warmups + iterations):
                llm_runtime.close_ranking_transport_pool()
                counter = {"created": 0, "closed": 0}
                start_tcp = server.accepted_tcp_connections
                start_reqs = server.requests_received

                class _CountingClient(original_client_cls):
                    def __init__(self, *args: Any, **kwargs: Any) -> None:
                        counter["created"] += 1
                        self._counted_close = False
                        super().__init__(*args, **kwargs)

                    def close(self) -> None:
                        if not self._counted_close:
                            self._counted_close = True
                            counter["closed"] += 1
                        super().close()

                    def __exit__(self, *args: Any) -> None:
                        if not self._counted_close:
                            self._counted_close = True
                            counter["closed"] += 1
                        super().__exit__(*args)

                httpx.Client = _CountingClient  # type: ignore[misc]
                tracemalloc.start()
                started = time.perf_counter()
                try:
                    if stage_name == "ranking_run_ai_scoring":
                        rows = ai_score.run_ai_scoring(
                            sample_jobs,
                            "Candidate summary: Python, SQL",
                            config,
                            top_n=calls_per_stage,
                            resolved_route=route,
                        )
                        assert len(rows) == calls_per_stage
                    elif stage_name == "enrich_enrich_job":
                        for job in sample_jobs:
                            row = enrich.enrich_job(job, config, resolved_route=route)
                            assert row.get("title")
                    else:
                        for idx in range(calls_per_stage):
                            res = cv_workflow_runtime._invoke_agent(
                                "cv_workflow.compose.v1",
                                workflow_state,
                                config,
                                structured=False,
                                prompt_resources={
                                    "cv_checklist": "check",
                                    "cv_template": "ref",
                                },
                                transport_pool=llm_runtime.get_llm_transport_pool(),
                            )
                            assert res.get("text")
                finally:
                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                    _cur, peak = tracemalloc.get_traced_memory()
                    tracemalloc.stop()
                    if sample_index >= warmups:
                        latencies.append(elapsed_ms)
                        peaks.append(peak)
                    llm_runtime.close_ranking_transport_pool()
                    httpx.Client = original_client_cls  # type: ignore[misc]

                if sample_index >= warmups:
                    clients_created_runs.append(counter["created"])
                    clients_closed_runs.append(counter["closed"])
                    tcp_accepted_runs.append(server.accepted_tcp_connections - start_tcp)
                    http_reqs_runs.append(server.requests_received - start_reqs)

            stage_results[stage_name] = {
                "measured": True,
                "iterations": iterations,
                "calls_per_iteration": calls_per_stage,
                "latency_ms": {
                    "p50": round(_percentile(latencies, 0.50), 3),
                    "p95": round(_percentile(latencies, 0.95), 3),
                },
                "peak_memory_bytes_max": max(peaks),
                "clients_created_per_iteration": int(statistics.median(clients_created_runs)),
                "clients_closed_per_iteration": int(statistics.median(clients_closed_runs)),
                "accepted_tcp_connections_per_iteration": int(statistics.median(tcp_accepted_runs)),
                "http_requests_per_iteration": int(statistics.median(http_reqs_runs)),
            }
    finally:
        llm_runtime.close_ranking_transport_pool()
        runtime_routing.resolve_llm_routing = original_resolve_route  # type: ignore[assignment]
        httpx.Client = original_client_cls  # type: ignore[misc]
        if prev_api_key is None:
            os.environ.pop("FITCV_LLM_API_KEY", None)
        else:
            os.environ["FITCV_LLM_API_KEY"] = prev_api_key
        server.shutdown()
        server.server_close()

    return stage_results


def _latency_summary(samples: list[float]) -> dict[str, float]:
    return {
        "p50": round(_percentile(samples, 0.50), 3),
        "p95": round(_percentile(samples, 0.95), 3),
        "max": round(max(samples), 3),
    }


def _benchmark_operational_hot_paths(
    sqlite_store: Any,
    *,
    db_path: Path,
    delta_run_id: str,
    polling_run_id: str,
    warmups: int,
    iterations: int,
) -> dict[str, Any]:
    """Measure targeted worker/storage workloads with fixed synthetic inputs."""
    from fitcv_cp.models import PipelineRun
    from fitcv.embeddings import (
        build_job_summary_signature_record,
        embed_shadow_evaluation_pool,
    )
    from fitcv_cp import worker_job
    from fitcv_cp.models import RunStatus
    from fitcv_cp.synonym_policy_io import compile_global_synonym_map

    results: dict[str, Any] = {}

    # Exercise the worker's own eligibility gate together with its selected
    # atomic stage-delta persistence path for a fixed 500-row summary.
    delta_run = sqlite_store.get_run(delta_run_id)
    if delta_run is None:
        raise RuntimeError(f"missing worker delta benchmark run: {delta_run_id}")
    delta_rows = [
        {
            "job_url": f"https://jobs.benchmark.test/job/{idx:05d}",
            "pipeline_status": "passed",
            "job_outcome": {"job_key": f"input:{idx}", "stage": "screening", "outcome": "passed"},
        }
        for idx in range(500)
    ]
    delta_summary = {
        "total_jobs": 500,
        "completed_stages": ["enrichment", "screening"],
        "stage_transition_artifacts": {"stages": {"screening": {"status": "completed"}}},
        "export_results": delta_rows,
    }
    delta_latencies: list[float] = []
    delta_samples: list[dict[str, Any]] = []
    activated = 0
    for sample_index in range(warmups + iterations):
        # Alternate outcome so each measured write applies a real 500-row delta.
        outcome = "rejected" if sample_index % 2 else "passed"
        for row in delta_rows:
            row["pipeline_status"] = outcome
            row["job_outcome"]["outcome"] = outcome
        started = time.perf_counter()
        selected = worker_job._snapshot_stage_delta_is_safe(delta_run, delta_summary)
        if selected:
            activated += int(sample_index >= warmups)
        with _measure_sqlite(sqlite_store) as metrics:
            if selected:
                result = sqlite_store.commit_run_lifecycle_transition(
                    delta_run_id,
                    status=RunStatus.RUNNING,
                    snapshot_summary=delta_summary,
                    snapshot_stage_delta=selected,
                    snapshot_status=RunStatus.RUNNING,
                    snapshot_at=datetime.datetime.now(datetime.timezone.utc),
                )
                if result.get("persistence_status") != "persisted":
                    raise RuntimeError(f"worker stage delta write failed: {result}")
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if sample_index >= warmups:
            delta_latencies.append(elapsed_ms)
            delta_samples.append(metrics)
    results["worker_delta_activation"] = {
        "workload": {"jobs": 500, "warmups": warmups, "iterations": iterations},
        "latency_ms": _latency_summary(delta_latencies),
        "operation_counters": {
            "eligibility_checks": iterations,
            "delta_activations": activated,
            "export_rows_present_per_write": 500,
            "persisted_writes": sum(int(s["sql_dml_statements"] > 0) for s in delta_samples),
            "sql_statements_median": int(statistics.median(s["sql_statements_total"] for s in delta_samples)),
            "writer_lock_ms": _latency_summary([float(s["write_lock_ms_total"]) for s in delta_samples]),
        },
    }

    sparse_rows = [
        {
            "job_url": f"https://jobs.benchmark.test/job/{idx:05d}",
            "pipeline_status": "passed",
            "job_outcome": {"job_key": f"input:{idx}", "stage": "screening", "outcome": "passed"},
        }
        for idx in range(10)
    ]
    sparse_summary = {
        "total_jobs": 500,
        "completed_stages": ["enrichment", "screening"],
        "stage_transition_artifacts": {"stages": {"screening": {"status": "completed"}}},
        "export_results": sparse_rows,
    }
    sparse_latencies: list[float] = []
    sparse_samples: list[dict[str, Any]] = []
    for sample_index in range(warmups + iterations):
        outcome = "rejected" if sample_index % 2 else "passed"
        for row in sparse_rows:
            row["pipeline_status"] = outcome
            row["job_outcome"]["outcome"] = outcome
        started = time.perf_counter()
        with _measure_sqlite(sqlite_store) as metrics:
            result = sqlite_store.commit_run_lifecycle_transition(
                delta_run_id,
                status=RunStatus.RUNNING,
                snapshot_summary=sparse_summary,
                snapshot_stage_delta=True,
                snapshot_status=RunStatus.RUNNING,
                snapshot_at=datetime.datetime.now(datetime.timezone.utc),
            )
        if result.get("persistence_status") != "persisted":
            raise RuntimeError(f"sparse worker delta write failed: {result}")
        if sample_index >= warmups:
            sparse_latencies.append((time.perf_counter() - started) * 1000.0)
            sparse_samples.append(metrics)
    results["sparse_worker_delta"] = {
        "workload": {"total_jobs": 500, "changed_export_rows": 10, "warmups": warmups, "iterations": iterations},
        "latency_ms": _latency_summary(sparse_latencies),
        "writer_lock_ms": _latency_summary(
            [float(sample["write_lock_ms_total"]) for sample in sparse_samples]
        ),
        "operation_counters": {
            "changed_export_rows_per_write": 10,
            "persisted_writes": sum(int(sample["sql_dml_statements"] > 0) for sample in sparse_samples),
            "sql_dml_statements_median": int(
                statistics.median(sample["sql_dml_statements"] for sample in sparse_samples)
            ),
        },
    }
    lock_samples = [float(s["write_lock_ms_total"]) for s in delta_samples]
    results["sqlite_export_writer_lock_occupancy"] = {
        "workload": {"export_rows": 500, "warmups": warmups, "iterations": iterations},
        "writer_lock_hold_ms": _latency_summary(lock_samples),
        "operation_counters": {
            "begin_immediate_locks_median": int(statistics.median(s["begin_immediate_locks"] for s in delta_samples)),
            "sql_dml_statements_median": int(statistics.median(s["sql_dml_statements"] for s in delta_samples)),
            "export_rows_present_per_write": 500,
        },
    }

    # Measure repeated identical standalone export writes separately from the
    # full-snapshot writer workload above. Seed once so every measured update
    # exercises the unchanged projection fast path.
    unchanged_export = json.dumps(
        {"results": delta_rows}, ensure_ascii=False, sort_keys=True, default=str
    )
    seed_result = sqlite_store.update_run_results_export(delta_run_id, unchanged_export)
    if seed_result.get("persistence_status") != "persisted":
        raise RuntimeError(f"export benchmark seed failed: {seed_result}")
    export_update_latencies: list[float] = []
    export_update_samples: list[dict[str, Any]] = []
    for sample_index in range(warmups + iterations):
        started = time.perf_counter()
        with _measure_sqlite(sqlite_store) as metrics:
            result = sqlite_store.update_run_results_export(delta_run_id, unchanged_export)
        if result.get("persistence_status") != "persisted":
            raise RuntimeError(f"unchanged export benchmark write failed: {result}")
        if sample_index >= warmups:
            export_update_latencies.append((time.perf_counter() - started) * 1000.0)
            export_update_samples.append(metrics)
    results["unchanged_export_update"] = {
        "workload": {"export_rows": 500, "warmups": warmups, "iterations": iterations},
        "latency_ms": _latency_summary(export_update_latencies),
        "writer_lock_hold_ms": _latency_summary(
            [float(sample["write_lock_ms_total"]) for sample in export_update_samples]
        ),
        "operation_counters": {
            "projection_refreshes_per_measured_write": 0,
            "sql_dml_statements_median": int(
                statistics.median(sample["sql_dml_statements"] for sample in export_update_samples)
            ),
            "in_lock_sql_dml_statements_median": int(
                statistics.median(sample["in_lock_sql_dml_statements"] for sample in export_update_samples)
            ),
            "in_lock_sql_select_statements_median": int(
                statistics.median(sample["in_lock_sql_select_statements"] for sample in export_update_samples)
            ),
            "begin_immediate_locks_median": int(
                statistics.median(sample["begin_immediate_locks"] for sample in export_update_samples)
            ),
        },
    }

    # Measure changing 500-row export writes (with 500 run_jobs + 500 run_structured_jobs)
    # on both standalone update_run_results_export and commit_run_lifecycle_transition.
    from fitcv.enrich import _ensure_sqlite_run_structured_jobs_table

    export_prep_run_id = "bench-export-prep-500"
    export_prep_jobs = _synthetic_jobs(500)
    export_base_time = datetime.datetime(2026, 1, 2, 12, 0, 0, tzinfo=datetime.timezone.utc)
    export_created = sqlite_store.create_run_bundle(
        PipelineRun(
            run_id=export_prep_run_id,
            run_name="Benchmark Export Prep 500",
            status=RunStatus.RUNNING,
            triggered_by="benchmark",
            trigger_source="benchmark",
            jobs_path="benchmark.json",
            config_path="benchmark.yaml",
            created_at=export_base_time,
            started_at=export_base_time,
            total_jobs=500,
        ),
        input_resource={
            "original_filename": "jobs-export-500.json",
            "media_type": "application/json",
            "jobs_snapshot_json": json.dumps(export_prep_jobs),
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Benchmark Profile",
            "candidate_profile_json": json.dumps({"name": "Benchmark"}),
            "settings_revision": "bench-rev-1",
            "settings_snapshot_json": json.dumps({"pipeline": {"final_top_n": 10}}),
        },
        jobs=export_prep_jobs,
    )
    export_prep_job_ids = export_created["run_job_ids"]
    with sqlite_store._sqlite_connection(db_path) as conn:
        _ensure_sqlite_run_structured_jobs_table(conn)
        conn.executemany(
            """INSERT INTO run_structured_jobs (run_id, job_url, payload_json, enriched_at)
               VALUES (?, ?, ?, ?)""",
            [
                (
                    export_prep_run_id,
                    export_prep_jobs[idx]["job_url"],
                    json.dumps({
                        "run_job_id": export_prep_job_ids[idx],
                        "job_url": export_prep_jobs[idx]["job_url"],
                        "raw_job_fingerprint": export_prep_jobs[idx]["raw_job_fingerprint"],
                        "location": export_prep_jobs[idx]["location"],
                        "location_type": export_prep_jobs[idx]["work_mode"],
                        "seniority": export_prep_jobs[idx]["seniority"],
                        "job_family": export_prep_jobs[idx]["role_family"],
                        "domain": export_prep_jobs[idx]["domain"],
                        "required_skills_canonical": ["python", "sql"],
                        "ai_score": export_prep_jobs[idx]["ai_score"],
                        "score_status": "valid",
                    }),
                    export_base_time.isoformat(),
                )
                for idx in range(len(export_prep_job_ids))
            ],
        )
        conn.commit()

    def _build_export_payload_for_step(step: int) -> str:
        score_delta = 0.01 if step % 2 else 0.0
        rows = [
            {
                "job_url": job["job_url"],
                "raw_job_fingerprint": job["raw_job_fingerprint"],
                "pipeline_status": "passed" if idx % 2 == 0 else "rejected",
                "scores": {
                    "ai_score": round(float(job["ai_score"]) - score_delta, 4),
                    "score_status": "valid",
                    "baseline_rank": idx + 1,
                    "final_rank": idx + 1,
                },
                "job_outcome": {
                    "job_key": f"input:{idx}",
                    "stage": "ranking",
                    "outcome": "passed" if idx % 2 == 0 else "rejected",
                    "reason_code": "bench_export",
                },
            }
            for idx, job in enumerate(export_prep_jobs)
        ]
        return json.dumps({"results": rows}, ensure_ascii=False, sort_keys=True, default=str)

    export_payload_a = _build_export_payload_for_step(0)
    export_payload_b = _build_export_payload_for_step(1)
    changing_export_latencies: list[float] = []
    changing_export_samples: list[dict[str, Any]] = []
    for sample_index in range(warmups + iterations):
        payload = export_payload_a if sample_index % 2 == 0 else export_payload_b
        started = time.perf_counter()
        with _measure_sqlite(sqlite_store) as metrics:
            result = sqlite_store.update_run_results_export(export_prep_run_id, payload)
        if result.get("persistence_status") != "persisted":
            raise RuntimeError(f"changing export benchmark write failed: {result}")
        if sample_index >= warmups:
            changing_export_latencies.append((time.perf_counter() - started) * 1000.0)
            changing_export_samples.append(metrics)

    lifecycle_export_latencies: list[float] = []
    lifecycle_export_samples: list[dict[str, Any]] = []
    for sample_index in range(warmups + iterations):
        payload = export_payload_b if sample_index % 2 == 0 else export_payload_a
        started = time.perf_counter()
        with _measure_sqlite(sqlite_store) as metrics:
            result = sqlite_store.commit_run_lifecycle_transition(
                export_prep_run_id,
                status=RunStatus.RUNNING,
                compatibility_fields={"results_export_json": payload},
            )
        if result.get("persistence_status") != "persisted":
            raise RuntimeError(f"lifecycle export benchmark write failed: {result}")
        if sample_index >= warmups:
            lifecycle_export_latencies.append((time.perf_counter() - started) * 1000.0)
            lifecycle_export_samples.append(metrics)

    def _export_write_summary(latencies: list[float], samples: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "workload": {"export_rows": 500, "structured_rows": 500, "warmups": warmups, "iterations": iterations},
            "latency_ms": _latency_summary(latencies),
            "writer_lock_hold_ms": _latency_summary(
                [float(sample["write_lock_ms_total"]) for sample in samples]
            ),
            "writer_wait_ms": _latency_summary(
                [float(sample["writer_wait_ms_total"]) for sample in samples]
            ),
            "operation_counters": {
                "begin_immediate_locks_median": int(
                    statistics.median(sample["begin_immediate_locks"] for sample in samples)
                ),
                "sql_select_statements_median": int(
                    statistics.median(sample["sql_select_statements"] for sample in samples)
                ),
                "sql_dml_statements_median": int(
                    statistics.median(sample["sql_dml_statements"] for sample in samples)
                ),
                "in_lock_sql_select_statements_median": int(
                    statistics.median(sample["in_lock_sql_select_statements"] for sample in samples)
                ),
                "in_lock_sql_dml_statements_median": int(
                    statistics.median(sample["in_lock_sql_dml_statements"] for sample in samples)
                ),
                "in_lock_rows_returned_median": int(
                    statistics.median(sample["in_lock_rows_returned"] for sample in samples)
                ),
                "in_lock_payload_bytes_returned_median": int(
                    statistics.median(sample["in_lock_payload_bytes_returned"] for sample in samples)
                ),
                "peak_memory_bytes_median": int(
                    statistics.median(sample["peak_memory_bytes"] for sample in samples)
                ),
            },
        }

    results["changing_export_update"] = _export_write_summary(
        changing_export_latencies, changing_export_samples
    )
    results["lifecycle_export_commit"] = _export_write_summary(
        lifecycle_export_latencies, lifecycle_export_samples
    )

    # Compare full compatibility hydration with the compact projection used by
    # the worker cancellation check; this measures reads, not poll cadence.
    polling_paths: dict[str, dict[str, Any]] = {}
    for path_name, read_state in (
        (
            "full_run_hydration",
            lambda: sqlite_store.get_run(polling_run_id),
        ),
        (
            "single_field_cancellation_state",
            lambda: sqlite_store.get_run_cancellation_state(polling_run_id),
        ),
    ):
        poll_samples: list[dict[str, Any]] = []
        poll_latencies: list[float] = []
        for sample_index in range(warmups + iterations):
            started = time.perf_counter()
            with _measure_sqlite(sqlite_store) as metrics:
                current = read_state()
                _ = (
                    current.get("cancel_requested_at")
                    if isinstance(current, dict)
                    else getattr(current, "cancel_requested_at", None) if current else None
                )
            if sample_index >= warmups:
                poll_latencies.append((time.perf_counter() - started) * 1000.0)
                poll_samples.append(metrics)
        polling_paths[path_name] = {
            "latency_ms": _latency_summary(poll_latencies),
            "operation_counters": {
                "get_run_calls": iterations if path_name == "full_run_hydration" else 0,
                "get_run_cancellation_state_calls": iterations if path_name == "single_field_cancellation_state" else 0,
                "cancel_requested_at_reads": iterations,
                "sql_statements_total_median": int(statistics.median(s["sql_statements_total"] for s in poll_samples)),
                "sql_select_statements_median": int(statistics.median(s["sql_select_statements"] for s in poll_samples)),
                "rows_returned_median": int(statistics.median(s["rows_returned"] for s in poll_samples)),
                "sqlite_payload_bytes_returned_median": int(
                    statistics.median(s["payload_bytes_returned"] for s in poll_samples)
                ),
            },
        }
    results["cancellation_control_state_poll"] = {
        "workload": {"run_state_reads": iterations, "warmups": warmups},
        "paths": polling_paths,
    }

    # Hydrate persisted CV artifact diagnostics through the public list API.
    diagnostics_per_artifact = 4
    artifact_count = 64
    diagnostics = [
        {"code": f"bench_diag_{idx}", "message": f"Synthetic diagnostic {idx} " + ("x" * 96)}
        for idx in range(diagnostics_per_artifact)
    ]
    for idx in range(artifact_count):
        sqlite_store.insert_cv_generation_artifact(
            {
                "artifact_id": f"bench-diag-artifact-{idx}",
                "run_id": polling_run_id,
                "attempt_id": f"bench-diag-attempt-{idx}",
                "attempt_number": 1,
                "attempt_kind": "initial",
                "artifact_type": "markdown",
                "artifact_status": "produced",
                "artifact_path": f"benchmark/{idx}.md",
                "idempotency_key": f"bench-diag-key-{idx}",
                "diagnostics": diagnostics,
            },
            database_path=db_path,
        )
    diagnostic_samples: list[dict[str, Any]] = []
    diagnostic_latencies: list[float] = []
    hydrated_count = hydrated_diagnostic_count = hydrated_bytes = 0
    for sample_index in range(warmups + iterations):
        started = time.perf_counter()
        with _measure_sqlite(sqlite_store) as metrics:
            artifacts = sqlite_store.list_cv_generation_artifacts(run_id=polling_run_id, database_path=db_path)
        elapsed = (time.perf_counter() - started) * 1000.0
        if sample_index >= warmups:
            diagnostic_latencies.append(elapsed)
            diagnostic_samples.append(metrics)
            hydrated_count = len(artifacts)
            hydrated_diagnostic_count = sum(len(item.get("diagnostics") or []) for item in artifacts)
            hydrated_bytes = sum(len(json.dumps(item.get("diagnostics") or []).encode("utf-8")) for item in artifacts)
    results["cv_diagnostics_hydration"] = {
        "workload": {"artifacts": artifact_count, "diagnostics_per_artifact": diagnostics_per_artifact, "warmups": warmups, "iterations": iterations},
        "latency_ms": _latency_summary(diagnostic_latencies),
        "operation_counters": {
            "artifact_rows_hydrated": hydrated_count,
            "diagnostics_hydrated": hydrated_diagnostic_count,
            "diagnostic_json_bytes_hydrated": hydrated_bytes,
            "sql_select_statements_median": int(statistics.median(s["sql_select_statements"] for s in diagnostic_samples)),
            "rows_returned_median": int(statistics.median(s["rows_returned"] for s in diagnostic_samples)),
        },
    }

    # The overlap workload uses the production signature/reuse selector and a
    # no-op embed callback, isolating overlap selection from provider inference.
    embedding_count = 800
    overlap_count = 600
    prepared_jobs = _synthetic_jobs(embedding_count)
    contract_fingerprint = "bench-contract-v1"
    for job in prepared_jobs:
        job.update(
            embedding_input_signature=build_job_summary_signature_record(job)["signature"],
            embedding_contract_fingerprint=contract_fingerprint,
            embedding_reuse_status="reused_cached_embedding",
        )
    evaluation_jobs = [dict(job) for job in prepared_jobs[:overlap_count]]
    for job in evaluation_jobs[overlap_count // 2:]:
        job["title"] = str(job.get("title") or "") + " changed for shadow evaluation"
    shadow_only_jobs = _synthetic_jobs(80)
    for idx, job in enumerate(shadow_only_jobs):
        job["job_url"] = f"https://jobs.benchmark.test/shadow-only/{idx:04d}"
    evaluation_jobs.extend(shadow_only_jobs)
    embedding_samples: list[float] = []
    embedded_rows = 0
    embed_calls = 0
    def capture_pending(jobs: list[dict[str, Any]], _config: dict[str, Any]) -> None:
        nonlocal embedded_rows, embed_calls
        embed_calls += 1
        embedded_rows += len(jobs)
    for sample_index in range(warmups + iterations):
        pool = [dict(job) for job in evaluation_jobs]
        started = time.perf_counter()
        embed_shadow_evaluation_pool(prepared_jobs, pool, {}, capture_pending)
        if sample_index >= warmups:
            embedding_samples.append((time.perf_counter() - started) * 1000.0)
    expected_reuse = overlap_count // 2
    results["shadow_embedding_overlap"] = {
        "workload": {"prepared_jobs": embedding_count, "evaluation_pool_jobs": len(evaluation_jobs), "unchanged_overlap_jobs": expected_reuse, "warmups": warmups, "iterations": iterations},
        "latency_ms": _latency_summary(embedding_samples),
        "operation_counters": {
            "signature_calculations": len(evaluation_jobs) * iterations,
            "metadata_reuse_rows_per_iteration": expected_reuse,
            "embed_callback_calls_per_iteration": 1,
            "embed_rows_per_iteration_including_warmups": embedded_rows // (warmups + iterations),
            "embed_rows_total_including_warmups": embedded_rows,
            "embed_callback_calls_total_including_warmups": embed_calls,
        },
    }

    # Repeat the worker's bounded mapping-copy operation and semantic synonym
    # compilation on deterministic inputs; no external taxonomy or LLM is used.
    from fitcv_cp.worker_job import _resolve_worker_reuse_jobs
    mapping_jobs = _synthetic_jobs(1200)
    synonym_map = {f"python_alias_{idx}": "python" for idx in range(400)}
    mapping_samples: list[float] = []
    copied_rows = synonym_rows = 0
    for sample_index in range(warmups + iterations):
        started = time.perf_counter()
        copied = _resolve_worker_reuse_jobs(
            run_id="bench-reuse",
            run_record=None,
            checkpoint_payload={"shortlist": mapping_jobs},
            jobs_path=None,
            ai_top_n=len(mapping_jobs),
        )
        compiled = compile_global_synonym_map("skill", synonym_map)
        if sample_index >= warmups:
            mapping_samples.append((time.perf_counter() - started) * 1000.0)
            copied_rows = len(copied)
            synonym_rows = len(compiled)
    results["repeated_mapping_synonym_processing"] = {
        "workload": {"mapping_candidates": len(mapping_jobs), "synonym_aliases": len(synonym_map), "warmups": warmups, "iterations": iterations},
        "latency_ms": _latency_summary(mapping_samples),
        "operation_counters": {
            "mapping_rows_copied_per_iteration": copied_rows,
            "synonym_entries_compiled_per_iteration": synonym_rows,
            "mapping_rows_copied_total": copied_rows * iterations,
            "synonym_entries_compiled_total": synonym_rows * iterations,
        },
    }

    # Compare the determinism reader's former full-run hydration with the
    # narrow persisted CV-debug projection on runs carrying large unrelated
    # compatibility payloads.
    history_run_count = 64
    debug_records = [
        {
            "status": "accepted",
            "job_url": f"https://jobs.benchmark.test/history/{index}",
            "cv_generation_input_fingerprint": f"input-{index}",
            "validation_evidence_fingerprint": f"evidence-{index}",
        }
        for index in range(16)
    ]
    debug_payload = json.dumps({"debug_records": debug_records}, ensure_ascii=False)
    unrelated_payload = "x" * 8192
    created_at = datetime.datetime.now(datetime.timezone.utc)
    for index in range(history_run_count):
        sqlite_store.insert_run(
            PipelineRun(
                run_id=f"bench-determinism-history-{index:03d}",
                status=RunStatus.SUCCEEDED,
                triggered_by="benchmark",
                trigger_source="benchmark",
                jobs_path="benchmark/jobs.json",
                config_path="benchmark/config.yaml",
                created_at=created_at - datetime.timedelta(seconds=index),
                effective_settings_json=json.dumps({"unused": unrelated_payload}),
                results_export_json=json.dumps({"unused": unrelated_payload}),
                cv_generation_debug_json=debug_payload,
            )
        )
    history_reads: dict[str, dict[str, Any]] = {}
    for path_name, read_history in (
        (
            "full_run_hydration",
            lambda: sqlite_store.list_runs(limit=50, include_archived=True),
        ),
        (
            "cv_debug_projection",
            lambda: sqlite_store.list_run_cv_generation_debug_snapshots(
                exclude_run_id=delta_run_id,
                limit=50,
            ),
        ),
    ):
        samples: list[dict[str, Any]] = []
        latencies: list[float] = []
        returned_count = returned_payload_bytes = 0
        for sample_index in range(warmups + iterations):
            started = time.perf_counter()
            with _measure_sqlite(sqlite_store) as metrics:
                rows = read_history()
            if sample_index >= warmups:
                latencies.append((time.perf_counter() - started) * 1000.0)
                samples.append(metrics)
                returned_count = len(rows)
                payload_key = "cv_generation_debug_json"
                returned_payload_bytes = sum(
                    len(str(row.get(payload_key) or "").encode("utf-8"))
                    if isinstance(row, dict)
                    else len(str(getattr(row, payload_key, "") or "").encode("utf-8"))
                    for row in rows
                )
        history_reads[path_name] = {
            "latency_ms": _latency_summary(latencies),
            "operation_counters": {
                "run_or_snapshot_rows_returned": returned_count,
                "cv_debug_payload_bytes_returned": returned_payload_bytes,
                "sql_statements_total_median": int(statistics.median(s["sql_statements_total"] for s in samples)),
                "sql_select_statements_median": int(statistics.median(s["sql_select_statements"] for s in samples)),
                "rows_returned_median": int(statistics.median(s["rows_returned"] for s in samples)),
                "sqlite_payload_bytes_returned_median": int(
                    statistics.median(s["payload_bytes_returned"] for s in samples)
                ),
            },
        }
    results["cv_determinism_history_read"] = {
        "workload": {
            "historical_runs_with_debug": history_run_count,
            "debug_records_per_run": len(debug_records),
            "unrelated_compatibility_payload_bytes_per_run": len(unrelated_payload.encode("utf-8")) * 2,
            "warmups": warmups,
            "iterations": iterations,
        },
        "paths": history_reads,
    }
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Control-plane operational overhead baseline benchmark.")
    parser.add_argument("--sizes", default="100,500,2000", help="Comma-separated run job counts (default preserves the recorded workload).")
    parser.add_argument("--warmups", type=int, default=2)
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument("--pdf-blob-bytes", type=int, default=8192)
    parser.add_argument("--cv-jobs-per-run", type=int, default=10)
    parser.add_argument("--console-events", type=int, default=500)
    parser.add_argument("--console-deliveries", type=int, default=200)
    parser.add_argument("--console-conflicts", type=int, default=25)
    parser.add_argument("--console-journals", type=int, default=10)
    parser.add_argument("--llm-calls-per-stage", type=int, default=10)
    parser.add_argument("--skip-llm-transport", action="store_true", help="Skip the local mock-server transport benchmark entirely.")
    parser.add_argument("--output", default="", help="Optional JSON report output path.")
    args = parser.parse_args()

    run_sizes = [int(v.strip()) for v in args.sizes.split(",") if v.strip()]
    if not run_sizes or any(s < 1 for s in run_sizes):
        parser.error("--sizes must contain positive integers")
    if 500 not in run_sizes:
        parser.error("--sizes must include 500 for the controlled stage-delta/full-snapshot comparison")
    if args.warmups < 0 or args.iterations < 1:
        parser.error("--warmups must be >= 0 and --iterations >= 1")

    prev_sqlite_path = os.environ.get("FITCV_CP_SQLITE_PATH")
    prev_event_dir = os.environ.get("FITCV_CP_LOCAL_EVENT_HISTORY_DIR")

    from fitcv_cp import sqlite_store
    from fitcv_cp.models import RunStatus

    report: dict[str, Any] = {
        "schema_version": "control_plane_overhead_baseline_v2",
        "environment": {
            "python_version": platform.python_version(),
            "sqlite_version": sqlite3.sqlite_version,
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        },
        "workload": {
            "run_sizes": run_sizes,
            "warmups": args.warmups,
            "iterations": args.iterations,
            "pdf_blob_bytes_configured": args.pdf_blob_bytes,
            "cv_jobs_per_run": args.cv_jobs_per_run,
            "console_events": args.console_events,
            "console_deliveries": args.console_deliveries,
            "console_conflicts": args.console_conflicts,
            "console_journals": args.console_journals,
            "llm_calls_per_stage": args.llm_calls_per_stage,
            "skip_llm_transport": args.skip_llm_transport,
            "operational_hot_path_iterations": args.iterations,
            "operational_hot_path_warmups": args.warmups,
        },
        "storage_reads": {},
        "storage_writes": {},
        "llm_transport": {},
        "limitations": [
            "stdlib sqlite3 does not expose C-level B-tree rows/pages scanned prior to WHERE filtering; sqlite_rows_returned and sqlite_payload_bytes_returned measure rows and column payloads materialized across cursor fetch calls.",
            "LLM transport benchmark uses a local loopback ThreadingHTTPServer with instant mock JSON responses; measured latency reflects client/transport/runtime overhead and excludes remote provider inference time.",
            "Polling cadence, end-to-end CV generation, retry behavior, and cold-cache behavior are unavailable in this local seeded benchmark and are not measured.",
            "Ranking reuse invokes the production pipeline fingerprint/evidence collector and indexed mapping on synthetic fixtures; it does not invoke the worker-side precollector, run_pipeline end-to-end, or provider inference.",
            "Snapshot preparation latency is measured through the pure preparation boundary before the first SQLite connection; lock wait and hold are instrumented separately. Concurrent heartbeat activity is a repeated RUNNING status refresh paired with run-detail reads.",
            "The sparse snapshot density benchmark directly calls commit_run_lifecycle_transition and constructs changed export_results rows itself. The live pipeline stage-progress summary omits export_results, so worker progress callbacks currently use the full-snapshot path; the sparse figures measure storage handling only, not the production worker boundary or end-to-end worker scheduling.",
            "lookup_reusable_stage_results returns a plain mapping without per-fingerprint hit/miss/unresolved status. Callers must pass a sufficient limit; the post-change fixture completed 1,001- and 2,000-hit requests when the limit matched the requested set, but cap exhaustion is not represented by the API.",
            "fitcv.pipeline now batches CV reuse resolution through _lookup_reusable_cv_versions_batch before bounded generation scheduling. The benchmark's sequential-versus-batched CV figures exercise the storage lookup harness, not run_pipeline scheduling end-to-end.",
            "Operational hot-path measurements use fixed synthetic workloads under the same harness configuration; paired before/after comparisons require running the same benchmark revision before and after a change. Cancellation polling measures repeated durable run-state reads, not the worker's two-second throttle cadence. Shadow embedding overlap uses a no-op callback to exclude provider inference.",
        ],
    }

    try:
        with tempfile.TemporaryDirectory(prefix="fitcv-overhead-bench-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            db_path = tmp_path / "control_plane_bench.sqlite3"
            event_dir = tmp_path / "event_history"
            seed_info = _seed_storage_db(
                sqlite_store,
                db_path,
                event_dir,
                run_sizes=run_sizes,
                pdf_blob_bytes=args.pdf_blob_bytes,
                cv_jobs_per_run=args.cv_jobs_per_run,
                console_event_count=args.console_events,
                console_delivery_count=args.console_deliveries,
                console_conflict_count=args.console_conflicts,
                console_journal_count=args.console_journals,
            )
            report["workload"]["pdf_blob_bytes_actual"] = seed_info["pdf_blob_bytes_actual"]

            # 1. query_run_jobs unfiltered & filtered across run sizes
            job_query_results: dict[str, Any] = {}
            for size in run_sizes:
                run_id = seed_info["run_ids"][size]
                for label, kwargs in (
                    ("unfiltered_p1_20", {"page": 1, "page_size": 20, "sort": "score_desc"}),
                    (
                        "filtered_stage_search_title",
                        {
                            "page": 1,
                            "page_size": 20,
                            "stage": "screening",
                            "result_bucket": "passed",
                            "search": "analytics",
                            "job_title_include": ["Engineer"],
                            "job_title_exclude": ["Intern"],
                            "sort": "score_desc",
                        },
                    ),
                ):
                    for _ in range(args.warmups):
                        sqlite_store.query_run_jobs(run_id, **kwargs)
                    samples: list[dict[str, Any]] = []
                    for _ in range(args.iterations):
                        with _measure_sqlite(sqlite_store) as m:
                            res = sqlite_store.query_run_jobs(run_id, **kwargs)
                        m["returned_items"] = len(res["items"])
                        samples.append(m)
                    key = f"size_{size}_{label}"
                    job_query_results[key] = {
                        **_summarize_runs(samples),
                        "returned_items": samples[-1]["returned_items"],
                        "total_matched": res["total"],
                    }
            report["storage_reads"]["query_run_jobs"] = job_query_results

            # 2. Console get_process_events
            console_run_id = seed_info["console_run_id"]
            for _ in range(args.warmups):
                sqlite_store.get_process_events("pipeline", console_run_id, limit=50, direction="before")
            console_samples: list[dict[str, Any]] = []
            for _ in range(args.iterations):
                with _measure_sqlite(sqlite_store) as m:
                    evt_page = sqlite_store.get_process_events("pipeline", console_run_id, limit=50, direction="before")
                m["returned_events"] = len(evt_page["events"])
                m["returned_deliveries"] = len(evt_page["deliveries"])
                m["returned_conflicts"] = len(evt_page["integrity_conflicts"])
                console_samples.append(m)
            report["storage_reads"]["get_process_events_limit_50"] = {
                **_summarize_runs(console_samples),
                "returned_events": console_samples[-1]["returned_events"],
                "returned_deliveries": console_samples[-1]["returned_deliveries"],
                "returned_conflicts": console_samples[-1]["returned_conflicts"],
            }

            # 3. get_run_detail & list_runs on largest run / DB
            largest_run_id = seed_info["run_ids"][max(run_sizes)]
            for _ in range(args.warmups):
                sqlite_store.get_run_detail(largest_run_id)
                sqlite_store.list_runs(limit=50, include_archived=False)
            detail_samples: list[dict[str, Any]] = []
            list_samples: list[dict[str, Any]] = []
            for _ in range(args.iterations):
                with _measure_sqlite(sqlite_store) as m:
                    sqlite_store.get_run_detail(largest_run_id)
                detail_samples.append(m)
                with _measure_sqlite(sqlite_store) as m:
                    sqlite_store.list_runs(limit=50, include_archived=False)
                list_samples.append(m)
            report["storage_reads"]["get_run_detail_largest"] = _summarize_runs(detail_samples)
            report["storage_reads"]["list_runs_50"] = _summarize_runs(list_samples)
            report["storage_reads"]["ranking_reuse_lookup_batched"] = _benchmark_ranking_reuse_batches(
                sqlite_store,
                source_run_id=largest_run_id,
                unique_count=max(120, min(max(run_sizes), 250)),
                batch_sizes=(50, 100, 200),
                warmups=args.warmups,
                iterations=args.iterations,
            )
            report["storage_reads"]["ranking_reuse_preparation"] = _benchmark_ranking_reuse_preparation(
                sqlite_store,
                unique_count=max(120, min(max(run_sizes), 250)),
                warmups=args.warmups,
                iterations=args.iterations,
            )
            report["storage_reads"]["resumed_ranking_snapshot_coverage"] = _benchmark_resumed_ranking_coverage(
                sqlite_store,
                source_run_id=largest_run_id,
                unique_count=max(120, min(max(run_sizes), 250)),
                warmups=args.warmups,
                iterations=args.iterations,
            )
            report["storage_reads"]["ranking_identity_cardinality"] = _benchmark_ranking_identity_cardinality(
                sqlite_store,
                succeeded_run_id=largest_run_id,
                running_run_id=seed_info["snapshot_run_id"],
                warmups=args.warmups,
                iterations=args.iterations,
            )
            report["storage_reads"]["cv_history_variants"] = _benchmark_cv_history_variants(
                sqlite_store,
                pdf_blob_bytes=args.pdf_blob_bytes,
                warmups=args.warmups,
                iterations=args.iterations,
            )
            report["storage_reads"]["reconciliation_event_growth"] = _benchmark_reconciliation_event_growth(
                sqlite_store,
                warmups=args.warmups,
                iterations=args.iterations,
            )

            # 4. Storage writes: update_run_status and persist_pipeline_snapshot
            medium_size = run_sizes[min(1, len(run_sizes) - 1)]
            write_run_id = seed_info["run_ids"][medium_size]
            status_samples: list[dict[str, Any]] = []
            snapshot_samples: list[dict[str, Any]] = []
            snapshot_summary = {
                "total_jobs": medium_size,
                "completed_stages": ["enrichment", "screening"],
                "export_results": [
                    {
                        "job_url": f"https://jobs.benchmark.test/job/{idx:05d}",
                        "pipeline_status": "passed" if idx % 2 == 0 else "rejected",
                        "job_outcome": {
                            "job_key": f"input:{idx}",
                            "stage": "screening",
                            "outcome": "passed" if idx % 2 == 0 else "rejected",
                            "reason_code": "bench_snapshot",
                        },
                    }
                    for idx in range(medium_size)
                ],
            }
            for _ in range(args.warmups):
                sqlite_store.update_run_status(write_run_id, RunStatus.RUNNING, progress_completed=2, progress_total=7)
                sqlite_store.persist_pipeline_snapshot(
                    write_run_id,
                    snapshot_summary,
                    run_status=RunStatus.RUNNING,
                    snapshot_at=datetime.datetime.now(datetime.timezone.utc),
                )
            for idx in range(args.iterations):
                with _measure_sqlite(sqlite_store) as m:
                    sqlite_store.update_run_status(
                        write_run_id,
                        RunStatus.RUNNING,
                        progress_completed=2 + (idx % 5),
                        progress_total=7,
                    )
                status_samples.append(m)
                with _measure_sqlite(sqlite_store) as m:
                    sqlite_store.persist_pipeline_snapshot(
                        write_run_id,
                        snapshot_summary,
                        run_status=RunStatus.RUNNING,
                        snapshot_at=datetime.datetime.now(datetime.timezone.utc),
                    )
                snapshot_samples.append(m)
            report["storage_writes"][f"update_run_status_size_{medium_size}"] = _summarize_runs(status_samples)
            report["storage_writes"][f"persist_pipeline_snapshot_size_{medium_size}"] = _summarize_runs(snapshot_samples)

            report["storage_writes"]["controlled_500_job_snapshot_paths"] = _benchmark_snapshot_paths(
                sqlite_store,
                run_id=seed_info["snapshot_run_id"],
                job_count=500,
                warmups=args.warmups,
                iterations=args.iterations,
            )
            report["storage_writes"]["snapshot_change_density"] = _benchmark_snapshot_change_workloads(
                sqlite_store,
                run_ids=seed_info["run_ids"],
                warmups=args.warmups,
                iterations=args.iterations,
                concurrent_activity=True,
                heartbeat_run_id=seed_info["snapshot_run_id"],
            )
            report["storage_writes"]["sparse_snapshot_densities"] = _benchmark_true_sparse_snapshot_densities(
                sqlite_store,
                run_sizes=run_sizes,
                warmups=args.warmups,
                iterations=args.iterations,
            )
            report["storage_writes"]["schema_statements"] = _benchmark_schema_statements(
                sqlite_store,
                warmups=args.warmups,
                iterations=args.iterations,
            )

            report["operational_hot_paths"] = _benchmark_operational_hot_paths(
                sqlite_store,
                db_path=db_path,
                delta_run_id=seed_info["snapshot_run_id"],
                polling_run_id=seed_info["snapshot_run_id"],
                warmups=args.warmups,
                iterations=args.iterations,
            )

        # 5. LLM transport benchmark
        if not args.skip_llm_transport:
            report["llm_transport"] = _benchmark_llm_transport(
                calls_per_stage=args.llm_calls_per_stage,
                warmups=args.warmups,
                iterations=args.iterations,
            )
        else:
            report["llm_transport"] = {"measured": False, "reason": "skipped_by_flag", "provider_calls": 0}
    finally:
        if prev_sqlite_path is None:
            os.environ.pop("FITCV_CP_SQLITE_PATH", None)
        else:
            os.environ["FITCV_CP_SQLITE_PATH"] = prev_sqlite_path
        if prev_event_dir is None:
            os.environ.pop("FITCV_CP_LOCAL_EVENT_HISTORY_DIR", None)
        else:
            os.environ["FITCV_CP_LOCAL_EVENT_HISTORY_DIR"] = prev_event_dir

    rendered = json.dumps(report, indent=2)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    main()
