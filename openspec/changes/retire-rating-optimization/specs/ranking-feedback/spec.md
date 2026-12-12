# Spec Delta

## Purpose

Defines the preference signals that may participate in FitCV's current ranking workflow and isolates retired user feedback from candidate-declared profile preferences and historical records.

## ADDED Requirements

### Requirement: Application-interest ratings and learned preference optimization are retired
The application SHALL NOT expose or accept per-job application-interest ratings or Preference Optimization actions as part of the supported user workflow.

#### Scenario: User views a job in operational views
- **WHEN** a user opens a run result, bookmark, or other supported job view
- **THEN** the application provides no application-interest rating control or rating mutation action

#### Scenario: Client requests a retired rating or optimization action
- **WHEN** a client invokes an endpoint that existed only to record application-interest ratings or manage Preference Optimization
- **THEN** the application does not accept or execute that retired action

### Requirement: Candidate-declared profile preferences remain available to job-fit ranking
Retiring application-interest feedback SHALL NOT remove candidate-declared preferences from the candidate profile or prevent their existing use as ranking context.

#### Scenario: Ranking evaluates a profile with declared preferences
- **WHEN** a job is ranked using a candidate profile containing declared target-role, seniority, domain, or work-mode preferences
- **THEN** those profile preferences remain available to the existing ranking behavior

### Requirement: Historical feedback cannot affect new ranking decisions
Previously persisted application-interest ratings or learned preference-policy records SHALL remain historical data and SHALL NOT alter the canonical ranking order for new runs.

#### Scenario: New run is created with historical feedback present
- **WHEN** an installation contains prior rating or learned-policy records and starts a new pipeline run
- **THEN** the new run follows the canonical AI ranking order without resolving or applying those historical records

#### Scenario: Feature retirement is applied to an existing database
- **WHEN** the application starts with historical rating or preference-learning records
- **THEN** the records are left intact and no destructive migration is required for the supported core workflow
