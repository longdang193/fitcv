# Tasks

## 1. Confirm ownership and callers

- [x] 1.1 Inventory analytics routes, clients, publishers, scheduled/manual invocations, and benchmark imports; record which are analytics-only and verify operational behavior has separate owners.
- [x] 1.2 Identify focused regression tests for route/API retirement, publisher removal, and core workflow independence; preserve mixed-purpose tests.

## 2. Retire the analytics surface

- [x] 2.1 Remove the confirmed analytics dashboard route/client and dashboard-only backend endpoints/readers; verify retired UI paths fall back and retired APIs no longer serve analytics payloads.
- [x] 2.2 Remove confirmed Bronze/Silver/Gold generation, refresh, export, configuration, SQL projections, and documented invocations; verify no supported command publishes the projections.
- [x] 2.3 Decouple or preserve any independently useful benchmark behavior discovered in task 1.1; verify its project-native tests pass without the retired analytics path.
- [x] 2.4 Update current README, API/configuration/architecture documentation and tests to describe the retired surface while retaining historical design records; verify no current user-facing instructions point to the removed feature.

## 3. Verify operational independence

- [x] 3.1 Run focused backend and frontend regressions for route/API absence, and verify existing operational run/job/evidence/CV records remain readable.
- [x] 3.2 Verify Screening, Shortlisting, Ranking, and CV Generation do not require analytics releases; record command output and any environment limitation.
- [x] 3.3 Remove the retired analytics Vite proxy and ignore legacy analytics config keys/files; verify the UI retirement test, config compatibility regression, and core config validation.

## Verification evidence

- Backend retirement and independent benchmark: analytics-retirement boundary tests passed; benchmark/comparison/prototype tests: `59 passed`.
- Core pipeline: Screening through CV Generation suites (`test_pipeline.py`, `test_pipeline_agentic_late_stage.py`, `test_pipeline_stage_resume_parity.py`): `242 passed`.
- Frontend retirement/profile/run/bookmark checks: `94 passed`; frontend typecheck passed.
- Follow-up confirms the retired `/analytics` dev proxy is absent and legacy analytics config keys/files are ignored: analytics-retirement frontend suite `4 passed`, frontend typecheck passed, and focused backend selection `33 passed, 219 deselected`; OpenSpec strict validation passed.
- OpenSpec strict validation: passed for this change.
