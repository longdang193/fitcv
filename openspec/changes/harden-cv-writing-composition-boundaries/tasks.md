# Tasks

## 1. Contract and Selection

- [ ] 1.1 Define provider-owned writing model and final template-ready model; derive or adapt provider schema and verify canonical identity fields are absent from writable output.
- [ ] 1.2 Change content-plan production so `records_selected_for_render` uses existing verified evidence signals and section budgets; verify dense-profile tests exclude unselected records.
- [ ] 1.3 Add stable-record matching and explicit generated-field allowlist; verify provider employer, role, dates, URLs, and arbitrary keys cannot overwrite canonical data.

## 2. Runtime Boundary

- [ ] 2.1 Split provider parsing/validation from local normalization, composition, and Markdown/PDF rendering; verify valid provider output is preserved when a local stage fails.
- [ ] 2.2 Keep provider retries limited to provider decode/contract failures; verify local serializer/template failures do not create another provider request.
- [ ] 2.3 Verify independent sibling CV items remain successful when one item fails.

## 3. Presentation and Packaging

- [ ] 3.1 Consolidate myCVs visible layout into one versioned Jinja2 template and remove stale `obey the rendering reference template` runtime wording; verify visible Markdown golden output.
- [ ] 3.2 Move Jinja2 into `[project].dependencies` and verify clean package installation/import without dev dependency groups.
- [ ] 3.3 Preserve grouped skills, relevance ordering, languages, and supported canonical optional fields; verify representative Markdown and PDF output.

## 4. Replay and Acceptance

- [ ] 4.1 Add stage-level replay using saved content-plan and provider-response artifacts; verify replay performs zero LLM calls and writes a new run identity.
- [ ] 4.2 Add production composition-path golden fixture covering contact rows, links, headings, dates, whitespace, skills, and languages.
- [ ] 4.3 Run focused CV tests, native PDF acceptance tests, and clean package verification; record results in change evidence.

## Workflow follow-up

- Archive the change after implementation and verification are complete.
