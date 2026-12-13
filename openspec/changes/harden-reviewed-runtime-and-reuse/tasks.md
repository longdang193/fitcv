# Tasks

## 1. Local Startup Ordering

- [ ] 1.1 Initialize and migrate the control-plane database after Local acquires its primary-instance ownership and before compatibility checks or reconciliation; add regression coverage for fresh databases, supported older schemas, and initialization-before-reconciliation ordering in `tests/test_fitcv_cp/test_local_app.py` and verify Local reaches its readiness boundary.
- [ ] 1.2 Document the process-start initialization and compatibility-check boundary in `docs/fitcv-control-plane-setup.md`; verify the documented sequence matches the startup tests.

## 2. Attempt Failure and Retry Publication

- [ ] 2.1 Make failed attempt and run terminalization owner-fenced and atomic, retaining ownership when durable terminalization fails; add deterministic tests for current-owner failure, stale-owner rejection, and persistence failure in `tests/test_fitcv_cp/test_worker_job_attempt_terminalization.py` and `tests/test_fitcv_cp/test_worker_job.py`.
- [ ] 2.2 Make retry intent and publication idempotent, recover enqueue failures, and prevent stale `QUEUED` writes from replacing a replacement worker's state; add deterministic interleaving tests in `tests/test_fitcv_cp/test_reconciler.py` and verify no duplicate execution is published.
- [ ] 2.3 Document attempt ownership, retry publication, and recovery diagnostics in `docs/observability.md`; verify the documentation describes the tested transitions and operator-visible failure state.

## 3. Reused CV Rendering and Persistence

- [ ] 3.1 Route indexed CV reuse with missing or mismatched PDF proof through the canonical renderer using the exact reused Markdown; add pipeline-level tests proving proof verification, draft preservation, submission blocking, and bounded diagnostics on render failure in `tests/test_pipeline_agentic_late_stage.py` and `tests/test_fitcv_cp/test_sqlite_store.py`; update `docs/pipeline.md` to describe the reused-artifact render contract.

## 4. Bounded CV Reuse Selection

- [ ] 4.1 Apply candidate identity, configuration, policy, and scope eligibility before the distinct-result limit while preserving legacy row semantics; add regression coverage where more than four newer ineligible rows precede an older eligible match and verify the selected CV in `tests/test_fitcv_cp/test_sqlite_store.py`.

## 5. Batched Ranking Reuse

- [ ] 5.1 Resolve ranking fingerprints in bounded batches, retain exact identity verification and snapshot fallback, and avoid one SQLite connection per candidate; add tests for matches, misses, stale identities, and bounded connection/query counts in `tests/test_pipeline_agentic_late_stage.py` and the relevant storage-efficiency tests.
- [ ] 5.2 Update the control-plane benchmark or an existing focused benchmark to report ranking reuse connection/query counts and verify representative multi-candidate work stays within the configured batch bound.

## 6. Tracked Event-History Retention

- [ ] 6.1 Establish the provenance and retention policy for the two deleted tracked process-event records; restore records that belong to retained history, or document the authorized disposal basis and verify the resulting diff contains no unexplained event-history loss.

## 7. Integration Verification

- [ ] 7.1 Run the focused Local startup, worker/reconciler, CV reuse/render, and ranking reuse regression suites; verify all new race and fallback scenarios pass.
- [ ] 7.2 Run the required project test suites, strict OpenSpec validation, and OpenSpec change verification; record any unrelated baseline failures and confirm the reviewed dirty workspace changes remain intact.
