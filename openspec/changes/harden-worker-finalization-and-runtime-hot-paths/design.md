# Design

## Context

See `proposal.md` for the review context and scope. The existing system uses bounded pipeline scheduling, SQLite lifecycle persistence, attempt ownership, retry publication, and deferred reuse. The two static reviews point to possible gaps at their boundaries; they do not establish that each path still exists or quantify any cost. The first implementation step must therefore compare the pinned review claims with the current source, tests, and current lifecycle contract.

## Goals / Non-Goals

**Goals:**

- Make the durable run state, required artifacts, retry decision, attempt ownership, and reusable-result publication agree at each lifecycle boundary.
- Preserve replay safety, cancellation truth, compatibility repair, result ordering, provider limits, and bounded concurrency.
- Reduce repeated pipeline or SQLite work only where a production-shaped test and a comparable benchmark demonstrate the targeted work.

**Non-Goals:**

- Replace SQLite, the existing worker/reconciler split, or the bounded scheduling model.
- Add a general orchestration framework, a second cache, or speculative concurrency.
- Treat static review severity or unpaired benchmark data as proof of impact.

## Decisions

### Verify the current path before changing it

For every reported defect, trace all production callers and the owning lifecycle state, then add a failing focused regression test before the smallest fix. Mark findings already addressed, unsupported, or reproduced in the implementation notes. For performance claims, capture the current boundary and work counters before changing it; skip the optimization if the relevant path is not production-reachable or its behavior cannot be measured safely.

### Keep retry policy and retry scheduling under one durable owner

Use the persisted attempt state and reconciler as the durable authority for retry eligibility, attempt count, backoff, and terminal exhaustion. Inline and RQ queue paths dispatch work and report accepted, rejected, or uncertain publication; they do not independently make a second durable retry decision. Preserve stable identity and uncertain-publication fencing. Adapt transport-specific behavior only after tests prove parity across supported queue modes, including any backend without normalized attempt records.

### Make lifecycle finalization a fenced commit boundary

Prepare the terminal payload before the lifecycle transaction. The transaction must validate current attempt ownership and run revision/status, resolve cancellation according to the existing public contract, and persist the terminal state with the artifacts that existing completion checks and API/UI readers require. Preserve the current artifact-completeness verification as the inventory source; diagnostic mirrors and reporting stay optional unless a reader contract proves otherwise. Release ownership and publish succeeded-scope reuse only after durable commit confirmation. If the current storage API cannot persist a required artifact in the transaction, extend the narrow existing lifecycle commit rather than adding a second coordinator or weakening atomicity.

Treat post-commit diagnostics, journal maintenance, mirrors, and reporting as separate maintenance. Their failures must remain observable and retryable but cannot reverse an already committed outcome. An unconfirmed attempt release remains retryable; a structured degraded persistence result is handled like an unsuccessful commit for required work.

### Keep deferred reuse publication owned by the execution owner

Use one pipeline return contract for pending reuse data across full, checkpoint, and ranking-only completion paths. The worker/store ownership boundary remains responsible for validating the committed source outcome and publishing eligible reuse. Do not restore earlier publication merely to increase cache hits, and preserve the previous eligible entry when a newer source is not eligible.

### Optimize only measured hot paths using existing seams

For stage snapshots, pass producer-owned typed changed records and affected run-job identities from the normal worker path when a stage producer can prove the complete changed set. The screening boundary derives `stage_record_delta.v1` from canonical export rows mapped to screening and storage accepts each supplied row only when its identity, status, outcome, reason, and evidence exactly match the canonical screening projection. Preserve unchanged screening records and export entries for other stages; otherwise retain full reconciliation. Never infer a sparse set from a partial snapshot. For cancellation polling and CV diagnostics, prefer focused existing store queries or projections over whole-record hydration. For export persistence, prepare deterministic payloads before acquiring the writer lock and update derived projections only when inputs changed, while preserving transactional consistency. Any structured-payload write that can change a prepared query projection must advance the owning run revision in the same transaction so stale prepared projections fall back to an in-transaction refresh. Reuse prepared embeddings and derived suggestions only when input identity proves they are unchanged.

Propagate cancellation through existing CV workflow boundaries and check it between expensive steps; do not assume Python can forcibly stop an already running provider call. Keep in-flight concurrency bounded and preserve deterministic settlement. Add schema or normalized projections only if a measured query requires them and the migration can retain a safe legacy fallback.

## Risks / Trade-offs

- [Fencing and artifact atomicity may increase transaction payload or writer hold time] → Measure transaction size and lock duration; prepare pure data before the write and keep only required checks/writes inside the transaction.
- [Changing retry ownership can alter behavior across local, inline, and RQ modes] → Add mode-specific rejection, retry, exhaustion, restart, and uncertain-publication tests before removing duplicate mechanisms.
- [Cooperative cancellation cannot interrupt a provider call already in progress] → Check cancellation before and after each expensive workflow stage, stop queued work, and report the remaining provider-call bound honestly.
- [Optimized deltas can corrupt totals if callers omit changes] → Require explicit authoritative changed records and retain atomic full reconciliation for incomplete, stale, or inconsistent inputs.
- [Review hypotheses may no longer match current code] → Confirm each call path on the implementation revision and omit unsupported fixes rather than preserving stale review advice.

## Migration Plan

1. Reproduce or disprove each lifecycle finding with focused tests and document the selected retry owner and required terminal artifacts.
2. Land lifecycle/retry correctness changes before optional performance work; keep persisted formats compatible unless an additive migration is demonstrated necessary.
3. Implement measured hot-path changes independently with before/after workload descriptions, functional equivalence tests, and rollback-safe full-path fallbacks.
4. Run integrated lifecycle, recovery, pipeline, and OpenSpec verification. If a storage migration is needed, initialize it before admitting work and verify older supported databases and rollback behavior.
