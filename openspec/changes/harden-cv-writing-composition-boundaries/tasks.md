# Tasks



## 1. Contract and Selection



- [x] 1.1 Define separate canonical, provider-owned writing, and template-ready models; expose stable record identity while excluding canonical facts from writable provider fields.

- [x] 1.2 Make content-plan selection policy-aware: reuse verified evidence and requirement ordering, preserve source-driven sections, and keep claim/bullet budgets separate from record-count budgets.

- [x] 1.3 Preserve selection authority through normalization, repair/backfill, validation, trimming, composition, and rendering; distinguish absent legacy selection from explicit non-empty and explicit empty selection.

- [x] 1.4 Merge only by stable canonical ID or a unique immutable legacy key; quarantine missing or ambiguous identities, allowlist prose fields, and retain evidence-grounding/protected-fact validation.



## 2. Runtime Boundary



- [x] 2.1 Capture validated provider output before local normalization, composition, template rendering, or PDF rendering; preserve it on local failure with a typed diagnostic.

- [x] 2.2 Keep automatic LLM-runtime retries limited to provider transport, decode, and provider-contract failures; preserve intentional targeted repair/regeneration as a separate higher-level action.

- [x] 2.3 Verify independent sibling CV items remain successful when one item fails, without repeating or invalidating successful siblings.



## 3. Presentation and Packaging



- [x] 3.1 Keep one authoritative versioned deterministic presentation path, remove stale `obey the rendering reference template` runtime wording, and verify visible Markdown golden output plus render-proof identity.

- [x] 3.2 Keep the current serializer unless a small isolated probe proves a lower-risk replacement; package Jinja2 in `[project].dependencies` because production imports it, and verify installed-resource rendering.

- [x] 3.3 Preserve grouped skills, relevance ordering, languages, optional canonical fields, headings, links, dates, and whitespace; verify representative Markdown and native PDF output.



## 4. Replay and Acceptance



- [x] 4.1 Add bounded local composition/render replay from compatible content-plan, selected-canonical-record, validated-provider-output, configuration, and lineage inputs; verify zero provider calls and a typed unavailable outcome for missing or incompatible inputs.

- [x] 4.2 Add production composition-path fixtures covering explicit empty selection, canonical ownership, identity quarantine, evidence grounding, contact rows, links, headings, dates, whitespace, skills, and languages.

- [x] 4.3 Run focused CV tests, retry-isolation and local-replay tests, native PDF acceptance tests, installed-package rendering checks, strict OpenSpec validation, and `git diff --check`; record results in change evidence.



## 5. Issue #155: Grounded Experience and Projects Content



- [x] 5.1 Add one shared bounded prose projection for Experience and Projects: preserve explicit top-level prose, project meaningful supported nested evidence, filter placeholders and malformed entries, stable-dedupe, preserve ownership, and avoid recursive or unbounded flattening; add focused unit coverage.

- [x] 5.2 Build compact writer input from resolved selected Experience and Project records; carry stable record IDs and grounded prose; align live provider schema, prompt example/schema, normalizers, and Project URL fields; prove full-profile and unbounded baseline records are not serialized.

- [x] 5.3 Make composition identity-safe: match by stable ID or unique immutable compatibility key, quarantine missing or ambiguous matches, merge only writer-owned prose, preserve canonical identity/dates/links/membership, and retain grounded prose when provider prose is empty or placeholder-only.

- [x] 5.4 Preserve explicit empty selection and sparse-record behavior; ensure locally recoverable omissions do not raise provider-parse failures or trigger another LLM call; cover duplicate identity, immutable URL/identity, placeholder output, evidence-free records, and successful sibling items.

- [x] 5.5 Add production-path regression fixtures with nested Experience and Project evidence plus metadata-only provider output; assert substantive representative prose in Markdown and extracted PDF text without exact full-document equality or rigid minimum bullet counts.

- [x] 5.6 Run focused Issue #155 tests, strict OpenSpec validation, `git diff --check`, and the relevant production-path verification; record results here before marking this follow-up complete.



## Workflow follow-up



- Archive the change after implementation and verification are complete.



## Verification evidence



- Focused CV/runtime suite: `pytest -q tests/test_cv_generator.py tests/test_pipeline_agentic_late_stage.py tests/test_agentic_cv_generation.py tests/test_llm_runtime.py` — 218 passed.

- Native PDF and render-proof checks: `pytest -q tests/test_cv_generator.py -k "native_acceptance or pdf or render_proof or markdown"` — 12 passed; `pytest -q tests/test_pipeline_agentic_late_stage.py -k "pdf"` — 7 passed.

- Installed-package Jinja2 probe: wheel build/install with `pip install --no-deps --target`, then `render_cv_template` — pass.

- OpenSpec and formatting checks: `openspec validate harden-cv-writing-composition-boundaries --strict`, `git diff --check`, and `python -m compileall -q src/fitcv tests/test_cv_generator.py tests/test_pipeline_agentic_late_stage.py` — pass.

- Broader pipeline/store suite: 490 passed, 1 unrelated pre-existing failure in `tests/test_fitcv_cp/test_sqlite_store.py::test_candidate_profile_lifecycle_preserves_revision_payload_and_run_snapshot`; no SQLite files changed by this change.

- Real-data managed-profile probe: run `6b4045f8-35b6-4243-85b4-e69daedb39e6` reached CV generation, but all 9 PDF render-proof attempts failed because `pdftotext` emitted U+FFFD for the canonical Unicode em dash; existing artifacts were retained for local replay.

- Post-probe fix: normalize NFKC text, Unicode dash punctuation, and U+FFFD before render-proof matching; no provider regeneration required.



- Artifact-reuse render-proof replay: reused the 9 existing PDFs from the managed-profile probe, decoded `pdftotext` output as UTF-8, and passed render visibility for all 9 without provider calls.



- Issue #155 follow-up suite: `pytest -q tests/test_cv_generator.py tests/test_cv_render_acceptance.py tests/test_pipeline_agentic_late_stage.py tests/test_agentic_cv_generation.py tests/test_validator.py tests/test_llm_runtime.py tests/test_candidate.py` — 350 passed, 1 skipped.
- Issue #155 compile, diff, and strict OpenSpec validation: `python -m compileall -q src/fitcv tests/test_cv_generator.py tests/test_pipeline_agentic_late_stage.py tests/test_cv_render_acceptance.py`, `git diff --check`, and `openspec validate harden-cv-writing-composition-boundaries --strict` — pass.
