# Spec Delta

## Purpose

Ensures myCVs output artifacts reflect the active presentation contract and selected candidate evidence, with replayable source lineage, item-level failure isolation, and render proof bound to exact Markdown content.

## ADDED Requirements

### Requirement: Presentation contract changes invalidate stale output identity
The system MUST include the active myCVs presentation contract revision in visible-output identity and MUST bind each rendered artifact to that revision.

#### Scenario: Presentation revision changes
- **WHEN** a generation is requested with the same semantic inputs but a different presentation contract revision
- **THEN** the result is not treated as an identical visible output and its Markdown is produced under the active revision

#### Scenario: Render proof matches output
- **WHEN** Markdown, presentation revision, or renderer identity changes
- **THEN** any PDF acceptance proof for prior output is invalid and the accepted PDF proof identifies the current Markdown content and renderer configuration

### Requirement: Provider output is persisted as replayable source evidence
After a provider response passes structured-output validation, the system MUST persist the structured provider output before local composition using the existing protected CV artifact lifecycle.

#### Scenario: Persist successful response before composition
- **GIVEN** a validated structured provider response for a generation attempt
- **WHEN** local composition begins
- **THEN** the response is durably associated with its attempt ID, provider-output schema version, content-plan identity, semantic generation-content fingerprint, and content checksum

#### Scenario: Preserve repaired or merged authority
- **GIVEN** generation uses targeted repair or section merging
- **WHEN** provider output is persisted for later replay
- **THEN** saved source data identifies the authoritative effective pre-presentation content and its contributing attempt/selection lineage, without silently overwriting the only recoverable response

#### Scenario: Protect private source data
- **WHEN** provider output is persisted
- **THEN** it uses the existing protected artifact storage boundary and is not copied into public diagnostics, raw HTTP logs, credentials, full prompts, or duplicated profile payloads

### Requirement: Semantic compatibility gates provider-output replay
The system MUST bind saved provider output to semantic generation inputs separately from visible-presentation identity and MUST verify compatibility before composition.

#### Scenario: Presentation-only change
- **GIVEN** saved provider output has a valid semantic fingerprint matching current job, candidate/evidence, authorization, ranking handoff, selected claims, and output schema
- **WHEN** only presentation revision, template, renderer, or current validation policy changes
- **THEN** saved output remains discoverable for replay, current validation runs, and no provider call occurs solely for presentation

#### Scenario: Evidence or handoff changed
- **GIVEN** saved provider output has different evidence content/authorization, candidate/job analysis identity, selected semantic claims, ranking handoff, or incompatible provider-output schema
- **WHEN** replay is requested
- **THEN** replay is unavailable for that item and the old output is not attributed to current evidence

#### Scenario: Fingerprint missing or corrupt
- **GIVEN** a legacy record lacks required source identity or saved provider output is corrupt
- **WHEN** replay is requested
- **THEN** the system returns an explicit item-level replay-unavailable/failure outcome; it does not treat a non-empty fingerprint field as proof, call a provider implicitly, or abort unrelated items

### Requirement: Compatible replay uses current acceptance lifecycle
The system MUST recompose compatible saved output through existing composition, serialization, grounding validation, final-artifact acceptance, and rendering paths.

#### Scenario: Replay saved run without provider call
- **GIVEN** compatible persisted analysis, authoritative structured provider content, and semantic lineage
- **WHEN** replay runs under the active presentation revision
- **THEN** current Markdown is recomposed with zero provider calls, then validated and accepted through the same production lifecycle as fresh output

#### Scenario: Composition replay is not final acceptance
- **GIVEN** deterministic composition succeeds
- **WHEN** current validation or render acceptance fails
- **THEN** replay is not marked accepted; the prior accepted artifact is preserved and an explicit item outcome is stored

#### Scenario: Replay reports effective lineage
- **GIVEN** a ranking handoff is preferred over a generic lineage object
- **WHEN** replay returns its provenance
- **THEN** reported lineage matches the lineage actually used for composition

### Requirement: Item failures do not abort unrelated work
The system MUST isolate item-scoped request, response, persistence, composition, and replay failures from independent pipeline items. The canonical retry policy owns provider-request retry budget; only shared/global failures may abort a stage or run.

#### Scenario: Retry one failed item within canonical budget
- **GIVEN** an item-scoped provider failure classified as retryable by canonical policy
- **WHEN** retry budget remains
- **THEN** only that item retries under the canonical policy and unrelated items continue

#### Scenario: Exhausted item failure
- **GIVEN** an item exhausts its canonical provider retry budget or has a non-retryable item-scoped failure
- **WHEN** other independent items remain
- **THEN** an explicit item-level failure is persisted, no outer retry restarts the exhausted provider request, and independent items continue to completion

#### Scenario: Item failures and terminal stage/run status
- **GIVEN** one or more items failed but independent items completed and item outcomes were persisted
- **WHEN** stage/run completion is aggregated
- **THEN** item failures remain visible without marking the whole stage/run failed solely because of item-scoped failures

#### Scenario: Shared/global failure
- **GIVEN** a shared dependency or storage failure prevents reliable stage execution or persistence of outcomes
- **WHEN** the stage/run evaluates the failure
- **THEN** it may abort with an explicit shared/global failure; it is not misclassified as an item failure

### Requirement: Output projection uses canonical candidate evidence
The system MUST accept and project supported project and certification evidence fields from the canonical candidate-profile contract without inventing facts or discarding source evidence.

#### Scenario: Project description and capability evidence
- **GIVEN** a project has description, business-value, capability, domain, responsibility, or technology evidence
- **WHEN** project content is composed for a job
- **THEN** the description follows the documented evidence precedence and no more than three distinct, grounded, job-relevant capability, method, domain, or technology tags are displayed

#### Scenario: Certificate focus evidence
- **GIVEN** a certification has explicit focus topics or supported typed focus evidence
- **WHEN** certification content is composed
- **THEN** the grounded focus topics are displayed and ordinary unrelated details are not reclassified as focus

#### Scenario: No supported project tags match the job
- **GIVEN** candidate evidence contains no project tag with a relevant match to the job
- **WHEN** project tags are selected
- **THEN** the system uses the defined evidence-based fallback ranking and does not split intact technology names such as `CI/CD`

### Requirement: Artifact provenance supports mismatch diagnosis
Each generated myCVs artifact MUST expose enough non-sensitive provenance to distinguish active code and contract execution from stale reuse or older output.

#### Scenario: Inspect generated artifact lineage
- **WHEN** an operator inspects a generated or replayed artifact
- **THEN** its persisted metadata identifies semantic generation-content fingerprint, provider-output attempt/checksum, presentation revision, Markdown checksum, render-proof checksum, and whether saved generation evidence was reused

### Requirement: Replay and render acceptance cover production paths
The system MUST verify current Markdown and render proof through representative persisted-evidence replay and supported production serialization paths.

#### Scenario: Render current output
- **GIVEN** replayed Markdown passes the active checklist
- **WHEN** the Markdown is rendered through the supported production renderer
- **THEN** the resulting PDF proof is bound to that Markdown and confirms the required one-page A4 constraint
