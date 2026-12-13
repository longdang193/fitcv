# Spec Delta

## ADDED Requirements

### Requirement: Local storage initialization precedes admission and reconciliation
The system SHALL initialize or migrate the control-plane database before Local compatibility checks, run reconciliation, or request admission.

#### Scenario: Local starts with a fresh data directory
- **WHEN** FitCV Local starts with no control-plane database
- **THEN** startup creates and initializes the database before compatibility checks and reconciliation, and continues when initialization succeeds

#### Scenario: Local starts with a supported older database
- **WHEN** FitCV Local starts with a database on a supported older schema
- **THEN** startup completes the supported migration before compatibility checks and reconciliation, preserving existing run and event data

### Requirement: Failed attempt and run transitions are owner-fenced and atomic
The system SHALL make an attempt's failed terminal state and its owning run's terminal state one owner-fenced durable transition, or retain ownership until that transition is durably resolved.

#### Scenario: A worker fails while it still owns the attempt
- **WHEN** the current attempt owner records an unrecoverable run failure
- **THEN** the attempt and run become terminal consistently before reconciliation can treat the attempt as abandoned

#### Scenario: A stale worker reports failure after ownership changes
- **WHEN** a worker no longer owns the current attempt
- **THEN** its failure update cannot overwrite the current run or attempt state

### Requirement: Retry publication is idempotent and preserves newer run state
The system SHALL publish a replacement execution at most once per retry decision, recover enqueue failures, and prevent reconciliation from overwriting state written by the replacement worker.

#### Scenario: Replacement worker starts during retry publication
- **WHEN** a replacement worker starts before the reconciler finishes recording publication metadata
- **THEN** the reconciler preserves the worker's newer active state and does not create another replacement execution

#### Scenario: Queue publication fails
- **WHEN** a retry decision cannot enqueue its replacement execution
- **THEN** the run retains a retryable, diagnosable state from which a later reconciliation can safely publish once
