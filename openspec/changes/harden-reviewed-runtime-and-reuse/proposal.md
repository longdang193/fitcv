# Proposal

## Why

A tracked-code review found that FitCV Local can reject a fresh or supported older database before its startup initializer runs, while worker failure and retry publication can race with reconciliation. The review also found that CV reuse can leave stale or unpersisted PDF artifacts exposed, bounded legacy reuse scans can hide eligible rows, and ranking reuse can fall back to per-candidate database work. These gaps can prevent startup, duplicate work, misrepresent run or artifact state, and add avoidable latency or provider cost.

## What Changes

- Initialize and migrate the control-plane database at the Local startup boundary before compatibility checks, recovery, reconciliation, or request admission. Reject unsupported/newer schemas and failed migrations without mutating or admitting work.
- Make failed-attempt transitions owner-fenced and recoverable after a durable failure intent; distinguish definite retry-publication rejection from uncertain acceptance and avoid blind republishing.
- Ensure reused CV Markdown follows canonical PDF rendering, proof verification, and durable publication. A stale PDF must not remain the current artifact when it no longer matches the Markdown; preserve valid Markdown as a draft when rendering fails.
- Apply CV reuse identity, policy, and scope eligibility before a bounded distinct-result limit. Bound page size and memory while scanning legacy records through enough eligible distinct candidates or source exhaustion; an explicit total scan cap must not be reported as a true miss.
- Batch ranking reuse fingerprints and bound the snapshot fallback as well as indexed lookup, preserving authoritative identity verification and avoiding per-candidate database operations.
- Establish and record the ownership and retention intent for the two tracked process-event history deletions before changing or restoring them.

## Capabilities

### New Capabilities

- `cv-render-persistence`: Reused CV content follows the canonical derived-PDF rendering, proof, and durable-persistence contract.

### Modified Capabilities

- `worker-process-ownership`: Startup initializes supported storage before admission and reconciliation; failed attempts and retry publication use race-safe, recoverable transitions.
- `pipeline-work-scheduling`: Reuse selection applies authoritative eligibility before bounded result limits and batches ranking lookups without weakening identity checks or fallback bounds.

## Impact

- Local startup and SQLite initialization: `src/fitcv_cp/local_app.py`, `src/fitcv_cp/main.py`, and `src/fitcv_cp/sqlite_store.py`.
- Attempt lifecycle and retry reconciliation: `src/fitcv_cp/worker_job.py`, `src/fitcv_cp/reconciler.py`, and related run-attempt persistence.
- CV reuse/render persistence and indexed lookup: `src/fitcv/pipeline.py` and `src/fitcv_cp/sqlite_store.py`.
- Ranking reuse lookup: `src/fitcv/pipeline.py` and `src/fitcv/pipeline_stage_runner.py`.
- Regression tests, packaged Local startup checks, OpenSpec verification, and the two tracked process-event history records whose retention intent remains to be confirmed.

The reviews were source-based; runtime reproduction was not performed. Their observations are requirements to verify during implementation, not independently confirmed runtime defects. Preserve current API and pipeline contracts, and do not infer that the deleted event records are disposable without confirming their ownership and retention policy.
