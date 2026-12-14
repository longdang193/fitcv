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
        col_names = [str(desc[0] or "") for desc in (self.description or ())]
        pdf_idx = col_names.index("pdf_content_blob") if "pdf_content_blob" in col_names else -1
        for row in rows:
            try:
                values = tuple(row)
            except TypeError:
                values = (row,)
            row_bytes = sum(_value_byte_length(v) for v in values)
            conn._metrics["payload_bytes_returned"] += row_bytes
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
        elif normalized.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")):
            self._metrics["sql_dml_statements"] += 1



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
            sinks = ("sse",) if idx < console_delivery_count else ()
            sqlite_store._insert_process_event(conn, ev, delivery_sinks=sinks)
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
        "peak_memory_bytes": {
            "median": int(statistics.median(memories)),
            "max": max(memories),
        },
        "sql_statements_total": int(statistics.median(s["sql_statements_total"] for s in samples)),
        "sql_statements_non_pragma": int(statistics.median(s["sql_statements_non_pragma"] for s in samples)),
        "sql_ddl_statements": int(statistics.median(s["sql_ddl_statements"] for s in samples)),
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
    from fitcv.evidence import build_evidence_projection
    from fitcv.pipeline import _IndexedRankingReuseMapping, _collect_ranking_reuse_fingerprints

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
    fingerprint_samples: list[float] = []
    fingerprints: list[str] = []
    for sample_index in range(warmups + iterations):
        started = time.perf_counter()
        collected = _collect_ranking_reuse_fingerprints(
            shortlist=shortlist,
            candidate_summary="Benchmark candidate: senior data engineer with Python, SQL, and production pipeline experience.",
            profile=profile,
            config=config,
            evidence_projection=evidence_projection,
            resolved_route=None,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if sample_index >= warmups:
            fingerprint_samples.append(elapsed_ms)
        fingerprints = collected
    fingerprints = list(dict.fromkeys(fingerprints))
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
            "production_boundary": "fitcv.pipeline._collect_ranking_reuse_fingerprints then fitcv.pipeline._IndexedRankingReuseMapping.prefetch",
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
        "schema_version": "control_plane_overhead_baseline_v1",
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
