# Proposal

## Why

At reviewed revision `ed8d75b338d4f94580eac36ac6bec601e6cf1334`, the review reports that upgraded LangGraph CV generation is not yet the default production path, the interface still exposes separate CV Analysis and CV Generation stages, and artifact/settings integration remains incomplete. Recommendation: proceed with a bounded end-to-end integration, while treating the review as static recommendations rather than verified runtime findings; prove behavior before enabling production defaults.

## What Changes

- Connect requirement-aware shortlisting and holistic ranking outputs to candidate evidence preparation and LangGraph CV generation without losing enriched job context or candidate evidence.
- After focused functional verification, make the Researcher–Composer–independent Validator workflow the production CV generation path while retaining existing analysis/generation backend stages, identifiers, diagnostics, checkpoints, and resume behavior.
- Ensure legacy fit/retrieval gates block only when required for factual integrity; advisory evidence gaps do not unnecessarily prevent truthful CV generation.
- Project backend CV Analysis and CV Generation into one visible frontend CV Generation stage, with combined status and non-duplicated job counts; preserve historical stage data and access.
- Replace CV-row Evidence, CV Review, View CV, and Download CV actions with Bookmark, PDF, MD, and ZIP. Keep regeneration available as a secondary action where the current interface supports it.
- Reuse existing Markdown/PDF download boundaries; add a run-job-scoped ZIP containing only retained, generated Markdown/PDF artifacts and safely retained workflow snapshots.
- Preserve each completed Composer round before overwrite so later rounds and regeneration attempts can be exported; do not generate PDFs for intermediate drafts.
- Align settings navigation and ownership around one CV Generation section, expose the existing configurable maximum round setting (default 3), and represent active shortlist/ranking controls accurately without implying inactive settings affect scoring.
- Keep PDF availability artifact-specific and bound to the same latest CV version as Markdown; conversion failure must not block Markdown or ZIP access.
- Keep existing final ranked output count unchanged until separately justified; do not silently adopt the review's speculative change from 15 to 30.
- Verify backend contracts, frontend stage projection/actions/settings, per-job artifact isolation, historical compatibility, and a real end-to-end run including Markdown and PDF proof.

## Capabilities

### New Capabilities
- `end-to-end-cv-generation`: Integrates ranking-to-CV execution and defines the unified user-facing generation stage, artifact downloads, and aligned settings.

### Modified Capabilities
- None. This change introduces a cohesive capability; existing in-progress and completed OpenSpec changes remain untouched.

## Impact

- Backend pipeline/configuration, LangGraph orchestration and checkpoints, CV artifact persistence/download routes, settings schema/control plane, and associated tests.
- Frontend run-stage projection, job-row actions, download API methods, and pipeline settings navigation/forms.
- Existing PDF/render proof and lifecycle boundaries, historical run records, ranking/shortlisting contracts, and per-job isolation.
- No new agent, CV schema, artifact service, benchmark framework, or dependency is proposed.

## Review Basis and Verdict

The source document reports findings F01–F12 and recommends proceeding. It explicitly states that its review was static: frontend execution and live pipeline behavior were not tested, and cited repository probes were not independently reproduced. Therefore this proposal records a proceed-to-implementation verdict, not acceptance of those findings as runtime-proven. Revalidate each claimed gap against the checked-out source and tests; resolve discrepancies before changing behavior.
