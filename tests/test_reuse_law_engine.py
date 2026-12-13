import pytest

from fitcv.reuse_law_engine import (
    build_identity,
    build_indexed_reuse_envelope,
    build_indexed_reuse_key,
    eligible_source_scopes,
    emit_provenance,
    evaluate_gate,
    verify_indexed_reuse_candidate,
)
from fitcv.reuse import affected_reuse_units, build_reuse_decision


def _identity(**kwargs):
    return build_identity(
        "cv_generation",
        {"canonical": "data engineering", "candidate_profile_revision": "r1"},
        {"provider": "fixture", "model": "fixture-model"},
        **kwargs,
    )


def test_identity_changes_when_stage_input_or_candidate_revision_changes() -> None:
    baseline = _identity(stage_input_fingerprint="input-1", candidate_revision_fingerprint="r1")
    changed_input = _identity(stage_input_fingerprint="input-2", candidate_revision_fingerprint="r1")
    changed_revision = _identity(stage_input_fingerprint="input-1", candidate_revision_fingerprint="r2")

    assert baseline.final_reuse_key != changed_input.final_reuse_key
    assert baseline.final_reuse_key != changed_revision.final_reuse_key


def test_identity_rejects_empty_inputs_instead_of_hashing_blanks() -> None:
    with pytest.raises(ValueError, match="reuse_identity_inputs_required"):
        build_identity("cv_generation", {}, {})


def test_provenance_distinguishes_hit_invalidation_and_rejection() -> None:
    identity = _identity(stage_input_fingerprint="input-1")

    hit = emit_provenance(
        evaluate_gate(
            identity,
            {"seed_available": True, "runtime_match": True, "semantic_match": True},
            {"enabled": True},
        )
    )
    invalidation = emit_provenance(
        evaluate_gate(
            identity,
            {
                "seed_available": True,
                "runtime_match": True,
                "semantic_match": True,
                "identity_match": False,
                "invalidated_units": ["generation:summary"],
            },
            {"enabled": True},
        )
    )
    rejection = emit_provenance(
        evaluate_gate(
            identity,
            {"seed_available": False},
            {"enabled": True},
        )
    )

    assert hit["provenance_event"] == "hit"
    assert invalidation["provenance_event"] == "invalidation"
    assert invalidation["invalidated_units"] == ["generation:summary"]
    assert rejection["provenance_event"] == "rejection"


def test_invalidation_stops_at_affected_downstream_units() -> None:
    assert affected_reuse_units("cv_analysis") == ["cv_analysis", "cv_generation", "render"]
    assert affected_reuse_units("cv_generation") == ["cv_generation", "render"]
    assert affected_reuse_units("cv_generation", changed=False) == []

    decision = build_reuse_decision(
        decision="fresh_compute",
        reason_code="analysis_input_fingerprint_mismatch",
        fingerprint="input-2",
        source_artifact_type="cv_analysis",
    )
    assert decision["provenance_event"] == "invalidation"
    assert decision["affected_units"] == ["cv_analysis", "cv_generation", "render"]
    assert decision["identity_source"] == "reuse_law_engine"


def test_indexed_reuse_key_requires_all_five_identity_dimensions() -> None:
    full = build_indexed_reuse_key(
        stage="cv_generation",
        input_fingerprint="input-1",
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        scope="succeeded_or_checkpointed",
    )
    assert full is not None
    assert len(full.reuse_key) == 64

    for missing_field in (
        "stage",
        "input_fingerprint",
        "candidate_identity",
        "config_fingerprint",
        "policy_fingerprint",
        "scope",
    ):
        kwargs = {
            "stage": "cv_generation",
            "input_fingerprint": "input-1",
            "candidate_identity": "cand-1",
            "config_fingerprint": "cfg-1",
            "policy_fingerprint": "pol-1",
            "scope": "succeeded_or_checkpointed",
            missing_field: "",
        }
        assert build_indexed_reuse_key(**kwargs) is None


def test_verify_indexed_reuse_candidate_hits_only_on_exact_match_and_rejects_missing_or_mismatched() -> None:
    expected = build_indexed_reuse_key(
        stage="cv_generation",
        input_fingerprint="input-1",
        candidate_identity="cand-1",
        config_fingerprint="cfg-1",
        policy_fingerprint="pol-1",
        scope="succeeded_only",
    )
    assert expected is not None
    envelope = {
        **build_indexed_reuse_envelope(expected),
        "scope": "succeeded",
        "generation_status": "generated",
    }

    ok, reason = verify_indexed_reuse_candidate(
        expected,
        envelope,
        allowed_scopes=eligible_source_scopes("succeeded_only"),
        allowed_statuses=("generated",),
    )
    assert (ok, reason) == (True, "exact_fingerprint_match")

    mismatch_cases = [
        ({"stage": "ranking_ai_score"}, "stage_mismatch"),
        ({"input_fingerprint": ""}, "input_fingerprint_missing"),
        ({"input_fingerprint": "input-2"}, "input_fingerprint_mismatch"),
        ({"candidate_identity": ""}, "candidate_identity_missing"),
        ({"candidate_identity": "cand-2"}, "candidate_identity_mismatch"),
        ({"config_fingerprint": ""}, "config_fingerprint_missing"),
        ({"config_fingerprint": "cfg-2"}, "config_fingerprint_mismatch"),
        ({"policy_fingerprint": ""}, "policy_fingerprint_missing"),
        ({"policy_fingerprint": "pol-2"}, "policy_fingerprint_mismatch"),
        ({"scope": ""}, "scope_missing"),
        ({"scope": "checkpointed"}, "scope_mismatch"),
        ({"generation_status": "review_required"}, "status_ineligible"),
    ]
    for overrides, expected_reason in mismatch_cases:
        candidate = {**envelope, **overrides}
        matched, actual_reason = verify_indexed_reuse_candidate(
            expected,
            candidate,
            allowed_scopes=eligible_source_scopes("succeeded_only"),
            allowed_statuses=("generated",),
        )
        assert matched is False
        assert actual_reason == expected_reason

    assert eligible_source_scopes("succeeded_only") == ("succeeded", "succeeded_only")
    assert "checkpointed" in eligible_source_scopes("succeeded_or_checkpointed")
    assert eligible_source_scopes("unknown_scope") == ()
