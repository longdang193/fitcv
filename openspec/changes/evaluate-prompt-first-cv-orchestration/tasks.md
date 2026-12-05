# Tasks

## 1. Complete Agent Contracts and Recovery

- [x] 1.1 Add and lock Python-compatible LangGraph dependency in `pyproject.toml` and `uv.lock`; verify dependency resolution with `uv lock --check` and existing test collection with `python -m pytest --collect-only -q` (4,051 tests collected).
- [x] 1.2 Pass pipeline-prepared job-specific evidence, evidence-selection summary, requirement coverage/gap context, and job source URL/label into workflow state; prior tests verified state mapping only. Rendered-request proof is tracked in 1A.3–1A.4.
- [x] 1.3 Add exact applicable required-section names to Validator prompt and deterministic checks; verify missing mandatory headings fail while evidence-unsupported optional sections remain optional.
- [x] 1.4 Pass deterministic check errors and Validator corrections through graph state to same Composer revision; validate verdict enum and require corrections for `REVISE` within existing runtime retry boundary. Prior tests verified graph state/routing only; rendered revision feedback is tracked in 1A.3–1A.4.
- [x] 1.5 Preserve Researcher warnings, Validator warnings, final corrections, and check errors in final state and manifest; verify node outputs merge diagnostics without erasure.
- [x] 1.6 Persist successful Researcher and Composer outputs before downstream failure, wire existing LangGraph checkpointer with per-job/input identity, and validate artifact reuse against complete input/prompt/config/model/render identity and artifact integrity; verify resumed validation skips completed LLM nodes and stale/missing/failed artifacts are not reused.

## 1A. Close Markdown Composition Review Findings

- [x] 1A.1 Add actual myCVs Markdown presentation reference and complete shared editorial checklist to rendered Composer and Validator prompts; preserve user's substantive instructions, including title qualifiers, Certification Focus, achievement/project narrative quality, relevance, readability, and ATS discoverability.
- [x] 1A.2 Fix deterministic Markdown parsing/checks to recognize valid frontmatter before title and required headings while still rejecting malformed or missing required content.
- [x] 1A.3 Ensure canonical profile, selected evidence and selection summary, requirement context, required sections, source provenance, current draft, deterministic failures, and Validator corrections reach the appropriate rendered Composer/Validator requests; keep same Composer, bounded editorial revisions, one independent Validator, and existing small routing verdict.
- [x] 1A.4 Add focused tests against actual rendered prompts and frontmatter-bearing Markdown; avoid tests that mock agent invocation before template rendering. Run focused workflow tests and strict OpenSpec validation.

## 1B. Achievement Quality and Revision Budget

- [x] 1B.1 Make shared Composer/Validator prompts require every material relevant achievement dimension supported by evidence; allow omission only when that dimension lacks support or would mislead; prohibit fabricated facts and metrics.
- [x] 1B.2 Give Validator a source-to-draft comparison procedure that distinguishes unavailable facts from supported omissions and returns affected draft excerpt plus available source detail.
- [x] 1B.3 Require existing evidence selection to consider both job relevance and evidence density; add no parallel retrieval system or scoring schema.
- [x] 1B.4 Replace hardcoded revision count with validated positive-integer `cv.workflow.max_rounds` (default three total Composer-Validator rounds); stop on valid acceptance and keep technical retries outside the editorial budget.
- [x] 1B.5 Route revisions to fix material defects and recover cited omitted evidence while preserving unaffected content; define deterministic-error and contradictory-verdict precedence and preserve draft/feedback on exhaustion.
- [x] 1B.6 Add focused semantic regression tests using actual rendered prompts and controlled drafts/revisions: supported-dimension inclusion, sparse evidence without invention, omitted evidence diagnosis, and revision recovery.
- [x] 1B.7 Allow explicitly authorized improvement/regeneration to bypass terminal CV/verdict reuse while reusing compatible research, evidence preparation, and successful upstream outputs; test both reuse and bypass behavior.

## 2. Integrate Markdown Workflow with Canonical FitCV Boundaries

- [x] 2.1 Make workflow selection explicit: opt-in test mode leaves incumbent outputs untouched; selected production mode uses LangGraph as alternative, not shadow execution; verify incumbent generator runs only when selected and pipeline input includes existing evidence context.
- [x] 2.2 Adapt Markdown-native accepted, review-required, technical-failure, and PDF-failed outcomes to existing pipeline settlement and CV-version storage without synthesizing legacy structured CV; verify exact Markdown is preserved and existing consumers can read it.
- [x] 2.3 Preserve separate content and PDF statuses, bind PDF proof to exact Markdown checksum, renderer configuration, and PDF integrity; verify accepted content with failed render settles as `pdf_failed` and render retry reuses Markdown without regenerating agents.
- [x] 2.4 Add integration regressions for canonical persistence, lifecycle, replay/resume, historical reads, and per-job isolation; verify a failed or resumed item does not rerun or alter successful siblings.
- [ ] 2.5 Fix demonstrated myCVs clipping/visibility defects and verify renderer proof plus canonical PDF attachment from the exact persisted Markdown; PDF-only retry must reuse accepted Markdown without agent regeneration.

### Integration completed — 2026-12-05

- Added `cv.workflow.mode` routing: default `incumbent`, isolated `test`, and sole-orchestrator `production`; legacy `enabled: true` remains test-only.
- Production adapter preserves Markdown without structured-CV synthesis and maps accepted, review-required, PDF-failed, and technical-failure results into canonical settlement. Review-required content with no render attempt remains PDF-pending; actual failed render settles as `pdf_failed`.
- Reused canonical render-proof verification for workflow artifacts. Proof binds exact Markdown checksum, renderer configuration, one-page geometry, and PDF checksum; failed PDF retry reuses saved Markdown and skips all agents.
- Integration evidence: `tests/test_pipeline_agentic_late_stage.py -q -k routes_through_agentic_late_stage_when_enabled` — 6 passed, including incumbent isolation and workflow-only production selection; `tests/test_cv_workflow.py` and adapter tests — 18 passed at first pass, 22 passed across workflow and routing selection after canonical proof hardening. Full focused batch recorded below after final run.

## 3. Verify and Conditionally Replace

- [ ] 3.1 Reuse compatible research/evidence and regenerate the previously reported CV through the actual authorized LangGraph lifecycle boundary; inspect achievement dimensions, evidence density, factual integrity, project selection, rendered Markdown, Validator outcome, PDF presentation/proof, and canonical CV-version attachment. Record sanitized identities, fix demonstrated defects, and do not claim acceptance until every check passes.
- [x] 3.2 Run focused regression and backend boundary tests for evidence handoff, revision feedback, malformed verdict retry, required sections, warnings/corrections, checkpoint resume, artifact reuse integrity, canonical Markdown persistence, PDF failure/retry, and sibling isolation; record fresh command results.
- [ ] 3.3 Switch production CV-analysis/generation routing to LangGraph only after tasks 1A.1–1A.4, 1B.1–1B.7, 2.5, and 3.1–3.2 pass, including semantic quality, authorized-regeneration reuse behavior, representative facts, and PDF proof/presentation. Verify ranked-job behavior, status, persistence, artifact access, rendering, and rollback. If verification fails, keep incumbent default and resolve findings before cutover.
- [ ] 3.4 After verified cutover, remove only obsolete overlapping orchestration and stale configuration; verify no remaining callers or historical artifact regressions and update affected documentation.

### Independent review disposition — 2026-12-05

- Review provenance: GPT-5.6-Sol (High) and GPT-6.2 (High), both captured against GitHub revision `9cc7b20bbb21765f6c17b70fc666cce53b93f90d`. These reviews predate the current implementation commit and inform the requirements; they are not reviews of the later revision.
- Evidence grounding and research provenance map to task 1.2; deterministic structure, Validator contract, and revision feedback map to 1.3–1.4; warning/correction retention maps to 1.5; resumability and safe artifact reuse map to 1.6.
- Canonical Markdown integration and conditional sole-path selection map to 2.1–2.3. Test mode remains isolated; production selection replaces incumbent orchestration only after task 3.1–3.2 acceptance.
- The latest FitCV-entry probe exercised one job, persisted accepted Markdown, and settled the canonical CV version as `pdf_failed`; local replay produced a PDF but its external proof was `incomplete_proof`. Source attribution also remains unverified. This evidence does not complete task 3.1 or authorize tasks 3.3–3.4.

### Initial real-data probe — 2026-12-05

- Reused no prior-run artifacts: the matching retained run has upstream stages complete, but its captured candidate-profile snapshot differs from the requested private profile. Stage replay would therefore test the wrong profile.
- Ran the candidate LangGraph workflow directly on one representative record (record 54 of 55, selected by longest non-empty description) with the requested profile and the configured control-plane model route. This bounded probe covers the Researcher, Composer, deterministic checks, Validator, one editorial revision, and Markdown persistence; it does not exercise the FitCV pipeline opt-in boundary.
- Result: `review_required` after one revision; deterministic Markdown checks passed; `cv.md` and `job_review.md` persisted. PDF render correctly did not start because validator did not accept the draft. No production cutover.
- Evidence: `artifacts/live_run_probe_20261205_f83c970fe19a/cv/job-54/prompt-first-workflow/`. Keep task 3.1 open until multiple representative jobs, source/factual review, and accepted-draft PDF evidence complete.

## Workflow follow-up

- Archive after implementation, end-to-end verification, and applicable conditional cutover tasks are complete.

### FitCV-entry real-data probe — 2026-12-05

- Retained-run stage replay was unsafe because stored profile snapshot did not match requested profile. Started a fresh isolated control-plane run from the supplied 55-job file, narrowed to record 54 (longest non-empty description), using the requested profile and `config/runtime/control_plane.yaml` model route. Restored `cv.workflow.enabled: false` after the opt-in probe.
- Found and fixed integration contract gap: pipeline supplies `description_cleaned`, while the workflow previously rejected that field. Added regression coverage in `tests/test_cv_workflow.py`; focused workflow/pipeline suite passes (80 tests).
- Control-plane run `5c5dbb75-3f05-4d49-b0c2-f954007438d7` completed all 6 stages; 1 job passed and incumbent CV generated. Optional LangGraph artifact persisted `job_review.md`, `cv.md`, and `workflow.json`; deterministic checks passed, but independent validator returned `REVIEW_REQUIRED`, with no editorial revision and PDF rendering not started. Research review has no HTTP source links, so factual/source validation and accepted-draft PDF proof remain open. No cutover.
- Evidence: `artifacts/live_run_5c5dbb75-3f05-4d49-b0c2-f954007438d7/cv/5b69aa2b-a649-5354-b43a-111f3bb96b2d/prompt-first-workflow/`. Keep tasks 3.1–3.4 open.


### Final focused verification — 2026-12-05

- `python -m pytest -q tests/test_cv_workflow.py tests/test_cv_workflow_pipeline_adapter.py tests/test_fitcv_pipeline_prototype.py tests/test_pipeline_agentic_late_stage.py tests/test_cv_render_acceptance.py` — 123 passed. Coverage includes canonical persistence adapters, workflow and PDF retry, route selection/isolation, checkpoint/replay integrity, and existing per-job persistence lifecycle regressions.
- `python -m pytest -q tests/test_config.py -k cv_workflow_mode` — 1 passed. `uv lock --check` — passed.
- `python -m ruff check src/fitcv/cv_workflow tests/test_cv_workflow_pipeline_adapter.py` — passed. Broader Ruff run over legacy pipeline/generator/test files reports pre-existing findings outside the narrow change scope.
- `openspec validate evaluate-prompt-first-cv-orchestration --strict` — passed.
- Real-data production run `3d676a29-fa9b-41ba-bc01-da31a89677c1` completed Researcher/Composer/Validator with `accepted`, one revision, deterministic checks passing, and Markdown persisted. Initial PDF attempt exposed `mycvs_v1` structured-input validation incorrectly applied to Markdown-native output. Fixed by making native Markdown an explicit renderer mode and skipping structured validation only for that mode; direct rerender of persisted Markdown produced a one-page PDF with matching Markdown checksum. The retry has not yet been applied to canonical CV-version persistence. Probe artifacts remain local and contain private candidate data.
- Production remains opt-in; incumbent default remains. Keep 3.1 open until representative accepted output, PDF proof, and canonical persisted CV version are verified through FitCV entry point. Keep 3.3–3.4 open until acceptance evidence establishes cutover safety.


### Latest FitCV-entry probe — 2026-12-05

- Started fresh isolated run `a7855021-4d95-49f0-bb8c-2b9b20d6a05d` because retained-run artifacts did not establish the supplied profile and job input identity. Verified candidate-profile filename and raw input checksum match `data/candidate_profile.private.2026-11-06.v5.yaml`; selected record 54 of 55 from `data/jobs.2026-11-28-21.test.json`. Used isolated copy of configured control-plane settings and credentials; no credential values or generated CV content are committed.
- All six pipeline stages succeeded: 1 job passed, 1 CV version created. LangGraph workflow returned `accepted` / `PASS`, with zero editorial revisions and no deterministic check errors.
- Canonical Markdown persisted as CV version `83d485c2-7ffc-446e-8150-828c9d9750a3` (`text/markdown; charset=utf-8`, 5,292 bytes). Initial configured `mycvs_external_v1` render failed with `renderer_execution_failed`; persisted version status is `pdf_failed`. A local render-only replay of the exact persisted Markdown and effective settings produced a one-page PDF whose content checksum matched the Markdown and whose artifact checksum matched the PDF bytes, but `verify_render_proof` rejected its external proof as `incomplete_proof`; no verified PDF artifact was attached to the canonical version.
- Verified workflow Markdown bytes and SHA-256 match canonical CV-version persistence exactly; no common placeholder tokens found. Spot-checked quantitative CV claims against existing profile evidence, including work metrics and FitCV evaluation metrics; all checked claims had supporting profile paths. Persisted Researcher stage has digest/warnings only and job review has zero HTTP source links, so independent job-source attribution remains unverified.
- No control-plane render-only retry route is exposed: canonical CV download/preview routes are read-only, while `/cvs/actions/regenerate` queues a new analysis/generation. Reused the persisted Markdown through the existing renderer directly; did not trigger regeneration to avoid another paid agent run or switching away from LangGraph. Prior-run stage replay was unsafe because profile snapshot identity differed.
- Private run evidence remains local: `C:\tmp\fitcv-langgraph-probe-final-627f85271c764c8a8666767e453f4b68\artifacts\live_run_a7855021-4d95-49f0-bb8c-2b9b20d6a05d\`; render-only replay files remain in `C:\tmp\fitcv-langgraph-probe-final-627f85271c764c8a8666767e453f4b68\stage-replay-render-only\`. Task 3.1 remains open: one job is insufficient for representative-job coverage; accepted-draft PDF proof and independent job-source attribution remain unverified. Tasks 3.3–3.4 remain open; incumbent routing stays default.
- Fresh verification: `python -m pytest -q tests/test_cv_workflow.py tests/test_cv_workflow_pipeline_adapter.py tests/test_fitcv_pipeline_prototype.py tests/test_pipeline_agentic_late_stage.py tests/test_cv_render_acceptance.py` — 123 passed; `python -m pytest -q tests/test_config.py -k cv_workflow_mode` — 1 passed; `python -m ruff check src/fitcv/cv_workflow tests/test_cv_workflow_pipeline_adapter.py` — passed; `uv lock --check` — passed; `openspec validate evaluate-prompt-first-cv-orchestration --strict` — passed.

### Markdown-native PDF proof follow-up — 2026-12-05

- Fixed renderer visibility proof for Markdown-native input: compare rendered PDF text against normalized Markdown text and populate required `expected_text_status` / `record_visibility_status`; missing source text fails closed. Structured-CV validation stays unchanged.
- Added renderer integration regressions for complete and incomplete extracted PDF text. `python -m pytest -q tests/test_cv_render_acceptance.py tests/test_fitcv_cp/test_run_artifact_contracts.py` — 94 passed.
- Replayed existing persisted Markdown from run `a7855021-4d95-49f0-bb8c-2b9b20d6a05d` with isolated settings, no agent regeneration. Render remained one page, but new visibility proof found two source-text omissions and rejected PDF (`renderer_visibility_failed` / `render_check_failed`). No PDF attached to canonical CV version; quality issue remains open for follow-up.
- Replayed after tightening word-boundary matching: same 2 missing source-text segments; proof still fails closed. Run used existing candidate/job evidence and configured external renderer; latest outputs remain under `C:\tmp\fitcv-langgraph-probe-final-627f85271c764c8a8666767e453f4b68\stage-replay-render-proof-fix2\`. Private Markdown/PDF contents and credentials are not committed. Keep tasks 3.1, 3.3, and 3.4 open; no cutover or obsolete-path removal.

### Three-job FitCV-entry probe - 2026-12-05

- Ran isolated FitCV `/runs` entry point against a 3-record subset of the supplied 55-job file and the exact configured candidate-profile path. Run identity and private artifacts remain in local probe storage; all six pipeline stages completed, all 3 records passed, and 3 Markdown CV versions persisted. Production remains opt-in; run is awaiting review.
- Workflow manifests report two `accepted` / `PASS` outcomes with one revision each and no deterministic check errors; third outcome is `review_required` / `REVISE` after one revision. Research reviews expose one job URL each, but independent page/source corroboration and full claim-by-claim verification remain undone.
- Both accepted workflow manifests report `renderer_execution_failed`; canonical CV-version rows settled `pdf_failed` with `renderer_identity_mismatch` because adapter found no matching verified proof. Persisted Markdown and workflow artifacts exist, but no PDF was attached. Third version remains PDF-pending because Validator did not accept it. Existing safe render-only replay path lacks verified proof in prior probes; no agent regeneration or unsafe stage replay was run.
- Private run artifacts and isolated SQLite database remain local and are excluded from publication. No credentials or generated CV text copied into this change. Task 3.1 remains open: PDF proof and independent source/factual review failed acceptance; tasks 3.3-3.4 remain open and incumbent routing stays default.

### Direct myCVs renderer spot-check - 2026-12-05

- Converted both accepted persisted Markdown artifacts with `scripts/renderers/mycvs_v1/build_refined_converter_generic.py` into local one-page A4 PDFs kept outside the repository; no model calls or canonical CV-version writes.
- Visual inspection found horizontal clipping in both outputs: contact URL and date-column text run past the right page edge. Keep renderer-integrated proof and production use blocked; task 3.1 remains open pending corrected layout, verified render proof, and source/factual review.


### Achievement-quality review follow-up — 2026-12-05

- Two captured read-only model reviews converged on missing evidence-density selection and authorized terminal-regeneration semantics, plus incomplete semantic-test and PDF-task specificity; one also found the stale one-revision default contradicting the three-total-round contract.
- Updated requirements, design, and tasks for these gaps. All new implementation and verification tasks remain open; no code or candidate-specific data added here.
### Achievement-quality implementation — 2026-12-05

- Composer/Validator rendered contracts now require evidence-supported contribution, scale/evidence, method/tool, and impact, while allowing unsupported dimensions to remain absent and forbidding invented facts or metrics. Validator compares candidate sources to draft and must cite the excerpt plus supporting source detail for material omissions.
- Existing evidence selection already combines weighted job-alignment channels, requirement coverage, and a multi-channel bonus; added regression proof that higher relevance plus channel breadth wins over relevance-only evidence. No new retrieval path or selection schema.
- `cv.workflow.max_rounds` now defaults to 3, validates as a positive integer in runtime and config, and counts total Composer/Validator rounds. Deterministic retries remain inside LLM execution; valid PASS stops immediately. Pass-with-corrections forces revision; exhaustion retains draft and feedback.
- Explicit `cv.workflow.regenerate: true` bypasses terminal draft/verdict reuse and cached Composer output while retaining compatible Researcher output. `force_regenerate` also available at workflow API boundary.
- Fresh verification: `python -m pytest tests/test_cv_workflow.py tests/test_cv_workflow_pipeline_adapter.py tests/test_pipeline_agentic_late_stage.py tests/test_evidence.py tests/test_config.py -q -k 'not test_cv_policy_yaml_has_single_cv_acceptance_policy_declaration'` — 328 passed, 1 deselected; `openspec validate evaluate-prompt-first-cv-orchestration --strict` — valid; `git diff --check` — clean.
- The deselected legacy config test currently expects a second-line `cv_acceptance_policy` key although that key is first line in `config/policy/cv.yaml`; full selected suite surfaced this unrelated assertion failure.
- Tasks 2.5 and 3.1 remain open: no fresh real-data regeneration, accepted PDF proof/presentation, or canonical attachment verified in this implementation pass. Production cutover and cleanup remain gated by those tasks.

### Direct LangGraph real-data probe — 2026-12-05

- Ran the current `run_cv_workflow` implementation once against the supplied profile and one representative source record (CMS Intern, record 54/55), using the configured control-plane model route. Existing canonical run contained same job but lacked reusable LangGraph checkpoints and selected-evidence handoff; workflow was forced to regenerate. The probe recomputed evidence selection from the supplied profile/job and completed all three Composer–Validator rounds.
- Result: `review_required` / `REVISE` at the three-round maximum, with no deterministic Markdown check errors. This first direct probe passed the raw scraped job record to evidence retrieval; it lacked normalized requirements and responsibilities, so retrieval selected 0 despite 114 projected profile evidence items. Validator flagged unsupported certificate `Focus:` topics and English `Fluent` wording; composition omitted verified KOKUYO scope/outcome evidence. This did not establish factual completeness or acceptance.
- Output and sanitized result remain outside Git at `C:\tmp\fitcv-langgraph-probe-4a8b4d0147e04f979732c89ac21386ee\`; the private profile, job content, generated CV text, and credentials were not copied into OpenSpec. PDF rendering did not start because Validator did not accept the draft; no canonical CV-version attachment was exercised. This direct runtime probe does not substitute for the FitCV lifecycle boundary, so task 3.1 remains open and production cutover remains blocked.


### Corrected evidence handoff probe — 2026-12-05

- Inspected channel scoring and source-record context. Raw job data had title and description only; `required_skills`, `preferred_skills`, `responsibilities`, `domain`, and `job_family` were absent. Reused the matching persisted `structured_jobs_cache` record from the local FitCV database; it supplied 8 required skills, 2 preferred skills, 8 responsibilities, domain, and job-family fields.
- With the canonical enriched job context and the supplied candidate profile, retrieval found 8 merged candidates (4 required-skill, 4 responsibility), selected 2 evidence items from project and education sections, and produced `required_skill_support` max 0.142857 across 4 candidates and `responsibility_alignment` max 0.089552 across 4; `role_alignment` and `domain_alignment` remained 0. Selected evidence scores were 0.142857 (project) and 0.089552 (education). No profile text or selected evidence content copied here.
- Reran actual `run_cv_workflow` with this selected evidence, its selection summary, and structured requirement context. Result remained `review_required` / `REVISE` after 3 rounds; Markdown checks passed, but Validator returned three actionable corrections for project links, KOKUYO comparison-group precision, and Long Hung campaign decision-use detail.
- Outputs and sanitized diagnostics remain outside Git at `C:\tmp\fitcv-langgraph-corrected-handoff-6e836bc8637740ae93b809aee4f8bedd\`. Researcher reran because checkpoint identity changed with corrected context; no cross-fingerprint checkpoint reuse. PDF was not rendered because the workflow did not accept the draft; canonical CV-version attachment and lifecycle boundary remain unverified. Keep tasks 2.5 and 3.1 open; production cutover remains blocked.
