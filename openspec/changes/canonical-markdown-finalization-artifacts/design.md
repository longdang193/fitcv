# Design: CV Artifact Finalization

## Goals / Non-Goals

**Goals:** persist usable canonical Markdown regardless of quality verdict or renderer outcome; make validation, PDF availability, and run completion independently understandable; retry only failed PDF conversion.

**Non-Goals:** another editorial round, a new agent or approval step, a feedback schema/parser, PDF-based revalidation, or a new evaluation framework.

## Decisions

- Reuse the current editorial budget (`cv.workflow.max_rounds`) for total Composer–Validator rounds, including initial composition; Validator technical retries do not add editorial rounds. PASS terminates immediately. REVISE starts another round only while budget remains; exhausted budget after a completed REVISE is normal review-required completion. REVIEW_REQUIRED is terminal and finalizes without another round. Exhausted Validator technical retries without a verdict terminate as not validated, including on the last budgeted round. This technical outcome takes precedence over budget exhaustion; a later failed generation attempt leaves any earlier version and its actual quality status intact.
- Finalize the latest usable draft once. Append the human-readable final feedback from existing structured Validator metadata as a deterministic Markdown HTML comment, escaping comment open/close delimiters and omitting unavailable fields. Annotation failure is non-fatal. Compute the Markdown checksum only after annotation.
- Pass the exact finalized Markdown bytes to the existing myCVs renderer. Verify in renderer regression coverage that comments are absent from visible output. Keep basic PDF readability, checksum, and same-version association; treat A4 one-page as a target and optional layout comparisons as advisory.
- Preserve existing artifact and quality metadata as the source for frontend state. Derive filenames from quality status without parsing the comment. ZIP packages only verified bytes belonging to the same CV version.
- Route PDF-only recovery through existing artifact recovery/persistence boundaries. Do not re-enter provider or upstream pipeline stages.
- The exported review records intended behavior, not completed renderer verification. The implementation task must establish comment suppression using the actual bundled renderer.

## Risks / Trade-offs

- HTML comments remain readable in downloaded Markdown. Keep the annotation concise and privacy-safe; it must not contain prompts, credentials, traces, or unnecessary personal data.
- Existing consumers may equate "accepted" with both PASS and strict render proof. Reconcile status projections and downloads so quality and artifact presence stay accurate without weakening artifact checksum/version integrity.
- Prior in-flight change deltas encode stricter render acceptance. Keep this focused change explicit about superseding those policies for Markdown-native finalization; do not silently claim the older plans are implementation evidence.
