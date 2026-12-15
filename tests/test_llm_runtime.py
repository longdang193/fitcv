"""
@meta
type: test
scope: unit
domain: llm_runtime
covers:
  - shared LLM request, adapter, parser, validator, failure, and provenance contracts
  - OpenAI-compatible structured transport symmetry
excludes:
  - live provider calls
  - stage-owned semantic repair and review
tags:
  - fast
  - ci-safe
"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest

from fitcv.llm_runtime import (
    LlmAdapterError,
    LlmAdapterResponse,
    LlmTransportPool,
    LlmTaskRequest,
    LlmValidationResult,
    execute_llm_task,
    install_test_llm_runtime,
    project_llm_runtime_evidence,
    parse_llm_json_object,
)
from fitcv.runtime_routing import LlmRouting


def test_transport_pool_reuses_safe_identity_and_closes_evicted_clients() -> None:
    class Client:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.closed = False

        def close(self) -> None:
            self.closed = True

    created: list[Client] = []

    def factory(**kwargs: Any) -> Client:
        client = Client(**kwargs)
        created.append(client)
        return client

    pool = LlmTransportPool(max_clients=1, client_factory=factory)
    first = pool.get(_route(), "secret-a")
    assert pool.get(_route(), "secret-a") is first
    second = pool.get(_route(), "secret-b")
    assert second is not first
    assert first.closed
    pool.close()
    assert second.closed


def test_transport_pool_keys_base_url_api_key_timeout_and_passes_bounded_limits() -> None:
    created: list[dict[str, Any]] = []

    class Client:
        def close(self) -> None:
            return

    def factory(**kwargs: Any) -> Client:
        created.append(kwargs)
        return Client()

    pool = LlmTransportPool(max_clients=8, client_factory=factory)
    route = _route()
    pool.get(route, "secret")
    pool.get(replace(route, base_url="https://other.example/v1"), "secret")
    pool.get(route, "other-secret")
    pool.get(replace(route, timeout_seconds=13.0), "secret")

    assert len(created) == 4
    limits = created[0]["limits"]
    assert limits.max_connections == 8
    assert limits.max_keepalive_connections == 8


def test_transport_pool_discards_failed_client_and_recovers() -> None:
    clients: list[Any] = []

    class Client:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    def factory(**_kwargs: Any) -> Client:
        client = Client()
        clients.append(client)
        return client

    pool = LlmTransportPool(client_factory=factory)
    route = _route()
    failed = pool.get(route, "secret")
    pool.discard(route, "secret")
    recovered = pool.get(route, "secret")

    assert failed.closed
    assert recovered is not failed
    pool.reset()
    assert recovered.closed
    assert len(clients) == 2


def test_transport_pool_stale_discard_keeps_newer_client() -> None:
    clients: list[Any] = []

    class Client:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    def factory(**_kwargs: Any) -> Client:
        client = Client()
        clients.append(client)
        return client

    pool = LlmTransportPool(client_factory=factory)
    route = _route()
    stale = pool.get(route, "secret")
    pool.discard(route, "secret")
    current = pool.get(route, "secret")

    pool.discard(route, "secret", stale)

    assert not current.closed
    assert pool.get(route, "secret") is current
    pool.close()


@pytest.mark.parametrize("retire_scope", ["discard", "eviction", "close"])
def test_transport_pool_defers_disposal_until_active_lease_settles(retire_scope: str) -> None:
    class Client:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    created: list[Client] = []

    def factory(**_kwargs: Any) -> Client:
        client = Client()
        created.append(client)
        return client

    pool = LlmTransportPool(max_clients=1, client_factory=factory)
    route = _route()
    entered = threading.Event()
    release = threading.Event()

    def active_request() -> None:
        with pool.lease(route, "secret") as client:
            entered.set()
            assert release.wait(timeout=2)
            assert not client.closed

    thread = threading.Thread(target=active_request)
    thread.start()
    assert entered.wait(timeout=2)

    if retire_scope == "discard":
        pool.discard(route, "secret")
    elif retire_scope == "eviction":
        pool.get(replace(route, base_url="https://other.example/v1"), "secret")
    else:
        pool.close()
        with pytest.raises(RuntimeError, match="scope is closed"):
            with pool.lease(route, "secret"):
                pass

    assert not created[0].closed
    release.set()
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert created[0].closed
    pool.close()


def test_anthropic_adapter_reuses_scoped_client_and_preserves_request_contract() -> None:
    from fitcv.llm_runtime import _anthropic_messages_adapter

    class Response:
        headers = {"request-id": "req-anthropic"}

        def raise_for_status(self) -> None:
            return

        def json(self) -> dict[str, Any]:
            return {
                "id": "msg-1",
                "content": [{"type": "text", "text": '{"answer":"ok"}'}],
                "usage": {"input_tokens": 3},
            }

    class Client:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []
            self.closed = False

        def post(self, url: str, **kwargs: Any) -> Response:
            self.calls.append((url, kwargs))
            return Response()

        def close(self) -> None:
            self.closed = True

    clients: list[Client] = []

    def factory(**_kwargs: Any) -> Client:
        client = Client()
        clients.append(client)
        return client

    pool = LlmTransportPool(client_factory=factory)
    route = replace(
        _route(wire_api="messages"),
        provider="anthropic",
        base_url="https://api.anthropic.example/v1",
    )
    request = replace(_request(), instructions="System rules", max_output_tokens=123)
    first = _anthropic_messages_adapter(request, route, "anthropic-secret", transport_pool=pool)
    second = _anthropic_messages_adapter(request, route, "anthropic-secret", transport_pool=pool)

    assert first.raw_text == second.raw_text == '{"answer":"ok"}'
    assert first.response_id == "msg-1"
    assert first.trace_id == "req-anthropic"
    assert len(clients) == 1
    assert len(clients[0].calls) == 2
    url, sent = clients[0].calls[0]
    assert url == "https://api.anthropic.example/v1/messages"
    assert sent["headers"]["x-api-key"] == "anthropic-secret"
    assert sent["headers"]["anthropic-version"] == "2023-06-01"
    assert sent["json"]["system"] == "System rules"
    assert sent["json"]["max_tokens"] == 123
    pool.close()
    assert clients[0].closed


def test_openai_adapter_reuses_compatible_client_until_pool_close() -> None:
    from fitcv.llm_runtime import _openai_compatible_adapter

    class Response:
        headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            return

        def json(self) -> dict[str, str]:
            return {"output_text": "ok"}

    class Client:
        def __init__(self) -> None:
            self.calls = 0
            self.closed = False

        def post(self, *_args: Any, **_kwargs: Any) -> Response:
            self.calls += 1
            return Response()

        def close(self) -> None:
            self.closed = True

    clients: list[Client] = []

    def factory(**_kwargs: Any) -> Client:
        client = Client()
        clients.append(client)
        return client

    pool = LlmTransportPool(client_factory=factory)
    route = _route()
    request = _request()
    first = _openai_compatible_adapter(request, route, "secret", transport_pool=pool)
    second = _openai_compatible_adapter(request, route, "secret", transport_pool=pool)

    assert first.raw_text == second.raw_text == "ok"
    assert len(clients) == 1
    assert clients[0].calls == 2
    pool.close()
    assert clients[0].closed


def test_openai_adapter_discards_transport_failed_client_before_recovery() -> None:
    import httpx
    from fitcv.llm_runtime import _openai_compatible_adapter

    class Response:
        headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            return

        def json(self) -> dict[str, str]:
            return {"output_text": "recovered"}

    class Client:
        def __init__(self, failed: bool) -> None:
            self.failed = failed
            self.closed = False

        def post(self, *_args: Any, **_kwargs: Any) -> Response:
            if self.failed:
                raise httpx.ConnectError("broken keep-alive socket")
            return Response()

        def close(self) -> None:
            self.closed = True

    clients: list[Client] = []

    def factory(**_kwargs: Any) -> Client:
        client = Client(not clients)
        clients.append(client)
        return client

    pool = LlmTransportPool(client_factory=factory)
    route = _route()
    with pytest.raises(LlmAdapterError) as error:
        _openai_compatible_adapter(_request(), route, "secret", transport_pool=pool)
    assert error.value.code == "adapter_transport_error"
    assert clients[0].closed

    recovered = _openai_compatible_adapter(_request(), route, "secret", transport_pool=pool)
    assert recovered.raw_text == "recovered"
    assert len(clients) == 2
    pool.close()

class _FakePacingClock:
    def __init__(self) -> None:
        self.current = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current += seconds

def _paced_route(*, provider: str = "openai_compatible", interval: float = 1.0) -> LlmRouting:
    return LlmRouting(
        provider=provider,
        base_url="https://provider.example/v1",
        wire_api="responses",
        model="cx/test-model",
        timeout_seconds=12.0,
        request_start_interval_secs=interval,
    )

def _reset_request_start_slots() -> None:
    from fitcv import llm_runtime as runtime_module

    slots = getattr(runtime_module, "_NEXT_REQUEST_START_BY_PROVIDER", None)
    if isinstance(slots, dict):
        slots.clear()


def _route(*, wire_api: str = "responses") -> LlmRouting:
    return LlmRouting(
        provider="openai_compatible",
        base_url="https://provider.example/v1",
        wire_api=wire_api,
        model="cx/test-model",
        timeout_seconds=12.0,
    )


def _response(raw_text: str = '{"value": 7}') -> LlmAdapterResponse:
    return LlmAdapterResponse(
        adapter="fake",
        runtime_path="fitcv_llm_fake",
        raw_text=raw_text,
        provider_payload={"output_text": raw_text},
        response_id="resp-1",
        trace_id="trace-1",
        attempt_count=1,
        telemetry={"usage": {"total_tokens": 3}},
    )


def _request() -> LlmTaskRequest:
    return LlmTaskRequest(
        routing_part="cv_generation_structured_write",
        prompt="Generate one document.",
        response_mode="json_schema",
        instructions="Return JSON only.",
        schema_name="fitcv_structured_cv_document",
        schema={"type": "object", "additionalProperties": False},
    )


def test_parse_llm_json_object_uses_adapter_text_only() -> None:
    response = _response('{"value": 9}')
    response = LlmAdapterResponse(
        adapter=response.adapter,
        runtime_path=response.runtime_path,
        raw_text=response.raw_text,
        provider_payload={"value": 1},
    )

    assert parse_llm_json_object(response) == {"value": 9}


def _run(
    *,
    adapter: Any,
    parser: Any = lambda response: json.loads(response.raw_text),
    validator: Any = lambda value: LlmValidationResult(valid=True, errors=[], details={}),
    retry_policy: dict[str, Any] | None = None,
):
    with (
        patch("fitcv.llm_runtime.resolve_llm_routing", return_value=_route()),
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
    ):
        return execute_llm_task(
            _request(),
            parser=parser,
            validator=validator,
            adapter=adapter,
            retry_policy=retry_policy or {"maximum_attempts": 1, "initial_backoff_seconds": 0},
        )


def test_execute_llm_task_runs_one_uniform_success_flow() -> None:
    """@proves cv_system.config-owned-generation-contract"""
    events: list[str] = []

    def adapter(request: LlmTaskRequest, route: LlmRouting, api_key: str) -> LlmAdapterResponse:
        events.append("adapter")
        assert request == _request()
        assert route == _route()
        assert api_key == "secret"
        return _response()

    def parser(response: LlmAdapterResponse) -> dict[str, int]:
        events.append("parser")
        return json.loads(response.raw_text)

    def validator(value: dict[str, int]) -> LlmValidationResult:
        events.append("validator")
        assert value == {"value": 7}
        return LlmValidationResult(valid=True, errors=[], details={"checked": True})

    result = _run(adapter=adapter, parser=parser, validator=validator)

    assert events == ["adapter", "parser", "validator"]
    assert result.status == "succeeded"
    assert result.parsed_value == {"value": 7}
    assert result.validation == LlmValidationResult(valid=True, errors=[], details={"checked": True})
    assert result.failure is None
    assert result.provenance.adapter == "fake"
    assert result.provenance.runtime_path == "fitcv_llm_fake"
    assert result.provenance.provider == "openai_compatible"
    assert result.provenance.model == "cx/test-model"
    assert result.provenance.wire_api == "responses"
    assert result.provenance.response_id == "resp-1"
    assert result.provenance.trace_id == "trace-1"
    assert not hasattr(result.provenance, "base_url")
    assert "secret" not in repr(result)


def test_test_runtime_seam_bypasses_production_credential_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FITCV_REVIEW_E2E", "1")
    credential_calls: list[str] = []
    adapter_calls: list[str] = []

    def credential_resolver(route: LlmRouting) -> str:
        credential_calls.append(route.provider)
        return "fixture-key"

    def adapter(request: LlmTaskRequest, route: LlmRouting, api_key: str) -> LlmAdapterResponse:
        adapter_calls.append(api_key)
        return _response()

    install_test_llm_runtime(adapter=adapter, credential_resolver=credential_resolver)
    with patch("fitcv.llm_runtime.resolve_llm_routing", return_value=_route()), \
         patch("fitcv.llm_runtime.resolve_llm_api_key", side_effect=AssertionError("production credential lookup")):
        result = execute_llm_task(
            _request(),
            parser=lambda response: json.loads(response.raw_text),
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
        )

    assert result.status == "succeeded"
    assert credential_calls == ["openai_compatible"]
    assert adapter_calls == ["fixture-key"]


@pytest.mark.parametrize(
    ("task_request", "message"),
    [
        (LlmTaskRequest("", "prompt", "text"), "routing_part"),
        (LlmTaskRequest("part", "", "text"), "prompt"),
        (LlmTaskRequest("part", "prompt", "invalid"), "response_mode"),
        (LlmTaskRequest("part", "prompt", "json_schema"), "schema_name"),
        (LlmTaskRequest("part", "prompt", "text", schema_name="x", schema={}), "schema"),
    ],
)
def test_execute_llm_task_rejects_invalid_programmer_contracts(
    task_request: LlmTaskRequest,
    message: str,
) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        execute_llm_task(
            task_request,
            parser=lambda response: response.raw_text,
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
            adapter=lambda request, route, api_key: _response(),
        )


def test_execute_llm_task_preserves_invalid_value_and_validation() -> None:
    validation = LlmValidationResult(valid=False, errors=["bad"], details={"rule": "x"})
    result = _run(adapter=lambda request, route, api_key: _response(), validator=lambda value: validation)

    assert result.status == "failed"
    assert result.parsed_value == {"value": 7}
    assert result.validation == validation
    assert result.failure is not None
    assert result.failure.stage == "validate"
    assert result.failure.code == "validation_error"


def test_execute_llm_task_normalizes_parser_and_validator_exceptions() -> None:
    parse_result = _run(
        adapter=lambda request, route, api_key: _response(),
        parser=lambda response: (_ for _ in ()).throw(ValueError("bad json")),
    )
    assert parse_result.status == "failed"
    assert parse_result.parsed_value is None
    assert parse_result.validation is None
    assert parse_result.failure is not None
    assert parse_result.failure.code == "parse_error"

    validate_result = _run(
        adapter=lambda request, route, api_key: _response(),
        validator=lambda value: (_ for _ in ()).throw(RuntimeError("bad validation")),
    )
    assert validate_result.status == "failed"
    assert validate_result.parsed_value == {"value": 7}
    assert validate_result.validation is None
    assert validate_result.failure is not None
    assert validate_result.failure.code == "validation_error"


def test_execute_llm_task_retries_transient_adapter_failure() -> None:
    calls = 0

    def adapter(request: LlmTaskRequest, route: LlmRouting, api_key: str) -> LlmAdapterResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise LlmAdapterError("adapter_timeout", "temporary timeout", True)
        return _response()

    result = _run(
        adapter=adapter,
        retry_policy={"maximum_attempts": 3, "initial_backoff_seconds": 0},
    )

    assert result.status == "succeeded"
    assert calls == 2
    assert result.provenance.attempt_count == 2


def test_execute_llm_task_retries_malformed_provider_output() -> None:
    responses = iter((_response("not json"), _response()))
    calls = 0

    def adapter(request: LlmTaskRequest, route: LlmRouting, api_key: str) -> LlmAdapterResponse:
        nonlocal calls
        calls += 1
        return next(responses)

    result = _run(
        adapter=adapter,
        retry_policy={"maximum_attempts": 3, "initial_backoff_seconds": 0},
    )

    assert result.status == "succeeded"
    assert result.parsed_value == {"value": 7}
    assert calls == 2
    assert result.provenance.attempt_count == 2


def test_execute_llm_task_retries_invalid_validation_then_preserves_final_failure() -> None:
    calls = 0
    invalid = LlmValidationResult(valid=False, errors=["invalid score"], details={})

    def adapter(request: LlmTaskRequest, route: LlmRouting, api_key: str) -> LlmAdapterResponse:
        nonlocal calls
        calls += 1
        return _response()

    result = _run(
        adapter=adapter,
        validator=lambda value: invalid,
        retry_policy={"maximum_attempts": 2, "initial_backoff_seconds": 0},
    )

    assert result.status == "failed"
    assert result.validation == invalid
    assert result.failure is not None
    assert result.failure.code == "validation_error"
    assert calls == 2
    assert result.provenance.attempt_count == 2


def test_execute_llm_task_does_not_retry_non_retryable_adapter_failure() -> None:
    calls = 0

    def adapter(request: LlmTaskRequest, route: LlmRouting, api_key: str) -> LlmAdapterResponse:
        nonlocal calls
        calls += 1
        raise LlmAdapterError("adapter_http_error", "bad request", False, 400)

    result = _run(
        adapter=adapter,
        retry_policy={"maximum_attempts": 3, "initial_backoff_seconds": 0},
    )

    assert result.status == "failed"
    assert result.failure is not None
    assert result.failure.retryable is False
    assert calls == 1
    assert result.provenance.attempt_count == 1


@pytest.mark.parametrize(
    ("error", "code", "retryable", "http_status"),
    [
        (LlmAdapterError("adapter_timeout", "timeout", True), "adapter_timeout", True, None),
        (
            LlmAdapterError("adapter_transport_error", "network", True),
            "adapter_transport_error",
            True,
            None,
        ),
        (
            LlmAdapterError("adapter_http_error", "rate limited", True, 429),
            "adapter_http_error",
            True,
            429,
        ),
    ],
)
def test_execute_llm_task_preserves_adapter_failures(
    error: LlmAdapterError,
    code: str,
    retryable: bool,
    http_status: int | None,
) -> None:
    def adapter(request: LlmTaskRequest, route: LlmRouting, api_key: str) -> LlmAdapterResponse:
        raise error

    result = _run(adapter=adapter)

    assert result.status == "failed"
    assert result.failure is not None
    assert result.failure.stage == "adapter"
    assert result.failure.code == code
    assert result.failure.retryable is retryable
    assert result.failure.http_status == http_status


def test_execute_llm_task_normalizes_unknown_and_malformed_adapter_results() -> None:
    unknown = _run(
        adapter=lambda request, route, api_key: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert unknown.failure is not None
    assert unknown.failure.code == "adapter_contract_error"

    malformed = _run(adapter=lambda request, route, api_key: {"raw_text": "not-contract"})
    assert malformed.failure is not None
    assert malformed.failure.code == "adapter_contract_error"


class _HttpResponse:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)
        self.headers = {"content-type": "application/json", "x-request-id": "trace-http"}

    def json(self) -> dict[str, Any]:
        return dict(self._payload)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import httpx

            request = httpx.Request("POST", "https://provider.example/v1/responses")
            raise httpx.HTTPStatusError(
                "http error",
                request=request,
                response=httpx.Response(
                    self.status_code,
                    headers=self.headers,
                    content=self.text,
                    request=request,
                ),
            )


class _HttpClient:
    def __init__(self, responses: list[_HttpResponse], calls: list[dict[str, Any]]) -> None:
        self._responses = responses
        self._calls = calls

    def __enter__(self) -> _HttpClient:
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> _HttpResponse:
        self._calls.append({"url": url, "headers": headers, "json": json})
        return self._responses.pop(0)


def test_default_adapter_preserves_json_schema_on_responses_404_fallback() -> None:
    calls: list[dict[str, Any]] = []
    responses = [
        _HttpResponse(404, {"error": "missing"}),
        _HttpResponse(
            200,
            {
                "id": "resp-chat",
                "choices": [{"message": {"content": '{"value": 7}'}}],
                "usage": {"total_tokens": 9},
            },
        ),
    ]

    with (
        patch("fitcv.llm_runtime.resolve_llm_routing", return_value=_route()),
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
        patch("httpx.Client", return_value=_HttpClient(responses, calls)),
    ):
        result = execute_llm_task(
            _request(),
            parser=lambda response: json.loads(response.raw_text),
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
        )

    assert result.status == "succeeded"
    assert len(calls) == 2
    assert calls[0]["url"].endswith("/responses")
    assert calls[0]["json"]["text"]["format"] == {
        "type": "json_schema",
        "name": "fitcv_structured_cv_document",
        "schema": {"type": "object", "additionalProperties": False},
        "strict": True,
    }
    assert calls[1]["url"].endswith("/chat/completions")
    assert calls[1]["json"]["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": "fitcv_structured_cv_document",
            "schema": {"type": "object", "additionalProperties": False},
            "strict": True,
        },
    }
    assert result.adapter_response is not None
    assert result.adapter_response.attempt_count == 2
    assert result.adapter_response.response_id == "resp-chat"
    assert result.adapter_response.telemetry["usage"] == {"total_tokens": 9}


def test_compatibility_endpoint_is_reused_after_responses_fallback() -> None:
    calls: list[dict[str, Any]] = []
    responses = [
        _HttpResponse(404, {"error": "missing"}),
        _HttpResponse(200, {"id": "resp-chat", "choices": [{"message": {"content": "not-json"}}]}),
        _HttpResponse(200, {"id": "resp-chat-2", "choices": [{"message": {"content": '{"value": 7}'}}]}),
    ]
    with (
        patch("fitcv.llm_runtime.resolve_llm_routing", return_value=_route()),
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
        patch("httpx.Client", return_value=_HttpClient(responses, calls)),
    ):
        result = execute_llm_task(
            _request(),
            parser=parse_llm_json_object,
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
            retry_policy={"maximum_attempts": 2, "initial_backoff_seconds": 0},
        )

    assert result.status == "succeeded"
    assert [call["url"].rsplit("/", 1)[-1] for call in calls] == [
        "responses",
        "completions",
        "completions",
    ]
    assert result.attempt_summaries[0]["code"] == "parse_error"
    assert result.adapter_response is not None
    assert result.adapter_response.http_request_count == 1


def test_non_retryable_local_validator_failure_stops_without_retry() -> None:
    calls: list[int] = []

    def adapter(request: LlmTaskRequest, route: LlmRouting, api_key: str) -> LlmAdapterResponse:
        calls.append(1)
        return _response()

    result = _run(
        adapter=adapter,
        validator=lambda value: (_ for _ in ()).throw(RuntimeError("local validator bug")),
        retry_policy={"maximum_attempts": 3, "initial_backoff_seconds": 0},
    )

    assert result.status == "failed"
    assert result.failure is not None
    assert result.failure.retryable is False
    assert result.failure.scope == "stage"
    assert len(calls) == 1


def test_http_529_is_retryable() -> None:
    result = _run(
        adapter=lambda request, route, api_key: (_ for _ in ()).throw(
            LlmAdapterError("adapter_http_error", "overloaded", True, 529)
        ),
        retry_policy={"maximum_attempts": 2, "initial_backoff_seconds": 0},
    )

    assert result.failure is not None
    assert result.failure.http_status == 529
    assert result.failure.retryable is True
    assert len(result.attempt_summaries) == 2


def test_default_adapters_receive_output_token_budget() -> None:
    calls: list[dict[str, Any]] = []
    responses = [_HttpResponse(200, {"id": "resp-budget", "output_text": '{"value": 7}'})]
    request = LlmTaskRequest(
        routing_part="enrich_extraction",
        prompt="Extract one job.",
        response_mode="json_object",
        max_output_tokens=123,
    )
    with (
        patch("fitcv.llm_runtime.resolve_llm_routing", return_value=_route()),
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
        patch("httpx.Client", return_value=_HttpClient(responses, calls)),
    ):
        result = execute_llm_task(
            request,
            parser=lambda response: json.loads(response.raw_text),
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
        )

    assert result.status == "succeeded"
    assert calls[0]["json"]["max_output_tokens"] == 123


def test_default_adapter_preserves_safe_http_400_diagnostics_without_secrets() -> None:
    calls: list[dict[str, Any]] = []
    responses = [
        _HttpResponse(
            400,
            {
                "error": {
                    "message": "Invalid request body",
                    "type": "invalid_request_error",
                    "code": "invalid_input",
                    "param": "input",
                    "request_id": "body-request-id",
                    "api_key": "sk-do-not-leak",
                    "token": "nested-secret",
                },
                "request_id": "body-request-id",
                "secret": "top-level-secret",
            },
        )
    ]

    with (
        patch("fitcv.llm_runtime.resolve_llm_routing", return_value=_route()),
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
        patch("httpx.Client", return_value=_HttpClient(responses, calls)),
    ):
        result = execute_llm_task(
            _request(),
            parser=lambda response: json.loads(response.raw_text),
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
        )

    assert result.status == "failed"
    assert result.failure is not None
    assert result.failure.code == "adapter_http_error"
    assert result.failure.message == "http error"
    assert result.failure.http_status == 400
    assert result.failure.provider_diagnostics == {
        "status": 400,
        "message": "Invalid request body",
        "type": "invalid_request_error",
        "code": "invalid_input",
        "param": "input",
        "request_id": "trace-http",
        "error_body": '{"code":"invalid_input","message":"Invalid request body","param":"input","type":"invalid_request_error"}',
        "model": "cx/test-model",
        "endpoint": "https://provider.example/v1/responses",
        "response_mode": "json_schema",
        "payload_fingerprint": result.failure.provider_diagnostics["payload_fingerprint"],
    }
    assert len(result.failure.provider_diagnostics["payload_fingerprint"]) == 64
    assert "Generate one document" not in json.dumps(result.failure.provider_diagnostics)

    evidence = project_llm_runtime_evidence(result)
    assert evidence["failure"]["provider_diagnostics"] == result.failure.provider_diagnostics
    serialized = json.dumps(evidence, sort_keys=True)
    assert "sk-do-not-leak" not in serialized
    assert "nested-secret" not in serialized
    assert "top-level-secret" not in serialized

def test_execute_llm_task_passes_empty_adapter_text_to_parser() -> None:
    seen: list[str] = []

    result = _run(
        adapter=lambda request, route, api_key: _response(""),
        parser=lambda response: seen.append(response.raw_text) or {"empty": True},
    )

    assert seen == [""]
    assert result.status == "succeeded"
    assert result.parsed_value == {"empty": True}


def test_default_adapter_passes_empty_json_object_text_to_parser() -> None:
    calls: list[dict[str, Any]] = []
    responses = [_HttpResponse(200, {"id": "resp-empty", "output_text": ""})]
    request = LlmTaskRequest(
        routing_part="enrich_extraction",
        prompt="Extract one job.",
        response_mode="json_object",
    )
    seen: list[str] = []

    with (
        patch("fitcv.llm_runtime.resolve_llm_routing", return_value=_route()),
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
        patch("httpx.Client", return_value=_HttpClient(responses, calls)),
    ):
        result = execute_llm_task(
            request,
            parser=lambda response: seen.append(response.raw_text) or {"empty": True},
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
        )

    assert seen == [""]
    assert result.status == "succeeded"
    assert calls[0]["json"]["text"]["format"] == {"type": "json_object"}


def test_project_llm_runtime_evidence_serializes_only_canonical_safe_fields() -> None:
    success = _run(
        adapter=lambda request, route, api_key: LlmAdapterResponse(
            adapter="fake",
            runtime_path="fitcv_llm_fake",
            raw_text='{"value": 7}',
            provider_payload={
                "model": "gpt-5.4-2026-01-01",
                "reasoning": {"effort": "high"},
            },
            response_id="resp-1",
            telemetry={
                "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
                "cost": {"total_cost": 0.03},
            },
        )
    )
    evidence = project_llm_runtime_evidence(success)

    assert evidence["contract_version"] == "llm_runtime_evidence_v1"
    assert evidence["status"] == "succeeded"
    assert evidence["failure"] is None
    assert evidence["provenance"]["routing_part"] == "cv_generation_structured_write"
    assert evidence["provenance"]["model"] == "cx/test-model"
    assert evidence["provenance"]["response_id"] == "resp-1"
    assert evidence["telemetry"] == {
        "provider_reported_model": "gpt-5.4-2026-01-01",
        "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
        "cost": {"total_cost": 0.03},
        "reasoning": {"effort": "high"},
    }
    assert "route_part" not in evidence["provenance"]
    serialized = json.dumps(evidence, sort_keys=True)
    assert "secret" not in serialized
    assert "provider_payload" not in serialized
    assert "raw_text" not in serialized

    failure = _run(
        adapter=lambda request, route, api_key: (_ for _ in ()).throw(
            LlmAdapterError("adapter_http_error", "rate limited", True, 429)
        )
    )
    failed_evidence = project_llm_runtime_evidence(failure)
    assert failed_evidence["status"] == "failed"
    assert failed_evidence["failure"] == {
        "stage": "adapter",
        "code": "adapter_http_error",
        "message": "rate limited",
        "retryable": True,
        "scope": "item",
        "http_status": 429,
    }


def test_execute_llm_task_uses_pre_resolved_route_without_reloading_config() -> None:
    route = _route(wire_api="chat_completions")
    seen: list[LlmRouting] = []

    def adapter(request: LlmTaskRequest, resolved_route: LlmRouting, api_key: str) -> LlmAdapterResponse:
        assert request == _request()
        assert api_key == "secret"
        seen.append(resolved_route)
        return _response()

    with (
        patch("fitcv.llm_runtime.resolve_llm_routing") as mock_resolve,
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
    ):
        result = execute_llm_task(
            _request(),
            parser=lambda response: json.loads(response.raw_text),
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
            adapter=adapter,
            resolved_route=route,
        )

    mock_resolve.assert_not_called()
    assert seen == [route]
    assert result.status == "succeeded"
    assert result.provenance.provider == route.provider
    assert result.provenance.model == route.model
    assert result.provenance.wire_api == route.wire_api

def test_execute_llm_task_spaces_same_provider_request_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv import llm_runtime as runtime_module

    _reset_request_start_slots()
    clock = _FakePacingClock()
    starts: list[float] = []
    monkeypatch.setattr(runtime_module, "_REQUEST_START_MONOTONIC", clock.monotonic, raising=False)
    monkeypatch.setattr(runtime_module, "_REQUEST_START_SLEEP", clock.sleep, raising=False)

    def adapter(request, route, api_key):
        starts.append(clock.current)
        return _response()

    with patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"):
        for _ in range(2):
            result = execute_llm_task(
                _request(),
                parser=lambda response: json.loads(response.raw_text),
                validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
                adapter=adapter,
                resolved_route=_paced_route(interval=1.0),
            )
            assert result.status == "succeeded"

    assert starts == [0.0, 1.0]
    assert clock.sleeps == [1.0]

def test_execute_llm_task_keeps_provider_pacing_buckets_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv import llm_runtime as runtime_module

    _reset_request_start_slots()
    clock = _FakePacingClock()
    starts: list[tuple[str, float]] = []
    monkeypatch.setattr(runtime_module, "_REQUEST_START_MONOTONIC", clock.monotonic, raising=False)
    monkeypatch.setattr(runtime_module, "_REQUEST_START_SLEEP", clock.sleep, raising=False)

    def adapter(request, route, api_key):
        starts.append((route.provider, clock.current))
        return _response()

    with patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"):
        for provider in ("openai", "anthropic"):
            execute_llm_task(
                _request(),
                parser=lambda response: json.loads(response.raw_text),
                validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
                adapter=adapter,
                resolved_route=_paced_route(provider=provider, interval=1.0),
            )

    assert starts == [("openai", 0.0), ("anthropic", 0.0)]
    assert clock.sleeps == []

def test_execute_llm_task_zero_interval_and_routing_failure_do_not_reserve_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv import llm_runtime as runtime_module

    _reset_request_start_slots()
    clock = _FakePacingClock()
    monkeypatch.setattr(runtime_module, "_REQUEST_START_MONOTONIC", clock.monotonic, raising=False)
    monkeypatch.setattr(runtime_module, "_REQUEST_START_SLEEP", clock.sleep, raising=False)

    with patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"):
        result = execute_llm_task(
            _request(),
            parser=lambda response: json.loads(response.raw_text),
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
            adapter=lambda request, route, api_key: _response(),
            resolved_route=_paced_route(interval=0.0),
        )
    assert result.status == "succeeded"
    assert clock.sleeps == []

    with patch(
        "fitcv.llm_runtime.resolve_llm_api_key",
        side_effect=RuntimeError("OpenAI-compatible LLM routing requires FITCV_LLM_API_KEY in env."),
    ):
        failed = execute_llm_task(
            _request(),
            parser=lambda response: json.loads(response.raw_text),
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
            adapter=lambda request, route, api_key: _response(),
            resolved_route=_paced_route(interval=1.0),
        )
    assert failed.failure is not None
    assert failed.failure.stage == "routing"
    assert failed.failure.code == "credentials_missing"
    assert getattr(runtime_module, "_NEXT_REQUEST_START_BY_PROVIDER", {}) == {}


def test_execute_llm_task_bounds_per_provider_in_flight_requests() -> None:
    from concurrent.futures import ThreadPoolExecutor

    pool = LlmTransportPool()
    route = replace(_route(), provider="openai_compatible", max_in_flight=2)
    lock = threading.Lock()
    active = 0
    peak = 0
    first_two_entered = threading.Barrier(2, timeout=2.0)
    release_first_two = threading.Event()
    call_index = 0

    def adapter(request: LlmTaskRequest, resolved: LlmRouting, api_key: str) -> LlmAdapterResponse:
        nonlocal active, peak, call_index
        with lock:
            active += 1
            peak = max(peak, active)
            my_idx = call_index
            call_index += 1
        try:
            if my_idx < 2:
                first_two_entered.wait()
                assert release_first_two.wait(timeout=2.0)
            return _response()
        finally:
            with lock:
                active -= 1

    with (
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
        ThreadPoolExecutor(max_workers=6) as executor,
    ):
        futures = [
            executor.submit(
                execute_llm_task,
                _request(),
                parser=lambda response: json.loads(response.raw_text),
                validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
                adapter=adapter,
                resolved_route=route,
                transport_pool=pool,
            )
            for _ in range(6)
        ]
        # Give remaining 4 threads a brief chance to collide if unbounded before releasing first two.
        threading.Event().wait(0.05)
        release_first_two.set()
        results = [future.result(timeout=5.0) for future in futures]

    assert all(res.status == "succeeded" for res in results)
    assert peak == 2
    assert pool.in_flight_count("openai_compatible") == 0
    pool.close()


def test_execute_llm_task_composes_provider_limit_with_transport_pool_lease() -> None:
    from concurrent.futures import ThreadPoolExecutor

    class Response:
        headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            return

        def json(self) -> dict[str, str]:
            return {"output_text": '{"value": 7}'}

    lock = threading.Lock()
    active_posts = 0
    peak_posts = 0

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.calls = 0
            self.closed = False

        def post(self, *_args: Any, **_kwargs: Any) -> Response:
            nonlocal active_posts, peak_posts
            with lock:
                active_posts += 1
                peak_posts = max(peak_posts, active_posts)
                self.calls += 1
            try:
                threading.Event().wait(0.02)
                return Response()
            finally:
                with lock:
                    active_posts -= 1

        def close(self) -> None:
            self.closed = True

    clients: list[Client] = []

    def factory(**kwargs: Any) -> Client:
        client = Client(**kwargs)
        clients.append(client)
        return client

    pool = LlmTransportPool(client_factory=factory)
    route = replace(_route(), provider="openai_compatible", max_in_flight=1)

    with (
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
        ThreadPoolExecutor(max_workers=3) as executor,
    ):
        results = list(
            executor.map(
                lambda _: execute_llm_task(
                    _request(),
                    parser=lambda response: json.loads(response.raw_text),
                    validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
                    resolved_route=route,
                    transport_pool=pool,
                ),
                range(3),
            )
        )

    assert all(res.status == "succeeded" for res in results)
    assert peak_posts == 1
    assert len(clients) == 1
    assert clients[0].calls == 3
    assert pool.in_flight_count() == 0
    pool.close()
    assert clients[0].closed


def test_execute_llm_task_avoids_head_of_line_blocking_across_providers() -> None:
    from concurrent.futures import ThreadPoolExecutor

    pool = LlmTransportPool()
    slow_route = replace(_route(), provider="openai", max_in_flight=1)
    fast_route = replace(_route(), provider="anthropic", wire_api="messages", max_in_flight=2)
    slow_entered = threading.Event()
    release_slow = threading.Event()
    fast_entered = threading.Barrier(2, timeout=2.0)

    def adapter(request: LlmTaskRequest, resolved: LlmRouting, api_key: str) -> LlmAdapterResponse:
        if resolved.provider == "openai":
            slow_entered.set()
            assert release_slow.wait(timeout=2.0)
        else:
            fast_entered.wait()
        return _response()

    with (
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
        ThreadPoolExecutor(max_workers=4) as executor,
    ):
        slow_1 = executor.submit(
            execute_llm_task,
            _request(),
            parser=lambda response: json.loads(response.raw_text),
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
            adapter=adapter,
            resolved_route=slow_route,
            transport_pool=pool,
        )
        assert slow_entered.wait(timeout=2.0)
        slow_2 = executor.submit(
            execute_llm_task,
            _request(),
            parser=lambda response: json.loads(response.raw_text),
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
            adapter=adapter,
            resolved_route=slow_route,
            transport_pool=pool,
        )
        fast_1 = executor.submit(
            execute_llm_task,
            _request(),
            parser=lambda response: json.loads(response.raw_text),
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
            adapter=adapter,
            resolved_route=fast_route,
            transport_pool=pool,
        )
        fast_2 = executor.submit(
            execute_llm_task,
            _request(),
            parser=lambda response: json.loads(response.raw_text),
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
            adapter=adapter,
            resolved_route=fast_route,
            transport_pool=pool,
        )
        assert fast_1.result(timeout=2.0).status == "succeeded"
        assert fast_2.result(timeout=2.0).status == "succeeded"
        assert not slow_1.done()
        assert not slow_2.done()
        release_slow.set()
        assert slow_1.result(timeout=2.0).status == "succeeded"
        assert slow_2.result(timeout=2.0).status == "succeeded"

    assert pool.in_flight_count() == 0
    pool.close()


def test_provider_capacity_preserves_pacing_after_waiting_for_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from fitcv import llm_runtime as runtime_module

    _reset_request_start_slots()
    clock = _FakePacingClock()
    monkeypatch.setattr(runtime_module, "_REQUEST_START_MONOTONIC", clock.monotonic, raising=False)
    monkeypatch.setattr(runtime_module, "_REQUEST_START_SLEEP", clock.sleep, raising=False)

    pool = LlmTransportPool()
    route = replace(_paced_route(provider="openai_compatible", interval=1.0), max_in_flight=1)
    starts: list[float] = []

    def adapter(request: LlmTaskRequest, resolved: LlmRouting, api_key: str) -> LlmAdapterResponse:
        starts.append(clock.current)
        return _response()

    with (
        patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
        ThreadPoolExecutor(max_workers=3) as executor,
    ):
        results = list(
            executor.map(
                lambda _: execute_llm_task(
                    _request(),
                    parser=lambda response: json.loads(response.raw_text),
                    validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
                    adapter=adapter,
                    resolved_route=route,
                    transport_pool=pool,
                ),
                range(3),
            )
        )

    assert all(res.status == "succeeded" for res in results)
    assert sorted(starts) == [0.0, 1.0, 2.0]
    assert pool.in_flight_count() == 0
    pool.close()


def test_provider_slot_releases_on_timeout_and_backoff_preserves_retry_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    class Response:
        def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = json.dumps(payload)
            self.headers = {"content-type": "application/json", "x-request-id": "trace-retry"}

        def json(self) -> dict[str, Any]:
            return dict(self._payload)

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                req = httpx.Request("POST", "https://provider.example/v1/responses")
                raise httpx.HTTPStatusError(
                    "rate limited",
                    request=req,
                    response=httpx.Response(self.status_code, headers=self.headers, content=self.text, request=req),
                )

    class Client:
        def __init__(self) -> None:
            self.closed = False
            self.calls = 0

        def post(self, *_args: Any, **_kwargs: Any) -> Response:
            self.calls += 1
            if len(clients) == 1:
                raise httpx.ReadTimeout("timed out")
            if self.calls == 1:
                return Response(429, {"error": {"message": "slow down"}})
            return Response(200, {"id": "resp-ok", "output_text": '{"value": 7}'})

        def close(self) -> None:
            self.closed = True

    clients: list[Client] = []
    backoff_in_flight: list[int] = []

    def factory(**_kwargs: Any) -> Client:
        client = Client()
        clients.append(client)
        return client

    pool = LlmTransportPool(client_factory=factory)
    route = replace(_route(), provider="openai_compatible", max_in_flight=1)

    def record_sleep(_seconds: float) -> None:
        backoff_in_flight.append(pool.in_flight_count("openai_compatible"))

    monkeypatch.setattr("fitcv.llm_runtime.time.sleep", record_sleep)

    with patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"):
        result = execute_llm_task(
            _request(),
            parser=lambda response: json.loads(response.raw_text),
            validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
            resolved_route=route,
            transport_pool=pool,
            retry_policy={"maximum_attempts": 3, "initial_backoff_seconds": 1},
        )

    assert result.status == "succeeded"
    assert result.provenance.attempt_count == 3
    assert [s["code"] for s in result.attempt_summaries[:2]] == ["adapter_timeout", "adapter_http_error"]
    assert result.attempt_summaries[0]["retryable"] is True
    assert result.attempt_summaries[1]["retryable"] is True
    assert result.attempt_summaries[1]["http_status"] == 429
    assert backoff_in_flight == [0, 0]
    assert len(clients) == 2
    assert clients[0].closed is True
    assert pool.in_flight_count() == 0
    pool.close()
    assert clients[1].closed is True


def test_transport_pool_close_wakes_waiter_blocked_on_full_provider_slot_and_scales_limits() -> None:
    class Client:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.closed = False

        def close(self) -> None:
            self.closed = True

    clients: list[Client] = []

    def factory(**kwargs: Any) -> Client:
        client = Client(**kwargs)
        clients.append(client)
        return client

    pool = LlmTransportPool(client_factory=factory)
    high_route = replace(_route(), base_url="https://high.example/v1", max_in_flight=12)
    pool.get(high_route, "secret")
    assert clients[0].kwargs["limits"].max_connections == 12
    assert clients[0].kwargs["limits"].max_keepalive_connections == 12

    route = replace(_route(), provider="openai_compatible", max_in_flight=1)
    entered = threading.Event()
    release = threading.Event()
    waiter_waiting = threading.Event()
    waiter_errors: list[BaseException] = []

    def holder() -> None:
        with pool.lease(route, "secret"):
            entered.set()
            assert release.wait(timeout=2.0)

    def waiter() -> None:
        waiter_waiting.set()
        try:
            with pool.lease(route, "secret"):
                pass
        except BaseException as exc:
            waiter_errors.append(exc)

    holder_thread = threading.Thread(target=holder)
    holder_thread.start()
    assert entered.wait(timeout=2.0)

    waiter_thread = threading.Thread(target=waiter)
    waiter_thread.start()
    assert waiter_waiting.wait(timeout=2.0)
    threading.Event().wait(0.03)

    pool.close()
    waiter_thread.join(timeout=2.0)
    assert not waiter_thread.is_alive()
    assert len(waiter_errors) == 1
    assert isinstance(waiter_errors[0], RuntimeError)
    assert "scope is closed" in str(waiter_errors[0])

    release.set()
    holder_thread.join(timeout=2.0)
    assert not holder_thread.is_alive()
    assert all(client.closed for client in clients)
    assert pool.in_flight_count() == 0


class _CancelledSentinel(Exception):
    pass


def test_execute_llm_task_cancels_during_retry_backoff_without_sleeping_full_interval() -> None:
    import time

    attempts = 0
    cancelled = threading.Event()

    def adapter(_request: LlmTaskRequest, _route: LlmRouting, _api_key: str) -> LlmAdapterResponse:
        nonlocal attempts
        attempts += 1
        raise LlmAdapterError("adapter_timeout", "timed out", retryable=True)

    def check_cancelled() -> None:
        if cancelled.is_set():
            raise _CancelledSentinel("cancelled during backoff")

    timer = threading.Timer(0.05, cancelled.set)
    timer.start()
    started = time.monotonic()
    try:
        with (
            patch("fitcv.llm_runtime.resolve_llm_routing", return_value=_route()),
            patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
            pytest.raises(_CancelledSentinel, match="cancelled during backoff"),
        ):
            execute_llm_task(
                _request(),
                parser=lambda response: json.loads(response.raw_text),
                validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
                adapter=adapter,
                retry_policy={"maximum_attempts": 3, "initial_backoff_seconds": 5.0},
                cancellation_callback=check_cancelled,
            )
    finally:
        timer.cancel()

    elapsed = time.monotonic() - started
    assert attempts == 1
    assert elapsed < 1.0


def test_execute_llm_task_cancels_during_parse_retry_backoff_without_wrapping_error() -> None:
    import time

    attempts = 0
    cancelled = threading.Event()

    def adapter(_request: LlmTaskRequest, _route: LlmRouting, _api_key: str) -> LlmAdapterResponse:
        nonlocal attempts
        attempts += 1
        return _response("not valid json")

    def check_cancelled() -> None:
        if cancelled.is_set():
            raise _CancelledSentinel("cancelled during parse backoff")

    timer = threading.Timer(0.05, cancelled.set)
    timer.start()
    started = time.monotonic()
    try:
        with (
            patch("fitcv.llm_runtime.resolve_llm_routing", return_value=_route()),
            patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
            pytest.raises(_CancelledSentinel, match="cancelled during parse backoff"),
        ):
            execute_llm_task(
                _request(),
                parser=lambda response: json.loads(response.raw_text),
                validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
                adapter=adapter,
                retry_policy={"maximum_attempts": 3, "initial_backoff_seconds": 5.0},
                cancellation_callback=check_cancelled,
            )
    finally:
        timer.cancel()

    elapsed = time.monotonic() - started
    assert attempts == 1
    assert elapsed < 1.0


def test_execute_llm_task_cancels_while_waiting_for_provider_slot() -> None:
    import time

    pool = LlmTransportPool()
    route = replace(_route(), provider="openai_compatible", max_in_flight=1)
    slot_entered = threading.Event()
    release_slot = threading.Event()
    cancelled = threading.Event()

    def holder() -> None:
        with pool.provider_slot(route):
            slot_entered.set()
            assert release_slot.wait(timeout=3.0)

    def check_cancelled() -> None:
        if cancelled.is_set():
            raise _CancelledSentinel("cancelled while waiting for slot")

    holder_thread = threading.Thread(target=holder)
    holder_thread.start()
    assert slot_entered.wait(timeout=2.0)

    timer = threading.Timer(0.05, cancelled.set)
    timer.start()
    started = time.monotonic()
    try:
        with (
            patch("fitcv.llm_runtime.resolve_llm_api_key", return_value="secret"),
            pytest.raises(_CancelledSentinel, match="cancelled while waiting for slot"),
        ):
            execute_llm_task(
                _request(),
                parser=lambda response: json.loads(response.raw_text),
                validator=lambda value: LlmValidationResult(valid=True, errors=[], details={}),
                adapter=lambda *_a: _response(),
                resolved_route=route,
                transport_pool=pool,
                cancellation_callback=check_cancelled,
            )
    finally:
        timer.cancel()
        release_slot.set()
        holder_thread.join(timeout=2.0)
        pool.close()

    assert (time.monotonic() - started) < 1.0
    assert pool.in_flight_count() == 0


def test_execute_llm_task_without_cancellation_callback_preserves_single_backoff_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep_calls: list[float] = []
    attempts = 0

    def adapter(_request: LlmTaskRequest, _route: LlmRouting, _api_key: str) -> LlmAdapterResponse:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise LlmAdapterError("adapter_timeout", "timed out", retryable=True)
        return _response()

    monkeypatch.setattr("fitcv.llm_runtime.time.sleep", sleep_calls.append)
    result = _run(
        adapter=adapter,
        retry_policy={"maximum_attempts": 2, "initial_backoff_seconds": 3},
    )

    assert result.status == "succeeded"
    assert attempts == 2
    assert sleep_calls == [3]
