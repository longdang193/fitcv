# Proposal

## Why

Fresh probes repeat completed upstream stages even when only a late-stage prompt, serializer, renderer, or policy changed. This slows verification and encourages reuse of stale CV-generation results. FitCV already persists checkpoints and supports stage-bounded execution, but operators cannot select a prior run as the source for a new run.

## What Changes

- Add an explicit cross-run stage bootstrap input using a prior `source_run_id` and an existing `start_stage`.
- Create a new run identity that inherits only the compatible predecessor state before the selected stage.
- Execute the selected stage and downstream work with current code and configuration; never silently reuse the selected stage output.
- Persist source-run lineage, inherited stages, and executed stages with the new run.
- Preserve source-run state and artifacts unchanged.
- Apply existing retry and item-failure isolation rules to replayed work.
- Return an actionable boundary diagnostic when required predecessor state is unavailable; do not silently restart the full pipeline.

## Capabilities

### New Capabilities

- `cross-run-stage-bootstrap`: Start a new pipeline run from a selected stage by reusing compatible persisted predecessor state and artifacts from a specified source run.

### Modified Capabilities

- None.

## Impact

- Pipeline trigger or probe interfaces gain source-run selection and stage-bootstrap inputs.
- Existing checkpoint loading, stage invalidation, artifact persistence, retry policy, and failure isolation remain authoritative.
- CV-generation replay initially targets the `cv_generation` stage and may later generalize to other stages.
- No new cache service, replay database, external dependency, or global request lock is required.
