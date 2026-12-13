# Design

## Context

See `proposal.md` for the motivation and `specs/` for the behavior contracts. The reviewed implementation stores operational state and compatibility payloads in SQLite, current job selection reconstructs run-wide state before slicing a page, and routine Console reads gather history-sized delivery, conflict, and journal metadata around a bounded event page. Event journal recovery can remove a file after another reader enumerates it. Worker persistence also crosses several storage operations around a lifecycle transition. LLM adapters do not all share the existing transport facility. The completed `optimize-run-details-loading` change owns cursor ordering, recovery triggers, advisory artifact listing, and ordinary Run Details reconciliation; this design preserves those contracts while closing the remaining query-cost and file-race gaps.

The reviews are static evidence at one commit. No production query plan, representative benchmark, or provider latency data was available. Establish baseline measurements before selecting data-model work or claiming an improvement.

## Goals / Non-Goals

**Goals:**

- Reduce work and lock duration in common run/job reads and writes as data volume grows.
- Keep live Run Details jobs and Console refreshes responsive as the run's jobs, events, and artifacts accumulate, without making each page request decode all historical payloads.
- Make concurrent journal cleanup safe for ordinary reads and recovery.
- Preserve existing result classification, ordering, counts, lifecycle transitions, replay behavior, compatibility reads, and provider semantics.
- Make storage and transport ownership explicit enough to prevent duplicate implementations and unsafe concurrent client disposal.
- Deliver improvements in measurable, reversible stages.

**Non-Goals:**

- Replace SQLite, introduce a service/cache/ORM, or add a new orchestration platform.
- Change ranking, filtering, CV decisions, stage order, provider pacing, retries, or output quality.
- Replace the established event cursor, recovery-trigger, run-list reconciliation, or CV artifact availability contracts owned by the completed Run Details change.
- Perform a large mechanical module split before the hot paths and duplicated definitions are understood.

## Decisions

### Establish representative baselines before optimization

Create repeatable local workloads with fixed synthetic or controlled records and mocked LLM responses. Measure job-list p50/p95 latency, peak memory, rows and payload bytes read, SQLite statement count, write-lock duration, stage snapshot duration, and transport client creation/connection reuse. Include small, medium, and large run sizes and filtered as well as unfiltered pages. Record the environment and compare the same workload before and after each phase. Do not treat static estimates as measured gains.

### Make schema readiness explicit and cheap on routine paths

Inventory callers of schema ensure/migration helpers. Retain one explicit initialization path that validates database version, applies supported migrations and backfills, and refuses incompatible databases. Replace routine ensure calls with a cheap version/compatibility assertion that performs no DDL or seed work. Initialization must complete before worker or API operations can use the database. Keep migration work outside application mutations so it cannot silently extend their write locks.

### Move job filtering and page boundaries to persisted query data

First map each current filter, sort key, result bucket, score, title search, and aggregate to its authoritative source and document exact current semantics. Make frequently queried values available through normalized columns or transactionally maintained projections. Apply the requested order and LIMIT/OFFSET or a stable keyset boundary in SQLite, then hydrate only the returned IDs. Compute full-population outcome totals with grouped SQL over authoritative normalized evidence; do not infer that totals are page-local. Read availability metadata for page rows only and keep PDF bytes out of list paths.

Projection migration must support existing databases: add versioned migrations, deterministic backfill, validation against the existing implementation on fixtures, and a rollback-safe dual-read period where needed. Retain a bounded compatibility fallback only when a specific historical representation cannot yet be projected. Remove fallback paths after persisted historical data has been covered.

### Keep Console polling page-bounded and race-safe

Keep the existing event cursor and explicit recovery lifecycle. For the UI read path, fetch only the requested event page and scalar totals needed by the response; do not materialize event-delivery rows that the route does not return or every conflict payload just to count conflicts. Keep pending-recovery visibility, and inspect/replay journal data only through the existing recovery triggers. When a journal or conflict file vanishes between enumeration and read/stat, treat `FileNotFoundError` as a concurrent recovery outcome; still retain diagnostics for files that remain present but are malformed. Do not add a lock service, new journal format, or another recovery worker.

### Distinguish workload from incident evidence

Preserve the existing distinction between browser transport rejection, an HTTP error response, intentional abort, and discarded stale response. Use browser Network outcomes and local server exception output to investigate a reproduced failure; query latency alone is a contributing bottleneck, not proof of the cause of a transport reset or a specific 500. Avoid a new telemetry or retry subsystem.

### Separate operational summaries from compatibility materialization

Introduce explicit summary and detail read paths. Summary queries select only lifecycle, identity, timestamps, counters, names and other fields consumed by list/admission/recovery callers. Detail/export paths may materialize compatibility JSON and immutable artifacts when requested. Preserve old records and downloads while moving operational writes toward normalized authoritative fields. Use a staged transition: characterize readers, add normalized reads, stop rewriting unrelated compatibility payloads, then remove obsolete write paths only after compatibility coverage is proven.

### Persist one logical lifecycle transition with bounded writes

Map worker transitions that currently call separate status, progress/checkpoint and snapshot operations. Add a storage unit-of-work boundary for values that must become visible together. Prepare serialization and artifacts before opening the write transaction; never hold `BEGIN IMMEDIATE` across provider calls, file generation or other slow work. For stage snapshots, construct desired rows once, use batched upserts, and compute stage aggregates with one grouped query. Preserve per-stage idempotency keys and ensure retry/continue paths can distinguish an already persisted result from a new one.

### Remove shadowed implementations before module extraction

Build an inventory of duplicate module-level function definitions and identify the effective definition, import-time references, behavioral differences and callers. Use characterization evidence before deleting an earlier definition; do not assume every shadowed body is dead if code calls it through captured references or tests. After one authoritative implementation remains, extract by stable storage domains behind the existing public façade and shared connection/transaction primitives. Keep the extraction incremental and behavior-neutral.

### Scope shared LLM transports to active work

Generalize the existing bounded transport facility instead of adding another networking dependency. Use a run- or worker-owned scope keyed by provider and relevant connection configuration. Each call obtains and releases a lease. Pool eviction marks a client for disposal but waits until active leases reach zero; scope shutdown prevents new leases and closes clients after in-flight calls settle. Keep provider adapters' authentication, routing, request limits, timeouts and retry classifications unchanged. Add safe fallback ownership for adapters that cannot use a shared client.

## Risks / Trade-offs

- [Derived query projections can drift from source evidence] → Update source rows and projections atomically, backfill deterministically, compare old/new query results on representative fixtures, and retain reconciliation diagnostics during rollout.
- [Concurrent recovery removes a file during diagnostics] → Treat only confirmed disappearance as benign, avoid an unguarded second `stat()`, and preserve diagnostics for present malformed files; cover both journal and conflict directories with deterministic race tests.
- [A bounded event page still triggers history-sized metadata work] → Verify the UI route does not materialize unused deliveries or conflict payloads and retains accurate scalar counts and pending-recovery information.
- [Schema work moved to startup can make startup fail where it previously appeared to succeed] → Report the incompatible version and migration failure clearly, keep backups before destructive migrations, and test initialization against supported historical schemas.
- [Narrow writes can omit fields previously refreshed by full snapshot serialization] → Inventory every reader and transition field, keep compatibility materialization at explicit boundaries, and add round-trip/continuation coverage before disabling legacy writes.
- [Combining transitions can enlarge write transactions or alter cancellation timing] → Keep provider/file work outside transactions, batch only one bounded stage transition, and exercise pause, cancel, retry and resume boundaries.
- [Bulk persistence or SQL aggregate semantics can change historical counts/order] → Compare outputs with the current implementation over fixed fixtures including legacy and partial records before switching reads.
- [Shared client disposal can interrupt concurrent provider requests] → Use leases/reference counts and concurrency tests; never dispose an in-use transport.
- [Module extraction can create churn without measurable benefit] → First remove shadowed code and complete hot-path changes; extract only where it reduces ownership ambiguity and keep commits reversible.
- [Performance variation can obscure small gains] → Use repeated runs and report distributions and workload/environment details; keep a change only when it improves a target metric without regressions in correctness or resource use.

## Migration Plan

1. Capture current behavior and performance baselines using stable datasets; inventory schema ensure call sites, job query semantics, lifecycle writes, duplicate definitions and LLM client ownership.
2. Move migration/bootstrap work behind explicit initialization and validate supported schema upgrades before changing query behavior.
3. Add and backfill normalized query projections. Compare old and new job filters, ordering, totals and pages; switch reads only after parity is established. Verify active-run selection does not decode all detailed rows before page selection and list hydration never reads or hashes PDF bytes.
4. Reduce Console read-side work around bounded pages and make concurrent journal/conflict disappearance safe, preserving existing cursor and recovery contracts.
5. Introduce lightweight summary reads and narrow lifecycle persistence. Preserve compatibility reads and existing run artifacts while normalized state becomes authoritative.
6. Batch stage writes and aggregates; verify replay, continuation and cancellation behavior before removing redundant persistence calls.
7. Generalize the existing LLM transport and migrate adapters incrementally, observing pool bounds and active-lease cleanup.
8. Remove confirmed shadowed implementations and perform only targeted module extraction. Re-run the same benchmarks and retain or revert each phase based on measured results.

Rollback should be phase-specific: query reads can temporarily return to the characterized implementation while projections remain available; transport callers can return to scoped clients; data migrations must remain backward-readable or have an explicit recovery backup. Do not roll back by deleting newly persisted authoritative data.

## Open Questions

None that block the proposed approach. The exact projection columns, indexes, keyset ordering, schema initialization entry point, transaction API and pool lease mechanism are implementation choices to settle after caller inventory and baseline measurement; they must preserve the spec contracts.
