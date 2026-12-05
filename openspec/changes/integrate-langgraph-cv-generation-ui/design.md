# Design

## Context

The review at `ed8d75b338d4f94580eac36ac6bec601e6cf1334` describes connected shortlisting/ranking components and an implemented but opt-in LangGraph workflow. It also reports duplicate visible CV stages, limited row actions, overwritten intermediate drafts, missing ZIP integration, settings misalignment, and unresolved end-to-end PDF proof. These are review claims to verify against source and tests, not established runtime facts.

Desired experience follows attached visual references: five navigation stages (`Enrichment`, `Screening`, `Shortlisting`, `Ranking`, `CV Generation`); one expanded CV Generation view may explain internal analysis plus Researcher → Composer → Validator → Render; job rows show Bookmark/PDF/MD/ZIP; settings group workflow and output controls under CV Generation. The visual references guide hierarchy, not exact styling or implementation.

## Goals / Non-Goals

**Goals:**
- Establish one production execution path from ranked job and evidence handoff through LangGraph generation, validation, canonical Markdown persistence, and verified PDF conversion.
- Hide redundant CV-stage complexity in the UI without collapsing backend lifecycle contracts.
- Make artifact download availability explicit, version-consistent, and scoped to one run-job.
- Preserve intermediate Markdown needed for an archive and retain existing settings/data compatibility.

**Non-Goals:**
- Replace shortlisting or ranking algorithms, change final output count, or rewrite historical stage records.
- Add agents, per-bullet CV schemas, a new artifact service, browser-side PDF rendering, or new benchmark infrastructure.
- Reconstruct artifacts already overwritten before snapshot retention is implemented.

## Decisions

1. **Keep internal stage identity; project presentation only.** Map `cv-analysis` and `cv-generation` into one visible CV Generation stage consistently across tabs, cards, defaults, progress, counts, and historical views. Preserve original IDs for API calls, diagnostics, replay, and persisted records.
2. **Combine status from authoritative job outcomes.** Analysis running or queued generation maps to visible Running. Completed, review-required/partial, failed, and skipped states map from existing lifecycle outcomes. Count each run-job once; retain analysis-only diagnostics without inventing CV output.
3. **Use one latest version for PDF and MD.** Markdown and PDF controls refer to the same latest CV version. A missing or invalid PDF disables only PDF; it must never silently fall back to an older version. Backend authorization and integrity remain authoritative.
4. **Build ZIP from retained artifacts only.** Scope export to `(run_id, run_job_id)`, include only actual workflow-generated Markdown and PDFs from retained attempts/rounds, use server-resolved paths and sanitized names, and exclude profile sources, credentials, settings snapshots, prompts, and unrelated diagnostics. Reuse existing storage/archive helpers.
5. **Snapshot before replacement.** Preserve each completed Composer output before writing the next round or regeneration attempt. Keep canonical current Markdown/PDF locations for existing consumers; snapshots are historical artifacts, not alternate canonical outputs. Do not render intermediate PDFs.
6. **Settings expose effective configuration, not decorative controls.** Place CV controls in one section and bind maximum rounds to the existing `cv.workflow.max_rounds` runtime setting, default 3. Capture its effective value per run; changing settings affects subsequent runs only. Retain active analysis/evidence controls even when moved under Advanced.
7. **Production activation follows evidence.** Do not select LangGraph as sole production path until focused tests and an actual representative end-to-end run pass. Keep safe rollback/recovery path until acceptance.
8. **Preserve unspecified behavior.** Keep application-interest and bookmark behavior. Keep regeneration reachable in a secondary action surface if currently supported. Preserve current ranking output limit; the review's suggested count of 30 is unapproved.

## Risks / Trade-offs

- **Stage projection may lose historical visibility** → test records with analysis-only, generation-only, skipped, partial, and failed outcomes; keep original stage resources available in detail/diagnostics.
- **Counts can double-count work** → derive visible totals from unique run-job outcomes, not summed internal-stage counters.
- **Artifact leakage through ZIP** → resolve archive membership server-side, sanitize names, enforce run-job authorization, and test exclusion of private/configuration files.
- **PDF can mismatch Markdown** → tie capabilities to the same version identity and verified persisted PDF; never select an older PDF as fallback.
- **Intermediate retention grows storage** → include only completed drafts and actual generated artifacts; follow existing retention/cleanup policy rather than inventing a new subsystem.
- **Settings may be duplicated across registries** → use the established backend settings schema as authority and align frontend section metadata; test persisted effective value and run snapshot.
- **Review assumptions may be stale** → first implementation task checks every finding against current code and marks already-satisfied items; do not duplicate existing infrastructure.

## Open Questions

- None block artifact authoring. During implementation, confirm existing archive/storage helpers and current regeneration surface from source; preserve current behavior where they differ from review assumptions.
