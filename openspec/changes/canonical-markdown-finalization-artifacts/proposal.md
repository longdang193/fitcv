# Proposal

## Why

CV quality, Markdown availability, PDF conversion, and pipeline completion are currently coupled tightly enough that a non-PASS verdict or PDF proof failure can prevent a usable document from reaching the user. This change makes the latest usable Markdown durable and downloadable while reporting its actual validation and rendering status.

## What Changes

- Make finalized Markdown the canonical CV artifact; treat PDF and ZIP as derived or packaged artifacts.
- Persist the latest usable Markdown after PASS, explicit review, exhausted editorial rounds, or a later technical failure, with accurate quality status.
- Deterministically append sanitized final Validator feedback as an informational HTML comment before calculating the canonical checksum; render those exact bytes.
- Decouple PDF availability from Validator agreement and remove content-equivalence or visibility heuristics as mandatory acceptance gates while retaining artifact integrity and version association.
- Recover failed PDFs from persisted Markdown without rerunning research, composition, validation, ranking, or shortlisting.
- Show quality, PDF, and run status independently; allow downloads for available review-required and unvalidated artifacts and settle mixed batches when independent jobs finish.

## Capabilities

### New Capabilities
- `cv-artifact-finalization`: Canonical Markdown finalization, quality and artifact availability, derived PDF recovery, downloads, and run settlement.

### Modified Capabilities
- None. Existing capability contracts exist only as change deltas; the repository has no canonical `openspec/specs/` entries yet.

## Impact

- Likely code/tests: `src/fitcv/cv_workflow/`, `src/fitcv/agentic_cv_generation.py`, `src/fitcv/pipeline.py`, `src/fitcv/cv_generator.py`, `src/fitcv_cp/` persistence, download and generation UI, and their focused tests.
- Reuses `cv.workflow.max_rounds`, structured Validator metadata, existing artifact persistence, and the bundled myCVs renderer. No new agent, LLM call, feedback parser, or approval gate.
- Supersedes PASS-only artifact acceptance and mandatory PDF visibility/content-equivalence checks for this Markdown-native workflow. The previously cited commit is the current checkout HEAD, but the externally exported review is treated as proposed findings rather than evidence that its example CV or renderer outcome occurred.
