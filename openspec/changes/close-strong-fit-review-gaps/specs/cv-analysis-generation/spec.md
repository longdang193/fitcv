# Spec Delta

## Purpose

Defines reliable CV analysis and generation behavior for ranked and manually selected jobs, including consistent outcomes across API requests, queues, workers, persisted versions, and operator views.

## ADDED Requirements

### Requirement: Manual selection uses the authoritative final rank
Outside-cutoff manual CV eligibility SHALL use the persisted authoritative `final_rank` and configured Final Top N. Manual selection SHALL preserve the original AI score, baseline rank, final rank, and ranking order while recording the selection separately.

#### Scenario: Baseline and final ranks differ
- **WHEN** a validly scored job has a `baseline_rank` inside Final Top N and an authoritative `final_rank` outside it
- **THEN** the API and worker consistently allow the eligible manual selection based on `final_rank` and preserve both original rank values.

#### Scenario: Worker validates the accepted rank snapshot
- **WHEN** the API accepts a manual selection using a persisted final rank and cutoff
- **THEN** the queued action carries that immutable rank/cutoff snapshot and the worker validates the same snapshot without recomputing eligibility from `baseline_rank` or changing the recorded rank.

#### Scenario: Manual selection does not rerank
- **WHEN** a user selects a valid identified job outside configured Final Top N for CV generation
- **THEN** the existing AI ranking order and score remain unchanged and the CV artifacts record the manual selection and reason.

### Requirement: Manual handoff supports canonical profile revision fallback
Manual Stage 7 handoff reconstruction SHALL resolve candidate profile revision using the same canonical revision and checksum fallback as normal Stage 7 handoff construction.

#### Scenario: Profile without explicit revision remains generation-ready
- **WHEN** a run has valid candidate evidence and a profile payload without an explicit revision field
- **THEN** manual handoff construction derives the same stable profile revision used by normal Stage 7 and does not fail solely because the explicit field is absent.

### Requirement: Stage 7 readiness requires attributable candidate evidence
A job SHALL NOT be labeled `ready_for_generation` unless the Stage 7 input contains at least one attributable candidate fact. The system SHALL expose a clear not-ready diagnostic when candidate profile fields do not project to attributable evidence.

#### Scenario: Skills-only profile has no attributable evidence projection
- **WHEN** a profile contains fields but the evidence projection contains no attributable candidate fact
- **THEN** the job is not reported as ready for evidence-grounded generation and the user-visible outcome explains the missing evidence input.

#### Scenario: Academic or project evidence supports readiness
- **WHEN** the projected evidence contains a source-backed academic, independent-project, or professional fact
- **THEN** the job may proceed to generation without requiring professional tenure or an exact technology match unless the JD requires it.

### Requirement: Manual generation reservation has one terminal owner
A CV version reserved for manual generation SHALL remain associated with its worker attempt through validation and execution. Every terminal worker outcome SHALL finalize that reserved version and its Stage 7 outcome, including failures before the generation attempt begins.

#### Scenario: Worker validation fails after API reservation
- **WHEN** the worker cannot load or validate the manual selection's job or ranking handoff after the API has reserved a CV version
- **THEN** the same reserved version and Stage 7 result reach a terminal failure state with an actionable diagnostic and cannot remain pending indefinitely.

#### Scenario: Worker completes or fails generation
- **WHEN** a manual generation worker reaches success or terminal failure
- **THEN** the reserved CV version and corresponding Stage 7 outcome record consistent terminal status and retain the original ranking and manual-selection metadata.

#### Scenario: Worker event matches terminal outcome
- **WHEN** manual generation ends in validation, generation, or persistence failure
- **THEN** the worker emits a failure or neutral completion event carrying that outcome and does not emit a success event for the failed attempt.

### Requirement: Manual generation queue outcomes stay consistent and retryable
The API SHALL persist a Stage 7 outcome consistent with the CV version and idempotent action when queue submission succeeds or fails. A terminal enqueue failure SHALL not permanently block a new authorized attempt.

#### Scenario: Queue submission fails
- **WHEN** manual generation is reserved but enqueueing fails
- **THEN** the CV version, Stage 7 outcome, idempotent action, and operator projection all report terminal enqueue failure, and the failed reservation is eligible for a new attempt under a new idempotency key.

#### Scenario: Queue failure does not remain pending
- **WHEN** queue submission fails after a pending Stage 7 result was written
- **THEN** the API replaces that result with `enqueue_failed` or an equivalent terminal failure before returning, and later availability checks do not treat the failed version as active generation.

#### Scenario: Queue submission succeeds
- **WHEN** the manual generation job is accepted by the queue
- **THEN** the CV version and Stage 7 outcome identify the queued attempt and preserve the manual selection details.

### Requirement: Idempotent replay precedes mutable availability checks
The manual CV-generation endpoint SHALL resolve a matching idempotent replay before rejecting the request because the first accepted request created a pending or completed CV attempt.

#### Scenario: Accepted request is retried after response loss
- **WHEN** a client retries the same manual-generation request with the same idempotency key after the original request was accepted
- **THEN** the endpoint returns the recorded response or recorded failure without creating another version or returning a conflict solely because the original attempt is pending.

#### Scenario: Reused key has a different request
- **WHEN** a client uses an existing idempotency key for a different run, job, or selection reason
- **THEN** the endpoint reports an idempotency conflict and does not create or alter a CV attempt.

### Requirement: Ranking stage projection reports scoring availability truthfully
The user-facing Ranking stage SHALL distinguish successful scored/ranked outcomes from unavailable, unscored, or status-only rows.

#### Scenario: Ranking result is unavailable
- **WHEN** a shortlisted job has `ranking_unavailable`, `shortlisted_not_scored`, or another non-valid score status
- **THEN** the Ranking stage does not display that result as passed and exposes the actual unavailable or failed outcome and reason.

#### Scenario: Valid ranking is successful
- **WHEN** a job has a valid score and authoritative rank
- **THEN** the Ranking stage displays the scored/ranked outcome and retains its final rank.
