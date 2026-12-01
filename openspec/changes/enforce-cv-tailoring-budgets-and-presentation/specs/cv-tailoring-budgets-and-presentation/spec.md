## ADDED Requirements

### Requirement: Policy-bounded record selection and fallback
The content planner SHALL apply configurable `max_records` budgets per section (`experience`, `projects`, `education`, `certifications`) and SHALL NOT expand an empty verified-claim bucket into the full baseline profile inventory. When no verified claims match a tailorable section, selection SHALL resolve either an explicit empty list `[]` or a bounded relevant subset (`<= max_records`) determined by existing relevance/priority policy without extra LLM calls.

#### Scenario: Zero verified project claims does not dump all projects
- **WHEN** a candidate profile has 6 projects and `claims_by_section["projects"]` is empty under a policy with `max_records=2`
- **THEN** `records_selected_for_render["projects"]` contains at most 2 prioritized records (or `[]` when policy disables unbacked backfill)
- **AND** all 6 baseline projects are never implicitly emitted

#### Scenario: Explicit empty selection remains authoritative
- **WHEN** `records_selected_for_render["projects"]` is `[]`
- **THEN** writer input, normalization, backfill, and `mycvs_v1` serialization emit no Projects section

### Requirement: Per-CV prose and bullet budgets constrain writer input and composition
The system SHALL allocate section bullet budgets across selected records during content planning and enforce effective caps across both top-level bullets (`bullets`, `achievements`, `highlights`) and nested `evidence`, prioritizing approved requirement-supporting claims. Prompt instructions SHALL NOT enforce rigid minimum bullet counts or blanket `overview` generation that conflict with section budgets or sparse records.

#### Scenario: Aggregate bullet budget bounds multi-record output
- **WHEN** 2 Experience records with 5 and 4 source bullets are selected under an Experience bullet budget of 5
- **THEN** writer input and merged canonical fallback allocate at most 5 bullets total across those records, prioritizing job-supporting claims

#### Scenario: Sparse record does not fail or trigger retry
- **WHEN** a selected record has valid identity and 1 grounded bullet with no `overview`
- **THEN** composition and validation accept the record without emitting a retry or mandatory-minimum failure

### Requirement: Selected Skills, Certifications, and Languages are authoritative
When `composition_plan` provides bounded `skills` (`max_items`, `display_mode`), `certifications` (`max_records`, `display_mode`), and `languages`, downstream canonical projection and `mycvs_v1` serialization SHALL honor those selections and display modes without re-flattening the entire candidate profile.

#### Scenario: Selected grouped skills are preserved without re-flattening
- **WHEN** the content plan selects 15 JD-relevant skills in `grouped` display mode from a 120-skill profile
- **THEN** `_canonical_profile_sections()` and `serialize_mycvs_v1()` emit only those selected grouped skills
- **AND** unselected skills from retained Experience or Project records are not re-injected via `flatten_skills()`

#### Scenario: Combined certifications display mode and max_records are respected
- **WHEN** `certifications` has `max_records=2` and `display_mode="combined_with_skills"`
- **THEN** at most 2 prioritized certifications are selected and rendered inside the combined `Skills` / `Certifications` presentation without a standalone `## Certificates` overflow dump

#### Scenario: Canonical languages render when present
- **WHEN** the candidate profile and resolved plan include `languages`
- **THEN** `mycvs_v1` renders those canonical languages and proficiency levels deterministically

### Requirement: Optional overview prose respects source and contract ownership
Composition SHALL accept provider-generated `overview` prose only when canonical source prose exists or the selected record is explicitly marked `overview_writable`; unauthorized extra `overview` text SHALL be omitted silently without triggering a retry.

#### Scenario: Unauthorized overview is omitted without retry
- **WHEN** a Project record has no canonical `overview` and no `overview_writable` marker, and the provider returns an invented `overview`
- **THEN** local composition omits the unauthorized `overview`, keeps grounded bullets and canonical metadata, and triggers zero extra provider calls

### Requirement: Deterministic presentation renders clarifiers, metadata, and formatting
Deterministic serialization SHALL render `functional_clarifier` without altering canonical `role`, preserve supported Education and Project metadata, and format display dates, degree prefixes, link labels, and skill names without mutating canonical audit values.

#### Scenario: Functional clarifier and formatting render cleanly
- **WHEN** a merged Experience record has canonical `role`, `functional_clarifier`, ISO `YYYY-MM` dates, and canonical `skills`
- **THEN** serialized Markdown displays the clarifier beside the role, human-readable dates (`Mon YYYY`), compact URL labels, and canonical skill display labels while audit/validation retains canonical values

### Requirement: Concise editorial prompt guidance without brittle runtime gates
The structured CV writer prompt template SHALL communicate concise tailoring principles (tailored CV rather than profile inventory; ~40–50 word identity-grounded Summary; action/scope/method/impact Experience bullets without repeating overview; problem/implementation/evidence/value Projects without invented outcomes) without adding secondary repair agents or hard lexical rejection gates.

#### Scenario: Prompt guides concise tailoring without failing valid sparse output
- **WHEN** `build_structured_generation_prompt()` renders `cv_generation_structured_write_v1.md` in composition mode
- **THEN** the prompt includes editorial tailoring guidance and omits conflicting `3-5 achievement bullets` / mandatory `overview` directives

### Requirement: Render diagnostics decouple page fit, rendering, and visibility
`render_cv_native_acceptance()` SHALL evaluate `page_fit_status` against configured `cv.validation.max_pages` independently of `record_visibility_status` and `prose_visibility_status`, derive expected headings/labels from the same presentation model used by serialization, and allow deterministic overflow trimming whenever a rendered PDF exceeds `max_pages`. `audit_metadata` SHALL distinguish `approved_evidence_ids` and `selected_record_ids` from raw incoming evidence IDs.

#### Scenario: Visibility warning does not mask measured overflow or block trim
- **WHEN** native rendering produces a 3-page PDF (`max_pages=1`) and reports a visibility mismatch
- **THEN** `renderer_status` stays `rendered`, `page_fit_status` reports `fail` with `page_count=3`, and overflow trimming remains eligible without triggering an LLM retry
