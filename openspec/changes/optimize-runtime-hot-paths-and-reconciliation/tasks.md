# Tasks

## 1. Establish Representative Hot-Path Baselines

- [x] 1.1 Extend the existing benchmark to measure the production pipeline ranking fingerprint/evidence collector and indexed-reuse mapping on deterministic fresh, resumed, and ranking-only fixtures. Label the component boundary accurately; do not describe it as the worker precollector or end-to-end execution. Tests separately establish that ordinary worker execution uses one preparation path.
- [x] 1.2 Add sparse, mixed, and full snapshot-change cases that call `commit_run_lifecycle_transition`, plus concurrent heartbeat/read activity; verify preparation time, writer wait/hold duration, p50/p95/max, query counts, and materialized rows across representative run sizes.
- [x] 1.3 Document benchmark invocations, workload shape, exact measured boundaries, and limits on interpreting inferred versus measured gains; verify each documented command runs without provider calls.

## 2. Shorten Snapshot Writer-Lock Occupancy

- [x] 2.1 Split pure snapshot normalization/serialization from transaction-bound application and pass prepared data into the lifecycle writer; verify expected-revision conflicts still reject stale prepared state.
- [x] 2.2 Preserve the single atomic commit for snapshot, lifecycle transition, and checkpoint; add or update tests for commit success, replay, injected persistence failure, and revision conflict in the focused SQLite/control-plane tests.
- [x] 2.3 Update `docs/architecture.md` to describe which snapshot work is prepared before the transaction and which checks/writes remain inside it; verify documentation matches tested transaction behavior.

## 3. Consolidate Ordinary Ranking-Reuse Preparation

- [x] 3.1 Remove duplicate speculative worker-side ranking reuse preparation when it duplicates the pipeline's authoritative candidate set; preserve checkpoint and replay compatibility inputs and verify fresh, resumed, and ranking-only outcomes remain equivalent.
- [x] 3.2 Add tests asserting one ordinary candidate preparation/fingerprint path per eligible candidate and bounded indexed lookup behavior for all-hit, mixed, and all-miss workloads; verify identity mismatch still prevents reuse.
- [x] 3.3 Update `docs/pipeline.md` with the authoritative reuse-preparation boundary and compatibility behavior; verify the description agrees with the tests.

## 4. Bound and Defer Reconciliation Work

- [x] 4.1 Query actionable runs and normalized attempt leases directly, and read retry intent/publication/deferred state through attempt-scoped events; retain compatibility recovery. Integration tests exercise an older stale attempt behind 205 terminal runs and verify an attempt's pending retry intent is honored beyond 505 newer audit events.
- [x] 4.2 Replace synchronous retry-backoff waiting with durable per-run not-before eligibility, adding an additive migration only if required; test restart persistence, concurrent unrelated retries, stable job identity, uncertain publication, and ownership fencing.
- [x] 4.3 Update `docs/architecture.md` or `docs/observability.md` with the current-state versus audit-history boundary and deferred-retry behavior; verify examples and diagnostics match the tested state transitions.

## 5. Integrated Verification

- [x] 5.1 Run the affected ranking, snapshot/lifecycle, and reconciler test suites; the combined local run passed 532 tests and the added reconciler history-boundary cases pass 2/2.
- [x] 5.2 Run the same full lifecycle benchmark after the change and record p50/p95/max, rows, SQL work, and lock occupancy. The available prior report covers a standalone writer, so it is not a valid paired lifecycle baseline; report that limitation and make no numeric before/after improvement claim. Verify duplicate ranking preparation removal through call-path tests.
- [x] 5.3 Run strict OpenSpec validation and change verification, then inspect the final diff and Git status to confirm only intended implementation, test, documentation, and OpenSpec artifacts are included.
- [x] 5.4 Obtain a passing full-project suite. Fixed test setup to pin the indexed-reuse cases to their isolated SQLite database, initialize fresh scan/filter/tracker databases through the app startup initializer, and update the review-protocol check to reference the current `docs/rag-impact-review-protocol.md` after the obsolete agent document was removed. Built the frontend using the repository workflow (`npm ci --ignore-scripts`, `npm run build`) and ran `python -m pytest -q -m "not render_acceptance"`: 4,056 passed, 10 skipped, 34 deselected.
