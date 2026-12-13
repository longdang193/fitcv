# Proposal

## Why

Read-only reviews of commit `a51e05c4f4e33a08116421988e01acb863c3d3f2` identify repeated SQLite schema work, full-run reconstruction before job pagination, history-sized Console polling, a concurrent event-journal deletion race, broad run snapshot rewrites, stage write amplification, shadowed store implementations, and inconsistent LLM client reuse. The query costs and race are visible in source, but the exact runtime cause of the reported Run Details transport failure or HTTP 500 is unverified; this change will measure and reduce avoidable work while preserving lifecycle, cursor, replay, artifact, and provider contracts.

## What Changes

- Move schema creation, migration, seed and backfill work to explicit database initialization; keep ordinary operations on a cheap schema compatibility check.
- Push run-job filtering, ordering, counts and pagination into SQLite where semantics allow, and hydrate only the requested page without loading PDF blobs.
- Keep routine Console event reads bounded to the requested page and scalar integrity metadata; avoid loading unused delivery collections or parsing the full event history during incremental polling.
- Treat journal or conflict files disappearing during concurrent recovery as an expected race, without turning an otherwise valid Console read into HTTP 500 or hiding malformed-file diagnostics.
- Separate lightweight run summaries and active-run checks from compatibility snapshots and artifact payloads; narrow routine state updates and combine one logical worker transition into one transaction where safe.
- Reduce stage snapshot write amplification with prepared bulk writes and grouped aggregates while preserving idempotent resume and replay behavior.
- Remove confirmed shadowed storage implementations before splitting storage responsibilities along existing domain boundaries.
- Reuse a bounded, run- or worker-scoped LLM transport across supported ranking, enrichment and CV workflow calls, with client disposal safe under concurrent requests.
- Measure representative database and LLM transport paths before and after the changes. Preserve existing behavior when measurements show no material improvement or when correctness contracts cannot be maintained.
- Distinguish browser transport failures, HTTP error responses, intentional aborts, and discarded stale responses using existing request and server evidence; do not attribute an incident to query latency without a reproduced failure or matching backend exception.

This proposal does not replace SQLite, introduce new infrastructure, change pipeline decisions, or replace the event cursor/recovery contract and ordinary Run Details reconciliation work already covered by `optimize-run-details-loading`. It addresses the remaining unbounded metadata work and concurrent journal-file race found in those read paths.

## Capabilities

### New Capabilities

- `control-plane-storage-efficiency`: Bounded database reads, pagination and writes for run, job and stage state, with schema maintenance outside routine operations.
- `llm-transport-lifecycle`: Safe connection reuse across supported LLM stages with bounded ownership and concurrency.

### Modified Capabilities

None. The repository currently has no synced base specs for these capabilities.

## Impact

- Backend storage: `src/fitcv_cp/sqlite_store.py`, worker persistence call sites, SQLite migrations and focused storage/API tests.
- LLM runtime: `src/fitcv/llm_runtime.py`, ranking, enrichment and CV workflow adapters, plus transport tests.
- No API contract changes are intended. Existing lifecycle, cancellation, checkpoint, replay, artifact availability, provider timeout, retry, pacing and routing behavior must remain compatible.
- Review evidence is static and pinned to the commit above. Runtime benchmarks, query plans and live provider latency were not available during review.
