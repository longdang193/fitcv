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

#### Scenario: Query and document roles are preserved by every retrieval caller
- **WHEN** shortlist or evidence retrieval creates query and document embeddings under an asymmetric task strategy
- **THEN** each caller supplies the intended role to the embedding request and uses that role in request identity

#### Scenario: Role instructions are applied consistently
- **WHEN** a caller creates a query or document embedding with a configured role instruction
- **THEN** the shared preparation path applies that instruction exactly once before provider validation and generation, and the request identity describes the actual prepared input

#### Scenario: A valid request is already cached
- **WHEN** normalized request text, role, and embedding contract identify a valid cached vector
- **THEN** the vector is returned without provider token counting or another embedding request

#### Scenario: An uncached request is prepared
- **WHEN** no valid vector exists for a request identity
- **THEN** deterministic local preparation is performed before provider token counting where required, any exact remote validation is performed once, and the exact prepared request plus preparation version is represented in cache identity

#### Scenario: Prepared input differs
- **WHEN** the actual prepared text supplied to an embedding provider differs from the text used to create a cached vector key
- **THEN** the vector is not reused for that input

#### Scenario: A valid warm cache entry matches deterministic prepared input
- **WHEN** the same source input, local preparation version, role, and embedding contract produce a valid cached prepared-input identity
- **THEN** the cached vector is returned without remote token counting; an arbitrary character-to-token estimate is not used to justify reuse

#### Scenario: Only the consuming retrieval strategy changes
- **WHEN** a candidate query has the same prepared text, request role, and embedding contract but is consumed by vector-only instead of hybrid retrieval, or vice versa
- **THEN** the compatible query vector remains reusable while retrieval-strategy provenance is evaluated separately

#### Scenario: Candidate query role or embedding contract changes
- **WHEN** the candidate-query role, role instruction, or vector-space contract changes
- **THEN** an incompatible cached candidate-query vector is not reused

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

#### Scenario: A long job summary is prepared
- **WHEN** a job summary exceeds the selected model's input limit
- **THEN** bounded preparation prioritizes title, required skills, seniority, and mandatory qualifications before optional details, records the exact prepared representation, and preserves the original job text for factual assessment

#### Scenario: Minimum and maximum experience are both present
- **WHEN** a job summary contains minimum and maximum years of experience
- **THEN** the prepared representation labels the bounds separately so a range cannot be confused with one exact value

#### Scenario: Optional summary fields exceed the input budget
- **WHEN** a deterministically prepared long job summary exceeds the model limit
- **THEN** optional sections may be removed in a stable order before semantic comparison is rejected, while title and material mandatory qualifications are retained where feasible and original job data remains available for factual assessment

#### Scenario: A material job qualifier cannot fit
- **WHEN** a long job summary cannot retain a material qualification within the model limit
- **THEN** the incomplete summary is not used as a valid semantic comparison and lexical retrieval remains available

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

#### Scenario: A requirement comparison is unavailable for some evidence
- **WHEN** one requirement embedding is unavailable while other comparisons remain valid
- **THEN** the system uses the same valid comparison subset for every item in that channel, or recomputes the full affected channel lexically if a common subset cannot be maintained; it never treats unavailable as zero

#### Scenario: Different channels have different effective scoring modes
- **WHEN** one retrieval channel degrades while other independent channels remain available
- **THEN** each channel applies one consistent scoring policy to all competing items in that channel, records its effective mode when merged, and downstream qualification uses factual support rather than assuming every channel score has identical semantics

#### Scenario: Vector coverage is incomplete for a plain vector shortlist
- **WHEN** the optional legacy plain-vector shortlist strategy has one or more eligible jobs without a valid vector compatible with the candidate query
- **THEN** the full eligible job pool is ranked lexically for the production shortlist instead of allowing a full vector top-N to exclude every missing-vector job, while valid vector results remain available as diagnostics and the vector-only top-N does not consume shortlist capacity first

#### Scenario: Requirement-aware retrieval has a missing vector in one channel
- **WHEN** a candidate or evidence vector is unavailable in one requirement-aware channel
- **THEN** the affected channel applies one consistent scoring policy across its competing evidence, while unaffected channels retain valid semantic results and complete-vector coverage is not required as a pipeline-wide invariant

### Requirement: Effective retrieval diagnostics describe the channels that produced results
The system SHALL report the effective retrieval behavior and avoid substituting one channel for another when the caller requests channel-specific results.

#### Scenario: A hybrid vector channel is unavailable
- **WHEN** hybrid retrieval cannot produce compatible vector results
- **THEN** lexical retrieval runs once as the available channel, the result reports lexical-only effective behavior and its fallback reason, and no lexical rows are counted as vector results

#### Scenario: A caller disables lexical substitution for the vector channel
- **WHEN** a hybrid caller requests vector-channel results with lexical fallback disabled
- **THEN** the vector-channel call returns vector results or an unavailable channel without performing lexical retrieval itself

### Requirement: Item failures do not disable unrelated semantic comparisons
The system SHALL isolate input-level and individual vector failures from unrelated inputs and SHALL reserve run or backend degradation for confirmed systemic failures or exhausted bounded failure budgets.

#### Scenario: One provider vector is malformed
- **WHEN** a provider returns a malformed vector for one input in a batch
- **THEN** the affected result is rejected while valid results for other batch items remain usable and isolated item rejection does not consume the run-scoped backend failure budget

#### Scenario: A provider omits one vector in a multi-input response
- **WHEN** a provider response has fewer vectors than submitted inputs or one item has no vector value
- **THEN** the missing item is classified as malformed; retain other vectors only when their original input association remains unambiguous, and do not mark the backend unavailable solely because of an isolated omission

#### Scenario: A batch cardinality mismatch makes input association ambiguous
- **WHEN** a multi-input response has a cardinality mismatch and provides no stable per-input identities or preserved missing-item position
- **THEN** none of the ambiguously associated vectors are cached or scored, and unresolved inputs may use the existing single-input path within the current failure budget

#### Scenario: An empty input is skipped
- **WHEN** an input is empty or otherwise invalid before a provider request is made
- **THEN** the input is skipped without consuming the run-scoped backend failure budget

#### Scenario: Permanent provider unavailability or budget exhaustion
- **WHEN** an explicit non-retryable provider error occurs or the bounded retry/failure budget is exhausted
- **THEN** the system records run-scoped degradation and stops unnecessary provider requests while independent processing continues lexically

#### Scenario: A permanent provider configuration error occurs
- **WHEN** the provider returns an explicit non-retryable credential or configuration error
- **THEN** provider work is marked unavailable for the current run without retrying each remaining item, while independent work continues lexically

#### Scenario: A transient provider error occurs
- **WHEN** a timeout, connection error, rate limit, or unclassified request error occurs without explicit permanent configuration evidence
- **THEN** it consumes only the existing bounded request/run retry policy and does not establish backend-wide failure by itself

#### Scenario: An ambiguous HTTP 400 response occurs
- **WHEN** a provider returns HTTP 400 without an explicit credential, model, or backend-configuration diagnosis
- **THEN** the failure remains request-scoped and follows the existing bounded failure budget rather than immediately disabling the backend for the run

#### Scenario: A deterministic input rejection repeats within a run
- **WHEN** the same prepared input and embedding contract deterministically exceed a provider input limit
- **THEN** the run may reuse that input-scoped rejection without repeating remote preparation, while transient provider failures are never cached as deterministic outcomes

#### Scenario: A provider preparation request fails
- **WHEN** model-aware input preparation fails because a remote token-count request times out or the provider is unavailable
- **THEN** the failure is classified as request or backend unavailability, contributes to the existing bounded failure policy, and is not reported as an invalid or overlong input

#### Scenario: One transient job embedding request fails
- **WHEN** a job embedding exhausts its per-request retry but the run-level failure budget is not exhausted
- **THEN** that job is marked unavailable and later independent jobs are still attempted

#### Scenario: One candidate-chunk request fails
- **WHEN** embedding a candidate evidence chunk fails while later chunks remain and the run-level failure budget is not exhausted
- **THEN** the failed chunk is unavailable and later independent chunks remain eligible for embedding

### Requirement: Provider callers and supported transports are bounded
The system SHALL bound caller wait duration, retries, provider failure budgets, and batch size, honor provider retry delays, and deduplicate concurrent identical uncached requests. Every supported online backend used for interactive Shortlisting SHALL configure an available finite SDK transport timeout so an expired remote request eventually releases its bounded-executor capacity. A caller deadline alone does not establish that an active request has stopped.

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

#### Scenario: A synchronous multi-input operation is supported
- **WHEN** several unique uncached requests share the same backend, model, dimension, and task role, the backend supports synchronous multi-input embedding, and its response is complete and ordered or carries stable per-input identities
- **THEN** the system may submit a bounded batch, validates response cardinality and each vector independently, and preserves each input-to-vector association

#### Scenario: A provider request reaches its deadline
- **WHEN** a provider call or shared in-flight wait reaches the configured request deadline
- **THEN** the caller stops waiting within that deadline and the configured online transport timeout eventually returns and releases request capacity; cancelling a Python future alone is not treated as terminating an already-running call

#### Scenario: An online backend cannot enforce a transport timeout
- **WHEN** an online backend has no supported finite transport timeout for interactive embedding calls
- **THEN** that backend is reported as unavailable for interactive semantic retrieval and the caller uses lexical retrieval rather than advertising bounded provider capacity

#### Scenario: A local model is cold
- **WHEN** a local model must be loaded before its first embedding
- **THEN** readiness or model-load time is reported separately from the provider request deadline and subsequent inference latency

### Requirement: Embedding availability and assessment state have separate lifecycles
The system SHALL share provider failure state within a Shortlisting run, isolate job-specific assessment state, and reset operational state for later runs. Compatible validated vectors MAY remain reusable through the existing bounded caches across runs.

#### Scenario: Jobs request the same embedding
- **WHEN** multiple jobs in one Shortlisting run request the same valid embedding identity
- **THEN** the run reuses the bounded cached or in-flight vector rather than repeating provider preparation and generation

#### Scenario: A systemic provider outage affects several jobs
- **WHEN** provider failures across jobs exhaust the configured run budget
- **THEN** further provider work is stopped for that run and independent jobs continue with lexical retrieval

#### Scenario: A later Shortlisting run begins
- **WHEN** a new run starts after a prior run used cached vectors or entered backend degradation
- **THEN** the new run gets fresh failure and cancellation state, while compatible validated vectors remain eligible for reuse through existing bounded caches

#### Scenario: A transient provider failure is observed
- **WHEN** an embedding request fails transiently during a run
- **THEN** the failure affects only run-scoped availability and is not stored as a permanent cached vector result

#### Scenario: Independent jobs are processed in either order
- **WHEN** one job has an unavailable semantic comparison and another has valid comparisons in the same channel
- **THEN** processing order does not change the valid job's channel scores, selected evidence, or job-local provenance

#### Scenario: Provider degradation follows successful cached vectors
- **WHEN** the provider becomes unavailable after a compatible validated vector has been cached
- **THEN** the cached vector remains usable without a provider request, and only missing vectors cause the affected competitive scope to apply its consistent fallback policy

#### Scenario: The existing bounded vector cache reaches capacity
- **WHEN** a valid vector is added while the existing bounded cache is at capacity
- **THEN** the cache follows its existing eviction behavior, keeps its configured bound, and does not require a new cache service or cache policy surface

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

#### Scenario: Retrieval mode affects a reusable assessment
- **WHEN** a stored requirement assessment was produced with lexical degradation or a different effective embedding contract
- **THEN** compatibility is checked from requested policy, actual assessment inputs, and embedding contract without contacting the provider, while observed effective mode and degraded channels remain result provenance; incompatible artifacts are recomputed without invalidating unrelated work

#### Scenario: An unchanged successful assessment is reusable
- **WHEN** a previously successful semantic assessment has compatible requested policy, assessment inputs, and embedding contract
- **THEN** the assessment remains eligible for reuse without a provider readiness probe

#### Scenario: A previously degraded assessment may be refreshed
- **WHEN** a previous assessment records temporary provider degradation and the pipeline later runs that assessment again
- **THEN** the result is eligible for targeted refresh, but provider availability is checked only as part of that assessment run and does not force work solely for a reuse check

#### Scenario: An unchanged deterministic lexical assessment is reusable
- **WHEN** an assessment degraded only because of unchanged deterministic input limitations or an empty optional semantic channel
- **THEN** it remains eligible for reuse under a compatible input and embedding contract, without repeating retrieval solely because provenance includes lexical fallback

#### Scenario: A CV Analysis fingerprint contains only semantic-alignment settings
- **WHEN** an embedding-dependent CV Analysis input fingerprint captures semantic-alignment settings but not the complete effective embedding contract
- **THEN** the missing backend/model/revision/dimension/task/role dependency is included where the output depends on embeddings, while independent CV Analysis inputs remain reusable

#### Scenario: An embedding dependency changes
- **WHEN** requested retrieval policy, backend, model revision, dimension, task strategy, or role instruction changes
- **THEN** the compatibility fingerprint changes only for dependent assessments, while unrelated job data and derived artifacts remain eligible for reuse

#### Scenario: Runtime retrieval availability changes
- **WHEN** the effective channel mode or degradation reason differs from a prior assessment while requested policy and embedding contract remain compatible
- **THEN** the new effective mode is recorded as execution provenance and refresh eligibility is decided without contacting a provider solely for the compatibility check

### Requirement: Verified requirement support is independent of compact presentation limits
The system SHALL preserve existing verified, provenance-bearing requirement support when selecting a smaller evidence pool for presentation.

#### Scenario: Verified support is outside a channel's presentation pool
- **WHEN** a canonical evidence item has verified, provenance-bearing support for a requirement but is outside the merged compact retrieval pool
- **THEN** that support remains available to requirement assessment with its evidence and requirement identity, even if the item is not selected for presentation

### Requirement: Reassessment only repeats retrieval when it can add evidence
The system SHALL avoid repeating unchanged retrieval work when reassessing unresolved requirements and SHALL distinguish assessment candidates from presentation limits.

#### Scenario: A retry increases presentation top-k only
- **WHEN** a retry changes only the number of items presented without expanding or changing assessment candidates
- **THEN** the system reuses the existing assessment result rather than repeating identical embedding and scoring work

#### Scenario: A retry can add evidence for unresolved requirements
- **WHEN** additional relevant evidence is available for explicitly unresolved requirements
- **THEN** the system may retrieve or score canonical annotated evidence for those requirements while reusing unchanged vectors and assessments

### Requirement: Retrieval quality evaluation is representative and bounded
The system SHALL evaluate a compact representative baseline when a configuration is introduced or promoted and SHALL not require exhaustive evaluation of every user-selected supported combination.

#### Scenario: A configuration is introduced or promoted
- **WHEN** a supported configuration is introduced or promoted as a baseline
- **THEN** evaluation covers strong-fit recall, false evidence matches, multilingual retrieval, and incidental similarity using representative fixtures

#### Scenario: A user selects another supported configuration
- **WHEN** a supported configuration has a lower benchmark score than the baseline
- **THEN** the system may inform model selection but does not block user selection or execution of any supported configuration

#### Scenario: A benchmark is running
- **WHEN** the semantic retrieval benchmark is performing model loading, embedding, or ranking work
- **THEN** it emits throttled, flushed progress to standard error, keeps standard output valid JSON, and reports cold-start separately from subsequent embedding latency

#### Scenario: The benchmark runs through a subprocess harness
- **WHEN** the maintained benchmark is launched through a subprocess wrapper
- **THEN** the harness streams or inherits child output and makes a progress line observable before the child process exits, without adding an external monitoring service

#### Scenario: Benchmark results are lower than a baseline
- **WHEN** a bounded change-verification benchmark reports a lower score or slower result for a supported configuration
- **THEN** the result informs optimization and follow-up decisions but does not become a runtime gate or block user selection of that supported configuration

#### Scenario: Shortlisting performance is evaluated
- **WHEN** the representative Shortlisting benchmark runs with labeled, non-sensitive fixtures in normal and provider-unavailable conditions
- **THEN** it exercises the active retrieval and assessment path and reports end-to-end latency, time to first assessment, token-count and embedding calls, cache reuse, strong-fit recall, and factual-support regressions; isolated embedding probes are reported separately and are not represented as end-to-end Shortlisting latency evidence

#### Scenario: An optional shadow comparison evaluates another shortlist strategy
- **WHEN** shadow evaluation compares a second shortlist strategy during a run
- **THEN** it uses the active run configuration and changes only the strategy under comparison

### Requirement: Transient reassessment preserves verified factual support
The system SHALL produce equivalent requirement support from the same evidence whether retrieval succeeds on the first attempt or after a transient retrieval retry, including verified responsibility evidence and occurrence filters.

#### Scenario: A transient retrieval failure is followed by successful retrieval
- **WHEN** a job's first evidence retrieval fails transiently and a retry succeeds with verified responsibility support
- **THEN** the resulting factual assessment includes that support under the same occurrence policy as a successful first attempt

### Requirement: Long-input trimming applies only to structured job summaries
The system SHALL remove optional summary fields only when preparing a structured job summary and SHALL preserve ordinary evidence and mandatory qualification text during embedding preparation.

#### Scenario: Ordinary evidence contains a summary-like label
- **WHEN** candidate evidence or a requirement contains text such as `Technology:` or `Preferred skills:`
- **THEN** the text is not parsed as an optional job-summary section or removed from the embedding representation

#### Scenario: A structured job summary exceeds the model limit
- **WHEN** a structured job summary exceeds the supported input limit
- **THEN** optional fields may be removed deterministically while mandatory fields remain intact; if the mandatory content still cannot fit, semantic embedding is unavailable and the existing lexical fallback applies

### Requirement: Verified-support recovery retains scored relevance
The system SHALL retain available retrieval scores and rationales when reconciling duplicate canonical evidence with its scored retrieval representation.

#### Scenario: Canonical and scored evidence share an identity
- **WHEN** verified-support recovery sees the same evidence identity in canonical evidence and the scored retrieval pool
- **THEN** it uses the scored representation for relevance-based selection while preserving canonical factual support and provenance

### Requirement: Definitively degraded channels do not perform discarded provider work
The system SHALL stop initiating semantic requests for a channel once that channel is committed to lexical fallback under the active scoring policy, while allowing independent channels to continue.

#### Scenario: A channel degrades during evidence comparison
- **WHEN** a comparison definitively makes the channel use whole-channel lexical fallback
- **THEN** later evidence items do not trigger additional embedding requests for that channel and independent channels remain eligible for semantic scoring

### Requirement: Effective retrieval diagnostics describe final contributing channels
The system SHALL report effective semantic methods from the final scores that contributed to retrieval or selection, separately from discarded attempts and the requested retrieval policy.

#### Scenario: Successful comparisons are later discarded by fallback
- **WHEN** some semantic comparisons succeed before a channel is replaced by lexical scoring
- **THEN** those discarded comparisons may remain diagnostic data but do not cause the final method to be reported as semantic

### Requirement: Production and audit retrieval collections are disjoint
The system SHALL exclude finally admitted production jobs from audit-only candidate collections after any fallback changes production admission.

#### Scenario: Lexical fallback changes production admission
- **WHEN** incomplete vector coverage causes lexical ranking to replace the vector shortlist
- **THEN** no normalized job URL appears in both the final production collection and audit candidates

### Requirement: Hybrid retrieval diagnostics reflect actual execution
The system SHALL distinguish requested hybrid policy from the effective channels contributing results and SHALL report fallback only when a fallback actually supplies results.

#### Scenario: Hybrid retrieval contributes only lexical results
- **WHEN** the vector channel contributes no results and lexical results supply production candidates
- **THEN** diagnostics identify lexical-only effective execution and the unavailable vector channel

#### Scenario: Lexical substitution is disabled
- **WHEN** the vector channel is unavailable and lexical substitution is disabled
- **THEN** diagnostics do not claim lexical fallback or hybrid results that did not contribute
