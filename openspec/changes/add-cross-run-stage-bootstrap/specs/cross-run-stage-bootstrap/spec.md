# Spec Delta

## Purpose

Lets operators start a new pipeline run at a selected stage while reusing compatible predecessor results from a prior run. This shortens targeted verification without weakening fresh execution, retry, diagnostics, or source-run integrity.

## ADDED Requirements

### Requirement: Select a source run and stage
The system SHALL accept a persisted source run and an existing stage identifier when creating a replay run.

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

### Requirement: Execute the selected stage fresh
The system SHALL execute the explicitly selected stage with current code and applicable configuration instead of substituting its prior cached output.

#### Scenario: Prompt or renderer change
- **WHEN** a replay starts at `cv_generation` after a prompt, serializer, or renderer change
- **THEN** CV generation invokes current behavior and writes new output under the new run identity

### Requirement: Preserve lineage and source integrity
The system SHALL persist replay provenance and SHALL leave the source run and its artifacts unchanged.

#### Scenario: Successful replay
- **WHEN** a replay run is created
- **THEN** its record identifies the source run, selected stage, reused stages, and newly executed stages

#### Scenario: Source immutability
- **WHEN** replay execution updates downstream state or artifacts
- **THEN** source-run state and artifacts remain readable with their original contents and status

### Requirement: Isolate replay item failures
The system SHALL apply the existing retry and item-failure isolation policy to replayed work.

#### Scenario: One CV item fails
- **WHEN** one replayed CV item exhausts its canonical retry budget
- **THEN** the item has an explicit persisted failure and independent items continue processing

#### Scenario: Shared failure
- **WHEN** a shared or global failure prevents the selected stage from operating
- **THEN** the stage or run may stop with its existing global failure diagnostics
