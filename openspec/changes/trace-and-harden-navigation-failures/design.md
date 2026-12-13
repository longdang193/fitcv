# Design

## Context

See `proposal.md` for the incident report and uncertainty. At reviewed commit `5104a3ca831e094089a2a5f5ed95e9ebdb74318e`, the shared frontend client preserves non-2xx HTTP responses as `ApiClientError`, while a rejected fetch or response-body operation remains a native error. Runs diagnostics derive their category from these error types. The Scans wrapper maps selected application errors but lets SQLite errors escape; the pipeline-settings GET only maps validation errors. The settings store can move the database, WAL, and SHM files after a recoverable SQLite error during a settings read. These are source-level failure paths; the incident’s actual request trace is not available.

The follow-up review reports that the pinned Vite configuration maps the affected API prefixes to the configured backend target, but static inspection cannot show whether a proxy connection failed at incident time. The same review reports possible lifecycle weaknesses: development scripts may terminate processes without establishing listener ownership, and packaged startup may publish/open the runtime URL before Uvicorn is ready. Packaged mode connects directly to its loopback listener and does not use Vite; ordinary list reads do not invoke the reviewed explicit shutdown route. These are review-reported source leads, not incident attribution.

The repository already has request lifecycle, error display, API client, SQLite, server launch, and script test seams. Implementation must reconcile the current working tree and the completed `stabilize-local-runs-experience` change before editing shared callers or launch scripts, because both include nearby work and the reviewed revision may differ from the current source.

## Goals / Non-Goals

**Goals:**

- Establish whether each observed failure is an HTTP response, an application error, a proxy/backend transport failure, or intentional cancellation.
- Prevent a page read from relocating a SQLite database family while the local runtime may still be using it.
- Convert recognized transient storage failures at affected read endpoints to safe, structured errors without changing validation or not-found semantics.
- Keep startup metadata/browser launch behind HTTP readiness and stop only a listener verified as owned by the FitCV instance.
- Use existing UI/API mechanisms for accurate classification and safe correlation, adding only the smallest missing seam.

**Non-Goals:**

- Assert that SQLite recovery, proxy connectivity, or navigation cancellation caused the screenshots without runtime evidence.
- Rewrite the Vite proxy when configuration remains consistent and no proxy-specific runtime error has been captured.
- Add automatic retries, a new proxy, a new database framework, or a general observability service.
- Log request bodies, candidate/profile contents, job contents, credentials, or search query values.

## Decisions

1. **Capture a live request trace before attributing the transport symptom.** Reproduce page navigation with browser network evidence and the existing Vite/backend logs. Record route, outcome/status, timing, exception class, and a correlation identifier when available. If no correlation identifier currently crosses the layers, add a minimal request identifier using existing middleware and response-header conventions. Compare direct backend and same-origin proxied requests only when the evidence requires it. This separates HTTP 500s from failures where no usable response reaches the client.

2. **Map storage failures narrowly at the API boundary.** Match the existing structured error conventions used by Runs. Translate only recognized transient storage exceptions to a retryable structured 5xx response; preserve request validation, conflicts, and missing-resource responses. Do not blanket-catch unknown exceptions as storage failures or expose exception messages to clients.

3. **Keep database-family recovery under exclusive runtime ownership.** A request-time read may report a database error, but it must not move database, WAL, or SHM files. Preserve the active family and return the structured failure. If repair remains necessary, perform it through an existing shutdown/startup or other exclusive-owner boundary, make a recoverable backup first, and record the result. Do not add a second database lock or recovery service unless current ownership code cannot provide exclusivity.

4. **Derive frontend classification from the actual outcome.** Use the HTTP response and status for `ApiClientError`; use rejected fetch/stream operations for transport errors; treat `AbortError` from an intentionally superseded view as cancellation. Preserve explicit retry controls and do not retry an uncertain request automatically. Keep path/time diagnostics safe and avoid claiming that a proxy failed unless a proxy-specific trace confirms it.

5. **Use focused regression evidence and the existing application.** Add tests first for the affected endpoint mappings, storage-family preservation, and UI classifications using existing test seams. Then run the live navigation probe and capture its request evidence. Do not add an SLO or performance optimization unless the captured evidence shows it is needed to address these failures.

6. **Compare development and packaged request paths.** In development, compare the direct backend request with the same-origin Vite path and record the listener-owning process at reproduction time. In packaged mode, test its direct loopback path independently. Vite configuration alone cannot establish or exclude a runtime proxy failure, and a packaged failure cannot be caused by Vite.

7. **Make server lifecycle ownership explicit.** Development stop logic must act on the launched FitCV server process, not a port occupant selected only by port or process-name matching. Packaged startup must wait until the HTTP server is ready before publishing runtime metadata or opening the browser. Preserve graceful shutdown and bound any force-stop fallback to a process whose ownership is reverified.

## Risks / Trade-offs

- [The intermittent failure may not recur during a probe] → Record the attempted paths, count, and available traces; leave the cause unresolved rather than infer success from a clean sample.
- [More explicit storage errors can make previously generic 500s retryable] → Limit mapping to recognized transient storage classes and test validation, conflict, and not-found behavior.
- [Removing request-time recovery may leave a damaged database unavailable until coordinated recovery] → Preserve the database family and surface a structured error; use the existing exclusive runtime boundary for repair rather than silently starting with empty settings.
- [Correlation metadata can leak request details if implemented broadly] → Record only method/path template, status or exception class, timestamp, and opaque request ID; exclude query values and payloads.
- [A lifecycle weakness may be real but unrelated to ordinary navigation] → Test process ownership and startup readiness separately, and link them to the reported error only if synchronized runtime evidence supports that link.
- [Force-stop protection can leave a stale FitCV process running] → Prefer the owned process handle and graceful shutdown, report unresolved ownership, and force-stop only after bounded wait plus ownership revalidation.

## Migration Plan

No schema migration is expected. Deploy the API error mapping, SQLite recovery, and process-lifecycle changes with their focused regressions. Verify database recovery and listener shutdown use exclusive, positively identified owners before enabling any file relocation or force-stop path; retain the pre-recovery database family so rollback can restore it. If live probe results identify a different transport cause, update the implementation tasks before changing the proxy or another unrelated layer.

## Open Questions

None. The post-change development and packaged navigation paths have both been exercised; the packaged probe used a fresh isolated data root and direct loopback listener.

## Implementation Evidence

### Development transport trace

The reviewed source revision was `5104a3ca831e094089a2a5f5ed95e9ebdb74318e`; the checkout already had unrelated uncommitted changes in the backend, frontend, launcher scripts, tests, and docs. Those changes were preserved. Before the proxy fix, browser requests through Vite reproduced both rejected fetches (`net::ERR_CONNECTION_RESET`) and empty HTTP 500 responses (`text/plain`, no Uvicorn `Server` header) on Runs, Candidate Profiles, and pipeline Settings. Successful proxied responses carried `Server: uvicorn`. Vite's captured proxy log reported `read ECONNRESET`.

The completed but unarchived `stabilize-local-runs-experience` change is present and all 21 of its tracked tasks are done. Its shared API client already preserves HTTP errors, fetch/response-body failures, and abort identity, and the Runs page already guards against stale query results. The source inventory before implementation also found that settings reads could still rotate SQLite files and return empty defaults on recoverable errors; the development stop script killed every listener on hard-coded port 8000; and packaged startup opened the browser before Uvicorn readiness. These are separate code paths from the confirmed Vite proxy reset.

The backend listener remained PID 32400 on port 8000 and the original Vite listener remained PID 4928 on port 5173. A separate Vite process using the same config reproduced the resets, so they were not tied to the original Vite process. Direct-backend probes completed successfully while the Vite-origin probes intermittently failed. Packaged-mode live navigation was not available during this trace; packaged direct-loopback readiness remains covered by its focused startup regression.

The runtime is Node v24.15.0. Its global HTTP agent enables keep-alive with a 5-second timeout; the backend's successful responses advertise `keep-alive: timeout=5`. This aligned idle-socket window matches the captured upstream `read ECONNRESET`. The Vite API proxy now uses an agent with keep-alive disabled, avoiding stale upstream socket reuse. In an isolated Vite instance with the change, browser fetches completed 30/30 for each of `/runs`, `/candidate-profiles`, and `/settings/pipeline` (90/90 total), with no 5xx, rejected fetch, or Vite proxy error.

After the live Vite config reloaded, an isolated browser context navigated Scans → pipeline Settings → Candidate Profiles → Runs. Each page had no visible alert, the browser console had zero errors, and the requests completing for those routes returned 200. Three in-flight requests were reported as `net::ERR_ABORTED` while moving to the next page; each route also completed a successful request, so these navigation cancellations did not replace page state or produce a visible error. After an idle interval longer than the 5-second backend keep-alive, five requests per route (Runs, Candidate Profiles, Scans, Settings) all returned 200 (20/20).

The Runs UI now describes this outcome as a network/transport failure instead of assuming every rejected fetch came from a proxy. The shared client already preserves HTTP errors, fetch rejection, response-body failures, and `AbortError` separately; existing regressions plus the new diagnostic-label test cover those cases. Retries remain explicit.

### Storage, API, and process-lifecycle verification

Settings reads now propagate SQLite errors without rotating or replacing the database, WAL, or SHM family. The focused SQLite regressions verify the original files remain present and that the read does not silently substitute empty settings. Recognized transient SQLite errors on Scans, Settings, and Candidate Profile reads return safe retryable structured 503 responses. Their logs contain the route template, opaque request ID, resource class, and SQLite exception class; regression assertions verify query values and raw exception text do not appear in responses or logs. Validation and not-found responses retain their existing statuses.

The development launcher reads configured ports, declines to stop unowned listeners, identifies Vite by its exact entry point, and identifies the backend through the exact `start_web.ps1` parent process. This supports both repository virtualenv and PATH-resolved Python without matching similarly named sibling checkouts. `start_web.ps1` runs `fitcv_cp.dev_server`, which connects `/local/system/shutdown` to Uvicorn's `should_exit`; a 409 caused by active work leaves the backend running. Forced termination follows a bounded wait and a renewed ownership check. Launcher arguments quote paths containing spaces. Both PowerShell scripts parsed successfully, and launcher regression tests cover exact ownership, argument quoting, and active-work rejection without touching the running manual-test app.

Packaged startup now waits for an HTTP readiness response before writing runtime metadata or opening the browser, returns a nonzero process status if readiness fails, and uses the same gate for recovery mode. A current Windows onedir bundle was built with the locked project dependencies into a temporary directory (57,972,718 bytes); the repository's existing `dist` and `build` directories were not changed. In a separate temporary `APPDATA` and `LOCALAPPDATA`, the packaged executable published its direct loopback URL only after readiness. The listener was verified as PID 23736 running that temporary `fitcv-local.exe` on port 63294. Browser navigation through Scans, pipeline Settings, Candidate Profiles, and Runs completed with HTTP 200 for each page's API requests and no browser console errors. The isolated runtime was stopped through its guarded shutdown route (HTTP 200), exited, and released the listener. The existing Vite/manual-test tab and processes were left running.

### Independent review follow-up

The single requested review cycle identified six implementation defects. The follow-up fixes quote launcher paths, use exact listener identity checks (including parent-process verification for PATH Python), connect the development shutdown callback to Uvicorn, stop write-time SQLite rotation, propagate packaged readiness failure as exit status 1, and share a validated request ID across browser diagnostics, Vite proxy logs, and backend responses/logs. Settings write failures now return the same safe retryable 503 contract as read failures. Focused regression tests cover each change; no replacement review cycle was started because the request capped the run at one cycle.

The first package build attempt used the machine-wide Python installation, which included an unrelated Logfire Pydantic plugin; the frozen executable then failed while that plugin tried to inspect frozen source code. That temporary executable was stopped. Rebuilding with `uv sync --frozen --python 3.13 --extra local --group build` excluded that ambient plugin and produced the successful probe bundle above.

### Verification commands

- `py -3.13 -m pytest tests/test_fitcv_cp/test_settings_store_sqlite.py tests/test_fitcv_cp/test_settings_store.py tests/test_fitcv_cp/test_app.py tests/test_fitcv_cp/test_local_app.py tests/test_fitcv_cp/test_local_dev_scripts.py -q` — 673 passed; two existing `websockets` deprecation warnings.
- `py -3.13 -m pytest tests/test_fitcv_cp/test_local_routes.py -q` — 44 passed. The fixture binds its temporary database before migration, stubs canonical config, and restores the process-global runtime so prior or following tests cannot redirect the migration to another database.
- `py -3.13 -m pytest tests/test_fitcv_local_packaging.py -q` — 7 passed.
- After the independent review fixes: `py -3.13 -m pytest -q tests/test_fitcv_cp/test_app.py tests/test_fitcv_cp/test_settings_store_sqlite.py tests/test_fitcv_cp/test_local_routes.py tests/test_fitcv_cp/test_local_app.py tests/test_fitcv_cp/test_local_dev_scripts.py tests/test_fitcv_cp/test_main.py tests/test_fitcv_cp/test_dev_server.py` — 724 passed; two existing `websockets` deprecation warnings.
- From `frontend`: `npm test -- src/test/api-client.test.ts src/test/runs.test.ts src/test/runs-list.test.tsx src/test/vite-proxy.test.ts` — 70 passed.
- After the independent review fixes, from `frontend`: `npm test` — 462 passed across 33 files; `npm run typecheck` — passed.
- From `frontend`: `npm run typecheck` — passed.
- From `frontend`: `npm run build` — passed; Vite reported the existing 622.36 kB minified bundle-size warning.
- PowerShell parser check for `start_fitcv_dev.ps1`, `stop_fitcv.ps1`, and `start_web.ps1` — passed.
- `openspec validate trace-and-harden-navigation-failures --strict --json` — passed; rerun after this task checklist update.
