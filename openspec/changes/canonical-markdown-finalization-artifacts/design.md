# Design: CV Artifact Finalization

## Context

Read-only inspection of run `2daace22-795d-4117-b71a-8b55177242a6` on commit `c86aa998f2f3ed99e5586aba86fc689b1fe9d267` found 15 persisted Markdown versions and 15 checksum-valid PDF BLOBs. Ten review-required versions return PDFs successfully. Five versions have `generation_status=pdf_failed`, `pdf_status=generated`, and valid stored PDF bytes, but their PDF endpoints return 404 because the download getter excludes that generation status. The stage record shows five PDF failures and ten review-required outcomes; the run itself completed successfully. The effective settings used the myCVs renderer and `cv.workflow.max_rounds=3`.

The production pipeline supplies a relative artifact directory. The renderer returns a path containing that directory, while the workflow prepends the same directory again when reading the artifact. The pipeline later reads the renderer-returned path directly, which explains how PDF bytes can be stored even though the workflow and database status report a PDF failure. The PDF retry endpoint invokes the renderer without an output directory, so its temporary output is not retained for attachment.

The generation trace for this run was incomplete (0 of 15 records), and no separate uvicorn stdout/stderr capture was available. Therefore the exact editorial-round history and converter console messages are unknown. The observed PDF/status mismatch is confirmed; the path duplication is supported by source inspection and reproduced path arithmetic, while its precise contribution to each persisted row remains a source-based diagnosis.

The run was inspected through the loopback development app backed by an isolated temporary SQLite database. The separate packaged-local data store was not used for this run diagnosis.

## Goals / Non-Goals

**Goals:** persist usable canonical Markdown regardless of quality verdict or renderer outcome; make validation, PDF availability, and run completion independently understandable; retry only failed PDF conversion.

**Non-Goals:** another editorial round, a new agent or approval step, a feedback schema/parser, PDF-based revalidation, or a new evaluation framework.

## Decisions

- Reuse the current editorial budget (`cv.workflow.max_rounds`) for total Composer–Validator rounds, including initial composition; Validator technical retries do not add editorial rounds. PASS terminates immediately. REVISE starts another round only while budget remains; exhausted budget after a completed REVISE is normal review-required completion. REVIEW_REQUIRED is terminal and finalizes without another round. Exhausted Validator technical retries without a verdict terminate as not validated, including on the last budgeted round. This technical outcome takes precedence over budget exhaustion; a later failed generation attempt leaves any earlier version and its actual quality status intact.
- Preserve the normal entry and role boundary: Ranking supplies the final Top N to Researcher, then Composer, then an independent Validator. Define usable Markdown from the composed pre-annotation CV body: it must contain non-whitespace CV content; empty output or output with no CV body is unusable. This is a minimum availability check, not a content-quality acceptance gate.
- If a later Composer attempt fails after the current run has already produced a usable draft, finalize and persist that retained draft with the verdict, quality status, and feedback that actually apply to that draft, then attempt its PDF conversion. Only report generation failure when no usable draft exists. Do not attribute feedback from a different draft to the retained one.
- Finalize the latest usable draft once. Append the human-readable final feedback from existing structured Validator metadata as a deterministic Markdown HTML comment, escaping comment open/close delimiters and omitting unavailable fields. Annotation failure is non-fatal. Compute the Markdown checksum only after annotation.
- Persist the canonical Markdown, checksum, and pending PDF state before rendering. A process interruption before the first renderer call leaves a durable pending conversion that can resume through the PDF-only recovery path. Do not settle that CV job as complete while its initial conversion remains pending; after restart, retry the persisted Markdown without upstream stages. A completed renderer attempt records generated or failed, so conversion failure never discards Markdown.
- Resolve the artifact directory once and pass an absolute output directory to the renderer. The renderer returns an absolute artifact path; callers read that path directly and do not prepend the destination again.
- Pass the exact persisted Markdown bytes to the existing myCVs renderer. Keep PDF readability, checksum, and same-version association. Treat one-page A4 as a target and optional visibility/reference comparisons as advisory; a readable multipage PDF remains usable.
- Remove text extraction and content-equivalence heuristics from mandatory runtime acceptance. Missing optional reference files or diagnostic tools cannot block otherwise successful conversion.
- Preserve bounded, sanitized converter diagnostics in existing metadata. Keep artifact integrity and Markdown-version association as the download boundary.
- Make PDF download eligibility follow verified PDF bytes and their association with the canonical Markdown, not `generation_status` alone. Keep content quality, PDF status, and run status independent.
- Route PDF-only recovery through the existing endpoint with a managed output directory. Read PDF bytes before temporary cleanup, attach to the same version, and never re-enter provider or upstream pipeline stages. If a historical render snapshot is unavailable, use the currently configured compatible myCVs renderer and record the configuration actually used.
- Build ZIP from artifacts for the same CV version. Markdown remains in the ZIP when PDF conversion fails; after initial PDF generation or successful retry, refresh the ZIP to include that PDF. Do not leave an earlier Markdown-only ZIP advertised after the PDF is attached.
- Test the production relative-path convention and the actual PDF-retry endpoint with the bundled renderer; mocked component tests alone do not establish this contract.

## Risks / Trade-offs

- HTML comments remain readable in downloaded Markdown. Keep the annotation concise and privacy-safe; it must not contain prompts, credentials, traces, or unnecessary personal data.
- Existing consumers may equate "accepted" with both PASS and strict render proof. Reconcile status projections and downloads so quality and artifact presence stay accurate without weakening PDF checksum, readability, or version-association checks.
- Prior in-flight change deltas encode stricter render acceptance. Keep this focused change explicit about superseding those policies for Markdown-native finalization; do not silently claim the older plans are implementation evidence.
- Legacy rows may contain PDF bytes with conflicting generation and PDF statuses. Expose bytes only after integrity and version association pass; do not silently infer that a BLOB belongs to a Markdown version from presence alone.
- Relaxing one-page acceptance may produce longer documents. Preserve readable rendering and report page count as advisory metadata.
