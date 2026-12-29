from fitcv.cv_generator import build_markdown_render_proof_identity
from fitcv.pipeline import _adapt_cv_workflow_result, _is_persistable_cv_generation_result


def test_workflow_adapter_preserves_markdown_and_review_verdict_without_structured_cv():
    adapted = _adapt_cv_workflow_result(
        {"outcome": "review_required", "verdict": "REVIEW_REQUIRED", "cv_markdown": "# CV\n", "check_errors": [], "warnings": ["Needs review"]},
        fit_classification="strong",
        selected_evidence=[{"evidence_id": "e-1"}],
    )

    assert adapted["status"] == "review_required"
    assert adapted["markdown_final"] == "# CV\n"
    assert adapted["structured_cv_final"] is None
    assert adapted["markdown_native"] is True
    assert adapted["validation"]["validator_verdict"] == "REVIEW_REQUIRED"
    assert adapted["evidence_used"] == [{"evidence_id": "e-1"}]
    assert _is_persistable_cv_generation_result(adapted)


def test_workflow_adapter_keeps_bounded_review_diagnostics_without_validator_text():
    adapted = _adapt_cv_workflow_result(
        {
            "outcome": "review_required",
            "reason": "quality_gate_failed",
            "verdict": "REVIEW_REQUIRED",
            "cv_markdown": "# CV\nprivate draft text",
            "check_errors": ["missing_required_section:Certificates", "private validator explanation"],
            "corrections": ["private correction text"],
            "revision_count": 3,
        },
        fit_classification="strong",
    )

    review = adapted["review_diagnostics"]
    assert review == {
        "verdict": "REVIEW_REQUIRED",
        "reason_code": "quality_gate_failed",
        "check_error_count": 2,
        "check_error_codes": ["missing_required_section:Certificates"],
        "revision_count": 3,
        "revision_budget": None,
        "termination_reason": "validator_review_required",
        "correction_count": 1,
    }
    assert "private validator explanation" not in str(review)
    assert "private correction text" not in str(review)


def test_workflow_adapter_keeps_accepted_markdown_when_pdf_render_fails():
    adapted = _adapt_cv_workflow_result(
        {"outcome": "accepted", "verdict": "PASS", "cv_markdown": "# CV\n", "check_errors": [], "pdf_status": "failed"},
        fit_classification="strong",
    )

    assert adapted["status"] == "accepted"
    assert adapted["pdf_status"] == "failed"
    assert adapted["validation"]["valid"] is True
    assert adapted["structured_cv_final"] is None
    assert _is_persistable_cv_generation_result(adapted)


def test_workflow_adapter_preserves_accepted_markdown_with_verified_pdf():
    pdf = b"%PDF-1.7\nworkflow-adapter-test\n"
    markdown = "# CV\n## Summary\nGrounded content\n"
    import hashlib

    config = {"cv": {"final_artifact_acceptance": {"enabled": True}}}
    render = {
        **build_markdown_render_proof_identity(markdown, config),
        "render_status": "pass",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": hashlib.sha256(pdf).hexdigest(),
        "content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
    }
    adapted = _adapt_cv_workflow_result(
        {"outcome": "accepted", "verdict": "PASS", "cv_markdown": markdown, "check_errors": [], "pdf_status": "accepted", "render_acceptance": render},
        fit_classification="strong",
    )

    assert adapted["status"] == "accepted"
    assert adapted["structured_cv_final"] is None
    assert adapted["markdown_final"] == markdown
    assert _is_persistable_cv_generation_result(adapted, config, pdf_content=pdf)


def test_accepted_markdown_does_not_require_pdf_proof_for_persistence():
    markdown = "# CV\n## Summary\nGrounded content\n"
    config = {"cv": {"final_artifact_acceptance": {"enabled": True}}}
    adapted = _adapt_cv_workflow_result(
        {
            "outcome": "accepted",
            "verdict": "PASS",
            "cv_markdown": markdown,
            "check_errors": [],
            "pdf_status": "failed",
            "render_acceptance": {"render_status": "failed"},
        },
        fit_classification="strong",
    )

    assert adapted["status"] == "accepted"
    assert adapted["pdf_status"] == "failed"
    assert _is_persistable_cv_generation_result(adapted, config, pdf_content=None)


def test_workflow_adapter_rejects_unusable_markdown_but_persists_reviewable_markdown():
    technical = _adapt_cv_workflow_result(
        {"outcome": "technical_failure", "reason": "provider_timeout"},
        fit_classification="strong",
    )
    invalid_markdown = _adapt_cv_workflow_result(
        {"outcome": "review_required", "verdict": "REVIEW_REQUIRED", "cv_markdown": "# CV", "check_errors": ["missing section"]},
        fit_classification="strong",
    )
    comment_only = _adapt_cv_workflow_result(
        {"outcome": "not_validated", "cv_markdown": "<!-- no CV body -->", "check_errors": ["missing section"]},
        fit_classification="strong",
    )
    empty = _adapt_cv_workflow_result(
        {"outcome": "review_required", "cv_markdown": "  ", "check_errors": ["missing section"]},
        fit_classification="strong",
    )

    assert technical["status"] == "generation_failed"
    assert not _is_persistable_cv_generation_result(technical)
    assert invalid_markdown["validation"]["markdown_checks_passed"] is False
    assert _is_persistable_cv_generation_result(invalid_markdown)
    assert not _is_persistable_cv_generation_result(comment_only)
    assert not _is_persistable_cv_generation_result(empty)


def test_workflow_adapter_counts_manifest_final_corrections():
    adapted = _adapt_cv_workflow_result(
        {"outcome": "review_required", "verdict": "REVISE", "cv_markdown": "# CV\n",
         "revision_count": 3, "revision_budget": 3,
         "final_corrections": ["private correction 1", "private correction 2"]},
        fit_classification="strong",
    )
    assert adapted["review_diagnostics"]["correction_count"] == 2
    assert "private correction" not in str(adapted["review_diagnostics"])



def test_workflow_adapter_requires_checksum_bound_template_validation():
    import hashlib
    markdown = "# CV\n## Summary\nVerified content.\n"
    result = {
        "outcome": "accepted", "verdict": "PASS", "cv_markdown": markdown, "check_errors": [],
        "template_contract": "mycvs-sourced-v1.4", "validated_cv_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
        "application_requirements": ["Provide enrollment evidence."],
        "llm_runtime_observations": [{"contract_version": "llm_runtime_observation_v1"}],
        "cv_generation_trace": {"workflow_steps": [{"stage": "validator"}]},
    }
    valid = _adapt_cv_workflow_result(result, fit_classification="strong")
    assert valid["status"] == "accepted"
    assert valid["application_requirements"] == ["Provide enrollment evidence."]
    assert valid["cv_generation_trace"]["workflow_steps"] == [{"stage": "validator"}]
    assert len(valid["llm_runtime_observations"]) == 1
    changed = _adapt_cv_workflow_result({**result, "cv_markdown": markdown + "Changed."}, fit_classification="strong")
    assert changed["status"] == "not_validated"
    assert changed["termination_reason"] == "validator_draft_checksum_mismatch"



def test_unchanged_invalid_template_retains_actionable_check_reason():
    adapted = _adapt_cv_workflow_result({"outcome": "review_required", "verdict": "",
        "cv_markdown": "# CV\n## Summary\n" + "word " * 51,
        "check_errors": ["mycvs_summary_over_50_words:51", "private explanation", "mycvs_summary_over_50_words:private"],
        "termination_reason": "revision_no_change", "revision_count": 2, "revision_budget": 3,
        "pdf_status": "failed"}, fit_classification="strong")
    diag = adapted["review_diagnostics"]
    assert diag["reason_code"] == "quality_gate_failed"
    assert diag["check_error_codes"] == ["mycvs_summary_over_50_words:51"]
    assert diag["termination_reason"] == "revision_no_change"
    assert adapted["status"] == "review_required"
