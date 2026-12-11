# Tasks

## 1. Reproduce and bound the backend failure paths

- [x] 1.1 Add focused store/API regressions for unsupported persisted run status and current-stage status values; verify the Runs request fails truthfully, identifies the affected run/field in backend diagnostics, and does not return fabricated status/counts or silently omit the run.
- [x] 1.2 Exercise the Runs-list reconciliation failure path with injected storage and non-storage exceptions; verify SQLite failures retain the retryable 503 contract and unexpected exceptions retain useful trace context without being reported as success.
- [x] 1.3 Correct only the projection or reconciliation path demonstrated by the regressions; verify valid persisted statuses, existing legacy data, and the new failure case with the focused backend tests. If the suspected conversion path cannot be reproduced, record the test evidence and do not add speculative exception handling.

## 2. Add safe client-side failure diagnostics

- [x] 2.1 Expose method, route path, occurrence time, and available HTTP status/error code through the existing Runs failure diagnostics; verify HTTP errors and pre-response transport failures are distinguishable in focused frontend tests.
- [x] 2.2 Verify diagnostics omit response bodies, query values, and candidate/job content while preserving the existing user-facing retry action and friendly error message.

## 3. Verify the complete Runs request behavior

- [x] 3.1 Run focused backend and frontend regression suites; verify normal filtered/paginated Runs responses, retryable SQLite errors, projection failures, reconciliation failures, and transport failures match the spec.
- [x] 3.2 When the original failure recurs or a controlled equivalent is available, capture its request path, response status/content type, matching backend traceback, Vite proxy output, runtime revision, run lifecycle state, and database location; record whether evidence identifies a cause, without treating a successful reproduction as proof about the historical incident. Controlled `TestClient` equivalents and their limits are recorded in `design.md`; live proxy/runtime evidence remains unavailable.
