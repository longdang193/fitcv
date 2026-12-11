# Proposal

## Why

The bounded retry runtime now protects several stages, but review of commit `e2fdb5518e7be40851baeb46f9d06b0a994eb17a` found inconsistent failure classification at provider, parser, validator, ranking, enrichment, and CV boundaries. A transient or malformed response can still terminate work too early, while some deterministic or item-scoped failures can trigger retries or cancel unrelated items.

## What Changes

- Define one bounded retry contract that separates response retryability, failure scope, and remaining retry budget.
- Classify transient provider responses, including Anthropic overload responses, and response-derived decoding, parsing, and validation failures without retrying configuration or programming failures.
- Keep retry ownership single per stage: shared runtime for ranking and CV generation; enrichment's existing outer item loop for enrichment.
- Isolate item-scoped terminal failures from batch-fatal configuration and transport failures.
- Make ranking and CV outcomes honor typed retryability instead of inferring it from generic status values.
- Preserve bounded per-attempt diagnostics and distinguish logical attempts from provider HTTP request counts.
- Reuse endpoint selection after compatibility fallback without adding global request serialization or unbounded retries.
- Materialize routed provider, model, credential, and default task references from canonical control-plane configuration when native local state is empty, while preserving typed routing failures.

## Capabilities

### New Capabilities

- `llm-retry-policy`: Consistent bounded retry classification, stage isolation, and diagnostics for LLM-backed pipeline work.

### Modified Capabilities


## Impact

- Affects shared LLM runtime, provider adapters, ranking, enrichment, CV generation, and their focused tests.
- Changes failure and diagnostic envelopes consumed by stage orchestration and persistence, while preserving valid-score, valid-CV, and accepted-artifact behavior.
- Adds no provider dependency, no global network lock, and no new retry layer.
