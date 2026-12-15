from __future__ import annotations

import copy
import datetime
import hashlib
import shutil
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from fitcv.candidate import attach_managed_candidate_profile_provenance
from fitcv.config import load_config
from fitcv.cv_generator import build_markdown_render_proof_identity
from fitcv.pipeline import run_pipeline
from fitcv_cp import sqlite_store
from fitcv_cp.models import PipelineRun, RunStatus


def _setup_control_plane_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "pipeline_reuse.sqlite3"
    profile_path = tmp_path / "candidate.yaml"
    profile_path.write_text("name: Test Candidate\n", encoding="utf-8")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    monkeypatch.setenv("FITCV_CANDIDATE_PROFILE_PATH", str(profile_path))
    sqlite_store.initialize_control_plane_database(db_path, profile_path)
    return db_path


def _insert_run_and_job(
    db_path: Path,
    run_id: str,
    run_job_id: str,
    *,
    status: RunStatus = RunStatus.SUCCEEDED,
    job_url: str = "https://example.com/job/1",
) -> None:
    now = datetime.datetime(2026, 4, 1, 12, 0, tzinfo=datetime.timezone.utc)
    sqlite_store.insert_run(
        PipelineRun(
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
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """INSERT INTO run_jobs (
                run_job_id, run_id, source_index, source_fingerprint,
                source_snapshot_json, source_url, title, current_stage_id
            ) VALUES (?, ?, 0, ?, '{}', ?, 'Data Engineer', 'ranking')""",
            (run_job_id, run_id, f"src-{run_job_id}", job_url),
        )
        conn.commit()


def _base_config() -> dict[str, Any]:
    config = load_config()
    config.update(
        {
            "paths": {"candidate_profile": "data/candidate_profile.yaml"},
            "pipeline": {
                "vector_search_top_n": 2,
                "ai_score_top_n": 2,
                "final_top_n": 2,
                "evidence_top_k": 3,
                "shortlist_strategy": "legacy_retrieval_v1",
            },
            "reuse": {
                "enrich": {"enabled": False},
                "ranking": {"enabled": True, "source_scope": "succeeded_or_checkpointed", "match_mode": "exact"},
                "cv_generation": {"enabled": True, "source_scope": "succeeded_or_checkpointed", "match_mode": "exact"},
            },
            "cv": {
                "generation": {"model": "cx/gpt-5.4-mini", "prompt_version": "v1"},
                "preset": "europass",
                "composition": {
                    "summary": {"enabled": True},
                    "experience": {"enabled": True, "required": True},
                    "skills": {"enabled": True, "required": True},
                },
                "content_rules": {"evidence_grounded_only": True},
                "validation": {"max_pages": 2},
                "workflow": {"max_rounds": 2, "regenerate": False},
                "agentic_late_stage": {"enabled": False},
            },
        }
    )
    return config


def _base_profile(*, candidate_id: str = "cand-1", revision: str = "1", extra_skill: str | None = None) -> dict[str, Any]:
    skills = [{"name": "SQL"}, {"name": "Python"}]
    if extra_skill:
        skills.append({"name": extra_skill})
    return attach_managed_candidate_profile_provenance(
        {
            "name": "Test Candidate",
            "headline": "Data Engineer",
            "skills": skills,
            "years_experience": 5,
            "preferences": {"target_role": "Data Engineer", "domains": []},
            "experiences": [
                {
                    "role": "Data Engineer",
                    "company": "ACME",
                    "start": "2020-01",
                    "end": "2024-01",
                    "bullets": ["Built SQL data pipelines in Python."],
                }
            ],
            "projects": [],
        },
        candidate_profile_id=candidate_id,
        revision=revision,
        checksum=f"checksum-{candidate_id}-{revision}-{extra_skill or 'base'}",
    )


def _base_job(*, url: str = "https://example.com/job/1", description: str = "Build SQL and Python pipelines.") -> dict[str, Any]:
    fp = hashlib.sha256(description.encode("utf-8")).hexdigest()
    return {
        "job_url": url,
        "raw_job_fingerprint": fp,
        "canonical_job_identity": fp,
        "job_title": "Data Engineer",
        "title": "Data Engineer",
        "description": description,
        "description_cleaned": description,
        "required_skills": ["SQL", "Python"],
        "years_required": 3,
        "vector_rank": 1,
        "seniority": "senior",
        "location_type": "remote",
        "preferences": {},
    }


def _vector_envelope(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "production_rows": [{**job, "vector_similarity": 0.91, "vector_rank": 1}],
        "audit_rows": [],
        "diagnostics": {
            "eligible_jobs_total": 1,
            "scored_jobs_total": 1,
            "production_shortlist_total": 1,
            "embedding_coverage_rate": 1.0,
        },
        "candidate_query": {
            "components": {},
            "text": "Test Candidate Data Engineer SQL Python",
            "candidate_query_reuse_status": "fresh_compute",
            "candidate_query_signature": "sig-1",
            "candidate_query_contract_fingerprint": "contract-1",
        },
    }


def _run_ranking_only(
    *,
    run_id: str,
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    stop_after_stage: str | None = "ranking",
    defer_reuse_publication: bool = False,
    disable_ranking_reuse: bool = False,
    mock_ai_scoring: MagicMock,
) -> dict[str, Any]:
    with (
        patch("fitcv.pipeline.load_config", return_value=config),
        patch("fitcv.pipeline.parse_jobs_file", return_value=[job]),
        patch("fitcv.pipeline.normalize_batch", return_value=[job]),
        patch("fitcv.pipeline.normalize_batch_with_exclusions", return_value=([job], [])),
        patch("fitcv.pipeline.load_raw_jobs"),
        patch("fitcv.pipeline.apply_pre_enrichment_global_filters", return_value={"passed": [job["job_url"]], "rejected": []}),
        patch("fitcv.pipeline.lookup_reusable_structured_jobs", return_value={}),
        patch("fitcv.pipeline.enrich_batch", return_value=[job]),
        patch("fitcv.pipeline.load_structured_jobs"),
        patch("fitcv.pipeline.load_run_structured_jobs"),
        patch("fitcv.pipeline.load_profile_yaml", return_value=profile),
        patch("fitcv.pipeline.load_candidate_profile"),
        patch("fitcv.pipeline.apply_rule_filters", return_value={"passed": [job["job_url"]], "rejected": []}),
        patch("fitcv.pipeline.store_filter_results"),
        patch("fitcv.pipeline.embed_and_store_jobs"),
        patch("fitcv.pipeline.run_vector_search", return_value=_vector_envelope(job)),
        patch("fitcv.pipeline.run_ai_scoring", mock_ai_scoring),
        patch("fitcv.pipeline.store_final_ranking"),
    ):
        if disable_ranking_reuse:
            config["reuse"]["ranking"]["enabled"] = False
        return run_pipeline(
            "data/sample_jobs.json",
            config_path=".env.yaml",
            config=config,
            run_id=run_id,
            stop_after_stage=stop_after_stage,
            defer_reuse_publication=defer_reuse_publication,
        )


def _publish_succeeded_ranking_scores_for_test(
    *, run_id: str, scores: list[dict[str, Any]], profile: dict[str, Any], config: dict[str, Any]
) -> None:
    """Seed eligible indexed reuse rows for tests that focus on lookup behavior."""
    from fitcv.pipeline import _prepare_stage_reuse_context, store_reusable_stage_results

    context = _prepare_stage_reuse_context(config, stage="ranking", profile=profile)
    store_reusable_stage_results([
        {
            "stage_id": context.reuse_stage_id,
            "input_fingerprint": row["ai_score_input_fingerprint"],
            "candidate_identity": context.candidate_identity,
            "config_fingerprint": context.config_fingerprint,
            "policy_fingerprint": context.policy_fingerprint,
            "scope": "succeeded",
            "source_run_id": run_id,
            "result_status": "valid",
            "payload": row,
        }
        for row in scores
    ])


def test_run_pipeline_defers_checkpoint_reuse_publication_to_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    _insert_run_and_job(
        db_path,
        "run-deferred-reuse",
        "rj-deferred-reuse",
        status=RunStatus.AWAITING_CONTINUE,
    )
    sqlite_store.update_run_checkpoint(
        "run-deferred-reuse",
        checkpoint_status="awaiting_continue",
    )
    job = _base_job()
    profile = _base_profile()
    config = _base_config()
    scorer = MagicMock(
        return_value=[
            {
                "job_url": job["job_url"],
                "ai_score": 0.88,
                "fit_label": "strong",
                "score_reasoning": "Grounded SQL + Python match.",
                "matched_strengths": ["SQL", "Python"],
                "key_risks": [],
            }
        ]
    )

    with patch("fitcv.pipeline.store_reusable_stage_results") as store_reuse:
        result = _run_ranking_only(
            run_id="run-deferred-reuse",
            job=copy.deepcopy(job),
            profile=copy.deepcopy(profile),
            config=copy.deepcopy(config),
            mock_ai_scoring=scorer,
            defer_reuse_publication=True,
        )

    entries = result["_deferred_reusable_stage_entries"]
    assert len(entries) == 1
    assert entries[0]["scope"] == "checkpointed"
    store_reuse.assert_not_called()


def test_run_pipeline_ranking_reuses_indexed_entries_without_export_scans_and_misses_on_identity_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    _insert_run_and_job(db_path, "run-rank-1", "rj-rank-1", status=RunStatus.AWAITING_CONTINUE)
    _insert_run_and_job(db_path, "run-rank-2", "rj-rank-2", status=RunStatus.SUCCEEDED)

    job = _base_job()
    profile = _base_profile()
    config = _base_config()

    fresh_scorer = MagicMock(
        return_value=[
            {
                "job_url": job["job_url"],
                "ai_score": 0.88,
                "fit_label": "strong",
                "score_reasoning": "Grounded SQL + Python match.",
                "matched_strengths": ["SQL", "Python"],
                "key_risks": [],
            }
        ]
    )
    first = _run_ranking_only(
        run_id="run-rank-1",
        job=copy.deepcopy(job),
        profile=copy.deepcopy(profile),
        config=copy.deepcopy(config),
        mock_ai_scoring=fresh_scorer,
    )
    assert fresh_scorer.call_count == 1
    assert first["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
        "reused_ai_scores": 0,
        "fresh_ai_scores": 1,
        "total_ai_scores": 1,
    }

    # Ranking checkpoints are not terminally eligible cache publications.
    hit_scorer = MagicMock(return_value=[{"job_url": job["job_url"], "ai_score": 0.77}])
    second = _run_ranking_only(
        run_id="run-rank-2",
        job=copy.deepcopy(job),
        profile=copy.deepcopy(profile),
        config=copy.deepcopy(config),
        mock_ai_scoring=hit_scorer,
    )
    assert hit_scorer.call_count == 1
    assert second["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
        "reused_ai_scores": 0,
        "fresh_ai_scores": 1,
        "total_ai_scores": 1,
    }

    # Missing/mismatched dimensions must all be cache misses:
    # 1. Input changed (different required_skills / title consumed by ranking input)
    changed_input_scorer = MagicMock(return_value=[{"job_url": job["job_url"], "ai_score": 0.65}])
    changed_input_job = {
        **_base_job(description="Lead Rust systems architecture."),
        "job_title": "Systems Engineer",
        "title": "Systems Engineer",
        "required_skills": ["Rust"],
    }
    _run_ranking_only(
        run_id="run-rank-miss-input",
        job=changed_input_job,
        profile=copy.deepcopy(profile),
        config=copy.deepcopy(config),
        mock_ai_scoring=changed_input_scorer,
    )
    assert changed_input_scorer.call_count == 1

    # 2. Candidate/profile identity changed
    changed_candidate_scorer = MagicMock(return_value=[{"job_url": job["job_url"], "ai_score": 0.70}])
    _run_ranking_only(
        run_id="run-rank-miss-cand",
        job=copy.deepcopy(job),
        profile=_base_profile(candidate_id="cand-2", revision="1"),
        config=copy.deepcopy(config),
        mock_ai_scoring=changed_candidate_scorer,
    )
    assert changed_candidate_scorer.call_count == 1

    # 3. Configuration changed (ai_score model / top_n)
    changed_cfg = copy.deepcopy(config)
    changed_cfg.setdefault("ai_score", {})["model"] = "different-ranking-model"
    changed_cfg["pipeline"]["ai_score_top_n"] = 5
    changed_cfg_scorer = MagicMock(return_value=[{"job_url": job["job_url"], "ai_score": 0.71}])
    _run_ranking_only(
        run_id="run-rank-miss-cfg",
        job=copy.deepcopy(job),
        profile=copy.deepcopy(profile),
        config=changed_cfg,
        mock_ai_scoring=changed_cfg_scorer,
    )
    assert changed_cfg_scorer.call_count == 1

    # 4. Policy changed (reuse match_mode)
    changed_policy = copy.deepcopy(config)
    changed_policy["reuse"]["ranking"]["match_mode"] = "exact_or_core"
    changed_policy_scorer = MagicMock(return_value=[{"job_url": job["job_url"], "ai_score": 0.72}])
    _run_ranking_only(
        run_id="run-rank-miss-policy",
        job=copy.deepcopy(job),
        profile=copy.deepcopy(profile),
        config=changed_policy,
        mock_ai_scoring=changed_policy_scorer,
    )
    assert changed_policy_scorer.call_count == 1

    # 5. Scope changed (run-rank-1 is checkpointed/awaiting_continue; succeeded_only must miss)
    # Mark run-rank-2 as failed so only run-rank-1 (checkpointed) remains in DB.
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE pipeline_runs SET backend_status='failed' WHERE run_id='run-rank-2'")
        conn.commit()
    strict_scope_cfg = copy.deepcopy(config)
    strict_scope_cfg["reuse"]["ranking"]["source_scope"] = "succeeded_only"
    changed_scope_scorer = MagicMock(return_value=[{"job_url": job["job_url"], "ai_score": 0.73}])
    _run_ranking_only(
        run_id="run-rank-miss-scope",
        job=copy.deepcopy(job),
        profile=copy.deepcopy(profile),
        config=strict_scope_cfg,
        mock_ai_scoring=changed_scope_scorer,
    )
    assert changed_scope_scorer.call_count == 1


def _run_cv_generation_stage(
    *,
    run_id: str,
    run_job_id: str,
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    stop_after_stage: str | None = None,
    mock_workflow: MagicMock,
    defer_reuse_publication: bool = False,
    reporter: object | None = None,
) -> dict[str, Any]:
    cv_config = copy.deepcopy(config)
    if not defer_reuse_publication:
        cv_config["reuse"]["ranking"]["enabled"] = False
    ai_scorer = MagicMock(
        return_value=[
            {
                "job_url": job["job_url"],
                "ai_score": 0.9,
                "fit_label": "strong",
                "score_reasoning": "Grounded SQL and Python match.",
                "matched_strengths": ["SQL", "Python"],
                "key_risks": [],
            }
        ]
    )
    with (
        patch("fitcv.pipeline.load_config", return_value=cv_config),
        patch("fitcv.pipeline.parse_jobs_file", return_value=[job]),
        patch("fitcv.pipeline.normalize_batch", return_value=[job]),
        patch("fitcv.pipeline.normalize_batch_with_exclusions", return_value=([job], [])),
        patch("fitcv.pipeline.load_raw_jobs"),
        patch("fitcv.pipeline.apply_pre_enrichment_global_filters", return_value={"passed": [job["job_url"]], "rejected": []}),
        patch("fitcv.pipeline.lookup_reusable_structured_jobs", return_value={}),
        patch("fitcv.pipeline.enrich_batch", return_value=[job]),
        patch("fitcv.pipeline.load_structured_jobs"),
        patch("fitcv.pipeline.load_run_structured_jobs"),
        patch("fitcv.pipeline.load_profile_yaml", return_value=profile),
        patch("fitcv.pipeline.load_candidate_profile"),
        patch("fitcv.pipeline.apply_rule_filters", return_value={"passed": [job["job_url"]], "rejected": []}),
        patch("fitcv.pipeline.store_filter_results"),
        patch("fitcv.pipeline.embed_and_store_jobs"),
        patch("fitcv.pipeline.run_vector_search", return_value=_vector_envelope(job)),
        patch("fitcv.pipeline.run_ai_scoring", ai_scorer),
        patch("fitcv.pipeline.store_final_ranking"),
        patch("fitcv.pipeline.run_cv_workflow", mock_workflow),
    ):
        return run_pipeline(
            "data/sample_jobs.json",
            config_path=".env.yaml",
            config=cv_config,
            run_id=run_id,
            run_job_ids=[run_job_id],
            reporter=reporter,
            stop_after_stage=stop_after_stage,
            defer_reuse_publication=defer_reuse_publication,
        )


def test_run_pipeline_defers_fresh_ranking_entries_until_summary_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    job = _base_job()
    profile = _base_profile()
    config = _base_config()
    _insert_run_and_job(db_path, "run-deferred-ranking", "rj-deferred-ranking", status=RunStatus.SUCCEEDED)
    markdown = "# Test Candidate\n## Experience\nBuilt SQL and Python pipelines.\n## Skills\nSQL, Python\n"
    pdf_bytes = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"

    def fake_workflow(*, artifact_dir: Path, **_kwargs: Any) -> dict[str, Any]:
        pdf_path = Path(artifact_dir) / "cv.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(pdf_bytes)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "revision_count": 1,
            "revision_budget": 2,
            "termination_reason": "validator_pass",
            "cv_markdown": markdown,
            "check_errors": [],
            "pdf_status": "accepted",
            "input_fingerprint": "workflow-internal-fp",
            "render_acceptance": {
                "render_status": "pass",
                "renderer_status": "rendered",
                "page_count": 1,
                "page_fit_status": "pass",
                "artifact_pdf_path": str(pdf_path),
                "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
                "content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
                "template_sha256": "c" * 64,
                "render_config_fingerprint": "d" * 64,
                **build_markdown_render_proof_identity(markdown, config),
                "native_page_geometry": "A4",
                "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
            },
        }

    result = _run_cv_generation_stage(
        run_id="run-deferred-ranking",
        run_job_id="rj-deferred-ranking",
        job=copy.deepcopy(job),
        profile=copy.deepcopy(profile),
        config=copy.deepcopy(config),
        mock_workflow=MagicMock(side_effect=fake_workflow),
        defer_reuse_publication=True,
    )

    assert result["cvs_generated"] == 1
    assert len(result["_deferred_reusable_stage_entries"]) == 1
    assert result["ranking_reuse_publication_status"] == "deferred"


def test_run_pipeline_ranking_only_exposes_deferred_reuse_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    _insert_run_and_job(db_path, "run-ranking-only-deferred", "rj-ranking-only-deferred", status=RunStatus.RUNNING)

    result = _run_ranking_only(
        run_id="run-ranking-only-deferred",
        job=_base_job(),
        profile=_base_profile(),
        config=_base_config(),
        mock_ai_scoring=MagicMock(return_value=[{"job_url": "https://example.com/job/1", "ai_score": 0.9}]),
    )

    assert result["ranking_reuse_publication_status"] == "deferred"
    assert len(result["_deferred_reusable_stage_entries"]) == 1


def test_cv_persistence_survives_reporting_and_diagnostic_callback_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    job = _base_job()
    profile = _base_profile()
    config = _base_config()
    run_job_id = "rj-cv-callback-failure"
    run_id = "run-cv-callback-failure"
    _insert_run_and_job(db_path, run_id, run_job_id, status=RunStatus.SUCCEEDED)
    markdown = "# Test Candidate\n## Experience\nBuilt SQL and Python pipelines.\n## Skills\nSQL, Python\n"
    pdf_bytes = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"

    def fake_workflow(*, artifact_dir: Path, **_kwargs: Any) -> dict[str, Any]:
        pdf_path = Path(artifact_dir) / "cv.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(pdf_bytes)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "revision_count": 1,
            "revision_budget": 2,
            "termination_reason": "validator_pass",
            "cv_markdown": markdown,
            "check_errors": [],
            "pdf_status": "accepted",
            "input_fingerprint": "workflow-internal-fp",
            "render_acceptance": {
                "render_status": "pass",
                "renderer_status": "rendered",
                "page_count": 1,
                "page_fit_status": "pass",
                "artifact_pdf_path": str(pdf_path),
                "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
                "content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
                "template_sha256": "c" * 64,
                "render_config_fingerprint": "d" * 64,
                **build_markdown_render_proof_identity(markdown, config),
                "native_page_geometry": "A4",
                "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
            },
        }

    reporter = MagicMock()

    def fail_cv_result_report(channel: str, *_args: Any, **_kwargs: Any) -> None:
        if channel == "layer4_cv_generation_result":
            raise RuntimeError("reporting unavailable")

    reporter.emit.side_effect = fail_cv_result_report
    with patch(
        "fitcv.pipeline._emit_cv_generation_item_observation",
        side_effect=RuntimeError("diagnostics unavailable"),
    ):
        result = _run_cv_generation_stage(
            run_id=run_id,
            run_job_id=run_job_id,
            job=copy.deepcopy(job),
            profile=copy.deepcopy(profile),
            config=copy.deepcopy(config),
            mock_workflow=MagicMock(side_effect=fake_workflow),
            reporter=reporter,
        )

    persisted_versions = sqlite_store.list_cv_versions(run_job_id)
    assert result["cvs_generated"] == 1
    assert len(persisted_versions) == 1
    assert persisted_versions[0]["cv_markdown"] == markdown


def test_run_pipeline_cv_generation_consumes_indexed_cv_version_and_misses_on_identity_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    job = _base_job()
    profile = _base_profile()
    config = _base_config()
    run_ids = (
        "run-cv-1",
        "run-cv-2",
        "run-cv-miss-input",
        "run-cv-miss-cand",
        "run-cv-miss-cfg",
        "run-cv-miss-pol",
        "run-cv-miss-scope",
    )
    for rid, rjid in (
        ("run-cv-1", "rj-cv-1"),
        ("run-cv-2", "rj-cv-2"),
        ("run-cv-miss-input", "rj-cv-miss-input"),
        ("run-cv-miss-cand", "rj-cv-miss-cand"),
        ("run-cv-miss-cfg", "rj-cv-miss-cfg"),
        ("run-cv-miss-pol", "rj-cv-miss-pol"),
        ("run-cv-miss-scope", "rj-cv-miss-scope"),
    ):
        _insert_run_and_job(db_path, rid, rjid, status=RunStatus.SUCCEEDED)
    markdown = "# Test Candidate\n## Experience\nBuilt SQL and Python pipelines.\n## Skills\nSQL, Python\n"
    pdf_bytes = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"

    def _fake_workflow(*, artifact_dir: Path, **_kwargs: Any) -> dict[str, Any]:
        pdf_path = Path(artifact_dir) / "cv.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(pdf_bytes)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "revision_count": 1,
            "revision_budget": 2,
            "termination_reason": "validator_pass",
            "cv_markdown": markdown,
            "check_errors": [],
            "pdf_status": "accepted",
            "input_fingerprint": "workflow-internal-fp",
            "render_acceptance": {
                "render_status": "pass",
                "renderer_status": "rendered",
                "page_count": 1,
                "page_fit_status": "pass",
                "artifact_pdf_path": str(pdf_path),
                "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
                "content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
                "template_sha256": "c" * 64,
                "render_config_fingerprint": "d" * 64,
                **build_markdown_render_proof_identity(markdown, config),
                "native_page_geometry": "A4",
                "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
            },
        }

    try:
        fresh_workflow = MagicMock(side_effect=_fake_workflow)
        first = _run_cv_generation_stage(
            run_id="run-cv-1",
            run_job_id="rj-cv-1",
            job=copy.deepcopy(job),
            profile=copy.deepcopy(profile),
            config=copy.deepcopy(config),
            mock_workflow=fresh_workflow,
        )
        assert fresh_workflow.call_count == 1
        assert first["cvs_generated"] == 1
        assert first["cv_generation_debug_records"][0]["cv_generation_reuse_status"] == "fresh_compute"

        # Run 2 with identical identity MUST consume the indexed cv_versions record without calling run_cv_workflow.
        no_call_workflow = MagicMock(side_effect=AssertionError("run_cv_workflow must not run on CV reuse hit"))
        second = _run_cv_generation_stage(
            run_id="run-cv-2",
            run_job_id="rj-cv-2",
            job=copy.deepcopy(job),
            profile=copy.deepcopy(profile),
            config=copy.deepcopy(config),
            mock_workflow=no_call_workflow,
        )
        assert second["cvs_generated"] == 1
        assert second["cv_generation_debug_records"][0]["cv_generation_reuse_status"] == "reused_exact_match"
        assert second["cv_generation_debug_records"][0]["llm_runtime_observations"] == []
        reused_versions = sqlite_store.list_cv_versions("rj-cv-2")
        assert len(reused_versions) == 1
        assert reused_versions[0]["generation_status"] == "generated"
        assert reused_versions[0]["submission_clearance"] == "eligible"
        assert reused_versions[0]["pdf_status"] == "generated"
        assert reused_versions[0]["cv_generation_reuse_status"] == "reused_exact_match"

        # Mismatch 1: Input changed
        miss_input_wf = MagicMock(side_effect=_fake_workflow)
        _run_cv_generation_stage(
            run_id="run-cv-miss-input",
            run_job_id="rj-cv-miss-input",
            job=_base_job(description="Different job description requiring Rust."),
            profile=copy.deepcopy(profile),
            config=copy.deepcopy(config),
            mock_workflow=miss_input_wf,
        )
        assert miss_input_wf.call_count == 1

        # Mismatch 2: Candidate/profile changed
        miss_cand_wf = MagicMock(side_effect=_fake_workflow)
        _run_cv_generation_stage(
            run_id="run-cv-miss-cand",
            run_job_id="rj-cv-miss-cand",
            job=copy.deepcopy(job),
            profile=_base_profile(candidate_id="cand-2", revision="1"),
            config=copy.deepcopy(config),
            mock_workflow=miss_cand_wf,
        )
        assert miss_cand_wf.call_count == 1

        # Mismatch 3: Configuration changed
        miss_cfg = copy.deepcopy(config)
        miss_cfg["cv"]["workflow"]["max_rounds"] = 3
        miss_cfg_wf = MagicMock(side_effect=_fake_workflow)
        _run_cv_generation_stage(
            run_id="run-cv-miss-cfg",
            run_job_id="rj-cv-miss-cfg",
            job=copy.deepcopy(job),
            profile=copy.deepcopy(profile),
            config=miss_cfg,
            mock_workflow=miss_cfg_wf,
        )
        assert miss_cfg_wf.call_count == 1

        # Mismatch 4: Policy changed
        miss_pol = copy.deepcopy(config)
        miss_pol["cv"]["validation"]["max_pages"] = 1
        miss_pol_wf = MagicMock(side_effect=_fake_workflow)
        _run_cv_generation_stage(
            run_id="run-cv-miss-pol",
            run_job_id="rj-cv-miss-pol",
            job=copy.deepcopy(job),
            profile=copy.deepcopy(profile),
            config=miss_pol,
            mock_workflow=miss_pol_wf,
        )
        assert miss_pol_wf.call_count == 1

        # Mismatch 5: Scope mismatch (if existing eligible runs are marked checkpointed, succeeded_only misses)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE pipeline_runs SET backend_status='awaiting_continue', finished_at=NULL WHERE run_id LIKE 'run-cv-%'"
            )
            conn.commit()
        miss_scope = copy.deepcopy(config)
        miss_scope["reuse"]["cv_generation"]["source_scope"] = "succeeded_only"
        miss_scope_wf = MagicMock(side_effect=_fake_workflow)
        _run_cv_generation_stage(
            run_id="run-cv-miss-scope",
            run_job_id="rj-cv-miss-scope",
            job=copy.deepcopy(job),
            profile=copy.deepcopy(profile),
            config=miss_scope,
            mock_workflow=miss_scope_wf,
        )
        assert miss_scope_wf.call_count == 1
    finally:
        for rid in run_ids:
            shutil.rmtree(Path("artifacts") / f"live_run_{rid}", ignore_errors=True)


def test_run_pipeline_ranking_reuse_batches_and_bounds_fallback_without_per_candidate_db_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import math

    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    profile = _base_profile()
    config = _base_config()
    n_jobs = 7
    batch_size = 3
    config["pipeline"]["vector_search_top_n"] = n_jobs
    config["pipeline"]["ai_score_top_n"] = n_jobs
    config["pipeline"]["final_top_n"] = n_jobs
    config["reuse"]["ranking"]["batch_size"] = batch_size

    jobs = [
        {
            **_base_job(
                url=f"https://example.com/job/batch-{idx}",
                description=f"Build SQL and Python pipeline #{idx} for analytics.",
            ),
            "job_title": f"Data Engineer #{idx}",
            "title": f"Data Engineer #{idx}",
            "required_skills": ["SQL", "Python", f"Tool{idx}"],
        }
        for idx in range(n_jobs)
    ]
    for rid in ("run-batch-seed", "run-batch-hit", "run-batch-mixed", "run-batch-all-miss"):
        _insert_run_and_job(db_path, rid, f"rj-{rid}", status=RunStatus.SUCCEEDED)

    def _run_many(
        *,
        run_id: str,
        mock_ai_scoring: MagicMock,
        reuse_snapshots: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        envelope = {
            "production_rows": [
                {**j, "vector_similarity": 0.9 - (idx * 0.01), "vector_rank": idx + 1}
                for idx, j in enumerate(jobs)
            ],
            "audit_rows": [],
            "diagnostics": {
                "eligible_jobs_total": n_jobs,
                "scored_jobs_total": n_jobs,
                "production_shortlist_total": n_jobs,
                "embedding_coverage_rate": 1.0,
            },
            "candidate_query": {
                "components": {},
                "text": "Test Candidate Data Engineer SQL Python",
                "candidate_query_reuse_status": "fresh_compute",
                "candidate_query_signature": "sig-batch",
                "candidate_query_contract_fingerprint": "contract-batch",
            },
        }
        with (
            patch("fitcv.pipeline.load_config", return_value=config),
            patch("fitcv.pipeline.parse_jobs_file", return_value=jobs),
            patch("fitcv.pipeline.normalize_batch", return_value=jobs),
            patch("fitcv.pipeline.normalize_batch_with_exclusions", return_value=(jobs, [])),
            patch("fitcv.pipeline.load_raw_jobs"),
            patch(
                "fitcv.pipeline.apply_pre_enrichment_global_filters",
                return_value={"passed": [j["job_url"] for j in jobs], "rejected": []},
            ),
            patch("fitcv.pipeline.lookup_reusable_structured_jobs", return_value={}),
            patch("fitcv.pipeline.enrich_batch", return_value=jobs),
            patch("fitcv.pipeline.load_structured_jobs"),
            patch("fitcv.pipeline.load_run_structured_jobs"),
            patch("fitcv.pipeline.load_profile_yaml", return_value=profile),
            patch("fitcv.pipeline.load_candidate_profile"),
            patch(
                "fitcv.pipeline.apply_rule_filters",
                return_value={"passed": [j["job_url"] for j in jobs], "rejected": []},
            ),
            patch("fitcv.pipeline.store_filter_results"),
            patch("fitcv.pipeline.embed_and_store_jobs"),
            patch("fitcv.pipeline.run_vector_search", return_value=envelope),
            patch("fitcv.pipeline.run_ai_scoring", mock_ai_scoring),
            patch("fitcv.pipeline.store_final_ranking"),
        ):
            return run_pipeline(
                "data/sample_jobs.json",
                config_path=".env.yaml",
                config=config,
                run_id=run_id,
                reuse_snapshots=reuse_snapshots,
                stop_after_stage="ranking",
            )

    # 1. Seed all N jobs via fresh scoring
    seed_scorer = MagicMock(
        side_effect=lambda batch, *_args, **_kwargs: [
            {
                "job_url": row["job_url"],
                "ai_score": 0.85,
                "fit_label": "strong",
                "score_reasoning": "Grounded SQL + Python match.",
                "matched_strengths": ["SQL", "Python"],
                "key_risks": [],
            }
            for row in batch
        ]
    )
    from fitcv.pipeline import _build_late_stage_reuse_snapshots

    seeded = _run_many(run_id="run-batch-seed", mock_ai_scoring=seed_scorer)
    _publish_succeeded_ranking_scores_for_test(
        run_id="run-batch-seed", scores=seeded["checkpoint_payload"]["ai_scores"], profile=profile, config=config
    )
    seeded_snapshots = _build_late_stage_reuse_snapshots(
        ai_scores=seeded["checkpoint_payload"]["ai_scores"],
    )["ranking_ai_scores"]
    assert len(seeded_snapshots) == n_jobs

    connections_opened = 0
    statements: list[str] = []
    original_connect = sqlite_store.sqlite3.connect
    original_lookup = sqlite_store.lookup_reusable_stage_results
    lookup_connections = 0
    lookup_statements: list[str] = []
    in_lookup = False

    def traced_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        nonlocal connections_opened, lookup_connections
        connections_opened += 1
        conn = original_connect(*args, **kwargs)
        if in_lookup:
            lookup_connections += 1
            conn.set_trace_callback(lambda s: (statements.append(s), lookup_statements.append(s)))
        else:
            conn.set_trace_callback(statements.append)
        return conn

    def traced_lookup(*args: Any, **kwargs: Any) -> dict[str, dict[str, Any]]:
        nonlocal in_lookup
        in_lookup = True
        try:
            return original_lookup(*args, **kwargs)
        finally:
            in_lookup = False

    monkeypatch.setattr(sqlite_store.sqlite3, "connect", traced_connect)
    monkeypatch.setattr(sqlite_store, "lookup_reusable_stage_results", traced_lookup)

    # 2. All-hit batch: 1 lookup connection, <= ceil(N/B) indexed queries, 0 AI scoring calls
    connections_opened = 0
    lookup_connections = 0
    statements.clear()
    lookup_statements.clear()
    all_hit_scorer = MagicMock(side_effect=AssertionError("run_ai_scoring should not run on all-hit"))
    hit_res = _run_many(run_id="run-batch-hit", mock_ai_scoring=all_hit_scorer)
    assert hit_res["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
        "reused_ai_scores": n_jobs,
        "fresh_ai_scores": 0,
        "total_ai_scores": n_jobs,
    }
    assert lookup_connections == 1
    assert len([s for s in lookup_statements if "FROM stage_reuse_entries" in s]) <= math.ceil(n_jobs / batch_size)
    assert len([s for s in lookup_statements if "FROM sqlite_master" in s]) <= sqlite_store.RANKING_REUSE_FIXED_QUERY_OVERHEAD

    # 3. Mixed hit/miss: delete 3 distinct entries from stage_reuse_entries, keep 4 hits
    fps_all = [row["ai_score_input_fingerprint"] for row in seeded_snapshots]
    assert len(set(fps_all)) == n_jobs
    conn = sqlite3.connect(db_path)
    try:
        for fp in fps_all[:3]:
            conn.execute("DELETE FROM stage_reuse_entries WHERE input_fingerprint=?", (fp,))
        conn.commit()
    finally:
        conn.close()

    connections_opened = 0
    lookup_connections = 0
    statements.clear()
    lookup_statements.clear()
    mixed_scorer = MagicMock(
        side_effect=lambda batch, *_args, **_kwargs: [
            {
                "job_url": row["job_url"],
                "ai_score": 0.75,
                "fit_label": "stretch",
                "score_reasoning": "Fresh fallback.",
                "matched_strengths": ["SQL"],
                "key_risks": [],
            }
            for row in batch
        ]
    )
    mixed_res = _run_many(run_id="run-batch-mixed", mock_ai_scoring=mixed_scorer)
    assert mixed_res["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
        "reused_ai_scores": n_jobs - 3,
        "fresh_ai_scores": 3,
        "total_ai_scores": n_jobs,
    }
    # Lookup used 1 connection + <= ceil(N/B) indexed queries.
    lookup_selects = [s for s in lookup_statements if "FROM stage_reuse_entries" in s]
    assert len(lookup_selects) <= math.ceil(n_jobs / batch_size)
    assert lookup_connections == 1

    # 4. All-miss in DB with bounded snapshot fallback (plus a stale/cross-candidate entry rejected):
    # Fallback must add ZERO per-candidate DB operations.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM stage_reuse_entries")
        conn.commit()
    finally:
        conn.close()
    snapshot_payload = {
        "schema_version": "late_stage_reuse_v1",
        "ranking_ai_scores": [
            # Valid fallback for index 0
            copy.deepcopy(seeded_snapshots[0]),
            # Cross-candidate entry for index 1 -> MUST be rejected
            {**copy.deepcopy(seeded_snapshots[1]), "candidate_identity": "other-candidate"},
            # Stale/failed score for index 2 -> MUST be rejected
            {
                **copy.deepcopy(seeded_snapshots[2]),
                "ai_score_row": {
                    **seeded_snapshots[2]["ai_score_row"],
                    "score_status": "unscored",
                    "failure_code": "provider_failure",
                    "ai_score": None,
                },
            },
        ],
    }
    connections_opened = 0
    lookup_connections = 0
    statements.clear()
    lookup_statements.clear()
    fallback_scorer = MagicMock(
        side_effect=lambda batch, *_args, **_kwargs: [
            {
                "job_url": row["job_url"],
                "ai_score": 0.72,
                "fit_label": "stretch",
                "score_reasoning": "Fresh compute.",
                "matched_strengths": ["SQL"],
                "key_risks": [],
            }
            for row in batch
        ]
    )
    miss_res = _run_many(
        run_id="run-batch-all-miss",
        mock_ai_scoring=fallback_scorer,
        reuse_snapshots=snapshot_payload,
    )
    assert miss_res["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
        "reused_ai_scores": 1,
        "fresh_ai_scores": n_jobs - 1,
        "total_ai_scores": n_jobs,
    }
    lookup_selects = [s for s in lookup_statements if "FROM stage_reuse_entries" in s]
    assert len(lookup_selects) == math.ceil((n_jobs - 1) / batch_size)
    assert len([s for s in lookup_statements if "FROM sqlite_master" in s]) <= sqlite_store.RANKING_REUSE_FIXED_QUERY_OVERHEAD
    assert lookup_connections == 1


def test_run_pipeline_cv_generation_reports_incomplete_when_scan_cap_reached_without_fresh_compute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    job = _base_job()
    profile = _base_profile()
    config = _base_config()
    _insert_run_and_job(db_path, "run-cap-seed", "rj-cap-seed", status=RunStatus.SUCCEEDED)
    _insert_run_and_job(db_path, "run-cap-hit", "rj-cap-hit", status=RunStatus.SUCCEEDED)

    # Seed 1 fresh run to obtain the exact pipeline fingerprint, invalidate that row, then seed 3 ineligible
    # cv_versions sharing the exact fingerprint so a cap of 2 stops before exhaustion.
    from fitcv.pipeline import (
        _build_stage_config_fingerprint,
        _build_stage_policy_fingerprint,
    )
    from fitcv.reuse_law_engine import build_indexed_reuse_envelope, build_indexed_reuse_key

    _insert_run_and_job(db_path, "run-cap-prime", "rj-cap-prime", status=RunStatus.SUCCEEDED)
    prime_workflow = MagicMock(
        return_value={
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": "# Candidate\n## Summary\nPrime.\n",
            "check_errors": [],
            "pdf_status": "not_started",
            "render_acceptance": {},
        }
    )
    primed = _run_cv_generation_stage(
        run_id="run-cap-prime",
        run_job_id="rj-cap-prime",
        job=copy.deepcopy(job),
        profile=copy.deepcopy(profile),
        config=copy.deepcopy(config),
        mock_workflow=prime_workflow,
    )
    fp = str(primed["cv_generation_debug_records"][0]["cv_generation_input_fingerprint"])
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE cv_versions SET submission_clearance='blocked' WHERE run_id='run-cap-prime'")
        conn.commit()
    cfg_fp = _build_stage_config_fingerprint(config, stage="cv_generation")
    pol_fp = _build_stage_policy_fingerprint(config, stage="cv_generation")
    for idx in range(3):
        wrong_key = build_indexed_reuse_key(
            stage="cv_generation",
            input_fingerprint=fp,
            candidate_identity=f"other-cand-{idx}",
            config_fingerprint=cfg_fp,
            policy_fingerprint=pol_fp,
            scope="succeeded",
        )
        assert wrong_key is not None
        sqlite_store.insert_cv_version_row(
            {
                "version_id": f"cv-cap-inelig-{idx}",
                "run_job_id": "rj-cap-seed",
                "run_id": "run-cap-seed",
                "ordinal": idx + 1,
                "job_url": job["job_url"],
                "generation_status": "generated",
                "submission_clearance": "eligible",
                "generated_at": f"2026-04-01T12:0{idx}:00+00:00",
                "cv_markdown": "# Wrong Candidate\n## Summary\nSkip.\n",
                "content_blob": b"# Wrong Candidate\n## Summary\nSkip.\n",
                "cv_generation_input_fingerprint": fp,
                "source_profile_revision": f"other-cand-{idx}",
                "source_settings_revision": cfg_fp,
                "input_snapshot_json": {"reuse_identity": build_indexed_reuse_envelope(wrong_key)},
                "input_checksum": wrong_key.reuse_key,
            }
        )

    capped_cfg = copy.deepcopy(config)
    capped_cfg["reuse"]["cv_generation"]["max_scan_rows"] = 2
    capped_cfg["reuse"]["cv_generation"]["page_size"] = 2
    no_fresh_workflow = MagicMock(side_effect=AssertionError("fresh workflow must not run when lookup cap is incomplete"))

    try:
        res = _run_cv_generation_stage(
            run_id="run-cap-hit",
            run_job_id="rj-cap-hit",
            job=copy.deepcopy(job),
            profile=copy.deepcopy(profile),
            config=capped_cfg,
            mock_workflow=no_fresh_workflow,
        )
        assert res["cvs_generated"] == 0
        no_fresh_workflow.assert_not_called()
        debug = res["cv_generation_debug_records"][0]
        assert debug["cv_generation_reuse_status"] == "lookup_incomplete"
        assert debug["reuse_decision"]["decision"] == "lookup_incomplete"
        assert debug["reuse_decision"]["reason_code"] == "reuse_scan_cap_reached"
        assert debug["status"] != "accepted"
    finally:
        shutil.rmtree(Path("artifacts") / "live_run_run-cap-prime", ignore_errors=True)
        shutil.rmtree(Path("artifacts") / "live_run_run-cap-hit", ignore_errors=True)


def test_run_pipeline_ranking_reuse_single_fingerprint_pass_and_compatibility_snapshot_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import math

    import fitcv.pipeline as pipeline_mod
    from fitcv.pipeline import _build_late_stage_reuse_snapshots

    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    profile = _base_profile()
    config = _base_config()
    n_jobs = 5
    batch_size = 2
    config["pipeline"]["vector_search_top_n"] = n_jobs
    config["pipeline"]["ai_score_top_n"] = n_jobs
    config["pipeline"]["final_top_n"] = n_jobs
    config["reuse"]["ranking"]["batch_size"] = batch_size

    jobs = [
        {
            **_base_job(
                url=f"https://example.com/job/single-pass-{idx}",
                description=f"Build SQL and Python pipeline #{idx} for analytics.",
            ),
            "job_title": f"Data Engineer #{idx}",
            "title": f"Data Engineer #{idx}",
            "required_skills": ["SQL", "Python", f"Tool{idx}"],
        }
        for idx in range(n_jobs)
    ]
    for rid in ("run-sp-seed", "run-sp-hit", "run-sp-mixed", "run-sp-miss"):
        _insert_run_and_job(db_path, rid, f"rj-{rid}", status=RunStatus.SUCCEEDED)

    counters = {"evidence_projection": 0, "fingerprint": 0, "lookup_calls": 0}
    orig_proj = pipeline_mod.build_evidence_projection
    orig_fp = pipeline_mod.build_ai_score_input_fingerprint
    orig_lookup = sqlite_store.lookup_reusable_stage_results
    orig_connect = sqlite_store.sqlite3.connect
    lookup_connections = 0
    lookup_statements: list[str] = []
    in_lookup = False

    def counted_proj(*args: Any, **kwargs: Any) -> Any:
        counters["evidence_projection"] += 1
        return orig_proj(*args, **kwargs)

    def counted_fp(*args: Any, **kwargs: Any) -> Any:
        counters["fingerprint"] += 1
        return orig_fp(*args, **kwargs)

    def traced_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        nonlocal lookup_connections
        conn = orig_connect(*args, **kwargs)
        if in_lookup:
            lookup_connections += 1
            conn.set_trace_callback(lookup_statements.append)
        return conn

    def counted_lookup(*args: Any, **kwargs: Any) -> dict[str, dict[str, Any]]:
        nonlocal in_lookup
        counters["lookup_calls"] += 1
        in_lookup = True
        try:
            return orig_lookup(*args, **kwargs)
        finally:
            in_lookup = False

    monkeypatch.setattr(pipeline_mod, "build_evidence_projection", counted_proj)
    monkeypatch.setattr(pipeline_mod, "build_ai_score_input_fingerprint", counted_fp)
    monkeypatch.setattr(sqlite_store.sqlite3, "connect", traced_connect)
    monkeypatch.setattr(sqlite_store, "lookup_reusable_stage_results", counted_lookup)

    def _run_once(
        *,
        run_id: str,
        mock_ai_scoring: MagicMock,
        reuse_snapshots: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        envelope = {
            "production_rows": [
                {**j, "vector_similarity": 0.9 - (idx * 0.01), "vector_rank": idx + 1}
                for idx, j in enumerate(jobs)
            ],
            "audit_rows": [],
            "diagnostics": {
                "eligible_jobs_total": n_jobs,
                "scored_jobs_total": n_jobs,
                "production_shortlist_total": n_jobs,
                "embedding_coverage_rate": 1.0,
            },
            "candidate_query": {
                "components": {},
                "text": "Test Candidate Data Engineer SQL Python",
                "candidate_query_reuse_status": "fresh_compute",
                "candidate_query_signature": "sig-single-pass",
                "candidate_query_contract_fingerprint": "contract-single-pass",
            },
        }
        with (
            patch("fitcv.pipeline.load_config", return_value=config),
            patch("fitcv.pipeline.parse_jobs_file", return_value=jobs),
            patch("fitcv.pipeline.normalize_batch", return_value=jobs),
            patch("fitcv.pipeline.normalize_batch_with_exclusions", return_value=(jobs, [])),
            patch("fitcv.pipeline.load_raw_jobs"),
            patch(
                "fitcv.pipeline.apply_pre_enrichment_global_filters",
                return_value={"passed": [j["job_url"] for j in jobs], "rejected": []},
            ),
            patch("fitcv.pipeline.lookup_reusable_structured_jobs", return_value={}),
            patch("fitcv.pipeline.enrich_batch", return_value=jobs),
            patch("fitcv.pipeline.load_structured_jobs"),
            patch("fitcv.pipeline.load_run_structured_jobs"),
            patch("fitcv.pipeline.load_profile_yaml", return_value=profile),
            patch("fitcv.pipeline.load_candidate_profile"),
            patch(
                "fitcv.pipeline.apply_rule_filters",
                return_value={"passed": [j["job_url"] for j in jobs], "rejected": []},
            ),
            patch("fitcv.pipeline.store_filter_results"),
            patch("fitcv.pipeline.embed_and_store_jobs"),
            patch("fitcv.pipeline.run_vector_search", return_value=envelope),
            patch("fitcv.pipeline.run_ai_scoring", mock_ai_scoring),
            patch("fitcv.pipeline.store_final_ranking"),
        ):
            return run_pipeline(
                "data/sample_jobs.json",
                config_path=".env.yaml",
                config=config,
                run_id=run_id,
                reuse_snapshots=reuse_snapshots,
                stop_after_stage="ranking",
            )

    # Seed all N jobs
    seed_scorer = MagicMock(
        side_effect=lambda batch, *_args, **_kwargs: [
            {
                "job_url": row["job_url"],
                "ai_score": 0.85,
                "fit_label": "strong",
                "score_reasoning": "Grounded match.",
                "matched_strengths": ["SQL", "Python"],
                "key_risks": [],
            }
            for row in batch
        ]
    )
    seeded = _run_once(run_id="run-sp-seed", mock_ai_scoring=seed_scorer)
    _publish_succeeded_ranking_scores_for_test(
        run_id="run-sp-seed", scores=seeded["checkpoint_payload"]["ai_scores"], profile=profile, config=config
    )
    seeded_snapshots = _build_late_stage_reuse_snapshots(
        ai_scores=seeded["checkpoint_payload"]["ai_scores"],
    )["ranking_ai_scores"]
    assert len(seeded_snapshots) == n_jobs

    # 1. All-hit: 1 evidence projection, N fingerprints (cached for execute_ranking_stage), 1 lookup pass.
    counters.update({"evidence_projection": 0, "fingerprint": 0, "lookup_calls": 0})
    lookup_connections = 0
    lookup_statements.clear()
    hit_res = _run_once(
        run_id="run-sp-hit",
        mock_ai_scoring=MagicMock(side_effect=AssertionError("must not score on all-hit")),
    )
    assert hit_res["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
        "reused_ai_scores": n_jobs,
        "fresh_ai_scores": 0,
        "total_ai_scores": n_jobs,
    }
    assert counters == {"evidence_projection": 1, "fingerprint": n_jobs, "lookup_calls": 1}
    assert lookup_connections == 1
    assert len([s for s in lookup_statements if "FROM stage_reuse_entries" in s]) <= math.ceil(n_jobs / batch_size)

    # 2. Mixed: delete 2 entries -> 3 reused, 2 freshly scored, single fingerprint/lookup pass.
    fps_all = [row["ai_score_input_fingerprint"] for row in seeded_snapshots]
    with sqlite3.connect(db_path) as conn:
        for fp in fps_all[:2]:
            conn.execute("DELETE FROM stage_reuse_entries WHERE input_fingerprint=?", (fp,))
        conn.commit()
    counters.update({"evidence_projection": 0, "fingerprint": 0, "lookup_calls": 0})
    lookup_connections = 0
    lookup_statements.clear()
    mixed_scorer = MagicMock(
        side_effect=lambda batch, *_args, **_kwargs: [
            {
                "job_url": row["job_url"],
                "ai_score": 0.7,
                "fit_label": "stretch",
                "score_reasoning": "Fresh fallback.",
                "matched_strengths": ["SQL"],
                "key_risks": [],
            }
            for row in batch
        ]
    )
    mixed_res = _run_once(run_id="run-sp-mixed", mock_ai_scoring=mixed_scorer)
    assert mixed_res["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
        "reused_ai_scores": n_jobs - 2,
        "fresh_ai_scores": 2,
        "total_ai_scores": n_jobs,
    }
    assert mixed_scorer.call_count == 1
    assert len(mixed_scorer.call_args.args[0]) == 2
    assert counters == {"evidence_projection": 1, "fingerprint": n_jobs, "lookup_calls": 1}
    assert lookup_connections == 1
    assert len([s for s in lookup_statements if "FROM stage_reuse_entries" in s]) <= math.ceil(n_jobs / batch_size)

    # 3. All-miss in DB with compatibility snapshot: 1 valid, 4 rejected (cross-candidate, stale, wrong config, wrong policy).
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM stage_reuse_entries")
        conn.commit()
    compat_payload = {
        "schema_version": "late_stage_reuse_v1",
        "ranking_ai_scores": [
            copy.deepcopy(seeded_snapshots[0]),
            {**copy.deepcopy(seeded_snapshots[1]), "candidate_identity": "other-candidate"},
            {
                **copy.deepcopy(seeded_snapshots[2]),
                "ai_score_row": {
                    **seeded_snapshots[2]["ai_score_row"],
                    "score_status": "unscored",
                    "ai_score": None,
                },
            },
            {**copy.deepcopy(seeded_snapshots[3]), "config_fingerprint": "other-config"},
            {**copy.deepcopy(seeded_snapshots[4]), "policy_fingerprint": "other-policy"},
        ],
    }
    counters.update({"evidence_projection": 0, "fingerprint": 0, "lookup_calls": 0})
    lookup_connections = 0
    lookup_statements.clear()
    miss_scorer = MagicMock(
        side_effect=lambda batch, *_args, **_kwargs: [
            {
                "job_url": row["job_url"],
                "ai_score": 0.65,
                "fit_label": "stretch",
                "score_reasoning": "Fresh compute.",
                "matched_strengths": ["SQL"],
                "key_risks": [],
            }
            for row in batch
        ]
    )
    miss_res = _run_once(
        run_id="run-sp-miss",
        mock_ai_scoring=miss_scorer,
        reuse_snapshots=compat_payload,
    )
    assert miss_res["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
        "reused_ai_scores": 1,
        "fresh_ai_scores": n_jobs - 1,
        "total_ai_scores": n_jobs,
    }
    assert counters == {"evidence_projection": 1, "fingerprint": n_jobs, "lookup_calls": 1}
    assert lookup_connections == 1
    assert len([s for s in lookup_statements if "FROM stage_reuse_entries" in s]) <= math.ceil(n_jobs / batch_size)


def test_indexed_ranking_reuse_mapping_omits_verified_checkpoint_hits_and_preserves_older_eligible_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv.pipeline import _IndexedRankingReuseMapping, _prepare_stage_reuse_context

    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    _insert_run_and_job(db_path, "run-ckpt-cov", "rj-ckpt-cov", status=RunStatus.SUCCEEDED)
    profile = _base_profile()
    config = _base_config()
    ctx = _prepare_stage_reuse_context(config, stage="ranking", profile=profile)

    fps = [hashlib.sha256(f"ckpt-cov:{idx}".encode("utf-8")).hexdigest() for idx in range(12)]
    sqlite_store.store_reusable_stage_entries(
        [
            {
                "stage_id": "ranking_ai_score",
                "input_fingerprint": fp,
                "candidate_identity": ctx.candidate_identity,
                "config_fingerprint": ctx.config_fingerprint,
                "policy_fingerprint": ctx.policy_fingerprint,
                "scope": "succeeded",
                "source_run_id": "run-ckpt-cov",
                "result_status": "valid",
                "payload": {
                    "ai_score_input_fingerprint": fp,
                    "ai_score": 0.81,
                    "fit_label": "strong",
                    "score_status": "valid",
                },
            }
            for fp in fps
        ]
    )

    for verified_count in (0, 3, 6, 12):
        requested_to_db: list[str] = []

        def tracked_lookup(stage_id: str, batch_fps: list[str], **kwargs: Any) -> dict[str, dict[str, Any]]:
            requested_to_db.extend(batch_fps)
            return sqlite_store.lookup_reusable_stage_results(stage_id, batch_fps, **kwargs)

        snapshot_rows = [
            {
                "ai_score_input_fingerprint": fp,
                "candidate_identity": ctx.candidate_identity,
                "config_fingerprint": ctx.config_fingerprint,
                "policy_fingerprint": ctx.policy_fingerprint,
                "scope": "succeeded",
                "ai_score_row": {
                    "ai_score_input_fingerprint": fp,
                    "ai_score": 0.91,
                    "fit_label": "strong",
                    "score_status": "valid",
                },
            }
            for fp in fps[:verified_count]
        ]
        # Add a newer ineligible row BEFORE an older eligible row for fps[0] when verified_count > 0,
        # and an invalid-only row for fps[-1] when verified_count < 12 to verify it still hits DB lookup.
        if verified_count > 0:
            snapshot_rows.insert(
                0,
                {
                    "ai_score_input_fingerprint": fps[0],
                    "candidate_identity": "wrong-candidate",
                    "config_fingerprint": ctx.config_fingerprint,
                    "policy_fingerprint": ctx.policy_fingerprint,
                    "scope": "succeeded",
                    "ai_score_row": {
                        "ai_score_input_fingerprint": fps[0],
                        "ai_score": 0.11,
                        "fit_label": "skip",
                        "score_status": "valid",
                    },
                },
            )
        if verified_count < len(fps):
            snapshot_rows.append(
                {
                    "ai_score_input_fingerprint": fps[-1],
                    "candidate_identity": ctx.candidate_identity,
                    "config_fingerprint": ctx.config_fingerprint,
                    "policy_fingerprint": ctx.policy_fingerprint,
                    "scope": "succeeded",
                    "ai_score_row": {
                        "ai_score_input_fingerprint": fps[-1],
                        "ai_score": None,
                        "score_status": "unscored",
                    },
                }
            )

        mapping = _IndexedRankingReuseMapping(
            snapshot_rows=snapshot_rows,
            reuse_context=ctx,
            lookup_fn=tracked_lookup,
            batch_size=5,
        )
        prefetched = mapping.prefetch(fps)
        assert len(prefetched) == len(fps)
        assert len(requested_to_db) == len(fps) - verified_count
        assert all(fp not in requested_to_db for fp in fps[:verified_count])
        completeness = mapping.lookup_completeness()
        assert completeness == {
            "requested": len(fps),
            "verified_checkpoint_hits": verified_count,
            "indexed_requested": len(fps) - verified_count,
            "hit": len(fps),
            "miss": 0,
            "unresolved": 0,
            "complete": True,
        }
        if verified_count > 0:
            # Older eligible snapshot row preserved over newer ineligible snapshot row.
            assert mapping.get(fps[0])["ai_score"] == 0.91


def test_indexed_ranking_reuse_mapping_resolves_above_1000_without_truncation_and_marks_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv.pipeline import _IndexedRankingReuseMapping, _prepare_stage_reuse_context

    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    _insert_run_and_job(db_path, "run-scale", "rj-scale", status=RunStatus.SUCCEEDED)
    profile = _base_profile()
    config = _base_config()
    ctx = _prepare_stage_reuse_context(config, stage="ranking", profile=profile)

    hit_fps = [hashlib.sha256(f"scale-hit:{idx}".encode("utf-8")).hexdigest() for idx in range(2000)]
    miss_fps = [hashlib.sha256(f"scale-miss:{idx}".encode("utf-8")).hexdigest() for idx in range(2000)]
    sqlite_store.store_reusable_stage_entries(
        [
            {
                "stage_id": "ranking_ai_score",
                "input_fingerprint": fp,
                "candidate_identity": ctx.candidate_identity,
                "config_fingerprint": ctx.config_fingerprint,
                "policy_fingerprint": ctx.policy_fingerprint,
                "scope": "succeeded",
                "source_run_id": "run-scale",
                "result_status": "valid",
                "payload": {
                    "ai_score_input_fingerprint": fp,
                    "ai_score": 0.87,
                    "fit_label": "strong",
                    "score_status": "valid",
                },
            }
            for fp in hit_fps
        ]
    )

    for count in (999, 1000, 1001, 2000):
        half = count // 2
        for scenario, query_fps, expected_hits in (
            ("all_hit", hit_fps[:count], count),
            ("mixed", [*hit_fps[:half], *miss_fps[half:count]], half),
        ):
            mapping = _IndexedRankingReuseMapping(
                snapshot_rows=[],
                reuse_context=ctx,
                lookup_fn=sqlite_store.lookup_reusable_stage_results,
                batch_size=500,
            )
            resolved = mapping.prefetch(query_fps)
            assert len(resolved) == expected_hits, f"{count}-{scenario}"
            assert mapping.lookup_completeness() == {
                "requested": count,
                "verified_checkpoint_hits": 0,
                "indexed_requested": count,
                "hit": expected_hits,
                "miss": count - expected_hits,
                "unresolved": 0,
                "complete": True,
            }

    def failing_lookup(*_args: Any, **_kwargs: Any) -> dict[str, dict[str, Any]]:
        raise RuntimeError("transient storage failure")

    unresolved_mapping = _IndexedRankingReuseMapping(
        snapshot_rows=[],
        reuse_context=ctx,
        lookup_fn=failing_lookup,
        batch_size=10,
    )
    unresolved_mapping.prefetch(hit_fps[:5])
    assert unresolved_mapping.lookup_completeness() == {
        "requested": 5,
        "verified_checkpoint_hits": 0,
        "indexed_requested": 5,
        "hit": 0,
        "miss": 0,
        "unresolved": 5,
        "complete": False,
    }


def test_incomplete_full_run_does_not_overwrite_prior_succeeded_ranking_reuse_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    _insert_run_and_job(db_path, "run-full-ok", "rj-full-ok", status=RunStatus.SUCCEEDED)
    _insert_run_and_job(db_path, "run-full-fail", "rj-full-fail", status=RunStatus.RUNNING)
    _insert_run_and_job(db_path, "run-full-next", "rj-full-next", status=RunStatus.SUCCEEDED)

    job = _base_job()
    profile = _base_profile()
    config = _base_config()
    config["reuse"]["cv_generation"]["enabled"] = False
    markdown = "# Test Candidate\n## Experience\nBuilt SQL and Python pipelines.\n## Skills\nSQL, Python\n"

    def _ok_workflow(*, artifact_dir: Path, **_kwargs: Any) -> dict[str, Any]:
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": markdown,
            "check_errors": [],
            "pdf_status": "not_started",
            "render_acceptance": {},
        }

    try:
        ok_scorer = MagicMock(
            return_value=[
                {
                    "job_url": job["job_url"],
                    "ai_score": 0.91,
                    "fit_label": "strong",
                    "score_reasoning": "Prior succeeded score.",
                    "matched_strengths": ["SQL", "Python"],
                    "key_risks": [],
                }
            ]
        )
        with patch("fitcv.pipeline.run_cv_workflow", side_effect=_ok_workflow):
            _run_ranking_only(
                run_id="run-full-ok",
                job=copy.deepcopy(job),
                profile=copy.deepcopy(profile),
                config=copy.deepcopy(config),
                stop_after_stage=None,
                mock_ai_scoring=ok_scorer,
            )

        # A checkpoint run must leave the prior succeeded-scope entry intact.
        checkpoint_cfg = copy.deepcopy(config)
        checkpoint_scorer = MagicMock(return_value=[{
            "job_url": job["job_url"],
            "ai_score": 0.12,
            "fit_label": "skip",
            "score_reasoning": "Checkpoint only.",
            "matched_strengths": [],
            "key_risks": [],
        }])
        with patch("fitcv.pipeline.lookup_reusable_stage_results", return_value={}):
            _run_ranking_only(
                run_id="run-checkpoint-only",
                job=copy.deepcopy(job),
                profile=copy.deepcopy(profile),
                config=checkpoint_cfg,
                stop_after_stage="ranking",
                mock_ai_scoring=checkpoint_scorer,
            )
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT source_run_id FROM stage_reuse_entries").fetchall()
            assert rows == [("run-full-ok",)]

        # Incomplete run with reuse disabled fails inside CV generation before completion;
        # it must NOT overwrite run-full-ok's succeeded entry in stage_reuse_entries.
        fail_cfg = copy.deepcopy(config)
        fail_cfg["reuse"]["ranking"]["enabled"] = False
        fail_scorer = MagicMock(
            return_value=[
                {
                    "job_url": job["job_url"],
                    "ai_score": 0.12,
                    "fit_label": "skip",
                    "score_reasoning": "Incomplete replacement.",
                    "matched_strengths": [],
                    "key_risks": [],
                }
            ]
        )
        cancel_after_ranking = {"flag": False}

        def _cancelling_workflow(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("unexpected")

        def _cancel_check() -> bool:
            return cancel_after_ranking["flag"]

        with (
            patch("fitcv.pipeline.load_config", return_value=fail_cfg),
            patch("fitcv.pipeline.parse_jobs_file", return_value=[job]),
            patch("fitcv.pipeline.normalize_batch", return_value=[job]),
            patch("fitcv.pipeline.normalize_batch_with_exclusions", return_value=([job], [])),
            patch("fitcv.pipeline.load_raw_jobs"),
            patch("fitcv.pipeline.apply_pre_enrichment_global_filters", return_value={"passed": [job["job_url"]], "rejected": []}),
            patch("fitcv.pipeline.lookup_reusable_structured_jobs", return_value={}),
            patch("fitcv.pipeline.enrich_batch", return_value=[job]),
            patch("fitcv.pipeline.load_structured_jobs"),
            patch("fitcv.pipeline.load_run_structured_jobs"),
            patch("fitcv.pipeline.load_profile_yaml", return_value=profile),
            patch("fitcv.pipeline.load_candidate_profile"),
            patch("fitcv.pipeline.apply_rule_filters", return_value={"passed": [job["job_url"]], "rejected": []}),
            patch("fitcv.pipeline.store_filter_results"),
            patch("fitcv.pipeline.embed_and_store_jobs"),
            patch("fitcv.pipeline.run_vector_search", return_value=_vector_envelope(job)),
            patch("fitcv.pipeline.run_ai_scoring", fail_scorer),
            patch("fitcv.pipeline.store_final_ranking", side_effect=lambda *_a, **_kw: cancel_after_ranking.__setitem__("flag", True)),
            patch("fitcv.pipeline.run_cv_workflow", side_effect=_cancelling_workflow),
        ):
            from fitcv.pipeline import PipelineCancelled

            with pytest.raises(PipelineCancelled):
                run_pipeline(
                    "data/sample_jobs.json",
                    config_path=".env.yaml",
                    config=fail_cfg,
                    run_id="run-full-fail",
                    cancellation_check=_cancel_check,
                )

        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT source_run_id FROM stage_reuse_entries").fetchall()
            assert rows == [("run-full-ok",)]

        # Subsequent run still reuses run-full-ok's eligible entry.
        next_scorer = MagicMock(side_effect=AssertionError("must reuse prior succeeded entry"))
        next_res = _run_ranking_only(
            run_id="run-full-next",
            job=copy.deepcopy(job),
            profile=copy.deepcopy(profile),
            config=copy.deepcopy(config),
            stop_after_stage="ranking",
            mock_ai_scoring=next_scorer,
        )
        assert next_res["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
            "reused_ai_scores": 1,
            "fresh_ai_scores": 0,
            "total_ai_scores": 1,
        }
        assert next_res["checkpoint_payload"]["ai_scores"][0]["ai_score"] == 0.91
    finally:
        for rid in ("run-full-ok", "run-checkpoint-only", "run-full-fail", "run-full-next"):
            shutil.rmtree(Path("artifacts") / f"live_run_{rid}", ignore_errors=True)


def test_run_pipeline_batches_cv_reuse_resolution_and_isolates_candidate_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _setup_control_plane_db(tmp_path, monkeypatch)
    profile = _base_profile()
    config = _base_config()
    n_jobs = 6
    config["pipeline"]["vector_search_top_n"] = n_jobs
    config["pipeline"]["ai_score_top_n"] = n_jobs
    config["pipeline"]["final_top_n"] = n_jobs
    config["stage_runtime"] = {"cv_generation": {"concurrency": 4}}
    config["reuse"]["ranking"]["enabled"] = False

    jobs = [
        {
            **_base_job(
                url=f"https://example.com/job/cv-batch-{idx}",
                description=f"Build SQL and Python analytics pipeline #{idx}.",
            ),
            "run_job_id": f"rj-cv-seed-{idx}",
            "job_title": f"Data Engineer #{idx}",
            "title": f"Data Engineer #{idx}",
            "required_skills": ["SQL", "Python", f"Tool{idx}"],
        }
        for idx in range(n_jobs)
    ]
    now = datetime.datetime(2026, 4, 1, 12, 0, tzinfo=datetime.timezone.utc)
    for rid, status in (("run-cv-batch-seed", RunStatus.SUCCEEDED), ("run-cv-batch-hit", RunStatus.SUCCEEDED)):
        sqlite_store.insert_run(
            PipelineRun(
                run_id=rid,
                run_name=rid,
                status=status,
                status_detail=status.value,
                triggered_by="test",
                trigger_source="test",
                created_at=now,
                started_at=now,
                finished_at=now,
                jobs_path="jobs.json",
                config_path="config.yaml",
            )
        )
        with sqlite3.connect(db_path) as conn:
            for idx, j in enumerate(jobs):
                conn.execute(
                    """INSERT INTO run_jobs (
                        run_job_id, run_id, source_index, source_fingerprint,
                        source_snapshot_json, source_url, title, current_stage_id
                    ) VALUES (?, ?, ?, ?, '{}', ?, ?, 'cv_generation')""",
                    (f"{rid}-{idx}", rid, idx, f"src-{rid}-{idx}", j["job_url"], j["title"]),
                )
            conn.commit()

    markdown = "# Test Candidate\n## Experience\nBuilt SQL and Python pipelines.\n## Skills\nSQL, Python\n"
    pdf_bytes = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"

    def _fake_workflow(*, artifact_dir: Path, job: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        pdf_path = Path(artifact_dir) / "cv.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(pdf_bytes)
        md = f"{markdown}\nTarget: {job['job_url']}\n"
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "revision_count": 1,
            "revision_budget": 2,
            "termination_reason": "validator_pass",
            "cv_markdown": md,
            "check_errors": [],
            "pdf_status": "accepted",
            "input_fingerprint": f"wf-{job['job_url']}",
            "render_acceptance": {
                "render_status": "pass",
                "renderer_status": "rendered",
                "page_count": 1,
                "page_fit_status": "pass",
                "artifact_pdf_path": str(pdf_path),
                "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
                "content_sha256": hashlib.sha256(md.encode("utf-8")).hexdigest(),
                "template_sha256": "c" * 64,
                "render_config_fingerprint": "d" * 64,
                **build_markdown_render_proof_identity(md, config),
                "native_page_geometry": "A4",
                "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
            },
        }

    def _run_many_cv(*, run_id: str, workflow_mock: MagicMock) -> dict[str, Any]:
        run_jobs = [{**j, "run_job_id": f"{run_id}-{idx}"} for idx, j in enumerate(jobs)]
        envelope = {
            "production_rows": [
                {**j, "vector_similarity": 0.95 - (idx * 0.01), "vector_rank": idx + 1}
                for idx, j in enumerate(run_jobs)
            ],
            "audit_rows": [],
            "diagnostics": {
                "eligible_jobs_total": n_jobs,
                "scored_jobs_total": n_jobs,
                "production_shortlist_total": n_jobs,
                "embedding_coverage_rate": 1.0,
            },
            "candidate_query": {
                "components": {},
                "text": "Test Candidate Data Engineer SQL Python",
                "candidate_query_reuse_status": "fresh_compute",
                "candidate_query_signature": "sig-cv-batch",
                "candidate_query_contract_fingerprint": "contract-cv-batch",
            },
        }
        scorer = MagicMock(
            side_effect=lambda batch, *_a, **_kw: [
                {
                    "job_url": r["job_url"],
                    "ai_score": 0.9 - idx * 0.01,
                    "fit_label": "strong",
                    "score_reasoning": "Match.",
                    "matched_strengths": ["SQL", "Python"],
                    "key_risks": [],
                }
                for idx, r in enumerate(batch)
            ]
        )
        with (
            patch("fitcv.pipeline.load_config", return_value=config),
            patch("fitcv.pipeline.parse_jobs_file", return_value=run_jobs),
            patch("fitcv.pipeline.normalize_batch", return_value=run_jobs),
            patch("fitcv.pipeline.normalize_batch_with_exclusions", return_value=(run_jobs, [])),
            patch("fitcv.pipeline.load_raw_jobs"),
            patch("fitcv.pipeline.apply_pre_enrichment_global_filters", return_value={"passed": [j["job_url"] for j in run_jobs], "rejected": []}),
            patch("fitcv.pipeline.lookup_reusable_structured_jobs", return_value={}),
            patch("fitcv.pipeline.enrich_batch", return_value=run_jobs),
            patch("fitcv.pipeline.load_structured_jobs"),
            patch("fitcv.pipeline.load_run_structured_jobs"),
            patch("fitcv.pipeline.load_profile_yaml", return_value=profile),
            patch("fitcv.pipeline.load_candidate_profile"),
            patch("fitcv.pipeline.apply_rule_filters", return_value={"passed": [j["job_url"] for j in run_jobs], "rejected": []}),
            patch("fitcv.pipeline.store_filter_results"),
            patch("fitcv.pipeline.embed_and_store_jobs"),
            patch("fitcv.pipeline.run_vector_search", return_value=envelope),
            patch("fitcv.pipeline.run_ai_scoring", scorer),
            patch("fitcv.pipeline.store_final_ranking"),
            patch("fitcv.pipeline.run_cv_workflow", workflow_mock),
        ):
            return run_pipeline(
                "data/sample_jobs.json",
                config_path=".env.yaml",
                config=config,
                run_id=run_id,
            )

    try:
        _run_many_cv(run_id="run-cv-batch-seed", workflow_mock=MagicMock(side_effect=_fake_workflow))

        lookup_batch_sizes: list[int] = []
        orig_cv_lookup = sqlite_store.lookup_reusable_cv_versions_with_status

        def traced_cv_lookup(fps: list[str], *args: Any, **kwargs: Any) -> dict[str, Any]:
            lookup_batch_sizes.append(len(fps))
            return orig_cv_lookup(fps, *args, **kwargs)

        monkeypatch.setattr(sqlite_store, "lookup_reusable_cv_versions_with_status", traced_cv_lookup)

        no_wf = MagicMock(side_effect=AssertionError("must reuse all 6 CVs without workflow"))
        hit_res = _run_many_cv(run_id="run-cv-batch-hit", workflow_mock=no_wf)
        assert hit_res["cvs_generated"] == n_jobs
        assert [row["cv_generation_reuse_status"] for row in hit_res["cv_generation_debug_records"]] == [
            "reused_exact_match"
        ] * n_jobs
        assert len(lookup_batch_sizes) < n_jobs
        assert sum(lookup_batch_sizes) == n_jobs
        assert max(lookup_batch_sizes) > 1

        # Candidate-specific lookup error isolation via _lookup_reusable_cv_versions_batch
        from fitcv.pipeline import _lookup_reusable_cv_versions_batch, _prepare_stage_reuse_context

        cv_ctx = _prepare_stage_reuse_context(config, stage="cv_generation", profile=profile)

        def flaky_lookup(fps: list[str], _cfg: dict[str, Any], limit: int = 1) -> dict[str, Any]:
            if len(fps) > 1 or fps[0] == "fp-bad":
                raise ValueError("malformed reuse entry for fp-bad")
            return {"fp-good": {"version_id": "v-good", "cv_markdown": markdown}}

        matches, meta = _lookup_reusable_cv_versions_batch(
            ["fp-good", "fp-bad"],
            config=config,
            reuse_context=cv_ctx,
            lookup_fn=flaky_lookup,
        )
        assert "fp-good" in matches
        assert meta["fp-good"]["lookup_status"] == "complete"
        assert "fp-bad" not in matches
        assert meta["fp-bad"]["lookup_status"] == "error"
        assert isinstance(meta["fp-bad"]["lookup_error"], ValueError)
    finally:
        for rid in ("run-cv-batch-seed", "run-cv-batch-hit"):
            shutil.rmtree(Path("artifacts") / f"live_run_{rid}", ignore_errors=True)


def test_cv_legacy_scan_cap_is_applied_per_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv.pipeline import _lookup_reusable_cv_versions_batch, _prepare_stage_reuse_context
    from fitcv_cp import sqlite_store

    context = _prepare_stage_reuse_context(_base_config(), stage="cv_generation", profile=_base_profile())
    calls: list[tuple[list[str], int | None]] = []

    def lookup(fingerprints: list[str], **kwargs: Any) -> dict[str, Any]:
        calls.append((list(fingerprints), kwargs.get("max_scan_rows")))
        return {
            "matches": {},
            "lookup_status": "incomplete",
            "source_exhausted": False,
            "scan_cap_reached": True,
            "rows_scanned": 2,
            "pages_scanned": 1,
        }

    monkeypatch.setattr(sqlite_store, "lookup_reusable_cv_versions_with_status", lookup)
    _lookup_reusable_cv_versions_batch(
        ["fp-a", "fp-b"],
        config=_base_config(),
        reuse_context=context,
        max_scan_rows=2,
    )

    assert calls == [(["fp-a"], 2), (["fp-b"], 2)]


def test_hydrated_cv_reuse_lookup_cache_evicts_old_payloads() -> None:
    from fitcv.pipeline import _retain_cv_reuse_lookup

    cache: dict[str, tuple[dict[str, Any] | None, dict[str, Any]]] = {}
    for index in range(3):
        _retain_cv_reuse_lookup(
            cache,
            f"fp-{index}",
            ({"cv_markdown": "x" * 1000}, {"lookup_status": "complete"}),
            limit=2,
        )

    assert list(cache) == ["fp-1", "fp-2"]


def test_prepared_stage_reuse_context_parity_and_rejection() -> None:
    from fitcv.pipeline import (
        _build_candidate_reuse_identity,
        _build_stage_config_fingerprint,
        _build_stage_policy_fingerprint,
        _prepare_stage_reuse_context,
    )
    from fitcv.reuse_law_engine import build_indexed_reuse_key

    profile = _base_profile()
    config = _base_config()
    for stage, reuse_stage_id in (("ranking", "ranking_ai_score"), ("cv_generation", "cv_generation")):
        ctx = _prepare_stage_reuse_context(config, stage=stage, profile=profile)
        assert ctx.candidate_identity == _build_candidate_reuse_identity(profile)
        assert ctx.config_fingerprint == _build_stage_config_fingerprint(config, stage=stage)
        assert ctx.policy_fingerprint == _build_stage_policy_fingerprint(config, stage=stage)
        assert ctx.expected_key("fp-1") == build_indexed_reuse_key(
            stage=reuse_stage_id,
            input_fingerprint="fp-1",
            candidate_identity=ctx.candidate_identity,
            config_fingerprint=ctx.config_fingerprint,
            policy_fingerprint=ctx.policy_fingerprint,
            scope=ctx.source_scope,
        )
        with pytest.raises(AttributeError):
            ctx.candidate_identity = "mutated"  # type: ignore[misc]

    changed_policy_cfg = copy.deepcopy(config)
    changed_policy_cfg["reuse"]["ranking"]["match_mode"] = "exact_or_core"
    assert (
        _prepare_stage_reuse_context(config, stage="ranking", profile=profile).policy_fingerprint
        != _prepare_stage_reuse_context(changed_policy_cfg, stage="ranking", profile=profile).policy_fingerprint
    )


def test_standalone_run_pipeline_without_persisted_run_preserves_deferred_ranking_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_control_plane_db(tmp_path, monkeypatch)
    job = _base_job()
    profile = _base_profile()
    config = _base_config()
    scorer = MagicMock(
        return_value=[
            {
                "job_url": job["job_url"],
                "ai_score": 0.91,
                "fit_label": "strong",
                "score_reasoning": "Grounded SQL + Python match.",
                "matched_strengths": ["SQL", "Python"],
                "key_risks": [],
            }
        ]
    )

    result = _run_ranking_only(
        run_id="run-standalone-no-row",
        job=copy.deepcopy(job),
        profile=copy.deepcopy(profile),
        config=copy.deepcopy(config),
        mock_ai_scoring=scorer,
        defer_reuse_publication=False,
    )

    assert result["ranking_reuse_publication_status"] == "deferred"
    assert len(result["_deferred_reusable_stage_entries"]) == 1
