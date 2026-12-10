# Design

## Context

`harden-cv-writing-composition-boundaries` (`2358dae4`) established three data boundaries, nested evidence projection, identity-safe prose merging, and retry isolation. However, live probing showed that preserving canonical facts without enforcing editorial budgets produces a 5-page profile dump:
- `_select_records_for_claims()` expands empty claim buckets into all baseline records;
- `_section_claim_limits()` caps `approved_claims` but never caps rendered records, top-level bullets, certifications, or skills;
- `_canonical_profile_sections()` re-flattens the entire profile into one alphabetical `Skills` list;
- `_serialize_mycvs_v1_composed()` drops `functional_clarifier` and `languages`, ignores `display_mode`, and prints raw canonical ISO dates, long degree names, full URLs, and lowercase skill tokens;
- `render_cv_native_acceptance()` conflates visibility failure with `page_fit_status`, blocking overflow trimming.

## Goals / Non-Goals

**Goals:**
- Separate canonical profile authority (internal completeness) from render eligibility and editorial budgets (external conciseness).
- Keep selection, budgeting, and presentation deterministic inside the existing content-plan -> writer -> canonical-composition -> myCVs-serializer flow.
- Preserve failure isolation, retry ownership, and zero-provider-call local replay.

**Non-Goals:**
- No second ranking algorithm or extra LLM call for selection, trimming, or formatting.
- No separate editorial/critique agent or iterative LLM compression loop.
- No rigid hard runtime gates on word count, minimum bullets, or subjective prose style.
- No mutation of canonical matching/grounding/audit identifiers for display formatting.

## Decisions

### 1. Policy-bounded selection and zero-claim fallback

`MYCVS_V1_SECTION_BUDGET` and `resolve_mycvs_v1_policy()` gain configurable editorial controls (overridable via `cv.composition` config) rather than `None`/unbounded defaults:
- `experience`: configurable `max_records` (default `2`) and `max_bullets_per_record` (default `4`), plus aggregate claim/bullet cap;
- `projects`: configurable `max_records` (default `2`, expandable to `3` when supported/configured) and `max_bullets_per_record` (default `3`);
- `certifications`: configurable `max_records` (default `3`, honoring `cv.composition.certifications.max_items` when set) and `display_mode` (`standalone` vs `combined_with_skills`);
- `skills`: configurable `max_items` (default `20`) and `display_mode` (`grouped` vs flat);
- `languages`: included in `MYCVS_V1_SECTION_ORDER` as source-driven optional canonical section.

In `_select_records_for_claims()`:
- When verified claims exist for a section, keep matched parent records ordered by verified-claim support and existing evidence score, capped at `max_records`.
- When zero verified claims exist for `projects` (tailorable optional section): select a bounded subset (`<= max_records`) only if section policy specifies fallback backfill from existing relevance/recency/profile order; otherwise `[]`. Never return the entire unbounded baseline list.
- For `experience`: retain transferable employment history up to `max_records` using existing profile order/relevance when zero JD-specific claims exist, unless explicitly resolved empty (`[]`).
- Explicit empty `[]` in `records_selected_for_render` remains `[]` across normalization, backfill, validation, and rendering.

### 2. Budget-aware prose projection and controlled optional `overview`

Distinguish the writer's grounded evidence pool from the final rendered bullet budget:
- `build_cv_content_plan()` allocates per-record bullet caps from the section budget, prioritizing bullets backed by approved requirement-supporting claims before general canonical highlights.
- `_project_section_record_prose()` applies the effective bullet cap across **both** top-level `bullets`/`achievements`/`highlights` and nested `evidence` (not nested evidence alone).
- Remove `"Preserve canonical Experience records with one overview and 3-5 achievement bullets"` from `build_structured_generation_prompt()` so sparse records and concise 2–3 bullet selections remain valid.
- In `_merge_canonical_section_records()`, `overview` is accepted for a record only when canonical source prose exists OR the selected record/plan carries an explicit `overview_writable` marker; otherwise an extra provider-generated `overview` is silently omitted locally without triggering a retry or parse failure.

### 3. Authoritative Skills, Certifications, Languages, Education, and Project metadata

- **Skills:** When `records_selected_for_render["skills"]` is present, `_profile_for_content_plan()` and `_canonical_profile_sections()` MUST use that bounded, JD-prioritized selection directly without calling `flatten_skills(profile)` over unselected Experience/Project records. Preserve configured skill categories (`Business / Domain`, `Programming`, `Tools & Frameworks`, etc.) when `display_mode == "grouped"`.
- **Certifications:** `build_cv_content_plan()` selects up to `max_records` certifications prioritized by JD/skill overlap (preserving profile order on ties). `_serialize_mycvs_v1_composed()` honors `display_mode`: standalone `## Certificates` vs inline `Certifications` group inside `## Skills` when `combined_with_skills` is active.
- **Languages:** `_canonical_profile_sections()` and `_serialize_mycvs_v1_composed()` preserve and render canonical `languages` (`Name (Proficiency)`) when non-empty in the resolved plan/profile.
- **Education & Project metadata:** Project `details`, `gpa`, `courses`, `thesis` (when grounded/present) and Project nested `Technology stack` / `duration` into canonical fields cleanly without flattening technology names into achievement bullets.
- **Functional clarifier:** Render `functional_clarifier` next to/under the official `role` (e.g., `**Role (Clarifier)**` or subtitle) only when grounded/merged, leaving canonical `role` intact for grounding validation.

### 4. Deterministic presentation formatting without canonical mutation

Add pure display-formatting helpers in `src/fitcv/cv_generator.py` used only at Markdown serialization time:
- Dates: `YYYY-MM` -> `Mon YYYY` (`2024-10 - Present` -> `Oct 2024 – Present`); pass through unparseable/already-formatted strings safely.
- Degrees: normalize verbose prefixes for display (`Master of Science` -> `M.Sc.`, `Bachelor's Degree` -> `B.Sc.` / `B.A.` only when unambiguous or keep clean display mapping).
- Contact & project link labels: render compact labels (`github.com/...`, `linkedin.com/in/...`) with canonical `https://...` targets preserved in Markdown links.
- Skill display labels: map canonical lowercase keys via optional display mapping / title-case rules (`microsoft power bi` -> `Power BI`, `sql` -> `SQL`, `mlops` -> `MLOps`) while keeping `canonicalize_skill()` keys unchanged for matching and validation.

### 5. Editorial prompt guidance and decoupled render acceptance

- Extend `src/fitcv/prompts/templates/cv_generation_structured_write_v1.md` with concise editorial guidance (tailoring over inventory; ~40–50 word Summary establishing current academic/professional identity; Experience action/scope/method/impact avoiding overview repetition; Projects problem -> implementation -> evidence -> intended value without invented metrics). Keep these as prompt instructions, not brittle runtime string validators.
- In `render_cv_native_acceptance()`:
  - Read `max_pages` from `config` (default `1`) rather than hardcoding `1`.
  - Keep `renderer_status`, `page_fit_status` (`page_count <= max_pages`), `record_visibility_status`, and `prose_visibility_status` independent; never overwrite `page_fit_status` on visibility failure.
  - Derive expected headings/record markers from the same resolved presentation model (so `combined_with_skills` does not fail expecting `## Certificates`).
  - In `agentic_cv_generation.py`, permit deterministic overflow trimming whenever a PDF rendered with `page_count > max_pages` regardless of visibility warnings, and allow `trim_structured_cv_for_page_fit()` to trim excess bullets/optional items within policy-protected boundaries while preserving at least one grounded representative per selected record.
- In `audit_metadata`, report `approved_evidence_ids` and `selected_record_ids` distinctly from raw incoming `selected_evidence_ids`.

## Risks / Trade-offs

- **Over-aggressive pruning:** Dropping all Projects on zero verified claims could remove strong portfolio evidence for adjacent roles. *Mitigation:* Configurable fallback (`max_records=2` via existing relevance/priority when allowed by policy, explicit `[]` honored when resolved empty).
- **Display-formatter vs PDF-visibility mismatch:** Formatting `2024-10` as `Oct 2024` or `github.com/...` changes rendered text. *Mitigation:* Build `_render_visibility_expectations()` from the same display formatter / shared presentation model so expectations and rendered PDF never drift.
- **Compatibility with existing tests:** Existing tests asserting `MYCVS_V1_SECTION_BUDGET` or full `flatten_skills` legacy behavior may rely on legacy/absent-plan mode. *Mitigation:* Apply strict policy budgets when `composition_plan` is active and update/add focused tests explicitly.
