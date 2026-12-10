# Tasks

## 1. Preserve relevant Ranking context under the request budget

- [x] 1.1 Add request-budget regressions proving redundant/lower-contribution evidence is reduced before relevant candidate/project and role/responsibility context, followed by remaining optional evidence and diagnostics; preserve useful project objectives, methods, achievements, business value, professional experience, and principal responsibilities.
- [x] 1.2 Remove premature candidate-summary compaction and excessive request variants; preserve the 25,000-character limit, deterministic essential-context floor, zero-optional-evidence fallback, and existing budget-failure behavior when the floor cannot fit.
- [x] 1.3 Prove the exact finalized serialization is reused for invocation and eligible retries with unchanged inputs, and that fingerprint/visibility diagnostics derive from it; preserve local token reuse and canonical evidence availability after prompt omission.

## 2. Prevent stale coverage from affecting shortlist admission

- [x] 2.1 Add regressions where fingerprint, completeness, or failure-derived validation rejects coverage while `coverage`, `coverage_summary`, or `requirement_coverage` remains attached; prove only a fresh current assessment determines tier and capacity outcome.
- [x] 2.2 Invalidate or shadow rejected derived coverage for current selection while preserving historical records; verify row construction cannot reuse stale values and valid current fingerprints remain reusable.

## 3. Align bounded reassessment with executable paths

- [x] 3.1 Add regressions for retryable failure with a supported assessor, exhausted attempts, structural/unsupported failure, and no active-path callback; assert bounded attempts, reselection before capacity when resolved, and unresolved cases remain `U`.
- [x] 3.2 Wire only the existing supported bounded reassessment mechanism into the active shortlist path where executable; otherwise preserve `U` and its reason without adding an assessor or retry subsystem.

## 4. Preserve truthful support states and positive-tier recall

- [x] 4.1 Add capacity-boundary regressions for global `S/P → U → E` ordering and positive-tier comparison using meaningful full, partial/transferable, and responsibility support without conflating `P` with `S` or introducing configurable weights.
- [x] 4.2 Cover relevance-only and missing assessment as `U`, explicit reviewed no-support as `E`, responsibility evidence without fabricated mandatory fulfillment, and preservation of confirmed Screening eligibility.
- [x] 4.3 Add a regression that uncertain seniority inference or professional experience alone does not hard-reject an explicitly identified student/entry-level role.

## 5. Measure normal Ranking preparation performance

- [x] 5.1 Measure Ranking preparation separately from provider latency in the canonical Candidate Profile and normal Top-50 workflow; record preparation time and the evidence preparation work needed to identify avoidable exhaustive ordering or serialization.
- [x] 5.2 Verify incremental complementary selection, local token reuse, and existing progress/cancellation behavior in that workflow; if measurements show material avoidable work, reduce it without adding workers, services, a persistent cache, or a new selection framework.

## 6. Verify existing direct and manual CV Generation actions

- [x] 6.1 Add integration regressions proving automatic handoff uses authoritative identity, candidate facts, usable source context, and valid Ranking results without optional diagnostic or CV Analysis gates.
- [x] 6.2 Exercise the existing manual action for a suitable overlooked job outside the final Top N, including an unranked job with usable source context; assert explicit selection is recorded and no score, rank, admission result, or evidence is fabricated.
- [x] 6.3 Verify Ranking-prompt omission leaves canonical candidate evidence available to generation, canonical Markdown finalization remains authoritative, PDF rendering is independent, and prior Ranking/CV artifacts remain available.
- [x] 6.4 Add a regression for the canonical profile revision/checksum fallback so an incomplete legacy handoff diagnostic cannot fail a direct Top-N CV path whose authoritative inputs and generation outcomes are valid.
- [x] 6.5 Add a manual-generation API regression proving a persisted source URL remains a usable job identity when the optional raw-fingerprint projection is absent; preserve the unranked state.
- [x] 6.6 Reconstruct a manual outside-cutoff handoff from authoritative ranking export and source-backed qualifiers when a legacy handoff item omits only `job_qualifiers`; reject unrelated malformed handoff data and preserve managed runtime profile revision.
- [x] 6.7 Use the authoritative managed runtime profile revision consistently in Ranking diagnostics and direct CV handoff construction, retaining checksum fallback when no revision exists.
- [x] 6.8 Normalize legacy resume metadata to the current five-stage pipeline and remove deprecated CV Analysis from resume boundaries and invalidation results.

## 7. Verify strong-fit progression with the required real-data regression

- [x] 7.1 Run the actual Infineon Working Student – AI in Strategy position with the canonical Candidate Profile as the initial real-data regression. Record the actual progression/exclusion reason at each applicable stage and inspect model-visible technical, strategic, project, and professional context. Do not force a score or Top N placement; if either named input is unavailable, mark this acceptance item incomplete and do not substitute another job.
- [x] 7.2 In the normal workflow, verify valid AI scoring, canonical AI-only final Top N selection, automatic direct generation for an eligible selected job, and manual recovery for a suitable overlooked/unranked job, including Markdown/PDF and history outcomes.
- [x] 7.3 Run focused Ranking, evidence, Shortlisting, CV Generation, and pipeline regressions plus `openspec validate fix-ranking-context-and-shortlist-freshness --strict --json`; record exact results, preparation measurements, and any incomplete real-data acceptance.

## Workflow follow-up

- Keep the incremental Ranking evidence selector and local token reuse; optimize only measured avoidable preparation work, without exhaustive unusable-evidence processing, additional workers, or services.
- Keep CV Analysis deprecated and preserve the existing five-stage pipeline, AI-only Ranking order, and direct Ranking-to-CV Generation path.
- Expand only the existing manual-selection action; preserve Screening constraints and prohibit fabricated ranking or candidate evidence.
- Archive after implementation and verification are complete.

## Verification Record (2026-12-10)

- Ranking, evidence, and Ranking artifact/contract tests: 252 passed, 1 skipped.
- Shortlisting and stage-runner tests: 59 passed.
- Pipeline, Ranking-to-CV worker, resume, and Stage 6/7 contract tests: 421 passed.
- Resume parity and legacy Stage 6/7 normalization tests: 47 passed.
- Manual outside-Top-N API regression: 1 passed when run in isolation. Running it after unrelated app/worker tests in the same pytest process collided with a shared SQLite runtime binding; it passed in a fresh process.
- CV workflow/render/generator tests: 321 passed, 1 failed. The remaining failure is `test_configured_missing_reference_fails_closed`: it expects a missing optional reference PDF to fail rendering, while the current renderer reports the reference as unavailable and still renders. This code path was not changed by this OpenSpec work.
- Strict OpenSpec validation: passed with no issues.
- Real Top-50 run with the canonical Candidate Profile: the Infineon Working Student – AI in Strategy job passed Enrichment, Screening, Shortlisting, and Ranking; it received AI score 0.84 and final rank 1. The model-visible prompt retained technical, strategic, project, and professional context. Ranking produced 49 valid scores, 1 `input_budget_exceeded`, and an AI-only Final Top 15. The target's CV Markdown reached `review_required`; PDF status was reported independently as failed (`render_check_failed`). The run itself ended failed because its legacy handoff diagnostic omitted the managed profile revision; this is corrected and covered by focused regressions, but the complete 50-job run was not repeated after the correction.
- A separate isolated manual recovery replay used the real outside-Top-15 Ranking export and source context at rank 16 (score 0.56). The corrected worker produced Markdown in `review_required`; PDF rendering failed independently with `render_check_failed`. The original Ranking run and its CV history remained untouched.
- Ranking preparation, measured without provider latency: 49 finalized request builds took 1.1433 seconds total, 0.1474 seconds maximum, with 24,126–24,986 serialized characters. All sampled requests retained technical, strategic, project, and professional context. A post-run preparation replay of the actual profile and 50 jobs scored 114 evidence items/job (5,700 total) in 12.6512 seconds total (0.2315 median, 0.6179 maximum); Ranking input construction took 1.9083 seconds total. The selector keeps its incremental complementary coverage and per-item token reuse; measured preparation was not a material share of the live run, so no additional selection machinery was added.
- The captured full-workflow limitation is the unscored budget-overflow job and the CV/PDF outcomes above. No substitute job or forced score was used.
