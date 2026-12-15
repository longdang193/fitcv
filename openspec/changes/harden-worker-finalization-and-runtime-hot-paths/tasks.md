# Tasks

## 1. Confirm Findings and Define Baselines

- [x] 1.1 Trace each reported queue, retry, cancellation, terminalization, release, post-commit, CV-settlement, reuse, and hot-path finding through current production callers; record reproduced, already-fixed, unsupported, or unconfirmed status with current source and regression evidence.
- [x] 1.2 Inventory terminal artifacts required by completion checks and API/UI readers; classify optional diagnostics and mirrors, and verify the inventory against existing artifact-repair and debug/export tests.
- [x] 1.3 Add representative benchmarks and counters for production worker delta activation, control-state polling, export writer-lock occupancy, CV diagnostic hydration, shadow embedding overlap, and repeated suggestion processing; record workload shape and baseline without asserting unpaired gains.

## 2. Make Retry and Lifecycle Outcomes Durable

- [x] 2.1 Make durable attempt state and reconciliation the single retry-policy authority; fix stable-ID resubmission after definite inline admission rejection and verify inline, RQ, restart, exhaustion, and uncertain-publication tests.
- [x] 2.2 Fence checkpoint and terminal commits against current ownership, revision, and cancellation state; atomically persist inventoried required terminal artifacts and verify cancellation-race, stale-revision, crash-window, and replay tests.
- [x] 2.3 Make structured persistence failures prevent dependent success actions, keep transient release failures retryable, and isolate post-commit journal or reporting failures; verify fault-injection tests and update lifecycle/ownership documentation.
- [x] 2.4 Separate persisted CV outcome settlement from reporting and normalize deferred ranking reuse return/publication ownership across supported pipeline paths; verify reporting-failure, eligibility, cancellation, and incomplete-run reuse tests and update pipeline documentation.

## 3. Reduce Verified Repeated Runtime Work

- [x] 3.1 Connect authoritative changed stage records from ordinary worker progress to delta persistence where available, preserve full reconciliation otherwise, and verify production-shaped worker tests plus sparse/full equivalence benchmarks.
- [x] 3.2 Implement only measured hot-path changes for cancellation polling, export transaction preparation, and determinism diagnostics; verify each targeted query/lock bound, compatibility behavior, and equivalent-output tests, then update relevant persistence documentation.
- [x] 3.3 Reuse prepared work for overlapping shadow-shortlist embeddings and unchanged mapping/synonym inputs only where fingerprints prove equivalence; verify provider-call/write counts and unchanged-result parity.
- [x] 3.4 Propagate cooperative cancellation through active CV workflow steps and stop queued work after cancellation; verify queued and active cancellation tests, bounded executor behavior, and deterministic settlement.

## 4. Integrated Verification

- [x] 4.1 Run focused queue, retry, ownership, reconciliation, lifecycle, persistence, reuse, pipeline scheduling, and CV workflow suites; verify all regression tests and supported compatibility paths pass.
- [x] 4.2 Repeat only comparable benchmark workloads and report measured boundaries, work counters, and p50/p95/max; leave any unmeasured or unpaired optimization as a documented hypothesis.
- [x] 4.3 Run strict OpenSpec validation and change verification, then inspect the final implementation, documentation, and spec diff for requirement coverage and omitted unsupported findings.
