# Spec Delta

## Purpose

Defines requirement-aware shortlisting that preserves source-specific evidence meaning and gives attributable partial or supported core evidence a recall-safe opportunity under bounded admission.

## ADDED Requirements

### Requirement: Positive core support survives capacity ordering
When shortlist capacity is exceeded, the system SHALL distinguish jobs with positive support on active required or duties clauses from jobs with no positive core support, without assigning an unmeasured numeric weight to partial support. Pareto and deterministic ordering SHALL remain reproducible within each support tier.

#### Scenario: Positive support is not displaced across fronts
- **WHEN** an earlier Pareto front contains a job with no positive core support and a later front contains a job with `S` or `P` on an active core clause, and capacity cannot admit both
- **THEN** the later-front positive-support job is ordered ahead of the zero-positive-support job for admission, while preserving both jobs' Pareto-front diagnostics and `N/A` values.

#### Scenario: Partial support remains distinct without numeric weighting
- **WHEN** an active core clause is `P` for one job and `E` or `U` for another
- **THEN** `P` is treated as positive but incomplete support, `E` remains completed no-support, `U` remains unknown, and the selector does not invent a numeric partial-support weight.

#### Scenario: Capacity ordering is deterministic
- **WHEN** the same candidate rows are supplied in different input orders
- **THEN** support tiers, Pareto diagnostics, admission order, and exclusion reasons are identical.

### Requirement: Evidence identity and qualifiers constrain occurrence matching
The system SHALL prefer authoritative occurrence identities when matching evidence and SHALL NOT use a generic skill reference to transfer evidence between distinct requirements with incompatible source-backed qualifiers.

#### Scenario: Qualified occurrences do not share evidence
- **WHEN** a job has separate requirements for academic Python project experience and professional Python experience, and evidence is linked only to the academic occurrence
- **THEN** that evidence does not satisfy or partially satisfy the professional occurrence unless separately assessed evidence supports its professional qualifier.

#### Scenario: Generic fallback respects conflicting identities
- **WHEN** evidence has a generic skill reference and the target occurrence has a distinct authoritative identity or incompatible qualifier
- **THEN** generic matching does not override the identity or qualifier conflict, and the occurrence is assessed independently.

### Requirement: Assessment completion follows resolved evidence state
The system SHALL report `E` only when the occurrence was assessed with explicit review provenance and no supporting evidence was found. Assessment completeness and retry eligibility SHALL reflect unresolved occurrence state and assessment failure, including when a matching evidence record exists.

#### Scenario: Unreviewed no-support remains unknown
- **WHEN** a matching evidence record has no explicit completed-review provenance and indicates no support
- **THEN** the occurrence remains `U`, is not reported as completed assessment, and remains eligible for the applicable assessment retry.

#### Scenario: Matched unknown remains unresolved
- **WHEN** a matching evidence record has state `U` or a pending/unresolved assessment result
- **THEN** the occurrence remains `U`, `assessment_complete` is false, and retry eligibility follows the unresolved failure state.

#### Scenario: Reviewed no-support is completed
- **WHEN** the applicable assessor completes review of the occurrence and finds no support
- **THEN** the occurrence is `E`, assessment is complete, and it is not represented as a candidate-capability contradiction.

### Requirement: Evidence support state is not inferred from relevance
The system SHALL keep retrieval relevance separate from verified candidate support. `relevant_unverified` SHALL remain `U`; `P` SHALL require attributable evidence of partial fulfillment, a missing qualifier, or verified transferable support.

#### Scenario: Relevant but unverified evidence remains unknown
- **WHEN** an evidence item is lexically or semantically relevant but its candidate capability or transferability is unverified
- **THEN** the occurrence remains `U` and does not receive positive-support shortlist priority.

#### Scenario: Verified partial or transferable evidence receives partial support
- **WHEN** attributable candidate evidence establishes some relevant capability but does not satisfy all source-backed requirements or qualifiers
- **THEN** the occurrence is `P` and may contribute positive but incomplete support.

### Requirement: Missing review metadata is not reviewed evidence
The system SHALL treat absent review metadata as not reviewed and SHALL emit `E` only when an explicit completed assessment records no support.

#### Scenario: Missing reviewed flag remains unknown
- **WHEN** a coverage item reports `not_evidenced`, `unsupported`, or equivalent and has no explicit reviewed result
- **THEN** the occurrence remains `U` rather than becoming a confirmed `E` gap.
