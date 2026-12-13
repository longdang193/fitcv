# Spec Delta

## Purpose

This capability governs how canonical CV Markdown becomes a verified PDF artifact and remains reviewable when technical rendering fails, including when the Markdown is reused from a prior run.

## ADDED Requirements

### Requirement: Reused CV content follows canonical PDF rendering
The system SHALL derive and verify the required PDF artifact from the exact canonical Markdown whenever a reused CV lacks valid proof for that Markdown.

#### Scenario: Reused Markdown has no valid PDF proof
- **WHEN** an eligible reused CV has valid Markdown but no PDF bytes with proof matching that Markdown
- **THEN** the system renders a PDF from the exact reused Markdown and verifies the render proof before marking the PDF generated or submission eligible

#### Scenario: Reused Markdown already has matching verified PDF proof
- **WHEN** an eligible reused CV has PDF bytes and proof that match the exact canonical Markdown and current renderer identity
- **THEN** the system may reuse those verified bytes without rendering again

### Requirement: PDF failure preserves valid reused CV content
The system SHALL preserve validated reused Markdown and bounded diagnostics when its required PDF cannot be rendered or verified.

#### Scenario: Rendering reused Markdown fails
- **WHEN** PDF rendering or proof verification fails for valid reused Markdown
- **THEN** the system retains the Markdown as a reviewable draft, records the render failure, blocks submission clearance, and does not report a generated PDF or accepted artifact
