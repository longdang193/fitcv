# Local Onboarding

## ADDED Requirements

### Requirement: Ready local installations are not blocked by an incomplete onboarding marker
When onboarding is marked incomplete but the existing local readiness checks report ready, the system SHALL reconcile onboarding as complete and allow the requested feature to proceed.

#### Scenario: First gated feature request after setup is ready
- **WHEN** a local feature request reaches the onboarding guard, the persisted completion flag is false, and local readiness is satisfied
- **THEN** the system persists onboarding as complete and handles the request normally without an onboarding error or redirect

#### Scenario: Required setup is still missing
- **WHEN** a local feature request reaches the onboarding guard, the completion flag is false, and local readiness is not satisfied
- **THEN** the system preserves the existing onboarding-required response for the request type

#### Scenario: Onboarding is already complete
- **WHEN** a local feature request reaches the onboarding guard and the completion flag is true
- **THEN** the readiness reconciliation does not run and the request proceeds through existing behavior
