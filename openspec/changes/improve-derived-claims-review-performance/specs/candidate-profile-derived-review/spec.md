# Spec Delta

## Purpose

Defines responsive, source-traceable review and editing of candidate-profile derived claims, including truthful recovery when a review request fails.

## ADDED Requirements

### Requirement: Evidence review remains responsive as profile size grows
The derived-claim review SHALL let users inspect and change evidence references without presenting a separate full evidence catalogue for every claim at the same time.

#### Scenario: Review many claims and evidence records
- **WHEN** a profile contains many derived claims and baseline evidence records
- **THEN** the review presents each claim and its selected references while making the full evidence catalogue available on demand for the claim being edited

#### Scenario: Edit a claim in a large profile
- **WHEN** a user edits one claim's name or evidence references
- **THEN** the edit remains responsive and does not require rebuilding every claim's full evidence choices for each input change

### Requirement: Evidence reference edits preserve source traceability
The review SHALL preserve the relationship between each claim's selected evidence references and the corresponding approved baseline evidence when claims are edited or saved.

#### Scenario: Change selected evidence
- **WHEN** a user adds or removes an evidence reference and saves the claim review
- **THEN** the saved claim contains the selected valid evidence identifiers and unrelated claims and references remain unchanged

### Requirement: Review request failures are presented truthfully
The review SHALL distinguish a request that failed before receiving an HTTP response from an HTTP error response, and SHALL provide the existing retry action without inventing a response status or cause.

#### Scenario: Transport failure before an HTTP response
- **WHEN** a review request fails before the client receives an HTTP response
- **THEN** the user sees a retryable connectivity failure and no HTTP status or specific server cause is asserted

#### Scenario: Review endpoint returns an HTTP error
- **WHEN** a review endpoint returns an HTTP error response
- **THEN** the user sees the available response status or safe API error message and can retry the review
