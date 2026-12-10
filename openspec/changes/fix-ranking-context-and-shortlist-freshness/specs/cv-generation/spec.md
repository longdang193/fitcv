# Spec Delta

## Purpose

Defines how eligible jobs enter CV Generation through the existing automatic and manual actions while preserving authoritative candidate evidence, ranking history, and generated artifacts.

## ADDED Requirements

### Requirement: Automatic CV Generation uses authoritative selected-job inputs
Automatic CV Generation SHALL require authoritative job identity, candidate facts, usable source context, and valid Ranking results. It SHALL NOT require optional diagnostic metadata or deprecated CV Analysis. Ranking-to-CV revision resolution SHALL prefer managed runtime revision metadata, then profile revision, then canonical profile checksum.

#### Scenario: Automatically selected job reaches generation
- **WHEN** a job is selected by the canonical Ranking order and has valid identity, candidate facts, source context, and Ranking result
- **THEN** the existing direct handoff proceeds to CV Generation without an optional-diagnostics prerequisite and preserves applicable Screening eligibility and factual-integrity constraints.

#### Scenario: Direct Generation succeeds when legacy handoff diagnostics omit a revision
- **WHEN** Ranking has valid selected jobs and a legacy handoff diagnostic omits its revision field
- **THEN** the handoff resolves the revision from authoritative runtime metadata or the canonical profile checksum.

#### Scenario: Incomplete diagnostics do not reclassify successful direct generation
- **WHEN** valid canonical inputs produce direct CV Generation outcomes but a legacy handoff diagnostic is incomplete
- **THEN** the successful generation outcomes are preserved and the run is not reclassified as a Ranking failure solely because of that diagnostic.

#### Scenario: Legacy resume metadata names deprecated CV Analysis
- **WHEN** a legacy checkpoint identifies CV Analysis as a resume boundary or metadata-dependent stage
- **THEN** resume invalidation targets the active CV Generation stage and returns only stages in the current five-stage pipeline.

### Requirement: Existing manual selection recovers suitable overlooked jobs
The existing manual-selection action SHALL allow explicit CV Generation for a suitable overlooked job with usable authoritative source context, whether or not a Ranking score or final Top N position exists. It SHALL use the persisted job fingerprint or canonical source URL as authoritative identity when an optional fingerprint projection is absent.

#### Scenario: Manually selected job has no Ranking score
- **WHEN** the user selects an eligible overlooked job with valid identity, candidate facts, and usable source context but no Ranking score
- **THEN** the existing action records the manual selection and proceeds without inventing a score, rank, admission result, or candidate evidence, and without rewriting original Ranking results.

#### Scenario: An unranked job has a source URL but no projected fingerprint
- **WHEN** a manually selected job has a persisted source URL and source record but its optional raw-fingerprint projection is absent
- **THEN** the existing action uses that source-backed identity and proceeds without fabricating a fingerprint or Ranking data.

#### Scenario: A legacy outside-cutoff handoff omits job qualifiers
- **WHEN** a manually selected outside-cutoff job has a legacy Ranking handoff item without `job_qualifiers`, but authoritative ranking export and source-backed job context remain available
- **THEN** the worker reconstructs the handoff from those records and source-derived qualifiers, preserving its valid score and rank; other malformed handoffs remain rejected, and no candidate evidence is fabricated.

#### Scenario: Managed profile revision is stored in runtime metadata
- **WHEN** an automatic or manual handoff receives a canonical profile whose authoritative revision exists only in managed runtime compatibility metadata
- **THEN** the handoff preserves that revision consistently across Ranking diagnostics and CV preparation instead of substituting a checksum that conflicts with the runtime profile.

### Requirement: Ranking prompt reduction preserves canonical CV evidence
Evidence omitted from a bounded Ranking prompt SHALL remain available to CV Generation when it remains valid in the canonical candidate record.

#### Scenario: Valid evidence was omitted from Ranking context
- **WHEN** valid candidate evidence is excluded from the model-visible Ranking request to meet its budget
- **THEN** that omission does not invalidate or remove the evidence available to downstream CV Generation.

### Requirement: CV artifacts retain canonical Markdown and independent PDF rendering
Successful direct and manual generation SHALL preserve canonical Markdown finalization and render PDF independently, without replacing historical Ranking results or deleting historical CV artifacts.

#### Scenario: PDF rendering fails after Markdown finalization
- **WHEN** canonical Markdown finalization succeeds but independent PDF rendering fails
- **THEN** the Markdown artifact remains available with the PDF failure reported separately, and existing Ranking and historical CV artifacts remain intact.

#### Scenario: Direct or manual generation succeeds
- **WHEN** an eligible job completes CV Generation through either existing action
- **THEN** the finalized canonical Markdown and its independently rendered PDF are associated with that generation while prior Ranking and CV history remains available.
