# Tasks

## 1. Run API access and admission contracts

- [x] 1.1 Allow available run-list/detail/events/jobs reads before onboarding completion while preserving authorization; verify API tests for successful reads, genuine storage failure, unknown run, and existing authorization behavior.
- [x] 1.2 Keep setup readiness on run writes and return its existing structured error before record creation; verify a readiness-blocked submission creates no run record and returns no HTML.
- [x] 1.3 Make executor admission authoritative before a submission enters persisted run lifecycle; verify concurrent submissions admit at most one, only the accepted request creates a run record, rejected work causes no active-run mutation, and the busy code/status remains machine-readable.
- [x] 1.4 Return retryable structured errors for SQLite read and reconciliation failures, and remove all request-owned staging when admission rejects before persistence; verify list/detail/reconciliation failures and busy stage-replay cleanup.
- [x] 1.5 Preserve debug-bundle availability for legacy `stage_artifacts_json` and `settings_used_json` compatibility data in the optimized summary query; verify both with SQLite regression tests.

## 2. Run page and submission recovery

- [x] 2.1 Validate run-detail responses and provide an explicit retry; verify frontend tests cover network, redirect/non-JSON, missing fields, successful retry, and run-identity changes without stale data.
- [x] 2.2 Isolate events/jobs failures and recover list initial-load, refresh, and pagination failures; verify same-run/query data retention, section/query-specific retry, and no stale data after identity changes.
- [x] 2.3 Explain one-at-a-time, rejected-not-queued submission behavior and show existing structured busy/readiness errors; verify UI tests cover launch guidance, pending-click prevention, and retry after executor completion.
- [x] 2.4 Handle uncertain launch responses without automatic resubmission; verify a transport-failure test settles loading, advises checking Runs before a deliberate retry, and does not issue another launch request.
- [x] 2.5 Refresh the current Runs query from the uncertain-launch Check Runs action and reject malformed list/detail payloads, including consumed nested input fields, before rendering; verify the refresh callback and malformed-shape regressions.
- [x] 2.6 Keep the pending launch owned until settlement so Escape or backdrop dismissal cannot reset duplicate-submission protection; verify in-flight dismissal and no second launch.

## 3. Runs-list performance investigation

- [x] 3.1 Measure the existing paginated Runs-list request using recorded representative local data and identify any avoidable work that materially contributes; record workload, timings, and remaining uncertainty without an unsupported SLO.
- [x] 3.2 If measurements justify a practical low-complexity optimization, change only that work and verify focused tests plus before/after measurements preserve filtering, ordering, pagination, status, counts, and summary metadata; otherwise record the evidence and stop without speculative changes.

## 4. Local workflow verification

- [x] 4.1 Exercise accepted New Run submission through the Runs list and Run Details in FitCV Local; verify selected profile/input context, accepted run identity, visible progress, and persisted state.
- [x] 4.2 Reproduce onboarding-incomplete reads, busy and competing submissions, setup-readiness rejection, uncertain submission response, and run-list transport failure; record observed outcomes and leave any unproven transport cause unattributed.

## 5. Explicit onboarding reads and Runs diagnostics

- [x] 5.1 Keep pre-onboarding GET exemptions limited to the setup-related scan, tracked-company, company-catalog, bookmark, and synonym read routes; verify unrelated synonym paths redirect and guarded writes remain rejected.
- [x] 5.2 Classify Runs-list HTTP failures, network failures, and malformed or redirected success responses separately, including invalid list envelopes/rows; validate displayed error codes, show safe path/time diagnostics without query values, and do not label a status-200 response as an HTTP error.
- [x] 5.3 Verify the onboarding route behavior and Runs diagnostics with focused backend and frontend regression tests, then run frontend typecheck.
- [x] 5.4 Validate the updated OpenSpec change against its implementation and scenarios.
- [x] 5.5 Classify invalid successful Runs-list payloads as response failures, ignore unsafe diagnostic codes without losing HTTP status/retry UI, and cover all explicitly allowed pre-onboarding read routes with focused regression tests.
- [x] 5.6 Preserve HTTP 4xx/5xx classification when the API error code matches a response-format code; verify through the real API client response path.

## Verification Evidence

- Backend: `py -m pytest -q tests/test_fitcv_cp/test_app.py tests/test_fitcv_cp/test_local_app.py tests/test_fitcv_cp/test_sqlite_store.py` — 885 passed, including SQLite reconciliation failure mapping, complete staging cleanup on busy replay, and legacy settings debug-bundle availability. The accepted-upload integration regression uses the real local API, SQLite persistence, and executor admission, with pipeline execution stubbed to avoid provider calls; it verifies the accepted run in Runs and Run Details, queued progress, selected profile provenance, and uploaded job context.
- Frontend: `npm run typecheck` — passed; `npm test -- --run` — 33 files and 451 tests passed. These include malformed run display/input payload rejection and in-flight submission protection through dismissal/reopen, alongside selected-profile/input submission, uncertain-response recovery, and list/detail retry states.
- Follow-up regression checks: `uv run pytest -q tests/test_fitcv_cp/test_app.py::test_local_run_reads_keep_json_responses_while_onboarding_is_incomplete tests/test_fitcv_cp/test_app.py::test_local_bookmarks_are_readable_while_onboarding_is_incomplete tests/test_fitcv_cp/test_app.py::test_local_persisted_run_detail_events_and_jobs_are_readable_during_onboarding` — 3 passed; `npm test -- --run src/test/runs.test.ts src/test/runs-list.test.tsx src/test/api-client.test.ts` — 3 files, 61 tests passed; `npm run typecheck` — passed.
- Final-review regressions: `uv run pytest -q tests/test_fitcv_cp/test_app.py::test_local_bookmarks_are_readable_while_onboarding_is_incomplete` — 1 passed, covering each allowlisted GET family; `npm test -- --run src/test/runs.test.ts src/test/runs-list.test.tsx src/test/api-client.test.ts` — 3 files, 65 tests passed; `npm run typecheck` — passed.
- Final-review follow-up: `npm test -- --run src/test/runs.test.ts src/test/runs-list.test.tsx src/test/api-client.test.ts` — 3 files, 66 tests passed; includes an actual mocked HTTP 503 ApiClient response carrying a reserved response code; `npm run typecheck` — passed.
- OpenSpec: `openspec validate stabilize-local-runs-experience --strict --json` — passed (1 change, 0 validation issues); the added route and diagnostics scenarios were checked against implementation and focused regressions.
- `git diff --check` — passed.
- Performance evidence and limits are recorded in `design.md`; results are from the actual local two-run SQLite snapshot and are not an SLO.
- Live app note: the existing backend process was not restarted with the integrated source; the acceptance regression exercises the current source through FastAPI `TestClient`. No real pipeline/provider call was made.
