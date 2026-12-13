# Spec Delta

## Purpose

This capability governs how canonical CV Markdown becomes a verified, durably published PDF artifact and remains reviewable when technical rendering or persistence fails, including when the Markdown is reused from a prior run.

## ADDED Requirements

### Requirement: Reused CV content follows canonical PDF rendering and durable publication
The system SHALL derive and verify the required PDF artifact from the exact canonical Markdown whenever reused content lacks valid proof for that Markdown. It SHALL report the PDF as generated, accepted, current, or submission eligible only after its bytes and proof are durably persisted and associated with the current result.

#### Scenario: Reused Markdown has no valid PDF proof
- **WHEN** an eligible reused CV has valid Markdown but no PDF bytes with proof matching that Markdown
- **THEN** the system renders a PDF from the exact reused Markdown and verifies the render proof before marking the PDF generated or submission eligible

#### Scenario: Reused Markdown already has matching verified PDF proof
- **WHEN** an eligible reused CV has PDF bytes and proof matching the exact canonical Markdown and current renderer identity
- **THEN** the system may reuse those verified bytes without rendering again, subject to the existing durable association being valid

#### Scenario: Rendering and proof verification succeed but durable publication fails
- **WHEN** rendering produces a PDF and valid proof but persistence of the bytes, proof, or current-result association fails
- **THEN** the system does not report a generated or accepted current PDF and does not grant submission clearance

#### Scenario: Existing PDF proof no longer matches and replacement fails
- **WHEN** the current PDF proof does not match the reused Markdown and rerendering or durable publication fails
- **THEN** the stale PDF is detached from current, downloadable, and submittable artifact state while historical bytes may be retained where supported

### Requirement: PDF failure preserves valid reused CV content
The system SHALL preserve validated reused Markdown and bounded diagnostics when its required PDF cannot be rendered, verified, or durably published.

#### Scenario: Rendering reused Markdown fails
- **WHEN** PDF rendering or proof verification fails for valid reused Markdown
- **THEN** the system retains the Markdown as a reviewable draft, records the render failure, blocks submission clearance, and does not report a generated PDF or accepted artifact

#### Scenario: Reused Markdown has a valid proof but stored bytes are missing or corrupt
- **WHEN** stored PDF proof appears current but its bytes are missing or fail integrity verification
- **THEN** the system does not treat the artifact as reusable and follows canonical rendering, verification, and durable publication before submission clearance
