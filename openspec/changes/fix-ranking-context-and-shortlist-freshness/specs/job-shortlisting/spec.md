# Spec Delta

## Purpose

Defines how requirement coverage freshness and bounded reassessment affect current shortlist admission while preserving high recall and truthful evidence states.

## ADDED Requirements

### Requirement: Rejected stale coverage cannot determine current admission
Derived requirement coverage SHALL influence current shortlist admission only when its fingerprints, completeness, and assessment status are valid for the current job requirements, candidate profile, and evidence projection. Rejected derived coverage SHALL remain available for historical inspection but SHALL NOT be reused as current coverage.

#### Scenario: Coverage fingerprint is rejected
- **WHEN** existing coverage fails freshness, completeness, or failure-derived validation
- **THEN** the shortlist decision is rebuilt from current authoritative job requirements and candidate evidence, and the rejected coverage does not determine the current admission tier or capacity position.

#### Scenario: Valid coverage is reused
- **WHEN** existing coverage passes current fingerprint and completeness validation
- **THEN** the system may reuse that coverage for the current shortlist decision without reassessing it.

### Requirement: Bounded reassessment requires an executable recovery path
Retry-eligible unresolved requirement assessments SHALL be reassessed only through an existing supported assessor and within the configured bounded attempt policy before final shortlist capacity is applied. When no executable reassessment path exists, the assessment SHALL remain `U`; structural lack of support SHALL NOT be converted into a confirmed negative or trigger repeated attempts.

#### Scenario: Retryable assessment has a supported assessor
- **WHEN** a requirement assessment is unresolved due to a retryable failure and the active shortlist path has a supported reassessment callback with remaining attempts
- **THEN** the system performs no more than the remaining bounded attempts and recalculates shortlist admission using the resulting evidence state before applying capacity.

#### Scenario: No supported reassessment path exists
- **WHEN** an assessment is unresolved but the active shortlist path has no supported reassessment callback, or the failure is structural
- **THEN** the requirement remains `U`, is reported as unresolved, and is not represented as candidate capability or reviewed no-support.
