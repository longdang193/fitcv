# Spec Delta

## ADDED Requirements

### Requirement: Active stages reflect in-flight work
The system SHALL persist an active stage as running when a valid start or progress event identifies that stage for a non-terminal run.

#### Scenario: Enrichment reports active work
- **WHEN** an active run records an enrichment work-start or work-progress heartbeat
- **THEN** the enrichment stage is running until its terminal stage transition is persisted

#### Scenario: CV generation starts after ranking
- **WHEN** an active run records a CV-generation start event
- **THEN** the CV-generation stage is running until its terminal stage transition is persisted

#### Scenario: A late start event follows a terminal transition
- **WHEN** a terminal stage transition is already persisted before a duplicate or delayed start event arrives
- **THEN** the terminal stage status and completion timestamp remain unchanged

#### Scenario: An equal event is delivered again
- **WHEN** an already-persisted start or progress event is delivered again with the same fingerprint
- **THEN** event persistence remains idempotent
- **AND** replaying the event does not reapply its stage-state transition
