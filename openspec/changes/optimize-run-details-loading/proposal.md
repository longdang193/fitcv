# Proposal

## Why

Run Details repeatedly reconstructs persisted run and event data, performs event pagination after loading the full history, and verifies CV blobs during ordinary job listing. This avoidable work increases page latency and database pressure; the review confirms these source-level costs, while the exact contribution to intermittent browser `Failed to fetch` errors remains unmeasured.

## What Changes

- Make run summary, existence, event and job-list reads use narrow read-only queries and projections where possible.
- Paginate persisted Console events in SQLite using the existing cursor ordering and index, while preserving journal recovery, integrity reporting and event durability.
- Add recent-first Console loading and older-page navigation without changing the existing forward-only cursor contract; keep active-run polling able to discover late journal replays and concurrent arrivals.
- Reuse already-loaded run metadata, avoid redundant detail reads and queue-provider reconciliation during ordinary detail GETs, and keep historical/mixed-outcome counters correct.
- Keep orphaned-run repair reachable through a bounded, explicit reconciliation trigger while ordinary detail reads remain independent of queue-provider availability.
- Avoid loading full CV artifact bytes and draft inventories for job-table rows; define availability hints for accepted versus latest versions, historical data and draft-only ZIPs, while retaining authoritative download verification.
- Provide complete CV outcome counts without draining all job pages, preserve counter evidence precedence and mismatch diagnostics, and refresh job data when results change even if counts do not.
- Reduce unnecessary active polling and terminal event draining while retaining final, paused and user-triggered refreshes.
- Preserve loaded frontend data after same-query background failures, distinguish initial load errors from empty results, and provide retry behavior.
- Measure representative existing endpoints before and after the implementation where local persisted runs and runtime access permit; report missing runtime evidence rather than treating source inspection as a measurement.

## Capabilities

### New Capabilities

- `run-details`: Run summary, Console, jobs and CV outcome views load persisted run information efficiently while preserving pagination, integrity, history and refresh behavior.

### Modified Capabilities

None.

## Impact

- Backend: `src/fitcv_cp/app.py`, `src/fitcv_cp/sqlite_store.py`, and existing event recovery and run reconciliation boundaries.
- Frontend: `frontend/src/features/run-detail/run-detail-page.tsx` and its existing API/types/tests.
- Tests: focused SQLite/API and Run Details UI coverage for cursor semantics, mixed outcomes, artifact integrity, polling and request failures.
- No new services, database framework, cache, migration system or monitoring subsystem.
