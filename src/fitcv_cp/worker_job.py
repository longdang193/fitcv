"""@meta
name: worker_job
type: module
domain: runtime
ownership: infrastructure
responsibility:
  - Module metadata placeholder for src.fitcv_cp.worker_job.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

import datetime
import hashlib
import json
import logging
import os
import re
import socket
import sqlite3
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

import yaml

from fitcv.candidate import (
    canonical_candidate_checksum,
    runtime_profile_value,
)
from fitcv.cv_generator import (
    build_markdown_render_proof_identity,
    build_render_proof_identity,
    final_artifact_acceptance_passes,
)
from fitcv.enrich import build_raw_job_fingerprint
from fitcv.evidence import (
    EXPERIENCE_EVIDENCE_POLICY_VERSION,
    build_evidence_projection,
    resolve_experience_evidence_mode,
)
from fitcv.config import (
    apply_runtime_skill_synonym_overlay,
    get_stage_runtime_concurrency,
    parse_skill_synonym_overlay_yaml,
)
from fitcv.late_stage_contract import (
    CV_DEBUG_ANALYSIS_OMISSION_STATUSES,
    CV_GENERATION_ATTEMPTED_STATUSES,
)
from fitcv.runtime_routing import build_runtime_routing_snapshot
from fitcv.reuse import build_reuse_decision
from fitcv.contracts import (
    MAPPING_SUGGESTIONS_SCHEMA_VERSION,
    STAGE_TRANSITION_ARTIFACTS_RUN_SCHEMA_VERSION,
    SETTINGS_USED_SCHEMA_VERSION,
)
from fitcv.pipeline import (
    PipelineCancelled,
    is_confirmed_screening_excluded,
    run_pipeline,
    store_reusable_stage_results,
)
from fitcv.ranking_contract import (
    SCORE_STATUS_VALID,
    build_ranking_cv_handoff,
    normalize_score_state,
    ranking_cv_handoff_sha256,
    validate_ranking_cv_handoff,
)
from fitcv.pipeline_contracts import (
    PIPELINE_STAGE_SEQUENCE,
    build_diagnostic_registry,
    normalize_diagnostic,
)
from fitcv.telemetry import (
    build_langfuse_trace_attributes,
    observe_span,
    set_span_attributes,
)
from fitcv_cp.backend_runtime import resolve_backend_runtime, resolve_backend_runtime_or_active, set_backend_runtime
from fitcv_cp.sqlite_store import (
    DatabaseSchemaIncompatibleError,
    append_event,
    claim_run_attempt,
    get_cv_pdf_download,
    apply_synonym_suggestion_action,
    commit_run_lifecycle_transition,
    get_events,
    get_run,
    get_run_cancellation_state,
    list_run_cv_generation_debug_snapshots,
    get_run_job,
    get_synonym_automation_checkpoint,
    ingest_synonym_suggestions,
    list_requirement_resolutions,
    list_run_job_ids_for_run,
    insert_cv_evaluation_row,
    insert_cv_review_event,
    list_cv_versions,
    list_runs,
    list_run_structured_jobs,
    persist_pipeline_snapshot,
    preflight_synonym_suggestion_automation,
    record_manual_cv_stage_result,
    record_synonym_automation_checkpoint,
    release_run_attempt,
    renew_run_attempt_lease,
    reserve_cv_regeneration,
    insert_cv_validation_quarantine,
    update_cv_evaluation,
    update_cv_version,
    update_run_checkpoint,
    update_run_progress,
    update_run_cv_generation_debug,
    update_run_mapping_suggestions,
    update_run_effective_settings,
    update_run_synonym_proposals,
    update_run_results_export,
    update_run_settings_used,
    update_run_stage_transition_artifacts,
    update_run_status,
    ensure_control_plane_database,
    resolve_candidate_profile_path,
    startup_control_plane_database,
    verify_run_attempt_ownership,
)
from fitcv_cp.run_attempt_store import record_run_attempt_failure_intent
from fitcv_cp.models import PipelineRun, RunEvent, RunStatus
from fitcv_cp.data_plane import data_plane_contract_payload
from fitcv_cp.env_defaults import load_dotenv_defaults
from fitcv_cp.run_artifact_mirror import persist_terminal_run_artifact_mirror
from fitcv_cp.synonym_proposals import (
    resolve_synonym_management_mode,
    build_synonym_proposals_payload,
    evaluate_synonym_triage_reuse,
    transition_synonym_proposal_status,
)
from fitcv_cp.synonym_policy_io import (
    compile_global_synonym_map,
    load_global_synonym_map,
    persist_global_synonym_map,
    replace_yaml_top_level_mapping_block,
    synonym_policy_error_reason,
)
from fitcv_cp.review_identity import ensure_review_item_id, is_review_resolution_pending
from fitcv_cp.retry_policy import classify_exception_for_retry
from fitcv_cp.run_artifact_contracts import (
    accepted_cv_artifact_event_v1,
    build_final_cv_evidence_envelope,
    encode_json_object,
    iso_or_none,
    decode_json_object_or_none,
    decode_json_object_or_raise,
    json_safe,
    normalized_run_mode,
    replay_context_payload,
    run_attempt_payload_v1,
    run_mode_label,
    require_payload_keys,
    verify_render_proof,
    stable_json_dumps,
    stable_sha256_fingerprint,
    string_or_none,
    _sanitized_render_acceptance,
)

from fitcv_cp.worker_run_support import (
    _auto_accept_ai_action_enabled_from_run_record,
    _build_mapping_suggestions_payload,
    _build_manual_checkpoint_payload,
    _build_settings_used_payload,
    _build_settings_used_payload_dict,
    _build_stage_transition_artifacts_payload,
    _build_stage_transition_artifacts_payload_dict,
    _effective_settings_payload_from_run_record,
    _effective_skill_synonyms_from_run_record,
    _synonym_management_mode_from_run_record,
    _synonym_propose_enabled_from_run_record,
    _triage_synonym_proposal_recommendation_builtin,
)

logger = logging.getLogger(__name__)

_MAX_DEBUG_MARKDOWN_CHARS = 4000
_MAX_DEBUG_TRACE_ATTEMPTS = 8
_SETTINGS_COMPATIBILITY_KEYS = {
    "vector_top_n",
    "rerank_top_n",
    "cv_generation_model",
    "prompt_version",
    "cv_max_pages",
    "required_cv_sections",
}


class AttemptOwnershipLostError(RuntimeError):
    """Raised when an active worker loses exclusive run-attempt ownership."""


def _resolve_worker_identity() -> tuple[str, int]:
    """Return a host+pid worker identifier and OS process ID."""
    pid = os.getpid()
    host = str(os.environ.get("HOSTNAME") or socket.gethostname() or "local").strip() or "local"
    return f"{host}:{pid}", pid


def _run_attempt_event_payload(
    *,
    attempt_id: str,
    status: str,
    owner_token: str | None = None,
    worker_pid: int | None = None,
    heartbeat_at: datetime.datetime | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Build a run_attempt.v1 payload enriched with ownership and heartbeat metadata."""
    payload = run_attempt_payload_v1(attempt_id=attempt_id, status=status, **kwargs)
    attempt = payload["attempt"]
    if owner_token:
        attempt["owner_token"] = owner_token
    if worker_pid is not None:
        attempt["worker_pid"] = worker_pid
    if heartbeat_at is not None:
        attempt["heartbeat_at"] = iso_or_none(heartbeat_at)
    return payload


class _AttemptLeaseController:
    """Own durable attempt claiming, independent heartbeat renewal, and fencing."""

    def __init__(
        self,
        *,
        run_id: str,
        attempt_id: str,
        owner_token: str,
        worker_id: str,
        worker_pid: int,
        queue_job_id: str | None,
        lease_seconds: float | int,
        database_path: Path | None,
        client: Any = None,
    ) -> None:
        self.run_id = run_id
        self.attempt_id = attempt_id
        self.owner_token = owner_token
        self.worker_id = worker_id
        self.worker_pid = worker_pid
        self.queue_job_id = queue_job_id
        self.lease_seconds = float(lease_seconds)
        self.database_path = database_path
        self.client = client
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._ownership_lost = threading.Event()
        self._ownership_lost_reason: str | None = None
        self._thread: threading.Thread | None = None
        self._claimed_in_sqlite = False
        self._released = False
        self._last_renew_monotonic = time.monotonic()

    @property
    def ownership_lost(self) -> bool:
        return self._ownership_lost.is_set()

    @property
    def ownership_lost_reason(self) -> str | None:
        return self._ownership_lost_reason

    def _sqlite_available(self) -> bool:
        return self.database_path is not None and self.database_path.exists()

    def _renew_interval_seconds(self) -> float:
        if self.lease_seconds <= 0:
            return 0.0
        return max(0.05, min(30.0, self.lease_seconds / 3.0))

    def claim(self, *, now: datetime.datetime | None = None) -> dict[str, Any]:
        if not self._sqlite_available():
            return {"claimed": True, "reason": "non_sqlite_fallback"}
        try:
            result = claim_run_attempt(
                run_id=self.run_id,
                attempt_id=self.attempt_id,
                owner_token=self.owner_token,
                worker_id=self.worker_id,
                worker_pid=self.worker_pid,
                queue_job_id=self.queue_job_id,
                lease_seconds=self.lease_seconds,
                now=now,
                database_path=self.database_path,
            )
        except (FileNotFoundError, DatabaseSchemaIncompatibleError):
            return {"claimed": True, "reason": "schema_fallback"}
        if result.get("claimed"):
            self._claimed_in_sqlite = True
            self._last_renew_monotonic = time.monotonic()
        else:
            self._ownership_lost_reason = str(result.get("reason") or "claim_rejected")
            self._ownership_lost.set()
        return result

    def start_heartbeat(self) -> None:
        interval = self._renew_interval_seconds()
        if interval <= 0 or not self._claimed_in_sqlite:
            return
        if self._thread is not None and self._thread.is_alive():
            return

        def _heartbeat_loop() -> None:
            while not self._stop_event.wait(interval):
                if not self.renew(force=True, liveness_source="worker_heartbeat"):
                    if self._ownership_lost.is_set():
                        return

        self._thread = threading.Thread(
            target=_heartbeat_loop,
            name=f"fitcv-attempt-lease-{self.attempt_id[:8]}",
            daemon=True,
        )
        self._thread.start()

    def stop_heartbeat(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def renew(
        self,
        *,
        force: bool = False,
        liveness_source: str = "worker_checkpoint",
    ) -> bool:
        if self._ownership_lost.is_set() or self.lease_seconds <= 0:
            return not self._ownership_lost.is_set()
        interval = self._renew_interval_seconds()
        with self._lock:
            if self._ownership_lost.is_set() or self._released:
                return not self._ownership_lost.is_set()
            now_monotonic = time.monotonic()
            if not force and (now_monotonic - self._last_renew_monotonic) < interval:
                return True
            renewed_at = datetime.datetime.now(datetime.timezone.utc)
            if self._claimed_in_sqlite and self._sqlite_available():
                try:
                    result = renew_run_attempt_lease(
                        run_id=self.run_id,
                        attempt_id=self.attempt_id,
                        owner_token=self.owner_token,
                        lease_seconds=self.lease_seconds,
                        now=renewed_at,
                        liveness_source=liveness_source,
                        database_path=self.database_path,
                    )
                except (sqlite3.Error, OSError) as exc:
                    logger.warning(
                        "[run_id=%s] Transient failure renewing attempt %s lease: %s",
                        self.run_id,
                        self.attempt_id,
                        exc,
                    )
                    return True
                if result.get("ownership_lost"):
                    self._ownership_lost_reason = str(result.get("reason") or "ownership_lost")
                    self._ownership_lost.set()
                    self._stop_event.set()
                    return False
                self._last_renew_monotonic = now_monotonic
                return True

            # Legacy/non-SQLite fallback retains event-based renewal.
            self._last_renew_monotonic = now_monotonic
            renewed_expires_at = renewed_at + datetime.timedelta(
                seconds=max(1, int(self.lease_seconds))
            )
            try:
                append_event(
                    RunEvent(
                        run_id=self.run_id,
                        event_id=str(uuid.uuid4()),
                        stage="run_attempt",
                        level="info",
                        message="Run attempt lease renewed",
                        created_at=renewed_at,
                        payload_json=json.dumps(
                            _run_attempt_event_payload(
                                attempt_id=self.attempt_id,
                                status=RunStatus.RUNNING.value,
                                rq_job_id=self.queue_job_id,
                                worker_id=self.worker_id,
                                worker_pid=self.worker_pid,
                                owner_token=self.owner_token,
                                heartbeat_at=renewed_at,
                                lease_started_at=renewed_at,
                                lease_expires_at=renewed_expires_at,
                            ),
                            ensure_ascii=False,
                        ),
                    ),
                    client=self.client,
                )
            except Exception as inner:
                logger.warning(
                    "[run_id=%s] Failed to renew run attempt lease: %s",
                    self.run_id,
                    inner,
                )
            return True

    def verify_ownership(self) -> bool:
        if self._ownership_lost.is_set():
            return False
        if not self._claimed_in_sqlite or not self._sqlite_available():
            return True
        try:
            result = verify_run_attempt_ownership(
                run_id=self.run_id,
                attempt_id=self.attempt_id,
                owner_token=self.owner_token,
                database_path=self.database_path,
            )
        except (sqlite3.Error, OSError) as exc:
            logger.warning(
                "[run_id=%s] Transient failure verifying attempt %s ownership: %s",
                self.run_id,
                self.attempt_id,
                exc,
            )
            return True
        if not result.get("owned"):
            self._ownership_lost_reason = str(result.get("reason") or "ownership_lost")
            self._ownership_lost.set()
            self._stop_event.set()
            return False
        return True

    def assert_owned(self) -> None:
        if not self.verify_ownership():
            raise AttemptOwnershipLostError(
                f"Run attempt {self.attempt_id} lost ownership ({self._ownership_lost_reason or 'unknown'})"
            )

    def lifecycle_fence_kwargs(self) -> dict[str, str]:
        if not self._claimed_in_sqlite:
            return {}
        return {
            "expected_attempt_id": self.attempt_id,
            "expected_owner_token": self.owner_token,
        }

    def release(
        self,
        status: str,
        *,
        now: datetime.datetime | None = None,
        diagnostic_code: str | None = None,
        diagnostic_message: str | None = None,
    ) -> dict[str, Any]:
        self.stop_heartbeat()
        with self._lock:
            if self._released:
                return {"released": True, "ownership_lost": self._ownership_lost.is_set()}
            if not self._claimed_in_sqlite or not self._sqlite_available():
                self._released = True
                return {"released": True, "ownership_lost": self._ownership_lost.is_set()}
            try:
                result = release_run_attempt(
                    run_id=self.run_id,
                    attempt_id=self.attempt_id,
                    owner_token=self.owner_token,
                    status=status,
                    now=now,
                    diagnostic_code=diagnostic_code,
                    diagnostic_message=diagnostic_message,
                    database_path=self.database_path,
                )
            except (sqlite3.Error, OSError) as exc:
                logger.warning(
                    "[run_id=%s] Failed to release attempt %s cleanly: %s",
                    self.run_id,
                    self.attempt_id,
                    exc,
                )
                return {"released": False, "ownership_lost": self._ownership_lost.is_set()}
            if result.get("ownership_lost"):
                self._ownership_lost_reason = str(result.get("reason") or "ownership_lost")
                self._ownership_lost.set()
            if result.get("released") or result.get("ownership_lost"):
                self._released = True
            return result


def _release_attempt_with_retry(
    lease_controller: _AttemptLeaseController,
    status: str,
    *,
    now: datetime.datetime | None = None,
    diagnostic_code: str | None = None,
    diagnostic_message: str | None = None,
    max_attempts: int = 3,
) -> dict[str, Any]:
    """Retry transient attempt-release failures so continuation/reconciliation is not blocked."""
    result: dict[str, Any] = {"released": False, "ownership_lost": False}
    for attempt in range(max(1, int(max_attempts))):
        result = lease_controller.release(
            status,
            now=now,
            diagnostic_code=diagnostic_code,
            diagnostic_message=diagnostic_message,
        )
        if result.get("released") or result.get("ownership_lost"):
            return result
        if attempt + 1 < max_attempts:
            time.sleep(0.05 * (attempt + 1))
    return result


def _load_requirement_resolutions(run: Any, profile: dict[str, Any]) -> list[dict[str, Any]]:
    candidate_profile_id = str(runtime_profile_value(profile, "candidate_profile_id") or "").strip()
    candidate_profile_revision = str(
        runtime_profile_value(profile, "candidate_profile_revision", runtime_profile_value(profile, "revision")) or ""
    ).strip()
    if not candidate_profile_id or not candidate_profile_revision:
        return []
    source_profile_fingerprint = str(
        build_evidence_projection(profile).get("fingerprint") or ""
    ).strip()
    if not source_profile_fingerprint:
        return []
    try:
        rows = list(
            list_requirement_resolutions(
                candidate_profile_id=candidate_profile_id,
                candidate_profile_revision=candidate_profile_revision,
                source_profile_fingerprint=source_profile_fingerprint,
            )
        )
        return [
            row
            for row in rows
            if isinstance(row, dict)
            and str(row.get("candidate_profile_id") or "").strip() == candidate_profile_id
            and str(row.get("candidate_profile_revision") or "").strip() == candidate_profile_revision
            and str(row.get("source_profile_fingerprint") or "").strip() == source_profile_fingerprint
            and str(row.get("resolution_key") or "").strip()
            and str(row.get("requirement_instance_id") or "").strip()
            and str(row.get("resolution_action") or "").strip()
            in {"RESOLVE_WITH_ANSWER", "CONFIRM_OMIT", "OVERRIDE_BLOCK"}
            and isinstance(row.get("resolution_payload") or {}, dict)
        ]
    except Exception as exc:
        logger.warning(
            "[run_id=%s] Failed to load requirement resolutions: %s",
            getattr(run, "run_id", None),
            exc,
        )
        return []


def _persist_resolution_reanalysis(
    *,
    run_id: str,
    job_url: str,
    analysis: dict[str, Any],
    generation: dict[str, Any],
    resolution_job_id: str,
) -> None:
    run = get_run(run_id)
    if run is None:
        return
    raw_payload = str(getattr(run, "cv_generation_debug_json", "") or "").strip()
    if not raw_payload:
        return
    try:
        payload = json.loads(raw_payload)
    except (TypeError, ValueError, json.JSONDecodeError):
        return
    if not isinstance(payload, dict):
        return
    try:
        candidate_profile = decode_json_object_or_raise(
            str(getattr(run, "candidate_profile_json", "{}") or "{}")
        )
        resolution_rows = _load_requirement_resolutions(run, candidate_profile)
    except (TypeError, ValueError, json.JSONDecodeError):
        resolution_rows = []
    resolution_by_key = {
        (
            str(item.get("requirement_instance_id") or "").strip(),
            str(item.get("resolution_key") or "").strip(),
        ): item
        for item in resolution_rows
        if isinstance(item, dict)
    }

    def apply_durable_resolution(item: dict[str, Any]) -> dict[str, Any]:
        resolution = resolution_by_key.get(
            (
                str(item.get("requirement_instance_id") or "").strip(),
                str(item.get("resolution_key") or "").strip(),
            )
        )
        if resolution is None:
            return item
        resolved = dict(item)
        resolved["resolution_id"] = resolution.get("resolution_id")
        resolved["resolution_action"] = resolution.get("resolution_action")
        resolved["resolution_payload"] = dict(resolution.get("resolution_payload") or {})
        resolved["resolution_status"] = "resolved"
        return resolved

    records_key = "debug_records" if isinstance(payload.get("debug_records"), list) else "cv_generation_debug_records"
    records = [dict(item) for item in list(payload.get(records_key) or []) if isinstance(item, dict)]
    normalized_job_url = str(job_url or "").strip()
    changed = False
    for record in records:
        if str(record.get("job_url") or "").strip() != normalized_job_url:
            continue
        preserved_review_item_id = record.get("review_item_id")
        previous_uncertainties = [
            dict(item)
            for item in list(record.get("uncertainties") or [])
            if isinstance(item, dict)
        ]
        refreshed_uncertainties = [
            apply_durable_resolution(dict(item))
            for item in list(analysis.get("uncertainties") or [])
            if isinstance(item, dict)
        ]
        refreshed_keys = {
            (
                str(item.get("uncertainty_id") or "").strip(),
                str(item.get("resolution_key") or "").strip(),
                str(item.get("requirement_instance_id") or "").strip(),
            )
            for item in refreshed_uncertainties
        }
        for previous_uncertainty in previous_uncertainties:
            resolved_uncertainty = apply_durable_resolution(previous_uncertainty)
            if (
                str(resolved_uncertainty.get("uncertainty_id") or "").strip(),
                str(resolved_uncertainty.get("resolution_key") or "").strip(),
                str(resolved_uncertainty.get("requirement_instance_id") or "").strip(),
            ) in refreshed_keys:
                continue
            if str(resolved_uncertainty.get("resolution_action") or resolved_uncertainty.get("resolution_status") or "").strip() in {"", "pending"}:
                continue
            refreshed_uncertainties.append(resolved_uncertainty)
        record.update({
            "status": "review_required",
            "analysis_input_fingerprint": analysis.get("analysis_input_fingerprint"),
            "analysis_input_components": dict(analysis.get("analysis_input_components") or {}),
            "requirement_coverage": list(analysis.get("requirement_coverage") or []),
            "experience_evidence_summary": dict(analysis.get("experience_evidence_summary") or {}),
            "uncertainties": refreshed_uncertainties,
            "evidence_payload": list(analysis.get("evidence_payload") or []),
            "evidence_used": list(analysis.get("evidence_used") or []),
            "content_plan": dict(generation.get("content_plan") or analysis.get("content_plan") or {}),
            "cv_generation_input_fingerprint": generation.get("cv_generation_input_fingerprint"),
            "cv_generation_input_components": dict(generation.get("cv_generation_input_components") or {}),
            "cv_generation_reuse_status": generation.get("cv_generation_reuse_status"),
            "markdown_full": generation.get("markdown_final"),
            "markdown_final": generation.get("markdown_final"),
            "structured_cv_final": generation.get("structured_cv_final"),
            "validation": generation.get("validation"),
            "render_item_provenance": generation.get("render_item_provenance"),
            "content_acceptance": generation.get("content_acceptance"),
            "final_artifact_acceptance": generation.get("final_artifact_acceptance"),
            "render_acceptance": generation.get("render_acceptance"),
            "page_fit_status": generation.get("page_fit_status"),
            "artifact_checksum": generation.get("artifact_checksum"),
            "trim_attempt_count": generation.get("trim_attempt_count"),
            "review_required_reason_code": generation.get("review_required_reason_code"),
            "resolution_reanalysis_job_id": resolution_job_id,
            "resolution_reanalysis_completed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        })
        if preserved_review_item_id:
            record["review_item_id"] = preserved_review_item_id
        changed = True
        break
    if changed:
        payload[records_key] = records
        update_run_cv_generation_debug(
            run_id,
            json.dumps(payload, ensure_ascii=False),
        )


def _cv_review_state(
    *,
    fit_classification: str | None,
    generation_status: str,
    has_content: bool,
) -> str:
    if fit_classification == "stretch" and has_content:
        return "stretch"
    if generation_status == "review_required" and has_content:
        return "manual_required"
    if generation_status == "generated" and has_content:
        return "approved"
    return "none"


def _cv_generation_renderer_identity(generation: dict[str, Any], config: dict[str, Any]) -> dict[str, Any] | None:
    structured_cv = generation.get("structured_cv_final")
    if isinstance(structured_cv, dict):
        return build_render_proof_identity(structured_cv, config)
    if generation.get("markdown_native") is True:
        return build_markdown_render_proof_identity(str(generation.get("markdown_final") or ""), config)
    return None



def _persist_cv_validation_quarantine_records(
    *,
    run_id: str,
    records: list[dict[str, Any]],
) -> None:
    """Persist validation-failed drafts without changing accepted projections."""
    for record in records:
        if str(record.get("status") or "").strip() != "validation_failed":
            continue
        structured = record.get("quarantined_structured_cv")
        if not isinstance(structured, dict):
            structured = None
        markdown = record.get("quarantined_markdown")
        markdown = str(markdown) if isinstance(markdown, str) and markdown.strip() else None
        availability = (
            "complete"
            if structured is not None and markdown is not None
            else "partial"
            if structured is not None or markdown is not None
            else "unavailable"
        )
        run_job_id = str(record.get("run_job_id") or "").strip() or None
        job_url = str(record.get("job_url") or "").strip() or None
        version_id = str(record.get("cv_version_id") or record.get("version_id") or "").strip() or None
        parent_version_id = str(
            record.get("parent_cv_version_id") or record.get("parent_version_id") or ""
        ).strip() or None
        attempt_count = max(int(record.get("attempt_count") or 1), 1)
        attempt_id = str(record.get("attempt_id") or "").strip() or (
            f"{run_job_id or job_url or run_id}:attempt:{attempt_count}"
        )
        fingerprints = {
            key: record.get(key)
            for key in (
                "cv_generation_input_fingerprint",
                "validation_evidence_fingerprint",
                "cv_generation_input_components",
                "result_contract_version",
                "final_artifact_contract_version",
                "diagnostic_schema_version",
            )
            if record.get(key) is not None
        }
        checksums = {
            "structured_cv_sha256": stable_sha256_fingerprint(structured) if structured is not None else None,
            "markdown_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest() if markdown is not None else None,
        }
        idempotency_key = str(record.get("quarantine_idempotency_key") or "").strip() or (
            f"cv-validation-quarantine:{run_id}:{job_url or run_job_id or 'unknown'}:"
            f"{version_id or attempt_id}:{stable_sha256_fingerprint(fingerprints)}"
        )
        quarantine_id = str(record.get("quarantine_id") or "").strip() or hashlib.sha256(
            idempotency_key.encode("utf-8")
        ).hexdigest()[:32]
        diagnostic_registry = record.get("diagnostic_registry")
        diagnostics = (
            list(diagnostic_registry.get("diagnostics") or [])
            if isinstance(diagnostic_registry, dict)
            else []
        )
        if not diagnostics and isinstance(record.get("error"), dict):
            diagnostics = [record["error"]]
        row = {
            "quarantine_id": quarantine_id,
            "run_id": run_id,
            "job_url": job_url,
            "attempt_id": attempt_id,
            "version_id": version_id,
            "parent_version_id": parent_version_id,
            "availability": availability,
            "structured_cv": structured,
            "markdown": markdown,
            "validation": record.get("validation") or record.get("validation_final"),
            "diagnostics": diagnostics,
            "fingerprints": fingerprints,
            "trace_ref": record.get("trace_id") or record.get("trace_ref"),
            "checksums": checksums,
            "idempotency_key": idempotency_key,
        }
        try:
            stored = insert_cv_validation_quarantine(row)
        except Exception as exc:
            persistence_error = {
                "stage": "persistence",
                "code": "quarantine_persistence_failed",
                "diagnostic_code": "quarantine_persistence_failed",
                "facts": {"availability": availability, "attempt_id": attempt_id},
                "message": str(exc),
            }
            record["diagnostic_registry"] = build_diagnostic_registry(
                [*diagnostics, persistence_error]
            )
            record["quarantine_persistence_status"] = "failed"
            record["quarantine_persistence_error"] = persistence_error
            record["submission_clearance"] = "blocked"
            continue
        record["quarantine_id"] = stored.get("quarantine_id") or quarantine_id
        record["quarantine_persistence_status"] = "persisted"
        record["quarantine_availability"] = availability
        record["submission_clearance"] = "blocked"


_NON_SKILL_MIN_SUPPORT_FOR_PROPOSAL = 2
_WINDOWS_ABSOLUTE_PATH_PATTERN = re.compile(r"^[A-Za-z]:[\\/]")

def _builtin_synonym_triage_runtime() -> dict[str, Any]:
    snapshot = build_runtime_routing_snapshot(
        provider="fitcv_builtin",
        model="synonym_triage_v1",
        base_url=None,
        wire_api="builtin",
        api_key="",
        default_provider="fitcv_builtin",
        default_model="synonym_triage_v1",
        default_wire_api="builtin",
    )
    snapshot["sleep_secs"] = 0.0
    snapshot["concurrency"] = 1
    return snapshot


def _stage_handoff_failure(summary: dict[str, Any]) -> dict[str, str] | None:
    for record in list(summary.get("cv_generation_debug_records") or []):
        if not isinstance(record, dict):
            continue
        error = record.get("error")
        if (
            isinstance(error, dict)
            and str(error.get("stage") or "").strip() == "ranking"
            and str(record.get("status") or "").strip() != "skipped_fit_gate"
            and not str(record.get("run_job_id") or record.get("job_url") or "").strip()
        ):
            return {
                "failure_code": str(error.get("code") or "ranking_handoff_invalid").strip(),
                "stage": "ranking",
            }
    stage_blocks = dict(
        dict(summary.get("stage_transition_artifacts") or {}).get("stages") or {}
    )
    cv_analysis = dict(stage_blocks.get("cv_analysis") or {})
    if str(cv_analysis.get("status") or "").strip() != "failed":
        return None
    decision_summary = dict(cv_analysis.get("decision_summary") or {})
    if int(decision_summary.get("handoff_contract_failed") or 0) <= 0:
        return None
    failure_code = str(decision_summary.get("failure_code") or "handoff_contract_failed").strip()
    return {"failure_code": failure_code, "stage": "cv_analysis"}


def _ranking_handoff_is_complete(block: dict[str, Any], expected_count: int) -> bool:
    handoff = block.get("ranking_cv_handoff")
    if not isinstance(handoff, dict) or str(handoff.get("status") or "").strip() != "complete":
        return False
    items = list(handoff.get("items") or [])
    if len(items) != expected_count:
        return False
    selected_identities = block.get("selected_ranking_identities")
    if not isinstance(selected_identities, list) or len(selected_identities) != expected_count:
        return False
    selected = [str(identity or "").strip() for identity in selected_identities]
    if any(not identity for identity in selected) or len(set(selected)) != expected_count:
        return False
    identities: set[str] = set()
    for item in items:
        if not isinstance(item, dict) or str(item.get("handoff_status") or "").strip() != "complete":
            return False
        try:
            canonical = validate_ranking_cv_handoff(item)
            fingerprint = ranking_cv_handoff_sha256(canonical)
        except (TypeError, ValueError):
            return False
        if str(item.get("handoff_fingerprint") or "") != fingerprint:
            return False
        identity = str(canonical.get("canonical_job_identity") or "").strip()
        if not identity or identity in identities:
            return False
        identities.add(identity)
    return identities == set(selected)


def _stage_technical_failure(summary: dict[str, Any]) -> dict[str, str] | None:
    stage_blocks = dict(
        dict(summary.get("stage_transition_artifacts") or {}).get("stages") or {}
    )
    generation_records = [
        record
        for record in list(summary.get("cv_generation_debug_records") or [])
        if isinstance(record, dict)
    ]
    failure_statuses = (
        "analysis_failed",
        "validation_failed",
        "generation_failed",
        "pdf_failed",
        "persistence_failed",
    )
    stage_sequence = PIPELINE_STAGE_SEQUENCE
    for stage_id in stage_sequence:
        if stage_id in {"ranking", "cv_analysis"}:
            handoff_failure = _stage_handoff_failure(summary)
            if handoff_failure is not None:
                return handoff_failure
        block = dict(stage_blocks.get(stage_id) or {})
        status = str(block.get("status") or "").strip()
        decision_summary = dict(block.get("decision_summary") or {})
        output_counts = dict(block.get("output_counts") or {})
        if stage_id == "cv_generation":
            shared_failure = next(
                (
                    record
                    for record in generation_records
                    if str(
                        (
                            (record.get("error") or {}).get("scope")
                            if isinstance(record.get("error"), dict)
                            else None
                        )
                        or record.get("failure_scope")
                        or ""
                    ).strip().lower() in {"global", "shared"}
                ),
                None,
            )
            if shared_failure is not None:
                error = dict(shared_failure.get("error") or {})
                code = str(error.get("code") or shared_failure.get("failure_code") or shared_failure.get("status") or "cv_generation_failed")
                return {"failure_code": code, "stage": stage_id}
            if status in {"failed", "partial"}:
                has_item_failure = any(
                    str(record.get("status") or "").strip().lower() in failure_statuses
                    for record in generation_records
                )
                if not has_item_failure:
                    failure_code = str(
                        decision_summary.get("shared_failure_code")
                        or decision_summary.get("failure_code")
                        or decision_summary.get("reason_code")
                        or "cv_generation_failed"
                    ).strip()
                    return {"failure_code": failure_code, "stage": stage_id}
            continue
        explicit_failure_code = next(
            (
                code
                for code in failure_statuses
                if int(output_counts.get(code) or output_counts.get(f"{code}_count") or 0) > 0
            ),
            None,
        )
        if explicit_failure_code is not None:
            return {"failure_code": explicit_failure_code, "stage": stage_id}
        decision_failure_code = str(
            decision_summary.get("failure_code") or decision_summary.get("reason_code") or ""
        ).strip()
        if decision_failure_code in failure_statuses:
            return {"failure_code": decision_failure_code, "stage": stage_id}
        if status in {"failed", "partial"}:
            if stage_id == "ranking" and status == "partial" and int(
                output_counts.get("ranked_jobs") or 0
            ) > 0:
                if _ranking_handoff_is_complete(
                    block,
                    int(output_counts.get("ranked_jobs") or 0),
                ):
                    # A partial ranking with a complete handoff is resumable;
                    # downstream stages own later failures.
                    continue
                return {"failure_code": "ranking_handoff_incomplete", "stage": stage_id}
            failure_code = str(
                decision_summary.get("failure_code")
                or decision_summary.get("reason_code")
                or explicit_failure_code
                or ("ranking_partial" if stage_id == "ranking" and status == "partial" else f"{stage_id}_failed")
            ).strip()
            return {"failure_code": failure_code, "stage": stage_id}
        if stage_id == "cv_generation":
            for record in generation_records:
                failure_code = str(record.get("status") or "").strip()
                if failure_code in failure_statuses:
                    return {"failure_code": failure_code, "stage": stage_id}
    return None


def _stage_deterministic_summary(
    *,
    stage_id: str,
    output_counts: dict[str, Any] | None,
) -> dict[str, Any]:
    counts = dict(output_counts or {})
    if stage_id == "cv_analysis":
        return {
            "source_stage": "cv_analysis",
            "stage_owned_subreason": "stage_summary",
            "deterministic_outcome": None,
            "outcome_counts": {
                "ready_for_generation": int(counts.get("ready_for_generation") or 0),
                "blocked_by_reranker_fit": int(counts.get("blocked_by_reranker_fit") or 0),
                "skipped_fit_gate": int(counts.get("skipped_fit_gate") or 0),
                "analysis_failed": int(counts.get("analysis_failed") or 0),
                "handoff_contract_failed": int(counts.get("handoff_contract_failed") or 0),
            },
        }
    if stage_id == "cv_generation":
        return {
            "source_stage": "cv_generation",
            "stage_owned_subreason": "stage_summary",
            "deterministic_outcome": None,
            "outcome_counts": {
                "accepted": int(counts.get("accepted") or 0),
                "review_required": int(counts.get("review_required") or 0),
                "validation_failed": int(counts.get("validation_failed") or 0),
                "generation_failed": int(counts.get("generation_failed") or 0),
                "persistence_failed": int(counts.get("persistence_failed") or 0),
            },
        }
    return {
        "source_stage": None,
        "stage_owned_subreason": None,
        "deterministic_outcome": None,
        "outcome_counts": {},
    }

def _policy_registry_version(config_payload: dict[str, Any] | None) -> str:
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
    raw = json.dumps(envelope, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def _resolve_run_replay_context(
    *,
    effective_config: dict[str, Any] | None,
    run_id: str,
) -> dict[str, Any]:
    cfg = dict(effective_config or {})
    runtime_inputs = dict(cfg.get("runtime_inputs") or {})
    replay = dict(runtime_inputs.get("replay_context") or {})
    replay_mode = str(replay.get("replay_mode") or "strict").strip().lower() or "strict"
    if replay_mode not in {"strict", "policy_replay", "stage_replay"}:
        replay_mode = "strict"
    return {
        "replay_mode": replay_mode,
        "replay_source_run_id": str(replay.get("replay_source_run_id") or run_id),
        "policy_registry_version": str(replay.get("policy_registry_version") or _policy_registry_version(cfg)),
        "policy_envelope_signature": str(replay.get("policy_envelope_signature") or _policy_envelope_signature(cfg)),
        "start_stage": str(replay.get("start_stage") or "").strip() or None,
        "stop_after_stage": str(replay.get("stop_after_stage") or "").strip() or None,
        "reused_stages": list(replay.get("reused_stages") or []),
        "executed_stages": list(replay.get("executed_stages") or []),
        "checkpoint_sha256": str(replay.get("checkpoint_sha256") or "").strip() or None,
    }


def _get_bq() -> None:
    return None

def _bounded_markdown_preview(markdown_text: str) -> str:
    preview = str(markdown_text or "")
    if len(preview) > _MAX_DEBUG_MARKDOWN_CHARS:
        return preview[:_MAX_DEBUG_MARKDOWN_CHARS] + "\n...[truncated]"
    return preview


def _load_ranking_cv_handoff_for_job(
    run: Any,
    job: dict[str, Any],
    replay_context: dict[str, Any] | None = None,
    *,
    allow_outside_cutoff_export_fallback: bool = False,
) -> dict[str, Any] | None:
    raw_payload = str(getattr(run, "stage_transition_artifacts_json", "") or "").strip()
    payload = decode_json_object_or_none(raw_payload) or {}
    artifacts = payload.get("artifacts") if isinstance(payload.get("artifacts"), dict) else payload
    stages = artifacts.get("stages") if isinstance(artifacts, dict) else None
    ranking = stages.get("ranking") if isinstance(stages, dict) else None
    handoff_block = ranking.get("ranking_cv_handoff") if isinstance(ranking, dict) else None
    if not isinstance(handoff_block, dict):
        handoff_block = None
    identity_values = {
        str(job.get(key) or "").strip()
        for key in ("canonical_job_identity", "job_identity", "raw_job_fingerprint", "job_url", "url")
        if str(job.get(key) or "").strip()
    }
    if not str(job.get("raw_job_fingerprint") or "").strip():
        job_url = str(job.get("job_url") or job.get("jobUrl") or job.get("url") or "").strip()
        if job_url:
            identity_values.add(build_raw_job_fingerprint(job)["fingerprint"])
    candidate_items = list(handoff_block.get("items") or []) if handoff_block else []
    if handoff_block and isinstance(handoff_block.get("outside_cutoff_items"), list):
        candidate_items.extend(handoff_block["outside_cutoff_items"])
    if not candidate_items:
        replay_map = dict((replay_context or {}).get("ranking_cv_handoffs_by_identity") or {})
        candidate_items = list(replay_map.values())
    for item in candidate_items:
        if not isinstance(item, dict):
            continue
        if str(item.get("canonical_job_identity") or "").strip() not in identity_values:
            continue
        try:
            canonical = validate_ranking_cv_handoff(item)
        except ValueError as exc:
            if (
                allow_outside_cutoff_export_fallback
                and str(exc) == "ranking_cv_handoff.job_qualifiers is required"
            ):
                reconstructed = _reconstruct_outside_cutoff_handoff_from_export(
                    run,
                    job,
                    ranking=ranking,
                )
                if reconstructed is not None:
                    return reconstructed
            raise
        if str(item.get("handoff_fingerprint") or "") != ranking_cv_handoff_sha256(canonical):
            raise ValueError("ranking_cv_handoff_fingerprint_mismatch")
        return {**canonical, "handoff_fingerprint": item["handoff_fingerprint"]}
    if allow_outside_cutoff_export_fallback:
        return _reconstruct_outside_cutoff_handoff_from_export(run, job, ranking=ranking)
    return None


def _find_export_row_for_job(
    run: Any,
    job: dict[str, Any],
) -> dict[str, Any] | None:
    raw_export = str(getattr(run, "results_export_json", "") or "").strip()
    export_payload = decode_json_object_or_none(raw_export) or {}
    results = export_payload.get("results")
    if not isinstance(results, list):
        return None
    identity_values = {
        str(job.get(key) or "").strip()
        for key in ("canonical_job_identity", "job_identity", "raw_job_fingerprint", "job_url", "source_url", "url")
        if str(job.get(key) or "").strip()
    }
    for row in results:
        if not isinstance(row, dict):
            continue
        row_identities = {
            str(row.get(key) or "").strip()
            for key in ("canonical_job_identity", "raw_job_fingerprint", "job_url", "source_job_url")
            if str(row.get(key) or "").strip()
        }
        if identity_values & row_identities:
            return row
    return None


def _reconstruct_outside_cutoff_handoff_from_export(
    run: Any,
    job: dict[str, Any],
    *,
    ranking: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    matched_row = _find_export_row_for_job(run, job)
    if matched_row is None:
        return None
    scores = dict(matched_row.get("scores") or {})
    merged_score = {**scores, **matched_row}
    score_state = normalize_score_state(merged_score)
    if score_state["score_status"] != SCORE_STATUS_VALID or score_state["ai_score"] is None:
        return None
    baseline_rank = (
        merged_score.get("baseline_rank")
        or merged_score.get("rank")
        or merged_score.get("final_rank")
    )
    if isinstance(baseline_rank, bool) or not isinstance(baseline_rank, int) or baseline_rank < 1:
        return None
    raw_fp = str(
        job.get("raw_job_fingerprint")
        or matched_row.get("raw_job_fingerprint")
        or ""
    ).strip()
    if not raw_fp:
        return None
    profile = decode_json_object_or_none(str(getattr(run, "candidate_profile_json", "") or "{}")) or {}
    profile_revision = str(
        profile.get("candidate_profile_revision")
        or runtime_profile_value(profile, "candidate_profile_revision")
        or profile.get("revision")
        or runtime_profile_value(profile, "revision")
        or ""
    ).strip()
    if not profile_revision and profile:
        profile_checksum = str(
            profile.get("checksum")
            or runtime_profile_value(profile, "checksum")
            or canonical_candidate_checksum(profile)
            or ""
        ).strip()
        if profile_checksum:
            profile_revision = f"checksum:{profile_checksum}"
    if not profile_revision:
        return None
    decision_summary = (
        dict((ranking or {}).get("stage_result", {}).get("evidence", {}).get("decision_summary", {}))
        if isinstance(ranking, dict)
        else {}
    )
    if not decision_summary and isinstance(ranking, dict):
        decision_summary = dict(ranking.get("decision_summary") or {})
    effective_cfg = decode_json_object_or_none(str(getattr(run, "effective_settings_json", "") or "{}")) or {}
    ranking_policy_version = str(
        decision_summary.get("ranking_policy_version")
        or (decision_summary.get("ranking_policy") or {}).get("policy_version")
        or (effective_cfg.get("ranking_policy") or {}).get("policy_version")
        or ""
    ).strip()
    ranking_order_version = str(decision_summary.get("ranking_order_version") or "").strip()
    ranking_contract_version = str(decision_summary.get("ranking_score_contract_version") or "ranking_score_v1").strip()
    if not ranking_policy_version or not ranking_order_version:
        return None
    source_provenance = {
        "stage": "ranking",
        "raw_job_fingerprint": raw_fp,
        "jd_reference": str(matched_row.get("job_url") or job.get("job_url") or ""),
        "ranking_contract_fingerprint": (
            scores.get("ranking_contract_fingerprint")
            or decision_summary.get("ranking_contract_fingerprint")
        ),
    }
    return build_ranking_cv_handoff(
        {
            "canonical_job_identity": str(job.get("canonical_job_identity") or raw_fp),
            "raw_job_fingerprint": raw_fp,
            "job_url": str(job.get("job_url") or matched_row.get("job_url") or ""),
            "job_qualifiers": {
                key: value
                for key, value in {
                    "title": job.get("title") or matched_row.get("job_title"),
                    "seniority": job.get("seniority") or matched_row.get("seniority"),
                    "job_family": job.get("job_family") or matched_row.get("job_family"),
                    "location_type": job.get("location_type") or matched_row.get("location_type"),
                }.items()
                if value not in (None, "")
            },
            "baseline_rank": baseline_rank,
            "baseline_fit": score_state["ai_score"],
            "ai_score": score_state["ai_score"],
            "score_status": SCORE_STATUS_VALID,
            "disposition": score_state["disposition"],
            "retry_eligible": score_state["retry_eligible"],
            "evidence_ids": list(job.get("evidence_ids") or []),
            "confirmed_gaps": list(job.get("confirmed_gaps") or []),
            "confirmed_unknowns": list(job.get("confirmed_unknowns") or []),
            "ranking_order_version": ranking_order_version,
            "ranking_policy_version": ranking_policy_version,
            "ranking_contract_version": ranking_contract_version,
        },
        candidate_profile_revision=profile_revision,
        source_provenance=source_provenance,
    )


def _run_langgraph_regeneration(
    *,
    run_job_id: str,
    target_record: dict[str, Any],
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    ranking_cv_handoff: dict[str, Any] | None,
    artifact_dir: Path,
    force_regenerate: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    from fitcv.pipeline import (
        _adapt_cv_workflow_result,
        _build_direct_cv_generation_inputs,
        _run_cv_workflow_generation,
    )

    target_manual = target_record.get("manual_selection")
    is_manual_selection = isinstance(target_manual, dict) and target_manual.get("selected") is True
    if ranking_cv_handoff is None and not is_manual_selection:
        raise ValueError("ranking_cv_handoff_missing")
    expected_run_job_id = str(run_job_id or "").strip()
    for source in (target_record, job):
        source_run_job_id = str(source.get("run_job_id") or "").strip()
        if source_run_job_id and expected_run_job_id and source_run_job_id != expected_run_job_id:
            raise ValueError("ranking_handoff_run_job_identity_conflict")
    job_snapshot = target_record.get("job_snapshot")
    ranked_job = {
        **target_record,
        **(dict(job_snapshot) if isinstance(job_snapshot, dict) else {}),
        **job,
    }
    if _manual_job_source_url(target_record) != _manual_job_source_url(job):
        raise ValueError("ranking_handoff_job_identity_conflict")
    if ranking_cv_handoff is not None:
        ranked_job.update(
            {
                "canonical_job_identity": ranking_cv_handoff.get("canonical_job_identity"),
                "job_qualifiers": ranking_cv_handoff.get("job_qualifiers"),
                "baseline_rank": ranking_cv_handoff.get("baseline_rank"),
                "final_rank": (
                    target_record.get("final_rank")
                    if "final_rank" in target_record
                    else ranking_cv_handoff.get("final_rank")
                ),
                "baseline_fit": ranking_cv_handoff.get("baseline_score"),
                "ai_score": ranking_cv_handoff.get("baseline_score"),
                "baseline_fit_label": target_record.get("fit_classification") or target_record.get("ranking_fit_label"),
                "score_status": ranking_cv_handoff.get("score_status"),
                "disposition": ranking_cv_handoff.get("disposition"),
                "retry_eligible": ranking_cv_handoff.get("retry_eligible"),
                "evidence_ids": ranking_cv_handoff.get("evidence_ids"),
                "confirmed_gaps": ranking_cv_handoff.get("confirmed_gaps"),
                "confirmed_unknowns": ranking_cv_handoff.get("confirmed_unknowns"),
                "ranking_order_version": ranking_cv_handoff.get("ranking_order_version"),
                "ranking_policy_version": ranking_cv_handoff.get("ranking_policy_version"),
                "ranking_contract_version": ranking_cv_handoff.get("ranking_contract_version"),
                "source_provenance": ranking_cv_handoff.get("source_provenance"),
                "candidate_profile_revision": ranking_cv_handoff.get("candidate_profile_revision"),
            }
        )
    if is_manual_selection:
        ranked_job["manual_selection"] = dict(target_manual)
    prepared, failures = _build_direct_cv_generation_inputs([ranked_job], profile, config)
    if failures or len(prepared) != 1:
        raise ValueError(str((failures[0] if failures else {}).get("code") or "ranking_handoff_invalid"))
    analysis = prepared[0]
    if ranking_cv_handoff is not None:
        supplied_handoff = dict(analysis.get("ranking_cv_handoff") or {})
        if ranking_cv_handoff_sha256(supplied_handoff) != ranking_cv_handoff_sha256(ranking_cv_handoff):
            raise ValueError("ranking_handoff_snapshot_conflict")
    workflow_result = _run_cv_workflow_generation(
        job=dict(analysis.get("job_snapshot") or {}),
        profile=profile,
        config=config,
        selected_evidence=list(analysis.get("evidence_used") or []),
        evidence_selection_summary=dict(analysis.get("evidence_selection_summary") or {}),
        requirement_context={
            "analysis_input_summary": dict(analysis.get("analysis_input_summary") or {}),
            "analysis_grounding": analysis.get("analysis_grounding"),
            "gap_summary": dict(analysis.get("gap_summary") or {}),
        },
        artifact_dir=artifact_dir / "prompt-first-workflow",
        force_regenerate=force_regenerate,
    )
    generation = _adapt_cv_workflow_result(
        workflow_result,
        fit_classification=str(analysis.get("fit_classification") or "skip"),
        selected_evidence=list(analysis.get("evidence_used") or []),
        gap_summary=dict(analysis.get("gap_summary") or {}),
    )
    analysis["run_job_id"] = run_job_id
    return analysis, generation

def _manual_job_source_url(job: Mapping[str, Any]) -> str:
    snapshot = job.get("source_snapshot") if isinstance(job.get("source_snapshot"), Mapping) else {}
    return str(
        job.get("job_url")
        or job.get("source_url")
        or job.get("jobUrl")
        or job.get("url")
        or snapshot.get("job_url")
        or snapshot.get("jobUrl")
        or snapshot.get("url")
        or ""
    ).strip()


def _valid_manual_rank(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _execute_single_job_stage7(
    *,
    run_id: str,
    job_url: str,
    actor: str,
    note: str | None,
    cv_version_id: str | None,
    parent_cv_version_id: str | None,
    idempotency_key: str | None,
    action_id: str | None,
    target_record_loader: Any,
    started_stage: str,
    started_message: str,
    succeeded_stage: str,
    succeeded_message: str,
    failed_stage: str,
    failed_message_prefix: str,
    requested_run_job_id: str | None = None,
    manual_selection: dict[str, Any] | None = None,
    allow_outside_cutoff_export_fallback: bool = False,
) -> None:
    load_dotenv_defaults()
    from fitcv_cp.reporter import (
        ProcessEventDeliveryLease,
        acquire_process_event_delivery_loop,
        release_process_event_delivery_loop,
    )

    delivery_lease: ProcessEventDeliveryLease | None = None
    runtime = resolve_backend_runtime()
    set_backend_runtime(runtime)
    if str(runtime.sqlite_path or "").strip():
        database_path = Path(runtime.sqlite_path)
        candidate_profile_path = resolve_candidate_profile_path()
        startup_control_plane_database(database_path, candidate_profile_path)
        ensure_control_plane_database(database_path, candidate_profile_path)
    client = None
    delivery_lease = acquire_process_event_delivery_loop(limit=20)
    now = datetime.datetime.now(datetime.timezone.utc)
    reserved_version_id: str | None = str(cv_version_id or "").strip() or None
    evaluation_id: str | None = None
    resolved_run_job_id = str(requested_run_job_id or "").strip() or None
    terminal_version_persisted = False
    lifecycle_phase = "generation"
    effective_manual_selection: dict[str, Any] | None = (
        dict(manual_selection) if isinstance(manual_selection, dict) else None
    )
    evaluation_succeeded = False

    append_event(
        RunEvent(
            run_id=run_id,
            event_id=str(uuid.uuid4()),
            stage=started_stage,
            level="info",
            message=started_message,
            created_at=now,
            payload_json=json.dumps(
                {
                    "run_job_id": resolved_run_job_id,
                    "job_url": job_url,
                    "actor": actor,
                    "note": note,
                    **({"manual_selection": manual_selection} if manual_selection else {}),
                },
                ensure_ascii=False,
            ),
        ),
        client,
    )
    try:
        run = get_run(run_id, client=client)
        if run is None:
            raise ValueError("run_not_found")
        normalized_job_url = str(job_url or "").strip()
        structured_jobs = [dict(item) for item in list_run_structured_jobs(run_id)]
        job = None
        if resolved_run_job_id:
            job = next(
                (item for item in structured_jobs if str(item.get("run_job_id") or "").strip() == resolved_run_job_id),
                None,
            )
        if job is None and normalized_job_url:
            job = next(
                (
                    item
                    for item in structured_jobs
                    if str(item.get("job_url") or item.get("jobUrl") or item.get("url") or "").strip()
                    == normalized_job_url
                ),
                None,
            )
        if job is None:
            raise ValueError("job_not_found")
        run_job_id = str(job.get("run_job_id") or "").strip()
        if not run_job_id:
            raise ValueError("run_job_id_missing")
        resolved_run_job_id = run_job_id
        profile = decode_json_object_or_raise(str(getattr(run, "candidate_profile_json", "") or "{}"))
        config = decode_json_object_or_raise(str(getattr(run, "effective_settings_json", "") or "{}"))
        config = dict(config)
        replay_context = dict(dict(config.get("runtime_inputs") or {}).get("replay_context") or {})
        resolutions = _load_requirement_resolutions(run, profile)
        if resolutions:
            config["_requirement_resolutions"] = resolutions
        ranking_cv_handoff = _load_ranking_cv_handoff_for_job(
            run,
            job,
            replay_context=replay_context,
            allow_outside_cutoff_export_fallback=allow_outside_cutoff_export_fallback,
        )
        target_record = target_record_loader(
            run=run,
            job=job,
            run_job_id=run_job_id,
            normalized_job_url=normalized_job_url,
            config=config,
            ranking_cv_handoff=ranking_cv_handoff,
        )
        effective_manual_selection = (
            dict(target_record["manual_selection"])
            if isinstance(target_record.get("manual_selection"), dict)
            else dict(manual_selection)
            if isinstance(manual_selection, dict)
            else None
        )
        input_snapshot = {
            "job": job,
            "profile": profile,
            "settings": config,
            **({"manual_selection": effective_manual_selection} if effective_manual_selection else {}),
        }
        normalized_key = str(idempotency_key or "").strip() or f"legacy:{run_id}:{normalized_job_url}"
        normalized_action_id = str(action_id or "").strip() or str(uuid.uuid4())
        reservation = reserve_cv_regeneration(
            run_job_id,
            version_id=str(cv_version_id or uuid.uuid4()),
            parent_cv_version_id=parent_cv_version_id,
            idempotency_key=normalized_key,
            action_id=normalized_action_id,
            input_snapshot=input_snapshot,
            source_profile_revision=stable_sha256_fingerprint(profile),
            source_settings_revision=stable_sha256_fingerprint(config),
        )
        reserved_version_id = str(reservation["version_id"])
        if bool(reservation.get("idempotent_replay")) and str(
            reservation.get("generation_status") or ""
        ) not in {"pending", "running"}:
            return
        update_cv_version(reserved_version_id, generation_status="running")
        evaluation_id = f"{reserved_version_id}:evaluation:1"
        insert_cv_evaluation_row(
            row={
                "cv_evaluation_id": evaluation_id,
                "cv_version_id": reserved_version_id,
                "status": "pending",
                "evaluator_id": "fitcv.cv_workflow.run_cv_workflow",
                "started_at": now.isoformat(),
                "is_current": True,
            }
        )
        update_cv_evaluation(evaluation_id, status="running")
        prior_fit_classification = str(
            target_record.get("fit_classification")
            or target_record.get("ranking_fit_label")
            or ""
        ).strip().lower()
        artifact_dir = Path("artifacts") / f"live_run_{run_id}" / "cv" / run_job_id
        artifact_dir.mkdir(parents=True, exist_ok=True)
        analysis, generation = _run_langgraph_regeneration(
            run_job_id=run_job_id,
            target_record=target_record,
            job=job,
            profile=profile,
            config=config,
            ranking_cv_handoff=ranking_cv_handoff,
            artifact_dir=artifact_dir,
            force_regenerate=not (
                bool(reservation.get("idempotent_replay"))
                and str(reservation.get("generation_status") or "") in {"pending", "running"}
            ),
        )
        render_acceptance = dict(generation.get("render_acceptance") or {})
        pdf_path_value = str(render_acceptance.get("artifact_pdf_path") or "").strip()
        from fitcv.cv_workflow.runtime import read_optional_pdf_artifact

        pdf_content = read_optional_pdf_artifact(pdf_path_value)
        fit_classification = str(
            analysis.get("fit_classification") or generation.get("fit_classification") or ""
        ).strip().lower()
        if fit_classification not in {"strong", "stretch", "skip"}:
            if prior_fit_classification in {"strong", "stretch", "skip"}:
                fit_classification = prior_fit_classification
        if fit_classification not in {"strong", "stretch", "skip"}:
            raise ValueError("fit_classification_missing")
        update_cv_evaluation(
            evaluation_id,
            status="succeeded",
            fit_classification=fit_classification,
            reason=json.dumps(analysis.get("gap_summary"), sort_keys=True)
            if analysis.get("gap_summary") is not None else None,
            evidence={
                "requirement_coverage": analysis.get("requirement_coverage") or [],
                "evidence_selection_summary": analysis.get("evidence_selection_summary") or {},
                "experience_evidence_summary": analysis.get("experience_evidence_summary") or {},
            },
        )
        evaluation_succeeded = True
        generation_status = {
            "accepted": "generated",
            "review_required": "review_required",
            "not_validated": "not_validated",
            "pdf_failed": "pdf_failed",
            "validation_failed": "validation_failed",
            "generation_failed": "generation_failed",
            "persistence_failed": "persistence_failed",
        }.get(str(generation.get("status") or ""), "generation_failed")
        markdown = str(generation.get("markdown_final") or "")
        content = markdown.encode("utf-8") if generation_status in {"generated", "review_required", "not_validated", "pdf_failed"} else None
        content_checksum = hashlib.sha256(content).hexdigest() if content is not None else None
        proof_verification = verify_render_proof(
            generation.get("render_acceptance"),
            content_checksum=content_checksum,
            artifact_bytes=pdf_content,
            expected_renderer_identity=(
                _cv_generation_renderer_identity(generation, config)
            ),
        )
        pdf_verified = bool(pdf_content and proof_verification.verified)
        pdf_status = (
            "generated"
            if pdf_verified
            else "failed"
            if content is not None
            else "pending"
        )
        pdf_error_code = None if pdf_verified or content is None else proof_verification.reason
        pdf_error_message = (
            None
            if pdf_verified or content is None
            else "PDF render proof is missing, incomplete, or does not match the Markdown artifact."
        )
        persisted_fit_classification = (
            str(analysis.get("fit_classification") or "").strip().lower()
            or (
                fit_classification
                if ranking_cv_handoff is not None or prior_fit_classification in {"strong", "stretch", "skip"}
                else ""
            )
            or None
        )
        review_state = _cv_review_state(
            fit_classification=persisted_fit_classification,
            generation_status=generation_status,
            has_content=content is not None,
        )
        submission_clearance = (
            "eligible"
            if generation_status == "generated"
            and review_state in {"none", "approved"}
            else "blocked"
        )
        final_cv_evidence = build_final_cv_evidence_envelope(
            artifact_version_id=reserved_version_id,
            content_checksum=content_checksum,
            stored_artifact_version_id=reserved_version_id,
            stored_content_checksum=content_checksum,
            run_job_id=run_job_id,
            trace_id=generation.get("trace_id"),
            render_acceptance=generation.get("render_acceptance"),
            artifact_bytes=pdf_content,
            expected_renderer_identity=(
                _cv_generation_renderer_identity(generation, config)
            ),
            trim_count=generation.get("trim_count", generation.get("trim_attempt_count", 0)),
            outcome=generation.get("outcome"),
            warnings=generation.get("warnings"),
        )
        if effective_manual_selection is not None:
            final_cv_evidence["manual_selection"] = {
                **effective_manual_selection,
                "cv_version_id": reserved_version_id,
            }
        termination_reason = str(generation.get("termination_reason") or "").strip()
        if termination_reason:
            final_cv_evidence["termination_reason"] = termination_reason
            final_cv_evidence["termination_context"] = {
                key: value
                for key, value in {
                    "reason": termination_reason,
                    "verdict": generation.get("verdict"),
                    "rounds_completed": generation.get("revision_count"),
                    "revision_count": generation.get("revision_count"),
                    "max_rounds": generation.get("revision_budget"),
                    "revision_budget": generation.get("revision_budget"),
                }.items()
                if value is not None
            }
        lifecycle_phase = "artifact_persistence"
        terminal_metadata = {
                "generator_id": "fitcv.cv_workflow.run_cv_workflow",
                "model_id": generation.get("model") or config.get("cv_generation_model"),
                "prompt_id": config.get("cv_generation_prompt_version") or config.get("cv_prompt_version"),
                "schema_id": generation.get("result_contract_version"),
                "fit_classification": persisted_fit_classification,
                "cv_generation_model": generation.get("model") or config.get("cv_generation_model"),
                "cv_prompt_version": config.get("cv_generation_prompt_version") or config.get("cv_prompt_version"),
                "cv_schema_version": generation.get("result_contract_version"),
                "cv_structured_json": generation.get("structured_cv_final"),
                "cv_generation_input_fingerprint": generation.get("cv_generation_input_fingerprint"),
                "cv_generation_reuse_status": generation.get("cv_generation_reuse_status"),
                "quality_warnings_json": final_cv_evidence,
                "pdf_status": pdf_status,
                "pdf_error_code": pdf_error_code,
                "pdf_error_message": pdf_error_message,
                "submission_clearance": submission_clearance,
                "pdf_filename": f"fitcv-cv-{reserved_version_id}.pdf" if pdf_content else None,
                "pdf_media_type": "application/pdf" if pdf_content else None,
                "pdf_content_length": len(pdf_content) if pdf_content is not None else None,
                "pdf_content_checksum": hashlib.sha256(pdf_content).hexdigest() if pdf_content is not None else None,
                "pdf_content_blob": pdf_content,
            }
        try:
            terminal = update_cv_version(
            reserved_version_id,
            generation_status=generation_status,
            content=content,
            metadata=terminal_metadata,
            error_code=(
                str((generation.get("error") or {}).get("code") or (generation.get("error") or {}).get("stage") or "")
                or None
            ),
            error_message=(str((generation.get("error") or {}).get("message") or "") or None),
        )
        except Exception:
            if pdf_content is None:
                raise
            terminal_metadata.update({
                "pdf_status": "failed",
                "pdf_error_code": "pdf_persistence_failed",
                "pdf_error_message": "Optional PDF persistence failed.",
                "pdf_filename": None,
                "pdf_media_type": None,
                "pdf_content_length": None,
                "pdf_content_checksum": None,
                "pdf_content_blob": None,
            })
            terminal = update_cv_version(
                reserved_version_id,
                generation_status=generation_status,
                content=content,
                metadata=terminal_metadata,
                error_code=(str((generation.get("error") or {}).get("code") or (generation.get("error") or {}).get("stage") or "") or None),
                error_message=(str((generation.get("error") or {}).get("message") or "") or None),
            )
        terminal_version_persisted = True
        lifecycle_phase = "lifecycle_persistence"
        if review_state != "none":
            insert_cv_review_event(
                row={
                    "review_event_id": str(uuid.uuid4()),
                    "cv_version_id": reserved_version_id,
                    "cv_evaluation_id": evaluation_id,
                    "from_state": "none",
                    "to_state": review_state,
                    "actor": "system",
                    "note": note,
                    "action_id": normalized_action_id,
                    "idempotency_key": normalized_key,
                    "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                }
            )
        if effective_manual_selection is not None:
            record_manual_cv_stage_result(
                run_id=run_id,
                run_job_id=run_job_id,
                status=generation_status,
                outcome_code=(
                    "manual_cv_generated"
                    if generation_status == "generated"
                    else f"manual_cv_{generation_status}"
                ),
                reason_code="manual_outside_top_n",
                manual_selection={
                    **effective_manual_selection,
                    "cv_version_id": reserved_version_id,
                },
                recommendation=persisted_fit_classification,
                experience_evidence_summary=analysis.get("experience_evidence_summary") or {},
            )
        if normalized_key.startswith("requirement-resolution:"):
            _persist_resolution_reanalysis(
                run_id=run_id,
                job_url=job_url,
                analysis=analysis,
                generation=generation,
                resolution_job_id=normalized_action_id,
            )
        generation_succeeded = generation_status in {"generated", "review_required", "not_validated", "pdf_failed"}
        append_event(
            RunEvent(
                run_id=run_id,
                event_id=str(uuid.uuid4()),
                stage=succeeded_stage if generation_succeeded else failed_stage,
                level="info" if generation_succeeded else "error",
                message=(
                    succeeded_message
                    if generation_succeeded
                    else f"{failed_message_prefix}: {generation_status}"
                ),
                created_at=datetime.datetime.now(datetime.timezone.utc),
                payload_json=json.dumps(
                    {
                        "run_job_id": run_job_id,
                        "job_url": job_url,
                        "actor": actor,
                        "note": note,
                        "cv_version_id": reserved_version_id,
                        "action_id": normalized_action_id,
                        "generation_status": terminal.get("generation_status"),
                        "content_checksum": terminal.get("content_checksum"),
                        "review_state": review_state,
                        **(
                            {
                                "error_code": (
                                    str((generation.get("error") or {}).get("code") or generation_status)
                                )
                            }
                            if not generation_succeeded
                            else {}
                        ),
                        **({"manual_selection": effective_manual_selection} if effective_manual_selection else {}),
                    },
                    ensure_ascii=False,
                ),
            ),
            client=client,
        )
    except Exception as exc:
        if terminal_version_persisted:
            manual_ctx = effective_manual_selection or manual_selection
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage=failed_stage,
                    level="error",
                    message=f"{failed_message_prefix}: lifecycle persistence failed: {exc}",
                    created_at=datetime.datetime.now(datetime.timezone.utc),
                    payload_json=json.dumps(
                        {
                            "run_job_id": resolved_run_job_id,
                            "job_url": job_url,
                            "actor": actor,
                            "note": note,
                            "cv_version_id": reserved_version_id,
                            "action_id": action_id,
                            "error": str(exc),
                            "error_code": "lifecycle_persistence_failed",
                            "lifecycle_unresolved": True,
                            **({"manual_selection": manual_ctx} if manual_ctx else {}),
                        },
                        ensure_ascii=False,
                    ),
                ),
                client=client,
            )
            raise
        failure_generation_status = (
            "persistence_failed" if lifecycle_phase == "artifact_persistence" else "generation_failed"
        )
        failure_error_code = (
            "artifact_persistence_failed"
            if lifecycle_phase == "artifact_persistence"
            else (
                "cv_regeneration_failed"
                if (effective_manual_selection or manual_selection) is None
                else "manual_cv_generation_failed"
            )
        )
        if evaluation_id is not None and not evaluation_succeeded:
            try:
                update_cv_evaluation(
                    evaluation_id,
                    status="failed",
                    error_code="provider_or_generation_failure",
                    error_message=str(exc),
                    retry_count=1,
                )
            except Exception:
                pass
        if reserved_version_id is not None:
            try:
                update_cv_version(
                    reserved_version_id,
                    generation_status=failure_generation_status,
                    error_code=failure_error_code,
                    error_message=str(exc),
                )
            except Exception:
                pass
        manual_ctx = effective_manual_selection or manual_selection
        if manual_ctx is not None and resolved_run_job_id is not None and reserved_version_id is not None:
            try:
                record_manual_cv_stage_result(
                    run_id=run_id,
                    run_job_id=resolved_run_job_id,
                    status=failure_generation_status,
                    outcome_code=(
                        "manual_cv_persistence_failed"
                        if failure_generation_status == "persistence_failed"
                        else "manual_cv_generation_failed"
                    ),
                    reason_code="manual_outside_top_n",
                    manual_selection={**manual_ctx, "cv_version_id": reserved_version_id},
                )
            except Exception:
                pass
        append_event(
            RunEvent(
                run_id=run_id,
                event_id=str(uuid.uuid4()),
                stage=failed_stage,
                level="error",
                message=f"{failed_message_prefix}: {exc}",
                created_at=datetime.datetime.now(datetime.timezone.utc),
                payload_json=json.dumps(
                    {
                        "run_job_id": resolved_run_job_id,
                        "job_url": job_url,
                        "actor": actor,
                        "note": note,
                        "cv_version_id": reserved_version_id,
                        "action_id": action_id,
                        "error": str(exc),
                        "error_code": (
                            failure_error_code
                            if lifecycle_phase == "artifact_persistence"
                            else str(exc) or failure_error_code
                        ),
                    },
                    ensure_ascii=False,
                ),
            ),
            client=client,
        )
        raise
    finally:
        release_process_event_delivery_loop(
            delivery_lease,
            final_drain=True,
            shutdown_deadline=time.monotonic() + 5.5,
        )
        from fitcv.llm_runtime import close_ranking_transport_pool

        close_ranking_transport_pool()


def execute_cv_regenerate_once(
    *,
    run_id: str,
    job_url: str,
    actor: str = "admin",
    note: str | None = None,
    cv_version_id: str | None = None,
    parent_cv_version_id: str | None = None,
    idempotency_key: str | None = None,
    action_id: str | None = None,
) -> None:
    def _load_review_target(
        *,
        run: Any,
        job: dict[str, Any],
        run_job_id: str,
        normalized_job_url: str,
        config: dict[str, Any],
        ranking_cv_handoff: dict[str, Any] | None,
    ) -> dict[str, Any]:
        del job, run_job_id, config, ranking_cv_handoff
        raw_payload = str(getattr(run, "cv_generation_debug_json", "") or "").strip()
        if not raw_payload:
            raise ValueError("missing_cv_generation_debug")
        payload = decode_json_object_or_raise(raw_payload)
        records_key = "debug_records" if isinstance(payload.get("debug_records"), list) else "cv_generation_debug_records"
        records = payload.get(records_key)
        if not isinstance(records, list):
            raise ValueError("missing_debug_records")
        for item in records:
            if not isinstance(item, dict):
                continue
            if str(item.get("job_url") or "").strip() != normalized_job_url:
                continue
            if str(item.get("status") or "").strip() != "review_required":
                continue
            return item
        raise ValueError("review_required_record_not_found")

    _execute_single_job_stage7(
        run_id=run_id,
        job_url=job_url,
        actor=actor,
        note=note,
        cv_version_id=cv_version_id,
        parent_cv_version_id=parent_cv_version_id,
        idempotency_key=idempotency_key,
        action_id=action_id,
        target_record_loader=_load_review_target,
        started_stage="cv_regenerate_once_started",
        started_message="Regenerate-once worker started",
        succeeded_stage="cv_regenerate_once_succeeded",
        succeeded_message="Regenerate-once worker completed",
        failed_stage="cv_regenerate_once_failed",
        failed_message_prefix="Regenerate-once worker failed",
    )


def execute_manual_cv_generation(
    *,
    run_id: str,
    run_job_id: str,
    job_url: str,
    reason: str,
    actor: str = "admin",
    cv_version_id: str | None = None,
    idempotency_key: str | None = None,
    action_id: str | None = None,
) -> None:
    normalized_reason = str(reason or "").strip()
    selected_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    initial_selection = {
        "selected": True,
        "trigger": "manual_outside_top_n",
        "reason": normalized_reason,
        "actor": str(actor or "admin").strip() or "admin",
        "selected_at": selected_at,
        "outside_final_top_n": True,
    }

    def _load_manual_target(
        *,
        run: Any,
        job: dict[str, Any],
        run_job_id: str,
        normalized_job_url: str,
        config: dict[str, Any],
        ranking_cv_handoff: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if not normalized_reason:
            raise ValueError("manual_selection_reason_required")
        matched_export = _find_export_row_for_job(run, job)
        try:
            hydrated_job = get_run_job(run_id, run_job_id)
        except Exception:
            hydrated_job = None
        screening_candidate = {
            **(hydrated_job if isinstance(hydrated_job, dict) else {}),
            **job,
            **(
                {"reject_reasons": list(matched_export.get("reject_reasons") or [])}
                if isinstance(matched_export, dict)
                and matched_export.get("reject_reasons")
                and not job.get("reject_reasons")
                else {}
            ),
        }
        snapshot = screening_candidate.get("source_snapshot") if isinstance(screening_candidate.get("source_snapshot"), dict) else {}
        if is_confirmed_screening_excluded(screening_candidate, snapshot=snapshot):
            raise ValueError("manual_selection_screening_ineligible")

        accepted_snapshot_manual: dict[str, Any] = {}
        target_version_id = str(cv_version_id or "").strip()
        if target_version_id:
            try:
                existing_versions = list_cv_versions(run_job_id) or []
            except Exception:
                existing_versions = []
            for ver in existing_versions:
                if isinstance(ver, dict) and str(ver.get("version_id") or "").strip() == target_version_id:
                    candidate_manual = ver.get("manual_selection")
                    if not isinstance(candidate_manual, dict):
                        decoded_snap = decode_json_object_or_none(str(ver.get("input_snapshot_json") or "")) or {}
                        candidate_manual = decoded_snap.get("manual_selection")
                    if isinstance(candidate_manual, dict):
                        accepted_snapshot_manual = dict(candidate_manual)
                    break

        snapshot_cutoff = accepted_snapshot_manual.get("configured_final_top_n")
        if not isinstance(snapshot_cutoff, bool) and isinstance(snapshot_cutoff, int) and snapshot_cutoff >= 1:
            final_top_n = snapshot_cutoff
        else:
            final_top_n = int((config.get("pipeline") or {}).get("final_top_n", 15))

        snapshot_final_rank = accepted_snapshot_manual.get("final_rank")
        if "final_rank" in accepted_snapshot_manual:
            final_rank = snapshot_final_rank
        elif "final_rank" in job:
            final_rank = job.get("final_rank")
        elif matched_export is not None:
            export_scores = dict(matched_export.get("scores") or {})
            if "final_rank" in export_scores:
                final_rank = export_scores.get("final_rank")
            elif "final_rank" in matched_export:
                final_rank = matched_export.get("final_rank")
            elif "rank" in matched_export:
                final_rank = matched_export.get("rank")
            else:
                final_rank = None
        elif ranking_cv_handoff is not None and "final_rank" in ranking_cv_handoff:
            final_rank = ranking_cv_handoff.get("final_rank")
        elif ranking_cv_handoff is not None:
            final_rank = None
        else:
            final_rank = None

        if ranking_cv_handoff is not None:
            if str(ranking_cv_handoff.get("score_status") or "") != SCORE_STATUS_VALID:
                raise ValueError("manual_selection_invalid_ai_score")
            baseline_score = ranking_cv_handoff.get("baseline_score")
            baseline_rank = ranking_cv_handoff.get("baseline_rank")
            if baseline_score is None or (
                baseline_rank is not None and _valid_manual_rank(baseline_rank) is None
            ):
                raise ValueError("manual_selection_ranking_state_invalid")
            if _valid_manual_rank(final_rank) is None:
                raise ValueError("manual_selection_rank_unavailable")
            if final_rank <= final_top_n:
                raise ValueError("manual_selection_not_outside_cutoff")
            if "baseline_rank" in accepted_snapshot_manual:
                persisted_baseline_rank = _valid_manual_rank(accepted_snapshot_manual.get("baseline_rank"))
            elif "baseline_rank" in job:
                persisted_baseline_rank = _valid_manual_rank(job.get("baseline_rank"))
            else:
                persisted_baseline_rank = _valid_manual_rank(baseline_rank)
            manual_meta = {
                **initial_selection,
                **{
                    key: value
                    for key, value in accepted_snapshot_manual.items()
                    if key in {"selected_at", "actor", "reason", "trigger", "selected", "outside_final_top_n"}
                    and value is not None
                },
                "configured_final_top_n": final_top_n,
                "baseline_rank": persisted_baseline_rank,
                "final_rank": final_rank,
                "ai_score": baseline_score,
                "score_status": SCORE_STATUS_VALID,
            }
            return {
                "run_job_id": run_job_id,
                "job_url": str(job.get("job_url") or job_url or "").strip(),
                "baseline_rank": persisted_baseline_rank,
                "final_rank": final_rank,
                "ai_score": baseline_score,
                "baseline_fit": baseline_score,
                "score_status": SCORE_STATUS_VALID,
                "manual_selection": manual_meta,
            }

        url_val = str(job.get("job_url") or job.get("source_url") or job_url or "").strip()
        canonical_id = str(
            job.get("canonical_job_identity")
            or job.get("job_identity")
            or job.get("raw_job_fingerprint")
            or snapshot.get("canonical_job_identity")
            or snapshot.get("job_identity")
            or snapshot.get("raw_job_fingerprint")
            or url_val
            or ""
        ).strip()
        if not url_val or not canonical_id:
            raise ValueError("manual_selection_identity_unavailable")
        export_scores = dict((matched_export or {}).get("scores") or {})
        export_has_ranked_baseline = isinstance(export_scores.get("baseline_rank"), int) and not isinstance(
            export_scores.get("baseline_rank"), bool
        )
        if final_rank is None and export_has_ranked_baseline:
            raise ValueError("manual_selection_rank_unavailable")
        if final_rank is not None:
            if isinstance(final_rank, bool) or not isinstance(final_rank, int) or final_rank < 1:
                raise ValueError("manual_selection_rank_unavailable")
            if final_rank <= final_top_n:
                raise ValueError("manual_selection_not_outside_cutoff")

        score_state = normalize_score_state(job)
        has_valid_score = score_state["score_status"] == SCORE_STATUS_VALID and score_state["ai_score"] is not None
        raw_baseline_rank = accepted_snapshot_manual.get("baseline_rank")
        if isinstance(raw_baseline_rank, bool) or not isinstance(raw_baseline_rank, int):
            raw_baseline_rank = job.get("baseline_rank")
            if isinstance(raw_baseline_rank, bool) or not isinstance(raw_baseline_rank, int):
                raw_baseline_rank = None
        manual_meta = {
            **initial_selection,
            **{
                key: value
                for key, value in accepted_snapshot_manual.items()
                if key in {"selected_at", "actor", "reason", "trigger", "selected", "outside_final_top_n"}
                and value is not None
            },
            "configured_final_top_n": final_top_n,
            "baseline_rank": raw_baseline_rank,
            "final_rank": final_rank,
            "ai_score": score_state["ai_score"] if has_valid_score else None,
            "score_status": score_state["score_status"] or "unscored",
            "unranked": True,
        }
        return {
            "run_job_id": run_job_id,
            "job_url": url_val,
            "canonical_job_identity": canonical_id,
            "baseline_rank": raw_baseline_rank,
            "final_rank": final_rank,
            "ai_score": score_state["ai_score"] if has_valid_score else None,
            "baseline_fit": score_state["ai_score"] if has_valid_score else None,
            "score_status": score_state["score_status"] or "unscored",
            "manual_selection": manual_meta,
        }

    _execute_single_job_stage7(
        run_id=run_id,
        job_url=job_url,
        actor=actor,
        note=normalized_reason or None,
        cv_version_id=cv_version_id,
        parent_cv_version_id=None,
        idempotency_key=idempotency_key,
        action_id=action_id,
        target_record_loader=_load_manual_target,
        started_stage="cv_manual_generation_started",
        started_message="Manual Stage 7 CV generation worker started",
        succeeded_stage="cv_manual_generation_succeeded",
        succeeded_message="Manual Stage 7 CV generation worker completed",
        failed_stage="cv_manual_generation_failed",
        failed_message_prefix="Manual Stage 7 CV generation worker failed",
        requested_run_job_id=run_job_id,
        manual_selection=initial_selection if normalized_reason else None,
        allow_outside_cutoff_export_fallback=True,
    )




def _run_cancelled_event(run_id: str, message: str) -> RunEvent:
    return RunEvent(
        run_id=run_id,
        event_id=str(uuid.uuid4()),
        stage="run_cancelled",
        level="warning",
        message=message,
        created_at=datetime.datetime.now(datetime.timezone.utc),
    )


def _snapshot_persist_failed_event(run_id: str, snapshot_name: str, message: str) -> RunEvent:
    return RunEvent(
        run_id=run_id,
        event_id=str(uuid.uuid4()),
        stage="snapshot_persist_failed",
        level="warning",
        message=f"{snapshot_name} snapshot persistence failed: {message}",
        created_at=datetime.datetime.now(datetime.timezone.utc),
    )


def _append_degraded_snapshot_persistence_warning(
    *,
    run_id: str,
    snapshot_name: str,
    persistence_status: dict[str, str] | None,
    client: Any,
) -> None:
    status = dict(persistence_status or {})
    if status.get("persistence_status") in {"persisted", "not_applicable", ""}:
        return
    append_event(
        _snapshot_persist_failed_event(
            run_id,
            snapshot_name,
            str(status.get("degradation_reason") or status.get("persistence_status") or "unknown_degradation"),
        ),
        client,
    )


class JobsInputIntegrityError(RuntimeError):
    pass


def _resolve_run_path(path_value: str, *, config_path: str | None = None) -> Path:
    path = Path(str(path_value or "").strip())
    if not path.is_absolute():
        base_path = (
            Path(config_path).resolve().parent
            if str(config_path or "").strip()
            else Path.cwd()
        )
        path = base_path / path
    return path.resolve()


def _verify_jobs_input_projection(
    run_record: Any,
    jobs_path: str,
    *,
    config_path: str | None = None,
) -> None:
    contract_version = getattr(run_record, "run_input_contract_version", None)
    snapshot_value = getattr(run_record, "jobs_input_json", None)
    if not isinstance(snapshot_value, str) or not snapshot_value:
        if contract_version == "managed_v1":
            raise JobsInputIntegrityError("managed run input snapshot is missing")
        return

    persisted_path_value = getattr(run_record, "jobs_path", None)
    if not isinstance(persisted_path_value, str) or not persisted_path_value.strip():
        raise JobsInputIntegrityError("persisted run projection path is missing")
    persisted_path = _resolve_run_path(persisted_path_value, config_path=config_path)
    queued_path = _resolve_run_path(jobs_path, config_path=config_path)
    if persisted_path != queued_path:
        raise JobsInputIntegrityError("queued jobs_path does not match persisted run projection")

    snapshot_bytes = snapshot_value.encode("utf-8")
    snapshot_digest = hashlib.sha256(snapshot_bytes).hexdigest()
    manifest_value = getattr(run_record, "jobs_input_manifest_json", None)
    if not isinstance(manifest_value, str):
        raise JobsInputIntegrityError("jobs input manifest is missing")
    try:
        manifest = json.loads(manifest_value)
    except json.JSONDecodeError as exc:
        raise JobsInputIntegrityError("jobs input manifest is invalid JSON") from exc
    if not isinstance(manifest, dict) or manifest.get("canonical_sha256") != snapshot_digest:
        raise JobsInputIntegrityError("jobs input manifest digest does not match snapshot")
    try:
        projection_bytes = persisted_path.read_bytes()
    except OSError as exc:
        raise JobsInputIntegrityError("jobs input projection is missing or unreadable") from exc
    if projection_bytes != snapshot_bytes:
        raise JobsInputIntegrityError("jobs input projection bytes do not match snapshot")


def _estimate_jobs_count_from_input(jobs_path: str) -> int:
    try:
        payload = json.loads(Path(jobs_path).read_text(encoding="utf-8"))
    except Exception:
        return 0
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        jobs = payload.get("jobs")
        if isinstance(jobs, list):
            return len(jobs)
    return 0


def _build_results_export_payload(
    *,
    run_id: str,
    run_record: Any,
    effective_config: dict[str, Any] | None,
    summary: dict[str, Any],
    export_results: list[dict[str, Any]],
    finished_at: datetime.datetime,
    replay_context: dict[str, Any],
    terminal_status: RunStatus | str = RunStatus.SUCCEEDED,
) -> str:
    diagnostic_support = {
        "late_stage_reuse_snapshots": json_safe(summary.get("late_stage_reuse_snapshots") or {}),
    }
    stage_result_summary: dict[str, Any] = {}
    stage_transition_artifacts = dict(summary.get("stage_transition_artifacts") or {})
    stage_blocks = dict(stage_transition_artifacts.get("stages") or {})
    for stage_id, block in stage_blocks.items():
        if not isinstance(block, dict):
            continue
        stage_result = dict(block.get("stage_result") or {})
        trace_context = dict(stage_result.get("trace_context") or {})
        deterministic_summary = _stage_deterministic_summary(
            stage_id=str(stage_id),
            output_counts=dict(block.get("output_counts") or {}),
        )
        stage_result_summary[str(stage_id)] = {
            "status": str(block.get("status") or ""),
            "decision": json_safe(stage_result.get("decision") or {}),
            "policy_version": str(stage_result.get("policy_version") or ""),
            "trace_context": {
                "trace_id": str(trace_context.get("trace_id") or ""),
                "span_id": str(trace_context.get("span_id") or ""),
                "parent_span_id": str(trace_context.get("parent_span_id") or ""),
            },
            "source_stage": deterministic_summary["source_stage"],
            "deterministic_outcome": deterministic_summary["deterministic_outcome"],
            "stage_owned_subreason": deterministic_summary["stage_owned_subreason"],
            "outcome_counts": deterministic_summary["outcome_counts"],
        }
    normalized_export_results: list[dict[str, Any]] = []
    for row in export_results:
        normalized_row = dict(row)
        nested_scores = normalized_row.get("scores")
        score_source = {
            **(dict(nested_scores) if isinstance(nested_scores, dict) else {}),
            **normalized_row,
        }
        score_state = normalize_score_state(score_source)
        normalized_row.update(score_state)
        normalized_export_results.append(normalized_row)
    payload = {
        "run_id": run_id,
        "results_schema_version": "results_job_ledger_v4",
        "schema_version": "results_job_ledger_v4",
        "status": terminal_status.value if isinstance(terminal_status, RunStatus) else str(terminal_status),
        "triggered_by": string_or_none(getattr(run_record, "triggered_by", "")) or "",
        "run_mode": normalized_run_mode(getattr(run_record, "run_mode", None)),
        "run_mode_label": run_mode_label(getattr(run_record, "run_mode", None)),
        "created_at": iso_or_none(getattr(run_record, "created_at", None)),
        "started_at": iso_or_none(getattr(run_record, "started_at", None)),
        "finished_at": finished_at.isoformat(),
        "jobs_path": string_or_none(getattr(run_record, "jobs_path", "")) or "",
        "jobs_input_source": string_or_none(getattr(run_record, "jobs_input_source", None)),
        "candidate_profile_source": string_or_none(getattr(run_record, "candidate_profile_source", None)),
        "summary": {
            "total_jobs": int(summary.get("total_jobs", 0)),
            "passed_filter": int(summary.get("passed_filter", 0)),
            "ranked": int(summary.get("ranked", 0)),
            "cvs_generated": int(summary.get("cvs_generated", 0)),
        },
        "stage_result_summary": stage_result_summary,
        "data_plane": data_plane_contract_payload(effective_config),
        "replay_context": replay_context_payload(replay_context=replay_context, run_id=run_id),
        "results": json_safe(normalized_export_results),
    }
    candidate_profile: dict[str, Any] = {}
    candidate_profile_raw = getattr(run_record, "candidate_profile_json", None)
    if isinstance(candidate_profile_raw, dict):
        candidate_profile = candidate_profile_raw
    elif str(candidate_profile_raw or "").strip():
        try:
            decoded_profile = json.loads(str(candidate_profile_raw))
        except (TypeError, ValueError, json.JSONDecodeError):
            decoded_profile = None
        if isinstance(decoded_profile, dict):
            candidate_profile = decoded_profile
    if diagnostic_support["late_stage_reuse_snapshots"]:
        payload["diagnostic_support"] = diagnostic_support
    require_payload_keys(
        payload,
        required_keys={"run_id", "schema_version", "created_at", "replay_context"},
        context="results_export_payload",
    )
    return encode_json_object(payload)


def _resolve_worker_reuse_jobs(
    *,
    run_id: str,
    run_record: Any,
    checkpoint_payload: dict[str, Any] | None,
    jobs_path: str | None,
    ai_top_n: int,
) -> list[dict[str, Any]]:
    candidate_limit = max(1, int(ai_top_n))

    def bounded_mappings(value: Any) -> list[dict[str, Any]]:
        copied: list[dict[str, Any]] = []
        if not isinstance(value, list):
            return copied
        for item in value:
            if not isinstance(item, Mapping):
                continue
            copied.append(dict(item))
            if len(copied) >= candidate_limit:
                break
        return copied

    if isinstance(checkpoint_payload, Mapping):
        shortlist = checkpoint_payload.get("shortlist")
        if isinstance(shortlist, list) and shortlist:
            return bounded_mappings(shortlist)
        enriched = checkpoint_payload.get("enriched")
        if isinstance(enriched, list) and enriched:
            return bounded_mappings(enriched)
    try:
        structured = list_run_structured_jobs(run_id)
        if isinstance(structured, list) and structured:
            return bounded_mappings(structured)
    except Exception:
        pass
    raw_jobs_json = getattr(run_record, "jobs_input_json", None) if run_record is not None else None
    if isinstance(raw_jobs_json, list) and raw_jobs_json:
        return bounded_mappings(raw_jobs_json)
    if isinstance(raw_jobs_json, str) and raw_jobs_json.strip():
        try:
            decoded = json.loads(raw_jobs_json)
            if isinstance(decoded, list) and decoded:
                return bounded_mappings(decoded)
        except Exception:
            pass
    # A path is only a locator, not evidence that these bytes belong to this run.
    # Indexed reuse must miss when the current run's durable job snapshot is absent.
    return []


def _resolve_compatibility_reuse_snapshots(
    *,
    checkpoint_container: Mapping[str, Any] | None = None,
    checkpoint_payload: Mapping[str, Any] | None = None,
    effective_config: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return compatibility reuse snapshots supplied by checkpoint or replay inputs without speculative lookups."""
    runtime_inputs = (
        effective_config.get("runtime_inputs")
        if isinstance(effective_config, Mapping)
        else None
    )
    replay_inputs = (
        runtime_inputs.get("replay_context")
        if isinstance(runtime_inputs, Mapping)
        else None
    )
    for container in (checkpoint_payload, checkpoint_container, replay_inputs, runtime_inputs):
        if not isinstance(container, Mapping):
            continue
        for key in ("late_stage_reuse_snapshots", "reuse_snapshots"):
            candidate = container.get(key)
            if isinstance(candidate, Mapping):
                return dict(candidate)
    return None


def _build_cv_generation_debug_payload(
    *,
    run_id: str,
    run_record: Any,
    summary: dict[str, Any],
    finished_at: datetime.datetime,
    effective_config: dict[str, Any] | None = None,
    terminal_status: RunStatus | str = RunStatus.SUCCEEDED,
) -> str:
    failure_statuses = {
        "validation_failed",
        "generation_failed",
        "pdf_failed",
        "persistence_failed",
    }

    def _safe_provider_diagnostics(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        safe: dict[str, Any] = {}
        for key in ("request_id", "payload_fingerprint"):
            item = value.get(key)
            if item is not None:
                safe[key] = str(item)[:128]
        status = value.get("status")
        if isinstance(status, int) and not isinstance(status, bool):
            safe["status"] = status
        return safe or None

    def _safe_failure_error(record: dict[str, Any]) -> dict[str, Any] | None:
        raw_error = record.get("error") or record.get("error_summary")
        if not isinstance(raw_error, dict):
            raw_error = {}
        code = str(
            raw_error.get("code")
            or raw_error.get("diagnostic_code")
            or raw_error.get("failure_code")
            or record.get("error_code")
            or record.get("status")
            or "generation_failed"
        ).strip()
        raw_facts = raw_error.get("facts") if isinstance(raw_error.get("facts"), dict) else {}
        safe_facts: dict[str, Any] = {}
        for key in ("diagnostic_ref", "detail_length", "exception_type", "field", "expected_type", "observed_type", "attempt_count", "occurrence_id"):
            value = raw_facts.get(key)
            if value is None:
                continue
            if key == "diagnostic_ref":
                if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{16}", value):
                    safe_facts[key] = value
                continue
            if key in {"detail_length", "attempt_count"}:
                if isinstance(value, int) and not isinstance(value, bool):
                    safe_facts[key] = max(0, value)
                continue
            if key == "occurrence_id":
                if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value):
                    safe_facts[key] = value
                continue
            safe_facts[key] = str(value)[:128]
        raw_source = raw_error.get("source")
        source = (
            raw_source
            if isinstance(raw_source, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", raw_source)
            else "cv_generation"
        )
        diagnostic = normalize_diagnostic(
            code=code,
            source=source,
            facts=safe_facts,
        )
        return {
            "stage": str(raw_error.get("stage") or "cv_generation")[:64],
            "code": diagnostic["code"],
            "diagnostic_code": diagnostic["diagnostic_code"],
            "source": diagnostic["source"],
            "facts": diagnostic["facts"],
        }

    def _sanitize_failure_record(record: dict[str, Any]) -> dict[str, Any]:
        status = str(record.get("status") or "").strip().lower()
        if status not in failure_statuses:
            sanitized_record = dict(record)
            if "render_acceptance" in sanitized_record:
                sanitized_record["render_acceptance"] = _sanitized_render_acceptance(
                    sanitized_record.get("render_acceptance")
                )
            if sanitized_record.get("render_proof_status") not in {"verified", "failed"}:
                sanitized_record.pop("render_proof_status", None)
            if sanitized_record.get("render_proof_rejection_reason") not in {
                "missing_proof", "incomplete_proof", "markdown_hash_mismatch",
                "missing_pdf_bytes", "pdf_hash_mismatch", "renderer_identity_mismatch",
                "render_check_failed", "page_check_failed", "visibility_check_failed",
                None,
            }:
                sanitized_record.pop("render_proof_rejection_reason", None)
            return sanitized_record
        allowed_fields = {
            "job_url", "run_job_id", "status", "resolution_status", "review_item_id",
            "cv_version_id", "generated_at", "accepted_at", "finalized_at",
            "content_checksum", "cv_generation_input_fingerprint", "trace_id",
            "page_fit_status", "render_acceptance", "render_proof_rejection_reason",
            "ranking_fit_label", "reranker_fit_label", "error", "error_summary",
            "cv_generation_trace",
            "failure_diagnostic",
        }
        if status == "validation_failed":
            # Validation failures retain the generated draft for operator review.
            allowed_fields.add("markdown_final")
        sanitized = {key: record[key] for key in allowed_fields if key in record}
        safe_error = _safe_failure_error(record)
        if safe_error is not None:
            sanitized["error"] = safe_error
            sanitized["error_summary"] = safe_error
        raw_diagnostic = record.get("failure_diagnostic")
        if isinstance(raw_diagnostic, dict):
            safe_diagnostic: dict[str, Any] = {}
            for key, pattern in (
                ("stage", r"[A-Za-z0-9_.:-]{1,64}"),
                ("code", r"[A-Za-z0-9_.-]{1,100}"),
                ("source", r"[A-Za-z0-9_.:-]{1,64}"),
                ("diagnostic_ref", r"[0-9a-f]{16}"),
                ("exception_type", r"[A-Za-z_][A-Za-z0-9_.]{0,63}"),
            ):
                value = raw_diagnostic.get(key)
                if isinstance(value, str) and re.fullmatch(pattern, value):
                    safe_diagnostic[key] = value
            occurrence_id = str(raw_diagnostic.get("occurrence_id") or "")
            if re.fullmatch(r"[0-9a-f]{32}", occurrence_id):
                safe_diagnostic["occurrence_id"] = occurrence_id
            attempt_count = raw_diagnostic.get("attempt_count")
            if isinstance(attempt_count, int) and not isinstance(attempt_count, bool):
                safe_diagnostic["attempt_count"] = max(0, attempt_count)
            provider = raw_diagnostic.get("provider")
            if isinstance(provider, dict):
                safe_provider = {
                    key: str(provider[key])[:128]
                    for key in ("request_id", "payload_fingerprint")
                    if isinstance(provider.get(key), str)
                }
                if isinstance(provider.get("status"), int) and not isinstance(provider.get("status"), bool):
                    safe_provider["status"] = provider["status"]
                if safe_provider:
                    safe_diagnostic["provider"] = safe_provider
            sanitized["failure_diagnostic"] = safe_diagnostic
        if "render_acceptance" in sanitized:
            sanitized["render_acceptance"] = _sanitized_render_acceptance(
                sanitized.get("render_acceptance")
            )
        if sanitized.get("render_proof_status") not in {"verified", "failed"}:
            sanitized.pop("render_proof_status", None)
        if sanitized.get("render_proof_rejection_reason") not in {
            "missing_proof", "incomplete_proof", "markdown_hash_mismatch",
            "missing_pdf_bytes", "pdf_hash_mismatch", "renderer_identity_mismatch",
            "render_check_failed", "page_check_failed", "visibility_check_failed", None,
        }:
            sanitized.pop("render_proof_rejection_reason", None)
        sanitized.pop("error_message", None)
        trace = record.get("cv_generation_trace")
        if isinstance(trace, dict):
            safe_trace: dict[str, Any] = {}
            for key in (
                "trace_id", "trace_status", "attempt_count", "retry_count",
                "reused_resolution_count", "provider_call_count",
            ):
                value = trace.get(key)
                if isinstance(value, bool):
                    safe_trace[key] = value
                elif isinstance(value, int):
                    safe_trace[key] = max(0, value)
                elif value is not None:
                    safe_trace[key] = str(value)[:128]
            attempts: list[dict[str, Any]] = []
            for attempt in list(trace.get("attempts") or [])[:_MAX_DEBUG_TRACE_ATTEMPTS]:
                if not isinstance(attempt, dict):
                    continue
                safe_attempt = {
                    key: attempt[key]
                    for key in (
                        "attempt", "attempt_index", "provider_status", "status",
                        "retryable", "duration_ms", "latency_ms",
                    )
                    if key in attempt
                }
                if isinstance(attempt.get("error_summary"), dict):
                    safe_attempt["error_summary"] = _safe_failure_error(
                        {"error_summary": attempt["error_summary"]}
                    )
                safe_provider_diagnostics = _safe_provider_diagnostics(
                    attempt.get("provider_diagnostics")
                )
                if safe_provider_diagnostics is None:
                    safe_attempt.pop("provider_diagnostics", None)
                else:
                    safe_attempt["provider_diagnostics"] = safe_provider_diagnostics
                attempts.append(safe_attempt)
            safe_trace["attempts"] = attempts
            if isinstance(trace.get("error_summary"), dict):
                safe_trace["error_summary"] = safe_error
            sanitized["cv_generation_trace"] = safe_trace
        return sanitized

    def _truncate_large_fields(record: dict[str, Any]) -> dict[str, Any]:
        truncated = _sanitize_failure_record(record)
        markdown_final = truncated.get("markdown_final")
        if isinstance(markdown_final, str):
            markdown_preview = markdown_final
            if len(markdown_preview) > _MAX_DEBUG_MARKDOWN_CHARS:
                markdown_preview = markdown_preview[:_MAX_DEBUG_MARKDOWN_CHARS] + "\n...[truncated]"
            # Keep authoritative draft separate only for accepted/quarantined records.
            if str(record.get("status") or "").strip().lower() in {"accepted", "review_required", "not_validated", "validation_failed"}:
                truncated["markdown_full"] = markdown_final
            truncated["markdown_preview"] = markdown_preview
            # Legacy field remains bounded for compatibility with older readers.
            truncated["markdown_final"] = markdown_preview
        return truncated

    source_records = [
        dict(record) for record in list(summary.get("cv_generation_debug_records") or [])
        if isinstance(record, dict)
    ]
    persisted_pdf_bytes: dict[str, bytes | None] = {}
    for record in source_records:
        version_id = str(record.get("cv_version_id") or "").strip()
        if not version_id:
            continue
        if version_id not in persisted_pdf_bytes:
            try:
                download = get_cv_pdf_download(version_id)
                content = download.get("content") if isinstance(download, dict) else None
                persisted_pdf_bytes[version_id] = bytes(content) if content else None
            except Exception:
                persisted_pdf_bytes[version_id] = None
        expected_identity = (
            _cv_generation_renderer_identity(record, effective_config or {})
        )
        verification = verify_render_proof(
            record.get("render_acceptance"),
            content_checksum=record.get("content_checksum"),
            artifact_bytes=persisted_pdf_bytes[version_id],
            expected_renderer_identity=expected_identity,
        )
        record["render_proof_status"] = "verified" if verification.verified else "failed"
        record["render_proof_rejection_reason"] = verification.reason
    debug_records = [_truncate_large_fields(record) for record in source_records]
    for idx, record in enumerate(debug_records):
        if not isinstance(record, dict):
            continue
        if str(record.get("status") or "").strip() == "review_required":
            ensure_review_item_id(
                run_id=run_id,
                record=record,
                fallback_index=idx + 1,
            )
        ranking_fit_label = record.get("ranking_fit_label")
        reranker_fit_label = record.get("reranker_fit_label")
        if ranking_fit_label is None and reranker_fit_label is not None:
            record["ranking_fit_label"] = reranker_fit_label
        if reranker_fit_label is None and ranking_fit_label is not None:
            record["reranker_fit_label"] = ranking_fit_label
    debug_records = json_safe(debug_records)
    accepted_artifact_events: list[dict[str, Any]] = []
    # Render proof is bound to the canonical content, never its debug preview.
    for record in source_records:
        artifact_id = str(record.get("cv_version_id") or "").strip()
        if str(record.get("status") or "").strip() != "accepted" or not artifact_id:
            continue
        artifact_bytes = persisted_pdf_bytes.get(artifact_id)
        try:
            expected_identity = (
                _cv_generation_renderer_identity(record, effective_config or {})
            )
            accepted = final_artifact_acceptance_passes(
                content_acceptance=True,
                page_fit_status=record.get("page_fit_status"),
                render_acceptance=record.get("render_acceptance"),
                content_checksum=record.get("content_checksum"),
                artifact_bytes=artifact_bytes,
                expected_renderer_identity=expected_identity,
            )
            if not accepted:
                continue
            accepted_artifact_events.append(
                accepted_cv_artifact_event_v1(
                    artifact_id=artifact_id,
                    job_url=str(record.get("job_url") or ""),
                    run_id=run_id,
                    run_job_id=record.get("run_job_id"),
                    acceptance_mode="automatic",
                    accepted_at=record.get("accepted_at") or record.get("generated_at") or finished_at.isoformat(),
                    finalized_at=record.get("finalized_at") or record.get("generated_at") or finished_at.isoformat(),
                    generation_input_fingerprint=record.get("cv_generation_input_fingerprint"),
                    trace_id=record.get("trace_id"),
                    page_fit_status=record.get("page_fit_status"),
                    render_acceptance=record.get("render_acceptance"),
                    content_checksum=record.get("content_checksum"),
                    artifact_bytes=artifact_bytes,
                    expected_renderer_identity=expected_identity,
                )
            )
        except Exception:
            # Telemetry failure must not invalidate an accepted CV or stop other jobs.
            continue
    existing_events = [
        item for item in list(summary.get("accepted_artifact_events") or [])
        if isinstance(item, dict)
    ]
    by_artifact = {str(item.get("artifact_id") or ""): item for item in existing_events}
    for event in accepted_artifact_events:
        by_artifact[str(event["artifact_id"])] = event
    ranked_jobs_total = int(summary.get("ranked", 0))
    attempted_generation_jobs_total = sum(
        1
        for record in debug_records
        if str(record.get("status") or "") in CV_GENERATION_ATTEMPTED_STATUSES
    )
    debug_record_job_urls = {
        str(record.get("job_url") or "")
        for record in debug_records
        if str(record.get("job_url") or "")
    }
    omission_reason_counts: dict[str, int] = {}
    for record in debug_records:
        status = str(record.get("status") or "")
        if status in CV_GENERATION_ATTEMPTED_STATUSES:
            continue
        omission_reason_counts[status] = omission_reason_counts.get(status, 0) + 1
    for record in list(summary.get("cv_analysis_results") or []):
        if not isinstance(record, dict):
            continue
        status = str(record.get("status") or "")
        if status not in CV_DEBUG_ANALYSIS_OMISSION_STATUSES:
            continue
        job_url = str(record.get("job_url") or "")
        if job_url and job_url in debug_record_job_urls:
            continue
        omission_reason_counts[status] = omission_reason_counts.get(status, 0) + 1
    non_attempted_ranked_jobs_total = sum(omission_reason_counts.values())
    payload = {
        "run_id": run_id,
        "status": terminal_status.value if isinstance(terminal_status, RunStatus) else str(terminal_status),
        "debug_schema_version": "cv_generation_debug_v3",
        "schema_version": "cv_generation_debug_v3",
        "run_mode": normalized_run_mode(getattr(run_record, "run_mode", None)),
        "run_mode_label": run_mode_label(getattr(run_record, "run_mode", None)),
        "created_at": finished_at.isoformat(),
        "ranked_jobs_total": ranked_jobs_total,
        "debug_records_captured": len(debug_records),
        "attempted_generation_jobs_total": attempted_generation_jobs_total,
        "non_attempted_ranked_jobs_total": non_attempted_ranked_jobs_total,
        "omission_reason_counts": omission_reason_counts,
        "snapshot_complete": len(debug_records) == ranked_jobs_total,
        "debug_records": debug_records,
        "accepted_artifact_events": list(by_artifact.values()),
    }
    if isinstance(summary.get("cv_generation_trace"), dict):
        payload["cv_generation_trace"] = dict(summary["cv_generation_trace"])
    require_payload_keys(
        payload,
        required_keys={"run_id", "schema_version", "created_at", "debug_records"},
        context="cv_generation_debug_payload",
    )
    return encode_json_object(payload)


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

def _build_synonym_overlay_yaml(overlay: dict[str, str]) -> str:
    if not overlay:
        return ""
    payload = {
        "skill_synonyms": {
            str(alias): str(canonical)
            for alias, canonical in sorted(overlay.items())
        }
    }
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)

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


def _map_review_required_reason_code(record: dict[str, Any]) -> str:
    explicit_code = str(record.get("review_required_reason_code") or "").strip()
    from fitcv.pipeline_contracts import ReviewRequiredReasonCode, is_review_required_reason_code

    if is_review_required_reason_code(explicit_code):
        return explicit_code
    error = dict(record.get("error") or {})
    raw_code = str(
        error.get("diagnostic_code")
        or error.get("code")
        or (dict(record.get("diagnostic_registry") or {}).get("primary_code") or "")
    ).strip().lower().replace("-", "_")
    facts = error.get("facts") if isinstance(error.get("facts"), dict) else {}
    typed_map = {
        "unsupported_requirement_gap": ReviewRequiredReasonCode.UNSUPPORTED_REQUIREMENT_GAP,
        "provider_timeout": ReviewRequiredReasonCode.TIMEOUT,
        "timeout": ReviewRequiredReasonCode.TIMEOUT,
        "provider_error": ReviewRequiredReasonCode.PROVIDER_RESPONSE_UNUSABLE,
        "provider_response_unusable": ReviewRequiredReasonCode.PROVIDER_RESPONSE_UNUSABLE,
        "empty_output": ReviewRequiredReasonCode.EMPTY_OUTPUT,
        "template_violation": ReviewRequiredReasonCode.TEMPLATE_CONTRACT_VIOLATION,
        "markdown_structure_violation": ReviewRequiredReasonCode.QUALITY_GATE_FAILED,
        "estimated_length_exceeded": ReviewRequiredReasonCode.QUALITY_GATE_FAILED,
        "validation_failed": ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED,
        "invalid_section_order": ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED,
        "unsupported_skill_claim": ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED,
        "skill_projection_mismatch": ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED,
        "page_fit_failed": ReviewRequiredReasonCode.FINAL_ARTIFACT_ACCEPTANCE_FAILED,
        "pdf_render_failed": ReviewRequiredReasonCode.FINAL_ARTIFACT_ACCEPTANCE_FAILED,
        "persistence_failed": ReviewRequiredReasonCode.PERSISTENCE_FAILED,
        "cv_persistence_failed": ReviewRequiredReasonCode.PERSISTENCE_FAILED,
    }
    if raw_code:
        mapped = typed_map.get(raw_code)
        if mapped is not None:
            return mapped.value
        fact_reason = str(facts.get("review_required_reason_code") or facts.get("reason_code") or "").strip()
        if is_review_required_reason_code(fact_reason):
            return fact_reason
        # Do not let an unknown typed code be reclassified from mutable display text.
        return ReviewRequiredReasonCode.MANUAL_REVIEW_OTHER.value
    stage = str(error.get("stage") or "").strip().lower()
    message = str(error.get("message") or record.get("operator_note") or "").strip().lower()
    if "unsupported requirements require review" in message:
        return ReviewRequiredReasonCode.UNSUPPORTED_REQUIREMENT_GAP.value
    if stage == "markdown_quality_review" or "markdown quality" in message:
        return ReviewRequiredReasonCode.QUALITY_GATE_FAILED.value
    if stage == "validation" or "validation failed" in message or "guardrail" in message:
        return ReviewRequiredReasonCode.VALIDATION_GUARDRAIL_FAILED.value
    if "insufficient evidence" in message or "evidence coverage" in message:
        return ReviewRequiredReasonCode.EVIDENCE_COVERAGE_INSUFFICIENT.value
    if stage in {"provider", "llm"} or "provider" in message or "response unusable" in message:
        return ReviewRequiredReasonCode.PROVIDER_RESPONSE_UNUSABLE.value
    return ReviewRequiredReasonCode.MANUAL_REVIEW_OTHER.value


def _summary_has_reached_stage(summary: dict[str, Any], stage_id: str) -> bool:
    normalized_stage_id = str(stage_id or "").strip()
    if not normalized_stage_id:
        return False
    completed_stages = [
        str(item).strip()
        for item in list(summary.get("completed_stages") or [])
        if str(item).strip()
    ]
    if normalized_stage_id in completed_stages:
        return True
    if str(summary.get("last_completed_stage") or "").strip() == normalized_stage_id:
        return True
    stage_transition_artifacts = summary.get("stage_transition_artifacts")
    if not isinstance(stage_transition_artifacts, dict):
        return False
    artifacts = stage_transition_artifacts.get("artifacts")
    stage_root = artifacts if isinstance(artifacts, dict) else stage_transition_artifacts
    if not isinstance(stage_root, dict):
        return False
    stages = stage_root.get("stages")
    if not isinstance(stages, dict):
        return False
    stage_block = stages.get(normalized_stage_id)
    if not isinstance(stage_block, dict):
        return False
    return str(stage_block.get("status") or "").strip().lower() not in {"", "not_reached"}

def _append_synonym_suppression_summary_event(
    *,
    run_id: str,
    synonym_payload_json: str,
    client: Any,
) -> None:
    payload = decode_json_object_or_none(synonym_payload_json)
    if not payload:
        return
    trace_payload = payload.get("synonym_proposals_trace")
    if not isinstance(trace_payload, dict):
        return
    trace_summary = trace_payload.get("trace_summary")
    if not isinstance(trace_summary, dict):
        return
    suppressed_count = int(trace_summary.get("suppressed_as_already_global_count") or 0)
    if suppressed_count <= 0:
        return
    suppression_payload = {
        "suppressed_as_already_global_count": suppressed_count,
        "generated_for_review_count": int(trace_summary.get("generated_for_review_count") or 0),
        "suppression_source": str(trace_summary.get("suppression_source") or "none"),
        "suppression_examples": list(trace_payload.get("suppression_examples") or []),
    }
    suppression_fingerprint_sha256 = stable_sha256_fingerprint(suppression_payload)
    suppression_fingerprint_sha1 = hashlib.sha1(
        json.dumps(suppression_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    try:
        prior_events = get_events(run_id, client)
    except Exception:
        prior_events = []
    for prior in reversed(prior_events):
        if str(getattr(prior, "stage", "") or "") != "synonym_proposal_suppression_summary":
            continue
        prior_payload = decode_json_object_or_none(str(getattr(prior, "payload_json", "") or "")) or {}
        prior_fingerprint = str(prior_payload.get("suppression_fingerprint") or "").strip()
        if not prior_fingerprint:
            break
        if prior_fingerprint in {suppression_fingerprint_sha256, suppression_fingerprint_sha1}:
            return
        break
    append_event(
        RunEvent(
            run_id=run_id,
            event_id=str(uuid.uuid4()),
            stage="synonym_proposal_suppression_summary",
            level="info",
            message=(
                "Suppressed synonym proposals already covered by global map: "
                f"{suppressed_count}"
            ),
            created_at=datetime.datetime.now(datetime.timezone.utc),
            payload_json=json.dumps(
                {
                    **suppression_payload,
                    "suppression_fingerprint": suppression_fingerprint_sha256,
                    "suppression_fingerprint_legacy_sha1": suppression_fingerprint_sha1,
                    "suppression_payload_canonical_json": stable_json_dumps(suppression_payload),
                },
                ensure_ascii=False,
            ),
        ),
        client,
    )

def _run_synonym_automation_for_payload(
    *,
    run_id: str,
    run_record: Any,
    payload: dict[str, Any],
    run_status: RunStatus,
    client: Any,
) -> None:
    mode = _synonym_management_mode_from_run_record(run_record)
    proposals = [item for item in list(payload.get("proposals") or []) if isinstance(item, dict)]
    if not proposals:
        return
    trace_payload = dict(payload.get("synonym_proposals_trace") or {})
    trace_summary = dict(trace_payload.get("trace_summary") or {})
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    triaged_count = 0
    reused_count = 0
    reused_strict_count = 0
    reused_core_count = 0
    fresh_count = 0
    skipped_count = 0
    failed_count = 0
    fallback_count = 0
    reuse_reason = "reuse_enabled"
    if not bool(mode.get("auto_triage_recommendation_enabled")):
        reuse_reason = "auto_triage_disabled"
    elif not bool(mode.get("triage_recommendation_reuse_enabled")):
        reuse_reason = "reuse_disabled"

    if bool(mode.get("auto_triage_recommendation_enabled")):
        for idx, proposal in enumerate(proposals):
            status = str(proposal.get("proposal_status") or "").strip() or "proposed_unreviewed"
            if status not in {"proposed_unreviewed", "in_review", "deferred"}:
                skipped_count += 1
                continue
            runtime_meta = dict(proposal.get("recommendation_runtime") or {})
            reuse_eval = evaluate_synonym_triage_reuse(
                proposal=proposal,
                runtime=_builtin_synonym_triage_runtime(),
                runtime_meta=runtime_meta,
            )
            reuse_enabled = bool(mode.get("triage_recommendation_reuse_enabled"))
            triage_fingerprint = str(reuse_eval.get("strict_fingerprint") or "")
            runtime_meta["reuse_decision"] = build_reuse_decision(
                decision=(
                    "reused_exact_match"
                    if reuse_enabled and str(reuse_eval.get("decision") or "") in {"strict_reuse", "core_reuse"}
                    else "fresh_compute"
                ),
                reason_code=(
                    "exact_fingerprint_match"
                    if reuse_enabled and str(reuse_eval.get("decision") or "") in {"strict_reuse", "core_reuse"}
                    else str(reuse_eval.get("reason") or "no_reusable_snapshot_match")
                ),
                fingerprint=triage_fingerprint,
                source_artifact_type="synonym_triage",
            )
            proposal["recommendation_runtime"] = runtime_meta
            if reuse_enabled and str(reuse_eval.get("decision") or "") in {"strict_reuse", "core_reuse"}:
                reused_count += 1
                if str(reuse_eval.get("decision") or "") == "strict_reuse":
                    reused_strict_count += 1
                else:
                    reused_core_count += 1
                triaged_count += 1
                continue
            try:
                recommendation = _triage_synonym_proposal_recommendation_builtin(proposal, now_iso=now_iso)
            except Exception:
                failed_count += 1
                fallback_count += 1
                continue
            recommendation_runtime = dict(recommendation.get("recommendation_runtime") or {})
            recommendation_runtime["triage_fingerprint"] = str(reuse_eval.get("strict_fingerprint") or "")
            recommendation_runtime["triage_fingerprint_strict"] = str(reuse_eval.get("strict_fingerprint") or "")
            recommendation_runtime["triage_fingerprint_core"] = str(reuse_eval.get("core_fingerprint") or "")
            gate = dict(reuse_eval.get("gate") or {})
            recommendation_runtime["triage_gate_status"] = str(gate.get("status") or "")
            recommendation_runtime["triage_gate_has_conflict"] = bool(gate.get("has_conflict"))
            recommendation_runtime["triage_gate_canonical"] = str(gate.get("canonical") or "")
            recommendation_runtime["triage_gate_candidate_canonicals"] = list(gate.get("candidate_canonicals") or [])
            updated = dict(proposal)
            updated.update(
                {
                    "recommended_action": str(recommendation.get("recommended_action") or "").strip() or None,
                    "recommendation_confidence": round(float(recommendation.get("recommendation_confidence") or 0.0), 3),
                    "recommendation_rationale": str(recommendation.get("recommendation_rationale") or "").strip() or None,
                    "recommendation_risk_flags": [
                        str(flag).strip()
                        for flag in list(recommendation.get("recommendation_risk_flags") or [])
                        if str(flag).strip()
                    ],
                    "recommendation_runtime": recommendation_runtime,
                }
            )
            proposals[idx] = updated
            fresh_count += 1
            triaged_count += 1

        event_payload = {
            "triaged_count": triaged_count,
            "reused_count": reused_count,
            "reused_strict_count": reused_strict_count,
            "reused_core_count": reused_core_count,
            "fresh_count": fresh_count,
            "fallback_count": fallback_count,
            "skipped_count": skipped_count,
            "failed_count": failed_count,
            "reuse_reason": reuse_reason,
            "auto_triage_recommendation_enabled": bool(mode.get("auto_triage_recommendation_enabled")),
            "triage_recommendation_reuse_enabled": bool(mode.get("triage_recommendation_reuse_enabled")),
            **_builtin_synonym_triage_runtime(),
        }
        event_fingerprint = hashlib.sha256(
            json.dumps(event_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        last_fingerprint = str(trace_summary.get("triage_recommendation_event_fingerprint") or "").strip()
        already_emitted = False
        if event_fingerprint == last_fingerprint:
            already_emitted = True
        else:
            try:
                prior_events = get_events(run_id, client)
            except Exception:
                prior_events = []
            for prior_event in reversed(prior_events):
                if str(prior_event.stage or "").strip() != "synonym_proposal_triage_completed":
                    continue
                try:
                    prior_payload = json.loads(str(prior_event.payload_json or "{}"))
                except Exception:
                    prior_payload = {}
                prior_fp = hashlib.sha256(
                    json.dumps(dict(prior_payload), sort_keys=True, ensure_ascii=False).encode("utf-8")
                ).hexdigest()
                if prior_fp == event_fingerprint:
                    already_emitted = True
                break
        if not already_emitted:
            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="synonym_proposal_triage_completed",
                    level="info",
                    message=(
                        "Synonym triage refresh completed: "
                        f"triaged={triaged_count}, reused={reused_count}, "
                        f"fallback={fallback_count}, skipped={skipped_count}, failed={failed_count}"
                    ),
                    created_at=datetime.datetime.now(datetime.timezone.utc),
                    payload_json=json.dumps(event_payload, ensure_ascii=False),
                ),
                client=client,
            )
        trace_summary["triage_recommendation_event_fingerprint"] = event_fingerprint

    trace_summary["triage_recommendation_generated_total"] = int(triaged_count)
    trace_summary["triage_recommendation_reused_total"] = int(reused_count)
    trace_summary["triage_recommendation_reused_strict_total"] = int(reused_strict_count)
    trace_summary["triage_recommendation_reused_core_total"] = int(reused_core_count)
    trace_summary["triage_recommendation_fresh_total"] = int(fresh_count)
    trace_summary["triage_recommendation_suppressed_total"] = 0
    trace_summary["triage_recommendation_reuse_reason"] = reuse_reason
    trace_summary["triage_recommendation_fingerprint"] = stable_sha256_fingerprint(
        _builtin_synonym_triage_runtime()
    )
    trace_payload["trace_summary"] = trace_summary
    payload["proposals"] = proposals
    payload["synonym_proposals_trace"] = trace_payload


def _sync_central_synonym_suggestions(
    *,
    run_id: str,
    run_record: Any,
    payload: dict[str, Any],
) -> None:
    mode = _synonym_management_mode_from_run_record(run_record)
    field_types = {"skill": "skills", "domain": "domain", "role_family": "role_family"}
    suggestions_by_type: dict[str, list[dict[str, Any]]] = {}
    for proposal in list(payload.get("proposals") or []):
        if not isinstance(proposal, dict):
            continue
        synonym_type = field_types.get(str(proposal.get("field") or "skill").strip().lower())
        alias = str(proposal.get("alias") or "").strip()
        canonical = str(proposal.get("canonical") or "").strip()
        if not synonym_type or not alias or not canonical:
            continue
        suggestions_by_type.setdefault(synonym_type, []).append(
            {
                "synonym_type": synonym_type,
                "alias": alias,
                "canonical": canonical,
                "run_id": run_id,
                "confidence": proposal.get("confidence"),
                "candidate_canonicals": list(proposal.get("candidate_canonicals") or []),
                "evidence_note": str((proposal.get("rationale") or {}).get("kind") or "").replace("_", " ").strip().capitalize() or None,
                "evidence": {
                    "evidence_summary": dict(proposal.get("evidence_summary") or {}),
                    "conflict_summary": dict(proposal.get("conflict_summary") or {}),
                },
            }
        )
    if not suggestions_by_type:
        return

    if not bool(mode.get("auto_accept_suggestions_enabled")):
        for suggestions in suggestions_by_type.values():
            ingest_synonym_suggestions(suggestions)
        return

    candidate_descriptor = {
        synonym_type: [
            {key: value for key, value in suggestion.items() if key != "run_id"}
            for suggestion in suggestions
        ]
        for synonym_type, suggestions in suggestions_by_type.items()
    }
    candidate_fingerprint = stable_sha256_fingerprint(candidate_descriptor)
    operation_id = f"synonym-auto:{run_id}:{candidate_fingerprint}"
    checkpoint = get_synonym_automation_checkpoint(operation_id)
    if checkpoint is None:
        raw_checkpoint = getattr(run_record, "checkpoint_payload_json", None)
        if isinstance(raw_checkpoint, str) and raw_checkpoint.strip():
            try:
                container = json.loads(raw_checkpoint)
                candidate = container.get("checkpoint_payload", {}).get("synonym_automation")
                if isinstance(candidate, dict) and candidate.get("operation_id") == operation_id:
                    checkpoint = candidate
            except (TypeError, ValueError, AttributeError):
                checkpoint = None

    if checkpoint is None:
        results_by_type: dict[str, dict[str, Any]] = {}
        for synonym_type, suggestions in suggestions_by_type.items():
            results_by_type[synonym_type] = ingest_synonym_suggestions(suggestions)
        candidate_ids_by_type = {
            synonym_type: list(
                result.get("actionable_suggestion_ids") or result.get("suggestion_ids") or []
            )
            for synonym_type, result in results_by_type.items()
        }
        preflight_by_type = {
            synonym_type: preflight_synonym_suggestion_automation(ids)
            for synonym_type, ids in candidate_ids_by_type.items()
            if ids
        }
        skipped = [
            item
            for result in preflight_by_type.values()
            for item in list(result.get("skipped") or [])
        ]
        skipped_ids = [str(item["suggestion_id"]) for item in skipped]
        checkpoint = {
            "operation_id": operation_id,
            "run_id": run_id,
            "candidate_fingerprint": candidate_fingerprint,
            "candidate_ids": [item for ids in candidate_ids_by_type.values() for item in ids],
            "candidate_ids_by_type": candidate_ids_by_type,
            "safe_ids": [
                item
                for result in preflight_by_type.values()
                for item in list(result.get("safe_ids") or [])
            ],
            "mapping_set": [
                item
                for result in preflight_by_type.values()
                for item in list(result.get("mapping_set") or [])
            ],
            "skipped": skipped,
            "skipped_ids": skipped_ids,
            "completed_ids": [],
            "failed_ids": [],
            "remaining_ids": [
                item
                for result in preflight_by_type.values()
                for item in list(result.get("safe_ids") or [])
            ],
            "outcomes": {
                "approved": [],
                "active": [],
                "blocked": [],
                "skipped": skipped_ids,
                "failed": [],
            },
        }
        record_synonym_automation_checkpoint(operation_id, checkpoint)

    def persist_checkpoint(updated: dict[str, Any]) -> None:
        record_synonym_automation_checkpoint(operation_id, updated)
        update_run_checkpoint(
            run_id,
            checkpoint_status="synonym_automation",
            next_stage=None,
            last_completed_stage="synonym_suggestions",
            completed_stages=["synonym_suggestions"],
            checkpoint_payload_json=json.dumps(
                {"checkpoint_payload": {"synonym_automation": updated}},
                ensure_ascii=False,
            ),
        )

    remaining_ids = list(checkpoint.get("remaining_ids") or [])
    if not remaining_ids:
        persist_checkpoint(checkpoint)
        return
    ids_by_type = {
        synonym_type: [item for item in remaining_ids if item in ids]
        for synonym_type, ids in dict(checkpoint.get("candidate_ids_by_type") or {}).items()
    }
    if not ids_by_type:
        ids_by_type = {"skills": remaining_ids}

    for synonym_type, type_ids in ids_by_type.items():
        for offset in range(0, len(type_ids), 1000):
            chunk = type_ids[offset:offset + 1000]
            next_remaining = [item for item in remaining_ids if item not in chunk]
            next_completed = list(dict.fromkeys([*(checkpoint.get("completed_ids") or []), *chunk]))
            next_failed = [item for item in checkpoint.get("failed_ids") or [] if item not in chunk]
            next_outcomes = {
                key: list(value)
                for key, value in dict(checkpoint.get("outcomes") or {}).items()
            }
            try:
                result = apply_synonym_suggestion_action(
                    chunk,
                    action="approve",
                    acted_by="automation",
                    automation=True,
                    source_operation=operation_id,
                    automation_checkpoint={
                        **checkpoint,
                        "completed_ids": next_completed,
                        "failed_ids": next_failed,
                        "remaining_ids": next_remaining,
                        "outcomes": next_outcomes,
                    },
                )
            except Exception as exc:
                if isinstance(exc, ValueError) and str(exc) == "invalid_synonym_transition":
                    next_outcomes.setdefault("skipped", []).extend(chunk)
                    next_checkpoint = {
                        **checkpoint,
                        "skipped_ids": list(dict.fromkeys([*(checkpoint.get("skipped_ids") or []), *chunk])),
                        "remaining_ids": next_remaining,
                        "outcomes": next_outcomes,
                    }
                    persist_checkpoint(next_checkpoint)
                    checkpoint = next_checkpoint
                    remaining_ids = next_remaining
                    continue
                failed_checkpoint = {
                    **checkpoint,
                    "failed_ids": list(dict.fromkeys([*(checkpoint.get("failed_ids") or []), *chunk])),
                    "remaining_ids": list(dict.fromkeys([*chunk, *next_remaining])),
                    "outcomes": {
                        **next_outcomes,
                        "failed": list(dict.fromkeys([*next_outcomes.get("failed", []), *chunk])),
                    },
                }
                persist_checkpoint(failed_checkpoint)
                raise
            skipped_count = int(result.get("skipped_count") or 0) if isinstance(result, dict) else 0
            if skipped_count:
                next_outcomes.setdefault("skipped", []).extend(chunk)
                next_checkpoint = {
                    **checkpoint,
                    "skipped_ids": list(dict.fromkeys([*(checkpoint.get("skipped_ids") or []), *chunk])),
                    "remaining_ids": next_remaining,
                    "outcomes": next_outcomes,
                }
            else:
                next_outcomes.setdefault("approved", []).extend(chunk)
                next_outcomes.setdefault("active", []).extend(chunk)
                next_checkpoint = {
                    **checkpoint,
                    "completed_ids": next_completed,
                    "failed_ids": next_failed,
                    "remaining_ids": next_remaining,
                    "outcomes": next_outcomes,
                }
            persist_checkpoint(next_checkpoint)
            checkpoint = next_checkpoint
            remaining_ids = next_remaining

def _snapshot_stage_delta_is_safe(run_record: Any, summary: dict[str, Any]) -> bool:
    """Use only complete full snapshots or explicitly complete producer deltas."""
    if "stage_record_deltas" in summary:
        if (
            not isinstance(run_record, PipelineRun)
            or summary.get("last_completed_stage") != "rule_filter"
            or not isinstance(summary.get("export_results"), list)
            or not isinstance(summary.get("stage_transition_artifacts"), dict)
            or not isinstance(summary.get("completed_stages"), list)
        ):
            return False
        deltas = summary.get("stage_record_deltas")
        if not isinstance(deltas, list) or len(deltas) != 1:
            return False
        delta = deltas[0]
        if (
            not isinstance(delta, dict)
            or delta.get("schema_version") != "stage_record_delta.v1"
            or delta.get("stage_id") != "screening"
            or delta.get("complete") is not True
        ):
            return False
        affected = delta.get("affected_run_job_ids")
        records = delta.get("records")
        if not isinstance(affected, list) or not affected or not isinstance(records, list):
            return False
        affected_ids = [str(value or "").strip() for value in affected]
        screening_export_ids: list[str] = []
        for export_row in summary["export_results"]:
            if not isinstance(export_row, dict):
                return False
            outcome = export_row.get("job_outcome")
            if not isinstance(outcome, dict) or outcome.get("stage") not in {"rule_filter", "screening"}:
                continue
            export_run_job_id = str(export_row.get("run_job_id") or "").strip()
            if not export_run_job_id:
                return False
            screening_export_ids.append(export_run_job_id)
        record_ids = [
            str(record.get("run_job_id") or "").strip()
            for record in records
            if isinstance(record, dict) and record.get("stage_id") == "screening"
        ]
        records_valid = all(
            isinstance(record, dict)
            and record.get("stage_id") == "screening"
            and isinstance(record.get("status"), str)
            and record.get("status") in {"passed", "rejected"}
            and isinstance(record.get("outcome_code"), str)
            and (record.get("reason_code") is None or isinstance(record.get("reason_code"), str))
            and isinstance(record.get("evidence"), dict)
            and (
                record.get("status") != "passed"
                or (
                    record.get("outcome_code") in {"accepted", "advanced"}
                    and record.get("reason_code") in {None, "advanced"}
                )
            )
            and (record.get("status") != "rejected" or record.get("outcome_code") == "rejected")
            for record in records
        )
        return (
            all(affected_ids)
            and len(affected_ids) == len(set(affected_ids))
            and len(record_ids) == len(records)
            and all(record_ids)
            and len(record_ids) == len(set(record_ids))
            and set(record_ids) == set(affected_ids)
            and len(screening_export_ids) == len(set(screening_export_ids))
            and set(record_ids) == set(screening_export_ids)
            and delta.get("record_count") == len(record_ids)
            and records_valid
        )
    return (
        isinstance(run_record, PipelineRun)
        and isinstance(summary.get("export_results"), list)
        and isinstance(summary.get("stage_transition_artifacts"), dict)
        and isinstance(summary.get("completed_stages"), list)
    )


def _persist_shared_progress_snapshot(
    *,
    run_id: str,
    run_record: Any,
    summary: dict[str, Any],
    snapshot_at: datetime.datetime,
    client: Any,
    run_status: RunStatus,
    error_message: str | None = None,
    error_stage: str | None = None,
    persisted_snapshot_fingerprints: dict[str, str] | None = None,
    expected_attempt_id: str | None = None,
    expected_owner_token: str | None = None,
) -> None:
    current_run = get_run(run_id, client=client) if isinstance(run_record, PipelineRun) else run_record
    if run_status is not RunStatus.CANCELLED and _run_cancel_requested(current_run):
        raise PipelineCancelled("Run cancellation requested before progress persistence")
    transition: dict[str, Any] = {
        "status": run_status,
        "summary": summary,
    }
    expected_revision = getattr(current_run, "row_revision", None)
    if isinstance(expected_revision, int):
        transition["expected_row_revision"] = expected_revision
    if expected_attempt_id is not None and expected_owner_token is not None:
        transition["expected_attempt_id"] = expected_attempt_id
        transition["expected_owner_token"] = expected_owner_token
    if run_status in {RunStatus.FAILED, RunStatus.CANCELLED}:
        transition["checkpoint"] = {
            "checkpoint_status": None,
            "next_stage": None,
            "last_completed_stage": str(summary.get("last_completed_stage") or "").strip() or None,
            "completed_stages": list(summary.get("completed_stages") or []),
            "checkpoint_payload_json": None,
        }
        transition["finished_at"] = snapshot_at
    if error_message is not None:
        transition["error_message"] = error_message
    if error_stage is not None:
        transition["error_stage"] = error_stage
    transition.update(
        snapshot_summary=summary,
        snapshot_stage_delta=_snapshot_stage_delta_is_safe(run_record, summary),
        snapshot_status=run_status,
        snapshot_at=snapshot_at,
    )
    transition_artifacts_json = _build_stage_transition_artifacts_payload(
        run_id=run_id,
        summary=summary,
        finished_at=snapshot_at,
        run_status=run_status,
        degradation_reason="partial_snapshot",
        prior_stage_transition_artifacts=getattr(run_record, "stage_transition_artifacts_json", None),
        stages_completed_before_segment=list(getattr(run_record, "completed_stages", None) or []),
    )
    transition["compatibility_fields"] = {
        "stage_transition_artifacts_json": transition_artifacts_json,
    }
    commit_result = commit_run_lifecycle_transition(run_id, **transition)
    if isinstance(current_run, PipelineRun) and isinstance(commit_result, Mapping) and commit_result.get("persistence_status") != "persisted":
        latest = get_run(run_id, client=client)
        if run_status is not RunStatus.CANCELLED and _run_cancel_requested(latest):
            raise PipelineCancelled("Run cancellation won the progress persistence race")
        reason = commit_result.get("degradation_reason") if isinstance(commit_result, Mapping) else "invalid_result"
        raise RuntimeError(f"progress_snapshot_persistence_failed:{reason}")
    if _summary_has_reached_stage(summary, "enrich"):
        mapping_fingerprint = _mapping_suggestions_fingerprint(summary)
        if persisted_snapshot_fingerprints is None or persisted_snapshot_fingerprints.get("mapping") != mapping_fingerprint:
            _persist_mapping_suggestions_snapshot(
                run_id=run_id,
                summary=summary,
                created_at=snapshot_at,
            client=client,
        )
            if persisted_snapshot_fingerprints is not None:
                persisted_snapshot_fingerprints["mapping"] = mapping_fingerprint
        if _synonym_propose_enabled_from_run_record(run_record):
            synonym_fingerprint = _synonym_proposals_input_fingerprint(run_record, summary)
            if persisted_snapshot_fingerprints is None or persisted_snapshot_fingerprints.get("synonyms") != synonym_fingerprint:
                _persist_synonym_proposals_snapshot(
                    run_id=run_id,
                    run_record=run_record,
                    summary=summary,
                    created_at=snapshot_at,
                    run_status=run_status,
                    client=client,
                )
                if persisted_snapshot_fingerprints is not None:
                    persisted_snapshot_fingerprints["synonyms"] = synonym_fingerprint


def _persist_terminal_pipeline_snapshot(
    *,
    run_id: str,
    run_record: Any,
    summary: dict[str, Any],
    run_status: RunStatus,
    snapshot_at: datetime.datetime,
    error_message: str | None = None,
    error_stage: str | None = None,
    expected_attempt_id: str | None = None,
    expected_owner_token: str | None = None,
) -> None:
    current_run = get_run(run_id) if isinstance(run_record, PipelineRun) else run_record
    if run_status is not RunStatus.CANCELLED and _run_cancel_requested(current_run):
        raise PipelineCancelled("Run cancellation requested before terminal persistence")
    transition: dict[str, Any] = {"status": run_status, "summary": summary}
    expected_revision = getattr(current_run, "row_revision", None)
    if isinstance(expected_revision, int):
        transition["expected_row_revision"] = expected_revision
    if expected_attempt_id is not None and expected_owner_token is not None:
        transition["expected_attempt_id"] = expected_attempt_id
        transition["expected_owner_token"] = expected_owner_token
    if run_status in {RunStatus.FAILED, RunStatus.CANCELLED}:
        transition["finished_at"] = snapshot_at
    if error_message is not None:
        transition["error_message"] = error_message
    if error_stage is not None:
        transition["error_stage"] = error_stage
    transition.update(
        snapshot_summary=summary,
        snapshot_stage_delta=_snapshot_stage_delta_is_safe(run_record, summary),
        snapshot_status=run_status,
        snapshot_at=snapshot_at,
    )
    commit_result = commit_run_lifecycle_transition(run_id, **transition)
    if isinstance(current_run, PipelineRun) and isinstance(commit_result, Mapping) and commit_result.get("persistence_status") != "persisted":
        reason = commit_result.get("degradation_reason") if isinstance(commit_result, Mapping) else "invalid_result"
        raise RuntimeError(f"terminal_snapshot_persistence_failed:{reason}")


def _persist_mapping_suggestions_snapshot(
    *,
    run_id: str,
    summary: dict[str, Any],
    created_at: datetime.datetime,
    client: Any,
) -> None:
    result = update_run_mapping_suggestions(
        run_id,
        _build_mapping_suggestions_payload(
            run_id=run_id,
            summary=summary,
            created_at=created_at,
        ),
        client=client,
    )
    if isinstance(result, Mapping) and result.get("persistence_status") != "persisted":
        reason = result.get("degradation_reason") if isinstance(result, Mapping) else "invalid_result"
        raise RuntimeError(f"mapping_suggestions_persistence_failed:{reason}")


def _persist_synonym_proposals_snapshot(
    *,
    run_id: str,
    run_record: Any,
    summary: dict[str, Any],
    created_at: datetime.datetime,
    run_status: RunStatus,
    client: Any,
) -> str:
    """Persist run-scoped synonym proposals snapshot with shared behavior."""
    existing_payload_json = _resolve_synonym_proposals_seed_payload_json(
        run_id=run_id,
        run_record=run_record,
        client=client,
    )
    synonym_payload_json = build_synonym_proposals_payload(
        run_id=run_id,
        summary=summary,
        created_at=created_at,
        existing_payload_json=existing_payload_json,
        global_synonyms=_effective_skill_synonyms_from_run_record(run_record),
    )
    synonym_payload = decode_json_object_or_raise(synonym_payload_json)
    _run_synonym_automation_for_payload(
        run_id=run_id,
        run_record=run_record,
        payload=synonym_payload,
        run_status=run_status,
        client=client,
    )
    _sync_central_synonym_suggestions(
        run_id=run_id,
        run_record=run_record,
        payload=synonym_payload,
    )
    synonym_payload_json = encode_json_object(synonym_payload)

    synonym_status = update_run_synonym_proposals(
        run_id,
        synonym_payload_json,
        client=client,
    )
    _append_synonym_suppression_summary_event(
        run_id=run_id,
        synonym_payload_json=synonym_payload_json,
        client=client,
    )
    _append_degraded_snapshot_persistence_warning(
        run_id=run_id,
        snapshot_name="synonym_proposals",
        persistence_status=synonym_status,
        client=client,
    )
    if isinstance(synonym_status, Mapping) and synonym_status.get("persistence_status") != "persisted":
        reason = synonym_status.get("degradation_reason") if isinstance(synonym_status, Mapping) else "invalid_result"
        raise RuntimeError(f"synonym_proposals_persistence_failed:{reason}")
    try:
        run_record.synonym_proposals_json = synonym_payload_json
    except Exception:
        pass
    return str(synonym_status or "")


def _mapping_suggestions_fingerprint(summary: dict[str, Any]) -> str:
    payload = json.dumps(
        list(summary.get("mapping_suggestions") or []),
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _run_cancel_requested(run: Any) -> bool:
    status = getattr(run, "status", None)
    status_value = str(getattr(status, "value", status) or "").strip().lower()
    if status_value in {RunStatus.CANCELLING.value, RunStatus.CANCELLED.value}:
        return True
    requested_at = getattr(run, "cancel_requested_at", None)
    return isinstance(requested_at, (datetime.datetime, str)) and bool(str(requested_at).strip())


def _synonym_proposals_input_fingerprint(run_record: Any, summary: dict[str, Any]) -> str:
    payload = json.dumps(
        {
            "mapping_suggestions": list(summary.get("mapping_suggestions") or []),
            "global_synonyms": _effective_skill_synonyms_from_run_record(run_record),
            "mode": _synonym_management_mode_from_run_record(run_record),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

def _resolve_synonym_proposals_seed_payload_json(
    *,
    run_id: str,
    run_record: Any,
    client: Any,
) -> str | None:
    current_payload = str(getattr(run_record, "synonym_proposals_json", "") or "").strip()
    if current_payload:
        return current_payload

    current_jobs_path = str(getattr(run_record, "jobs_path", "") or "").strip()
    current_run_mode = str(getattr(run_record, "run_mode", "") or "").strip()
    try:
        runs = list_runs(client=client, include_archived=False)
    except Exception:
        return None

    latest_payload: str | None = None
    latest_ts: datetime.datetime | None = None
    for candidate in runs:
        candidate_run_id = str(getattr(candidate, "run_id", "") or "").strip()
        if not candidate_run_id or candidate_run_id == run_id:
            continue
        payload = str(getattr(candidate, "synonym_proposals_json", "") or "").strip()
        if not payload:
            continue
        if current_jobs_path and str(getattr(candidate, "jobs_path", "") or "").strip() != current_jobs_path:
            continue
        if current_run_mode and str(getattr(candidate, "run_mode", "") or "").strip() != current_run_mode:
            continue

        status_raw = getattr(candidate, "status", "")
        status = str(getattr(status_raw, "value", status_raw) or "").strip().lower()
        if status not in {"succeeded", "awaiting_continue"}:
            continue

        candidate_ts = getattr(candidate, "finished_at", None) or getattr(candidate, "created_at", None)
        if not isinstance(candidate_ts, datetime.datetime):
            continue
        if latest_ts is None or candidate_ts > latest_ts:
            latest_ts = candidate_ts
            latest_payload = payload
    return latest_payload


def _publish_deferred_reuse_entries_after_commit(
    *,
    run_id: str,
    entries: Any,
    commit_result: Any,
    expected_status: RunStatus,
    expected_scope: str,
    client: Any,
    lease_controller: _AttemptLeaseController | None,
) -> str:
    if (
        not isinstance(entries, list)
        or not entries
        or not isinstance(commit_result, Mapping)
        or str(commit_result.get("persistence_status") or "") != "persisted"
    ):
        return "not_required" if not isinstance(entries, list) or not entries else "ineligible"
    if any(
        not isinstance(entry, Mapping)
        or str(entry.get("scope") or "").strip().lower() != expected_scope
        for entry in entries
    ):
        return "ineligible"
    try:
        if lease_controller is not None:
            lease_controller.assert_owned()
        committed_run = get_run(run_id, client=client)
        committed_status = getattr(committed_run, "status", None)
        if str(getattr(committed_status, "value", committed_status) or "") != expected_status.value:
            return "ineligible"
        if expected_scope == "checkpointed" and str(
            getattr(committed_run, "checkpoint_status", "") or ""
        ) != "awaiting_continue":
            return "ineligible"
        if lease_controller is not None:
            lease_controller.assert_owned()
        store_reusable_stage_results(entries)
        return "published"
    except Exception:
        logger.warning(
            "[run_id=%s] Failed to publish committed indexed reuse entries",
            run_id,
            exc_info=True,
        )
        return "failed"


def execute_pipeline_run(
    run_id: str,
    jobs_path: str,
    config_path: str,
    *,
    attempt_id: str | None = None,
    queue_job_id: str | None = None,
) -> None:
    load_dotenv_defaults()
    jobs_path = str(_resolve_run_path(jobs_path, config_path=config_path))
    from fitcv_cp.reporter import (
        PipelineReporter,
        ProcessEventDeliveryLease,
        acquire_process_event_delivery_loop,
        release_process_event_delivery_loop,
    )

    delivery_lease: ProcessEventDeliveryLease | None = None
    runtime = resolve_backend_runtime()
    set_backend_runtime(runtime)
    database_path: Path | None = None
    if str(runtime.sqlite_path or "").strip():
        database_path = Path(runtime.sqlite_path)
        candidate_profile_path = resolve_candidate_profile_path(config_path=config_path)
        startup_control_plane_database(database_path, candidate_profile_path)
        ensure_control_plane_database(database_path, candidate_profile_path)
    client = None

    summary: dict[str, Any] = {}
    run_record: Any | None = None
    attempt_id = str(attempt_id or uuid.uuid4())
    attempt_queue_job_id = str(queue_job_id or "").strip() or None
    worker_id, worker_pid = _resolve_worker_identity()
    owner_token = f"{attempt_id}:{uuid.uuid4().hex}"
    lease_controller: _AttemptLeaseController | None = None
    settings: Any | None = None

    if attempt_queue_job_id is None:
        try:
            from rq import get_current_job

            job = get_current_job()
            if job is not None and getattr(job, "id", None):
                attempt_queue_job_id = str(job.id)
        except Exception:
            pass

    delivery_lease = acquire_process_event_delivery_loop(limit=20)

    with observe_span(
        "fitcv.worker_job",
        attributes={
            "run_id": run_id,
            "backend_type": str(runtime.backend_type),
            **build_langfuse_trace_attributes(
                trace_name="fitcv.worker_job",
                session_id=run_id,
                input_payload={
                    "run_id": run_id,
                    "jobs_path": jobs_path,
                    "config_path": config_path,
                    "backend_type": str(runtime.backend_type),
                },
                metadata={
                    "scope": "control_plane_worker",
                    "backend_type": str(runtime.backend_type),
                },
            ),
        },
    ):
        try:
            current_run_record = get_run(run_id, client=client)
            if current_run_record and current_run_record.cancel_requested_at is not None:
                logger.info("[run_id=%s] Cancellation already requested — exiting early", run_id)
                cancelled_at = datetime.datetime.now(datetime.timezone.utc)
                _persist_terminal_pipeline_snapshot(
                    run_id=run_id,
                    run_record=current_run_record,
                    summary={},
                    run_status=RunStatus.CANCELLED,
                    snapshot_at=cancelled_at,
                )
                append_event(
                    _run_cancelled_event(run_id, "Run cancelled before pipeline execution started"),
                    client=client,
                )
                set_span_attributes({"run_terminal_status": str(RunStatus.CANCELLED)})
                return
            # ── Step 1: Claim exclusive attempt ownership & mark running ─────────
            from fitcv_cp.retry_settings import get_run_retry_settings

            settings = get_run_retry_settings(current_run_record)
            lease_seconds = settings.lease_seconds
            lease_started_at = datetime.datetime.now(datetime.timezone.utc)
            lease_expires_at = lease_started_at + datetime.timedelta(
                seconds=max(1, int(lease_seconds)) if float(lease_seconds) > 0 else 1
            )
            lease_controller = _AttemptLeaseController(
                run_id=run_id,
                attempt_id=attempt_id,
                owner_token=owner_token,
                worker_id=worker_id,
                worker_pid=worker_pid,
                queue_job_id=attempt_queue_job_id,
                lease_seconds=lease_seconds,
                database_path=database_path,
                client=client,
            )
            claim_result = lease_controller.claim(now=lease_started_at)
            if not claim_result.get("claimed"):
                reject_reason = str(claim_result.get("reason") or "active_owner_exists")
                active_attempt = claim_result.get("active_attempt") or claim_result.get("attempt") or {}
                logger.warning(
                    "[run_id=%s] Skipping duplicate/unowned attempt %s (%s; active_attempt=%s)",
                    run_id,
                    attempt_id,
                    reject_reason,
                    active_attempt.get("attempt_id"),
                )
                try:
                    append_event(
                        RunEvent(
                            run_id=run_id,
                            event_id=str(uuid.uuid4()),
                            stage="run_attempt_rejected",
                            level="warning",
                            message=f"Rejected duplicate or unowned run attempt ({reject_reason})",
                            created_at=lease_started_at,
                            payload_json=json.dumps(
                                {
                                    "attempt_id": attempt_id,
                                    "reason": reject_reason,
                                    "queue_job_id": attempt_queue_job_id,
                                    "active_attempt_id": active_attempt.get("attempt_id"),
                                    "active_worker_id": active_attempt.get("worker_id"),
                                },
                                ensure_ascii=False,
                            ),
                        ),
                        client=client,
                    )
                except Exception as inner:
                    logger.warning("[run_id=%s] Failed to append run_attempt_rejected event: %s", run_id, inner)
                set_span_attributes(
                    {
                        "run_attempt_rejected": True,
                        "run_attempt_reject_reason": reject_reason,
                    }
                )
                return

            update_run_status(
                run_id, RunStatus.RUNNING, client=client,
                started_at=(
                    datetime.datetime.now(datetime.timezone.utc)
                    if current_run_record is None or getattr(current_run_record, "started_at", None) is None
                    else None
                ),
            )

            append_event(
                RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="run_attempt",
                    level="info",
                    message="Run attempt started",
                    created_at=lease_started_at,
                    payload_json=json.dumps(
                        _run_attempt_event_payload(
                            attempt_id=attempt_id,
                            status=RunStatus.RUNNING.value,
                            rq_job_id=attempt_queue_job_id,
                            worker_id=worker_id,
                            worker_pid=worker_pid,
                            owner_token=owner_token,
                            heartbeat_at=lease_started_at,
                            lease_started_at=lease_started_at,
                            lease_expires_at=lease_expires_at,
                        ),
                        ensure_ascii=False,
                    ),
                ),
                client=client,
            )
            lease_controller.start_heartbeat()

            def _maybe_renew_attempt_lease() -> None:
                if lease_controller is not None:
                    if not lease_controller.renew(force=False, liveness_source="worker_checkpoint"):
                        lease_controller.assert_owned()

            # ── Step 2: Read current row (reads cancel_requested_at + config snapshot)
            with observe_span(
                "run.resolve_context",
                attributes={
                    "run_id": run_id,
                    "backend_type": str(runtime.backend_type),
                },
            ):
                run_record = get_run(run_id, client=client)
                effective_config: dict[str, Any] | None = None
                if run_record and run_record.effective_settings_json:
                    try:
                        effective_config = json.loads(run_record.effective_settings_json)
                    except Exception as exc:
                        logger.warning("[run_id=%s] Failed to parse effective_settings_json: %s", run_id, exc)
                if effective_config is not None:
                    effective_config = dict(effective_config)
                profile_for_resolutions = decode_json_object_or_none(
                    str(getattr(run_record, "candidate_profile_json", "") or "{}")
                ) if run_record is not None else None
                if effective_config is not None:
                    resolutions = _load_requirement_resolutions(
                        run_record,
                        profile_for_resolutions if isinstance(profile_for_resolutions, dict) else {},
                    )
                    if resolutions:
                        effective_config["_requirement_resolutions"] = resolutions
                replay_context = _resolve_run_replay_context(
                    effective_config=effective_config,
                    run_id=run_id,
                )
                run_mode = str(getattr(run_record, "run_mode", "run_all") or "run_all")
                next_stage = getattr(run_record, "next_stage", None) or "normalize"
                checkpoint_payload: dict[str, Any] | None = None
                checkpoint_container: dict[str, Any] | None = None
                checkpoint_payload_json = getattr(run_record, "checkpoint_payload_json", None)
                if checkpoint_payload_json:
                    try:
                        decoded_checkpoint = json.loads(checkpoint_payload_json)
                        if isinstance(decoded_checkpoint, dict):
                            checkpoint_container = decoded_checkpoint
                            checkpoint_payload_candidate = decoded_checkpoint.get("checkpoint_payload")
                            if isinstance(checkpoint_payload_candidate, dict):
                                checkpoint_payload = checkpoint_payload_candidate
                    except Exception as exc:
                        logger.warning("[run_id=%s] Failed to parse checkpoint payload: %s", run_id, exc)

                set_span_attributes(
                    {
                        "run_mode": run_mode,
                        "next_stage": next_stage,
                        "has_effective_config": effective_config is not None,
                        "has_replay_context": replay_context is not None,
                        "has_checkpoint_payload": checkpoint_payload is not None,
                        **build_langfuse_trace_attributes(
                            session_id=run_id,
                            user_id=str(getattr(run_record, "triggered_by", "") or "").strip() or None,
                            input_payload={
                                "run_id": run_id,
                                "jobs_path": str(getattr(run_record, "jobs_path", "") or jobs_path or ""),
                                "config_path": str(getattr(run_record, "config_path", "") or config_path or ""),
                                "run_mode": run_mode,
                                "next_stage": next_stage if run_mode == "manual_staged" else None,
                                "jobs_input_source": getattr(run_record, "jobs_input_source", None),
                                "candidate_profile_source": getattr(run_record, "candidate_profile_source", None),
                            },
                            metadata={
                                "scope": "control_plane_worker",
                                "backend_type": str(runtime.backend_type),
                                "trigger_source": getattr(run_record, "trigger_source", None),
                                "run_mode": run_mode,
                                "next_stage": next_stage,
                                "has_effective_config": effective_config is not None,
                                "has_replay_context": replay_context is not None,
                                "has_checkpoint_payload": checkpoint_payload is not None,
                                "jobs_input_source": getattr(run_record, "jobs_input_source", None),
                                "candidate_profile_source": getattr(run_record, "candidate_profile_source", None),
                            },
                            extra_attributes={
                                "langfuse.user.id": str(getattr(run_record, "triggered_by", "") or "").strip() or None,
                            },
                        ),
                    }
                )

            # ── Step 3: Early-exit if cancellation already requested ──────────────
            if run_record and run_record.cancel_requested_at is not None:
                logger.info("[run_id=%s] Cancellation already requested — exiting early", run_id)
                cancelled_at = datetime.datetime.now(datetime.timezone.utc)
                _persist_terminal_pipeline_snapshot(
                    run_id=run_id,
                    run_record=run_record,
                    summary={},
                    run_status=RunStatus.CANCELLED,
                    snapshot_at=cancelled_at,
                    **(lease_controller.lifecycle_fence_kwargs() if lease_controller is not None else {}),
                )
                append_event(
                    _run_cancelled_event(run_id, "Run cancelled before pipeline execution started"),
                    client=client,
                )
                set_span_attributes({"run_terminal_status": str(RunStatus.CANCELLED)})
                return

            # ── Step 4: Run pipeline with cooperative cancellation check ──────────
            reporter = PipelineReporter(run_id=run_id)

            def _cancellation_check() -> bool:
                """Lightweight re-read to check if cancel was requested mid-flight."""
                nonlocal _last_cancel_check_at, _last_cancel_check_result
                if lease_controller is not None and lease_controller.ownership_lost:
                    lease_controller.assert_owned()
                now = time.monotonic()
                if (now - _last_cancel_check_at) < 2.0:
                    return _last_cancel_check_result
                _last_cancel_check_at = now
                try:
                    if lease_controller is not None:
                        lease_controller.assert_owned()
                    current_summary = get_run_cancellation_state(run_id)
                    _last_cancel_check_result = bool(
                        current_summary
                        and str(current_summary.get("cancel_requested_at") or "").strip()
                    )
                    _maybe_renew_attempt_lease()
                except AttemptOwnershipLostError:
                    raise
                except Exception:  # noqa: BLE001
                    # Cancellation is best-effort; if run state store is transiently unavailable,
                    # keep pipeline progressing instead of failing mid-run.
                    return _last_cancel_check_result
                return _last_cancel_check_result

            _last_cancel_check_at = 0.0
            _last_cancel_check_result = False
            persisted_snapshot_fingerprints: dict[str, str] = {}

            compatibility_reuse_snapshots = _resolve_compatibility_reuse_snapshots(
                checkpoint_container=checkpoint_container,
                checkpoint_payload=checkpoint_payload,
                effective_config=effective_config,
            )

            def _stage_progress_callback(progress_summary: dict[str, Any]) -> None:
                if lease_controller is not None:
                    lease_controller.assert_owned()
                if run_mode != "run_all":
                    return
                snapshot_time = datetime.datetime.now(datetime.timezone.utc)
                try:
                    _persist_shared_progress_snapshot(
                        run_id=run_id,
                        run_record=run_record,
                        summary=progress_summary,
                        snapshot_at=snapshot_time,
                        client=client,
                        run_status=RunStatus.RUNNING,
                        persisted_snapshot_fingerprints=persisted_snapshot_fingerprints,
                        **(lease_controller.lifecycle_fence_kwargs() if lease_controller is not None else {}),
                    )
                except Exception as exc:
                    logger.warning(
                        "[run_id=%s] Failed to persist run-all progress snapshot after %s: %s",
                        run_id,
                        progress_summary.get("last_completed_stage"),
                        exc,
                    )
                    try:
                        append_event(
                            _snapshot_persist_failed_event(run_id, "stage_progress", str(exc)),
                            client=client,
                        )
                    except Exception as inner:
                        logger.warning(
                            "[run_id=%s] Failed to append stage progress persistence warning event: %s",
                            run_id,
                            inner,
                        )

            _verify_jobs_input_projection(run_record, jobs_path, config_path=config_path)
            run_job_ids = list_run_job_ids_for_run(run_id)

            pipeline_start_stage = (
                replay_context.get("start_stage")
                if run_mode == "stage_replay"
                else next_stage if run_mode == "manual_staged" else None
            )
            pipeline_stop_after_stage = (
                replay_context.get("stop_after_stage")
                if run_mode == "stage_replay"
                else next_stage if run_mode == "manual_staged" else None
            )
            with observe_span(
                "run.execute_pipeline",
                attributes={
                    "run_id": run_id,
                    "run_mode": run_mode,
                    "start_stage": pipeline_start_stage,
                    "stop_after_stage": pipeline_stop_after_stage,
                },
            ):
                summary = run_pipeline(
                    jobs_path=jobs_path,
                    config_path=config_path,
                    reporter=reporter,
                    config=effective_config,
                    run_id=run_id,
                    run_job_ids=run_job_ids or None,
                    cancellation_check=_cancellation_check,
                    start_stage=pipeline_start_stage,
                    stop_after_stage=pipeline_stop_after_stage,
                    checkpoint_payload=checkpoint_payload,
                    reuse_snapshots=compatibility_reuse_snapshots,
                    stage_progress_callback=_stage_progress_callback if run_mode == "run_all" else None,
                    defer_reuse_publication=True,
                )

            deferred_reuse_entries = summary.pop("_deferred_reusable_stage_entries", [])

            paused_after_stage = str(summary.get("paused_after_stage") or "").strip() or None
            if paused_after_stage is not None and _stage_technical_failure(summary) is not None:
                paused_after_stage = None
            if paused_after_stage is not None:
                if lease_controller is not None:
                    lease_controller.assert_owned()
                checkpoint_run = (
                    get_run(run_id, client=client)
                    if isinstance(run_record, PipelineRun)
                    else run_record
                )
                if _run_cancel_requested(checkpoint_run):
                    raise PipelineCancelled("Run cancellation requested before continuation checkpoint")
                checkpoint_time = datetime.datetime.now(datetime.timezone.utc)
                checkpoint_payload_json = _build_manual_checkpoint_payload(
                    run_id=run_id,
                    summary=summary,
                    created_at=checkpoint_time,
                    replay_context=replay_context,
                )
                try:
                    transition: dict[str, Any] = {
                        "status": RunStatus.AWAITING_CONTINUE,
                        "summary": summary,
                        "checkpoint": {
                            "checkpoint_status": "awaiting_continue",
                            "next_stage": summary.get("next_stage"),
                            "last_completed_stage": paused_after_stage,
                            "completed_stages": list(summary.get("completed_stages") or []),
                            "checkpoint_payload_json": checkpoint_payload_json,
                        },
                    }
                    checkpoint_revision = getattr(checkpoint_run, "row_revision", None)
                    if isinstance(checkpoint_revision, int):
                        transition["expected_row_revision"] = checkpoint_revision
                    if lease_controller is not None:
                        transition.update(lease_controller.lifecycle_fence_kwargs())
                    if isinstance(run_record, PipelineRun):
                        transition.update(
                            snapshot_summary=summary,
                            snapshot_status=RunStatus.AWAITING_CONTINUE,
                            snapshot_at=checkpoint_time,
                        )
                    transition["compatibility_fields"] = {
                        "stage_transition_artifacts_json": _build_stage_transition_artifacts_payload(
                            run_id=run_id,
                            summary=summary,
                            finished_at=checkpoint_time,
                            run_status=RunStatus.AWAITING_CONTINUE,
                            degradation_reason="checkpoint_partial_snapshot",
                            prior_stage_transition_artifacts=getattr(
                                run_record,
                                "stage_transition_artifacts_json",
                                None,
                            ),
                            stages_completed_before_segment=list(
                                getattr(run_record, "completed_stages", None) or []
                            ),
                        ),
                    }
                    commit_result = commit_run_lifecycle_transition(run_id, **transition)
                    if isinstance(checkpoint_run, PipelineRun) and isinstance(commit_result, Mapping) and commit_result.get("persistence_status") != "persisted":
                        latest = get_run(run_id, client=client)
                        if _run_cancel_requested(latest):
                            raise PipelineCancelled("Run cancellation won the continuation checkpoint race")
                        reason = commit_result.get("degradation_reason") if isinstance(commit_result, Mapping) else "invalid_result"
                        raise RuntimeError(f"checkpoint_persistence_failed:{reason}")
                    summary["ranking_reuse_publication_status"] = _publish_deferred_reuse_entries_after_commit(
                        run_id=run_id,
                        entries=deferred_reuse_entries,
                        commit_result=commit_result,
                        expected_status=RunStatus.AWAITING_CONTINUE,
                        expected_scope="checkpointed",
                        client=client,
                        lease_controller=lease_controller,
                    )
                    if lease_controller is not None:
                        release_result = _release_attempt_with_retry(
                            lease_controller,
                            "paused",
                            now=checkpoint_time,
                        )
                        if not release_result.get("released") and not release_result.get("ownership_lost"):
                            logger.warning(
                                "[run_id=%s] Checkpoint state persisted but attempt release remains retryable",
                                run_id,
                            )
                except AttemptOwnershipLostError:
                    raise
                except PipelineCancelled:
                    raise
                except Exception as exc:
                    failure_code = "checkpoint_persistence_failed"
                    if deferred_reuse_entries:
                        summary["ranking_reuse_publication_status"] = "ineligible"
                    logger.exception(
                        "[run_id=%s] Required continuation persistence failed after %s: %s",
                        run_id,
                        paused_after_stage,
                        exc,
                    )
                    try:
                        failed_checkpoint = {
                            "checkpoint_status": "failed",
                            "next_stage": summary.get("next_stage"),
                            "last_completed_stage": paused_after_stage,
                            "completed_stages": list(summary.get("completed_stages") or []),
                            "checkpoint_payload_json": checkpoint_payload_json,
                        }
                        failed_transition: dict[str, Any] = {
                            "status": RunStatus.FAILED,
                            "finished_at": checkpoint_time,
                            "summary": summary,
                            "error_stage": paused_after_stage,
                            "error_message": failure_code,
                            "checkpoint": failed_checkpoint,
                        }
                        if lease_controller is not None:
                            failed_transition.update(lease_controller.lifecycle_fence_kwargs())
                        failed_revision = getattr(checkpoint_run, "row_revision", None)
                        if isinstance(failed_revision, int):
                            failed_transition["expected_row_revision"] = failed_revision
                        if isinstance(run_record, PipelineRun):
                            failed_transition.update(
                                snapshot_summary=summary,
                                snapshot_status=RunStatus.FAILED,
                                snapshot_at=checkpoint_time,
                            )
                        commit_run_lifecycle_transition(run_id, **failed_transition)
                    except Exception as checkpoint_exc:
                        logger.warning(
                            "[run_id=%s] Failed to persist terminal checkpoint after continuation persistence failure: %s",
                            run_id,
                            checkpoint_exc,
                        )
                    return
                if _summary_has_reached_stage(summary, "enrich"):
                    try:
                        _persist_mapping_suggestions_snapshot(
                            run_id=run_id,
                            summary=summary,
                            created_at=checkpoint_time,
                            client=client,
                        )
                    except Exception as exc:
                        logger.warning(
                            "[run_id=%s] Failed to persist mapping suggestions snapshot at checkpoint: %s",
                            run_id,
                            exc,
                        )
                        try:
                            append_event(
                                _snapshot_persist_failed_event(run_id, "mapping_suggestions", str(exc)),
                                client=client,
                            )
                        except Exception as inner:
                            logger.warning(
                                "[run_id=%s] Failed to append mapping suggestions persistence warning event: %s",
                                run_id,
                                inner,
                            )
                    if _synonym_propose_enabled_from_run_record(run_record):
                        try:
                            _persist_synonym_proposals_snapshot(
                                run_id=run_id,
                                run_record=run_record,
                                summary=summary,
                                created_at=checkpoint_time,
                                run_status=RunStatus.AWAITING_CONTINUE,
                                client=client,
                            )
                        except Exception as exc:
                            logger.warning(
                                "[run_id=%s] Failed to persist synonym proposals snapshot at checkpoint: %s",
                                run_id,
                                exc,
                            )
                            try:
                                append_event(
                                    _snapshot_persist_failed_event(run_id, "synonym_proposals", str(exc)),
                                    client=client,
                                )
                            except Exception as inner:
                                logger.warning(
                                    "[run_id=%s] Failed to append synonym proposals persistence warning event: %s",
                                    run_id,
                                    inner,
                                )
                append_event(
                    RunEvent(
                        run_id=run_id,
                        event_id=str(uuid.uuid4()),
                        stage="stage_checkpoint",
                        level="info",
                        message=f"Paused after {paused_after_stage}; next stage: {summary.get('next_stage') or 'complete'}",
                        created_at=checkpoint_time,
                    ),
                    client=client,
                )
                set_span_attributes({
                    "run_terminal_status": str(RunStatus.AWAITING_CONTINUE),
                    "paused_after_stage": paused_after_stage,
                })
                return

            # ── Step 5: Terminalize or park for review ───────────────────────────
            with observe_span(
                "run.finalize_status",
                attributes={
                    "run_id": run_id,
                    "run_mode": run_mode,
                },
            ):
                cv_debug_records = [
                    item for item in list(summary.get("cv_generation_debug_records") or [])
                    if isinstance(item, dict)
                ]
                _persist_cv_validation_quarantine_records(
                    run_id=run_id,
                    records=cv_debug_records,
                )
                auto_accepted_count = 0
                pending_review_required = 0
                pending_review_required_missing_job_url = 0
                review_reason_counts: dict[str, int] = {}
                for record in cv_debug_records:
                    if str(record.get("status") or "").strip() != "review_required":
                        continue
                    reason_code = _map_review_required_reason_code(record)
                    review_reason_counts[reason_code] = int(review_reason_counts.get(reason_code, 0)) + 1
                    if not is_review_resolution_pending(record.get("resolution_status")):
                        continue
                    pending_review_required += 1
                    if not str(record.get("job_url") or "").strip():
                        pending_review_required_missing_job_url += 1
                summary["review_required_total"] = int(sum(review_reason_counts.values()))
                summary["review_required_auto_accepted"] = int(auto_accepted_count)
                summary["review_required_remaining"] = int(pending_review_required)
                summary["review_required_remaining_missing_job_url"] = int(pending_review_required_missing_job_url)
                summary["review_required_reason_counts"] = dict(review_reason_counts)
                current_determinism_index: dict[tuple[str, str], tuple[str, str]] = {}
                for record in cv_debug_records:
                    status_value = str(record.get("status") or "").strip()
                    if status_value not in {"accepted", "review_required", "not_validated", "pdf_failed", "validation_failed", "generation_failed", "persistence_failed"}:
                        continue
                    input_fp = str(record.get("cv_generation_input_fingerprint") or "").strip()
                    evidence_fp = str(record.get("validation_evidence_fingerprint") or "").strip()
                    job_url = str(record.get("job_url") or "").strip()
                    if not input_fp or not evidence_fp:
                        continue
                    current_determinism_index[(input_fp, evidence_fp)] = (status_value, job_url)

                if current_determinism_index:
                    try:
                        prior_runs = list_run_cv_generation_debug_snapshots(
                            exclude_run_id=run_id,
                            limit=50,
                        )
                    except Exception:
                        prior_runs = []
                    mismatches: list[dict[str, str]] = []
                    for prior in prior_runs:
                        prior_debug_json = str(prior.get("cv_generation_debug_json") or "").strip()
                        if not prior_debug_json:
                            continue
                        try:
                            prior_payload = json.loads(prior_debug_json)
                        except Exception:
                            continue
                        if not isinstance(prior_payload, dict):
                            continue
                        prior_records = list(prior_payload.get("debug_records") or prior_payload.get("cv_generation_debug_records") or [])
                        for prior_record in prior_records:
                            if not isinstance(prior_record, dict):
                                continue
                            prior_status = str(prior_record.get("status") or "").strip()
                            prior_input_fp = str(prior_record.get("cv_generation_input_fingerprint") or "").strip()
                            prior_evidence_fp = str(prior_record.get("validation_evidence_fingerprint") or "").strip()
                            if not prior_input_fp or not prior_evidence_fp:
                                continue
                            key = (prior_input_fp, prior_evidence_fp)
                            current = current_determinism_index.get(key)
                            if current is None:
                                continue
                            current_status, current_job_url = current
                            if current_status == prior_status:
                                continue
                            mismatches.append(
                                {
                                    "prior_run_id": str(prior.get("run_id") or ""),
                                    "job_url": current_job_url,
                                    "input_fingerprint": prior_input_fp,
                                    "validation_evidence_fingerprint": prior_evidence_fp,
                                    "current_status": current_status,
                                    "prior_status": prior_status,
                                }
                            )
                            if len(mismatches) >= 10:
                                break
                        if len(mismatches) >= 10:
                            break
                    if mismatches:
                        append_event(
                            RunEvent(
                                run_id=run_id,
                                event_id=str(uuid.uuid4()),
                                stage="determinism_violation",
                                level="warning",
                                message=(
                                    "Determinism violation: same input+validation evidence fingerprint yielded "
                                    f"different terminal status in {len(mismatches)} case(s)."
                                ),
                                created_at=datetime.datetime.now(datetime.timezone.utc),
                                payload_json=json.dumps(
                                    {
                                        "mismatch_count": len(mismatches),
                                        "mismatches": mismatches,
                                    },
                                    ensure_ascii=False,
                                ),
                            ),
                            client=client,
                        )
                technical_failure = _stage_technical_failure(summary)
                terminal_status = RunStatus.FAILED if technical_failure is not None else RunStatus.SUCCEEDED
                if terminal_status is RunStatus.FAILED and deferred_reuse_entries:
                    summary["ranking_reuse_publication_status"] = "ineligible"
                atomic_terminal_artifacts = isinstance(run_record, PipelineRun)
                terminal_run = (
                    get_run(run_id, client=client)
                    if atomic_terminal_artifacts
                    else run_record
                )
                if _run_cancel_requested(terminal_run):
                    raise PipelineCancelled("Run cancellation requested before terminal persistence")
                terminal_revision = getattr(terminal_run, "row_revision", None)
                finished_at = datetime.datetime.now(datetime.timezone.utc)
                artifact_snapshot_at = finished_at
                set_span_attributes(
                    {
                        "review_required_total": int(sum(review_reason_counts.values())),
                        "review_required_remaining": int(pending_review_required),
                        "review_required_remaining_missing_job_url": int(pending_review_required_missing_job_url),
                        "run_terminal_status": str(terminal_status),
                    }
                )
                attempt_terminal_persisted = False
                if lease_controller is not None:
                    lease_controller.assert_owned()
                try:
                    append_event(
                        RunEvent(
                            run_id=run_id,
                            event_id=str(uuid.uuid4()),
                            stage="run_attempt",
                            level="info",
                            message="Run attempt finished",
                            created_at=datetime.datetime.now(datetime.timezone.utc),
                            payload_json=json.dumps(
                                _run_attempt_event_payload(
                                    attempt_id=attempt_id,
                                    status=str(terminal_status.value),
                                    rq_job_id=attempt_queue_job_id,
                                    worker_id=worker_id,
                                    worker_pid=worker_pid,
                                    owner_token=owner_token,
                                    heartbeat_at=finished_at,
                                    finished_at=finished_at,
                                ),
                                ensure_ascii=False,
                            ),
                        ),
                        client=client,
                    )
                    attempt_terminal_persisted = True
                except Exception as inner:
                    logger.warning("[run_id=%s] Failed to append run attempt terminal event: %s", run_id, inner)

                if terminal_status == RunStatus.SUCCEEDED and not attempt_terminal_persisted:
                    raise RuntimeError("attempt_terminal_event_persist_failed")

                stage_sequence = PIPELINE_STAGE_SEQUENCE
                if technical_failure is not None:
                    failure_stage = technical_failure["stage"]
                    failure_index = stage_sequence.index(failure_stage)
                    completed_stages = list(stage_sequence[:failure_index])
                    last_completed_stage = completed_stages[-1] if completed_stages else None
                    next_stage = failure_stage
                else:
                    completed_stages = list(stage_sequence)
                    last_completed_stage = completed_stages[-1]
                    next_stage = None
                if pending_review_required > 0:
                    append_event(
                        RunEvent(
                            run_id=run_id,
                            event_id=str(uuid.uuid4()),
                            stage="cv_review_required",
                            level="warning",
                            message=(
                                f"Review required: {pending_review_required} CV item(s) pending operator action. "
                                f"Auto-accepted={auto_accepted_count}."
                            ),
                            created_at=datetime.datetime.now(datetime.timezone.utc),
                            payload_json=json.dumps(
                                {
                                    "review_required_total": int(sum(review_reason_counts.values())),
                                    "auto_accepted": int(auto_accepted_count),
                                    "remaining": int(pending_review_required),
                                    "remaining_missing_job_url": int(pending_review_required_missing_job_url),
                                    "reason_counts": dict(review_reason_counts),
                                },
                                ensure_ascii=False,
                            ),
                        ),
                        client=client,
                    )
                final_checkpoint_payload = summary.get("checkpoint_payload")
                if isinstance(final_checkpoint_payload, dict):
                    checkpoint_payload_json = json.dumps(
                        {
                            "checkpoint_payload": final_checkpoint_payload,
                            "replay_context": replay_context,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                if technical_failure is not None:
                    terminal_checkpoint = {
                        "checkpoint_status": "failed",
                        "next_stage": next_stage,
                        "last_completed_stage": last_completed_stage,
                        "completed_stages": completed_stages,
                        "checkpoint_payload_json": checkpoint_payload_json,
                    }
                elif pending_review_required > 0:
                    terminal_checkpoint = {
                        "checkpoint_status": "awaiting_review",
                        "next_stage": None,
                        "last_completed_stage": "cv_generation",
                        "completed_stages": completed_stages,
                        "checkpoint_payload_json": checkpoint_payload_json,
                    }
                elif run_mode == "manual_staged" or checkpoint_payload_json is not None:
                    terminal_checkpoint = {
                        "checkpoint_status": "completed",
                        "next_stage": None,
                        "last_completed_stage": "cv_generation",
                        "completed_stages": completed_stages,
                        "checkpoint_payload_json": checkpoint_payload_json,
                    }
                else:
                    # Preserve legacy/mock summaries as non-resumable progress.
                    terminal_checkpoint = {
                        "checkpoint_status": None,
                        "next_stage": None,
                        "last_completed_stage": "cv_generation",
                        "completed_stages": completed_stages,
                        "checkpoint_payload_json": None,
                    }
                terminal_stage_artifacts_json = _build_stage_transition_artifacts_payload(
                    run_id=run_id,
                    summary=summary,
                    finished_at=artifact_snapshot_at,
                    run_status=terminal_status,
                    prior_stage_transition_artifacts=getattr(
                        run_record, "stage_transition_artifacts_json", None
                    ),
                    stages_completed_before_segment=list(
                        getattr(run_record, "completed_stages", None) or []
                    ),
                )
                export_results = list(summary.get("export_results") or [])
                terminal_transition: dict[str, Any] = {
                    "status": terminal_status,
                    "finished_at": finished_at,
                    "summary": summary,
                    "checkpoint": terminal_checkpoint,
                    "compatibility_fields": {
                        "stage_transition_artifacts_json": terminal_stage_artifacts_json,
                    },
                }
                if atomic_terminal_artifacts:
                    terminal_transition["compatibility_fields"].update({
                        "effective_settings_json": json.dumps(effective_config, ensure_ascii=False),
                        "results_export_json": _build_results_export_payload(
                            run_id=run_id,
                            run_record=run_record,
                            effective_config=effective_config,
                            summary=summary,
                            export_results=export_results,
                            finished_at=artifact_snapshot_at,
                            replay_context=replay_context,
                            terminal_status=terminal_status,
                        ),
                        "cv_generation_debug_json": _build_cv_generation_debug_payload(
                            run_id=run_id,
                            run_record=run_record,
                            summary=summary,
                            finished_at=finished_at,
                            effective_config=effective_config,
                            terminal_status=terminal_status,
                        ),
                        "settings_used_json": _build_settings_used_payload(
                            run_id=run_id,
                            run_record=run_record,
                            effective_config=effective_config,
                            config_path=config_path,
                            finished_at=artifact_snapshot_at,
                            replay_context=replay_context,
                        ),
                    })
                if atomic_terminal_artifacts and isinstance(terminal_revision, int):
                    terminal_transition["expected_row_revision"] = terminal_revision
                if technical_failure is not None:
                    terminal_transition.update(
                        error_stage=technical_failure["stage"],
                        error_message=technical_failure["failure_code"],
                    )
                if isinstance(run_record, PipelineRun):
                    terminal_transition.update(
                        snapshot_summary=summary,
                        snapshot_status=terminal_status,
                        snapshot_at=artifact_snapshot_at,
                    )
                if lease_controller is not None:
                    terminal_transition.update(lease_controller.lifecycle_fence_kwargs())
                commit_result = commit_run_lifecycle_transition(run_id, **terminal_transition)
                if atomic_terminal_artifacts and isinstance(commit_result, Mapping) and commit_result.get("persistence_status") != "persisted":
                    latest = get_run(run_id, client=client)
                    if _run_cancel_requested(latest):
                        raise PipelineCancelled("Run cancellation won the terminal persistence race")
                    reason = commit_result.get("degradation_reason") if isinstance(commit_result, Mapping) else "invalid_result"
                    raise RuntimeError(f"terminal_persistence_failed:{reason}")
                if terminal_status is RunStatus.SUCCEEDED:
                    summary["ranking_reuse_publication_status"] = _publish_deferred_reuse_entries_after_commit(
                        run_id=run_id,
                        entries=deferred_reuse_entries,
                        commit_result=commit_result,
                        expected_status=RunStatus.SUCCEEDED,
                        expected_scope="succeeded",
                        client=client,
                        lease_controller=lease_controller,
                    )
                if lease_controller is not None:
                    release_result = lease_controller.release(str(terminal_status.value), now=finished_at)
                    if not release_result.get("released") and not release_result.get("ownership_lost"):
                        logger.warning(
                            "[run_id=%s] Terminal state persisted but attempt release remains retryable",
                            run_id,
                        )

                if not atomic_terminal_artifacts:
                    try:
                        update_run_results_export(
                            run_id,
                            _build_results_export_payload(
                                run_id=run_id,
                                run_record=run_record,
                                effective_config=effective_config,
                                summary=summary,
                                export_results=export_results,
                                finished_at=artifact_snapshot_at,
                                replay_context=replay_context,
                                terminal_status=terminal_status,
                            ),
                            client=client,
                        )
                    except Exception as exc:
                        logger.warning("[run_id=%s] Failed to persist results export snapshot: %s", run_id, exc)
                    try:
                        update_run_cv_generation_debug(
                            run_id,
                            _build_cv_generation_debug_payload(
                                run_id=run_id,
                                run_record=run_record,
                                summary=summary,
                                finished_at=finished_at,
                                effective_config=effective_config,
                                terminal_status=terminal_status,
                            ),
                            client=client,
                        )
                    except Exception as exc:
                        logger.warning("[run_id=%s] Failed to persist CV generation debug snapshot: %s", run_id, exc)
                    try:
                        update_run_settings_used(
                            run_id,
                            _build_settings_used_payload(
                                run_id=run_id,
                                run_record=run_record,
                                effective_config=effective_config,
                                config_path=config_path,
                                finished_at=artifact_snapshot_at,
                                replay_context=replay_context,
                            ),
                            client=client,
                        )
                    except Exception as exc:
                        logger.warning("[run_id=%s] Failed to persist settings-used snapshot: %s", run_id, exc)

                accepted_debug_count = sum(
                    1
                    for record in cv_debug_records
                    if str(record.get("status") or "").strip() == "accepted"
                )
                attempted_debug_count = sum(
                    1
                    for record in cv_debug_records
                    if str(record.get("status") or "").strip()
                    in {"accepted", "review_required", "not_validated", "pdf_failed", "validation_failed", "generation_failed", "persistence_failed"}
                )
                attempted_summary_count = int(summary.get("cv_generation_attempted") or 0)
                if attempted_summary_count > 0 and not cv_debug_records:
                    append_event(
                        RunEvent(
                            run_id=run_id,
                            event_id=str(uuid.uuid4()),
                            stage="artifact_persist_incomplete",
                            level="warning",
                            message="CV debug artifact empty despite CV generation terminal events.",
                            created_at=datetime.datetime.now(datetime.timezone.utc),
                        ),
                        client=client,
                    )
                if int(summary.get("cvs_generated") or 0) < accepted_debug_count:
                    append_event(
                        RunEvent(
                            run_id=run_id,
                            event_id=str(uuid.uuid4()),
                            stage="artifact_invariant_warning",
                            level="warning",
                            message=(
                                f"Accepted CV invariant mismatch: accepted_debug={accepted_debug_count}, "
                                f"cvs_generated={int(summary.get('cvs_generated') or 0)}"
                            ),
                            created_at=datetime.datetime.now(datetime.timezone.utc),
                        ),
                        client=client,
                    )

                persisted_run = get_run(run_id, client=client)
                missing_effective = not str(getattr(persisted_run, "effective_settings_json", "") or "").strip()
                missing_debug = not str(getattr(persisted_run, "cv_generation_debug_json", "") or "").strip()
                missing_settings_used = not str(getattr(persisted_run, "settings_used_json", "") or "").strip()
                missing_stage_artifacts = not str(getattr(persisted_run, "stage_transition_artifacts_json", "") or "").strip()
                if missing_effective or missing_debug or missing_settings_used or missing_stage_artifacts:
                    append_event(
                        RunEvent(
                            run_id=run_id,
                            event_id=str(uuid.uuid4()),
                            stage="artifact_persist_incomplete",
                            level="warning",
                            message=(
                                "Detected missing persisted artifacts; retrying once "
                                f"(effective={missing_effective}, cv_debug={missing_debug}, settings_used={missing_settings_used}, stage_artifacts={missing_stage_artifacts})."
                            ),
                            created_at=datetime.datetime.now(datetime.timezone.utc),
                        ),
                        client=client,
                    )
                    logger.error(
                        "[run_id=%s] Required terminal artifacts were not visible after a persisted transition",
                        run_id,
                    )
                    if not atomic_terminal_artifacts:
                        if missing_effective:
                            update_run_effective_settings(
                                run_id,
                                json.dumps(effective_config, ensure_ascii=False),
                                client=client,
                            )
                        if missing_debug:
                            update_run_cv_generation_debug(
                                run_id,
                                _build_cv_generation_debug_payload(
                                    run_id=run_id,
                                    run_record=run_record,
                                    summary=summary,
                                    finished_at=artifact_snapshot_at,
                                    effective_config=effective_config,
                                    terminal_status=terminal_status,
                                ),
                                client=client,
                            )
                        if missing_settings_used:
                            update_run_settings_used(
                                run_id,
                                _build_settings_used_payload(
                                    run_id=run_id,
                                    run_record=run_record,
                                    effective_config=effective_config,
                                    config_path=config_path,
                                    finished_at=artifact_snapshot_at,
                                    replay_context=replay_context,
                                ),
                                client=client,
                            )
                if _summary_has_reached_stage(summary, "enrich"):
                    snapshot_created_at = finished_at or datetime.datetime.now(datetime.timezone.utc)
                    mapping_fingerprint = _mapping_suggestions_fingerprint(summary)
                    if persisted_snapshot_fingerprints.get("mapping") != mapping_fingerprint:
                        try:
                            _persist_mapping_suggestions_snapshot(
                                run_id=run_id,
                                summary=summary,
                                created_at=snapshot_created_at,
                                client=client,
                            )
                            persisted_snapshot_fingerprints["mapping"] = mapping_fingerprint
                        except Exception as exc:
                            logger.warning("[run_id=%s] Failed to persist mapping suggestions snapshot: %s", run_id, exc)
                            try:
                                append_event(
                                    _snapshot_persist_failed_event(run_id, "mapping_suggestions", str(exc)),
                                    client=client,
                                )
                            except Exception as inner:
                                logger.warning(
                                    "[run_id=%s] Failed to append mapping suggestions persistence warning event: %s",
                                    run_id,
                                    inner,
                                )
                    if _synonym_propose_enabled_from_run_record(run_record):
                        synonym_fingerprint = _synonym_proposals_input_fingerprint(run_record, summary)
                        if persisted_snapshot_fingerprints.get("synonyms") != synonym_fingerprint:
                            try:
                                _persist_synonym_proposals_snapshot(
                                    run_id=run_id,
                                    run_record=run_record,
                                    summary=summary,
                                    created_at=snapshot_created_at,
                                    run_status=terminal_status,
                                    client=client,
                                )
                                persisted_snapshot_fingerprints["synonyms"] = synonym_fingerprint
                            except Exception as exc:
                                logger.warning("[run_id=%s] Failed to persist synonym proposals snapshot: %s", run_id, exc)
                                try:
                                    append_event(
                                        _snapshot_persist_failed_event(run_id, "synonym_proposals", str(exc)),
                                        client=client,
                                    )
                                except Exception as inner:
                                    logger.warning(
                                        "[run_id=%s] Failed to append synonym proposals persistence warning event: %s",
                                        run_id,
                                        inner,
                                    )
                try:
                    persist_terminal_run_artifact_mirror(run_id=run_id)
                except Exception as mirror_exc:
                    logger.warning("[run_id=%s] Failed to persist terminal artifact mirror: %s", run_id, mirror_exc)

        except AttemptOwnershipLostError as exc:
            # ── Step 5 (fenced): Ownership lost to another worker/reconciler ──────
            if lease_controller is not None:
                lease_controller.stop_heartbeat()
            lost_at = datetime.datetime.now(datetime.timezone.utc)
            reason = (
                lease_controller.ownership_lost_reason
                if lease_controller is not None and lease_controller.ownership_lost_reason
                else "ownership_lost"
            )
            logger.warning(
                "[run_id=%s] Aborting attempt %s after ownership loss (%s): %s",
                run_id,
                attempt_id,
                reason,
                exc,
            )
            set_span_attributes(
                {
                    "run_attempt_ownership_lost": True,
                    "run_attempt_ownership_lost_reason": reason,
                }
            )
            try:
                append_event(
                    RunEvent(
                        run_id=run_id,
                        event_id=str(uuid.uuid4()),
                        stage="run_attempt_ownership_lost",
                        level="warning",
                        message=f"Run attempt aborted after ownership loss ({reason})",
                        created_at=lost_at,
                        payload_json=json.dumps(
                            {
                                "attempt_id": attempt_id,
                                "owner_token": owner_token,
                                "worker_id": worker_id,
                                "reason": reason,
                            },
                            ensure_ascii=False,
                        ),
                    ),
                    client=client,
                )
            except Exception as inner:
                logger.warning("[run_id=%s] Failed to append ownership_lost event: %s", run_id, inner)
            return

        except PipelineCancelled as exc:
            # ── Step 5 (alt): Pipeline was cancelled at a checkpoint ──────────────
            has_pipeline_summary = bool(summary)
            summary["ranking_reuse_publication_status"] = "ineligible"
            if lease_controller is not None:
                lease_controller.stop_heartbeat()
                if not lease_controller.verify_ownership():
                    logger.warning(
                        "[run_id=%s] Skipping cancelled terminalization for attempt %s after ownership loss",
                        run_id,
                        attempt_id,
                    )
                    return
            logger.info("[run_id=%s] Pipeline cancelled at checkpoint: %s", run_id, exc)
            cancelled_at = datetime.datetime.now(datetime.timezone.utc)
            set_span_attributes({"run_terminal_status": str(RunStatus.CANCELLED)})
            try:
                append_event(
                    RunEvent(
                        run_id=run_id,
                        event_id=str(uuid.uuid4()),
                        stage="run_attempt",
                        level="info",
                        message="Run attempt cancelled",
                        created_at=cancelled_at,
                        payload_json=json.dumps(
                            _run_attempt_event_payload(
                                attempt_id=attempt_id,
                                status=RunStatus.CANCELLED.value,
                                rq_job_id=attempt_queue_job_id,
                                worker_id=worker_id,
                                worker_pid=worker_pid,
                                owner_token=owner_token,
                                heartbeat_at=cancelled_at,
                                finished_at=cancelled_at,
                                error_classification="canceled",
                                error_summary="cancel_requested",
                                retry_eligible=False,
                            ),
                            ensure_ascii=False,
                        ),
                    ),
                    client=client,
                )
            except Exception as inner:
                logger.warning("[run_id=%s] Failed to append run attempt cancelled event: %s", run_id, inner)
            terminal_persisted = False
            if has_pipeline_summary:
                try:
                    _persist_shared_progress_snapshot(
                        run_id=run_id,
                        run_record=run_record,
                        summary=summary,
                        snapshot_at=cancelled_at,
                        client=client,
                        run_status=RunStatus.CANCELLED,
                        **(lease_controller.lifecycle_fence_kwargs() if lease_controller is not None else {}),
                    )
                    terminal_persisted = True
                except Exception as persist_exc:
                    logger.warning(
                        "[run_id=%s] Failed to persist partial progress snapshot for cancelled run: %s",
                        run_id,
                        persist_exc,
                    )
            else:
                try:
                    _persist_terminal_pipeline_snapshot(
                        run_id=run_id,
                        run_record=run_record,
                        summary={"ranking_reuse_publication_status": "ineligible"},
                        run_status=RunStatus.CANCELLED,
                        snapshot_at=cancelled_at,
                        **(lease_controller.lifecycle_fence_kwargs() if lease_controller is not None else {}),
                    )
                    terminal_persisted = True
                except Exception as persist_exc:
                    logger.warning(
                        "[run_id=%s] Failed to terminalize normalized cancelled run: %s",
                        run_id,
                        persist_exc,
                    )
            if terminal_persisted and lease_controller is not None:
                release_res = lease_controller.release(RunStatus.CANCELLED.value, now=cancelled_at)
                if release_res.get("ownership_lost"):
                    return
            try:
                append_event(
                    _run_cancelled_event(run_id, f"Run cancelled at pipeline checkpoint: {exc}"),
                    client=client,
                )
            except Exception as inner:
                logger.warning("[run_id=%s] Failed to write cancellation event: %s", run_id, inner)
            try:
                persist_terminal_run_artifact_mirror(run_id=run_id)
            except Exception as mirror_exc:
                logger.warning("[run_id=%s] Failed to persist terminal artifact mirror: %s", run_id, mirror_exc)

        except Exception as exc:
            # ── Step 7: Unexpected pipeline failure ───────────────────────────────
            has_pipeline_summary = bool(summary)
            summary["ranking_reuse_publication_status"] = "ineligible"
            if lease_controller is not None:
                lease_controller.stop_heartbeat()
                if not lease_controller.verify_ownership():
                    logger.warning(
                        "[run_id=%s] Skipping failure terminalization for attempt %s after ownership loss: %s",
                        run_id,
                        attempt_id,
                        exc,
                    )
                    return
            logger.exception("[run_id=%s] Pipeline failed: %s", run_id, exc)
            failed_at = datetime.datetime.now(datetime.timezone.utc)
            if lease_controller is not None and lease_controller._claimed_in_sqlite:
                # The owner-token-conditional SQLite write is the authority. The
                # event below is only a best-effort history/display record.
                classification = classify_exception_for_retry(exc)
                intent_event = RunEvent(
                    run_id=run_id,
                    event_id=str(uuid.uuid4()),
                    stage="run_attempt_failure_intent",
                    level="error",
                    message="Run attempt failure intent recorded; awaiting owner exit",
                    created_at=failed_at,
                    payload_json=json.dumps(
                        {
                            "attempt_id": attempt_id,
                            "owner_token": owner_token,
                            "worker_id": worker_id,
                            "worker_pid": worker_pid,
                            "queue_job_id": attempt_queue_job_id,
                            "failure_at": iso_or_none(failed_at),
                            "error_classification": classification.classification,
                            "error_summary": classification.summary,
                            "error_details": classification.details,
                        },
                        ensure_ascii=False,
                    ),
                )
                try:
                    durable_intent = record_run_attempt_failure_intent(
                        run_id=run_id,
                        attempt_id=attempt_id,
                        owner_token=owner_token,
                        diagnostic_message=intent_event.payload_json,
                        now=failed_at,
                        database_path=database_path,
                    )
                    if not durable_intent.get("recorded"):
                        logger.warning(
                            "[run_id=%s] Failure intent rejected for attempt %s: %s",
                            run_id,
                            attempt_id,
                            durable_intent.get("reason"),
                        )
                    else:
                        set_span_attributes({
                            "run_terminal_status": str(RunStatus.FAILED),
                            "run_attempt_failure_intent": True,
                        })
                        try:
                            append_event(intent_event, client=client)
                        except Exception as event_exc:
                            logger.warning(
                                "[run_id=%s] Failure intent is durable but history event append failed: %s",
                                run_id,
                                event_exc,
                            )
                except Exception as intent_exc:
                    logger.warning(
                        "[run_id=%s] Failed to persist failure intent; retaining attempt ownership: %s",
                        run_id,
                        intent_exc,
                    )
                return
            set_span_attributes({
                "run_terminal_status": str(RunStatus.FAILED),
                "error.message": str(exc),
            })
            error_detail_limit = getattr(settings, "error_detail_limit", 2048) if settings is not None else 2048
            classification = classify_exception_for_retry(exc)
            try:
                append_event(
                    RunEvent(
                        run_id=run_id,
                        event_id=str(uuid.uuid4()),
                        stage="run_attempt",
                        level="error",
                        message="Run attempt failed",
                        created_at=failed_at,
                        payload_json=json.dumps(
                            _run_attempt_event_payload(
                                attempt_id=attempt_id,
                                status=RunStatus.FAILED.value,
                                rq_job_id=attempt_queue_job_id,
                                worker_id=worker_id,
                                worker_pid=worker_pid,
                                owner_token=owner_token,
                                heartbeat_at=failed_at,
                                finished_at=failed_at,
                                error_classification=classification.classification,
                                error_summary=classification.summary,
                                error_details=classification.details,
                                error_details_max_chars=error_detail_limit,
                                retry_eligible=(classification.classification in {"transient", "unknown"}),
                            ),
                            ensure_ascii=False,
                        ),
                    ),
                    client=client,
                )
            except Exception as inner:
                logger.warning("[run_id=%s] Failed to append run attempt failed event: %s", run_id, inner)
            terminal_persisted = False
            if has_pipeline_summary:
                try:
                    _persist_shared_progress_snapshot(
                        run_id=run_id,
                        run_record=run_record,
                        summary=summary,
                        snapshot_at=failed_at,
                        client=client,
                        run_status=RunStatus.FAILED,
                        **(lease_controller.lifecycle_fence_kwargs() if lease_controller is not None else {}),
                        error_message=str(exc),
                        error_stage=(
                            "jobs_input_integrity"
                            if isinstance(exc, JobsInputIntegrityError)
                            else None
                        ),
                    )
                    terminal_persisted = True
                except Exception as persist_exc:
                    logger.warning(
                        "[run_id=%s] Failed to persist partial progress snapshot for failed run: %s",
                        run_id,
                        persist_exc,
                    )
            else:
                try:
                    _persist_terminal_pipeline_snapshot(
                        run_id=run_id,
                        run_record=run_record,
                        summary={"ranking_reuse_publication_status": "ineligible"},
                        run_status=RunStatus.FAILED,
                        snapshot_at=failed_at,
                        **(lease_controller.lifecycle_fence_kwargs() if lease_controller is not None else {}),
                        error_message=str(exc),
                        error_stage=(
                            "jobs_input_integrity"
                            if isinstance(exc, JobsInputIntegrityError)
                            else None
                        ),
                    )
                    terminal_persisted = True
                except Exception as persist_exc:
                    logger.warning(
                        "[run_id=%s] Failed to terminalize normalized failed run: %s",
                        run_id,
                        persist_exc,
                    )
            if terminal_persisted and lease_controller is not None:
                release_res = lease_controller.release(
                    RunStatus.FAILED.value,
                    now=failed_at,
                    diagnostic_code=classification.classification,
                    diagnostic_message=classification.summary,
                )
                if release_res.get("ownership_lost"):
                    return
            try:
                append_event(
                    RunEvent(
                        run_id=run_id,
                        event_id=str(uuid.uuid4()),
                        stage="pipeline_failed",
                        level="error",
                        message=str(exc),
                        created_at=failed_at,
                    ),
                    client=client,
                )
            except Exception as inner:
                logger.warning("[run_id=%s] Failed to write failure event: %s", run_id, inner)
            try:
                persist_terminal_run_artifact_mirror(run_id=run_id)
            except Exception as mirror_exc:
                logger.warning("[run_id=%s] Failed to persist terminal artifact mirror: %s", run_id, mirror_exc)

        finally:
            if lease_controller is not None:
                lease_controller.stop_heartbeat()
            if delivery_lease is not None:
                release_process_event_delivery_loop(
                    delivery_lease,
                    final_drain=True,
                    shutdown_deadline=time.monotonic() + 5.5,
                )
            from fitcv.llm_runtime import close_ranking_transport_pool

            close_ranking_transport_pool()










