# Tasks

## 1. Storage Contract

- [x] 1.1 Add append-only CV artifact metadata and protected-byte references with run/job lineage, attempt kind, parent identity, checksum, status, and idempotency key; verify migration and duplicate/conflict tests pass.
- [x] 1.2 Reuse existing protected artifact storage and retention boundaries without duplicating CV bytes in logs or SQLite blobs; verify private-content and cleanup contract tests pass.

## 2. Markdown Capture

- [x] 2.1 Persist initial, repair, merge, regeneration, and trim Markdown candidates before validation or replacement; verify exact bytes, checksums, lineage, and append-only history in focused generation tests.
- [x] 2.2 Persist candidates when validation or structural checks fail, and preserve prior candidates when provider or repair calls raise; verify failure-path tests retain every produced Markdown file.

## 3. PDF Capture

- [x] 3.1 Copy every produced PDF to a unique protected artifact path before proof or acceptance checks; verify repeated renders cannot overwrite or cross-associate artifacts.
- [x] 3.2 Record `invalid`, `failed`, or `unavailable` render outcomes without fabricating bytes; verify PDF-proof failure and renderer-failure tests persist correct metadata.

## 4. Continuation And Acceptance

- [x] 4.1 Finalize artifact records per CV item and continue unrelated items after validation or render failure; verify one failed item does not abort later items.
- [x] 4.2 Keep accepted-version, submission-clearance, normal download, and existing bounded retry behavior unchanged; verify invalid artifacts cannot enter accepted or submission paths.

## 5. Integration Verification

- [x] 5.1 Run focused artifact-persistence, pipeline, renderer, and storage tests, then run the relevant full test subset; verify fresh output covers Markdown history, PDF history, idempotency, failure isolation, and strict acceptance.

## Workflow follow-up

- Archive this change after implementation and review requirements are satisfied.
