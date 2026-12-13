# Design

## Context

See `proposal.md` for motivation and the spec deltas for required behavior. The current system has a process-start database initializer, durable attempt ownership, a reconciler, indexed CV reuse, provider-independent ranking reuse, and canonical CV rendering and proof verification. The implementation should preserve these boundaries and compatibility paths while making lifecycle outcomes explicit.

## Goals / Non-Goals

**Goals:**

- Complete supported storage initialization before Local compatibility checks, recovery, reconciliation, or request admission.
- Keep run status and attempt ownership consistent across worker failure, retry publication, and concurrent reconciliation, including process exit during persistence.
- Apply exact identity, policy, and scope rules before limiting reusable CV candidates, without hiding eligible legacy rows behind a bounded prefix.
- Ensure reused Markdown has a current, proof-verified, durably persisted PDF before it is represented as generated or submission eligible.
- Bound ranking reuse database setup and query work, including all-miss snapshot fallback.
- Make event-history retention decisions traceable to authoritative policy or an owner decision.

**Non-Goals:**

- Replace SQLite, the existing run-attempt ownership model, the reconciler, or the queue implementation.
- Change candidate scoring, CV content, eligibility, or reuse identity semantics.
- Automatically retry queue publication when acceptance is uncertain.
- Decide that tracked process-event records are disposable without verifying ownership and retention policy.

## Decisions

### Initialize and validate storage at the Local startup boundary

Run the existing process-start initializer and supported migrations after Local owns the primary-instance mutex and before compatibility checks, journal recovery, run reconciliation, or HTTP admission. Read schema version and compatibility before any mutation; an unsupported/newer schema or failed migration prevents admission and must not trigger recovery or reconciliation. Keep compatibility checks read-only after initialization. The ASGI lifespan may invoke the same process initializer, so initialization and global journal recovery must remain idempotent for the same database. Verify fresh, supported-old, unsupported/newer, and failed-migration cases, including packaged Local readiness. A rollback must use an executable that supports the resulting database schema.

### Fence failure transitions and recover recorded intent

Use the current attempt identity and durable revision as the condition for failure and retry state changes. Persist a durable failure intent before or atomically with terminal run/attempt updates. If terminalization cannot commit after intent is durable, reconciliation completes that same failure exactly once and does not enqueue it as an ordinary retry. If the owner exits without durable failure intent, use the existing abandoned-attempt policy with current ownership and queue evidence. A stale worker's state update is a no-op.

### Make retry publication outcomes explicit

Persist retry intent before publication and retain a stable attempt/job identity for lookup and duplicate reconciliation. Treat confirmed queue rejection as safe to republish under the existing idempotency contract. A timeout or lost acknowledgment is an unknown outcome: resolve the stable identity and preserve a diagnosable pending/uncertain state if evidence cannot establish acceptance or rejection. Do not republish solely because a lookup says missing or is unavailable. Reconciliation uses compare-and-set updates and preserves a replacement worker's newer active or terminal state. Tests must cover a worker completing before publication metadata is committed. Do not claim that a deterministic ID makes publication exactly-once unless the queue contract and behavior prove it.

### Preserve canonical rendering and current-artifact association

Reuse validated Markdown and structured content, but treat PDF as a derived artifact with independent proof. Reuse PDF bytes only when proof matches the exact canonical Markdown and renderer identity. Otherwise render that exact Markdown, verify proof, persist bytes and proof durably, and then associate the PDF with the current result. If the existing PDF mismatches and rerender or durable publication fails, detach it from the current/downloadable/submittable artifact while retaining historical bytes if the existing data model supports that distinction. Keep valid Markdown as a reviewable draft with bounded diagnostics and blocked submission clearance. A successful render without successful durable persistence is not a generated or accepted PDF. Cover every CV reuse entry point and the valid-proof fast path.

### Select eligible CV reuse rows before applying the result bound

Apply the shared identity, policy, and source-scope predicate before the distinct-result limit whenever SQL can represent it. For legacy row shapes that require canonical application-level verification, scan ordered pages with bounded page size and memory, continuing until enough eligible distinct candidates are found or the eligible source is exhausted. If a separate total scan cap is necessary, represent cap exhaustion as incomplete/unknown and do not claim no match or trigger a fresh computation as though the source were exhausted. Preserve legacy identity/scope normalization and use query-plan checks to keep the lookup index-backed where supported.

### Batch ranking reuse and bound fallback work

Collect ranking fingerprints and resolve indexed rows in bounded batches that respect SQLite parameter limits. Apply existing authoritative identity checks to each row. Keep snapshot fallback, but constrain it to the same bounded batch/query/connection budget; an all-miss batch must not issue one database operation per candidate. Define and test an explicit budget, such as indexed lookups no greater than `ceil(N / B)` for `N` unique fingerprints and configured batch size `B`, plus documented fixed overhead. The fallback must add no per-candidate database operation. Measure connections, queries, all-miss and mixed-hit cases, and preserve stale/cross-candidate rejection.

### Treat event-history deletions as a traceable retention decision

Before integration, establish the provenance and retention class of the two tracked process-event JSON deletions. Restore records that belong to retained history, or document the authoritative policy or owner decision that permits disposal. The decision must identify both paths and its source; a generic statement that retention was reviewed is insufficient. This does not alter runtime event durability requirements.

## Risks / Trade-offs

- **[Risk] Initialization may run twice across Local wrapper and ASGI lifespan.** → Keep initialization idempotent and guard it by process and database identity; test both entry points.
- **[Risk] Uncertain queue publication cannot always be resolved from queue state.** → Keep the retry diagnosable and pending rather than claiming success or blindly publishing duplicate work.
- **[Risk] Legacy eligibility may require scanning many rows.** → Bound each page and memory use, continue until a semantically valid stopping condition, and report a total-cap stop as incomplete rather than a miss.
- **[Risk] SQL-side legacy compatibility predicates may diverge from Python normalization.** → Centralize predicate semantics, include representative legacy row shapes, and compare selected results against the canonical verifier.
- **[Risk] Rendering or durable PDF persistence can fail after Markdown reuse.** → Preserve the draft, detach stale current-artifact association, and block submission until proof and bytes are durably published.
- **[Risk] Batching can increase memory or exceed SQLite parameter limits.** → Use a fixed bounded chunk size and measure representative all-hit, mixed, and all-miss batches.

## Migration Plan

1. Add regression tests for startup ordering and schema safety, failure-intent recovery, queue publication uncertainty, PDF proof/persistence/association, legacy reuse paging, and bounded ranking lookups.
2. Implement changes through existing initialization, attempt, queue, reuse, and render boundaries; preserve schema compatibility and data.
3. Resolve the ownership and retention intent of both tracked event-history files before accepting their deletion.
4. Run focused tests, required project suites, packaged Local readiness checks, strict OpenSpec validation, and OpenSpec change verification. Keep the change unarchived until required checks pass.
5. Roll back code changes as a unit if startup or durable state transitions regress. Do not roll back database migrations by deleting or replacing user data; use the existing backup and migration recovery procedures, and ensure the rollback executable supports the migrated schema.
