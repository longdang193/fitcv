# Design

## Context

See `proposal.md` and `specs/llm-retry-policy/spec.md`. The current implementation already has a bounded runtime loop, but stage-specific retry ownership and adapter classification do not expose the same contract. Enrichment also needs to keep its item-level fallback and cancellation behavior without adding nested retries.

## Goals / Non-Goals

**Goals:**

- Make transient response failures recoverable through one bounded owner per stage.
- Keep item-scoped failures isolated while preserving stage-fatal configuration failures.
- Preserve compact attempt history, provider status, and sanitized diagnostics.
- Keep valid ranking and CV outputs usable without fabricating accepted artifacts.
- Reduce duplicate compatibility probes without serializing concurrent work.

**Non-Goals:**

- No new provider, dependency, circuit breaker, or global retry service.
- No unbounded retries, strict metadata gates, automatic repair loops, or raw prompt/response persistence.
- No weakening of content validation, grounding, PDF acceptance, score validity, or submission clearance.

## Decisions

1. **One typed failure contract.** Extend the existing runtime failure data with independent retryability and scope values. Adapters classify known transient statuses, including overload status `529`; response decoding, parsing, and response-derived validation failures are retryable, while credentials, routing, configuration, and programming failures remain non-retryable.

2. **Single retry owner per stage.** Ranking and CV generation use the shared runtime budget. Enrichment keeps its existing outer per-item loop and invokes the runtime once per outer attempt. Do not enable the shared budget inside enrichment unless the outer loop is removed in the same change.

3. **Scope before orchestration.** Stage handlers map item-scoped terminal failures to fallback or failed-item records and continue peers. Shared credential, routing, and configuration failures remain stage-fatal. This prevents one invalid request from cancelling unrelated jobs without hiding systemic failures.

4. **Response-content boundary.** Retry only failures another provider response could plausibly resolve. Local normalization, rendering, configuration, and programming errors are terminal for the current item and carry runtime evidence when available.

5. **Bounded diagnostics.** Keep a small ordered attempt summary with attempt number, failure code, stage, retryability, scope, and HTTP status when available. Sanitize and bound provider messages. Do not store prompts, raw responses, or arbitrary exception payloads.

6. **Endpoint and transport handling.** Cache compatibility endpoint selection for the logical operation, report logical attempts separately from actual HTTP requests, and pace each actual request through the existing mechanism. Retire shared transports only when demonstrably unusable or after active users release them; do not add a global lock.

7. **Observation isolation.** Diagnostic callbacks cannot convert a successful item into a retryable provider failure unless persistence is an explicit required contract. Callback failures become bounded diagnostic events.

8. **Native route bootstrap.** During packaged local migration, use canonical control-plane providers and task routes only when the local overlay has no provider or route state. Materialize only routed providers and model references, resolve credentials from existing local state before the approved environment key, and roll back environment-materialized credentials on failure.

## Risks / Trade-offs

- **More typed states** -> centralize classification and cover each state with deterministic tests.
- **Retained attempt summaries** -> cap count and message size; store metadata, not model content.
- **Deferred transport retirement** -> stale connections may live longer; retire only proven-bad clients and verify concurrent behavior.
- **Stage-specific ownership** -> keep ownership documented and test that enrichment does not multiply runtime and outer retries.

## Migration Plan

Add classifications and fields with backward-compatible defaults. Update stage projections to consume them, then run focused unit tests and a mixed-outcome integration test. Existing records without new fields remain readable with conservative non-retryable defaults; no data migration is required.
