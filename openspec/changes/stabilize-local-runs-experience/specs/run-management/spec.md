# Spec Delta

## Purpose

Run Management lets a user submit and monitor local pipeline runs with clear, truthful feedback. It keeps existing run records accessible and makes transient failures recoverable without adding execution infrastructure.

## ADDED Requirements

### Requirement: Available persisted runs remain readable before onboarding completion
The system SHALL allow run-list and existing-run read requests when their persisted data is available, even if onboarding is incomplete, while preserving existing authorization boundaries.

#### Scenario: Read available runs before onboarding is complete
- **WHEN** a client requests the run list or an existing run's detail, events, or jobs while onboarding is incomplete and the data is available
- **THEN** the API returns its normal successful data response without an onboarding redirect or readiness error

#### Scenario: Run-list storage or reconciliation is unavailable
- **WHEN** a run-list request or its reconciliation step cannot be completed because SQLite storage is unavailable or locked
- **THEN** the API returns a structured, retryable storage error and does not substitute onboarding HTML or a generic server error

#### Scenario: Requested run does not exist
- **WHEN** a client requests a run identifier that does not exist in available storage
- **THEN** the API returns its normal structured not-found response without redirecting to HTML

### Requirement: Onboarding read exemptions are explicitly scoped
While FitCV Local onboarding is incomplete, the system SHALL explicitly allow the existing read endpoints needed to configure scans and review local records; unrelated paths SHALL retain onboarding redirects while readiness is unsatisfied, and other requests SHALL retain their existing onboarding, authorization, and readiness rules.

#### Scenario: Read setup data before onboarding is complete
- **WHEN** a client requests GET data from scans, tracked companies, the company catalog, bookmarks, synonym suggestions or policies, synonym processing runs, or the synonym backup export
- **THEN** the API returns its normal response without redirecting to onboarding

#### Scenario: Request an unrelated path or a guarded write before onboarding completes
- **WHEN** a client requests an unrelated path or submits a write to an onboarding-guarded resource while onboarding is incomplete and local readiness is not satisfied
- **THEN** the unrelated read follows the onboarding redirect and the write is rejected by the existing onboarding guard

### Requirement: Run detail failures leave the page recoverable
The system SHALL handle unavailable, redirected, malformed, or incomplete run-detail responses without crashing or leaving the page in an indefinite loading state.

#### Scenario: Run detail response cannot be used
- **WHEN** loading a run returns a network error, non-JSON response, or missing required fields
- **THEN** the page settles loading, shows an actionable error, and provides an explicit Retry action

#### Scenario: Malformed list or detail payload
- **WHEN** a successful HTTP response contains invalid run-name or status-detail types, malformed nested input sources, or a debug-bundle status that is not a string enum
- **THEN** the API boundary rejects that payload and the page shows its recoverable load error instead of rendering malformed data

#### Scenario: Retry after a transient detail failure
- **WHEN** the user retries and the run API becomes available
- **THEN** the page renders the returned run and clears the stale error state

#### Scenario: Navigate to a different run after a load failure
- **WHEN** the requested run identity changes after a detail load failure
- **THEN** the page does not present the previous run's data as the newly requested run

### Requirement: Secondary run-detail reads fail independently
The system SHALL keep valid run information usable when an events or jobs request fails, and SHALL provide a retry for the affected content.

#### Scenario: Events or jobs fail after run details load
- **WHEN** an events or jobs request fails while the run detail is available
- **THEN** the page remains stable, retains valid data for the same run, identifies the unavailable section, and offers a retry for that section

#### Scenario: Retry secondary run content
- **WHEN** a failed events or jobs request is retried and succeeds
- **THEN** the page updates that section without stale error state or duplicate content

### Requirement: Busy local execution rejects admission without creating a run
Only an accepted local submission SHALL enter the persisted pipeline-run lifecycle; a busy or losing concurrent submission SHALL leave no new run record.

#### Scenario: Submit while another local run is active
- **WHEN** a user submits while the single local executor is busy
- **THEN** the request receives the existing machine-readable busy error, no run record or request-owned staging (including replay predecessor artifacts) is left for the rejected submission, and the active run is not changed by the rejection

#### Scenario: Two submissions compete for an available executor
- **WHEN** two submissions reach local admission while the executor is initially available
- **THEN** at most one is accepted and creates a run record, while any rejected submission creates no run record and does not alter the accepted or active run

#### Scenario: Retry after the active run finishes
- **WHEN** a user submits again after the local executor becomes available
- **THEN** the new submission can enter the normal persisted run lifecycle

### Requirement: Setup readiness rejection prevents run creation
The system SHALL use the existing machine-readable readiness error when local setup prevents a run submission and SHALL NOT create a pipeline run record.

#### Scenario: Setup readiness prevents submission
- **WHEN** Launch Run is blocked because required local setup is incomplete
- **THEN** the API returns the existing structured readiness error without an HTML redirect or a new pipeline run record

#### Scenario: UI handles structured API errors
- **WHEN** a run submission receives a busy or readiness error
- **THEN** the UI selects its message and action using the existing machine-readable error code/status rather than matching human-readable text

### Requirement: Uncertain run submissions require user reconciliation
The system SHALL settle uncertain launch requests without automatic resubmission and direct the user to inspect Runs before deciding to retry.

#### Scenario: Submission response leaves acceptance uncertain
- **WHEN** the client loses the response after a launch request may have reached the server
- **THEN** the UI settles its pending state, explains that acceptance could not be confirmed, directs the user to check Runs before any deliberate retry, and does not automatically resubmit

#### Scenario: Check Runs after an uncertain launch
- **WHEN** the user chooses Check Runs, including while already on the default Runs route with no active rows
- **THEN** the dialog closes and the current Runs query is explicitly refreshed so an accepted submission can appear without relying on route navigation or active-run polling

### Requirement: Run submission explains its effect and progress
The system SHALL explain the selected inputs and single-slot admission behavior and provide visible feedback while a launch request is pending.

#### Scenario: Review the run submission form
- **WHEN** a user opens New Run
- **THEN** the form explains that Launch Run submits the selected candidate profile and chosen job inputs for local processing, may take time, and accepts only one run at a time; a launch while another run is active is rejected rather than queued and can be retried after that run finishes

#### Scenario: Submit a run
- **WHEN** a user launches a valid run
- **THEN** the UI indicates submission progress, prevents duplicate activation while that request is pending, prevents Escape or backdrop dismissal from resetting that protection, and navigates to the run only after acceptance is confirmed

#### Scenario: Submission response is still pending
- **WHEN** the user attempts to dismiss New Run while a launch request is in flight
- **THEN** the dialog remains open with submission progress visible until the response settles, so reopening cannot start a second request while acceptance is unresolved

### Requirement: Runs-list response preserves existing semantics
The system SHALL preserve the existing run-list response semantics for bounded page requests.

#### Scenario: Load a paginated Runs page
- **WHEN** the client requests a Runs page with filters and pagination
- **THEN** the response preserves existing filtering, ordering, pagination, status, counts, and required summary metadata for the requested page

#### Scenario: Preserve legacy debug-bundle availability
- **WHEN** a persisted run contains debug evidence under the legacy `stage_artifacts_json` or `settings_used_json` compatibility field
- **THEN** the optimized Runs summary continues to report its debug bundle as available

### Requirement: Runs-list requests remain recoverable
The system SHALL settle failed initial and refresh requests and keep displayed data associated with its exact query and page identity.

#### Scenario: Initial Runs-list request fails
- **WHEN** the initial run-list request fails before data is available
- **THEN** the page settles loading, explains that runs could not be loaded, and offers retry

#### Scenario: Refresh of the current Runs page fails
- **WHEN** a refresh request fails for the same Runs query and page after valid data has loaded
- **THEN** the page keeps the last valid data for that same query, identifies the refresh failure, and offers retry

#### Scenario: Runs query or page changes after a request failure
- **WHEN** the search, filter, date range, or page identity changes after a request failure
- **THEN** the page does not present data from the previous query or page as the result for the new one

### Requirement: Runs-list diagnostics distinguish failure sources
The system SHALL present safe diagnostics for Runs-list failures that distinguish HTTP failures from network failures and unusable success responses without exposing query values.

#### Scenario: The Runs API returns an HTTP failure
- **WHEN** the Runs-list request receives an HTTP 4xx or 5xx API error
- **THEN** the page identifies it as an HTTP error and may show its status and API code with the path and occurrence time

#### Scenario: An HTTP status conflicts with a reserved response code
- **WHEN** an HTTP 4xx or 5xx error uses a code otherwise reserved for malformed successful responses
- **THEN** the page classifies it as an HTTP error and preserves the HTTP status

#### Scenario: The Runs request cannot reach the server
- **WHEN** the Runs-list request fails at the network or proxy boundary
- **THEN** the page identifies a network failure without inventing an HTTP status or API code

#### Scenario: A successful HTTP response is malformed or redirected
- **WHEN** the Runs-list request receives a success status but its response is redirected or cannot be parsed as the expected JSON
- **THEN** the page identifies an unexpected response rather than an HTTP failure and omits the success status from the error classification

#### Scenario: A successful response contains an invalid Runs envelope or row
- **WHEN** the Runs-list response is JSON but its envelope, pagination, or run records fail validation
- **THEN** the page identifies an unexpected response rather than a client failure or HTTP error

#### Scenario: An HTTP error contains a malformed diagnostic code
- **WHEN** an HTTP error includes a non-string or unsafe API code
- **THEN** the page still identifies the HTTP status, omits the unsafe code, and keeps its retry available

### Requirement: Run-list performance changes are evidence-led
The system SHALL preserve the existing run-list implementation unless measurements show avoidable work materially contributes to the observed latency.

#### Scenario: Measurements identify avoidable work
- **WHEN** profiling the existing Runs-list request shows avoidable work materially contributes to latency
- **THEN** any optimization targets only that work, preserves the existing response semantics, and compares the same request before and after

#### Scenario: Measurements do not justify an optimization
- **WHEN** the latency is not reproducible, no avoidable dominant work is identified, or no practical low-complexity optimization is supported
- **THEN** the investigation records its workload, measurements, and remaining uncertainty and stops without speculative changes or an unsupported latency SLO

#### Scenario: Distinguish list latency from browser transport failure
- **WHEN** the local run-list delay and intermittent browser “Failed to fetch” report are investigated
- **THEN** measured latency and transport-failure evidence are reported separately unless evidence establishes a causal link
