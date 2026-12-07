# Design

## Context

The current event reader combines persisted events with filesystem journal events, may replay journal entries into SQLite, and applies the cursor after assembling the full event set. Run detail projection recomputes stage outcomes from stored results; job hydration reads CV blobs and may inspect draft artifacts. The Run Details page already has request identity, cancellation and single-flight polling mechanisms that should be retained.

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

1. **Use existing storage boundaries and persisted projections.** Use the existing lightweight run existence query and read-only SQLite connection support for ordinary reads. Reuse an already loaded normalized run for derived debug availability. Keep state repair, schema initialization and journal recovery at their existing startup, settlement or recovery boundaries; first confirm the actual supported recovery path before relocating any journal work. If the current code has no safe recovery boundary, keep that as a specific implementation question rather than silently dropping journal events or writing from a read endpoint.

   *Alternative considered:* retain read-time maintenance for convenience. Rejected because it makes page requests perform unrelated writes and work.

2. **Apply event cursor and limit in SQLite for persisted events.** Keep the existing `(recorded_at, event_id)` order and cursor identity/version validation, use the matching index, and fetch at most one extra persisted row to determine continuation. Preserve conflict/delivery diagnostics through a bounded or separately requested path as needed. Ensure the stored timestamp representation compares consistently with cursor timestamps before relying on SQL ordering.

   *Alternative considered:* continue merging and sorting complete event history in Python. Rejected because request cost grows with total history rather than page size.

3. **Keep run summaries authoritative without rebuilding documents on every request.** Prefer already persisted settled counters; for active runs use narrow queries/aggregates only where current persisted progress is insufficient. Retain the existing compatibility reconstruction for historical records or detected mismatches. Reuse the loaded run row for derived projections and remove queue reconciliation from ordinary GET handling while retaining the existing reconciliation at an appropriate startup or worker-settlement boundary.

   *Alternative considered:* replace existing run and result storage with a new summary store. Rejected as unnecessary migration and operational overhead.

4. **Separate listing metadata from artifact verification.** Job pages use persisted CV version/status/availability metadata and page-level selection data. Keep byte hashes, PDF proof validation and archive containment checks at persistence and download boundaries. Reuse data selected during pagination when hydrating the page instead of loading the same run payload again.

   *Alternative considered:* remove integrity checks from reads and downloads. Rejected because download correctness remains a trust boundary.

5. **Use existing backend metadata and frontend request ownership.** Return complete-population outcome totals with the jobs response, using the same outcome classifier as job rows. Retain single-flight polling and request cancellation/identity protection; refresh status and new events while active, refresh jobs when relevant result state changes, and stop periodic polling for settled runs. Load older Console history on demand. On background failure retain data only when its query identity still matches; provide retry for an initial failure.

   *Alternative considered:* increase polling intervals or drain pages less often without reducing endpoint cost. Rejected because it masks rather than removes avoidable work.

## Risks / Trade-offs

- **[Journal recovery currently depends on event reads]** Moving it without finding an existing recovery boundary could strand durable events. → Trace write, delivery and recovery paths first; preserve idempotent recovery and add direct boundary coverage before changing reads.
- **[Timestamp text formats may not sort chronologically]** SQL cursor filtering could omit or duplicate events. → Inspect persisted encodings and test equal timestamps, offsets, page boundaries and cursor round trips against the current ordering contract.
- **[Stored counters or availability metadata may be stale]** → Preserve mismatch detection or authoritative fallback where required; keep artifact downloads authoritative and test active, mixed and historical runs.
- **[Frontend requests can race after filters or run identity change]** → Retain request identity and cancellation guards and test same-query versus changed-query failures.
- **[Intermittent `Failed to fetch` may have another cause]** → Capture browser Network outcome and matching backend diagnostics when reproducing; report source-level workload improvements separately from transport-cause evidence.

## Migration Plan

1. Capture baseline timings and response sizes for the same existing small, large and active runs when runtime access permits; note unavailable cases.
2. Implement and test bounded run existence/detail and event reads, including journal recovery and cursor correctness.
3. Optimize jobs selection, counters and CV availability without changing ranking or download integrity semantics.
4. Update frontend refresh ownership and retry/data-retention behavior, then run focused API, storage and UI checks.
5. Compare the same endpoints and run fixtures after implementation; inspect browser/backend diagnostics for any reproduced connection failures.

No destructive data migration is planned. Rollback restores the prior read behavior while leaving persisted run and event records unchanged.
