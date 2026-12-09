# Spec Delta

## Purpose

Provides the canonical Stage 6 contract that converts an evidence-gated Pareto shortlist into one deterministic, configurable final Top N without personalization, evidence loss, or ambiguous score status.

## ADDED Requirements

### Requirement: Pareto shortlist is the ranking input
Stage 6 SHALL accept up to 50 jobs selected by the canonical Pareto shortlist and SHALL preserve each job's eligibility, coverage, evidence, qualifiers, gaps, and provenance for ranking and handoff.

#### Scenario: Shortlist evidence reaches ranking
- **WHEN** a Pareto-selected job has validated support, qualifiers, gaps, and evidence IDs
- **THEN** the ranking input and resulting handoff retain those fields without replacing them with a new evidence selection.

### Requirement: AI score is the sole baseline authority
For new runs, the system SHALL set `baseline_fit` from the holistic `ai_score` and SHALL derive `baseline_rank` and final Top N order from valid scores only. The existing `pipeline.final_top_n` setting SHALL be authoritative; its current default SHALL remain unchanged, and Top 30 SHALL be a supported configured selection size.

#### Scenario: Higher valid AI score ranks first
- **WHEN** two eligible jobs have finite AI scores in the inclusive range 0.0 through 1.0
- **THEN** the job with the higher score receives the better baseline rank, subject only to the documented deterministic tie-break.

#### Scenario: Configured final Top N admits only valid scores
- **WHEN** more shortlisted jobs have results than the configured `pipeline.final_top_n` and some results are missing, non-finite, or out of range
- **THEN** the final selection contains at most the configured number of valid finite `ai_score` results, while invalid or unscored results remain status-only records.

#### Scenario: Broader Top 30 can be configured
- **WHEN** the operator configures `pipeline.final_top_n` to 30
- **THEN** the same authoritative AI order selects at most the first 30 valid-scored jobs without adding another ranking strategy.

### Requirement: Ranking reflects hiring intent and evidence context
Ranking SHALL assess the role's stated hiring intent using concise, relevant, source-backed candidate evidence and context.

#### Scenario: Context covers project and professional evidence
- **WHEN** projects or professional experience support distinct job dimensions
- **THEN** the ranking request includes relevant objectives, methods, achievements, business value, and professional context within its existing budget.

#### Scenario: Role intent shapes evidence interpretation
- **WHEN** a role is interdisciplinary, applied AI, business, strategy, internship, working-student, or entry-level
- **THEN** the ranking weighs the role's stated outcomes and relevant project or professional context rather than treating missing conventional tenure or an adjacent technology as an automatic disqualifier.

### Requirement: Accepted evidence forms match the JD
Ranking SHALL honor experience forms and technology alternatives explicitly accepted by the JD.

#### Scenario: Academic or project experience is accepted by the JD
- **WHEN** the JD explicitly accepts academic work, independent projects, or transferable experience for a requirement
- **THEN** ranking considers relevant source-backed evidence in those forms without imposing unstated professional tenure or exact-tool requirements.

### Requirement: New rank projection is baseline-only
For new ranked outputs, the system SHALL set persisted and exported `final_rank` equal to `baseline_rank` and SHALL not derive either field from preferences.

#### Scenario: New output preserves canonical rank
- **WHEN** a new run is persisted, exported, resumed, or shown in an operator projection
- **THEN** every emitted `final_rank` equals its `baseline_rank`, including when a nonzero preference vector is present.

### Requirement: Invalid scores remain status-only
The system SHALL treat missing, non-finite, out-of-range, or otherwise invalid AI scores as unranked status-only results and SHALL never substitute an artificial zero.

#### Scenario: Invalid score is excluded from ordered output
- **WHEN** an AI result has an invalid or unscored compatibility value
- **THEN** it remains inspectable with its status and is not assigned a baseline rank or included in the configured final Top N by fabricated score.

### Requirement: Ranking input is bounded and attributable
The system SHALL add attributable complementary evidence before scoring, then build the AI request from mandatory job and candidate facts plus strongest attributable evidence within a 12,000-character request budget.

#### Scenario: Complementary evidence remains available within budget
- **WHEN** canonical project and professional evidence support distinct important dimensions of a job and fit within the request budget
- **THEN** ranking input preserves complementary source-grounded evidence rather than limiting selection to the highest count of exact skill matches, and records any evidence omitted by deterministic bounding.

#### Scenario: Request exceeds the budget
- **WHEN** the available facts and evidence exceed the request budget
- **THEN** the system deterministically bounds the request, records the input diagnostics, and does not silently omit the job identity or required provenance fields.

#### Scenario: Mandatory fields cannot fit
- **WHEN** mandatory identity and provenance fields alone exceed the defined serialized 12,000-character counting boundary
- **THEN** the result records an explicit bounded-input failure/status and is not submitted as a normal scored ranking request.

### Requirement: Usable job descriptions survive enrichment fallback
The system SHALL permit holistic ranking when job identity, a usable source-backed job description, and mandatory candidate facts are available, even if structured job enrichment fell back. Missing extracted fields SHALL remain explicit and SHALL NOT be fabricated; actual input or provider failures remain status-only outcomes.

#### Scenario: Raw job description is usable after structured enrichment fallback
- **WHEN** structured enrichment falls back but the source job description and mandatory ranking identity are usable
- **THEN** the ranking request assesses the source description with explicit missing structured fields and may produce a valid score without inventing requirements.

#### Scenario: No usable source description remains
- **WHEN** enrichment falls back and no usable job description is available
- **THEN** the job remains an inspectable unscored result with a specific input failure reason.

### Requirement: Ranking diagnostics are preserved
The system SHALL preserve strengths, reasoning, risks, S/P/E/U, `structured_fit`, and the six configured diagnostic factors without using them as extra ranking weights or admission filters.

#### Scenario: Diagnostic bands remain non-authoritative
- **WHEN** a valid score has diagnostic factors at the `Stretch` (>= 0.40) or `Strong` (>= 0.70) threshold
- **THEN** the thresholds and diagnostics are persisted for inspection only, and the AI score remains the sole ranking authority.

### Requirement: Stage handoff is evidence-preserving
The Stage 6 to Stage 7 handoff SHALL include stable job identity, JD reference, requirement qualifiers, source-backed evidence IDs, gaps, score/status, profile revision, contract versions, and provenance.

#### Scenario: Final-ranked job is handed to CV analysis
- **WHEN** a job enters the configured final Top N with a valid finite `ai_score`
- **THEN** Stage 7 receives the complete handoff envelope and can resolve canonical source evidence independently of the bounded ranking request.

#### Scenario: Outside-cutoff manual selection preserves ranking
- **WHEN** the user selects a validly scored job below the configured final Top N for CV generation
- **THEN** Stage 7 receives its normal handoff plus the manual-selection reason, and the canonical AI score and rank remain unchanged.

#### Scenario: Status-only result is not handed off as final Top N
- **WHEN** a shortlisted job has no valid finite `ai_score`
- **THEN** its status remains inspectable outside final Top N and it does not satisfy the ranking-based Stage 7 admission boundary.

### Requirement: Stage 7 may retrieve canonical evidence
The ranking request SHALL NOT be the sole evidence database for downstream CV analysis or generation.

#### Scenario: Additional source evidence is required
- **WHEN** the bounded ranking request lacks a source-backed fact needed for truthful CV content
- **THEN** Stage 7 may retrieve that fact from canonical sources and records the attributable evidence used.

### Requirement: New runs do not personalize final order
New runs SHALL NOT emit or consume personalized rank fields, preference residuals, or preference-driven ordering; historic personalized artifacts remain readable but read-only.

#### Scenario: Nonzero preference policy is present
- **WHEN** a new run has a nonzero learned or declared preference vector
- **THEN** the configured final Top N order remains identical to the AI-only baseline order and no personalized residual changes rank.

### Requirement: Promotion overrides are auditable
Any promotion of a ranking strategy before its normal evidence gates pass SHALL persist operator identity, reason, strategy/version, evidence-gate state, timestamp, rollback target, and a readable audit record.

#### Scenario: Operator overrides a blocked gate
- **WHEN** an operator enables a strategy with one or more blocked promotion gates
- **THEN** the run records the override envelope and exposes it for later inspection without marking the blocked gates as passed.

### Requirement: Stage 6 consumes the shortlist contract
Stage 6 SHALL consume the requirement-aware shortlist evidence and version contract without duplicating shortlist admission or changing its decisions.

#### Scenario: Shortlist integration is versioned
- **WHEN** Stage 6 receives a Stage 5 shortlist artifact
- **THEN** it accepts the agreed evidence contract and versions, preserves admission decisions, and reports a contract mismatch instead of silently reselecting jobs.

### Requirement: Progression and exclusion reasons are inspectable
The system SHALL expose existing stage outcomes and the authoritative reason a job did not progress, including eligibility exclusion, shortlist capacity, ranking input/score status, final Top N cutoff, and technical stage failure where applicable. Projections SHALL preserve the originating stage and policy identity and SHALL NOT infer a retrieval miss from absence in a bounded result set.

#### Scenario: Job does not enter the final selection
- **WHEN** a job is excluded by a shortlist decision, invalid ranking input/score, or configured final Top N cutoff
- **THEN** the operator can inspect the actual stage, reason, relevant rank/status, and policy identity.

#### Scenario: Stage failure is visible
- **WHEN** a job fails to progress because a pipeline stage encounters a technical failure
- **THEN** the operator view exposes that stage outcome and failure reason without relabeling it as a fit rejection.
