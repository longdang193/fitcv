# Tasks

## 1. Baseline and boundary mapping

- [ ] 1.1 Trace event append, journal delivery/recovery, run reconciliation and settlement paths; record the existing safe recovery boundaries and verify the trace against focused storage tests or direct boundary probes.
- [ ] 1.2 Measure detail, event-page and jobs-page latency/response size for the same available small, large and active persisted runs before changes; save command output and mark unavailable runtime cases explicitly.

## 2. Bound run summary and Console reads

- [ ] 2.1 Replace the event route's full-detail existence check with the existing lightweight run existence query, use a read-only connection for ordinary existence/detail reads, and add route/storage regression coverage proving a missing run still returns 404 without detail reconstruction.
- [ ] 2.2 Reuse the loaded run row for derived debug availability, remove redundant run metadata reads, and keep ordinary detail GET independent of queue reconciliation; test active, completed, historical and unavailable-queue responses plus mixed outcome counts.
- [ ] 2.3 Implement database-level event cursor pagination over persisted events using the established timestamp/event identity order and index; test cursor validation, equal timestamps, page boundaries, next-page detection and bounded row retrieval against existing ordering semantics.
- [ ] 2.4 Move schema maintenance and journal replay/persistence out of ordinary event reads to the confirmed existing recovery boundary; add tests proving pending journal events remain recoverable, conflicts remain visible, and read requests do not mutate SQLite or delete journal entries.
- [ ] 2.5 Run focused run-detail and event API/storage tests, including read-only behavior, historical stage compatibility and event durability; record fresh test output before proceeding.

## 3. Bound jobs projection and CV aggregates

- [ ] 3.1 Reuse job-selection inputs during page hydration and apply normalized database filtering, ordering and pagination where compatible; test search, stage/result filters, ranking order, historical fallback and page totals against current behavior.
- [ ] 3.2 Replace per-row CV blob and draft-inventory inspection with persisted lightweight availability metadata while preserving authoritative persistence and download verification; test generated, PDF-failed, review-required and missing/corrupt artifact cases, including MD/PDF/ZIP downloads.
- [ ] 3.3 Return full-population CV outcome totals through the existing jobs response using the established classifier; test totals across mixed outcomes and verify the frontend need not drain all job pages to calculate them.
- [ ] 3.4 Run focused jobs, CV persistence and download tests; verify ordinary listing does not read full Markdown/PDF blobs or scan draft archive contents.

## 4. Reduce frontend refresh work and preserve usable data

- [ ] 4.1 Use backend outcome totals and relevant result changes to avoid draining all CV job pages and refreshing unchanged job data; verify accurate counters for filtered pages and changing active-run outcomes.
- [ ] 4.2 Keep active status polling single-flight, fetch Console events incrementally, stop polling settled runs, and load older Console history on demand; test active polling, terminal settlement and opening historical runs without duplicate/eager drains.
- [ ] 4.3 Preserve same-query results on background failures, show actionable initial-load errors with retry, and prevent stale responses or prior-query rows from replacing the current view; test failure, retry, cancellation and filter/run identity changes.
- [ ] 4.4 Run focused Run Details component/API tests and the supported frontend checks for polling, event pagination, outcome totals, retry, stale responses and retained data.

## 5. Integrated verification

- [ ] 5.1 Compare the detail, event and jobs endpoint timings and response sizes with task 1.2 using the same persisted runs; report measured deltas and unavailable comparisons without treating advisory latency targets as gates.
- [ ] 5.2 Verify browser Network results and corresponding backend diagnostics for any reproducible `Failed to fetch`; distinguish observed transport cause from latency improvements and report if no failure can be reproduced.
- [ ] 5.3 Run OpenSpec validation and the focused backend/frontend test suites; confirm run history, Candidate Profiles, counters, event cursors, downloads and mixed outcomes remain intact.
