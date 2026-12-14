# Design

## Context

See `proposal.md` for the motivation and observable contracts. The current lifecycle writer begins an immediate SQLite transaction before calling snapshot persistence; the snapshot routine does substantial Python work on the supplied summary. Ranking reuse is prepared in both the worker and pipeline paths. Reconciliation reconstructs some current decisions from event history, enumerates a recent run window, and sleeps during retry backoff. Existing attempt ownership, retry publication, replay, and stage snapshot atomicity are safety boundaries.

## Goals / Non-Goals

**Goals:**

- Measure representative ranking and lifecycle transaction boundaries, including writer-lock occupancy, representative snapshot sizes, and concurrent readers/writers. Make before/after claims only when both reports measure the same code boundary and workload.
- Keep ranking reuse preparation in the pipeline, where the actual ranking candidate set is authoritative, while preserving compatibility snapshots for resume/replay.
- Move deterministic payload normalization and serialization before `BEGIN IMMEDIATE`, retaining revision checks, ownership checks, reads that must be transactionally authoritative, and all durable writes in the same transaction.
- Make operational attempt/publication state the normal reconciliation source, with bounded targeted queries and legacy event recovery only where needed.
- Represent retry delay as eligibility at a later reconciliation pass rather than a sleep in the pass.

**Non-Goals:**

- Replace SQLite, change run/reuse semantics, relax attempt fencing, or weaken uncertainty handling for queue publication.
- Remove event history or legacy compatibility recovery.
- Introduce a database server, distributed cache, global connection pool, or new orchestration service.
- Accept a code path optimization solely because it reduces a microbenchmark counter; results and durable-state equivalence must remain correct.

## Decisions

### Measure representative runtime boundaries before optimizing

Extend the existing benchmark harness rather than adding a second framework. Measure the production ranking fingerprint/evidence collector and indexed lookup as separately named component boundaries; the fixture does not measure worker-to-pipeline handoff or invoke the worker precollector. Measure sparse, mixed, and full snapshot preparation separately from transaction wait/hold time through `commit_run_lifecycle_transition`, at representative run sizes with concurrent heartbeat and read activity. The harness does not measure reconciliation latency, jobs/events inspected, retry-pass blocking time, or unchanged-snapshot replay; the integration tests verify behavior under large unrelated history. Record p50/p95 and maxima for the metrics the harness actually collects, including query and connection counts and rows materialized. Retain the benchmark output schema and fixtures where possible. Use call-path tests to verify removed duplicate ranking work; make no quantified ranking-speedup claim from this component fixture. If a target path violates a correctness invariant, do not ship its optimization.

### Make pipeline inputs authoritative for ordinary ranking reuse

Remove speculative worker-side preparation from the ordinary path only after fresh, resumed, and ranking-only runs show that the pipeline sees the same eligible candidates and produces equivalent ranking/reuse outcomes. Keep checkpoint/replay snapshots as compatibility inputs, and keep identity verification at the indexed reuse boundary. An alternative is to make the worker snapshot authoritative and suppress pipeline lookup; prefer pipeline ownership because that layer already knows the actual ranking candidate set and owns the indexed mapping.

### Prepare snapshots before entering the atomic lifecycle transaction

Split snapshot processing into a pure preparation step and an apply step. Preparation may normalize rows, compute deterministic aggregates, and serialize payloads without an open writer transaction. The lifecycle commit then begins its transaction, validates the expected revision and current run/stage state, and applies the prepared snapshot with the lifecycle transition and checkpoint atomically. Attempt ownership is fenced at the worker's attempt-specific transition boundary; the lifecycle writer does not independently validate the worker owner token. Data that depends on transaction-time reads must still be resolved inside the transaction. Do not separately commit the prepared snapshot or cache authorization-sensitive decisions across revisions.

### Use operational state for reconciliation, events for audit and compatibility

Query actionable runs and normalized attempt leases directly instead of loading a capped recent-run list and filtering every row in Python. Read retry intent, publication outcomes, and deferred eligibility through attempt-scoped event queries; these event records remain durable current retry state even though they are also part of audit history. Retain full-history reads for diagnostics and compatibility recovery where needed. Add the smallest additive persisted field/table only if a concrete state cannot otherwise survive process restart. Any storage change must preserve stable queue-job identity, compare-and-set/ownership checks, uncertain-publication behavior, and diagnostic history. Ensure a page cap cannot silently exclude an actionable older run.

### Schedule retry backoff without blocking the pass

Persist or derive a per-run eligibility time and return control to the reconciliation loop when it is in the future. A subsequent pass rechecks current owner, queue state, publication outcome, and idempotency before enqueueing. Avoid a process-local timer as the sole source of delay because a restart must not make a retry eligible prematurely or lose it.

## Risks / Trade-offs

- [Prepared data may become stale before commit] → Validate row revision and current run/stage state inside the transaction; keep worker attempt ownership checks at the attempt-specific fencing boundary and reject/recompute stale prepared values on conflict.
- [Removing worker-side lookup could change checkpoint/replay behavior] → Keep compatibility snapshots and compare fresh, resumed, and ranking-only durable outputs before removing the duplicate path.
- [Operational state may not cover older records] → Preserve attempt-scoped retry event reads plus targeted compatibility recovery for legacy run/attempt state.
- [Nonblocking retries may require a schema migration] → Prefer existing fields if semantically correct; otherwise use an additive migration and verify startup/rollback compatibility with supported databases.
- [Benchmark wins may be workload-specific] → Report workload shape, p50/p95/max, query/row counts, and concurrency; avoid claiming an unmeasured universal speedup.

## Migration Plan

1. Add representative component and transaction-path benchmark cases. For this change, record the lifecycle-path measurements and state that the available prior standalone-writer report is not a comparable baseline; future changes should capture the matching baseline before modifying the path.
2. Introduce prepared snapshot values without changing commit semantics; verify atomicity and revision-conflict behavior.
3. Remove duplicate ordinary ranking preparation behind equivalence tests; preserve resume/replay fallback.
4. Add targeted reconciliation queries and durable retry eligibility state only where required; support existing event-only rows through compatibility recovery.
5. Run focused and project-required tests and repeat the same benchmark workloads after changes. Compare only matching path reports; if a paired baseline is unavailable, state that limit and make no numeric improvement claim. If a migration is needed, test fresh, supported-old, unsupported-newer, and failed-migration startup cases.

Rollback restores the prior ranking preparation and reconciliation dispatch while retaining additive persisted fields. Do not roll back by removing data that existing binaries may still read.
