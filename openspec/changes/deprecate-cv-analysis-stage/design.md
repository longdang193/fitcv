# Design

## Context

See `proposal.md` for motivation and `specs/end-to-end-cv-generation/spec.md` for observable requirements. The current pipeline still imports CV Analysis orchestration, validates `cv.workflow.enabled` and `cv.workflow.mode`, and contains direct-generation helpers alongside legacy paths. The current change `integrate-langgraph-cv-generation-ui` specifies preserving those execution paths and an explicit rollback/cutover gate; this change supersedes those decisions while preserving its still-applicable artifact integrity, authorization, projection, and regression coverage.

## Goals / Non-Goals

**Goals:** One normal Ranking-to-LangGraph path; internal deterministic evidence/context preparation; five visible pipeline stages; historical record and artifact readability; item-level failure isolation; normal settings and recovery behavior.

**Non-Goals:** A second evidence-retrieval system, legacy generation runtime, per-run workflow selector, formal promotion framework, new artifact service, or reimplementation of existing rendering/download checks.

## Decisions

1. **Ranking owns job selection; generation validates only essential inputs.** Iterate the authoritative final ranked output in its existing order. Remove the CV Analysis fit/readiness gate. Before each job's graph invocation, validate job/run identity, candidate/profile provenance, usable job context, and attributable evidence. Missing optional retrieval results and fit labels become diagnostics; unusable essential inputs fail only that job. This avoids a competing admission contract while retaining trust-boundary checks.

2. **Prepare context inside the generation boundary using existing utilities.** Build the Researcher input from the ranked job, enriched requirements, canonical candidate profile, and evidence retrieval utilities already in the repository. Keep preparation deterministic and internal to CV Generation; do not create a separately scheduled stage or another analysis agent. The Composer and independent Validator retain their current responsibilities.

3. **Use one routing path and remove mode selection.** Route ordinary runs and new generation attempts to LangGraph directly after Ranking. Remove incumbent/test/production routing and the workflow enable/disable switch. Normalize or ignore stale persisted values before effective configuration validation; preserve actionable validation for still-supported settings. Keep `cv.workflow.max_rounds` with default three and existing effective run configuration snapshots. Do not retain a rollback selector or automatic fallback.

4. **Separate historical reads from current execution.** Keep decoding and displaying stored `cv_analysis` rows, original stage/job identities, diagnostics, and artifacts. Do not create analysis rows for new attempts or execute legacy analysis/generation code to continue a run. A continuation uses compatible authoritative ranked inputs and current generation; regenerate only missing/incompatible context needed by that attempt. Never rewrite historical snapshots, rows, or artifact identities.

5. **Preserve artifact and worker boundaries.** Reuse existing reservation, checkpoint, attempt/version lineage, idempotency, accepted-Markdown persistence, PDF proof, archive inventory, authorization, and settlement contracts. Attribute new failures to CV Generation and isolate them per run-job. A PDF failure must not invalidate accepted Markdown or block another job or format.

6. **Keep the frontend projection at five stages.** Keep one CV Generation stage for new and historical records, deduplicate run-jobs across historical analysis and generation records, and retain diagnostics/artifact access. Keep Bookmark and MD/PDF/ZIP actions supported by backend capabilities; remove obsolete analysis navigation and actions. Settings expose only controls that affect the current workflow.

7. **Verify the ordinary path, not an activation mode.** Add focused boundary, failure, replay/regeneration, persistence, download, projection, and settings tests. Exercise a new run without special workflow overrides and confirm the stage transition and effective settings. Use existing acceptance procedures for actual provider-backed usage; it is not a separate feature-activation gate.

## Risks / Trade-offs

- **An essential provenance or evidence check is removed with the old gate** → Inventory and test every check at the new Ranking-to-generation boundary before deleting old orchestration; reject only the affected job when its trust-boundary data is invalid.
- **Historical records are accidentally rewritten or counted twice** → Keep historical decoding/projection separate from new-run stage creation and add mixed-history identity/count tests.
- **A legacy caller still invokes analysis or incumbent generation** → Trace replay, regeneration, stage progression, and worker settlement before removal; route all new attempts through the canonical entry and test call boundaries.
- **Stale saved settings prevent the new route** → Normalize retired keys before effective validation and test settings loaded from old snapshots as well as fresh defaults.
- **Broad deletions remove reusable retrieval logic** → Remove only orchestration and stage-specific settings; retain and test shared evidence/retrieval helpers with current callers.
- **PDF defects obscure successful generation** → Keep Markdown publication independent and require exact PDF identity/proof before exposing PDF capability.

## Migration Plan

1. Add tests for direct Ranking-to-generation routing, essential handoff checks, item-level failure, history projection, and current artifact behavior.
2. Move context preparation and remaining necessary validations to the direct generation boundary; route replay, regeneration, checkpoints, and settlement through LangGraph.
3. Remove new-run CV Analysis execution, fit admission, legacy mode/enablement switches, and retired settings while retaining historical decoding and shared helpers.
4. Align the five-stage frontend and active settings/actions with the backend contract.
5. Run focused automated verification, then exercise the normal no-override application path and fix demonstrated integration issues. Do not rewrite stored run data. If a rollback is needed, restore a previous code release; do not retain a parallel runtime selector.

## Open Questions

None. The change intentionally leaves provider/model and renderer selection under their existing configuration contracts.
