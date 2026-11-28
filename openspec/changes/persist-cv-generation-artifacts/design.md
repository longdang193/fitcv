# Design

## Context

See `proposal.md` for motivation. Existing generation results and validation quarantine data do not provide one append-only history for every Markdown and PDF candidate. Renderer output also uses reusable filenames and temporary directories, so later work can overwrite or remove earlier bytes.

## Goals / Non-Goals

**Goals:**

- Preserve exact candidate bytes as soon as they exist.
- Make artifact lineage, status, and checksums queryable without changing acceptance.
- Keep failed items isolated from unrelated jobs and avoid duplicate artifacts on replay.

**Non-Goals:**

- Relax content, grounding, render-proof, page-fit, or submission requirements.
- Render every invalid candidate when no PDF was produced.
- Add provider fallback, unbounded retries, global locks, or a second artifact authority.

## Decisions

1. **Use a dedicated append-only artifact record linked to protected artifact storage.** Store bytes in the existing protected run-artifact boundary and store metadata, checksums, lineage, and paths in the control-plane store. Reuse existing storage adapters where available; do not duplicate private CV content in operational logs. A dedicated record avoids treating invalid attempts as accepted versions or overloading validation quarantine semantics.

2. **Capture at production boundaries.** Write Markdown immediately after materialization and before validation or replacement. Copy produced PDF bytes to a unique path before proof or acceptance checks. Record attempt kind (`initial`, `repair`, `regeneration`, `trim`) and parent artifact ID when applicable.

3. **Separate artifact status from acceptance.** Use bounded statuses for `produced`, `invalid`, `failed`, and `unavailable`, plus validation and render diagnostics. A produced PDF that fails proof remains stored as `invalid`; a renderer failure with no bytes remains metadata-only as `failed` or `unavailable`. No fabricated bytes.

4. **Use idempotent insertion without global coordination.** Derive an idempotency key from run/job lineage, attempt identity, artifact kind, and content checksum. Replaying the same capture returns the existing record; conflicting bytes for one key raise a bounded diagnostic. Unique artifact paths prevent cross-job overwrite.

5. **Keep continuation local to each CV item.** Validation and render failures finalize that item's artifact records and let the existing per-item loop continue. Persistence errors remain visible and must not be converted into acceptance. No stage-wide abort is added for ordinary per-item validation or render failures.

## Risks / Trade-offs

- **Protected artifact growth** -> retain metadata and checksums in the control plane, use existing retention/cleanup policy for bytes, and avoid SQLite blob duplication.
- **Partial capture around process termination** -> persist at the earliest production boundary and mark incomplete records when metadata can be written without bytes.
- **Schema or adapter mismatch** -> add migration and focused integration tests before changing generation call sites.
- **Status confusion** -> keep artifact status separate from `generation_status`, current version, and submission clearance; document the mapping in the storage contract.

## Migration Plan

1. Add storage schema/adapter and idempotency tests.
2. Add Markdown capture, then PDF capture, behind existing generation paths.
3. Backfill nothing; historical runs remain unchanged.
4. Roll back call-site capture while retaining additive records and cleanup support if deployment fails.

## Open Questions

None.
