# Tasks

## 1. Local Startup Ordering and Schema Safety

- [x] 1.1 Initialize and migrate the control-plane database after Local acquires primary-instance ownership and before compatibility checks, journal recovery, or reconciliation; add coverage for fresh databases, supported older schemas, unsupported/newer schemas with no mutation, migration failure, and initialization ordering in `tests/test_fitcv_cp/test_local_app.py` and storage migration tests.
- [x] 1.2 Verify initialization is idempotent across Local wrapper and ASGI lifespan entry points, and add a packaged Local readiness check proving supported storage reaches readiness before requests are admitted.
- [x] 1.3 Document process-start initialization, schema rejection, and compatibility-check ordering in `docs/fitcv-control-plane-setup.md`; verify the documented sequence matches implementation and tests.

## 2. Attempt Failure and Retry Publication

- [x] 2.1 Make failed attempt and run transitions owner-fenced; persist recoverable failure intent so reconciliation finalizes a recorded failure exactly once after owner exit, while an owner exit without intent follows the abandoned-attempt policy. Test current/stale owner and persistence failure in `tests/test_fitcv_cp/test_worker_job_attempt_terminalization.py`, `tests/test_fitcv_cp/test_worker_job.py`, and `tests/test_fitcv_cp/test_reconciler.py`.
- [x] 2.2 Persist retry intent before queue publication; distinguish definite rejection from unknown acceptance, resolve uncertain outcomes by stable job identity, avoid automatic republish when acceptance remains unknown, and preserve newer worker state. Add deterministic tests for rejection, timeout/unknown, missing or unavailable lookup, duplicate reconciliation, and worker completion before publication metadata commit in `tests/test_fitcv_cp/test_reconciler.py`.
- [x] 2.3 Document attempt ownership, retry publication outcomes, and operator-visible pending/uncertain diagnostics in `docs/observability.md`; verify the documentation describes tested transitions and does not promise exactly-once behavior without a proven queue contract.

## 3. Reused CV Rendering and Durable Persistence

- [x] 3.1 Route indexed CV reuse with missing or mismatched PDF proof through the canonical renderer using the exact reused Markdown; require durable publication of bytes, proof, and result association before reporting generated/accepted or submission eligible. Test valid-proof fast path, obsolete renderer, missing/corrupt bytes, render failure, and durable persistence failure in `tests/test_pipeline_agentic_late_stage.py` and `tests/test_fitcv_cp/test_sqlite_store.py`.
- [x] 3.2 When the current PDF proof mismatches and rerender or persistence fails, detach stale PDF from current/downloadable/submittable state while preserving historical bytes where supported; verify draft preservation, submission blocking, and bounded diagnostics across every CV reuse entry point. Update `docs/pipeline.md` with the artifact lifecycle contract.

## 4. Bounded CV Reuse Selection

- [x] 4.1 Apply candidate identity, configuration, policy, and scope eligibility before distinct-result limiting while preserving legacy row semantics; scan bounded pages until enough eligible distinct candidates or source exhaustion. Test eligible matches beyond multiple pages, duplicates, legacy identity/scope, and source exhaustion in `tests/test_fitcv_cp/test_sqlite_store.py`.
- [x] 4.2 If an explicit total scan cap is retained, represent exhaustion as incomplete/unknown and verify it cannot be reported as a true miss or trigger fresh computation as though all eligible source rows were checked. Verify query plan/index use and bounded page memory.

## 5. Batched Ranking Reuse

- [x] 5.1 Resolve ranking fingerprints in bounded batches, retain authoritative identity checks and snapshot fallback, and verify all-miss fallback does not add per-candidate database operations. Test hit, mixed hit/miss, all miss, stale identity, and query/connection budgets in `tests/test_pipeline_agentic_late_stage.py` and relevant storage-efficiency tests.
- [x] 5.2 Define the measurable query budget for `N` unique fingerprints and batch size `B` (indexed queries no greater than `ceil(N/B)` plus documented fixed overhead); update an existing focused benchmark to report connections and query counts for representative batch sizes.

## 6. Tracked Event-History Retention

- [x] 6.1 Restore both deleted tracked process-event records under the existing immutable event-history retention policy documented in `docs/superpowers/specs/2026-08-01-19-49-fitcv-managed-scan-lifecycle-spec.md`; verify both paths are restored and no tracked event-history deletion remains.

## 7. Integration Verification

- [x] 7.1 Run focused Local startup/schema, worker/reconciler, CV reuse/render/persistence, legacy reuse paging, and ranking reuse regression suites; verify all recovery, uncertain-publication, fallback, and persistence-failure scenarios pass.
- [x] 7.2 Run required project suites, packaged Local readiness verification, strict OpenSpec validation, and OpenSpec change verification; record unrelated baseline failures and confirm current changes through Git status/diff inspection.
