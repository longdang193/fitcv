# Proposal

## Why

FitCV Local has two confirmed run-flow failures: existing run-detail API reads can be redirected to onboarding HTML and crash the detail page, and submitting while the single local executor is busy is recorded as a failed run with a generic enqueue error. The Runs list also showed multi-second response times in one local session; the cause of that latency and the separate intermittent browser “Failed to fetch” report have not been isolated.

## What Changes

- Keep run list, detail, event, and job reads usable for persisted runs, and return API-shaped errors instead of onboarding HTML redirects.
- Make run-detail loading resilient to redirects, invalid response bodies, and missing fields, with a visible retryable error instead of a render crash.
- Explain what Launch Run submits and how the single-run local executor behaves; surface busy-executor rejection as a clear retryable state without creating misleading failed-run records.
- Measure and address the demonstrated Runs-list latency in its existing request path; do not set an unsupported latency SLO or attribute the separate “Failed to fetch” observation to an unverified cause.

## Capabilities

### New Capabilities
- `run-management`: User-visible run listing, detail reads, and local run submission behavior.

### Modified Capabilities

None. The repository currently has no synced base specs for these behaviors; completed change deltas remain historical records.

## Impact

Potentially affected areas are FitCV Local onboarding middleware and single-slot executor, run submission and listing APIs, and the Runs and Run Details frontend. Preserve the existing local execution model, run persistence, API error conventions, and retry mechanisms. No additional services, workers, workflow stages, or concurrency layer are proposed.
