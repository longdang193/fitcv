# Proposal

## Why

Users report intermittent `Internal Server Error` responses on Scans and Settings, and `Failed to fetch` on Candidate Profiles and Runs while navigating between pages. Reviews of commit `5104a3ca831e094089a2a5f5ed95e9ebdb74318e` identify conditional storage-error paths and a settings recovery risk; a follow-up review found no static Vite path mismatch, but reported possible development listener-ownership and packaged startup-readiness weaknesses. No review had incident-time runtime evidence, so the transport-failure cause remains unconfirmed.

This change will establish the actual failure path from browser request through the local proxy and backend, prevent unsafe request-time database recovery, and make backend and browser failure classes actionable without implying an unverified cause.

## What Changes

- Correlate a failed page request across browser, development proxy, and backend logs using existing request metadata or a minimal safe correlation field; capture status, route, timing, and exception class without logging profile, job, or query contents.
- Return consistent structured retryable server errors when read endpoints encounter recognized storage failures, while preserving validation and not-found responses.
- Remove SQLite database-family relocation from an ordinary settings read. Any recovery must be coordinated with the local database owner, preserve the original database family, and avoid moving files while requests or workers may hold connections.
- Keep HTTP responses, rejected fetches/response streams, and intentional request cancellation distinct in UI diagnostics. Retain explicit user retry and avoid automatic retries of requests whose outcome is uncertain.
- Reproduce navigation failures in development and packaged modes; compare direct-backend and Vite-proxied requests and correlate browser errors with proxy logs, backend logs, and the process that owns the listening socket before attributing a cause.
- Make development supervision stop only the FitCV-owned listener, and publish/open the packaged app URL only after the backend is ready to serve HTTP; verify both behaviors without terminating unowned processes.

## Capabilities

### New Capabilities

- `navigation-request-failures`: Page requests preserve and display accurate, safe failure classifications, and server read failures have a structured, diagnosable response contract.
- `sqlite-recovery-safety`: SQLite recovery preserves the active database family and coordinates recovery with the local runtime before relocating or replacing files.

### Modified Capabilities

None. The repository has no existing registered specs for these behaviors.

## Impact

- Backend routes and error handling in `src/fitcv_cp/app.py`, local SQLite settings handling in `src/fitcv_cp/settings_store.py`, development supervision in `start_fitcv_dev.ps1`, `start_web.ps1`, and `stop_fitcv.ps1`, and packaged startup in `src/fitcv_cp/local_app.py`.
- Frontend request classification in `frontend/src/lib/api-client.ts` and affected Scans, Settings, Candidate Profile, and Runs callers.
- Focused backend and frontend regression checks, plus a live navigation probe that records request metadata without persisting private profile or job content.
- No new service, retry subsystem, or database framework is proposed. The exact cause of the reported transport failures remains an investigation outcome, not a presumed fix target.
