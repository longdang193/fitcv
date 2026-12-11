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

2. **Capture at the earliest production boundary.** Write composed Markdown immediately after materialization and before structural or content validation. If validation raises after bytes exist, finalize the same immutable record with bounded validation status. Do not persist raw provider responses when no Markdown exists; persist metadata-only failure evidence instead. Copy produced PDF bytes to a unique path before proof or acceptance checks. Record attempt kind (`initial`, `repair`, `merge`, `regeneration`, `trim`) and parent artifact ID when applicable.

3. **Allocate identity once and publish immutably.** Allocate stable attempt and artifact identities before capture, then reuse them for filenames, metadata, parent links, and replay detection. Do not derive attempt numbers by scanning files. Publish with no-overwrite semantics and use transactional insert-or-read behavior for the idempotency key. A file/metadata mismatch remains recoverable and visible; it never silently creates a second identity.

4. **Separate artifact status from acceptance.** Use bounded statuses for `produced`, `invalid`, `failed`, and `unavailable`, plus validation and render diagnostics. A produced PDF that fails proof remains stored as `invalid`; a renderer failure with no bytes remains metadata-only as `failed` or `unavailable`. No fabricated bytes. Status derives from complete proof evidence, not only render/page-fit fields.

5. **Bind every PDF to its source Markdown.** Store the exact source Markdown artifact identity and checksum on each PDF record, including merge, regeneration, and trim outputs. Remove fallback reads of reusable `cv.pdf`; absent explicit renderer output means no PDF bytes were produced.

6. **Use bounded safe metadata.** Apply one shared allowlist and size bound to validation, render, and terminal diagnostics. Keep status codes, rule IDs, bounded counters, checksums, approved provider/model IDs, and diagnostic references; exclude prompts, credentials, provider payloads, CV bodies, full Markdown, raw paths where not required, and raw exception text.

7. **Keep continuation local to each CV item.** Validation and render failures finalize that item's artifact records and let the existing per-item loop continue. The artifact sink must support metadata-only terminal records when computation fails before a canonical result exists. Persistence errors remain visible and separate from acceptance, reporting, and follow-up event failures. Scheduling and immediate future settlement remain owned by the existing coordinator and issue #150; this change must not add a second worker pool or global lock.

8. **Use existing run lifecycle for cleanup.** Link artifact records and protected files to run/job deletion and bounded retention. Cleanup removes private intermediate bytes and registry rows together where possible; any orphan is surfaced for bounded recovery rather than silently ignored.

## Review Corrections

The following rules close review findings without changing acceptance or adding a second orchestration layer:

9. **Advance attempt sequence at the logical-operation boundary.** Allocate the next attempt number from run/job-owned state before local repair, merge, handoff, reuse, runtime-validation, or trim work. Never infer it by scanning filenames or reuse a parent number for a new candidate. The attempt identity, kind, parent identity, and path are fixed at allocation; only bounded terminal metadata may be enriched later.

10. **Capture before every validator boundary.** Every path that can materialize Markdown must publish bytes before structural, content, grounding, runtime, or repair validation can raise. Validation then enriches the same record from `produced` to `invalid` or `failed`; an earlier `produced` state must not suppress later validation metadata. Trim and regeneration always create a new child record with explicit parent ID and source checksum.

11. **Normalize persistence outcomes.** Use the storage contract's canonical artifact status values at every layer. A produced PDF with failed proof is `invalid`; no-byte renderer failure is `failed` or `unavailable`; metadata/file publication failure is a separate bounded persistence diagnostic and never silently changes bytes or triggers generation retry.

12. **Settle each item independently.** Preparation, validation, rendering, and persistence exceptions become typed, bounded per-item terminal outcomes. They must not bypass the existing item-settlement path or abort unrelated items. Continue only within existing bounded retry limits; do not add unbounded retries, global locks, or stricter acceptance gates.

13. **Require real bytes for final PDF eligibility.** A PDF can enter generated or submission-eligible state only when current PDF bytes exist, match the bound Markdown checksum, and satisfy canonical proof. Proof metadata without current bytes remains inspectable but ineligible.

## Risks / Trade-offs

- **Protected artifact growth** -> retain metadata and checksums in the control plane, use existing retention/cleanup policy for bytes, and avoid SQLite blob duplication.
- **Partial capture around process termination** -> persist at the earliest production boundary and mark incomplete records when metadata can be written without bytes.
- **Schema or adapter mismatch** -> add migration and focused integration tests before changing generation call sites.
- **Status confusion** -> keep artifact status separate from `generation_status`, current version, and submission clearance; document the mapping in the storage contract.
- **Metadata leakage** -> apply the shared allowlist before control-plane writes and logs; test oversized and private fields.
- **File/metadata crash gap** -> use immutable publication, idempotent insert-or-read, and recovery checks; do not add distributed coordination.

## Migration Plan

1. Add or extend storage schema/adapter, safe projection, retention linkage, and idempotency tests.
2. Move Markdown capture to composition, then add explicit PDF capture/source binding behind existing generation paths.
3. Add terminal metadata-only capture and coordinator integration without replacing the existing scheduler.
4. Backfill nothing; historical runs remain unchanged.
5. Roll back call-site capture while retaining additive records and cleanup support if deployment fails.

## Open Questions

None.

## Follow-up Review Corrections

The pinned artifact-persistence review found residual gaps in failure isolation and lineage. These corrections stay within the existing capture boundary and do not change acceptance.

14. **Keep capture failures non-blocking.** Wrap filesystem publication, checksum/stat reads, directory creation, and metadata insertion in bounded best-effort handling. Preserve any bytes already published, emit a typed persistence diagnostic, and continue validation, repair, and rendering for the current item. Advance parent IDs only after successful metadata insertion.

15. **Use one safe validation path.** Reuse `_run_generation_validations()` for reuse and trim candidates so validator exceptions become bounded invalid results, preserve the current artifact record, and allow the existing fresh-generation fallback where applicable. Do not add retries or accept invalid candidates.

16. **Bind PDF capture explicitly.** Pass source Markdown artifact ID, checksum, attempt kind, and parent identity into every PDF capture. Do not infer lineage from the latest captured record or mutable trim counters. Preserve invalid/failed PDF metadata independently from acceptance.

17. **Separate execution identity from replay identity.** Repeated executions of the same run/job must receive a distinct execution-scoped attempt identity; only retries within the same logical operation may reuse its identity. Keep immutable conflict detection enabled.

18. **Preserve bounded diagnostics.** Project validation and render failures through existing allowlists, including failed rule IDs and safe section keys where available. Never persist prompts, credentials, provider payloads, CV bodies, or unrestricted exception text.

19. **Retry item-scoped generation failures before settlement.** Provider request, response, malformed-response, parsing, and composition failures that belong to one item use the canonical existing retry policy, including failures before Markdown exists. Retry exhaustion creates one bounded terminal item failure and continues independent items. Artifact-capture failures do not trigger generation retries; they remain separate persistence diagnostics.

20. **Keep logical identity truthful when registry publication fails.** A published Markdown or PDF keeps its allocated identity and checksum even if control-plane insertion fails. Record an unresolved registry reference through the existing protected artifact recovery boundary, do not invent a parent ID, and never promote the bytes as accepted solely because publication failed.

21. **Separate full proof from operational projection.** Keep complete render-proof evidence with the protected artifact record needed for inspection and recovery. Store only the shared bounded projection in control-plane metadata and logs; both refer to the same artifact identity and checksum.

22. **Represent infeasible page fit without dropping bytes.** When a current candidate cannot satisfy one-page or other canonical render constraints, retain produced bytes and mark the artifact `invalid` with a bounded `page_fit_infeasible` or equivalent rule diagnostic. Do not add a new retry loop or suppress the candidate.
