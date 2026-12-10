# Spec Delta

## Purpose

Defines requirement-aware shortlisting that preserves source-specific evidence meaning and gives suitable jobs a recall-safe opportunity under bounded admission.

## ADDED Requirements

### Requirement: Shortlist capacity preserves support and uncertainty tiers
Shortlist capacity SHALL be applied only after authoritative Screening exclusions and applicable bounded assessment attempts. Under capacity pressure, jobs with verified `S` or `P` core support SHALL precede unresolved `U` jobs, which SHALL precede reviewed no-support `E` jobs; Pareto diagnostics, `N/A`, and deterministic ordering SHALL be preserved within tiers.

#### Scenario: Positive support is not displaced across fronts
- **WHEN** an earlier Pareto front contains a job with no positive core support and a later front contains a job with verified `S` or `P` on an active core clause, and capacity cannot admit both
- **THEN** the later-front positive-support job is ordered ahead of the zero-positive-support job while both original Pareto diagnostics and `N/A` values remain visible.

#### Scenario: Unresolved and reviewed no-support remain distinct under capacity
- **WHEN** capacity is insufficient for all otherwise eligible jobs and one has unresolved core `U` while another has only reviewed no-support `E`
- **THEN** the `U` job remains ahead of the `E` job without representing `U` as candidate support or `E` as a confirmed contradiction.

#### Scenario: Hard Screening exclusions are not overridden
- **WHEN** a job was excluded by an existing authoritative Screening hard constraint but its evidence has positive `S` or `P`
- **THEN** support-tier ordering does not restore that job to the eligible shortlist pool.

#### Scenario: Admission remains deterministic
- **WHEN** identical eligible rows are supplied in different input orders
- **THEN** support tiers, Pareto diagnostics, admission order, and exclusion reasons are identical.

### Requirement: Evidence support state is not inferred from relevance
The system SHALL keep retrieval relevance separate from verified candidate support. `relevant_unverified` SHALL remain `U`; `P` SHALL require attributable evidence of partial fulfillment, a missing qualifier, or verified transferable support.

#### Scenario: Relevant but unverified evidence remains unknown
- **WHEN** an evidence item is lexically or semantically relevant but candidate capability or transferability is unverified
- **THEN** the occurrence remains `U` and does not receive positive-support shortlist priority.

#### Scenario: Verified partial or transferable evidence receives partial support
- **WHEN** attributable candidate evidence establishes some relevant capability but does not satisfy all source-backed requirements or qualifiers
- **THEN** the occurrence is `P` and may contribute positive but incomplete support.

### Requirement: Reviewed no-support requires explicit review provenance
The system SHALL treat absent review metadata as not reviewed and SHALL emit `E` only when an explicit completed assessment records no support.

#### Scenario: Missing reviewed flag remains unknown
- **WHEN** a coverage item reports `not_evidenced`, `unsupported`, or equivalent and has no explicit reviewed result
- **THEN** the occurrence remains `U` rather than becoming a confirmed `E` gap.

#### Scenario: Explicit reviewed no-support is completed
- **WHEN** the applicable assessor explicitly completes review of the occurrence and finds no support
- **THEN** the occurrence is `E`, assessment is complete, and it is not represented as a candidate-capability contradiction.

### Requirement: Unknown assessment retry eligibility is bounded and classified
The system SHALL keep `U` distinct from `E` and SHALL mark an occurrence retry-eligible only when a supported assessor or transient failure has an applicable attempt remaining under the existing bounded execution policy. Structurally unassessed or legacy-unreviewed evidence SHALL remain `U` without an automatic retry loop.

#### Scenario: Retryable assessment gets its bounded attempt
- **WHEN** a required assessment is unresolved because a supported assessor has not run or a transient retryable failure occurred and the existing attempt budget remains
- **THEN** the applicable bounded attempt runs before final capacity exclusion, and admission uses the resulting state.

#### Scenario: Resolved retry re-enters admission
- **WHEN** a bounded reassessment changes a core occurrence from `U` to `S` or `P`
- **THEN** the job is reconsidered under the same shortlist capacity and deterministic support/Pareto policy before exclusion is finalized.

#### Scenario: Exhausted or structurally unassessed evidence does not loop
- **WHEN** the existing attempt budget is exhausted, no supported assessor exists, or legacy review provenance is absent without a retryable failure
- **THEN** the occurrence remains `U`, its retry reason is exposed, and the system does not retry it automatically without limit.

### Requirement: Requirement identity and qualifiers constrain evidence matching
The system SHALL prefer authoritative occurrence identities when matching evidence and SHALL NOT use a generic skill reference to transfer evidence between distinct requirements with incompatible source-backed qualifiers.

#### Scenario: Qualified occurrences do not share evidence
- **WHEN** a job has separate requirements for academic Python project experience and professional Python experience, and evidence is linked only to the academic occurrence
- **THEN** that evidence does not satisfy or partially satisfy the professional occurrence unless separately assessed evidence supports its professional qualifier.

#### Scenario: Generic fallback respects conflicting identities
- **WHEN** evidence has a generic skill reference and the target occurrence has a distinct authoritative identity or incompatible qualifier
- **THEN** generic matching does not override the identity or qualifier conflict, and the occurrence is assessed independently.
