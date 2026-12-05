# Spec Delta

## Purpose

Defines a full three-agent LangGraph workflow that uses Markdown as canonical CV content. The workflow runs opt-in while tested through real FitCV jobs; it replaces incumbent CV-analysis/generation orchestration only after practical end-to-end verification succeeds.

## ADDED Requirements

### Requirement: Workflow accepts supported job inputs without changing ranking behavior
The workflow SHALL generate from a persisted ranked job or a manually supplied job-description URL, while treating ranking metadata as advisory context rather than a CV eligibility gate.

#### Scenario: Generate from a persisted ranked job
- **GIVEN** a persisted ranked job and an available canonical candidate profile
- **WHEN** CV generation starts
- **THEN** the workflow uses that job and profile without rerunning upstream ranking

#### Scenario: Generate from a supplied job URL
- **GIVEN** a manually supplied job-description URL and an available canonical candidate profile
- **WHEN** CV generation starts
- **THEN** the workflow retrieves or receives usable job-description content and proceeds without requiring a ranking run

#### Scenario: Missing qualifications do not block a truthful CV
- **GIVEN** the candidate lacks one or more preferred or required job qualifications
- **WHEN** the candidate has other relevant, verified evidence
- **THEN** the workflow may produce a truthful tailored CV and SHALL NOT represent missing qualifications as satisfied

### Requirement: Job research produces a sourced, uncertainty-aware artifact
The workflow SHALL produce a Markdown job-research artifact that separates job facts, hiring priorities, internship classification, application channels, sources, and unresolved uncertainty.

#### Scenario: Optional research fails while original job description remains usable
- **GIVEN** usable original job-description content
- **WHEN** company or alternative-channel research fails
- **THEN** CV composition proceeds with a warning and does not invent research findings

#### Scenario: No usable job description exists
- **GIVEN** neither retrieval nor supplied content yields a usable job description
- **WHEN** job research completes
- **THEN** that job receives an item-level blocker and no CV is composed from invented role details

### Requirement: CV composition emits Markdown as canonical content
The workflow SHALL produce a complete job-specific Markdown CV as the canonical CV content artifact, grounded in the canonical candidate profile and verified evidence, while keeping machine-readable contracts limited to interoperability boundaries.

#### Scenario: Compose grounded Markdown
- **GIVEN** usable job context, canonical candidate facts, verified evidence, and the selected template/checklist
- **WHEN** composition completes
- **THEN** the output is a complete Markdown CV with supported role-specific language and no fabricated facts, placeholders, or embedded audit metadata

#### Scenario: Preserve supported facts without treating fit as authorization
- **GIVEN** a relevant capability supported by candidate evidence but not listed as a job requirement
- **WHEN** the Composer selects CV content
- **THEN** the capability may be included truthfully and SHALL NOT be labeled as a satisfied job requirement unless evidence supports that match

#### Scenario: Use pipeline-selected evidence
- **GIVEN** the pipeline has prepared job-specific verified evidence, an evidence-selection summary, and requirement coverage/gap context
- **WHEN** Composer and Validator run
- **THEN** both receive the same relevant evidence and requirement context in their rendered prompts
- **AND** both receive the evidence-selection summary
- **AND** profile-only information does not silently substitute for selected evidence

#### Scenario: Select for relevance and evidence density
- **GIVEN** pipeline evidence candidates are relevant to the job
- **WHEN** the existing evidence-selection boundary chooses material for the workflow
- **THEN** it considers both job relevance and the amount of credible, supported detail available to express material achievement dimensions
- **AND** it does not prefer thin evidence over similarly relevant richer evidence solely because both match the same requirement
- **AND** it reuses existing evidence preparation without adding a parallel retrieval system

#### Scenario: Do not add a parallel evidence retrieval system
- **GIVEN** the pipeline has already prepared job-specific evidence
- **WHEN** Composer and Validator are invoked
- **THEN** the workflow reuses that evidence rather than introducing a second evidence retrieval subsystem

#### Scenario: Render the actual presentation reference and editorial contract
- **GIVEN** the approved myCVs Markdown example and user-provided editorial requirements are available
- **WHEN** Composer or Validator prompts are rendered
- **THEN** each receives the actual presentation structure and substantive shared requirements, not only a list of section headings
- **AND** requirements cover supported functional title qualifiers, certification Focus, evidence-rich achievement and project narratives, relevance, readability, and ATS discoverability

#### Scenario: Deterministic Markdown checks accept valid frontmatter
- **GIVEN** a complete CV begins with valid YAML frontmatter before its title
- **WHEN** deterministic Markdown checks run
- **THEN** frontmatter does not cause a valid title or required heading check to fail
- **AND** title and required-heading checks inspect Markdown body, not frontmatter values
- **AND** malformed or unterminated frontmatter and genuinely missing required content still fail

#### Scenario: Verify rendered prompt context
- **GIVEN** the canonical profile, selected evidence, evidence-selection summary, requirement context, required sections, source provenance, current draft, check errors, or Validator corrections exist in workflow state
- **WHEN** Composer or Validator invocation is prepared
- **THEN** applicable values appear in the actual rendered request
- **AND** regression tests inspect rendered requests rather than stopping at state dictionaries or mocking prompt rendering

#### Scenario: Include every supported material achievement dimension
- **GIVEN** verified candidate evidence supports relevant contribution, evidence or scale, method or tool, or business or technical impact
- **WHEN** Composer writes Experience or Project content
- **THEN** it SHALL include each material supported dimension in a clear, credible narrative unless another supported fact makes it misleading or redundant
- **AND** it SHALL NOT omit supported detail solely to make the narrative shorter
- **AND** it SHALL NOT invent metrics, responsibilities, methods, or outcomes

#### Scenario: Keep unsupported dimensions truthful
- **GIVEN** one or more achievement dimensions have no supporting candidate evidence
- **WHEN** Composer writes Experience or Project content
- **THEN** it omits only unsupported dimensions and produces a concise truthful narrative from available evidence
- **AND** missing evidence alone is not treated as a content defect

#### Scenario: Compare draft against original evidence
- **GIVEN** Validator receives the draft and original candidate evidence
- **WHEN** it reviews material achievements and projects
- **THEN** it compares each relevant source passage with the draft for supported contribution, evidence or scale, method or tool, and impact
- **AND** it distinguishes unavailable information from a supported dimension omitted during composition
- **AND** each omission correction identifies the affected draft excerpt and the available supporting source detail
- **AND** it does not require every source fact or unsupported dimension

### Requirement: Independent validation controls bounded revision
The workflow SHALL use an independent Validator to assess the current Markdown draft against original sources, deterministic checks, and the supplied checklist. The orchestrator SHALL own final routing; mandatory deterministic failures SHALL take precedence over Validator verdicts. The same Composer SHALL address material corrections within the configured round budget.

#### Scenario: Mandatory failures take routing precedence
- **GIVEN** deterministic checks fail or Validator returns a material correction
- **WHEN** the orchestrator selects the next step
- **THEN** it does not accept the draft and routes correction through the same Composer when budget remains

### Requirement: Editorial revision budget is configurable and bounded
The workflow SHALL use `cv.workflow.max_rounds` as the maximum total Composer-Validator rounds, including initial composition. The default SHALL be three. Stop on valid acceptance; technical retries do not consume rounds. On exhaustion, preserve the latest draft and feedback and return review-required.

#### Scenario: Accept before budget exhaustion
- **GIVEN** Validator accepts a draft and mandatory deterministic checks pass before the configured maximum
- **WHEN** validation completes
- **THEN** the workflow stops without spending remaining rounds

#### Scenario: Exhaust configured budget
- **GIVEN** unresolved material defects remain after the final configured round
- **WHEN** validation completes
- **THEN** the workflow preserves the latest draft and feedback and returns review-required

#### Scenario: Accept a sound draft
- **GIVEN** deterministic checks pass and the independent Validator finds no material defect
- **WHEN** validation returns PASS
- **THEN** the current Markdown draft is eligible for content acceptance without mandatory regeneration

#### Scenario: Revise defects and recover omitted evidence
- **GIVEN** Validator returns actionable corrections for a material defect or important supported evidence omitted from the draft, and rounds remain
- **WHEN** the same Composer revises the existing draft
- **THEN** it corrects defects and incorporates the cited omitted evidence while preserving unaffected supported content
- **AND** Validator evaluates that exact revised draft

#### Scenario: Stop after configured round budget
- **GIVEN** the Validator continues to request revision when the configured total round budget is exhausted
- **WHEN** the final permitted validation completes
- **THEN** the workflow preserves draft and feedback and returns review-required without accepting the draft

#### Scenario: Route contradictory verdicts consistently
- **GIVEN** Validator returns PASS together with material corrections, or returns REVISE without corrections
- **WHEN** the verdict contract is checked
- **THEN** the response is rejected through the existing bounded technical validation retry boundary
- **AND** after that retry is exhausted, the item is recorded as a technical failure, never as accepted or silently downgraded to review-required

#### Scenario: Deterministic errors override semantic verdicts
- **GIVEN** mandatory deterministic errors remain, regardless of Validator verdict
- **WHEN** the orchestrator selects an outcome
- **THEN** it routes correctable errors to the same Composer when rounds remain, otherwise preserves the draft as review-required
- **AND** it accepts only when mandatory checks pass and Validator returns PASS without material corrections

#### Scenario: Mandatory-check failure cannot be overridden by Validator PASS
- **GIVEN** one or more mandatory deterministic checks fail
- **WHEN** Validator returns PASS or another verdict
- **THEN** the orchestrator does not accept or render the draft as accepted; it routes correctable content to the Composer within the revision budget or preserves the item for review

#### Scenario: Required sections are checked deterministically
- **GIVEN** configured mandatory CV sections apply to the candidate and supporting evidence
- **WHEN** deterministic checks run
- **THEN** each applicable mandatory section is verified in the Markdown and missing sections are reported as mandatory errors
- **AND** optional sections without supporting evidence remain optional

#### Scenario: Composer receives mandatory revision reasons
- **GIVEN** deterministic checks or Validator identify corrections
- **WHEN** the bounded revision runs
- **THEN** the same Composer receives both check errors and Validator corrections
- **AND** must address those reasons without discarding still-valid content

#### Scenario: Contradictory or uncertain verdict routes safely
- **GIVEN** an irreconcilable verdict conflict or material uncertainty remains after applicable deterministic corrections
- **WHEN** the orchestrator selects an outcome
- **THEN** it preserves the latest draft as review-required rather than silently accepting it

#### Scenario: Correctable deterministic failure is not an irreconcilable verdict conflict
- **GIVEN** a deterministic check fails and Validator returns PASS
- **WHEN** the failure is correctable and revision budget remains
- **THEN** the orchestrator routes the failure to the same Composer for bounded correction
- **AND** it preserves the draft for review if the failure remains after budget exhaustion

#### Scenario: Preserve unresolved or exhausted draft for review
- **GIVEN** material uncertainty remains or the bounded revision budget is exhausted
- **WHEN** validation cannot return an acceptable PASS
- **THEN** the latest draft is retained as review-required and is not silently accepted

#### Scenario: Validator fails or returns malformed output
- **GIVEN** the Validator returns malformed output
- **WHEN** the graph routes the result
- **THEN** the workflow fails closed to review-required or an explicit item-level failure and never treats the draft as accepted
- **AND** malformed verdict values or a `REVISE` verdict without corrections use the existing bounded technical retry before graph routing

#### Scenario: Technical retry does not consume editorial revision budget
- **GIVEN** a graph node fails due to a retryable technical error
- **WHEN** the existing runtime retries or resumes that node
- **THEN** technical attempts use existing retry policy and do not increment the Composer's editorial revision count

#### Scenario: Technical failure remains distinct from editorial review
- **GIVEN** a non-retryable agent or infrastructure failure occurs
- **WHEN** the item outcome is persisted
- **THEN** the item records technical failure separately from PASS, REVISE, or review-required editorial outcome

### Requirement: Deterministic checks and rendering remain authoritative at their boundaries
The workflow SHALL run lightweight deterministic content checks before independent validation and SHALL preserve existing PDF page-fit, renderer-identity, and artifact-integrity acceptance contracts after Markdown content acceptance.

#### Scenario: Invalid Markdown fails before PDF rendering
- **GIVEN** Markdown fails a required deterministic content or structural check
- **WHEN** the workflow reaches the rendering boundary
- **THEN** invalid content is not submitted for PDF acceptance and its diagnostic is retained

#### Scenario: PDF rendering fails after valid Markdown
- **GIVEN** content-valid Markdown and a failed PDF render or page-fit check
- **WHEN** artifact outcomes are persisted
- **THEN** valid Markdown remains available, PDF failure is recorded separately, and the Markdown is not overwritten or invalidated

#### Scenario: Accepted Markdown with failed PDF is not end-to-end success
- **GIVEN** Validator accepts Markdown but rendering or page-fit fails
- **WHEN** the pipeline settles and persists the generation result
- **THEN** content status remains accepted, PDF status records failure, and canonical end-to-end status is `pdf_failed`
- **AND** the CV version retains exact Markdown for recovery or retry without rerunning composition

#### Scenario: Markdown-native result reaches canonical persistence
- **GIVEN** LangGraph is the selected generation path and produces a Markdown draft
- **WHEN** the pipeline settles a review-required, PDF-failed, or accepted outcome
- **THEN** the exact Markdown is persisted and exposed through existing CV-version consumers without synthesizing structured CV content

#### Scenario: Render proof matches exact content and renderer
- **GIVEN** PDF acceptance proof is reused
- **WHEN** the workflow checks its compatibility
- **THEN** proof matches the exact Markdown checksum, renderer configuration, and valid PDF artifact integrity

### Requirement: Workflow modes isolate test runs and select one production orchestrator
The workflow SHALL use `cv.workflow.mode`: `incumbent` by default, `test` for isolated opt-in runs, and `production` for sole LangGraph orchestration. Legacy `cv.workflow.enabled: true` SHALL mean `test`. Test mode SHALL not mutate incumbent-managed outputs or retry/checkpoint state.

#### Scenario: Run workflow without affecting incumbent outputs
- **GIVEN** `cv.workflow.mode` is `test`
- **WHEN** the opt-in workflow runs for a job
- **THEN** it writes isolated candidate artifacts and incumbent generation remains selected

#### Scenario: Select LangGraph as production orchestrator
- **GIVEN** `cv.workflow.mode` is `production`
- **WHEN** the pipeline generates a CV
- **THEN** LangGraph is the only generation orchestrator and its Markdown-native result enters canonical settlement without synthesizing structured CV data

### Requirement: Validate workflow with representative real FitCV inputs
Testing SHALL use existing quality, artifact, and operational checks; it SHALL NOT require a frozen benchmark corpus or formal promotion framework.

#### Scenario: Verify workflow using existing project checks
- **GIVEN** representative FitCV profile and job inputs
- **WHEN** the workflow is evaluated
- **THEN** existing quality, artifact, and operational checks provide verification evidence

### Requirement: Production replacement depends on successful verification
Production routing SHALL switch to LangGraph only after achievement-quality requirements, semantic regressions, authorized-regeneration behavior, representative real-job factual review, canonical persistence, and successful PDF presentation/proof verification pass. If any verification fails, incumbent SHALL remain default while demonstrated defects are fixed.

#### Scenario: Keep incumbent active when verification fails
- **GIVEN** real-job or integration verification finds a material unresolved defect
- **WHEN** production disposition is determined
- **THEN** incumbent remains default and findings identify the defect to resolve

#### Scenario: Replace incumbent after successful end-to-end verification
- **GIVEN** all achievement-quality, semantic-regression, reuse, representative real-job, PDF-presentation/proof, and required integration checks pass
- **WHEN** production routing is changed
- **THEN** LangGraph becomes the single CV-analysis/generation orchestration while ranking, canonical evidence, persistence, rendering, and historical artifact access remain supported

#### Scenario: Roll back without losing artifacts
- **GIVEN** the cutover causes a production regression
- **WHEN** rollback is invoked
- **THEN** production routing can return to incumbent without deleting or rewriting historical Markdown, PDF, ranking, or analysis artifacts

### Requirement: Per-job failure and resume remain isolated
The workflow SHALL reuse existing durable artifact and lifecycle persistence, checkpoint execution only as needed for per-job resume, retain item-level diagnostics, and avoid rerunning successful siblings when another job fails or resumes. Checkpoints SHALL not duplicate authoritative artifact or lifecycle records.

#### Scenario: Resume compatible completed work
- **GIVEN** a job has compatible persisted research or generation artifacts and matching input and prompt identities
- **WHEN** the run resumes
- **THEN** compatible artifacts are reused and only missing or incompatible descendants execute

#### Scenario: Authorized improvement bypasses terminal CV reuse
- **GIVEN** a user explicitly authorizes improvement or regeneration for a job whose compatible terminal CV or verdict would otherwise be reused
- **WHEN** the workflow resumes or starts that authorized improvement
- **THEN** it bypasses reuse of the terminal generated CV and terminal verdict and runs composition and validation again
- **AND** it reuses compatible job research, candidate evidence preparation, and other successful intermediates where safe
- **AND** it does not invalidate unrelated upstream artifacts or trigger a replacement run without that authorization

#### Scenario: Resume after Validator failure
- **GIVEN** Researcher and Composer completed successfully but Validator failed technically
- **WHEN** the same job resumes with unchanged compatible inputs
- **THEN** persisted research and Markdown are reused and Validator resumes without repeating successful agent calls

#### Scenario: Reject stale or incomplete artifact reuse
- **GIVEN** title, evidence, prompt, model route, required-section policy, renderer identity, Markdown checksum, PDF, or terminal outcome differs or fails integrity checks
- **WHEN** the workflow considers reusing artifacts or PDF proof
- **THEN** incompatible content and render proof are not accepted as reusable
- **AND** only affected workflow descendants rerun

#### Scenario: Fingerprint every output-affecting input
- **GIVEN** job title, selected evidence, prompt content, model route, required-section policy, or renderer identity can affect output or render proof
- **WHEN** workflow computes artifact reuse identity
- **THEN** the compatibility fingerprint includes those values alongside job identity, description, candidate profile, and revision policy

#### Scenario: Persist completed agent work before downstream failure
- **GIVEN** Researcher and Composer succeed before Validator or infrastructure fails
- **WHEN** the workflow records progress
- **THEN** completed research and Markdown artifacts remain durable or checkpointed for resume without repeating successful LLM calls

#### Scenario: Preserve diagnostic provenance
- **GIVEN** Researcher falls back to original JD and Validator returns warnings or corrections
- **WHEN** workflow artifacts and manifest are persisted
- **THEN** research degradation warnings remain visible, final corrections and check errors are retained, and later warnings do not replace earlier diagnostics

#### Scenario: One job fails in a batch
- **GIVEN** one job's research, composition, or validation fails
- **WHEN** a batch continues
- **THEN** that job records its own failure or review-required state while successful sibling outputs remain unchanged
