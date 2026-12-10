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

## 7. Review Corrections

- [x] 7.1 Allocate monotonic attempt numbers from run/job-owned state before every new candidate path; verify local repair, merge, handoff, reuse, runtime-validation, regeneration, and trim candidates never reuse parent numbers or scan filenames.
- [x] 7.2 Capture Markdown before every validator boundary and enrich the same record with later validation status; verify `produced` cannot suppress `invalid` or `failed` diagnostics and no produced Markdown is lost on validator exceptions.
- [x] 7.3 Persist trim/regeneration lineage and source checksums explicitly; verify every child artifact has correct `attempt_kind`, parent ID, and Markdown-to-PDF binding.
- [x] 7.4 Normalize artifact status values across application and SQLite contracts; verify PDF proof failures, no-byte renderer failures, and metadata/file publication failures remain distinguishable without fabricated bytes or generation retries.
- [x] 7.5 Route preparation, validation, rendering, and persistence exceptions through independent per-item settlement with typed bounded diagnostics; verify one failed item does not bypass or abort unrelated items.
- [x] 7.6 Require current PDF bytes plus matching Markdown checksum and canonical proof for generated/submission-eligible state; verify proof-only or stale fallback outputs remain inspectable but blocked.

## 8. Follow-up Review Corrections

- [x] 8.1 Make filesystem, checksum, stat, directory, and SQLite artifact-capture failures best-effort and typed; preserve published bytes, avoid dangling parent IDs, and continue the current item's existing validation/render flow.
- [x] 8.2 Route reuse and trim validation through `_run_generation_validations()`; preserve invalid/failed artifact records, keep fresh-generation fallback behavior, and settle the item without widening retries.
- [x] 8.3 Pass explicit Markdown artifact identity, checksum, attempt kind, and parent identity into every PDF capture; fix trim labeling and verify invalid/failed PDFs retain correct lineage.
- [x] 8.4 Add execution-scoped attempt identity for repeated run/job executions while preserving same-operation idempotency and immutable conflict detection.
- [x] 8.5 Project bounded validation diagnostics and add focused regression tests for persistence failures, reuse/trim validator exceptions, repeated execution, PDF lineage, and unchanged acceptance outcomes.

## 9. Review Corrections

- [x] 9.1 Route item-scoped provider request, response, malformed-response, parsing, composition, and preparation failures through the canonical retry policy before terminal settlement; verify retry exhaustion persists bounded item failure and successful siblings continue.
- [x] 9.2 Preserve logical artifact identity and checksum when registry publication fails; verify unresolved registry references are recoverable without fabricated parent IDs, accepted records, or generation retries.
- [x] 9.3 Record maintained-format mismatch as an inspectable invalid Markdown artifact with bounded contract/rule diagnostics; verify exact bytes and sibling-item isolation.
- [x] 9.4 Keep complete render-proof evidence in protected artifact storage while projecting bounded metadata to the control plane; verify private and oversized proof fields do not leak.
- [x] 9.5 Record one-page/page-fit infeasibility as invalid retained output with bounded diagnostics; verify no extra retry loop and no omitted candidate.
- [x] 9.6 Run focused regression tests covering retry-before-settlement, registry publication failure, Markdown mismatch, proof projection, page-fit infeasibility, and unchanged acceptance behavior.
