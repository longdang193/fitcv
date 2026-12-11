# Spec Delta

## Purpose

Run-list diagnostics help a FitCV Local user and operator identify whether a failed Runs request received an HTTP error or failed at the browser-to-backend transport boundary, without exposing candidate or job content.

## ADDED Requirements

### Requirement: Failed Runs-list requests expose safe request diagnostics
The system SHALL make enough sanitized information available to distinguish an HTTP response failure, malformed successful response, and network or proxy transport failure, while preserving the existing retry action.

#### Scenario: Runs-list request receives an HTTP error
- **WHEN** a Runs-list request receives a non-success HTTP response
- **THEN** the failure state and existing diagnostics identify the request method, route path, occurrence time, HTTP status, and machine-readable error code when available, without exposing response bodies, query values, or candidate/job content

#### Scenario: Runs-list request fails before receiving an HTTP response
- **WHEN** a Runs-list request fails at the network or proxy boundary before an HTTP response is available
- **THEN** the failure state or existing diagnostics identify it as a transport failure and include the request method, route path, and occurrence time without inventing an HTTP status or error code

#### Scenario: Runs-list request receives an unexpected successful response
- **WHEN** a Runs-list request receives a successful HTTP status with a malformed or non-JSON response
- **THEN** diagnostics identify an unexpected response and include the request method, route path, occurrence time, and available response status without classifying it as an HTTP error

### Requirement: Runs-list projection failures preserve accurate data and actionable traces
The system SHALL preserve run-state integrity when persisted values cannot be projected and SHALL retain enough backend exception context to identify the failing operation without broadly suppressing programming errors.

#### Scenario: Persisted value prevents a Runs-list projection
- **WHEN** a persisted run or job-stage value cannot be converted into a supported Runs-list field
- **THEN** the system does not fabricate a status or silently omit the affected run, returns a failed request using the existing API error conventions, and records the exception with safe run/field context for diagnosis

#### Scenario: Runs-list reconciliation raises an unexpected exception
- **WHEN** reconciliation performed during a Runs-list request raises an unexpected exception
- **THEN** the system retains the exception and request context in backend diagnostics and does not report the reconciliation as successful
