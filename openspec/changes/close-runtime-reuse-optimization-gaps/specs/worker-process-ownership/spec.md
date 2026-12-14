# Spec Delta

## ADDED Requirements

### Requirement: Reconciliation uses operational state before audit history
The system SHALL make ordinary reconciliation decisions from authoritative attempt and publication state and SHALL use targeted compatibility recovery only when normalized state is absent, without depending on a capped audit-history page for current decisions.

#### Scenario: An attempt has normalized operational state
- **WHEN** reconciliation processes an attempt represented in current attempt and publication storage
- **THEN** it determines ownership and retry state without loading broad event history for that run

#### Scenario: A legacy attempt is missing normalized state
- **WHEN** reconciliation encounters a legacy attempt with no authoritative normalized record
- **THEN** it reads only the latest relevant history events for attempts missing normalized state and preserves the existing ownership and uncertainty rules

#### Scenario: Current intent lies beyond the audit page
- **WHEN** a run has more historical events than the console-history page limit and current retry or failure intent is stored in operational state
- **THEN** reconciliation resolves the current intent independently of that page limit

### Requirement: Routine runtime writes do not create or migrate schema
The system SHALL perform schema creation and migration at process initialization or an explicit migration boundary, and SHALL reject incompatible storage before admitting work rather than repairing schema during ordinary writes.

#### Scenario: Reuse persistence runs against initialized storage
- **WHEN** ordinary ranking or CV reuse entries are persisted to a compatible initialized database
- **THEN** the write path performs no schema creation or migration statements

#### Scenario: Storage requires a supported migration
- **WHEN** process initialization opens a supported older schema
- **THEN** the required migration completes before work is admitted and subsequent routine writes use the initialized schema

#### Scenario: Storage schema is unsupported
- **WHEN** initialization detects an unsupported or newer schema
- **THEN** work is rejected before routine writes begin and the runtime does not mutate schema from the write path
