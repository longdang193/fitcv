# Spec: CV Artifact Finalization

## Purpose

Keep the latest usable CV document available while reporting content quality, derived-artifact status, and workflow completion independently.

## ADDED Requirements

### Requirement: Markdown is the canonical finalized CV

The system SHALL treat the latest usable finalized Markdown as the canonical CV version and persist it before PDF conversion. A Validator PASS, successful rendering, or one-page proof SHALL NOT be a prerequisite for persisting or downloading usable Markdown.

#### Scenario: Validator passes

- **WHEN** the Validator returns PASS
- **THEN** the system immediately terminates editorial iteration and finalizes the current usable Markdown with validated quality status

#### Scenario: PDF conversion fails after Markdown finalization

- **WHEN** a usable Markdown version is finalized and PDF conversion fails or is interrupted
- **THEN** the finalized Markdown and checksum remain persisted and downloadable, with PDF status reported independently

#### Scenario: A later Composer attempt fails after a usable draft exists
- **WHEN** a later Composer attempt fails after the current run has already produced a usable draft
- **THEN** the system finalizes and persists the retained draft with only the validation status and feedback that apply to that draft, then attempts PDF conversion; it reports generation failure only when no usable draft exists

### Requirement: Usable Markdown has composed CV content

The system SHALL determine usability from the composed CV body before adding the informational Validator comment. Usable Markdown MUST contain non-whitespace CV content; this minimum availability check SHALL NOT become a content-quality acceptance gate.

#### Scenario: Empty or comment-only output is produced
- **WHEN** composition produces no non-whitespace CV body before FitCV appends the Validator comment
- **THEN** the output is not treated as a usable canonical CV and the run reports generation failure if no earlier usable draft exists

### Requirement: Normal generation preserves upstream role sequence

The normal CV generation entry SHALL preserve Ranking Final Top N -> Researcher -> Composer -> independent Validator without altering those upstream roles or inserting another stage.

#### Scenario: Normal generation begins from Ranking output
- **WHEN** the normal CV generation flow starts
- **THEN** Researcher receives Ranking's final Top N, Composer follows Researcher, and the independent Validator assesses Composer output

### Requirement: Editorial and technical retry budgets remain distinct

The system SHALL use the existing `cv.workflow.max_rounds` as the total number of Composer–Validator rounds, including initial composition. Validator technical retries SHALL remain separate and SHALL NOT create another editorial round.

#### Scenario: An editorial round begins

- **WHEN** CV generation starts with an editorial budget configured
- **THEN** the initial composition and its Validator assessment count as the first Composer–Validator round

#### Scenario: Validator requests another revision

- **WHEN** the Validator returns REVISE and an editorial round remains
- **THEN** the system starts the next Composer–Validator round within the existing budget

#### Scenario: Validator explicitly requests manual review

- **WHEN** the Validator returns REVIEW_REQUIRED
- **THEN** the system marks the usable Markdown review required and finalizes without starting another editorial round

#### Scenario: Editorial budget ends after REVISE

- **WHEN** all configured `cv.workflow.max_rounds` Composer–Validator rounds end with a completed REVISE verdict and usable Markdown exists
- **THEN** the system persists the latest usable Markdown as review required, records budget exhaustion as normal completion, and does not start another editorial round

#### Scenario: Validator technical retries are exhausted

- **WHEN** the Validator exhausts technical retries without a verdict for the current usable Markdown
- **THEN** the system terminates validation and persists that Markdown as not validated, even if the failure occurs during the final configured editorial round

#### Scenario: A subsequent generation attempt fails

- **WHEN** a later attempt fails without producing replacement usable Markdown
- **THEN** the latest earlier usable version remains available with its actual validation status; if no usable Markdown exists, generation is reported failed and available diagnostics are retained

### Requirement: Final feedback is an optional informational Markdown annotation

The system SHALL append available final Validator feedback as a safely escaped HTML comment before computing the Markdown checksum. This deterministic step SHALL make no additional model call and SHALL NOT gate persistence or download.

#### Scenario: Feedback is available for the retained document

- **WHEN** final Validator feedback pertains to the retained Markdown
- **THEN** the comment identifies final verdict and quality status, and includes rounds, budget, termination reason, unresolved issues, and suggested corrections when available; the checksum covers the appended comment and no prompts, credentials, private traces, or unnecessary personal data are exposed

#### Scenario: Feedback is missing, incomplete, unsafe, or for another draft

- **WHEN** feedback cannot be generated, lacks fields, contains HTML comment delimiters, or concerns a different draft
- **THEN** finalization continues; available text is escaped safely, omitted fields remain absent, and draft-mismatched feedback is identified as such rather than attributed to the retained document

#### Scenario: Renderer receives annotated Markdown

- **WHEN** the finalized Markdown is rendered
- **THEN** the renderer receives the exact checksummed Markdown version and the HTML comment does not appear in visible PDF content

### Requirement: PDF is a derived artifact independent of content verdict

The system SHALL render the exact persisted Markdown regardless of Validator verdict and associate a readable, checksum-verified PDF with that same CV version. PDF availability SHALL depend on the PDF bytes and their association with the canonical Markdown, not on Validator agreement or generation status alone. One-page A4 is the normal layout target; readable multipage output and non-critical layout deviations remain available.

#### Scenario: Review-required document renders successfully

- **WHEN** Markdown is review required or not validated and conversion yields a readable, integrity-checked PDF for that Markdown version
- **THEN** both artifacts are downloadable with quality status clearly labeled

#### Scenario: PDF conversion fails

- **WHEN** PDF conversion or basic PDF integrity fails
- **THEN** canonical Markdown and its checksum remain unchanged and downloadable, and PDF status is reported independently

#### Scenario: PDF-only recovery runs

- **WHEN** a persisted Markdown version lacks a usable PDF and recovery is requested
- **THEN** the renderer retries that exact Markdown using an output location whose PDF bytes remain accessible through attachment, then attaches a successful PDF to the same version without invoking Researcher, Composer, Validator, Ranking, or Shortlisting

#### Scenario: Historical render configuration is missing

- **WHEN** persisted Markdown is available for PDF recovery but its historical render configuration snapshot is unavailable
- **THEN** recovery uses the currently configured compatible myCVs renderer and records the renderer configuration actually used without regenerating the Markdown

#### Scenario: Production artifact paths are relative

- **WHEN** the pipeline supplies a relative artifact directory and the renderer produces a PDF there
- **THEN** the PDF is located once, its bytes and checksum are retained, and it is attached to the same canonical Markdown version without duplicating the directory path

#### Scenario: PDF bytes exist under a failed generation status

- **WHEN** a version has `generation_status=pdf_failed` but its PDF status, bytes, checksum, readability, and Markdown-version association verify successfully
- **THEN** the PDF remains downloadable and the reported quality and PDF statuses reflect their independent facts

#### Scenario: One-page layout cannot be achieved

- **WHEN** a readable PDF requires more than one A4 page
- **THEN** the PDF remains available and page-count deviation is advisory rather than a conversion failure

#### Scenario: Optional visibility or reference checks are unavailable

- **WHEN** PDF conversion succeeds but optional text-extraction, content-visibility, content-equivalence, or reference-layout checks are unavailable or fail
- **THEN** those checks do not change successful conversion or artifact availability

#### Scenario: Renderer conversion fails

- **WHEN** the converter fails before producing a usable PDF
- **THEN** Markdown remains available and existing diagnostics record a bounded, sanitized cause when the converter provides one

### Requirement: Every finalized Markdown has a recoverable PDF attempt

Every usable finalized Markdown version SHALL have a PDF conversion attempt regardless of quality status. The system SHALL durably record conversion as pending before invoking the renderer and make an interrupted pending conversion resumable using PDF-only recovery. A CV job MUST NOT be reported settled while its initial conversion remains pending; it settles after conversion is recorded as generated or failed.

#### Scenario: Initial PDF conversion is interrupted before invocation
- **WHEN** execution stops after canonical Markdown and pending PDF state are persisted but before the renderer is invoked
- **THEN** the pending conversion remains durable and recoverable through PDF-only recovery using that exact Markdown, without invoking upstream stages, and the CV job is not reported settled before the attempt is recorded

### Requirement: Artifact downloads reflect available bytes and quality status

The system SHALL offer MD, PDF, and ZIP downloads when the corresponding artifact bytes exist and pass basic integrity and version-association checks, independently of Validator agreement or a stale generation-status value. Filenames and UI SHALL distinguish validated, review-required, not-validated, PDF-failed, and generation-failed outcomes. ZIP SHALL contain only retained artifacts for the associated CV version.

#### Scenario: Review-required or unvalidated artifacts are available

- **WHEN** usable Markdown and optionally a valid associated PDF exist with review-required or not-validated quality
- **THEN** available MD/PDF/ZIP downloads remain enabled and filenames/UI disclose the status without adding warning text to recruiter-facing CV content

#### Scenario: Artifact is absent or mismatched

- **WHEN** bytes are absent, corrupt, or associated with another Markdown version
- **THEN** that artifact is not offered as available for this version

#### Scenario: PDF conversion fails but Markdown is available
- **WHEN** a usable Markdown version is retained and its PDF conversion fails
- **THEN** MD and ZIP downloads are available, and the ZIP contains that version's Markdown

#### Scenario: Initial PDF conversion succeeds
- **WHEN** a valid PDF is attached to a canonical Markdown version
- **THEN** MD, PDF, and ZIP downloads are available, and the ZIP contains both artifacts for that version

#### Scenario: PDF-only retry succeeds
- **WHEN** PDF-only recovery attaches a valid PDF to a version that already has a Markdown-only ZIP
- **THEN** the ZIP for that same version is refreshed to contain both the canonical Markdown and associated PDF

#### Scenario: Stored PDF status conflicts with generation status

- **WHEN** a stored PDF passes byte-integrity and version-association checks but legacy generation status says `pdf_failed`
- **THEN** the PDF endpoint and capability projection agree that the PDF is available, without changing the CV's actual content-quality status

### Requirement: Independent CV outcomes settle the run

The system SHALL keep content quality, PDF status, and run status distinct. Budget exhaustion, review-required results, not-validated results, and isolated item failures SHALL not leave a batch awaiting manual continuation after independent jobs have settled.

#### Scenario: Mixed batch outcomes finish

- **WHEN** a batch contains successful, review-required, PDF-failed, or generation-failed CV items and every independent job has settled
- **THEN** the run completes with per-item statuses and available artifacts preserved
