# Spec Delta

## Purpose

Defines the shared, stage-independent retrieval of candidate evidence for requirement-aware Shortlisting and CV Generation, including its settings ownership, compatibility behavior, and diagnostic presentation.

## ADDED Requirements

### Requirement: Shared evidence retrieval owns its settings
The system SHALL load evidence matching, evidence selection, and channel-pool settings from a shared evidence-retrieval configuration contract used by every active caller.

#### Scenario: Requirement-aware Shortlisting assesses a job
- **WHEN** a job enters requirement-aware Shortlisting
- **THEN** candidate evidence is retrieved using the shared evidence-retrieval settings
- **AND** the resulting assessments remain inputs to shortlist admission

#### Scenario: CV Generation prepares evidence
- **WHEN** CV Generation prepares evidence for a ranked job
- **THEN** it uses the same shared evidence-retrieval settings and semantics as Shortlisting

### Requirement: Semantic alignment controls lexical and semantic evidence matching
The system SHALL use the configured semantic-alignment toggle, supported model, per-channel lexical/semantic weights, and channel-pool size for shared candidate-evidence retrieval.

#### Scenario: Semantic alignment is enabled and available
- **WHEN** retrieval evaluates evidence with semantic alignment enabled and its embedding backend available
- **THEN** each supported channel combines lexical and semantic scores using its configured weights
- **AND** retrieval considers no more than the configured pool size per channel

#### Scenario: Semantic alignment is disabled or unavailable
- **WHEN** semantic alignment is disabled or its embedding backend cannot provide a score
- **THEN** retrieval continues with lexical matching and reports the applicable fallback diagnostic

### Requirement: Evidence retrieval settings identify their shared effect
Pipeline Settings SHALL expose active evidence-retrieval controls under a shared evidence or Shortlisting section and describe their effects on both shortlist requirement assessment and CV evidence selection.

#### Scenario: User views active retrieval controls
- **WHEN** a user opens Pipeline Settings
- **THEN** semantic alignment and its active matching controls are presented as shared evidence-retrieval settings
- **AND** the embedding model is shown as read-only when only one model is supported

### Requirement: Inactive ranking controls are not presented as effective ranking choices
Pipeline Settings SHALL omit editable Preference Fit Balance controls while preserving Factor Weights as read-only diagnostics clearly labeled as reserved or inactive under the active holistic-only baseline.

#### Scenario: User edits ranking settings
- **WHEN** a user opens or saves Pipeline Settings under the holistic-only baseline
- **THEN** Preference Fit Balance cannot be edited as a ranking control
- **AND** Factor Weights remain visible only as read-only diagnostic or reserved values

### Requirement: Legacy evidence settings remain readable during migration
The system SHALL accept supported historical evidence-retrieval settings from the retired `cv_analysis` namespace while treating the shared evidence-retrieval namespace as canonical for new settings and run snapshots.

#### Scenario: Historical settings contain only legacy keys
- **WHEN** a saved configuration or run snapshot contains supported evidence-retrieval values under `cv_analysis`
- **THEN** the system resolves those values to the shared retrieval contract without changing their effective behavior
- **AND** new settings writes and snapshots use the canonical shared namespace

### Requirement: Legacy shortlist modes are governed by the rollback window
The system SHALL retain `legacy_retrieval_v1` and `legacy_production_v1` as selectable compatibility modes only while their rollback window remains open; after closure, their removal and schema-default alignment with the promoted runtime configuration SHALL be handled as a separately approved change.

#### Scenario: Rollback window remains open
- **WHEN** the legacy shortlist rollback window is still supported
- **THEN** the legacy modes remain available with their existing behavior
- **AND** the active runtime defaults remain the promoted shortlist strategy and policy

#### Scenario: Rollback window is closed
- **WHEN** the rollback-window exit criteria are met and a removal change is approved
- **THEN** the legacy shortlist modes are removed
- **AND** settings schema defaults match the promoted runtime configuration

#### Scenario: Canonical and legacy values conflict
- **WHEN** both canonical and legacy values for the same retrieval setting are present
- **THEN** the canonical shared value takes precedence deterministically
- **AND** the legacy value does not silently overwrite it

#### Scenario: Retired settings remain in stored configuration
- **WHEN** a stored configuration contains already-retired CV Analysis settings during compatibility cleanup
- **THEN** those settings remain hidden from editable Pipeline Settings and do not select a deprecated execution stage
