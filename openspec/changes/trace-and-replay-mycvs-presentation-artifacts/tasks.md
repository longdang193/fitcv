# Tasks

## 1. Diagnose artifact provenance

- [x] 1.1 Trace reviewed Markdown checksum and handoff through artifact selection, persisted generation record, checkpoint/reuse path, runtime revision, and renderer; record verified source identities and distinguish stale artifact from stale runtime/replay.
**Artifact provenance evidence:** Reviewed `render-5f896322ff7a44d1a8da3de17e5fcaa1.md` SHA-256 `54beb36207e935dc5a0559118dd32911c08998f784f2d45958659de16cbec27c` does not match persisted run-job artifact `cv.md` SHA-256 `db1bfb4ee9a1b91889050f950aa481c06cad5820d85b197136051cbb3b41d85d`, the Markdown path bound by `cv-generation-trace.json`. The bound record links renderer contract `cv_native_render_v2`, render-config fingerprint `e77275bf02fd2677a5377b5595218a49400e9dc98dfbfac20a5c7bdd3d779748`, handoff fingerprint `bd0d02bbfd6c256b0831b24e2039db68db8a9b4da180e5e1c3a1db943cae9ff9`, and reports 3 pages / page-fit fail. Evidence points to an unbound/stale selected Markdown artifact; the persisted runtime did render and report failure, not silently reuse a passing proof.
- [x] 1.2 Add regression coverage for the confirmed stale-output path and distinguish an old artifact/runtime from current-revision replay without unrelated formatting gates.

## 2. Persist provider output and semantic identity

- [x] 2.1 Add attempt-scoped persistence for validated structured provider output before local composition in the control-plane store, without weakening Markdown/PDF artifact types.
- [x] 2.2 Persist output schema, checksum, attempt ID, content-plan identity, semantic generation-content fingerprint, and authoritative repair/merge lineage without logging private payloads or overwriting sole recoverable output.
- [x] 2.3 Define and test semantic fingerprint inputs and presentation exclusions; preserve existing full fingerprint for exact final-artifact reuse and reject evidence/handoff/schema mismatches.

## 3. Replay through current production lifecycle

- [x] 3.1 Discover saved output across presentation revisions only through verified semantic compatibility; legacy/missing/corrupt input returns explicit item-level replay-unavailable/failure without implicit provider generation.
- [x] 3.2 Integrate provider-free recomposition into saved-record reuse; use the current deterministic composition and serializer, and report the effective lineage actually used.
- [x] 3.3 Send replayed output through current grounding validation, final-artifact acceptance, and renderer; distinguish composition success from accepted CV and preserve prior accepted artifacts on replay failure.
- [x] 3.4 Verify no provider call for compatible presentation-only replay and exact rejection for changed evidence, authorization, handoff, selected claims, or schema.

## 4. Preserve item failure isolation and canonical retries

- [x] 4.1 Trace provider retries and outer pipeline retry/failure aggregation; ensure canonical policy alone owns provider request budget and exhausted requests are not restarted by outer loops.
- [x] 4.2 Persist explicit item-level failure after non-retryable/exhausted request, corrupt saved output, or replay validation failure; continue independent items and reflect item failures without failing stage/run solely due to those items.
- [x] 4.3 Verify shared/global failure still aborts when needed for reliable execution or outcome persistence; prove item-scoped and shared failure paths separately.

## 5. Canonical evidence projection

- [x] 5.1 Extend canonical profile and typed evidence contracts for supported project tags/business value and certification focus; verify schema parsing, persistence, and fixture round-trips preserve source evidence.
- [x] 5.2 Select up to three distinct, grounded, job-relevant project capabilities/methods/domain concepts/technologies using existing evidence and relevance signals; verify category-prefix handling, duplicate elimination, intact `CI/CD`, fallback ordering, and exact Markdown output.
- [x] 5.3 Verify certificate Focus precedence and description fallback across composition, repair, and supported serializer paths; ensure unrelated details never become Focus and absent evidence stays absent.

## 6. Artifact acceptance

- [x] 6.1 Persist non-sensitive provenance tying semantic fingerprint, provider-output attempt/checksum, presentation revision, Markdown checksum, renderer configuration, PDF checksum, and evidence-reuse status; verify stale render proof is rejected when Markdown or renderer identity changes.
- [ ] 6.2 Replay a representative saved real-data run through the production path, verify checklist compliance and matching identities, then render and verify one-page A4 PDF proof; if compatible persisted inputs are unavailable, record missing evidence and stop before any new provider call.

**Real-data replay evidence (2026-12-02):** Compatible saved provider output replayed for source run `183e8f52-6841-4a05-b1d7-e8994a7950da` into replay run `9a244d02-55f5-45a8-a8fe-ca4d544a01dc`; provider-output row count stayed 1 (delta 0), and trace records `attempt_type: saved_output_replay` with `provider_call_count_effect: 0`. Replay regenerated artifacts but did not produce an accepted CV: Markdown measured 842 words against the 580-word target; PDF measured 3 pages at Letter size (`612 x 792 pts`) while runtime `max_pages` is 1; `page_fit_status` was `fail`. Markdown SHA-256: `10d91e7b1e6c380dba477de2001f26af0af2210b6dfe50b9d2dd35ac64ce5696`; PDF SHA-256: `da689af4c5bb1e2883331fef826a5b377f26687fe37f5111d4800dad7776830e`. This is not successful one-page A4/checklist proof; no additional provider request was made.

**Replay guard correction (2026-12-02):** `run_pipeline` now sets `replay_only` from `runtime_inputs.replay_context.replay_mode == "stage_replay"`, so missing/incompatible saved provider output yields an item-level replay failure rather than falling through to another provider request. Pipeline boundary regression covers ordinary execution and stage replay; both cases pass. No additional provider request made after this correction. The previously recorded failed real-data replay does not establish one-page A4 acceptance.

**Fallback evidence (2026-12-02):** The explicitly requested 55-job real-data run 63df9368-6d6c-4dcf-b56f-bfb558be3863 reached ranking (15 jobs) but failed CV analysis before CV generation; no provider-output records or CV artifacts were persisted. Read-only inspection found zero provider-output rows in both the isolated run database and configured data/fitcv_cp.sqlite3. The historical compatible saved output noted above is no longer available in either active store, and its prior replay failed checklist and render acceptance. No further CV-generation provider request was made. Required passing Markdown/checklist and one-page A4 PDF proof remain unavailable; this task remains open. Missing or unavailable inputs do not convert the earlier failed replay into acceptance.
- [x] 6.3 Run focused CV generation/replay/render and failure-isolation tests plus `openspec validate trace-and-replay-mycvs-presentation-artifacts --strict`; verify acceptance scenarios and no unrelated files enter scope.
