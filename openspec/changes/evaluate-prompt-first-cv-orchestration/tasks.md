# Tasks

## 1. Build the Full Multi-Agent Workflow

- [x] 1.1 Add and lock Python-compatible LangGraph dependency in `pyproject.toml` and `uv.lock`; verify dependency resolution with `uv lock --check` and existing test collection with `python -m pytest --collect-only -q` (4,051 tests collected).
- [ ] 1.2 Implement minimal graph state and deterministic LangGraph topology with Job Researcher, Composer, deterministic checks, independent Validator, same-Composer revision edge, and per-job identity; verify routing and resume cases.
- [ ] 1.3 Implement Job Researcher and versioned Markdown prompt; verify sourced role priorities, uncertainty, bounded configured tools, optional-research degradation, and no-JD blocker.
- [ ] 1.4 Implement holistic Markdown Composer and versioned prompt; verify accurate evidence selection, truthful stretch-fit language, concise template-compliant output, and revision that preserves valid content.
- [ ] 1.5 Implement lightweight deterministic checks and independent Validator prompt/contract; verify factual defects, acceptable paraphrases, advisory suggestions, mandatory-check precedence, malformed verdict handling, and fail-closed routing.
- [ ] 1.6 Set one automatic editorial revision as default; keep technical retry/resume under existing runtime ownership and verify technical retries do not consume revision budget.

## 2. Integrate with FitCV

- [ ] 2.1 Add explicit opt-in entry through existing FitCV pipeline; verify persisted-ranked-job and manual-JD inputs without rerunning ranking or changing incumbent output.
- [ ] 2.2 Reuse existing candidate evidence, LLM runtime, configuration, and research-tool availability; verify privacy-safe telemetry, bounded calls, and item-level provider errors.
- [ ] 2.3 Persist canonical `job_review.md` and `cv.md`, minimal verdict/identity metadata, and execution checkpoints using existing ownership; verify no complete legacy CV reconstruction is required for acceptance, persistence, display, or rendering.
- [ ] 2.4 Connect accepted Markdown bytes to existing PDF renderer and artifact acceptance; verify renderer/page-fit checks remain authoritative and PDF failure preserves valid Markdown.
- [ ] 2.5 Add integration regressions for persistence, lifecycle, resume, historical reads, and per-job failure isolation; verify failed jobs do not alter or rerun successful siblings.

## 3. Verify and Conditionally Replace

- [ ] 3.1 Run representative real jobs through opt-in FitCV entry points; inspect research sources, factual claims, editorial quality, Markdown output, and rendered PDFs against the existing checklist; record identities and fix demonstrated defects.
- [ ] 3.2 Verify end-to-end success, technical failure/resume, exhausted editorial revision, validator uncertainty, optional research failure, PDF failure, and sibling isolation with automated tests and fresh run evidence.
- [ ] 3.3 If verification passes, switch production CV-analysis/generation routing to LangGraph; verify existing ranked-job behavior, status, persistence, artifact access, rendering, and rollback. If verification fails, keep incumbent default and resolve findings before cutover.
- [ ] 3.4 After verified cutover, remove only obsolete overlapping orchestration and stale configuration; verify no remaining callers or historical artifact regressions and update affected documentation.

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
