from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCHMARK_PATH = REPO_ROOT / "scripts" / "benchmarks" / "benchmark_control_plane_overhead.py"


def _load_benchmark_module() -> Any:
    spec = importlib.util.spec_from_file_location("benchmark_control_plane_overhead", BENCHMARK_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _configure_temp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from fitcv_cp import sqlite_store

    db_path = tmp_path / "bench-test.sqlite3"
    event_dir = tmp_path / "event_history"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    monkeypatch.setenv("FITCV_CP_LOCAL_EVENT_HISTORY_DIR", str(event_dir))
    sqlite_store.initialize_control_plane_database(db_path, tmp_path / "missing-profile.yaml")
    return sqlite_store


def test_true_sparse_snapshot_densities_preserves_projection_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = _load_benchmark_module()
    sqlite_store = _configure_temp_db(tmp_path, monkeypatch)

    result = bench._benchmark_true_sparse_snapshot_densities(
        sqlite_store,
        run_sizes=[20],
        warmups=0,
        iterations=2,
    )

    for density in ("pct_1", "pct_10", "pct_50", "pct_100"):
        equiv = result[f"size_20_{density}_equivalence"]
        assert equiv["full_export_delta_true_matches"] is True
        assert equiv["sparse_export_delta_true_matches"] is True
        sparse_entry = result[f"size_20_{density}_sparse_export_delta_true"]
        full_entry = result[f"size_20_{density}_full_export_delta_false"]
        assert sparse_entry["workload"]["materialized_export_rows"] == sparse_entry["workload"]["changed_rows_per_write"]
        assert full_entry["workload"]["materialized_export_rows"] == 20
        assert "p50" in sparse_entry["latency_ms"]
        assert "p95" in sparse_entry["latency_ms"]
        assert "max" in sparse_entry["latency_ms"]
        assert "p50" in sparse_entry["write_lock_ms"]
        assert sparse_entry["sql_select_statements"] >= 1
        assert sparse_entry["sql_dml_statements"] >= 1


def test_resumed_ranking_snapshot_coverage_reports_0_25_50_100(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv_cp.models import PipelineRun, RunStatus
    import datetime

    bench = _load_benchmark_module()
    sqlite_store = _configure_temp_db(tmp_path, monkeypatch)
    run_id = "cov-source-run"
    sqlite_store.insert_run(
        PipelineRun(
            run_id=run_id,
            run_name="Coverage Source",
            status=RunStatus.SUCCEEDED,
            triggered_by="test",
            trigger_source="test",
            jobs_path="jobs.json",
            config_path="config.yaml",
            created_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
        )
    )

    result = bench._benchmark_resumed_ranking_coverage(
        sqlite_store,
        source_run_id=run_id,
        unique_count=20,
        warmups=0,
        iterations=2,
    )

    for pct, expected_snapshot in ((0, 0), (25, 5), (50, 10), (100, 20)):
        entry = result[f"coverage_{pct}pct"]
        assert entry["coverage_pct"] == pct
        assert entry["snapshot_fingerprints"] == expected_snapshot
        assert entry["lookup_completeness"] == {
            "requested": 20,
            "hit": 20,
            "miss": 0,
            "unresolved": 0,
            "complete": True,
        }
        assert entry["indexed_lookup_fingerprints_requested"] + entry["verified_checkpoint_hits_excluded_from_db"] == 20


def test_ranking_identity_cardinality_and_completeness_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv_cp.models import PipelineRun, RunStatus
    import datetime

    bench = _load_benchmark_module()
    sqlite_store = _configure_temp_db(tmp_path, monkeypatch)
    now = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    for run_id, status in (("card-succeeded", RunStatus.SUCCEEDED), ("card-running", RunStatus.RUNNING)):
        sqlite_store.insert_run(
            PipelineRun(
                run_id=run_id,
                run_name=run_id,
                status=status,
                triggered_by="test",
                trigger_source="test",
                jobs_path="jobs.json",
                config_path="config.yaml",
                created_at=now,
            )
        )

    result = bench._benchmark_ranking_identity_cardinality(
        sqlite_store,
        succeeded_run_id="card-succeeded",
        running_run_id="card-running",
        warmups=0,
        iterations=2,
    )

    for v in (1, 10, 25):
        entry = result["variants"][f"variants_{v}"]
        assert entry["variants_per_fingerprint"] == v
        assert entry["total_rows_for_stage"] == 100 * v
        assert entry["matched_entries"] == 100
        assert entry["lookup_completeness"]["complete"] is True
        assert entry["query_plan"]

    for count in (999, 1000, 1001, 2000):
        for scenario in ("all_hit", "mixed"):
            entry = result["completeness_bounds"][f"n_{count}_{scenario}"]
            assert entry["matched_entries"] + entry["missing_or_truncated_hits"] == entry["expected_hits"]
            expected_status = "complete" if entry["missing_or_truncated_hits"] == 0 else "truncated_at_limit"
            assert entry["lookup_completeness"]["status"] == expected_status

    assert result["incomplete_run_shadowing"]["older_eligible_preserved"] is True


def test_cv_history_variants_and_scan_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = _load_benchmark_module()
    sqlite_store = _configure_temp_db(tmp_path, monkeypatch)
    prev_path = os.environ.get("FITCV_CP_SQLITE_PATH")

    result = bench._benchmark_cv_history_variants(
        sqlite_store,
        pdf_blob_bytes=512,
        warmups=0,
        iterations=2,
    )

    assert os.environ.get("FITCV_CP_SQLITE_PATH") == prev_path
    assert result["database_stats"]["page_count"] > 0
    assert result["ineligible_variants"]["ineligible_0"]["rows_scanned"] == 1
    assert 1 <= result["ineligible_variants"]["ineligible_25"]["rows_scanned"] <= 26
    assert result["ineligible_variants"]["ineligible_25"]["rows_scanned"] <= result["ineligible_variants"]["ineligible_150"]["rows_scanned"] <= 151
    for key in ("ineligible_0", "ineligible_25", "ineligible_150"):
        assert result["ineligible_variants"][key]["matched_entries"] == 1
        assert result["ineligible_variants"][key]["query_plan"]

    cap = result["scan_cap_exhaustion"]
    assert cap["lookup_status"] == "incomplete"
    assert cap["scan_cap_reached"] is True
    assert cap["source_exhausted"] is False
    assert cap["matched_entries"] == 0

    assert result["legacy_unprojected_rows"]["require_identity_match_true"]["matched_entries"] == 0
    assert result["legacy_unprojected_rows"]["require_identity_match_false"]["matched_entries"] == 1

    seq_vs_batch = result["sequential_vs_batched_20_candidates"]
    assert seq_vs_batch["sequential_single_calls"]["matched_entries"] == 20
    assert seq_vs_batch["batched_single_call"]["matched_entries"] == 20
    assert seq_vs_batch["sequential_single_calls"]["connections_opened"] == 20
    assert seq_vs_batch["batched_single_call"]["connections_opened"] == 1


def test_reconciliation_event_growth_and_legacy_page_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = _load_benchmark_module()
    sqlite_store = _configure_temp_db(tmp_path, monkeypatch)
    prev_path = os.environ.get("FITCV_CP_SQLITE_PATH")

    result = bench._benchmark_reconciliation_event_growth(
        sqlite_store,
        warmups=0,
        iterations=2,
    )

    assert os.environ.get("FITCV_CP_SQLITE_PATH") == prev_path
    for count in (50, 500, 1500):
        entry = result[f"events_{count}"]
        assert entry["event_count"] == count
        assert entry["reconcile_counters"]["scanned_runs"] == 1
        assert entry["reconcile_counters"]["quiet_active_attempts"] == 1
        assert entry["database_stats"]["page_count"] > 0

    beyond = result["legacy_event_beyond_page_limit"]
    assert beyond["event_count_after_intent"] == 600
    assert isinstance(beyond["legacy_failure_intent_observed"], bool)


def test_schema_statements_reports_ddl_and_lock_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = _load_benchmark_module()
    sqlite_store = _configure_temp_db(tmp_path, monkeypatch)

    result = bench._benchmark_schema_statements(
        sqlite_store,
        warmups=0,
        iterations=2,
    )

    expected_ops = {
        "store_reusable_stage_entries",
        "lookup_reusable_stage_results",
        "lookup_reusable_cv_versions_with_status",
        "commit_run_lifecycle_transition_status",
        "commit_run_lifecycle_transition_sparse_snapshot",
        "update_run_status",
        "reconcile_abandoned_attempts",
    }
    assert set(result.keys()) == expected_ops
    for op_name, metrics in result.items():
        assert metrics["measured"] is True, op_name
        assert "sql_ddl_statements" in metrics
        assert "sql_pragma_statements" in metrics
        assert "sql_select_statements" in metrics
        assert "sql_dml_statements" in metrics
        assert "begin_immediate_locks" in metrics
        assert "write_lock_ms" in metrics


def test_cli_preserves_existing_schema_and_adds_extended_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = _load_benchmark_module()
    out_path = tmp_path / "cli_report.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(BENCHMARK_PATH),
            "--sizes",
            "50,500",
            "--warmups",
            "0",
            "--iterations",
            "1",
            "--console-events",
            "25",
            "--console-deliveries",
            "10",
            "--console-conflicts",
            "2",
            "--console-journals",
            "2",
            "--skip-llm-transport",
            "--output",
            str(out_path),
        ],
    )
    bench.main()

    report = json.loads(out_path.read_text(encoding="utf-8"))
    assert report["schema_version"] == "control_plane_overhead_baseline_v2"
    for existing_read_key in (
        "query_run_jobs",
        "get_process_events_limit_50",
        "get_run_detail_largest",
        "list_runs_50",
        "ranking_reuse_lookup_batched",
        "ranking_reuse_preparation",
    ):
        assert existing_read_key in report["storage_reads"]
    for new_read_key in (
        "resumed_ranking_snapshot_coverage",
        "ranking_identity_cardinality",
        "cv_history_variants",
        "reconciliation_event_growth",
    ):
        assert new_read_key in report["storage_reads"]

    for existing_write_key in (
        "update_run_status_size_500",
        "persist_pipeline_snapshot_size_500",
        "controlled_500_job_snapshot_paths",
        "snapshot_change_density",
    ):
        assert existing_write_key in report["storage_writes"]
    for new_write_key in ("sparse_snapshot_densities", "schema_statements"):
        assert new_write_key in report["storage_writes"]


def test_ranking_preparation_benchmark_measures_real_fingerprints_and_cache_hits(tmp_path, monkeypatch):
    bench = _load_benchmark_module()
    sqlite_store = _configure_temp_db(tmp_path, monkeypatch)
    result = bench._benchmark_ranking_reuse_preparation(sqlite_store, unique_count=4, warmups=0, iterations=1)

    assert set(result) == {"fresh", "resumed", "ranking_only"}
    for metrics in result.values():
        assert metrics["collected_fingerprints"] == metrics["matched_entries"] == 4
        assert metrics["ranking_fingerprint_evidence_ms"]["p50"] > 0
    assert result["resumed"]["snapshot_fingerprints"] == 2
