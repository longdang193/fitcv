# Spec Delta

## ADDED Requirements

### Requirement: Worker lifecycle transitions are fenced by current ownership and run state
The system SHALL commit worker-originated checkpoints and terminal outcomes only when the owning attempt and expected current run state still match, resolving a concurrent cancellation according to the lifecycle contract.

#### Scenario: Cancellation commits before terminalization
- **WHEN** a cancellation request changes the durable run state before the worker commits its terminal outcome
- **THEN** the worker does not overwrite that request with a stale success transition and resolves the outcome through the documented cancellation policy

#### Scenario: A checkpoint is based on a stale run revision
- **WHEN** another lifecycle mutation advances the run revision after checkpoint preparation
- **THEN** the stale checkpoint transition is rejected or recomputed without overwriting the newer state

### Requirement: Required terminal artifacts and run outcome become durable before ownership is released
The system SHALL make the terminal status and all artifacts required to inspect that outcome durable before releasing the owning attempt or publishing succeeded-scope reusable results.

#### Scenario: A terminal transition succeeds
- **WHEN** a worker finalizes a run with required result, export, settings, or debug artifacts
- **THEN** readers observe those artifacts with the authoritative terminal outcome before attempt ownership is released and eligible reuse is published

#### Scenario: Required terminal persistence fails
- **WHEN** any required artifact cannot be committed with the terminal transition
- **THEN** the run is not exposed as successfully finalized, the attempt is not released as successful, and recovery can safely retry or resolve the outcome

#### Scenario: An optional mirror or diagnostic fails after finalization
- **WHEN** best-effort reporting or mirroring fails after the required outcome is durable
- **THEN** the committed outcome remains authoritative and the optional failure is recorded or retried independently

### Requirement: Retry policy has one durable authority across queue and reconciliation
The system SHALL base retries on durable attempt state, retry classification, and configured limits, and SHALL distinguish a definite submission rejection from an accepted or uncertain queue publication.

#### Scenario: A busy inline executor rejects a stable queue identity
- **WHEN** submission is rejected before execution because the local executor is busy and the same queue identity is retried later
- **THEN** the rejection does not cause the retry to be acknowledged as already scheduled

#### Scenario: An attempt exits with a retryable failure
- **WHEN** an owned attempt records a transient or unknown failure and retry capacity remains
- **THEN** exactly one durable retry authority schedules a retry, while permanent or exhausted failures become terminal

#### Scenario: Queue publication outcome is uncertain
- **WHEN** the system cannot determine whether a retry was accepted by the queue
- **THEN** reconciliation preserves duplicate-execution safety and does not publish a second execution until uncertainty is resolved

### Requirement: Persistence results and post-commit maintenance preserve lifecycle truth
The system SHALL distinguish committed lifecycle persistence from failed or degraded persistence and from optional maintenance performed after commit.

#### Scenario: A required lifecycle write returns a degraded result
- **WHEN** a persistence call reports that a required transition was not durably committed without raising an exception
- **THEN** the worker does not report success, release ownership as successful, or publish dependent reusable results

#### Scenario: Post-commit journal recovery fails
- **WHEN** journal recovery fails after the authoritative lifecycle transaction has committed
- **THEN** the committed outcome remains successful and the journal maintenance failure is independently observable and retryable

#### Scenario: Durable attempt release fails transiently
- **WHEN** an attempt release operation fails before durable release is confirmed
- **THEN** the worker's ownership controller remains eligible to retry release and does not report the attempt as durably released

### Requirement: Deferred ranking reuse has one eligibility and publication contract
The system SHALL return pending ranking reuse data consistently across supported pipeline completion paths and SHALL publish it only after the owning run outcome durably satisfies the reuse eligibility policy.

#### Scenario: A supported pipeline path returns ranking reuse data
- **WHEN** ranking produces reusable data through a full, checkpointed, or ranking-only return path
- **THEN** the execution owner receives pending entries through the same return contract without an early succeeded-scope publication

#### Scenario: The source outcome is incomplete, cancelled, or failed
- **WHEN** pending ranking reuse belongs to a run that is not durably eligible for its publication scope
- **THEN** those entries do not replace previously eligible reusable results
