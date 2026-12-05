# Tasks

## 1. Reconcile review findings with current implementation

- [ ] 1.1 Trace ranking → evidence preparation → LangGraph execution, existing PDF/MD endpoints, artifact retention/archive helpers, stage projection, and settings contracts; update this change's task scope to distinguish already-satisfied findings from gaps, verified by focused source/test inspection.
- [ ] 1.2 Record baseline pipeline output count and existing regeneration action behavior; preserve both unless a separately approved product decision changes them, verified by relevant config/UI tests.

## 2. Integrate and verify backend execution

- [ ] 2.1 Connect eligible ranked run-jobs to CV evidence preparation and LangGraph using canonical job context and attributable candidate evidence; add handoff regression tests for context preservation and per-job isolation.
- [ ] 2.2 Audit legacy fit/retrieval gates; make only optional gaps advisory while retaining factual-integrity gates, verified by gate success/failure tests.
- [ ] 2.3 Select LangGraph as production workflow only after focused functional tests pass; verify configured workflow selection and rollback/recovery behavior.
- [ ] 2.4 Preserve completed Composer drafts before round/attempt overwrite; add tests proving rounds and regeneration attempts remain attributable while canonical current artifacts stay compatible.

## 3. Add safe artifact download integration

- [ ] 3.1 Reuse existing Markdown/PDF endpoints and expose same-version artifact capabilities from the run-job response; verify latest-version matching, PDF integrity failure, and no older-PDF fallback.
- [ ] 3.2 Implement authorized run-job-scoped ZIP using existing artifact/storage helpers; test archive membership, sanitized names, private-file exclusion, empty/unavailable cases, and isolation between jobs/runs.
- [ ] 3.3 Add frontend PDF, MD, and ZIP download methods and capability-based availability; verify each format independently and preserve Bookmark/application-interest behavior.

## 4. Consolidate frontend stages and settings

- [ ] 4.1 Add a shared visible-stage projection for CV Analysis/CV Generation across tabs, cards, defaults, progress, counts, and historical views while retaining backend IDs; test analysis-running, queued, partial, failed, skipped, and analysis-only records.
- [ ] 4.2 Replace CV row actions with Bookmark/PDF/MD/ZIP, remove Evidence/CV Review/View CV and generic Download CV from those rows, and keep regeneration reachable as a secondary action if currently supported; verify keyboard/accessibility, unavailable-format states, and existing application-interest behavior.
- [ ] 4.3 Consolidate CV settings navigation; bind maximum rounds to `cv.workflow.max_rounds` (default 3), preserve active evidence controls, and accurately label inactive ranking/shortlisting controls; test save, persistence, validation, and subsequent-run snapshots.

## 5. End-to-end acceptance

- [ ] 5.1 Run representative real candidate/job inputs through shortlisting, ranking, LangGraph generation, Markdown persistence, PDF conversion/proof, and PDF/MD/ZIP download; record stage outcomes and artifact identities without exposing private profile data.
- [ ] 5.2 Verify historical run compatibility, failure isolation, renderer/PDF failure fallback to Markdown, settings propagation, and archive scope using focused backend/frontend tests.
- [ ] 5.3 Run relevant full test suites, OpenSpec strict validation, and Git diff checks; record any remaining blocker and do not mark production activation complete without successful end-to-end evidence.

## Workflow follow-up

- Archive only after implementation verification and acceptance evidence are complete.
