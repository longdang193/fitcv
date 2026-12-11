# Spec Delta

## Purpose

Defines how requirement coverage freshness and bounded reassessment affect current shortlist admission while preserving high recall and truthful evidence states.

## ADDED Requirements

### Requirement: Rejected stale coverage cannot determine current admission
Derived requirement coverage SHALL influence current shortlist admission only when its fingerprints, completeness, and assessment status are valid for the current job requirements, candidate profile, and evidence projection. Rejected coverage SHALL remain available for historical inspection but SHALL NOT be reused as current coverage.

#### Scenario: Coverage fingerprint, completeness, or assessment status is rejected
- **WHEN** stored coverage fails freshness, completeness, or failure-derived validation
- **THEN** the current decision is rebuilt from authoritative job requirements and candidate evidence, and none of the rejected coverage fields can affect the admission tier or capacity position.

#### Scenario: Valid coverage is reused
- **WHEN** existing coverage passes current fingerprint and completeness validation
- **THEN** the system may reuse that coverage for the current shortlist decision without reassessing it.

### Requirement: Bounded reassessment requires an executable recovery path
Retry-eligible unresolved requirement assessments SHALL be reassessed only through an existing supported assessor and within the configured bounded attempt policy before final shortlist capacity is applied. Without that path, the assessment SHALL remain `U`.

#### Scenario: Retryable assessment has a supported assessor
- **WHEN** a requirement assessment is unresolved due to a retryable failure and the active shortlist path has a supported reassessment callback with remaining attempts
- **THEN** the system performs no more than the remaining bounded attempts and recalculates shortlist admission using the resulting evidence state before applying capacity.

#### Scenario: No supported reassessment path exists
- **WHEN** an assessment is unresolved but the active shortlist path has no supported callback, or the failure is structural
- **THEN** the requirement remains `U`, is reported as unresolved, and is not represented as candidate capability or reviewed no-support.

### Requirement: Coverage states distinguish support from relevance and assessment status
Shortlisting SHALL preserve `S` for full source-backed support, `P` for meaningful partial or transferable support, `U` for unresolved or unassessed evidence, and `E` only for an explicitly reviewed requirement with no candidate support.

#### Scenario: Evidence is relevant but unverified or not assessed
- **WHEN** evidence is relevant to a requirement but does not establish candidate support, or assessment data is missing
- **THEN** the requirement remains `U` rather than being promoted to `P` or treated as reviewed `E`.

#### Scenario: Evidence establishes partial or full support
- **WHEN** authoritative candidate evidence establishes some but not all of a requirement, or establishes the whole requirement
- **THEN** the state is respectively `P` or `S`, and partial support is not represented as complete fulfillment.

#### Scenario: A reviewed requirement has no supporting evidence
- **WHEN** an assessment explicitly confirms that a requirement was reviewed and no candidate support was found
- **THEN** the state may be `E`; absent or incomplete review metadata alone does not establish `E`.

### Requirement: Positive support and responsibility evidence inform recall-oriented admission
Shortlisting SHALL preserve the global `S/P → U → E` admission order and compare jobs within the positive tier using meaningful full, partial, transferable, and relevant responsibility support without treating these forms as equivalent.

#### Scenario: Positive jobs compete at the capacity boundary
- **WHEN** shortlist capacity separates jobs with differing combinations of full, partial or transferable support and supported responsibility evidence
- **THEN** meaningful partial or transferable support and responsibility fit can influence positive-tier admission while `P` remains distinct from `S`, and no configurable weighting matrix is required.

#### Scenario: Responsibility evidence is relevant but does not prove a requirement
- **WHEN** candidate evidence supports responsibility fit but does not substantiate a stated mandatory requirement
- **THEN** it may inform positive-tier fit comparison without fabricating requirement fulfillment or changing that requirement's support state.

#### Scenario: Positive, unresolved, and reviewed-negative jobs compete
- **WHEN** shortlist capacity includes jobs in positive, unresolved, and reviewed-no-support states
- **THEN** jobs with `S` or `P` support are considered first, followed by `U`, then explicit reviewed `E`.

### Requirement: Student-role seniority inference does not override explicit role level
Uncertain seniority inference from professional experience SHALL NOT hard-reject a job explicitly identified as student or entry level when confirmed eligibility requirements are satisfied.

#### Scenario: Experienced candidate matches an explicit student role
- **WHEN** a job explicitly identifies itself as a working-student or entry-level role and candidate experience alone suggests a higher seniority
- **THEN** that inference does not create a hard exclusion; confirmed eligibility requirements remain enforced.
