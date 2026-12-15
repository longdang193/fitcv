"""@meta
name: llm_runtime
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.config-owned-generation-contract
responsibility:
  - Execute routed LLM adapter calls through one stage-neutral contract.
  - Normalize operational failures and provenance without owning stage meaning.
inputs:
  - rendered prompts, response contracts, parser/validator callables, routed credentials
outputs:
  - normalized runtime results, failures, provenance, and adapter telemetry
lifecycle:
  - status: active
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from collections import OrderedDict
from contextlib import contextmanager
import json
import hashlib
import os
import threading
import time
from typing import Any, Callable, Literal, TypeAlias

from fitcv.config import DEFAULT_LLM_PROVIDER_MAX_IN_FLIGHT, SUPPORTED_PROVIDER_IDS
from fitcv_cp.retry_policy import normalize_retry_policy
from fitcv.openai_compat import (
    decode_openai_compat_response_body,
    extract_openai_chat_completions_text,
    extract_openai_responses_text,
)
from fitcv.runtime_routing import (
    LlmRouting,
    resolve_llm_api_key,
    resolve_llm_routing,
    validate_llm_routing_ready,
)

ResponseMode: TypeAlias = Literal["text", "json_object", "json_schema"]
RuntimeStatus: TypeAlias = Literal["succeeded", "failed"]
FailureStage: TypeAlias = Literal["routing", "adapter", "parse", "validate"]
FailureScope: TypeAlias = Literal["item", "stage"]

_REQUEST_START_LOCK = threading.Lock()
_NEXT_REQUEST_START_BY_PROVIDER: dict[str, float] = {}
_REQUEST_START_MONOTONIC = time.monotonic
_REQUEST_START_SLEEP = time.sleep
_PROVIDER_DIAGNOSTIC_KEYS = (
    "message",
    "type",
    "code",
    "param",
    "request_id",
    "error_body",
    "model",
    "endpoint",
    "response_mode",
    "payload_fingerprint",
)
_PROVIDER_DIAGNOSTIC_MAX_STRING_LENGTH = 500
_PROVIDER_REQUEST_ID_HEADERS = ("x-request-id", "request-id", "x-correlation-id", "correlation-id")
_PROVIDER_SENSITIVE_VALUE_MARKERS = (
    "api_key=",
    "authorization:",
    "bearer ",
    "password=",
    "secret=",
    "token=",
    "token:",
)
_FAILURE_MESSAGE_MAX_LENGTH = 500
_LLM_TRANSPORT_POOL: LlmTransportPool | None = None
_LLM_TRANSPORT_POOL_LOCK = threading.Lock()


def _resolve_provider_max_in_flight(route: LlmRouting) -> int:
    max_in_flight = getattr(route, "max_in_flight", None)
    if max_in_flight is None:
        return DEFAULT_LLM_PROVIDER_MAX_IN_FLIGHT
    if isinstance(max_in_flight, bool) or not isinstance(max_in_flight, int) or max_in_flight < 1:
        raise ValueError("LLM routing max_in_flight must be a positive integer.")
    return max_in_flight


class _ProviderSlotState:
    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.in_flight = 0


class _ProviderConcurrencyLimiter:
    """Bound simultaneous in-flight requests per provider without cross-provider blocking."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[str, _ProviderSlotState] = {}
        self._held = threading.local()

    def _state_for(self, provider: str) -> _ProviderSlotState:
        with self._lock:
            state = self._states.get(provider)
            if state is None:
                state = _ProviderSlotState()
                self._states[provider] = state
            return state

    def in_flight_count(self, provider: str | None = None) -> int:
        with self._lock:
            if provider is not None:
                normalized = str(provider or "").strip().lower() or "default"
                state = self._states.get(normalized)
                states = [state] if state is not None else []
            else:
                states = list(self._states.values())
        total = 0
        for state in states:
            with state.condition:
                total += state.in_flight
        return total

    def notify_all(self) -> None:
        with self._lock:
            states = list(self._states.values())
        for state in states:
            with state.condition:
                state.condition.notify_all()

    @contextmanager
    def acquire(
        self,
        route: LlmRouting,
        *,
        abort_check: Callable[[], bool] | None = None,
        cancellation_callback: Callable[[], None] | None = None,
    ):
        provider = str(route.provider or "").strip().lower() or "default"
        limit = _resolve_provider_max_in_flight(route)
        held_counts: dict[str, int] | None = getattr(self._held, "counts", None)
        if held_counts is None:
            held_counts = {}
            self._held.counts = held_counts
        depth = held_counts.get(provider, 0)
        if depth > 0:
            held_counts[provider] = depth + 1
            try:
                yield
            finally:
                held_counts[provider] -= 1
            return

        state = self._state_for(provider)
        with state.condition:
            while state.in_flight >= limit:
                if abort_check is not None and abort_check():
                    raise RuntimeError("LLM transport scope is closed")
                if cancellation_callback is not None:
                    cancellation_callback()
                    state.condition.wait(timeout=_CANCEL_POLL_INTERVAL_SECONDS)
                else:
                    state.condition.wait()
            if abort_check is not None and abort_check():
                raise RuntimeError("LLM transport scope is closed")
            if cancellation_callback is not None:
                cancellation_callback()
            state.in_flight += 1
        held_counts[provider] = 1
        try:
            yield
        finally:
            held_counts.pop(provider, None)
            with state.condition:
                state.in_flight -= 1
                state.condition.notify_all()


_DEFAULT_PROVIDER_LIMITER = _ProviderConcurrencyLimiter()


class LlmTransportPool:
    def __init__(
        self,
        *,
        max_clients: int = 8,
        client_factory: Callable[..., Any] | None = None,
        provider_limiter: _ProviderConcurrencyLimiter | None = None,
    ) -> None:
        if max_clients < 1:
            raise ValueError("max_clients must be positive")
        self.max_clients = max_clients
        self._client_factory = client_factory
        self._provider_limiter = provider_limiter or _ProviderConcurrencyLimiter()
        self._clients: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._active: dict[int, int] = {}
        self._retired: dict[int, Any] = {}
        self._closed = False
        self._lock = threading.RLock()

    def _is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def in_flight_count(self, provider: str | None = None) -> int:
        return self._provider_limiter.in_flight_count(provider)

    @contextmanager
    def provider_slot(
        self,
        route: LlmRouting,
        *,
        cancellation_callback: Callable[[], None] | None = None,
    ):
        if self._is_closed():
            raise RuntimeError("LLM transport scope is closed")
        with self._provider_limiter.acquire(
            route,
            abort_check=self._is_closed,
            cancellation_callback=cancellation_callback,
        ):
            yield

    def get(self, route: LlmRouting, api_key: str) -> Any:
        import httpx

        key = (route.base_url.rstrip("/"), api_key, route.timeout_seconds)
        with self._lock:
            if self._closed:
                raise RuntimeError("LLM transport scope is closed")
            client = self._clients.pop(key, None)
            if client is not None:
                self._clients[key] = client
                return client
            connection_limit = max(8, _resolve_provider_max_in_flight(route))
            limits = httpx.Limits(
                max_connections=connection_limit,
                max_keepalive_connections=connection_limit,
            )
            if self._client_factory is None:
                client = httpx.Client(
                    timeout=route.timeout_seconds,
                    limits=limits,
                )
            else:
                client = self._client_factory(
                    timeout=route.timeout_seconds,
                    limits=limits,
                )
            self._clients[key] = client
            while len(self._clients) > self.max_clients:
                _, evicted = self._clients.popitem(last=False)
                self._retire(evicted)
            return client

    def _retire(self, client: Any) -> None:
        identity = id(client)
        if self._active.get(identity, 0):
            self._retired[identity] = client
        else:
            client.close()

    @contextmanager
    def lease(
        self,
        route: LlmRouting,
        api_key: str,
        *,
        cancellation_callback: Callable[[], None] | None = None,
    ):
        if self._is_closed():
            raise RuntimeError("LLM transport scope is closed")
        with self._provider_limiter.acquire(
            route,
            abort_check=self._is_closed,
            cancellation_callback=cancellation_callback,
        ):
            with self._lock:
                client = self.get(route, api_key)
                identity = id(client)
                self._active[identity] = self._active.get(identity, 0) + 1
            try:
                yield client
            finally:
                dispose = None
                with self._lock:
                    remaining = self._active.get(identity, 1) - 1
                    if remaining:
                        self._active[identity] = remaining
                    else:
                        self._active.pop(identity, None)
                        dispose = self._retired.pop(identity, None)
                if dispose is not None:
                    dispose.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            clients = list(self._clients.values())
            self._clients.clear()
            for client in clients:
                self._retire(client)
        self._provider_limiter.notify_all()

    def discard(self, route: LlmRouting, api_key: str, client: Any | None = None) -> None:
        key = (route.base_url.rstrip("/"), api_key, route.timeout_seconds)
        with self._lock:
            current = self._clients.get(key)
            if current is None or (client is not None and current is not client):
                return
            self._clients.pop(key)
            self._retire(current)

    reset = close


def get_llm_transport_pool() -> LlmTransportPool:
    global _LLM_TRANSPORT_POOL
    with _LLM_TRANSPORT_POOL_LOCK:
        if _LLM_TRANSPORT_POOL is None:
            _LLM_TRANSPORT_POOL = LlmTransportPool(provider_limiter=_DEFAULT_PROVIDER_LIMITER)
        return _LLM_TRANSPORT_POOL


def close_llm_transport_pool() -> None:
    global _LLM_TRANSPORT_POOL
    with _LLM_TRANSPORT_POOL_LOCK:
        pool = _LLM_TRANSPORT_POOL
        _LLM_TRANSPORT_POOL = None
    if pool is not None:
        pool.close()


# Compatibility names retained for the worker shutdown and existing callers.
get_ranking_transport_pool = get_llm_transport_pool
close_ranking_transport_pool = close_llm_transport_pool


@dataclass(frozen=True)
class LlmTaskRequest:
    routing_part: str
    prompt: str
    response_mode: ResponseMode | str
    instructions: str | None = None
    schema_name: str | None = None
    schema: dict[str, Any] | None = None
    schema_strict: bool = True
    max_output_tokens: int | None = None
    compatibility_endpoint: str | None = None


@dataclass(frozen=True)
class LlmAdapterResponse:
    adapter: str
    runtime_path: str
    raw_text: str
    provider_payload: dict[str, Any] | None = None
    response_id: str | None = None
    trace_id: str | None = None
    attempt_count: int = 1
    telemetry: dict[str, Any] = field(default_factory=dict)
    endpoint: str | None = None
    http_request_count: int | None = None


@dataclass(frozen=True)
class LlmValidationResult:
    valid: bool
    errors: list[str]
    details: dict[str, Any]
    retryable: bool = True


@dataclass(frozen=True)
class LlmRuntimeFailure:
    stage: FailureStage
    code: str
    message: str
    retryable: bool = False
    scope: FailureScope = "item"
    http_status: int | None = None
    provider_diagnostics: dict[str, Any] | None = None


@dataclass(frozen=True)
class LlmRuntimeProvenance:
    routing_part: str
    runtime_path: str
    adapter: str
    provider: str
    model: str
    wire_api: str
    attempt_count: int
    response_id: str | None
    trace_id: str | None
    latency_ms: int
    model_record_id: str | None = None
    configuration_revision: int | None = None
    temperature: float | None = None


@dataclass(frozen=True)
class LlmRuntimeResult:
    status: RuntimeStatus
    parsed_value: Any | None
    validation: LlmValidationResult | None
    failure: LlmRuntimeFailure | None
    provenance: LlmRuntimeProvenance
    adapter_response: LlmAdapterResponse | None
    attempt_summaries: tuple[dict[str, Any], ...] = ()


def parse_llm_json_object(response: LlmAdapterResponse) -> dict[str, Any]:
    value = json.loads(response.raw_text)
    if not isinstance(value, dict):
        raise ValueError("LLM response must be a JSON object")
    return value


def project_llm_runtime_evidence(result: LlmRuntimeResult) -> dict[str, Any]:
    provenance = result.provenance
    failure = result.failure
    evidence: dict[str, Any] = {
        "contract_version": "llm_runtime_evidence_v1",
        "status": result.status,
        "provenance": {
            "routing_part": provenance.routing_part,
            "runtime_path": provenance.runtime_path,
            "adapter": provenance.adapter,
            "provider": provenance.provider,
            "model": provenance.model,
            "wire_api": provenance.wire_api,
            "attempt_count": provenance.attempt_count,
            "response_id": provenance.response_id,
            "trace_id": provenance.trace_id,
            "latency_ms": provenance.latency_ms,
            "model_record_id": provenance.model_record_id,
            "configuration_revision": provenance.configuration_revision,
            "temperature": provenance.temperature,
        },
        "failure": (
            {
                "stage": failure.stage,
                "code": failure.code,
                "message": _bounded_failure_message(failure.message),
                "retryable": failure.retryable,
                "http_status": failure.http_status,
            }
            if failure is not None
            else None
        ),
    }
    if failure is not None and failure.provider_diagnostics:
        safe_diagnostics = _sanitize_provider_diagnostics(failure.provider_diagnostics)
        if safe_diagnostics and isinstance(evidence["failure"], dict):
            evidence["failure"]["provider_diagnostics"] = safe_diagnostics
    if failure is not None and isinstance(evidence["failure"], dict):
        evidence["failure"]["scope"] = failure.scope
    if result.attempt_summaries:
        evidence["attempts"] = [dict(item) for item in result.attempt_summaries]
    adapter_response = result.adapter_response
    if adapter_response is not None and adapter_response.http_request_count is not None:
        evidence["provenance"]["http_request_count"] = adapter_response.http_request_count
    if adapter_response is not None:
        provider_payload = adapter_response.provider_payload or {}
        telemetry = {
            key: dict(value)
            for key, value in adapter_response.telemetry.items()
            if key in {"usage", "cost"} and isinstance(value, dict) and value
        }
        provider_model = str(provider_payload.get("model") or "").strip()
        if provider_model:
            telemetry["provider_reported_model"] = provider_model
        reasoning = provider_payload.get("reasoning")
        if isinstance(reasoning, dict) and reasoning:
            telemetry["reasoning"] = dict(reasoning)
        if telemetry:
            evidence["telemetry"] = telemetry
    return evidence

class LlmAdapterError(RuntimeError):
    def __init__(
        self,
        code: Literal["adapter_timeout", "adapter_transport_error", "adapter_http_error"],
        message: str,
        retryable: bool = False,
        http_status: int | None = None,
        *,
        adapter: str | None = None,
        runtime_path: str | None = None,
        provider_diagnostics: dict[str, Any] | None = None,
        scope: FailureScope = "item",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.http_status = http_status
        self.adapter = adapter
        self.runtime_path = runtime_path
        self.provider_diagnostics = provider_diagnostics
        self.scope = scope


def _sanitize_provider_diagnostics(
    value: Any,
    *,
    api_key: str = "",
) -> dict[str, str | int]:
    if not isinstance(value, dict):
        return {}
    sanitized: dict[str, str | int] = {}
    status = value.get("status")
    if isinstance(status, int) and not isinstance(status, bool):
        sanitized["status"] = status
    for key in _PROVIDER_DIAGNOSTIC_KEYS:
        field_value = value.get(key)
        if not isinstance(field_value, str):
            continue
        text = field_value.strip()
        if not text:
            continue
        lowered = text.lower()
        if api_key and api_key.lower() in lowered:
            continue
        if any(marker in lowered for marker in _PROVIDER_SENSITIVE_VALUE_MARKERS):
            continue
        if len(text) > _PROVIDER_DIAGNOSTIC_MAX_STRING_LENGTH:
            text = text[:_PROVIDER_DIAGNOSTIC_MAX_STRING_LENGTH] + "...[truncated]"
        sanitized[key] = text
    return sanitized


def _bounded_failure_message(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) > _FAILURE_MESSAGE_MAX_LENGTH:
        return text[:_FAILURE_MESSAGE_MAX_LENGTH] + "...[truncated]"
    return text


def _provider_http_diagnostics(
    response: Any,
    *,
    status: int,
    api_key: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, str | int]:
    try:
        body = decode_openai_compat_response_body(response)
    except Exception:
        body = {}
    error = body.get("error") if isinstance(body, dict) else None
    error_fields = (
        error
        if isinstance(error, dict)
        else {"message": error}
        if isinstance(error, str)
        else {}
    )
    raw: dict[str, Any] = {"status": status}
    for key in ("message", "type", "code", "param"):
        if key in error_fields:
            raw[key] = error_fields[key]
        elif isinstance(body, dict) and key in body:
            raw[key] = body[key]
    safe_error_fields = {
        key: raw[key]
        for key in ("message", "type", "code", "param")
        if key in raw
    }
    if safe_error_fields:
        raw["error_body"] = json.dumps(
            safe_error_fields,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    headers = getattr(response, "headers", {}) or {}
    for header_name, header_value in getattr(headers, "items", lambda: ())():
        if str(header_name).lower() in _PROVIDER_REQUEST_ID_HEADERS:
            raw["request_id"] = header_value
            break
    if "request_id" not in raw:
        for source in (error_fields, body):
            if isinstance(source, dict) and "request_id" in source:
                raw["request_id"] = source["request_id"]
                break
    if isinstance(metadata, dict):
        raw.update(metadata)
    return _sanitize_provider_diagnostics(raw, api_key=api_key)


def _payload_fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

_CANCEL_POLL_INTERVAL_SECONDS = 0.05


def _sleep_with_cancellation(
    seconds: float,
    cancellation_callback: Callable[[], None] | None = None,
    *,
    sleep_fn: Callable[[float], None] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
    poll_interval: float = _CANCEL_POLL_INTERVAL_SECONDS,
) -> None:
    """Sleep for `seconds` while waking periodically to honor cooperative cancellation."""
    active_sleep = sleep_fn if sleep_fn is not None else time.sleep
    active_monotonic = monotonic_fn if monotonic_fn is not None else time.monotonic
    if cancellation_callback is None:
        if seconds > 0:
            active_sleep(seconds)
        return
    cancellation_callback()
    remaining = float(seconds)
    while remaining > 0.0:
        slice_seconds = min(remaining, poll_interval)
        step_start = active_monotonic()
        active_sleep(slice_seconds)
        cancellation_callback()
        elapsed = active_monotonic() - step_start
        remaining -= max(slice_seconds, elapsed)


@contextmanager
def _acquire_provider_slot(
    route: LlmRouting,
    *,
    transport_pool: LlmTransportPool | None = None,
    cancellation_callback: Callable[[], None] | None = None,
):
    if transport_pool is not None:
        if cancellation_callback is not None:
            with transport_pool.provider_slot(route, cancellation_callback=cancellation_callback):
                yield
        else:
            with transport_pool.provider_slot(route):
                yield
        return
    with _DEFAULT_PROVIDER_LIMITER.acquire(route, cancellation_callback=cancellation_callback):
        yield


def _wait_for_provider_request_start(
    route: LlmRouting,
    *,
    cancellation_callback: Callable[[], None] | None = None,
) -> None:
    if cancellation_callback is not None:
        cancellation_callback()
    interval = route.request_start_interval_secs
    if interval <= 0.0:
        return
    provider = route.provider.strip().lower()
    with _REQUEST_START_LOCK:
        now = _REQUEST_START_MONOTONIC()
        reserved_start = max(now, _NEXT_REQUEST_START_BY_PROVIDER.get(provider, now))
        _NEXT_REQUEST_START_BY_PROVIDER[provider] = reserved_start + interval
    wait_seconds = reserved_start - now
    if wait_seconds > 0.0:
        _sleep_with_cancellation(
            wait_seconds,
            cancellation_callback,
            sleep_fn=_REQUEST_START_SLEEP,
            monotonic_fn=_REQUEST_START_MONOTONIC,
        )


LlmAdapter: TypeAlias = Callable[[LlmTaskRequest, LlmRouting, str], LlmAdapterResponse]
LlmParser: TypeAlias = Callable[[LlmAdapterResponse], Any]
LlmValidator: TypeAlias = Callable[[Any], LlmValidationResult]
_TEST_ONLY_LLM_ADAPTER: LlmAdapter | None = None
_TEST_ONLY_CREDENTIAL_RESOLVER: Callable[[LlmRouting], str] | None = None


def install_test_llm_runtime(
    *,
    adapter: LlmAdapter,
    credential_resolver: Callable[[LlmRouting], str],
) -> None:
    if str(os.environ.get("FITCV_REVIEW_E2E") or "").strip() != "1":
        raise RuntimeError("test_llm_runtime_disabled")
    global _TEST_ONLY_LLM_ADAPTER, _TEST_ONLY_CREDENTIAL_RESOLVER
    _TEST_ONLY_LLM_ADAPTER = adapter
    _TEST_ONLY_CREDENTIAL_RESOLVER = credential_resolver


def _validate_request(request: LlmTaskRequest) -> None:
    if not isinstance(request, LlmTaskRequest):
        raise TypeError("request must be LlmTaskRequest")
    if not str(request.routing_part or "").strip():
        raise ValueError("routing_part must be non-empty")
    if not str(request.prompt or "").strip():
        raise ValueError("prompt must be non-empty")
    if request.response_mode not in {"text", "json_object", "json_schema"}:
        raise ValueError("response_mode must be text, json_object, or json_schema")
    if request.response_mode == "json_schema":
        if not str(request.schema_name or "").strip():
            raise ValueError("schema_name is required for json_schema")
        if not isinstance(request.schema, dict) or not request.schema:
            raise ValueError("schema is required for json_schema")
    elif request.schema_name is not None or request.schema is not None:
        raise ValueError("schema fields are only valid for json_schema")
    if request.max_output_tokens is not None and request.max_output_tokens <= 0:
        raise ValueError("max_output_tokens must be positive")


def _provenance(
    request: LlmTaskRequest,
    *,
    route: LlmRouting | None,
    response: LlmAdapterResponse | None,
    latency_ms: int,
    adapter: str = "",
    runtime_path: str = "",
    attempt_count: int | None = None,
) -> LlmRuntimeProvenance:
    return LlmRuntimeProvenance(
        routing_part=request.routing_part,
        runtime_path=(response.runtime_path if response else runtime_path),
        adapter=(response.adapter if response else adapter),
        provider=(route.provider if route else ""),
        model=(route.model if route else ""),
        wire_api=(route.wire_api if route else ""),
        attempt_count=(
            attempt_count
            if attempt_count is not None
            else (response.attempt_count if response else 0)
        ),
        response_id=(response.response_id if response else None),
        trace_id=(response.trace_id if response else None),
        latency_ms=latency_ms,
        model_record_id=(route.model_record_id if route else None),
        configuration_revision=(route.configuration_revision if route else None),
        temperature=(route.temperature if route else None),
    )


def _failed(
    request: LlmTaskRequest,
    *,
    route: LlmRouting | None,
    response: LlmAdapterResponse | None,
    failure: LlmRuntimeFailure,
    started: float,
    parsed_value: Any | None = None,
    validation: LlmValidationResult | None = None,
    adapter: str = "",
    runtime_path: str = "",
    attempt_count: int | None = None,
    attempt_summaries: tuple[dict[str, Any], ...] = (),
) -> LlmRuntimeResult:
    return LlmRuntimeResult(
        status="failed",
        parsed_value=parsed_value,
        validation=validation,
        failure=failure,
        provenance=_provenance(
            request,
            route=route,
            response=response,
            latency_ms=int((time.monotonic() - started) * 1000),
            adapter=adapter,
            runtime_path=runtime_path,
            attempt_count=attempt_count,
        ),
        adapter_response=response,
        attempt_summaries=attempt_summaries,
    )


def _attempt_summary(
    attempt_number: int,
    *,
    status: str,
    failure: LlmRuntimeFailure | None = None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {"attempt": attempt_number, "status": status}
    if failure is not None:
        summary.update(
            {
                "stage": failure.stage,
                "code": failure.code,
                "retryable": failure.retryable,
                "scope": failure.scope,
                "http_status": failure.http_status,
            }
        )
    return summary


def execute_llm_task(
    request: LlmTaskRequest,
    *,
    parser: LlmParser,
    validator: LlmValidator,
    adapter: LlmAdapter | None = None,
    resolved_route: LlmRouting | None = None,
    transport_pool: LlmTransportPool | None = None,
    retry_policy: dict[str, Any] | None = None,
    cancellation_callback: Callable[[], None] | None = None,
) -> LlmRuntimeResult:
    _validate_request(request)
    cancelled_exc: BaseException | None = None

    def _check_cancelled() -> None:
        nonlocal cancelled_exc
        if cancellation_callback is None:
            return
        try:
            cancellation_callback()
        except BaseException as exc:
            cancelled_exc = exc
            raise

    def _is_cancellation_error(exc: BaseException) -> bool:
        return (cancelled_exc is not None and exc is cancelled_exc) or (
            type(exc).__name__ == "PipelineCancelled"
        )

    _check_cancelled()
    active_cancel_check = _check_cancelled if cancellation_callback is not None else None
    started = time.monotonic()
    normalized_retry = normalize_retry_policy(retry_policy, include_defaults=True)
    maximum_attempts = normalized_retry["maximum_attempts"]
    backoff_seconds = normalized_retry["initial_backoff_seconds"]
    route = resolved_route
    try:
        if route is None:
            route = resolve_llm_routing(request.routing_part)
        credential_resolver = _TEST_ONLY_CREDENTIAL_RESOLVER if str(os.environ.get("FITCV_REVIEW_E2E") or "").strip() == "1" else None
        api_key = credential_resolver(route) if credential_resolver is not None else resolve_llm_api_key(route)
        validate_llm_routing_ready(route, api_key=api_key)
    except Exception as exc:
        message = str(exc)
        code = "credentials_missing" if "API key" in message or "FITCV_LLM_API_KEY" in message else "routing_invalid"
        return _failed(
            request,
            route=route,
            response=None,
            failure=LlmRuntimeFailure(stage="routing", code=code, message=str(exc), scope="stage"),
            started=started,
        )

    test_runtime_enabled = str(os.environ.get("FITCV_REVIEW_E2E") or "").strip() == "1"
    selected_adapter = adapter or (_TEST_ONLY_LLM_ADAPTER if test_runtime_enabled else None) or (
        _anthropic_messages_adapter
        if route.wire_api == "messages"
        else _openai_compatible_adapter
    )
    default_adapter = adapter is None and not (test_runtime_enabled and _TEST_ONLY_LLM_ADAPTER is not None)
    adapter_name = (
        "anthropic_messages"
        if default_adapter and route.wire_api == "messages"
        else "openai_compatible" if default_adapter else "custom"
    )
    runtime_path = (
        "fitcv_llm_anthropic_messages"
        if default_adapter and route.wire_api == "messages"
        else "fitcv_llm_openai_compatible" if default_adapter else "fitcv_llm_custom"
    )
    attempt_summaries: list[dict[str, Any]] = []
    logical_request = request

    for attempt_number in range(1, maximum_attempts + 1):
        _check_cancelled()
        try:
            with _acquire_provider_slot(
                route,
                transport_pool=transport_pool,
                cancellation_callback=active_cancel_check,
            ):
                _wait_for_provider_request_start(route, cancellation_callback=active_cancel_check)
                if default_adapter:
                    response = selected_adapter(logical_request, route, api_key, transport_pool=transport_pool)
                else:
                    response = selected_adapter(logical_request, route, api_key)
        except LlmAdapterError as exc:
            _check_cancelled()
            failure = LlmRuntimeFailure(
                stage="adapter",
                code=exc.code,
                message=str(exc),
                retryable=exc.retryable,
                scope=exc.scope,
                http_status=exc.http_status,
                provider_diagnostics=exc.provider_diagnostics,
            )
            attempt_summaries.append(_attempt_summary(attempt_number, status="failed", failure=failure))
            if exc.retryable and attempt_number < maximum_attempts:
                if backoff_seconds > 0:
                    _sleep_with_cancellation(backoff_seconds, active_cancel_check)
                continue
            return _failed(
                request,
                route=route,
                response=None,
                failure=failure,
                started=started,
                adapter=exc.adapter or adapter_name,
                runtime_path=exc.runtime_path or runtime_path,
                attempt_count=attempt_number,
                attempt_summaries=tuple(attempt_summaries),
            )
        except Exception as exc:
            if _is_cancellation_error(exc):
                raise
            failure = LlmRuntimeFailure(
                stage="adapter",
                code="adapter_contract_error",
                message=str(exc),
                scope="stage",
            )
            attempt_summaries.append(_attempt_summary(attempt_number, status="failed", failure=failure))
            return _failed(
                request,
                route=route,
                response=None,
                failure=failure,
                started=started,
                adapter=adapter_name,
                runtime_path=runtime_path,
                attempt_count=attempt_number,
                attempt_summaries=tuple(attempt_summaries),
            )
        _check_cancelled()
        if not isinstance(response, LlmAdapterResponse):
            failure = LlmRuntimeFailure(
                stage="adapter",
                code="adapter_contract_error",
                message="Adapter must return LlmAdapterResponse.",
                scope="stage",
            )
            attempt_summaries.append(_attempt_summary(attempt_number, status="failed", failure=failure))
            return _failed(
                request,
                route=route,
                response=None,
                failure=failure,
                started=started,
                adapter=adapter_name,
                runtime_path=runtime_path,
                attempt_count=attempt_number,
                attempt_summaries=tuple(attempt_summaries),
            )

        if response.endpoint and response.endpoint != logical_request.compatibility_endpoint:
            logical_request = replace(logical_request, compatibility_endpoint=response.endpoint)
        try:
            parsed_value = parser(response)
        except Exception as exc:
            if _is_cancellation_error(exc):
                raise
            _check_cancelled()
            failure = LlmRuntimeFailure(
                stage="parse",
                code="parse_error",
                message=str(exc),
                retryable=True,
            )
            attempt_summaries.append(_attempt_summary(attempt_number, status="failed", failure=failure))
            if attempt_number < maximum_attempts:
                if backoff_seconds > 0:
                    _sleep_with_cancellation(backoff_seconds, active_cancel_check)
                continue
            return _failed(
                request,
                route=route,
                response=response,
                failure=failure,
                started=started,
                attempt_count=attempt_number,
                attempt_summaries=tuple(attempt_summaries),
            )
        try:
            validation = validator(parsed_value)
        except Exception as exc:
            if _is_cancellation_error(exc):
                raise
            failure = LlmRuntimeFailure(
                stage="validate",
                code="validation_error",
                message=str(exc),
                retryable=False,
                scope="stage",
            )
            attempt_summaries.append(_attempt_summary(attempt_number, status="failed", failure=failure))
            return _failed(
                request,
                route=route,
                response=response,
                failure=failure,
                started=started,
                parsed_value=parsed_value,
                attempt_count=attempt_number,
                attempt_summaries=tuple(attempt_summaries),
            )
        if not isinstance(validation, LlmValidationResult):
            failure = LlmRuntimeFailure(
                stage="validate",
                code="validation_error",
                message="Validator must return LlmValidationResult.",
                scope="stage",
            )
            attempt_summaries.append(_attempt_summary(attempt_number, status="failed", failure=failure))
            return _failed(
                request,
                route=route,
                response=response,
                failure=failure,
                started=started,
                parsed_value=parsed_value,
                attempt_count=attempt_number,
                attempt_summaries=tuple(attempt_summaries),
            )
        if not validation.valid:
            _check_cancelled()
            failure = LlmRuntimeFailure(
                stage="validate",
                code="validation_error",
                message="; ".join(validation.errors) or "Validation failed.",
                retryable=validation.retryable,
            )
            attempt_summaries.append(_attempt_summary(attempt_number, status="failed", failure=failure))
            if not validation.retryable:
                return _failed(
                    request,
                    route=route,
                    response=response,
                    failure=failure,
                    started=started,
                    parsed_value=parsed_value,
                    validation=validation,
                    attempt_count=attempt_number,
                    attempt_summaries=tuple(attempt_summaries),
                )
            if attempt_number < maximum_attempts:
                if backoff_seconds > 0:
                    _sleep_with_cancellation(backoff_seconds, active_cancel_check)
                continue
            return _failed(
                request,
                route=route,
                response=response,
                failure=failure,
                started=started,
                parsed_value=parsed_value,
                validation=validation,
                attempt_count=attempt_number,
                attempt_summaries=tuple(attempt_summaries),
            )
        attempt_summaries.append(_attempt_summary(attempt_number, status="succeeded"))
        return LlmRuntimeResult(
            status="succeeded",
            parsed_value=parsed_value,
            validation=validation,
            failure=None,
            provenance=_provenance(
                request,
                route=route,
                response=response,
                latency_ms=int((time.monotonic() - started) * 1000),
                attempt_count=attempt_number,
            ),
            adapter_response=response,
            attempt_summaries=tuple(attempt_summaries),
        )

    raise AssertionError("LLM retry loop completed without result")

def _response_format(request: LlmTaskRequest, *, responses_api: bool) -> dict[str, Any] | None:
    if request.response_mode == "text":
        return None
    if request.response_mode == "json_object":
        return {"type": "json_object"}
    schema_format = {
        "name": request.schema_name,
        "schema": request.schema,
        "strict": request.schema_strict,
    }
    if responses_api:
        return {"type": "json_schema", **schema_format}
    return {"type": "json_schema", "json_schema": schema_format}


def _openai_compatible_adapter(
    request: LlmTaskRequest,
    route: LlmRouting,
    api_key: str,
    *,
    transport_pool: LlmTransportPool | None = None,
) -> LlmAdapterResponse:
    import httpx

    if route.provider not in SUPPORTED_PROVIDER_IDS and not str(
        __import__("os").environ.get("FITCV_LOCAL_MODE") or ""
    ).strip():
        raise ValueError(f"Unsupported default-adapter provider: {route.provider}.")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    attempts = 0
    client: Any | None = None
    request_endpoint = ""
    request_payload: dict[str, Any] | None = None
    try:
        with (
            transport_pool.lease(route, api_key)
            if transport_pool is not None
            else httpx.Client(timeout=route.timeout_seconds)
        ) as client:
            if route.wire_api == "responses" and request.compatibility_endpoint != "chat_completions":
                attempts += 1
                payload: dict[str, Any] = {"model": route.model, "input": request.prompt}
                if request.max_output_tokens is not None:
                    payload["max_output_tokens"] = request.max_output_tokens
                if request.instructions:
                    payload["instructions"] = request.instructions
                response_format = _response_format(request, responses_api=True)
                if response_format is not None:
                    payload["text"] = {"format": response_format}
                request_endpoint = f"{route.base_url.rstrip('/')}/responses"
                request_payload = payload
                response = client.post(
                    request_endpoint,
                    headers=headers,
                    json=payload,
                )
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 404:
                        raise
                    attempts += 1
                    request_endpoint = f"{route.base_url.rstrip('/')}/chat/completions"
                    request_payload = _chat_payload(request, route)
                    response = client.post(
                        request_endpoint,
                        headers=headers,
                        json=request_payload,
                    )
                    response.raise_for_status()
                    body = decode_openai_compat_response_body(response)
                    raw_text = extract_openai_chat_completions_text(body)
                    selected_endpoint = "chat_completions"
                else:
                    body = decode_openai_compat_response_body(response)
                    raw_text = extract_openai_responses_text(body)
                    selected_endpoint = "responses"
            else:
                attempts += 1
                request_endpoint = f"{route.base_url.rstrip('/')}/chat/completions"
                request_payload = _chat_payload(request, route)
                response = client.post(
                    request_endpoint,
                    headers=headers,
                    json=request_payload,
                )
                response.raise_for_status()
                body = decode_openai_compat_response_body(response)
                raw_text = extract_openai_chat_completions_text(body)
                selected_endpoint = "chat_completions"
    except httpx.TimeoutException as exc:
        if transport_pool is not None:
            transport_pool.discard(route, api_key, client)
        raise LlmAdapterError(
            "adapter_timeout",
            str(exc),
            True,
            adapter="openai_compatible",
            runtime_path="fitcv_llm_openai_compatible",
        ) from exc
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise LlmAdapterError(
            "adapter_http_error",
            str(exc),
            status in {408, 409, 425, 429, 500, 502, 503, 504, 529},
            status,
            adapter="openai_compatible",
            runtime_path="fitcv_llm_openai_compatible",
            provider_diagnostics=_provider_http_diagnostics(
                exc.response,
                status=status,
                api_key=api_key,
                metadata={
                    "model": route.model,
                    "endpoint": request_endpoint,
                    "response_mode": str(request.response_mode),
                    "payload_fingerprint": _payload_fingerprint(request_payload or {}),
                },
            ),
        ) from exc
    except httpx.TransportError as exc:
        if transport_pool is not None:
            transport_pool.discard(route, api_key, client)
        raise LlmAdapterError(
            "adapter_transport_error",
            str(exc),
            True,
            adapter="openai_compatible",
            runtime_path="fitcv_llm_openai_compatible",
        ) from exc
    telemetry = {
        key: body[key]
        for key in ("usage", "cost")
        if isinstance(body.get(key), dict)
    }
    return LlmAdapterResponse(
        adapter="openai_compatible",
        runtime_path="fitcv_llm_openai_compatible",
        raw_text=raw_text,
        provider_payload=body,
        response_id=str(body.get("id") or body.get("response_id") or "").strip() or None,
        trace_id=str((getattr(response, "headers", {}) or {}).get("x-request-id") or "").strip() or None,
        attempt_count=attempts,
        telemetry=telemetry,
        endpoint=selected_endpoint,
        http_request_count=attempts,
    )


def _chat_payload(request: LlmTaskRequest, route: LlmRouting) -> dict[str, Any]:
    messages = []
    if request.instructions:
        messages.append({"role": "system", "content": request.instructions})
    messages.append({"role": "user", "content": request.prompt})
    payload: dict[str, Any] = {
        "model": route.model,
        "messages": messages,
        "temperature": route.temperature,
    }
    if request.max_output_tokens is not None:
        payload["max_tokens"] = request.max_output_tokens
    response_format = _response_format(request, responses_api=False)
    if response_format is not None:
        payload["response_format"] = response_format
    return payload


def _anthropic_messages_adapter(
    request: LlmTaskRequest,
    route: LlmRouting,
    api_key: str,
    *,
    transport_pool: LlmTransportPool | None = None,
) -> LlmAdapterResponse:
    import httpx

    headers = {
        "Content-Type": "application/json",
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }
    payload: dict[str, Any] = {
        "model": route.model,
        "max_tokens": request.max_output_tokens or 4096,
        "temperature": route.temperature,
        "messages": [{"role": "user", "content": request.prompt}],
    }
    if request.instructions:
        payload["system"] = request.instructions
    client: Any | None = None
    try:
        with (
            transport_pool.lease(route, api_key)
            if transport_pool is not None
            else httpx.Client(timeout=route.timeout_seconds)
        ) as client:
            response = client.post(
                f"{route.base_url.rstrip('/')}/v1/messages"
                if not route.base_url.rstrip("/").endswith("/v1")
                else f"{route.base_url.rstrip('/')}/messages",
                headers=headers,
                json=payload,
            )
            response.raise_for_status()
        body = response.json()
        raw_text = "".join(
            str(item.get("text") or "")
            for item in body.get("content", [])
            if isinstance(item, dict) and item.get("type") == "text"
        )
    except httpx.TimeoutException as exc:
        if transport_pool is not None and client is not None:
            transport_pool.discard(route, api_key, client)
        raise LlmAdapterError("adapter_timeout", str(exc), True, adapter="anthropic_messages", runtime_path="fitcv_llm_anthropic_messages") from exc
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise LlmAdapterError("adapter_http_error", str(exc), status in {408, 409, 425, 429, 500, 502, 503, 504, 529}, status, adapter="anthropic_messages", runtime_path="fitcv_llm_anthropic_messages") from exc
    except httpx.TransportError as exc:
        if transport_pool is not None and client is not None:
            transport_pool.discard(route, api_key, client)
        raise LlmAdapterError("adapter_transport_error", str(exc), True, adapter="anthropic_messages", runtime_path="fitcv_llm_anthropic_messages") from exc
    return LlmAdapterResponse(
        adapter="anthropic_messages",
        runtime_path="fitcv_llm_anthropic_messages",
        raw_text=raw_text,
        provider_payload=body,
        response_id=str(body.get("id") or "").strip() or None,
        trace_id=str((getattr(response, "headers", {}) or {}).get("request-id") or "").strip() or None,
        endpoint="messages",
        http_request_count=1,
    )
