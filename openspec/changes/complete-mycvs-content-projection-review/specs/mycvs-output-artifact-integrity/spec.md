## ADDED Requirements

### Requirement: Native PDF rendering uses explicit A4 identity
The native myCVs renderer SHALL request A4 page dimensions explicitly. Render provenance SHALL include effective paper size and page limit so a render proof matches the output it validates. One-page acceptance SHALL remain failed or pending until the same Markdown checksum and renderer identity produce a one-page A4 PDF; failed acceptance evidence SHALL NOT be marked complete due only to input unavailability.

#### Scenario: A4 render proof matches artifact identity
- **WHEN** native rendering produces a PDF for a Markdown artifact
- **THEN** the renderer requests A4, records its effective identity, and accepts only when page count and paper-size checks pass for that exact Markdown/render pair

#### Scenario: Failed real-data proof remains open
- **WHEN** replay produces a multi-page, non-A4, or checklist-invalid artifact
- **THEN** the artifact is recorded as failed acceptance and the acceptance task remains open, regardless of provider-call count or missing future replay inputs
