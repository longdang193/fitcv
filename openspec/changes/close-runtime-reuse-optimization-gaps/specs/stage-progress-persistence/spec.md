# Spec Delta

## ADDED Requirements

### Requirement: Storage persists explicit sparse stage snapshots by changed job-stage records
The storage layer SHALL prepare and persist explicit sparse snapshot updates in work proportional to the supplied changed job-stage records, while preserving atomic lifecycle updates and an explicit full-snapshot path for compatibility or repair. A caller may use this path only when it has authoritative changed records; ordinary worker progress summaries without those records continue through full-snapshot reconciliation.

#### Scenario: A storage caller supplies a sparse change set
- **WHEN** a stage snapshot supplies authoritative changed records for only a subset of a large run
- **THEN** preparation, existing-row comparison, and aggregate updates do not materialize or rewrite unchanged job-stage records

#### Scenario: A worker summary does not contain authoritative changed records
- **WHEN** a worker progress callback supplies the ordinary stage summary without explicit changed export rows
- **THEN** it uses the full-snapshot reconciliation path, and storage-only sparse benchmarks are not represented as worker-path measurements

#### Scenario: Snapshot preparation races with a newer revision
- **WHEN** the run revision changes after sparse snapshot preparation and before commit
- **THEN** the stale update is rejected or recomputed, and no partial snapshot/checkpoint transition becomes visible

#### Scenario: Compatibility repair requires complete state
- **WHEN** persisted state is missing, inconsistent, or supplied through the legacy full-summary contract
- **THEN** the system uses the explicit full-snapshot or reconciliation path and commits it atomically with related lifecycle state
