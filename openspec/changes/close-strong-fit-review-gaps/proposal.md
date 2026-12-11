# Proposal

## Why

The strong-fit review identified underspecified cases where unresolved evidence can lose shortlist capacity, optional ranking evidence can suppress scoring, and manual CV-generation records can disagree across queue, worker, and user-visible outcomes. A live 55-job run then spent over 20 minutes in CPU-bound Ranking preparation without producing per-job scores. Profiling a representative job with 114 candidate evidence items measured 122.6 seconds in unlimited complementary evidence selection, dominated by repeated tokenization and Jaccard work; the pipeline performs this selection sequentially before scoring. Request construction also rebuilds the ranking request for fingerprinting and scoring, and repeatedly resolves prompt configuration while reducing over-budget requests. Final review identified additional integration defects in evidence provenance, stale occurrence coverage, production reassessment, immutable manual cutoffs, legacy stage aliases, and request-preparation cost. This follow-up closes those contracts while using FitCV's current five-stage flow, where CV Analysis is deprecated as a separate stage and CV Generation follows Ranking directly.

## What Changes

- Define a deterministic shortlist order that distinguishes verified positive support, unresolved assessment, and reviewed no-support; keep hard Screening exclusions authoritative and use only bounded, applicable reassessment before final capacity exclusion.
- Preserve evidence verification, qualifier, and contradiction state through the final Ranking request, separately from retrieval relevance.
- Define the minimum semantic Ranking context envelope and deterministic budget priority; allow zero optional evidence when mandatory context fits the 25,000-character limit.
- Bound Ranking preparation by the existing request budget and avoid repeated full-pool normalization, similarity work, prompt rendering, and configuration reads; fingerprint and score the same finalized request.
- Make valid AI scores the sole source of new-run ranking order; set `baseline_rank` and `final_rank` to that canonical order while preserving persisted historical ranks.
- Admit only validly scored jobs in configured Final Top N to automatic CV Generation; allow explicit manual recovery for suitable overlooked jobs with usable authoritative job/source context, including jobs with no ranking score, without fabricating a score, rank, or automatic-admission record.
- Hand off canonical job-specific requirements, evidence references, support assessments, candidate provenance, and authoritative rank independently of the compacted Ranking prompt.
- Assess each distinct JD clause against canonical concepts and candidate evidence, preserving AND/OR structure, qualifiers, and truthful partial support.
- Keep ranked jobs on the direct Ranking-to-CV Generation path. Do not introduce a separate CV Analysis stage or a new fit/readiness gate.
- Define monotonic, idempotent manual-generation attempt outcomes and recovery for uncertain enqueue or lifecycle-record persistence, without adding a new queue or persistence service.
- Add both normal-path strong-fit advancement and manual-selection regression coverage across the current five-stage pipeline.
- Keep PDF rendering and retry as an optional artifact contract whose failure never invalidates canonical Markdown CV content or blocks job progression.

## Capabilities

### New Capabilities
- `job-shortlisting`: Support-aware admission, bounded reassessment, qualifier-safe occurrence matching, and truthful `S/P/E/U` semantics.
- `ai-ranking`: Verification-preserving evidence selection, a usable 25,000-character ranking request, and the canonical AI-only new-run order.
- `end-to-end-cv-generation`: Final Top N automatic admission, canonical evidence handoff, manual selection, direct generation, and consistent lifecycle outcomes within the existing five-stage flow.

### Modified Capabilities

None. The OpenSpec root has no archived capability specs; the generation capability path matches the active `deprecate-cv-analysis-stage` contract.

## Impact

- Shortlist assessment and selection: `src/fitcv/shortlist_selection.py`, `src/fitcv/evidence.py`, and focused selector/evidence tests.
- Ranking request construction and status normalization: `src/fitcv/ai_score.py`, ranking tests, and request diagnostics.
- Ranking-to-CV Generation handoff, queue, worker, persistence, stage projection, and UI: `src/fitcv_cp/app.py`, `src/fitcv_cp/worker_job.py`, `src/fitcv/pipeline.py`, affected store/queue projections, and operator UI.
- No new service, provider, ranking strategy, separate CV Analysis stage, or arbitrary evidence-item cap is introduced. Evidence selection remains complementary and is bounded by the existing 25,000-character request budget and efficient incremental selection.
