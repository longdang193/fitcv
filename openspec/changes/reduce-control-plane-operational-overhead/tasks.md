# Tasks

## 1. Characterize existing behavior and performance

- [x] 1.1 Inventory schema ensure/migration call sites, run-job filter and sort semantics, summary/detail consumers, lifecycle persistence sequences, duplicate storage definitions, and LLM client ownership; verify the inventory maps each finding to current callers and existing compatibility contracts.
- [x] 1.2 Add fixed-data storage benchmarks for representative run sizes and filtered pages, recording latency distributions, memory, rows/payload bytes read, SQLite statements, and write-lock duration; verify the report includes environment and workload details and labels all values as measured rather than estimated.
- [x] 1.3 Add characterization coverage for job page ordering, filters, full-population outcomes, historical/partial data, and compatibility reads; verify expected results against the current implementation before changing query behavior.

## 2. Bound schema and read-path work

- [x] 2.1 Move supported migrations, schema creation, seed, and backfill work to explicit database initialization and replace routine ensure calls with a cheap compatibility check; verify initialized writes execute no schema DDL and unsupported versions fail before processing.
- [x] 2.2 Add/backfill normalized query projections and implement database-side filtering, ordering, page boundaries, and grouped outcome counts; verify the active-run query applies page selection before detailed payload decoding and matches existing pages, filters, order, and totals across characterization and historical fixtures.
- [x] 2.3 Limit job-detail and CV availability reads to selected page rows; verify query tracing shows page-bounded hydration and ordinary listing neither selects PDF content blobs nor hashes PDF bytes.
- [x] 2.4 Add lightweight run summary and active-run existence reads while retaining explicit detail/export materialization; verify list and admission paths avoid compatibility payload decoding and historical detail/download behavior remains available.
- [x] 2.5 Keep the Console event route's routine reads bounded to the requested page and scalar metadata, omitting unused delivery payloads and full conflict materialization; verify exact cursor pages, event totals, conflict counts, pending-recovery visibility, and existing storage delivery compatibility.
- [x] 2.6 Make journal and conflict reads tolerate files removed by concurrent recovery without an HTTP 500, while retaining diagnostics for files that remain malformed; add deterministic race regression tests for disappearance between enumeration and read/stat.
- [x] 2.7 Reproduce or instrument one active Run Details refresh using existing browser Network and local server output; verify a transport rejection, HTTP 500, AbortError, and stale-response discard are distinguished, and record the precise server exception only if captured (do not infer causation from latency alone).

  Verification: submitted the requested profile and all 55 jobs through the live `/runs` upload path on an isolated SQLite database. Browser Network capture against the existing Vite server observed successful detail/jobs/events responses, superseded `net::ERR_ABORTED` requests, a reset/truncated event response, and an HTTP 500 on a proxied event poll. Uvicorn logged that same event route as 200; it did not log an application exception for the 500. Its captured disconnect exception was `asyncio.proactor_events._ProactorBasePipeTransport._call_connection_lost` raising `OSError: [WinError 10022] An invalid argument was supplied` after client disconnects. A fresh Vite instance on port 5174 returned 200 for all detail/jobs/events/reconcile calls; restarting the verified stale Vite process on port 5173 also removed the 500. The live browser then returned 200 for all these routes; superseded requests still reported `ERR_ABORTED`/reset but showed no UI error.

  Root cause and fix: `frontend/src/lib/api-client.ts` treated every `response.json()` rejection as malformed JSON, swallowing aborts and transport failures during response-body reads. It now wraps only `SyntaxError` as `invalid_json_response` and preserves abort/network errors for Run Details request-identity and transport handling. The real HTTP 500 remains distinguishable as an HTTP error. The `WinError 10022` was a Windows Proactor socket-close exception after a disconnected client, not an exception from the run detail/events handler. Added a regression test for body-read AbortError and TypeError transport failure. Verification: `npm --prefix frontend test -- src/test/api-client.test.ts` (9 passed); focused Run Details stale-response/non-JSON/network tests (2 passed, 53 skipped); live browser refresh after fix (all API routes 200, no alerts).

  Live probe outcome: the configured runtime and `.env` were used to submit the requested candidate profile with all 55 records from `data/jobs.2026-11-28-21.test.json` to an isolated SQLite database. The run reached terminal `succeeded` with `partial_completion=true`, 55 total, 15 passed/ranked, 5 blocked, 30 skipped outside final ranking, and 15 CV results (6 generated, 9 review-required); the API reported no run-level error or integrity warning. The five blocked records have `score_status=unscored`, which the pipeline maps to `ranking_unavailable`; no provider exception or retry diagnostic was persisted, so the specific upstream cause for those five scores is not established by this probe. This is a classified partial result, not evidence that the OpenSpec storage or transport criteria failed.

## 3. Reduce lifecycle write amplification

- [x] 3.1 Make normalized lifecycle state authoritative through a staged compatibility transition and add narrow status/progress/checkpoint updates; verify unrelated immutable artifact fields remain readable and are not rewritten by routine state changes.
- [x] 3.2 Batch stage snapshot writes and grouped stage aggregates within bounded transactions; verify idempotent retry, resume, cancellation, and partial completion preserve the existing lifecycle and checkpoint results.
- [x] 3.3 Update worker persistence callers to commit logically atomic transitions through one storage boundary; verify status, checkpoint, and stage evidence are consistent after success, interruption, retry, and continuation.

## 4. Reuse LLM transports safely

- [x] 4.1 Generalize the existing bounded transport for ranking, enrichment, and CV workflow adapters; verify mocked provider contract tests preserve routing, authentication boundaries, pacing, concurrency, timeout, retry classification, and response handling.
- [x] 4.2 Add scoped client leases and deferred disposal for active requests; verify concurrent eviction and scope shutdown never close an in-use client and all clients close after calls settle.
- [x] 4.3 Measure client creation and connection reuse under a fixed mocked multi-stage workload; verify resource bounds hold and record latency/resource changes without attributing provider inference time to transport reuse.

## 5. Remove duplicate storage ownership

- [x] 5.1 Identify duplicate module-level definitions and captured references, then remove only implementations proven unreachable; verify one authoritative definition remains for each operation and storage characterization coverage passes.
- [x] 5.2 Extract storage modules only after hot-path changes, retaining the existing façade and shared transaction primitives; verify imports, public callers, and storage behavior remain unchanged.

## 6. Verify integrated behavior and results

- [x] 6.1 Re-run the same fixed storage and transport benchmarks and compare distributions, memory, query counts, lock duration, and connection reuse to baseline; verify the report identifies regressions, inconclusive changes, and measured improvements separately.
- [x] 6.2 Run focused storage, API, worker lifecycle, migration, and provider contract suites; verify all preserved compatibility, replay, cancellation, pagination, aggregate, and transport contracts.
- [x] 6.3 Update the owning storage/runtime documentation with initialization, migration, pagination, transaction, and transport ownership boundaries; verify documented operational steps match the implemented entry points.
