# Tasks

## 1. Editorial finalization and annotation

- [x] 1.1 Make PASS terminate immediately, REVIEW_REQUIRED finalize without another round, and REVISE start another round only while budget remains; verify initial composition counts within `cv.workflow.max_rounds` and Validator technical retries do not consume additional editorial rounds.
- [x] 1.2 Finalize the latest usable Markdown on PASS, REVIEW_REQUIRED, completed-REVISE budget exhaustion, and exhausted Validator technical retries with unambiguous status precedence; verify a technical failure on the final budgeted round is not mislabeled as budget exhaustion, an earlier usable version retains its own status after a later attempt fails, and no-usable-draft remains generation failure with diagnostics preserved.
- [x] 1.3 Append available final Validator metadata as a deterministic escaped HTML comment without another model call, then checksum the final Markdown; verify missing/partial/draft-mismatched feedback cannot block persistence and comment delimiters cannot terminate the annotation.

## 2. Renderer and artifact persistence

- [x] 2.1 Render annotated Markdown with the bundled myCVs renderer and prove comments are absent from visible PDF output; retain basic PDF readability, checksum, and same-version integrity checks.
- [x] 2.2 Persist usable finalized Markdown and its checksum before PDF conversion; verify non-whitespace composed CV content is the minimum pre-annotation usability condition, empty/comment-only output remains unusable, and PDF pending state is durable before conversion.
- [x] 2.3 Resolve production artifact paths once for relative pipeline directories; make returned PDF paths unambiguous and verify the actual renderer output is read, checksummed, and associated with the same Markdown version using the production path convention.
- [x] 2.4 Fix PDF-only retry to supply a managed absolute output directory and retain PDF bytes before temporary cleanup; when the historical render snapshot is missing, use the compatible current myCVs renderer and record its actual configuration. Exercise the real renderer through the retry endpoint and verify no upstream agent or pipeline stage runs.
- [x] 2.5 Base PDF download availability on actual readable bytes, checksum, and Markdown-version association rather than `generation_status` alone; verify a `pdf_failed` row with a valid generated PDF returns HTTP 200 and UI/API capability projections agree.
- [x] 2.6 Keep one-page A4 as the normal layout target while allowing readable multipage output; verify page-count deviation alone does not fail conversion or hide the PDF.
- [x] 2.7 Remove mandatory PDF text extraction, visibility matching, content equivalence, and optional reference-layout prerequisites from normal conversion; verify missing diagnostic tools or reference files do not block an otherwise successful PDF.
- [x] 2.8 Preserve a bounded, sanitized converter failure cause in existing diagnostics; verify converter stderr or failure class is useful without exposing prompts, credentials, or unnecessary personal data.
- [x] 2.9 Recover persisted versions with existing integrity-verified PDFs or rerender their canonical Markdown through PDF-only recovery; verify recovery updates only PDF artifacts and preserves version association in an isolated persistence fixture.
- [x] 2.10 Preserve and finalize the latest usable draft when a later Composer attempt fails in the same run; verify its actual Validator status and matching feedback are retained, its PDF is attempted, and generation failure occurs only when no usable draft exists.
- [x] 2.11 Resume a conversion interrupted after Markdown persistence but before renderer invocation; verify pending state survives restart, PDF-only recovery attempts the exact stored Markdown without upstream calls, and the CV job cannot silently settle before generated/failed conversion state is recorded.
- [x] 2.12 Verify ZIP lifecycle for one CV version: initial PDF success yields MD+PDF+ZIP, PDF failure keeps a Markdown-only ZIP available, and successful PDF retry refreshes the ZIP to include the associated PDF.

## 3. UI and run lifecycle

- [x] 3.1 Project content quality, PDF status, API availability, and run status independently; verify a valid PDF is not shown as unavailable or available contrary to its download endpoint, and review-required/not-validated labels and MD/PDF/ZIP filenames remain accurate.
- [x] 3.2 Ensure settled independent job outcomes complete mixed batches without manual continuation; verify per-item failures do not interrupt unrelated jobs.
- [x] 3.3 Verify the normal generation sequence remains Ranking Final Top N -> Researcher -> Composer -> independent Validator, with no added stage or changed role boundary.

## 4. Integrated behavior

- [x] 4.1 Exercise the normal production pipeline with its relative artifact directory and bundled renderer for validated, review-required, not-validated, and PDF-failed outcomes; verify finalized Markdown persists before conversion, successful PDFs are attached to the same version, and renderer failure preserves Markdown.
- [x] 4.2 Run focused workflow, renderer, persistence, download, retry, and frontend regressions for path resolution, status conflicts, multipage output, optional-check failures, sanitized diagnostics, and mixed outcomes without live provider calls.
- [x] 4.3 Exercise every finalized quality outcome and a later Composer failure with a retained usable draft; verify each usable persisted Markdown receives a renderer attempt and preserves draft-matched feedback and same-version artifacts.
