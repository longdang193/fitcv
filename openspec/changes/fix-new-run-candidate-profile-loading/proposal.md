# Proposal

## Why

At commit `6acb6200329d9a472fb0675565bed058fa60c47d`, the Trigger New Run dialog can show both `Failed to fetch` and an empty-profile warning after its Candidate Profile request fails. The empty warning is not evidence that profiles are absent. The underlying request failure remains unbound, but the live collection request is slow and the source has an independently confirmed read-path defect: `query_candidate_profiles()` invokes full control-plane schema initialization, which opens a write transaction, then constructs every list item through per-profile resource queries.

## What Changes

- Diagnose the failed Candidate Profile request through the normal application entry point, recording the exact request result and relevant backend/SQLite startup evidence without exposing profile contents or changing stored profiles.
- Keep schema initialization and migration at application startup. Serve Candidate Profile collections through a read-only path that does not acquire a write transaction or perform unrelated maintenance.
- Return the summary metadata required by the Candidate Profile Catalog and Run selector without loading full profile JSON or issuing per-profile detail queries. Preserve the existing detailed profile endpoint and the collection's filtering, pagination, and capability behavior.
- Separate loading, successful non-empty, successful empty, and failed states in Trigger New Run. Show the empty warning only after a successful empty response.
- Provide a retry for profile loading that preserves the user's job-source and run-name inputs.
- Prevent obsolete or overlapping profile requests from overwriting the current dialog state; expose only profiles the backend marks `use_for_run`.
- Fix a demonstrated connection, startup, proxy, database, or response problem at its source if runtime evidence establishes one. Do not reset the database or require profile recreation.

## Capabilities

### New Capabilities

- `run-profile-selection`: Loading, presenting, retrying, and selecting Candidate Profiles for a new Run.

### Modified Capabilities

None. The repository has no existing registered specs; this change adds the focused behavior contract.

## Impact

- `frontend/src/features/runs/new-run-dialog.tsx` and its focused frontend tests.
- Existing `fetchProfiles` consumers, API client, and Candidate Profile capability types.
- `GET /candidate-profiles`, the SQLite-backed collection query, startup schema initialization, and focused API/store tests.
- Run launch remains on the existing endpoint and pipeline path. Candidate Profile records, revisions, and run history are preserved.

## Evidence and Limits

The review at the pinned commit found the dialog's catch path leaves `profiles` empty while rendering the empty state whenever loading ends. A live direct request and the Vite-proxied request both returned HTTP 200 for six usable profiles with matching profile/revision signatures; `/healthz` also returned 200. The response was 1,311,470 bytes and took 3.98 seconds direct and 4.44 seconds through Vite. The original browser `ERR_CONNECTION_RESET` still has no attributable request URL, and no lock wait was observed.

Source inspection at the pinned commit confirms `query_candidate_profiles()` calls `_ensure_control_plane_schema()` for each collection read. That routine uses `BEGIN IMMEDIATE` and performs schema and maintenance work. The collection then invokes the full profile resource builder for each row, causing per-profile SQL lookups and serializing large profile data. In a focused TestClient probe with six synthetic large profiles, changing the collection to omit detail reduced the response from 1,353,015 bytes to 3,585 bytes and elapsed time from 76.6 ms to 63.7 ms. These are isolated synthetic measurements, not live-database latency results. The code path and its unnecessary work are confirmed; their exact contribution to the original browser reset remains unverified. No database reset or profile recreation is indicated.
