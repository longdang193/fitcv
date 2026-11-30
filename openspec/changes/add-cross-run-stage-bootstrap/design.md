# Design

## Context

The pipeline already accepts bounded execution and checkpoint payloads, restores `PipelineState`, and persists run artifacts. The missing path is selecting a completed run as predecessor for a new run. The first target is `cv_generation`, where repeated upstream enrichment, ranking, and analysis work makes prompt and renderer verification slow.

## Goals / Non-Goals

**Goals:**

- Bootstrap a new run from the state boundary immediately before `start_stage`.
- Reuse existing checkpoint and artifact persistence rather than adding a cache subsystem.
- Execute the selected stage with current code and configuration.
- Preserve source-run immutability and record lineage.
- Keep existing retry, diagnostics, and item-failure isolation behavior.

**Non-Goals:**

- No separate replay engine, cache database, or global request lock.
- No automatic full-run fallback when predecessor state is missing.
- No source commit, prompt hash, renderer version, or unrelated configuration gate.
- No generalized replay support for every stage in the first implementation.

## Decisions

### 1. Fork terminology and identity
Use `source_run_id` (or the equivalent `reuse_run` CLI input) for cross-run bootstrap. Keep same-run continuation separate from cross-run reuse. Always allocate a new run ID so source and replay lifecycle remain independently inspectable.

### 2. Pre-stage checkpoint boundary
Build the bootstrap payload from the source state immediately before the requested stage. For `cv_generation`, retain inputs through `cv_analysis`, then clear or omit `cv_results`, generation debug records, and later outputs. This prevents stale selected-stage output from satisfying the replay request.

### 3. Existing executor remains authoritative
Pass the sanitized checkpoint payload into the existing `run_pipeline()` path with `start_stage` and optional `stop_after_stage`. Do not add a second execution loop. Existing stage sequencing, persistence, retry, and settlement code remains the source of truth.

### 4. Artifact reuse
Reuse immutable predecessor artifacts by reference or existing artifact-store mechanisms. Copy only artifacts required by the new stage or retention rules. Record source run, checkpoint checksum, reused stages, and executed stages in replay metadata. Never mutate source paths in place.

### 5. Minimal boundary validation
Validate source existence, stage validity, required predecessor fields, checkpoint readability, and artifact availability. Report the missing boundary directly. Do not add broad compatibility checks that reject valid verification after prompt, serializer, renderer, or implementation changes.

### 6. Failure handling
Apply the canonical retry policy only to newly executed work. Persist item-level failures after retry exhaustion and continue independent items. Permit stage/run termination only for existing shared or global failure classes.

### 7. Shared versus item-scoped bootstrap validation
Classify bootstrap prerequisites before execution. Missing source run, invalid stage, unreadable shared checkpoint, or missing shared schema is a bootstrap-level failure. Missing or incompatible predecessor data or artifacts for one CV item is an item-scoped ineligibility/failure; complete sibling items remain runnable. If no item remains runnable, return an explicit aggregate outcome without falling back to a full run.

### 8. Selected-stage input contract
For `cv_generation`, validate only the declared predecessor contract consumed by the current stage, including the `ranking_cv_handoff_v1` identity and required structural invariants from the maintained `mycvs_v1` schema. Do not add commit, prompt, renderer-version, or unrelated configuration gates. Apply contract failures per item when the input is item-scoped.

### 9. Replay-owned retention
Before selected-stage execution, copy or pin every predecessor artifact required by replay execution or replay retention into the replay run's existing protected artifact boundary. Record source lineage and checksums. Source references may remain diagnostic lineage, but replay execution must not depend on bytes that source-run retention can later delete.

### 10. Execution identity and fresh-output boundary
An interrupted continuation of one logical replay operation reuses its execution identity; a deliberate later replay receives a new execution identity. The selected stage and downstream stages do not read selected-stage Markdown, PDF, debug records, or target-stage cache from the source run. Inherited upstream inputs remain reusable.

## Risks / Trade-offs

- [Old runs may lack a usable predecessor checkpoint] -> return an actionable boundary diagnostic and add persistence only at existing stage boundaries when required.
- [Referenced source artifacts may be deleted by retention] -> record references plus checksums and copy only artifacts needed for replay retention.
- [Replay may execute with materially changed upstream assumptions] -> keep existing factual-integrity and stage-boundary checks; avoid unrelated version gates.
- [New run metadata may be incomplete] -> make lineage persistence part of the replay acceptance tests.
- [A partially valid source run may be rejected too broadly] -> classify shared and item-scoped prerequisites before execution and test mixed valid/invalid inputs.
- [Replay dependencies may outlive source retention] -> make required predecessor bytes replay-owned before execution and verify source expiry does not break replay.

## Migration Plan

1. Verify runs with a readable predecessor boundary retain the state needed for `cv_generation`; overall source-run success is not required.
2. Add the source-run bootstrap path and lineage metadata.
3. Run focused replay tests, then one isolated CV-generation probe.
4. If bootstrap is unavailable or invalid, leave existing full-run and same-run continuation paths unchanged.
5. Roll back by disabling the new source-run input; no existing run data requires migration.
