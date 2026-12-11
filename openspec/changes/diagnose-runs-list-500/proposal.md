# Proposal

## Why

The Runs page has reported intermittent HTTP 500 failures, but the reviewed request reproduced successfully and neither captured review could establish the incident's historical cause. The next occurrence needs enough safe, request-level evidence to distinguish a backend projection/reconciliation exception from a proxy or transport failure, while avoiding speculative broad catches or unrelated performance changes.

## What Changes

- Add minimal, sanitized diagnostics for failed Runs-list requests, distinguishing HTTP, malformed-response, and transport failures and retaining request method, route path, occurrence time, and available status/error code.
- Preserve existing structured handling for SQLite failures and the existing explicit retry behavior.
- Correct demonstrated persisted-value projection and reconciliation failures narrowly; do not hide invalid data, fabricate run state, or catch unrelated exceptions broadly. This does not establish the historical screenshot's cause.
- Keep the Runs polling cadence, SQLite timeout/retry policy, and execution architecture unchanged unless measurements or the captured failure directly justify a targeted adjustment.

## Capabilities

### New Capabilities

- `run-list-diagnostics`: Safe, actionable diagnostics for Runs-list HTTP and transport failures.

### Modified Capabilities

None. There are no synced base specs in `openspec/specs/`; existing run-management deltas remain in their originating change.

## Impact

Likely areas are `frontend/src/features/runs/runs-list.tsx`, `frontend/src/features/runs/api.ts`, `frontend/src/lib/api-client.ts`, the `/runs` handler in `src/fitcv_cp/app.py`, and its projection in `src/fitcv_cp/sqlite_store.py`. Exact code changes depend on capturing the failure layer. Do not log response bodies, candidate facts, or job content. The source material is a read-only review of commit `5e3103853ad5414ed02ee5ae0091fbde8052b9dd`; model output is diagnostic input, not verified incident attribution.
