# Design

## Context

See `proposal.md` for the observed failure and evidence limits. The Run dialog calls the existing `fetchProfiles` API and currently conflates request failure with successful empty results. The Candidate Profile Catalog already uses an `AbortController` and request identity to prevent stale results. The collection query at the pinned revision calls `_ensure_control_plane_schema()` on each read and builds each row through the full profile-resource helper, which performs per-profile lookups. The app already initializes the control-plane schema at startup, and `_sqlite_connection` supports read-only connections. Both current `fetchProfiles` consumers use summary metadata; detailed inspection uses the existing per-profile detail route.

## Goals / Non-Goals

**Goals:**
- Record the live request boundaries and distinguish observed latency from the unconfirmed original reset.
- Keep schema initialization and migration at startup, not in a collection read.
- Load collections through read-only, set-oriented metadata queries without full profile JSON or per-profile detail queries.
- Keep profile-loading UI state truthful and make transient failures recoverable.
- Preserve run form values and ignore results from stale profile requests.
- Use the backend's existing run-eligibility capability.

**Non-Goals:**
- Recreate, edit, archive, migrate, or reset Candidate Profiles or their storage.
- Add a new profile registry, readiness service, cache, or request framework.
- Change run generation or ranking behavior.

## Decisions

1. **Keep the original reset and the database read-path defect separate.** Current direct and Vite-proxied requests succeed, so the exact browser reset remains unbound. Source and response-size evidence independently confirm unnecessary schema initialization, a write transaction, full resource work, and per-profile SQL in the collection read. Fix those demonstrated inefficiencies without claiming they caused the original reset.
2. **Use the startup-owned schema lifecycle.** Confirm all supported app entry points initialize the database before serving requests. Collection reads use `_sqlite_connection(..., read_only=True)` and, if needed, `_require_control_plane_schema()` for compatibility checks. They do not invoke `_ensure_control_plane_schema()` or perform repair/migration work.
3. **Build the collection from summary metadata.** Reuse and minimally extend the existing lightweight profile-list query where it fits. Preserve the existing collection filters, ordering, pagination, aggregate counts, and capability semantics needed by the Catalog and Run selector. Avoid loading `profile_json` and avoid per-profile related-run or creation-attempt queries. Keep full profile data on the existing detail route; no new endpoint or service is needed.
4. **Represent profile loading as an explicit request state.** Keep loading, loaded, and failed outcomes distinct from the profile array. The empty state is derived only from a successful result with zero usable profiles. Retry repeats only profile loading and does not reset job source, file, scan selections, or run name.
5. **Reuse the existing cancellation pattern.** Give each load/retry a request identity and `AbortController`, abort on replacement or dialog close, and apply results only for the current request. Stabilize the optional scan-ID dependency so unrelated rerenders do not restart profile loading. This follows `CatalogView` without introducing a shared request abstraction.
6. **Use `capabilities.use_for_run` as the eligibility source.** Do not create a second frontend rule from lifecycle or creation status. Keep the existing run submission contract and selected profile identifier.

## Risks / Trade-offs

- [The original reset may not reproduce] → Preserve evidence from the successful health/profile requests and do not claim a backend root cause without a failed request or server exception.
- [A direct read may run before schema initialization in an unsupported entry point] → Audit supported startup/read entry points and preserve explicit schema compatibility failures; do not add initialization back to the read path.
- [Metadata projection could change Catalog actions or eligibility] → Test every `fetchProfiles` consumer and verify `use_for_run`, archive, restore, and delete capabilities against existing semantics; keep the detail API unchanged.
- [Read-only mode rejects an uninitialized database] → Keep schema setup in existing startup initialization and verify startup/migration paths separately.
- [Cancellation can hide the latest result if request identity is mishandled] → Test close/reopen and retry with requests completed in reverse order.
- [Filtering on `use_for_run` may reveal malformed collection records] → Treat missing capability as ineligible and verify the backend's normal successful profile response in tests.

## Migration Plan

No database migration is planned. Existing startup initialization continues to own schema setup. Keep Candidate Profile records, revisions, and run history unchanged. Roll back the UI and collection-read changes independently; the existing detail route remains the source for full profile data.
