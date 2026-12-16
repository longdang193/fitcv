# Spec Delta

## Purpose

Defines retrieval behavior that preserves mandatory job qualifications, reports effective semantic execution accurately, and keeps hybrid vector and lexical results distinct.

## ADDED Requirements

### Requirement: Long job-summary preparation preserves mandatory qualification values
The system SHALL remove optional job-summary fields without interpreting text inside a mandatory field as a separate field, and SHALL retain the existing lexical fallback when required content cannot fit the model limit.

#### Scenario: A mandatory value contains an optional field label
- **WHEN** an over-limit structured job summary has a mandatory qualification value containing text such as `Technology:`
- **THEN** optional-field removal preserves the entire mandatory value in the prepared summary

#### Scenario: Required summary content exceeds the model limit
- **WHEN** a structured job summary remains over the model limit after optional fields are removed
- **THEN** the system does not embed an incomplete required representation and keeps lexical retrieval available from the original job data

### Requirement: Effective semantic diagnostics do not depend on sampled match details
The system SHALL determine effective semantic channels from execution state that is independent of any bounded or sampled match-provenance collection.

#### Scenario: A contributing channel falls outside the retained match sample
- **WHEN** more match details are produced than the diagnostic sample retains and a semantic channel still contributes valid scores
- **THEN** the effective-method diagnostics continue to report that channel as semantic unless the channel is later replaced by lexical scoring

#### Scenario: A contributing channel is later replaced by lexical scoring
- **WHEN** a channel with earlier successful comparisons is marked unavailable and recomputed lexically
- **THEN** its discarded semantic matches do not cause the final effective-method diagnostics to report semantic scoring for that channel

### Requirement: Hybrid vector retrieval respects lexical-fallback policy
The system SHALL return lexical results from a vector retrieval operation only when lexical fallback is enabled for that operation, so a hybrid retrieval can obtain lexical candidates from its lexical channel once.

#### Scenario: A nonsemantic backend is used with vector-channel fallback disabled
- **WHEN** hybrid retrieval requests a vector channel and the configured embedding backend cannot provide semantic vectors
- **THEN** the vector channel reports unavailable without returning lexical rows, and the hybrid lexical channel supplies lexical candidates once

#### Scenario: A nonsemantic backend is used with vector-channel fallback enabled
- **WHEN** a standalone vector retrieval allows lexical fallback and the configured embedding backend cannot provide semantic vectors
- **THEN** lexical candidates may be returned with diagnostics identifying lexical fallback as the effective retrieval method
