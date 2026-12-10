## 1. Policy-Bounded Selection & Budgets

- [x] 1.1 Extend `src/fitcv/section_policy.py` (`MYCVS_V1_SECTION_BUDGET`, `resolve_mycvs_v1_policy`, `MYCVS_V1_SECTION_ORDER`) with configurable `max_records`, `max_bullets_per_record`, `max_items`, `display_mode` support for `certifications` and `skills`, and `languages` section ordering.
- [x] 1.2 Update `_select_records_for_claims()` and `build_cv_content_plan()` in `src/fitcv/agentic_cv_generation.py` to replace the full-baseline fallback on empty claims with policy-bounded selection (preserving explicit `[]` and prioritizing existing relevance/priority without new LLM calls).
- [x] 1.3 Allocate section bullet budgets across selected records in `build_cv_content_plan()` and enforce the effective cap in `_project_section_record_prose()` across both top-level bullet fields (`bullets`, `achievements`, `highlights`) and nested `evidence`.
- [x] 1.4 Remove conflicting `3-5 achievement bullets` and mandatory `one overview` prompt constraints in `src/fitcv/cv_generator.py`; update `build_cv_content_plan()` / `audit_metadata` to distinguish `approved_evidence_ids` and `selected_record_ids` from raw incoming `selected_evidence_ids`.

## 2. Authoritative Skills, Certifications, Languages & Overview Ownership

- [x] 2.1 Update `build_cv_content_plan()` and `_canonical_profile_sections()` so bounded, JD-prioritized `skills` (`max_items`, `display_mode`), `certifications` (`max_records`, `display_mode`), and `languages` are authoritative and never re-expanded via `flatten_skills(profile)` at render time.
- [x] 2.2 Update `_serialize_mycvs_v1_composed()` in `src/fitcv/cv_generator.py` to support grouped skills, `certifications.display_mode` (`standalone` vs `combined_with_skills`), and canonical `languages` rendering.
- [x] 2.3 Enforce controlled `overview` merge rules in `_merge_canonical_section_records()` so unauthorized provider-synthesized `overview` fields are silently omitted locally without triggering retries.

## 3. Deterministic Presentation & Editorial Prompt Guidance

- [x] 3.1 Render `functional_clarifier` in `_serialize_mycvs_v1_composed()` without mutating canonical `role`; preserve supported Education `details`/`courses`/`gpa`/`thesis` and Project `Technology stack`/duration metadata cleanly in canonical projection.
- [x] 3.2 Add deterministic display formatters in `src/fitcv/cv_generator.py` for dates (`Mon YYYY`), degree prefixes, compact contact/project link labels, and skill display capitalization while keeping canonical matching/grounding strings unchanged.
- [x] 3.3 Update `src/fitcv/prompts/templates/cv_generation_structured_write_v1.md` with concise editorial writing guidance (Summary identity/length, Experience action/scope/method/impact, Projects problem/implementation/evidence/value, zero invented metrics) without introducing hard lexical gates or extra repair loops.

## 4. Decoupled Render Diagnostics, Trimming & Verification

- [x] 4.1 Decouple `renderer_status`, `page_fit_status` (reading configured `cv.validation.max_pages`), `record_visibility_status`, and `prose_visibility_status` in `render_cv_native_acceptance()`; align expected visibility headings/labels with the shared presentation formatter and `display_mode`.
- [x] 4.2 Allow deterministic overflow trimming in `agentic_cv_generation.py` and `trim_structured_cv_for_page_fit()` whenever a rendered PDF exceeds `max_pages`, and align `_backfill_required_sections_from_profile()` with resolved content-plan selection.
- [x] 4.3 Add focused unit and production-path regression tests in `tests/` for bounded zero-claim fallback, per-CV bullet/record/cert/skill budgets, `combined_with_skills`, `languages`, unauthorized `overview` omission, `functional_clarifier`/formatting, and decoupled render acceptance.
- [x] 4.4 Run focused pytest suite, `openspec validate enforce-cv-tailoring-budgets-and-presentation --strict`, `git diff --check`, and stage-level replay probe on `data/candidate_profile.private.2026-11-06.v5.yaml` + `data/jobs.2026-11-28-21.test.json`.
