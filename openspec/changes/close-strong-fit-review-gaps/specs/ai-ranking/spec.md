# Spec Delta

## Purpose

Defines holistic AI ranking that uses the existing bounded request to compare job requirements with complementary, source-grounded candidate evidence and context.

## ADDED Requirements

### Requirement: Ranking budget preserves substantive context
When the ranking request exceeds its configured character budget, the system SHALL reduce redundant or lower-contribution evidence before discarding substantive job requirements or concise candidate project and professional context. Evidence selection SHALL favor complementary support across distinct job dimensions, and SHALL NOT impose a fixed evidence-item count.

#### Scenario: Repeated evidence does not displace job context
- **WHEN** many candidate evidence fragments repeat support for the same technology while the request exceeds budget
- **THEN** the request builder reduces redundant evidence before removing substantive responsibilities, requirements, project summaries, or relevant professional context.

#### Scenario: Complementary evidence fits within budget
- **WHEN** multiple evidence items support distinct job dimensions and fit within the request budget with required job and candidate context
- **THEN** the selected request may include those complementary items without applying a fixed item cap.

#### Scenario: Omission remains auditable
- **WHEN** the request budget requires omitting candidate evidence or truncating optional context
- **THEN** diagnostics identify what was selected, truncated, or omitted, while the persisted canonical evidence remains intact.

#### Scenario: Existing request budget remains authoritative
- **WHEN** complementary evidence selection is expanded
- **THEN** the serialized ranking request remains within the existing configured character budget and uses the existing deterministic truncation contract.

### Requirement: Ranking preserves authoritative evidence state
Ranking evidence selection SHALL preserve each candidate evidence item's authoritative support, verification, qualifier, and contradiction state separately from lexical or semantic relevance used to retrieve or select it.

#### Scenario: Lexical relevance does not verify candidate capability
- **WHEN** job terms appear in an evidence item's text but the item's authoritative state is unverified or partial
- **THEN** ranking may use the item as relevant context but does not relabel its support as verified.

#### Scenario: Contradictory evidence remains visible as contradictory
- **WHEN** lexical job-term matching selects an evidence item that has an authoritative contradiction or failed qualifier
- **THEN** the ranking input preserves that state and does not present the item as supported evidence.

### Requirement: Optional evidence cannot prevent a valid ranking request
When required job and candidate facts fit within the configured request budget, the system SHALL be able to submit a ranking request with zero optional evidence items rather than marking the job unscored solely because optional evidence does not fit.

#### Scenario: Zero-evidence fallback fits mandatory context
- **WHEN** every non-empty evidence selection exceeds the request budget but mandatory job and candidate context fits
- **THEN** the system submits the request with no optional evidence and records the omitted evidence in diagnostics.

#### Scenario: Mandatory context itself exceeds budget
- **WHEN** the required identity, source, or candidate facts cannot fit even after all optional evidence is removed
- **THEN** the system records an explicit bounded-input status and does not submit a malformed request.
