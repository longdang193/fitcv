# Spec: CV Artifact Finalization

## Purpose

Keep the latest usable CV document available while reporting content quality, derived-artifact status, and workflow completion independently.

## ADDED Requirements

### Requirement: Markdown is the canonical finalized CV

The system SHALL treat the latest usable finalized Markdown as the canonical CV version. A Validator PASS, PDF conversion, or one-page proof SHALL NOT be a prerequisite for persisting or downloading usable Markdown.

#### Scenario: Validator passes

- **WHEN** the Validator returns PASS
- **THEN** the system finalizes and persists the current usable Markdown with validated quality status and may stop editorial rounds early

#### Scenario: Editorial budget ends without PASS

- **WHEN** all configured `cv.workflow.max_rounds` Composer–Validator rounds are used without PASS and usable Markdown exists
- **THEN** the system persists the latest usable Markdown as review required, records budget exhaustion as normal completion, and does not start another editorial round

#### Scenario: Validator requests review or fails technically

- **WHEN** the Validator returns REVIEW_REQUIRED or exhausts its separate technical retries and usable Markdown exists
- **THEN** the system persists that Markdown as review required or not validated, respectively, and does not imply a PASS

#### Scenario: A subsequent generation attempt fails

- **WHEN** a later attempt fails after an earlier usable Markdown version exists
- **THEN** the earlier version remains available and retains its actual validation status; when no usable Markdown exists, generation is reported failed and available diagnostics are retained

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
