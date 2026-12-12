# Spec Delta

## Purpose

Defines the boundary for optional derived analytics products so their retirement does not remove or alter FitCV's authoritative operational records and core job workflow.

## ADDED Requirements

### Requirement: Retired analytics are not exposed as application features
The application SHALL NOT expose the Bronze/Silver/Gold dashboard, analytics trace or semantic-metrics endpoints, or a supported refresh/publication workflow for those projections.

#### Scenario: User navigates to a retired analytics route
- **WHEN** a user opens a URL for the retired analytics dashboard
- **THEN** the application handles it as an unavailable route and does not render the retired dashboard

#### Scenario: Client requests a retired analytics endpoint
- **WHEN** a client requests an endpoint that existed only to serve the retired analytics dashboard
- **THEN** the application does not return the retired analytics payload

#### Scenario: Operator invokes analytics publication tooling
- **WHEN** an operator follows supported FitCV commands for refresh, export, or publication
- **THEN** no supported command generates or publishes Bronze/Silver/Gold analytics projections

### Requirement: Operational workflow records remain authoritative and available
Retiring derived analytics SHALL NOT delete or alter operational run, job, evidence, ranking, or CV records, nor block Screening, Shortlisting, Ranking, or CV Generation.

#### Scenario: Existing operational history is present during analytics retirement
- **WHEN** the analytics feature and publication path are removed from an installation with existing operational history
- **THEN** that history remains readable through supported operational views and core pipeline execution remains available

#### Scenario: Analytics artifacts are present locally
- **WHEN** an installation contains previously published derived analytics files
- **THEN** FitCV does not treat those files as authoritative operational records or automatically delete them as part of feature retirement
