# Tasks

## 1. Baseline and boundary mapping

- [x] 1.1 Trace event append, journal delivery/recovery, run reconciliation and settlement paths; specify and verify startup, subsequent-append, settlement and explicit-retry recovery triggers with focused storage tests or direct boundary probes.
- [x] 1.2 Measure detail, event-page and jobs-page latency/response size three times on each usable persisted sample before changes; save command output with lifecycle/size class and mark unavailable classes explicitly.

## 2. Bound run summary and Console reads

- [x] 2.1 Replace the event route's full-detail existence check with the existing lightweight run existence query, use a read-only connection for ordinary existence/detail reads, and add route/storage regression coverage proving a missing run still returns 404 without detail reconstruction.
- [x] 2.2 Reuse the loaded run row for derived debug availability and remove redundant metadata reads; test active, completed, historical, paused and unavailable-queue responses with current evidence precedence and mismatch diagnostics.
- [x] 2.3 Move orphan reconciliation out of ordinary detail GET/polling while retaining the existing run-list path; expose `POST /runs/{run_id}/reconcile` and add a throttled detail-view trigger after orphan eligibility, testing provider failure then recovery while the view remains open and falling back to `created_at` when a running record has no `started_at`.
- [x] 2.4 Move journal replay, commit and deletion out of ordinary event reads; retry idempotently at startup, subsequent same-process append, run settlement and `POST /runs/{run_id}/events/recover`, report pending recovery, retain failed files/diagnostics, and test active quiet runs, restart, duplicate replay and read-only behavior.
- [x] 2.5 Implement indexed SQL pages for recent events, `direction=before` recent/older history and the compatible default version 1 exclusive-after cursor; return `after_cursor` anchored at the newest row on every non-empty page without changing `next_cursor` or `before_cursor` meanings; preserve chronological display order, accurate totals/conflict counts and storage delivery metadata, and test exact tails, equal timestamps, new arrivals and late replay before the cursor.
- [x] 2.6 Run focused run-detail and event API/storage tests, including cursor compatibility, journal visibility/retry, count diagnostics, historical stage compatibility, queue recovery and read-only behavior; record fresh test output before proceeding.

## 3. Bound jobs projection and CV aggregates

- [x] 3.1 Reuse job-selection inputs during page hydration and apply normalized database filtering, ordering and pagination where compatible; test search, stage/result filters, ranking order, historical fallback and page totals against current behavior.
- [x] 3.2 Replace per-row CV blob and draft-inventory inspection with lightweight availability hints; preserve newest accepted-version selection separately from latest status, record draft-only ZIP availability, and retain a bounded compatibility fallback for historical rows without metadata. Test stale/missing/corrupt hints and authoritative MD/PDF/ZIP download checks.
- [x] 3.3 Return full-population CV outcome totals in `meta.cv_outcomes` using the established classifier and merged `cv-analysis` fallback; classify jobs skipped before CV Generation as skipped rather than running; test every outcome category, historical totals, mixed outcomes and independence from visible filters, and verify the frontend need not drain job pages.
- [x] 3.4 Run focused jobs, CV persistence and download tests; verify ordinary listing does not read full Markdown/PDF blobs or scan draft archive contents.

## 4. Reduce frontend refresh work and preserve usable data

- [x] 4.1 Use backend outcome totals and reliable result-change invalidation (or bounded refresh fallback where content can change without counter changes) to avoid draining CV pages; retain final, paused and manual refreshes and test same-count result changes.
- [x] 4.2 Keep active status polling single-flight, seed the existing default after cursor from the latest page's `after_cursor`, load the newest bounded Console page with `direction=before`, fetch older pages with that direction and its cursor, detect late replay by event-total/recovery change, and stop polling settled runs; test active arrivals, exact-limit tails and settled navigation without eager drains.
- [x] 4.3 Preserve same-query results on background failures, show actionable initial-load errors with retry, and prevent stale responses or prior-query rows from replacing the current view; test failure, retry, cancellation and filter/run identity changes.
- [x] 4.4 Run focused Run Details component/API tests and the supported frontend checks for polling, event pagination, outcome totals, retry, stale responses and retained data.

## 5. Integrated verification

- [x] 5.1 Compare the detail, event and jobs endpoint timings and response sizes with task 1.2 using the same persisted runs; report measured deltas and unavailable comparisons without treating advisory latency targets as gates.
- [x] 5.2 Verify browser Network results and corresponding backend diagnostics for reproducible request failures; distinguish the confirmed reconciliation failure (`started_at` absent) from remaining local Windows connection resets and latency improvements.
- [x] 5.3 Run OpenSpec validation and the focused backend/frontend test suites; confirm run history, Candidate Profiles, counters, event cursors, downloads and mixed outcomes remain intact.
