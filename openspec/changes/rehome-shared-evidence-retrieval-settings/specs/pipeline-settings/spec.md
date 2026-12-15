# Spec Delta

## Purpose

Defines which pipeline settings users can edit, how diagnostic-only ranking values are presented, and how hidden legacy settings survive compatible settings updates.

## ADDED Requirements

### Requirement: Inactive ranking controls are not presented as effective choices
Pipeline Settings SHALL hide Preference Fit Balance from the settings surface while preserving Factor Weights as read-only structured-fit diagnostics that do not affect the current holistic final score.

#### Scenario: A user views ranking settings
- **WHEN** a user opens Pipeline Settings under the holistic-only baseline
- **THEN** Preference Fit Balance is not shown as an editable or read-only current setting
- **AND** Factor Weights are visibly labeled as diagnostic/reserved and read-only
- **AND** their description states that they do not affect the holistic final score

#### Scenario: A legacy client submits Preference Fit Balance values
- **WHEN** a settings update includes a legacy Preference Fit Balance field
- **THEN** the requested value is ignored and the previously stored value is preserved
- **AND** unrelated valid settings in the same update are applied successfully

#### Scenario: Historical ranking diagnostics are inspected
- **WHEN** a user or downstream reader inspects a historical run with stored preference or factor diagnostics
- **THEN** those captured diagnostic values remain readable without being represented as active ranking controls

#### Scenario: A new run records ranking diagnostics
- **WHEN** a new run records structured-fit and preference diagnostics under the holistic-only baseline
- **THEN** existing diagnostic calculations retain their current semantics
- **AND** changing or retaining Preference Fit Balance or Factor Weights does not change the final holistic score

### Requirement: Hidden retired settings survive compatible settings updates
The system SHALL keep `cv.workflow.*`, `stage_runtime.cv_analysis.concurrency`, `reuse.cv_analysis.enabled`, and other backend-declared retired preference-optimization settings hidden and preserve their stored values across unrelated valid settings updates without allowing them to select active execution behavior.

#### Scenario: An unrelated setting is updated
- **WHEN** a valid settings update changes an active setting while retired values remain stored
- **THEN** the retired values survive the update
- **AND** they remain hidden and have no effect on active execution or reuse decisions

#### Scenario: Stored retired values are obsolete or malformed
- **WHEN** stored retired values cannot be used by the current runtime
- **THEN** they do not prevent otherwise valid settings from loading
- **AND** they do not select a deprecated CV Analysis stage or alter active concurrency or reuse
