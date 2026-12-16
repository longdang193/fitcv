# Spec Delta

## Purpose

Defines the validity, compatibility, scoring, failure, and reuse rules for semantic vectors so embedding problems cannot silently distort evidence retrieval or qualification decisions.

## ADDED Requirements

### Requirement: Only valid vectors enter semantic scoring
The system SHALL validate a generated or reused vector's expected dimension, finite numeric values, and finite non-zero norm before caching it or using it for similarity scoring.

#### Scenario: Provider returns a valid vector
- **WHEN** a provider returns a vector matching the active contract with finite values and a finite non-zero norm
- **THEN** the vector may be cached and used for semantic similarity

#### Scenario: Provider returns a malformed vector
- **WHEN** a vector has the wrong dimension, non-finite values, or a zero or invalid norm
- **THEN** the vector is rejected as unavailable, excluded from scoring and cache reuse, and reported with a stable diagnostic reason

#### Scenario: A persisted cached vector is corrupted
- **WHEN** a cached vector fails validation while its embedding backend is usable
- **THEN** the cache entry is discarded and the vector is regenerated for the same valid request identity

### Requirement: Cached vectors match compatible contract and request identities
The system SHALL reuse a cached vector only when the exact prepared input and complete request identity match, and SHALL compare vectors only when their vector-space contracts are compatible. The vector-space contract SHALL include backend, model, model revision or stable local identity when available, dimension, preprocessing version, task strategy, normalization policy, and contract version; managed providers without exposed revisions SHALL NOT be assigned invented revisions.

#### Scenario: A representation-affecting contract component changes
- **WHEN** backend, model or available revision, dimension, preprocessing version, task strategy, normalization policy, model instructions or pooling where applicable, or contract version differs
- **THEN** the cached vector is a miss and vectors from incompatible spaces are not compared

#### Scenario: Request role differs but vector spaces are compatible
- **WHEN** query and document task roles differ and the configured retrieval strategy declares their vector spaces compatible
- **THEN** each request uses its own cache identity and their vectors may be compared for the intended retrieval operation

#### Scenario: Prepared input differs
- **WHEN** the actual prepared text supplied to an embedding provider differs from the text used to create a cached vector key
- **THEN** the vector is not reused for that input

### Requirement: Embedding input preparation preserves qualification information
The system SHALL prepare text within model-specific input limits while preserving material qualification and experience constraints and SHALL diagnose any necessary truncation.

#### Scenario: Input exceeds a model limit
- **WHEN** a requirement or evidence input exceeds the selected model's supported input length
- **THEN** the system applies bounded model-aware preparation that preserves material qualification and experience constraints where possible, reports truncation or any constraint that cannot be preserved, and keys reuse from the actual prepared text

#### Scenario: A material qualifier cannot be preserved within the model limit
- **WHEN** bounded preparation cannot retain a material qualification or experience constraint in the embedding input
- **THEN** the incomplete representation is not used as a valid semantic comparison and retrieval falls back to lexical scoring for the affected comparison

#### Scenario: Requirement qualifiers fit within model limits
- **WHEN** requirement-level text fits within the selected model's supported input length
- **THEN** the system embeds that requirement-level text without truncating its qualification constraints

### Requirement: Unavailable semantic scores remain distinct from valid scores
The system SHALL distinguish unavailable semantic similarity from a valid low or zero similarity and SHALL preserve the applicable lexical score when semantic comparison is unavailable.

#### Scenario: Semantic evidence is unavailable
- **WHEN** a semantic comparison cannot be produced because of missing input, invalid vectors, missing credentials, or provider failure
- **THEN** the system uses the applicable lexical-only score and does not treat the unavailable component as a valid zero

#### Scenario: Semantic comparison is valid but zero
- **WHEN** a valid vector comparison produces zero similarity
- **THEN** the system retains zero as a valid semantic score and applies the configured hybrid scoring policy

### Requirement: Competitive evidence scores use comparable scoring semantics
The system SHALL use comparable scoring semantics within each competitive evidence selection scope, including all items directly competing in one selection or shortlist decision, and SHALL limit any degraded recomputation to the smallest affected scope.

#### Scenario: Semantic comparisons are available for the competitive scope
- **WHEN** all comparisons needed to select competing evidence in a scope are available
- **THEN** the system selects evidence using the configured hybrid scoring consistently across that scope

#### Scenario: Semantic comparison fails partway through a competitive scope
- **WHEN** semantic comparisons become unavailable for some competing evidence in a selection scope
- **THEN** hybrid and lexical-only scores are not mixed in the same competitive selection comparison unless semantic weight is zero, the affected scope is the competing evidence pool or channel comparison, selection order is independent of request processing order, independent scopes retain valid semantic results, and semantic scores remain available as diagnostics

### Requirement: Item failures do not disable unrelated semantic comparisons
The system SHALL isolate input-level and individual vector failures from unrelated inputs and SHALL reserve run or backend degradation for confirmed systemic failures or exhausted bounded failure budgets.

#### Scenario: One provider vector is malformed
- **WHEN** a provider returns a malformed vector for one input in a batch
- **THEN** the affected result is rejected while valid results for other batch items remain usable and isolated item rejection does not consume the run-scoped backend failure budget

#### Scenario: An empty input is skipped
- **WHEN** an input is empty or otherwise invalid before a provider request is made
- **THEN** the input is skipped without consuming the run-scoped backend failure budget

#### Scenario: A systemic provider failure is confirmed
- **WHEN** backend-wide failure is confirmed or its bounded retry/failure budget is exhausted
- **THEN** the system records run-scoped degradation and stops unnecessary provider requests while independent processing continues lexically

### Requirement: Provider work and duplicate requests are bounded
The system SHALL bound embedding request duration, retries, provider failure budgets, and batch size, honor provider retry delays, and deduplicate concurrent identical uncached requests.

#### Scenario: A transient request fails
- **WHEN** an embedding request fails with a retryable error
- **THEN** the system retries only within the configured timeout and retry budget and respects provider retry delay

#### Scenario: Duplicate uncached inputs are requested concurrently
- **WHEN** concurrent callers request embeddings for the same prepared input and request identity
- **THEN** they share bounded in-flight work instead of issuing duplicate provider requests

#### Scenario: The run failure budget is exhausted
- **WHEN** the configured run or provider failure budget is exhausted
- **THEN** further unnecessary requests are stopped and affected retrieval uses lexical scoring

#### Scenario: A run is cancelled
- **WHEN** a run is cancelled while embedding requests are queued or retrying
- **THEN** queued requests are not dispatched, active requests are cancelled where supported, and no further retries are started

### Requirement: Deterministic test vectors are not semantic production evidence
The system SHALL NOT treat deterministic hash vectors as semantic representations in production retrieval, matching, or ranking evidence.

#### Scenario: Semantic provider is unavailable
- **WHEN** an online or offline semantic backend cannot produce a valid vector
- **THEN** the semantic result is unavailable and lexical-only behavior is used instead of scoring a deterministic hash vector

### Requirement: Similarity retrieval retains requirement provenance
The system SHALL retain associated requirement or comparison identity and evidence identity with semantic matches where those identities are available.

#### Scenario: Evidence matches one requirement strongly
- **WHEN** evidence has a high semantic similarity to one requirement and lower similarity to other requirements
- **THEN** the match retains the identifiers of the evidence and matched requirement and does not imply support for other requirements

#### Scenario: An aggregate or maximum similarity is reported
- **WHEN** a maximum or aggregate semantic score is reported across requirement comparisons
- **THEN** the score retains the identity of its winning requirement or comparison and evidence and does not imply coverage of other requirements

### Requirement: Similarity retrieval does not establish qualification
The system SHALL use embedding similarity only to retrieve or rank potentially relevant evidence and SHALL retain authoritative factual-support assessment before treating a requirement as supported.

#### Scenario: Similar evidence is retrieved
- **WHEN** candidate evidence has high semantic similarity to a job requirement
- **THEN** that similarity may prioritize evidence for assessment but cannot alone mark the qualification as supported

### Requirement: Embedding-dependent artifacts validate effective dependencies before reuse
The system SHALL prevent reuse of derived artifacts whose effective embedding-dependent inputs or semantics are incompatible with the current run while preserving reuse of artifacts independent of the changed embedding contract.

#### Scenario: Embedding-dependent evidence bundle has a stale contract
- **WHEN** a stored evidence bundle has an embedding-dependent fingerprint that differs from the current effective contract or lacks verifiable dependency provenance
- **THEN** the bundle is recomputed rather than reused

#### Scenario: Artifact inputs are independent of embedding contract
- **WHEN** a stored artifact's effective inputs and semantics do not depend on the changed embedding contract
- **THEN** the artifact remains eligible for reuse

#### Scenario: A ranking result has embedding-dependent inputs
- **WHEN** a stored ranking result depends on evidence or ranking inputs derived under an incompatible embedding contract
- **THEN** the ranking result is recomputed, while results with verified compatible effective ranking inputs remain eligible for reuse

#### Scenario: A historical CV exists
- **WHEN** an embedding contract changes after a CV has been generated
- **THEN** the historical CV remains preserved and is not regenerated solely because of the embedding change

### Requirement: Retrieval quality evaluation is representative and bounded
The system SHALL evaluate a compact representative baseline when a configuration is introduced or promoted and SHALL not require exhaustive evaluation of every user-selected supported combination.

#### Scenario: A configuration is introduced or promoted
- **WHEN** a supported configuration is introduced or promoted as a baseline
- **THEN** evaluation covers strong-fit recall, false evidence matches, multilingual retrieval, and incidental similarity using representative fixtures

#### Scenario: A user selects another supported configuration
- **WHEN** a supported configuration has a lower benchmark score than the baseline
- **THEN** the system may inform model selection but does not block user selection or execution of any supported configuration
