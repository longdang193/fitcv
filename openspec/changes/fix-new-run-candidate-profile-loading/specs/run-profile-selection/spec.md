# Spec Delta

## Purpose

Defines how Trigger New Run loads and presents Candidate Profiles that are eligible for a new run, including empty results, request failures, and retry behavior.

## ADDED Requirements

### Requirement: Profile loading distinguishes request failure from an empty collection
The Run creation interface SHALL show an empty-profile state only after the profile request succeeds and yields no run-eligible profiles. A failed request SHALL retain an error state and SHALL NOT imply that profiles are absent.

#### Scenario: Profile request fails
- **WHEN** loading profiles for Trigger New Run fails
- **THEN** the interface displays an actionable load error and does not display the successful-empty warning
- **AND** launching the run remains disabled until a usable profile is loaded

#### Scenario: Profile request succeeds with no usable profiles
- **WHEN** the profile request succeeds but returns no run-eligible profile
- **THEN** the interface displays the empty-profile state
- **AND** it does not describe the request as failed

### Requirement: Run creation offers only profiles eligible for runs
The Run creation interface SHALL offer a Candidate Profile only when its existing backend `use_for_run` capability is true. It SHALL preserve the selected profile identity when submitting a run.

#### Scenario: Active profile is not usable for a run
- **WHEN** the profile collection includes a profile whose `use_for_run` capability is false or absent
- **THEN** that profile is not selectable for the new run

#### Scenario: Usable profile is selected
- **WHEN** the user selects a profile marked `use_for_run` and submits valid job input
- **THEN** the existing run creation request receives that profile's identity

### Requirement: Profile loading can be retried without losing run inputs
After a profile request fails, the user SHALL be able to retry profile loading without resetting other values already entered in Trigger New Run.

#### Scenario: Retry recovers profile loading
- **GIVEN** the user has entered or selected run inputs and the profile request has failed
- **WHEN** the user retries and the profile request succeeds
- **THEN** the profile selector becomes available
- **AND** the existing job source, selected scans, uploaded file, and run name remain unchanged

### Requirement: Profile request results belong to the current dialog state
Profile loading SHALL avoid redundant requests caused by unstable effect inputs and SHALL prevent an obsolete request from overwriting the result of a newer dialog open or retry.

#### Scenario: Older request completes after a retry
- **GIVEN** a profile request is superseded by a retry or dialog close
- **WHEN** the older request completes after the newer request
- **THEN** its result does not replace the current profile list or loading/error state

### Requirement: Candidate Profile collection reads do not initialize or mutate the database
Reading the Candidate Profile collection SHALL NOT run schema initialization, migrations, or unrelated maintenance, and SHALL NOT acquire a write transaction. The application SHALL initialize or migrate the control-plane database through its existing startup path. A collection read MAY perform a read-only schema compatibility check.

#### Scenario: Initialized database is read for the collection
- **GIVEN** the application has initialized a compatible control-plane database
- **WHEN** a client reads the active or archived Candidate Profile collection
- **THEN** the request returns through a read-only database path without invoking schema initialization or write operations
- **AND** profile records, revisions, run history, and schema version remain unchanged

#### Scenario: Database schema is incompatible
- **GIVEN** the database is missing or has an incompatible control-plane schema
- **WHEN** a collection read is attempted
- **THEN** the existing compatibility error is surfaced without attempting migration or schema repair in the read request

### Requirement: Candidate Profile collections use summary data and avoid per-profile detail queries
The collection SHALL return the summary fields needed by the Candidate Profile Catalog and Run selector, including accurate run-eligibility and lifecycle capabilities. It SHALL NOT load full canonical profile documents or issue per-profile detail, creation-attempt, or related-run queries for each collection row. Detailed profile content SHALL remain available through the existing per-profile detail API.

#### Scenario: Catalog and Run selector load a collection
- **WHEN** the Candidate Profile Catalog or Trigger New Run reads the collection
- **THEN** profile identity, display name, revision, lifecycle, timestamps, and required capabilities remain available to those consumers
- **AND** full profile, overview, and source-input content is not returned in collection rows

#### Scenario: Profile detail is requested
- **WHEN** a client requests one Candidate Profile through the existing detail API
- **THEN** the detailed profile, overview, and source-input data required by profile inspection remain available

#### Scenario: Collection capability values are calculated
- **WHEN** the collection returns profile capabilities
- **THEN** `use_for_run`, archive, restore, and delete behavior preserves the current backend eligibility and lifecycle semantics without a per-profile detail query
