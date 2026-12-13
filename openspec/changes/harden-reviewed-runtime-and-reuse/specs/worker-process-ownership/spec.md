# Spec Delta

## ADDED Requirements

### Requirement: Local storage initialization gates startup
The system SHALL initialize supported database schemas before Local compatibility-dependent operations, reconciliation, or request admission, and SHALL reject unsupported schemas or failed migrations before work is admitted.

#### Scenario: Local starts with a fresh data directory
- **WHEN** FitCV Local starts with no control-plane database
- **THEN** startup creates and initializes the database before compatibility checks and reconciliation, and continues when initialization succeeds

#### Scenario: Local starts with a supported older database
- **WHEN** FitCV Local starts with a database on a supported older schema
- **THEN** startup completes the supported migration before compatibility checks and reconciliation, preserving existing run and event data

#### Scenario: Local encounters an unsupported or newer schema
- **WHEN** startup finds a schema version that is not a supported migration source or current version
- **THEN** it rejects startup without applying migrations, recovering journals, reconciling runs, admitting requests, or changing the existing database contents

#### Scenario: A supported migration fails
- **WHEN** a supported migration cannot complete
- **THEN** startup admits no work and leaves the database in a consistent, recoverable state

#### Scenario: Local initialization is invoked at multiple startup boundaries
- **WHEN** the Local wrapper and ASGI lifespan both invoke process initialization for the same database
- **THEN** initialization and global journal recovery remain idempotent and complete before reconciliation or request admission

### Requirement: Failed attempt and run transitions are owner-fenced and recoverable
The system SHALL durably record failure intent and commit failed attempt and run state only for the current attempt owner; reconciliation SHALL complete a recorded failure after its owner exits.

#### Scenario: The current owner records an unrecoverable run failure
- **WHEN** the current attempt owner records a durable failure intent
- **THEN** the attempt and run become terminal consistently before reconciliation can treat the attempt as abandoned

#### Scenario: A stale worker reports failure after ownership changes
- **WHEN** a worker no longer owns the current attempt
- **THEN** its failure update cannot overwrite the current run or attempt state

#### Scenario: Terminalization fails after durable failure intent is recorded
- **WHEN** the owner exits before the recorded failure intent is committed to terminal run and attempt state
- **THEN** reconciliation completes that same failure exactly once and does not enqueue the failed work as an ordinary retry

#### Scenario: The owner exits without a durable failure intent
- **WHEN** reconciliation observes an expired attempt with no durable terminal failure intent
- **THEN** it applies the existing abandoned-attempt policy using current ownership and queue evidence

### Requirement: Retry publication distinguishes rejection from uncertain outcomes
The system SHALL preserve each retry decision durably, avoid duplicate publication, and republish only when the queue outcome establishes that the replacement was not accepted.

#### Scenario: Replacement worker starts during retry publication
- **WHEN** a replacement worker starts before the reconciler finishes recording publication metadata
- **THEN** the reconciler preserves the worker's newer active or terminal state and does not create another retry decision

#### Scenario: Queue definitively rejects a retry publication
- **WHEN** the queue confirms that it did not accept the replacement job
- **THEN** reconciliation may republish the same durable retry decision using its stable attempt identity

#### Scenario: Queue accepts a retry but the caller receives no confirmation
- **WHEN** publication may have succeeded but its outcome is unknown
- **THEN** reconciliation resolves the stable job identity and does not republish while acceptance remains uncertain

#### Scenario: Queue lookup is missing or unavailable after uncertain publication
- **WHEN** queue evidence cannot establish whether an uncertain job was previously accepted
- **THEN** the retry remains diagnosable and is not automatically republished solely because the job appears missing or the queue is unavailable
