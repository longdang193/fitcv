# Spec Delta

## Purpose

Defines reliable direct progression from authoritative Ranking output into CV Generation, with grounded content and consistent manual-generation outcomes.

## ADDED Requirements

### Requirement: Final ranked jobs flow directly to CV Generation
Final authoritative ranked jobs SHALL proceed directly to the existing CV Generation stage without a separate CV Analysis stage or a second fit/readiness admission gate. Essential identity, provenance, usable-input, and factual-grounding failures SHALL remain visible as per-job outcomes.

#### Scenario: Normal Ranking completes
- **WHEN** Ranking produces a final authoritative order for valid run-jobs
- **THEN** those run-jobs enter CV Generation in that order, with no CV Analysis stage record or checkpoint required or created.

#### Scenario: Optional fit or evidence context is incomplete
- **WHEN** a final ranked job has a weak-fit label, qualification gap, or missing optional research/evidence
- **THEN** the job remains in CV Generation and the gap is handled truthfully without a second suitability decision.

#### Scenario: No attributable candidate fact can support a CV claim
- **WHEN** a ranked job has valid identity but no attributable candidate fact suitable for any CV claim
- **THEN** CV Generation records a visible item-level insufficient-evidence outcome, emits no unsupported claim, and leaves ranking and unrelated jobs unchanged.

#### Scenario: Essential handoff validation fails
- **WHEN** run/job/profile identity, required source inputs, or attributable evidence provenance is invalid
- **THEN** the affected job receives an actionable item-level failure and independently valid ranked jobs continue.

### Requirement: Manual selection uses an immutable authoritative rank snapshot
Outside-Final-Top-N CV Generation SHALL use a persisted authoritative `final_rank` and the effective `final_top_n` snapshot from the run. The accepted action SHALL carry both values immutably through the worker and SHALL preserve baseline rank, final rank, score, and AI order.

#### Scenario: Final rank controls eligibility when ranks differ
- **WHEN** `baseline_rank` and `final_rank` fall on opposite sides of Final Top N
- **THEN** API and worker eligibility follows `final_rank` consistently and retains both original values in the action and audit record.

#### Scenario: Cutoff boundary is consistent
- **WHEN** `final_rank` equals configured Final Top N or is greater than it
- **THEN** equality is treated as inside Final Top N and only a greater rank is eligible for outside-cutoff manual selection.

#### Scenario: Missing final rank is unavailable
- **WHEN** a new manual selection request has no valid authoritative `final_rank`
- **THEN** the endpoint returns an explicit rank-unavailable outcome, creates no CV reservation, and does not substitute `baseline_rank` or recompute rank.

#### Scenario: Configuration changes after acceptance
- **WHEN** Final Top N changes after a manual action is accepted
- **THEN** the worker validates against the accepted rank/cutoff snapshot and does not recompute eligibility from the new configuration.

#### Scenario: Manual selection does not rerank
- **WHEN** a user selects an eligible identified job outside Final Top N
- **THEN** the saved AI order and score remain unchanged and the generated CV records the manual selection and reason.

### Requirement: Manual handoff supports canonical profile revision fallback
Manual handoff reconstruction SHALL resolve candidate profile revision using the same canonical revision and stable checksum fallback as normal Ranking-to-CV Generation handoff construction.

#### Scenario: Profile omits explicit revision
- **WHEN** a run has valid candidate evidence but the profile has no explicit revision field
- **THEN** manual handoff uses the same stable revision fallback as normal CV Generation and does not fail solely because the explicit field is absent.

### Requirement: Manual generation has durable monotonic attempt identity
Each accepted manual generation attempt SHALL have one durable idempotency/action and CV-version identity before queue submission, and every queue message and worker transition SHALL carry that identity. Attempt states SHALL move monotonically and terminal state SHALL NOT be overwritten by a later queued or pending write.

#### Scenario: Queue acceptance and API persistence race
- **WHEN** the worker starts or reaches a terminal state before the API persists its queued response
- **THEN** later API writes cannot regress that same attempt to queued or pending, and its durable action/version identity remains unchanged.

#### Scenario: Queue submission outcome is uncertain
- **WHEN** the queue may have accepted the attempt but the API cannot confirm acceptance or persist its queued result
- **THEN** the attempt remains explicitly unresolved for reconciliation using the same identity and a new generation attempt is not authorized until duplicate execution is ruled out.

#### Scenario: Confirmed queue failure is terminal and retryable
- **WHEN** enqueue failure is confirmed and the attempt reaches terminal failure
- **THEN** CV version and generation outcome report that failure, and a new attempt may be made with a new idempotency key.

### Requirement: Lifecycle persistence failure is distinct from artifact failure
The system SHALL distinguish CV artifact persistence failure from persistence failure of the action, attempt, or generation outcome. It SHALL NOT claim a lifecycle transition was durably recorded when that write failed and SHALL reconcile the same attempt identity when persistence recovers.

#### Scenario: Terminal lifecycle write fails
- **WHEN** generation reaches a terminal result but the attempt or outcome record cannot be persisted
- **THEN** the system retains the last known durable state, exposes lifecycle status as unresolved when available, and reconciles the terminal result against the same attempt identity after persistence recovers.

#### Scenario: CV artifact persistence fails
- **WHEN** Markdown or PDF artifact persistence fails but lifecycle records remain writable
- **THEN** the artifact failure is recorded as a CV Generation outcome without misclassifying the attempt-record store as failed.

### Requirement: Idempotent replay and retry use the same attempt identity
The manual CV-generation endpoint SHALL resolve a matching idempotent replay before mutable availability checks and SHALL prevent an uncertain or active attempt from creating duplicate generation work.

#### Scenario: Accepted request is retried after response loss
- **WHEN** a client retries the same request with the same idempotency key after acceptance
- **THEN** the endpoint returns or reconciles the original attempt without creating another CV version.

#### Scenario: Key is reused for different selection
- **WHEN** a client reuses an idempotency key for a different run, job, or reason
- **THEN** the endpoint reports an idempotency conflict and creates no new attempt.

#### Scenario: Attempt outcome is unresolved
- **WHEN** queue acceptance or lifecycle persistence remains uncertain for an existing attempt
- **THEN** a different idempotency key cannot create duplicate work until reconciliation establishes the original attempt's state.

### Requirement: User-visible stage and worker outcomes match durable results
Ranking and CV Generation projections SHALL report actual scoring and generation outcomes; success events SHALL be emitted only for successful CV Generation attempts.

#### Scenario: Ranking score is unavailable
- **WHEN** a job has `ranking_unavailable`, `shortlisted_not_scored`, or another non-valid score state
- **THEN** Ranking is shown as unavailable or failed with its reason, not as passed.

#### Scenario: CV Generation fails
- **WHEN** a manual generation attempt ends in validation, generation, artifact-persistence, or lifecycle-persistence failure
- **THEN** the worker event and user-visible outcome reflect failure or unresolved persistence and do not report success.

#### Scenario: CV Generation succeeds
- **WHEN** a CV Generation attempt completes successfully and its terminal lifecycle result is durably recorded
- **THEN** the worker and user-visible projection report success for that same attempt and CV version.
