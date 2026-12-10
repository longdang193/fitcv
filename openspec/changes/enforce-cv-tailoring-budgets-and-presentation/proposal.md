# Proposal

## Why

Commit `2358dae4` restored grounded Experience and Projects achievements, so generated CVs no longer drop section prose. However, live real-data probing (`render-bd9c8582cc894693b45a7212f28320ea.md`) and follow-up review show FitCV still emits a comprehensive candidate-profile inventory (5 PDF pages vs `max_pages=1`) instead of a concise, role-tailored CV:

1. **Unbounded fallback on zero claims:** `_select_records_for_claims()` returns `deepcopy(records)` when `claims_by_section` is empty, expanding optional/tailorable sections (e.g., all 6 Projects) even when zero project claims were approved.
2. **Claim limits do not bound rendered prose:** `_section_claim_limits()` caps `approved_claims` only, while `_project_section_record_prose()` and `_merge_canonical_section_records()` pass all top-level bullets (`bullets`, `achievements`, `highlights`) and unbudgeted provider bullets across every selected record, and the prompt still mandates `3-5 achievement bullets` plus `one overview` per Experience.
3. **Certifications & Skills policy bypass:** `build_cv_content_plan()` copies all baseline certifications and skills; `resolve_mycvs_v1_policy()` ignores `max_items`/`display_mode`; `_canonical_profile_sections()` re-flattens the entire profile via `flatten_skills(profile)` into one flat alphabetical `"Skills"` list; `_serialize_mycvs_v1_composed()` ignores `combined_with_skills` and never renders `languages`.
4. **Presentation & overview gaps:** Generated `overview` fields are merged even when absent in canonical source/contract; `functional_clarifier` is merged but never serialized; nested Education details/courses/GPA/thesis and Project `Technology stack` evidence are dropped; display formatting (`Oct 2024 – Present`, `M. Sc.`, compact link labels, canonical skill display names) is missing.
5. **Conflated diagnostics & misleading audit metadata:** `render_cv_native_acceptance()` hardcodes 1-page comparison and lets visibility failure overwrite `page_fit_status`, blocking overflow trimming; `audit_metadata.selected_evidence_ids` reports all incoming evidence rather than approved selections.

## What Changes

- **Policy-bounded selection & fallback (`src/fitcv/agentic_cv_generation.py`, `src/fitcv/section_policy.py`):**
  - Separate canonical existence from render selection. Add configurable record and bullet/item editorial budgets (`max_records`, `max_bullets_per_record`, `max_items`) in `section_policy.py`.
  - Replace `_select_records_for_claims()` all-records fallback with policy-aware bounded selection using existing relevance/priority/recency signals (explicit `[]` stays `[]`; no new LLM call or ranking algorithm).
  - Materialize approved-claim priority and section/per-record bullet budgets into both compact writer input and deterministic prose projection/merge; remove rigid `3-5` bullet minimum and blanket `overview` mandate from writer prompts.
- **Authoritative Skills, Certifications, and Languages (`src/fitcv/agentic_cv_generation.py`, `src/fitcv/cv_generator.py`, `src/fitcv/section_policy.py`):**
  - Honor `records_selected_for_render["skills"]` and `records_selected_for_render["certifications"]` without re-flattening the full profile at render time.
  - Respect `skills.display_mode` (`grouped` vs flat) and `certifications.display_mode` (`combined_with_skills` vs standalone `## Certificates`) plus configured `max_items` / `max_records`.
  - Include canonical `languages` (with proficiency) in `MYCVS_V1_SECTION_ORDER` and render them deterministically when present.
- **Controlled `overview` & deterministic presentation (`src/fitcv/cv_generator.py`, `src/fitcv/candidate.py`):**
  - Only emit `overview` on Projects (and non-contract-marked Experience) when explicit source prose or contract metadata authorizes it; silently omit unauthorized optional `overview` additions without triggering provider retries.
  - Render `functional_clarifier` beside canonical titles without mutating canonical `role`.
  - Preserve supported Education details/courses/GPA/thesis and Project `Technology stack` / duration metadata cleanly.
  - Add deterministic presentation formatters (dates, degree labels, compact contact/project link labels, skill display casing) while keeping canonical matching/audit values intact.
- **Concise editorial writing guidance (`src/fitcv/prompts/templates/cv_generation_structured_write_v1.md`):**
  - Add clear, non-gating editorial principles (Summary ~40–50 words establishing current identity; Experience action/scope/method/impact without repeating overview; Projects problem -> implementation -> evidence -> intended value without invented outcomes).
- **Decoupled render diagnostics & audit clarity (`src/fitcv/cv_generator.py`, `src/fitcv/agentic_cv_generation.py`):**
  - Keep `renderer_status`, `page_fit_status` (using configured `max_pages`), `record_visibility_status`, and `prose_visibility_status` independent; allow deterministic overflow trimming whenever `page_count > max_pages` from a rendered PDF.
  - Align expected PDF visibility headings/labels with resolved presentation mode (`combined_with_skills` vs standalone `## Certificates`).
  - Expose `approved_evidence_ids` / `selected_record_ids` clearly alongside raw incoming `selected_evidence_ids` in audit metadata.
- **Non-fragility boundary:** No new LLM calls, no second repair agent, no hard lexical quality gates, and no brittle exact full-text validation rules.

## Capabilities

### New Capabilities

- `cv-tailoring-budgets-and-presentation`: Policy-bounded record/bullet/skill/certification/language selection, controlled optional prose, deterministic display formatting, editorial prompt guidance, and decoupled render diagnostics.

### Modified Capabilities

None. Existing `openspec/specs/` contains no base specs, and `harden-cv-writing-composition-boundaries` remains complete as the foundation for identity-safe composition and nested evidence projection.

## Impact

- `src/fitcv/section_policy.py`: configurable record/bullet/skill/certification budgets, display-mode policy resolution, `languages` section ordering.
- `src/fitcv/agentic_cv_generation.py`: bounded claim-to-record fallback, budget-aware prose allocation, authoritative certifications/skills/languages in content plan, overflow-trim gating, clear audit metadata.
- `src/fitcv/cv_generator.py`: authoritative selected skills/certifications/languages projection, controlled `overview` merge, `functional_clarifier` + Education/Project metadata projection, deterministic display formatters, decoupled `render_cv_native_acceptance` statuses, dynamic visibility expectations.
- `src/fitcv/prompts/templates/cv_generation_structured_write_v1.md`: concise editorial writing policy without hard prompt/runtime bottlenecks.
- `tests/`: unit and production-path regression tests for bounded fallback, bullet/record/cert/skill budgets, languages, education/project metadata, clarifiers, formatting, and decoupled render acceptance.
