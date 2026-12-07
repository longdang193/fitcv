# Spec Delta

## Purpose

Define the end-to-end execution and user-facing contract for generating, reviewing, rendering, and downloading job-specific CVs directly from ranked candidates while preserving legacy CV Analysis history and workflow recovery boundaries.

## ADDED Requirements

### Requirement: Ranked candidates flow directly into LangGraph CV generation
The pipeline SHALL pass final eligible ranked run-jobs, enriched job requirements, and attributable candidate evidence directly from Ranking into the LangGraph Researcher–Composer–independent Validator workflow without creating or waiting on a separate CV Analysis stage. Only a valid authoritative ranking handoff may admit a run-job to generation.

#### Scenario: Complete ranking hands off to generation
- **WHEN** a run produces eligible ranked jobs
- **THEN** each eligible run-job receives its matching job context and candidate evidence in LangGraph CV generation
- **AND** the configured ranking order and output limit remain unchanged

#### Scenario: Optional evidence or fit metadata is missing
- **WHEN** evidence retrieval or fit metadata is incomplete but enough verified profile information remains to produce a truthful CV
- **THEN** the pipeline records the gap as diagnostic/advisory
- **AND** does not block generation solely because optional context is absent
- **AND** preserves mandatory factual-integrity gates

#### Scenario: Ranking handoff is invalid
- **WHEN** a ranked run-job has an invalid or incomplete authoritative handoff
- **THEN** the pipeline records the admission failure and does not invoke LangGraph generation for that job
- **AND** positive counts or stage-completion flags alone do not authorize generation

#### Scenario: Authoritative partial ranking admits only valid jobs
- **WHEN** Ranking completes successfully with an authoritative partial result containing eligible and ineligible or invalid run-jobs
- **THEN** only eligible jobs with valid handoffs enter generation, in authoritative ranking order
- **AND** each rejected job retains its own admission outcome without blocking valid jobs

#### Scenario: Ranking fails technically despite positive counts
- **WHEN** Ranking reports a technical failure while stale, partial, or previously computed counts remain positive
- **THEN** those counts do not constitute an authoritative handoff and no affected job enters generation

#### Scenario: Handoff provenance or evidence is mismatched
- **WHEN** a handoff has mismatched run-job/job identity, candidate/profile identity or profile revision provenance, or required evidence that cannot be attributed to the candidate
- **THEN** that job is rejected before LangGraph invocation with an attributable admission failure
- **AND** other independently valid jobs retain their outcomes

#### Scenario: Upstream pipeline preserves ranking semantics
- **WHEN** representative acceptance runs from Enrichment and Screening through CV generation
- **THEN** requirement-aware shortlisting and the existing holistic ranking path preserve their inputs, eligibility decisions, order, and configured output limit
- **AND** only a valid authoritative ranking handoff can admit a run-job to CV generation
- **AND** counts or stage-completion flags alone cannot authorize continuation

#### Scenario: Handoff validation honors the effective ranking limit
- **WHEN** the run's effective `final_top_n` is greater than 15
- **THEN** handoff validation accepts eligible positions through that configured limit, including positions 16 and `final_top_n`
- **AND** rejects positions outside the authoritative ranked result
- **AND** ordinary generation, replay, and compatible legacy callers use the same rank bound

### Requirement: LangGraph rounds and terminal outcomes are deterministic
Each semantic round SHALL consist of one Composer draft, lightweight Markdown checks, and independent Validator review. Technical retries SHALL NOT consume semantic rounds. A valid PASS SHALL terminate revision immediately; unresolved terminal output SHALL remain distinct from accepted canonical output.

#### Scenario: Validator returns actionable material corrections
- **WHEN** validation identifies a material defect and rounds remain
- **THEN** the workflow sends specific actionable feedback to Composer
- **AND** feedback identifies the affected excerpt and available supporting information
- **AND** validates the revised draft before accepting or routing again

#### Scenario: Semantic round limit is applied
- **WHEN** a run uses configured `cv.workflow.max_rounds` or no override is set
- **THEN** it permits at most that many total Composer–Validator rounds (default 3)

#### Scenario: Technical retry occurs
- **WHEN** a provider or infrastructure operation is retried without a new Composer–Validator round
- **THEN** the retry does not increase the semantic round count
- **AND** remains represented in existing diagnostics and checkpoint contracts

#### Scenario: Validator accepts before budget exhaustion
- **WHEN** the Validator returns a valid PASS
- **THEN** the workflow stops semantic revision immediately
- **AND** publishes only the accepted draft through the canonical persistence boundary

#### Scenario: Maximum rounds expire with unresolved defects
- **WHEN** the final permitted round does not pass validation
- **THEN** the workflow preserves the latest completed Markdown, round/attempt identity, validation outcome, and sanitized feedback
- **AND** marks the output review-required rather than accepted
- **AND** does not replace a prior accepted downloadable version

#### Scenario: Repair attempt fails after a usable draft exists
- **WHEN** a repair retry fails after a prior Composer draft completed
- **THEN** the most recent usable draft and its attempt identity remain recoverable with a safe failure category
- **AND** the failed repair output is not treated as complete
- **AND** no unvalidated draft is published as the accepted canonical CV

#### Scenario: Workflow terminates after a completed unresolved draft
- **WHEN** a technical failure, cancellation, or checkpoint boundary ends a run after a Composer draft completed but before acceptance
- **THEN** the latest completed draft, round/attempt identity, validation outcome, and sanitized feedback remain recoverable
- **AND** the draft is not represented as an accepted canonical CV

### Requirement: CV Analysis is deprecated while history remains compatible
Stored CV Analysis identifiers, outcomes, diagnostics, and artifacts SHALL remain readable without rewriting. Compatible historical inputs may continue through canonical LangGraph; incompatible checkpoints SHALL stop with actionable recovery guidance rather than invoke retired CV Analysis execution.

#### Scenario: Historical run contains only analysis output
- **WHEN** a historical run has analysis data but no generated CV artifact
- **THEN** the combined view exposes its analysis status and diagnostics
- **AND** does not invent a generated CV or artifact capability

### Requirement: New-run lifecycle contains only current stages
New-run lifecycle records SHALL contain exactly Enrichment, Screening, Shortlisting, Ranking, and CV Generation. Historical CV Analysis identifiers SHALL be decoded and labeled through read compatibility without being registered as an active stage or created as pending work for a new run.

#### Scenario: New run initializes the active lifecycle
- **WHEN** a new run creates its backend lifecycle records
- **THEN** the records contain Enrichment, Screening, Shortlisting, Ranking, and CV Generation
- **AND** no pending `cv-analysis` row or analysis checkpoint is created

#### Scenario: Historical stage label remains readable
- **WHEN** a stored run contains a `cv-analysis` stage identifier
- **THEN** its historical label, outcome, diagnostics, and artifacts remain readable
- **AND** that compatibility mapping does not add CV Analysis to the active new-run registry

#### Scenario: Historical CV Analysis slice remains in run artifact bundles
- **WHEN** a stored run has a `cv_analysis` stage artifact
- **THEN** its run artifact bundle includes `cv_analysis.json`
- **AND** bundle compatibility does not add CV Analysis to the active execution sequence or create a new lifecycle record

### Requirement: New runs execute LangGraph directly after Ranking
For new runs, Ranking SHALL be the immediate predecessor of LangGraph CV Generation. The executable stage sequence SHALL omit CV Analysis, and generation SHALL require a valid authoritative Ranking handoff.

#### Scenario: New run records the direct transition
- **WHEN** Ranking completes with an eligible, valid handoff
- **THEN** the next executable stage is CV Generation and invokes LangGraph
- **AND** the run creates no CV Analysis stage checkpoint or new-run CV Analysis stage record
- **AND** invalid handoffs fail admission without invoking generation

### Requirement: Generation replay and regeneration share the LangGraph entry path
New-run CV Generation replay from Ranking and manual regeneration SHALL use the same validated LangGraph generation entry path as ordinary new-run execution.

#### Scenario: Generation replay starts from Ranking
- **WHEN** an authorized replay targets CV Generation from a valid new-run Ranking checkpoint
- **THEN** replay reconstructs inputs from the validated ranking handoff and invokes the same LangGraph entry path
- **AND** does not require `cv_analysis_results` or a completed CV Analysis checkpoint

#### Scenario: Manual regeneration uses the canonical generator
- **WHEN** a user requests regeneration for an eligible run-job
- **THEN** the same LangGraph generation entry path and validation contract used by new pipeline runs are invoked
- **AND** existing reservation, version lineage, idempotency, evaluation history, and per-job isolation are preserved

#### Scenario: Legacy replay preserves history without retired execution
- **WHEN** replay, resume, or regeneration targets a stored run whose recorded workflow is legacy
- **THEN** historical records, stage identity, and artifact lineage remain readable
- **AND** a new continuation uses canonical LangGraph only when authoritative Ranking inputs and required provenance are compatible
- **AND** an incompatible or ambiguous checkpoint stops with actionable recovery guidance rather than executing retired CV Analysis or incumbent generation
- **AND** a new generation attempt preserves reservation, version lineage, and idempotency

### Requirement: Historical stage identity remains readable
Historical CV Analysis stage identifiers, persisted records, and failure outcomes SHALL remain decodable without renumbering or rewriting them. New failures SHALL be attributed to the stage that performed the failed operation.

#### Scenario: Legacy checkpoint remains readable
- **WHEN** a historical checkpoint includes CV Analysis state
- **THEN** the system decodes and preserves its stage identity, diagnostics, artifacts, and historical recovery information
- **AND** it continues only through canonical LangGraph when compatible authoritative Ranking inputs and provenance are available
- **AND** otherwise it stops with actionable recovery guidance without executing the retired stage

### Requirement: New-run failures retain operation ownership
For direct Ranking-to-CV Generation runs, failures SHALL be attributed to the stage that performed the failed operation, and one run-job failure SHALL NOT overwrite another run-job outcome.

#### Scenario: Stage execution fails during a direct run
- **WHEN** handoff preparation or CV generation fails for one run-job
- **THEN** the failure is attributed to the stage responsible for the failing operation
- **AND** other run-jobs retain their independent execution and failure outcomes
- **AND** previously persisted legacy failures remain interpretable as recorded

#### Scenario: Multi-job failures retain distinct causes
- **WHEN** a run contains handoff-contract rejection, generation exceptions, renderer-visibility failures, or review-required outcomes across different jobs
- **THEN** every job retains its responsible stage and sanitized stable reason category
- **AND** aggregate counts summarize the separate job outcomes without replacing or conflating their diagnostics
- **AND** an untraced exception or renderer failure remains unresolved until its job record and logs establish the cause

#### Scenario: Materialized run and stage totals reconcile with job outcomes
- **WHEN** a run finalizes with direct-handoff failures, generation failures, and review-required jobs
- **THEN** run and stage summaries count the same terminal run-jobs recorded in authoritative per-job results
- **AND** failed, review-required, passed, and skipped outcomes remain mutually exclusive
- **AND** a handoff or generation failure is not materialized as a passed CV Analysis result for a new direct run
- **AND** review-required jobs are not counted as failed/rejected or omitted from totals

#### Scenario: Direct-route settlement covers empty, partial, retry, and resumed outcomes
- **WHEN** direct-route work settles with zero eligible jobs, ineligible jobs, partial generation failures, a retry, or interruption and resume
- **THEN** the responsible worker records each job's terminal or resumable outcome and the run's terminal state using existing status contracts
- **AND** Ranking owns handoff preparation failures while CV Generation owns generation failures
- **AND** resuming generation does not repeat or rewrite a settled Ranking stage

### Requirement: Generation failures retain safe per-event diagnostics
Generation and renderer failures SHALL retain enough safe per-event evidence to distinguish source category and occurrence through persistence and run artifact projection. User-facing views SHALL NOT expose stack traces, filesystem paths, raw provider output, or private candidate content.

#### Scenario: Similar exceptions occur on separate attempts
- **WHEN** multiple generation attempts raise exceptions of the same class
- **THEN** each persisted failure retains its safe cause/source code, occurrence identity, and attempt count
- **AND** diagnostics do not identify every event only by exception class or a shared class-only hash
- **AND** legacy records lacking the new fields remain readable with conservative unknown values

#### Scenario: Diagnostics are projected to run artifacts
- **WHEN** a run failure summary is exported or presented
- **THEN** safe failure categories and counts remain available for diagnosis
- **AND** restricted trace correlation is preserved where authorized
- **AND** raw traceback, filesystem paths, provider text, and private candidate content remain excluded

### Requirement: Renderer visibility failures have distinct classification
A completed PDF render rejected by visibility verification SHALL retain a visibility-specific status and reason through persistence and artifact projection, distinct from conversion failure or PDF integrity failure.

#### Scenario: PDF visibility verification rejects a completed render
- **WHEN** structured visibility verification fails, including when `render_status=fail` is also present
- **THEN** the outcome is classified as a visibility failure
- **AND** its safe visibility error category remains available to operators
- **AND** missing substantive content continues to fail verification
- **AND** demonstrated harmless punctuation or layout differences are normalized only when they do not conceal missing content

#### Scenario: Non-visibility render failure occurs
- **WHEN** PDF conversion or integrity verification fails before visibility verification
- **THEN** the outcome retains the corresponding conversion or integrity classification
- **AND** it is not mislabeled as a visibility failure

### Requirement: Frontend presents one CV Generation stage
The frontend SHALL display Enrichment, Screening, Shortlisting, Ranking, and CV Generation as its five pipeline stages. It SHALL project CV Analysis and CV Generation into one visible CV Generation stage consistently across navigation, cards, defaults, active indicators, progress, counts, and historical views.

#### Scenario: New run reaches CV generation
- **WHEN** eligible Ranking output is handed to LangGraph generation
- **THEN** the frontend presents the existing single CV Generation stage
- **AND** does not require or wait for a CV Analysis stage

#### Scenario: Historical run contains CV Analysis records
- **WHEN** one or both legacy CV backend stages exist for a historical run
- **THEN** frontend presents one CV Generation stage
- **AND** preserves all per-stage diagnostics and recovery links supported by the existing interface

#### Scenario: Frontend projection covers new and legacy record combinations
- **WHEN** the projection receives generation-only new-run records, partial analysis-only legacy history, complete analysis-plus-generation history, or partially populated records from both stages
- **THEN** it renders one visible CV Generation stage, counts each run-job once, preserves available diagnostics, and exposes only actions supported by that job's records and capabilities

#### Scenario: Combined stage summarizes mixed job outcomes
- **WHEN** CV Analysis or CV Generation jobs have mixed outcomes
- **THEN** the visible stage reflects the authoritative aggregate status and full-population outcome counters defined by the combined-stage requirement
- **AND** each run-job contributes once and diagnostics remain available for jobs without generated artifacts

### Requirement: Combined CV stage aggregates and paginates run-jobs
The combined job list SHALL be the deduplicated union of run-jobs across both CV backend stages, merged before stable sorting, filtering, and pagination, with full-population counters independent of page or filters. Combined stage and bookmark listings SHALL surface partial-source failures, refresh cached projections on stage updates, and avoid silent truncation or unbounded fan-out.

#### Scenario: Aggregate status and counters use all run-jobs
- **WHEN** backend outcomes are projected to the visible CV Generation stage, including while a page or filter is active
- **THEN** the aggregate uses all distinct run-jobs represented by either backend stage, not only displayed rows
- **AND** counters are mutually exclusive: active/queued, accepted with PDF unavailable, accepted with verified PDF, review-required, failed, analysis-only, and skipped
- **AND** status precedence is exhaustive: all-skipped is Skipped; all-active/queued is Running; active/queued mixed with any terminal outcome is Partial; with no active jobs, all-failed is Failed, all-review-required is Review-required, any mixture of failed/review-required with another outcome is Partial, all remaining jobs accepted (with or without verified PDFs) is Completed, all-analysis-only is Completed, and every other mixture is Partial
- **AND** analysis-only jobs retain diagnostics and do not imply a generated CV

#### Scenario: Merged stage pagination is stable and deduplicated
- **WHEN** a run-job appears in both CV backend stages and results span multiple pages with filters or sorting applied
- **THEN** the visible result set contains that run-job once, with its backend stage identities preserved
- **AND** pagination, sorting, and filtering operate over the merged population with stable ordering
- **AND** pagination totals describe the filtered result set, while full-population totals and outcome counters remain unfiltered

#### Scenario: Partial CV stage retrieval fails
- **WHEN** combined CV stage job or bookmark retrieval fails for one underlying backend stage
- **THEN** the UI surfaces an error or explicit incomplete-results state
- **AND** does not silently drop records from the failing stage while presenting the population as complete

#### Scenario: Backend CV stage progress changes while viewing another tab
- **WHEN** backend CV Analysis or CV Generation state or counts change during polling or run actions
- **THEN** cached combined-stage counts and status refresh rather than projecting stale cached population data

#### Scenario: Combined CV listing spans many pages
- **WHEN** combined CV stage jobs or bookmarks exceed a single page, including populations beyond the former 200-page limit
- **THEN** retrieval uses the authoritative backend combined-stage query and pagination where available, avoids redundant per-stage drains, and bounds page-request concurrency
- **AND** full-population counters use authoritative complete-population data and never rely on truncated row retrieval
- **AND** if row retrieval is incomplete or fails, the UI discloses incomplete results and does not present partial counters as authoritative

### Requirement: CV row actions expose scoped artifact formats
CV Generation job rows SHALL keep Bookmark and expose PDF, MD, and ZIP downloads. They SHALL not expose Evidence, CV Review, View CV, or a generic Download CV action in those rows. Existing application-interest behavior SHALL remain unchanged.

#### Scenario: Latest Markdown and verified PDF are available
- **WHEN** a run-job has a latest CV version with valid Markdown and its identity-matched PDF passed required integrity/render verification
- **THEN** MD downloads that version's Markdown
- **AND** PDF downloads that same version's verified PDF

#### Scenario: Accepted Markdown publishes when PDF conversion fails
- **WHEN** a Validator-accepted Markdown version reaches the canonical persistence boundary but its PDF rendering or attachment fails
- **THEN** MD downloads that accepted version independently of PDF success
- **AND** PDF is disabled or reported unavailable for that same version
- **AND** the system does not substitute an older PDF

#### Scenario: Latest Markdown exists but PDF is unavailable
- **WHEN** the published Markdown is valid and PDF rendering/attachment was never successfully completed, or the expected persisted PDF fails integrity verification
- **THEN** MD remains available and PDF is unavailable without substituting an older PDF
- **AND** ZIP may contain Markdown only when no PDF was successfully generated/attached for that version
- **AND** ZIP fails explicitly if a PDF expected from the retained inventory exists but is missing or fails integrity verification

#### Scenario: Review-required drafts are archived independently of publication
- **WHEN** the latest generation attempt is review-required and has retained Composer Markdown but no accepted published version
- **THEN** direct MD/PDF capabilities do not present that draft as a published version, and the UI clearly shows those formats as unavailable
- **AND** ZIP capability and archive membership are derived from retained artifact inventory, independently of published MD/PDF capabilities
- **AND** ZIP does not require the review-required draft to pass the published-PDF lookup
- **AND** ZIP reports an incomplete-archive conflict only when an expected retained artifact is missing or fails integrity verification

#### Scenario: Direct-generation artifacts remain archivable without a CV version
- **WHEN** a run-job has retained generated Markdown or PDF in the generation-artifact ledger but no canonical published CV version
- **THEN** an authorized ZIP request includes those ledger artifacts when their inventory and integrity checks pass
- **AND** the request does not fail as `cv_not_found` solely because no canonical CV version exists
- **AND** it does not include unrelated files or internal workflow snapshots

#### Scenario: Rendered PDF fails visibility proof
- **WHEN** the converter produces a PDF for accepted Markdown but render visibility verification rejects the PDF
- **THEN** the accepted Markdown remains downloadable
- **AND** the unverified PDF is not published and a direct PDF download returns HTTP 404 with `pdf_not_found`
- **AND** the system does not substitute a PDF from another version

#### Scenario: Markdown-native proof covers prose without a structured-prose check
- **WHEN** the configured Markdown-native visibility check validates a generated PDF and a legacy structured-prose dimension does not apply
- **THEN** the proof contract records that dimension as inapplicable and the verifier accepts it only when the Markdown-native check covers the document's substantive visible content
- **AND** the system never fabricates a passing result for a check that did not run
- **AND** required text, record visibility, PDF validity, exact Markdown/PDF identity, and page-fit checks remain enforced

#### Scenario: Markdown formatting is transformed by the renderer
- **WHEN** the canonical Markdown uses supported Pandoc syntax such as definition lists and the converter changes layout, text order, wrapping, or line-break hyphenation
- **THEN** visibility verification compares substantive rendered content without requiring Markdown punctuation or source line order to appear literally in extracted PDF text
- **AND** genuinely missing substantive content still fails verification

#### Scenario: Renderer output is physically inspected before layout changes
- **WHEN** diagnostics indicate possible clipping or visibility failure
- **THEN** the retained PDF is checked for extracted content, page geometry, and visual clipping before any layout adjustment is accepted
- **AND** print-layout changes are verified against long contact fields and multi-column experience rows

#### Scenario: Render-only recovery retries an accepted Markdown version
- **WHEN** an accepted canonical Markdown version has no downloadable PDF because conversion or proof failed
- **THEN** an authorized recovery operation may rerun rendering and proof from that exact persisted Markdown version
- **AND** it does not rerun Ranking, CV-generation agents, or other run-jobs
- **AND** a PDF is attached to the same version identity only after source-aware content proof, PDF integrity, identity, visibility, and page-fit checks pass
- **AND** recovery cannot bypass a failed or inapplicable proof check
- **AND** failure preserves Markdown and safe diagnostics

#### Scenario: Inapplicable structured-prose proof does not hide missing Markdown content
- **WHEN** the structured-prose proof dimension is inapplicable and the Markdown-native proof is missing or fails a substantive content check
- **THEN** the actual PDF proof verifier rejects the PDF and it remains unavailable
- **AND** accepted Markdown remains independently downloadable
- **AND** a positive case with substantive Markdown content covered by the native check may pass without fabricating a structured-prose pass

### Requirement: PDF failures have actionable bounded diagnostics
PDF rendering and proof failures SHALL retain enough sanitized evidence to distinguish conversion, resource, visibility, integrity, identity, and page-fit failures. Diagnostics MUST exclude secrets, private CV/profile content, raw tracebacks, and local paths.

#### Scenario: PDF proof is rejected
- **WHEN** a rendered artifact fails one or more PDF checks
- **THEN** the existing workflow diagnostics identify the renderer/result phase, available page count and geometry, proof component outcomes, and stable safe rejection codes
- **AND** when renderer execution fails before page count is available, diagnostics identify the execution failure and available process exit status rather than claiming page-fit failure solely from the missing count
- **AND** the diagnostic does not collapse a visibility failure into a generic conversion error
- **AND** it does not expose raw subprocess output, credentials, private content, or filesystem paths

#### Scenario: Renderer failure retains actionable safe cause
- **WHEN** the converter exits unsuccessfully or raises during conversion
- **THEN** the existing per-job evidence retains a sanitized failure category, renderer phase, and exit status when available
- **AND** does not imply a specific converter cause or clipping without corresponding per-job evidence
- **AND** excludes raw exception text, stderr, local paths, and candidate/job content

#### Scenario: PDF proof is stale or mismatched
- **WHEN** the current persisted Markdown, PDF bytes, or renderer configuration differs from the existing PDF proof
- **THEN** the PDF capability is unavailable until the existing proof contract is satisfied for those exact artifacts
- **AND** the Markdown capability remains independent

#### Scenario: ZIP is requested for a run-job
- **WHEN** the user downloads ZIP for an authorized run-job
- **THEN** the archive contains retained generated Markdown and PDF artifacts belonging to that run-job's generation attempts and completed rounds, and no internal workflow snapshots
- **AND** excludes candidate source profiles, credentials, settings snapshots, raw prompts, and unrelated debug files
- **AND** historical drafts never retained are not expected and are not reconstructed
- **AND** versions or drafts for which PDF generation was never successfully completed remain exportable as Markdown-only
- **AND** an expected PDF that was previously generated/attached but is now missing or corrupt causes an explicit incomplete-archive error, never silent omission
- **AND** archive assembly resolves files strictly within the canonical run-job artifact root and rejects symlinked or redirected directory components

#### Scenario: Expected ZIP artifact is missing or corrupt
- **WHEN** an expected retained artifact is missing or fails its applicable integrity check
- **THEN** the ZIP request fails with an explicit artifact-integrity or incomplete-archive error
- **AND** the server does not return a successful archive that silently omits that artifact

#### Scenario: No artifact exists for a format
- **WHEN** a requested artifact format is unavailable
- **THEN** only that format is unavailable
- **AND** other available formats and Bookmark remain usable

#### Scenario: Download failure presents a safe actionable error
- **WHEN** a PDF, MD, or ZIP request is offered but the backend rejects or cannot complete it
- **THEN** the UI displays an accessible message using the existing sanitized API error contract
- **AND** it does not discard an available safe error code/message or expose stack traces, filesystem paths, or raw internal diagnostics
- **AND** failure of one format does not disable other formats whose capabilities remain available

### Requirement: Artifact downloads enforce identity and authorization
MD, PDF, and ZIP endpoints SHALL enforce existing run-job authorization and artifact integrity independently of frontend capability flags. ZIP archive collection SHALL enforce canonical run-job artifact-root containment and reject symlinked or redirected directory components. A newer pending, failed, or review-required attempt SHALL NOT replace the published downloadable version.

#### Scenario: Direct download request is unauthorized or stale
- **WHEN** a caller requests an artifact without valid run-job authorization or with mismatched/stale artifact identity
- **THEN** the server rejects the request using existing authorization and integrity boundaries
- **AND** an unverified PDF is never returned even if the UI advertises stale capability data

### Requirement: Completed Composer drafts remain archivable
Before a later Composer round or regeneration replaces a current draft, the system SHALL retain the completed prior Markdown output under its run-job and attempt identity with an expected round inventory and integrity metadata verifiable during archive creation. Intermediate drafts SHALL NOT trigger PDF rendering solely for archive completeness.

#### Scenario: Completed drafts remain available before publication
- **WHEN** Composer completes one or more rounds and the workflow is interrupted before canonical CV publication
- **THEN** every retained completed draft remains available in the scoped archive, including when exactly one draft exists
- **AND** ZIP availability is determined independently from MD/PDF published-version capabilities by the retained artifact inventory
- **AND** retained drafts preserve round inventory and checksum metadata so missing or modified expected drafts fail archive integrity checks

#### Scenario: Previous attempt artifacts were not retained
- **WHEN** a historical attempt has already overwritten an earlier draft
- **THEN** archive output includes only retained files
- **AND** does not claim to reconstruct missing drafts

### Requirement: CV settings reflect effective workflow configuration
The settings interface SHALL expose active CV Generation controls, omit retired analysis/workflow selectors, and default validated `cv.workflow.max_rounds` to 3. New runs use canonical LangGraph without rollback selection. Historical continuation follows the compatibility requirements below.

#### Scenario: User changes maximum rounds
- **WHEN** the user saves a valid maximum-round value
- **THEN** subsequent runs use and snapshot that value
- **AND** already-running workflows retain their original snapshot

#### Scenario: Resume uses compatible run snapshot
- **WHEN** a workflow resumes after settings or production defaults change
- **THEN** it uses the canonical LangGraph workflow with the persisted compatible round-limit and artifact identity
- **AND** it rejects incompatible checkpoints through existing recovery rules instead of silently switching execution paths or invoking retired analysis execution

#### Scenario: Supported workflow configuration is consistent across control planes
- **WHEN** a workflow setting is supported by runtime configuration
- **THEN** the workflow key/surface/owner matrix identifies whether it belongs in canonical config, saved Settings, per-run overrides, or is internal and non-overridable
- **AND** effective values follow the documented canonical-config, saved-settings, then explicit-run-override precedence
- **AND** unknown, invalid, or non-overridable submitted keys fail with an actionable validation error without disabling unrelated SSOT ownership checks
- **AND** stale saved incumbent/disabled values are ignored or normalized and cannot route a new run to legacy execution

#### Scenario: Ordinary new runs use the canonical workflow
- **WHEN** a user starts a run through the normal application entry point without a workflow override
- **THEN** the run snapshot selects LangGraph and the new-run stage sequence proceeds directly from Ranking to CV Generation
- **AND** no runtime workflow-selection or rollback control is required to reach CV Generation

#### Scenario: Pre-snapshot legacy replay preserves history without executing retired analysis
- **WHEN** replay or resume targets a legacy checkpoint created before workflow snapshots existed
- **THEN** persisted Ranking and artifact identity is used to determine whether the attempt can safely continue through canonical LangGraph generation
- **AND** an incompatible or ambiguous checkpoint stops with actionable recovery guidance
- **AND** historical records remain readable without invoking the retired CV Analysis path

#### Scenario: Settings show ranking or shortlisting controls
- **WHEN** a setting does not affect the active scoring/admission method
- **THEN** the UI labels it advanced/inactive or omits it from ordinary controls
- **AND** does not imply it changes final scores or shortlist outcomes

### Requirement: End-to-end generation and artifact behavior are verified
The normal Ranking-to-LangGraph path SHALL remain the canonical new-run behavior. Completion evidence SHALL verify focused route, lifecycle, persistence, rendering, recovery, and download behavior; provider-backed acceptance is evidence for exercised behavior, not a workflow activation gate.

#### Scenario: PDF conversion or attachment never succeeds
- **WHEN** accepted Markdown persists but PDF conversion or attachment never successfully creates a persisted PDF
- **THEN** the failure is recorded against the PDF lifecycle outcome and valid Markdown remains available
- **AND** ZIP includes the Markdown without treating the never-created PDF as missing expected content
- **AND** the run does not report verified PDF success

#### Scenario: Previously persisted PDF later fails archive integrity
- **WHEN** the retained inventory expects a PDF that was generated or attached but the file is missing or corrupt at ZIP time
- **THEN** ZIP fails with an explicit integrity or incomplete-archive error rather than silently omitting the PDF

#### Scenario: Missing artifact evidence does not select a different workflow
- **WHEN** PDF proof or a format download is missing or fails
- **THEN** the missing artifact evidence remains explicitly open and the PDF is not advertised as verified
- **AND** the normal new-run route remains Ranking-to-LangGraph without switching to legacy generation
- **AND** the failure is recorded against the affected artifact and job without invalidating available Markdown or unrelated jobs

#### Scenario: Ranking eligibility gate skips a candidate
- **WHEN** a candidate run-job is skipped before LangGraph admission
- **THEN** sanitized diagnostics record the effective workflow/config snapshot, authoritative Ranking outcome, fit-label presence/value, required-evidence completeness, and stable gate reason
- **AND** the skip is not reported as a LangGraph routing or generation failure
- **AND** provider-backed acceptance stops before further provider usage when no selected job has a valid eligible handoff

#### Scenario: Historical run lacks current workflow or PDF proof metadata
- **WHEN** a historical record predates workflow snapshots or current renderer proof
- **THEN** the record and valid historical Markdown remain readable
- **AND** the system does not invent current workflow provenance or verified PDF capability
- **AND** the current new-run default does not reinterpret existing checkpoints or artifact identities

#### Scenario: Direct downloads enforce format and version identity
- **WHEN** an authorized caller directly requests MD, PDF, or ZIP for a run-job
- **THEN** MD and PDF resolve only to the published version identity and ZIP resolves only to artifacts scoped to that run-job
- **AND** unauthorized requests or mismatched/stale artifact identities are rejected by the backend
- **AND** PDF is never returned without matching integrity/render proof

#### Scenario: Existing live-run evidence is used without broad rerun
- **WHEN** the 30-job live probe already demonstrates the no-override path through Ranking and CV Generation but PDF artifacts fail proof
- **THEN** PDF diagnosis and recovery use its retained diagnostics/artifacts or a focused accepted-Markdown fixture
- **AND** the whole provider-backed batch is not rerun solely to investigate PDF rendering
- **AND** each reported result distinguishes successful Markdown/ZIP access, PDF failure, review-required output, and lifecycle compatibility gaps

### Requirement: Terminal review outcomes do not hold completed batches open
When every job's processing has reached a terminal outcome, `review_required` SHALL remain a per-job unresolved result but SHALL NOT alone require the run to await manual continuation. The system MUST NOT promote a review-required draft or treat processing completion as human approval or submission eligibility.

#### Scenario: All jobs settle with mixed terminal outcomes
- **WHEN** each run-job has completed processing as generated, PDF-failed with available Markdown, review-required, or failed
- **THEN** the run settles as completed with its mixed outcomes and warnings
- **AND** run status and outcome counters make clear that terminal processing does not mean every PDF was delivered or every draft was accepted
- **AND** review-required drafts remain clearly distinct from accepted/published CV versions
- **AND** no unresolved job is silently approved

### Requirement: Accepted Markdown-native versions support render-only recovery
An accepted persisted Markdown version SHALL be eligible for the existing render-only retry when its structured CV representation is absent, provided its exact Markdown identity/checksum and trusted effective renderer configuration are available. Recovery SHALL attach a verified PDF only to that same version and SHALL NOT invoke Ranking, Researcher, Composer, or Validator.

#### Scenario: Retry an accepted version without structured CV JSON
- **WHEN** an accepted Markdown-native version has no structured CV JSON and its persisted Markdown passes identity/checksum checks
- **THEN** render-only retry renders that exact Markdown using the configured trusted renderer
- **AND** a verified PDF becomes available on the same canonical version
- **AND** failed or rejected rendering preserves Markdown and does not attach an unverified PDF
- **AND** no generation agent or upstream ranking/shortlisting stage runs

#### Scenario: Review-required draft is not eligible for accepted-version recovery
- **WHEN** a version is review-required rather than accepted
- **THEN** render-only recovery does not promote or publish it
- **AND** its retained draft remains available only through the existing review/archive behavior

#### Scenario: Other work remains active or resumable
- **WHEN** any job still has active or resumable processing
- **THEN** the run remains nonterminal according to the existing lifecycle contract
- **AND** review-required outcomes for other jobs do not change that job's own state
