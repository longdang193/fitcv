# Tasks

## 1. Request diagnosis and scope

- [x] 1.1 Reproduce the profile-load failure through the normal source-mode app. Record `/healthz`, direct-backend and Vite-proxied collection results, response size/timing, and whether the original reset can be tied to the request. Current checks: `/healthz` returned 200; both `GET /candidate-profiles?view=active&page=1&page_size=50` requests returned 200 with six usable profiles and matching profile/revision signatures, 1,311,470 bytes, in 3.98 s direct and 4.44 s through Vite. No backend exception or lock wait was observed. The original browser reset remains unbound; no database cause is attributed to it.
- [x] 1.2 Keep the confirmed UI state regression covered. Final live check: six eligible profiles remained; direct and Vite-proxied responses had matching profile/revision signatures (SHA-256 `9AE570A7D783F78BBB3B4F746FFCD108A3930EDF8D061479F48AB326B0B9B5CE`). The original browser reset remains unbound.
- [x] 1.3 Audit all `fetchProfiles` consumers before changing the collection resource. Current consumers are Trigger New Run and Candidate Profile Catalog; both use summary metadata and capability fields, while full inspection uses the detail route. Preserve Catalog and Run behavior with API and frontend regression coverage; focused UI tests and collection/detail API regression coverage were added.

## 2. Candidate Profile collection read path

- [x] 2.1 Verify supported application entry points initialize/migrate the control-plane schema at startup before collection reads. Source audit confirms `main.build_app()`, packaged `local_app.main()`, and `worker_job` initialize the database before serving/executing; collection reads use the existing read-only schema compatibility check.
- [x] 2.2 Remove `_ensure_control_plane_schema()` from the collection read path and use the existing read-only SQLite connection support. Store/API regressions prove an initialized compatible database is read without schema initialization or writes; incompatible schemas fail without modification.
- [x] 2.3 Build collection rows from lightweight metadata using the existing list/query path where suitable. Preserve search, status, ordering, pagination, aggregate counts, and accurate `use_for_run`/archive/restore/delete capabilities. Avoid loading canonical profile JSON and avoid per-profile related-run or creation-attempt queries. Keep full profile data available from the existing detail route. Implementation uses a read-only aggregate query and one CTE-based page query; full detail remains on the existing detail route.
- [x] 2.4 Add focused store/API regressions for collection metadata, capability semantics, query behavior without N+1 detail reads, unchanged detail responses, and preserved profile/revision/run-history state. The focused backend collection/read-only suite and the 47 startup/store checks passed.
- [x] 2.5 Measure collection response bytes and latency before/after with the same test fixture, and measure the live source-mode endpoint after the updated backend is serving. Synthetic six-profile fixture: 1,353,015 B / 76.6 ms before; 3,585 B / 40.3 ms cold and 10.2 ms warm median after. Live endpoint: old-server proxy sample 1,311,470 B / 4.196 s; updated backend returned 3,860 B, with five direct samples at 0.529–0.644 s and five Vite samples at 0.524–0.551 s. No lock wait was observed.

## 3. Run dialog load states and retry

- [x] 3.1 Represent loading, successful usable profiles, successful empty results, and request failure distinctly. Render the empty warning only after a successful response with no `use_for_run` profile; add component tests for successful, empty, and failed requests.
- [x] 3.2 Add profile-load Retry that only reloads profiles and preserves uploaded jobs, source mode, selected scans, and run name; test failure followed by success and verify form values persist.

## 4. Request freshness and profile eligibility

- [x] 4.1 Reuse the Catalog's abort/request-identity pattern to avoid unstable-dependency reloads and ignore stale results after retry or dialog close; add out-of-order completion and reopen tests.
- [x] 4.2 Use only profiles with backend capability `use_for_run: true` and preserve the selected profile ID in submission; test false/missing capability exclusion and the selected ID reaching the existing run creation request.

## 5. Integrated verification

- [x] 5.1 Exercise normal run creation from the UI/API test boundary using an eligible fixture profile and job input. Verify the selected identity reaches run creation and profile records/revisions remain unchanged; run focused frontend tests/typecheck and applicable backend/API tests. UI multipart assertions cover selected profile ID; backend run creation fixtures and storage-state regressions passed.
- [x] 5.2 Run strict OpenSpec validation and `git diff --check`; confirm error, empty, recovery, stale-response, eligibility, read-only collection, detail, and run-start scenarios are covered. Do not claim the original network reset cause if it remains unbound. Strict validation and diff check passed; the original reset cause remains unbound.

## Workflow follow-up

- Archive after implementation verification and review are complete.
