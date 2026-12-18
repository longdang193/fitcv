import pytest

from fitcv import pipeline, pipeline_contracts


def test_pipeline_uses_one_historical_checkpoint_boundary():
    # A legacy checkpoint kept analysis, not a generated CV. It is still
    # legal to request the retired name as an alias for the new entry point.
    assert pipeline._validate_pipeline_stage_name("cv_analysis") == "cv_generation"
    assert pipeline.next_pipeline_stage("cv_analysis") == "cv_generation"
    assert pipeline.completed_pipeline_stages_through("cv_analysis") == list(
        pipeline_contracts.PIPELINE_STAGE_SEQUENCE[:-1]
    )
    assert pipeline.next_pipeline_stage is pipeline_contracts.next_pipeline_stage


@pytest.mark.parametrize("cancelled", [False, True])
def test_generation_fallback_preserves_policy_and_cancellation(monkeypatch, cancelled):
    evidence = {"evidence_id": "ev-one", "text": "Built Power BI dashboards"}
    job = {
        "job_url": "https://example.test/jobs/one",
        "canonical_job_identity": "fixture",
        "raw_job_fingerprint": "fixture",
        "title": "BI Analyst",
        "description": "Build reporting dashboards",
        "manual_selection": {"selected": True, "reason": "explicit recovery"},
    }
    policy = {"fixture": "effective-policy"}
    profile = {"skills": ["Power BI"]}
    monkeypatch.setattr(pipeline, "resolve_ranked_job_fit", lambda *_: "possible")

    def retrieve(*_args, **_kwargs):
        if cancelled:
            raise pipeline.PipelineCancelled("cancelled")
        raise RuntimeError("private provider details")

    monkeypatch.setattr(pipeline, "retrieve_evidence_bundle", retrieve)
    calls = []

    def fallback(items, _job, *, limit, semantic_policy):
        calls.append((limit, semantic_policy))
        return list(items)

    monkeypatch.setattr(pipeline, "select_ranking_evidence", fallback)

    def prepare():
        return pipeline._build_single_direct_cv_generation_input(
            job, profile=profile, converged_profile=profile,
            config={"semantic_policy": policy}, resolved_evidence_projection={"items": [evidence]},
            profile_evidence_by_id={"ev-one": evidence}, profile_evidence_ids={"ev-one"},
            top_k=2, configured_final_top_n=15,
        )

    if cancelled:
        with pytest.raises(pipeline.PipelineCancelled):
            prepare()
        assert calls == []
    else:
        ready, failure = prepare()
        assert failure is None
        assert calls == [(2, policy)]
        assert ready["evidence_used"] == [evidence]
        assert ready["evidence_selection_summary"]["diagnostic_code"] == "optional_evidence_retrieval_failed"
        assert "private provider details" not in str(ready["evidence_selection_summary"])
