# Spec Delta

## Purpose

Defines the shared, stage-independent retrieval of candidate evidence for requirement-aware Shortlisting and CV Generation, including configuration migration and historical compatibility.

## ADDED Requirements

### Requirement: Active callers use one shared evidence-retrieval contract
The system SHALL load matching, experience-evidence, and selection settings from `evidence_retrieval.semantic_alignment.*`, `evidence_retrieval.experience_evidence_mode`, and `evidence_retrieval.selection_policy` consistently for every active caller.

#### Scenario: Requirement-aware Shortlisting assesses a job
- **WHEN** a job enters requirement-aware Shortlisting
- **THEN** candidate evidence and assessments use the resolved shared retrieval settings
- **AND** those assessments remain inputs to shortlist admission

#### Scenario: CV Generation prepares evidence
- **WHEN** CV Generation prepares evidence for a ranked job
- **THEN** it uses the same resolved retrieval settings and semantics as Shortlisting

### Requirement: Semantic alignment settings control evidence matching
The system SHALL apply the configured semantic toggle, supported model, channel weights, and pool bound without losing saved values when semantic matching is disabled.

#### Scenario: Semantic matching is enabled and available
- **WHEN** retrieval evaluates evidence with semantic matching enabled and its embedding backend available
- **THEN** each supported channel combines lexical and semantic scores using its configured weights
- **AND** retrieval considers no more than the configured pool size per channel

#### Scenario: Semantic matching is disabled or unavailable
- **WHEN** semantic matching is disabled or the embedding backend cannot provide a score
- **THEN** retrieval continues with lexical matching and reports the applicable fallback diagnostic
- **AND** disabling the setting does not clear its saved model or channel weights

### Requirement: Experience-evidence and selection policies retain their behavior
The system SHALL apply each supported experience-evidence mode and evidence-selection policy value through the shared contract to every applicable active caller.

#### Scenario: Experience-evidence mode is selected
- **WHEN** a supported experience-evidence mode is configured
- **THEN** each applicable caller applies that mode's existing evidence eligibility behavior

#### Scenario: Evidence-selection policy is configured
- **WHEN** a supported evidence-selection policy value is configured
- **THEN** each applicable caller applies its existing selection, quota, and trimming behavior

### Requirement: Legacy aliases preserve per-source configuration precedence
The system SHALL preserve established source precedence when mapping legacy retrieval aliases to canonical settings and SHALL distinguish explicit values from defaults.

#### Scenario: A legacy explicit value conflicts with a lower-priority canonical default
- **WHEN** an explicit legacy value and a canonical default provide different values for the same setting
- **THEN** the explicit legacy value remains effective under the established source precedence

#### Scenario: Canonical and legacy values conflict in one source
- **WHEN** canonical and legacy values for one setting are both explicitly present in the same source layer
- **THEN** the canonical value takes precedence for that setting without overriding higher-priority source layers

#### Scenario: Partial values include false or zero
- **WHEN** a source contains a partial settings object with an explicit `false` or `0` value
- **THEN** the explicit value is preserved during alias normalization and merge

#### Scenario: New run snapshots use canonical retrieval keys
- **WHEN** a new run captures its effective retrieval settings
- **THEN** migrated retrieval values are stored under `evidence_retrieval.*`
- **AND** the equivalent legacy aliases are omitted from the new snapshot
- **AND** unrelated `cv_analysis` diagnostics remain preserved

### Requirement: Historical runs retain captured retrieval semantics and safe reuse
The system SHALL resolve historical retrieval using the run's captured settings and preserve reuse only when compatibility with the historical artifact identity is established.

#### Scenario: A historical snapshot contains legacy retrieval settings
- **WHEN** an older run is inspected or resumed with legacy retrieval keys
- **THEN** its effective retrieval settings follow the snapshot's historical semantics rather than current defaults

#### Scenario: A pre-migration artifact is eligible for reuse
- **WHEN** a historical artifact has a pre-migration fingerprint and its effective inputs and retrieval settings match the current request
- **THEN** the existing reuse lookup can select that artifact without rewriting the historical snapshot

#### Scenario: Historical reuse identity cannot be proven
- **WHEN** the compatibility layer cannot establish that a historical artifact matches the current retrieval contract
- **THEN** the system recomputes the result instead of reusing an uncertain artifact

### Requirement: Settings identify the shared retrieval effect
Pipeline Settings SHALL expose active retrieval controls in a shared Evidence or Shortlisting area and describe their effects on Shortlisting assessment and CV evidence selection.

#### Scenario: A user views active retrieval controls
- **WHEN** a user opens Pipeline Settings
- **THEN** active retrieval controls are presented as shared evidence settings
- **AND** the embedding model is read-only when only one model is supported
