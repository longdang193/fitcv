"""@meta
name: pipeline
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.location-language-eligibility
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.pipeline.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

"""Full pipeline orchestrator — wires all FitCV pipeline stages end-to-end.

Stage order
-----------
1. Ingest + normalise + enrich
2. Candidate profile load
3a. Rule filter (BEFORE embedding — keeps shortlist clean and reduces cost)
3b. Embed eligible jobs + candidate, then vector shortlist + AI scoring
3c. Build ranking features; final ranking
4. Per-job: evidence retrieval → gap analysis → CV generation → validation → versioning

Failure policy
--------------
- Fail fast on setup issues: missing config, bad credentials, unreadable profile.
- Per-job failures in Layer 4 are caught, logged, and skipped (partial success is OK).

Config keys consumed
--------------------
config["paths"]["candidate_profile"]       path to candidate YAML
config["pipeline"]["vector_search_top_n"]  top-N for vector shortlist (e.g. 50)
config["pipeline"]["ai_score_top_n"]       top-N cap for AI scoring  (e.g. 50)
config["pipeline"]["final_top_n"]          final ranked list size     (e.g. 10)
config["pipeline"]["evidence_top_k"]       evidence items per job     (e.g. 5)

embed_scope note
----------------
v1 embeds only rule-passing jobs (cheaper, faster).
"""

import logging
import hashlib
import heapq
import inspect
import json
import os
import re
import tempfile
import time
import uuid
import datetime
from pathlib import Path
from concurrent.futures import ALL_COMPLETED, FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from collections.abc import Iterable, Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, cast

from fitcv.ai_score import (
    build_ai_score_contract_fingerprint,
    build_ai_score_input_fingerprint,
    run_ai_scoring,
)
from fitcv.agentic_cv_analysis import (
    build_analysis_input_summary,
    resolve_ranked_job_fit,
)
from fitcv.agentic_cv_generation import (
    CV_DIAGNOSTIC_SCHEMA_VERSION,
    SKILL_PROVENANCE_VERSION,
    build_cv_generation_input_fingerprint,
    prepare_cv_generation_fingerprint_contract,
    hitl_review_reason_for_case as _hitl_review_reason_for_agentic_case,
    transition_cv_generation_persistence_failed,
)
from fitcv.cv_workflow import run_cv_workflow
from fitcv.shortlist_selection import iter_scoped_evidence_states
from fitcv.cv_workflow.runtime import _has_usable_cv_content
from fitcv.cv_generator import (
    build_markdown_render_proof_identity,
    build_render_proof_identity,
    final_artifact_acceptance_passes,
    render_cv_native_acceptance,
)
from fitcv_cp.run_artifact_contracts import render_proof_is_verified, verify_render_proof
from fitcv.candidate import (
    canonical_candidate_checksum,
    converge_candidate_profile_for_runtime,
    flatten_rankable_skills,
    flatten_skills,
    infer_effective_preferences,
    load_candidate_profile,
    load_profile_json_text,
    load_profile_yaml,
    runtime_profile_value,
)
from fitcv.config import (
    CV_SECTION_KEY_TO_NAME,
    get_cv_acceptance_policy,
    get_cv_generation_model,
    get_prompt_replacement_metadata,
    get_cv_generation_prompt_version,
    get_ranking_ai_score_model,
    get_stage_runtime_concurrency,
    load_config,
    resolve_retrieval_strategy,
    resolve_shortlist_policy,
    resolve_shortlist_shadow_enabled,
    resolve_shortlist_strategy,
    resolve_model_routing_part,
    CHECKPOINT_RETRIEVAL_STRATEGIES,
    MIXED_FALLBACK_RETRIEVAL_STRATEGY,
)
from fitcv.contracts import (
    STAGE_TRANSITION_ARTIFACTS_PIPELINE_SCHEMA_VERSION,
    build_stage_6_to_7_handoff,
    normalize_analysis_channel_mapping,
    validate_stage_6_to_7_handoff,
)
from fitcv.pipeline_contracts import (
    JOB_OUTCOME_EVENT_STAGE,
    PIPELINE_STAGE_SEQUENCE,
    PIPELINE_STAGE_SET as _PIPELINE_STAGE_SET,
    ReviewRequiredReasonCode,
    build_job_outcome_fact,
    build_stage_dispatch_map as _build_stage_dispatch_map,
    job_outcome_event_reference,
    completed_pipeline_stages_through,
    next_pipeline_stage,
    project_pipeline_status_outcome,
)
from fitcv.pipeline_stages.common import (
    pipeline_int,
    extract_job_title,
    extract_job_url,
    job_identity_index_keys,
    job_identity_keys,
    primary_job_identity_key,
    normalize_shortlist_row,
    json_safe_value,
    shortlist_outcome_for_row,
    unique_job_urls,
    compute_raw_shortlist_anomaly_urls,
    job_sample,
    candidate_profile_summary,
    shortlist_row_sample,
    ranking_row_sample,
    analysis_record_output_sample,
    debug_record_output_sample,
    debug_record_changed_sample,
)
from fitcv.embeddings import (
    embed_and_store_candidate,
    embed_and_store_jobs,
    embed_shadow_evaluation_pool,
)
from fitcv.enrich import (
    ENRICHMENT_FALLBACK_STATUS,
    FRESH_ENRICHMENT_STATUS,
    REUSED_CACHED_ENRICHMENT_STATUS,
    build_enrich_contract_fingerprint,
    build_raw_job_fingerprint,
    enrich_batch,
    get_enrich_prompt_provenance,
    load_run_structured_jobs,
    load_structured_jobs,
    lookup_reusable_structured_jobs,
)
from fitcv.evidence import (
    _semantic_alignment_settings,
    _semantic_runtime_state,
    build_evidence_projection,
    retrieve_evidence_bundle,
    select_ranking_evidence,
    snapshot_evidence_embedding_cache,
)
from fitcv.fit_factors import build_candidate_fit_context, recover_ranking_language_factor
from fitcv.requirement_source_blocks import source_attested_skill_mode
from fitcv.ingest import load_raw_jobs, parse_jobs_file, prepare_raw_rows
from fitcv.pipeline_stage_runner import (
    _execute_requirement_aware_shortlist_stage,
    build_recall_safe_evaluation_pool,
    execute_ranking_stage,
    merge_passed_filter_records,
    requirement_shortlist_progress,
    run_tracked_vector_shortlist,
)


def _requirement_aware_shadow_config(config: dict[str, Any]) -> dict[str, Any]:
    """Keep the active run settings and change only the shadow shortlist strategy."""
    shadow_config = deepcopy(config)
    pipeline_settings = dict(shadow_config.get("pipeline") or {})
    pipeline_settings["shortlist_strategy"] = "core_pareto_evidence_v1"
    shadow_config["pipeline"] = pipeline_settings
    return shadow_config


def _capture_run_config(config: dict[str, Any] | None, config_path: str) -> dict[str, Any]:
    """Return an isolated settings snapshot for one pipeline execution."""
    return deepcopy(load_config(config_path) if config is None else config)
from fitcv.runtime_routing import resolve_cv_generation_routing_snapshot, resolve_llm_routing
from fitcv.section_policy import resolve_mycvs_v1_policy
from fitcv.normalize import normalize_batch, normalize_batch_with_exclusions
from fitcv.ranking import (
    compute_must_have_match,
    compute_declared_preference_fit_details,
    compute_seniority_fit,
    ranking_seniority_for_job,
    compute_title_relevance,
    rank_jobs,
    store_final_ranking,
)
from fitcv.late_stage_contract import (
    CV_ANALYSIS_BLOCKED_BY_RERANKER_STATUS,
    CV_ANALYSIS_FAILED_STATUS,
    CV_ANALYSIS_HANDOFF_CONTRACT_FAILED_STATUS,
    CV_ANALYSIS_READY_FOR_GENERATION_STATUS,
    CV_ANALYSIS_SKIPPED_FIT_GATE_STATUS,
    CV_GENERATION_ATTEMPTED_STATUSES,
    CV_GENERATION_FINAL_STATUSES,
    CV_GENERATION_PDF_FAILED_STATUS,
    CV_GENERATION_REVIEW_REQUIRED_STATUS,
    cv_generation_status_for_analysis_status as _cv_generation_status_for_analysis_status,
    deterministic_truth_fields as _deterministic_truth_fields,
    shortlist_status_for_ranked_job as _shortlist_status_for_ranked_job,
    validation_status_for_cv_status as _validation_status_for_cv_status,
)
from fitcv.ranking_contract import (
    AI_ONLY_RANKING_ORDER_VERSION,
    RANKING_SCORE_CONTRACT_VERSION,
    SCORE_STATUS_INVALID,
    SCORE_STATUS_UNSCORED,
    SCORE_STATUS_VALID,
    build_baseline_result,
    build_ranking_cv_handoff,
    fit_label_from_score,
    normalize_score_state,
    ranking_score_result_counts,
    project_legacy_ranking_aliases,
    resolve_fit_label_for_row,
    ranking_order_for_policy,
    LANGUAGE_ADJUSTED_BASELINE_MODE,
)
from fitcv.rule_filter import (
    DEFAULT_SELECTED_RULE_FILTERS,
    apply_pre_enrichment_global_filters,
    apply_rule_filters,
    resolve_global_prefilter_settings,
    shortlist_filter_disposition,
    store_filter_results,
)
from fitcv.runtime_routing import validate_cv_generation_routing_ready
from fitcv.tracker import (
    create_cv_version_record,
    lookup_reusable_cv_versions,
    store_cv_version,
)
from fitcv.validator import AnalysisGroundingPayload
from fitcv.trace_context import build_trace_context, local_trace_scope
from fitcv.vector_search import LEXICAL_RETRIEVAL_STRATEGY, VECTOR_RETRIEVAL_STRATEGY, run_vector_search
from fitcv.vector_search import store_shortlist
from fitcv.pipeline_observability import build_bounded_event_payload as _build_bounded_event_payload_observability
from fitcv.pipeline_stage_artifacts import build_stage_block as _build_stage_block_artifacts
from fitcv.pipeline_stage_artifacts import (
    build_ranking_score_state_diagnostics as _build_ranking_score_state_diagnostics,
)
from fitcv.pipeline_stage_artifacts import build_stage_block_not_reached as _build_stage_block_not_reached_artifacts
from fitcv.pipeline_stage_artifacts import build_normalize_stage_block as _build_normalize_stage_block_artifacts
from fitcv.pipeline_stage_artifacts import build_enrich_stage_block as _build_enrich_stage_block_artifacts
from fitcv.pipeline_stage_artifacts import build_rule_filter_stage_block as _build_rule_filter_stage_block_artifacts
from fitcv.pipeline_stage_artifacts import build_shortlist_stage_block as _build_shortlist_stage_block_artifacts
from fitcv.pipeline_stage_artifacts import build_ranking_stage_block as _build_ranking_stage_block_artifacts
from fitcv.pipeline_stage_artifacts import build_cv_generation_stage_block as _build_cv_generation_stage_block_artifacts
from fitcv.pipeline_stage_artifacts import sample_rows as _sample_rows_artifacts
from fitcv.pipeline_stage_artifacts import sample_strings as _sample_strings_artifacts
from fitcv.pipeline_stage_artifacts import truncate_stage_text as _truncate_stage_text_artifacts
from fitcv.pipeline_stage_artifacts import truncate_stage_value as _truncate_stage_value_artifacts
from fitcv.reuse import build_reuse_decision
from fitcv.reuse import resolve_reuse_stage_policy
from fitcv.reuse_law_engine import (
    IndexedReuseKey,
    build_indexed_reuse_envelope,
    build_indexed_reuse_key,
    eligible_source_scopes,
    verify_indexed_reuse_candidate,
)
from fitcv.pipeline_store import PipelineStore
from fitcv.pipeline_stage_context import (
    PipelineState,
    infer_last_completed_stage_from_state,
)
from fitcv.resume_invalidation import decide_resume_invalidation, require_safe_resume

logger = logging.getLogger(__name__)
_ENRICH_PERSISTENCE_BUFFER_SIZE = 10
_EXPORT_ENRICHED_JOB_FIELDS = (
    "location_type",
    "seniority",
    "required_skills",
    "required_skills_canonical",
    "required_skill_entities",
    "preferred_skills",
    "preferred_skills_canonical",
    "preferred_skill_entities",
    "responsibilities",
    "domain",
    "tech_stack",
    "years_experience_min",
    "years_experience_max",
    "keywords",
    "job_family",
    "mapping_suggestions",
    "enrichment_version",
    "enrichment_model",
    "enriched_at",
    "raw_job_fingerprint",
    "enrich_contract_fingerprint",
    "enrich_reuse_status",
    "semantic_snapshot",
)
_DEDUPE_REASON_LABELS = {
    "duplicate_job_url": "duplicate_job_url",
    "near_duplicate_job_posting": "near_duplicate_job_posting",
}
_EMPTY_REPAIR_ATTEMPT = {"performed": False, "missing_sections": []}
_FIT_LABEL_ORDER = {"skip": 0, "stretch": 1, "strong": 2}
_STAGE_ARTIFACT_SAMPLE_LIMIT = 20
_STAGE_ARTIFACT_TEXT_LIMIT = 240
PIPELINE_STATUS_RANKED_BLOCKED_BY_RERANKER = "ranked_blocked_by_reranker_fit"

def _prompt_runtime_metadata(
    config: dict[str, Any],
    *,
    stage_id: str,
    prompt_key: str,
) -> dict[str, Any]:
    stage_block = dict((config.get("prompts_runtime") or {}).get(stage_id) or {})
    prompt_block = dict(stage_block.get(prompt_key) or {})
    task_id = {
        ("enrich", "extraction"): "enrich_extraction",
        ("ranking", "ai_score"): "ranking_ai_score",
        ("cv_generation", "structured_write"): "cv_generation_structured_write",
    }.get((stage_id, prompt_key))
    customization = (
        get_prompt_replacement_metadata(task_id, config) if task_id is not None else {}
    )
    return {
        "prompt_id": str(prompt_block.get("prompt_id") or ""),
        "prompt_version": str(prompt_block.get("version") or ""),
        "template_path": str(prompt_block.get("template_path") or ""),
        "stage_id": str(prompt_block.get("stage_id") or ""),
        "prompt_customized": bool(customization.get("customized", False)),
        "prompt_replacement_sha256": customization.get("replacement_sha256"),
        "prompt_replacement_char_count": int(
            customization.get("replacement_char_count", 0)
        ),
    }

def _materialize_scoring_shortlist(
    raw_shortlist: list[dict[str, Any]],
    passed_jobs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge production retrieval evidence onto matching passed jobs."""
    passed_by_url: dict[str, dict[str, Any]] = {}
    for job in passed_jobs:
        job_url = extract_job_url(job)
        if not job_url:
            continue
        if job_url in passed_by_url:
            raise ValueError(f"ambiguous passed-job URL mapping: {job_url}")
        passed_by_url[job_url] = job
    scoring_shortlist: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for row in raw_shortlist:
        job_url = extract_job_url(row)
        if not job_url or job_url in seen_urls:
            continue
        passed_job = passed_by_url.get(job_url)
        if passed_job is None:
            continue
        seen_urls.add(job_url)
        normalized_row = normalize_shortlist_row(row)
        if isinstance(row.get("coverage"), dict):
            normalized_row["coverage"] = row["coverage"]
        elif isinstance(row.get("coverage_summary"), dict):
            normalized_row["coverage"] = row["coverage_summary"]
        scoring_shortlist.append(
            {
                **passed_job,
                "job_url": job_url,
                **normalized_row,
                "shortlist_origin": str(row.get("shortlist_origin") or "vector_search"),
            }
        )

    return scoring_shortlist



def _finalize_fresh_enriched_rows(
    rows: list[dict[str, Any]],
    *,
    raw_job_fingerprints: dict[str, str],
    enrich_contract_fingerprint: str,
) -> list[dict[str, Any]]:
    for row in rows:
        job_url = extract_job_url(row)
        if not job_url:
            continue
        row["raw_job_fingerprint"] = raw_job_fingerprints.get(job_url)
        row["enrich_contract_fingerprint"] = enrich_contract_fingerprint
        if str(row.get("enrich_reuse_status") or "") == ENRICHMENT_FALLBACK_STATUS:
            row["reuse_decision"] = build_reuse_decision(
                decision=ENRICHMENT_FALLBACK_STATUS,
                reason_code=str((row.get("enrichment_failure") or {}).get("code") or "enrichment_failed"),
                fingerprint=raw_job_fingerprints.get(job_url),
                source_artifact_type="enrich",
            )
            continue
        row["enrich_reuse_status"] = FRESH_ENRICHMENT_STATUS
        row["reuse_decision"] = build_reuse_decision(
            decision=FRESH_ENRICHMENT_STATUS,
            reason_code="no_reusable_enrichment_row",
            fingerprint=raw_job_fingerprints.get(job_url),
            source_artifact_type="enrich",
        )
    return rows


def _finalize_reused_enriched_row(
    row: dict[str, Any],
    *,
    raw_job_fingerprints: dict[str, str],
    enrich_contract_fingerprint: str,
) -> dict[str, Any]:
    job_url = extract_job_url(row)
    if not job_url:
        return row
    row["raw_job_fingerprint"] = raw_job_fingerprints.get(job_url)
    row["enrich_contract_fingerprint"] = enrich_contract_fingerprint
    row["enrich_reuse_status"] = REUSED_CACHED_ENRICHMENT_STATUS
    row["reuse_decision"] = build_reuse_decision(
        decision=REUSED_CACHED_ENRICHMENT_STATUS,
        reason_code="exact_fingerprint_match",
        fingerprint=raw_job_fingerprints.get(job_url),
        source_artifact_type="enrich",
    )
    return row
def _enrich_jobs_with_reuse(
    normalized_jobs: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    pipeline_store: PipelineStore | None = None,
    heartbeat_callback: Callable[[dict[str, Any]], None] | None = None,
    incremental_save_run_id: str | None = None,
    runtime_observations: list[dict[str, Any]] | None = None,
    cancellation_check: Callable[[], bool] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    import threading

    if not normalized_jobs:
        return [], []
    if pipeline_store is None:
        pipeline_store = PipelineStore(
            load_raw_jobs_fn=load_raw_jobs,
            load_candidate_profile_fn=load_candidate_profile,
            lookup_reusable_structured_jobs_fn=lookup_reusable_structured_jobs,
            load_structured_jobs_fn=load_structured_jobs,
            load_run_structured_jobs_fn=load_run_structured_jobs,
            store_filter_results_fn=store_filter_results,
            embed_and_store_jobs_fn=embed_and_store_jobs,
            store_shortlist_fn=store_shortlist,
            store_final_ranking_fn=store_final_ranking,
            store_cv_version_fn=store_cv_version,
        )

    raw_job_fingerprints: dict[str, str] = {}
    for job in normalized_jobs:
        job_url = extract_job_url(job)
        if not job_url:
            continue
        raw_job_fingerprints[job_url] = build_raw_job_fingerprint(job)["fingerprint"]

    enrich_contract_fingerprint = build_enrich_contract_fingerprint(config)["fingerprint"]
    enrich_reuse_enabled = _reuse_stage_enabled(config, "enrich")
    reused_rows_by_url = (
        pipeline_store.lookup_reusable_structured_jobs(
            normalized_jobs,
            config,
            raw_job_fingerprints=raw_job_fingerprints,
            enrich_contract_fingerprint=enrich_contract_fingerprint,
        )
        if enrich_reuse_enabled
        else {}
    )

    fresh_jobs = [
        job for job in normalized_jobs
        if extract_job_url(job) and extract_job_url(job) not in reused_rows_by_url
    ]
    fresh_rows: list[dict[str, Any]] = []
    saved_fresh_urls: set[str] = set()
    persistence_buffer: list[dict[str, Any]] = []

    def _run_enrich_call_with_polling(
        fn: Callable[[], list[dict[str, Any]]],
        *,
        timeout_secs: int | None = None,
        heartbeat_interval_secs: int | None = None,
        on_progress: Callable[[int, float], None] | None = None,
    ) -> list[dict[str, Any]]:
        result_holder: dict[str, Any] = {"rows": None, "error": None}

        def _target() -> None:
            try:
                result_holder["rows"] = fn()
            except Exception as exc:  # noqa: BLE001
                result_holder["error"] = exc

        worker = threading.Thread(target=_target, daemon=True)
        worker.start()
        started_at = time.monotonic()
        heartbeat_count = 0
        poll_interval = float(heartbeat_interval_secs or 1)

        while worker.is_alive():
            worker.join(timeout=poll_interval)
            elapsed = max(0.0, time.monotonic() - started_at)
            if timeout_secs is not None and elapsed >= float(timeout_secs):
                raise TimeoutError(f"Enrich timeout after {timeout_secs}s")
            if worker.is_alive() and on_progress is not None and heartbeat_interval_secs is not None:
                heartbeat_count += 1
                on_progress(heartbeat_count, elapsed)

        error = result_holder.get("error")
        if error is not None:
            raise error
        return list(result_holder.get("rows") or [])

    if fresh_jobs:
        debug_heartbeat_enabled = str(os.environ.get("FITCV_ENRICH_DEBUG_HEARTBEAT", "") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        emit_job_events_enabled = debug_heartbeat_enabled or str(
            os.environ.get("FITCV_ENRICH_EMIT_JOB_EVENTS", "") or ""
        ).strip().lower() in {"1", "true", "yes", "on"}
        heartbeat_interval_raw = str(os.environ.get("FITCV_ENRICH_HEARTBEAT_SECS", "15") or "15").strip()
        try:
            heartbeat_interval_secs = max(5, int(float(heartbeat_interval_raw)))
        except ValueError:
            heartbeat_interval_secs = 15

        def _check_cancellation() -> None:
            if cancellation_check is not None and cancellation_check():
                raise PipelineCancelled("Cancelled during enrichment")

        enrich_cancellation_callback = _check_cancellation if cancellation_check is not None else None

        def _save_fresh_rows(rows: list[dict[str, Any]]) -> None:
            pipeline_store.load_structured_jobs(rows, config)
            if incremental_save_run_id:
                pipeline_store.load_run_structured_jobs(rows, incremental_save_run_id, config)
            # Only publish progress once the cache and run-scoped result have saved.
            saved_fresh_urls.update(url for row in rows if (url := extract_job_url(row)))

        def _flush_persistence_buffer() -> None:
            if not persistence_buffer:
                return
            try:
                _save_fresh_rows(list(persistence_buffer))
            except Exception:  # noqa: BLE001
                logger.warning("Incremental enrichment persistence failed", exc_info=True)
                return
            persistence_buffer.clear()

        def _on_item_complete(row: dict[str, Any]) -> None:
            finalized_row = _finalize_fresh_enriched_rows(
                [row],
                raw_job_fingerprints=raw_job_fingerprints,
                enrich_contract_fingerprint=enrich_contract_fingerprint,
            )[0]
            if str(finalized_row.get("enrich_reuse_status") or "") != ENRICHMENT_FALLBACK_STATUS:
                persistence_buffer.append(finalized_row)
            if len(persistence_buffer) >= _ENRICH_PERSISTENCE_BUFFER_SIZE:
                _flush_persistence_buffer()

        job_index_by_url: dict[str, int] = {}
        job_index_lock = threading.Lock()
        next_job_index = 0

        def _job_event_callback(evt: dict[str, Any]) -> None:
            nonlocal next_job_index
            if not emit_job_events_enabled or heartbeat_callback is None:
                return
            phase = str(evt.get("phase") or "").strip()
            job_url = str(evt.get("job_url") or "").strip()
            if not phase or not job_url:
                return
            if phase == "job_start":
                with job_index_lock:
                    if job_url not in job_index_by_url:
                        next_job_index += 1
                        job_index_by_url[job_url] = next_job_index
            heartbeat_callback(
                {
                    **evt,
                    "index": job_index_by_url.get(job_url),
                    "total": len(fresh_jobs),
                }
            )

        if heartbeat_callback:
            heartbeat_callback(
                {
                    "phase": "work_start",
                    "fresh_jobs_total": len(fresh_jobs),
                    "fresh_jobs_completed": 0,
                    "reused_jobs_total": len(reused_rows_by_url),
                    "heartbeat_interval_secs": heartbeat_interval_secs,
                }
            )
        try:
            fresh_rows = _run_enrich_call_with_polling(
                lambda: enrich_batch(
                    fresh_jobs,
                    config,
                    job_event_callback=_job_event_callback if emit_job_events_enabled else None,
                    runtime_observation_callback=(
                        runtime_observations.append if runtime_observations is not None else None
                    ),
                    on_item_complete=_on_item_complete,
                    cancellation_callback=enrich_cancellation_callback,
                ),
                heartbeat_interval_secs=heartbeat_interval_secs,
                on_progress=(
                    lambda heartbeat_count, elapsed_secs: heartbeat_callback(
                        {
                            "phase": "work_progress",
                            "fresh_jobs_total": len(fresh_jobs),
                            "fresh_jobs_completed": len(saved_fresh_urls),
                            "reused_jobs_total": len(reused_rows_by_url),
                            "heartbeat_count": heartbeat_count,
                            "elapsed_secs": int(elapsed_secs),
                            "heartbeat_interval_secs": heartbeat_interval_secs,
                        }
                    ) if heartbeat_callback else None
                ),
            )
        except BaseException:
            _flush_persistence_buffer()
            raise
        _flush_persistence_buffer()
        _finalize_fresh_enriched_rows(
            fresh_rows,
            raw_job_fingerprints=raw_job_fingerprints,
            enrich_contract_fingerprint=enrich_contract_fingerprint,
        )
        pending_fresh_rows = [
            row
            for row in fresh_rows
            if (
                str(row.get("enrich_reuse_status") or "") != ENRICHMENT_FALLBACK_STATUS
                and (extract_job_url(row) or "") not in saved_fresh_urls
            )
        ]
        if pending_fresh_rows:
            _save_fresh_rows(pending_fresh_rows)

    fresh_rows_by_url = {
        extract_job_url(row): row
        for row in fresh_rows
        if extract_job_url(row)
    }
    enriched_rows: list[dict[str, Any]] = []
    reused_rows: list[dict[str, Any]] = []
    for job in normalized_jobs:
        job_url = extract_job_url(job)
        if not job_url:
            continue
        reused_row = reused_rows_by_url.get(job_url)
        if reused_row is not None:
            finalized_reused_row = _finalize_reused_enriched_row(
                reused_row,
                raw_job_fingerprints=raw_job_fingerprints,
                enrich_contract_fingerprint=enrich_contract_fingerprint,
            )
            reused_rows.append(finalized_reused_row)
            enriched_rows.append(finalized_reused_row)
            continue
        fresh_row = fresh_rows_by_url.get(job_url)
        if fresh_row is not None:
            enriched_rows.append(fresh_row)
    if incremental_save_run_id and reused_rows and pipeline_store is not None:
        pipeline_store.load_run_structured_jobs(
            reused_rows,
            incremental_save_run_id,
            config,
        )
    if fresh_jobs and heartbeat_callback:
        heartbeat_callback(
            {
                "phase": "work_done",
                "fresh_jobs_total": len(fresh_jobs),
                "fresh_jobs_completed": len(saved_fresh_urls),
                "reused_jobs_total": len(reused_rows_by_url),
                "fresh_rows_total": len(fresh_rows),
            }
        )
    return enriched_rows, fresh_rows

def _reuse_stage_enabled(config: dict[str, Any], stage: str) -> bool:
    return bool(resolve_reuse_stage_policy(config, stage).enabled)


def _merge_ranked_job_with_enriched_context(
    ranked_job: dict[str, Any],
    enriched_by_url: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    job_url = extract_job_url(ranked_job)
    enriched_job = enriched_by_url.get(job_url, {})
    if not enriched_job:
        return dict(ranked_job)
    return {
        **enriched_job,
        **ranked_job,
    }


def _build_export_results(
    *,
    raw_jobs: list[dict[str, Any]],
    enriched: list[dict[str, Any]],
    deduplicated_jobs: list[dict[str, Any]],
    pre_filter_rejected: list[dict[str, Any]],
    candidate_filter_rejected: list[dict[str, Any]],
    passed_jobs: list[dict[str, Any]],
    raw_shortlist: list[dict[str, Any]],
    shortlist_for_scoring: list[dict[str, Any]],
    ranking_inputs: list[dict[str, Any]],
    ranked: list[dict[str, Any]],
    cv_analysis_results: list[dict[str, Any]],
    cv_results: list[dict[str, Any]],
    cv_generation_debug_records: list[dict[str, Any]],
    vector_search_top_n: int,
    run_id: str = "unknown",
    stage_transition_artifacts: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    completed_boundary: str | None = None,
) -> list[dict[str, Any]]:
    ranking_config = config if config is not None else load_config()
    def _identity_seed(row: dict[str, Any]) -> dict[str, Any]:
        seeded = dict(row)
        seeded["source_job_url"] = extract_job_url(seeded)
        return seeded

    def _index_rows_by_identity(
        items: list[dict[str, Any]],
        *,
        transform: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        indexed: dict[str, dict[str, Any]] = {}
        for item in items:
            seeded = _identity_seed(item)
            payload = transform(seeded) if transform is not None else seeded
            for identity_key in job_identity_index_keys(seeded):
                indexed[identity_key] = payload
        return indexed

    def _unique_rows_by_url(
        items: list[dict[str, Any]],
        *,
        transform: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        candidates: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            seeded = _identity_seed(item)
            payload = transform(seeded) if transform is not None else seeded
            if transform is not None:
                payload = {
                    **payload,
                    **{
                        key: seeded[key]
                        for key in (
                            "run_job_id",
                            "raw_job_fingerprint",
                            "source_job_url",
                            "job_url",
                            "url",
                            "jobUrl",
                        )
                        if seeded.get(key) is not None and key not in payload
                    },
                }
            for identity_key in job_identity_keys(seeded):
                if identity_key.startswith("url:"):
                    candidates.setdefault(identity_key, []).append(payload)
        return {
            identity_key: rows[0]
            for identity_key, rows in candidates.items()
            if len(rows) == 1
        }

    def _identity_keys_for(row: dict[str, Any]) -> list[str]:
        return job_identity_keys(_identity_seed(row))

    raw_url_occurrence_counts: dict[str, int] = {}
    for raw_job in raw_jobs:
        for identity_key in _identity_keys_for(raw_job):
            if identity_key.startswith("url:"):
                raw_url_occurrence_counts[identity_key] = raw_url_occurrence_counts.get(identity_key, 0) + 1

    def _legacy_url_fallback(
        row: dict[str, Any],
        url_fallback: dict[str, dict[str, Any]] | None,
        *,
        reject_conflicting_stable_identity: bool = False,
    ) -> dict[str, Any] | None:
        if url_fallback is None:
            return None
        seeded = _identity_seed(row)
        for identity_key in job_identity_keys(seeded):
            if (
                identity_key.startswith("url:")
                and raw_url_occurrence_counts.get(identity_key) == 1
            ):
                candidate = url_fallback.get(identity_key)
                if candidate is None:
                    continue
                if reject_conflicting_stable_identity and _stable_identity_conflicts(seeded, candidate):
                    continue
                return candidate
        return None

    def _stable_identity_conflicts(
        left: dict[str, Any],
        right: dict[str, Any],
    ) -> bool:
        left_stable_keys = {
            key
            for key in job_identity_keys(_identity_seed(left))
            if key.startswith(("run:", "fp:"))
        }
        right_stable_keys = {
            key
            for key in job_identity_keys(_identity_seed(right))
            if key.startswith(("run:", "fp:"))
        }
        if not left_stable_keys or not right_stable_keys:
            return False
        return left_stable_keys.isdisjoint(right_stable_keys)

    def _lookup(
        indexed: dict[str, dict[str, Any]],
        row: dict[str, Any],
        url_fallback: dict[str, dict[str, Any]] | None = None,
        *,
        reject_conflicting_stable_identity: bool = False,
    ) -> dict[str, Any] | None:
        seeded = _identity_seed(row)
        for identity_key in job_identity_index_keys(seeded):
            match = indexed.get(identity_key)
            if match is not None:
                return match
        return _legacy_url_fallback(
            seeded,
            url_fallback,
            reject_conflicting_stable_identity=reject_conflicting_stable_identity,
        )

    def _matches(
        identity_index: set[str],
        row: dict[str, Any],
        url_fallback: dict[str, dict[str, Any]] | None = None,
        *,
        reject_conflicting_stable_identity: bool = False,
    ) -> bool:
        seeded = _identity_seed(row)
        return any(
            identity_key in identity_index
            for identity_key in job_identity_index_keys(seeded)
        ) or _legacy_url_fallback(
            seeded,
            url_fallback,
            reject_conflicting_stable_identity=reject_conflicting_stable_identity,
        ) is not None

    enriched_by_identity = _index_rows_by_identity(enriched)
    enriched_by_url = _unique_rows_by_url(enriched)
    passed_by_identity = _index_rows_by_identity(passed_jobs)
    passed_by_url = _unique_rows_by_url(passed_jobs)
    raw_shortlist_by_identity = _index_rows_by_identity(raw_shortlist, transform=normalize_shortlist_row)
    raw_shortlist_by_url = _unique_rows_by_url(raw_shortlist, transform=normalize_shortlist_row)
    scoring_shortlist_by_identity = _index_rows_by_identity(shortlist_for_scoring, transform=normalize_shortlist_row)
    scoring_shortlist_by_url = _unique_rows_by_url(shortlist_for_scoring, transform=normalize_shortlist_row)
    scoring_by_identity = _index_rows_by_identity(ranking_inputs)
    scoring_by_url = _unique_rows_by_url(ranking_inputs)
    ranked_by_identity = _index_rows_by_identity(ranked)
    ranked_by_url = _unique_rows_by_url(ranked)
    analysis_by_identity = _index_rows_by_identity(cv_analysis_results)
    analysis_by_url = _unique_rows_by_url(cv_analysis_results)
    cv_by_identity = _index_rows_by_identity(cv_results)
    cv_by_url = _unique_rows_by_url(cv_results)
    passed_job_urls = {extract_job_url(job) for job in passed_jobs if extract_job_url(job)}
    debug_by_identity = _index_rows_by_identity(cv_generation_debug_records)
    debug_by_url = _unique_rows_by_url(cv_generation_debug_records)
    blocked_by_reranker_debug_by_url = _unique_rows_by_url(
        [
            record
            for record in cv_generation_debug_records
            if str(record.get("status") or "") == CV_ANALYSIS_BLOCKED_BY_RERANKER_STATUS
        ]
    )
    skipped_fit_gate_debug_by_url = _unique_rows_by_url(
        [
            record
            for record in cv_generation_debug_records
            if str(record.get("status") or "") == "skipped_fit_gate"
        ]
    )
    skipped_fit_gate_identity_keys = {
        identity_key
        for record in cv_generation_debug_records
        if str(record.get("status") or "") == "skipped_fit_gate"
        for identity_key in job_identity_index_keys(_identity_seed(record))
    }
    blocked_by_reranker_identity_keys = {
        identity_key
        for record in cv_generation_debug_records
        if str(record.get("status") or "") == CV_ANALYSIS_BLOCKED_BY_RERANKER_STATUS
        for identity_key in job_identity_index_keys(_identity_seed(record))
    }
    deduplicated_by_input_index = {
        int(job.get("input_index", -1)): job
        for job in deduplicated_jobs
        if job.get("input_index") is not None
    }

    rule_filter_marks_by_identity: dict[str, list[dict[str, Any]]] = {}
    for job in passed_jobs:
        marks = list(job.get("marks") or [])
        for identity_key in job_identity_index_keys(_identity_seed(job)):
            rule_filter_marks_by_identity[identity_key] = marks
    rejected_before_enrichment_identity_keys: set[str] = set()
    rejected_after_enrichment_identity_keys: set[str] = set()
    rejected_before_enrichment_by_identity = _index_rows_by_identity(pre_filter_rejected)
    rejected_after_enrichment_by_identity = _index_rows_by_identity(candidate_filter_rejected)
    rejected_before_enrichment_by_url = _unique_rows_by_url(pre_filter_rejected)
    rejected_after_enrichment_by_url = _unique_rows_by_url(candidate_filter_rejected)
    for rejected in pre_filter_rejected:
        for identity_key in job_identity_index_keys(_identity_seed(rejected)):
            rejected_before_enrichment_identity_keys.add(identity_key)
    for rejected in candidate_filter_rejected:
        for identity_key in job_identity_index_keys(_identity_seed(rejected)):
            rejected_after_enrichment_identity_keys.add(identity_key)

    def _status_for(raw_job: dict[str, Any]) -> str:
        if _lookup(
            cv_by_identity,
            raw_job,
            cv_by_url,
            reject_conflicting_stable_identity=True,
        ) is not None:
            return "ranked_with_cv"
        scoring_row = _lookup(
            scoring_by_identity,
            raw_job,
            scoring_by_url,
            reject_conflicting_stable_identity=True,
        )
        if scoring_row is not None and normalize_score_state(scoring_row)["score_status"] != SCORE_STATUS_VALID:
            return "ranking_unavailable"
        if _matches(
            blocked_by_reranker_identity_keys,
            raw_job,
            blocked_by_reranker_debug_by_url,
            reject_conflicting_stable_identity=True,
        ):
            return PIPELINE_STATUS_RANKED_BLOCKED_BY_RERANKER
        if _matches(
            skipped_fit_gate_identity_keys,
            raw_job,
            skipped_fit_gate_debug_by_url,
            reject_conflicting_stable_identity=True,
        ):
            return "ranked_skipped_fit_gate"
        if _lookup(
            ranked_by_identity,
            raw_job,
            ranked_by_url,
            reject_conflicting_stable_identity=True,
        ) is not None:
            return "ranked_no_cv"
        if _matches(
            rejected_before_enrichment_identity_keys,
            raw_job,
            rejected_before_enrichment_by_url,
            reject_conflicting_stable_identity=True,
        ):
            return "rejected_before_enrichment"
        if _matches(
            rejected_after_enrichment_identity_keys,
            raw_job,
            rejected_after_enrichment_by_url,
            reject_conflicting_stable_identity=True,
        ):
            return "rejected_after_enrichment"
        if scoring_row is not None:
            return "scored_not_ranked"
        if _lookup(
            scoring_shortlist_by_identity,
            raw_job,
            scoring_shortlist_by_url,
            reject_conflicting_stable_identity=True,
        ) is not None:
            return "shortlisted_not_scored"
        if _lookup(
            passed_by_identity,
            raw_job,
            passed_by_url,
            reject_conflicting_stable_identity=True,
        ) is not None:
            return "not_shortlisted"
        return "unknown_pipeline_state"

    def _sort_key(row: dict[str, Any]) -> tuple[int, float, str, str, int, int]:
        status = str(row["pipeline_status"])
        category = {
            "ranked_with_cv": 0,
            PIPELINE_STATUS_RANKED_BLOCKED_BY_RERANKER: 1,
            "ranked_skipped_fit_gate": 2,
            "ranked_no_cv": 3,
            "not_shortlisted": 4,
            "shortlisted_not_scored": 5,
            "scored_not_ranked": 6,
            "rejected_after_enrichment": 7,
            "rejected_before_enrichment": 8,
            "deduplicated_before_enrichment": 9,
            "unknown_pipeline_state": 10,
            "ranking_unavailable": 11,
        }.get(status, 10)
        scores = dict(row.get("scores") or {})
        baseline_fit = float(scores.get("baseline_fit") or 0.0)
        raw_job_fingerprint = str(row.get("raw_job_fingerprint") or "")
        job_url = str(row.get("job_url") or "")
        rank = int(row.get("rank") or 0) or 999999
        input_index = int(row.get("_input_index") or 0)
        return (category, -baseline_fit, raw_job_fingerprint, job_url, rank, input_index)

    rows: list[dict[str, Any]] = []
    for input_index, raw_job in enumerate(raw_jobs):
        job_url = extract_job_url(raw_job)
        seeded_raw_job = _identity_seed(raw_job)
        enriched_job = _lookup(enriched_by_identity, seeded_raw_job, enriched_by_url)
        deduplicated_job = deduplicated_by_input_index.get(input_index)
        score_source = {
            **(
                _lookup(
                    scoring_shortlist_by_identity,
                    seeded_raw_job,
                    scoring_shortlist_by_url,
                    reject_conflicting_stable_identity=True,
                )
                or {}
            ),
            **(
                _lookup(
                    scoring_by_identity,
                    seeded_raw_job,
                    scoring_by_url,
                    reject_conflicting_stable_identity=True,
                )
                or {}
            ),
            **(
                _lookup(
                    ranked_by_identity,
                    seeded_raw_job,
                    ranked_by_url,
                    reject_conflicting_stable_identity=True,
                )
                or {}
            ),
        }
        cv_row = _lookup(
            cv_by_identity,
            seeded_raw_job,
            cv_by_url,
            reject_conflicting_stable_identity=True,
        )
        analysis_row = _lookup(analysis_by_identity, seeded_raw_job, analysis_by_url)
        cv_payload = None
        if cv_row is not None:
            runtime_observations = list(cv_row.get("llm_runtime_observations") or [])
            runtime_provenance = {}
            if runtime_observations and isinstance(runtime_observations[-1], dict):
                evidence = runtime_observations[-1].get("evidence")
                if isinstance(evidence, dict) and isinstance(evidence.get("provenance"), dict):
                    runtime_provenance = dict(evidence["provenance"])
            cv_payload = {
                "version_id": cv_row.get("cv_version_id"),
                "ranking_fit_label": cv_row.get("ranking_fit_label") or cv_row.get("fit_classification"),
                "fit_classification": cv_row.get("fit_classification"),
                "model_used": cv_row.get("cv_generation_model"),
                "runtime_path": runtime_provenance.get("runtime_path"),
                "provider": runtime_provenance.get("provider"),
                "prompt_id": cv_row.get("cv_prompt_id"),
                "prompt_template_path": cv_row.get("cv_prompt_template_path"),
                "schema_version": (
                    cv_row.get("structured_cv", {}) or {}
                ).get("schema_version") if isinstance(cv_row.get("structured_cv"), dict) else None,
                "structured": cv_row.get("structured_cv"),
                "markdown": cv_row.get("cv_markdown"),
                "created_at": cv_row.get("generated_at"),
            }
        pipeline_status = _status_for(seeded_raw_job)
        rejection_row = _lookup(
            rejected_before_enrichment_by_identity,
            seeded_raw_job,
            rejected_before_enrichment_by_url,
            reject_conflicting_stable_identity=True,
        )
        if rejection_row is None:
            rejection_row = _lookup(
                rejected_after_enrichment_by_identity,
                seeded_raw_job,
                rejected_after_enrichment_by_url,
                reject_conflicting_stable_identity=True,
            )
        reject_reasons = list((rejection_row or {}).get("reasons") or [])
        rule_filter_marks = list((rejection_row or {}).get("marks") or [])
        if not rule_filter_marks:
            rule_filter_marks = next(
                (
                    rule_filter_marks_by_identity[identity_key]
                    for identity_key in job_identity_index_keys(seeded_raw_job)
                    if identity_key in rule_filter_marks_by_identity
                ),
                [],
            )
        if deduplicated_job is not None:
            pipeline_status = "deduplicated_before_enrichment"
            reject_reasons = [
                _DEDUPE_REASON_LABELS.get(str(deduplicated_job.get("dedupe_reason") or ""), "deduplicated_before_enrichment")
            ]
            score_source = {}

        raw_shortlist_row = _lookup(raw_shortlist_by_identity, seeded_raw_job, raw_shortlist_by_url)
        scoring_shortlist_row = _lookup(
            scoring_shortlist_by_identity,
            seeded_raw_job,
            scoring_shortlist_by_url,
        )
        matched_passed_job = _lookup(
            passed_by_identity,
            seeded_raw_job,
            passed_by_url,
            reject_conflicting_stable_identity=True,
        )
        matched_passed_job_url = extract_job_url(matched_passed_job or {})
        if matched_passed_job is not None and matched_passed_job_url:
            shortlist_status = _shortlist_status_for_export_row(
                job_url=matched_passed_job_url,
                passed_job_urls=passed_job_urls,
                raw_shortlist_row=raw_shortlist_row,
                scoring_shortlist_row=scoring_shortlist_row,
            )
        else:
            shortlist_status = "not_applicable"

        ranking_fit_label = resolve_fit_label_for_row(score_source, ranking_config)
        ranking_fit_source = (
            "baseline_fit_thresholds"
            if ranking_fit_label is not None
            else "baseline_fit_thresholds"
            if score_source.get("baseline_fit") is not None
            else None
        )
        debug_row = _lookup(
            debug_by_identity,
            seeded_raw_job,
            debug_by_url,
            reject_conflicting_stable_identity=True,
        )
        if debug_row is not None:
            cv_status = str(debug_row.get("status") or "not_attempted")
        elif _lookup(
            ranked_by_identity,
            seeded_raw_job,
            ranked_by_url,
            reject_conflicting_stable_identity=True,
        ) is not None:
            cv_status = "not_attempted"
        else:
            cv_status = "not_applicable"
        # Artifact existence and content acceptance are independent. The current
        # persisted version owns its status even if an older debug attempt disagrees.
        persisted_status = str((cv_row or {}).get("generation_status") or "").strip()
        persisted_cv_status = {
            "generated": "accepted",
            "review_required": "review_required",
            "not_validated": "not_validated",
        }.get(persisted_status)
        # Legacy rows can lack generation_status. Do not let a review state
        # from a different version overwrite an existing accepted artifact.
        persisted_version_id = str((cv_row or {}).get("cv_version_id") or "").strip()
        debug_version_id = str((debug_row or {}).get("cv_version_id") or "").strip()
        if persisted_cv_status is None and persisted_version_id and debug_version_id and persisted_version_id != debug_version_id:
            persisted_cv_status = "accepted"
        if pipeline_status == "ranked_with_cv" and persisted_cv_status is not None:
            cv_status = persisted_cv_status
        if (
            isinstance(debug_row, dict)
            and isinstance(debug_row.get("decision_chain"), dict)
            and (persisted_cv_status is None or debug_row.get("status") == cv_status)
        ):
            decision_chain = dict(debug_row["decision_chain"])
        else:
            decision_chain = _build_decision_chain(
                shortlist_status=shortlist_status,
                advanced_to_scoring=(
                    _lookup(
                        scoring_shortlist_by_identity,
                        seeded_raw_job,
                        scoring_shortlist_by_url,
                    )
                    is not None
                ),
                ranking_fit_label=ranking_fit_label,
                ranking_fit_source=ranking_fit_source,
                cv_status=cv_status,
            )
        truth_source = debug_row if isinstance(debug_row, dict) else analysis_row if isinstance(analysis_row, dict) else cv_row
        truth_status = truth_source.get("status") if isinstance(truth_source, dict) else None
        if pipeline_status == "ranked_with_cv" and persisted_cv_status is not None:
            truth_status = persisted_cv_status
        if not str(truth_status or "").strip() and isinstance(cv_row, dict) and cv_row.get("cv_version_id"):
            truth_status = "accepted"
        truth_fields = _deterministic_truth_fields(truth_status)
        score_projection = project_legacy_ranking_aliases(
            {
                "baseline_fit": score_source.get("baseline_fit"),
                "baseline_fit_label": ranking_fit_label,
                "baseline_rank": score_source.get("baseline_rank"),
            }
        )
        score_projection.update(
            {
                "ai_score": score_source.get("ai_score"),
                "score_status": score_source.get("score_status"),
                "failure_code": score_source.get("failure_code"),
            }
        )
        # A live snapshot describes only the stage that has actually run.
        # Absence of downstream rows does not yet mean rejection or exclusion.
        if (
            completed_boundary == "enrich"
            and pipeline_status == "unknown_pipeline_state"
            and enriched_job is not None
        ):
            pipeline_status = "enriched"
        elif completed_boundary == "rule_filter" and pipeline_status == "not_shortlisted":
            pipeline_status = "screening_passed"
        elif completed_boundary == "shortlist" and pipeline_status == "shortlisted_not_scored":
            pipeline_status = "shortlist_admitted"
        elif completed_boundary == "ranking" and pipeline_status == "ranked_no_cv" and debug_row is None:
            pipeline_status = "ranked_for_cv"
        native_status = pipeline_status
        if pipeline_status == "ranked_with_cv" and cv_status in {"review_required", "not_validated"}:
            # Keep ranked_with_cv and download metadata for usable drafts, but
            # project their content decision as held, never accepted.
            native_status = cv_status
        elif pipeline_status == "ranked_no_cv" and cv_status in {
            "review_required",
            "not_validated",
            "validation_failed",
            "generation_failed",
            "persistence_failed",
            "analysis_failed",
        }:
            native_status = cv_status
        outcome_projection = project_pipeline_status_outcome(native_status)
        reason_code = outcome_projection["reason_code"]
        if native_status == "review_required" and isinstance(debug_row, dict):
            reason_code = str(
                debug_row.get("review_required_reason_code")
                or "review_gate_manual_required"
            )
        elif native_status in {"rejected_after_enrichment", "rejected_before_enrichment"}:
            candidate_reason = str(reject_reasons[0] if reject_reasons else "").strip()
            if candidate_reason and candidate_reason == candidate_reason.lower() and all(
                character.isalnum() or character == "_" for character in candidate_reason
            ):
                reason_code = candidate_reason
        elif native_status == "deduplicated_before_enrichment" and deduplicated_job is not None:
            dedupe_reason = str(deduplicated_job.get("dedupe_reason") or "").strip()
            if dedupe_reason in {"duplicate_job_url", "near_duplicate_job_posting"}:
                reason_code = dedupe_reason
        job_key = f"input:{input_index}"
        evidence_record: dict[str, Any] = {
            "record_key": job_key,
            "job_url": job_url or None,
            "raw_job_fingerprint": str(
                (enriched_job or {}).get("raw_job_fingerprint")
                or raw_job.get("raw_job_fingerprint")
                or score_source.get("raw_job_fingerprint")
                or ""
            ) or None,
            "stage_status": native_status,
            "reason_code": reason_code,
            "reject_reasons": [str(value) for value in reject_reasons[:16]],
            "rule_filter_mark_codes": [
                str(mark.get("code") or "")
                for mark in rule_filter_marks[:16]
                if isinstance(mark, dict) and str(mark.get("code") or "")
            ],
            "cv_status": cv_status,
            "recommendation": (
                str(analysis_row.get("fit_classification") or "").strip() or None
                if isinstance(analysis_row, dict)
                else None
            ),
            "ranking_fit_label": ranking_fit_label,
            "ranking_score": score_source.get("baseline_fit"),
            "ai_score": score_source.get("ai_score"),
            "baseline_rank": score_source.get("baseline_rank"),
            "final_rank": score_source.get("final_rank") or score_source.get("baseline_rank"),
            "ranking_score_reasoning": score_source.get("score_reasoning"),
            "ranking_key_risks": list(score_source.get("key_risks") or []),
            "required_language_gap_fraction": score_source.get("required_language_gap_fraction"),
            "language_penalty": score_source.get("language_penalty"),
            "objective_credential_marks": [
                mark for mark in rule_filter_marks
                if str(mark.get("code") or "") in {"objective_credential_review", "objective_credential_conflict"}
            ],
            "experience_evidence_summary": (
                dict(analysis_row.get("experience_evidence_summary") or {})
                if isinstance(analysis_row, dict)
                else {}
            ),
        }
        failure_diagnostic = (
            dict(debug_row.get("failure_diagnostic"))
            if isinstance(debug_row, dict)
            and isinstance(debug_row.get("failure_diagnostic"), dict)
            else None
        )
        if failure_diagnostic:
            evidence_record["failure_diagnostic"] = failure_diagnostic
        evidence_bytes = json.dumps(
            evidence_record,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        evidence_fingerprint = f"sha256:{hashlib.sha256(evidence_bytes).hexdigest()}"
        evidence_record["fingerprint"] = evidence_fingerprint
        if isinstance(stage_transition_artifacts, dict):
            stages = stage_transition_artifacts.setdefault("stages", {})
            if isinstance(stages, dict):
                stage_artifact = stages.setdefault(outcome_projection["stage"], {})
                if isinstance(stage_artifact, dict):
                    records = stage_artifact.setdefault("outcome_evidence_records", [])
                    if isinstance(records, list):
                        records.append(evidence_record)
        evidence_ref = {
            "artifact": f"{outcome_projection['stage']}.json",
            "fingerprint": evidence_fingerprint,
            "record_key": job_key,
        }
        job_outcome = build_job_outcome_fact(
            run_id=run_id,
            input_index=input_index,
            job_url=job_url or None,
            attempt_id=(
                str(debug_row.get("attempt_id") or "").strip() or None
                if isinstance(debug_row, dict)
                else None
            ),
            stage_status=native_status,
            stage=outcome_projection["stage"],
            outcome=outcome_projection["outcome"],
            reason_code=reason_code,
            reason_facts=(
                {
                    "failure_stage": failure_diagnostic.get("stage"),
                    "failure_code": failure_diagnostic.get("code"),
                    "failure_diagnostic_ref": failure_diagnostic.get("diagnostic_ref"),
                    "failure_source": failure_diagnostic.get("source"),
                    "failure_occurrence_id": failure_diagnostic.get("occurrence_id"),
                    "failure_attempt_count": failure_diagnostic.get("attempt_count"),
                }
                if failure_diagnostic
                else {}
            ),
            policy_version=(
                str(debug_row.get("policy_version") or "").strip() or None
                if isinstance(debug_row, dict)
                else None
            ),
            trace_id=(
                str(debug_row.get("trace_id") or "").strip() or None
                if isinstance(debug_row, dict)
                else None
            ),
            evidence_ref=evidence_ref,
            projection_status=outcome_projection["projection_status"],
            occurred_at=datetime.datetime.now(datetime.timezone.utc),
        )

        rows.append(
            {
                "job_url": job_url,
                "run_job_id": (
                    str(
                        raw_job.get("run_job_id")
                        or (enriched_job or {}).get("run_job_id")
                        or score_source.get("run_job_id")
                        or (analysis_row or {}).get("run_job_id")
                        or (cv_row or {}).get("run_job_id")
                        or ""
                    ).strip()
                    or None
                ),
                "source_job_url": str(raw_job.get("source_job_url") or job_url),
                "raw_job_fingerprint": (
                    str(
                        (enriched_job or {}).get("raw_job_fingerprint")
                        or raw_job.get("raw_job_fingerprint")
                        or score_source.get("raw_job_fingerprint")
                        or ""
                    ).strip()
                    or None
                ),
                "shortlist_origin": score_source.get("shortlist_origin"),
                "normalized_embedding": score_source.get("normalized_embedding"),
                "embedding_vector_fingerprint": score_source.get("embedding_vector_fingerprint"),
                "embedding_contract_fingerprint": score_source.get("embedding_contract_fingerprint"),
                "job_title": extract_job_title(enriched_job or raw_job or {}),
                "company": (enriched_job or raw_job or {}).get("company_name")
                or (enriched_job or raw_job or {}).get("companyName"),
                "location_type": (enriched_job or {}).get("location_type"),
                "seniority": (enriched_job or {}).get("seniority"),
                "job_family": (enriched_job or {}).get("job_family"),
                "domain": (enriched_job or {}).get("domain"),
                "pipeline_status": pipeline_status,
                "score_status": score_source.get("score_status"),
                "failure_code": score_source.get("failure_code"),
                **truth_fields,
                "reject_reasons": reject_reasons,
                "rule_filter_marks": rule_filter_marks,
                "scores": {
                    **score_projection,
                    "holistic_ai_fit": score_source.get("holistic_ai_fit"),
                    "required_language_gap_fraction": score_source.get("required_language_gap_fraction"),
                    "language_penalty": score_source.get("language_penalty"),
                    "ranking_score_reasoning": score_source.get("score_reasoning"),
                    "ranking_key_risks": list(score_source.get("key_risks") or []),
                    "structured_fit": score_source.get("structured_fit"),
                    "normalized_factors": score_source.get("normalized_factors"),
                    "ranking_contract_fingerprint": score_source.get("ranking_contract_fingerprint"),
                    "vector_score": score_source.get("vector_similarity"),
                    "ai_score_reuse_status": score_source.get("ai_score_reuse_status"),
                    "ai_score_input_fingerprint": score_source.get("ai_score_input_fingerprint"),
                },
                "cv_analysis": (
                    {
                        "status": analysis_row.get("status"),
                        "analysis_reuse_status": analysis_row.get("analysis_reuse_status"),
                        "analysis_input_fingerprint": analysis_row.get("analysis_input_fingerprint"),
                        "fit_classification": analysis_row.get("fit_classification"),
                        "ranking_fit_label": analysis_row.get("ranking_fit_label"),
                        "experience_evidence_summary": analysis_row.get("experience_evidence_summary") or {},
                    }
                    if analysis_row is not None
                    else None
                ),
                "decision_chain": decision_chain,
                "failure_diagnostic": failure_diagnostic,
                "rank": score_source.get("final_rank") or score_source.get("baseline_rank"),
                "cv": (
                    {
                        key: value
                        for key, value in (cv_payload or {}).items()
                        if key not in {"structured", "markdown"}
                    }
                    if cv_payload is not None
                    else None
                ),
                "job_outcome": job_outcome,
                "_input_index": input_index,
            }
        )

    rows.sort(key=_sort_key)
    for row in rows:
        row.pop("_input_index", None)
    return rows


class PipelineCancelled(Exception):
    """Raised when a cooperative cancellation checkpoint is triggered."""


def _validate_pipeline_stage_name(stage_name: str | None) -> str | None:
    if stage_name is None:
        return None
    normalized = str(stage_name).strip()
    if normalized == "cv_analysis":
        normalized = "cv_generation"
    if normalized not in _PIPELINE_STAGE_SET:
        raise ValueError(f"Unknown pipeline stage: {stage_name!r}")
    return normalized


def _normalize_late_stage_reuse_snapshots(reuse_snapshots: dict[str, Any] | None) -> dict[str, list[dict[str, Any]]]:
    payload = dict(reuse_snapshots or {})
    ranking_rows: list[dict[str, Any]] = []
    for item in list(payload.get("ranking_ai_scores") or []):
        if not isinstance(item, dict):
            continue
        ai_score_row = item.get("ai_score_row")
        if isinstance(ai_score_row, dict):
            score_state = normalize_score_state(ai_score_row)
            if score_state["score_status"] != SCORE_STATUS_VALID:
                continue
        ranking_rows.append(dict(item))
    return {
        "ranking_ai_scores": ranking_rows,
        "cv_analysis_records": [
            dict(item)
            for item in list(payload.get("cv_analysis_records") or [])
            if isinstance(item, dict)
        ],
    }


def _index_late_stage_reuse_rows(
    rows: list[dict[str, Any]],
    *,
    fingerprint_key: str,
    payload_key: str,
) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        fingerprint = str(row.get(fingerprint_key) or "").strip()
        payload = row.get(payload_key)
        if not fingerprint or not isinstance(payload, dict) or fingerprint in indexed:
            continue
        indexed[fingerprint] = deepcopy(payload)
    return indexed


def lookup_reusable_stage_results(
    stage_id: str,
    input_fingerprints: list[str],
    *,
    candidate_identity: str | None = None,
    config_fingerprint: str | None = None,
    policy_fingerprint: str | None = None,
    source_scope: str | None = None,
    allowed_statuses: tuple[str, ...] = ("valid",),
    limit: int = 500,
    batch_size: int | None = None,
) -> dict[str, dict[str, Any]]:
    from fitcv_cp import sqlite_store as cp_sqlite_store

    kwargs: dict[str, Any] = {
        "candidate_identity": candidate_identity,
        "config_fingerprint": config_fingerprint,
        "policy_fingerprint": policy_fingerprint,
        "source_scope": source_scope,
        "allowed_statuses": allowed_statuses,
        "limit": limit,
    }
    if batch_size is not None:
        kwargs["batch_size"] = batch_size
    return cp_sqlite_store.lookup_reusable_stage_results(
        stage_id,
        input_fingerprints,
        **kwargs,
    )


def store_reusable_stage_results(entries: list[dict[str, Any]]) -> int:
    from fitcv_cp import sqlite_store as cp_sqlite_store

    return cp_sqlite_store.store_reusable_stage_entries(entries)


def _publish_direct_ranking_reuse_after_commit(
    *,
    run_id: str,
    entries: list[dict[str, Any]],
) -> str:
    if not entries:
        return "not_required"
    scopes = {str(entry.get("scope") or "").strip().lower() for entry in entries}
    if len(scopes) != 1:
        return "ineligible"
    scope = next(iter(scopes))
    expected_status = {
        "succeeded": "succeeded",
        "checkpointed": "awaiting_continue",
    }.get(scope)
    if expected_status is None:
        return "ineligible"
    try:
        from fitcv_cp import sqlite_store as cp_sqlite_store

        committed_run = cp_sqlite_store.get_run(run_id)
        if committed_run is None:
            return "deferred"
        status = getattr(committed_run, "status", None)
        status_value = str(getattr(status, "value", status) or "")
        if status_value != expected_status:
            if status_value in {"queued", "running", "awaiting_continue"}:
                return "deferred"
            return "ineligible"
        if scope == "checkpointed" and str(
            getattr(committed_run, "checkpoint_status", "") or ""
        ) != "awaiting_continue":
            return "deferred"
        store_reusable_stage_results(entries)
        return "published"
    except Exception:
        logger.warning(
            "[run_id=%s] Failed to publish committed indexed ranking reuse entries",
            run_id,
            exc_info=True,
        )
        return "failed"


def _stable_reuse_sha256(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _build_candidate_reuse_identity(
    profile: Mapping[str, Any] | None,
    evidence_projection: Mapping[str, Any] | None = None,
) -> str:
    profile_dict = dict(profile or {})
    candidate_profile_id = str(runtime_profile_value(profile_dict, "candidate_profile_id") or "").strip()
    candidate_profile_revision = str(
        runtime_profile_value(profile_dict, "candidate_profile_revision")
        or runtime_profile_value(profile_dict, "revision")
        or ""
    ).strip()
    projection_fingerprint = str((evidence_projection or {}).get("fingerprint") or "").strip()
    if not projection_fingerprint and profile_dict:
        try:
            projection_fingerprint = str(
                build_evidence_projection(converge_candidate_profile_for_runtime(profile_dict)).get("fingerprint")
                or ""
            ).strip()
        except Exception:
            projection_fingerprint = ""
    if not (candidate_profile_id or candidate_profile_revision or projection_fingerprint):
        return ""
    return _stable_reuse_sha256(
        {
            "schema_version": "candidate_reuse_identity_v1",
            "candidate_profile_id": candidate_profile_id,
            "candidate_profile_revision": candidate_profile_revision,
            "projection_fingerprint": projection_fingerprint,
        }
    )


def _build_stage_config_fingerprint(
    config: Mapping[str, Any],
    *,
    stage: str,
    prompt_meta: Mapping[str, Any] | None = None,
    prompt_version: str | None = None,
    enabled_sections: Iterable[str] | None = None,
) -> str:
    cfg = dict(config or {})
    stage_name = str(stage or "").strip()
    if stage_name == "ranking":
        ai_score_contract = build_ai_score_contract_fingerprint(cfg)["fingerprint"]
        pipeline_cfg = dict(cfg.get("pipeline") or {})
        return _stable_reuse_sha256(
            {
                "stage": "ranking",
                "ai_score_contract": ai_score_contract,
                "ai_score_top_n": pipeline_cfg.get("ai_score_top_n"),
                "final_top_n": pipeline_cfg.get("final_top_n"),
                "ai_score": dict(cfg.get("ai_score") or {}),
                "model_routing": dict(((cfg.get("control_plane") or {}).get("model_routing") or {})),
                "llm": dict(cfg.get("llm") or {}),
            }
        )
    if stage_name == "cv_generation":
        cv_cfg = dict(cfg.get("cv") or {})
        workflow_cfg = {
            k: v for k, v in dict(cv_cfg.get("workflow") or {}).items() if k != "regenerate"
        }
        routing = resolve_cv_generation_routing_snapshot(
            cfg,
            default_model=get_cv_generation_model(cfg),
        )
        resolved_prompt_meta = (
            dict(prompt_meta)
            if prompt_meta is not None
            else _prompt_runtime_metadata(cfg, stage_id="cv_generation", prompt_key="structured_write")
        )
        resolved_prompt_version = (
            prompt_version if prompt_version is not None else get_cv_generation_prompt_version(cfg)
        )
        resolved_enabled_sections = sorted(
            enabled_sections if enabled_sections is not None else _cv_generation_enabled_sections(cfg)
        )
        template_path_str = str(resolved_prompt_meta.get("template_path") or "").strip()
        template_bytes_sha256 = ""
        if template_path_str:
            try:
                template_bytes_sha256 = hashlib.sha256(Path(template_path_str).read_bytes()).hexdigest()
            except OSError:
                template_bytes_sha256 = ""
        return _stable_reuse_sha256(
            {
                "stage": "cv_generation",
                "routing": {
                    "provider": str(routing.get("provider") or ""),
                    "model": str(routing.get("model") or ""),
                    "base_url": str(routing.get("base_url") or ""),
                    "wire_api": str(routing.get("wire_api") or ""),
                },
                "prompt_meta": resolved_prompt_meta,
                "prompt_version": resolved_prompt_version,
                "template_bytes_sha256": template_bytes_sha256,
                "workflow": workflow_cfg,
                "composition": dict(cv_cfg.get("composition") or {}),
                "renderer": dict(cv_cfg.get("renderer") or {}),
                "enabled_sections": resolved_enabled_sections,
                "enrichment_version": str(cfg.get("enrichment_version") or "v1"),
            }
        )
    return _stable_reuse_sha256({"stage": stage_name, "config": cfg})


def _build_stage_policy_fingerprint(config: Mapping[str, Any], *, stage: str) -> str:
    cfg = dict(config or {})
    stage_name = str(stage or "").strip()
    policy = resolve_reuse_stage_policy(cfg, stage_name)
    if stage_name == "ranking":
        return _stable_reuse_sha256(
            {
                "stage": "ranking",
                "match_mode": policy.match_mode,
                "ranking_policy": dict(cfg.get("ranking_policy") or {}),
                "eligibility_policy": dict(cfg.get("eligibility_policy") or {}),
                "ranking_score_contract_version": RANKING_SCORE_CONTRACT_VERSION,
                "ranking_order_version": ranking_order_for_policy(cfg.get("ranking_policy") or {}),
            }
        )
    if stage_name == "cv_generation":
        cv_cfg = dict(cfg.get("cv") or {})
        return _stable_reuse_sha256(
            {
                "stage": "cv_generation",
                "match_mode": policy.match_mode,
                "section_policy": resolve_mycvs_v1_policy(cfg),
                "acceptance_policy": get_cv_acceptance_policy(cfg),
                "validation_policy": dict(cv_cfg.get("validation") or {}),
                "content_rules": dict(cv_cfg.get("content_rules") or {}),
                "required_cv_sections": sorted(str(item) for item in list(cfg.get("required_cv_sections") or [])),
                "skill_provenance_version": SKILL_PROVENANCE_VERSION,
                "diagnostic_schema_version": CV_DIAGNOSTIC_SCHEMA_VERSION,
            }
        )
    return _stable_reuse_sha256({"stage": stage_name, "match_mode": policy.match_mode})


def _resolve_run_reuse_source_scope(stop_after_stage: str | None) -> str:
    return "checkpointed" if stop_after_stage is not None else "succeeded"


@dataclass(frozen=True)
class _PreparedStageReuseContext:
    """Immutable stage-level reuse identity and scope metadata shared across boundaries."""

    stage: str
    reuse_stage_id: str
    enabled: bool
    source_scope: str
    allowed_scopes: tuple[str, ...]
    publish_scope: str
    candidate_identity: str
    config_fingerprint: str
    policy_fingerprint: str

    def expected_key(
        self,
        input_fingerprint: str | None,
        *,
        scope: str | None = None,
    ) -> IndexedReuseKey | None:
        return build_indexed_reuse_key(
            stage=self.reuse_stage_id,
            input_fingerprint=input_fingerprint,
            candidate_identity=self.candidate_identity,
            config_fingerprint=self.config_fingerprint,
            policy_fingerprint=self.policy_fingerprint,
            scope=scope or self.source_scope,
        )


def _prepare_stage_reuse_context(
    config: Mapping[str, Any],
    *,
    stage: str,
    profile: Mapping[str, Any] | None = None,
    evidence_projection: Mapping[str, Any] | None = None,
    candidate_identity: str | None = None,
    stop_after_stage: str | None = None,
    prompt_meta: Mapping[str, Any] | None = None,
    prompt_version: str | None = None,
    enabled_sections: Iterable[str] | None = None,
) -> _PreparedStageReuseContext:
    stage_name = str(stage or "").strip()
    reuse_stage_id = "ranking_ai_score" if stage_name == "ranking" else stage_name
    stage_policy = resolve_reuse_stage_policy(dict(config or {}), stage_name)
    resolved_candidate_identity = (
        str(candidate_identity).strip()
        if candidate_identity is not None
        else _build_candidate_reuse_identity(profile, evidence_projection)
    )
    config_fingerprint = _build_stage_config_fingerprint(
        config,
        stage=stage_name,
        prompt_meta=prompt_meta,
        prompt_version=prompt_version,
        enabled_sections=enabled_sections,
    )
    policy_fingerprint = _build_stage_policy_fingerprint(config, stage=stage_name)
    source_scope = str(stage_policy.source_scope or "").strip().lower()
    return _PreparedStageReuseContext(
        stage=stage_name,
        reuse_stage_id=reuse_stage_id,
        enabled=bool(stage_policy.enabled),
        source_scope=source_scope,
        allowed_scopes=eligible_source_scopes(source_scope),
        publish_scope=_resolve_run_reuse_source_scope(stop_after_stage),
        candidate_identity=resolved_candidate_identity,
        config_fingerprint=config_fingerprint,
        policy_fingerprint=policy_fingerprint,
    )


def _lookup_reusable_cv_versions_batch(
    fingerprints: Iterable[str],
    *,
    config: Mapping[str, Any],
    reuse_context: _PreparedStageReuseContext,
    page_size: int = 100,
    max_scan_rows: int | None = None,
    lookup_fn: Callable[..., Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Resolve a bounded batch of CV generation reuse fingerprints with per-candidate status."""
    unique_fps = list(
        dict.fromkeys(
            fp
            for fp in (str(item or "").strip() for item in fingerprints)
            if fp
        )
    )
    default_meta = {
        "lookup_status": "complete",
        "source_exhausted": True,
        "scan_cap_reached": False,
        "rows_scanned": 0,
        "pages_scanned": 0,
    }
    if not unique_fps:
        return {}, {}
    if not reuse_context.candidate_identity or not reuse_context.allowed_scopes:
        return {}, {fp: dict(default_meta) for fp in unique_fps}

    effective_lookup = lookup_fn or lookup_reusable_cv_versions
    if getattr(effective_lookup, "__module__", "") != "fitcv.tracker":
        matches: dict[str, dict[str, Any]] = {}
        meta_by_fp: dict[str, dict[str, Any]] = {}
        try:
            raw_matches = effective_lookup(
                unique_fps,
                dict(config),
                limit=len(unique_fps),
            )
            if isinstance(raw_matches, Mapping):
                for fp in unique_fps:
                    matched_row = raw_matches.get(fp)
                    if isinstance(matched_row, Mapping):
                        matches[fp] = dict(matched_row)
                    meta_by_fp[fp] = dict(default_meta)
                return matches, meta_by_fp
        except Exception as batch_exc:
            if len(unique_fps) == 1:
                fp = unique_fps[0]
                return {}, {
                    fp: {
                        **default_meta,
                        "lookup_status": "error",
                        "lookup_error": batch_exc,
                    }
                }
        for fp in unique_fps:
            try:
                single_res = effective_lookup([fp], dict(config), limit=1)
                if isinstance(single_res, Mapping) and isinstance(single_res.get(fp), Mapping):
                    matches[fp] = dict(single_res[fp])
                meta_by_fp[fp] = dict(default_meta)
            except Exception as exc:
                meta_by_fp[fp] = {
                    **default_meta,
                    "lookup_status": "error",
                    "lookup_error": exc,
                }
        return matches, meta_by_fp

    from fitcv_cp import sqlite_store as cp_sqlite_store

    matches = {}
    meta_by_fp = {}
    max_lookup_chunk = 1000
    # The legacy scanner's row cap describes work for one requested
    # fingerprint. A batched scan can spend the cap on unrelated rows before
    # reaching later fingerprints, and resetting it per storage chunk makes
    # the total scan unbounded as the request grows. Scan capped requests one
    # fingerprint at a time.
    lookup_chunks = (
        [[fp] for fp in unique_fps]
        if max_scan_rows is not None
        else [unique_fps[start : start + max_lookup_chunk]
              for start in range(0, len(unique_fps), max_lookup_chunk)]
    )
    for chunk_fps in lookup_chunks:
        lookup_result = cp_sqlite_store.lookup_reusable_cv_versions_with_status(
            chunk_fps,
            limit=len(chunk_fps),
            candidate_identity=reuse_context.candidate_identity,
            config_fingerprint=reuse_context.config_fingerprint,
            policy_fingerprint=reuse_context.policy_fingerprint,
            source_scope=reuse_context.source_scope,
            require_identity_match=True,
            page_size=page_size,
            max_scan_rows=max_scan_rows,
        )
        raw_matches = lookup_result.get("matches") if isinstance(lookup_result, Mapping) else {}
        chunk_status = str((lookup_result or {}).get("lookup_status") or "complete")
        chunk_exhausted = bool((lookup_result or {}).get("source_exhausted"))
        chunk_cap_reached = bool((lookup_result or {}).get("scan_cap_reached"))
        rows_scanned = int((lookup_result or {}).get("rows_scanned") or 0)
        pages_scanned = int((lookup_result or {}).get("pages_scanned") or 0)
        for fp in chunk_fps:
            matched_row = raw_matches.get(fp) if isinstance(raw_matches, Mapping) else None
            if isinstance(matched_row, Mapping):
                matches[fp] = dict(matched_row)
                meta_by_fp[fp] = {
                    "lookup_status": "complete",
                    "source_exhausted": chunk_exhausted,
                    "scan_cap_reached": chunk_cap_reached,
                    "rows_scanned": rows_scanned,
                    "pages_scanned": pages_scanned,
                }
            else:
                meta_by_fp[fp] = {
                    "lookup_status": chunk_status,
                    "source_exhausted": chunk_exhausted,
                    "scan_cap_reached": chunk_cap_reached,
                    "rows_scanned": rows_scanned,
                    "pages_scanned": pages_scanned,
                }
    return matches, meta_by_fp


DEFAULT_RANKING_REUSE_BATCH_SIZE = 100
DEFAULT_CV_REUSE_LOOKUP_CACHE_SIZE = 100


def _retain_cv_reuse_lookup(
    cache: dict[str, tuple[dict[str, Any] | None, dict[str, Any]]],
    fingerprint: str,
    value: tuple[dict[str, Any] | None, dict[str, Any]],
    *,
    limit: int = DEFAULT_CV_REUSE_LOOKUP_CACHE_SIZE,
) -> None:
    """Retain recent hydrated CV lookups without growing with run size."""
    cache[fingerprint] = value
    while len(cache) > max(1, limit):
        cache.pop(next(iter(cache)))


def _resolve_ranking_reuse_batch_size(config: Mapping[str, Any] | None) -> int:
    reuse_cfg = dict((config or {}).get("reuse") or {})
    ranking_cfg = dict(reuse_cfg.get("ranking") or {})
    raw = ranking_cfg.get("batch_size")
    try:
        parsed = int(raw) if raw is not None else DEFAULT_RANKING_REUSE_BATCH_SIZE
    except (TypeError, ValueError):
        parsed = DEFAULT_RANKING_REUSE_BATCH_SIZE
    return max(1, min(parsed, 500))


class _IndexedRankingReuseMapping(Mapping[str, dict[str, Any]]):
    """Batched indexed lookup for ranking AI scores enforcing all 5 identity dimensions."""

    def __init__(
        self,
        *,
        snapshot_rows: list[dict[str, Any]] | None,
        candidate_identity: str = "",
        config_fingerprint: str = "",
        policy_fingerprint: str = "",
        source_scope: str = "",
        lookup_fn: Callable[..., dict[str, dict[str, Any]]],
        batch_size: int = DEFAULT_RANKING_REUSE_BATCH_SIZE,
        reuse_context: _PreparedStageReuseContext | None = None,
    ) -> None:
        self._candidate_identity = str(
            candidate_identity or (reuse_context.candidate_identity if reuse_context is not None else "") or ""
        ).strip()
        self._config_fingerprint = str(
            config_fingerprint or (reuse_context.config_fingerprint if reuse_context is not None else "") or ""
        ).strip()
        self._policy_fingerprint = str(
            policy_fingerprint or (reuse_context.policy_fingerprint if reuse_context is not None else "") or ""
        ).strip()
        self._source_scope = str(
            source_scope or (reuse_context.source_scope if reuse_context is not None else "") or ""
        ).strip().lower()
        self._allowed_scopes = eligible_source_scopes(self._source_scope)
        self._lookup_fn = lookup_fn
        self._batch_size = max(1, min(int(batch_size or DEFAULT_RANKING_REUSE_BATCH_SIZE), 500))
        self._expected_keys: dict[str, IndexedReuseKey | None] = {}
        self._verified_snapshot_cache: dict[str, dict[str, Any]] = {}
        self._snapshot_by_fp: dict[str, dict[str, Any]] = {}
        self._indexed_cache: dict[str, dict[str, Any]] = {}
        self._prefetched_fingerprints: set[str] = set()
        self._unresolved_fingerprints: set[str] = set()
        self._supports_batch_size_kwarg = self._lookup_accepts_batch_size(lookup_fn)
        self._last_lookup_completeness: dict[str, Any] = {
            "requested": 0,
            "verified_checkpoint_hits": 0,
            "indexed_requested": 0,
            "hit": 0,
            "miss": 0,
            "unresolved": 0,
            "complete": True,
        }
        for row in list(snapshot_rows or []):
            if not isinstance(row, Mapping):
                continue
            fp = str(row.get("ai_score_input_fingerprint") or "").strip()
            if not fp or fp in self._verified_snapshot_cache:
                continue
            row_dict = dict(row)
            verified_payload = self._snapshot_matches(fp, row_dict)
            if verified_payload is not None:
                self._verified_snapshot_cache[fp] = verified_payload
                self._snapshot_by_fp[fp] = row_dict

    @staticmethod
    def _lookup_accepts_batch_size(lookup_fn: Callable[..., Any]) -> bool:
        try:
            sig = inspect.signature(lookup_fn)
        except (TypeError, ValueError):
            return False
        return "batch_size" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )

    def _expected_key(self, fingerprint: str) -> IndexedReuseKey | None:
        if fingerprint in self._expected_keys:
            return self._expected_keys[fingerprint]
        key = build_indexed_reuse_key(
            stage="ranking_ai_score",
            input_fingerprint=fingerprint,
            candidate_identity=self._candidate_identity,
            config_fingerprint=self._config_fingerprint,
            policy_fingerprint=self._policy_fingerprint,
            scope=self._source_scope,
        )
        self._expected_keys[fingerprint] = key
        return key

    def _snapshot_matches(self, fingerprint: str, entry: dict[str, Any]) -> dict[str, Any] | None:
        payload = entry.get("ai_score_row")
        if not isinstance(payload, dict):
            return None
        payload_fp = str(payload.get("ai_score_input_fingerprint") or "").strip()
        if payload_fp and payload_fp != fingerprint:
            return None
        if normalize_score_state(payload)["score_status"] != SCORE_STATUS_VALID:
            return None
        expected = self._expected_key(fingerprint)
        if expected is None or not self._allowed_scopes:
            return None
        reuse_identity = entry.get("reuse_identity")
        reuse_meta = dict(reuse_identity) if isinstance(reuse_identity, Mapping) else {}
        entry_stage = str(
            entry.get("stage") or entry.get("stage_id") or reuse_meta.get("stage") or ""
        ).strip()
        if entry_stage and entry_stage not in {"ranking", "ranking_ai_score"}:
            return None
        entry_status = str(entry.get("result_status") or entry.get("status") or "").strip().lower()
        if entry_status and entry_status != "valid":
            return None
        entry_candidate = str(
            entry.get("candidate_identity")
            or entry.get("candidate_profile_id")
            or reuse_meta.get("candidate_identity")
            or ""
        ).strip()
        if entry_candidate and entry_candidate != expected.candidate_identity:
            return None
        entry_config = str(
            entry.get("config_fingerprint") or reuse_meta.get("config_fingerprint") or ""
        ).strip()
        if entry_config and entry_config != expected.config_fingerprint:
            return None
        entry_policy = str(
            entry.get("policy_fingerprint") or reuse_meta.get("policy_fingerprint") or ""
        ).strip()
        if entry_policy and entry_policy != expected.policy_fingerprint:
            return None
        raw_scope = str(
            entry.get("scope")
            or entry.get("source_scope")
            or reuse_meta.get("scope")
            or entry.get("source_run_status")
            or ""
        ).strip().lower()
        if raw_scope == "awaiting_continue":
            raw_scope = "checkpointed"
        if raw_scope and raw_scope not in self._allowed_scopes:
            return None
        return deepcopy(payload)

    def _record_verified_batch_results(
        self,
        batch_fps: list[str],
        indexed_rows: Mapping[str, Any] | None,
    ) -> None:
        if not isinstance(indexed_rows, Mapping):
            return
        rows_map: Mapping[str, Any] = indexed_rows
        if "matches" in indexed_rows and isinstance(indexed_rows.get("matches"), Mapping):
            rows_map = cast(Mapping[str, Any], indexed_rows["matches"])
            unresolved = indexed_rows.get("unresolved_fingerprints")
            if isinstance(unresolved, Iterable) and not isinstance(unresolved, (str, bytes)):
                self._unresolved_fingerprints.update(
                    str(item or "").strip() for item in unresolved if str(item or "").strip()
                )
        for fp in batch_fps:
            expected = self._expected_key(fp)
            if expected is None:
                continue
            matched_entry = rows_map.get(fp)
            if not isinstance(matched_entry, Mapping):
                continue
            matched, _reason = verify_indexed_reuse_candidate(
                expected,
                matched_entry,
                allowed_scopes=self._allowed_scopes,
                allowed_statuses=("valid",),
            )
            payload = matched_entry.get("payload")
            if (
                matched
                and isinstance(payload, dict)
                and normalize_score_state(payload)["score_status"] == SCORE_STATUS_VALID
            ):
                self._indexed_cache[fp] = deepcopy(payload)
                self._unresolved_fingerprints.discard(fp)

    def prefetch(self, fingerprints: Iterable[str]) -> dict[str, dict[str, Any]]:
        if not self._allowed_scopes:
            return {}
        unique_fps = list(
            dict.fromkeys(
                fp
                for fp in (str(item or "").strip() for item in fingerprints)
                if fp and self._expected_key(fp) is not None
            )
        )
        if not unique_fps:
            return {}
        verified_checkpoint_fps: list[str] = []
        lookup_fps: list[str] = []
        for fp in unique_fps:
            if fp in self._verified_snapshot_cache:
                verified_checkpoint_fps.append(fp)
                self._prefetched_fingerprints.add(fp)
            elif fp not in self._prefetched_fingerprints:
                lookup_fps.append(fp)

        if lookup_fps:
            # Chunk at <= 1000 so storage calls never truncate at sqlite_store's 1000-row limit clamp.
            max_lookup_chunk = 1000
            for chunk_start in range(0, len(lookup_fps), max_lookup_chunk):
                chunk_fps = lookup_fps[chunk_start : chunk_start + max_lookup_chunk]
                try:
                    if self._supports_batch_size_kwarg:
                        indexed_rows = self._lookup_fn(
                            "ranking_ai_score",
                            chunk_fps,
                            candidate_identity=self._candidate_identity,
                            config_fingerprint=self._config_fingerprint,
                            policy_fingerprint=self._policy_fingerprint,
                            source_scope=self._source_scope,
                            allowed_statuses=("valid",),
                            limit=len(chunk_fps),
                            batch_size=self._batch_size,
                        )
                        self._record_verified_batch_results(chunk_fps, indexed_rows)
                    else:
                        for start in range(0, len(chunk_fps), self._batch_size):
                            batch = chunk_fps[start : start + self._batch_size]
                            indexed_rows = self._lookup_fn(
                                "ranking_ai_score",
                                batch,
                                candidate_identity=self._candidate_identity,
                                config_fingerprint=self._config_fingerprint,
                                policy_fingerprint=self._policy_fingerprint,
                                source_scope=self._source_scope,
                                allowed_statuses=("valid",),
                                limit=len(batch),
                            )
                            self._record_verified_batch_results(batch, indexed_rows)
                except Exception:
                    logger.warning(
                        "Indexed ranking reuse lookup failed for %d fingerprints; marking unresolved",
                        len(chunk_fps),
                        exc_info=True,
                    )
                    self._unresolved_fingerprints.update(chunk_fps)
                self._prefetched_fingerprints.update(chunk_fps)

        hits = 0
        misses = 0
        unresolved = 0
        resolved: dict[str, dict[str, Any]] = {}
        for fp in unique_fps:
            verified_snapshot = self._verified_snapshot_cache.get(fp)
            if verified_snapshot is not None:
                resolved[fp] = deepcopy(verified_snapshot)
                hits += 1
            elif fp in self._indexed_cache:
                resolved[fp] = deepcopy(self._indexed_cache[fp])
                hits += 1
            elif fp in self._unresolved_fingerprints:
                unresolved += 1
            else:
                misses += 1
        self._last_lookup_completeness = {
            "requested": len(unique_fps),
            "verified_checkpoint_hits": len(verified_checkpoint_fps),
            "indexed_requested": len(lookup_fps),
            "hit": hits,
            "miss": misses,
            "unresolved": unresolved,
            "complete": unresolved == 0,
        }
        return resolved

    def lookup_completeness(self) -> dict[str, Any]:
        return dict(self._last_lookup_completeness)

    def get(self, key: str, default: Any = None) -> Any:
        fingerprint = str(key or "").strip()
        if not fingerprint:
            return default
        if not self._allowed_scopes or self._expected_key(fingerprint) is None:
            return default
        verified_snapshot = self._verified_snapshot_cache.get(fingerprint)
        if verified_snapshot is not None:
            self._prefetched_fingerprints.add(fingerprint)
            return deepcopy(verified_snapshot)
        if fingerprint not in self._prefetched_fingerprints:
            self.prefetch([fingerprint])
        cached = self._indexed_cache.get(fingerprint)
        if cached is not None:
            return deepcopy(cached)
        return default

    def __getitem__(self, key: str) -> dict[str, Any]:
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value

    def __iter__(self) -> Iterator[str]:
        return iter(self._snapshot_by_fp)

    def __len__(self) -> int:
        return len(self._snapshot_by_fp)

def _build_late_stage_reuse_metrics(
    *,
    enriched: list[dict[str, Any]],
    ai_scores: list[dict[str, Any]],
    cv_generation_debug_records: list[dict[str, Any]],
) -> dict[str, Any]:
    reused_enrich_rows = sum(
        1 for row in enriched
        if str(row.get("enrich_reuse_status") or "") == REUSED_CACHED_ENRICHMENT_STATUS
    )
    fresh_enrich_rows = sum(
        1 for row in enriched
        if str(row.get("enrich_reuse_status") or "") == FRESH_ENRICHMENT_STATUS
    )
    reused_ai_scores = sum(
        1 for row in ai_scores
        if str(row.get("ai_score_reuse_status") or "") == "reused_exact_match"
    )
    fresh_ai_scores = sum(
        1 for row in ai_scores
        if str(row.get("ai_score_reuse_status") or "") == "fresh_compute"
    )
    generation_attempted_rows = [
        row for row in cv_generation_debug_records
        if str(row.get("status") or "") in CV_GENERATION_ATTEMPTED_STATUSES
    ]
    reused_cv_generations = sum(
        1 for row in generation_attempted_rows
        if str(row.get("cv_generation_reuse_status") or "") == "reused_exact_match"
    )
    fresh_cv_generations = sum(
        1 for row in generation_attempted_rows
        if str(row.get("cv_generation_reuse_status") or "") == "fresh_compute"
    )
    return {
        "enrich": {
            "reused_rows": reused_enrich_rows,
            "fresh_rows": fresh_enrich_rows,
            "total_rows": len(enriched),
            "reuse_rate": _safe_rate(reused_enrich_rows, len(enriched)),
        },
        "ranking": {
            "reused_ai_scores": reused_ai_scores,
            "fresh_ai_scores": fresh_ai_scores,
            "total_ai_scores": len(ai_scores),
            "reuse_rate": _safe_rate(reused_ai_scores, len(ai_scores)),
        },
        "cv_generation": {
            "reused_rows": reused_cv_generations,
            "fresh_rows": fresh_cv_generations,
            "retained_prior_artifact_rows": sum(
                1 for row in generation_attempted_rows
                if str(row.get("cv_generation_reuse_status") or "") == "retained_prior_artifact"
            ),
            "total_rows": len(generation_attempted_rows),
            "reuse_rate": _safe_rate(reused_cv_generations, len(generation_attempted_rows)),
        },
    }

def _reuse_anomaly_payload(
    *,
    reuse_metrics: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any] | None:
    guard_cfg = dict((config.get("reuse") or {}).get("anomaly_guard") or {})
    # The available metrics describe current-run outcomes, not prior eligible
    # overlap. Preserve the legacy setting as a stage-sample threshold only.
    min_total_rows = int(guard_cfg.get("min_overlap", 5) or 5)
    floor = float(guard_cfg.get("reuse_rate_floor", 0.05) or 0.05)
    stages: list[dict[str, Any]] = []
    for stage_id, stage_metrics_raw in dict(reuse_metrics or {}).items():
        stage_metrics = dict(stage_metrics_raw or {})
        total = int(
            stage_metrics.get("total_rows")
            or stage_metrics.get("total_ai_scores")
            or 0
        )
        reused = int(
            stage_metrics.get("reused_rows")
            or stage_metrics.get("reused_ai_scores")
            or 0
        )
        fresh = int(
            stage_metrics.get("fresh_rows")
            or stage_metrics.get("fresh_ai_scores")
            or 0
        )
        rate = float(stage_metrics.get("reuse_rate") or 0.0)
        if reused <= 0 or total < min_total_rows or rate >= floor:
            continue
        stages.append(
            {
                "stage_id": stage_id,
                "total": total,
                "reused": reused,
                "fresh": fresh,
                "reuse_rate": rate,
                # A fresh execution is not evidence that an eligible prior
                # snapshot existed or that cache lookup failed.
                "eligible_prior_overlap": None,
            }
        )
    if not stages:
        return None
    return {
        "status": "observed_low_reuse",
        "min_overlap": min_total_rows,  # legacy compatibility alias
        "min_total_rows": min_total_rows,
        "eligible_prior_overlap_known": False,
        "reuse_rate_floor": floor,
        "stages": stages,
    }


def _build_late_stage_reuse_snapshots(
    *,
    ai_scores: list[dict[str, Any]],
    candidate_identity: str | None = None,
    config_fingerprint: str | None = None,
    policy_fingerprint: str | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    identity_meta: dict[str, str] = {}
    if candidate_identity:
        identity_meta["candidate_identity"] = str(candidate_identity)
    if config_fingerprint:
        identity_meta["config_fingerprint"] = str(config_fingerprint)
    if policy_fingerprint:
        identity_meta["policy_fingerprint"] = str(policy_fingerprint)
    if scope:
        identity_meta["scope"] = str(scope)
    return {
        "schema_version": "late_stage_reuse_v1",
        "ranking_ai_scores": [
            {
                "job_url": str(row.get("job_url") or ""),
                "ai_score_input_fingerprint": str(row.get("ai_score_input_fingerprint") or ""),
                **identity_meta,
                "ai_score_row": deepcopy(row),
            }
            for row in ai_scores
            if str(row.get("job_url") or "") and str(row.get("ai_score_input_fingerprint") or "")
        ],
    }


def _empty_pipeline_state(run_id: str) -> dict[str, Any]:
    return PipelineState(run_id=run_id).as_state_dict()


def _restore_pipeline_state(
    *,
    run_id: str,
    checkpoint_payload: dict[str, Any] | None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return PipelineState.from_checkpoint_payload(
        run_id=run_id,
        checkpoint_payload=checkpoint_payload,
        ranking_config=config,
    ).as_state_dict()


def _checkpoint_payload_from_state(state: dict[str, Any]) -> dict[str, Any]:
    keys = PipelineState.payload_keys()
    payload: dict[str, Any] = {
        "schema_version": int(getattr(PipelineState, "CHECKPOINT_SCHEMA_VERSION", 1)),
    }
    for key in keys:
        if key in {
            "cv_analysis_results",
            "cv_analysis_reached",
        }:
            continue
        if key in {
            "candidate_query_debug",
            "shortlist_diagnostics",
            "shortlist_admission_manifest",
            "resolved_preference_policy",
            "ranking_input_diagnostics_by_identity",
            "ranking_admission_manifest",
            "ranking_cv_handoffs_by_identity",
            "resume_contract",
        }:
            payload[key] = json_safe_value(state.get(key) or {})
            continue
        if key == "completed_stage":
            value = str(state.get(key) or state.get("last_completed_stage") or "").strip()
            payload[key] = value or None
            continue
        payload[key] = json_safe_value(state.get(key) or [])
    return payload


def _validate_checkpoint_retrieval_strategy(state: dict[str, Any]) -> str:
    diagnostics = state.get("shortlist_diagnostics") or {}
    checkpoint_strategy = str(diagnostics.get("retrieval_strategy") or "").strip()
    effective_strategy = str(diagnostics.get("effective_strategy") or "").strip()
    row_strategies = {
        str(row.get("retrieval_strategy") or "").strip()
        for key in ("raw_shortlist", "shortlist")
        for row in (state.get(key) or [])
        if isinstance(row, dict) and str(row.get("retrieval_strategy") or "").strip()
    }
    mixed_fallback = (
        effective_strategy == MIXED_FALLBACK_RETRIEVAL_STRATEGY
        and row_strategies <= {"vector_cosine_v1", "lexical_v1"}
    )
    checkpoint_strategies = row_strategies | ({checkpoint_strategy} if checkpoint_strategy else set())
    if (
        not mixed_fallback
        and (
            len(checkpoint_strategies) > 1
            or any(strategy not in CHECKPOINT_RETRIEVAL_STRATEGIES for strategy in checkpoint_strategies)
        )
    ):
        raise ValueError("incompatible shortlist retrieval strategy in checkpoint")
    if mixed_fallback:
        return effective_strategy
    return checkpoint_strategy or (next(iter(row_strategies)) if len(row_strategies) == 1 else "")


def _infer_last_completed_stage_from_state(state: dict[str, Any]) -> str | None:
    return infer_last_completed_stage_from_state(state)


def _canonical_resume_start_stage(
    *,
    requested_start_stage: str | None,
    checkpoint_payload: dict[str, Any] | None,
    run_id: str,
    config: dict[str, Any] | None = None,
) -> str | None:
    validated_start_stage = _validate_pipeline_stage_name(requested_start_stage)
    if not checkpoint_payload:
        return validated_start_stage

    resume_inputs = config.get("resume_inputs") if isinstance(config, dict) else None
    resume_decision = decide_resume_invalidation(
        checkpoint_payload,
        current=resume_inputs,
        worker_projection=checkpoint_payload.get("worker_projection")
        if isinstance(checkpoint_payload, dict)
        else None,
        recomputation_available=bool((config or {}).get("resume_recomputation_available", True)),
    )
    require_safe_resume(resume_decision)
    if resume_decision["status"] in {"restart", "recompute"}:
        return _validate_pipeline_stage_name(resume_decision["restart_boundary"])

    resume_state = _restore_pipeline_state(
        run_id=run_id,
        checkpoint_payload=checkpoint_payload,
        config=config,
    )
    last_completed_stage = _infer_last_completed_stage_from_state(resume_state)
    canonical_next_stage = next_pipeline_stage(last_completed_stage)
    if canonical_next_stage:
        return canonical_next_stage
    return validated_start_stage


def _collect_mapping_suggestions(enriched: list[dict[str, Any]], run_id: str) -> list[dict[str, Any]]:
    suggestions: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str, str]] = set()
    for job in enriched:
        job_url = extract_job_url(job)
        job_title = extract_job_title(job)
        for suggestion in list(job.get("mapping_suggestions") or []):
            if not isinstance(suggestion, dict):
                continue
            record: dict[str, Any] = {
                "run_id": run_id,
                "job_url": job_url,
                "job_title": job_title,
                "must_have_skill": str(suggestion.get("must_have_skill") or ""),
                "matches": bool(suggestion.get("matches")),
                "confidence": float(suggestion.get("confidence") or 0.0),
                "alias": str(suggestion.get("alias") or ""),
                "canonical": str(suggestion.get("canonical") or ""),
                "field": str(suggestion.get("field") or "skill"),
            }
            if record["alias"] and record["canonical"]:
                dedupe_key = (
                    record["field"].strip().lower(),
                    record["alias"].strip().lower(),
                    record["canonical"].strip().lower(),
                    record["must_have_skill"].strip().lower(),
                )
                if dedupe_key in seen_keys:
                    continue
                seen_keys.add(dedupe_key)
                suggestions.append(record)
        for field_name, source_key in (
            ("domain", "domain_mapping_suggestions"),
            ("role_family", "role_family_mapping_suggestions"),
        ):
            for suggestion in list(job.get(source_key) or []):
                if not isinstance(suggestion, dict):
                    continue
                alias = str(suggestion.get("alias") or "").strip()
                canonical = str(suggestion.get("canonical") or "").strip()
                if not alias or not canonical:
                    continue
                record = {
                    "run_id": run_id,
                    "job_url": job_url,
                    "job_title": job_title,
                    "must_have_skill": "",
                    "matches": bool(suggestion.get("matches", True)),
                    "confidence": float(suggestion.get("confidence") or 0.0),
                    "alias": alias,
                    "canonical": canonical,
                    "field": field_name,
                }
                dedupe_key = (
                    field_name,
                    alias.lower(),
                    canonical.lower(),
                    "",
                )
                if dedupe_key in seen_keys:
                    continue
                seen_keys.add(dedupe_key)
                suggestions.append(record)
    return suggestions


def _build_stage_progress_summary(
    *,
    run_id: str,
    last_completed_stage: str,
    state: dict[str, Any],
    profile: dict[str, Any] | None,
    config: dict[str, Any],
    vector_top_n: int | None = None,
    candidate_summary: str | None = None,
    candidate_query_components: dict[str, Any] | None = None,
    candidate_query_debug: dict[str, Any] | None = None,
    final_top_n: int | None = None,
) -> dict[str, Any]:
    raw_jobs = list(state.get("raw_jobs") or [])
    normalized = list(state.get("normalized") or [])
    deduplicated_jobs = list(state.get("deduplicated_jobs") or [])
    pre_filter_rejected_jobs = list(state.get("pre_filter_rejected_jobs") or [])
    enriched = list(state.get("enriched") or [])
    passed_jobs = list(state.get("passed_jobs") or [])
    candidate_filter_rejected_jobs = list(state.get("candidate_filter_rejected_jobs") or [])
    raw_shortlist = list(state.get("raw_shortlist") or [])
    shortlist = list(state.get("shortlist") or [])
    shortlist_diagnostics = dict(state.get("shortlist_diagnostics") or {})
    shortlist_admission_manifest = dict(state.get("shortlist_admission_manifest") or {})
    shortlist_audit_rows = list(
        state.get("_shortlist_audit_rows")
        or shortlist_admission_manifest.get("audit_sample")
        or []
    )
    ai_scores = list(state.get("ai_scores") or [])
    enrich_llm_runtime_observations = list(state.get("enrich_llm_runtime_observations") or [])
    ranking_llm_runtime_observations = list(state.get("ranking_llm_runtime_observations") or [])
    ranking_inputs = list(state.get("ranking_inputs") or [])
    ranking_input_diagnostics_by_identity = dict(
        state.get("ranking_input_diagnostics_by_identity") or {}
    )
    ranking_admission_manifest = dict(state.get("ranking_admission_manifest") or {})
    ranked = list(state.get("ranked") or [])
    cv_analysis_results = list(state.get("cv_analysis_results") or [])
    cv_generation_debug_records = list(state.get("cv_generation_debug_records") or [])
    cv_results = list(state.get("cv_results") or [])
    candidate_profile = profile or {"preferences": {}}
    vector_top_n_value = int(
        vector_top_n if vector_top_n is not None else pipeline_int(config, "vector_search_top_n", default=0)
    )
    final_top_n_value = int(
        final_top_n if final_top_n is not None else pipeline_int(config, "final_top_n", default=0)
    )
    candidate_summary_value = str(candidate_summary or "")
    candidate_query_components_value = dict(candidate_query_components or {})
    candidate_query_debug_value = dict(candidate_query_debug or state.get("candidate_query_debug") or {})
    stage_transition_artifacts = _build_stage_transition_artifacts(
        raw_jobs=raw_jobs,
        normalized=normalized,
        deduplicated_jobs=deduplicated_jobs,
        pre_filter_rejected_jobs=pre_filter_rejected_jobs,
        enriched=enriched,
        passed_jobs=passed_jobs,
        candidate_filter_rejected_jobs=candidate_filter_rejected_jobs,
        raw_shortlist=raw_shortlist,
        shortlist=shortlist,
        shortlist_audit_rows=shortlist_audit_rows,
        shortlist_diagnostics=shortlist_diagnostics,
        shortlist_admission_manifest=shortlist_admission_manifest,
        vector_top_n=vector_top_n_value,
        candidate_summary=candidate_summary_value,
        candidate_query_components=candidate_query_components_value,
        candidate_query_debug=candidate_query_debug_value,
        ai_scores=ai_scores,
        ranking_inputs=ranking_inputs,
        ranking_input_diagnostics_by_identity=ranking_input_diagnostics_by_identity,
        ranking_admission_manifest=ranking_admission_manifest,
        ranked=ranked,
        cv_analysis_results=cv_analysis_results,
        enrich_llm_runtime_observations=enrich_llm_runtime_observations,
        ranking_llm_runtime_observations=ranking_llm_runtime_observations,
        final_top_n=final_top_n_value,
        cv_generation_debug_records=cv_generation_debug_records,
        profile=candidate_profile,
        config=config,
        last_completed_stage=last_completed_stage,
    )
    completed_stages = completed_pipeline_stages_through(last_completed_stage)
    next_stage = next_pipeline_stage(last_completed_stage)
    summary = {
        "run_id": run_id,
        "last_completed_stage": last_completed_stage,
        "completed_stages": completed_stages,
        "next_stage": next_stage,
        "total_jobs": len(raw_jobs),
        "passed_filter": len(passed_jobs),
        "ranked": len(ranked),
        "cvs_generated": len(cv_results),
        "mapping_suggestions": _collect_mapping_suggestions(enriched, run_id),
        "stage_transition_artifacts": stage_transition_artifacts,
    }
    if last_completed_stage in {"enrich", "rule_filter", "shortlist", "ranking"}:
        summary["export_results"] = _build_export_results(
            raw_jobs=raw_jobs,
            enriched=enriched,
            deduplicated_jobs=deduplicated_jobs,
            pre_filter_rejected=pre_filter_rejected_jobs,
            candidate_filter_rejected=candidate_filter_rejected_jobs,
            passed_jobs=passed_jobs,
            raw_shortlist=raw_shortlist,
            shortlist_for_scoring=shortlist,
            ranking_inputs=ranking_inputs,
            ranked=ranked,
            cv_analysis_results=cv_analysis_results,
            cv_results=cv_results,
            cv_generation_debug_records=cv_generation_debug_records,
            vector_search_top_n=vector_top_n_value,
            run_id=run_id,
            stage_transition_artifacts=stage_transition_artifacts,
            config=config,
            completed_boundary=last_completed_stage,
        )
    if last_completed_stage == "rule_filter":
        screening_delta = _build_screening_stage_record_delta(summary["export_results"])
        summary["stage_record_deltas"] = [screening_delta] if screening_delta is not None else []
    return summary


def _build_screening_stage_record_delta(
    export_results: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Build the screening delta from canonical exports so it matches full persistence."""
    records: list[dict[str, Any]] = []
    run_job_ids: set[str] = set()
    for row in export_results:
        if not isinstance(row, dict):
            return None
        outcome = row.get("job_outcome")
        if not isinstance(outcome, dict) or outcome.get("stage") not in {"rule_filter", "screening"}:
            continue
        run_job_id = str(row.get("run_job_id") or "").strip()
        outcome_code = str(outcome.get("outcome") or "").strip()
        reason_code = outcome.get("reason_code")
        if (
            not run_job_id
            or run_job_id in run_job_ids
            or outcome_code not in {"accepted", "rejected"}
            or (reason_code is not None and not isinstance(reason_code, str))
        ):
            return None
        cv_analysis = row.get("cv_analysis") if isinstance(row.get("cv_analysis"), dict) else {}
        evidence = {
            "evidence_ref": outcome.get("evidence_ref"),
            "skip_is_terminal_rejection": False,
            "pipeline_status": row.get("pipeline_status"),
            "recommendation": (
                row.get("fit_classification")
                or row.get("recommendation")
                or cv_analysis.get("fit_classification")
            ),
            "ranking_fit_label": row.get("ranking_fit_label")
            or cv_analysis.get("ranking_fit_label"),
            "experience_evidence_summary": row.get("experience_evidence_summary")
            or cv_analysis.get("experience_evidence_summary")
            or {},
            "failure_diagnostic": row.get("failure_diagnostic"),
        }
        records.append(
            {
                "run_job_id": run_job_id,
                "stage_id": "screening",
                "status": "rejected" if outcome_code == "rejected" else "passed",
                "outcome_code": outcome_code,
                "reason_code": reason_code,
                "evidence": evidence,
            }
        )
        run_job_ids.add(run_job_id)
    if not records:
        return None
    return {
        "schema_version": "stage_record_delta.v1",
        "stage_id": "screening",
        "complete": True,
        "record_count": len(records),
        "affected_run_job_ids": [record["run_job_id"] for record in records],
        "records": records,
    }


def _build_checkpoint_summary(
    *,
    run_id: str,
    paused_after_stage: str,
    state: dict[str, Any],
    profile: dict[str, Any] | None,
    config: dict[str, Any],
    vector_top_n: int | None = None,
    candidate_summary: str | None = None,
    candidate_query_components: dict[str, Any] | None = None,
    candidate_query_debug: dict[str, Any] | None = None,
    final_top_n: int | None = None,
) -> dict[str, Any]:
    summary = _build_stage_progress_summary(
        run_id=run_id,
        last_completed_stage=paused_after_stage,
        state=state,
        profile=profile,
        config=config,
        vector_top_n=vector_top_n,
        candidate_summary=candidate_summary,
        candidate_query_components=candidate_query_components,
        candidate_query_debug=candidate_query_debug,
        final_top_n=final_top_n,
    )
    cv_analysis_results = list(state.get("cv_analysis_results") or [])
    cv_generation_debug_records = list(state.get("cv_generation_debug_records") or [])
    ranked = list(state.get("ranked") or [])
    summary["cv_generation_trace"] = _build_cv_generation_trace_summary(
        run_id=run_id,
        cv_generation_debug_records=cv_generation_debug_records,
    )
    summary["paused_after_stage"] = paused_after_stage
    checkpoint_payload = _checkpoint_payload_from_state(state)
    checkpoint_payload["completed_stage"] = paused_after_stage
    summary["checkpoint_payload"] = checkpoint_payload
    return summary


def _handle_stage_boundary(
    *,
    run_id: str,
    last_completed_stage: str,
    stop_after_stage: str | None,
    state: dict[str, Any],
    profile: dict[str, Any] | None,
    config: dict[str, Any],
    vector_top_n: int,
    candidate_summary: str,
    candidate_query_components: dict[str, Any],
    candidate_query_debug: dict[str, Any],
    final_top_n: int,
    stage_progress_callback: Callable[[dict[str, Any]], None] | None,
) -> dict[str, Any] | None:
    if stage_progress_callback is not None:
        stage_progress_callback(
            _build_stage_progress_summary(
                run_id=run_id,
                last_completed_stage=last_completed_stage,
                state=state,
                profile=profile,
                config=config,
                vector_top_n=vector_top_n,
                candidate_summary=candidate_summary,
                candidate_query_components=candidate_query_components,
                candidate_query_debug=candidate_query_debug,
                final_top_n=final_top_n,
            )
        )
    if stop_after_stage == last_completed_stage:
        return _build_checkpoint_summary(
            run_id=run_id,
            paused_after_stage=last_completed_stage,
            state=state,
            profile=profile,
            config=config,
            vector_top_n=vector_top_n,
            candidate_summary=candidate_summary,
            candidate_query_components=candidate_query_components,
            candidate_query_debug=candidate_query_debug,
            final_top_n=final_top_n,
        )
    return None


# ── helpers ───────────────────────────────────────────────────────────────────

def create_run_id() -> str:
    """Return a new UUID4 string to identify this pipeline run."""
    return str(uuid.uuid4())


def _adapt_cv_workflow_result(
    workflow_result: dict[str, Any],
    *,
    fit_classification: str,
    selected_evidence: list[dict[str, Any]] | None = None,
    gap_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    outcome = str(workflow_result.get("outcome") or "technical_failure")
    verdict = str(workflow_result.get("verdict") or "").upper()
    raw_reason = str(workflow_result.get("reason") or "").strip()
    insufficient_evidence = outcome == "insufficient_evidence" or raw_reason in {
        "insufficient_evidence",
        "insufficient_attributable_evidence",
    }
    markdown = "" if insufficient_evidence else str(workflow_result.get("cv_markdown") or "")
    checks = list(workflow_result.get("check_errors") or [])
    if outcome == "accepted" and workflow_result.get("template_contract") and (
        workflow_result.get("validated_cv_sha256") != hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    ):
        outcome, verdict, raw_reason = "not_validated", "", "validator_draft_checksum_mismatch"
        workflow_result = {**workflow_result, "reason": raw_reason, "termination_reason": raw_reason}
    pdf_status = str(workflow_result.get("pdf_status") or "not_started")
    status = (
        "generation_failed" if insufficient_evidence
        else "accepted" if outcome == "accepted"
        else "review_required" if outcome == "review_required"
        else "not_validated" if outcome == "not_validated" and markdown.strip()
        else "generation_failed"
    )
    validation: dict[str, Any] = {
        "validator_verdict": verdict,
        "markdown_checks_passed": not checks,
        "missing_sections": list(checks),
    }
    revision_count = workflow_result.get("revision_count")
    revision_budget = workflow_result.get("revision_budget")
    termination_reason = str(workflow_result.get("termination_reason") or "").strip()
    if not termination_reason:
        termination_reason = (
            "insufficient_attributable_evidence" if insufficient_evidence
            else "validator_pass" if outcome == "accepted"
            else "validator_review_required" if verdict == "REVIEW_REQUIRED"
            else "budget_exhausted"
            if outcome == "review_required"
            and isinstance(revision_count, int)
            and isinstance(revision_budget, int)
            and revision_count >= revision_budget
            else "validator_technical_failure" if outcome == "not_validated"
            else "workflow_technical_failure" if outcome == "technical_failure"
            else ""
        )
    termination_context = {
        key: value
        for key, value in {
            "reason": termination_reason,
            "verdict": verdict or None,
            "rounds_completed": revision_count,
            "revision_count": revision_count,
            "max_rounds": revision_budget,
            "revision_budget": revision_budget,
        }.items()
        if value is not None and value != ""
    }
    review_diagnostics = None
    if status == "review_required":
        # Runtime manifests use final_corrections; older callers used corrections.
        corrections = workflow_result.get("final_corrections", workflow_result.get("corrections"))
        raw_reason = str(workflow_result.get("reason") or "")
        allowed_check_errors = {"markdown_empty", "invalid_frontmatter", "missing_document_title", "unresolved_placeholder",
                                "mycvs_title_must_be_first_line", "mycvs_multiple_document_titles", "mycvs_no_content_sections",
                                "mycvs_invalid_section_order_or_duplicate", "mycvs_unexpected_markup", "mycvs_summary_empty"}
        review_diagnostics = {
            "verdict": verdict if verdict in {"PASS", "REVISE", "REVIEW_REQUIRED"} else "UNKNOWN",
            "reason_code": (
                raw_reason if raw_reason in {reason.value for reason in ReviewRequiredReasonCode}
                else "budget_exhausted" if termination_reason == "budget_exhausted"
                else "validator_review_required" if termination_reason == "validator_review_required"
                else "quality_gate_failed" if checks and not verdict
                else "manual_review_other"
            ),
            "termination_reason": termination_reason,
            "revision_budget": revision_budget,
            "check_error_count": len(checks),
            "check_error_codes": [
                str(item) for item in checks if isinstance(item, str) and (
                    item in allowed_check_errors
                    or re.fullmatch(r"mycvs_summary_over_50_words:[0-9]{1,7}", item)
                    or item.startswith("missing_required_section:")
                    and re.fullmatch(r"missing_required_section:[A-Za-z0-9_. -]{1,64}", item)
                )
            ][:10],
            "revision_count": max(0, workflow_result.get("revision_count") or 0)
            if isinstance(workflow_result.get("revision_count") or 0, int)
            and not isinstance(workflow_result.get("revision_count") or 0, bool)
            else 0,
            "correction_count": len(corrections) if isinstance(corrections, list) else 0,
        }
    if status in {"accepted", "pdf_failed"}:
        validation["valid"] = True
    retained_attempt = None
    if workflow_result.get("prior_artifact_retained") is True and not workflow_result.get("reused"):
        # Artifact validity and the current execution outcome are independent.
        # Only bounded, typed diagnostic facts may cross the persistence boundary.
        code = "proof_packet_too_large" if workflow_result.get("last_attempt_error_code") == "proof_packet_too_large" else "later_attempt_failed_preserved_previous"
        raw_facts = workflow_result.get("last_attempt_error_facts")
        facts = {}
        if code == "proof_packet_too_large" and isinstance(raw_facts, dict):
            for key in ("prompt_bytes", "limit_bytes"):
                value = raw_facts.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    facts[key] = value
            prompt_id = raw_facts.get("prompt_id")
            if isinstance(prompt_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", prompt_id):
                facts["prompt_id"] = prompt_id
        retained_attempt = {"status": "generation_failed", "code": code, "facts": facts}
        attempt_id = workflow_result.get("last_attempt_id")
        if isinstance(attempt_id, str) and re.fullmatch(r"[a-f0-9]{32}", attempt_id):
            retained_attempt["attempt_id"] = attempt_id
    quality_warnings = list(workflow_result.get("warnings") or [])
    if retained_attempt is not None:
        notice = f"Regeneration failed ({retained_attempt['code']}); previous CV retained."
        if notice not in quality_warnings:
            quality_warnings.append(notice)
    return {
        "status": status,
        "markdown_native": True,
        "fit_classification": fit_classification,
        "markdown_final": markdown,
        "structured_cv_final": None,
        "validation": validation,
        "review_diagnostics": review_diagnostics,
        **({"review_required_reason_code": review_diagnostics["reason_code"]} if review_diagnostics else {}),
        "content_quality": {
            "accepted": "validated",
            "pdf_failed": "validated",
            "review_required": "review_required",
            "not_validated": "not_validated",
        }.get(status),
        "termination_reason": termination_reason or None,
        "termination_context": termination_context or None,
        "evidence_used": list(selected_evidence or []),
        "gap_summary": dict(gap_summary or {}),
        "quality_warnings": quality_warnings,
        "application_requirements": list(workflow_result.get("application_requirements") or []),
        "pdf_status": pdf_status,
        "render_acceptance": dict(workflow_result.get("render_acceptance") or {}),
        "page_fit_status": (workflow_result.get("render_acceptance") or {}).get("page_fit_status"),
        "cv_generation_input_fingerprint": workflow_result.get("input_fingerprint"),
        "cv_generation_reuse_status": (
            "retained_prior_artifact" if retained_attempt is not None
            else "reused_artifact" if workflow_result.get("reused") else "fresh_compute"
        ),
        **({"last_attempt_failure": retained_attempt} if retained_attempt is not None else {}),
        "error": (
            {
                "stage": "cv_workflow",
                "code": (
                    "insufficient_attributable_evidence"
                    if insufficient_evidence
                    else str(workflow_result.get("error_code") or workflow_result.get("reason") or workflow_result.get("error") or "workflow_technical_failure")
                ),
                **({"facts": dict(workflow_result["error_facts"])}
                   if isinstance(workflow_result.get("error_facts"), dict) else {}),
            }
            if status in {"generation_failed", "not_validated"}
            and (
                insufficient_evidence
                or workflow_result.get("reason")
                or workflow_result.get("error")
                or status == "generation_failed"
            )
            else None
        ),
        "llm_runtime_observations": list(workflow_result.get("llm_runtime_observations") or []),
        "cv_generation_trace": workflow_result.get("cv_generation_trace"),
    }


def _run_cv_workflow_generation(
    *,
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    selected_evidence: list[dict[str, Any]],
    evidence_selection_summary: dict[str, Any],
    requirement_context: dict[str, Any],
    artifact_dir: Path,
    force_regenerate: bool = False,
    cancellation_callback: Callable[[], None] | None = None,
) -> dict[str, Any]:
    if cancellation_callback is not None:
        cancellation_callback()
    workflow_job = dict(job)
    has_description = any(
        str(workflow_job.get(key) or "").strip()
        for key in ("job_description", "description", "description_cleaned", "raw_description")
    )
    if not has_description:
        title = str(workflow_job.get("title") or workflow_job.get("job_title") or "").strip()
        parts: list[str] = [f"Role: {title}"] if title else []
        for field_name, label in (
            ("required_skills", "Required Skills"),
            ("responsibilities", "Responsibilities"),
            ("requirements", "Requirements"),
        ):
            raw_val = workflow_job.get(field_name)
            if isinstance(raw_val, (list, tuple)):
                items = [str(item).strip() for item in raw_val if str(item).strip()]
                if items:
                    parts.append(f"{label}: " + "; ".join(items))
            elif isinstance(raw_val, str) and raw_val.strip():
                parts.append(f"{label}: {raw_val.strip()}")
        if title and len(parts) > 1:
            workflow_job["job_description"] = "\n".join(parts)
    workflow_kwargs: dict[str, Any] = {
        "job": workflow_job,
        "profile": profile,
        "config": config,
        "selected_evidence": selected_evidence,
        "evidence_selection_summary": evidence_selection_summary,
        "requirement_context": requirement_context,
        "artifact_dir": artifact_dir,
        "force_regenerate": force_regenerate,
    }
    if cancellation_callback is not None:
        workflow_kwargs["cancellation_callback"] = cancellation_callback
    return run_cv_workflow(**workflow_kwargs)


def _is_persistable_cv_generation_result(
    generation_result: dict[str, Any],
    config: dict[str, Any] | None = None,
    pdf_content: bytes | None = None,
) -> bool:
    status = str(generation_result.get("status") or "").strip()
    if status == "accepted":
        markdown = str(generation_result.get("markdown_final") or "")
        validation = generation_result.get("validation")
        return (
            _has_usable_cv_content(markdown)
            and isinstance(validation, dict)
            and validation.get("valid") is not False
            and not list(validation.get("missing_sections") or [])
        )
    if status not in {CV_GENERATION_REVIEW_REQUIRED_STATUS, CV_GENERATION_PDF_FAILED_STATUS, "not_validated"}:
        return False
    if generation_result.get("markdown_native") is True:
        return _has_usable_cv_content(str(generation_result.get("markdown_final") or ""))
    if not isinstance(generation_result.get("structured_cv_final"), dict):
        return False
    if not str(generation_result.get("markdown_final") or "").strip():
        return False
    if status == "not_validated":
        return True
    if not bool((generation_result.get("validation") or {}).get("valid")):
        return False
    return True

def _cv_generation_enabled_sections(config: dict[str, Any]) -> list[str]:
    composition = (config.get("cv") or {}).get("composition") or {}
    enabled_sections: list[str] = []
    for section_key, section_cfg in composition.items():
        if isinstance(section_cfg, dict) and section_cfg.get("enabled", True):
            enabled_sections.append(CV_SECTION_KEY_TO_NAME.get(section_key, section_key.title()))
    return enabled_sections



def _enrich_stage_concurrency(config: dict[str, Any]) -> int:
    return get_stage_runtime_concurrency(config, stage="enrich", default=8)

def _ranking_stage_concurrency(config: dict[str, Any]) -> int:
    return get_stage_runtime_concurrency(config, stage="ranking", default=1)


def _effective_stage_concurrency(configured_concurrency: int, work_items: int) -> int:
    return min(max(int(configured_concurrency), 1), max(int(work_items), 0))


def _build_validation_grounding_payload(
    *,
    evidence_payload: list[dict[str, Any]],
    evidence_used: list[dict[str, Any]],
    evidence_selection_summary: dict[str, Any] | None,
    analysis_input_summary: dict[str, Any] | None,
    requirement_coverage: list[dict[str, Any]] | None = None,
    clause_coverage: dict[str, Any] | None = None,
    qualifiers: dict[str, Any] | None = None,
    selection_reason: Any = None,
    authoritative_score: Any = None,
    authoritative_rank: Any = None,
) -> AnalysisGroundingPayload:
    payload: dict[str, Any] = {
        "evidence_payload": list(evidence_payload),
        "evidence_used": list(evidence_used),
        "evidence_selection_summary": dict(evidence_selection_summary or {}),
        "analysis_input_summary": dict(analysis_input_summary or {}),
        "requirement_coverage": list(requirement_coverage or []),
    }
    if clause_coverage:
        payload["clause_coverage"] = dict(clause_coverage)
    if qualifiers:
        payload["qualifiers"] = dict(qualifiers)
    if selection_reason not in (None, ""):
        payload["selection_reason"] = selection_reason
    if authoritative_score is not None:
        payload["authoritative_score"] = authoritative_score
    if authoritative_rank is not None:
        payload["authoritative_rank"] = authoritative_rank
    return cast(AnalysisGroundingPayload, payload)


def _resolve_layer4_fit(
    job: dict[str, Any],
    gap_fit: str | None,
    config: dict[str, Any],
) -> str:
    """Return the authoritative post-filter fit label for a ranked job."""
    del gap_fit
    return resolve_ranked_job_fit(job, config)


def is_confirmed_screening_excluded(
    job: Mapping[str, Any],
    *,
    snapshot: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when Screening or confirmed eligibility constraints excluded this job."""
    from fitcv.shortlist_selection import (
        _is_hard_screening_excluded,
        is_explicit_student_or_entry_level_role,
    )

    merged = {
        **(dict(snapshot) if isinstance(snapshot, Mapping) else {}),
        **dict(job),
    }
    if _is_hard_screening_excluded(merged):
        return True
    evidence = job.get("evidence") if isinstance(job.get("evidence"), Mapping) else {}
    for source in (job, snapshot or {}, evidence):
        if str(source.get("eligibility_decision") or "").strip().lower() == "reject":
            return True
    screening_stage_rejected = (
        str(job.get("stage_id") or "").strip().lower() == "screening"
        and str(job.get("status") or "").strip().lower() == "rejected"
    )
    later_progressed = False
    stage_summaries = job.get("stage_summaries")
    if isinstance(stage_summaries, list):
        for entry in stage_summaries:
            if not isinstance(entry, Mapping):
                continue
            sid = str(entry.get("stage_id") or "").strip().lower()
            st = str(entry.get("status") or "").strip().lower()
            if sid == "screening" and st == "rejected":
                screening_stage_rejected = True
            if sid in {"shortlisting", "ranking"} and st in {"passed", "admitted", "completed", "generated"}:
                later_progressed = True
    if screening_stage_rejected and not later_progressed:
        reasons: list[str] = []
        for raw_reasons in (
            evidence.get("reasons"),
            job.get("reject_reasons"),
            job.get("rule_filter_reasons"),
            job.get("reasons"),
        ):
            if isinstance(raw_reasons, (list, tuple, set)):
                reasons.extend(str(item).strip() for item in raw_reasons if str(item).strip())
        reason_code = str(job.get("reason_code") or "").strip()
        if reason_code and reason_code not in reasons:
            reasons.append(reason_code)
        if not reasons:
            return True
        disposition = shortlist_filter_disposition(reasons)
        protected_student_seniority = (
            disposition != "soft_exclusion"
            and "seniority_mismatch" in reasons
            and shortlist_filter_disposition(
                [r for r in reasons if r != "seniority_mismatch"] or ["missing_fit_context"]
            )
            == "soft_exclusion"
            and is_explicit_student_or_entry_level_role(merged)
            and merged.get("seniority_confirmed") is not True
            and merged.get("confirmed_eligibility_failed") is not True
            and merged.get("screening_confirmed_exclusion") is not True
        )
        if disposition != "soft_exclusion" and not protected_student_seniority:
            return True
    return False


def _build_ranking_cv_handoff_for_analysis(
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    profile_revision = runtime_profile_value(
        profile,
        "candidate_profile_revision",
        runtime_profile_value(profile, "revision"),
    )
    if not str(profile_revision or "").strip() and profile:
        profile_checksum = runtime_profile_value(profile, "checksum") or canonical_candidate_checksum(profile)
        profile_revision = f"checksum:{profile_checksum}"
    ranking_order_version = str(
        job.get("ranking_order_version") or AI_ONLY_RANKING_ORDER_VERSION
    ).strip()
    ranking_policy_version = str(
        job.get("ranking_policy_version")
        or (config or {}).get("ranking_policy", {}).get("policy_version")
        or ((config or {}).get("ranking_contract") or {}).get("ranking_policy", {}).get("policy_version")
        or ""
    ).strip()
    ranking_contract_version = str(
        job.get("ranking_contract_version") or RANKING_SCORE_CONTRACT_VERSION
    ).strip()
    score_state = normalize_score_state(job)
    effective_baseline_rank = job.get("baseline_rank")
    effective_baseline_fit = job.get("baseline_fit")
    if score_state["score_status"] == SCORE_STATUS_VALID and score_state["ai_score"] is not None:
        if effective_baseline_rank is None and job.get("final_rank") is not None:
            effective_baseline_rank = job.get("final_rank")
        if effective_baseline_fit is None:
            effective_baseline_fit = score_state["ai_score"]
    if (
        not str(profile_revision or "").strip()
        or effective_baseline_rank is None
        or effective_baseline_fit is None
        or not ranking_order_version
        or not ranking_policy_version
    ):
        return None
    handoff_input = {
        **job,
        "baseline_rank": effective_baseline_rank,
        "baseline_fit": effective_baseline_fit,
        "ranking_order_version": ranking_order_version,
        "ranking_policy_version": ranking_policy_version,
        "ranking_contract_version": ranking_contract_version,
        "job_qualifiers": job.get("job_qualifiers") or {
            key: job.get(key)
            for key in ("title", "job_title", "seniority", "job_family", "location_type")
            if job.get(key) not in (None, "")
        },
        "source_provenance": job.get("source_provenance") or {
            "stage": "ranking",
            "raw_job_fingerprint": job.get("raw_job_fingerprint"),
        },
    }
    return build_ranking_cv_handoff(
        handoff_input,
        candidate_profile_revision=profile_revision,
    )


def _extract_canonical_handoff_evidence_ids(
    job: Mapping[str, Any],
    ranking_handoff: Mapping[str, Any],
    validated_handoff: Mapping[str, Any],
) -> tuple[list[str], set[str], list[dict[str, Any]]]:
    ordered: list[str] = []
    seen: set[str] = set()
    conflicts: set[str] = set()
    qualifier_gaps: list[dict[str, Any]] = []

    def _add(value: Any) -> None:
        token = str(value or "").strip()
        if token and token not in seen:
            seen.add(token)
            ordered.append(token)

    for source in (ranking_handoff.get("evidence_ids"), validated_handoff.get("evidence_ids")):
        for item in list(source or []):
            _add(item)
    for collection in (
        job.get("stage5_evidence"),
        job.get("requirement_coverage"),
        validated_handoff.get("stage5_evidence"),
    ):
        for entry in list(collection or []):
            if not isinstance(entry, Mapping):
                continue
            _add(entry.get("evidence_id"))
            for eid in list(entry.get("evidence_ids") or []):
                _add(eid)
    clause_cov = job.get("clause_coverage") or validated_handoff.get("clause_coverage")
    if isinstance(clause_cov, Mapping):
        for bucket in (clause_cov.get("states"), clause_cov.get("clauses")):
            entries = list(bucket.values()) if isinstance(bucket, Mapping) else list(bucket or [])
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                _add(entry.get("evidence_id"))
                for key in ("evidence_ids", "supporting_evidence_ids", "contradicting_evidence_ids"):
                    for eid in list(entry.get(key) or []):
                        _add(eid)
                        if key == "contradicting_evidence_ids" and (token := str(eid or "").strip()):
                            conflicts.add(token)
        for root, leaf in iter_scoped_evidence_states(clause_cov):
            for finding in leaf.get("evidence_findings") or []:
                if not isinstance(finding, Mapping):
                    continue
                evidence_id = str(finding.get("evidence_id") or "").strip()
                if not evidence_id:
                    continue
                contradiction = bool(finding.get("contradiction"))
                unmet = list(finding.get("unmet_qualifiers") or [])
                if not (contradiction or finding.get("qualifier_failure") or unmet):
                    continue
                _add(evidence_id)
                if contradiction:
                    conflicts.add(evidence_id)
                qualifier_gaps.append({
                    "evidence_id": evidence_id,
                    "occurrence_id": str(leaf.get("occurrence_id") or ""),
                    "requirement": str(leaf.get("source_wording") or leaf.get("requirement") or ""),
                    **({"parent_requirement": str(root.get("source_wording") or "")} if root is not leaf else {}),
                    "unmet_qualifiers": unmet,
                    "contradiction": contradiction,
                })
    return ordered, conflicts, qualifier_gaps


def _build_single_direct_cv_generation_input(
    ranked_job: Mapping[str, Any],
    *,
    profile: dict[str, Any],
    converged_profile: dict[str, Any],
    config: dict[str, Any],
    resolved_evidence_projection: dict[str, Any],
    profile_evidence_by_id: dict[str, dict[str, Any]],
    profile_evidence_ids: set[str],
    top_k: int,
    configured_final_top_n: int,
    inherited_embedding_cache: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    job = dict(ranked_job)
    if is_confirmed_screening_excluded(job):
        return None, {"job": job, "code": "screening_ineligible"}
    fit = resolve_ranked_job_fit(job, config)
    if not any(
        converged_profile.get(key) or profile.get(key)
        for key in ("skills", "experiences", "education", "projects", "achievements", "certifications")
    ):
        return None, {"job": job, "code": "candidate_profile_evidence_unavailable"}
    has_job_description = any(
        str(job.get(key) or "").strip()
        for key in ("description", "description_cleaned", "job_description", "raw_description")
    )
    has_job_title = any(
        str(job.get(key) or "").strip() for key in ("job_title", "title")
    )
    has_job_requirements = any(
        job.get(key) for key in ("required_skills", "responsibilities", "requirements")
    )
    if not has_job_description and not (has_job_title and has_job_requirements):
        return None, {"job": job, "code": "job_description_unavailable"}

    manual_selection = (
        dict(job["manual_selection"])
        if isinstance(job.get("manual_selection"), Mapping)
        else None
    )
    is_manual_selection = bool(manual_selection and manual_selection.get("selected") is True)
    final_top_n = configured_final_top_n
    if is_manual_selection:
        accepted_cutoff = manual_selection.get("configured_final_top_n")
        if accepted_cutoff is None and job.get("final_rank") is None:
            # Scoreless manual recovery has no cutoff eligibility to recheck.
            pass
        elif (
            isinstance(accepted_cutoff, bool)
            or not isinstance(accepted_cutoff, int)
            or accepted_cutoff < 0
        ):
            return None, {"job": job, "code": "manual_cv_selection_cutoff_invalid"}
        else:
            final_top_n = accepted_cutoff
    score_state = normalize_score_state(job)
    has_valid_ranking_score = (
        score_state["score_status"] == SCORE_STATUS_VALID and score_state["ai_score"] is not None
    )
    raw_final_rank = job.get("final_rank")

    if is_manual_selection:
        if not str(manual_selection.get("reason") or "").strip():
            return None, {"job": job, "code": "handoff_manual_selection_reason_missing"}
        job_url_val = str(job.get("job_url") or job.get("source_url") or job.get("url") or "").strip()
        identity_val = str(
            job.get("canonical_job_identity")
            or job.get("job_identity")
            or job.get("raw_job_fingerprint")
            or ""
        ).strip()
        if not job_url_val or not identity_val:
            return None, {"job": job, "code": "manual_cv_selection_ineligible"}
        if not str(job.get("job_url") or "").strip():
            job["job_url"] = job_url_val
        if not str(job.get("canonical_job_identity") or "").strip():
            job["canonical_job_identity"] = identity_val
        if raw_final_rank is not None:
            if (
                isinstance(raw_final_rank, bool)
                or not isinstance(raw_final_rank, int)
                or raw_final_rank < 1
                or raw_final_rank <= final_top_n
            ):
                return None, {"job": job, "code": "handoff_final_rank_invalid"}

    ranking_handoff: dict[str, Any] | None = None
    if not is_manual_selection or (has_valid_ranking_score and raw_final_rank is not None):
        try:
            ranking_handoff = _build_ranking_cv_handoff_for_analysis(job, converged_profile, config)
        except (TypeError, ValueError, KeyError) as exc:
            return None, {"job": job, "code": str(exc) or "ranking_handoff_invalid"}
        if not is_manual_selection and not isinstance(ranking_handoff, dict):
            return None, {"job": job, "code": "ranking_handoff_unavailable"}

    validated_handoff: dict[str, Any] = {}
    if isinstance(ranking_handoff, dict) and (not is_manual_selection or raw_final_rank is not None):
        job["ranking_cv_handoff"] = ranking_handoff
        if not str(job.get("canonical_job_identity") or "").strip():
            job["canonical_job_identity"] = str(ranking_handoff.get("canonical_job_identity") or "").strip()
        if not isinstance(job.get("stage6_to_stage7_handoff"), Mapping):
            legacy_baseline_skip = (
                fit == "skip"
                and "stage5_admission" not in job
                and "final_rank" not in job
            )
            if not legacy_baseline_skip:
                try:
                    job["stage6_to_stage7_handoff"] = build_stage_6_to_7_handoff(job, profile=converged_profile)
                except (TypeError, ValueError, KeyError) as exc:
                    return None, {"job": job, "code": str(exc) or "ranking_handoff_invalid"}
        try:
            validated_handoff = validate_stage_6_to_7_handoff(
                job.get("stage6_to_stage7_handoff") or {},
                job=job,
                profile=converged_profile,
                final_top_n=final_top_n,
            )
            profile_id = str(runtime_profile_value(converged_profile, "candidate_profile_id") or "").strip()
            if profile_id and str(validated_handoff.get("candidate_profile_id") or "").strip() != profile_id:
                raise ValueError("handoff_profile_id_conflict")
            ranking_evidence_ids = {
                str(evidence_id or "").strip()
                for evidence_id in list(ranking_handoff.get("evidence_ids") or [])
                if str(evidence_id or "").strip()
            }
            if not ranking_evidence_ids.issubset(profile_evidence_ids):
                raise ValueError("ranking_handoff_evidence_unattributable")
        except (TypeError, ValueError, KeyError) as exc:
            return None, {"job": job, "code": str(exc) or "ranking_handoff_invalid"}
    else:
        ranking_handoff = None

    try:
        canonical_handoff_evidence_ids, conflict_ids, qualifier_gaps = _extract_canonical_handoff_evidence_ids(
            job, ranking_handoff or {}, validated_handoff
        )
        if not all(eid in profile_evidence_by_id for eid in canonical_handoff_evidence_ids):
            raise ValueError("ranking_handoff_evidence_unattributable")
        try:
            evidence_bundle = retrieve_evidence_bundle(
                converged_profile,
                job,
                top_k=top_k,
                config=config,
                evidence_projection=resolved_evidence_projection,
                **({
                    "runtime_state": _semantic_runtime_state(inherited_embedding_cache=inherited_embedding_cache),
                } if inherited_embedding_cache else {}),
            )
        except PipelineCancelled:
            raise
        except Exception:
            if not profile_evidence_ids:
                raise ValueError("candidate_profile_evidence_unavailable")
            policy = config.get("semantic_policy")
            if not isinstance(policy, dict):
                from fitcv.semantic_snapshot import compile_semantic_policy as compile_fallback_policy

                policy = compile_fallback_policy(config)
            selected_evidence = select_ranking_evidence(
                list(resolved_evidence_projection.get("items") or []),
                job,
                limit=top_k,
                semantic_policy=policy,
            )
            evidence_bundle = {
                "selected_evidence": selected_evidence,
                "evidence_selection_summary": {
                    "selected_evidence_ids": [
                        str(item.get("evidence_id") or "") for item in selected_evidence
                    ],
                    "selected_evidence_count": len(selected_evidence),
                    "diagnostic_code": "optional_evidence_retrieval_failed",
                    "semantic_alignment": {
                        "requested_enabled": bool(_semantic_alignment_settings(config).get("enabled")),
                        "enabled": False,
                        "disabled_reason": "optional_evidence_retrieval_failed",
                        "refreshable_degradation": True,
                    },
                },
            }
        selected_evidence = [
            dict(item)
            for item in list(evidence_bundle.get("selected_evidence") or [])
            if isinstance(item, Mapping)
        ]
        selected_evidence_ids = {
            str(item.get("evidence_id") or "").strip()
            for item in selected_evidence
            if str(item.get("evidence_id") or "").strip()
        }
        if len(selected_evidence_ids) != len(selected_evidence) or not selected_evidence_ids.issubset(profile_evidence_ids):
            raise ValueError("selected_evidence_unattributable")
        handoff_restored_evidence_ids: list[str] = []
        for eid in canonical_handoff_evidence_ids:
            if eid not in selected_evidence_ids:
                selected_evidence.append(deepcopy(profile_evidence_by_id[eid]))
                selected_evidence_ids.add(eid)
                handoff_restored_evidence_ids.append(eid)
    except (TypeError, ValueError, KeyError) as exc:
        return None, {"job": job, "code": str(exc) or "ranking_handoff_invalid"}
    evidence = selected_evidence
    selection_summary = dict(evidence_bundle.get("evidence_selection_summary") or {})
    if isinstance(evidence_bundle.get("semantic_alignment"), dict):
        selection_summary["semantic_alignment"] = dict(evidence_bundle["semantic_alignment"])
    if handoff_restored_evidence_ids or conflict_ids:
        final_ids = [str(item["evidence_id"]).strip() for item in evidence]
        selection_summary["selected_evidence_ids"] = final_ids
        selection_summary["selected_evidence_count"] = len(final_ids)
    if handoff_restored_evidence_ids:
        selection_summary["handoff_restored_evidence_ids"] = handoff_restored_evidence_ids
    if conflict_ids:
        selection_summary["ranking_conflicting_evidence_ids"] = [
            eid for eid in final_ids if eid in conflict_ids
        ]
    if qualifier_gaps:
        selection_summary["ranking_evidence_qualifier_gaps"] = qualifier_gaps
    clause_coverage = (
        dict(job.get("clause_coverage"))
        if isinstance(job.get("clause_coverage"), Mapping)
        else dict(validated_handoff.get("clause_coverage"))
        if isinstance(validated_handoff.get("clause_coverage"), Mapping)
        else {}
    )
    qualifiers = (
        dict(job.get("qualifiers"))
        if isinstance(job.get("qualifiers"), Mapping)
        else dict((ranking_handoff or {}).get("job_qualifiers") or {})
        if isinstance((ranking_handoff or {}).get("job_qualifiers"), Mapping)
        else {}
    )
    selection_reason = (
        (ranking_handoff or {}).get("selection_reason")
        or (manual_selection or {}).get("reason")
        or job.get("admission_reason")
        or validated_handoff.get("selection_reason")
    )
    authoritative_score = (
        job.get("ai_score")
        if has_valid_ranking_score and job.get("ai_score") is not None
        else (ranking_handoff or {}).get("baseline_score")
    )
    authoritative_rank = (
        job.get("final_rank")
        if job.get("final_rank") is not None
        else (ranking_handoff or {}).get("baseline_rank")
    )
    requirement_coverage = [
        dict(item)
        for item in list(
            job.get("requirement_coverage")
            or job.get("stage5_evidence")
            or validated_handoff.get("stage5_evidence")
            or []
        )
        if isinstance(item, Mapping)
    ]
    gap_summary: dict[str, Any] = {
        "confirmed_gaps": list(job.get("confirmed_gaps") or job.get("gaps") or []),
        "confirmed_unknowns": list(job.get("confirmed_unknowns") or job.get("unknowns") or []),
    }
    if clause_coverage:
        gap_summary["clause_coverage"] = clause_coverage
    candidate_profile_id = str(
        runtime_profile_value(converged_profile, "candidate_profile_id")
        or runtime_profile_value(profile, "candidate_profile_id")
        or ""
    ).strip()
    candidate_profile_revision = str(
        runtime_profile_value(converged_profile, "candidate_profile_revision")
        or runtime_profile_value(converged_profile, "revision")
        or runtime_profile_value(profile, "candidate_profile_revision")
        or runtime_profile_value(profile, "revision")
        or ""
    ).strip()
    analysis_input_fingerprint = _stable_reuse_sha256(
        {
            "schema_version": "direct_cv_generation_input_v1",
            "job": {
                "raw_job_fingerprint": str(job.get("raw_job_fingerprint") or ""),
                "canonical_job_identity": str(job.get("canonical_job_identity") or ""),
                "title": str(job.get("title") or job.get("job_title") or ""),
                "description": str(job.get("description") or ""),
                "description_cleaned": str(job.get("description_cleaned") or ""),
                "job_description": str(job.get("job_description") or ""),
                "raw_description": str(job.get("raw_description") or ""),
                "required_skills": list(job.get("required_skills") or []),
                "responsibilities": list(job.get("responsibilities") or []),
                "requirements": list(job.get("requirements") or []),
                "seniority": str(job.get("seniority") or ""),
                "job_family": str(job.get("job_family") or ""),
                "domain": str(job.get("domain") or ""),
                "location": job.get("location"),
                "language_requirements": list(job.get("language_requirements") or []),
            },
            "candidate": {
                "candidate_profile_id": candidate_profile_id,
                "candidate_profile_revision": candidate_profile_revision,
                "projection_fingerprint": str(resolved_evidence_projection.get("fingerprint") or ""),
            },
            "fit_classification": fit,
            "evidence_used": [
                {
                    "evidence_id": str(item.get("evidence_id") or ""),
                    "text": str(item.get("text") or ""),
                    "kind": str(item.get("kind") or ""),
                }
                for item in evidence
                if isinstance(item, Mapping)
            ],
            "requirement_coverage": requirement_coverage,
            "clause_coverage": clause_coverage,
            "qualifiers": qualifiers,
            "gap_summary": gap_summary,
            **({"ranking_evidence_qualifier_gaps": qualifier_gaps} if qualifier_gaps else {}),
            "ranking_handoff_fingerprint": str((ranking_handoff or {}).get("handoff_fingerprint") or ""),
        }
    )
    ready_record = {
        "status": "ready_for_generation",
        "analysis_input_fingerprint": analysis_input_fingerprint,
        "job_snapshot": job,
        "fit_classification": fit,
        "ranking_cv_handoff": ranking_handoff,
        "evidence_payload": evidence,
        "evidence_used": evidence,
        "evidence_selection_summary": selection_summary,
        "requirement_coverage": requirement_coverage,
        "clause_coverage": clause_coverage,
        "qualifiers": qualifiers,
        "selection_reason": selection_reason,
        "authoritative_score": authoritative_score,
        "authoritative_rank": authoritative_rank,
        "gap_summary": gap_summary,
        **({"manual_selection": manual_selection} if manual_selection is not None else {}),
    }
    return ready_record, None


def _build_direct_cv_generation_inputs(
    ranked_jobs: list[dict[str, Any]],
    profile: dict[str, Any],
    config: dict[str, Any],
    *,
    evidence_projection: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ready: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    top_k = int((config.get("pipeline") or {}).get("evidence_top_k") or 8)
    converged_profile = converge_candidate_profile_for_runtime(profile or {})
    resolved_evidence_projection = evidence_projection or build_evidence_projection(converged_profile)
    profile_evidence_by_id = {
        str(item.get("evidence_id") or "").strip(): dict(item)
        for item in list(resolved_evidence_projection.get("items") or [])
        if isinstance(item, Mapping) and str(item.get("evidence_id") or "").strip()
    }
    profile_evidence_ids = set(profile_evidence_by_id.keys())
    configured_final_top_n = int((config.get("pipeline") or {}).get("final_top_n", 15))
    for ranked_job in ranked_jobs:
        ready_record, failure_record = _build_single_direct_cv_generation_input(
            ranked_job,
            profile=profile or {},
            converged_profile=converged_profile,
            config=config,
            resolved_evidence_projection=resolved_evidence_projection,
            profile_evidence_by_id=profile_evidence_by_id,
            profile_evidence_ids=profile_evidence_ids,
            top_k=top_k,
            configured_final_top_n=configured_final_top_n,
        )
        if failure_record is not None:
            failures.append(failure_record)
        elif ready_record is not None:
            ready.append(ready_record)
    return ready, failures


def _shortlist_status_for_export_row(
    *,
    job_url: str,
    passed_job_urls: set[str],
    raw_shortlist_row: dict[str, Any] | None,
    scoring_shortlist_row: dict[str, Any] | None,
) -> str:
    if job_url not in passed_job_urls:
        return "not_applicable"
    if raw_shortlist_row is not None:
        return "returned_by_vector_search"
    if scoring_shortlist_row is not None:
        return "advanced_to_scoring"
    return "not_returned_in_raw_hits"


_bounded_event_payload = _build_bounded_event_payload_observability


def _extract_generation_trace_metrics(cv_generation_trace: dict[str, Any] | None) -> dict[str, Any]:
    trace = dict(cv_generation_trace or {})
    attempts = [
        dict(item)
        for item in list(trace.get("attempts") or [])
        if isinstance(item, dict)
    ]
    latencies = [
        int(item.get("latency_ms") or 0)
        for item in attempts
        if int(item.get("latency_ms") or 0) > 0
    ]
    total_latency_ms = int(sum(latencies)) if latencies else None
    retry_count = max(0, len(attempts) - 1)
    final_attempt = attempts[-1] if attempts else {}

    usage_block = None
    for key in ("usage", "token_usage", "response_usage"):
        value = final_attempt.get(key)
        if isinstance(value, dict):
            usage_block = dict(value)
            break
    cost_block = None
    if isinstance(final_attempt.get("cost"), dict):
        cost_block = dict(final_attempt["cost"])
    elif final_attempt.get("cost_usd") is not None:
        cost_block = {"usd": final_attempt.get("cost_usd")}

    return {
        "latency_ms": total_latency_ms,
        "attempt_count": len(attempts),
        "retry_count": retry_count,
        "usage": usage_block,
        "cost": cost_block,
    }


def _build_analysis_evidence_selection_summary(
    evidence_bundle: dict[str, Any],
    evidence: list[dict[str, Any]],
    *,
    fallback_used: bool,
) -> dict[str, Any]:
    payload = {
        "source_profile_schema_version": evidence_bundle.get("source_profile_schema_version"),
        "projection_schema_version": evidence_bundle.get("projection_schema_version"),
        "projection_fingerprint": evidence_bundle.get("projection_fingerprint"),
        "channel_counts": normalize_analysis_channel_mapping(
            evidence_bundle.get("channel_counts") or {}
        ),
        "fallback_used": fallback_used,
        "effective_channel_pool_size": int(evidence_bundle.get("effective_channel_pool_size") or 0),
        "merged_pool_size": int(evidence_bundle.get("merged_pool_size") or 0),
        "deduped_pool_size": int(evidence_bundle.get("deduped_pool_size") or 0),
        "selected_evidence_count": len(evidence),
        "selected_evidence_ids": list(evidence_bundle.get("selected_evidence_ids") or []),
        "unselected_top_candidates": list(evidence_bundle.get("unselected_top_candidates") or []),
        "hybrid_alignment": normalize_analysis_channel_mapping(
            evidence_bundle.get("hybrid_alignment") or {}
        ),
        "semantic_alignment": dict(evidence_bundle.get("semantic_alignment") or {}),
    }
    return {key: value for key, value in payload.items() if value not in ({}, [], None)}










def _authoritative_ranking_fit_label(
    job: dict[str, Any],
    fit_classification: str | None,
) -> str | None:
    del job
    fallback_fit_raw = str(fit_classification or "").strip().lower()
    return fallback_fit_raw or None



def _build_decision_chain(
    *,
    shortlist_status: str,
    advanced_to_scoring: bool,
    ranking_fit_label: str | None,
    ranking_fit_source: str | None,
    cv_analysis_status: str = "not_run",
    cv_status: str,
) -> dict[str, Any]:
    return {
        "shortlist": {
            "status": shortlist_status,
            "advanced_to_scoring": advanced_to_scoring,
        },
        "primary_fit": {
            "source": ranking_fit_source,
            "label": ranking_fit_label,
        },
        "cv_analysis": {
            "status": cv_analysis_status,
            "completed": cv_analysis_status not in {
                "not_run",
                "failed",
                CV_ANALYSIS_BLOCKED_BY_RERANKER_STATUS,
                CV_ANALYSIS_HANDOFF_CONTRACT_FAILED_STATUS,
            },
        },
        "cv_generation": {
            "status": cv_status,
            "attempted": cv_status not in {"not_applicable", "not_attempted", "skipped_fit_gate"},
        },
        "validation": {
            "status": _validation_status_for_cv_status(cv_status),
        },
    }


def _build_cv_generation_debug_record(
    *,
    generation_result: dict[str, Any],
    enabled_sections: list[str],
    cv_generation_model: str | None,
    cv_prompt_id: str,
    cv_prompt_template_path: str,
    attempt_count: int = 1,
    job: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload = deepcopy(generation_result)
    if job is not None:
        payload.update({
            "job_url": extract_job_url(dict(job)),
            "job_title": extract_job_title(dict(job)),
            "run_job_id": str(job.get("run_job_id") or "").strip() or None,
            "raw_job_fingerprint": str(job.get("raw_job_fingerprint") or "").strip() or None,
        })
    validation = generation_result.get("validation") or generation_result.get("validation_initial")
    reason = generation_result.get("outcome_reason") or generation_result.get("error")
    payload.update(
        {
            "validation_final": generation_result.get("validation"),
            "enabled_sections": list(enabled_sections),
            "cv_generation_model": _resolved_cv_generation_model(
                cv_generation_model,
                cast(list[dict[str, Any]], generation_result.get("llm_runtime_observations") or []),
            ),
            "cv_prompt_id": cv_prompt_id,
            "cv_prompt_template_path": cv_prompt_template_path,
            "attempt_count": attempt_count,
            "failed_rule_ids": _extract_failed_rule_ids(cast(dict[str, Any] | None, validation)),
            "first_failing_section_key": _first_failing_section_key(cast(dict[str, Any] | None, validation)),
            "operator_note": _build_operator_note(
                status=str(generation_result.get("status") or ""),
                error=cast(dict[str, str] | None, reason),
                validation_initial=cast(dict[str, Any] | None, validation),
            ),
        }
    )
    return payload


def _build_cv_generation_failure_diagnostic(
    *,
    generation_result: dict[str, Any],
    cv_generation_trace: dict[str, Any] | None,
    llm_runtime_observations: list[dict[str, Any]],
) -> dict[str, Any]:
    error = generation_result.get("error")
    error_payload = dict(error) if isinstance(error, Mapping) else {}
    stage = str(error_payload.get("stage") or "generation")
    code = str(
        error_payload.get("code")
        or error_payload.get("diagnostic_code")
        or error_payload.get("failure_code")
        or generation_result.get("status")
        or "generation_failed"
    ).strip() or "generation_failed"
    stage = "".join(char if char.isalnum() or char in "._-" else "_" for char in stage)[:64] or "generation"
    code = "".join(char if char.isalnum() or char in "._-" else "_" for char in code)[:64] or "generation_failed"
    raw_facts = error_payload.get("facts")
    facts = raw_facts if isinstance(raw_facts, Mapping) else {}
    raw_occurrence_id = facts.get("occurrence_id")
    occurrence_id = (
        raw_occurrence_id
        if isinstance(raw_occurrence_id, str) and re.fullmatch(r"[0-9a-f]{32}", raw_occurrence_id)
        else uuid.uuid4().hex
    )
    raw_diagnostic_ref = facts.get("diagnostic_ref")
    diagnostic_ref = (
        raw_diagnostic_ref
        if isinstance(raw_diagnostic_ref, str) and re.fullmatch(r"[0-9a-f]{16}", raw_diagnostic_ref)
        else ""
    )
    if not diagnostic_ref:
        diagnostic_ref = hashlib.sha256(occurrence_id.encode("ascii")).hexdigest()[:16]
    trace_summary = dict(dict(cv_generation_trace or {}).get("input_summary") or {})
    attempt_count = facts.get("attempt_count", trace_summary.get("attempt_count"))
    if not isinstance(attempt_count, int) or isinstance(attempt_count, bool) or attempt_count < 0:
        attempt_count = 1

    provider_diagnostics: dict[str, Any] = {}
    attempts = list(dict(cv_generation_trace or {}).get("attempts") or [])
    for attempt in reversed(attempts):
        if isinstance(attempt, Mapping) and isinstance(attempt.get("provider_diagnostics"), Mapping):
            provider_diagnostics = dict(attempt["provider_diagnostics"])
            break
    if not provider_diagnostics:
        for observation in reversed(llm_runtime_observations):
            evidence = observation.get("evidence") if isinstance(observation, Mapping) else None
            failure = evidence.get("failure") if isinstance(evidence, Mapping) else None
            candidate = failure.get("provider_diagnostics") if isinstance(failure, Mapping) else None
            if isinstance(candidate, Mapping):
                provider_diagnostics = dict(candidate)
                break

    safe_provider: dict[str, Any] = {}
    status = provider_diagnostics.get("status")
    if isinstance(status, int) and not isinstance(status, bool):
        safe_provider["status"] = status
    for key in ("request_id", "payload_fingerprint"):
        value = provider_diagnostics.get(key)
        if isinstance(value, str) and value.strip():
            safe_provider[key] = value.strip()[:128]
    raw_source = error_payload.get("source")
    source = (
        raw_source
        if isinstance(raw_source, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", raw_source)
        else "cv_generation"
    )
    diagnostic = {
        "stage": stage,
        "code": code,
        "source": source,
        "diagnostic_ref": diagnostic_ref,
        "occurrence_id": occurrence_id,
        "attempt_count": attempt_count,
    }
    if facts.get("exception_type"):
        diagnostic["exception_type"] = str(facts["exception_type"])[:64]
    if safe_provider:
        diagnostic["provider"] = safe_provider
    return diagnostic


def _build_non_generating_cv_debug_record(
    analysis_record: dict[str, Any],
) -> dict[str, Any]:
    job_snapshot = deepcopy(dict(analysis_record.get("job_snapshot") or {}))
    status = str(analysis_record.get("status") or "analysis_failed")
    record = _build_cv_generation_debug_record(
        generation_result={
            "job_url": str(analysis_record.get("job_url") or job_snapshot.get("job_url") or ""),
            "run_job_id": analysis_record.get("run_job_id") or job_snapshot.get("run_job_id"),
            "job_title": str(analysis_record.get("job_title") or job_snapshot.get("job_title") or job_snapshot.get("title") or ""),
            "status": status,
            "source_stage": "cv_analysis",
            "ranking_fit_label": analysis_record.get("ranking_fit_label"),
            "fit_classification": analysis_record.get("fit_classification"),
            "job_snapshot": job_snapshot,
            "evidence_used": list(analysis_record.get("evidence_used") or []),
            "evidence_selection_summary": dict(analysis_record.get("evidence_selection_summary") or {}),
            "analysis_input_summary": dict(analysis_record.get("analysis_input_summary") or {}),
            "gap_summary": analysis_record.get("gap_summary"),
            "decision_chain": dict(analysis_record.get("decision_chain") or {}),
            "outcome_reason": analysis_record.get("outcome_reason"),
            "error": analysis_record.get("error"),
        },
        enabled_sections=[],
        cv_generation_model=None,
        cv_prompt_id="",
        cv_prompt_template_path="",
    )
    record.update(
        {
            "source_stage": "cv_analysis",
            "stage_owned_subreason": status,
            "cv_generation_attempted": False,
            "generation_skipped": True,
            "job_snapshot": job_snapshot,
        }
    )
    return record


def _resolved_cv_generation_model(
    default_model: str | None,
    runtime_observations: list[dict[str, Any]] | None,
) -> str | None:
    for observation in reversed(list(runtime_observations or [])):
        evidence = dict(observation.get("evidence") or {})
        provenance = dict(evidence.get("provenance") or {})
        runtime_model = str(provenance.get("model") or "").strip()
        if runtime_model:
            return runtime_model
    return default_model



def _extract_failed_rule_ids(validation: dict[str, Any] | None) -> list[str]:
    if not isinstance(validation, dict):
        return []
    rule_ids: list[str] = []
    keys = (
        "grounding_violations",
        "deterministic_grounding_violations",
        "semantic_grounding_violations",
        "skill_violations",
        "markdown_quality_blocking_issues",
    )
    for key in keys:
        for item in list(validation.get(key) or []):
            if isinstance(item, dict):
                rule_id = str(item.get("rule_id") or item.get("code") or "").strip()
                if rule_id:
                    rule_ids.append(rule_id)
            elif isinstance(item, str) and item.strip():
                rule_ids.append(item.strip())
    return sorted(set(rule_ids))

def _first_failing_section_key(validation: dict[str, Any] | None) -> str | None:
    if not isinstance(validation, dict):
        return None
    missing_sections = [str(item).strip() for item in list(validation.get("missing_sections") or []) if str(item).strip()]
    return missing_sections[0] if missing_sections else None

def _build_operator_note(
    *,
    status: str,
    error: dict[str, str] | None,
    validation_initial: dict[str, Any] | None,
) -> str | None:
    if status in {"validation_failed", CV_GENERATION_REVIEW_REQUIRED_STATUS}:
        failed_rule_ids = _extract_failed_rule_ids(validation_initial)
        if failed_rule_ids:
            return f"Validation failed with {len(failed_rule_ids)} rule(s)."
        failing_section = _first_failing_section_key(validation_initial)
        if failing_section:
            return f"Validation failed in section '{failing_section}'."
    message = str((error or {}).get("message") or "").strip()
    return message or None

def _summarize_cv_generation_model(
    cv_generation_debug_records: list[dict[str, Any]],
    default_model: str | None,
) -> str | None:
    models = [
        str(record.get("cv_generation_model") or "").strip()
        for record in cv_generation_debug_records
        if str(record.get("status") or "") in CV_GENERATION_ATTEMPTED_STATUSES
        and str(record.get("cv_generation_model") or "").strip()
    ]
    unique_models = sorted(set(models))
    if len(unique_models) == 1:
        return unique_models[0]
    if len(unique_models) > 1:
        return "mixed"
    return default_model


def _summarize_cv_generation_provider(
    cv_generation_debug_records: list[dict[str, Any]],
) -> str | None:
    providers = [
        str((observation.get("evidence") or {}).get("provenance", {}).get("provider") or "").strip()
        for record in cv_generation_debug_records
        if str(record.get("status") or "") in CV_GENERATION_ATTEMPTED_STATUSES
        for observation in list(record.get("llm_runtime_observations") or [])
        if isinstance(observation, dict)
        and isinstance(observation.get("evidence"), dict)
        and isinstance((observation.get("evidence") or {}).get("provenance"), dict)
        and str((observation.get("evidence") or {}).get("provenance", {}).get("provider") or "").strip()
    ]
    unique_providers = sorted(set(providers))
    if len(unique_providers) == 1:
        return unique_providers[0]
    if len(unique_providers) > 1:
        return "mixed"
    return None


def _build_cv_generation_trace_summary(
    *,
    run_id: str | None,
    cv_generation_debug_records: list[dict[str, Any]],
) -> dict[str, Any]:
    attempted_records = [
        record for record in cv_generation_debug_records
        if str(record.get("status") or "") in CV_GENERATION_ATTEMPTED_STATUSES
    ]
    trace_records: list[dict[str, Any]] = []
    for record in attempted_records:
        raw_trace = record.get("cv_generation_trace")
        if not isinstance(raw_trace, dict):
            continue
        trace_record = dict(raw_trace)
        job_url = str(record.get("job_url") or "").strip()
        trace_record.setdefault("run_id", run_id)
        for field in (
            "run_job_id",
            "cv_version_id",
            "trace_id",
            "page_fit_status",
            "render_acceptance",
            "render_retry_count",
            "cv_content_plan",
        ):
            if field not in trace_record and record.get(field) is not None:
                trace_record[field] = record[field]
        trace_record.setdefault("record_id", job_url or str(record.get("job_title") or "").strip())
        trace_record.setdefault("scope_type", "job")
        trace_record.setdefault("scope_key", job_url)
        trace_record["status"] = str(record.get("status") or "")
        trace_record["decision_chain"] = dict(record.get("decision_chain") or {})
        trace_record["artifact_refs"] = {
            "cv_debug_artifact": "cv-debug.json",
            "stage_artifact": "cv_generation.json",
        }
        trace_records.append(trace_record)
    attempted_total = len(attempted_records)
    present_total = len(trace_records)
    trace_status = "completed"
    degradation: dict[str, Any] = {}
    if attempted_total == 0:
        trace_status = "partial"
        degradation = {"reason": "no_attempted_generation_records"}
    elif present_total < attempted_total:
        trace_status = "partial"
        degradation = {"reason": "missing_job_trace_records"}
    elif any(str(trace.get("trace_status") or "") == "degraded" for trace in trace_records):
        trace_status = "degraded"
        degradation = {"reason": "provider_or_capture_degraded"}
    return {
        "run_id": run_id,
        "trace_schema_version": "stage_execution_trace_run_v1",
        "trace_family": "stage_execution_trace",
        "step_id": "cv_generation",
        "trace_status": trace_status,
        "trace_summary": {
            "records_total": attempted_total,
            "present_records": present_total,
            "attempted_generation_jobs_total": attempted_total,
        },
        "records": trace_records,
        "degradation": degradation,
        "artifact_refs": {
            "cv_debug_artifact": "cv-debug.json",
            "stage_artifact": "cv_generation.json",
        },
    }


def _stage_block_not_reached(stage: str) -> dict[str, Any]:
    def _stage_result_builder(stage_id: str) -> dict[str, Any]:
        return _build_stage_result(
            stage_id=stage_id,
            status="not_reached",
            input_counts={},
            output_counts={},
            decision_summary={},
        )

    return _build_stage_block_not_reached_artifacts(
        stage=stage,
        stage_result_builder=_stage_result_builder,
    )


def _truncate_stage_text(value: str, *, limit: int = _STAGE_ARTIFACT_TEXT_LIMIT) -> str:
    return _truncate_stage_text_artifacts(value, limit=limit)


def _truncate_stage_value(value: Any) -> Any:
    return _truncate_stage_value_artifacts(value, text_limit=_STAGE_ARTIFACT_TEXT_LIMIT)


def _sample_rows(
    rows: list[Any],
    row_builder: Callable[[Any], dict[str, Any] | None],
    *,
    limit: int = _STAGE_ARTIFACT_SAMPLE_LIMIT,
) -> list[dict[str, Any]]:
    return _sample_rows_artifacts(
        rows,
        row_builder,
        limit=limit,
        text_limit=_STAGE_ARTIFACT_TEXT_LIMIT,
    )


def _sample_strings(values: list[str], *, limit: int = _STAGE_ARTIFACT_SAMPLE_LIMIT) -> list[str]:
    return _sample_strings_artifacts(
        values,
        limit=limit,
        text_limit=_STAGE_ARTIFACT_TEXT_LIMIT,
    )


def _safe_rate(numerator: int, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    return float(numerator) / float(denominator)


def _build_shortlist_quality_metrics(
    *,
    diagnostics: dict[str, Any],
) -> dict[str, Any]:
    metric_keys = (
        "eligible_jobs_total",
        "scored_jobs_total",
        "production_shortlist_total",
        "production_cutoff_rank",
        "production_cutoff_similarity",
        "missing_job_embedding_total",
        "invalid_job_embedding_total",
        "embedding_coverage_rate",
        "audit_candidate_total",
        "audit_sample_total",
        "audit_sample_fingerprint",
    )
    return {key: diagnostics.get(key) for key in metric_keys}


def _build_ranking_quality_metrics(ranking_inputs: list[dict[str, Any]], config: dict[str, Any] | None = None) -> dict[str, Any]:
    strong_count = 0
    stretch_count = 0
    skip_count = 0
    unscored_count = 0
    invalid_count = 0
    for row in ranking_inputs:
        score_status = normalize_score_state(row)["score_status"]
        if score_status == SCORE_STATUS_UNSCORED:
            unscored_count += 1
            continue
        if score_status == SCORE_STATUS_INVALID:
            invalid_count += 1
            continue
        fit_label = (
            resolve_fit_label_for_row(row, config)
            if isinstance(config, dict)
            else None
        )
        if fit_label == "strong":
            strong_count += 1
        elif fit_label == "stretch":
            stretch_count += 1
        elif fit_label == "skip":
            skip_count += 1
    total_scored = strong_count + stretch_count + skip_count
    return {
        "label_distribution": {
            "strong_count": strong_count,
            "stretch_count": stretch_count,
            "skip_count": skip_count,
            "strong_rate": _safe_rate(strong_count, total_scored),
            "stretch_rate": _safe_rate(stretch_count, total_scored),
            "skip_rate": _safe_rate(skip_count, total_scored),
            "total_scored": total_scored,
            "unscored_count": unscored_count,
            "invalid_count": invalid_count,
        }
    }


def _build_cv_generation_quality_metrics(
    cv_generation_debug_records: list[dict[str, Any]],
) -> dict[str, Any]:
    accepted = 0
    review_required = 0
    not_validated = 0
    validation_failed = 0
    generation_failed = 0
    persistence_failed = 0
    for record in cv_generation_debug_records:
        status = str(record.get("status") or "").strip().lower()
        if status == "accepted":
            accepted += 1
        elif status == CV_GENERATION_REVIEW_REQUIRED_STATUS:
            review_required += 1
        elif status == "not_validated":
            not_validated += 1
        elif status == "validation_failed":
            validation_failed += 1
        elif status == "generation_failed":
            generation_failed += 1
        elif status == "persistence_failed":
            persistence_failed += 1
    total_attempted = accepted + review_required + not_validated + validation_failed + generation_failed + persistence_failed
    return {
        "validation_fail_rate": _safe_rate(validation_failed, total_attempted),
        "accepted_rate": _safe_rate(accepted, total_attempted),
        "review_required_rate": _safe_rate(review_required, total_attempted),
        "not_validated_rate": _safe_rate(not_validated, total_attempted),
        "generation_failed_rate": _safe_rate(generation_failed, total_attempted),
        "persistence_failed_rate": _safe_rate(persistence_failed, total_attempted),
        "accepted": accepted,
        "review_required": review_required,
        "not_validated": not_validated,
        "validation_failed": validation_failed,
        "generation_failed": generation_failed,
        "persistence_failed": persistence_failed,
        "total_attempted": total_attempted,
    }


def _collect_stage_quality_metrics(stage_transition_artifacts: dict[str, Any]) -> dict[str, Any]:
    stage_metrics: dict[str, Any] = {}
    for stage_id, block in dict(stage_transition_artifacts.get("stages") or {}).items():
        metrics = dict(block.get("decision_summary") or {}).get("quality_metrics")
        if isinstance(metrics, dict) and metrics:
            stage_metrics[stage_id] = metrics
    return stage_metrics


def _job_sample(job: dict[str, Any]) -> dict[str, Any] | None:
    return job_sample(job, export_fields=_EXPORT_ENRICHED_JOB_FIELDS)

def _candidate_profile_summary(profile: dict[str, Any], config: dict[str, Any] | None = None) -> dict[str, Any]:
    return candidate_profile_summary(profile, config)


def _shortlist_row_sample(row: dict[str, Any]) -> dict[str, Any] | None:
    return shortlist_row_sample(row)


def _rule_filter_decision_sample(
    row: dict[str, Any],
    *,
    filter_outcome: str,
) -> dict[str, Any] | None:
    base = job_sample(row, export_fields=_EXPORT_ENRICHED_JOB_FIELDS)
    if not base:
        return None
    sample = {
        **base,
        "filter_outcome": filter_outcome,
        "reasons": list(row.get("reasons") or []),
        "marks": list(row.get("marks") or []),
    }
    return {
        key: value
        for key, value in sample.items()
        if value not in (None, "", [])
    }


def _ranking_row_sample(row: dict[str, Any]) -> dict[str, Any] | None:
    sample = ranking_row_sample(row)
    if sample is None:
        return None
    sample.update(
        {
            "score_status": row.get("score_status"),
            "failure_code": row.get("failure_code"),
        }
    )
    return {key: value for key, value in sample.items() if value not in (None, "")}


def _analysis_record_output_sample(record: dict[str, Any]) -> dict[str, Any] | None:
    return analysis_record_output_sample(
        record,
        deterministic_truth_fields=_deterministic_truth_fields,
    )


def _debug_record_output_sample(record: dict[str, Any]) -> dict[str, Any] | None:
    return debug_record_output_sample(
        record,
        deterministic_truth_fields=_deterministic_truth_fields,
    )


def _debug_record_changed_sample(record: dict[str, Any]) -> dict[str, Any] | None:
    return debug_record_changed_sample(
        record,
        deterministic_truth_fields=_deterministic_truth_fields,
    )


def _stage_block(
    *,
    stage_id: str,
    status: str,
    input_counts: dict[str, Any],
    output_counts: dict[str, Any],
    decision_summary: dict[str, Any],
    inputs_sample: list[dict[str, Any]],
    outputs_sample: list[dict[str, Any]],
    dropped_or_changed_sample: list[dict[str, Any]],
    settings_refs: list[str] | None = None,
    llm_runtime_observations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    def _stage_result_builder(
        local_stage_id: str,
        local_status: str,
        local_input_counts: dict[str, Any],
        local_output_counts: dict[str, Any],
        local_decision_summary: dict[str, Any],
    ) -> dict[str, Any]:
        return _build_stage_result(
            stage_id=local_stage_id,
            status=local_status,
            input_counts=local_input_counts,
            output_counts=local_output_counts,
            decision_summary=local_decision_summary,
        )

    return cast(
        dict[str, Any],
        _build_stage_block_artifacts(
            stage_id=stage_id,
            status=status,
            input_counts=input_counts,
            output_counts=output_counts,
            decision_summary=decision_summary,
            inputs_sample=inputs_sample,
            outputs_sample=outputs_sample,
            dropped_or_changed_sample=dropped_or_changed_sample,
            settings_refs=settings_refs,
            llm_runtime_observations=llm_runtime_observations,
            truncate_value=_truncate_stage_value,
            stage_result_builder=_stage_result_builder,
        ),
    )




def _resolve_stage_decision(
    *,
    status: str,
    decision_summary: dict[str, Any],
) -> str:
    if status == "not_reached":
        return "not_applicable"
    if status != "completed":
        return "fail"
    review_required = int(decision_summary.get("review_required") or 0)
    if review_required > 0:
        return "manual_review"
    return "pass"


def _build_stage_result(
    *,
    stage_id: str,
    status: str,
    input_counts: dict[str, Any],
    output_counts: dict[str, Any],
    decision_summary: dict[str, Any],
) -> dict[str, Any]:
    summary = dict(decision_summary or {})
    decision = _resolve_stage_decision(status=status, decision_summary=summary)
    trace_seed = f"{stage_id}:{status}:{summary.get('debug_records_captured', '')}"
    # Stage result trace context is used for deterministic artifact linkage.
    trace_context = build_trace_context(trace_seed)
    return {
        "stage_id": stage_id,
        "status": status,
        "stage_version": "1.0.0",
        "output": dict(output_counts or {}),
        "evidence": {
            "input_counts": dict(input_counts or {}),
            "decision_summary": summary,
        },
        "validation": {
            "checks": [],
            "summary": {
                "status": status,
            },
        },
        "decision": decision,
        "policy_version": f"policy.{stage_id}.v1",
        "trace_context": trace_context,
    }


def _build_ranking_cv_handoffs_by_identity(
    cv_analysis_results: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    handoffs: dict[str, dict[str, Any]] = {}
    for analysis_record in cv_analysis_results:
        handoff = analysis_record.get("ranking_cv_handoff")
        if not isinstance(handoff, dict):
            continue
        job_snapshot = analysis_record.get("job_snapshot")
        if isinstance(job_snapshot, dict):
            for identity_key in job_identity_keys(job_snapshot):
                handoffs[identity_key.split(":", 1)[-1]] = handoff
        canonical_identity = str(handoff.get("canonical_job_identity") or "").strip()
        if canonical_identity:
            handoffs[canonical_identity] = handoff
    return handoffs


def _build_stage_transition_artifacts(
    *,
    raw_jobs: list[dict[str, Any]],
    normalized: list[dict[str, Any]],
    deduplicated_jobs: list[dict[str, Any]],
    pre_filter_rejected_jobs: list[dict[str, Any]],
    enriched: list[dict[str, Any]],
    passed_jobs: list[dict[str, Any]],
    candidate_filter_rejected_jobs: list[dict[str, Any]],
    raw_shortlist: list[dict[str, Any]],
    shortlist: list[dict[str, Any]],
    shortlist_audit_rows: list[dict[str, Any]],
    shortlist_diagnostics: dict[str, Any],
    vector_top_n: int,
    candidate_summary: str,
    candidate_query_components: dict[str, Any],
    ai_scores: list[dict[str, Any]],
    ranking_inputs: list[dict[str, Any]],
    ranking_input_diagnostics_by_identity: dict[str, dict[str, Any]] | None = None,
    ranked: list[dict[str, Any]],
    cv_analysis_results: list[dict[str, Any]] | None = None,
    final_top_n: int,
    cv_generation_debug_records: list[dict[str, Any]],
    profile: dict[str, Any],
    config: dict[str, Any],
    candidate_query_debug: dict[str, Any] | None = None,
    shortlist_admission_manifest: dict[str, Any] | None = None,
    ranking_admission_manifest: dict[str, Any] | None = None,
    enrich_llm_runtime_observations: list[dict[str, Any]] | None = None,
    ranking_llm_runtime_observations: list[dict[str, Any]] | None = None,
    last_completed_stage: str | None = None,
) -> dict[str, Any]:
    """@capability cv_system.stage-artifact-diagnostics"""
    candidate_query_debug = dict(candidate_query_debug or {})
    enrich_llm_runtime_observations = list(enrich_llm_runtime_observations or [])
    ranking_llm_runtime_observations = list(ranking_llm_runtime_observations or [])
    cv_analysis_results = list(cv_analysis_results or [])
    ranking_cv_handoffs_by_identity = _build_ranking_cv_handoffs_by_identity(cv_analysis_results)
    shortlist_reached = len(passed_jobs) > 0
    ranking_reached = bool(ranking_admission_manifest or ai_scores or ranking_inputs or ranked)
    generation_execution_records = [
        record for record in cv_generation_debug_records
        if str(record.get("status") or "") in CV_GENERATION_ATTEMPTED_STATUSES
    ]
    cv_generation_reached = len(generation_execution_records) > 0
    raw_shortlist_urls = set(unique_job_urls(raw_shortlist))
    shortlist_candidate_query_components = {
        "headline": str(candidate_query_components.get("headline") or ""),
        "target_role": str(candidate_query_components.get("target_role") or ""),
        "recent_roles": list(candidate_query_components.get("recent_roles") or []),
        "role_family_hints": list(candidate_query_components.get("role_family_hints") or []),
        "flattened_skill_sample": list(candidate_query_components.get("flattened_skills") or []),
        "domain_hints": list(candidate_query_components.get("domain_hints") or []),
        "technology_hints": list(candidate_query_components.get("technology_hints") or []),
    }
    shortlist_candidate_query_components = {
        key: value
        for key, value in shortlist_candidate_query_components.items()
        if value not in (None, "", [])
    }
    shortlist_candidate_query_debug = {
        "candidate_query_reuse_status": str(candidate_query_debug.get("candidate_query_reuse_status") or ""),
        "candidate_query_signature": str(candidate_query_debug.get("candidate_query_signature") or ""),
        "candidate_query_contract_fingerprint": str(
            candidate_query_debug.get("candidate_query_contract_fingerprint") or ""
        ),
        "components_hash": str(candidate_query_debug.get("components_hash") or ""),
        "canonical_text_hash": str(candidate_query_debug.get("canonical_text_hash") or ""),
    }

    shortlist_candidate_query_debug = {
        key: value
        for key, value in shortlist_candidate_query_debug.items()
        if value not in ("", None)
    }
    ranked_urls = {extract_job_url(job) for job in ranked if extract_job_url(job)}
    dedupe_reason_counts: dict[str, int] = {}
    for job in deduplicated_jobs:
        reason = _DEDUPE_REASON_LABELS.get(str(job.get("dedupe_reason") or ""), "deduplicated")
        dedupe_reason_counts[reason] = dedupe_reason_counts.get(reason, 0) + 1
    grouped_reject_reasons: dict[str, int] = {}
    grouped_mark_codes: dict[str, int] = {}
    for rejected in candidate_filter_rejected_jobs:
        for reason in list(rejected.get("reasons") or []):
            grouped_reject_reasons[str(reason)] = grouped_reject_reasons.get(str(reason), 0) + 1
        for mark in list(rejected.get("marks") or []):
            code = str(mark.get("code") or "")
            if code:
                grouped_mark_codes[code] = grouped_mark_codes.get(code, 0) + 1
    for passed in passed_jobs:
        for mark in list(passed.get("marks") or []):
            code = str(mark.get("code") or "")
            if code:
                grouped_mark_codes[code] = grouped_mark_codes.get(code, 0) + 1
    selected_rule_filters = list(
        (
            config.get("rule_filter", {}) if isinstance(config.get("rule_filter"), dict) else {}
        ).get(
            "selected_filters",
            DEFAULT_SELECTED_RULE_FILTERS,
        )
    )
    ranking_fit_distribution: dict[str, int] = {}
    for row in ranking_inputs:
        fit_label = resolve_fit_label_for_row(row, config)
        if fit_label:
            ranking_fit_distribution[fit_label] = ranking_fit_distribution.get(fit_label, 0) + 1
    ranking_policy = dict(config.get("ranking_policy") or {})
    ranking_contract = dict(config.get("ranking_contract") or {})
    baseline_weights = dict(ranking_policy.get("baseline_weights") or {})
    zero_weight_features = [
        feature_name
        for feature_name, weight in baseline_weights.items()
        if float(weight) == 0.0
    ]
    contributing_features = [
        feature_name
        for feature_name, weight in baseline_weights.items()
        if float(weight) > 0.0
    ]
    if ranking_policy.get("active_baseline_mode") == LANGUAGE_ADJUSTED_BASELINE_MODE:
        penalty = float(ranking_policy.get("required_language_gap_max_penalty") or 0.0)
        retained = dict(ranking_contract.get("effective_structured_factor_weights") or {})
        if penalty > 0 and "language_fit" in retained:
            contributing_features.append("required_language_gap_penalty")
        else:
            zero_weight_features.append("required_language_gap_penalty")
    cv_status_counts = {
        "ranked_jobs_total": len(ranked),
        "debug_records_captured": len(cv_generation_debug_records),
        "accepted_count": 0,
        "review_required_count": 0,
        "not_validated_count": 0,
        "blocked_by_reranker_fit_count": 0,
        "skipped_fit_gate_count": 0,
        "analysis_failed_count": 0,
        "validation_failed_count": 0,
        "generation_failed_count": 0,
        "pdf_failed_count": 0,
        "persistence_failed_count": 0,
    }
    for record in cv_generation_debug_records:
        status = str(record.get("status") or "")
        if status == "accepted":
            cv_status_counts["accepted_count"] += 1
        elif status == CV_GENERATION_REVIEW_REQUIRED_STATUS:
            cv_status_counts["review_required_count"] += 1
        elif status == "not_validated":
            cv_status_counts["not_validated_count"] += 1
        elif status == CV_ANALYSIS_BLOCKED_BY_RERANKER_STATUS:
            cv_status_counts["blocked_by_reranker_fit_count"] += 1
        elif status == "skipped_fit_gate":
            cv_status_counts["skipped_fit_gate_count"] += 1
        elif status == "analysis_failed":
            cv_status_counts["analysis_failed_count"] += 1
        elif status == "validation_failed":
            cv_status_counts["validation_failed_count"] += 1
        elif status == "generation_failed":
            cv_status_counts["generation_failed_count"] += 1
        elif status == "pdf_failed":
            cv_status_counts["pdf_failed_count"] += 1
        elif status == "persistence_failed":
            cv_status_counts["persistence_failed_count"] += 1
    enrich_prompt_provenance = get_enrich_prompt_provenance(config)
    ranking_prompt_provenance = _prompt_runtime_metadata(
        config,
        stage_id="ranking",
        prompt_key="ai_score",
    )
    cv_generation_prompt_provenance = _prompt_runtime_metadata(
        config,
        stage_id="cv_generation",
        prompt_key="structured_write",
    )
    enrich_reuse_counts = {
        "reused_rows": sum(
            1 for job in enriched
            if str(job.get("enrich_reuse_status") or "") == REUSED_CACHED_ENRICHMENT_STATUS
        ),
        "fresh_rows": sum(
            1 for job in enriched
            if str(job.get("enrich_reuse_status") or "") == FRESH_ENRICHMENT_STATUS
        ),
        "total_enriched_rows": len(enriched),
    }
    enrich_reuse_metrics = {
        "reused_rows": int(enrich_reuse_counts["reused_rows"]),
        "fresh_rows": int(enrich_reuse_counts["fresh_rows"]),
        "total_rows": int(enrich_reuse_counts["total_enriched_rows"]),
    }
    enrich_reuse_metrics["reuse_rate"] = _safe_rate(
        int(enrich_reuse_metrics["reused_rows"]),
        int(enrich_reuse_metrics["total_rows"]),
    )
    shortlist_embedding_reuse_counts = {
        "embedding_reused_jobs": sum(
            1 for job in passed_jobs
            if str(job.get("embedding_reuse_status") or "") == "reused_cached_embedding"
        ),
        "embedding_fresh_jobs": sum(
            1 for job in passed_jobs
            if str(job.get("embedding_reuse_status") or "") == "fresh_embedding"
        ),
        "embedding_total_jobs": len(passed_jobs),
    }
    shortlist_quality_metrics = _build_shortlist_quality_metrics(
        diagnostics=shortlist_diagnostics,
    )
    ranking_quality_metrics = _build_ranking_quality_metrics(ranking_inputs, config=config)
    ranking_reuse_metrics = {
        "reused_ai_scores": sum(
            1 for row in ai_scores
            if str(row.get("ai_score_reuse_status") or "") == "reused_exact_match"
        ),
        "fresh_ai_scores": sum(
            1 for row in ai_scores
            if str(row.get("ai_score_reuse_status") or "") == "fresh_compute"
        ),
        "total_ai_scores": len(ai_scores),
    }
    cv_generation_quality_metrics = _build_cv_generation_quality_metrics(cv_generation_debug_records)
    cv_generation_reuse_metrics = {
        "reused_rows": sum(
            1 for record in cv_generation_debug_records
            if str(record.get("cv_generation_reuse_status") or "") == "reused_exact_match"
        ),
        "fresh_rows": sum(
            1 for record in cv_generation_debug_records
            if str(record.get("cv_generation_reuse_status") or "") == "fresh_compute"
        ),
        "retained_prior_artifact_rows": sum(
            1 for record in cv_generation_debug_records
            if str(record.get("cv_generation_reuse_status") or "") == "retained_prior_artifact"
        ),
        "total_rows": sum(
            1 for record in cv_generation_debug_records
            if str(record.get("status") or "") in CV_GENERATION_ATTEMPTED_STATUSES
        ),
    }
    cv_generation_reuse_metrics["reuse_rate"] = _safe_rate(
        int(cv_generation_reuse_metrics["reused_rows"]),
        int(cv_generation_reuse_metrics["total_rows"]),
    )
    stages = {
            "normalize": _build_normalize_stage_block_artifacts(
                raw_jobs=raw_jobs,
                normalized=normalized,
                deduplicated_jobs=deduplicated_jobs,
                dedupe_reason_counts=dedupe_reason_counts,
                stage_block_builder=_stage_block,
                sample_rows_builder=_sample_rows,
                job_sample_builder=_job_sample,
                dedupe_reason_label_resolver=lambda reason: _DEDUPE_REASON_LABELS.get(
                    reason,
                    "deduplicated",
                ),
            ),
            "enrich": _build_enrich_stage_block_artifacts(
                normalized=normalized,
                pre_filter_rejected_jobs=pre_filter_rejected_jobs,
                enriched=enriched,
                profile=profile,
                config=config,
                enrich_prompt_provenance=enrich_prompt_provenance,
                enrich_reuse_counts=enrich_reuse_counts,
                enrich_reuse_metrics=enrich_reuse_metrics,
                llm_runtime_observations=enrich_llm_runtime_observations,
                stage_block_builder=_stage_block,
                sample_rows_builder=_sample_rows,
                job_sample_builder=_job_sample,
                extract_job_url=extract_job_url,
                candidate_profile_summary_builder=_candidate_profile_summary,
            ),
            "rule_filter": _build_rule_filter_stage_block_artifacts(
                enriched=enriched,
                passed_jobs=passed_jobs,
                candidate_filter_rejected_jobs=candidate_filter_rejected_jobs,
                grouped_reject_reasons=grouped_reject_reasons,
                grouped_mark_codes=grouped_mark_codes,
                selected_rule_filters=selected_rule_filters,
                stage_block_builder=_stage_block,
                sample_rows_builder=_sample_rows,
                job_sample_builder=_job_sample,
                rule_filter_decision_sample_builder=_rule_filter_decision_sample,
            ),
            "shortlist": _build_shortlist_stage_block_artifacts(
                shortlist_reached=shortlist_reached,
                passed_jobs=passed_jobs,
                raw_shortlist_urls=raw_shortlist_urls,
                raw_shortlist=raw_shortlist,
                shortlist=shortlist,
                audit_rows=shortlist_audit_rows,
                shortlist_diagnostics=shortlist_diagnostics,
                shortlist_admission_manifest=shortlist_admission_manifest,
                shortlist_embedding_reuse_counts=shortlist_embedding_reuse_counts,
                shortlist_candidate_query_components=shortlist_candidate_query_components,
                shortlist_candidate_query_debug=shortlist_candidate_query_debug,
                shortlist_quality_metrics=shortlist_quality_metrics,
                candidate_summary=candidate_summary,
                vector_top_n=vector_top_n,
                stage_block_builder=_stage_block,
                stage_block_not_reached_builder=_stage_block_not_reached,
                sample_rows_builder=_sample_rows,
                sample_strings_builder=_sample_strings,
                job_sample_builder=_job_sample,
                shortlist_row_sample_builder=_shortlist_row_sample,
                extract_job_url=extract_job_url,
                extract_job_title=extract_job_title,
            ),
            "ranking": _build_ranking_stage_block_artifacts(
                ranking_reached=ranking_reached,
                ai_scores=ai_scores,
                ranking_inputs=ranking_inputs,
                ranking_input_diagnostics_by_identity=ranking_input_diagnostics_by_identity,
                ranking_admission_manifest=ranking_admission_manifest,
                ranking_cv_handoffs_by_identity=ranking_cv_handoffs_by_identity,
                ranked=ranked,
                ranked_urls=ranked_urls,
                final_top_n=final_top_n,
                ranking_fit_distribution=ranking_fit_distribution,
                ranking_quality_metrics=ranking_quality_metrics,
                ranking_reuse_metrics=ranking_reuse_metrics,
                ranking_prompt_provenance=ranking_prompt_provenance,
                ranking_policy=ranking_policy,
                ranking_contract=ranking_contract,
                legacy_checkpoint_adaptation_count=sum(
                    1
                    for row in ranking_inputs
                    if row.get("legacy_checkpoint_default_applied")
                ),
                zero_weight_features=zero_weight_features,
                contributing_features=contributing_features,
                profile=profile,
                config=config,
                stage_block_builder=_stage_block,
                stage_block_not_reached_builder=_stage_block_not_reached,
                sample_rows_builder=_sample_rows,
                ranking_row_sample_builder=_ranking_row_sample,
                extract_job_url=extract_job_url,
                ai_score_model_resolver=get_ranking_ai_score_model,
                effective_preferences_resolver=infer_effective_preferences,
                llm_runtime_observations=ranking_llm_runtime_observations,
            ),
            "cv_generation": _build_cv_generation_stage_block_artifacts(
                cv_generation_reached=cv_generation_reached,
                cv_analysis_results=cv_analysis_results,
                cv_generation_debug_records=cv_generation_debug_records,
                cv_status_counts=cv_status_counts,
                cv_generation_quality_metrics=cv_generation_quality_metrics,
                cv_generation_reuse_metrics=cv_generation_reuse_metrics,
                cv_generation_prompt_provenance=cv_generation_prompt_provenance,
                config=config,
                stage_block_builder=_stage_block,
                stage_block_not_reached_builder=_stage_block_not_reached,
                sample_rows_builder=_sample_rows,
                analysis_record_output_sample_builder=_analysis_record_output_sample,
                debug_record_output_sample_builder=_debug_record_output_sample,
                debug_record_changed_sample_builder=_debug_record_changed_sample,
                cv_generation_model_summarizer=_summarize_cv_generation_model,
                cv_generation_provider_summarizer=_summarize_cv_generation_provider,
                cv_generation_model_resolver=get_cv_generation_model,
            ),
    }
    normalized_last_completed_stage = str(last_completed_stage or "").strip()
    if normalized_last_completed_stage in _PIPELINE_STAGE_SET:
        reached_stages = set(completed_pipeline_stages_through(normalized_last_completed_stage))
        for stage_id in PIPELINE_STAGE_SEQUENCE:
            existing_stage = stages.get(stage_id)
            if stage_id not in reached_stages and not (
                isinstance(existing_stage, dict)
                and str(existing_stage.get("status") or "").strip().lower() == "failed"
            ):
                stages[stage_id] = _stage_block_not_reached(stage_id)
    return {
        "schema_version": STAGE_TRANSITION_ARTIFACTS_PIPELINE_SCHEMA_VERSION,
        "stages": stages,
    }
def build_ranking_features(
    shortlist: list[dict[str, Any]],
    ai_scores: list[dict[str, Any]],
    profile: dict[str, Any],
    config: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build canonical ranking-v2 rows from shortlist and AI-score inputs."""
    shortlist_index: dict[str, dict[str, Any]] = {}
    shortlist_by_url: dict[str, list[dict[str, Any]]] = {}
    for row in shortlist:
        for identity_key in job_identity_index_keys(row):
            shortlist_index.setdefault(identity_key, row)
        for identity_key in job_identity_keys(row):
            if identity_key.startswith("url:"):
                shortlist_by_url.setdefault(identity_key, []).append(row)
    ranking_context = dict(config.get("ranking_contract") or {})
    ranking_policy = dict(ranking_context.get("ranking_policy") or {})
    ranking_context["ranking_order_version"] = ranking_order_for_policy(ranking_policy)
    if not ranking_policy:
        raise ValueError("ranking-v2 requires config.ranking_contract")
    candidate_skills = flatten_rankable_skills(profile)
    preference_resolution = infer_effective_preferences(profile, config)
    effective_preferences = dict(preference_resolution["effective_preferences"] or {})
    inferred_preferences = dict(preference_resolution["inferred_preferences"] or {})
    preference_sources = dict(preference_resolution["preference_sources"] or {})

    features: list[dict[str, Any]] = []
    candidate_fit_context = None
    for ai_row in ai_scores:
        position = ai_row.get("_ranking_shortlist_position")
        if type(position) is int:
            if not 0 <= position < len(shortlist):
                continue
            sl_row = shortlist[position]
            if not primary_job_identity_key(sl_row):
                continue  # No durable identity for ranking/handoff; keep the run-local score.
            ai_row = {key: value for key, value in ai_row.items() if key != "_ranking_shortlist_position"}
        else:
            sl_row = next(
                (
                    shortlist_index[identity_key]
                    for identity_key in job_identity_index_keys(ai_row)
                    if identity_key in shortlist_index
                ),
                None,
            )
            if sl_row is None and not any(
                key.startswith(("run:", "fp:")) for key in job_identity_keys(ai_row)
            ):
                url_key = next(
                    (key for key in job_identity_keys(ai_row) if key.startswith("url:")),
                    None,
                )
                matching_rows = shortlist_by_url.get(url_key or "", [])
                if len(matching_rows) == 1:
                    sl_row = matching_rows[0]
        if sl_row is None:
            continue  # not in shortlist — skip

        vector_rank = sl_row.get("vector_rank", sl_row.get("rank"))
        raw_vector_similarity = sl_row.get("vector_similarity", sl_row.get("similarity_score"))
        vector_similarity = float(raw_vector_similarity) if raw_vector_similarity is not None else None
        raw_retrieval_score = sl_row.get("retrieval_score")
        retrieval_score = float(raw_retrieval_score) if raw_retrieval_score is not None else None
        score_state = normalize_score_state(ai_row)
        ranking_source: dict[str, Any] = {
            **sl_row,
            **ai_row,
            **score_state,
        }
        required_skills = list(
            ranking_source.get("required_skills_canonical")
            or ranking_source.get("required_skills")
            or []
        )
        # No flat must-have ratio for experimental source-attested jobs:
        # use the existing missing-factor default rather than presenting a
        # keyword hit as proof of the complete qualified source requirement.
        must_have_match = None if source_attested_skill_mode(ranking_source) else compute_must_have_match(
            required_skills, candidate_skills, config,
            required_skill_entities=ranking_source.get("required_skill_entities"),
        )
        title_relevance = compute_title_relevance(
            extract_job_title(ranking_source),
            str(effective_preferences.get("target_role") or "") or None,
            job_family=str(ranking_source.get("job_family") or "") or None,
            preferred_role_families=effective_preferences.get("role_families") or [],
            config=config,
        )
        seniority_fit = compute_seniority_fit(
            ranking_seniority_for_job(ranking_source),
            str(effective_preferences.get("seniority_target") or "") or None,
            config,
        )
        preference_fit_details = compute_declared_preference_fit_details(
            ranking_source,
            effective_preferences,
            config,
        )
        fit_factor_results = dict(ranking_source.get("fit_factor_results") or {})
        language_result = dict(fit_factor_results.get("language_fit") or {})
        # Screening defers compound aliases to avoid flattening eligibility.
        # Recover only a verified, homogeneous language group for ranking,
        # leaving the saved screening decision and hard-gate behavior intact.
        if (language_result.get("mode") == "ranking_only"
            and dict(dict(language_result.get("evaluation") or {}).get("evidence") or {}).get("deferred_language_aliases")
            and isinstance(config.get("eligibility_policy"), dict)):
            if candidate_fit_context is None:
                candidate_fit_context = build_candidate_fit_context(profile, valid_work_modes=list(config.get("valid_location_types") or []))
            recovered = recover_ranking_language_factor(language_result, ranking_source.get("language_requirements"),
                ranking_source.get("mandatory_clauses"), candidate_fit_context, config["eligibility_policy"])
            if recovered is not language_result:
                language_result = recovered
                fit_factor_results["language_fit"] = recovered
                ranking_source["fit_factor_results"] = fit_factor_results
        language_evaluation = dict(language_result.get("evaluation") or {})
        language_gap = (dict(language_evaluation.get("evidence") or {}).get("required_language_gap_fraction")
                        if language_result.get("ranking_enabled") is True else None)
        structured_factors = {
            "must_have_match": must_have_match,
            "title_relevance": title_relevance,
            "seniority_fit": seniority_fit,
            "declared_preference_fit": float(preference_fit_details["score"]),
            "location_fit": dict(fit_factor_results.get("location_fit") or {}).get("ranking_value"),
            "language_fit": dict(fit_factor_results.get("language_fit") or {}).get("ranking_value"),
        }
        baseline_result = build_baseline_result(
            holistic_ai_fit=score_state["ai_score"],
            structured_factors=structured_factors,
            context=ranking_context,
            holistic_score_status=score_state["score_status"],
            holistic_failure_code=score_state["failure_code"],
            required_language_gap_fraction=language_gap,
        )

        feature: dict[str, Any] = {
            **ranking_source,
            "vector_rank": int(vector_rank or 0),
            "vector_similarity": vector_similarity,
            "retrieval_score": retrieval_score,
            **baseline_result,
            "declared_preference_fit_components": preference_fit_details["components"],
            "declared_preference_fit_match_details": preference_fit_details["match_details"],
            "declared_preference_fit_weights": preference_fit_details["weights"],
            "effective_preferences": effective_preferences,
            "inferred_preferences": inferred_preferences,
            "preference_sources": preference_sources,
            "eligibility_policy_fingerprint": ranking_source.get("eligibility_policy_fingerprint")
            or config.get("eligibility_policy_fingerprint"),
        }
        for retired_key in ("fit_label", "final_score", "final_rank", "preference_fit"):
            feature.pop(retired_key, None)
        features.append(feature)

    return features


# ── orchestrator ──────────────────────────────────────────────────────────────

def run_pipeline(
    jobs_path: str,
    config_path: str = ".env.yaml",
    reporter: object = None,  # Optional[PipelineReporter] — avoids circular import
    config: dict | None = None,  # If provided, skips load_config(config_path)
    run_id: str | None = None,
    run_job_ids: list[str] | None = None,
    cancellation_check: Callable[[], bool] | None = None,
    start_stage: str | None = None,
    stop_after_stage: str | None = None,
    checkpoint_payload: dict[str, Any] | None = None,
    reuse_snapshots: dict[str, Any] | None = None,
    stage_progress_callback: Callable[[dict[str, Any]], None] | None = None,
    defer_reuse_publication: bool = False,
    embedding_credential_store_only: bool = False,
) -> dict[str, Any]:
    """Run the full FitCV candidate pipeline end-to-end.

    @capability bounded_parallel_enrichment.pre-enrichment-global-filters-run-first
    @capability cv_system.fit-gate-resolution
    @capability cv_system.exact-match-late-stage-reuse

    Parameters
    ----------
    reporter:
        Optional PipelineReporter instance injected by the control-plane worker.
        When provided, stage events are emitted to pipeline_run_events in sqlite-backed run storage.
        When None, no events are emitted (normal CLI / test usage).
    config:
        Optional pre-built config dict. When provided, `config_path` is ignored.
        Used by the worker to inject the effective settings snapshot stored at
        trigger time. When None, config is loaded from `config_path` as usual.
    run_id:
        Optional externally provided run ID. When present, it is treated as the
        canonical identifier for summaries, events, and persisted records.
    run_job_ids:
        Optional source-order control-plane identities for managed runs.
    defer_reuse_publication:
        Return eligible ranking reuse entries to the owning executor for publication
        after its durable run or checkpoint commit. Direct calls also defer when the
        current durable run state is not yet eligible.

    Returns
    -------
    dict with keys:
        run_id          : UUID4 of this run
        total_jobs      : number of raw jobs ingested
        passed_filter   : number of jobs that passed rule filtering
        ranked          : number of jobs in the final shortlist
        cvs_generated   : number of successfully generated + validated CVs
        ranking_reuse_publication_status: publication state for fresh ranking entries
        _deferred_reusable_stage_entries: entries still pending durable eligibility
    """
    # Capture the complete settings snapshot at run entry. Control-plane settings
    # updates then affect a later run instead of changing consumers mid-execution.
    config = _capture_run_config(config, config_path)
    if embedding_credential_store_only:
        config["_embedding_credential_store_only"] = True
    if cancellation_check is not None:
        config["_embedding_cancellation_event"] = cancellation_check
    pipeline_store = PipelineStore(
        load_raw_jobs_fn=load_raw_jobs,
        load_candidate_profile_fn=load_candidate_profile,
        lookup_reusable_structured_jobs_fn=lookup_reusable_structured_jobs,
        load_structured_jobs_fn=load_structured_jobs,
        load_run_structured_jobs_fn=load_run_structured_jobs,
        store_filter_results_fn=store_filter_results,
        embed_and_store_jobs_fn=embed_and_store_jobs,
        store_shortlist_fn=store_shortlist,
        store_final_ranking_fn=store_final_ranking,
        store_cv_version_fn=store_cv_version,
    )
    run_id = run_id or create_run_id()
    with local_trace_scope("fitcv.run_pipeline", run_id=run_id):
        start_stage = _canonical_resume_start_stage(
            requested_start_stage=start_stage,
            checkpoint_payload=checkpoint_payload,
            run_id=run_id,
            config=config,
        ) or PIPELINE_STAGE_SEQUENCE[0]
        stop_after_stage = _validate_pipeline_stage_name(stop_after_stage)
        if stop_after_stage is not None:
            if PIPELINE_STAGE_SEQUENCE.index(stop_after_stage) < PIPELINE_STAGE_SEQUENCE.index(start_stage):
                raise ValueError(
                    f"stop_after_stage {stop_after_stage!r} cannot precede start_stage {start_stage!r}"
                )
        logger.info("Pipeline run started [run_id=%s]", run_id)
        if reporter is not None:
            reporter.emit("pipeline_start", "info", f"Run started [run_id={run_id}]")  # type: ignore[union-attr]
        state = _restore_pipeline_state(
            run_id=run_id,
            checkpoint_payload=checkpoint_payload,
            config=config,
        )
        effective_strategy = _validate_checkpoint_retrieval_strategy(state)
        normalized_reuse_snapshots = _normalize_late_stage_reuse_snapshots(reuse_snapshots)
        raw_jobs = list(state["raw_jobs"])
        normalized = list(state["normalized"])
        deduplicated_jobs = list(state["deduplicated_jobs"])
        pre_filter_rejected_jobs = list(state["pre_filter_rejected_jobs"])
        enriched = list(state["enriched"])
        enrich_llm_runtime_observations = list(state["enrich_llm_runtime_observations"])
        passed_jobs = list(state["passed_jobs"])
        candidate_filter_rejected_jobs = list(state["candidate_filter_rejected_jobs"])
        raw_shortlist = list(state["raw_shortlist"])
        shortlist = list(state["shortlist"])
        shortlist_diagnostics = dict(state.get("shortlist_diagnostics") or {})
        shortlist_admission_manifest = dict(state.get("shortlist_admission_manifest") or {})
        shortlist_audit_rows = list(
            state.get("_shortlist_audit_rows")
            or shortlist_admission_manifest.get("audit_sample")
            or []
        )
        ai_scores = list(state["ai_scores"])
        ranking_llm_runtime_observations = list(state["ranking_llm_runtime_observations"])
        ranking_inputs = list(state["ranking_inputs"])
        ranking_input_diagnostics_by_identity = dict(
            state.get("ranking_input_diagnostics_by_identity") or {}
        )
        ranked = list(state["ranked"])
        cv_analysis_results = list(state["cv_analysis_results"])
        results: list[dict[str, Any]] = list(state["cv_results"])
        cv_generation_debug_records: list[dict[str, Any]] = list(state["cv_generation_debug_records"])
        profile: dict[str, Any] | None = None
        candidate_skill_names: list[str] = []
        candidate_summary = ""
        candidate_query_components: dict[str, Any] = {}
        candidate_query_debug: dict[str, Any] = {}
        vector_top_n = pipeline_int(config, "vector_search_top_n", default=0)
        final_top_n = pipeline_int(config, "final_top_n", default=0)

        if PIPELINE_STAGE_SEQUENCE.index(start_stage) <= PIPELINE_STAGE_SEQUENCE.index("normalize"):
            with local_trace_scope("pipeline.normalize", run_id=run_id):
                raw_jobs = parse_jobs_file(jobs_path)
                normalization_jobs = raw_jobs
                if run_job_ids is not None:
                    if len(run_job_ids) != len(raw_jobs):
                        raise ValueError("run_job_ids_count_mismatch")
                    normalization_jobs = [
                        {**job, "run_job_id": str(run_job_id)}
                        for job, run_job_id in zip(raw_jobs, run_job_ids)
                    ]
                normalized = normalize_batch(normalization_jobs)
                _normalized_with_exclusions, deduplicated_jobs = normalize_batch_with_exclusions(normalization_jobs)
                if reporter is not None:
                    reporter.emit(  # type: ignore[union-attr]
                        "layer1_normalize",
                        "info",
                        f"Normalization dedupe: kept {len(normalized)} of {len(raw_jobs)} jobs, removed {len(deduplicated_jobs)} duplicate(s)",
                    )

                raw_rows = prepare_raw_rows(raw_jobs)
                pipeline_store.load_raw_jobs(raw_rows, config)
                state["raw_jobs"] = raw_jobs
                state["normalized"] = normalized
                state["deduplicated_jobs"] = deduplicated_jobs
            stage_boundary_result = _handle_stage_boundary(
                run_id=run_id,
                last_completed_stage="normalize",
                stop_after_stage=stop_after_stage,
                state=state,
                profile=None,
                config=config,
                vector_top_n=vector_top_n,
                candidate_summary=candidate_summary,
                candidate_query_components=candidate_query_components,
                candidate_query_debug=candidate_query_debug,
                final_top_n=final_top_n,
                stage_progress_callback=stage_progress_callback,
            )
            if stage_boundary_result is not None:
                return stage_boundary_result

        normalized = list(state["normalized"])

        if PIPELINE_STAGE_SEQUENCE.index(start_stage) <= PIPELINE_STAGE_SEQUENCE.index("enrich"):
            with local_trace_scope("pipeline.enrich", run_id=run_id):
                enrich_concurrency = _enrich_stage_concurrency(config)
                global_settings = resolve_global_prefilter_settings(config)
                pre_filter = apply_pre_enrichment_global_filters(normalized, global_settings)
                pre_filter_passed_urls: set[str] = set(pre_filter["passed"])
                surviving_normalized = [
                    j for j in normalized
                    if str(j.get("job_url", "")) in pre_filter_passed_urls
                ]
                pre_filter_rejected_jobs = list(pre_filter["rejected"])
                if reporter is not None:
                    n_pre_rejected = len(normalized) - len(surviving_normalized)
                    reporter.emit(  # type: ignore[union-attr]
                        "layer1b_pre_filter", "info",
                        f"Pre-enrichment filter: {len(surviving_normalized)} pass, {n_pre_rejected} rejected",
                    )

                if cancellation_check and cancellation_check():
                    raise PipelineCancelled("Cancelled before enrichment")
                enriched, fresh_enriched_rows = _enrich_jobs_with_reuse(
                    surviving_normalized,
                    config,
                    pipeline_store=pipeline_store,
                    incremental_save_run_id=run_id,
                    runtime_observations=enrich_llm_runtime_observations,
                    cancellation_check=cancellation_check,
                    heartbeat_callback=(
                        (lambda payload: reporter.emit(  # type: ignore[union-attr]
                            "enrich_heartbeat",
                            "info",
                            "Enrich in progress",
                            {
                                **dict(payload or {}),
                                "configured_concurrency": int(enrich_concurrency),
                                "enrich_concurrency_effective": _effective_stage_concurrency(
                                    enrich_concurrency,
                                    int((payload or {}).get("fresh_jobs_total") or 0),
                                ),
                            },
                        ))
                        if reporter is not None else None
                    ),
                )
                reused_count = sum(
                    1 for row in enriched
                    if str(row.get("enrich_reuse_status") or "") == REUSED_CACHED_ENRICHMENT_STATUS
                )
                fresh_count = sum(
                    1 for row in enriched
                    if str(row.get("enrich_reuse_status") or "") == FRESH_ENRICHMENT_STATUS
                )
                if reporter is not None:
                    reporter.emit(  # type: ignore[union-attr]
                        "layer1_jobs", "info",
                        (
                            f"Ingested {len(raw_jobs)} jobs, enriched {len(enriched)} "
                            f"(after pre-filter; fresh={fresh_count}, reused={reused_count})"
                        ),
                    )
                state["pre_filter_rejected_jobs"] = pre_filter_rejected_jobs
                state["enriched"] = enriched
                state["enrich_llm_runtime_observations"] = enrich_llm_runtime_observations
            stage_boundary_result = _handle_stage_boundary(
                run_id=run_id,
                last_completed_stage="enrich",
                stop_after_stage=stop_after_stage,
                state=state,
                profile=None,
                config=config,
                vector_top_n=vector_top_n,
                candidate_summary=candidate_summary,
                candidate_query_components=candidate_query_components,
                candidate_query_debug=candidate_query_debug,
                final_top_n=final_top_n,
                stage_progress_callback=stage_progress_callback,
            )
            if stage_boundary_result is not None:
                return stage_boundary_result

        pre_filter_rejected_jobs = list(state["pre_filter_rejected_jobs"])
        enriched = list(state["enriched"])

        if PIPELINE_STAGE_SEQUENCE.index(start_stage) <= PIPELINE_STAGE_SEQUENCE.index("rule_filter"):
            with local_trace_scope("pipeline.rule_filter", run_id=run_id):
                runtime_profile_json: str | None = (
                    config.get("runtime_inputs", {}).get("candidate_profile_json")
                )
                if runtime_profile_json:
                    profile = load_profile_json_text(runtime_profile_json)
                else:
                    profile_path: str = str(config["paths"]["candidate_profile"])
                    profile = load_profile_yaml(profile_path)
                pipeline_store.load_candidate_profile(profile, config)
                candidate_skill_names = flatten_skills(profile)
                if reporter is not None:
                    reporter.emit("layer2_candidate", "info", "Candidate profile loaded")  # type: ignore[union-attr]

                candidate_fit_context = build_candidate_fit_context(
                    profile,
                    valid_work_modes=list(config.get("valid_location_types") or []),
                )
                filter_result = apply_rule_filters(
                    enriched,
                    profile["preferences"],
                    config,
                    candidate_fit_context=candidate_fit_context,
                    candidate_profile=profile,
                )
                combined_filter_result = {
                    "passed": filter_result["passed"],
                    "passed_records": filter_result.get("passed_records", []),
                    "rejected": pre_filter_rejected_jobs + filter_result["rejected"],
                }
                passed_jobs = merge_passed_filter_records(enriched, filter_result)
                candidate_filter_rejected_jobs = list(filter_result["rejected"])
                state["recall_safe_evaluation_pool"] = build_recall_safe_evaluation_pool(
                    enriched,
                    passed_jobs,
                    candidate_filter_rejected_jobs,
                )
                pipeline_store.store_filter_results(combined_filter_result, run_id, config)
                if reporter is not None:
                    reporter.emit("layer3_filter", "info", f"{len(passed_jobs)} passed rule filter")  # type: ignore[union-attr]
                state["passed_jobs"] = passed_jobs
                state["candidate_filter_rejected_jobs"] = candidate_filter_rejected_jobs
                state["recall_safe_evaluation_pool"] = build_recall_safe_evaluation_pool(
                    enriched,
                    passed_jobs,
                    candidate_filter_rejected_jobs,
                )
            stage_boundary_result = _handle_stage_boundary(
                run_id=run_id,
                last_completed_stage="rule_filter",
                stop_after_stage=stop_after_stage,
                state=state,
                profile=profile,
                config=config,
                vector_top_n=vector_top_n,
                candidate_summary=candidate_summary,
                candidate_query_components=candidate_query_components,
                candidate_query_debug=candidate_query_debug,
                final_top_n=final_top_n,
                stage_progress_callback=stage_progress_callback,
            )
            if stage_boundary_result is not None:
                return stage_boundary_result
        else:
            runtime_profile_json = config.get("runtime_inputs", {}).get("candidate_profile_json")
            if runtime_profile_json:
                profile = load_profile_json_text(runtime_profile_json)
            else:
                profile_path = str(config["paths"]["candidate_profile"])
                profile = load_profile_yaml(profile_path)
            candidate_skill_names = flatten_skills(profile)

        converged_profile = converge_candidate_profile_for_runtime(profile or {})
        evidence_projection = build_evidence_projection(converged_profile)
        shared_candidate_identity = _build_candidate_reuse_identity(
            converged_profile or profile,
            evidence_projection,
        )
        ranking_reuse_context: _PreparedStageReuseContext | None = None
        deferred_ranking_reusable_entries: list[dict[str, Any]] = []
        passed_jobs = list(state["passed_jobs"])
        candidate_filter_rejected_jobs = list(state["candidate_filter_rejected_jobs"])
        passed_job_urls = [extract_job_url(job) for job in passed_jobs if extract_job_url(job)]

        if PIPELINE_STAGE_SEQUENCE.index(start_stage) <= PIPELINE_STAGE_SEQUENCE.index("shortlist"):
            with local_trace_scope("pipeline.shortlist", run_id=run_id):
                if cancellation_check is not None and cancellation_check():
                    raise PipelineCancelled("Cancelled before shortlist retrieval")
                if resolve_shortlist_strategy(config) == "core_pareto_evidence_v1":
                    evaluation_pool = list(state.get("recall_safe_evaluation_pool") or passed_jobs)
                    with requirement_shortlist_progress(reporter, config, evaluation_pool) as progress:
                        raw_shortlist, _, _, _ = _execute_requirement_aware_shortlist_stage(
                            run_id=run_id,
                            state=state,
                            profile=profile,
                            passed_jobs=evaluation_pool,
                            config=config,
                            reporter=reporter,
                            pipeline_store=pipeline_store,
                            cancellation_check=cancellation_check,
                            cancellation_error_cls=PipelineCancelled,
                            progress=progress,
                        )
                    if cancellation_check is not None and cancellation_check():
                        raise PipelineCancelled("Cancelled before storing shortlist")
                    pipeline_store.store_shortlist(raw_shortlist, config)
                    shortlist = list(state.get("shortlist") or raw_shortlist)
                    shortlist_audit_rows = []
                    shortlist_diagnostics = dict(state.get("shortlist_diagnostics") or {})
                    candidate_query_record = {}
                else:
                    effective_strategy = resolve_retrieval_strategy(config)
                    raw_shortlist_result = run_tracked_vector_shortlist(
                        profile, passed_jobs, config, strategy=effective_strategy, top_n=vector_top_n,
                        reporter=reporter, embed_jobs=pipeline_store.embed_and_store_jobs,
                        run_vector_search=run_vector_search, cancellation_check=cancellation_check,
                        cancellation_error_cls=PipelineCancelled,
                    )
                    raw_shortlist = list(raw_shortlist_result.get("production_rows") or [])
                    shortlist_audit_rows = list(raw_shortlist_result.get("audit_rows") or [])
                    shortlist_diagnostics = dict(raw_shortlist_result.get("diagnostics") or {})
                    candidate_query_record = dict(raw_shortlist_result.get("candidate_query") or {})
                    if resolve_shortlist_shadow_enabled(config):
                        evaluation_pool = list(state.get("recall_safe_evaluation_pool") or passed_jobs)
                        if effective_strategy != "lexical_v1":
                            embed_shadow_evaluation_pool(
                                passed_jobs,
                                evaluation_pool,
                                config,
                                pipeline_store.embed_and_store_jobs,
                            )
                        shadow_legacy_result = run_vector_search(
                            profile,
                            [str(job.get("job_url") or "") for job in evaluation_pool],
                            config,
                            top_n=vector_top_n,
                            structured_jobs=evaluation_pool,
                            requested_strategy=effective_strategy,
                        )
                        shadow_state: dict[str, Any] = {}
                        _execute_requirement_aware_shortlist_stage(
                            run_id=run_id,
                            state=shadow_state,
                            profile=profile,
                            passed_jobs=evaluation_pool,
                            config=_requirement_aware_shadow_config(config),
                            reporter=None,
                            pipeline_store=SimpleNamespace(store_shortlist=lambda rows, config: None),
                            cancellation_check=cancellation_check,
                            cancellation_error_cls=PipelineCancelled,
                            persist=False,
                        )
                        shadow_manifest = dict(shadow_state.get("shortlist_admission_manifest") or {})
                        legacy_shadow_ids = {
                            str(row.get("job_url") or "")
                            for row in shadow_legacy_result.get("production_rows") or []
                        }
                        requirement_shadow_ids = {
                            str(row.get("job_url") or "")
                            for row in shadow_state.get("shortlist") or []
                        }
                        shortlist_diagnostics["shadow"] = {
                            "authoritative": False,
                            "evaluation_pool_source": "state.recall_safe_evaluation_pool"
                            if state.get("recall_safe_evaluation_pool")
                            else "legacy_passed_jobs",
                            "evaluation_pool_id": shadow_manifest.get("evaluation_pool_id"),
                            "assessment_fingerprint": (shadow_state.get("shortlist_diagnostics") or {}).get(
                                "assessment_fingerprint"
                            ),
                            "legacy_admitted": len(legacy_shadow_ids),
                            "requirement_aware_admitted": len(requirement_shadow_ids),
                            "disagreement_count": len(legacy_shadow_ids ^ requirement_shadow_ids),
                            "legacy_excluded": sum(1 for row in evaluation_pool if row.get("legacy_excluded")),
                        }
                from fitcv.vector_search import (
                    build_candidate_query_components,
                    build_candidate_query_embedding_contract_fingerprint,
                    build_candidate_query_signature_record,
                    build_candidate_query_text,
                )

                candidate_query_components = dict(
                    candidate_query_record.get("components") or build_candidate_query_components(profile, config)
                )
                candidate_summary = str(
                    candidate_query_record.get("text") or build_candidate_query_text(profile, config)
                )
                signature_record = build_candidate_query_signature_record(candidate_query_components)
                contract_record = build_candidate_query_embedding_contract_fingerprint(config)
                components_hash = hashlib.sha256(
                    json.dumps(candidate_query_components, sort_keys=True, ensure_ascii=False).encode("utf-8")
                ).hexdigest()
                canonical_text_hash = hashlib.sha256(candidate_summary.encode("utf-8")).hexdigest()
                candidate_query_debug = {
                    "candidate_query_reuse_status": str(
                        candidate_query_record.get("candidate_query_reuse_status") or ""
                    ),
                    "candidate_query_signature": str(
                        candidate_query_record.get("candidate_query_signature") or signature_record["signature"]
                    ),
                    "candidate_query_contract_fingerprint": str(
                        candidate_query_record.get("candidate_query_contract_fingerprint")
                        or contract_record["fingerprint"]
                    ),
                    "components_hash": components_hash,
                    "canonical_text_hash": canonical_text_hash,
                }
                shortlist_fail_fast = bool((config.get("pipeline", {}) or {}).get("shortlist_fail_fast_empty_raw_hits", False))
                if shortlist_fail_fast and passed_jobs and not raw_shortlist:
                    raise RuntimeError(
                        "Vector shortlist returned zero raw hits for non-empty passed jobs; fail-fast guard active"
                    )
                if resolve_shortlist_strategy(config) != "core_pareto_evidence_v1":
                    shortlist = _materialize_scoring_shortlist(raw_shortlist, passed_jobs)
                    pipeline_store.store_shortlist(shortlist, config)
                raw_shortlist_urls = set(unique_job_urls(raw_shortlist))
                shortlist_urls = set(unique_job_urls(shortlist))
                requirement_aware_admission = shortlist_diagnostics.get("shortlist_strategy") == "core_pareto_evidence_v1"
                admission_rows = list((state.get("shortlist_admission_manifest") or {}).get("rows") or []) if requirement_aware_admission else []
                for input_index, job in enumerate(passed_jobs):
                    if requirement_aware_admission:
                        continue
                    job_url = str(job.get("job_url") or "").strip()
                    shortlist_row = next(
                        (row for row in shortlist if str(row.get("job_url") or "").strip() == job_url),
                        None,
                    )
                    admission_rows.append(
                        {
                            "identity": primary_job_identity_key(job) or job_url,
                            "job_url": job_url,
                            "input_index": input_index,
                            "shortlist_status": "shortlist_admitted" if job_url in shortlist_urls else "not_admitted" if requirement_aware_admission else "not_returned_in_raw_hits",
                            "raw_hit_present": job_url in raw_shortlist_urls,
                            "admission_order": next(
                                (index for index, row in enumerate(shortlist) if str(row.get("job_url") or "").strip() == job_url),
                                None,
                            ),
                            "shortlist_origin": str((shortlist_row or {}).get("shortlist_origin") or ""),
                            "retrieval_strategy": str((shortlist_row or {}).get("retrieval_strategy") or shortlist_diagnostics.get("effective_strategy") or ""),
                            "vector_rank": (shortlist_row or {}).get("vector_rank"),
                            "vector_similarity": (shortlist_row or {}).get("vector_similarity"),
                            "lexical_rank": (shortlist_row or {}).get("lexical_rank"),
                            "lexical_score": (shortlist_row or {}).get("lexical_score"),
                            "requested_strategy": shortlist_diagnostics.get("requested_strategy"),
                            "effective_strategy": shortlist_diagnostics.get("effective_strategy"),
                            "fusion_fingerprint": shortlist_diagnostics.get("fusion_fingerprint"),
                            "admission_reason": str((shortlist_row or {}).get("admission_reason") or ("within_fused_cutoff" if job_url in shortlist_urls else "")) or None,
                            "exclusion_reason": (
                                str((shortlist_row or {}).get("exclusion_reason") or "capacity_exceeded") if requirement_aware_admission else "after_fused_cutoff" if job_url in raw_shortlist_urls else "not_returned_in_raw_hits"
                            ) if job_url not in shortlist_urls else None,
                            "shortlist_strategy": shortlist_diagnostics.get("shortlist_strategy") or "legacy_retrieval_v1",
                            "eligibility_policy": shortlist_diagnostics.get("eligibility_policy") or "legacy_production_v1",
                            "evaluation_pool_id": shortlist_diagnostics.get("evaluation_pool_id") or shortlist_diagnostics.get("decision_fingerprint"),
                            "admission_capacity": shortlist_diagnostics.get("admission_capacity") or 50,
                            "pareto_front": (shortlist_row or {}).get("pareto_front"),
                            "admission_rank": (shortlist_row or {}).get("admission_rank"),
                            "coverage": (shortlist_row or {}).get("coverage"),
                        }
                    )
                pipeline_store.store_shortlist_admission_ledger(
                    admission_rows,
                    shortlist_diagnostics,
                    run_id,
                    config,
                )
                state["shortlist_admission_manifest"] = {
                    **((state.get("shortlist_admission_manifest") or {}) if requirement_aware_admission else {}),
                    "contract_version": "shortlist_admission_manifest_v2" if requirement_aware_admission else "shortlist_admission_manifest_v1",
                    "strategy": shortlist_diagnostics.get("shortlist_strategy") or "legacy_retrieval_v1",
                    "eligibility_policy": shortlist_diagnostics.get("eligibility_policy") or "legacy_production_v1",
                    "evaluation_pool_id": shortlist_diagnostics.get("evaluation_pool_id") or shortlist_diagnostics.get("decision_fingerprint"),
                    "admission_capacity": shortlist_diagnostics.get("admission_capacity") or 50,
                    "assessment_fingerprint": shortlist_diagnostics.get("assessment_fingerprint"),
                    "counts": {
                        "eligible": len(passed_jobs),
                        "raw_retrieved": 0 if requirement_aware_admission else len(raw_shortlist_urls),
                        "admitted": len(shortlist_urls),
                        "not_admitted": sum(
                            1 for row in admission_rows if row["shortlist_status"] == "not_admitted"
                        ) if requirement_aware_admission else 0,
                        "not_returned": 0 if requirement_aware_admission else sum(
                            1 for row in admission_rows if row["shortlist_status"] != "shortlist_admitted"
                        ),
                    },
                    "retrieval": {
                        "requested_strategy": shortlist_diagnostics.get("requested_strategy"),
                        "effective_strategy": shortlist_diagnostics.get("effective_strategy"),
                        "fallback_reason": shortlist_diagnostics.get("fallback_reason"),
                        "fusion_fingerprint": shortlist_diagnostics.get("fusion_fingerprint"),
                    },
                    "rows": admission_rows,
                }
                if reporter is not None:
                    shortlist_message = (
                        f"Requirement-aware shortlist: {len(shortlist_urls)} admitted"
                        if requirement_aware_admission
                        else f"Vector shortlist: {len(raw_shortlist_urls)} raw hits"
                    )
                    reporter.emit("layer3_shortlist", "info", shortlist_message)  # type: ignore[union-attr]
                state["raw_shortlist"] = raw_shortlist
                state["shortlist"] = shortlist
                state["shortlist_diagnostics"] = shortlist_diagnostics
                state["_shortlist_audit_rows"] = shortlist_audit_rows
                state["candidate_query_debug"] = candidate_query_debug
            stage_boundary_result = _handle_stage_boundary(
                run_id=run_id,
                last_completed_stage="shortlist",
                stop_after_stage=stop_after_stage,
                state=state,
                profile=profile,
                config=config,
                vector_top_n=vector_top_n,
                candidate_summary=candidate_summary,
                candidate_query_components=candidate_query_components,
                candidate_query_debug=candidate_query_debug,
                final_top_n=final_top_n,
                stage_progress_callback=stage_progress_callback,
            )
            if stage_boundary_result is not None:
                return stage_boundary_result

        raw_shortlist = list(state["raw_shortlist"])
        shortlist = list(state["shortlist"])
        shortlist_admission_manifest = dict(state.get("shortlist_admission_manifest") or {})
        shortlist_audit_rows = list(
            state.get("_shortlist_audit_rows")
            or shortlist_admission_manifest.get("audit_sample")
            or []
        )
        shortlist_diagnostics = dict(state.get("shortlist_diagnostics") or {})
        candidate_query_debug = dict(state.get("candidate_query_debug") or candidate_query_debug)
        if not candidate_query_components or not candidate_summary:
            from fitcv.vector_search import build_candidate_query_components, build_candidate_query_text

            candidate_query_components = build_candidate_query_components(profile, config)
            candidate_summary = build_candidate_query_text(profile, config)

        if PIPELINE_STAGE_SEQUENCE.index(start_stage) <= PIPELINE_STAGE_SEQUENCE.index("ranking"):
            ranking_concurrency = _ranking_stage_concurrency(config)
            ranking_reuse_context = _prepare_stage_reuse_context(
                config,
                stage="ranking",
                profile=profile,
                evidence_projection=evidence_projection,
                candidate_identity=shared_candidate_identity,
                stop_after_stage=stop_after_stage,
            )
            ranking_batch_size = _resolve_ranking_reuse_batch_size(config)
            effective_ranking_reuse_index: Mapping[str, dict[str, Any]] = (
                _IndexedRankingReuseMapping(
                    snapshot_rows=normalized_reuse_snapshots["ranking_ai_scores"],
                    reuse_context=ranking_reuse_context,
                    lookup_fn=lookup_reusable_stage_results,
                    batch_size=ranking_batch_size,
                )
                if ranking_reuse_context.enabled
                else {}
            )
            ai_scores, ranking_inputs = execute_ranking_stage(
                run_id=run_id,
                state=state,
                shortlist=shortlist,
                candidate_summary=candidate_summary,
                profile=profile or {},
                config=config,
                final_top_n=final_top_n,
                reporter=None,
                pipeline_store=pipeline_store,
                cancellation_check=cancellation_check,
                cancellation_error_cls=PipelineCancelled,
                ranking_ai_score_reuse_index=effective_ranking_reuse_index,
                build_ai_score_input_fingerprint=build_ai_score_input_fingerprint,
                extract_job_url=extract_job_url,
                run_ai_scoring=run_ai_scoring,
                build_ranking_features=build_ranking_features,
                rank_jobs=rank_jobs,
                profile_for_projection=converged_profile,
                evidence_projection=evidence_projection,
                runtime_observation_callback=ranking_llm_runtime_observations.append,
                build_reuse_decision_callback=build_reuse_decision,
                resolve_llm_routing_callback=resolve_llm_routing,
                prefetch_ranking_reuse=(
                    effective_ranking_reuse_index.prefetch
                    if isinstance(effective_ranking_reuse_index, _IndexedRankingReuseMapping)
                    else None
                ),
            )
            if cancellation_check is not None and cancellation_check():
                raise PipelineCancelled("Cancelled before publishing ranking results")
            should_persist_stage_reuse = bool(
                str(os.environ.get("FITCV_CP_SQLITE_PATH") or "").strip()
                or run_job_ids is not None
                or getattr(store_final_ranking, "__module__", "") == "fitcv.ranking"
            )
            if should_persist_stage_reuse and ranking_reuse_context.candidate_identity:
                reusable_entries: list[dict[str, Any]] = []
                for row in ai_scores:
                    if str(row.get("ai_score_reuse_status") or "") not in {
                        "fresh_compute",
                        "reuse_disabled",
                    }:
                        continue
                    fp = str(row.get("ai_score_input_fingerprint") or "").strip()
                    if not fp or normalize_score_state(row)["score_status"] != SCORE_STATUS_VALID:
                        continue
                    reusable_entries.append(
                        {
                            "stage_id": ranking_reuse_context.reuse_stage_id,
                            "input_fingerprint": fp,
                            "candidate_identity": ranking_reuse_context.candidate_identity,
                            "config_fingerprint": ranking_reuse_context.config_fingerprint,
                            "policy_fingerprint": ranking_reuse_context.policy_fingerprint,
                            "scope": ranking_reuse_context.publish_scope,
                            "source_run_id": run_id,
                            "result_status": "valid",
                            "payload": row,
                        }
                    )
                if reusable_entries:
                    deferred_ranking_reusable_entries = reusable_entries
            reused_ai_count = sum(
                1
                for row in ai_scores
                if str(row.get("ai_score_reuse_status") or "") == "reused_exact_match"
            )
            fresh_ai_count = sum(
                1
                for row in ai_scores
                if str(row.get("ai_score_reuse_status") or "") == "fresh_compute"
            )
            fresh_scoring_count = sum(
                1
                for row in ai_scores
                if str(row.get("ai_score_reuse_status") or "")
                in {"fresh_compute", "reuse_disabled"}
            )
            ranking_effective_concurrency = _effective_stage_concurrency(
                ranking_concurrency,
                fresh_scoring_count,
            )
            ranked = list(state["ranked"])
            score_result_counts = ranking_score_result_counts(ai_scores)
            if reporter is not None:
                reporter.emit(  # type: ignore[union-attr]
                    "layer3_ai_score",
                    "info",
                    f"AI scoring finished: {score_result_counts['ai_score_valid_count']}/{len(ai_scores)} valid scores",
                    _bounded_event_payload(
                        event_name="ranking_ai_scored",
                        event_family="summary",
                        source_stage="ranking",
                        event_status="completed",
                        output_snapshot={
                            "ai_scored_jobs": len(ai_scores),  # legacy result-row count
                            **score_result_counts,
                            "configured_concurrency": ranking_concurrency,
                            "ranking_concurrency_effective": ranking_effective_concurrency,
                            "score_state_diagnostics": _build_ranking_score_state_diagnostics(
                                ai_scores,
                                max_items=100,
                            ),
                        },
                        artifact_refs={"stage_id": "ranking"},
                    ),
                )
                reporter.emit(  # type: ignore[union-attr]
                    "layer3_ranking",
                    "info",
                    f"Final ranking: top {len(ranked)} jobs",
                    _bounded_event_payload(
                        event_name="ranking_completed",
                        event_family="summary",
                        source_stage="ranking",
                        event_status="completed",
                        output_snapshot={
                            "ranked_jobs": len(ranked),
                            "configured_concurrency": ranking_concurrency,
                            "ranking_concurrency_effective": ranking_effective_concurrency,
                            "reused_ai_scores": reused_ai_count,
                            "fresh_ai_scores": fresh_ai_count,
                            "score_state_diagnostics": _build_ranking_score_state_diagnostics(
                                ai_scores,
                                max_items=100,
                            ),
                        },
                        artifact_refs={"stage_id": "ranking"},
                    ),
                )
            if cancellation_check is not None and cancellation_check():
                raise PipelineCancelled("Cancelled before completing ranking")
            state["ranking_llm_runtime_observations"] = ranking_llm_runtime_observations
            stage_boundary_result = _handle_stage_boundary(
                run_id=run_id,
                last_completed_stage="ranking",
                stop_after_stage=stop_after_stage,
                state=state,
                profile=profile,
                config=config,
                vector_top_n=vector_top_n,
                candidate_summary=candidate_summary,
                candidate_query_components=candidate_query_components,
                candidate_query_debug=candidate_query_debug,
                final_top_n=final_top_n,
                stage_progress_callback=stage_progress_callback,
            )
            if stage_boundary_result is not None:
                ranking_reuse_publication_status = "not_required"
                if deferred_ranking_reusable_entries:
                    if defer_reuse_publication:
                        ranking_reuse_publication_status = "deferred"
                    else:
                        ranking_reuse_publication_status = _publish_direct_ranking_reuse_after_commit(
                            run_id=run_id,
                            entries=deferred_ranking_reusable_entries,
                        )
                stage_boundary_result["_deferred_reusable_stage_entries"] = (
                    deferred_ranking_reusable_entries
                    if defer_reuse_publication or ranking_reuse_publication_status == "deferred"
                    else []
                )
                stage_boundary_result["ranking_reuse_publication_status"] = ranking_reuse_publication_status
                return stage_boundary_result

        ai_scores = list(state["ai_scores"])
        ranking_inputs = list(state["ranking_inputs"])
        ranked = list(state["ranked"])

        def _is_valid_top_n_cv_candidate(row: Mapping[str, Any]) -> tuple[bool, int]:
            score_state = normalize_score_state(row)
            if score_state.get("score_status") != SCORE_STATUS_VALID:
                return False, 10**9
            raw_rank = row.get("final_rank") if "final_rank" in row else row.get("baseline_rank")
            if isinstance(raw_rank, bool) or not isinstance(raw_rank, int) or raw_rank < 1:
                return False, 10**9
            if raw_rank > int(final_top_n):
                return False, raw_rank
            return True, raw_rank

        admitted_ranked = [
            (rank_pos, idx, job)
            for idx, job in enumerate(ranked)
            for allowed, rank_pos in (_is_valid_top_n_cv_candidate(job),)
            if allowed
        ]
        admitted_ranked.sort(key=lambda item: (item[0], item[1]))
        enriched_by_url = {
            str(job.get("job_url") or ""): job
            for job in enriched
            if job.get("job_url")
        }
        ranked_jobs_for_cv = [
            _merge_ranked_job_with_enriched_context(job, enriched_by_url)
            for _, _, job in admitted_ranked
        ]
        cv_generation_prompt_runtime = _prompt_runtime_metadata(
            config,
            stage_id="cv_generation",
            prompt_key="structured_write",
        )
        cv_generation_model_value = get_cv_generation_model(config)
        cv_prompt_id_value = cv_generation_prompt_runtime["prompt_id"]
        cv_prompt_template_path_value = cv_generation_prompt_runtime["template_path"]
        cv_prompt_version_value = get_cv_generation_prompt_version(config)
        enabled_cv_sections = _cv_generation_enabled_sections(config)
        if cancellation_check and cancellation_check():
            raise PipelineCancelled("Cancelled before CV generation")
        configured_cv_generation_concurrency = get_stage_runtime_concurrency(
            config,
            stage="cv_generation",
            default=1,
        )
        total_candidates = len(ranked_jobs_for_cv)
        generation_total = total_candidates
        cv_generation_effective_concurrency = _effective_stage_concurrency(
            configured_cv_generation_concurrency,
            total_candidates,
        )
        cv_generation_fingerprint_by_index: dict[int, str] = {}
        top_k = int((config.get("pipeline") or {}).get("evidence_top_k") or 8)
        configured_final_top_n = int((config.get("pipeline") or {}).get("final_top_n", 15))
        resolved_evidence_projection = evidence_projection or build_evidence_projection(converged_profile)
        cv_reuse_context = _prepare_stage_reuse_context(
            config,
            stage="cv_generation",
            profile=converged_profile or profile,
            evidence_projection=resolved_evidence_projection,
            candidate_identity=(
                shared_candidate_identity
                if resolved_evidence_projection is evidence_projection
                else None
            ),
            stop_after_stage=stop_after_stage,
            prompt_meta=cv_generation_prompt_runtime,
            prompt_version=cv_prompt_version_value,
            enabled_sections=enabled_cv_sections,
        )
        cv_generation_reuse_enabled = cv_reuse_context.enabled
        # The worker pool shares one run-level fingerprint contract. A failed
        # snapshot disables reuse fingerprints, not CV generation itself.
        cv_generation_fingerprint_contract = None
        if total_candidates:
            try:
                cv_generation_fingerprint_contract = prepare_cv_generation_fingerprint_contract(config)
            except PipelineCancelled:
                raise
            except Exception:
                logger.warning("Unable to prepare CV reuse fingerprint contract; generation will continue")
        cv_generation_candidate_identity = cv_reuse_context.candidate_identity
        cv_generation_config_fingerprint = cv_reuse_context.config_fingerprint
        cv_generation_policy_fingerprint = cv_reuse_context.policy_fingerprint
        cv_generation_source_scope = cv_reuse_context.publish_scope
        cv_generation_allowed_scopes = cv_reuse_context.allowed_scopes
        cv_generation_workflow_settings = dict(((config.get("cv") or {}).get("workflow") or {}))
        cv_generation_force_regenerate = cv_generation_workflow_settings.get("regenerate") is True

        def _expected_cv_reuse_key(
            fingerprint: str | None,
            *,
            scope: str | None = None,
        ) -> IndexedReuseKey | None:
            return cv_reuse_context.expected_key(fingerprint, scope=scope)

        cv_generation_reuse_cfg = dict(((config.get("reuse") or {}).get("cv_generation") or {}))

        def _parse_optional_positive_int(raw_val: Any) -> int | None:
            if raw_val is None or isinstance(raw_val, bool):
                return None
            try:
                parsed = int(raw_val)
            except (TypeError, ValueError):
                return None
            return parsed if parsed > 0 else None

        cv_reuse_page_size = _parse_optional_positive_int(cv_generation_reuse_cfg.get("page_size")) or 100
        cv_reuse_max_scan_rows = _parse_optional_positive_int(cv_generation_reuse_cfg.get("max_scan_rows"))

        def _lookup_indexed_reusable_cv_versions_batch(
            fingerprints: Iterable[str],
        ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
            return _lookup_reusable_cv_versions_batch(
                fingerprints,
                config=config,
                reuse_context=cv_reuse_context,
                page_size=cv_reuse_page_size,
                max_scan_rows=cv_reuse_max_scan_rows,
            )

        def _detach_stale_reused_source_pdf(
            version_id: str | None,
            *,
            reason: str,
            error_message: str,
        ) -> None:
            normalized_id = str(version_id or "").strip()
            if not normalized_id:
                return
            try:
                from fitcv_cp import sqlite_store as cp_sqlite_store

                cp_sqlite_store.detach_stale_cv_pdf(
                    normalized_id,
                    reason=reason,
                    error_message=error_message,
                )
            except Exception:
                logger.warning(
                    "[run_id=%s] Failed to detach stale PDF on reused source version %s",
                    run_id,
                    normalized_id,
                    exc_info=True,
                )
        profile_evidence_by_id = {
            str(item.get("evidence_id") or "").strip(): dict(item)
            for item in list(resolved_evidence_projection.get("items") or [])
            if isinstance(item, Mapping) and str(item.get("evidence_id") or "").strip()
        }
        profile_evidence_ids = set(profile_evidence_by_id.keys())
        # Keep each prep worker's diagnostics and circuit breaker independent.
        # A resume without in-memory Shortlist evidence simply starts cold.
        shortlist_embedding_cache = snapshot_evidence_embedding_cache(state.get("_semantic_runtime_state"))

        def _prepare_cv_generation_work_item(
            *,
            generation_index: int,
            analysis_record: dict[str, Any],
        ) -> dict[str, Any]:
            job = dict(analysis_record.get("job_snapshot") or {})
            evidence = list(analysis_record.get("evidence_payload") or [])
            evidence_used = list(analysis_record.get("evidence_used") or [])
            evidence_selection_summary = dict(analysis_record.get("evidence_selection_summary") or {})
            analysis_input_summary = build_analysis_input_summary(job)
            return {
                "job": job,
                "evidence": evidence,
                "evidence_used": evidence_used,
                "evidence_selection_summary": evidence_selection_summary,
                "analysis_input_summary": analysis_input_summary,
                "analysis_grounding": _build_validation_grounding_payload(
                    evidence_payload=evidence,
                    evidence_used=evidence_used,
                    evidence_selection_summary=evidence_selection_summary,
                    analysis_input_summary=analysis_input_summary,
                    requirement_coverage=list(analysis_record.get("requirement_coverage") or []),
                    clause_coverage=dict(analysis_record.get("clause_coverage") or {}),
                    qualifiers=dict(analysis_record.get("qualifiers") or {}),
                    selection_reason=analysis_record.get("selection_reason"),
                    authoritative_score=analysis_record.get("authoritative_score"),
                    authoritative_rank=analysis_record.get("authoritative_rank"),
                ),
                "clause_coverage": dict(analysis_record.get("clause_coverage") or {}),
                "qualifiers": dict(analysis_record.get("qualifiers") or {}),
                "selection_reason": analysis_record.get("selection_reason"),
                "authoritative_score": analysis_record.get("authoritative_score"),
                "authoritative_rank": analysis_record.get("authoritative_rank"),
                "gap": analysis_record.get("gap_summary"),
                "fit": str(analysis_record.get("fit_classification") or "skip"),
                "generation_worker_slot": generation_index % cv_generation_effective_concurrency,
            }

        def _fallback_cv_generation_work_item(
            *,
            generation_index: int,
            analysis_record: dict[str, Any],
            preparation_exception: Exception,
        ) -> dict[str, Any]:
            """Keep preparation failures inside item settlement."""
            job = dict(analysis_record.get("job_snapshot") or {})
            return {
                "job": job,
                "evidence": list(analysis_record.get("evidence_payload") or []),
                "evidence_used": list(analysis_record.get("evidence_used") or []),
                "evidence_selection_summary": dict(analysis_record.get("evidence_selection_summary") or {}),
                "analysis_input_summary": dict(analysis_record.get("analysis_input_summary") or {}),
                "analysis_grounding": {},
                "gap": analysis_record.get("gap_summary"),
                "fit": str(analysis_record.get("fit_classification") or "skip"),
                "generation_worker_slot": generation_index % cv_generation_effective_concurrency,
                "preparation_exception": preparation_exception,
            }

        def _initialize_cv_generation_runtime_state(work_item: dict[str, Any]) -> dict[str, Any]:
            job = dict(work_item["job"])
            job_llm_runtime_observations: list[dict[str, Any]] = []
            return {
                "job": job,
                "evidence": list(work_item["evidence"]),
                "evidence_used": list(work_item["evidence_used"]),
                "evidence_selection_summary": dict(work_item["evidence_selection_summary"]),
                "analysis_input_summary": dict(work_item["analysis_input_summary"]),
                "analysis_grounding": cast(AnalysisGroundingPayload, work_item["analysis_grounding"]),
                "gap": work_item["gap"],
                "fit": str(work_item["fit"] or "skip"),
                "structured_cv_initial": None,
                "validation_initial": None,
                "repair_attempt": dict(_EMPTY_REPAIR_ATTEMPT),
                "structured_cv_final": None,
                "markdown_final": None,
                "job_llm_runtime_observations": job_llm_runtime_observations,
                "job_cv_generation_model_value": _resolved_cv_generation_model(
                    cv_generation_model_value,
                    job_llm_runtime_observations,
                ),
                "job_cv_generation_trace": None,
                "generation_attempt_count": 1,
                "generation_started_at_iso": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "generation_finished_at_iso": None,
                "generation_worker_slot": int(work_item["generation_worker_slot"]),
                "preparation_exception": work_item.get("preparation_exception"),
            }

        def _emit_cv_generation_started_event(
            *,
            generation_index: int,
            generation_total: int,
            state: dict[str, Any],
        ) -> None:
            if reporter is None:
                return
            job = cast(dict[str, Any], state["job"])
            fit = str(state["fit"] or "skip")
            generation_started_at_iso = str(state["generation_started_at_iso"])
            generation_worker_slot = int(state["generation_worker_slot"])
            reporter.emit(
                "layer4_cv_generation_started",
                "info",
                f"CV generation started for {job.get('job_url')} [item {generation_index + 1}/{generation_total}]",
                _bounded_event_payload(
                    event_name="cv_generation_started",
                    event_family="invocation",
                    source_stage="cv_generation",
                    event_status="started",
                    job_url=str(job.get("job_url") or ""),
                    fallback_used=False,
                    input_snapshot={
                        "ranking_fit_label": _authoritative_ranking_fit_label(job, fit),
                        "fit_classification": fit,
                        "generation_index": int(generation_index),
                        "generation_total": int(generation_total),
                    },
                    output_snapshot={
                        "configured_concurrency": int(configured_cv_generation_concurrency),
                        "cv_generation_concurrency_effective": int(cv_generation_effective_concurrency),
                        "worker_slot": int(generation_worker_slot),
                        "started_at": generation_started_at_iso,
                    },
                    artifact_refs={"stage_id": "cv_generation"},
                ),
            )  # type: ignore[union-attr]

        def _emit_cv_generation_result_event(
            *,
            state: dict[str, Any],
            status: str,
            attempt_count: int = 1,
            retry_count: int = 0,
            latency_ms: int | None = None,
            usage: dict[str, Any] | None = None,
            cost: dict[str, Any] | None = None,
            reuse_status: str | None = None,
            reused_cv_version_id: str | None = None,
            cv_generation_input_fingerprint: str | None = None,
            review_required_reason_code: str | None = None,
            validation_evidence_fingerprint: str | None = None,
            failure_diagnostic: dict[str, Any] | None = None,
        ) -> None:
            if reporter is None:
                return
            effective_reuse_status = str(reuse_status or "").strip() or "fresh_compute"
            job = cast(dict[str, Any], state["job"])
            fit = str(state["fit"] or "skip")
            generation_started_at_iso = str(state["generation_started_at_iso"])
            generation_worker_slot = int(state["generation_worker_slot"])
            generation_finished_at_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            reporter.emit(
                "layer4_cv_generation_result",
                "info",
                f"CV generation result for {job.get('job_url')}: {status}",
                _bounded_event_payload(
                    event_name="cv_generation_result",
                    event_family="decision",
                    source_stage="cv_generation",
                    event_status="completed",
                    job_url=str(job.get("job_url") or ""),
                    deterministic_outcome=str(status or ""),
                    fallback_used=False,
                    input_snapshot={
                        "ranking_fit_label": _authoritative_ranking_fit_label(job, fit),
                        "fit_classification": fit,
                    },
                    output_snapshot={
                        "status": str(status or ""),
                        "reuse_status": effective_reuse_status,
                        "reused_cv_version_id": str(reused_cv_version_id or ""),
                        "cv_generation_input_fingerprint": str(cv_generation_input_fingerprint or ""),
                        "review_required_reason_code": str(review_required_reason_code or ""),
                        "validation_evidence_fingerprint": str(validation_evidence_fingerprint or ""),
                        "failure_diagnostic": dict(failure_diagnostic or {}),
                        "attempt_count": int(attempt_count),
                        "retry_count": int(retry_count),
                        "configured_concurrency": int(configured_cv_generation_concurrency),
                        "cv_generation_concurrency_effective": int(cv_generation_effective_concurrency),
                        "worker_slot": int(generation_worker_slot),
                        "started_at": generation_started_at_iso,
                        "finished_at": generation_finished_at_iso,
                        "status_flat": str(status or ""),
                        "reuse_status_flat": effective_reuse_status,
                        "reused_cv_version_id_flat": str(reused_cv_version_id or ""),
                        "cv_generation_input_fingerprint_flat": str(cv_generation_input_fingerprint or ""),
                        "review_required_reason_code_flat": str(review_required_reason_code or ""),
                        "validation_evidence_fingerprint_flat": str(validation_evidence_fingerprint or ""),
                    },
                    artifact_refs={"stage_id": "cv_generation"},
                    latency_ms=latency_ms,
                    usage=usage,
                    cost=cost,
                ),
            )  # type: ignore[union-attr]

        def _emit_cv_generation_invoked_event(
            *,
            state: dict[str, Any],
            cv_generation_model_value: str | None,
        ) -> None:
            if reporter is None:
                return
            job = cast(dict[str, Any], state["job"])
            fit = str(state["fit"] or "skip")
            reporter.emit(
                "layer4_cv_generation_invoked",
                "info",
                f"CV generation invoked for {job.get('job_url')}",
                _bounded_event_payload(
                    event_name="cv_generation_invoked",
                    event_family="invocation",
                    source_stage="cv_generation",
                    event_status="started",
                    job_url=str(job.get("job_url") or ""),
                    fallback_used=False,
                    provenance={
                        "cv_generation_model": cv_generation_model_value,
                        "configured_concurrency": configured_cv_generation_concurrency,
                        "cv_generation_concurrency_effective": cv_generation_effective_concurrency,
                    },
                    input_snapshot={
                        "ranking_fit_label": _authoritative_ranking_fit_label(job, fit),
                        "fit_classification": fit,
                    },
                    output_snapshot={
                        "configured_concurrency": configured_cv_generation_concurrency,
                        "cv_generation_concurrency_effective": cv_generation_effective_concurrency,
                    },
                    artifact_refs={"stage_id": "cv_generation"},
                ),
            )  # type: ignore[union-attr]

        def _handle_cv_generation_accepted_debug_and_events(
            *,
            state: dict[str, Any],
            analysis_record: dict[str, Any],
            structured_cv_final: dict[str, Any] | None,
            markdown_final: str | None,
            enabled_cv_sections: list[str],
            cv_prompt_id_value: str,
            cv_prompt_template_path_value: str,
            job_cv_generation_model_value: str | None,
            job_llm_runtime_observations: list[dict[str, Any]],
            job_cv_generation_trace: dict[str, Any] | None,
            generation_attempt_count: int,
            latency_ms: int,
            run_id: str,
            cv_generation_input_fingerprint: str | None,
            artifact_version_id: str,
            generation_status: str = "accepted",
        ) -> None:
            job = cast(dict[str, Any], state["job"])
            fit = str(state["fit"] or "skip")
            evidence_used = cast(list[dict[str, Any]], state["evidence_used"])
            evidence_selection_summary = cast(dict[str, Any], state["evidence_selection_summary"])
            analysis_input_summary = cast(dict[str, Any], state["analysis_input_summary"])
            gap = state["gap"]
            structured_cv_initial = cast(dict[str, Any] | None, state["structured_cv_initial"])
            validation_initial = cast(dict[str, Any] | None, state["validation_initial"])
            repair_attempt = cast(dict[str, Any], state["repair_attempt"])

            canonical_result = cast(dict[str, Any], state["canonical_result"])
            accepted_debug_record = _build_cv_generation_debug_record(
                generation_result=canonical_result,
                enabled_sections=enabled_cv_sections,
                cv_generation_model=job_cv_generation_model_value,
                cv_prompt_id=cv_prompt_id_value,
                cv_prompt_template_path=cv_prompt_template_path_value,
                attempt_count=generation_attempt_count,
                job=job,
            )
            accepted_debug_record["cv_version_id"] = artifact_version_id
            accepted_debug_record["accepted_at"] = str(state.get("generation_finished_at_iso") or "") or None
            accepted_debug_record["run_job_id"] = str(job.get("run_job_id") or "").strip() or None
            accepted_debug_record["raw_job_fingerprint"] = str(job.get("raw_job_fingerprint") or "").strip() or None
            cv_generation_debug_records.append(accepted_debug_record)
            try:
                _emit_cv_generation_result_event(
                    state=state,
                    status=generation_status,
                    attempt_count=generation_attempt_count,
                    retry_count=max(generation_attempt_count - 1, 0)
                    + int(state.get("pipeline_retry_count") or 0),
                    latency_ms=latency_ms,
                    reuse_status=str(canonical_result.get("cv_generation_reuse_status") or "") or None,
                    reused_cv_version_id=str(canonical_result.get("reused_cv_version_id") or "") or None,
                    cv_generation_input_fingerprint=cv_generation_input_fingerprint,
                    review_required_reason_code=str(accepted_debug_record.get("review_required_reason_code") or ""),
                    validation_evidence_fingerprint=str(accepted_debug_record.get("validation_evidence_fingerprint") or ""),
                )
            except Exception:
                logger.warning(
                    "[run_id=%s] Failed to report persisted CV outcome",
                    run_id,
                    exc_info=True,
                )

        def _handle_cv_generation_failure(
            *,
            state: dict[str, Any],
            analysis_record: dict[str, Any],
            structured_cv_final: dict[str, Any] | None,
            markdown_final: str | None,
            cv_prompt_id_value: str,
            cv_prompt_template_path_value: str,
            enabled_cv_sections: list[str],
            latency_ms: int,
            run_id: str,
            exc: Exception,
            cv_generation_input_fingerprint: str | None,
        ) -> dict[str, Any]:
            job = cast(dict[str, Any], state["job"])
            fit = str(state["fit"] or "skip")
            evidence_used = cast(list[dict[str, Any]], state["evidence_used"])
            evidence_selection_summary = cast(dict[str, Any], state["evidence_selection_summary"])
            analysis_input_summary = cast(dict[str, Any], state["analysis_input_summary"])
            gap = state["gap"]
            structured_cv_initial = cast(dict[str, Any] | None, state["structured_cv_initial"])
            validation_initial = cast(dict[str, Any] | None, state["validation_initial"])
            repair_attempt = cast(dict[str, Any], state["repair_attempt"])
            job_cv_generation_model_value = cast(str | None, state["job_cv_generation_model_value"])
            job_llm_runtime_observations = cast(list[dict[str, Any]], state["job_llm_runtime_observations"])
            job_cv_generation_trace = cast(dict[str, Any] | None, state["job_cv_generation_trace"])
            generation_attempt_count = int(state.get("generation_attempt_count") or 1)

            occurrence_id = uuid.uuid4().hex
            diagnostic_code = str(getattr(exc, "diagnostic_code", None) or "generation_failed")
            diagnostic_ref = hashlib.sha256(occurrence_id.encode("ascii")).hexdigest()[:16]
            logger.error(
                "[run_id=%s] CV generation failed for %s (exception_type=%s, diagnostic_ref=%s)",
                run_id,
                job.get("job_url"),
                type(exc).__name__,
                diagnostic_ref,
            )
            canonical_result = cast(dict[str, Any] | None, state.get("canonical_result"))
            persistence_result = (
                transition_cv_generation_persistence_failed(canonical_result, message=str(exc))
                if isinstance(canonical_result, dict)
                and str(canonical_result.get("status") or "") == "accepted"
                and (structured_cv_final is not None or markdown_final is not None)
                else None
            )
            failure_status = str((persistence_result or {}).get("status") or "generation_failed")
            failure_result = persistence_result or (deepcopy(canonical_result) if isinstance(canonical_result, dict) else None) or {
                "status": "generation_failed",
                "job_url": str(job.get("job_url") or ""),
                "job_title": str(job.get("title") or job.get("job_title") or ""),
                "fit_classification": fit,
                "ranking_fit_label": _authoritative_ranking_fit_label(job, fit),
                "structured_cv_initial": structured_cv_initial,
                "validation_initial": validation_initial,
                "structured_cv_final": structured_cv_final,
                "markdown_final": markdown_final,
                "validation": validation_initial or {"valid": False, "missing_sections": []},
                "error": {
                    "stage": "generation",
                    "code": diagnostic_code,
                    "diagnostic_code": diagnostic_code,
                    "source": "pipeline_cv_generation",
                    "scope": "item",
                    "retryable": False,
                    "facts": {
                        "diagnostic_ref": diagnostic_ref,
                        "exception_type": type(exc).__name__,
                        "occurrence_id": occurrence_id,
                        "attempt_count": generation_attempt_count,
                    },
                },
                "llm_runtime_observations": job_llm_runtime_observations,
                "cv_generation_trace": job_cv_generation_trace,
            }
            if isinstance(canonical_result, dict):
                if canonical_result.get("cv_generation_reuse_status"):
                    failure_result["cv_generation_reuse_status"] = canonical_result["cv_generation_reuse_status"]
                if isinstance(canonical_result.get("reuse_decision"), dict):
                    failure_result["reuse_decision"] = deepcopy(canonical_result["reuse_decision"])
                if not persistence_result:
                    runtime_failure = next(
                        (
                            observation.get("evidence", {}).get("failure")
                            for observation in reversed(list(job_llm_runtime_observations))
                            if isinstance(observation, dict)
                            and isinstance(observation.get("evidence"), dict)
                            and isinstance(observation["evidence"].get("failure"), dict)
                        ),
                        None,
                    )
                    item_scoped = isinstance(runtime_failure, dict) and str(runtime_failure.get("scope") or "") == "item"
                    if item_scoped:
                        failure_error = dict(failure_result.get("error") or {})
                        failure_error["scope"] = "item"
                        failure_error["retryable"] = False
                        failure_facts = dict(failure_error.get("facts") or {})
                        failure_facts.setdefault("diagnostic_ref", diagnostic_ref)
                        failure_facts.setdefault("occurrence_id", occurrence_id)
                        failure_facts.setdefault("attempt_count", generation_attempt_count)
                        failure_error["facts"] = failure_facts
                        failure_result["error"] = failure_error
            state["canonical_result"] = failure_result
            failure_diagnostic = _build_cv_generation_failure_diagnostic(
                generation_result=failure_result,
                cv_generation_trace=job_cv_generation_trace,
                llm_runtime_observations=job_llm_runtime_observations,
            )
            failure_debug_record = _build_cv_generation_debug_record(
                generation_result=failure_result,
                enabled_sections=enabled_cv_sections,
                cv_generation_model=job_cv_generation_model_value,
                cv_prompt_id=cv_prompt_id_value,
                cv_prompt_template_path=cv_prompt_template_path_value,
                attempt_count=generation_attempt_count,
                job=job,
            )
            failure_debug_record["cv_generation_input_fingerprint"] = cv_generation_input_fingerprint
            failure_debug_record["run_job_id"] = str(job.get("run_job_id") or "").strip() or None
            failure_debug_record["raw_job_fingerprint"] = str(job.get("raw_job_fingerprint") or "").strip() or None
            failure_debug_record["failure_diagnostic"] = dict(failure_diagnostic)
            failure_debug_record["pipeline_retry_count"] = int(state.get("pipeline_retry_count") or 0)
            failure_debug_record.setdefault("llm_runtime_observations", job_llm_runtime_observations)
            _emit_cv_generation_result_event(
                state=state,
                status=failure_status,
                attempt_count=generation_attempt_count,
                retry_count=max(generation_attempt_count - 1, 0) + int(state.get("pipeline_retry_count") or 0),
                latency_ms=latency_ms,
                reuse_status=str(failure_result.get("cv_generation_reuse_status") or "") or None,
                cv_generation_input_fingerprint=cv_generation_input_fingerprint,
                review_required_reason_code=str(failure_debug_record.get("review_required_reason_code") or ""),
                validation_evidence_fingerprint=str(failure_debug_record.get("validation_evidence_fingerprint") or ""),
                failure_diagnostic=failure_diagnostic,
            )
            cv_generation_debug_records.append(failure_debug_record)
            if reporter is not None:
                reporter.emit(
                    "layer4_cv_error",
                    "error",
                    f"CV generation failed for {job.get('job_url')} ({failure_diagnostic.get('code')})",
                    _bounded_event_payload(
                        event_name="cv_generation_decision",
                        event_family="decision",
                        source_stage="cv_generation",
                        event_status="completed",
                        job_url=str(job.get("job_url") or ""),
                        deterministic_outcome="rejected",
                        stage_owned_subreason=failure_status,
                        provenance={
                            "cv_generation_model": job_cv_generation_model_value,
                        },
                        input_snapshot={
                            "ranking_fit_label": _authoritative_ranking_fit_label(job, fit),
                            "fit_classification": fit,
                            "selected_evidence_count": len(evidence_used),
                        },
                        output_snapshot={
                            "error_stage": failure_status,
                        },
                        artifact_refs={"stage_id": "cv_generation"},
                    ),
                )  # type: ignore[union-attr]
            return failure_result

        def _prepare_candidate_item(input_index: int) -> dict[str, Any]:
            if cancellation_check and cancellation_check():
                raise PipelineCancelled("Cancelled during CV preparation")
            ranked_job = ranked_jobs_for_cv[input_index]
            try:
                analysis_record, failure_record = _build_single_direct_cv_generation_input(
                    ranked_job,
                    profile=profile or {},
                    converged_profile=converged_profile,
                    config=config,
                    resolved_evidence_projection=resolved_evidence_projection,
                    profile_evidence_by_id=profile_evidence_by_id,
                    profile_evidence_ids=profile_evidence_ids,
                    top_k=top_k,
                    configured_final_top_n=configured_final_top_n,
                    inherited_embedding_cache=shortlist_embedding_cache,
                )
            except PipelineCancelled:
                raise
            except Exception as exc:
                fallback_record: dict[str, Any] = {
                    "status": "ready_for_generation",
                    "job_snapshot": dict(ranked_job),
                    "fit_classification": str(ranked_job.get("fit_label") or "skip"),
                }
                return {
                    "kind": "ready",
                    "input_index": input_index,
                    "analysis_record": fallback_record,
                    "work_item": _fallback_cv_generation_work_item(
                        generation_index=input_index,
                        analysis_record=fallback_record,
                        preparation_exception=exc,
                    ),
                    "reuse_fingerprint": "",
                }
            if failure_record is not None or analysis_record is None:
                return {
                    "kind": "handoff_failure",
                    "input_index": input_index,
                    "failure": failure_record or {"job": dict(ranked_job), "code": "ranking_handoff_invalid"},
                }
            reuse_fingerprint = ""
            try:
                if cv_generation_fingerprint_contract is not None:
                    try:
                        fingerprint_record = build_cv_generation_input_fingerprint(
                            analysis_record, config, prepared_contract=cv_generation_fingerprint_contract,
                        )
                        reuse_fingerprint = str(fingerprint_record.get("fingerprint") or "").strip()
                    except PipelineCancelled:
                        raise
                    except Exception:
                        reuse_fingerprint = ""
                prepared = _prepare_cv_generation_work_item(
                    generation_index=input_index,
                    analysis_record=analysis_record,
                )
            except PipelineCancelled:
                raise
            except Exception as exc:
                prepared = _fallback_cv_generation_work_item(
                    generation_index=input_index,
                    analysis_record=analysis_record,
                    preparation_exception=exc,
                )
            return {
                "kind": "ready",
                "input_index": input_index,
                "analysis_record": analysis_record,
                "work_item": prepared,
                "reuse_fingerprint": reuse_fingerprint,
            }

        def _begin_cv_generation_item(
            generation_index: int,
            analysis_record: dict[str, Any],
            work_item: dict[str, Any],
        ) -> dict[str, Any]:
            with local_trace_scope("pipeline.cv_generation", run_id=run_id):
                generation_state = _initialize_cv_generation_runtime_state(work_item)
                _emit_cv_generation_started_event(
                    generation_index=generation_index,
                    generation_total=generation_total,
                    state=generation_state,
                )
            runtime = {
                "analysis_record": analysis_record,
                "generation_state": generation_state,
                "cv_generation_started_monotonic": time.monotonic(),
                "job": cast(dict[str, Any], generation_state["job"]),
                "evidence": cast(list[dict[str, Any]], generation_state["evidence"]),
                "evidence_used": cast(list[dict[str, Any]], generation_state["evidence_used"]),
                "evidence_selection_summary": cast(dict[str, Any], generation_state["evidence_selection_summary"]),
                "analysis_input_summary": cast(dict[str, Any], generation_state["analysis_input_summary"]),
                "analysis_grounding": cast(AnalysisGroundingPayload, generation_state["analysis_grounding"]),
                "gap": generation_state["gap"],
                "fit": str(generation_state["fit"] or "skip"),
                "structured_cv_initial": cast(dict[str, Any] | None, generation_state["structured_cv_initial"]),
                "validation_initial": cast(dict[str, Any] | None, generation_state["validation_initial"]),
                "repair_attempt": cast(dict[str, Any], generation_state["repair_attempt"]),
                "structured_cv_final": cast(dict[str, Any] | None, generation_state["structured_cv_final"]),
                "markdown_final": cast(str | None, generation_state["markdown_final"]),
                "job_llm_runtime_observations": cast(list[dict[str, Any]], generation_state["job_llm_runtime_observations"]),
                "job_cv_generation_model_value": cast(str | None, generation_state["job_cv_generation_model_value"]),
                "job_cv_generation_trace": cast(dict[str, Any] | None, generation_state["job_cv_generation_trace"]),
                "generation_attempt_count": int(generation_state["generation_attempt_count"]),
                "generation_started_at_iso": str(generation_state["generation_started_at_iso"]),
                "generation_finished_at_iso": cast(str | None, generation_state["generation_finished_at_iso"]),
                "generation_worker_slot": int(generation_state["generation_worker_slot"]),
            }
            return runtime

        def _execute_cv_generation_item(
            *,
            generation_state: dict[str, Any],
            analysis_record: dict[str, Any],
            validation: dict[str, Any],
            structured_cv: dict[str, Any] | None,
            cv: str,
            fit: str,
            gap: Any,
            evidence: list[dict[str, Any]],
            job: dict[str, Any],
            analysis_grounding: AnalysisGroundingPayload,
            cv_generation_started_monotonic: float,
            structured_cv_final: dict[str, Any] | None,
            markdown_final: str | None,
            job_cv_generation_model_value: str | None,
            job_llm_runtime_observations: list[dict[str, Any]],
            job_cv_generation_trace: dict[str, Any] | None,
            generation_attempt_count: int,
            validation_initial: dict[str, Any] | None,
            repair_attempt: dict[str, Any],
            evidence_used: list[dict[str, Any]],
            evidence_selection_summary: dict[str, Any],
            analysis_input_summary: dict[str, Any],
            cv_generation_input_fingerprint: str | None,
            pdf_content: bytes | None,
        ) -> tuple[bool, dict[str, Any] | None, str | None]:
            latency_ms = int((time.monotonic() - cv_generation_started_monotonic) * 1000)
            canonical_result = cast(dict[str, Any], generation_state.get("canonical_result") or {})
            from fitcv.screening_prerequisites import objective_prerequisite_confirmation_messages

            from fitcv.application_clearance import (
                assess_application_requirements, application_requirement_fields, update_application_warnings,
            )

            objective_requirements = objective_prerequisite_confirmation_messages(job, profile)
            assessments = assess_application_requirements(
                job,
                [item for key in ("application_requirements", "application_informational_warnings")
                 for item in canonical_result.get(key) or [] if isinstance(item, str)],
                objective_requirements,
                candidate_profile=profile,
            )
            application_fields = application_requirement_fields(assessments)
            application_requirements = application_fields["application_requirements"]
            canonical_result.update(application_fields)
            if assessments:
                canonical_result["quality_warnings"] = update_application_warnings(
                    list(canonical_result.get("quality_warnings") or []), assessments,
                )
            cv_generation_input_fingerprint = str(
                cv_generation_input_fingerprint
                or canonical_result.get("cv_generation_input_fingerprint")
                or ""
            ).strip() or None
            cv_generation_reuse_status = str(
                canonical_result.get("cv_generation_reuse_status")
                or ("fresh_compute" if cv_generation_reuse_enabled else "reuse_disabled")
            )
            reuse_key_record = _expected_cv_reuse_key(
                cv_generation_input_fingerprint,
                scope=cv_generation_source_scope,
            )
            reuse_decision = dict(
                canonical_result.get("reuse_decision")
                or build_reuse_decision(
                    decision=cv_generation_reuse_status,
                    reason_code=(
                        "later_attempt_failed_preserved_previous"
                        if cv_generation_reuse_status == "retained_prior_artifact"
                        else "stage_reuse_disabled" if not cv_generation_reuse_enabled
                        else "fresh_compute_required"
                    ),
                    fingerprint=cv_generation_input_fingerprint,
                    source_artifact_type="cv_generation",
                    reuse_key=reuse_key_record.reuse_key if reuse_key_record is not None else None,
                )
            )
            structured_cv_final = structured_cv
            markdown_final = cv
            canonical_status = str(canonical_result.get("status") or "accepted")
            render_acceptance = (
                dict(canonical_result.get("render_acceptance"))
                if isinstance(canonical_result.get("render_acceptance"), dict)
                else None
            )
            version = create_cv_version_record(
                job_url=str(job.get("job_url") or ""),
                run_id=run_id,
                run_job_id=str(job.get("run_job_id") or "").strip() or None,
                enrichment_version=str(config.get("enrichment_version") or "v1"),
                vector_rank=int(job.get("vector_rank") or 0),
                ai_score=float(job.get("ai_score") or 0.0),
                final_score=float(job.get("baseline_fit") or 0.0),
                evidence_ids=[str(e.get("evidence_id") or "") for e in evidence],
                prompt_version=cv_prompt_version_value,
                cv_markdown=cv,
                gap_summary=gap or {},
                fit_classification=fit,
                cv_structured=structured_cv,
                cv_generation_model=job_cv_generation_model_value,
                cv_prompt_version=cv_prompt_version_value,
                cv_generation_input_fingerprint=cv_generation_input_fingerprint,
                cv_generation_reuse_status=cv_generation_reuse_status,
                trace_id=str(canonical_result.get("trace_id") or "").strip() or None,
                quality_warnings=list(canonical_result.get("quality_warnings") or []),
                validation_result=validation,
                diagnostic_code=(canonical_result.get("error") or {}).get("code")
                if isinstance(canonical_result.get("error"), dict)
                else None,
                original_outcome=canonical_status,
                render_acceptance=render_acceptance,
            )
            if assessments:
                envelope = json.loads(str(version.get("quality_warnings_json") or "{}"))
                envelope.update(application_fields)
                version["quality_warnings_json"] = json.dumps(envelope, sort_keys=True)
            retained_attempt = canonical_result.get("last_attempt_failure")
            if isinstance(retained_attempt, dict):
                envelope = json.loads(str(version.get("quality_warnings_json") or "{}"))
                envelope["last_attempt_failure"] = retained_attempt
                version["quality_warnings_json"] = json.dumps(envelope, sort_keys=True)
            version["generation_status"] = (
                "generated" if canonical_status == "accepted" else canonical_status
            )
            content_checksum = hashlib.sha256(cv.encode("utf-8")).hexdigest() if cv else None
            use_markdown_identity = (
                (canonical_result.get("markdown_native") is True or canonical_result.get("reused_markdown_rerendered") is True)
                and bool(cv)
                and isinstance(config, dict)
            )
            proof_verification = verify_render_proof(
                render_acceptance,
                content_checksum=content_checksum,
                artifact_bytes=pdf_content,
                expected_renderer_identity=(
                    build_markdown_render_proof_identity(cv, config)
                    if use_markdown_identity
                    else build_render_proof_identity(structured_cv, config)
                    if isinstance(structured_cv, dict)
                    else None
                ),
            )
            pdf_verified = proof_verification.verified
            workflow_pdf_status = str(canonical_result.get("pdf_status") or "").strip().lower()
            is_reused_cv = cv_generation_reuse_status == "reused_exact_match"
            if is_reused_cv and (canonical_status == "pdf_failed" or not pdf_verified or pdf_content is None):
                canonical_status = "pdf_failed"
                version["generation_status"] = "pdf_failed"
                pdf_status = "failed"
                pdf_error_code = str(
                    canonical_result.get("pdf_error_code")
                    or proof_verification.reason
                    or "pdf_render_failed"
                )[:64]
                pdf_error_message = str(
                    canonical_result.get("pdf_error_message")
                    or "PDF render proof is missing, incomplete, or does not match the Markdown artifact."
                )[:240]
                pdf_content = None
                canonical_result["status"] = "pdf_failed"
                canonical_result["pdf_status"] = "failed"
                canonical_result["render_acceptance"] = {}
                canonical_result["page_fit_status"] = None
            else:
                pdf_status = (
                    "generated" if pdf_verified
                    else "failed" if cv and (
                        canonical_status in {"accepted", "pdf_failed"}
                        or workflow_pdf_status == "failed"
                        or (pdf_content is not None and not pdf_verified)
                    )
                    else "pending"
                )
                pdf_error_code = proof_verification.reason if pdf_status == "failed" else None
                pdf_error_message = (
                    "PDF render proof is missing, incomplete, or does not match the Markdown artifact."
                    if pdf_status == "failed" else None
                )
            version["pdf_status"] = pdf_status
            version["pdf_error_code"] = pdf_error_code
            if pdf_content and pdf_verified:
                version["pdf_filename"] = f"fitcv-cv-{version['version_id']}.pdf"
                version["pdf_media_type"] = "application/pdf"
                version["pdf_content_length"] = len(pdf_content)
                version["pdf_content_checksum"] = hashlib.sha256(pdf_content).hexdigest()
                version["pdf_content_blob"] = pdf_content
            version["pdf_error_message"] = pdf_error_message
            review_state = (
                "manual_required"
                if application_requirements and bool(cv)
                else "stretch"
                if fit == "stretch" and bool(cv)
                else "manual_required"
                if canonical_status == "review_required" and bool(cv)
                else "approved"
                if canonical_status == "accepted" and bool(cv)
                else "none"
            )
            version["review_state"] = review_state
            version["submission_clearance"] = (
                "eligible"
                if version["generation_status"] == "generated"
                and review_state in {"none", "approved"}
                else "blocked"
            )
            if cv_generation_candidate_identity:
                version["source_profile_revision"] = cv_generation_candidate_identity
            if cv_generation_config_fingerprint:
                version["source_settings_revision"] = cv_generation_config_fingerprint
            if reuse_key_record is not None:
                version["input_checksum"] = reuse_key_record.reuse_key
                snapshot_payload: dict[str, Any] = {
                    "reuse_identity": build_indexed_reuse_envelope(reuse_key_record),
                }
                workflow_fp = str(canonical_result.get("workflow_input_fingerprint") or "").strip()
                if workflow_fp:
                    snapshot_payload["workflow_input_fingerprint"] = workflow_fp
                version["input_snapshot_json"] = snapshot_payload
            try:
                pipeline_store.store_cv_version(version, config)
            except Exception:
                if version.get("pdf_content_blob") is None:
                    raise
                if is_reused_cv:
                    canonical_status = "pdf_failed"
                    version.update({
                        "generation_status": "pdf_failed",
                        "submission_clearance": "blocked",
                        "pdf_status": "failed",
                        "pdf_error_code": "pdf_persistence_failed",
                        "pdf_error_message": "Required PDF durable publication failed.",
                    })
                    canonical_result["status"] = "pdf_failed"
                    canonical_result["pdf_status"] = "failed"
                    canonical_result["render_acceptance"] = {}
                    canonical_result["page_fit_status"] = None
                    canonical_result["error"] = {
                        "stage": "persistence",
                        "code": "pdf_persistence_failed",
                        "diagnostic_code": "pdf_persistence_failed",
                    }
                    try:
                        qw_payload = json.loads(str(version.get("quality_warnings_json") or "{}"))
                        if isinstance(qw_payload, dict):
                            qw_payload.pop("render_proof", None)
                            qw_payload.pop("render_acceptance", None)
                            qw_payload["evidence_state"] = "missing"
                            version["quality_warnings_json"] = json.dumps(qw_payload, sort_keys=True)
                    except (TypeError, ValueError):
                        pass
                    if canonical_result.get("source_had_stale_pdf"):
                        _detach_stale_reused_source_pdf(
                            str(canonical_result.get("reused_cv_version_id") or "") or None,
                            reason="pdf_persistence_failed",
                            error_message="Stale reused PDF detached after replacement persistence failed.",
                        )
                else:
                    # Retry the required Markdown write without the optional PDF.
                    version.update({
                        "pdf_status": "failed",
                        "pdf_error_code": "pdf_persistence_failed",
                        "pdf_error_message": "Optional PDF persistence failed.",
                    })
                for pdf_field in (
                    "pdf_filename", "pdf_media_type", "pdf_content_length",
                    "pdf_content_checksum", "pdf_content_blob",
                ):
                    version.pop(pdf_field, None)
                pipeline_store.store_cv_version(version, config)
            results.append({
                "job_url": str(job.get("job_url") or ""),
                "run_id": run_id,
                "run_job_id": str(job.get("run_job_id") or "").strip() or None,
                "fit": fit,
                "ranking_fit_label": _authoritative_ranking_fit_label(job, fit),
                "cv_version_id": version["version_id"],
                "generation_status": version["generation_status"],
                "pdf_status": version["pdf_status"],
                "submission_clearance": version["submission_clearance"],
                "gap": gap,
                "structured_cv": structured_cv,
                "cv_generation_model": job_cv_generation_model_value,
                "llm_runtime_observations": job_llm_runtime_observations,
                "cv_prompt_id": cv_prompt_id_value,
                "cv_prompt_template_path": cv_prompt_template_path_value,
                "cv_markdown": cv,
                "generated_at": version.get("generated_at"),
                "fit_classification": fit,
                "cv_generation_reuse_status": cv_generation_reuse_status,
                **({"last_attempt_failure": retained_attempt} if isinstance(retained_attempt, dict) else {}),
                "cv_generation_input_fingerprint": cv_generation_input_fingerprint,
                "trace_id": str(canonical_result.get("trace_id") or "").strip() or None,
                "reuse_decision": reuse_decision,
            })
            _handle_cv_generation_accepted_debug_and_events(
                state=generation_state,
                analysis_record=analysis_record,
                structured_cv_final=structured_cv_final,
                markdown_final=markdown_final,
                enabled_cv_sections=enabled_cv_sections,
                cv_prompt_id_value=cv_prompt_id_value,
                cv_prompt_template_path_value=cv_prompt_template_path_value,
                job_cv_generation_model_value=job_cv_generation_model_value,
                job_llm_runtime_observations=job_llm_runtime_observations,
                job_cv_generation_trace=job_cv_generation_trace,
                generation_attempt_count=generation_attempt_count,
                latency_ms=latency_ms,
                run_id=run_id,
                cv_generation_input_fingerprint=cv_generation_input_fingerprint,
                artifact_version_id=str(version["version_id"]),
                generation_status=str(canonical_result.get("status") or "accepted"),
            )
            logger.info("[run_id=%s] CV generated for %s (fit=%s)", run_id, job.get("job_url"), fit)
            return False, structured_cv_final, markdown_final

        def _build_reused_cv_generation_outcome(
            *,
            analysis_record: dict[str, Any],
            job: dict[str, Any],
            generation_state: dict[str, Any],
            generation_worker_slot: int,
            generation_started_at_iso: str,
            reusable_record: dict[str, Any] | None,
            reuse_fingerprint: str,
        ) -> dict[str, Any] | None:
            if (
                not cv_generation_reuse_enabled
                or cv_generation_force_regenerate
                or not isinstance(reusable_record, Mapping)
                or not reuse_fingerprint
            ):
                return None
            if str(reusable_record.get("generation_status") or "").strip().lower() != "generated":
                return None
            if str(reusable_record.get("submission_clearance") or "").strip().lower() != "eligible":
                return None
            markdown = str(
                reusable_record.get("cv_markdown")
                or reusable_record.get("markdown_final")
                or ""
            )
            if not _has_usable_cv_content(markdown):
                return None
            expected_key = _expected_cv_reuse_key(reuse_fingerprint)
            reuse_identity = (
                dict(reusable_record.get("reuse_identity") or {})
                if isinstance(reusable_record.get("reuse_identity"), Mapping)
                else {}
            )
            if not reuse_identity:
                input_snapshot = reusable_record.get("input_snapshot")
                if isinstance(input_snapshot, Mapping) and isinstance(input_snapshot.get("reuse_identity"), Mapping):
                    reuse_identity = dict(input_snapshot.get("reuse_identity") or {})
            candidate_meta = {
                "stage": str(reuse_identity.get("stage") or "cv_generation"),
                "input_fingerprint": str(
                    reuse_identity.get("input_fingerprint")
                    or reusable_record.get("cv_generation_input_fingerprint")
                    or ""
                ),
                "candidate_identity": str(
                    reuse_identity.get("candidate_identity")
                    or reusable_record.get("source_profile_revision")
                    or ""
                ),
                "config_fingerprint": str(
                    reuse_identity.get("config_fingerprint")
                    or reusable_record.get("source_settings_revision")
                    or ""
                ),
                "policy_fingerprint": str(reuse_identity.get("policy_fingerprint") or ""),
                "scope": str(reuse_identity.get("scope") or ""),
                "generation_status": str(reusable_record.get("generation_status") or ""),
            }
            matched, _reason = verify_indexed_reuse_candidate(
                expected_key,
                candidate_meta,
                allowed_scopes=cv_generation_allowed_scopes,
                allowed_statuses=("generated",),
            )
            if not matched or expected_key is None:
                return None

            structured_cv_raw = reusable_record.get("cv_structured")
            structured_cv_final = dict(structured_cv_raw) if isinstance(structured_cv_raw, dict) else None
            markdown_native = structured_cv_final is None
            quality_warnings_raw = reusable_record.get("quality_warnings")
            warnings = (
                list(quality_warnings_raw.get("warnings") or [])
                if isinstance(quality_warnings_raw, Mapping)
                else []
            )
            render_acceptance_raw = (
                quality_warnings_raw.get("render_proof") or quality_warnings_raw.get("render_acceptance")
                if isinstance(quality_warnings_raw, Mapping)
                else None
            )
            render_acceptance = dict(render_acceptance_raw) if isinstance(render_acceptance_raw, Mapping) else {}
            raw_pdf_blob = reusable_record.get("pdf_content_blob")
            pdf_content: bytes | None = (
                bytes(raw_pdf_blob)
                if isinstance(raw_pdf_blob, (bytes, bytearray, memoryview)) and len(raw_pdf_blob) > 0
                else None
            )
            content_checksum = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
            stored_pdf_status = str(reusable_record.get("pdf_status") or "").strip().lower()
            stored_pdf_len = reusable_record.get("pdf_content_length")
            try:
                stored_pdf_len_int = int(stored_pdf_len) if stored_pdf_len is not None else None
            except (TypeError, ValueError):
                stored_pdf_len_int = -1
            stored_pdf_sum = str(reusable_record.get("pdf_content_checksum") or "").strip().lower()
            stored_bytes_ok = (
                pdf_content is not None
                and stored_pdf_status != "failed"
                and (stored_pdf_len_int is None or stored_pdf_len_int == len(pdf_content))
                and (not stored_pdf_sum or stored_pdf_sum == hashlib.sha256(pdf_content).hexdigest())
            )
            candidate_identities: list[dict[str, Any]] = []
            if isinstance(structured_cv_final, dict):
                candidate_identities.append(build_render_proof_identity(structured_cv_final, config))
            if isinstance(config, dict):
                candidate_identities.append(build_markdown_render_proof_identity(markdown, config))
            proof_verified = False
            if stored_bytes_ok and bool(render_acceptance):
                for expected_identity in candidate_identities or [None]:
                    if verify_render_proof(
                        render_acceptance,
                        content_checksum=content_checksum,
                        artifact_bytes=pdf_content,
                        expected_renderer_identity=expected_identity,
                    ).verified:
                        proof_verified = True
                        break

            reused_version_id = str(reusable_record.get("version_id") or "").strip() or None
            source_had_stale_pdf = bool(
                (not proof_verified)
                and (
                    raw_pdf_blob is not None
                    or render_acceptance
                    or stored_pdf_status == "generated"
                )
            )
            reused_markdown_rerendered = False
            pdf_error_code: str | None = None
            pdf_error_message: str | None = None
            result_status = "accepted"
            pdf_status = "generated"
            result_error: dict[str, Any] | None = None

            if not proof_verified:
                pdf_content = None
                render_acceptance = {}
                rerender_job_id = str(job.get("run_job_id") or analysis_record.get("run_job_id") or "").strip()
                if not rerender_job_id:
                    rerender_job_id = hashlib.sha256(str(job.get("job_url") or "").encode("utf-8")).hexdigest()[:16]
                rerender_dir = Path("artifacts") / f"live_run_{run_id}" / "cv" / rerender_job_id / "prompt-first-workflow"
                rerender_dir.mkdir(parents=True, exist_ok=True)
                rerender_identity = (
                    build_markdown_render_proof_identity(markdown, config)
                    if isinstance(config, dict)
                    else None
                )
                if cancellation_check and cancellation_check():
                    raise PipelineCancelled("Cancelled before CV PDF rendering")
                try:
                    rerender_result = render_cv_native_acceptance(
                        markdown,
                        config,
                        output_dir=rerender_dir,
                        artifact_name="cv",
                        markdown_native=True,
                    )
                    if cancellation_check and cancellation_check():
                        raise PipelineCancelled("Cancelled during CV PDF rendering")
                    rerender_acceptance = dict(rerender_result) if isinstance(rerender_result, Mapping) else {}
                    pdf_path_value = str(rerender_acceptance.get("artifact_pdf_path") or "").strip()
                    rerender_pdf_bytes: bytes | None = None
                    if pdf_path_value:
                        pdf_path = Path(pdf_path_value)
                        if not pdf_path.is_absolute() and not pdf_path.is_file():
                            pdf_path = rerender_dir / pdf_path
                        if pdf_path.is_file():
                            rerender_pdf_bytes = pdf_path.read_bytes()
                    rerender_check = verify_render_proof(
                        rerender_acceptance,
                        content_checksum=content_checksum,
                        artifact_bytes=rerender_pdf_bytes,
                        expected_renderer_identity=rerender_identity,
                    )
                    if rerender_pdf_bytes is not None and rerender_check.verified:
                        pdf_content = rerender_pdf_bytes
                        render_acceptance = rerender_acceptance
                        proof_verified = True
                        reused_markdown_rerendered = True
                    else:
                        pdf_error_code = str(
                            rerender_check.reason
                            or rerender_acceptance.get("diagnostic_code")
                            or rerender_acceptance.get("error_code")
                            or "renderer_execution_failed"
                        )[:64]
                        pdf_error_message = str(
                            rerender_acceptance.get("error_message")
                            or "Canonical PDF rendering or proof verification failed for reused Markdown."
                        )[:240]
                except PipelineCancelled:
                    raise
                except Exception as exc:
                    pdf_error_code = str(getattr(exc, "diagnostic_code", None) or "renderer_execution_failed")[:64]
                    pdf_error_message = " ".join(str(exc or "Canonical PDF rendering failed.").split())[:240]

                if not proof_verified:
                    result_status = "pdf_failed"
                    pdf_status = "failed"
                    pdf_content = None
                    render_acceptance = {}
                    result_error = {
                        "stage": "render",
                        "code": pdf_error_code or "renderer_execution_failed",
                        "diagnostic_code": pdf_error_code or "renderer_execution_failed",
                    }
                    if source_had_stale_pdf:
                        _detach_stale_reused_source_pdf(
                            reused_version_id,
                            reason=pdf_error_code or "pdf_render_proof_mismatch",
                            error_message=pdf_error_message or "Stale reused PDF detached after rerender failure.",
                        )

            source_run_id = str(reusable_record.get("run_id") or "").strip() or None
            fit = str(analysis_record.get("fit_classification") or reusable_record.get("fit_classification") or "skip")
            evidence_used = list(generation_state.get("evidence_used") or [])
            evidence_selection_summary = dict(generation_state.get("evidence_selection_summary") or {})
            analysis_input_summary = dict(generation_state.get("analysis_input_summary") or {})
            gap = generation_state.get("gap")
            validation_final: dict[str, Any] = {
                "valid": True,
                "validator_verdict": "PASS",
                "markdown_checks_passed": True,
                "missing_sections": [],
            }
            generation_result: dict[str, Any] = {
                "status": result_status,
                "markdown_native": markdown_native,
                "reused_markdown_rerendered": reused_markdown_rerendered,
                "source_had_stale_pdf": source_had_stale_pdf,
                "fit_classification": fit,
                "markdown_final": markdown,
                "structured_cv_final": structured_cv_final,
                "validation": validation_final,
                "review_diagnostics": None,
                "content_quality": "validated",
                "termination_reason": "reused_exact_match",
                "termination_context": {"reason": "reused_exact_match"},
                "evidence_used": evidence_used,
                "gap_summary": dict(gap or {}) if isinstance(gap, Mapping) else {},
                "quality_warnings": warnings,
                "application_requirements": (
                    list(quality_warnings_raw.get("application_requirements") or [])
                    if isinstance(quality_warnings_raw, Mapping) else []
                ),
                "application_informational_warnings": (
                    list(quality_warnings_raw.get("application_informational_warnings") or [])
                    if isinstance(quality_warnings_raw, Mapping) else []
                ),
                "pdf_status": pdf_status,
                "pdf_error_code": pdf_error_code,
                "pdf_error_message": pdf_error_message,
                "render_acceptance": render_acceptance,
                "page_fit_status": render_acceptance.get("page_fit_status"),
                "cv_generation_input_fingerprint": reuse_fingerprint,
                "cv_generation_reuse_status": "reused_exact_match",
                "reused_cv_version_id": reused_version_id,
                "reuse_decision": build_reuse_decision(
                    decision="reused_exact_match",
                    reason_code="exact_fingerprint_match",
                    fingerprint=reuse_fingerprint,
                    source_run_id=source_run_id,
                    source_artifact_type="cv_generation",
                    reuse_key=expected_key.reuse_key,
                ),
                "error": result_error,
                "llm_runtime_observations": [],
                "cv_generation_trace": None,
                "run_job_id": str(job.get("run_job_id") or "").strip() or None,
            }
            return {
                "should_continue": False,
                "deferred_reporter_payload": None,
                "canonical_result": generation_result,
                "pdf_content": pdf_content,
                "fit": fit,
                "analysis_input_summary": analysis_input_summary,
                "evidence_used": evidence_used,
                "evidence_selection_summary": evidence_selection_summary,
                "gap": gap,
                "structured_cv_initial": structured_cv_final,
                "validation_initial": dict(validation_final),
                "repair_attempt": dict(_EMPTY_REPAIR_ATTEMPT),
                "structured_cv_final": structured_cv_final,
                "markdown_final": markdown,
                "job_llm_runtime_observations": [],
                "job_cv_generation_model_value": str(
                    reusable_record.get("cv_generation_model") or cv_generation_model_value or ""
                )
                or None,
                "job_cv_generation_trace": None,
                "generation_attempt_count": 1,
                "structured_cv": structured_cv_final,
                "cv": markdown,
                "validation": validation_final,
            }

        def _run_canonical_cv_generation(
            *,
            analysis_record: dict[str, Any],
            job: dict[str, Any],
            generation_state: dict[str, Any],
            generation_worker_slot: int,
            generation_started_at_iso: str,
            reusable_record: dict[str, Any] | None,
            reuse_fingerprint: str = "",
            reuse_lookup_meta: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            reused_outcome = _build_reused_cv_generation_outcome(
                analysis_record=analysis_record,
                job=job,
                generation_state=generation_state,
                generation_worker_slot=generation_worker_slot,
                generation_started_at_iso=generation_started_at_iso,
                reusable_record=reusable_record,
                reuse_fingerprint=reuse_fingerprint,
            )
            if reused_outcome is not None:
                logger.info(
                    "[run_id=%s] Reused indexed CV version %s for %s",
                    run_id,
                    (reusable_record or {}).get("version_id"),
                    job.get("job_url"),
                )
                return reused_outcome
            if (
                reusable_record is None
                and isinstance(reuse_lookup_meta, Mapping)
                and str(reuse_lookup_meta.get("lookup_status") or "") == "incomplete"
            ):
                expected_key = _expected_cv_reuse_key(reuse_fingerprint)
                fit = str(analysis_record.get("fit_classification") or "skip")
                incomplete_result = {
                    "status": "generation_failed",
                    "job_url": str(job.get("job_url") or ""),
                    "job_title": str(job.get("title") or job.get("job_title") or ""),
                    "fit_classification": fit,
                    "ranking_fit_label": _authoritative_ranking_fit_label(job, fit),
                    "structured_cv_initial": None,
                    "validation_initial": None,
                    "structured_cv_final": None,
                    "markdown_final": None,
                    "validation": {"valid": False, "missing_sections": []},
                    "cv_generation_input_fingerprint": reuse_fingerprint or None,
                    "cv_generation_reuse_status": "lookup_incomplete",
                    "reuse_decision": build_reuse_decision(
                        decision="lookup_incomplete",
                        reason_code="reuse_scan_cap_reached",
                        fingerprint=reuse_fingerprint or None,
                        source_artifact_type="cv_generation",
                        reuse_key=expected_key.reuse_key if expected_key is not None else None,
                    ),
                    "error": {
                        "stage": "reuse_lookup",
                        "code": "reuse_scan_cap_reached",
                        "diagnostic_code": "reuse_scan_cap_reached",
                        "source": "pipeline_cv_reuse",
                        "scope": "item",
                        "retryable": True,
                    },
                    "llm_runtime_observations": [],
                    "cv_generation_trace": None,
                }
                return {
                    "should_continue": True,
                    "deferred_reporter_payload": None,
                    "canonical_result": incomplete_result,
                    "pdf_content": None,
                    "fit": fit,
                    "analysis_input_summary": dict(generation_state.get("analysis_input_summary") or {}),
                    "evidence_used": list(generation_state.get("evidence_used") or []),
                    "evidence_selection_summary": dict(generation_state.get("evidence_selection_summary") or {}),
                    "gap": generation_state.get("gap"),
                    "structured_cv_initial": None,
                    "validation_initial": None,
                    "repair_attempt": dict(_EMPTY_REPAIR_ATTEMPT),
                    "structured_cv_final": None,
                    "markdown_final": None,
                    "job_llm_runtime_observations": [],
                    "job_cv_generation_model_value": None,
                    "job_cv_generation_trace": None,
                    "generation_attempt_count": 1,
                    "structured_cv": None,
                    "cv": "",
                    "validation": {"valid": False, "missing_sections": []},
                }
            run_job_id = str(job.get("run_job_id") or analysis_record.get("run_job_id") or "").strip()
            if not run_job_id:
                run_job_id = hashlib.sha256(str(job.get("job_url") or "").encode("utf-8")).hexdigest()[:16]
            artifact_dir = Path("artifacts") / f"live_run_{run_id}" / "cv" / run_job_id
            artifact_dir.mkdir(parents=True, exist_ok=True)
            workflow_settings = dict(((config.get("cv") or {}).get("workflow") or {}))
            candidate_dir = artifact_dir / "prompt-first-workflow"
            def _cv_workflow_cancellation_callback() -> None:
                if cancellation_check is not None and cancellation_check():
                    raise PipelineCancelled("Cancelled during CV workflow")

            try:
                workflow_kwargs: dict[str, Any] = {
                    "job": job,
                    "profile": profile or {},
                    "config": config,
                    "selected_evidence": list(generation_state.get("evidence_used") or []),
                    "evidence_selection_summary": dict(generation_state.get("evidence_selection_summary") or {}),
                    "requirement_context": {
                        "analysis_input_summary": dict(generation_state.get("analysis_input_summary") or {}),
                        "analysis_grounding": generation_state.get("analysis_grounding"),
                        "gap_summary": generation_state.get("gap"),
                        "clause_coverage": dict(generation_state.get("clause_coverage") or {}),
                        "qualifiers": dict(generation_state.get("qualifiers") or {}),
                        "selection_reason": generation_state.get("selection_reason"),
                        "authoritative_score": generation_state.get("authoritative_score"),
                        "authoritative_rank": generation_state.get("authoritative_rank"),
                    },
                    "artifact_dir": candidate_dir,
                    "force_regenerate": workflow_settings.get("regenerate") is True,
                }
                if cancellation_check is not None:
                    workflow_kwargs["cancellation_callback"] = _cv_workflow_cancellation_callback
                workflow_result = _run_cv_workflow_generation(**workflow_kwargs)
            except PipelineCancelled:
                raise
            except Exception as exc:
                workflow_result = {"outcome": "technical_failure", "reason": type(exc).__name__}
            generation_state["cv_workflow"] = {
                "outcome": str(workflow_result.get("outcome") or "unknown"),
                "artifact_dir": str(candidate_dir),
            }
            logger.info(
                "[run_id=%s] LangGraph CV workflow for %s: %s",
                run_id,
                job.get("job_url"),
                generation_state["cv_workflow"]["outcome"],
            )
            generation_result = _adapt_cv_workflow_result(
                workflow_result,
                fit_classification=str(analysis_record.get("fit_classification") or "skip"),
                selected_evidence=list(generation_state.get("evidence_used") or []),
                gap_summary=dict(generation_state.get("gap") or {}),
            )
            semantic_alignment = dict(generation_state.get("evidence_selection_summary") or {}).get("semantic_alignment")
            if isinstance(semantic_alignment, dict) and semantic_alignment:
                generation_result["semantic_retrieval"] = semantic_alignment
            render_acceptance = dict(generation_result.get("render_acceptance") or {})
            pdf_path = str(render_acceptance.get("artifact_pdf_path") or "").strip()
            from fitcv.cv_workflow.runtime import read_optional_pdf_artifact

            pdf_content = read_optional_pdf_artifact(pdf_path)
            _emit_cv_generation_invoked_event(
                state=generation_state,
                cv_generation_model_value=_resolved_cv_generation_model(
                    cv_generation_model_value,
                    list(generation_result.get("llm_runtime_observations") or []),
                ),
            )
            generation_result["workflow_input_fingerprint"] = (
                str(workflow_result.get("input_fingerprint") or "").strip() or None
            )
            if reuse_fingerprint:
                generation_result["cv_generation_input_fingerprint"] = reuse_fingerprint
            if not cv_generation_reuse_enabled and not generation_result.get("last_attempt_failure"):
                generation_result["cv_generation_reuse_status"] = "reuse_disabled"
            generation_result["run_job_id"] = str(job.get("run_job_id") or "").strip() or None
            status = str(generation_result.get("status") or "generation_failed")
            fit = str(generation_result.get("fit_classification") or "skip")
            analysis_input_summary = dict(generation_result.get("analysis_input_summary") or {})
            evidence_used = list(generation_result.get("evidence_used") or [])
            evidence_selection_summary = dict(generation_result.get("evidence_selection_summary") or {})
            gap = generation_result.get("gap_summary")
            structured_cv_initial = cast(dict[str, Any] | None, generation_result.get("structured_cv_initial"))
            validation_initial = cast(dict[str, Any] | None, generation_result.get("validation_initial"))
            validation_final = cast(dict[str, Any] | None, generation_result.get("validation"))
            repair_attempt = dict(generation_result.get("repair_attempt") or _EMPTY_REPAIR_ATTEMPT)
            structured_cv_final = cast(dict[str, Any] | None, generation_result.get("structured_cv_final"))
            markdown_final = cast(str | None, generation_result.get("markdown_final"))
            llm_runtime_observations = cast(list[dict[str, Any]], generation_result.get("llm_runtime_observations") or [])
            cv_generation_trace = cast(dict[str, Any] | None, generation_result.get("cv_generation_trace"))
            generation_metrics = _extract_generation_trace_metrics(cv_generation_trace)
            attempt_count = max(int(generation_metrics["attempt_count"]), 1)
            cv_generation_model = _resolved_cv_generation_model(
                cv_generation_model_value,
                llm_runtime_observations,
            )
            reason_payload = cast(
                dict[str, str] | None,
                generation_result.get("outcome_reason") or generation_result.get("error"),
            )
            reporter_payload = None
            if reporter is not None:
                reporter_payload = {
                    "channel": "layer4_cv_generation_result",
                    "level": "info",
                    "message": f"CV generation result for {job.get('job_url')}: {status}",
                    "payload": _bounded_event_payload(
                        event_name="cv_generation_result",
                        event_family="decision",
                        source_stage="cv_generation",
                        event_status="completed",
                        job_url=str(job.get("job_url") or ""),
                        deterministic_outcome=status,
                        fallback_used=False,
                        input_snapshot={
                            "ranking_fit_label": _authoritative_ranking_fit_label(job, fit),
                            "fit_classification": fit,
                        },
                        output_snapshot={
                            "status": status,
                            "reuse_status": str(generation_result.get("cv_generation_reuse_status") or ""),
                            "reused_cv_version_id": str(generation_result.get("reused_cv_version_id") or ""),
                            "cv_generation_input_fingerprint": str(
                                generation_result.get("cv_generation_input_fingerprint") or ""
                            ),
                            "review_required_reason_code": str(
                                generation_result.get("review_required_reason_code") or ""
                            ),
                            "validation_evidence_fingerprint": str(
                                generation_result.get("validation_evidence_fingerprint") or ""
                            ),
                            "attempt_count": attempt_count,
                            "retry_count": max(attempt_count - 1, 0),
                            "configured_concurrency": int(configured_cv_generation_concurrency),
                            "cv_generation_concurrency_effective": int(
                                cv_generation_effective_concurrency
                            ),
                            "worker_slot": int(generation_worker_slot),
                            "started_at": generation_started_at_iso,
                            "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        },
                        artifact_refs={"stage_id": "cv_generation"},
                    ),
                }
            if not _is_persistable_cv_generation_result(generation_result, config, pdf_content):
                debug_record = _build_cv_generation_debug_record(
                    generation_result=generation_result,
                    enabled_sections=enabled_cv_sections,
                    cv_generation_model=cv_generation_model,
                    cv_prompt_id=cv_prompt_id_value,
                    cv_prompt_template_path=cv_prompt_template_path_value,
                    attempt_count=attempt_count,
                    job=job,
                )
                return {
                    "should_continue": True,
                    "deferred_debug_record": debug_record,
                    "deferred_reporter_payload": reporter_payload,
                    "canonical_result": generation_result,
                    "pdf_content": pdf_content,
                    "fit": fit,
                    "analysis_input_summary": analysis_input_summary,
                    "evidence_used": evidence_used,
                    "evidence_selection_summary": evidence_selection_summary,
                    "gap": gap,
                    "structured_cv_initial": structured_cv_initial,
                    "validation_initial": validation_initial,
                    "repair_attempt": repair_attempt,
                    "structured_cv_final": structured_cv_final,
                    "markdown_final": markdown_final,
                    "job_llm_runtime_observations": llm_runtime_observations,
                    "job_cv_generation_model_value": cv_generation_model,
                    "job_cv_generation_trace": cv_generation_trace,
                    "generation_attempt_count": attempt_count,
                    "structured_cv": structured_cv_final,
                    "cv": str(markdown_final or ""),
                    "validation": dict(validation_final or {"valid": True, "missing_sections": []}),
                }
            return {
                "should_continue": False,
                "deferred_reporter_payload": reporter_payload,
                "canonical_result": generation_result,
                "pdf_content": pdf_content,
                "fit": fit,
                "analysis_input_summary": analysis_input_summary,
                "evidence_used": evidence_used,
                "evidence_selection_summary": evidence_selection_summary,
                "gap": gap,
                "structured_cv_initial": structured_cv_initial,
                "validation_initial": validation_initial,
                "repair_attempt": repair_attempt,
                "structured_cv_final": structured_cv_final,
                "markdown_final": markdown_final,
                "job_llm_runtime_observations": llm_runtime_observations,
                "job_cv_generation_model_value": cv_generation_model,
                "job_cv_generation_trace": cv_generation_trace,
                "generation_attempt_count": attempt_count,
                "structured_cv": structured_cv_final,
                "cv": str(markdown_final or ""),
                "validation": dict(validation_final or {"valid": True, "missing_sections": []}),
            }

        def _compute_cv_generation_outcome(
            *,
            analysis_record: dict[str, Any],
            job: dict[str, Any],
            generation_state: dict[str, Any],
            generation_worker_slot: int,
            generation_started_at_iso: str,
            reusable_record: dict[str, Any] | None,
            reuse_fingerprint: str = "",
            reuse_lookup_meta: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            return _run_canonical_cv_generation(
                analysis_record=analysis_record,
                job=job,
                generation_state=generation_state,
                generation_worker_slot=generation_worker_slot,
                generation_started_at_iso=generation_started_at_iso,
                reusable_record=reusable_record,
                reuse_fingerprint=reuse_fingerprint,
                reuse_lookup_meta=reuse_lookup_meta,
            )

        generation_runtime_by_index: dict[int, dict[str, Any]] = {}

        def _compute_for_index(
            generation_index: int,
            runtime: dict[str, Any],
            reusable_record: dict[str, Any] | None,
        ) -> dict[str, Any]:
            preparation_exception = runtime["generation_state"].get("preparation_exception")
            try:
                if cancellation_check and cancellation_check():
                    raise PipelineCancelled("Cancelled during CV generation")
                if isinstance(preparation_exception, Exception):
                    raise preparation_exception
                return _compute_cv_generation_outcome(
                    analysis_record=cast(dict[str, Any], runtime["analysis_record"]),
                    job=cast(dict[str, Any], runtime["job"]),
                    generation_state=cast(dict[str, Any], runtime["generation_state"]),
                    generation_worker_slot=int(runtime["generation_worker_slot"]),
                    generation_started_at_iso=str(runtime["generation_started_at_iso"]),
                    reusable_record=reusable_record,
                    reuse_fingerprint=str(runtime.get("reuse_fingerprint") or ""),
                    reuse_lookup_meta=runtime.get("reuse_lookup_meta"),
                )
            except PipelineCancelled:
                raise
            except Exception as exc:
                return {"_compute_exception": exc, "pipeline_retry_count": 0}

        settled_results_by_index: dict[int, list[dict[str, Any]]] = {}
        settled_debug_by_index: dict[int, list[dict[str, Any]]] = {}

        def _settle_cv_generation_item(
            generation_index: int,
            compute_outcome_input: dict[str, Any],
        ) -> None:
            debug_count_before = len(cv_generation_debug_records)
            runtime = generation_runtime_by_index[generation_index]
            analysis_record = cast(dict[str, Any], runtime["analysis_record"])
            generation_state = cast(dict[str, Any], runtime["generation_state"])
            cv_generation_started_monotonic = cast(float, runtime["cv_generation_started_monotonic"])
            job = cast(dict[str, Any], runtime["job"])
            evidence = cast(list[dict[str, Any]], runtime["evidence"])
            evidence_used = cast(list[dict[str, Any]], runtime["evidence_used"])
            evidence_selection_summary = cast(dict[str, Any], runtime["evidence_selection_summary"])
            analysis_input_summary = cast(dict[str, Any], runtime["analysis_input_summary"])
            analysis_grounding = cast(AnalysisGroundingPayload, runtime["analysis_grounding"])
            gap = runtime["gap"]
            fit = str(runtime["fit"] or "skip")
            structured_cv_initial = cast(dict[str, Any] | None, runtime["structured_cv_initial"])
            validation_initial = cast(dict[str, Any] | None, runtime["validation_initial"])
            repair_attempt = cast(dict[str, Any], runtime["repair_attempt"])
            structured_cv_final = cast(dict[str, Any] | None, runtime["structured_cv_final"])
            markdown_final = cast(str | None, runtime["markdown_final"])
            job_llm_runtime_observations = cast(list[dict[str, Any]], runtime["job_llm_runtime_observations"])
            job_cv_generation_model_value = cast(str | None, runtime["job_cv_generation_model_value"])
            job_cv_generation_trace = cast(dict[str, Any] | None, runtime["job_cv_generation_trace"])
            generation_attempt_count = int(runtime["generation_attempt_count"])
            reuse_fingerprint = str(cv_generation_fingerprint_by_index.get(generation_index) or "").strip()
            try:
                compute_outcome = compute_outcome_input
                compute_exception = cast(Exception | None, compute_outcome.get("_compute_exception"))
                if compute_exception is not None:
                    raise compute_exception

                canonical_outcome = compute_outcome
                generation_state["pipeline_retry_count"] = int(canonical_outcome.get("pipeline_retry_count") or 0)
                if cast(bool, canonical_outcome["should_continue"]):
                    deferred_reporter_payload = cast(
                        dict[str, Any] | None,
                        canonical_outcome.get("deferred_reporter_payload"),
                    )
                    if deferred_reporter_payload is not None and reporter is not None:
                        try:
                            reporter.emit(
                                str(deferred_reporter_payload.get("channel") or "layer4_cv_generation_result"),
                                str(deferred_reporter_payload.get("level") or "info"),
                                str(deferred_reporter_payload.get("message") or ""),
                                cast(dict[str, Any], deferred_reporter_payload.get("payload") or {}),
                            )  # type: ignore[union-attr]
                        except Exception:
                            logger.warning("[run_id=%s] Failed to publish CV outcome event", run_id, exc_info=True)
                    deferred_debug_record = cast(
                        dict[str, Any] | None,
                        canonical_outcome.get("deferred_debug_record"),
                    )
                    generation_state["canonical_result"] = canonical_outcome.get("canonical_result")
                    generation_state["pdf_content"] = canonical_outcome.get("pdf_content")
                    for state_key in (
                        "fit",
                        "analysis_input_summary",
                        "evidence_used",
                        "evidence_selection_summary",
                        "gap",
                        "structured_cv_initial",
                        "validation_initial",
                        "repair_attempt",
                        "structured_cv_final",
                        "markdown_final",
                        "job_llm_runtime_observations",
                        "job_cv_generation_model_value",
                        "job_cv_generation_trace",
                        "generation_attempt_count",
                    ):
                        if state_key in canonical_outcome:
                            generation_state[state_key] = canonical_outcome[state_key]
                    canonical_result = canonical_outcome.get("canonical_result")
                    canonical_status = (
                        str(canonical_result.get("status") or "")
                        if isinstance(canonical_result, dict)
                        else ""
                    )
                    if canonical_status in {
                        "validation_failed",
                        "generation_failed",
                        "pdf_failed",
                        "persistence_failed",
                    }:
                        failure_note = _build_operator_note(
                            status=canonical_status,
                            error=cast(dict[str, str] | None, (canonical_result or {}).get("error"))
                            if isinstance(canonical_result, dict)
                            else None,
                            validation_initial=cast(dict[str, Any] | None, generation_state.get("validation_initial")),
                        ) or "CV generation result was not persistable."
                        generation_state["canonical_result"] = _handle_cv_generation_failure(
                            state=generation_state,
                            analysis_record=analysis_record,
                            structured_cv_final=cast(dict[str, Any] | None, canonical_outcome.get("structured_cv_final")),
                            markdown_final=cast(str | None, canonical_outcome.get("markdown_final")),
                            cv_prompt_id_value=cv_prompt_id_value,
                            cv_prompt_template_path_value=cv_prompt_template_path_value,
                            enabled_cv_sections=enabled_cv_sections,
                            latency_ms=int((time.monotonic() - cv_generation_started_monotonic) * 1000),
                            run_id=run_id,
                            exc=RuntimeError(str(failure_note)[:500]),
                            cv_generation_input_fingerprint=reuse_fingerprint or None,
                        )
                    elif deferred_debug_record is not None:
                        cv_generation_debug_records.append(deferred_debug_record)
                    settled_debug_by_index[generation_index] = cv_generation_debug_records[debug_count_before:]
                    del cv_generation_debug_records[debug_count_before:]
                    return
                fit = str(canonical_outcome["fit"] or fit)
                analysis_input_summary = cast(dict[str, Any], canonical_outcome["analysis_input_summary"])
                evidence_used = cast(list[dict[str, Any]], canonical_outcome["evidence_used"])
                evidence_selection_summary = cast(dict[str, Any], canonical_outcome["evidence_selection_summary"])
                gap = canonical_outcome["gap"]
                structured_cv_initial = cast(dict[str, Any] | None, canonical_outcome["structured_cv_initial"])
                validation_initial = cast(dict[str, Any] | None, canonical_outcome["validation_initial"])
                repair_attempt = cast(dict[str, Any], canonical_outcome["repair_attempt"])
                structured_cv_final = cast(dict[str, Any] | None, canonical_outcome["structured_cv_final"])
                markdown_final = cast(str | None, canonical_outcome["markdown_final"])
                job_llm_runtime_observations = cast(list[dict[str, Any]], canonical_outcome["job_llm_runtime_observations"])
                job_cv_generation_model_value = cast(str | None, canonical_outcome["job_cv_generation_model_value"])
                job_cv_generation_trace = cast(dict[str, Any] | None, canonical_outcome["job_cv_generation_trace"])
                generation_attempt_count = int(canonical_outcome["generation_attempt_count"])
                structured_cv = cast(dict[str, Any] | None, canonical_outcome["structured_cv"])
                cv = str(canonical_outcome["cv"] or "")
                validation = cast(dict[str, Any], canonical_outcome["validation"])
                generation_state["canonical_result"] = canonical_outcome.get("canonical_result")
                generation_state["pdf_content"] = canonical_outcome.get("pdf_content")
                generation_state["fit"] = fit
                generation_state["evidence_used"] = evidence_used
                generation_state["evidence_selection_summary"] = evidence_selection_summary
                generation_state["analysis_input_summary"] = analysis_input_summary
                generation_state["gap"] = gap
                generation_state["structured_cv_initial"] = structured_cv_initial
                generation_state["validation_initial"] = validation_initial
                generation_state["repair_attempt"] = repair_attempt
                generation_state["structured_cv_final"] = structured_cv_final
                generation_state["markdown_final"] = markdown_final
                generation_state["job_llm_runtime_observations"] = job_llm_runtime_observations
                generation_state["job_cv_generation_model_value"] = job_cv_generation_model_value
                generation_state["job_cv_generation_trace"] = job_cv_generation_trace
                generation_state["generation_attempt_count"] = generation_attempt_count

                result_count_before = len(results)
                should_continue, structured_cv_final, markdown_final = _execute_cv_generation_item(
                    generation_state=generation_state,
                    analysis_record=analysis_record,
                    validation=validation,
                    structured_cv=structured_cv,
                    cv=cv,
                    fit=fit,
                    gap=gap,
                    evidence=evidence,
                    job=job,
                    analysis_grounding=analysis_grounding,
                    cv_generation_started_monotonic=cv_generation_started_monotonic,
                    structured_cv_final=structured_cv_final,
                    markdown_final=markdown_final,
                    job_cv_generation_model_value=job_cv_generation_model_value,
                    job_llm_runtime_observations=job_llm_runtime_observations,
                    job_cv_generation_trace=job_cv_generation_trace,
                    generation_attempt_count=generation_attempt_count,
                    validation_initial=validation_initial,
                    repair_attempt=repair_attempt,
                    evidence_used=evidence_used,
                    evidence_selection_summary=evidence_selection_summary,
                    analysis_input_summary=analysis_input_summary,
                    cv_generation_input_fingerprint=reuse_fingerprint or None,
                    pdf_content=cast(bytes | None, generation_state.get("pdf_content")),
                )
                settled_results_by_index[generation_index] = results[result_count_before:]
                del results[result_count_before:]
                settled_debug_by_index[generation_index] = cv_generation_debug_records[debug_count_before:]
                del cv_generation_debug_records[debug_count_before:]
                if should_continue:
                    return

            except Exception as exc:  # per-job failure — log and skip, don't crash the run
                generation_state["canonical_result"] = _handle_cv_generation_failure(
                    state=generation_state,
                    analysis_record=analysis_record,
                    structured_cv_final=structured_cv_final,
                    markdown_final=markdown_final,
                    cv_prompt_id_value=cv_prompt_id_value,
                    cv_prompt_template_path_value=cv_prompt_template_path_value,
                    enabled_cv_sections=enabled_cv_sections,
                    latency_ms=int((time.monotonic() - cv_generation_started_monotonic) * 1000),
                    run_id=run_id,
                    exc=exc,
                    cv_generation_input_fingerprint=reuse_fingerprint or None,
                )
                settled_debug_by_index[generation_index] = cv_generation_debug_records[debug_count_before:]
                del cv_generation_debug_records[debug_count_before:]
                return

        handoff_failures_by_index: dict[int, dict[str, Any]] = {}
        flushed_generated_debug_records: list[dict[str, Any]] = []
        settled_gen_indices: set[int] = set()
        ready_count = 0
        next_flush_index = 0

        def _flush_settled_in_order() -> None:
            nonlocal next_flush_index
            while next_flush_index < total_candidates:
                if next_flush_index in handoff_failures_by_index:
                    next_flush_index += 1
                    continue
                if next_flush_index in settled_gen_indices:
                    results.extend(settled_results_by_index.pop(next_flush_index, []))
                    flushed_generated_debug_records.extend(
                        settled_debug_by_index.pop(next_flush_index, [])
                    )
                    next_flush_index += 1
                    continue
                break

        if total_candidates > 0:
            generation_capacity = max(1, cv_generation_effective_concurrency)
            prep_concurrency = generation_capacity
            prepared_queue_capacity = generation_capacity
            next_prep_index = 0
            pending_prep_futures: dict[Future[dict[str, Any]], int] = {}
            prepared_buffer: list[tuple[int, dict[str, Any], dict[str, Any], str]] = []
            pending_gen_futures: dict[Future[dict[str, Any]], int] = {}
            cv_reuse_lookup_cache: dict[str, tuple[dict[str, Any] | None, dict[str, Any]]] = {}
            completed_gen_count = 0
            heartbeat_count = 0
            heartbeat_started_monotonic = time.monotonic()
            last_heartbeat_monotonic = heartbeat_started_monotonic
            heartbeat_interval_secs = 15.0
            cancel_poll_interval_secs = 0.05

            def _record_completed_prep_future(
                prep_future: Future[dict[str, Any]],
                prep_index: int,
            ) -> None:
                nonlocal ready_count
                prep_outcome = prep_future.result()
                if prep_outcome["kind"] == "handoff_failure":
                    failure = prep_outcome["failure"]
                    handoff_failures_by_index[prep_index] = {
                        **failure["job"],
                        "status": str(failure.get("status") or "generation_failed"),
                        "error": {"code": failure["code"], "stage": "ranking"},
                    }
                else:
                    ready_count += 1
                    heapq.heappush(
                        prepared_buffer,
                        (
                            prep_index,
                            prep_outcome["analysis_record"],
                            prep_outcome["work_item"],
                            prep_outcome["reuse_fingerprint"],
                        ),
                    )

            def _settle_done_gen_futures(
                done_items: list[tuple[Future[dict[str, Any]], int]],
            ) -> PipelineCancelled | None:
                nonlocal completed_gen_count
                cancelled_exc: PipelineCancelled | None = None
                for future, input_index in sorted(done_items, key=lambda item: item[1]):
                    if future.cancelled():
                        continue
                    try:
                        compute_outcome = future.result()
                    except PipelineCancelled as exc:
                        if cancelled_exc is None:
                            cancelled_exc = exc
                        continue
                    except Exception as exc:
                        compute_outcome = {"_compute_exception": exc}
                    compute_exc = compute_outcome.get("_compute_exception")
                    if isinstance(compute_exc, PipelineCancelled):
                        if cancelled_exc is None:
                            cancelled_exc = compute_exc
                        continue
                    completed_gen_count += 1
                    _settle_cv_generation_item(input_index, compute_outcome)
                    settled_gen_indices.add(input_index)
                    generation_runtime_by_index.pop(input_index, None)
                    cv_generation_fingerprint_by_index.pop(input_index, None)
                _flush_settled_in_order()
                return cancelled_exc

            with (
                ThreadPoolExecutor(max_workers=prep_concurrency) as prep_executor,
                ThreadPoolExecutor(max_workers=generation_capacity) as gen_executor,
            ):
                try:
                    while (
                        next_prep_index < total_candidates
                        or pending_prep_futures
                        or prepared_buffer
                        or pending_gen_futures
                    ):
                        if cancellation_check and cancellation_check():
                            raise PipelineCancelled("Cancelled during CV generation")

                        available_gen_slots = generation_capacity - len(pending_gen_futures)
                        if (
                            prepared_buffer
                            and available_gen_slots > 1
                            and len(prepared_buffer) < available_gen_slots
                            and pending_prep_futures
                            and cv_generation_reuse_enabled
                            and not cv_generation_force_regenerate
                        ):
                            coalesce_done, _ = wait(
                                list(pending_prep_futures),
                                timeout=0.01,
                                return_when=ALL_COMPLETED,
                            )
                            coalesce_items = sorted(
                                [
                                    (extra_future, pending_prep_futures.pop(extra_future))
                                    for extra_future in coalesce_done
                                    if extra_future in pending_prep_futures
                                ],
                                key=lambda item: item[1],
                            )
                            coalesce_cancelled: PipelineCancelled | None = None
                            for extra_future, prep_index in coalesce_items:
                                try:
                                    _record_completed_prep_future(extra_future, prep_index)
                                except PipelineCancelled as exc:
                                    if coalesce_cancelled is None:
                                        coalesce_cancelled = exc
                            if coalesce_cancelled is not None:
                                raise coalesce_cancelled

                        admitted_batch: list[tuple[int, dict[str, Any], dict[str, Any], str]] = []
                        while prepared_buffer and len(admitted_batch) < available_gen_slots:
                            admitted_batch.append(heapq.heappop(prepared_buffer))

                        if admitted_batch:
                            if cancellation_check and cancellation_check():
                                raise PipelineCancelled("Cancelled during CV generation")
                            if cv_generation_reuse_enabled and not cv_generation_force_regenerate:
                                batch_fps_to_lookup = list(
                                    dict.fromkeys(
                                        reuse_fp
                                        for _idx, _ar, work_item, reuse_fp in admitted_batch
                                        if reuse_fp
                                        and work_item.get("preparation_exception") is None
                                        and reuse_fp not in cv_reuse_lookup_cache
                                    )
                                )
                                if batch_fps_to_lookup:
                                    batch_matches, batch_meta = _lookup_indexed_reusable_cv_versions_batch(
                                        batch_fps_to_lookup
                                    )
                                    for fp in batch_fps_to_lookup:
                                        _retain_cv_reuse_lookup(
                                            cv_reuse_lookup_cache,
                                            fp,
                                            (
                                                batch_matches.get(fp),
                                                dict(batch_meta.get(fp) or {"lookup_status": "complete"}),
                                            ),
                                        )

                            for input_index, analysis_record, work_item, reuse_fingerprint in admitted_batch:
                                if cancellation_check and cancellation_check():
                                    raise PipelineCancelled("Cancelled during CV generation")
                                if reuse_fingerprint:
                                    cv_generation_fingerprint_by_index[input_index] = reuse_fingerprint
                                reusable_record = None
                                reuse_lookup_meta: dict[str, Any] | None = None
                                if (
                                    cv_generation_reuse_enabled
                                    and not cv_generation_force_regenerate
                                    and reuse_fingerprint
                                    and work_item.get("preparation_exception") is None
                                ):
                                    cached_lookup = cv_reuse_lookup_cache.get(reuse_fingerprint)
                                    if cached_lookup is not None:
                                        reusable_record, reuse_lookup_meta = cached_lookup
                                        lookup_err = (reuse_lookup_meta or {}).get("lookup_error")
                                        if isinstance(lookup_err, Exception):
                                            work_item["preparation_exception"] = lookup_err
                                            reusable_record = None
                                runtime = _begin_cv_generation_item(
                                    input_index, analysis_record, work_item
                                )
                                runtime["reuse_fingerprint"] = reuse_fingerprint
                                runtime["reuse_lookup_meta"] = reuse_lookup_meta
                                generation_runtime_by_index[input_index] = runtime
                                gen_future = gen_executor.submit(
                                    _compute_for_index,
                                    input_index,
                                    runtime,
                                    reusable_record,
                                )
                                pending_gen_futures[gen_future] = input_index

                        while (
                            next_prep_index < total_candidates
                            and len(pending_prep_futures) < prep_concurrency
                            and (len(pending_prep_futures) + len(prepared_buffer)) < prepared_queue_capacity
                        ):
                            if cancellation_check and cancellation_check():
                                raise PipelineCancelled("Cancelled during CV generation")
                            prep_future = prep_executor.submit(_prepare_candidate_item, next_prep_index)
                            pending_prep_futures[prep_future] = next_prep_index
                            next_prep_index += 1

                        active_futures: set[Future[Any]] = set(pending_prep_futures) | set(
                            pending_gen_futures
                        )
                        if not active_futures:
                            break

                        if cancellation_check is None:
                            completed_futures, _ = wait(
                                active_futures,
                                timeout=heartbeat_interval_secs,
                                return_when=FIRST_COMPLETED,
                            )
                        else:
                            completed_futures = set()
                            while True:
                                if cancellation_check():
                                    raise PipelineCancelled("Cancelled during CV generation")
                                remaining_until_heartbeat = max(
                                    0.0,
                                    heartbeat_interval_secs - (time.monotonic() - last_heartbeat_monotonic),
                                )
                                slice_timeout = (
                                    min(cancel_poll_interval_secs, remaining_until_heartbeat)
                                    if remaining_until_heartbeat > 0.0
                                    else cancel_poll_interval_secs
                                )
                                completed_futures, _ = wait(
                                    active_futures,
                                    timeout=slice_timeout,
                                    return_when=FIRST_COMPLETED,
                                )
                                if completed_futures:
                                    break
                                if cancellation_check():
                                    raise PipelineCancelled("Cancelled during CV generation")
                                if (time.monotonic() - last_heartbeat_monotonic) >= heartbeat_interval_secs:
                                    last_heartbeat_monotonic = time.monotonic()
                                    break
                        if not completed_futures:
                            if cancellation_check and cancellation_check():
                                raise PipelineCancelled("Cancelled during CV generation")
                            heartbeat_count += 1
                            if reporter is not None:
                                remaining_items = (
                                    total_candidates
                                    - len(handoff_failures_by_index)
                                    - completed_gen_count
                                )
                                reporter.emit(
                                    "cv_generation_heartbeat",
                                    "info",
                                    "CV generation in progress",
                                    {
                                        "phase": "item_progress",
                                        "generation_total": total_candidates,
                                        "completed_items": completed_gen_count,
                                        "pending_items": remaining_items,
                                        "heartbeat_count": heartbeat_count,
                                        "elapsed_secs": int(
                                            time.monotonic() - heartbeat_started_monotonic
                                        ),
                                        "heartbeat_interval_secs": 15,
                                        "configured_concurrency": int(
                                            configured_cv_generation_concurrency
                                        ),
                                        "cv_generation_concurrency_effective": int(
                                            cv_generation_effective_concurrency
                                        ),
                                    },
                                )
                            continue

                        done_prep_items: list[tuple[Future[dict[str, Any]], int]] = []
                        done_gen_items: list[tuple[Future[dict[str, Any]], int]] = []
                        for future in completed_futures:
                            if future in pending_prep_futures:
                                done_prep_items.append((future, pending_prep_futures.pop(future)))
                            elif future in pending_gen_futures:
                                done_gen_items.append((future, pending_gen_futures.pop(future)))
                        for done_prep in [f for f in list(pending_prep_futures) if f.done()]:
                            done_prep_items.append((done_prep, pending_prep_futures.pop(done_prep)))
                        for done_gen in [f for f in list(pending_gen_futures) if f.done()]:
                            done_gen_items.append((done_gen, pending_gen_futures.pop(done_gen)))

                        batch_cancelled = _settle_done_gen_futures(done_gen_items)
                        for future, input_index in sorted(done_prep_items, key=lambda item: item[1]):
                            try:
                                _record_completed_prep_future(future, input_index)
                            except PipelineCancelled as exc:
                                if batch_cancelled is None:
                                    batch_cancelled = exc
                        if batch_cancelled is not None:
                            raise batch_cancelled
                except BaseException as exc:
                    for active_future in list(pending_prep_futures) + list(pending_gen_futures):
                        active_future.cancel()
                    if isinstance(exc, PipelineCancelled) and pending_gen_futures:
                        completed_gen_items = [
                            (future, pending_gen_futures.pop(future))
                            for future in list(pending_gen_futures)
                            if future.done() and not future.cancelled()
                        ]
                        if completed_gen_items:
                            _settle_done_gen_futures(completed_gen_items)
                    prepared_buffer.clear()
                    generation_runtime_by_index.clear()
                    cv_generation_fingerprint_by_index.clear()
                    raise

        _flush_settled_in_order()
        if cancellation_check and cancellation_check():
            raise PipelineCancelled("Cancelled during CV generation")
        for failure_index in sorted(handoff_failures_by_index):
            cv_generation_debug_records.append(handoff_failures_by_index[failure_index])
        cv_generation_debug_records.extend(flushed_generated_debug_records)

        state["cv_analysis_results"] = cv_analysis_results
        state["ranking_cv_handoffs_by_identity"] = _build_ranking_cv_handoffs_by_identity(
            cv_analysis_results
        )
        state["cv_results"] = results
        state["cv_generation_debug_records"] = cv_generation_debug_records
        stage_transition_artifacts = _build_stage_transition_artifacts(
            raw_jobs=raw_jobs,
            normalized=normalized,
            deduplicated_jobs=deduplicated_jobs,
            pre_filter_rejected_jobs=pre_filter_rejected_jobs,
            enriched=enriched,
            passed_jobs=passed_jobs,
            candidate_filter_rejected_jobs=candidate_filter_rejected_jobs,
            raw_shortlist=raw_shortlist,
            shortlist=shortlist,
            shortlist_audit_rows=shortlist_audit_rows,
            shortlist_diagnostics=shortlist_diagnostics,
            shortlist_admission_manifest=dict(state.get("shortlist_admission_manifest") or {}),
            vector_top_n=vector_top_n,
            candidate_summary=candidate_summary,
            candidate_query_components=candidate_query_components,
            candidate_query_debug=candidate_query_debug,
            ai_scores=ai_scores,
            ranking_inputs=ranking_inputs,
            ranking_input_diagnostics_by_identity=ranking_input_diagnostics_by_identity,
            ranking_admission_manifest=dict(state.get("ranking_admission_manifest") or {}),
            ranked=ranked,
            cv_analysis_results=cv_analysis_results,
            enrich_llm_runtime_observations=enrich_llm_runtime_observations,
            ranking_llm_runtime_observations=ranking_llm_runtime_observations,
            final_top_n=final_top_n,
            cv_generation_debug_records=cv_generation_debug_records,
            profile=profile,
            config=config,
        )
        ranking_reuse_publication_status = "not_required"
        if deferred_ranking_reusable_entries:
            if defer_reuse_publication:
                ranking_reuse_publication_status = "deferred"
            else:
                ranking_reuse_publication_status = _publish_direct_ranking_reuse_after_commit(
                    run_id=run_id,
                    entries=deferred_ranking_reusable_entries,
                )
        late_stage_reuse_snapshots = _build_late_stage_reuse_snapshots(
            ai_scores=ai_scores,
            candidate_identity=(
                ranking_reuse_context.candidate_identity
                if ranking_reuse_context is not None
                else shared_candidate_identity
            ),
            config_fingerprint=(
                ranking_reuse_context.config_fingerprint
                if ranking_reuse_context is not None
                else None
            ),
            policy_fingerprint=(
                ranking_reuse_context.policy_fingerprint
                if ranking_reuse_context is not None
                else None
            ),
            scope=(
                ranking_reuse_context.publish_scope
                if ranking_reuse_context is not None
                else _resolve_run_reuse_source_scope(stop_after_stage)
            ),
        )
        summary: dict[str, Any] = {
            "run_id": run_id,
            "total_jobs": len(raw_jobs),
            "passed_filter": len(passed_jobs),
            "ranked": len(ranked),
            "cvs_generated": sum(
                1
                for item in results
                if str(item.get("generation_status") or "generated") != "pdf_failed"
            ),
            "cv_generation_trace": _build_cv_generation_trace_summary(
                run_id=run_id,
                cv_generation_debug_records=cv_generation_debug_records,
            ),
            "late_stage_reuse_snapshots": late_stage_reuse_snapshots,
            "cv_generation_debug_records": cv_generation_debug_records,
            "mapping_suggestions": _collect_mapping_suggestions(enriched, run_id),
            "stage_transition_artifacts": stage_transition_artifacts,
            "export_results": _build_export_results(
                raw_jobs=raw_jobs,
                enriched=enriched,
                deduplicated_jobs=deduplicated_jobs,
                pre_filter_rejected=pre_filter_rejected_jobs,
                candidate_filter_rejected=candidate_filter_rejected_jobs,
                passed_jobs=passed_jobs,
                raw_shortlist=raw_shortlist,
                shortlist_for_scoring=shortlist,
                ranking_inputs=ranking_inputs,
                ranked=ranked,
                cv_analysis_results=cv_analysis_results,
                cv_results=results,
                cv_generation_debug_records=cv_generation_debug_records,
                vector_search_top_n=vector_top_n,
                run_id=run_id,
                stage_transition_artifacts=stage_transition_artifacts,
                config=config,
            ),
        }
        summary["ranking_reuse_publication_status"] = ranking_reuse_publication_status
        summary["_deferred_reusable_stage_entries"] = (
            deferred_ranking_reusable_entries
            if defer_reuse_publication or ranking_reuse_publication_status == "deferred"
            else []
        )
        logger.info("Pipeline run complete [run_id=%s] summary=%s", run_id, summary)
        if reporter is not None:
            generation_quality = _build_cv_generation_quality_metrics(cv_generation_debug_records)
            late_stage_reuse_metrics = _build_late_stage_reuse_metrics(
                enriched=enriched,
                ai_scores=ai_scores,
                cv_generation_debug_records=cv_generation_debug_records,
            )
            reuse_anomaly = _reuse_anomaly_payload(
                reuse_metrics=late_stage_reuse_metrics,
                config=config,
            )
            total_retry_count = sum(
                max(0, int(record.get("attempt_count") or 1) - 1)
                + max(0, int(record.get("pipeline_retry_count") or 0))
                for record in cv_generation_debug_records
                if isinstance(record, dict)
            )
            event_summary = {
                "run_id": run_id,
                "total_jobs": summary["total_jobs"],
                "passed_filter": summary["passed_filter"],
                "ranked": summary["ranked"],
                "cvs_generated": summary["cvs_generated"],
                "quality_summary": {
                    "acceptance_review_failure": {
                        "accepted": generation_quality.get("accepted"),
                        "review_required": generation_quality.get("review_required"),
                        "not_validated": generation_quality.get("not_validated"),
                        "not_validated_rate": generation_quality.get("not_validated_rate"),
                        "validation_failed": generation_quality.get("validation_failed"),
                        "generation_failed": generation_quality.get("generation_failed"),
                        "persistence_failed": generation_quality.get("persistence_failed"),
                        "accepted_rate": generation_quality.get("accepted_rate"),
                        "review_required_rate": generation_quality.get("review_required_rate"),
                        "failure_rate": _safe_rate(
                            int(generation_quality.get("validation_failed") or 0)
                            + int(generation_quality.get("generation_failed") or 0)
                            + int(generation_quality.get("persistence_failed") or 0),
                            int(generation_quality.get("total_attempted") or 0),
                        ),
                    },
                    "artifact_outcomes": {
                        "drafts_generated": summary["cvs_generated"],
                        "pdfs_rendered": sum(1 for record in cv_generation_debug_records
                            if record.get("pdf_status") in {"accepted", "generated"}),
                        "pdfs_failed": sum(1 for record in cv_generation_debug_records
                            if record.get("pdf_status") == "failed"),
                    },
                    "retry_counts": {
                        "total_retry_count": total_retry_count,
                        "attempted_jobs": generation_quality.get("total_attempted"),
                    },
                },
                "late_stage_reuse_metrics": late_stage_reuse_metrics,
            }
            for export_row in summary["export_results"]:
                fact = export_row.get("job_outcome")
                if not isinstance(fact, dict):
                    continue
                reference = job_outcome_event_reference(fact)
                reporter.emit(
                    JOB_OUTCOME_EVENT_STAGE,
                    "info",
                    (
                        f"{reference['job_key']} {reference['outcome']} "
                        f"at {reference['stage']}: {reference['reason_code']}"
                    ),
                    reference,
                )
            reporter.emit(
                "pipeline_compute_complete",
                "info",
                (
                    "Pipeline compute complete: "
                    f"ranked={summary['ranked']}, "
                    f"attempted={generation_quality.get('total_attempted')}, "
                    f"accepted={generation_quality.get('accepted')}, "
                    f"review_required={generation_quality.get('review_required')}, "
                    f"not_validated={generation_quality.get('not_validated')}, "
                    f"failed={int(generation_quality.get('validation_failed') or 0) + int(generation_quality.get('generation_failed') or 0) + int(generation_quality.get('persistence_failed') or 0)}, "
                    f"retries={total_retry_count}"
                ),
                _bounded_event_payload(
                    event_name="pipeline_compute_complete",
                    event_family="summary",
                    source_stage="cv_generation",
                    event_status="completed",
                    input_snapshot={
                        "total_jobs": summary["total_jobs"],
                        "passed_filter": summary["passed_filter"],
                        "ranked": summary["ranked"],
                    },
                    output_snapshot={
                        "cvs_generated": summary["cvs_generated"],
                        "quality_summary": event_summary["quality_summary"],
                    },
                ),
            )  # type: ignore[union-attr]
            if reuse_anomaly is not None:
                reporter.emit(
                    "reuse_anomaly",
                    "info",
                    "Low observed reuse rate; eligible prior overlap was not measured",
                    _bounded_event_payload(
                        event_name="reuse_anomaly",
                        event_family="diagnostic",
                        source_stage="cv_generation",
                        event_status="info",
                        output_snapshot=reuse_anomaly,
                    ),
                )  # type: ignore[union-attr]
    summary["checkpoint_payload"] = _checkpoint_payload_from_state(state)
    return summary









