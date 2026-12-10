# Spec Delta

## Purpose

Defines how Ranking preserves relevant job and candidate context when the serialized request must be reduced to fit its existing budget.

## ADDED Requirements

### Requirement: Optional evidence is reduced before relevant role and candidate context
Ranking request reduction SHALL preserve genuine source-backed job requirements and attributable candidate facts within the existing 25,000-character limit. It SHALL reduce redundant and lower-contribution optional evidence before shortening relevant context.

#### Scenario: Redundant evidence competes with substantive context
- **WHEN** the request exceeds budget and contains redundant or lower-contribution retrieved evidence alongside relevant candidate or job context
- **THEN** the redundant or lower-contribution evidence is removed first, using existing complementary-selection priorities, while relevant projects, professional achievements, business value, and principal responsibilities remain available.

#### Scenario: Remaining optional content must be reduced
- **WHEN** the request still exceeds budget after redundant evidence is removed
- **THEN** remaining optional evidence and optional diagnostics are reduced before relevant substantive context, reaching the existing zero-optional-evidence fallback when necessary.

#### Scenario: Substantive context exceeds budget after optional content is exhausted
- **WHEN** genuine source-backed requirements and attributable candidate facts still exceed budget after optional evidence and diagnostics are exhausted
- **THEN** only nonessential context is compacted deterministically; the request is not submitted over budget, and the existing budget-failure handling reports when the essential floor cannot fit.

### Requirement: Ranking reuses its exact finalized request
After a Ranking request is finalized within budget, submission, applicable retries with unchanged inputs, fingerprinting, and visibility diagnostics SHALL reuse or derive from that exact serialized request.

#### Scenario: Final request is prepared for submission
- **WHEN** request fitting has selected the final model-visible context
- **THEN** the exact finalized serialization is reused for provider invocation and its fingerprint and diagnostics identify the same content and omissions.

#### Scenario: Inputs remain unchanged across an applicable retry
- **WHEN** a provider retry is eligible and the request inputs have not changed
- **THEN** the retry reuses the already finalized request without repeating equivalent serialization or changing its content.

### Requirement: Evidence preparation remains incremental and reuses local token estimates
Ranking SHALL retain incremental complementary-evidence selection and reuse locally available token estimates during request preparation without adding a persistent cache service.

#### Scenario: Evidence candidates are prepared for a bounded request
- **WHEN** Ranking selects complementary evidence for a request
- **THEN** preparation uses incremental selection and existing local token reuse, and does not exhaustively order or serialize evidence that cannot contribute to the finalized request when that work is materially avoidable.
