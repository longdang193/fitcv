# Spec Delta

## Purpose

Defines holistic AI ranking that uses a bounded request containing usable role context and truthful, source-grounded candidate facts.

## ADDED Requirements

### Requirement: Ranking request preserves a mandatory semantic floor
Every submitted Ranking request SHALL retain job identity and source/JD reference, usable source-backed role context with available requirements and qualifiers, candidate profile identity/revision, and a concise representation of available relevant candidate facts that preserves source type and material qualifiers. Project objectives, methods, and outcomes SHALL be retained when present and relevant.

#### Scenario: Optional evidence is removed before mandatory context
- **WHEN** a request exceeds the configured budget because retrieved evidence or optional diagnostics were added
- **THEN** the request builder removes redundant or lower-contribution optional content before compacting the mandatory role and candidate context.

#### Scenario: Zero-evidence fallback retains the semantic floor
- **WHEN** every optional evidence item is omitted to fit the request
- **THEN** the submitted request still contains the mandatory role, candidate, identity, source, and available relevant-fact context needed for holistic scoring.

#### Scenario: Mandatory semantic floor cannot fit
- **WHEN** the mandatory request content cannot fit within the existing request budget after optional evidence and diagnostics are removed
- **THEN** the job receives an explicit bounded-input unavailable outcome and is not submitted with a materially incomplete or misleading context.

### Requirement: Optional evidence cannot prevent a valid Ranking request
When the mandatory semantic floor fits within the configured request budget, the system SHALL be able to submit a Ranking request with zero optional evidence items rather than marking the job unscored solely because optional evidence does not fit.

#### Scenario: Zero optional evidence remains rankable
- **WHEN** all non-empty optional-evidence selections exceed the budget but mandatory context fits
- **THEN** the system submits with no optional evidence and records omitted evidence in diagnostics.

#### Scenario: Existing request budget remains authoritative
- **WHEN** evidence selection or compaction is expanded
- **THEN** the serialized Ranking request remains within the existing 12,000-character limit and follows deterministic truncation rules without adding a fixed evidence-item count.

### Requirement: Ranking preserves authoritative evidence state
Ranking evidence selection and serialization SHALL preserve support, verification, qualifier, and contradiction state separately from lexical or semantic relevance.

#### Scenario: Lexical relevance does not verify candidate capability
- **WHEN** job terms occur in an evidence item's text but its authoritative state is unverified or partial
- **THEN** the final serialized request may use the item as relevant context but does not relabel it as verified support.

#### Scenario: Contradiction and qualifier failure survive serialization
- **WHEN** a selected evidence item has an authoritative contradiction or failed qualifier
- **THEN** those facts remain visible in the final serialized request and the item is not presented as supported evidence.

#### Scenario: Final prompt retains mixed evidence meaning
- **WHEN** selected evidence includes verified support, partial support, relevant-unverified evidence, and contradictory evidence
- **THEN** the final rendered request preserves each item's distinct state and relevant source-backed qualifiers after compaction and truncation.

### Requirement: Ranking request reduction is deterministic and auditable
The system SHALL select complementary evidence for distinct job dimensions, reduce redundant retrieved evidence before substantive context, and record selected, compacted, and omitted content without changing canonical stored evidence.

#### Scenario: Complementary evidence fits within budget
- **WHEN** multiple evidence items support distinct job dimensions and fit after required context is preserved
- **THEN** the request may include those complementary items without a fixed item cap.

#### Scenario: Omission remains auditable
- **WHEN** the budget requires omission or compaction
- **THEN** diagnostics identify the selected and omitted evidence and any compacted optional content while canonical evidence remains intact.
