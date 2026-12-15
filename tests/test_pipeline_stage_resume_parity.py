"""
@meta
type: test
scope: unit
domain: pipeline
covers:
  - baseline parity guard for run summary snapshots used during pipeline refactor
excludes:
  - live pipeline execution
  - network and database I/O
tags:
  - fast
  - ci-safe
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from fitcv.pipeline_contracts import (
    PIPELINE_STAGE_SEQUENCE,
    build_stage_dispatch_map,
    completed_pipeline_stages_through,
    next_pipeline_stage,
)


def test_recall_safe_pool_retains_only_soft_filter_exclusions() -> None:
    from fitcv.pipeline_stage_runner import build_recall_safe_evaluation_pool

    enriched = [
        {"job_url": "job-passed", "title": "Data Engineer"},
        {"job_url": "job-soft", "title": "Data Engineer"},
        {"job_url": "job-hard", "title": "Unrelated"},
    ]
    pool = build_recall_safe_evaluation_pool(
        enriched,
        [{"job_url": "job-passed", "marks": []}],
        [
            {"job_url": "job-soft", "reasons": ["missing_fit_context"]},
            {"job_url": "job-hard", "reasons": ["title_not_included", "missing_fit_context"]},
        ],
    )

    assert [row["job_url"] for row in pool] == ["job-passed", "job-soft"]
    assert pool[0]["legacy_eligibility"] == "passed"
    assert pool[0]["eligibility_policy_version"] == "shortlist_eligibility_matrix_v1"
    assert pool[1]["legacy_excluded"] is True
    assert pool[1]["legacy_exclusion_reasons"] == ["missing_fit_context"]

from fitcv.pipeline_stage_context import PipelineState
from fitcv.pipeline_stage_runner import build_recall_safe_evaluation_pool

_FIXTURE_DIR = Path("tests/golden/pipeline_refactor")


def _load(name: str) -> dict:
    return json.loads((_FIXTURE_DIR / name).read_text(encoding="utf-8"))


def test_full_run_snapshot_contract_parity() -> None:
    payload = _load("full_run_snapshot.json")

    assert payload["status"] == "succeeded"
    assert payload["checkpoint_status"] == "completed"
    assert payload["next_stage"] is None
    assert payload["last_completed_stage"] == "cv_generation"
    assert payload["completed_stages"] == list(PIPELINE_STAGE_SEQUENCE)
    assert payload["stage_artifacts_schema_version"] == "stage_transition_artifacts_v8"
    assert payload["event_count"] >= 1
    assert "pipeline_start" in payload["event_stages_head"]


def test_checkpointed_run_snapshot_contract_parity() -> None:
    payload = _load("checkpointed_run_snapshot.json")

    assert payload["status"] == "failed"
    assert payload["checkpoint_status"] == "queued_for_continue"
    assert payload["next_stage"] == "enrich"
    assert payload["last_completed_stage"] == "normalize"
    assert payload["completed_stages"] == ["normalize"]
    assert payload["stage_artifacts_schema_version"] == "stage_transition_artifacts_v8"
    assert payload["event_count"] >= 1
    assert "pipeline_failed" in payload["event_stages_tail"]


def test_stage_sequence_resume_contract() -> None:
    assert next_pipeline_stage("normalize") == "enrich"
    assert next_pipeline_stage("cv_generation") is None
    assert completed_pipeline_stages_through("ranking") == [
        "normalize",
        "enrich",
        "rule_filter",
        "shortlist",
        "ranking",
    ]


def test_stage_dispatch_map_scaffold_matches_sequence() -> None:
    dispatch_map = build_stage_dispatch_map()
    assert list(dispatch_map.keys()) == list(PIPELINE_STAGE_SEQUENCE)
    assert list(dispatch_map.values()) == list(PIPELINE_STAGE_SEQUENCE)



def test_pipeline_state_round_trips_llm_runtime_observations() -> None:
    observation = {
        "contract_version": "llm_runtime_observation_v1",
        "scope_key": "job-1",
        "input_index": 0,
        "invocation_index": 1,
        "evidence": {"contract_version": "llm_runtime_evidence_v1", "status": "succeeded"},
    }
    state = PipelineState(
        run_id="run-1",
        enrich_llm_runtime_observations=[observation],
        ranking_llm_runtime_observations=[observation],
    )

    restored = PipelineState.from_checkpoint_payload(
        run_id="run-1",
        checkpoint_payload=state.as_state_dict(),
    )

    assert restored.enrich_llm_runtime_observations == [observation]
    assert restored.ranking_llm_runtime_observations == [observation]


def test_pipeline_state_round_trips_resolved_preference_policy() -> None:
    state = PipelineState(
        run_id="run-policy",
        resolved_preference_policy={
            "schema_version": "resolved_preference_policy_v1",
            "resolution_status": "zero_residual_no_active",
            "preference_vector": [0.0, 0.0],
        },
    )

    restored = PipelineState.from_checkpoint_payload(
        run_id="run-policy",
        checkpoint_payload=state.as_state_dict(),
    )

    assert restored.resolved_preference_policy == state.resolved_preference_policy


def test_pipeline_state_persists_shortlist_diagnostics_without_audit_or_backfill() -> None:
    state = PipelineState(
        run_id="run-1",
        raw_shortlist=[{"job_url": "https://example.com/production"}],
        shortlist_diagnostics={"embedding_coverage_rate": 0.5},
    )

    payload = state.as_state_dict()
    restored = PipelineState.from_checkpoint_payload(
        run_id="run-1",
        checkpoint_payload={
            **payload,
            "backfilled_job_urls": ["https://example.com/legacy"],
            "_shortlist_audit_rows": [{"job_url": "https://example.com/audit"}],
        },
    )

    assert payload["raw_shortlist"] == [{"job_url": "https://example.com/production"}]
    assert payload["shortlist_diagnostics"] == {"embedding_coverage_rate": 0.5}
    assert "backfilled_job_urls" not in payload
    assert "_shortlist_audit_rows" not in payload
    assert restored.shortlist_diagnostics == {"embedding_coverage_rate": 0.5}
    assert not hasattr(restored, "backfilled_job_urls")


def test_pipeline_state_round_trips_ranking_input_diagnostics() -> None:
    diagnostics = {
        "job-1": {
            "contract_version": "ranking_input_v3",
            "visible_candidate_skills": ["Python"],
            "bounded_requirement_ids": ["required:0"],
            "selected_evidence_ids": ["ev-1"],
            "effective_retrieval_metadata": {"retrieval_strategy": "lexical_v1"},
        }
    }
    state = PipelineState(
        run_id="run-ranking-diagnostics",
        ranking_input_diagnostics_by_identity=diagnostics,
    )

    payload = state.as_state_dict()
    restored = PipelineState.from_checkpoint_payload(
        run_id=state.run_id,
        checkpoint_payload=payload,
    )

    assert payload["ranking_input_diagnostics_by_identity"] == diagnostics
    assert restored.ranking_input_diagnostics_by_identity == diagnostics


def test_pipeline_state_round_trips_admission_manifests() -> None:
    state = PipelineState(
        run_id="run-manifests",
        shortlist_admission_manifest={"rows": [{"job_url": "u", "shortlist_status": "shortlist_admitted"}]},
        ranking_admission_manifest={"rows": [{"job_url": "u", "score_execution": "reused"}]},
    )

    payload = state.as_state_dict()
    restored = PipelineState.from_checkpoint_payload(
        run_id="run-manifests",
        checkpoint_payload=payload,
    )

    assert restored.shortlist_admission_manifest == state.shortlist_admission_manifest
    assert restored.ranking_admission_manifest == state.ranking_admission_manifest


def test_pipeline_state_adapts_legacy_ranking_rows_at_checkpoint_boundary() -> None:
    restored = PipelineState.from_checkpoint_payload(
        run_id="run-legacy",
        checkpoint_payload={
            "ranking_inputs": [
                {
                    "job_url": "https://example.com/1",
                    "final_score": 0.8,
                    "fit_label": "strong",
                    "final_rank": 1,
                }
            ],
            "ranked": [
                {
                    "job_url": "https://example.com/1",
                    "final_score": 0.8,
                    "fit_label": "strong",
                    "final_rank": 1,
                }
            ],
        },
    )

    assert restored.ranked[0]["baseline_fit"] == 0.8
    assert restored.ranked[0]["baseline_fit_label"] == "strong"
    assert restored.ranked[0]["baseline_rank"] == 1
    assert "final_score" not in restored.ranked[0]
    assert restored.legacy_checkpoint_adaptation_count == 2


def test_pipeline_state_restores_legacy_checkpoint_adaptation_count() -> None:
    restored = PipelineState.from_checkpoint_payload(
        run_id="run-restored-count",
        checkpoint_payload={"legacy_checkpoint_adaptation_count": 3},
    )

    assert restored.legacy_checkpoint_adaptation_count == 3
    assert restored.as_state_dict()["legacy_checkpoint_adaptation_count"] == 3


def test_shortlist_stage_consumes_vector_envelope_without_persisting_audit() -> None:
    from fitcv.pipeline_stage_runner import execute_shortlist_stage
    from fitcv.vector_search import HYBRID_RETRIEVAL_STRATEGY, VECTOR_RETRIEVAL_STRATEGY

    production_row = {
        "job_url": "https://example.com/production",
        "vector_rank": 1,
        "vector_similarity": 0.9,
        "shortlist_origin": "vector_search",
        "retrieval_strategy": VECTOR_RETRIEVAL_STRATEGY,
    }
    audit_row = {
        "job_url": "https://example.com/audit",
        "vector_rank": 2,
        "vector_similarity": 0.8,
        "shortlist_origin": "audit",
        "retrieval_strategy": VECTOR_RETRIEVAL_STRATEGY,
        "audit_selection_hash": "hash",
    }
    diagnostics = {
        "eligible_jobs_total": 2,
        "scored_jobs_total": 2,
        "embedding_coverage_rate": 1.0,
    }
    candidate_query = {
        "text": "candidate query",
        "components": {"headline": "Data Engineer"},
        "candidate_query_reuse_status": "fresh_compute",
        "candidate_query_signature": "signature",
        "candidate_query_contract_fingerprint": "contract",
    }
    stored: list[list[dict]] = []
    state: dict = {}
    captured_request: dict = {}

    def fake_run_vector_search(profile, urls, config, *, top_n, structured_jobs, requested_strategy):
        captured_request.update(
            {
                "urls": urls,
                "structured_jobs": structured_jobs,
                "requested_strategy": requested_strategy,
            }
        )
        return {
            "production_rows": [production_row],
            "audit_rows": [audit_row],
            "diagnostics": diagnostics,
            "candidate_query": candidate_query,
        }

    execute_shortlist_stage(
        run_id="run-1",
        state=state,
        profile={"preferences": {}},
        passed_jobs=[
            {"job_url": production_row["job_url"], "title": "Production"},
            {"job_url": audit_row["job_url"], "title": "Audit"},
        ],
        config={"pipeline": {"shortlist_audit_sample_n": 1}},
        vector_top_n=1,
        reporter=None,
        pipeline_store=SimpleNamespace(
            embed_and_store_jobs=lambda jobs, config: None,
            store_shortlist=lambda rows, config: stored.append(rows),
        ),
        observe_span=lambda *args, **kwargs: nullcontext(),
        set_span_attributes=lambda attributes: None,
        run_vector_search=fake_run_vector_search,
        materialize_scoring_shortlist=lambda rows, jobs: [
            {**jobs[0], **rows[0]}
        ],
        unique_job_urls=lambda rows: [str(row["job_url"]) for row in rows],
        raw_shortlist_anomaly_urls=lambda rows, jobs: [],
    )

    assert stored == [[{**state["shortlist"][0]}]]
    assert state["raw_shortlist"] == [production_row]
    assert state["shortlist_diagnostics"] == diagnostics
    assert state["shortlist_admission_manifest"]["counts"] == {
        "eligible": 2,
        "raw_retrieved": 1,
        "audited": 1,
        "admitted": 1,
        "after_fused_cutoff": 1,
        "not_returned": 1,
    }
    assert state["_shortlist_audit_rows"] == [audit_row]
    assert state["shortlist_admission_manifest"]["audit_sample"][0]["exclusion_reason"] == "after_fused_cutoff"
    assert state["shortlist_admission_manifest"]["audit_sample"][0]["vector_rank"] == 2
    assert all(row["job_url"] != audit_row["job_url"] for row in stored[0])
    assert captured_request["urls"] == [production_row["job_url"], audit_row["job_url"]]
    assert captured_request["structured_jobs"] == [
        {"job_url": production_row["job_url"], "title": "Production"},
        {"job_url": audit_row["job_url"], "title": "Audit"},
    ]
    assert captured_request["requested_strategy"] == HYBRID_RETRIEVAL_STRATEGY


def test_shortlist_manifest_is_bounded_while_admission_ledger_is_complete() -> None:
    from fitcv.pipeline_stage_runner import execute_shortlist_stage
    from fitcv.vector_search import HYBRID_RETRIEVAL_STRATEGY

    passed_jobs = [
        {"job_url": f"https://example.com/job-{index}", "title": "Role"}
        for index in range(10_000)
    ]
    production_rows = [
        {
            "job_url": job["job_url"],
            "vector_rank": index + 1,
            "lexical_rank": index + 1,
            "retrieval_strategy": HYBRID_RETRIEVAL_STRATEGY,
        }
        for index, job in enumerate(passed_jobs[:50])
    ]
    audit_row = {
        "job_url": passed_jobs[50]["job_url"],
        "vector_rank": 51,
        "lexical_rank": 51,
        "retrieval_strategy": HYBRID_RETRIEVAL_STRATEGY,
        "shortlist_origin": "audit",
    }
    stored_ledger: list[dict] = []
    state: dict = {}

    def fake_run_vector_search(profile, urls, config, *, top_n, structured_jobs, requested_strategy):
        return {
            "production_rows": production_rows,
            "audit_rows": [audit_row],
            "diagnostics": {
                "requested_strategy": requested_strategy,
                "effective_strategy": HYBRID_RETRIEVAL_STRATEGY,
                "fusion_fingerprint": "fingerprint",
            },
            "candidate_query": {"text": "query", "components": {}},
        }

    execute_shortlist_stage(
        run_id="run-bounded",
        state=state,
        profile={"preferences": {}},
        passed_jobs=passed_jobs,
        config={"pipeline": {"shortlist_audit_sample_n": 1}},
        vector_top_n=50,
        reporter=None,
        pipeline_store=SimpleNamespace(
            embed_and_store_jobs=lambda jobs, config: None,
            store_shortlist=lambda rows, config: None,
            store_shortlist_admission_ledger=lambda rows, diagnostics, run_id, config: stored_ledger.extend(rows),
        ),
        observe_span=lambda *args, **kwargs: nullcontext(),
        set_span_attributes=lambda attributes: None,
        run_vector_search=fake_run_vector_search,
        materialize_scoring_shortlist=lambda rows, jobs: [
            {**next(job for job in jobs if job["job_url"] == row["job_url"]), **row}
            for row in rows
        ],
        unique_job_urls=lambda rows: [str(row["job_url"]) for row in rows],
        raw_shortlist_anomaly_urls=lambda rows, jobs: [],
    )

    manifest = state["shortlist_admission_manifest"]
    assert len(stored_ledger) == 10_000
    assert len(manifest["rows"]) <= 1
    assert len(manifest["admitted_sample"]) <= 1
    assert len(manifest["audit_sample"]) <= 1
    assert len(manifest["not_returned_sample"]) <= 1
    assert manifest["counts"]["after_fused_cutoff"] == 1
    assert stored_ledger[50]["exclusion_reason"] == "after_fused_cutoff"
    assert stored_ledger[50]["vector_rank"] == 51


def test_requirement_aware_shortlist_assesses_evidence_before_admission(monkeypatch) -> None:
    from fitcv.pipeline_stage_runner import execute_shortlist_stage

    captured: dict[str, object] = {}

    monkeypatch.setattr(
        "fitcv.pipeline_stage_runner.retrieve_evidence_bundle",
        lambda *args, **kwargs: {
            "selected_evidence": [
                {
                    "evidence_id": "ev-1",
                    "requirement_assessments": {
                        "req-1": {
                            "qualified_support": True,
                            "canonical_match": True,
                            "qualifier_status": "verified",
                        }
                    },
                }
            ],
            "unselected_top_candidates": [],
        },
    )

    stored: list[list[dict]] = []
    ledger: list[dict] = []
    state: dict = {}
    job = {
        "job_url": "https://example.com/requirement-aware",
        "requirement_occurrences": [
            {"occurrence_id": "req-1", "category": "required", "source_wording": "Python"}
        ],
    }

    execute_shortlist_stage(
        run_id="run-requirement-aware",
        state=state,
        profile={"preferences": {}, "experiences": []},
        passed_jobs=[job],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        vector_top_n=50,
        reporter=None,
        pipeline_store=SimpleNamespace(
            store_shortlist=lambda rows, config: stored.append(rows),
            store_shortlist_admission_ledger=lambda rows, diagnostics, run_id, config: ledger.extend(rows),
        ),
        observe_span=lambda *args, **kwargs: nullcontext(),
        set_span_attributes=lambda attributes: captured.update(attributes),
        run_vector_search=lambda *args, **kwargs: pytest.fail("legacy retrieval must not run"),
        materialize_scoring_shortlist=lambda rows, jobs: rows,
        unique_job_urls=lambda rows: [str(row["job_url"]) for row in rows],
        raw_shortlist_anomaly_urls=lambda rows, jobs: [],
    )

    assert stored[0][0]["coverage"]["required"]["supported"] == 1
    assert state["shortlist_diagnostics"]["assessment_fingerprint"]
    assert state["shortlist_diagnostics"]["assessment_input_fingerprint"]
    assert state["shortlist_admission_manifest"]["assessment_input_fingerprint"]
    assert state["shortlist_diagnostics"]["evaluation_pool_id"]
    assert ledger[0]["shortlist_status"] == "shortlist_admitted"
    assert captured["shortlist_jobs"] == 1


def test_requirement_aware_shortlist_retrieves_when_requirement_coverage_is_empty(monkeypatch) -> None:
    from fitcv.pipeline_stage_runner import execute_shortlist_stage

    retrieval_calls: list[str] = []
    monkeypatch.setattr(
        "fitcv.pipeline_stage_runner.retrieve_evidence_bundle",
        lambda _profile, job, *_args, **_kwargs: (
            retrieval_calls.append(str(job["job_url"]))
            or {
                "selected_evidence": [
                    {
                        "evidence_id": "ev-empty-coverage",
                        "requirement_assessments": {
                            "req-empty-coverage": {
                                "qualified_support": True,
                                "canonical_match": True,
                                "qualifier_status": "verified",
                            }
                        },
                    }
                ],
                "unselected_top_candidates": [],
            }
        ),
    )

    job = {
        "job_url": "https://example.com/empty-requirement-coverage",
        "requirement_coverage": [],
        "requirement_occurrences": [
            {
                "occurrence_id": "req-empty-coverage",
                "category": "required",
                "source_wording": "Python",
            }
        ],
    }
    state: dict = {}

    execute_shortlist_stage(
        run_id="run-empty-requirement-coverage",
        state=state,
        profile={"preferences": {}, "experiences": []},
        passed_jobs=[job],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        vector_top_n=50,
        reporter=None,
        pipeline_store=SimpleNamespace(
            store_shortlist=lambda rows, config: None,
            store_shortlist_admission_ledger=lambda rows, diagnostics, run_id, config: None,
        ),
        observe_span=lambda *args, **kwargs: nullcontext(),
        set_span_attributes=lambda attributes: None,
        run_vector_search=lambda *args, **kwargs: pytest.fail("legacy retrieval must not run"),
        materialize_scoring_shortlist=lambda rows, jobs: rows,
        unique_job_urls=lambda rows: [str(row["job_url"]) for row in rows],
        raw_shortlist_anomaly_urls=lambda rows, jobs: [],
    )

    assert retrieval_calls == [job["job_url"]]
    assert state["shortlist"][0]["coverage"]["required"]["supported"] == 1


def test_legacy_shadow_shortlist_is_non_authoritative(monkeypatch) -> None:
    from fitcv.pipeline_stage_runner import execute_shortlist_stage

    monkeypatch.setattr(
        "fitcv.pipeline_stage_runner.retrieve_evidence_bundle",
        lambda *args, **kwargs: {"selected_evidence": [], "unselected_top_candidates": []},
    )
    job = {
        "job_url": "https://example.com/shadow",
        "requirement_occurrences": [
            {"occurrence_id": "req-shadow", "category": "required", "source_wording": "Python"}
        ],
    }
    excluded_job = {
        "job_url": "https://example.com/shadow-excluded",
        "requirement_occurrences": [
            {"occurrence_id": "req-shadow-excluded", "category": "required", "source_wording": "SQL"}
        ],
        "legacy_excluded": True,
    }
    state: dict = {"recall_safe_evaluation_pool": [job, excluded_job]}
    retrieval_calls: list[list[str]] = []

    execute_shortlist_stage(
        run_id="run-shadow",
        state=state,
        profile={"preferences": {}, "experiences": []},
        passed_jobs=[job],
        config={"pipeline": {"shortlist_shadow_enabled": True}},
        vector_top_n=50,
        reporter=None,
        pipeline_store=SimpleNamespace(
            embed_and_store_jobs=lambda jobs, config: None,
            store_shortlist=lambda rows, config: None,
            store_shortlist_admission_ledger=lambda rows, diagnostics, run_id, config: None,
        ),
        observe_span=lambda *args, **kwargs: nullcontext(),
        set_span_attributes=lambda attributes: None,
        run_vector_search=lambda _profile, urls, _config, **_kwargs: (
            retrieval_calls.append(list(urls))
            or {
                "production_rows": [{"job_url": job["job_url"]}],
                "audit_rows": [],
                "diagnostics": {},
                "candidate_query": {},
            }
        ),
        materialize_scoring_shortlist=lambda rows, jobs: [{**jobs[0], **rows[0]}],
        unique_job_urls=lambda rows: [str(row["job_url"]) for row in rows],
        raw_shortlist_anomaly_urls=lambda rows, jobs: [],
    )

    assert state["shortlist"] == [{**job, "job_url": job["job_url"]}]
    assert state["shortlist_diagnostics"]["shadow"]["authoritative"] is False
    assert state["shortlist_diagnostics"]["shadow"]["disagreement_count"] == 1
    assert retrieval_calls == [[job["job_url"]], [job["job_url"], excluded_job["job_url"]]]
    assert state["shortlist_diagnostics"]["shadow"]["legacy_excluded"] == 1


def test_legacy_shadow_shortlist_reuses_prepared_embeddings_for_overlapping_jobs(monkeypatch) -> None:
    from fitcv.pipeline_stage_runner import execute_shortlist_stage
    from fitcv.embeddings import build_job_summary_signature_record

    monkeypatch.setattr(
        "fitcv.pipeline_stage_runner.retrieve_evidence_bundle",
        lambda *args, **kwargs: {"selected_evidence": [], "unselected_top_candidates": []},
    )
    job = {"job_url": "https://example.com/overlap", "title": "Data Engineer"}
    overlapping_copy = {"job_url": job["job_url"], "title": job["title"]}
    shadow_only = {"job_url": "https://example.com/shadow-only", "title": "Analyst"}
    state: dict = {"recall_safe_evaluation_pool": [overlapping_copy, shadow_only]}
    embedding_calls: list[list[str]] = []

    def fake_embed(jobs, _config):
        embedding_calls.append([row["job_url"] for row in jobs])
        for row in jobs:
            row["embedding_input_signature"] = build_job_summary_signature_record(row)["signature"]
            row["embedding_contract_fingerprint"] = "contract-v1"
            row["embedding_reuse_status"] = "fresh"

    execute_shortlist_stage(
        run_id="run-shadow-overlap",
        state=state,
        profile={"preferences": {}, "experiences": []},
        passed_jobs=[job],
        config={"pipeline": {"shortlist_shadow_enabled": True}},
        vector_top_n=50,
        reporter=None,
        pipeline_store=SimpleNamespace(
            embed_and_store_jobs=fake_embed,
            store_shortlist=lambda rows, config: None,
            store_shortlist_admission_ledger=lambda rows, diagnostics, run_id, config: None,
        ),
        observe_span=lambda *args, **kwargs: nullcontext(),
        set_span_attributes=lambda attributes: None,
        run_vector_search=lambda _profile, urls, _config, **_kwargs: {
            "production_rows": [{"job_url": urls[0]}],
            "audit_rows": [],
            "diagnostics": {},
            "candidate_query": {},
        },
        materialize_scoring_shortlist=lambda rows, jobs: [{**jobs[0], **rows[0]}],
        unique_job_urls=lambda rows: [str(row["job_url"]) for row in rows],
        raw_shortlist_anomaly_urls=lambda rows, jobs: [],
    )

    assert embedding_calls == [[job["job_url"]], [shadow_only["job_url"]]]
    assert overlapping_copy["embedding_input_signature"] == job["embedding_input_signature"]
    assert overlapping_copy["embedding_contract_fingerprint"] == "contract-v1"
    assert state["shortlist"] == [{**job, "job_url": job["job_url"]}]


def test_rule_filter_stage_builds_context_once_and_preserves_full_payload() -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    from fitcv.pipeline_stage_runner import execute_rule_filter_stage

    enriched_job = {
        "job_url": "https://example.com/job-1",
        "title": "Data Engineer",
        "actual_location": {"city": "Berlin", "extraction_status": "complete"},
        "language_requirements": [],
    }
    profile = {
        "preferences": {"locations": ["Berlin"], "location_types": ["remote"]},
        "languages": [{"name": "English", "level": "C1"}],
    }
    eligibility_payload = {
        "fit_factor_results": {"location_fit": {"diagnostic_code": "location_exact_city"}},
        "eligibility_policy_fingerprint": "policy-fingerprint",
        "eligibility_decision": "retain",
        "eligibility_reason_codes": [],
    }
    captured_contexts: list[dict] = []

    def fake_apply_rule_filters(
        jobs: list[dict],
        preferences: dict,
        config: dict,
        *,
        candidate_fit_context: dict,
    ) -> dict:
        captured_contexts.append(candidate_fit_context)
        return {
            "passed": [jobs[0]["job_url"]],
            "passed_records": [
                {
                    "job_url": jobs[0]["job_url"],
                    "source_job_url": jobs[0]["job_url"],
                    "raw_job_fingerprint": "raw-1",
                    "marks": [{"code": "legacy"}],
                    **eligibility_payload,
                }
            ],
            "rejected": [],
        }

    stored: list[dict] = []
    pipeline_store = SimpleNamespace(
        load_candidate_profile=lambda *_args: None,
        store_filter_results=lambda result, *_args: stored.append(result),
    )
    state = {"pre_filter_rejected_jobs": [], "enriched": [enriched_job]}

    execute_rule_filter_stage(
        run_id="run-1",
        state=state,
        config={
            "paths": {"candidate_profile": "unused"},
            "valid_location_types": ["remote", "hybrid", "onsite"],
        },
        reporter=None,
        pipeline_store=pipeline_store,
        observe_span=lambda *_args, **_kwargs: nullcontext(),
        set_span_attributes=lambda _attrs: None,
        load_profile_json_text=lambda _text: profile,
        load_profile_yaml=lambda _path: profile,
        flatten_skills=lambda _profile: ["SQL"],
        apply_rule_filters=fake_apply_rule_filters,
    )

    assert len(captured_contexts) == 1
    assert captured_contexts[0]["language_inventory_status"] == "complete"
    assert state["passed_jobs"] == [
        {
            **enriched_job,
            "source_job_url": enriched_job["job_url"],
            "raw_job_fingerprint": "raw-1",
            "marks": [{"code": "legacy"}],
            **eligibility_payload,
        }
    ]
    assert stored[0]["passed_records"][0]["eligibility_policy_fingerprint"] == (
        "policy-fingerprint"
    )


def test_recall_safe_pool_retains_soft_exclusions_but_not_hard_exclusions() -> None:
    pool = build_recall_safe_evaluation_pool(
        [
            {"job_url": "passed"},
            {"job_url": "soft"},
            {"job_url": "hard"},
        ],
        [{"job_url": "passed"}],
        [
            {"job_url": "soft", "reasons": ["must_have_skill_missing"]},
            {"job_url": "hard", "reasons": ["location_type_excluded"]},
        ],
    )

    assert [row["job_url"] for row in pool] == ["passed", "soft"]
    assert pool[1]["legacy_excluded"] is True
