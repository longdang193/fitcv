"""@meta
name: pipeline_observability
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Build bounded pipeline event payloads.
inputs:
  - Pipeline stage records
outputs:
  - JSON-safe event payloads
lifecycle:
  - status: active
"""

from typing import Any


def _json_safe_pipeline_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe_pipeline_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe_pipeline_value(item) for item in value]
    if isinstance(value, tuple):
        return [_json_safe_pipeline_value(item) for item in value]
    if isinstance(value, set):
        return [_json_safe_pipeline_value(item) for item in sorted(value)]
    return value




def build_bounded_event_payload(
    *,
    event_name: str,
    event_family: str,
    source_stage: str,
    event_status: str,
    job_url: str | None = None,
    deterministic_outcome: str | None = None,
    stage_owned_subreason: str | None = None,
    confidence: float | None = None,
    fallback_used: bool = False,
    provenance: dict[str, Any] | None = None,
    input_snapshot: dict[str, Any] | None = None,
    output_snapshot: dict[str, Any] | None = None,
    artifact_refs: dict[str, Any] | None = None,
    latency_ms: int | None = None,
    usage: dict[str, Any] | None = None,
    cost: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event_name": event_name,
        "event_family": event_family,
        "source_stage": source_stage,
        "event_status": event_status,
        "deterministic_outcome": deterministic_outcome,
        "fallback_used": fallback_used,
    }
    if job_url:
        payload["job_url"] = job_url
    if stage_owned_subreason is not None:
        payload["stage_owned_subreason"] = stage_owned_subreason
    if confidence is not None:
        payload["confidence"] = float(confidence)
    if provenance:
        payload["provenance"] = _json_safe_pipeline_value(provenance)
    if input_snapshot:
        payload["input_snapshot"] = _json_safe_pipeline_value(input_snapshot)
    if output_snapshot:
        payload["output_snapshot"] = _json_safe_pipeline_value(output_snapshot)
    if artifact_refs:
        payload["artifact_refs"] = _json_safe_pipeline_value(artifact_refs)
    if latency_ms is not None:
        payload["latency_ms"] = int(latency_ms)
    if usage:
        payload["usage"] = _json_safe_pipeline_value(usage)
    if cost:
        payload["cost"] = _json_safe_pipeline_value(cost)
    return payload
