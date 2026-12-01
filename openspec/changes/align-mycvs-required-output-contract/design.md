# Design

## Architectural Decisions

1. **Enforce project and skill counts at the content-plan owner, not serializer-only truncation:**
   - `_profile_for_content_plan()`, `validate_mycvs_v1_markdown()`, and `trim_structured_cv_for_page_fit()` require all selected canonical records in `records_selected_for_render` to remain visible. Adding `projects[:3]` only in `_serialize_mycvs_v1_composed()` would break fingerprint/plan parity and trigger validation failures.
   - Selection happens in `section_policy.py` (`MYCVS_V1_SECTION_BUDGET`) and `agentic_cv_generation.py` (`build_cv_content_plan()`): max 3 projects, backfill to 2 when ≥2 grounded canonical projects exist, never fabricate when <2 exist; concise non-language skills cap (default 12) preserving relevance ordering and deduplication.

2. **Rebuild `content_plan` under current policy before fingerprinting and reuse lookup:**
   - Replace `analysis_record.setdefault("content_plan", build_cv_content_plan(...))` in `agentic_cv_generation.py` with explicit rebuild when running or replaying CV generation under current policy, preserving historical plans only when explicit historical replay is requested.
   - Add a zero-LLM diagnostic probe to inspect runtime revision, effective config, `content_plan` source/counts, `structured_cv` counts, serializer branch, and artifact reuse status.

3. **Exact 4-group `Skills` taxonomy with folded `Languages`:**
   - `_canonical_profile_sections()` maps non-language skills strictly into `Business / Domain Knowledge`, `Programming`, or `Tools & Frameworks` (via configurable `skill_presentation` mapping + deterministic fallback with advisory diagnostic; no `Programming & Engineering`, `Analytics & BI`, `category.title()`, or generic `Skills` label).
   - Languages remain a separate canonical collection (excluded from the non-language skill cap), resolve proficiency from `level`/`proficiency`, `native` -> `Native`, or uniform `read`/`write`/`speak`, and render as the 4th group `**Languages:** Language (Proficiency), ...` inside `## Skills` instead of a standalone `## Languages` section. Empty groups are omitted.

4. **Standalone linked `## Certificates` and exact sample grammar:**
   - Render `## Certificates` standalone with `[Name](URL)` (using a shared safe Markdown-link helper; no angle brackets for ordinary safe URLs) and remove `**Certifications:**` from `## Skills`.
   - Deterministic presentation helpers format compact contact labels (`linkedin.com/in/longdhp`, `github.com/longdang193`), degree titles (`M. Sc. ...`, `Bachelor's Degree in ...`), en-dash date ranges (`Oct 2024 – Present`), `Official Role — Clarifier`, distinct Education/Project metadata lines (`Relevant subjects:`, `GPA:`, `Thesis:`, ` · `-separated tags), and strip identity-only Experience/Project overview paragraphs locally without provider retries.

5. **Normative fixture & non-goals:**
   - Add `tests/fixtures/mycvs_v1_expected.md` and compare `visible_markdown(actual) == visible_markdown(expected)` (stripping only machine audit/checksum comments).
   - Leave `src/fitcv/cv_presets.py` unchanged. Do not add LLM calls, editorial repair agents, or hard lexical rejection gates.
