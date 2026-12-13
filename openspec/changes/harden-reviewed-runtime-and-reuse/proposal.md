# Proposal

## Why

A tracked-code review found that FitCV Local can reject a fresh or older supported database before its startup initializer runs, and that worker failure and retry state changes can race with reconciliation. The same review found that reused CVs can be marked PDF-failed without rendering, bounded CV reuse lookup can miss valid older matches, and ranking reuse opens a SQLite connection per shortlist item. These defects can prevent startup, duplicate work, corrupt result status, and add avoidable latency or provider cost.

## What Changes

- Initialize and migrate the control-plane database at the Local process startup boundary before compatibility checks and abandoned-run reconciliation; preserve supported database migration behavior and existing data.
- Make failed-attempt terminalization owner-fenced and atomic with run status, and make retry publication idempotent with explicit recovery when enqueue fails. Reconciler transitions must not overwrite a newer worker state.
- Ensure CV reuse finalizes the exact reused Markdown through the required PDF rendering and proof-verification path. Preserve the validated draft and diagnostics when rendering fails.
- Apply CV reuse identity, policy, and scope eligibility before a bounded distinct-result limit so newer mismatches cannot hide an older valid match. Preserve legacy identity and scope compatibility.
- Batch ranking reuse fingerprints while retaining authoritative indexed lookup and snapshot fallback; bound database connection/query work.
- Establish the ownership and retention intent for the two tracked process-event history deletions before changing or restoring them.

## Capabilities

### New Capabilities

- `cv-render-persistence`: Reused CV content follows the canonical derived-PDF rendering, proof, and draft-preservation contract.

### Modified Capabilities

- `worker-process-ownership`: Startup initializes storage before admission and reconciliation; failed attempts and retry publication use race-safe, owner-fenced transitions.
- `pipeline-work-scheduling`: Reuse selection applies authoritative eligibility before bounded result limits and batches ranking lookups without weakening identity checks.

## Impact

- Local startup and SQLite initialization: `src/fitcv_cp/local_app.py`, `src/fitcv_cp/main.py`, and `src/fitcv_cp/sqlite_store.py`.
- Attempt lifecycle and retry reconciliation: `src/fitcv_cp/worker_job.py`, `src/fitcv_cp/reconciler.py`, and related run-attempt persistence.
- CV reuse/render persistence and indexed lookup: `src/fitcv/pipeline.py` and `src/fitcv_cp/sqlite_store.py`.
- Ranking reuse lookup: `src/fitcv/pipeline.py` and `src/fitcv/pipeline_stage_runner.py`.
- Regression tests, packaged Local startup checks, OpenSpec verification, and the two tracked process-event history records whose retention intent remains to be confirmed.

The review was source-based; runtime reproduction was not performed. This change must preserve current API and pipeline contracts and must not infer that the deleted event records are disposable without confirming their ownership and retention policy.
