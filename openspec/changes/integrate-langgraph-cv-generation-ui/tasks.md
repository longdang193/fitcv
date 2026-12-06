# Tasks

## 1. Reconcile review findings with current implementation

- [ ] 1.2 Record baseline pipeline output count and existing regeneration action behavior; preserve both unless a separately approved product decision changes them, verified by relevant config/UI tests.
- [ ] 1.1 Reconcile review findings R01–R12 against current code/specs/tests; record each finding's requirement, implementation task, and verification status. Mark each gap already satisfied, remaining, or unverified. The original source for F01–F12 is unavailable in the review record, so do not claim that mapping complete. Trace existing LangGraph, ranking handoff, PDF proof, authorization, checkpoint, archive, projection, and settings contracts.
- [ ] 1.3 Reconcile direct reviews at commit `95538c9cc45acbeb70960054fb3e2b9d168ef0a5`: reviewer `chatgpt-web-review-3` reports accepted Markdown publication on PDF failure, ZIP failures on expected absent PDFs, incomplete symlink containment, missing draft inventory/checksum validation, and ZIP capability omission for draft-only output; reviewer `chatgpt-web-review-2` reports no confirmed artifact defects. Verify each claim against store behavior and real-store tests; record confirmed, rejected, or unresolved outcomes before changing implementation.
- [ ] 1.4 Reconcile shared listing findings from both direct reviews: partial CV Analysis/CV Generation request failures are silently dropped; client-side merged listing caps each source at 200 pages (10,000 rows) and fetches pages with unbounded `Promise.all`; cached CV population may become stale during stage updates. Verify actual call paths, user-visible error/status behavior, and counts; add regression tests for confirmed gaps.

## 2. Integrate and verify backend execution

- [ ] 2.1 Connect only valid eligible ranking handoffs to CV evidence preparation and LangGraph using canonical job context and attributable candidate evidence; test full/partial ranking with valid and invalid handoffs, technical ranking failure despite positive counts, context preservation, and per-job isolation.
- [ ] 2.2 Audit legacy fit/retrieval gates; make only optional gaps advisory while retaining factual-integrity gates, verified by gate success/failure tests.
- [ ] 2.3 Implement configured LangGraph selection and rollback independently of production-default activation; test routing, regeneration, interrupted resume, and existing checkpoint compatibility. Do not change the default in this task.
- [ ] 2.4 Preserve every completed Composer draft with round/attempt identity before replacement; persist final unresolved draft, outcome, and sanitized feedback before terminal exit or checkpoint recovery. Verify review-required output cannot replace accepted canonical output.
- [x] 2.5 Verify round transitions: Composer → lightweight Markdown checks → independent Validator; actionable corrections route back and are revalidated; valid PASS stops immediately; exhausted budget preserves unresolved draft; provider/infrastructure retries do not consume semantic rounds.

## 3. Add safe artifact download integration

- [ ] 3.1 Reuse existing Markdown/PDF endpoints; publish Validator-accepted Markdown independently of PDF conversion and expose capabilities only for the published version. Bind PDF proof to exact persisted Markdown, PDF, and renderer configuration. Test accepted Markdown with PDF failure, pending/failed/review-required regeneration, successful replacement, stale capability data, failed attachment, corrupt/stale PDF proof, and no cross-version fallback.
- [ ] 3.2 Implement authorized run-job-scoped ZIP of retained Markdown/PDF only, excluding internal workflow snapshots; test archive membership, sanitized names, private-file exclusion, empty/unavailable cases, expected missing/corrupt artifacts returning explicit errors, and isolation between jobs/runs. Verify retained Composer drafts have an expected round/attempt inventory and integrity checks, symlinked path components cannot escape the canonical run-job root, intentional PDF absence does not invalidate Markdown-only archives, and draft-only artifacts make ZIP availability accurate. Verify MD/PDF/ZIP direct requests independently enforce authorization and artifact identity/integrity.
- [ ] 3.3 Add frontend PDF, MD, and ZIP download methods and capability-based availability; verify each format independently and preserve Bookmark/application-interest behavior.

## 4. Consolidate frontend stages and settings

- [ ] 4.1 Add a shared visible-stage projection for CV Analysis/CV Generation across tabs, cards, defaults, progress, counts, and historical views while retaining backend IDs; merge and deduplicate rows before stable filtering, sorting, and pagination. Define full-population status precedence and mutually exclusive counter denominators independent of page/filter state; test multi-page results, overlapping stage membership, analysis-running, generation-queued, accepted, review-required, PDF-failed, analysis-only, mixed-job, failed, and skipped records. Surface partial-source API failures instead of presenting silently incomplete data; remove silent population caps or expose truncation and bound request concurrency; refresh cached CV status/count projections when their source stages change.
- [ ] 4.2 Replace CV row actions with Bookmark/PDF/MD/ZIP, remove Evidence/CV Review/View CV and generic Download CV from those rows, and keep regeneration reachable as a secondary action if currently supported; verify keyboard/accessibility, unavailable-format states, and existing application-interest behavior.
- [ ] 4.3 Consolidate CV settings navigation; bind total semantic rounds to `cv.workflow.max_rounds` (default 3), disclose the effective workflow and applicability of workflow-specific controls, preserve active evidence controls, and accurately label inactive ranking/shortlisting controls; test validation, persistence, actual graph consumption, early PASS, technical retries, and stable effective workflow/settings snapshots on resume.

## 5. End-to-end acceptance

- [ ] 5.1 Explicitly select LangGraph for a representative acceptance run from Enrichment and Screening through requirement-aware shortlisting, holistic ranking, valid handoff, generation, Markdown persistence, PDF proof/conversion, and PDF/MD/ZIP download; record outcomes and artifact identities without exposing private profile data.
- [ ] 5.2 Verify legacy/history compatibility, failure isolation, direct-download authorization, renderer/PDF failure fallback to Markdown, settings propagation, archive scope, interrupted resume, and rollback using focused backend/frontend tests.
- [ ] 5.3 Run relevant full test suites, OpenSpec strict validation, and Git diff checks; reconcile both direct reviews at `95538c9cc45acbeb70960054fb3e2b9d168ef0a5`, record evidence for each R01–R12 mapping and new review claim, and list remaining blockers. Keep the production default unchanged if any required acceptance evidence is missing or fails.
- [ ] 5.4 Change the production default only after tasks 2.5, 5.1, 5.2, and 5.3 pass and every required acceptance item has recorded evidence; verify post-activation rollback and compatible resume before marking activation complete.

## Workflow follow-up

- Archive only after implementation verification and acceptance evidence are complete.
