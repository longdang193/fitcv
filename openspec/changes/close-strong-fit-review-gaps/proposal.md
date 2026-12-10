# Proposal

## Why

The existing strong-fit shortlist and ranking-to-CV plans define the intended behavior, but the pinned implementation review reported additional edge cases in evidence-state mapping, request-budget fallback, and manual-generation lifecycle projections. These cases need explicit regression contracts so uncertain evidence does not crowd or suppress strong fits, optional context cannot prevent scoring, and user-facing stage outcomes remain consistent with persisted work.

## What Changes

- Keep `relevant_unverified` and unreviewed no-support as `U`; reserve `P` for actual attributable partial or verified transferable support and `E` for explicit reviewed no-support.
- Preserve authoritative candidate evidence verification/contradiction state independently from lexical retrieval relevance.
- Allow ranking to proceed with no optional evidence when required JD and candidate facts fit the existing request budget; retain context-first, complementary selection and omission diagnostics.
- Make manual CV generation use one immutable authoritative rank/cutoff snapshot and the same canonical profile-revision fallback as normal Stage 7 handoff construction.
- Require attributable candidate facts for `ready_for_generation`, or keep the row explicitly not-ready with a diagnostic.
- Keep CV reservation, Stage 7 outcome, queue result, worker event, and idempotent replay/retry state consistent across failures.
- Expose unscored/unavailable Ranking outcomes as unavailable or failed rather than passed.
- Add boundary-level regression coverage. Existing role-sensitive ranking, configurable Top N, raw-JD fallback, factual CV, and direct-selection requirements remain in force.

## Capabilities

### New Capabilities
- `job-shortlisting`: Support-aware admission, qualifier-safe occurrence matching, and truthful `S/P/E/U` semantics.
- `ai-ranking`: Verification-preserving evidence selection and bounded ranking that can proceed without optional evidence.
- `cv-analysis-generation`: Reliable manual selection, handoff, generation lifecycle, and truthful user-visible stage outcomes.

### Modified Capabilities

None. The OpenSpec root currently has no archived capability specs; these capability paths are introduced as change deltas and align with the existing active change artifacts.

## Impact

- Shortlist assessment and selection: `src/fitcv/shortlist_selection.py`, `src/fitcv/evidence.py`, and focused selector/evidence tests.
- Ranking request construction and status normalization: `src/fitcv/ai_score.py`, ranking tests, and request diagnostics.
- Manual CV API, handoff, readiness, queue, worker, persistence, and stage projection: `src/fitcv_cp/app.py`, `src/fitcv_cp/worker_job.py`, `src/fitcv/pipeline.py`, affected store/queue projections, and operator UI.
- No new service, provider, ranking strategy, or fixed evidence-item cap is introduced.
