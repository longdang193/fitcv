# Design

## Context

See `proposal.md` for motivation and the three capability deltas for observable requirements. The current pipeline has five visible stages and sends only the configured Final Top N of validly AI-scored jobs automatically from Ranking to CV Generation. Eligible jobs outside that cutoff require explicit manual selection. The CV Analysis stage is deprecated; historical records remain readable but do not authorize a new attempt. New-run order is determined only by valid AI scores, while historical rank snapshots remain unchanged. The Ranking request is bounded at 25,000 characters.

## Goals / Non-Goals

**Goals:**

- Preserve evidence relevance, candidate support, review status, qualifier, and contradiction as distinct facts.
- Preserve the global shortlist admission order: positive `S/P` before unresolved `U` before reviewed no-support `E`, after hard Screening exclusions and applicable bounded attempts.
- Ensure optional ranking evidence cannot make a request unscored when its mandatory semantic context fits.
- Preserve canonical job-specific evidence and requirement assessments across prompt compaction and the direct Ranking-to-CV Generation handoff.
- Carry one immutable rank/cutoff and attempt identity through manual selection, queue, worker, persistence, and user-facing outcomes.
- Test strong-fit progression through the normal five-stage path without live model/provider dependencies.

**Non-Goals:**

- Reintroduce a CV Analysis stage, a second suitability/readiness gate, another ranking order, or a new queue/persistence service.
- Add numeric weights for `P`, unlimited assessment retries, or an arbitrary evidence-item count cap.
- Change accepted CV factual-integrity, human-review, PDF-proof criteria, or artifact authorization; this change isolates optional PDF failures from canonical Markdown success and job progression.
- Treat reported review text as proof without reproducing cases in focused verification.

## Decisions

### Keep relevance separate from evidence support

Lexical/semantic relevance can select or order a retrieval candidate but cannot upgrade `U`, `P`, or contradiction state. Map `relevant_unverified` to `U`; use `P` only for attributable partial fulfillment, a missing source-backed qualifier, or verified transferable support. Emit `E` only for explicit reviewed no-support; absent review metadata is not reviewed. Preserve these fields through the final ranking serializer. This avoids converting mention overlap into candidate capability or missing metadata into a confirmed gap.

### Apply the global support tiers before capacity

Apply existing Screening hard exclusions first. Within the eligible pool, run only applicable assessment attempts that fit the existing bounded execution/retry policy, then apply the global admission order positive `S/P` → unresolved `U` → reviewed no-support `E` before capacity truncation. This order intentionally takes precedence over Pareto front when fronts compete for the last admission slot; preserve Pareto diagnostics, `N/A`, reasons, and the deterministic comparator within each support tier. Do not numerically weight partial support. A `P` occurrence is positive but incomplete attributable support; `U` is unresolved and remains ahead of `E` without being represented as capability evidence.

### Define a semantic minimum for Ranking

The mandatory request floor consists of: stable job identity and source/JD snapshot reference; a usable source-backed role representation retaining available role intent, requirements, responsibilities, and material qualifiers; candidate profile identity/revision; and a concise, truthful representation of available relevant candidate facts that retains source type and material qualifiers. When source content includes project objective, method, or outcome, preserve that context when relevant. Retrieved complementary evidence and diagnostics are optional prompt projections; canonical job-specific assessments and evidence remain available separately for downstream use. The alternative—describing the floor only as “substantive context”—leaves different implementations free to score materially different requests.

### Reduce optional request content deterministically

Within 25,000 characters, preserve the semantic floor first, then select complementary retrieved evidence for distinct job dimensions. Do not impose an arbitrary item-count cap; stop selection when remaining request budget cannot fit another useful item. Prepare normalized evidence text and token sets once per selection invocation, then update accumulated coverage incrementally as complementary items are chosen. This avoids repeating normalization and pairwise similarity work over the full candidate pool for every selected item while retaining the existing deterministic relevance and diversity behavior. Remove duplicate and low-contribution evidence before compacting optional context or diagnostics; attempt zero retrieved evidence before reporting bounded-input unavailable. If the floor itself does not fit, report an explicit unavailable outcome rather than submitting a misleading request. Resolve Ranking prompt configuration once for the finalized request and pass the same serialized request to fingerprinting and scoring, including after any budget reduction. Diagnostics must reflect the final serialized request, including evidence state and qualifiers, not only intermediate selection. Omitting an item from the Ranking prompt does not remove its canonical record or make it unavailable to CV Generation.

### Keep new-run Ranking AI-only and preserve historical order

For new runs, only valid AI scores determine canonical order: valid score → canonical AI order → `baseline_rank` → `final_rank`, with `final_rank = baseline_rank`. Manual selection, preferences, and structured-fit diagnostics do not rerank or change this order. Historical runs retain their persisted rank fields for audit and compatibility; do not silently rewrite them to satisfy the new-run invariant. The immutable manual action captures the applicable rank and cutoff snapshot from its run.

### Carry an immutable manual rank snapshot

For a scored job outside Final Top N, use persisted `final_rank` and the run's effective `final_top_n` as the only cutoff eligibility inputs. For new runs, `final_rank` equals canonical AI `baseline_rank`; historical runs use their persisted authoritative rank without rewriting. Carry both rank and cutoff in the accepted action and validate those exact values in the worker. A job without a valid ranking score may still be explicitly selected for recovery when authoritative job identity and usable source context exist; record it as a manual selection with score/rank unavailable, and do not fabricate a score, rank, ranking result, or automatic-admission record. A later configuration change does not alter an accepted scored-job snapshot. This keeps API and worker decisions consistent while preserving direct recovery for suitable unscored jobs.

### Keep CV Generation direct and factually grounded

Only the configured Final Top N of validly AI-scored jobs are admitted automatically to CV Generation, in canonical AI order. Scored jobs outside that cutoff and suitable unscored jobs with usable source context proceed only through explicit manual selection. Do not create a separate CV Analysis record or a one-fact readiness gate. The handoff carries or references the canonical run, job, JD/source, candidate-profile revision, job-specific requirement clauses and qualifiers, evidence IDs and attributable facts, support/contradiction/unresolved assessments, any authoritative score/rank that exists, and selection reason. CV Generation's Researcher resolves these canonical records, not only the compacted Ranking prompt; do not add an intermediate artifact or mandatory analysis process. Essential identity, provenance, usable-input, and factual-grounding checks remain per-job correctness checks; lack of support cannot create a new job-fit exclusion. If no attributable facts support a CV claim, produce a visible item-level insufficient-evidence outcome and no fabricated claims; do not suppress unrelated jobs. Manual handoff uses the same canonical profile-revision/checksum fallback as the normal handoff.

### Keep evidence provenance and current coverage occurrence-scoped

Occurrence-level `S/P` is not evidence that every retrieved record supports that occurrence. Store and hand off only the IDs of records that individually established the positive state; unresolved, contradicted, and reviewed-no-support records retain their own state. Coverage reuse requires the complete, duplicate-free set of occurrence IDs derived from the current authoritative job requirements as well as matching fingerprints. Rejected derived coverage is preserved as history, then current coverage is rebuilt from current job requirements and candidate evidence. Missing retrieval or assessment data remains `U`; it is not converted into reviewed `E`.

### Run bounded reassessment on the production shortlist path

The normal requirement-aware shortlist invokes the existing bounded retry contract for retryable unresolved occurrences using the existing evidence retrieval path and a larger retrieval request on each retry. A retry only contributes assessments for the unresolved occurrence IDs it was asked to reassess. Unsupported assessors, structural failures, exhausted retries, and absence of a supported assessor preserve `U`; no additional stage, assessor framework, or mandatory review is added.

### Keep request construction deterministic and context-first

Ranking reduction removes redundant optional evidence first and does not compact relevant project outcomes, professional achievements, or principal job responsibilities to preserve lower-value retrieved evidence. Construct the request once with simple deterministic reduction under the existing 25,000-character limit, retaining substantive candidate and job facts. Avoid serializing evidence that cannot fit. Keep canonical evidence available to CV Generation independently of what the Ranking prompt can display.

### Treat PDF as an optional artifact contract

Canonical CV content is Markdown. PDF rendering, proof, persistence, download, and retry are independent optional artifact operations. A render, proof, or persistence failure may leave PDF unavailable or retryable, but does not invalidate a valid persisted Markdown CV, change its successful generation outcome to failure, or block subsequent job progression. Use the existing artifact and retry mechanisms; no new stage or gate is required. Tests for the retry contract must exercise a deterministic renderer result and verify that Markdown validity and job progression remain intact when PDF proof or retry fails.

### Preserve the accepted manual-selection cutoff and active stage vocabulary

Manual selection and its worker use the cutoff captured in the accepted selection record for eligibility and audit, even if runtime configuration later changes. Legacy `cv_analysis` metadata is accepted only as an input alias and is normalized to an active supported boundary; newly produced stage lists and invalidation results use only the five active stage IDs.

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
