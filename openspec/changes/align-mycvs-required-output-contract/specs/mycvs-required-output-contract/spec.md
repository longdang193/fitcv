## ADDED Requirements

### Requirement: Current-policy CV generation rebuilds stale content plans
When CV generation starts or replays under current policy, the pipeline SHALL rebuild `content_plan` from compatible CV analysis and canonical profile data before computing generation fingerprints, looking up reusable artifacts, composing, or rendering, preserving historical plans only when explicit historical replay is requested.

#### Scenario: Stale unbounded content plan is replaced on current-policy replay
- **WHEN** an `analysis_record` carries an older `content_plan` with 6 projects and 130 skills and CV generation runs under current policy
- **THEN** `build_cv_content_plan()` replaces the stale `content_plan` with a bounded plan before artifact lookup and rendering

### Requirement: Pre-plan project and skill budgets bound selection without fabrication
`section_policy.py` and `build_cv_content_plan()` SHALL enforce a 2–3 project budget (maximum 3; backfill to 2 when at least 2 grounded canonical projects exist; never fabricate missing projects when fewer than 2 exist) and a concise non-language skill budget (default 12, relevance-ordered and deduplicated) before `records_selected_for_render` is finalized.

#### Scenario: Four or more canonical projects are bounded to at most three
- **WHEN** a candidate profile contains 4 or more grounded projects
- **THEN** `build_cv_content_plan()` selects at most 3 projects and `validate_mycvs_v1_markdown()` passes without serializer-only truncation

#### Scenario: Sparse canonical projects are not fabricated
- **WHEN** a candidate profile contains 1 grounded project
- **THEN** `build_cv_content_plan()` selects that 1 project and does not fabricate a second project

### Requirement: Skills render in exactly four ordered categories with folded Languages
`_canonical_profile_sections()` and `_serialize_mycvs_v1_composed()` SHALL render `## Skills` using only `Business / Domain Knowledge`, `Programming`, `Tools & Frameworks`, and `Languages` in that fixed order, omitting genuinely empty groups and omitting any standalone `## Languages` section or `**Certifications:**` skill row.

#### Scenario: Legacy skill labels and standalone Languages are replaced
- **WHEN** a profile has skills categorized under `programming`, `analytics`, `tools`, and canonical languages `English` (`Fluent`) and `German` (`native: true`)
- **THEN** `## Skills` contains only `**Business / Domain Knowledge:**`, `**Programming:**`, `**Tools & Frameworks:**`, and `**Languages:** English (Fluent), German (Native)` in order, with no `Programming & Engineering`, `Analytics & BI`, `**Certifications:**`, or standalone `## Languages`

### Requirement: Standalone Certificates preserve Markdown URLs and sample presentation
`mycvs_v1` SHALL render `## Certificates` as a standalone section with `[Name](URL)` Markdown links when a validated URL is present, and SHALL format contact labels, degree titles, en-dash dates, `Role — Clarifier`, Education/Project metadata lines, and non-redundant overviews per the required sample template.

#### Scenario: Certificate URL and exact sample presentation render cleanly
- **WHEN** a structured CV includes a certificate with a validated URL, LinkedIn/GitHub contact URLs, ISO dates, `functional_clarifier`, Education `relevant_subjects`/`gpa`, and Project `tech_stack`
- **THEN** rendered Markdown emits `[Name](URL)`, compact contact labels, en-dash date ranges, `Role — Clarifier`, distinct Education metadata lines, ` · `-separated Project tags, and omits identity-only overview filler

### Requirement: Exact visible-Markdown fixture verifies production output contract
The test suite SHALL include `tests/fixtures/mycvs_v1_expected.md` and deterministic production-path regression tests verifying exact visible Markdown parity, edge cases, and 1-page PDF fit without live provider calls.

#### Scenario: Reference structured CV matches expected visible Markdown fixture
- **WHEN** the reference structured CV fixture is rendered through the production `mycvs_v1` path
- **THEN** `visible_markdown(actual)` equals `visible_markdown(expected)` in `tests/fixtures/mycvs_v1_expected.md`
