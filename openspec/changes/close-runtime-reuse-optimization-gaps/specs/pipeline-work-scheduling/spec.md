# Spec Delta

## ADDED Requirements

### Requirement: Ranking reuse resolution is complete and avoids redundant verified lookups
The system SHALL resolve every eligible unique ranking fingerprint against its full reuse identity in bounded batches, skip indexed lookup for checkpoint hits already verified under that identity, and distinguish unresolved work from a confirmed miss.

#### Scenario: A resumed checkpoint contains verified reuse hits
- **WHEN** ranking resumes with checkpoint entries that pass current identity and validity checks
- **THEN** those fingerprints are served from the verified checkpoint and are excluded from redundant indexed lookup

#### Scenario: A lookup request exceeds a storage result bound
- **WHEN** an eligible batch contains more fingerprints than one storage result page can return
- **THEN** bounded chunks resolve all eligible fingerprints, or mark any unsearched fingerprints unresolved without treating them as misses

#### Scenario: A candidate differs in any identity dimension
- **WHEN** a checkpoint or indexed candidate differs in input, candidate, configuration, policy, or scope identity
- **THEN** the candidate is rejected and is not published as a reuse hit

### Requirement: Incomplete ranking runs do not shadow eligible reusable results
The system SHALL keep the latest fully eligible published ranking result available when a newer run has not produced an eligible result, without weakening current identity, policy, scope, or status validation.

#### Scenario: A newer run is incomplete
- **WHEN** a newer run has no fully eligible ranking result but an older published result matches the current full reuse identity
- **THEN** lookup can return the older eligible result rather than treating the incomplete run as a replacement

#### Scenario: A ranking-only checkpoint is not terminally eligible
- **WHEN** a run stops after ranking or publishes a staged checkpoint without a succeeded-scope result
- **THEN** it does not overwrite the previous succeeded-scope ranking entry

#### Scenario: A newer eligible result is published
- **WHEN** a newer run publishes a valid result matching the requested identity
- **THEN** the normal deterministic freshness rule selects the eligible published result

### Requirement: CV reuse resolution is batched and scheduler-safe
The system SHALL resolve eligible CV reuse candidates in bounded batches so historical lookup does not block generation scheduling through one synchronous database operation per candidate.

#### Scenario: Several prepared CV jobs need reuse resolution
- **WHEN** multiple prepared jobs are eligible for CV reuse in one scheduling pass
- **THEN** reuse candidates are resolved with bounded batch work and generation admits jobs as bounded capacity becomes available

#### Scenario: A batch contains a candidate-specific failure
- **WHEN** one candidate has malformed or incompatible reuse data
- **THEN** that candidate is rejected without blocking resolution or generation for unrelated candidates

### Requirement: CV reuse eligibility is applied before candidate limits
The system SHALL filter CV reuse candidates by canonical candidate, configuration, policy, and scope identity before applying an eligible-result limit, while retaining authoritative verification for legacy records.

#### Scenario: Historical rows contain many ineligible identity variants
- **WHEN** a fingerprint has older rows for other candidates, settings, policies, or scopes before a matching row
- **THEN** those ineligible rows do not consume the limit for eligible results

#### Scenario: A legacy row lacks normalized identity metadata
- **WHEN** lookup encounters a legacy row whose identity is not fully projected into queryable fields
- **THEN** bounded compatibility verification continues until enough eligible candidates are found or the eligible source is exhausted, and any explicit scan-cap exhaustion remains unresolved

#### Scenario: A batch includes multiple fingerprints with independent scan limits
- **WHEN** legacy history for one fingerprint reaches its scan cap before another fingerprint is resolved
- **THEN** each fingerprint retains its own scan budget and the first fingerprint cannot consume another fingerprint's budget

#### Scenario: Scheduler resolves many hydrated reuse records
- **WHEN** the scheduler admits more CV jobs than the configured in-memory reuse lookup retention bound
- **THEN** hydrated records are evicted as lookup processing advances so PDF bytes and record payloads do not accumulate for the entire run
