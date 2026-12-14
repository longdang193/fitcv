# Proposal

## Why

Two read-only reviews of commit `44feee54e34035b89fead108965750be766ce467` independently identify avoidable repeated ranking-reuse preparation and reconciliation/storage work that can scale with total run or event history. These are source-based hypotheses rather than measured latency regressions, so this change records representative component and transaction-path measurements, then targets the identified work while preserving atomic persistence, attempt ownership, retry-publication safety, and reuse eligibility.

## What Changes

- Extend existing benchmarks to measure the production ranking fingerprint/evidence collector plus indexed lookup as explicit component boundaries, and snapshot persistence through the atomic lifecycle writer under representative workload sizes and concurrent database activity. Report tail latency and bounded-work counters without presenting the ranking fixture as a worker-to-pipeline end-to-end measurement.
- Make the pipeline's authoritative ranking candidate set the single owner of ordinary indexed ranking-reuse preparation; preserve checkpoint and replay compatibility inputs.
- Move pure snapshot preparation and serialization outside SQLite's writer transaction where the atomic lifecycle path currently performs that work under the lock.
- Narrow reconciliation to actionable runs and current attempt/publication state where available, retaining targeted compatibility recovery for legacy records and preventing history limits from hiding active work.
- Replace synchronous retry-backoff sleeps inside a reconciliation pass with persisted not-before scheduling so one deferred retry does not delay unrelated runs.
- Retain the existing SQLite architecture, transaction boundaries for durable state transitions, identity checks, and recovery semantics; adopt optimizations only when benchmark and replay-equivalence evidence supports them.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `pipeline-work-scheduling`: ordinary ranking reuse preparation is performed once against the authoritative candidate set without weakening identity checks or replay behavior.
- `worker-process-ownership`: reconciliation covers actionable attempts independently of unrelated history volume and schedules retry backoff without blocking other reconciliation work.

## Impact

- Runtime: `src/fitcv/pipeline.py`, `src/fitcv_cp/worker_job.py`, `src/fitcv_cp/reconciler.py`, and `src/fitcv_cp/sqlite_store.py`.
- Verification: focused pipeline/reuse, snapshot/lifecycle, and reconciler tests plus extensions to `scripts/benchmarks/benchmark_control_plane_overhead.py` and relevant architecture documentation.
- No API, scoring, reuse-eligibility, retry-publication, or storage-engine change is intended. Review observations are static; benchmarks must exercise the actual target boundary, and any unpaired measurement is characterization rather than evidence of a quantified before/after performance gain.
