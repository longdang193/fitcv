# Spec Delta

## ADDED Requirements

### Requirement: Reuse eligibility is applied before bounded result selection
The system SHALL select reusable results only from candidates that satisfy authoritative identity and scope rules before applying a bounded distinct-result limit. Legacy candidates SHALL be scanned in bounded pages until enough eligible distinct candidates are found or the eligible source is exhausted.

#### Scenario: Newer ineligible CV records precede an eligible match
- **WHEN** more recent records share an input fingerprint but fail candidate, configuration, policy, or source-scope checks
- **THEN** those records do not consume the eligible-result limit in a way that hides an older eligible match

#### Scenario: Eligible legacy match is beyond multiple pages
- **WHEN** a valid legacy row appears after more than one page of duplicate or ineligible rows
- **THEN** the system continues bounded paging and returns that eligible row if the eligible source has not been exhausted

#### Scenario: Legacy source is exhausted without an eligible candidate
- **WHEN** all legacy pages have been checked and no candidate satisfies authoritative identity or scope verification
- **THEN** the system reports no reusable candidate and computes a fresh result

#### Scenario: Explicit scan cap is reached before source exhaustion
- **WHEN** an implementation-defined total scan cap is reached while additional eligible source rows may remain
- **THEN** the system records the lookup as incomplete or unknown and does not report a true miss or treat the source as exhausted

### Requirement: Ranking reuse lookup work is bounded across a candidate batch
The system SHALL resolve ranking reuse for a batch of candidates with bounded database connection and query work while preserving authoritative indexed lookup and bounded snapshot fallback behavior.

#### Scenario: Several ranking candidates have reuse fingerprints
- **WHEN** a ranking batch contains multiple candidates with valid reuse fingerprints
- **THEN** the system looks up fingerprints in bounded batches rather than opening a database connection for each candidate and returns only exact identity matches

#### Scenario: Indexed lookup has no reusable row
- **WHEN** an indexed batch lookup has no eligible row for a fingerprint
- **THEN** the existing snapshot fallback remains available without adding a database operation per missing candidate, and stale or cross-candidate results are not exposed

#### Scenario: Ranking batch contains only misses
- **WHEN** none of N unique fingerprints has an indexed reusable row and configured batch size is B
- **THEN** indexed lookup uses no more than `ceil(N/B)` queries plus documented fixed overhead, and fallback performs no per-candidate database operation
