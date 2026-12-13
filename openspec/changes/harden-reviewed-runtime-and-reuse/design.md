# Design

## Context

See `proposal.md` for motivation and the spec deltas for the required behavior. The current system already has a process-start database initializer, durable attempt ownership, a reconciler, an indexed CV reuse path, provider-independent ranking reuse, and canonical CV rendering and proof verification. The fixes should preserve those existing boundaries and their compatibility paths.

## Goals / Non-Goals

**Goals:**

- Ensure storage initialization and migration finish before Local performs compatibility checks or reconciles runs.
- Keep run status and attempt ownership consistent across worker failure, retry publication, and concurrent reconciliation.
- Apply the existing exact identity, policy, and scope rules before limiting reusable CV candidates.
- Ensure reused Markdown goes through the canonical PDF proof path when its existing PDF is absent or invalid.
- Reduce ranking reuse database setup and query work by resolving candidate fingerprints in bounded batches.

**Non-Goals:**

- Replace SQLite, the existing run-attempt ownership model, the reconciler, or the queue implementation.
- Change candidate scoring, CV content, eligibility, or reuse identity semantics.
- Add an outcome-uncertain automatic retry policy for requests or queue publications.
- Decide that tracked process-event records are disposable without verifying their ownership and retention policy.

## Decisions

### Initialize under the Local primary-instance boundary

Run the existing process-start initializer and supported migrations after Local owns the primary-instance mutex and before compatibility checks, run reconciliation, or HTTP admission. Keep the compatibility check read-only and inexpensive after initialization. The app lifespan initializer remains safe to call because process initialization is idempotent. This is preferable to making every compatibility check initialize storage, which would blur the startup boundary and could admit concurrent initialization.

### Fence attempt and run transitions by current ownership

Use the current attempt identity and durable revision as the condition for failure and retry state changes. Persist failure state atomically with the owning run's terminal state; if persistence cannot complete, retain/fence ownership so reconciliation cannot mistake the still-active run for an abandoned one. A stale worker's state update must be a no-op.

Record retry intent durably before publishing work, and use the existing deterministic queue job identity for idempotent publication. Complete or recover the intent with compare-and-set state updates. If enqueue fails, retain a diagnosable retry-pending state for reconciliation. The reconciler must not write `QUEUED` after observing a newer worker transition. This uses the existing SQLite and queue path rather than adding a separate broker or service.

### Preserve canonical rendering for reused CV content

Reuse validated Markdown and structured content, but treat PDF as a derived artifact with its own proof. Reuse existing PDF bytes only when their proof matches the exact canonical Markdown and renderer identity. Otherwise render the exact reused Markdown through the canonical renderer, then verify and persist the proof. If rendering fails, preserve the Markdown as a reviewable draft with bounded diagnostics and blocked submission clearance.

### Select eligible CV reuse rows before applying the result bound

Reuse the same identity and source-scope normalization for current and legacy rows, but make eligibility part of candidate selection before the distinct-result limit. Prefer applying the shared predicate in the indexed query; where legacy row shape prevents equivalent SQL filtering, page through the ordered candidates until enough eligible distinct results are found or the eligible source is exhausted. Keep the scan bounded and measure its query plan; never allow a bounded prefix of mismatches to hide a valid older match.

### Batch ranking reuse by bounded fingerprint sets

Collect ranking fingerprints before reuse resolution and query them in bounded batches that respect SQLite parameter limits. Verify each returned row with the existing authoritative identity checks, then populate an in-memory mapping for the ranking stage. Preserve snapshot fallback for absent indexed rows and do not weaken mismatch rejection. Measure database connection and query counts to prove the per-candidate connection pattern is gone.

### Treat event-history deletions as a retention decision

Before integration, establish the provenance and retention class of the two tracked process-event JSON deletions. Preserve them unless an authoritative policy identifies them as disposable generated data; if removal is intentional, record the basis in the change or repository retention guidance. This decision does not alter runtime event durability requirements.

## Risks / Trade-offs

- **[Risk] Initialization may run twice across Local wrapper and ASGI lifespan.** → Keep the existing initializer idempotent and guard it by process and database identity; test both entry points.
- **[Risk] Retry-intent recovery may publish duplicate work if queue identity is not stable.** → Use a deterministic attempt-specific job identity and verify duplicate enqueue behavior with failure and restart tests.
- **[Risk] SQL-side legacy compatibility predicates may diverge from Python normalization.** → Centralize predicate semantics, include representative legacy row shapes, and compare selected results against the current canonical verifier.
- **[Risk] Rendering a reused Markdown CV adds latency when prior PDF proof is absent.** → Reuse only proof that matches exact Markdown; record render duration and preserve the valid draft on failure.
- **[Risk] Batching can increase memory or exceed SQLite parameter limits.** → Use a fixed bounded chunk size and measure representative shortlist sizes.

## Migration Plan

1. Add regression tests for startup ordering, ownership races, enqueue failure recovery, PDF reuse rendering, reuse candidate ordering, and bounded ranking lookups.
2. Implement the changes using existing initialization, attempt, queue, reuse, and render boundaries; preserve schema compatibility and data.
3. Resolve the ownership and retention intent of the two tracked event-history files before accepting their deletion.
4. Run focused tests, the relevant full project suites, OpenSpec validation, and OpenSpec change verification. Keep the change unarchived until all required checks pass.
5. Roll back code changes as a unit if startup or durable state transitions regress. Do not roll back database migrations by deleting or replacing user data; use the existing backup and migration recovery procedures.
