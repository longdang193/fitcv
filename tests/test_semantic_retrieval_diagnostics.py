from fitcv.pipeline_stage_artifacts import summarize_cv_semantic_retrieval


def test_retrieval_counts_are_job_level_not_multiplied_by_evidence_items():
    alignment = {
        "requested_enabled": True, "enabled": True,
        "embedding_backend": {"backend_id": "google_gemini"},
        "embedding_counts": {
            "candidate_evidence": {"fresh": 2, "reused": 3},
            "job_context": {"fresh": 4, "reused": 5},
        },
        "lexical_fallback_channels": ["role"],
    }
    legacy = {"markdown_native": True, "evidence_used": [
        {"semantic_alignment": alignment}, {"semantic_alignment": alignment},
    ]}
    new = {"semantic_retrieval": alignment, "evidence_used": legacy["evidence_used"]}
    result = summarize_cv_semantic_retrieval([legacy, new])
    assert result["semantic_jobs"] == 2
    assert result["fallback_jobs"] == 2
    assert result["jobs_with_embedding_counts"] == 2
    assert result["embedding_counts"] == {
        "candidate_evidence": {"fresh": 4, "reused": 6},
        "job_context": {"fresh": 8, "reused": 10},
    }
    assert result["observed_semantic_backends"] == ["google_gemini"]


def test_retrieval_summary_distinguishes_disabled_fallback_unobserved_and_historical():
    result = summarize_cv_semantic_retrieval([
        {"semantic_retrieval": {"enabled": False, "requested_enabled": False}},
        {"semantic_retrieval": {"enabled": False, "requested_enabled": True,
                                "disabled_reason": "optional_evidence_retrieval_failed"}},
        {},
        {"analysis_reuse_status": "reused_exact_match", "evidence_used": [
            {"semantic_alignment": {"enabled": True, "requested_enabled": True}},
        ]},
    ])
    assert result["semantic_jobs"] == 0
    assert result["disabled_jobs"] == 1
    assert result["fallback_jobs"] == 1
    assert result["unavailable_jobs"] == 1
    assert result["unobserved_jobs"] == 1
    assert result["historical_only_jobs"] == 1
    assert result["embedding_counts"] is None
    assert result["disabled_reason_counts"] == {"optional_evidence_retrieval_failed": 1}


def test_zero_counts_are_observed_when_embedding_is_disabled():
    zero = {"fresh": 0, "reused": 0}
    result = summarize_cv_semantic_retrieval([{"semantic_retrieval": {
        "enabled": False, "requested_enabled": False,
        "embedding_counts": {"candidate_evidence": zero, "job_context": zero},
    }}])
    assert result["jobs_with_embedding_counts"] == 1
    assert result["embedding_counts"] == {"candidate_evidence": zero, "job_context": zero}

def test_timeline_explains_deferred_shortlist_and_observed_cv_retrieval():
    from datetime import datetime, timezone

    from fitcv_cp.app import _timeline_stage_summary_message
    from fitcv_cp.models import RunEvent

    def event(stage):
        return RunEvent("run", "evt", stage, "info", "event", datetime.now(timezone.utc))

    shortlist = {"output_counts": {"scoring_shortlist_jobs": 50}, "decision_summary": {
        "job_vector_retrieval_performed": False,
        "semantic_retrieval": {"requested_enabled": True},
    }}
    msg = _timeline_stage_summary_message(event("layer3_shortlist"), {"shortlist": shortlist})
    assert "deterministic proof only" in msg
    assert "embeddings deferred to CV retrieval" in msg
    generation = {"output_counts": {"accepted": 1}, "decision_summary": {
        "semantic_retrieval": {
            "jobs_total": 2, "semantic_jobs": 1, "fallback_jobs": 1, "unobserved_jobs": 1,
            "embedding_counts": {
                "candidate_evidence": {"fresh": 2, "reused": 3},
                "job_context": {"fresh": 4, "reused": 5},
            },
        },
    }}
    msg = _timeline_stage_summary_message(event("pipeline_complete"), {"cv_generation": generation})
    assert "semantic retrieval used in 1/2 jobs" in msg
    assert "1 lexical fallback" in msg
    assert "1 retrieval unobserved" in msg
    assert "6 fresh vectors, 8 cache lookups" in msg
