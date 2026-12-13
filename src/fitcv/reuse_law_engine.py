"""@meta
name: reuse_law_engine
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.exact-match-late-stage-reuse
responsibility:
  - Provide reusable policy-gate helpers for cross-stage reuse decisions.
inputs:
  - Stage semantic/runtime fingerprints and policy gate inputs
outputs:
  - Deterministic reuse identities, decisions, and provenance payloads
lifecycle:
  - status: active
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any


_SUCCEEDED_SCOPE_ALIASES = ("succeeded", "succeeded_only")
_CHECKPOINTED_SCOPE_ALIASES = ("checkpointed", "awaiting_continue")
_ELIGIBLE_SOURCE_SCOPES: dict[str, tuple[str, ...]] = {
    "succeeded_only": ("succeeded", "succeeded_only"),
    "succeeded": ("succeeded", "succeeded_only"),
    "succeeded_or_checkpointed": (
        "succeeded",
        "checkpointed",
        "succeeded_only",
        "succeeded_or_checkpointed",
    ),
}


def _sha256_json(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ReuseIdentity:
    stage: str
    scope_tier: str
    proposal_semantic_id: str
    runtime_invariance_id: str
    stage_input_fingerprint: str
    candidate_revision_fingerprint: str | None
    source_fingerprint: str | None
    final_reuse_key: str


@dataclass(frozen=True)
class ReuseDecision:
    enabled: bool
    seed_available: bool
    runtime_match: bool
    semantic_match: bool
    soft_blocked: bool
    scope_tier: str
    seed_run_id: str | None
    seed_created_at: str | None
    identity_match: bool
    artifact_match: bool
    invalidated_units: tuple[str, ...]
    stage: str
    reuse_key: str


def build_identity(
    stage: str,
    semantic_payload: dict[str, Any] | None,
    runtime_payload: dict[str, Any] | None,
    scope_tier: str = "dataset",
    *,
    stage_input_fingerprint: str | None = None,
    candidate_revision_fingerprint: str | None = None,
    source_fingerprint: str | None = None,
) -> ReuseIdentity:
    stage_name = str(stage or "").strip()
    if not stage_name:
        raise ValueError("reuse_identity_stage_required")
    semantic = dict(semantic_payload or {})
    runtime = dict(runtime_payload or {})
    scope = str(scope_tier or "dataset").strip().lower() or "dataset"
    if scope not in {"strict", "dataset", "global"}:
        scope = "dataset"
    semantic_fields = {
        "field": str(semantic.get("field") or ""),
        "alias": str(semantic.get("alias") or ""),
        "canonical": str(semantic.get("canonical") or ""),
        "sorted_candidates": [str(x) for x in list(semantic.get("sorted_candidates") or [])],
        "family": str(semantic.get("family") or ""),
    }
    runtime_fields = {
        "provider": str(runtime.get("provider") or ""),
        "model": str(runtime.get("model") or ""),
        "prompt_version": str(runtime.get("prompt_version") or ""),
        "triage_version": str(runtime.get("triage_version") or ""),
        "semantic_settings_hash": str(runtime.get("semantic_settings_hash") or ""),
        "guardrail_flags": [str(x) for x in list(runtime.get("guardrail_flags") or [])],
    }
    if not any(semantic_fields.values()) and not any(runtime_fields.values()):
        raise ValueError("reuse_identity_inputs_required")
    proposal_semantic_id = _sha256_json(semantic_fields)
    runtime_invariance_id = _sha256_json(runtime_fields)
    candidate_revision = str(
        candidate_revision_fingerprint
        or semantic.get("candidate_revision")
        or semantic.get("candidate_profile_revision")
        or runtime.get("candidate_revision")
        or ""
    ).strip() or None
    source = str(
        source_fingerprint
        or semantic.get("source_fingerprint")
        or semantic.get("raw_job_fingerprint")
        or runtime.get("source_fingerprint")
        or ""
    ).strip() or None
    stage_input = str(stage_input_fingerprint or "").strip() or _sha256_json(
        {
            "semantic": semantic_fields,
            "runtime": runtime_fields,
            "source_fingerprint": source,
            "candidate_revision_fingerprint": candidate_revision,
        }
    )
    final_reuse_key = _sha256_json(
        {
            "proposal_semantic_id": proposal_semantic_id,
            "runtime_invariance_id": runtime_invariance_id,
            "stage_input_fingerprint": stage_input,
            "candidate_revision_fingerprint": candidate_revision,
            "source_fingerprint": source,
            "scope_tier_salt": scope,
            "stage": stage_name,
        }
    )
    return ReuseIdentity(
        stage=stage_name,
        scope_tier=scope,
        proposal_semantic_id=proposal_semantic_id,
        runtime_invariance_id=runtime_invariance_id,
        stage_input_fingerprint=stage_input,
        candidate_revision_fingerprint=candidate_revision,
        source_fingerprint=source,
        final_reuse_key=final_reuse_key,
    )


def evaluate_gate(
    identity: ReuseIdentity,
    gate_inputs: dict[str, Any] | None,
    policy: dict[str, Any] | None,
) -> ReuseDecision:
    inputs = dict(gate_inputs or {})
    cfg = dict(policy or {})
    return ReuseDecision(
        enabled=bool(cfg.get("enabled", True)),
        seed_available=bool(inputs.get("seed_available", False)),
        runtime_match=bool(inputs.get("runtime_match", False)),
        semantic_match=bool(inputs.get("semantic_match", False)),
        soft_blocked=bool(inputs.get("soft_blocked", False)),
        scope_tier=str(identity.scope_tier or "dataset"),
        seed_run_id=str(inputs.get("seed_run_id") or "") or None,
        seed_created_at=str(inputs.get("seed_created_at") or "") or None,
        identity_match=bool(inputs.get("identity_match", True)),
        artifact_match=bool(inputs.get("artifact_match", True)),
        invalidated_units=tuple(
            str(unit).strip()
            for unit in list(inputs.get("invalidated_units") or [])
            if str(unit).strip()
        ),
        stage=identity.stage,
        reuse_key=identity.final_reuse_key,
    )


def emit_provenance(decision: ReuseDecision) -> dict[str, Any]:
    if not decision.enabled:
        return _fresh("reuse_disabled", decision)
    if not decision.seed_available:
        return _fresh("seed_missing", decision)
    if not decision.runtime_match:
        return _fresh("runtime_mismatch", decision)
    if not decision.semantic_match:
        return _fresh("semantic_mismatch", decision)
    if decision.soft_blocked:
        return _fresh("soft_blocked", decision)
    if not decision.identity_match:
        return _fresh("identity_mismatch", decision)
    if not decision.artifact_match:
        return _fresh("artifact_mismatch", decision)
    return {
        "reuse_status": "reused_exact_match",
        "reuse_reason": "reuse_enabled",
        "scope_tier": decision.scope_tier,
        "decision_source": "policy_gate",
        "gate_runtime_match": decision.runtime_match,
        "gate_semantic_match": decision.semantic_match,
        "gate_soft_blocked": decision.soft_blocked,
        "seed_run_id": decision.seed_run_id,
        "seed_created_at": decision.seed_created_at,
        "invalidation_reason": None,
        "provenance_event": "hit",
        "stage": decision.stage,
        "reuse_key": decision.reuse_key,
        "invalidated_units": list(decision.invalidated_units),
    }


def _fresh(reason: str, decision: ReuseDecision) -> dict[str, Any]:
    return {
        "reuse_status": "fresh_compute",
        "reuse_reason": reason,
        "scope_tier": decision.scope_tier,
        "decision_source": "policy_gate",
        "gate_runtime_match": decision.runtime_match,
        "gate_semantic_match": decision.semantic_match,
        "gate_soft_blocked": decision.soft_blocked,
        "seed_run_id": decision.seed_run_id,
        "seed_created_at": decision.seed_created_at,
        "invalidation_reason": reason,
        "provenance_event": (
            "invalidation"
            if reason in {"identity_mismatch", "artifact_mismatch", "runtime_mismatch", "semantic_mismatch"}
            else "rejection"
        ),
        "stage": decision.stage,
        "reuse_key": decision.reuse_key,
        "invalidated_units": list(decision.invalidated_units),
    }


@dataclass(frozen=True)
class IndexedReuseKey:
    """Authoritative 5-dimension identity required for indexed stage-result reuse."""

    stage: str
    input_fingerprint: str
    candidate_identity: str
    config_fingerprint: str
    policy_fingerprint: str
    scope: str
    reuse_key: str


def eligible_source_scopes(source_scope: str | None) -> tuple[str, ...]:
    """Return allowed stored source scopes for a configured reuse source_scope."""
    normalized = str(source_scope or "").strip().lower()
    if normalized in _ELIGIBLE_SOURCE_SCOPES:
        return _ELIGIBLE_SOURCE_SCOPES[normalized]
    if normalized in _CHECKPOINTED_SCOPE_ALIASES:
        return ("checkpointed",)
    return ()


def build_indexed_reuse_key(
    *,
    stage: str,
    input_fingerprint: str | None,
    candidate_identity: str | None,
    config_fingerprint: str | None,
    policy_fingerprint: str | None,
    scope: str | None,
    require_candidate: bool = True,
) -> IndexedReuseKey | None:
    """Build a deterministic reuse key only when all required identity dimensions exist."""
    stage_val = str(stage or "").strip()
    input_val = str(input_fingerprint or "").strip()
    candidate_val = str(candidate_identity or "").strip()
    config_val = str(config_fingerprint or "").strip()
    policy_val = str(policy_fingerprint or "").strip()
    scope_val = str(scope or "").strip().lower()
    if not stage_val or not input_val or not config_val or not policy_val or not scope_val:
        return None
    if require_candidate and not candidate_val:
        return None
    reuse_key = _sha256_json(
        {
            "schema_version": "indexed_reuse_key_v1",
            "stage": stage_val,
            "input_fingerprint": input_val,
            "candidate_identity": candidate_val,
            "config_fingerprint": config_val,
            "policy_fingerprint": policy_val,
            "scope": scope_val,
        }
    )
    return IndexedReuseKey(
        stage=stage_val,
        input_fingerprint=input_val,
        candidate_identity=candidate_val,
        config_fingerprint=config_val,
        policy_fingerprint=policy_val,
        scope=scope_val,
        reuse_key=reuse_key,
    )


def build_indexed_reuse_envelope(key: IndexedReuseKey) -> dict[str, str]:
    """Serialize an IndexedReuseKey into a compact persistence envelope."""
    return {
        "schema_version": "indexed_reuse_key_v1",
        "stage": key.stage,
        "input_fingerprint": key.input_fingerprint,
        "candidate_identity": key.candidate_identity,
        "config_fingerprint": key.config_fingerprint,
        "policy_fingerprint": key.policy_fingerprint,
        "scope": key.scope,
        "reuse_key": key.reuse_key,
    }


def _first_present_str(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = str(mapping.get(key) or "").strip()
        if value:
            return value
    return ""


def verify_indexed_reuse_candidate(
    expected: IndexedReuseKey | None,
    candidate: Mapping[str, Any] | None,
    *,
    allowed_scopes: Iterable[str] | None = None,
    allowed_statuses: Iterable[str] | None = None,
    require_candidate: bool = True,
) -> tuple[bool, str]:
    """Verify exact match across input, candidate, config, policy, scope, and status."""
    if expected is None:
        return False, "expected_identity_incomplete"
    if not isinstance(candidate, Mapping):
        return False, "candidate_missing"

    candidate_stage = _first_present_str(candidate, ("stage", "stage_id"))
    if candidate_stage and candidate_stage != expected.stage:
        return False, "stage_mismatch"

    candidate_input = _first_present_str(
        candidate,
        ("input_fingerprint", "cv_generation_input_fingerprint", "ai_score_input_fingerprint"),
    )
    if not candidate_input:
        return False, "input_fingerprint_missing"
    if candidate_input != expected.input_fingerprint:
        return False, "input_fingerprint_mismatch"

    if require_candidate:
        candidate_profile = _first_present_str(
            candidate,
            (
                "candidate_identity",
                "candidate_profile_id",
                "source_profile_revision",
                "candidate_revision_fingerprint",
            ),
        )
        if not candidate_profile:
            return False, "candidate_identity_missing"
        if candidate_profile != expected.candidate_identity:
            return False, "candidate_identity_mismatch"

    candidate_config = _first_present_str(
        candidate,
        ("config_fingerprint", "source_settings_revision"),
    )
    if not candidate_config:
        return False, "config_fingerprint_missing"
    if candidate_config != expected.config_fingerprint:
        return False, "config_fingerprint_mismatch"

    candidate_policy = _first_present_str(candidate, ("policy_fingerprint",))
    if not candidate_policy:
        return False, "policy_fingerprint_missing"
    if candidate_policy != expected.policy_fingerprint:
        return False, "policy_fingerprint_mismatch"

    candidate_scope = _first_present_str(
        candidate,
        ("scope", "source_scope", "scope_tier"),
    ).lower()
    if not candidate_scope:
        return False, "scope_missing"
    if allowed_scopes is not None:
        normalized_scopes = {
            str(item or "").strip().lower()
            for item in allowed_scopes
            if str(item or "").strip()
        }
        if not normalized_scopes or candidate_scope not in normalized_scopes:
            return False, "scope_mismatch"
    elif candidate_scope != expected.scope:
        return False, "scope_mismatch"

    if allowed_statuses is not None:
        normalized_statuses = {
            str(item or "").strip().lower()
            for item in allowed_statuses
            if str(item or "").strip()
        }
        candidate_status = _first_present_str(
            candidate,
            ("result_status", "generation_status", "status"),
        ).lower()
        if not candidate_status or candidate_status not in normalized_statuses:
            return False, "status_ineligible"

    return True, "exact_fingerprint_match"
