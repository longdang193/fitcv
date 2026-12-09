# Proposal

## Why

The target FitCV architecture makes Stage 6 ranking an AI-only, evidence-preserving decision and makes Stage 7 a single grounded CV workflow that separates content quality, human review, and PDF production. The reviewed implementation already contains useful ranking, evidence, validation, persistence, and rendering primitives, but the assessment identifies behavior that can still cross those stage boundaries: personalized ordering, incomplete evidence handoff, secondary fit rejection, noncanonical rendering, and conflated review/PDF outcomes.

This change turns the Figma board contract into implementation-ready requirements without treating release-readiness benchmarking, rollout approval, or latency/cost evidence as immediate blockers. A source review of commit `fda41f1dc6a55d904922d807a3f19831824338ef` identified a two-item ranking-evidence cap, omitted compact project/work context, and an enrichment-fallback flag that blocks ranking even when raw job text is usable. These are potential progression failures for jobs that reach Stage 6; they did not cause the Infineon job's observed Stage 5 exclusion in run 1018.

## What Changes

- Define the Stage 6 contract from Pareto Top 50 to a configurable final Top N using the existing `pipeline.final_top_n` setting: valid finite `ai_score` entries alone determine authoritative order, the current default remains unchanged, and Top 30 is supported when a broader selection is configured. Manual CV selection may hand off an identified job outside that cutoff without changing or rewriting the AI ranking.
- Preserve validated shortlist evidence, qualifiers, gaps, score/status, job identity, JD references, profile revision, versions, and provenance across the Stage 6 to Stage 7 handoff.
- Keep the 12,000-character ranking request bounded while ensuring Stage 7 can retrieve additional canonical evidence instead of treating the ranking prompt as the evidence database.
- Preserve complementary, source-grounded project and professional evidence in the bounded ranking request when it supports distinct job dimensions; do not make a fixed evidence-item count a product invariant.
- Permit holistic scoring from a usable source job description when structured enrichment falls back, while keeping missing extracted facts explicit and never fabricating them.
- Make the ranking rubric reflect actual hiring intent across interdisciplinary, applied AI, business, strategy, internship, working-student, entry-level, and professional roles; use relevant project objectives, methods, achievements, business value, and professional context, and honor explicit acceptance of academic, independent-project, or transferable evidence without requiring professional tenure or exact technology matches.
- Reconcile the runtime's current 25,000-character constant with this change's approved 12,000-character request contract; do not silently change the contract while improving evidence selection.
- Make invalid or unscored AI results status-only and keep promotion override records auditable with operator, reason, strategy/version, evidence-gate state, timestamp, and readable persistence.
- Define a fixed-order Stage 7 orchestrator: evidence planning, `CREATE CV`, explicit `ADJUST CV`, unified validation, targeted retries, safe grounded fallback with final hard checks, review-state resolution, exact myCVs Markdown rendering/validation, and mandatory PDF generation.
- Require factual integrity/provenance and exact myCVs Markdown schema as hard constraints; treat ATS/recruiter quality as an optimization objective and approximately 580 words as an adjustment target, not a new hard gate unless an authoritative requirement says otherwise.
- Require review-required CVs to produce and persist a post-conversion-verified PDF while blocking submission until mandatory review is complete; classify converter or artifact-acceptance failure as technical recovery/failure, never as human review success.
- Integrate the existing myCVs converter for both optional-review and mandatory-review states; do not create a replacement converter in this change.
- Preserve historical personalized artifacts and legacy statuses as read-only compatibility data while preventing new runs from emitting or consuming personalized ranking fields.
- Remove redundant optional-metadata and legacy readiness predicates between valid ranking and CV generation while retaining true job identity, source/provenance, and handoff-integrity checks; expose stage outcomes and exclusion reasons to the operator.

## Capabilities

### New Capabilities

- `ai-ranking`: AI-only final ranking, evidence-preserving Stage 6 handoff, score/status validation, and auditable promotion overrides.
- `cv-analysis-generation`: Unified grounded CV analysis and generation workflow with explicit adjustment, validation, review, PDF, persistence, and submission states.

### Modified Capabilities

None. No maintained capability specs currently exist in `openspec/specs/`; the in-flight `requirement-aware-job-shortlisting` change remains the owner of its shortlist-admission proposal and is not duplicated here.

## Impact

- Ranking contract and orchestration: `src/fitcv/ranking_contract.py`, `src/fitcv/ranking.py`, `src/fitcv/pipeline_stage_runner.py`, and ranking exports.
- Stage handoff and evidence: `src/fitcv/ai_score.py`, `src/fitcv/evidence.py`, `src/fitcv/contracts.py`, `src/fitcv/pipeline.py`, and stage artifact/persistence modules.
- CV analysis and generation: `src/fitcv/agentic_cv_analysis.py`, `src/fitcv/agentic_cv_generation.py`, `src/fitcv/late_stage_contract.py`, `src/fitcv/validator.py`, and `src/fitcv/cv_generator.py`.
- Canonical rendering and configuration: `config/policy/cv.yaml`, `src/fitcv/cv_presets.py`, and the existing myCVs conversion path.
- Tests and documentation: ranking, pipeline, analysis, generation, rendering, persistence, resume, and operator-inspection tests plus the relevant pipeline/configuration documentation.
- No new service, model provider, converter, or dependency is required.
- Deferred from this change: release-readiness risk assessment, performance/cost gates, rollout approval, and benchmark closure. These remain follow-up evidence after behavior is aligned.
