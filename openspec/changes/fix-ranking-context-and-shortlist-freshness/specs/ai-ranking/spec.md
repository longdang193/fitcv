# Spec Delta

## Purpose

Defines how Ranking preserves relevant job and candidate context when the serialized request must be reduced to fit its existing budget.

## ADDED Requirements

### Requirement: Optional evidence is reduced before relevant role and candidate context
Ranking request reduction SHALL preserve relevant source-backed role requirements and responsibilities and relevant attributable candidate facts, including project objectives, methods, achievements, and business value, ahead of optional retrieved evidence. Substantive context MAY be compacted only after optional evidence and diagnostics have been reduced, and the final serialized request SHALL remain within the configured 25,000-character budget.

#### Scenario: Optional evidence competes with relevant candidate and role context
- **WHEN** a Ranking request exceeds its configured character budget while containing optional retrieved evidence and relevant candidate or role context
- **THEN** the request builder reduces optional evidence before removing or shortening relevant candidate facts, project context, requirements, or responsibilities.

#### Scenario: Context must be compacted after optional evidence is exhausted
- **WHEN** the mandatory semantic floor and remaining relevant role and candidate context still exceed the budget after optional evidence and diagnostics are removed
- **THEN** the request builder compacts nonessential context deterministically, retains the mandatory semantic floor, and records which context was compacted or omitted.

#### Scenario: Request content and diagnostics match the final serialization
- **WHEN** optional evidence or substantive context is reduced to fit the budget
- **THEN** the submitted prompt, request fingerprint, and visibility diagnostics describe the same finalized request and identify omitted or compacted content.
