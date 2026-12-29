"""
@meta
type: test
scope: integration
domain: cv_generation
covers:
  - canonical CV-analysis pipeline routing and late-stage generation adapters
excludes:
  - live provider network calls
  - persistent storage integration
tags:
  - fast
  - ci-safe
"""

import hashlib
import json
import pytest
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from fitcv import agentic_cv_generation as generation_module
from fitcv.candidate import canonical_candidate_checksum, converge_candidate_profile_for_runtime
from fitcv.pipeline import (
    PipelineCancelled,
    _build_direct_cv_generation_inputs,
    _build_ranking_cv_handoff_for_analysis,
    _is_persistable_cv_generation_result,
    run_pipeline,
)
from fitcv.cv_generator import (
    build_empty_structured_cv,
    serialize_mycvs_v1,
    validate_mycvs_v1_markdown,
)
from fitcv.agentic_cv_generation import (
    _LIVE_TRACE_DEBUG_ENV_KEYS,
    _backfill_required_sections_from_profile,
    _shallow_section_repair_targets,
    build_cv_generation_input_fingerprint,
    build_cv_content_plan,
    build_render_item_provenance_v1,
    build_generation_preflight,
    generate_from_analysis,
    merge_repaired_section,
    trim_structured_cv_for_page_fit,
    transition_cv_generation_persistence_failed,
)
from fitcv_cp import sqlite_store


def _valid_pdf_render_proof(
    markdown: str,
    structured_cv: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    pdf_content = b"%PDF-1.7\nfitcv-review-regression\n"
    identity = generation_module.build_render_proof_identity(structured_cv, config) if structured_cv is not None and config is not None else {}
    return pdf_content, {
        **identity,
        "render_status": "pass",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": hashlib.sha256(pdf_content).hexdigest(),
        "content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "template_sha256": "a" * 64,
        "render_config_fingerprint": "b" * 64,
        "renderer_contract_version": "fitcv_native_render_v1",
        "native_page_geometry": "A4",
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
    }


def _write_review_pdf(generation_result: dict[str, Any]):
    pdf_content, render_acceptance = _valid_pdf_render_proof(str(generation_result["markdown_final"]))
    generation_result["render_acceptance"] = render_acceptance

    def _generate(*, artifact_dir: str, config: dict[str, Any], **_: Any) -> dict[str, Any]:
        identity = generation_module.build_render_proof_identity(
            generation_result.get("structured_cv_final") or {}, config
        )
        render_acceptance.update(identity)
        artifact_path = Path(artifact_dir, "attempt-001.pdf")
        artifact_path.write_bytes(pdf_content)
        generation_result["render_acceptance"]["artifact_pdf_path"] = str(artifact_path)
        return generation_result

    return _generate


def test_cv_artifact_capture_keeps_invalid_markdown_history_and_lineage(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    sqlite_store.initialize_control_plane_database(
        database_path, tmp_path / "missing-profile.yaml"
    )
    artifact_dir = tmp_path / "cv" / "run-job-1"
    capture = generation_module._build_cv_artifact_capture(
        artifact_dir,
        {
            "run_id": "run-1",
            "run_job_id": "run-job-1",
            "job_url": "https://example.test/job-1",
            "database_path": database_path,
        },
    )
    assert capture is not None

    initial = capture(
        {
            "attempt_id": "attempt-1",
            "attempt_kind": "initial",
            "markdown": "# First\n",
            "validation": {
                "valid": False,
                "attempt_type": "initial_generation",
                "retry_reason": "not_applicable",
                "validation_outcome": "rejected",
                "failed_rule_ids": ["missing_experience"],
            },
            "artifact_status": "invalid",
        }
    )
    repair = capture(
        {
            "attempt_id": "attempt-2",
            "attempt_kind": "repair",
            "markdown": "# Second\n",
            "validation": {
                "valid": True,
                "attempt_type": "repair_retry",
                "retry_reason": "missing_or_shallow_sections",
                "validation_outcome": "accepted",
                "failed_rule_ids": [],
            },
            "parent_artifact_id": initial["artifact_id"],
        }
    )

    records = sqlite_store.list_cv_generation_artifacts(
        run_id="run-1", run_job_id="run-job-1", database_path=database_path
    )
    assert [record["attempt_kind"] for record in records] == ["initial", "repair"]
    assert records[0]["artifact_status"] == "invalid"
    assert records[1]["parent_artifact_id"] == records[0]["artifact_id"]
    assert Path(records[0]["artifact_path"]).read_text(encoding="utf-8") == "# First\n"
    assert Path(records[1]["artifact_path"]).read_text(encoding="utf-8") == "# Second\n"
    assert records[0]["content_checksum"] != records[1]["content_checksum"]
    assert records[0]["attempt_number"] == 1
    assert records[1]["attempt_number"] == 2
    assert records[0]["validation"] == {
        "attempt_type": "initial_generation",
        "failed_rule_ids": ["missing_experience"],
        "retry_reason": "not_applicable",
        "valid": False,
        "validation_outcome": "rejected",
    }
    assert records[1]["validation"]["attempt_type"] == "repair_retry"
    assert records[1]["validation"]["retry_reason"] == "missing_or_shallow_sections"
    assert records[1]["validation"]["validation_outcome"] == "accepted"
    assert records[1]["validation"]["failed_rule_ids"] == []


def test_render_item_provenance_protects_ambiguous_support_but_allows_unmatched_optional_trim() -> None:
    content_plan = {
        "approved_claims": [
            {
                "claim_id": "ev-sql-1",
                "evidence_id": "ev-sql-1",
                "claim": "Built SQL pipelines",
                "supports_requirements": ["required_skill:sql"],
                "target_section": "projects",
            },
            {
                "claim_id": "ev-sql-2",
                "evidence_id": "ev-sql-2",
                "claim": "Built SQL pipelines",
                "supports_requirements": ["required_skill:sql"],
                "target_section": "projects",
            },
        ]
    }
    structured_cv = {
        "sections": {
            "projects": [
                {"name": "SQL Platform", "context": "", "bullets": ["Built SQL pipelines."]},
                {"name": "Optional", "context": "", "bullets": ["Other work."]},
            ]
        }
    }

    provenance = build_render_item_provenance_v1(
        content_plan=content_plan,
        evidence_payload=[
            {"evidence_id": "ev-sql-1", "text": "Built SQL pipelines"},
            {"evidence_id": "ev-sql-2", "text": "Built SQL pipelines"},
        ],
        requirement_coverage=[],
        structured_cv=structured_cv,
    )

    sql_item = next(item for item in provenance["items"] if item["canonical_item_key"].startswith("projects:sql platform"))
    optional_item = next(item for item in provenance["items"] if item["canonical_item_key"].startswith("projects:optional"))
    assert sql_item["protected"] is True
    assert sql_item["supported_requirement_ids"] == ["required_skill:sql"]
    assert optional_item["protected"] is False

    trimmed = trim_structured_cv_for_page_fit(structured_cv, provenance)
    assert [item["name"] for item in trimmed["sections"]["projects"]] == ["SQL Platform"]


def test_render_item_provenance_keeps_unmatched_sole_required_item_protected() -> None:
    content_plan = {
        "approved_claims": [
            {
                "claim_id": "ev-sql",
                "evidence_id": "ev-sql",
                "claim": "Built SQL pipelines",
                "supports_requirements": ["required_skill:sql"],
                "target_section": "projects",
            }
        ]
    }
    structured_cv = {
        "sections": {
            "projects": [
                {"name": "Platform Delivery", "context": "", "bullets": ["Improved operations."]},
            ]
        }
    }

    provenance = build_render_item_provenance_v1(
        content_plan=content_plan,
        evidence_payload=[{"evidence_id": "ev-sql", "text": "Built SQL pipelines"}],
        requirement_coverage=[],
        structured_cv=structured_cv,
    )

    item = provenance["items"][0]
    assert item["protected"] is True
    assert item["supported_requirement_ids"] == ["required_skill:sql"]
    trimmed = trim_structured_cv_for_page_fit(structured_cv, provenance)
    assert len(trimmed["sections"]["projects"]) == 1


def test_render_item_provenance_fails_closed_for_unmatched_required_support_in_multi_item_section() -> None:
    content_plan = {
        "approved_claims": [
            {
                "claim_id": "ev-sql",
                "evidence_id": "ev-sql",
                "claim": "Built SQL pipelines",
                "supports_requirements": ["required_skill:sql"],
                "target_section": "projects",
            }
        ]
    }
    structured_cv = {
        "sections": {
            "projects": [
                {"name": "Optional Project", "context": "", "bullets": ["Improved operations."]},
                {"name": "Required Project", "context": "", "bullets": ["Delivered platform work."]},
            ]
        }
    }

    provenance = build_render_item_provenance_v1(
        content_plan=content_plan,
        evidence_payload=[{"evidence_id": "ev-sql", "text": "Built SQL pipelines"}],
        requirement_coverage=[],
        structured_cv=structured_cv,
    )

    assert all(item["protected"] is True for item in provenance["items"])
    trimmed = trim_structured_cv_for_page_fit(structured_cv, provenance)
    assert len(trimmed["sections"]["projects"]) == 2


def test_render_item_provenance_does_not_cross_match_required_claims_on_generic_tokens() -> None:
    content_plan = {
        "approved_claims": [
            {
                "claim_id": "ev-sql",
                "evidence_id": "ev-sql",
                "claim": "Built SQL pipelines",
                "supports_requirements": ["required_skill:sql"],
                "target_section": "projects",
            },
            {
                "claim_id": "ev-python",
                "evidence_id": "ev-python",
                "claim": "Built Python pipelines",
                "supports_requirements": ["required_skill:python"],
                "target_section": "projects",
            },
        ]
    }
    structured_cv = {
        "sections": {
            "projects": [
                {"name": "SQL Project", "context": "", "bullets": ["Built SQL pipelines."]},
                {"name": "Python Project", "context": "", "bullets": ["Built Python pipelines for skill development."]},
            ]
        }
    }

    provenance = build_render_item_provenance_v1(
        content_plan=content_plan,
        evidence_payload=[
            {"evidence_id": "ev-sql", "text": "Built SQL pipelines"},
            {"evidence_id": "ev-python", "text": "Built Python pipelines"},
        ],
        requirement_coverage=[],
        structured_cv=structured_cv,
    )

    by_name = {
        item["canonical_item_key"].split(":", 1)[1].split(" ", 1)[0]: item
        for item in provenance["items"]
    }
    assert by_name["sql"]["supported_requirement_ids"] == ["required_skill:sql"]
    assert by_name["python"]["supported_requirement_ids"] == ["required_skill:python"]


def test_finalization_propagates_ranking_handoff_into_structured_cv() -> None:
    from fitcv.ranking_contract import build_ranking_cv_handoff

    analysis_record = _minimal_analysis_record()
    analysis_record["job_snapshot"] = {
        **analysis_record["job_snapshot"],
        "raw_job_fingerprint": "job-fingerprint",
        "baseline_rank": 1,
        "baseline_fit": 0.85,
        "score_status": "valid",
        "job_qualifiers": {"title": "Data Engineer"},
        "ranking_order_version": "order-v1",
        "ranking_policy_version": "ranking-v1",
        "ranking_contract_version": "ranking_score_v1",
        "source_provenance": {"stage": "test"},
    }
    analysis_record["ranking_cv_handoff"] = build_ranking_cv_handoff(
        analysis_record["job_snapshot"],
        candidate_profile_revision="profile-v1",
    )
    result = generation_module._finalize_generation_result(
        {
            "status": "accepted",
            "structured_cv_initial": _minimal_structured_cv(),
            "structured_cv_final": _minimal_structured_cv(),
            "markdown_final": "# stale",
            "validation": {"valid": True},
        },
        analysis_record=analysis_record,
        config=_minimal_config(),
        fingerprint_result={"fingerprint": "generation-fingerprint", "payload": {}},
        reuse_status="fresh_compute",
        reuse_reason_code="fresh_compute_required",
        trace_id="trace-1",
        profile=_minimal_profile(),
    )

    assert result["structured_cv_final"]["ranking_cv_handoff"] == analysis_record["ranking_cv_handoff"]


def test_cv_generation_fingerprint_tracks_resolved_cleaned_description_language() -> None:
    analysis_record = _minimal_analysis_record()
    analysis_record["analysis_input_fingerprint"] = "analysis::stable"
    analysis_record["job_snapshot"] = {
        "description": "The role has responsibilities and experience requirements.",
        "description_cleaned": "Sie bringen Erfahrung mit Datenanalyse und Berichterstattung mit.",
    }
    config = _minimal_config()

    prepared = generation_module.prepare_cv_generation_fingerprint_contract(config)
    german = build_cv_generation_input_fingerprint(analysis_record, config)
    assert german == build_cv_generation_input_fingerprint(analysis_record, config, prepared_contract=prepared)
    analysis_record["job_snapshot"]["description_cleaned"] = (
        "The role has experience requirements and reporting responsibilities."
    )
    english = build_cv_generation_input_fingerprint(analysis_record, config)
    assert english == build_cv_generation_input_fingerprint(analysis_record, config, prepared_contract=prepared)

    assert german["payload"]["resolved_language"] == "de"
    assert english["payload"]["resolved_language"] == "en"
    assert german["fingerprint"] != english["fingerprint"]

def test_cv_generation_fingerprint_tracks_composition_and_normalization_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    analysis_record = _minimal_analysis_record()
    config = _minimal_config()
    baseline = build_cv_generation_input_fingerprint(analysis_record, config)

    monkeypatch.setattr(generation_module, "_MYCVS_COMPOSITION_CONTRACT_VERSION", "mycvs_v1_composition_next", raising=False)
    composition_revision = build_cv_generation_input_fingerprint(analysis_record, config)
    monkeypatch.setattr(generation_module, "_MYCVS_NORMALIZATION_CONTRACT_VERSION", "mycvs_v1_normalization_next", raising=False)
    normalization_revision = build_cv_generation_input_fingerprint(analysis_record, config)

    assert composition_revision["fingerprint"] != baseline["fingerprint"]
    assert normalization_revision["fingerprint"] != composition_revision["fingerprint"]


def test_cv_generation_fingerprint_tracks_writer_response_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    analysis_record = _minimal_analysis_record()
    config = _minimal_config()
    baseline = build_cv_generation_input_fingerprint(analysis_record, config)

    original_schema = generation_module._canonical_live_structured_cv_response_schema
    monkeypatch.setattr(
        generation_module,
        "_canonical_live_structured_cv_response_schema",
        lambda config, *, writer_only=False: {**original_schema(config, writer_only=writer_only), "revision": "next"},
    )
    revised = build_cv_generation_input_fingerprint(analysis_record, config)

    assert revised["fingerprint"] != baseline["fingerprint"]
    assert revised["payload"]["writer_schema_fingerprint"] != baseline["payload"]["writer_schema_fingerprint"]


def test_cv_generation_fingerprint_tracks_writer_prompt_template(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    analysis_record = _minimal_analysis_record()
    config = _minimal_config()
    prompt_template = tmp_path / "writer.md"
    prompt_template.write_text("writer brief v1", encoding="utf-8")
    monkeypatch.setattr(
        generation_module,
        "get_prompt_definition",
        lambda prompt_id: type("PromptDefinition", (), {"template_path": prompt_template})(),
        raising=False,
    )

    baseline = build_cv_generation_input_fingerprint(analysis_record, config)
    prompt_template.write_text("writer brief v2", encoding="utf-8")
    revised = build_cv_generation_input_fingerprint(analysis_record, config)

    assert revised["fingerprint"] != baseline["fingerprint"]
    assert revised["payload"]["writer_prompt_fingerprint"] != baseline["payload"]["writer_prompt_fingerprint"]


@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
def test_generation_passes_ranking_handoff_before_first_render(
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
) -> None:
    from fitcv.ranking_contract import build_ranking_cv_handoff

    analysis_record = _minimal_analysis_record()
    analysis_record["job_snapshot"] = {
        **analysis_record["job_snapshot"],
        "raw_job_fingerprint": "job-fingerprint",
        "baseline_rank": 1,
        "baseline_fit": 0.85,
        "score_status": "valid",
        "job_qualifiers": {"title": "Data Engineer"},
        "source_provenance": {"stage": "ranking"},
        "ranking_order_version": "order-v1",
        "ranking_policy_version": "policy-v1",
    }
    handoff = build_ranking_cv_handoff(
        analysis_record["job_snapshot"],
        candidate_profile_revision="profile-v1",
    )
    analysis_record["ranking_cv_handoff"] = handoff
    mock_generate_cv.return_value = {
        "structured_cv": _minimal_structured_cv(),
        "markdown": "# Test Candidate\n## Experience\nBuilt grounded reporting workflows.",
    }
    mock_run_all_validations.return_value = {
        "valid": True,
        "missing_sections": [],
        "grounding_violations": [],
        "deterministic_grounding_violations": [],
        "semantic_grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "support_source_summary": {},
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": [],
    }

    generate_from_analysis(analysis_record, _minimal_profile(), _minimal_config())

    assert mock_generate_cv.call_args.kwargs["ranking_cv_handoff"] == handoff


def test_render_item_provenance_preserves_one_character_requirement_tokens() -> None:
    content_plan = {
        "approved_claims": [
            {
                "claim_id": "ev-r",
                "evidence_id": "ev-r",
                "claim": "Built R pipelines",
                "supports_requirements": ["required_skill:r"],
                "target_section": "projects",
            },
            {
                "claim_id": "ev-python",
                "evidence_id": "ev-python",
                "claim": "Built Python pipelines",
                "supports_requirements": ["required_skill:python"],
                "target_section": "projects",
            },
        ]
    }
    structured_cv = {
        "sections": {
            "projects": [
                {"name": "R Project", "context": "", "bullets": ["Built R pipelines."]},
                {"name": "Python Project", "context": "", "bullets": ["Built Python pipelines."]},
            ]
        }
    }

    provenance = build_render_item_provenance_v1(
        content_plan=content_plan,
        evidence_payload=[
            {"evidence_id": "ev-r", "text": "Built R pipelines"},
            {"evidence_id": "ev-python", "text": "Built Python pipelines"},
        ],
        requirement_coverage=[],
        structured_cv=structured_cv,
    )

    by_name = {item["canonical_item_key"].split(":", 1)[1].split(" ", 1)[0]: item for item in provenance["items"]}
    assert by_name["r"]["supported_requirement_ids"] == ["required_skill:r"]
    assert by_name["python"]["supported_requirement_ids"] == ["required_skill:python"]


def test_render_item_provenance_uses_canonical_source_identity_for_confusable_projects() -> None:
    content_plan = {
        "approved_claims": [
            {
                "claim_id": "ev-production-python",
                "evidence_id": "ev-production-python",
                "claim": "Built Python pipelines in production.",
                "supports_requirements": ["required_skill:python"],
                "target_section": "projects",
                "source_section": "projects",
                "source_ref": "projects/project-production",
                "canonical_source_id": "project:production",
                "canonical_source_label": "Production Scoring Platform",
            },
            {
                "claim_id": "ev-classroom-python",
                "evidence_id": "ev-classroom-python",
                "claim": "Built Python pipelines in coursework.",
                "supports_requirements": ["required_skill:python"],
                "target_section": "projects",
                "source_section": "projects",
                "source_ref": "projects/project-classroom",
                "canonical_source_id": "project:classroom",
                "canonical_source_label": "Python Coursework",
            },
        ]
    }
    structured_cv = {
        "sections": {
            "projects": [
                {"name": "Production Scoring Platform", "bullets": ["Deployed Python scoring for live transactions."]},
                {"name": "Python Coursework", "bullets": ["Built Python pipelines in a classroom exercise."]},
            ]
        }
    }

    provenance = build_render_item_provenance_v1(
        content_plan=content_plan,
        evidence_payload=[],
        requirement_coverage=[],
        structured_cv=structured_cv,
    )

    by_name = {item["canonical_item_key"].split(":", 1)[1].split(" ", 1)[0]: item for item in provenance["items"]}
    assert by_name["production"]["evidence_ids"] == ["ev-production-python"]
    assert by_name["production"]["supported_requirement_ids"] == ["required_skill:python"]
    assert by_name["production"]["attribution_status"] == "resolved"
    classroom = next(item for item in provenance["items"] if "python coursework" in item["canonical_item_key"])
    assert classroom["evidence_ids"] == ["ev-classroom-python"]
    assert classroom["supported_requirement_ids"] == ["required_skill:python"]


def test_render_item_provenance_fails_closed_when_canonical_source_is_ambiguous() -> None:
    content_plan = {
        "approved_claims": [
            {
                "claim_id": "ev-python-a",
                "evidence_id": "ev-python-a",
                "claim": "Built Python pipelines.",
                "supports_requirements": ["required_skill:python"],
                "target_section": "projects",
                "canonical_source_id": "project:a",
                "canonical_source_label": "Python Platform",
            },
            {
                "claim_id": "ev-python-b",
                "evidence_id": "ev-python-b",
                "claim": "Built Python pipelines.",
                "supports_requirements": ["required_skill:python"],
                "target_section": "projects",
                "canonical_source_id": "project:b",
                "canonical_source_label": "Python Platform",
            },
        ]
    }
    provenance = build_render_item_provenance_v1(
        content_plan=content_plan,
        evidence_payload=[],
        requirement_coverage=[],
        structured_cv={"sections": {"projects": [{"name": "Python Platform", "bullets": ["Built Python pipelines."]}]}},
    )

    item = provenance["items"][0]
    assert item["attribution_status"] == "ambiguous"
    assert item["evidence_ids"] == []
    assert item["supported_requirement_ids"] == []
    assert item["protected"] is True


def test_final_artifact_proof_rejects_changed_markdown_when_structured_identity_matches() -> None:
    config = _minimal_config()
    config["cv"]["final_artifact_acceptance"] = {"enabled": True}
    structured_cv = _minimal_structured_cv()
    original_markdown = "# Original CV"
    changed_markdown = "# Changed CV"
    render_acceptance = {
        **generation_module.build_render_proof_identity(structured_cv, config),
        "render_status": "pass",
        "renderer_status": "rendered",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": "a" * 64,
        "content_sha256": hashlib.sha256(original_markdown.encode("utf-8")).hexdigest(),
    }
    replacement_proof = {
        **render_acceptance,
        "content_sha256": hashlib.sha256(changed_markdown.encode("utf-8")).hexdigest(),
    }
    analysis_record = _minimal_analysis_record()
    result = {
        "status": "accepted",
        "structured_cv_final": structured_cv,
        "markdown_final": changed_markdown,
        "validation": {"valid": True},
        "render_acceptance": render_acceptance,
    }

    with patch("fitcv.agentic_cv_generation.render_cv_native_acceptance", return_value=replacement_proof) as mock_render:
        finalized = generation_module._apply_final_artifact_contract(
            result,
            analysis_record=analysis_record,
            profile=_minimal_profile(),
            config=config,
        )

    mock_render.assert_called_once()
    assert finalized["render_acceptance"]["content_sha256"] == replacement_proof["content_sha256"]


def test_content_plan_keeps_requirement_support_evidence_scoped() -> None:
    analysis = {
        "analysis_input_fingerprint": "analysis-1",
        "evidence_payload": [
            {
                "evidence_id": "ev-sql",
                "text": "Built SQL pipelines",
                "source_section": "experiences",
                "source_ref": "experiences/exp-1",
                "parent_id": "experience:exp-1",
                "parent_title": "Data Engineer at ACME",
            },
            {"evidence_id": "ev-python", "text": "Built Python service", "source_section": "projects"},
        ],
        "requirement_coverage": [
            {
                "requirement_instance_id": "required_skill:sql",
                "requirement": "SQL",
                "selected_support": "verified",
                "supporting_evidence_ids": ["ev-sql"],
            },
            {
                "requirement_instance_id": "required_skill:python",
                "requirement": "Python",
                "selected_support": "unsupported",
                "supporting_evidence_ids": [],
            },
        ],
    }

    plan = build_cv_content_plan(analysis, {"required_skills": ["SQL", "Python"]}, {})

    assert plan["schema_version"] == "cv_content_plan_v1"
    assert plan["approved_evidence_ids"] == ["ev-sql"]
    assert plan["approved_claims"][0]["supports_requirements"] == ["required_skill:sql"]
    assert plan["approved_claims"][0]["source_section"] == "experiences"
    assert plan["approved_claims"][0]["source_ref"] == "experiences/exp-1"
    assert plan["approved_claims"][0]["canonical_source_id"] == "experience:exp-1"
    assert plan["approved_claims"][0]["canonical_source_label"] == "Data Engineer at ACME"
    assert {item["evidence_id"] for item in plan["omitted_evidence"]} == {"ev-python"}


def test_generation_preflight_reports_grounding_budget_and_impossible_requirements() -> None:
    analysis = {
        "evidence_payload": [
            {"evidence_id": "ev-sql", "text": "Built SQL pipelines", "source_section": "experiences"},
        ],
        "requirement_coverage": [
            {
                "requirement_instance_id": "required_skill:sql",
                "requirement": "SQL",
                "selected_support": "verified",
                "supporting_evidence_ids": ["ev-sql"],
            },
            {
                "requirement_instance_id": "required_skill:python",
                "requirement": "Python",
                "selected_support": "verified",
                "supporting_evidence_ids": [],
            },
        ],
    }

    plan = build_cv_content_plan(analysis, {}, {})
    preflight = build_generation_preflight(analysis, plan)

    assert preflight["status"] == "review"
    assert preflight["provider_call_count_effect"] == 0
    assert preflight["checks"] == {
        "evidence_available": True,
        "section_budget": True,
        "grounded_high_value_claims": True,
        "impossible_requirements": False,
    }
    assert preflight["blocking_reasons"] == ["impossible_requirement_support:required_skill:python"]


def test_content_plan_orders_claims_and_applies_one_page_section_budget() -> None:
    evidence = [
        {
            "evidence_id": f"ev-{index}",
            "text": f"Verified experience {index}",
            "source_section": "experiences",
            "score": index,
            "skills": ["SQL"],
        }
        for index in range(12)
    ]
    analysis = {
        "analysis_input_fingerprint": "analysis-budget",
        "evidence_payload": evidence,
        "requirement_coverage": [
            {
                "requirement_instance_id": f"required_skill:sql-{index}",
                "selected_support": "verified",
                "supporting_evidence_ids": [f"ev-{index}"],
            }
            for index in range(12)
        ],
    }

    plan = build_cv_content_plan(analysis, {}, {})

    assert plan["approved_evidence_ids"] == [
        "ev-11",
        "ev-10",
        "ev-9",
        "ev-8",
        "ev-7",
        "ev-6",
        "ev-5",
        "ev-4",
        "ev-3",
        "ev-2",
    ]
    assert plan["space_budget"]["page_count"] == 1
    assert plan["space_budget"]["page_fit_status"] == "unverified"
    assert plan["space_budget"]["section_claim_limits"]["experience"] == 10
    assert {item["evidence_id"] for item in plan["omitted_evidence"]} == {"ev-0", "ev-1"}
    assert plan["omitted_evidence"][0]["reason"] == "space_budget_exceeded"


def test_content_plan_prioritizes_unique_requirement_coverage_over_redundant_scores() -> None:
    evidence = [
        {
            "evidence_id": f"ev-python-{index}",
            "text": f"Production Python claim {index}",
            "source_section": "experiences",
            "score": 10 - index,
            "skills": ["Python"],
        }
        for index in range(6)
    ]
    evidence.append(
        {
            "evidence_id": "ev-sql",
            "text": "Production SQL claim",
            "source_section": "experiences",
            "score": 0.1,
            "skills": ["SQL"],
        }
    )
    analysis = {
        "analysis_input_fingerprint": "analysis-coverage-first",
        "evidence_payload": evidence,
        "requirement_coverage": [
            {
                "requirement_instance_id": f"required_skill:python-{index}",
                "selected_support": "verified",
                "supporting_evidence_ids": [f"ev-python-{index}"],
            }
            for index in range(6)
        ]
        + [
            {
                "requirement_instance_id": "required_skill:sql",
                "selected_support": "verified",
                "supporting_evidence_ids": ["ev-sql"],
            }
        ],
    }

    plan = build_cv_content_plan(analysis, {}, {})

    assert "ev-sql" in plan["approved_evidence_ids"]
    assert "required_skill:sql" in plan["supported_requirements"]


def test_content_plan_treats_malformed_evidence_scores_as_zero() -> None:
    evidence = [
        {"evidence_id": "ev-valid", "text": "Valid", "source_section": "experiences", "score": 0.8},
        {"evidence_id": "ev-text", "text": "Text", "source_section": "experiences", "score": "unknown"},
        {"evidence_id": "ev-none", "text": "None", "source_section": "experiences", "score": None},
        {"evidence_id": "ev-nan", "text": "NaN", "source_section": "experiences", "score": float("nan")},
    ]
    analysis = {
        "analysis_input_fingerprint": "analysis-score-coercion",
        "evidence_payload": evidence,
        "requirement_coverage": [
            {
                "requirement_instance_id": f"required_skill:sql-{item['evidence_id']}",
                "selected_support": "verified",
                "supporting_evidence_ids": [item["evidence_id"]],
            }
            for item in evidence
        ],
    }

    plan = build_cv_content_plan(analysis, {}, {})

    assert plan["approved_evidence_ids"] == ["ev-valid", "ev-nan", "ev-none", "ev-text"]


def test_content_plan_selects_tailorable_records_by_verified_parent_identity() -> None:
    profile = {
        "experiences": [
            {"id": "exp-keep", "role": "Keep", "company": "Acme"},
            {"id": "exp-drop", "role": "Drop", "company": "Other"},
        ],
        "projects": [
            {"id": "project-keep", "name": "Keep Project"},
            {"id": "project-drop", "name": "Drop Project"},
        ],
    }
    analysis = {
        **_minimal_analysis_record(),
        "evidence_payload": [
            {
                "evidence_id": "claim-exp",
                "parent_id": "exp-keep",
                "source_section": "experiences",
                "evidence_type": "experience_entry",
                "text": "Kept work",
            },
            {
                "evidence_id": "claim-project",
                "parent_id": "project-keep",
                "source_section": "projects",
                "evidence_type": "project_entry",
                "text": "Kept project",
            },
        ],
        "requirement_coverage": [
            {
                "requirement_instance_id": "required_skill:sql",
                "selected_support": "verified",
                "supporting_evidence_ids": ["claim-exp"],
            },
            {
                "requirement_instance_id": "required_project:platform",
                "selected_support": "verified",
                "supporting_evidence_ids": ["claim-project"],
            }
        ],
    }
    plan = build_cv_content_plan(analysis, analysis["job_snapshot"], {}, profile)
    assert [row["id"] for row in plan["records_selected_for_render"]["experience"]] == ["exp-keep"]
    assert [row["id"] for row in plan["records_selected_for_render"]["projects"]] == ["project-keep"]
    assert plan["selection_authority"]["experience"] == "explicit_nonempty_selection"


def test_unvalidated_exception_provider_output_is_not_persisted() -> None:
    captured: list[dict[str, Any]] = []
    error = RuntimeError("render failed")
    error.provider_output = {"sections": {"summary": {"text": "Provider result"}}}

    def generator(_repair_targets: list[str] | None) -> Any:
        raise error

    with pytest.raises(RuntimeError, match="render failed"):
        generation_module._execute_generation_attempt(
            generator,
            profile={},
            config={},
            analysis_grounding={},
            artifact_capture=lambda payload: captured.append(payload) or payload,
            attempt_id="attempt-1",
            attempt_number=1,
            attempt_kind="initial",
        )

    assert captured == []

def test_failed_rule_ids_are_derived_from_validation_diagnostics() -> None:
    assert generation_module._extract_failed_rule_ids({
        "grounding_violations": [{"rule_id": "unsupported_claim"}],
        "markdown_quality_blocking_issues": ["missing_evidence"],
        "failed_rule_ids": ["stale_projection"],
    }) == ["missing_evidence", "unsupported_claim"]

def test_provider_output_artifact_capture_persists_attempt_record(tmp_path: Path) -> None:
    database_path = tmp_path / "control.sqlite3"
    sqlite_store.initialize_control_plane_database(
        database_path, tmp_path / "missing-profile.yaml"
    )
    capture = generation_module._build_cv_artifact_capture(
        tmp_path / "artifacts",
        {
            "run_id": "run-1",
            "run_job_id": "job-1",
            "database_path": database_path,
            "content_plan_fingerprint": "plan-1",
            "semantic_fingerprint": "semantic-1",
        },
    )
    assert capture is not None
    output = {"sections": {"summary": {"text": "Grounded"}}}
    capture({
        "artifact_type": "provider_output",
        "attempt_id": "attempt-1",
        "attempt_number": 1,
        "attempt_kind": "initial",
        "provider_output": output,
    })

    from fitcv_cp.sqlite_store import get_cv_generation_provider_output

    saved = get_cv_generation_provider_output("attempt-1", database_path=database_path)
    assert saved is not None
    assert saved["provider_output"] == output
    assert saved["semantic_fingerprint"] == "semantic-1"


def test_provider_output_replay_identity_tracks_evidence_profile_handoff_and_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    base_plan = {
        "schema_version": "cv_content_plan_v1",
        "content_fingerprint": "plan-fingerprint",
        "approved_claims": [{"claim_id": "claim-1", "claim": "Claim A", "supports_requirements": ["r1"]}],
        "records_selected_for_render": {"experience": [], "projects": []},
    }
    base_analysis = {
        **_minimal_analysis_record(),
        "historical_replay": True,
        "preserve_content_plan": True,
        "analysis_input_fingerprint": "analysis-1",
        "raw_job_fingerprint": "job-1",
        "job_snapshot": {
            "description": "The role has responsibilities and experience requirements.",
            "description_cleaned": "Sie bringen Erfahrung mit Datenanalyse und Berichterstattung mit.",
        },
        "content_plan": base_plan,
    }

    def lookup_fingerprint(analysis: dict[str, Any], profile: dict[str, Any]) -> str:
        captured: list[str] = []
        with patch(
            "fitcv_cp.sqlite_store.find_cv_generation_provider_output",
            side_effect=lambda fingerprint: captured.append(fingerprint) or None,
        ), patch.object(
            generation_module, "_finalize_generation_result", side_effect=lambda result, **_kwargs: result
        ):
            result = generate_from_analysis(
                analysis,
                profile,
                _minimal_config(),
                artifact_context={"run_id": "run-1", "run_job_id": "job-1", "replay_only": True},
            )
        assert result["provider_output_replay"] == {
            "status": "replay_unavailable",
            "provider_calls": 0,
            "code": "provider_output_missing",
        }
        return captured[0]

    baseline = lookup_fingerprint(base_analysis, _minimal_profile())
    changed_evidence = deepcopy(base_analysis)
    changed_evidence["evidence_payload"].append({"evidence_id": "exp-2", "text": "Different evidence"})
    changed_handoff = deepcopy(base_analysis)
    changed_handoff["ranking_cv_handoff"] = {"handoff_fingerprint": "handoff-2"}
    changed_claim = deepcopy(base_analysis)
    changed_claim["content_plan"]["approved_claims"][0]["claim"] = "Claim B"
    changed_language = deepcopy(base_analysis)
    changed_language["job_snapshot"]["description_cleaned"] = (
        "The role has experience requirements and reporting responsibilities."
    )
    changed_profile = _minimal_profile() | {"revision": "authorized-profile-2"}

    assert lookup_fingerprint(changed_evidence, _minimal_profile()) != baseline
    assert lookup_fingerprint(changed_handoff, _minimal_profile()) != baseline
    assert lookup_fingerprint(changed_claim, _minimal_profile()) != baseline
    assert lookup_fingerprint(changed_language, _minimal_profile()) != baseline
    assert lookup_fingerprint(base_analysis, changed_profile) != baseline

    monkeypatch.setattr(generation_module, "_MYCVS_COMPOSITION_CONTRACT_VERSION", "mycvs_v1_composition_next")
    assert lookup_fingerprint(base_analysis, _minimal_profile()) == baseline

def test_provider_output_replay_identity_tracks_writer_prompt_template(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    analysis = {
        **_minimal_analysis_record(),
        "historical_replay": True,
        "preserve_content_plan": True,
        "content_plan": {
            "schema_version": "cv_content_plan_v1",
            "approved_claims": [],
            "records_selected_for_render": {"experience": [], "projects": []},
        },
    }
    config = _minimal_config()
    prompt_template = tmp_path / "writer.md"
    prompt_template.write_text("writer brief v1", encoding="utf-8")
    monkeypatch.setattr(
        generation_module,
        "get_prompt_definition",
        lambda prompt_id: type("PromptDefinition", (), {"template_path": prompt_template})(),
        raising=False,
    )

    def replay_identity() -> str:
        captured: list[str] = []
        with patch(
            "fitcv_cp.sqlite_store.find_cv_generation_provider_output",
            side_effect=lambda fingerprint: captured.append(fingerprint) or None,
        ), patch.object(generation_module, "_finalize_generation_result", side_effect=lambda result, **_kwargs: result):
            generate_from_analysis(
                analysis, _minimal_profile(), config,
                artifact_context={"run_id": "run-1", "run_job_id": "job-1", "replay_only": True},
            )
        return captured[0]

    baseline = replay_identity()
    prompt_template.write_text("writer brief v2", encoding="utf-8")
    assert replay_identity() != baseline


def test_provider_output_replay_rejects_schema_and_plan_mismatches_without_generation() -> None:
    analysis = {
        **_minimal_analysis_record(),
        "historical_replay": True,
        "preserve_content_plan": True,
        "content_plan": {
            "schema_version": "cv_content_plan_v1",
            "approved_claims": [],
            "records_selected_for_render": {"experience": [], "projects": []},
        },
    }
    for saved in (
        {"output_schema": "obsolete-schema", "content_plan_fingerprint": "any"},
        {"output_schema": "fitcv_structured_cv_document_v1", "content_plan_fingerprint": "wrong-plan"},
    ):
        with patch("fitcv_cp.sqlite_store.find_cv_generation_provider_output", return_value=saved), patch.object(
            generation_module, "_generate_fresh_from_analysis", side_effect=AssertionError("provider generation invoked")
        ), patch.object(
            generation_module, "_finalize_generation_result", side_effect=lambda result, **_kwargs: result
        ):
            result = generate_from_analysis(
                analysis,
                _minimal_profile(),
                _minimal_config(),
                artifact_context={"run_id": "run-1", "run_job_id": "job-1", "replay_only": True},
            )
        assert result["provider_output_replay"]["status"] == "replay_unavailable"
        assert result["provider_output_replay"]["code"] == "provider_output_identity_mismatch"

def test_zero_selected_evidence_keeps_canonical_records_and_complete_audit_contract() -> None:
    profile = {
        "name": "Candidate",
        "revision": "profile-v1",
        "education": [{"degree": "MSc", "institution": "Example University"}],
        "experiences": [{"role": "Data Engineer", "company": "ACME", "start": "2020", "end": "2022"}],
        "projects": [{"name": "Data Platform", "overview": "Built a platform."}],
        "certifications": [{"name": "Cloud Certificate", "issuer": "Example"}],
        "skills": [{"name": "Python"}],
    }
    analysis = {
        **_minimal_analysis_record(),
        "job_snapshot": {**_minimal_job(), "job_id": "job-1"},
        "canonical_profile": profile,
        "profile_revision": "profile-v1",
        "score_status": "valid",
        "evidence_payload": [],
        "requirement_coverage": [],
        "ranking_cv_handoff": {"handoff_fingerprint": "handoff-1"},
    }

    plan = build_cv_content_plan(analysis, analysis["job_snapshot"], {"cv": {"renderer": {"strategy": "mycvs_v1"}}}, profile)
    document = build_empty_structured_cv(
        jd=analysis["job_snapshot"],
        profile=profile,
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    document["ranking_cv_handoff"] = analysis["ranking_cv_handoff"]
    document["composition_plan"] = plan
    document["sections"].update(
        {
            "summary": {"text": "Data engineer delivering grounded platform improvements."},
            "education": [{"degree": "MSc", "institution": "Example University"}],
            "experience": [{"role": "Data Engineer", "company": "ACME", "start": "2020", "end": "2022"}],
            "projects": [{"name": "Data Platform", "overview": "Built a platform."}],
            "certifications": [{"name": "Cloud Certificate", "issuer": "Example"}],
            "skills": {"groups": [{"label": "Programming", "items": ["Python"]}]},
        }
    )
    rendered = serialize_mycvs_v1(document)

    result = validate_mycvs_v1_markdown(rendered, content_plan=plan, expected_handoff="handoff-1")

    assert result["valid"] is True
    assert "Not provided" not in rendered
    assert "Data Engineer" in rendered
    assert "Cloud Certificate" in rendered
    assert set((plan["audit_metadata"] or {})) >= {
        "job_id",
        "profile_revision",
        "score_status",
        "gaps",
        "unknowns",
        "sources",
    }


def test_generation_writer_receives_only_content_plan_approved_evidence() -> None:
    analysis = {
        **_minimal_analysis_record(),
        "evidence_payload": [
            {"evidence_id": "ev-approved", "text": "Built SQL pipelines"},
            {"evidence_id": "ev-omitted", "text": "Unverified Python claim"},
        ],
        "requirement_coverage": [
            {
                "requirement_instance_id": "required_skill:sql",
                "requirement": "SQL",
                "selected_support": "verified",
                "supporting_evidence_ids": ["ev-approved"],
            },
            {
                "requirement_instance_id": "required_skill:python",
                "requirement": "Python",
                "selected_support": "unsupported",
                "supporting_evidence_ids": [],
            },
        ],
    }
    captured: dict[str, Any] = {}

    def fake_provider_builder(**kwargs: Any):
        captured.update(kwargs)
        return lambda _repair_targets: None

    with patch.object(
        generation_module,
        "_build_fallback_provider_generator",
        side_effect=fake_provider_builder,
    ), patch.object(
        generation_module,
        "_execute_generation_attempt",
        return_value=(
            {"sections": {"summary": {"text": "ok"}}},
            "# CV",
            {"valid": True},
            None,
        ),
    ), patch.object(
        generation_module,
        "_run_repair_cycle",
        side_effect=lambda **kwargs: (
            kwargs["structured_cv"],
            kwargs["markdown"],
            kwargs["validation"],
            {"performed": False, "missing_sections": []},
            kwargs["runtime_provenance"],
        ),
    ):
        result = generation_module._generate_fresh_from_analysis(
            analysis,
            _minimal_profile(),
            _minimal_config(),
        )

    assert [item["evidence_id"] for item in captured["evidence_payload"]] == ["ev-approved"]
    assert result["cv_generation_trace"]["input_summary"]["omitted_input_item_count"] == 1
    assert result["cv_generation_trace"]["input_summary"]["approved_input_item_count"] == 1


def test_generation_writer_keeps_profile_evidence_when_no_verified_requirement_exists() -> None:
    analysis = {
        **_minimal_analysis_record(),
        "evidence_payload": [
            {
                "evidence_id": "ev-experience",
                "evidence_type": "experience_entry",
                "source_section": "experiences",
                "text": "Built data pipelines at ACME",
                "parent_id": "exp-1",
            }
        ],
        "requirement_coverage": [
            {
                "requirement_instance_id": "required_skill:python",
                "requirement": "Python",
                "selected_support": "unsupported",
                "supporting_evidence_ids": [],
            }
        ],
    }
    captured: dict[str, Any] = {}

    def fake_provider_builder(**kwargs: Any):
        captured.update(kwargs)
        return lambda _repair_targets: None

    with patch.object(
        generation_module,
        "_build_fallback_provider_generator",
        side_effect=fake_provider_builder,
    ), patch.object(
        generation_module,
        "_execute_generation_attempt",
        return_value=(
            {"sections": {"summary": {"text": "ok"}}},
            "# CV",
            {"valid": True},
            None,
        ),
    ), patch.object(
        generation_module,
        "_run_repair_cycle",
        side_effect=lambda **kwargs: (
            kwargs["structured_cv"],
            kwargs["markdown"],
            kwargs["validation"],
            {"performed": False, "missing_sections": []},
            kwargs["runtime_provenance"],
        ),
    ):
        result = generation_module._generate_fresh_from_analysis(
            analysis,
            _minimal_profile(),
            _minimal_config(),
        )

    assert [item["evidence_id"] for item in captured["evidence_payload"]] == ["ev-experience"]
    assert result["cv_generation_trace"]["input_summary"]["approved_input_item_count"] == 1


def test_generation_provider_uses_full_profile_when_no_job_claims_are_approved() -> None:
    profile = {
        **_minimal_profile(),
        "education": [{"id": "edu-1", "degree": "MSc", "institution": "Selected University"}],
    }
    captured: dict[str, Any] = {}

    def fake_generate_cv(*args: Any, **kwargs: Any) -> None:
        captured["authorized_profile"] = kwargs["authorized_profile"]

    provider_generator = generation_module._build_fallback_provider_generator(
        job=_minimal_job(),
        evidence_payload=[{"evidence_id": "ev-exp", "evidence_type": "experience_entry", "parent_id": "exp-1"}],
        gap_summary={},
        profile=profile,
        config=_minimal_config(),
        fit="strong",
        evidence_selection_summary={},
        content_plan={"approved_claims": [], "approved_evidence_ids": []},
        ranking_cv_handoff=None,
    )

    with patch.object(generation_module, "generate_cv", side_effect=fake_generate_cv):
        provider_generator(None)

    assert captured["authorized_profile"]["experiences"] == profile["experiences"]
    assert captured["authorized_profile"]["education"] == profile["education"]


def test_generation_provider_receives_only_authorized_profile_records() -> None:
    profile = {
        **_minimal_profile(),
        "education": [
            {
                "id": "edu-selected",
                "degree": "MSc",
                "institution": "Selected University",
                "evidence": [{"id": "ev-education"}],
            },
            {
                "id": "edu-unselected",
                "degree": "BA",
                "institution": "Unselected University",
                "evidence": [{"id": "ev-unselected-education"}],
            },
        ],
    }
    captured: dict[str, Any] = {}

    def fake_generate_cv(*args: Any, **kwargs: Any) -> None:
        captured["profile"] = args[3]
        captured["authorized_profile"] = kwargs["authorized_profile"]

    provider_generator = generation_module._build_fallback_provider_generator(
        job=_minimal_job(),
        evidence_payload=[
            {
                "evidence_id": "ev-education",
                "parent_id": "edu-selected",
                "evidence_type": "education_entry",
            }
        ],
        gap_summary={},
        profile=profile,
        config=_minimal_config(),
        fit="strong",
        evidence_selection_summary={"selected_evidence_ids": ["ev-education"]},
        content_plan={},
        ranking_cv_handoff=None,
    )

    with patch.object(generation_module, "generate_cv", side_effect=fake_generate_cv):
        provider_generator(None)

    assert captured["profile"]["education"] == profile["education"]
    assert captured["authorized_profile"]["education"] == [profile["education"][0]]


def test_failed_provider_retry_preserves_prior_markdown_and_validation_status(monkeypatch) -> None:
    analysis = _minimal_analysis_record()
    structured_cv = _minimal_structured_cv()
    structured_cv["sections"]["experience"] = []
    invalid_validation = {
        "valid": False,
        "missing_sections": ["experience"],
        "missing_required_fields": [],
        "grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "markdown_quality_blocking_issues": [],
    }
    monkeypatch.setattr(
        generation_module,
        "_backfill_required_sections_from_profile",
        lambda **kwargs: (structured_cv, ["experience"]),
    )
    monkeypatch.setattr(
        generation_module,
        "_run_generation_validations",
        lambda *args, **kwargs: invalid_validation,
    )
    provider_error = RuntimeError("provider unavailable")
    provider_error.llm_runtime_evidence = {
        "contract_version": "llm_runtime_evidence_v1",
        "status": "failed",
        "provenance": {"model": "cx/test-model", "response_id": None},
        "failure": {
            "stage": "adapter",
            "code": "routing_invalid",
            "provider_diagnostics": {
                "status": 400,
                "error_body": '{"code":"invalid_input"}',
                "request_id": "trace-http",
                "model": "cx/test-model",
                "endpoint": "http://127.0.0.1:20128/v1/responses",
                "response_mode": "json_schema",
                "payload_fingerprint": "a" * 64,
            },
        },
    }
    captured_attempts = []
    with patch.object(
        generation_module,
        "_build_fallback_provider_generator",
        return_value=lambda _repair_targets: None,
    ), patch.object(
        generation_module,
        "_execute_generation_attempt",
        side_effect=[
            (structured_cv, "# CV", invalid_validation, _minimal_runtime_evidence()),
            provider_error,
        ],
    ):
        result = generation_module._generate_fresh_from_analysis(
            analysis,
            _minimal_profile(),
            {**_minimal_config(), "cv_generation_repair_arm": "local_first"},
            artifact_capture=captured_attempts.append,
        )

    assert result["status"] == "validation_failed"
    assert result["markdown_final"].strip()
    assert result["validation"] is invalid_validation
    assert captured_attempts[0]["attempt_kind"] == "initial"
    assert captured_attempts[0]["structured_cv"] == structured_cv
    assert captured_attempts[0]["markdown"] == "# CV"
    repair_summary = result["cv_generation_trace"]["repair_summary"]
    assert repair_summary["local_repair_attempted"] is True
    assert repair_summary["local_repair_failed"] is True
    assert repair_summary["local_repair_succeeded"] is False
    assert repair_summary["provider_retry_attempted"] is True
    assert repair_summary["provider_retry_succeeded"] is False
    failed_attempt = result["cv_generation_trace"]["attempts"][-1]
    assert failed_attempt["provider_status"] == "error"
    assert failed_attempt["error_code"] == "routing_invalid"
    assert failed_attempt["provider_diagnostics"]["request_id"] == "trace-http"
    assert failed_attempt["provider_diagnostics"]["payload_fingerprint"] == "a" * 64
    savings = result["cv_generation_trace"]["efficiency_summary"]["savings"]
    assert savings["local_repair_attempted"] is True
    assert savings["local_repair_failed"] is True


def test_final_validation_annotation_is_escaped_and_optional() -> None:
    import hashlib

    result = {
        "status": "review_required",
        "markdown_final": "# Candidate\n\n## Summary\nGrounded.",
        "validation": {"valid": False, "warnings": ["literal <!-- unsafe --> text"]},
    }
    finalized = generation_module._finalize_generation_result(
        result,
        analysis_record={}, config={}, fingerprint_result={"fingerprint": "f", "payload": {}},
        reuse_status="generated", reuse_reason_code="none", trace_id="trace", profile={},
    )

    assert "&lt;!&#45;&#45;" in finalized["markdown_final"]
    assert "&#45;&#45;&gt;" in finalized["markdown_final"]
    assert hashlib.sha256(finalized["markdown_final"].encode()).hexdigest() != hashlib.sha256(result["markdown_final"].encode()).hexdigest()
    missing = generation_module._finalize_generation_result(
        {**result, "validation": None},
        analysis_record={}, config={}, fingerprint_result={"fingerprint": "f", "payload": {}},
        reuse_status="generated", reuse_reason_code="none", trace_id="trace", profile={},
    )
    assert missing["markdown_final"] == result["markdown_final"]


def test_missing_grounded_summary_cause_survives_generation_failure_projection() -> None:
    from fitcv.cv_generator import MissingGroundedSummaryError

    with patch.object(
        generation_module,
        "_execute_generation_attempt",
        side_effect=MissingGroundedSummaryError("mycvs_v1 requires a grounded Summary"),
    ):
        result = generation_module._generate_fresh_from_analysis(
            _minimal_analysis_record(),
            _minimal_profile(),
            _minimal_config(),
        )

    assert result["status"] == "generation_failed"
    assert result["error"]["code"] == "missing_summary"
    assert result["error"]["source"] == "cv_generation"
    assert result["error"]["facts"]["detail_length"] == 36
    assert result["error"]["facts"]["attempt_count"] == 1
    assert len(result["error"]["facts"]["occurrence_id"]) == 32


def test_merge_repaired_section_preserves_unrequested_sections() -> None:
    original = {"sections": {"summary": {"text": "keep"}, "experience": [{"role": "old"}]}}

    merged = merge_repaired_section(original, "experience", [{"role": "new"}])

    assert merged["sections"]["summary"] == {"text": "keep"}
    assert merged["sections"]["experience"] == [{"role": "new"}]
from fitcv_cp.backend_runtime import set_backend_runtime


def _minimal_config() -> dict:
    return {
        "paths": {"candidate_profile": "data/candidate_profile.yaml"},
        "pipeline": {
            "vector_search_top_n": 2,
            "ai_score_top_n": 2,
            "final_top_n": 2,
            "evidence_top_k": 3,
        },
        "ranking_policy": {
            "policy_version": "ranking-v2",
            "fit_label_thresholds": {"strong": 0.70, "stretch": 0.40},
        },
        "cv": {
            "generation": {
                "model": "cx/gpt-5.4-mini",
                "prompt_version": "v1",
            },
            "preset": "europass",
            "composition": {
                "summary": {"enabled": True},
                "experience": {"enabled": True, "required": True},
                "skills": {"enabled": True, "required": True},
            },
            "content_rules": {"evidence_grounded_only": True},
            "validation": {"max_pages": 2},
            "agentic_late_stage": {"enabled": False},
        },
        "cv_generation_model": "cx/gpt-5.4-mini",
        "required_cv_sections": ["Experience", "Skills"],
        "cv_max_pages": 2,
        "prompt_version": "v1",
    }


def _minimal_profile() -> dict:
    return {
        "name": "Test Candidate",
        "headline": "Data Engineer",
        "skills": [{"name": "SQL"}, {"name": "Python"}],
        "years_experience": 5,
        "preferences": {"target_role": "Data Engineer", "domains": []},
        "experiences": [{"role": "DE", "company": "ACME", "start": "2020", "end": "2022"}],
        "projects": [],
        "certifications": [],
        "languages": [],
    }


def _minimal_job(url: str = "https://example.com/1") -> dict:
    return {
        "job_url": url,
        "job_title": "Data Engineer",
        "required_skills": ["SQL"],
        "years_required": 3,
        "vector_rank": 1,
        "ai_score": 0.85,
        "final_score": 0.80,
        "seniority": "senior",
        "location_type": "remote",
        "preferences": {},
    }


def test_ranking_handoff_uses_revision_after_runtime_profile_convergence() -> None:
    profile = converge_candidate_profile_for_runtime(
        {**_minimal_profile(), "revision": "profile-v1"}
    )
    job = {
        **_minimal_job(),
        "raw_job_fingerprint": "job-fingerprint",
        "baseline_rank": 1,
        "baseline_fit": 0.85,
        "score_status": "valid",
        "job_qualifiers": {"title": "Data Engineer"},
        "ranking_order_version": "order-v1",
        "ranking_policy_version": "policy-v1",
        "ranking_contract_version": "ranking_score_v1",
    }

    handoff = _build_ranking_cv_handoff_for_analysis(job, profile)

    assert handoff is not None
    assert handoff["candidate_profile_revision"] == "profile-v1"


def test_ranking_handoff_uses_managed_runtime_candidate_profile_revision() -> None:
    profile = {
        **_minimal_profile(),
        "_runtime_compatibility": {
            "candidate_profile_revision": 7,
            "candidate_profile_checksum": "authoritative-profile-checksum",
        },
    }
    job = {
        **_minimal_job(),
        "raw_job_fingerprint": "job-fingerprint",
        "baseline_rank": 1,
        "baseline_fit": 0.85,
        "score_status": "valid",
        "job_qualifiers": {"title": "Data Engineer"},
        "ranking_order_version": "order-v1",
        "ranking_policy_version": "policy-v1",
        "ranking_contract_version": "ranking_score_v1",
    }

    handoff = _build_ranking_cv_handoff_for_analysis(job, profile)

    assert handoff is not None
    assert handoff["candidate_profile_revision"] == "7"


def test_ranking_handoff_uses_canonical_profile_checksum_when_revision_is_absent() -> None:
    profile = converge_candidate_profile_for_runtime(_minimal_profile())
    job = {
        **_minimal_job(),
        "raw_job_fingerprint": "job-fingerprint",
        "baseline_rank": 1,
        "baseline_fit": 0.85,
        "score_status": "valid",
        "job_qualifiers": {"title": "Data Engineer"},
        "ranking_order_version": "order-v1",
        "ranking_policy_version": "policy-v1",
        "ranking_contract_version": "ranking_score_v1",
    }

    handoff = _build_ranking_cv_handoff_for_analysis(job, profile)

    assert handoff is not None
    assert handoff["candidate_profile_revision"] == (
        f"checksum:{canonical_candidate_checksum(profile)}"
    )


def test_ranking_handoff_uses_current_contract_defaults_when_rank_row_omits_versions() -> None:
    profile = converge_candidate_profile_for_runtime(_minimal_profile())
    job = {
        **_minimal_job(),
        "raw_job_fingerprint": "job-fingerprint",
        "baseline_rank": 1,
        "baseline_fit": 0.85,
        "score_status": "valid",
        "job_qualifiers": {"title": "Data Engineer"},
    }

    handoff = _build_ranking_cv_handoff_for_analysis(job, profile, _minimal_config())

    assert handoff is not None
    assert handoff["ranking_order_version"] == "ai-only-finite-ai-score-fingerprint-url-v1"
    assert handoff["ranking_policy_version"] == "ranking-v2"
    assert handoff["ranking_contract_version"] == "ranking_score_v1"


def _minimal_analysis_record() -> dict:
    job = _minimal_job()
    return {
        "job_url": job["job_url"],
        "job_title": job["job_title"],
        "status": "ready_for_generation",
        "fit_classification": "strong",
        "job_snapshot": {
            **job,
            "title": "Data Engineer",
        },
        "evidence_payload": [{"evidence_id": "exp-1", "evidence_type": "experience_entry"}],
        "evidence_used": [{"evidence_id": "exp-1"}],
        "evidence_selection_summary": {"selected_evidence_count": 1},
        "gap_summary": {"matched": ["SQL"], "missing": []},
    }


def _minimal_structured_cv() -> dict:
    return {
        "schema_version": "structured_cv.v1",
        "preset": "europass",
        "locale": "en",
        "job_url": "https://example.com/1",
        "fit_classification": "strong",
        "target_role": "Data Engineer",
        "sections": {
            "header": {
                "name": "Test Candidate",
                "title": "Data Engineer",
                "location": None,
                "contact": {"email": None, "phone": None, "linkedin": None},
            },
            "summary": {"text": "Grounded summary"},
            "experience": [
                {
                    "role": "Data Engineer",
                    "company": "ACME",
                    "start": None,
                    "end": None,
                    "location": None,
                    "bullets": ["Built grounded reporting workflows."],
                }
            ],
            "projects": [],
            "education": [],
            "skills": {"groups": [{"label": "Programming", "items": ["SQL", "Python"]}]},
            "certifications": [],
            "publications": [],
            "languages": [],
        },
    }


def test_execute_ranking_stage_preserves_empty_evidence_ranking_input() -> None:
    from fitcv.pipeline_stage_runner import execute_ranking_stage

    job = _minimal_job()
    profile = {**_minimal_profile(), "skills": [], "experiences": [], "projects": []}
    config = _minimal_config()
    captured: dict[str, Any] = {}

    def fingerprint(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        captured["fingerprint_ranking_input"] = kwargs["ranking_input"]
        return {"fingerprint": "empty-evidence-fingerprint"}

    def score(*_args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        captured["scoring_ranking_inputs"] = kwargs["ranking_inputs"]
        return [{"job_url": job["job_url"], "ai_score": 0.8, "fit_label": "strong"}]

    with patch("fitcv.ai_score.select_ranking_evidence", return_value=[]):
        execute_ranking_stage(
            run_id="empty-evidence-ranking-input",
            state={},
            shortlist=[job],
            candidate_summary="candidate",
            profile=profile,
            config=config,
            final_top_n=1,
            reporter=None,
            pipeline_store=MagicMock(),
            cancellation_check=None,
            cancellation_error_cls=RuntimeError,
            ranking_ai_score_reuse_index={},
            build_ai_score_input_fingerprint=fingerprint,
            extract_job_url=lambda value: str(value.get("job_url") or ""),
            run_ai_scoring=score,
            build_ranking_features=MagicMock(),
            rank_jobs=MagicMock(),
        )

    assert captured["fingerprint_ranking_input"]["candidate_evidence"] == []
    assert (
        captured["scoring_ranking_inputs"][0]["candidate_evidence"]
        == []
    )


def test_execute_ranking_stage_prepares_many_large_evidence_requests_without_provider_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv import ai_score as ai_score_module
    from fitcv.pipeline_stage_runner import execute_ranking_stage
    from fitcv.runtime_routing import LlmRouting

    jobs = [
        {
            **_minimal_job(f"https://example.com/ranking-{index}"),
            "required_skills": ["Python", "SQL", f"Capability {index % 5}"],
            "run_job_id": f"run-job-{index}",
            "raw_job_fingerprint": f"job-fingerprint-{index}",
        }
        for index in range(30)
    ]
    evidence_pool = [
        {
            "evidence_id": f"candidate-evidence-{index:03d}",
            "kind": "project_achievement",
            "source_section": "projects" if index % 2 else "experiences",
            "parent_id": f"parent-{index % 12}",
            "title": f"Applied data project {index}",
            "text": (
                f"Implemented Python SQL analytics and automation capability {index}. "
                + (f"Measured business outcome and documented method {index}. " * 11)
            ),
            "scoring_context": (
                f"Implemented Python SQL analytics and automation capability {index}. "
                + (f"Measured business outcome and documented method {index}. " * 11)
            ),
            "skills": ["Python", "SQL", f"Capability {index % 5}"],
            "support_state": "supported",
            "source_refs": [{"document_id": "synthetic-test-profile"}],
        }
        for index in range(114)
    ]
    config = _minimal_config()
    config["pipeline"]["ai_score_top_n"] = len(jobs)
    route = LlmRouting("test", "https://test.example", "responses", "test-model", 10.0)
    prepared_inputs: list[dict[str, Any]] = []
    scoring_requests: list[dict[str, Any]] = []
    provider_calls: list[dict[str, Any]] = []

    original_select = ai_score_module.select_ranking_evidence
    original_build_request = ai_score_module.build_ranking_request

    def capture_score(**kwargs: Any) -> dict[str, Any]:
        provider_calls.append(kwargs)
        request_record = kwargs["ranking_request"]
        scoring_requests.append(request_record)
        return {
            "job_url": kwargs["job"]["job_url"],
            "ai_score": 0.81,
            "score_status": "valid",
        }

    monkeypatch.setattr(ai_score_module, "score_job", capture_score)
    with (
        patch(
            "fitcv.ai_score.select_ranking_evidence",
            wraps=original_select,
        ) as select_spy,
        patch.object(
            ai_score_module,
            "build_ranking_request",
            wraps=original_build_request,
        ) as request_spy,
    ):
        def capture_scoring_inputs(
            shortlisted: list[dict[str, Any]],
            candidate_summary: str,
            runtime_config: dict[str, Any],
            **kwargs: Any,
        ) -> list[dict[str, Any]]:
            prepared_inputs.extend(kwargs.get("ranking_inputs") or [])
            return ai_score_module.run_ai_scoring(
                shortlisted,
                candidate_summary,
                runtime_config,
                **kwargs,
            )

        scores, _ = execute_ranking_stage(
            run_id="run-large-ranking-preparation",
            state={},
            shortlist=jobs,
            candidate_summary="Synthetic candidate with applied Python and SQL project experience.",
            profile=_minimal_profile(),
            config=config,
            final_top_n=5,
            reporter=None,
            pipeline_store=MagicMock(),
            cancellation_check=None,
            cancellation_error_cls=RuntimeError,
            ranking_ai_score_reuse_index={},
            build_ai_score_input_fingerprint=ai_score_module.build_ai_score_input_fingerprint,
            extract_job_url=lambda job: str(job.get("job_url") or ""),
            run_ai_scoring=capture_scoring_inputs,
            build_ranking_features=lambda *_args, **_kwargs: [],
            rank_jobs=lambda *_args, **_kwargs: [],
            evidence_projection={"items": evidence_pool},
            resolve_llm_routing_callback=lambda *_args, **_kwargs: route,
        )

    assert len(scores) == len(jobs)
    assert len(provider_calls) == 30
    assert select_spy.call_count == len(jobs)
    assert request_spy.call_count == len(jobs)
    assert len(prepared_inputs) == len(jobs)
    assert all(0 < len(item["candidate_evidence"]) < len(evidence_pool) for item in prepared_inputs)
    assert all(
        len(json.dumps(request["request_payload"], ensure_ascii=False)) <= 25_000
        for request in scoring_requests
    )
    assert not any(request["prompt_truncated"] for request in scoring_requests)

def _minimal_runtime_evidence(
    *,
    adapter: str = "openai_compatible",
    runtime_path: str = "fitcv_llm_openai_compatible",
    provider: str = "openai",
    model: str = "cx/gpt-5.5",
    response_id: str = "resp-1",
) -> dict:
    return {
        "contract_version": "llm_runtime_evidence_v1",
        "status": "succeeded",
        "provenance": {
            "adapter": adapter,
            "runtime_path": runtime_path,
            "provider": provider,
            "model": model,
            "routing_part": "cv_generation_structured_write",
            "wire_api": "responses",
            "response_id": response_id,
            "attempt_count": 1,
        },
        "failure": None,
    }


def _minimal_runtime_observation(*, invocation_index: int = 1, **evidence_kwargs: str) -> dict:
    return {
        "contract_version": "llm_runtime_observation_v1",
        "scope_key": "https://example.com/1",
        "input_index": 0,
        "invocation_index": invocation_index,
        "evidence": _minimal_runtime_evidence(**evidence_kwargs),
    }


def _minimal_cv_generation_trace() -> dict:
    return {
        "trace_schema_version": "stage_execution_trace_record_v1",
        "trace_family": "stage_execution_trace",
        "step_id": "cv_generation",
        "trace_status": "completed",
        "trace_metadata": {
            "prompt_contract": "fitcv_structured_generation_prompt",
            "template_path": "src/fitcv/prompts/templates/europass.md",
            "response_schema_name": "fitcv_structured_cv_document",
        },
        "attempts": [
            {
                "attempt_index": 1,
                "provider_status": "accepted",
                "attempt_type": "initial_generation",
                "input_character_count": 512,
                "input_item_count": 1,
            }
        ],
        "input_summary": {"attempt_count": 1, "input_item_count": 1},
        "output_summary": {"accepted_output_present": True, "final_status": "accepted"},
        "validation_summary": {
            "initial_valid": True,
            "final_valid": True,
            "initial_missing_fields": [],
            "final_missing_fields": [],
            "violation_count": 0,
            "warning_count": 0,
        },
        "repair_summary": {
            "repair_attempted": False,
            "repair_attempt_count": 0,
            "repair_targets": [],
        },
        "error_summary": None,
    }


def test_shallow_section_repair_targets_flags_context_only_projects() -> None:
    structured_cv = _minimal_structured_cv()
    structured_cv["sections"]["projects"] = [
        {
            "name": "Project A",
            "context": "2022-06 - 2022-10",
            "bullets": [],
        }
    ]
    assert _shallow_section_repair_targets(structured_cv) == ["projects"]

def test_shallow_section_repair_targets_flags_empty_experience_bullets() -> None:
    structured_cv = _minimal_structured_cv()
    structured_cv["sections"]["experience"][0]["bullets"] = []
    assert _shallow_section_repair_targets(structured_cv) == ["experience"]

def test_backfill_required_sections_from_profile_populates_missing_required_sections() -> None:
    profile = _minimal_profile()
    profile["projects"] = [{"name": "FitCV", "highlights": ["Built CV-job matching workflow."]}]
    structured = _minimal_structured_cv()
    structured["sections"]["skills"] = {"groups": []}
    structured["sections"]["experience"] = []
    structured["sections"]["projects"] = []

    repaired, repaired_keys = _backfill_required_sections_from_profile(
        structured_cv=structured,
        profile=profile,
        missing_sections=["Skills", "Experience", "Projects"],
    )

    assert repaired is not None
    assert set(repaired_keys) == {"skills", "experience", "projects"}
    assert repaired["sections"]["skills"]["groups"][0]["items"]
    assert repaired["sections"]["experience"]
    assert repaired["sections"]["experience"][0]["role"] == "DE"
    assert repaired["sections"]["experience"][0]["company"] == "ACME"
    assert repaired["sections"]["experience"][0]["bullets"] == []
    assert repaired["sections"]["projects"]


@patch("fitcv.pipeline.store_final_ranking")
@patch("fitcv.pipeline.rank_jobs")
@patch("fitcv.pipeline.build_ranking_features")
@patch("fitcv.pipeline.run_ai_scoring")
@patch("fitcv.pipeline.run_vector_search")
@patch("fitcv.pipeline.embed_and_store_candidate")
@patch("fitcv.pipeline.embed_and_store_jobs")
@patch("fitcv.pipeline.store_filter_results")
@patch("fitcv.pipeline.apply_rule_filters")
@patch("fitcv.pipeline.load_candidate_profile")
@patch("fitcv.pipeline.load_profile_yaml")
@patch("fitcv.pipeline.load_structured_jobs")
@patch("fitcv.pipeline.load_run_structured_jobs")
@patch("fitcv.pipeline.enrich_batch")
@patch("fitcv.pipeline.load_raw_jobs")
@patch("fitcv.pipeline.normalize_batch")
@patch("fitcv.pipeline.parse_jobs_file")
@patch("fitcv.pipeline.load_config")
def test_run_pipeline_emits_effective_concurrency_for_enrich_and_ranking_events(
    mock_config: MagicMock,
    mock_parse: MagicMock,
    mock_normalize: MagicMock,
    mock_load_raw_jobs: MagicMock,
    mock_enrich: MagicMock,
    mock_load_run_structured: MagicMock,
    mock_load_structured: MagicMock,
    mock_load_profile: MagicMock,
    mock_load_candidate_profile: MagicMock,
    mock_apply_rule_filters: MagicMock,
    mock_store_filter_results: MagicMock,
    mock_embed_jobs: MagicMock,
    mock_embed_candidate: MagicMock,
    mock_run_vector_search: MagicMock,
    mock_run_ai_scoring: MagicMock,
    mock_build_ranking_features: MagicMock,
    mock_rank_jobs: MagicMock,
    mock_store_final_ranking: MagicMock,
) -> None:
    from fitcv.pipeline import run_pipeline

    class _Reporter:
        def __init__(self) -> None:
            self.events: list[tuple[str, str, str, dict | None]] = []

        def emit(self, stage: str, level: str, message: str, payload: dict | None = None) -> None:
            self.events.append((stage, level, message, payload))

    job = _minimal_job()
    profile = _minimal_profile()
    config = _minimal_config()
    config.setdefault("stage_runtime", {})
    config["stage_runtime"]["enrich"] = {"concurrency": 2, "batch_size": 10}
    config["stage_runtime"]["ranking"] = {"concurrency": 3, "sleep_secs": 0.0}
    reporter = _Reporter()

    mock_config.return_value = config
    mock_parse.return_value = [job]
    mock_normalize.return_value = [job]
    mock_enrich.return_value = [job]
    mock_load_run_structured.return_value = [job]
    mock_load_structured.return_value = [job]
    mock_load_profile.return_value = profile
    mock_apply_rule_filters.return_value = {"passed": [job["job_url"]], "rejected": []}
    mock_run_vector_search.return_value = {"production_rows": [{"job_url": job["job_url"], "vector_similarity": 0.9, "vector_rank": 1, "retrieval_strategy": "vector_cosine_v1"}]}
    mock_run_ai_scoring.return_value = [{"job_url": job["job_url"], "ai_score": 0.85, "fit_label": "strong"}]
    ranked_job = {
        **job,
        "title": "Data Engineer",
        "fit_label": "strong",
        "fit_label_source": "reranker",
        "shortlist_origin": "vector_search",
    }
    mock_build_ranking_features.return_value = [ranked_job]
    mock_rank_jobs.return_value = [ranked_job]

    with patch.dict("os.environ", {"FITCV_ENRICH_HEARTBEAT_EVENTS": ""}, clear=False):
        run_pipeline(
            "data/sample_jobs.json",
            config_path=".env.yaml",
            run_id="timeline-concurrency-check",
            stop_after_stage="ranking",
            reporter=reporter,
        )

    enrich_heartbeat_event = next(event for event in reporter.events if event[0] == "enrich_heartbeat")
    assert enrich_heartbeat_event[3] is not None
    assert enrich_heartbeat_event[3]["configured_concurrency"] == 2
    assert enrich_heartbeat_event[3]["enrich_concurrency_effective"] == 1
    ai_score_event = next(event for event in reporter.events if event[0] == "layer3_ai_score")
    assert ai_score_event[3] is not None
    assert ai_score_event[3]["output_snapshot"]["configured_concurrency"] == 3
    assert ai_score_event[3]["output_snapshot"]["ranking_concurrency_effective"] == 1
    assert ai_score_event[3]["output_snapshot"]["score_state_diagnostics"] == []
    assert ai_score_event[3]["output_snapshot"]["ai_score_valid_count"] == 1
    assert ai_score_event[3]["output_snapshot"]["ai_score_results_total"] == 1
    ranking_event = next(event for event in reporter.events if event[0] == "layer3_ranking")
    assert ranking_event[3] is not None
    assert ranking_event[3]["output_snapshot"]["configured_concurrency"] == 3
    assert ranking_event[3]["output_snapshot"]["ranking_concurrency_effective"] == 1
    assert ranking_event[3]["output_snapshot"]["score_state_diagnostics"] == []

@patch("fitcv.pipeline.store_cv_version")
@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
@patch("fitcv.pipeline.store_final_ranking")
@patch("fitcv.pipeline.rank_jobs")
@patch("fitcv.pipeline.build_ranking_features")
@patch("fitcv.pipeline.run_ai_scoring")
@patch("fitcv.pipeline.run_vector_search")
@patch("fitcv.pipeline.embed_and_store_candidate")
@patch("fitcv.pipeline.embed_and_store_jobs")
@patch("fitcv.pipeline.store_filter_results")
@patch("fitcv.pipeline.apply_rule_filters")
@patch("fitcv.pipeline.load_candidate_profile")
@patch("fitcv.pipeline.load_profile_yaml")
@patch("fitcv.pipeline.load_structured_jobs")
@patch("fitcv.pipeline.load_run_structured_jobs")
@patch("fitcv.pipeline.enrich_batch")
@patch("fitcv.pipeline.load_raw_jobs")
@patch("fitcv.pipeline.normalize_batch")
@patch("fitcv.pipeline.parse_jobs_file")
@patch("fitcv.pipeline.load_config")
def test_run_pipeline_routes_ranking_directly_to_langgraph_without_cv_analysis(
    mock_config: MagicMock,
    mock_parse: MagicMock,
    mock_normalize: MagicMock,
    mock_load_raw_jobs: MagicMock,
    mock_enrich: MagicMock,
    mock_load_run_structured: MagicMock,
    mock_load_structured: MagicMock,
    mock_load_profile: MagicMock,
    mock_load_candidate_profile: MagicMock,
    mock_apply_rule_filters: MagicMock,
    mock_store_filter_results: MagicMock,
    mock_embed_jobs: MagicMock,
    mock_embed_candidate: MagicMock,
    mock_run_vector_search: MagicMock,
    mock_run_ai_scoring: MagicMock,
    mock_build_ranking_features: MagicMock,
    mock_rank_jobs: MagicMock,
    mock_store_final_ranking: MagicMock,
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
    mock_store_cv_version: MagicMock,
) -> None:
    job = _minimal_job()
    job["description_complete"] = False
    profile = _minimal_profile()
    config = _minimal_config()
    config["cv"]["workflow"] = {"max_rounds": 2}

    mock_config.return_value = config
    mock_parse.return_value = [job]
    mock_normalize.return_value = [job]
    mock_enrich.return_value = [job]
    mock_load_run_structured.return_value = [job]
    mock_load_structured.return_value = [job]
    mock_load_profile.return_value = profile
    mock_apply_rule_filters.return_value = {"passed": [job["job_url"]], "rejected": []}
    ranked_job = {
        **job,
        "title": "Data Engineer",
        "fit_label": "strong",
        "fit_label_source": "reranker",
        "shortlist_origin": "vector_search",
        "baseline_rank": 1,
        "baseline_fit": 0.80,
        "final_rank": 1,
        "score_status": "valid",
        "canonical_job_identity": job["job_url"],
    }
    ranked_job["canonical_job_identity"] = _build_ranking_cv_handoff_for_analysis(
        ranked_job, profile, config
    )["canonical_job_identity"]
    mock_run_vector_search.return_value = {"production_rows": [{"job_url": job["job_url"], "vector_similarity": 0.9, "vector_rank": 1, "retrieval_strategy": "vector_cosine_v1"}]}
    mock_run_ai_scoring.return_value = [{"job_url": job["job_url"], "ai_score": 0.85, "fit_label": "strong"}]
    mock_build_ranking_features.return_value = [ranked_job]
    mock_rank_jobs.return_value = [ranked_job]
    mock_generate_cv.return_value = "# Test Candidate\n## Summary\nGrounded summary"
    mock_run_all_validations.return_value = {
        "valid": True,
        "missing_sections": [],
        "grounding_violations": [],
        "deterministic_grounding_violations": [],
        "semantic_grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "support_source_summary": {},
    }

    with patch("fitcv.pipeline.analyze_ranked_job", create=True) as mock_agentic_analysis, patch(
        "fitcv.pipeline.run_cv_workflow",
        return_value={
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": "# Test Candidate\n## Summary\nGrounded summary",
            "pdf_status": "accepted",
            "input_fingerprint": "workflow-fingerprint",
        },
    ) as mock_langgraph:
        ranking_checkpoint = run_pipeline(
            "data/sample_jobs.json",
            config_path=".env.yaml",
            run_id="late-stage-default",
            stop_after_stage="ranking",
        )
        assert ranking_checkpoint["next_stage"] == "cv_generation"
        assert "cv_analysis" not in ranking_checkpoint["completed_stages"]
        assert "direct_cv_generation" not in ranking_checkpoint["checkpoint_payload"]
        result = run_pipeline(
            "data/sample_jobs.json",
            config_path=".env.yaml",
            run_id="late-stage-default",
            checkpoint_payload=ranking_checkpoint["checkpoint_payload"],
        )

    mock_agentic_analysis.assert_not_called()
    mock_langgraph.assert_called_once()
    mock_generate_cv.assert_not_called()
    stage_artifacts = result["stage_transition_artifacts"]["stages"]
    assert result.get("cv_analysis_results", []) == []
    assert result.get("cv_analysis_reached", False) is False
    assert "cv_analysis" not in stage_artifacts
    assert stage_artifacts["cv_generation"]["status"] == "completed"
    assert "direct_cv_generation" not in result["checkpoint_payload"]
    assert "cv_analysis_results" not in result["checkpoint_payload"]
    assert "cv_analysis_reached" not in result["checkpoint_payload"]
    mock_rank_jobs.assert_called_once()


def test_direct_generation_accepts_weak_fit_without_optional_retrieval() -> None:
    job = {
        **_minimal_job(),
        "raw_job_fingerprint": "weak-fit-job",
        "baseline_fit": 0.1,
        "baseline_rank": 1,
        "final_rank": 1,
        "score_status": "valid",
        "ranking_order_version": "order-v1",
        "ranking_policy_version": "policy-v1",
    }

    with patch(
        "fitcv.pipeline.retrieve_evidence_bundle",
        return_value={"selected_evidence": [], "evidence_selection_summary": {}},
    ) as retrieve_evidence:
        ready, failures = _build_direct_cv_generation_inputs(
            [job], _minimal_profile(), _minimal_config()
        )

    assert len(ready) == 1
    assert ready[0]["evidence_used"] == []
    assert failures == []
    retrieve_evidence.assert_called_once()


def test_direct_generation_falls_back_to_canonical_profile_evidence_when_retrieval_fails() -> None:
    job = {
        **_minimal_job(),
        "raw_job_fingerprint": "retrieval-outage-job",
        "baseline_fit": 0.1,
        "baseline_rank": 1,
        "final_rank": 1,
        "score_status": "valid",
        "ranking_order_version": "order-v1",
        "ranking_policy_version": "policy-v1",
    }
    profile = {
        **_minimal_profile(),
        "experiences": [
            {
                "role": "Data Engineer",
                "company": "ACME",
                "evidence": [
                    {
                        "id": "profile-evidence-1",
                        "kind": "achievement",
                        "title": "Built data pipelines",
                        "text": "Built SQL and Python data pipelines for production reporting.",
                    }
                ],
            }
        ],
    }

    with patch(
        "fitcv.pipeline.retrieve_evidence_bundle",
        side_effect=RuntimeError("private retrieval details"),
    ):
        ready, failures = _build_direct_cv_generation_inputs(
            [job], profile, _minimal_config()
        )

    assert failures == []
    assert len(ready) == 1
    assert ready[0]["evidence_payload"]
    assert ready[0]["evidence_selection_summary"]["diagnostic_code"] == "optional_evidence_retrieval_failed"
    assert "private retrieval details" not in str(ready[0]["evidence_selection_summary"])


def test_direct_generation_rejects_unusable_candidate_profile_before_optional_retrieval() -> None:
    job = {
        "job_url": "https://example.com/1",
        "raw_job_fingerprint": "unusable-job",
        "baseline_fit": 0.1,
        "baseline_rank": 1,
        "final_rank": 1,
        "score_status": "valid",
        "ranking_order_version": "order-v1",
        "ranking_policy_version": "policy-v1",
    }

    ready, failures = _build_direct_cv_generation_inputs(
        [job], {}, _minimal_config()
    )

    assert ready == []
    assert [failure["code"] for failure in failures] == ["candidate_profile_evidence_unavailable"]


def test_direct_generation_rejects_unusable_job_description_before_optional_retrieval() -> None:
    job = {
        **_minimal_job(),
        "job_title": "",
        "required_skills": [],
        "raw_job_fingerprint": "unusable-job-description",
        "baseline_fit": 0.1,
        "baseline_rank": 1,
        "final_rank": 1,
        "score_status": "valid",
        "ranking_order_version": "order-v1",
        "ranking_policy_version": "policy-v1",
    }

    ready, failures = _build_direct_cv_generation_inputs(
        [job], _minimal_profile(), _minimal_config(),
        evidence_projection={"items": [{"evidence_id": "candidate-evidence-1"}]},
    )

    assert ready == []
    assert [failure["code"] for failure in failures] == ["job_description_unavailable"]


def test_direct_generation_accepts_raw_description_when_structured_description_is_missing() -> None:
    job = {
        **_minimal_job(),
        "job_title": "",
        "required_skills": [],
        "description": "",
        "job_description": "",
        "description_cleaned": "Original source JD: build Python data workflows.",
        "description_complete": False,
        "raw_job_fingerprint": "raw-description-fallback",
        "baseline_fit": 0.8,
        "baseline_rank": 1,
        "final_rank": 1,
        "score_status": "valid",
    }

    ready, failures = _build_direct_cv_generation_inputs(
        [job], _minimal_profile(), _minimal_config()
    )

    assert failures == []
    assert len(ready) == 1


def test_direct_generation_isolates_bad_profile_identity_from_other_ranked_jobs() -> None:
    from fitcv.contracts import build_stage_6_to_7_handoff

    profile = {**_minimal_profile(), "revision": "profile-current", "candidate_profile_id": "candidate-current"}
    good_job = {
        **_minimal_job(),
        "raw_job_fingerprint": "weak-fit-good-job",
        "baseline_fit": 0.1,
        "baseline_rank": 1,
        "final_rank": 1,
        "score_status": "valid",
        "ranking_order_version": "order-v1",
        "ranking_policy_version": "policy-v1",
    }
    bad_job = {**good_job, "job_url": "https://example.com/2", "canonical_job_identity": "https://example.com/2"}
    stale_job = {**bad_job, "candidate_profile_id": "candidate-old"}
    bad_job["stage6_to_stage7_handoff"] = build_stage_6_to_7_handoff(stale_job, profile=profile)
    malformed_identity_job = {
        **good_job,
        "job_url": "https://example.com/3",
        "raw_job_fingerprint": None,
    }

    ready, failures = _build_direct_cv_generation_inputs(
        [good_job, bad_job, malformed_identity_job], profile, _minimal_config()
    )

    assert [item["job_snapshot"]["job_url"] for item in ready] == [good_job["job_url"]]
    assert [failure["code"] for failure in failures] == [
        "handoff_profile_id_conflict",
        "ranking_cv_handoff.canonical_job_identity is required",
    ]


@pytest.mark.parametrize("rank,accepted", [(15, True), (16, True), (25, True), (26, False)])
def test_direct_generation_uses_effective_final_top_n_for_handoff_rank(
    rank: int, accepted: bool
) -> None:
    config = _minimal_config()
    config["pipeline"]["final_top_n"] = 25
    job = {
        **_minimal_job(),
        "canonical_job_identity": "https://example.com/1",
        "baseline_fit": 0.8,
        "baseline_rank": rank,
        "final_rank": rank,
        "score_status": "valid",
        "ranking_order_version": "ranking-order-v1",
        "ranking_policy_version": "ranking-v2",
    }

    ready, failures = _build_direct_cv_generation_inputs(
        [job], _minimal_profile(), config
    )

    if accepted:
        assert [item["job_snapshot"]["final_rank"] for item in ready] == [rank]
        assert failures == []
    else:
        assert ready == []
        assert [item["code"] for item in failures] == ["handoff_final_rank_invalid"]


def test_direct_generation_uses_accepted_manual_cutoff_after_runtime_config_changes() -> None:
    config = _minimal_config()
    config["pipeline"]["final_top_n"] = 25
    job = {
        **_minimal_job(),
        "canonical_job_identity": "https://example.com/manual-cutoff-snapshot",
        "baseline_fit": 0.8,
        "baseline_rank": 30,
        "final_rank": 18,
        "score_status": "valid",
        "ranking_order_version": "ranking-order-v1",
        "ranking_policy_version": "ranking-v2",
        "manual_selection": {
            "selected": True,
            "reason": "Accepted under the run's Final Top 15 snapshot",
            "configured_final_top_n": 15,
        },
    }

    ready, failures = _build_direct_cv_generation_inputs([job], _minimal_profile(), config)

    assert failures == []
    assert len(ready) == 1
    assert ready[0]["job_snapshot"]["manual_selection"]["configured_final_top_n"] == 15
    assert ready[0]["authoritative_rank"] == 18


def test_direct_generation_rejects_ranking_evidence_not_in_candidate_profile() -> None:
    profile = {**_minimal_profile(), "revision": "profile-v1", "candidate_profile_id": "candidate-1"}
    job = {
        **_minimal_job(),
        "canonical_job_identity": "https://example.com/1",
        "baseline_fit": 0.8,
        "baseline_rank": 1,
        "final_rank": 1,
        "score_status": "valid",
        "ranking_order_version": "ranking-order-v1",
        "ranking_policy_version": "ranking-v2",
        "evidence_ids": ["evidence-from-another-profile"],
    }
    evidence_projection = {"items": [{"evidence_id": "candidate-evidence-1"}]}

    ready, failures = _build_direct_cv_generation_inputs(
        [job], profile, _minimal_config(), evidence_projection=evidence_projection
    )

    assert ready == []
    assert [failure["code"] for failure in failures] == ["ranking_handoff_evidence_unattributable"]


@pytest.mark.parametrize(
    ("mismatch", "expected_code"),
    [
        ("job_url", "handoff_job_identity_conflict"),
        ("profile_revision", "handoff_profile_revision_conflict"),
        ("profile_id", "handoff_profile_id_conflict"),
    ],
)
def test_direct_generation_rejects_mismatched_job_or_profile_provenance(
    mismatch: str,
    expected_code: str,
) -> None:
    from fitcv.contracts import build_stage_6_to_7_handoff

    profile = {**_minimal_profile(), "revision": "profile-current", "candidate_profile_id": "candidate-current"}
    job = {
        **_minimal_job(),
        "canonical_job_identity": "https://example.com/1",
        "baseline_fit": 0.8,
        "baseline_rank": 1,
        "final_rank": 1,
        "score_status": "valid",
        "ranking_order_version": "ranking-order-v1",
        "ranking_policy_version": "ranking-v2",
    }
    stale_job = dict(job)
    if mismatch == "job_url":
        job["job_url"] = "https://example.com/2"
    elif mismatch == "profile_revision":
        stale_job["candidate_profile_revision"] = "profile-old"
    else:
        stale_job["candidate_profile_id"] = "candidate-old"
    job["stage6_to_stage7_handoff"] = build_stage_6_to_7_handoff(stale_job, profile=profile)

    ready, failures = _build_direct_cv_generation_inputs([job], profile, _minimal_config())

    assert ready == []
    assert [failure["code"] for failure in failures] == [expected_code]


@patch("fitcv.pipeline.store_cv_version")
@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
@patch("fitcv.pipeline.store_final_ranking")
@patch("fitcv.pipeline.rank_jobs")
@patch("fitcv.pipeline.build_ranking_features")
@patch("fitcv.pipeline.run_ai_scoring")
@patch("fitcv.pipeline.run_vector_search")
@patch("fitcv.pipeline.embed_and_store_candidate")
@patch("fitcv.pipeline.embed_and_store_jobs")
@patch("fitcv.pipeline.store_filter_results")
@patch("fitcv.pipeline.apply_rule_filters")
@patch("fitcv.pipeline.load_candidate_profile")
@patch("fitcv.pipeline.load_profile_yaml")
@patch("fitcv.pipeline.load_structured_jobs")
@patch("fitcv.pipeline.load_run_structured_jobs")
@patch("fitcv.pipeline.enrich_batch")
@patch("fitcv.pipeline.load_raw_jobs")
@patch("fitcv.pipeline.normalize_batch")
@pytest.mark.parametrize(
    ("replay_mode", "expected_replay_only"),
    [(None, False), ("stage_replay", True)],
)
@pytest.mark.parametrize(
    ("workflow_mode", "workflow_outcome", "incumbent_selected"),
    [("production", "review_required", False), ("production", "accepted", False)],
)
@pytest.mark.parametrize("required_note", [False, True])
@pytest.mark.parametrize("retained_artifact", [False, True])
@patch("fitcv.pipeline.parse_jobs_file")
@patch("fitcv.pipeline.load_config")
def test_run_pipeline_routes_through_agentic_late_stage_when_enabled(
    mock_config: MagicMock,
    mock_parse: MagicMock,
    mock_normalize: MagicMock,
    mock_load_raw_jobs: MagicMock,
    mock_enrich: MagicMock,
    mock_load_run_structured: MagicMock,
    mock_load_structured: MagicMock,
    mock_load_profile: MagicMock,
    mock_load_candidate_profile: MagicMock,
    mock_apply_rule_filters: MagicMock,
    mock_store_filter_results: MagicMock,
    mock_embed_jobs: MagicMock,
    mock_embed_candidate: MagicMock,
    mock_run_vector_search: MagicMock,
    mock_run_ai_scoring: MagicMock,
    mock_build_ranking_features: MagicMock,
    mock_rank_jobs: MagicMock,
    mock_store_final_ranking: MagicMock,
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
    mock_store_cv_version: MagicMock,
    replay_mode: str | None,
    expected_replay_only: bool,
    workflow_mode: str,
    workflow_outcome: str,
    incumbent_selected: bool,
    required_note: bool,
    retained_artifact: bool,
) -> None:
    class _Reporter:
        def __init__(self) -> None:
            self.events: list[tuple[str, str, str, dict | None]] = []

        def emit(self, stage: str, level: str, message: str, payload: dict | None = None) -> None:
            self.events.append((stage, level, message, payload))

    job = _minimal_job()
    job["description_cleaned"] = "Analyze data and develop analytics products."
    routine_note = "No degree grade is recorded. Do not invent one."
    material_note = "Work authorization is not established by the supplied profile."
    if required_note:
        quote = "Applicants must be legally entitled to work in Germany."
        job["description_cleaned"] += "\n" + quote
        job["mandatory_clauses"] = [{
            "required": True, "source_grounding": "verified", "clause_type": "employment_constraint",
            "source_spans": [{"source_field": "description", "text": quote}],
        }]
    profile = _minimal_profile()
    config = _minimal_config()
    config["cv"]["agentic_late_stage"]["enabled"] = True
    if workflow_mode == "production":
        config["cv"]["renderer"] = {"strategy": "mycvs_v1"}
    config["cv"]["workflow"] = {"max_rounds": 2}
    if replay_mode is not None:
        config["runtime_inputs"] = {"replay_context": {"replay_mode": replay_mode}}
    reporter = _Reporter()
    from concurrent.futures import wait as real_wait

    wait_call_count = 0

    def _wait_with_initial_timeout(futures: Any, *, timeout: float, return_when: Any) -> Any:
        nonlocal wait_call_count
        wait_call_count += 1
        if wait_call_count == 1:
            return set(), set(futures)
        return real_wait(futures, timeout=timeout, return_when=return_when)

    mock_config.return_value = config
    mock_parse.return_value = [job]
    mock_normalize.return_value = [job]
    mock_enrich.return_value = [job]
    mock_load_run_structured.return_value = [job]
    mock_load_structured.return_value = [job]
    mock_load_profile.return_value = profile
    mock_apply_rule_filters.return_value = {"passed": [job["job_url"]], "rejected": []}
    ranked_job = {
        **job,
        "title": "Data Engineer",
        "fit_label": "strong",
        "fit_label_source": "reranker",
        "shortlist_origin": "vector_search",
        "baseline_rank": 1,
        "baseline_fit": 0.80,
        "final_rank": 1,
        "score_status": "valid",
        "canonical_job_identity": job["job_url"],
    }
    ranked_job["canonical_job_identity"] = _build_ranking_cv_handoff_for_analysis(
        ranked_job, profile, config
    )["canonical_job_identity"]
    mock_run_vector_search.return_value = {"production_rows": [{"job_url": job["job_url"], "vector_similarity": 0.9, "vector_rank": 1}]}
    mock_run_ai_scoring.return_value = [{"job_url": job["job_url"], "ai_score": 0.85, "fit_label": "strong"}]
    mock_build_ranking_features.return_value = [ranked_job]
    mock_rank_jobs.return_value = [ranked_job]
    mock_run_all_validations.return_value = {
        "valid": True,
        "missing_sections": [],
        "grounding_violations": [],
        "deterministic_grounding_violations": [],
        "semantic_grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "support_source_summary": {},
    }

    agentic_analysis_result = {
        "status": "ready_for_generation",
        "job_snapshot": ranked_job,
        "analysis_input_fingerprint": "agentic::fingerprint",
        "evidence_payload": [{"evidence_id": "exp-1", "evidence_type": "experience_entry"}],
        "evidence_used": [{"evidence_id": "exp-1"}],
        "evidence_selection_summary": {"selected_evidence_count": 1},
        "gap_summary": {"matched": ["SQL"], "missing": []},
        "fit_classification": "strong",
        "error": None,
    }
    agentic_generation_result = {
        "status": "accepted",
        "fit_classification": "strong",
        "analysis_input_summary": {"required_skills": ["SQL"]},
        "evidence_used": [{"evidence_id": "exp-1"}],
        "evidence_selection_summary": {"selected_evidence_count": 1},
        "gap_summary": {"matched": ["SQL"], "missing": []},
        "structured_cv_initial": {"sections": {"summary": {"content": ["Grounded summary"]}}},
        "validation_initial": {
            "valid": True,
            "missing_sections": [],
            "grounding_violations": [],
            "deterministic_grounding_violations": [],
            "semantic_grounding_violations": [],
            "skill_violations": [],
            "warnings": [],
            "support_source_summary": {},
        },
        "repair_attempt": {"performed": False, "missing_sections": []},
        "structured_cv_final": {"sections": {"header": {"name": "Test Candidate"}}},
        "markdown_final": "# Test Candidate\n## Summary\nGrounded summary",
        "page_fit_status": "pass",
        "render_acceptance": {"page_count": 1, "page_fit_status": "pass"},
        "error": None,
        "llm_runtime_observations": [_minimal_runtime_observation()],
        "cv_generation_trace": _minimal_cv_generation_trace(),
    }
    pdf_content = b"%PDF-1.7\nfitcv-pipeline-regression\n"
    markdown_checksum = hashlib.sha256(agentic_generation_result["markdown_final"].encode("utf-8")).hexdigest()
    agentic_generation_result["render_acceptance"] = {
        "render_status": "pass",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": hashlib.sha256(pdf_content).hexdigest(),
        "content_sha256": markdown_checksum,
        "template_sha256": "a" * 64,
        "render_config_fingerprint": "b" * 64,
        "renderer_contract_version": "fitcv_native_render_v1",
        "native_page_geometry": "A4",
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
    }

    with patch(
        "fitcv.pipeline.retrieve_evidence_bundle",
        return_value={
            "selected_evidence": [] if workflow_mode == "production" else [{"evidence_id": "exp-1"}],
            "evidence_selection_summary": {"selected_evidence_count": 0 if workflow_mode == "production" else 1},
        },
    ), patch(
        "fitcv.pipeline.run_cv_workflow",
        return_value={
            "outcome": workflow_outcome,
            "verdict": "PASS" if workflow_outcome == "accepted" else "REVIEW_REQUIRED",
            "cv_markdown": "# Workflow-native CV\n## Summary\nGrounded content\n",
            "check_errors": [],
            "pdf_status": "failed" if workflow_outcome == "accepted" else "not_started",
            "render_acceptance": {"render_status": "failed", "page_fit_status": "unresolved"},
            "warnings": ["Human review required"] if workflow_outcome == "review_required" else [],
            "application_requirements": [routine_note, material_note] if required_note else [routine_note],
            **({"prior_artifact_retained": True, "last_attempt_error_code": "proof_packet_too_large",
                "last_attempt_error_facts": {"prompt_id": "cv_workflow.compose.v3", "prompt_bytes": 700000, "limit_bytes": 655360}}
               if retained_artifact else {}),
        },
    ) as mock_cv_workflow, patch(
        "fitcv.pipeline.analyze_ranked_job",
        create=True,
        return_value=agentic_analysis_result,
    ) as mock_agentic_analysis, patch(
        "fitcv.pipeline.run_agentic_cv_generation",
        create=True,
        return_value=agentic_generation_result,
    ) as mock_agentic_generation, patch(
        "fitcv.pipeline.wait",
        side_effect=_wait_with_initial_timeout,
    ):
        def _generate_with_pdf(*, artifact_dir: str, **_: Any) -> dict[str, Any]:
            artifact_path = Path(artifact_dir, "attempt-001.pdf")
            artifact_path.write_bytes(pdf_content)
            agentic_generation_result["render_acceptance"]["artifact_pdf_path"] = str(artifact_path)
            return agentic_generation_result

        mock_agentic_generation.side_effect = _generate_with_pdf
        result = run_pipeline(
            "data/sample_jobs.json",
            config_path=".env.yaml",
            run_id="late-stage-agentic",
            reporter=reporter,
        )

    if workflow_mode == "production":
        mock_agentic_analysis.assert_not_called()
    else:
        mock_agentic_analysis.assert_called_once()
    mock_cv_workflow.assert_called_once()
    assert Path(mock_cv_workflow.call_args.kwargs["artifact_dir"]).name == "prompt-first-workflow"
    assert mock_cv_workflow.call_args.kwargs["job"]["job_url"] == ranked_job["job_url"]
    assert mock_cv_workflow.call_args.kwargs["config"]["cv"]["workflow"]["max_rounds"] == 2
    expected_evidence = [] if workflow_mode == "production" else [{"evidence_id": "exp-1"}]
    assert mock_cv_workflow.call_args.kwargs["selected_evidence"] == expected_evidence
    assert mock_cv_workflow.call_args.kwargs["evidence_selection_summary"] == {
        "selected_evidence_count": len(expected_evidence)
    }
    if incumbent_selected:
        mock_agentic_generation.assert_called_once()
        assert mock_agentic_generation.call_args.kwargs["artifact_context"]["replay_only"] is expected_replay_only
        assert mock_agentic_generation.call_args.kwargs["artifact_dir"]
        stored_version = mock_store_cv_version.call_args.args[0]
        assert stored_version["pdf_content_blob"] == pdf_content
        assert stored_version["pdf_content_length"] == len(pdf_content)
        assert stored_version["pdf_content_checksum"] == hashlib.sha256(pdf_content).hexdigest()
        assert stored_version["pdf_filename"].endswith(".pdf")
        assert result["cv_generation_debug_records"][0]["status"] == "accepted"
        assert result["cv_generation_debug_records"][0]["cv_generation_model"] == "cx/gpt-5.5"
        observation = result["cv_generation_debug_records"][0]["llm_runtime_observations"][0]
        assert observation["evidence"]["provenance"]["provider"] == "openai"
        assert result["cv_generation_debug_records"][0]["cv_generation_trace"]["trace_status"] == "completed"
        assert result["cv_generation_debug_records"][0]["markdown_final"].startswith("# Test Candidate")
    else:
        mock_agentic_generation.assert_not_called()
        stored_version = mock_store_cv_version.call_args.args[0]
        expected_status = "generated" if workflow_outcome == "accepted" else "review_required"
        assert stored_version["cv_markdown"] == "# Workflow-native CV\n## Summary\nGrounded content\n"
        assert stored_version["cv_structured_json"] is None
        assert stored_version["generation_status"] == expected_status
        if retained_artifact:
            assert stored_version["cv_generation_reuse_status"] == "retained_prior_artifact"
            failure = json.loads(stored_version["quality_warnings_json"])["last_attempt_failure"]
            assert failure == {"status": "generation_failed", "code": "proof_packet_too_large",
                               "facts": {"prompt_id": "cv_workflow.compose.v3", "prompt_bytes": 700000, "limit_bytes": 655360}}
            assert result["cv_generation_debug_records"][0]["last_attempt_failure"] == failure
            assert "Regeneration failed (proof_packet_too_large); previous CV retained." in json.loads(stored_version["quality_warnings_json"])["warnings"]
        assert result["cv_generation_debug_records"][0]["status"] == (
            "accepted" if workflow_outcome == "accepted" else expected_status
        )
        assert result["cv_generation_debug_records"][0]["markdown_final"] == stored_version["cv_markdown"]
        assert result["cv_generation_debug_records"][0]["job_url"] == ranked_job["job_url"]
        if workflow_outcome == "review_required":
            assert result["cv_generation_debug_records"][0]["review_required_reason_code"] == "validator_review_required"
            assert stored_version["review_state"] == "manual_required"
            assert stored_version["pdf_status"] == "pending"
        else:
            assert stored_version["pdf_status"] == "failed"
            assert stored_version["submission_clearance"] == ("blocked" if required_note else "eligible")
            assert stored_version["review_state"] == ("manual_required" if required_note else "approved")
        quality = json.loads(stored_version["quality_warnings_json"])
        assert routine_note in quality["application_informational_warnings"]
        assert (material_note in quality["application_requirements"]) is required_note
        assert routine_note in quality["warnings"]
    mock_generate_cv.assert_not_called()
    stage_artifacts = result["stage_transition_artifacts"]["stages"]
    if workflow_mode == "production":
        assert "cv_analysis" not in stage_artifacts
    else:
        assert "late_stage_mode" not in stage_artifacts["cv_analysis"]
    assert "late_stage_mode" not in stage_artifacts["cv_generation"]
    if workflow_mode != "production":
        assert stage_artifacts["cv_analysis"]["llm_runtime_summary"]["calls_total"] == 0
    assert stage_artifacts["cv_generation"]["llm_runtime_summary"]["calls_total"] == (1 if incumbent_selected else 0)
    if incumbent_selected:
        assert result["cv_generation_trace"]["trace_status"] == "completed"
        assert result["cv_generation_trace"]["trace_family"] == "stage_execution_trace"
        assert result["cv_generation_trace"]["step_id"] == "cv_generation"
        assert result["cv_generation_trace"]["records"][0]["attempts"][0]["provider_status"] == "accepted"
        assert stage_artifacts["cv_generation"]["decision_summary"]["cv_generation_model"] == "cx/gpt-5.5"
        assert stage_artifacts["cv_generation"]["decision_summary"]["cv_generation_provider"] == "openai"
    else:
        assert result["cv_generation_trace"]["trace_status"] == "partial"
    cv_generation_heartbeat_event = next(
        event for event in reporter.events if event[0] == "cv_generation_heartbeat"
    )
    assert cv_generation_heartbeat_event[3] is not None
    assert cv_generation_heartbeat_event[3]["pending_items"] == 1
    assert cv_generation_heartbeat_event[3]["cv_generation_concurrency_effective"] == 1
    cv_generation_started_event = next(event for event in reporter.events if event[0] == "layer4_cv_generation_started")
    assert cv_generation_started_event[3]["output_snapshot"]["configured_concurrency"] >= 1
    assert cv_generation_started_event[3]["output_snapshot"]["cv_generation_concurrency_effective"] >= 1
    assert "started_at" in cv_generation_started_event[3]["output_snapshot"]
    assert "worker_slot" in cv_generation_started_event[3]["output_snapshot"]
    cv_analysis_events = [event for event in reporter.events if event[0] == "layer4_cv_analysis_invoked"]
    if workflow_mode == "production":
        assert cv_analysis_events == []
    else:
        assert len(cv_analysis_events) == 1
        assert cv_analysis_events[0][3]["output_snapshot"]["ranked_jobs"] == 1
        assert cv_analysis_events[0][3]["output_snapshot"]["configured_concurrency"] == 1
        assert cv_analysis_events[0][3]["output_snapshot"]["cv_analysis_concurrency_effective"] == 1
    cv_generation_invoked_event = next(event for event in reporter.events if event[0] == "layer4_cv_generation_invoked")
    assert cv_generation_invoked_event[3]["provenance"]["cv_generation_model"] == (
        "cx/gpt-5.5" if incumbent_selected else "cx/gpt-5.4-mini"
    )
    assert cv_generation_invoked_event[3]["output_snapshot"]["configured_concurrency"] == 1
    assert cv_generation_invoked_event[3]["output_snapshot"]["cv_generation_concurrency_effective"] == 1
    cv_generation_result_event = next(event for event in reporter.events if event[0] == "layer4_cv_generation_result")
    assert cv_generation_result_event[3]["output_snapshot"]["cv_generation_concurrency_effective"] >= 1
    assert "started_at" in cv_generation_result_event[3]["output_snapshot"]
    assert "finished_at" in cv_generation_result_event[3]["output_snapshot"]


@patch("fitcv.pipeline.store_cv_version")
@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
@patch("fitcv.pipeline.store_final_ranking")
@patch("fitcv.pipeline.rank_jobs")
@patch("fitcv.pipeline.build_ranking_features")
@patch("fitcv.pipeline.run_ai_scoring")
@patch("fitcv.pipeline.run_vector_search")
@patch("fitcv.pipeline.embed_and_store_candidate")
@patch("fitcv.pipeline.embed_and_store_jobs")
@patch("fitcv.pipeline.store_filter_results")
@patch("fitcv.pipeline.apply_rule_filters")
@patch("fitcv.pipeline.load_candidate_profile")
@patch("fitcv.pipeline.load_profile_yaml")
@patch("fitcv.pipeline.load_structured_jobs")
@patch("fitcv.pipeline.load_run_structured_jobs")
@patch("fitcv.pipeline.enrich_batch")
@patch("fitcv.pipeline.load_raw_jobs")
@patch("fitcv.pipeline.normalize_batch")
@patch("fitcv.pipeline.parse_jobs_file")
@patch("fitcv.pipeline.load_config")
def test_run_pipeline_persists_review_required_when_agentic_gate_has_content(
    mock_config: MagicMock,
    mock_parse: MagicMock,
    mock_normalize: MagicMock,
    mock_load_raw_jobs: MagicMock,
    mock_enrich: MagicMock,
    mock_load_run_structured: MagicMock,
    mock_load_structured: MagicMock,
    mock_load_profile: MagicMock,
    mock_load_candidate_profile: MagicMock,
    mock_apply_rule_filters: MagicMock,
    mock_store_filter_results: MagicMock,
    mock_embed_jobs: MagicMock,
    mock_embed_candidate: MagicMock,
    mock_run_vector_search: MagicMock,
    mock_run_ai_scoring: MagicMock,
    mock_build_ranking_features: MagicMock,
    mock_rank_jobs: MagicMock,
    mock_store_final_ranking: MagicMock,
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
    mock_store_cv_version: MagicMock,
    tmp_path: Path,
    monkeypatch,
) -> None:
    set_backend_runtime(None)
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    job = _minimal_job()
    profile = _minimal_profile()
    config = _minimal_config()
    config["cv"]["agentic_late_stage"]["enabled"] = True
    mock_config.return_value = config
    mock_parse.return_value = [job]
    mock_normalize.return_value = [job]
    mock_enrich.return_value = [job]
    mock_load_run_structured.return_value = [job]
    mock_load_structured.return_value = [job]
    mock_load_profile.return_value = profile
    mock_apply_rule_filters.return_value = {"passed": [job["job_url"]], "rejected": []}
    ranked_job = {
        **job, "fit_label": "stretch", "fit_label_source": "reranker", "shortlist_origin": "vector_search",
        "raw_job_fingerprint": "review-job", "baseline_rank": 1, "baseline_fit": 0.7,
        "final_rank": 1, "score_status": "valid", "ranking_order_version": "order-v1",
        "ranking_policy_version": "policy-v1",
    }
    ranked_job["canonical_job_identity"] = _build_ranking_cv_handoff_for_analysis(
        ranked_job, profile, config
    )["canonical_job_identity"]
    mock_run_vector_search.return_value = {"production_rows": [{"job_url": job["job_url"], "vector_similarity": 0.9, "vector_rank": 1}]}
    mock_run_ai_scoring.return_value = [{"job_url": job["job_url"], "ai_score": 0.7, "fit_label": "stretch"}]
    mock_build_ranking_features.return_value = [ranked_job]
    mock_rank_jobs.return_value = [ranked_job]
    mock_run_all_validations.return_value = {"valid": True, "missing_sections": []}

    agentic_analysis_result = {
        "status": "ready_for_generation",
        "analysis_input_fingerprint": "agentic::fingerprint",
        "evidence_payload": [{"evidence_id": "exp-1", "evidence_type": "experience_entry"}],
        "evidence_used": [{"evidence_id": "exp-1"}],
        "evidence_selection_summary": {"selected_evidence_count": 1},
        "gap_summary": {"matched": ["SQL"], "missing": ["Python"]},
        "fit_classification": "stretch",
        "requirement_coverage": [{"requirement": "Python", "support_strength": "unsupported"}],
        "section_confidence_hints": {"experience": "low"},
        "do_not_claim": ["Python"],
        "error": None,
    }
    agentic_generation_result = {
        "status": "review_required",
        "fit_classification": "stretch",
        "analysis_input_summary": {"required_skills": ["SQL", "Python"]},
        "evidence_used": [{"evidence_id": "exp-1"}],
        "evidence_selection_summary": {"selected_evidence_count": 1},
        "gap_summary": {"matched": ["SQL"], "missing": ["Python"]},
        "structured_cv_initial": {"sections": {"summary": {"content": ["Grounded summary"]}}},
        "validation_initial": {"valid": True, "missing_sections": []},
        "validation": {"valid": True, "missing_sections": []},
        "review_required_reason_code": "low_confidence_sections",
        "validation_evidence_fingerprint": "validation::low-confidence",
        "outcome_reason": {
            "stage": "review",
            "code": "low_confidence_sections",
            "message": "Low confidence sections: experience",
        },
        "repair_attempt": {"performed": False, "missing_sections": []},
        "structured_cv_final": {"sections": {"header": {"name": "Test Candidate"}}},
        "markdown_final": "# Test Candidate\n## Summary\nGrounded summary",
        "error": None,
        "llm_runtime_observations": [_minimal_runtime_observation(model="cx/gpt-5.2")],
        "cv_generation_trace": _minimal_cv_generation_trace(),
    }

    pdf_path = tmp_path / "workflow-review.pdf"
    pdf_path.write_bytes(b"%PDF-1.7\nreview required\n")
    with patch("fitcv.pipeline.run_cv_workflow", return_value={
        "outcome": "review_required",
        "verdict": "REVIEW_REQUIRED",
        "cv_markdown": agentic_generation_result["markdown_final"],
        "check_errors": [],
        "pdf_status": "accepted",
        "render_acceptance": {"artifact_pdf_path": str(pdf_path), "render_status": "pass"},
        "warnings": ["Low confidence sections: experience"],
    }):
        result = run_pipeline("data/sample_jobs.json", config_path=".env.yaml", run_id="late-stage-agentic-review")

    assert result["cvs_generated"] == 1
    assert result["cv_generation_debug_records"][0]["status"] == "review_required"
    assert result["cv_generation_debug_records"][0]["error"] is None
    assert "Low confidence sections" in str(result["cv_generation_debug_records"][0]["quality_warnings"])
    mock_store_cv_version.assert_called_once()
    stored_version = mock_store_cv_version.call_args.args[0]
    assert stored_version["generation_status"] == "review_required"
    assert stored_version["review_state"] in {"stretch", "manual_required"}
    assert stored_version["submission_clearance"] == "blocked"


@patch("fitcv.pipeline.store_cv_version")
@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
@patch("fitcv.pipeline.store_final_ranking")
@patch("fitcv.pipeline.rank_jobs")
@patch("fitcv.pipeline.build_ranking_features")
@patch("fitcv.pipeline.run_ai_scoring")
@patch("fitcv.pipeline.run_vector_search")
@patch("fitcv.pipeline.embed_and_store_candidate")
@patch("fitcv.pipeline.embed_and_store_jobs")
@patch("fitcv.pipeline.store_filter_results")
@patch("fitcv.pipeline.apply_rule_filters")
@patch("fitcv.pipeline.load_candidate_profile")
@patch("fitcv.pipeline.load_profile_yaml")
@patch("fitcv.pipeline.load_structured_jobs")
@patch("fitcv.pipeline.load_run_structured_jobs")
@patch("fitcv.pipeline.enrich_batch")
@patch("fitcv.pipeline.load_raw_jobs")
@patch("fitcv.pipeline.normalize_batch")
@patch("fitcv.pipeline.parse_jobs_file")
@patch("fitcv.pipeline.load_config")
def test_run_pipeline_marks_review_required_from_markdown_quality_flags(
    mock_config: MagicMock,
    mock_parse: MagicMock,
    mock_normalize: MagicMock,
    mock_load_raw_jobs: MagicMock,
    mock_enrich: MagicMock,
    mock_load_run_structured: MagicMock,
    mock_load_structured: MagicMock,
    mock_load_profile: MagicMock,
    mock_load_candidate_profile: MagicMock,
    mock_apply_rule_filters: MagicMock,
    mock_store_filter_results: MagicMock,
    mock_embed_jobs: MagicMock,
    mock_embed_candidate: MagicMock,
    mock_run_vector_search: MagicMock,
    mock_run_ai_scoring: MagicMock,
    mock_build_ranking_features: MagicMock,
    mock_rank_jobs: MagicMock,
    mock_store_final_ranking: MagicMock,
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
    mock_store_cv_version: MagicMock,
    tmp_path: Path,
    monkeypatch,
) -> None:
    set_backend_runtime(None)
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    job = _minimal_job()
    profile = _minimal_profile()
    config = _minimal_config()
    config["cv"]["agentic_late_stage"]["enabled"] = True
    mock_config.return_value = config
    mock_parse.return_value = [job]
    mock_normalize.return_value = [job]
    mock_enrich.return_value = [job]
    mock_load_run_structured.return_value = [job]
    mock_load_structured.return_value = [job]
    mock_load_profile.return_value = profile
    mock_apply_rule_filters.return_value = {"passed": [job["job_url"]], "rejected": []}
    ranked_job = {
        **job, "fit_label": "stretch", "fit_label_source": "reranker", "shortlist_origin": "vector_search",
        "raw_job_fingerprint": "markdown-review-job", "baseline_rank": 1, "baseline_fit": 0.7,
        "final_rank": 1, "score_status": "valid", "ranking_order_version": "order-v1",
        "ranking_policy_version": "policy-v1",
    }
    ranked_job["canonical_job_identity"] = _build_ranking_cv_handoff_for_analysis(
        ranked_job, profile, config
    )["canonical_job_identity"]
    mock_run_vector_search.return_value = {"production_rows": [{"job_url": job["job_url"], "vector_similarity": 0.9, "vector_rank": 1}]}
    mock_run_ai_scoring.return_value = [{"job_url": job["job_url"], "ai_score": 0.7, "fit_label": "stretch"}]
    mock_build_ranking_features.return_value = [ranked_job]
    mock_rank_jobs.return_value = [ranked_job]
    mock_run_all_validations.return_value = {"valid": True, "missing_sections": []}

    agentic_analysis_result = {
        "status": "ready_for_generation",
        "analysis_input_fingerprint": "agentic::fingerprint",
        "evidence_payload": [{"evidence_id": "exp-1", "evidence_type": "experience_entry"}],
        "evidence_used": [{"evidence_id": "exp-1"}],
        "evidence_selection_summary": {"selected_evidence_count": 1},
        "gap_summary": {"matched": ["SQL"], "missing": ["Python"]},
        "fit_classification": "stretch",
        "requirement_coverage": [{"requirement": "Python", "support_strength": "supported"}],
        "section_confidence_hints": {"experience": "high"},
        "do_not_claim": [],
        "error": None,
    }
    agentic_generation_result = {
        "status": "review_required",
        "fit_classification": "stretch",
        "analysis_input_summary": {"required_skills": ["SQL", "Python"]},
        "evidence_used": [{"evidence_id": "exp-1"}],
        "evidence_selection_summary": {"selected_evidence_count": 1},
        "gap_summary": {"matched": ["SQL"], "missing": ["Python"]},
        "structured_cv_initial": {"sections": {"summary": {"content": ["Grounded summary"]}}},
        "validation_initial": {
            "valid": True,
            "missing_sections": [],
            "markdown_quality_review_flags": ["Experience section appears shallow (fewer than 2 bullets)."],
            "markdown_quality_blocking_issues": [],
        },
        "validation": {
            "valid": True,
            "missing_sections": [],
            "markdown_quality_review_flags": ["Experience section appears shallow (fewer than 2 bullets)."],
            "markdown_quality_blocking_issues": [],
        },
        "review_required_reason_code": "markdown_structure_violation",
        "validation_evidence_fingerprint": "validation::markdown-review",
        "outcome_reason": {
            "stage": "review",
            "code": "markdown_structure_violation",
            "message": "Markdown quality requires review: Experience section appears shallow (fewer than 2 bullets).",
        },
        "repair_attempt": {"performed": False, "missing_sections": []},
        "structured_cv_final": {"sections": {"header": {"name": "Test Candidate"}}},
        "markdown_final": "# Test Candidate\n## Summary\nGrounded summary",
        "error": None,
        "llm_runtime_observations": [_minimal_runtime_observation(model="cx/gpt-5.2")],
        "cv_generation_trace": _minimal_cv_generation_trace(),
    }

    with patch("fitcv.pipeline.run_cv_workflow", return_value={
        "outcome": "review_required",
        "verdict": "REVIEW_REQUIRED",
        "cv_markdown": agentic_generation_result["markdown_final"],
        "check_errors": [],
        "pdf_status": "not_started",
        "warnings": ["Experience section appears shallow (fewer than 2 bullets)."],
    }):
        result = run_pipeline("data/sample_jobs.json", config_path=".env.yaml", run_id="late-stage-agentic-markdown-review")

    assert result["cvs_generated"] == 1
    assert result["cv_generation_debug_records"][0]["status"] == "review_required"
    assert result["cv_generation_debug_records"][0]["error"] is None
    assert "Experience section appears shallow" in str(result["cv_generation_debug_records"][0]["quality_warnings"])
    mock_store_cv_version.assert_called_once()




@patch("fitcv.agentic_cv_generation.generate_cv")
def test_generate_from_analysis_direct_path_has_canonical_trace(
    mock_generate_cv: MagicMock,
) -> None:
    analysis_record = _minimal_analysis_record()
    profile = _minimal_profile()
    config = _minimal_config()
    config["cv"]["agentic_late_stage"]["enabled"] = True

    mock_generate_cv.return_value = {
        "structured_cv": _minimal_structured_cv(),
        "markdown": "# Test Candidate\n## Summary\nGrounded summary",
        "llm_runtime_evidence": _minimal_runtime_evidence(
            adapter="direct",
            runtime_path="fitcv_llm_direct",
            provider="openai_compatible",
            model="cx/gpt-5.4-mini",
        ),
    }

    result = generate_from_analysis(analysis_record, profile, config)

    assert result["status"] in {"accepted", "validation_failed", "review_required"}
    observation = result["llm_runtime_observations"][0]
    assert observation["evidence"]["provenance"]["adapter"] == "direct"
    assert observation["evidence"]["provenance"]["runtime_path"] == "fitcv_llm_direct"
    trace = result["cv_generation_trace"]
    assert result["trace_id"]
    assert trace["trace_id"] == result["trace_id"]
    assert trace["trace_status"] == "completed"
    assert trace["trace_family"] == "stage_execution_trace"
    assert trace["step_id"] == "cv_generation"
    assert trace["input_summary"]["attempt_count"] == len(trace["attempts"])
    assert trace["attempts"]
    assert all(attempt["provider_status"] == "accepted" for attempt in trace["attempts"])
    assert all(attempt["accepted_output_present"] is True for attempt in trace["attempts"])
    assert all(
        attempt["llm_runtime_evidence"]["provenance"]["adapter"] == "direct"
        for attempt in trace["attempts"]
    )
    assert trace["validation_summary"]["final_valid"] is (result["status"] == "accepted")
    efficiency = trace["efficiency_summary"]
    assert efficiency["schema_version"] == "accepted_cv_efficiency_v1"
    assert efficiency["status"] in {"accepted", "not_accepted"}
    assert efficiency["elapsed_ms"] >= 0
    assert efficiency["provider_call_count"] == len(trace["attempts"])
    assert efficiency["regeneration_count"] == max(len(trace["attempts"]) - 1, 0)
    assert efficiency["token_usage_status"] == "not_run"
    assert efficiency["human_action_count"] == "not_applicable"


@patch("fitcv.agentic_cv_generation.generate_cv")
def test_generate_from_analysis_keeps_profile_metadata_out_of_provider_payload(
    mock_generate_cv: MagicMock,
) -> None:
    analysis_record = _minimal_analysis_record()
    profile = _minimal_profile()
    profile.update({"candidate_profile_id": "candidate-1", "revision": 7})
    config = _minimal_config()
    mock_generate_cv.return_value = {
        "structured_cv": _minimal_structured_cv(),
        "markdown": "# Test Candidate\n## Experience\nBuilt grounded reporting workflows.\n## Skills\nSQL",
    }

    generate_from_analysis(analysis_record, profile, config)

    provider_profile = mock_generate_cv.call_args.args[3]
    assert provider_profile["name"] == "Test Candidate"
    assert provider_profile["experiences"] == profile["experiences"]
    assert "candidate_profile_id" not in provider_profile
    assert "revision" not in provider_profile
    assert profile["candidate_profile_id"] == "candidate-1"
    assert profile["revision"] == 7



def test_cv_generation_fingerprint_ignores_mode_labels_and_mutable_job_url() -> None:
    analysis_record = _minimal_analysis_record()
    analysis_record["analysis_input_fingerprint"] = "analysis::stable"
    config = _minimal_config()

    baseline = build_cv_generation_input_fingerprint(analysis_record, config)

    analysis_record["job_url"] = "https://example.com/moved"
    analysis_record["job_snapshot"]["job_url"] = "https://example.com/moved"
    config["cv"]["agentic_late_stage"]["enabled"] = True
    toggled = build_cv_generation_input_fingerprint(analysis_record, config)

    assert toggled == baseline

def test_cv_generation_fingerprint_tracks_presentation_contract_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    analysis_record = _minimal_analysis_record()
    config = _minimal_config()
    baseline = build_cv_generation_input_fingerprint(analysis_record, config)

    monkeypatch.setattr(generation_module, "_MYCVS_PRESENTATION_CONTRACT_VERSION", "mycvs_v1_presentation_next")
    revised = build_cv_generation_input_fingerprint(analysis_record, config)

    assert revised["fingerprint"] != baseline["fingerprint"]
    assert revised["payload"]["presentation_contract_version"] == "mycvs_v1_presentation_next"


@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
@patch(
    "fitcv.agentic_cv_generation.render_cv_native_acceptance",
    return_value={
        "renderer_status": "rendered",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": "fixture-render-proof",
    },
)
def test_generate_from_analysis_returns_complete_canonical_result(
    mock_render_cv_native_acceptance: MagicMock,
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
) -> None:
    analysis_record = _minimal_analysis_record()
    analysis_record["raw_job_fingerprint"] = "raw::job"
    analysis_record["analysis_input_fingerprint"] = "analysis::input"
    analysis_record["uncertainties"] = [
        {
            "uncertainty_id": "uncertainty-1",
            "resolution_key": "required_skill:sql",
            "affected_fact": "SQL",
            "question": "How many years of production SQL experience?",
            "recommended_disposition": "resolve_with_answer",
            "evidence_ids": [],
        }
    ]
    config = _minimal_config()
    mock_generate_cv.return_value = {
        "structured_cv": _minimal_structured_cv(),
        "markdown": "# Test Candidate\n## Experience\nBuilt grounded reporting workflows.\n## Skills\nSQL",
        "llm_runtime_evidence": _minimal_runtime_evidence(
            adapter="direct",
            runtime_path="fitcv_llm_direct",
            provider="openai_compatible",
            model="cx/gpt-5.4-mini",
        ),
    }
    mock_run_all_validations.return_value = {
        "valid": True,
        "missing_sections": [],
        "grounding_violations": [],
        "deterministic_grounding_violations": [],
        "semantic_grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "support_source_summary": {},
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": [],
    }

    result = generate_from_analysis(analysis_record, _minimal_profile(), config)

    assert result["status"] == "accepted"
    assert result["raw_job_fingerprint"] == "raw::job"
    assert result["analysis_input_fingerprint"] == "analysis::input"
    assert result["cv_generation_input_fingerprint"]
    assert result["cv_generation_input_components"]["schema_version"] == "cv_generation_input_fingerprint_v4"
    assert result["cv_generation_reuse_status"] == "fresh_compute"
    assert result["reuse_decision"]["decision"] == "fresh_compute"
    assert result["review_required_reason_code"] is None
    assert result["uncertainties"] == analysis_record["uncertainties"]
    assert result["validation_evidence_fingerprint"]
    observation = result["llm_runtime_observations"][0]
    provenance = observation["evidence"]["provenance"]
    assert provenance["routing_part"] == "cv_generation_structured_write"
    assert provenance["adapter"] == "direct"
    assert provenance["wire_api"]


@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
@patch(
    "fitcv.agentic_cv_generation.render_cv_native_acceptance",
    return_value={
        "renderer_status": "rendered",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": "fixture-render-proof",
    },
)
def test_generate_from_analysis_persists_review_required_as_quality_warning(
    mock_render_cv_native_acceptance: MagicMock,
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
) -> None:
    analysis_record = _minimal_analysis_record()
    analysis_record["analysis_input_fingerprint"] = "analysis::review"
    analysis_record["do_not_claim"] = ["Python"]
    analysis_record["requirement_coverage"] = [
        {"requirement": "Python", "support_strength": "unsupported"},
    ]
    mock_generate_cv.return_value = {
        "structured_cv": _minimal_structured_cv(),
        "markdown": "# Test Candidate\n## Experience\nBuilt grounded reporting workflows.\n## Skills\nSQL",
    }
    mock_run_all_validations.return_value = {
        "valid": True,
        "missing_sections": [],
        "grounding_violations": [],
        "deterministic_grounding_violations": [],
        "semantic_grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "support_source_summary": {},
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": [],
    }

    result = generate_from_analysis(analysis_record, _minimal_profile(), _minimal_config())

    assert result["status"] == "review_required"
    assert result["review_required_reason_code"] == "unsupported_requirement_gap"
    assert result["outcome_reason"] is None
    assert result["error"] is None
    assert result["quality_warnings"] == ["Unsupported requirements require review: Python"]
    assert result["structured_cv_final"] is not None
    assert result["markdown_final"]
    assert result["validation_evidence_fingerprint"]



@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
def test_pdf_converter_failure_is_optional_and_preserves_markdown(
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
) -> None:
    analysis_record = _minimal_analysis_record()
    config = _minimal_config()
    config["cv"]["final_artifact_acceptance"] = {"enabled": True}
    markdown = "# Test Candidate\n## Experience\n- Built grounded reporting workflows.\n- Improved reliability."
    mock_generate_cv.return_value = {
        "structured_cv": _minimal_structured_cv(),
        "markdown": markdown,
    }
    mock_run_all_validations.return_value = {
        "valid": True,
        "missing_sections": [],
        "grounding_violations": [],
        "deterministic_grounding_violations": [],
        "semantic_grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "support_source_summary": {},
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": [],
    }

    with patch(
        "fitcv.agentic_cv_generation.render_cv_native_acceptance",
        side_effect=RuntimeError("converter unavailable"),
    ):
        result = generate_from_analysis(analysis_record, _minimal_profile(), config)

    assert result["status"] == "accepted"
    assert result["pdf_status"] == "failed"
    assert result["error"] is None
    assert result["structured_cv_final"] is not None
    assert result["markdown_final"] == markdown
    assert result["final_artifact_acceptance"]["status"] == "failed"


@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
def test_render_unavailable_is_optional_pdf_failure_and_preserves_markdown(
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
) -> None:
    analysis_record = _minimal_analysis_record()
    config = _minimal_config()
    config["cv"]["final_artifact_acceptance"] = {"enabled": True}
    markdown = "# Test Candidate\n## Experience\n- Built grounded reporting workflows."
    mock_generate_cv.return_value = {
        "structured_cv": _minimal_structured_cv(),
        "markdown": markdown,
    }
    mock_run_all_validations.return_value = {
        "valid": True,
        "missing_sections": [],
        "grounding_violations": [],
        "deterministic_grounding_violations": [],
        "semantic_grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "support_source_summary": {},
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": [],
    }

    with patch(
        "fitcv.agentic_cv_generation.render_cv_native_acceptance",
        return_value={
            "render_status": "render_unavailable",
            "renderer_status": "render_unavailable",
            "page_fit_status": "unresolved",
            "error_code": "pdf_render_unavailable",
        },
    ):
        result = generate_from_analysis(analysis_record, _minimal_profile(), config)

    assert result["status"] == "accepted"
    assert result["pdf_status"] == "failed"
    assert result["error"] is None
    assert result["structured_cv_final"] is not None
    assert result["markdown_final"] == markdown


def test_review_required_with_invalid_content_is_not_persistable_even_with_valid_pdf() -> None:
    result = {
        "status": "review_required",
        "structured_cv_final": _minimal_structured_cv(),
        "markdown_final": "# Test Candidate\n## Experience\nGrounded work.",
        "validation": {
            "valid": False,
            "missing_sections": ["Education"],
            "grounding_violations": ["unsupported claim"],
            "deterministic_grounding_violations": [],
            "semantic_grounding_violations": [],
            "skill_violations": ["unsupported_skill"],
            "markdown_quality_blocking_issues": [],
        },
    }
    pdf_content, render_acceptance = _valid_pdf_render_proof(result["markdown_final"])
    result["render_acceptance"] = render_acceptance

    assert _is_persistable_cv_generation_result(result, pdf_content=pdf_content) is False
    assert _is_persistable_cv_generation_result(result, pdf_content=b"not-a-pdf") is False
    result["render_acceptance"]["artifact_checksum"] = "c" * 64
    assert _is_persistable_cv_generation_result(result, pdf_content=pdf_content) is False


def test_pdf_failed_with_retained_valid_content_is_persistable() -> None:
    result = {
        "status": "pdf_failed",
        "structured_cv_final": _minimal_structured_cv(),
        "markdown_final": "# Test Candidate\n## Experience\nGrounded work.",
        "validation": {
            "valid": True,
            "missing_sections": [],
            "grounding_violations": [],
            "deterministic_grounding_violations": [],
            "semantic_grounding_violations": [],
            "skill_violations": [],
            "markdown_quality_blocking_issues": [],
        },
    }

    assert _is_persistable_cv_generation_result(result) is True
    result["validation"]["grounding_violations"] = ["unsupported claim"]
    assert _is_persistable_cv_generation_result(result) is True
    result["markdown_final"] = ""
    assert _is_persistable_cv_generation_result(result) is False


def test_pdf_failed_review_required_invalid_content_is_not_persistable_without_pdf() -> None:
    result = {
        "status": "pdf_failed",
        "structured_cv_final": {**_minimal_structured_cv(), "artifact_review": {"required": True}},
        "markdown_final": "> **REVIEW REQUIRED - NOT APPROVED FOR SUBMISSION**\n# Test Candidate",
        "validation": {
            "valid": False,
            "missing_sections": ["Education"],
            "grounding_violations": ["unsupported claim"],
        },
    }

    assert _is_persistable_cv_generation_result(result) is False


@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
@patch(
    "fitcv.agentic_cv_generation.render_cv_native_acceptance",
    return_value={
        "renderer_status": "rendered",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": "fixture-render-proof",
    },
)
def test_generate_from_analysis_reuses_exact_canonical_result(
    mock_render_cv_native_acceptance: MagicMock,
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
    tmp_path: Path,
) -> None:
    analysis_record = _minimal_analysis_record()
    analysis_record["analysis_input_fingerprint"] = "analysis::reuse"
    config = _minimal_config()
    config["cv"]["final_artifact_acceptance"] = {"enabled": True}
    markdown = "# Test Candidate\n## Experience\nBuilt grounded reporting workflows.\n## Skills\nSQL"
    pdf_bytes = b"%PDF-1.7\nfixture\n"
    pdf_path = tmp_path / "fresh.pdf"
    pdf_path.write_bytes(pdf_bytes)
    validation = {
        "valid": True,
        "missing_sections": [],
        "grounding_violations": [],
        "deterministic_grounding_violations": [],
        "semantic_grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "support_source_summary": {},
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": [],
    }
    mock_run_all_validations.return_value = validation
    mock_generate_cv.return_value = {
        "structured_cv": _minimal_structured_cv(),
        "markdown": markdown,
    }
    mock_render_cv_native_acceptance.return_value = {
        "render_status": "pass",
        "renderer_status": "rendered",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
        "artifact_pdf_path": str(pdf_path),
        "content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "template_sha256": generation_module._template_sha256(config),
        "render_config_fingerprint": generation_module._render_config_fingerprint(config),
        **generation_module.build_render_proof_identity(_minimal_structured_cv(), config),
        "native_page_geometry": "A4",
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
    }

    fresh = generate_from_analysis(analysis_record, _minimal_profile(), config)
    mock_generate_cv.reset_mock()
    mock_render_cv_native_acceptance.reset_mock()
    reused = generate_from_analysis(
        analysis_record,
        _minimal_profile(),
        config,
        reusable_record={**fresh, "version_id": "cv-version-1"},
    )

    mock_generate_cv.assert_not_called()
    mock_render_cv_native_acceptance.assert_not_called()
    assert reused["status"] == "accepted"
    assert reused["cv_generation_reuse_status"] == "reused_exact_match"
    assert reused["reused_cv_version_id"] == "cv-version-1"
    assert reused["structured_cv_final"] == fresh["structured_cv_final"]
    assert reused["markdown_final"] == fresh["markdown_final"]


def test_persistence_failure_transition_preserves_accepted_artifacts() -> None:
    accepted = {
        "status": "accepted",
        "structured_cv_final": _minimal_structured_cv(),
        "markdown_final": "# Test Candidate",
        "validation": {"valid": True},
        "validation_evidence_fingerprint": "validation::accepted",
    }

    failed = transition_cv_generation_persistence_failed(
        accepted,
        message="BigQuery insert failed",
    )

    assert failed["status"] == "persistence_failed"
    assert failed["structured_cv_final"] == accepted["structured_cv_final"]
    assert failed["markdown_final"] == accepted["markdown_final"]
    assert failed["validation"] == accepted["validation"]
    assert failed["error"]["stage"] == "persistence"
    assert failed["error"]["code"] == "persistence_failed"
    assert failed["error"]["diagnostic_code"] == "persistence_failed"
    assert failed["error"]["facts"]["detail_length"] == len("BigQuery insert failed")
    assert "BigQuery insert failed" not in json.dumps(failed["error"])



def test_live_trace_debug_env_keys_use_repo_native_vocabulary() -> None:
    assert _LIVE_TRACE_DEBUG_ENV_KEYS == (
        "FITCV_LLM_DEBUG_LIVE",
        "FITCV_LLM_DEBUG_LIVE_DUMP_PATH",
    )





def test_agentic_cv_generation_exposes_no_external_langgraph_runtime() -> None:
    from fitcv import agentic_cv_generation

    assert not hasattr(agentic_cv_generation, "_discover_fitcv_langgraph_repo_root")
    assert not hasattr(agentic_cv_generation, "_build_fitcv_langgraph_env_values")
    assert not hasattr(agentic_cv_generation, "_live_runtime_provenance_or_none")
    assert not hasattr(agentic_cv_generation, "_langgraph_runtime_adapter")
    assert not hasattr(agentic_cv_generation, "_generate_cv_with_live_provider")


def test_unknown_ranking_score_blocks_analysis_with_stable_reason() -> None:
    from fitcv.agentic_cv_analysis import analyze_ranked_job, resolve_ranked_job_fit

    job = {**_minimal_job(), "ai_score": None, "score_status": "unscored", "failure_code": "timeout"}
    config = _minimal_config()
    assert resolve_ranked_job_fit(job, config) is None
    record = analyze_ranked_job(job, _minimal_profile(), config)
    assert record["fit_classification"] is None
    assert record["outcome_reason"]["stage"] == "ranking"
    assert "ranking_unavailable" in record["outcome_reason"]["message"]


@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
@patch(
    "fitcv.agentic_cv_generation.render_cv_native_acceptance",
    return_value={
        "renderer_status": "rendered",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": "fixture-render-proof",
    },
)
def test_reuse_with_missing_render_proof_rerenders_without_provider_call(
    mock_render_cv_native_acceptance: MagicMock,
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
) -> None:
    analysis_record = _minimal_analysis_record()
    config = _minimal_config()
    validation = {
        "valid": True, "missing_sections": [], "grounding_violations": [],
        "deterministic_grounding_violations": [], "semantic_grounding_violations": [],
        "skill_violations": [], "warnings": [], "support_source_summary": {},
        "markdown_quality_blocking_issues": [], "markdown_quality_review_flags": [],
    }
    mock_run_all_validations.return_value = validation
    mock_generate_cv.return_value = {
        "structured_cv": _minimal_structured_cv(),
        "markdown": "# Test Candidate\n## Experience\nBuilt grounded reporting workflows.\n## Skills\nSQL",
    }
    fresh = generate_from_analysis(analysis_record, _minimal_profile(), config)
    mock_generate_cv.reset_mock()
    mock_render_cv_native_acceptance.reset_mock()

    reused = generate_from_analysis(
        analysis_record,
        _minimal_profile(),
        config,
        reusable_record={
            **fresh,
            "render_acceptance": None,
            "page_fit_status": None,
            "version_id": "cv-version-stale-proof",
        },
    )

    mock_generate_cv.assert_not_called()
    mock_render_cv_native_acceptance.assert_called_once()
    render_input = mock_render_cv_native_acceptance.call_args.args[0]
    assert isinstance(render_input, dict)
    assert render_input["composition_plan"]["schema_version"] == "cv_content_plan_v1"
    assert reused["status"] == "accepted"


@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
@patch(
    "fitcv.agentic_cv_generation.render_cv_native_acceptance",
    return_value={},
)
def test_reuse_with_failed_rerender_preserves_markdown_success_without_provider_call(
    mock_render_cv_native_acceptance: MagicMock,
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
    tmp_path: Path,
) -> None:
    analysis_record = _minimal_analysis_record()
    config = _minimal_config()
    config["cv"]["final_artifact_acceptance"] = {"enabled": True}
    mock_run_all_validations.return_value = {
        "valid": True,
        "missing_sections": [],
        "grounding_violations": [],
        "deterministic_grounding_violations": [],
        "semantic_grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "support_source_summary": {},
        "markdown_quality_blocking_issues": [],
        "markdown_quality_review_flags": [],
    }
    mock_generate_cv.return_value = {
        "structured_cv": _minimal_structured_cv(),
        "markdown": "# Test Candidate\n## Experience\nBuilt grounded reporting workflows.\n## Skills\nSQL",
    }
    markdown = mock_generate_cv.return_value["markdown"]
    pdf_bytes = b"%PDF-1.7\nfixture\n"
    pdf_path = tmp_path / "fresh.pdf"
    pdf_path.write_bytes(pdf_bytes)
    mock_render_cv_native_acceptance.return_value = {
        "render_status": "pass",
        "renderer_status": "rendered",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
        "artifact_pdf_path": str(pdf_path),
        "content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "template_sha256": generation_module._template_sha256(config),
        "render_config_fingerprint": generation_module._render_config_fingerprint(config),
        **generation_module.build_render_proof_identity(_minimal_structured_cv(), config),
        "native_page_geometry": "A4",
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
    }

    fresh = generate_from_analysis(analysis_record, _minimal_profile(), config)
    mock_generate_cv.reset_mock()
    mock_render_cv_native_acceptance.reset_mock()
    mock_render_cv_native_acceptance.return_value = {
        "render_status": "render_unavailable",
        "renderer_status": "render_unavailable",
        "page_count": None,
        "page_fit_status": "unresolved",
        "artifact_checksum": None,
        "content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "template_sha256": generation_module._template_sha256(config),
        "render_config_fingerprint": generation_module._render_config_fingerprint(config),
        **generation_module.build_render_proof_identity(_minimal_structured_cv(), config),
        "native_page_geometry": "A4",
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
    }
    reused = generate_from_analysis(
        analysis_record,
        _minimal_profile(),
        config,
        reusable_record={
            **fresh,
            "render_acceptance": None,
            "page_fit_status": None,
            "version_id": "cv-version-failed-rerender",
        },
    )

    mock_generate_cv.assert_not_called()
    mock_render_cv_native_acceptance.assert_called_once()
    assert reused["status"] == "accepted"
    assert reused["pdf_status"] == "failed"
    assert reused["structured_cv_final"] == _minimal_structured_cv()
    assert reused["markdown_final"] == markdown
    assert reused["late_stage_state"]["pdf_status"] == "failed"
    assert "pdf_artifact" not in reused["late_stage_state"]["submission_blockers"]
    assert reused["error"] is None


@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
@patch("fitcv.agentic_cv_generation.render_cv_native_acceptance")
@patch("fitcv.agentic_cv_generation.trim_structured_cv_for_page_fit")
def test_trimmed_content_is_revalidated_before_acceptance(
    mock_trim: MagicMock,
    mock_render: MagicMock,
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
) -> None:
    analysis_record = _minimal_analysis_record()
    config = _minimal_config()
    config["cv"]["final_artifact_acceptance"] = {"enabled": True}
    structured = _minimal_structured_cv()
    mock_generate_cv.return_value = {
        "structured_cv": structured,
        "markdown": "# Test Candidate\n## Experience\nGrounded work.",
    }
    valid = {
        "valid": True, "missing_sections": [], "grounding_violations": [],
        "deterministic_grounding_violations": [], "semantic_grounding_violations": [],
        "skill_violations": [], "warnings": [], "support_source_summary": {},
        "markdown_quality_blocking_issues": [], "markdown_quality_review_flags": [],
    }
    invalid = {**valid, "valid": False, "grounding_violations": ["removed_unique_claim"]}
    mock_run_all_validations.side_effect = [valid, invalid]
    mock_render.side_effect = [
        {
            "render_status": "pass",
            "renderer_status": "rendered",
            "page_count": 3,
            "page_fit_status": "fail",
            "artifact_checksum": "a" * 64,
            "content_sha256": hashlib.sha256(mock_generate_cv.return_value["markdown"].encode("utf-8")).hexdigest(),
            "template_sha256": generation_module._template_sha256(config),
            "render_config_fingerprint": generation_module._render_config_fingerprint(config),
            "renderer_contract_version": "fitcv_native_render_v1",
        },
        {
            "render_status": "pass",
            "renderer_status": "rendered",
            "page_count": 1,
            "page_fit_status": "pass",
            "artifact_checksum": "b" * 64,
            "content_sha256": "c" * 64,
            "template_sha256": generation_module._template_sha256(config),
            "render_config_fingerprint": generation_module._render_config_fingerprint(config),
            "renderer_contract_version": "fitcv_native_render_v1",
        },
    ]
    trimmed = deepcopy(structured)
    trimmed["sections"]["summary"]["text"] = "Trimmed grounded summary"
    mock_trim.return_value = trimmed

    result = generate_from_analysis(analysis_record, _minimal_profile(), config)

    assert result["status"] == "accepted"
    assert result["pdf_status"] == "failed"
    assert mock_run_all_validations.call_count == 2
    assert result["render_acceptance"]["artifact_checksum"] == "a" * 64
    assert result["structured_cv_final"] == structured
    assert result["markdown_final"] == "# Test Candidate\n## Experience\nGrounded work."
    assert result["late_stage_state"]["pdf_status"] == "failed"
    assert "pdf_artifact" not in result["late_stage_state"]["submission_blockers"]



def test_artifact_capture_failure_is_best_effort_and_typed(tmp_path: Path) -> None:
    blocked_dir = tmp_path / "not-a-directory"
    blocked_dir.write_text("blocked", encoding="utf-8")
    database_path = tmp_path / "fitcv.sqlite3"
    sqlite_store.initialize_control_plane_database(
        database_path, tmp_path / "missing-profile.yaml"
    )
    capture = generation_module._build_cv_artifact_capture(
        blocked_dir,
        {"run_id": "run-1", "run_job_id": "job-1", "database_path": database_path},
    )

    record = capture({"attempt_kind": "initial", "markdown": "# Candidate\n"})

    assert record is not None
    assert record["artifact_status"] == "unavailable"
    assert any(item["code"] == "persistence_failed" for item in record["diagnostics"])
    assert record["parent_artifact_id"] is None
    assert sqlite_store.list_cv_generation_artifacts(
        run_id="run-1", run_job_id="job-1", database_path=database_path
    )[0]["artifact_path"] is None


@patch("fitcv_cp.sqlite_store.insert_cv_generation_artifact", side_effect=RuntimeError("database unavailable"))
def test_metadata_failure_does_not_publish_dangling_pdf_parent(
    mock_insert: MagicMock,
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    sqlite_store.initialize_control_plane_database(
        database_path, tmp_path / "missing-profile.yaml"
    )
    capture = generation_module._build_cv_artifact_capture(
        tmp_path / "artifacts",
        {"run_id": "run-1", "run_job_id": "job-1", "database_path": database_path},
    )
    markdown = capture({"attempt_kind": "initial", "markdown": "# Candidate\n"})
    pdf_path = tmp_path / "render.pdf"
    pdf_path.write_bytes(b"%PDF-1.7\n")
    pdf = capture({"artifact_type": "pdf", "artifact_path": str(pdf_path), "render": {"render_status": "fail"}})

    assert mock_insert.called
    assert markdown["artifact_path"] is not None
    assert markdown["artifact_id"] not in {pdf["parent_artifact_id"], (pdf["render"] or {}).get("source_markdown_artifact_id")}


def test_pdf_capture_uses_explicit_markdown_lineage(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    sqlite_store.initialize_control_plane_database(
        database_path, tmp_path / "missing-profile.yaml"
    )
    artifact_dir = tmp_path / "artifacts"
    capture = generation_module._build_cv_artifact_capture(
        artifact_dir,
        {"run_id": "run-1", "run_job_id": "job-1", "database_path": database_path},
    )
    markdown = capture({"attempt_id": "attempt-1", "attempt_kind": "initial", "markdown": "# Candidate\n", "validation": {"valid": True}})
    pdf_path = artifact_dir / "render.pdf"
    pdf_path.write_bytes(b"%PDF-1.7\n")

    capture({
        "artifact_type": "pdf",
        "attempt_id": markdown["attempt_id"],
        "attempt_number": markdown["attempt_number"],
        "attempt_kind": "initial",
        "parent_artifact_id": markdown["artifact_id"],
        "source_markdown_artifact_id": markdown["artifact_id"],
        "source_markdown_checksum": markdown["content_checksum"],
        "artifact_path": str(pdf_path),
        "render": {
            "render_status": "fail",
            "source_markdown_artifact_id": markdown["artifact_id"],
            "source_markdown_checksum": markdown["content_checksum"],
        },
    })

    records = sqlite_store.list_cv_generation_artifacts(
        run_id="run-1", run_job_id="job-1", database_path=database_path
    )
    pdf = next(item for item in records if item["artifact_type"] == "pdf")
    assert pdf["attempt_kind"] == "initial"
    assert pdf["parent_artifact_id"] == markdown["artifact_id"]
    assert pdf["render"]["source_markdown_artifact_id"] == markdown["artifact_id"]
    assert pdf["render"]["source_markdown_checksum"] == markdown["content_checksum"]


def test_repeated_execution_scopes_attempt_identity(tmp_path: Path) -> None:
    database_path = tmp_path / "fitcv.sqlite3"
    sqlite_store.initialize_control_plane_database(
        database_path, tmp_path / "missing-profile.yaml"
    )
    artifact_dir = tmp_path / "artifacts"
    first = generation_module._build_cv_artifact_capture(
        artifact_dir,
        {"execution_id": "exec-1", "run_id": "run-1", "run_job_id": "job-1", "database_path": database_path},
    )
    second = generation_module._build_cv_artifact_capture(
        artifact_dir,
        {"execution_id": "exec-2", "run_id": "run-1", "run_job_id": "job-1", "database_path": database_path},
    )
    first_record = first({"attempt_number": 1, "attempt_kind": "initial", "markdown": "# One\n"})
    second_record = second({"attempt_number": 1, "attempt_kind": "initial", "markdown": "# Two\n"})

    assert first_record["attempt_id"] != second_record["attempt_id"]
    assert first_record["artifact_id"] != second_record["artifact_id"]
    assert Path(first_record["artifact_path"]).read_text(encoding="utf-8") == "# One\n"
    assert Path(second_record["artifact_path"]).read_text(encoding="utf-8") == "# Two\n"


@patch("fitcv.agentic_cv_generation.run_all_validations", side_effect=RuntimeError("validator unavailable"))
def test_reuse_validation_exception_falls_back_to_fresh_generation(
    mock_run_all_validations: MagicMock,
) -> None:
    config = _minimal_config()
    reusable = {
        "status": "accepted",
        "cv_generation_input_fingerprint": generation_module.build_cv_generation_input_fingerprint(
            _minimal_analysis_record(), config
        )["fingerprint"],
        "structured_cv_final": _minimal_structured_cv(),
        "markdown_final": "# Reused\n",
    }
    with patch("fitcv.agentic_cv_generation.generate_cv", return_value={
        "structured_cv": _minimal_structured_cv(),
        "markdown": "# Fresh\n",
    }) as mock_generate:
        result = generate_from_analysis(_minimal_analysis_record(), _minimal_profile(), config, reusable_record=reusable)

    assert mock_run_all_validations.called
    assert mock_generate.called
    assert result["cv_generation_reuse_status"] == "fresh_compute"


def test_shallow_section_repair_targets_skips_sparse_and_overview_records_in_composition_mode() -> None:
    structured_cv = _minimal_structured_cv()
    structured_cv["composition_plan"] = {
        "schema_version": "cv_content_plan_v1",
        "records_selected_for_render": {
            "experience": [{"id": "exp-sparse", "role": "Intern", "company": "ACME"}],
            "projects": [{"id": "proj-1", "name": "FitCV", "overview": "Built CV pipeline."}],
        },
    }
    structured_cv["sections"]["experience"] = [
        {"canonical_record_id": "exp-sparse", "role": "Intern", "company": "ACME", "bullets": []}
    ]
    structured_cv["sections"]["projects"] = [
        {"canonical_record_id": "proj-1", "name": "FitCV", "context": "Pipeline", "overview": "Built CV pipeline.", "bullets": []}
    ]

    assert _shallow_section_repair_targets(structured_cv) == []


def test_backfill_required_sections_respects_explicit_empty_selection_in_composition_plan() -> None:
    profile = _minimal_profile()
    profile["projects"] = [{"id": "proj-1", "name": "FitCV", "highlights": ["Built pipeline."]}]
    structured = _minimal_structured_cv()
    structured["composition_plan"] = {
        "schema_version": "cv_content_plan_v1",
        "records_selected_for_render": {"experience": [], "projects": []},
    }
    structured["sections"]["experience"] = []
    structured["sections"]["projects"] = []

    repaired, repaired_keys = _backfill_required_sections_from_profile(
        structured_cv=structured,
        profile=profile,
        missing_sections=["Experience", "Projects"],
    )

    assert repaired is not None
    assert "experience" not in repaired_keys
    assert "projects" not in repaired_keys
    assert repaired["sections"]["experience"] == []
    assert repaired["sections"]["projects"] == []


def test_workflow_adapter_persists_not_validated_and_review_required_with_independent_pdf_outcomes() -> None:
    from fitcv.pipeline import _adapt_cv_workflow_result

    markdown = "# Candidate\n\n## Summary\nGrounded draft.\n"
    pdf_bytes, render_proof = _valid_pdf_render_proof(markdown)

    not_validated_with_pdf = _adapt_cv_workflow_result(
        {
            "outcome": "not_validated",
            "cv_markdown": markdown,
            "check_errors": [],
            "pdf_status": "accepted",
            "render_acceptance": render_proof,
            "error": "validator:retry_exhausted",
        },
        fit_classification="strong",
    )
    assert not_validated_with_pdf["status"] == "not_validated"
    assert not_validated_with_pdf["pdf_status"] == "accepted"
    assert _is_persistable_cv_generation_result(not_validated_with_pdf, pdf_content=pdf_bytes) is True

    not_validated_pdf_failed = _adapt_cv_workflow_result(
        {
            "outcome": "not_validated",
            "cv_markdown": markdown,
            "check_errors": [],
            "pdf_status": "failed",
            "render_acceptance": {"render_status": "render_failed"},
            "error": "validator:retry_exhausted",
        },
        fit_classification="strong",
    )
    assert not_validated_pdf_failed["status"] == "not_validated"
    assert not_validated_pdf_failed["pdf_status"] == "failed"
    assert not_validated_pdf_failed["markdown_final"] == markdown
    assert _is_persistable_cv_generation_result(not_validated_pdf_failed, pdf_content=None) is True

    review_required_pdf_failed = _adapt_cv_workflow_result(
        {
            "outcome": "review_required",
            "verdict": "REVIEW_REQUIRED",
            "cv_markdown": markdown,
            "check_errors": [],
            "pdf_status": "failed",
            "render_acceptance": {"render_status": "render_failed"},
        },
        fit_classification="strong",
    )
    assert review_required_pdf_failed["status"] == "review_required"
    assert review_required_pdf_failed["pdf_status"] == "failed"
    assert _is_persistable_cv_generation_result(review_required_pdf_failed, pdf_content=None) is True

    accepted_markdown_pdf_failed = _adapt_cv_workflow_result(
        {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": markdown,
            "check_errors": [],
            "pdf_status": "failed",
            "render_acceptance": {"render_status": "render_failed"},
        },
        fit_classification="strong",
    )
    assert accepted_markdown_pdf_failed["status"] == "accepted"
    assert accepted_markdown_pdf_failed["pdf_status"] == "failed"
    assert accepted_markdown_pdf_failed["markdown_final"] == markdown
    assert _is_persistable_cv_generation_result(accepted_markdown_pdf_failed, pdf_content=None) is True


@patch("fitcv.pipeline.store_cv_version")
@patch("fitcv.agentic_cv_generation.run_all_validations")
@patch("fitcv.agentic_cv_generation.generate_cv")
@patch("fitcv.pipeline.store_final_ranking")
@patch("fitcv.pipeline.rank_jobs")
@patch("fitcv.pipeline.build_ranking_features")
@patch("fitcv.pipeline.run_ai_scoring")
@patch("fitcv.pipeline.run_vector_search")
@patch("fitcv.pipeline.embed_and_store_candidate")
@patch("fitcv.pipeline.embed_and_store_jobs")
@patch("fitcv.pipeline.store_filter_results")
@patch("fitcv.pipeline.apply_rule_filters")
@patch("fitcv.pipeline.load_candidate_profile")
@patch("fitcv.pipeline.load_profile_yaml")
@patch("fitcv.pipeline.load_structured_jobs")
@patch("fitcv.pipeline.load_run_structured_jobs")
@patch("fitcv.pipeline.enrich_batch")
@patch("fitcv.pipeline.load_raw_jobs")
@patch("fitcv.pipeline.normalize_batch")
@patch("fitcv.pipeline.parse_jobs_file")
@patch("fitcv.pipeline.load_config")
def test_normal_pipeline_preserves_ranking_top_n_to_researcher_composer_validator_sequence(
    mock_config: MagicMock,
    mock_parse: MagicMock,
    mock_normalize: MagicMock,
    mock_load_raw_jobs: MagicMock,
    mock_enrich: MagicMock,
    mock_load_run_structured: MagicMock,
    mock_load_structured: MagicMock,
    mock_load_profile: MagicMock,
    mock_load_candidate_profile: MagicMock,
    mock_apply_rule_filters: MagicMock,
    mock_store_filter_results: MagicMock,
    mock_embed_jobs: MagicMock,
    mock_embed_candidate: MagicMock,
    mock_run_vector_search: MagicMock,
    mock_run_ai_scoring: MagicMock,
    mock_build_ranking_features: MagicMock,
    mock_rank_jobs: MagicMock,
    mock_store_final_ranking: MagicMock,
    mock_generate_cv: MagicMock,
    mock_run_all_validations: MagicMock,
    mock_store_cv_version: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 3.3: normal generation passes Ranking final Top N -> Researcher -> Composer -> independent Validator."""
    import datetime
    import shutil
    import sqlite3

    shutil.copytree(Path.cwd() / "config", tmp_path / "config")
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path)
    run_id = "task33-sequence-run"

    class _Reporter:
        def __init__(self) -> None:
            self.events: list[tuple[str, str, str, dict | None]] = []

        def emit(self, stage: str, level: str, message: str, payload: dict | None = None) -> None:
            self.events.append((stage, level, message, payload))

    base_job = _minimal_job()
    job_1 = {
        **base_job,
        "job_id": "job-top-1",
        "job_url": "https://example.com/jobs/top-1",
        "title": "Senior Platform Engineer",
        "description": "Build reliable distributed systems in Python and SQL.",
    }
    job_2 = {
        **base_job,
        "job_id": "job-top-2",
        "job_url": "https://example.com/jobs/top-2",
        "title": "Staff Data Engineer",
        "description": "Design data pipelines with Python and Postgres.",
    }
    job_3 = {
        **base_job,
        "job_id": "job-excluded-3",
        "job_url": "https://example.com/jobs/excluded-3",
        "title": "Junior Support Engineer",
        "description": "Handle tier-1 support tickets.",
    }
    profile = _minimal_profile()
    config = _minimal_config()
    config["pipeline"]["final_top_n"] = 2
    config["cv"]["agentic_late_stage"]["enabled"] = True
    config["cv"]["renderer"] = {"strategy": "mycvs_v1"}
    config["cv"]["workflow"] = {"max_rounds": 2}
    config["stage_runtime"] = {"cv_generation": {"concurrency": 1}}

    ranked_top_n = []
    for rank, item in enumerate((job_1, job_2), start=1):
        ranked_item = {
            **item,
            "fit_label": "strong",
            "fit_label_source": "reranker",
            "shortlist_origin": "vector_search",
            "baseline_rank": rank,
            "baseline_fit": 0.9 - (rank * 0.05),
            "final_rank": rank,
            "score_status": "valid",
            "canonical_job_identity": item["job_url"],
        }
        ranked_item["canonical_job_identity"] = _build_ranking_cv_handoff_for_analysis(
            ranked_item, profile, config
        )["canonical_job_identity"]
        ranked_top_n.append(ranked_item)

    mock_config.return_value = config
    mock_parse.return_value = [job_1, job_2, job_3]
    mock_normalize.return_value = [job_1, job_2, job_3]
    mock_enrich.return_value = [job_1, job_2, job_3]
    mock_load_run_structured.return_value = [job_1, job_2, job_3]
    mock_load_structured.return_value = [job_1, job_2, job_3]
    mock_load_profile.return_value = profile
    mock_apply_rule_filters.return_value = {
        "passed": [job_1["job_url"], job_2["job_url"], job_3["job_url"]],
        "rejected": [],
    }
    mock_run_vector_search.return_value = {
        "production_rows": [
            {"job_url": item["job_url"], "vector_similarity": 0.9, "vector_rank": idx}
            for idx, item in enumerate((job_1, job_2, job_3), start=1)
        ]
    }
    mock_run_ai_scoring.return_value = [
        {"job_url": item["job_url"], "ai_score": 0.9 - (idx * 0.1), "fit_label": "strong"}
        for idx, item in enumerate((job_1, job_2, job_3), start=1)
    ]
    mock_build_ranking_features.return_value = [
        *ranked_top_n,
        {**job_3, "final_rank": 3, "fit_label": "skip", "score_status": "valid"},
    ]
    mock_rank_jobs.return_value = ranked_top_n
    mock_run_all_validations.return_value = {
        "valid": True,
        "missing_sections": [],
        "grounding_violations": [],
        "deterministic_grounding_violations": [],
        "semantic_grounding_violations": [],
        "skill_violations": [],
        "warnings": [],
        "support_source_summary": {},
    }

    agent_calls: list[dict[str, Any]] = []

    def _fake_invoke_agent(
        prompt_id: str,
        state: dict[str, Any],
        _config: dict[str, Any],
        *,
        structured: bool = False,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        job_id = str(state.get("job_id") or "")
        agent_calls.append(
            {
                "prompt_id": prompt_id,
                "job_id": job_id,
                "structured": structured,
                "has_job_description": bool(state.get("job_description")),
                "has_job_review": bool(state.get("job_review")),
                "has_cv_markdown": bool(state.get("cv_markdown")),
                "job_review": state.get("job_review"),
                "cv_markdown": state.get("cv_markdown"),
                "selected_evidence_count": len(state.get("selected_evidence") or []),
            }
        )
        if prompt_id == "cv_workflow.research.v1":
            return {"text": f"# Research Notes for {job_id}\n\nFocus on Python and SQL."}
        if prompt_id == "cv_workflow.compose.v3":
            return {
                "summary": f"Tailored for {job_id} with Python and SQL experience.",
                "experience": [
                    {
                        "source_ref": "experience-1",
                        "bullets": ["Built distributed systems using Python and SQL."],
                    }
                ],
                "skills": {"programming": ["Python", "SQL"]},
            }
        if prompt_id == "cv_workflow.validate.v2":
            return {
                "verdict": "PASS",
                "corrections": [],
                "warnings": [],
            }
        raise AssertionError(f"Unexpected prompt_id inserted into CV workflow: {prompt_id}")

    def _fake_render_pdf(
        markdown: str,
        _config: dict[str, Any],
        *,
        output_dir: str | Path | None = None,
        artifact_name: str = "cv",
        **_kwargs: Any,
    ) -> dict[str, Any]:
        target_dir = Path(output_dir or tmp_path).resolve()
        target_dir.mkdir(parents=True, exist_ok=True)
        pdf_path = target_dir / f"{artifact_name}.pdf"
        pdf_bytes = b"%PDF-1.7\ntask33-sequence-test\n"
        pdf_path.write_bytes(pdf_bytes)
        _, proof = _valid_pdf_render_proof(markdown)
        return {
            **proof,
            "artifact_pdf_path": str(pdf_path),
            "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
            "content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
            "template_sha256": "a" * 64,
            "render_config_fingerprint": "b" * 64,
            "renderer_contract_version": "fitcv_native_render_v1",
        }

    reporter = _Reporter()
    with patch(
        "fitcv.cv_workflow.runtime._invoke_agent",
        side_effect=_fake_invoke_agent,
    ), patch(
        "fitcv.cv_generator.render_cv_native_acceptance",
        side_effect=_fake_render_pdf,
    ), patch(
        "fitcv.pipeline.analyze_ranked_job",
        create=True,
    ) as mock_agentic_analysis:
        result = run_pipeline(
            "data/sample_jobs.json",
            config_path=".env.yaml",
            run_id=run_id,
            reporter=reporter,
        )

    # Ranking final Top N (2 jobs) was handed off without an inserted cv_analysis stage or excluded 3rd job
    mock_store_final_ranking.assert_called_once()
    mock_agentic_analysis.assert_not_called()
    mock_generate_cv.assert_not_called()
    assert [ev for ev in reporter.events if ev[0] == "layer4_cv_analysis_invoked"] == []
    assert "cv_analysis" not in result["stage_transition_artifacts"]["stages"]

    for rec in result["cv_generation_debug_records"]:
        assert rec.get("status") == "accepted", rec
    assert len(result["cv_generation_debug_records"]) == 2
    stored_urls = [
        call.args[0].get("job_url")
        for call in mock_store_cv_version.call_args_list
    ]
    assert stored_urls == [job_1["job_url"], job_2["job_url"]]
    assert job_3["job_url"] not in stored_urls

    # Each ranked job executed Researcher -> Composer -> independent Validator with preserved role boundaries
    calls_by_job: dict[str, list[dict[str, Any]]] = {}
    for call in agent_calls:
        calls_by_job.setdefault(call["job_id"], []).append(call)

    assert set(calls_by_job.keys()) == {"job-top-1", "job-top-2"}
    for job_id, calls in calls_by_job.items():
        assert [c["prompt_id"] for c in calls] == [
            "cv_workflow.research.v1",
            "cv_workflow.compose.v3",
            "cv_workflow.validate.v2",
        ]
        research_call, compose_call, validate_call = calls
        assert research_call["structured"] is False
        assert research_call["has_job_description"] is True
        assert research_call["has_cv_markdown"] is False

        assert compose_call["structured"] is True
        assert compose_call["has_job_review"] is True
        assert f"Research Notes for {job_id}" in str(compose_call["job_review"])
        assert compose_call["has_cv_markdown"] is False

        assert validate_call["structured"] is True
        assert validate_call["has_job_review"] is True
        assert validate_call["has_cv_markdown"] is True
        assert f"Tailored for {job_id}" in str(validate_call["cv_markdown"])

    assert mock_store_cv_version.call_count == 2
    assert (tmp_path / "artifacts" / f"live_run_{run_id}").is_dir()


def test_direct_cv_generation_restores_canonical_handoff_evidence_and_clauses() -> None:
    profile = {
        **_minimal_profile(),
        "candidate_profile_id": "prof-canon-1",
        "experiences": [
            {
                "role": "Staff Data Engineer",
                "company": "Acme",
                "start": "2021",
                "end": "2024",
                "evidence": [
                    {
                        "id": "ev-clause-sql",
                        "kind": "achievement",
                        "title": "SQL Warehouse Optimization",
                        "text": "Reduced BigQuery warehouse compute cost by 42%.",
                    },
                    {
                        "id": "ev-generic",
                        "kind": "achievement",
                        "title": "CI Automation",
                        "text": "Maintained GitHub Actions test pipelines.",
                    },
                ],
            }
        ],
    }
    from fitcv.evidence import build_evidence_projection

    projection = build_evidence_projection(profile)
    ids_by_title = {
        item.get("title"): item.get("evidence_id")
        for item in projection["items"]
        if item.get("evidence_id")
    }
    clause_eid = ids_by_title["SQL Warehouse Optimization"]
    generic_eid = ids_by_title["CI Automation"]
    job = {
        **_minimal_job("https://example.com/jobs/canon-1"),
        "raw_job_fingerprint": "canon-1",
        "baseline_fit": 0.72,
        "ai_score": 0.72,
        "score_status": "valid",
        "baseline_rank": 2,
        "final_rank": 1,
        "ranking_order_version": "ai_only_v1",
        "ranking_policy_version": "policy-v1",
        "evidence_ids": [clause_eid],
        "admission_reason": "core_clause_support",
        "qualifiers": {"seniority": "senior", "title": "Data Engineer"},
        "clause_coverage": {
            "states": [
                {
                    "clause_id": "req-sql",
                    "state": "supported",
                    "evidence_ids": [clause_eid],
                },
                {
                    "clause_id": "req-ci",
                    "state": "contradicted",
                    "contradicting_evidence_ids": [generic_eid],
                },
                {
                    "occurrence_id": "req-duration",
                    "source_wording": "Three years of SQL or Python",
                    "compound_operator": "OR",
                    "satisfying_child_ids": ["req-sql"],
                    "scoped_evidence_findings": [{
                        "occurrence_id": "req-sql",
                        "source_wording": "SQL",
                        "evidence_findings": [{
                            "evidence_id": clause_eid, "state": "P", "contradiction": True,
                            "unmet_qualifiers": ["duration"],
                        }],
                    }],
                },
            ],
            "compound_diagnostics": [{
                "occurrence_id": "unused-alternative",
                "evidence_findings": [{"evidence_id": "not-in-profile", "contradiction": True}],
            }],
        },
        "stage5_evidence": [
            {
                "clause_id": "req-sql",
                "evidence_id": clause_eid,
                "support_state": "supported",
            }
        ],
    }

    with patch(
        "fitcv.pipeline.retrieve_evidence_bundle",
        return_value={
            "selected_evidence": [item for item in projection["items"] if item["evidence_id"] == generic_eid],
            "evidence_selection_summary": {"selected_evidence_count": 1},
        },
    ):
        ready, failures = _build_direct_cv_generation_inputs(
            [job], profile, _minimal_config(), evidence_projection=projection
        )

    assert failures == []
    assert len(ready) == 1
    item = ready[0]
    used_ids = {ev["evidence_id"] for ev in item["evidence_used"]}
    assert clause_eid in used_ids
    assert generic_eid in used_ids
    assert item["clause_coverage"]["states"][0]["clause_id"] == "req-sql"
    assert item["qualifiers"]["seniority"] == "senior"
    assert item["authoritative_rank"] == 1
    assert item["authoritative_score"] == 0.72
    assert item["selection_reason"] == "core_clause_support"
    summary = item["evidence_selection_summary"]
    assert summary["handoff_restored_evidence_ids"] == [clause_eid]
    assert summary["selected_evidence_ids"] == [generic_eid, clause_eid]
    assert summary["selected_evidence_count"] == 2
    assert summary["ranking_conflicting_evidence_ids"] == [generic_eid, clause_eid]
    assert summary["ranking_evidence_qualifier_gaps"] == [{
        "evidence_id": clause_eid,
        "occurrence_id": "req-sql",
        "requirement": "SQL",
        "parent_requirement": "Three years of SQL or Python",
        "unmet_qualifiers": ["duration"],
        "contradiction": True,
    }]

    # Validate canonical handoff references before any optional provider work.
    import copy

    broken = copy.deepcopy(job)
    broken["clause_coverage"]["states"][2]["scoped_evidence_findings"][0]["evidence_findings"][0]["evidence_id"] = "missing-profile-evidence"
    with patch("fitcv.pipeline.retrieve_evidence_bundle") as retrieve:
        ready, failures = _build_direct_cv_generation_inputs(
            [broken], profile, _minimal_config(), evidence_projection=projection
        )
    retrieve.assert_not_called()
    assert not ready
    assert [failure["code"] for failure in failures] == ["ranking_handoff_evidence_unattributable"]


def test_direct_cv_preparation_receives_only_the_successful_embedding_snapshot() -> None:
    from types import MappingProxyType
    from fitcv.pipeline import _build_single_direct_cv_generation_input

    job = {
        **_minimal_job(),
        "raw_job_fingerprint": "warm-cv-job",
        "baseline_fit": 0.1,
        "baseline_rank": 1,
        "final_rank": 1,
        "score_status": "valid",
        "ranking_order_version": "order-v1",
        "ranking_policy_version": "policy-v1",
    }
    profile = _minimal_profile()
    cached = MappingProxyType({"fixture-request": object()})
    prepared_states = []

    def retrieve(_profile, _job, **kwargs):
        prepared_states.append(kwargs["runtime_state"])
        return {"selected_evidence": []}

    with patch("fitcv.pipeline.retrieve_evidence_bundle", side_effect=retrieve):
        for _ in range(2):
            row, failure = _build_single_direct_cv_generation_input(
                job, profile=profile, converged_profile=profile, config=_minimal_config(),
                resolved_evidence_projection={"items": []}, profile_evidence_by_id={},
                profile_evidence_ids=set(), top_k=5, configured_final_top_n=15,
                inherited_embedding_cache=cached,
            )
            assert row and not failure

    assert len(prepared_states) == 2
    assert prepared_states[0] is not prepared_states[1]
    assert all(state["_inherited_embedding_cache"] is cached for state in prepared_states)
    assert all(not state["semantic_backend_failed"] for state in prepared_states)


def test_adapt_cv_workflow_result_maps_insufficient_evidence_and_preserves_other_jobs() -> None:
    from fitcv.pipeline import _adapt_cv_workflow_result

    adapted = _adapt_cv_workflow_result(
        {
            "outcome": "insufficient_evidence",
            "reason": "insufficient_attributable_evidence",
            "cv_markdown": "Should never leak fabricated claims",
            "check_errors": [],
            "pdf_status": "not_started",
        },
        fit_classification="skip",
        selected_evidence=[],
        gap_summary={"confirmed_gaps": ["Missing Kubernetes experience"]},
    )
    assert adapted["status"] == "generation_failed"
    assert adapted["markdown_final"] == ""
    assert adapted["termination_reason"] == "insufficient_attributable_evidence"
    assert adapted["error"]["code"] == "insufficient_attributable_evidence"

    # Multi-job direct handoff isolates missing profile facts per job when one fails handoff
    job_ok = {
        **_minimal_job("https://example.com/jobs/ok-1"),
        "raw_job_fingerprint": "ok-1",
        "baseline_fit": 0.85,
        "ai_score": 0.85,
        "score_status": "valid",
        "baseline_rank": 1,
        "final_rank": 1,
        "ranking_order_version": "ai_only_v1",
        "ranking_policy_version": "policy-v1",
    }
    job_no_jd = {
        **_minimal_job("https://example.com/jobs/no-desc"),
        "raw_job_fingerprint": "no-desc",
        "description": "",
        "description_cleaned": "",
        "job_description": "",
        "raw_description": "",
        "required_skills": [],
        "responsibilities": [],
        "requirements": [],
        "baseline_fit": 0.8,
        "ai_score": 0.8,
        "score_status": "valid",
        "baseline_rank": 2,
        "final_rank": 2,
        "ranking_order_version": "ai_only_v1",
        "ranking_policy_version": "policy-v1",
    }
    with patch(
        "fitcv.pipeline.retrieve_evidence_bundle",
        return_value={"selected_evidence": [], "evidence_selection_summary": {}},
    ):
        ready, failures = _build_direct_cv_generation_inputs(
            [job_no_jd, job_ok], _minimal_profile(), _minimal_config()
        )
    assert [f["job"]["job_url"] for f in failures] == ["https://example.com/jobs/no-desc"]
    assert [r["job_snapshot"]["job_url"] for r in ready] == ["https://example.com/jobs/ok-1"]


@patch("fitcv.pipeline.store_cv_version")
@patch("fitcv.pipeline.store_final_ranking")
@patch("fitcv.pipeline.rank_jobs")
@patch("fitcv.pipeline.build_ranking_features")
@patch("fitcv.pipeline.run_ai_scoring")
@patch("fitcv.pipeline.run_vector_search")
@patch("fitcv.pipeline.embed_and_store_candidate")
@patch("fitcv.pipeline.embed_and_store_jobs")
@patch("fitcv.pipeline.store_filter_results")
@patch("fitcv.pipeline.apply_rule_filters")
@patch("fitcv.pipeline.load_candidate_profile")
@patch("fitcv.pipeline.load_profile_yaml")
@patch("fitcv.pipeline.load_structured_jobs")
@patch("fitcv.pipeline.load_run_structured_jobs")
@patch("fitcv.pipeline.enrich_batch")
@patch("fitcv.pipeline.load_raw_jobs")
@patch("fitcv.pipeline.normalize_batch")
@patch("fitcv.pipeline.parse_jobs_file")
@patch("fitcv.pipeline.load_config")
def test_run_pipeline_cv_generation_enforces_valid_ai_score_and_top_n_order_without_fit_gate(
    mock_config: MagicMock,
    mock_parse: MagicMock,
    mock_normalize: MagicMock,
    mock_load_raw_jobs: MagicMock,
    mock_enrich: MagicMock,
    mock_load_run_structured: MagicMock,
    mock_load_structured: MagicMock,
    mock_load_profile: MagicMock,
    mock_load_candidate_profile: MagicMock,
    mock_apply_rule_filters: MagicMock,
    mock_store_filter_results: MagicMock,
    mock_embed_jobs: MagicMock,
    mock_embed_candidate: MagicMock,
    mock_run_vector_search: MagicMock,
    mock_run_ai_scoring: MagicMock,
    mock_build_ranking_features: MagicMock,
    mock_rank_jobs: MagicMock,
    mock_store_final_ranking: MagicMock,
    mock_store_cv_version: MagicMock,
) -> None:
    config = {
        **_minimal_config(),
        "pipeline": {**_minimal_config()["pipeline"], "final_top_n": 2},
    }
    profile = _minimal_profile()
    base_kwargs = {
        "ranking_order_version": "ai_only_v1",
        "ranking_policy_version": "policy-v1",
        "ranking_contract_version": "ranking_score_v1",
        "retrieval_strategy": "vector_cosine_v1",
    }
    job_skip_1 = {
        **_minimal_job("https://example.com/jobs/rank-1"),
        "raw_job_fingerprint": "fp-r1",
        "ai_score": 0.91,
        "baseline_fit": 0.91,
        "final_score": 0.91,
        "score_status": "valid",
        "baseline_rank": 1,
        "final_rank": 1,
        "baseline_fit_label": "skip",
        "fit_label": "skip",
        **base_kwargs,
    }
    job_stretch_2 = {
        **_minimal_job("https://example.com/jobs/rank-2"),
        "raw_job_fingerprint": "fp-r2",
        "ai_score": 0.77,
        "baseline_fit": 0.77,
        "final_score": 0.77,
        "score_status": "valid",
        "baseline_rank": 2,
        "final_rank": 2,
        "baseline_fit_label": "stretch",
        "fit_label": "stretch",
        **base_kwargs,
    }
    job_unscored = {
        **_minimal_job("https://example.com/jobs/unscored"),
        "raw_job_fingerprint": "fp-u",
        "ai_score": None,
        "baseline_fit": None,
        "final_score": None,
        "score_status": "unscored",
        "baseline_rank": 1,
        "final_rank": 1,
        **base_kwargs,
    }
    job_outside = {
        **_minimal_job("https://example.com/jobs/outside-3"),
        "raw_job_fingerprint": "fp-r3",
        "ai_score": 0.55,
        "baseline_fit": 0.55,
        "final_score": 0.55,
        "score_status": "valid",
        "baseline_rank": 3,
        "final_rank": 3,
        **base_kwargs,
    }
    all_jobs = [job_stretch_2, job_unscored, job_outside, job_skip_1]

    mock_config.return_value = config
    mock_parse.return_value = all_jobs
    mock_normalize.return_value = all_jobs
    mock_load_raw_jobs.return_value = all_jobs
    mock_enrich.return_value = all_jobs
    mock_load_run_structured.return_value = all_jobs
    mock_load_structured.return_value = all_jobs
    mock_load_profile.return_value = profile
    mock_load_candidate_profile.return_value = profile
    mock_apply_rule_filters.return_value = (all_jobs, [])
    mock_embed_jobs.return_value = None
    mock_embed_candidate.return_value = None
    mock_run_vector_search.return_value = all_jobs
    mock_run_ai_scoring.return_value = all_jobs
    mock_build_ranking_features.return_value = all_jobs
    # Pass even unsorted/invalid entries to verify pipeline.py strictly enforces cutoff + valid score
    mock_rank_jobs.return_value = [job_stretch_2, job_unscored, job_outside, job_skip_1]

    workflow_urls: list[str] = []

    def _fake_workflow(*, job: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        workflow_urls.append(str(job["job_url"]))
        return {
            "outcome": "review_required",
            "verdict": "REVIEW_REQUIRED",
            "cv_markdown": f"# CV for {job['job_url']}\n## Summary\nTruthful weak-fit notes\n",
            "check_errors": [],
            "pdf_status": "not_started",
            "render_acceptance": {},
        }

    with patch("fitcv.pipeline.retrieve_evidence_bundle", return_value={"selected_evidence": [], "evidence_selection_summary": {}}), \
         patch("fitcv.pipeline.run_cv_workflow", side_effect=_fake_workflow), \
         patch("fitcv.pipeline.analyze_ranked_job", create=True) as mock_cv_analysis:
        result = run_pipeline(
            "data/sample_jobs.json",
            config_path=".env.yaml",
            run_id="run-order-cutoff-1",
            start_stage="cv_generation",
            checkpoint_payload={
                "last_completed_stage": "ranking",
                "raw_jobs": all_jobs,
                "enriched": all_jobs,
                "deduplicated": all_jobs,
                "pre_filter_rejected": [],
                "candidate_filter_rejected": [],
                "passed": all_jobs,
                "raw_shortlist": all_jobs,
                "shortlist": all_jobs,
                "shortlist_diagnostics": {"retrieval_strategy": "vector_cosine_v1"},
                "ai_scores": all_jobs,
                "ranking_inputs": all_jobs,
                "ranked": [job_stretch_2, job_unscored, job_outside, job_skip_1],
                "cv_generation_debug_records": [],
            },
        )

    mock_cv_analysis.assert_not_called()
    assert "cv_analysis" not in result["stage_transition_artifacts"]["stages"]
    assert workflow_urls == [
        "https://example.com/jobs/rank-1",
        "https://example.com/jobs/rank-2",
    ]
    mock_store_cv_version.assert_called()


def test_direct_generation_uses_authoritative_inputs_without_optional_diagnostics_or_cv_analysis() -> None:
    profile = {
        **_minimal_profile(),
        "candidate_profile_id": "candidate-1",
        "revision": "rev-1",
        "projects": [
            {
                "name": "AI Strategy Sandbox",
                "summary": "Evaluated ML adoption roadmaps for strategy teams.",
                "technologies": ["Python", "SQL"],
            }
        ],
    }
    config = _minimal_config()
    config["ranking_contract"] = {"ranking_policy": {"policy_version": "policy-v1"}}
    # Job has title + required_skills without description body, and omits optional diagnostics/CV Analysis
    job_title_reqs = {
        "job_url": "https://example.com/jobs/title-reqs",
        "canonical_job_identity": "fp-title-reqs",
        "raw_job_fingerprint": "fp-title-reqs",
        "title": "Working Student - AI in Strategy",
        "required_skills": ["Python", "SQL"],
        "ai_score": 0.82,
        "score_status": "valid",
        "final_rank": 1,
    }
    job_screening_rejected = {
        **_minimal_job("https://example.com/jobs/screening-excluded"),
        "canonical_job_identity": "fp-screen-rej",
        "raw_job_fingerprint": "fp-screen-rej",
        "ai_score": 0.95,
        "score_status": "valid",
        "final_rank": 2,
        "eligibility_decision": "reject",
        "screening_excluded": True,
    }

    with patch(
        "fitcv.pipeline.retrieve_evidence_bundle",
        return_value={"selected_evidence": [], "evidence_selection_summary": {}},
    ):
        ready, failures = _build_direct_cv_generation_inputs(
            [job_title_reqs, job_screening_rejected],
            profile,
            config,
        )

    assert [item["job_snapshot"]["job_url"] for item in ready] == [job_title_reqs["job_url"]]
    assert ready[0]["authoritative_score"] == 0.82
    assert ready[0]["authoritative_rank"] == 1
    assert ready[0]["ranking_cv_handoff"]["canonical_job_identity"] == "fp-title-reqs"
    assert [failure["code"] for failure in failures] == ["screening_ineligible"]

    # _run_cv_workflow_generation passes usable source context when description fields are absent
    from fitcv.pipeline import _run_cv_workflow_generation

    with patch("fitcv.pipeline.run_cv_workflow", return_value={"outcome": "accepted"}) as mock_wf:
        _run_cv_workflow_generation(
            job=ready[0]["job_snapshot"],
            profile=profile,
            config=config,
            selected_evidence=[],
            evidence_selection_summary={},
            requirement_context={},
            artifact_dir=Path("artifacts/test-title-reqs"),
        )
    passed_job = mock_wf.call_args.kwargs["job"]
    assert "Working Student - AI in Strategy" in passed_job["job_description"]
    assert "Python; SQL" in passed_job["job_description"]


def test_direct_generation_supports_unranked_manual_selection_without_fabricating_fields() -> None:
    profile = {
        **_minimal_profile(),
        "candidate_profile_id": "candidate-1",
        "revision": "rev-1",
    }
    config = _minimal_config()
    unranked_manual_job = {
        **_minimal_job("https://example.com/jobs/overlooked-unranked"),
        "canonical_job_identity": "fp-unranked-1",
        "raw_job_fingerprint": "fp-unranked-1",
        "score_status": "unscored",
        "ai_score": None,
        "baseline_rank": None,
        "final_rank": None,
        "manual_selection": {
            "selected": True,
            "reason": "Strong strategic AI background",
            "actor": "operator",
        },
    }
    within_top_n_manual_job = {
        **unranked_manual_job,
        "job_url": "https://example.com/jobs/top-n-manual",
        "canonical_job_identity": "fp-topn-1",
        "final_rank": 1,
    }
    screening_excluded_manual_job = {
        **unranked_manual_job,
        "job_url": "https://example.com/jobs/screen-rej-manual",
        "canonical_job_identity": "fp-screen-rej-manual",
        "screening_passed": False,
    }

    with patch(
        "fitcv.pipeline.retrieve_evidence_bundle",
        return_value={"selected_evidence": [], "evidence_selection_summary": {}},
    ):
        ready, failures = _build_direct_cv_generation_inputs(
            [unranked_manual_job, within_top_n_manual_job, screening_excluded_manual_job],
            profile,
            config,
        )

    assert len(ready) == 1
    item = ready[0]
    assert item["ranking_cv_handoff"] is None
    assert item["authoritative_score"] is None
    assert item["authoritative_rank"] is None
    assert item["fit_classification"] is None
    assert item["selection_reason"] == "Strong strategic AI background"
    assert item["manual_selection"]["selected"] is True
    assert "stage6_to_stage7_handoff" not in item["job_snapshot"]
    assert [failure["code"] for failure in failures] == [
        "manual_cv_selection_cutoff_invalid",
        "screening_ineligible",
    ]


@patch("fitcv.pipeline.store_cv_version")
@patch("fitcv.pipeline.store_final_ranking")
@patch("fitcv.pipeline.rank_jobs")
@patch("fitcv.pipeline.build_ranking_features")
@patch("fitcv.pipeline.run_ai_scoring")
@patch("fitcv.pipeline.run_vector_search")
@patch("fitcv.pipeline.embed_and_store_candidate")
@patch("fitcv.pipeline.embed_and_store_jobs")
@patch("fitcv.pipeline.store_filter_results")
@patch("fitcv.pipeline.apply_rule_filters")
@patch("fitcv.pipeline.load_candidate_profile")
@patch("fitcv.pipeline.load_profile_yaml")
@patch("fitcv.pipeline.load_structured_jobs")
@patch("fitcv.pipeline.load_run_structured_jobs")
@patch("fitcv.pipeline.enrich_batch")
@patch("fitcv.pipeline.load_raw_jobs")
@patch("fitcv.pipeline.normalize_batch")
@patch("fitcv.pipeline.parse_jobs_file")
@patch("fitcv.pipeline.load_config")
def test_ranking_prompt_omission_preserves_canonical_evidence_and_markdown_pdf_independence(
    mock_config: MagicMock,
    mock_parse: MagicMock,
    mock_normalize: MagicMock,
    mock_load_raw_jobs: MagicMock,
    mock_enrich: MagicMock,
    mock_load_run_structured: MagicMock,
    mock_load_structured: MagicMock,
    mock_load_profile: MagicMock,
    mock_load_candidate_profile: MagicMock,
    mock_apply_rule_filters: MagicMock,
    mock_store_filter_results: MagicMock,
    mock_embed_jobs: MagicMock,
    mock_embed_candidate: MagicMock,
    mock_run_vector_search: MagicMock,
    mock_run_ai_scoring: MagicMock,
    mock_build_ranking_features: MagicMock,
    mock_rank_jobs: MagicMock,
    mock_store_final_ranking: MagicMock,
    mock_store_cv_version: MagicMock,
    tmp_path: Path,
) -> None:
    from fitcv.evidence import build_evidence_projection

    config = {
        **_minimal_config(),
        "pipeline": {**_minimal_config()["pipeline"], "final_top_n": 1, "evidence_top_k": 5},
    }
    profile = {
        **_minimal_profile(),
        "candidate_profile_id": "cand-omission-1",
        "revision": "rev-omission-1",
        "skills": ["Python", "AI Strategy"],
        "projects": [
            {
                "name": "Strategic AI Portfolio",
                "summary": "Built AI strategy prioritization framework with measurable ROI.",
                "technologies": ["Python", "SQL"],
                "achievements": ["Reduced evaluation cycle time by 35%"],
            }
        ],
    }
    projection = build_evidence_projection(profile)
    canonical_evidence_ids = [item["evidence_id"] for item in projection["items"]]
    assert canonical_evidence_ids

    # Simulate Ranking omitting ALL evidence items from its bounded prompt (empty evidence_ids + omission diagnostics)
    ranked_job = {
        **_minimal_job("https://example.com/jobs/omission-1"),
        "job_title": "AI Strategy Analyst",
        "description": "Build Strategic AI Portfolio frameworks using Python and SQL.",
        "required_skills": ["Python", "SQL", "AI Strategy"],
        "raw_job_fingerprint": "fp-omission-1",
        "canonical_job_identity": "fp-omission-1",
        "ai_score": 0.88,
        "baseline_fit": 0.88,
        "baseline_fit_label": "strong",
        "score_status": "valid",
        "baseline_rank": 1,
        "final_rank": 1,
        "evidence_ids": [],
        "ranking_input_diagnostics": {
            "optional_evidence_omitted": True,
            "omitted_evidence_ids": list(canonical_evidence_ids),
            "zero_optional_evidence_fallback": True,
        },
        "ranking_order_version": "ai_only_v1",
        "ranking_policy_version": "policy-v1",
        "ranking_contract_version": "ranking_score_v1",
    }
    ranked_job.pop("final_score", None)

    mock_config.return_value = config
    mock_parse.return_value = [ranked_job]
    mock_normalize.return_value = [ranked_job]
    mock_load_raw_jobs.return_value = [ranked_job]
    mock_enrich.return_value = [ranked_job]
    mock_load_run_structured.return_value = [ranked_job]
    mock_load_structured.return_value = [ranked_job]
    mock_load_profile.return_value = profile
    mock_load_candidate_profile.return_value = profile
    mock_apply_rule_filters.return_value = ([ranked_job], [])
    mock_run_vector_search.return_value = [ranked_job]
    mock_run_ai_scoring.return_value = [ranked_job]
    mock_build_ranking_features.return_value = [ranked_job]
    mock_rank_jobs.return_value = [ranked_job]

    captured_workflow_evidence: list[list[dict[str, Any]]] = []
    pdf_bytes = b"%PDF-1.7\noptional persisted artifact\n"

    def _fake_workflow(
        *, selected_evidence: list[dict[str, Any]], artifact_dir: str, **_kwargs: Any
    ) -> dict[str, Any]:
        captured_workflow_evidence.append(list(selected_evidence))
        pdf_path = Path(artifact_dir) / "optional.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(pdf_bytes)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": "# Candidate\n## Projects\nStrategic AI Portfolio\n",
            "check_errors": [],
            "pdf_status": "accepted",
            "render_acceptance": {
                "render_status": "pass",
                "artifact_pdf_path": str(pdf_path),
                "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
            },
        }

    stored_versions: list[dict[str, Any]] = []
    store_attempts: list[dict[str, Any]] = []

    def _store_with_pdf_capacity_failure(version: dict[str, Any], _cfg: dict[str, Any]) -> None:
        store_attempts.append(dict(version))
        if version.get("pdf_content_blob") is not None:
            raise RuntimeError("simulated optional PDF storage capacity failure")
        stored_versions.append(dict(version))

    mock_store_cv_version.side_effect = _store_with_pdf_capacity_failure

    from types import SimpleNamespace

    with patch("fitcv.pipeline.run_cv_workflow", side_effect=_fake_workflow), patch(
        "fitcv.pipeline.verify_render_proof",
        return_value=SimpleNamespace(verified=True, reason=None),
    ):
        result = run_pipeline(
            str(tmp_path / "jobs.json"),
            config_path=".env.yaml",
            run_id="run-omission-1",
            start_stage="cv_generation",
            checkpoint_payload={
                "last_completed_stage": "ranking",
                "raw_jobs": [ranked_job],
                "enriched": [ranked_job],
                "deduplicated": [ranked_job],
                "pre_filter_rejected": [],
                "candidate_filter_rejected": [],
                "passed": [ranked_job],
                "raw_shortlist": [ranked_job],
                "shortlist": [ranked_job],
                "shortlist_diagnostics": {"retrieval_strategy": "vector_cosine_v1"},
                "ai_scores": [ranked_job],
                "ranking_inputs": [ranked_job],
                "ranked": [ranked_job],
                "cv_generation_debug_records": [],
            },
        )

    assert len(captured_workflow_evidence) == 1
    passed_ids = {item["evidence_id"] for item in captured_workflow_evidence[0]}
    assert passed_ids & set(canonical_evidence_ids)
    assert len(stored_versions) == 1
    assert stored_versions[0]["generation_status"] == "generated"
    assert stored_versions[0]["pdf_status"] == "failed"
    assert stored_versions[0]["pdf_error_code"] == "pdf_persistence_failed"
    assert stored_versions[0]["submission_clearance"] == "eligible"
    assert "# Candidate" in stored_versions[0]["cv_markdown"]
    assert result["cvs_generated"] == 1
    assert result["stage_transition_artifacts"]["stages"]["ranking"]["output_counts"]["ranked_jobs"] == 1
    assert mock_store_cv_version.call_count == 2
    assert store_attempts[0]["pdf_content_blob"] == pdf_bytes
    assert store_attempts[1]["cv_markdown"] == stored_versions[0]["cv_markdown"]
    assert "pdf_content_blob" not in store_attempts[1]


def _build_streaming_cv_test_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    job_count: int,
    concurrency: int,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    import datetime
    import shutil
    import sqlite3

    if not (tmp_path / "config").exists():
        shutil.copytree(Path.cwd() / "config", tmp_path / "config")
    monkeypatch.chdir(tmp_path)
    profile = {
        **_minimal_profile(),
        "candidate_profile_id": "prof-stream-1",
        "revision": "rev-stream-1",
    }
    config = {
        **_minimal_config(),
        "pipeline": {**_minimal_config()["pipeline"], "final_top_n": max(job_count, 5), "evidence_top_k": 3},
        "stage_runtime": {"cv_generation": {"concurrency": concurrency}},
    }
    ranked_jobs: list[dict[str, Any]] = []
    for idx in range(job_count):
        rank = idx + 1
        url = f"https://example.com/jobs/stream-{rank}"
        job = {
            **_minimal_job(url),
            "run_job_id": f"rj-stream-{rank}",
            "title": f"Data Engineer {rank}",
            "description": f"Build distributed Python pipelines for stream job {rank}.",
            "raw_job_fingerprint": f"fp-stream-{rank}",
            "canonical_job_identity": f"fp-stream-{rank}",
            "ai_score": round(0.95 - (idx * 0.02), 4),
            "baseline_fit": round(0.95 - (idx * 0.02), 4),
            "baseline_fit_label": "strong",
            "score_status": "valid",
            "baseline_rank": rank,
            "final_rank": rank,
            "ranking_order_version": "ai_only_v1",
            "ranking_policy_version": "ranking-v2",
            "ranking_contract_version": "ranking_score_v1",
        }
        job.pop("final_score", None)
        ranked_jobs.append(job)
    checkpoint_payload = {
        "last_completed_stage": "ranking",
        "raw_jobs": list(ranked_jobs),
        "enriched": list(ranked_jobs),
        "deduplicated": list(ranked_jobs),
        "pre_filter_rejected": [],
        "candidate_filter_rejected": [],
        "passed": list(ranked_jobs),
        "raw_shortlist": list(ranked_jobs),
        "shortlist": list(ranked_jobs),
        "shortlist_diagnostics": {"retrieval_strategy": "vector_cosine_v1"},
        "ai_scores": list(ranked_jobs),
        "ranking_inputs": list(ranked_jobs),
        "ranked": list(ranked_jobs),
        "cv_generation_debug_records": [],
    }
    return config, profile, ranked_jobs, checkpoint_payload


def test_run_pipeline_cv_preparation_and_generation_overlap_and_first_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, profile, ranked_jobs, checkpoint_payload = _build_streaming_cv_test_fixture(
        tmp_path, monkeypatch, job_count=3, concurrency=2
    )
    job_1_url = ranked_jobs[0]["job_url"]
    first_result_persisted = threading.Event()
    timeline: list[str] = []
    timeline_lock = threading.Lock()
    prepared_contracts = []

    def prepare_contract(config):
        prepared_contracts.append(config)
        return generation_module.prepare_cv_generation_fingerprint_contract(config)

    monkeypatch.setattr("fitcv.pipeline.prepare_cv_generation_fingerprint_contract", prepare_contract)

    def _retrieve_evidence(_profile: dict[str, Any], job_ctx: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        url = str(job_ctx.get("job_url") or "")
        with timeline_lock:
            timeline.append(f"prep_start:{url}")
        if url != job_1_url:
            assert first_result_persisted.wait(timeout=5.0), "job-1 must publish before later prep finishes"
        with timeline_lock:
            timeline.append(f"prep_done:{url}")
        return {"selected_evidence": [], "evidence_selection_summary": {}}

    def _run_workflow(*, job: dict[str, Any], artifact_dir: Path, **_kwargs: Any) -> dict[str, Any]:
        url = str(job["job_url"])
        with timeline_lock:
            timeline.append(f"gen:{url}")
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": f"# Candidate\n## Summary\nTailored for {url}\n",
            "check_errors": [],
            "pdf_status": "not_started",
            "render_acceptance": {},
        }

    stored_urls: list[str] = []

    def _store_cv(version: dict[str, Any], _cfg: dict[str, Any]) -> None:
        url = str(version["job_url"])
        stored_urls.append(url)
        with timeline_lock:
            timeline.append(f"store:{url}")
        if url == job_1_url:
            first_result_persisted.set()

    with patch("fitcv.pipeline.load_config", return_value=config), \
         patch("fitcv.pipeline.load_profile_yaml", return_value=profile), \
         patch("fitcv.pipeline.load_candidate_profile"), \
         patch("fitcv.pipeline.retrieve_evidence_bundle", side_effect=_retrieve_evidence), \
         patch("fitcv.pipeline.run_cv_workflow", side_effect=_run_workflow), \
         patch("fitcv.pipeline.store_cv_version", side_effect=_store_cv):
        result = run_pipeline(
            str(tmp_path / "jobs.json"),
            config_path=".env.yaml",
            run_id="run-overlap-1",
            start_stage="cv_generation",
            checkpoint_payload=checkpoint_payload,
        )

    assert len(prepared_contracts) == 1
    assert first_result_persisted.is_set()
    assert stored_urls[0] == job_1_url
    assert set(stored_urls) == {job["job_url"] for job in ranked_jobs}
    assert [row["job_url"] for row in result["checkpoint_payload"]["cv_results"]] == [
        job["job_url"] for job in ranked_jobs
    ]
    assert result["cvs_generated"] == len(ranked_jobs)
    assert timeline.index(f"store:{job_1_url}") < timeline.index(f"prep_done:{ranked_jobs[1]['job_url']}")
    assert timeline.index(f"store:{job_1_url}") < timeline.index(f"prep_done:{ranked_jobs[2]['job_url']}")


def test_run_pipeline_cv_generation_enforces_bounded_backpressure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, profile, ranked_jobs, checkpoint_payload = _build_streaming_cv_test_fixture(
        tmp_path, monkeypatch, job_count=5, concurrency=1
    )
    job_1_url = ranked_jobs[0]["job_url"]
    job_2_url = ranked_jobs[1]["job_url"]
    gen_1_entered = threading.Event()
    prep_2_done = threading.Event()
    release_gen_1 = threading.Event()
    prep_started: list[str] = []
    prep_lock = threading.Lock()

    def _retrieve_evidence(_profile: dict[str, Any], job_ctx: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        url = str(job_ctx.get("job_url") or "")
        with prep_lock:
            prep_started.append(url)
        if url == job_2_url:
            prep_2_done.set()
        return {"selected_evidence": [], "evidence_selection_summary": {}}

    def _run_workflow(*, job: dict[str, Any], artifact_dir: Path, **_kwargs: Any) -> dict[str, Any]:
        url = str(job["job_url"])
        if url == job_1_url:
            gen_1_entered.set()
            assert release_gen_1.wait(timeout=5.0)
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": f"# Candidate\n## Summary\nBackpressure {url}\n",
            "check_errors": [],
            "pdf_status": "not_started",
            "render_acceptance": {},
        }

    stored_urls: list[str] = []
    pipeline_result_holder: dict[str, Any] = {}
    pipeline_errors: list[BaseException] = []

    def _runner() -> None:
        try:
            with patch("fitcv.pipeline.load_config", return_value=config), \
                 patch("fitcv.pipeline.load_profile_yaml", return_value=profile), \
                 patch("fitcv.pipeline.load_candidate_profile"), \
                 patch("fitcv.pipeline.retrieve_evidence_bundle", side_effect=_retrieve_evidence), \
                 patch("fitcv.pipeline.run_cv_workflow", side_effect=_run_workflow), \
                 patch("fitcv.pipeline.store_cv_version", side_effect=lambda v, _c: stored_urls.append(str(v["job_url"]))):
                pipeline_result_holder["result"] = run_pipeline(
                    str(tmp_path / "jobs.json"),
                    config_path=".env.yaml",
                    run_id="run-backpressure-1",
                    start_stage="cv_generation",
                    checkpoint_payload=checkpoint_payload,
                )
        except BaseException as exc:  # pragma: no cover
            pipeline_errors.append(exc)

    worker = threading.Thread(target=_runner)
    worker.start()
    try:
        assert gen_1_entered.wait(timeout=5.0)
        assert prep_2_done.wait(timeout=5.0)
        time.sleep(0.05)
        with prep_lock:
            bounded_snapshot = list(prep_started)
        # With concurrency=1 and bounded queue capacity=1, only job-1 (generating) and job-2 (queued) prepare.
        assert bounded_snapshot == [job_1_url, job_2_url]
    finally:
        release_gen_1.set()
        worker.join(timeout=10.0)

    assert not worker.is_alive()
    assert not pipeline_errors
    result = pipeline_result_holder["result"]
    assert stored_urls == [job["job_url"] for job in ranked_jobs]
    assert [row["job_url"] for row in result["checkpoint_payload"]["cv_results"]] == [
        job["job_url"] for job in ranked_jobs
    ]
    assert result["cvs_generated"] == len(ranked_jobs)


def test_run_pipeline_cv_generation_preserves_input_order_and_single_writer_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, profile, ranked_jobs, checkpoint_payload = _build_streaming_cv_test_fixture(
        tmp_path, monkeypatch, job_count=3, concurrency=3
    )
    job_1_url, job_2_url, job_3_url = (job["job_url"] for job in ranked_jobs)
    job_3_done = threading.Event()
    job_2_done = threading.Event()
    main_thread_id = threading.get_ident()
    store_thread_ids: set[int] = set()
    stored_urls_order: list[str] = []

    def _retrieve_evidence(_profile: dict[str, Any], job_ctx: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        url = str(job_ctx.get("job_url") or "")
        if url == job_2_url:
            assert job_3_done.wait(timeout=5.0)
        elif url == job_1_url:
            assert job_2_done.wait(timeout=5.0)
        return {"selected_evidence": [], "evidence_selection_summary": {}}

    def _run_workflow(*, job: dict[str, Any], artifact_dir: Path, **_kwargs: Any) -> dict[str, Any]:
        url = str(job["job_url"])
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": f"# Candidate\n## Summary\nOrdered {url}\n",
            "check_errors": [],
            "pdf_status": "not_started",
            "render_acceptance": {},
        }

    def _store_cv(version: dict[str, Any], _cfg: dict[str, Any]) -> None:
        url = str(version["job_url"])
        store_thread_ids.add(threading.get_ident())
        stored_urls_order.append(url)
        if url == job_3_url:
            job_3_done.set()
        elif url == job_2_url:
            job_2_done.set()

    with patch("fitcv.pipeline.load_config", return_value=config), \
         patch("fitcv.pipeline.load_profile_yaml", return_value=profile), \
         patch("fitcv.pipeline.load_candidate_profile"), \
         patch("fitcv.pipeline.retrieve_evidence_bundle", side_effect=_retrieve_evidence), \
         patch("fitcv.pipeline.run_cv_workflow", side_effect=_run_workflow), \
         patch("fitcv.pipeline.store_cv_version", side_effect=_store_cv):
        result = run_pipeline(
            str(tmp_path / "jobs.json"),
            config_path=".env.yaml",
            run_id="run-order-1",
            start_stage="cv_generation",
            checkpoint_payload=checkpoint_payload,
        )

    assert stored_urls_order == [job_3_url, job_2_url, job_1_url]
    assert store_thread_ids == {main_thread_id}
    assert [row["job_url"] for row in result["checkpoint_payload"]["cv_results"]] == [
        job_1_url,
        job_2_url,
        job_3_url,
    ]
    assert [row["run_job_id"] for row in result["cv_generation_debug_records"]] == [
        job["run_job_id"] for job in ranked_jobs
    ]
    assert [row["job_url"] for row in result["export_results"]] == [job_1_url, job_2_url, job_3_url]
    for job in ranked_jobs:
        assert (tmp_path / "artifacts" / "live_run_run-order-1" / "cv" / job["run_job_id"] / "prompt-first-workflow").is_dir()


def test_run_pipeline_cv_generation_isolates_prep_handoff_and_workflow_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, profile, ranked_jobs, checkpoint_payload = _build_streaming_cv_test_fixture(
        tmp_path, monkeypatch, job_count=5, concurrency=2
    )
    # Job 4 fails handoff eligibility cleanly (missing description and title/requirements).
    ranked_jobs[3]["description"] = ""
    ranked_jobs[3]["title"] = ""
    ranked_jobs[3]["job_title"] = ""
    ranked_jobs[3]["required_skills"] = []
    checkpoint_payload["ranked"] = list(ranked_jobs)

    job_1_url = ranked_jobs[0]["job_url"]
    job_2_url = ranked_jobs[1]["job_url"]
    job_3_url = ranked_jobs[2]["job_url"]
    job_4_url = ranked_jobs[3]["job_url"]
    job_5_url = ranked_jobs[4]["job_url"]

    from fitcv.pipeline import build_analysis_input_summary as real_build_analysis_input_summary

    def _prep_summary_with_failure(job: dict[str, Any]) -> dict[str, Any]:
        if str(job.get("job_url") or "") == job_2_url:
            raise RuntimeError("prep summary failure")
        return real_build_analysis_input_summary(job)

    def _run_workflow(*, job: dict[str, Any], artifact_dir: Path, **_kwargs: Any) -> dict[str, Any]:
        url = str(job["job_url"])
        if url == job_3_url:
            raise RuntimeError("workflow boom")
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": f"# Candidate\n## Summary\nSuccess {url}\n",
            "check_errors": [],
            "pdf_status": "not_started",
            "render_acceptance": {},
        }

    stored_versions: list[dict[str, Any]] = []

    with patch("fitcv.pipeline.load_config", return_value=config), \
         patch("fitcv.pipeline.load_profile_yaml", return_value=profile), \
         patch("fitcv.pipeline.load_candidate_profile"), \
         patch("fitcv.pipeline.retrieve_evidence_bundle", return_value={"selected_evidence": [], "evidence_selection_summary": {}}), \
         patch("fitcv.pipeline.build_analysis_input_summary", side_effect=_prep_summary_with_failure), \
         patch("fitcv.pipeline.run_cv_workflow", side_effect=_run_workflow), \
         patch("fitcv.pipeline.store_cv_version", side_effect=lambda v, _c: stored_versions.append(dict(v))):
        result = run_pipeline(
            str(tmp_path / "jobs.json"),
            config_path=".env.yaml",
            run_id="run-failures-1",
            start_stage="cv_generation",
            checkpoint_payload=checkpoint_payload,
        )

    assert [row["job_url"] for row in result["checkpoint_payload"]["cv_results"]] == [job_1_url, job_5_url]
    assert result["cvs_generated"] == 2
    assert [row["job_url"] for row in stored_versions] == [job_1_url, job_5_url]
    debug_by_run_job_id = {str(rec["run_job_id"]): rec for rec in result["cv_generation_debug_records"]}
    assert debug_by_run_job_id[ranked_jobs[0]["run_job_id"]]["status"] == "accepted"
    assert debug_by_run_job_id[ranked_jobs[4]["run_job_id"]]["status"] == "accepted"
    assert debug_by_run_job_id[ranked_jobs[1]["run_job_id"]]["status"] == "generation_failed"
    assert debug_by_run_job_id[ranked_jobs[2]["run_job_id"]]["status"] == "generation_failed"
    assert debug_by_run_job_id[ranked_jobs[3]["run_job_id"]]["status"] == "generation_failed"
    assert debug_by_run_job_id[ranked_jobs[3]["run_job_id"]]["error"]["code"] == "job_description_unavailable"


def test_run_pipeline_cv_generation_streaming_cancellation_stops_remaining_items(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, profile, ranked_jobs, checkpoint_payload = _build_streaming_cv_test_fixture(
        tmp_path, monkeypatch, job_count=4, concurrency=1
    )
    cancelled = False
    prep_urls: list[str] = []
    workflow_urls: list[str] = []
    stored_urls: list[str] = []

    def _retrieve_evidence(_profile: dict[str, Any], job_ctx: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        prep_urls.append(str(job_ctx.get("job_url") or ""))
        return {"selected_evidence": [], "evidence_selection_summary": {}}

    def _run_workflow(*, job: dict[str, Any], artifact_dir: Path, **_kwargs: Any) -> dict[str, Any]:
        url = str(job["job_url"])
        workflow_urls.append(url)
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": f"# Candidate\n## Summary\nCancelled after {url}\n",
            "check_errors": [],
            "pdf_status": "not_started",
            "render_acceptance": {},
        }

    def _store_cv(version: dict[str, Any], _cfg: dict[str, Any]) -> None:
        nonlocal cancelled
        stored_urls.append(str(version["job_url"]))
        cancelled = True

    with patch("fitcv.pipeline.load_config", return_value=config), \
         patch("fitcv.pipeline.load_profile_yaml", return_value=profile), \
         patch("fitcv.pipeline.load_candidate_profile"), \
         patch("fitcv.pipeline.retrieve_evidence_bundle", side_effect=_retrieve_evidence), \
         patch("fitcv.pipeline.run_cv_workflow", side_effect=_run_workflow), \
         patch("fitcv.pipeline.store_cv_version", side_effect=_store_cv):
        with pytest.raises(PipelineCancelled):
            run_pipeline(
                str(tmp_path / "jobs.json"),
                config_path=".env.yaml",
                run_id="run-cancel-1",
                start_stage="cv_generation",
                checkpoint_payload=checkpoint_payload,
                cancellation_check=lambda: cancelled,
            )

    assert stored_urls == [ranked_jobs[0]["job_url"]]
    assert workflow_urls == [ranked_jobs[0]["job_url"]]
    assert ranked_jobs[2]["job_url"] not in prep_urls
    assert ranked_jobs[3]["job_url"] not in prep_urls


def test_run_pipeline_cv_generation_enforces_bounded_backpressure_multi_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, profile, ranked_jobs, checkpoint_payload = _build_streaming_cv_test_fixture(
        tmp_path, monkeypatch, job_count=6, concurrency=2
    )
    first_four_urls = {job["job_url"] for job in ranked_jobs[:4]}
    gen_entered_count = 0
    gen_two_entered = threading.Event()
    prep_four_done = threading.Event()
    release_generation = threading.Event()
    prep_started: list[str] = []
    prep_done: list[str] = []
    state_lock = threading.Lock()

    def _retrieve_evidence(_profile: dict[str, Any], job_ctx: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        url = str(job_ctx.get("job_url") or "")
        with state_lock:
            prep_started.append(url)
            prep_done.append(url)
            if len(prep_done) == 4:
                prep_four_done.set()
        return {"selected_evidence": [], "evidence_selection_summary": {}}

    def _run_workflow(*, job: dict[str, Any], artifact_dir: Path, **_kwargs: Any) -> dict[str, Any]:
        nonlocal gen_entered_count
        url = str(job["job_url"])
        with state_lock:
            gen_entered_count += 1
            if gen_entered_count == 2:
                gen_two_entered.set()
        if url in {ranked_jobs[0]["job_url"], ranked_jobs[1]["job_url"]}:
            assert release_generation.wait(timeout=5.0)
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": f"# Candidate\n## Summary\nMulti-slot {url}\n",
            "check_errors": [],
            "pdf_status": "not_started",
            "render_acceptance": {},
        }

    stored_urls: list[str] = []
    pipeline_result_holder: dict[str, Any] = {}
    pipeline_errors: list[BaseException] = []

    def _runner() -> None:
        try:
            with patch("fitcv.pipeline.load_config", return_value=config), \
                 patch("fitcv.pipeline.load_profile_yaml", return_value=profile), \
                 patch("fitcv.pipeline.load_candidate_profile"), \
                 patch("fitcv.pipeline.retrieve_evidence_bundle", side_effect=_retrieve_evidence), \
                 patch("fitcv.pipeline.run_cv_workflow", side_effect=_run_workflow), \
                 patch("fitcv.pipeline.store_cv_version", side_effect=lambda v, _c: stored_urls.append(str(v["job_url"]))):
                pipeline_result_holder["result"] = run_pipeline(
                    str(tmp_path / "jobs.json"),
                    config_path=".env.yaml",
                    run_id="run-backpressure-multi-1",
                    start_stage="cv_generation",
                    checkpoint_payload=checkpoint_payload,
                )
        except BaseException as exc:  # pragma: no cover
            pipeline_errors.append(exc)

    worker = threading.Thread(target=_runner)
    worker.start()
    try:
        assert gen_two_entered.wait(timeout=5.0)
        assert prep_four_done.wait(timeout=5.0)
        time.sleep(0.05)
        with state_lock:
            bounded_snapshot = list(prep_started)
        assert len(bounded_snapshot) == 4
        assert set(bounded_snapshot) == first_four_urls
    finally:
        release_generation.set()
        worker.join(timeout=10.0)

    assert not worker.is_alive()
    assert not pipeline_errors
    result = pipeline_result_holder["result"]
    assert len(stored_urls) == 6
    assert [row["job_url"] for row in result["checkpoint_payload"]["cv_results"]] == [
        job["job_url"] for job in ranked_jobs
    ]


def test_indexed_cv_reuse_pdf_fast_path_rerender_and_failure_detachment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import datetime
    import shutil
    import sqlite3
    from fitcv.candidate import attach_managed_candidate_profile_provenance, converge_candidate_profile_for_runtime
    from fitcv.cv_generator import build_markdown_render_proof_identity
    from fitcv.evidence import build_evidence_projection
    from fitcv.config import load_config
    from fitcv.pipeline import (
        _build_candidate_reuse_identity,
        _build_ranking_cv_handoff_for_analysis,
        _build_single_direct_cv_generation_input,
        _build_stage_config_fingerprint,
        _build_stage_policy_fingerprint,
    )
    from fitcv.reuse_law_engine import build_indexed_reuse_envelope, build_indexed_reuse_key
    from fitcv_cp.models import PipelineRun, RunStatus

    db_path = tmp_path / "cv_reuse_pdf_lifecycle.sqlite3"
    profile_path = tmp_path / "candidate.yaml"
    profile_path.write_text("name: Test Candidate\n", encoding="utf-8")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    monkeypatch.setenv("FITCV_CANDIDATE_PROFILE_PATH", str(profile_path))
    sqlite_store.initialize_control_plane_database(db_path, profile_path)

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
                "ranking": {"enabled": False},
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
    profile = attach_managed_candidate_profile_provenance(
        _minimal_profile(),
        candidate_profile_id="cand-pdf-reuse",
        revision="1",
        checksum="chk-pdf-reuse",
    )
    raw_fp = hashlib.sha256(b"Build SQL and Python pipelines.").hexdigest()
    job = {
        **_minimal_job(),
        "description": "Build SQL and Python pipelines.",
        "description_cleaned": "Build SQL and Python pipelines.",
        "raw_job_fingerprint": raw_fp,
        "canonical_job_identity": raw_fp,
    }
    created_runs = [
        "run-seed-fp",
        "run-src-valid", "run-target-valid",
        "run-src-obsolete", "run-target-obsolete",
        "run-src-corrupt", "run-target-corrupt",
        "run-src-render-fail", "run-target-render-fail",
        "run-src-persist-fail", "run-target-persist-fail",
    ]
    markdown = "# Test Candidate\n## Experience\nBuilt SQL data pipelines.\n## Skills\nSQL, Python\n"
    markdown_sha = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    valid_pdf = b"%PDF-1.7\nvalid-fast-path\n%%EOF\n"
    rerendered_pdf = b"%PDF-1.7\nrerendered-from-exact-markdown\n%%EOF\n"

    def _valid_proof_for(pdf_data: bytes, *, renderer_override: dict[str, Any] | None = None) -> dict[str, Any]:
        ident = build_markdown_render_proof_identity(markdown, config)
        if renderer_override:
            ident.update(renderer_override)
        return {
            **ident,
            "render_status": "pass",
            "renderer_status": "rendered",
            "page_count": 1,
            "page_fit_status": "pass",
            "artifact_checksum": hashlib.sha256(pdf_data).hexdigest(),
            "content_sha256": markdown_sha,
            "native_page_geometry": "A4",
            "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
        }

    def _ensure_run_and_job(run_id: str, run_job_id: str) -> None:
        now = datetime.datetime(2026, 4, 1, 12, 0, tzinfo=datetime.timezone.utc)
        sqlite_store.insert_run(
            PipelineRun(
                run_id=run_id,
                run_name=run_id,
                status=RunStatus.SUCCEEDED,
                status_detail="succeeded",
                triggered_by="test",
                trigger_source="test",
                created_at=now,
                started_at=now,
                finished_at=now,
                jobs_path="jobs.json",
                config_path="config.yaml",
            )
        )
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                """INSERT INTO run_jobs (
                    run_job_id, run_id, source_index, source_fingerprint,
                    source_snapshot_json, source_url, title, current_stage_id
                ) VALUES (?, ?, 0, ?, '{}', ?, 'Data Engineer', 'cv-generation')""",
                (run_job_id, run_id, f"src-{run_job_id}", job["job_url"]),
            )
            conn.commit()
        finally:
            conn.close()

    def _run_reuse_pipeline(
        *,
        run_id: str,
        run_job_id: str,
        render_side_effect: Any = None,
        workflow_override: Any = None,
        store_side_effect: Any | None = None,
    ) -> tuple[dict[str, Any], MagicMock]:
        _ensure_run_and_job(run_id, run_job_id)
        ai_scorer = MagicMock(
            return_value=[
                {
                    "job_url": job["job_url"],
                    "ai_score": 0.9,
                    "fit_label": "strong",
                    "score_reasoning": "Grounded SQL + Python match.",
                    "matched_strengths": ["SQL"],
                    "key_risks": [],
                }
            ]
        )
        wf_mock = (
            MagicMock(side_effect=workflow_override)
            if workflow_override is not None
            else MagicMock(side_effect=AssertionError("workflow must not run on indexed reuse"))
        )
        mock_render = MagicMock(side_effect=render_side_effect)
        real_store = sqlite_store.insert_cv_version_row

        def _store_wrapper(record: dict[str, Any], cfg: dict[str, Any]) -> None:
            if store_side_effect is not None:
                store_side_effect(record, cfg, real_store)
                return
            real_store(record)

        envelope = {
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
                "candidate_query_signature": "sig-pdf-reuse",
                "candidate_query_contract_fingerprint": "contract-pdf-reuse",
            },
        }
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
            patch("fitcv.pipeline.run_vector_search", return_value=envelope),
            patch("fitcv.pipeline.run_ai_scoring", ai_scorer),
            patch("fitcv.pipeline.store_final_ranking"),
            patch("fitcv.pipeline.run_cv_workflow", wf_mock),
            patch("fitcv.pipeline.render_cv_native_acceptance", mock_render),
            patch("fitcv.pipeline.store_cv_version", side_effect=_store_wrapper),
        ):
            res = run_pipeline(
                "data/sample_jobs.json",
                config_path=".env.yaml",
                config=config,
                run_id=run_id,
                run_job_ids=[run_job_id],
            )
        return res, mock_render

    def _seed_workflow(*, artifact_dir: Path, **_kwargs: Any) -> dict[str, Any]:
        pdf_path = Path(artifact_dir) / "cv.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(valid_pdf)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "revision_count": 1,
            "revision_budget": 2,
            "termination_reason": "validator_pass",
            "cv_markdown": markdown,
            "check_errors": [],
            "pdf_status": "accepted",
            "input_fingerprint": "wf-fp",
            "render_acceptance": {
                **_valid_proof_for(valid_pdf),
                "artifact_pdf_path": str(pdf_path),
            },
        }

    def _canonical_rerender(md: str, _cfg: dict[str, Any], *, output_dir: Path, artifact_name: str = "cv", markdown_native: bool = False) -> dict[str, Any]:
        assert md == markdown
        assert markdown_native is True
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        out_pdf = Path(output_dir) / f"{artifact_name}.pdf"
        out_pdf.write_bytes(rerendered_pdf)
        return {**_valid_proof_for(rerendered_pdf), "artifact_pdf_path": str(out_pdf)}

    try:
        # Derive exact pipeline identity tuple from an initial seed run, then clear it.
        _run_reuse_pipeline(
            run_id="run-seed-fp",
            run_job_id="rj-seed-fp",
            workflow_override=_seed_workflow,
        )
        seed_ver = sqlite_store.list_cv_versions("rj-seed-fp")[0]
        fp = str(seed_ver["cv_generation_input_fingerprint"])
        cand_id = str(seed_ver["source_profile_revision"])
        cfg_fp = str(seed_ver["source_settings_revision"])
        input_checksum_val = str(seed_ver["input_checksum"])
        input_snapshot_val = json.loads(str(seed_ver["input_snapshot_json"] or "{}"))
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("DELETE FROM cv_versions WHERE version_id=?", (seed_ver["version_id"],))
            conn.commit()
        finally:
            conn.close()

        def _seed_source_version(
            run_id: str,
            run_job_id: str,
            version_id: str,
            *,
            pdf_bytes: bytes | None,
            pdf_checksum: str | None = None,
            pdf_length: int | None = None,
            render_proof: dict[str, Any] | None,
            pdf_status: str = "generated",
        ) -> None:
            now = datetime.datetime(2026, 4, 1, 12, 0, tzinfo=datetime.timezone.utc)
            _ensure_run_and_job(run_id, run_job_id)
            qw: dict[str, Any] = {
                "artifact_version_id": version_id,
                "content_checksum": markdown_sha,
                "evidence_state": "passed" if render_proof and pdf_bytes else "missing",
            }
            if render_proof is not None:
                qw["render_proof"] = render_proof
            sqlite_store.insert_cv_version_row(
                {
                    "version_id": version_id,
                    "run_id": run_id,
                    "run_job_id": run_job_id,
                    "job_url": job["job_url"],
                    "fit_classification": "strong",
                    "generated_at": now.isoformat(),
                    "generation_status": "generated",
                    "submission_clearance": "eligible",
                    "cv_generation_model": "test-model",
                    "cv_prompt_version": "v1",
                    "cv_markdown": markdown,
                    "cv_generation_input_fingerprint": fp,
                    "cv_generation_reuse_status": "fresh_compute",
                    "source_profile_revision": cand_id,
                    "source_settings_revision": cfg_fp,
                    "input_snapshot_json": input_snapshot_val,
                    "input_checksum": input_checksum_val,
                    "quality_warnings_json": json.dumps(qw),
                    "pdf_status": pdf_status,
                    "pdf_filename": f"{version_id}.pdf" if pdf_bytes is not None else None,
                    "pdf_media_type": "application/pdf" if pdf_bytes is not None else None,
                    "pdf_content_blob": pdf_bytes,
                    "pdf_content_length": pdf_length if pdf_length is not None else (len(pdf_bytes) if pdf_bytes is not None else None),
                    "pdf_content_checksum": pdf_checksum if pdf_checksum is not None else (hashlib.sha256(pdf_bytes).hexdigest() if pdf_bytes is not None else None),
                }
            )
        # 1. Valid-proof fast path: no rerender call, durable PDF published & eligible.
        _seed_source_version(
            "run-src-valid", "rj-src-valid", "cv-src-valid",
            pdf_bytes=valid_pdf, render_proof=_valid_proof_for(valid_pdf),
        )
        res_fast, mock_render_fast = _run_reuse_pipeline(
            run_id="run-target-valid", run_job_id="rj-target-valid", render_side_effect=_canonical_rerender,
        )
        mock_render_fast.assert_not_called()
        fast_ver = sqlite_store.list_cv_versions("rj-target-valid")[0]
        assert fast_ver["generation_status"] == "generated"
        assert fast_ver["pdf_status"] == "generated"
        assert fast_ver["submission_clearance"] == "eligible"
        assert sqlite_store.get_cv_pdf_download(fast_ver["version_id"])["content"] == valid_pdf
        assert res_fast["cvs_generated"] == 1

        # Invalidate valid source so subsequent cases select their own seeded source row.
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE cv_versions SET submission_clearance='blocked' WHERE version_id IN ('cv-src-valid', ?)", (fast_ver["version_id"],))
            conn.commit()

        # 2. Obsolete renderer proof: routes exact Markdown through canonical renderer, persists new PDF & proof.
        _seed_source_version(
            "run-src-obsolete", "rj-src-obsolete", "cv-src-obsolete",
            pdf_bytes=valid_pdf,
            render_proof=_valid_proof_for(valid_pdf, renderer_override={"template_sha256": "f" * 64}),
        )
        res_obs, mock_render_obs = _run_reuse_pipeline(
            run_id="run-target-obsolete", run_job_id="rj-target-obsolete", render_side_effect=_canonical_rerender,
        )
        mock_render_obs.assert_called_once()
        obs_ver = sqlite_store.list_cv_versions("rj-target-obsolete")[0]
        assert obs_ver["generation_status"] == "generated", (
            f"pdf_error_code={obs_ver.get('pdf_error_code')!r}, "
            f"pdf_error_message={obs_ver.get('pdf_error_message')!r}"
        )
        assert obs_ver["pdf_status"] == "generated"
        assert obs_ver["submission_clearance"] == "eligible"
        assert sqlite_store.get_cv_pdf_download(obs_ver["version_id"])["content"] == rerendered_pdf
        assert res_obs["cvs_generated"] == 1

        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE cv_versions SET submission_clearance='blocked' WHERE version_id IN ('cv-src-obsolete', ?)", (obs_ver["version_id"],))
            conn.commit()

        # 3. Missing/corrupt PDF bytes even with valid-looking proof: must rerender & persist.
        _seed_source_version(
            "run-src-corrupt", "rj-src-corrupt", "cv-src-corrupt",
            pdf_bytes=b"%PDF-1.7\ncorrupted-bytes",
            pdf_checksum=hashlib.sha256(valid_pdf).hexdigest(),
            pdf_length=len(valid_pdf),
            render_proof=_valid_proof_for(valid_pdf),
        )
        res_corrupt, mock_render_corrupt = _run_reuse_pipeline(
            run_id="run-target-corrupt", run_job_id="rj-target-corrupt", render_side_effect=_canonical_rerender,
        )
        mock_render_corrupt.assert_called_once()
        corrupt_ver = sqlite_store.list_cv_versions("rj-target-corrupt")[0]
        assert corrupt_ver["generation_status"] == "generated"
        assert corrupt_ver["pdf_status"] == "generated"
        assert corrupt_ver["submission_clearance"] == "eligible"
        assert sqlite_store.get_cv_pdf_download(corrupt_ver["version_id"])["content"] == rerendered_pdf

        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE cv_versions SET submission_clearance='blocked' WHERE version_id IN ('cv-src-corrupt', ?)", (corrupt_ver["version_id"],))
            conn.commit()

        # 4. Render failure when source PDF proof mismatches: retains Markdown draft, blocks clearance,
        # does not report generated/accepted, and detaches stale PDF on source row while preserving historical bytes.
        _seed_source_version(
            "run-src-render-fail", "rj-src-render-fail", "cv-src-render-fail",
            pdf_bytes=valid_pdf,
            render_proof=_valid_proof_for(valid_pdf, renderer_override={"template_sha256": "e" * 64}),
        )
        res_rfail, mock_render_rfail = _run_reuse_pipeline(
            run_id="run-target-render-fail",
            run_job_id="rj-target-render-fail",
            render_side_effect=RuntimeError("xelatex unavailable"),
        )
        mock_render_rfail.assert_called_once()
        assert res_rfail["cvs_generated"] == 0
        assert res_rfail["cv_generation_debug_records"][0]["status"] == "pdf_failed"
        rfail_ver = sqlite_store.list_cv_versions("rj-target-render-fail")[0]
        assert rfail_ver["generation_status"] == "pdf_failed"
        assert rfail_ver["pdf_status"] == "failed"
        assert rfail_ver["submission_clearance"] == "blocked"
        assert sqlite_store.get_cv_download(rfail_ver["version_id"])["content"].decode("utf-8") == markdown
        assert sqlite_store.get_cv_pdf_download(rfail_ver["version_id"]) is None
        # Source stale PDF is detached while historical bytes remain preserved.
        src_rfail_ver = sqlite_store.list_cv_versions("rj-src-render-fail")[0]
        assert src_rfail_ver["generation_status"] == "pdf_failed"
        assert src_rfail_ver["pdf_status"] == "failed"
        assert src_rfail_ver["submission_clearance"] == "blocked"
        assert sqlite_store.get_cv_pdf_download("cv-src-render-fail") is None
        with sqlite3.connect(db_path) as conn:
            hist_blob = conn.execute("SELECT pdf_content_blob FROM cv_versions WHERE version_id='cv-src-render-fail'").fetchone()[0]
        assert bytes(hist_blob) == valid_pdf

        # 5. Durable PDF persistence failure after successful rerender: blocks clearance, preserves draft,
        # does not report generated/accepted, and detaches stale PDF on source row.
        _seed_source_version(
            "run-src-persist-fail", "rj-src-persist-fail", "cv-src-persist-fail",
            pdf_bytes=valid_pdf,
            render_proof=_valid_proof_for(valid_pdf, renderer_override={"template_sha256": "1" * 64}),
        )

        def _fail_pdf_store(record: dict[str, Any], _cfg: dict[str, Any], real_store: Any) -> None:
            if record.get("pdf_content_blob") is not None:
                raise sqlite3.OperationalError("pdf blob write failed")
            real_store(record)

        res_pfail, mock_render_pfail = _run_reuse_pipeline(
            run_id="run-target-persist-fail",
            run_job_id="rj-target-persist-fail",
            render_side_effect=_canonical_rerender,
            store_side_effect=_fail_pdf_store,
        )
        mock_render_pfail.assert_called_once()
        assert res_pfail["cvs_generated"] == 0
        assert res_pfail["cv_generation_debug_records"][0]["status"] == "pdf_failed"
        pfail_ver = sqlite_store.list_cv_versions("rj-target-persist-fail")[0]
        assert pfail_ver["generation_status"] == "pdf_failed"
        assert pfail_ver["pdf_status"] == "failed"
        assert pfail_ver["pdf_error_code"] == "pdf_persistence_failed"
        assert pfail_ver["submission_clearance"] == "blocked"
        assert sqlite_store.get_cv_download(pfail_ver["version_id"])["content"].decode("utf-8") == markdown
        assert sqlite_store.get_cv_pdf_download(pfail_ver["version_id"]) is None
        src_pfail_ver = sqlite_store.list_cv_versions("rj-src-persist-fail")[0]
        assert src_pfail_ver["generation_status"] == "pdf_failed"
        assert src_pfail_ver["submission_clearance"] == "blocked"
        assert sqlite_store.get_cv_pdf_download("cv-src-persist-fail") is None
    finally:
        for rid in created_runs:
            shutil.rmtree(Path("artifacts") / f"live_run_{rid}", ignore_errors=True)


class _OrderedSet(set):
    def __init__(self, items: list[Any]) -> None:
        super().__init__(items)
        self._items = list(items)

    def __iter__(self):
        return iter(self._items)


def test_run_pipeline_cv_generation_propagates_cancellation_and_wakes_scheduler_promptly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, profile, ranked_jobs, checkpoint_payload = _build_streaming_cv_test_fixture(
        tmp_path, monkeypatch, job_count=2, concurrency=1
    )
    cancelled = threading.Event()
    workflow_entered = threading.Event()
    saw_cancellation_callback = False

    def _run_workflow(
        *,
        job: dict[str, Any],
        artifact_dir: Path,
        cancellation_callback: Any = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        nonlocal saw_cancellation_callback
        saw_cancellation_callback = cancellation_callback is not None
        workflow_entered.set()
        while not cancelled.is_set():
            time.sleep(0.01)
        if cancellation_callback is not None:
            cancellation_callback()
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": f"# Candidate\n## Summary\n{job['job_url']}\n",
            "check_errors": [],
            "pdf_status": "not_started",
            "render_acceptance": {},
        }

    stored_urls: list[str] = []
    started = time.monotonic()
    timer = threading.Timer(0.08, cancelled.set)

    with patch("fitcv.pipeline.load_config", return_value=config), \
         patch("fitcv.pipeline.load_profile_yaml", return_value=profile), \
         patch("fitcv.pipeline.load_candidate_profile"), \
         patch("fitcv.pipeline.retrieve_evidence_bundle", return_value={"selected_evidence": [], "evidence_selection_summary": {}}), \
         patch("fitcv.pipeline.run_cv_workflow", side_effect=_run_workflow), \
         patch("fitcv.pipeline.store_cv_version", side_effect=lambda v, _c: stored_urls.append(str(v["job_url"]))):
        timer.start()
        try:
            with pytest.raises(PipelineCancelled):
                run_pipeline(
                    str(tmp_path / "jobs.json"),
                    config_path=".env.yaml",
                    run_id="run-cancel-wakeup-1",
                    start_stage="cv_generation",
                    checkpoint_payload=checkpoint_payload,
                    cancellation_check=cancelled.is_set,
                )
        finally:
            timer.cancel()

    elapsed = time.monotonic() - started
    assert workflow_entered.is_set()
    assert saw_cancellation_callback is True
    assert stored_urls == []
    assert elapsed < 1.5


def test_run_pipeline_cv_generation_scheduler_poll_does_not_wait_full_heartbeat_interval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, profile, ranked_jobs, checkpoint_payload = _build_streaming_cv_test_fixture(
        tmp_path, monkeypatch, job_count=1, concurrency=1
    )
    cancelled = threading.Event()
    workflow_entered = threading.Event()
    release_workflow = threading.Event()

    def _run_workflow(*, job: dict[str, Any], artifact_dir: Path, **_kwargs: Any) -> dict[str, Any]:
        workflow_entered.set()
        assert release_workflow.wait(timeout=3.0)
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": f"# Candidate\n## Summary\n{job['job_url']}\n",
            "check_errors": [],
            "pdf_status": "not_started",
            "render_acceptance": {},
        }

    wait_timeouts: list[float | None] = []
    from fitcv import pipeline as pipeline_module

    real_wait = pipeline_module.wait

    def _recording_wait(fs: Any, timeout: float | None = None, return_when: Any = None):
        wait_timeouts.append(timeout)
        return real_wait(fs, timeout=timeout, return_when=return_when)

    def _trigger_cancel_then_release() -> None:
        assert workflow_entered.wait(timeout=2.0)
        time.sleep(0.05)
        cancelled.set()
        time.sleep(0.25)
        release_workflow.set()

    trigger = threading.Thread(target=_trigger_cancel_then_release)
    trigger.start()
    started = time.monotonic()
    stored_urls: list[str] = []
    try:
        with patch("fitcv.pipeline.load_config", return_value=config), \
             patch("fitcv.pipeline.load_profile_yaml", return_value=profile), \
             patch("fitcv.pipeline.load_candidate_profile"), \
             patch("fitcv.pipeline.retrieve_evidence_bundle", return_value={"selected_evidence": [], "evidence_selection_summary": {}}), \
             patch("fitcv.pipeline.run_cv_workflow", side_effect=_run_workflow), \
             patch("fitcv.pipeline.store_cv_version", side_effect=lambda v, _c: stored_urls.append(str(v["job_url"]))), \
             patch("fitcv.pipeline.wait", side_effect=_recording_wait):
            with pytest.raises(PipelineCancelled):
                run_pipeline(
                    str(tmp_path / "jobs.json"),
                    config_path=".env.yaml",
                    run_id="run-cancel-poll-1",
                    start_stage="cv_generation",
                    checkpoint_payload=checkpoint_payload,
                    cancellation_check=cancelled.is_set,
                )
    finally:
        release_workflow.set()
        trigger.join(timeout=2.0)

    elapsed = time.monotonic() - started
    assert elapsed < 1.5
    assert stored_urls == []
    assert wait_timeouts
    assert all(t is not None and t <= 0.25 for t in wait_timeouts)


def test_run_pipeline_cv_generation_settles_completed_futures_deterministically_on_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, profile, ranked_jobs, checkpoint_payload = _build_streaming_cv_test_fixture(
        tmp_path, monkeypatch, job_count=5, concurrency=3
    )
    job_1_url, job_2_url, job_3_url, job_4_url, job_5_url = (job["job_url"] for job in ranked_jobs)
    first_three_entered = threading.Barrier(3, timeout=3.0)
    all_three_started = threading.Event()
    entered_count = 0
    entered_lock = threading.Lock()
    cancelled = threading.Event()
    stored_urls: list[str] = []
    store_lock = threading.Lock()

    def _run_workflow(
        *,
        job: dict[str, Any],
        artifact_dir: Path,
        cancellation_callback: Any = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        nonlocal entered_count
        url = str(job["job_url"])
        with entered_lock:
            entered_count += 1
            if entered_count == 3:
                all_three_started.set()
        first_three_entered.wait()
        if url == job_2_url:
            time.sleep(0.05)
            cancelled.set()
            if cancellation_callback is not None:
                cancellation_callback()
            raise PipelineCancelled("job 2 cancelled")
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
        return {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": f"# Candidate\n## Summary\nSettled {url}\n",
            "check_errors": [],
            "pdf_status": "not_started",
            "render_acceptance": {},
        }

    from fitcv import pipeline as pipeline_module

    real_wait = pipeline_module.wait

    def _cancelled_first_batch_wait(fs: Any, timeout: float | None = None, return_when: Any = None):
        pending = set(fs)
        observed_done: set[Any] = set()
        while pending:
            done, pending = real_wait(pending, timeout=timeout, return_when=return_when)
            observed_done.update(done)
            completed_generation = False
            for future in done:
                if future.cancelled():
                    continue
                try:
                    outcome = future.result()
                except PipelineCancelled:
                    completed_generation = True
                    break
                if isinstance(outcome, dict) and (
                    "should_continue" in outcome or "_compute_exception" in outcome
                ):
                    completed_generation = True
                    break
            if completed_generation:
                assert all_three_started.wait(timeout=3.0)
                done, not_done = real_wait(fs, timeout=2.0, return_when=pipeline_module.ALL_COMPLETED)
                ordered = sorted(done, key=lambda f: 0 if f.exception() is not None else 1)
                return _OrderedSet(ordered), not_done
            if not done:
                return _OrderedSet(observed_done), pending
        return _OrderedSet(observed_done), set()

    def _store_cv(version: dict[str, Any], _cfg: dict[str, Any]) -> None:
        with store_lock:
            stored_urls.append(str(version["job_url"]))

    with patch("fitcv.pipeline.load_config", return_value=config), \
         patch("fitcv.pipeline.load_profile_yaml", return_value=profile), \
         patch("fitcv.pipeline.load_candidate_profile"), \
         patch("fitcv.pipeline.retrieve_evidence_bundle", return_value={"selected_evidence": [], "evidence_selection_summary": {}}), \
         patch("fitcv.pipeline.run_cv_workflow", side_effect=_run_workflow), \
         patch("fitcv.pipeline.store_cv_version", side_effect=_store_cv), \
         patch("fitcv.pipeline.wait", side_effect=_cancelled_first_batch_wait):
        with pytest.raises(PipelineCancelled):
            run_pipeline(
                str(tmp_path / "jobs.json"),
                config_path=".env.yaml",
                run_id="run-cancel-deterministic-1",
                start_stage="cv_generation",
                checkpoint_payload=checkpoint_payload,
                cancellation_check=cancelled.is_set,
            )

    assert stored_urls == [job_1_url, job_3_url]
    assert job_4_url not in stored_urls
    assert job_5_url not in stored_urls


def test_run_pipeline_reused_cv_pdf_rerender_honors_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import datetime
    import sqlite3
    from fitcv.agentic_cv_generation import build_cv_generation_input_fingerprint
    from fitcv.evidence import build_evidence_projection
    from fitcv.pipeline import _prepare_stage_reuse_context
    from fitcv.reuse_law_engine import build_indexed_reuse_envelope
    from fitcv_cp.models import PipelineRun, RunStatus

    db_path = tmp_path / "cancel_reused_render.sqlite3"
    profile_path = tmp_path / "candidate.yaml"
    profile_path.write_text("name: Test Candidate\n", encoding="utf-8")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))
    monkeypatch.setenv("FITCV_CANDIDATE_PROFILE_PATH", str(profile_path))
    sqlite_store.initialize_control_plane_database(db_path, profile_path)

    config, profile, ranked_jobs, checkpoint_payload = _build_streaming_cv_test_fixture(
        tmp_path, monkeypatch, job_count=1, concurrency=1
    )
    config["reuse"] = {
        "enrich": {"enabled": False},
        "ranking": {"enabled": False},
        "cv_generation": {"enabled": True, "source_scope": "succeeded_or_checkpointed", "match_mode": "exact"},
    }
    config["cv"]["workflow"] = {"max_rounds": 1, "regenerate": False}
    job = ranked_jobs[0]
    markdown = "# Test Candidate\n## Experience\nBuilt Python pipelines.\n## Skills\nPython\n"
    now = datetime.datetime(2026, 4, 1, 12, 0, tzinfo=datetime.timezone.utc)

    sqlite_store.insert_run(
        PipelineRun(
            run_id="run-src-cancel-rerender",
            run_name="run-src-cancel-rerender",
            status=RunStatus.SUCCEEDED,
            status_detail="succeeded",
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
        conn.execute(
            """INSERT INTO run_jobs (
                run_job_id, run_id, source_index, source_fingerprint,
                source_snapshot_json, source_url, title, current_stage_id
            ) VALUES ('rj-src-cancel', 'run-src-cancel-rerender', 0, 'src-cancel', '{}', ?, 'Data Engineer 1', 'cv-generation')""",
            (job["job_url"],),
        )
        conn.commit()

    converged = converge_candidate_profile_for_runtime(profile)
    ev_proj = build_evidence_projection(converged)
    analysis_ready, _ = _build_direct_cv_generation_inputs([job], profile, config)
    fp = build_cv_generation_input_fingerprint(analysis_ready[0], config)["fingerprint"]
    reuse_ctx = _prepare_stage_reuse_context(
        config,
        stage="cv_generation",
        profile=converged,
        evidence_projection=ev_proj,
    )
    reuse_key = reuse_ctx.expected_key(fp, scope="succeeded_or_checkpointed")
    assert reuse_key is not None
    sqlite_store.insert_cv_version_row(
        {
            "version_id": "cv-src-cancel-rerender",
            "run_id": "run-src-cancel-rerender",
            "run_job_id": "rj-src-cancel",
            "job_url": job["job_url"],
            "fit_classification": "strong",
            "generated_at": now.isoformat(),
            "generation_status": "generated",
            "submission_clearance": "eligible",
            "cv_generation_model": "test-model",
            "cv_prompt_version": "v1",
            "cv_markdown": markdown,
            "cv_generation_input_fingerprint": fp,
            "cv_generation_reuse_status": "fresh_compute",
            "source_profile_revision": reuse_ctx.candidate_identity,
            "source_settings_revision": reuse_ctx.config_fingerprint,
            "input_snapshot_json": {"reuse_identity": build_indexed_reuse_envelope(reuse_key)},
            "input_checksum": reuse_key.reuse_key,
            "quality_warnings_json": json.dumps({"warnings": []}),
            "pdf_status": "pending",
        }
    )

    cancelled = False
    render_calls: list[str] = []

    def _cancel_during_lookup() -> bool:
        return cancelled

    from fitcv.pipeline import build_markdown_render_proof_identity as real_build_md_identity

    def _build_md_identity_and_cancel(*args: Any, **kwargs: Any):
        nonlocal cancelled
        cancelled = True
        return real_build_md_identity(*args, **kwargs)

    with patch("fitcv.pipeline.load_config", return_value=config), \
         patch("fitcv.pipeline.load_profile_yaml", return_value=profile), \
         patch("fitcv.pipeline.load_candidate_profile"), \
         patch("fitcv.pipeline.retrieve_evidence_bundle", return_value={"selected_evidence": [], "evidence_selection_summary": {}}), \
         patch("fitcv.pipeline.build_markdown_render_proof_identity", side_effect=_build_md_identity_and_cancel), \
         patch("fitcv.pipeline.render_cv_native_acceptance", side_effect=lambda md, *_a, **_k: render_calls.append(md) or {}), \
         patch("fitcv.pipeline.store_cv_version"):
        with pytest.raises(PipelineCancelled):
            run_pipeline(
                str(tmp_path / "jobs.json"),
                config_path=".env.yaml",
                run_id="run-cancel-reused-render",
                start_stage="cv_generation",
                checkpoint_payload=checkpoint_payload,
                cancellation_check=_cancel_during_lookup,
            )

    assert render_calls == []
