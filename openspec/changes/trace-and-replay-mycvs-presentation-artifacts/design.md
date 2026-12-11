# Design

## Context

See `proposal.md` for motivation. Review of the pinned implementation supports deterministic presentation replay but identifies missing durable provider-output persistence and semantic lineage binding. It also warns that nested retry loops can exceed the configured retry budget and that item failure counts can incorrectly turn a partially successful batch into a failed stage/run. Existing CV replay, composition, serialization, validation, rendering, retry, and item-processing paths remain the execution boundary.

## Goals / Non-Goals

**Goals:** Separate reusable source evidence from versioned visible output; persist and safely replay provider output; use existing item boundaries and canonical retry behavior; preserve independent item progress after an item failure; tie PDF acceptance to exact Markdown and render settings; close canonical-profile evidence gaps using existing profile and evidence concepts.

**Non-Goals:** Add a pipeline stage, writer/critic agent, provider retry framework, new taxonomy service, event-sourcing system, broad validator, or upstream rerun for formatting alone. Do not retry an already exhausted provider request in an outer loop. Do not infer GPA, thesis, or other unsupported candidate facts. Do not use subjective word count as a hard failure gate.

## Decisions

- **Diagnose output provenance before replay.** Trace artifact URL/path, handoff identity, checksum, runtime/code revision, reuse decision, checkpoint inputs, and renderer proof. Do not infer a serializer regression from an unchanged checksum alone.
- **Keep two identities with distinct jobs.** Retain the current full generation fingerprint for exact final-artifact reuse. Add a semantic generation-content fingerprint for provider-output reuse. It covers candidate/job/analysis identity, relevant profile revision, evidence content and authorization/source identity, ranking handoff, selected semantic claims/records, and provider-output schema. It excludes presentation contract, Markdown template/style, PDF renderer settings, provider availability/credentials, current model selection, and validation policy. Recompute and compare the semantic binding; a present non-empty fingerprint string alone is not proof. Revalidate under current policy after replay. Do not require whole-configuration equality or remove the existing exact-artifact fingerprint gate.
- **Persist provider output at the validated attempt boundary.** Persist validated structured output immediately after a successful provider response and before local composition, with attempt ID, content-plan identity, semantic input fingerprint, schema version, and checksum. Store it in a dedicated immutable table in the existing control-plane database; keep Markdown/PDF artifact types unchanged, and delete provider-output rows with their archived run. Do not store raw HTTP data, credentials, full prompts, or duplicate profile content in diagnostic logs. For targeted repair/section merge, retain the authoritative effective pre-presentation content or minimal merge/selection evidence needed to reproduce it; a single mutable field that silently overwrites earlier attempts is unsafe.
- **Replay through one production path.** Saved-output lookup may cross presentation revisions only when semantic identity and lineage match. Recompose with current deterministic composition/serialization, then pass through current grounding validation, artifact finalization, and render acceptance. `replayed` describes composition, not final acceptance. Return the lineage actually used. Missing/corrupt/incompatible saved output or failed replay is an explicit item-scoped replay outcome; preserve any prior accepted artifact and do not silently invoke a provider or fail unrelated items.
- **Keep retry ownership canonical and item scoped.** The canonical LLM runtime policy owns provider-request retries. Outer pipeline boundaries isolate items and persist outcomes; they must not restart a provider request after its canonical budget is exhausted or multiply nested retry limits. Retry an item only as allowed by canonical classification/budget. On exhaustion, persist an explicit item-level failure and continue independent items. Item failures do not make stage/run terminally failed when the batch completed its independent work. Only shared/global failures (for example unavailable shared persistence needed to record outcomes) may abort the stage/run.
- **Version visible presentation independently.** Add a presentation revision to visible-output identity. Never accept old Markdown as current solely because stored validation passes. Render proof binds Markdown checksum, presentation revision, renderer configuration identity, PDF checksum, and acceptance result. Any mismatch invalidates prior proof. Keep provenance metadata non-sensitive.
- **Extend canonical evidence contract, not parallel presentation-only fields.** Register project capability/domain/responsibility/technology tags, project business value, and certification focus data in the canonical profile schema and typed evidence model. Select up to three distinct grounded concepts with existing relevance/evidence ranking, preserving intact terms such as `CI/CD`. Add no taxonomy service or LLM classification call.

## Risks / Trade-offs

- [Legacy records may lack replayable structured evidence] -> Return replay unavailable for that item; do not silently call a provider or present old Markdown as current.
- [Semantic fingerprint can be too broad or too narrow] -> Reuse existing content-plan and evidence identities, explicitly exclude presentation-only fields, and test changed evidence/handoff rejection plus presentation-only acceptance.
- [Repair output may not equal one provider response] -> Persist the authoritative effective content boundary and source attempt/merge identities; avoid a general event-sourcing framework.
- [Nested retries may consume excess calls/time] -> Keep one canonical retry owner and assert actual provider attempt count in tests.
- [Presentation revision not bumped when behavior changes] -> Centralize revision ownership and test that it changes visible-output identity.
- [Different serializer paths can drift] -> Exercise supported production paths with exact visible-output assertions and shared projection fixtures.
- [Profile fields may contain ungrounded tags] -> Preserve source evidence and enforce the three-item cap after candidate selection without inventing concepts.

## Migration Plan

1. Capture current artifact and runtime lineage; identify the path that returned the unchanged checksum.
2. Add attempt-scoped provider-output persistence and semantic identity while retaining legacy records as source evidence only.
3. Add compatible saved-output lookup and deterministic replay through the existing composition and acceptance lifecycle.
4. Verify canonical retry budget, per-item failure persistence/continuation, and shared-failure behavior.
5. Extend canonical profile evidence support and route supported composition paths through the same projection.
6. Rebuild Markdown/PDF proof for a representative persisted run; compare identities and verify page count without a provider call.
7. Roll back by reverting revision-aware reuse behavior; retain old artifacts as historical outputs, not proof for the new revision.
