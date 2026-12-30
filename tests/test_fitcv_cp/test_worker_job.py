"""
@meta
type: test
scope: unit
domain: run_orchestration
covers:
  - worker job behavior in the control plane
excludes:
  - live queue workers
tags:
  - fast
  - ci-safe
"""

from unittest.mock import MagicMock, patch
import ast
import datetime
import hashlib
import json
import os
from copy import deepcopy
from pathlib import Path
from typing import Any
from fitcv.cv_generator import build_render_proof_identity
from fitcv_cp.backend_runtime import BackendRuntime, set_backend_runtime
from fitcv_cp import sqlite_store
from fitcv_cp.worker_job import _stage_handoff_failure, execute_pipeline_run
from fitcv_cp.models import PipelineRun, RunEvent, RunStatus
import pytest

@pytest.fixture(autouse=True)
def _force_sqlite_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    set_backend_runtime(None)
    database_path = tmp_path / "fitcv-cp.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(database_path))
    sqlite_store.initialize_control_plane_database(
        database_path,
        tmp_path / "missing-candidate-profile.yaml",
    )
    yield
    set_backend_runtime(None)


def test_load_requirement_resolutions_reads_current_profile_projection() -> None:
    from fitcv_cp import worker_job

    run = MagicMock(run_id="run-1")
    profile = {"candidate_profile_id": "candidate-1", "revision": "7"}
    rows = [{
        "resolution_id": "resolution-1",
        "candidate_profile_id": "candidate-1",
        "candidate_profile_revision": "7",
        "source_profile_fingerprint": "projection-1",
        "resolution_key": "required_skill:sql",
        "requirement_instance_id": "required_skill:sql",
        "resolution_action": "RESOLVE_WITH_ANSWER",
        "resolution_payload": {"answer_text": "4 years production SQL"},
    }]

    with patch.object(
        worker_job,
        "build_evidence_projection",
        return_value={"fingerprint": "projection-1"},
    ), patch.object(
        worker_job,
        "list_requirement_resolutions",
        return_value=rows,
    ) as list_resolutions:
        assert worker_job._load_requirement_resolutions(run, profile) == rows

    list_resolutions.assert_called_once_with(
        candidate_profile_id="candidate-1",
        candidate_profile_revision="7",
        source_profile_fingerprint="projection-1",
    )


def test_load_requirement_resolutions_ignores_stale_and_malformed_rows() -> None:
    from fitcv_cp import worker_job

    run = MagicMock(run_id="run-identity")
    profile = {"candidate_profile_id": "candidate-1", "revision": "7"}
    rows = [
        {
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "source_profile_fingerprint": "projection-1",
            "resolution_key": "required_skill:sql",
            "requirement_instance_id": "required_skill:sql",
            "resolution_action": "CONFIRM_OMIT",
            "resolution_payload": {},
        },
        {
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "6",
            "source_profile_fingerprint": "projection-1",
            "resolution_key": "required_skill:sql",
            "requirement_instance_id": "required_skill:sql",
            "resolution_action": "CONFIRM_OMIT",
            "resolution_payload": {},
        },
        {
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "source_profile_fingerprint": "projection-1",
            "resolution_key": "required_skill:python",
            "requirement_instance_id": "required_skill:python",
            "resolution_action": "UNKNOWN",
            "resolution_payload": {},
        },
        {
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "source_profile_fingerprint": "projection-1",
            "resolution_key": "required_skill:go",
            "requirement_instance_id": "required_skill:go",
            "resolution_action": "OVERRIDE_BLOCK",
            "resolution_payload": "malformed",
        },
    ]

    with patch.object(worker_job, "build_evidence_projection", return_value={"fingerprint": "projection-1"}), \
         patch.object(worker_job, "list_requirement_resolutions", return_value=rows):
        loaded = worker_job._load_requirement_resolutions(run, profile)

    assert len(loaded) == 1
    assert loaded[0]["resolution_action"] == "CONFIRM_OMIT"


def test_worker_resolution_functions_keep_lookup_in_loader() -> None:
    tree = ast.parse(Path("src/fitcv_cp/worker_job.py").read_text(encoding="utf-8"))
    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name in {"_load_requirement_resolutions", "_persist_resolution_reanalysis"}
    }

    loader_calls = {
        node.func.id
        for node in ast.walk(functions["_load_requirement_resolutions"])
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
    }
    persistence_names = {
        node.id
        for node in ast.walk(functions["_persist_resolution_reanalysis"])
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
    }

    assert "list_requirement_resolutions" in loader_calls
    assert not persistence_names.intersection(
        {"profile", "candidate_profile_id", "candidate_profile_revision", "source_profile_fingerprint"}
    )


def test_central_synonym_sync_ingests_evidence_and_uses_shared_approve_transaction() -> None:
    from fitcv_cp import worker_job

    run = MagicMock(
        effective_settings_json=json.dumps(
            {"synonym_management": {"auto_accept_suggestions_enabled": True}}
        )
    )
    payload = {
        "proposals": [
            {
                "field": "skill",
                "alias": "gcp",
                "canonical": "google cloud",
                "evidence_summary": {"occurrence_count": 2},
                "conflict_summary": {"has_conflict": False},
            }
        ]
    }

    with patch(
        "fitcv_cp.worker_job.ingest_synonym_suggestions",
        return_value={"suggestion_ids": ["suggestion-1"]},
    ) as ingest_mock, patch(
        "fitcv_cp.worker_job.preflight_synonym_suggestion_automation",
        return_value={"safe_ids": ["suggestion-1"], "skipped": []},
    ), patch(
        "fitcv_cp.worker_job.record_synonym_automation_checkpoint",
    ), patch(
        "fitcv_cp.worker_job.update_run_checkpoint",
    ), patch(
        "fitcv_cp.worker_job.apply_synonym_suggestion_action",
        return_value={"approved": 1},
    ) as approve_mock:
        worker_job._sync_central_synonym_suggestions(
            run_id="run-1", run_record=run, payload=payload
        )

    assert ingest_mock.call_args.args[0] == [
        {
            "synonym_type": "skills",
            "alias": "gcp",
            "canonical": "google cloud",
            "run_id": "run-1",
            "confidence": None,
            "candidate_canonicals": [],
            "evidence_note": None,
            "evidence": {
                "evidence_summary": {"occurrence_count": 2},
                "conflict_summary": {"has_conflict": False},
            },
        }
    ]
    approve_mock.assert_called_once()
    assert approve_mock.call_args.args[0] == ["suggestion-1"]
    assert approve_mock.call_args.kwargs["automation"] is True


def test_central_synonym_sync_batches_mixed_types_before_approval() -> None:
    from fitcv_cp import worker_job

    run = MagicMock(
        effective_settings_json=json.dumps(
            {"synonym_management": {"auto_accept_suggestions_enabled": True}}
        )
    )
    payload = {
        "proposals": [
            {"field": "skill", "alias": "gcp", "canonical": "google cloud"},
            {"field": "domain", "alias": "fintech", "canonical": "financial technology"},
        ]
    }

    with patch(
        "fitcv_cp.worker_job.ingest_synonym_suggestions",
        side_effect=lambda suggestions: {
            "suggestion_ids": [suggestions[0]["synonym_type"]]
        },
    ) as ingest_mock, patch(
        "fitcv_cp.worker_job.preflight_synonym_suggestion_automation",
        side_effect=lambda ids: {"safe_ids": ids, "skipped": []},
    ), patch(
        "fitcv_cp.worker_job.record_synonym_automation_checkpoint",
    ), patch(
        "fitcv_cp.worker_job.update_run_checkpoint",
    ), patch(
        "fitcv_cp.worker_job.apply_synonym_suggestion_action",
        return_value={"approved": 1},
    ) as approve_mock:
        worker_job._sync_central_synonym_suggestions(
            run_id="run-1", run_record=run, payload=payload
        )

    assert [call.args[0][0]["synonym_type"] for call in ingest_mock.call_args_list] == [
        "skills",
        "domain",
    ]
    assert [call.args[0] for call in approve_mock.call_args_list] == [
        ["skills"],
        ["domain"],
    ]


def test_central_synonym_sync_ignores_stale_auto_accept_transition() -> None:
    from fitcv_cp import worker_job

    run = MagicMock(
        effective_settings_json=json.dumps(
            {"synonym_management": {"auto_accept_suggestions_enabled": True}}
        )
    )
    payload = {
        "proposals": [
            {"field": "skill", "alias": "gcp", "canonical": "google cloud"},
        ]
    }
    sqlite_store.insert_run(
        PipelineRun(
            run_id="run-stale-auto-accept",
            status=RunStatus.RUNNING,
            triggered_by="tester",
            trigger_source="test",
            jobs_path="jobs.json",
            config_path=".env.yaml",
            created_at=datetime.datetime.now(datetime.timezone.utc),
        )
    )
    real_ingest = sqlite_store.ingest_synonym_suggestions
    real_apply = sqlite_store.apply_synonym_suggestion_action

    def ingest_then_approve(suggestions: list[dict[str, object]]) -> dict[str, object]:
        result = real_ingest(suggestions)
        real_apply(
            list(result["actionable_suggestion_ids"]),
            action="approve",
            acted_by="concurrent-worker",
        )
        return result

    with patch(
        "fitcv_cp.worker_job.ingest_synonym_suggestions",
        side_effect=ingest_then_approve,
    ), patch(
        "fitcv_cp.worker_job.preflight_synonym_suggestion_automation",
        side_effect=lambda ids: {"safe_ids": ids, "skipped": []},
    ), patch(
        "fitcv_cp.worker_job.record_synonym_automation_checkpoint",
    ), patch(
        "fitcv_cp.worker_job.update_run_checkpoint",
    ), patch(
        "fitcv_cp.worker_job.apply_synonym_suggestion_action",
        side_effect=real_apply,
    ):
        worker_job._sync_central_synonym_suggestions(
            run_id="run-stale-auto-accept", run_record=run, payload=payload
        )

    suggestions = sqlite_store.query_synonym_suggestions(synonym_type="skills")
    assert suggestions["items"][0]["review_status"] == "approved"



@pytest.mark.parametrize(
    "workflow_mode",
    ["legacy", "production"],
)
@pytest.mark.parametrize("legacy_run", [False, True])
def test_execute_cv_regenerate_once_preserves_workflow_and_persists_stretch(
    workflow_mode: str,
    legacy_run: bool,
) -> None:
    from fitcv_cp.worker_job import execute_cv_regenerate_once
    from fitcv.ranking_contract import build_ranking_cv_handoff

    now = datetime.datetime.now(datetime.timezone.utc)
    effective_config = {"cv": {"workflow": {"mode": workflow_mode}}} if workflow_mode == "production" else {}
    ranking_handoff = build_ranking_cv_handoff(
        {
            "canonical_job_identity": "https://example.com/job-1",
            "job_qualifiers": {"title": "Role"},
            "baseline_rank": 1,
            "baseline_score": 0.8,
            "evidence_ids": ["evidence-1"],
            "confirmed_gaps": [],
            "confirmed_unknowns": [],
            "score_status": "valid",
            "disposition": "admitted",
            "retry_eligible": False,
        },
        candidate_profile_revision="v1",
        ranking_order_version="ranking_order_v1",
        ranking_policy_version="policy_v1",
        ranking_contract_version="ranking_score_contract_v1",
        source_provenance={"source": "test"},
    )
    if legacy_run:
        effective_config.setdefault("runtime_inputs", {})["replay_context"] = {
            "ranking_cv_handoffs_by_identity": {
                ranking_handoff["canonical_job_identity"]: ranking_handoff,
            },
        }
    run = PipelineRun(
        run_id="run-regen-1",
        status=RunStatus.AWAITING_CONTINUE,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps({"name": "Candidate"}),
        effective_settings_json=json.dumps(effective_config),
        checkpoint_payload_json=None,
        stage_transition_artifacts_json=(
            None if legacy_run else json.dumps(
                {
                    "artifacts": {
                        "stages": {
                            "ranking": {
                                "ranking_cv_handoff": {
                                    "status": "complete",
                                    "items": [ranking_handoff],
                                }
                            }
                        }
                    }
                },
                ensure_ascii=False,
            )
        ),
        cv_generation_debug_json=json.dumps(
            {
                "cv_generation_debug_records": [
                    {
                        "job_url": "https://example.com/job-1",
                        "status": "review_required",
                        "fit_classification": "stretch",
                        "markdown_full": "# Draft 1",
                    },
                    {
                        "job_url": "https://example.com/job-2",
                        "status": "review_required",
                        "markdown_full": "# Draft 2",
                    },
                ]
            },
            ensure_ascii=False,
        ),
    )
    analysis = {
        "status": "ready_for_generation",
        "fit_classification": "stretch",
        "job_url": "https://example.com/job-1",
        "gap_summary": {"summary": "Close fit"},
        "requirement_coverage": [{"requirement": "Python", "status": "covered"}],
    }
    pdf_bytes = b"%PDF-1.7\nprobe\n"
    generation = {
        "status": "review_required",
        "outcome": "review_required",
        "verdict": "REVISE",
        "revision_count": 3,
        "revision_budget": 3,
        "termination_reason": "budget_exhausted",
        "corrections": ["Clarify the supported project impact."],
        "fit_classification": "stretch",
        "markdown_final": "# Fresh generated CV",
        "structured_cv_final": {"name": "Candidate"},
        "cv_generation_input_fingerprint": "fresh-fingerprint",
        "cv_generation_reuse_status": "fresh_compute",
        "model": "model-1",
        "trace_id": "trace-1",
        "render_acceptance": {
            "render_status": "pass",
            "renderer_status": "rendered",
            "page_count": 1,
            "page_fit_status": "pass",
            "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
            "content_sha256": hashlib.sha256(b"# Fresh generated CV").hexdigest(),
            "template_sha256": "c" * 64,
            "render_config_fingerprint": "d" * 64,
            **build_render_proof_identity(
                {"name": "Candidate"}, effective_config
            ),
            "native_page_geometry": "A4",
            "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
        },
    }
    def generate_with_pdf(*_args, **kwargs):
        artifact_path = Path(kwargs["artifact_dir"], "attempt-001.pdf")
        artifact_path.write_bytes(pdf_bytes)
        generation["render_acceptance"]["artifact_pdf_path"] = str(artifact_path)
        return generation

    def regenerate_with_langgraph(**kwargs):
        artifact_path = Path(kwargs["artifact_dir"], "attempt-001.pdf")
        artifact_path.write_bytes(pdf_bytes)
        generation["render_acceptance"]["artifact_pdf_path"] = str(artifact_path)
        return analysis, generation

    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job.list_run_structured_jobs", return_value=[{
             "run_job_id": "run-job-1", "job_url": "https://example.com/job-1", "canonical_job_identity": "https://example.com/job-1", "title": "Role"
         }]), \
         patch("fitcv_cp.worker_job.reserve_cv_regeneration", return_value={
             "version_id": "cv-new", "generation_status": "pending", "idempotent_replay": False
         }) as reserve_version, \
         patch("fitcv_cp.worker_job.update_cv_version", return_value={
             "generation_status": "review_required", "content_checksum": "checksum-1"
         }) as update_version, \
         patch("fitcv_cp.worker_job.insert_cv_evaluation_row") as insert_evaluation, \
         patch("fitcv_cp.worker_job.update_cv_evaluation") as update_evaluation, \
         patch("fitcv_cp.worker_job.insert_cv_review_event") as insert_review, \
         patch("fitcv_cp.worker_job._run_langgraph_regeneration", side_effect=regenerate_with_langgraph) as regenerate_cv, \
         patch("fitcv_cp.worker_job.append_event") as mock_append:
        execute_cv_regenerate_once(
            run_id="run-regen-1",
            job_url="https://example.com/job-1",
            actor="operator",
            note="retry",
            idempotency_key="idem-1",
        )

    reserve_version.assert_called_once()
    regenerate_cv.assert_called_once()
    assert regenerate_cv.call_args.kwargs["ranking_cv_handoff"] == ranking_handoff
    artifact_dir = Path(regenerate_cv.call_args.kwargs["artifact_dir"])
    assert artifact_dir.parts[-3:] == ("live_run_run-regen-1", "cv", "run-job-1")
    assert update_version.call_args_list[-1].kwargs["generation_status"] == "review_required"
    assert update_version.call_args_list[-1].kwargs["content"] == b"# Fresh generated CV"
    persisted_evidence = update_version.call_args_list[-1].kwargs["metadata"]["quality_warnings_json"]
    assert persisted_evidence["evidence_state"] == "passed"
    assert persisted_evidence["artifact_version_id"] == "cv-new"
    assert persisted_evidence["termination_context"] == {
        "reason": "budget_exhausted",
        "verdict": "REVISE",
        "rounds_completed": 3,
        "revision_count": 3,
        "max_rounds": 3,
        "revision_budget": 3,
    }
    assert update_version.call_args_list[-1].kwargs["metadata"]["pdf_status"] == "generated"
    assert update_version.call_args_list[-1].kwargs["metadata"]["submission_clearance"] == "blocked"
    assert insert_evaluation.call_args.kwargs["row"]["status"] == "pending"
    assert update_evaluation.call_args.kwargs["status"] == "succeeded"
    assert update_evaluation.call_args.kwargs["fit_classification"] == "stretch"
    assert insert_review.call_args.kwargs["row"]["to_state"] == "stretch"
    stages = [call.args[0].stage for call in mock_append.call_args_list]
    assert stages == ["cv_regenerate_once_started", "cv_regenerate_once_succeeded"]


@pytest.mark.parametrize("force_regenerate", [True, False])
def test_langgraph_regeneration_reuses_validated_ranking_handoff(force_regenerate: bool) -> None:
    from fitcv.ranking_contract import build_ranking_cv_handoff
    from fitcv_cp.worker_job import _run_langgraph_regeneration

    handoff = build_ranking_cv_handoff(
        {
            "canonical_job_identity": "https://example.com/job-1",
            "job_qualifiers": {"title": "Role"},
            "baseline_rank": 1,
            "ai_score": 0.8,
            "evidence_ids": ["evidence-1"],
            "confirmed_gaps": [],
            "confirmed_unknowns": [],
            "score_status": "valid",
            "disposition": "admitted",
            "retry_eligible": False,
        },
        candidate_profile_revision="v1",
        ranking_order_version="ranking_order_v1",
        ranking_policy_version="policy_v1",
        ranking_contract_version="ranking_score_contract_v1",
        source_provenance={"source": "ranking"},
    )
    prepared = {
        "job_snapshot": {"job_url": "https://example.com/job-1"},
        "ranking_cv_handoff": handoff,
        "fit_classification": "stretch",
        "evidence_used": [{"evidence_id": "evidence-1"}],
        "evidence_selection_summary": {"selected_evidence_count": 1},
        "analysis_input_summary": {"requirement_count": 1},
        "gap_summary": {"confirmed_gaps": []},
    }
    captured: dict[str, Any] = {}

    def prepare(rows, _profile, config):
        assert config["_embedding_credential_store_only"] is True
        captured["ranked_job"] = rows[0]
        return [prepared], []

    with patch("fitcv.pipeline._build_direct_cv_generation_inputs", side_effect=prepare), \
         patch("fitcv.pipeline.run_cv_workflow", return_value={"status": "completed"}) as run_workflow, \
         patch("fitcv.pipeline._adapt_cv_workflow_result", return_value={"status": "review_required"}):
        analysis, generation = _run_langgraph_regeneration(
            run_job_id="run-job-1",
            target_record={
                "job_url": "https://example.com/job-1",
                "fit_classification": "stretch",
                "markdown_full": "# Previous draft",
            },
            job={"run_job_id": "run-job-1", "job_url": "https://example.com/job-1"},
            profile={"revision": "v1"},
            config={"cv": {"workflow": {"mode": "production"}}},
            ranking_cv_handoff=handoff,
            artifact_dir=Path("artifacts/run/cv/run-job-1"),
            force_regenerate=force_regenerate,
        )

    assert captured["ranked_job"]["baseline_rank"] == 1
    assert captured["ranked_job"]["baseline_fit"] == 0.8
    assert captured["ranked_job"]["baseline_fit_label"] == "stretch"
    assert captured["ranked_job"]["candidate_profile_revision"] == "v1"
    assert analysis["run_job_id"] == "run-job-1"
    assert generation["status"] == "review_required"
    run_workflow.assert_called_once()
    assert run_workflow.call_args.kwargs["selected_evidence"] == prepared["evidence_used"]
    assert run_workflow.call_args.kwargs["force_regenerate"] is force_regenerate


def test_langgraph_regeneration_rejects_mismatched_run_job_identity() -> None:
    from fitcv.ranking_contract import build_ranking_cv_handoff
    from fitcv_cp.worker_job import _run_langgraph_regeneration

    handoff = build_ranking_cv_handoff(
        {
            "canonical_job_identity": "https://example.com/job-1",
            "job_qualifiers": {"title": "Role"},
            "baseline_rank": 1,
            "ai_score": 0.8,
            "score_status": "valid",
            "disposition": "admitted",
            "retry_eligible": False,
            "evidence_ids": [],
        },
        candidate_profile_revision="profile-v1",
        ranking_order_version="ranking-order-v1",
        ranking_policy_version="policy-v1",
        ranking_contract_version="ranking-score-v1",
        source_provenance={"source": "ranking"},
    )

    with pytest.raises(ValueError, match="ranking_handoff_run_job_identity_conflict"), \
         patch("fitcv.pipeline._build_direct_cv_generation_inputs") as prepare, \
         patch("fitcv.pipeline._run_cv_workflow_generation") as run_workflow:
        _run_langgraph_regeneration(
            run_job_id="run-job-actual",
            target_record={
                "run_job_id": "run-job-expected",
                "job_url": "https://example.com/job-1",
            },
            job={"run_job_id": "run-job-actual", "job_url": "https://example.com/job-1"},
            profile={"revision": "profile-v1"},
            config={"cv": {"workflow": {"mode": "production"}}},
            ranking_cv_handoff=handoff,
            artifact_dir=Path("artifacts/run/cv/run-job-actual"),
        )

    prepare.assert_not_called()
    run_workflow.assert_not_called()


def test_execute_cv_regenerate_once_fails_closed_when_fit_classification_is_missing() -> None:
    from fitcv_cp.worker_job import execute_cv_regenerate_once

    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="run-regen-missing-fit",
        status=RunStatus.AWAITING_CONTINUE,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps({"name": "Candidate"}),
        effective_settings_json="{}",
        cv_generation_debug_json=json.dumps(
            {
                "cv_generation_debug_records": [
                    {
                        "job_url": "https://example.com/job-1",
                        "status": "review_required",
                        "markdown_full": "# Draft 1",
                    }
                ]
            },
            ensure_ascii=False,
        ),
    )
    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job.list_run_structured_jobs", return_value=[{
             "run_job_id": "run-job-1", "job_url": "https://example.com/job-1", "title": "Role"
         }]), \
         patch("fitcv_cp.worker_job.reserve_cv_regeneration", return_value={
             "version_id": "cv-missing-fit", "generation_status": "pending", "idempotent_replay": False
         }), \
         patch("fitcv_cp.worker_job.update_cv_version", return_value={}) as update_version, \
         patch("fitcv_cp.worker_job.insert_cv_evaluation_row"), \
         patch("fitcv_cp.worker_job.update_cv_evaluation") as update_evaluation, \
         patch("fitcv_cp.worker_job._run_langgraph_regeneration", return_value=(
             {"status": "ready_for_generation"},
             {"status": "review_required", "markdown_final": "# Fresh generated CV"},
         )), \
         patch("fitcv_cp.worker_job.append_event"):
        with pytest.raises(ValueError, match="fit_classification_missing"):
            execute_cv_regenerate_once(
                run_id="run-regen-missing-fit",
                job_url="https://example.com/job-1",
                actor="operator",
                note="retry",
            )

    assert update_evaluation.call_args.kwargs["status"] == "failed"
    assert update_evaluation.call_args.kwargs["error_message"] == "fit_classification_missing"
    assert update_version.call_args_list[-1].kwargs["generation_status"] == "generation_failed"


def test_requirement_resolution_refresh_loads_answer_and_closes_review_queue() -> None:
    from fitcv_cp import worker_job
    from fitcv_cp.app import _build_hitl_review_queue

    now = datetime.datetime.now(datetime.timezone.utc)
    job_url = "https://example.com/job-sql"
    run = PipelineRun(
        run_id="run-resolution-refresh",
        status=RunStatus.AWAITING_CONTINUE,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps(
            {
                "candidate_profile_id": "candidate-1",
                "revision": "7",
                "schema_version": "candidate-profile.v2",
            }
        ),
        effective_settings_json="{}",
        cv_generation_debug_json=json.dumps(
            {
                "debug_records": [
                    {
                        "job_url": job_url,
                        "status": "review_required",
                        "review_item_id": "review-sql-1",
                        "candidate_profile_id": "candidate-1",
                        "candidate_profile_revision": "7",
                        "source_profile_fingerprint": "projection-1",
                        "uncertainties": [
                            {
                                "uncertainty_id": "uncertainty-sql-1",
                                "requirement_instance_id": "required_skill:sql",
                                "resolution_key": "required_skill:sql",
                                "candidate_profile_id": "candidate-1",
                                "candidate_profile_revision": "7",
                                "source_profile_fingerprint": "projection-1",
                            }
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        ),
    )
    sqlite_store.save_requirement_resolution(
        {
            "candidate_profile_id": "candidate-1",
            "candidate_profile_revision": "7",
            "source_profile_fingerprint": "projection-1",
            "resolution_key": "required_skill:sql",
            "requirement_instance_id": "required_skill:sql",
            "resolution_action": "RESOLVE_WITH_ANSWER",
            "resolution_payload": {"answer_text": "4 years production SQL"},
            "actor": "operator",
        }
    )
    analysis = {
        "status": "ready_for_generation",
        "fit_classification": "stretch",
        "job_url": job_url,
        "analysis_input_fingerprint": "analysis-resolution-1",
        "analysis_input_components": {"resolution_id": "resolution-1"},
        "requirement_coverage": [
            {
                "requirement": "3 years production SQL",
                "selected_support": "verified",
                "supporting_evidence_ids": ["resolution-1"],
            }
        ],
        "uncertainties": [],
        "evidence_payload": [{"evidence_id": "resolution-1", "text": "4 years production SQL"}],
        "evidence_used": ["resolution-1"],
    }
    generation = {
        "status": "accepted",
        "fit_classification": "stretch",
        "markdown_final": "# Truthful CV",
        "structured_cv_final": {"skills": ["SQL"]},
        "cv_generation_input_fingerprint": "generation-resolution-1",
        "cv_generation_reuse_status": "fresh_compute",
        "model": "model-1",
    }
    reserve_results = iter(
        [
            {"version_id": "cv-resolution-1", "generation_status": "pending", "idempotent_replay": False},
            {"version_id": "cv-resolution-1", "generation_status": "generated", "idempotent_replay": True},
        ]
    )
    with patch.object(worker_job, "get_run", return_value=run), \
         patch.object(worker_job, "build_evidence_projection", return_value={"fingerprint": "projection-1"}), \
         patch.object(worker_job, "list_run_structured_jobs", return_value=[{
             "run_job_id": "run-job-sql", "job_url": job_url, "title": "SQL Engineer"
         }]), \
         patch.object(worker_job, "reserve_cv_regeneration", side_effect=lambda *_args, **_kwargs: next(reserve_results)), \
         patch.object(worker_job, "update_cv_version", return_value={
             "generation_status": "generated", "content_checksum": "checksum-resolution-1"
         }), \
         patch.object(worker_job, "insert_cv_evaluation_row"), \
         patch.object(worker_job, "update_cv_evaluation"), \
         patch.object(worker_job, "insert_cv_review_event"), \
         patch.object(worker_job, "_run_langgraph_regeneration", return_value=(analysis, generation)) as regenerate_cv, \
         patch.object(worker_job, "update_run_cv_generation_debug") as update_debug, \
         patch.object(worker_job, "append_event"):
        worker_job.execute_cv_regenerate_once(
            run_id=run.run_id,
            job_url=job_url,
            actor="operator",
            idempotency_key="requirement-resolution:resolution-1",
            action_id="resolution-1",
        )
        worker_job.execute_cv_regenerate_once(
            run_id=run.run_id,
            job_url=job_url,
            actor="operator",
            idempotency_key="requirement-resolution:resolution-1",
            action_id="resolution-1",
        )

    regenerate_cv.assert_called_once()
    generated_resolutions = regenerate_cv.call_args.kwargs["config"]["_requirement_resolutions"]
    assert len(generated_resolutions) == 1
    assert {
        key: generated_resolutions[0][key]
        for key in (
            "candidate_profile_id",
            "candidate_profile_revision",
            "source_profile_fingerprint",
            "resolution_key",
            "requirement_instance_id",
            "resolution_action",
            "resolution_payload",
        )
    } == {
        "candidate_profile_id": "candidate-1",
        "candidate_profile_revision": "7",
        "source_profile_fingerprint": "projection-1",
        "resolution_key": "required_skill:sql",
        "requirement_instance_id": "required_skill:sql",
        "resolution_action": "RESOLVE_WITH_ANSWER",
        "resolution_payload": {"answer_text": "4 years production SQL"},
    }
    assert update_debug.call_count == 1
    refreshed_payload = json.loads(update_debug.call_args.args[1])
    refreshed_record = refreshed_payload["debug_records"][0]
    assert refreshed_record["status"] == "review_required"
    assert refreshed_record["review_item_id"] == "review-sql-1"
    assert refreshed_record["uncertainties"][0]["resolution_status"] == "resolved"
    run.cv_generation_debug_json = json.dumps(refreshed_payload)
    queue = _build_hitl_review_queue(run)
    assert queue["pending_count"] == 0


def test_requirement_resolution_refresh_failure_keeps_review_queue_open() -> None:
    from fitcv_cp import worker_job

    now = datetime.datetime.now(datetime.timezone.utc)
    job_url = "https://example.com/job-failure"
    run = PipelineRun(
        run_id="run-resolution-failure",
        status=RunStatus.AWAITING_CONTINUE,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps(
            {"candidate_profile_id": "candidate-1", "revision": "7"}
        ),
        effective_settings_json="{}",
        cv_generation_debug_json=json.dumps(
            {
                "debug_records": [
                    {
                        "job_url": job_url,
                        "status": "review_required",
                        "review_item_id": "review-failure-1",
                        "uncertainties": [
                            {"uncertainty_id": "uncertainty-failure-1"}
                        ],
                    }
                ]
            }
        ),
    )
    update_versions: list[tuple[str, dict[str, object]]] = []

    with patch.object(worker_job, "get_run", return_value=run), \
         patch.object(worker_job, "build_evidence_projection", return_value={"fingerprint": "projection-1"}), \
         patch.object(worker_job, "list_requirement_resolutions", return_value=[]), \
         patch.object(worker_job, "list_run_structured_jobs", return_value=[{
             "run_job_id": "run-job-failure", "job_url": job_url, "title": "SQL Engineer"
         }]), \
         patch.object(worker_job, "reserve_cv_regeneration", return_value={
             "version_id": "cv-resolution-failure", "generation_status": "pending", "idempotent_replay": False
         }), \
         patch.object(worker_job, "update_cv_version", side_effect=lambda version_id, **kwargs: (
             update_versions.append((version_id, kwargs))
             or {"generation_status": kwargs.get("generation_status")}
         )), \
         patch.object(worker_job, "insert_cv_evaluation_row"), \
         patch.object(worker_job, "update_cv_evaluation"), \
         patch.object(worker_job, "_run_langgraph_regeneration", side_effect=ValueError("malformed resolution")), \
         patch.object(worker_job, "update_run_cv_generation_debug") as update_debug, \
         patch.object(worker_job, "append_event") as append_event:
        with pytest.raises(ValueError, match="malformed resolution"):
            worker_job.execute_cv_regenerate_once(
                run_id=run.run_id,
                job_url=job_url,
                actor="operator",
                idempotency_key="requirement-resolution:resolution-failure",
                action_id="resolution-failure",
            )

    assert [item[1]["generation_status"] for item in update_versions] == ["running", "generation_failed"]
    update_debug.assert_not_called()
    assert json.loads(run.cv_generation_debug_json)["debug_records"][0]["status"] == "review_required"
    assert [call.args[0].stage for call in append_event.call_args_list] == [
        "cv_regenerate_once_started",
        "cv_regenerate_once_failed",
    ]


def test_persist_resolution_reanalysis_keeps_resolved_review_row() -> None:
    from fitcv_cp import worker_job

    job_url = "https://example.com/job-resolved"
    run = MagicMock(
        cv_generation_debug_json=json.dumps(
            {
                "debug_records": [
                    {
                        "job_url": job_url,
                        "status": "review_required",
                        "review_item_id": "review-resolved-1",
                        "uncertainties": [
                            {
                                "uncertainty_id": "uncertainty-1",
                                "resolution_key": "required_skill:python",
                                "resolution_action": "RESOLVE_WITH_ANSWER",
                                "resolution_status": "resolved",
                            }
                        ],
                    }
                ]
            }
        )
    )
    with patch.object(worker_job, "get_run", return_value=run), \
         patch.object(worker_job, "update_run_cv_generation_debug") as update_debug:
        worker_job._persist_resolution_reanalysis(
            run_id="run-resolved",
            job_url=job_url,
            analysis={"uncertainties": []},
            generation={"status": "generated"},
            resolution_job_id="requirement-resolution:1",
        )

    payload = json.loads(update_debug.call_args.args[1])
    record = payload["debug_records"][0]
    assert record["status"] == "review_required"
    assert record["uncertainties"][0]["resolution_status"] == "resolved"


def test_execute_cv_regenerate_once_emits_failed_event_for_missing_record() -> None:
    from fitcv_cp.worker_job import execute_cv_regenerate_once

    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="run-regen-2",
        status=RunStatus.AWAITING_CONTINUE,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        cv_generation_debug_json=json.dumps({"cv_generation_debug_records": []}, ensure_ascii=False),
    )
    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job._get_bq", return_value=MagicMock()), \
         patch("fitcv_cp.worker_job.append_event") as mock_append:
        with pytest.raises(ValueError):
            execute_cv_regenerate_once(
                run_id="run-regen-2",
                job_url="https://example.com/job-404",
                actor="operator",
                note=None,
            )
    stages = [call.args[0].stage for call in mock_append.call_args_list]
    assert stages == ["cv_regenerate_once_started", "cv_regenerate_once_failed"]


def test_execute_cv_regenerate_once_emits_failed_event_for_invalid_json_payload() -> None:
    from fitcv_cp.worker_job import execute_cv_regenerate_once

    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="run-regen-3",
        status=RunStatus.AWAITING_CONTINUE,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        cv_generation_debug_json="{invalid-json",
    )
    with (
        patch("fitcv_cp.worker_job.get_run", return_value=run),
        patch("fitcv_cp.worker_job._get_bq", return_value=MagicMock()),
        patch("fitcv_cp.worker_job.append_event") as mock_append,
    ):
        with pytest.raises(ValueError):
            execute_cv_regenerate_once(
                run_id="run-regen-3",
                job_url="https://example.com/job-1",
                actor="operator",
                note=None,
            )
    stages = [call.args[0].stage for call in mock_append.call_args_list]
    assert stages == ["cv_regenerate_once_started", "cv_regenerate_once_failed"]


@pytest.mark.parametrize(
    ("fit_classification", "generation_status", "has_content", "expected"),
    [
        ("strong", "generated", True, "approved"),
        ("stretch", "review_required", True, "stretch"),
        ("strong", "review_required", True, "manual_required"),
        ("skip", "validation_failed", False, "none"),
        (None, "generation_failed", False, "none"),
    ],
)
def test_cv_review_state_uses_structured_fit_only(
    fit_classification: str | None,
    generation_status: str,
    has_content: bool,
    expected: str,
) -> None:
    from fitcv_cp.worker_job import _cv_review_state

    assert _cv_review_state(
        fit_classification=fit_classification,
        generation_status=generation_status,
        has_content=has_content,
    ) == expected


def test_execute_cv_regenerate_once_persists_provider_failure() -> None:
    from fitcv_cp.worker_job import execute_cv_regenerate_once

    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="run-regen-failed",
        status=RunStatus.AWAITING_CONTINUE,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps({"name": "Candidate"}),
        effective_settings_json="{}",
        cv_generation_debug_json=json.dumps({
            "debug_records": [{"job_url": "https://example.com/job-1", "status": "review_required"}]
        }),
    )
    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job.list_run_structured_jobs", return_value=[{
             "run_job_id": "run-job-1", "job_url": "https://example.com/job-1", "title": "Role"
         }]), \
         patch("fitcv_cp.worker_job.reserve_cv_regeneration", return_value={
             "version_id": "cv-failed", "generation_status": "pending", "idempotent_replay": False
         }), \
         patch("fitcv_cp.worker_job.update_cv_version", return_value={}) as update_version, \
         patch("fitcv_cp.worker_job.insert_cv_evaluation_row"), \
         patch("fitcv_cp.worker_job.update_cv_evaluation") as update_evaluation, \
         patch("fitcv_cp.worker_job._run_langgraph_regeneration", side_effect=RuntimeError("provider down")), \
         patch("fitcv_cp.worker_job.append_event"):
        with pytest.raises(RuntimeError, match="provider down"):
            execute_cv_regenerate_once(run_id="run-regen-failed", job_url="https://example.com/job-1")

    assert update_evaluation.call_args_list[-1].kwargs["status"] == "failed"
    assert update_version.call_args_list[-1].kwargs["generation_status"] == "generation_failed"


def test_worker_synonym_policy_defaults_when_effective_settings_json_invalid() -> None:
    from fitcv_cp.worker_job import _auto_accept_ai_action_enabled_from_run_record

    run_record = MagicMock(effective_settings_json="{invalid-json")
    assert _auto_accept_ai_action_enabled_from_run_record(run_record) is True

def test_builtin_synonym_triage_runtime_uses_shared_snapshot() -> None:
    from fitcv_cp.worker_job import _builtin_synonym_triage_runtime

    runtime = _builtin_synonym_triage_runtime()

    assert runtime["provider"] == "fitcv_builtin"
    assert runtime["model"] == "synonym_triage_v1"
    assert runtime["wire_api"] == "builtin"
    assert runtime["api_key_available"] is False


def test_worker_marks_succeeded_on_success():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1", "total_jobs": 5, "passed_filter": 3, "ranked": 2, "cvs_generated": 1
    }) as mock_run_pipeline, patch("fitcv_cp.worker_job.list_run_job_ids_for_run", return_value=["rj-1", "rj-2"]), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_status") as mock_update_status, \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json",
                             config_path=".env.yaml")
    statuses = [call.args[1].value for call in mock_update_status.call_args_list if len(call.args) >= 2]
    assert "running" in statuses
    assert mock_commit_transition.call_args.kwargs["status"] is RunStatus.SUCCEEDED
    assert mock_run_pipeline.call_args.kwargs["run_job_ids"] == ["rj-1", "rj-2"]


def test_worker_publishes_deferred_reuse_only_after_success_commit():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None, status=RunStatus.SUCCEEDED)
    mock_run.cancel_requested_at = None
    events: list[str] = []

    def commit_transition(_run_id: str, **_kwargs: object) -> dict[str, str]:
        events.append("commit")
        return {"persistence_status": "persisted"}

    summary = {
        "run_id": "r-reuse-publish",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
        "_deferred_reusable_stage_entries": [
            {"scope": "succeeded", "payload": {"ai_score": 0.9}}
        ],
    }
    with patch("fitcv_cp.worker_job.run_pipeline", return_value=summary), \
         patch("fitcv_cp.worker_job.list_run_job_ids_for_run", return_value=[]), \
         patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.update_run_status"), \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition", side_effect=commit_transition), \
         patch(
             "fitcv_cp.worker_job.store_reusable_stage_results",
             side_effect=lambda _entries: events.append("publish"),
         ) as store_reuse:
        execute_pipeline_run(
            run_id="r-reuse-publish",
            jobs_path="data/sample_jobs.json",
            config_path=".env.yaml",
        )

    store_reuse.assert_called_once_with([
        {"scope": "succeeded", "payload": {"ai_score": 0.9}}
    ])
    assert events == ["commit", "publish"]

def test_worker_persists_terminal_artifact_mirror_for_succeeded_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fitcv_cp.app as app_module

    repo_root = Path(__file__).resolve().parents[2]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "fitcv_cp.retry_settings.load_retry_settings",
        lambda: MagicMock(lease_seconds=60, error_detail_limit=2000),
    )
    monkeypatch.setattr("fitcv_cp.worker_job.persist_pipeline_snapshot", lambda *args, **kwargs: {})
    monkeypatch.setattr(app_module, "load_config", lambda *args, **kwargs: {})
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    now = datetime.datetime(2026, 5, 17, 16, 31, 28, tzinfo=datetime.timezone.utc)
    run_record = PipelineRun(
        run_id="r-mirror-1",
        status=RunStatus.SUCCEEDED,
        triggered_by="admin",
        trigger_source="ui",
        jobs_path="data/sample_jobs.json",
        config_path=str(repo_root / ".env.yaml"),
        created_at=now,
        started_at=now,
        finished_at=now,
        results_export_json=json.dumps({"results": [{"job_url": "https://example.com/1"}]}, ensure_ascii=False),
        cv_generation_debug_json=json.dumps({"debug_records": [], "cv_generation_trace": {"trace_status": "completed"}}, ensure_ascii=False),
        stage_transition_artifacts_json=json.dumps({"status": "succeeded", "artifacts": {}}, ensure_ascii=False),
        settings_used_json=json.dumps({"effective_settings": {}}, ensure_ascii=False),
        mapping_suggestions_json=json.dumps({"suggestions": []}, ensure_ascii=False),
        synonym_proposals_json=json.dumps({"proposals": []}, ensure_ascii=False),
        effective_settings_json=json.dumps({}, ensure_ascii=False),
    )
    run_record.cancel_requested_at = None
    events = [
        RunEvent(
            run_id="r-mirror-1",
            event_id="e1",
            stage="pipeline_complete",
            level="info",
            message="done",
            created_at=now,
            payload_json=None,
        )
    ]
    def _run_once() -> None:
        with patch("fitcv_cp.worker_job.run_pipeline", return_value={"run_id": "r-mirror-1", "total_jobs": 1, "passed_filter": 1, "ranked": 1, "cvs_generated": 1}), \
            patch("fitcv_cp.worker_job.resolve_backend_runtime", return_value=BackendRuntime(backend_type="sqlite",  sqlite_path="data/fitcv_cp.sqlite3")), \
            patch("fitcv_cp.worker_job._get_bq", return_value=client), \
            patch("fitcv_cp.worker_job.get_run", return_value=run_record), \
            patch("fitcv_cp.run_artifact_mirror.get_run", return_value=run_record), \
            patch("fitcv_cp.run_artifact_mirror.get_all_run_events", return_value=events), \
            patch("fitcv_cp.worker_job.update_run_results_export"), \
            patch("fitcv_cp.worker_job.update_run_cv_generation_debug"), \
            patch("fitcv_cp.worker_job.update_run_stage_transition_artifacts"), \
            patch("fitcv_cp.worker_job.update_run_settings_used"), \
            patch("fitcv_cp.worker_job.update_run_effective_settings"), \
            patch("fitcv_cp.worker_job.update_run_mapping_suggestions"), \
            patch("fitcv_cp.worker_job.update_run_synonym_proposals"), \
            patch("fitcv_cp.worker_job.commit_run_lifecycle_transition", return_value={"persistence_status": "persisted"}):
            execute_pipeline_run(
                run_id="r-mirror-1",
                jobs_path="data/sample_jobs.json",
                config_path=str(repo_root / ".env.yaml"),
            )

    _run_once()

    mirror_dir = tmp_path / "artifacts" / "live_run_r-mirror-1"
    assert mirror_dir.is_dir()
    assert (mirror_dir / "run.json").is_file()
    assert (mirror_dir / "events.json").is_file()
    assert (mirror_dir / "export.json").is_file()
    assert (mirror_dir / "cv-debug.json").is_file()
    assert (mirror_dir / "stage-artifacts.json").is_file()

    # Idempotent overwrite check: running again should keep mirror writable and valid.
    _run_once()
    payload = json.loads((mirror_dir / "run.json").read_text(encoding="utf-8"))
    assert payload["run_id"] == "r-mirror-1"


def test_worker_uses_local_runtime_without_remote_client_bootstrap():
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    with patch(
        "fitcv_cp.worker_job.resolve_backend_runtime",
        return_value=BackendRuntime(
            backend_type="sqlite",
            project = "local",
            dataset = "fitcv",
            sqlite_path=os.environ["FITCV_CP_SQLITE_PATH"],
        ),
    ), patch(
        "fitcv_cp.worker_job._get_bq",
        side_effect=RuntimeError("should not build remote client in sqlite mode"),
    ), patch(
        "fitcv_cp.worker_job.get_run",
        return_value=mock_run,
    ), patch(
        "fitcv_cp.worker_job.resolve_candidate_profile_path",
        return_value=Path("missing-profile.yaml"),
    ), patch(
        "fitcv_cp.worker_job.startup_control_plane_database",
    ) as ensure_database, patch(
        "fitcv_cp.worker_job.run_pipeline",
        return_value={"run_id": "r1", "total_jobs": 0, "passed_filter": 0, "ranked": 0, "cvs_generated": 0},
    ):
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")
    ensure_database.assert_called_once()


def test_worker_results_export_keeps_ai_plane_payload_equivalent_across_backends() -> None:
    """@proves cv_system.backend-symmetry-ai-plane-equivalence"""
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.run_mode = "run_all"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    ai_plane_result = {
        "run_id": "r1",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
        "export_results": [
            {
                "job_url": "https://example.com/1",
                "pipeline_status": "ranked_with_cv",
                "deterministic_outcome": "accepted",
                "source_stage": "cv_generation",
                "stage_owned_subreason": "accepted",
                "cv": {"version_id": "v1", "ranking_fit_label": "strong"},
            }
        ],
        "cv_analysis_trace": {
            "trace_schema_version": "stage_execution_trace_run_v1",
            "trace_family": "stage_execution_trace",
            "records": [{"record_id": "https://example.com/1", "status": "ready_for_generation"}],
        },
        "cv_generation_trace": {
            "trace_schema_version": "stage_execution_trace_run_v1",
            "trace_family": "stage_execution_trace",
            "records": [{"record_id": "https://example.com/1", "status": "accepted"}],
        },
    }

    def _capture_results_export(backend_type: str) -> dict:
        client = MagicMock()
        client.query.return_value.result.return_value = iter([])
        with patch(
            "fitcv_cp.worker_job.resolve_backend_runtime",
            return_value=BackendRuntime(
                backend_type=backend_type,
                project = "local",
                dataset = "fitcv",
                sqlite_path=os.environ["FITCV_CP_SQLITE_PATH"] if backend_type == "sqlite" else None,
            ),
        ), patch("fitcv_cp.worker_job._get_bq", return_value=client), patch(
            "fitcv_cp.worker_job.get_run",
            return_value=mock_run,
        ), patch(
            "fitcv_cp.worker_job.resolve_candidate_profile_path",
            return_value=Path("missing-profile.yaml"),
        ), patch("fitcv_cp.worker_job.run_pipeline", return_value=ai_plane_result), patch(
            "fitcv_cp.worker_job.update_run_results_export"
        ) as mock_store_export:
            execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")
        return json.loads(mock_store_export.call_args.args[1])

    legacy_payload = _capture_results_export("legacy")
    sqlite_payload = _capture_results_export("sqlite")

    assert legacy_payload["data_plane"]["state_backend"] == sqlite_payload["data_plane"]["state_backend"]
    # Allowed backend-only diff set: persistence substrate metadata.
    legacy_normalized = deepcopy(legacy_payload)
    sqlite_normalized = deepcopy(sqlite_payload)
    legacy_normalized["data_plane"]["state_backend"] = "<backend>"
    sqlite_normalized["data_plane"]["state_backend"] = "<backend>"
    legacy_normalized["data_plane"]["artifact_backend"] = "<artifact_backend>"
    sqlite_normalized["data_plane"]["artifact_backend"] = "<artifact_backend>"
    legacy_normalized["finished_at"] = "<finished_at>"
    sqlite_normalized["finished_at"] = "<finished_at>"

    assert legacy_normalized == sqlite_normalized




def test_worker_persists_results_export_json_on_success():
    """@proves pipeline_performance.results-json-now-keeps-only-compact-job-ledger-fields-instead-of-repeating-full-job-snapshots-heavy-score-explanation-internals-and-full-cv-bodies-already-represented-elsewhere
    @proves trigger_run_management.run-results-export
    @proves inspection_debugging.results-ledger-inspection
    """
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.run_mode = "run_all"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 5,
        "passed_filter": 3,
        "ranked": 2,
        "cvs_generated": 1,
        "export_results": [{"job_url": "https://example.com/1", "pipeline_status": "ranked_with_cv"}],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_results_export") as mock_store_export:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json",
                             config_path=".env.yaml")

    mock_store_export.assert_called_once()
    stored_json = mock_store_export.call_args.args[1]
    payload = json.loads(stored_json)
    assert payload["run_id"] == "r1"
    assert payload["results_schema_version"] == "results_job_ledger_v4"
    assert payload["schema_version"] == "results_job_ledger_v4"
    assert payload["run_mode"] == "run_all"
    assert payload["run_mode_label"] == "Run All"
    assert payload["data_plane"]["runtime_mode"] == "full"
    assert payload["data_plane"]["state_backend"] == "sqlite"
    assert payload["replay_context"]["replay_mode"] == "strict"
    assert payload["replay_context"]["replay_source_run_id"] == "r1"
    assert payload["replay_context"]["policy_registry_version"] == "policy_registry.v1"
    assert payload["summary"]["ranked"] == 2
    assert "late_stage_mode" not in payload
    assert "stage_quality_metrics" not in payload
    assert "late_stage_reuse_metrics" not in payload
    assert "shortlist_debug" not in payload
    assert payload["results"][0]["job_url"] == "https://example.com/1"

def test_results_export_payload_encoding_is_deterministic():
    from fitcv_cp.worker_job import _build_results_export_payload

    run_record = MagicMock()
    run_record.triggered_by = "admin"
    run_record.run_mode = "run_all"
    run_record.created_at = None
    run_record.started_at = None
    run_record.finished_at = None
    run_record.jobs_path = "data/sample_jobs.json"
    run_record.jobs_input_source = "upload"
    run_record.candidate_profile_source = "default_config"

    finished_at = datetime.datetime(2026, 5, 24, tzinfo=datetime.timezone.utc)
    replay_context = {
        "replay_mode": "strict",
        "replay_source_run_id": "r1",
        "policy_registry_version": "policy_registry.v1",
    }
    summary = {
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 0,
    }
    export_results = [{"job_url": "https://example.com/1", "pipeline_status": "ranked"}]

    payload_a = _build_results_export_payload(
        run_id="r1",
        run_record=run_record,
        effective_config={},
        summary=summary,
        export_results=export_results,
        finished_at=finished_at,
        replay_context=replay_context,
    )
    payload_b = _build_results_export_payload(
        run_id="r1",
        run_record=run_record,
        effective_config={},
        summary=summary,
        export_results=export_results,
        finished_at=finished_at,
        replay_context=replay_context,
    )
    assert payload_a == payload_b
    assert json.loads(payload_a)["run_id"] == "r1"


def test_worker_persists_compact_cv_fields_in_results_export_json():
    """@proves trigger_run_management.run-owned-artifact-exports"""
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.run_mode = "manual_staged"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 5,
        "passed_filter": 3,
        "ranked": 2,
        "cvs_generated": 1,
        "export_results": [{
            "job_url": "https://example.com/1",
            "pipeline_status": "ranked_with_cv",
            "deterministic_outcome": "accepted",
            "stage_owned_subreason": "accepted",
            "source_stage": "cv_generation",
            "decision_chain": {
                "shortlist": {"status": "returned_by_vector_search", "advanced_to_scoring": True},
                "primary_fit": {"source": "reranker", "label": "strong"},
                "cv_generation": {"status": "accepted", "attempted": True},
                "validation": {"status": "accepted"},
            },
                "cv": {
                    "version_id": "v1",
                    "ranking_fit_label": "strong",
                    "model_used": "cx/gpt-5.5",
                    "schema_version": "cv_doc_v1",
                    "created_at": "2026-03-29T12:00:00+00:00",
                },
            }],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_results_export") as mock_store_export:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(mock_store_export.call_args.args[1])
    assert payload["results"][0]["deterministic_outcome"] == "accepted"
    assert payload["results"][0]["stage_owned_subreason"] == "accepted"
    assert payload["results"][0]["source_stage"] == "cv_generation"
    assert payload["results"][0]["decision_chain"]["primary_fit"]["label"] == "strong"
    assert payload["results"][0]["cv"]["ranking_fit_label"] == "strong"
    assert payload["results"][0]["cv"]["model_used"] == "cx/gpt-5.5"
    assert payload["results"][0]["cv"]["schema_version"] == "cv_doc_v1"
    assert "structured" not in payload["results"][0]["cv"]
    assert "markdown" not in payload["results"][0]["cv"]


def test_worker_excludes_stage_quality_metrics_from_results_export_json():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "path"
    mock_run.candidate_profile_source = "default_config"
    mock_run.run_mode = "run_all"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 5,
        "passed_filter": 3,
        "ranked": 2,
        "cvs_generated": 1,
        "stage_quality_metrics": {
            "shortlist": {
                "backfill_rate": 0.0,
                "backfilled_jobs_total": 0,
                "scoring_shortlisted_jobs_total": 3,
            },
            "cv_generation": {
                "accepted_rate": 0.5,
                "accepted": 1,
                "total_attempted": 2,
            },
        },
        "export_results": [{"job_url": "https://example.com/1", "pipeline_status": "ranked_with_cv"}],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_results_export") as mock_store_export:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(mock_store_export.call_args.args[1])
    assert "stage_quality_metrics" not in payload


def test_worker_moves_late_stage_reuse_snapshots_under_diagnostic_support():
    """@proves inspection_debugging.reuse-diagnostics"""
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "path"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 5,
        "passed_filter": 3,
        "ranked": 2,
        "cvs_generated": 1,
        "late_stage_reuse_metrics": {
            "ranking": {
                "reused_ai_scores": 1,
                "fresh_ai_scores": 1,
                "total_ai_scores": 2,
                "reuse_rate": 0.5,
            },
            "cv_analysis": {
                "analysis_rows_executed": 1,
                "reused_analysis_rows": 1,
                "fresh_analysis_rows": 0,
                "blocked_before_analysis_rows": 0,
                "analysis_reuse_rate": 1.0,
            },
        },
        "late_stage_reuse_snapshots": {
            "schema_version": "late_stage_reuse_v1",
            "ranking_ai_scores": [{"job_url": "https://example.com/1"}],
            "cv_analysis_records": [{"job_url": "https://example.com/1"}],
        },
        "export_results": [{"job_url": "https://example.com/1", "pipeline_status": "ranked_with_cv"}],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.list_runs", return_value=[]), \
        patch("fitcv_cp.worker_job.update_run_results_export") as mock_store_export:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(mock_store_export.call_args.args[1])
    assert "late_stage_reuse_metrics" not in payload
    assert payload["diagnostic_support"]["late_stage_reuse_snapshots"]["schema_version"] == "late_stage_reuse_v1"


def test_worker_uses_indexed_reuse_without_scanning_prior_runs_or_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy

    from fitcv.ai_score import build_ai_score_input_fingerprint, build_ranking_job_input
    from fitcv.candidate import attach_managed_candidate_profile_provenance, converge_candidate_profile_for_runtime
    from fitcv.config import load_config
    from fitcv.evidence import build_evidence_projection, select_ranking_evidence
    from fitcv.pipeline import (
        _build_candidate_reuse_identity,
        _build_stage_config_fingerprint,
        _build_stage_policy_fingerprint,
    )
    from fitcv.semantic_snapshot import compile_semantic_policy
    from fitcv.vector_search import build_candidate_query_text

    db_path = tmp_path / "worker_indexed_reuse.sqlite3"
    profile_path = tmp_path / "candidate.yaml"
    profile_path.write_text("name: Test Candidate\n", encoding="utf-8")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    monkeypatch.setenv("FITCV_CANDIDATE_PROFILE_PATH", str(profile_path))
    sqlite_store.initialize_control_plane_database(db_path, profile_path)

    cfg = load_config()
    cfg["reuse"] = {
        "enrich": {"enabled": False},
        "ranking": {"enabled": True, "source_scope": "succeeded_or_checkpointed", "match_mode": "exact"},
        "cv_generation": {"enabled": True, "source_scope": "succeeded_or_checkpointed", "match_mode": "exact"},
    }
    cfg["pipeline"]["ai_score_top_n"] = 5
    cfg["pipeline"]["final_top_n"] = 5

    profile = attach_managed_candidate_profile_provenance(
        {
            "name": "Test Candidate",
            "headline": "Data Engineer",
            "skills": [{"name": "SQL"}, {"name": "Python"}],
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
        candidate_profile_id="cand-worker-1",
        revision="1",
        checksum="chk-worker-1",
    )
    fp_hash = hashlib.sha256(b"Build SQL and Python pipelines.").hexdigest()
    job = {
        "job_url": "https://example.com/jobs/indexed-1",
        "raw_job_fingerprint": fp_hash,
        "canonical_job_identity": fp_hash,
        "job_title": "Data Engineer",
        "title": "Data Engineer",
        "description": "Build SQL and Python pipelines.",
        "description_cleaned": "Build SQL and Python pipelines.",
        "required_skills": ["SQL", "Python"],
        "years_required": 3,
        "vector_rank": 1,
        "retrieval_strategy": "vector_cosine_v1",
        "seniority": "senior",
        "location_type": "remote",
        "preferences": {},
    }

    jobs_file = tmp_path / "jobs.json"
    jobs_file.write_text(json.dumps([job]), encoding="utf-8")
    jobs_sha = hashlib.sha256(jobs_file.read_bytes()).hexdigest()

    now = datetime.datetime(2026, 4, 1, 12, 0, tzinfo=datetime.timezone.utc)
    for rid, status in (("prior-ckpt", RunStatus.AWAITING_CONTINUE), ("r1", RunStatus.RUNNING)):
        sqlite_store.insert_run(
            PipelineRun(
                run_id=rid,
                run_name=f"Run {rid}",
                status=status,
                status_detail=status.value,
                triggered_by="admin",
                trigger_source="test",
                created_at=now,
                started_at=now,
                jobs_path=str(jobs_file),
                config_path="config.yaml",
                results_export_json=json.dumps(
                    {
                        "diagnostic_support": {
                            "late_stage_reuse_snapshots": {
                                "schema_version": "late_stage_reuse_v1",
                                "ranking_ai_scores": [
                                    {
                                        "job_url": "https://example.com/legacy-export",
                                        "ai_score_input_fingerprint": "legacy-export-fp",
                                        "ai_score_row": {"job_url": "https://example.com/legacy-export", "ai_score": 0.99},
                                    }
                                ],
                            }
                        }
                    }
                ),
            )
        )

    projection = build_evidence_projection(converge_candidate_profile_for_runtime(profile))
    selected_evidence = select_ranking_evidence(
        list(projection.get("items") or []),
        job,
        limit=None,
        semantic_policy=compile_semantic_policy(cfg),
    )
    ranking_input = build_ranking_job_input(job, {**profile, "_projected_evidence_pool": selected_evidence}, cfg)
    candidate_summary = build_candidate_query_text(profile, cfg)
    top_evidence = [str(item.get("text") or "") for item in selected_evidence if item.get("text")]
    ai_fp = build_ai_score_input_fingerprint(
        job,
        candidate_summary,
        top_evidence,
        cfg,
        ranking_input=ranking_input,
    )["fingerprint"]
    candidate_identity = _build_candidate_reuse_identity(profile, projection)
    config_fingerprint = _build_stage_config_fingerprint(cfg, stage="ranking")
    policy_fingerprint = _build_stage_policy_fingerprint(cfg, stage="ranking")

    stored = sqlite_store.store_reusable_stage_entries(
        [
            {
                "stage_id": "ranking_ai_score",
                "input_fingerprint": ai_fp,
                "candidate_identity": candidate_identity,
                "config_fingerprint": config_fingerprint,
                "policy_fingerprint": policy_fingerprint,
                "scope": "checkpointed",
                "source_run_id": "prior-ckpt",
                "result_status": "valid",
                "payload": {
                    "job_url": job["job_url"],
                    "ai_score": 0.91,
                    "fit_label": "strong",
                    "score_reasoning": "Indexed reuse hit.",
                    "matched_strengths": ["SQL", "Python"],
                    "key_risks": [],
                    "score_status": "valid",
                },
            }
        ]
    )
    assert stored == 1

    # 1. Worker ordinary path does NOT perform speculative ranking reuse preparation or DB lookups.
    mock_run = MagicMock(
        run_id="r1",
        effective_settings_json=json.dumps(cfg),
        candidate_profile_json=json.dumps(profile),
        jobs_input_json=json.dumps([job]),
        jobs_input_sha256=jobs_sha,
        jobs_input_manifest_json=json.dumps({"canonical_sha256": jobs_sha}),
        checkpoint_payload_json=json.dumps({
            "checkpoint_payload": {
                "shortlist": [job],
                "shortlist_diagnostics": {"retrieval_strategy": "vector_cosine_v1"},
            }
        }),
        cancel_requested_at=None,
        triggered_by="admin",
        trigger_source="test",
        run_mode="run_all",
        jobs_input_source="path",
        candidate_profile_source="default_config",
        jobs_path=str(jobs_file),
        config_path="config.yaml",
        created_at=now,
        started_at=now,
        finished_at=None,
    )
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])

    with (
        patch("fitcv_cp.worker_job._get_bq", return_value=client),
        patch("fitcv_cp.worker_job.get_run", return_value=mock_run),
        patch("fitcv_cp.worker_job.list_runs", side_effect=AssertionError("list_runs must not be called")) as mock_list_runs,
        patch(
            "fitcv_cp.sqlite_store.lookup_reusable_stage_results",
            side_effect=AssertionError("worker must not query stage_reuse_entries speculatively"),
        ),
        patch(
            "fitcv_cp.worker_job.run_pipeline",
            return_value={"run_id": "r1", "total_jobs": 1, "passed_filter": 1, "ranked": 1, "cvs_generated": 0},
        ) as mock_run_pipeline,
    ):
        execute_pipeline_run(run_id="r1", jobs_path=str(jobs_file), config_path=".env.yaml")

    mock_list_runs.assert_not_called()
    assert mock_run_pipeline.call_args.kwargs["reuse_snapshots"] is None

    # 2. Pipeline owns indexed reuse end-to-end without scanning prior runs/exports, and rejects mismatches.
    ranking_cfg = copy.deepcopy(cfg)
    ranking_cfg["paths"]["candidate_profile"] = str(profile_path)
    ranking_cfg["runtime_inputs"] = {
        "replay_context": {"start_stage": "ranking", "stop_after_stage": "ranking"},
    }
    hit_run = MagicMock(
        run_id="r1",
        effective_settings_json=json.dumps(ranking_cfg),
        candidate_profile_json=json.dumps(profile),
        jobs_input_json=json.dumps([job]),
        jobs_input_sha256=jobs_sha,
        jobs_input_manifest_json=json.dumps({"canonical_sha256": jobs_sha}),
        checkpoint_payload_json=json.dumps({
            "checkpoint_payload": {
                "shortlist": [job],
                "shortlist_diagnostics": {"retrieval_strategy": "vector_cosine_v1"},
            }
        }),
        cancel_requested_at=None,
        triggered_by="admin",
        trigger_source="test",
        run_mode="stage_replay",
        jobs_input_source="path",
        candidate_profile_source="default_config",
        jobs_path=str(jobs_file),
        config_path="config.yaml",
        created_at=now,
        started_at=now,
        finished_at=None,
    )
    hit_scorer = MagicMock(side_effect=AssertionError("run_ai_scoring must not run on indexed hit"))
    with (
        patch("fitcv_cp.worker_job._get_bq", return_value=client),
        patch("fitcv_cp.worker_job.get_run", return_value=hit_run),
        patch("fitcv_cp.worker_job.list_runs", side_effect=AssertionError("list_runs must not be called")),
        patch("fitcv.pipeline.load_profile_yaml", return_value=profile),
        patch("fitcv.pipeline.run_ai_scoring", hit_scorer),
        patch("fitcv.pipeline.store_final_ranking"),
        patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit,
    ):
        execute_pipeline_run(run_id="r1", jobs_path=str(jobs_file), config_path=".env.yaml")

    hit_summary = mock_commit.call_args.kwargs["summary"]
    assert hit_summary["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
        "reused_ai_scores": 1,
        "fresh_ai_scores": 0,
        "total_ai_scores": 1,
    }

    mismatch_cases = [
        # Empty / missing candidate identity
        {"profile": {}, "cfg": copy.deepcopy(cfg), "job_override": {}},
        # Mismatched candidate identity
        {
            "profile": attach_managed_candidate_profile_provenance(
                dict(profile),
                candidate_profile_id="cand-worker-2",
                revision="1",
                checksum="chk-worker-2",
            ),
            "cfg": cfg,
            "job_override": {},
        },
        # Mismatched input
        {
            "profile": profile,
            "cfg": cfg,
            "job_override": {"job_title": "Rust Kernel Engineer", "title": "Rust Kernel Engineer", "required_skills": ["Rust"]},
        },
        # Mismatched configuration
        {
            "profile": profile,
            "cfg": {**copy.deepcopy(cfg), "pipeline": {**cfg["pipeline"], "ai_score_top_n": 99}},
            "job_override": {},
        },
        # Mismatched policy
        {
            "profile": profile,
            "cfg": {
                **copy.deepcopy(cfg),
                "reuse": {**cfg["reuse"], "ranking": {**cfg["reuse"]["ranking"], "match_mode": "exact_or_core"}},
            },
            "job_override": {},
        },
        # Out-of-scope checkpointed source when succeeded_only is required
        {
            "profile": profile,
            "cfg": {
                **copy.deepcopy(cfg),
                "reuse": {**cfg["reuse"], "ranking": {**cfg["reuse"]["ranking"], "source_scope": "succeeded_only"}},
            },
            "job_override": {},
        },
    ]
    for case in mismatch_cases:
        case_job = {**job, **case["job_override"]}
        case_jobs_file = tmp_path / "case_jobs.json"
        case_jobs_file.write_text(json.dumps([case_job]), encoding="utf-8")
        case_jobs_sha = hashlib.sha256(case_jobs_file.read_bytes()).hexdigest()
        case_cfg = copy.deepcopy(case["cfg"])
        case_cfg.setdefault("paths", {})["candidate_profile"] = str(profile_path)
        case_cfg["runtime_inputs"] = {
            "replay_context": {"start_stage": "ranking", "stop_after_stage": "ranking"},
        }
        case_run = MagicMock(
            run_id="r1",
            effective_settings_json=json.dumps(case_cfg),
            candidate_profile_json=json.dumps(case["profile"]),
            jobs_input_json=json.dumps([case_job]),
            jobs_input_sha256=case_jobs_sha,
            jobs_input_manifest_json=json.dumps({"canonical_sha256": case_jobs_sha}),
            checkpoint_payload_json=json.dumps({
                "checkpoint_payload": {
                    "shortlist": [case_job],
                    "shortlist_diagnostics": {"retrieval_strategy": "vector_cosine_v1"},
                }
            }),
            cancel_requested_at=None,
            triggered_by="admin",
            trigger_source="test",
            run_mode="stage_replay",
            jobs_input_source="path",
            candidate_profile_source="default_config",
            jobs_path=str(case_jobs_file),
            config_path="config.yaml",
            created_at=now,
            started_at=now,
            finished_at=None,
        )
        miss_scorer = MagicMock(
            return_value=[{
                "job_url": case_job["job_url"],
                "ai_score": 0.42,
                "fit_label": "stretch",
                "score_reasoning": "Fresh compute on mismatch.",
                "matched_strengths": [],
                "key_risks": [],
            }]
        )
        with (
            patch("fitcv_cp.worker_job._get_bq", return_value=client),
            patch("fitcv_cp.worker_job.get_run", return_value=case_run),
            patch("fitcv_cp.worker_job.list_runs", side_effect=AssertionError("list_runs must not be called")),
            patch("fitcv.pipeline.load_profile_yaml", return_value=case["profile"]),
            patch("fitcv.pipeline.run_ai_scoring", miss_scorer),
            patch("fitcv.pipeline.store_final_ranking"),
            patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_case_commit,
        ):
            execute_pipeline_run(run_id="r1", jobs_path=str(case_jobs_file), config_path=".env.yaml")
        assert miss_scorer.call_count == 1
        case_summary = mock_case_commit.call_args.kwargs["summary"]
        assert case_summary["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"]["reused_ai_scores"] == 0


def test_worker_preserves_checkpoint_and_replay_compatibility_reuse_snapshots(
    tmp_path: Path,
) -> None:
    jobs_file = tmp_path / "jobs.json"
    jobs_file.write_text(json.dumps([{"job_url": "https://example.com/1"}]), encoding="utf-8")
    compat_snapshot = {
        "schema_version": "late_stage_reuse_v1",
        "ranking_ai_scores": [
            {
                "job_url": "https://example.com/1",
                "ai_score_input_fingerprint": "fp-compat-1",
                "ai_score_row": {
                    "job_url": "https://example.com/1",
                    "ai_score": 0.88,
                    "score_status": "valid",
                },
            }
        ],
    }
    now = datetime.datetime(2026, 4, 1, 12, 0, tzinfo=datetime.timezone.utc)
    sqlite_store.insert_run(
        PipelineRun(
            run_id="r-compat",
            run_name="Compat",
            status=RunStatus.QUEUED,
            triggered_by="admin",
            trigger_source="test",
            created_at=now,
            jobs_path=str(jobs_file),
            config_path="config.yaml",
        )
    )
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])

    for source in ("checkpoint", "replay"):
        cfg: dict[str, Any] = {}
        ckpt_json = None
        if source == "checkpoint":
            ckpt_json = json.dumps(
                {
                    "checkpoint_payload": {
                        "shortlist": [{"job_url": "https://example.com/1"}],
                        "late_stage_reuse_snapshots": compat_snapshot,
                    }
                }
            )
        else:
            cfg = {"runtime_inputs": {"replay_context": {"late_stage_reuse_snapshots": compat_snapshot}}}
        run_rec = MagicMock(
            run_id="r-compat",
            effective_settings_json=json.dumps(cfg) if cfg else None,
            candidate_profile_json=None,
            jobs_input_json=None,
            jobs_input_sha256=None,
            jobs_input_manifest_json=None,
            checkpoint_payload_json=ckpt_json,
            cancel_requested_at=None,
            triggered_by="admin",
            trigger_source="test",
            run_mode="manual_staged" if source == "checkpoint" else "stage_replay",
            next_stage="ranking",
            jobs_input_source="path",
            candidate_profile_source="default_config",
            jobs_path=str(jobs_file),
            config_path="config.yaml",
            created_at=now,
            started_at=now,
            finished_at=None,
        )
        with (
            patch("fitcv_cp.worker_job._get_bq", return_value=client),
            patch("fitcv_cp.worker_job.get_run", return_value=run_rec),
            patch(
                "fitcv_cp.sqlite_store.lookup_reusable_stage_results",
                side_effect=AssertionError("worker must not query stage_reuse_entries"),
            ),
            patch(
                "fitcv_cp.worker_job.run_pipeline",
                return_value={"run_id": "r-compat", "total_jobs": 1, "passed_filter": 1, "ranked": 1, "cvs_generated": 0},
            ) as mock_rp,
        ):
            execute_pipeline_run(run_id="r-compat", jobs_path=str(jobs_file), config_path=".env.yaml")

        assert mock_rp.call_args.kwargs["reuse_snapshots"] == compat_snapshot


def test_worker_pipeline_ordinary_path_avoids_duplicate_ranking_preparation_across_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy

    import fitcv.pipeline as pipeline_mod
    from fitcv.candidate import attach_managed_candidate_profile_provenance
    from fitcv.config import load_config

    db_path = tmp_path / "worker_pipeline_equiv.sqlite3"
    profile_path = tmp_path / "candidate.yaml"
    profile_path.write_text("name: Test Candidate\n", encoding="utf-8")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    monkeypatch.setenv("FITCV_CANDIDATE_PROFILE_PATH", str(profile_path))
    sqlite_store.initialize_control_plane_database(db_path, profile_path)

    cfg = load_config()
    cfg["pipeline"].update({
        "vector_search_top_n": 3,
        "ai_score_top_n": 3,
        "final_top_n": 3,
        "shortlist_strategy": "legacy_retrieval_v1",
    })
    cfg["reuse"] = {
        "enrich": {"enabled": False},
        "ranking": {"enabled": True, "source_scope": "succeeded_or_checkpointed", "match_mode": "exact", "batch_size": 2},
        "cv_generation": {"enabled": False},
    }
    profile = attach_managed_candidate_profile_provenance(
        {
            "name": "Test Candidate",
            "headline": "Data Engineer",
            "skills": [{"name": "SQL"}, {"name": "Python"}],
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
        candidate_profile_id="cand-equiv-1",
        revision="1",
        checksum="chk-equiv-1",
    )
    jobs = [
        {
            "job_url": f"https://example.com/jobs/equiv-{idx}",
            "raw_job_fingerprint": hashlib.sha256(f"equiv-job-{idx}".encode("utf-8")).hexdigest(),
            "canonical_job_identity": hashlib.sha256(f"equiv-job-{idx}".encode("utf-8")).hexdigest(),
            "job_title": f"Data Engineer {idx}",
            "title": f"Data Engineer {idx}",
            "description": f"Build SQL and Python pipelines #{idx}.",
            "description_cleaned": f"Build SQL and Python pipelines #{idx}.",
            "required_skills": ["SQL", "Python", f"Tool{idx}"],
            "years_required": 3,
            "vector_rank": idx + 1,
            "seniority": "senior",
            "location_type": "remote",
            "preferences": {},
        }
        for idx in range(3)
    ]
    jobs_file = tmp_path / "equiv_jobs.json"
    jobs_text = json.dumps(jobs)
    jobs_file.write_text(jobs_text, encoding="utf-8")
    jobs_sha = hashlib.sha256(jobs_file.read_bytes()).hexdigest()

    now = datetime.datetime(2026, 4, 1, 12, 0, tzinfo=datetime.timezone.utc)
    for rid in ("run-fresh", "run-resumed", "run-ranking-only"):
        sqlite_store.insert_run(
            PipelineRun(
                run_id=rid,
                run_name=f"Run {rid}",
                status=RunStatus.RUNNING,
                triggered_by="admin",
                trigger_source="test",
                created_at=now,
                started_at=now,
                jobs_path=str(jobs_file),
                config_path="config.yaml",
            )
        )

    vector_env = {
        "production_rows": [
            {**j, "vector_similarity": 0.9 - idx * 0.05, "vector_rank": idx + 1, "retrieval_strategy": "vector_cosine_v1"}
            for idx, j in enumerate(jobs)
        ],
        "audit_rows": [],
        "diagnostics": {
            "retrieval_strategy": "vector_cosine_v1",
            "eligible_jobs_total": 3,
            "scored_jobs_total": 3,
            "production_shortlist_total": 3,
            "embedding_coverage_rate": 1.0,
        },
        "candidate_query": {
            "components": {},
            "text": "Test Candidate Data Engineer SQL Python",
            "candidate_query_reuse_status": "fresh_compute",
            "candidate_query_signature": "sig-equiv",
            "candidate_query_contract_fingerprint": "contract-equiv",
        },
    }

    counters = {"evidence_projection": 0, "fingerprint": 0, "lookup": 0}
    orig_proj = pipeline_mod.build_evidence_projection
    orig_fp = pipeline_mod.build_ai_score_input_fingerprint
    orig_lookup = sqlite_store.lookup_reusable_stage_results

    def counted_proj(*args: Any, **kwargs: Any) -> Any:
        counters["evidence_projection"] += 1
        return orig_proj(*args, **kwargs)

    def counted_fp(*args: Any, **kwargs: Any) -> Any:
        counters["fingerprint"] += 1
        return orig_fp(*args, **kwargs)

    def counted_lookup(*args: Any, **kwargs: Any) -> Any:
        counters["lookup"] += 1
        return orig_lookup(*args, **kwargs)

    monkeypatch.setattr(pipeline_mod, "build_evidence_projection", counted_proj)
    monkeypatch.setattr(pipeline_mod, "build_ai_score_input_fingerprint", counted_fp)
    monkeypatch.setattr(sqlite_store, "lookup_reusable_stage_results", counted_lookup)

    client = MagicMock()
    client.query.return_value.result.return_value = iter([])

    def _run_mode(*, run_id: str, run_mode: str, next_stage: str | None, ckpt: dict[str, Any] | None, replay_ctx: dict[str, Any] | None) -> dict[str, Any]:
        run_cfg = copy.deepcopy(cfg)
        run_cfg.setdefault("paths", {})["candidate_profile"] = str(profile_path)
        if replay_ctx is not None:
            run_cfg["runtime_inputs"] = {"replay_context": replay_ctx}
        run_jobs = copy.deepcopy(jobs)
        run_rec = MagicMock(
            run_id=run_id,
            status=RunStatus.AWAITING_CONTINUE,
            checkpoint_status="awaiting_continue",
            effective_settings_json=json.dumps(run_cfg),
            candidate_profile_json=json.dumps(profile),
            jobs_input_json=jobs_text,
            jobs_input_sha256=jobs_sha,
            jobs_input_manifest_json=json.dumps({"canonical_sha256": jobs_sha}),
            checkpoint_payload_json=json.dumps({"checkpoint_payload": ckpt}) if ckpt else None,
            cancel_requested_at=None,
            triggered_by="admin",
            trigger_source="test",
            run_mode=run_mode,
            next_stage=next_stage,
            jobs_input_source="path",
            candidate_profile_source="default_config",
            jobs_path=str(jobs_file),
            config_path="config.yaml",
            created_at=now,
            started_at=now,
            finished_at=None,
        )
        scorer = MagicMock(
            side_effect=lambda batch, *_a, **_kw: [
                {
                    "job_url": r["job_url"],
                    "ai_score": 0.85,
                    "fit_label": "strong",
                    "score_reasoning": "Match.",
                    "matched_strengths": ["SQL"],
                    "key_risks": [],
                }
                for r in batch
            ]
        )
        with (
            patch("fitcv_cp.worker_job._get_bq", return_value=client),
            patch("fitcv_cp.worker_job.get_run", return_value=run_rec),
            patch("fitcv.pipeline.load_config", return_value=run_cfg),
            patch("fitcv.pipeline.parse_jobs_file", return_value=run_jobs),
            patch("fitcv.pipeline.normalize_batch", return_value=run_jobs),
            patch("fitcv.pipeline.normalize_batch_with_exclusions", return_value=(run_jobs, [])),
            patch("fitcv.pipeline.load_raw_jobs"),
            patch("fitcv.pipeline.apply_pre_enrichment_global_filters", return_value={"passed": [j["job_url"] for j in run_jobs], "rejected": []}),
            patch("fitcv.pipeline.lookup_reusable_structured_jobs", return_value={}),
            patch("fitcv.pipeline.enrich_batch", return_value=run_jobs),
            patch("fitcv.pipeline.load_structured_jobs"),
            patch("fitcv.pipeline.load_run_structured_jobs"),
            patch("fitcv.pipeline.load_profile_yaml", return_value=copy.deepcopy(profile)),
            patch("fitcv.pipeline.load_candidate_profile"),
            patch("fitcv.pipeline.apply_rule_filters", return_value={"passed": [j["job_url"] for j in run_jobs], "rejected": []}),
            patch("fitcv.pipeline.store_filter_results"),
            patch("fitcv.pipeline.embed_and_store_jobs"),
            patch("fitcv.pipeline.run_vector_search", return_value=vector_env),
            patch("fitcv.pipeline.run_ai_scoring", scorer),
            patch("fitcv.pipeline.store_final_ranking"),
            patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit,
        ):
            mock_commit.return_value = {"persistence_status": "persisted"}
            execute_pipeline_run(run_id=run_id, jobs_path=str(jobs_file), config_path=".env.yaml")
        return mock_commit.call_args.kwargs["summary"]

    # Fresh run (from normalize -> ranking): misses DB and seeds 3 entries.
    counters.update({"evidence_projection": 0, "fingerprint": 0, "lookup": 0})
    fresh_summary = _run_mode(
        run_id="run-fresh",
        run_mode="stage_replay",
        next_stage=None,
        ckpt=None,
        replay_ctx={"start_stage": "normalize", "stop_after_stage": "ranking"},
    )
    assert counters == {"evidence_projection": 1, "fingerprint": len(jobs), "lookup": 1}
    assert fresh_summary["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
        "reused_ai_scores": 0,
        "fresh_ai_scores": len(jobs),
        "total_ai_scores": len(jobs),
    }

    # Mark run-fresh as checkpointed/awaiting_continue in SQLite so indexed reuse scope admits its entries.
    sqlite_store.update_run_status("run-fresh", RunStatus.AWAITING_CONTINUE)

    # Resumed run (from checkpointed shortlist -> ranking): hits all 3 entries with single prep/lookup pass.
    shortlist_ckpt = {
        "shortlist": list(fresh_summary["checkpoint_payload"]["shortlist"]),
        "shortlist_diagnostics": dict(fresh_summary["checkpoint_payload"].get("shortlist_diagnostics") or {}),
    }
    counters.update({"evidence_projection": 0, "fingerprint": 0, "lookup": 0})
    resumed_summary = _run_mode(
        run_id="run-resumed",
        run_mode="manual_staged",
        next_stage="ranking",
        ckpt=shortlist_ckpt,
        replay_ctx=None,
    )
    assert counters == {"evidence_projection": 1, "fingerprint": len(jobs), "lookup": 1}
    assert resumed_summary["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
        "reused_ai_scores": len(jobs),
        "fresh_ai_scores": 0,
        "total_ai_scores": len(jobs),
    }

    # Ranking-only replay run: produces identical reused scores/ranks with single prep/lookup pass.
    counters.update({"evidence_projection": 0, "fingerprint": 0, "lookup": 0})
    ranking_only_summary = _run_mode(
        run_id="run-ranking-only",
        run_mode="stage_replay",
        next_stage=None,
        ckpt=shortlist_ckpt,
        replay_ctx={"start_stage": "ranking", "stop_after_stage": "ranking"},
    )
    assert counters == {"evidence_projection": 1, "fingerprint": len(jobs), "lookup": 1}
    assert ranking_only_summary["stage_transition_artifacts"]["stages"]["ranking"]["decision_summary"]["reuse_metrics"] == {
        "reused_ai_scores": len(jobs),
        "fresh_ai_scores": 0,
        "total_ai_scores": len(jobs),
    }
    assert [row["job_url"] for row in resumed_summary["checkpoint_payload"]["ranked"]] == [
        row["job_url"] for row in ranking_only_summary["checkpoint_payload"]["ranked"]
    ]
    assert [row["job_url"] for row in fresh_summary["checkpoint_payload"]["ranked"]] == [
        row["job_url"] for row in ranking_only_summary["checkpoint_payload"]["ranked"]
    ]

def test_worker_reporter_event_omits_retired_export_payload() -> None:
    client = MagicMock()
    client.insert_rows_json.return_value = []
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "path"
    mock_run.candidate_profile_source = "default_config"
    mock_run.run_mode = "run_all"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    mock_run.checkpoint_payload_json = None

    def _run_pipeline_stub(*args, **kwargs):
        reporter = kwargs.get("reporter")
        if reporter is not None:
            reporter.emit("pipeline_start", "info", "Run started")
        return {
            "run_id": "r1",
            "total_jobs": 0,
            "passed_filter": 0,
            "ranked": 0,
            "cvs_generated": 0,
        }

    with patch("fitcv_cp.worker_job._get_bq", return_value=client),        patch("fitcv_cp.worker_job.get_run", return_value=mock_run),        patch("fitcv_cp.worker_job.list_runs", return_value=[]),        patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock,        patch("fitcv_cp.worker_job.run_pipeline", side_effect=_run_pipeline_stub):
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    events = [call.args[0] for call in append_mock.call_args_list if call.args]
    matching = [ev for ev in events if str(getattr(ev, "stage", "")) == "pipeline_start"]
    assert matching, "expected pipeline_start event row"
    payload = json.loads(str(getattr(matching[0], "payload_json", "") or "{}"))
    assert "telemetry_export" not in payload
    assert "langfuse_rich_io" not in payload

def test_worker_reporter_event_keeps_mirror_state_out_of_canonical_payload() -> None:
    client = MagicMock()
    client.insert_rows_json.return_value = []
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "path"
    mock_run.candidate_profile_source = "default_config"
    mock_run.run_mode = "run_all"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    mock_run.checkpoint_payload_json = None

    def _run_pipeline_stub(*args, **kwargs):
        reporter = kwargs.get("reporter")
        if reporter is not None:
            reporter.emit("pipeline_start", "info", "Run started")
        return {
            "run_id": "r1",
            "total_jobs": 0,
            "passed_filter": 0,
            "ranked": 0,
            "cvs_generated": 0,
        }

    with patch("fitcv_cp.worker_job._get_bq", return_value=client),        patch("fitcv_cp.worker_job.get_run", return_value=mock_run),        patch("fitcv_cp.worker_job.list_runs", return_value=[]),        patch("fitcv_cp.reporter.append_event", return_value={"persistence_status": "persisted"}) as append_mock,        patch("fitcv_cp.worker_job.run_pipeline", side_effect=_run_pipeline_stub):
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    events = [call.args[0] for call in append_mock.call_args_list if call.args]
    matching = [ev for ev in events if str(getattr(ev, "stage", "")) == "pipeline_start"]
    assert matching
    payload = json.loads(str(getattr(matching[0], "payload_json", "") or "{}"))
    assert "langfuse_rich_io" not in payload
    assert "langfuse_rich_io_native" not in payload

def test_worker_persists_cv_generation_debug_json_on_success():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 5,
        "passed_filter": 3,
        "ranked": 2,
        "cvs_generated": 1,
        "cv_generation_trace": {
            "run_id": "r1",
            "trace_schema_version": "stage_execution_trace_run_v1",
            "trace_family": "stage_execution_trace",
            "step_id": "cv_generation",
            "trace_status": "completed",
            "trace_summary": {
                "records_total": 1,
                "present_records": 1,
                "attempted_generation_jobs_total": 1,
            },
            "records": [
                {
                    "record_id": "https://example.com/1",
                    "scope_type": "job",
                    "scope_key": "https://example.com/1",
                    "status": "accepted",
                    "attempts": [{"attempt_index": 1, "provider_status": "accepted"}],
                }
            ],
            "degradation": {},
        },
        "cv_generation_debug_records": [
            {
                "job_url": "https://example.com/1",
                "job_title": "Data Engineer",
                "status": "accepted",
                "ranking_fit_label": "strong",
                "fit_classification": "strong",
                "decision_chain": {
                    "shortlist": {"status": "returned_by_vector_search", "advanced_to_scoring": True},
                    "primary_fit": {"source": "reranker", "label": "strong"},
                    "cv_generation": {"status": "accepted", "attempted": True},
                    "validation": {"status": "accepted"},
                },
                "evidence_used": [],
                "gap_summary": {"matched": ["SQL"]},
                "structured_cv_initial": {"schema_version": "cv_doc_v1"},
                "validation_initial": {"valid": True, "missing_sections": [], "grounding_violations": [], "skill_violations": [], "warnings": []},
                "repair_attempt": {"performed": False, "missing_sections": []},
                "structured_cv_final": {"schema_version": "cv_doc_v1"},
                "markdown_final": "# CV",
                "error": None,
            }
        ],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_cv_generation_debug") as mock_store_debug:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    mock_store_debug.assert_called_once()
    payload = json.loads(mock_store_debug.call_args.args[1])
    assert payload["run_id"] == "r1"
    assert payload["debug_schema_version"] == "cv_generation_debug_v3"
    assert payload["schema_version"] == "cv_generation_debug_v3"
    assert payload["run_mode"] == "run_all"
    assert payload["run_mode_label"] == "Run All"
    assert payload["ranked_jobs_total"] == 2
    assert payload["debug_records_captured"] == 1
    assert payload["snapshot_complete"] is False
    assert "cv_analysis_trace" not in payload
    assert payload["cv_generation_trace"]["trace_status"] == "completed"
    assert payload["cv_generation_trace"]["trace_family"] == "stage_execution_trace"
    assert payload["cv_generation_trace"]["step_id"] == "cv_generation"
    assert payload["cv_generation_trace"]["records"][0]["attempts"][0]["provider_status"] == "accepted"
    assert payload["debug_records"][0]["job_url"] == "https://example.com/1"
    assert payload["debug_records"][0]["ranking_fit_label"] == "strong"
    assert payload["debug_records"][0]["reranker_fit_label"] == "strong"
    assert payload["debug_records"][0]["decision_chain"]["primary_fit"]["source"] == "reranker"


def test_worker_persists_cv_generation_debug_coverage_accounting():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 5,
        "passed_filter": 3,
        "ranked": 2,
        "cvs_generated": 1,
        "cv_generation_debug_records": [
            {
                "job_url": "https://example.com/1",
                "status": "accepted",
                "ranking_fit_label": "strong",
                "fit_classification": "strong",
                "decision_chain": {},
                "evidence_used": [],
                "gap_summary": {"matched": ["SQL"]},
                "structured_cv_initial": {"schema_version": "cv_doc_v1"},
                "validation_initial": {"valid": True, "missing_sections": [], "grounding_violations": [], "skill_violations": [], "warnings": []},
                "repair_attempt": {"performed": False, "missing_sections": []},
                "structured_cv_final": {"schema_version": "cv_doc_v1"},
                "markdown_final": "# CV",
                "error": None,
            },
            {
                "job_url": "",
                "status": "skipped_fit_gate",
                "ranking_fit_label": "skip",
                "fit_classification": "skip",
                "decision_chain": {},
                "evidence_used": [],
                "gap_summary": {"matched": [], "missing": ["SQL"]},
                "structured_cv_initial": None,
                "validation_initial": None,
                "repair_attempt": {"performed": False, "missing_sections": []},
                "structured_cv_final": None,
                "markdown_final": None,
                "error": None,
            },
        ],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_cv_generation_debug") as mock_store_debug:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(mock_store_debug.call_args.args[1])
    assert payload["attempted_generation_jobs_total"] == 1
    assert payload["non_attempted_ranked_jobs_total"] == 1
    assert payload["omission_reason_counts"] == {"skipped_fit_gate": 1}
    assert payload["snapshot_complete"] is True

def test_worker_persists_review_item_id_for_review_required_debug_rows():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.run_mode = "run_all"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 2,
        "passed_filter": 2,
        "ranked": 2,
        "cvs_generated": 0,
        "cv_generation_debug_records": [
            {
                "job_url": "",
                "job_title": "Missing URL Role",
                "rank": 1,
                "status": "review_required",
                "ranking_fit_label": "strong",
                "fit_classification": "strong",
                "decision_chain": {},
                "evidence_used": [],
                "gap_summary": {"missing": ["sql"]},
                "structured_cv_initial": {"schema_version": "cv_doc_v1"},
                "validation_initial": {"valid": True, "missing_sections": [], "grounding_violations": [], "skill_violations": [], "warnings": []},
                "repair_attempt": {"performed": False, "missing_sections": []},
                "structured_cv_final": {"schema_version": "cv_doc_v1"},
                "markdown_final": "# CV",
                "error": {"message": "Manual review required."},
            },
        ],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_cv_generation_debug") as mock_store_debug:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(mock_store_debug.call_args.args[1])
    assert payload["debug_records"][0]["status"] == "review_required"
    assert str(payload["debug_records"][0].get("review_item_id") or "").startswith("ri_")


def test_worker_persists_cv_generation_debug_coverage_for_reranker_blocked_rows():
    """@proves trigger_run_management.reranker-fit-authority
    @proves inspection_debugging.quality-metrics-diagnostics
    """
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.run_mode = "manual_staged"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 5,
        "passed_filter": 3,
        "ranked": 3,
        "cvs_generated": 1,
        "cv_generation_debug_records": [
            {
                "job_url": "https://example.com/1",
                "status": "accepted",
                "ranking_fit_label": "stretch",
                "fit_classification": "stretch",
                "decision_chain": {},
                "evidence_used": [],
                "gap_summary": {"matched": ["SQL"]},
                "structured_cv_initial": {"schema_version": "cv_doc_v1"},
                "validation_initial": {"valid": True, "missing_sections": [], "grounding_violations": [], "skill_violations": [], "warnings": []},
                "repair_attempt": {"performed": False, "missing_sections": []},
                "structured_cv_final": {"schema_version": "cv_doc_v1"},
                "markdown_final": "# CV",
                "error": None,
            }
        ],
        "cv_analysis_results": [
            {
                "job_url": "https://example.com/1",
                "status": "ready_for_generation",
                "analysis_reuse_status": "reused_exact_match",
            },
            {
                "job_url": "",
                "status": "blocked_by_reranker_fit",
                "analysis_reuse_status": "not_run_reranker_skip",
            },
            {
                "job_url": "https://example.com/3",
                "status": "blocked_by_reranker_fit",
                "analysis_reuse_status": "not_run_reranker_skip",
            },
        ],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_cv_generation_debug") as mock_store_debug:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(mock_store_debug.call_args.args[1])
    assert payload["attempted_generation_jobs_total"] == 1
    assert payload["non_attempted_ranked_jobs_total"] == 2
    assert payload["omission_reason_counts"] == {"blocked_by_reranker_fit": 2}
    assert payload["snapshot_complete"] is False


def test_worker_persists_stage_transition_artifacts_json_on_success():
    """@proves trigger_run_management.shared-stage-progress
    @proves inspection_debugging.stage-transition-diagnostics
    @proves pipeline_performance.large-runs-avoid-some-row-scaled-layer-4-event-noise-by-relying-more-on-aggregate-stage-summaries-plus-stage-owned-artifacts
    """
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 5,
        "passed_filter": 3,
        "ranked": 2,
        "cvs_generated": 1,
        "stage_transition_artifacts": {
            "schema_version": "stage_transition_artifacts_v2",
            "stages": {
                "normalize": {
                    "stage_id": "normalize",
                    "status": "completed",
                    "input_counts": {"raw_jobs": 5},
                    "output_counts": {"normalized_jobs": 4},
                    "decision_summary": {},
                    "inputs_sample": [],
                    "outputs_sample": [],
                    "dropped_or_changed_sample": [],
                },
                "ranking": {
                    "stage_id": "ranking",
                    "status": "completed",
                    "input_counts": {"ranking_inputs": 3},
                    "output_counts": {"ranked_jobs": 2},
                    "decision_summary": {},
                    "inputs_sample": [],
                    "outputs_sample": [],
                    "dropped_or_changed_sample": [],
                },
            },
        },
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition, \
       patch("fitcv_cp.worker_job.persist_terminal_run_artifact_mirror") as mock_persist_mirror:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(
        mock_commit_transition.call_args.kwargs["compatibility_fields"]["stage_transition_artifacts_json"]
    )
    assert payload["run_id"] == "r1"
    assert payload["status"] == "succeeded"
    assert payload["snapshot_complete"] is True
    assert payload["degradation_reason"] == ""
    assert payload["artifacts"]["schema_version"] == "stage_transition_artifacts_v2"
    assert payload["artifacts"]["stages"]["normalize"]["input_counts"]["raw_jobs"] == 5
    assert payload["artifacts"]["stages"]["ranking"]["output_counts"]["ranked_jobs"] == 2
    mock_persist_mirror.assert_called_once_with(run_id="r1")

def test_execute_pipeline_run_loads_dotenv_defaults_before_pipeline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("FITCV_LLM_API_KEY=test-dotenv-key\n", encoding="utf-8")
    monkeypatch.delenv("FITCV_LLM_API_KEY", raising=False)

    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None

    def _assert_env(*args, **kwargs):
        assert os.environ.get("FITCV_LLM_API_KEY") == "test-dotenv-key"
        return {"run_id": "r1", "total_jobs": 0, "passed_filter": 0, "ranked": 0, "cvs_generated": 0}

    from fitcv_cp.env_defaults import load_dotenv_defaults as _real_load_dotenv_defaults

    with patch(
        "fitcv_cp.worker_job.resolve_backend_runtime",
        return_value=BackendRuntime(
            backend_type="sqlite",
            sqlite_path="data/fitcv_cp.sqlite3",
        ),
    ), patch(
        "fitcv_cp.worker_job._get_bq",
        side_effect=RuntimeError("should not build remote client in sqlite mode"),
    ), patch(
        "fitcv_cp.worker_job.get_run",
        return_value=mock_run,
    ), patch(
        "fitcv_cp.worker_job.resolve_candidate_profile_path",
        return_value=Path("missing-profile.yaml"),
    ), patch(
        "fitcv_cp.worker_job.run_pipeline",
        side_effect=_assert_env,
    ), patch(
        "fitcv_cp.worker_job.load_dotenv_defaults",
        wraps=_real_load_dotenv_defaults,
    ) as mock_load_dotenv_defaults:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    mock_load_dotenv_defaults.assert_called_once_with()


def test_execute_cv_regenerate_once_loads_dotenv_defaults_before_work(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fitcv_cp.worker_job import execute_cv_regenerate_once
    from fitcv_cp.env_defaults import load_dotenv_defaults as _real_load_dotenv_defaults

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("FITCV_LLM_API_KEY=test-dotenv-key\n", encoding="utf-8")
    (tmp_path / ".env.yaml").write_text(
        "some_key: value\npaths:\n  candidate_profile: missing-candidate-profile.yaml\n",
        encoding="utf-8",
    )
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "cv.yaml").write_text(
        "cv:\n"
        "  preset: europass\n"
        "  generation:\n"
        "    model: cx/gpt-5.4-mini\n"
        "    prompt_version: v1\n"
        "  composition:\n"
        "    summary:\n"
        "      enabled: true\n"
        "  validation:\n"
        "    max_pages: 2\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("FITCV_LLM_API_KEY", raising=False)

    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="run-regen-dotenv",
        status=RunStatus.AWAITING_CONTINUE,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps({"name": "Candidate"}),
        effective_settings_json="{}",
        cv_generation_debug_json=json.dumps(
            {
                "cv_generation_debug_records": [
                    {
                        "job_url": "https://example.com/job-1",
                        "status": "review_required",
                        "markdown_full": "# Draft 1",
                    }
                ]
            },
            ensure_ascii=False,
        ),
    )

    def _capture_reserve(*args, **kwargs):
        assert os.environ.get("FITCV_LLM_API_KEY") == "test-dotenv-key"
        return {"version_id": "cv-dotenv", "generation_status": "pending", "idempotent_replay": False}

    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch(
             "fitcv_cp.worker_job.resolve_backend_runtime",
             return_value=BackendRuntime(
                 backend_type="sqlite",
                 sqlite_path="data/fitcv_cp.sqlite3",
             ),
         ), \
         patch("fitcv_cp.worker_job.list_run_structured_jobs", return_value=[{
             "run_job_id": "run-job-dotenv", "job_url": "https://example.com/job-1", "title": "Role"
         }]), \
         patch("fitcv_cp.worker_job.reserve_cv_regeneration", side_effect=_capture_reserve), \
         patch("fitcv_cp.worker_job.update_cv_version", return_value={
             "generation_status": "generated", "content_checksum": "checksum"
         }), \
         patch("fitcv_cp.worker_job.insert_cv_evaluation_row"), \
         patch("fitcv_cp.worker_job.update_cv_evaluation"), \
         patch("fitcv_cp.worker_job.insert_cv_review_event"), \
         patch("fitcv_cp.worker_job._run_langgraph_regeneration", return_value=(
             {"status": "ready_for_generation", "fit_classification": "strong"},
             {"status": "accepted", "fit_classification": "strong", "markdown_final": "# CV"},
         )), \
         patch("fitcv_cp.worker_job.append_event"), \
         patch("fitcv_cp.worker_job.load_dotenv_defaults", wraps=_real_load_dotenv_defaults) as mock_load_dotenv_defaults:
        execute_cv_regenerate_once(
            run_id="run-regen-dotenv",
            job_url="https://example.com/job-1",
            actor="operator",
            note="retry",
        )

    mock_load_dotenv_defaults.assert_called_once_with()

def test_stage_transition_payload_marks_failed_partial_snapshot_with_reason() -> None:
    summary = {
        "run_id": "r1",
        "stage_transition_artifacts": {
            "schema_version": "stage_transition_artifacts_v6",
            "stages": {
                "normalize": {"status": "completed"},
                "enrich": {"status": "completed"},
                "rule_filter": {"status": "not_reached"},
            },
        },
    }
    from fitcv_cp.worker_job import _build_stage_transition_artifacts_payload
    payload = json.loads(
        _build_stage_transition_artifacts_payload(
            run_id="r1",
            summary=summary,
            finished_at=datetime.datetime.now(datetime.timezone.utc),
            run_status=RunStatus.FAILED,
            degradation_reason="partial_snapshot",
        )
    )
    assert payload["status"] == "failed"
    assert payload["snapshot_complete"] is False
    assert payload["degradation_reason"] == "partial_snapshot"


def test_worker_records_cv_generation_failure_after_ranking():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.run_mode = "run_all"
    mock_run.checkpoint_payload_json = json.dumps({"checkpoint_payload": {"resume_token": "preserve"}})

    summary = {
        "run_id": "r1",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 0,
        "cv_generation_debug_records": [],
        "stage_transition_artifacts": {
            "schema_version": "stage_transition_artifacts_v6",
            "stages": {
                "ranking": {"status": "completed"},
                "cv_generation": {
                    "status": "failed",
                    "error_code": "handoff_contract_failed",
                    "error_message": "incomplete_stage6_handoff",
                    "decision_summary": {
                        "handoff_contract_failed": 1,
                        "failure_code": "incomplete_stage6_handoff",
                    },
                },
            },
        },
        "_deferred_reusable_stage_entries": [
            {"scope": "succeeded", "payload": {"ai_score": 0.9}}
        ],
    }

    with patch("fitcv_cp.worker_job.run_pipeline", return_value=summary) as mock_run_pipeline, \
         patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.update_run_status") as mock_update_status, \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition, \
         patch("fitcv_cp.worker_job.store_reusable_stage_results") as mock_store_reuse, \
         patch("fitcv_cp.worker_job.update_run_checkpoint") as mock_update_checkpoint, \
         patch("fitcv_cp.worker_job.update_run_progress") as mock_update_progress:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    failure_call = mock_commit_transition.call_args
    assert failure_call.kwargs["status"] == RunStatus.FAILED
    assert failure_call.kwargs["error_stage"] == "cv_generation"
    assert failure_call.kwargs["error_message"] == "incomplete_stage6_handoff"
    checkpoint = failure_call.kwargs["checkpoint"]
    assert checkpoint["checkpoint_status"] == "failed"
    assert checkpoint["next_stage"] == "cv_generation"
    assert checkpoint["last_completed_stage"] == "ranking"
    assert checkpoint["completed_stages"] == [
        "normalize", "enrich", "rule_filter", "shortlist", "ranking"
    ]
    assert checkpoint["checkpoint_payload_json"] == mock_run.checkpoint_payload_json
    assert mock_run_pipeline.call_args.kwargs["defer_reuse_publication"] is True
    assert mock_run_pipeline.call_args.kwargs["embedding_credential_store_only"] is True
    mock_store_reuse.assert_not_called()
    mock_update_progress.assert_not_called()


def test_worker_persists_settings_used_json_on_success():
    """@proves settings_system.settings-used-exports
    @proves inspection_debugging.settings-used-export
    @proves inspection_debugging.prompt-provenance-diagnostics
    """
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = json.dumps({
        "pipeline": {"final_top_n": 10},
        "cv": {"generation": {"model": "cx/gpt-5.4-mini"}},
        "prompts_runtime": {
            "enrich": {
                "extraction": {
                    "prompt_id": "enrich.extraction.v1",
                    "version": "v1",
                    "template_path": "src/fitcv/prompts/templates/enrich_extraction_v1.md",
                }
            }
        },
    })
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 5,
        "passed_filter": 3,
        "ranked": 2,
        "cvs_generated": 1,
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_settings_used") as mock_store_settings:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(mock_store_settings.call_args.args[1])
    assert payload["run_id"] == "r1"
    assert payload["settings_schema_version"] == "settings_used_v2"
    assert payload["data_plane"]["runtime_mode"] == "full"
    assert payload["data_plane"]["artifact_backend"] == "sqlite_json"
    assert payload["replay_context"]["replay_mode"] == "strict"
    assert payload["replay_context"]["replay_source_run_id"] == "r1"
    assert payload["replay_context"]["policy_registry_version"] == "policy_registry.v1"
    assert "late_stage_mode" not in payload
    assert payload["effective_settings"]["pipeline"]["final_top_n"] == 10
    assert payload["sources"]["config_path"] == ".env.yaml"
    assert payload["sources"]["effective_settings_snapshot_present"] is True
    assert payload["sources"]["prompts_runtime"]["enrich"]["extraction"]["prompt_id"] == "enrich.extraction.v1"


def test_worker_settings_used_export_canonicalizes_legacy_compatibility_keys():
    """@proves settings_system.settings-used-exports"""
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = json.dumps({
        "vector_top_n": 40,
        "rerank_top_n": 15,
        "cv_generation_model": "legacy-model",
        "cv_max_pages": 3,
        "runtime_inputs": {
            "system_settings_snapshot": {
                "maximum_attempts": 4,
                "initial_backoff_seconds": 12,
                "revision": 7,
            }
        },
        "pipeline": {"vector_search_top_n": 50, "ai_score_top_n": 10, "final_top_n": 5},
        "cv": {"generation": {"model": "cx/gpt-5.4-mini"}, "validation": {"max_pages": 2}},
        "prompts_runtime": {
            "ranking": {"ai_score": {"prompt_id": "ranking.ai_score.v1", "template_path": "ranking.md"}},
        },
    })
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_settings_used") as mock_store_settings:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(mock_store_settings.call_args.args[1])
    assert "vector_top_n" not in payload["effective_settings"]
    assert "rerank_top_n" not in payload["effective_settings"]
    assert "cv_generation_model" not in payload["effective_settings"]
    assert "cv_max_pages" not in payload["effective_settings"]
    assert payload["compatibility_projection"]["vector_top_n"] == 40
    assert payload["compatibility_projection"]["rerank_top_n"] == 15
    assert payload["compatibility_projection"]["cv_generation_model"] == "legacy-model"
    assert payload["compatibility_projection"]["cv_max_pages"] == 3
    assert payload["effective_settings"]["llm_runtime"] == {"request_start_interval_secs": 0.0}
    assert payload["effective_settings"]["stage_runtime"] == {
        "enrich": {"concurrency": 8},
        "ranking": {"concurrency": 4},
        "cv_generation": {"concurrency": 4},
    }
    assert payload["effective_settings"]["runtime_inputs"]["system_settings_snapshot"] == {
        "maximum_attempts": 4,
        "initial_backoff_seconds": 12,
        "revision": 7,
    }

def test_worker_settings_used_snapshot_materializes_ranking_concurrency_from_canonical_stage_runtime() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = json.dumps({
        "pipeline": {"vector_search_top_n": 50, "ai_score_top_n": 10, "final_top_n": 5},
        "stage_runtime": {"ranking": {"concurrency": 6}},
    })
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_settings_used") as mock_store_settings:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(mock_store_settings.call_args.args[1])
    assert payload["effective_settings"]["stage_runtime"]["ranking"]["concurrency"] == 6


def test_worker_settings_used_persistence_failure_does_not_fail_run():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = json.dumps({"pipeline": {"final_top_n": 10}})
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_settings_used", side_effect=RuntimeError("settings snapshot boom")), \
       patch("fitcv_cp.worker_job.update_run_status"), \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    assert mock_commit_transition.call_args.kwargs["status"] is RunStatus.SUCCEEDED


def test_worker_retries_missing_settings_used_artifact_once() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = json.dumps({"pipeline": {"final_top_n": 10}})
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    persisted_missing = MagicMock(
        effective_settings_json=json.dumps({"pipeline": {"final_top_n": 10}}, ensure_ascii=False),
        cv_generation_debug_json=json.dumps({"debug_records": []}, ensure_ascii=False),
        stage_transition_artifacts_json=json.dumps({"artifacts": {}}, ensure_ascii=False),
        settings_used_json="",
    )

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", side_effect=[mock_run, mock_run, persisted_missing]), \
       patch("fitcv_cp.worker_job.update_run_settings_used") as mock_store_settings:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    assert mock_store_settings.call_count == 2


def test_worker_lifecycle_commit_failure_records_terminal_failure():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
        "stage_transition_artifacts": {"schema_version": "stage_transition_artifacts_v2", "stages": {}},
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_stage_transition_artifacts"), \
       patch("fitcv_cp.worker_job.update_run_status"), \
       patch("fitcv_cp.worker_job.append_event", return_value={"persistence_status": "persisted"}) as append_event, \
       patch(
           "fitcv_cp.worker_job.commit_run_lifecycle_transition",
           side_effect=[RuntimeError("stage artifacts boom"), {}],
       ) as mock_commit_transition:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    assert mock_commit_transition.call_args.kwargs["status"] is RunStatus.SUCCEEDED
    assert any(
        call.args and getattr(call.args[0], "stage", None) == "run_attempt_failure_intent"
        for call in append_event.call_args_list
    )


def test_worker_mapping_suggestions_persistence_failure_appends_warning_event() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.checkpoint_payload_json = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
        "mapping_suggestions": [{"alias": "gcp", "canonical": "google cloud"}],
        "completed_stages": ["normalize", "enrich"],
        "last_completed_stage": "enrich",
        "stage_transition_artifacts": {
            "artifacts": {"stages": {"enrich": {"status": "completed"}}}
        },
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_mapping_suggestions", side_effect=RuntimeError("missing column")), \
       patch("fitcv_cp.worker_job.append_event", return_value={"persistence_status": "persisted"}) as append_mock, \
       patch("fitcv_cp.worker_job.update_run_status"), \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    assert mock_commit_transition.call_args.kwargs["status"] is RunStatus.SUCCEEDED
    events = [call.args[0] for call in append_mock.call_args_list if call.args]
    warning_events = [ev for ev in events if getattr(ev, "stage", "") == "snapshot_persist_failed" and getattr(ev, "level", "") == "warning"]
    assert warning_events
    assert any(
        "mapping_suggestions snapshot persistence failed" in str(getattr(ev, "message", ""))
        for ev in warning_events
    )


def test_worker_synonym_proposals_degradation_appends_warning_event() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.checkpoint_payload_json = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
        "mapping_suggestions": [{"alias": "gcp", "canonical": "google cloud"}],
        "completed_stages": ["normalize", "enrich"],
        "last_completed_stage": "enrich",
        "stage_transition_artifacts": {
            "artifacts": {"stages": {"enrich": {"status": "completed"}}}
        },
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_synonym_proposals", return_value={
           "persistence_status": "bundle_only_degraded",
           "degradation_reason": "missing_synonym_proposals_json_column",
       }), \
       patch("fitcv_cp.worker_job._sync_central_synonym_suggestions"), \
       patch("fitcv_cp.worker_job.append_event", return_value={"persistence_status": "persisted"}) as append_mock, \
       patch("fitcv_cp.worker_job.update_run_status"), \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    assert mock_commit_transition.call_args.kwargs["status"] is RunStatus.SUCCEEDED
    events = [call.args[0] for call in append_mock.call_args_list if call.args]
    warning_events = [ev for ev in events if getattr(ev, "stage", "") == "snapshot_persist_failed" and getattr(ev, "level", "") == "warning"]
    assert warning_events
    message = str(getattr(warning_events[-1], "message", ""))
    assert "synonym_proposals snapshot persistence failed" in message
    assert "missing_synonym_proposals_json_column" in message


def test_worker_review_hold_uses_non_null_snapshot_timestamp_for_synonym_and_mapping() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.checkpoint_payload_json = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    mock_run.synonym_proposals_json = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r-review",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 0,
        "mapping_suggestions": [{"field": "skill", "alias": "gcp", "canonical": "google cloud", "confidence": 0.9}],
        "completed_stages": ["normalize", "enrich", "rule_filter", "shortlist", "ranking", "cv_analysis", "cv_generation"],
        "cv_generation_debug_records": [{"status": "review_required", "job_url": "https://example.com/1"}],
        "stage_transition_artifacts": {"artifacts": {"stages": {"enrich": {"status": "completed"}}}},
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
           patch("fitcv_cp.worker_job._sync_central_synonym_suggestions"), \
           patch("fitcv_cp.worker_job.ensure_control_plane_database"), \
           patch("fitcv_cp.worker_job.update_run_mapping_suggestions") as mock_mapping_update, \
       patch("fitcv_cp.worker_job.update_run_synonym_proposals", return_value={"persistence_status": "persisted"}) as mock_syn_update, \
       patch("fitcv_cp.worker_job.update_run_status"), \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        execute_pipeline_run(run_id="r-review", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    assert mock_commit_transition.call_args.kwargs["status"] is RunStatus.SUCCEEDED
    mapping_payload = json.loads(mock_mapping_update.call_args.args[1])
    synonym_payload = json.loads(mock_syn_update.call_args.args[1])
    assert isinstance(mapping_payload.get("created_at"), str) and mapping_payload["created_at"]
    assert isinstance(synonym_payload.get("created_at"), str) and synonym_payload["created_at"]


def test_worker_run_all_keeps_low_risk_review_required_unresolved_when_auto_accept_enabled() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(
        effective_settings_json=json.dumps(
            {"synonym_management": {"auto_accept_ai_action_enabled": True}}
        )
    )
    mock_run.cancel_requested_at = None
    mock_run.checkpoint_payload_json = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    mock_run.synonym_proposals_json = None
    mock_run.run_mode = "run_all"

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r-auto-accept",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 0,
        "completed_stages": ["normalize", "enrich", "rule_filter", "shortlist", "ranking", "cv_analysis", "cv_generation"],
        "cv_generation_debug_records": [
            {"status": "review_required", "job_url": "https://example.com/1", "error": {"stage": "provider", "message": "response unusable"}}
        ],
        "stage_transition_artifacts": {"artifacts": {"stages": {"enrich": {"status": "completed"}}}},
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_status") as mock_update, \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition, \
       patch("fitcv_cp.worker_job.update_run_checkpoint") as mock_checkpoint, \
       patch("fitcv_cp.worker_job.update_run_cv_generation_debug") as mock_debug:
        execute_pipeline_run(run_id="r-auto-accept", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    final_transition = mock_commit_transition.call_args.kwargs
    assert final_transition["status"] is RunStatus.SUCCEEDED
    assert final_transition["checkpoint"]["checkpoint_status"] == "awaiting_review"
    final_summary = final_transition["summary"]
    assert final_summary["review_required_remaining"] == 1
    assert final_summary["review_required_auto_accepted"] == 0
    assert json.loads(mock_debug.call_args.args[1])["debug_records"][0]["status"] == "review_required"


def test_worker_run_all_keeps_awaiting_review_for_high_risk_review_required() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(
        effective_settings_json=json.dumps(
            {"synonym_management": {"auto_accept_ai_action_enabled": True}}
        )
    )
    mock_run.cancel_requested_at = None
    mock_run.checkpoint_payload_json = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    mock_run.synonym_proposals_json = None
    mock_run.run_mode = "run_all"

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r-high-risk-review",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 0,
        "completed_stages": ["normalize", "enrich", "rule_filter", "shortlist", "ranking", "cv_analysis", "cv_generation"],
        "cv_generation_debug_records": [
            {"status": "review_required", "job_url": "https://example.com/1", "error": {"stage": "validation", "message": "validation failed"}}
        ],
        "stage_transition_artifacts": {"artifacts": {"stages": {"enrich": {"status": "completed"}}}},
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_status") as mock_update, \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition, \
       patch("fitcv_cp.worker_job.update_run_checkpoint") as mock_checkpoint:
        execute_pipeline_run(run_id="r-high-risk-review", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    final_transition = mock_commit_transition.call_args.kwargs
    assert final_transition["status"] is RunStatus.SUCCEEDED
    assert final_transition["checkpoint"]["checkpoint_status"] == "awaiting_review"


def test_worker_run_all_awaiting_review_persists_pending_review_snapshots() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(
        effective_settings_json=json.dumps(
            {"synonym_management": {"auto_accept_ai_action_enabled": True}}
        )
    )
    mock_run.cancel_requested_at = None
    mock_run.checkpoint_payload_json = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    mock_run.synonym_proposals_json = None
    mock_run.run_mode = "run_all"

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r-awaiting-review-persist",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 0,
        "completed_stages": ["normalize", "enrich", "rule_filter", "shortlist", "ranking", "cv_analysis", "cv_generation"],
        "cv_generation_debug_records": [
            {"status": "review_required", "job_url": "https://example.com/1", "error": {"stage": "validation", "message": "validation failed"}}
        ],
        "mapping_suggestions": [{"field": "skill", "alias": "py", "canonical": "python", "confidence": 0.8}],
        "stage_transition_artifacts": {"artifacts": {"stages": {"enrich": {"status": "completed"}}}},
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_status") as mock_update_status, \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition, \
       patch("fitcv_cp.worker_job.update_run_checkpoint") as mock_update_checkpoint, \
       patch("fitcv_cp.worker_job.update_run_results_export") as mock_store_export, \
       patch("fitcv_cp.worker_job.update_run_settings_used") as mock_store_settings, \
       patch("fitcv_cp.worker_job.update_run_stage_transition_artifacts") as mock_store_stage_artifacts:
        execute_pipeline_run(run_id="r-awaiting-review-persist", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    final_transition = mock_commit_transition.call_args.kwargs
    assert final_transition["status"] is RunStatus.SUCCEEDED
    assert final_transition["checkpoint"]["checkpoint_status"] == "awaiting_review"
    assert mock_store_export.called
    assert mock_store_settings.called
    stage_payload = json.loads(
        final_transition["compatibility_fields"]["stage_transition_artifacts_json"]
    )
    assert stage_payload["status"] == "succeeded"
    assert stage_payload["snapshot_complete"] is True
    assert stage_payload["degradation_reason"] == ""
    assert isinstance(stage_payload.get("created_at"), str) and stage_payload["created_at"]

def test_worker_run_all_routes_synonym_auto_accept_to_central_queue() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(
        effective_settings_json=json.dumps(
            {
                "skill_synonyms": {},
                "synonym_management": {
                    "propose_enabled": True,
                    "apply_approved_enabled": True,
                    "auto_triage_recommendation_enabled": True,
                    "triage_recommendation_reuse_enabled": True,
                    "auto_accept_suggestions_enabled": True,
                    "auto_accept_ai_action_enabled": True,
                },
            }
        )
    )
    mock_run.cancel_requested_at = None
    mock_run.checkpoint_payload_json = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    mock_run.synonym_proposals_json = None
    mock_run.run_mode = "run_all"

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r-auto-synonym",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
        "mapping_suggestions": [
            {"field": "skill", "alias": "gcp", "canonical": "google cloud", "confidence": 0.91, "must_have_skill": "gcp"}
        ],
        "completed_stages": ["normalize", "enrich", "rule_filter", "shortlist", "ranking", "cv_analysis", "cv_generation"],
        "last_completed_stage": "cv_generation",
        "stage_transition_artifacts": {"artifacts": {"stages": {"enrich": {"status": "completed"}}}},
        "cv_generation_debug_records": [],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job._sync_central_synonym_suggestions") as sync_mock, \
       patch("fitcv_cp.worker_job._persist_global_skill_synonyms_map"), \
       patch("fitcv_cp.worker_job._load_global_skill_synonyms_map", return_value={}), \
       patch("fitcv_cp.worker_job.update_run_effective_settings"), \
       patch("fitcv_cp.worker_job.update_run_synonym_proposals", return_value={"persistence_status": "persisted"}) as mock_syn_update, \
       patch("fitcv_cp.worker_job.update_run_status"), \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        execute_pipeline_run(run_id="r-auto-synonym", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    assert mock_commit_transition.call_args.kwargs["status"] is RunStatus.SUCCEEDED
    synonym_payload = json.loads(mock_syn_update.call_args.args[1])
    proposals = list(synonym_payload.get("proposals") or [])
    assert proposals
    assert proposals[0]["recommended_action"] == "approve"
    assert proposals[0]["proposal_status"] == "proposed_unreviewed"
    sync_mock.assert_called_once()
    trace_summary = dict((synonym_payload.get("synonym_proposals_trace") or {}).get("trace_summary") or {})
    assert int(trace_summary.get("triage_recommendation_generated_total") or 0) >= 1
    assert "auto_apply_recommendation_applied" not in trace_summary
    assert "auto_promote_global_skip_reason" not in trace_summary

def test_worker_run_all_does_not_execute_synonym_automation_when_disabled() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(
        effective_settings_json=json.dumps(
            {
                "skill_synonyms": {},
                "synonym_management": {
                    "propose_enabled": True,
                    "apply_approved_enabled": True,
                    "auto_accept_suggestions_enabled": False,
                    "auto_triage_recommendation_enabled": False,
                    "triage_recommendation_reuse_enabled": True,
                    "auto_accept_ai_action_enabled": True,
                },
            }
        )
    )
    mock_run.cancel_requested_at = None
    mock_run.checkpoint_payload_json = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    mock_run.synonym_proposals_json = None
    mock_run.run_mode = "run_all"

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r-auto-synonym-disabled",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
        "mapping_suggestions": [
            {"field": "skill", "alias": "gcp", "canonical": "google cloud", "confidence": 0.91, "must_have_skill": "gcp"}
        ],
        "completed_stages": ["normalize", "enrich", "rule_filter", "shortlist", "ranking", "cv_analysis", "cv_generation"],
        "last_completed_stage": "cv_generation",
        "stage_transition_artifacts": {"artifacts": {"stages": {"enrich": {"status": "completed"}}}},
        "cv_generation_debug_records": [],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job._sync_central_synonym_suggestions"), \
       patch("fitcv_cp.worker_job._persist_global_skill_synonyms_map"), \
       patch("fitcv_cp.worker_job._load_global_skill_synonyms_map", return_value={}), \
       patch("fitcv_cp.worker_job.update_run_effective_settings"), \
       patch("fitcv_cp.worker_job.append_event", return_value={"persistence_status": "persisted"}) as append_mock, \
       patch("fitcv_cp.worker_job.update_run_synonym_proposals", return_value={"persistence_status": "persisted"}) as mock_syn_update, \
       patch("fitcv_cp.worker_job.update_run_status"), \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        execute_pipeline_run(run_id="r-auto-synonym-disabled", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    assert mock_commit_transition.call_args.kwargs["status"] is RunStatus.SUCCEEDED
    synonym_payload = json.loads(mock_syn_update.call_args.args[1])
    proposals = list(synonym_payload.get("proposals") or [])
    assert proposals
    assert proposals[0].get("recommended_action") is None
    assert proposals[0]["proposal_status"] == "proposed_unreviewed"
    trace_summary = dict((synonym_payload.get("synonym_proposals_trace") or {}).get("trace_summary") or {})
    assert int(trace_summary.get("triage_recommendation_generated_total") or 0) == 0
    assert "auto_apply_recommendation_applied" not in trace_summary
    assert "auto_promote_global_applied" not in trace_summary
    automation_stages = {
        "synonym_proposal_triage_completed",
        "synonym_proposal_auto_apply_completed",
        "synonym_proposal_promoted_global",
    }
    emitted = [call.args[0] for call in append_mock.call_args_list if call.args]
    assert not any(getattr(ev, "stage", "") in automation_stages for ev in emitted)


def test_worker_debug_snapshot_persistence_failure_does_not_fail_run():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
        "cv_generation_debug_records": [],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_cv_generation_debug", side_effect=RuntimeError("debug snapshot boom")), \
       patch("fitcv_cp.worker_job.update_run_status"), \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    assert mock_commit_transition.call_args.kwargs["status"] is RunStatus.SUCCEEDED


def test_worker_cv_generation_debug_json_truncates_large_markdown_but_keeps_core_fields():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    large_markdown = "# CV\n" + ("x" * 20000)
    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
        "cv_generation_debug_records": [
            {
                "job_url": "https://example.com/1",
                "job_title": "Data Engineer",
                "status": "accepted",
                "fit_classification": "strong",
                "evidence_used": [{"evidence_type": "experience_entry", "source_ref": "experience[0]", "name": "Data Engineer"}],
                "gap_summary": {"matched": ["SQL"]},
                "structured_cv_initial": {"schema_version": "cv_doc_v1"},
                "validation_initial": {"valid": True, "missing_sections": [], "grounding_violations": [], "skill_violations": [], "warnings": []},
                "repair_attempt": {"performed": False, "missing_sections": []},
                "structured_cv_final": {"schema_version": "cv_doc_v1"},
                "markdown_final": large_markdown,
                "error": None,
            }
        ],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_cv_generation_debug") as mock_store_debug:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(mock_store_debug.call_args.args[1])
    record = payload["debug_records"][0]
    assert record["job_url"] == "https://example.com/1"
    assert record["status"] == "accepted"
    assert record["evidence_used"] == [{"evidence_type": "experience_entry", "source_ref": "experience[0]", "name": "Data Engineer"}]
    assert record["markdown_full"] == large_markdown
    assert record["markdown_preview"].endswith("...[truncated]")
    assert len(record["markdown_preview"]) < len(large_markdown)
    assert record["markdown_final"] == record["markdown_preview"]
    assert len(record["markdown_final"]) < len(large_markdown)



def test_worker_cv_generation_debug_json_preserves_evidence_selection_summary():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None

    summary_payload = {
        "selected_evidence_ids": ["exp-1"],
        "selected_evidence_count": 1,
        "fallback_used": False,
        "hybrid_alignment": {
            "responsibility_alignment": {"lexical_weight": 0.25, "semantic_weight": 0.75},
        },
    }
    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
        "cv_generation_debug_records": [
            {
                "job_url": "https://example.com/1",
                "job_title": "Data Engineer",
                "status": "accepted",
                "fit_classification": "strong",
                "evidence_used": [{"evidence_type": "experience_entry", "source_ref": "experience[0]", "name": "Data Engineer"}],
                "evidence_selection_summary": summary_payload,
                "gap_summary": {"matched": ["SQL"]},
                "structured_cv_initial": {"schema_version": "cv_doc_v1"},
                "validation_initial": {"valid": True, "missing_sections": [], "grounding_violations": [], "skill_violations": [], "warnings": []},
                "repair_attempt": {"performed": False, "missing_sections": []},
                "structured_cv_final": {"schema_version": "cv_doc_v1"},
                "markdown_final": "# CV",
                "error": None,
            }
        ],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_cv_generation_debug") as mock_store_debug:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(mock_store_debug.call_args.args[1])
    record = payload["debug_records"][0]
    assert record["evidence_selection_summary"]["selected_evidence_ids"] == ["exp-1"]
    assert record["evidence_selection_summary"]["selected_evidence_count"] == 1
    assert record["evidence_selection_summary"]["hybrid_alignment"]["responsibility_alignment"]["semantic_weight"] == 0.75
def test_worker_marks_failed_on_exception():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    with patch("fitcv_cp.worker_job.run_pipeline", side_effect=RuntimeError("boom")), \
         patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.update_run_status") as mock_update_status, \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition, \
         patch("fitcv_cp.worker_job.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json",
                             config_path=".env.yaml")
    mock_commit_transition.assert_not_called()
    append_mock.assert_called()
    assert any(
        getattr(call.args[0], "stage", None) == "run_attempt_failure_intent"
        for call in append_mock.call_args_list
        if call.args
    )


def test_worker_failure_terminalizes_normalized_stages_without_progress_summary() -> None:
    now = datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc)
    run = PipelineRun(
        run_id="r1",
        status=RunStatus.RUNNING,
        triggered_by="tester",
        trigger_source="test",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now,
        cancel_requested_at=None,
    )
    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job.run_pipeline", side_effect=RuntimeError("boom")), \
         patch("fitcv_cp.worker_job.update_run_status"), \
         patch("fitcv_cp.worker_job.append_event", return_value={"persistence_status": "persisted"}), \
         patch("fitcv_cp.worker_job.persist_terminal_run_artifact_mirror"), \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        execute_pipeline_run(run_id="r1", jobs_path="data/jobs.json", config_path=".env.yaml")

    mock_commit_transition.assert_not_called()


def test_worker_error_event_has_correct_level():
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    with patch("fitcv_cp.worker_job.run_pipeline", side_effect=RuntimeError("boom")), \
         patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.append_event", return_value={"persistence_status": "persisted"}) as append_mock:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json",
                             config_path=".env.yaml")
    events = [call.args[0] for call in append_mock.call_args_list if call.args]
    assert any(
        getattr(ev, "level", "") == "error" and getattr(ev, "stage", "") == "run_attempt_failure_intent"
        for ev in events
    )


def test_worker_uses_effective_settings_snapshot():
    """Worker must use stored effective_settings_json without rebuilding runtime config."""
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    effective = {"pipeline": {"final_top_n": 5}, "gcp_project": "p"}
    mock_run = MagicMock()
    mock_run.effective_settings_json = json.dumps(effective)
    mock_run.cancel_requested_at = None

    with patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.run_pipeline", return_value={
             "total_jobs": 5, "passed_filter": 3, "ranked": 2, "cvs_generated": 1
         }) as mock_pipeline, \
         patch("fitcv_cp.worker_job._get_bq", return_value=client):
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json",
                             config_path=".env.yaml")

    call_kwargs = mock_pipeline.call_args[1]
    assert call_kwargs.get("config") is not None
    assert call_kwargs["config"]["pipeline"]["final_top_n"] == 5


def test_worker_falls_back_to_config_path_if_no_snapshot():
    """If effective_settings_json is None, worker falls back to config_path."""
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = None
    mock_run.cancel_requested_at = None

    with patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.run_pipeline", return_value={
             "total_jobs": 0, "passed_filter": 0, "ranked": 0, "cvs_generated": 0
         }) as mock_pipeline, \
         patch("fitcv_cp.worker_job._get_bq", return_value=client):
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json",
                             config_path=".env.yaml")

    call_kwargs = mock_pipeline.call_args[1]
    assert call_kwargs.get("config") is None


def test_worker_passes_control_plane_run_id_to_pipeline():
    """Worker must pass the admin run_id into the pipeline for downstream joins."""
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = None
    mock_run.cancel_requested_at = None

    with patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.run_pipeline", return_value={
             "run_id": "r1", "total_jobs": 0, "passed_filter": 0, "ranked": 0, "cvs_generated": 0
         }) as mock_pipeline, \
         patch("fitcv_cp.worker_job._get_bq", return_value=client):
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json",
                             config_path=".env.yaml")

    call_kwargs = mock_pipeline.call_args[1]
    assert call_kwargs["run_id"] == "r1"


def test_worker_manual_staged_run_pauses_and_persists_checkpoint() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = None
    mock_run.cancel_requested_at = None
    mock_run.run_mode = "manual_staged"
    mock_run.next_stage = "enrich"
    mock_run.checkpoint_payload_json = None
    mock_run.started_at = None

    with patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.run_pipeline", return_value={
             "run_id": "r1",
             "paused_after_stage": "enrich",
             "next_stage": "rule_filter",
             "completed_stages": ["normalize", "enrich"],
             "checkpoint_payload": {"enriched": []},
             "stage_transition_artifacts": {"schema_version": "stage_transition_artifacts_v3", "stages": {}},
             "total_jobs": 5,
             "passed_filter": 0,
             "ranked": 0,
             "cvs_generated": 0,
         }) as mock_pipeline, \
         patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        execute_pipeline_run(run_id="r1", jobs_path="data/jobs.json", config_path=".env.yaml")

    call_kwargs = mock_pipeline.call_args.kwargs
    assert call_kwargs["start_stage"] == "enrich"
    assert call_kwargs["stop_after_stage"] == "enrich"
    transition = mock_commit_transition.call_args.kwargs
    assert transition["status"] is RunStatus.AWAITING_CONTINUE
    assert transition["checkpoint"]["checkpoint_status"] == "awaiting_continue"
    assert transition["compatibility_fields"]["stage_transition_artifacts_json"]


def test_worker_manual_checkpoint_publishes_awaiting_after_all_projections() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    run = PipelineRun(
        run_id="r-checkpoint-order",
        status=RunStatus.QUEUED,
        triggered_by="tester",
        trigger_source="test",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=datetime.datetime.now(datetime.timezone.utc),
        run_mode="manual_staged",
        next_stage="enrich",
    )
    events: list[str] = []

    def record_transition(_run_id: str, **kwargs: object) -> None:
        status = kwargs.get("status")
        checkpoint = kwargs.get("checkpoint")
        events.append(f"atomic:{status.value}:{checkpoint['checkpoint_status']}")

    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job.run_pipeline", return_value={
             "run_id": "r-checkpoint-order",
             "paused_after_stage": "enrich",
             "next_stage": "rule_filter",
             "completed_stages": ["normalize", "enrich"],
             "checkpoint_payload": {"enriched": []},
             "stage_transition_artifacts": {"schema_version": "stage_transition_artifacts_v3", "stages": {}},
             "total_jobs": 1,
             "passed_filter": 0,
             "ranked": 0,
             "cvs_generated": 0,
         }), \
         patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition", side_effect=record_transition), \
         patch("fitcv_cp.worker_job._persist_mapping_suggestions_snapshot", side_effect=lambda **_kwargs: events.append("mapping_snapshot")), \
         patch("fitcv_cp.worker_job.append_event", side_effect=lambda *_args, **_kwargs: events.append("event")):
        execute_pipeline_run(run_id="r-checkpoint-order", jobs_path="data/jobs.json", config_path=".env.yaml")

    atomic_index = next(index for index, event in enumerate(events) if event.startswith("atomic:awaiting_continue:awaiting_continue"))
    assert atomic_index > events.index("event")
    assert "mapping_snapshot" in events[atomic_index + 1:]


def test_worker_manual_staged_normalize_checkpoint_does_not_persist_mapping_suggestions() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = None
    mock_run.cancel_requested_at = None
    mock_run.run_mode = "manual_staged"
    mock_run.next_stage = "normalize"
    mock_run.checkpoint_payload_json = None
    mock_run.started_at = None

    with patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.run_pipeline", return_value={
             "run_id": "r1",
             "paused_after_stage": "normalize",
             "next_stage": "enrich",
             "completed_stages": ["normalize"],
             "checkpoint_payload": {"normalized": []},
             "stage_transition_artifacts": {
                 "schema_version": "stage_transition_artifacts_v6",
                 "artifacts": {"stages": {"normalize": {"status": "completed"}}},
             },
             "total_jobs": 5,
             "passed_filter": 0,
             "ranked": 0,
             "cvs_generated": 0,
         }), \
         patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.update_run_checkpoint"), \
         patch("fitcv_cp.worker_job.update_run_stage_transition_artifacts"), \
         patch("fitcv_cp.worker_job.update_run_mapping_suggestions") as mock_mapping, \
         patch("fitcv_cp.worker_job.update_run_status"):
        execute_pipeline_run(run_id="r1", jobs_path="data/jobs.json", config_path=".env.yaml")

    mock_mapping.assert_not_called()


def test_worker_run_all_persists_stage_progress_without_checkpoint_state() -> None:
    """@proves trigger_run_management.shared-stage-progress"""
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = None
    mock_run.cancel_requested_at = None
    mock_run.run_mode = "run_all"
    mock_run.next_stage = None
    mock_run.checkpoint_payload_json = None
    mock_run.started_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "path"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.finished_at = None

    def _run_pipeline_side_effect(**kwargs):
        kwargs["stage_progress_callback"](
            {
                "run_id": "r1",
                "last_completed_stage": "enrich",
                "completed_stages": ["normalize", "enrich"],
                "next_stage": "rule_filter",
                "total_jobs": 5,
                "passed_filter": 0,
                "ranked": 0,
                "cvs_generated": 0,
                "mapping_suggestions": [{"alias": "gcp", "canonical": "google cloud"}],
                "stage_transition_artifacts": {
                    "schema_version": "stage_transition_artifacts_v6",
                    "artifacts": {
                        "stages": {
                            "normalize": {"status": "completed"},
                            "enrich": {"status": "completed"},
                        }
                    },
                },
            }
        )
        return {
            "run_id": "r1",
            "total_jobs": 5,
            "passed_filter": 3,
            "ranked": 2,
            "cvs_generated": 1,
            "export_results": [],
            "stage_transition_artifacts": {
                "schema_version": "stage_transition_artifacts_v6",
                "artifacts": {
                    "stages": {
                        "normalize": {"status": "completed"},
                        "enrich": {"status": "completed"},
                        "rule_filter": {"status": "completed"},
                        "shortlist": {"status": "completed"},
                        "ranking": {"status": "completed"},
                        "cv_analysis": {"status": "completed"},
                        "cv_generation": {"status": "completed"},
                    }
                },
            },
        }

    with patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.run_pipeline", side_effect=_run_pipeline_side_effect) as mock_pipeline, \
         patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.update_run_checkpoint") as mock_checkpoint, \
         patch("fitcv_cp.worker_job.update_run_progress") as mock_progress, \
         patch("fitcv_cp.worker_job.update_run_stage_transition_artifacts") as mock_stage_artifacts, \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition, \
         patch("fitcv_cp.worker_job.update_run_mapping_suggestions") as mock_mapping, \
         patch("fitcv_cp.worker_job.update_run_synonym_proposals", return_value={
             "persistence_status": "persisted",
             "degradation_reason": "",
         }) as mock_synonyms, \
         patch("fitcv_cp.worker_job.update_run_results_export"), \
         patch("fitcv_cp.worker_job.update_run_cv_generation_debug"), \
         patch("fitcv_cp.worker_job.update_run_settings_used"), \
         patch("fitcv_cp.worker_job.update_run_status"):
        execute_pipeline_run(run_id="r1", jobs_path="data/jobs.json", config_path=".env.yaml")

    call_kwargs = mock_pipeline.call_args.kwargs
    assert call_kwargs["start_stage"] is None
    assert call_kwargs["stop_after_stage"] is None
    assert call_kwargs["stage_progress_callback"] is not None
    mock_checkpoint.assert_not_called()
    mock_progress.assert_not_called()
    mock_stage_artifacts.assert_not_called()
    progress_transition = mock_commit_transition.call_args_list[0].kwargs
    assert progress_transition["status"] is RunStatus.RUNNING
    assert progress_transition["summary"]["last_completed_stage"] == "enrich"
    assert progress_transition["summary"]["completed_stages"] == ["normalize", "enrich"]
    assert "checkpoint" not in progress_transition
    mock_mapping.assert_called()
    mock_synonyms.assert_called()


def test_worker_manual_resume_passes_checkpoint_payload_to_pipeline() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = None
    mock_run.cancel_requested_at = None
    mock_run.run_mode = "manual_staged"
    mock_run.next_stage = "ranking"
    mock_run.checkpoint_payload_json = json.dumps({
        "checkpoint_payload": {
            "shortlist": [{"job_url": "https://example.com/1"}],
            "cv_analysis": {"fit_classification": "fit"},
        }
    })
    mock_run.started_at = datetime.datetime.now().astimezone()

    with patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.run_pipeline", return_value={
             "run_id": "r1", "total_jobs": 0, "passed_filter": 0, "ranked": 0, "cvs_generated": 0
         }) as mock_pipeline, \
         patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.update_run_checkpoint"):
        execute_pipeline_run(run_id="r1", jobs_path="data/jobs.json", config_path=".env.yaml")

    call_kwargs = mock_pipeline.call_args.kwargs
    assert call_kwargs["start_stage"] == "ranking"
    assert call_kwargs["stop_after_stage"] == "ranking"
    assert call_kwargs["checkpoint_payload"] == {
        "shortlist": [{"job_url": "https://example.com/1"}],
        "cv_analysis": {"fit_classification": "fit"},
    }


def test_worker_manual_resume_uses_uploaded_run_scoped_synonym_overlay() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = json.dumps({
        "gcp_project": "p",
        "skill_synonyms": {
            "gcp": "google cloud",
            "ga4": "google analytics",
        },
        "skill_synonyms_runtime": {
            "base_policy_path": "config/skill_synonyms.yaml",
            "overlay_paths": [],
            "has_overlay": True,
            "entry_count": 2,
            "has_run_overlay": True,
            "run_overlay_filename": "reviewed-skill-synonyms.yaml",
            "run_overlay_entry_count": 1,
        },
    })
    mock_run.cancel_requested_at = None
    mock_run.run_mode = "manual_staged"
    mock_run.next_stage = "rule_filter"
    mock_run.checkpoint_payload_json = json.dumps({
        "checkpoint_payload": {"enriched": [{"job_url": "https://example.com/1"}]}
    })
    mock_run.started_at = datetime.datetime.now().astimezone()

    with patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.run_pipeline", return_value={
             "run_id": "r1", "total_jobs": 0, "passed_filter": 0, "ranked": 0, "cvs_generated": 0
         }) as mock_pipeline, \
         patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.update_run_checkpoint"):
        execute_pipeline_run(run_id="r1", jobs_path="data/jobs.json", config_path=".env.yaml")

    call_kwargs = mock_pipeline.call_args.kwargs
    assert call_kwargs["config"]["skill_synonyms"]["ga4"] == "google analytics"
    assert call_kwargs["config"]["skill_synonyms_runtime"]["has_run_overlay"] is True


def test_build_synonym_proposals_payload_groups_conflicts_for_review() -> None:
    from fitcv_cp.synonym_proposals import build_synonym_proposals_payload

    payload = json.loads(
        build_synonym_proposals_payload(
            run_id="run-synonym-proposals",
            summary={
                "mapping_suggestions": [
                    {
                        "alias": "gcp",
                        "canonical": "google cloud",
                        "confidence": 0.9,
                        "must_have_skill": "google cloud",
                    },
                    {
                        "alias": "gcp",
                        "canonical": "google cloud platform",
                        "confidence": 0.7,
                        "must_have_skill": "google cloud platform",
                    },
                ]
            },
            created_at=datetime.datetime(2026, 4, 28, tzinfo=datetime.timezone.utc),
        )
    )

    assert payload["synonym_proposals_schema_version"] == "synonym_proposals_v1"
    assert payload["synonym_proposals_trace"]["trace_family"] == "agentic_step_trace"
    assert payload["synonym_proposals_trace"]["step_id"] == "synonym_proposals"
    assert payload["synonym_proposals_trace"]["trace_status"] == "completed"
    assert len(payload["proposals"]) == 1
    proposal = payload["proposals"][0]
    assert proposal["proposal_scope"] == "run_scoped_overlay_candidate"
    assert proposal["proposal_status"] == "proposed_unreviewed"
    assert proposal["proposal_family"] == "conflict_bundle"
    assert proposal["field"] == "skill"
    assert proposal["alias"] == "gcp"
    assert proposal["canonical"] == "google cloud"
    assert proposal["candidate_canonicals"] == ["google cloud", "google cloud platform"]
    assert proposal["conflict_summary"]["has_conflict"] is True
    assert proposal["evidence_summary"]["occurrence_count"] == 2


def test_build_synonym_proposals_payload_preserves_existing_review_state() -> None:
    from fitcv_cp.synonym_proposals import build_synonym_proposals_payload

    baseline_payload = json.loads(
        build_synonym_proposals_payload(
            run_id="run-synonym-proposals",
            summary={
                "mapping_suggestions": [
                    {
                        "alias": "gcp",
                        "canonical": "google cloud",
                        "confidence": 0.9,
                        "must_have_skill": "google cloud",
                    }
                ]
            },
            created_at=datetime.datetime(2026, 4, 28, tzinfo=datetime.timezone.utc),
        )
    )
    proposal_id = baseline_payload["proposals"][0]["proposal_id"]

    existing_payload_json = json.dumps(
        {
            "run_id": "run-synonym-proposals",
            "proposals": [
                {
                    "proposal_id": proposal_id,
                    "proposal_status": "approved_for_run_overlay",
                    "review_history": [
                        {
                            "action": "approve_for_run_overlay",
                            "acted_by": "operator@example.com",
                        }
                    ],
                }
            ],
        }
    )

    payload = json.loads(
        build_synonym_proposals_payload(
            run_id="run-synonym-proposals",
            summary={
                "mapping_suggestions": [
                    {
                        "alias": "gcp",
                        "canonical": "google cloud",
                        "confidence": 0.9,
                        "must_have_skill": "google cloud",
                    }
                ]
            },
            created_at=datetime.datetime(2026, 4, 28, tzinfo=datetime.timezone.utc),
            existing_payload_json=existing_payload_json,
        )
    )

    proposal = payload["proposals"][0]
    assert proposal["proposal_id"] == proposal_id
    assert proposal["proposal_status"] == "approved_for_run_overlay"
    assert proposal["review_history"][0]["action"] == "approve_for_run_overlay"


def test_build_synonym_proposals_payload_marks_not_applicable_without_mapping_suggestions() -> None:
    from fitcv_cp.synonym_proposals import build_synonym_proposals_payload

    payload = json.loads(
        build_synonym_proposals_payload(
            run_id="run-synonym-proposals-empty",
            summary={},
            created_at=datetime.datetime(2026, 4, 28, tzinfo=datetime.timezone.utc),
        )
    )

    assert payload["proposal_generation_status"] == "not_applicable"
    assert payload["persistence_status"] == "not_applicable"
    assert payload["synonym_proposals_trace"]["trace_status"] == "not_applicable"
    assert payload["proposals"] == []


# ── cooperative cancellation ─────────────────────────────────────────────────

def test_build_synonym_proposals_payload_skips_pairs_already_in_global_synonyms() -> None:
    from fitcv_cp.synonym_proposals import build_synonym_proposals_payload

    payload = json.loads(
        build_synonym_proposals_payload(
            run_id="run-synonym-proposals-global-skip",
            summary={
                "mapping_suggestions": [
                    {
                        "alias": "gcp",
                        "canonical": "google cloud",
                        "confidence": 0.9,
                    }
                ]
            },
            created_at=datetime.datetime(2026, 4, 28, tzinfo=datetime.timezone.utc),
            global_synonyms={"gcp": "google cloud"},
        )
    )

    assert payload["proposals"] == []
    assert payload["proposal_generation_status"] == "not_applicable"
    assert payload["synonym_proposals_trace"]["trace_summary"]["suppressed_as_already_global_count"] == 1
    assert payload["synonym_proposals_trace"]["trace_summary"]["generated_for_review_count"] == 0
    assert payload["synonym_proposals_trace"]["trace_summary"]["suppression_source"] == "run_effective_skill_synonyms"
    assert payload["synonym_proposals_trace"]["trace_summary"]["suppressed_count_by_field"]["skill"] == 1
    assert (
        payload["synonym_proposals_trace"]["trace_summary"]["suppressed_reason_counts_by_field"]["skill"]["already_global_exact"]
        == 1
    )
    assert payload["synonym_proposals_trace"]["suppression_examples"][0]["alias"] == "gcp"

def test_build_synonym_proposals_payload_supports_domain_and_role_family_fields() -> None:
    from fitcv_cp.synonym_proposals import build_synonym_proposals_payload

    payload = json.loads(
        build_synonym_proposals_payload(
            run_id="run-multi-field-proposals",
            summary={
                "mapping_suggestions": [
                    {"field": "domain", "alias": "fintech", "canonical": "financial services", "confidence": 0.91},
                    {"field": "domain", "alias": "fintech", "canonical": "financial services", "confidence": 0.9},
                    {"field": "role_family", "alias": "bi analyst", "canonical": "analytics", "confidence": 0.89},
                    {"field": "role_family", "alias": "bi analyst", "canonical": "analytics", "confidence": 0.88},
                ]
            },
            created_at=datetime.datetime(2026, 4, 28, tzinfo=datetime.timezone.utc),
            global_synonyms={"fintech": "financial services"},
        )
    )

    proposals = list(payload["proposals"])
    assert len(proposals) == 2
    assert {proposal["field"] for proposal in proposals} == {"domain", "role_family"}

def test_build_synonym_proposals_payload_suppresses_low_support_non_skill_rows() -> None:
    from fitcv_cp.synonym_proposals import build_synonym_proposals_payload

    payload = json.loads(
        build_synonym_proposals_payload(
            run_id="run-non-skill-low-support",
            summary={
                "mapping_suggestions": [
                    {"field": "domain", "alias": "fintech", "canonical": "financial services", "confidence": 0.91},
                    {"field": "role_family", "alias": "bi analyst", "canonical": "analytics", "confidence": 0.89},
                ]
            },
            created_at=datetime.datetime(2026, 4, 28, tzinfo=datetime.timezone.utc),
        )
    )

    assert payload["proposals"] == []
    summary = payload["synonym_proposals_trace"]["trace_summary"]
    assert summary["suppressed_count_by_field"]["domain"] == 1
    assert summary["suppressed_count_by_field"]["role_family"] == 1
    assert (
        summary["suppressed_reason_counts_by_field"]["domain"]["insufficient_non_skill_support"] == 1
    )
    assert (
        summary["suppressed_reason_counts_by_field"]["role_family"]["insufficient_non_skill_support"] == 1
    )

def test_append_synonym_suppression_summary_event_deduplicates_same_fingerprint() -> None:
    from fitcv_cp.worker_job import _append_synonym_suppression_summary_event

    payload_json = json.dumps(
        {
            "synonym_proposals_trace": {
                "trace_summary": {
                    "suppressed_as_already_global_count": 2,
                    "generated_for_review_count": 1,
                    "suppression_source": "run_effective_skill_synonyms",
                },
                "suppression_examples": [{"field": "skill", "alias": "gcp", "canonical": "google cloud"}],
            }
        }
    )
    appended: list[object] = []
    existing_events: list[object] = []

    def _fake_append_event(event: object, client: object) -> None:
        appended.append(event)
        existing_events.append(event)

    with patch("fitcv_cp.worker_job.get_events", side_effect=lambda *args, **kwargs: list(existing_events)), \
         patch("fitcv_cp.worker_job.append_event", side_effect=_fake_append_event):
        _append_synonym_suppression_summary_event(
            run_id="run-1",
            synonym_payload_json=payload_json,
            client=object(),
        )
        _append_synonym_suppression_summary_event(
            run_id="run-1",
            synonym_payload_json=payload_json,
            client=object(),
        )

    assert len(appended) == 1

def test_append_synonym_suppression_summary_event_respects_legacy_sha1_fingerprint() -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import _append_synonym_suppression_summary_event

    payload_json = json.dumps(
        {
            "synonym_proposals_trace": {
                "trace_summary": {
                    "suppressed_as_already_global_count": 2,
                    "generated_for_review_count": 1,
                    "suppression_source": "run_effective_skill_synonyms",
                },
                "suppression_examples": [{"field": "skill", "alias": "gcp", "canonical": "google cloud"}],
            }
        }
    )
    suppression_payload = {
        "suppressed_as_already_global_count": 2,
        "generated_for_review_count": 1,
        "suppression_source": "run_effective_skill_synonyms",
        "suppression_examples": [{"field": "skill", "alias": "gcp", "canonical": "google cloud"}],
    }
    legacy_sha1 = hashlib.sha1(
        json.dumps(suppression_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    existing_events = [
        SimpleNamespace(
            stage="synonym_proposal_suppression_summary",
            payload_json=json.dumps({"suppression_fingerprint": legacy_sha1}),
        )
    ]
    appended: list[object] = []

    def _fake_append_event(event: object, client: object) -> None:
        appended.append(event)

    with patch("fitcv_cp.worker_job.get_events", side_effect=lambda *args, **kwargs: list(existing_events)), \
         patch("fitcv_cp.worker_job.append_event", side_effect=_fake_append_event):
        _append_synonym_suppression_summary_event(
            run_id="run-1",
            synonym_payload_json=payload_json,
            client=object(),
        )

    assert appended == []

def test_build_synonym_proposals_payload_keeps_conflicts_when_global_points_elsewhere() -> None:
    from fitcv_cp.synonym_proposals import build_synonym_proposals_payload

    payload = json.loads(
        build_synonym_proposals_payload(
            run_id="run-synonym-proposals-global-conflict",
            summary={
                "mapping_suggestions": [
                    {
                        "alias": "gcp",
                        "canonical": "google cloud",
                        "confidence": 0.9,
                    }
                ]
            },
            created_at=datetime.datetime(2026, 4, 28, tzinfo=datetime.timezone.utc),
            global_synonyms={"gcp": "google cloud platform"},
        )
    )

    assert len(payload["proposals"]) == 1
    assert payload["proposals"][0]["alias"] == "gcp"
    assert payload["proposals"][0]["canonical"] == "google cloud"
    assert payload["synonym_proposals_trace"]["trace_summary"]["suppressed_as_already_global_count"] == 0

def test_synonym_management_mode_matches_authoritative_resolver_defaults() -> None:
    from fitcv_cp.synonym_proposals import resolve_synonym_management_mode
    from fitcv_cp.worker_job import _synonym_management_mode_from_run_record

    expected = resolve_synonym_management_mode(None)
    actual = _synonym_management_mode_from_run_record(None)

    assert actual == expected

def test_synonym_management_mode_prefers_canonical_reuse_toggle() -> None:
    from fitcv_cp.synonym_proposals import resolve_synonym_management_mode

    mode = resolve_synonym_management_mode(
        {
            "synonym_management": {"triage_recommendation_reuse_enabled": True},
            "reuse": {"synonym_triage": {"enabled": False}},
        }
    )
    assert mode["triage_recommendation_reuse_enabled"] is False


def test_synonym_management_defaults_migrate_legacy_reuse_without_dual_write() -> None:
    from fitcv_cp.synonym_proposals import apply_synonym_management_defaults

    normalized = apply_synonym_management_defaults(
        {"synonym_management": {"triage_recommendation_reuse_enabled": False}}
    )

    assert normalized["reuse"]["synonym_triage"]["enabled"] is False
    assert "triage_recommendation_reuse_enabled" not in normalized["synonym_management"]

def test_build_synonym_overlay_yaml_roundtrips_reserved_scalars() -> None:
    from fitcv.config import parse_skill_synonym_overlay_yaml
    from fitcv_cp.worker_job import _build_synonym_overlay_yaml

    overlay = {
        "c#/.net": "platform:core",
        "gcp#ops": "google cloud #1",
    }
    yaml_text = _build_synonym_overlay_yaml(overlay)

    assert parse_skill_synonym_overlay_yaml(yaml_text) == {
        "c#/.net": "platform:core",
        "gcp#ops": "google cloud #1",
    }

def test_persist_global_skill_synonyms_map_atomic_write_failure_preserves_existing_file(
    tmp_path: Path,
) -> None:
    from fitcv_cp.synonym_policy_io import persist_global_synonym_map

    target = tmp_path / "skill_synonyms.yaml"
    original = "skill_synonyms:\n  keep: existing\n"
    target.write_text(original, encoding="utf-8")

    with patch("fitcv_cp.synonym_policy_io.os.replace", side_effect=OSError("replace failed")):
        with pytest.raises(OSError, match="replace failed"):
            persist_global_synonym_map("skill", {"new": "value"}, path=target)

    assert target.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob("skill_synonyms.yaml.*.tmp")) == []

def test_worker_marks_cancelled_when_cancel_already_requested():
    """@proves run_lifecycle_controls.cooperative-cancellation-at-safe-checkpoints-for-running-jobs

    Worker should exit before RUNNING when cancel_requested_at is already set.
    """
    import datetime
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])

    mock_run = MagicMock()
    mock_run.effective_settings_json = None
    mock_run.cancel_requested_at = datetime.datetime.now(datetime.timezone.utc)

    status_updates = []

    def capture_query(sql, job_config=None):
        m = MagicMock()
        m.result.return_value = iter([])
        return m

    client.query.side_effect = capture_query

    with patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.run_pipeline") as mock_pipeline, \
         patch("fitcv_cp.worker_job.update_run_status") as mock_update, \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        execute_pipeline_run(run_id="r1", jobs_path="data/jobs.json", config_path=".env.yaml")
        status_updates = [c.args[1] for c in mock_update.call_args_list]

    # pipeline should NOT have been called
    mock_pipeline.assert_not_called()
    from fitcv_cp.models import RunStatus
    assert RunStatus.RUNNING not in status_updates
    assert RunStatus.CANCELLED in [call.kwargs["status"] for call in mock_commit_transition.call_args_list]


def test_worker_early_cancellation_terminalizes_normalized_stages() -> None:
    now = datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc)
    run = PipelineRun(
        run_id="r1",
        status=RunStatus.CANCELLING,
        triggered_by="tester",
        trigger_source="test",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=now,
        cancel_requested_at=now,
    )
    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job.update_run_status"), \
         patch("fitcv_cp.worker_job.append_event"), \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        execute_pipeline_run(run_id="r1", jobs_path="data/jobs.json", config_path=".env.yaml")

    transition = mock_commit_transition.call_args.kwargs
    assert transition["status"] is RunStatus.CANCELLED
    assert transition["snapshot_summary"] == {}


def test_worker_cancellation_event_appended_on_early_exit():
    """@proves run_lifecycle_controls.cooperative-cancellation-at-safe-checkpoints-for-running-jobs
    @proves run_lifecycle_controls.full-audit-trail-in-pipeline-run-events

    Worker must append a run_cancelled event when exiting early due to cancel.
    """
    import datetime
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    client.insert_rows_json.return_value = []

    mock_run = PipelineRun(
        run_id="r1",
        status=RunStatus.RUNNING,
        triggered_by="admin",
        trigger_source="test",
        jobs_path="data/jobs.json",
        config_path=".env.yaml",
        created_at=datetime.datetime.now(datetime.timezone.utc),
        cancel_requested_at=datetime.datetime.now(datetime.timezone.utc),
    )
    sqlite_store.insert_run(mock_run)

    with patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.run_pipeline"), \
         patch("fitcv_cp.worker_job.update_run_status"), \
         patch("fitcv_cp.worker_job.append_event") as mock_append:
        execute_pipeline_run(run_id="r1", jobs_path="data/jobs.json", config_path=".env.yaml")

    stages = [c.args[0].stage for c in mock_append.call_args_list]
    assert "run_cancelled" in stages
    assert sqlite_store.get_run("r1").status is RunStatus.CANCELLED


@pytest.mark.parametrize("source", ["shortlist", "enriched", "structured", "jobs_list", "jobs_json"])
def test_worker_reuse_job_sources_are_bounded(source: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import _resolve_worker_reuse_jobs

    candidates = [{"job_url": f"https://example.test/{index}"} for index in range(5)]
    checkpoint = None
    run_record = SimpleNamespace(jobs_input_json=None, jobs_path="unused.json")
    structured = []
    if source == "shortlist":
        checkpoint = {"shortlist": candidates}
    elif source == "enriched":
        checkpoint = {"enriched": candidates}
    elif source == "structured":
        structured = candidates
    elif source == "jobs_list":
        run_record.jobs_input_json = candidates
    else:
        run_record.jobs_input_json = json.dumps(candidates)
    monkeypatch.setattr("fitcv_cp.worker_job.list_run_structured_jobs", lambda _run_id: structured)

    result = _resolve_worker_reuse_jobs(
        run_id="bounded-run",
        run_record=run_record,
        checkpoint_payload=checkpoint,
        jobs_path="unused.json",
        ai_top_n=2,
    )

    assert result == candidates[:2]


def test_worker_reuse_missing_run_jobs_is_a_safe_cache_miss(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import _resolve_worker_reuse_jobs

    large_unowned_jobs_file = tmp_path / "jobs.json"
    large_unowned_jobs_file.write_text(json.dumps([{"job_url": f"job-{index}"} for index in range(1000)]))

    with patch("fitcv_cp.worker_job.list_run_structured_jobs", return_value=[]):
        result = _resolve_worker_reuse_jobs(
            run_id="run-without-job-snapshot",
            run_record=SimpleNamespace(jobs_input_json=None, jobs_path=str(large_unowned_jobs_file)),
            checkpoint_payload=None,
            jobs_path=str(large_unowned_jobs_file),
            ai_top_n=10,
        )

    assert result == []


def test_worker_pipeline_cancelled_exception_marks_cancelled():
    """@proves run_lifecycle_controls.cooperative-cancellation-at-safe-checkpoints-for-running-jobs

    PipelineCancelled raised during execution should produce cancelled status.
    """
    from fitcv.pipeline import PipelineCancelled
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])

    mock_run = MagicMock()
    mock_run.effective_settings_json = None
    mock_run.cancel_requested_at = None
    mock_run.cancel_requested_at = None

    def cancel_from_worker_poll(**kwargs):
        assert kwargs["cancellation_check"]() is True
        raise PipelineCancelled("stopped")

    with patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch(
             "fitcv_cp.worker_job.get_run_cancellation_state",
             return_value={"cancel_requested_at": datetime.datetime.now(datetime.timezone.utc).isoformat()},
         ) as mock_cancel_state, \
         patch("fitcv_cp.worker_job.run_pipeline", side_effect=cancel_from_worker_poll), \
         patch("fitcv_cp.worker_job.update_run_status"), \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition, \
         patch("fitcv_cp.worker_job.append_event"):
        execute_pipeline_run(run_id="r1", jobs_path="data/jobs.json", config_path=".env.yaml")

    from fitcv_cp.models import RunStatus
    mock_cancel_state.assert_called_once_with("r1")
    assert mock_commit_transition.call_args.kwargs["status"] is RunStatus.CANCELLED

def test_worker_results_export_includes_deterministic_stage_summary_fields() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=None)
    mock_run.cancel_requested_at = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "path"
    mock_run.candidate_profile_source = "default_config"
    mock_run.run_mode = "run_all"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    mock_run.checkpoint_payload_json = None

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r1",
        "total_jobs": 5,
        "passed_filter": 3,
        "ranked": 2,
        "cvs_generated": 1,
        "stage_transition_artifacts": {
            "stages": {
                "cv_analysis": {
                    "status": "completed",
                    "output_counts": {
                        "ready_for_generation": 1,
                        "blocked_by_reranker_fit": 1,
                        "skipped_fit_gate": 0,
                        "analysis_failed": 0,
                    },
                    "stage_result": {
                        "policy_version": "policy.cv_analysis.v1",
                        "decision": "pass",
                        "trace_context": {"trace_id": "t1", "span_id": "s1", "parent_span_id": "p1"},
                    },
                },
                "cv_generation": {
                    "status": "completed",
                    "output_counts": {
                        "accepted": 1,
                        "review_required": 0,
                        "validation_failed": 1,
                        "generation_failed": 0,
                        "persistence_failed": 0,
                    },
                    "stage_result": {
                        "policy_version": "policy.cv_generation.v1",
                        "decision": "manual_review",
                        "trace_context": {"trace_id": "t2", "span_id": "s2", "parent_span_id": "p2"},
                    },
                },
            }
        },
        "export_results": [{"job_url": "https://example.com/1", "pipeline_status": "ranked_no_cv"}],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_results_export") as mock_store_export:
        execute_pipeline_run(run_id="r1", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    payload = json.loads(mock_store_export.call_args.args[1])
    cv_analysis_summary = payload["stage_result_summary"]["cv_analysis"]
    assert cv_analysis_summary["source_stage"] == "cv_analysis"
    assert cv_analysis_summary["stage_owned_subreason"] == "stage_summary"
    assert cv_analysis_summary["deterministic_outcome"] is None
    assert cv_analysis_summary["outcome_counts"]["ready_for_generation"] == 1
    assert cv_analysis_summary["outcome_counts"]["blocked_by_reranker_fit"] == 1

    cv_generation_summary = payload["stage_result_summary"]["cv_generation"]
    assert cv_generation_summary["source_stage"] == "cv_generation"
    assert cv_generation_summary["stage_owned_subreason"] == "stage_summary"
    assert cv_generation_summary["deterministic_outcome"] is None
    assert cv_generation_summary["outcome_counts"]["accepted"] == 1
    assert cv_generation_summary["outcome_counts"]["validation_failed"] == 1

def test_worker_review_required_with_terminal_resolution_status_is_not_counted_pending() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(effective_settings_json=json.dumps({"synonym_management": {"auto_accept_ai_action_enabled": True}}))
    mock_run.cancel_requested_at = None
    mock_run.checkpoint_payload_json = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    mock_run.synonym_proposals_json = None
    mock_run.run_mode = "run_all"

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r-resolved-review",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 0,
        "completed_stages": ["normalize", "enrich", "rule_filter", "shortlist", "ranking", "cv_analysis", "cv_generation"],
        "cv_generation_debug_records": [
            {
                "status": "review_required",
                "job_url": "https://example.com/1",
                "resolution_status": "rejected",
                "error": {"stage": "validation", "message": "validation failed"},
            }
        ],
        "stage_transition_artifacts": {"artifacts": {"stages": {"enrich": {"status": "completed"}}}},
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_status"), \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition, \
       patch("fitcv_cp.worker_job.append_event") as mock_append:
        execute_pipeline_run(run_id="r-resolved-review", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    assert mock_commit_transition.call_args.kwargs["status"] is RunStatus.SUCCEEDED

def test_worker_review_required_reason_totals_preserved_while_remaining_counts_only_pending() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock(
        effective_settings_json=json.dumps({"synonym_management": {"auto_accept_ai_action_enabled": True}})
    )
    mock_run.cancel_requested_at = None
    mock_run.checkpoint_payload_json = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    mock_run.synonym_proposals_json = None
    mock_run.run_mode = "run_all"

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r-reason-parity",
        "total_jobs": 2,
        "passed_filter": 2,
        "ranked": 2,
        "cvs_generated": 0,
        "completed_stages": ["normalize", "enrich", "rule_filter", "shortlist", "ranking", "cv_analysis", "cv_generation"],
        "cv_generation_debug_records": [
            {
                "status": "review_required",
                "job_url": "https://example.com/1",
                "resolution_status": "rejected",
                "error": {"stage": "validation", "message": "validation failed"},
            },
            {
                "status": "review_required",
                "job_url": "",
                "review_diagnostics": {"reason_code": "budget_exhausted"},
                "termination_reason": "budget_exhausted",
            },
        ],
        "stage_transition_artifacts": {"artifacts": {"stages": {"enrich": {"status": "completed"}}}},
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch("fitcv_cp.worker_job.update_run_status"), \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition, \
       patch("fitcv_cp.worker_job.update_run_checkpoint") as mock_checkpoint, \
       patch("fitcv_cp.worker_job.append_event") as mock_append:
        execute_pipeline_run(run_id="r-reason-parity", jobs_path="data/sample_jobs.json", config_path=".env.yaml")

    final_transition = mock_commit_transition.call_args.kwargs
    final_status = final_transition["status"]
    final_summary = dict(final_transition["summary"])

    assert final_status.value == "succeeded"
    assert int(final_summary.get("review_required_total") or 0) == 2
    assert int(final_summary.get("review_required_remaining") or 0) == 1
    assert int(final_summary.get("review_required_remaining_missing_job_url") or 0) == 1
    assert final_transition["checkpoint"]["checkpoint_status"] == "awaiting_review"

    review_events = [call.args[0] for call in mock_append.call_args_list if call.args and str(getattr(call.args[0], "stage", "")) == "cv_review_required"]
    assert review_events
    message = str(getattr(review_events[-1], "message", "") or "")
    assert message.startswith("Review required:")
    assert "Run paused" not in message
    payload = json.loads(str(getattr(review_events[-1], "payload_json", "") or "{}"))
    assert int(payload.get("remaining") or 0) == 1
    assert int(payload.get("remaining_missing_job_url") or 0) == 1
    assert payload["reason_counts"] == {"validation_guardrail_failed": 1, "budget_exhausted": 1}

def test_build_settings_used_payload_dict_has_required_shape() -> None:
    from types import SimpleNamespace

    from fitcv.contracts import SETTINGS_USED_SCHEMA_VERSION
    from fitcv_cp.worker_job import _build_settings_used_payload_dict

    run_record = SimpleNamespace(
        config_path=".env.yaml",
        jobs_input_source="path",
        candidate_profile_source="path",
    )
    payload = _build_settings_used_payload_dict(
        run_id="run-shape-1",
        run_record=run_record,
        effective_config={"run_mode": "run_all"},
        config_path=".env.yaml",
        finished_at=datetime.datetime(2026, 5, 24, tzinfo=datetime.timezone.utc),
        replay_context={},
    )

    assert payload["run_id"] == "run-shape-1"
    assert payload["settings_schema_version"] == SETTINGS_USED_SCHEMA_VERSION
    assert isinstance(payload["effective_settings"], dict)
    assert isinstance(payload["sources"], dict)
    assert isinstance(payload["data_plane"], dict)
    assert isinstance(payload["replay_context"], dict)


def test_build_settings_used_payload_json_safe_values() -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import _build_settings_used_payload

    run_record = SimpleNamespace(
        config_path=".env.yaml",
        jobs_input_source="path",
        candidate_profile_source="path",
    )
    payload = json.loads(
        _build_settings_used_payload(
            run_id="run-safe-1",
            run_record=run_record,
            effective_config={
                "pipeline": {"final_top_n": 10},
                "captured_on": datetime.date(2026, 7, 12),
                "debug_sections": {"experience", "skills"},
                "nested": {
                    "seen_at": datetime.datetime(2026, 7, 12, 9, 30, tzinfo=datetime.timezone.utc),
                },
            },
            config_path=".env.yaml",
            finished_at=datetime.datetime(2026, 7, 12, 10, 0, tzinfo=datetime.timezone.utc),
            replay_context={},
        )
    )

    effective_settings = payload["effective_settings"]
    assert effective_settings["captured_on"] == "2026-07-12"
    assert effective_settings["debug_sections"] == ["experience", "skills"]
    assert effective_settings["nested"]["seen_at"] == "2026-07-12T09:30:00+00:00"


def test_build_cv_generation_debug_payload_json_safe_values() -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import _build_cv_generation_debug_payload

    payload = json.loads(
        _build_cv_generation_debug_payload(
            run_id="run-debug-safe-1",
            run_record=SimpleNamespace(),
            summary={
                "ranked": 1,
                "cv_generation_debug_records": [
                    {
                        "job_url": "https://example.com/job-1",
                        "status": "review_required",
                        "captured_on": datetime.date(2026, 7, 12),
                        "debug_sections": {"experience", "skills"},
                        "nested": {
                            "seen_at": datetime.datetime(2026, 7, 12, 9, 30, tzinfo=datetime.timezone.utc),
                        },
                        "markdown_final": "# Draft",
                    }
                ],
            },
            finished_at=datetime.datetime(2026, 7, 12, 10, 0, tzinfo=datetime.timezone.utc),
        )
    )

    record = payload["debug_records"][0]
    assert record["captured_on"] == "2026-07-12"
    assert record["debug_sections"] == ["experience", "skills"]
    assert record["nested"]["seen_at"] == "2026-07-12T09:30:00+00:00"
    assert str(record.get("review_item_id") or "").strip()


def test_build_cv_generation_debug_payload_sanitizes_failure_diagnostics() -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import _build_cv_generation_debug_payload

    payload = json.loads(
        _build_cv_generation_debug_payload(
            run_id="run-debug-failure-1",
            run_record=SimpleNamespace(),
            summary={
                "ranked": 1,
                "cv_generation_debug_records": [
                    {
                        "job_url": "https://example.com/job-1",
                        "status": "generation_failed",
                        "error": {
                            "stage": "cv_generation",
                            "code": "generation_failed",
                                "source": "cv_generation",
                            "message": "provider secret and full prompt",
                            "facts": {
                                "detail": "profile and CV content",
                                "provider_payload": "raw provider body",
                                "diagnostic_ref": "a1b2c3d4e5f60708",
                                "detail_length": 36,
                                "exception_type": "ValueError",
                                "attempt_count": 2,
                                "occurrence_id": "a" * 32,
                            },
                        },
                        "failure_diagnostic": {
                            "stage": "generation",
                            "code": "missing_summary",
                            "source": "mycvs_renderer",
                            "diagnostic_ref": "a1b2c3d4e5f60708",
                            "occurrence_id": "b" * 32,
                            "attempt_count": 2,
                            "exception_type": "MissingGroundedSummaryError",
                            "private_path": "C:/private/candidate.yaml",
                        },
                        "error_message": "provider secret and full prompt",
                        "cv_generation_trace": {
                            "attempts": [
                                {
                                    "error_message": "raw exception with profile",
                                    "provider_diagnostics": {
                                        "status": 400,
                                        "error_body": "raw provider body",
                                        "request_id": "request-1",
                                        "payload_fingerprint": "a" * 64,
                                    },
                                }
                            ],
                            "error_summary": {
                                "code": "generation_failed",
                                "message": "raw exception with profile",
                            },
                        },
                    }
                ],
            },
            finished_at=datetime.datetime(2026, 10, 2, 10, 0, tzinfo=datetime.timezone.utc),
        )
    )

    record = payload["debug_records"][0]
    assert record["error"] == record["error_summary"]
    assert record["error"]["code"] == "generation_failed"
    assert record["error"]["source"] == "cv_generation"
    assert record["error"]["facts"] == {
        "diagnostic_ref": "a1b2c3d4e5f60708",
        "detail_length": 36,
        "exception_type": "ValueError",
        "attempt_count": 2,
        "occurrence_id": "a" * 32,
    }
    assert record["failure_diagnostic"] == {
        "stage": "generation",
        "code": "missing_summary",
        "source": "mycvs_renderer",
        "diagnostic_ref": "a1b2c3d4e5f60708",
        "occurrence_id": "b" * 32,
        "attempt_count": 2,
        "exception_type": "MissingGroundedSummaryError",
    }
    serialized = json.dumps(record)
    assert "provider secret" not in serialized
    assert "full prompt" not in serialized
    assert "raw provider body" not in serialized
    assert "private_path" not in serialized
    assert record["cv_generation_trace"]["attempts"][0]["provider_diagnostics"] == {
        "request_id": "request-1",
        "payload_fingerprint": "a" * 64,
        "status": 400,
    }
    assert "error_message" not in record["cv_generation_trace"]["attempts"][0]


def test_failed_cv_packet_retains_prior_successful_usage_without_provider_text() -> None:
    from types import SimpleNamespace
    from fitcv.pipeline import _adapt_cv_workflow_result
    from fitcv_cp.worker_job import _build_cv_generation_debug_payload

    generation = _adapt_cv_workflow_result(
        {"outcome": "generation_failed", "error": "cv_workflow.compose.v3:proof_packet_too_large",
         "error_code": "proof_packet_too_large",
         "error_facts": {"prompt_id": "cv_workflow.compose.v3", "prompt_bytes": 700000, "limit_bytes": 655360},
         "llm_runtime_observations": [
             {"prompt_id": "cv_workflow.research.v1", "invocation_index": 1,
              "evidence": {"status": "succeeded", "provenance": {"model": "provider/model", "latency_ms": 10,
                   "raw_text": "private provider data"},
                  "telemetry": {"usage": {"input_tokens": 15, "output_tokens": 3, "total_tokens": 18,
                      "private_payload": "secret provider input"}}}},
             {"prompt_id": "cv_workflow.compose.v3", "invocation_index": 2,
              "evidence": {"status": "failed", "failure": {"error_body": "private error body"}}},
         ]}, fit_classification="strong", selected_evidence=[], gap_summary={},
    )
    payload = json.loads(_build_cv_generation_debug_payload(
        run_id="proof-too-large", run_record=SimpleNamespace(),
        summary={"ranked": 1, "cv_generation_debug_records": [generation]},
        finished_at=datetime.datetime(2026, 12, 29, tzinfo=datetime.timezone.utc),
    ))
    row = payload["debug_records"][0]
    assert row["error"]["code"] == "proof_packet_too_large"
    assert row["error"]["facts"] == {"prompt_id": "cv_workflow.compose.v3", "prompt_bytes": 700000, "limit_bytes": 655360}
    evidence = row["llm_runtime_observations"][0]["evidence"]
    assert evidence["telemetry"]["usage"] == {"input_tokens": 15, "output_tokens": 3, "total_tokens": 18}
    assert evidence["provenance"]["model"] == "provider/model"
    assert len(row["llm_runtime_observations"]) == 1
    assert "private provider data" not in json.dumps(row)
    assert "secret provider input" not in json.dumps(row)
    assert "private error body" not in json.dumps(row)


def test_build_cv_generation_debug_payload_drops_malformed_failure_diagnostic_fields() -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import _build_cv_generation_debug_payload

    payload = json.loads(
        _build_cv_generation_debug_payload(
            run_id="run-debug-failure-malformed",
            run_record=SimpleNamespace(),
            summary={
                "cv_generation_debug_records": [
                    {
                        "status": "generation_failed",
                        "failure_diagnostic": {
                            "stage": "s" * 500,
                            "code": {"invalid": "type"},
                            "source": 17,
                            "diagnostic_ref": "d" * 500,
                            "exception_type": "E" * 500,
                            "occurrence_id": "a" * 32,
                            "attempt_count": 2,
                        },
                    }
                ]
            },
            finished_at=datetime.datetime(2026, 10, 2, 10, 0, tzinfo=datetime.timezone.utc),
        )
    )

    assert payload["debug_records"][0]["failure_diagnostic"] == {
        "occurrence_id": "a" * 32,
        "attempt_count": 2,
    }


@pytest.mark.parametrize("source", ["x" * 65, "bad source"])
def test_build_cv_generation_debug_payload_bounds_failure_error_source(source: str) -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import _build_cv_generation_debug_payload

    payload = json.loads(
        _build_cv_generation_debug_payload(
            run_id="run-debug-failure-source",
            run_record=SimpleNamespace(),
            summary={"cv_generation_debug_records": [{"status": "generation_failed", "error": {"code": "timeout", "source": source}}]},
            finished_at=datetime.datetime(2026, 10, 2, 10, 0, tzinfo=datetime.timezone.utc),
        )
    )

    assert payload["debug_records"][0]["error"]["source"] == "cv_generation"


def test_build_cv_generation_debug_payload_uses_failure_code_when_error_code_is_missing() -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import _build_cv_generation_debug_payload

    payload = json.loads(
        _build_cv_generation_debug_payload(
            run_id="run-debug-failure-code",
            run_record=SimpleNamespace(),
            summary={"cv_generation_debug_records": [{"status": "generation_failed", "error": {"failure_code": "timeout"}}]},
            finished_at=datetime.datetime(2026, 10, 2, 10, 0, tzinfo=datetime.timezone.utc),
        )
    )

    assert payload["debug_records"][0]["error"]["code"] == "timeout"


@pytest.mark.parametrize("diagnostic_ref", ["a" * 15, "A" * 16, "g" * 16, "a" * 100])
def test_build_cv_generation_debug_payload_drops_malformed_diagnostic_ref(diagnostic_ref: str) -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import _build_cv_generation_debug_payload

    payload = json.loads(
        _build_cv_generation_debug_payload(
            run_id="run-debug-invalid-diagnostic-ref",
            run_record=SimpleNamespace(),
            summary={
                "cv_generation_debug_records": [
                    {
                        "status": "generation_failed",
                        "error": {"code": "timeout", "facts": {"diagnostic_ref": diagnostic_ref}},
                    }
                ]
            },
            finished_at=datetime.datetime(2026, 10, 2, 10, 0, tzinfo=datetime.timezone.utc),
        )
    )

    assert "diagnostic_ref" not in payload["debug_records"][0]["error"]["facts"]


def test_build_cv_generation_debug_payload_preserves_effort_and_page_fit_telemetry() -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import _build_cv_generation_debug_payload

    payload = json.loads(
        _build_cv_generation_debug_payload(
            run_id="run-telemetry-1",
            run_record=SimpleNamespace(),
            summary={
                "ranked": 1,
                "cv_generation_debug_records": [],
                "cv_generation_trace": {
                    "records": [
                        {
                            "run_id": "run-telemetry-1",
                            "job_url": "https://example.com/job-1",
                            "cv_content_plan": {"space_budget": {"page_fit_status": "one_page"}},
                            "reused_resolution_count": 1,
                            "efficiency_summary": {
                                "review_question_count": 2,
                                "human_action_count": 1,
                            },
                        }
                    ]
                },
            },
            finished_at=datetime.datetime(2026, 10, 2, 10, 0, tzinfo=datetime.timezone.utc),
        )
    )

    trace = payload["cv_generation_trace"]["records"][0]
    assert trace["cv_content_plan"]["space_budget"]["page_fit_status"] == "one_page"
    assert trace["reused_resolution_count"] == 1
    assert trace["efficiency_summary"]["review_question_count"] == 2
    assert trace["efficiency_summary"]["human_action_count"] == 1


def test_build_cv_generation_debug_payload_persists_render_acceptance_on_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import _build_cv_generation_debug_payload

    pdf_bytes = b"%PDF-1.7\nfixture\n"
    pdf_path = tmp_path / "accepted.pdf"
    pdf_path.write_bytes(pdf_bytes)
    persisted_pdf = MagicMock(return_value={"content": pdf_bytes})
    monkeypatch.setattr("fitcv_cp.worker_job.get_cv_pdf_download", persisted_pdf)

    payload = json.loads(
        _build_cv_generation_debug_payload(
            run_id="run-render-telemetry-1",
            run_record=SimpleNamespace(),
            summary={
                "ranked": 1,
                "cv_generation_debug_records": [
                    {
                        "status": "accepted",
                        "job_url": "https://example.com/job-rendered",
                        "cv_version_id": "cv-rendered-1",
                        "page_fit_status": "pass",
                        "render_acceptance": {
                            "render_status": "pass",
                            "renderer_status": "rendered",
                            "page_count": 1,
                            "page_fit_status": "pass",
                            "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
                            "content_sha256": "b" * 64,
                            "template_sha256": "c" * 64,
                            "render_config_fingerprint": "d" * 64,
                            "renderer_contract_version": "fitcv_native_render_v1",
                            "native_page_geometry": "A4",
                            "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
                            "artifact_pdf_path": str(pdf_path),
                            "error_message": "private diagnostic text",
                        },
                    }
                ],
            },
            finished_at=datetime.datetime(2026, 10, 2, 10, 0, tzinfo=datetime.timezone.utc),
        )
    )

    event = payload["accepted_artifact_events"][0]
    assert event["page_fit_status"] == "pass"
    assert event["render_acceptance"]["page_count"] == 1
    assert event["artifact_pdf_sha256"] == hashlib.sha256(pdf_bytes).hexdigest()
    assert "artifact_pdf_path" not in event["render_acceptance"]
    assert "error_message" not in event["render_acceptance"]
    assert "artifact_pdf_path" not in payload["debug_records"][0]["render_acceptance"]
    assert persisted_pdf.call_count == 1

def test_debug_render_telemetry_failure_does_not_drop_accepted_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from fitcv_cp.worker_job import _build_cv_generation_debug_payload

    monkeypatch.setattr(
        "fitcv_cp.worker_job.get_cv_pdf_download",
        MagicMock(side_effect=ValueError("pdf_artifact_integrity_mismatch")),
    )
    payload = json.loads(_build_cv_generation_debug_payload(
        run_id="run-render-telemetry-failure",
        run_record=SimpleNamespace(),
        summary={
            "ranked": 1,
            "cv_generation_debug_records": [{
                "status": "accepted",
                "job_url": "https://example.com/job-rendered",
                "cv_version_id": "cv-rendered-missing-pdf",
                "page_fit_status": "pass",
                "content_checksum": "b" * 64,
                "render_acceptance": {
                    "render_status": "pass",
                    "page_count": 1,
                    "page_fit_status": "pass",
                    "artifact_checksum": "a" * 64,
                    "content_sha256": "b" * 64,
                    "template_sha256": "c" * 64,
                    "render_config_fingerprint": "d" * 64,
                    "renderer_contract_version": "fitcv_native_render_v1",
                    "native_page_geometry": "A4",
                    "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
                },
            }],
        },
        finished_at=datetime.datetime(2026, 10, 2, 10, 0, tzinfo=datetime.timezone.utc),
    ))

    assert payload["debug_records"][0]["status"] == "accepted"
    assert payload["debug_records"][0]["render_proof_rejection_reason"] == "missing_pdf_bytes"
    assert payload["accepted_artifact_events"] == []

def test_build_stage_transition_artifacts_payload_dict_has_required_shape() -> None:
    from fitcv.contracts import STAGE_TRANSITION_ARTIFACTS_RUN_SCHEMA_VERSION
    from fitcv_cp.worker_job import _build_stage_transition_artifacts_payload_dict

    finished_at = datetime.datetime(2026, 5, 24, tzinfo=datetime.timezone.utc)
    payload = _build_stage_transition_artifacts_payload_dict(
        run_id="run-stage-shape-1",
        summary={"stage_transition_artifacts": {"stages": {"enrich": {"status": "succeeded"}}}},
        finished_at=finished_at,
        run_status=RunStatus.SUCCEEDED,
        degradation_reason=None,
    )

    assert payload["run_id"] == "run-stage-shape-1"
    assert payload["artifact_schema_version"] == STAGE_TRANSITION_ARTIFACTS_RUN_SCHEMA_VERSION
    assert payload["created_at"] == finished_at.isoformat()
    assert isinstance(payload["artifacts"], dict)


def test_stage_transition_payload_preserves_prior_shortlist_audit_outside_execution_segment() -> None:
    from fitcv_cp.worker_job import _build_stage_transition_artifacts_payload_dict

    finished_at = datetime.datetime(2026, 7, 15, tzinfo=datetime.timezone.utc)
    prior_payload = {
        "artifacts": {
            "schema_version": "stage_transition_artifacts_v7",
            "stages": {
                "shortlist": {
                    "status": "completed",
                    "audit_sample": [{"job_url": "https://example.com/audit"}],
                },
                "ranking": {"status": "not_reached"},
            },
        }
    }
    payload = _build_stage_transition_artifacts_payload_dict(
        run_id="run-stage-resume-1",
        summary={
            "stage_transition_artifacts": {
                "schema_version": "stage_transition_artifacts_v7",
                "stages": {
                    "shortlist": {"status": "completed", "audit_sample": []},
                    "ranking": {"status": "completed", "output_counts": {"ranked_jobs": 1}},
                },
            }
        },
        finished_at=finished_at,
        prior_stage_transition_artifacts=prior_payload,
        stages_completed_before_segment=["normalize", "enrich", "rule_filter", "shortlist"],
    )

    stages = payload["artifacts"]["stages"]
    assert stages["shortlist"] == prior_payload["artifacts"]["stages"]["shortlist"]
    assert stages["ranking"]["output_counts"] == {"ranked_jobs": 1}


def test_shared_progress_snapshot_persists_normalized_pipeline_state() -> None:
    from fitcv_cp.worker_job import _persist_shared_progress_snapshot

    snapshot_at = datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc)
    from fitcv_cp.models import PipelineRun

    run_record = PipelineRun(
        run_id="run-1",
        status=RunStatus.RUNNING,
        triggered_by="tester",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path=".env.yaml",
        created_at=snapshot_at,
        stage_transition_artifacts_json=None,
        completed_stages=[],
    )
    summary = {
        "completed_stages": ["normalize", "enrich"],
        "last_completed_stage": "enrich",
        "stage_transition_artifacts": {"stages": {}},
        "export_results": [],
    }
    with patch("fitcv_cp.worker_job.update_run_status"), \
         patch("fitcv_cp.worker_job.update_run_progress"), \
         patch("fitcv_cp.worker_job.update_run_stage_transition_artifacts"), \
         patch("fitcv_cp.worker_job._persist_mapping_suggestions_snapshot"), \
         patch("fitcv_cp.worker_job._synonym_propose_enabled_from_run_record", return_value=False), \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        _persist_shared_progress_snapshot(
            run_id="run-1",
            run_record=run_record,
            summary=summary,
            snapshot_at=snapshot_at,
            client=None,
            run_status=RunStatus.RUNNING,
        )

    transition = mock_commit_transition.call_args.kwargs
    assert transition["status"] is RunStatus.RUNNING
    assert transition["summary"] is summary
    assert transition["snapshot_summary"] is summary
    assert transition["snapshot_stage_delta"] is True
    assert transition["snapshot_at"] == snapshot_at
    assert "stage_transition_artifacts_json" in transition["compatibility_fields"]


def test_worker_threads_typed_stage_record_delta_into_snapshot_commit() -> None:
    from fitcv_cp.models import PipelineRun
    from fitcv_cp.worker_job import _persist_shared_progress_snapshot

    snapshot_at = datetime.datetime(2026, 12, 15, 12, tzinfo=datetime.timezone.utc)
    run_record = PipelineRun(
        run_id="run-typed-progress",
        status=RunStatus.RUNNING,
        triggered_by="tester",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path=".env.yaml",
        created_at=snapshot_at,
        stage_transition_artifacts_json=None,
        completed_stages=[],
    )
    delta = {
        "schema_version": "stage_record_delta.v1",
        "stage_id": "screening",
        "complete": True,
        "record_count": 1,
        "affected_run_job_ids": ["job-a"],
        "records": [{
            "run_job_id": "job-a",
            "stage_id": "screening",
            "status": "passed",
            "outcome_code": "advanced",
            "reason_code": None,
            "evidence": {"marks": []},
        }],
    }
    summary = {
        "completed_stages": ["normalize", "enrich", "rule_filter"],
        "last_completed_stage": "rule_filter",
        "stage_transition_artifacts": {"stages": {"screening": {"status": "completed"}}},
        "stage_record_deltas": [delta],
        "export_results": [{
                "run_job_id": "job-a",
            "job_outcome": {
                "job_key": "input:0",
                "stage": "screening",
                "outcome": "accepted",
            },
        }],
    }
    with patch("fitcv_cp.worker_job.get_run", return_value=run_record), \
         patch("fitcv_cp.worker_job.update_run_status"), \
         patch("fitcv_cp.worker_job.update_run_progress"), \
         patch("fitcv_cp.worker_job.update_run_stage_transition_artifacts"), \
         patch("fitcv_cp.worker_job._persist_mapping_suggestions_snapshot"), \
         patch("fitcv_cp.worker_job._synonym_propose_enabled_from_run_record", return_value=False), \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as mock_commit_transition:
        _persist_shared_progress_snapshot(
            run_id=run_record.run_id,
            run_record=run_record,
            summary=summary,
            snapshot_at=snapshot_at,
            client=None,
            run_status=RunStatus.RUNNING,
        )

    transition = mock_commit_transition.call_args.kwargs
    assert transition["snapshot_stage_delta"] is True
    assert transition["snapshot_summary"]["stage_record_deltas"] == [delta]


def test_worker_uses_full_snapshot_for_legacy_or_partial_run_state() -> None:
    from types import SimpleNamespace

    from fitcv_cp.worker_job import (
        _persist_shared_progress_snapshot,
        _snapshot_stage_delta_is_safe,
    )
    from fitcv_cp.models import PipelineRun

    now = datetime.datetime(2026, 7, 20, 12, tzinfo=datetime.timezone.utc)
    full_summary = {
        "completed_stages": [],
        "stage_transition_artifacts": {"stages": {}},
        "export_results": [],
    }
    run_record = PipelineRun(
        run_id="run-compat",
        status=RunStatus.RUNNING,
        triggered_by="tester",
        trigger_source="test",
        jobs_path="jobs.json",
        config_path=".env.yaml",
        created_at=now,
    )
    assert _snapshot_stage_delta_is_safe(run_record, full_summary)
    typed_delta_summary = {
        **full_summary,
        "last_completed_stage": "rule_filter",
        "export_results": [
            {"run_job_id": "job-a", "job_outcome": {"stage": "screening", "outcome": "accepted"}},
            {"run_job_id": "job-b", "job_outcome": {"stage": "screening", "outcome": "rejected"}},
        ],
        "stage_record_deltas": [{
            "schema_version": "stage_record_delta.v1",
            "stage_id": "screening",
            "complete": True,
            "record_count": 2,
            "affected_run_job_ids": ["job-a", "job-b"],
            "records": [
                {
                    "run_job_id": "job-a", "stage_id": "screening", "status": "passed",
                    "outcome_code": "advanced", "reason_code": None, "evidence": {},
                },
                {
                    "run_job_id": "job-b", "stage_id": "screening", "status": "rejected",
                    "outcome_code": "rejected", "reason_code": "policy_rejected", "evidence": {},
                },
            ],
        }],
    }
    assert _snapshot_stage_delta_is_safe(run_record, typed_delta_summary)
    assert not _snapshot_stage_delta_is_safe(
        run_record,
        {
            **typed_delta_summary,
            "stage_record_deltas": [{
                "stage_id": "screening",
                "affected_run_job_ids": ["job-a", "job-b"],
                "records": [typed_delta_summary["stage_record_deltas"][0]["records"][0]],
            }],
        },
    )
    malformed_status_summary = {
        **typed_delta_summary,
        "stage_record_deltas": [{
            **typed_delta_summary["stage_record_deltas"][0],
            "records": [{
                **typed_delta_summary["stage_record_deltas"][0]["records"][0],
                "status": ["passed"],
            }, typed_delta_summary["stage_record_deltas"][0]["records"][1]],
        }],
    }
    assert not _snapshot_stage_delta_is_safe(run_record, malformed_status_summary)
    assert not _snapshot_stage_delta_is_safe(
        run_record,
        {**typed_delta_summary, "export_results": None},
    )
    assert not _snapshot_stage_delta_is_safe(run_record, {"completed_stages": []})
    # This is the shape emitted by the live pipeline stage-progress callback:
    # artifact metadata is present, but no authoritative changed export rows.
    assert not _snapshot_stage_delta_is_safe(
        run_record,
        {"completed_stages": ["screening"], "stage_transition_artifacts": {"stages": {}}},
    )
    assert not _snapshot_stage_delta_is_safe(SimpleNamespace(), full_summary)

    with patch("fitcv_cp.worker_job._persist_mapping_suggestions_snapshot"), \
         patch("fitcv_cp.worker_job._synonym_propose_enabled_from_run_record", return_value=False), \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition") as commit:
        _persist_shared_progress_snapshot(
            run_id="run-compat",
            run_record=SimpleNamespace(),
            summary=full_summary,
            snapshot_at=now,
            client=None,
            run_status=RunStatus.RUNNING,
        )

    transition = commit.call_args.kwargs
    assert transition["snapshot_summary"] is full_summary
    assert transition["snapshot_stage_delta"] is False










def test_new_results_export_does_not_freeze_retired_decision_feedback_source() -> None:
    from fitcv_cp.worker_job import _build_results_export_payload

    run_record = MagicMock(
        triggered_by="admin",
        run_mode="run_all",
        created_at=None,
        started_at=None,
        jobs_path="data/jobs.json",
        jobs_input_source="upload",
        candidate_profile_source="snapshot",
        candidate_profile_json=json.dumps(
            {"preferences": {"target_role": "Data Engineer", "preferred_locations": ["Berlin"]}}
        ),
    )
    config = {
        "decision_learning_policy": {
            "policy_version": "decision-learning-v2",
            "domain_id": "ranking_v1",
            "rating_scale": {
                "version": "application-interest-v1",
                "unrated_label": "unrated",
                "labels": {
                    "1": "definitely not interested",
                    "2": "low application interest",
                    "3": "might consider applying",
                    "4": "strong application interest",
                    "5": "would prioritize applying",
                },
            },
            "preference_compiler": {
                "compiler_version": "preference-compiler-v1",
                "minimum_rating_gap": 2,
                "gap_evidence_weights": {"1": 1.0, "2": 2.0, "3": 3.0, "4": 4.0},
                "max_episode_evidence_budget": 12.0,
            },
            "inverse_optimization": {
                "optimizer_version": "latent-residual-v1",
                "learned_alpha": 0.05,
                  "learned_alpha_bounds": {"minimum": 0.01, "maximum": 0.10, "step": 0.01},
                "preference_margin": 0.02,
                "preference_regularization": 1.0,
                "preference_vector_norm_bound": 1.0,
                "solver": {"name": "CLARABEL", "max_iter": 200},
                "numeric_tolerances": {
                    "feasibility_absolute": 1.0e-7,
                    "numeric_equivalence_absolute": 1.0e-6,
                },
                "evaluation": {
                    "evaluation_version": "episode-grouped-v1",
                    "leave_one_episode_out_max_episodes": 8,
                    "grouped_fold_count": 5,
                },
                "activation": {
                    "activation_version": "ranking-policy-lifecycle-v1",
                    "minimum_fold_vector_stability": 0.0,
                },
            },
        },
        "ranking_policy": {"policy_version": "ranking-v2"},
        "ranking_contract": {"ranking_contract_fingerprint": "ranking-contract"},
        "embedding_model": "test-model",
    }
    export_results = [
        {
            "job_url": "https://example.test/1",
            "source_job_url": "https://example.test/1",
            "raw_job_fingerprint": "raw-1",
            "pipeline_status": "scored_not_ranked",
            "shortlist_origin": "vector_search",
            "scores": {"baseline_fit": 0.8, "baseline_fit_label": "stretch"},
            "normalized_embedding": [1.0, 0.0],
            "embedding_contract_fingerprint": "embedding-contract",
        }
    ]

    payload = json.loads(
        _build_results_export_payload(
            run_id="run-1",
            run_record=run_record,
            effective_config=config,
            summary={"total_jobs": 1, "passed_filter": 1, "ranked": 0, "cvs_generated": 0},
            export_results=export_results,
            finished_at=datetime.datetime(2026, 7, 16, tzinfo=datetime.timezone.utc),
            replay_context={"replay_mode": "strict", "replay_source_run_id": "run-1", "policy_registry_version": "v1"},
        )
    )

    assert payload["schema_version"] == "results_job_ledger_v4"
    assert "decision_feedback_source" not in payload


def test_verify_jobs_input_projection_accepts_exact_snapshot(tmp_path) -> None:
    from types import SimpleNamespace
    from fitcv_cp.worker_job import _verify_jobs_input_projection

    snapshot = '[{"title":"Data Engineer"}]'
    path = tmp_path / "jobs.json"
    path.write_text(snapshot, encoding="utf-8")
    run = SimpleNamespace(
        jobs_path=str(path),
        jobs_input_json=snapshot,
        jobs_input_manifest_json=json.dumps(
            {"canonical_sha256": hashlib.sha256(snapshot.encode("utf-8")).hexdigest()}
        ),
    )

    _verify_jobs_input_projection(run, str(path))


def test_verify_jobs_input_projection_rejects_drift_and_wrong_path(tmp_path) -> None:
    from types import SimpleNamespace
    from fitcv_cp.worker_job import JobsInputIntegrityError, _verify_jobs_input_projection

    snapshot = '[{"title":"Data Engineer"}]'
    path = tmp_path / "jobs.json"
    path.write_text("[]", encoding="utf-8")
    run = SimpleNamespace(
        jobs_path=str(path),
        jobs_input_json=snapshot,
        jobs_input_manifest_json=json.dumps(
            {"canonical_sha256": hashlib.sha256(snapshot.encode("utf-8")).hexdigest()}
        ),
    )

    with pytest.raises(JobsInputIntegrityError, match="projection bytes"):
        _verify_jobs_input_projection(run, str(path))
    with pytest.raises(JobsInputIntegrityError, match="queued jobs_path"):
        _verify_jobs_input_projection(run, str(tmp_path / "other.json"))


def test_verify_jobs_input_projection_preserves_legacy_runs() -> None:
    from types import SimpleNamespace
    from fitcv_cp.worker_job import _verify_jobs_input_projection

    _verify_jobs_input_projection(SimpleNamespace(jobs_input_json=None), "missing.json")


def test_verify_jobs_input_projection_resolves_relative_run_path_from_config_directory(tmp_path) -> None:
    from types import SimpleNamespace
    from fitcv_cp.worker_job import _verify_jobs_input_projection

    snapshot = '[{"title":"Data Engineer"}]'
    config_path = tmp_path / "probe" / ".env.yaml"
    projection = config_path.parent / "data" / "uploads" / "run_jobs.json"
    projection.parent.mkdir(parents=True)
    projection.write_text(snapshot, encoding="utf-8")
    run = SimpleNamespace(
        jobs_path="data/uploads/run_jobs.json",
        jobs_input_json=snapshot,
        jobs_input_manifest_json=json.dumps(
            {"canonical_sha256": hashlib.sha256(snapshot.encode("utf-8")).hexdigest()}
        ),
    )

    _verify_jobs_input_projection(
        run,
        str(projection),
        config_path=str(config_path),
    )


def test_verify_jobs_input_projection_fails_closed_for_incomplete_managed_run() -> None:
    from types import SimpleNamespace
    from fitcv_cp.worker_job import JobsInputIntegrityError, _verify_jobs_input_projection

    run = SimpleNamespace(run_input_contract_version="managed_v1", jobs_input_json=None)

    with pytest.raises(JobsInputIntegrityError, match="managed run input snapshot"):
        _verify_jobs_input_projection(run, "missing.json")


def test_load_ranking_cv_handoff_rebuilds_fingerprint_from_persisted_source_job() -> None:
    from fitcv.enrich import build_raw_job_fingerprint
    from fitcv.ranking_contract import build_ranking_cv_handoff
    from fitcv_cp import worker_job

    source_job = {
        "job_url": "https://example.com/job-fingerprint",
        "title": "Data Engineer",
        "company_name": "Example",
        "location": "Remote",
        "description": "Build data products.",
        "source": "fixture",
    }
    raw_fingerprint = build_raw_job_fingerprint(source_job)["fingerprint"]
    handoff = build_ranking_cv_handoff(
        {
            "canonical_job_identity": raw_fingerprint,
            "job_qualifiers": {"title": "Data Engineer"},
            "baseline_rank": 1,
            "baseline_score": 0.8,
            "evidence_ids": [],
            "confirmed_gaps": [],
            "confirmed_unknowns": [],
            "score_status": "valid",
            "disposition": "admitted",
            "retry_eligible": False,
            "ranking_order_version": "order-v1",
            "ranking_policy_version": "policy-v1",
            "ranking_contract_version": "ranking_score_v1",
        },
        candidate_profile_revision="profile-v1",
        source_provenance={"source": "test"},
    )
    run = MagicMock(
        stage_transition_artifacts_json=json.dumps(
            {
                "artifacts": {
                    "stages": {
                        "ranking": {
                            "ranking_cv_handoff": {
                                "status": "complete",
                                "items": [handoff],
                            }
                        }
                    }
                }
            }
        )
    )

    assert worker_job._load_ranking_cv_handoff_for_job(run, source_job) == handoff


def test_load_manual_ranking_handoff_rebuilds_legacy_missing_job_qualifiers_from_export() -> None:
    from fitcv_cp import worker_job

    source_job = {
        "job_url": "https://example.com/job-legacy-handoff",
        "title": "Working Student - AI Strategy",
        "description": "Support AI strategy initiatives with Python and research.",
        "raw_job_fingerprint": "fp-legacy-handoff",
    }
    run = MagicMock(
        candidate_profile_json=json.dumps(
            {
                "_runtime_compatibility": {"candidate_profile_revision": 7},
                "skills": ["Python"],
            }
        ),
        effective_settings_json=json.dumps({"pipeline": {"final_top_n": 15}}),
        results_export_json=json.dumps(
            {
                "results": [
                    {
                        "raw_job_fingerprint": "fp-legacy-handoff",
                        "job_url": source_job["job_url"],
                        "scores": {
                            "ai_score": 0.72,
                            "score_status": "valid",
                            "baseline_rank": 18,
                            "final_rank": 18,
                        },
                    }
                ]
            }
        ),
        stage_transition_artifacts_json=json.dumps(
            {
                "artifacts": {
                    "stages": {
                        "ranking": {
                            "decision_summary": {
                                "ranking_policy_version": "policy-v1",
                                "ranking_order_version": "ai_only_v1",
                            },
                            "ranking_cv_handoff": {
                                "items": [
                                    {
                                        "schema_version": "ranking_cv_handoff_v1",
                                        "canonical_job_identity": "fp-legacy-handoff",
                                        "baseline_rank": 18,
                                        "baseline_score": 0.72,
                                        "score_status": "valid",
                                        "disposition": "admitted",
                                        "retry_eligible": False,
                                        "evidence_ids": [],
                                        "confirmed_gaps": [],
                                        "confirmed_unknowns": [],
                                        "candidate_profile_revision": "profile-v1",
                                        "ranking_order_version": "ai_only_v1",
                                        "ranking_policy_version": "policy-v1",
                                        "ranking_contract_version": "ranking_score_v1",
                                        "source_provenance": {"stage": "ranking"},
                                        "handoff_fingerprint": "legacy-incomplete",
                                    }
                                ]
                            },
                        }
                    }
                }
            }
        ),
    )

    rebuilt = worker_job._load_ranking_cv_handoff_for_job(
        run,
        source_job,
        allow_outside_cutoff_export_fallback=True,
    )

    assert rebuilt is not None
    assert rebuilt["canonical_job_identity"] == "fp-legacy-handoff"
    assert rebuilt["job_qualifiers"] == {"title": "Working Student - AI Strategy"}
    assert rebuilt["baseline_rank"] == 18
    assert rebuilt["baseline_score"] == 0.72
    assert rebuilt["candidate_profile_revision"] == "7"

    run.stage_transition_artifacts_json = run.stage_transition_artifacts_json.replace(
        '"ranking_cv_handoff_v1"', '"unknown_handoff_version"'
    )
    with pytest.raises(ValueError, match="ranking_cv_handoff.schema_version"):
        worker_job._load_ranking_cv_handoff_for_job(
            run,
            source_job,
            allow_outside_cutoff_export_fallback=True,
        )


def test_langgraph_cv_preparation_receives_reconstructed_ranking_qualifiers(monkeypatch, tmp_path: Path) -> None:
    from fitcv.ranking_contract import build_ranking_cv_handoff
    from fitcv_cp import worker_job
    import fitcv.pipeline as pipeline_module

    handoff = build_ranking_cv_handoff(
        {
            "canonical_job_identity": "fp-manual-qualifiers",
            "job_qualifiers": {"title": "Working Student - AI Strategy", "seniority": "student"},
            "baseline_rank": 18,
            "baseline_score": 0.72,
            "score_status": "valid",
            "disposition": "admitted",
            "retry_eligible": False,
            "evidence_ids": [],
            "confirmed_gaps": [],
            "confirmed_unknowns": [],
            "ranking_order_version": "ai_only_v1",
            "ranking_policy_version": "policy-v1",
            "ranking_contract_version": "ranking_score_v1",
            "source_provenance": {"stage": "ranking", "raw_job_fingerprint": "fp-manual-qualifiers"},
        },
        candidate_profile_revision="7",
    )
    observed: dict[str, Any] = {}

    def build_inputs(rows, profile, config):
        observed["job"] = dict(rows[0])
        return ([{
            "ranking_cv_handoff": handoff,
            "job_snapshot": {},
            "evidence_used": [],
            "evidence_selection_summary": {},
            "analysis_input_summary": {},
            "analysis_grounding": None,
            "gap_summary": {},
            "fit_classification": "stretch",
        }], [])

    monkeypatch.setattr(pipeline_module, "_build_direct_cv_generation_inputs", build_inputs)
    monkeypatch.setattr(pipeline_module, "_run_cv_workflow_generation", lambda **kwargs: {})
    monkeypatch.setattr(pipeline_module, "_adapt_cv_workflow_result", lambda result, **kwargs: {})

    worker_job._run_langgraph_regeneration(
        run_job_id="run-job-manual-qualifiers",
        target_record={
            "run_job_id": "run-job-manual-qualifiers",
            "job_url": "https://example.com/manual-qualifiers",
            "final_rank": 18,
            "manual_selection": {"selected": True, "reason": "source-backed recovery"},
        },
        job={"run_job_id": "run-job-manual-qualifiers", "job_url": "https://example.com/manual-qualifiers"},
        profile={"skills": ["Python"]},
        config={},
        ranking_cv_handoff=handoff,
        artifact_dir=tmp_path,
    )

    assert observed["job"]["job_qualifiers"] == handoff["job_qualifiers"]


def test_direct_ranking_handoff_failure_is_attributed_to_ranking() -> None:
    summary = {
        "cv_generation_debug_records": [
            {
                "status": "generation_failed",
                "error": {"stage": "ranking", "code": "handoff_identity_conflict"},
            }
        ],
    }

    assert _stage_handoff_failure(summary) == {
        "failure_code": "handoff_identity_conflict",
        "stage": "ranking",
    }


def test_direct_fit_ineligible_job_is_skipped_not_a_worker_technical_failure() -> None:
    from fitcv_cp.worker_job import _stage_technical_failure

    summary = {
        "stage_transition_artifacts": {
            "stages": {
                "ranking": {"status": "completed", "output_counts": {"ranked_jobs": 1}},
                "cv_generation": {"status": "skipped"},
            }
        },
        "cv_generation_debug_records": [
            {
                "status": "skipped_fit_gate",
                "error": {"stage": "ranking", "code": "ranking_fit_ineligible"},
            }
        ],
    }

    assert _stage_handoff_failure(summary) is None
    assert _stage_technical_failure(summary) is None


def test_execute_manual_cv_generation_runs_stage7_preserves_ranking_and_persists_audit() -> None:
    from fitcv.enrich import build_raw_job_fingerprint
    from fitcv.ranking_contract import build_ranking_cv_handoff
    from fitcv_cp.worker_job import execute_manual_cv_generation

    now = datetime.datetime.now(datetime.timezone.utc)
    source_job = {
        "run_job_id": "run-job-16",
        "job_url": "https://example.com/job-16",
        "final_rank": 17,
        "title": "Applied AI Engineer",
        "company_name": "Acme",
        "description": "Build applied ML and Python data workflows.",
        "source": "fixture",
    }
    raw_fp = build_raw_job_fingerprint(source_job)["fingerprint"]
    outside_handoff = build_ranking_cv_handoff(
        {
            "canonical_job_identity": raw_fp,
            "job_qualifiers": {"title": "Applied AI Engineer"},
            "baseline_rank": 16,
            "final_rank": 16,
            "baseline_score": 0.67,
            "ai_score": 0.67,
            "baseline_fit": 0.67,
            "evidence_ids": [],
            "confirmed_gaps": [],
            "confirmed_unknowns": [],
            "score_status": "valid",
            "disposition": "admitted",
            "retry_eligible": False,
            "ranking_order_version": "ai_only_v1",
            "ranking_policy_version": "policy-v1",
            "ranking_contract_version": "ranking_score_v1",
        },
        candidate_profile_revision="profile-v1",
        source_provenance={"stage": "ranking", "raw_job_fingerprint": raw_fp},
    )
    effective_config = {"pipeline": {"final_top_n": 15}}
    run = PipelineRun(
        run_id="run-manual-worker-1",
        status=RunStatus.SUCCEEDED,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps({
            "candidate_profile_id": "prof-1",
            "revision": "profile-v1",
            "name": "Candidate",
            "skills": ["Python"],
        }),
        effective_settings_json=json.dumps(effective_config),
        stage_transition_artifacts_json=json.dumps({
            "artifacts": {
                "stages": {
                    "ranking": {
                        "output_counts": {"ranked_jobs": 15, "final_top_n": 15},
                        "ranking_cv_handoff": {
                            "status": "complete",
                            "items": [],
                            "outside_cutoff_items": [outside_handoff],
                        },
                    }
                }
            }
        }),
    )
    pdf_bytes = b"%PDF-1.7\nmanual\n"
    generation = {
        "status": "accepted",
        "outcome": "accepted",
        "verdict": "PASS",
        "revision_count": 1,
        "revision_budget": 3,
        "termination_reason": "validator_pass",
        "fit_classification": "stretch",
        "markdown_final": "# Manual CV\n",
        "structured_cv_final": {"name": "Candidate"},
        "cv_generation_input_fingerprint": "manual-fp",
        "cv_generation_reuse_status": "fresh_compute",
        "model": "model-1",
        "trace_id": "trace-manual-1",
        "render_acceptance": {
            "render_status": "pass",
            "renderer_status": "rendered",
            "page_count": 1,
            "page_fit_status": "pass",
            "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
            "content_sha256": hashlib.sha256(b"# Manual CV\n").hexdigest(),
            "template_sha256": "c" * 64,
            "render_config_fingerprint": "d" * 64,
            **build_render_proof_identity({"name": "Candidate"}, effective_config),
            "native_page_geometry": "A4",
            "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
        },
    }

    captured_analysis: list[dict[str, Any]] = []

    def _fake_langgraph(**kwargs):
        artifact_path = Path(kwargs["artifact_dir"], "attempt-001.pdf")
        artifact_path.write_bytes(pdf_bytes)
        generation["render_acceptance"]["artifact_pdf_path"] = str(artifact_path)
        captured_analysis.append(dict(kwargs["target_record"]))
        return (
            {
                "status": "ready_for_generation",
                "fit_classification": "stretch",
                "job_url": source_job["job_url"],
                "gap_summary": {"confirmed_gaps": []},
                "requirement_coverage": [],
            },
            generation,
        )

    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job.list_run_structured_jobs", return_value=[source_job]), \
         patch("fitcv_cp.worker_job.reserve_cv_regeneration", return_value={
             "version_id": "cv-manual-1", "generation_status": "pending", "idempotent_replay": False
         }), \
         patch("fitcv_cp.worker_job.update_cv_version", return_value={
             "generation_status": "generated", "content_checksum": "chk-1"
         }) as mock_update_version, \
         patch("fitcv_cp.worker_job.insert_cv_evaluation_row"), \
         patch("fitcv_cp.worker_job.update_cv_evaluation"), \
         patch("fitcv_cp.worker_job.insert_cv_review_event"), \
         patch("fitcv_cp.worker_job.record_manual_cv_stage_result") as mock_record_stage, \
         patch("fitcv_cp.worker_job._run_langgraph_regeneration", side_effect=_fake_langgraph) as mock_regen, \
         patch("fitcv_cp.worker_job.append_event") as mock_event:
        execute_manual_cv_generation(
            run_id="run-manual-worker-1",
            run_job_id="run-job-16",
            job_url=source_job["job_url"],
            reason="Relevant research engineer overlap",
            actor="operator",
            cv_version_id="cv-manual-1",
            idempotency_key="idem-manual-1",
            action_id="action-manual-1",
        )

    mock_regen.assert_called_once()
    assert mock_regen.call_args.kwargs["ranking_cv_handoff"]["baseline_rank"] == 16
    assert mock_regen.call_args.kwargs["target_record"]["final_rank"] == 17
    assert mock_regen.call_args.kwargs["ranking_cv_handoff"]["baseline_score"] == 0.67
    assert captured_analysis[0]["manual_selection"]["selected"] is True
    assert captured_analysis[0]["manual_selection"]["reason"] == "Relevant research engineer overlap"
    persisted_meta = mock_update_version.call_args_list[-1].kwargs["metadata"]
    assert persisted_meta["quality_warnings_json"]["manual_selection"]["reason"] == "Relevant research engineer overlap"
    assert persisted_meta["quality_warnings_json"]["manual_selection"]["baseline_rank"] == 16
    mock_record_stage.assert_called()
    event_stages = [call.args[0].stage for call in mock_event.call_args_list]
    assert "cv_manual_generation_started" in event_stages
    assert "cv_manual_generation_succeeded" in event_stages


def test_execute_manual_cv_generation_uses_persisted_source_url_for_unranked_identity() -> None:
    from fitcv_cp.worker_job import _manual_job_source_url, execute_manual_cv_generation

    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="run-manual-url-identity",
        status=RunStatus.SUCCEEDED,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps({"revision": "profile-v1", "skills": ["Python"]}),
        effective_settings_json=json.dumps({"pipeline": {"final_top_n": 15}}),
    )
    job_url = "https://example.com/jobs/manual-source-only"
    source_job = {
        "run_job_id": "run-job-manual-source-only",
        "source_url": job_url,
        "title": "Working Student, AI Strategy",
        "description": "Support AI strategy research and evaluation.",
    }
    observed: dict[str, Any] = {}

    def run_target_loader(**kwargs) -> None:
        target = kwargs["target_record_loader"](
            run=run,
            job=source_job,
            run_job_id=source_job["run_job_id"],
            normalized_job_url=job_url,
            config={"pipeline": {"final_top_n": 15}},
            ranking_cv_handoff=None,
        )
        observed.update(target)

    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job.list_run_structured_jobs", return_value=[source_job]), \
         patch("fitcv_cp.worker_job.get_run_job", return_value=None), \
         patch("fitcv_cp.worker_job.list_cv_versions", return_value=[]), \
         patch("fitcv_cp.worker_job._execute_single_job_stage7", side_effect=run_target_loader):
        execute_manual_cv_generation(
            run_id=run.run_id,
            run_job_id=source_job["run_job_id"],
            job_url=job_url,
            reason="Review suitable student role outside ranking cutoff",
            actor="operator",
            cv_version_id="cv-manual-source-only",
        )

    assert observed["canonical_job_identity"] == job_url
    assert observed["job_url"] == job_url
    assert observed["final_rank"] is None
    assert observed["ai_score"] is None
    assert observed["score_status"] == "unscored"
    assert observed["manual_selection"]["unranked"] is True
    assert _manual_job_source_url({"job_url": job_url}) == _manual_job_source_url(source_job)


def test_manual_source_only_identity_survives_stage7_handoff_validation(monkeypatch, tmp_path) -> None:
    from fitcv_cp import worker_job
    from fitcv import pipeline as pipeline_module

    source_url = "https://example.com/jobs/source-only-stage7"
    target_record = {
        "run_job_id": "rj-source-only",
        "source_snapshot": {"url": source_url},
        "manual_selection": {"selected": True},
    }
    job = {"run_job_id": "rj-source-only", "source_url": source_url}
    analysis = {
        "job_snapshot": {"source_url": source_url},
        "evidence_used": [],
        "evidence_selection_summary": {},
        "analysis_input_summary": {},
        "analysis_grounding": None,
        "gap_summary": {},
        "fit_classification": "strong",
    }
    workflow_calls: list[dict] = []

    monkeypatch.setattr(pipeline_module, "_build_direct_cv_generation_inputs", lambda *_args, **_kwargs: ([analysis], []))
    monkeypatch.setattr(
        pipeline_module,
        "_run_cv_workflow_generation",
        lambda **kwargs: workflow_calls.append(kwargs) or {"status": "accepted"},
    )
    monkeypatch.setattr(pipeline_module, "_adapt_cv_workflow_result", lambda *_args, **_kwargs: {"status": "accepted"})

    result = worker_job._run_langgraph_regeneration(
        run_job_id="rj-source-only",
        target_record=target_record,
        job=job,
        profile={"skills": ["Python"]},
        config={},
        ranking_cv_handoff=None,
        artifact_dir=tmp_path,
    )

    assert result[0] is analysis
    assert workflow_calls[0]["job"]["source_url"] == source_url


def test_manual_rank_does_not_substitute_baseline_for_missing_final_rank() -> None:
    from fitcv_cp.worker_job import execute_manual_cv_generation

    now = datetime.datetime.now(datetime.timezone.utc)
    job_url = "https://example.com/jobs/final-rank-missing"
    run = PipelineRun(
        run_id="run-manual-final-rank-missing",
        status=RunStatus.SUCCEEDED,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps({"revision": "profile-v1", "skills": ["Python"]}),
        effective_settings_json=json.dumps({"pipeline": {"final_top_n": 15}}),
    )
    job = {
        "run_job_id": "rj-final-rank-missing",
        "job_url": job_url,
        "title": "Working Student, AI Strategy",
        "description": "Support AI strategy research.",
        "baseline_rank": 22,
    }
    handoff = {"score_status": "valid", "baseline_score": 0.8, "baseline_rank": 22}

    def invoke_target_loader(**kwargs):
        return kwargs["target_record_loader"](
            run=run,
            job=job,
            run_job_id=job["run_job_id"],
            normalized_job_url=job_url,
            config={"pipeline": {"final_top_n": 15}},
            ranking_cv_handoff=handoff,
        )

    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job.list_run_structured_jobs", return_value=[job]), \
         patch("fitcv_cp.worker_job.get_run_job", return_value=None), \
         patch("fitcv_cp.worker_job.list_cv_versions", return_value=[]), \
         patch("fitcv_cp.worker_job._execute_single_job_stage7", side_effect=invoke_target_loader):
        with pytest.raises(ValueError, match="manual_selection_rank_unavailable"):
            execute_manual_cv_generation(
                run_id=run.run_id,
                run_job_id=job["run_job_id"],
                job_url=job_url,
                reason="Review suitable student role",
                actor="operator",
            )


def test_execute_manual_cv_generation_rejects_missing_reason_or_invalid_score() -> None:
    from fitcv_cp.worker_job import execute_manual_cv_generation

    now = datetime.datetime.now(datetime.timezone.utc)
    run = PipelineRun(
        run_id="run-manual-reject",
        status=RunStatus.SUCCEEDED,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps({"candidate_profile_id": "prof-1", "revision": "1", "skills": ["Python"]}),
        effective_settings_json=json.dumps({"pipeline": {"final_top_n": 15}}),
    )

    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job.get_run_job", return_value=None), \
         patch("fitcv_cp.worker_job.list_run_structured_jobs", return_value=[
             {
                 "run_job_id": "run-job-no-id",
                 "title": "Applied AI Engineer",
                 "description": "Build ML systems.",
             },
             {
                 "run_job_id": "run-job-screen-rej",
                 "job_url": "https://example.com/job-screen-rej",
                 "canonical_job_identity": "fp-screen-rej",
                 "title": "Restricted Role",
                 "description": "Build ML systems.",
                 "screening_excluded": True,
                 "eligibility_decision": "reject",
             },
             {
                 "run_job_id": "run-job-top-n",
                 "job_url": "https://example.com/job-top-n",
                 "canonical_job_identity": "fp-top-n",
                 "title": "Top N Role",
                 "description": "Build ML systems.",
                 "final_rank": 3,
             },
         ]), \
         patch("fitcv_cp.worker_job.append_event"):
        with pytest.raises(ValueError, match="manual_selection_reason_required"):
            execute_manual_cv_generation(
                run_id="run-manual-reject",
                run_job_id="run-job-no-id",
                job_url="",
                reason="  ",
                actor="operator",
            )
        with pytest.raises(ValueError, match="manual_selection_identity_unavailable"):
            execute_manual_cv_generation(
                run_id="run-manual-reject",
                run_job_id="run-job-no-id",
                job_url="",
                reason="Valid reason",
                actor="operator",
            )
        with pytest.raises(ValueError, match="manual_selection_screening_ineligible"):
            execute_manual_cv_generation(
                run_id="run-manual-reject",
                run_job_id="run-job-screen-rej",
                job_url="https://example.com/job-screen-rej",
                reason="Should not bypass screening",
                actor="operator",
            )
        with pytest.raises(ValueError, match="manual_selection_not_outside_cutoff"):
            execute_manual_cv_generation(
                run_id="run-manual-reject",
                run_job_id="run-job-top-n",
                job_url="https://example.com/job-top-n",
                reason="Already in Top N",
                actor="operator",
            )


def test_reconstruct_outside_cutoff_handoff_uses_checksum_revision_fallback() -> None:
    from fitcv.candidate import canonical_candidate_checksum
    from fitcv_cp.worker_job import _reconstruct_outside_cutoff_handoff_from_export

    now = datetime.datetime.now(datetime.timezone.utc)
    profile = {
        "candidate_profile_id": "prof-no-rev",
        "skills": ["Python", "SQL"],
        "experiences": [{"role": "Engineer", "company": "Acme", "start": "2020", "end": "2023"}],
    }
    expected_revision = f"checksum:{canonical_candidate_checksum(profile)}"
    run = PipelineRun(
        run_id="run-checksum-fallback",
        status=RunStatus.SUCCEEDED,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps(profile),
        effective_settings_json=json.dumps({"pipeline": {"final_top_n": 15}}),
        results_export_json=json.dumps(
            {
                "results": [
                    {
                        "canonical_job_identity": "fp-outside-18",
                        "raw_job_fingerprint": "fp-outside-18",
                        "job_url": "https://example.com/job-18",
                        "scores": {
                            "ai_score": 0.69,
                            "score_status": "valid",
                            "baseline_rank": 22,
                            "final_rank": 18,
                        },
                    }
                ]
            }
        ),
    )
    ranking_stage = {
        "decision_summary": {
            "ranking_policy_version": "policy-v1",
            "ranking_order_version": "ai_only_v1",
            "ranking_score_contract_version": "ranking_score_v1",
        }
    }
    handoff = _reconstruct_outside_cutoff_handoff_from_export(
        run,
        {
            "run_job_id": "rj-18",
            "canonical_job_identity": "fp-outside-18",
            "raw_job_fingerprint": "fp-outside-18",
            "job_url": "https://example.com/job-18",
            "title": "Data Engineer",
        },
        ranking=ranking_stage,
    )
    assert handoff is not None
    assert handoff["candidate_profile_revision"] == expected_revision
    assert handoff["baseline_rank"] == 22


def test_execute_manual_cv_generation_honors_accepted_snapshot_and_fails_early_on_missing_final_rank() -> None:
    from fitcv.ranking_contract import build_ranking_cv_handoff
    from fitcv_cp.worker_job import execute_manual_cv_generation

    now = datetime.datetime.now(datetime.timezone.utc)
    # 1. Missing final_rank in persisted export row fails early AND transitions reserved cv_version to failed
    outside_handoff_16 = build_ranking_cv_handoff(
        {
            "canonical_job_identity": "fp-16",
            "job_qualifiers": {"title": "Analytics Engineer"},
            "baseline_rank": 16,
            "baseline_score": 0.71,
            "ai_score": 0.71,
            "score_status": "valid",
            "disposition": "admitted",
            "retry_eligible": False,
            "evidence_ids": [],
            "confirmed_gaps": [],
            "confirmed_unknowns": [],
            "ranking_order_version": "ai_only_v1",
            "ranking_policy_version": "policy-v1",
            "ranking_contract_version": "ranking_score_v1",
            "source_provenance": {"stage": "ranking", "raw_job_fingerprint": "fp-16"},
        },
        candidate_profile_revision="1",
    )
    run_missing_rank = PipelineRun(
        run_id="run-missing-rank",
        status=RunStatus.SUCCEEDED,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps({"candidate_profile_id": "prof-1", "revision": "1", "skills": ["Python"]}),
        effective_settings_json=json.dumps({"pipeline": {"final_top_n": 15}}),
        results_export_json=json.dumps(
            {
                "results": [
                    {
                        "canonical_job_identity": "fp-16",
                        "raw_job_fingerprint": "fp-16",
                        "job_url": "https://example.com/job-16",
                        "scores": {"ai_score": 0.71, "score_status": "valid", "baseline_rank": 16},
                    }
                ]
            }
        ),
        stage_transition_artifacts_json=json.dumps(
            {
                "artifacts": {
                    "stages": {
                        "ranking": {
                            "ranking_cv_handoff": {
                                "outside_cutoff_items": [outside_handoff_16]
                            }
                        }
                    }
                }
            }
        ),
    )
    with patch("fitcv_cp.worker_job.get_run", return_value=run_missing_rank), \
         patch("fitcv_cp.worker_job.list_run_structured_jobs", return_value=[{
             "run_job_id": "rj-missing",
             "canonical_job_identity": "fp-16",
             "raw_job_fingerprint": "fp-16",
             "job_url": "https://example.com/job-16",
             "description": "Build analytics systems.",
         }]), \
         patch("fitcv_cp.worker_job.list_cv_versions", return_value=[]), \
         patch("fitcv_cp.worker_job.update_cv_version") as mock_upd_ver, \
         patch("fitcv_cp.worker_job.record_manual_cv_stage_result") as mock_rec_stage, \
         patch("fitcv_cp.worker_job.append_event") as mock_evt:
        with pytest.raises(ValueError, match="manual_selection_rank_unavailable"):
            execute_manual_cv_generation(
                run_id="run-missing-rank",
                run_job_id="rj-missing",
                job_url="https://example.com/job-16",
                reason="Missing final rank must fail closed",
                actor="operator",
                cv_version_id="cv-early-fail-1",
                idempotency_key="k-early-1",
                action_id="act-early-1",
            )
    mock_upd_ver.assert_called_once()
    assert mock_upd_ver.call_args.args[0] == "cv-early-fail-1"
    assert mock_upd_ver.call_args.kwargs["generation_status"] == "generation_failed"
    mock_rec_stage.assert_called_once()
    assert mock_rec_stage.call_args.kwargs["status"] == "generation_failed"
    assert [c.args[0].stage for c in mock_evt.call_args_list] == [
        "cv_manual_generation_started",
        "cv_manual_generation_failed",
    ]


def test_execute_manual_cv_generation_distinguishes_lifecycle_vs_artifact_persistence_and_gates_success_event(
    tmp_path: Path,
) -> None:
    from fitcv.ranking_contract import build_ranking_cv_handoff
    from fitcv_cp.worker_job import execute_manual_cv_generation

    now = datetime.datetime.now(datetime.timezone.utc)
    effective_config = {"pipeline": {"final_top_n": 25}}  # drifted higher AFTER acceptance of cutoff=15!
    outside_handoff_18 = build_ranking_cv_handoff(
        {
            "canonical_job_identity": "fp-18",
            "job_qualifiers": {"title": "Data Engineer"},
            "baseline_rank": 30,
            "baseline_score": 0.72,
            "ai_score": 0.72,
            "score_status": "valid",
            "disposition": "admitted",
            "retry_eligible": False,
            "evidence_ids": [],
            "confirmed_gaps": [],
            "confirmed_unknowns": [],
            "ranking_order_version": "ai_only_v1",
            "ranking_policy_version": "policy-v1",
            "ranking_contract_version": "ranking_score_v1",
            "source_provenance": {"stage": "ranking", "raw_job_fingerprint": "fp-18"},
        },
        candidate_profile_revision="1",
    )
    run = PipelineRun(
        run_id="run-persist-split",
        status=RunStatus.SUCCEEDED,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps({"candidate_profile_id": "prof-1", "revision": "1", "skills": ["Python"]}),
        effective_settings_json=json.dumps(effective_config),
        stage_transition_artifacts_json=json.dumps(
            {
                "artifacts": {
                    "stages": {
                        "ranking": {
                            "ranking_cv_handoff": {
                                "outside_cutoff_items": [outside_handoff_18]
                            }
                        }
                    }
                }
            }
        ),
    )
    reserved_snapshot_version = {
        "version_id": "cv-persist-1",
        "generation_status": "pending",
        "manual_selection": {
            "selected": True,
            "configured_final_top_n": 15,
            "baseline_rank": 30,
            "final_rank": 18,
            "reason": "Accepted before config drift",
        },
    }
    pdf_bytes = b"%PDF-1.7\npersist-test\n"
    from fitcv.cv_generator import build_render_proof_identity

    def _fake_langgraph(**kwargs):
        artifact_path = Path(kwargs["artifact_dir"], "attempt-001.pdf")
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_path.write_bytes(pdf_bytes)
        gen = {
            "status": "accepted",
            "fit_classification": "stretch",
            "markdown_final": "# Candidate CV\n",
            "structured_cv_final": {"name": "Candidate"},
            "render_acceptance": {
                "render_status": "pass",
                "page_count": 1,
                "page_fit_status": "pass",
                "artifact_pdf_path": str(artifact_path),
                "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
                "content_sha256": hashlib.sha256(b"# Candidate CV\n").hexdigest(),
                "template_sha256": "c" * 64,
                "render_config_fingerprint": "d" * 64,
                **build_render_proof_identity({"name": "Candidate"}, effective_config),
                "native_page_geometry": "A4",
                "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
            },
        }
        return ({"status": "ready_for_generation", "fit_classification": "stretch"}, gen)

    # Case A: terminal update_cv_version succeeds, then record_manual_cv_stage_result raises!
    # Must NOT overwrite cv_version to generation_failed and MUST NOT emit cv_manual_generation_succeeded.
    update_calls: list[dict[str, object]] = []

    def _track_update(version_id: str, **kwargs: object) -> dict[str, object]:
        update_calls.append({"version_id": version_id, **kwargs})
        return {"generation_status": kwargs.get("generation_status"), "content_checksum": "chk-1"}

    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job.list_run_structured_jobs", return_value=[{
             "run_job_id": "rj-18",
             "canonical_job_identity": "fp-18",
             "raw_job_fingerprint": "fp-18",
             "job_url": "https://example.com/job-18",
             "description": "Build systems.",
             "baseline_rank": 30,
         }]), \
         patch("fitcv_cp.worker_job.list_cv_versions", return_value=[reserved_snapshot_version]), \
         patch("fitcv_cp.worker_job.reserve_cv_regeneration", return_value={
             "version_id": "cv-persist-1", "generation_status": "pending", "idempotent_replay": False
         }), \
         patch("fitcv_cp.worker_job.update_cv_version", side_effect=_track_update), \
         patch("fitcv_cp.worker_job.insert_cv_evaluation_row"), \
         patch("fitcv_cp.worker_job.update_cv_evaluation"), \
         patch("fitcv_cp.worker_job.insert_cv_review_event"), \
         patch("fitcv_cp.worker_job.record_manual_cv_stage_result", side_effect=RuntimeError("db lifecycle write failed")), \
         patch("fitcv_cp.worker_job._run_langgraph_regeneration", side_effect=_fake_langgraph), \
         patch("fitcv_cp.worker_job.append_event") as mock_event:
        with pytest.raises(RuntimeError, match="db lifecycle write failed"):
            execute_manual_cv_generation(
                run_id="run-persist-split",
                run_job_id="rj-18",
                job_url="https://example.com/job-18",
                reason="Accepted before config drift",
                actor="operator",
                cv_version_id="cv-persist-1",
                idempotency_key="k-persist-1",
                action_id="act-persist-1",
            )

    assert [c["generation_status"] for c in update_calls] == ["running", "generated"]
    event_stages = [call.args[0].stage for call in mock_event.call_args_list]
    assert "cv_manual_generation_succeeded" not in event_stages
    assert event_stages[-1] == "cv_manual_generation_failed"
    fail_payload = json.loads(mock_event.call_args_list[-1].args[0].payload_json)
    assert fail_payload["error_code"] == "lifecycle_persistence_failed"
    assert fail_payload["lifecycle_unresolved"] is True

    # Case B: workflow returns generation_failed without raising -> must emit cv_manual_generation_failed, never succeeded
    def _failed_langgraph(**kwargs):
        return (
            {"status": "ready_for_generation", "fit_classification": "stretch"},
            {"status": "generation_failed", "markdown_final": "", "error": {"code": "insufficient_attributable_evidence"}},
        )

    with patch("fitcv_cp.worker_job.get_run", return_value=run), \
         patch("fitcv_cp.worker_job.list_run_structured_jobs", return_value=[{
             "run_job_id": "rj-18",
             "canonical_job_identity": "fp-18",
             "raw_job_fingerprint": "fp-18",
             "job_url": "https://example.com/job-18",
             "description": "Build systems.",
             "baseline_rank": 30,
         }]), \
         patch("fitcv_cp.worker_job.list_cv_versions", return_value=[reserved_snapshot_version]), \
         patch("fitcv_cp.worker_job.reserve_cv_regeneration", return_value={
             "version_id": "cv-persist-2", "generation_status": "pending", "idempotent_replay": False
         }), \
         patch("fitcv_cp.worker_job.update_cv_version", return_value={"generation_status": "generation_failed", "content_checksum": None}), \
         patch("fitcv_cp.worker_job.insert_cv_evaluation_row"), \
         patch("fitcv_cp.worker_job.update_cv_evaluation"), \
         patch("fitcv_cp.worker_job.insert_cv_review_event"), \
         patch("fitcv_cp.worker_job.record_manual_cv_stage_result"), \
         patch("fitcv_cp.worker_job._run_langgraph_regeneration", side_effect=_failed_langgraph), \
         patch("fitcv_cp.worker_job.append_event") as mock_event_fail:
        execute_manual_cv_generation(
            run_id="run-persist-split",
            run_job_id="rj-18",
            job_url="https://example.com/job-18",
            reason="Accepted before config drift",
            actor="operator",
            cv_version_id="cv-persist-1",
            idempotency_key="k-persist-2",
            action_id="act-persist-2",
        )
    assert "cv_manual_generation_succeeded" not in [c.args[0].stage for c in mock_event_fail.call_args_list]
    assert mock_event_fail.call_args_list[-1].args[0].stage == "cv_manual_generation_failed"


@pytest.mark.parametrize(("with_required_source", "with_met_source"), [(False, False), (True, False), (False, True)])
def test_execute_manual_cv_generation_unranked_preserves_artifacts_and_handles_pdf_failure(
    monkeypatch,
    tmp_path: Path,
    with_required_source: bool,
    with_met_source: bool,
) -> None:
    from fitcv.cv_generator import build_markdown_render_proof_identity
    from fitcv.evidence import build_evidence_projection
    from fitcv_cp import sqlite_store
    from fitcv_cp.worker_job import execute_manual_cv_generation

    sqlite_path = tmp_path / "worker-manual-unranked.db"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(sqlite_path))
    sqlite_store.initialize_control_plane_database(
        sqlite_path,
        tmp_path / "missing-candidate-profile.yaml",
    )

    now = datetime.datetime.now(datetime.timezone.utc)
    profile = {
        "candidate_profile_id": "cand-manual-unranked",
        "revision": "rev-1",
        "name": "Candidate Example",
        "skills": ["Python", "AI Strategy"],
        "projects": [
            {
                "name": "Strategy Analytics Engine",
                "summary": "Built executive AI opportunity scoring workflows in Python.",
                "technologies": ["Python", "SQL"],
                "achievements": ["Delivered strategy briefs for leadership"],
            }
        ],
    }
    if with_met_source:
        profile["source_documents"] = [{"id": "language-doc", "origin": "uploaded"}]
        profile["languages"] = [{"id": "lang-en", "name": "English", "level": "C1",
                                 "source_refs": [{"document_id": "language-doc"}]}]
    expected_evidence_ids = {
        item["evidence_id"] for item in build_evidence_projection(profile)["items"]
    }
    effective_config = {"pipeline": {"final_top_n": 10, "evidence_top_k": 5}}
    export_payload = {
        "results": [
            {
                "canonical_job_identity": "fp-top-1",
                "raw_job_fingerprint": "fp-top-1",
                "job_url": "https://example.com/top-1",
                "scores": {"ai_score": 0.92, "score_status": "valid", "baseline_rank": 1, "final_rank": 1},
            }
        ]
    }
    stage_artifacts = {
        "artifacts": {
            "stages": {
                "ranking": {
                    "output_counts": {"ranked_jobs": 1, "final_top_n": 10},
                    "ranking_cv_handoff": {"status": "complete", "items": []},
                }
            }
        }
    }
    run = PipelineRun(
        run_id="run-worker-unranked",
        status=RunStatus.SUCCEEDED,
        triggered_by="admin",
        trigger_source="web",
        jobs_path="data/sample_jobs.json",
        config_path=".env.yaml",
        created_at=now,
        candidate_profile_json=json.dumps(profile),
        effective_settings_json=json.dumps(effective_config),
        results_export_json=json.dumps(export_payload),
        stage_transition_artifacts_json=json.dumps(stage_artifacts),
    )
    sqlite_store.insert_run(run)

    unranked_snapshot = {
        "job_url": "https://example.com/overlooked-unranked",
        "canonical_job_identity": "fp-overlooked-unranked",
        "raw_job_fingerprint": "fp-overlooked-unranked",
        "title": "Working Student - AI in Strategy",
        "description": "Support AI strategy research and analytics workflows with Python.",
        "required_skills": ["Python", "AI Strategy"],
    }
    clearance_note = "Work authorization is not established by the supplied profile."
    if with_required_source:
        quote = "Applicants must be legally entitled to work in Germany."
        unranked_snapshot["description"] += " " + quote
        unranked_snapshot["mandatory_clauses"] = [{"required": True, "source_grounding": "verified",
            "clause_type": "employment_constraint", "source_spans": [{"source_field": "description", "text": quote}]}]
    met_note = "English is recorded as C1. Source requirement: English at least B2"
    if with_met_source:
        quote = "English at least B2"
        unranked_snapshot["description"] += "\nRequirements:\n" + quote
        unranked_snapshot["language_requirements"] = [{
            "language": "English", "requirement_type": "required", "extraction_status": "complete",
            "expected_level": "b2", "evidence": [{"source_field": "description", "text": quote}],
        }]
    top_snapshot = {
        "job_url": "https://example.com/top-1",
        "canonical_job_identity": "fp-top-1",
        "raw_job_fingerprint": "fp-top-1",
        "title": "Top Ranked Job",
        "description": "Top ranked role.",
    }
    with sqlite_store._sqlite_connection(sqlite_path) as conn:
        conn.execute(
            """INSERT INTO run_jobs (run_job_id, run_id, source_index, source_fingerprint, source_snapshot_json, source_url, title, current_stage_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            ("rj-top-1", "run-worker-unranked", 0, "fp-top-1", json.dumps(top_snapshot), top_snapshot["job_url"], top_snapshot["title"], "cv-generation"),
        )
        conn.execute(
            """INSERT INTO run_jobs (run_job_id, run_id, source_index, source_fingerprint, source_snapshot_json, source_url, title, current_stage_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            ("rj-unranked-1", "run-worker-unranked", 1, "fp-overlooked-unranked", json.dumps(unranked_snapshot), unranked_snapshot["job_url"], unranked_snapshot["title"], "shortlisting"),
        )
        conn.execute(
            """INSERT INTO run_job_stage_results (run_job_id, stage_id, status, outcome_code, evidence_json)
               VALUES (?, 'ranking', 'passed', 'ranked_top_n', ?)""",
            ("rj-top-1", json.dumps({"final_rank": 1, "ai_score": 0.92})),
        )
        conn.execute(
            """INSERT INTO cv_versions (
                version_id, run_job_id, ordinal, generation_status, created_at,
                content_blob, content_length, content_checksum, cv_markdown, fit_classification, pdf_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "cv-hist-top-1",
                "rj-top-1",
                1,
                "generated",
                now.isoformat(),
                b"# Historical Top 1 CV\n",
                len(b"# Historical Top 1 CV\n"),
                hashlib.sha256(b"# Historical Top 1 CV\n").hexdigest(),
                "# Historical Top 1 CV\n",
                "strong",
                "generated",
            ),
        )
        conn.commit()

    captured_workflow_calls: list[dict[str, Any]] = []
    pdf_bytes = b"%PDF-1.7\nmanual-unranked\n"

    def _fake_workflow_success(*, artifact_dir, selected_evidence, requirement_context, **_kwargs):
        captured_workflow_calls.append(
            {
                "selected_evidence": list(selected_evidence),
                "requirement_context": dict(requirement_context),
            }
        )
        md = "# Candidate Example\n## Projects\nStrategy Analytics Engine\n"
        pdf_path = Path(artifact_dir) / "cv.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(pdf_bytes)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "revision_count": 1,
            "revision_budget": 2,
            "termination_reason": "validator_pass",
            "cv_markdown": md,
            "check_errors": [],
            "pdf_status": "accepted",
            "input_fingerprint": "wf-fp-1",
            "application_requirements": ["No degree grade is recorded. Do not invent one."] + ([clearance_note] if with_required_source else []) + ([met_note] if with_met_source else []),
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
                **build_markdown_render_proof_identity(md, effective_config),
                "native_page_geometry": "A4",
                "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
            },
        }

    import shutil

    try:
        with patch("fitcv.pipeline.retrieve_evidence_bundle", side_effect=RuntimeError("retrieval unavailable")), \
             patch("fitcv.pipeline.run_cv_workflow", side_effect=_fake_workflow_success):
            execute_manual_cv_generation(
                run_id="run-worker-unranked",
                run_job_id="rj-unranked-1",
                job_url=unranked_snapshot["job_url"],
                reason="Relevant strategy project fit",
                actor="operator",
                cv_version_id="cv-unranked-ok",
                idempotency_key="idem-unranked-ok",
                action_id="act-unranked-ok",
            )

        assert len(captured_workflow_calls) == 1
        used_ids = {item["evidence_id"] for item in captured_workflow_calls[0]["selected_evidence"]}
        assert used_ids & expected_evidence_ids

        versions_unranked = sqlite_store.list_cv_versions("rj-unranked-1")
        v1 = next(v for v in versions_unranked if v["version_id"] == "cv-unranked-ok")
        assert v1["generation_status"] == "generated"
        assert v1["pdf_status"] == "generated"
        assert v1["fit_classification"] is None
        assert v1["submission_clearance"] == ("blocked" if with_required_source else "eligible")
        assert v1["quality_warnings"]["application_requirements"] == ([clearance_note] if with_required_source else [])
        assert v1["quality_warnings"]["application_informational_warnings"] == [
            "No degree grade is recorded. Do not invent one.",
        ] + (["English C1 meets B2. Source requirement: English at least B2"] if with_met_source else [])
        assert v1["quality_warnings"]["application_requirement_assessments"][0]["classification"] == "informational"
        if with_met_source:
            met_assessments = [row for row in v1["quality_warnings"]["application_requirement_assessments"]
                               if row["reason"] == "verified_candidate_requirement_met"]
            assert len(met_assessments) == 1
            assert met_assessments[0]["candidate_proof"]["candidate_evidence_ids"] == ["lang-en"]
        assert v1["manual_selection"]["selected"] is True
        assert v1["manual_selection"]["unranked"] is True
        assert v1["manual_selection"]["ai_score"] is None
        assert v1["manual_selection"]["baseline_rank"] is None
        assert v1["manual_selection"]["final_rank"] is None

        # Second manual attempt where Markdown finalizes cleanly but PDF rendering fails independently:
        # historical CV versions and Ranking artifacts must stay intact.
        def _fake_workflow_pdf_fail(**_kwargs):
            pdf_path = tmp_path / "unreadable-cv.pdf"
            pdf_path.write_bytes(b"%PDF-1.7\noptional artifact")
            return {
                "outcome": "accepted",
                "verdict": "PASS",
                "revision_count": 1,
                "revision_budget": 2,
                "termination_reason": "validator_pass",
                "cv_markdown": "# Candidate Example\n## Summary\nCanonical Markdown preserved\n",
                "check_errors": [],
                "pdf_status": "failed",
                "input_fingerprint": "wf-fp-2",
                "application_requirements": [clearance_note] if with_required_source else [],
                "render_acceptance": {"render_status": "failed", "artifact_pdf_path": str(pdf_path)},
            }

        original_read_bytes = Path.read_bytes

        def fail_optional_pdf_read(path: Path) -> bytes:
            if path.name == "unreadable-cv.pdf":
                raise PermissionError("optional PDF is unavailable")
            return original_read_bytes(path)

        with patch("fitcv.pipeline.retrieve_evidence_bundle", side_effect=RuntimeError("retrieval unavailable")), \
             patch("fitcv.pipeline.run_cv_workflow", side_effect=_fake_workflow_pdf_fail), \
             patch.object(Path, "read_bytes", fail_optional_pdf_read):
            execute_manual_cv_generation(
                run_id="run-worker-unranked",
                run_job_id="rj-unranked-1",
                job_url=unranked_snapshot["job_url"],
                reason="Retry after PDF engine hiccup",
                actor="operator",
                cv_version_id="cv-unranked-pdffail",
                idempotency_key="idem-unranked-pdffail",
                action_id="act-unranked-pdffail",
            )

        versions_after = sqlite_store.list_cv_versions("rj-unranked-1")
        v2 = next(v for v in versions_after if v["version_id"] == "cv-unranked-pdffail")
        assert v2["generation_status"] == "generated"
        assert v2["pdf_status"] == "failed"
        assert v2["pdf_error_code"] is not None
        assert v2["submission_clearance"] == ("blocked" if with_required_source else "eligible")
        assert len(versions_after) == 2
        assert sqlite_store.get_cv_download("cv-unranked-pdffail")["content"].decode("utf-8") == (
            "# Candidate Example\n## Summary\nCanonical Markdown preserved\n"
        )

        # A real PDF retry must preserve the application's original hold, even
        # when the existing CV is content-valid and now has verified PDF bytes.
        recovered_md = v2["cv_markdown"]
        recovered_sha = hashlib.sha256(recovered_md.encode()).hexdigest()
        renderer_identity = build_markdown_render_proof_identity(recovered_md, effective_config)
        render_proof = {**renderer_identity, "render_status": "pass", "renderer_status": "rendered",
            "page_count": 1, "page_fit_status": "pass", "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
            "content_sha256": recovered_sha, "native_page_geometry": "A4",
            "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0}}
        recovered = sqlite_store.attach_cv_pdf_retry("cv-unranked-pdffail", content_checksum=recovered_sha,
            pdf_content=pdf_bytes, render_acceptance=render_proof, renderer_identity=renderer_identity)
        assert recovered["pdf_status"] == "generated"
        assert recovered["submission_clearance"] == ("blocked" if with_required_source else "eligible")
        assert (clearance_note in recovered["quality_warnings"].get("application_requirements", [])) is with_required_source

        # A real SQLite PDF constraint failure must roll back only the PDF-bearing
        # attempt; the worker retries and persists the canonical Markdown row.
        with sqlite_store._sqlite_connection(sqlite_path) as conn:
            conn.execute(
                """CREATE TRIGGER reject_optional_cv_pdf
                   BEFORE UPDATE OF pdf_content_blob ON cv_versions
                   WHEN NEW.version_id='cv-unranked-pdfpersistfail'
                     AND NEW.pdf_content_blob IS NOT NULL
                   BEGIN
                       SELECT RAISE(ABORT, 'optional PDF storage capacity exceeded');
                   END"""
            )
            conn.commit()

        with patch("fitcv.pipeline.retrieve_evidence_bundle", side_effect=RuntimeError("retrieval unavailable")), \
             patch("fitcv.pipeline.run_cv_workflow", side_effect=_fake_workflow_success):
            execute_manual_cv_generation(
                run_id="run-worker-unranked",
                run_job_id="rj-unranked-1",
                job_url=unranked_snapshot["job_url"],
                reason="PDF storage capacity is optional",
                actor="operator",
                cv_version_id="cv-unranked-pdfpersistfail",
                idempotency_key="idem-unranked-pdfpersistfail",
                action_id="act-unranked-pdfpersistfail",
            )

        versions_after_pdf_persistence_failure = sqlite_store.list_cv_versions("rj-unranked-1")
        v3 = next(v for v in versions_after_pdf_persistence_failure if v["version_id"] == "cv-unranked-pdfpersistfail")
        assert v3["generation_status"] == "generated"
        assert v3["pdf_status"] == "failed"
        assert v3["pdf_error_code"] == "pdf_persistence_failed"
        assert v3["submission_clearance"] == ("blocked" if with_required_source else "eligible")
        assert v3["cv_markdown"] == "# Candidate Example\n## Projects\nStrategy Analytics Engine\n"
        assert sqlite_store.get_cv_download("cv-unranked-pdfpersistfail")["content"].decode("utf-8") == v3["cv_markdown"]
        assert len(versions_after_pdf_persistence_failure) == 3

        def _fake_failed_regeneration(**kwargs):
            return {**_fake_workflow_success(**kwargs), "prior_artifact_retained": True,
                    "last_attempt_error_code": "proof_packet_too_large",
                    "last_attempt_error_facts": {"prompt_id": "cv_workflow.compose.v3", "prompt_bytes": 700000, "limit_bytes": 655360}}

        with patch("fitcv.pipeline.retrieve_evidence_bundle", side_effect=RuntimeError("retrieval unavailable")), \
             patch("fitcv.pipeline.run_cv_workflow", side_effect=_fake_failed_regeneration):
            execute_manual_cv_generation(
                run_id="run-worker-unranked", run_job_id="rj-unranked-1", job_url=unranked_snapshot["job_url"],
                reason="Regeneration guard test", actor="operator", cv_version_id="cv-unranked-retained",
                idempotency_key="idem-unranked-retained", action_id="act-unranked-retained",
            )
        versions_retained = sqlite_store.list_cv_versions("rj-unranked-1")
        retained = next(v for v in versions_retained if v["version_id"] == "cv-unranked-retained")
        assert retained["generation_status"] == "generated"
        assert retained["cv_generation_reuse_status"] == "retained_prior_artifact"
        assert retained["cv_markdown"] == v3["cv_markdown"]
        assert retained["quality_warnings"]["last_attempt_failure"]["facts"]["prompt_bytes"] == 700000
        assert "Regeneration failed (proof_packet_too_large); previous CV retained." in retained["quality_warnings"]["warnings"]
        projected_job = sqlite_store.get_run_job("run-worker-unranked", "rj-unranked-1")
        assert projected_job["latest_cv_attempt_status"] == "generation_failed"
        assert projected_job["last_attempt_error"] == "proof_packet_too_large"
        assert projected_job["capabilities"]["download_md"] is True
        assert len(sqlite_store.list_cv_versions("rj-top-1")) == 1
        run_after = sqlite_store.get_run("run-worker-unranked")
        assert json.loads(run_after.results_export_json) == export_payload
        assert json.loads(run_after.stage_transition_artifacts_json) == stage_artifacts
    finally:
        shutil.rmtree(Path("artifacts") / "live_run_run-worker-unranked", ignore_errors=True)


def test_worker_cancellation_poll_throttles_and_ignores_blank_timestamp() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = None
    mock_run.cancel_requested_at = None

    observed_checks: list[bool] = []
    clock = {"now": 10.0}
    poll_responses = iter([
        {"cancel_requested_at": "   "},
        {"cancel_requested_at": "2026-12-15T11:00:00+00:00"},
    ])

    def run_pipeline_stub(**kwargs):
        check = kwargs["cancellation_check"]
        observed_checks.append(check())
        clock["now"] = 10.5
        observed_checks.append(check())
        clock["now"] = 12.1
        observed_checks.append(check())
        return {
            "run_id": "r-cancel-throttle",
            "total_jobs": 0,
            "passed_filter": 0,
            "ranked": 0,
            "cvs_generated": 0,
            "export_results": [],
        }

    with patch("fitcv_cp.worker_job._get_bq", return_value=client), \
         patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
         patch("fitcv_cp.worker_job.time.monotonic", side_effect=lambda: clock["now"]), \
         patch(
             "fitcv_cp.worker_job.get_run_cancellation_state",
             side_effect=lambda _run_id: next(poll_responses),
         ) as mock_cancel_state, \
         patch("fitcv_cp.worker_job.run_pipeline", side_effect=run_pipeline_stub), \
         patch("fitcv_cp.worker_job.update_run_status"), \
         patch("fitcv_cp.worker_job.commit_run_lifecycle_transition"), \
         patch("fitcv_cp.worker_job.append_event"):
        execute_pipeline_run(
            run_id="r-cancel-throttle",
            jobs_path="data/jobs.json",
            config_path=".env.yaml",
        )

    assert observed_checks == [False, False, True]
    assert mock_cancel_state.call_count == 2


def test_worker_determinism_diagnostic_uses_bounded_projection_and_tolerates_non_dict() -> None:
    client = MagicMock()
    client.query.return_value.result.return_value = iter([])
    mock_run = MagicMock()
    mock_run.effective_settings_json = None
    mock_run.cancel_requested_at = None
    mock_run.checkpoint_payload_json = None
    mock_run.triggered_by = "admin"
    mock_run.jobs_input_source = "upload"
    mock_run.candidate_profile_source = "default_config"
    mock_run.created_at = None
    mock_run.started_at = None
    mock_run.finished_at = None
    mock_run.synonym_proposals_json = None
    mock_run.run_mode = "run_all"

    prior_snapshots = [
        {"run_id": "r-legacy-list", "cv_generation_debug_json": "[]"},
        {
            "run_id": "r-prior-mismatch",
            "cv_generation_debug_json": json.dumps({
                "debug_records": [
                    {
                        "status": "validation_failed",
                        "cv_generation_input_fingerprint": "in-fp-1",
                        "validation_evidence_fingerprint": "ev-fp-1",
                    }
                ]
            }),
        },
    ]

    with patch("fitcv_cp.worker_job.run_pipeline", return_value={
        "run_id": "r-det-worker",
        "total_jobs": 1,
        "passed_filter": 1,
        "ranked": 1,
        "cvs_generated": 1,
        "completed_stages": [
            "normalize", "enrich", "rule_filter", "shortlist", "ranking", "cv_analysis", "cv_generation"
        ],
        "cv_generation_debug_records": [
            {
                "status": "accepted",
                "job_url": "https://example.com/det-1",
                "cv_generation_input_fingerprint": "in-fp-1",
                "validation_evidence_fingerprint": "ev-fp-1",
            }
        ],
        "stage_transition_artifacts": {"artifacts": {"stages": {"cv_generation": {"status": "completed"}}}},
        "export_results": [],
    }), patch("fitcv_cp.worker_job._get_bq", return_value=client), \
       patch("fitcv_cp.worker_job.get_run", return_value=mock_run), \
       patch(
           "fitcv_cp.worker_job.list_run_cv_generation_debug_snapshots",
           return_value=prior_snapshots,
       ) as mock_det_snapshots, \
       patch(
           "fitcv_cp.worker_job.list_runs",
           side_effect=AssertionError("determinism check must not hydrate full runs"),
       ), \
       patch("fitcv_cp.worker_job.update_run_status"), \
       patch("fitcv_cp.worker_job.commit_run_lifecycle_transition"), \
       patch("fitcv_cp.worker_job.append_event") as mock_append:
        execute_pipeline_run(
            run_id="r-det-worker",
            jobs_path="data/sample_jobs.json",
            config_path=".env.yaml",
        )

    mock_det_snapshots.assert_called_once_with(exclude_run_id="r-det-worker", limit=50)
    det_events = [
        call.args[0]
        for call in mock_append.call_args_list
        if call.args and getattr(call.args[0], "stage", "") == "determinism_violation"
    ]
    assert len(det_events) == 1
    payload = json.loads(str(det_events[0].payload_json))
    assert payload["mismatch_count"] == 1
    assert payload["mismatches"][0]["prior_run_id"] == "r-prior-mismatch"
    assert payload["mismatches"][0]["current_status"] == "accepted"
    assert payload["mismatches"][0]["prior_status"] == "validation_failed"


def test_debug_render_telemetry_verifies_canonical_long_markdown(monkeypatch):
    from types import SimpleNamespace
    from fitcv.cv_generator import build_markdown_render_proof_identity
    from fitcv_cp.worker_job import _build_cv_generation_debug_payload

    markdown = "# CV\n" + "Grounded content. " * 400
    pdf = b"%PDF-1.7\nfixture\n"
    monkeypatch.setattr("fitcv_cp.worker_job.get_cv_pdf_download", lambda _: {"content": pdf})
    proof = {
        **build_markdown_render_proof_identity(markdown, {}),
        "render_status": "pass", "page_count": 1, "page_fit_status": "pass",
        "artifact_checksum": hashlib.sha256(pdf).hexdigest(), "content_sha256": hashlib.sha256(markdown.encode()).hexdigest(), "native_page_geometry": "A4",
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
    }
    payload = json.loads(_build_cv_generation_debug_payload(
        run_id="run-long-markdown", run_record=SimpleNamespace(), summary={"ranked": 1,
        "cv_generation_debug_records": [{"status": "accepted", "cv_version_id": "long-cv",
        "job_url": "https://example.com/job", "markdown_native": True, "markdown_final": markdown,
        "page_fit_status": "pass", "render_acceptance": proof}]},
        finished_at=datetime.datetime(2026, 12, 22, tzinfo=datetime.timezone.utc),
    ))
    assert payload["debug_records"][0]["markdown_final"] != markdown
    assert payload["debug_records"][0]["render_proof_status"] == "verified", payload["debug_records"][0]["render_proof_rejection_reason"]
    assert len(payload["accepted_artifact_events"]) == 1
    assert payload["accepted_artifact_events"][0]["artifact_pdf_sha256"] == hashlib.sha256(pdf).hexdigest()
