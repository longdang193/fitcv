"""@meta
name: runtime_routing
type: module
domain: runtime
ownership: feature
capabilities:
  - inspection_debugging.cv-generation-diagnostics
responsibility:
  - Provide SSOT routing translation and env override helpers for CV generation paths.
inputs:
  - routing-capable config dictionaries and process environment
outputs:
  - canonical routing object, provider transport settings, resolved API key
lifecycle:
  - status: active
"""
from dataclasses import dataclass
import os
from typing import Any

from fitcv.config import (
    SUPPORTED_PROVIDER_IDS,
    get_cv_generation_model,
    get_llm_provider_max_in_flight,
    get_llm_request_start_interval_secs,
    resolve_model_routing_part,
)

_OPENAI_COMPATIBLE_PROVIDERS = SUPPORTED_PROVIDER_IDS
@dataclass(frozen=True)
class LlmRouting:
    provider: str
    base_url: str
    wire_api: str
    model: str
    timeout_seconds: float
    request_start_interval_secs: float = 0.0
    auth_mode: str = "required"
    temperature: float = 0.2
    model_record_id: str | None = None
    configuration_revision: int | None = None
    max_in_flight: int | None = None


@dataclass(frozen=True)
class CvGenerationRouting(LlmRouting):
    pass


def build_runtime_routing_snapshot(
    *,
    provider: str | None,
    model: str | None,
    base_url: str | None,
    wire_api: str | None,
    api_key: str | None,
    default_provider: str,
    default_model: str,
    default_wire_api: str,
) -> dict[str, Any]:
    normalized_provider = str(provider or "").strip().lower() or default_provider
    normalized_model = str(model or "").strip() or default_model
    normalized_base_url = str(base_url or "").strip() or None
    normalized_wire_api = str(wire_api or "").strip().lower() or default_wire_api
    return {
        "provider": normalized_provider,
        "model": normalized_model,
        "base_url": normalized_base_url,
        "wire_api": normalized_wire_api,
        "api_key_available": bool(str(api_key or "").strip()),
    }


def build_packaged_llm_configuration_snapshot() -> dict[str, Any]:
    from fitcv_cp.provider_registry import get_provider
    from fitcv_cp.settings_store import load_llm_configuration
    from fitcv_cp.store import ControlPlaneStore

    configuration = load_llm_configuration()
    store = ControlPlaneStore()
    tasks: dict[str, Any] = {}
    for task_id, task in configuration["tasks"].items():
        model_ref = task["model_ref"] or configuration["default_model_ref"]
        if model_ref is None:
            tasks[task_id] = None
            continue
        model = store.get_api_provider_model(model_ref)
        if model is None:
            tasks[task_id] = None
            continue
        provider = get_provider(str(model["provider_id"]), store=store)
        tasks[task_id] = {
            "provider": provider["provider_id"],
            "base_url": provider["base_url"],
            "wire_api": provider["api_type"],
            "model": model["model_id"],
            "model_record_id": model_ref,
            "timeout_seconds": task["timeout_seconds"],
            "temperature": task["temperature"],
        }
    return {
        "revision": configuration["revision"],
        "default_model_ref": configuration["default_model_ref"],
        "tasks": tasks,
    }


def resolve_llm_routing(
    part_name: str,
    *,
    model_fallback: str = "",
    runtime_config: dict[str, Any] | None = None,
) -> LlmRouting:
    normalized_part_name = str(part_name or "").strip()
    if not normalized_part_name:
        raise ValueError("part_name must be non-empty")
    local_mode = str(os.environ.get("FITCV_LOCAL_MODE") or "").strip().lower() in {
        "1", "true", "yes", "on"
    }
    if local_mode:
        runtime_inputs = dict((runtime_config or {}).get("runtime_inputs") or {})
        snapshot = runtime_inputs.get("llm_configuration_snapshot")
        if not isinstance(snapshot, dict):
            snapshot = build_packaged_llm_configuration_snapshot()
        route = dict((snapshot.get("tasks") or {}).get(normalized_part_name) or {})
        if not route:
            raise ValueError(f"LLM routing is unavailable for {normalized_part_name}")
        return LlmRouting(
            provider=str(route.get("provider") or "").strip(),
            base_url=str(route.get("base_url") or "").strip(),
            wire_api=str(route.get("wire_api") or "").strip(),
            model=str(route.get("model") or "").strip(),
            timeout_seconds=float(route.get("timeout_seconds") or 120),
            request_start_interval_secs=get_llm_request_start_interval_secs(runtime_config or {}),
            auth_mode="required",
            max_in_flight=get_llm_provider_max_in_flight(
                runtime_config or {},
                provider=str(route.get("provider") or "").strip(),
                provider_default=route.get("max_in_flight"),
            ),
            temperature=float(route.get("temperature") or 0),
            model_record_id=str(route.get("model_record_id") or "").strip() or None,
            configuration_revision=int(snapshot.get("revision") or 0) or None,
        )
    route = resolve_model_routing_part(
        normalized_part_name,
        model_fallback=str(model_fallback or "").strip(),
    )
    wire_api = str(route.get("wire_api") or "").strip().lower()
    if not wire_api:
        raise ValueError("wire_api is required in canonical provider config")
    raw_timeout = str(route.get("timeout_seconds") or "").strip()
    if not raw_timeout:
        raise ValueError("timeout_seconds is required in canonical provider config")
    timeout_seconds = float(raw_timeout)
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    auth_mode = str(route.get("auth_mode") or "").strip().lower()
    if not auth_mode:
        raise ValueError("auth_mode is required in canonical provider config")
    return LlmRouting(
        provider=str(route.get("provider") or "").strip().lower(),
        base_url=str(route.get("base_url") or "").strip(),
        wire_api=wire_api,
        model=str(route.get("model") or "").strip(),
        timeout_seconds=timeout_seconds,
        request_start_interval_secs=get_llm_request_start_interval_secs(runtime_config or {}),
        auth_mode=auth_mode,
        max_in_flight=get_llm_provider_max_in_flight(
            runtime_config or {},
            provider=str(route.get("provider") or "").strip().lower(),
            provider_default=route.get("max_in_flight"),
        ),
    )


def resolve_llm_api_key(route: LlmRouting) -> str:
    if str(os.environ.get("FITCV_LOCAL_MODE") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return resolve_openai_compatible_api_key(route.provider)
    if route.provider in _OPENAI_COMPATIBLE_PROVIDERS:
        return resolve_openai_compatible_api_key(route.provider)
    return ""


def validate_llm_routing_ready(route: LlmRouting, *, api_key: str | None = None) -> None:
    if not route.provider:
        raise RuntimeError("LLM routing requires provider in control-plane model_routing.parts.")
    if not route.model:
        raise RuntimeError("LLM routing requires model in control-plane model_routing.parts.")
    if route.max_in_flight is not None and (
        isinstance(route.max_in_flight, bool)
        or not isinstance(route.max_in_flight, int)
        or route.max_in_flight < 1
    ):
        raise RuntimeError("LLM routing max_in_flight must be a positive integer.")
    if route.provider == "fitcv_builtin":
        return
    if not route.base_url:
        raise RuntimeError("OpenAI-compatible LLM routing requires provider base_url in control-plane config.")
    if route.auth_mode not in {"required", "optional", "none"}:
        raise RuntimeError("OpenAI-compatible LLM routing has invalid auth_mode.")
    if route.auth_mode == "required" and not str(
        api_key if api_key is not None else resolve_llm_api_key(route)
    ).strip():
        raise RuntimeError("OpenAI-compatible LLM routing requires FITCV_LLM_API_KEY in env.")


def resolve_cv_generation_routing(config: dict[str, Any]) -> CvGenerationRouting:
    route = resolve_llm_routing(
        "cv_generation_structured_write",
        model_fallback=get_cv_generation_model(config),
    )
    return CvGenerationRouting(
        provider=route.provider,
        base_url=route.base_url,
        wire_api=route.wire_api,
        model=route.model,
        timeout_seconds=route.timeout_seconds,
        request_start_interval_secs=route.request_start_interval_secs,
        auth_mode=route.auth_mode,
        max_in_flight=route.max_in_flight,
    )


def resolve_openai_compatible_api_key(provider_id: str = "openai_compatible") -> str:
    if str(os.environ.get("FITCV_LOCAL_MODE") or "").strip().lower() in {"1", "true", "yes", "on"}:
        from fitcv_cp.local_credentials import get_credential

        return get_credential(provider_id)
    return str(os.environ.get("FITCV_LLM_API_KEY") or "").strip()

def resolve_cv_generation_routing_snapshot(
    config: dict[str, Any],
    *,
    default_model: str | None = None,
) -> dict[str, Any]:
    fallback_model = str(default_model or "").strip()
    try:
        routing = resolve_cv_generation_routing(config)
    except Exception:
        snapshot = build_runtime_routing_snapshot(
            provider="fitcv_builtin",
            model=fallback_model,
            base_url=None,
            wire_api="responses",
            api_key="",
            default_provider="fitcv_builtin",
            default_model=fallback_model,
            default_wire_api="responses",
        )
        snapshot["runtime_path"] = "fitcv_cv_generation_builtin"
        return snapshot
    provider = str(routing.provider or "").strip().lower() or "fitcv_builtin"
    snapshot = build_runtime_routing_snapshot(
        provider=provider,
        model=str(routing.model or "").strip() or fallback_model,
        base_url=routing.base_url,
        wire_api=routing.wire_api,
        api_key=(resolve_openai_compatible_api_key(provider) if provider in _OPENAI_COMPATIBLE_PROVIDERS else ""),
        default_provider="fitcv_builtin",
        default_model=fallback_model,
        default_wire_api="responses",
    )
    snapshot["runtime_path"] = (
        "fitcv_cv_generation_openai_compatible"
        if provider in _OPENAI_COMPATIBLE_PROVIDERS
        else "fitcv_cv_generation_builtin"
    )
    return snapshot


def resolve_cv_generation_runtime_provenance(
    config: dict[str, Any],
    *,
    default_model: str | None = None,
) -> dict[str, Any]:
    """Return truthful runtime provenance aligned to resolved routing."""
    snapshot = resolve_cv_generation_routing_snapshot(config, default_model=default_model)
    return {
        "runtime_path": snapshot["runtime_path"],
        "provider": snapshot["provider"],
        "model": str(snapshot.get("model") or "").strip() or None,
    }


def validate_cv_generation_routing_ready(config: dict[str, Any]) -> None:
    """Raise when resolved CV-generation routing lacks required runtime inputs."""
    routing = resolve_cv_generation_routing(config)
    try:
        validate_llm_routing_ready(routing)
    except RuntimeError as exc:
        message = str(exc)
        if "base_url" in message:
            raise RuntimeError(
                "OpenAI-compatible CV generation routing requires provider base_url in control-plane config."
            ) from exc
        if "model" in message:
            raise RuntimeError(
                "cv_generation_structured_write model must be configured in control-plane model_routing.parts."
            ) from exc
        if "API key" in message or "FITCV_LLM_API_KEY" in message:
            if str(os.environ.get("FITCV_LOCAL_MODE") or "").strip().lower() in {"1", "true", "yes", "on"}:
                raise RuntimeError(
                    "OpenAI-compatible CV generation routing requires a configured Windows credential."
                ) from exc
            raise RuntimeError("OpenAI-compatible CV generation routing requires FITCV_LLM_API_KEY in env.") from exc
        raise
