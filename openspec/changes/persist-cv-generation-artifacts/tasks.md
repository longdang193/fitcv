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

## 6. Review Corrections

- [x] 6.1 Move Markdown capture to the first composed-output boundary before structural/content validation; verify validation exceptions retain exact bytes and no-provider-payload cases remain metadata-only.
- [x] 6.2 Allocate stable attempt/artifact identity once per logical operation; publish without overwrite and make insert-or-read idempotent under replay and concurrent capture; verify conflict and crash-gap recovery tests.
- [x] 6.3 Wire actual artifact status, attempt kind, parent identity, provider/model, input fingerprint, and explicit PDF-to-Markdown binding through initial, repair, merge, regeneration, and trim paths; verify stale `cv.pdf` fallback is not used.
- [x] 6.4 Apply one bounded allowlist to artifact and terminal diagnostics; verify prompts, credentials, provider payloads, CV bodies, raw exception text, and oversized fields do not reach control-plane metadata or logs.
- [x] 6.5 Bind intermediate files and registry rows to existing run retention/deletion; verify cleanup and orphan reporting without a new cleanup service.
- [x] 6.6 Integrate artifact capture with independent per-item settlement; verify computation failure before canonical result creates a minimal terminal record and mixed batches settle completed items without waiting for slow items.
- [x] 6.7 Re-run focused artifact, renderer, pipeline, worker, storage, privacy, idempotency, and cleanup tests; run strict OpenSpec validation and GitNexus change analysis, recording exact output.

## Workflow follow-up

- Implement and verify review-correction tasks before archive.
- Archive this change after implementation and review requirements are satisfied.
