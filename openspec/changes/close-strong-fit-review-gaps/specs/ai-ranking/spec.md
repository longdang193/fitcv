# Spec Delta

## Purpose

Defines holistic AI ranking that uses a bounded request containing usable role context and truthful, source-grounded candidate facts.

## ADDED Requirements

### Requirement: Ranking request preserves a mandatory semantic floor
Every submitted Ranking request SHALL retain job identity and source/JD reference, usable source-backed role context with available requirements and qualifiers, candidate profile identity/revision, and concise relevant candidate facts with source type and material qualifiers. Relevant project objectives, methods, and outcomes SHALL be retained when available.

#### Scenario: Optional evidence is removed before mandatory context
- **WHEN** a request exceeds the configured budget because retrieved evidence or optional diagnostics were added
- **THEN** the request builder removes redundant or lower-contribution optional content before compacting the mandatory role and candidate context.

#### Scenario: Zero-evidence fallback retains the semantic floor
- **WHEN** every optional evidence item is omitted to fit the request
- **THEN** the submitted request still contains the mandatory role, candidate, identity, source, and available relevant-fact context needed for holistic scoring.

#### Scenario: Mandatory semantic floor cannot fit
- **WHEN** the mandatory request content cannot fit within the configured 25,000-character request budget after optional evidence and diagnostics are removed
- **THEN** the job receives an explicit bounded-input unavailable outcome and is not submitted with a materially incomplete or misleading context.

### Requirement: Canonical evidence remains available downstream
Canonical job-specific requirement assessments and evidence records SHALL remain available independently of Ranking prompt selection or compaction.

#### Scenario: Prompt omission does not remove canonical evidence
- **WHEN** retrieved evidence is omitted or compacted out of the Ranking prompt
- **THEN** its canonical record remains available for downstream CV Generation.

### Requirement: Optional evidence cannot prevent a valid Ranking request
When the mandatory semantic floor fits within the configured 25,000-character request budget, the system SHALL submit a Ranking request with zero optional evidence items rather than mark the job unscored solely because optional evidence does not fit.

#### Scenario: Zero optional evidence remains rankable
- **WHEN** all non-empty optional-evidence selections exceed the budget but mandatory context fits
- **THEN** the system submits with no optional evidence and records omitted evidence in diagnostics.

#### Scenario: Existing request budget remains authoritative
- **WHEN** evidence selection or compaction is expanded
- **THEN** the serialized Ranking request remains within the configured 25,000-character limit and follows deterministic truncation rules without adding a fixed evidence-item count.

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

### Requirement: Ranking preparation is bounded and reuses finalized request data
Ranking preparation SHALL avoid repeating full-pool evidence normalization and similarity calculations for each selection step, SHALL resolve prompt configuration once for each finalized request, and SHALL use the same finalized serialized request for input fingerprinting and scoring. Evidence selection remains complementary and is constrained by the existing 25,000-character request budget without an arbitrary evidence-item count cap.

#### Scenario: Complementary selection avoids repeated full-pool work
- **WHEN** a Ranking request is assembled from a large candidate evidence pool
- **THEN** evidence text normalization and tokenization are reused within selection, and each next complementary choice is evaluated against accumulated selection state rather than recomputing all prior pairwise work.

#### Scenario: Fingerprinting and scoring use one finalized request
- **WHEN** a Ranking request is fingerprinted and then submitted for scoring, including after optional-content reduction
- **THEN** prompt configuration and request serialization are resolved once for the finalized request and both operations use that same request content.

#### Scenario: Many jobs prepare without provider calls
- **WHEN** at least 30 shortlisted jobs each have a large evidence pool and ranking preparation is exercised without a live provider
- **THEN** the pipeline produces bounded per-job request inputs without unbounded complementary-selection growth or repeated prompt-configuration lookup per reduction attempt.

### Requirement: New-run order is determined only by valid AI scores
For new runs, only valid AI scores SHALL determine canonical Ranking order. `baseline_rank` SHALL represent that canonical AI order, and `final_rank` SHALL equal `baseline_rank`. Manual selection, user preferences, and structured-fit diagnostics SHALL NOT rerank new-run jobs. Historical persisted rank fields SHALL remain readable and SHALL NOT be silently rewritten.

#### Scenario: New run persists canonical AI order
- **WHEN** a new run has valid AI scores for its scored jobs
- **THEN** the canonical AI score order determines the persisted ranking, `baseline_rank`, and equal `final_rank` values.

#### Scenario: Non-AI signals do not rerank a new run
- **WHEN** manual selection, user preferences, or structured-fit diagnostics differ across new-run jobs
- **THEN** those signals do not change the canonical AI score order or either persisted rank.

#### Scenario: Historical rank is preserved
- **WHEN** a historical run contains persisted rank values that differ from the new-run invariant
- **THEN** the system preserves and exposes those historical values without silently recomputing or rewriting the historical order.
