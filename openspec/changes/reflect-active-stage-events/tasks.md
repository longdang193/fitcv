# Tasks

## 1. Persist active stage state

- [x] 1.1 Add regression tests showing enrichment progress and CV-generation start events move the matching active stage to running with event-derived totals.
- [x] 1.2 Update canonical SQLite event persistence to apply those stage transitions atomically and leave terminal stages unchanged; verify focused store tests pass.
- [x] 1.3 Verify equal duplicate event delivery does not repeat stage-state side effects.

## 2. Verify integration

- [x] 2.1 Run the backend lifecycle and pipeline persistence test suites, then validate this OpenSpec change with `openspec validate reflect-active-stage-events --strict`.
