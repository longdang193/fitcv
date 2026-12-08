# Spec Delta

## Purpose

Run Details presents persisted run status, Console history, job outcomes and CV availability without unnecessary work or loss of correctness. Its read and refresh behavior remains reliable for active, completed and historical runs.

## ADDED Requirements

### Requirement: Run summaries preserve persisted state during reads
The system SHALL return run identity, status, stage progress and accurate outcome counts without changing run state or requiring an external queue provider to be available. It SHALL preserve existing evidence precedence and mismatch diagnostics for active, paused, settled and historical runs.

#### Scenario: Read an active or completed run
- **WHEN** a client requests Run Details for an existing run
- **THEN** the response reflects persisted run and stage state, including correct mixed outcomes

#### Scenario: Queue provider is unavailable
- **WHEN** a client reads a run while its queue provider cannot be reached
- **THEN** the system returns the available persisted run details without blocking the read on orphan reconciliation

#### Scenario: Complete current-stage evidence is available
- **WHEN** every run job has current-stage evidence or the run is awaiting continuation
- **THEN** outcome counts use the established result classifier and settled counter mismatches remain diagnosable

#### Scenario: Historical evidence is partial
- **WHEN** a historical or active run lacks a current-stage result for one or more jobs
- **THEN** stored progress counters remain the fallback and the response does not imply that partial evidence is a complete recomputation

### Requirement: Orphaned runs remain explicitly reconcilable
The system SHALL keep queue-dependent orphan repair reachable through `POST /runs/{run_id}/reconcile`, separate from ordinary Run Details reads, and unavailable queue state SHALL leave persisted status unchanged.

#### Scenario: Active detail view reaches the existing orphan threshold
- **WHEN** a run remains queued or running beyond its established orphan eligibility while its detail view remains open
- **THEN** a bounded targeted reconciliation can check the queue and update the run if the queue proves it orphaned

#### Scenario: Queue provider is unavailable during reconciliation
- **WHEN** targeted reconciliation cannot reach the queue provider
- **THEN** it preserves persisted run state and allows a later bounded retry

### Requirement: Console history uses stable bounded pagination
The system SHALL return Console events in the established `(recorded_at, event_id)` order and honor bounded page requests without loading the complete persisted event history for each page. The existing forward-only cursor behavior SHALL remain compatible; recent-first and older-page navigation SHALL use explicit direction-aware paging.

#### Scenario: Read a page from a large event history
- **WHEN** a client requests a bounded event page with or without a valid cursor
- **THEN** only the requested page and any data needed to determine whether another page exists are retrieved from persisted events

#### Scenario: Open recent Console history and request older events
- **WHEN** a user opens Console or requests an older page
- **THEN** the view shows the most recent bounded page first, keeps each page in chronological display order, and retrieves strictly earlier events on demand

#### Scenario: Request recent and older pages explicitly
- **WHEN** a client requests `GET /runs/{run_id}/events?direction=before` with no cursor or with the oldest key of the current page
- **THEN** it receives the latest page or the immediately older page respectively, an `after_cursor` anchored at the newest returned event, and a before continuation cursor only when older events remain

#### Scenario: Existing forward cursor client continues
- **WHEN** a client uses the existing version 1 forward cursor
- **THEN** it continues to receive exclusive-after pages in the established ascending order

#### Scenario: Events arrive while pages are being read
- **WHEN** new events are appended or delayed journal events are recovered after a Console view establishes its current position
- **THEN** incremental refresh discovers arrivals using the existing after cursor and the event total, refreshing the recent window when recovery inserts events at equal or earlier timestamps, without duplicating them in the view

#### Scenario: Page ends exactly at the available boundary
- **WHEN** a requested page contains exactly the remaining number of events
- **THEN** continuation metadata correctly indicates that no additional page exists

#### Scenario: Reject an invalid or mismatched cursor
- **WHEN** a client supplies a malformed cursor or one belonging to another process
- **THEN** the request fails with the existing validation behavior and does not skip or reorder events

#### Scenario: Pending journal events exist
- **WHEN** a client reads Console history while journal events await recovery
- **THEN** ordinary reads do not write to SQLite or remove journal files, report pending recovery, and a separate `POST /runs/{run_id}/events/recover` retry can make the events visible in ordered history

#### Scenario: Event totals and integrity metadata are requested
- **WHEN** a client requests an event page
- **THEN** existing total-count and integrity-conflict metadata semantics remain accurate, and storage consumers retain event-delivery metadata compatibility

### Requirement: Job listings expose complete-population outcomes and lightweight CV availability
The system SHALL provide accurate filtered job pages and complete-population CV outcome totals in `meta.cv_outcomes` without requiring clients to retrieve every job row, and ordinary listings SHALL expose availability hints without loading full CV artifact content or scanning draft inventories on every page refresh.

#### Scenario: List jobs for a run with mixed CV outcomes
- **WHEN** a client requests a job page for a run containing generated, PDF-failed, review-required or failed CV outcomes
- **THEN** the page and aggregate totals use the established outcome and filtering semantics for the full run

#### Scenario: List jobs that have CV artifacts
- **WHEN** a job page includes jobs with persisted CV versions
- **THEN** the response reports advisory availability using the established accepted-version precedence separately from latest-generation status, without reading full Markdown or PDF contents for listing purposes

#### Scenario: List historical or draft-only artifacts
- **WHEN** a job has legacy availability data or ZIP content that exists only in workflow draft artifacts
- **THEN** the response preserves the existing visible ZIP/download action semantics through lightweight persisted metadata or a bounded legacy fallback, and labels availability as advisory rather than verified

#### Scenario: Download a CV artifact
- **WHEN** a client requests an available Markdown, PDF or ZIP artifact
- **THEN** the download boundary performs authoritative integrity and availability checks before returning the artifact

#### Scenario: Stored availability is stale
- **WHEN** an availability hint refers to an artifact that is now missing or corrupt
- **THEN** the download response reports the authoritative missing or integrity failure instead of serving invalid content

#### Scenario: Full-population totals include legacy CV stage records
- **WHEN** a run contains historical `cv-analysis` results or uses result filters
- **THEN** `meta.cv_outcomes` reports total, passed, rejected, skipped, accepted, PDF-failed, review-required, failed, analysis-only and running counts using the existing merged-stage fallback, independently of visible page filters

#### Scenario: Count jobs that never reached CV generation
- **GIVEN** a terminal run contains jobs skipped at Ranking or Shortlisting without a CV Generation or historical CV Analysis result
- **WHEN** a client requests a job page
- **THEN** those jobs count as skipped in `meta.cv_outcomes`, not running

### Requirement: Run Details refreshes only data needed for current run activity
The system SHALL refresh active run status and newly available Console events while avoiding continuous polling of settled runs and unnecessary full-history event retrieval. Job refresh decisions SHALL detect relevant result changes even when aggregate counts remain unchanged, and SHALL retain explicit refreshes at final, paused and user-requested boundaries.

#### Scenario: Active run polling
- **WHEN** a Run Details view is open for an active run
- **THEN** status and progress remain current, new events can be retrieved incrementally, and job data is refreshed when relevant run results change even if counts do not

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
