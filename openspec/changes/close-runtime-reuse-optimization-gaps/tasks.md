# Tasks

## 1. Confirm Findings and Establish Comparable Baselines

- [x] 1.1 Trace each review finding against the implementation at the start of this change; record confirmed, already-addressed, and unsupported points so work is limited to residual behavior.
- [x] 1.2 Extend and run benchmark cases for sparse snapshot density, resumed checkpoint coverage, ranking identity cardinality, CV history variants, reconciliation event growth, and schema statements; record workload, p50/p95/max, query/row/page counts, lock time, and lookup completeness without claiming unpaired improvements.

## 2. Make Sparse Snapshot Work Delta-Sized

- [x] 2.1 Carry explicit changed job-stage records from the authoritative stage-result boundary into snapshot preparation; verify preparation does not walk unchanged exported rows in a sparse-delta test.
- [x] 2.2 Fetch and compare only affected persisted rows and update affected aggregates; verify 1%, 10%, 50%, and 100% change workloads scale with changed rows and preserve full-snapshot equivalence.
- [x] 2.3 Preserve revision/ownership checks and atomic snapshot, aggregate, lifecycle, and checkpoint commits; verify replay, injected failure, and stale-revision tests, then update the snapshot persistence documentation.

## 3. Complete and De-Duplicate Ranking Reuse

- [x] 3.1 Validate checkpoint reuse hits once and exclude verified hits from indexed requests; verify lookup queries and returned bytes fall as checkpoint coverage rises while result parity remains exact.
- [x] 3.2 Query requested fingerprints in bounded chunks with a caller-sized result limit; verify 999, 1,000, 1,001, and 2,000 all-hit and mixed-hit cases without the former fixed-cap truncation. The compatibility API remains a plain mapping without an unresolved status wrapper.
- [x] 3.3 Preserve the last fully eligible published result when a newer run is incomplete or failed; verify source-run status, policy, scope, and identity checks reject ineligible replacements.
- [x] 3.4 Characterize the existing lookup index across candidate/configuration/policy variants with query plans and materialized-row counts; defer a new index or primary-key query path absent a measured target-workload benefit, and document that decision.

## 4. Batch CV Reuse and Bound Historical Scans

- [x] 4.1 Resolve prepared CV reuse candidates in bounded batches before generation admission; verify connection/query budgets, bounded queued memory, and that one invalid candidate does not block unrelated jobs.
- [x] 4.2 Push candidate/configuration/policy/scope predicates before the result limit where stored fields are semantically equivalent to the canonical verifier; verify ineligible historical variants do not consume eligible result capacity.
- [x] 4.3 Benchmark historical CV versions and query plans; add normalized identity projections and an additive migration only if the measurements justify them, backfill only unambiguous rows, and verify legacy paging never reports cap exhaustion as a miss.
- [x] 4.4 Update CV reuse and scheduler documentation; verify documented legacy, identity, and unresolved-scan behavior against tests.

## 5. Bound Reconciliation and Remove Hot-Path Schema Work

- [x] 5.1 Make normalized attempt/publication state the ordinary reconciliation source and add targeted legacy recovery; verify decisions remain identical with event histories beyond the prior page limit and uncertain publication remains safe.
- [x] 5.2 Remove unrelated schema creation from ordinary reuse persistence; verify initialized-database writes execute no DDL and supported/unsupported schemas are handled at startup before work admission.
- [x] 5.3 Update worker ownership and database lifecycle documentation; verify no examples imply audit-history pagination defines current state.

## 6. Consolidate Reuse Identity Preparation

- [x] 6.1 Introduce an immutable prepared reuse context to centralize stage identity construction; verify canonical key parity. No quantified latency claim is made because a before/after call-count baseline is unavailable.
- [x] 6.2 Retain verification at trust boundaries and test missing identity dimensions, policy changes, cross-candidate results, and fresh/resumed parity; update reuse identity documentation.

## 7. Integrated Verification

- [x] 7.1 Run focused ranking reuse, CV reuse/scheduler, snapshot/lifecycle, and reconciler suites; verify all identity, result completeness, atomicity, replay, ownership, and compatibility invariants.
- [x] 7.2 Repeat equivalent benchmark workloads and compare only matching boundaries; record unresolved bottlenecks and make no quantified claim where a paired baseline is unavailable.
- [x] 7.3 Run strict OpenSpec validation and change verification, then inspect the final diff to ensure implementation, tests, documentation, and spec changes match this plan.
