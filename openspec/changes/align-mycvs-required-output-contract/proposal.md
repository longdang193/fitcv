# Proposal

## Why

Live CV generation on commit `b4193ccd` (`render-176906644d85498b89a65e987a02e24f.md` / `render-85e654064ec14a69a5c4013616e56917.md`) still does not match the user's required `mycvs_v1` Markdown output contract. Independent reviews (`GPT-5.6-Sol`, `GPT-6.2`) and the consolidated verdict identify three root causes:

1. **Stale content-plan reuse (`P0`):** `src/fitcv/agentic_cv_generation.py` uses `analysis_record.setdefault("content_plan", build_cv_content_plan(...))`, which silently retains an older, unbounded `content_plan` when replaying or continuing from prior analysis state.
2. **Selection & taxonomy mismatch (`P1`):**
   - `MYCVS_V1_SECTION_BUDGET` defaults skills to `max_items=20` (still verbose) and `projects.max_records=2` without an explicit 2–3 project backfill/cap contract, while `cv_generator.py` renders all selected projects without a safe pre-plan cap.
   - `_canonical_profile_sections()` emits `Programming & Engineering`, `Analytics & BI`, `category.title()`, or `"Skills"` instead of the exact four required groups: `Business / Domain Knowledge`, `Programming`, `Tools & Frameworks`, and `Languages`.
   - `_serialize_mycvs_v1_composed()` emits a standalone `## Languages` section instead of folding `**Languages:** Language (Proficiency)` into `## Skills`, and `combined_with_skills` injects a fifth `**Certifications:**` row while dropping certificate URLs.
   - Composition projection drops non-`level`/`proficiency` language fields (`native`, uniform `read`/`write`/`speak`).
3. **Presentation & regression-test drift (`P1`):**
   - Certificate links use `[Name](<URL>)` instead of `[Name](URL)`; contact labels show full URLs instead of `linkedin.com/in/longdhp` and `github.com/longdang193`; degree titles, en-dash dates (`Oct 2024 – Present`), and `Role — Clarifier` separators differ from the required template; nested Education (`Relevant subjects`, `GPA`, `Thesis`) and Project (`tech_stack` with ` · `, `period`) metadata are flattened or dropped; identity-only Experience/Project overviews leak through.
   - Existing regression tests in `tests/test_cv_generator.py` explicitly assert the old labels (`Programming & Engineering`, `Analytics & BI`, `## Languages`, `**Certifications:**`), and no exact visible-Markdown fixture test enforces the required template.

## What Changes

- **Diagnostic verification & stale-plan rebuild (`src/fitcv/agentic_cv_generation.py`):**
  - Add a lightweight no-LLM diagnostic probe and ensure CV generation / stage replay rebuilds `content_plan` from compatible CV analysis and current effective policy before fingerprinting, artifact-reuse lookup, composition, and rendering (preserving historical plans only when explicit historical replay is requested).
- **Bounded 2–3 project & concise skill selection (`src/fitcv/section_policy.py`, `src/fitcv/agentic_cv_generation.py`):**
  - Set `projects` budget to support 2–3 selected projects (cap at 3; backfill to 2 when ≥2 grounded canonical projects exist; never fabricate when <2 exist) at the content-plan owner—not serializer-only `projects[:3]`.
  - Reduce default non-language skills cap in `MYCVS_V1_SECTION_BUDGET` to a concise budget (e.g., `12` items/tokens, preserving JD relevance ordering and deduplication).
- **Exact 4-group Skills + folded Languages (`src/fitcv/cv_generator.py`):**
  - Replace open-ended category mapping with the exact ordered taxonomy: `Business / Domain Knowledge`, `Programming`, `Tools & Frameworks`, and `Languages` (omitting genuinely empty groups; deterministic fallback + advisory diagnostic for uncategorized skills; no LLM call or rejection gate).
  - Fold canonical languages into the `**Languages:** Language (Proficiency)` group inside `## Skills`, remove standalone `## Languages`, and resolve `level`/`proficiency`, `native` -> `Native`, and uniform `read`/`write`/`speak` without fabricating missing proficiency.
- **Standalone linked Certificates & exact template presentation (`src/fitcv/cv_generator.py`):**
  - Render `## Certificates` as a standalone section with `[Name](URL)` Markdown links (preserving safe URL handling) and remove `**Certifications:**` from `## Skills`.
  - Align compact contact labels (`linkedin.com/in/longdhp`, `github.com/longdang193`), degree formatting (`M. Sc. ...`, `Bachelor's Degree in ...`), en-dash dates (`Oct 2024 – Present`), `Official Role — Clarifier`, distinct Education/Project metadata lines (`Relevant subjects:`, `GPA:`, `Thesis:`, ` · `-separated Project tags), and local removal of redundant identity-only overviews.
- **Authoritative fixture & regression tests (`tests/fixtures/mycvs_v1_expected.md`, `tests/test_cv_generator.py`):**
  - Add `tests/fixtures/mycvs_v1_expected.md` as the normative visible-Markdown fixture and update/add deterministic production-path regression tests (including edge cases and 1-page PDF fit) without modifying `cv_presets.py` unless preset-owned metadata is explicitly required.

## Capabilities

### New Capabilities
- `mycvs-required-output-contract`: Enforces stale-plan rebuild on current-policy CV generation, pre-plan 2–3 project and concise skill selection, exact 4-category `Skills` with folded `Language (Proficiency)`, standalone linked `Certificates`, exact sample presentation grammar, and fixture-based regression verification.

### Modified Capabilities
- None (supersedes presentation/budget gaps observed against `enforce-cv-tailoring-budgets-and-presentation` via a focused delta change).

## Impact

- Affected files: `src/fitcv/agentic_cv_generation.py`, `src/fitcv/section_policy.py`, `src/fitcv/cv_generator.py`, `tests/test_cv_generator.py`, `tests/fixtures/mycvs_v1_expected.md` (new). `src/fitcv/cv_presets.py` requires no change.
- Preserves existing canonical-record grounding, validator invariants, failure isolation, and single-owner retry boundaries; introduces zero new LLM calls, repair agents, or hard lexical gates.
