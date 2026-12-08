# Design

## Context

The current event reader combines persisted events with filesystem journal events, may replay journal entries into SQLite, and applies an exclusive forward cursor after assembling the full event set. Run detail projection recomputes stage outcomes from stored results; job hydration reads CV blobs and may inspect draft artifacts. The Run Details page already has request identity, cancellation and single-flight polling mechanisms that should be retained. See [the run-details delta spec](specs/run-details/spec.md) for recent-page, backward-page, late-arrival, counter and artifact-hint behavior.

See [proposal.md](proposal.md) for the motivation and [the run-details delta spec](specs/run-details/spec.md) for externally visible requirements.

## Goals / Non-Goals

**Goals:**

- Bound ordinary read work to the requested summary, event page or job page.
- Preserve cursor ordering, journal durability, integrity diagnostics, historical compatibility, mixed outcome counts and authoritative download checks.
- Keep Run Details useful when queue services or transient network requests fail.
- Measure representative persisted-run endpoints when a usable local runtime is available.

**Non-Goals:**

- Attribute browser transport failures to backend latency without captured runtime evidence.
- Introduce caches, new services, a new persistence architecture, or a performance monitoring subsystem.
- Change ranking, CV generation, artifact acceptance or run lifecycle semantics.

## Decisions

1. **Keep reads read-only and make recovery ownership explicit.** Use the existing lightweight run existence query and read-only SQLite connection support for ordinary reads. Reuse an already loaded normalized run for derived debug availability. Ordinary event pages never create tables, replay events, commit, or delete journal files. Event recovery is an idempotent write operation invoked at application startup, on a later append for that process, at run settlement, and through `POST /runs/{run_id}/events/recover` when a read reports pending files. Failed recovery leaves the original journal intact and diagnosable. Orphan reconciliation is exposed by `POST /runs/{run_id}/reconcile`, invoked by the existing run-list path and by a throttled detail-view retry only after the existing orphan eligibility window; queue-provider errors preserve stored state.

   *Alternative considered:* retain read-time maintenance for convenience. Rejected because it makes page requests perform unrelated writes and work.

2. **Add recent and older pages without replacing the forward cursor.** Preserve the current default and version 1 cursor as an exclusive-after operation for existing consumers. Add `direction=before`: with no cursor it selects the latest bounded page; with a cursor it selects keys strictly earlier than the cursor. The query reads newest keys first, reverses only the bounded page for chronological display, and returns a before cursor from its oldest key when older events remain. Every non-empty page also returns `after_cursor` at its newest key; the frontend seeds active polling from this anchor and continues with the existing exclusive-after cursor, while `next_cursor` keeps its legacy meaning of another forward page being available. Retain accurate total-count and conflict metadata, and have the client refresh the recent window when recovery changes the event total; this discovers delayed events even when their timestamps precede the after cursor. Preserve storage-level delivery metadata behavior. Use the existing event-order index and `limit + 1`; validate exact tails, equal timestamps and cursor identity.

   *Alternative considered:* continue merging and sorting complete event history in Python. Rejected because request cost grows with total history rather than page size.

3. **Keep run summaries authoritative without rebuilding documents on every request.** Preserve the current result-evidence precedence: recompute from the established classifier when every job has current-stage evidence or the run is awaiting continuation; otherwise use stored progress counters. Preserve settled mismatch diagnostics and historical behavior. Reuse the loaded run row for derived projections. Remove queue checks from ordinary GET and polling, but keep the existing run-list reconciliation and use a separate throttled targeted reconciliation action from an active detail view after the established orphan eligibility window. A provider failure must not change the stored run status.

   *Alternative considered:* replace existing run and result storage with a new summary store. Rejected as unnecessary migration and operational overhead.

4. **Separate listing hints from authoritative artifact verification.** Preserve the current accepted-version selection (newest eligible generated/pdf-failed Markdown) separately from latest-generation status. Build list hints from stored lengths, checksums, proof state and available persisted artifact metadata, not content blobs. Persist draft-only ZIP availability through existing storage when artifacts are produced; for legacy jobs lacking such metadata use a bounded one-time compatibility fallback and retain visible download actions. Hints can be stale and are never proof: downloads continue to verify bytes, render proof and archive containment. Reuse page-selection context during hydration.

   *Alternative considered:* remove integrity checks from reads and downloads. Rejected because download correctness remains a trust boundary.

5. **Use backend aggregates and explicit frontend freshness signals.** Return complete-population outcome totals in `meta.cv_outcomes` using the existing merged CV stage fallback and classifier, independent of visible page filters. The aggregate contains the same mutually exclusive category counts as the frontend breakdown: total, passed, rejected, skipped, accepted, review-required, PDF-failed, failed, analysis-only and running. Jobs skipped at Ranking or Shortlisting without entering CV Generation count as skipped rather than running. Retain single-flight polling and request cancellation/identity protection. Prefer an existing result revision/change signal to invalidate jobs; if none covers content changes with unchanged counters, retain a conservative bounded refresh fallback. Keep final, paused, manual and reconciliation refreshes. Open Console at the recent page using `direction=before` without a cursor, use `direction=before` with a cursor for older pages, and preserve the default after cursor for active polling and existing clients. On same-query background failure retain data; on changed query do not show prior rows as current; provide retry for initial failure.

   *Alternative considered:* increase polling intervals or drain pages less often without reducing endpoint cost. Rejected because it masks rather than removes avoidable work.

## Risks / Trade-offs

- **[Journal fallback files can be stranded while a run is quiet]** → Retry from startup, subsequent process append, settlement and the explicit recovery action; failed attempts leave files intact and surface pending diagnostics. Test restart, active quiet periods, contention recovery, duplicate replay and delayed event ordering.
- **[Timestamp text formats may not sort chronologically]** SQL cursor filtering could omit or duplicate events. → Inspect persisted encodings and test equal timestamps, offsets, page boundaries and cursor round trips against the current ordering contract.
- **[Stored counters or availability metadata may be stale]** → Preserve evidence precedence and mismatch warnings, label listing availability as advisory, retain a compatibility path for older/draft-only artifacts, and keep downloads authoritative.
- **[Removing queue work from normal polling can delay orphan repair]** → Keep run-list reconciliation and add one throttled targeted check after the existing orphan age threshold; test an unavailable provider followed by recovery while details remains open.
- **[Late replay timestamps can precede a forward cursor]** → Compare the event total/recovery signal and refresh the recent window on newly recovered rows; test equal and earlier timestamps and deduplication.
- **[Frontend requests can race after filters or run identity change]** → Retain request identity and cancellation guards and test same-query versus changed-query failures.
- **[Intermittent `Failed to fetch` may have another cause]** → Capture browser Network outcome and matching backend diagnostics when reproducing; report source-level workload improvements separately from transport-cause evidence.

## Migration Plan

1. Capture baseline timings and response sizes for the same existing small, large and active runs when runtime access permits; note unavailable cases.
2. Implement and test read-only run detail/event pages, a targeted orphan-reconciliation operation, recent/older/forward event cursors, and explicit idempotent journal recovery.
3. Optimize jobs selection, counters and CV availability without changing ranking or download integrity semantics.
4. Update frontend refresh ownership and retry/data-retention behavior, then run focused API, storage and UI checks.
5. Compare the same endpoints and run fixtures after implementation; inspect browser/backend diagnostics for any reproduced connection failures.

No destructive data migration is planned. Rollback restores the prior read behavior while leaving persisted run and event records unchanged.
