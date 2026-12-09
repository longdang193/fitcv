# Proposal

## Why

CV quality, Markdown availability, PDF conversion, and pipeline completion are coupled tightly enough that a non-PASS verdict or PDF proof failure can prevent a usable document from reaching the user. A later live run also showed valid PDF bytes stored under versions marked `pdf_failed`, where the API and UI disagreed about download availability. This change makes the latest usable Markdown durable and makes rendered PDF bytes consistently recoverable and downloadable with accurate status.

## What Changes

- Make finalized Markdown the canonical CV artifact; treat PDF and ZIP as derived or packaged artifacts.
- Persist the latest usable Markdown after PASS, explicit review, exhausted editorial rounds, or a later technical failure, with accurate quality status.
- Preserve and finalize the latest usable draft already produced in the current run when a later Composer attempt fails; define usable Markdown as non-empty composed CV content before annotation.
- Persist the final Markdown and checksum before attempting PDF conversion so renderer failure cannot block the canonical artifact.
- Keep an interrupted first PDF conversion recoverable from durable pending state; the run must not silently settle that version before an attempt or a recorded conversion failure.
- Deterministically append sanitized final Validator feedback as an informational HTML comment before calculating the canonical checksum; render those exact bytes.
- Resolve renderer output paths consistently through the production pipeline and attach any readable, checksum-verified PDF to the same Markdown version regardless of content quality.
- Remove one-page layout, text visibility, content-equivalence, and optional reference-layout checks as mandatory conversion gates while retaining basic PDF integrity and version association.
- Make PDF-only recovery use a managed output directory and persisted Markdown, preserving diagnostics and avoiding research, composition, validation, ranking, or shortlisting reruns.
- Keep ZIP contents aligned with retained artifacts: Markdown-only after PDF failure, and including the associated PDF after initial conversion or a successful retry.
- Preserve the normal Ranking Final Top N -> Researcher -> Composer -> independent Validator sequence and role boundary.
- Show quality, PDF, and run status independently; allow downloads for available review-required and unvalidated artifacts and settle mixed batches when independent jobs finish.

## Capabilities

### New Capabilities
- `cv-artifact-finalization`: Canonical Markdown finalization, quality and artifact availability, derived PDF recovery, downloads, and run settlement.

### Modified Capabilities
- None. Existing capability contracts exist only as change deltas; the repository has no canonical `openspec/specs/` entries yet.

## Impact

- Likely code/tests: `src/fitcv/cv_workflow/`, `src/fitcv/agentic_cv_generation.py`, `src/fitcv/pipeline.py`, `src/fitcv/cv_generator.py`, `src/fitcv_cp/` persistence, download and generation UI, and their focused tests.
- Reuses `cv.workflow.max_rounds`, structured Validator metadata, existing artifact persistence, and the bundled myCVs renderer. No new agent, LLM call, feedback parser, or approval gate.
- Verifies the normal relative artifact path and the actual PDF retry endpoint with the real renderer; mocked component tests alone do not establish this contract.
- Supersedes PASS-only artifact acceptance and mandatory PDF visibility/content-equivalence checks for this Markdown-native workflow. The previously cited commit is the current checkout HEAD, but the externally exported review is treated as proposed findings rather than evidence that its example CV or renderer outcome occurred.
