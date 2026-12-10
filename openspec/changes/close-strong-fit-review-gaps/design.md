# Design

## Context

See `proposal.md` for motivation and the three capability deltas for observable requirements. The current pipeline has five visible stages and sends final authoritative Ranking output directly to CV Generation. The CV Analysis stage is deprecated; historical records remain readable but do not authorize a new attempt. The Ranking request remains bounded at 12,000 characters, and the saved AI order remains authoritative when a job is manually selected outside Final Top N.

## Goals / Non-Goals

**Goals:**

- Preserve evidence relevance, candidate support, review status, qualifier, and contradiction as distinct facts.
- Give verified support, unresolved assessment, and reviewed no-support distinct deterministic admission priority under capacity.
- Ensure optional ranking evidence cannot make a request unscored when its mandatory semantic context fits.
- Carry one immutable rank/cutoff and attempt identity through manual selection, queue, worker, persistence, and user-facing outcomes.
- Test strong-fit progression through the normal five-stage path without live model/provider dependencies.

**Non-Goals:**

- Reintroduce a CV Analysis stage, a second suitability/readiness gate, another ranking order, or a new queue/persistence service.
- Add numeric weights for `P`, unlimited assessment retries, or a fixed evidence-item count.
- Change accepted CV factual-integrity, human-review, PDF-proof, or artifact authorization contracts.
- Treat reported review text as proof without reproducing cases in focused verification.

## Decisions

### Keep relevance separate from evidence support

Lexical/semantic relevance can select or order a retrieval candidate but cannot upgrade `U`, `P`, or contradiction state. Map `relevant_unverified` to `U`; use `P` only for attributable partial fulfillment, a missing source-backed qualifier, or verified transferable support. Emit `E` only for explicit reviewed no-support; absent review metadata is not reviewed. Preserve these fields through the final ranking serializer. This avoids converting mention overlap into candidate capability or missing metadata into a confirmed gap.

### Apply eligible-pool tiers before capacity

Apply existing Screening hard exclusions first. Within the eligible pool, run only applicable assessment attempts that fit the existing bounded execution/retry policy, then order positive `S/P`, unresolved `U`, and reviewed no-support `E` tiers before capacity truncation. Preserve Pareto fronts, `N/A`, reasons, and the deterministic comparator within tiers; do not numerically weight partial support. If `U` remains after the applicable bounded attempt, it stays distinguishable and ahead of `E`, but it is not represented as positive support. The alternative—treating `U` and `E` identically—can irreversibly discard potentially suitable jobs when assessment failed.

### Define a semantic minimum for Ranking

The mandatory request floor consists of: stable job identity and source/JD snapshot reference; a usable source-backed role representation retaining available role intent, requirements, responsibilities, and material qualifiers; candidate profile identity/revision; and a concise, truthful representation of available relevant candidate facts that retains source type and material qualifiers. When source content includes project objective, method, or outcome, preserve that context when relevant. Retrieved complementary evidence and diagnostics are optional. The alternative—describing the floor only as “substantive context”—leaves different implementations free to score materially different requests.

### Reduce optional request content deterministically

Within 12,000 characters, preserve the semantic floor first, then select complementary retrieved evidence for distinct job dimensions. Remove duplicate and low-contribution evidence before compacting optional context or diagnostics; attempt zero retrieved evidence before reporting bounded-input unavailable. If the floor itself does not fit, report an explicit unavailable outcome rather than submitting a misleading request. Diagnostics must reflect the final serialized request, including evidence state and qualifiers, not only intermediate selection. This avoids losing candidate context just to include redundant evidence.

### Carry an immutable manual rank snapshot

Use persisted `final_rank` and the run's effective `final_top_n` as the only outside-cutoff eligibility inputs. Carry both in the accepted action and validate those exact values in the worker. A missing or invalid final rank returns a rank-unavailable outcome without reservation; do not substitute `baseline_rank` or recompute historical rank. A later configuration change does not alter an accepted snapshot. This keeps API and worker decisions consistent and preserves the original AI order.

### Keep CV Generation direct and factually grounded

Final authoritative ranked jobs proceed directly into the existing CV Generation stage. Do not create a separate CV Analysis record or a one-fact readiness gate. Essential identity, provenance, usable-input, and evidence-grounding checks remain per-job correctness checks; lack of support cannot create a new job-fit exclusion. If no attributable facts support a CV claim, produce a visible item-level insufficient-evidence outcome and no fabricated claims; do not suppress unrelated jobs. Manual handoff uses the same canonical profile-revision/checksum fallback as the normal handoff.

### Use durable attempt identity and monotonic lifecycle states

Create/reuse the existing idempotent action and CV-version identity before enqueue and carry them in the queue message and worker. State transitions are monotonic: API writes cannot move a running or terminal attempt back to queued/pending. For uncertain enqueue acceptance, retain the attempt as unresolved and reconcile using the same identity; do not mark confirmed failure or allow duplicate generation until queue state is known. A confirmed enqueue failure is terminal and can be retried under a new key. Distinguish CV artifact persistence failure from lifecycle-record persistence failure. When lifecycle persistence fails, report only the last durable state and reconcile the same attempt after storage recovers; never claim an unpersisted terminal result. The queue and store are not atomic, so this uses existing idempotency, action, version, and settlement boundaries instead of a new distributed transaction system.

### Project success only from authoritative stage outcomes

Ranking is passed only for valid scored/ranked results. CV Generation and worker success events require a successful generation result and durable terminal outcome. Unavailable scores, failed generation, or unresolved lifecycle persistence remain visible as their actual outcomes. Keep historical CV Analysis records readable without projecting them as a current executable stage.

## Risks / Trade-offs

- **Unknown tier can retain weak jobs ahead of reviewed negatives** → keep `U` visible, use only applicable bounded attempts, and preserve explicit source/reason diagnostics.
- **A strict request floor can still be too large** → test its semantic contents and final serialized boundary; fail explicitly only when the floor itself cannot fit.
- **Queue acceptance and persistence can disagree temporarily** → use the same durable attempt identity for idempotent reconciliation and block duplicate execution while acceptance is unresolved.
- **Historic handoffs may lack `final_rank` or profile revision** → keep history readable, return explicit rank unavailability for new manual actions, and use only the established canonical profile-revision fallback.
- **Generation evidence gaps can yield per-job failures** → preserve the job's place and reason in CV Generation and never fabricate facts or silently drop unrelated jobs.

## Migration Plan

1. Add shortlist state, retry-boundary, qualifier, and hard-exclusion regression cases before changing state mapping or ordering.
2. Add request-floor and final-prompt evidence-preservation tests before changing budget reduction.
3. Add manual rank snapshot, profile revision, uncertain-enqueue, lifecycle persistence, and monotonic-transition tests around current action/version/queue contracts.
4. Verify five-stage projection and historical CV Analysis read compatibility separately from normal CV Generation execution.
5. Add a deterministic normal-path integration case and update the focused operator documentation.
6. Run the affected tests; do not introduce a separate activation gate, benchmark platform, or live-provider dependency for these regressions.
