# Spec Delta

## ADDED Requirements

### Requirement: Active pipeline work responds to cancellation at safe boundaries
The system SHALL stop admitting cancelled work and SHALL propagate cancellation to active work at safe boundaries so cancellation does not wait unnecessarily for unrelated queued tasks.

#### Scenario: Cancellation arrives while CV work is queued
- **WHEN** a run is cancelled while independent CV jobs are waiting for bounded execution capacity
- **THEN** the scheduler does not start those jobs and preserves deterministic settlement for work already completed

#### Scenario: Cancellation arrives during active CV generation
- **WHEN** cancellation is requested while a generation workflow is performing cancellable steps
- **THEN** the workflow observes cancellation between safe steps, avoids starting later expensive steps, and returns control for lifecycle finalization

### Requirement: Shadow and derived pipeline work reuses unchanged prepared inputs
The system SHALL avoid repeating expensive preparation or persistence for identical inputs within a run while preserving the same candidate set, output ordering, and externally visible results.

#### Scenario: Shadow evaluation overlaps production candidates
- **WHEN** shadow-shortlist evaluation includes jobs already prepared for the production shortlist path
- **THEN** overlapping jobs reuse their prepared embedding data rather than repeating the same embedding and storage work

#### Scenario: Stage-derived suggestions have unchanged inputs
- **WHEN** a later stage boundary observes mapping or synonym inputs identical to the last successfully processed revision
- **THEN** it does not repeat unchanged derivation or synchronization work, while changed inputs remain eligible for processing

### Requirement: Nonessential diagnostics do not block authoritative run settlement
The system SHALL bound historical diagnostic work and SHALL keep optional diagnostics from delaying or reclassifying an otherwise durable pipeline outcome.

#### Scenario: A CV determinism diagnostic examines prior runs
- **WHEN** terminal diagnostics compare CV fingerprints against historical data
- **THEN** the lookup reads only the fields and records needed for that comparison within a defined bound and does not hydrate unrelated run payloads on the required settlement path

#### Scenario: Optional reporting fails after a CV result is persisted
- **WHEN** result reporting or observation fails after a CV artifact and its authoritative outcome have been persisted
- **THEN** the CV result remains settled and the reporting failure does not reclassify it as a generation or persistence failure
