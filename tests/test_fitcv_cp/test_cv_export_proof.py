from types import SimpleNamespace


def test_export_distinguishes_validated_pdf_and_unvalidated_drafts(monkeypatch):
    from fitcv_cp import app as app_module
    rows = [dict(job_url=key, run_job_id=key, cv={"version_id": key}) for key in ("accepted", "held", "technical", "pdf_failed", "stale")]
    records = [
        {"job_url": key, "run_job_id": key, "cv_version_id": key, "markdown_full": "Draft", "status": status}
        for key, status in [("accepted", "accepted"), ("held", "review_required"), ("technical", "not_validated"),
                            ("pdf_failed", "review_required"), ("stale", "review_required")]
    ]
    event = {"artifact_id": "accepted", "job_url": "accepted", "run_job_id": "accepted", "render_proof_status": "verified",
             "artifact_pdf_sha256": "sha", "artifact_pdf_byte_length": 123, "page_fit_status": "pass"}
    payload = {"debug_records": records, "accepted_artifact_events": [event, {**event, "artifact_id": "older", "job_url": "stale", "run_job_id": "stale"}]}
    monkeypatch.setattr(app_module, "_results_export_rows", lambda _run: rows)
    monkeypatch.setattr(app_module, "_load_run_cv_generation_debug_payload", lambda _run: payload)
    monkeypatch.setattr(app_module, "_build_hitl_review_queue", lambda _run: {"queue_items": [
        {"job_url": key, "pending": True} for key in ("held", "pdf_failed", "stale")
    ]})
    exported = app_module._results_export_rows_with_hitl_audit(SimpleNamespace(run_id="run"))
    assert [row["accepted_cv_artifact_present"] for row in exported] == [True, False, False, False, False]
    assert all(row["generated_draft_present"] for row in exported)
    assert [row["validator_retry_required"] for row in exported] == [False, False, True, False, False]


def test_technical_validation_blocks_review_closure_even_after_human_rows_resolved():
    from fitcv_cp.app import _build_hitl_closure_summary
    run = SimpleNamespace(run_id="run", cvs_generated=30)
    technical = [{"run_job_id": "unvalidated", "retry_required": True}]
    for items in ([], [{"pending": False, "resolution_status": "resolved"}]):
        summary = _build_hitl_closure_summary(run, {
            "queue_items": items, "pending_count": 0, "total_review_required": len(items),
            "accepted_cv_total": 1, "technical_validation_pending": technical,
        })
        assert summary["all_terminal"] is False
        assert summary["closure_mode"] == "incomplete"
        assert summary["technical_validation_pending_count"] == 1
    summary = _build_hitl_closure_summary(run, {
        "queue_items": [{"pending": False, "resolution_status": "resolved"}],
        "pending_count": 0, "total_review_required": 1, "accepted_cv_total": 1,
        "technical_validation_pending": [],
    })
    assert summary["all_terminal"] is True
    assert summary["closure_mode"] == "all_review_rows_terminal"
