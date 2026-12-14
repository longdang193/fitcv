# Design

## Context

See `proposal.md` for motivation and the spec deltas for required behavior. The reviewed revision is `ff17944c96f73ea507543a4a4f04cb95278168c6`; captured reviewer text is static-analysis input, not measured evidence. Current source has bounded ranking batches, an exact five-dimension reuse key, prepared lifecycle snapshots, normalized attempt records, and legacy compatibility paths. The review identifies possible work still proportional to full snapshots or history, redundant lookups, result caps, and runtime schema setup. Recheck each observation against the implementation being changed because the checkout may have advanced beyond the reviewed SHA.

## Initial Finding Triage

The implementation baseline was measured at `d2e99e5f8dcfc40f0f812ee169598ae71dc18273` before runtime edits. The pre-change JSON is `review-output/control-plane-runtime-reuse-before-20261214.json`; the full workload details are in the Task 1.2 report. The following synthetic SQLite fixtures confirm these behaviors:

- **Confirmed:** Sparse snapshot input reduces work, but persistence still reads all run-job rows and counts existing stage-result rows. At 1% changed jobs in a 500-job run, sparse export measured p50 26.0 ms and 610 rows materialized, while full export with delta persistence measured p50 76.1 ms and 1,600 rows; the sparse path still performs run-wide reads.
- **Confirmed:** Ranking prefetch queried all 250 fingerprints even at 100% verified checkpoint coverage. Its global result bound returned 1,000 of 1,001 and 2,000 all-hit matches, with explicit truncation in the fixture. The lookup query plan uses the existing stage/fingerprint/status index; a primary-key lookup improvement is not yet demonstrated.
- **Confirmed:** CV history and scheduling costs grow with ineligible variants. The 150-variant fixture scanned 113 rows over five pages; the sequential 20-candidate fixture opened 20 connections and issued 60 selects, compared with one connection and four selects in the batched harness. The benchmark also exercises an incomplete scan cap and legacy rows; these cases must keep unresolved distinct from a miss.
- **Confirmed:** Reconciliation called broad event retrieval twice per run. A legacy failure intent behind 600 newer events was not observed through the 500-event history page in the fixture.
- **Confirmed:** Persisting ranking reuse entries on initialized storage executed three DDL statements per write.
- **Already addressed at baseline:** The eligible result from an older successful run remained available in all 10 cases where a newer run was running; this review item does not currently justify a code change.
- **Still conditional:** The measured ranking identity-cardinality fixture showed p50 from 16.1 to 18.4 ms across 1–25 variants, but did not prove that replacing the current index with a reuse-key lookup or another index improves the target workload. Repeated identity preparation also has no call-count baseline yet. Measure these before adding index/schema complexity or consolidating verification.

All timings and row counts above describe deterministic local benchmark fixtures, not production or provider latency.

## Post-Implementation Measurements

The paired run used the same deterministic SQLite fixtures, sizes `100,500`, one warmup, five iterations, and `--skip-llm-transport`. Compare `review-output/control-plane-runtime-reuse-before-20261214.json` with `review-output/control-plane-runtime-reuse-after-20261214.json`.

- Sparse snapshot outputs matched the full-export reference at 1%, 10%, 50%, and 100% change density. For a 500-job run, sparse-path p50 and materialized rows were: 1% `25.997 → 22.355 ms` and `610 → 115`; 10% `53.600 → 50.300 ms` and `880 → 430`; 50% `168.027 → 150.976 ms` and `2,080 → 1,830`; 100% `329.661 → 268.010 ms` and `4,080 → 4,080`. The sparse path resolves only exported source indexes and updates affected contributions; a full contribution rebuild is reserved for full snapshots or a delta covering the run's total job count.
- At 100% verified checkpoint coverage, indexed fingerprint requests fell from `250` to `0`, SQLite rows from `252` to `0`, and p50 from `88.995` to `26.517 ms`. The 25% and 50% cases also requested only fingerprints absent from verified snapshots.
- The ranking lookup returned `1,001/1,001` and `2,000/2,000` all-hit requests when the caller supplied a matching limit. The store API remains a plain mapping without per-fingerprint unresolved status; callers must size the limit to the request.
- The 20-candidate storage harness measured sequential lookups at `20` connections / `60` SELECTs / p50 `84.949 ms`, and batched lookups at `1` connection / `4` SELECTs / p50 `20.372 ms`. Pipeline tests separately cover bounded production batching and per-candidate lookup failure isolation.
- Reconciliation with 50, 500, and 1,500 unrelated events made `0` broad `get_events` calls in each case. The legacy failure-intent fixture behind 600 newer events was observed and terminalized correctly.
- Initialized `store_reusable_stage_entries` writes issued `0` DDL statements, compared with `3` before the change. The CV history and ranking identity fixtures did not justify adding normalized CV columns, a migration, or a secondary ranking index.

These are local fixture comparisons only. The exact-primary-key lookup alternative was not benchmarked head-to-head, and the prepared identity context has parity tests but no before/after call-count measurement. No quantitative claim is made for those two choices.

## Goals / Non-Goals

**Goals:**

- Make storage persistence proportional to supplied changed-record identities without claiming the ordinary worker callback supplies a sparse delta; keep full reconciliation for ordinary summaries and repair.
- Keep ranking and CV reuse complete, bounded, and exact-identity safe, with previous eligible results retained until a replacement is eligible.
- Keep current reconciliation and schema lifecycle independent of audit-history pagination and routine write calls.
- Measure actual targeted workload boundaries and maintain replay, ownership, and durable-state equivalence.

**Non-Goals:**

- Replace SQLite, introduce a distributed cache, or change provider/model behavior.
- Weaken candidate, configuration, policy, source-scope, run-status, or attempt-ownership verification.
- Add indexes or perform historical backfills solely because a static review suggests they may help.
- Treat a benchmark fixture as end-to-end worker or provider latency evidence.

## Decisions

### Verify findings against the implementation before optimizing

Start with the call paths named in the review artifacts and the current source, not the review's severity labels. For each point, record whether the behavior remains, is already fixed, or is not supported by the code. Keep only confirmed requirements in implementation scope. Capture a comparable baseline before changing a confirmed hot path; if no prior result measures the same boundary, report characterization without claiming a before/after improvement.

### Persist explicit sparse snapshot records at the storage boundary

The storage API accepts a delta keyed by stable run-job identity (or the existing stable source index where no run-job ID is available). When a caller supplies authoritative changed records, preparation touches only those stage records and affected aggregates. The ordinary worker stage-progress callback currently supplies no `export_results`, so it follows full-snapshot reconciliation; the sparse benchmark measures the storage boundary only. Retain full-summary reconciliation for ordinary worker summaries, old callers, and explicit repair. The lifecycle transaction continues to validate revision and ownership and commit results, aggregates, checkpoint, and lifecycle state atomically.

Alternative considered: retain full summaries and optimize serialization or SQL batching. This lowers constants but cannot make sparse progress proportional to the changed set, so it is only a fallback for compatibility.

### Resolve ranking reuse from verified hits and exact keys

Validate checkpoint candidates once under the authoritative five-dimension identity, then exclude verified hits from indexed lookup. For remaining fingerprints, compute exact reuse keys and query in bounded chunks using the existing primary key where practical. Retain source-run eligibility checks, status validation, and the canonical verifier. Results are published only when a run has produced an eligible result; an incomplete or failed newer attempt must not replace an older eligible entry. Classify any request stopped by a storage or scan bound as unresolved, not a miss.

Alternative considered: add a wide composite index matching the lookup predicates. Prefer the existing exact key when it preserves the same semantics and query plan; add another index only if cardinality benchmarks show a material win that justifies storage and write costs.

Ranking entries replace prior values only after the run reaches the eligible publication boundary. A ranking-only stop or staged checkpoint cannot publish into succeeded scope. CV legacy scan caps apply independently per fingerprint, and hydrated lookup records are retained in a bounded FIFO cache so the scheduler does not keep every matched payload resident for the full run.

### Batch CV reuse and filter before limits

Resolve prepared CV candidates in bounded batches before admitting work to the existing bounded generation scheduler. Push predicates into SQL only where the stored representation is semantically equivalent to the canonical verifier. Persist normalized candidate, configuration, policy, and scope identity for new entries. Use an additive migration for historical projections only when values are unambiguous; keep bounded pages and canonical application verification for legacy rows. If a separate scan cap is reached, return unresolved/incomplete rather than a false miss.

Alternative considered: rely only on JSON payload decoding and post-filtering. That preserves compatibility but can materialize irrelevant historical versions and hit limits before finding eligible rows.

### Keep reconciliation on operational state and schema work at initialization

Read current attempt and retry-publication records as the normal source. Fetch legacy events only for the specific missing state and attempt, and do not infer absence from a capped history page. Remove runtime schema creation from ordinary reuse persistence; initialization/migration establishes supported schema before work admission. Unsupported schemas fail before a run can mutate storage.

Alternative considered: continue defensive `CREATE IF NOT EXISTS` checks at each write. This duplicates initialization ownership and can create schema-lock work on hot paths without providing safe recovery from incompatible schemas.

### Share immutable identity preparation, not unchecked results

Introduce a prepared reuse request only if it removes repeated normalization/hashing across the pipeline, compatibility adapter, and storage boundary. It carries normalized identity, fingerprint, and eligible scopes; each trust boundary may still invoke the canonical verifier where needed. Compare indexed and legacy decisions on the same fixtures before consolidating code.

### Benchmark representative paths

Extend the existing benchmark with true sparse delta inputs at multiple change densities; checkpoint coverage at 0/25/50/100%; ranking history with candidate/config/policy variants; CV history with ineligible variants; batch scheduling; and reconciliation with growing event history. Record p50/p95/max, query count, rows/pages and bytes materialized, lock wait/hold time, lookup completeness, provider-call count, and unrelated-work progress. Use deterministic mock providers for orchestration measurements. Report exact workloads and retain equivalent before/after commands.

## Risks / Trade-offs

- [Sparse deltas can omit a changed field or aggregate] → Derive deltas at the authoritative stage-result boundary, compare against full-snapshot output, and keep explicit full repair.
- [A checkpoint hit may be stale or under a different policy] → Exclude it from indexed lookup only after canonical identity and validity verification.
- [Exact-key lookup may not capture source-run eligibility] → Keep source-status checks and test multiple source-run states per reuse key.
- [Normalized CV metadata can drift from payload identity] → Generate projections through the same canonical identity builder and keep boundary verification; migrate only unambiguous legacy rows.
- [Legacy paging can still be expensive] → Bound page size and memory, measure scan depth, and report a cap as unresolved rather than a miss.
- [Reducing event reads can weaken recovery for old records] → Retain targeted legacy recovery and test event-only attempts, uncertain publication, and long histories.
- [Benchmark improvements may be workload-specific] → Publish workload shape and compare only equivalent boundaries; do not make a universal latency claim from one fixture.

## Migration Plan

1. Characterize each finding against the implementation at the start of the change and capture same-boundary baseline reports.
2. Implement sparse snapshot inputs behind the existing full-snapshot fallback; prove full/delta output equivalence, atomicity, replay safety, and revision-conflict handling.
3. Optimize ranking reuse for verified checkpoint hits and exact-key batches; preserve old eligible entries and verify complete hit/miss/unresolved accounting.
4. Batch CV reuse and push safe identity filters before limits. Add additive identity projections only if the benchmark confirms value; migrate unambiguous rows and retain legacy verification.
5. Replace broad reconciliation event reads with normalized state and targeted compatibility queries; remove unrelated DDL from ordinary writes.
6. Consolidate prepared identity construction after parity checks; update pipeline and architecture documentation.
7. Run focused tests and matching benchmark workloads. If a paired baseline is unavailable, state that limitation. Roll back optional indexes/projections independently; keep additive fields readable by supported binaries and never discard legacy records as part of rollback.
