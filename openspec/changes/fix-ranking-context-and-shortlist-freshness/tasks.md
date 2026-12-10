# Tasks

## 1. Preserve relevant Ranking context under the request budget

- [ ] 1.1 Add request-budget regressions proving optional evidence is reduced before relevant candidate/project and role/responsibility context, and that final prompt, fingerprint, and visibility diagnostics agree; implement deterministic priority in `src/fitcv/ai_score.py` and verify `tests/test_ai_score.py` passes.
- [ ] 1.2 Remove premature candidate-summary compaction when unused request budget remains, preserving a bounded semantic floor and useful context; test long project objectives, achievements, business value, professional highlights, and responsibilities under exact and over-budget cases in `tests/test_ai_score.py`.

## 2. Prevent stale coverage from affecting shortlist admission

- [ ] 2.1 Add a regression where coverage fingerprint or completeness validation fails but stale `coverage`, `coverage_summary`, or `requirement_coverage` remains attached; prove only a fresh current assessment determines the shortlist tier and outcome.
- [ ] 2.2 Invalidate or shadow rejected derived coverage for the current selection while preserving historical records; verify stale coverage cannot re-enter through row construction and valid current fingerprints remain reusable in shortlist tests.

## 3. Align bounded reassessment with executable paths

- [ ] 3.1 Add regressions for retryable failure with a supported assessor, exhausted attempts, structural/unsupported failure, and no callback in the active runner; assert bounded attempts, reselection before capacity when reassessment resolves, and unresolved cases remain `U`.
- [ ] 3.2 Wire only the existing supported bounded reassessment mechanism into the active shortlist path where executable; otherwise preserve `U` and its reason without adding a new assessor or retry subsystem. Verify `tests/test_shortlist_selection.py` and the relevant pipeline shortlist tests.

## 4. Verify strong-fit progression

- [ ] 4.1 Add or update a provider-free integration regression proving Ranking request context priority, fresh shortlist coverage, `S/P → U → E` ordering, and unchanged AI-only order without introducing a CV Analysis stage.
- [ ] 4.2 Run the actual configured local pipeline with the supplied profile and job data where available; record redacted per-stage outcomes and model-visible Ranking-context checks for the Infineon AI-in-Strategy role if present. If absent or unavailable, state that explicitly and do not claim the named role was verified. Keep private profile/job content, credentials, and generated personal artifacts out of tracked files.
- [ ] 4.3 Run focused Ranking, evidence, Shortlisting, and pipeline tests plus `openspec validate fix-ranking-context-and-shortlist-freshness --strict --json`; record exact results and limitations.

## Workflow follow-up

- Keep the incremental Ranking evidence selector and its no-fixed-item-cap behavior unless comparable runtime evidence demonstrates that evidence preparation remains a material bottleneck.
- Do not broaden manual CV generation to bypass Screening or require fabricated ranks; preserve essential identity, provenance, and factual-integrity checks.
- Archive after implementation and verification are complete.
