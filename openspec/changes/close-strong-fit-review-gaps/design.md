# Design

## Context

See `proposal.md` for motivation and scope. The source boundaries are the shortlist occurrence assessor and selector, ranking evidence selector and request builder, manual-generation API, ranking-to-CV handoff, worker entry point, queue adapter, persisted Stage 7/CV-version projections, and Ranking stage UI. The existing ranking request budget is 12,000 characters, and the saved AI ranking remains authoritative when a job is manually selected outside Final Top N.

## Goals / Non-Goals

**Goals:**

- Keep relevance, candidate support, verification, qualifiers, and contradiction as distinct evidence facts.
- Preserve truthful `S/P/E/U` state and give positive support a deterministic opportunity under shortlist capacity.
- Keep ranking usable when optional evidence does not fit, while preserving required role and candidate context.
- Make manual selection, profile revision, rank/cutoff snapshot, reservation, queue, worker, persisted outcome, and user-facing projection agree.

**Non-Goals:**

- Replace the shortlist strategy, Pareto coverage metrics, ranking model, request budget, queue, or persistence store.
- Add numeric weights for `P`, create a second ranking order, or impose a fixed ranking evidence count.
- Weaken factual CV requirements or permit generation without attributable candidate facts.
- Treat reported review text as proof without reproducing cases in focused verification.

## Decisions

### Preserve evidence truth independently from retrieval relevance

Keep lexical/semantic channel relevance as a retrieval or selection signal. Preserve the authoritative support, verification, qualifier, and contradiction fields when projecting evidence into Ranking. Map `relevant_unverified` to `U`; use `P` only when attributable evidence establishes partial fulfillment, a missing qualifier, or verified transferable support. Require explicit review provenance for `E`; absent `reviewed` metadata is false. This prevents a retrieval match or a default from turning uncertainty into support or a confirmed gap. The alternative—letting relevance or a missing boolean determine support—collapses distinct facts and can distort both admission and ranking.

### Apply positive-support tier across the bounded admission pool

Compute a deterministic tier from actual `S` or `P` on an active required/duties occurrence, apply it across the full pool before capacity truncation, and preserve Pareto diagnostics and the existing deterministic order within tiers. `U` and `E` do not count as positive support. Keep `N/A` inactive and do not assign a numeric partial-support weight. The alternative—prioritizing support only inside each Pareto front—allows an unsupported earlier front to consume capacity ahead of a supported later front.

### Keep ranking request usable without optional evidence

Keep the 12,000-character contract. Preserve required identity/provenance, substantive JD requirements, and compact candidate facts; remove redundant/low-contribution evidence before shortening useful context. Try complementary evidence selection deterministically, including the zero-optional-evidence case, before reporting a budget failure. If mandatory context itself exceeds the bound, preserve the explicit bounded-input failure. The alternative—requiring at least one evidence item—can make an otherwise valid ranking request permanently unscored because optional evidence did not fit.

### Carry one manual-selection rank and cutoff snapshot

Use persisted `final_rank` as the authoritative rank and carry its value, source, and configured cutoff in the immutable manual action snapshot. The worker validates that accepted snapshot, not a separately recomputed `baseline_rank`. Retain both rank fields and score for audit, and do not rewrite the ranking order. The alternative—rechecking different rank fields at API and worker boundaries—can accept then reject the same selection.

### Reuse canonical profile revision and require attributable generation facts

Build manual ranking handoffs with the same profile revision resolution and stable checksum fallback as normal Stage 7 handoffs. Independently require at least one attributable projected candidate fact before labeling input ready for generation; raw profile shape alone is not evidence. The alternative—requiring an explicit revision field can reject a normal-flow-valid profile, while treating any non-empty profile section as sufficient can call an empty evidence projection ready.

### Close one reservation and all outcomes

The API-owned CV version/action identity travels into the worker before job or handoff validation. Every terminal path updates that version and Stage 7 outcome. Queue failure changes the previously pending stage outcome to terminal failure and makes the failed reservation non-active for a new idempotency key. Resolve same-key replay after request fingerprinting but before mutable pending checks. Emit a success event only for successful generation; otherwise emit a failure or neutral terminal event with the actual status. The queue is external to persistence, so do not claim a cross-system atomic transaction; reconcile known outcomes through existing durable action/version/stage records.

### Project stage status from score truth

Map valid scored/ranked rows to success; map `ranking_unavailable`, `shortlisted_not_scored`, and equivalent status-only outcomes to unavailable/failed with their reason. The UI projection must not infer a passed Ranking stage from the absence of one special failure label. Keep stage outcome vocabulary sourced from persisted contracts. The alternative—defaulting unknown statuses to passed hides scoring gaps from the user.

## Risks / Trade-offs

- **Support tier changes the admitted set** → preserve Pareto diagnostics and add cross-front capacity fixtures with `S/P/E/U/N/A` coverage.
- **Preserving evidence state can reduce apparently positive matches** → test lexical relevance separately from verified support and keep valid exact/verified-transfer cases.
- **Zero-evidence ranking can have less context** → retain mandatory candidate and job facts and explicitly report omitted evidence.
- **Historic handoffs may lack `final_rank` or profile revision** → keep legacy reads explicit; do not silently rewrite artifacts or use an unrelated rank as fallback for new manual actions.
- **Queue and database cannot commit atomically** → persist accepted/failed action states and reconcile terminal version and Stage 7 outcomes through existing recovery paths.
- **A stricter generation readiness state can expose evidence gaps earlier** → include academic, independent-project, and professional facts as valid attributable evidence and show an actionable diagnostic when none project.

## Migration Plan

1. Add regression cases for evidence-state mapping, review defaults, qualifier isolation, and cross-front admission before changing shortlist behavior.
2. Add request-boundary tests for context preservation and zero optional evidence before changing truncation behavior.
3. Add manual-generation tests for rank/cutoff snapshots, profile revision fallback, attributable readiness, early worker failure, queue failure/retry, and idempotent replay.
4. Correct Ranking and worker event projections and verify status labels against persisted outcomes.
5. Implement fixes within existing owners; preserve historical records and add fields compatibly.
6. Run focused boundary and integration tests and update operator/pipeline documentation for changed outcomes.
