# Design

## Context

See `proposal.md` for the incident and evidence limits. At reviewed commit `5e3103853ad5414ed02ee5ae0091fbde8052b9dd`, the representative Runs request succeeded during reproduction, while the screenshots did not include its failing request or server traceback. The review identifies data-dependent conversion and reconciliation paths worth investigating, but does not establish that either caused the incident. Existing client errors already retain HTTP status and API error code; the Runs view currently presents a user-facing message and retry action.

## Goals / Non-Goals

**Goals:**
- Make the next Runs-list failure attributable to an HTTP response or a transport failure with minimal, privacy-safe diagnostics.
- Preserve existing retryable storage-error behavior and truthful run state.
- Use captured runtime evidence to target any backend correction and add a focused regression for the demonstrated failure.

**Non-Goals:**
- Claim a root cause without the failing request and corresponding backend/proxy evidence.
- Add a monitoring service, request queue, cache, new retry framework, or broad exception-swallowing behavior.
- Change polling intervals, SQLite timeouts, or status/count semantics without measured evidence.

## Decisions

1. **Reuse the existing client error and failure state.** Make HTTP, malformed-response, and transport distinctions plus safe request method/path/time available through the existing Runs error diagnostics. HTTP failures may include status and machine-readable code; transport failures have no invented response status. Keep the existing retry button and friendly message. Do not retain response bodies, query values, or candidate/job content in diagnostics.

   *Alternative considered:* add a separate telemetry endpoint or persistent incident store. Rejected because the existing browser diagnostics and backend logs can provide the evidence needed for this personal-use workflow.

2. **Keep storage failures and unexpected projection failures distinct.** Preserve retryable structured handling for `sqlite3.Error`. Focused regressions reproduce unsupported persisted run/stage statuses and an unexpected reconciliation exception; return a truthful failed request, keep the affected run/field and traceback in backend logs, and preserve the malformed persisted value for repair. Do not invent status/counts, silently omit a run, or catch unrelated exceptions broadly. These controlled reproductions do not establish the historical incident's cause.

   *Alternative considered:* globally catch conversion/programming errors and turn them into a generic success or empty list. Rejected because that would hide data corruption and misrepresent the Runs result.

3. **Require incident evidence before unrelated performance changes.** Capture the request path, response status/body content type when present, matching backend traceback, Vite proxy output, run lifecycle state, runtime revision, and database location on the next occurrence. Keep polling and SQLite timeout/retry behavior unchanged unless measurements tie them to the failure.

   *Alternative considered:* increase timeouts or reduce polling preemptively. Rejected because the captured review does not prove ordinary SQLite locking caused an HTTP 500, and those changes could increase latency without addressing the failure.

## Risks / Trade-offs

- **Diagnostics can expose private query data** → Record only the route path and safe error metadata; exclude query values, response bodies, and candidate/job content.
- **The historical failure may not recur during local diagnosis** → Preserve the uncertainty and leave speculative backend hardening out; use the documented evidence checklist when it recurs.
- **A malformed persisted value may prevent a complete list projection** → Prefer a truthful failed request with a useful trace over fabricated status, counts, or partial results.

## Migration Plan

No database migration or operational service is planned. Add diagnostics and focused coverage using existing request/error/logging paths. If a data-conversion defect is confirmed, correct only that path and verify both valid historical rows and the malformed-value regression. Rollback removes the added diagnostics or narrow correction without changing persisted records.

## Verification Evidence

Controlled `TestClient` requests to `GET /runs?view=all&date_range=all` against temporary SQLite databases reproduce unsupported persisted run and job-stage statuses as HTTP 500 JSON errors (`run_data_invalid`). The response contains no partial `data` and does not echo the unsupported value; backend logs include the run ID, field, and traceback. An injected non-storage reconciliation exception produces `run_reconciliation_failed` with traceback and leaves the stored run queued. An injected SQLite read error remains retryable HTTP 503 (`run_storage_unavailable`). These are controlled equivalents in the current checkout; no live Vite proxy trace, runtime database, or matching historical screenshot request was available, so the historical incident cause remains unverified.
