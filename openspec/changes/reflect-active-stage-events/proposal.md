# Proposal

## Why

Live run events reported CV generation as active while the persisted stage record remained `skipped`. The run detail therefore exposed stage state that contradicted the worker's current activity, making lifecycle progress harder to trust during long provider calls.

## What Changes

- Persist the canonical stage as running when an active-stage start or progress event is recorded for an active run.
- Preserve the stage's terminal state when late or duplicate events arrive after completion.
- Keep stage progress and event persistence consistent for supported active-stage events.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `stage-progress-persistence`: require active stage records to reflect in-flight start and progress events until a terminal stage transition is persisted.

## Impact

The change affects SQLite pipeline event persistence and run detail stage projection. Confirmed callers include enrichment heartbeats and CV-generation start events. Existing stage snapshot reconciliation remains responsible for terminal stage outcomes.
