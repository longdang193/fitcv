# Proposal

## Why

Ranking can compact relevant candidate and job context before removing optional retrieved evidence, which may hide project objectives, achievements, and responsibilities needed to assess interdisciplinary fit. Shortlisting can also reject stale coverage fingerprints yet pass the rejected derived coverage into admission, while retry eligibility is not consistently connected to an executable bounded reassessment path.

## What Changes

- Reduce redundant and lower-contribution optional Ranking evidence before other optional evidence, diagnostics, or substantive candidate/job context; preserve genuine source-backed requirements and attributable candidate facts within the existing 25,000-character budget, and reuse the exact finalized request.
- Prevent coverage rejected for freshness, completeness, or failure-derived reasons from influencing current shortlist admission; rebuild from current authoritative candidate evidence and job requirements while retaining historical records for inspection.
- Align bounded reassessment behavior with the active shortlist runner: retry only eligible failures when an existing assessor can execute the retry within its bounded policy; otherwise retain `U` without inventing a retry mechanism.
- Keep global `S/P → U → E` admission, distinguish full from partial/transferable support, and use relevant responsibility support within the positive tier without turning relevance into requirement fulfillment or adding a weighting matrix.
- Preserve the canonical AI-only Ranking order and existing five-stage path. Resolve managed runtime profile revisions consistently in Ranking and CV handoffs. Let the existing CV Generation action handle valid automatic handoffs and explicit manual recovery for suitable overlooked or unranked jobs without optional diagnostic gates or fabricated data; reconstruct a legacy handoff only from authoritative ranking exports and source-backed job context when its optional qualifiers are missing.
- Require a real-data regression using the actual Infineon Working Student – AI in Strategy position and canonical Candidate Profile. Record stage decisions, model-visible evidence, normal Top-50 preparation performance, valid scoring and Top N behavior, direct generation, and manual recovery; if the named inputs are unavailable, leave that acceptance item explicitly incomplete rather than substituting another job.
- Preserve canonical candidate evidence, finalized Markdown, independent PDF rendering, and historical Ranking/CV artifacts through direct and manual generation.

## Capabilities

### New Capabilities

- `ai-ranking`: Preserve substantive candidate and role context before optional evidence during request-budget reduction.
- `job-shortlisting`: Reject stale derived coverage for current admission, align bounded reassessment with executable retry paths, and preserve truthful recall-oriented support comparison.
- `cv-generation`: Admit valid automatic and explicit manual generation through existing actions while preserving source evidence and artifact history.

### Modified Capabilities

None. The OpenSpec root has no synchronized main capability specifications; these deltas establish the affected capabilities for later synchronization.

## Impact

- Ranking request construction, preparation measurement, and focused tests: `src/fitcv/ai_score.py`, `tests/test_ai_score.py`, and the existing profile/Top-50 pipeline.
- Shortlist freshness, support-tier comparison, retry wiring, and focused tests: `src/fitcv/pipeline_stage_runner.py`, `src/fitcv/shortlist_selection.py`, and shortlist integration tests.
- Existing automatic/manual CV Generation admission, artifact preservation, and focused integration tests.
- Targeted runtime verification through the existing pipeline and local configuration. Candidate profile contents, credentials, raw job payloads, and generated personal artifacts remain local and are not added to repository artifacts.
- No new stage, retrieval engine, scorer, retry framework, ranking order, service, manual-selection action, or blanket Screening bypass is introduced. CV Analysis remains deprecated.
