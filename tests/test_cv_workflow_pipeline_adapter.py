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


def test_workflow_adapter_keeps_pdf_failure_distinct_and_persistable():
    adapted = _adapt_cv_workflow_result(
        {"outcome": "accepted", "verdict": "PASS", "cv_markdown": "# CV\n", "check_errors": [], "pdf_status": "failed"},
        fit_classification="strong",
    )

    assert adapted["status"] == "pdf_failed"
    assert adapted["validation"]["valid"] is True
    assert adapted["structured_cv_final"] is None
    assert _is_persistable_cv_generation_result(adapted)


def test_workflow_adapter_preserves_accepted_markdown_with_verified_pdf():
    pdf = b"%PDF-1.7\nworkflow-adapter-test\n"
    markdown = "# CV\n## Summary\nGrounded content\n"
    import hashlib

    render = {
        "render_status": "pass",
        "page_count": 1,
        "page_fit_status": "pass",
        "artifact_checksum": hashlib.sha256(pdf).hexdigest(),
        "content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "template_sha256": "a" * 64,
        "render_config_fingerprint": "b" * 64,
        "renderer_contract_version": "fitcv_native_render_v1",
        "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
    }
    adapted = _adapt_cv_workflow_result(
        {"outcome": "accepted", "verdict": "PASS", "cv_markdown": markdown, "check_errors": [], "pdf_status": "accepted", "render_acceptance": render},
        fit_classification="strong",
    )

    assert adapted["status"] == "accepted"
    assert adapted["structured_cv_final"] is None
    assert adapted["markdown_final"] == markdown
    assert _is_persistable_cv_generation_result(adapted, {"cv": {"final_artifact_acceptance": {"enabled": True}}}, pdf_content=pdf)


def test_workflow_adapter_rejects_technical_failure_and_markdown_with_check_errors():
    technical = _adapt_cv_workflow_result(
        {"outcome": "technical_failure", "reason": "provider_timeout"},
        fit_classification="strong",
    )
    invalid_markdown = _adapt_cv_workflow_result(
        {"outcome": "review_required", "verdict": "REVIEW_REQUIRED", "cv_markdown": "# CV", "check_errors": ["missing section"]},
        fit_classification="strong",
    )

    assert technical["status"] == "generation_failed"
    assert not _is_persistable_cv_generation_result(technical)
    assert not _is_persistable_cv_generation_result(invalid_markdown)
