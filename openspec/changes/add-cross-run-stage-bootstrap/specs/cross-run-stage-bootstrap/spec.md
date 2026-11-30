# Spec Delta

## Purpose

Lets operators start a new pipeline run at a selected stage while reusing compatible predecessor results from a prior run. This shortens targeted verification without weakening fresh execution, retry, diagnostics, or source-run integrity.

## ADDED Requirements

### Requirement: Select a source run and stage
The system SHALL accept a persisted source run and the initially supported stage identifier `cv_generation` when creating a replay run. Source-run eligibility SHALL depend on a readable usable predecessor boundary, not on overall source-run success.

#### Scenario: Valid CV-generation bootstrap request
- **WHEN** an operator supplies `source_run_id` and `start_stage=cv_generation`
- **THEN** the system creates a new run using the source run as predecessor input

#### Scenario: Unknown source run
- **WHEN** the supplied source run cannot be found
- **THEN** the system rejects the bootstrap request with an actionable source-run diagnostic

### Requirement: Bootstrap from the predecessor boundary
The system SHALL restore state immediately before the selected stage and SHALL not import outputs owned by that stage or later stages.

#### Scenario: CV-generation replay
- **WHEN** `start_stage` is `cv_generation`
- **THEN** predecessor results through `cv_analysis` are available and prior CV-generation results are cleared or excluded

#### Scenario: Missing predecessor state
- **WHEN** the source run lacks required state before the selected stage
- **THEN** the system reports the affected boundary and does not silently restart the full pipeline

### Requirement: Separate shared and item-scoped prerequisites
The system SHALL classify bootstrap prerequisites as shared boundary requirements or per-item requirements before selected-stage execution.

#### Scenario: Shared prerequisite is missing
- **WHEN** the source run, selected stage, shared checkpoint, or shared schema is missing or unreadable
- **THEN** the bootstrap request is rejected with a typed boundary diagnostic and no full-run fallback

#### Scenario: One item prerequisite is missing
- **WHEN** one CV item's predecessor input or artifact is missing or incompatible but another item has a complete predecessor boundary
- **THEN** the incomplete item receives a persisted item-scoped ineligibility/failure and complete siblings execute

#### Scenario: No item is runnable
- **WHEN** all selected-stage items fail item-scoped prerequisite checks
- **THEN** the replay records an explicit aggregate no-runnable-items outcome without silently restarting upstream stages

### Requirement: Execute the selected stage fresh
The system SHALL execute the explicitly selected stage with current code and applicable configuration instead of substituting its prior cached output. For `cv_generation`, validation SHALL require only the current stage input contract, including `ranking_cv_handoff_v1` identity and required structural invariants; it SHALL not require source commit, prompt, renderer-version, or unrelated configuration matches.

#### Scenario: Prompt or renderer change
- **WHEN** a replay starts at `cv_generation` after a prompt, serializer, or renderer change
- **THEN** CV generation invokes current behavior and writes new output under the new run identity

#### Scenario: Selected-stage outputs are stale
- **WHEN** the source run contains Markdown, PDF, debug records, or target-stage cache for `cv_generation`
- **THEN** those outputs are excluded from replay inputs and current CV generation executes fresh while inherited upstream inputs remain available

### Requirement: Preserve lineage and source integrity
The system SHALL persist replay provenance and SHALL leave the source run and its artifacts unchanged.

#### Scenario: Successful replay
- **WHEN** a replay run is created
- **THEN** its record identifies the source run, selected stage, reused stages, and newly executed stages

#### Scenario: Source immutability
- **WHEN** replay execution updates downstream state or artifacts
- **THEN** source-run state and artifacts remain readable with their original contents and status

#### Scenario: Replay retention outlives source retention
- **WHEN** replay requires predecessor artifacts after bootstrap completes
- **THEN** required bytes are copied or pinned into replay-owned protected storage with source checksums before selected-stage execution, so source expiry cannot break replay

#### Scenario: Interrupted versus deliberate replay
- **WHEN** an interrupted logical replay is resumed or a later deliberate replay is started
- **THEN** the interrupted operation reuses its execution identity while the deliberate replay receives a new execution identity

### Requirement: Isolate replay item failures
The system SHALL apply the existing retry and item-failure isolation policy to replayed work.

#### Scenario: One CV item fails
- **WHEN** one replayed CV item exhausts its canonical retry budget
- **THEN** the item has an explicit persisted failure and independent items continue processing

#### Scenario: Shared failure
- **WHEN** a shared or global failure prevents the selected stage from operating
- **THEN** the stage or run may stop with its existing global failure diagnostics
