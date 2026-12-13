# Spec Delta

## Purpose

Provides bounded reusable network connections for supported LLM stages while preserving provider routing, request limits, timeouts, retries, and concurrent-call safety.

## ADDED Requirements

### Requirement: Supported LLM stages reuse a bounded transport
The system SHALL reuse an appropriately scoped HTTP transport across supported ranking, enrichment, and CV workflow calls instead of creating a new client for every call.

#### Scenario: Make multiple provider calls in one run
- **WHEN** supported LLM stages issue multiple calls during the same run or worker lifetime
- **THEN** calls reuse transport connections within the configured resource bounds

#### Scenario: Use a provider without shared-transport support
- **WHEN** a provider adapter cannot safely use the shared transport
- **THEN** it uses an explicit bounded client lifecycle and preserves its existing provider behavior

### Requirement: Transport cleanup is safe during concurrent requests
The system SHALL NOT close or evict a client while an active request is using it, and SHALL release scoped transport resources after active calls have settled.

#### Scenario: A transport reaches its resource limit during concurrent calls
- **WHEN** a client is eligible for eviction while one or more requests still use it
- **THEN** the active requests remain valid and the client is disposed only after it is safe to do so

#### Scenario: A run or worker scope ends
- **WHEN** all provider calls owned by a run or worker have settled
- **THEN** its transport resources are closed and no new call can acquire that closed scope

### Requirement: Connection reuse preserves provider request semantics
The system SHALL preserve provider routing, authentication, request pacing, concurrency limits, timeouts, retry classification, and response handling when transport connections are reused.

#### Scenario: Reuse transport for a provider request
- **WHEN** an LLM request uses a reused connection
- **THEN** the request follows the same provider routing, credentials boundary, pacing, timeout, retry, and response contracts as before reuse

#### Scenario: Transport failure occurs
- **WHEN** a reused connection fails or becomes unusable
- **THEN** the system classifies and handles the failure through the existing retry and provider error policy without duplicating a dispatched request
