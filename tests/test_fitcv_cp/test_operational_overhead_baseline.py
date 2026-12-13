"""Characterization tests for Task 1.1-1.3 baseline behavior (storage, console events, LLM transport)."""

from __future__ import annotations

import datetime
import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from fitcv import ai_score, enrich, llm_runtime
from fitcv.cv_workflow import runtime as cv_workflow_runtime
from fitcv.enrich import _ensure_sqlite_run_structured_jobs_table
from fitcv.runtime_routing import LlmRouting
from fitcv_cp import sqlite_store
from fitcv_cp.models import PipelineRun, RunStatus
from fitcv_cp.run_artifact_contracts import build_final_cv_evidence_envelope


@pytest.fixture(autouse=True)
def _isolated_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "baseline_cp.sqlite3"
    event_dir = tmp_path / "event_history"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    monkeypatch.setenv("FITCV_CP_LOCAL_EVENT_HISTORY_DIR", str(event_dir))
    monkeypatch.setattr(sqlite_store, "get_backend_runtime", lambda: None)
    sqlite_store.initialize_control_plane_database(db_path, tmp_path / "missing-profile.yaml")


def _seed_run(
    run_id: str,
    jobs: list[dict[str, Any]],
    *,
    status: RunStatus = RunStatus.SUCCEEDED,
    results_export_json: str | None = None,
    settings_used_json: str | None = None,
    total_jobs: int | None = None,
    passed_filter: int = 0,
    rejected_jobs: int = 0,
) -> list[str]:
    now = datetime.datetime(2026, 2, 1, 10, 0, 0, tzinfo=datetime.timezone.utc)
    run = PipelineRun(
        run_id=run_id,
        run_name=f"Run {run_id}",
        status=status,
        triggered_by="test",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path="config.yaml",
        created_at=now,
        started_at=now,
        finished_at=now if status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED} else None,
        total_jobs=total_jobs if total_jobs is not None else len(jobs),
        passed_filter=passed_filter,
        rejected_jobs=rejected_jobs,
        results_export_json=results_export_json,
        settings_used_json=settings_used_json,
    )
    created = sqlite_store.create_run_bundle(
        run,
        input_resource={
            "original_filename": "jobs.json",
            "media_type": "application/json",
            "jobs_snapshot_json": json.dumps(jobs),
            "jobs_manifest_json": "{}",
            "candidate_profile_name": "Candidate",
            "candidate_profile_json": json.dumps({"name": "Candidate"}),
            "settings_revision": "rev-1",
            "settings_snapshot_json": settings_used_json or "{}",
        },
        jobs=jobs,
    )
    return list(created["run_job_ids"])


def test_query_run_jobs_ordering_pagination_and_filters() -> None:
    jobs = [
        {
            "title": "beta Analytics Engineer",
            "company": "AlphaCo",
            "job_url": "https://jobs.example.test/b",
            "ai_score": 0.75,
            "score_status": "valid",
            "required_skills": ["Python", "SQL"],
        },
        {
            "title": "Alpha Analytics Engineer",
            "company": "BetaCo",
            "job_url": "https://jobs.example.test/a",
            "ai_score": 0.75,
            "score_status": "valid",
            "required_skills": ["Python"],
        },
        {
            "title": "Senior ML Engineer",
            "company": "GammaCo",
            "job_url": "https://jobs.example.test/c",
            "ai_score": 0.92,
            "score_status": "valid",
            "required_skills": ["PyTorch"],
        },
        {
            "title": "Analytics Intern",
            "company": "DeltaCo",
            "job_url": "https://jobs.example.test/d",
            "ai_score": 0.85,
            "score_status": "valid",
            "required_skills": ["Excel"],
        },
        {
            "title": "Unscored Engineer",
            "company": "EpsilonCo",
            "job_url": "https://jobs.example.test/e",
            "required_skills": ["Go"],
        },
    ]
    run_job_ids = _seed_run("run-order-filters", jobs)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        stage_rows = [
            (run_job_ids[0], "screening", "passed", "passed", "good_fit", "{}"),
            (run_job_ids[1], "screening", "passed", "passed", "good_fit", "{}"),
            (run_job_ids[2], "screening", "rejected", "rejected", "missing_skill", "{}"),
            (run_job_ids[3], "screening", "skipped", "skipped", "rule_skip", json.dumps({"skip_is_terminal_rejection": True})),
            (run_job_ids[4], "screening", "skipped", "skipped", "not_reached", json.dumps({"skip_is_terminal_rejection": False})),
        ]
        conn.executemany(
            """INSERT INTO run_job_stage_results
               (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
               VALUES (?, ?, ?, ?, ?, ?)""",
            stage_rows,
        )
        conn.executemany(
            "UPDATE run_jobs SET current_stage_id='screening' WHERE run_job_id=?",
            [(jid,) for jid in run_job_ids],
        )
        conn.commit()

    # score_desc: scored descending, then case-insensitive title tiebreak, unscored last
    by_score = sqlite_store.query_run_jobs("run-order-filters", page=1, page_size=10, sort="score_desc")
    assert [item["title"] for item in by_score["items"]] == [
        "Senior ML Engineer",
        "Analytics Intern",
        "Alpha Analytics Engineer",
        "beta Analytics Engineer",
        "Unscored Engineer",
    ]

    # title_asc: case-insensitive alphabetical ordering
    by_title = sqlite_store.query_run_jobs("run-order-filters", page=1, page_size=10, sort="title_asc")
    assert [item["title"] for item in by_title["items"]] == [
        "Alpha Analytics Engineer",
        "Analytics Intern",
        "beta Analytics Engineer",
        "Senior ML Engineer",
        "Unscored Engineer",
    ]

    # skip_is_terminal_rejection maps skipped -> rejected bucket
    rejected = sqlite_store.query_run_jobs(
        "run-order-filters", stage="screening", result_bucket="rejected", page=1, page_size=10
    )
    assert [item["title"] for item in rejected["items"]] == ["Senior ML Engineer", "Analytics Intern"]
    # Full-population totals are preserved even when result_bucket filters items
    assert rejected["total"] == 2
    assert (rejected["passed"], rejected["rejected"], rejected["skipped"], rejected["total_evaluated"]) == (2, 2, 1, 5)

    # Combined search + title include/exclude filters
    filtered = sqlite_store.query_run_jobs(
        "run-order-filters",
        search="SQL",
        job_title_include=["Analytics"],
        job_title_exclude=["Intern"],
        page=1,
        page_size=10,
    )
    assert [item["title"] for item in filtered["items"]] == ["beta Analytics Engineer"]
    assert filtered["total"] == 1


def test_initialized_lifecycle_write_skips_schema_ddl(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_run("run-schema-fast-path", [{"title": "Schema gate"}], status=RunStatus.RUNNING)
    statements: list[str] = []
    original_connection = sqlite_store._sqlite_connection

    @contextmanager
    def traced_connection(*args: Any, **kwargs: Any) -> Any:
        with original_connection(*args, **kwargs) as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    monkeypatch.setattr(sqlite_store, "_sqlite_connection", traced_connection)
    sqlite_store.update_run_status("run-schema-fast-path", RunStatus.SUCCEEDED)

    ddl = [
        statement for statement in statements
        if statement.lstrip().upper().startswith(("CREATE ", "ALTER ", "DROP "))
    ]
    assert ddl == []


def test_routine_write_rejects_unsupported_schema_before_mutation() -> None:
    _seed_run("run-unsupported-schema", [{"title": "Schema gate"}], status=RunStatus.RUNNING)
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.execute("PRAGMA user_version = 2")
        conn.commit()

    with pytest.raises(sqlite_store.DatabaseSchemaIncompatibleError):
        sqlite_store.update_run_status("run-unsupported-schema", RunStatus.SUCCEEDED)

    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 2


def test_query_run_jobs_cv_stage_fallback_and_cv_outcomes_population() -> None:
    jobs = [
        {"title": "Job Accepted", "job_url": "https://jobs.example.test/1"},
        {"title": "Job Review", "job_url": "https://jobs.example.test/2"},
        {"title": "Job Analysis Only", "job_url": "https://jobs.example.test/3"},
        {"title": "Job Skipped Early", "job_url": "https://jobs.example.test/4"},
    ]
    run_job_ids = _seed_run("run-cv-outcomes", jobs)
    md_bytes = b"# CV\n"
    md_sum = hashlib.sha256(md_bytes).hexdigest()
    pdf_bytes = b"%PDF-1.4\n%content"
    pdf_sum = hashlib.sha256(pdf_bytes).hexdigest()
    evidence = build_final_cv_evidence_envelope(
        artifact_version_id="ver-1",
        content_checksum=md_sum,
        stored_artifact_version_id="ver-1",
        stored_content_checksum=md_sum,
        run_job_id=run_job_ids[0],
        trace_id="t1",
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
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        conn.executemany(
            """INSERT INTO run_job_stage_results
               (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                (run_job_ids[0], "cv-generation", "generated", "generated", "ok", "{}"),
                (run_job_ids[1], "cv-generation", "review_required", "review_required", "needs_review", "{}"),
                (run_job_ids[2], "cv-analysis", "passed", "passed", "fit_ok", "{}"),
                (run_job_ids[3], "shortlisting", "skipped", "skipped", "not_shortlisted", "{}"),
            ],
        )
        conn.execute(
            """INSERT INTO cv_versions (
                version_id, run_job_id, ordinal, generation_status, created_at,
                filename, media_type, content_length, content_checksum, content_blob,
                run_id, job_url, quality_warnings_json, pdf_status, submission_clearance,
                pdf_filename, pdf_media_type, pdf_content_length, pdf_content_checksum, pdf_content_blob
            ) VALUES ('ver-1', ?, 1, 'generated', '2026-02-01T10:00:00+00:00',
                      'cv.md', 'text/markdown; charset=utf-8', ?, ?, ?, 'run-cv-outcomes',
                      'https://jobs.example.test/1', ?, 'generated', 'eligible',
                      'cv.pdf', 'application/pdf', ?, ?, ?)""",
            (
                run_job_ids[0],
                len(md_bytes),
                md_sum,
                md_bytes,
                json.dumps(evidence),
                len(pdf_bytes),
                pdf_sum,
                pdf_bytes,
            ),
        )
        conn.execute("UPDATE run_jobs SET current_cv_version_id='ver-1' WHERE run_job_id=?", (run_job_ids[0],))
        sqlite_store._refresh_run_job_result_aggregates_in_conn(conn, "run-cv-outcomes")
        conn.commit()

    # stage='cv-generation' falls back to cv-analysis when cv-generation row is absent
    cv_stage = sqlite_store.query_run_jobs("run-cv-outcomes", stage="cv-generation", page=1, page_size=10)
    assert {item["title"] for item in cv_stage["items"]} == {
        "Job Accepted",
        "Job Review",
        "Job Analysis Only",
    }
    accepted_item = next(item for item in cv_stage["items"] if item["title"] == "Job Accepted")
    assert accepted_item["capabilities"]["download_md"] is True
    assert accepted_item["capabilities"]["download_pdf"] is True
    assert accepted_item["capabilities"]["retry_pdf"] is False

    # Full-population cv_outcomes across all 4 jobs (review_required without usable CV counts as rejected)
    assert cv_stage["cv_outcomes"] == {
        "total": 4,
        "passed": 2,
        "rejected": 1,
        "skipped": 1,
        "accepted": 1,
        "review_required": 1,
        "not_validated": 0,
        "pdf_failed": 0,
        "failed": 0,
        "analysis_only": 1,
        "running": 0,
    }


def test_historical_compatibility_backfill_and_run_detail_integrity() -> None:
    jobs = [
        {
            "title": "Historical Engineer",
            "job_url": "https://jobs.example.test/hist-1",
            "description": "Historical JD body",
            "raw_job_fingerprint": "fp-hist-1",
        },
        {
            "title": "Legacy Partial Job",
            "job_url": "https://jobs.example.test/hist-2",
        },
    ]
    export_payload = {
        "results": [
            {
                "job_url": "https://jobs.example.test/hist-1",
                "raw_job_fingerprint": "fp-hist-1",
                "scores": {"ai_score": 0.62, "score_status": "valid", "baseline_rank": 18, "final_rank": 18},
                "cv_analysis": {
                    "fit_classification": "moderate_fit",
                    "ranking_fit_label": "moderate",
                    "experience_evidence_summary": {"matched_count": 2},
                },
            }
        ]
    }
    run_job_ids = _seed_run(
        "run-historical-compat",
        jobs,
        results_export_json=json.dumps(export_payload),
        settings_used_json=json.dumps({"pipeline": {"final_top_n": 10}}),
        total_jobs=2,
        passed_filter=2,
        rejected_jobs=0,
    )
    with sqlite_store._sqlite_connection(Path(sqlite_store._local_sqlite_path())) as conn:
        _ensure_sqlite_run_structured_jobs_table(conn)
        conn.execute(
            """INSERT INTO run_structured_jobs (run_id, job_url, payload_json, enriched_at)
               VALUES (?, ?, ?, ?)""",
            (
                "run-historical-compat",
                "https://jobs.example.test/hist-1",
                json.dumps({
                    "job_url": "https://jobs.example.test/hist-1",
                    "raw_job_fingerprint": "fp-hist-1",
                    "actual_location": {"city": "Munich", "country": "Germany"},
                    "location_type": "onsite",
                    "language_requirements": [{"language": "German"}, {"language": "English"}],
                    "seniority": "senior",
                    "job_family": "software",
                    "domain": "cloud",
                    "required_skills_canonical": ["kubernetes", "python"],
                }),
                "2026-02-01T10:00:00+00:00",
            ),
        )
        conn.execute(
            """INSERT INTO run_job_stage_results
               (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
               VALUES (?, 'ranking', 'passed', 'ranked', 'outside_top_n', '{}')""",
            (run_job_ids[0],),
        )
        conn.execute(
            """INSERT INTO run_job_stage_results
               (run_job_id, stage_id, status, outcome_code, reason_code, evidence_json)
               VALUES (?, 'screening', 'rejected', 'rejected', 'no_desc', '{}')""",
            (run_job_ids[1],),
        )
        conn.execute("UPDATE run_jobs SET current_stage_id='ranking' WHERE run_job_id=?", (run_job_ids[0],))
        conn.execute("UPDATE run_jobs SET current_stage_id='screening' WHERE run_job_id=?", (run_job_ids[1],))
        conn.commit()

    result = sqlite_store.query_run_jobs("run-historical-compat", page=1, page_size=10)
    by_title = {item["title"]: item for item in result["items"]}
    hist = by_title["Historical Engineer"]
    assert hist["location"] == "Munich, Germany"
    assert hist["work_mode"] == "onsite"
    assert hist["language"] == "German, English"
    assert hist["skills"] == ["kubernetes", "python"]
    assert hist["ai_score"] == 0.62
    assert hist["final_rank"] == 18
    assert hist["outside_final_top_n"] is True
    assert hist["capabilities"]["cv_generate"] is True

    # get_run_detail detects stored vs recomputed count mismatch on terminal runs
    detail = sqlite_store.get_run_detail("run-historical-compat")
    assert detail is not None
    assert detail["counts"]["passed"] == 1
    assert detail["counts"]["rejected"] == 1
    assert detail["integrity_warnings"] and detail["integrity_warnings"][0]["code"] == "run_count_mismatch"

    # Compatibility PipelineRun round-trip
    loaded = sqlite_store.get_run("run-historical-compat")
    assert loaded is not None and loaded.results_export_json is not None
    assert any(r.run_id == "run-historical-compat" for r in sqlite_store.list_runs(limit=10))


def test_baseline_schema_and_console_journal_behaviors() -> None:
    db_path = Path(sqlite_store._local_sqlite_path())
    _seed_run("run-baseline-char", [{"title": "Job 1", "job_url": "https://jobs.example.test/1"}])

    # Routine lifecycle writes use the explicit initialization's schema and perform no DDL.
    statements: list[str] = []
    orig_connect = sqlite_store.sqlite3.connect

    def tracing_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = orig_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    sqlite_store.sqlite3.connect = tracing_connect  # type: ignore[method-assign]
    try:
        sqlite_store.update_run_status("run-baseline-char", RunStatus.RUNNING)
    finally:
        sqlite_store.sqlite3.connect = orig_connect  # type: ignore[method-assign]
    assert not any(
        stmt.lstrip().upper().startswith(("CREATE ", "ALTER ", "DROP "))
        for stmt in statements
    )

    # _require_control_plane_schema rejects incompatible PRAGMA user_version
    with sqlite_store._sqlite_connection(db_path) as conn:
        conn.execute("PRAGMA user_version = 999")
        with pytest.raises(sqlite_store.DatabaseSchemaIncompatibleError):
            sqlite_store._require_control_plane_schema(conn)
        conn.execute(f"PRAGMA user_version = {sqlite_store.CONTROL_PLANE_SCHEMA_VERSION}")

    # Existing event detail remains available; malformed files keep diagnostics.
    evt = sqlite_store.build_process_event(
        process_type="pipeline",
        process_id="run-baseline-char",
        operation="ranking",
        state="recorded",
        level="info",
        message="Persisted event",
        event_id="evt-1",
    )
    sqlite_store.append_process_event(evt, delivery_sinks=("sse",))
    journal_dir = sqlite_store._process_event_journal_dir("pipeline", "run-baseline-char")
    journal_dir.mkdir(parents=True, exist_ok=True)
    malformed = journal_dir / "bad.json"
    malformed.write_text("{not-json", encoding="utf-8")

    page = sqlite_store.get_process_events("pipeline", "run-baseline-char", limit=10)
    assert len(page["events"]) == 1
    assert len(page["deliveries"]) == 1
    assert any(c.reason == "journal_malformed" for c in page["integrity_conflicts"])

    malformed.unlink()
    # Recovery may remove a journal entry after enumeration without failing the page read.
    vanished = journal_dir / "vanished.json"
    vanished.write_text("{}", encoding="utf-8")
    orig_read_text = Path.read_text

    def delete_on_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == vanished:
            self.unlink(missing_ok=True)
            raise FileNotFoundError(self)
        return orig_read_text(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "read_text", delete_on_read)
        recovered_page = sqlite_store.get_process_events("pipeline", "run-baseline-char", limit=10)
    assert [event.event_id for event in recovered_page["events"]] == ["evt-1"]


def test_llm_transport_ownership_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = self.rfile.read(length).decode("utf-8", errors="ignore")
            if "ai_score" in req or "score_reasoning" in req:
                text = json.dumps({
                    "ai_score": 0.8,
                    "legacy_model_fit_label": "strong",
                    "score_reasoning": "ok",
                    "matched_strengths": [],
                    "key_risks": [],
                })
            elif "required_skills" in req or "location_type" in req:
                text = json.dumps({
                    "location": "Berlin",
                    "location_type": "hybrid",
                    "language_requirements": [],
                    "seniority": "mid",
                    "job_family": "engineering",
                    "domain": "tech",
                    "required_skills": ["Python"],
                    "nice_to_have_skills": [],
                    "responsibilities": [],
                })
            else:
                text = "# Tailored CV\n\n- Python\n"
            body = json.dumps({"id": "r1", "output": [{"content": [{"text": text}]}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return

    class _Server(ThreadingHTTPServer):
        def handle_error(self, request: Any, client_address: Any) -> None:
            return

    server = _Server(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}/v1"
    route = LlmRouting("openai_compatible", base_url, "responses", "test-model", 5.0, 0.0, "required")
    config = {
        "pipeline": {"ai_score_top_n": 3, "concurrency": {"ranking": 1}},
        "cv_generation_model": "test-model",
        "runtime_inputs": {
            "llm_configuration_snapshot": {
                "revision": 1,
                "tasks": {
                    part: {
                        "provider": "openai_compatible",
                        "base_url": base_url,
                        "wire_api": "responses",
                        "model": "test-model",
                        "timeout_seconds": 5.0,
                        "temperature": 0.0,
                    }
                    for part in ("ranking_ai_score", "enrich_extraction", "cv_generation_structured_write")
                },
            },
            "system_settings_snapshot": {"maximum_attempts": 1, "initial_backoff_seconds": 0},
        },
    }
    monkeypatch.setenv("FITCV_LLM_API_KEY", "test-key")
    monkeypatch.setattr("fitcv.runtime_routing.resolve_llm_routing", lambda *_args, **_kwargs: route)
    llm_runtime.close_ranking_transport_pool()

    orig_client = httpx.Client
    created = {"count": 0}

    class _CountingClient(orig_client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            created["count"] += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _CountingClient)
    try:
        jobs = [
            {
                "title": f"Engineer {i}",
                "company": "Co",
                "job_url": f"https://jobs.example.test/{i}",
                "description": "Python role",
                "required_skills": ["Python"],
                "top_evidence": ["Python"],
            }
            for i in range(3)
        ]
        # Ranking reuses 1 pooled client for 3 calls
        created["count"] = 0
        scored = ai_score.run_ai_scoring(jobs, "Summary", config, top_n=3, resolved_route=route)
        assert len(scored) == 3
        assert created["count"] == 1

        # Enrichment shares the same safe, bounded transport.
        for job in jobs:
            enrich.enrich_job(job, config, resolved_route=route)
        assert created["count"] == 1

        # CV workflow calls also reuse the client across stages.
        wf_state = {
            "job_title": "Engineer",
            "job_description": "Python",
            "job_review": "Focus Python",
            "candidate_profile": {"name": "Cand"},
            "cv_markdown": "# Cand",
            "check_errors": [],
            "corrections": [],
            "revision_count": 0,
            "selected_evidence": ["Python"],
            "evidence_selection_summary": {},
            "requirement_context": {},
            "job_source_url": "https://jobs.example.test/0",
            "job_source_label": "Src",
        }
        for _ in range(3):
            cv_workflow_runtime._invoke_agent(
                "cv_workflow.compose.v1",
                wf_state,
                config,
                structured=False,
                prompt_resources={"cv_checklist": "chk", "cv_template": "ref"},
                transport_pool=llm_runtime.get_llm_transport_pool(),
            )
        assert created["count"] == 1
    finally:
        llm_runtime.close_ranking_transport_pool()
        server.shutdown()
        server.server_close()
