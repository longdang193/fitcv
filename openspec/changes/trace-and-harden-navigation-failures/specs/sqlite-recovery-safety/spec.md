# Spec Delta

## Purpose

Local SQLite recovery preserves the active database family and coordinates any repair with the runtime that owns its connections.

## ADDED Requirements

### Requirement: Request-time recovery does not displace an active database family
The system SHALL NOT move or replace a SQLite database, WAL, or SHM file from an ordinary request while the local runtime may have active readers or writers.

#### Scenario: Settings read encounters a recoverable SQLite error
- **WHEN** a settings read encounters a disk I/O or invalid-database error while the local application is serving requests
- **THEN** the request preserves the active database family, returns a structured failure, and leaves coordinated recovery to the database owner

#### Scenario: Settings write encounters a recoverable SQLite error
- **WHEN** a settings mutation encounters a disk I/O or invalid-database error while the local application is serving requests
- **THEN** the request returns a structured retryable failure and does not rotate, replace, or retry against a newly created database family

#### Scenario: Coordinated recovery is safe to begin
- **WHEN** the local runtime has established exclusive recovery ownership and no database users remain active
- **THEN** recovery preserves the original database family before attempting repair or replacement and records the recovery outcome
