# Tasks

## 1. Reconcile ownership and transition contracts

- [x] 1.1 Trace all new-run, replay, regeneration, stage-progression, configuration, and worker-settlement callers of CV Analysis and legacy generation; record the current boundaries and the files/tests that must change without editing the superseded in-flight change.

Trace recorded: new runs enter through `worker_job.execute_pipeline_run` → `pipeline.run_pipeline`; checkpoint, replay, stage progression, and worker settlement are owned by `pipeline_contracts.py`, `pipeline.py`, `pipeline_stage_context.py`, `pipeline_stage_artifacts.py`, and `worker_job.py`. Manual regeneration enters through `queue.enqueue_cv_regenerate_once_with_job_id` → `worker_job.execute_cv_regenerate_once`. Config/settings touchpoints are `config/policy/cv.yaml`, `settings_schema.py`, and `worker_run_support.py`. Focused regressions live in `test_pipeline_agentic_late_stage.py`, `test_pipeline_stage_resume_parity.py`, `test_stage6_stage7_contracts.py`, `test_agentic_cv_analysis.py`, `test_agentic_cv_generation.py`, `test_worker_job.py`, `test_worker_terminal_failure.py`, and `test_queue.py`. Historical CV Analysis reads and artifact identities remain compatibility boundaries.
- [x] 1.2 Add failing regressions for final Ranking output entering CV Generation without analysis rows, weak-fit/optional-evidence jobs proceeding, essential identity/input rejection, and independent job failure; verify focused tests fail for the expected current behavior.

## 2. Make backend generation direct and canonical

- [x] 2.1 Prepare and validate LangGraph inputs at the Ranking boundary using existing retrieval/profile utilities; remove CV Analysis readiness/fit admission for final ranked jobs while preserving authoritative ranking, identity/profile provenance, grounding, and item-level failure; verify focused boundary and failure-path tests.
- [x] 2.2 Route new runs, replay from compatible Ranking outputs, and manual regeneration through the same LangGraph entry point; update checkpoints, stage progression, and worker settlement together; verify round-trip, idempotency, interruption/resume, regeneration, and per-job settlement regressions.
- [x] 2.3 Remove CV Analysis execution orchestration and obsolete incumbent/test/production plus enablement switches after their remaining useful helpers are migrated; normalize or ignore stale saved values before effective validation, retain `max_rounds` default three, and verify fresh and legacy settings regressions.
- [x] 2.4 Keep historical CV Analysis records, identifiers, diagnostics, and artifacts readable without rewriting them or invoking the obsolete execution path; verify partial/complete history and continuation from compatible ranked inputs using persisted test fixtures.

## 3. Preserve artifact integrity and recovery

- [x] 3.1 Verify the canonical generation path preserves accepted Markdown, exact-version PDF proof, run-job-scoped MD/PDF/ZIP downloads, archive inventory/integrity, and independent format availability; add or update focused real-store and route tests for success, missing/corrupt artifacts, and PDF failure.
- [x] 3.2 Verify failure, retry, checkpoint, and terminal-draft settlement remains isolated per run-job and does not publish unvalidated output; run focused backend lifecycle and worker tests.

## 4. Align the frontend and settings

- [x] 4.1 Keep exactly five visible stages and project generation-only new runs plus partial/complete historical analysis records into one CV Generation stage with stable identity, deduplicated counts, diagnostics, and refresh behavior; verify focused projection and run-detail tests.
- [x] 4.2 Remove obsolete CV Analysis navigation/settings and Evidence/CV Review/View CV actions; keep Bookmark and capability-aware PDF/MD/ZIP actions, and expose only active generation controls; verify settings, download/error, keyboard, and responsive UI regressions.

## 5. Verify the normal integrated path

- [x] 5.1 Run focused backend and frontend suites for the changed contracts and verify the OpenSpec change against implementation; resolve failures or record concrete blockers.
- [ ] 5.2 Start a representative run through the normal application entry point without workflow overrides and follow it from final Ranking through LangGraph generation and available artifact downloads; fix demonstrated integration issues and record actual results. Respect existing provider/data authorization and report any external-cost step not covered by it; this evidence does not gate or define workflow activation.
- [x] 5.3 Verify historical CV Analysis records and artifacts remain readable after the new-run path is canonical, using existing fixtures and stored-history tests; confirm no historical data was rewritten.

Verification evidence: the initial focused regressions failed for the old workflow selector, weak-fit gate, and independent weak-fit sibling as expected. The focused backend/config/worker/settings/stage-resume set passed (1,136 passed, 1 skipped). The CV workflow/artifact set passed 54 tests but one template-hash/PDF proof test failed because the renderer proof reports `prose_visibility_status: not_applicable`, which the external renderer contract rejects; no proof criteria were weakened. The legacy `tests/test_pipeline.py` suite still contains 50 failures tied to removed CV Analysis/agentic-generator behavior and superseded fit-gate expectations; its shared `_minimal_job` fixture was left unchanged. Frontend Vitest passed (400 tests), accessibility checks passed (3 tests), and TypeScript typecheck passed. Read-only Gemini 4 Hydrogen review completed with zero edits; it identified and this change fixes the stale Review CV evidence E2E selectors, backend settings page/schema drift, and progress overflow when stage details are absent. `openspec validate --strict` passed for both approved changes. The provider-backed representative run in 5.2 was not attempted because no separate provider-spend authorization was provided. Historical compatibility tests passed; no stored history was rewritten.
