# Spec Delta

## Purpose

Defines the normal end-to-end path from ranked jobs through truthful, validated CV generation and artifact access, while keeping the five-stage interface and readable historical records.

## ADDED Requirements

### Requirement: Final ranked jobs flow directly to CV Generation
New and continued runs SHALL pass final authoritative ranked run-jobs directly to CV Generation without a separate CV Analysis stage or a second fit/readiness gate.

#### Scenario: Normal Ranking completes
- **WHEN** Ranking produces a final ranked output and essential job/profile inputs are available
- **THEN** each run-job in that output proceeds to CV Generation in the authoritative order
- **AND** no CV Analysis stage record or checkpoint is required or created

#### Scenario: Fit or optional evidence metadata is weak or absent
- **WHEN** a final ranked job has a weak-fit label, qualification gap, or missing optional research/evidence
- **THEN** generation proceeds when essential inputs and truthful profile evidence remain
- **AND** the gap is advisory and does not create a second admission decision

#### Scenario: Essential input or identity validation fails
- **WHEN** a ranked job lacks a usable job description or candidate profile, or run-job, job, profile, revision, or attributable evidence identities do not match
- **THEN** that job receives a specific failure outcome before generation
- **AND** independently valid jobs continue without fabricated evidence

#### Scenario: Ranking is not authoritative
- **WHEN** Ranking fails or produces no authoritative final ranked output
- **THEN** stale counts, fit metadata, and prior CV Analysis records do not authorize new generation
- **AND** no job is submitted to CV Generation from that failed Ranking result

### Requirement: LangGraph is the sole normal CV generation workflow
Ordinary application runs SHALL use the LangGraph Researcher, Composer, and independent Validator workflow without a workflow mode or enablement selector.

#### Scenario: New run uses normal settings
- **WHEN** a user starts a run through the normal application entry point without special workflow overrides
- **THEN** the run proceeds from Ranking to LangGraph CV Generation
- **AND** no incumbent, test, production, or disabled setting selects another generation path

#### Scenario: Obsolete workflow settings are present
- **WHEN** saved settings or historical configuration contain retired workflow mode or enablement values
- **THEN** those values are ignored or normalized without blocking application startup or selecting obsolete execution
- **AND** invalid values for still-supported settings remain actionable validation errors

#### Scenario: User configures the revision budget
- **WHEN** a user supplies a valid `cv.workflow.max_rounds` value or leaves it unset
- **THEN** generation allows at most that many Composer–Validator rounds, defaulting to three
- **AND** a valid Validator PASS ends revision early

### Requirement: CV analysis responsibilities are internal to generation
The generation workflow SHALL prepare job context and candidate evidence internally, reusing existing retrieval utilities and preserving factual grounding.

#### Scenario: Evidence retrieval finds no optional match
- **WHEN** retrieval returns no optional evidence for a requirement
- **THEN** composition may use only verified canonical profile evidence
- **AND** missing qualifications are represented truthfully as gaps rather than invented claims

#### Scenario: Research or validation identifies a gap
- **WHEN** the Researcher, Composer, or Validator identifies a requirement/evidence gap
- **THEN** that information informs truthful composition, validation feedback, or an advisory outcome inside CV Generation
- **AND** it does not create a separately scheduled analysis stage

### Requirement: Historical CV Analysis records remain readable
Historical CV Analysis records, identifiers, diagnostics, and artifacts SHALL remain available with their original identities and SHALL NOT be rewritten as new CV Generation records.

#### Scenario: Historical run is viewed
- **WHEN** a stored run contains partial or complete CV Analysis history
- **THEN** its historical records and diagnostics remain readable with their original identities
- **AND** the interface projects one CV Generation stage without implying that analysis history is a generated CV

#### Scenario: Historical run continues with the current workflow
- **WHEN** a user continues an older run and compatible authoritative ranked jobs and evidence are available
- **THEN** a new generation attempt uses the current LangGraph workflow and records its effective configuration
- **AND** compatible inputs are reused while only missing or incompatible generation context is prepared again

#### Scenario: Historical intermediate inputs are incompatible
- **WHEN** a stored run lacks compatible ranked inputs or required provenance for a new attempt
- **THEN** the affected attempt stops with actionable item-level recovery information
- **AND** historical records and artifacts remain unchanged

### Requirement: The interface presents five pipeline stages
The interface SHALL present Enrichment, Screening, Shortlisting, Ranking, and CV Generation as the pipeline stages for new and historical runs.

#### Scenario: New generation records have no analysis records
- **WHEN** a new run contains CV Generation records and no CV Analysis records
- **THEN** one CV Generation stage displays the generation status, counts, diagnostics, and supported actions

#### Scenario: Historical analysis records are projected
- **WHEN** a historical run contains CV Analysis records, with or without CV Generation records
- **THEN** the interface presents one CV Generation stage while preserving historical identities, diagnostics, and artifact access
- **AND** each run-job contributes once to displayed totals

### Requirement: CV Generation offers independent artifact actions
CV Generation rows SHALL retain Bookmark and offer PDF, MD, and ZIP actions for the selected run-job; unavailable formats SHALL NOT disable other available actions.

#### Scenario: Accepted Markdown and verified PDF exist
- **WHEN** a run-job has accepted Markdown and an identity-matched PDF with valid integrity and render proof
- **THEN** MD and PDF download that same CV version and ZIP contains only retained artifacts for that run-job

#### Scenario: PDF conversion or proof fails
- **WHEN** accepted Markdown persists but PDF conversion or verification fails
- **THEN** MD remains available, PDF is unavailable, and the failure is reported without substituting an older PDF

#### Scenario: One job or artifact action fails
- **WHEN** one run-job or one artifact format fails
- **THEN** independent jobs and other available artifact actions remain usable
- **AND** downloads remain authorized and scoped to the selected run-job and retained artifact identities

### Requirement: Settings expose only active generation controls
New-run settings SHALL expose supported generation controls and SHALL omit retired CV Analysis controls and internal workflow-selection switches.

#### Scenario: Settings are viewed or saved
- **WHEN** a user views or saves pipeline settings
- **THEN** CV Generation exposes the supported maximum-round setting with default three
- **AND** retired analysis concurrency/reuse and workflow mode/enablement controls are absent
- **AND** invalid supported values produce actionable errors
