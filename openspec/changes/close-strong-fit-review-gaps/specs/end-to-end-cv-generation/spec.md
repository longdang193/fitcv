# Spec Delta

## Purpose

Defines reliable direct progression from authoritative Ranking output into CV Generation, with grounded content and consistent manual-generation outcomes.

## ADDED Requirements

### Requirement: Final ranked jobs flow directly to CV Generation
Only the configured Final Top N of validly AI-scored jobs SHALL be admitted automatically to the existing CV Generation stage, in canonical AI order. Eligible jobs outside that cutoff SHALL require explicit manual selection. Admission SHALL proceed directly from Ranking without a separate CV Analysis stage or a second fit/readiness gate. Essential identity, provenance, usable-input, and factual-grounding failures SHALL remain visible as per-job outcomes.

#### Scenario: Normal Ranking completes
- **WHEN** Ranking produces a canonical AI order and the run has a configured Final Top N
- **THEN** exactly the validly AI-scored jobs within that cutoff enter CV Generation automatically in AI order, with no CV Analysis stage record or checkpoint required or created.

#### Scenario: Ranked job is outside Final Top N
- **WHEN** a validly scored job is outside the configured Final Top N
- **THEN** it does not enter CV Generation automatically and remains eligible for explicit manual selection under the manual-selection requirement.

#### Scenario: Suitable unscored job is manually recovered
- **WHEN** a job has no valid Ranking score but has authoritative job identity and usable source context, and the user explicitly selects it
- **THEN** the existing manual action may proceed directly to CV Generation, recording score and rank as unavailable and the manual selection reason without creating a score, rank, Ranking result, or automatic-admission record.

#### Scenario: Optional fit or evidence context is incomplete
- **WHEN** a final ranked job has a weak-fit label, qualification gap, or missing optional research/evidence
- **THEN** the job remains in CV Generation and the gap is handled truthfully without a second suitability decision.

#### Scenario: No attributable candidate fact can support a CV claim
- **WHEN** a ranked job has valid identity but no attributable candidate fact suitable for any CV claim
- **THEN** CV Generation records a visible item-level insufficient-evidence outcome, emits no unsupported claim, and leaves ranking and unrelated jobs unchanged.

#### Scenario: Essential handoff validation fails
- **WHEN** run/job/profile identity, required source inputs, or attributable evidence provenance is invalid
- **THEN** the affected job receives an actionable item-level failure and independently valid ranked jobs continue.

### Requirement: Canonical job-specific evidence survives the Ranking-to-CV Generation handoff
The direct handoff SHALL reference existing run, job, JD, and candidate-profile identity; job-specific clause IDs and qualifiers; canonical evidence IDs and attributable facts; support, contradiction, and unresolved assessments; authoritative score/rank; and selection reason. CV Generation SHALL resolve these records independently of the Ranking prompt and SHALL NOT require a new artifact or analysis process.

#### Scenario: Ranking prompt omits canonical evidence
- **WHEN** an evidence item or assessment is omitted from the bounded Ranking prompt
- **THEN** CV Generation can still resolve its canonical evidence and job-specific assessment from the direct handoff records for grounded research.

#### Scenario: Handoff preserves requirement and evidence provenance
- **WHEN** a ranked job proceeds to CV Generation
- **THEN** its canonical job-specific clauses, qualifiers, evidence references, support states, and source-backed facts remain linked to the same run and job identity.

### Requirement: Scored manual selection uses an immutable rank snapshot
For a validly scored job outside Final Top N, manual CV Generation SHALL use the persisted authoritative `final_rank` and effective `final_top_n` from the run. The accepted action SHALL carry this snapshot through worker execution and preserve the original score and order.

#### Scenario: Historical persisted final rank controls eligibility
- **WHEN** a historical run has `baseline_rank` and `final_rank` on opposite sides of Final Top N
- **THEN** API and worker eligibility follows the persisted `final_rank` consistently and retains both original values without rewriting the historical order.

#### Scenario: Cutoff boundary is consistent
- **WHEN** `final_rank` equals configured Final Top N or is greater than it
- **THEN** equality is treated as inside Final Top N and only a greater rank is eligible for outside-cutoff manual selection.

#### Scenario: Scored job with missing final rank is unavailable
- **WHEN** a job has a valid Ranking score but a manual selection request has no valid authoritative `final_rank`
- **THEN** the endpoint returns an explicit rank-unavailable outcome, creates no CV reservation, and does not substitute `baseline_rank` or recompute rank.

#### Scenario: Unscored manual recovery does not invent a rank
- **WHEN** an explicitly selected job has usable authoritative source context but no valid Ranking score or rank
- **THEN** the existing manual action can proceed without cutoff comparison, and the action and CV outcome retain score and rank as unavailable.

#### Scenario: Configuration changes after acceptance
- **WHEN** Final Top N changes after a manual action is accepted
- **THEN** the worker validates against the accepted rank/cutoff snapshot and does not recompute eligibility from the new configuration.

### Requirement: Manual recovery preserves unavailable ranking data
A suitable job with authoritative identity and usable source context MAY be selected explicitly through the existing manual action when no valid Ranking score is available. The system SHALL preserve score and rank as unavailable and SHALL NOT create a synthetic Ranking result or automatic-admission record.

#### Scenario: Unscored manual recovery does not invent a rank
- **WHEN** an explicitly selected job has usable authoritative source context but no valid Ranking score or rank
- **THEN** the existing manual action can proceed without cutoff comparison, and the action and CV outcome retain score and rank as unavailable.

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
- **WHEN** canonical Markdown CV persistence fails but lifecycle records remain writable
- **THEN** the artifact failure is recorded as a CV Generation outcome without misclassifying the attempt-record store as failed.

### Requirement: PDF is optional to Markdown CV validity and job progression
Markdown SHALL remain the canonical CV artifact. PDF rendering, proof, persistence, and retry SHALL be optional artifact operations. A PDF failure SHALL NOT invalidate an otherwise valid persisted Markdown CV, change its successful generation outcome to failure, or block subsequent job progression. Track PDF availability separately and use only existing artifact and retry mechanisms; PDF success is not a progression prerequisite.

#### Scenario: PDF proof fails during retry
- **WHEN** a PDF retry is rejected by proof checks after a valid Markdown CV has been persisted
- **THEN** the Markdown CV remains valid and available, the PDF outcome is reported separately, and job progression continues as if the optional PDF were unavailable.

#### Scenario: PDF rendering or persistence is unavailable
- **WHEN** PDF rendering, proof, or persistence fails while canonical Markdown remains valid
- **THEN** CV Generation remains successful for the Markdown artifact, the PDF may be marked unavailable or retryable, and no new stage, gate, or retry framework is introduced.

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
- **WHEN** a manual generation attempt ends in validation, generation, required canonical Markdown artifact-persistence, or lifecycle-persistence failure
- **THEN** the worker event and user-visible outcome reflect failure or unresolved persistence and do not report success.

#### Scenario: CV Generation succeeds
- **WHEN** a CV Generation attempt completes successfully and its terminal lifecycle result is durably recorded
- **THEN** the worker and user-visible projection report success for that same attempt and CV version.
