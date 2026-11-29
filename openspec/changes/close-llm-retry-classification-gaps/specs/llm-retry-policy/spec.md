# Spec Delta

## Purpose

Provides predictable, bounded recovery for LLM-backed pipeline work while preserving item progress, typed diagnostics, and strict handling of non-retryable failures.

## ADDED Requirements

### Requirement: Retryable response failures use one bounded policy
The system SHALL retry transient provider, response-decoding, parsing, and response-derived validation failures according to the configured maximum attempts and backoff, and SHALL stop when the bound is exhausted.

#### Scenario: Transient provider failure recovers
- **WHEN** an LLM request receives a classified transient response such as overload, rate limit, timeout, or server failure
- **THEN** the system retries within the configured bound and returns the later valid result when one succeeds

#### Scenario: Malformed response recovers
- **WHEN** a provider returns a response envelope or model payload that is malformed but a later response could be valid
- **THEN** the system classifies the failure as response-derived and retries within the same bounded policy

#### Scenario: Non-retryable failure stops retrying
- **WHEN** a request fails because of invalid credentials, forbidden access, invalid configuration, or a programming error
- **THEN** the system performs no additional LLM request and records the typed failure

### Requirement: Retryability and failure scope are independent
The system SHALL represent whether another request may recover a failure separately from whether the failure is scoped to one item, one stage, or the shared pipeline configuration.

#### Scenario: Item-scoped terminal failure does not cancel peers
- **WHEN** one job request fails with a non-retryable item-specific condition after classification
- **THEN** that job receives a terminal fallback or failure record and unrelated jobs continue processing

#### Scenario: Shared configuration failure stops affected work
- **WHEN** a failure proves that shared credentials, routing, or required configuration is unusable
- **THEN** the affected stage stops without pretending that item-level continuation succeeded, and diagnostics identify the shared scope

### Requirement: Stage outcomes preserve valid work and typed retry decisions
Ranking, enrichment, and CV generation SHALL preserve successful item results, mark unsuccessful item results with their typed retryability, and represent mixed outcomes without fabricating scores, documents, or acceptance.

#### Scenario: Mixed stage results remain usable
- **WHEN** some items succeed and others fail during one stage
- **THEN** the stage records each item outcome, continues downstream with only valid usable results, and preserves a partial status when applicable

#### Scenario: Non-retryable ranking result is not rescheduled
- **WHEN** ranking produces an unscored result caused by a typed non-retryable failure
- **THEN** its retry eligibility is false even though its score status is unscored

#### Scenario: Deterministic CV failure is not retried as an LLM failure
- **WHEN** CV rendering, local normalization, or configuration fails without evidence that another model response could help
- **THEN** the system records the technical failure and does not issue another LLM request for that same deterministic cause

### Requirement: Retry diagnostics remain bounded and auditable
The system SHALL preserve a bounded summary for each logical attempt, including failure stage, stable code, retryability, scope, and available provider status, without persisting prompts, raw responses, or unbounded exception payloads.

#### Scenario: Exhausted retries retain history
- **WHEN** all configured attempts fail
- **THEN** the terminal record includes the bounded attempt summary and final typed failure rather than only a generic message

#### Scenario: Successful retry retains recovery evidence
- **WHEN** a later attempt succeeds after one or more failures
- **THEN** the result records logical attempt count and bounded prior-failure diagnostics while preserving the successful output

### Requirement: Provider fallback does not create unbounded or duplicate retry layers
The system SHALL count logical attempts separately from provider requests, reuse a selected compatibility endpoint within one logical operation, and apply existing request pacing without globally serializing unrelated requests.

#### Scenario: Compatibility fallback is reused
- **WHEN** the preferred provider endpoint is unavailable and a compatible fallback succeeds or becomes selected
- **THEN** later logical attempts use the selected endpoint for that operation and remain within the configured retry bound

#### Scenario: Concurrent work remains independent
- **WHEN** multiple items are processed concurrently and one request times out
- **THEN** the timeout does not close or serialize unrelated active requests, and each item retains its own bounded retry and diagnostic state
