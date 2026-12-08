# Spec: CV Artifact Finalization

## Purpose

Keep the latest usable CV document available while reporting content quality, derived-artifact status, and workflow completion independently.

## ADDED Requirements

### Requirement: Markdown is the canonical finalized CV

The system SHALL treat the latest usable finalized Markdown as the canonical CV version. A Validator PASS, PDF conversion, or one-page proof SHALL NOT be a prerequisite for persisting or downloading usable Markdown.

#### Scenario: Validator passes

- **WHEN** the Validator returns PASS
- **THEN** the system immediately terminates editorial iteration and finalizes the current usable Markdown with validated quality status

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

The system SHALL render finalized Markdown regardless of Validator verdict and associate a technically valid PDF with that same CV version. PDF availability SHALL require successful conversion, basic readability, checksum, and version association; one-page A4 is the normal layout target, with non-critical deviations advisory.

#### Scenario: Review-required document renders successfully

- **WHEN** Markdown is review required or not validated and conversion yields a readable, integrity-checked PDF for that Markdown version
- **THEN** both artifacts are downloadable with quality status clearly labeled

#### Scenario: PDF conversion fails

- **WHEN** PDF conversion or basic PDF integrity fails
- **THEN** canonical Markdown and its checksum remain unchanged and downloadable, and PDF status is reported independently

#### Scenario: PDF-only recovery runs

- **WHEN** a persisted Markdown version lacks a usable PDF and recovery is requested
- **THEN** the renderer retries that exact Markdown and attaches a successful PDF to the same version without invoking Researcher, Composer, Validator, Ranking, or Shortlisting; content-equivalence and visibility heuristics do not gate availability

### Requirement: Artifact downloads reflect available bytes and quality status

The system SHALL offer MD, PDF, and ZIP downloads when the corresponding artifact bytes exist and pass basic integrity checks, independently of Validator agreement. Filenames and UI SHALL distinguish validated, review-required, not-validated, PDF-failed, and generation-failed outcomes. ZIP SHALL contain only retained artifacts for the associated CV version.

#### Scenario: Review-required or unvalidated artifacts are available

- **WHEN** usable Markdown and optionally a valid associated PDF exist with review-required or not-validated quality
- **THEN** available MD/PDF/ZIP downloads remain enabled and filenames/UI disclose the status without adding warning text to recruiter-facing CV content

#### Scenario: Artifact is absent or mismatched

- **WHEN** bytes are absent, corrupt, or associated with another Markdown version
- **THEN** that artifact is not offered as available for this version

### Requirement: Independent CV outcomes settle the run

The system SHALL keep content quality, PDF status, and run status distinct. Budget exhaustion, review-required results, not-validated results, and isolated item failures SHALL not leave a batch awaiting manual continuation after independent jobs have settled.

#### Scenario: Mixed batch outcomes finish

- **WHEN** a batch contains successful, review-required, PDF-failed, or generation-failed CV items and every independent job has settled
- **THEN** the run completes with per-item statuses and available artifacts preserved
