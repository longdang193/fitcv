# Spec Delta

## Purpose

Preserves every Markdown and PDF candidate produced during CV generation for diagnosis and recovery, while keeping artifact retention independent from final acceptance and submission eligibility.

## ADDED Requirements

### Requirement: Markdown candidates are append-only and durable
The system SHALL persist exact Markdown bytes immediately after each candidate is materialized, before validation or replacement can discard it.

#### Scenario: Initial candidate fails validation
- **WHEN** initial Markdown is produced and content validation fails
- **THEN** the exact Markdown, checksum, run/job lineage, attempt identity, and validation status remain retrievable

#### Scenario: Repair or regeneration replaces a candidate
- **WHEN** repair, regeneration, merge, or trim produces a new Markdown candidate
- **THEN** the new candidate is stored under a new artifact identity linked to its parent, and earlier candidates remain unchanged

### Requirement: Produced PDFs are retained independently of proof
The system SHALL persist every produced PDF under a unique artifact identity before proof or acceptance decisions can overwrite or remove it.

#### Scenario: PDF bytes exist but proof fails
- **WHEN** rendering produces PDF bytes and a later proof, page-fit, or acceptance check fails
- **THEN** the PDF and source association remain retrievable with status `invalid` and bounded diagnostics

#### Scenario: Renderer produces no PDF bytes
- **WHEN** renderer or conversion fails before PDF bytes exist
- **THEN** the attempt records status `failed` or `unavailable` and diagnostics without fabricating a PDF artifact

### Requirement: Artifact records are idempotent and lineage-safe
The system SHALL prevent duplicate insertion of the same capture and SHALL prevent artifact paths or metadata from crossing run/job boundaries.

#### Scenario: Same capture is replayed
- **WHEN** persistence is retried with the same run/job, attempt, kind, and checksum identity
- **THEN** the existing artifact record is reused without creating a duplicate

#### Scenario: Different bytes claim one identity
- **WHEN** a capture reuses an idempotency identity with different bytes
- **THEN** persistence rejects the conflict with a bounded diagnostic and preserves the original artifact

### Requirement: Artifact failures do not stop unrelated CV items
The system SHALL finalize per-item artifact status after validation or rendering failure and continue existing per-item processing without weakening bounded retry behavior.

#### Scenario: One item fails validation
- **WHEN** one CV item reaches terminal validation failure after its candidates are persisted
- **THEN** that item reports failure or invalid artifacts and the next independent item can continue

#### Scenario: One item fails rendering
- **WHEN** one CV item cannot produce or prove a PDF
- **THEN** its Markdown and render diagnostics remain available, final acceptance stays blocked, and unrelated items continue

### Requirement: Retention does not grant acceptance
The system SHALL keep persisted artifact status separate from accepted-version and submission-clearance decisions.

#### Scenario: Invalid candidate is inspected
- **WHEN** a persisted candidate has validation or render status `invalid`, `failed`, or `unavailable`
- **THEN** it remains inspectable through protected diagnostic access but is not promoted to current accepted version or normal submission/download paths
