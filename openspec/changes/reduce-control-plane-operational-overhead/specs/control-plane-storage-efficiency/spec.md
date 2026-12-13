# Spec Delta

## Purpose

Keeps FitCV control-plane storage responsive and predictable as persisted runs, jobs, stage results, and artifacts grow, while preserving lifecycle and historical-data behavior.

## ADDED Requirements

### Requirement: Routine database operations do not perform schema migrations
The system SHALL perform schema creation, migration, seed, and backfill work through an explicit initialization or migration boundary, and SHALL reject incompatible databases before normal processing.

#### Scenario: Write to an initialized compatible database
- **WHEN** a routine run, job, stage, or event operation uses a compatible initialized database
- **THEN** it does not execute schema DDL, migration, seed, or backfill work

#### Scenario: Start with an older supported database
- **WHEN** database initialization encounters a supported older schema version
- **THEN** it applies the required migration before the database accepts routine operations

#### Scenario: Start with an incompatible database
- **WHEN** initialization encounters an unsupported or invalid schema
- **THEN** it reports a clear compatibility failure and does not continue normal processing

### Requirement: Run-job pages bound selection and hydration work
The system SHALL apply job filters, ordering, and page boundaries using persisted query data where semantics allow, and SHALL avoid materializing full job, stage-result, or CV artifact payloads for rows outside the requested page.

#### Scenario: Request a filtered page from a large run
- **WHEN** a client requests a bounded run-job page with search, stage, result, title, or sort filters
- **THEN** the system returns the matching ordered page and correct total metadata without loading and decoding the full job and stage-result payload for every row before applying the page boundary

#### Scenario: Request complete-population outcome totals
- **WHEN** a client requests a page together with full-run outcome totals
- **THEN** the system computes totals over the complete matching population without hydrating every job's detailed payload

#### Scenario: A page contains jobs with CV artifacts
- **WHEN** the requested page includes jobs with persisted CV versions
- **THEN** listing reads only the metadata needed for advisory availability and does not load PDF content blobs or hash PDF bytes

#### Scenario: Poll a growing run while results are being written
- **WHEN** a client repeatedly requests a small page from a large active run
- **THEN** selection and hydration avoid work proportional to decoding every job's detailed payload, while returned ordering, filters, totals, and current persisted results remain correct

### Requirement: Console event reads bound routine polling work
The system SHALL return the requested event page and necessary scalar metadata without materializing unrelated event deliveries or every integrity-conflict record on each poll.

#### Scenario: Poll the latest Console page
- **WHEN** a client requests an incremental event page while the run has a large event history
- **THEN** the system returns the correct bounded page and accurate event and conflict counts without loading the complete delivery collection or all conflict payloads

#### Scenario: Preserve event history and recovery visibility
- **WHEN** a client requests recent, older, or incremental events while journal recovery is pending
- **THEN** the existing cursor ordering, event completeness, integrity diagnostics, and pending-recovery visibility remain available without replaying or parsing the full persisted event history for the page response

### Requirement: Concurrent journal disappearance does not fail Console reads
The system SHALL tolerate journal and conflict files that are removed by concurrent recovery while a read or recovery operation is enumerating or opening them.

#### Scenario: Recovery removes a file after enumeration
- **WHEN** a journal or conflict file disappears before the current read or recovery operation can read or stat it
- **THEN** the operation treats that file as concurrently resolved and does not return HTTP 500 solely because it disappeared

#### Scenario: A journal file is malformed
- **WHEN** a journal or conflict file remains present but cannot be parsed
- **THEN** the system preserves an actionable integrity diagnostic for that malformed file

### Requirement: Run summaries avoid unrelated compatibility payloads
The system SHALL provide operational run lists and active-run checks from the fields needed for those operations without decoding full compatibility snapshots or artifact payloads.

#### Scenario: List runs for an operational view
- **WHEN** a client requests a bounded run list
- **THEN** the system returns required summary fields without decoding full run compatibility or artifact payloads

#### Scenario: Check for active runs
- **WHEN** admission or recovery logic asks whether eligible active runs exist
- **THEN** the system can answer from bounded status or existence data without materializing full run objects

#### Scenario: Request a run detail
- **WHEN** a client requests full historical run detail
- **THEN** the system continues to expose compatibility-backed data and artifacts required by existing readers

### Requirement: Run lifecycle updates write only the state that changed
The system SHALL persist lifecycle, progress, and checkpoint transitions without rewriting unrelated immutable artifacts, and SHALL expose each logical transition as one consistent persisted state change.

#### Scenario: Update progress or status
- **WHEN** a worker changes only run status, progress, or checkpoint state
- **THEN** persistence updates the affected state without serializing and rewriting unrelated run artifacts

#### Scenario: Persist a stage boundary
- **WHEN** a stage result and its checkpoint are committed
- **THEN** readers observe a consistent transition and retries or resume do not duplicate or lose stage results

#### Scenario: Reconcile a replayed stage result
- **WHEN** the same stage result is persisted again after retry or recovery
- **THEN** the persisted state remains idempotent and preserves the established run lifecycle contract
