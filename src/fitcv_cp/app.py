"""@meta
name: app
type: module
domain: runtime
ownership: infrastructure
responsibility:
  - Module metadata placeholder for src.fitcv_cp.app.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

import dataclasses
import datetime
import base64
import csv
import hashlib
import hmac
import html
import io
import json as _json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
import zipfile
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, TypedDict
from urllib.parse import unquote, urlencode, urlparse
from zoneinfo import ZoneInfo

import yaml
from fastapi import Depends, FastAPI, Header, HTTPException, Request, UploadFile, File, Form
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, ValidationError as PydanticValidationError, field_validator

from fitcv.config import (
    apply_cv_compatibility_projection,
    build_prompt_configuration_snapshot,
    get_llm_request_start_interval_secs,
    get_cv_renderer_strategy,
    get_prompt_replacement,
    get_stage_runtime_concurrency,
    apply_runtime_skill_synonym_overlay,
    apply_runtime_synonym_overlay,
    load_config,
    load_control_plane_config,
    load_prompt_task_registry,
    parse_runtime_synonym_overlay_yaml,
    parse_skill_synonym_overlay_yaml,
    resolve_cv_generation_runtime_expectation,
)
from fitcv.evidence import EXPERIENCE_EVIDENCE_POLICY_VERSION, resolve_experience_evidence_mode
from fitcv.cv_generator import (
    build_markdown_render_proof_identity,
    build_render_proof_identity,
    final_artifact_acceptance_passes,
    render_cv_native_acceptance,
)
from fitcv.contracts import (
    MAPPING_SUGGESTIONS_AGGREGATE_SCHEMA_VERSION,
    STAGE_TRANSITION_ARTIFACTS_STAGE_SCHEMA_VERSION,
    SYNONYM_PROPOSALS_QUEUE_SCHEMA_VERSION,
    validate_stage_6_to_7_handoff,
)
from fitcv.candidate import (
    attach_managed_candidate_profile_provenance,
    candidate_profile_field_schema,
    validate_candidate_profile_v2,
)
from fitcv.decision_feedback import (
    DecisionRatingEvent,
    RatingEventType,
    RatingValue,
    build_episode_records,
    reduce_rating_event_states,
    reduce_rating_events,
)
from fitcv.enrich import derive_required_skills_display
from fitcv.ingest import (
    CanonicalJobs,
    canonicalize_jobs,
    snake_case_keys,
    write_canonical_jobs,
)
from fitcv.job_sources import (
    JobSourceError,
    acquire_scanner_jobs,
    build_scanner_request,
    list_provider_options,
    verify_scanner_portal,
)
from fitcv.inverse_optimization import InverseOptimizationRequest
from fitcv.llm_runtime import (
    LlmAdapterResponse,
    LlmTaskRequest,
    LlmValidationResult,
    execute_llm_task,
    project_llm_runtime_evidence,
)
from fitcv.pipeline_contracts import (
    JOB_OUTCOME_DEFAULT_FILTERS,
    JOB_OUTCOME_LEGACY_SURFACES,
    JOB_OUTCOME_STATUS_MAP,
    JOB_OUTCOME_SURFACES,
    count_job_outcomes,
    job_outcome_surface,
    project_pipeline_status_outcome,
    resolve_job_outcome_fact,
    PIPELINE_BUNDLE_ARTIFACT_FILENAMES as BUNDLE_ARTIFACT_FILENAMES,
    PIPELINE_BUNDLE_STAGE_IDS as BUNDLE_STAGE_IDS,
    PIPELINE_STAGE_SEQUENCE as STAGE_SEQUENCE,
    STAGE_DOWNLOAD_LABELS,
    stage_artifact_filename,
    stage_download_label,
    TIMELINE_STAGE_DOWNLOADABLE_EVENTS,
    TIMELINE_STAGE_DOWNLOADS,
    TIMELINE_STAGE_LABELS,
    timeline_event_allows_stage_download,
    timeline_stage_download_for_event,
    timeline_stage_label,
)
from fitcv.ranking_contract import (
    normalize_score_state,
    ranking_cv_handoff_sha256,
    validate_ranking_cv_handoff,
)
from fitcv.rule_filter import evaluate_title_filter, normalize_title_keywords
from fitcv.pipeline_stages.common import job_identity_keys, normalize_job_url_key
from fitcv.prompts import get_prompt_definition, render_prompt, required_template_variables
from fitcv.prompts.loader import load_prompt_template
from fitcv.pipeline import (
    _infer_last_completed_stage_from_state,
    _restore_pipeline_state,
    is_confirmed_screening_excluded,
    next_pipeline_stage,
)
from fitcv.late_stage_contract import (
    canonical_pipeline_outcome_status as late_stage_canonical_pipeline_outcome_status,
    pipeline_outcome_surface as late_stage_pipeline_outcome_surface,
)
from fitcv.tracker import create_cv_version_record
import fitcv_cp.sqlite_store as sqlite_store_module
from fitcv_cp.analytics_dashboard import (
    AnalyticsUnavailable,
    dashboard_payload,
    load_published_analytics,
    trace_payload,
    unavailable_payload,
)
from fitcv_cp.backend_runtime import BackendRuntime
from fitcv_cp import provider_registry
from fitcv_cp.company_catalog import BUNDLED_COMPANY_CATALOG
from fitcv_cp.models import (
    CandidateProfileApproveRequest,
    CandidateProfileConfirmRequest,
    CandidateProfileCreationAttemptEnvelope,
    CandidateProfileDiscardEnvelope,
    CandidateProfileDiscardRequest,
    CandidateProfileDeleteEnvelope,
    CandidateProfileDerivedApproveRequest,
    CandidateProfileRegenerateRequest,
    CandidateProfileReviewEnvelope,
    CandidateProfileReviewPatchRequest,
    CandidateProfileRetryRequest,
    CandidateProfileSourceBlockEnvelope,
    AnalyticsDashboardEnvelope,
    AnalyticsTraceEnvelope,
    CandidateProfileUndoRegenerationRequest,
    CandidateProfileConfirmationEnvelope,
    PipelineRun,
    RunEvent,
    RunStatus,
)
from fitcv_cp.orchestrator import RunSubmission, get_orchestration_adapter
from fitcv_cp.queue import (
    enqueue_cv_regenerate_once_with_job_id,
    enqueue_manual_cv_generation_with_job_id,
)
from fitcv_cp.run_lifecycle import (
    PROTOTYPE_STAGES,
    can_archive_run,
    can_cancel_run,
    can_retry_run,
    can_unarchive_run,
    cancel_request_target_status,
    is_stale_cancelling,
    run_status_projection,
    timeout_reference_timestamp,
    timeout_transition_for_run,
)
from fitcv_cp.run_artifact_contracts import (
    accepted_cv_artifact_event_v1,
    decode_json_object_or_none,
    pretty_json_string,
    pretty_json_string_or_fallback,
    read_scoped_cv_artifact_bytes,
    read_cv_workflow_draft_artifacts,
    run_mode_label,
    _sanitized_render_acceptance,
)
from fitcv.cv_generator import build_render_proof_identity, final_artifact_acceptance_passes
from fitcv_cp.scan_contracts import (
    ScanCreateRequest,
    ScanDeletePreviewRequest,
    ScanDeleteRequest,
    ScanLifecycleRequest,
    ScanRunAgainRequest,
    TrackedCompanyWriteRequest,
)
from fitcv.runtime_routing import LlmRouting, build_packaged_llm_configuration_snapshot, build_runtime_routing_snapshot, resolve_openai_compatible_api_key
from fitcv.shortlist_runtime import build_contract_fingerprint
from fitcv_cp.run_artifact_mirror import build_terminal_run_artifact_payloads
from fitcv_cp.settings_schema import (
    ALL_GROUP_REGISTRIES,
    build_settings_page_spec,
    CV_GROUPS,
    DECISION_STATUS_ADVANCED,
    DECISION_STATUS_CONFIGURED,
    DECISION_STATUS_NEEDS_REVIEW,
    DECISION_STATUS_RECOMMENDED,
    RANKING_GROUPS,
    SETTINGS_SCHEMA,
    RETIRED_SETTINGS_KEYS,
    NON_OVERRIDABLE_SETTINGS_KEYS,
    ValidationError,
    apply_settings_to_config,
    coerce_value,
    decision_status_sort_key,
    derive_settings_decision_state,
    derive_settings_warnings,
    danger_zone_settings_keys,
    editable_settings_keys,
    hidden_deprecated_settings_keys,
    metadata_only_settings_keys,
    merge_and_validate_settings,
    pipeline_settings_projection,
    canonical_settings_key,
    settings_ia_contract_for_key,
    settings_ia_metadata_by_key,
    settings_keys_for_domain,
    settings_native_input_attrs,
    settings_disabled_reasons,
    settings_schema_with_runtime_defaults,
    timing_compatibility_runtime_alias_keys,
    validate_settings,
)

# Back-compat module-level store symbols (tests + patch surfaces).
insert_run = sqlite_store_module.insert_run
update_run_queue_job_id = sqlite_store_module.update_run_queue_job_id
update_run_orchestration_binding = sqlite_store_module.update_run_orchestration_binding
from fitcv_cp.settings_store import (
    SettingsRevisionConflict,
    load_active_settings,
    load_llm_configuration,
    load_prompt_configurations,
    load_system_settings,
    mutate_settings_atomically,
    patch_llm_configuration,
    patch_prompt_configuration,
    patch_system_settings,
    save_setting,
    save_settings_group,
    settings_revision,
)
from fitcv_cp.retry_policy import (
    RETRY_POLICY_BOUNDS as SYSTEM_SETTING_BOUNDS,
    RETRY_POLICY_DEFAULTS as SYSTEM_SETTINGS_DEFAULTS,
)
from fitcv_cp.retry_settings import get_run_retry_settings
from fitcv_cp.synonym_proposals import (
    apply_synonym_management_defaults,
    build_builtin_synonym_triage_recommendation,
    build_synonym_triage_input,
    build_synonym_proposals_payload,
    build_synonym_triage_fingerprint,
    evaluate_synonym_triage_reuse,
    resolve_synonym_management_mode,
    transition_synonym_proposal_status,
)
from fitcv_cp.synonym_policy_io import (
    compile_global_synonym_map,
    load_global_synonym_map,
    parse_synonym_editor_text,
    export_synonym_backup_zip,
    inspect_synonym_backup_zip,
    persist_global_synonym_map,
    render_yaml_top_level_mapping,
    replace_yaml_top_level_mapping_block,
    synonym_policy_error_reason,
)
from fitcv_cp.data_plane import data_plane_contract_payload
from fitcv_cp.observability import emit_observability_event
from fitcv_cp.store import ControlPlaneStore
from fitcv_cp.optimization_service import (
    create_ranking_policy_candidate,
    current_activation_provenance,
    materialize_run_job_rating,
)
from fitcv_cp.review_identity import (
    ensure_review_item_id,
    is_review_resolution_pending,
    normalize_review_resolution_status,
)
from fitcv_cp.app_run_support import (
    _TRUNCATED_MARKDOWN_SENTINELS,
    _build_cv_generation_failure_reason_summary,
    _build_cv_generation_review_required_payload,
    _build_ranked_cv_outcome_summary,
    _extract_unsupported_requirements,
    _fit_classification_badge_class,
    _format_compact_utc_timestamp,
    _is_hitl_resolution_pending,
    _is_hitl_review_pending_state,
    _load_run_cv_generation_debug_payload,
    _map_review_required_reason_code,
    _normalize_hitl_resolution_status,
    _normalized_cv_debug_payload_for_export,
    _operator_prompt_for_review_required,
    _review_target_for_reason_code,
    _run_status_allows_export,
    load_cv_generation_trace_payload,
)
REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = Path(__file__).parent / "templates"


def _resolve_frontend_dist_dir() -> Path:
    frozen_root = getattr(sys, "_MEIPASS", None)
    if frozen_root:
        return Path(str(frozen_root)) / "frontend"
    return Path(__file__).resolve().parents[2] / "frontend" / "dist"
ORCHESTRATION_ADAPTER = get_orchestration_adapter()
_RUN_SUBMISSION_CACHE_TTL_SECS = float(os.environ.get("FITCV_CP_SUBMISSION_CACHE_TTL_SECS") or 15 * 60)
_RUN_SUBMISSION_CACHE_MAX = int(os.environ.get("FITCV_CP_SUBMISSION_CACHE_MAX") or 256)
_RUN_SUBMISSION_CACHE: "OrderedDict[str, tuple[float, RunSubmission]]" = OrderedDict()
_RUN_RECONCILIATION_THROTTLE_SECS = 30.0
_RUN_RECONCILIATION_LAST_CHECK: "OrderedDict[str, float]" = OrderedDict()


def _prune_run_submission_cache(now: float) -> None:
    ttl = max(0.0, float(_RUN_SUBMISSION_CACHE_TTL_SECS))
    while _RUN_SUBMISSION_CACHE:
        oldest_key = next(iter(_RUN_SUBMISSION_CACHE))
        cached_at, _submission = _RUN_SUBMISSION_CACHE[oldest_key]
        if ttl <= 0.0 or now - float(cached_at) <= ttl:
            break
        _RUN_SUBMISSION_CACHE.popitem(last=False)
    max_size = max(0, int(_RUN_SUBMISSION_CACHE_MAX))
    while max_size and len(_RUN_SUBMISSION_CACHE) > max_size:
        _RUN_SUBMISSION_CACHE.popitem(last=False)


def _cache_run_submission(submission: RunSubmission) -> None:
    now = time.time()
    _RUN_SUBMISSION_CACHE[submission.run_id] = (now, submission)
    _RUN_SUBMISSION_CACHE.move_to_end(submission.run_id)
    _prune_run_submission_cache(now)


def _pop_cached_run_submission(run_id: str) -> RunSubmission | None:
    now = time.time()
    entry = _RUN_SUBMISSION_CACHE.pop(run_id, None)
    if entry is None:
        return None
    cached_at, submission = entry
    ttl = max(0.0, float(_RUN_SUBMISSION_CACHE_TTL_SECS))
    if ttl > 0.0 and now - float(cached_at) > ttl:
        return None
    _prune_run_submission_cache(now)
    return submission
_CP_STORE: ControlPlaneStore | None = None
logger = logging.getLogger(__name__)


class _TempFileStreamingResponse(StreamingResponse):
    def __init__(self, content: Any, *, cleanup_path: Path, **kwargs: Any) -> None:
        self._cleanup_path = cleanup_path
        super().__init__(content, **kwargs)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            close_iterator = getattr(self.body_iterator, "close", None)
            close_async_iterator = getattr(self.body_iterator, "aclose", None)
            try:
                if callable(close_iterator):
                    close_iterator()
                elif callable(close_async_iterator):
                    await close_async_iterator()
            finally:
                self._cleanup_path.unlink(missing_ok=True)

GERMANY_TZ = ZoneInfo("Europe/Berlin")


class OutputAvailability(TypedDict):
    generated_count: int
    version_row_count: int
    downloadable_count: int
    state: Literal["available", "not_ready", "none_generated", "mismatch"]


def _count_dict_leaf_differences(baseline: dict[str, Any], effective: dict[str, Any]) -> int:
    """Count leaf-value differences between two nested dict payloads."""
    count = 0
    keys = set(baseline.keys()) | set(effective.keys())
    for key in keys:
        left = baseline.get(key)
        right = effective.get(key)
        if isinstance(left, dict) and isinstance(right, dict):
            count += _count_dict_leaf_differences(left, right)
            continue
        if left != right:
            count += 1
    return count



def _build_output_availability(
    run: PipelineRun,
    cv_versions: list[dict[str, Any]],
) -> OutputAvailability:
    generated_count = int(run.cvs_generated or 0)
    version_row_count = len(cv_versions)
    downloadable_count = sum(
        1
        for row in cv_versions
        if isinstance(row, dict) and str(row.get("version_id") or "").strip()
    )

    if downloadable_count > 0:
        state: Literal["available", "not_ready", "none_generated", "mismatch"] = "available"
    elif run.status != RunStatus.SUCCEEDED:
        state = "not_ready"
    elif generated_count > 0:
        state = "mismatch"
    else:
        state = "none_generated"

    return {
        "generated_count": generated_count,
        "version_row_count": version_row_count,
        "downloadable_count": downloadable_count,
        "state": state,
    }


def _resolve_run_store(*_compat_args: Any, **_compat_kwargs: Any) -> ControlPlaneStore:
    if _CP_STORE is not None:
        return _CP_STORE
    return ControlPlaneStore()


def get_run(run_id: str, *_compat_args: Any, **_compat_kwargs: Any) -> PipelineRun | None:
    return _resolve_run_store().get_run(run_id)


def list_runs(
    *_compat_args: Any,
    limit: int = 50,
    include_archived: bool = False,
    archived_only: bool = False,
    **_compat_kwargs: Any,
) -> list[PipelineRun]:
    return _resolve_run_store().list_runs(
        limit=limit,
        include_archived=include_archived,
        archived_only=archived_only,
    )


def get_events(run_id: str, *_compat_args: Any, **_compat_kwargs: Any) -> list[RunEvent]:
    return _resolve_run_store().get_events(run_id)

def get_process_events(
    process_type: str, process_id: str, *, limit: int = 200
) -> dict[str, Any]:
    return _resolve_run_store().get_process_events(
        process_type, process_id, limit=limit
    )


def update_run_status(run_id: str, status: RunStatus, *_compat_args: Any, **kwargs: Any) -> dict[str, str]:
    store = kwargs.pop("store", None)
    if store is not None:
        return dict(store.update_run_status(run_id, status, **kwargs))
    return dict(_resolve_run_store().update_run_status(run_id, status, **kwargs))


def update_run_checkpoint(run_id: str, *_compat_args: Any, **kwargs: Any) -> dict[str, str]:
    return dict(_resolve_run_store().update_run_checkpoint(run_id, **kwargs))

def update_run_stage_transition_artifacts(
    run_id: str,
    stage_transition_artifacts_json: str,
    *_compat_args: Any,
    **_compat_kwargs: Any,
) -> dict[str, str]:
    return dict(_resolve_run_store().update_run_stage_transition_artifacts(run_id, stage_transition_artifacts_json))


def request_run_cancel(
    run_id: str,
    requested_by: str,
    target_status: str,
    *_compat_args: Any,
    **_compat_kwargs: Any,
) -> bool:
    return bool(_resolve_run_store().request_run_cancel(run_id, requested_by, target_status))


def archive_run(run_id: str, archived_by: str, *_compat_args: Any, **_compat_kwargs: Any) -> None:
    _resolve_run_store().archive_run(run_id, archived_by)


def unarchive_run(run_id: str, *_compat_args: Any, **_compat_kwargs: Any) -> None:
    _resolve_run_store().unarchive_run(run_id)

def delete_archived_runs(older_than_days: int | str, *_compat_args: Any, run_ids: list[str] | None = None, **_compat_kwargs: Any) -> dict[str, Any]:
    return dict(_resolve_run_store().delete_archived_runs(older_than_days, run_ids))


def list_cvs_for_run(run_id: str, *_compat_args: Any, **_compat_kwargs: Any) -> list[dict[str, Any]]:
    return _resolve_run_store().list_cvs_for_run(run_id)


def _persisted_cv_version_ids_by_job_url(run_id: str) -> dict[str, str]:
    try:
        versions = list_cvs_for_run(run_id)
    except Exception:
        return {}
    if not isinstance(versions, list):
        return {}
    latest: dict[str, tuple[tuple[int, str, str], str]] = {}
    for version in versions:
        if not isinstance(version, dict):
            continue
        job_url = str(version.get("job_url") or "").strip()
        version_id = str(version.get("version_id") or "").strip()
        if not job_url or not version_id:
            continue
        rank = (
            int(version.get("ordinal") or 0),
            str(version.get("created_at") or version.get("generated_at") or ""),
            version_id,
        )
        current = latest.get(job_url)
        if current is None or rank > current[0]:
            latest[job_url] = (rank, version_id)
    return {job_url: version_id for job_url, (_, version_id) in latest.items()}


def get_cv_markdown(version_id: str, *_compat_args: Any, **_compat_kwargs: Any) -> str | None:
    return _resolve_run_store().get_cv_markdown(version_id)


def list_run_structured_jobs(run_id: str, *_compat_args: Any, **_compat_kwargs: Any) -> list[dict[str, Any]]:
    return _resolve_run_store().list_run_structured_jobs(run_id)


def list_filter_results_for_run(run_id: str, *_compat_args: Any, **_compat_kwargs: Any) -> list[dict[str, Any]]:
    return _resolve_run_store().list_filter_results_for_run(run_id)

def get_pipeline_runs_schema_status(*_compat_args: Any, **_compat_kwargs: Any) -> dict[str, Any]:
    return dict(_resolve_run_store().get_pipeline_runs_schema_status())

def append_event(event: RunEvent, *_compat_args: Any, **_compat_kwargs: Any) -> dict[str, str]:
    return dict(_resolve_run_store().append_event(event))

def update_run_effective_settings(run_id: str, effective_settings_json: str, *_compat_args: Any, **_compat_kwargs: Any) -> dict[str, str]:
    return dict(_resolve_run_store().update_run_effective_settings(run_id, effective_settings_json))

def update_run_synonym_proposals(
    run_id: str,
    synonym_proposals_json: str,
    *_compat_args: Any,
    **_compat_kwargs: Any,
) -> dict[str, str]:
    return dict(_resolve_run_store().update_run_synonym_proposals(run_id, synonym_proposals_json))

def update_run_cv_generation_debug(
    run_id: str,
    cv_generation_debug_json: str,
    *_compat_args: Any,
    expected_row_revision: int | None = None,
    **_compat_kwargs: Any,
) -> dict[str, str]:
    return dict(
        _resolve_run_store().update_run_cv_generation_debug(
            run_id,
            cv_generation_debug_json,
            expected_row_revision=expected_row_revision,
        )
    )

def update_run_results_export_snapshot(
    run_id: str,
    results_export_json: str,
    *_compat_args: Any,
    **_compat_kwargs: Any,
) -> dict[str, str]:
    return dict(sqlite_store_module.update_run_results_export(run_id, results_export_json))

def insert_cv_version_row(row: dict[str, Any], *_compat_args: Any, **_compat_kwargs: Any) -> list[Any]:
    return list(_resolve_run_store().insert_cv_version_row(row))


def _observability_toggles() -> tuple[bool, bool]:
    cfg = load_control_plane_config()
    obs = dict(cfg.get("observability") or {})
    return bool(obs.get("emit_model_routing_diagnostics", False)), bool(
        obs.get("emit_backend_capability_diagnostics", False)
    )


def _persist_run_initial(run: PipelineRun, *, client: Any) -> None:
    if _CP_STORE is not None:
        _CP_STORE.insert_run(run)
        return
    insert_run(run, client=client)


def _persist_run_orchestration_binding(
    run_id: str,
    *,
    queue_job_id: str,
    orchestration_backend: str,
    orchestration_run_id: str | None,
    client: Any,
) -> None:
    if _CP_STORE is not None:
        _CP_STORE.update_run_orchestration_binding(
            run_id,
            queue_job_id=queue_job_id,
            orchestration_backend=orchestration_backend,
            orchestration_run_id=orchestration_run_id,
        )
        return
    update_run_orchestration_binding(
        run_id,
        queue_job_id=queue_job_id,
        orchestration_backend=orchestration_backend,
        orchestration_run_id=orchestration_run_id,
        client=client,
    )


def _persist_run_queue_job_id(
    run_id: str,
    queue_job_id: str,
    *,
    orchestration_backend: str | None = None,
    orchestration_run_id: str | None = None,
    client: Any,
) -> None:
    if _CP_STORE is not None:
        _CP_STORE.update_run_queue_job_id(
            run_id,
            queue_job_id,
            orchestration_backend=orchestration_backend,
            orchestration_run_id=orchestration_run_id,
        )
        return
    update_run_queue_job_id(
        run_id,
        queue_job_id,
        orchestration_backend=orchestration_backend,
        orchestration_run_id=orchestration_run_id,
        client=client,
    )


def enqueue_run_with_job_id(
    jobs_path: str,
    config_path: str,
    triggered_by: str,
    redis_url: str = "redis://redis:6379/0",
    run_id: str | None = None,
    queue_job_id: str | None = None,
) -> tuple[str, str]:
    submission = submit_run(
        jobs_path=jobs_path,
        config_path=config_path,
        triggered_by=triggered_by,
        redis_url=redis_url,
        run_id=run_id,
        queue_job_id=queue_job_id,
    )
    _cache_run_submission(submission)
    return submission.run_id, submission.queue_job_id

def submit_run(
    *,
    jobs_path: str,
    config_path: str,
    triggered_by: str,
    redis_url: str = "redis://redis:6379/0",
    run_id: str | None = None,
    queue_job_id: str | None = None,
) -> RunSubmission:
    try:
        submission = ORCHESTRATION_ADAPTER.submit(
            jobs_path=jobs_path,
            config_path=config_path,
            triggered_by=triggered_by,
            redis_url=redis_url,
            run_id=run_id,
            queue_job_id=queue_job_id,
        )
    except Exception as exc:
        from fitcv_cp.local_app import LocalAppBusyError

        if isinstance(exc, LocalAppBusyError):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        raise
    emit_routing, emit_backend = _observability_toggles()
    if emit_backend:
        emit_observability_event(
            "control_plane.backend_execution",
            {
                "run_id": submission.run_id,
                "trace_id": submission.run_id,
                "stage": "submit_run",
                "task_part": "enqueue_run",
                "backend": submission.backend,
                "backend_run_id": submission.backend_run_id or submission.queue_job_id,
                "queue_job_id": submission.queue_job_id,
            },
        )
    if emit_routing:
        emit_observability_event(
            "control_plane.model_routing",
            {
                "run_id": submission.run_id,
                "trace_id": submission.run_id,
                "stage": "submit_run",
                "task_part": "enqueue_run",
                "provider": "orchestration_adapter",
                "model": str(ORCHESTRATION_ADAPTER.name or "default_queue"),
            },
        )
    return submission


def enqueue_run(
    jobs_path: str,
    config_path: str,
    triggered_by: str,
    redis_url: str = "redis://redis:6379/0",
    run_id: str | None = None,
) -> str:
    return ORCHESTRATION_ADAPTER.enqueue_run(
        jobs_path=jobs_path,
        config_path=config_path,
        triggered_by=triggered_by,
        redis_url=redis_url,
        run_id=run_id,
    )


def cancel_queued_run(queue_job_id: str, redis_url: str = "redis://redis:6379/0") -> bool:
    return ORCHESTRATION_ADAPTER.cancel_queued_run(queue_job_id=queue_job_id, redis_url=redis_url)

def get_queue_job_status(queue_job_id: str, redis_url: str = "redis://redis:6379/0") -> str:
    return ORCHESTRATION_ADAPTER.status(queue_job_id=queue_job_id, redis_url=redis_url)

def continue_run_with_job_id(
    *,
    run_id: str,
    jobs_path: str,
    config_path: str,
    triggered_by: str,
    redis_url: str = "redis://redis:6379/0",
) -> tuple[str, str]:
    submission = continue_run_submission(
        run_id=run_id,
        jobs_path=jobs_path,
        config_path=config_path,
        triggered_by=triggered_by,
        redis_url=redis_url,
    )
    _cache_run_submission(submission)
    return submission.run_id, submission.queue_job_id

def _resolve_submission_binding(run_id: str, queue_job_id: str) -> RunSubmission:
    cached = _pop_cached_run_submission(run_id)
    if cached is not None:
        return cached
    submission = RunSubmission(
        run_id=run_id,
        queue_job_id=queue_job_id,
        backend_run_id=queue_job_id,
        requested_backend="default_queue",
        execution_backend="queue",
    )
    _, emit_backend = _observability_toggles()
    if emit_backend:
        emit_observability_event(
            "control_plane.backend_fallback_binding",
            {
                "run_id": submission.run_id,
                "trace_id": submission.run_id,
                "stage": "resolve_submission_binding",
                "task_part": "binding_fallback",
                "backend": submission.backend,
                "backend_run_id": submission.backend_run_id,
                "queue_job_id": submission.queue_job_id,
            },
        )
    return submission

def continue_run_submission(
    *,
    run_id: str,
    jobs_path: str,
    config_path: str,
    triggered_by: str,
    redis_url: str = "redis://redis:6379/0",
) -> RunSubmission:
    return ORCHESTRATION_ADAPTER.continue_run(
        run_id=run_id,
        jobs_path=jobs_path,
        config_path=config_path,
        triggered_by=triggered_by,
        redis_url=redis_url,
    )

def orchestration_job_status(queue_job_id: str, redis_url: str = "redis://redis:6379/0") -> str:
    return get_queue_job_status(queue_job_id=queue_job_id, redis_url=redis_url)

DECISION_CHAIN_LABELS: dict[str, str] = {
    "returned_by_vector_search": "returned by vector search",
    "advanced_to_scoring": "advanced to scoring",
    "not_returned_by_vector_search": "not returned by vector search",
    "accepted": "accepted",
    "ready_for_generation": "ready for CV generation",
    "validation_failed": "validation failed",
    "generation_failed": "generation failed",
    "pdf_failed": "PDF generation failed",
    "persistence_failed": "persistence failed",
    "blocked_by_reranker_fit": "blocked by reranker fit",
    "skipped_fit_gate": "skipped after CV analysis",
    "not_attempted": "not attempted",
    "not_run": "not run",
    "failed": "failed",
}
REPLAY_MODES = {"strict", "policy_replay", "stage_replay"}
STAGE_REPLAY_START_STAGES = {"cv_generation"}

def _policy_registry_version_from_config(config_payload: dict[str, Any] | None) -> str:
    cfg = dict(config_payload or {})
    block = dict(cfg.get("policy_registry") or {})
    return str(block.get("version") or "policy_registry.v1")

def _policy_envelope_signature(config_payload: dict[str, Any] | None) -> str:
    cfg = dict(config_payload or {})
    envelope = {
        "ranking_contract_fingerprint": str(
            (cfg.get("ranking_contract") or {}).get("ranking_contract_fingerprint") or ""
        ),
        "cv": dict(cfg.get("cv") or {}),
        "pipeline": dict(cfg.get("pipeline") or {}),
        "prompts_runtime": dict(cfg.get("prompts_runtime") or {}),
        "cv_analysis_policy": {
            "experience_evidence_policy_version": EXPERIENCE_EVIDENCE_POLICY_VERSION,
            "experience_evidence_mode": resolve_experience_evidence_mode(cfg),
        },
    }
    payload = _json.dumps(envelope, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _legacy_policy_envelope_signature(config_payload: dict[str, Any] | None) -> str:
    cfg = dict(config_payload or {})
    envelope = {
        "ranking_contract_fingerprint": str(
            (cfg.get("ranking_contract") or {}).get("ranking_contract_fingerprint") or ""
        ),
        "cv": dict(cfg.get("cv") or {}),
        "pipeline": dict(cfg.get("pipeline") or {}),
        "prompts_runtime": dict(cfg.get("prompts_runtime") or {}),
    }
    payload = _json.dumps(envelope, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

def _checkpoint_replay_context(run: PipelineRun) -> dict[str, Any]:
    payload = _load_json_object(run.checkpoint_payload_json) or {}
    replay = payload.get("replay_context")
    if isinstance(replay, dict):
        return dict(replay)
    return {}


_STAGE_REPLAY_RETAINED_ARTIFACTS = (
    "run.json",
    "events.json",
    "stage-artifacts.json",
    "settings-used.json",
)
_STAGE_REPLAY_EXCLUDED_ARTIFACTS = (
    "cv-debug.json",
    "*.md",
    "*.pdf",
    "*debug*",
    "*cache*",
)


def _replay_job_identity(record: dict[str, Any]) -> str:
    snapshot = record.get("job_snapshot")
    job = snapshot if isinstance(snapshot, dict) else record
    for key in (
        "canonical_job_identity",
        "job_identity",
        "raw_job_fingerprint",
        "job_url",
        "url",
    ):
        value = str(job.get(key) or record.get(key) or "").strip()
        if value:
            return value
    return ""


def _validate_replay_predecessors(
    *,
    records: list[Any],
    profile_payload: dict[str, Any],
    final_top_n: int = 15,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Keep valid CV-analysis items runnable; quarantine only invalid siblings."""
    prepared: list[dict[str, Any]] = []
    handoffs: dict[str, dict[str, Any]] = {}
    failures: list[dict[str, Any]] = []
    for index, raw_record in enumerate(records):
        if not isinstance(raw_record, dict):
            record = {
                "status": "replay_ineligible",
                "outcome_reason": "replay_predecessor_record_invalid",
                "error": "replay_predecessor_record_invalid",
                "replay_diagnostic": {
                    "code": "replay_predecessor_record_invalid",
                    "scope": "item",
                    "retry_eligible": False,
                    "source_index": index,
                },
            }
            prepared.append(record)
            failures.append({
                "source_index": index,
                "status": "replay_ineligible",
                "diagnostic_code": "replay_predecessor_record_invalid",
                "message": "CV-analysis predecessor record is not an object.",
            })
            continue
        record = _json.loads(_json.dumps(raw_record, ensure_ascii=False))
        if str(record.get("status") or "").strip() != "ready_for_generation":
            prepared.append(record)
            continue

        identity = _replay_job_identity(record)
        job = record.get("job_snapshot") if isinstance(record.get("job_snapshot"), dict) else {}
        failure_code = ""
        try:
            ranking_payload = record.get("ranking_cv_handoff")
            if not isinstance(ranking_payload, dict):
                raise ValueError("ranking_cv_handoff_missing")
            canonical = validate_ranking_cv_handoff(ranking_payload)
            supplied = str(ranking_payload.get("handoff_fingerprint") or "").strip()
            if not supplied:
                raise ValueError("ranking_handoff_fingerprint_missing")
            if supplied != ranking_cv_handoff_sha256(canonical):
                raise ValueError("ranking_handoff_fingerprint_conflict")
            structural_payload = record.get("stage6_to_stage7_handoff") or job.get("stage6_to_stage7_handoff")
            if not isinstance(structural_payload, dict):
                raise ValueError("stage6_to_stage7_handoff_missing")
            validate_stage_6_to_7_handoff(
                structural_payload,
                job=job,
                profile=profile_payload,
                require_fingerprint=True,
                final_top_n=final_top_n,
            )
            if not identity:
                identity = str(canonical.get("canonical_job_identity") or "").strip()
            if not identity:
                raise ValueError("replay_job_identity_missing")
            handoffs[identity] = {**canonical, **({"handoff_fingerprint": supplied} if supplied else {})}
            prepared.append(record)
            continue
        except (KeyError, TypeError, ValueError) as exc:
            failure_code = str(exc) or "replay_predecessor_handoff_invalid"

        record["status"] = "replay_ineligible"
        record["outcome_reason"] = failure_code
        record["error"] = failure_code
        record["replay_diagnostic"] = {
            "code": failure_code,
            "scope": "item",
            "retry_eligible": False,
            "source_index": index,
        }
        prepared.append(record)
        failures.append({
            "source_index": index,
            "job_identity": identity or None,
            "status": "replay_ineligible",
            "diagnostic_code": failure_code,
            "retry_eligible": False,
        })
    return prepared, handoffs, failures


def _copy_stage_replay_predecessor_artifacts(
    *,
    source_run_id: str,
    replay_run_id: str,
    replay_context: dict[str, Any],
) -> dict[str, Any]:
    """Copy only upstream JSON evidence; selected-stage outputs remain fresh."""
    source_root = (Path("artifacts") / f"live_run_{source_run_id}").resolve()
    replay_root = (Path("artifacts") / f"live_run_{replay_run_id}" / "replay-predecessors").resolve()
    lineage: dict[str, Any] = {
        "source_run_id": source_run_id,
        "replay_run_id": replay_run_id,
        "source_root": str(source_root),
        "replay_root": str(replay_root),
        "retained_files": [],
        "missing_files": [],
        "excluded_patterns": list(_STAGE_REPLAY_EXCLUDED_ARTIFACTS),
        "source_status": "checkpoint_only",
    }
    source_lineage = dict(replay_context.get("artifact_lineage") or {})
    required_files = list(source_lineage.get("required_files") or [])
    if source_root.is_dir():
        lineage["source_status"] = "copied"
        for filename in _STAGE_REPLAY_RETAINED_ARTIFACTS:
            source_path = source_root / filename
            if not source_path.is_file():
                lineage["missing_files"].append(filename)
                continue
            destination = replay_root / filename
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, destination)
            digest = hashlib.sha256(destination.read_bytes()).hexdigest()
            lineage["retained_files"].append({
                "name": filename,
                "path": str(destination),
                "sha256": digest,
            })
    if required_files:
        copied_names = {str(item.get("name")) for item in lineage["retained_files"]}
        missing_required = [name for name in required_files if name not in copied_names]
        if missing_required:
            raise ApiError(
                409,
                "stage_replay_artifact_unavailable",
                "Replay-required predecessor artifacts are unavailable.",
                data={
                    "source_run_id": source_run_id,
                    "missing_files": missing_required,
                },
                action="Retain the source run artifacts and retry stage replay.",
            )
    lineage["source_checksums_unchanged"] = True
    return lineage


def _prepare_stage_replay_bootstrap(
    *,
    source_run_id: str,
    start_stage: str | None,
    stop_after_stage: str | None,
) -> dict[str, Any]:
    """Build a new-run bootstrap without copying selected-stage outputs."""
    normalized_start = str(start_stage or "cv_generation").strip().lower()
    normalized_stop = str(stop_after_stage or "").strip().lower() or None
    if normalized_start not in STAGE_REPLAY_START_STAGES:
        raise ApiError(
            422,
            "stage_replay_unsupported_stage",
            "Stage replay currently supports start_stage='cv_generation' only.",
            data={"start_stage": normalized_start},
            action="Use cv_generation or run a normal full pipeline.",
        )
    if normalized_stop is not None and normalized_stop != normalized_start:
        raise ApiError(
            422,
            "stage_replay_unsupported_stop_stage",
            "Stage replay currently supports stop_after_stage='cv_generation' only.",
            data={"stop_after_stage": normalized_stop},
            action="Omit stop_after_stage or set it to cv_generation.",
        )

    source = get_run(str(source_run_id or "").strip())
    if source is None:
        raise ApiError(
            404,
            "stage_replay_source_not_found",
            "Source run for stage replay was not found.",
            data={"source_run_id": str(source_run_id or "").strip()},
            action="Provide a retained source run with a durable checkpoint.",
        )
    raw_checkpoint = str(source.checkpoint_payload_json or "").strip()
    if not raw_checkpoint:
        raise ApiError(
            409,
            "stage_replay_checkpoint_unavailable",
            "Source run has no durable replay checkpoint.",
            data={"source_run_id": source.run_id},
            action="Use a run completed after checkpoint retention was enabled.",
        )
    try:
        checkpoint_container = _json.loads(raw_checkpoint)
    except _json.JSONDecodeError as exc:
        raise ApiError(
            409,
            "stage_replay_checkpoint_unreadable",
            "Source run replay checkpoint is unreadable.",
            data={"source_run_id": source.run_id},
            action="Use another retained run or repair its checkpoint before replay.",
        ) from exc
    source_checkpoint = checkpoint_container.get("checkpoint_payload")
    if not isinstance(source_checkpoint, dict):
        source_checkpoint = checkpoint_container if isinstance(checkpoint_container, dict) else None
    if not isinstance(source_checkpoint, dict):
        raise ApiError(
            409,
            "stage_replay_checkpoint_invalid",
            "Source run replay checkpoint has invalid structure.",
            data={"source_run_id": source.run_id},
            action="Use another retained run completed through Ranking.",
        )
    completed_stage = str(
        source_checkpoint.get("completed_stage") or source.last_completed_stage or ""
    ).strip().lower()
    if completed_stage == "cv_analysis":
        completed_stage = "ranking"
    try:
        completed_index = STAGE_SEQUENCE.index(completed_stage)
        required_index = STAGE_SEQUENCE.index("ranking")
    except ValueError as exc:
        raise ApiError(
            409,
            "stage_replay_predecessor_missing",
            "Source run checkpoint does not identify its completed pipeline stage.",
            data={"source_run_id": source.run_id, "completed_stage": completed_stage},
            action="Replay from a source run completed through Ranking.",
        ) from exc
    if completed_index < required_index:
        raise ApiError(
            409,
            "stage_replay_predecessor_missing",
            "Source run is not complete through Ranking.",
            data={"source_run_id": source.run_id, "completed_stage": completed_stage},
            action="Replay from a source run completed through Ranking.",
        )
    required_keys = ("raw_jobs", "normalized", "ranking_inputs", "ranked")
    missing = [key for key in required_keys if not isinstance(source_checkpoint.get(key), list)]
    if missing:
        raise ApiError(
            409,
            "stage_replay_predecessor_missing",
            "Source run checkpoint lacks required CV Generation predecessor inputs.",
            data={"source_run_id": source.run_id, "missing": missing},
            action="Use a source run retaining compatible Ranking inputs and handoff evidence.",
        )
    if not str(source.jobs_input_json or "").strip() or not str(source.candidate_profile_json or "").strip():
        raise ApiError(
            409,
            "stage_replay_inputs_unavailable",
            "Source run input snapshots are unavailable for replay.",
            data={"source_run_id": source.run_id},
            action="Use a source run retaining jobs and candidate-profile snapshots.",
        )

    profile_payload = _load_json_object(source.candidate_profile_json) or {}
    effective_settings = decode_json_object_or_none(
        getattr(source, "effective_settings_json", None)
    ) or {}
    pipeline_settings = effective_settings.get("pipeline")
    final_top_n = int(
        pipeline_settings.get("final_top_n", 15)
        if isinstance(pipeline_settings, dict)
        else 15
    )
    # Legacy checkpoints stored generation handoffs in cv_analysis_results. New
    # checkpoints may carry them directly on authoritative Ranking rows.
    legacy_records = source_checkpoint.get("cv_analysis_results")
    ranking_records = [
        {**row, "status": "ready_for_generation", "job_snapshot": row}
        for key in ("ranking_inputs", "ranked")
        for row in source_checkpoint.get(key, [])
        if isinstance(row, dict) and isinstance(row.get("ranking_cv_handoff"), dict)
    ]
    if isinstance(legacy_records, list) and legacy_records and ranking_records:
        legacy_handoffs = {
            str(item.get("canonical_job_identity") or ""): _stable_sha256_json(item)
            for record in legacy_records
            if isinstance(record, dict)
            for item in [record.get("ranking_cv_handoff")]
            if isinstance(item, dict)
        }
        ranking_handoffs = {
            str(item.get("canonical_job_identity") or ""): _stable_sha256_json(item)
            for record in ranking_records
            for item in [record.get("ranking_cv_handoff")]
            if isinstance(item, dict)
        }
        if any(identity in legacy_handoffs and legacy_handoffs[identity] != fingerprint
               for identity, fingerprint in ranking_handoffs.items()):
            raise ApiError(
                409,
                "stage_replay_predecessor_ambiguous",
                "Source checkpoint contains conflicting legacy and Ranking handoff evidence.",
                data={"source_run_id": source.run_id},
                action="Use a source run with one consistent Ranking handoff per job, or repair the checkpoint before replay.",
            )
    records = list(legacy_records or []) if isinstance(legacy_records, list) and legacy_records else ranking_records
    if not records and source_checkpoint.get("ranked"):
        raise ApiError(
            409,
            "stage_replay_predecessor_missing",
            "Source Ranking checkpoint has ranked jobs but no compatible CV handoff evidence.",
            data={"source_run_id": source.run_id},
            action="Use a source run retaining Ranking handoff records, or repair its checkpoint before replay.",
        )
    cv_analysis_results, handoffs, item_failures = _validate_replay_predecessors(
        records=records,
        profile_payload=profile_payload,
        final_top_n=final_top_n,
    )
    bootstrap = _json.loads(_json.dumps(source_checkpoint, ensure_ascii=False))
    bootstrap["cv_analysis_results"] = cv_analysis_results
    bootstrap["cv_results"] = []
    bootstrap["cv_generation_debug_records"] = []
    bootstrap["completed_stage"] = "ranking"
    replay_context = {
        "replay_mode": "stage_replay",
        "replay_source_run_id": source.run_id,
        "start_stage": normalized_start,
        "stop_after_stage": normalized_stop,
        "reused_stages": list(STAGE_SEQUENCE[: required_index + 1]),
        "executed_stages": [normalized_start],
        "checkpoint_sha256": _stable_sha256_json(bootstrap),
        "execution_kind": "deliberate_replay",
        "execution_identity": None,
        "continuation_identity": None,
        "continuation_of_run_id": None,
        "ranking_cv_handoffs_by_identity": handoffs,
        "item_outcomes": item_failures,
        "all_items_ineligible": bool(records) and not handoffs,
        # Stage-artifacts carries upstream handoff evidence; target outputs stay fresh.
        "artifact_lineage": {"required_files": ["stage-artifacts.json"]},
    }
    return {
        "source": source,
        "checkpoint_payload": bootstrap,
        "replay_context": replay_context,
        "jobs_input_json": str(source.jobs_input_json),
        "jobs_input_manifest_json": str(source.jobs_input_manifest_json or "{}"),
        "candidate_profile_json": str(source.candidate_profile_json),
        "candidate_profile_source": str(source.candidate_profile_source or "default_config"),
    }

def _resolve_replay_mode(request: Request) -> str:
    candidate = str(request.query_params.get("replay_mode") or "").strip().lower()
    if candidate in REPLAY_MODES:
        return candidate
    return "strict"


def _apply_trigger_runtime_envelope(
    effective_config: dict[str, Any],
    *,
    jobs_input_source: str | None,
    jobs_input_json: str | None,
    jobs_input_manifest_json: str | None,
    candidate_profile_source: str | None,
    candidate_profile_json: str | None,
    run_mode: str,
) -> dict[str, Any]:
    synonym_management = dict(effective_config.get("synonym_management") or {})
    synonym_management.setdefault("auto_accept_suggestions_enabled", False)
    synonym_management.setdefault("auto_accept_ai_action_enabled", True)
    effective_config["synonym_management"] = synonym_management
    effective_config = apply_synonym_management_defaults(effective_config)

    effective_config["llm_runtime"] = {
        "request_start_interval_secs": get_llm_request_start_interval_secs(effective_config)
    }
    concurrency_defaults = {
        "enrich": 8,
        "ranking": 4,
        "cv_analysis": 4,
        "cv_generation": 4,
    }
    effective_config["stage_runtime"] = {
        stage: {
            "concurrency": get_stage_runtime_concurrency(
                effective_config,
                stage=stage,
                default=default,
            )
        }
        for stage, default in concurrency_defaults.items()
    }
    for retired_key in (
        "enrichment_sleep_secs",
        "enrichment_batch_size",
        "enrichment_concurrency",
        "enrichment_max_retries",
        "rerank_sleep_secs",
    ):
        effective_config.pop(retired_key, None)

    runtime_inputs = effective_config.setdefault("runtime_inputs", {})
    if jobs_input_json:
        runtime_inputs["jobs_input_json"] = jobs_input_json
    if jobs_input_manifest_json:
        runtime_inputs["jobs_input_manifest_json"] = jobs_input_manifest_json
    if candidate_profile_json:
        runtime_inputs["candidate_profile_json"] = candidate_profile_json
    if str(os.environ.get("FITCV_LOCAL_MODE") or "").strip().lower() in {"1", "true", "yes", "on"}:
        runtime_inputs["llm_configuration_snapshot"] = build_packaged_llm_configuration_snapshot()
        runtime_inputs["prompt_configuration_snapshot"] = build_prompt_configuration_snapshot()
        runtime_inputs["system_settings_snapshot"] = load_system_settings()
    runtime_inputs["cv_generation_runtime_expectation"] = _resolve_live_runtime_expectation(
        "cv_generation_structured_write",
        default_model="",
        default_wire_api="responses",
    )
    runtime_inputs["synonym_triage_runtime_expectation"] = _resolve_live_runtime_expectation(
        "synonym_triage_recommendation",
        default_model="synonym_triage_v1",
        default_wire_api="builtin",
    )
    effective_config["trigger_runtime_envelope"] = {
        "jobs_input_source": jobs_input_source,
        "candidate_profile_source": candidate_profile_source,
        "run_mode": run_mode,
        "has_jobs_input_snapshot": bool(jobs_input_json),
        "has_candidate_profile_snapshot": bool(candidate_profile_json),
        "reuse_precheck_warning": {},
    }
    return effective_config


def _materialize_run_jobs_projection(run_id: str, artifact: CanonicalJobs) -> str:
    # Store an absolute path so worker-side config-relative resolution cannot
    # point at a different projection than the trigger persisted.
    path = (Path("data/uploads") / f"{run_id}_jobs.json").resolve()
    write_canonical_jobs(path, artifact)
    return str(path)


def _job_source_api_error(exc: JobSourceError) -> "ApiError":
    status_code = 422 if exc.code in {
        "invalid_scanner_request",
        "unknown_provider",
        "unsupported_provider_url",
        "ambiguous_provider_url",
        "empty_job_input",
    } else 502
    return ApiError(
        status_code,
        exc.code,
        str(exc),
        retryable=status_code == 502,
        action="Check scanner fields and retry." if status_code == 422 else "Retry later or check the provider portal.",
    )


def _resolve_jobs_path_snapshot(
    jobs_path: str, *, max_jobs: int | None = None
) -> tuple[str, CanonicalJobs]:
    normalized_jobs_path = str(jobs_path or "").strip()
    if not normalized_jobs_path:
        raise ApiError(422, "validation_failed", "jobs_path is required for path mode.")
    path_file = Path(normalized_jobs_path)
    if not path_file.exists():
        raise ApiError(
            422,
            "validation_failed",
            (
                f"Jobs file not found: {normalized_jobs_path}. "
                "In Docker use container-visible paths (for example: data/<file>.json), "
                "not host-absolute paths."
            ),
        )
    try:
        parsed_jobs = _json.loads(path_file.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ApiError(
            422,
            "validation_failed",
            f"Cannot read jobs file {normalized_jobs_path}: {exc}",
        ) from exc
    except _json.JSONDecodeError as exc:
        raise ApiError(
            422,
            "validation_failed",
            f"Invalid jobs JSON at {normalized_jobs_path}: {exc}",
        ) from exc
    try:
        artifact = canonicalize_jobs(parsed_jobs)
    except ValueError as exc:
        raise ApiError(
            422,
            "validation_failed",
            f"Invalid jobs JSON at {normalized_jobs_path}: {exc}",
        ) from exc
    if max_jobs is not None:
        if max_jobs <= 0:
            raise ApiError(422, "validation_failed", "max_jobs must be greater than zero.")
        if len(artifact.jobs) > max_jobs:
            artifact = canonicalize_jobs(artifact.jobs[:max_jobs])
    return normalized_jobs_path, artifact


def _resolve_default_candidate_profile_snapshot(config_path: str) -> str:
    from fitcv.candidate import load_profile_yaml as _load_profile_yaml, validate_profile as _validate_profile

    base_cfg_for_profile = load_config(config_path)
    profile_path_str = str(base_cfg_for_profile.get("paths", {}).get("candidate_profile", "") or "").strip()
    if not profile_path_str:
        raise HTTPException(status_code=422, detail="No candidate_profile path configured")
    try:
        resolved_profile = _load_profile_yaml(profile_path_str)
    except FileNotFoundError:
        raise HTTPException(
            status_code=422,
            detail=f"Candidate profile not found: {profile_path_str}",
        )
    profile_errors = _validate_profile(resolved_profile)
    if profile_errors:
        raise HTTPException(
            status_code=422,
            detail=f"Candidate profile validation failed: {'; '.join(profile_errors)}",
        )
    return _json.dumps(resolved_profile, ensure_ascii=False, indent=2)

def _resolve_candidate_profile_snapshot_from_text(raw_text: str) -> str:
    from fitcv.candidate import load_profile_text as _load_profile_text

    try:
        resolved_profile = _load_profile_text(raw_text, format_hint="auto")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return _json.dumps(resolved_profile, ensure_ascii=False, indent=2)

def _load_jobs_input_manifest(raw_manifest_json: str | None) -> dict[str, Any]:
    if not raw_manifest_json:
        return {}
    return decode_json_object_or_none(raw_manifest_json) or {}


def _project_jobs_input_sources(raw_manifest_json: str | None) -> list[dict[str, Any]]:
    manifest = _load_jobs_input_manifest(raw_manifest_json)
    raw_sources = manifest.get("sources")
    if not isinstance(raw_sources, list):
        raw_sources = [
            {"type": "upload", "filename": filename}
            for filename in manifest.get("source_filenames", [])
            if isinstance(filename, str) and filename.strip()
        ] if isinstance(manifest.get("source_filenames"), list) else []

    sources: list[dict[str, Any]] = []
    for raw_source in raw_sources:
        if not isinstance(raw_source, dict):
            continue
        source_type = str(raw_source.get("type") or "").strip().lower()
        if source_type == "upload":
            filename = str(raw_source.get("filename") or "").strip()
            if filename:
                sources.append({"type": "upload", "filename": filename})
        elif source_type == "scan":
            scan_id = str(raw_source.get("scan_id") or "").strip()
            if scan_id:
                sources.append(
                    {
                        "type": "scan",
                        "scan_id": scan_id,
                        "scan_name": str(raw_source.get("scan_name") or "").strip(),
                    }
                )
    return sources


def _format_jobs_path_display(run: PipelineRun) -> str:
    raw_jobs_path = str(getattr(run, "jobs_path", "") or "").strip()
    manifest = _load_jobs_input_manifest(getattr(run, "jobs_input_manifest_json", None))
    source = str(getattr(run, "jobs_input_source", "") or "").strip().lower()
    if source != "upload":
        return raw_jobs_path
    merged_from = manifest.get("source_filenames")
    if not isinstance(merged_from, list):
        return raw_jobs_path
    names = [str(item).strip() for item in merged_from if str(item).strip()]
    if not names:
        return raw_jobs_path
    return f"{raw_jobs_path} (merged from: {', '.join(names)})"

def _attach_jobs_path_display(run: PipelineRun) -> PipelineRun:
    run.jobs_path_display = _format_jobs_path_display(run)  # type: ignore[attr-defined]
    return run


def _canonical_continue_next_stage(run: PipelineRun) -> str | None:
    def _safe_next_stage(stage_name: str | None) -> str | None:
        normalized_stage = str(stage_name or "").strip()
        if not normalized_stage:
            return None
        try:
            return next_pipeline_stage(normalized_stage)
        except ValueError:
            return None

    checkpoint_next_stage: str | None = None
    checkpoint_payload_json = str(run.checkpoint_payload_json or "").strip()
    if checkpoint_payload_json:
        raw_payload = decode_json_object_or_none(checkpoint_payload_json)
        if raw_payload:
            checkpoint_payload = raw_payload.get("checkpoint_payload")
            if not isinstance(checkpoint_payload, dict):
                checkpoint_payload = raw_payload
            restored_state = _restore_pipeline_state(
                run_id=str(run.run_id or ""),
                checkpoint_payload=checkpoint_payload,
            )
            checkpoint_last_completed_stage = _infer_last_completed_stage_from_state(restored_state)
            checkpoint_next_stage = _safe_next_stage(checkpoint_last_completed_stage)

    last_completed_stage = str(run.last_completed_stage or "").strip()
    if last_completed_stage:
        canonical_next_stage = _safe_next_stage(last_completed_stage)
        if canonical_next_stage:
            if checkpoint_next_stage and checkpoint_next_stage != canonical_next_stage:
                return None
            return canonical_next_stage

    completed_stages = list(run.completed_stages or [])
    if completed_stages:
        canonical_next_stage = _safe_next_stage(str(completed_stages[-1]))
        if canonical_next_stage:
            if checkpoint_next_stage and checkpoint_next_stage != canonical_next_stage:
                return None
            return canonical_next_stage

    return None
NEGATIVE_METRIC_LABEL_MARKERS = (
    "Skip Rate",
    "Failure Rate",
    "Validation-Fail Rate",
    "Persistence-Fail Rate",
)
POSITIVE_METRIC_LABEL_MARKERS = (
    "Ready Rate",
    "Accepted Rate",
    "Strong Rate",
)

@dataclasses.dataclass(frozen=True)
class RunArtifactFile:
    filename: str
    label: str
    href: str
    content: str
    show_in_exports: bool = True


@dataclasses.dataclass(frozen=True)
class ControlPlaneStageSpec:
    stage_id: str
    artifact_filename: str
    download_label: str


@dataclasses.dataclass(frozen=True)
class ControlPlaneArtifactSpec:
    filename: str
    label: str
    href_template: str
    state_kind: str
    stage_id: str | None = None
    show_in_exports: bool = True


def _control_plane_stage_specs(stage_ids: tuple[str, ...] = STAGE_SEQUENCE) -> tuple[ControlPlaneStageSpec, ...]:
    return tuple(
        ControlPlaneStageSpec(
            stage_id=stage_id,
            artifact_filename=stage_artifact_filename(stage_id),
            download_label=stage_download_label(stage_id),
        )
        for stage_id in stage_ids
    )


def _control_plane_stage_ids_with_reuse_metrics() -> tuple[str, ...]:
    late_stage_ids = {"enrich", "ranking", "cv_analysis", "cv_generation"}
    return tuple(spec.stage_id for spec in _control_plane_stage_specs() if spec.stage_id in late_stage_ids)


def _control_plane_bundle_artifact_specs() -> tuple[ControlPlaneArtifactSpec, ...]:
    stage_specs = _control_plane_stage_specs(BUNDLE_STAGE_IDS)
    return (
        ControlPlaneArtifactSpec("results.json", "Results JSON (Job Ledger)", "/admin/runs/{run_id}/export.json", "results"),
        ControlPlaneArtifactSpec("hitl-review-audit.json", "HITL Review Audit JSON", "/admin/runs/{run_id}/hitl-review-audit.json", "hitl_review"),
        ControlPlaneArtifactSpec("stage-artifacts.json", "Stage Artifacts JSON (Diagnostics)", "/admin/runs/{run_id}/stage-artifacts.json", "stage_artifacts"),
        *tuple(
            ControlPlaneArtifactSpec(
                spec.artifact_filename,
                spec.download_label,
                f"/admin/runs/{{run_id}}/stage-artifacts/{spec.stage_id}.json",
                "stage_slice",
                stage_id=spec.stage_id,
                show_in_exports=False,
            )
            for spec in stage_specs
        ),
        ControlPlaneArtifactSpec("settings-used.json", "Settings Used JSON", "/admin/runs/{run_id}/settings-used.json", "settings_used"),
        ControlPlaneArtifactSpec("cv-debug.json", "CV Debug JSON", "/admin/runs/{run_id}/cv-debug.json", "cv_debug"),
        ControlPlaneArtifactSpec("cv-generation-review-required.json", "CV Generation Review-Required JSON", "/admin/runs/{run_id}/cv-generation-review-required.json", "review_required"),
        ControlPlaneArtifactSpec("cv-analysis-trace.json", "CV Analysis Trace JSON", "/admin/runs/{run_id}/cv-analysis-trace.json", "trace", stage_id="cv_analysis"),
        ControlPlaneArtifactSpec("cv-generation-trace.json", "CV Generation Trace JSON", "/admin/runs/{run_id}/cv-generation-trace.json", "trace", stage_id="cv_generation"),
        ControlPlaneArtifactSpec("mapping-suggestions.json", "Mapping Suggestions JSON", "/admin/runs/{run_id}/mapping-suggestions.json", "mapping_suggestions"),
        ControlPlaneArtifactSpec("synonym-proposals.json", "Synonym Proposals JSON", "/admin/runs/{run_id}/synonym-proposals.json", "synonym_proposals"),
        ControlPlaneArtifactSpec("synonym-proposals-trace.json", "Synonym Proposals Trace JSON", "/admin/runs/{run_id}/synonym-proposals-trace.json", "synonym_trace"),
        ControlPlaneArtifactSpec("synonym-suppression-diff.json", "Synonym Suppression Diff JSON", "/admin/runs/{run_id}/synonym-suppression-diff.json", "synonym_trace"),
        ControlPlaneArtifactSpec("approved-synonym-proposals.yaml", "Approved Synonym Overlay Delta YAML", "/admin/runs/{run_id}/approved-synonym-proposals.yaml", "approved_overlay"),
        ControlPlaneArtifactSpec("synonym-overlay-used.yaml", "Synonym Overlay Delta Used YAML", "/admin/runs/{run_id}/settings-used.json", "overlay_used"),
    )


def _control_plane_bundle_artifact_spec_map() -> dict[str, ControlPlaneArtifactSpec]:
    return {spec.filename: spec for spec in _control_plane_bundle_artifact_specs()}


def _build_run_artifact_file(
    run_id: str,
    filename: str,
    content: str,
    *,
    show_in_exports: bool | None = None,
) -> RunArtifactFile:
    spec = _control_plane_bundle_artifact_spec_map()[filename]
    return RunArtifactFile(
        filename=filename,
        label=spec.label,
        href=spec.href_template.format(run_id=run_id),
        content=content,
        show_in_exports=spec.show_in_exports if show_in_exports is None else show_in_exports,
    )


def _load_stage_transition_artifacts_payload(run: PipelineRun) -> dict[str, Any]:
    payload = decode_json_object_or_none(run.stage_transition_artifacts_json)
    return payload or {}

def _persist_stage_artifacts_terminal_snapshot(
    *,
    run_id: str,
    client: Any,
    terminal_status: RunStatus,
    snapshot_at: datetime.datetime,
    snapshot_complete: bool,
    degradation_reason: str,
) -> None:
    run = get_run(run_id, client=client)
    if run is None or not run.stage_transition_artifacts_json:
        return
    payload = _load_stage_transition_artifacts_payload(run)
    if not payload:
        return
    payload["status"] = terminal_status.value
    payload["created_at"] = snapshot_at.isoformat()
    payload["snapshot_complete"] = bool(snapshot_complete)
    payload["degradation_reason"] = str(degradation_reason or "").strip()
    update_run_stage_transition_artifacts(
        run_id,
        _json.dumps(payload, ensure_ascii=False),
        client=client,
    )


def _load_json_object(raw_payload: str | None) -> dict[str, Any] | None:
    return decode_json_object_or_none(raw_payload)


def _render_proof_console_diagnostics(run: PipelineRun) -> list[dict[str, Any]]:
    payload = _load_json_object(getattr(run, "cv_generation_debug_json", None)) or {}
    records = payload.get("debug_records") or payload.get("cv_generation_debug_records") or []
    diagnostics: list[dict[str, Any]] = []
    phases = {
        "render_check_failed": "conversion",
        "visibility_check_failed": "visibility",
        "markdown_hash_mismatch": "integrity",
        "missing_pdf_bytes": "integrity",
        "pdf_hash_mismatch": "integrity",
        "renderer_identity_mismatch": "identity",
        "page_check_failed": "page_fit",
    }
    for record in records[:50] if isinstance(records, list) else []:
        if not isinstance(record, dict):
            continue
        proof = _sanitized_render_acceptance(record.get("render_acceptance")) or {}
        reason = record.get("render_proof_rejection_reason") or proof.get("render_proof_rejection_reason")
        if not isinstance(reason, str) or reason not in {*phases, "missing_proof", "incomplete_proof"}:
            reason = None
        if not proof and reason is None:
            continue
        phase = record.get("result_phase") or proof.get("result_phase")
        if not isinstance(phase, str) or phase not in {"conversion", "visibility", "integrity", "identity", "page_fit", "complete"}:
            phase = "complete" if record.get("render_proof_status") == "verified" else phases.get(reason, "integrity")
        page_count = proof.get("page_count")
        if not isinstance(page_count, int) or isinstance(page_count, bool) or not 0 <= page_count <= 1000:
            page_count = None
        geometry = proof.get("page_geometry") or {}
        geometry = {
            key: value for key, value in geometry.items()
            if key == "pages" and isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 1000
            or key in {"width", "height"} and isinstance(value, (int, float)) and 0 <= value <= 10000
            or key == "rotation" and isinstance(value, (int, float)) and -360 <= value <= 360
        }
        safe_identity = {
            key: value for key, value in {
                "renderer_path": proof.get("renderer_path"),
                "renderer_strategy": proof.get("renderer_strategy"),
                "renderer_contract_version": proof.get("renderer_contract_version"),
            }.items()
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value)
        }
        safe_revisions = {
            key: value for key, value in {
                "converter_revision": proof.get("converter_revision"),
                "stylesheet_revision": proof.get("stylesheet_revision"),
                "render_config_fingerprint": proof.get("render_config_fingerprint"),
                "template_sha256": proof.get("template_sha256"),
            }.items()
            if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
        }
        allowed_statuses = {"pass", "fail", "rendered", "render_failed", "not_applicable", "not_requested", "unresolved"}
        proof_states = {
            key: proof[key] for key in (
                "render_status", "renderer_status", "page_fit_status", "external_release_status",
                "expected_text_status", "record_visibility_status", "prose_visibility_status",
                "reference_layout_status",
            ) if isinstance(proof.get(key), str) and proof[key] in allowed_statuses
        }
        renderer_failure = {
            key: proof[key]
            for key in ("renderer_stage", "renderer_exit_code", "renderer_exception_type")
            if key in proof
        }
        diagnostics.append({
            **safe_identity,
            **safe_revisions,
            "result_phase": phase,
            "rejection_code": reason,
            **renderer_failure,
            "page_count": page_count,
            "page_geometry": geometry,
            "proof_states": proof_states,
        })
    return diagnostics


def _stage_artifacts_by_id(run: PipelineRun) -> dict[str, dict[str, Any]]:
    payload = _load_stage_transition_artifacts_payload(run)
    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, dict):
        return {}
    stages = artifacts.get("stages")
    if not isinstance(stages, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for stage_id, stage_payload in stages.items():
        if isinstance(stage_payload, dict):
            result[str(stage_id)] = stage_payload
    return result


def _stage_quality_metrics_from_stage_artifacts(
    stage_artifacts_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    metrics_by_stage: dict[str, Any] = {}
    for stage_id, stage_payload in stage_artifacts_by_id.items():
        decision_summary = dict(stage_payload.get("decision_summary") or {})
        metrics = decision_summary.get("quality_metrics")
        if isinstance(metrics, dict) and metrics:
            metrics_by_stage[stage_id] = metrics
    return metrics_by_stage


def _late_stage_reuse_metrics_from_stage_artifacts(
    stage_artifacts_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    metrics_by_stage: dict[str, Any] = {}
    for stage_id in _control_plane_stage_ids_with_reuse_metrics():
        stage_payload = dict(stage_artifacts_by_id.get(stage_id) or {})
        decision_summary = dict(stage_payload.get("decision_summary") or {})
        reuse_metrics = decision_summary.get("reuse_metrics")
        if isinstance(reuse_metrics, dict) and reuse_metrics:
            metrics_by_stage[stage_id] = reuse_metrics
    return metrics_by_stage


def _run_has_stage_artifact(run: PipelineRun, stage_id: str) -> bool:
    return stage_id in _stage_artifacts_by_id(run)


def _run_has_reached_stage(run: PipelineRun, stage_id: str) -> bool:
    normalized_stage_id = str(stage_id or "").strip()
    if not normalized_stage_id:
        return False
    completed_stages = [str(item).strip() for item in list(run.completed_stages or []) if str(item).strip()]
    if normalized_stage_id in completed_stages:
        return True
    last_completed_stage = str(run.last_completed_stage or "").strip()
    if not last_completed_stage:
        return False
    try:
        target_index = STAGE_SEQUENCE.index(normalized_stage_id)
        last_index = STAGE_SEQUENCE.index(last_completed_stage)
    except ValueError:
        return normalized_stage_id == last_completed_stage
    return target_index <= last_index


def _stage_status_by_id(stage_artifacts_by_id: dict[str, Any]) -> dict[str, str]:
    statuses: dict[str, str] = {}
    for stage_id, block in dict(stage_artifacts_by_id or {}).items():
        if not isinstance(block, dict):
            continue
        normalized_stage_id = str(stage_id or "").strip()
        if not normalized_stage_id:
            continue
        statuses[normalized_stage_id] = str(block.get("status") or "").strip().lower()
    return statuses


def _metric_severity(metric: dict[str, Any], stage_statuses: dict[str, str] | None = None) -> tuple[str, str]:
    rate = float(metric.get("rate") or 0.0)
    denominator = int(metric.get("denominator") or 0)
    label = str(metric.get("label") or "")
    category = str(metric.get("category") or "")
    stage_id = str(metric.get("stage_id") or "").strip()
    stage_status = str((stage_statuses or {}).get(stage_id) or "").strip().lower()
    if stage_status in {"", "not_reached"}:
        return "muted", "Pending"
    if denominator <= 0:
        return "info", "N/A"
    if category == "reuse":
        if rate >= 0.5:
            return "success", "Healthy"
        if rate > 0:
            return "info", "Observed"
        return "muted", "Fresh only"
    if any(marker in label for marker in NEGATIVE_METRIC_LABEL_MARKERS):
        if rate >= 0.5:
            return "error", "Needs attention"
        if rate >= 0.2:
            return "warning", "Watch"
        return "success", "Healthy"
    if any(marker in label for marker in POSITIVE_METRIC_LABEL_MARKERS):
        if rate >= 0.75:
            return "success", "Healthy"
        if rate >= 0.4:
            return "warning", "Watch"
        return "error", "Needs attention"
    if "Stretch Rate" in label:
        if rate >= 0.6:
            return "warning", "Stretch-heavy"
        return "info", "Observed"
    return "info", "Observed"


def _stage_quality_metric_row(
    *,
    stage_id: str,
    label: str,
    rate: float | int | None,
    numerator: int | None,
    denominator: int | None,
    hint: str,
) -> dict[str, Any] | None:
    if rate is None or numerator is None or denominator is None:
        return None
    return {
        "stage_id": stage_id,
        "label": label,
        "rate": float(rate),
        "rate_percent": int(round(float(rate) * 100)),
        "numerator": int(numerator),
        "denominator": int(denominator),
        "hint": hint,
    }


def _build_stage_quality_metric_rows(stage_quality_metrics: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    shortlist = dict(stage_quality_metrics.get("shortlist") or {})
    shortlist_row = _stage_quality_metric_row(
        stage_id="shortlist",
        label="Shortlist Embedding Coverage",
        rate=shortlist.get("embedding_coverage_rate"),
        numerator=shortlist.get("scored_jobs_total"),
        denominator=shortlist.get("eligible_jobs_total"),
        hint="Share of eligible jobs with valid vector evidence.",
    )
    if shortlist_row:
        rows.append(shortlist_row)

    ranking_distribution = dict((stage_quality_metrics.get("ranking") or {}).get("label_distribution") or {})
    ranking_specs = (
        ("Ranking Strong Rate", "strong_rate", "strong_count", "Strong labels among scored ranking inputs."),
        ("Ranking Stretch Rate", "stretch_rate", "stretch_count", "Stretch labels among scored ranking inputs."),
        ("Ranking Skip Rate", "skip_rate", "skip_count", "Skip labels among scored ranking inputs."),
    )
    for label, rate_key, count_key, hint in ranking_specs:
        row = _stage_quality_metric_row(
            stage_id="ranking",
            label=label,
            rate=ranking_distribution.get(rate_key),
            numerator=ranking_distribution.get(count_key),
            denominator=ranking_distribution.get("total_scored"),
            hint=hint,
        )
        if row:
            rows.append(row)

    cv_analysis = dict(stage_quality_metrics.get("cv_analysis") or {})
    cv_analysis_specs = (
        (
            "CV Analysis Reranker Block Rate",
            "blocked_by_reranker_fit_rate",
            "blocked_by_reranker_fit",
            "Ranked jobs stopped before CV analysis because reranker fit was skip.",
        ),
        ("CV Analysis Skip Rate", "skip_rate", "skipped_fit_gate", "Jobs blocked by the fit gate after ranking."),
        (
            "CV Analysis Ready Rate",
            "ready_for_generation_rate",
            "ready_for_generation",
            "Jobs that are ready to hand off to CV generation.",
        ),
        (
            "CV Analysis Failure Rate",
            "analysis_failed_rate",
            "analysis_failed",
            "Analysis records that failed before generation handoff.",
        ),
    )
    for label, rate_key, count_key, hint in cv_analysis_specs:
        row = _stage_quality_metric_row(
            stage_id="cv_analysis",
            label=label,
            rate=cv_analysis.get(rate_key),
            numerator=cv_analysis.get(count_key),
            denominator=cv_analysis.get("total_processed"),
            hint=hint,
        )
        if row:
            rows.append(row)

    cv_generation = dict(stage_quality_metrics.get("cv_generation") or {})
    cv_generation_specs = (
        (
            "CV Generation Accepted Rate",
            "accepted_rate",
            "accepted",
            "Accepted CV outputs among attempted generation jobs.",
        ),
        (
            "CV Generation Validation-Fail Rate",
            "validation_fail_rate",
            "validation_failed",
            "Generated CVs rejected by validation.",
        ),
        (
            "CV Generation Failure Rate",
            "generation_failed_rate",
            "generation_failed",
            "Runtime failures during CV generation.",
        ),
        (
            "CV Generation Persistence-Fail Rate",
            "persistence_failed_rate",
            "persistence_failed",
            "Generated CVs that failed while saving.",
        ),
    )
    for label, rate_key, count_key, hint in cv_generation_specs:
        row = _stage_quality_metric_row(
            stage_id="cv_generation",
            label=label,
            rate=cv_generation.get(rate_key),
            numerator=cv_generation.get(count_key),
            denominator=cv_generation.get("total_attempted"),
            hint=hint,
        )
        if row:
            rows.append(row)

    return rows


def _build_late_stage_reuse_metric_rows(late_stage_reuse_metrics: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    enrich = dict(late_stage_reuse_metrics.get("enrich") or {})
    enrich_row = _stage_quality_metric_row(
        stage_id="enrich",
        label="Enrich Reuse Rate",
        rate=enrich.get("reuse_rate"),
        numerator=enrich.get("reused_rows"),
        denominator=enrich.get("total_rows"),
        hint="Exact-match enrich rows reused from prior runs with matching fingerprints.",
    )
    if enrich_row:
        enrich_row["fresh_count"] = int(enrich.get("fresh_rows") or 0)
        rows.append(enrich_row)

    ranking = dict(late_stage_reuse_metrics.get("ranking") or {})
    ranking_row = _stage_quality_metric_row(
        stage_id="ranking",
        label="Ranking AI-Score Reuse Rate",
        rate=ranking.get("reuse_rate"),
        numerator=ranking.get("reused_ai_scores"),
        denominator=ranking.get("total_ai_scores"),
        hint="Exact-match AI-score rows reused from previous successful runs.",
    )
    if ranking_row:
        ranking_row["fresh_count"] = int(ranking.get("fresh_ai_scores") or 0)
        rows.append(ranking_row)

    cv_analysis = dict(late_stage_reuse_metrics.get("cv_analysis") or {})
    cv_analysis_row = _stage_quality_metric_row(
        stage_id="cv_analysis",
        label="CV Analysis Reuse Rate",
        rate=cv_analysis.get("analysis_reuse_rate"),
        numerator=cv_analysis.get("reused_analysis_rows"),
        denominator=cv_analysis.get("analysis_rows_executed"),
        hint="Exact-match analysis records reused from previous successful runs.",
    )
    if cv_analysis_row:
        cv_analysis_row["fresh_count"] = int(cv_analysis.get("fresh_analysis_rows") or 0)
        rows.append(cv_analysis_row)

    cv_generation = dict(late_stage_reuse_metrics.get("cv_generation") or {})
    cv_generation_row = _stage_quality_metric_row(
        stage_id="cv_generation",
        label="CV Generation Reuse Rate",
        rate=cv_generation.get("reuse_rate"),
        numerator=cv_generation.get("reused_rows"),
        denominator=cv_generation.get("total_rows"),
        hint="Exact-match CV generation outputs reused from prior runs.",
    )
    if cv_generation_row:
        cv_generation_row["fresh_count"] = int(cv_generation.get("fresh_rows") or 0)
        rows.append(cv_generation_row)

    return rows


def _build_run_health_rows(
    stage_quality_metric_rows: list[dict[str, Any]],
    late_stage_reuse_metric_rows: list[dict[str, Any]],
    stage_artifacts_by_id: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    stage_statuses = _stage_status_by_id(dict(stage_artifacts_by_id or {}))
    for row in stage_quality_metric_rows:
        item = dict(row)
        item["category"] = "quality"
        severity, severity_label = _metric_severity(item, stage_statuses)
        item["severity"] = severity
        item["severity_label"] = severity_label
        rows.append(item)
    for row in late_stage_reuse_metric_rows:
        item = dict(row)
        item["category"] = "reuse"
        severity, severity_label = _metric_severity(item, stage_statuses)
        item["severity"] = severity
        item["severity_label"] = severity_label
        rows.append(item)
    return rows



def _latest_reuse_anomaly_summary(events: list[RunEvent]) -> dict[str, Any]:
    latest: dict[str, Any] | None = None
    for event in events:
        if str(getattr(event, "stage", "") or "").strip() != "reuse_anomaly":
            continue
        payload = _event_payload(event)
        output_snapshot = dict(payload.get("output_snapshot") or {})
        stages = [item for item in list(output_snapshot.get("stages") or []) if isinstance(item, dict)]
        if not stages:
            continue
        latest = {
            "status": str(output_snapshot.get("status") or "breached"),
            "min_overlap": int(output_snapshot.get("min_overlap") or 0),
            "reuse_rate_floor": float(output_snapshot.get("reuse_rate_floor") or 0.0),
            "stages": [
                {
                    "stage_id": str(stage.get("stage_id") or ""),
                    "total": int(stage.get("total") or 0),
                    "reused": int(stage.get("reused") or 0),
                    "fresh": int(stage.get("fresh") or 0),
                    "reuse_rate": float(stage.get("reuse_rate") or 0.0),
                    "reuse_rate_percent": int(round(float(stage.get("reuse_rate") or 0.0) * 100)),
                }
                for stage in stages
            ],
            "occurred_at": (
                event.created_at.isoformat()
                if getattr(event, "created_at", None) is not None
                else None
            ),
            "occurred_at_display": _format_compact_utc_timestamp(
                event.created_at.isoformat() if getattr(event, "created_at", None) is not None else None
            ),
        }
    return latest or {
        "status": "healthy",
        "min_overlap": 0,
        "reuse_rate_floor": 0.0,
        "stages": [],
        "occurred_at": None,
        "occurred_at_display": None,
    }
def _build_stage_slice_payload(run: PipelineRun, stage_id: str) -> dict[str, Any] | None:
    if stage_id not in BUNDLE_STAGE_IDS:
        return None
    artifact_payload = _load_stage_transition_artifacts_payload(run)
    if not artifact_payload:
        return None
    artifacts = artifact_payload.get("artifacts") or {}
    stages = artifacts.get("stages") or {}
    stage_artifact = stages.get(stage_id)
    if not isinstance(stage_artifact, dict):
        return None
    return {
        "run_id": run.run_id,
        "stage_id": stage_id,
        "artifact_schema_version": STAGE_TRANSITION_ARTIFACTS_STAGE_SCHEMA_VERSION,
        "created_at": artifact_payload.get("created_at"),
        "stage_artifact": stage_artifact,
    }


def _build_available_run_artifact_files(run: PipelineRun) -> list[RunArtifactFile]:
    files: list[RunArtifactFile] = []
    stage_artifacts_by_id = _stage_artifacts_by_id(run)
    stage_transition_artifact_payload = _load_stage_transition_artifacts_payload(run)
    artifact_payloads = build_terminal_run_artifact_payloads(run_record=run, events=[])

    results_payload = artifact_payloads.get("export.json")
    if run.status == RunStatus.SUCCEEDED and isinstance(results_payload, dict):
        files.append(
            _build_run_artifact_file(
                run.run_id,
                "results.json",
                _json.dumps(results_payload, ensure_ascii=False, indent=2),
            )
        )
    hitl_review_payload = artifact_payloads.get("hitl-review-audit.json")
    if run.status == RunStatus.SUCCEEDED and isinstance(hitl_review_payload, dict):
        files.append(
            _build_run_artifact_file(
                run.run_id,
                "hitl-review-audit.json",
                _json.dumps(hitl_review_payload, ensure_ascii=False, indent=2),
            )
        )
    if run.status == RunStatus.SUCCEEDED and run.cv_generation_debug_json:
        files.append(
            _build_run_artifact_file(
                run.run_id,
                "cv-debug.json",
                pretty_json_string_or_fallback(run.cv_generation_debug_json),
            )
        )
        review_required_payload = _build_cv_generation_review_required_payload(run)
        if isinstance(review_required_payload, dict):
            files.append(
                _build_run_artifact_file(
                    run.run_id,
                    "cv-generation-review-required.json",
                    _json.dumps(review_required_payload, ensure_ascii=False, indent=2),
                )
            )
    cv_analysis_trace_payload = _load_run_cv_analysis_trace_payload(run)
    if run.status == RunStatus.SUCCEEDED:
        if not isinstance(cv_analysis_trace_payload, dict):
            cv_analysis_trace_payload = _default_not_applicable_trace_payload(
                run=run,
                trace_name="cv_analysis_trace",
            )
        files.append(
            _build_run_artifact_file(
                run.run_id,
                "cv-analysis-trace.json",
                _json.dumps(cv_analysis_trace_payload, ensure_ascii=False, indent=2),
            )
        )
    cv_generation_trace_payload = _load_run_cv_generation_trace_payload(run)
    if run.status == RunStatus.SUCCEEDED:
        if not isinstance(cv_generation_trace_payload, dict):
            cv_generation_trace_payload = _default_not_applicable_trace_payload(
                run=run,
                trace_name="cv_generation_trace",
            )
        files.append(
            _build_run_artifact_file(
                run.run_id,
                "cv-generation-trace.json",
                _json.dumps(cv_generation_trace_payload, ensure_ascii=False, indent=2),
            )
        )
    if run.status == RunStatus.SUCCEEDED and run.settings_used_json:
        files.append(
            _build_run_artifact_file(
                run.run_id,
                "settings-used.json",
                pretty_json_string_or_fallback(run.settings_used_json),
            )
        )
    if run.mapping_suggestions_json and _run_has_reached_stage(run, "enrich") and "enrich" in stage_artifacts_by_id:
        files.append(
            _build_run_artifact_file(
                run.run_id,
                "mapping-suggestions.json",
                pretty_json_string_or_fallback(run.mapping_suggestions_json),
            )
        )
    if run.synonym_proposals_json and (
        _run_has_reached_stage(run, "enrich") or _run_has_stage_artifact(run, "enrich")
    ):
        files.append(
            _build_run_artifact_file(
                run.run_id,
                "synonym-proposals.json",
                pretty_json_string_or_fallback(run.synonym_proposals_json),
            )
        )
        approved_overlay_yaml = _build_run_approved_synonym_overlay_yaml(run)
        if approved_overlay_yaml:
            files.append(
                _build_run_artifact_file(
                    run.run_id,
                    "approved-synonym-proposals.yaml",
                    approved_overlay_yaml,
                )
            )
    synonym_overlay_info = _extract_run_synonym_overlay_info(run)
    runtime_overlay_yaml = str(synonym_overlay_info.get("run_overlay_yaml") or "").strip()
    if runtime_overlay_yaml:
        files.append(
            _build_run_artifact_file(
                run.run_id,
                "synonym-overlay-used.yaml",
                runtime_overlay_yaml if runtime_overlay_yaml.endswith("\n") else runtime_overlay_yaml + "\n",
            )
        )
    synonym_proposals_trace_payload = artifact_payloads.get("synonym-proposals-trace.json")
    synonym_suppression_diff_payload = artifact_payloads.get("synonym-suppression-diff.json")
    if isinstance(synonym_proposals_trace_payload, dict) and isinstance(synonym_suppression_diff_payload, dict):
        files.append(
            _build_run_artifact_file(
                run.run_id,
                "synonym-proposals-trace.json",
                _json.dumps(synonym_proposals_trace_payload, ensure_ascii=False, indent=2),
            )
        )
        files.append(
            _build_run_artifact_file(
                run.run_id,
                "synonym-suppression-diff.json",
                _json.dumps(synonym_suppression_diff_payload, ensure_ascii=False, indent=2),
            )
        )
    if stage_transition_artifact_payload and run.status != RunStatus.QUEUED:
        files.append(
            _build_run_artifact_file(
                run.run_id,
                "stage-artifacts.json",
                _json.dumps(stage_transition_artifact_payload, ensure_ascii=False, indent=2),
            )
        )
        for stage_id in BUNDLE_STAGE_IDS:
            payload = _build_stage_slice_payload(run, stage_id)
            if payload is None:
                continue
            files.append(
                _build_run_artifact_file(
                    run.run_id,
                    stage_artifact_filename(stage_id),
                    _json.dumps(payload, ensure_ascii=False, indent=2),
                    show_in_exports=False,
                )
            )
    return files




def _load_run_cv_generation_trace_payload(run: PipelineRun) -> dict[str, Any] | None:
    payload = _load_json_object(run.cv_generation_debug_json)
    return load_cv_generation_trace_payload(payload)


def _build_hitl_review_queue(run: PipelineRun) -> dict[str, Any]:
    payload = _load_run_cv_generation_debug_payload(run)
    if not isinstance(payload, dict):
        return {"queue_items": [], "pending_count": 0, "total_review_required": 0, "actions_count": 0}
    persisted_cv_version_ids = _persisted_cv_version_ids_by_job_url(run.run_id)
    records = list(payload.get("debug_records") or payload.get("cv_generation_debug_records") or [])
    actions = [item for item in list(payload.get("hitl_review_actions") or []) if isinstance(item, dict)]
    latest_action_by_review_item_id: dict[str, dict[str, Any]] = {}
    latest_action_by_job: dict[str, dict[str, Any]] = {}
    latest_action_by_uncertainty: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for action in actions:
        review_item_id = str(action.get("review_item_id") or "").strip()
        if review_item_id:
            latest_action_by_review_item_id[review_item_id] = action
        job_url = str(action.get("job_url") or "").strip()
        if not job_url:
            continue
        latest_action_by_job[job_url] = action
        uncertainty_id = str(action.get("uncertainty_id") or "").strip()
        resolution_key = str(action.get("resolution_key") or "").strip()
        if uncertainty_id or resolution_key:
            latest_action_by_uncertainty[(job_url, review_item_id, uncertainty_id, resolution_key)] = action
            if job_url:
                latest_action_by_uncertainty[(job_url, "", uncertainty_id, resolution_key)] = action
    queue_items: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        if str(record.get("status") or "").strip() != "review_required":
            continue
        review_item_id = str(record.get("review_item_id") or "").strip()
        job_url = str(record.get("job_url") or "").strip()
        action = latest_action_by_review_item_id.get(review_item_id) if review_item_id else None
        if action is None and job_url:
            action = latest_action_by_job.get(job_url)
        action_name = str((action or {}).get("action") or "").strip() or None
        resolution_status = _normalize_hitl_resolution_status(action_name, (action or {}).get("resolution_status"))
        uncertainties = []
        for uncertainty in list(record.get("uncertainties") or []):
            if not isinstance(uncertainty, dict):
                continue
            projected_uncertainty = dict(uncertainty)
            uncertainty_id = str(projected_uncertainty.get("uncertainty_id") or "").strip()
            resolution_key = str(projected_uncertainty.get("resolution_key") or "").strip()
            uncertainty_action = latest_action_by_uncertainty.get(
                (job_url, review_item_id, uncertainty_id, resolution_key)
            )
            if uncertainty_action is None and job_url:
                uncertainty_action = latest_action_by_uncertainty.get(
                    (job_url, "", uncertainty_id, resolution_key)
                )
            if uncertainty_action is None and len(list(record.get("uncertainties") or [])) == 1:
                uncertainty_action = action
            if uncertainty_action is not None:
                projected_uncertainty["resolution_action"] = str(uncertainty_action.get("action") or "").strip() or None
                projected_uncertainty["resolution_status"] = _normalize_hitl_resolution_status(
                    uncertainty_action.get("action"),
                    uncertainty_action.get("resolution_status"),
                )
            projected_uncertainty["resolution_status"] = _normalize_hitl_resolution_status(
                projected_uncertainty.get("resolution_action"),
                projected_uncertainty.get("resolution_status"),
            )
            projected_uncertainty["is_actionable"] = _is_hitl_resolution_pending(
                projected_uncertainty["resolution_status"]
            )
            projected_uncertainty["allowed_actions"] = (
                ["RESOLVE_WITH_ANSWER", "CONFIRM_OMIT", "OVERRIDE_BLOCK"]
                if projected_uncertainty["is_actionable"]
                else []
            )
            uncertainties.append(projected_uncertainty)
        pending_uncertainties = [
            uncertainty for uncertainty in uncertainties
            if _is_hitl_resolution_pending(
                uncertainty.get("resolution_status") or uncertainty.get("resolution_action")
            )
        ]
        pending = bool(pending_uncertainties) if uncertainties else _is_hitl_resolution_pending(resolution_status)
        if pending:
            resolution_status = "pending"
        markdown_preview = str(record.get("markdown_preview") or "").strip()
        if not markdown_preview:
            markdown_preview = str(record.get("markdown_full") or "").strip()
        if not markdown_preview:
            markdown_preview = str(record.get("markdown_final") or "").strip()
        if markdown_preview and len(markdown_preview) > 2400:
            markdown_preview = markdown_preview[:2400] + "\n...[truncated in review queue]"
        queue_items.append(
            {
                "job_url": job_url,
                "review_item_id": review_item_id or None,
                "missing_job_url": not bool(job_url),
                "job_title": str(record.get("job_title") or "").strip() or "Unknown title",
                "fit_classification": str(record.get("fit_classification") or "").strip() or "unknown",
                "reason": str((record.get("error") or {}).get("message") or "").strip() or "Manual review required.",
                "action": action_name,
                "action_at": str((action or {}).get("created_at") or "").strip() or None,
                "action_at_display": _format_compact_utc_timestamp((action or {}).get("created_at")),
                "action_by": str((action or {}).get("actor") or "").strip() or None,
                "resolution_status": resolution_status,
                "pending": pending,
                "cv_markdown_preview": markdown_preview or None,
                "cv_preview_available": bool(markdown_preview),
                "last_regenerated_at": _format_compact_utc_timestamp(record.get("last_regenerated_at")),
                "regenerated_draft_fingerprint": str(record.get("regenerated_draft_fingerprint") or "").strip() or None,
                "regeneration_job_id": str((action or {}).get("regeneration_job_id") or "").strip() or None,
                "candidate_profile_id": str(record.get("candidate_profile_id") or "").strip() or None,
                "candidate_profile_revision": str(record.get("candidate_profile_revision") or "").strip() or None,
                "source_profile_fingerprint": str(record.get("source_profile_fingerprint") or "").strip() or None,
                "review_revision": _canonical_cv_review_revision(
                    review_item_id=review_item_id or None,
                    status="review_required" if pending else resolution_status or "resolved",
                    cv_version_id=persisted_cv_version_ids.get(job_url) or record.get("cv_version_id"),
                    candidate_profile_id=record.get("candidate_profile_id"),
                    candidate_profile_revision=record.get("candidate_profile_revision"),
                    source_profile_fingerprint=record.get("source_profile_fingerprint"),
                    uncertainties=uncertainties,
                ),
                "uncertainties": uncertainties,
                "resolution_actions": [
                    item for item in list(record.get("uncertainties") or [])
                    if isinstance(item, dict) and item.get("resolution_action")
                ],
            }
        )
    queue_items.sort(key=lambda item: (not item["pending"], item["job_title"].lower(), item["job_url"]))
    pending_count = sum(1 for item in queue_items if item["pending"])
    return {
        "queue_items": queue_items,
        "pending_count": pending_count,
        "total_review_required": len(queue_items),
        "actions_count": len(actions),
    }


HITL_REVIEW_QUEUE_INLINE_THRESHOLD = 5

def _build_hitl_closure_summary(run: PipelineRun, queue: dict[str, Any] | None = None) -> dict[str, Any]:
    queue_payload = queue or _build_hitl_review_queue(run)
    queue_items = [item for item in list(queue_payload.get("queue_items") or []) if isinstance(item, dict)]
    resolution_totals: dict[str, int] = {}
    for item in queue_items:
        resolution = str(item.get("resolution_status") or "pending").strip() or "pending"
        resolution_totals[resolution] = resolution_totals.get(resolution, 0) + 1
    pending_total = int(queue_payload.get("pending_count") or 0)
    review_required_total = int(queue_payload.get("total_review_required") or 0)
    all_terminal = bool(queue_items) and pending_total == 0
    accepted_cv_total = int(run.cvs_generated or 0)
    requires_no_accepted_ack = all_terminal and accepted_cv_total <= 0
    closure_mode = "incomplete"
    if all_terminal:
        closure_mode = "all_review_rows_terminal"
        if accepted_cv_total <= 0:
            closure_mode = "all_review_rows_terminal_no_accepted_cv"
    return {
        "review_required_total": review_required_total,
        "pending_total": pending_total,
        "resolution_totals": resolution_totals,
        "all_terminal": all_terminal,
        "accepted_cv_total": accepted_cv_total,
        "requires_no_accepted_ack": requires_no_accepted_ack,
        "closure_mode": closure_mode,
    }

def _checkpoint_truth_for_review_closure(run: PipelineRun) -> tuple[str | None, list[str], str | None]:
    """Preserve stage-owned checkpoint truth when lifecycle closes review."""
    completed_stages = [str(item).strip() for item in list(run.completed_stages or []) if str(item).strip()]
    last_completed_stage = str(run.last_completed_stage or "").strip() or None
    if last_completed_stage is None and completed_stages:
        last_completed_stage = completed_stages[-1]
    checkpoint_payload_json = run.checkpoint_payload_json
    return (last_completed_stage, completed_stages, checkpoint_payload_json)

def _effective_settings_dict(run: PipelineRun) -> dict[str, Any]:
    payload = _load_json_object(run.effective_settings_json)
    return payload if isinstance(payload, dict) else {}

def _review_record_for_job(run: PipelineRun, job_url: str) -> dict[str, Any] | None:
    payload = _load_run_cv_generation_debug_payload(run)
    if not isinstance(payload, dict):
        return None
    normalized_job_url = str(job_url or "").strip()
    for record in list(payload.get("debug_records") or payload.get("cv_generation_debug_records") or []):
        if not isinstance(record, dict):
            continue
        if str(record.get("status") or "").strip() != "review_required":
            continue
        if str(record.get("job_url") or "").strip() == normalized_job_url:
            return record
    return None

def _finalize_review_draft_as_cv_artifact(
    *,
    run: PipelineRun,
    job_url: str,
    record: dict[str, Any] | None,
    client: Any,
) -> tuple[bool, str, str | None]:
    if not isinstance(record, dict):
        return (False, "not_review_required", None)
    markdown_full = str(record.get("markdown_full") or "").strip()
    markdown_legacy = str(record.get("markdown_final") or "").strip()
    markdown = markdown_full or markdown_legacy
    if not markdown:
        return (False, "missing_draft_for_approve", None)
    lowered_markdown = markdown.lower()
    if any(lowered_markdown.endswith(sentinel) for sentinel in _TRUNCATED_MARKDOWN_SENTINELS):
        return (False, "truncated_draft_blocked", None)
    validation = record.get("validation")
    content_valid = bool(record.get("content_acceptance"))
    if not content_valid and isinstance(validation, dict):
        content_valid = bool(validation.get("valid"))
    effective_config = _load_run_effective_config_snapshot(run)
    render_acceptance = render_cv_native_acceptance(markdown, effective_config)
    if not final_artifact_acceptance_passes(
        content_valid=content_valid,
        render_acceptance=render_acceptance,
        artifact_bytes=(
            Path(str(render_acceptance.get("artifact_pdf_path"))).read_bytes()
            if isinstance(render_acceptance, dict)
            and str(render_acceptance.get("artifact_pdf_path") or "").strip()
            and Path(str(render_acceptance.get("artifact_pdf_path"))).is_file()
            else None
        ),
    ):
        return (False, "final_artifact_unverified", None)
    record["render_acceptance"] = render_acceptance
    record["page_fit_status"] = render_acceptance.get("page_fit_status")
    record["artifact_checksum"] = render_acceptance.get("artifact_checksum")
    rows = _results_export_rows(run)
    row = next((item for item in rows if str(item.get("job_url") or "").strip() == str(job_url or "").strip()), {})
    effective_settings = _effective_settings_dict(run)
    fit_classification = str(record.get("fit_classification") or row.get("fit_classification") or "unknown").strip() or "unknown"
    finalization_key = str(record.get("review_item_id") or job_url).strip()
    version_record = create_cv_version_record(
        job_url=str(job_url),
        run_id=str(run.run_id),
        run_job_id=str(record.get("run_job_id") or "").strip() or None,
        trace_id=str(record.get("trace_id") or "").strip() or None,
        enrichment_version=str(row.get("enrichment_version") or record.get("enrichment_version") or "review_finalize"),
        vector_rank=int(row.get("vector_rank") or row.get("rank") or 0),
        ai_score=float(row.get("ai_score") or 0.0),
        final_score=float(
            row.get("baseline_fit")
            if row.get("baseline_fit") is not None
            else row.get("final_score") or 0.0
        ),
        evidence_ids=list(row.get("evidence_ids") or []),
        prompt_version=str(
            row.get("prompt_version")
            or effective_settings.get("cv_generation_prompt_version")
            or effective_settings.get("cv_prompt_version")
            or "review_finalize_v1"
        ),
        cv_markdown=markdown,
        gap_summary=dict(record.get("gap_summary") or {}),
        fit_classification=fit_classification,
        cv_structured=(dict(record.get("structured_cv_final") or {}) or None),
        cv_generation_model=str(record.get("model") or effective_settings.get("cv_generation_model") or "") or None,
        cv_prompt_version=str(
            effective_settings.get("cv_generation_prompt_version")
            or effective_settings.get("cv_prompt_version")
            or row.get("prompt_version")
            or ""
        ) or None,
        cv_generation_input_fingerprint=str(record.get("cv_generation_input_fingerprint") or "") or None,
        cv_generation_reuse_status=str(record.get("cv_generation_reuse_status") or "") or None,
        render_acceptance=render_acceptance,
        version_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"fitcv:review-finalize:{run.run_id}:{finalization_key}")),
    )
    errors = insert_cv_version_row(version_record, client=client)
    if errors:
        return (False, "persist_failed", None)
    return (True, "finalized", str(version_record.get("version_id") or ""))


def _append_accepted_artifact_event(
    payload: dict[str, Any],
    *,
    run_id: str,
    job_url: str,
    artifact_id: str | None,
    record: dict[str, Any] | None,
    finalized_at: str,
) -> None:
    if not artifact_id:
        return
    render_acceptance = (record or {}).get("render_acceptance")
    pdf_path = Path(str((render_acceptance or {}).get("artifact_pdf_path") or ""))
    pdf_bytes = pdf_path.read_bytes() if isinstance(render_acceptance, dict) and pdf_path.is_file() else None
    if not final_artifact_acceptance_passes(
        content_acceptance=True,
        page_fit_status=(record or {}).get("page_fit_status"),
        render_acceptance=render_acceptance,
        content_checksum=(record or {}).get("content_checksum"),
        artifact_bytes=pdf_bytes,
    ):
        return
    events = [item for item in list(payload.get("accepted_artifact_events") or []) if isinstance(item, dict)]
    if any(str(item.get("artifact_id") or "") == artifact_id for item in events):
        return
    events.append(
        accepted_cv_artifact_event_v1(
            artifact_id=artifact_id,
            job_url=job_url,
            run_id=run_id,
            trace_id=(record or {}).get("trace_id"),
            run_job_id=(record or {}).get("run_job_id"),
            acceptance_mode="human_confirmed",
            accepted_at=finalized_at,
            finalized_at=finalized_at,
            generation_input_fingerprint=(record or {}).get("cv_generation_input_fingerprint"),
            page_fit_status=(record or {}).get("page_fit_status"),
            render_acceptance=render_acceptance,
            content_checksum=(record or {}).get("content_checksum"),
            artifact_bytes=pdf_bytes,
        )
    )
    payload["accepted_artifact_events"] = events

def _build_hitl_review_audit_payload(run: PipelineRun) -> dict[str, Any]:
    queue = _build_hitl_review_queue(run)
    payload = _load_run_cv_generation_debug_payload(run)
    actions = [item for item in list((payload or {}).get("hitl_review_actions") or []) if isinstance(item, dict)]
    queue_items = [item for item in list(queue.get("queue_items") or []) if isinstance(item, dict)]
    closure_summary = _build_hitl_closure_summary(run, queue=queue)
    return {
        "schema_version": "hitl_review_audit_v1",
        "run_id": run.run_id,
        "status": run.status.value,
        "summary": {
            "review_required_total": closure_summary.get("review_required_total"),
            "pending_total": closure_summary.get("pending_total"),
            "actions_total": len(actions),
            "closure_mode": closure_summary.get("closure_mode"),
            "resolution_totals": closure_summary.get("resolution_totals"),
            "accepted_cv_total": closure_summary.get("accepted_cv_total"),
            "requires_no_accepted_ack": closure_summary.get("requires_no_accepted_ack"),
        },
        "queue_items": queue_items,
        "actions": actions,
    }

def _build_synonym_proposal_review_queue(run: PipelineRun) -> dict[str, Any]:
    payload = _load_run_synonym_proposals_payload(run)
    if not isinstance(payload, dict):
        return {"items": [], "pending_count": 0, "total_count": 0}
    trace_payload = _load_run_synonym_proposals_trace_payload(run) or {}
    trace_summary = dict(trace_payload.get("trace_summary") or {})
    global_synonyms = _global_synonyms_for_proposal_evaluation(run)
    items: list[dict[str, Any]] = []
    lane_keys = ("skill", "domain", "role_family")
    lane_summary: dict[str, dict[str, Any]] = {
        key: {
            "field": key,
            "label": "Skills" if key == "skill" else ("Domain" if key == "domain" else "Role Family"),
            "total": 0,
            "pending": 0,
            "approved": 0,
            "suppressed": 0,
            "generated": 0,
            "zero_state_reason": "no_suggestions",
        }
        for key in lane_keys
    }
    filtered_as_already_global_count = 0
    for proposal in list(payload.get("proposals") or []):
        if not isinstance(proposal, dict):
            continue
        field = str(proposal.get("field") or "skill").strip().lower() or "skill"
        status = str(proposal.get("proposal_status") or "proposed_unreviewed").strip() or "proposed_unreviewed"
        pending = status in {"proposed_unreviewed", "in_review", "deferred"}
        review_history = [entry for entry in list(proposal.get("review_history") or []) if isinstance(entry, dict)]
        global_promotion_history = [
            entry for entry in list(proposal.get("global_promotion_history") or []) if isinstance(entry, dict)
        ]
        alias = str(proposal.get("alias") or "").strip().lower()
        canonical = str(proposal.get("canonical") or "").strip().lower()
        already_global = field == "skill" and bool(alias) and bool(canonical) and global_synonyms.get(alias) == canonical
        if already_global:
            filtered_as_already_global_count += 1
            lane_summary.setdefault(field, {"field": field, "label": field, "total": 0, "pending": 0, "approved": 0, "suppressed": 0, "generated": 0, "zero_state_reason": "no_suggestions"})
            lane_summary[field]["suppressed"] = int(lane_summary[field].get("suppressed", 0)) + 1
            continue
        lane_summary.setdefault(field, {"field": field, "label": field, "total": 0, "pending": 0, "approved": 0, "suppressed": 0, "generated": 0, "zero_state_reason": "no_suggestions"})
        lane_summary[field]["generated"] = int(lane_summary[field].get("generated", 0)) + 1
        latest_action = review_history[-1] if review_history else {}
        item = {
            "proposal_id": str(proposal.get("proposal_id") or "").strip(),
            "field": field,
            "alias": str(proposal.get("alias") or "").strip() or "—",
            "canonical": str(proposal.get("canonical") or "").strip() or "—",
            "confidence": float(proposal.get("confidence") or 0.0),
            "status": status,
            "pending": pending,
            "latest_action": str(latest_action.get("action") or "").strip() or None,
            "latest_action_at": str(latest_action.get("acted_at") or "").strip() or None,
            "latest_action_at_display": _format_compact_utc_timestamp(latest_action.get("acted_at")),
            "latest_action_by": str(latest_action.get("acted_by") or "").strip() or None,
            "recommended_action": str(proposal.get("recommended_action") or "").strip() or None,
            "recommendation_confidence": float(proposal.get("recommendation_confidence") or 0.0),
            "recommendation_rationale": str(proposal.get("recommendation_rationale") or "").strip() or None,
            "recommendation_risk_flags": [
                str(flag).strip()
                for flag in list(proposal.get("recommendation_risk_flags") or [])
                if str(flag).strip()
            ],
            "globally_promoted": bool(global_promotion_history) or already_global,
        }
        items.append(item)
        lane_summary[field]["total"] = int(lane_summary[field].get("total", 0)) + 1
        if pending:
            lane_summary[field]["pending"] = int(lane_summary[field].get("pending", 0)) + 1
        if status == "approved_for_run_overlay":
            lane_summary[field]["approved"] = int(lane_summary[field].get("approved", 0)) + 1
    items.sort(key=lambda item: (not item["pending"], -item["confidence"], item["alias"], item["canonical"]))
    triage_status = "not_generated"
    if items:
        pending_items = [item for item in items if bool(item.get("pending"))]
        pending_with_reco = [
            item
            for item in pending_items
            if str(item.get("recommended_action") or "").strip()
        ]
        if pending_items and len(pending_with_reco) == len(pending_items):
            triage_status = "fresh"
        elif pending_with_reco:
            triage_status = "partial"
        else:
            triage_status = "stale"
    suppressed_by_field_from_trace = {
        str(field).strip().lower(): int(count or 0)
        for field, count in dict(trace_summary.get("suppressed_count_by_field") or {}).items()
        if str(field).strip()
    }
    for field_key, suppressed_count in suppressed_by_field_from_trace.items():
        lane_summary.setdefault(
            field_key,
            {
                "field": field_key,
                "label": "Skills" if field_key == "skill" else ("Domain" if field_key == "domain" else "Role Family"),
                "total": 0,
                "pending": 0,
                "approved": 0,
                "suppressed": 0,
                "generated": 0,
                "zero_state_reason": "no_suggestions",
            },
        )
        lane_summary[field_key]["suppressed"] = max(
            int(lane_summary[field_key].get("suppressed", 0)),
            suppressed_count,
        )
    for field_key, lane in lane_summary.items():
        total = int(lane.get("total", 0))
        suppressed = int(lane.get("suppressed", 0))
        generated = int(lane.get("generated", 0))
        if total > 0:
            lane["zero_state_reason"] = None
        elif generated == 0 and suppressed > 0:
            lane["zero_state_reason"] = "all_suppressed"
        elif generated == 0:
            lane["zero_state_reason"] = "no_suggestions"
        else:
            lane["zero_state_reason"] = None
    triage_summary = {
        "generated_total": int(trace_summary.get("triage_recommendation_generated_total") or 0),
        "reused_total": int(trace_summary.get("triage_recommendation_reused_total") or 0),
        "fresh_total": int(trace_summary.get("triage_recommendation_fresh_total") or 0),
        "suppressed_total": int(trace_summary.get("triage_recommendation_suppressed_total") or 0),
        "reuse_reason": str(trace_summary.get("triage_recommendation_reuse_reason") or "not_available"),
        "fingerprint": str(trace_summary.get("triage_recommendation_fingerprint") or "").strip() or None,
    }
    return {
        "items": items,
        "items_by_field": {
            "skill": [item for item in items if str(item.get("field") or "").strip() == "skill"],
            "domain": [item for item in items if str(item.get("field") or "").strip() == "domain"],
            "role_family": [item for item in items if str(item.get("field") or "").strip() == "role_family"],
        },
        "pending_count": sum(1 for item in items if item["pending"]),
        "total_count": len(items),
        "approved_count": sum(1 for item in items if item["status"] == "approved_for_run_overlay"),
        "filtered_as_already_global_count": filtered_as_already_global_count,
        "triage_status": triage_status,
        "triage_summary": triage_summary,
        "field_lanes": [lane_summary[key] for key in lane_keys if key in lane_summary],
    }

def _build_markdown_quality_summary(run: PipelineRun) -> dict[str, Any]:
    payload = _load_run_cv_generation_debug_payload(run)
    if not isinstance(payload, dict):
        return {
            "attempted_total": 0,
            "review_required_total": 0,
            "blocking_total": 0,
            "review_reasons_sample": [],
            "blocking_reasons_sample": [],
        }
    records = [item for item in list(payload.get("cv_generation_debug_records") or []) if isinstance(item, dict)]
    attempted_statuses = {"accepted", "review_required", "pdf_failed", "validation_failed", "generation_failed", "persistence_failed"}
    attempted_records = [record for record in records if str(record.get("status") or "").strip() in attempted_statuses]
    review_required_records = [
        record for record in attempted_records
        if str(record.get("status") or "").strip() == "review_required"
        and str((record.get("error") or {}).get("stage") or "").strip() == "markdown_quality_review"
    ]
    blocking_records = [
        record for record in attempted_records
        if str(record.get("status") or "").strip() == "validation_failed"
        and any(
            str(item).strip()
            for item in list((record.get("validation_initial") or {}).get("markdown_quality_blocking_issues") or [])
        )
    ]
    review_reasons = [
        str((record.get("error") or {}).get("message") or "").strip()
        for record in review_required_records
        if str((record.get("error") or {}).get("message") or "").strip()
    ]
    blocking_reasons: list[str] = []
    for record in blocking_records:
        for issue in list((record.get("validation_initial") or {}).get("markdown_quality_blocking_issues") or []):
            message = str(issue or "").strip()
            if message:
                blocking_reasons.append(message)
    return {
        "attempted_total": len(attempted_records),
        "review_required_total": len(review_required_records),
        "blocking_total": len(blocking_records),
        "review_reasons_sample": review_reasons[:3],
        "blocking_reasons_sample": list(dict.fromkeys(blocking_reasons))[:3],
    }

def _results_export_rows_with_hitl_audit(run: PipelineRun) -> list[dict[str, Any]]:
    rows = _results_export_rows(run)
    if not rows:
        return rows
    payload = _load_run_cv_generation_debug_payload(run)
    if not isinstance(payload, dict):
        return rows
    actions = [item for item in list(payload.get("hitl_review_actions") or []) if isinstance(item, dict)]
    latest_action_by_review_item_id: dict[str, dict[str, Any]] = {}
    latest_action_by_job: dict[str, dict[str, Any]] = {}
    for action in actions:
        review_item_id = str(action.get("review_item_id") or "").strip()
        if review_item_id:
            latest_action_by_review_item_id[review_item_id] = action
        job_url = str(action.get("job_url") or "").strip()
        if job_url:
            latest_action_by_job[job_url] = action
    queue = _build_hitl_review_queue(run)
    review_item_by_id = {
        str(item.get("review_item_id") or "").strip(): item
        for item in list(queue.get("queue_items") or [])
        if isinstance(item, dict) and str(item.get("review_item_id") or "").strip()
    }
    review_item_by_job = {
        str(item.get("job_url") or "").strip(): item
        for item in list(queue.get("queue_items") or [])
        if isinstance(item, dict) and str(item.get("job_url") or "").strip()
    }
    debug_records_by_id = {
        str(item.get("review_item_id") or "").strip(): item
        for item in list(payload.get("debug_records") or payload.get("cv_generation_debug_records") or [])
        if isinstance(item, dict) and str(item.get("review_item_id") or "").strip()
    }
    debug_records_by_job = {
        str(item.get("job_url") or "").strip(): item
        for item in list(payload.get("debug_records") or payload.get("cv_generation_debug_records") or [])
        if isinstance(item, dict) and str(item.get("job_url") or "").strip()
    }
    enriched_rows: list[dict[str, Any]] = []
    for row in rows:
        row_copy = dict(row)
        job_url = str(row_copy.get("job_url") or "").strip()
        review_item_id = str(row_copy.get("review_item_id") or "").strip()
        review_item = review_item_by_id.get(review_item_id) if review_item_id else None
        if review_item is None:
            review_item = review_item_by_job.get(job_url)
        latest_action = latest_action_by_review_item_id.get(review_item_id) if review_item_id else None
        if latest_action is None and job_url:
            latest_action = latest_action_by_job.get(job_url)
        debug_record = debug_records_by_id.get(review_item_id) if review_item_id else None
        if debug_record is None and job_url:
            debug_record = debug_records_by_job.get(job_url)
        if review_item is not None:
            row_copy["hitl_review_required"] = True
            row_copy["hitl_review_reason"] = str(review_item.get("reason") or "").strip() or None
            row_copy["hitl_review_pending"] = bool(review_item.get("pending"))
            row_copy["generated_draft_present"] = bool(str((debug_record or {}).get("markdown_final") or "").strip())
            row_copy["accepted_cv_artifact_present"] = bool(row_copy.get("cv"))
            row_copy["hitl_review_category"] = (
                "markdown_quality"
                if "markdown quality" in str(review_item.get("reason") or "").strip().lower()
                else "general"
            )
        if latest_action is not None:
            row_copy["hitl_review_action"] = str(latest_action.get("action") or "").strip() or None
            row_copy["hitl_review_actor"] = str(latest_action.get("actor") or "").strip() or None
            row_copy["hitl_review_action_at"] = str(latest_action.get("created_at") or "").strip() or None
            row_copy["hitl_review_note"] = str(latest_action.get("note") or "").strip() or None
            row_copy["hitl_review_artifact_version_id"] = str(latest_action.get("artifact_version_id") or "").strip() or None
        enriched_rows.append(row_copy)
    return enriched_rows

def _persist_post_hitl_closure_artifact_reconciliation(
    *,
    run_id: str,
    run: PipelineRun,
    closure_payload: dict[str, Any],
    client: Any,
) -> None:
    summary = dict(closure_payload.get("summary") or {})
    accepted_total = int(summary.get("accepted_cv_total") or 0)
    pending_total = int(summary.get("pending_total") or 0)
    fresh_run = get_run(run_id, client=client) or run

    export_payload = _load_json_object(fresh_run.results_export_json)
    rows = list((export_payload or {}).get("results") or [])
    actions = [
        item
        for item in list(closure_payload.get("actions") or [])
        if isinstance(item, dict)
    ]
    approved_by_job_url: dict[str, str | None] = {}
    resolution_by_job_url: dict[str, tuple[str, str | None]] = {}
    for action in actions:
        action_name = str(action.get("action") or "").strip().lower()
        job_url = str(action.get("job_url") or "").strip()
        if not job_url:
            continue
        artifact_version_id = str(action.get("artifact_version_id") or "").strip() or None
        if action_name in {"approve", "approve_as_is"}:
            approved_by_job_url[job_url] = artifact_version_id
            resolution_by_job_url[job_url] = (
                "accepted",
                str(action.get("created_at") or "").strip() or None,
            )
        elif action_name == "reject":
            resolution_by_job_url[job_url] = (
                "rejected",
                str(action.get("created_at") or "").strip() or None,
            )

    if rows and resolution_by_job_url:
        reconciled_rows: list[dict[str, Any]] = []
        for row in rows:
            row_copy = dict(row)
            job_url = str(row_copy.get("job_url") or "").strip()
            if job_url in resolution_by_job_url and isinstance(row_copy.get("job_outcome"), dict):
                resolution, resolution_at = resolution_by_job_url[job_url]
                row_copy["job_outcome"] = resolve_job_outcome_fact(
                    dict(row_copy["job_outcome"]),
                    resolution=resolution,
                    occurred_at=resolution_at or datetime.datetime.now(datetime.timezone.utc),
                )
            if job_url in approved_by_job_url:
                cv_payload = row_copy.get("cv")
                if not isinstance(cv_payload, dict):
                    cv_payload = {}
                cv_payload = dict(cv_payload)
                cv_payload["status"] = "accepted"
                version_id = str(approved_by_job_url.get(job_url) or "").strip()
                if version_id:
                    cv_payload["version_id"] = version_id
                row_copy["cv"] = cv_payload
                row_copy["pipeline_status"] = "ranked_with_cv"
                row_copy["deterministic_outcome"] = "accepted"
                decision_chain = row_copy.get("decision_chain")
                if not isinstance(decision_chain, dict):
                    decision_chain = {}
                cv_generation_chain = decision_chain.get("cv_generation")
                if not isinstance(cv_generation_chain, dict):
                    cv_generation_chain = {}
                cv_generation_chain["status"] = "accepted"
                cv_generation_chain["attempted"] = True
                decision_chain["cv_generation"] = cv_generation_chain
                row_copy["decision_chain"] = decision_chain
            reconciled_rows.append(row_copy)
        payload = dict(export_payload or {})
        payload["run_id"] = run_id
        payload["results"] = reconciled_rows
        update_run_results_export_snapshot(
            run_id,
            _json.dumps(payload, ensure_ascii=False),
            client=client,
        )

    stage_payload = _load_stage_transition_artifacts_payload(fresh_run)
    if not stage_payload:
        return
    artifacts = stage_payload.get("artifacts")
    if not isinstance(artifacts, dict):
        return
    stages = artifacts.get("stages")
    if not isinstance(stages, dict):
        return
    cv_generation_stage = stages.get("cv_generation")
    if not isinstance(cv_generation_stage, dict):
        return

    output_counts = cv_generation_stage.get("output_counts")
    if isinstance(output_counts, dict):
        output_counts["accepted"] = accepted_total
        output_counts["review_required"] = pending_total
    stage_result = cv_generation_stage.get("stage_result")
    if isinstance(stage_result, dict):
        out = stage_result.get("output")
        if isinstance(out, dict):
            out["accepted"] = accepted_total
            out["review_required"] = pending_total

    update_run_stage_transition_artifacts(
        run_id,
        _json.dumps(stage_payload, ensure_ascii=False),
        client=client,
    )

def _load_run_cv_analysis_trace_payload(run: PipelineRun) -> dict[str, Any] | None:
    payload = _load_json_object(run.cv_generation_debug_json)
    trace_payload = payload.get("cv_analysis_trace") if isinstance(payload, dict) else None
    if isinstance(trace_payload, dict):
        return dict(trace_payload)
    return None


def _default_not_applicable_trace_payload(*, run: PipelineRun, trace_name: str) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "trace_schema_version": f"{trace_name}_run_v1",
        "trace_family": trace_name,
        "created_at": (run.finished_at or run.created_at).isoformat() if (run.finished_at or run.created_at) else None,
        "trace_status": "not_applicable",
        "trace_summary": {},
        "records": [],
    }


def _load_run_synonym_proposals_trace_payload(run: PipelineRun) -> dict[str, Any] | None:
    payload = _load_json_object(run.synonym_proposals_json)
    trace_payload = payload.get("synonym_proposals_trace") if isinstance(payload, dict) else None
    if isinstance(trace_payload, dict):
        return dict(trace_payload)
    return None

def _stable_sha256_json(payload: Any) -> str:
    canonical = _json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _canonical_cv_review_revision(
    *,
    review_item_id: Any,
    status: Any,
    cv_version_id: Any,
    candidate_profile_id: Any,
    candidate_profile_revision: Any,
    source_profile_fingerprint: Any,
    uncertainties: list[dict[str, Any]],
) -> str:
    return _stable_sha256_json(
        {
            "review_item_id": review_item_id,
            "status": status,
            "cv_version_id": cv_version_id,
            "candidate_profile_id": candidate_profile_id,
            "candidate_profile_revision": candidate_profile_revision,
            "source_profile_fingerprint": source_profile_fingerprint,
            "uncertainties": uncertainties,
        }
    )

def _synonym_observability_fingerprints(run: PipelineRun) -> dict[str, str | None]:
    effective_config = _load_run_effective_config_snapshot(run)
    runtime = dict(effective_config.get("skill_synonyms_runtime") or {})
    pre_run = dict(runtime.get("pre_run_overlay_skill_synonyms") or {})
    overlay_yaml = str(runtime.get("run_overlay_yaml") or "").strip()
    mapping_payload = _load_json_object(run.mapping_suggestions_json) or {}
    proposal_input_bundle = {
        "mapping_suggestions": list(mapping_payload.get("suggestions") or []),
        "global_synonyms": _global_synonyms_for_proposal_evaluation(run),
    }
    return {
        "pre_run_global_map_fingerprint": _stable_sha256_json(pre_run) if pre_run else None,
        "run_overlay_fingerprint": hashlib.sha256(overlay_yaml.encode("utf-8")).hexdigest() if overlay_yaml else None,
        "mapping_suggestions_fingerprint": _stable_sha256_json(mapping_payload) if mapping_payload else None,
        "proposal_input_bundle_fingerprint": _stable_sha256_json(proposal_input_bundle),
    }

def _build_synonym_proposal_decision_ledger(run: PipelineRun) -> list[dict[str, Any]]:
    def _decision_from_status(status: str) -> str:
        value = str(status or "").strip()
        if value in {"proposed_unreviewed", "in_review"}:
            return "pending"
        if value == "deferred":
            return "defer"
        if value == "rejected":
            return "reject"
        if value == "approved_for_run_overlay":
            return "approve"
        return value or "pending"

    def _decision_source_from_status_and_history(
        *,
        status: str,
        review_history: list[dict[str, Any]],
    ) -> str:
        status_value = str(status or "").strip()
        if status_value in {"proposed_unreviewed", "in_review"}:
            return "generated_for_review"
        if review_history:
            return "review_decision_applied"
        return "status_transitioned"

    def _source_display(value: str) -> str:
        mapping = {
            "generated_for_review": "Auto generated",
            "review_decision_applied": "Reviewed",
            "suppressed_as_already_global": "Suppressed (already global)",
            "status_transitioned": "Status transitioned",
        }
        return mapping.get(value, value.replace("_", " ").strip().title() or "—")

    def _reason_display(value: str) -> str:
        mapping = {
            "repeated_alias_mapping": "Seen repeatedly with same meaning",
            "already_global_exact_match": "Already exists in global synonyms",
            "insufficient_non_skill_support": "Insufficient non-skill evidence",
            "generated": "Generated from mapping suggestions",
        }
        return mapping.get(value, value.replace("_", " ").strip() or "—")

    def _decision_display(value: str) -> str:
        mapping = {
            "approve": "Approved",
            "reject": "Rejected",
            "defer": "Deferred",
            "pending": "Pending",
            "suppressed": "Suppressed",
        }
        return mapping.get(value, value.replace("_", " ").strip().title() or "Pending")

    def _recommendation_display(value: str) -> str:
        if not value or value == "—":
            return "—"
        mapping = {
            "approve": "Recommend Approve",
            "reject": "Recommend Reject",
            "defer": "Recommend Defer",
        }
        lowered = value.strip().lower()
        return mapping.get(lowered, f"Recommend {value.strip().title()}")

    payload = _load_run_synonym_proposals_payload(run) or {}
    proposals = [item for item in list(payload.get("proposals") or []) if isinstance(item, dict)]
    rows: list[dict[str, Any]] = []
    for proposal in proposals:
        status = str(proposal.get("proposal_status") or "").strip()
        review_history = [
            item for item in list(proposal.get("review_history") or [])
            if isinstance(item, dict)
        ]
        decision_source = _decision_source_from_status_and_history(
            status=status,
            review_history=review_history,
        )
        raw_reason = str((proposal.get("rationale") or {}).get("kind") or "generated")
        decision = _decision_from_status(status)
        recommendation = str(proposal.get("recommended_action") or "").strip() or "—"
        last_action_display = "—"
        if review_history:
            last = review_history[-1]
            action = str(last.get("action") or "").strip()
            actor = str(last.get("acted_by") or "").strip()
            acted_at = str(last.get("acted_at") or "").strip()
            acted_at_display = _format_compact_utc_timestamp(acted_at) if acted_at else None
            parts = [part for part in [action or None, (f"by {actor}" if actor else None), acted_at_display or None] if part]
            if parts:
                last_action_display = " ".join(parts)
        is_overridden = (
            recommendation != "—"
            and recommendation.lower() in {"approve", "reject", "defer"}
            and decision in {"approve", "reject", "defer"}
            and recommendation.lower() != decision
        )
        rows.append(
            {
                "alias": str(proposal.get("alias") or "").strip(),
                "canonical": str(proposal.get("canonical") or "").strip(),
                "decision_source": decision_source,
                "decision_source_display": _source_display(decision_source),
                "decision_reason": raw_reason,
                "decision_reason_display": _reason_display(raw_reason),
                "recommendation": recommendation,
                "recommendation_display": _recommendation_display(recommendation),
                "decision": decision,
                "decision_display": _decision_display(decision),
                "is_overridden": is_overridden,
                "last_action_display": last_action_display,
                "confidence": float(proposal.get("confidence") or 0.0),
                "conflict": bool((proposal.get("conflict_summary") or {}).get("has_conflict")),
            }
        )
    trace_payload = _load_run_synonym_proposals_trace_payload(run) or {}
    for example in list(trace_payload.get("suppression_examples") or []):
        if not isinstance(example, dict):
            continue
        rows.append(
            {
                "alias": str(example.get("alias") or "").strip(),
                "canonical": str(example.get("canonical") or "").strip(),
                "decision_source": "suppressed_as_already_global",
                "decision_source_display": _source_display("suppressed_as_already_global"),
                "decision_reason": "already_global_exact_match",
                "decision_reason_display": _reason_display("already_global_exact_match"),
                "recommendation": "—",
                "recommendation_display": "—",
                "decision": "suppressed",
                "decision_display": _decision_display("suppressed"),
                "is_overridden": False,
                "last_action_display": "—",
                "confidence": None,
                "conflict": False,
            }
        )
    rows.sort(key=lambda item: (str(item.get("decision_source")), str(item.get("alias"))))
    return rows

def _build_synonym_suppression_diff_payload(run: PipelineRun) -> dict[str, Any]:
    mapping_payload = _load_json_object(run.mapping_suggestions_json) or {}
    suggestions = [item for item in list(mapping_payload.get("suggestions") or []) if isinstance(item, dict)]
    trace_payload = _load_run_synonym_proposals_trace_payload(run) or {}
    trace_summary = dict(trace_payload.get("trace_summary") or {})
    suppressed_examples = [item for item in list(trace_payload.get("suppression_examples") or []) if isinstance(item, dict)]
    generated_payload = _load_run_synonym_proposals_payload(run) or {}
    generated_proposals = [item for item in list(generated_payload.get("proposals") or []) if isinstance(item, dict)]
    fps = _synonym_observability_fingerprints(run)
    suppressed_count_by_field = {
        str(field).strip(): int(count or 0)
        for field, count in dict(trace_summary.get("suppressed_count_by_field") or {}).items()
        if str(field).strip()
    }
    suppressed_pairs_total = int(sum(suppressed_count_by_field.values()))
    if suppressed_pairs_total <= 0:
        suppressed_pairs_total = int(
            trace_summary.get("suppressed_as_already_global_count") or len(suppressed_examples)
        )
    return {
        "run_id": run.run_id,
        "schema_version": "synonym_suppression_diff_v1",
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "suggested_pairs_total": len(suggestions),
        "suppressed_pairs_total": suppressed_pairs_total,
        "generated_pairs_total": int(trace_summary.get("generated_for_review_count") or len(generated_proposals)),
        "suppressed_pairs": suppressed_examples[:200],
        "generated_pairs": [
            {"alias": str(p.get("alias") or ""), "canonical": str(p.get("canonical") or "")}
            for p in generated_proposals[:200]
        ],
        "suppression_source": str(trace_summary.get("suppression_source") or "none"),
        **fps,
    }


def _artifact_applicability_state(run: PipelineRun, filename: str, included_files: set[str]) -> str:
    if filename in included_files:
        return "present"
    spec = _control_plane_bundle_artifact_spec_map().get(filename)
    if spec is None:
        return "missing"
    if spec.state_kind == "stage_slice":
        stage_id = str(spec.stage_id or "").strip()
        if _run_has_stage_artifact(run, stage_id):
            return "missing"
        return "not_applicable" if not _run_has_reached_stage(run, stage_id) else "missing"
    if spec.state_kind == "mapping_suggestions":
        return (
            "missing"
            if _run_has_reached_stage(run, "enrich") and _run_has_stage_artifact(run, "enrich")
            else "not_applicable"
        )
    if spec.state_kind == "synonym_proposals":
        return "missing" if _run_has_reached_stage(run, "enrich") else "not_applicable"
    if spec.state_kind == "synonym_trace":
        if not _run_has_reached_stage(run, "enrich"):
            return "not_applicable"
        trace_payload = _load_run_synonym_proposals_trace_payload(run)
        if isinstance(trace_payload, dict) and str(trace_payload.get("trace_status") or "").strip():
            trace_status = str(trace_payload.get("trace_status") or "").strip()
            if trace_status == "not_applicable":
                return "not_applicable"
            return "degraded" if trace_status == "degraded" else "present"
        return "missing"
    if spec.state_kind == "approved_overlay":
        payload = _load_run_synonym_proposals_payload(run)
        if not isinstance(payload, dict):
            return "not_applicable"
        proposals = [item for item in list(payload.get("proposals") or []) if isinstance(item, dict)]
        overlay_synonyms, _proposal_ids = _approved_synonym_overlay_payload(proposals)
        return "missing" if overlay_synonyms else "not_applicable"
    if spec.state_kind == "overlay_used":
        overlay_info = _extract_run_synonym_overlay_info(run)
        return "missing" if str(overlay_info.get("run_overlay_yaml") or "").strip() else "not_applicable"
    if spec.state_kind == "results":
        return "missing" if run.status == RunStatus.SUCCEEDED else "not_applicable"
    if spec.state_kind == "hitl_review":
        return "missing" if run.status == RunStatus.SUCCEEDED and bool(run.cv_generation_debug_json) else "not_applicable"
    if spec.state_kind == "settings_used":
        return "missing" if run.status == RunStatus.SUCCEEDED else "not_applicable"
    if spec.state_kind == "cv_debug":
        return "missing" if run.status == RunStatus.SUCCEEDED else "not_applicable"
    if spec.state_kind == "review_required":
        if run.status != RunStatus.SUCCEEDED:
            return "not_applicable"
        return "present" if isinstance(_build_cv_generation_review_required_payload(run), dict) else "not_applicable"
    if spec.state_kind == "trace":
        stage_id = str(spec.stage_id or "").strip()
        trace_payload = (
            _load_run_cv_analysis_trace_payload(run)
            if stage_id == "cv_analysis"
            else _load_run_cv_generation_trace_payload(run)
        )
        if isinstance(trace_payload, dict) and str(trace_payload.get("trace_status") or "").strip():
            trace_status = str(trace_payload.get("trace_status") or "").strip()
            if trace_status == "not_applicable":
                return "not_applicable"
            return "degraded" if trace_status == "degraded" else "present"
        return "missing" if _run_has_reached_stage(run, stage_id) else "not_applicable"
    if spec.state_kind == "stage_artifacts":
        return "missing" if run.status != RunStatus.QUEUED else "not_applicable"
    return "missing"


def _build_run_artifact_bundle_manifest(run: PipelineRun, files: list[RunArtifactFile]) -> dict[str, Any]:
    included_files = [artifact.filename for artifact in files]
    included_file_set = set(included_files)
    file_fingerprints = {
        artifact.filename: f"sha256:{hashlib.sha256(artifact.content.encode('utf-8')).hexdigest()}"
        for artifact in files
    }
    result_rows: list[dict[str, object]] = []
    results_file = next((artifact for artifact in files if artifact.filename == "results.json"), None)
    if results_file is not None:
        try:
            results_payload = _json.loads(results_file.content)
        except (TypeError, ValueError):
            results_payload = None
        if isinstance(results_payload, dict) and isinstance(results_payload.get("results"), list):
            result_rows = [dict(row) for row in results_payload["results"] if isinstance(row, dict)]
    artifact_states = {
        filename: _artifact_applicability_state(run, filename, included_file_set)
        for filename in BUNDLE_ARTIFACT_FILENAMES
    }
    missing_files = [filename for filename, state in artifact_states.items() if state == "missing"]
    return {
        "run_id": run.run_id,
        "status": run.status.value,
        "run_mode": run.run_mode,
        "run_mode_label": run_mode_label(run.run_mode),
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "bundle_schema_version": "run_artifact_bundle_v7",
        "included_files": included_files,
        "missing_files": missing_files,
        "artifact_states": artifact_states,
        "file_fingerprints": file_fingerprints,
        "job_outcome_counts": count_job_outcomes(result_rows, run_id=run.run_id),
    }


def _build_run_export_links(run: PipelineRun) -> list[dict[str, str]]:
    artifact_files = _build_available_run_artifact_files(run)
    links: list[dict[str, str]] = []
    links.append(
        {
            "label": "Download Global Synonyms YAML",
            "href": "/admin/synonyms/global.yaml",
            "helper_text": "Canonical global skill synonym map used as baseline across runs.",
        }
    )
    links.append(
        {
            "label": "Download Global Domain Aliases YAML",
            "href": "/admin/synonyms/global-domain.yaml",
            "helper_text": "Canonical global domain alias map used as baseline across runs.",
        }
    )
    links.append(
        {
            "label": "Download Global Role Family Aliases YAML",
            "href": "/admin/synonyms/global-role-family.yaml",
            "helper_text": "Canonical global role family alias map used as baseline across runs.",
        }
    )
    if artifact_files:
        links.append(
            {
                "label": "Download debug bundle",
                "href": f"/admin/runs/{run.run_id}/artifacts.zip",
                "helper_text": "Checksummed run evidence for troubleshooting and reproduction.",
            }
        )
    for artifact in artifact_files:
        if not artifact.show_in_exports:
            continue
        helper_text = ""
        if artifact.filename == "approved-synonym-proposals.yaml":
            helper_text = "Run-approved delta only; does not replace the global map."
        elif artifact.filename == "synonym-overlay-used.yaml":
            helper_text = "Run overlay delta only; effective map includes base synonyms plus this delta."
        links.append({"label": artifact.label, "href": artifact.href, "helper_text": helper_text})
    return links


def _can_upload_synonym_overlay(run: PipelineRun) -> bool:
    return (
        run.run_mode == "manual_staged"
        and run.status == RunStatus.AWAITING_CONTINUE
        and str(run.next_stage or "").strip() == "rule_filter"
        and str(run.last_completed_stage or "").strip() == "enrich"
    )


def _load_run_effective_config_snapshot(
    run: PipelineRun,
    *,
    fallback_to_runtime_config: bool = True,
) -> dict[str, Any]:
    if run.effective_settings_json:
        payload = decode_json_object_or_none(run.effective_settings_json)
        if payload is not None:
            resolved = apply_synonym_management_defaults(payload)
            cv_analysis = dict(resolved.get("cv_analysis") or {})
            cv_analysis.setdefault("experience_evidence_mode", "full")
            resolved["cv_analysis"] = cv_analysis
            return resolved
    if fallback_to_runtime_config:
        try:
            resolved = apply_synonym_management_defaults(load_config(run.config_path))
            cv_analysis = dict(resolved.get("cv_analysis") or {})
            cv_analysis.setdefault("experience_evidence_mode", "full")
            resolved["cv_analysis"] = cv_analysis
            return resolved
        except (FileNotFoundError, ValueError):
            return {}
    return {}


def _extract_run_synonym_overlay_info(run: PipelineRun) -> dict[str, Any]:
    if not run.effective_settings_json:
        return {"has_run_overlay": False}
    payload = decode_json_object_or_none(run.effective_settings_json)
    if payload is None:
        return {"has_run_overlay": False}
    runtime = payload.get("skill_synonyms_runtime")
    if not isinstance(runtime, dict):
        return {"has_run_overlay": False}
    section_counts = dict(runtime.get("run_overlay_section_counts") or {})
    normalized_section_counts = {
        "skill_synonyms": int(section_counts.get("skill_synonyms") or 0),
        "domain_alias_map": int(section_counts.get("domain_alias_map") or 0),
        "role_family_alias_map": int(section_counts.get("role_family_alias_map") or 0),
        "domain_neighbors": int(section_counts.get("domain_neighbors") or 0),
        "role_family_neighbors": int(section_counts.get("role_family_neighbors") or 0),
    }
    source = str(runtime.get("run_overlay_source") or "").strip().lower()
    source_labels = {
        "trigger_upload": "Trigger Upload",
        "staged_override": "Staged Override",
        "upload": "Staged Override",
        "proposal_review": "Proposal Review",
        "proposal_review_apply": "Proposal Review Apply",
    }
    snapshot_yaml = ""
    snapshot_label = ""
    run_overlay_yaml = str(runtime.get("run_overlay_yaml") or "")
    if run_overlay_yaml.strip():
        snapshot_yaml = run_overlay_yaml
        snapshot_label = source_labels.get(source, "Run Overlay") if source else "Run Overlay"
    else:
        base_policy_path = str(runtime.get("base_policy_path") or "").strip()
        candidate_paths = []
        if base_policy_path:
            raw_path = Path(base_policy_path)
            candidate_paths.append(raw_path)
            if not raw_path.is_absolute():
                candidate_paths.append(Path.cwd() / raw_path)
        for candidate in candidate_paths:
            try:
                if candidate.is_file():
                    snapshot_yaml = candidate.read_text(encoding="utf-8")
                    snapshot_label = "Default Config"
                    break
            except OSError:
                continue
    return {
        "has_run_overlay": bool(runtime.get("has_run_overlay")),
        "source": source,
        "source_label": source_labels.get(source, "Run Overlay") if source else "",
        "filename": str(runtime.get("run_overlay_filename") or ""),
        "entry_count": int(runtime.get("run_overlay_entry_count") or 0),
        "uploaded_at": str(runtime.get("run_overlay_uploaded_at") or ""),
        "uploaded_at_display": _format_compact_utc_timestamp(runtime.get("run_overlay_uploaded_at")),
        "effective_entry_count": int(runtime.get("entry_count") or 0),
        "section_counts": normalized_section_counts,
        "has_default_overlay": bool(runtime.get("has_overlay")),
        "snapshot_yaml": snapshot_yaml,
        "snapshot_label": snapshot_label,
        "run_overlay_yaml": run_overlay_yaml,
    }

def _global_synonyms_for_proposal_evaluation(run: PipelineRun) -> dict[str, str]:
    effective_config = _load_run_effective_config_snapshot(run, fallback_to_runtime_config=False)
    runtime = dict(effective_config.get("skill_synonyms_runtime") or {})
    pre_run_global_synonyms = dict(runtime.get("pre_run_overlay_skill_synonyms") or {})
    source_map = pre_run_global_synonyms if pre_run_global_synonyms else dict(effective_config.get("skill_synonyms") or {})
    return {
        str(alias).strip().lower(): str(canonical).strip().lower()
        for alias, canonical in source_map.items()
        if str(alias).strip() and str(canonical).strip()
    }

def _can_regenerate_synonym_proposals(run: PipelineRun) -> bool:
    return (
        run.run_mode == "manual_staged"
        and run.status == RunStatus.AWAITING_CONTINUE
        and str(run.last_completed_stage or "").strip() == "enrich"
        and str(run.next_stage or "").strip() == "rule_filter"
        and bool(run.mapping_suggestions_json)
    )

def _validate_overlay_scope(overlay_payload: dict[str, Any], scope: str) -> None:
    normalized_scope = str(scope or "combined").strip().lower() or "combined"
    if normalized_scope not in {"combined", "skill", "domain", "role_family"}:
        raise HTTPException(status_code=422, detail=f"Unknown overlay upload scope: {normalized_scope!r}")
    if normalized_scope == "combined":
        return

    section_keys = {
        "skill_synonyms",
        "domain_alias_map",
        "role_family_alias_map",
        "domain_neighbors",
        "role_family_neighbors",
    }
    present_sections = {
        key
        for key in section_keys
        if isinstance((overlay_payload or {}).get(key), dict) and bool((overlay_payload or {}).get(key))
    }
    allowed_by_scope = {
        "skill": {"skill_synonyms"},
        "domain": {"domain_alias_map", "domain_neighbors"},
        "role_family": {"role_family_alias_map", "role_family_neighbors"},
    }
    allowed_sections = allowed_by_scope[normalized_scope]
    invalid_sections = sorted(section for section in present_sections if section not in allowed_sections)
    if invalid_sections:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Overlay scope '{normalized_scope}' allows sections {sorted(allowed_sections)}; "
                f"found disallowed sections {invalid_sections}"
            ),
        )

def _synonym_management_mode(run: PipelineRun) -> dict[str, bool]:
    config = _load_run_effective_config_snapshot(run, fallback_to_runtime_config=False)
    return resolve_synonym_management_mode(config)

def _synonym_review_section_state(
    *,
    queue: dict[str, Any],
    decision_ledger: list[dict[str, Any]],
    can_regenerate: bool,
) -> str:
    pending_count = int((queue or {}).get("pending_count") or 0)
    total_count = int((queue or {}).get("total_count") or 0)
    approved_count = int((queue or {}).get("approved_count") or 0)
    has_ledger = bool(decision_ledger)
    if pending_count > 0:
        return "decision_active"
    if approved_count > 0 or bool(can_regenerate) or has_ledger:
        return "decision_active"
    if total_count > 0:
        return "summary"
    return "hidden"

def _find_synonym_proposal_index(payload: dict[str, Any], proposal_id: str) -> int | None:
    target = str(proposal_id or "").strip()
    if not target:
        return None
    proposals = list(payload.get("proposals") or [])
    for idx, proposal in enumerate(proposals):
        if not isinstance(proposal, dict):
            continue
        if str(proposal.get("proposal_id") or "").strip() == target:
            return idx
    return None


def _aggregate_mapping_suggestion_payloads(runs: list[PipelineRun]) -> dict[str, Any]:
    grouped: dict[str, dict[str, Any]] = {}
    for run in runs:
        raw_payload = run.mapping_suggestions_json
        if not raw_payload:
            continue
        payload = decode_json_object_or_none(raw_payload)
        if not payload:
            continue
        for suggestion in list(payload.get("suggestions") or []):
            if not isinstance(suggestion, dict):
                continue
            alias = str(suggestion.get("alias") or "").strip().lower()
            canonical = str(suggestion.get("canonical") or "").strip().lower()
            if not alias or not canonical:
                continue
            bucket = grouped.setdefault(
                alias,
                {
                    "alias": alias,
                    "canonical": canonical,
                    "occurrences": 0,
                    "confidence_sum": 0.0,
                    "must_have_skills": set(),
                    "run_ids": set(),
                    "conflicting_canonicals": set(),
                },
            )
            bucket["occurrences"] += 1
            bucket["confidence_sum"] += float(suggestion.get("confidence") or 0.0)
            bucket["run_ids"].add(run.run_id)
            must_have_skill = str(suggestion.get("must_have_skill") or "").strip()
            if must_have_skill:
                bucket["must_have_skills"].add(must_have_skill)
            if canonical != bucket["canonical"]:
                bucket["conflicting_canonicals"].add(canonical)
    suggestions: list[dict[str, Any]] = []
    for bucket in grouped.values():
        occurrences = int(bucket["occurrences"])
        suggestions.append(
            {
                "alias": bucket["alias"],
                "canonical": bucket["canonical"],
                "occurrences": occurrences,
                "avg_confidence": (bucket["confidence_sum"] / occurrences) if occurrences else 0.0,
                "must_have_skills": sorted(bucket["must_have_skills"]),
                "run_ids": sorted(bucket["run_ids"]),
                "conflicting_canonicals": sorted(bucket["conflicting_canonicals"]),
            }
        )
    suggestions.sort(key=lambda item: (-int(item["occurrences"]), str(item["alias"])))
    return {
        "mapping_suggestions_schema_version": MAPPING_SUGGESTIONS_AGGREGATE_SCHEMA_VERSION,
        "suggestions": suggestions,
    }


def _load_run_synonym_proposals_payload(run: PipelineRun) -> dict[str, Any] | None:
    raw_payload = run.synonym_proposals_json
    if not raw_payload:
        return None
    return decode_json_object_or_none(raw_payload)


def _aggregate_synonym_proposal_payloads(runs: list[PipelineRun]) -> dict[str, Any]:
    proposals: list[dict[str, Any]] = []
    for run in runs:
        payload = _load_run_synonym_proposals_payload(run)
        if not payload:
            continue
        for proposal in list(payload.get("proposals") or []):
            if not isinstance(proposal, dict):
                continue
            row = dict(proposal)
            row["run_id"] = str(row.get("run_id") or run.run_id)
            proposals.append(row)
    proposals.sort(
        key=lambda item: (
            str(item.get("proposal_status") or ""),
            -float(item.get("confidence") or 0.0),
            str(item.get("alias") or ""),
        )
    )
    return {
        "synonym_proposals_schema_version": SYNONYM_PROPOSALS_QUEUE_SCHEMA_VERSION,
        "proposals": proposals,
    }


def _find_run_and_synonym_proposal(
    runs: list[PipelineRun],
    proposal_id: str,
) -> tuple[PipelineRun, dict[str, Any], dict[str, Any], int] | None:
    normalized_id = str(proposal_id or "").strip()
    if not normalized_id:
        return None
    for run in runs:
        payload = _load_run_synonym_proposals_payload(run)
        if not payload:
            continue
        proposals = list(payload.get("proposals") or [])
        for idx, proposal in enumerate(proposals):
            if not isinstance(proposal, dict):
                continue
            if str(proposal.get("proposal_id") or "").strip() == normalized_id:
                return run, payload, proposal, idx
    return None


def _approved_synonym_overlay_payload(proposals: list[dict[str, Any]]) -> tuple[dict[str, str], list[str]]:
    overlay: dict[str, str] = {}
    proposal_ids: list[str] = []
    for proposal in proposals:
        if str(proposal.get("proposal_status") or "") != "approved_for_run_overlay":
            continue
        alias = str(proposal.get("alias") or "").strip().lower()
        canonical = str(proposal.get("canonical") or "").strip().lower()
        if not alias or not canonical:
            continue
        overlay[alias] = canonical
        proposal_id = str(proposal.get("proposal_id") or "").strip()
        if proposal_id:
            proposal_ids.append(proposal_id)
    return overlay, sorted(set(proposal_ids))


def _build_synonym_overlay_yaml(overlay: dict[str, str]) -> str:
    if not overlay:
        return ""
    lines = ["skill_synonyms:"]
    for alias, canonical in sorted(overlay.items()):
        lines.append(f"  {alias}: {canonical}")
    return "\n".join(lines) + "\n"


def _build_run_approved_synonym_overlay_yaml(run: PipelineRun) -> str | None:
    payload = _load_run_synonym_proposals_payload(run)
    if not isinstance(payload, dict):
        return None
    proposals = [item for item in list(payload.get("proposals") or []) if isinstance(item, dict)]
    overlay_synonyms, _proposal_ids = _approved_synonym_overlay_payload(proposals)
    if not overlay_synonyms:
        return None
    return _build_synonym_overlay_yaml(overlay_synonyms)


def _triage_synonym_proposal_recommendation(
    proposal: dict[str, Any],
    *,
    now_iso: str,
    runtime: dict[str, Any],
) -> dict[str, Any]:
    provider = str(runtime.get("provider") or "fitcv_builtin").strip().lower()
    model = str(runtime.get("model") or "synonym_triage_v1").strip() or "synonym_triage_v1"
    base_url = str(runtime.get("base_url") or "").strip() or None
    wire_api = str(runtime.get("wire_api") or "builtin").strip() or "builtin"
    if provider not in {"fitcv_builtin", "builtin"}:
        api_key = str(runtime.get("api_key") or "").strip()
        if not api_key:
            raise RuntimeError("missing_provider_api_key")
        provider_result = _call_synonym_triage_provider(
            proposal=proposal,
            runtime=runtime,
            now_iso=now_iso,
        )
        return {
            "recommended_action": str(provider_result.get("recommended_action") or "defer").strip(),
            "recommendation_confidence": round(float(provider_result.get("recommendation_confidence") or 0.5), 3),
            "recommendation_rationale": str(provider_result.get("recommendation_rationale") or "Provider triage response").strip(),
            "recommendation_risk_flags": [
                str(flag).strip()
                for flag in list(provider_result.get("recommendation_risk_flags") or [])
                if str(flag).strip()
            ],
            "recommendation_runtime": {
                "provider": provider,
                "model": model,
                "base_url": base_url,
                "wire_api": wire_api,
                "triage_at": now_iso,
                "triage_version": "synonym_triage_v1",
                "llm_runtime_evidence": dict(provider_result.get("llm_runtime_evidence") or {}),
            },
        }

    return build_builtin_synonym_triage_recommendation(proposal, now_iso=now_iso)


def _call_synonym_triage_provider(
    *,
    proposal: dict[str, Any],
    runtime: dict[str, Any],
    now_iso: str,
) -> dict[str, Any]:
    proposal_view = build_synonym_triage_input(proposal)
    prompt_id = load_prompt_task_registry()["synonym_triage_recommendation"]["prompt_id"]
    rendered = render_prompt(
        prompt_id,
        {
            "proposal_json": _json.dumps(proposal_view, ensure_ascii=False),
        },
        replacement_text=get_prompt_replacement(
            "synonym_triage_recommendation"
        ),
    )
    route_values = {
        "provider": str(runtime.get("provider") or "").strip().lower(),
        "base_url": str(runtime.get("base_url") or "").strip(),
        "wire_api": str(runtime.get("wire_api") or "").strip().lower(),
        "model": str(runtime.get("model") or "").strip(),
        "timeout_seconds": runtime.get("timeout_seconds"),
    }
    missing_route_values = [
        key for key, value in route_values.items() if value in {None, ""}
    ]
    if missing_route_values:
        raise ValueError(
            "synonym triage runtime missing canonical fields: "
            + ", ".join(missing_route_values)
        )
    route = LlmRouting(
        provider=str(route_values["provider"]),
        base_url=str(route_values["base_url"]),
        wire_api=str(route_values["wire_api"]),
        model=str(route_values["model"]),
        timeout_seconds=float(route_values["timeout_seconds"]),
        temperature=float(runtime.get("temperature") or 0),
        model_record_id=str(runtime.get("model_record_id") or "").strip() or None,
        configuration_revision=int(runtime.get("configuration_revision") or 0) or None,
    )

    def _parse(response: LlmAdapterResponse) -> dict[str, Any]:
        parsed = _json.loads(response.raw_text)
        if not isinstance(parsed, dict):
            raise ValueError("invalid_provider_json_shape")
        return parsed

    def _validate(parsed: dict[str, Any]) -> LlmValidationResult:
        errors: list[str] = []
        action = str(parsed.get("recommended_action") or "").strip()
        if action not in {"approve", "defer", "reject"}:
            errors.append("invalid_provider_action")
        try:
            confidence = float(parsed.get("recommendation_confidence"))
        except (TypeError, ValueError):
            errors.append("invalid_provider_confidence")
        else:
            if not 0.0 <= confidence <= 1.0:
                errors.append("invalid_provider_confidence")
        return LlmValidationResult(valid=not errors, errors=errors, details={})

    result = execute_llm_task(
        LlmTaskRequest(
            routing_part="synonym_triage_recommendation",
            prompt=rendered.text,
            response_mode="json_object",
        ),
        parser=_parse,
        validator=_validate,
        resolved_route=route,
    )
    if result.status != "succeeded" or not isinstance(result.parsed_value, dict):
        raise RuntimeError(result.failure.message if result.failure else "synonym_triage_runtime_failed")
    parsed = result.parsed_value
    return {
        "recommended_action": str(parsed.get("recommended_action") or "").strip(),
        "recommendation_confidence": float(parsed.get("recommendation_confidence")),
        "recommendation_rationale": str(parsed.get("recommendation_rationale") or "").strip() or "Provider recommendation",
        "recommendation_risk_flags": [
            str(flag).strip()
            for flag in list(parsed.get("recommendation_risk_flags") or [])
            if str(flag).strip()
        ],
        "llm_runtime_evidence": project_llm_runtime_evidence(result),
        "prompt_provenance": {
            "prompt_id": rendered.prompt_id,
            "prompt_version": rendered.version,
            "template_path": str(rendered.template_path),
            "customized": rendered.customized,
            "replacement_sha256": rendered.replacement_sha256,
            "replacement_char_count": rendered.replacement_char_count,
        },
    }


def _resolve_live_runtime_expectation(
    part_name: str,
    *,
    default_model: str,
    default_wire_api: str,
) -> dict[str, Any]:
    if str(os.environ.get("FITCV_LOCAL_MODE") or "").strip().lower() in {"1", "true", "yes", "on"}:
        configuration = build_packaged_llm_configuration_snapshot()
        route = dict((configuration.get("tasks") or {}).get(part_name) or {})
        if route:
            provider = str(route.get("provider") or "").strip().lower()
            return {
                **route,
                "configuration_revision": configuration.get("revision"),
                "source": "llm_configuration",
                **build_runtime_routing_snapshot(
                    provider=provider,
                    model=route.get("model"),
                    base_url=route.get("base_url"),
                    wire_api=route.get("wire_api"),
                    api_key=resolve_openai_compatible_api_key(provider),
                    default_provider="fitcv_builtin",
                    default_model=default_model,
                    default_wire_api=default_wire_api,
                ),
            }
    try:
        expected = dict(resolve_cv_generation_runtime_expectation(part_name=part_name))
    except Exception:
        return {}
    snapshot = build_runtime_routing_snapshot(
        provider=str(expected.get("provider") or "").strip(),
        model=str(expected.get("model") or "").strip(),
        base_url=str(expected.get("base_url") or "").strip(),
        wire_api=str(expected.get("wire_api") or "").strip(),
        api_key=resolve_openai_compatible_api_key(),
        default_provider="fitcv_builtin",
        default_model=default_model,
        default_wire_api=default_wire_api,
    )
    return {**expected, **snapshot}

def _resolve_synonym_triage_runtime(run: PipelineRun) -> dict[str, Any]:
    api_key = resolve_openai_compatible_api_key()
    expected: dict[str, Any] = {}
    effective_settings = _load_json_object(run.effective_settings_json)
    if isinstance(effective_settings, dict):
        runtime_inputs = dict(effective_settings.get("runtime_inputs") or {})
        llm_snapshot = dict(runtime_inputs.get("llm_configuration_snapshot") or {})
        expected = dict(
            (llm_snapshot.get("tasks") or {}).get("synonym_triage_recommendation") or {}
        )
        if expected:
            expected["configuration_revision"] = llm_snapshot.get("revision")
        else:
            expected = dict(runtime_inputs.get("synonym_triage_runtime_expectation") or {})
    if not expected:
        expected = _resolve_live_runtime_expectation(
            "synonym_triage_recommendation",
            default_model="synonym_triage_v1",
            default_wire_api="builtin",
        )
    snapshot = {
        **expected,
        **build_runtime_routing_snapshot(
            provider=expected.get("provider"),
            model=expected.get("model"),
            base_url=expected.get("base_url"),
            wire_api=expected.get("wire_api"),
            api_key=api_key,
            default_provider="fitcv_builtin",
            default_model="synonym_triage_v1",
            default_wire_api="builtin",
        ),
    }
    return {
        **snapshot,
        "api_key": api_key,
    }

def _synonym_triage_fingerprint(
    proposal: dict[str, Any],
    *,
    runtime: dict[str, Any],
) -> str:
    return build_synonym_triage_fingerprint(
        proposal=proposal,
        runtime=runtime,
    )


def _render_yaml_top_level_mapping(*, key: str, mappings: dict[str, str]) -> list[str]:
    return render_yaml_top_level_mapping(key=key, mappings=mappings)

def _replace_yaml_top_level_mapping_block(
    *,
    raw_yaml: str,
    key: str,
    mappings: dict[str, str],
) -> str:
    return replace_yaml_top_level_mapping_block(
        raw_yaml=raw_yaml,
        key=key,
        mappings=mappings,
    )


def _load_global_skill_synonyms_map() -> dict[str, str]:
    return load_global_synonym_map("skill")


def _persist_global_skill_synonyms_map(mappings: dict[str, str]) -> None:
    persist_global_synonym_map("skill", mappings)

def _load_global_domain_alias_map() -> dict[str, str]:
    return load_global_synonym_map("domain")

def _persist_global_domain_alias_map(mappings: dict[str, str]) -> None:
    persist_global_synonym_map("domain", mappings)

def _load_global_role_family_alias_map() -> dict[str, str]:
    return load_global_synonym_map("role_family")

def _persist_global_role_family_alias_map(mappings: dict[str, str]) -> None:
    persist_global_synonym_map("role_family", mappings)


def _canonical_variants_for_compare(value: str) -> set[str]:
    normalized = " ".join(str(value or "").strip().lower().split())
    if not normalized:
        return set()
    variants: set[str] = {normalized}
    if normalized.endswith(")") and "(" in normalized:
        head, tail = normalized.rsplit("(", 1)
        head = " ".join(head.strip().split())
        paren = " ".join(tail[:-1].strip().split())
        if head:
            variants.add(head)
        if paren:
            variants.add(paren)
        if head and paren:
            acronym = "".join(part[0] for part in head.split() if part and part[0].isalnum())
            if acronym and paren == acronym:
                variants.add(acronym)
    return {item for item in variants if item}

def _canonicals_equivalent_for_promotion(current: str, proposed: str) -> bool:
    current_variants = _canonical_variants_for_compare(current)
    proposed_variants = _canonical_variants_for_compare(proposed)
    if not current_variants or not proposed_variants:
        return False
    return bool(current_variants & proposed_variants)

def _build_promote_global_preview(
    *,
    run: PipelineRun,
    payload: dict[str, Any],
    selected_proposal_ids: list[str],
) -> dict[str, Any]:
    global_maps = {
        "skill": _load_global_skill_synonyms_map(),
        "domain": _load_global_domain_alias_map(),
        "role_family": _load_global_role_family_alias_map(),
    }
    proposal_by_id: dict[str, dict[str, Any]] = {}
    for proposal in list(payload.get("proposals") or []):
        if not isinstance(proposal, dict):
            continue
        proposal_id = str(proposal.get("proposal_id") or "").strip()
        if proposal_id:
            proposal_by_id[proposal_id] = proposal
    selected: list[dict[str, Any]] = []
    for proposal_id in selected_proposal_ids:
        proposal = proposal_by_id.get(proposal_id)
        if proposal is None:
            selected.append(
                {
                    "proposal_id": proposal_id,
                    "field": "",
                    "alias": "",
                    "canonical": "",
                    "status": "missing",
                    "diff_type": "skip",
                    "reason": "proposal_not_found",
                }
            )
            continue
        status = str(proposal.get("proposal_status") or "").strip() or "proposed_unreviewed"
        field = str(proposal.get("field") or "skill").strip().lower() or "skill"
        alias = str(proposal.get("alias") or "").strip().lower()
        canonical = str(proposal.get("canonical") or "").strip().lower()
        selected.append(
            {
                "proposal_id": proposal_id,
                "field": field,
                "alias": alias,
                "canonical": canonical,
                "status": status,
            }
        )
    duplicate_alias_keys: set[tuple[str, str]] = set()
    alias_counts: dict[tuple[str, str], set[str]] = {}
    for row in selected:
        field = str(row.get("field") or "").strip()
        alias = str(row.get("alias") or "").strip()
        canonical = str(row.get("canonical") or "").strip()
        if not field or not alias or not canonical:
            continue
        alias_counts.setdefault((field, alias), set()).add(canonical)
    for key, canonicals in alias_counts.items():
        if len(canonicals) > 1:
            duplicate_alias_keys.add(key)

    counts = {
        "add": 0,
        "update": 0,
        "conflict": 0,
        "skip": 0,
        "new_aliases": 0,
        "unchanged_aliases": 0,
        "overridden_aliases": 0,
    }
    def _fresh_counts() -> dict[str, int]:
        return {
            "add": 0,
            "update": 0,
            "conflict": 0,
            "skip": 0,
            "new_aliases": 0,
            "unchanged_aliases": 0,
            "overridden_aliases": 0,
        }
    counts_by_field: dict[str, dict[str, int]] = {}
    for row in selected:
        status = str(row.get("status") or "").strip()
        field = str(row.get("field") or "").strip() or "skill"
        alias = str(row.get("alias") or "").strip()
        canonical = str(row.get("canonical") or "").strip()
        bucket = counts_by_field.setdefault(field, _fresh_counts())
        if status != "approved_for_run_overlay":
            row["diff_type"] = "skip"
            row["reason"] = "not_approved_for_run_overlay"
            counts["skip"] += 1
            bucket["skip"] += 1
            continue
        if not alias or not canonical:
            row["diff_type"] = "skip"
            row["reason"] = "empty_alias_or_canonical"
            counts["skip"] += 1
            bucket["skip"] += 1
            continue
        if field not in global_maps:
            row["diff_type"] = "skip"
            row["reason"] = "unknown_field"
            counts["skip"] += 1
            bucket["skip"] += 1
            continue
        if (field, alias) in duplicate_alias_keys:
            row["diff_type"] = "conflict"
            row["reason"] = "duplicate_alias_with_multiple_canonicals"
            counts["conflict"] += 1
            bucket["conflict"] += 1
            continue
        current = str(global_maps[field].get(alias) or "").strip().lower()
        if not current:
            row["diff_type"] = "add"
            row["reason"] = "new_alias"
            counts["add"] += 1
            counts["new_aliases"] += 1
            bucket["add"] += 1
            bucket["new_aliases"] += 1
        elif _canonicals_equivalent_for_promotion(current, canonical):
            row["diff_type"] = "skip"
            row["reason"] = "already_present"
            counts["skip"] += 1
            counts["unchanged_aliases"] += 1
            bucket["skip"] += 1
            bucket["unchanged_aliases"] += 1
        else:
            row["diff_type"] = "update"
            row["reason"] = "canonical_change"
            row["current_global_canonical"] = current
            counts["update"] += 1
            counts["overridden_aliases"] += 1
            bucket["update"] += 1
            bucket["overridden_aliases"] += 1

    for field, global_map in global_maps.items():
        candidate = dict(global_map)
        candidate_rows = [
            row
            for row in selected
            if str(row.get("field") or "").strip() == field
            and str(row.get("diff_type") or "").strip() in {"add", "update"}
        ]
        for row in candidate_rows:
            candidate[str(row["alias"])] = str(row["canonical"])
        try:
            compiled = compile_global_synonym_map(field, candidate)
        except ValueError as exc:
            reason = synonym_policy_error_reason(exc)
            bucket = counts_by_field.setdefault(field, _fresh_counts())
            for row in candidate_rows:
                previous_diff = str(row.get("diff_type") or "")
                counts[previous_diff] -= 1
                bucket[previous_diff] -= 1
                if previous_diff == "add":
                    counts["new_aliases"] -= 1
                    bucket["new_aliases"] -= 1
                else:
                    counts["overridden_aliases"] -= 1
                    bucket["overridden_aliases"] -= 1
                row["diff_type"] = "conflict"
                row["reason"] = reason
                counts["conflict"] += 1
                bucket["conflict"] += 1
        else:
            for row in candidate_rows:
                row["canonical"] = compiled[str(row["alias"])]

    ready_rows = [row for row in selected if str(row.get("diff_type") or "").strip() in {"add", "update"}]
    already_global_rows = [
        row for row in selected
        if str(row.get("diff_type") or "").strip() == "skip"
        and str(row.get("reason") or "").strip() == "already_present"
    ]
    blocked_rows = [
        row for row in selected
        if row not in ready_rows and row not in already_global_rows
    ]
    def _group_by_field(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {"skill": [], "domain": [], "role_family": [], "unknown": []}
        for item in rows:
            field = str(item.get("field") or "").strip().lower()
            grouped.setdefault(field if field in grouped else "unknown", []).append(item)
        return grouped

    return {
        "run_id": run.run_id,
        "selected_count": len(selected),
        "counts": counts,
        "counts_by_field": counts_by_field,
        "rows": selected,
        "ready_rows": ready_rows,
        "ready_rows_by_field": _group_by_field(ready_rows),
        "already_global_rows": already_global_rows,
        "already_global_rows_by_field": _group_by_field(already_global_rows),
        "blocked_rows": blocked_rows,
        "blocked_rows_by_field": _group_by_field(blocked_rows),
    }


def _auto_apply_synonym_recommendations(
    *,
    run: PipelineRun,
    payload: dict[str, Any],
    acted_by: str,
    note: str,
) -> dict[str, Any]:
    proposals = list(payload.get("proposals") or [])
    action_map = {
        "approve": "approve_for_run_overlay",
        "reject": "reject",
        "defer": "defer",
    }
    reason_counts: dict[str, int] = {}
    applied = 0
    skipped = 0
    failed = 0
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for idx, proposal in enumerate(proposals):
        if not isinstance(proposal, dict):
            skipped += 1
            reason_counts["invalid_row"] = int(reason_counts.get("invalid_row", 0)) + 1
            continue
        status = str(proposal.get("proposal_status") or "").strip() or "proposed_unreviewed"
        if status not in {"proposed_unreviewed", "in_review", "deferred"}:
            skipped += 1
            reason_counts["not_pending"] = int(reason_counts.get("not_pending", 0)) + 1
            continue
        recommendation = str(proposal.get("recommended_action") or "").strip().lower()
        if not recommendation:
            skipped += 1
            reason_counts["missing_recommendation"] = int(reason_counts.get("missing_recommendation", 0)) + 1
            continue
        action = action_map.get(recommendation)
        if action is None:
            skipped += 1
            reason_counts["unsupported_recommendation"] = int(reason_counts.get("unsupported_recommendation", 0)) + 1
            continue
        next_status = transition_synonym_proposal_status(status, action)
        if not next_status:
            failed += 1
            reason_counts["invalid_transition"] = int(reason_counts.get("invalid_transition", 0)) + 1
            continue
        updated = dict(proposal)
        history = [item for item in list(updated.get("review_history") or []) if isinstance(item, dict)]
        history.append(
            {
                "action": action,
                "from_status": status,
                "to_status": next_status,
                "acted_by": acted_by,
                "acted_at": now_iso,
                "note": note,
            }
        )
        updated["proposal_status"] = next_status
        updated["review_history"] = history
        proposals[idx] = updated
        applied += 1
    payload["proposals"] = proposals
    return {
        "applied": applied,
        "skipped": skipped,
        "failed": failed,
        "reason_counts": reason_counts,
    }


def _is_validation_eligible_for_auto_promote(run: PipelineRun) -> bool:
    return run.status == RunStatus.SUCCEEDED


def _commit_synonym_global_promotion(
    *,
    run: PipelineRun,
    payload: dict[str, Any],
    preview: dict[str, Any],
    selected_ids: list[str],
    acted_by: str,
    note: str,
    client: Any,
) -> dict[str, Any]:
    field_specs = {
        "skill": {
            "load": _load_global_skill_synonyms_map,
            "persist": _persist_global_skill_synonyms_map,
            "label": "skill_synonyms",
        },
        "domain": {
            "load": _load_global_domain_alias_map,
            "persist": _persist_global_domain_alias_map,
            "label": "domain_alias_map",
        },
        "role_family": {
            "load": _load_global_role_family_alias_map,
            "persist": _persist_global_role_family_alias_map,
            "label": "role_family_alias_map",
        },
    }
    original_maps: dict[str, dict[str, str]] = {
        field: dict(spec["load"]())
        for field, spec in field_specs.items()
    }
    global_maps = {field: dict(mappings) for field, mappings in original_maps.items()}
    conflict_fields: set[str] = set()
    failure_reasons_by_field: dict[str, str] = {}
    for row in list(preview.get("rows") or []):
        if not isinstance(row, dict):
            continue
        if str(row.get("diff_type") or "").strip() == "conflict":
            conflict_fields.add(str(row.get("field") or "").strip().lower() or "skill")

    for row in list(preview.get("rows") or []):
        if not isinstance(row, dict):
            continue
        field = str(row.get("field") or "skill").strip().lower() or "skill"
        if field not in field_specs or field in conflict_fields:
            continue
        if str(row.get("diff_type") or "").strip() not in {"add", "update"}:
            continue
        alias = str(row.get("alias") or "").strip()
        canonical = str(row.get("canonical") or "").strip()
        if alias and canonical:
            global_maps[field][alias] = canonical
    for field, candidate in global_maps.items():
        try:
            global_maps[field] = compile_global_synonym_map(field, candidate)
        except ValueError as exc:
            conflict_fields.add(field)
            failure_reasons_by_field[field] = synonym_policy_error_reason(exc)

    applied = 0
    skipped = 0
    failed = 0
    new_aliases = 0
    unchanged_aliases = 0
    overridden_aliases = 0
    updated_ids: list[str] = []
    applied_by_field: dict[str, int] = {field: 0 for field in field_specs}
    for row in list(preview.get("rows") or []):
        if not isinstance(row, dict):
            continue
        field = str(row.get("field") or "skill").strip().lower() or "skill"
        diff_type = str(row.get("diff_type") or "").strip()
        if diff_type not in {"add", "update"}:
            if str(row.get("reason") or "").strip() == "already_present":
                unchanged_aliases += 1
            skipped += 1
            continue
        alias = str(row.get("alias") or "").strip()
        canonical = str(row.get("canonical") or "").strip()
        proposal_id = str(row.get("proposal_id") or "").strip()
        if not alias or not canonical or not proposal_id:
            skipped += 1
            continue
        if field not in field_specs:
            skipped += 1
            failed += 1
            continue
        if field in conflict_fields:
            skipped += 1
            failed += 1
            continue
        current = str(original_maps[field].get(alias) or "").strip().lower()
        if not current:
            new_aliases += 1
        elif _canonicals_equivalent_for_promotion(current, canonical):
            unchanged_aliases += 1
            skipped += 1
            continue
        else:
            overridden_aliases += 1
        applied += 1
        applied_by_field[field] = int(applied_by_field.get(field) or 0) + 1
        updated_ids.append(proposal_id)
    for field, spec in field_specs.items():
        if int(applied_by_field.get(field) or 0) <= 0:
            continue
        spec["persist"](global_maps[field])
    proposals = list(payload.get("proposals") or [])
    if updated_ids:
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        updated_id_set = set(updated_ids)
        for idx, proposal in enumerate(proposals):
            if not isinstance(proposal, dict):
                continue
            proposal_id = str(proposal.get("proposal_id") or "").strip()
            if proposal_id not in updated_id_set:
                continue
            entry = dict(proposal)
            history = [item for item in list(entry.get("global_promotion_history") or []) if isinstance(item, dict)]
            history.append(
                {
                    "action": "promote_to_global",
                    "acted_by": acted_by,
                    "acted_at": now_iso,
                    "note": note,
                    "run_id": run.run_id,
                }
            )
            entry["global_promotion_history"] = history
            proposals[idx] = entry
        payload["proposals"] = proposals
        update_run_synonym_proposals(
            run_id=run.run_id,
            synonym_proposals_json=_json.dumps(payload, ensure_ascii=False),
            client=client,
        )
    append_event(
        RunEvent(
            run_id=run.run_id,
            event_id=str(uuid.uuid4()),
            stage="synonym_proposal_promoted_global",
            level="info",
            message=f"Promoted {applied} synonym proposal mapping(s) to global policy",
            created_at=datetime.datetime.now(datetime.timezone.utc),
            payload_json=_json.dumps(
                {
                    "applied_count": applied,
                    "skipped_count": skipped,
                    "failed_count": failed,
                    "selected_count": len(selected_ids),
                    "new_aliases_count": new_aliases,
                    "unchanged_aliases_count": unchanged_aliases,
                    "overridden_aliases_count": overridden_aliases,
                    "applied_count_by_field": dict(applied_by_field),
                    "conflict_fields": sorted(conflict_fields),
                    "failure_reasons_by_field": dict(failure_reasons_by_field),
                    "proposal_ids": sorted(set(updated_ids)),
                    "acted_by": acted_by,
                    "note": note,
                },
                ensure_ascii=False,
            ),
        ),
        client=client,
    )
    return {
        "applied": applied,
        "skipped": skipped,
        "failed": failed,
        "new_aliases": new_aliases,
        "unchanged_aliases": unchanged_aliases,
        "overridden_aliases": overridden_aliases,
        "applied_by_field": dict(applied_by_field),
        "conflict_fields": sorted(conflict_fields),
        "failure_reasons_by_field": dict(failure_reasons_by_field),
    }

def _run_post_validation_auto_promote_global(
    *,
    run: PipelineRun,
    acted_by: str,
    note: str,
    client: Any,
) -> dict[str, Any]:
    payload = _load_run_synonym_proposals_payload(run)
    promote_counts: dict[str, int] = {
        "applied": 0,
        "skipped": 0,
        "failed": 0,
        "new_aliases": 0,
        "unchanged_aliases": 0,
        "overridden_aliases": 0,
    }
    promote_skip_reason = "disabled"
    if not isinstance(payload, dict):
        promote_skip_reason = "no_payload"
    else:
        mode = _synonym_management_mode(run)
        if bool(mode.get("auto_accept_suggestions_enabled")) and bool(mode.get("apply_approved_enabled")):
            if not _is_validation_eligible_for_auto_promote(run):
                promote_skip_reason = "validation_not_eligible"
            else:
                selected_ids = [
                    str(item.get("proposal_id") or "").strip()
                    for item in list(payload.get("proposals") or [])
                    if isinstance(item, dict)
                    and str(item.get("proposal_status") or "").strip() == "approved_for_run_overlay"
                    and str(item.get("field") or "skill").strip().lower() == "skill"
                    and str(item.get("proposal_id") or "").strip()
                ]
                if not selected_ids:
                    promote_skip_reason = "no_approved_proposals"
                else:
                    preview = _build_promote_global_preview(
                        run=run,
                        payload=payload,
                        selected_proposal_ids=selected_ids,
                    )
                    if int((preview.get("counts") or {}).get("conflict") or 0) > 0:
                        promote_counts["failed"] = int((preview.get("counts") or {}).get("conflict") or 0)
                        promote_counts["skipped"] = int((preview.get("counts") or {}).get("skip") or 0)
                        promote_skip_reason = "conflicts_present"
                    else:
                        promote_counts = _commit_synonym_global_promotion(
                            run=run,
                            payload=payload,
                            preview=preview,
                            selected_ids=selected_ids,
                            acted_by=acted_by,
                            note=note,
                            client=client,
                        )
                        promote_skip_reason = "applied"

        trace_payload = dict(payload.get("synonym_proposals_trace") or {})
        trace_summary = dict(trace_payload.get("trace_summary") or {})
        trace_summary["auto_promote_global_applied"] = int(promote_counts.get("applied") or 0)
        trace_summary["auto_promote_global_skipped"] = int(promote_counts.get("skipped") or 0)
        trace_summary["auto_promote_global_failed"] = int(promote_counts.get("failed") or 0)
        trace_summary["auto_promote_global_skip_reason"] = promote_skip_reason
        trace_payload["trace_summary"] = trace_summary
        payload["synonym_proposals_trace"] = trace_payload
        update_run_synonym_proposals(
            run.run_id,
            _json.dumps(payload, ensure_ascii=False),
            client=client,
        )
    return {
        "counts": promote_counts,
        "skip_reason": promote_skip_reason,
    }


def _sync_run_overlay_from_approved_synonym_proposals(
    *,
    run: PipelineRun,
    payload: dict[str, Any],
    client: Any,
) -> None:
    proposals = [item for item in list(payload.get("proposals") or []) if isinstance(item, dict)]
    overlay_synonyms, proposal_ids = _approved_synonym_overlay_payload(proposals)
    if not overlay_synonyms:
        return
    effective_config = _load_run_effective_config_snapshot(run)
    overlay_yaml = _build_synonym_overlay_yaml(overlay_synonyms)
    updated_config = apply_runtime_skill_synonym_overlay(
        effective_config,
        overlay_synonyms,
        source="proposal_review",
        filename="approved-synonym-proposals.yaml",
        uploaded_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        raw_yaml=overlay_yaml,
    )
    runtime = dict(updated_config.get("skill_synonyms_runtime") or {})
    runtime["run_overlay_proposal_ids"] = proposal_ids
    updated_config["skill_synonyms_runtime"] = runtime
    update_run_effective_settings(
        run.run_id,
        _json.dumps(updated_config, ensure_ascii=False),
        client=client,
    )


def _decision_chain_label(value: Any) -> str | None:
    normalized = str(value or "").strip()
    if not normalized:
        return None
    return DECISION_CHAIN_LABELS.get(normalized, normalized.replace("_", " "))


def _format_pipeline_outcome_detail(row: dict[str, Any]) -> str | None:
    decision_chain = row.get("decision_chain")
    detail_parts: list[str] = []
    if isinstance(decision_chain, dict):
        shortlist = decision_chain.get("shortlist")
        if isinstance(shortlist, dict):
            shortlist_status = _decision_chain_label(shortlist.get("status"))
            if shortlist_status and shortlist_status != "not applicable":
                detail_parts.append(f"Shortlist: {shortlist_status}")

        primary_fit = decision_chain.get("primary_fit")
        if isinstance(primary_fit, dict):
            fit_label = str(primary_fit.get("label") or "").strip()
            if fit_label:
                detail_parts.append(f"Primary fit: {fit_label}")

        cv_analysis = decision_chain.get("cv_analysis")
        if isinstance(cv_analysis, dict):
            cv_analysis_status = _decision_chain_label(cv_analysis.get("status"))
            if cv_analysis_status and cv_analysis_status not in {"not run", "ready for CV generation"}:
                detail_parts.append(f"CV analysis: {cv_analysis_status}")

        cv_generation = decision_chain.get("cv_generation")
        if isinstance(cv_generation, dict):
            cv_status = _decision_chain_label(cv_generation.get("status"))
            if cv_status and cv_status not in {"not applicable", "not attempted", "skipped after CV analysis"}:
                detail_parts.append(f"CV: {cv_status}")

        validation = decision_chain.get("validation")
        if isinstance(validation, dict):
            validation_status = _decision_chain_label(validation.get("status"))
            if validation_status and validation_status != "not run":
                detail_parts.append(f"Validation: {validation_status}")

    if detail_parts:
        return " | ".join(detail_parts)
    reject_reasons = row.get("reject_reasons")
    if isinstance(reject_reasons, list):
        detail = ", ".join(str(value).strip() for value in reject_reasons if str(value).strip())
        if detail:
            return detail
    return str(row.get("stage_owned_subreason") or "").strip() or None


def _decision_feedback_source_from_run(run: PipelineRun) -> dict[str, Any] | None:
    payload = decode_json_object_or_none(run.results_export_json)
    if payload is None or payload.get("schema_version") != "results_job_ledger_v4":
        return None
    source = payload.get("decision_feedback_source")
    if not isinstance(source, dict) or source.get("schema_version") != "decision_feedback_source_v1":
        return None
    return dict(source)

def _results_export_rows(run: PipelineRun) -> list[dict[str, Any]]:
    if not run.results_export_json:
        return []
    payload = decode_json_object_or_none(run.results_export_json)
    if payload is None:
        return []
    rows = payload.get("results")
    if not isinstance(rows, list):
        return []
    return [_normalize_results_export_row(dict(row)) for row in rows if isinstance(row, dict)]


def _normalize_results_export_row(row: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(row)
    score_source = {
        **(dict(normalized.get("scores") or {}) if isinstance(normalized.get("scores"), dict) else {}),
        **normalized,
    }
    score_state = normalize_score_state(score_source)
    normalized["ai_score"] = score_state["ai_score"]
    normalized["score_status"] = score_state["score_status"]
    normalized["failure_code"] = score_state["failure_code"]
    decision_chain = normalized.get("decision_chain")
    if not isinstance(decision_chain, dict):
        decision_chain = {}
    cv_generation = decision_chain.get("cv_generation")
    if not isinstance(cv_generation, dict):
        cv_generation = {}
    primary_fit = decision_chain.get("primary_fit")
    if not isinstance(primary_fit, dict):
        primary_fit = {}

    pipeline_status = str(normalized.get("pipeline_status") or "").strip()
    stage_owned_subreason = str(normalized.get("stage_owned_subreason") or "").strip()
    cv_status = str(cv_generation.get("status") or "").strip()
    has_cv = bool(normalized.get("cv"))

    final_status = str(normalized.get("final_status") or "").strip()
    if not final_status:
        if pipeline_status == "ranked_with_cv" or has_cv:
            final_status = "accepted"
        elif pipeline_status in {"ranked_blocked_by_reranker_fit", "ranked_skipped_fit_gate"}:
            final_status = "blocked_by_reranker_fit"
        elif cv_status in {"review_required", "pdf_failed", "validation_failed", "generation_failed", "persistence_failed"}:
            final_status = cv_status
        elif stage_owned_subreason in {"review_required", "pdf_failed", "validation_failed", "generation_failed", "persistence_failed"}:
            final_status = stage_owned_subreason
        elif pipeline_status == "ranked_no_cv":
            final_status = "ranked_no_cv"
        elif pipeline_status == "not_shortlisted":
            final_status = "not_shortlisted"
        elif pipeline_status:
            final_status = pipeline_status
        elif stage_owned_subreason:
            final_status = stage_owned_subreason
    if final_status:
        normalized["final_status"] = final_status

    if not str(normalized.get("reason") or "").strip():
        reason = stage_owned_subreason
        if not reason:
            reject_reasons = normalized.get("reject_reasons")
            if isinstance(reject_reasons, list):
                first = next((str(item).strip() for item in reject_reasons if str(item).strip()), "")
                reason = first
        if reason:
            normalized["reason"] = reason

    if not str(normalized.get("fit_label") or "").strip():
        fit_label = str(primary_fit.get("label") or "").strip()
        if fit_label:
            normalized["fit_label"] = fit_label

    return normalized

def _fallback_enriched_rows_from_results_export(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Derive enriched-tab rows from results export when run_structured_jobs is unavailable."""
    fallback_rows: list[dict[str, Any]] = []
    for row in rows:
        job_url = str(row.get("job_url") or "").strip()
        if not job_url:
            continue
        fallback_rows.append(
            {
                "job_url": job_url,
                "raw_job_fingerprint": row.get("raw_job_fingerprint"),
                "source_job_url": row.get("source_job_url"),
                "title": str(row.get("title") or row.get("job_title") or job_url),
                "location_type": row.get("location_type"),
                "seniority": row.get("seniority"),
                "job_family": row.get("job_family"),
                "domain": row.get("domain"),
                "required_skills": row.get("required_skills") if isinstance(row.get("required_skills"), list) else [],
                "required_skill_entities_json": row.get("required_skill_entities_json"),
                "tech_stack": row.get("tech_stack") if isinstance(row.get("tech_stack"), list) else [],
                "keywords": row.get("keywords") if isinstance(row.get("keywords"), list) else [],
            }
        )
    return fallback_rows


def _normalize_display_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    display_values: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = str(item or "").strip()
        normalized = text.lower()
        if not text or normalized in seen:
            continue
        seen.add(normalized)
        display_values.append(text)
    return display_values


def _parse_json_list_field(raw_value: Any) -> list[Any]:
    if isinstance(raw_value, list):
        return raw_value
    if not isinstance(raw_value, str) or not raw_value.strip():
        return []
    try:
        parsed = _json.loads(raw_value)
    except _json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _with_required_skills_display(job: dict[str, Any]) -> dict[str, Any]:
    normalized_job = dict(job)
    display = derive_required_skills_display(normalized_job)
    normalized_job["required_skills_display"] = list(display.get("values") or [])
    normalized_job["required_skills_display_source"] = display.get("source")
    return normalized_job


def _fallback_enriched_rows_from_stage_artifacts(run: PipelineRun) -> list[dict[str, Any]]:
    """Derive enriched-tab rows from enrich stage artifacts during in-flight runs."""
    stage_artifacts = _stage_artifacts_by_id(run)
    enrich_stage = dict(stage_artifacts.get("enrich") or {})
    sample_rows = list(enrich_stage.get("outputs_sample") or [])
    fallback_rows: list[dict[str, Any]] = []
    for row in sample_rows:
        if not isinstance(row, dict):
            continue
        job_url = str(row.get("job_url") or "").strip()
        if not job_url:
            continue
        fallback_rows.append(
            {
                "job_url": job_url,
                "title": str(row.get("title") or row.get("job_title") or job_url),
                "location_type": row.get("location_type"),
                "seniority": row.get("seniority"),
                "job_family": row.get("job_family"),
                "domain": row.get("domain"),
                "required_skills": row.get("required_skills") if isinstance(row.get("required_skills"), list) else [],
                "required_skill_entities_json": row.get("required_skill_entities_json"),
                "tech_stack": row.get("tech_stack") if isinstance(row.get("tech_stack"), list) else [],
                "keywords": row.get("keywords") if isinstance(row.get("keywords"), list) else [],
            }
        )
    return fallback_rows


def _stage_result_summary_rows(run: PipelineRun) -> list[dict[str, str]]:
    if not run.results_export_json:
        return []
    payload = decode_json_object_or_none(run.results_export_json)
    if payload is None:
        return []
    raw_summary = payload.get("stage_result_summary")
    if not isinstance(raw_summary, dict):
        return []

    stage_position = {stage_id: index for index, stage_id in enumerate(STAGE_SEQUENCE)}
    rows: list[dict[str, str]] = []
    for stage_id, raw_row in raw_summary.items():
        if not isinstance(raw_row, dict):
            continue
        trace_context = raw_row.get("trace_context")
        trace_block = trace_context if isinstance(trace_context, dict) else {}
        normalized_stage_id = str(stage_id or "").strip()
        rows.append(
            {
                "stage_id": normalized_stage_id,
                "status": str(raw_row.get("status") or ""),
                "policy_version": str(raw_row.get("policy_version") or ""),
                "trace_id": str(trace_block.get("trace_id") or ""),
                "span_id": str(trace_block.get("span_id") or ""),
                "parent_span_id": str(trace_block.get("parent_span_id") or ""),
            }
        )
    rows.sort(key=lambda row: (stage_position.get(row["stage_id"], 999), row["stage_id"]))
    return rows


def _event_payload(event: RunEvent) -> dict[str, Any]:
    raw_payload = getattr(event, "payload_json", None)
    if not raw_payload:
        return {}
    return decode_json_object_or_none(raw_payload) or {}


def _canonical_pipeline_outcome_status(row: dict[str, Any]) -> str:
    if isinstance(row.get("job_outcome"), dict):
        return str(job_outcome_surface(row, run_id="unknown", input_index=0)["status"])
    return late_stage_canonical_pipeline_outcome_status(row)


def _pipeline_outcome_surface(row: dict[str, Any]) -> dict[str, object]:
    if isinstance(row.get("job_outcome"), dict):
        return job_outcome_surface(row, run_id="unknown", input_index=0)

    surface = late_stage_pipeline_outcome_surface(row)
    pipeline_status = str(row.get("pipeline_status") or "")
    if surface["label"] == (pipeline_status or "Unknown pipeline outcome"):
        label, badge_class = JOB_OUTCOME_LEGACY_SURFACES.get(
            pipeline_status,
            (surface["label"], surface["badge_class"]),
        )
        return {"label": label, "badge_class": badge_class}
    return surface

def _job_lookup_keys(row: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()

    run_job_id = str(row.get("run_job_id") or "").strip()
    if run_job_id:
        id_key = f"id:{run_job_id}"
        keys.append(id_key)
        seen.add(id_key)

    raw_job_fingerprint = str(row.get("raw_job_fingerprint") or "").strip()
    if raw_job_fingerprint:
        fingerprint_key = f"fp:{raw_job_fingerprint}"
        keys.append(fingerprint_key)
        seen.add(fingerprint_key)

    for identity_key in job_identity_keys(row):
        if not identity_key.startswith("url:"):
            continue
        url_key = identity_key.removeprefix("url:")
        if not url_key or url_key in seen:
            continue
        keys.append(url_key)
        seen.add(url_key)

    return keys

def _normalize_job_url_key(job_url: str | None) -> str:
    return normalize_job_url_key(job_url)

def _primary_job_lookup_key(row: dict[str, Any]) -> str:
    keys = _job_lookup_keys(row)
    return keys[0] if keys else ""

def _index_rows_by_lookup_key(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        for lookup_key in _job_lookup_keys(row):
            indexed[lookup_key] = row
    return indexed

def _lookup_row_by_lookup_key(
    indexed_rows: dict[str, dict[str, Any]],
    row: dict[str, Any],
) -> dict[str, Any]:
    for lookup_key in _job_lookup_keys(row):
        matched = indexed_rows.get(lookup_key)
        if isinstance(matched, dict):
            return matched
    return {}

def _best_lookup_key_for_row(
    row: dict[str, Any],
    *indexed_rows: dict[str, dict[str, Any]],
) -> str:
    keys = _job_lookup_keys(row)
    for indexed in indexed_rows:
        for lookup_key in keys:
            if lookup_key and lookup_key in indexed:
                return lookup_key
    return keys[0] if keys else ""


def _build_job_primary_label(
    *,
    title: str | None,
    company: str | None,
    location: str | None,
) -> str:
    canonical_title = str(title or "").strip() or "View Job"
    canonical_company = str(company or "").strip()
    canonical_location = str(location or "").strip()
    if canonical_company and canonical_location:
        return f"{canonical_title} ({canonical_company}, {canonical_location})"
    if canonical_company:
        return f"{canonical_title} ({canonical_company})"
    if canonical_location:
        return f"{canonical_title} ({canonical_location})"
    return canonical_title


def _job_metadata_by_url_from_cv_generation_debug(run: PipelineRun) -> dict[str, dict[str, str]]:
    payload = _load_run_cv_generation_debug_payload(run)
    if not isinstance(payload, dict):
        return {}
    metadata: dict[str, dict[str, str]] = {}
    for row in list(payload.get("debug_records") or payload.get("cv_generation_debug_records") or []):
        if not isinstance(row, dict):
            continue
        url = str(row.get("job_url") or "").strip()
        if not url:
            continue
        metadata[_normalize_job_url_key(url)] = {
            "title": str(row.get("job_title") or row.get("title") or "").strip(),
            "company": str(row.get("company") or "").strip(),
            "location": str(row.get("location") or "").strip(),
        }
    return metadata


def _filter_results_fallback_from_stage_artifacts(run: PipelineRun) -> list[dict[str, Any]]:
    rule_filter_stage = dict(_stage_artifacts_by_id(run).get("rule_filter") or {})
    fallback_rows: list[dict[str, Any]] = []
    seen_job_urls: set[str] = set()
    for sample_key in ("outputs_sample", "dropped_or_changed_sample"):
        for row in list(rule_filter_stage.get(sample_key) or []):
            if not isinstance(row, dict):
                continue
            job_url = str(row.get("job_url") or "").strip()
            if not job_url or job_url in seen_job_urls:
                continue
            reasons = row.get("reject_reasons") or row.get("reasons") or []
            if not isinstance(reasons, list):
                reasons = []
            passed = row.get("passed")
            if not isinstance(passed, bool):
                filter_outcome = str(row.get("filter_outcome") or "").strip().lower()
                change_type = str(row.get("change_type") or "").strip().lower()
                if filter_outcome == "reject" or change_type == "rejected_after_enrichment":
                    passed = False
                else:
                    passed = not bool(reasons)
            fallback_rows.append(
                {
                    "job_url": job_url,
                    "passed": passed,
                    "reasons": reasons,
                    "marks": list(row.get("marks") or []),
                }
            )
            seen_job_urls.add(job_url)
    return fallback_rows


def _legacy_pipeline_outcome_evidence_from_cv_generation_debug(run: PipelineRun) -> dict[str, dict[str, Any]]:
    payload = _load_run_cv_generation_debug_payload(run)
    if not isinstance(payload, dict):
        return {}

    fallback: dict[str, dict[str, Any]] = {}
    for row in list(payload.get("debug_records") or payload.get("cv_generation_debug_records") or []):
        if not isinstance(row, dict):
            continue
        job_url = str(row.get("job_url") or "").strip()
        if not job_url:
            continue
        status = str(row.get("status") or "").strip()
        source_stage = str(row.get("source_stage") or "").strip()
        stage_owned_subreason = str(row.get("stage_owned_subreason") or "").strip()
        deterministic_outcome = str(row.get("deterministic_outcome") or "").strip()
        canonical_status = "ranked_with_cv" if status in {"accepted", "ready_for_generation"} else status
        projected = project_pipeline_status_outcome(canonical_status)
        source_stage = source_stage or ("cv_analysis" if status == "ready_for_generation" else projected["stage"])
        stage_owned_subreason = stage_owned_subreason or status
        deterministic_outcome = deterministic_outcome or projected["outcome"]
        if not source_stage and not stage_owned_subreason and not deterministic_outcome:
            continue
        fallback[_normalize_job_url_key(job_url)] = {
            "source_stage": source_stage,
            "stage_owned_subreason": stage_owned_subreason,
            "deterministic_outcome": deterministic_outcome,
        }
    return fallback

def _pipeline_outcomes_overlay_from_hitl_review_actions(run: PipelineRun) -> dict[str, dict[str, str | None]]:
    payload = _load_run_cv_generation_debug_payload(run)
    if not isinstance(payload, dict):
        return {}

    actions = [item for item in list(payload.get("hitl_review_actions") or []) if isinstance(item, dict)]
    if not actions:
        return {}

    latest_action_by_review_item_id: dict[str, dict[str, Any]] = {}
    latest_action_by_job_url: dict[str, dict[str, Any]] = {}
    for action in actions:
        review_item_id = str(action.get("review_item_id") or "").strip()
        if review_item_id:
            latest_action_by_review_item_id[review_item_id] = action
        job_url = str(action.get("job_url") or "").strip()
        if job_url:
            latest_action_by_job_url[job_url] = action

    overlays: dict[str, dict[str, str | None]] = {}
    for record in list(payload.get("debug_records") or payload.get("cv_generation_debug_records") or []):
        if not isinstance(record, dict):
            continue
        if str(record.get("status") or "").strip() != "review_required":
            continue
        review_item_id = str(record.get("review_item_id") or "").strip()
        job_url = str(record.get("job_url") or "").strip()
        latest_action = latest_action_by_review_item_id.get(review_item_id) if review_item_id else None
        if latest_action is None and job_url:
            latest_action = latest_action_by_job_url.get(job_url)
        resolution_status = _normalize_hitl_resolution_status(
            str((latest_action or {}).get("action") or "").strip() or None,
            str((latest_action or {}).get("resolution_status") or "").strip() or None,
        )
        if _is_hitl_resolution_pending(resolution_status):
            continue

        if resolution_status in {"approved_as_is", "regenerated_and_accepted"}:
            overlay_row: dict[str, Any] = {
                "source_stage": "cv_generation",
                "stage_owned_subreason": "accepted",
                "deterministic_outcome": "accepted",
            }
        elif resolution_status in {"rejected", "regenerated_and_rejected"}:
            overlay_row = {
                "pipeline_status": "rejected_after_enrichment",
                "deterministic_outcome": "rejected",
            }
        else:
            continue

        outcome_surface = _pipeline_outcome_surface(overlay_row)
        canonical_status = _canonical_pipeline_outcome_status(overlay_row)
        rendered_overlay = {
            "status": canonical_status or str(overlay_row.get("pipeline_status") or ""),
            "label": outcome_surface["label"],
            "badge_class": outcome_surface["badge_class"],
            "detail": None,
        }
        for lookup_key in _job_lookup_keys(record):
            overlays[lookup_key] = rendered_overlay
    return overlays

def _legacy_pipeline_outcome_evidence_from_stage_artifacts(
    run: PipelineRun,
    filter_results: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    stage_artifacts = _stage_artifacts_by_id(run)
    fallback: dict[str, dict[str, Any]] = {}
    ranked_urls: set[str] = set()

    def _store(job_url: Any, payload: dict[str, Any]) -> None:
        normalized_key = _normalize_job_url_key(str(job_url or "").strip())
        if not normalized_key:
            return
        fallback[normalized_key] = payload

    rule_filter_stage = dict(stage_artifacts.get("rule_filter") or {})
    for row in list(rule_filter_stage.get("dropped_or_changed_sample") or []):
        if not isinstance(row, dict):
            continue
        if str(row.get("change_type") or "").strip().lower() != "rejected_after_enrichment":
            continue
        reject_reasons = row.get("reasons") or row.get("reject_reasons") or []
        first_reason = ""
        if isinstance(reject_reasons, list):
            first_reason = next((str(item).strip() for item in reject_reasons if str(item).strip()), "")
        _store(
            row.get("job_url"),
            {
                "status": "rejected_after_enrichment",
                "pipeline_status": "rejected_after_enrichment",
                "source_stage": "rule_filter",
                "stage_owned_subreason": first_reason,
                "deterministic_outcome": project_pipeline_status_outcome("rejected_after_enrichment")["outcome"],
                "reject_reasons": reject_reasons if isinstance(reject_reasons, list) else [],
            },
        )

    ranking_stage = dict(stage_artifacts.get("ranking") or {})
    for row in list(ranking_stage.get("outputs_sample") or []):
        if not isinstance(row, dict):
            continue
        job_url = str(row.get("job_url") or "").strip()
        if not job_url:
            continue
        ranked_urls.add(job_url)
    for row in list(ranking_stage.get("dropped_or_changed_sample") or []):
        if not isinstance(row, dict):
            continue
        change_type = str(row.get("change_type") or "").strip().lower()
        if change_type not in {
            "scored_not_ranked",
            "shortlisted_not_scored",
            "ranking_unavailable",
            "unscored",
            "invalid",
            "scoring_failed",
        }:
            continue
        stored_row: dict[str, Any] = {
            "status": change_type,
            "pipeline_status": change_type,
        }
        if row.get("score_status"):
            stored_row["score_status"] = str(row.get("score_status"))
        if row.get("reason_code"):
            stored_row["reason_code"] = str(row.get("reason_code"))
        if change_type in {
            "shortlisted_not_scored",
            "ranking_unavailable",
            "unscored",
            "invalid",
            "scoring_failed",
        }:
            stored_row["outcome"] = "rejected"
        _store(row.get("job_url"), stored_row)

    cv_analysis_stage = dict(stage_artifacts.get("cv_analysis") or {})
    for row in list(cv_analysis_stage.get("outputs_sample") or []):
        if not isinstance(row, dict):
            continue
        stage_owned_subreason = str(row.get("stage_owned_subreason") or row.get("status") or "").strip()
        if not stage_owned_subreason:
            continue
        _store(
            row.get("job_url"),
            {
                "status": "ranked_no_cv",
                "pipeline_status": "ranked_no_cv",
                "source_stage": "cv_analysis",
                "stage_owned_subreason": stage_owned_subreason,
                "deterministic_outcome": str(row.get("deterministic_outcome") or "").strip()
                or project_pipeline_status_outcome("ranked_with_cv")["outcome"],
            },
        )
    for row in list(cv_analysis_stage.get("dropped_or_changed_sample") or []):
        if not isinstance(row, dict):
            continue
        stage_owned_subreason = str(row.get("stage_owned_subreason") or row.get("change_type") or "").strip()
        if not stage_owned_subreason:
            continue
        legacy_status = (
            "ranked_blocked_by_reranker_fit"
            if stage_owned_subreason == "blocked_by_reranker_fit"
            else "ranked_skipped_fit_gate"
        )
        _store(
            row.get("job_url"),
            {
                "status": legacy_status,
                "pipeline_status": legacy_status,
                "source_stage": "cv_analysis",
                "stage_owned_subreason": stage_owned_subreason,
                "deterministic_outcome": str(row.get("deterministic_outcome") or "").strip()
                or project_pipeline_status_outcome(legacy_status)["outcome"],
            },
        )

    cv_generation_stage = dict(stage_artifacts.get("cv_generation") or {})
    for sample_key in ("outputs_sample", "dropped_or_changed_sample"):
        for row in list(cv_generation_stage.get(sample_key) or []):
            if not isinstance(row, dict):
                continue
            stage_owned_subreason = str(row.get("stage_owned_subreason") or row.get("status") or row.get("change_type") or "").strip()
            if not stage_owned_subreason:
                continue
            deterministic_outcome = str(row.get("deterministic_outcome") or "").strip()
            canonical_status = "ranked_with_cv" if stage_owned_subreason == "accepted" else stage_owned_subreason
            projected = project_pipeline_status_outcome(canonical_status)
            deterministic_outcome = deterministic_outcome or projected["outcome"]
            legacy_status = "ranked_with_cv" if deterministic_outcome == "accepted" else "ranked_no_cv"
            _store(
                row.get("job_url"),
                {
                    "status": legacy_status,
                    "pipeline_status": legacy_status,
                    "source_stage": "cv_generation",
                    "stage_owned_subreason": stage_owned_subreason,
                    "deterministic_outcome": deterministic_outcome,
                },
            )

    ranking_input_counts = dict(ranking_stage.get("input_counts") or {})
    ranking_inputs = int(ranking_input_counts.get("ranking_inputs") or ranking_input_counts.get("ai_scores") or 0)
    passed_rows = [row for row in filter_results if row.get("passed") is True]
    if ranking_inputs > 0 and ranking_inputs == len(passed_rows):
        ranked_url_keys = {_normalize_job_url_key(url) for url in ranked_urls if _normalize_job_url_key(url)}
        for row in passed_rows:
            normalized_key = _normalize_job_url_key(str(row.get("job_url") or "").strip())
            if not normalized_key or normalized_key in ranked_url_keys or normalized_key in fallback:
                continue
            fallback[normalized_key] = {
                "status": "scored_not_ranked",
                "pipeline_status": "scored_not_ranked",
            }

    return fallback


def _job_metadata_by_url_from_results_rows(rows: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    metadata: dict[str, dict[str, str]] = {}
    for row in rows:
        url = str(row.get("job_url") or "").strip()
        if not url:
            continue
        metadata[_normalize_job_url_key(url)] = {
            "title": str(row.get("job_title") or row.get("title") or "").strip(),
            "company": str(row.get("company") or "").strip(),
            "location": str(row.get("location") or "").strip(),
        }
    return metadata


def _bookmark_destination_for_request(request: Request, run_id: str) -> str:
    referer = str(request.headers.get("referer") or "").strip()
    if referer.startswith("http://") or referer.startswith("https://"):
        parsed = urlparse(referer)
        if parsed.path.startswith("/admin/runs/") or parsed.path.startswith("/admin/bookmarks"):
            suffix = f"?{parsed.query}" if parsed.query else ""
            return f"{parsed.path}{suffix}"
    return f"/admin/runs/{run_id}"


def _safe_admin_redirect_target(candidate: str | None, *, fallback: str) -> str:
    path = str(candidate or "").strip()
    if path.startswith("/admin/"):
        return path
    return fallback


def _safe_decision_feedback_redirect_target(
    candidate: str | None,
    *,
    run_id: str,
) -> str:
    return f"/admin/runs/{run_id}#pane-enriched"

def _coerce_positive_int(value: Any, *, default: int, minimum: int = 1, maximum: int = 200) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))



def _pipeline_outcome_options() -> list[dict[str, str]]:
    options = [
        {"value": key, "label": label}
        for key, (label, _badge_class) in {
            **JOB_OUTCOME_LEGACY_SURFACES,
            **JOB_OUTCOME_SURFACES,
        }.items()
    ]
    options.sort(key=lambda row: str(row.get("label") or "").lower())
    return options

def _normalize_pipeline_outcomes(values: list[str] | tuple[str, ...] | None) -> list[str]:
    allowed = set(JOB_OUTCOME_STATUS_MAP) | set(JOB_OUTCOME_SURFACES)
    normalized: list[str] = []
    for raw_value in values or []:
        value = str(raw_value or "").strip()
        if not value or value not in allowed:
            continue
        if value in normalized:
            continue
        normalized.append(value)
    return normalized

def _selected_enriched_pipeline_outcomes(values: list[str] | tuple[str, ...] | None) -> list[str]:
    normalized = _normalize_pipeline_outcomes(values)
    if normalized:
        return normalized
    return list(JOB_OUTCOME_DEFAULT_FILTERS)

def _build_enriched_tab_url(
    *,
    run_id: str,
    stage: str,
    page: int,
    page_size: int,
    filter_name: str,
    query: str,
    sort: str,
    pipeline_outcomes: list[str],
) -> str:
    params: list[tuple[str, str]] = [
        ("stage", stage),
        ("page", str(page)),
        ("page_size", str(page_size)),
        ("filter_name", filter_name),
        ("sort", sort),
    ]
    if query:
        params.append(("q", query))
    for outcome in pipeline_outcomes:
        params.append(("pipeline_outcome", outcome))
    encoded = urlencode(params, doseq=True)
    return f"/admin/runs/{run_id}/tabs/enriched?{encoded}"


_PIPELINE_RESULTS_STAGE_IDS = (
    "all",
    "enrichment",
    "screening",
    "shortlisting",
    "ranking",
    "cv-generation",
)


def _normalize_pipeline_results_stage(value: str | None) -> str:
    stage = str(value or "").strip().lower()
    return stage if stage in _PIPELINE_RESULTS_STAGE_IDS else "shortlisting"


def _sort_enriched_rows(rows: list[dict[str, Any]], sort: str = "score_desc") -> list[dict[str, Any]]:
    if sort not in {"score_desc", "title_asc"}:
        raise ValueError("sort must be score_desc or title_asc")
    if sort == "title_asc":
        return sorted(rows, key=lambda row: (
            str(row.get("title") or row.get("job_url") or "").casefold(),
            str(row.get("job_url") or ""),
        ))

    def key(row: dict[str, Any]) -> tuple[bool, float, str, str]:
        score_source = dict(row)
        nested_scores = row.get("scores")
        if isinstance(nested_scores, dict):
            score_source = {**nested_scores, **score_source}
        score = normalize_score_state(score_source)["ai_score"]
        return (
            score is None,
            -(score or 0.0) if score is not None else 0.0,
            str(row.get("title") or row.get("job_url") or "").casefold(),
            str(row.get("job_url") or ""),
        )

    return sorted(rows, key=key)


def _pipeline_stage_result(
    stage: str,
    filter_result: dict[str, Any],
    outcome: dict[str, Any],
) -> tuple[bool, bool | None, str]:
    explicit_outcome = str(outcome.get("outcome") or outcome.get("status") or "").strip()
    detail = str(outcome.get("detail") or "").strip()
    if explicit_outcome == "accepted":
        return True, True, detail
    if explicit_outcome == "rejected":
        return True, False, detail
    if explicit_outcome == "skipped":
        return True, None, detail
    if explicit_outcome in {"blocked", "held"}:
        return True, False, detail
    filter_passed = filter_result.get("passed") is not False
    status = str(outcome.get("status") or "").strip()
    if status in {"deduplicated_before_enrichment", "rejected_before_enrichment"}:
        return stage in {"all", "enrichment"}, False, detail
    if stage in {"all", "enrichment"}:
        return True, True, detail
    if status == "rejected_after_enrichment":
        filter_passed = False
    if stage == "screening":
        return True, filter_passed, detail
    if not filter_passed:
        return False, False, detail
    if stage == "shortlisting":
        return True, status != "not_shortlisted", detail
    if status == "not_shortlisted":
        return False, False, detail
    if stage == "ranking":
        score_status_val = str(outcome.get("score_status") or "").strip().lower()
        reason_val = str(
            outcome.get("reason_code") or outcome.get("stage_owned_subreason") or ""
        ).strip().lower()
        non_passed_ranking_states = {
            "scored_not_ranked",
            "shortlisted_not_scored",
            "ranking_unavailable",
            "unscored",
            "invalid",
            "scoring_failed",
            "ranking_failed",
        }
        passed_ranking = (
            status not in non_passed_ranking_states
            and score_status_val not in {"unscored", "invalid"}
            and reason_val not in non_passed_ranking_states
        )
        return True, passed_ranking, detail
    reached_late_stage = status in {
        "ranked_with_cv",
        "ranked_no_cv",
        "ranked_blocked_by_reranker_fit",
        "ranked_skipped_fit_gate",
    }
    if not reached_late_stage:
        return False, False, detail
    if stage == "cv-analysis":
        return True, status not in {"ranked_blocked_by_reranker_fit", "ranked_skipped_fit_gate"}, detail
    return True, status == "ranked_with_cv", detail

def _raw_job_from_run_input(run: PipelineRun, target_job_url: str) -> dict[str, Any] | None:
    payload_raw = str(getattr(run, "jobs_input_json", "") or "").strip()
    if not payload_raw:
        return None
    decoder = _json.JSONDecoder()
    cursor = 0
    payload_length = len(payload_raw)
    while cursor < payload_length and payload_raw[cursor].isspace():
        cursor += 1
    if cursor >= payload_length or payload_raw[cursor] != "[":
        return None
    cursor += 1
    while cursor < payload_length:
        while cursor < payload_length and payload_raw[cursor].isspace():
            cursor += 1
        if cursor >= payload_length or payload_raw[cursor] == "]":
            return None
        try:
            item, cursor = decoder.raw_decode(payload_raw, cursor)
        except (TypeError, ValueError):
            return None
        if isinstance(item, dict):
            job_url = str(item.get("job_url") or item.get("jobUrl") or "").strip()
            if job_url == target_job_url:
                return dict(item)
        while cursor < payload_length and payload_raw[cursor].isspace():
            cursor += 1
        if cursor >= payload_length:
            return None
        if payload_raw[cursor] == ",":
            cursor += 1
            continue
        if payload_raw[cursor] == "]":
            return None
        return None
    return None


def _derived_pipeline_flags(pipeline_status: str) -> tuple[str, str, str]:
    status = str(pipeline_status or "").strip()
    shortlist_status = "SHORTLISTED"
    scoring_status = "NOT_SCORED"
    final_top_n_status = "NOT_TOP_N"

    if status == "not_shortlisted":
        shortlist_status = "NOT_SHORTLISTED"
    if status in {"scored_not_ranked", "ranked_with_cv", "ranked_no_cv", "ranked_blocked_by_reranker_fit", "ranked_skipped_fit_gate"}:
        scoring_status = "SCORED"
    if status in {"ranked_with_cv", "ranked_no_cv", "ranked_blocked_by_reranker_fit", "ranked_skipped_fit_gate"}:
        final_top_n_status = "TOP_N"

    return shortlist_status, scoring_status, final_top_n_status


def _paginate_rows(rows: list[dict[str, Any]], *, page: int, page_size: int) -> dict[str, int]:
    total = len(rows)
    total_pages = max(1, (total + page_size - 1) // page_size)
    current_page = min(max(1, page), total_pages)
    start = (current_page - 1) * page_size
    end = start + page_size
    return {
        "total": total,
        "total_pages": total_pages,
        "current_page": current_page,
        "start": start,
        "end": min(end, total),
    }


def _build_enriched_tab_context(
    run: PipelineRun,
    *,
    run_id: str,
    client: Any,
    stage: str,
    filter_name: str,
    query: str,
    pipeline_outcomes: list[str],
    page: int,
    page_size: int,
    sort: str = "score_desc",
    include_all_rows: bool = False,
) -> dict[str, Any]:
    normalized_stage = _normalize_pipeline_results_stage(stage)
    if sort not in {"score_desc", "title_asc"}:
        raise ValueError("sort must be score_desc or title_asc")
    results_rows = _results_export_rows(run)
    decision_feedback_source = _decision_feedback_source_from_run(run)
    decision_feedback_alternatives = {
        str(row.get("alternative_id") or ""): dict(row)
        for row in (decision_feedback_source or {}).get("alternatives", [])
        if isinstance(row, dict) and str(row.get("alternative_id") or "").strip()
    }
    effective_ratings: dict[tuple[str, str], RatingValue | str] = {}
    decision_episode_id = ""
    if decision_feedback_source is not None:
        episode, _ = build_episode_records(decision_feedback_source)
        decision_episode_id = episode.episode_id
        effective_ratings = reduce_rating_events(
            _resolve_run_store(client=client).list_decision_rating_events_for_run(run_id)
        )
    run_store = _resolve_run_store(client=client)
    enriched_jobs = list_run_structured_jobs(run_id, client=client)
    canonical_job_page: dict[str, Any] = {}
    canonical_jobs_by_id: dict[str, dict[str, Any]] = {}
    if enriched_jobs:
        try:
            canonical_job_page = {
                "items": list(
                    run_store.iter_run_jobs_for_export(
                        run_id,
                        stage="all",
                        result_bucket="all",
                        sort="title_asc",
                    )
                )
            }
        except (AttributeError, RuntimeError):
            try:
                canonical_job_page = {
                    "items": list(
                        (
                            run_store.query_run_jobs(
                                run_id,
                                page=1,
                                page_size=500,
                                stage="all",
                                result_bucket="all",
                                sort="title_asc",
                            ).get("items")
                            or []
                        )
                    )
                }
            except (AttributeError, RuntimeError, ValueError):
                canonical_job_page = {}
        canonical_jobs_by_id = {
            str(row.get("run_job_id") or ""): row
            for row in canonical_job_page.get("items", [])
            if isinstance(row, dict) and str(row.get("run_job_id") or "").strip()
        }
        enriched_jobs = [
            {
                **job,
                **{
                    key: canonical_job[key]
                    for key in (
                        "rating",
                        "rating_contract_revision",
                        "capabilities",
                        "current_cv_version_id",
                    )
                    if key in canonical_job
                },
            }
            for job in enriched_jobs
            for canonical_job in [
                canonical_jobs_by_id.get(str(job.get("run_job_id") or ""), {})
            ]
        ]
    if not enriched_jobs:
        enriched_jobs = _fallback_enriched_rows_from_stage_artifacts(run)
    if not enriched_jobs:
        enriched_jobs = _fallback_enriched_rows_from_results_export(results_rows)
    scores_by_url = {
        str(row.get("job_url") or "").strip(): row
        for row in results_rows
        if str(row.get("job_url") or "").strip()
    }
    enriched_jobs = [
        {
            **job,
            **{
                key: scores_by_url[str(job.get("job_url") or "").strip()][key]
                for key in ("ai_score", "score_status")
                if str(job.get("job_url") or "").strip() in scores_by_url
                and key in scores_by_url[str(job.get("job_url") or "").strip()]
            },
        }
        for job in enriched_jobs
    ]
    enriched_jobs = _sort_enriched_rows(enriched_jobs, sort)
    enriched_jobs = [_with_required_skills_display(job) for job in enriched_jobs]
    filter_results = list_filter_results_for_run(run_id, client=client)
    if not filter_results:
        filter_results = _filter_results_fallback_from_stage_artifacts(run)
    filter_results_by_job_url = _index_rows_by_lookup_key(filter_results)
    enriched_job_urls = {
        lookup_key
        for job in enriched_jobs
        for lookup_key in _job_lookup_keys(job)
        if lookup_key
    }
    pre_enrichment_rejects = [
        row for row in filter_results
        if row.get("reasons") and not any(lookup_key in enriched_job_urls for lookup_key in _job_lookup_keys(row))
    ]
    pipeline_outcomes_by_job_url: dict[str, dict[str, Any]] = {}
    for row in results_rows:
        if not row.get("job_url"):
            continue
        outcome_surface = _pipeline_outcome_surface(row)
        outcome_payload = {
            **outcome_surface,
            "outcome": str((row.get("job_outcome") or {}).get("outcome") or ""),
            "status": _canonical_pipeline_outcome_status(row) or str(row.get("pipeline_status") or ""),
            "detail": _format_pipeline_outcome_detail(row) or ", ".join(str(value) for value in (row.get("reject_reasons") or [])),
        }
        for lookup_key in _job_lookup_keys(row):
            pipeline_outcomes_by_job_url[lookup_key] = outcome_payload
    for outcome_key, outcome_row in _legacy_pipeline_outcome_evidence_from_cv_generation_debug(run).items():
        existing = dict(pipeline_outcomes_by_job_url.get(outcome_key) or {})
        existing_status = str(existing.get("status") or "").strip()
        if existing and existing_status not in {"", "unknown_pipeline_state"}:
            continue
        pipeline_outcome_surface = _pipeline_outcome_surface(outcome_row)
        canonical_status = _canonical_pipeline_outcome_status(outcome_row)
        pipeline_outcomes_by_job_url[outcome_key] = {
            "status": canonical_status or existing_status,
            "label": pipeline_outcome_surface["label"],
            "badge_class": pipeline_outcome_surface["badge_class"],
            "detail": _format_pipeline_outcome_detail(outcome_row),
        }
    for outcome_key, outcome_row in _legacy_pipeline_outcome_evidence_from_stage_artifacts(run, filter_results).items():
        existing = dict(pipeline_outcomes_by_job_url.get(outcome_key) or {})
        existing_status = str(existing.get("status") or "").strip()
        if existing and existing_status not in {"", "unknown_pipeline_state"}:
            continue
        pipeline_outcome_surface = _pipeline_outcome_surface(outcome_row)
        canonical_status = _canonical_pipeline_outcome_status(outcome_row)
        pipeline_outcomes_by_job_url[outcome_key] = {
            "status": canonical_status or existing_status,
            "label": pipeline_outcome_surface["label"],
            "badge_class": pipeline_outcome_surface["badge_class"],
            "detail": _format_pipeline_outcome_detail(outcome_row),
        }
    for outcome_key, filter_row in filter_results_by_job_url.items():
        if dict(pipeline_outcomes_by_job_url.get(outcome_key) or {}):
            continue
        if filter_row.get("passed") is not False:
            continue
        outcome_row = {
            "pipeline_status": "rejected_after_enrichment",
            "reject_reasons": list(filter_row.get("reasons") or []),
        }
        pipeline_outcome_surface = _pipeline_outcome_surface(outcome_row)
        pipeline_outcomes_by_job_url[outcome_key] = {
            "status": "rejected_after_enrichment",
            "label": pipeline_outcome_surface["label"],
            "badge_class": pipeline_outcome_surface["badge_class"],
            "detail": _format_pipeline_outcome_detail(outcome_row),
        }
    for outcome_key, overlay_row in _pipeline_outcomes_overlay_from_hitl_review_actions(run).items():
        pipeline_outcomes_by_job_url[outcome_key] = overlay_row
    deduplicated_before_enrichment = [
        {
            "job_url": row.get("job_url"),
            "job_title": row.get("job_title"),
            "reasons": row.get("reject_reasons") or [],
        }
        for row in results_rows
        if row.get("pipeline_status") == "deduplicated_before_enrichment"
    ]

    enriched_passed_count = sum(
        1 for job in enriched_jobs
        if _lookup_row_by_lookup_key(filter_results_by_job_url, job).get("passed") is True
    )
    enriched_rejected_count = sum(
        1 for job in enriched_jobs
        if _lookup_row_by_lookup_key(filter_results_by_job_url, job).get("passed") is False
    )

    normalized_filter = str(filter_name or "all").strip().lower()
    if normalized_filter not in {"all", "passed", "rejected", "unknown"}:
        normalized_filter = "all"
    normalized_query = str(query or "").strip().lower()
    normalized_pipeline_outcomes = _normalize_pipeline_outcomes(pipeline_outcomes)

    pipeline_jobs = list(enriched_jobs)
    known_job_keys = {key for job in pipeline_jobs for key in _job_lookup_keys(job)}
    for row in results_rows:
        status = str(row.get("pipeline_status") or "").strip()
        row_keys = _job_lookup_keys(row)
        if status not in {"deduplicated_before_enrichment", "rejected_before_enrichment"} or any(key in known_job_keys for key in row_keys):
            continue
        pipeline_jobs.append(_with_required_skills_display({
            "job_url": row.get("job_url"),
            "title": row.get("job_title") or row.get("title") or row.get("job_url"),
            "required_skills": row.get("required_skills") if isinstance(row.get("required_skills"), list) else [],
        }))
        known_job_keys.update(row_keys)

    if normalized_stage == "all":
        outcome_labels = {
            "accepted": "Passed",
            "rejected": "Rejected",
            "skipped": "Skipped",
            "blocked": "Blocked",
            "held": "Held",
        }
        outcome_badges = {
            "accepted": "badge-success",
            "rejected": "badge-error",
            "skipped": "badge-warning",
            "blocked": "badge-warning",
            "held": "badge-warning",
        }
        for job in pipeline_jobs:
            canonical_job = canonical_jobs_by_id.get(str(job.get("run_job_id") or ""))
            if not canonical_job:
                continue
            outcome_code = str(
                canonical_job.get("outcome_code")
                or canonical_job.get("result_bucket")
                or ""
            ).strip()
            if not outcome_code:
                continue
            outcome_payload = {
                "outcome": outcome_code,
                "status": outcome_code,
                "label": outcome_labels.get(outcome_code, outcome_code.replace("_", " ").title()),
                "badge_class": outcome_badges.get(outcome_code, "badge-error"),
                "detail": str(canonical_job.get("reason_code") or "").strip(),
            }
            for lookup_key in _job_lookup_keys(job):
                pipeline_outcomes_by_job_url[lookup_key] = outcome_payload

    stage_scoped_rows: list[dict[str, Any]] = []
    for job in pipeline_jobs:
        filter_row = _lookup_row_by_lookup_key(filter_results_by_job_url, job)
        outcome_row = _lookup_row_by_lookup_key(pipeline_outcomes_by_job_url, job)
        included, passed, reason = _pipeline_stage_result(normalized_stage, filter_row, outcome_row)
        if not included:
            continue
        staged_job = dict(job)
        staged_job["stage_passed"] = passed
        staged_job["stage_outcome_reason"] = reason
        stage_scoped_rows.append(staged_job)

    filter_scoped_rows: list[dict[str, Any]] = []
    for job in stage_scoped_rows:
        filter_result = _lookup_row_by_lookup_key(filter_results_by_job_url, job)
        passed = job.get("stage_passed")
        raw_filter_passed = filter_result.get("passed")
        if normalized_filter == "passed" and passed is not True:
            continue
        if normalized_filter == "rejected" and passed is not False:
            continue
        if normalized_filter == "unknown" and raw_filter_passed is not None:
            continue
        if normalized_pipeline_outcomes:
            outcome_row = _lookup_row_by_lookup_key(pipeline_outcomes_by_job_url, job)
            outcome_status = str(outcome_row.get("status") or "").strip()
            if outcome_status and outcome_status not in normalized_pipeline_outcomes:
                continue
        filter_scoped_rows.append(job)

    stage_passed_count = sum(1 for job in stage_scoped_rows if job.get("stage_passed") is True)
    stage_rejected_count = sum(1 for job in stage_scoped_rows if job.get("stage_passed") is False)
    stage_skipped_count = sum(1 for job in stage_scoped_rows if job.get("stage_passed") is None)

    filtered_rows: list[dict[str, Any]] = []
    for job in filter_scoped_rows:
        if normalized_query:
            haystack = " ".join(
                str(job.get(field) or "").lower()
                for field in ("title", "domain", "job_family", "location_type", "seniority")
            )
            if normalized_query not in haystack:
                continue
        filtered_rows.append(job)

    nav_pager = _paginate_rows(filter_scoped_rows, page=page, page_size=page_size)
    pager = _paginate_rows(filtered_rows, page=page, page_size=page_size)
    visible_rows = []
    visible_source_rows = filtered_rows if include_all_rows else filtered_rows[pager["start"]:pager["end"]]
    for job in visible_source_rows:
        row = dict(job)
        alternative_id = str(row.get("raw_job_fingerprint") or "").strip()
        alternative = decision_feedback_alternatives.get(alternative_id)
        row["decision_feedback_alternative"] = alternative
        row["decision_rating"] = (
            effective_ratings.get((decision_episode_id, alternative_id), "unrated")
            if alternative is not None
            else None
        )
        row["filter_result_lookup_key"] = _best_lookup_key_for_row(
            row,
            filter_results_by_job_url,
        )
        filter_row = _lookup_row_by_lookup_key(filter_results_by_job_url, row)
        if not row.get("language_requirements") and isinstance(filter_row, dict):
            fit_factor_results = filter_row.get("fit_factor_results")
            language_fit = fit_factor_results.get("language_fit") if isinstance(fit_factor_results, dict) else None
            language_evaluation = language_fit.get("evaluation") if isinstance(language_fit, dict) else None
            language_evidence = language_evaluation.get("evidence") if isinstance(language_evaluation, dict) else None
            language_requirements = language_evidence.get("requirements") if isinstance(language_evidence, dict) else None
            if isinstance(language_requirements, list):
                row["language_requirements"] = language_requirements
        row["pipeline_outcome_lookup_key"] = _best_lookup_key_for_row(
            row,
            pipeline_outcomes_by_job_url,
            filter_results_by_job_url,
        )
        row["job_url_lookup_key"] = row["filter_result_lookup_key"] or row["pipeline_outcome_lookup_key"] or _best_lookup_key_for_row(
            row,
            pipeline_outcomes_by_job_url,
            filter_results_by_job_url,
        )
        run_job_id = str(row.get("run_job_id") or "").strip()
        if run_job_id:
            try:
                cv_versions = run_store.list_cv_versions(run_job_id)
            except Exception:
                cv_versions = []
            if cv_versions:
                row["cv_review_state"] = str(
                    cv_versions[0].get("review_state") or "none"
                )
        visible_rows.append(row)

    prev_url = None
    if nav_pager["current_page"] > 1:
        prev_url = _build_enriched_tab_url(
            run_id=run_id,
            stage=normalized_stage,
            page=nav_pager["current_page"] - 1,
            page_size=page_size,
            filter_name=normalized_filter,
            query=query,
            sort=sort,
            pipeline_outcomes=normalized_pipeline_outcomes,
        )
    next_url = None
    if nav_pager["current_page"] < nav_pager["total_pages"]:
        next_url = _build_enriched_tab_url(
            run_id=run_id,
            stage=normalized_stage,
            page=nav_pager["current_page"] + 1,
            page_size=page_size,
            filter_name=normalized_filter,
            query=query,
            sort=sort,
            pipeline_outcomes=normalized_pipeline_outcomes,
        )
    page_numbers: list[dict[str, Any]] = []
    previous_page_number = 0
    for page_number in sorted({
        1,
        nav_pager["current_page"] - 1,
        nav_pager["current_page"],
        nav_pager["current_page"] + 1,
        nav_pager["total_pages"],
    }):
        if not 1 <= page_number <= nav_pager["total_pages"]:
            continue
        if page_number - previous_page_number > 1:
            page_numbers.append({"label": "…", "url": None, "current": False})
        page_numbers.append({
            "label": str(page_number),
            "url": _build_enriched_tab_url(
                run_id=run_id,
                stage=normalized_stage,
                page=page_number,
                page_size=page_size,
                filter_name=normalized_filter,
                query=query,
                sort=sort,
                pipeline_outcomes=normalized_pipeline_outcomes,
            ),
            "current": page_number == nav_pager["current_page"],
        })
        previous_page_number = page_number
    download_url = (
        f"/admin/runs/{run_id}/enriched/export-filtered.zip?"
        + urlencode(
            [
                ("stage", normalized_stage),
                ("filter_name", normalized_filter),
                ("sort", sort),
                ("q", query),
                *[("pipeline_outcome", value) for value in normalized_pipeline_outcomes],
            ],
            doseq=True,
        )
    )

    return {
        "run": run,
        "enriched_stage": normalized_stage,
        "enriched_sort": sort,
        "enriched_stage_options": (
            ("all", "All Jobs"),
            ("enrichment", "Enrichment"),
            ("screening", "Screening"),
            ("shortlisting", "Shortlisting"),
            ("ranking", "Ranking"),
            ("cv-generation", "CV Generation"),
        ),
        "enriched_jobs": visible_rows,
        "filter_results_by_job_url": filter_results_by_job_url,
        "pipeline_outcomes_by_job_url": pipeline_outcomes_by_job_url,
        "pre_enrichment_rejects": pre_enrichment_rejects,
        "deduplicated_before_enrichment": deduplicated_before_enrichment,
        "enriched_passed_count": enriched_passed_count,
        "enriched_rejected_count": enriched_rejected_count,
        "enriched_total_count": len(enriched_jobs),
        "enriched_evaluated_count": len(stage_scoped_rows),
        "enriched_stage_passed_count": stage_passed_count,
        "enriched_stage_rejected_count": stage_rejected_count,
        "enriched_skipped_count": stage_skipped_count,
        "enriched_filtered_total_count": pager["total"],
        "enriched_filtered_run_job_ids": [
            str(job.get("run_job_id"))
            for job in filtered_rows
            if str(job.get("run_job_id") or "").strip()
        ],
        "enriched_current_page": nav_pager["current_page"],
        "enriched_total_pages": nav_pager["total_pages"],
        "enriched_page_size": page_size,
        "enriched_page_start": pager["start"] + 1 if pager["total"] else 0,
        "enriched_page_end": pager["end"],
        "enriched_filter": normalized_filter,
        "enriched_query": query,
        "enriched_selected_pipeline_outcomes": normalized_pipeline_outcomes,
        "enriched_pipeline_outcome_options": _pipeline_outcome_options(),
        "enriched_has_prev": nav_pager["current_page"] > 1,
        "enriched_has_next": nav_pager["current_page"] < nav_pager["total_pages"],
        "enriched_prev_url": prev_url,
        "enriched_next_url": next_url,
        "enriched_page_numbers": page_numbers,
        "enriched_download_url": download_url,
        "decision_feedback_available": decision_feedback_source is not None,
        "decision_feedback_scale_version": str((decision_feedback_source or {}).get("rating_scale_version") or ""),
        "decision_feedback_source_fingerprint": str((decision_feedback_source or {}).get("source_stage_artifact_fingerprint") or ""),
        "decision_feedback_return_to": _build_enriched_tab_url(
            run_id=run_id,
            stage=normalized_stage,
            page=nav_pager["current_page"],
            page_size=page_size,
            filter_name=normalized_filter,
            query=query,
            sort=sort,
            pipeline_outcomes=normalized_pipeline_outcomes,
        ),
    }

def _timeline_human_job_label(job_url: str) -> str:
    normalized_url = str(job_url or "").strip()
    if not normalized_url:
        return "View Job"
    try:
        parsed = urlparse(normalized_url)
    except Exception:
        return normalized_url
    slug = str(parsed.path or "").rstrip("/").split("/")[-1]
    slug = unquote(slug)
    if not slug:
        return normalized_url
    slug = re.sub(r"-\d+$", "", slug)
    title_slug = slug
    company_slug = ""
    if "-at-" in slug:
        title_slug, company_slug = slug.rsplit("-at-", 1)
    title_slug = title_slug.strip("-")
    company_slug = company_slug.strip("-")
    suffix_patterns = {
        "-m-f-d": " (m/f/d)",
        "-m-f-x": " (m/f/x)",
        "-m-w-d": " (m/w/d)",
        "-w-m-d": " (w/m/d)",
        "-f-m-d": " (f/m/d)",
    }
    suffix = ""
    lowered_title = title_slug.lower()
    for pattern, normalized_suffix in suffix_patterns.items():
        if lowered_title.endswith(pattern):
            title_slug = title_slug[: -len(pattern)]
            suffix = normalized_suffix
            break
    title_tokens = [token for token in title_slug.split("-") if token]
    company_tokens = [token for token in company_slug.split("-") if token]
    title_label = " ".join(token.capitalize() for token in title_tokens).strip() or "View Job"
    company_label = " ".join(token.capitalize() for token in company_tokens).strip()
    if suffix:
        title_label = f"{title_label}{suffix}"
    if company_label:
        return f"{title_label} ({company_label})"
    return title_label

def _timeline_job_link_html(job_url: str) -> str | None:
    normalized_url = str(job_url or "").strip()
    if not normalized_url:
        return None
    label = _timeline_human_job_label(normalized_url)
    return (
        f"<a href=\"{html.escape(normalized_url, quote=True)}\" "
        f"target=\"_blank\" rel=\"noopener noreferrer\">{html.escape(label)}</a>"
    )

def _timeline_semantic_outcome(event: RunEvent, payload: dict[str, Any]) -> str:
    stage = str(event.stage or "").strip()
    deterministic_outcome = str(payload.get("deterministic_outcome") or "").strip().lower()
    stage_owned_subreason = str(payload.get("stage_owned_subreason") or "").strip().lower()
    if stage in {"layer4_cv_validation_failed", "cv_validation_failed"}:
        if deterministic_outcome == "rejected" and stage_owned_subreason == "validation_failed":
            return "expected_rejection"
        return "unexpected_failure"
    if stage_owned_subreason == "review_required" or deterministic_outcome == "review_required":
        return "requires_review"
    if stage in {"pipeline_complete", "pipeline_compute_complete"}:
        return "summary"
    return "normal_progress"
def _timeline_stage_summary_message(
    event: RunEvent,
    stage_artifacts_by_id: dict[str, dict[str, Any]],
) -> str:
    payload = _event_payload(event)
    def _format_message(prefix: str, fields: list[tuple[str, Any]]) -> str:
        compact_fields: list[tuple[str, Any]] = []
        for label, value in fields:
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            compact_fields.append((label, value))
        if not compact_fields:
            return f"{prefix}."
        details = ", ".join(f"{label} {value}" for label, value in compact_fields)
        return f"{prefix}: {details}."

    def _resolve_concurrency_value(*values: Any) -> str | None:
        for value in values:
            if value is None:
                continue
            try:
                return str(max(1, int(value)))
            except (TypeError, ValueError):
                continue
        return None
    if event.stage == "enrich_heartbeat":
        phase = str(payload.get("phase") or "").strip()
        fresh_total = payload.get("fresh_jobs_total")
        reused_total = payload.get("reused_jobs_total")
        concurrency = _resolve_concurrency_value(
            payload.get("enrich_concurrency_effective"),
            payload.get("concurrency_effective"),
            payload.get("configured_concurrency"),
        )
        if phase in {"work_start", "batch_start"}:
            return _format_message(
                "Enrich starting",
                [
                    ("fresh", fresh_total),
                    ("reused", reused_total),
                    ("concurrency", concurrency),
                ],
            )
        if phase in {"work_progress", "batch_progress"}:
            return _format_message(
                "Enrich in progress",
                [
                    ("fresh", fresh_total),
                    ("reused", reused_total),
                    ("concurrency", concurrency),
                ],
            )
        if phase in {"work_done", "batch_done"}:
            fresh_rows_total = payload.get("fresh_rows_total")
            return _format_message(
                "Enrich complete",
                [
                    ("fresh rows", fresh_rows_total),
                    ("fresh", fresh_total),
                    ("reused", reused_total),
                    ("concurrency", concurrency),
                ],
            )
        return _format_message("Enrich in progress", [("concurrency", concurrency)])
    raw_payload_output = payload.get("output_snapshot")
    payload_output: dict[str, Any] = (
        dict(raw_payload_output)
        if isinstance(raw_payload_output, dict)
        else {}
    )
    if event.stage == "layer4_cv_analysis_invoked":
        ranked_jobs = payload_output.get("ranked_jobs", payload.get("ranked_jobs"))
        cv_analysis_concurrency = _resolve_concurrency_value(
            payload_output.get("cv_analysis_concurrency_effective"),
            payload_output.get("cv_analysis_concurrency_configured"),
            payload.get("cv_analysis_concurrency_effective"),
            payload.get("cv_analysis_concurrency_configured"),
        )
        details = []
        if ranked_jobs is not None:
            details.append(f"{ranked_jobs} ranked job(s)")
        if cv_analysis_concurrency is not None:
            details.append(f"concurrency {cv_analysis_concurrency}")
        if details:
            return f"CV analysis invoked: {', '.join(details)}"
    if event.stage == "layer4_cv_generation_started":
        cv_generation_concurrency = _resolve_concurrency_value(
            payload_output.get("cv_generation_concurrency_effective"),
            payload_output.get("configured_concurrency"),
        )
        match = re.search(r"\[item\s+(\d+)/(\d+)\]", str(event.message or ""), flags=re.IGNORECASE)
        item_index = match.group(1) if match else None
        item_total = match.group(2) if match else None
        job_url = str(payload.get("job_url") or "").strip()
        if not job_url:
            match_url = re.search(r"for\s+(https?://\S+)", str(event.message or ""))
            if match_url:
                job_url = match_url.group(1).rstrip(").,")
        return _format_message(
            "CV generation started",
            [
                ("item", f"{item_index}/{item_total}" if item_index and item_total else None),
                ("job", job_url or None),
                ("concurrency", cv_generation_concurrency),
            ],
        )
    if event.stage == "layer4_cv_generation_result":
        cv_generation_concurrency = _resolve_concurrency_value(
            payload_output.get("cv_generation_concurrency_effective"),
            payload_output.get("configured_concurrency"),
        )
        outcome_match = re.search(r":\s*([a-z_]+)\s*(?:\(concurrency=|\Z)", str(event.message or ""), flags=re.IGNORECASE)
        outcome = outcome_match.group(1).replace("_", " ") if outcome_match else None
        if not outcome:
            raw_outcome = str(payload.get("deterministic_outcome") or payload_output.get("status") or "").strip()
            outcome = raw_outcome.replace("_", " ") if raw_outcome else None
        reuse_status = str(
            payload_output.get("reuse_status")
            or payload_output.get("reuse_status_flat")
            or ""
        ).strip().lower()
        cache_label = None
        compute_label = None
        reused_cv_version_id = str(payload_output.get("reused_cv_version_id") or "").strip()
        if not reuse_status:
            # Backward-compatible default for older/missing payload fields:
            # if a source version exists we reused, otherwise treat as fresh compute.
            reuse_status = "reused_exact_match" if reused_cv_version_id else "fresh_compute"
        if reuse_status == "reused_exact_match":
            cache_label = "hit (exact)"
            compute_label = "reused"
        elif reuse_status == "fresh_compute":
            cache_label = "miss"
            compute_label = "fresh"
        reason_code = str(payload_output.get("review_required_reason_code") or "").strip()
        validation_evidence_fingerprint = str(payload_output.get("validation_evidence_fingerprint") or "").strip()
        job_url = str(payload.get("job_url") or "").strip()
        if not job_url:
            match_url = re.search(r"for\s+(https?://\S+)", str(event.message or ""))
            if match_url:
                job_url = match_url.group(1).rstrip(").,")
        return _format_message(
            "CV generation result",
            [
                ("job", job_url or None),
                ("outcome", outcome),
                ("cache", cache_label),
                ("compute", compute_label),
                ("reason", reason_code or None),
                ("evidence fp", validation_evidence_fingerprint[:12] if validation_evidence_fingerprint else None),
                ("source version", reused_cv_version_id or None),
                ("concurrency", cv_generation_concurrency),
            ],
        )
    if event.stage == "layer4_cv_generation_reused":
        cv_generation_concurrency = _resolve_concurrency_value(
            payload_output.get("cv_generation_concurrency_effective"),
            payload_output.get("configured_concurrency"),
        )
        reused_cv_version_id = str(payload_output.get("reused_cv_version_id") or "").strip()
        job_url = str(payload.get("job_url") or "").strip()
        return _format_message(
            "CV generation reused",
            [
                ("job", job_url or None),
                ("source version", reused_cv_version_id or None),
                ("concurrency", cv_generation_concurrency),
            ],
        )
    if event.stage == "synonym_proposal_triage_completed":
        return _format_message(
            "Synonym triage complete",
            [
                ("scope", "proposals"),
                ("triaged", payload.get("triaged_count")),
                ("reused", payload.get("reused_count")),
                ("fallback", payload.get("fallback_count")),
                ("skipped", payload.get("skipped_count")),
                ("failed", payload.get("failed_count")),
            ],
        )
    if event.stage == "synonym_proposal_auto_apply_completed":
        return _format_message(
            "Synonym auto-apply complete",
            [
                ("scope", "proposals"),
                ("applied", payload.get("applied_count")),
                ("skipped", payload.get("skipped_count")),
                ("failed", payload.get("failed_count")),
            ],
        )
    if event.stage == "cv_review_batch_action":
        return _format_message(
            "CV review batch decision",
            [
                ("action", payload.get("action")),
                ("applied", payload.get("applied")),
                ("skipped", payload.get("skipped")),
                ("failed", payload.get("failed")),
            ],
        )
    if event.stage == "cv_review_required":
        return _format_message(
            "Review required",
            [
                ("review-required items pending operator action", payload.get("review_required_total")),
                ("auto-accepted", payload.get("auto_accepted")),
            ],
        )
    if event.stage == "cv_review_completed":
        return _format_message(
            "CV review complete",
            [
                ("resolved", payload.get("resolved_count")),
                ("run marked succeeded", payload.get("run_marked_succeeded")),
            ],
        )
    stage_id = timeline_stage_download_for_event(event.stage)
    if not stage_id:
        return event.message
    artifact = stage_artifacts_by_id.get(stage_id) or {}
    raw_outputs = artifact.get("output_counts")
    outputs: dict[str, Any] = dict(raw_outputs) if isinstance(raw_outputs, dict) else {}
    raw_decision = artifact.get("decision_summary")
    decision: dict[str, Any] = dict(raw_decision) if isinstance(raw_decision, dict) else {}
    if event.stage == "layer1_normalize":
        kept = outputs.get("normalized_jobs")
        raw_jobs = outputs.get("raw_jobs") or decision.get("raw_jobs")
        removed = outputs.get("deduplicated_jobs")
        if kept is not None and removed is not None:
            raw_label = f" of {raw_jobs}" if raw_jobs is not None else ""
            return f"Normalize complete: kept {kept}{raw_label} jobs, removed {removed} duplicate(s)"
    if event.stage == "layer1_jobs":
        enriched = outputs.get("enriched_jobs")
        rejected = outputs.get("pre_enrichment_rejected_jobs")
        fresh = decision.get("fresh_rows")
        reused = decision.get("reused_rows")
        details = []
        if enriched is not None:
            details.append(f"{enriched} enriched")
        if rejected is not None:
            details.append(f"{rejected} rejected before enrich")
        if fresh is not None:
            details.append(f"fresh {fresh}")
        if reused is not None:
            details.append(f"reused {reused}")
        if details:
            return _format_message(
                "Enrich complete",
                [
                    ("enriched", enriched),
                    ("rejected before enrich", rejected),
                    ("fresh", fresh),
                    ("reused", reused),
                ],
            )
        # Fallback when stage artifacts are absent: normalize legacy inline metrics.
        raw_message = str(event.message or "")
        fresh_match = re.search(r"\bfresh\s*=\s*(\d+)", raw_message, flags=re.IGNORECASE)
        reused_match = re.search(r"\breused\s*=\s*(\d+)", raw_message, flags=re.IGNORECASE)
        if fresh_match or reused_match:
            return _format_message(
                "Enrich complete",
                [
                    ("enriched", enriched),
                    ("rejected before enrich", rejected),
                    ("fresh", int(fresh_match.group(1)) if fresh_match else None),
                    ("reused", int(reused_match.group(1)) if reused_match else None),
                ],
            )
    if event.stage == "layer3_filter":
        passed = outputs.get("passed_jobs")
        rejected = outputs.get("candidate_filter_rejected_jobs")
        if passed is not None and rejected is not None:
            return f"Rule filter complete: {passed} passed, {rejected} rejected"
    if event.stage == "layer3_shortlist":
        shortlisted = outputs.get("shortlisted_jobs") or outputs.get("scoring_shortlist_jobs")
        audit_rows = outputs.get("audit_rows")
        details = []
        if shortlisted is not None:
            details.append(f"{shortlisted} shortlisted")
        if audit_rows is not None:
            details.append(f"{audit_rows} audit rows")
        if details:
            return _format_message(
                "Shortlist complete",
                [
                    ("shortlisted", shortlisted),
                    ("audit rows", audit_rows),
                ],
            )
    if event.stage == "layer3_ranking":
        ranked = outputs.get("ranked_jobs")
        ranking_concurrency = _resolve_concurrency_value(
            payload_output.get("ranking_concurrency_effective"),
            outputs.get("ranking_concurrency_effective"),
        )
        raw_distribution = decision.get("label_distribution")
        distribution: dict[str, Any] = dict(raw_distribution) if isinstance(raw_distribution, dict) else {}
        raw_reuse_metrics = decision.get("reuse_metrics")
        reuse_metrics: dict[str, Any] = dict(raw_reuse_metrics) if isinstance(raw_reuse_metrics, dict) else {}
        if not reuse_metrics:
            output_summary = dict(payload_output.get("cv_analysis_decision_summary") or {})
            candidate = output_summary.get("reuse_metrics")
            if isinstance(candidate, dict):
                reuse_metrics = dict(candidate)
        if not reuse_metrics:
            output_summary = dict(payload_output.get("ranking_decision_summary") or {})
            candidate = output_summary.get("reuse_metrics")
            if isinstance(candidate, dict):
                reuse_metrics = dict(candidate)
        if not reuse_metrics:
            fallback_reused = payload_output.get("reused_ai_scores")
            fallback_fresh = payload_output.get("fresh_ai_scores")
            if fallback_reused is not None or fallback_fresh is not None:
                reuse_metrics = {
                    "reused_ai_scores": fallback_reused,
                    "fresh_ai_scores": fallback_fresh,
                }
        details = []
        if ranked is not None:
            details.append(f"{ranked} ranked")
        if ranking_concurrency is not None:
            details.append(f"concurrency {ranking_concurrency}")
        for key, label in (("strong_count", "strong"), ("stretch_count", "stretch"), ("skip_count", "skip")):
            count = distribution.get(key)
            if count is not None:
                details.append(f"{label} {count}")
        if details:
            return _format_message(
                "Ranking complete",
                [
                    ("ranked", ranked),
                    ("concurrency", ranking_concurrency),
                    ("strong", distribution.get("strong_count")),
                    ("stretch", distribution.get("stretch_count")),
                    ("skip", distribution.get("skip_count")),
                    ("reused", reuse_metrics.get("reused_ai_scores")),
                    ("fresh", reuse_metrics.get("fresh_ai_scores")),
                ],
            )
    if event.stage == "layer3_ai_score":
        ai_scored = payload_output.get("ai_scored_jobs")
        ranking_concurrency = _resolve_concurrency_value(payload_output.get("ranking_concurrency_effective"))
        details = []
        if ai_scored is not None:
            details.append(f"{ai_scored} jobs")
        if ranking_concurrency is not None:
            details.append(f"concurrency {ranking_concurrency}")
        if details:
            return _format_message(
                "AI scored",
                [
                    ("jobs", ai_scored),
                    ("concurrency", ranking_concurrency),
                ],
            )
    if event.stage == "layer4_cv_analysis":
        ready = outputs.get("ready_for_generation", payload_output.get("ready_for_generation"))
        blocked = outputs.get("blocked_by_reranker_fit", payload_output.get("blocked_by_reranker_fit"))
        skipped = outputs.get("skipped_fit_gate", payload_output.get("skipped_fit_gate"))
        failed = outputs.get("analysis_failed", payload_output.get("analysis_failed"))
        cv_analysis_concurrency = _resolve_concurrency_value(
            payload_output.get("cv_analysis_concurrency_effective"),
            outputs.get("cv_analysis_concurrency_effective"),
        )
        raw_reuse_metrics = decision.get("reuse_metrics")
        reuse_metrics: dict[str, Any] = dict(raw_reuse_metrics) if isinstance(raw_reuse_metrics, dict) else {}
        if not reuse_metrics:
            fallback_reused = payload_output.get("reused_analysis_rows")
            fallback_fresh = payload_output.get("fresh_analysis_rows")
            if fallback_reused is not None or fallback_fresh is not None:
                reuse_metrics = {
                    "reused_analysis_rows": fallback_reused,
                    "fresh_analysis_rows": fallback_fresh,
                }
        if ready is not None and blocked is not None and skipped is not None and failed is not None:
            details: list[tuple[str, Any]] = [
                ("ready", ready),
                ("blocked", blocked),
                ("skipped", skipped),
                ("failed", failed),
                ("reused", reuse_metrics.get("reused_analysis_rows")),
                ("fresh", reuse_metrics.get("fresh_analysis_rows")),
            ]
            if cv_analysis_concurrency is not None:
                details.append(("concurrency", cv_analysis_concurrency))
            return _format_message(
                "CV analysis complete",
                details,
            )
    if event.stage == "layer4_cv_validation_failed":
        job_url = str(payload.get("job_url") or "").strip()
        semantic_outcome = _timeline_semantic_outcome(event, payload)
        if semantic_outcome == "expected_rejection":
            qualifier = "expected policy rejection"
        else:
            qualifier = "unexpected; investigate"
        if job_url:
            return f"CV validation failed ({qualifier}) for {job_url}"
        return f"CV validation failed ({qualifier})"
    if event.stage in {"pipeline_complete", "pipeline_compute_complete"}:
        accepted = outputs.get("accepted")
        review_required = outputs.get("review_required")
        validation_failed = outputs.get("validation_failed")
        generation_failed = outputs.get("generation_failed")
        persistence_failed = outputs.get("persistence_failed")
        reused_cv_generation = None
        fresh_cv_generation = None
        if accepted is None:
            accepted = payload_output.get("quality_summary", {}).get("acceptance_review_failure", {}).get("accepted")
        if review_required is None:
            review_required = payload_output.get("quality_summary", {}).get("acceptance_review_failure", {}).get("review_required")
        if validation_failed is None:
            validation_failed = payload_output.get("quality_summary", {}).get("acceptance_review_failure", {}).get("validation_failed")
        if generation_failed is None:
            generation_failed = payload_output.get("quality_summary", {}).get("acceptance_review_failure", {}).get("generation_failed")
        if persistence_failed is None:
            persistence_failed = payload_output.get("quality_summary", {}).get("acceptance_review_failure", {}).get("persistence_failed")
        late_stage_reuse_metrics = payload_output.get("late_stage_reuse_metrics")
        if isinstance(late_stage_reuse_metrics, dict):
            cv_generation_metrics = late_stage_reuse_metrics.get("cv_generation")
            if isinstance(cv_generation_metrics, dict):
                reused_cv_generation = cv_generation_metrics.get("reused_rows")
                fresh_cv_generation = cv_generation_metrics.get("fresh_rows")
        details = []
        if accepted is not None:
            details.append(f"{accepted} accepted")
        if review_required is not None:
            details.append(f"{review_required} review required")
        if validation_failed is not None:
            details.append(f"{validation_failed} validation failed")
        if generation_failed is not None:
            details.append(f"{generation_failed} generation failed")
        if persistence_failed is not None:
            details.append(f"{persistence_failed} persistence failed")
        if reused_cv_generation is not None:
            details.append(f"{reused_cv_generation} reused")
        if fresh_cv_generation is not None:
            details.append(f"{fresh_cv_generation} fresh")
        if details:
            return f"CV generation complete: {', '.join(details)}"
    return event.message

def _timeline_stage_summary_message_html(
    event: RunEvent,
    *,
    message_text: str,
) -> str | None:
    payload = _event_payload(event)
    raw_payload_output = payload.get("output_snapshot")
    payload_output: dict[str, Any] = (
        dict(raw_payload_output)
        if isinstance(raw_payload_output, dict)
        else {}
    )
    job_url = str(payload.get("job_url") or "").strip()
    if not job_url:
        match_url = re.search(r"job\s+(https?://\S+)", str(message_text or ""))
        if match_url:
            job_url = match_url.group(1).rstrip(").,")
    job_link = _timeline_job_link_html(job_url)
    if event.stage == "layer4_cv_generation_started" and job_link:
        item_match = re.search(r"item\s+(\d+/\d+)", str(message_text or ""), flags=re.IGNORECASE)
        concurrency_match = re.search(r"concurrency\s+(\d+)", str(message_text or ""), flags=re.IGNORECASE)
        item_value = item_match.group(1) if item_match else None
        concurrency_value = concurrency_match.group(1) if concurrency_match else None
        details: list[str] = []
        if item_value:
            details.append(f"item {html.escape(item_value)}")
        details.append(f"job {job_link}")
        if concurrency_value:
            details.append(f"concurrency {html.escape(concurrency_value)}")
        return f"CV generation started: {', '.join(details)}."
    if event.stage == "layer4_cv_generation_result" and job_link:
        outcome_match = re.search(r"outcome\s+([^,]+)", str(message_text or ""), flags=re.IGNORECASE)
        cache_match = re.search(r"cache\s+([^,]+)", str(message_text or ""), flags=re.IGNORECASE)
        compute_match = re.search(r"compute\s+([^,]+)", str(message_text or ""), flags=re.IGNORECASE)
        reason_match = re.search(r"reason\s+([^,]+)", str(message_text or ""), flags=re.IGNORECASE)
        source_version = str(payload_output.get("reused_cv_version_id") or "").strip()
        concurrency_match = re.search(r"concurrency\s+(\d+)", str(message_text or ""), flags=re.IGNORECASE)
        details: list[str] = [f"job {job_link}"]
        if outcome_match:
            details.append(f"outcome {html.escape(outcome_match.group(1).strip())}")
        if cache_match:
            details.append(f"cache {html.escape(cache_match.group(1).strip())}")
        if compute_match:
            details.append(f"compute {html.escape(compute_match.group(1).strip())}")
        if reason_match:
            details.append(f"reason {html.escape(reason_match.group(1).strip())}")
        if source_version:
            details.append(f"source version <code>{html.escape(source_version)}</code>")
        if concurrency_match:
            details.append(f"concurrency {html.escape(concurrency_match.group(1))}")
        return f"CV generation result: {', '.join(details)}."
    return None

def _collapse_timeline_noise(events: list[RunEvent]) -> list[tuple[RunEvent, int]]:
    """Collapse repeated informational noise rows."""
    def _timeline_noise_fingerprint(event: RunEvent) -> tuple[str, str, str]:
        stage = str(event.stage or "").strip()
        level = str(event.level or "").strip().lower()
        message = str(event.message or "").strip()
        if stage == "enrich_heartbeat":
            payload = _event_payload(event)
            phase = str(payload.get("phase") or "").strip()
            if not phase:
                return (stage, level, "Enrich in progress")
            enrich_concurrency = payload.get("enrich_concurrency_effective")
            heartbeat_interval = payload.get("heartbeat_interval_secs")
            fresh_jobs_total = payload.get("fresh_jobs_total")
            reused_jobs_total = payload.get("reused_jobs_total")
            fresh_rows_total = payload.get("fresh_rows_total")
            return (
                stage,
                level,
                _stable_sha256_json(
                    {
                        "phase": phase,
                        "fresh_jobs_total": fresh_jobs_total,
                        "reused_jobs_total": reused_jobs_total,
                        "fresh_rows_total": fresh_rows_total,
                        "heartbeat_interval_secs": heartbeat_interval,
                        "enrich_concurrency_effective": enrich_concurrency,
                    }
                ),
            )
        return (stage, level, message)

    collapsed: list[tuple[RunEvent, int]] = []
    last_triage_fingerprint: str | None = None
    last_triage_index: int | None = None
    for event in events:
        stage = str(event.stage or "").strip()
        fingerprint = _timeline_noise_fingerprint(event)
        if collapsed and stage != "synonym_proposal_triage_completed":
            prev_event, prev_count = collapsed[-1]
            if fingerprint == _timeline_noise_fingerprint(prev_event):
                collapsed[-1] = (prev_event, prev_count + 1)
                if stage == "synonym_proposal_triage_completed":
                    last_triage_index = len(collapsed) - 1
                continue
        if stage == "synonym_proposal_triage_completed":
            payload = _event_payload(event)
            fingerprint = _stable_sha256_json(
                {
                    "triaged_count": payload.get("triaged_count"),
                    "reused_count": payload.get("reused_count"),
                    "fresh_count": payload.get("fresh_count"),
                    "fallback_count": payload.get("fallback_count"),
                    "skipped_count": payload.get("skipped_count"),
                    "failed_count": payload.get("failed_count"),
                    "reuse_reason": payload.get("reuse_reason"),
                    "provider": payload.get("provider"),
                    "model": payload.get("model"),
                    "wire_api": payload.get("wire_api"),
                }
            )
            if last_triage_fingerprint == fingerprint:
                if last_triage_index is not None:
                    kept_event, repeat_count = collapsed[last_triage_index]
                    collapsed[last_triage_index] = (kept_event, repeat_count + 1)
                continue
            last_triage_fingerprint = fingerprint
            collapsed.append((event, 1))
            last_triage_index = len(collapsed) - 1
        else:
            last_triage_fingerprint = None
            last_triage_index = None
            collapsed.append((event, 1))
    return collapsed


def _timeline_show_repeat_suffix(event: RunEvent) -> bool:
    """Keep primary timeline message invariant for repeatable progress pulses."""
    stage = str(event.stage or "").strip()
    if stage == "enrich_heartbeat":
        return False
    return True


def _dedupe_timeline_semantic_overlaps(
    collapsed_events: list[tuple[RunEvent, int]],
) -> list[tuple[RunEvent, int]]:
    """Drop duplicate semantic rows when heartbeat completion is mirrored by stage completion."""
    if not collapsed_events:
        return []
    reused_result_keys: set[tuple[str, str]] = set()
    deduped: list[tuple[RunEvent, int]] = []
    for event, repeat_count in collapsed_events:
        stage = str(event.stage or "").strip()
        payload = _event_payload(event)
        output_snapshot = payload.get("output_snapshot")
        outputs = dict(output_snapshot) if isinstance(output_snapshot, dict) else {}
        job_url = str(payload.get("job_url") or "").strip()
        reused_source_id = str(outputs.get("reused_cv_version_id") or "").strip()
        if (
            stage == "layer4_cv_generation_result"
            and str(outputs.get("reuse_status") or "").strip().lower() == "reused_exact_match"
            and job_url
        ):
            reused_result_keys.add((job_url, reused_source_id))
        if stage == "layer4_cv_generation_reused" and job_url:
            if (job_url, reused_source_id) in reused_result_keys:
                continue
        if deduped and stage == "layer1_jobs":
            prev_event, _prev_repeat_count = deduped[-1]
            prev_stage = str(prev_event.stage or "").strip()
            if prev_stage == "enrich_heartbeat":
                prev_payload = _event_payload(prev_event)
                prev_phase = str(prev_payload.get("phase") or "").strip()
                if prev_phase in {"work_done", "batch_done"}:
                    prev_fresh = prev_payload.get("fresh_jobs_total")
                    prev_reused = prev_payload.get("reused_jobs_total")
                    current_fresh = outputs.get("fresh_rows")
                    current_reused = outputs.get("reused_rows")
                    if prev_fresh == current_fresh and prev_reused == current_reused:
                        deduped.pop()
        deduped.append((event, repeat_count))
    return deduped





class CompanyCatalogTrackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    catalog_id: str

    @field_validator("catalog_id")
    @classmethod
    def normalize_catalog_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("catalog_id is required")
        return normalized


class TriggerRequest(BaseModel):
    source_mode: Literal["path", "scanner"] = "path"
    jobs_path: str = "data/sample_jobs.json"
    provider: str = "auto"
    company_name: str = ""
    careers_url: str = ""
    keywords: tuple[str, ...] = ()
    max_jobs: int = 50
    timeout_seconds: int = 60
    config_path: str = ".env.yaml"
    triggered_by: str = "admin"
    config_overrides: dict[str, Any] = {}
    run_mode: str = "run_all"
    source_run_id: str | None = None
    reuse_run: bool = False
    start_stage: str | None = None
    stop_after_stage: str | None = None

    @field_validator("jobs_path")
    @classmethod
    def jobs_path_not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("jobs_path must not be empty")
        return v

    @field_validator("run_mode")
    @classmethod
    def run_mode_supported(cls, v: str) -> str:
        normalized = str(v or "").strip()
        if normalized not in {"run_all", "manual_staged", "stage_replay"}:
            raise ValueError("run_mode must be 'run_all', 'manual_staged', or 'stage_replay'")
        return normalized

class SettingUpdate(BaseModel):
    value: Any
    updated_by: str = "admin"


class PipelineSettingsPatch(BaseModel):
    changes: dict[str, Any]
    updated_by: str = "admin"
    expected_revision: str | None = None


class PipelineSettingsReset(BaseModel):
    keys: list[str]
    updated_by: str = "admin"
    expected_revision: str | None = None


class DeleteArchivedRunsPreviewRequest(BaseModel):
    run_ids: list[str]

    @field_validator("run_ids")
    @classmethod
    def run_ids_required(cls, values: list[str]) -> list[str]:
        run_ids = list(dict.fromkeys(str(value or "").strip() for value in values))
        run_ids = [run_id for run_id in run_ids if run_id]
        if not run_ids:
            raise ValueError("run_ids must include at least one run id")
        return run_ids

class DeleteArchivedRunsRequest(DeleteArchivedRunsPreviewRequest):
    preview_revision: str


class CandidateProfileLifecycleRequest(BaseModel):
    expected_revision: int


class CandidateProfileUpdateRequest(BaseModel):
    canonical: dict[str, Any]
    expected_revision: int
    profile_name: str | None = None


class CandidateProfileFailure(BaseModel):
    code: str
    message: str
    details: str | None = None


class CandidateProfileCapabilities(BaseModel):
    inspect: bool
    archive: bool
    restore: bool
    delete: bool = False
    use_for_run: bool


class CandidateProfileInput(BaseModel):
    original_filename: str
    checksum: str
    byte_length: int
    media_type: str


class CandidateProfileOverview(BaseModel):
    model_config = {"extra": "allow"}


class CandidateProfileRelatedRun(BaseModel):
    run_id: str
    run_name: str
    backend_status: str
    created_at: str


class CandidateProfileResource(BaseModel):
    profile_id: str
    profile_name: str | None
    display_name: str
    original_filename: str
    creation_status: Literal["succeeded", "failed"]
    lifecycle: Literal["active", "archived"]
    created_at: str
    updated_at: str
    archived_at: str | None
    profile_revision_id: str | None
    failure: CandidateProfileFailure | None
    related_run_count: int
    capabilities: CandidateProfileCapabilities
    revision: int
    overview: CandidateProfileOverview | None = None
    input: CandidateProfileInput | None = None
    profile: dict[str, Any] | None = None


class CandidateProfileEnvelope(BaseModel):
    data: CandidateProfileResource


class CandidateProfilePage(BaseModel):
    number: int
    size: int
    total_items: int
    total_pages: int


class CandidateProfileCollectionEnvelope(BaseModel):
    data: list[CandidateProfileResource]
    page: CandidateProfilePage
    meta: dict[str, Any]


class CandidateProfileRunsEnvelope(BaseModel):
    data: list[CandidateProfileRelatedRun]
    page: CandidateProfilePage
    meta: dict[str, Any]

class SynonymPolicyIssue(BaseModel):
    code: str
    message: str
    severity: Literal["error"]
    lines: list[int]
    aliases: list[str]
    canonicals: list[str]

class SynonymPolicyResource(BaseModel):
    synonym_type: Literal["skills", "domain", "role_family"]
    editor_text: str
    normalized_policy: dict[str, str] | None
    issues: list[SynonymPolicyIssue]
    validation_status: Literal["valid", "invalid"]
    draft_revision: int
    active_type_revision_id: str | None
    active_type_revision: int
    active_bundle_revision_id: str | None
    active_bundle_revision: int
    mirror_status: Literal["in_sync", "repair_required", "repair_failed"]
    mirror_error_code: str | None

class SynonymPolicyEnvelope(BaseModel):
    data: SynonymPolicyResource

class SynonymPolicyUpdateRequest(BaseModel):
    editor_text: str
    expected_draft_revision: int
    expected_active_bundle_revision_id: str | None

class SynonymSuggestionResource(BaseModel):
    model_config = {"extra": "allow"}

class SynonymSuggestionCollectionEnvelope(BaseModel):
    data: list[SynonymSuggestionResource]
    page: CandidateProfilePage
    meta: dict[str, Any]

class SynonymSuggestionEnvelope(BaseModel):
    data: SynonymSuggestionResource

class SynonymSuggestionActionRequest(BaseModel):
    suggestion_ids: list[str]

class SynonymSuggestionApproveRequest(SynonymSuggestionActionRequest):
    expected_draft_revision: int
    expected_active_bundle_revision_id: str | None

class SynonymPolicyRevisionExpectation(BaseModel):
    expected_draft_revision: int
    expected_active_bundle_revision_id: str | None

class SynonymSuggestionApproveAllRequest(BaseModel):
    synonym_type: Literal["skills", "domain", "role_family"] | None = None
    search: str = ""
    expected_revisions: dict[str, SynonymPolicyRevisionExpectation]

class SynonymProcessingResource(BaseModel):
    model_config = {"extra": "allow"}

    processing_run_id: str
    processed_at: str
    total_processed: int
    approved_count: int
    declined_count: int
    pending_count: int
    successfully_added_count: int
    source_operation: str
    issue_count: int

class SynonymProcessingCollectionEnvelope(BaseModel):
    data: list[SynonymProcessingResource]
    page: CandidateProfilePage
    meta: dict[str, Any]

class SelectionContext(BaseModel):
    selected_run_job_ids: list[str]
    stage: str | None = None
    result: str | None = None
    search: str = ""

class SelectionExportRequest(SelectionContext):
    preview_revision: str

class FlexibleResource(BaseModel):
    model_config = {"extra": "allow"}

class FlexibleEnvelope(BaseModel):
    data: FlexibleResource

class BookmarkCollectionEnvelope(BaseModel):
    data: list[FlexibleResource]
    page: CandidateProfilePage
    meta: dict[str, Any]

class SelectionPreviewResource(BaseModel):
    selected_count: int
    matched_count: int
    excluded_count: int
    matched_run_job_ids: list[str]
    excluded_run_job_ids: list[str]
    preview_revision: str
    expires_in_seconds: int
    expires_at: str

class SelectionPreviewEnvelope(BaseModel):
    data: SelectionPreviewResource


class InterestRequest(BaseModel):
    rating: int
    rating_contract_revision: str
    actor: str = "local_operator"
    expected_evidence_head_fingerprint: str | None = None

    @field_validator("rating")
    @classmethod
    def rating_in_range(cls, value: int) -> int:
        if value not in range(1, 6):
            raise ValueError("rating must be between 1 and 5")
        return value


class CvRegenerateRequest(BaseModel):
    parent_cv_version_id: str | None = None


class CvManualGenerateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    reason: str
    actor: str | None = None


class PersonalizationPatchRequest(BaseModel):
    model_config = {"extra": "forbid"}

    ranking_mode: Literal["baseline", "personalized"]
    personalization_strength: float | None = None
    expected_revision: str
    updated_by: str = "admin"


class PersonalizationOptimizationCandidateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    expected_evidence_head_fingerprint: str
    expected_parent_ref: str


class PersonalizationOptimizationActivationRequest(BaseModel):
    model_config = {"extra": "forbid"}

    actor: str
    expected_evidence_head_fingerprint: str
    expected_parent_ref: str


class PersonalizationOptimizationResource(BaseModel):
    model_config = {"extra": "forbid"}

    domain_id: str
    ranking_mode: Literal["baseline", "personalized"]
    effective_ranking_mode: Literal["baseline", "personalized"]
    personalization_strength: float
    baseline_fallback: bool
    active_policy_id: str | None
    settings_revision: str
    evidence_head_fingerprint: str
    evidence_ready: bool
    episode_count: int
    rating_event_count: int
    rating_evidence: list[dict[str, Any]]
    current_parent_ref: str
    latest_candidate: dict[str, Any] | None
    candidate_activation_eligible: bool
    status: str | None = None
    error_code: str | None = None
    message: str | None = None
    policy_snapshot_id: str | None = None
    preference_optimization_run_id: str | None = None


class PersonalizationOptimizationEnvelope(BaseModel):
    data: PersonalizationOptimizationResource


class BulkRunActionRequest(BaseModel):
    run_ids: list[str]

    @field_validator("run_ids")
    @classmethod
    def run_ids_not_empty(cls, v: list[str]) -> list[str]:
        normalized = [str(item or "").strip() for item in v]
        filtered = [item for item in normalized if item]
        if not filtered:
            raise ValueError("run_ids must include at least one run id")
        deduped = list(dict.fromkeys(filtered))
        return deduped


class CreateCustomProviderRequest(BaseModel):
    model_config = {"extra": "forbid"}

    display_name: str
    compatibility: Literal["openai", "anthropic"]


class UpdateCustomProviderRequest(BaseModel):
    model_config = {"extra": "forbid"}

    display_name: str | None = None
    expected_revision: int


class ConnectionTestRequest(BaseModel):
    model_config = {"extra": "forbid"}

    base_url: str | None = None
    api_type: Literal["chat_completions", "responses", "messages"] | None = None
    api_key: str | None = None


class ConnectionWriteRequest(ConnectionTestRequest):
    expected_revision: int


class ModelTestRequest(BaseModel):
    model_config = {"extra": "forbid"}

    model_id: str


class ModelCreateRequest(ModelTestRequest):
    expected_revision: int


class ExpectedProviderRevisionRequest(BaseModel):
    model_config = {"extra": "forbid"}

    expected_revision: int


class ProviderModelResource(BaseModel):
    model_record_id: str
    provider_id: str
    model_id: str
    validation_status: Literal["validated", "needs_retest"]
    validated_connection_revision: int | None
    last_tested_at: str | None
    last_test_error_code: str | None
    revision: int
    provider_revision: int
    created_at: str
    updated_at: str


class ProviderCapabilities(BaseModel):
    update: bool
    delete: bool
    test_connection: bool
    remove_connection: bool
    add_model: bool


class ProviderResource(BaseModel):
    provider_id: str
    kind: Literal["predefined", "custom"]
    display_name: str
    compatibility: Literal["openai", "anthropic"]
    base_url: str | None
    base_url_editable: bool
    supported_api_types: list[Literal["chat_completions", "responses", "messages"]]
    api_type_fixed: bool
    api_type: Literal["chat_completions", "responses", "messages"]
    connection_status: Literal["verified", "not_configured"]
    credential_configured: bool
    connection_revision: int | None
    model_count: int
    eligible_model_count: int
    revision: int
    models: list[ProviderModelResource]
    capabilities: ProviderCapabilities


class ProviderEnvelope(BaseModel):
    data: ProviderResource


class ProviderModelEnvelope(BaseModel):
    data: ProviderModelResource


class ProviderCollectionEnvelope(BaseModel):
    data: list[ProviderResource]
    page: dict[str, int]
    meta: dict[str, Any]


class ProviderValidationResult(BaseModel):
    ok: bool
    failure_code: str | None
    http_status: int | None


class ProviderValidationEnvelope(BaseModel):
    data: ProviderValidationResult


class ProviderDeletedResource(BaseModel):
    provider_id: str
    deleted: Literal[True]


class ProviderDeletedEnvelope(BaseModel):
    data: ProviderDeletedResource


class LlmTaskConfigurationPatch(BaseModel):
    model_config = {"extra": "forbid"}

    model_ref: str | None = None
    timeout_seconds: int | None = None
    temperature: float | None = None


class LlmConfigurationPatchRequest(BaseModel):
    model_config = {"extra": "forbid"}

    default_model_ref: str | None = None
    tasks: dict[
        Literal[
            "candidate_profile_base_mapping",
            "candidate_profile_derived_claims",
            "enrich_extraction",
            "ranking_ai_score",
            "cv_generation_structured_write",
            "synonym_triage_recommendation",
        ],
        LlmTaskConfigurationPatch,
    ] | None = None
    expected_revision: int


class LlmTaskConfigurationResource(BaseModel):
    model_ref: str | None
    timeout_seconds: int
    temperature: float


class EligibleLlmModelResource(BaseModel):
    model_record_id: str
    provider_id: str
    provider_display_name: str
    model_id: str
    api_type: str


class LlmConfigurationResource(BaseModel):
    default_model_ref: str | None
    tasks: dict[str, LlmTaskConfigurationResource]
    revision: int
    updated_at: str
    eligible_models: list[EligibleLlmModelResource]


class LlmConfigurationEnvelope(BaseModel):
    data: LlmConfigurationResource


class PromptConfigurationPatchRequest(BaseModel):
    model_config = {"extra": "forbid"}

    replacement_text: str | None
    expected_revision: int


class PromptConfigurationResource(BaseModel):
    task_id: str
    display_name: str
    group: Literal["Candidate Profile Prompts", "Pipeline Prompts", "Synonym Prompts"]
    prompt_id: str
    prompt_version: str
    default_text: str
    required_runtime_variables: list[str]
    mode: Literal["default", "custom"]
    replacement_text: str | None
    migration_state: Literal["clean", "needs_review"]
    revision: int
    updated_at: str


class PromptConfigurationEnvelope(BaseModel):
    data: PromptConfigurationResource


class PromptConfigurationCollectionEnvelope(BaseModel):
    data: list[PromptConfigurationResource]


class SystemSettingsPatchRequest(BaseModel):
    model_config = {"extra": "forbid"}

    maximum_attempts: int
    initial_backoff_seconds: int
    lease_seconds: int
    reconciler_interval_seconds: int
    error_detail_limit: int
    expected_revision: int


class SystemSettingBound(BaseModel):
    minimum: int
    maximum: int


class SystemSettingsResource(BaseModel):
    maximum_attempts: int
    initial_backoff_seconds: int
    lease_seconds: int
    reconciler_interval_seconds: int
    error_detail_limit: int
    revision: int
    updated_at: str
    defaults: dict[str, int]
    bounds: dict[str, SystemSettingBound]


class SystemSettingsEnvelope(BaseModel):
    data: SystemSettingsResource


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        field_errors: list[dict[str, str]] | None = None,
        retryable: bool = False,
        action: str | None = None,
        data: Any | None = None,
    ) -> None:
        self.status_code = status_code
        self.payload = {
            "error": {
                "code": code,
                "message": message,
                "field_errors": list(field_errors or []),
                "retryable": retryable,
                "action": action,
            }
        }
        if data is not None:
            self.payload["data"] = data
        super().__init__(message)


def _run_storage_unavailable() -> ApiError:
    return ApiError(
        503,
        "run_storage_unavailable",
        "Run data could not be loaded from local storage.",
        retryable=True,
        action="Check local storage and retry.",
    )


def _data_response(data: Any) -> dict[str, Any]:
    return {"data": data}

_SELECTION_PREVIEW_SECRET = secrets.token_bytes(32)

def _selection_preview_revision(
    *, scope: str, context: dict[str, Any], matched_ids: list[str], expires_at: int | None = None
) -> str:
    payload = {
        "scope": scope,
        "context": context,
        "matched_ids": matched_ids,
        "expires_at": expires_at or int(time.time()) + 300,
    }
    raw = _json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    signature = hmac.new(_SELECTION_PREVIEW_SECRET, raw, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw + signature).decode("ascii")

def _verify_selection_preview(
    revision: str,
    *,
    scope: str,
    context: dict[str, Any],
    matched_ids: list[str],
    error_code: str = "export_selection_changed",
    error_message: str = "Export selection changed or preview expired.",
) -> None:
    try:
        decoded = base64.urlsafe_b64decode(revision.encode("ascii"))
        raw, signature = decoded[:-32], decoded[-32:]
        if not hmac.compare_digest(signature, hmac.new(_SELECTION_PREVIEW_SECRET, raw, hashlib.sha256).digest()):
            raise ValueError
        payload = _json.loads(raw)
    except (ValueError, UnicodeError, _json.JSONDecodeError) as exc:
        raise ApiError(409, error_code, error_message) from exc
    if (
        int(payload.get("expires_at") or 0) < int(time.time())
        or payload.get("scope") != scope
        or payload.get("context") != context
        or payload.get("matched_ids") != matched_ids
    ):
        raise ApiError(409, error_code, error_message)

def _selection_csv(rows: list[dict[str, Any]], *, include_run: bool) -> bytes:
    output = io.StringIO(newline="")
    fields = (["run_id", "run_name"] if include_run else []) + [
        "run_job_id", "title", "company", "location", "source_url"
    ]
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        safe = dict(row)
        for key in fields:
            value = str(safe.get(key) or "")
            safe[key] = f"'{value}" if value.startswith(("=", "+", "-", "@")) else value
        writer.writerow(safe)
    return output.getvalue().encode("utf-8-sig")


def _selection_full_export_zip(
    rows: list[dict[str, Any]],
    *,
    filters: dict[str, Any],
    filename: str,
) -> bytes:
    export_rows: list[dict[str, Any]] = []
    warnings: list[dict[str, str]] = []
    canonical_fields = ("title", "company", "location", "work_mode", "language", "seniority", "role_family", "domain")

    for row in rows:
        try:
            raw_job = row.get("source_snapshot") or _json.loads(str(row.get("source_snapshot_json") or "{}"))
        except _json.JSONDecodeError:
            raw_job = {}
        if not isinstance(raw_job, dict):
            raw_job = {}
        job_url = str(row.get("source_url") or raw_job.get("job_url") or raw_job.get("jobUrl") or "").strip()
        if not job_url:
            warnings.append({"run_job_id": str(row.get("run_job_id") or ""), "reason": "missing_job_url"})
            continue
        try:
            skills = row.get("skills") or _json.loads(str(row.get("skills_json") or "[]"))
        except _json.JSONDecodeError:
            skills = []
        export_rows.append(
            {
                "schema_version": "rerun_input.v1",
                "job_url": job_url,
                "source_run_id": row.get("run_id"),
                "source_run_name": row.get("run_name"),
                "raw_job": raw_job,
                "enriched_job": {
                    "job_url": job_url,
                    **{field: row.get(field) for field in canonical_fields},
                    "skills": skills if isinstance(skills, list) else [],
                },
            }
        )

    export_rows.sort(key=lambda row: (str(row.get("job_url") or ""), str(row.get("source_run_id") or "")))
    jsonl_bytes = ("\n".join(_json.dumps(row, ensure_ascii=False) for row in export_rows) + ("\n" if export_rows else "")).encode("utf-8")
    manifest = {
        "schema_version": "rerun_export_manifest.v1",
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "source_scope": "bookmarks",
        "source_run_ids": sorted({str(row.get("source_run_id")) for row in export_rows if row.get("source_run_id")}),
        "export_id": str(uuid.uuid4()),
        "filters": filters,
        "row_count": len(export_rows),
        "ordering": "job_url_asc",
        "jsonl_file": "jobs.filtered.jsonl",
        "checksum_sha256": hashlib.sha256(jsonl_bytes).hexdigest(),
        "warnings": warnings,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("jobs.filtered.jsonl", jsonl_bytes)
        archive.writestr("jobs.filtered.manifest.json", _json.dumps(manifest, ensure_ascii=False, indent=2))
    return buffer.getvalue()


def _run_enqueue_failure_response(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "data": data,
        "error": {
            "code": "run_enqueue_failed",
            "message": "Run was created but could not be queued.",
            "field_errors": [],
            "retryable": True,
            "action": "Check queue connectivity, then trigger a new Run.",
        },
    }


def _collection_response(
    data: list[Any],
    *,
    page: int,
    page_size: int,
    total_items: int,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "data": data,
        "page": {
            "number": page,
            "size": page_size,
            "total_items": total_items,
            "total_pages": max(1, (total_items + page_size - 1) // page_size),
        },
        "meta": dict(meta or {}),
    }


def _validated_page(page: int, page_size: int) -> tuple[int, int]:
    field_errors: list[dict[str, str]] = []
    if page < 1:
        field_errors.append(
            {"field": "page", "code": "invalid_value", "message": "Use 1 or greater."}
        )
    if page_size not in {10, 20, 50, 100, 500}:
        field_errors.append(
            {
                "field": "page_size",
                "code": "invalid_value",
                "message": "Use 10, 20, 50, 100, or 500.",
            }
        )
    if field_errors:
        raise ApiError(
            422,
            "validation_failed",
            "Request validation failed.",
            field_errors=field_errors,
            action="Fix highlighted fields and retry.",
        )
    return page, page_size


def _format_elapsed_duration(started_value: Any, finished_value: Any) -> str:
    if not started_value or not finished_value:
        return "—"
    try:
        started_at = (
            started_value
            if isinstance(started_value, datetime.datetime)
            else datetime.datetime.fromisoformat(str(started_value))
        )
        finished_at = (
            finished_value
            if isinstance(finished_value, datetime.datetime)
            else datetime.datetime.fromisoformat(str(finished_value))
        )
        elapsed_seconds = max(0, int((finished_at - started_at).total_seconds()))
    except (TypeError, ValueError):
        return "—"
    minutes, seconds = divmod(elapsed_seconds, 60)
    return f"{minutes}m {seconds}s" if minutes else f"{seconds}s"


def _format_scan_duration(scan: dict[str, Any]) -> str:
    if scan.get("execution_status") not in {"succeeded", "failed", "cancelled"}:
        return "—"
    return _format_elapsed_duration(scan.get("started_at"), scan.get("finished_at"))


def _ordered_unique_strings(values: list[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        value = str(raw or "").strip()
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _verify_tracked_company_input(body: TrackedCompanyWriteRequest) -> dict[str, Any]:
    try:
        return verify_scanner_portal(
            company_name=body.company_name,
            careers_url=body.careers_url,
        )
    except JobSourceError as exc:
        raise _job_source_api_error(exc) from exc


def _required_idempotency_key(request: Request) -> str:
    key = str(request.headers.get("Idempotency-Key") or "").strip()
    if not key:
        raise ApiError(
            422,
            "validation_failed",
            "Idempotency-Key header is required.",
            field_errors=[
                {
                    "field": "Idempotency-Key",
                    "code": "required",
                    "message": "Provide a stable idempotency key.",
                }
            ],
            action="Retry with an Idempotency-Key header.",
        )
    return key


def _required_idempotency_header(
    idempotency_key: str = Header(alias="Idempotency-Key"),
) -> str:
    key = str(idempotency_key or "").strip()
    if not key:
        raise ApiError(
            422,
            "validation_failed",
            "Idempotency-Key header is required.",
            field_errors=[
                {
                    "field": "Idempotency-Key",
                    "code": "required",
                    "message": "Provide a stable idempotency key.",
                }
            ],
            action="Retry with an Idempotency-Key header.",
        )
    return key


def _request_fingerprint(payload: Any) -> str:
    encoded = _json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _csv_cell(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        text = "; ".join(str(item) for item in value)
    else:
        text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(("=", "+", "-", "@")) else text


_RUN_JOBS_CSV_COLUMNS: tuple[tuple[str, str, Callable[[Any], str]], ...] = (
    ("Job Title", "title", _csv_cell),
    ("Listing URL", "source_url", _csv_cell),
    ("Location", "location", _csv_cell),
    ("Work Mode", "work_mode", _csv_cell),
    ("Language", "language", _csv_cell),
    ("Seniority", "seniority", _csv_cell),
    ("Job Family", "role_family", _csv_cell),
    ("Domain", "domain", _csv_cell),
    ("Required Skills", "skills", _csv_cell),
    ("Result", "result_bucket", _csv_cell),
    ("Pipeline Outcome", "outcome_code", _csv_cell),
    ("Reason", "reason_code", _csv_cell),
    ("Application Interest", "rating", _csv_cell),
)


def _redact_debug_bundle_value(value: Any) -> Any:
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            normalized_key = re.sub(r"[^a-z0-9]+", "_", key.casefold()).strip("_")
            is_secret = any(
                token in normalized_key
                for token in ("api_key", "authorization", "credential", "password", "secret", "token")
            )
            is_raw_snapshot = normalized_key in {
                "candidate_profile_json",
                "candidate_profile_snapshot",
                "input_snapshot",
                "jobs_input_json",
                "jobs_snapshot",
                "profile_json",
            }
            redacted[key] = "[redacted]" if is_secret or is_raw_snapshot else _redact_debug_bundle_value(item)
        return redacted
    if isinstance(value, list):
        return [_redact_debug_bundle_value(item) for item in value]
    return value

class CvReviewActionRequest(BaseModel):
    review_item_id: str | None = None
    job_url: str
    action: str
    actor: str = "admin"
    note: str | None = None
    uncertainty_id: str | None = None
    resolution_key: str | None = None
    review_revision: str | None = None
    answer_text: str | None = None
    resolution_action: str | None = None


class CanonicalCvReviewActionRequest(BaseModel):
    review_item_id: str | None = None
    uncertainty_id: str | None = None
    resolution_key: str | None = None
    review_revision: str | None = None
    action: Literal["RESOLVE_WITH_ANSWER", "CONFIRM_OMIT", "OVERRIDE_BLOCK"]
    actor: str = "local_operator"
    note: str | None = None
    answer_text: str | None = None

class SynonymBatchDecision(BaseModel):
    proposal_id: str
    action: str

class SynonymBatchActionRequest(BaseModel):
    decisions: list[SynonymBatchDecision]
    acted_by: str = "admin"
    note: str | None = None


_OPTIMIZATION_DOMAIN_ID = "ranking_v1"
_OPTIMIZATION_HISTORY_LIMIT = 25
_OPTIMIZATION_EVIDENCE_LIMIT = 50
_OPTIMIZATION_NOTICE_MESSAGES = {
    "candidate_created": ("success", "Candidate created. Activation remains manual."),
    "activation_completed": ("success", "Candidate activated."),
    "rejection_completed": ("success", "Candidate rejected."),
    "rollback_completed": ("success", "Policy rollback completed."),
    "ranking_mode_saved": ("success", "Ranking Mode saved."),
    "personalization_strength_saved": ("success", "Personalization Strength saved."),
    "inactivation_completed": ("success", "Policy inactivated. Baseline Ranking is used until another policy becomes active."),
    "optimization_run_removed": ("success", "Optimization Run removed from the default view."),
    "insufficient_evidence": ("warning", "More clearly different 1-5-star ratings are required."),
    "zero_rating_evidence": ("warning", "More clearly different 1-5-star ratings are required."),
    "no_op": ("info", "Current evidence produced no meaningful preference change."),
    "evaluation_rejected": ("warning", "Candidate failed promotion checks and was not activated."),
    "stale_evidence": ("warning", "Saved rating evidence changed. Review current state and retry."),
    "candidate_parent_changed": ("warning", "Active policy changed. Review current state and retry."),
    "candidate_evidence_changed": ("warning", "Candidate evidence changed. Create a new candidate."),
    "candidate_runtime_contract_changed": ("warning", "Runtime contract changed. Create a new candidate."),
    "candidate_compiler_policy_changed": ("warning", "Compiler policy changed. Create a new candidate."),
    "candidate_activation_policy_changed": ("warning", "Activation policy changed. Create a new candidate."),
    "candidate_optimizer_policy_changed": ("warning", "Optimizer policy changed. Create a new candidate."),
    "candidate_decision_learning_policy_changed": ("warning", "Decision-learning policy changed. Create a new candidate."),
    "active_snapshot_changed": ("warning", "Active policy changed. Review current state and retry."),
    "rollback_target_incompatible": ("warning", "Selected rollback target is incompatible."),
    "snapshot_not_found": ("error", "Policy snapshot was not found."),
    "snapshot_not_candidate": ("warning", "Policy snapshot is no longer a candidate."),
    "actor_required": ("error", "Operator label is required."),
    "reason_required": ("error", "Rejection reason is required."),
    "confirmation_required": ("error", "Rollback confirmation is required."),
    "inactivation_confirmation_required": ("error", "Confirm policy inactivation."),
    "personalized_ranking_required": ("warning", "Choose Personalized Ranking to use this action."),
    "active_policy_must_be_inactivated": ("warning", "Inactivate Policy before changing Personalization Strength."),
    "settings_revision_conflict": ("warning", "Settings changed. Review current values and retry."),
    "optimization_precondition_changed": ("warning", "Optimization inputs changed. Review current state and retry."),
    "invalid_ranking_mode": ("error", "Choose Baseline Ranking or Personalized Ranking."),
    "invalid_personalization_strength": ("error", "Personalization Strength is outside the allowed range."),
    "optimization_run_not_found": ("error", "Optimization Run was not found."),
    "optimization_run_hidden": ("warning", "Removed Optimization Run cannot be changed."),
    "optimization_run_has_no_policy": ("warning", "This Optimization Run did not create a policy."),
    "invalid_domain": ("error", "Optimization domain is invalid."),
    "invalid_target": ("error", "Rollback target is invalid."),
    "operation_failed": ("error", "Optimization action failed. Review current state and retry."),
}


_OPTIMIZATION_STALE_NOTICE_CODES = {
    "stale_evidence",
    "candidate_parent_changed",
    "candidate_evidence_changed",
    "candidate_runtime_contract_changed",
    "candidate_compiler_policy_changed",
    "candidate_activation_policy_changed",
    "candidate_optimizer_policy_changed",
    "candidate_decision_learning_policy_changed",
    "active_snapshot_changed",
    "settings_revision_conflict",
    "optimization_precondition_changed",
}


def _optimization_notice_projection(code: str | None) -> dict[str, Any] | None:
    projected = _OPTIMIZATION_NOTICE_MESSAGES.get(str(code or ""))
    if projected is None:
        return None
    level, message = projected
    normalized_code = str(code)
    kind = (
        "stale"
        if normalized_code in _OPTIMIZATION_STALE_NOTICE_CODES
        else "retryable"
        if normalized_code == "operation_failed"
        else "success"
        if level == "success"
        else "non_retryable"
    )
    return {
        "code": normalized_code,
        "level": level,
        "message": message,
        "kind": kind,
        "action": "Reload current state" if kind in {"stale", "retryable"} else None,
    }


def _optimization_error_notice(exc: BaseException) -> str:
    return {
        "active snapshot changed": "active_snapshot_changed",
        "candidate parent changed": "candidate_parent_changed",
        "candidate evidence changed": "candidate_evidence_changed",
        "candidate runtime contract changed": "candidate_runtime_contract_changed",
        "candidate compiler policy changed": "candidate_compiler_policy_changed",
        "candidate activation policy changed": "candidate_activation_policy_changed",
        "candidate optimizer policy changed": "candidate_optimizer_policy_changed",
        "candidate decision learning policy changed": "candidate_decision_learning_policy_changed",
        "rollback target is incompatible": "rollback_target_incompatible",
        "snapshot is not candidate": "snapshot_not_candidate",
        "active_policy_must_be_inactivated": "active_policy_must_be_inactivated",
        "optimization_run_hidden": "optimization_run_hidden",
        "optimization_run_has_no_policy": "optimization_run_has_no_policy",
    }.get(str(exc), "operation_failed")

def _optimization_display_status(status: str) -> str:
    if status == "candidate_created":
        return "Succeeded"
    if status == "no_op":
        return "No Change"
    if status in {"evaluation_rejected", "insufficient_evidence"}:
        return "Not Created"
    return "Failed"

def _optimization_console_for_run(
    process_console: dict[str, Any],
    optimization_run: dict[str, Any],
) -> dict[str, Any]:
    target_refs = {
        str(value)
        for value in (
            optimization_run.get("preference_optimization_run_id"),
            optimization_run.get("policy_snapshot_id"),
        )
        if value
    }

    def _matches(event: Any) -> bool:
        refs = getattr(event, "diagnostic_refs", None) or getattr(
            event, "diagnostic_refs_json", None
        )
        if refs is None and isinstance(event, dict):
            refs = event.get("diagnostic_refs") or event.get("diagnostic_refs_json")
        return any(target in str(refs or "") for target in target_refs)

    events = [event for event in process_console.get("events", []) if _matches(event)]
    return {**process_console, "events": events, "total_count": len(events)}


def _optimization_rating_evidence(
    request: InverseOptimizationRequest,
    store: ControlPlaneStore,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    jobs_by_run: dict[str, dict[str, dict[str, Any]]] = {}
    for item in request.episodes:
        states = reduce_rating_event_states(item.events)
        events_by_id = {event.event_id: event for event in item.events}
        run_id = str(item.episode.run_id)
        if run_id not in jobs_by_run:
            jobs = store.query_run_jobs(run_id, page=1, page_size=50).get("items", [])
            jobs_by_run[run_id] = {
                str(job.get("source_url") or "").strip(): job
                for job in jobs
                if str(job.get("source_url") or "").strip()
            }
        for alternative in item.alternatives:
            state = states.get((item.episode.episode_id, alternative.alternative_id))
            if state is None or state.rating == "unrated" or state.source_event_id is None:
                continue
            source_event = events_by_id[state.source_event_id]
            job = jobs_by_run[run_id].get(str(alternative.source_job_url).strip(), {})
            rows.append(
                {
                    "run_id": item.episode.run_id,
                    "alternative_id": alternative.alternative_id,
                    "job_label": str(job.get("title") or alternative.source_job_url),
                    "source_job_url": alternative.source_job_url,
                    "displayed_rank": alternative.displayed_rank,
                    "baseline_fit": alternative.baseline_fit,
                    "baseline_fit_label": alternative.baseline_fit_label,
                    "rating": int(state.rating),
                    "rated_at": source_event.created_at,
                }
            )
    return sorted(
        rows,
        key=lambda row: (row["rated_at"], row["run_id"], row["displayed_rank"]),
        reverse=True,
    )[:_OPTIMIZATION_EVIDENCE_LIMIT]


def _optimization_page_context(
    store: ControlPlaneStore,
    *,
    notice_code: str | None = None,
) -> dict[str, Any]:
    config = load_config()
    policy = config["decision_learning_policy"]
    domain_id = str(policy["domain_id"])
    if domain_id != _OPTIMIZATION_DOMAIN_ID:
        raise ValueError("invalid optimization domain configuration")
    lifecycle = store.inspect_ranking_policy_lifecycle(
        domain_id,
        limit=_OPTIMIZATION_HISTORY_LIMIT,
    )
    active_settings = load_active_settings()
    ranking_mode = str(
        active_settings.get("preference_optimization.ranking_mode", "baseline")
    )
    personalization_strength = float(
        active_settings.get(
            "preference_optimization.personalization_strength",
            config["decision_learning_policy"]["inverse_optimization"]["learned_alpha"],
        )
    )
    evidence = store.get_decision_evidence_head(domain_id)
    optimization_request = store.load_inverse_optimization_request(domain_id)
    provenance = current_activation_provenance(
        {"domain_id": domain_id},
        config,
        personalization_strength=personalization_strength,
    )
    compatible_active = store.resolve_active_ranking_policy(
        domain_id,
        provenance["current_runtime_contract_fingerprint"],
    )
    active_any = lifecycle.get("active_snapshot") or next(
        (row for row in lifecycle["snapshots"] if row.get("status") == "active"),
        None,
    )
    baseline_fingerprint = build_contract_fingerprint(config["ranking_policy"])
    current_parent_ref = (
        f"learned:{compatible_active['policy_snapshot_id']}"
        if compatible_active is not None
        else f"zero_residual:{baseline_fingerprint}"
    )
    current_mode = (
        "learned active"
        if compatible_active is not None
        else "incompatible"
        if active_any is not None
        else "zero residual"
    )
    active_snapshot_id = (
        str(active_any.get("policy_snapshot_id")) if active_any is not None else None
    )
    compatible_snapshot_id = (
        str(compatible_active.get("policy_snapshot_id"))
        if compatible_active is not None
        else None
    )
    rating_evidence = _optimization_rating_evidence(optimization_request, store)
    optimization_runs = [
        {
            **row,
            "display_status": _optimization_display_status(str(row.get("status") or "")),
            "is_active": bool(
                row.get("policy_snapshot_id")
                and row.get("policy_snapshot_id") == active_snapshot_id
            ),
            "is_compatible_active": bool(
                row.get("policy_snapshot_id")
                and row.get("policy_snapshot_id") == compatible_snapshot_id
            ),
        }
        for row in store.list_preference_optimization_runs(
            limit=_OPTIMIZATION_HISTORY_LIMIT
        )
    ]
    training_by_id = {
        str(row.get("training_run_id")): row for row in lifecycle["training_runs"]
    }
    latest_candidate = next(iter(lifecycle["snapshots"]), None)
    candidate_training = (
        training_by_id.get(str(latest_candidate.get("training_run_id")))
        if latest_candidate is not None
        else None
    )
    candidate_result = (
        dict(candidate_training.get("result_json") or {})
        if candidate_training is not None
        else {}
    )
    candidate_evidence_head = str(candidate_result.get("evidence_head_fingerprint") or "")
    provenance_fields = {
        "runtime_contract_fingerprint": "current_runtime_contract_fingerprint",
        "compiler_policy_fingerprint": "current_compiler_policy_fingerprint",
        "decision_learning_policy_fingerprint": "current_decision_learning_policy_fingerprint",
        "optimizer_policy_fingerprint": "current_optimizer_policy_fingerprint",
        "activation_policy_fingerprint": "current_activation_policy_fingerprint",
    }
    candidate_activation_eligible = bool(
        latest_candidate is not None
        and latest_candidate.get("status") == "candidate"
        and latest_candidate.get("parent_policy_ref") == current_parent_ref
        and candidate_evidence_head == evidence["evidence_head_fingerprint"]
        and all(
            latest_candidate.get(snapshot_field) == provenance[current_field]
            for snapshot_field, current_field in provenance_fields.items()
        )
    )
    episode_count = len(evidence["episodes"])
    rating_event_count = len(rating_evidence)
    return {
        "domain_id": domain_id,
        "notice": _optimization_notice_projection(notice_code),
        "settings_revision": settings_revision(active_settings),
        "ranking_mode": ranking_mode,
        "personalization_strength": personalization_strength,
        "personalization_strength_meta": next(
            entry
            for entry in SETTINGS_SCHEMA
            if entry["key"] == "preference_optimization.personalization_strength"
        ),
        "evidence": evidence,
        "rating_evidence": rating_evidence,
        "episode_count": episode_count,
        "rating_event_count": rating_event_count,
        "evidence_ready": bool(rating_evidence),
        "current_mode": current_mode,
        "personalized_enabled": ranking_mode == "personalized",
        "baseline_fallback": ranking_mode == "personalized" and compatible_active is None,
        "active_not_in_use": active_any is not None and compatible_active is None,
        "current_parent_ref": current_parent_ref,
        "compatible_active": compatible_active,
        "active_any": active_any,
        "provenance": provenance,
        "decision_learning_policy_fingerprint": config[
            "decision_learning_policy_fingerprint"
        ],
        "optimizer_policy_fingerprint": provenance[
            "current_optimizer_policy_fingerprint"
        ],
        "latest_candidate": latest_candidate,
        "candidate_training": candidate_training,
        "candidate_result": candidate_result,
        "candidate_evidence_head": candidate_evidence_head,
        "candidate_activation_eligible": candidate_activation_eligible,
        "rollback_targets": [
            row for row in lifecycle["snapshots"] if row.get("rollback_eligible")
        ],
        "history": lifecycle,
        "optimization_runs": optimization_runs,
        "process_console": store.get_process_events("optimization", domain_id, limit=200),
    }


def _personalization_optimization_resource(
    store: ControlPlaneStore,
    *,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    context = _optimization_page_context(store)
    candidate = context["latest_candidate"]
    candidate_summary = (
        {
            key: candidate.get(key)
            for key in (
                "policy_snapshot_id",
                "domain_id",
                "status",
                "parent_policy_ref",
                "created_at",
                "event_watermark",
            )
            if key in candidate
        }
        if candidate is not None
        else None
    )
    action_result = dict(result or {})
    status = action_result.get("status")
    error_code = action_result.get("error_code")
    notice = _optimization_notice_projection(str(error_code or status or ""))
    payload = {
        "domain_id": context["domain_id"],
        "ranking_mode": context["ranking_mode"],
        "effective_ranking_mode": (
            "baseline" if context["baseline_fallback"] else context["ranking_mode"]
        ),
        "personalization_strength": context["personalization_strength"],
        "baseline_fallback": context["baseline_fallback"],
        "active_policy_id": (
            str(context["compatible_active"]["policy_snapshot_id"])
            if context["compatible_active"] is not None
            else None
        ),
        "settings_revision": context["settings_revision"],
        "evidence_head_fingerprint": context["evidence"]["evidence_head_fingerprint"],
        "evidence_ready": context["evidence_ready"],
        "episode_count": context["episode_count"],
        "rating_event_count": context["rating_event_count"],
        "rating_evidence": context["rating_evidence"],
        "current_parent_ref": context["current_parent_ref"],
        "latest_candidate": candidate_summary,
        "candidate_activation_eligible": context["candidate_activation_eligible"],
        "status": status,
        "error_code": error_code,
        "message": notice["message"] if notice is not None else None,
        "policy_snapshot_id": action_result.get("policy_snapshot_id")
        or (candidate_summary or {}).get("policy_snapshot_id"),
        "preference_optimization_run_id": action_result.get(
            "preference_optimization_run_id"
        ),
    }
    return jsonable_encoder(PersonalizationOptimizationResource.model_validate(payload))


def _raise_personalization_optimization_error(
    result: dict[str, Any], resource: dict[str, Any]
) -> None:
    error_code = str(result.get("error_code") or result.get("status") or "operation_failed")
    notice = _optimization_notice_projection(error_code)
    status_code = (
        409
        if error_code in _OPTIMIZATION_STALE_NOTICE_CODES
        else 404
        if error_code == "snapshot_not_found"
        else 422
    )
    raise ApiError(
        status_code,
        error_code,
        notice["message"] if notice is not None else "Optimization action failed.",
        action=notice["action"] if notice is not None else "Review current state and retry.",
        data=resource,
    )

def _optimization_detail_context(
    store: ControlPlaneStore,
    preference_optimization_run_id: str,
    *,
    notice_code: str | None = None,
) -> dict[str, Any]:
    if not preference_optimization_run_id.startswith("por_"):
        raise HTTPException(status_code=404, detail="Optimization Run not found")
    try:
        optimization_run = store.get_preference_optimization_run(
            preference_optimization_run_id
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Optimization Run not found") from exc
    context = _optimization_page_context(store, notice_code=notice_code)
    policy_snapshot_id = optimization_run.get("policy_snapshot_id")
    return {
        **context,
        "detail_view": True,
        "optimization_run": optimization_run,
        "rating_evidence": list(
            optimization_run.get("rating_evidence_rows_json") or []
        ),
        "display_status": _optimization_display_status(
            str(optimization_run.get("status") or "")
        ),
        "is_active": bool(
            context["active_any"] is not None
            and policy_snapshot_id
            == context["active_any"].get("policy_snapshot_id")
        ),
        "is_compatible_active": bool(
            context["compatible_active"] is not None
            and policy_snapshot_id
            == context["compatible_active"].get("policy_snapshot_id")
        ),
        "removed": optimization_run.get("hidden_at") is not None,
        "process_console": _optimization_console_for_run(
            context["process_console"], optimization_run
        ),
    }


def _optimization_redirect(
    notice_code: str,
    preference_optimization_run_id: str | None = None,
) -> RedirectResponse:
    bounded_code = (
        notice_code if notice_code in _OPTIMIZATION_NOTICE_MESSAGES else "operation_failed"
    )
    path = (
        f"/admin/optimization/runs/{preference_optimization_run_id}"
        if preference_optimization_run_id is not None
        else "/admin/optimization"
    )
    return RedirectResponse(
        url=f"{path}?{urlencode({'notice': bounded_code})}", status_code=303
    )


def create_app(
    *,
    redis_url: str,
    backend_runtime: BackendRuntime | None = None,
    lifespan: Any = None,
) -> FastAPI:
    global _CP_STORE
    client = None
    _CP_STORE = ControlPlaneStore(
        backend_runtime=backend_runtime,
        insert_run_fn=insert_run,
        update_run_queue_job_id_fn=update_run_queue_job_id,
        update_run_orchestration_binding_fn=update_run_orchestration_binding,
        get_run_fn=sqlite_store_module.get_run,
        list_runs_fn=sqlite_store_module.list_runs,
        get_events_fn=sqlite_store_module.get_events,
        update_run_status_fn=sqlite_store_module.update_run_status,
        update_run_checkpoint_fn=sqlite_store_module.update_run_checkpoint,
        request_run_cancel_fn=sqlite_store_module.request_run_cancel,
        archive_run_fn=sqlite_store_module.archive_run,
        unarchive_run_fn=sqlite_store_module.unarchive_run,
        list_cvs_for_run_fn=sqlite_store_module.list_cvs_for_run,
        get_cv_markdown_fn=sqlite_store_module.get_cv_markdown,
        list_run_structured_jobs_fn=sqlite_store_module.list_run_structured_jobs,
        list_filter_results_for_run_fn=sqlite_store_module.list_filter_results_for_run,
        get_pipeline_runs_schema_status_fn=sqlite_store_module.get_pipeline_runs_schema_status,
        append_event_fn=sqlite_store_module.append_event,
        update_run_effective_settings_fn=sqlite_store_module.update_run_effective_settings,
        update_run_synonym_proposals_fn=sqlite_store_module.update_run_synonym_proposals,
        update_run_cv_generation_debug_fn=sqlite_store_module.update_run_cv_generation_debug,
        update_run_stage_transition_artifacts_fn=sqlite_store_module.update_run_stage_transition_artifacts,
        get_decision_evidence_head_fn=sqlite_store_module.get_decision_evidence_head,
        load_inverse_optimization_request_fn=sqlite_store_module.load_inverse_optimization_request,
        activate_ranking_policy_candidate_fn=sqlite_store_module.activate_ranking_policy_candidate,
        reject_ranking_policy_candidate_fn=sqlite_store_module.reject_ranking_policy_candidate,
        rollback_ranking_policy_fn=sqlite_store_module.rollback_ranking_policy,
        resolve_active_ranking_policy_fn=sqlite_store_module.resolve_active_ranking_policy,
        inspect_ranking_policy_lifecycle_fn=sqlite_store_module.inspect_ranking_policy_lifecycle,
        insert_cv_version_row_fn=sqlite_store_module.insert_cv_version_row,
    )
    app = FastAPI(title="FitCV Admin Control Plane", lifespan=lifespan)
    app.state.run_store = _CP_STORE
    from fitcv_cp.queue import enqueue_candidate_profile_stage, enqueue_scan_with_job_id

    app.state.enqueue_scan = lambda scan_id: enqueue_scan_with_job_id(scan_id, redis_url=redis_url)
    app.state.enqueue_candidate_profile_stage = lambda **kwargs: enqueue_candidate_profile_stage(
        **kwargs, redis_url=redis_url
    )

    @app.exception_handler(ApiError)
    async def api_error_handler(_request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.payload)

    @app.exception_handler(RequestValidationError)
    async def api_validation_error_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        field_errors = [
            {
                "field": ".".join(str(part) for part in error["loc"] if part not in {"body", "query"}),
                "code": "invalid_value",
                "message": str(error["msg"]),
            }
            for error in exc.errors()
        ]
        error = ApiError(
            422,
            "validation_failed",
            "Request validation failed.",
            field_errors=field_errors,
            action="Fix highlighted fields and retry.",
        )
        return JSONResponse(status_code=error.status_code, content=error.payload)

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    from fitcv_cp.local_storage import is_local_mode

    local_mode = is_local_mode()
    csrf_token = secrets.token_urlsafe(32) if local_mode else ""
    app.state.local_mode = local_mode
    app.state.local_draining = False
    app.state.csrf_token = csrf_token
    app.state.templates = templates
    templates.env.globals["csrf_token"] = csrf_token
    templates.env.globals["local_mode"] = local_mode
    if local_mode:
        from fitcv_cp.local_routes import (
            build_local_router,
            local_data_status_resource,
            local_readiness_status,
            onboarding_is_complete,
        )

        @app.middleware("http")
        async def local_request_guard(request: Request, call_next):
            if request.url.hostname != "127.0.0.1":
                return Response("Invalid Host", status_code=403)
            unsafe = request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}
            if unsafe:
                source = request.headers.get("origin") or request.headers.get("referer") or ""
                source_url = urlparse(source)
                if (
                    source_url.hostname != request.url.hostname
                    or source_url.port not in {request.url.port, 5173, 4173}
                    or source_url.scheme != request.url.scheme
                ):
                    return Response("Invalid Origin", status_code=403)
                supplied_token = request.headers.get("x-fitcv-csrf") or request.cookies.get("fitcv_csrf") or ""
                if not secrets.compare_digest(supplied_token, csrf_token):
                    return Response("Invalid CSRF token", status_code=403)
            setup_path = request.url.path
            setup_method = request.method.upper()
            allowed_run_lifecycle_action = (
                setup_method == "POST"
                and re.fullmatch(
                    r"/runs/[^/]+/actions/(?:archive|unarchive)",
                    setup_path,
                )
                is not None
            )
            allowed_before_setup = (
                setup_path == "/app"
                or setup_path.startswith(
                    (
                        "/app/",
                        "/candidate-profile",
                        "/local/",
                        "/api-providers",
                        "/llm-configuration",
                        "/admin/api-providers",
                        "/admin/llm-configuration",
                    )
                )
                or setup_path in {
                    "/",
                    "/healthz",
                    "/openapi.json",
                    "/runs",
                    "/admin/upload-trigger",
                }
                or (
                    request.method.upper() == "GET"
                    and setup_path.startswith("/runs/")
                )
                or (
                    setup_method == "GET"
                    and setup_path
                    in {
                        "/settings/pipeline",
                        "/admin/optimization",
                        "/personalization",
                        "/personalization/optimization",
                    }
                )
                or allowed_run_lifecycle_action
                or (
                    setup_method == "GET"
                    and (
                        setup_path == "/scans"
                        or setup_path.startswith("/scans/")
                        or setup_path == "/tracked-companies"
                        or setup_path.startswith("/tracked-companies/")
                        or setup_path == "/company-catalog"
                        or setup_path.startswith("/company-catalog/")
                        or setup_path == "/bookmarks"
                        or setup_path.startswith("/synonym-")
                        or setup_path.startswith("/synonym-policies/")
                    )
                )
            )
            if not allowed_before_setup and not onboarding_is_complete():
                if unsafe:
                    return Response("FitCV Local onboarding is incomplete", status_code=409)
                response = RedirectResponse("/local/onboarding", status_code=307)
            elif unsafe and request.url.path in {"/runs", "/admin/upload-trigger"}:
                readiness_status = local_readiness_status()
                if not readiness_status["ready"]:
                    error = ApiError(
                        409,
                        "local_readiness_required",
                        "FitCV is not ready to run: "
                        + "; ".join(str(reason) for reason in readiness_status["reasons"]),
                        action=(
                            "Open /app Settings: API Providers and LLM Configuration, "
                            "verify a provider and model, set Default Route, then retry."
                        ),
                        data={"readiness": readiness_status},
                    )
                    return Response(
                        _json.dumps(error.payload),
                        status_code=409,
                        media_type="application/json",
                    )
                response = await call_next(request)
            else:
                response = await call_next(request)
            if request.cookies.get("fitcv_csrf") != csrf_token:
                response.set_cookie(
                    "fitcv_csrf",
                    csrf_token,
                    httponly=False,
                    samesite="strict",
                    secure=False,
                )
            return response

        @app.get("/", include_in_schema=False)
        async def local_root() -> RedirectResponse:
            return RedirectResponse("/app", status_code=307)

        app.include_router(build_local_router(templates))

        def _provider_api_call(callback: Callable[[], Any]) -> Any:
            try:
                return callback()
            except sqlite_store_module.ProviderPersistenceRevisionConflict as exc:
                raise ApiError(
                    409,
                    "provider_revision_conflict",
                    "Provider changed since last read.",
                    action="Reload the provider and retry.",
                ) from exc
            except provider_registry.ProviderRegistryError as exc:
                status_code = 422
                code = exc.code
                retryable = False
                action = "Review the provider settings and retry."
                if exc.code in {"provider_not_found", "model_not_found"}:
                    status_code = 404
                    action = None
                elif exc.code == "provider_predefined":
                    status_code = 409
                    code = "provider_predefined_read_only"
                    action = None
                elif exc.code in {
                    "provider_name_conflict",
                    "provider_connection_required",
                    "model_already_exists",
                    "model_in_use",
                }:
                    status_code = 409
                    if exc.code == "model_in_use":
                        action = "Review provider settings and retry."
                elif exc.code in {"credential_store_failed", "provider_unavailable"}:
                    status_code = 503
                    retryable = True
                    action = "Retry after the local credential or provider service recovers."
                elif exc.code in {"provider_auth_failed", "provider_connection_failed"}:
                    code = "provider_connection_test_failed"
                raise ApiError(
                    status_code,
                    code,
                    str(exc),
                    retryable=retryable,
                    action=action,
                ) from exc
            except KeyError as exc:
                raise ApiError(404, "provider_not_found", "Provider resource was not found.") from exc
            except Exception as exc:
                logger.error("Provider registry operation failed: %s", type(exc).__name__)
                raise ApiError(
                    500,
                    "provider_persistence_failed",
                    "Provider change could not be saved.",
                    action="Retry. If the problem continues, restart FitCV.",
                ) from exc

        def _provider_api_type(provider_id: str, requested: str | None) -> str:
            if requested:
                return requested
            provider = _provider_api_call(
                lambda: provider_registry.get_provider(provider_id, store=_resolve_run_store())
            )
            return str(provider["api_type"])

        def _reserve_provider_action(
            scope: str,
            idempotency_key: str,
            payload: dict[str, Any],
        ) -> dict[str, Any]:
            try:
                return _resolve_run_store().reserve_idempotent_action(
                    scope,
                    idempotency_key.strip(),
                    _request_fingerprint(payload),
                )
            except ValueError as exc:
                if str(exc) == "idempotency_conflict":
                    raise ApiError(
                        409,
                          "candidate_profile_archived",
                      "candidate_profile_update_unavailable",
                      "candidate_profile_validation_failed",
                        "Idempotency-Key was already used for a different request.",
                        action="Use a new Idempotency-Key.",
                    ) from exc
                raise

        @app.get("/api-providers", response_model=ProviderCollectionEnvelope)
        def get_api_providers() -> dict[str, Any]:
            providers = _provider_api_call(
                lambda: provider_registry.list_providers(store=_resolve_run_store())
            )
            total = len(providers)
            return {
                "data": providers,
                "page": {
                    "number": 1,
                    "size": total,
                    "total_items": total,
                    "total_pages": 1,
                },
                "meta": {},
            }

        @app.post("/api-providers", response_model=ProviderEnvelope)
        def post_api_provider(
            body: CreateCustomProviderRequest,
            idempotency_key: str = Header(alias="Idempotency-Key"),
        ) -> dict[str, Any]:
            payload = body.model_dump()
            reservation = _reserve_provider_action(
                "api-providers:create",
                idempotency_key,
                payload,
            )
            if reservation.get("replayed") and reservation.get("response") is not None:
                return _data_response(reservation["response"])
            resource = _provider_api_call(
                lambda: provider_registry.create_custom_provider(
                    display_name=body.display_name,
                    compatibility=body.compatibility,
                    store=_resolve_run_store(),
                )
            )
            _resolve_run_store().complete_idempotent_action(
                str(reservation["action_id"]), resource
            )
            return _data_response(resource)

        @app.get("/api-providers/{provider_id}", response_model=ProviderEnvelope)
        def get_api_provider(provider_id: str) -> dict[str, Any]:
            return _data_response(
                _provider_api_call(
                    lambda: provider_registry.get_provider(
                        provider_id, store=_resolve_run_store()
                    )
                )
            )

        @app.patch("/api-providers/{provider_id}", response_model=ProviderEnvelope)
        def patch_api_provider(
            provider_id: str,
            body: UpdateCustomProviderRequest,
        ) -> dict[str, Any]:
            return _data_response(
                _provider_api_call(
                    lambda: provider_registry.update_custom_provider(
                        provider_id,
                        display_name=body.display_name,
                        expected_revision=body.expected_revision,
                        store=_resolve_run_store(),
                    )
                )
            )

        @app.delete("/api-providers/{provider_id}", response_model=ProviderDeletedEnvelope)
        def delete_api_provider(
            provider_id: str,
            body: ExpectedProviderRevisionRequest,
        ) -> dict[str, Any]:
            _provider_api_call(
                lambda: provider_registry.delete_custom_provider(
                    provider_id,
                    expected_revision=body.expected_revision,
                    store=_resolve_run_store(),
                )
            )
            return _data_response({"provider_id": provider_id, "deleted": True})

        @app.post(
            "/api-providers/{provider_id}/connection/actions/test",
            response_model=ProviderValidationEnvelope,
        )
        def test_api_provider_connection(
            provider_id: str,
            body: ConnectionTestRequest,
        ) -> dict[str, Any]:
            result = _provider_api_call(
                lambda: provider_registry.test_connection(
                    provider_id,
                    base_url=body.base_url,
                    api_type=_provider_api_type(provider_id, body.api_type),
                    api_key=body.api_key,
                    store=_resolve_run_store(),
                )
            )
            return _data_response(result)

        @app.put(
            "/api-providers/{provider_id}/connection",
            response_model=ProviderEnvelope,
        )
        def put_api_provider_connection(
            provider_id: str,
            body: ConnectionWriteRequest,
        ) -> dict[str, Any]:
            return _data_response(
                _provider_api_call(
                    lambda: provider_registry.save_connection(
                        provider_id,
                        base_url=body.base_url,
                        api_type=_provider_api_type(provider_id, body.api_type),
                        api_key=body.api_key,
                        expected_revision=body.expected_revision,
                        store=_resolve_run_store(),
                    )
                )
            )

        @app.delete(
            "/api-providers/{provider_id}/connection",
            response_model=ProviderEnvelope,
        )
        def delete_api_provider_connection(
            provider_id: str,
            body: ExpectedProviderRevisionRequest,
        ) -> dict[str, Any]:
            return _data_response(
                _provider_api_call(
                    lambda: provider_registry.remove_connection(
                        provider_id,
                        expected_revision=body.expected_revision,
                        store=_resolve_run_store(),
                    )
                )
            )

        @app.post(
            "/api-providers/{provider_id}/models/actions/test",
            response_model=ProviderValidationEnvelope,
        )
        def test_api_provider_model(
            provider_id: str,
            body: ModelTestRequest,
        ) -> dict[str, Any]:
            return _data_response(
                _provider_api_call(
                    lambda: provider_registry.test_model(
                        provider_id,
                        model_id=body.model_id,
                        store=_resolve_run_store(),
                    )
                )
            )

        @app.post(
            "/api-providers/{provider_id}/models",
            response_model=ProviderModelEnvelope,
        )
        def post_api_provider_model(
            provider_id: str,
            body: ModelCreateRequest,
            idempotency_key: str = Header(alias="Idempotency-Key"),
        ) -> dict[str, Any]:
            payload = body.model_dump()
            reservation = _reserve_provider_action(
                f"api-providers:{provider_id}:models:create",
                idempotency_key,
                payload,
            )
            if reservation.get("replayed") and reservation.get("response") is not None:
                return _data_response(reservation["response"])
            resource = _provider_api_call(
                lambda: provider_registry.add_model(
                    provider_id,
                    model_id=body.model_id,
                    expected_revision=body.expected_revision,
                    store=_resolve_run_store(),
                )
            )
            _resolve_run_store().complete_idempotent_action(
                str(reservation["action_id"]), resource
            )
            return _data_response(resource)

        @app.post(
            "/api-providers/{provider_id}/models/{model_record_id}/actions/test",
            response_model=ProviderModelEnvelope,
        )
        def retest_api_provider_model(
            provider_id: str,
            model_record_id: str,
            body: ExpectedProviderRevisionRequest,
        ) -> dict[str, Any]:
            return _data_response(
                _provider_api_call(
                    lambda: provider_registry.retest_model(
                        provider_id,
                        model_record_id,
                        expected_revision=body.expected_revision,
                        store=_resolve_run_store(),
                    )
                )
            )

        @app.delete(
            "/api-providers/{provider_id}/models/{model_record_id}",
            response_model=ProviderEnvelope,
        )
        def delete_api_provider_model(
            provider_id: str,
            model_record_id: str,
            body: ExpectedProviderRevisionRequest,
        ) -> dict[str, Any]:
            store = _resolve_run_store()
            _provider_api_call(
                lambda: provider_registry.remove_model(
                    provider_id,
                    model_record_id,
                    expected_revision=body.expected_revision,
                    store=store,
                )
            )
            return _data_response(
                _provider_api_call(
                    lambda: provider_registry.get_provider(provider_id, store=store)
                )
            )

        def _llm_configuration_resource() -> dict[str, Any]:
            return {
                **load_llm_configuration(),
                "eligible_models": provider_registry.list_eligible_models(
                    store=_resolve_run_store()
                ),
            }

        @app.get("/llm-configuration", response_model=LlmConfigurationEnvelope)
        def get_llm_configuration(response: Response) -> dict[str, Any]:
            resource = _provider_api_call(_llm_configuration_resource)
            response.headers["ETag"] = f'"{resource["revision"]}"'
            return _data_response(resource)

        @app.patch("/llm-configuration", response_model=LlmConfigurationEnvelope)
        def patch_llm_configuration_route(
            body: LlmConfigurationPatchRequest,
            response: Response,
        ) -> dict[str, Any]:
            payload = body.model_dump(exclude_unset=True)
            expected_revision = int(payload.pop("expected_revision"))
            try:
                patch_llm_configuration(payload, expected_revision=expected_revision)
            except SettingsRevisionConflict as exc:
                raise ApiError(
                    409,
                    "llm_configuration_revision_conflict",
                    "LLM Configuration changed since last read.",
                    action="Reload LLM Configuration and retry.",
                ) from exc
            except ValueError as exc:
                raise ApiError(
                    422,
                    "llm_configuration_invalid",
                    str(exc),
                    action="Review the model and task settings.",
                ) from exc
            resource = _provider_api_call(_llm_configuration_resource)
            response.headers["ETag"] = f'"{resource["revision"]}"'
            return _data_response(resource)

        prompt_presentation = {
            "candidate_profile_base_mapping": ("Candidate Profile Base Mapping", "Candidate Profile Prompts"),
            "candidate_profile_derived_claims": ("Candidate Profile Derived Claims", "Candidate Profile Prompts"),
            "enrich_extraction": ("Enrich Extraction", "Pipeline Prompts"),
            "ranking_ai_score": ("Ranking AI Score", "Pipeline Prompts"),
            "cv_generation_structured_write": ("CV Generation", "Pipeline Prompts"),
            "synonym_triage_recommendation": ("Synonym Recommendation", "Synonym Prompts"),
        }

        def _prompt_configuration_resource(task_id: str) -> dict[str, Any]:
            try:
                stored = load_prompt_configurations()[task_id]
                prompt = load_prompt_task_registry()[task_id]
                display_name, group = prompt_presentation[task_id]
            except KeyError as exc:
                raise ApiError(
                    404,
                    "prompt_configuration_not_found",
                    "Prompt configuration was not found.",
                    action="Choose a supported prompt task.",
                ) from exc
            definition = get_prompt_definition(prompt["prompt_id"])
            default_text = load_prompt_template(definition.template_path)
            replacement_text = stored.get("replacement_text")
            return {
                "task_id": task_id,
                "display_name": display_name,
                "group": group,
                "prompt_id": definition.prompt_id,
                "prompt_version": definition.version,
                "default_text": default_text,
                "required_runtime_variables": sorted(
                    required_template_variables(default_text)
                ),
                "mode": "custom" if replacement_text is not None else "default",
                "replacement_text": replacement_text,
                "migration_state": stored.get("migration_state", "clean"),
                "revision": int(stored["revision"]),
                "updated_at": str(stored["updated_at"]),
            }

        def _prompt_collection_etag(resources: list[dict[str, Any]]) -> str:
            payload = [(resource["task_id"], resource["revision"]) for resource in resources]
            digest = hashlib.sha256(
                _json.dumps(payload, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            return f'"{digest}"'

        @app.get(
            "/prompt-configurations",
            response_model=PromptConfigurationCollectionEnvelope,
        )
        def get_prompt_configurations(response: Response) -> dict[str, Any]:
            resources = [
                _prompt_configuration_resource(task_id)
                for task_id in prompt_presentation
            ]
            response.headers["ETag"] = _prompt_collection_etag(resources)
            return _data_response(resources)

        @app.patch(
            "/prompt-configurations/{task_id}",
            response_model=PromptConfigurationEnvelope,
        )
        def patch_prompt_configuration_route(
            task_id: str,
            body: PromptConfigurationPatchRequest,
            response: Response,
        ) -> dict[str, Any]:
            if task_id not in prompt_presentation:
                return _data_response(_prompt_configuration_resource(task_id))
            try:
                patch_prompt_configuration(
                    task_id,
                    replacement_text=body.replacement_text,
                    expected_revision=body.expected_revision,
                )
            except SettingsRevisionConflict as exc:
                raise ApiError(
                    409,
                    "prompt_configuration_revision_conflict",
                    "Prompt configuration changed since last read.",
                    action="Reload the prompt and retry.",
                ) from exc
            except ValueError as exc:
                raise ApiError(
                    422,
                    "prompt_configuration_invalid",
                    str(exc),
                    action="Review the replacement prompt.",
                ) from exc
            resource = _prompt_configuration_resource(task_id)
            response.headers["ETag"] = f'"{resource["revision"]}"'
            return _data_response(resource)

        def _system_settings_resource() -> dict[str, Any]:
            return {
                **load_system_settings(),
                "defaults": dict(SYSTEM_SETTINGS_DEFAULTS),
                "bounds": {
                    field: {"minimum": minimum, "maximum": maximum}
                    for field, (minimum, maximum) in SYSTEM_SETTING_BOUNDS.items()
                },
            }

        @app.get("/system-settings", response_model=SystemSettingsEnvelope)
        def get_system_settings(response: Response) -> dict[str, Any]:
            resource = _system_settings_resource()
            response.headers["ETag"] = f'"{resource["revision"]}"'
            return _data_response(resource)

        @app.patch("/system-settings", response_model=SystemSettingsEnvelope)
        def patch_system_settings_route(
            body: SystemSettingsPatchRequest,
            response: Response,
        ) -> dict[str, Any]:
            payload = body.model_dump()
            expected_revision = int(payload.pop("expected_revision"))
            try:
                patch_system_settings(payload, expected_revision=expected_revision)
            except SettingsRevisionConflict as exc:
                raise ApiError(
                    409,
                    "system_settings_revision_conflict",
                    "System settings changed since last read.",
                    action="Reload System settings and retry.",
                ) from exc
            except ValueError as exc:
                raise ApiError(
                    422,
                    "system_settings_invalid",
                    str(exc),
                    action="Review the retry and worker recovery values.",
                ) from exc
            resource = _system_settings_resource()
            response.headers["ETag"] = f'"{resource["revision"]}"'
            return _data_response(resource)

        @app.get("/admin/api-providers", response_class=HTMLResponse)
        def admin_api_providers(request: Request) -> HTMLResponse:
            providers = _provider_api_call(
                lambda: provider_registry.list_providers(store=_resolve_run_store())
            )
            return templates.TemplateResponse(
                request=request,
                name="api_providers.html",
                context={
                    "predefined_providers": [provider for provider in providers if provider["kind"] == "predefined"],
                    "custom_providers": [provider for provider in providers if provider["kind"] == "custom"],
                },
            )

        @app.get("/admin/api-providers/{provider_id}", response_class=HTMLResponse)
        def admin_api_provider_detail(request: Request, provider_id: str) -> HTMLResponse:
            provider = _provider_api_call(
                lambda: provider_registry.get_provider(provider_id, store=_resolve_run_store())
            )
            return templates.TemplateResponse(
                request=request,
                name="api_provider_detail.html",
                context={"provider": provider},
            )

        @app.get("/admin/llm-configuration", response_class=HTMLResponse)
        def admin_llm_configuration(request: Request) -> HTMLResponse:
            configuration = _provider_api_call(_llm_configuration_resource)
            return templates.TemplateResponse(
                request=request,
                name="llm_configuration.html",
                context={
                    "configuration": configuration,
                    "eligible_model_ids": {
                        model["model_record_id"] for model in configuration["eligible_models"]
                    },
                },
            )

        @app.get("/admin/prompt-management", response_class=HTMLResponse)
        def admin_prompt_management() -> RedirectResponse:
            return RedirectResponse("/admin/settings/prompt-management", status_code=308)

        @app.get("/admin/system", response_class=HTMLResponse)
        def admin_system(request: Request) -> HTMLResponse:
            return templates.TemplateResponse(
                request=request,
                name="system.html",
                context={
                    "settings": _system_settings_resource(),
                    "data_status": local_data_status_resource(request),
                },
            )

    baseline_config = load_config()
    runtime_settings_schema = settings_schema_with_runtime_defaults(baseline_config)
    schema_by_key = {entry["key"]: entry for entry in runtime_settings_schema}
    metadata_only_keys = metadata_only_settings_keys()
    editable_keys = editable_settings_keys()
    compatibility_runtime_alias_keys = timing_compatibility_runtime_alias_keys()
    canonical_compatibility_aliases: dict[str, list[str]] = {}
    for schema_entry in runtime_settings_schema:
        legacy_key = str(schema_entry.get("key") or "").strip()
        canonical_key = str(schema_entry.get("compatibility_alias_for") or "").strip()
        if canonical_key and legacy_key:
            canonical_compatibility_aliases.setdefault(canonical_key, []).append(legacy_key)
    settings_page_spec = build_settings_page_spec()
    pipeline_projection = pipeline_settings_projection(baseline_config)

    def _pipeline_rows() -> list[dict[str, Any]]:
        return [
            row
            for page in pipeline_projection["pages"]
            for section in page["sections"]
            for row in section["rows"]
        ]

    pipeline_rows = _pipeline_rows()
    pipeline_owned_keys = {
        str(key)
        for row in pipeline_rows
        for key in ([row["key"]] if row.get("key") else row.get("keys", []))
    }
    pipeline_managed_groups = {
        str(row["id"]): set(str(key) for key in row["keys"])
        for row in pipeline_rows
        if row.get("kind") == "manage"
    }
    for row in pipeline_rows:
        for group in row.get("details_groups", []):
            pipeline_owned_keys.update(str(key) for key in group["keys"])
            pipeline_managed_groups[str(group["id"])] = set(str(key) for key in group["keys"])

    def _pipeline_settings_resource(active: dict[str, Any]) -> dict[str, Any]:
        validation_errors: list[str] = []
        try:
            effective = merge_and_validate_settings(
                {}, current_settings=active, baseline_config=baseline_config
            )
        except ValidationError as exc:
            validation_errors.append(str(exc))
            effective = {
                str(entry["key"]): entry["default"]
                for entry in runtime_settings_schema
            }
            for raw_key, raw_value in active.items():
                key = canonical_settings_key(raw_key)
                if key in RETIRED_SETTINGS_KEYS:
                    continue
                if key not in effective:
                    validation_errors.append(f"Unknown setting key: '{raw_key}'")
                    continue
                try:
                    effective[key] = coerce_value(key, raw_value)
                except (TypeError, ValueError) as value_error:
                    validation_errors.append(str(value_error))
        defaults = {
            str(entry["key"]): entry["default"]
            for entry in runtime_settings_schema
            if str(entry["key"]) in pipeline_owned_keys
        }
        values = {key: effective[key] for key in pipeline_owned_keys}
        return {
            "revision": settings_revision(active),
            "schema": pipeline_projection,
            "values": values,
            "defaults": defaults,
            "sources": {
                key: "override" if key in active else "default"
                for key in pipeline_owned_keys
            },
            "effective_cv_workflow": "langgraph",
            "disabled_reasons": settings_disabled_reasons(effective),
            "warnings": derive_settings_warnings(effective),
            "validation_errors": validation_errors,
        }

    def _pipeline_changes(changes: dict[str, Any]) -> dict[str, Any]:
        canonical = {canonical_settings_key(key): value for key, value in changes.items()}
        invalid = sorted(set(canonical) - pipeline_owned_keys)
        if invalid:
            raise ApiError(
                422,
                "validation_failed",
                "Settings contain unsupported fields.",
                field_errors=[
                    {
                        "field": key,
                        "code": "unsupported_field",
                        "message": "Setting is not owned by Pipeline settings.",
                    }
                    for key in invalid
                ],
                action="Remove unsupported fields and retry.",
            )
        read_only = sorted(set(canonical) & metadata_only_keys)
        if read_only:
            raise ApiError(
                422,
                "validation_failed",
                "Settings contain read-only fields.",
                field_errors=[
                    {
                        "field": key,
                        "code": "read_only",
                        "message": "Setting is read-only.",
                    }
                    for key in read_only
                ],
                action="Remove read-only fields and retry.",
            )
        changed_keys = set(canonical)
        for group_id, group_keys in pipeline_managed_groups.items():
            if changed_keys & group_keys and not group_keys <= changed_keys:
                raise ApiError(
                    422,
                    "validation_failed",
                    f"Managed group '{group_id}' must be saved as a complete group.",
                    field_errors=[
                        {
                            "field": key,
                            "code": "managed_group_incomplete",
                            "message": f"Include every field in managed group '{group_id}'.",
                        }
                        for key in sorted(group_keys - changed_keys)
                    ],
                    action="Submit the complete managed group and retry.",
                )
        return canonical

    def _section_submit_keys_from_page_spec() -> dict[str, list[str]]:
        merged: dict[str, list[str]] = {}
        for section in settings_page_spec["sections"]:
            for card in section["cards"]:
                if str(card.get("submit_kind") or "") != "section":
                    continue
                slug = str(card["submit_slug"])
                keys = merged.setdefault(slug, [])
                for key in list(card.get("keys") or []):
                    if key not in keys:
                        keys.append(str(key))
        return merged

    all_settings_sections = _section_submit_keys_from_page_spec()
    hidden_deprecated_keys = hidden_deprecated_settings_keys()

    def _filter_canonical_settings_payload(settings: dict[str, Any]) -> dict[str, Any]:
        """Drop throughput compatibility aliases from persisted settings payloads."""
        return {
            canonical_settings_key(key): value
            for key, value in settings.items()
            if key in editable_keys and key not in compatibility_runtime_alias_keys
        }

    def require_run_or_404(run_id: str, *, detail: str = "Run not found") -> PipelineRun:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail=detail)
        return run

    def _reconcile_orphaned_running_run(run: PipelineRun) -> PipelineRun:
        """Repair RUNNING rows if their RQ job disappeared or already terminated."""
        if run.status != RunStatus.RUNNING:
            return run
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        started_at = getattr(run, "started_at", None)
        run_age_seconds = 0.0
        if isinstance(started_at, datetime.datetime):
            started_at_utc = started_at if started_at.tzinfo else started_at.replace(tzinfo=datetime.timezone.utc)
            run_age_seconds = max(0.0, (now_utc - started_at_utc).total_seconds())
        completed_stages = list(getattr(run, "completed_stages", None) or [])
        if run_age_seconds >= 300 and not completed_stages:
            events = get_events(run.run_id, client=client)
            if not events:
                update_run_status(
                    run.run_id,
                    RunStatus.FAILED,
                    client=client,
                    finished_at=now_utc,
                    error_message="Run remained RUNNING without progress/events for >5 minutes (orphaned startup).",
                )
                append_event(
                    RunEvent(
                        run_id=run.run_id,
                        event_id=str(uuid.uuid4()),
                        stage="run_reconciled",
                        level="warning",
                        message="Run reconciled from orphaned startup (no progress/events >5 minutes)",
                        created_at=now_utc,
                    ),
                    client=client,
                )
                return get_run(run.run_id, client=client) or run
        queue_job_id = str(getattr(run, "queue_job_id", "") or "").strip()
        if not queue_job_id:
            return run
        try:
            rq_status = str(get_queue_job_status(queue_job_id, redis_url=redis_url) or "").strip().lower()
            if rq_status in {"queued", "started", "deferred"}:
                return run
            if rq_status == "finished":
                return run
            if rq_status in {"failed", "stopped", "canceled", "cancelled"}:
                update_run_status(
                    run.run_id,
                    RunStatus.FAILED,
                    client=client,
                    finished_at=datetime.datetime.now(datetime.timezone.utc),
                    error_message=(
                        f"Queue job {queue_job_id} ended with status={rq_status} before lifecycle finalization"
                    ),
                )
                append_event(
                    RunEvent(
                        run_id=run.run_id,
                        event_id=str(uuid.uuid4()),
                        stage="run_reconciled",
                        level="warning",
                        message=f"Run reconciled from orphaned running state (queue status={rq_status})",
                        created_at=datetime.datetime.now(datetime.timezone.utc),
                    ),
                    client=client,
                )
                return get_run(run.run_id, client=client) or run
            if rq_status == "missing" and queue_job_id.startswith("inline-"):
                # Inline queue state is process-local memory; another process may
                # legitimately report "missing" while the run continues elsewhere.
                return run
            if rq_status == "missing":
                raise LookupError("queue job missing")
            return run
        except LookupError:
            update_run_status(
                run.run_id,
                RunStatus.FAILED,
                client=client,
                finished_at=datetime.datetime.now(datetime.timezone.utc),
                error_message=f"Queue job {queue_job_id} missing while run remained RUNNING",
            )
            append_event(
                RunEvent(
                    run_id=run.run_id,
                    event_id=str(uuid.uuid4()),
                    stage="run_reconciled",
                    level="warning",
                    message="Run reconciled from orphaned running state (queue job missing)",
                    created_at=datetime.datetime.now(datetime.timezone.utc),
                ),
                client=client,
            )
            return get_run(run.run_id, client=client) or run
        except Exception:
            return run

    def _reconcile_orphaned_queued_run(run: PipelineRun) -> PipelineRun:
        """Repair QUEUED rows if their RQ job already started or terminated."""
        if run.status != RunStatus.QUEUED:
            return run
        queue_job_id = str(getattr(run, "queue_job_id", "") or "").strip()
        if not queue_job_id:
            return run
        created_at = getattr(run, "created_at", None)
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        if isinstance(created_at, datetime.datetime):
            created_at_utc = created_at if created_at.tzinfo else created_at.replace(tzinfo=datetime.timezone.utc)
            run_age_seconds = max(0.0, (now_utc - created_at_utc).total_seconds())
            if run_age_seconds < 10:
                return run
        try:
            rq_status = str(get_queue_job_status(queue_job_id, redis_url=redis_url) or "").strip().lower()
        except Exception:
            return run
        if rq_status in {"queued", "deferred", ""}:
            return run
        if rq_status == "started":
            update_run_status(
                run.run_id,
                RunStatus.RUNNING,
                client=client,
                started_at=now_utc,
            )
            append_event(
                RunEvent(
                    run_id=run.run_id,
                    event_id=str(uuid.uuid4()),
                    stage="run_reconciled",
                    level="warning",
                    message=f"Run reconciled from QUEUED to RUNNING (queue status={rq_status})",
                    created_at=now_utc,
                ),
                client=client,
            )
            return get_run(run.run_id, client=client) or run
        if rq_status in {"finished", "failed", "stopped", "canceled", "cancelled"}:
            update_run_status(
                run.run_id,
                RunStatus.FAILED,
                client=client,
                finished_at=now_utc,
                error_message=(
                    f"Queue job {queue_job_id} ended with status={rq_status} while run remained QUEUED "
                    "(likely web/worker storage mismatch or persistence failure)."
                ),
            )
            append_event(
                RunEvent(
                    run_id=run.run_id,
                    event_id=str(uuid.uuid4()),
                    stage="run_reconciled",
                    level="error",
                    message=f"Run reconciled from orphaned queued state (queue status={rq_status})",
                    created_at=now_utc,
                ),
                client=client,
            )
            return get_run(run.run_id, client=client) or run
        if rq_status == "missing" and queue_job_id.startswith("inline-"):
            return run
        return run

    def _reconcile_orphaned_run(run: PipelineRun) -> PipelineRun:
        run = _reconcile_orphaned_queued_run(run)
        return _reconcile_orphaned_running_run(run)
    composition_sections = [
        {
            "id": "summary",
            "title": "Summary",
            "helper": "Whether a professional summary section appears in generated CVs.",
            "include_key": "cv_summary_enabled",
            "groups": [
                {"title": "Visibility", "keys": ["cv_summary_enabled"]},
            ],
        },
        {
            "id": "education",
            "title": "Education",
            "helper": "Whether an education section appears in generated CVs.",
            "include_key": "cv_education_enabled",
            "groups": [
                {"title": "Visibility", "keys": ["cv_education_enabled"]},
            ],
        },
        {
            "id": "experience",
            "title": "Experience",
            "helper": "Whether a work experience section appears in generated CVs.",
            "include_key": "cv_experience_enabled",
            "groups": [
                {"title": "Visibility", "keys": ["cv_experience_enabled"]},
            ],
        },
        {
            "id": "skills",
            "title": "Skills",
            "helper": "Whether a skills section appears in generated CVs.",
            "include_key": "cv_skills_enabled",
            "groups": [
                {"title": "Visibility", "keys": ["cv_skills_enabled"]},
            ],
        },
        {
            "id": "certifications",
            "title": "Certifications",
            "helper": "Whether certifications are shown.",
            "include_key": "cv_certifications_enabled",
            "groups": [
                {"title": "Visibility", "keys": ["cv_certifications_enabled"]},
            ],
        },
        {
            "id": "projects",
            "title": "Projects",
            "helper": "Visibility settings for projects.",
            "include_key": "cv_projects_enabled",
            "groups": [
                {"title": "Visibility", "keys": ["cv_projects_enabled"]},
            ],
        },
        {
            "id": "publications",
            "title": "Publications",
            "helper": "Whether a publications section appears in generated CVs.",
            "include_key": "cv_publications_enabled",
            "groups": [
                {"title": "Visibility", "keys": ["cv_publications_enabled"]},
            ],
        },
        {
            "id": "languages",
            "title": "Languages",
            "helper": "Whether a languages section appears in generated CVs.",
            "include_key": "cv_languages_enabled",
            "groups": [
                {"title": "Visibility", "keys": ["cv_languages_enabled"]},
            ],
        },
    ]
    cv_visibility_rows = [
        {
            "title": section["title"],
            "helper": section["helper"],
            "key": section["include_key"],
        }
        for section in composition_sections
    ]
    settings_page_sections = settings_page_spec["sections"]

    @app.get("/healthz")
    def healthz() -> dict:
        configured_database_path = str(getattr(backend_runtime, "sqlite_path", "") or "").strip()
        if not configured_database_path:
            configured_database_path = str(sqlite_store_module._local_sqlite_path() or "").strip()
        return {
            "status": "ok",
            "local_mode": bool(local_mode),
            "inline_execution": str(os.environ.get("FITCV_CP_INLINE_EXECUTION") or "").strip().lower()
            in {"1", "true", "yes", "on"},
            "database_available": bool(configured_database_path and Path(configured_database_path).exists()),
        }

    @app.get("/analytics/semantic-metrics", response_model=AnalyticsDashboardEnvelope)
    def get_analytics_semantic_metrics() -> dict[str, Any]:
        try:
            return _data_response(dashboard_payload(load_published_analytics(REPO_ROOT)))
        except AnalyticsUnavailable as exc:
            return _data_response(unavailable_payload(str(exc)))

    @app.get("/analytics/trace/{posting_id}", response_model=AnalyticsTraceEnvelope)
    def get_analytics_trace(posting_id: str) -> dict[str, Any]:
        try:
            published = load_published_analytics(REPO_ROOT)
        except AnalyticsUnavailable as exc:
            payload = unavailable_payload(str(exc))
            return _data_response(
                {
                    "coverage": payload["coverage"],
                    "posting": None,
                    "requirements": [],
                    "candidate_evidence_gaps": [],
                }
            )
        trace = trace_payload(published, posting_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="Posting trace not found")
        return _data_response(trace)

    @app.get("/admin/diagnostics/orchestration-schema")
    def admin_orchestration_schema_diagnostics() -> dict[str, Any]:
        schema_status = get_pipeline_runs_schema_status(
            client=client,
        )
        return {
            "storage_backend": "sqlite",
            "table": "pipeline_runs",
            "required_columns": ["orchestration_backend", "orchestration_run_id"],
            **schema_status,
        }

    def _build_settings_context(active: dict[str, Any], **extra: Any) -> dict[str, Any]:
        effective = {
            entry["key"]: active.get(entry["key"], entry["default"])
            for entry in runtime_settings_schema
        }
        active_group_name = extra.get("active_group_name")
        active_section_name = extra.get("active_section_name")
        group_draft = extra.get("group_draft") or {}
        section_draft = extra.get("section_draft") or {}
        group_error = extra.get("group_error") or {}
        section_errors = extra.get("section_errors") or {}
        ia_metadata_by_key = settings_ia_metadata_by_key()

        def _display_value_for_settings(value: Any, entry_type: str) -> str:
            if entry_type == "bool":
                return "Yes" if bool(value) else "No"
            if isinstance(value, list):
                return ", ".join(str(item) for item in value) if value else "—"
            return str(value)

        def _normalize_for_dirty(value: Any, entry_type: str) -> str:
            if entry_type == "bool":
                return "true" if bool(value) else "false"
            if entry_type == "int":
                try:
                    return str(int(value))
                except (TypeError, ValueError):
                    return str(value)
            if entry_type == "float":
                try:
                    return str(float(value))
                except (TypeError, ValueError):
                    return str(value)
            if entry_type == "list[str]":
                if isinstance(value, list):
                    return "|".join(str(item).strip() for item in value)
                return str(value)
            return str(value)

        def _draft_value_for_card(
            *,
            submit_kind: str,
            submit_slug: str,
            key: str,
        ) -> Any | None:
            if submit_kind == "group" and active_group_name == submit_slug and key in group_draft.get(submit_slug, {}):
                return group_draft[submit_slug][key]
            if submit_kind == "section" and active_section_name == submit_slug and key in section_draft:
                return section_draft[key]
            return None

        def _card_error_for(submit_kind: str, submit_slug: str, keys: list[str]) -> str | None:
            if submit_kind == "group":
                return group_error.get(submit_slug)
            if active_section_name != submit_slug:
                return None
            for key in keys:
                if key in section_errors:
                    return section_errors[key]
            return None

        def _build_card(card_spec: dict[str, Any]) -> dict[str, Any]:
            submit_kind = str(card_spec["submit_kind"])
            submit_slug = str(card_spec["submit_slug"])
            card_read_only = bool(card_spec.get("read_only", False))
            action = (
                f"/admin/settings/group/{submit_slug}"
                if submit_kind == "group"
                else f"/admin/settings/section/{submit_slug}"
            )
            visible_keys = [key for key in card_spec["keys"] if key not in hidden_deprecated_keys]
            entries: list[dict[str, Any]] = []
            for key in visible_keys:
                entry = schema_by_key[key]
                ia_contract = settings_ia_contract_for_key(key)
                effective_value = effective[key]
                draft_value = _draft_value_for_card(
                    submit_kind=submit_kind,
                    submit_slug=submit_slug,
                    key=key,
                )
                typed_draft_value = None
                if draft_value is not None:
                    try:
                        typed_draft_value = coerce_value(key, draft_value)
                    except (KeyError, TypeError, ValueError):
                        typed_draft_value = None
                form_value = draft_value if draft_value is not None else effective_value
                comparison_value = typed_draft_value if typed_draft_value is not None else form_value
                is_dirty = _normalize_for_dirty(comparison_value, str(entry["type"])) != _normalize_for_dirty(
                    effective_value,
                    str(entry["type"]),
                )
                has_error = bool(
                    (
                        submit_kind == "group"
                        and str(group_error.get(submit_slug) or "").strip()
                    )
                    or (
                        submit_kind == "section"
                        and active_section_name == submit_slug
                        and key in section_errors
                    )
                )
                is_recommended_delta = (
                    key not in active
                    and key in editable_keys
                    and key not in metadata_only_keys
                    and not bool(settings_ia_contract_for_key(key).get("is_dangerous"))
                )
                is_missing_required = (
                    str(entry.get("type") or "") == "str"
                    and key in active
                    and str(comparison_value or "").strip() == ""
                )
                decision_state = derive_settings_decision_state(
                    is_advanced=bool(ia_contract.get("advanced")),
                    is_unused=bool(key in metadata_only_keys and key not in active),
                    is_changed_from_default=bool(key in active),
                    has_recommended_delta=is_recommended_delta,
                    has_conflict=has_error,
                    has_missing_required=is_missing_required,
                    has_quality_risk=bool(ia_contract.get("is_dangerous") and key in active),
                )
                semantic_alignment_enabled = bool(effective.get("cv_analysis.semantic_alignment.enabled"))
                apply_approved_enabled = bool(effective.get("synonym_management.apply_approved_enabled"))
                owner_label = "Settings"
                active_label = "Yes"
                compatibility_alias_for = str(entry.get("compatibility_alias_for") or "").strip()
                compatibility_aliases = list(canonical_compatibility_aliases.get(key) or [])
                if key == "cv_analysis.semantic_alignment.model":
                    owner_label = "Runtime Contract"
                    active_label = "Yes"
                elif key.startswith("cv_analysis.semantic_alignment.") and key.endswith("_semantic_weight"):
                    owner_label = "Settings"
                    active_label = "Yes" if semantic_alignment_enabled else "No (semantic alignment OFF)"
                elif key == "synonym_management.auto_accept_suggestions_enabled":
                    owner_label = "Settings"
                    active_label = "Yes"
                elif compatibility_alias_for:
                    owner_label = "Compatibility surface (legacy alias)"
                    active_label = "Yes (maps to canonical runtime key)"
                entries.append(
                    {
                        "entry": entry,
                        "effective_value": effective_value,
                        "form_value": form_value,
                        "native_input_attrs": settings_native_input_attrs(key),
                        "effective_display": _display_value_for_settings(effective_value, str(entry["type"])),
                        "current_display": _display_value_for_settings(comparison_value, str(entry["type"])),
                        "current_source_label": "Persisted override" if key in active else "Baseline default",
                        "is_dirty": is_dirty,
                        "is_modified": is_dirty,
                        "effective_value": effective_value,
                        "source_label": "Persisted override" if key in active else "Baseline default",
                        "override_state": "overridden" if key in active else "inherited",
                        "has_error": has_error,
                        "is_metadata_only": card_read_only or key in metadata_only_keys,
                        "metadata_note": (
                            "Read-only compatibility mapping. Edit canonical Runtime Throughput settings instead."
                            if card_read_only else None
                        ),
                        "ia_contract": ia_contract,
                        "decision_state": decision_state,
                        "decision_status": str(decision_state.get("decision_status") or DECISION_STATUS_CONFIGURED),
                        "decision_reason_codes": list(decision_state.get("reason_codes") or []),
                        "decision_domain": str(ia_contract.get("decision_domain") or "domain_taxonomy"),
                        "decision_stage": str(ia_contract.get("stage") or ""),
                        "decision_control_surface": str(ia_contract.get("control_surface") or ""),
                        "decision_area": str(ia_contract.get("decision_area") or ""),
                        "decision_complexity": str(ia_contract.get("complexity_view") or ""),
                        "owner_label": owner_label,
                        "active_label": active_label,
                        "compatibility_alias_for": compatibility_alias_for,
                        "compatibility_aliases": compatibility_aliases,
                    }
                )
            dirty_count = sum(1 for item in entries if item["is_dirty"])
            card_domains = sorted(
                {
                    str(item["ia_contract"].get("domain") or "")
                    for item in entries
                    if str(item["ia_contract"].get("domain") or "")
                }
            )
            card_stages = sorted(
                {
                    stage
                    for item in entries
                    for stage in list(item["ia_contract"].get("workflow_stages") or [])
                    if isinstance(stage, str) and stage
                }
            )
            risk_rank = {"low": 1, "medium": 2, "high": 3}
            card_risk = "low"
            for item in entries:
                item_risk = str(item["ia_contract"].get("risk") or "low")
                if risk_rank.get(item_risk, 1) > risk_rank.get(card_risk, 1):
                    card_risk = item_risk
            stage_groups: list[dict[str, Any]] = []
            if bool(card_spec.get("group_by_stage", False)):
                for stage_id, stage_title in {
                    "enrich": "Enrichment",
                    "ranking": "Ranking",
                    "cv_analysis": "CV Analysis",
                    "cv_generation": "CV Generation",
                }.items():
                    stage_entries = [item for item in entries if item.get("decision_stage") == stage_id]
                    if stage_entries:
                        stage_groups.append(
                            {
                                "id": stage_id,
                                "title": stage_title,
                                "entries": stage_entries,
                            }
                        )
            layout = card_spec.get("layout", "list")
            use_standard_shell = layout == "composition_matrix"
            return {
                "id": card_spec["id"],
                "title": card_spec["title"],
                "helper": card_spec["helper"],
                "submit_kind": submit_kind,
                "submit_slug": submit_slug,
                "action": action,
                "form_id": card_spec.get("form_id", f"form-{card_spec['id']}"),
                "save_label": card_spec.get("save_label", f"Save {card_spec['title']}"),
                "entries": entries,
                "keys": list(visible_keys),
                "dirty_count": dirty_count,
                "error_message": _card_error_for(submit_kind, submit_slug, list(visible_keys)),
                "layout": layout,
                "is_advanced": False if use_standard_shell else bool(card_spec.get("is_advanced", False)),
                "is_collapsible": False if use_standard_shell else bool(card_spec.get("is_collapsible", False)),
                "collapsed_by_default": False if use_standard_shell else bool(card_spec.get("collapsed_by_default", False)),
                "read_only": card_read_only,
                "stage_groups": stage_groups,
                "domains": card_domains,
                "workflow_stages": card_stages,
                "risk": card_risk,
                "guarded_save": (not card_read_only) and (bool(card_spec.get("is_advanced", False)) or card_risk == "high"),
            }

        settings_page_task_sections = [
            {
                "id": section["id"],
                "title": section["title"],
                "helper": section["helper"],
                "cards": [_build_card(card) for card in section["cards"]],
            }
            for section in settings_page_sections
        ]
        domain_stats: dict[str, dict[str, int]] = {}
        for section in settings_page_task_sections:
            for card in section["cards"]:
                for item in card["entries"]:
                    domain = str(item["ia_contract"].get("domain") or "advanced")
                    stats = domain_stats.setdefault(
                        domain,
                        {"total": 0, "modified": 0, "errors": 0, "overrides": 0},
                    )
                    stats["total"] += 1
                    if bool(item["is_modified"]):
                        stats["modified"] += 1
                    if bool(item["has_error"]):
                        stats["errors"] += 1
                    if str(item.get("override_state") or "") == "overridden":
                        stats["overrides"] += 1
        domain_titles = {
            "general": "General",
            "layers": "Layers",
            "stages": "Stages",
            "rules": "Rules",
            "integrations": "Integrations",
            "advanced": "Advanced",
        }
        settings_domains = [
            {
                "id": domain_id,
                "title": title,
                "keys": settings_keys_for_domain(domain_id),
            }
            for domain_id, title in domain_titles.items()
        ]
        settings_stage_filters = list(settings_page_spec["workflow_stage_filters"])
        settings_domain_summaries = [
            {
                "id": domain["id"],
                "title": domain["title"],
                **domain_stats.get(str(domain["id"]), {"total": 0, "modified": 0, "errors": 0, "overrides": 0}),
            }
            for domain in settings_domains
        ]
        settings_stage_scopes = list(settings_page_spec["stage_scopes"])
        settings_control_surface_filters = list(settings_page_spec["control_surface_filters"])
        decision_entries: list[dict[str, Any]] = []
        for section in settings_page_task_sections:
            for card in section["cards"]:
                for item in card["entries"]:
                    decision_entries.append(
                        {
                            "section_id": section["id"],
                            "card_id": card["id"],
                            "card_title": card["title"],
                            "key": str(item["entry"]["key"]),
                            "label": str(item["entry"]["label"]),
                            "decision_status": str(item.get("decision_status") or DECISION_STATUS_CONFIGURED),
                            "decision_reason_codes": list(item.get("decision_reason_codes") or []),
                            "decision_domain": str(item.get("decision_domain") or "domain_taxonomy"),
                            "risk": str(item["ia_contract"].get("risk") or "low"),
                            "is_modified": bool(item.get("is_modified")),
                            "item": item,
                            "card": card,
                            "section": section,
                        }
                    )
        decision_tabs = list(settings_page_spec["decision_tabs"])
        decision_domain_filters = list(settings_page_spec["decision_domain_filters"])
        settings_decision_groups: list[dict[str, Any]] = []
        for tab in decision_tabs:
            tab_id = str(tab["id"])
            tab_items = [
                item
                for item in decision_entries
                if tab_id == "all" or str(item["decision_status"]) == tab_id
            ]
            tab_items.sort(
                key=lambda item: (
                    decision_status_sort_key(str(item["decision_status"])),
                    0 if str(item["risk"]) == "high" else (1 if str(item["risk"]) == "medium" else 2),
                    str(item["label"]),
                )
            )
            domain_counts: dict[str, int] = {}
            for item in tab_items:
                domain_key = str(item["decision_domain"])
                domain_counts[domain_key] = domain_counts.get(domain_key, 0) + 1
            settings_decision_groups.append(
                {
                    "id": tab_id,
                    "title": tab["title"],
                    "count": len(tab_items),
                    "items": tab_items,
                    "domain_counts": domain_counts,
                }
            )
        settings_readiness_summary = {
            "configured_count": sum(1 for item in decision_entries if str(item["decision_status"]) == DECISION_STATUS_CONFIGURED),
            "needs_review_count": sum(1 for item in decision_entries if str(item["decision_status"]) == DECISION_STATUS_NEEDS_REVIEW),
            "recommended_count": sum(1 for item in decision_entries if str(item["decision_status"]) == DECISION_STATUS_RECOMMENDED),
            "advanced_count": sum(1 for item in decision_entries if str(item["decision_status"]) == DECISION_STATUS_ADVANCED),
            "total_count": len(decision_entries),
        }
        settings_readiness_summary["hidden_defaults_unused_count"] = sum(
            1
            for item in decision_entries
            if "unused" in set(str(code) for code in list(item["decision_reason_codes"]))
        )
        danger_zone_keys = danger_zone_settings_keys()
        settings_truth_notes = [
            "This page edits future-run defaults only.",
            "Per-run overrides are captured at trigger time and do not change these saved defaults.",
            "Use settings-used.json on a completed run as the historical source of truth for what that run actually used.",
            "Use run detail observability to inspect what a specific run did stage by stage.",
        ]
        context: dict[str, Any] = {
            "schema": runtime_settings_schema,
            "schema_by_key": schema_by_key,
            "active": active,
            "effective": effective,
            "ranking_weight_keys": RANKING_GROUPS["ranking-weights"],
            "ranking_groups": RANKING_GROUPS,
            "cv_groups": CV_GROUPS,
            "composition_sections": composition_sections,
            "cv_visibility_rows": cv_visibility_rows,
            "metadata_only_keys": metadata_only_keys,
            "settings_page_task_sections": settings_page_task_sections,
            "settings_metadata_note": "Currently fixed by the active runtime contract",
            "settings_truth_notes": settings_truth_notes,
            "settings_domains": settings_domains,
            "settings_stage_filters": settings_stage_filters,
            "settings_stage_scopes": settings_stage_scopes,
            "settings_control_surface_filters": settings_control_surface_filters,
            "settings_ia_metadata_by_key": ia_metadata_by_key,
            "settings_danger_zone_keys": danger_zone_keys,
            "settings_domain_summaries": settings_domain_summaries,
            "settings_decision_groups": settings_decision_groups,
            "settings_decision_domain_filters": decision_domain_filters,
            "settings_readiness_summary": settings_readiness_summary,
            "group_error": group_error,
            "section_errors": section_errors,
            "pipeline_resource": _pipeline_settings_resource(active),
            "pipeline_pages": list(pipeline_projection["pages"]),
            "pipeline_page": next(page for page in pipeline_projection["pages"] if page["id"] == "overview"),
        }
        context.update(extra)
        return context

    def _settings_form_value(form: Any, key: str) -> Any:
        entry = schema_by_key.get(key, {})
        if entry.get("type") == "list[str]":
            return form.getlist(key)
        if key in {
            "pipeline.shortlist_strategy",
            "pipeline.shortlist_policy",
            "pipeline.shortlist_shadow_enabled",
        } and key not in form:
            return entry.get("default")
        return form.get(key, "")

    def _run_max_runtime_minutes() -> int:
        default_minutes = int(schema_by_key["run_lifecycle.max_runtime_minutes"]["default"])
        active_settings = load_active_settings()
        value = active_settings.get("run_lifecycle.max_runtime_minutes", default_minutes)
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return default_minutes
    def _enforce_run_timeout_guard(run: PipelineRun, *, max_runtime_minutes: int | None = None) -> PipelineRun:
        if run.status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}:
            return run
        if max_runtime_minutes is None:
            max_runtime_minutes = _run_max_runtime_minutes()
        reference_at = timeout_reference_timestamp(run)
        if reference_at is None:
            return run
        now = datetime.datetime.now(datetime.timezone.utc)
        if (now - reference_at) < datetime.timedelta(minutes=max_runtime_minutes):
            return run

        target_status, message, error_stage = timeout_transition_for_run(run, max_runtime_minutes)
        if run.status == RunStatus.QUEUED and run.queue_job_id:
            cancel_queued_run(run.queue_job_id, redis_url=redis_url)
        update_kwargs: dict[str, Any] = {
            "finished_at": now,
        }
        if target_status == RunStatus.FAILED:
            update_kwargs["error_message"] = message
            update_kwargs["error_stage"] = error_stage
        update_run_status(run.run_id, target_status, client, **update_kwargs)
        append_event(
            RunEvent(
                run_id=run.run_id,
                event_id=str(uuid.uuid4()),
                stage="run_timed_out",
                level="warning",
                message=message,
                created_at=now,
            ),
            client=client,
        )
        update_fields: dict[str, Any] = {
            "status": target_status,
            "finished_at": now,
        }
        if target_status == RunStatus.FAILED:
            update_fields["error_message"] = message
            update_fields["error_stage"] = error_stage
        return dataclasses.replace(run, **update_fields)

    def _execute_trigger(
        jobs_path: str,
        config_path: str,
        triggered_by: str,
        config_overrides: dict[str, Any],
        *,
        max_jobs: int | None = None,
        run_mode: str = "run_all",
    ) -> dict:
        source_path, artifact = _resolve_jobs_path_snapshot(jobs_path, max_jobs=max_jobs)
        if not artifact.jobs:
            raise ApiError(
                422,
                "empty_job_input",
                "At least one job is required to create a Run.",
                action="Provide one or more jobs and retry.",
            )
        try:
            candidate_profile_json = _resolve_default_candidate_profile_snapshot(config_path)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _execute_trigger_with_inputs(
            jobs_path=source_path,
            config_path=config_path,
            triggered_by=triggered_by,
            config_overrides=config_overrides,
            canonical_jobs=artifact,
            jobs_input_source="path",
            jobs_input_manifest_json=_json.dumps(
                {"source_path": source_path}, ensure_ascii=False, sort_keys=True
            ),
            candidate_profile_source="default_config",
            candidate_profile_json=candidate_profile_json,
            run_mode=run_mode,
        )

    def _execute_trigger_with_inputs(
        jobs_path: str,
        config_path: str,
        triggered_by: str,
        config_overrides: dict[str, Any],
        *,
        run_name: str | None = None,
        canonical_jobs: CanonicalJobs | None = None,
        jobs_input_source: str | None = None,
        jobs_input_json: str | None = None,
        jobs_input_manifest_json: str | None = None,
        run_input_contract_version: str | None = None,
        candidate_profile_source: str | None = None,
        candidate_profile_json: str | None = None,
        run_synonym_overlay: dict[str, Any] | None = None,
        run_synonym_overlay_filename: str | None = None,
        run_synonym_overlay_raw_yaml: str | None = None,
        run_synonym_overlay_source: str = "trigger_upload",
        run_mode: str = "run_all",
        checkpoint_payload: dict[str, Any] | None = None,
        replay_context: dict[str, Any] | None = None,
    ) -> dict:
        """Like _execute_trigger but records run-scoped input metadata."""
        # Build effective config: YAML → BQ settings → per-run overrides
        try:
            base_config = load_config(config_path)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        active_settings = load_active_settings()
        def _normalize_trigger_overrides(raw_overrides: dict[str, Any]) -> dict[str, Any]:
            normalized: dict[str, Any] = {}

            def _flatten(prefix: str, value: Any) -> None:
                if isinstance(value, dict):
                    for child_key, child_value in value.items():
                        child_name = str(child_key or "").strip()
                        if not child_name:
                            continue
                        next_prefix = f"{prefix}.{child_name}" if prefix else child_name
                        _flatten(next_prefix, child_value)
                    return
                existing = normalized.get(prefix, None)
                if prefix in normalized and existing != value:
                    raise ValueError(
                        "Conflicting config_overrides for key "
                        f"{prefix!r}: got both {existing!r} and {value!r}"
                    )
                normalized[prefix] = value

            for raw_key, raw_value in dict(raw_overrides or {}).items():
                key = str(raw_key or "").strip()
                if not key:
                    continue
                if "." in key:
                    if key in normalized and normalized[key] != raw_value:
                        raise ValueError(
                            "Conflicting config_overrides for key "
                            f"{key!r}: got both {normalized[key]!r} and {raw_value!r}"
                        )
                    normalized[key] = raw_value
                    continue
                if isinstance(raw_value, dict):
                    _flatten(key, raw_value)
                    continue
                if key in normalized and normalized[key] != raw_value:
                    raise ValueError(
                        "Conflicting config_overrides for key "
                        f"{key!r}: got both {normalized[key]!r} and {raw_value!r}"
                    )
                normalized[key] = raw_value
            return normalized

        coerced_overrides: dict[str, Any] = {}
        try:
            normalized_overrides = _normalize_trigger_overrides(config_overrides)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        overridable_keys = editable_settings_keys()
        known_setting_keys = {str(entry["key"]) for entry in SETTINGS_SCHEMA}
        for k, v in normalized_overrides.items():
            if k in RETIRED_SETTINGS_KEYS:
                raise HTTPException(
                    status_code=422,
                    detail=f"Setting {k!r} is retired and cannot be overridden for a new run.",
                )
            if k in NON_OVERRIDABLE_SETTINGS_KEYS:
                raise HTTPException(
                    status_code=422,
                    detail=f"Setting {k!r} is internal and cannot be overridden per run.",
                )
            if k not in known_setting_keys:
                raise HTTPException(status_code=422, detail=f"Unknown setting key: {k!r}")
            if k not in overridable_keys:
                raise HTTPException(
                    status_code=422,
                    detail=f"Setting {k!r} is not overridable per run; change it in Settings.",
                )
            try:
                coerced_overrides[k] = coerce_value(k, v)
            except KeyError:
                raise HTTPException(status_code=422, detail=f"Unknown setting key: {k!r}")
            except (ValueError, TypeError) as exc:
                raise HTTPException(status_code=422, detail=str(exc))
        try:
            validate_settings(coerced_overrides)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        effective_config = dict(base_config)
        apply_settings_to_config(effective_config, active_settings)
        apply_settings_to_config(effective_config, coerced_overrides)
        # Recompute derived fields (required_cv_sections, etc.) from effective composition
        effective_config = apply_cv_compatibility_projection(effective_config)

        artifact = canonical_jobs
        if artifact is None:
            try:
                artifact = canonicalize_jobs(_json.loads(jobs_input_json or "null"))
            except (_json.JSONDecodeError, ValueError) as exc:
                raise ApiError(422, "validation_failed", f"Invalid jobs input: {exc}") from exc
        if not artifact.jobs:
            raise ApiError(
                422,
                "empty_job_input",
                "At least one job is required to create a Run.",
                action="Provide one or more jobs and retry.",
            )
        run_id = str(uuid.uuid4())
        try:
            jobs_path = _materialize_run_jobs_projection(run_id, artifact)
        except OSError as exc:
            raise ApiError(
                500,
                "jobs_projection_write_failed",
                "Run jobs projection could not be written.",
                retryable=True,
                action="Check local storage and retry.",
            ) from exc
        if replay_context and run_mode == "stage_replay":
            replay_context = _json.loads(_json.dumps(replay_context, ensure_ascii=False))
            replay_context["execution_kind"] = "deliberate_replay"
            replay_context["execution_identity"] = run_id
            replay_context["continuation_identity"] = None
            replay_context["continuation_of_run_id"] = None
            try:
                replay_context["artifact_lineage"] = _copy_stage_replay_predecessor_artifacts(
                    source_run_id=str(replay_context.get("replay_source_run_id") or ""),
                    replay_run_id=run_id,
                    replay_context=replay_context,
                )
            except ApiError:
                try:
                    Path(jobs_path).unlink(missing_ok=True)
                    shutil.rmtree(Path("artifacts") / f"live_run_{run_id}", ignore_errors=True)
                except OSError:
                    logger.exception("stage replay cleanup failed after boundary rejection")
                raise
            except OSError as exc:
                try:
                    Path(jobs_path).unlink(missing_ok=True)
                    shutil.rmtree(Path("artifacts") / f"live_run_{run_id}", ignore_errors=True)
                except OSError:
                    logger.exception("stage replay cleanup failed after artifact copy failure")
                raise ApiError(
                    409,
                    "stage_replay_artifact_unavailable",
                    "Replay-required predecessor artifacts could not be copied.",
                    data={"source_run_id": replay_context.get("replay_source_run_id"), "error": str(exc)},
                    action="Retain the source run artifacts and retry stage replay.",
                ) from exc
        try:
            manifest = _json.loads(jobs_input_manifest_json or "{}")
        except _json.JSONDecodeError:
            manifest = {}
        if not isinstance(manifest, dict):
            manifest = {}
        manifest["canonical_sha256"] = artifact.sha256
        manifest["job_count"] = len(artifact.jobs)
        jobs_input_json = artifact.json_text
        jobs_input_manifest_json = _json.dumps(manifest, ensure_ascii=False, sort_keys=True)

        effective_config = _apply_trigger_runtime_envelope(
            effective_config,
            jobs_input_source=jobs_input_source,
            jobs_input_json=jobs_input_json,
            jobs_input_manifest_json=jobs_input_manifest_json,
            candidate_profile_source=candidate_profile_source,
            candidate_profile_json=candidate_profile_json,
            run_mode=run_mode,
        )
        if replay_context:
            effective_config.setdefault("runtime_inputs", {})["replay_context"] = dict(replay_context)

        if run_synonym_overlay:
            effective_config = apply_runtime_synonym_overlay(
                effective_config,
                run_synonym_overlay,
                source=run_synonym_overlay_source,
                filename=str(run_synonym_overlay_filename or "").strip(),
                uploaded_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                raw_yaml=str(run_synonym_overlay_raw_yaml or ""),
            )

        run = PipelineRun(
            run_id=run_id,
            status=RunStatus.QUEUED,
            triggered_by=triggered_by,
            trigger_source="ui",
            jobs_path=jobs_path,
            config_path=config_path,
            created_at=datetime.datetime.now(datetime.timezone.utc),
            run_name=run_name,
            effective_settings_json=_json.dumps(effective_config),
            jobs_input_source=jobs_input_source,
            jobs_input_json=jobs_input_json,
            jobs_input_manifest_json=jobs_input_manifest_json,
            candidate_profile_source=candidate_profile_source,
            candidate_profile_json=candidate_profile_json,
            run_mode=run_mode,
            checkpoint_status=(
                "pending_first_stage"
                if run_mode == "manual_staged"
                else "stage_replay_bootstrap"
                if run_mode == "stage_replay"
                else None
            ),
            next_stage=(
                "normalize"
                if run_mode == "manual_staged"
                else str((replay_context or {}).get("start_stage") or "cv_generation")
                if run_mode == "stage_replay"
                else None
            ),
            last_completed_stage=(
                "cv_analysis" if run_mode == "stage_replay" else None
            ),
            completed_stages=(
                list((replay_context or {}).get("reused_stages") or [])
                if run_mode == "stage_replay"
                else []
            ),
            checkpoint_payload_json=(
                _json.dumps(
                    {
                        "checkpoint_payload": checkpoint_payload,
                        "replay_context": replay_context or {},
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                if checkpoint_payload is not None
                else None
            ),
        )
        run_store = app.state.run_store
        run_persisted = False

        def discard_unpersisted_jobs_projection() -> None:
            if run_persisted:
                return
            try:
                Path(jobs_path).unlink(missing_ok=True)
            except OSError:
                logger.warning("failed to remove unpersisted Run jobs projection: %s", jobs_path)
            staging_root = Path("artifacts") / f"live_run_{run_id}"
            try:
                shutil.rmtree(staging_root)
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning("failed to remove unpersisted Run staging: %s", staging_root)

        def persist_run() -> None:
            nonlocal run_persisted
            if (
                run_store is not None
                and jobs_input_json
                and candidate_profile_source
                and candidate_profile_source != "default_config"
            ):
                try:
                    parsed_run_jobs = _json.loads(jobs_input_json)
                    if not isinstance(parsed_run_jobs, list):
                        raise ValueError("jobs_input_invalid")
                    run_store.create_run_bundle(
                        run,
                        input_resource={
                            "strict_candidate_profile": True,
                            "candidate_profile_id": candidate_profile_source,
                            "jobs_snapshot_json": jobs_input_json,
                            "jobs_manifest_json": jobs_input_manifest_json or "{}",
                            "run_input_contract_version": run_input_contract_version,
                        },
                        jobs=[snake_case_keys(dict(job)) for job in parsed_run_jobs if isinstance(job, dict)],
                    )
                except Exception as exc:
                    try:
                        Path(jobs_path).unlink(missing_ok=True)
                    except OSError:
                        logger.warning("failed to remove uncommitted Run jobs projection: %s", jobs_path)
                    if isinstance(exc, sqlite_store_module.CandidateProfileUnavailableError):
                        raise ApiError(
                            409,
                            "candidate_profile_unavailable",
                            "Candidate Profile is no longer available for Runs.",
                            action="Refresh Candidate Profiles and select an Active, Succeeded profile.",
                        ) from exc
                    raise
            else:
                _persist_run_initial(run, client=client)
            run_persisted = True

        try:
            if is_local_mode():
                from fitcv_cp.local_app import get_local_job_executor

                with get_local_job_executor().admit_after(persist_run):
                    submission = submit_run(
                        jobs_path=jobs_path,
                        config_path=config_path,
                        triggered_by=triggered_by,
                        redis_url=redis_url,
                        run_id=run_id,
                        queue_job_id=f"run:{run_id}",
                    )
            else:
                persist_run()
                submission = submit_run(
                    jobs_path=jobs_path,
                    config_path=config_path,
                    triggered_by=triggered_by,
                    redis_url=redis_url,
                    run_id=run_id,
                    queue_job_id=f"run:{run_id}",
                )
        except HTTPException as exc:
            if not run_persisted:
                discard_unpersisted_jobs_projection()
                raise
            if exc.status_code == 409 and "already running a job" in str(exc.detail):
                raise
            update_run_status(
                run_id,
                RunStatus.FAILED,
                client=client,
                store=run_store,
                finished_at=datetime.datetime.now(datetime.timezone.utc),
                error_message=str(exc),
                error_stage="orchestration_enqueue",
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "message": "Run was persisted but could not be queued. Retry from Runs.",
                    "run_id": run_id,
                },
            ) from exc
        except Exception as exc:
            if not run_persisted:
                discard_unpersisted_jobs_projection()
                raise
            update_run_status(
                run_id,
                RunStatus.FAILED,
                client=client,
                store=run_store,
                finished_at=datetime.datetime.now(datetime.timezone.utc),
                error_message=str(exc),
                error_stage="orchestration_enqueue",
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "message": "Run was persisted but could not be queued. Retry from Runs.",
                    "run_id": run_id,
                },
            ) from exc
        _persist_run_queue_job_id(
            run_id,
            submission.queue_job_id,
            orchestration_backend=submission.backend,
            orchestration_run_id=submission.backend_run_id,
            client=client,
        )
        return {"run_id": run_id, "warnings": []}

    def _scan_store_call(callback: Callable[[], Any]) -> Any:
        try:
            return callback()
        except ApiError:
            raise
        except RuntimeError as exc:
            if str(exc) == "managed Scan backend is unavailable":
                raise ApiError(
                    503,
                    "scan_backend_unavailable",
                    "Managed Scan backend is not available.",
                    retryable=True,
                    action="Start the Scan service and retry.",
                ) from exc
            raise
        except ValueError as exc:
            code = str(exc)
            status = 409 if code in {
                "idempotency_conflict",
                "scan_revision_conflict",
                "delete_preview_stale",
                "scan_not_usable",
                "scan_output_integrity_failed",
                "tracked_company_provider_config_invalid",
            } else 422
            raise ApiError(
                status,
                code if code else "scan_request_invalid",
                code.replace("_", " ").capitalize() if code else "Scan request is invalid.",
                retryable=False,
                action="Refresh Scan data and retry." if status == 409 else "Fix the request and retry.",
            ) from exc

    def _reserve_scan_action(
        request: Request,
        scope: str,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        key = _required_idempotency_key(request)
        reservation = _scan_store_call(
            lambda: request.app.state.run_store.reserve_idempotent_action(
                scope,
                key,
                _request_fingerprint(payload),
            )
        )
        replay = reservation.get("response") if reservation.get("replayed") else None
        return reservation, dict(replay) if isinstance(replay, dict) else None

    def _complete_scan_action(request: Request, reservation: dict[str, Any], response: dict[str, Any]) -> None:
        _scan_store_call(
            lambda: request.app.state.run_store.complete_idempotent_action(
                str(reservation["action_id"]),
                response,
            )
        )

    def _catalog_track_store_call(callback: Callable[[], Any]) -> dict[str, Any]:
        try:
            return dict(callback())
        except ApiError:
            raise
        except ValueError as exc:
            code = str(exc)
            details = {
                "company_catalog_not_found": (404, "Company catalog entry was not found.", "Choose a catalog entry and retry."),
                "company_catalog_discovery_only": (422, "This catalog entry is discovery-only.", "Choose a trackable catalog entry."),
                "provider_config_invalid": (422, "Catalog provider configuration is invalid.", "Choose another catalog entry."),
                "catalog_company_already_tracked": (409, "Company catalog entry is already tracked.", "Refresh tracked companies and retry."),
                "idempotency_conflict": (409, "Idempotency-Key was already used for another request.", "Use a new Idempotency-Key."),
                "idempotency_in_progress": (409, "An earlier Track request is still in progress.", "Retry after the earlier request completes."),
            }.get(code)
            if details is None:
                raise ApiError(500, "tracked_company_persistence_failed", "Tracked company could not be saved.", retryable=True, action="Retry the Track request.") from exc
            status, message, action = details
            raise ApiError(status, code, message, action=action) from exc
        except Exception as exc:
            raise ApiError(500, "tracked_company_persistence_failed", "Tracked company could not be saved.", retryable=True, action="Retry the Track request.") from exc

    @app.get("/company-catalog")
    def get_company_catalog(
        request: Request,
        search: str = "",
        provider_id: str = "",
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        page, page_size = _validated_page(page, page_size)
        normalized_provider = provider_id.strip().casefold()
        if normalized_provider and normalized_provider not in {
            record.provider_id.casefold() for record in BUNDLED_COMPANY_CATALOG
        }:
            raise ApiError(
                422,
                "validation_failed",
                "Request validation failed.",
                field_errors=[
                    {"field": "provider_id", "code": "invalid_value", "message": "Provider filter is unsupported."}
                ],
                action="Choose a supported provider filter.",
            )
        try:
            result = request.app.state.run_store.query_company_catalog(
                search=search.strip(), provider_id=normalized_provider, page=page, page_size=page_size
            )
        except ApiError:
            raise
        except Exception as exc:
            raise ApiError(
                500,
                "company_catalog_read_failed",
                "Company catalog could not be loaded.",
                retryable=True,
                action="Retry the catalog request.",
            ) from exc
        return _collection_response(
            list(result.get("items") or result.get("data") or []),
            page=page,
            page_size=page_size,
            total_items=int(result.get("total") or 0),
            meta={},
        )

    @app.post("/company-catalog/actions/track", status_code=201)
    def track_company_from_catalog(
        request: Request,
        body: CompanyCatalogTrackRequest,
    ) -> JSONResponse:
        key = _required_idempotency_key(request)
        payload = body.model_dump(mode="json")
        result = _catalog_track_store_call(
            lambda: request.app.state.run_store.track_company_from_catalog(
                catalog_id=body.catalog_id,
                idempotency_key=key,
                request_fingerprint=_request_fingerprint(payload),
            )
        )
        return JSONResponse(
            status_code=201 if result.get("created") else 200,
            content={"data": result["resource"]},
        )

    @app.get("/tracked-companies")
    def get_tracked_companies(
        request: Request,
        search: str = "",
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        page, page_size = _validated_page(page, page_size)
        result = _scan_store_call(
            lambda: request.app.state.run_store.query_tracked_companies(
                search=search.strip(), page=page, page_size=page_size
            )
        )
        return _collection_response(
            list(result.get("items") or result.get("data") or []),
            page=page,
            page_size=page_size,
            total_items=int(result.get("total") or 0),
            meta=dict(result.get("meta") or {}),
        )

    @app.post("/tracked-companies/actions/verify")
    def verify_tracked_company(body: TrackedCompanyWriteRequest) -> dict[str, Any]:
        return _data_response(_verify_tracked_company_input(body))

    @app.post("/tracked-companies", status_code=201)
    def post_tracked_company(
        request: Request,
        body: TrackedCompanyWriteRequest,
    ) -> dict[str, Any]:
        verified = _verify_tracked_company_input(body)
        reservation, replay = _reserve_scan_action(request, "tracked-companies:create", verified)
        if replay is not None:
            return _data_response(replay)
        resource = _scan_store_call(
            lambda: request.app.state.run_store.create_tracked_company(**verified)
        )
        _complete_scan_action(request, reservation, resource)
        return _data_response(resource)

    @app.get("/scans")
    def get_scans(
        request: Request,
        lifecycle: str = "active",
        execution_status: str | None = None,
        usable_for_run: bool | None = None,
        search: str = "",
        page: int = 1,
        page_size: int = 20,
        date_range: str = "today",
        timezone: str | None = None,
    ) -> dict[str, Any]:
        page, page_size = _validated_page(page, page_size)
        if lifecycle not in {"active", "archived"}:
            raise ApiError(422, "validation_failed", "Lifecycle must be active or archived.")
        result = _scan_store_call(
            lambda: request.app.state.run_store.query_scans(
                lifecycle=lifecycle,
                execution_status=execution_status,
                usable_for_run=usable_for_run,
                search=search.strip(),
                page=page,
                page_size=page_size,
                date_range=date_range,
                timezone=timezone,
            )
        )
        return _collection_response(
            list(result.get("items") or result.get("data") or []),
            page=page,
            page_size=page_size,
            total_items=int(result.get("total") or 0),
            meta=dict(result.get("meta") or {}),
        )

    @app.post("/scans", status_code=201)
    def post_scan(request: Request, body: ScanCreateRequest) -> dict[str, Any]:
        payload = body.model_dump(mode="json")
        reservation, replay = _reserve_scan_action(request, "scans:create", payload)
        if replay is not None:
            return _data_response(replay)
        resource = _scan_store_call(
            lambda: request.app.state.run_store.create_scan(
                request=payload,
                idempotency_action_id=str(reservation["action_id"]),
            )
        )
        try:
            request.app.state.enqueue_scan(str(resource["scan_id"]))
        except Exception as exc:
            from fitcv_cp import sqlite_store

            resource = sqlite_store.fail_scan_execution(
                str(resource["scan_id"]),
                error_code="scan_enqueue_failed",
                error_message=str(exc),
            )
        _complete_scan_action(request, reservation, resource)
        return _data_response(resource)

    @app.get("/scans/{scan_id}")
    def get_scan(request: Request, scan_id: str) -> dict[str, Any]:
        resource = _scan_store_call(lambda: request.app.state.run_store.get_scan_detail(scan_id))
        if resource is None:
            raise ApiError(404, "scan_not_found", "Scan was not found.")
        return _data_response(resource)

    @app.get("/scans/{scan_id}/events")
    def get_scan_events(
        request: Request,
        scan_id: str,
        cursor: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        if _scan_store_call(lambda: request.app.state.run_store.get_scan_detail(scan_id)) is None:
            raise ApiError(404, "scan_not_found", "Scan was not found.")
        page = _scan_store_call(
            lambda: request.app.state.run_store.get_process_events(
                "scan", scan_id, limit=limit, cursor=cursor
            )
        )
        return _data_response(page)

    @app.get("/scans/{scan_id}/jobs")
    def get_scan_jobs(
        request: Request,
        scan_id: str,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        page, page_size = _validated_page(page, page_size)
        result = _scan_store_call(
            lambda: request.app.state.run_store.query_scan_jobs(
                scan_id, page=page, page_size=page_size
            )
        )
        return _collection_response(
            list(result.get("items") or result.get("data") or []),
            page=page,
            page_size=page_size,
            total_items=int(result.get("total") or 0),
            meta=dict(result.get("meta") or {}),
        )

    @app.get("/scans/{scan_id}/output")
    def get_scan_output(request: Request, scan_id: str, download: bool = False) -> Response:
        output = _scan_store_call(lambda: request.app.state.run_store.get_scan_output(scan_id))
        if output is None:
            raise ApiError(404, "scan_not_found", "Scan was not found.")
        content = str(output["output_json"]).encode("utf-8")
        safe_scan_id = re.sub(r"[^A-Za-z0-9._-]+", "-", scan_id).strip("-") or "scan"
        headers = {
            "ETag": f'"{output["sha256"]}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Length": str(len(content)),
        }
        if download:
            headers["Content-Disposition"] = f'attachment; filename="{safe_scan_id}.json"'
        return Response(content=content, media_type="application/json; charset=utf-8", headers=headers)

    @app.post("/scans/{scan_id}/actions/cancel", status_code=202)
    def cancel_scan(request: Request, scan_id: str, body: ScanRunAgainRequest) -> dict[str, Any]:
        payload = {"scan_id": scan_id, **body.model_dump(mode="json")}
        reservation, replay = _reserve_scan_action(request, f"scans:{scan_id}:cancel", payload)
        if replay is not None:
            return _data_response(replay)
        resource = _scan_store_call(
            lambda: request.app.state.run_store.request_scan_cancel(
                scan_id, expected_revision=body.expected_revision
            )
        )
        _complete_scan_action(request, reservation, resource)
        return _data_response(resource)

    @app.post("/scans/{scan_id}/actions/run-again", status_code=201)
    def run_scan_again(request: Request, scan_id: str, body: ScanRunAgainRequest) -> dict[str, Any]:
        original = _scan_store_call(lambda: request.app.state.run_store.get_scan_detail(scan_id))
        if original is None:
            raise ApiError(404, "scan_not_found", "Scan was not found.")
        payload = {"scan_id": scan_id, **body.model_dump(mode="json")}
        reservation, replay = _reserve_scan_action(request, f"scans:{scan_id}:run-again", payload)
        if replay is not None:
            return _data_response(replay)
        logical_input = dict(original.get("input") or {})
        if body.scan_name:
            logical_input["scan_name"] = body.scan_name
        resource = _scan_store_call(
            lambda: request.app.state.run_store.create_scan(
                request=logical_input,
                rerun_of_scan_id=scan_id,
                idempotency_action_id=str(reservation["action_id"]),
            )
        )
        try:
            request.app.state.enqueue_scan(str(resource["scan_id"]))
        except Exception as exc:
            from fitcv_cp import sqlite_store

            resource = sqlite_store.fail_scan_execution(
                str(resource["scan_id"]), error_code="scan_enqueue_failed", error_message=str(exc)
            )
        _complete_scan_action(request, reservation, resource)
        return _data_response(resource)

    def _transition_scans(
        request: Request,
        body: ScanLifecycleRequest,
        target: str,
    ) -> dict[str, Any]:
        payload = body.model_dump(mode="json")
        reservation, replay = _reserve_scan_action(request, f"scans:{target}", payload)
        if replay is not None:
            return _data_response(replay)
        result = _scan_store_call(
            lambda: request.app.state.run_store.transition_scan_lifecycle(
                payload["items"], target=target
            )
        )
        _complete_scan_action(request, reservation, result)
        return _data_response(result)

    @app.post("/scans/actions/archive")
    def archive_scans(request: Request, body: ScanLifecycleRequest) -> dict[str, Any]:
        return _transition_scans(request, body, "archived")

    @app.post("/scans/actions/unarchive")
    def unarchive_scans(request: Request, body: ScanLifecycleRequest) -> dict[str, Any]:
        return _transition_scans(request, body, "active")

    @app.post("/scans/actions/delete-archived/preview")
    def preview_delete_scans(request: Request, body: ScanDeletePreviewRequest) -> dict[str, Any]:
        result = _scan_store_call(
            lambda: request.app.state.run_store.preview_delete_archived_scans(body.scan_ids)
        )
        return _data_response(result)

    @app.post("/scans/actions/delete-archived")
    def delete_scans(request: Request, body: ScanDeleteRequest) -> dict[str, Any]:
        payload = body.model_dump(mode="json")
        reservation, replay = _reserve_scan_action(request, "scans:delete", payload)
        if replay is not None:
            return _data_response(replay)
        result = _scan_store_call(
            lambda: request.app.state.run_store.delete_archived_scans(
                body.scan_ids, preview_revision=body.preview_revision
            )
        )
        _complete_scan_action(request, reservation, result)
        return _data_response(result)

    @app.post("/runs", status_code=201)
    async def trigger_run(request: Request) -> dict[str, Any]:
        content_type = str(request.headers.get("content-type") or "").lower()
        if "application/json" in content_type:
            try:
                req = TriggerRequest.model_validate(await request.json())
            except PydanticValidationError as exc:
                raise ApiError(
                    422,
                    "validation_failed",
                    "Request validation failed.",
                    field_errors=[
                        {
                            "field": ".".join(str(part) for part in error["loc"]),
                            "code": "invalid_value",
                            "message": str(error["msg"]),
                        }
                        for error in exc.errors()
                    ],
                    action="Fix highlighted fields and retry.",
                ) from exc
            replay_requested = bool(
                req.source_run_id or req.reuse_run or req.start_stage or req.stop_after_stage
            )
            if replay_requested:
                if req.source_mode != "path":
                    raise ApiError(
                        422,
                        "stage_replay_invalid_source_mode",
                        "Stage replay requires source_mode='path'.",
                        action="Provide source_run_id with source_mode='path'.",
                    )
                if not req.source_run_id:
                    raise ApiError(
                        422,
                        "stage_replay_source_required",
                        "source_run_id is required for stage replay.",
                        action="Provide a retained source run ID or omit replay fields.",
                    )
                if req.run_mode not in {"run_all", "stage_replay"}:
                    raise ApiError(
                        422,
                        "stage_replay_invalid_run_mode",
                        "Stage replay requests must use run_mode='stage_replay'.",
                        action="Set run_mode to stage_replay.",
                    )
                bootstrap = _prepare_stage_replay_bootstrap(
                    source_run_id=req.source_run_id,
                    start_stage=req.start_stage,
                    stop_after_stage=req.stop_after_stage,
                )
                source = bootstrap["source"]
                return _execute_trigger_with_inputs(
                    jobs_path=str(getattr(source, "jobs_path", "") or "stage-replay"),
                    config_path=req.config_path,
                    triggered_by=req.triggered_by,
                    config_overrides=req.config_overrides,
                    jobs_input_source="stage_replay",
                    jobs_input_json=bootstrap["jobs_input_json"],
                    jobs_input_manifest_json=bootstrap["jobs_input_manifest_json"],
                    candidate_profile_source=bootstrap["candidate_profile_source"],
                    candidate_profile_json=bootstrap["candidate_profile_json"],
                    run_mode="stage_replay",
                    checkpoint_payload=bootstrap["checkpoint_payload"],
                    replay_context=bootstrap["replay_context"],
                    run_name=f"stage-replay-{source.run_id}",
                )
            if req.source_mode == "scanner":
                try:
                    scanner_request = build_scanner_request(
                        provider=req.provider,
                        company_name=req.company_name,
                        careers_url=req.careers_url,
                        keywords=req.keywords,
                        max_jobs=req.max_jobs,
                        timeout_seconds=req.timeout_seconds,
                    )
                    acquisition = acquire_scanner_jobs(scanner_request)
                    if not acquisition.artifact.jobs:
                        raise JobSourceError(
                            "empty_job_input", "Scanner returned no matching jobs"
                        )
                except JobSourceError as exc:
                    raise _job_source_api_error(exc) from exc
                return _execute_trigger_with_inputs(
                    jobs_path=scanner_request.careers_url,
                    config_path=req.config_path,
                    triggered_by=req.triggered_by,
                    config_overrides=req.config_overrides,
                    canonical_jobs=acquisition.artifact,
                    jobs_input_source="scanner",
                    jobs_input_manifest_json=_json.dumps(
                        {
                            "provider_id": acquisition.provider_id,
                            "selection_mode": acquisition.selection_mode,
                            "company_name": scanner_request.company_name,
                            "careers_url": scanner_request.careers_url,
                            "keywords": list(scanner_request.keywords),
                            "max_jobs": scanner_request.max_jobs,
                            "timeout_seconds": scanner_request.timeout_seconds,
                            "retrieved_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    candidate_profile_source="default_config",
                    candidate_profile_json=_resolve_default_candidate_profile_snapshot(req.config_path),
                    run_mode=req.run_mode,
                )
            return _execute_trigger(
                jobs_path=req.jobs_path,
                config_path=req.config_path,
                triggered_by=req.triggered_by,
                config_overrides=req.config_overrides,
                max_jobs=req.max_jobs,
                run_mode=req.run_mode,
            )

        key = _required_idempotency_key(request)
        form = await request.form()
        scan_ids = _ordered_unique_strings(list(form.getlist("scan_ids")))
        if scan_ids:
            upload = form.get("jobs_file")
            upload_name = str(getattr(upload, "filename", "") or "").strip()
            merged_jobs: list[dict[str, Any]] = []
            profile_id = str(form.get("profile_id") or "").strip()
            if not profile_id:
                raise ApiError(
                    422,
                    "validation_failed",
                    "Candidate Profile is required.",
                    field_errors=[
                        {"field": "profile_id", "code": "required", "message": "Select a Candidate Profile."}
                    ],
                )
            profile = _scan_store_call(
                lambda: request.app.state.run_store.get_candidate_profile(profile_id)
            )
            if profile is None or not bool(profile.get("is_active")):
                raise ApiError(
                    409,
                    "candidate_profile_unavailable",
                    "Candidate Profile is not available for Runs.",
                )
            sources: list[dict[str, Any]] = []
            if upload_name:
                upload_bytes = await upload.read()
                try:
                    decoded_upload = _json.loads(upload_bytes.decode("utf-8"))
                except (UnicodeDecodeError, _json.JSONDecodeError) as exc:
                    raise ApiError(
                        422,
                        "validation_failed",
                        "Uploaded job data must be UTF-8 JSON.",
                        field_errors=[
                            {"field": "jobs_file", "code": "invalid_json", "message": "Choose a valid UTF-8 JSON file."}
                        ],
                    ) from exc
                if not isinstance(decoded_upload, list):
                    raise ApiError(422, "validation_failed", "Uploaded job data must be a JSON array.")
                try:
                    upload_artifact = canonicalize_jobs(decoded_upload)
                except ValueError as exc:
                    raise ApiError(422, "validation_failed", str(exc)) from exc
                merged_jobs.extend(upload_artifact.jobs)
                sources.append(
                    {
                        "type": "upload",
                        "filename": upload_name,
                        "record_count": len(upload_artifact.jobs),
                        "sha256": upload_artifact.sha256,
                        "byte_length": len(upload_artifact.json_text.encode("utf-8")),
                    }
                )
            for scan_id in scan_ids:
                scan = _scan_store_call(
                    lambda scan_id=scan_id: request.app.state.run_store.get_scan_detail(scan_id)
                )
                if scan is None or not bool(dict(scan.get("capabilities") or {}).get("use_for_run")):
                    raise ApiError(
                        409,
                        "scan_not_usable",
                        f"Scan {scan_id} is not usable for a Run.",
                        data={"scan_id": scan_id},
                        action="Refresh eligible Scan outputs and reselect.",
                    )
                output = _scan_store_call(
                    lambda scan_id=scan_id: request.app.state.run_store.get_scan_output(scan_id)
                )
                if output is None:
                    raise ApiError(409, "scan_output_integrity_failed", f"Scan {scan_id} output is unavailable.")
                refreshed_scan = _scan_store_call(
                    lambda scan_id=scan_id: request.app.state.run_store.get_scan_detail(scan_id)
                )
                if refreshed_scan is None or not bool(dict(refreshed_scan.get("capabilities") or {}).get("use_for_run")):
                    raise ApiError(
                        409,
                        "scan_not_usable",
                        f"Scan {scan_id} changed while Run sources were being resolved.",
                        data={"scan_id": scan_id},
                    )
                merged_jobs.extend(_json.loads(str(output["output_json"])))
                sources.append(
                    {
                        "type": "scan",
                        "scan_id": scan_id,
                        "scan_name": scan.get("scan_name"),
                        "record_count": scan.get("output_record_count"),
                        "sha256": output.get("sha256"),
                    }
                )
            fingerprint_payload = {
                "profile_id": profile_id,
                "run_name": str(form.get("run_name") or "").strip(),
                "sources": sources,
            }
            try:
                action = request.app.state.run_store.reserve_idempotent_action(
                    "runs.trigger.managed",
                    key,
                    _request_fingerprint(fingerprint_payload),
                )
            except ValueError as exc:
                raise ApiError(409, "idempotency_conflict", "Idempotency-Key was already used for a different Run request.") from exc
            if action.get("replayed") and action.get("response") is not None:
                return _data_response(dict(action["response"]))
            mock_executor = getattr(request.app.state, "managed_run_result_fn", None)
            if mock_executor is not None:
                result = mock_executor(sources)
            else:
                try:
                    artifact = canonicalize_jobs(merged_jobs)
                except ValueError as exc:
                    raise ApiError(422, "validation_failed", str(exc)) from exc
                profile_snapshot = attach_managed_candidate_profile_provenance(
                    dict(profile.get("profile") or {}),
                    candidate_profile_id=profile_id,
                    revision=profile.get("revision"),
                    checksum=profile.get("checksum"),
                )
                profile_snapshot.setdefault("name", profile.get("name"))
                source_kind = "combined" if upload_name else "scan"
                result = _execute_trigger_with_inputs(
                    jobs_path=upload_name or scan_ids[0],
                    config_path=str(form.get("config_path") or ".env.yaml"),
                    triggered_by="admin",
                    config_overrides={},
                    run_name=str(form.get("run_name") or "").strip() or None,
                    canonical_jobs=artifact,
                    jobs_input_source=source_kind,
                    jobs_input_manifest_json=_json.dumps({"sources": sources}, ensure_ascii=False, sort_keys=True),
                    run_input_contract_version="managed_v1",
                    candidate_profile_source=profile_id,
                    candidate_profile_json=_json.dumps(profile_snapshot, ensure_ascii=False, sort_keys=True),
                )
            request.app.state.run_store.complete_idempotent_action(str(action["action_id"]), result)
            return _data_response(result)
        source_mode = str(form.get("source_mode") or "upload").strip().lower()
        if source_mode == "scanner":
            candidate_profile_id = str(form.get("profile_id") or "").strip()
            if not candidate_profile_id:
                raise ApiError(
                    422,
                    "validation_failed",
                    "Candidate Profile is required.",
                    field_errors=[
                        {"field": "profile_id", "code": "required", "message": "Select a Candidate Profile."}
                    ],
                    action="Select a Candidate Profile and retry.",
                )
            profile = _resolve_run_store().get_candidate_profile(candidate_profile_id)
            if profile is None or not bool(profile.get("is_active")):
                raise ApiError(
                    409,
                    "candidate_profile_unavailable",
                    "Candidate Profile is not available for Runs.",
                    action="Refresh Candidate Profiles and select an Active, Succeeded profile.",
                )
            try:
                max_jobs = int(str(form.get("max_jobs") or "50"))
                timeout_seconds = int(str(form.get("timeout_seconds") or "60"))
            except ValueError as exc:
                raise ApiError(
                    422,
                    "invalid_scanner_request",
                    "max_jobs and timeout_seconds must be integers.",
                    action="Fix scanner fields and retry.",
                ) from exc
            keyword_values = [
                line
                for value in form.getlist("keywords")
                for line in str(value or "").splitlines()
            ]
            try:
                scanner_request = build_scanner_request(
                    provider=str(form.get("provider") or "auto"),
                    company_name=str(form.get("company_name") or ""),
                    careers_url=str(form.get("careers_url") or ""),
                    keywords=keyword_values,
                    max_jobs=max_jobs,
                    timeout_seconds=timeout_seconds,
                )
                acquisition = acquire_scanner_jobs(scanner_request)
            except JobSourceError as exc:
                raise _job_source_api_error(exc) from exc
            run_name = str(form.get("run_name") or "").strip() or scanner_request.company_name
            if len(run_name) > 120:
                raise ApiError(
                    422,
                    "validation_failed",
                    "Run Name is too long.",
                    field_errors=[
                        {"field": "run_name", "code": "max_length", "message": "Use 120 characters or fewer."}
                    ],
                    action="Shorten Run Name and retry.",
                )
            profile_snapshot = attach_managed_candidate_profile_provenance(
                dict(profile.get("profile") or {}),
                candidate_profile_id=candidate_profile_id,
                revision=profile.get("revision"),
                checksum=profile.get("checksum"),
            )
            profile_snapshot.setdefault("name", profile.get("name"))
            fingerprint_payload = {
                "jobs_sha256": acquisition.artifact.sha256,
                "candidate_profile_id": candidate_profile_id,
                "candidate_profile_revision": profile.get("revision"),
                "run_name": run_name,
                "provider_id": acquisition.provider_id,
                "selection_mode": acquisition.selection_mode,
                "company_name": scanner_request.company_name,
                "careers_url": scanner_request.careers_url,
                "keywords": list(scanner_request.keywords),
                "max_jobs": scanner_request.max_jobs,
                "timeout_seconds": scanner_request.timeout_seconds,
            }
            try:
                action = _resolve_run_store().reserve_idempotent_action(
                    "runs.trigger", key, _request_fingerprint(fingerprint_payload)
                )
            except ValueError as exc:
                raise ApiError(
                    409,
                    "idempotency_conflict",
                    "Idempotency key was already used for a different request.",
                    action="Retry with a new Idempotency-Key.",
                ) from exc
            if action.get("replayed") and action.get("response") is not None:
                replay = dict(action["response"])
                if replay.get("backend_status") == "failed" and replay.get("error_code") == "orchestration_enqueue":
                    return JSONResponse(status_code=503, content=_run_enqueue_failure_response(replay))
                return _data_response(replay)
            try:
                result = _execute_trigger_with_inputs(
                    jobs_path=scanner_request.careers_url,
                    config_path=str(form.get("config_path") or ".env.yaml"),
                    triggered_by=str(form.get("triggered_by") or "admin"),
                    config_overrides={},
                    run_name=run_name,
                    canonical_jobs=acquisition.artifact,
                    jobs_input_source="scanner",
                    jobs_input_manifest_json=_json.dumps(
                        {
                            "provider_id": acquisition.provider_id,
                            "selection_mode": acquisition.selection_mode,
                            "company_name": scanner_request.company_name,
                            "careers_url": scanner_request.careers_url,
                            "keywords": list(scanner_request.keywords),
                            "max_jobs": scanner_request.max_jobs,
                            "timeout_seconds": scanner_request.timeout_seconds,
                            "retrieved_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    candidate_profile_source=candidate_profile_id,
                    candidate_profile_json=_json.dumps(profile_snapshot, ensure_ascii=False),
                )
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                failed_run_id = str(detail.get("run_id") or "")
                if exc.status_code != 503 or not failed_run_id:
                    raise
                resource = _resolve_run_store().get_run_detail(failed_run_id) or {
                    "run_id": failed_run_id,
                    "backend_status": "failed",
                    "error_code": "orchestration_enqueue",
                    "error_message": str(detail.get("message") or "Run could not be queued."),
                }
                response = {**resource, "action_id": action["action_id"]}
                _resolve_run_store().complete_idempotent_action(str(action["action_id"]), response)
                return JSONResponse(status_code=503, content=_run_enqueue_failure_response(response))
            resource = _resolve_run_store().get_run_detail(str(result["run_id"])) or result
            response = {**resource, "action_id": action["action_id"]}
            _resolve_run_store().complete_idempotent_action(str(action["action_id"]), response)
            return _data_response(response)
        if source_mode != "upload":
            raise ApiError(
                422,
                "validation_failed",
                f"Unsupported source_mode: {source_mode}",
                action="Choose upload or scanner.",
            )
        uploads = [item for item in form.getlist("jobs_file") if getattr(item, "filename", None)]
        if len(uploads) != 1:
            raise ApiError(
                422,
                "validation_failed",
                "Exactly one jobs file is required.",
                field_errors=[
                    {
                        "field": "jobs_file",
                        "code": "invalid_count",
                        "message": "Upload exactly one JSON or JSONL file.",
                    }
                ],
                action="Choose one job file and retry.",
            )
        upload = uploads[0]
        filename = Path(str(upload.filename)).name
        extension = Path(filename).suffix.lower()
        if extension not in {".json", ".jsonl"}:
            raise ApiError(
                422,
                "validation_failed",
                "Job file type is not supported.",
                field_errors=[
                    {
                        "field": "jobs_file",
                        "code": "unsupported_file_type",
                        "message": "Use .json or .jsonl.",
                    }
                ],
                action="Choose a JSON or JSONL file and retry.",
            )
        raw_bytes = await upload.read()
        if not raw_bytes or len(raw_bytes) > 50 * 1024 * 1024:
            raise ApiError(
                422,
                "validation_failed",
                "Job file size is invalid.",
                field_errors=[
                    {
                        "field": "jobs_file",
                        "code": "invalid_size",
                        "message": "File must be non-empty and no larger than 50 MB.",
                    }
                ],
                action="Choose a valid file and retry.",
            )
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ApiError(
                422,
                "validation_failed",
                "Job file must use UTF-8.",
                field_errors=[
                    {"field": "jobs_file", "code": "invalid_encoding", "message": "Use UTF-8."}
                ],
                action="Save the file as UTF-8 and retry.",
            ) from exc
        try:
            if extension == ".json":
                parsed_jobs = _json.loads(text)
            else:
                parsed_jobs = []
                for line_number, line in enumerate(text.splitlines(), start=1):
                    if not line.strip():
                        continue
                    row = _json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError(f"line {line_number} must be an object")
                    parsed_jobs.append(row.get("raw_job") if isinstance(row.get("raw_job"), dict) else row)
        except (_json.JSONDecodeError, ValueError) as exc:
            raise ApiError(
                422,
                "validation_failed",
                "Job file contains invalid JSON.",
                field_errors=[
                    {"field": "jobs_file", "code": "invalid_json", "message": str(exc)}
                ],
                action="Fix the file and retry.",
            ) from exc
        if not isinstance(parsed_jobs, list) or not parsed_jobs or any(
            not isinstance(job, dict) for job in parsed_jobs
        ):
            raise ApiError(
                422,
                "validation_failed",
                "Job file must contain one or more job objects.",
                field_errors=[
                    {
                        "field": "jobs_file",
                        "code": "invalid_record_grain",
                        "message": "Use a JSON array of objects or one JSON object per JSONL line.",
                    }
                ],
                action="Fix the file and retry.",
            )
        candidate_profile_id = str(form.get("profile_id") or "").strip()
        if not candidate_profile_id:
            raise ApiError(
                422,
                "validation_failed",
                "Candidate Profile is required.",
                field_errors=[
                    {"field": "profile_id", "code": "required", "message": "Select a Candidate Profile."}
                ],
                action="Select a Candidate Profile and retry.",
            )
        profile = _resolve_run_store().get_candidate_profile(candidate_profile_id)
        if profile is None or not bool(profile.get("is_active")):
            raise ApiError(
                409,
                "candidate_profile_unavailable",
                "Candidate Profile is not available for Runs.",
                action="Refresh Candidate Profiles and select an Active, Succeeded profile.",
            )
        run_name = str(form.get("run_name") or "").strip() or Path(filename).stem
        if len(run_name) > 120:
            raise ApiError(
                422,
                "validation_failed",
                "Run Name is too long.",
                field_errors=[
                    {"field": "run_name", "code": "max_length", "message": "Use 120 characters or fewer."}
                ],
                action="Shorten Run Name and retry.",
            )
        try:
            artifact = canonicalize_jobs(parsed_jobs)
        except ValueError as exc:
            raise ApiError(
                422,
                "validation_failed",
                f"Job file violates the FitCV input contract: {exc}",
                action="Fix the file and retry.",
            ) from exc
        profile_snapshot = attach_managed_candidate_profile_provenance(
            dict(profile.get("profile") or {}),
            candidate_profile_id=candidate_profile_id,
            revision=profile.get("revision"),
            checksum=profile.get("checksum"),
        )
        profile_snapshot.setdefault("name", profile.get("name"))
        fingerprint_payload = {
            "jobs_sha256": artifact.sha256,
            "candidate_profile_id": candidate_profile_id,
            "candidate_profile_revision": profile.get("revision"),
            "run_name": run_name,
        }
        try:
            action = _resolve_run_store().reserve_idempotent_action(
                "runs.trigger",
                key,
                _request_fingerprint(fingerprint_payload),
            )
        except ValueError as exc:
            raise ApiError(
                409,
                "idempotency_conflict",
                "Idempotency key was already used for a different request.",
                action="Retry with a new Idempotency-Key.",
            ) from exc
        if action.get("replayed") and action.get("response") is not None:
            replay = dict(action["response"])
            if replay.get("backend_status") == "failed" and replay.get("error_code") == "orchestration_enqueue":
                return JSONResponse(status_code=503, content=_run_enqueue_failure_response(replay))
            return _data_response(replay)
        try:
            result = _execute_trigger_with_inputs(
                jobs_path=filename,
                config_path=str(form.get("config_path") or ".env.yaml"),
                triggered_by=str(form.get("triggered_by") or "admin"),
                config_overrides={},
                run_name=run_name,
                canonical_jobs=artifact,
                jobs_input_source="upload",
                jobs_input_manifest_json=_json.dumps(
                    {
                        "source_filenames": [filename],
                        "media_type": str(getattr(upload, "content_type", None) or "application/json"),
                        "byte_length": len(raw_bytes),
                        "sha256": fingerprint_payload["jobs_sha256"],
                    },
                    sort_keys=True,
                ),
                candidate_profile_source=candidate_profile_id,
                candidate_profile_json=_json.dumps(profile_snapshot, ensure_ascii=False),
                run_mode=str(form.get("run_mode") or "run_all"),
            )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            failed_run_id = str(detail.get("run_id") or "")
            if exc.status_code != 503 or not failed_run_id:
                raise
            resource = _resolve_run_store().get_run_detail(failed_run_id) or {
                "run_id": failed_run_id,
                "backend_status": "failed",
                "error_code": "orchestration_enqueue",
                "error_message": str(detail.get("message") or "Run could not be queued."),
            }
            response = {**resource, "action_id": action["action_id"]}
            _resolve_run_store().complete_idempotent_action(str(action["action_id"]), response)
            return JSONResponse(status_code=503, content=_run_enqueue_failure_response(response))
        resource = _resolve_run_store().get_run_detail(str(result["run_id"])) or result
        response = {**resource, "action_id": action["action_id"]}
        _resolve_run_store().complete_idempotent_action(str(action["action_id"]), response)
        return _data_response(response)

    @app.post("/admin/upload-trigger", status_code=201)
    async def upload_trigger(
        jobs_files: list[UploadFile] = File(default_factory=list),
        jobs_file: UploadFile | None = File(None),
        jobs_path: str = Form("data/sample_jobs.json"),
        jobs_input_mode: str = Form("path"),
        jobs_text: str = Form(""),
        provider: str = Form("auto"),
        company_name: str = Form(""),
        careers_url: str = Form(""),
        keywords: str = Form(""),
        max_jobs: int | None = Form(50),
        timeout_seconds: int = Form(60),
        config_path: str = Form(".env.yaml"),
        run_mode: str = Form("run_all"),
        candidate_profile_id: str = Form(...),
    ) -> dict:
        source_mode = str(jobs_input_mode or "").strip().lower()
        source_path = str(jobs_path or "").strip()
        manifest: dict[str, Any] = {}

        if source_mode == "path":
            source_path, artifact = _resolve_jobs_path_snapshot(
                source_path, max_jobs=max_jobs
            )
            manifest = {"source_path": source_path}
        elif source_mode == "upload":
            effective_files = [upload for upload in jobs_files if upload and upload.filename]
            if not effective_files and jobs_file and jobs_file.filename:
                effective_files = [jobs_file]
            if not effective_files:
                raise ApiError(422, "validation_failed", "jobs_file is required for upload mode.")
            if len(effective_files) > 20:
                raise ApiError(422, "validation_failed", "Upload at most 20 jobs files.")

            merged_jobs: list[dict[str, Any]] = []
            total_bytes = 0
            for upload in effective_files:
                raw_bytes = await upload.read()
                total_bytes += len(raw_bytes)
                if total_bytes > 50 * 1024 * 1024:
                    raise ApiError(422, "validation_failed", "Total upload size exceeds 50 MB.")
                filename = str(upload.filename or "<unknown>")
                try:
                    text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ApiError(
                        422, "validation_failed", f"Invalid UTF-8 in {filename}."
                    ) from exc
                try:
                    parsed = _json.loads(text)
                except _json.JSONDecodeError as exc:
                    if not filename.lower().endswith(".jsonl"):
                        raise ApiError(
                            422, "validation_failed", f"Invalid jobs JSON in {filename}: {exc}"
                        ) from exc
                    parsed = []
                    for line_number, line in enumerate(text.splitlines(), start=1):
                        if not line.strip():
                            continue
                        try:
                            row = _json.loads(line)
                        except _json.JSONDecodeError as line_exc:
                            raise ApiError(
                                422,
                                "validation_failed",
                                f"Invalid jobs JSONL in {filename} at line {line_number}: {line_exc}",
                            ) from line_exc
                        if not isinstance(row, dict):
                            raise ApiError(
                                422,
                                "validation_failed",
                                f"Invalid jobs JSONL in {filename} at line {line_number}: expected object",
                            )
                        parsed.append(
                            row.get("raw_job") if isinstance(row.get("raw_job"), dict) else row
                        )
                if not isinstance(parsed, list) or any(not isinstance(row, dict) for row in parsed):
                    raise ApiError(
                        422, "validation_failed", f"Jobs input in {filename} must be an array of objects."
                    )
                merged_jobs.extend(parsed)
            try:
                artifact = canonicalize_jobs(merged_jobs)
            except ValueError as exc:
                raise ApiError(422, "validation_failed", f"Invalid jobs input: {exc}") from exc
            source_path = str(effective_files[0].filename or "upload.json")
            manifest = {
                "source_filenames": [
                    str(upload.filename or "").strip()
                    for upload in effective_files
                    if str(upload.filename or "").strip()
                ]
            }
        elif source_mode == "paste":
            if not jobs_text.strip():
                raise ApiError(422, "validation_failed", "jobs_text is required for paste mode.")
            try:
                artifact = canonicalize_jobs(_json.loads(jobs_text))
            except (_json.JSONDecodeError, ValueError) as exc:
                raise ApiError(422, "validation_failed", f"Invalid jobs_text: {exc}") from exc
            source_path = "pasted-jobs.json"
        elif source_mode == "scanner":
            try:
                scanner_request = build_scanner_request(
                    provider=provider,
                    company_name=company_name,
                    careers_url=careers_url,
                    keywords=keywords.splitlines(),
                    max_jobs=max_jobs,
                    timeout_seconds=timeout_seconds,
                )
                acquisition = acquire_scanner_jobs(scanner_request)
            except JobSourceError as exc:
                raise _job_source_api_error(exc) from exc
            artifact = acquisition.artifact
            source_path = scanner_request.careers_url
            manifest = {
                "provider_id": acquisition.provider_id,
                "selection_mode": acquisition.selection_mode,
                "company_name": scanner_request.company_name,
                "careers_url": scanner_request.careers_url,
                "keywords": list(scanner_request.keywords),
                "max_jobs": scanner_request.max_jobs,
                "timeout_seconds": scanner_request.timeout_seconds,
                "retrieved_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
        else:
            raise ApiError(
                422,
                "validation_failed",
                f"Unsupported jobs_input_mode: {source_mode}",
                action="Choose path, upload, paste, or scanner.",
            )

        profile = _resolve_run_store().get_candidate_profile(candidate_profile_id)
        if profile is None or not bool(profile.get("is_active")):
            raise ApiError(
                409,
                "candidate_profile_unavailable",
                "Candidate Profile is not available for Runs.",
                action="Refresh Candidate Profiles and select an Active, Succeeded profile.",
            )
        candidate_snapshot = attach_managed_candidate_profile_provenance(
            dict(profile.get("profile") or {}),
            candidate_profile_id=candidate_profile_id,
            revision=profile.get("revision"),
            checksum=profile.get("checksum"),
        )
        candidate_snapshot.setdefault("name", profile.get("name"))

        return _execute_trigger_with_inputs(
            jobs_path=source_path,
            config_path=config_path,
            triggered_by="admin",
            config_overrides={},
            canonical_jobs=artifact,
            jobs_input_source=source_mode,
            jobs_input_manifest_json=_json.dumps(manifest, ensure_ascii=False, sort_keys=True),
            candidate_profile_source=candidate_profile_id,
            candidate_profile_json=_json.dumps(candidate_snapshot, ensure_ascii=False),
            run_mode=run_mode,
        )

    def _candidate_profile_call(call: Callable[[], Any]) -> Any:
        try:
            return call()
        except RuntimeError as exc:
            if str(exc) == "candidate_profile_backend_unavailable":
                raise ApiError(
                    503,
                    "candidate_profile_backend_unavailable",
                    "Candidate Profile creation backend is not integrated yet.",
                    retryable=False,
                ) from exc
            raise
        except ValueError as exc:
            code = str(getattr(exc, "code", str(exc)))
            status = (
                500
                if code == "candidate_profile_persistence_failed"
                else 404
                if code in {
                    "candidate_profile_attempt_not_found",
                    "candidate_profile_source_not_found",
                    "profile_not_found",
                }
                else 410
                if code in {
                    "candidate_profile_source_purged",
                    "candidate_profile_source_expired",
                }
                else 409
                if code in {
                    "candidate_profile_revision_conflict",
                    "candidate_profile_invalid_transition",
                    "candidate_profile_transition_invalid",
                    "candidate_profile_fingerprint_conflict",
                    "candidate_profile_processing_claim_conflict",
                    "candidate_profile_already_confirmed",
                    "candidate_profile_regeneration_undo_unavailable",
                    "candidate_profile_delete_requires_archive",
                    "candidate_profile_delete_referenced",
                    "candidate_profile_discard_confirmed",
                    "candidate_profile_archived",
                    "candidate_profile_update_unavailable",
                    "idempotency_conflict",
                }
                else 413
                if code in {
                    "candidate_profile_file_too_large",
                    "candidate_profile_model_input_too_large",
                }
                else 415
                if code in {
                    "candidate_profile_file_type_invalid",
                    "candidate_profile_file_media_mismatch",
                }
                else 422
            )
            action = {
                "candidate_profile_field_not_regenerable": "Reload the latest review, then retry regeneration.",
                "candidate_profile_field_not_found": "Reload the latest review, then retry regeneration.",
                "candidate_profile_no_evidence": "Add at least one evidence statement, then approve the baseline again.",
                "candidate_profile_persistence_failed": "Retry confirmation.",
            }.get(code)
            raise ApiError(
                status,
                code,
                "Candidate Profile action could not be completed.",
                retryable=code == "candidate_profile_persistence_failed",
                action=action,
            ) from exc

    def _enqueue_candidate_profile_stage(
        request: Request,
        *,
        attempt_id: str,
        resource: dict[str, Any],
        targets: list[str] | None,
    ) -> None:
        processing = dict(resource.get("processing") or {})
        stage = str(processing.get("stage") or "")
        claim_id = str(processing.get("claim_id") or "")
        expected_revision = int(resource["revision"])
        try:
            request.app.state.enqueue_candidate_profile_stage(
                attempt_id=attempt_id,
                stage=stage,
                claim_id=claim_id,
                expected_revision=expected_revision,
                targets=targets,
            )
        except Exception as exc:
            logger.exception("Candidate Profile processing enqueue failed for %s", attempt_id)
            try:
                _resolve_run_store().fail_candidate_profile_stage(
                    attempt_id,
                    claim_id=claim_id,
                    expected_revision=expected_revision,
                    code="candidate_profile_queue_unavailable",
                    message="Candidate Profile processing queue is unavailable. Restart FitCV, then retry processing.",
                    retryable=True,
                    stage=stage,
                )
            except Exception:
                logger.exception("Could not retain Candidate Profile enqueue failure for %s", attempt_id)
            raise ApiError(
                503,
                "candidate_profile_queue_unavailable",
                "Candidate Profile processing queue is unavailable.",
                retryable=True,
                action="Restart FitCV, then retry processing.",
            ) from exc

    @app.get("/candidate-profile-field-schema")
    def get_candidate_profile_field_schema(request: Request) -> Response:
        resource = candidate_profile_field_schema()
        etag = f'"{resource["checksum"]}"'
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        return JSONResponse(content=_data_response(resource), headers={"ETag": etag})

    @app.get("/candidate-profile-creation-attempts")
    def get_candidate_profile_creation_attempts(
        status: str | None = None,
        search: str = "",
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        page, page_size = _validated_page(page, page_size)
        result = _candidate_profile_call(
            lambda: _resolve_run_store().query_candidate_profile_creation_attempts(
                status=status,
                search=search,
                page=page,
                page_size=page_size,
            )
        )
        return _collection_response(
            list(result.get("items") or []),
            page=page,
            page_size=page_size,
            total_items=int(result.get("total") or 0),
        )

    @app.post(
        "/candidate-profile-creation-attempts",
        status_code=202,
        response_model=CandidateProfileCreationAttemptEnvelope,
    )
    async def create_candidate_profile_creation_attempt(
        request: Request,
        profile_name: str = Form(...),
        profile_file: UploadFile = File(...),
    ) -> dict[str, Any]:
        key = _required_idempotency_key(request)
        content = await profile_file.read()
        store = _resolve_run_store()
        resource = _candidate_profile_call(
            lambda: store.create_candidate_profile_creation_attempt(
                profile_name=profile_name,
                original_filename=str(profile_file.filename or ""),
                media_type=str(profile_file.content_type or "application/octet-stream"),
                content=content,
                idempotency_key=key,
            )
        )
        claimed = _candidate_profile_call(
            lambda: store.claim_candidate_profile_processing(
                resource["attempt_id"],
                stage="base_mapping",
                expected_revision=resource["revision"],
                lease_seconds=900,
            )
        )
        _enqueue_candidate_profile_stage(
            request,
            attempt_id=claimed["attempt_id"],
            resource=claimed,
            targets=None,
        )
        return _data_response(store.get_candidate_profile_creation_attempt(claimed["attempt_id"]) or claimed)

    @app.get(
        "/candidate-profile-creation-attempts/{attempt_id}",
        response_model=CandidateProfileCreationAttemptEnvelope,
    )
    def get_candidate_profile_creation_attempt(attempt_id: str) -> dict[str, Any]:
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().get_candidate_profile_creation_attempt(attempt_id)
        )
        if resource is None:
            raise ApiError(404, "candidate_profile_attempt_not_found", "Candidate Profile attempt not found.")
        return _data_response(resource)

    @app.get("/candidate-profile-creation-attempts/{attempt_id}/source")
    def download_candidate_profile_source(attempt_id: str) -> Response:
        source = _candidate_profile_call(
            lambda: _resolve_run_store().get_candidate_profile_source(attempt_id)
        )
        if source is None:
            raise ApiError(404, "candidate_profile_source_not_found", "Candidate Profile source not found.")
        return Response(
            content=bytes(source["content"]),
            media_type=str(source["media_type"]),
            headers={
                "Content-Disposition": f'attachment; filename="{source["filename"]}"',
                "ETag": f'"{source["checksum"]}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get(
        "/candidate-profile-creation-attempts/{attempt_id}/source-blocks/{source_block_id}",
        response_model=CandidateProfileSourceBlockEnvelope,
    )
    def get_candidate_profile_source_block(attempt_id: str, source_block_id: str) -> dict[str, Any]:
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().get_candidate_profile_source_block(attempt_id, source_block_id)
        )
        if resource is None:
            raise ApiError(404, "candidate_profile_source_not_found", "Candidate Profile source block not found.")
        return _data_response(resource)

    def _candidate_profile_review(attempt_id: str, stage: str) -> dict[str, Any]:
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().get_candidate_profile_review(attempt_id, stage)
        )
        if resource is None:
            raise ApiError(404, "candidate_profile_attempt_not_found", "Candidate Profile attempt not found.")
        return _data_response(resource)

    @app.get(
        "/candidate-profile-creation-attempts/{attempt_id}/baseline",
        response_model=CandidateProfileReviewEnvelope,
    )
    def get_candidate_profile_baseline(attempt_id: str) -> dict[str, Any]:
        return _candidate_profile_review(attempt_id, "baseline")

    @app.get(
        "/candidate-profile-creation-attempts/{attempt_id}/derived",
        response_model=CandidateProfileReviewEnvelope,
    )
    def get_candidate_profile_derived(attempt_id: str) -> dict[str, Any]:
        return _candidate_profile_review(attempt_id, "derived")

    def _patch_candidate_profile_review(
        request: Request,
        attempt_id: str,
        stage: str,
        body: CandidateProfileReviewPatchRequest,
    ) -> dict[str, Any]:
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().patch_candidate_profile_review(
                attempt_id,
                stage,
                expected_revision=body.expected_revision,
                operations=[operation.model_dump() for operation in body.operations],
                idempotency_key=_required_idempotency_key(request),
            )
        )
        return _data_response(resource)

    @app.patch(
        "/candidate-profile-creation-attempts/{attempt_id}/baseline",
        response_model=CandidateProfileReviewEnvelope,
    )
    def patch_candidate_profile_baseline(
        request: Request,
        attempt_id: str,
        body: CandidateProfileReviewPatchRequest,
    ) -> dict[str, Any]:
        return _patch_candidate_profile_review(request, attempt_id, "baseline", body)

    @app.patch(
        "/candidate-profile-creation-attempts/{attempt_id}/derived",
        response_model=CandidateProfileReviewEnvelope,
    )
    def patch_candidate_profile_derived(
        request: Request,
        attempt_id: str,
        body: CandidateProfileReviewPatchRequest,
    ) -> dict[str, Any]:
        return _patch_candidate_profile_review(request, attempt_id, "derived", body)

    def _regenerate_candidate_profile_review(
        request: Request,
        attempt_id: str,
        stage: str,
        body: CandidateProfileRegenerateRequest,
    ) -> dict[str, Any]:
        store = _resolve_run_store()
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().regenerate_candidate_profile_review(
                attempt_id,
                stage,
                expected_revision=body.expected_revision,
                targets=body.targets,
                idempotency_key=_required_idempotency_key(request),
            )
        )
        _enqueue_candidate_profile_stage(
            request,
            attempt_id=attempt_id,
            resource=resource,
            targets=body.targets,
        )
        return _data_response(store.get_candidate_profile_creation_attempt(attempt_id) or resource)

    @app.post(
        "/candidate-profile-creation-attempts/{attempt_id}/baseline/actions/regenerate",
        status_code=202,
        response_model=CandidateProfileCreationAttemptEnvelope,
    )
    def regenerate_candidate_profile_baseline(
        request: Request,
        attempt_id: str,
        body: CandidateProfileRegenerateRequest,
    ) -> dict[str, Any]:
        return _regenerate_candidate_profile_review(request, attempt_id, "baseline", body)

    @app.post(
        "/candidate-profile-creation-attempts/{attempt_id}/derived/actions/regenerate",
        status_code=202,
        response_model=CandidateProfileCreationAttemptEnvelope,
    )
    def regenerate_candidate_profile_derived(
        request: Request,
        attempt_id: str,
        body: CandidateProfileRegenerateRequest,
    ) -> dict[str, Any]:
        return _regenerate_candidate_profile_review(request, attempt_id, "derived", body)

    def _undo_candidate_profile_regeneration(
        request: Request,
        attempt_id: str,
        stage: str,
        body: CandidateProfileUndoRegenerationRequest,
    ) -> dict[str, Any]:
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().undo_candidate_profile_regeneration(
                attempt_id,
                stage,
                expected_revision=body.expected_revision,
                idempotency_key=_required_idempotency_key(request),
            )
        )
        return _data_response(resource)

    @app.post(
        "/candidate-profile-creation-attempts/{attempt_id}/baseline/actions/undo-regeneration",
        response_model=CandidateProfileReviewEnvelope,
    )
    def undo_candidate_profile_baseline_regeneration(
        request: Request,
        attempt_id: str,
        body: CandidateProfileUndoRegenerationRequest,
    ) -> dict[str, Any]:
        return _undo_candidate_profile_regeneration(request, attempt_id, "baseline", body)

    @app.post(
        "/candidate-profile-creation-attempts/{attempt_id}/derived/actions/undo-regeneration",
        response_model=CandidateProfileReviewEnvelope,
    )
    def undo_candidate_profile_derived_regeneration(
        request: Request,
        attempt_id: str,
        body: CandidateProfileUndoRegenerationRequest,
    ) -> dict[str, Any]:
        return _undo_candidate_profile_regeneration(request, attempt_id, "derived", body)

    @app.post(
        "/candidate-profile-creation-attempts/{attempt_id}/baseline/actions/approve",
        status_code=202,
        response_model=CandidateProfileCreationAttemptEnvelope,
    )
    def approve_candidate_profile_baseline(
        request: Request,
        attempt_id: str,
        body: CandidateProfileApproveRequest,
    ) -> dict[str, Any]:
        approval_kwargs: dict[str, Any] = {
            "expected_revision": body.expected_revision,
            "expected_fingerprint": body.expected_fingerprint,
            "idempotency_key": _required_idempotency_key(request),
        }
        if body.derived_action is not None:
            approval_kwargs["derived_action"] = body.derived_action
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().approve_candidate_profile_review(
                attempt_id, "baseline", **approval_kwargs
            )
        )
        if resource["creation_status"] == "deriving":
            _enqueue_candidate_profile_stage(
                request,
                attempt_id=attempt_id,
                resource=resource,
                targets=None,
            )
        return _data_response(
            _resolve_run_store().get_candidate_profile_creation_attempt(attempt_id) or resource
        )

    @app.post(
        "/candidate-profile-creation-attempts/{attempt_id}/derived/actions/approve",
        response_model=CandidateProfileCreationAttemptEnvelope,
    )
    def approve_candidate_profile_derived(
        request: Request,
        attempt_id: str,
        body: CandidateProfileDerivedApproveRequest,
    ) -> dict[str, Any]:
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().approve_candidate_profile_review(
                attempt_id,
                "derived",
                expected_revision=body.expected_revision,
                expected_fingerprint=body.expected_fingerprint,
                expected_baseline_fingerprint=body.expected_baseline_fingerprint,
                idempotency_key=_required_idempotency_key(request),
            )
        )
        return _data_response(resource)

    @app.get(
        "/candidate-profile-creation-attempts/{attempt_id}/confirmation",
        response_model=CandidateProfileConfirmationEnvelope,
    )
    def get_candidate_profile_confirmation(attempt_id: str) -> dict[str, Any]:
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().get_candidate_profile_confirmation(attempt_id)
        )
        if resource is None:
            raise ApiError(404, "candidate_profile_attempt_not_found", "Candidate Profile attempt not found.")
        return _data_response(resource)

    @app.post(
        "/candidate-profile-creation-attempts/{attempt_id}/actions/confirm",
        status_code=201,
        response_model=CandidateProfileEnvelope,
    )
    def confirm_candidate_profile_creation_attempt(
        request: Request,
        attempt_id: str,
        body: CandidateProfileConfirmRequest,
    ) -> dict[str, Any]:
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().confirm_candidate_profile_creation_attempt(
                attempt_id,
                **body.model_dump(),
                idempotency_key=_required_idempotency_key(request),
            )
        )
        return _data_response(resource)

    @app.post(
        "/candidate-profile-creation-attempts/{attempt_id}/actions/retry",
        status_code=202,
        response_model=CandidateProfileCreationAttemptEnvelope,
    )
    def retry_candidate_profile_creation_attempt(
        request: Request,
        attempt_id: str,
        body: CandidateProfileRetryRequest,
    ) -> dict[str, Any]:
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().retry_candidate_profile_creation_attempt(
                attempt_id,
                expected_revision=body.expected_revision,
                idempotency_key=_required_idempotency_key(request),
            )
        )
        if resource.get("creation_status") in {"extracting_base", "deriving"}:
            _enqueue_candidate_profile_stage(
                request,
                attempt_id=attempt_id,
                resource=resource,
                targets=None,
            )
        return _data_response(
            _resolve_run_store().get_candidate_profile_creation_attempt(attempt_id) or resource
        )

    @app.post(
        "/candidate-profile-creation-attempts/{attempt_id}/actions/discard",
        response_model=CandidateProfileDiscardEnvelope,
    )
    def discard_candidate_profile_creation_attempt(
        request: Request,
        attempt_id: str,
        body: CandidateProfileDiscardRequest,
    ) -> dict[str, Any]:
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().discard_candidate_profile_creation_attempt(
                attempt_id,
                expected_revision=body.expected_revision,
                idempotency_key=_required_idempotency_key(request),
            )
        )
        return _data_response(resource)

    @app.get("/candidate-profiles", response_model=CandidateProfileCollectionEnvelope)
    def get_candidate_profiles(
        view: str = "active",
        status: str | None = None,
        search: str = "",
        page: int = 1,
        page_size: int = 20,
        sort: Literal["created_desc"] = "created_desc",
    ) -> dict[str, Any]:
        page, page_size = _validated_page(page, page_size)
        try:
            result = _resolve_run_store().query_candidate_profiles(
                view=view, status=status, search=search, page=page, page_size=page_size,
                sort=sort,
            )
        except ValueError as exc:
            raise ApiError(422, "validation_failed", "Request validation failed.") from exc
        return _collection_response(
            list(result.get("items") or []),
            page=int(result.get("page") or page),
            page_size=int(result.get("page_size") or page_size),
            total_items=int(result.get("total") or 0),
            meta={
                "view": view,
                "status": status,
                "active_count": int(result.get("active_count") or 0),
                "archived_count": int(result.get("archived_count") or 0),
            },
        )

    @app.get("/candidate-profiles/{profile_id}", response_model=CandidateProfileEnvelope)
    def get_candidate_profile_detail(profile_id: str) -> dict[str, Any]:
        resource = _resolve_run_store().get_candidate_profile_detail(profile_id)
        if resource is None:
            raise ApiError(404, "candidate_profile_not_found", "Candidate Profile not found.")
        return _data_response(resource)

    @app.put("/candidate-profiles/{profile_id}", response_model=CandidateProfileEnvelope)
    def update_candidate_profile(
        request: Request, profile_id: str, body: CandidateProfileUpdateRequest
    ) -> dict[str, Any]:
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().update_candidate_profile(
                profile_id,
                canonical=body.canonical,
                expected_revision=body.expected_revision,
                profile_name=body.profile_name,
                idempotency_key=_required_idempotency_key(request),
            )
        )
        return _data_response(resource)

    def get_candidate_profile_runs(
        profile_id: str, page: int = 1, page_size: int = 20
    ) -> dict[str, Any]:
        page, page_size = _validated_page(page, page_size)
        result = _resolve_run_store().query_candidate_profile_runs(
            profile_id, page=page, page_size=page_size
        )
        return _collection_response(
            list(result.get("items") or []), page=page, page_size=page_size,
            total_items=int(result.get("total") or 0),
        )

    def _transition_candidate_profile(
        request: Request,
        profile_id: str,
        body: CandidateProfileLifecycleRequest,
        lifecycle: str,
    ) -> dict[str, Any]:
        key = _required_idempotency_key(request)
        store = _resolve_run_store()
        reservation = store.reserve_idempotent_action(
            f"candidate-profiles:{lifecycle}", key,
            _request_fingerprint({"profile_id": profile_id, "expected_revision": body.expected_revision}),
        )
        if reservation.get("replayed") and reservation.get("response") is not None:
            return _data_response(reservation["response"])
        if reservation.get("replayed"):
            raise ApiError(
                409,
                "idempotency_in_progress",
                "An earlier Candidate Profile action is still in progress.",
                action="Retry after the earlier request completes.",
            )
        try:
            resource = store.transition_candidate_profile_lifecycle(
                profile_id, lifecycle=lifecycle, expected_revision=body.expected_revision
            )
        except ValueError as exc:
            code = str(exc)
            status_code = 404 if code == "profile_not_found" else 409
            raise ApiError(status_code, code, "Candidate Profile could not be updated.") from exc
        store.complete_idempotent_action(str(reservation["action_id"]), resource)
        return _data_response(resource)

    @app.post(
        "/candidate-profiles/{profile_id}/actions/edit",
        status_code=201,
        response_model=CandidateProfileCreationAttemptEnvelope,
    )
    def create_candidate_profile_edit_attempt(
        request: Request,
        profile_id: str,
    ) -> dict[str, Any]:
        key = _required_idempotency_key(request)
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().create_candidate_profile_edit_attempt(
                profile_id,
                idempotency_key=key,
            )
        )
        return _data_response(resource)

    @app.post("/candidate-profiles/{profile_id}/actions/archive", response_model=CandidateProfileEnvelope)
    def archive_candidate_profile(
        request: Request, profile_id: str, body: CandidateProfileLifecycleRequest
    ) -> dict[str, Any]:
        return _transition_candidate_profile(request, profile_id, body, "archived")

    @app.post("/candidate-profiles/{profile_id}/actions/restore", response_model=CandidateProfileEnvelope)
    def restore_candidate_profile(
        request: Request, profile_id: str, body: CandidateProfileLifecycleRequest
    ) -> dict[str, Any]:
        return _transition_candidate_profile(request, profile_id, body, "active")

    @app.post(
        "/candidate-profiles/{profile_id}/actions/delete",
        response_model=CandidateProfileDeleteEnvelope,
    )
    def delete_candidate_profile(
        request: Request, profile_id: str, body: CandidateProfileLifecycleRequest
    ) -> dict[str, Any]:
        resource = _candidate_profile_call(
            lambda: _resolve_run_store().delete_candidate_profile(
                profile_id,
                expected_revision=body.expected_revision,
                idempotency_key=_required_idempotency_key(request),
            )
        )
        return _data_response(resource)

    @app.get("/synonym-policies/{synonym_type}", response_model=SynonymPolicyEnvelope)
    def get_synonym_policy(synonym_type: Literal["skills", "domain", "role_family"]) -> dict[str, Any]:
        return _data_response(_resolve_run_store().get_synonym_policy(synonym_type))

    @app.put("/synonym-policies/{synonym_type}", response_model=SynonymPolicyEnvelope)
    def put_synonym_policy(
        request: Request,
        synonym_type: Literal["skills", "domain", "role_family"],
        body: SynonymPolicyUpdateRequest,
    ) -> dict[str, Any]:
        key = _required_idempotency_key(request)
        store = _resolve_run_store()
        reservation = store.reserve_idempotent_action(
            f"synonym-policies:{synonym_type}:update",
            key,
            _request_fingerprint(body.model_dump()),
        )
        if reservation.get("replayed") and reservation.get("response") is not None:
            return _data_response(reservation["response"])
        parsed = parse_synonym_editor_text(synonym_type, body.editor_text)
        if parsed["issues"]:
            try:
                resource = store.save_synonym_policy_draft(
                    synonym_type,
                    editor_text=body.editor_text,
                    normalized_policy=None,
                    issues=parsed["issues"],
                    expected_draft_revision=body.expected_draft_revision,
                )
            except sqlite_store_module.SynonymPolicyRevisionConflict as exc:
                raise ApiError(409, "revision_conflict", "Synonym policy changed since last read.") from exc
            store.complete_idempotent_action(str(reservation["action_id"]), resource)
            raise ApiError(
                422,
                "synonym_policy_invalid",
                "Synonym policy contains invalid mappings.",
                action="Fix affected entries and save again.",
                data=resource,
            )
        try:
            result = store.activate_synonym_policy_bundle(
                synonym_type,
                editor_text=body.editor_text,
                normalized_policy=parsed["mappings"],
                expected_draft_revision=body.expected_draft_revision,
                expected_active_bundle_revision_id=body.expected_active_bundle_revision_id,
            )
        except sqlite_store_module.SynonymPolicyRevisionConflict as exc:
            raise ApiError(409, "revision_conflict", "Synonym policy changed since last read.") from exc
        try:
            store.repair_active_synonym_policy_mirrors()
        except (OSError, UnicodeError, ValueError):
            pass
        resource = dict(store.get_synonym_policy(synonym_type))
        store.complete_idempotent_action(str(reservation["action_id"]), resource)
        return _data_response(resource)

    @app.get("/synonym-suggestions", response_model=SynonymSuggestionCollectionEnvelope)
    def get_synonym_suggestions(
        type: Literal["skills", "domain", "role_family"] | None = None,
        status: Literal["pending", "approved", "declined"] | None = None,
        search: str = "",
        page: int = 1,
        page_size: int = 20,
        sort: Literal["updated_desc"] = "updated_desc",
    ) -> dict[str, Any]:
        page, page_size = _validated_page(page, page_size)
        result = _resolve_run_store().query_synonym_suggestions(
            synonym_type=type, review_status=status, search=search,
            page=page, page_size=page_size, sort=sort,
        )
        return _collection_response(
            list(result.get("items") or []), page=page, page_size=page_size,
            total_items=int(result.get("total") or 0),
            meta={"counts": result.get("counts") or {}},
        )

    @app.get("/synonym-suggestions/{suggestion_id}", response_model=SynonymSuggestionEnvelope)
    def get_synonym_suggestion(
        suggestion_id: str,
        evidence_page: int = 1,
        evidence_page_size: int = 20,
    ) -> dict[str, Any]:
        evidence_page, evidence_page_size = _validated_page(
            evidence_page, evidence_page_size
        )
        resource = _resolve_run_store().get_synonym_suggestion(
            suggestion_id,
            evidence_page=evidence_page,
            evidence_page_size=evidence_page_size,
        )
        if resource is None:
            raise ApiError(404, "synonym_suggestion_not_found", "Synonym suggestion not found.")
        return _data_response(resource)

    def _apply_synonym_action(
        request: Request,
        body: SynonymSuggestionActionRequest,
        action: str,
    ) -> dict[str, Any]:
        key = _required_idempotency_key(request)
        ids = list(dict.fromkeys(value.strip() for value in body.suggestion_ids if value.strip()))
        store = _resolve_run_store()
        reservation = store.reserve_idempotent_action(
            f"synonym-suggestions:{action}", key,
            _request_fingerprint({"suggestion_ids": ids}),
        )
        if reservation.get("replayed") and reservation.get("response") is not None:
            return _data_response(reservation["response"])
        try:
            kwargs: dict[str, Any] = {}
            if isinstance(body, SynonymSuggestionApproveRequest):
                kwargs = {
                    "expected_draft_revision": body.expected_draft_revision,
                    "expected_active_bundle_revision_id": body.expected_active_bundle_revision_id,
                }
            summary = store.apply_synonym_suggestion_action(
                ids,
                action=action,
                acted_by="admin",
                **kwargs,
            )
        except ValueError as exc:
            code = str(exc)
            status_code = 409 if code == "revision_conflict" else 422
            raise ApiError(status_code, code, "Synonym suggestion action was rejected.") from exc
        store.complete_idempotent_action(str(reservation["action_id"]), summary)
        return _data_response(summary)

    @app.post("/synonym-suggestions/actions/approve", response_model=FlexibleEnvelope)
    def approve_synonym_suggestions(request: Request, body: SynonymSuggestionApproveRequest) -> dict[str, Any]:
        return _apply_synonym_action(request, body, "approve")

    @app.post("/synonym-suggestions/actions/approve-all", response_model=FlexibleEnvelope)
    def approve_all_synonym_suggestions(
        request: Request, body: SynonymSuggestionApproveAllRequest
    ) -> dict[str, Any]:
        key = _required_idempotency_key(request)
        synonym_type = body.synonym_type
        search = body.search.strip()
        expected_revisions = {
            synonym_type: revision.model_dump()
            for synonym_type, revision in body.expected_revisions.items()
        }
        store = _resolve_run_store()
        reservation = store.reserve_idempotent_action(
            "synonym-suggestions:approve-all",
            key,
            _request_fingerprint({
                "synonym_type": synonym_type,
                "search": search,
                "expected_revisions": expected_revisions,
            }),
        )
        if reservation.get("replayed") and reservation.get("response") is not None:
            return _data_response(reservation["response"])
        if reservation.get("replayed"):
            raise ApiError(
                409,
                "idempotency_in_progress",
                "An earlier Approve All action is still in progress.",
                action="Retry after the earlier request completes.",
            )
        try:
            summary = store.approve_all_synonym_suggestions(
                synonym_type=synonym_type,
                search=search,
                expected_revisions=expected_revisions,
                acted_by="admin",
            )
        except (ValueError, sqlite_store_module.SynonymPolicyRevisionConflict) as exc:
            code = str(exc)
            status_code = 409 if code == "revision_conflict" else 422
            raise ApiError(status_code, code, "Approve All was rejected.") from exc
        store.complete_idempotent_action(str(reservation["action_id"]), summary)
        return _data_response(summary)

    @app.post("/synonym-suggestions/actions/decline", response_model=FlexibleEnvelope)
    def decline_synonym_suggestions(request: Request, body: SynonymSuggestionActionRequest) -> dict[str, Any]:
        return _apply_synonym_action(request, body, "decline")

    @app.post("/synonym-suggestions/actions/clear", response_model=FlexibleEnvelope)
    def clear_synonym_suggestions(request: Request, body: SynonymSuggestionActionRequest) -> dict[str, Any]:
        return _apply_synonym_action(request, body, "clear")

    @app.get("/synonym-processing-runs", response_model=SynonymProcessingCollectionEnvelope)
    def get_synonym_processing_runs(page: int = 1, page_size: int = 20) -> dict[str, Any]:
        page, page_size = _validated_page(page, page_size)
        result = _resolve_run_store().query_synonym_processing_runs(page=page, page_size=page_size)
        return _collection_response(
            list(result.get("items") or []), page=page, page_size=page_size,
            total_items=int(result.get("total") or 0),
        )

    @app.get(
        "/synonym-backups/export.zip",
        responses={200: {"content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}},
    )
    def export_synonym_backup() -> Response:
        store = _resolve_run_store()
        try:
            store.repair_active_synonym_policy_mirrors()
        except (OSError, UnicodeError, ValueError):
            pass
        bundle = store.resolve_active_synonym_bundle()
        content = export_synonym_backup_zip(
            dict(bundle.get("normalized_bundle") or {}),
            bundle_revision_id=str(bundle.get("bundle_revision_id") or ""),
            bundle_checksum=str(bundle.get("bundle_checksum") or ""),
            type_revisions=dict(bundle.get("type_revisions") or {}),
            exported_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        )
        return Response(
            content=content,
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="fitcv-synonyms-backup.zip"'},
        )

    @app.post("/synonym-backups/import", response_model=FlexibleEnvelope)
    async def import_synonym_backup(
        request: Request,
        backup_file: UploadFile = File(...),
        expected_active_bundle_revision_id: str | None = Form(None),
    ) -> dict[str, Any]:
        key = _required_idempotency_key(request)
        content = await backup_file.read()
        reservation = _resolve_run_store().reserve_idempotent_action(
            "synonym-backups:import", key,
            _request_fingerprint({
                "sha256": hashlib.sha256(content).hexdigest(),
                "expected_active_bundle_revision_id": expected_active_bundle_revision_id,
            }),
        )
        if reservation.get("replayed") and reservation.get("response") is not None:
            return _data_response(reservation["response"])
        try:
            inspected = inspect_synonym_backup_zip(content)
            result = _resolve_run_store().activate_synonym_policy_bundle_set(
                inspected["policies"],
                expected_active_bundle_revision_id=expected_active_bundle_revision_id,
            )
        except (ValueError, sqlite_store_module.SynonymPolicyRevisionConflict) as exc:
            code = "revision_conflict" if isinstance(exc, sqlite_store_module.SynonymPolicyRevisionConflict) else "synonym_backup_invalid"
            status_code = 409 if code == "revision_conflict" else 422
            raise ApiError(status_code, code, "Synonym backup import was rejected.") from exc
        try:
            result = _resolve_run_store().repair_active_synonym_policy_mirrors()
        except (OSError, UnicodeError, ValueError):
            result = _resolve_run_store().resolve_active_synonym_bundle()
        _resolve_run_store().complete_idempotent_action(str(reservation["action_id"]), result)
        return _data_response(result)

    @app.get("/bookmarks", response_model=BookmarkCollectionEnvelope)
    def get_bookmarks(
        stage: str | None = None,
        result: str | None = None,
        search: str = "",
        page: int = 1,
        page_size: int = 20,
        sort: Literal["bookmarked_desc"] = "bookmarked_desc",
        date_range: str = "today",
        timezone: str | None = None,
    ) -> dict[str, Any]:
        page, page_size = _validated_page(page, page_size)
        result_page = _resolve_run_store().query_bookmarks(
            stage=stage, result=result, search=search, page=page, page_size=page_size,
            sort=sort,
            date_range=date_range,
            timezone=timezone,
        )
        return _collection_response(
            list(result_page.get("items") or []), page=page, page_size=page_size,
            total_items=int(result_page.get("total") or 0),
        )

    @app.post("/bookmarks/actions/remove", response_model=FlexibleEnvelope)
    def remove_bookmark_selection(request: Request, body: SelectionContext) -> dict[str, Any]:
        key = _required_idempotency_key(request)
        context = body.model_dump()
        reservation = _resolve_run_store().reserve_idempotent_action(
            "bookmarks:remove", key, _request_fingerprint(context)
        )
        if reservation.get("replayed") and reservation.get("response") is not None:
            return _data_response(reservation["response"])
        try:
            summary = _resolve_run_store().remove_bookmarks(
                body.selected_run_job_ids, stage=body.stage, result=body.result,
                search=body.search,
            )
        except ValueError as exc:
            raise ApiError(422, str(exc), "Bookmark selection was rejected.") from exc
        _resolve_run_store().complete_idempotent_action(str(reservation["action_id"]), summary)
        return _data_response(summary)

    def _selection_preview(body: SelectionContext, *, scope: str, run_id: str | None = None) -> dict[str, Any]:
        context = body.model_dump()
        selection = _resolve_run_store().resolve_job_selection(
            body.selected_run_job_ids, scope=scope, run_id=run_id,
            stage=body.stage, result=body.result, search=body.search,
        )
        matched = list(selection["matched_run_job_ids"])
        expires_at = int(time.time()) + 300
        return {
            **selection,
            "preview_revision": _selection_preview_revision(
                scope=f"{scope}:{run_id or ''}", context=context, matched_ids=matched,
                expires_at=expires_at,
            ),
            "expires_in_seconds": 300,
            "expires_at": datetime.datetime.fromtimestamp(
                expires_at, tz=datetime.timezone.utc
            ).isoformat(),
        }

    @app.post("/bookmarks/actions/export/preview", response_model=SelectionPreviewEnvelope)
    def preview_bookmark_export(body: SelectionContext) -> dict[str, Any]:
        return _data_response(_selection_preview(body, scope="bookmarks"))

    @app.post(
        "/bookmarks/actions/export",
        responses={200: {"content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}}}},
    )
    def export_bookmark_selection(request: Request, body: SelectionExportRequest) -> Response:
        key = _required_idempotency_key(request)
        context = body.model_dump(exclude={"preview_revision"})
        store = _resolve_run_store()
        reservation = store.reserve_idempotent_action(
            "bookmarks:export", key, _request_fingerprint(body.model_dump())
        )
        if reservation.get("replayed") and reservation.get("binary_response") is not None:
            stored = reservation["binary_response"]
            return Response(
                content=stored["content"], media_type=stored["media_type"],
                headers={"Content-Disposition": f'attachment; filename="{stored["filename"]}"'},
            )
        selection = store.resolve_job_selection(
            body.selected_run_job_ids, scope="bookmarks", stage=body.stage,
            result=body.result, search=body.search,
        )
        matched = list(selection["matched_run_job_ids"])
        _verify_selection_preview(body.preview_revision, scope="bookmarks:", context=context, matched_ids=matched)
        content = _selection_csv(
            store.list_selected_jobs(matched, bookmarks_only=True), include_run=True
        )
        filename = "fitcv-bookmarks.csv"
        store.complete_idempotent_binary_action(
            str(reservation["action_id"]), content, media_type="text/csv", filename=filename
        )
        return Response(content=content, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="fitcv-bookmarks.csv"'})

    @app.post(
        "/bookmarks/actions/export.full.zip",
        responses={200: {"content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}},
    )
    def export_bookmark_full_selection(request: Request, body: SelectionExportRequest) -> Response:
        key = _required_idempotency_key(request)
        context = body.model_dump(exclude={"preview_revision"})
        store = _resolve_run_store()
        reservation = store.reserve_idempotent_action(
            "bookmarks:export.full", key, _request_fingerprint(body.model_dump())
        )
        if reservation.get("replayed") and reservation.get("binary_response") is not None:
            stored = reservation["binary_response"]
            return Response(
                content=stored["content"], media_type=stored["media_type"],
                headers={"Content-Disposition": f'attachment; filename="{stored["filename"]}"'},
            )
        selection = store.resolve_job_selection(
            body.selected_run_job_ids, scope="bookmarks", stage=body.stage,
            result=body.result, search=body.search,
        )
        matched = list(selection["matched_run_job_ids"])
        _verify_selection_preview(body.preview_revision, scope="bookmarks:", context=context, matched_ids=matched)
        content = _selection_full_export_zip(
            store.list_selected_jobs(matched, bookmarks_only=True),
            filters={"stage": body.stage or "all", "result": body.result or "all", "search": body.search or ""},
            filename="fitcv-bookmarks-full-export.zip",
        )
        filename = "fitcv-bookmarks-full-export.zip"
        store.complete_idempotent_binary_action(
            str(reservation["action_id"]), content, media_type="application/zip", filename=filename
        )
        return Response(
            content=content,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/runs/{run_id}/jobs/actions/export/preview", response_model=SelectionPreviewEnvelope)
    def preview_run_job_export(run_id: str, body: SelectionContext) -> dict[str, Any]:
        return _data_response(_selection_preview(body, scope="run_jobs", run_id=run_id))

    @app.post(
        "/runs/{run_id}/jobs/actions/export",
        responses={200: {"content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}}}},
    )
    def export_run_job_selection(request: Request, run_id: str, body: SelectionExportRequest) -> Response:
        key = _required_idempotency_key(request)
        context = body.model_dump(exclude={"preview_revision"})
        store = _resolve_run_store()
        reservation = store.reserve_idempotent_action(
            f"runs:{run_id}:jobs:export", key, _request_fingerprint(body.model_dump())
        )
        if reservation.get("replayed") and reservation.get("binary_response") is not None:
            stored = reservation["binary_response"]
            return Response(content=stored["content"], media_type=stored["media_type"], headers={"Content-Disposition": f'attachment; filename="{stored["filename"]}"'})
        selection = store.resolve_job_selection(
            body.selected_run_job_ids, scope="run_jobs", run_id=run_id,
            stage=body.stage, result=body.result, search=body.search,
        )
        matched = list(selection["matched_run_job_ids"])
        _verify_selection_preview(body.preview_revision, scope=f"run_jobs:{run_id}", context=context, matched_ids=matched)
        content = _selection_csv(store.list_selected_jobs(matched), include_run=False)
        filename = f"fitcv-run-{run_id}-jobs.csv"
        store.complete_idempotent_binary_action(
            str(reservation["action_id"]), content, media_type="text/csv", filename=filename
        )
        return Response(content=content, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.get("/runs")
    def get_runs_list(
        view: str = "active",
        search: str = "",
        page: int = 1,
        page_size: int = 20,
        date_range: str = "today",
        timezone: str | None = None,
    ) -> dict[str, Any]:
        page, page_size = _validated_page(page, page_size)
        if view not in {"active", "archived", "all"}:
            raise ApiError(
                422,
                "validation_failed",
                "Request validation failed.",
                field_errors=[
                    {
                        "field": "view",
                        "code": "invalid_value",
                        "message": "Use active, archived, or all.",
                    }
                ],
                action="Fix highlighted fields and retry.",
            )
        try:
            store = _resolve_run_store()
            result = store.query_runs(
                view=view, search=search, page=page, page_size=page_size,
                date_range=date_range, timezone=timezone,
            )
        except sqlite3.Error as exc:
            logger.exception("SQLite read failed while loading Runs")
            raise _run_storage_unavailable() from exc
        resources: list[dict[str, Any]] = []
        for run in result.get("items", []):
            if isinstance(run, PipelineRun):
                try:
                    run = _reconcile_orphaned_run(run)
                    resources.append(_run_to_dict(run))
                except sqlite3.Error as exc:
                    logger.exception("SQLite reconciliation failed while loading Runs")
                    raise _run_storage_unavailable() from exc
                continue
            resources.append(dict(run))

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        for run in resources:
            reconciliation = dict(run.pop("_reconciliation", {}) or {})
            backend_status = str(run.get("backend_status") or "")
            if backend_status not in {RunStatus.QUEUED.value, RunStatus.RUNNING.value}:
                continue
            run_id = str(run.get("run_id") or "").strip()
            queue_job_id = str(reconciliation.get("queue_job_id") or "").strip()
            expected_revision = reconciliation.get("row_revision")
            target_status: RunStatus | None = None
            started_at: datetime.datetime | None = None
            finished_at: datetime.datetime | None = None
            error_message: str | None = None
            event_message: str | None = None
            if backend_status == RunStatus.RUNNING.value:
                started_value = run.get("started_at")
                try:
                    started = datetime.datetime.fromisoformat(str(started_value)) if started_value else None
                except ValueError:
                    started = None
                if started is None:
                    started = now_utc
                elif started.tzinfo is None:
                    started = started.replace(tzinfo=datetime.timezone.utc)
                else:
                    started = started.astimezone(datetime.timezone.utc)
                age_seconds = max(0.0, (now_utc - started).total_seconds())
                if age_seconds >= 300 and not reconciliation.get("completed_stages") and not reconciliation.get("has_events"):
                    target_status = RunStatus.FAILED
                    finished_at = now_utc
                    error_message = "Run remained RUNNING without progress/events for >5 minutes (orphaned startup)."
                    event_message = "Run reconciled from orphaned startup (no progress/events >5 minutes)"
            if target_status is None and queue_job_id:
                try:
                    queue_status = str(get_queue_job_status(queue_job_id, redis_url=redis_url) or "").strip().lower()
                except Exception:
                    queue_status = ""
                if backend_status == RunStatus.QUEUED.value:
                    created_value = run.get("created_at")
                    try:
                        created = datetime.datetime.fromisoformat(str(created_value)) if created_value else now_utc
                    except ValueError:
                        created = now_utc
                    if (now_utc - created.astimezone(datetime.timezone.utc)).total_seconds() >= 10 and queue_status == "started":
                        target_status = RunStatus.RUNNING
                        started_at = now_utc
                        event_message = f"Run reconciled from QUEUED to RUNNING (queue status={queue_status})"
                    elif queue_status in {"finished", "failed", "stopped", "canceled", "cancelled"}:
                        target_status = RunStatus.FAILED
                        finished_at = now_utc
                        error_message = (
                            f"Queue job {queue_job_id} ended with status={queue_status} while run remained QUEUED "
                            "(likely web/worker storage mismatch or persistence failure)."
                        )
                        event_message = f"Run reconciled from orphaned queued state (queue status={queue_status})"
                elif queue_status in {"failed", "stopped", "canceled", "cancelled", "missing"} and not (queue_status == "missing" and queue_job_id.startswith("inline-")):
                    target_status = RunStatus.FAILED
                    finished_at = now_utc
                    error_message = (
                        f"Queue job {queue_job_id} missing while run remained RUNNING"
                        if queue_status == "missing"
                        else f"Queue job {queue_job_id} ended with status={queue_status} before lifecycle finalization"
                    )
                    event_message = (
                        "Run reconciled from orphaned running state (queue job missing)"
                        if queue_status == "missing"
                        else f"Run reconciled from orphaned running state (queue status={queue_status})"
                    )
            if target_status is None or not run_id:
                continue
            try:
                persisted = update_run_status(
                    run_id,
                    target_status,
                    started_at=started_at,
                    finished_at=finished_at,
                    error_message=error_message,
                    store=store,
                    expected_row_revision=expected_revision,
                )
            except sqlite3.Error as exc:
                logger.exception("SQLite reconciliation failed while loading Runs")
                raise _run_storage_unavailable() from exc
            if persisted.get("persistence_status") != "persisted":
                continue
            run["backend_status"] = target_status.value
            run["display_status"] = target_status.value
            if started_at is not None:
                run["started_at"] = started_at.isoformat()
            if finished_at is not None:
                run["finished_at"] = finished_at.isoformat()
            if error_message is not None:
                run["errors"] = {"code": None, "message": error_message}
            if event_message:
                try:
                    append_event(
                        RunEvent(
                            run_id=run_id,
                            event_id=str(uuid.uuid4()),
                            stage="run_reconciled",
                            level="warning" if target_status is RunStatus.RUNNING else "error",
                            message=event_message,
                            created_at=now_utc,
                        ),
                        client=client,
                    )
                except sqlite3.Error as exc:
                    logger.exception("SQLite reconciliation failed while loading Runs")
                    raise _run_storage_unavailable() from exc
        return _collection_response(
            resources,
            page=page,
            page_size=page_size,
            total_items=int(result.get("total") or 0),
            meta={
                "active_count": int(result.get("active_count") or 0),
                "archived_count": int(result.get("archived_count") or 0),
                "view": view,
                "search": search,
                "server_time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            },
        )

    @app.get("/runs/{run_id}")
    def get_run_detail(run_id: str) -> dict:
        store = _resolve_run_store()
        try:
            detail = store.get_run_detail(run_id)
        except sqlite3.Error as exc:
            logger.exception("SQLite read failed while loading Run details")
            raise _run_storage_unavailable() from exc
        if detail is None:
            raise ApiError(
                404,
                "run_not_found",
                "Run not found.",
                action="Return to Runs and select an existing Run.",
            )
        return _data_response(detail)

    @app.post("/runs/{run_id}/reconcile")
    def reconcile_run(run_id: str) -> dict[str, Any]:
        store = _resolve_run_store()
        run = store.get_run(run_id)
        if run is None:
            raise ApiError(404, "run_not_found", "Run not found.", action="Return to Runs.")
        now = datetime.datetime.now(datetime.timezone.utc)
        anchor = (run.started_at or run.created_at) if run.status == RunStatus.RUNNING else run.created_at
        age = max(0.0, (now - (anchor.replace(tzinfo=datetime.timezone.utc) if anchor.tzinfo is None else anchor.astimezone(datetime.timezone.utc))).total_seconds())
        eligible_after = 300 if run.status == RunStatus.RUNNING else 10
        reconciliation = "not_eligible"
        if run.status in {RunStatus.QUEUED, RunStatus.RUNNING} and age >= eligible_after:
            checked_at = time.monotonic()
            previous = _RUN_RECONCILIATION_LAST_CHECK.get(run_id)
            if previous is not None and checked_at - previous < _RUN_RECONCILIATION_THROTTLE_SECS:
                reconciliation = "throttled"
            else:
                _RUN_RECONCILIATION_LAST_CHECK[run_id] = checked_at
                _RUN_RECONCILIATION_LAST_CHECK.move_to_end(run_id)
                while len(_RUN_RECONCILIATION_LAST_CHECK) > 256:
                    _RUN_RECONCILIATION_LAST_CHECK.popitem(last=False)
                _reconcile_orphaned_run(run)
                reconciliation = "checked"
        detail = store.get_run_detail(run_id)
        if detail is None:
            raise ApiError(404, "run_not_found", "Run not found.", action="Return to Runs.")
        return {"data": detail, "meta": {"reconciliation": reconciliation}}

    @app.get("/runs/{run_id}/stages")
    def get_run_stages(run_id: str) -> dict[str, Any]:
        detail = _resolve_run_store().get_run_detail(run_id)
        if detail is None:
            raise ApiError(
                404,
                "run_not_found",
                "Run not found.",
                action="Return to Runs and select an existing Run.",
            )
        return _data_response(list(detail.get("stages") or []))

    @app.get("/runs/{run_id}/jobs")
    def get_run_jobs(
        request: Request,
        run_id: str,
        page: int = 1,
        page_size: int = 10,
        search: str = "",
        stage: str = "all",
        result_bucket: str = "all",
        sort: str = "score_desc",
    ) -> dict[str, Any]:
        job_title_include = normalize_title_keywords(request.query_params.getlist("job_title_include"))
        job_title_exclude = normalize_title_keywords(request.query_params.getlist("job_title_exclude"))
        page, page_size = _validated_page(page, page_size)
        if sort not in {"score_desc", "title_asc"}:
            raise ApiError(
                422,
                "validation_failed",
                "Request validation failed.",
                field_errors=[{"field": "sort", "code": "invalid_value", "message": "Use score_desc or title_asc."}],
                action="Choose a supported sort order and retry.",
            )
        store = _resolve_run_store()
        if not sqlite_store_module.run_exists(run_id):
            raise ApiError(
                404,
                "run_not_found",
                "Run not found.",
                action="Return to Runs and select an existing Run.",
            )
        try:
            result = store.query_run_jobs(
                run_id,
                page=page,
                page_size=page_size,
                search=search,
                stage=stage,
                result_bucket=result_bucket,
                sort=sort,
                job_title_include=job_title_include,
                job_title_exclude=job_title_exclude,
            )
        except ValueError as exc:
            raise ApiError(
                422,
                "validation_failed",
                "Request validation failed.",
                field_errors=[
                    {"field": "filters", "code": "invalid_value", "message": str(exc)}
                ],
                action="Fix highlighted fields and retry.",
            ) from exc
        return _collection_response(
            list(result.get("items") or []),
            page=page,
            page_size=page_size,
            total_items=int(result.get("total") or 0),
            meta={
                "run_id": run_id,
                "stage": stage,
                "result_bucket": result_bucket,
                "search": search,
                "sort": sort,
                "total_evaluated": int(result.get("total_evaluated") or 0),
                "cv_outcomes": dict(result.get("cv_outcomes") or {}),
                "passed": int(result.get("passed") or 0),
                "rejected": int(result.get("rejected") or 0),
                "skipped": int(result.get("skipped") or 0),
                "job_title_include": job_title_include,
                "job_title_exclude": job_title_exclude,
            },
        )

    @app.get("/runs/{run_id}/shortlist-admissions")
    def get_shortlist_admission_decisions(
        run_id: str,
        page: int = 1,
        page_size: int = 50,
        search: str = "",
    ) -> dict[str, Any]:
        if page < 1 or page_size not in {10, 20, 50, 100}:
            raise ApiError(
                422,
                "validation_failed",
                "Request validation failed.",
                field_errors=[
                    {
                        "field": "page",
                        "code": "invalid_value",
                        "message": "Use 1 or greater.",
                    }
                ] if page < 1 else [
                    {
                        "field": "page_size",
                        "code": "invalid_value",
                        "message": "Use 10, 20, 50, or 100.",
                    }
                ],
                action="Fix highlighted fields and retry.",
            )
        store = _resolve_run_store()
        if not sqlite_store_module.run_exists(run_id):
            raise ApiError(
                404,
                "run_not_found",
                "Run not found.",
                action="Return to Runs and select an existing Run.",
            )
        try:
            result = store.query_shortlist_admission_decisions(
                run_id,
                page=page,
                page_size=page_size,
                search=search,
            )
        except ValueError as exc:
            raise ApiError(
                422,
                "validation_failed",
                "Request validation failed.",
                field_errors=[
                    {"field": "filters", "code": "invalid_value", "message": str(exc)}
                ],
                action="Fix highlighted fields and retry.",
            ) from exc
        return _collection_response(
            list(result.get("items") or []),
            page=int(result.get("page") or page),
            page_size=int(result.get("page_size") or page_size),
            total_items=int(result.get("total") or 0),
            meta={"run_id": run_id, "search": search, "decision_envelope": True},
        )

    @app.get("/runs/{run_id}/shortlist-admissions/export.json")
    def export_shortlist_admission_decisions(run_id: str) -> Response:
        if not sqlite_store_module.run_exists(run_id):
            raise ApiError(
                404,
                "run_not_found",
                "Run not found.",
                action="Return to Runs and select an existing Run.",
            )
        store = _resolve_run_store()
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            result = store.query_shortlist_admission_decisions(run_id, page=page, page_size=100)
            batch = list(result.get("items") or [])
            items.extend(batch)
            if not batch or len(items) >= int(result.get("total") or 0):
                break
            page += 1
        safe_run_id = re.sub(r"[^A-Za-z0-9._-]+", "-", run_id).strip("-.") or "run"
        return JSONResponse(
            {"run_id": run_id, "total": len(items), "items": items},
            headers={"Content-Disposition": f'attachment; filename="{safe_run_id}-shortlist-admissions.json"'},
        )

    def _require_canonical_run_job(run_id: str, run_job_id: str) -> dict[str, Any]:
        job = _resolve_run_store().get_run_job(run_id, run_job_id)
        if job is None:
            raise ApiError(
                404,
                "job_not_found",
                "Job not found in this Run.",
                action="Refresh Pipeline Results and select an existing job.",
            )
        return job

    def _refreshed_run(run_id: str) -> dict[str, Any]:
        detail = _resolve_run_store().get_run_detail(run_id)
        if detail is None:
            raise ApiError(
                404,
                "run_not_found",
                "Run not found.",
                action="Return to Runs and select an existing Run.",
            )
        return detail

    @app.post("/runs/{run_id}/actions/cancel")
    def cancel_canonical_run(run_id: str) -> dict[str, Any]:
        store = _resolve_run_store()
        run = store.get_run(run_id)
        if run is None:
            raise ApiError(404, "run_not_found", "Run not found.", action="Refresh Runs.")
        if not can_cancel_run(run):
            if run.status in {RunStatus.CANCELLED, RunStatus.FAILED, RunStatus.SUCCEEDED}:
                return _data_response(_refreshed_run(run_id))
            raise ApiError(
                409,
                "run_action_not_allowed",
                f"Run cannot be cancelled from status '{run.status.value}'.",
                action="Refresh Run status and retry only if Cancel is available.",
            )
        store.request_run_cancel(
            run_id,
            "admin",
            cancel_request_target_status(run).value,
        )
        return _data_response(_refreshed_run(run_id))

    @app.post("/runs/{run_id}/actions/archive")
    def archive_canonical_run(run_id: str) -> dict[str, Any]:
        store = _resolve_run_store()
        run = store.get_run(run_id)
        if run is None:
            raise ApiError(404, "run_not_found", "Run not found.", action="Refresh Runs.")
        if run.archived_at is not None:
            return _data_response(_refreshed_run(run_id))
        if not can_archive_run(run):
            raise ApiError(
                409,
                "run_action_not_allowed",
                f"Run cannot be archived from status '{run.status.value}'.",
                action="Wait for Run completion, then retry.",
            )
        store.archive_run(run_id, "admin")
        return _data_response(_refreshed_run(run_id))

    @app.post("/runs/{run_id}/actions/unarchive")
    def unarchive_canonical_run(run_id: str) -> dict[str, Any]:
        store = _resolve_run_store()
        run = store.get_run(run_id)
        if run is None:
            raise ApiError(404, "run_not_found", "Run not found.", action="Refresh Runs.")
        if run.archived_at is None:
            return _data_response(_refreshed_run(run_id))
        if not can_unarchive_run(run):
            raise ApiError(
                409,
                "run_action_not_allowed",
                "Run cannot be unarchived.",
                action="Refresh Run status and retry.",
            )
        store.unarchive_run(run_id)
        return _data_response(_refreshed_run(run_id))

    @app.post("/runs/actions/delete-archived/preview")
    def preview_canonical_archived_runs(
        body: DeleteArchivedRunsPreviewRequest,
    ) -> dict[str, Any]:
        preview = _resolve_run_store().preview_delete_archived_runs(body.run_ids)
        context = {"run_ids": list(preview["requested_run_ids"])}
        return _data_response({
            **preview,
            "preview_revision": _selection_preview_revision(
                scope="runs:delete-archived",
                context=context,
                matched_ids=list(preview["state_tokens"]),
            ),
        })

    @app.post("/runs/actions/delete-archived")
    def delete_canonical_archived_runs(
        body: DeleteArchivedRunsRequest,
        request: Request,
    ) -> dict[str, Any]:
        store = _resolve_run_store()
        key = _required_idempotency_key(request)
        fingerprint = _request_fingerprint(body.model_dump())
        try:
            action = store.reserve_idempotent_action("runs.delete_archived", key, fingerprint)
        except ValueError as exc:
            raise ApiError(
                409,
                "idempotency_conflict",
                "Idempotency key was already used for a different request.",
                action="Retry with a new Idempotency-Key.",
            ) from exc
        if action.get("replayed") and action.get("response") is not None:
            return _data_response(action["response"])
        preview = store.preview_delete_archived_runs(body.run_ids)
        if preview["blocked_run_ids"] or preview["missing_run_ids"]:
            raise ApiError(
                409,
                "delete_preview_stale",
                "Run deletion preview changed or expired.",
                action="Refresh Runs, select archived Runs only, and retry.",
                data=preview,
            )
        _verify_selection_preview(
            body.preview_revision,
            scope="runs:delete-archived",
            context={"run_ids": list(preview["requested_run_ids"])},
            matched_ids=list(preview["state_tokens"]),
            error_code="delete_preview_stale",
            error_message="Run deletion preview changed or expired.",
        )
        try:
            result = store.delete_archived_runs(
                "all",
                body.run_ids,
                expected_state_tokens=list(preview["state_tokens"]),
            )
        except ValueError as exc:
            raise ApiError(
                409,
                "delete_preview_stale",
                "Run deletion preview changed or expired.",
                action="Refresh Runs, select archived Runs only, and retry.",
            ) from exc
        response = {
            "action_id": action["action_id"],
            "deleted_count": int(result.get("deleted_count") or 0),
            "deleted_run_ids": list(result.get("deleted_run_ids") or []),
            "deleted_bookmark_count": int(result.get("deleted_bookmark_count") or 0),
            "deleted_synonym_suggestion_count": int(result.get("deleted_synonym_suggestion_count") or 0),
            "filesystem_cleanup_failed_run_ids": list(result.get("filesystem_cleanup_failed_run_ids") or []),
            "filesystem_cleanup_error_code": result.get("filesystem_cleanup_error_code"),
        }
        store.complete_idempotent_action(str(action["action_id"]), response)
        return _data_response(response)

    @app.put("/runs/{run_id}/jobs/{run_job_id}/bookmark")
    def set_canonical_bookmark(run_id: str, run_job_id: str) -> dict[str, Any]:
        _require_canonical_run_job(run_id, run_job_id)
        result = _resolve_run_store().set_bookmark(run_job_id)
        return _data_response({**result, "run_job_id": run_job_id, "bookmarked": True})

    @app.delete("/runs/{run_id}/jobs/{run_job_id}/bookmark")
    def clear_canonical_bookmark(run_id: str, run_job_id: str) -> dict[str, Any]:
        _require_canonical_run_job(run_id, run_job_id)
        _resolve_run_store().clear_bookmark(run_job_id)
        return _data_response({"run_job_id": run_job_id, "bookmarked": False, "bookmark_id": None})

    @app.put("/runs/{run_id}/jobs/{run_job_id}/interest")
    def set_canonical_interest(
        run_id: str,
        run_job_id: str,
        body: InterestRequest,
    ) -> dict[str, Any]:
        store = _resolve_run_store()
        run_job = _require_canonical_run_job(run_id, run_job_id)
        if body.rating_contract_revision != "application-interest-v1":
            raise ApiError(
                409,
                "rating_contract_stale",
                "Application Interest contract is stale.",
                action="Refresh Pipeline Results and retry.",
            )
        if not body.actor.strip():
            raise ApiError(
                422,
                "actor_required",
                "Operator label is required.",
                action="Provide an operator label and retry.",
            )
        run = store.get_run(run_id)
        if run is None:
            raise ApiError(404, "run_not_found", "Run not found.", action="Refresh Runs.")
        source = _decision_feedback_source_from_run(run)
        if source is None:
            raise ApiError(
                409,
                "decision_feedback_unavailable",
                "Decision evidence is unavailable for this Run.",
                action="Rate an eligible completed Run and retry.",
            )
        action_id = str(uuid.uuid4())
        try:
            evidence_result = materialize_run_job_rating(
                run_id=run_id,
                run_job=run_job,
                source=source,
                rating=body.rating,
                rating_contract_revision=body.rating_contract_revision,
                acted_by=body.actor,
                action_id=action_id,
                store=store,
                expected_evidence_head_fingerprint=body.expected_evidence_head_fingerprint,
            )
            interest_result = store.set_run_job_interest(
                run_job_id,
                body.rating,
                rating_contract_revision=body.rating_contract_revision,
                action_id=action_id,
            )
        except RuntimeError as exc:
            raise ApiError(
                409,
                "decision_evidence_stale",
                "Decision evidence changed since it was loaded.",
                action="Refresh Run evidence and retry.",
            ) from exc
        except ValueError as exc:
            raise ApiError(
                409,
                "decision_feedback_invalid",
                str(exc),
                action="Refresh Run evidence and retry.",
            ) from exc
        return _data_response({**interest_result, **evidence_result})

    @app.delete("/runs/{run_id}/jobs/{run_job_id}/interest")
    def clear_canonical_interest(run_id: str, run_job_id: str) -> dict[str, Any]:
        store = _resolve_run_store()
        run_job = _require_canonical_run_job(run_id, run_job_id)
        run = store.get_run(run_id)
        if run is None:
            raise ApiError(404, "run_not_found", "Run not found.", action="Refresh Runs.")
        source = _decision_feedback_source_from_run(run)
        if source is None:
            raise ApiError(
                409,
                "decision_feedback_unavailable",
                "Decision evidence is unavailable for this Run.",
                action="Refresh Run evidence and retry.",
            )
        action_id = str(uuid.uuid4())
        try:
            evidence_result = materialize_run_job_rating(
                run_id=run_id,
                run_job=run_job,
                source=source,
                rating=None,
                rating_contract_revision=str(source["rating_scale_version"]),
                acted_by="local_operator",
                action_id=action_id,
                store=store,
            )
            result = store.clear_run_job_interest(run_job_id, action_id=action_id)
        except (RuntimeError, ValueError) as exc:
            raise ApiError(
                409,
                "decision_feedback_invalid",
                str(exc),
                action="Refresh Run evidence and retry.",
            ) from exc
        return _data_response({**result, **evidence_result, "rating": None})

    @app.get("/runs/{run_id}/jobs/export.csv")
    def export_canonical_run_jobs(
        request: Request,
        run_id: str,
        search: str = "",
        stage: str = "all",
        result_bucket: str = "all",
        sort: str = "score_desc",
    ) -> Response:
        job_title_include = normalize_title_keywords(request.query_params.getlist("job_title_include"))
        job_title_exclude = normalize_title_keywords(request.query_params.getlist("job_title_exclude"))
        store = _resolve_run_store()
        if store.get_run_detail(run_id) is None:
            raise ApiError(404, "run_not_found", "Run not found.", action="Refresh Runs.")
        try:
            rows = store.iter_run_jobs_for_export(
                run_id,
                search=search,
                stage=stage,
                result_bucket=result_bucket,
                sort=sort,
                job_title_include=job_title_include,
                job_title_exclude=job_title_exclude,
            )
            output = io.StringIO(newline="")
            writer = csv.writer(output, lineterminator="\n")
            writer.writerow(column[0] for column in _RUN_JOBS_CSV_COLUMNS)
            for row in rows:
                writer.writerow(column[2](row.get(column[1])) for column in _RUN_JOBS_CSV_COLUMNS)
        except ValueError as exc:
            raise ApiError(
                422,
                "validation_failed",
                "Request validation failed.",
                field_errors=[{"field": "filters", "code": "invalid_value", "message": str(exc)}],
                action="Fix highlighted fields and retry.",
            ) from exc
        safe_run_id = re.sub(r"[^A-Za-z0-9._-]+", "-", run_id).strip("-") or "run"
        return Response(
            content=output.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_run_id}-pipeline-results.csv"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/runs/{run_id}/jobs/export.full.zip")
    def export_full_run_jobs(
        request: Request,
        run_id: str,
        search: str = "",
        stage: str = "all",
        result_bucket: str = "all",
        sort: str = "score_desc",
    ) -> Response:
        if sort not in {"score_desc", "title_asc"}:
            raise ApiError(
                422,
                "validation_failed",
                "Request validation failed.",
                field_errors=[{"field": "sort", "code": "invalid_value", "message": "Use score_desc or title_asc."}],
                action="Choose a supported sort order and retry.",
            )
        try:
            return _build_enriched_filtered_export_zip(
                request=request,
                run_id=run_id,
                stage=stage,
                filter_name=result_bucket,
                q=search,
                sort=sort,
                job_title_include=normalize_title_keywords(request.query_params.getlist("job_title_include")),
                job_title_exclude=normalize_title_keywords(request.query_params.getlist("job_title_exclude")),
                include_enriched=True,
                filename=f"fitcv-run-{run_id}-full-export.zip",
            )
        except ValueError as exc:
            raise ApiError(
                422,
                "validation_failed",
                "Request validation failed.",
                field_errors=[{"field": "filters", "code": "invalid_value", "message": str(exc)}],
                action="Fix highlighted fields and retry.",
            ) from exc

    @app.get("/runs/{run_id}/jobs/{run_job_id}/cvs")
    def get_canonical_cv_versions(run_id: str, run_job_id: str) -> dict[str, Any]:
        _require_canonical_run_job(run_id, run_job_id)
        return _data_response(_resolve_run_store().list_cv_versions(run_job_id))


    @app.get("/runs/{run_id}/jobs/{run_job_id}/cvs.zip")
    def download_canonical_job_cv_archive(run_id: str, run_job_id: str) -> Response:
        _require_canonical_run_job(run_id, run_job_id)
        store = _resolve_run_store()
        artifacts: list[tuple[str, bytes]] = []
        used_names: set[str] = set()
        integrity_failure = False
        archive_quality_statuses: list[str] = []

        def append_artifact(filename: str, content: bytes) -> None:
            artifacts.append((unique_name(filename), content))

        def unique_name(filename: str) -> str:
            stem, extension = filename.rsplit(".", 1)
            candidate = filename
            suffix = 2
            while candidate.casefold() in used_names:
                candidate = f"{stem}-{suffix}.{extension}"
                suffix += 1
            used_names.add(candidate.casefold())
            return candidate

        artifact_root = Path("artifacts").resolve()
        job_artifact_root = artifact_root / f"live_run_{run_id}" / "cv" / run_job_id
        try:
            scoped_artifacts = store.list_cv_generation_artifacts(
                run_id=run_id, run_job_id=run_job_id
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            scoped_artifacts = []
            integrity_failure = True
        versions = list(store.list_cv_versions(run_job_id) or [])
        for version in versions:
            version_id = str(version.get("version_id") or "").strip()
            gen_status = str(version.get("generation_status") or "").strip()
            if not version_id or gen_status not in {
                "generated", "review_required", "not_validated", "pdf_failed"
            }:
                continue
            safe_id = re.sub(r"[^A-Za-z0-9_-]+", "-", version_id).strip("-_") or "cv"
            safe_id = re.sub(r"-+", "-", safe_id)
            try:
                markdown = store.get_cv_archive_download(version_id)
                if markdown is None:
                    integrity_failure = True
                else:
                    append_artifact(f"{safe_id}.md", bytes(markdown["content"]))
                    archive_quality_statuses.append(str(markdown.get("quality_status") or gen_status))
            except (KeyError, TypeError, ValueError):
                integrity_failure = True
            try:
                pdf = store.get_cv_pdf_download(version_id)
                if pdf is not None:
                    append_artifact(f"{safe_id}.pdf", bytes(pdf["content"]))
                elif version.get("pdf_status") == "generated":
                    integrity_failure = True
            except (KeyError, TypeError, ValueError):
                if str(version.get("pdf_status") or "") != "failed":
                    integrity_failure = True

        for item in scoped_artifacts:
            if str(item.get("artifact_status") or "") != "produced":
                continue
            try:
                artifact_type = str(item["artifact_type"])
                extension = {"markdown": "md", "pdf": "pdf"}[artifact_type]
                if str(item.get("run_id") or "") != run_id or str(item.get("run_job_id") or "") != run_job_id:
                    raise ValueError("artifact_scope_mismatch")
                content = read_scoped_cv_artifact_bytes(
                    artifact_root, job_artifact_root, str(item["artifact_path"])
                )
                if (
                    len(content) != int(item["byte_length"])
                    or hashlib.sha256(content).hexdigest() != str(item["content_checksum"] or "")
                ):
                    raise ValueError("artifact_integrity_mismatch")
                artifact_id = re.sub(r"[^A-Za-z0-9_-]+", "-", str(item.get("artifact_id") or "artifact")).strip("-_") or "artifact"
                append_artifact(f"{artifact_id}.{extension}", content)
            except (KeyError, OSError, TypeError, ValueError):
                integrity_failure = True
        try:
            for filename, content in read_cv_workflow_draft_artifacts(artifact_root, job_artifact_root):
                append_artifact(filename, content)
        except (OSError, ValueError):
            integrity_failure = True

        if integrity_failure:
            raise ApiError(
                409,
                "artifact_not_available",
                "A CV artifact failed integrity verification or the archive is incomplete.",
                action="Regenerate CV or inspect Console.",
            )
        if not artifacts:
            raise ApiError(404, "cv_not_found", "No CV artifacts are available for this job.", action="Refresh CV history.")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
            for filename, content in artifacts:
                archive.writestr(filename, content)
        safe_job_id = re.sub(r"[^A-Za-z0-9._-]+", "-", run_job_id)
        usable_statuses = archive_quality_statuses
        zip_tag = ""
        if usable_statuses and "generated" not in usable_statuses:
            zip_tag = {
                "review_required": "-review-required",
                "not_validated": "-not-validated",
                "pdf_failed": "-pdf-failed",
            }.get(usable_statuses[0], "")
        return Response(
            content=buffer.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="fitcv-job-{safe_job_id}{zip_tag}-cvs.zip"'},
        )

    def _canonical_cv_review_resource(run_id: str, run_job_id: str) -> dict[str, Any]:
        job = _require_canonical_run_job(run_id, run_job_id)
        store = _resolve_run_store()
        run = store.get_run(run_id)
        if run is None:
            raise ApiError(404, "run_not_found", "Run not found.", action="Refresh Runs.")
        queue = _build_hitl_review_queue(run)
        job_url = str(job.get("job_url") or job.get("source_url") or "").strip()
        item = next(
            (
                value
                for value in list(queue.get("queue_items") or [])
                if str(value.get("job_url") or "").strip() == job_url
            ),
            None,
        )
        versions = list(store.list_cv_versions(run_job_id) or [])
        current_version = max(versions, key=lambda value: int(value.get("ordinal") or 0)) if versions else None
        status = str((item or {}).get("resolution_status") or "").strip()
        if item is not None:
            status = "review_required" if bool(item.get("pending")) else status or "resolved"
        elif current_version is not None:
            status = str(current_version.get("outcome_status") or current_version.get("generation_status") or "pending")
        else:
            status = "pending"
        uncertainties = [value for value in list((item or {}).get("uncertainties") or []) if isinstance(value, dict)]
        pending = bool((item or {}).get("pending"))
        review_revision = _canonical_cv_review_revision(
            review_item_id=(item or {}).get("review_item_id"),
            status=status,
            cv_version_id=(current_version or {}).get("version_id"),
            candidate_profile_id=(item or {}).get("candidate_profile_id"),
            candidate_profile_revision=(item or {}).get("candidate_profile_revision"),
            source_profile_fingerprint=(item or {}).get("source_profile_fingerprint"),
            uncertainties=uncertainties,
        )
        return {
            "run_id": run_id,
            "run_job_id": run_job_id,
            "job_url": job_url,
            "cv_version_id": (current_version or {}).get("version_id"),
            "status": status,
            "review_item_id": (item or {}).get("review_item_id"),
            "review_revision": review_revision,
            "reason_code": (item or {}).get("reason_code") or (item or {}).get("reason"),
            "uncertainties": uncertainties,
            "resolution_key": next(
                (
                    str(value.get("resolution_key") or "").strip()
                    for value in uncertainties
                    if value.get("resolution_key")
                    and _is_hitl_resolution_pending(value.get("resolution_status") or value.get("resolution_action"))
                ),
                None,
            ),
            "allowed_actions": (
                ["RESOLVE_WITH_ANSWER", "CONFIRM_OMIT", "OVERRIDE_BLOCK"]
                if pending and uncertainties
                else []
            ),
            "resolution_status": (item or {}).get("resolution_status"),
            "final_artifact_evidence": (current_version or {}).get("quality_warnings"),
            "cv_version": current_version,
            "refresh_required": bool((item or {}).get("regeneration_job_id")),
        }

    @app.get("/runs/{run_id}/jobs/{run_job_id}/cv-review")
    def get_canonical_cv_review(run_id: str, run_job_id: str) -> dict[str, Any]:
        return _data_response(_canonical_cv_review_resource(run_id, run_job_id))

    @app.post("/runs/{run_id}/jobs/{run_job_id}/cv-review/actions")
    def apply_canonical_cv_review_action(
        run_id: str,
        run_job_id: str,
        body: CanonicalCvReviewActionRequest,
        request: Request,
    ) -> JSONResponse:
        job = _require_canonical_run_job(run_id, run_job_id)
        store = _resolve_run_store()
        run = store.get_run(run_id)
        if run is None:
            raise ApiError(404, "run_not_found", "Run not found.", action="Refresh Runs.")
        idempotency_key = _required_idempotency_key(request)
        job_url = str(job.get("job_url") or job.get("source_url") or "").strip()
        if body.action == "RESOLVE_WITH_ANSWER" and not str(body.answer_text or "").strip():
            raise ApiError(422, "answer_required", "answer_text is required for RESOLVE_WITH_ANSWER.", action="Provide an answer and retry.")
        review_revision = str(body.review_revision or "").strip()
        if not review_revision:
            raise ApiError(422, "review_revision_required", "review_revision is required for CV review actions.", action="Refresh CV review and retry.")
        request_fingerprint = _request_fingerprint(
            {
                "run_id": run_id,
                "run_job_id": run_job_id,
                "review_item_id": body.review_item_id,
                "review_revision": review_revision,
                "uncertainty_id": body.uncertainty_id,
                "resolution_key": body.resolution_key,
                "action": body.action,
                "actor": body.actor,
                "note": body.note,
                "answer_text": body.answer_text,
            }
        )
        try:
            idempotent_action = store.reserve_idempotent_action(
                f"cv.review_resolution:{run_job_id}",
                idempotency_key,
                request_fingerprint,
            )
        except ValueError as exc:
            if str(exc) == "idempotency_conflict":
                raise ApiError(
                    409,
                    "idempotency_conflict",
                    "Idempotency-Key was already used for a different review action.",
                    action="Refresh review and retry with a new Idempotency-Key.",
                ) from exc
            raise
        if isinstance(idempotent_action, dict) and idempotent_action.get("replayed") and idempotent_action.get("response") is not None:
            return JSONResponse(status_code=202, content=_data_response(idempotent_action["response"]))
        replay_in_progress = bool(
            isinstance(idempotent_action, dict) and idempotent_action.get("replayed")
        )

        try:
            debug_payload = _load_run_cv_generation_debug_payload(run)
            persisted_action = None
            if isinstance(debug_payload, dict):
                persisted_action = next(
                    (
                        value
                        for value in reversed(list(debug_payload.get("hitl_review_actions") or []))
                        if isinstance(value, dict)
                        and str(value.get("idempotency_key") or "").strip() == idempotency_key
                        and str(value.get("job_url") or "").strip() == job_url
                    ),
                    None,
                )
            if persisted_action is not None:
                resolution_id = str(persisted_action.get("resolution_id") or "").strip()
                if not resolution_id:
                    for record in list(debug_payload.get("debug_records") or []):
                        if not isinstance(record, dict) or str(record.get("job_url") or "").strip() != job_url:
                            continue
                        for uncertainty in list(record.get("uncertainties") or []):
                            if not isinstance(uncertainty, dict):
                                continue
                            if (
                                str(uncertainty.get("uncertainty_id") or "").strip() == str(persisted_action.get("uncertainty_id") or "").strip()
                                and str(uncertainty.get("resolution_key") or "").strip() == str(persisted_action.get("resolution_key") or "").strip()
                            ):
                                resolution_id = str(uncertainty.get("resolution_id") or "").strip()
                                break
                        if resolution_id:
                            break
                refreshed = _canonical_cv_review_resource(run_id, run_job_id)
                response = {
                    **refreshed,
                    "action_id": f"requirement-resolution:{resolution_id}" if resolution_id else str(idempotent_action.get("action_id") or ""),
                    "regeneration_job_id": persisted_action.get("regeneration_job_id"),
                    "status": "queued",
                }
                if isinstance(idempotent_action, dict) and idempotent_action.get("action_id"):
                    store.complete_idempotent_action(str(idempotent_action["action_id"]), response)
                return JSONResponse(status_code=202, content=_data_response(response))
            if replay_in_progress:
                raise ApiError(
                    409,
                    "idempotency_in_progress",
                    "An earlier CV review action is still in progress.",
                    retryable=True,
                    action="Retry after the earlier review action completes.",
                )
            resource = _canonical_cv_review_resource(run_id, run_job_id)
            if body.review_item_id and resource.get("review_item_id") != body.review_item_id:
                raise ApiError(409, "review_resource_stale", "Review item changed.", action="Refresh CV review.")
            if resource.get("review_revision") != review_revision:
                raise ApiError(409, "review_resource_stale", "Review resource changed.", action="Refresh CV review.")
            expected_pipeline_row_revision = getattr(run, "row_revision", None)
            if expected_pipeline_row_revision is None:
                expected_pipeline_row_revision = sqlite_store_module.get_pipeline_run_row_revision(run_id)
            if body.action not in set(resource.get("allowed_actions") or []):
                raise ApiError(409, "review_action_not_allowed", "Review action is not allowed for current state.", action="Refresh CV review.")
            debug_payload = _load_run_cv_generation_debug_payload(run)
            if not isinstance(debug_payload, dict):
                raise ApiError(409, "review_unavailable", "No CV review payload is available.", action="Refresh Run.")
            records = list(debug_payload.get("debug_records") or debug_payload.get("cv_generation_debug_records") or [])
            target_record = next(
                (
                    value for value in records
                    if isinstance(value, dict)
                    and str(value.get("status") or "").strip() == "review_required"
                    and str(value.get("job_url") or "").strip() == job_url
                    and (not body.review_item_id or str(value.get("review_item_id") or "").strip() == body.review_item_id)
                ),
                None,
            )
            if target_record is None:
                raise ApiError(404, "review_item_not_found", "Review-required item was not found.", action="Refresh CV review.")
            uncertainties = [value for value in list(target_record.get("uncertainties") or []) if isinstance(value, dict)]
            target_uncertainty = next(
                (
                    value for value in uncertainties
                    if (not body.uncertainty_id or str(value.get("uncertainty_id") or "") == body.uncertainty_id)
                    and (not body.resolution_key or str(value.get("resolution_key") or "") == body.resolution_key)
                ),
                None,
            )
            if target_uncertainty is None:
                raise ApiError(422, "uncertainty_not_found", "Uncertainty was not found for resolution.", action="Refresh CV review.")
            resource_uncertainty = next(
                (
                    value for value in list(resource.get("uncertainties") or [])
                    if isinstance(value, dict)
                    and str(value.get("uncertainty_id") or "") == str(target_uncertainty.get("uncertainty_id") or "")
                    and str(value.get("resolution_key") or "") == str(target_uncertainty.get("resolution_key") or "")
                ),
                None,
            )
            if not isinstance(resource_uncertainty, dict):
                raise ApiError(409, "review_action_not_allowed", "Uncertainty is not actionable in current state.", action="Refresh CV review.")
            uncertainty_actionable = resource_uncertainty.get("is_actionable")
            if uncertainty_actionable is None:
                uncertainty_actionable = _is_hitl_resolution_pending(
                    resource_uncertainty.get("resolution_status") or resource_uncertainty.get("resolution_action")
                )
            uncertainty_allowed_actions = resource_uncertainty.get("allowed_actions")
            if uncertainty_allowed_actions is None and uncertainty_actionable:
                uncertainty_allowed_actions = resource.get("allowed_actions") or []
            if not uncertainty_actionable:
                raise ApiError(409, "review_action_not_allowed", "Uncertainty is not actionable in current state.", action="Refresh CV review.")
            if body.action not in set(uncertainty_allowed_actions or []):
                raise ApiError(409, "review_action_not_allowed", "Action is not allowed for this uncertainty.", action="Refresh CV review.")
            resolution_key = str(body.resolution_key or target_uncertainty.get("resolution_key") or "").strip()
            requested_payload = {"answer_text": str(body.answer_text or "").strip()}
            resolution_identity = {
                "candidate_profile_id": str(target_record.get("candidate_profile_id") or target_uncertainty.get("candidate_profile_id") or ""),
                "candidate_profile_revision": str(target_record.get("candidate_profile_revision") or target_uncertainty.get("candidate_profile_revision") or ""),
                "source_profile_fingerprint": str(target_record.get("source_profile_fingerprint") or target_uncertainty.get("source_profile_fingerprint") or ""),
                "resolution_key": resolution_key,
                "requirement_instance_id": str(target_uncertainty.get("requirement_instance_id") or ""),
            }
            existing_resolution = sqlite_store_module.get_requirement_resolution(**resolution_identity)
            if isinstance(existing_resolution, dict) and (
                str(existing_resolution.get("resolution_action") or "") != body.action
                or dict(existing_resolution.get("resolution_payload") or {}) != requested_payload
            ):
                raise ApiError(
                    409,
                    "requirement_resolution_conflict",
                    "Requirement uncertainty already has a different durable resolution.",
                    action="Refresh CV review.",
                )
            resolution_id_hint = str(uuid.uuid4())
            resolution_action_id = f"requirement-resolution:{resolution_id_hint}"
            resolution_queue_key = resolution_action_id
            try:
                resolution_row = sqlite_store_module.save_requirement_resolution(
                    {
                        "resolution_id": resolution_id_hint,
                        "run_job_id": run_job_id,
                        "run_id": run_id,
                        "expected_row_revision": job.get("row_revision"),
                        "expected_pipeline_row_revision": expected_pipeline_row_revision,
                        **resolution_identity,
                        "resolution_action": body.action,
                        "resolution_payload": requested_payload,
                        "actor": body.actor or "local_operator",
                        "enqueue_intent": {
                            "run_id": run_id,
                            "job_url": job_url,
                            "actor": body.actor or "local_operator",
                            "note": body.note,
                            "idempotency_key": resolution_queue_key,
                            "action_id": resolution_action_id,
                        },
                    }
                )
            except ValueError as exc:
                if str(exc) == "review_resource_stale":
                    raise ApiError(409, "review_resource_stale", "Review resource changed.", action="Refresh CV review.") from exc
                if str(exc) == "requirement_resolution_conflict":
                    raise ApiError(
                        409,
                        "requirement_resolution_conflict",
                        "Requirement uncertainty already has a different durable resolution.",
                        action="Refresh CV review.",
                    ) from exc
                raise
            resolution_id = str(resolution_row.get("resolution_id") or "")
            enqueue_intent = sqlite_store_module.get_requirement_resolution_enqueue_intent(resolution_id)
            if enqueue_intent is None and resolution_row.get("created") is not False:
                enqueue_intent = {
                    "intent_id": f"test-only:{resolution_id}",
                    "run_id": run_id,
                    "job_url": job_url,
                    "actor": body.actor or "local_operator",
                    "note": body.note,
                    "idempotency_key": f"requirement-resolution:{resolution_id}",
                    "action_id": f"requirement-resolution:{resolution_id}",
                    "status": "pending",
                }
            if resolution_row.get("created") is False and (
                not isinstance(enqueue_intent, dict)
                or str(enqueue_intent.get("status") or "") == "enqueued"
            ):
                raise ApiError(
                    409,
                    "requirement_resolution_conflict",
                    "Requirement uncertainty already has a resolution.",
                    action="Refresh CV review.",
                )
            if not isinstance(enqueue_intent, dict):
                raise ApiError(409, "requirement_resolution_enqueue_missing", "Resolution enqueue intent is missing.", action="Refresh CV review.")
            claimed_enqueue_intent = False
            if not str(enqueue_intent.get("intent_id") or "").startswith("test-only:"):
                claimed_enqueue_intent = sqlite_store_module.claim_requirement_resolution_enqueue_intent(
                    str(enqueue_intent["intent_id"]),
                    claim_token=str(uuid.uuid4()),
                )
                if not isinstance(claimed_enqueue_intent, dict) or not claimed_enqueue_intent.get("claimed"):
                    if (
                        isinstance(claimed_enqueue_intent, dict)
                        and str(claimed_enqueue_intent.get("status") or "") == "pending"
                        and str(claimed_enqueue_intent.get("queue_job_id") or "").startswith("claim:")
                    ):
                        raise ApiError(
                            409,
                            "requirement_resolution_enqueue_in_progress",
                            "A regeneration enqueue is already in progress for this resolution.",
                            action="Refresh CV review.",
                        )
                    raise ApiError(
                        409,
                        "requirement_resolution_conflict",
                        "Requirement uncertainty already has a settled resolution enqueue.",
                        action="Refresh CV review.",
                    )
                enqueue_intent = claimed_enqueue_intent
            durable_action = str(resolution_row.get("resolution_action") or body.action)
            durable_payload = dict(resolution_row.get("resolution_payload") or requested_payload)
            try:
                regeneration_job_id = enqueue_cv_regenerate_once_with_job_id(
                    run_id=str(enqueue_intent.get("run_id") or run_id),
                    job_url=str(enqueue_intent.get("job_url") or job_url),
                    actor=str(enqueue_intent.get("actor") or body.actor or "local_operator"),
                    note=str(enqueue_intent.get("note") or body.note or "") or None,
                    idempotency_key=str(enqueue_intent.get("idempotency_key") or f"requirement-resolution:{resolution_id}"),
                    action_id=str(enqueue_intent.get("action_id") or f"requirement-resolution:{resolution_id}"),
                    redis_url=redis_url,
                )
            except Exception as exc:
                if claimed_enqueue_intent:
                    sqlite_store_module.settle_requirement_resolution_enqueue_intent(
                        str(enqueue_intent["intent_id"]),
                        claim_token=str(enqueue_intent["queue_job_id"]),
                        status="failed",
                        error_message=str(exc),
                    )
                else:
                    sqlite_store_module.update_requirement_resolution_enqueue_intent(
                        str(enqueue_intent["intent_id"]),
                        status="failed",
                        error_message=str(exc),
                    )
                raise
            target_uncertainty["resolution_action"] = durable_action
            target_uncertainty["resolution_payload"] = durable_payload
            target_uncertainty["resolution_id"] = resolution_id
            actions = [value for value in list(debug_payload.get("hitl_review_actions") or []) if isinstance(value, dict)]
            actions.append(
                {
                    "review_item_id": str(target_record.get("review_item_id") or "").strip() or None,
                    "job_url": job_url,
                    "action": durable_action,
                    "resolution_status": _normalize_hitl_resolution_status(durable_action, None),
                    "actor": str(resolution_row.get("actor") or body.actor or "local_operator"),
                    "note": body.note,
                    "uncertainty_id": body.uncertainty_id,
                    "resolution_key": resolution_key,
                    "answer_text": str(durable_payload.get("answer_text") or "").strip() or None,
                    "resolution_action": durable_action,
                    "regeneration_job_id": regeneration_job_id,
                    "resolution_id": resolution_id,
                    "idempotency_key": idempotency_key,
                    "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                }
            )
            debug_payload["hitl_review_actions"] = actions
            expected_debug_row_revision = (
                int(expected_pipeline_row_revision) + (1 if resolution_row.get("created") is not False else 0)
                if expected_pipeline_row_revision is not None
                else None
            )
            debug_update_args = {
                "client": client,
                **(
                    {"expected_row_revision": expected_debug_row_revision}
                    if expected_debug_row_revision is not None
                    else {}
                ),
            }
            debug_result = update_run_cv_generation_debug(
                run_id,
                _json.dumps(debug_payload, ensure_ascii=False),
                **debug_update_args,
            )
            if isinstance(debug_result, dict) and debug_result.get("persistence_status") != "persisted":
                if claimed_enqueue_intent:
                    sqlite_store_module.settle_requirement_resolution_enqueue_intent(
                        str(enqueue_intent["intent_id"]),
                        claim_token=str(enqueue_intent["queue_job_id"]),
                        status="enqueued",
                        queue_job_id=regeneration_job_id,
                        error_message=str(debug_result.get("degradation_reason") or "review_resource_stale"),
                    )
                else:
                    sqlite_store_module.update_requirement_resolution_enqueue_intent(
                        str(enqueue_intent["intent_id"]),
                        status="enqueued",
                        queue_job_id=regeneration_job_id,
                        error_message=str(debug_result.get("degradation_reason") or "review_resource_stale"),
                    )
                raise ApiError(
                    409,
                    "review_resource_stale",
                    "Review resource changed.",
                    action="Refresh CV review.",
                )
            if claimed_enqueue_intent:
                settled = sqlite_store_module.settle_requirement_resolution_enqueue_intent(
                    str(enqueue_intent["intent_id"]),
                    claim_token=str(enqueue_intent["queue_job_id"]),
                    status="enqueued",
                    queue_job_id=regeneration_job_id,
                    error_message=None,
                )
                if not settled:
                    raise ApiError(409, "requirement_resolution_enqueue_conflict", "Regeneration enqueue ownership changed.", action="Refresh CV review.")
            else:
                sqlite_store_module.update_requirement_resolution_enqueue_intent(
                    str(enqueue_intent["intent_id"]),
                    status="enqueued",
                    queue_job_id=regeneration_job_id,
                    error_message=None,
                )
            refreshed = _canonical_cv_review_resource(run_id, run_job_id)
            response = {
                **refreshed,
                "action_id": f"requirement-resolution:{resolution_id}",
                "regeneration_job_id": regeneration_job_id,
                "status": "queued",
            }
            if isinstance(idempotent_action, dict) and idempotent_action.get("action_id"):
                store.complete_idempotent_action(str(idempotent_action["action_id"]), response)
            return JSONResponse(
                status_code=202,
                content=_data_response(response),
            )
        except Exception:
            if (
                not replay_in_progress
                and isinstance(idempotent_action, dict)
                and idempotent_action.get("action_id")
            ):
                try:
                    store.fail_idempotent_action(str(idempotent_action["action_id"]))
                except Exception:
                    pass
            raise

    @app.get("/cv-versions/{cv_version_id}/download")
    def download_canonical_cv(cv_version_id: str) -> Response:
        try:
            download = _resolve_run_store().get_cv_download(cv_version_id)
        except ValueError as exc:
            raise ApiError(
                409,
                "artifact_not_available",
                "CV file failed integrity verification.",
                action="Regenerate CV or inspect Console.",
            ) from exc
        if download is None:
            raise ApiError(404, "cv_not_found", "CV version not found.", action="Refresh CV history.")
        filename = re.sub(
            r"[^A-Za-z0-9._-]+",
            "-",
            str(download.get("filename") or f"{cv_version_id}.md"),
        )
        return Response(
            content=bytes(download["content"]),
            media_type=str(download["media_type"]),
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(download["content_length"]),
                "ETag": f'"{download["content_checksum"]}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/cv-versions/{cv_version_id}/pdf")
    def download_canonical_cv_pdf(cv_version_id: str) -> Response:
        try:
            download = _resolve_run_store().get_cv_pdf_download(cv_version_id)
        except ValueError as exc:
            raise ApiError(
                409,
                "pdf_artifact_not_available",
                "PDF artifact failed integrity verification.",
                action="Regenerate CV or inspect Console.",
            ) from exc
        if download is None:
            raise ApiError(404, "pdf_not_found", "PDF artifact not found.", action="Regenerate CV.")
        filename = re.sub(r"[^A-Za-z0-9._-]+", "-", str(download.get("filename") or f"{cv_version_id}.pdf"))
        return Response(
            content=bytes(download["content"]),
            media_type=str(download["media_type"]),
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(download["content_length"]),
                "ETag": f'"{download["content_checksum"]}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/cv-versions/{cv_version_id}/actions/retry-pdf")
    def retry_canonical_cv_pdf(cv_version_id: str) -> dict[str, Any]:
        store = _resolve_run_store()
        try:
            artifact = store.get_cv_pdf_retry_context(cv_version_id)
        except ValueError as exc:
            raise ApiError(
                409,
                "cv_pdf_retry_not_allowed",
                "PDF retry is not available for this CV version.",
                action="Refresh CV history and retry only an accepted version.",
            ) from exc
        if artifact is None:
            raise ApiError(404, "cv_not_found", "CV version not found.", action="Refresh CV history.")
        run = store.get_run(str(artifact.get("run_id") or ""))
        config = _load_run_effective_config_snapshot(run) if run else {}
        if not ((config.get("cv") or {}).get("renderer") or {}):
            try:
                config = load_config(run.config_path) if run else load_config()
            except (FileNotFoundError, ValueError):
                config = {}
        try:
            if get_cv_renderer_strategy(config) != "mycvs_v1":
                config = {}
        except ValueError:
            config = {}
        if not config:
            raise ApiError(
                409,
                "cv_pdf_retry_not_available",
                "No compatible CV renderer configuration is available.",
                action="Regenerate this CV from its run.",
            )
        try:
            markdown = bytes(artifact["content"]).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ApiError(
                409,
                "artifact_not_available",
                "Stored CV Markdown is not valid UTF-8.",
                action="Regenerate this CV from its run.",
            ) from exc
        try:
            with tempfile.TemporaryDirectory(prefix="fitcv-pdf-retry-") as output_dir:
                render_acceptance = render_cv_native_acceptance(
                    markdown, config, output_dir=Path(output_dir).resolve(), markdown_native=True
                )
                render_acceptance = render_acceptance if isinstance(render_acceptance, dict) else {}
                pdf_path_value = str(render_acceptance.get("artifact_pdf_path") or "").strip()
                pdf_path = Path(pdf_path_value)
                pdf_content = pdf_path.read_bytes() if pdf_path_value and pdf_path.is_file() else None
        except (OSError, TypeError, ValueError) as exc:
            raise ApiError(
                422,
                "cv_pdf_retry_rejected",
                "PDF retry did not produce a verified artifact.",
                retryable=True,
                action="Retry PDF rendering or inspect Console.",
            ) from exc
        renderer_identity = build_markdown_render_proof_identity(markdown, config)
        if not pdf_content or not pdf_content.startswith(b"%PDF-") or not final_artifact_acceptance_passes(
            content_acceptance=True,
            page_fit_status=render_acceptance.get("page_fit_status"),
            render_acceptance=render_acceptance,
            content_checksum=str(artifact["content_checksum"]),
            artifact_bytes=pdf_content,
            expected_renderer_identity=renderer_identity,
        ):
            raise ApiError(
                422,
                "cv_pdf_retry_rejected",
                "PDF retry did not pass the render proof checks.",
                retryable=True,
                action="Retry PDF rendering or inspect Console.",
            )
        try:
            updated = store.attach_cv_pdf_retry(
                cv_version_id,
                content_checksum=str(artifact["content_checksum"]),
                pdf_content=pdf_content,
                render_acceptance=render_acceptance,
                renderer_identity=renderer_identity,
            )
        except ValueError as exc:
            raise ApiError(
                409,
                "cv_pdf_retry_conflict",
                "The CV version changed while its PDF was being rendered.",
                action="Refresh CV history before retrying.",
            ) from exc
        return _data_response(
            {
                "version_id": cv_version_id,
                "generation_status": updated.get("generation_status"),
                "pdf_status": updated.get("pdf_status"),
                "pdf_content_checksum": updated.get("pdf_content_checksum"),
                "evidence_state": updated.get("evidence_state"),
            }
        )

    @app.get("/cv-versions/{cv_version_id}/preview")
    def preview_canonical_cv(cv_version_id: str) -> Response:
        try:
            preview = _resolve_run_store().get_cv_preview(cv_version_id)
        except ValueError as exc:
            raise ApiError(
                409,
                "artifact_not_available",
                "CV file failed integrity verification.",
                retryable=False,
                action="Regenerate CV or inspect Console.",
            ) from exc
        if preview is None:
            raise ApiError(
                404,
                "cv_not_found",
                "CV version not found.",
                action="Refresh CV history.",
            )
        if not preview.get("preview_available"):
            generation_status = str(preview.get("generation_status") or "")
            is_pending = generation_status in {"pending", "running"}
            raise ApiError(
                409,
                "artifact_not_available",
                "CV preview is not available for this version.",
                retryable=is_pending,
                action=(
                    "Wait for generation and retry."
                    if is_pending
                    else "Download the CV, regenerate it, or inspect Console."
                ),
            )
        return Response(
            content=bytes(preview["content"]),
            media_type=str(preview["media_type"]),
            headers={
                "Content-Disposition": "inline",
                "Content-Length": str(preview["content_length"]),
                "ETag": f'"{preview["content_checksum"]}"',
                "X-CV-Version-ID": cv_version_id,
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/runs/{run_id}/jobs/{run_job_id}/cvs/actions/regenerate")
    def regenerate_canonical_cv(
        run_id: str,
        run_job_id: str,
        body: CvRegenerateRequest,
        request: Request,
    ) -> JSONResponse:
        job = _require_canonical_run_job(run_id, run_job_id)
        store = _resolve_run_store()
        key = _required_idempotency_key(request)
        fingerprint = _request_fingerprint(
            {
                "run_id": run_id,
                "run_job_id": run_job_id,
                "parent_cv_version_id": body.parent_cv_version_id,
            }
        )
        try:
            action = store.reserve_idempotent_action(
                f"cv.regenerate:{run_job_id}", key, fingerprint
            )
        except ValueError as exc:
            raise ApiError(
                409,
                "idempotency_conflict",
                "Idempotency key was already used for a different request.",
                action="Retry with a new Idempotency-Key.",
            ) from exc
        if action.get("replayed") and action.get("response") is not None:
            if action["response"].get("status") == "failed":
                raise ApiError(
                    503,
                    "cv_regeneration_failed",
                    "CV regeneration could not be queued.",
                    retryable=True,
                    action="Retry with a new Idempotency-Key when queue service is available.",
                )
            return JSONResponse(status_code=202, content=_data_response(action["response"]))
        version_id = str(uuid.uuid4())
        try:
            version = store.reserve_cv_regeneration(
                run_job_id,
                version_id=version_id,
                idempotency_key=key,
                action_id=str(action["action_id"]),
                input_snapshot=job,
                parent_cv_version_id=body.parent_cv_version_id,
            )
        except ValueError as exc:
            message = str(exc)
            code = "cv_regeneration_not_allowed" if message.startswith("cv_regeneration_not_allowed") else "cv_regeneration_failed"
            raise ApiError(
                409,
                code,
                "CV regeneration could not be started.",
                action="Refresh CV history and retry when Regenerate is available.",
            ) from exc
        reserved_version_id = str(version.get("version_id") or version_id)
        try:
            queue_job_id = enqueue_cv_regenerate_once_with_job_id(
                run_id=run_id,
                job_url=str(job.get("source_url") or ""),
                actor="admin",
                redis_url=redis_url,
                cv_version_id=reserved_version_id,
                parent_cv_version_id=body.parent_cv_version_id,
                idempotency_key=key,
                action_id=str(action["action_id"]),
            )
        except Exception as exc:
            failed_version = store.update_cv_version(
                reserved_version_id,
                generation_status="generation_failed",
                error_code="enqueue_failed",
                error_message=str(exc),
            )
            store.complete_idempotent_action(
                str(action["action_id"]),
                {
                    "action_id": action["action_id"],
                    "status": "failed",
                    "queue_job_id": None,
                    "cv_version": failed_version,
                },
            )
            raise ApiError(
                503,
                "cv_regeneration_failed",
                "CV regeneration could not be queued.",
                retryable=True,
                action="Retry with a new Idempotency-Key when queue service is available.",
            ) from exc
        response = {
            "action_id": action["action_id"],
            "status": "queued",
            "queue_job_id": queue_job_id,
            "cv_version": version,
        }
        store.complete_idempotent_action(str(action["action_id"]), response)
        return JSONResponse(status_code=202, content=_data_response(response))

    def _find_manual_export_row(run: Any, job: dict[str, Any]) -> dict[str, Any] | None:
        raw_export = str(getattr(run, "results_export_json", "") or "").strip()
        if not raw_export:
            return None
        export_payload = _load_json_object(raw_export) or {}
        export_results = export_payload.get("results")
        if not isinstance(export_results, list):
            return None
        snapshot = job.get("source_snapshot") if isinstance(job.get("source_snapshot"), dict) else {}
        identity_values = {
            str(value or "").strip()
            for value in (
                job.get("canonical_job_identity"),
                job.get("raw_job_fingerprint"),
                job.get("source_url"),
                job.get("job_url"),
                snapshot.get("canonical_job_identity"),
                snapshot.get("raw_job_fingerprint"),
                snapshot.get("job_url"),
                snapshot.get("url"),
            )
            if str(value or "").strip()
        }
        for row in export_results:
            if not isinstance(row, dict):
                continue
            row_ids = {
                str(row.get(k) or "").strip()
                for k in ("canonical_job_identity", "raw_job_fingerprint", "job_url", "source_job_url")
                if str(row.get(k) or "").strip()
            }
            if identity_values & row_ids:
                return row
        return None

    def _extract_manual_final_rank(
        run: Any,
        job: dict[str, Any],
        *,
        export_row: dict[str, Any] | None = None,
    ) -> int | None:
        matched_row = export_row if export_row is not None else _find_manual_export_row(run, job)
        if isinstance(matched_row, dict):
            export_scores = matched_row.get("scores") if isinstance(matched_row.get("scores"), dict) else {}
            if "final_rank" in export_scores:
                candidate_rank = export_scores.get("final_rank")
            elif "final_rank" in matched_row:
                candidate_rank = matched_row.get("final_rank")
            elif "rank" in matched_row:
                candidate_rank = matched_row.get("rank")
            else:
                return None
            if isinstance(candidate_rank, bool) or not isinstance(candidate_rank, int) or candidate_rank < 1:
                return None
            return candidate_rank
        candidate_rank = job.get("final_rank")
        if isinstance(candidate_rank, bool) or not isinstance(candidate_rank, int) or candidate_rank < 1:
            return None
        return candidate_rank

    def _is_uncertain_enqueue_error(exc: BaseException) -> bool:
        if getattr(exc, "uncertain", False) is True:
            return True
        if isinstance(exc, (TimeoutError, ConnectionResetError, BrokenPipeError)):
            return True
        msg = str(exc).casefold()
        return any(token in msg for token in ("uncertain", "timed out", "timeout", "connection reset", "lost after send"))

    def _find_cv_version_for_action(
        store: Any,
        run_job_id: str,
        action_id: str,
        version_id: str | None = None,
    ) -> dict[str, Any] | None:
        try:
            versions = list(store.list_cv_versions(run_job_id) or [])
        except Exception:
            versions = []
        for ver in versions:
            if not isinstance(ver, dict):
                continue
            if version_id and str(ver.get("version_id") or "").strip() == str(version_id).strip():
                return dict(ver)
            if action_id and str(ver.get("action_id") or "").strip() == str(action_id).strip():
                return dict(ver)
        return None

    def _classify_manual_attempt_block(store: Any, run_job_id: str, job: dict[str, Any]) -> str | None:
        try:
            versions = list(store.list_cv_versions(run_job_id) or [])
        except Exception:
            versions = []
        usable_statuses = {"generated", "review_required", "not_validated", "pdf_failed"}
        for ver in versions:
            if not isinstance(ver, dict):
                continue
            gen_status = str(ver.get("generation_status") or "").strip().lower()
            err_code = str(ver.get("error_code") or "").strip().lower()
            if gen_status in usable_statuses:
                return "CV generation already exists for this job."
            if gen_status == "pending" and err_code == "enqueue_uncertain":
                return "An uncertain manual CV enqueue attempt is awaiting reconciliation."
            if gen_status in {"pending", "running"}:
                return "CV generation is already in progress for this job."
        latest_status = str(job.get("latest_cv_attempt_status") or "").strip().lower()
        if job.get("current_cv_version_id") and (
            not versions or any(str(v.get("version_id") or "") == str(job.get("current_cv_version_id")) for v in versions)
        ):
            return "CV generation already exists or is in progress for this job."
        if latest_status in {"pending", "running", "enqueue_uncertain", "lifecycle_unresolved"}:
            return "CV generation is already in progress or awaiting reconciliation for this job."
        return None

    @app.post("/runs/{run_id}/jobs/{run_job_id}/cvs/actions/generate")
    def generate_manual_outside_cutoff_cv(
        run_id: str,
        run_job_id: str,
        body: CvManualGenerateRequest,
        request: Request,
    ) -> JSONResponse:
        reason = str(body.reason or "").strip()
        if not reason:
            raise ApiError(
                422,
                "validation_failed",
                "Request validation failed.",
                field_errors=[
                    {
                        "field": "reason",
                        "code": "required",
                        "message": "A reason is required to generate a CV for a job outside Final Top N.",
                    }
                ],
                action="Provide a non-empty selection reason and retry.",
            )
        if len(reason) > 1000:
            raise ApiError(
                422,
                "validation_failed",
                "Request validation failed.",
                field_errors=[
                    {
                        "field": "reason",
                        "code": "too_long",
                        "message": "Selection reason must be 1000 characters or fewer.",
                    }
                ],
                action="Shorten the selection reason and retry.",
            )
        store = _resolve_run_store()
        run = store.get_run(run_id)
        if run is None:
            raise ApiError(
                404,
                "run_not_found",
                "Run not found.",
                action="Return to Runs and select an existing Run.",
            )
        job = _require_canonical_run_job(run_id, run_job_id)
        key = _required_idempotency_key(request)
        actor = str(body.actor or "admin").strip() or "admin"
        fingerprint = _request_fingerprint(
            {
                "run_id": run_id,
                "run_job_id": run_job_id,
                "reason": reason,
                "actor": actor,
                "trigger": "manual_outside_top_n",
            }
        )
        try:
            action = store.reserve_idempotent_action(
                "cv.manual_generate", key, fingerprint
            )
        except ValueError as exc:
            raise ApiError(
                409,
                "idempotency_conflict",
                "Idempotency key was already used for a different request.",
                action="Retry with a new Idempotency-Key.",
            ) from exc

        action_id = str(action["action_id"])
        if action.get("replayed"):
            stored_resp = dict(action["response"]) if isinstance(action.get("response"), dict) else None
            stored_version_id = (
                str((stored_resp.get("cv_version") or {}).get("version_id") or stored_resp.get("cv_version_id") or "").strip()
                if stored_resp
                else None
            )
            live_ver = _find_cv_version_for_action(store, run_job_id, action_id, stored_version_id)
            if stored_resp is not None:
                if live_ver is not None:
                    live_status = str(live_ver.get("generation_status") or "").strip().lower()
                    if stored_resp.get("status") in {"failed", "uncertain"} and live_status not in {"", "generation_failed", "pending"}:
                        reconciled = {
                            **stored_resp,
                            "status": "queued" if live_status == "running" else live_status,
                            "cv_version": live_ver,
                        }
                        try:
                            store.complete_idempotent_action(action_id, reconciled)
                        except Exception:
                            pass
                        return JSONResponse(status_code=202, content=_data_response(reconciled))
                    if stored_resp.get("status") == "queued" and live_status != "generation_failed":
                        reconciled = {**stored_resp, "cv_version": live_ver}
                        return JSONResponse(status_code=202, content=_data_response(reconciled))
                if stored_resp.get("status") == "failed":
                    raise ApiError(
                        503,
                        "manual_cv_generation_failed",
                        "Manual CV generation could not be queued.",
                        retryable=True,
                        action="Retry with a new Idempotency-Key when queue service is available.",
                        data=stored_resp,
                    )
                if stored_resp.get("status") == "uncertain":
                    raise ApiError(
                        503,
                        "manual_cv_enqueue_uncertain",
                        "Manual CV generation enqueue outcome is uncertain and requires reconciliation.",
                        retryable=True,
                        action="Retry with the same Idempotency-Key or inspect CV version status before retrying.",
                        data=stored_resp,
                    )
                return JSONResponse(status_code=202, content=_data_response(stored_resp))
            if live_ver is not None:
                live_status = str(live_ver.get("generation_status") or "").strip().lower()
                live_err = str(live_ver.get("error_code") or "").strip().lower()
                manual_meta = dict(live_ver.get("manual_selection") or {})
                reconciled_payload = {
                    "action_id": action_id,
                    "cv_version_id": str(live_ver.get("version_id") or ""),
                    "cv_version": live_ver,
                    "manual_selection": manual_meta,
                }
                if live_status == "pending" and live_err == "enqueue_uncertain":
                    raise ApiError(
                        503,
                        "manual_cv_enqueue_uncertain",
                        "Manual CV generation enqueue outcome is uncertain and requires reconciliation.",
                        retryable=True,
                        action="Retry with the same Idempotency-Key or inspect CV version status before retrying.",
                        data={**reconciled_payload, "status": "uncertain", "queue_job_id": None},
                    )
                if live_status == "generation_failed" and live_err == "enqueue_failed":
                    raise ApiError(
                        503,
                        "manual_cv_generation_failed",
                        "Manual CV generation could not be queued.",
                        retryable=True,
                        action="Retry with a new Idempotency-Key when queue service is available.",
                        data={**reconciled_payload, "status": "failed", "queue_job_id": None},
                    )
                return JSONResponse(
                    status_code=202,
                    content=_data_response({**reconciled_payload, "status": "queued" if live_status in {"pending", "running"} else live_status}),
                )

        def _fail_and_raise(
            status_code: int,
            code: str,
            message: str,
            *,
            action_text: str,
        ) -> Any:
            try:
                store.fail_idempotent_action(action_id)
            except Exception:
                pass
            raise ApiError(status_code, code, message, action=action_text)

        snapshot = job.get("source_snapshot") if isinstance(job.get("source_snapshot"), dict) else {}
        job_url = str(
            job.get("source_url")
            or job.get("job_url")
            or snapshot.get("job_url")
            or snapshot.get("jobUrl")
            or snapshot.get("url")
            or ""
        ).strip()
        identity = str(
            job.get("canonical_job_identity")
            or job.get("job_identity")
            or job.get("raw_job_fingerprint")
            or snapshot.get("canonical_job_identity")
            or snapshot.get("job_identity")
            or snapshot.get("raw_job_fingerprint")
            or job_url
            or ""
        ).strip()
        if not job_url or not identity:
            _fail_and_raise(
                409,
                "manual_cv_selection_ineligible",
                "Job identity or source provenance is missing.",
                action_text="Select a job with valid canonical identity and source URL.",
            )
        export_row = _find_manual_export_row(run, job)
        screening_candidate = (
            {
                **job,
                **(
                    {"reject_reasons": list(export_row.get("reject_reasons") or [])}
                    if isinstance(export_row, dict) and export_row.get("reject_reasons") and not job.get("reject_reasons")
                    else {}
                ),
            }
            if isinstance(export_row, dict)
            else job
        )
        if is_confirmed_screening_excluded(screening_candidate, snapshot=snapshot):
            _fail_and_raise(
                409,
                "manual_cv_selection_ineligible",
                "Job was excluded by confirmed Screening eligibility constraints.",
                action_text="Select an eligible overlooked job that was not rejected by Screening.",
            )
        score_state = normalize_score_state(job)
        has_valid_score = score_state["score_status"] == "valid" and score_state["ai_score"] is not None
        effective_cfg = _load_run_effective_config_snapshot(run)
        final_top_n = int(
            job.get("final_top_n")
            or (effective_cfg.get("pipeline") or {}).get("final_top_n", 15)
        )
        baseline_rank = job.get("baseline_rank")
        final_rank = _extract_manual_final_rank(run, job, export_row=export_row)
        export_scores = export_row.get("scores") if isinstance(export_row, dict) and isinstance(export_row.get("scores"), dict) else {}
        export_has_ranked_baseline = isinstance(export_scores.get("baseline_rank"), int) and not isinstance(
            export_scores.get("baseline_rank"), bool
        )
        if final_rank is None and (has_valid_score or export_has_ranked_baseline):
            _fail_and_raise(
                409,
                "manual_cv_rank_unavailable",
                "Persisted authoritative final_rank is unavailable for this job.",
                action_text="Ensure ranking completed with a persisted final_rank before manual selection.",
            )
        if final_rank is not None and final_rank <= final_top_n:
            _fail_and_raise(
                409,
                "manual_cv_selection_ineligible",
                "Only jobs outside configured Final Top N can be manually started here.",
                action_text="Use Regenerate CV for Final Top N jobs or select an overlooked job outside Final Top N.",
            )
        has_description = any(
            str(source.get(field) or "").strip()
            for source in (job, snapshot)
            for field in ("description", "job_description", "description_cleaned", "raw_description")
        )
        has_title = any(
            str(source.get(field) or "").strip()
            for source in (job, snapshot)
            for field in ("title", "job_title")
        )
        has_requirements = any(
            source.get(field)
            for source in (job, snapshot)
            for field in ("required_skills", "responsibilities", "requirements")
        )
        if not has_description and not (has_title and has_requirements):
            _fail_and_raise(
                409,
                "manual_cv_selection_ineligible",
                "Job is missing required description or requirement inputs for CV generation.",
                action_text="Select a job with complete source description inputs.",
            )
        profile_payload = _load_json_object(getattr(run, "candidate_profile_json", None)) or {}
        if not any(
            profile_payload.get(key)
            for key in ("skills", "experiences", "experience", "education", "projects", "achievements", "certifications")
        ):
            _fail_and_raise(
                409,
                "manual_cv_selection_ineligible",
                "Run candidate profile evidence is unavailable.",
                action_text="Ensure the Run retains valid candidate profile evidence.",
            )
        block_message = _classify_manual_attempt_block(store, run_job_id, job)
        if block_message is not None:
            _fail_and_raise(
                409,
                "cv_regeneration_not_allowed",
                block_message,
                action_text="Use Regenerate CV or wait for the active generation or reconciliation to finish.",
            )

        is_ranked_outside_top_n = bool(has_valid_score and final_rank is not None and final_rank > final_top_n)
        export_baseline_rank = export_scores.get("baseline_rank")
        persisted_baseline_rank = (
            baseline_rank
            if isinstance(baseline_rank, int) and not isinstance(baseline_rank, bool) and baseline_rank >= 1
            else export_baseline_rank
            if isinstance(export_baseline_rank, int) and not isinstance(export_baseline_rank, bool) and export_baseline_rank >= 1
            else None
        )
        selected_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        manual_selection = {
            "selected": True,
            "trigger": "manual_outside_top_n",
            "reason": reason,
            "actor": actor,
            "selected_at": selected_at,
            "outside_final_top_n": True,
            "configured_final_top_n": final_top_n,
            "baseline_rank": persisted_baseline_rank,
            "final_rank": final_rank,
            "ai_score": score_state["ai_score"] if has_valid_score else None,
            "score_status": score_state["score_status"] or "unscored",
            **({"unranked": True} if not is_ranked_outside_top_n else {}),
            "action_id": action_id,
            "idempotency_key": key,
        }
        version_id = str(uuid.uuid4())
        try:
            version = store.reserve_cv_regeneration(
                run_job_id,
                version_id=version_id,
                idempotency_key=key,
                action_id=action_id,
                input_snapshot={**job, "manual_selection": manual_selection},
                parent_cv_version_id=None,
            )
        except ValueError as exc:
            message = str(exc)
            code = "cv_regeneration_not_allowed" if message.startswith("cv_regeneration_not_allowed") else "manual_cv_generation_failed"
            _fail_and_raise(
                409,
                code,
                "Manual CV generation could not be started.",
                action_text="Refresh Run details and retry when CV generation is available.",
            )
        reserved_version_id = str(version.get("version_id") or version_id)
        try:
            store.record_manual_cv_stage_result(
                run_id=run_id,
                run_job_id=run_job_id,
                status="pending",
                outcome_code="manual_selection_queued",
                reason_code="manual_outside_top_n",
                manual_selection={**manual_selection, "cv_version_id": reserved_version_id},
            )
        except Exception:
            pass
        try:
            store.append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="cv_manual_generation_requested",
                    level="info",
                    message=(
                        f"Manual Stage 7 CV generation queued for rank #{final_rank} job outside Top {final_top_n}"
                        if final_rank is not None
                        else f"Manual Stage 7 CV generation queued for overlooked unranked job outside Top {final_top_n}"
                    ),
                    created_at=datetime.datetime.now(datetime.timezone.utc),
                    payload_json=_json.dumps(
                        {
                            "run_job_id": run_job_id,
                            "job_url": job_url,
                            "cv_version_id": reserved_version_id,
                            "action_id": action_id,
                            "manual_selection": manual_selection,
                        },
                        ensure_ascii=False,
                    ),
                )
            )
        except Exception:
            pass
        try:
            queue_job_id = enqueue_manual_cv_generation_with_job_id(
                run_id=run_id,
                run_job_id=run_job_id,
                job_url=job_url,
                reason=reason,
                actor=actor,
                redis_url=redis_url,
                cv_version_id=reserved_version_id,
                idempotency_key=key,
                action_id=action_id,
            )
        except Exception as exc:
            live_ver = _find_cv_version_for_action(store, run_job_id, action_id, reserved_version_id)
            live_status = str((live_ver or {}).get("generation_status") or "").strip().lower()
            if live_ver is not None and live_status not in {"", "pending"}:
                reconciled = {
                    "action_id": action_id,
                    "status": "queued" if live_status == "running" else live_status,
                    "queue_job_id": None,
                    "cv_version": live_ver,
                    "manual_selection": {**manual_selection, "cv_version_id": reserved_version_id},
                }
                try:
                    store.complete_idempotent_action(action_id, reconciled)
                except Exception:
                    pass
                return JSONResponse(status_code=202, content=_data_response(reconciled))

            if _is_uncertain_enqueue_error(exc):
                uncertain_version = live_ver or version
                try:
                    uncertain_version = store.update_cv_version(
                        reserved_version_id,
                        generation_status="pending",
                        error_code="enqueue_uncertain",
                        error_message=str(exc),
                    )
                except ValueError:
                    live_after = _find_cv_version_for_action(store, run_job_id, action_id, reserved_version_id)
                    if live_after is not None and str(live_after.get("generation_status") or "") not in {"", "pending"}:
                        reconciled = {
                            "action_id": action_id,
                            "status": "queued",
                            "queue_job_id": None,
                            "cv_version": live_after,
                            "manual_selection": {**manual_selection, "cv_version_id": reserved_version_id},
                        }
                        return JSONResponse(status_code=202, content=_data_response(reconciled))
                except Exception:
                    pass
                try:
                    store.record_manual_cv_stage_result(
                        run_id=run_id,
                        run_job_id=run_job_id,
                        status="enqueue_uncertain",
                        outcome_code="manual_cv_enqueue_uncertain",
                        reason_code="manual_outside_top_n",
                        manual_selection={**manual_selection, "cv_version_id": reserved_version_id},
                    )
                except Exception:
                    pass
                uncertain_response = {
                    "action_id": action_id,
                    "status": "uncertain",
                    "queue_job_id": None,
                    "cv_version_id": reserved_version_id,
                    "cv_version": uncertain_version,
                    "manual_selection": {**manual_selection, "cv_version_id": reserved_version_id},
                }
                try:
                    store.complete_idempotent_action(action_id, uncertain_response)
                except Exception:
                    pass
                raise ApiError(
                    503,
                    "manual_cv_enqueue_uncertain",
                    "Manual CV generation enqueue outcome is uncertain and requires reconciliation.",
                    retryable=True,
                    action="Retry with the same Idempotency-Key or inspect CV version status before starting a new request.",
                    data=uncertain_response,
                ) from exc

            try:
                failed_version = store.update_cv_version(
                    reserved_version_id,
                    generation_status="generation_failed",
                    error_code="enqueue_failed",
                    error_message=str(exc),
                )
            except ValueError:
                live_after = _find_cv_version_for_action(store, run_job_id, action_id, reserved_version_id)
                if live_after is not None and str(live_after.get("generation_status") or "") not in {"", "pending", "generation_failed"}:
                    return JSONResponse(
                        status_code=202,
                        content=_data_response({
                            "action_id": action_id,
                            "status": "queued",
                            "queue_job_id": None,
                            "cv_version": live_after,
                            "manual_selection": {**manual_selection, "cv_version_id": reserved_version_id},
                        }),
                    )
                failed_version = live_after or version
            try:
                store.record_manual_cv_stage_result(
                    run_id=run_id,
                    run_job_id=run_job_id,
                    status="generation_failed",
                    outcome_code="manual_cv_generation_failed",
                    reason_code="manual_outside_top_n",
                    manual_selection={**manual_selection, "cv_version_id": reserved_version_id},
                )
            except Exception:
                pass
            failed_response = {
                "action_id": action_id,
                "status": "failed",
                "queue_job_id": None,
                "cv_version_id": reserved_version_id,
                "cv_version": failed_version,
                "manual_selection": {**manual_selection, "cv_version_id": reserved_version_id},
            }
            try:
                store.complete_idempotent_action(action_id, failed_response)
            except Exception:
                pass
            raise ApiError(
                503,
                "manual_cv_generation_failed",
                "Manual CV generation could not be queued.",
                retryable=True,
                action="Retry with a new Idempotency-Key when queue service is available.",
                data=failed_response,
            ) from exc

        live_after_enqueue = _find_cv_version_for_action(store, run_job_id, action_id, reserved_version_id)
        effective_version = live_after_enqueue if live_after_enqueue is not None else version
        response = {
            "action_id": action_id,
            "status": "queued",
            "queue_job_id": queue_job_id,
            "cv_version": effective_version,
            "manual_selection": {**manual_selection, "cv_version_id": reserved_version_id},
        }
        try:
            store.complete_idempotent_action(action_id, response)
        except Exception:
            pass
        return JSONResponse(status_code=202, content=_data_response(response))

    @app.get("/runs/{run_id}/events")
    def get_run_events_list(
        run_id: str,
        cursor: str | None = None,
        limit: int = 100,
        direction: str = "after",
    ) -> dict[str, Any]:
        store = _resolve_run_store()
        if not sqlite_store_module.run_exists(run_id):
            raise ApiError(404, "run_not_found", "Run not found.", action="Refresh Runs.")
        if direction not in {"after", "before"}:
            raise ApiError(422, "validation_failed", "Event direction is invalid.")
        if limit < 1 or limit > 500:
            raise ApiError(
                422,
                "validation_failed",
                "Request validation failed.",
                field_errors=[
                    {"field": "limit", "code": "invalid_value", "message": "Use 1 through 500."}
                ],
                action="Fix highlighted fields and retry.",
            )
        try:
            result = store.get_process_events(
                "pipeline", run_id, limit=limit, cursor=cursor, direction=direction
            )
        except ValueError as exc:
            raise ApiError(
                422,
                "validation_failed",
                "Event cursor is invalid.",
                field_errors=[{"field": "cursor", "code": "invalid_value", "message": "Refresh Console."}],
                action="Clear the cursor and reload Console.",
            ) from exc
        events = [
            {
                "event_id": str(event.event_id),
                "time": event.recorded_at.isoformat(),
                "stage_id": str(event.operation),
                "level": str(event.level),
                "operation": str(event.operation),
                "state": str(event.state),
                "message": str(event.message),
                "payload": _load_json_object(str(event.payload_json or "")),
                "diagnostic_refs": _load_json_object(str(event.diagnostic_refs_json or "")),
            }
            for event in result.get("events", [])
        ]
        return {
            "data": events,
            "meta": {
                "run_id": run_id,
                "limit": limit,
                "cursor": cursor,
                "next_cursor": result.get("next_cursor"),
                "before_cursor": result.get("before_cursor"),
                "after_cursor": result.get("after_cursor"),
                "has_more_before": bool(result.get("has_more_before")),
                "has_more_after": bool(result.get("has_more_after")),
                "pending_recovery_count": int(result.get("pending_recovery_count") or 0),
                "total_count": int(result.get("total_count") or 0),
                "integrity_conflicts": len(result.get("integrity_conflicts") or []),
            },
        }

    @app.post("/runs/{run_id}/events/recover")
    def recover_run_events(run_id: str) -> dict[str, Any]:
        if not sqlite_store_module.run_exists(run_id):
            raise ApiError(404, "run_not_found", "Run not found.", action="Refresh Runs.")
        result = sqlite_store_module.recover_process_event_journal("pipeline", run_id)
        return _data_response(result)

    @app.get("/runs/{run_id}/debug-bundle")
    def download_canonical_debug_bundle(run_id: str) -> Response:
        store = _resolve_run_store()
        detail = store.get_run_detail(run_id)
        if detail is None:
            raise ApiError(404, "run_not_found", "Run not found.", action="Refresh Runs.")
        availability = store.get_debug_bundle_availability(run_id)
        if availability.get("status") != "available":
            raise ApiError(
                409,
                "artifact_not_available",
                "Debug bundle is not available.",
                retryable=availability.get("status") == "not_ready",
                action="Wait for Run completion or inspect Console.",
            )
        buffer = io.BytesIO()
        generated_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            run_payload = _json.dumps(
                _redact_debug_bundle_value(detail),
                sort_keys=True,
                default=str,
                indent=2,
            ).encode("utf-8")
            checksum = hashlib.sha256(run_payload).hexdigest()
            bundle.writestr("run.json", run_payload)
            bundle.writestr(
                "manifest.json",
                _json.dumps(
                    {
                        "run_id": run_id,
                        "generated_at": generated_at,
                        "included_artifacts": [
                            {"path": "run.json", "sha256": checksum}
                        ],
                        "redactions": ["credentials", "secrets", "raw uploaded files"],
                        "missing_optional_artifacts": [],
                    },
                    sort_keys=True,
                    indent=2,
                ),
            )
        content = buffer.getvalue()
        safe_run_id = re.sub(r"[^A-Za-z0-9._-]+", "-", run_id).strip("-") or "run"
        return Response(
            content=content,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_run_id}-debug-bundle.zip"',
                "Content-Length": str(len(content)),
                "ETag": f'"{hashlib.sha256(content).hexdigest()}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/admin/process-events.json")
    def get_process_event_export(
        process_type: str, process_id: str, limit: int = 200
    ) -> dict[str, Any]:
        page = get_process_events(process_type, process_id, limit=limit)
        return {
            "events": [
                {**dataclasses.asdict(event), "recorded_at": event.recorded_at.isoformat()}
                for event in page["events"]
            ],
            "integrity_conflicts": [
                {**dataclasses.asdict(conflict), "recorded_at": conflict.recorded_at.isoformat()}
                for conflict in page["integrity_conflicts"]
            ],
            "deliveries": page["deliveries"],
            "total_count": page["total_count"],
            "next_cursor": page["next_cursor"],
        }

    @app.get("/settings")
    def get_settings_view() -> dict:
        return load_active_settings()

    def _personalization_resource() -> dict[str, Any]:
        config = load_config()
        policy = config["decision_learning_policy"]
        domain_id = str(policy["domain_id"])
        strength_entry = next(
            entry for entry in SETTINGS_SCHEMA
            if entry["key"] == "preference_optimization.personalization_strength"
        )
        active = load_active_settings()
        ranking_mode = str(active.get("preference_optimization.ranking_mode", "baseline"))
        strength = float(
            active.get(
                "preference_optimization.personalization_strength",
                strength_entry["default"],
            )
        )
        compatible = None
        if ranking_mode == "personalized":
            provenance = current_activation_provenance(
                {"domain_id": domain_id}, config, personalization_strength=strength
            )
            compatible = _resolve_run_store().resolve_active_ranking_policy(
                domain_id, provenance["current_runtime_contract_fingerprint"]
            )
        fallback = ranking_mode == "personalized" and compatible is None
        return {
            "ranking_mode": ranking_mode,
            "effective_ranking_mode": "baseline" if fallback else ranking_mode,
            "personalization_strength": strength,
            "baseline_fallback": fallback,
            "active_policy_id": (
                str(compatible["policy_snapshot_id"]) if compatible is not None else None
            ),
            "revision": settings_revision(active),
            "bounds": {
                "minimum": float(strength_entry["min"]),
                "maximum": float(strength_entry["max"]),
                "step": float(strength_entry["step"]),
            },
        }

    @app.get("/personalization")
    def get_personalization(response: Response) -> dict[str, Any]:
        resource = _personalization_resource()
        response.headers["ETag"] = f'"{resource["revision"]}"'
        return _data_response(resource)

    @app.patch("/personalization")
    def patch_personalization(
        body: PersonalizationPatchRequest, response: Response
    ) -> dict[str, Any]:
        changes = {"preference_optimization.ranking_mode": body.ranking_mode}
        if body.personalization_strength is not None:
            changes["preference_optimization.personalization_strength"] = body.personalization_strength
        try:
            mutate_settings_atomically(
                changes=changes,
                updated_by=body.updated_by,
                expected_revision=body.expected_revision,
            )
        except SettingsRevisionConflict as exc:
            raise ApiError(
                409,
                "personalization_revision_conflict",
                "Personalization changed since last read.",
                action="Reload Personalization and retry.",
            ) from exc
        except ValidationError as exc:
            raise ApiError(
                422,
                "validation_failed",
                str(exc),
                action="Review Personalization values and retry.",
            ) from exc
        resource = _personalization_resource()
        response.headers["ETag"] = f'"{resource["revision"]}"'
        return _data_response(resource)

    @app.get(
        "/personalization/optimization",
        response_model=PersonalizationOptimizationEnvelope,
    )
    def get_personalization_optimization(response: Response) -> dict[str, Any]:
        resource = _personalization_optimization_resource(_resolve_run_store())
        response.headers["ETag"] = f'"{resource["settings_revision"]}"'
        return _data_response(resource)

    @app.post(
        "/personalization/optimization/candidate",
        response_model=PersonalizationOptimizationEnvelope,
    )
    def create_personalization_optimization_candidate(
        body: PersonalizationOptimizationCandidateRequest,
    ) -> dict[str, Any]:
        store = _resolve_run_store()
        active_settings = load_active_settings()
        if active_settings.get("preference_optimization.ranking_mode") != "personalized":
            result = {
                "status": "invalid_input",
                "error_code": "personalized_ranking_required",
            }
            _raise_personalization_optimization_error(
                result, _personalization_optimization_resource(store, result=result)
            )
        context = _optimization_page_context(store)
        if not context["evidence_ready"]:
            result = {
                "status": "insufficient_evidence",
                "error_code": "zero_rating_evidence",
            }
            return _data_response(_personalization_optimization_resource(store, result=result))
        try:
            result = create_ranking_policy_candidate(
                store.load_inverse_optimization_request(_OPTIMIZATION_DOMAIN_ID),
                store=store,
                config=load_config(),
                ranking_mode=str(
                    active_settings["preference_optimization.ranking_mode"]
                ),
                personalization_strength=float(
                    active_settings[
                        "preference_optimization.personalization_strength"
                    ]
                ),
                settings_revision=settings_revision(active_settings),
                expected_evidence_head_fingerprint=(
                    body.expected_evidence_head_fingerprint
                ),
                expected_parent_ref=body.expected_parent_ref,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            result = {"status": "failed", "error_code": _optimization_error_notice(exc)}
        resource = _personalization_optimization_resource(store, result=result)
        if result.get("status") not in {
            "candidate_created",
            "insufficient_evidence",
            "no_op",
            "evaluation_rejected",
        }:
            _raise_personalization_optimization_error(result, resource)
        return _data_response(resource)

    @app.post(
        "/personalization/optimization/candidates/{snapshot_id}/activate",
        response_model=PersonalizationOptimizationEnvelope,
    )
    def activate_personalization_optimization_candidate(
        snapshot_id: str,
        body: PersonalizationOptimizationActivationRequest,
    ) -> dict[str, Any]:
        actor = body.actor.strip()
        if not actor:
            raise ApiError(
                422,
                "actor_required",
                "Operator label is required.",
                action="Provide an operator label and retry.",
            )
        store = _resolve_run_store()
        context = _optimization_page_context(store)
        snapshot = next(
            (
                row
                for row in context["history"]["snapshots"]
                if row.get("policy_snapshot_id") == snapshot_id
            ),
            None,
        )
        if snapshot is None:
            raise ApiError(
                404,
                "snapshot_not_found",
                "Policy snapshot was not found.",
                action="Reload current personalization state.",
            )
        if not context["evidence_ready"]:
            result = {
                "status": "insufficient_evidence",
                "error_code": "zero_rating_evidence",
            }
            _raise_personalization_optimization_error(
                result, _personalization_optimization_resource(store, result=result)
            )
        try:
            result = store.activate_ranking_policy_candidate(
                snapshot_id,
                expected_parent_ref=body.expected_parent_ref,
                evidence_head_fingerprint=body.expected_evidence_head_fingerprint,
                acted_by=actor,
                **current_activation_provenance(snapshot, load_config()),
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            result = {
                "status": "failed",
                "error_code": _optimization_error_notice(exc),
            }
        else:
            result = {
                **result,
                "status": "activation_completed",
                "policy_snapshot_id": snapshot_id,
            }
        resource = _personalization_optimization_resource(store, result=result)
        if result.get("status") != "activation_completed":
            _raise_personalization_optimization_error(result, resource)
        return _data_response(resource)

    @app.get("/settings/pipeline")
    def get_pipeline_settings(response: Response) -> dict:
        try:
            resource = _pipeline_settings_resource(load_active_settings())
            response.headers["ETag"] = f'"{resource["revision"]}"'
            return _data_response(resource)
        except ValidationError as exc:
            raise ApiError(
                422,
                "validation_failed",
                "Pipeline settings are invalid.",
                field_errors=[],
                action="Fix invalid settings and retry.",
            ) from exc

    @app.patch("/settings/pipeline")
    def patch_pipeline_settings(body: PipelineSettingsPatch, response: Response) -> dict:
        changes = _pipeline_changes(body.changes)
        try:
            mutation_args: dict[str, Any] = {
                "changes": changes,
                "updated_by": body.updated_by,
            }
            if body.expected_revision is not None:
                mutation_args["expected_revision"] = body.expected_revision
            active = mutate_settings_atomically(**mutation_args)
            resource = _pipeline_settings_resource(active)
            response.headers["ETag"] = f'"{resource["revision"]}"'
            return _data_response(resource)
        except SettingsRevisionConflict as exc:
            raise ApiError(
                409,
                "settings_revision_conflict",
                "Pipeline settings changed since last read.",
                action="Reload Settings, review current values, and retry.",
            ) from exc
        except ValidationError as exc:
            raise ApiError(
                422,
                "validation_failed",
                str(exc),
                field_errors=[],
                action="Fix invalid settings and retry.",
            ) from exc
        except RuntimeError as exc:
            raise ApiError(
                500,
                "settings_persistence_failed",
                "Pipeline settings could not be saved.",
                retryable=True,
                action="Retry. If failure continues, inspect local storage health.",
            ) from exc

    @app.post("/settings/pipeline/actions/reset")
    def reset_pipeline_settings(body: PipelineSettingsReset, response: Response) -> dict:
        reset_keys = [canonical_settings_key(key) for key in body.keys]
        invalid = sorted(set(reset_keys) - pipeline_owned_keys)
        if invalid:
            raise ApiError(
                422,
                "validation_failed",
                "Settings contain unsupported fields.",
                field_errors=[
                    {
                        "field": key,
                        "code": "unsupported_field",
                        "message": "Setting is not owned by Pipeline settings.",
                    }
                    for key in invalid
                ],
                action="Remove unsupported fields and retry.",
            )
        read_only = sorted(set(reset_keys) & metadata_only_keys)
        if read_only:
            raise ApiError(
                422,
                "validation_failed",
                "Settings contain read-only fields.",
                field_errors=[
                    {
                        "field": key,
                        "code": "read_only",
                        "message": "Setting is read-only.",
                    }
                    for key in read_only
                ],
                action="Remove read-only fields and retry.",
            )
        try:
            mutation_args: dict[str, Any] = {
                "changes": {},
                "reset_keys": reset_keys,
                "updated_by": body.updated_by,
            }
            if body.expected_revision is not None:
                mutation_args["expected_revision"] = body.expected_revision
            active = mutate_settings_atomically(**mutation_args)
            resource = _pipeline_settings_resource(active)
            response.headers["ETag"] = f'"{resource["revision"]}"'
            return _data_response(resource)
        except SettingsRevisionConflict as exc:
            raise ApiError(
                409,
                "settings_revision_conflict",
                "Pipeline settings changed since last read.",
                action="Reload Settings, review current values, and retry.",
            ) from exc
        except ValidationError as exc:
            raise ApiError(
                422,
                "validation_failed",
                str(exc),
                field_errors=[],
                action="Fix invalid settings and retry.",
            ) from exc
        except RuntimeError as exc:
            raise ApiError(
                500,
                "settings_persistence_failed",
                "Pipeline settings could not be reset.",
                retryable=True,
                action="Retry. If failure continues, inspect local storage health.",
            ) from exc

    def _coerce_and_validate_single_setting(
        key: str,
        raw_value: Any,
    ) -> Any:
        canonical_key = canonical_settings_key(key)
        try:
            coerced = coerce_value(canonical_key, raw_value)
        except KeyError:
            raise HTTPException(status_code=422, detail=f"Unknown setting key: {key!r}")
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        try:
            validate_settings({canonical_key: coerced})
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return coerced

    async def _parse_uploaded_synonym_overlay(
        synonym_overlay_file: UploadFile | None,
        *,
        overlay_upload_scope: str,
        missing_file_detail: str,
        missing_filename_detail: str,
    ) -> tuple[str, dict[str, Any], str]:
        if not synonym_overlay_file:
            raise HTTPException(status_code=422, detail=missing_file_detail)
        filename = str(synonym_overlay_file.filename or "").strip()
        if not filename:
            raise HTTPException(status_code=422, detail=missing_filename_detail)
        raw_bytes = await synonym_overlay_file.read()
        if not raw_bytes:
            raise HTTPException(status_code=422, detail="Uploaded synonym overlay file is empty")
        try:
            raw_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=422, detail="Synonym overlay must be UTF-8 encoded text") from exc
        try:
            overlay_payload = parse_runtime_synonym_overlay_yaml(raw_text)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _validate_overlay_scope(overlay_payload, overlay_upload_scope)
        return filename, overlay_payload, raw_text

    @app.post("/settings/{key}", status_code=200)
    def update_setting(key: str, body: SettingUpdate) -> dict:
        canonical_key = canonical_settings_key(key)
        if canonical_key in metadata_only_keys:
            raise HTTPException(status_code=422, detail=f"Setting '{key}' is metadata-only and cannot be saved through single-key routes")
        if canonical_key in hidden_deprecated_keys:
            raise HTTPException(
                status_code=422,
                detail=f"Setting '{key}' is hidden_deprecated and cannot be saved through settings routes",
            )
        coerced = _coerce_and_validate_single_setting(canonical_key, body.value)
        try:
            save_setting(canonical_key, coerced, updated_by=body.updated_by)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {"key": canonical_key, "value": coerced}

    @app.get("/admin/settings", response_class=HTMLResponse)
    def admin_settings_view(request: Request) -> HTMLResponse:
        active = load_active_settings()
        return templates.TemplateResponse(
            request=request,
            name="settings.html",
            context=_build_settings_context(active),
        )

    if local_mode:
        @app.get("/admin/settings/{section}", response_class=HTMLResponse)
        def admin_settings_section(request: Request, section: str) -> HTMLResponse:
            if section == "prompt-management":
                prompts = [_prompt_configuration_resource(task_id) for task_id in prompt_presentation]
                return templates.TemplateResponse(
                    request=request,
                    name="prompt_management.html",
                    context={"prompts": prompts},
                )
            page = next(
                (candidate for candidate in pipeline_projection["pages"] if candidate["id"] == section),
                None,
            )
            if page is None or section == "overview":
                raise HTTPException(status_code=404, detail="Pipeline section not found")
            active = load_active_settings()
            return templates.TemplateResponse(
                request=request,
                name="settings.html",
                context=_build_settings_context(active, pipeline_page=page),
            )

    @app.post("/admin/settings/{key}", response_class=HTMLResponse)
    async def admin_settings_update_key(request: Request, key: str) -> HTMLResponse:
        from fastapi.responses import RedirectResponse
        form = await request.form()
        value = form.get("value", "")
        canonical_key = canonical_settings_key(key)
        if canonical_key in metadata_only_keys:
            active = load_active_settings()
            return templates.TemplateResponse(
                request=request,
                name="settings.html",
                context=_build_settings_context(
                    active,
                    error=f"Setting '{key}' is metadata-only and cannot be saved through single-key routes",
                ),
                status_code=422,
            )
        if canonical_key in hidden_deprecated_keys:
            active = load_active_settings()
            return templates.TemplateResponse(
                request=request,
                name="settings.html",
                context=_build_settings_context(
                    active,
                    error=f"Setting '{key}' is hidden_deprecated and cannot be saved through settings routes",
                ),
                status_code=422,
            )
        try:
            coerced = _coerce_and_validate_single_setting(canonical_key, value)
        except HTTPException as exc:
            active = load_active_settings()
            return templates.TemplateResponse(
                request=request,
                name="settings.html",
                context=_build_settings_context(active, error=str(exc.detail)),
                status_code=422,
            )
        try:
            save_setting(canonical_key, coerced, updated_by="admin")
        except RuntimeError as exc:
            active = load_active_settings()
            return templates.TemplateResponse(
                request=request,
                name="settings.html",
                context=_build_settings_context(active, error=f"Save failed: {exc}"),
                status_code=422,
            )
        return RedirectResponse("/admin/settings", status_code=303)

    @app.post("/admin/settings/group/{group_name}", response_class=HTMLResponse)
    async def admin_settings_update_group(
        request: Request, group_name: str
    ) -> HTMLResponse:
        from uuid import uuid4
        from fastapi.responses import RedirectResponse

        # Resolve group across both namespaces (ranking + cv)
        target_registry: dict[str, list[str]] | None = None
        for registry in ALL_GROUP_REGISTRIES.values():
            if group_name in registry:
                target_registry = registry
                break
        if target_registry is None:
            raise HTTPException(status_code=404, detail=f"Unknown group: {group_name!r}")

        keys = [key for key in target_registry[group_name] if key not in hidden_deprecated_keys]
        form = await request.form()
        active = load_active_settings()
        hidden_submitted = sorted(
            key for key in hidden_deprecated_keys if key in form
        )

        # Coerce all keys in the group
        coerced: dict = {}
        coerce_errors: list[str] = []
        for key in keys:
            if key in metadata_only_keys and key not in form:
                raw = active.get(key, schema_by_key[key]["default"])
            else:
                raw = _settings_form_value(form, key)
            try:
                coerced[key] = coerce_value(key, raw)
            except (KeyError, ValueError) as exc:
                coerce_errors.append(str(exc))

        def _error_response(msg: str) -> HTMLResponse:
            return templates.TemplateResponse(
                request=request,
                name="settings.html",
                context=_build_settings_context(
                    active,
                    group_error={group_name: msg},
                    group_draft={group_name: {key: _settings_form_value(form, key) for key in keys}},
                    active_group_name=group_name,
                ),
                status_code=422,
            )

        if hidden_submitted:
            return _error_response(
                "Hidden deprecated settings are not writable via settings routes: "
                + ", ".join(hidden_submitted)
            )

        if coerce_errors:
            return _error_response("; ".join(coerce_errors))

        # Validate full group as one coherent payload — no write occurs on failure
        try:
            validate_settings(coerced)
        except ValidationError as exc:
            return _error_response(str(exc))

        # Generate shared audit identity for this grouped save
        update_id = str(uuid4())
        updated_by = f"admin:grp:{update_id}"

        # Write — surface BQ failures to the user
        try:
            save_settings_group(
                _filter_canonical_settings_payload(coerced),
                updated_by=updated_by,
            )
        except RuntimeError as exc:
            return _error_response(f"Save failed: {exc}")

        return RedirectResponse("/admin/settings", status_code=303)

    @app.post("/admin/settings/section/{section_name}", response_class=HTMLResponse)
    async def admin_settings_section_save(
        request: Request, section_name: str
    ) -> HTMLResponse:
        """Section-level save for retrieval, timing, and global-job-filters.

        Each key is validated independently (no cross-key constraints within a section).
        A 422 is returned if any value fails validation, with section_errors populated
        so the template can highlight offending fields.
        """
        from uuid import uuid4
        from fastapi.responses import RedirectResponse as _Redirect

        if section_name not in all_settings_sections:
            raise HTTPException(status_code=404, detail=f"Unknown section: {section_name!r}")

        keys = [key for key in all_settings_sections[section_name] if key not in hidden_deprecated_keys]
        if section_name == "timing":
            # Runtime throughput compatibility aliases are read-only display surfaces.
            # Section-save accepts canonical stage_runtime keys only.
            keys = [key for key in keys if key not in compatibility_runtime_alias_keys]
        form = await request.form()
        active = load_active_settings()
        hidden_submitted = sorted(
            key for key in hidden_deprecated_keys if key in form
        )

        coerced: dict = {}
        section_errors: dict[str, str] = {}

        for key in keys:
            if key not in form:
                raw = active.get(key, schema_by_key[key]["default"])
            else:
                raw = _settings_form_value(form, key)
            try:
                coerced[key] = _coerce_and_validate_single_setting(canonical_settings_key(key), raw)
            except HTTPException as exc:
                section_errors[key] = str(exc.detail)

        # Run cross-key validation across all coerced values in this section
        if not section_errors:
            try:
                validate_settings(coerced)
            except ValidationError as exc:
                section_errors[keys[0]] = str(exc)

        def _section_error_response(errors: dict[str, str]) -> HTMLResponse:
            return templates.TemplateResponse(
                request=request,
                name="settings.html",
                context=_build_settings_context(
                    active,
                    section_errors=errors,
                    section_draft={key: _settings_form_value(form, key) for key in keys},
                    active_section_name=section_name,
                ),
                status_code=422,
            )

        if hidden_submitted:
            first_key = keys[0] if keys else section_name
            return _section_error_response(
                {
                    first_key: "Hidden deprecated settings are not writable via settings routes: "
                    + ", ".join(hidden_submitted)
                }
            )

        if section_errors:
            return _section_error_response(section_errors)

        update_id = str(uuid4())
        updated_by = f"admin:section:{update_id}"
        try:
            save_settings_group(
                _filter_canonical_settings_payload(coerced),
                updated_by=updated_by,
            )
        except RuntimeError as exc:
            return _section_error_response({keys[0]: f"Save failed: {exc}"})

        return _Redirect("/admin/settings", status_code=303)

    def admin_optimization(request: Request) -> HTMLResponse:
        context = _optimization_page_context(
            _resolve_run_store(),
            notice_code=request.query_params.get("notice"),
        )
        return templates.TemplateResponse(
            request=request,
            name="optimization.html",
            context=context,
        )

    async def admin_optimization_candidate(request: Request) -> RedirectResponse:
        form = await request.form()
        domain_id = str(form.get("domain_id") or "").strip()
        if domain_id != _OPTIMIZATION_DOMAIN_ID:
            return _optimization_redirect("invalid_domain")
        store = _resolve_run_store()
        active_settings = load_active_settings()
        if active_settings.get("preference_optimization.ranking_mode") != "personalized":
            return _optimization_redirect("personalized_ranking_required")
        try:
            result = create_ranking_policy_candidate(
                store.load_inverse_optimization_request(domain_id),
                store=store,
                config=load_config(),
                ranking_mode=str(
                    active_settings["preference_optimization.ranking_mode"]
                ),
                personalization_strength=float(
                    active_settings[
                        "preference_optimization.personalization_strength"
                    ]
                ),
                settings_revision=settings_revision(active_settings),
                expected_evidence_head_fingerprint=str(
                    form.get("evidence_head_fingerprint") or ""
                ),
                expected_parent_ref=str(form.get("expected_parent_ref") or ""),
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return _optimization_redirect(_optimization_error_notice(exc))
        error_code = str(result.get("error_code") or "")
        notice_code = (
            error_code
            if error_code in _OPTIMIZATION_STALE_NOTICE_CODES
            else str(result.get("status") or error_code)
        )
        return _optimization_redirect(notice_code)

    async def admin_optimization_activate(
        request: Request,
        snapshot_id: str,
    ) -> RedirectResponse:
        form = await request.form()
        actor = str(form.get("actor") or "").strip()
        if not actor:
            return _optimization_redirect("actor_required")
        store = _resolve_run_store()
        lifecycle = store.inspect_ranking_policy_lifecycle(
            _OPTIMIZATION_DOMAIN_ID,
            limit=_OPTIMIZATION_HISTORY_LIMIT,
        )
        snapshot = next(
            (
                row
                for row in lifecycle["snapshots"]
                if row.get("policy_snapshot_id") == snapshot_id
            ),
            None,
        )
        if snapshot is None:
            return _optimization_redirect("snapshot_not_found")
        try:
            store.activate_ranking_policy_candidate(
                snapshot_id,
                expected_parent_ref=str(form.get("expected_parent_ref") or ""),
                evidence_head_fingerprint=str(
                    form.get("evidence_head_fingerprint") or ""
                ),
                acted_by=actor,
                **current_activation_provenance(snapshot, load_config()),
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return _optimization_redirect(_optimization_error_notice(exc))
        return _optimization_redirect("activation_completed")

    async def admin_optimization_reject(
        request: Request,
        snapshot_id: str,
    ) -> RedirectResponse:
        form = await request.form()
        actor = str(form.get("actor") or "").strip()
        reason = str(form.get("reason") or "").strip()
        if not actor:
            return _optimization_redirect("actor_required")
        if not reason or len(reason) > 200:
            return _optimization_redirect("reason_required")
        store = _resolve_run_store()
        context = _optimization_page_context(store)
        candidate = next(
            (
                row
                for row in context["history"]["snapshots"]
                if row.get("policy_snapshot_id") == snapshot_id
            ),
            None,
        )
        if candidate is None:
            return _optimization_redirect("snapshot_not_found")
        if str(form.get("expected_parent_ref") or "") != context["current_parent_ref"]:
            return _optimization_redirect("candidate_parent_changed")
        if (
            str(form.get("evidence_head_fingerprint") or "")
            != context["evidence"]["evidence_head_fingerprint"]
        ):
            return _optimization_redirect("stale_evidence")
        try:
            store.reject_ranking_policy_candidate(
                snapshot_id,
                acted_by=actor,
                reason=reason,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return _optimization_redirect(_optimization_error_notice(exc))
        return _optimization_redirect("rejection_completed")

    async def admin_optimization_rollback(request: Request) -> RedirectResponse:
        form = await request.form()
        actor = str(form.get("actor") or "").strip()
        if not actor:
            return _optimization_redirect("actor_required")
        if str(form.get("confirm") or "") != "on":
            return _optimization_redirect("confirmation_required")
        expected_active = str(form.get("expected_active") or "").strip()
        target = str(form.get("target") or "").strip()
        context = _optimization_page_context(_resolve_run_store())
        allowed_targets = {
            "zero_residual",
            *(str(row["policy_snapshot_id"]) for row in context["rollback_targets"]),
        }
        if target not in allowed_targets:
            return _optimization_redirect("invalid_target")
        try:
            _resolve_run_store().rollback_ranking_policy(
                _OPTIMIZATION_DOMAIN_ID,
                expected_active=expected_active,
                target=target,
                acted_by=actor,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return _optimization_redirect(_optimization_error_notice(exc))
        return _optimization_redirect("rollback_completed")

    def admin_optimization_detail(
        request: Request,
        preference_optimization_run_id: str,
    ) -> HTMLResponse:
        context = _optimization_detail_context(
            _resolve_run_store(),
            preference_optimization_run_id,
            notice_code=request.query_params.get("notice"),
        )
        return templates.TemplateResponse(
            request=request,
            name="optimization.html",
            context=context,
        )

    async def admin_optimization_ranking_mode(request: Request) -> RedirectResponse:
        form = await request.form()
        ranking_mode = str(form.get("ranking_mode") or "").strip().lower()
        if ranking_mode not in {"baseline", "personalized"}:
            return _optimization_redirect("invalid_ranking_mode")
        try:
            mutate_settings_atomically(
                changes={"preference_optimization.ranking_mode": ranking_mode},
                updated_by="local_workspace",
                expected_revision=str(form.get("settings_revision") or ""),
            )
        except SettingsRevisionConflict:
            return _optimization_redirect("settings_revision_conflict")
        except (RuntimeError, ValidationError, ValueError):
            return _optimization_redirect("operation_failed")
        return _optimization_redirect("ranking_mode_saved")

    async def admin_optimization_personalization_strength(
        request: Request,
    ) -> RedirectResponse:
        form = await request.form()
        active_settings = load_active_settings()
        if active_settings.get("preference_optimization.ranking_mode") != "personalized":
            return _optimization_redirect("personalized_ranking_required")
        lifecycle = _resolve_run_store().inspect_ranking_policy_lifecycle(
            _OPTIMIZATION_DOMAIN_ID,
            limit=_OPTIMIZATION_HISTORY_LIMIT,
        )
        if lifecycle.get("active_snapshot") or any(
            row.get("status") == "active" for row in lifecycle.get("snapshots", [])
        ):
            return _optimization_redirect("active_policy_must_be_inactivated")
        try:
            strength = _coerce_and_validate_single_setting(
                "preference_optimization.personalization_strength",
                form.get("value"),
            )
            mutate_settings_atomically(
                changes={
                    "preference_optimization.personalization_strength": strength
                },
                updated_by="local_workspace",
                expected_revision=str(form.get("settings_revision") or ""),
            )
        except SettingsRevisionConflict:
            return _optimization_redirect("settings_revision_conflict")
        except (HTTPException, RuntimeError, ValidationError, ValueError):
            return _optimization_redirect("invalid_personalization_strength")
        return _optimization_redirect("personalization_strength_saved")

    async def admin_optimization_run_activate(
        request: Request,
        preference_optimization_run_id: str,
    ) -> RedirectResponse:
        form = await request.form()
        active_settings = load_active_settings()
        if active_settings.get("preference_optimization.ranking_mode") != "personalized":
            return _optimization_redirect(
                "personalized_ranking_required", preference_optimization_run_id
            )
        store = _resolve_run_store()
        try:
            optimization_run = store.get_preference_optimization_run(
                preference_optimization_run_id
            )
            store.activate_preference_optimization_run(
                preference_optimization_run_id,
                expected_parent_ref=str(form.get("expected_parent_ref") or ""),
                evidence_head_fingerprint=str(
                    form.get("evidence_head_fingerprint") or ""
                ),
                **current_activation_provenance(
                    {"domain_id": optimization_run["domain_id"]},
                    load_config(),
                    personalization_strength=float(
                        active_settings[
                            "preference_optimization.personalization_strength"
                        ]
                    ),
                ),
            )
        except KeyError:
            return _optimization_redirect(
                "optimization_run_not_found", preference_optimization_run_id
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            return _optimization_redirect(
                _optimization_error_notice(exc), preference_optimization_run_id
            )
        return _optimization_redirect(
            "activation_completed", preference_optimization_run_id
        )

    async def admin_optimization_run_inactivate(
        request: Request,
        preference_optimization_run_id: str,
    ) -> RedirectResponse:
        form = await request.form()
        active_settings = load_active_settings()
        if active_settings.get("preference_optimization.ranking_mode") != "personalized":
            return _optimization_redirect(
                "personalized_ranking_required", preference_optimization_run_id
            )
        if str(form.get("confirm") or "") != "on":
            return _optimization_redirect(
                "inactivation_confirmation_required",
                preference_optimization_run_id,
            )
        try:
            _resolve_run_store().inactivate_preference_optimization_run(
                preference_optimization_run_id,
                expected_active_snapshot_id=str(
                    form.get("expected_active_snapshot_id") or ""
                ),
            )
        except KeyError:
            return _optimization_redirect(
                "optimization_run_not_found", preference_optimization_run_id
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            return _optimization_redirect(
                _optimization_error_notice(exc), preference_optimization_run_id
            )
        return _optimization_redirect(
            "inactivation_completed", preference_optimization_run_id
        )

    async def admin_optimization_run_remove(
        preference_optimization_run_id: str,
    ) -> RedirectResponse:
        active_settings = load_active_settings()
        if active_settings.get("preference_optimization.ranking_mode") != "personalized":
            return _optimization_redirect(
                "personalized_ranking_required", preference_optimization_run_id
            )
        try:
            _resolve_run_store().hide_preference_optimization_run(
                preference_optimization_run_id
            )
        except KeyError:
            return _optimization_redirect(
                "optimization_run_not_found", preference_optimization_run_id
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            return _optimization_redirect(
                _optimization_error_notice(exc), preference_optimization_run_id
            )
        return _optimization_redirect("optimization_run_removed")

    if local_mode:
        app.get("/admin/optimization", response_class=HTMLResponse)(admin_optimization)
        app.post("/admin/optimization/candidate")(admin_optimization_candidate)
        app.get(
            "/admin/optimization/runs/{preference_optimization_run_id}",
            response_class=HTMLResponse,
        )(admin_optimization_detail)
        app.post("/admin/optimization/ranking-mode")(
            admin_optimization_ranking_mode
        )
        app.post("/admin/optimization/personalization-strength")(
            admin_optimization_personalization_strength
        )
        app.post(
            "/admin/optimization/runs/{preference_optimization_run_id}/activate"
        )(admin_optimization_run_activate)
        app.post(
            "/admin/optimization/runs/{preference_optimization_run_id}/inactivate"
        )(admin_optimization_run_inactivate)
        app.post(
            "/admin/optimization/runs/{preference_optimization_run_id}/remove"
        )(admin_optimization_run_remove)
        app.post("/admin/optimization/candidates/{snapshot_id}/activate")(
            admin_optimization_activate
        )
        app.post("/admin/optimization/candidates/{snapshot_id}/reject")(
            admin_optimization_reject
        )
        app.post("/admin/optimization/rollback")(admin_optimization_rollback)

    @app.get("/admin/scans", response_class=HTMLResponse)
    def admin_scans(request: Request) -> HTMLResponse:
        lifecycle = str(request.query_params.get("lifecycle") or "active").strip().lower()
        if lifecycle not in {"active", "archived"}:
            lifecycle = "active"
        try:
            page = int(request.query_params.get("page") or 1)
            page_size = int(request.query_params.get("page_size") or 20)
        except ValueError:
            page, page_size = 1, 20
        page, page_size = _validated_page(page, page_size)
        load_error: str | None = None
        try:
            result = _scan_store_call(
                lambda: request.app.state.run_store.query_scans(
                    lifecycle=lifecycle,
                    execution_status=None,
                    usable_for_run=None,
                    search="",
                    page=page,
                    page_size=page_size,
                )
            )
        except RuntimeError:
            result = {"items": [], "total": 0}
            load_error = "Scans could not be loaded. Current page was preserved."
        total_items = int(result.get("total") or 0)
        total_pages = max(1, (total_items + page_size - 1) // page_size)
        page = min(page, total_pages)
        opposite_lifecycle = "archived" if lifecycle == "active" else "active"
        try:
            opposite_total = int(
                _scan_store_call(
                    lambda: request.app.state.run_store.query_scans(
                        lifecycle=opposite_lifecycle,
                        execution_status=None,
                        usable_for_run=None,
                        search="",
                        page=1,
                        page_size=10,
                    )
                ).get("total")
                or 0
            )
        except RuntimeError:
            opposite_total = 0
        active_count = total_items if lifecycle == "active" else opposite_total
        archived_count = total_items if lifecycle == "archived" else opposite_total
        scans = []
        for raw_scan in result.get("items") or []:
            scan = dict(raw_scan)
            scan["created_at_display"] = _format_compact_utc_timestamp(scan.get("created_at")) or "—"
            scan["duration_display"] = _format_scan_duration(scan)
            scans.append(scan)
        selected_scans: dict[str, dict[str, Any]] = {}
        raw_selected_scans = str(request.query_params.get("selected_scans") or "").strip()
        if raw_selected_scans:
            try:
                parsed_selected_scans = _json.loads(raw_selected_scans)
            except _json.JSONDecodeError:
                parsed_selected_scans = {}
            if isinstance(parsed_selected_scans, dict):
                selected_scans = {
                    str(scan_id): dict(selection)
                    for scan_id, selection in parsed_selected_scans.items()
                    if isinstance(selection, dict)
                }
        query = {"lifecycle": lifecycle, "page_size": page_size}
        if selected_scans:
            query["selected_scans"] = _json.dumps(selected_scans, separators=(",", ":"))
        return templates.TemplateResponse(
            request=request,
            name="scans_list.html",
            context={
                "scans": scans,
                "lifecycle": lifecycle,
                "active_count": active_count,
                "archived_count": archived_count,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
                "total_items": total_items,
                "page_query": urlencode(query),
                "current_url": "/admin/scans?" + urlencode({**query, "page": page}),
                "selected_scans": selected_scans,
                "load_error": load_error,
            },
        )

    @app.get("/admin/scans/{scan_id}", response_class=HTMLResponse)
    def admin_scan_detail(request: Request, scan_id: str) -> HTMLResponse:
        scan = _scan_store_call(lambda: request.app.state.run_store.get_scan_detail(scan_id))
        if scan is None:
            raise HTTPException(status_code=404, detail="Scan not found")
        scan = dict(scan)
        for timestamp_name in ("created_at", "started_at", "finished_at"):
            scan[f"{timestamp_name}_display"] = (
                _format_compact_utc_timestamp(scan.get(timestamp_name)) or "—"
            )
        raw_return = str(request.query_params.get("return_to") or "")
        parsed_return = urlparse(raw_return)
        back_url = (
            raw_return
            if not parsed_return.scheme and not parsed_return.netloc and parsed_return.path == "/admin/scans"
            else "/admin/scans"
        )
        try:
            output_page = max(1, int(request.query_params.get("output_page") or 1))
            output_page_size = int(request.query_params.get("output_page_size") or 10)
        except ValueError:
            output_page, output_page_size = 1, 10
        output_page, output_page_size = _validated_page(output_page, output_page_size)
        jobs: list[dict[str, Any]] = []
        output_total = int(scan.get("output_record_count") or 0)
        output_json: str | None = None
        if bool(dict(scan.get("capabilities") or {}).get("download")) and bool(scan.get("output_integrity_valid", True)):
            jobs_result = _scan_store_call(
                lambda: request.app.state.run_store.query_scan_jobs(
                    scan_id, page=output_page, page_size=output_page_size
                )
            )
            jobs = list(jobs_result.get("items") or [])
            output_total = int(jobs_result.get("total") or output_total)
            output = _scan_store_call(lambda: request.app.state.run_store.get_scan_output(scan_id))
            output_json = str(output["output_json"]) if output else None
        raw_console = _scan_store_call(
            lambda: request.app.state.run_store.get_process_events("scan", scan_id, limit=200)
        )
        events: list[dict[str, Any]] = []
        for raw_event in list(raw_console.get("events") or []):
            event = dict(raw_event)
            recorded_at = event.get("recorded_at")
            if isinstance(recorded_at, str):
                event["recorded_at"] = datetime.datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
            event["recorded_at_display"] = (
                _format_compact_utc_timestamp(event.get("recorded_at")) or "—"
            )
            event.setdefault("schema_version", "process_event_v1")
            event.setdefault("event_fingerprint", event.get("event_id", ""))
            event.setdefault("payload_json", None)
            event.setdefault("diagnostic_refs_json", None)
            event.setdefault("trace_context_json", None)
            events.append(event)
        process_console = {**raw_console, "events": events}
        output_total_pages = max(1, (output_total + output_page_size - 1) // output_page_size)
        return templates.TemplateResponse(
            request=request,
            name="scan_detail.html",
            context={
                "scan": scan,
                "back_url": back_url,
                "process_type": "scan",
                "process_id": scan_id,
                "process_console": process_console,
                "process_console_title": "Console Log",
                "process_console_description": "Scan lifecycle events.",
                "process_console_simple": True,
                "process_console_toolbar_text": "Portal retrieval, normalization, and output lifecycle events.",
                "process_console_clear_label": "Clear",
                "process_console_download_url": f"/scans/{scan_id}/events?limit=500",
                "process_console_download_label": "Download",
                "process_console_empty_message": "No Scan events in current view.",
                "jobs": jobs,
                "output_json": output_json,
                "output_page": output_page,
                "output_page_size": output_page_size,
                "output_total": output_total,
                "output_total_pages": output_total_pages,
            },
        )

    @app.get("/admin/runs", response_class=HTMLResponse)
    def admin_runs(request: Request) -> HTMLResponse:
        view = request.query_params.get("view", "active")
        if view not in {"active", "archived"}:
            view = "active"
        try:
            page = int(request.query_params.get("page") or 1)
            page_size = int(request.query_params.get("page_size") or 20)
        except ValueError:
            page, page_size = 1, 20
        page, page_size = _validated_page(page, page_size)
        max_runtime_minutes = _run_max_runtime_minutes()

        def project_runs(items: list[PipelineRun]) -> list[PipelineRun]:
            projected = [_reconcile_orphaned_run(run) for run in items]
            projected = [_attach_jobs_path_display(run) for run in projected]
            return [
                _enforce_run_timeout_guard(run, max_runtime_minutes=max_runtime_minutes)
                for run in projected
            ]

        active_runs = [
            run
            for run in project_runs(list_runs(client=client, include_archived=False))
            if run.archived_at is None
        ]
        archived_runs = [
            run
            for run in project_runs(list_runs(client=client, archived_only=True))
            if run.archived_at is not None
        ]
        runs = archived_runs if view == "archived" else active_runs
        active_count = len(active_runs)
        archived_count = len(archived_runs)
        total_items = len(runs)
        total_pages = max(1, (total_items + page_size - 1) // page_size)
        page = min(page, total_pages)
        runs = runs[(page - 1) * page_size : page * page_size]
        run_status_projection_by_id = {run.run_id: run_status_projection(run) for run in runs}
        run_created_display = {
            run.run_id: _format_compact_utc_timestamp(run.created_at) or "—" for run in runs
        }
        run_duration_display = {
            run.run_id: _format_elapsed_duration(run.started_at, run.finished_at)
            for run in runs
        }
        query = {"view": view, "page_size": page_size}
        current_url = "/admin/runs?" + urlencode({**query, "page": page})
        return templates.TemplateResponse(
            request=request, name="runs_list.html",
            context={
                "runs": runs,
                "view": view,
                "active_count": active_count,
                "archived_count": archived_count,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
                "total_items": total_items,
                "page_query": urlencode(query),
                "current_url": current_url,
                "run_status_projection": run_status_projection_by_id,
                "run_created_display": run_created_display,
                "run_duration_display": run_duration_display,
                "job_source_providers": list_provider_options(),
            }
        )

    @app.get("/admin/candidate-profiles", response_class=HTMLResponse)
    def admin_candidate_profiles(request: Request) -> HTMLResponse:
        view = request.query_params.get("view", "active")
        if view not in {"active", "archived"}:
            view = "active"
        status = str(request.query_params.get("status") or "").strip().lower()
        if status not in {"", "succeeded", "failed"}:
            status = ""
        search = str(request.query_params.get("search") or "").strip()
        try:
            page = max(1, int(request.query_params.get("page") or 1))
        except ValueError:
            page = 1
        result = _resolve_run_store().query_candidate_profiles(
            view=view,
            status=status or None,
            search=search,
            page=page,
            page_size=20,
            sort="created_desc",
        )
        total_items = int(result.get("total") or 0)
        total_pages = max(1, (total_items + 19) // 20)
        page = min(page, total_pages)
        profiles = []
        for raw_profile in result.get("items") or []:
            profile = dict(raw_profile)
            profile["created_at_display"] = (
                _format_compact_utc_timestamp(profile.get("created_at")) or "—"
            )
            profiles.append(profile)
        query = {"view": view, "page": page}
        if status:
            query["status"] = status
        if search:
            query["search"] = search
        try:
            attempts_result = _resolve_run_store().query_candidate_profile_creation_attempts(
                search=search,
                page=1,
                page_size=20,
            )
        except RuntimeError as exc:
            if str(exc) != "candidate_profile_backend_unavailable":
                raise
            attempts_result = {"items": [], "total": 0}
        return templates.TemplateResponse(
            request=request,
            name="candidate_profiles.html",
            context={
                "profiles": profiles,
                "attempts": [
                    attempt
                    for attempt in list(attempts_result.get("items") or [])
                    if attempt.get("creation_status") != "succeeded"
                ],
                "view": view,
                "status": status,
                "search": search,
                "page": page,
                "total_pages": total_pages,
                "active_count": int(result.get("active_count") or 0),
                "archived_count": int(result.get("archived_count") or 0),
                "current_url": "/admin/candidate-profiles?" + urlencode(query),
            },
        )

    @app.get("/admin/candidate-profiles/create", response_class=HTMLResponse)
    def admin_candidate_profile_create(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="candidate_profile_creation.html",
            context={
                "stage": "upload",
                "field_schema": candidate_profile_field_schema(),
            },
        )

    def _candidate_profile_review_page(
        request: Request,
        attempt_id: str,
        stage: str,
    ) -> HTMLResponse:
        attempt = _candidate_profile_call(
            lambda: _resolve_run_store().get_candidate_profile_creation_attempt(attempt_id)
        )
        if attempt is None:
            raise HTTPException(status_code=404, detail="Candidate Profile attempt not found")
        review = _candidate_profile_call(
            lambda: _resolve_run_store().get_candidate_profile_review(attempt_id, stage)
        )
        if review is None:
            raise HTTPException(status_code=404, detail="Candidate Profile review not found")
        field_schema = candidate_profile_field_schema()
        baseline_review = (
            _candidate_profile_call(
                lambda: _resolve_run_store().get_candidate_profile_review(attempt_id, "baseline")
            )
            if stage == "derived"
            else None
        )
        return templates.TemplateResponse(
            request=request,
            name="candidate_profile_creation.html",
            context={
                "stage": stage,
                "attempt": attempt,
                "review": review,
                "baseline_document": dict((baseline_review or {}).get("document") or {}),
                "field_schema": field_schema,
                "sections": [
                    section
                    for section in field_schema["sections"]
                    if section["stage"] == stage
                ],
            },
        )

    @app.get(
        "/admin/candidate-profiles/create/{attempt_id}/baseline",
        response_class=HTMLResponse,
    )
    def admin_candidate_profile_baseline(request: Request, attempt_id: str) -> HTMLResponse:
        return _candidate_profile_review_page(request, attempt_id, "baseline")

    @app.get(
        "/admin/candidate-profiles/create/{attempt_id}/derived",
        response_class=HTMLResponse,
    )
    def admin_candidate_profile_derived(request: Request, attempt_id: str) -> HTMLResponse:
        return _candidate_profile_review_page(request, attempt_id, "derived")

    @app.get(
        "/admin/candidate-profiles/create/{attempt_id}/confirm",
        response_class=HTMLResponse,
    )
    def admin_candidate_profile_confirmation(
        request: Request,
        attempt_id: str,
    ) -> HTMLResponse:
        confirmation = _candidate_profile_call(
            lambda: _resolve_run_store().get_candidate_profile_confirmation(attempt_id)
        )
        if confirmation is None:
            raise HTTPException(status_code=404, detail="Candidate Profile confirmation not found")
        attempt = _candidate_profile_call(
            lambda: _resolve_run_store().get_candidate_profile_creation_attempt(attempt_id)
        )
        if attempt is None:
            raise HTTPException(status_code=404, detail="Candidate Profile creation attempt not found")
        filename = str((attempt.get("source_document") or {}).get("original_filename") or "")
        attempt["source_format"] = Path(filename).suffix.lstrip(".").upper() or "—"
        return templates.TemplateResponse(
            request=request,
            name="candidate_profile_creation.html",
            context={
                "stage": "confirm",
                "confirmation": confirmation,
                "attempt": attempt,
                "field_schema": candidate_profile_field_schema(),
            },
        )

    @app.get("/admin/candidate-profiles/{profile_id}", response_class=HTMLResponse)
    def admin_candidate_profile_detail(
        request: Request,
        profile_id: str,
    ) -> HTMLResponse:
        profile = _resolve_run_store().get_candidate_profile_detail(profile_id)
        if profile is None:
            raise HTTPException(status_code=404, detail="Candidate Profile not found")
        raw_return = str(request.query_params.get("return_to") or "")
        parsed_return = urlparse(raw_return)
        back_url = (
            raw_return
            if not parsed_return.scheme
            and not parsed_return.netloc
            and parsed_return.path == "/admin/candidate-profiles"
            else "/admin/candidate-profiles"
        )
        related_runs = _resolve_run_store().query_candidate_profile_runs(profile_id).get("items", [])
        profile["created_at_display"] = _format_compact_utc_timestamp(profile.get("created_at")) or "—"
        return templates.TemplateResponse(
            request=request,
            name="candidate_profile_detail.html",
            context={
                "profile": profile,
                "canonical": dict((profile.get("profile") or {}).get("canonical") or profile.get("overview") or {}),
                "field_schema": candidate_profile_field_schema(),
                "related_runs": related_runs,
                "back_url": back_url,
            },
        )

    @app.get("/admin/synonyms", response_class=HTMLResponse)
    def admin_synonyms(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request=request, name="synonyms.html", context={})
    @app.post("/admin/runs/{run_id}/stop")
    def admin_stop_run(run_id: str) -> dict:
        """Stop a cancellable run. Returns JSON for fetch() callers."""
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not can_cancel_run(run):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot stop run with status '{run.status.value}'",
            )
        now = datetime.datetime.now(datetime.timezone.utc)
        event_id = str(uuid.uuid4())
        cancelled_in_queue = False
        if run.status == RunStatus.QUEUED and run.queue_job_id:
            cancelled_in_queue = cancel_queued_run(run.queue_job_id, redis_url=redis_url)
        target_status = cancel_request_target_status(run, cancelled_in_queue=cancelled_in_queue)
        if target_status == RunStatus.CANCELLED and run.status == RunStatus.AWAITING_CONTINUE:
            update_run_status(
                run_id,
                RunStatus.CANCELLED,
                client=client,
                finished_at=now,
            )
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=event_id,
                    stage="run_cancelled",
                    level="warning",
                    message="Run cancelled while awaiting manual continuation",
                    created_at=now,
                ),
                client=client,
            )
            return {"status": "cancelled", "run_id": run_id}
        if target_status == RunStatus.CANCELLED:
            request_run_cancel(run_id, "admin", target_status.value, client=client)
            append_event(
                RunEvent(
                    run_id=run_id, event_id=event_id, stage="cancel_requested",
                    level="warning", message="Stop requested — cancelled from queue",
                    created_at=now,
                ),
                client=client,
            )
            append_event(
                RunEvent(
                    run_id=run_id, event_id=str(uuid.uuid4()), stage="run_cancelled",
                    level="warning", message="Run cancelled before pipeline execution",
                    created_at=now,
                ),
                client=client,
            )
            return {"status": "cancelled", "run_id": run_id}
        request_run_cancel(run_id, "admin", target_status.value, client=client)
        append_event(
            RunEvent(
                run_id=run_id, event_id=event_id, stage="cancel_requested",
                level="warning", message="Stop requested — run will be cancelled at next checkpoint",
                created_at=now,
            ),
            client=client,
        )
        return {"status": "cancelling", "run_id": run_id}

    def _reserve_admin_bulk_run_action(
        action: str,
        idempotency_key: str,
        payload: BulkRunActionRequest,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        try:
            reservation = _resolve_run_store().reserve_idempotent_action(
                "admin.runs.bulk",
                idempotency_key,
                _request_fingerprint({"action": action, "run_ids": payload.run_ids}),
            )
        except ValueError as exc:
            if str(exc) == "idempotency_conflict":
                raise ApiError(
                    409,
                    "idempotency_conflict",
                    "Idempotency-Key was already used for a different request.",
                    action="Use a new Idempotency-Key.",
                ) from exc
            raise
        if reservation.get("replayed"):
            response = reservation.get("response")
            if not isinstance(response, dict):
                raise ApiError(
                    409,
                    "idempotency_incomplete",
                    "A previous bulk lifecycle request did not finish recording its result.",
                    retryable=True,
                    action="Refresh Runs and retry with a new Idempotency-Key.",
                )
            return reservation, response
        return reservation, None

    @app.post("/admin/runs/bulk/cancel")
    def admin_bulk_cancel_runs(
        payload: BulkRunActionRequest,
        idempotency_key: str = Depends(_required_idempotency_header),
    ) -> dict[str, Any]:
        reservation, replay = _reserve_admin_bulk_run_action("cancel", idempotency_key, payload)
        if replay is not None:
            return replay
        processed_run_ids: list[str] = []
        skipped_items: list[dict[str, str]] = []
        for run_id in payload.run_ids:
            run = get_run(run_id, client=client)
            if run is None:
                skipped_items.append({"run_id": run_id, "reason": "not_found"})
                continue
            if not can_cancel_run(run):
                skipped_items.append({"run_id": run_id, "reason": "not_cancellable"})
                continue

            if run.status == RunStatus.AWAITING_CONTINUE:
                update_run_status(
                    run_id,
                    RunStatus.CANCELLED,
                    client=client,
                    finished_at=datetime.datetime.now(datetime.timezone.utc),
                )
                append_event(
                    RunEvent(
                        run_id=run_id,
                        event_id=str(uuid.uuid4()),
                        stage="run_cancelled",
                        level="warning",
                        message="Run cancelled while awaiting manual continuation",
                        created_at=datetime.datetime.now(datetime.timezone.utc),
                    ),
                    client=client,
                )
                processed_run_ids.append(run_id)
                continue

            target_status = RunStatus.CANCELLING.value
            if run.status == RunStatus.QUEUED:
                cancelled_in_queue = False
                if run.queue_job_id:
                    cancelled_in_queue = cancel_queued_run(run.queue_job_id, redis_url=redis_url)
                target_status = cancel_request_target_status(run, cancelled_in_queue=cancelled_in_queue).value

            request_run_cancel(run_id, "admin", target_status, client=client)
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="cancel_requested",
                    level="warning",
                    message=(
                        "Bulk cancel requested — run cancelled from queue"
                        if target_status == RunStatus.CANCELLED.value
                        else "Bulk cancel requested — run will be cancelled at next checkpoint"
                    ),
                    created_at=datetime.datetime.now(datetime.timezone.utc),
                ),
                client=client,
            )
            processed_run_ids.append(run_id)

        response = {
            "action": "cancel",
            "requested": len(payload.run_ids),
            "processed": len(processed_run_ids),
            "skipped": len(skipped_items),
            "processed_run_ids": processed_run_ids,
            "skipped_items": skipped_items,
        }
        _resolve_run_store().complete_idempotent_action(str(reservation["action_id"]), response)
        return response

    @app.post("/admin/runs/bulk/archive")
    def admin_bulk_archive_runs(
        payload: BulkRunActionRequest,
        idempotency_key: str = Depends(_required_idempotency_header),
    ) -> dict[str, Any]:
        reservation, replay = _reserve_admin_bulk_run_action("archive", idempotency_key, payload)
        if replay is not None:
            return replay
        processed_run_ids: list[str] = []
        skipped_items: list[dict[str, str]] = []
        for run_id in payload.run_ids:
            run = get_run(run_id, client=client)
            if run is None:
                skipped_items.append({"run_id": run_id, "reason": "not_found"})
                continue
            if not can_archive_run(run):
                skipped_items.append({"run_id": run_id, "reason": "not_archivable"})
                continue

            archive_run(run_id, "admin", client=client)
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="run_archived",
                    level="info",
                    message="Run archived by admin (bulk action)",
                    created_at=datetime.datetime.now(datetime.timezone.utc),
                ),
                client=client,
            )
            processed_run_ids.append(run_id)

        response = {
            "action": "archive",
            "requested": len(payload.run_ids),
            "processed": len(processed_run_ids),
            "skipped": len(skipped_items),
            "processed_run_ids": processed_run_ids,
            "skipped_items": skipped_items,
        }
        _resolve_run_store().complete_idempotent_action(str(reservation["action_id"]), response)
        return response

    @app.post("/admin/runs/bulk/unarchive")
    def admin_bulk_unarchive_runs(
        payload: BulkRunActionRequest,
        idempotency_key: str = Depends(_required_idempotency_header),
    ) -> dict[str, Any]:
        reservation, replay = _reserve_admin_bulk_run_action("unarchive", idempotency_key, payload)
        if replay is not None:
            return replay
        processed_run_ids: list[str] = []
        skipped_items: list[dict[str, str]] = []
        for run_id in payload.run_ids:
            run = get_run(run_id, client=client)
            if run is None:
                skipped_items.append({"run_id": run_id, "reason": "not_found"})
                continue
            if not can_unarchive_run(run):
                skipped_items.append({"run_id": run_id, "reason": "not_unarchivable"})
                continue

            unarchive_run(run_id, client=client)
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="run_unarchived",
                    level="info",
                    message="Run unarchived by admin (bulk action)",
                    created_at=datetime.datetime.now(datetime.timezone.utc),
                ),
                client=client,
            )
            processed_run_ids.append(run_id)

        response = {
            "action": "unarchive",
            "requested": len(payload.run_ids),
            "processed": len(processed_run_ids),
            "skipped": len(skipped_items),
            "processed_run_ids": processed_run_ids,
            "skipped_items": skipped_items,
        }
        _resolve_run_store().complete_idempotent_action(str(reservation["action_id"]), response)
        return response

    @app.post("/admin/runs/{run_id}/continue")
    def admin_continue_run(request: Request, run_id: str) -> dict:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if run.run_mode != "manual_staged":
            raise HTTPException(status_code=409, detail="Only Stage by Stage runs can be continued")
        if run.status in {RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.SUCCEEDED}:
            # Idempotent no-op for already-progressed/completed runs.
            return {"status": run.status.value, "run_id": run.run_id, "replay_mode": "noop"}
        if run.status != RunStatus.AWAITING_CONTINUE:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot continue run with status '{run.status.value}'",
            )
        canonical_next_stage = _canonical_continue_next_stage(run)
        if not canonical_next_stage:
            raise HTTPException(
                status_code=409,
                detail="Run has no canonical next stage to continue",
            )
        replay_mode = _resolve_replay_mode(request)
        effective_config = _load_run_effective_config_snapshot(run)
        checkpoint_replay = _checkpoint_replay_context(run)
        prior_policy_signature = str(checkpoint_replay.get("policy_envelope_signature") or "").strip()
        policy_signature = _policy_envelope_signature(effective_config)
        policy_registry_version = _policy_registry_version_from_config(effective_config)
        replay_source_run_id = str(checkpoint_replay.get("replay_source_run_id") or run.run_id)
        legacy_policy_signature = _legacy_policy_envelope_signature(effective_config)
        accepted_prior_signatures = {policy_signature}
        if resolve_experience_evidence_mode(effective_config) == "full":
            accepted_prior_signatures.add(legacy_policy_signature)
        if replay_mode == "strict" and prior_policy_signature and prior_policy_signature not in accepted_prior_signatures:
            raise HTTPException(
                status_code=409,
                detail="Strict replay rejected: policy envelope drift detected",
            )
        runtime_inputs = dict(effective_config.get("runtime_inputs") or {})
        execution_identity = str(checkpoint_replay.get("execution_identity") or run.run_id).strip()
        continuation_identity = str(
            checkpoint_replay.get("continuation_identity") or execution_identity
        ).strip()
        runtime_inputs["replay_context"] = {
            "replay_mode": replay_mode,
            "replay_source_run_id": replay_source_run_id,
            "policy_registry_version": policy_registry_version,
            "policy_envelope_signature": policy_signature,
            "start_stage": checkpoint_replay.get("start_stage"),
            "stop_after_stage": checkpoint_replay.get("stop_after_stage"),
            "reused_stages": list(checkpoint_replay.get("reused_stages") or []),
            "executed_stages": list(checkpoint_replay.get("executed_stages") or []),
            "checkpoint_sha256": checkpoint_replay.get("checkpoint_sha256"),
            "execution_kind": "interrupted_continuation",
            "execution_identity": execution_identity,
            "continuation_identity": continuation_identity,
            "continuation_of_run_id": run.run_id,
            "artifact_lineage": dict(checkpoint_replay.get("artifact_lineage") or {}),
            "item_outcomes": list(checkpoint_replay.get("item_outcomes") or []),
            "all_items_ineligible": bool(checkpoint_replay.get("all_items_ineligible")),
            "ranking_cv_handoffs_by_identity": dict(
                checkpoint_replay.get("ranking_cv_handoffs_by_identity") or {}
            ),
            "requested_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "requested_by": "admin",
        }
        effective_config["runtime_inputs"] = runtime_inputs
        update_run_effective_settings(
            run_id,
            _json.dumps(effective_config, ensure_ascii=False),
            client=client,
        )
        update_run_status(run.run_id, RunStatus.QUEUED, client=client)
        update_run_checkpoint(
            run.run_id,
            client=client,
            checkpoint_status="queued_for_continue",
            next_stage=canonical_next_stage,
            last_completed_stage=run.last_completed_stage,
            completed_stages=run.completed_stages,
            checkpoint_payload_json=run.checkpoint_payload_json,
        )
        try:
            submission = continue_run_submission(
                run_id=run.run_id,
                jobs_path=run.jobs_path,
                config_path=run.config_path,
                triggered_by="admin",
                redis_url=redis_url,
            )
        except Exception as exc:
            # Keep manual-staged runs recoverable when queue submission fails.
            update_run_status(run.run_id, RunStatus.AWAITING_CONTINUE, client=client)
            update_run_checkpoint(
                run.run_id,
                client=client,
                checkpoint_status=run.checkpoint_status,
                next_stage=canonical_next_stage,
                last_completed_stage=run.last_completed_stage,
                completed_stages=run.completed_stages,
                checkpoint_payload_json=run.checkpoint_payload_json,
            )
            append_event(
                RunEvent(
                    run_id=run.run_id,
                    event_id=str(uuid.uuid4()),
                    stage="manual_continue_enqueue_failed",
                    level="error",
                    message="Manual continue enqueue failed; run restored to awaiting_continue",
                    created_at=datetime.datetime.now(datetime.timezone.utc),
                    payload_json=_json.dumps(
                        {
                            "error": str(exc),
                            "replay_mode": replay_mode,
                            "requested_by": "admin",
                        },
                        ensure_ascii=False,
                    ),
                ),
                client=client,
            )
            raise HTTPException(
                status_code=503,
                detail="Continue enqueue failed; run restored to awaiting_continue. Check queue/redis connectivity and retry.",
            ) from exc
        _persist_run_orchestration_binding(
            run.run_id,
            queue_job_id=submission.queue_job_id,
            orchestration_backend=submission.backend,
            orchestration_run_id=submission.backend_run_id,
            client=client,
        )
        _persist_run_queue_job_id(run.run_id, submission.queue_job_id, client=client)

        append_event(
            RunEvent(
                run_id=run.run_id,
                event_id=str(uuid.uuid4()),
                stage="manual_continue_requested",
                level="info",
                message=f"Manual run queued to continue from {canonical_next_stage} ({replay_mode})",
                created_at=datetime.datetime.now(datetime.timezone.utc),
                payload_json=_json.dumps(
                    {
                        "replay_mode": replay_mode,
                        "replay_source_run_id": replay_source_run_id,
                        "policy_registry_version": policy_registry_version,
                        "policy_envelope_signature": policy_signature,
                    },
                    ensure_ascii=False,
                ),
            ),
            client=client,
        )
        return {"status": "queued", "run_id": run.run_id, "replay_mode": replay_mode}

    @app.post("/admin/runs/{run_id}/retry")
    def admin_retry_run(run_id: str) -> dict[str, Any]:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if run.status == RunStatus.CANCELLED:
            raise HTTPException(status_code=409, detail="Cancelled runs cannot be retried")
        if getattr(run, "cancel_requested_at", None) is not None:
            raise HTTPException(status_code=409, detail="Cancel requested: run cannot be retried")
        if run.status != RunStatus.FAILED:
            raise HTTPException(
                status_code=409,
                detail=f"Only failed runs can be retried; current status is '{run.status.value}'",
            )

        store = _resolve_run_store(client=client)
        attempt_payloads = store.list_run_attempt_payloads(run_id)
        attempt_ids = {
            str((payload.get("attempt") or {}).get("attempt_id") or "").strip()
            for payload in attempt_payloads
            if isinstance(payload, dict)
        }
        attempt_ids.discard("")
        attempt_count = len(attempt_ids)
        max_attempts = get_run_retry_settings(run).maximum_attempts
        if attempt_count >= max_attempts:
            raise HTTPException(status_code=409, detail="Retry rejected: max_attempts exhausted")

        update_run_status(
            run.run_id,
            RunStatus.QUEUED,
            client=client,
            clear_finished_at=True,
            clear_started_at=True,
            clear_error=True,
            partial_completion=False,
            progress_completed=0,
            progress_total=len(PROTOTYPE_STAGES),
            reset_stage_progress=True,
        )
        _persist_run_orchestration_binding(
            run.run_id,
            queue_job_id=None,
            orchestration_backend=None,
            orchestration_run_id=None,
            client=client,
        )
        try:
            submission = submit_run(
                jobs_path=run.jobs_path,
                config_path=run.config_path,
                triggered_by="admin_retry",
                redis_url=redis_url,
                run_id=run.run_id,
            )
        except Exception as exc:
            update_run_status(
                run.run_id,
                run.status,
                client=client,
                started_at=run.started_at,
                finished_at=run.finished_at,
                error_message=run.error_message,
                error_stage=run.error_stage,
                partial_completion=run.partial_completion,
                progress_completed=run.progress_completed,
                progress_total=run.progress_total,
            )
            _persist_run_orchestration_binding(
                run.run_id,
                queue_job_id=None,
                orchestration_backend=None,
                orchestration_run_id=None,
                client=client,
            )
            append_event(
                RunEvent(
                    run_id=run.run_id,
                    event_id=str(uuid.uuid4()),
                    stage="retry_enqueue_failed",
                    level="error",
                    message="Run retry enqueue failed; run restored to failed",
                    created_at=datetime.datetime.now(datetime.timezone.utc),
                    payload_json=_json.dumps(
                        {
                            "error": str(exc),
                            "attempt_count": attempt_count,
                            "max_attempts": max_attempts,
                        },
                        ensure_ascii=False,
                    ),
                ),
                client=client,
            )
            raise HTTPException(
                status_code=503,
                detail="Retry enqueue failed; run restored to failed. Check queue connectivity and retry.",
            ) from exc
        _persist_run_orchestration_binding(
            run.run_id,
            queue_job_id=submission.queue_job_id,
            orchestration_backend=submission.backend,
            orchestration_run_id=submission.backend_run_id,
            client=client,
        )
        _persist_run_queue_job_id(
            run.run_id,
            submission.queue_job_id,
            orchestration_backend=submission.backend,
            orchestration_run_id=submission.backend_run_id,
            client=client,
        )

        append_event(
            RunEvent(
                run_id=run.run_id,
                event_id=str(uuid.uuid4()),
                stage="retry_requested",
                level="info",
                message="Run retry queued by admin",
                created_at=datetime.datetime.now(datetime.timezone.utc),
                payload_json=_json.dumps(
                    {
                        "attempt_count": attempt_count,
                        "max_attempts": max_attempts,
                        "queue_job_id": submission.queue_job_id,
                    },
                    ensure_ascii=False,
                ),
            ),
            client=client,
        )

        return {
            "status": "queued",
            "run_id": run.run_id,
            "queue_job_id": submission.queue_job_id,
            "attempt_count": attempt_count,
            "max_attempts": max_attempts,
        }

    @app.post("/admin/runs/{run_id}/archive")
    def admin_archive_run(run_id: str) -> dict:
        """Archive a terminal run. Returns JSON for fetch() callers."""
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not can_archive_run(run):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot archive run with status '{run.status.value}'",
            )
        archive_run(run_id, "admin", client=client)
        append_event(
            RunEvent(
                run_id=run_id, event_id=str(uuid.uuid4()), stage="run_archived",
                level="info", message="Run archived by admin",
                created_at=datetime.datetime.now(datetime.timezone.utc),
            ),
            client=client,
        )
        return {"status": "archived", "run_id": run_id}

    @app.post("/admin/runs/{run_id}/repair-cancellation")
    def admin_repair_cancellation(run_id: str) -> dict:
        """Repair a stale cancelling run that never actually started."""
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not is_stale_cancelling(run):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot repair run with status '{run.status.value}'",
            )
        now = datetime.datetime.now(datetime.timezone.utc)
        update_run_status(
            run_id,
            RunStatus.CANCELLED,
            client=client,
            finished_at=now,
        )
        append_event(
            RunEvent(
                run_id=run_id,
                event_id=str(uuid.uuid4()),
                stage="run_cancelled",
                level="warning",
                message="Run repaired from stale cancelling state",
                created_at=now,
            ),
            client=client,
        )
        return {"status": "cancelled", "run_id": run_id}

    @app.post("/admin/runs/{run_id}/unarchive")
    def admin_unarchive_run(run_id: str) -> dict:
        """Unarchive a run, returning it to the active list. Returns JSON for fetch() callers."""
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not can_unarchive_run(run):
            raise HTTPException(status_code=409, detail="Run is not archived")
        unarchive_run(run_id, client=client)
        append_event(
            RunEvent(
                run_id=run_id, event_id=str(uuid.uuid4()), stage="run_unarchived",
                level="info", message="Run unarchived by admin",
                created_at=datetime.datetime.now(datetime.timezone.utc),
            ),
            client=client,
        )
        return {"status": "unarchived", "run_id": run_id}
    @app.get("/admin/runs/{run_id}", response_class=HTMLResponse)
    def admin_run_detail(request: Request, run_id: str) -> HTMLResponse:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404)
        run = _reconcile_orphaned_run(run)
        run = _attach_jobs_path_display(run)
        run = _enforce_run_timeout_guard(run, max_runtime_minutes=_run_max_runtime_minutes())
        raw_return = str(request.query_params.get("return_to") or "")
        parsed_return = urlparse(raw_return)
        back_url = (
            raw_return
            if not parsed_return.scheme
            and not parsed_return.netloc
            and parsed_return.path == "/admin/runs"
            else "/admin/runs"
        )
        timeline_limit = _coerce_positive_int(
            request.query_params.get("timeline_limit"),
            default=25,
            minimum=10,
            maximum=200,
        )
        events = get_events(run_id, client=client)
        process_console = get_process_events("pipeline", run_id, limit=timeline_limit)
        render_proof_console_diagnostics = _render_proof_console_diagnostics(run)
        stage_artifacts_by_id = _stage_artifacts_by_id(run)
        stage_quality_metrics = _stage_quality_metrics_from_stage_artifacts(stage_artifacts_by_id)
        stage_quality_metric_rows = _build_stage_quality_metric_rows(stage_quality_metrics)
        late_stage_reuse_metrics = _late_stage_reuse_metrics_from_stage_artifacts(stage_artifacts_by_id)
        late_stage_reuse_metric_rows = _build_late_stage_reuse_metric_rows(late_stage_reuse_metrics)
        run_health_rows = _build_run_health_rows(
            stage_quality_metric_rows,
            late_stage_reuse_metric_rows,
            stage_artifacts_by_id,
        )
        timeline_events: list[dict[str, Any]] = []
        visible_events = _collapse_timeline_noise(events[-timeline_limit:])
        visible_events = _dedupe_timeline_semantic_overlaps(visible_events)
        for ev, repeat_count in visible_events:
            stage_id = timeline_stage_download_for_event(ev.stage)
            stage_download_url = None
            stage_download_label_text = None
            if (
                stage_id
                and timeline_event_allows_stage_download(ev.stage)
                and _build_stage_slice_payload(run, stage_id) is not None
            ):
                stage_download_url = f"/admin/runs/{run_id}/stage-artifacts/{stage_id}.json"
                stage_download_label_text = stage_download_label(stage_id)
            message_text = _timeline_stage_summary_message(ev, stage_artifacts_by_id)
            timeline_events.append(
                {
                    "created_at": ev.created_at,
                    "stage": ev.stage,
                    "stage_label": timeline_stage_label(ev.stage),
                    "level": ev.level,
                    "message": message_text,
                    "message_html": _timeline_stage_summary_message_html(
                        ev,
                        message_text=message_text,
                    ),
                    "repeat_count": int(repeat_count),
                    "show_repeat_suffix": _timeline_show_repeat_suffix(ev),
                    "stage_id": stage_id,
                    "stage_download_url": stage_download_url,
                    "stage_download_label": stage_download_label_text,
                }
            )
        cv_versions = list_cvs_for_run(run_id, client=client)
        results_rows = _results_export_rows(run)
        job_metadata_by_url = _job_metadata_by_url_from_results_rows(results_rows)
        for metadata_key, metadata_value in _job_metadata_by_url_from_cv_generation_debug(run).items():
            job_metadata_by_url.setdefault(metadata_key, metadata_value)
        cv_versions_with_metadata: list[dict[str, Any]] = []
        for cv in cv_versions:
            if not isinstance(cv, dict):
                continue
            row = dict(cv)
            job_url = str(row.get("job_url") or "").strip()
            metadata = job_metadata_by_url.get(_normalize_job_url_key(job_url), {})
            job_title = str(row.get("job_title") or row.get("title") or metadata.get("title") or "View Job").strip()
            company = str(row.get("company") or metadata.get("company") or "").strip()
            location = str(row.get("location") or metadata.get("location") or "").strip()
            row["job_title"] = job_title
            row["company"] = company or None
            row["location"] = location or None
            row["job_primary_label"] = _build_job_primary_label(
                title=job_title,
                company=company,
                location=location,
            )
            cv_versions_with_metadata.append(row)
        output_availability = _build_output_availability(run, cv_versions)
        ranked_cv_outcome_summary = _build_ranked_cv_outcome_summary(results_rows)
        cv_generation_failure_reason_summary = _build_cv_generation_failure_reason_summary(run)
        reranker_blocked_ranked_count = sum(
            1
            for row in results_rows
            if str(row.get("pipeline_status") or "").strip() == "ranked_blocked_by_reranker_fit"
        )
        run_export_links = _build_run_export_links(run)
        hitl_review_queue = _build_hitl_review_queue(run)
        synonym_proposal_review_queue = _build_synonym_proposal_review_queue(run)
        synonym_proposal_decision_ledger = _build_synonym_proposal_decision_ledger(run)
        synonym_fingerprints = _synonym_observability_fingerprints(run)
        synonym_management_mode = _synonym_management_mode(run)
        synonym_review_section_state = _synonym_review_section_state(
            queue=synonym_proposal_review_queue,
            decision_ledger=synonym_proposal_decision_ledger,
            can_regenerate=_can_regenerate_synonym_proposals(run),
        )
        markdown_quality_summary = _build_markdown_quality_summary(run)
        reuse_anomaly_summary = _latest_reuse_anomaly_summary(events)
        stage_result_summary_rows = _stage_result_summary_rows(run)
        hitl_closure_summary = _build_hitl_closure_summary(run, queue=hitl_review_queue)
        hitl_review_pending_count = int(hitl_review_queue.get("pending_count") or 0)
        show_inline_review_queue = hitl_review_pending_count <= HITL_REVIEW_QUEUE_INLINE_THRESHOLD
        show_review_queue_cta = hitl_review_pending_count > HITL_REVIEW_QUEUE_INLINE_THRESHOLD
        jobs_input_sources = _project_jobs_input_sources(run.jobs_input_manifest_json)
        candidate_profile_snapshot: dict[str, Any] = {}
        if run.candidate_profile_json:
            try:
                parsed_candidate_profile = _json.loads(run.candidate_profile_json)
            except (TypeError, _json.JSONDecodeError):
                parsed_candidate_profile = None
            if isinstance(parsed_candidate_profile, dict):
                candidate_profile_snapshot = parsed_candidate_profile
        candidate_profile_id = str(
            candidate_profile_snapshot.get("candidate_profile_id")
            or (
                run.candidate_profile_source
                if str(run.candidate_profile_source or "") != "default_config"
                else ""
            )
            or ""
        )
        candidate_profile_name = "Profile unavailable"
        candidate_profile_state = "Unavailable"
        if candidate_profile_id:
            candidate_profile = _resolve_run_store(client=client).get_candidate_profile(
                candidate_profile_id
            )
            if candidate_profile is not None:
                candidate_profile_name = str(
                    candidate_profile.get("name") or candidate_profile_name
                )
                candidate_profile_state = (
                    "Archived · historical reference"
                    if candidate_profile.get("archived")
                    or candidate_profile.get("archived_at")
                    else "Active"
                )

        return templates.TemplateResponse(
            request=request, name="run_detail.html", context={
                "run": run,
                "back_url": back_url,
                "run_status_projection": run_status_projection(run),
                "run_mode_label": run_mode_label(run.run_mode),
                "jobs_input_sources": jobs_input_sources,
                "candidate_profile_id": candidate_profile_id or None,
                "candidate_profile_name": candidate_profile_name,
                "candidate_profile_state": candidate_profile_state,
                "events": timeline_events,
                "process_console": process_console,
                "render_proof_console_diagnostics": render_proof_console_diagnostics,
                "timeline_has_more": len(events) > timeline_limit,
                "timeline_next_limit": min(timeline_limit + 25, 200),
                "cv_versions": cv_versions_with_metadata,
                "output_availability": output_availability,
                "stage_quality_metrics": stage_quality_metrics,
                "stage_quality_metric_rows": stage_quality_metric_rows,
                "late_stage_reuse_metrics": late_stage_reuse_metrics,
                "late_stage_reuse_metric_rows": late_stage_reuse_metric_rows,
                "run_health_rows": run_health_rows,
                "run_export_links": run_export_links,
                "job_metadata_by_url": job_metadata_by_url,
                "reranker_blocked_ranked_count": reranker_blocked_ranked_count,
                "ranked_cv_outcome_summary": ranked_cv_outcome_summary,
                "cv_generation_failure_reason_summary": cv_generation_failure_reason_summary,
                "is_stale_cancelling": is_stale_cancelling,
                "can_continue_manual_run": (
                    run.run_mode == "manual_staged"
                    and run.status == RunStatus.AWAITING_CONTINUE
                    and bool(run.next_stage)
                ),
                "can_upload_synonym_overlay": _can_upload_synonym_overlay(run),
                "can_regenerate_synonym_proposals": _can_regenerate_synonym_proposals(run),
                "synonym_management_mode": synonym_management_mode,
                "synonym_overlay_info": _extract_run_synonym_overlay_info(run),
                "hitl_review_queue": hitl_review_queue,
                "hitl_closure_summary": hitl_closure_summary,
                "review_queue_inline_threshold": HITL_REVIEW_QUEUE_INLINE_THRESHOLD,
                "show_inline_review_queue": show_inline_review_queue,
                "show_review_queue_cta": show_review_queue_cta,
                "review_queue_page_url": f"/admin/runs/{run_id}/review-queue",
                "synonym_proposal_review_queue": synonym_proposal_review_queue,
                "synonym_proposal_decision_ledger": synonym_proposal_decision_ledger,
                "synonym_fingerprints": synonym_fingerprints,
                "synonym_review_section_state": synonym_review_section_state,
                "markdown_quality_summary": markdown_quality_summary,
                "reuse_anomaly_summary": reuse_anomaly_summary,

                "stage_result_summary_rows": stage_result_summary_rows,
            }
        )



    @app.post("/admin/reconciler/run-attempts")
    def admin_reconcile_run_attempts() -> dict[str, Any]:
        from fitcv_cp.reconciler import reconcile_abandoned_attempts

        store = _resolve_run_store(client=client)
        summary = reconcile_abandoned_attempts(store)
        return {
            "scanned_runs": summary.scanned_runs,
            "abandoned_attempts": summary.abandoned_attempts,
            "requeued_attempts": summary.requeued_attempts,
            "terminal_failed_runs": summary.terminal_failed_runs,
        }

    @app.get("/admin/bookmarks", response_class=HTMLResponse)
    def admin_bookmarks(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request=request, name="bookmarks.html", context={})

    @app.get("/admin/runs/{run_id}/review-queue", response_class=HTMLResponse)
    def admin_run_review_queue(request: Request, run_id: str) -> HTMLResponse:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404)
        run = _reconcile_orphaned_run(run)
        run = _enforce_run_timeout_guard(run, max_runtime_minutes=_run_max_runtime_minutes())
        hitl_review_queue = _build_hitl_review_queue(run)
        hitl_closure_summary = _build_hitl_closure_summary(run, queue=hitl_review_queue)
        return templates.TemplateResponse(
            request=request,
            name="review_queue.html",
            context={
                "run": run,
                "run_status_projection": run_status_projection(run),
                "run_mode_label": run_mode_label(run.run_mode),
                "hitl_review_queue": hitl_review_queue,
                "hitl_closure_summary": hitl_closure_summary,
                "review_queue_inline_threshold": HITL_REVIEW_QUEUE_INLINE_THRESHOLD,
            },
        )

    @app.post("/admin/runs/{run_id}/cv-review-action")
    async def admin_run_cv_review_action(
        request: Request,
        run_id: str,
    ) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        form = await request.form()
        payload = CvReviewActionRequest(
            review_item_id=str(form.get("review_item_id") or "").strip() or None,
            job_url=str(form.get("job_url") or ""),
            action=str(form.get("action") or ""),
            actor=str(form.get("actor") or "admin"),
            note=str(form.get("note") or "").strip() or None,
            uncertainty_id=str(form.get("uncertainty_id") or "").strip() or None,
            resolution_key=str(form.get("resolution_key") or "").strip() or None,
            review_revision=str(form.get("review_revision") or "").strip() or None,
            answer_text=str(form.get("answer_text") or "").strip() or None,
            resolution_action=str(form.get("resolution_action") or form.get("action") or "").strip() or None,
        )
        allow_no_accepted_closure = str(form.get("confirm_no_accepted_cv_closure") or "").strip().lower() in {"1", "true", "yes", "on"}
        allowed_actions = {
            "approve", "approve_as_is", "regenerate_once", "reject", "reconcile_historical",
            "RESOLVE_WITH_ANSWER", "CONFIRM_OMIT", "OVERRIDE_BLOCK",
        }
        if payload.action not in allowed_actions:
            raise HTTPException(status_code=422, detail="Invalid review action")
        if payload.action == "RESOLVE_WITH_ANSWER" and not payload.answer_text:
            raise HTTPException(status_code=422, detail="answer_text is required for RESOLVE_WITH_ANSWER")

        if payload.action == "reconcile_historical":
            if run.status == RunStatus.AWAITING_CONTINUE and str(run.checkpoint_status or "") == "awaiting_review":
                now = datetime.datetime.now(datetime.timezone.utc)
                update_run_status(run_id, RunStatus.SUCCEEDED, client=client, finished_at=now)
                _persist_stage_artifacts_terminal_snapshot(
                    run_id=run_id,
                    client=client,
                    terminal_status=RunStatus.SUCCEEDED,
                    snapshot_at=now,
                    snapshot_complete=True,
                    degradation_reason="",
                )
                last_completed_stage, completed_stages, checkpoint_payload_json = _checkpoint_truth_for_review_closure(run)
                update_run_checkpoint(
                    run_id,
                    client=client,
                    checkpoint_status="completed",
                    next_stage=None,
                    last_completed_stage=last_completed_stage,
                    completed_stages=completed_stages,
                    checkpoint_payload_json=checkpoint_payload_json,
                )
                append_event(
                    RunEvent(
                        run_id=run_id,
                        event_id=str(uuid.uuid4()),
                        stage="cv_review_legacy_reconciled",
                        level="info",
                        message="Historical review checkpoint reconciled; run marked succeeded.",
                        created_at=now,
                    ),
                    client=client,
                )
            return RedirectResponse(f"/admin/runs/{run_id}/review-queue", status_code=303)

        debug_payload = _load_run_cv_generation_debug_payload(run)
        if not isinstance(debug_payload, dict):
            raise HTTPException(status_code=409, detail="No cv_generation_debug payload available")
        records = list(debug_payload.get("debug_records") or debug_payload.get("cv_generation_debug_records") or [])
        target_record = None
        selector_review_item_id = str(payload.review_item_id or "").strip()
        selector_job_url = str(payload.job_url or "").strip()
        for record in records:
            if not isinstance(record, dict):
                continue
            if str(record.get("status") or "").strip() != "review_required":
                continue
            record_review_item_id = str(record.get("review_item_id") or "").strip()
            record_job_url = str(record.get("job_url") or "").strip()
            if selector_review_item_id and record_review_item_id == selector_review_item_id:
                target_record = record
                break
            if selector_job_url and record_job_url == selector_job_url:
                target_record = record
                break
        if target_record is None:
            raise HTTPException(status_code=404, detail="Review-required record not found for selector")
        target_job_url = str(target_record.get("job_url") or "").strip()
        target_review_item_id = str(target_record.get("review_item_id") or "").strip() or None
        if payload.action in {"RESOLVE_WITH_ANSWER", "CONFIRM_OMIT", "OVERRIDE_BLOCK"}:
            run_job_id = next(
                (
                    candidate_id
                    for candidate_id in sqlite_store_module.list_run_job_ids_for_run(run_id)
                    if str((sqlite_store_module.get_run_job(run_id, candidate_id) or {}).get("source_url") or "").strip() == target_job_url
                ),
                None,
            )
            if not run_job_id:
                raise HTTPException(status_code=404, detail="Run job not found for resolution")
            idempotency_key = _request_fingerprint(
                {
                    "route": "admin_cv_review_resolution",
                    "run_id": run_id,
                    "run_job_id": run_job_id,
                    "review_item_id": target_review_item_id,
                    "review_revision": payload.review_revision,
                    "uncertainty_id": payload.uncertainty_id,
                    "resolution_key": payload.resolution_key,
                    "action": payload.action,
                    "actor": payload.actor,
                    "answer_text": payload.answer_text,
                }
            )
            scoped_request = dict(request.scope)
            scoped_headers = [
                (name, value)
                for name, value in list(scoped_request.get("headers") or [])
                if name.lower() != b"idempotency-key"
            ]
            scoped_headers.append((b"idempotency-key", idempotency_key.encode("ascii")))
            scoped_request["headers"] = scoped_headers
            try:
                apply_canonical_cv_review_action(
                    run_id,
                    run_job_id,
                    CanonicalCvReviewActionRequest(
                        review_item_id=target_review_item_id,
                        uncertainty_id=payload.uncertainty_id,
                        resolution_key=payload.resolution_key,
                        review_revision=payload.review_revision,
                        action=payload.action,
                        actor=payload.actor or "admin",
                        note=payload.note,
                        answer_text=payload.answer_text,
                    ),
                    Request(scoped_request, request.receive),
                )
            except ApiError as exc:
                raise HTTPException(status_code=exc.status_code, detail=exc.payload["error"]["message"]) from exc
            return RedirectResponse(f"/admin/runs/{run_id}/review-queue", status_code=303)
        closure_recovery = False
        existing_actions = [
            item
            for item in list(debug_payload.get("hitl_review_actions") or [])
            if isinstance(item, dict)
            and (
                (target_review_item_id and str(item.get("review_item_id") or "").strip() == target_review_item_id)
                or (target_job_url and str(item.get("job_url") or "").strip() == target_job_url)
            )
        ]
        if existing_actions:
            latest_action = existing_actions[-1]
            latest_resolution = _normalize_hitl_resolution_status(
                str(latest_action.get("action") or "").strip() or None,
                str(latest_action.get("resolution_status") or "").strip() or None,
            )
            if not _is_hitl_resolution_pending(latest_resolution):
                recovered_run = dataclasses.replace(
                    run,
                    cv_generation_debug_json=_json.dumps(debug_payload, ensure_ascii=False),
                )
                recovered_queue = _build_hitl_review_queue(recovered_run)
                closure_recovery = bool(
                    _is_hitl_review_pending_state(run)
                    and int(recovered_queue.get("total_review_required") or 0) > 0
                    and int(recovered_queue.get("pending_count") or 0) == 0
                )
                if not closure_recovery:
                    return RedirectResponse(f"/admin/runs/{run_id}/review-queue", status_code=303)
        accepted_increment = 0
        finalized_version_id: str | None = None
        regeneration_job_id: str | None = None
        resolution_regeneration_job_id: str | None = None
        if not closure_recovery and payload.action == "approve_as_is":
            finalized_ok, finalized_reason, finalized_version_id = _finalize_review_draft_as_cv_artifact(
                run=run,
                job_url=target_job_url,
                record=target_record,
                client=client,
            )
            if not finalized_ok:
                raise HTTPException(status_code=409, detail=f"Cannot approve as final CV: {finalized_reason}")
            accepted_increment = 1
        elif not closure_recovery and payload.action == "regenerate_once":
            regeneration_job_id = enqueue_cv_regenerate_once_with_job_id(
                run_id=run_id,
                job_url=target_job_url,
                actor=payload.actor or "admin",
                note=payload.note,
                redis_url=redis_url,
            )

        now = datetime.datetime.now(datetime.timezone.utc)
        if not closure_recovery:
            action_entry = {
                "review_item_id": target_review_item_id,
                "job_url": target_job_url,
                "job_title": str(target_record.get("job_title") or "").strip() or None,
                "action": payload.action,
                "resolution_status": _normalize_hitl_resolution_status(payload.action, None),
                "artifact_finalized": bool(accepted_increment),
                "artifact_version_id": finalized_version_id,
                "trace_id": str(target_record.get("trace_id") or "").strip() or None,
                "actor": payload.actor or "admin",
                "note": payload.note,
                "uncertainty_id": payload.uncertainty_id,
                "resolution_key": payload.resolution_key,
                "answer_text": payload.answer_text,
                "resolution_action": payload.resolution_action,
                "regeneration_job_id": resolution_regeneration_job_id or regeneration_job_id,
                "created_at": now.isoformat(),
            }
            if payload.action == "regenerate_once":
                action_entry["regeneration_requested_at"] = now.isoformat()
                action_entry["regeneration_job_id"] = regeneration_job_id
            review_actions = [item for item in list(debug_payload.get("hitl_review_actions") or []) if isinstance(item, dict)]
            review_actions.append(action_entry)
            debug_payload["hitl_review_actions"] = review_actions
            _append_accepted_artifact_event(
                debug_payload,
                run_id=run_id,
                job_url=target_job_url,
                artifact_id=finalized_version_id,
                record=target_record,
                finalized_at=now.isoformat(),
            )
            update_run_cv_generation_debug(
                run_id,
                _json.dumps(debug_payload, ensure_ascii=False),
                client=client,
            )
            if resolution_regeneration_job_id:
                return RedirectResponse(f"/admin/runs/{run_id}/review-queue", status_code=303)
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="cv_review_action",
                    level="info",
                    message=f"CV review action '{payload.action}' recorded",
                    created_at=now,
                    payload_json=_json.dumps(
                        {
                            "review_item_id": target_review_item_id,
                            "job_url": target_job_url,
                            "job_title": target_record.get("job_title"),
                            "action": payload.action,
                            "regeneration_job_id": regeneration_job_id,
                            "artifact_finalized": bool(accepted_increment),
                            "artifact_version_id": finalized_version_id,
                            "actor": payload.actor,
                            "note": payload.note,
                        },
                        ensure_ascii=False,
                    ),
                ),
                client=client,
            )
        if not closure_recovery and payload.action == "regenerate_once":
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="cv_regenerate_once_requested",
                    level="info",
                    message="Regenerate-once requested from review queue",
                    created_at=now,
                    payload_json=_json.dumps(
                        {
                            "review_item_id": target_review_item_id,
                            "job_url": target_job_url,
                            "job_title": target_record.get("job_title"),
                            "actor": payload.actor,
                            "note": payload.note,
                            "queue_job_id": regeneration_job_id,
                        },
                        ensure_ascii=False,
                    ),
                ),
                client=client,
            )
        updated_run = dataclasses.replace(
            run,
            cv_generation_debug_json=_json.dumps(debug_payload, ensure_ascii=False),
            cvs_generated=int(run.cvs_generated or 0) + accepted_increment,
        )
        if accepted_increment:
            update_run_status(
                run_id,
                run.status,
                client=client,
                summary={"cvs_generated": int(updated_run.cvs_generated or 0)},
            )
        queue_state = _build_hitl_review_queue(updated_run)
        if (
            _is_hitl_review_pending_state(run)
            and int(queue_state.get("total_review_required") or 0) > 0
            and int(queue_state.get("pending_count") or 0) == 0
        ):
            closure_summary = _build_hitl_closure_summary(updated_run, queue=queue_state)
            now = datetime.datetime.now(datetime.timezone.utc)
            if bool(closure_summary.get("requires_no_accepted_ack")) and not allow_no_accepted_closure:
                append_event(
                    RunEvent(
                        run_id=run_id,
                        event_id=str(uuid.uuid4()),
                        stage="cv_review_closure_blocked",
                        level="warning",
                        message="Review closure blocked: zero accepted CV artifacts. Confirm explicit closure to continue.",
                        created_at=now,
                        payload_json=_json.dumps(closure_summary, ensure_ascii=False),
                    ),
                    client=client,
                )
                redirect_target = f"/admin/runs/{run_id}/review-queue"
                referer = str(request.headers.get("referer") or "").strip()
                if referer:
                    parsed_referer = urlparse(referer)
                    referer_path = str(parsed_referer.path or "").strip()
                    allowed_paths = {
                        f"/admin/runs/{run_id}",
                        f"/admin/runs/{run_id}/review-queue",
                    }
                    if referer_path in allowed_paths:
                        query_suffix = f"?{parsed_referer.query}" if parsed_referer.query else ""
                        redirect_target = f"{referer_path}{query_suffix}"
                return RedirectResponse(redirect_target, status_code=303)
            update_run_status(
                run_id,
                RunStatus.SUCCEEDED,
                client=client,
                finished_at=now,
            )
            _persist_stage_artifacts_terminal_snapshot(
                run_id=run_id,
                client=client,
                terminal_status=RunStatus.SUCCEEDED,
                snapshot_at=now,
                snapshot_complete=True,
                degradation_reason="",
            )
            last_completed_stage, completed_stages, checkpoint_payload_json = _checkpoint_truth_for_review_closure(run)
            update_run_checkpoint(
                run_id,
                client=client,
                checkpoint_status="completed",
                next_stage=None,
                last_completed_stage=last_completed_stage,
                completed_stages=completed_stages,
                checkpoint_payload_json=checkpoint_payload_json,
            )
            post_validation_auto_promote = _run_post_validation_auto_promote_global(
                run=dataclasses.replace(
                    updated_run,
                    status=RunStatus.SUCCEEDED,
                    checkpoint_status="completed",
                ),
                acted_by=payload.actor or "admin",
                note="auto:cv-review-closure",
                client=client,
            )
            closure_payload = _build_hitl_review_audit_payload(
                dataclasses.replace(
                    updated_run,
                    status=RunStatus.SUCCEEDED,
                    checkpoint_status="completed",
                )
            )
            _persist_post_hitl_closure_artifact_reconciliation(
                run_id=run_id,
                run=dataclasses.replace(
                    updated_run,
                    status=RunStatus.SUCCEEDED,
                    checkpoint_status="completed",
                ),
                closure_payload=closure_payload,
                client=client,
            )
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="cv_review_completed",
                    level="info",
                    message="All review-required CV items were resolved; run marked succeeded.",
                    created_at=now,
                    payload_json=_json.dumps(
                        {
                            "closure_mode": closure_payload.get("summary", {}).get("closure_mode"),
                            "review_required_total": closure_payload.get("summary", {}).get("review_required_total"),
                            "resolution_totals": closure_payload.get("summary", {}).get("resolution_totals"),
                            "synonym_auto_promote": post_validation_auto_promote,
                        },
                        ensure_ascii=False,
                    ),
                ),
                client=client,
            )
        redirect_target = f"/admin/runs/{run_id}/review-queue"
        referer = str(request.headers.get("referer") or "").strip()
        if referer:
            parsed_referer = urlparse(referer)
            referer_path = str(parsed_referer.path or "").strip()
            allowed_paths = {
                f"/admin/runs/{run_id}",
                f"/admin/runs/{run_id}/review-queue",
            }
            if referer_path in allowed_paths:
                query_suffix = f"?{parsed_referer.query}" if parsed_referer.query else ""
                redirect_target = f"{referer_path}{query_suffix}"
        return RedirectResponse(redirect_target, status_code=303)

    @app.post("/admin/runs/{run_id}/cv-review-batch-action")
    async def admin_run_cv_review_batch_action(
        request: Request,
        run_id: str,
    ) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        form = await request.form()
        action = str(form.get("action") or "").strip()
        actor = str(form.get("actor") or "admin").strip() or "admin"
        note = str(form.get("note") or "").strip() or None
        allow_no_accepted_closure = str(form.get("confirm_no_accepted_cv_closure") or "").strip().lower() in {"1", "true", "yes", "on"}
        selected_review_item_ids = [str(value or "").strip() for value in form.getlist("review_item_id")]
        selected_review_item_ids = [value for value in selected_review_item_ids if value]
        selected_urls = [str(value or "").strip() for value in form.getlist("job_url")]
        selected_urls = [url for url in selected_urls if url]
        selected_selectors: list[tuple[str, str]] = [("review_item_id", value) for value in selected_review_item_ids]
        selected_selectors.extend(("job_url", value) for value in selected_urls)
        selected_selectors = list(dict.fromkeys(selected_selectors))
        allowed_actions = {"approve", "approve_as_is", "regenerate_once", "reject"}
        if action not in allowed_actions:
            raise HTTPException(status_code=422, detail="Invalid batch review action")
        if not selected_selectors:
            raise HTTPException(status_code=422, detail="Select at least one review-required row")

        debug_payload = _load_run_cv_generation_debug_payload(run)
        if not isinstance(debug_payload, dict):
            raise HTTPException(status_code=409, detail="No cv_generation_debug payload available")
        records = [item for item in list(debug_payload.get("debug_records") or debug_payload.get("cv_generation_debug_records") or []) if isinstance(item, dict)]
        review_required_by_review_item_id = {
            str(record.get("review_item_id") or "").strip(): record
            for record in records
            if str(record.get("status") or "").strip() == "review_required" and str(record.get("review_item_id") or "").strip()
        }
        review_required_by_job_url = {
            str(record.get("job_url") or "").strip(): record
            for record in records
            if str(record.get("status") or "").strip() == "review_required" and str(record.get("job_url") or "").strip()
        }

        review_actions = [item for item in list(debug_payload.get("hitl_review_actions") or []) if isinstance(item, dict)]
        latest_action_by_review_item_id: dict[str, dict[str, Any]] = {}
        latest_action_by_job: dict[str, dict[str, Any]] = {}
        for item in review_actions:
            review_item_id = str(item.get("review_item_id") or "").strip()
            if review_item_id:
                latest_action_by_review_item_id[review_item_id] = item
            job_url = str(item.get("job_url") or "").strip()
            if job_url:
                latest_action_by_job[job_url] = item

        applied = 0
        skipped = 0
        failed = 0
        finalized = 0
        regeneration_requested = 0
        failed_missing_draft = 0
        failed_persist = 0
        failed_truncated_draft = 0
        failed_final_artifact = 0
        now = datetime.datetime.now(datetime.timezone.utc)
        for selector_type, selector_value in selected_selectors:
            target_record = None
            if selector_type == "review_item_id":
                target_record = review_required_by_review_item_id.get(selector_value)
            if target_record is None:
                target_record = review_required_by_job_url.get(selector_value)
            if target_record is None:
                failed += 1
                continue
            target_job_url = str(target_record.get("job_url") or "").strip()
            target_review_item_id = str(target_record.get("review_item_id") or "").strip() or None
            latest = (
                latest_action_by_review_item_id.get(target_review_item_id or "")
                or latest_action_by_job.get(target_job_url)
                or {}
            )
            latest_resolution = _normalize_hitl_resolution_status(
                str(latest.get("action") or "").strip() or None,
                str(latest.get("resolution_status") or "").strip() or None,
            )
            if not _is_hitl_resolution_pending(latest_resolution):
                skipped += 1
                continue
            finalized_version_id: str | None = None
            regeneration_job_id: str | None = None
            if action == "approve_as_is":
                finalized_ok, finalized_reason, finalized_version_id = _finalize_review_draft_as_cv_artifact(
                    run=run,
                    job_url=target_job_url,
                    record=target_record,
                    client=client,
                )
                if not finalized_ok:
                    failed += 1
                    if finalized_reason == "missing_draft_for_approve":
                        failed_missing_draft += 1
                    elif finalized_reason == "persist_failed":
                        failed_persist += 1
                    elif finalized_reason == "truncated_draft_blocked":
                        failed_truncated_draft += 1
                    elif finalized_reason == "final_artifact_unverified":
                        failed_final_artifact += 1
                    continue
                finalized += 1
            elif action == "regenerate_once":
                try:
                    regeneration_job_id = enqueue_cv_regenerate_once_with_job_id(
                        run_id=run_id,
                        job_url=target_job_url,
                        actor=actor,
                        note=note,
                        redis_url=redis_url,
                    )
                except Exception:
                    failed += 1
                    continue
                regeneration_requested += 1
            action_entry = {
                "review_item_id": target_review_item_id,
                "job_url": target_job_url,
                "action": action,
                "resolution_status": _normalize_hitl_resolution_status(action, None),
                "artifact_finalized": bool(finalized_version_id),
                "artifact_version_id": finalized_version_id,
                "trace_id": str(target_record.get("trace_id") or "").strip() or None,
                "actor": actor,
                "note": note,
                "created_at": now.isoformat(),
            }
            if action == "regenerate_once":
                action_entry["regeneration_requested_at"] = now.isoformat()
                action_entry["regeneration_job_id"] = regeneration_job_id
            review_actions.append(action_entry)
            if target_review_item_id:
                latest_action_by_review_item_id[target_review_item_id] = action_entry
            if target_job_url:
                latest_action_by_job[target_job_url] = action_entry
            _append_accepted_artifact_event(
                debug_payload,
                run_id=run_id,
                job_url=target_job_url,
                artifact_id=finalized_version_id,
                record=target_record,
                finalized_at=now.isoformat(),
            )
            applied += 1

        debug_payload["hitl_review_actions"] = review_actions
        update_run_cv_generation_debug(
            run_id,
            _json.dumps(debug_payload, ensure_ascii=False),
            client=client,
        )
        if applied > 0 or failed > 0:
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="cv_review_batch_action",
                    level="info",
                    message=(
                        "CV review batch action applied: "
                        f"action={action}, applied={applied}, skipped={skipped}, failed={failed}, finalized={finalized}, missing_draft={failed_missing_draft}, persist_failed={failed_persist}, truncated_draft={failed_truncated_draft}, final_artifact_unverified={failed_final_artifact}"
                    ),
                    created_at=now,
                    payload_json=_json.dumps(
                        {
                            "action": action,
                            "applied": applied,
                            "skipped": skipped,
                            "failed": failed,
                            "finalized": finalized,
                            "regeneration_requested": regeneration_requested,
                            "failed_missing_draft": failed_missing_draft,
                            "failed_persist": failed_persist,
                            "failed_truncated_draft": failed_truncated_draft,
                            "failed_final_artifact": failed_final_artifact,
                            "selected_count": len(selected_selectors),
                        },
                        ensure_ascii=False,
                    ),
                ),
                client=client,
            )
        if action == "regenerate_once":
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="cv_regenerate_once_requested",
                    level="info",
                    message=(
                        "Regenerate-once requested from review batch action: "
                        f"requested={regeneration_requested}, failed={failed}, skipped={skipped}"
                    ),
                    created_at=now,
                    payload_json=_json.dumps(
                        {
                            "requested": regeneration_requested,
                            "failed": failed,
                            "skipped": skipped,
                            "selected_count": len(selected_selectors),
                        },
                        ensure_ascii=False,
                    ),
                ),
                client=client,
            )

        updated_run = dataclasses.replace(
            run,
            cv_generation_debug_json=_json.dumps(debug_payload, ensure_ascii=False),
            cvs_generated=int(run.cvs_generated or 0) + finalized,
        )
        if finalized:
            update_run_status(
                run_id,
                run.status,
                client=client,
                summary={"cvs_generated": int(updated_run.cvs_generated or 0)},
            )
        queue_state = _build_hitl_review_queue(updated_run)
        if (
            _is_hitl_review_pending_state(run)
            and int(queue_state.get("total_review_required") or 0) > 0
            and int(queue_state.get("pending_count") or 0) == 0
        ):
            closure_summary = _build_hitl_closure_summary(updated_run, queue=queue_state)
            finished_at = datetime.datetime.now(datetime.timezone.utc)
            if bool(closure_summary.get("requires_no_accepted_ack")) and not allow_no_accepted_closure:
                append_event(
                    RunEvent(
                        run_id=run_id,
                        event_id=str(uuid.uuid4()),
                        stage="cv_review_closure_blocked",
                        level="warning",
                        message="Review closure blocked: zero accepted CV artifacts. Confirm explicit closure to continue.",
                        created_at=finished_at,
                        payload_json=_json.dumps(closure_summary, ensure_ascii=False),
                    ),
                    client=client,
                )
                query = urlencode(
                    {
                        "hitl_batch_applied": applied,
                        "hitl_batch_skipped": skipped,
                        "hitl_batch_failed": failed,
                        "hitl_batch_finalized": finalized,
                        "hitl_closure_blocked": 1,
                    }
                )
                redirect_target = f"/admin/runs/{run_id}/review-queue?{query}"
                referer = str(request.headers.get("referer") or "").strip()
                if referer:
                    parsed_referer = urlparse(referer)
                    referer_path = str(parsed_referer.path or "").strip()
                    allowed_paths = {
                        f"/admin/runs/{run_id}",
                        f"/admin/runs/{run_id}/review-queue",
                    }
                    if referer_path in allowed_paths:
                        redirect_target = f"{referer_path}?{query}"
                return RedirectResponse(redirect_target, status_code=303)
            update_run_status(
                run_id,
                RunStatus.SUCCEEDED,
                client=client,
                finished_at=finished_at,
            )
            _persist_stage_artifacts_terminal_snapshot(
                run_id=run_id,
                client=client,
                terminal_status=RunStatus.SUCCEEDED,
                snapshot_at=finished_at,
                snapshot_complete=True,
                degradation_reason="",
            )
            last_completed_stage, completed_stages, checkpoint_payload_json = _checkpoint_truth_for_review_closure(run)
            update_run_checkpoint(
                run_id,
                client=client,
                checkpoint_status="completed",
                next_stage=None,
                last_completed_stage=last_completed_stage,
                completed_stages=completed_stages,
                checkpoint_payload_json=checkpoint_payload_json,
            )
            post_validation_auto_promote = _run_post_validation_auto_promote_global(
                run=dataclasses.replace(
                    updated_run,
                    status=RunStatus.SUCCEEDED,
                    checkpoint_status="completed",
                ),
                acted_by=actor,
                note="auto:cv-review-closure",
                client=client,
            )
            closure_payload = _build_hitl_review_audit_payload(
                dataclasses.replace(
                    updated_run,
                    status=RunStatus.SUCCEEDED,
                    checkpoint_status="completed",
                )
            )
            _persist_post_hitl_closure_artifact_reconciliation(
                run_id=run_id,
                run=dataclasses.replace(
                    updated_run,
                    status=RunStatus.SUCCEEDED,
                    checkpoint_status="completed",
                ),
                closure_payload=closure_payload,
                client=client,
            )
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="cv_review_completed",
                    level="info",
                    message="All review-required CV items were resolved; run marked succeeded.",
                    created_at=finished_at,
                    payload_json=_json.dumps(
                        {
                            "closure_mode": closure_payload.get("summary", {}).get("closure_mode"),
                            "review_required_total": closure_payload.get("summary", {}).get("review_required_total"),
                            "resolution_totals": closure_payload.get("summary", {}).get("resolution_totals"),
                            "synonym_auto_promote": post_validation_auto_promote,
                        },
                        ensure_ascii=False,
                    ),
                ),
                client=client,
            )

        query = urlencode(
            {
                "hitl_batch_applied": applied,
                "hitl_batch_skipped": skipped,
                "hitl_batch_failed": failed,
                "hitl_batch_finalized": finalized,
            }
        )
        return RedirectResponse(f"/admin/runs/{run_id}/review-queue?{query}", status_code=303)










    @app.get("/admin/runs/{run_id}/approved-synonym-proposals.yaml")
    def download_run_approved_synonym_overlay_yaml(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        payload = _load_run_synonym_proposals_payload(run)
        if not isinstance(payload, dict):
            raise HTTPException(status_code=404, detail="Synonym proposals export is not available for this run")
        proposals = [item for item in list(payload.get("proposals") or []) if isinstance(item, dict)]
        overlay_synonyms, _proposal_ids = _approved_synonym_overlay_payload(proposals)
        if not overlay_synonyms:
            raise HTTPException(status_code=404, detail="No approved synonym proposals are available for this run")
        overlay_yaml = _build_synonym_overlay_yaml(overlay_synonyms)
        return Response(
            content=overlay_yaml,
            media_type="text/yaml",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-approved-synonym-proposals.yaml"'},
        )

    @app.get("/admin/synonyms/global.yaml")
    def download_global_synonyms_yaml() -> Response:
        global_map = _load_global_skill_synonyms_map()
        overlay_yaml = _build_synonym_overlay_yaml(global_map)
        return Response(
            content=overlay_yaml,
            media_type="text/yaml",
            headers={"Content-Disposition": 'attachment; filename="fitcv-global-skill-synonyms.yaml"'},
        )

    @app.get("/admin/synonyms/global-domain.yaml")
    def download_global_domain_synonyms_yaml() -> Response:
        global_map = _load_global_domain_alias_map()
        content = "".join(_render_yaml_top_level_mapping(key="domain_alias_map", mappings=global_map))
        return Response(
            content=content,
            media_type="text/yaml",
            headers={"Content-Disposition": 'attachment; filename="fitcv-global-domain-aliases.yaml"'},
        )

    @app.get("/admin/synonyms/global-role-family.yaml")
    def download_global_role_family_synonyms_yaml() -> Response:
        global_map = _load_global_role_family_alias_map()
        content = "".join(_render_yaml_top_level_mapping(key="role_family_alias_map", mappings=global_map))
        return Response(
            content=content,
            media_type="text/yaml",
            headers={"Content-Disposition": 'attachment; filename="fitcv-global-role-family-aliases.yaml"'},
        )

    @app.post("/admin/runs/{run_id}/decision-feedback/{alternative_id}")
    async def admin_run_decision_feedback(
        request: Request,
        run_id: str,
        alternative_id: str,
    ) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        source = _decision_feedback_source_from_run(run)
        if source is None:
            raise HTTPException(status_code=409, detail="Decision feedback source unavailable")
        form = await request.form()
        rating_raw = str(form.get("rating") or "").strip()
        action = str(form.get("action") or "").strip()
        submitted_scale = str(form.get("rating_scale_version") or "").strip()
        submitted_source_fingerprint = str(form.get("source_stage_artifact_fingerprint") or "").strip()
        if (bool(rating_raw) + bool(action)) != 1 or (action and action != "clear_rating"):
            raise HTTPException(status_code=422, detail="Exactly one rating command is required")
        try:
            config = load_config(run.config_path)
            policy_scale = str(config["decision_learning_policy"]["rating_scale"]["version"])
        except (FileNotFoundError, KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail="Decision-learning policy unavailable") from exc
        if not submitted_scale or submitted_scale != policy_scale:
            raise HTTPException(status_code=422, detail="Unknown rating scale")
        source_scale = str(source.get("rating_scale_version") or "")
        if source_scale != submitted_scale:
            raise HTTPException(status_code=409, detail="Rating scale conflicts with source")
        source_fingerprint = str(source.get("source_stage_artifact_fingerprint") or "")
        if not submitted_source_fingerprint or submitted_source_fingerprint != source_fingerprint:
            raise HTTPException(status_code=409, detail="Decision feedback source is stale")
        source_alternatives = {
            str(row.get("alternative_id") or ""): row
            for row in source.get("alternatives") or []
            if isinstance(row, dict)
        }
        if alternative_id not in source_alternatives:
            raise HTTPException(status_code=404, detail="Decision alternative not found")
        if rating_raw:
            try:
                rating = RatingValue(int(rating_raw))
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=422, detail="Rating must be 1 through 5") from exc
            event_type = RatingEventType.SET_RATING
        else:
            rating = None
            event_type = RatingEventType.CLEAR_RATING
        created_at = datetime.datetime.now(datetime.timezone.utc)
        episode, alternatives = build_episode_records(source, created_at=created_at)
        event = DecisionRatingEvent(
            event_sequence=None,
            event_id=str(uuid.uuid4()),
            episode_id=episode.episode_id,
            alternative_id=alternative_id,
            event_type=event_type,
            rating=rating,
            rating_scale_version=submitted_scale,
            acted_by="local_operator",
            created_at=created_at,
        )
        try:
            _resolve_run_store(client=client).materialize_episode_and_append_rating(
                episode,
                alternatives,
                event,
            )
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail="Decision feedback persistence unsupported") from exc
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return RedirectResponse(
            url=_safe_decision_feedback_redirect_target(
                str(form.get("return_to") or ""),
                run_id=run_id,
            ),
            status_code=303,
        )
    @app.get("/admin/runs/{run_id}/tabs/enriched", response_class=HTMLResponse)
    def admin_run_detail_tab_enriched(
        request: Request,
        run_id: str,
        stage: str = "shortlisting",
        page: int = 1,
        page_size: int = 10,
        filter_name: str = "all",
        q: str = "",
        sort: str = "score_desc",
    ) -> HTMLResponse:
        run = require_run_or_404(run_id, detail="")
        page = _coerce_positive_int(page, default=1, minimum=1, maximum=10000)
        page_size = _coerce_positive_int(page_size, default=10, minimum=10, maximum=100)
        if sort not in {"score_desc", "title_asc"}:
            raise HTTPException(status_code=422, detail="sort must be score_desc or title_asc")
        selected_pipeline_outcomes = _normalize_pipeline_outcomes(
            request.query_params.getlist("pipeline_outcome")
        )
        context = _build_enriched_tab_context(
            run,
            run_id=run_id,
            client=client,
            stage=stage,
            filter_name=filter_name,
            query=q,
            sort=sort,
            pipeline_outcomes=selected_pipeline_outcomes,
            page=page,
            page_size=page_size,
        )
        return templates.TemplateResponse(
            request=request,
            name="run_detail_tab_enriched.html",
            context=context,
        )

    def _build_enriched_filtered_export_zip(
        request: Request,
        run_id: str,
        stage: str = "shortlisting",
        filter_name: str = "all",
        q: str = "",
        sort: str = "score_desc",
        job_title_include: list[str] | None = None,
        job_title_exclude: list[str] | None = None,
        include_enriched: bool = False,
        filename: str | None = None,
    ) -> Response:
        run = require_run_or_404(run_id, detail="")
        requested_pipeline_outcomes = _normalize_pipeline_outcomes(
            request.query_params.getlist("pipeline_outcome")
        )
        selected_pipeline_outcomes = _selected_enriched_pipeline_outcomes(
            request.query_params.getlist("pipeline_outcome")
        )
        normalized_title_include = normalize_title_keywords(job_title_include)
        normalized_title_exclude = normalize_title_keywords(job_title_exclude)
        run_store = _resolve_run_store(client=client)
        canonical_rows: Iterator[dict[str, Any]] | None = None
        canonical_selection_available = False
        if include_enriched:
            try:
                canonical_rows = run_store.iter_run_jobs_for_export(
                    run_id,
                    stage=stage,
                    result_bucket=filter_name,
                    search=q,
                    sort=sort,
                    job_title_include=normalized_title_include,
                    job_title_exclude=normalized_title_exclude,
                )
                canonical_selection_available = True
            except (AttributeError, RuntimeError):
                canonical_rows = []

        if canonical_selection_available:
            def iter_canonical_filtered_jobs() -> Iterator[dict[str, Any]]:
                for row in canonical_rows or ():
                    outcome_code = str(
                        row.get("outcome_code") or row.get("pipeline_status") or ""
                    ).strip()
                    if requested_pipeline_outcomes and outcome_code not in requested_pipeline_outcomes:
                        continue
                    yield row

            filtered_jobs = iter_canonical_filtered_jobs()
            outcomes_by_url: dict[str, dict[str, Any]] = {}
            filter_results_by_job_url: dict[str, dict[str, Any]] = {}
            selected_outcomes = list(requested_pipeline_outcomes)
        else:
            context = _build_enriched_tab_context(
                run,
                run_id=run_id,
                client=client,
                stage=stage,
                filter_name=filter_name,
                query=q,
                sort=sort,
                pipeline_outcomes=selected_pipeline_outcomes,
                page=1,
                page_size=50,
                include_all_rows=True,
            )
            filtered_jobs = [
                job
                for job in list(context.get("enriched_jobs") or [])
                if evaluate_title_filter(
                    job.get("title"),
                    include_keywords=normalized_title_include,
                    exclude_keywords=normalized_title_exclude,
                )["passed"]
            ]
            outcomes_by_url = dict(context.get("pipeline_outcomes_by_job_url") or {})
            filter_results_by_job_url = dict(context.get("filter_results_by_job_url") or {})
            selected_outcomes = list(context.get("enriched_selected_pipeline_outcomes") or [])

        dropped_rows: list[dict[str, str]] = []

        def iter_export_rows() -> Iterator[dict[str, Any]]:
            for job in filtered_jobs:
                job_url = str(job.get("job_url") or job.get("source_url") or job.get("jobUrl") or "").strip()
                if not job_url:
                    continue
                raw_job = job.get("source_snapshot") if isinstance(job.get("source_snapshot"), dict) else None
                if not isinstance(raw_job, dict) or not raw_job:
                    raw_job = _raw_job_from_run_input(run, job_url)
                if not isinstance(raw_job, dict):
                    dropped_rows.append({"job_url": job_url, "reason": "missing_raw_job"})
                    continue

                outcome_row = (
                    {
                        "status": str(job.get("outcome_code") or job.get("status") or "").strip(),
                        "pipeline_status": str(job.get("outcome_code") or job.get("status") or "").strip(),
                    }
                    if canonical_selection_available
                    else _lookup_row_by_lookup_key(outcomes_by_url, job)
                )
                pipeline_status = str(outcome_row.get("status") or "").strip()
                filter_row = (
                    {
                        "passed": (
                            True if str(job.get("result_bucket") or "") == "passed"
                            else False if str(job.get("result_bucket") or "") in {"rejected", "skipped"}
                            else None
                        )
                    }
                    if canonical_selection_available
                    else _lookup_row_by_lookup_key(filter_results_by_job_url, job)
                )
                passed = filter_row.get("passed")
                filter_status = "UNKNOWN"
                if passed is True:
                    filter_status = "PASS"
                elif passed is False:
                    filter_status = "REJECT"

                shortlist_status, scoring_status, final_top_n_status = _derived_pipeline_flags(pipeline_status)

                export_row = {
                    "schema_version": "rerun_input.v1",
                    "job_url": job_url,
                    "source_run_id": run_id,
                    "pipeline_outcome": pipeline_status,
                    "filter_status": filter_status,
                    "shortlist_status": shortlist_status,
                    "scoring_status": scoring_status,
                    "final_top_n_status": final_top_n_status,
                    "raw_job": raw_job,
                }
                if include_enriched:
                    export_row["enriched_job"] = job
                yield export_row

        if canonical_selection_available:
            export_row_iter = iter_export_rows()
            row_count = 0
        else:
            export_rows = list(iter_export_rows())
            if include_enriched:
                ordered_rows = _sort_enriched_rows(
                    [
                        {
                            **dict(row.get("enriched_job") or {}),
                            "job_url": row.get("job_url"),
                            "_export_index": index,
                        }
                        for index, row in enumerate(export_rows)
                    ],
                    sort,
                )
                export_rows = [
                    export_rows[int(row["_export_index"])]
                    for row in ordered_rows
                ]
            else:
                export_rows.sort(key=lambda row: str(row.get("job_url") or ""))
            export_row_iter = iter(export_rows)
            row_count = 0
        archive_fd, archive_name = tempfile.mkstemp(prefix=f"fitcv-{run_id}-", suffix=".zip")
        os.close(archive_fd)
        archive_path = Path(archive_name)
        try:
            with zipfile.ZipFile(archive_path, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
                checksum = hashlib.sha256()
                with archive.open("jobs.filtered.jsonl", mode="w") as jsonl_file:
                    for row in export_row_iter:
                        row_count += 1
                        line = (_json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
                        checksum.update(line)
                        jsonl_file.write(line)

                manifest = {
                    "schema_version": "rerun_export_manifest.v1",
                    "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "source_run_id": run_id,
                    "export_id": str(uuid.uuid4()),
                    "filters": {
                        "filter_name": str(filter_name or "all"),
                        "q": str(q or ""),
                        "pipeline_outcome": selected_outcomes,
                        "job_title_include": normalized_title_include,
                        "job_title_exclude": normalized_title_exclude,
                    },
                    "row_count": row_count,
                    "ordering": sort if include_enriched else "job_url_asc",
                    "jsonl_file": "jobs.filtered.jsonl",
                    "checksum_sha256": checksum.hexdigest(),
                    "warnings": dropped_rows,
                }
                archive.writestr(
                    "jobs.filtered.manifest.json",
                    _json.dumps(manifest, ensure_ascii=False, indent=2),
                )
        except Exception:
            archive_path.unlink(missing_ok=True)
            raise
        def stream_archive() -> Any:
            with archive_path.open("rb") as archive_file:
                while chunk := archive_file.read(1024 * 1024):
                    yield chunk

        return _TempFileStreamingResponse(
            stream_archive(),
            cleanup_path=archive_path,
            media_type="application/zip",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{filename or f"fitcv-run-{run_id}-filtered-export.zip"}"'
                )
            },
        )

    @app.get("/admin/runs/{run_id}/enriched/export-filtered.zip")
    def download_run_enriched_filtered_zip(
        request: Request,
        run_id: str,
        stage: str = "shortlisting",
        filter_name: str = "all",
        q: str = "",
    ) -> Response:
        return _build_enriched_filtered_export_zip(
            request=request,
            run_id=run_id,
            stage=stage,
            filter_name=filter_name,
            q=q,
        )

    @app.get("/admin/runs/{run_id}/tabs/jobs-input", response_class=HTMLResponse)
    def admin_run_detail_tab_jobs_input(request: Request, run_id: str) -> HTMLResponse:
        run = require_run_or_404(run_id, detail="")
        return templates.TemplateResponse(
            request=request,
            name="run_detail_tab_jobs_input.html",
            context={
                "run": run,
                "jobs_input_sources": _project_jobs_input_sources(run.jobs_input_manifest_json),
            },
        )

    @app.get("/admin/runs/{run_id}/tabs/profile", response_class=HTMLResponse)
    def admin_run_detail_tab_profile(request: Request, run_id: str) -> HTMLResponse:
        run = require_run_or_404(run_id, detail="")
        candidate_profile_pretty: str | None = None
        if run.candidate_profile_json:
            candidate_profile_pretty = pretty_json_string_or_fallback(run.candidate_profile_json)
        return templates.TemplateResponse(
            request=request,
            name="run_detail_tab_profile.html",
            context={
                "run": run,
                "candidate_profile_pretty": candidate_profile_pretty,
            },
        )


    @app.get("/admin/cvs/{version_id}/download")
    def download_cv(version_id: str):
        try:
            download = _resolve_run_store().get_cv_download(version_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail="CV artifact integrity mismatch") from exc
        if download is None:
            raise HTTPException(status_code=404, detail="CV not found")
        admin_tag = {
            "review_required": "-review-required",
            "not_validated": "-not-validated",
            "pdf_failed": "-pdf-failed",
        }.get(str(download.get("generation_status") or "").strip(), "")
        return Response(
            content=bytes(download["content"]),
            media_type="text/markdown",
            headers={"Content-Disposition": f'attachment; filename="cv_{version_id}{admin_tag}.md"'},
        )

    @app.get("/admin/runs/{run_id}/export.json")
    def download_run_results_json(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not _run_status_allows_export(run):
            raise HTTPException(status_code=409, detail="Run results export is only available for completed runs")
        if not run.results_export_json:
            raise HTTPException(status_code=404, detail="Run results export is not available for this run")
        export_payload = build_terminal_run_artifact_payloads(run_record=run, events=[]).get(
            "export.json",
            {"run_id": run.run_id, "results": []},
        )
        if isinstance(export_payload, dict) and isinstance(export_payload.get("results"), list):
            export_payload = {
                **export_payload,
                "results": [
                    _normalize_results_export_row(dict(row))
                    for row in export_payload["results"]
                    if isinstance(row, dict)
                ],
            }
        pretty_json = _json.dumps(
            export_payload,
            ensure_ascii=False,
            indent=2,
        )
        return Response(
            content=pretty_json,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-results.json"'},
        )

    @app.get("/admin/runs/{run_id}/hitl-review-audit.json")
    def download_run_hitl_review_audit_json(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not _run_status_allows_export(run):
            raise HTTPException(status_code=409, detail="HITL review audit export is only available for completed runs")
        if not run.cv_generation_debug_json:
            raise HTTPException(status_code=404, detail="HITL review audit export is not available for this run")
        payload = build_terminal_run_artifact_payloads(run_record=run, events=[]).get("hitl-review-audit.json")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=404, detail="HITL review audit export is not available for this run")
        return Response(
            content=_json.dumps(payload, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-hitl-review-audit.json"'},
        )

    @app.get("/admin/runs/{run_id}/cv-debug.json")
    def download_run_cv_debug_json(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not _run_status_allows_export(run):
            raise HTTPException(status_code=409, detail="CV debug export is only available for completed runs")
        if not run.cv_generation_debug_json:
            raise HTTPException(status_code=404, detail="CV debug export is not available for this run")
        normalized_payload = _normalized_cv_debug_payload_for_export(run)
        if not isinstance(normalized_payload, dict):
            raise HTTPException(status_code=404, detail="CV debug export is not available for this run")
        pretty_json = _json.dumps(normalized_payload, ensure_ascii=False, indent=2)
        return Response(
            content=pretty_json,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-cv-debug.json"'},
        )

    @app.get("/admin/runs/{run_id}/cv-generation-review-required.json")
    def download_run_cv_generation_review_required_json(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not _run_status_allows_export(run):
            raise HTTPException(status_code=409, detail="Review-required export is only available for completed runs")
        payload = _build_cv_generation_review_required_payload(run)
        if not isinstance(payload, dict):
            raise HTTPException(status_code=404, detail="Review-required export is not available for this run")
        return Response(
            content=_json.dumps(payload, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-cv-generation-review-required.json"'},
        )

    def _download_run_cv_generation_trace_response(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if run.status != RunStatus.SUCCEEDED:
            raise HTTPException(
                status_code=409,
                detail="CV generation trace export is only available for succeeded runs",
            )
        trace_payload = _load_run_cv_generation_trace_payload(run)
        if not isinstance(trace_payload, dict):
            trace_payload = _default_not_applicable_trace_payload(
                run=run,
                trace_name="cv_generation_trace",
            )
        if str(trace_payload.get("trace_status") or "").strip() == "not_applicable":
            raise HTTPException(status_code=404, detail="CV generation trace export is not available for this run")
        return Response(
            content=_json.dumps(trace_payload, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-cv-generation-trace.json"'},
        )

    @app.get("/admin/runs/{run_id}/cv-generation-trace.json")
    def download_run_cv_generation_trace_json(run_id: str) -> Response:
        return _download_run_cv_generation_trace_response(run_id)

    @app.get("/admin/runs/{run_id}/agentic-live-trace.json")
    def download_run_agentic_live_trace_json(run_id: str) -> Response:
        return _download_run_cv_generation_trace_response(run_id)

    @app.get("/admin/runs/{run_id}/cv-analysis-trace.json")
    def download_run_cv_analysis_trace_json(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if run.status != RunStatus.SUCCEEDED:
            raise HTTPException(
                status_code=409,
                detail="CV analysis trace export is only available for succeeded runs",
            )
        trace_payload = _load_run_cv_analysis_trace_payload(run)
        if not isinstance(trace_payload, dict):
            trace_payload = _default_not_applicable_trace_payload(
                run=run,
                trace_name="cv_analysis_trace",
            )
        if str(trace_payload.get("trace_status") or "").strip() == "not_applicable":
            raise HTTPException(status_code=404, detail="CV analysis trace export is not available for this run")
        return Response(
            content=_json.dumps(trace_payload, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-cv-analysis-trace.json"'},
        )

    @app.get("/admin/runs/{run_id}/stage-artifacts.json")
    def download_run_stage_transition_artifacts_json(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not run.stage_transition_artifacts_json:
            raise HTTPException(status_code=404, detail="Stage transition artifacts export is not available for this run")
        try:
            pretty_json = pretty_json_string(run.stage_transition_artifacts_json)
        except (_json.JSONDecodeError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=f"Stage transition artifacts JSON invalid: {exc}")
        return Response(
            content=pretty_json,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-stage-artifacts.json"'},
        )

    @app.get("/admin/runs/{run_id}/stage-artifacts/{stage_id}.json")
    def download_run_stage_transition_artifact_stage_json(run_id: str, stage_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        payload = _build_stage_slice_payload(run, stage_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="Stage artifact is not available for this run")
        return Response(
            content=_json.dumps(payload, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-{stage_id}.json"'},
        )

    @app.get("/admin/runs/{run_id}/artifacts.zip")
    def download_run_artifact_bundle_zip(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        artifact_files = _build_available_run_artifact_files(run)
        if run.status == RunStatus.SUCCEEDED:
            cv_versions = list_cvs_for_run(run_id, client=client)
            for cv in cv_versions:
                version_id = str(cv.get("version_id") or "").strip()
                if not version_id:
                    continue
                cv_markdown = get_cv_markdown(version_id, client=client)
                if not cv_markdown:
                    continue
                artifact_files.append(
                    RunArtifactFile(
                        filename=f"cv_{version_id}.md",
                        label=f"CV {version_id} Markdown",
                        href=f"/admin/cvs/{version_id}/download",
                        content=str(cv_markdown),
                        show_in_exports=False,
                    )
                )
        if not artifact_files:
            raise HTTPException(
                status_code=404,
                detail="No run artifacts are currently available for this run",
            )
        artifact_files.extend(
            [
                RunArtifactFile(
                    filename="global-skill-synonyms.yaml",
                    label="Global Skill Synonyms YAML",
                    href="/admin/synonyms/global.yaml",
                    content=_build_synonym_overlay_yaml(_load_global_skill_synonyms_map()),
                    show_in_exports=False,
                ),
                RunArtifactFile(
                    filename="global-domain-aliases.yaml",
                    label="Global Domain Aliases YAML",
                    href="/admin/synonyms/global-domain.yaml",
                    content="".join(
                        _render_yaml_top_level_mapping(
                            key="domain_alias_map",
                            mappings=_load_global_domain_alias_map(),
                        )
                    ),
                    show_in_exports=False,
                ),
                RunArtifactFile(
                    filename="global-role-family-aliases.yaml",
                    label="Global Role Family Aliases YAML",
                    href="/admin/synonyms/global-role-family.yaml",
                    content="".join(
                        _render_yaml_top_level_mapping(
                            key="role_family_alias_map",
                            mappings=_load_global_role_family_alias_map(),
                        )
                    ),
                    show_in_exports=False,
                ),
            ]
        )
        manifest = _build_run_artifact_bundle_manifest(run, artifact_files)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                "manifest.json",
                _json.dumps(manifest, ensure_ascii=False, indent=2),
            )
            for artifact in artifact_files:
                archive.writestr(artifact.filename, artifact.content)
        return Response(
            content=buffer.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-artifacts.zip"'},
        )

    @app.get("/admin/runs/{run_id}/settings-used.json")
    def download_run_settings_used_json(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if run.status != RunStatus.SUCCEEDED:
            raise HTTPException(status_code=409, detail="Settings-used export is only available for succeeded runs")
        if not run.settings_used_json:
            raise HTTPException(status_code=404, detail="Settings-used export is not available for this run")
        try:
            pretty_json = pretty_json_string(run.settings_used_json)
        except (_json.JSONDecodeError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=f"Settings-used JSON invalid: {exc}")
        return Response(
            content=pretty_json,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-settings-used.json"'},
        )

    @app.get("/admin/runs/{run_id}/mapping-suggestions.json")
    def download_run_mapping_suggestions_json(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not (_run_has_reached_stage(run, "enrich") and _run_has_stage_artifact(run, "enrich")):
            raise HTTPException(
                status_code=404,
                detail="Mapping suggestions export is not available until enrich has completed for this run",
        )
        if not run.mapping_suggestions_json:
            raise HTTPException(status_code=404, detail="Mapping suggestions export is not available for this run")
        try:
            pretty_json = pretty_json_string(run.mapping_suggestions_json)
        except (_json.JSONDecodeError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=f"Mapping suggestions JSON invalid: {exc}")
        return Response(
            content=pretty_json,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-mapping-suggestions.json"'},
        )

    @app.get("/admin/runs/{run_id}/synonym-proposals.json")
    def download_run_synonym_proposals_json(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not _run_has_reached_stage(run, "enrich"):
            raise HTTPException(
                status_code=404,
                detail="Synonym proposals export is not available until enrich has completed for this run",
            )
        if not run.synonym_proposals_json:
            raise HTTPException(status_code=404, detail="Synonym proposals export is not available for this run")
        try:
            pretty_json = pretty_json_string(run.synonym_proposals_json)
        except (_json.JSONDecodeError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=f"Synonym proposals JSON invalid: {exc}")
        return Response(
            content=pretty_json,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-synonym-proposals.json"'},
        )

    @app.get("/admin/runs/{run_id}/synonym-proposals-trace.json")
    def download_run_synonym_proposals_trace_json(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not _run_has_reached_stage(run, "enrich"):
            raise HTTPException(
                status_code=404,
                detail="Synonym proposals trace export is not available until enrich has completed for this run",
            )
        trace_payload = build_terminal_run_artifact_payloads(run_record=run, events=[]).get("synonym-proposals-trace.json")
        if not isinstance(trace_payload, dict):
            raise HTTPException(status_code=404, detail="Synonym proposals trace export is not available for this run")
        if str(trace_payload.get("trace_status") or "").strip() == "not_applicable":
            raise HTTPException(status_code=404, detail="Synonym proposals trace export is not applicable for this run")
        return Response(
            content=_json.dumps(trace_payload, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-synonym-proposals-trace.json"'},
        )

    @app.get("/admin/runs/{run_id}/synonym-suppression-diff.json")
    def download_run_synonym_suppression_diff_json(run_id: str) -> Response:
        run = get_run(run_id, client=client)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if not _run_has_reached_stage(run, "enrich"):
            raise HTTPException(
                status_code=404,
                detail="Synonym suppression diff export is not available until enrich has completed for this run",
            )
        payload = build_terminal_run_artifact_payloads(run_record=run, events=[]).get("synonym-suppression-diff.json")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=404, detail="Synonym suppression diff export is not available for this run")
        return Response(
            content=_json.dumps(payload, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="fitcv-run-{run_id}-synonym-suppression-diff.json"'},
        )

    @app.get("/admin/mapping-suggestions.json")
    def download_aggregate_mapping_suggestions_json() -> Response:
        runs = list_runs(
            client=client,
            limit=500,
            include_archived=True,
        )
        payload = _aggregate_mapping_suggestion_payloads(runs)
        return Response(
            content=_json.dumps(payload, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="fitcv-mapping-suggestions.json"'},
        )

    @app.get("/admin/synonym-proposals.json")
    def download_aggregate_synonym_proposals_json() -> Response:
        runs = list_runs(
            client=client,
            limit=500,
            include_archived=True,
        )
        payload = _aggregate_synonym_proposal_payloads(runs)
        return Response(
            content=_json.dumps(payload, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="fitcv-synonym-proposals.json"'},
        )





    def _apply_synonym_proposal_action_in_run(
        *,
        run: PipelineRun,
        payload: dict[str, Any],
        proposal_index: int,
        action: str,
        acted_by: str,
        note: str,
        persist: bool = True,
    ) -> dict[str, Any]:
        proposals = list(payload.get("proposals") or [])
        if proposal_index < 0 or proposal_index >= len(proposals):
            raise HTTPException(status_code=404, detail="Synonym proposal not found")
        proposal = proposals[proposal_index]
        if not isinstance(proposal, dict):
            raise HTTPException(status_code=404, detail="Synonym proposal not found")
        proposal_id = str(proposal.get("proposal_id") or "").strip()
        next_status = transition_synonym_proposal_status(
            str(proposal.get("proposal_status") or ""),
            action,
        )
        if not next_status:
            raise HTTPException(status_code=409, detail="Synonym proposal action is not valid for the current state")
        updated_proposal = dict(proposal)
        review_history = list(updated_proposal.get("review_history") or [])
        acted_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        review_history.append(
            {
                "action": action,
                "from_status": str(updated_proposal.get("proposal_status") or ""),
                "to_status": next_status,
                "acted_by": str(acted_by or "admin"),
                "acted_at": acted_at,
                "note": str(note or "").strip(),
            }
        )
        updated_proposal["proposal_status"] = next_status
        updated_proposal["review_history"] = review_history
        proposals[proposal_index] = updated_proposal
        payload["proposals"] = proposals
        updated_payload = dict(payload)
        updated_payload["proposals"] = proposals

        if not persist:
            return {
                "proposal_id": proposal_id,
                "run_id": run.run_id,
                "proposal_status": next_status,
                "persistence_status": "deferred",
                "degradation_reason": "",
            }

        persistence_status = _persist_synonym_proposal_payload(
            run=run,
            payload=updated_payload,
            acted_by=acted_by,
            note=note,
            event_stage="synonym_proposal_reviewed",
            event_message=f"Synonym proposal {proposal_id} {next_status}",
            event_payload={
                "proposal_id": proposal_id,
                "action": action,
                "proposal_status": next_status,
            },
        )
        return {
            "proposal_id": proposal_id,
            "run_id": run.run_id,
            "proposal_status": next_status,
            "persistence_status": persistence_status.get("persistence_status", "persisted"),
            "degradation_reason": persistence_status.get("degradation_reason", ""),
        }

    def _persist_synonym_proposal_payload(
        *,
        run: PipelineRun,
        payload: dict[str, Any],
        acted_by: str,
        note: str,
        event_stage: str,
        event_message: str,
        event_payload: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        proposals = [item for item in list(payload.get("proposals") or []) if isinstance(item, dict)]
        overlay_synonyms, proposal_ids = _approved_synonym_overlay_payload(proposals)
        if overlay_synonyms:
            effective_config = _load_run_effective_config_snapshot(run)
            overlay_yaml = _build_synonym_overlay_yaml(overlay_synonyms)
            updated_config = apply_runtime_skill_synonym_overlay(
                effective_config,
                overlay_synonyms,
                source="proposal_review",
                filename="approved-synonym-proposals.yaml",
                uploaded_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                raw_yaml=overlay_yaml,
            )
            runtime = dict(updated_config.get("skill_synonyms_runtime") or {})
            runtime["run_overlay_proposal_ids"] = proposal_ids
            updated_config["skill_synonyms_runtime"] = runtime
            update_run_effective_settings(
                run.run_id,
                _json.dumps(updated_config, ensure_ascii=False),
                client=client,
            )
        persistence_status = update_run_synonym_proposals(
            run.run_id,
            _json.dumps(payload, ensure_ascii=False),
            client=client,
        )
        payload_row = dict(event_payload or {})
        payload_row["acted_by"] = str(acted_by or "admin")
        payload_row["note"] = str(note or "").strip()
        append_event(
            RunEvent(
                run_id=run.run_id,
                event_id=str(uuid.uuid4()),
                stage=event_stage,
                level="info",
                message=event_message,
                created_at=datetime.datetime.now(datetime.timezone.utc),
                payload_json=_json.dumps(payload_row, ensure_ascii=False),
            ),
            client=client,
        )
        if persistence_status.get("persistence_status") not in {"persisted", "not_applicable"}:
            append_event(
                RunEvent(
                    run_id=run.run_id,
                    event_id=str(uuid.uuid4()),
                    stage="snapshot_persist_failed",
                    level="warning",
                    message=(
                        "synonym_proposals snapshot persistence failed: "
                        f"{persistence_status.get('degradation_reason') or persistence_status.get('persistence_status')}"
                    ),
                    created_at=datetime.datetime.now(datetime.timezone.utc),
                ),
                client=client,
            )
        return persistence_status

    def _apply_synonym_proposal_action(
        *,
        proposal_id: str,
        action: str,
        acted_by: str,
        note: str,
    ) -> dict[str, Any]:
        runs = list_runs(
            client=client,
            limit=500,
            include_archived=True,
        )
        located = _find_run_and_synonym_proposal(runs, proposal_id)
        if located is None:
            raise HTTPException(status_code=404, detail="Synonym proposal not found")
        run, payload, _proposal, idx = located
        return _apply_synonym_proposal_action_in_run(
            run=run,
            payload=payload,
            proposal_index=idx,
            action=action,
            acted_by=acted_by,
            note=note,
        )

    frontend_dist_dir = _resolve_frontend_dist_dir()
    frontend_assets_dir = frontend_dist_dir / "assets"
    if frontend_assets_dir.exists():
        from fastapi.staticfiles import StaticFiles

        app.mount(
            "/app/assets",
            StaticFiles(directory=str(frontend_assets_dir)),
            name="frontend_assets",
        )

    @app.get("/app", include_in_schema=False)
    @app.get("/app/{full_path:path}", include_in_schema=False)
    async def serve_app(full_path: str = "") -> Response:
        index_file = _resolve_frontend_dist_dir() / "index.html"
        if not index_file.is_file():
            return HTMLResponse(
                "<!doctype html><html><head><title>FitCV</title></head>"
                "<body><h1>FitCV Frontend</h1>"
                "<p>Frontend assets not built. Run npm run build in frontend/.</p></body></html>",
                status_code=503,
            )
        return HTMLResponse(
            index_file.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-cache"},
        )

    return app


def _run_to_dict(run: PipelineRun) -> dict:
    status = run_status_projection(run)
    return {
        "run_id": run.run_id,
        "status": run.status.value,
        "backend_status": run.status.value,
        "display_status": status["display_status"],
        "status_detail": getattr(run, "status_detail", None),
        "run_name": str(getattr(run, "run_name", None) or Path(run.jobs_path).stem),
        "run_mode": run.run_mode,
        "checkpoint_status": run.checkpoint_status,
        "next_stage": run.next_stage,
        "last_completed_stage": run.last_completed_stage,
        "completed_stages": list(run.completed_stages or []),
        "triggered_by": run.triggered_by,
        "jobs_path": run.jobs_path,
        "jobs_input_source": run.jobs_input_source,
        "jobs_input_manifest_json": run.jobs_input_manifest_json,
        "candidate_profile_source": run.candidate_profile_source,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "archived_at": run.archived_at.isoformat() if run.archived_at else None,
        "total_jobs": run.total_jobs,
        "passed_filter": run.passed_filter,
        "ranked": run.ranked,
        "cvs_generated": run.cvs_generated,
        "counts": {
            "total": int(run.total_jobs or 0),
            "passed": int(run.passed_filter or 0),
            "rejected": max(0, int(run.total_jobs or 0) - int(run.passed_filter or 0)),
            "cvs_generated": int(run.cvs_generated or 0),
        },
        "progress": {
            "completed": int(run.progress_completed or 0),
            "total": int(run.progress_total or run.total_jobs or 0),
        },
        "error_message": run.error_message,
        "error_stage": run.error_stage,
        "errors": {
            "code": run.error_stage,
            "message": run.error_message,
        },
        "warnings": _load_json_object(str(getattr(run, "warning_json", None) or "")),
        "partial_completion": bool(getattr(run, "partial_completion", False)),
        "capabilities": {
            "inspect": True,
            "cancel": can_cancel_run(run),
            "archive": can_archive_run(run),
            "unarchive": can_unarchive_run(run),
            "delete": can_unarchive_run(run),
            "export": int(run.total_jobs or 0) > 0,
        },
        "links": {},
        "queue_job_id": run.queue_job_id,
        "orchestration_backend": run.orchestration_backend,
        "orchestration_run_id": run.orchestration_run_id,
        "effective_settings_json": run.effective_settings_json,
        "settings_used_json": run.settings_used_json,
        "cv_generation_debug_json": run.cv_generation_debug_json,
        "stage_transition_artifacts_json": run.stage_transition_artifacts_json,
    }
