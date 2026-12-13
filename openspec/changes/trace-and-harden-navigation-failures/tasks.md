# Tasks

## 1. Reconcile source and capture the live failure path

- [x] 1.1 Reconcile the current branch and uncommitted changes with reviewed commit `5104a3ca831e094089a2a5f5ed95e9ebdb74318e` and the completed `stabilize-local-runs-experience` change; record which route/client behavior is already present before editing, verified by a concise source/diff inventory.
- [x] 1.2 Reproduce navigation through Scans, pipeline Settings, Candidate Profiles, and Runs in development and packaged modes; capture browser network evidence, Vite/backend logs, and listener-owning PID at the failure timestamp, and record route, status or rejection, timing, and exception class without private payloads.
- [x] 1.3 Compare direct-backend with same-origin Vite-proxied requests in development, and probe the packaged direct loopback path independently; trace each failure through its caller, listener owner, route, and storage call, and leave proxy/backend/browser attribution unresolved unless synchronized evidence supports it.

## 2. Make SQLite recovery safe for active requests

- [x] 2.1 Add focused failing tests for recoverable SQLite errors during settings reads, asserting the database, WAL, and SHM files remain in place and the read does not silently return empty settings; verify the tests fail against the current behavior.
- [x] 2.2 Change the smallest existing settings-store path so a request reports the recoverable error without relocating the active database family; if repair is still needed, route it through an existing exclusive runtime ownership boundary, verified by tests that preserve the original database family and block concurrent use.
- [x] 2.3 Run the settings-store SQLite regressions and document the recovery trigger, preserved files, and recovery outcome without including database contents; verify all focused tests pass.

## 3. Return structured read failures

- [x] 3.1 Add focused API tests for transient storage exceptions on Scans, Settings, and Candidate Profile reads; assert a safe retryable structured 5xx response while validation, conflict, and not-found cases retain their existing statuses.
- [x] 3.2 Map only recognized transient storage failures at the affected read boundaries using the existing Runs error conventions; verify responses contain no raw exception or private data and preserve validation/not-found behavior.
- [x] 3.3 Add or reuse a safe request correlation identifier in API responses and backend failure logs; verify the same identifier can be matched across a test request without logging query values, bodies, or credentials.

## 4. Preserve accurate browser failure classifications

- [x] 4.1 Add frontend regressions for HTTP 500/503 responses, rejected fetches, response-stream failures, and intentional aborts across the shared client and affected page callers; verify each is classified distinctly and cancellation does not replace current page state.
- [x] 4.2 Update only the callers whose tests expose incorrect transport, cancellation, or HTTP classification; preserve explicit retry behavior and verify no automatic retry or uncertain write resubmission is introduced.
- [x] 4.3 Update user-facing/API documentation for the error categories and safe diagnostic fields; verify documented statuses and retry guidance match the implementation.

## 5. Preserve server process and socket ownership

- [x] 5.1 Add launcher-script regression cases for an unrelated process occupying the configured port, a FitCV-owned listener, and PowerShell PID-variable handling; verify the tests prove an unowned listener is never terminated.
- [x] 5.2 Update development start/stop supervision to track the launched FitCV server, use its configured port, shut down gracefully, and force-stop only after bounded wait and renewed ownership verification; verify the launcher-script regressions pass.
- [x] 5.3 Add a packaged-startup regression proving runtime URL metadata and browser launch wait until the HTTP server is ready; verify the app can serve the readiness request before the URL is published.
- [x] 5.4 Update local launch/shutdown documentation with listener ownership, readiness, and recovery behavior; verify the documented commands and lifecycle match the implementation.

## 6. Verify cross-page behavior

- [x] 6.1 Run focused backend, frontend, and launcher-script tests plus project-native verification commands for changed areas; record exact commands and results in the change artifacts.
- [x] 6.2 Repeat live navigation in development and packaged modes and correlate each request to browser, proxy, backend, and listener-owner evidence; verify each original symptom is either resolved with evidence or remains explicitly unresolved at the last observed failure boundary.
- [x] 6.3 Run `openspec validate trace-and-harden-navigation-failures --strict --json` and verify all scenarios and implemented behavior agree; record remaining blockers or evidence limitations.

## 7. Resolve independent review findings

- [x] 7.1 Quote the backend launcher and Vite entry point passed through `Start-Process`; verify paths containing spaces remain single arguments.
- [x] 7.2 Require the exact Vite entry point or exact backend launcher parent chain for listener ownership; verify PATH-resolved Python is accepted and similarly named sibling checkouts are rejected.
- [x] 7.3 Run the source server through a Uvicorn owner that binds `/local/system/shutdown` to `should_exit`; verify the server exits through the graceful path.
- [x] 7.4 Stop request-time settings writes from rotating SQLite database, WAL, or SHM files; return a structured retryable storage response for recognized storage errors and verify a live connection remains usable.
- [x] 7.5 Return a failure status when packaged startup never reaches HTTP readiness; verify metadata and browser launch remain suppressed.
- [x] 7.6 Generate a safe request ID in the browser, forward it through Vite, retain it on transport errors, and accept it in backend logs/responses; verify logs omit query values and raw error messages.
- [x] 7.7 Rerun focused backend/frontend tests, PowerShell parsing, and strict OpenSpec validation after the review fixes; record results.
