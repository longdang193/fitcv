# Design

## Context

See `proposal.md` for the motivation and evidence limits. The captured review reports that the derived review currently renders the full baseline evidence list within each claim and that editing deep-copies the document before updating state. Review GETs also return full resources, and PATCH processing serializes the whole snapshot; those are linear-size costs and may contribute, but the review did not measure them. The literal “Failed to fetch” message does not identify which runtime component failed to provide an HTTP response.

## Goals / Non-Goals

**Goals:**

- Keep the number of mounted evidence choices bounded by the currently active claim review interaction.
- Keep edits localized while retaining the existing claim/evidence identifier contract and save behavior.
- Preserve a retry path and distinguish pre-response transport errors from HTTP errors without assigning an unsupported cause.
- Use a representative large-profile regression and existing browser/network and application logs to measure the relevant paths.

**Non-Goals:**

- Add a new API, data model, retrieval system, cache, telemetry service, retry framework, or workflow stage.
- Change derived-claim inference, evidence validity, persistence semantics, or baseline/derived endpoint compatibility.
- Preemptively optimize backend serialization, change timeouts, or attribute “Failed to fetch” to profile size, the application server, or a proxy without measurements.

## Decisions

1. **Open the full evidence catalogue only for the claim being edited.** Keep each claim's selected evidence references visible and source-traceable; expose the available baseline evidence through an on-demand picker for that claim. Avoid mounting a duplicate complete selector for every claim. A set-based membership check may be used for the active claim's selected IDs, but it does not replace bounding the rendered list.

   *Alternative considered:* retain every checkbox and only change its container height or scroll behavior. Rejected because a scroll box does not prevent React and the browser from creating the full claims-by-evidence element tree.

2. **Update the edited claim without cloning/rebuilding unrelated review state on each keystroke.** Preserve the existing review resource, pending-operation normalization, optimistic edits, and save semantics. Keep unrelated claims and their evidence controls stable when one claim changes.

   *Alternative considered:* replace the review state and persistence contract. Rejected because the reported hot path is in UI rendering/editing and no backend contract change is established as necessary.

3. **Reuse existing request error and retry handling.** A failure with no HTTP response is presented as a retryable connectivity problem; an HTTP error retains its available status or safe API message. Do not invent a status or a specific failed component. If the incident recurs, use the existing browser Network panel and application logs to correlate request outcome with server behavior; collect no profile content for diagnostics.

   *Alternative considered:* add a telemetry endpoint, persistent incident record, or custom retry layer. Rejected because runtime attribution can be attempted with existing tools and the added infrastructure is disproportionate for this personal-use application.

4. **Measure payload and persistence costs separately from DOM work.** Use a controlled fixture varying claim count, baseline evidence count, and references per claim. First verify that rendering and a single-claim edit no longer scale with a duplicated claim-by-evidence catalogue. Measure GET bytes/latency and PATCH duration only to decide whether existing backend serialization warrants a separate focused change.

   *Alternative considered:* immediately add pagination/projection endpoints or refactor SQLite persistence. Rejected until measurement shows those costs materially affect the observed interaction.

## Risks / Trade-offs

- **An on-demand picker adds one interaction to changing references** → Keep selected references visible on each claim and make the picker easy to open and close.
- **Localized state updates can lose pending edits if they bypass existing normalization** → Exercise add, remove, reorder/replace, save, reload, and revision-conflict recovery in focused tests.
- **A smaller DOM may not resolve a transport failure** → Preserve the distinction between UI performance and an unobserved request failure; gather request status and matching application logs if it recurs.
- **Large review payloads may remain costly** → Measure existing endpoints after the UI change and scope any demonstrated backend bottleneck separately.

## Migration Plan

No schema or persisted-data migration is expected. Keep API routes and stored evidence references compatible. Roll back the component-level picker and update changes without modifying existing profile records.
