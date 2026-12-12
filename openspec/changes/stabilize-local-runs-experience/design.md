# Design

## Context

FitCV Local uses one in-process executor. Its onboarding middleware permits selected setup reads and the Runs page/API while redirecting unrelated navigation; broad synonym-prefix matching could exempt unrelated paths. Run submission can be persisted before busy-executor rejection is surfaced. The frontend has separate run, events, jobs, and list requests whose failures need to remain isolated. See `proposal.md` for the confirmed symptoms and evidence limits.

## Goals / Non-Goals

**Goals:**
- Preserve available persisted-run reads and existing list response behavior across onboarding and transient request failures.
- Keep setup-related onboarding reads available through a narrow explicit allowlist, without opening unrelated paths or changing existing write handling.
- Show Runs-list diagnostics that distinguish HTTP, transport, and malformed-response failures without exposing request query values.
- Make local executor admission the boundary between rejected submissions and persisted run lifecycle records.
- Keep user retries explicit when submission acceptance is uncertain.
- Optimize run-list latency only when measurement establishes avoidable material work.

**Non-Goals:**
- Add parallel execution, a queue, distributed lock, service, workflow stage, state framework, or automatic launch retry.
- Add a new API error taxonomy or have the UI parse human-readable error strings.
- Change the shared API response handler solely to support Runs-list diagnostics.
- Set a latency SLO without representative evidence or attribute “Failed to fetch” to latency without proof.

## Decisions

1. **Separate API reads from page redirects.** Onboarding middleware should retain browser navigation behavior while allowing authorized read APIs to return available persisted data. Actual storage/API failures use the existing structured error envelope; run writes still use current readiness checks and do not create a record when blocked.

   *Alternative considered:* replace the onboarding redirect with a structured error for all run APIs. Rejected because it would leave persisted runs inaccessible even when their data can be read.

2. **Keep onboarding GET exemptions explicit.** Allow the existing scans, tracked-company, company-catalog, bookmarks, synonym suggestion and policy, synonym processing-run, and synonym backup-export reads needed by setup. Match the actual route families and exact singleton routes; unrelated prefixes continue to redirect, and guarded non-GET setup requests retain existing rejection behavior.

   *Alternative considered:* allow every path sharing a broad `/synonym-` prefix. Rejected because unrelated endpoints would bypass the onboarding redirect without a setup need.

3. **Make executor admission and run persistence one observable outcome.** Use the existing single-executor synchronization as the admission authority. A request that loses admission must not create a run record; only a request accepted into the normal local lifecycle may persist one. The active run may continue normal progress while a competing request is rejected. Reuse existing synchronization and persistence, without introducing a second lock or queue.

   *Alternative considered:* check `is_busy` before creating a run record. Rejected because two concurrent requests can both pass a separate check. Persisting first and leaving a failed or pending record is also rejected because it misrepresents a request that was never accepted.

4. **Use existing error identity and explicit user recovery.** Keep the current API error envelope and use its machine-readable code/status for busy and readiness UI behavior. For a transport failure that leaves acceptance unknown, settle the UI, direct the user to Runs to inspect persisted state, and require a deliberate user action before another submission. Do not retry automatically or create a new idempotency subsystem.

   *Alternative considered:* infer busy or readiness from display text, or automatically resubmit after transport failure. Rejected because text is unstable and a lost response does not prove that the server rejected the launch.

5. **Keep run subrequests independent and query-scoped.** Validate required run-detail fields at the response boundary. Failures for events, jobs, or list refreshes should leave valid same-run/same-query data visible with a scoped retry; when the requested run or list query changes, old data must not be presented as the new result. Reuse existing request identity and loading state rather than adding a second state model.

   *Alternative considered:* make one secondary request failure blank the complete Run Details page. Rejected because each response supplies independently useful content.

6. **Preserve list semantics and profile before optimization.** Keep existing filtering, ordering, pagination, status, counts, and summary metadata. Measure the existing request under recorded local data conditions. Change its work only if measurement identifies avoidable work that materially contributes to latency; if not, retain the implementation and record the evidence and uncertainty. Compare before and after only when a justified optimization is made.

   *Alternative considered:* require removal of particular data reads or an optimization regardless of the measured cause. Rejected because it may alter useful response semantics or create speculative complexity.

7. **Keep recovery and compatibility at existing boundaries.** Translate SQLite errors from Runs-list reads and reconciliation into the existing structured retryable API envelope. When local admission rejects before persistence, remove all staging owned by that request, including replay predecessor copies. Keep a pending launch owned until its response settles so dialog dismissal cannot reset duplicate-submission protection. Refresh the current Runs query from the existing Check Runs action, validate the run fields and nested source records consumed by list/detail rendering, and include legacy stage-artifact and settings aliases in the existing summary availability query.

   *Alternative considered:* add a new retry service, state layer, or broader response framework. Rejected because these failures can be handled by the existing API, request callback, SQLite projection, and error state.

8. **Classify Runs-list diagnostics at the feature boundary.** Use the existing API error object and response-format codes to distinguish HTTP 4xx/5xx errors, network failures, and malformed or redirected success responses, including invalid list envelopes and records. HTTP status determines HTTP failure classification before the error code is considered. Display only the fixed `/runs` path, status and a validated machine-readable code when they represent an HTTP failure, and occurrence time; leave shared response handling unchanged.

   *Alternative considered:* modify the shared API response handler or present every `ApiClientError` status as an HTTP error. Rejected because the shared handler affects many unrelated flows and a malformed success response can carry status 200 without being an HTTP failure.

## Local Measurement Evidence

On 2026-12-11, the existing paginated Runs-list query was measured against the actual local SQLite database, which contained two persisted runs, with `page_size=100` and `date_range=all`. Before the projection change, three direct `query_runs` calls took 2.125–2.175 seconds (median 2.161 seconds). A profile attributed about 1.34 seconds of a 1.96-second profiled call to hydrating compatibility JSON into full pipeline models, including parsing 868 JSON nodes; fetching the rows itself accounted for about 0.476 seconds. After changing only the list projection to select its summary fields, three calls took 0.554–0.569 seconds (median 0.567 seconds), about 74% below the measured median. The same updated code through FastAPI `TestClient` returned in 0.641–0.802 seconds.

These are local measurements of a two-run snapshot, not a general latency guarantee or an SLO. The already-running application server was not restarted with the updated backend, so the TestClient measurements validate the checked-out code and do not claim that the existing server process has loaded it. Browser transport failures remain a separate, unattributed symptom.

## Risks / Trade-offs

- **A busy state can change during concurrent submissions.** Let the existing synchronized executor admission decide the winner; test overlapping requests and durable records, not equality of a running record that may naturally progress.
- **A failed client response may follow an accepted request.** Keep the outcome visibly uncertain and ask the user to inspect Runs; never infer rejection or silently send again.
- **Allowing reads before onboarding exposes available local records before setup is complete.** Preserve existing local authorization boundaries and write-readiness checks.
- **Run-list latency may vary by data and machine.** Record workload and repeated request evidence; allow an evidence-backed no-change result and make no universal timing promise.

## Migration Plan

No persisted data migration is planned. Correct API routing and admission ordering, then harden existing frontend request boundaries. Verify the existing list contract and focused admission/read failure paths. Profile the same representative Runs-list request before and after only if an actionable optimization is justified. Rollback restores prior request behavior without changing stored run records.
