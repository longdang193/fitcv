# Spec Delta

## Purpose

Define the end-to-end execution and user-facing contract for generating, reviewing, rendering, and downloading job-specific CVs from ranked candidates while preserving internal workflow recovery boundaries.

## ADDED Requirements

### Requirement: Ranked candidates flow into LangGraph CV generation
The pipeline SHALL pass final eligible ranked run-jobs, enriched job requirements, and attributable candidate evidence into CV evidence preparation and the configured LangGraph Researcher–Composer–independent Validator workflow without dropping available context. The production workflow SHALL become authoritative only after focused functional verification and representative end-to-end acceptance succeed.

#### Scenario: Complete ranking hands off to generation
- **WHEN** a run produces eligible ranked jobs
- **THEN** each eligible run-job receives its matching job context and candidate evidence in CV analysis and LangGraph generation
- **AND** the configured ranking order and output limit remain unchanged

#### Scenario: Optional evidence or fit metadata is missing
- **WHEN** evidence retrieval or fit metadata is incomplete but enough verified profile information remains to produce a truthful CV
- **THEN** the pipeline records the gap as diagnostic/advisory
- **AND** does not block generation solely because optional context is absent
- **AND** preserves mandatory factual-integrity gates

#### Scenario: LangGraph activation is not yet proven
- **WHEN** focused transition/recovery tests or the explicitly selected LangGraph end-to-end acceptance run has not passed
- **THEN** the system does not silently switch production traffic to an unverified workflow
- **AND** preserves the existing safe execution and recovery behavior

#### Scenario: Upstream pipeline preserves ranking semantics
- **WHEN** representative acceptance runs from Enrichment and Screening through CV generation
- **THEN** requirement-aware shortlisting and the existing holistic ranking path preserve their inputs, eligibility decisions, order, and configured output limit
- **AND** only a valid authoritative ranking handoff can admit a run-job to CV generation
- **AND** counts or stage-completion flags alone cannot authorize continuation

### Requirement: LangGraph rounds and terminal outcomes are deterministic
Each semantic round SHALL consist of one Composer draft, lightweight Markdown checks, and independent Validator review. Technical retries SHALL NOT consume semantic rounds. A valid PASS SHALL terminate revision immediately; unresolved terminal output SHALL remain distinct from accepted canonical output.

#### Scenario: Validator returns actionable material corrections
- **WHEN** validation identifies a material defect and rounds remain
- **THEN** the workflow sends specific actionable feedback to Composer
- **AND** feedback identifies the affected excerpt and available supporting information
- **AND** validates the revised draft before accepting or routing again

#### Scenario: Semantic round limit is applied
- **WHEN** a run uses configured `cv.workflow.max_rounds` or no override is set
- **THEN** it permits at most that many total Composer–Validator rounds (default 3)

#### Scenario: Technical retry occurs
- **WHEN** a provider or infrastructure operation is retried without a new Composer–Validator round
- **THEN** the retry does not increase the semantic round count
- **AND** remains represented in existing diagnostics and checkpoint contracts

#### Scenario: Validator accepts before budget exhaustion
- **WHEN** the Validator returns a valid PASS
- **THEN** the workflow stops semantic revision immediately
- **AND** publishes only the accepted draft through the canonical persistence boundary

#### Scenario: Maximum rounds expire with unresolved defects
- **WHEN** the final permitted round does not pass validation
- **THEN** the workflow preserves the latest completed Markdown, round/attempt identity, validation outcome, and sanitized feedback
- **AND** marks the output review-required rather than accepted
- **AND** does not replace a prior accepted downloadable version

#### Scenario: Workflow terminates after a completed unresolved draft
- **WHEN** a technical failure, cancellation, or checkpoint boundary ends a run after a Composer draft completed but before acceptance
- **THEN** the latest completed draft, round/attempt identity, validation outcome, and sanitized feedback remain recoverable
- **AND** the draft is not represented as an accepted canonical CV

### Requirement: Backend CV stages retain lifecycle and recovery identity
The system SHALL retain distinct CV Analysis and CV Generation backend stage identifiers, checkpoints, diagnostics, persisted outcomes, and resume capabilities even when the frontend combines their presentation.

#### Scenario: Analysis is running
- **WHEN** CV Analysis is running or CV Generation is queued after analysis
- **THEN** the visible CV Generation stage reports Running
- **AND** underlying stage identity remains available to APIs and diagnostics

#### Scenario: Historical run contains only analysis output
- **WHEN** a historical run has analysis data but no generated CV artifact
- **THEN** the combined view exposes its analysis status and diagnostics
- **AND** does not invent a generated CV or artifact capability

### Requirement: Frontend presents one CV Generation stage
The frontend SHALL display Enrichment, Screening, Shortlisting, Ranking, and CV Generation as its five pipeline stages. It SHALL project CV Analysis and CV Generation into one visible CV Generation stage consistently across navigation, cards, defaults, active indicators, progress, counts, and historical views.

#### Scenario: Current or historical run includes both internal stages
- **WHEN** either or both CV backend stages exist for a run
- **THEN** frontend presents one CV Generation stage
- **AND** preserves all per-stage diagnostics and recovery links supported by the existing interface

#### Scenario: Combined stage summarizes mixed job outcomes
- **WHEN** CV Analysis or CV Generation jobs have mixed outcomes
- **THEN** the visible stage reflects the authoritative aggregate status and full-population outcome counters defined by the combined-stage requirement
- **AND** each run-job contributes once and diagnostics remain available for jobs without generated artifacts

### Requirement: Combined CV stage aggregates and paginates run-jobs
The combined job list SHALL be the deduplicated union of run-jobs across both CV backend stages, merged before stable sorting, filtering, and pagination, with full-population counters independent of page or filters. Combined stage and bookmark listings SHALL surface partial-source failures, refresh cached projections on stage updates, and avoid silent truncation or unbounded fan-out.

#### Scenario: Aggregate status and counters use all run-jobs
- **WHEN** backend outcomes are projected to the visible CV Generation stage, including while a page or filter is active
- **THEN** the aggregate uses all distinct run-jobs represented by either backend stage, not only displayed rows
- **AND** counters are mutually exclusive: active/queued, accepted with PDF unavailable, accepted with verified PDF, review-required, failed, analysis-only, and skipped
- **AND** status precedence is exhaustive: all-skipped is Skipped; all-active/queued is Running; active/queued mixed with any terminal outcome is Partial; with no active jobs, all-failed is Failed, all-review-required is Review-required, any mixture of failed/review-required with another outcome is Partial, all remaining jobs accepted (with or without verified PDFs) is Completed, all-analysis-only is Completed, and every other mixture is Partial
- **AND** analysis-only jobs retain diagnostics and do not imply a generated CV

#### Scenario: Merged stage pagination is stable and deduplicated
- **WHEN** a run-job appears in both CV backend stages and results span multiple pages with filters or sorting applied
- **THEN** the visible result set contains that run-job once, with its backend stage identities preserved
- **AND** pagination, sorting, and filtering operate over the merged population with stable ordering
- **AND** pagination totals describe the filtered result set, while full-population totals and outcome counters remain unfiltered

#### Scenario: Partial CV stage retrieval fails
- **WHEN** combined CV stage job or bookmark retrieval fails for one underlying backend stage
- **THEN** the UI surfaces an error or explicit incomplete-results state
- **AND** does not silently drop records from the failing stage while presenting the population as complete

#### Scenario: Backend CV stage progress changes while viewing another tab
- **WHEN** backend CV Analysis or CV Generation state or counts change during polling or run actions
- **THEN** cached combined-stage counts and status refresh rather than projecting stale cached population data

#### Scenario: Combined CV listing spans many pages
- **WHEN** combined CV stage jobs or bookmarks exceed a single page, including populations beyond the former 200-page limit
- **THEN** retrieval uses the authoritative backend combined-stage query and pagination where available, avoids redundant per-stage drains, and bounds page-request concurrency
- **AND** full-population counters use authoritative complete-population data and never rely on truncated row retrieval
- **AND** if row retrieval is incomplete or fails, the UI discloses incomplete results and does not present partial counters as authoritative

### Requirement: CV row actions expose scoped artifact formats
CV Generation job rows SHALL keep Bookmark and expose PDF, MD, and ZIP downloads. They SHALL not expose Evidence, CV Review, View CV, or a generic Download CV action in those rows. Existing application-interest behavior SHALL remain unchanged.

#### Scenario: Latest Markdown and verified PDF are available
- **WHEN** a run-job has a latest CV version with valid Markdown and its identity-matched PDF passed required integrity/render verification
- **THEN** MD downloads that version's Markdown
- **AND** PDF downloads that same version's verified PDF

#### Scenario: Accepted Markdown publishes when PDF conversion fails
- **WHEN** a Validator-accepted Markdown version reaches the canonical persistence boundary but its PDF rendering or attachment fails
- **THEN** MD downloads that accepted version independently of PDF success
- **AND** PDF is disabled or reported unavailable for that same version
- **AND** the system does not substitute an older PDF

#### Scenario: Latest Markdown exists but PDF is unavailable
- **WHEN** the published Markdown is valid and PDF rendering/attachment was never successfully completed, or the expected persisted PDF fails integrity verification
- **THEN** MD remains available and PDF is unavailable without substituting an older PDF
- **AND** ZIP may contain Markdown only when no PDF was successfully generated/attached for that version
- **AND** ZIP fails explicitly if a PDF expected from the retained inventory exists but is missing or fails integrity verification

#### Scenario: Rendered PDF fails visibility proof
- **WHEN** the converter produces a PDF for accepted Markdown but render visibility verification rejects the PDF
- **THEN** the accepted Markdown remains downloadable
- **AND** the unverified PDF is not published and a direct PDF download returns HTTP 404 with `pdf_not_found`
- **AND** the system does not substitute a PDF from another version

#### Scenario: PDF proof is stale or mismatched
- **WHEN** the current persisted Markdown, PDF bytes, or renderer configuration differs from the existing PDF proof
- **THEN** the PDF capability is unavailable until the existing proof contract is satisfied for those exact artifacts
- **AND** the Markdown capability remains independent

#### Scenario: ZIP is requested for a run-job
- **WHEN** the user downloads ZIP for an authorized run-job
- **THEN** the archive contains retained generated Markdown and PDF artifacts belonging to that run-job's generation attempts and completed rounds, and no internal workflow snapshots
- **AND** excludes candidate source profiles, credentials, settings snapshots, raw prompts, and unrelated debug files
- **AND** historical drafts never retained are not expected and are not reconstructed
- **AND** versions or drafts for which PDF generation was never successfully completed remain exportable as Markdown-only
- **AND** an expected PDF that was previously generated/attached but is now missing or corrupt causes an explicit incomplete-archive error, never silent omission
- **AND** archive assembly resolves files strictly within the canonical run-job artifact root and rejects symlinked or redirected directory components

#### Scenario: Expected ZIP artifact is missing or corrupt
- **WHEN** an expected retained artifact is missing or fails its applicable integrity check
- **THEN** the ZIP request fails with an explicit artifact-integrity or incomplete-archive error
- **AND** the server does not return a successful archive that silently omits that artifact

#### Scenario: No artifact exists for a format
- **WHEN** a requested artifact format is unavailable
- **THEN** only that format is unavailable
- **AND** other available formats and Bookmark remain usable

### Requirement: Artifact downloads enforce identity and authorization
MD, PDF, and ZIP endpoints SHALL enforce existing run-job authorization and artifact integrity independently of frontend capability flags. ZIP archive collection SHALL enforce canonical run-job artifact-root containment and reject symlinked or redirected directory components. A newer pending, failed, or review-required attempt SHALL NOT replace the published downloadable version.

#### Scenario: Direct download request is unauthorized or stale
- **WHEN** a caller requests an artifact without valid run-job authorization or with mismatched/stale artifact identity
- **THEN** the server rejects the request using existing authorization and integrity boundaries
- **AND** an unverified PDF is never returned even if the UI advertises stale capability data

### Requirement: Completed Composer drafts remain archivable
Before a later Composer round or regeneration replaces a current draft, the system SHALL retain the completed prior Markdown output under its run-job and attempt identity with an expected round inventory and integrity metadata verifiable during archive creation. Intermediate drafts SHALL NOT trigger PDF rendering solely for archive completeness.

#### Scenario: Completed drafts remain available before publication
- **WHEN** Composer completes one or more rounds and the workflow is interrupted before canonical CV publication
- **THEN** every retained completed draft remains available in the scoped archive, including when exactly one draft exists
- **AND** ZIP availability is determined independently from MD/PDF published-version capabilities by the retained artifact inventory
- **AND** retained drafts preserve round inventory and checksum metadata so missing or modified expected drafts fail archive integrity checks

#### Scenario: Previous attempt artifacts were not retained
- **WHEN** a historical attempt has already overwritten an earlier draft
- **THEN** archive output includes only retained files
- **AND** does not claim to reconstruct missing drafts

### Requirement: CV settings reflect effective workflow configuration
The settings interface SHALL consolidate CV Analysis and CV Generation controls under CV Generation while preserving evidence-preparation settings. It SHALL identify the effective generation workflow and communicate which workflow-specific controls apply to it; a read-only indication is sufficient when selection is controlled elsewhere. The validated `cv.workflow.max_rounds` setting SHALL default to 3 total semantic rounds. New runs SHALL snapshot effective workflow selection and round limit.

#### Scenario: User changes maximum rounds
- **WHEN** the user saves a valid maximum-round value
- **THEN** subsequent runs use and snapshot that value
- **AND** already-running workflows retain their original snapshot

#### Scenario: Resume uses compatible run snapshot
- **WHEN** a workflow resumes after settings or production defaults change
- **THEN** it uses the compatible workflow and round-limit snapshot for that run
- **AND** rejects incompatible checkpoints through existing recovery rules instead of silently switching execution paths

#### Scenario: Settings show ranking or shortlisting controls
- **WHEN** a setting does not affect the active scoring/admission method
- **THEN** the UI labels it advanced/inactive or omits it from ordinary controls
- **AND** does not imply it changes final scores or shortlist outcomes

### Requirement: End-to-end activation and artifact behavior are verified
Configured LangGraph routing SHALL be testable without changing the production default. Change the production default only after required focused and end-to-end acceptance evidence passes; verify rollback and compatible resume before declaring activation complete.

#### Scenario: PDF conversion or attachment never succeeds
- **WHEN** accepted Markdown persists but PDF conversion or attachment never successfully creates a persisted PDF
- **THEN** the failure is recorded against the PDF lifecycle outcome and valid Markdown remains available
- **AND** ZIP includes the Markdown without treating the never-created PDF as missing expected content
- **AND** the run does not report verified PDF success

#### Scenario: Previously persisted PDF later fails archive integrity
- **WHEN** the retained inventory expects a PDF that was generated or attached but the file is missing or corrupt at ZIP time
- **THEN** ZIP fails with an explicit integrity or incomplete-archive error rather than silently omitting the PDF

#### Scenario: Production activation is gated by acceptance
- **WHEN** focused tests pass but end-to-end acceptance, PDF proof, download, recovery, or rollback evidence is missing or fails
- **THEN** configured LangGraph execution remains explicitly selectable for acceptance
- **AND** the production default remains unchanged

#### Scenario: Historical run lacks current workflow or PDF proof metadata
- **WHEN** a historical record predates workflow snapshots or current renderer proof
- **THEN** the record and valid historical Markdown remain readable
- **AND** the system does not invent current workflow provenance or verified PDF capability
- **AND** rollback does not reinterpret existing checkpoints or artifact identities

#### Scenario: Direct downloads enforce format and version identity
- **WHEN** an authorized caller directly requests MD, PDF, or ZIP for a run-job
- **THEN** MD and PDF resolve only to the published version identity and ZIP resolves only to artifacts scoped to that run-job
- **AND** unauthorized requests or mismatched/stale artifact identities are rejected by the backend
- **AND** PDF is never returned without matching integrity/render proof

#### Scenario: Acceptance covers upstream and artifact lifecycle
- **WHEN** the production-default change is proposed
- **THEN** evidence covers Enrichment, Screening, requirement-aware shortlisting, holistic ranking, valid handoff, LangGraph validation, canonical Markdown, exact PDF proof/persistence, per-format downloads, settings propagation, historical compatibility, per-job isolation, and archive scope
- **AND** rollback and compatible resume have passed
