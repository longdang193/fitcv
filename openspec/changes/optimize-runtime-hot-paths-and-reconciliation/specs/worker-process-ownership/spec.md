# Spec Delta

## ADDED Requirements

### Requirement: Reconciliation coverage is independent of unrelated history
The system SHALL identify actionable runs and retry-publication state without allowing unrelated terminal-run or event-history volume to hide recoverable active work.

#### Scenario: An older active run is outside a recent terminal-run window
- **WHEN** more recent terminal runs exceed any bounded recent-history page and an older run still has actionable stale-attempt state
- **THEN** reconciliation discovers and evaluates the actionable run using authoritative operational state

#### Scenario: Current retry intent is newer than a legacy event page
- **WHEN** retry-publication intent is stored after more than one page of historical events
- **THEN** reconciliation resolves the current intent without treating a truncated audit-history read as proof that the intent is absent

### Requirement: Retry backoff does not block unrelated reconciliation work
The system SHALL defer a retry until its backoff deadline without synchronously waiting inside a reconciliation pass, so other actionable runs remain eligible for processing.

#### Scenario: One run is within its retry backoff period
- **WHEN** reconciliation encounters a retryable run whose not-before time is in the future
- **THEN** it leaves that run deferred and continues processing other actionable runs

#### Scenario: A deferred retry becomes eligible
- **WHEN** a later reconciliation pass occurs at or after the retry not-before time
- **THEN** the existing ownership, publication, and idempotency checks govern whether the retry proceeds
