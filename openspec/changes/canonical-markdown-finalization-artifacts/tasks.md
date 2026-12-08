# Tasks

## 1. Editorial finalization and annotation

- [ ] 1.1 Make PASS terminate Composer–Validator rounds early and count initial composition within `cv.workflow.max_rounds`; verify configured total-round, early-PASS, budget-exhaustion, and separate technical-retry behavior.
- [ ] 1.2 Finalize the latest usable Markdown on PASS, REVIEW_REQUIRED, exhausted budget, and Validator technical failure with accurate status; verify an earlier usable draft survives a later attempt failure and no-usable-draft remains generation failure.
- [ ] 1.3 Append available final Validator metadata as a deterministic escaped HTML comment without another model call, then checksum the final Markdown; verify missing/partial/draft-mismatched feedback cannot block persistence and comment delimiters cannot terminate the annotation.

## 2. Renderer and artifact persistence

- [ ] 2.1 Render the exact finalized Markdown with the bundled myCVs renderer and prove comments are absent from visible PDF output in a focused real-renderer regression; retain basic PDF readability, checksum, and same-version integrity checks.
- [ ] 2.2 Allow valid PDFs for review-required and not-validated Markdown, and preserve canonical Markdown unchanged on PDF failure; verify available artifacts persist with accurate independent statuses.
- [ ] 2.3 Repair PDF-only recovery to render persisted canonical Markdown and attach the PDF to that same version with zero Researcher, Composer, Validator, Ranking, or Shortlisting calls; verify failure leaves Markdown bytes/checksum unchanged.
- [ ] 2.4 Verify MD/PDF/ZIP availability, integrity, filenames, and version association for validated, review-required, not-validated, PDF-failed, and generation-failed outcomes using existing persistence/download tests.

## 3. UI and run lifecycle

- [ ] 3.1 Project content quality, PDF availability, and run status independently in the existing CV Generation table; verify existing bookmark and MD/PDF/ZIP downloads plus explicit review-required/not-validated labels without visible CV warning text.
- [ ] 3.2 Ensure settled independent job outcomes complete mixed batches without manual continuation; verify per-item failures do not interrupt unrelated jobs.

## 4. Integrated behavior

- [ ] 4.1 Run focused workflow, renderer, persistence, download, and frontend regressions for PASS, budget exhaustion, Validator failure, renderer failure/recovery, and mixed outcomes; verify final state and side effects without live provider calls except where the real renderer is required.
