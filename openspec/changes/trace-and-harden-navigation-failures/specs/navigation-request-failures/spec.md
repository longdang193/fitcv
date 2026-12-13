# Spec Delta

## Purpose

Page navigation failures are classified consistently and can be traced across the browser and local API without exposing private profile or job data.

## ADDED Requirements

### Requirement: Read endpoint storage failures use a structured response
The system SHALL return a safe, structured, retryable server error when a page-read endpoint fails because of a recognized transient storage failure, and SHALL record the failure with a request correlation identifier.

#### Scenario: Scan or settings read encounters a transient storage failure
- **WHEN** a Scans or Settings read cannot complete because of a recognized transient storage error
- **THEN** the API returns a structured retryable server error and its server log records the route, error class, and correlation identifier without request contents

#### Scenario: Read endpoint encounters invalid or missing resources
- **WHEN** a page-read request references invalid input or a resource that does not exist
- **THEN** the API preserves the established validation or not-found status instead of converting it to a storage error

### Requirement: Browser diagnostics distinguish HTTP, transport, and cancellation outcomes
The system SHALL preserve HTTP status responses, rejected network or response-stream operations, and intentional request cancellation as distinct outcomes in page diagnostics.

#### Scenario: Backend returns an HTTP error response
- **WHEN** a page request receives a non-success HTTP response
- **THEN** the client reports the HTTP status and safe API error code without labeling the response as a network or proxy failure

#### Scenario: Fetch or response stream fails before a usable response is available
- **WHEN** a page request is rejected by the browser or its response stream fails before an API error response can be decoded
- **THEN** the client reports a transport failure without inventing an HTTP status or attributing it to a specific proxy component

#### Scenario: Navigation intentionally cancels an obsolete request
- **WHEN** a page-owned request is aborted because its view is unmounted or superseded
- **THEN** the cancellation is not presented as a server or transport failure and does not overwrite the current page state

### Requirement: Navigation failure evidence is privacy-safe and correlated
The system SHALL provide enough request metadata to correlate a failed page load across available browser, proxy, and backend logs without recording candidate, job, credential, or query contents.

#### Scenario: A page request fails
- **WHEN** a page read fails
- **THEN** diagnostic evidence identifies the route, outcome class, timestamp, and correlation identifier while omitting private request and response content

#### Scenario: The browser rejects a request before response headers arrive
- **WHEN** the browser or Vite proxy rejects a navigation request before the backend response can provide headers
- **THEN** the browser, Vite proxy, and backend use the same validated request ID where each layer observes the request, while logs omit query values and raw error messages

### Requirement: Packaged application readiness precedes URL publication
The system SHALL NOT publish or open the packaged application URL until the backend is accepting HTTP requests on its bound socket.

#### Scenario: The socket is bound before the backend is ready
- **WHEN** packaged startup has bound a listener but application startup has not completed
- **THEN** runtime URL metadata remains unpublished and the browser is not opened until an HTTP readiness check succeeds

#### Scenario: Packaged startup never becomes ready
- **WHEN** application startup fails or the readiness timeout expires
- **THEN** the launcher leaves the runtime URL unpublished, does not open the browser, and exits with a failure status

### Requirement: Development shutdown targets only the application-owned listener
The system SHALL verify listener ownership before terminating a development server and SHALL use graceful shutdown before any forced termination.

#### Scenario: The configured port is owned by another process
- **WHEN** the developer stop command finds a listener that is not owned by this FitCV instance
- **THEN** it leaves that process running and reports that the FitCV listener could not be verified

#### Scenario: The FitCV server is shutting down
- **WHEN** a stop is requested for a listener verified as owned by this FitCV instance
- **THEN** the server receives graceful shutdown and forced termination is considered only after a bounded wait and renewed ownership verification

#### Scenario: A similarly named checkout owns the listener
- **WHEN** the listener command line names a sibling checkout whose path shares this checkout's prefix
- **THEN** ownership verification rejects it unless the exact Vite entry point or exact tracked backend launcher chain matches this checkout
