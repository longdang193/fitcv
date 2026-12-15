# Spec Delta

## MODIFIED Requirements

### Requirement: Stage boundaries persist changed results incrementally
The system SHALL persist producer-owned typed stage deltas only when the producer supplies a complete, explicitly identified set of changed rows. Each supplied row SHALL match the canonical snapshot projection for its identity, including status, outcome, reason, and evidence. Storage SHALL validate and apply the set atomically, preserve unchanged rows and canonical entries for other stages, and retain full-snapshot reconciliation as the safe fallback.

#### Scenario: A stage completes for part of a run
- **WHEN** an ordinary stage boundary contains authoritative changes for only a subset of the run's jobs and the producer can prove the complete changed identities
- **THEN** the worker supplies typed changed records and storage persists them with affected aggregates without rewriting unchanged job-stage records

#### Scenario: Screening completes with a producer-owned canonical delta
- **WHEN** ordinary progress supplies a versioned screening delta for the complete set of changed exported outcomes whose canonical stage is `rule_filter` or `screening`
- **THEN** storage accepts it only when every supplied identity and persisted field match the corresponding canonical screening projection, updates only those screening records and affected aggregates in the lifecycle transaction, and preserves unchanged screening records and canonical export entries for all other stages

#### Scenario: Ordinary progress lacks authoritative changed records
- **WHEN** a worker progress summary does not contain a complete, authoritative changed-record set
- **THEN** it uses the full-snapshot reconciliation path rather than inferring a delta from incomplete data

#### Scenario: A supplied delta has invalid identities or stale projections
- **WHEN** a delta contains a missing, duplicate, cross-run, wrong-stage, or incomplete identity set, or normalized projections are inconsistent
- **THEN** storage rejects the delta and completes the same transition through full-snapshot reconciliation without partially applying the delta

#### Scenario: A full reconciliation is required
- **WHEN** persisted state is missing, inconsistent, or requires compatibility repair
- **THEN** the system can rebuild authoritative state through an explicit full-snapshot or reconciliation path

#### Scenario: Structured data changes after export projection preparation
- **WHEN** a structured job payload changes after an export projection was prepared outside the writer transaction
- **THEN** the writer detects the changed run revision and recomputes the projection from current structured data inside the transaction rather than applying the stale prepared values
