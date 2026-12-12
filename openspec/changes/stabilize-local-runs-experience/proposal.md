# Proposal

## Why

FitCV Local has confirmed run-flow failures: available persisted-run API reads can be redirected to onboarding HTML and crash Run Details, and a busy local executor can leave a rejected submission recorded as a failed run with a generic error. The Runs list showed multi-second response times in one local session; that latency's cause and the separate intermittent browser “Failed to fetch” cause have not been isolated.

## What Changes

- Keep available persisted-run list, detail, event, and job reads usable before onboarding completion; preserve existing authorization and use structured API errors for actual read failures.
- Permit the explicit read endpoints needed to configure scans before onboarding completes, while keeping unrelated paths redirected and other requests subject to their existing onboarding, authorization, and readiness rules.
- Make detail, event, job, and Runs-list loading failures recoverable, preserving valid data for the current run or query and requiring an explicit retry.
- Show concise Runs-list diagnostics that distinguish HTTP failures, network failures, and malformed or redirected responses without exposing query values.
- Admit at most one local run at a time. Busy or competing rejected submissions must create no run record or orphaned jobs projection; uncertain transport outcomes must not trigger automatic resubmission, and checking Runs refreshes the current list.
- Return retryable structured errors for SQLite failures anywhere in the Runs-list request, validate every run field consumed by list/detail rendering, and preserve legacy debug-bundle availability for both stage-artifact and settings compatibility fields.
- Keep launch ownership until the submission settles, and remove all run-owned staging, including replay predecessor copies, when admission rejects before persistence.
- Explain that a busy launch is rejected rather than queued, and use existing machine-readable API error fields for UI decisions.
- Profile the existing Runs-list path and optimize only when evidence shows avoidable work materially contributes; document the evidence and stop without speculative changes otherwise.
- Keep the cause of the intermittent “Failed to fetch” report explicitly unresolved and separate from measured latency.

## Capabilities

### New Capabilities
- `run-management`: User-visible run listing, detail reads, and local run submission behavior.

### Modified Capabilities

None. The repository currently has no synced base specs for these behaviors; completed change deltas remain historical records.

## Impact

Potentially affected areas are FitCV Local onboarding middleware and single-slot executor, run submission and listing APIs, and the Runs and Run Details frontend. Preserve the existing local execution model, run persistence, API error conventions, and retry mechanisms. Onboarding exemptions remain an explicit set of reads rather than a broad path prefix. No additional services, workers, workflow stages, or concurrency layer are proposed.
