# Spec Delta

## ADDED Requirements

### Requirement: Reuse eligibility is applied before bounded result selection
The system SHALL select reusable results from candidates that satisfy the authoritative identity and scope rules before applying a bounded distinct-result limit.

#### Scenario: Newer ineligible CV records precede an eligible match
- **WHEN** more recent records share an input fingerprint but fail candidate, configuration, policy, or source-scope checks
- **THEN** those records do not consume the limit in a way that hides an older eligible match

#### Scenario: No candidate satisfies the identity contract
- **WHEN** all bounded candidates fail authoritative identity or scope verification
- **THEN** the system computes a fresh result and does not reuse an ineligible record

### Requirement: Ranking reuse lookup work is bounded across a candidate batch
The system SHALL resolve ranking reuse for a batch of candidates with bounded database connection and query work while preserving authoritative indexed lookup and snapshot fallback behavior.

#### Scenario: Several ranking candidates have reuse fingerprints
- **WHEN** a ranking batch contains multiple candidates with valid reuse fingerprints
- **THEN** the system looks up their fingerprints in bounded batches rather than opening a database connection for each candidate, and returns only exact identity matches

#### Scenario: Indexed lookup has no reusable row
- **WHEN** an indexed batch lookup has no eligible row for a fingerprint
- **THEN** the existing snapshot fallback remains available and stale or cross-candidate results are not exposed
