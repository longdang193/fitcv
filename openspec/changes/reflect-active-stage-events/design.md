# Design

## Context

See proposal.md for the observed lifecycle mismatch. Stage rows are written from pipeline stage snapshots, while `RunEvent` records are persisted through the SQLite process-event path. Enrichment work heartbeats and CV-generation start events therefore reach the event journal before a terminal stage snapshot, leaving the stage row at its prior `skipped` state during provider work.

## Goals / Non-Goals

**Goals:**
- Promote the canonical enrichment or CV-generation stage row to `running` when its active-work event is durably recorded for an active run.
- Keep duplicate starts idempotent and avoid overwriting terminal stage states.
- Keep event and stage-state mutation in the same SQLite transaction when SQLite is available.

**Non-Goals:**
- Redesigning stage snapshots, worker ownership, or run-level progress semantics.
- Changing the number of completed stages reported by run detail.

## Decisions

- Handle the existing `enrich_heartbeat` work-start/work-progress operations and `layer4_cv_generation_started` operation in the pipeline event persistence path. The CV payload identifies `cv_generation` and its selected generation total; enrichment heartbeats identify active work and may include the fresh-job total. This uses existing worker events and avoids adding a parallel lifecycle protocol.
- Update the matching `run_stage_executions` row only while the parent run is active and the stage is pending, skipped, or running. This repairs the observed skipped-to-running transitions while making duplicate events harmless and preventing late events from replacing succeeded, partial, failed, or cancelled state.
- Perform the stage update in the same SQLite transaction as the event insert. If SQLite persistence falls back to the existing journal path, the stage update is not reported as durable; normal stage snapshot reconciliation remains authoritative for terminal state.

## Risks / Trade-offs

- [An active-work event may be missing] → Existing stage snapshots still determine terminal status; this change improves visibility when the canonical event is present.
- [A delayed event could arrive after finalization] → Check the parent run and stage terminal state before mutation.
