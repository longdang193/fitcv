# Spec Delta

## ADDED Requirements

### Requirement: Sparse stage snapshots process only changed job-stage records
The system SHALL prepare and persist explicit sparse snapshot updates in work proportional to the changed job-stage records, while preserving atomic lifecycle updates and an explicit full-snapshot path for compatibility or repair.

#### Scenario: A small subset of a large run changes
- **WHEN** a stage snapshot identifies changed records for only a subset of a large run
- **THEN** preparation, existing-row comparison, and aggregate updates do not materialize or rewrite unchanged job-stage records

#### Scenario: Snapshot preparation races with a newer revision
- **WHEN** the run revision changes after sparse snapshot preparation and before commit
- **THEN** the stale update is rejected or recomputed, and no partial snapshot/checkpoint transition becomes visible

#### Scenario: Compatibility repair requires complete state
- **WHEN** persisted state is missing, inconsistent, or supplied through the legacy full-summary contract
- **THEN** the system uses the explicit full-snapshot or reconciliation path and commits it atomically with related lifecycle state
