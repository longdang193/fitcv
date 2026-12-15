# Spec Delta

## Purpose

Defines the supported shortlist strategy and policy values, their promoted defaults, and the compatibility lifecycle for legacy rollback modes.

## ADDED Requirements

### Requirement: Legacy shortlist modes remain supported until a removal change takes effect
The system SHALL keep legacy shortlist modes available with their current behavior throughout this change and until a separate approved removal change is implemented.

#### Scenario: The rollback window is open
- **WHEN** rollback to `legacy_retrieval_v1` or `legacy_production_v1` remains supported
- **THEN** both legacy modes remain selectable and retain their current behavior
- **AND** the promoted runtime strategy and policy remain the active defaults

#### Scenario: The rollback window closes but removal is pending
- **WHEN** the rollback exit criteria are met but the separate removal change is not implemented
- **THEN** legacy modes remain selectable and behavior-compatible
- **AND** window closure alone does not disable or reinterpret stored values

#### Scenario: An approved removal change is implemented
- **WHEN** a separate approved change removes legacy shortlist modes
- **THEN** those modes are no longer selectable
- **AND** settings-schema defaults match the promoted runtime strategy and policy
