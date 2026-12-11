## 1. Diagnostics & Stale Content-Plan Fix (P0)

- [x] 1.1 Add a zero-LLM diagnostic probe (runtime revision, effective CV config, `content_plan` source/counts, `structured_cv` counts, serializer branch, artifact reuse status) to confirm the active execution path.
- [x] 1.2 Replace `analysis_record.setdefault("content_plan", ...)` in `src/fitcv/agentic_cv_generation.py` so current-policy runs and replays rebuild `content_plan` before fingerprinting, artifact lookup, composition, and rendering (preserving historical plans only on explicit historical replay).

## 2. Pre-Plan Selection Budgets (P1)

- [x] 2.1 Update `MYCVS_V1_SECTION_BUDGET` in `src/fitcv/section_policy.py` and `build_cv_content_plan()` in `src/fitcv/agentic_cv_generation.py` to cap `projects` at 3 (backfilling to 2 when ≥2 grounded projects exist; never fabricating when <2 exist).
- [x] 2.2 Reduce default non-language `skills` `max_items`/`max_tokens` in `MYCVS_V1_SECTION_BUDGET` to a concise cap (default `12`), preserving JD relevance order and deduplication.

## 3. Exact 4-Group Skills, Folded Languages & Presentation (P1)

- [x] 3.1 Update `_canonical_profile_sections()` in `src/fitcv/cv_generator.py` to map skills strictly into `Business / Domain Knowledge`, `Programming`, and `Tools & Frameworks` (removing `Programming & Engineering`, `Analytics & BI`, `category.title()`, and `"Skills"` fallbacks; adding deterministic fallback + advisory diagnostic for uncategorized skills).
- [x] 3.2 Update `_canonical_profile_sections()` and `_serialize_mycvs_v1_composed()` to resolve language proficiency (`level`/`proficiency`, `native` -> `Native`, uniform `read`/`write`/`speak`), render `**Languages:** Language (Proficiency)` inside `## Skills`, and remove standalone `## Languages`.
- [x] 3.3 Render `## Certificates` standalone with `[Name](URL)` links (no `combined_with_skills` `**Certifications:**` row inside `## Skills`) using a shared safe Markdown-link helper.
- [x] 3.4 Align compact contact labels (`linkedin.com/in/...`, `github.com/...`), degree formatting (`M. Sc. ...`, `Bachelor's Degree in ...`), en-dash dates (`Oct 2024 – Present`), `Official Role — Clarifier`, distinct Education/Project metadata lines (`Relevant subjects:`, `GPA:`, `Thesis:`, ` · `-separated tags), and local removal of identity-only overviews.

## 4. Normative Fixture & Regression Verification

- [x] 4.1 Add `tests/fixtures/mycvs_v1_expected.md` representing the required visible-Markdown contract.
- [x] 4.2 Update obsolete assertions in `tests/test_cv_generator.py` (`test_prose_projection_and_merge_enforce_bullet_budget_and_omit_unauthorized_overview`, etc.) and add deterministic regression tests for exact fixture parity, 4+ projects -> max 3, 1–2 projects without fabrication, >cap skills, exact 4 skill labels, `Native`/missing language proficiency, linked/unlinked certificates, stale-plan replay rebuild, and 1-page PDF fit.
- [x] 4.3 Run `openspec validate align-mycvs-required-output-contract --strict`, focused `pytest`, and `git diff --check`.
