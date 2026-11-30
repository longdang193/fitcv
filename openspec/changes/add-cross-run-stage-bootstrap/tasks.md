# Tasks

## 1. Source-run bootstrap contract

- [ ] 1.1 Add `source_run_id` / `reuse_run` input to the existing pipeline trigger path and verify a valid request creates a distinct replay run ID.
- [ ] 1.2 Load the source run checkpoint and construct the state immediately before `start_stage`; verify `cv_generation` replay restores predecessor inputs through `cv_analysis`.
- [ ] 1.3 Reject missing source runs, invalid stages, unreadable checkpoints, and missing predecessor inputs with actionable boundary diagnostics; verify no full-run fallback occurs.

## 2. Fresh selected-stage execution

- [ ] 2.1 Clear or exclude selected-stage and downstream outputs from the bootstrap payload; verify prior `cv_results` cannot satisfy a `cv_generation` replay.
- [ ] 2.2 Route replay through the existing pipeline executor with current code and configuration; verify changed prompt, serializer, or renderer behavior executes without upstream provider calls.
- [ ] 2.3 Persist replay lineage with source run, selected stage, reused stages, executed stages, and checkpoint checksum; verify metadata survives run reload.

## 3. Failure isolation and artifact integrity

- [ ] 3.1 Apply the existing canonical retry policy only to replayed work; verify retry exhaustion persists explicit item failure and does not rerun inherited stages.
- [ ] 3.2 Preserve source-run state and artifacts while writing replay outputs to the new run; verify source checksums and statuses are unchanged after replay.
- [ ] 3.3 Reuse immutable predecessor artifacts by reference or copy-on-write as required; verify missing retained artifacts produce a boundary diagnostic without mutating source data.

## 4. Verification and operator documentation

- [ ] 4.1 Add focused tests for valid bootstrap, missing predecessor state, stale selected-stage output exclusion, source immutability, lineage, and sibling-item failure isolation; verify the focused test command passes.
- [ ] 4.2 Add operator documentation for `source_run_id`, `start_stage`, and optional `stop_after_stage`; verify the documented CV-generation replay command runs against a controlled fixture.
- [ ] 4.3 Run existing full-run and same-run continuation tests; verify their behavior and artifact contracts remain unchanged.
