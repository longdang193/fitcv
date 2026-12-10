# Proposal

## Why

Ranking can compact relevant candidate and job context before removing optional retrieved evidence, which may hide project objectives, achievements, and responsibilities needed to assess interdisciplinary fit. Shortlisting can also reject stale coverage fingerprints yet pass the rejected derived coverage into admission, while retry eligibility is not consistently connected to an executable bounded reassessment path.

## What Changes

- Keep relevant candidate facts and source-backed role requirements/responsibilities ahead of optional retrieved evidence when reducing a request to the existing 25,000-character budget; compact substantive context only as needed and preserve omission diagnostics.
- Prevent coverage rejected for freshness, completeness, or failure-derived reasons from influencing current shortlist admission; rebuild from current authoritative candidate evidence and job requirements while retaining historical records for inspection.
- Align bounded reassessment behavior with the active shortlist runner: retry only eligible failures when an existing assessor can execute the retry within its bounded policy; otherwise retain `U` without inventing a retry mechanism.
- Keep the global `S/P → U → E` shortlist order, factual support semantics, AI-only ranking order, and direct five-stage path. Do not expand manual generation to bypass Screening or require fabricated ranks.
- Verify a targeted strong-fit job, including the Infineon AI-in-Strategy role if present in the supplied local data, through existing stages and inspect model-visible Ranking context and persisted stage outcomes without storing private profile contents.
- Retain the current incremental evidence selector unless comparable production measurements show evidence preparation remains a material bottleneck.

## Capabilities

### New Capabilities

- `ai-ranking`: Preserve substantive candidate and role context before optional evidence during request-budget reduction.
- `job-shortlisting`: Reject stale derived coverage for current admission and align bounded reassessment with executable retry paths while retaining unresolved `U` semantics.

### Modified Capabilities

None. The OpenSpec root has no synchronized main capability specifications; these deltas establish the affected capabilities for later synchronization.

## Impact

- Ranking request construction and focused tests: `src/fitcv/ai_score.py`, `tests/test_ai_score.py`.
- Shortlist freshness, retry wiring, and focused tests: `src/fitcv/pipeline_stage_runner.py`, `src/fitcv/shortlist_selection.py`, and shortlist integration tests.
- Targeted runtime verification through the existing pipeline and local configuration. Candidate profile contents, credentials, and raw job payloads remain local and are not added to repository artifacts.
- No new stage, retrieval engine, scorer, retry framework, ranking order, service, or manual-selection bypass is introduced.
