# Spec Delta

## Purpose

FitCV CV generation must produce evidence-bounded, canonical-safe, deterministic documents while keeping provider retries limited to provider failures.

## ADDED Requirements

### Requirement: Content plans select bounded relevant records
The system SHALL populate `records_selected_for_render` with a deterministic subset of canonical records chosen from existing evidence relevance signals and section policy limits. Canonical records not selected SHALL remain available for audit but SHALL NOT be rendered by composition.

#### Scenario: Dense profile is reduced to relevant records
- **WHEN** a canonical profile contains more records than the active section budgets
- **THEN** the content plan selects only records with highest verified job relevance until section budgets are met
- **AND** omitted records remain in baseline or audit data but do not appear in the rendered document

#### Scenario: No verified support exists
- **WHEN** a record has no verified support for the target job and no policy requires it as identity data
- **THEN** the record is omitted from job-tailored render selection
- **AND** the omission is represented in plan diagnostics or audit data

### Requirement: Canonical facts remain authoritative
The system SHALL preserve canonical identity, dates, links, institutions, employers, roles, and source-backed record membership during composition. Provider output SHALL modify only explicitly writer-owned fields for a matched canonical record.

#### Scenario: Provider changes an employer or date
- **WHEN** provider output contains a non-empty employer, role, date, URL, or other canonical identity value that differs from the selected record
- **THEN** composition ignores that provider value
- **AND** the final document uses the canonical value

#### Scenario: Provider rewrites permitted prose
- **WHEN** provider output contains a valid stable record ID and permitted prose fields
- **THEN** composition applies only those permitted prose fields to that canonical record
- **AND** canonical fields and unselected records remain unchanged

#### Scenario: Record identity is ambiguous
- **WHEN** provider output cannot be matched to exactly one selected canonical record
- **THEN** composition rejects or quarantines that generated item
- **AND** it does not merge the item into an arbitrary record

### Requirement: Local failures do not trigger provider retries
The system SHALL classify provider response decoding and provider-contract validation separately from deterministic normalization, composition, template rendering, and PDF rendering.

#### Scenario: Provider response is malformed
- **WHEN** the provider response cannot be decoded or fails provider-output validation
- **THEN** the existing bounded provider retry policy may retry the provider request

#### Scenario: Local composition or rendering fails
- **WHEN** a valid provider response reaches local normalization, composition, template rendering, or PDF rendering and that local stage fails
- **THEN** the system SHALL NOT issue another provider request solely for that local failure
- **AND** it SHALL preserve the valid structured response and record a typed local diagnostic

#### Scenario: One item fails in a multi-item generation
- **WHEN** local or provider processing fails for one independent CV item
- **THEN** successful sibling items remain valid and are not repeated or invalidated

### Requirement: Final Markdown uses deterministic presentation
The system SHALL render final myCVs Markdown from one versioned Jinja2 presentation template and typed template-ready data. Provider prompts SHALL not be the source of exact Markdown layout, whitespace, headings, links, or section order.

#### Scenario: Same structured document is rendered twice
- **WHEN** identical template-ready data and renderer configuration are rendered twice
- **THEN** visible Markdown is identical
- **AND** dynamic diagnostics are excluded from visible-content comparison

#### Scenario: Optional canonical data is absent
- **WHEN** an optional profile field is absent
- **THEN** rendering omits that field according to template rules
- **AND** it does not fabricate a placeholder or require another provider request

### Requirement: Saved generation stages support local replay
The system SHALL allow composition and rendering to replay saved predecessor artifacts without another LLM call.

#### Scenario: Replay saved provider output
- **WHEN** saved content plan and provider response artifacts are available
- **THEN** the system can rebuild the final structured document and Markdown locally
- **AND** the replay writes outputs under a new run identity without mutating the source run

#### Scenario: Markdown-only correction
- **WHEN** only the presentation template or deterministic serializer changes
- **THEN** the structured provider response remains reusable for rerendering
- **AND** no provider request is required
