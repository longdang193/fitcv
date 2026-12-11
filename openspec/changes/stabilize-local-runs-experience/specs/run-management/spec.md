# Spec Delta

## Purpose

Run Management lets a user submit and monitor local pipeline runs with clear, truthful feedback. It keeps existing run records accessible and makes transient failures recoverable without adding execution infrastructure.

## ADDED Requirements

### Requirement: Existing runs remain readable before onboarding completion
The system SHALL serve run list and existing-run read APIs with their documented data or a structured API error, independent of onboarding-page redirects.

#### Scenario: Open a persisted run before onboarding is complete
- **WHEN** a client requests the run detail, events, or jobs for an existing run while onboarding is incomplete
- **THEN** the API returns the requested data or a structured JSON error, and never substitutes onboarding HTML

#### Scenario: Open an unknown run
- **WHEN** a client requests a run identifier that does not exist
- **THEN** the API returns its structured not-found response without redirecting to an HTML page

### Requirement: Run detail failures leave the page recoverable
The system SHALL handle unavailable, redirected, malformed, or incomplete run responses without crashing the page or leaving it in an indefinite loading state.

#### Scenario: Run detail response cannot be used
- **WHEN** loading a run returns a network error, non-JSON response, or missing required fields
- **THEN** the page shows an actionable error, settles loading, and offers retry or navigation back to Runs

#### Scenario: Retry after a transient detail failure
- **WHEN** the user retries and the run API becomes available
- **THEN** the page renders the returned run without stale error state

### Requirement: Busy local execution is reported without a false failed run
The system SHALL explain that local execution is occupied when a new run cannot be accepted, preserve the current run's state, and avoid recording the rejected submission as a pipeline failure.

#### Scenario: Submit while another local run is active
- **WHEN** a user submits a run while the single local executor is busy
- **THEN** the submission is rejected with a clear retryable busy response, no new failed pipeline run is recorded for that rejection, and the active run remains unchanged

#### Scenario: Retry after local execution becomes available
- **WHEN** the user submits again after the active local run has finished
- **THEN** the new submission can proceed through the existing run flow

### Requirement: Run submission explains its effect and progress
The system SHALL tell users what the Launch Run action submits and provide visible feedback while the request is being accepted or rejected.

#### Scenario: Review the run submission form
- **WHEN** a user opens New Run
- **THEN** the form explains that Launch Run submits the selected candidate profile and chosen job inputs for local pipeline processing, which may take time and runs one job batch at a time

#### Scenario: Submit a run
- **WHEN** a user launches a valid run
- **THEN** the UI indicates submission progress, prevents accidental duplicate activation while that request is pending, and navigates to the accepted run

### Requirement: Run listing remains responsive and diagnosable
The system SHALL load the requested run-list page without requiring unrelated run-detail, event-history, or job-artifact content, and SHALL settle loading with a retryable error when the list request fails.

#### Scenario: Load a bounded Runs page
- **WHEN** the client requests a page of runs
- **THEN** the response contains the requested page and its available summary metadata without loading unrelated detail content

#### Scenario: Run-list request fails
- **WHEN** the run-list request fails before initial data is available
- **THEN** the page stops loading, explains that runs could not be loaded, and allows the user to retry

#### Scenario: Diagnose slow run-list response
- **WHEN** local run-list latency is being investigated
- **THEN** measurements identify the time-consuming part of the existing request path before optimization is selected, and reported results distinguish measured latency from an unverified transport-failure cause
