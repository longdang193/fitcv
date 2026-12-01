# Spec Delta

## Purpose

FitCV CV generation must produce policy-aware, canonical-safe, deterministic documents while keeping automatic LLM-runtime retries limited to provider-response failures.

## ADDED Requirements

### Requirement: Render selection respects section policy
The system SHALL distinguish tailorable sections from source-driven canonical sections using the existing section policy. Tailorable experience and project records SHALL be selected from verified support and existing policy signals. Source-driven education, certification, language, and other policy-required context SHALL remain governed by their existing canonical visibility rules. Claim budgets and record budgets SHALL remain separate.

#### Scenario: Dense tailorable profile is reduced
- **WHEN** a canonical profile contains more experience or project records than the active tailorable record policy allows
- **THEN** the content plan selects parent records that cover the highest-priority verified claims using existing evidence ordering and policy limits
- **AND** omitted records remain available for audit but do not appear in the tailored render

#### Scenario: Source-driven canonical context lacks direct job support
- **WHEN** education, certification, language, or other source-driven canonical data lacks direct verified job-requirement support
- **THEN** existing section policy determines whether it remains visible
- **AND** the new tailorable-record selection rule does not remove it by default

#### Scenario: Claim and record budgets differ
- **WHEN** verified claims have bullet limits but a section has no explicit record limit
- **THEN** the system uses the existing claim/bullet policy without treating it as a new record-count budget
- **AND** it does not introduce a second relevance-ranking algorithm

### Requirement: Explicit render selection is authoritative downstream
The system SHALL treat a present section key in `records_selected_for_render`, including an explicit empty list, as authoritative through normalization, local repair or backfill, validation, page-fit trimming, composition, and rendering. Legacy fallback to baseline records SHALL occur only when the selection contract is absent for that section.

#### Scenario: Explicit empty selection remains empty
- **WHEN** a content plan contains an explicit empty selection for a tailorable section
- **THEN** baseline records and provider-generated records are not reintroduced into that section
- **AND** downstream repair and page-fit paths preserve the empty selection

#### Scenario: Selection excludes a baseline record
- **WHEN** a baseline record is absent from an explicit section selection
- **THEN** no downstream stage renders or restores that record
- **AND** audit data may still retain the baseline record and omission reason

### Requirement: Canonical facts remain authoritative
The system SHALL preserve canonical identity, dates, links, institutions, employers, roles, source-backed membership, and section ownership during composition. Provider output SHALL modify only explicitly writer-owned fields for one matched selected canonical record.

#### Scenario: Provider sends contradictory canonical fields
- **WHEN** a provider response contains employer, role, date, URL, contact, or other canonical fields that differ from the selected record
- **THEN** the new provider contract excludes those fields
- **AND** a legacy adapter discards them without retrying an otherwise usable response
- **AND** the final document uses canonical values

#### Scenario: Provider rewrites permitted prose
- **WHEN** provider output contains a valid matched record identity and permitted prose fields
- **THEN** composition applies only those prose fields to that canonical record
- **AND** canonical fields and unselected records remain unchanged

#### Scenario: Record identity is missing or ambiguous
- **WHEN** provider output cannot be matched to exactly one selected canonical record using the identity precedence defined by the design
- **THEN** the generated item is rejected or quarantined
- **AND** it is not merged into an arbitrary record or used to trigger an automatic retry

#### Scenario: Permitted prose contains unsupported facts
- **WHEN** generated prose introduces an unsupported employment fact, duration, certification, metric, or responsibility
- **THEN** existing evidence-grounding and protected-fact validation rejects or diagnoses that prose
- **AND** the system does not add a separate fact-checking LLM call

### Requirement: Automatic LLM-runtime retries are isolated from local failures
The system SHALL classify provider transport, response decoding, and provider-contract validation separately from deterministic normalization, composition, template rendering, PDF rendering, and intentional higher-level repair/regeneration.

#### Scenario: Provider response is malformed
- **WHEN** the provider response cannot be decoded or fails provider-output validation
- **THEN** the existing bounded automatic LLM-runtime retry policy may retry the provider request

#### Scenario: Valid response reaches local failure
- **WHEN** a validated provider response reaches local normalization, composition, template rendering, or PDF rendering and that local stage fails
- **THEN** the system SHALL NOT issue another automatic LLM-runtime retry solely for that local failure
- **AND** it SHALL preserve the validated provider output before local processing
- **AND** it SHALL record a typed local diagnostic

#### Scenario: Genuine writing deficiency needs repair
- **WHEN** existing generation policy identifies missing or inadequate writing content rather than a deterministic local failure
- **THEN** the existing bounded targeted repair or regeneration policy may run
- **AND** this intentional higher-level action remains distinct from automatic parser retries

#### Scenario: One item fails in a multi-item generation
- **WHEN** local processing or provider handling fails for one independent CV item
- **THEN** successful sibling items remain valid and are not repeated or invalidated

### Requirement: Final presentation is deterministic and implementation-neutral
The system SHALL render final myCVs Markdown through one authoritative versioned deterministic presentation implementation and typed template-ready data. Provider prompts SHALL not be the source of exact Markdown layout, whitespace, headings, links, section order, or render-proof identity.

#### Scenario: Same structured document is rendered twice
- **WHEN** identical template-ready data and renderer configuration are rendered twice
- **THEN** visible Markdown is identical
- **AND** dynamic diagnostics remain outside visible-content comparison
- **AND** the render-proof checksum identifies the presentation resource actually used

#### Scenario: Optional canonical data is absent
- **WHEN** an optional profile field is absent
- **THEN** rendering omits that field according to existing template rules
- **AND** it does not fabricate a placeholder or require another provider request

#### Scenario: Installed package renders a CV
- **WHEN** FitCV is run outside the source checkout from its installed or frozen distribution
- **THEN** the effective presentation resource resolves successfully
- **AND** Markdown rendering succeeds without relying on development-only files

### Requirement: Local composition replay has bounded scope
The system SHALL support a local composition/render operation from compatible content-plan, selected-canonical-record, validated-provider-output, configuration, and lineage inputs without an LLM call. This requirement SHALL NOT introduce a new artifact database, public replay API, or control-plane stage-replay migration.

#### Scenario: Compatible inputs replay locally
- **WHEN** compatible content-plan and validated provider-output inputs are available
- **THEN** the system rebuilds the final structured document and Markdown locally
- **AND** the operation makes zero provider calls

#### Scenario: Inputs are missing or incompatible
- **WHEN** required replay inputs, schema versions, fingerprints, or lineage references are missing or incompatible
- **THEN** the operation returns a typed replay-unavailable outcome
- **AND** it does not implicitly regenerate content or call the provider

#### Scenario: Markdown-only correction
- **WHEN** only deterministic presentation logic changes
- **THEN** compatible validated provider output remains reusable
- **AND** no provider request is required

#### Scenario: PDF text extraction replaces a Unicode dash
- **WHEN** native PDF extraction emits U+FFFD for a Unicode dash in canonical visible text
- **THEN** render-proof visibility matching treats the extracted text as equivalent
- **AND** it does not require provider regeneration

### Requirement: Grounded Experience and Project prose survives projection
The system SHALL project supported nested evidence into canonical Experience and Project prose when top-level prose is absent or incomplete. It SHALL preserve explicit prose first, filter placeholders and malformed entries, stable-deduplicate normalized text, preserve ownership, and keep output bounded. Project overview SHALL come from explicit overview, summary, or description unless contract-marked. It SHALL NOT flatten arbitrary metadata or require universal bullet minima.

#### Scenario: Experience has only nested evidence
- **WHEN** a selected Experience record has identity fields and meaningful `evidence[*].text` but no usable top-level bullets
- **THEN** the canonical Experience record contains bounded evidence-derived bullets
- **AND** the bullets remain available to composition and rendering

#### Scenario: Project has nested evidence and explicit prose
- **WHEN** a selected Project record has explicit bullets or overview plus nested evidence
- **THEN** explicit prose remains first
- **AND** meaningful non-duplicate evidence supplements missing or incomplete bullets
- **AND** Project identity and URL remain canonical

#### Scenario: Evidence is malformed or placeholder-only
- **WHEN** nested evidence entries are malformed, empty, placeholder-only, or duplicate normalized text
- **THEN** those entries are ignored
- **AND** valid sparse records remain valid without fabricated prose or a rigid minimum-content failure

### Requirement: Writer input is resolved, compact, and schema-aligned
The system SHALL pass the actual resolved selected Experience and Project records to the writer through a compact bounded projection containing stable record identity and grounded prose. It SHALL NOT serialize the full profile, raw content plan, or an unbounded baseline `records_selected_for_render` payload. Live provider schema, prompt example/schema, normalization, and final composition SHALL agree on stable ID, `overview`, bullets, and Project URL fields.

#### Scenario: Selected records reach the writer
- **WHEN** content-plan selection resolves specific Experience and Project records
- **THEN** the writer prompt contains those resolved records and their bounded grounded context
- **AND** omitted baseline records are not exposed as implicit writer input

#### Scenario: Empty selection reaches the writer
- **WHEN** a tailorable Experience or Project selection is explicitly empty
- **THEN** the writer receives an empty section input
- **AND** provider output cannot repopulate that section during composition

### Requirement: Identity-safe prose merge preserves canonical ownership
The system SHALL carry stable record identity through provider output, normalization, and composition. It SHALL match by stable ID first, or by a unique immutable legacy key only when compatibility requires it. Missing or ambiguous matches SHALL be quarantined. Composition SHALL merge only writer-owned prose fields and SHALL never provider-overwrite canonical role, company, dates, project name, URL, location, IDs, membership, or evidence ownership.

#### Scenario: Provider returns metadata-only output
- **WHEN** provider output identifies a selected record but has empty, placeholder-only, or unusable overview/bullets
- **THEN** normalized prose falls back to meaningful grounded canonical prose
- **AND** canonical identity and links remain unchanged

#### Scenario: Duplicate legacy identity is ambiguous
- **WHEN** a provider item lacks stable ID and its compatibility key matches more than one selected record
- **THEN** the item is quarantined
- **AND** no canonical record receives its prose
- **AND** no automatic LLM retry is triggered solely by the ambiguity

### Requirement: Local recovery does not consume provider retry budget
The system SHALL perform deterministic prose normalization, placeholder filtering, canonical fallback, and visibility validation after validated provider output is captured. A locally recoverable omission SHALL NOT be raised as an automatic provider parse failure or trigger another LLM request. Genuine provider transport, decode, and contract failures remain eligible for the existing bounded retry policy.

#### Scenario: Grounded prose repairs a metadata-only response
- **WHEN** provider output is valid but omits prose for a record with meaningful canonical evidence
- **THEN** local composition restores grounded prose
- **AND** the generation completes without another provider call

#### Scenario: Sparse record has no grounded prose
- **WHEN** a canonical record has valid identity but no meaningful top-level prose or nested evidence
- **THEN** the record remains valid with no fabricated achievement
- **AND** no retry or mandatory bullet-count failure occurs

### Requirement: Render checks prove substantive section visibility
The system SHALL verify representative substantive Experience and Project prose in both rendered Markdown and native PDF extracted text. PDF checks SHALL tolerate line wrapping, ligatures, and known extraction substitutions while detecting missing section prose. Exact full-document Markdown-to-PDF text equality SHALL NOT be required.

#### Scenario: Markdown and PDF preserve recovered prose
- **WHEN** a production-path fixture uses nested Experience and Project evidence
- **THEN** Markdown contains representative evidence-derived prose in both sections
- **AND** extracted PDF text contains equivalent representative prose

#### Scenario: Render proof sees missing section prose
- **WHEN** a generated artifact retains Experience or Project identity but loses all representative prose
- **THEN** visibility validation reports content loss with a typed diagnostic
- **AND** it does not hide the defect behind a successful identity-only render
