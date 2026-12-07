# Spec Delta

## Purpose

Run Details presents persisted run status, Console history, job outcomes and CV availability without unnecessary work or loss of correctness. Its read and refresh behavior remains reliable for active, completed and historical runs.

## ADDED Requirements

### Requirement: Run summaries preserve persisted state during reads
The system SHALL return run identity, status, stage progress and accurate outcome counts without changing run state or requiring an external queue provider to be available.

#### Scenario: Read an active or completed run
- **WHEN** a client requests Run Details for an existing run
- **THEN** the response reflects persisted run and stage state, including correct mixed outcomes

#### Scenario: Queue provider is unavailable
- **WHEN** a client reads a run while its queue provider cannot be reached
- **THEN** the system returns the available persisted run details without blocking the read on orphan reconciliation

### Requirement: Console history uses stable bounded pagination
The system SHALL return Console events in the established `(recorded_at, event_id)` order and honor the existing cursor and page limit without loading the complete persisted event history for each page.

#### Scenario: Read a page from a large event history
- **WHEN** a client requests a bounded event page with or without a valid cursor
- **THEN** only the requested page and any data needed to determine whether another page exists are retrieved from persisted events

#### Scenario: Reject an invalid or mismatched cursor
- **WHEN** a client supplies a malformed cursor or one belonging to another process
- **THEN** the request fails with the existing validation behavior and does not skip or reorder events

#### Scenario: Pending journal events exist
- **WHEN** a client reads Console history while journal events await recovery
- **THEN** event durability and integrity diagnostics are preserved without making ordinary pagination silently discard pending events

### Requirement: Job listings expose complete-population outcomes and lightweight CV availability
The system SHALL provide accurate filtered job pages and complete-population CV outcome totals without requiring clients to retrieve every job row, and ordinary listings SHALL expose availability without loading full CV artifact content.

#### Scenario: List jobs for a run with mixed CV outcomes
- **WHEN** a client requests a job page for a run containing generated, PDF-failed, review-required or failed CV outcomes
- **THEN** the page and aggregate totals use the established outcome and filtering semantics for the full run

#### Scenario: List jobs that have CV artifacts
- **WHEN** a job page includes jobs with persisted CV versions
- **THEN** the response reports their current artifact availability without reading full Markdown or PDF contents for listing purposes

#### Scenario: Download a CV artifact
- **WHEN** a client requests an available Markdown, PDF or ZIP artifact
- **THEN** the download boundary performs authoritative integrity and availability checks before returning the artifact

### Requirement: Run Details refreshes only data needed for current run activity
The system SHALL refresh active run status and newly available Console events while avoiding continuous polling of settled runs and unnecessary full-history event retrieval.

#### Scenario: Active run polling
- **WHEN** a Run Details view is open for an active run
- **THEN** status and progress remain current, new events can be retrieved incrementally, and job data is refreshed when relevant run results change

#### Scenario: Open a settled run
- **WHEN** a user opens a completed, failed or cancelled run
- **THEN** the view loads its recent Console history and settled job state without continuous polling or eagerly draining all historical event pages

#### Scenario: User requests older Console history
- **WHEN** a user requests older events from the Console
- **THEN** the view retrieves earlier pages using the same stable cursor contract

### Requirement: Transient refresh failures do not erase valid Run Details data
The system SHALL distinguish initial loading failures from successful empty results and preserve displayed data when a background refresh of the same query fails.

#### Scenario: Initial request fails
- **WHEN** the initial Run Details, Console or jobs request fails before data is available
- **THEN** the view displays an actionable error and allows the user to retry

#### Scenario: Same-query background refresh fails
- **WHEN** a background refresh fails after valid data for the same query has loaded
- **THEN** the view retains that data and indicates the refresh failure

#### Scenario: Query identity changes and request fails
- **WHEN** a request for changed filters or pagination fails
- **THEN** the view does not present prior-query rows as if they match the new query
