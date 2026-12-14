"""
@meta
type: test
scope: unit
domain: tracker
covers:
  - create_cv_version_record: UUID4 version_id, ISO timestamp, full field presence
  - update_application_status: valid status accepted, notes preserved, invalid status raises ValueError
excludes:
  - control-plane sqlite persistence for cv_versions
tags:
  - fast
  - ci-safe
"""

import json
import uuid
from unittest.mock import MagicMock, patch

import pytest

from fitcv.tracker import create_cv_version_record, store_cv_version, update_application_status


# ── create_cv_version_record ──────────────────────────────────────────────────

def test_create_cv_version_record() -> None:
    record = create_cv_version_record(
        job_url="https://linkedin.com/jobs/view/123",
        run_id="test-run-123",
        enrichment_version="v1",
        vector_rank=5,
        ai_score=0.85,
        final_score=0.78,
        evidence_ids=["e1", "e2"],
        prompt_version="v1",
        cv_markdown="# CV",
        gap_summary={"matched": ["SQL"]},
        fit_classification="strong",
    )
    assert record["job_url"] == "https://linkedin.com/jobs/view/123"


def test_create_cv_version_record_sanitizes_render_proof_before_persistence() -> None:
    record = create_cv_version_record(
        job_url="https://linkedin.com/jobs/view/123",
        run_id="run-1",
        enrichment_version="v1",
        vector_rank=1,
        ai_score=0.9,
        final_score=0.8,
        evidence_ids=[],
        prompt_version="v1",
        cv_markdown="# CV",
        gap_summary={},
        fit_classification="strong",
        render_acceptance={
            "renderer_contract_version": "fitcv_native_render_v1",
            "render_status": "pass",
            "page_count": 1,
            "artifact_checksum": "a" * 64,
            "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89},
            "record_visibility_status": "pass",
            "error_message": "private diagnostic detail",
            "artifact_pdf_path": "C:/private/cv.pdf",
            "unknown_private_field": "candidate data",
        },
    )

    proof = json.loads(record["quality_warnings_json"])["render_proof"]
    assert proof["artifact_checksum"] == "a" * 64
    assert proof["page_geometry"] == {"pages": 1, "width": 595.28, "height": 841.89}
    assert proof["record_visibility_status"] == "pass"
    assert "error_message" not in proof
    assert "artifact_pdf_path" not in proof
    assert "unknown_private_field" not in proof


def test_create_cv_version_record_preserves_run_job_id() -> None:
    record = create_cv_version_record(
        job_url="https://linkedin.com/jobs/view/123",
        run_id="run-1",
        run_job_id="run-job-1",
        enrichment_version="v1",
        vector_rank=1,
        ai_score=0.9,
        final_score=0.8,
        evidence_ids=[],
        prompt_version="v1",
        cv_markdown="# CV",
        gap_summary={},
        fit_classification="strong",
    )

    assert record["run_job_id"] == "run-job-1"
    assert "version_id" in record
    assert "generated_at" in record


def test_create_cv_version_record_uuid_format() -> None:
    """version_id must be a valid UUID string."""
    record = create_cv_version_record(
        job_url="https://linkedin.com/jobs/view/123",
        run_id="test-run-123",
        enrichment_version="v1", vector_rank=1, ai_score=0.9,
        final_score=0.85, evidence_ids=[], prompt_version="v1",
        cv_markdown="# CV", gap_summary={}, fit_classification="strong",
    )
    uuid.UUID(record["version_id"])  # raises ValueError if not valid UUID


def test_create_cv_version_record_has_timestamp() -> None:
    record = create_cv_version_record(
        job_url="https://linkedin.com/jobs/view/123",
        run_id="test-run-123",
        enrichment_version="v1", vector_rank=1, ai_score=0.9,
        final_score=0.85, evidence_ids=[], prompt_version="v1",
        cv_markdown="# CV", gap_summary={}, fit_classification="strong",
    )
    assert record["generated_at"] is not None


def test_create_cv_version_record_contains_all_fields() -> None:
    """Record must contain all schema fields."""
    record = create_cv_version_record(
        job_url="https://linkedin.com/jobs/view/123",
        run_id="test-run-123",
        enrichment_version="v2", vector_rank=3, ai_score=0.7,
        final_score=0.65, evidence_ids=["e1"], prompt_version="v2",
        cv_markdown="# Jane Doe\n## Skills\nSQL",
        gap_summary={"matched": ["SQL"], "missing": []},
        fit_classification="stretch",
    )
    expected_fields = {
        "version_id", "job_url", "enrichment_version", "vector_rank",
        "ai_score", "final_score", "evidence_ids", "prompt_version",
        "cv_markdown", "gap_summary", "fit_classification", "generated_at",
    }
    assert expected_fields.issubset(record.keys())


def test_create_cv_version_record_evidence_ids_preserved() -> None:
    """evidence_ids list must be stored as-is."""
    evidence = ["ev-001", "ev-002", "ev-003"]
    record = create_cv_version_record(
        job_url="u", run_id="rid", enrichment_version="v1", vector_rank=1,
        ai_score=0.8, final_score=0.7, evidence_ids=evidence,
        prompt_version="v1", cv_markdown="# CV", gap_summary={},
        fit_classification="strong",
    )
    assert record["evidence_ids"] == evidence


def test_create_cv_version_record_includes_structured_cv_and_generation_metadata() -> None:
    structured_cv = {
        "schema_version": "cv_doc_v1",
        "sections": {"summary": {"text": "Grounded summary."}},
    }
    record = create_cv_version_record(
        job_url="u",
        run_id="rid",
        enrichment_version="v1",
        vector_rank=1,
        ai_score=0.8,
        final_score=0.7,
        evidence_ids=["ev-001"],
        prompt_version="v1",
        cv_markdown="# CV",
        gap_summary={},
        fit_classification="strong",
        cv_structured=structured_cv,
        cv_generation_model="cx/gpt-5.5",
        cv_prompt_version="cv_prompt_v3",
        trace_id="trace-1",
    )
    assert json.loads(record["cv_structured_json"]) == structured_cv
    assert record["cv_schema_version"] == "cv_doc_v1"
    assert record["cv_generation_model"] == "cx/gpt-5.5"
    assert record["cv_prompt_version"] == "cv_prompt_v3"
    assert json.loads(record["quality_warnings_json"])["trace_id"] == "trace-1"


def test_create_cv_version_record_persists_native_render_proof() -> None:
    render_proof = {"render_status": "pass", "page_count": 1, "page_fit_status": "pass"}
    record = create_cv_version_record(
        job_url="u",
        run_id="rid",
        enrichment_version="v1",
        vector_rank=1,
        ai_score=0.8,
        final_score=0.7,
        evidence_ids=["ev-001"],
        prompt_version="v1",
        cv_markdown="# CV",
        gap_summary={},
        fit_classification="strong",
        render_acceptance=render_proof,
    )

    assert json.loads(record["quality_warnings_json"])["render_proof"] == render_proof


def test_create_cv_version_record_preserves_failed_original_outcome_without_diagnostic() -> None:
    record = create_cv_version_record(
        job_url="u",
        run_id="rid",
        enrichment_version="v1",
        vector_rank=1,
        ai_score=0.8,
        final_score=0.7,
        evidence_ids=["ev-001"],
        prompt_version="v1",
        cv_markdown="# CV",
        gap_summary={},
        fit_classification="strong",
        original_outcome="validation_failed",
    )
    assert json.loads(record["quality_warnings_json"])["outcome"] == "failure"




def test_store_cv_version_uses_control_plane_store(tmp_path, monkeypatch) -> None:
    record = create_cv_version_record(
        job_url="https://example.com/job/1",
        run_id="rid-sqlite",
        enrichment_version="v1",
        vector_rank=1,
        ai_score=0.9,
        final_score=0.8,
        evidence_ids=["e1"],
        prompt_version="v1",
        cv_markdown="# CV",
        gap_summary={},
        fit_classification="strong",
        cv_structured={"schema_version": "cv_doc_v1", "sections": {"summary": {"text": "x"}}},
    )
    sqlite_path = tmp_path / "fitcv_cp.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(sqlite_path))
    from fitcv_cp import sqlite_store

    monkeypatch.setattr(sqlite_store, "get_backend_runtime", lambda: None)
    sqlite_store.initialize_control_plane_database(
        sqlite_path,
        tmp_path / "candidate-profile.yaml",
    )
    store_cv_version(record, {})

    rows = sqlite_store.list_cvs_for_run("rid-sqlite", None, project="", dataset="")
    matched = [row for row in rows if row.get("version_id") == record["version_id"]]
    assert len(matched) == 1


# ── update_application_status ─────────────────────────────────────────────────

def test_update_application_status_valid() -> None:
    record = update_application_status(
        job_url="https://linkedin.com/jobs/view/123", status="applied"
    )
    assert record["status"] == "applied"


def test_update_application_status_preserves_notes() -> None:
    record = update_application_status(
        job_url="https://linkedin.com/jobs/view/123",
        status="interview",
        notes="Phone screen scheduled",
    )
    assert record["notes"] == "Phone screen scheduled"


def test_update_application_status_rejects_invalid_status() -> None:
    """Status not in the configured enum must raise ValueError."""
    with pytest.raises(ValueError):
        update_application_status(
            job_url="https://linkedin.com/jobs/view/123", status="ghosted"
        )


def test_update_application_status_all_valid_statuses() -> None:
    """All documented status values must be accepted without error."""
    valid_statuses = ["applied", "not_applied", "interview", "rejected", "no_response"]
    for status in valid_statuses:
        record = update_application_status(
            job_url="https://linkedin.com/jobs/view/123", status=status
        )
        assert record["status"] == status


def test_update_application_status_has_tracker_id_and_timestamp() -> None:
    """Record must have a UUID tracker_id and an updated_at timestamp."""
    record = update_application_status(
        job_url="https://linkedin.com/jobs/view/123", status="applied"
    )
    assert "tracker_id" in record
    assert "updated_at" in record
    uuid.UUID(record["tracker_id"])  # raises if invalid UUID
