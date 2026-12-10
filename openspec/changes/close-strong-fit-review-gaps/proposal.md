# Proposal

## Why

The strong-fit review identified underspecified cases where unresolved evidence can lose shortlist capacity, optional ranking evidence can suppress scoring, and manual CV-generation records can disagree across queue, worker, and user-visible outcomes. The follow-up must close these contracts while using FitCV's current five-stage flow, where CV Analysis is deprecated as a separate stage and CV Generation follows Ranking directly.

## What Changes

- Define a deterministic shortlist order that distinguishes verified positive support, unresolved assessment, and reviewed no-support; keep hard Screening exclusions authoritative and use only bounded, applicable reassessment before final capacity exclusion.
- Preserve evidence verification, qualifier, and contradiction state through the final Ranking request, separately from retrieval relevance.
- Define the minimum semantic Ranking context envelope and deterministic budget priority; allow zero optional evidence when the mandatory job and candidate context fits the existing 12,000-character limit.
- Carry an immutable authoritative `final_rank` and Final Top N snapshot into manual outside-cutoff CV Generation; define the unavailable outcome when the rank is missing.
- Keep final ranked jobs on the direct Ranking-to-CV Generation path. Do not introduce a separate CV Analysis stage or a new fit/readiness gate.
- Define monotonic, idempotent manual-generation attempt outcomes and recovery for uncertain enqueue or lifecycle-record persistence, without adding a new queue or persistence service.
- Add both normal-path strong-fit advancement and manual-selection regression coverage across the current five-stage pipeline.

## Capabilities

### New Capabilities
- `job-shortlisting`: Support-aware admission, bounded reassessment, qualifier-safe occurrence matching, and truthful `S/P/E/U` semantics.
- `ai-ranking`: Verification-preserving evidence selection and a usable bounded ranking request with optional-evidence fallback.
- `end-to-end-cv-generation`: Manual selection, direct ranked-job handoff, and consistent generation lifecycle outcomes within the existing five-stage flow.

### Modified Capabilities

None. The OpenSpec root has no archived capability specs; the generation capability path matches the active `deprecate-cv-analysis-stage` contract.

## Impact

- Shortlist assessment and selection: `src/fitcv/shortlist_selection.py`, `src/fitcv/evidence.py`, and focused selector/evidence tests.
- Ranking request construction and status normalization: `src/fitcv/ai_score.py`, ranking tests, and request diagnostics.
- Ranking-to-CV Generation handoff, queue, worker, persistence, stage projection, and UI: `src/fitcv_cp/app.py`, `src/fitcv_cp/worker_job.py`, `src/fitcv/pipeline.py`, affected store/queue projections, and operator UI.
- No new service, provider, ranking strategy, separate CV Analysis stage, or fixed evidence-item cap is introduced.
