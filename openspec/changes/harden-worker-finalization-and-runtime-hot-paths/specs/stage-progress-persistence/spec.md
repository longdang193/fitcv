# Spec Delta

## MODIFIED Requirements

### Requirement: Stage boundaries persist changed results incrementally
The system SHALL persist producer-owned typed stage deltas only when the producer supplies a complete, explicitly identified changed set. Storage SHALL validate and apply the set atomically, retaining full-snapshot reconciliation as the safe fallback.

#### Scenario: A stage completes for part of a run
- **WHEN** an ordinary stage boundary contains authoritative changes for only a subset of the run's jobs and the producer can prove the complete changed identities
- **THEN** the worker supplies typed changed records and storage persists them with affected aggregates without rewriting unchanged job-stage records

#### Scenario: Screening completes with a producer-owned complete delta
- **WHEN** the rule-filter producer has exact enriched inputs and passed/rejected outputs that form a unique, complete identity partition
- **THEN** ordinary progress supplies a versioned screening delta with explicit run-job identities and storage updates only those screening records and affected aggregates in the lifecycle transaction

#### Scenario: Ordinary progress lacks authoritative changed records
- **WHEN** a worker progress summary does not contain a complete, authoritative changed-record set
- **THEN** it uses the full-snapshot reconciliation path rather than inferring a delta from incomplete data

#### Scenario: A supplied delta has invalid identities or stale projections
- **WHEN** a delta contains a missing, duplicate, cross-run, wrong-stage, or incomplete identity set, or normalized projections are inconsistent
- **THEN** storage rejects the delta and completes the same transition through full-snapshot reconciliation without partially applying the delta

#### Scenario: A full reconciliation is required
- **WHEN** persisted state is missing, inconsistent, or requires compatibility repair
- **THEN** the system can rebuild authoritative state through an explicit full-snapshot or reconciliation path
