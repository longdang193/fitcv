# Spec Delta

## Purpose

Define the end-to-end execution and user-facing contract for generating, reviewing, rendering, and downloading job-specific CVs from ranked candidates while preserving internal workflow recovery boundaries.

## ADDED Requirements

### Requirement: Ranked candidates flow into LangGraph CV generation
The pipeline SHALL pass final eligible ranked run-jobs, enriched job requirements, and attributable candidate evidence into CV evidence preparation and the configured LangGraph Researcher–Composer–independent Validator workflow without dropping available context. The production workflow SHALL become authoritative only after focused functional verification succeeds.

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
- **WHEN** required focused or end-to-end functional verification has not passed
- **THEN** the system does not silently switch production traffic to an unverified workflow
- **AND** preserves the existing safe execution and recovery behavior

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
The frontend SHALL display Enrichment, Screening, Shortlisting, Ranking, and CV Generation as its five pipeline stages. It SHALL project CV Analysis and CV Generation into one visible CV Generation stage consistently across stage navigation, cards, default stage selection, active indicators, progress, counts, and historical run views.

#### Scenario: Current or historical run includes both internal stages
- **WHEN** either or both CV backend stages exist for a run
- **THEN** frontend presents one CV Generation stage
- **AND** preserves all per-stage diagnostics and recovery links supported by the existing interface

#### Scenario: Combined stage summarizes mixed job outcomes
- **WHEN** some run-jobs succeed and others require review, fail, or stop before artifact generation
- **THEN** the visible stage reflects the authoritative aggregate outcome
- **AND** counts each run-job once
- **AND** retains diagnostics for jobs that did not generate artifacts

### Requirement: CV row actions expose scoped artifact formats
CV Generation job rows SHALL keep Bookmark and expose PDF, MD, and ZIP downloads. They SHALL not expose Evidence, CV Review, View CV, or a generic Download CV action in those rows. Existing application-interest behavior SHALL remain unchanged.

#### Scenario: Latest Markdown and verified PDF are available
- **WHEN** a run-job has a latest CV version with valid Markdown and its identity-matched PDF passed required integrity/render verification
- **THEN** MD downloads that version's Markdown
- **AND** PDF downloads that same version's verified PDF

#### Scenario: Latest Markdown exists but PDF is unavailable
- **WHEN** Markdown is valid but PDF rendering failed, is missing, or failed integrity verification
- **THEN** MD remains available
- **AND** PDF is disabled or reported unavailable
- **AND** the system does not substitute an older PDF

#### Scenario: ZIP is requested for a run-job
- **WHEN** the user downloads ZIP for an authorized run-job
- **THEN** the archive contains only retained generated Markdown and PDF artifacts belonging to that run-job's generation attempts and completed rounds
- **AND** excludes candidate source profiles, credentials, settings snapshots, raw prompts, and unrelated debug files
- **AND** includes only artifacts that actually exist and pass applicable integrity checks

#### Scenario: No artifact exists for a format
- **WHEN** a requested artifact format is unavailable
- **THEN** only that format is unavailable
- **AND** other available formats and Bookmark remain usable

### Requirement: Completed Composer drafts remain archivable
Before a later Composer round or regeneration replaces a current draft, the system SHALL retain the completed prior Markdown output under its run-job and attempt identity. Intermediate drafts SHALL NOT trigger PDF rendering solely for archive completeness.

#### Scenario: Multiple validation rounds produce drafts
- **WHEN** Composer completes more than one round for a run-job
- **THEN** each completed round's Markdown remains available in the scoped archive
- **AND** canonical latest Markdown continues to resolve through existing consumers

#### Scenario: Previous attempt artifacts were not retained
- **WHEN** a historical attempt has already overwritten an earlier draft
- **THEN** archive output includes only retained files
- **AND** does not claim to reconstruct missing drafts

### Requirement: CV settings reflect effective workflow configuration
The settings interface SHALL consolidate CV Analysis and CV Generation controls under CV Generation while preserving backend settings required for evidence preparation. The maximum Composer–Validator round budget SHALL use `cv.workflow.max_rounds`, default to 3, and be validated/persisted through the existing settings mechanism. The effective value SHALL be captured in each run configuration snapshot.

#### Scenario: User changes maximum rounds
- **WHEN** the user saves a valid maximum-round value
- **THEN** subsequent runs use and snapshot that value
- **AND** already-running workflows retain their original snapshot

#### Scenario: Settings show ranking or shortlisting controls
- **WHEN** a setting does not affect the active scoring/admission method
- **THEN** the UI labels it advanced/inactive or omits it from ordinary controls
- **AND** does not imply it changes final scores or shortlist outcomes

### Requirement: End-to-end activation and artifact behavior are verified
The production workflow SHALL be activated only after tests and a representative real-input run verify stage transitions, context handoff, CV validation, canonical Markdown, PDF proof and persistence, per-format downloads, settings propagation, historical compatibility, per-job failure isolation, and archive scope.

#### Scenario: PDF conversion fails
- **WHEN** Markdown generation succeeds but PDF conversion or canonical PDF attachment fails
- **THEN** the failure is recorded against the PDF lifecycle outcome
- **AND** valid Markdown remains available
- **AND** ZIP includes only valid retained artifacts
- **AND** the run does not report verified PDF success
