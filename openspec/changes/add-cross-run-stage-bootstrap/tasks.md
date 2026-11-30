# Tasks

## 1. Source-run bootstrap contract

- [x] 1.1 Add `source_run_id` / `reuse_run` input to the existing pipeline trigger path and verify a valid request creates a distinct replay run ID.
- [x] 1.2 Load the source run checkpoint and construct the state immediately before `start_stage`; verify `cv_generation` replay restores predecessor inputs through `cv_analysis`.
- [x] 1.3 Reject missing source runs, invalid stages, unreadable checkpoints, and missing predecessor inputs with actionable boundary diagnostics; verify no full-run fallback occurs.

## 2. Fresh selected-stage execution

- [x] 2.1 Clear or exclude selected-stage and downstream outputs from the bootstrap payload; verify prior `cv_results` cannot satisfy a `cv_generation` replay.
- [x] 2.2 Route replay through the existing pipeline executor with current code and configuration; verify changed prompt, serializer, or renderer behavior executes without upstream provider calls.
- [x] 2.3 Persist replay lineage with source run, selected stage, reused stages, executed stages, and checkpoint checksum; verify metadata survives run reload.

## 3. Failure isolation and artifact integrity

- [x] 3.1 Apply the existing canonical retry policy only to replayed work; verify retry exhaustion persists explicit item failure and does not rerun inherited stages.
- [x] 3.2 Preserve source-run state and artifacts while writing replay outputs to the new run; verify source checksums and statuses are unchanged after replay.
- [ ] 3.3 Reuse immutable predecessor artifacts by reference or copy-on-write as required; verify missing retained artifacts produce a boundary diagnostic without mutating source data.

## 4. Verification and operator documentation

- [x] 4.1 Add focused tests for valid bootstrap, missing predecessor state, stale selected-stage output exclusion, source immutability, lineage, and sibling-item failure isolation; verify the focused test command passes.
- [ ] 4.2 Add operator documentation for `source_run_id`, `start_stage`, and optional `stop_after_stage`; verify the documented CV-generation replay command runs against a controlled fixture.
- [ ] 4.3 Run existing full-run and same-run continuation tests; verify their behavior and artifact contracts remain unchanged.

## 5. Review Corrections

- [ ] 5.1 Split shared bootstrap failures from item-scoped predecessor failures; verify one missing CV item input produces persisted item ineligibility while valid siblings execute, and all-invalid input produces an explicit aggregate outcome.
- [ ] 5.2 Validate `cv_generation` predecessor state against the current `ranking_cv_handoff_v1` and structural input contract without commit, prompt, renderer-version, or unrelated configuration gates; verify both readable-valid and semantically-incompatible fixtures.
- [ ] 5.3 Copy or pin replay-required predecessor artifacts into replay-owned protected storage before selected-stage execution; verify source retention/deletion cannot remove bytes needed by replay and source checksums remain unchanged.
- [ ] 5.4 Exclude source `cv_generation` Markdown, PDF, debug records, and target-stage cache while retaining upstream inputs; verify prompt, serializer, and renderer changes execute fresh.
- [ ] 5.5 Distinguish interrupted continuation identity from deliberate replay identity; verify interrupted replay is idempotent while a later deliberate replay receives a new execution-scoped identity.
