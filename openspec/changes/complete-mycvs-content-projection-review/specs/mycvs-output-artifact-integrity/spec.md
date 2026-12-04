## ADDED Requirements

### Requirement: Markdown links serialize as single valid links
Generated CV Markdown SHALL serialize each supported contact, project, and certificate destination as one valid Markdown link. Display labels SHALL NOT contain nested link markup, destinations SHALL NOT be duplicated, and supported `mailto:`, `tel:`, and `https:` schemes SHALL be preserved through both compatibility and composition serializers.

#### Scenario: Supported links remain valid across serializer paths
- **WHEN** contact details, Project records, or certificates contain supported destinations
- **THEN** each rendered destination appears in exactly one Markdown link with the intended display label and URI scheme, without nested or duplicated link markup

#### Scenario: Already-formatted labels do not create nested links
- **WHEN** a serializer receives a display label that already contains Markdown link syntax
- **THEN** output contains one valid link rather than nested links or duplicate destinations

### Requirement: Native PDF rendering uses explicit A4 identity
The native myCVs renderer SHALL request A4 page dimensions explicitly. Render provenance SHALL include effective paper size and page limit so a render proof matches the output it validates. One-page acceptance SHALL remain failed or pending until the same Markdown checksum and renderer identity produce a one-page A4 PDF; failed acceptance evidence SHALL NOT be marked complete due only to input unavailability.

#### Scenario: A4 render proof matches artifact identity
- **WHEN** native rendering produces a PDF for a Markdown artifact
- **THEN** the renderer requests A4, records its effective identity, and accepts only when page count and paper-size checks pass for that exact Markdown/render pair

#### Scenario: Failed real-data proof remains open
- **WHEN** replay produces a multi-page, non-A4, or checklist-invalid artifact
- **THEN** the artifact is recorded as failed acceptance and the acceptance task remains open, regardless of provider-call count or missing future replay inputs

### Requirement: Bundled renderer assets match release metadata
A synchronized renderer release SHALL update the release manifest in the same change as any bundled converter or stylesheet change. The declared SHA-256 values SHALL match the actual bundled assets before the renderer is considered valid; stale or missing pins SHALL fail closed with actionable diagnostics and SHALL NOT produce accepted render proof.

#### Scenario: Bundled asset checksums match manifest
- **WHEN** renderer release integrity is checked
- **THEN** the actual converter and stylesheet hashes match the manifest values

#### Scenario: Renderer sync without manifest update is rejected
- **WHEN** a bundled renderer asset changes without its corresponding release hash update
- **THEN** integrity validation reports the mismatch and no render is accepted under stale release identity

### Requirement: Audit metadata describes accepted rendered content
Persisted CV metadata SHALL identify the accepted structured content and final displayed content separately, retaining the authorized content plan and stable evidence associations needed to reproduce composition.

#### Scenario: Displayed selection differs from canonical inventory
- **WHEN** the writer selects an authorized subset or composition recovers a grounded fallback
- **THEN** audit metadata records the actual accepted and displayed selection without replacing the original authorization inventory

#### Scenario: Incompatible artifacts are not reused
- **WHEN** writer, composition, or presentation contract identity changes
- **THEN** only incompatible descendants are recomputed and compatible upstream analysis and evidence remain reusable

### Requirement: Compatibility identity covers writer, composition, and presentation behavior
Artifact reuse SHALL validate identities for the actual writer request/schema, composition and normalization behavior, and presentation contract. Changes to any affected downstream identity SHALL invalidate incompatible descendants while preserving compatible upstream analysis, authorized evidence, and reusable provider responses.

#### Scenario: Composition behavior change prevents stale Markdown reuse
- **WHEN** composition recovery, evidence mapping, or language normalization changes its compatibility identity
- **THEN** an artifact accepted under the older behavior is not reused as current Markdown, while compatible upstream inputs remain reusable

#### Scenario: Writer request or schema change invalidates affected descendants
- **WHEN** substantive writer instructions or structured response schema changes
- **THEN** writer-dependent output and downstream presentation are regenerated or safely replayed under the new identity without discarding compatible upstream analysis/evidence

### Requirement: Curriculum diagnostics do not invent or gate certificate content
A retained certificate with missing or unavailable curriculum SHALL receive an item-scoped diagnostic whether or not the writer returned a Focus selection. Diagnostics SHALL NOT invent curriculum topics or reject an otherwise valid CV.

#### Scenario: Certificate has no curriculum and no writer selection
- **WHEN** a certificate is retained, no authorized curriculum is available, and no Focus selection is returned
- **THEN** audit records missing curriculum evidence for that certificate without adding topics or blocking the CV


### Requirement: Render proof has one byte-verified decision contract
Managed PDF acceptance SHALL use one shared verifier with normalized results and stable reasons. It SHALL bind expected Markdown checksum, trusted renderer/configuration identity, and required measured page geometry; proof metadata cannot waive these checks. Malformed values yield typed rejection. Metadata alone cannot verify PDF bytes, and worker, pipeline, final acceptance, and evidence envelope SHALL report same decision.

#### Scenario: Metadata without artifact bytes is rejected
- **WHEN** render metadata claims success but the managed PDF bytes are unavailable
- **THEN** verification fails with the missing-PDF-bytes reason and no consumer marks the artifact generated or verified

#### Scenario: Content or PDF checksum differs
- **WHEN** proof content identity differs from persisted Markdown or actual PDF bytes differ from the recorded PDF checksum
- **THEN** verification returns the corresponding checksum-mismatch reason and all managed consumers report that same failure

#### Scenario: Renderer identity or acceptance checks fail
- **WHEN** renderer identity differs from the proof or render/page/geometry/visibility checks fail
- **THEN** verification returns the specific identity or check failure and retains the artifact as unverified

#### Scenario: Measured geometry is missing or malformed
- **WHEN** measured geometry is missing, malformed, or outside required A4 bounds, regardless of optional proof markers
- **THEN** verification returns incomplete proof or geometry failure and never accepts the PDF

#### Scenario: Malformed proof cannot escape typed verification
- **WHEN** page count or measured geometry contains an invalid, overflowing, or non-finite value
- **THEN** verification returns a stable typed rejection and evidence projections reuse its normalized fields without raising

### Requirement: Render diagnostics and generation attempts are privacy-safe and distinguishable
Managed records SHALL use one bounded safe proof projection. Retain identity, reasons, checksums, artifact IDs, geometry and visibility outcomes. Verify authoritative persisted PDF bytes once. Separate provider, transport, replay, local repair/trim and render attempts. Exclude private content, paths, exception text and credentials.

#### Scenario: Render failure remains diagnosable
- **WHEN** managed rendering or proof verification fails
- **THEN** persisted diagnostics identify the render/proof failure category and the same safe identity/geometry/checksum/visibility fields in each projection without storing private document or provider content

#### Scenario: Writer retry and deterministic recovery are not conflated
- **WHEN** generation performs multiple writer calls, transport retries, replay, local repair, trimming, or rendering
- **THEN** persisted attempt records identify each kind and its validation/retry reason; provider-effort metrics count actual provider invocations only, not replay, local repair/trim, or rendering


#### Scenario: Temporary renderer path is unavailable after persistence
- **WHEN** the renderer's temporary PDF path has been removed but authoritative persisted PDF bytes remain
- **THEN** acceptance-event verification uses the persisted bytes once and emits the same verified artifact identity without depending on the temporary path

#### Scenario: Telemetry construction fails after content acceptance
- **WHEN** accepted content and proof are valid but an acceptance-event projection cannot be built
- **THEN** the telemetry failure is recorded safely and does not invalidate content acceptance or stop unrelated jobs

### Requirement: Render-only recovery preserves source content and avoids provider work
The existing recovery boundary SHALL rerender persisted content-valid Markdown only when matching structured content and source identity are available. It SHALL render exact Markdown bytes, bind proof to the source checksum and renderer identity, and make zero provider calls. Missing or mismatched inputs SHALL stop with a diagnostic; recovery SHALL NOT regenerate or replay changed content.

#### Scenario: Valid persisted artifact is rerendered without provider calls
- **WHEN** content-valid Markdown and matching structured content are available for recovery
- **THEN** the renderer receives byte-identical Markdown, the resulting PDF proof references the same source checksum, and provider invocation count is zero

#### Scenario: Recovery source is missing or incompatible
- **WHEN** persisted Markdown, matching structured content, or compatible artifact identity is unavailable
- **THEN** render-only recovery stops with a specific diagnostic and does not invoke a provider or alter source content
