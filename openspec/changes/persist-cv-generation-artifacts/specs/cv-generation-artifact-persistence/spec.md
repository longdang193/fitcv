# Spec Delta

## Purpose

Preserves every Markdown and PDF candidate produced during CV generation for diagnosis and recovery, while keeping artifact retention independent from final acceptance and submission eligibility.

## ADDED Requirements

### Requirement: Markdown candidates are append-only and durable
The system SHALL persist exact composed Markdown bytes immediately after each candidate is materialized and before structural or content validation can discard it.

#### Scenario: Initial candidate fails validation
- **WHEN** initial Markdown is produced and content validation fails
- **THEN** the exact Markdown, checksum, run/job lineage, attempt identity, and validation status remain retrievable

#### Scenario: Validation raises after composition
- **WHEN** structural or content validation raises after composed Markdown exists
- **THEN** the Markdown remains stored under its immutable attempt identity and the validation failure is attached as bounded metadata

#### Scenario: Markdown violates maintained format
- **WHEN** composed Markdown fails the current `mycvs_v1` structure or serializer contract
- **THEN** exact Markdown bytes remain retrievable with status `invalid`, bounded rule diagnostics, checksum, and format-contract identity; the mismatch does not abort unrelated items

#### Scenario: No Markdown exists
- **WHEN** provider parsing or composition fails before Markdown exists
- **THEN** the item first follows the canonical retry policy; after exhaustion, the system records bounded metadata-only failure evidence and does not persist raw provider payloads as an artifact

#### Scenario: Repair or regeneration replaces a candidate
- **WHEN** repair, regeneration, merge, or trim produces a new Markdown candidate
- **THEN** the new candidate is stored under a new artifact identity linked to its parent, and earlier candidates remain unchanged

### Requirement: Produced PDFs are retained independently of proof
The system SHALL persist every produced PDF under a unique artifact identity before proof or acceptance decisions can overwrite or remove it.

#### Scenario: PDF bytes exist but proof fails
- **WHEN** rendering produces PDF bytes and a later proof, page-fit, or acceptance check fails
- **THEN** the PDF, exact source Markdown identity/checksum, complete proof snapshot, and bounded diagnostics remain retrievable with status `invalid`

#### Scenario: Renderer produces no PDF bytes
- **WHEN** renderer or conversion fails before PDF bytes exist
- **THEN** the attempt records status `failed` or `unavailable` and diagnostics without fabricating a PDF artifact

#### Scenario: Renderer returns no explicit current PDF
- **WHEN** a render attempt has no explicit artifact reference for its current Markdown
- **THEN** the system records no current PDF bytes and does not read or associate a reusable `cv.pdf` fallback

### Requirement: Attempt identity is stable and publication is immutable
The system SHALL allocate one stable identity per logical attempt and use it for artifact paths, metadata, lineage, and replay detection.

#### Scenario: Local repair creates another candidate
- **WHEN** a local repair, merge, handoff, runtime-validation, reuse, regeneration, or trim path materializes a new Markdown candidate
- **THEN** it receives the next run/job-owned attempt number and a new artifact identity; the parent attempt number is never reused and filenames are not scanned to allocate identity

#### Scenario: Same capture is replayed
- **WHEN** the same logical capture is replayed after partial completion
- **THEN** persistence reuses the same attempt/artifact identity without overwriting bytes or creating a duplicate record

#### Scenario: Concurrent captures target one identity
- **WHEN** concurrent writers publish the same capture
- **THEN** at most one immutable byte object and one metadata record become authoritative; conflicting bytes produce a bounded conflict diagnostic

#### Scenario: File publication precedes metadata insertion
- **WHEN** bytes are published but metadata insertion is interrupted
- **THEN** recovery can discover and reconcile the orphan using stable identity, checksum, and run/job lineage

### Requirement: Artifact metadata is bounded and private
The system SHALL apply one allowlisted, size-bounded projection before storing validation, render, or terminal diagnostics in control-plane records or logs.

#### Scenario: Diagnostic contains private or oversized fields
- **WHEN** validation, render, or failure metadata contains CV content, prompts, credentials, provider payloads, raw exception text, or oversized values
- **THEN** those fields are excluded or bounded while status codes, rule IDs, counters, checksums, approved provider/model IDs, and safe diagnostic references remain

### Requirement: Artifact records are idempotent and lineage-safe
The system SHALL prevent duplicate insertion of the same capture and SHALL prevent artifact paths or metadata from crossing run/job boundaries.

#### Scenario: Same capture is replayed
- **WHEN** persistence is retried with the same run/job, attempt, kind, and checksum identity
- **THEN** the existing artifact record is reused without creating a duplicate

#### Scenario: Different bytes claim one identity
- **WHEN** a capture reuses an idempotency identity with different bytes
- **THEN** persistence rejects the conflict with a bounded diagnostic and preserves the original artifact

#### Scenario: Validation enriches an existing record
- **WHEN** a previously persisted candidate later fails structural, content, grounding, runtime, or repair validation
- **THEN** persistence enriches that candidate with bounded validation metadata and transitions its artifact status from `produced` to `invalid` or `failed` without replacing bytes or suppressing the diagnostic

#### Scenario: Persistence cannot complete
- **WHEN** bytes or metadata publication fails after a candidate exists
- **THEN** the item records a bounded persistence diagnostic, retains any successfully published bytes, and does not retry generation solely because persistence failed

#### Scenario: Registry insertion is unavailable
- **WHEN** protected Markdown or PDF bytes are published but control-plane registry insertion is unavailable
- **THEN** the bytes retain their allocated identity and checksum, an unresolved registry reference is recoverable from the existing protected artifact boundary, and no fabricated parent or accepted record is created

### Requirement: Artifact failures do not stop unrelated CV items
The system SHALL finalize per-item artifact status after validation or rendering failure and continue existing per-item processing without weakening bounded retry behavior.

#### Scenario: One item fails validation
- **WHEN** one CV item reaches terminal validation failure after its candidates are persisted
- **THEN** that item reports failure or invalid artifacts and the next independent item can continue

#### Scenario: One item fails rendering
- **WHEN** one CV item cannot produce or prove a PDF
- **THEN** its Markdown and render diagnostics remain available, final acceptance stays blocked, and unrelated items continue

#### Scenario: Computation fails before canonical result
- **WHEN** an item fails before a canonical CV result exists
- **THEN** the system writes a minimal terminal metadata record with run/job identity, attempt identity, typed failure, and diagnostic reference, then settles unrelated items independently

#### Scenario: Preparation fails before item execution
- **WHEN** item preparation or provider setup raises before generation starts
- **THEN** the item uses the canonical retry policy; after exhaustion, the existing per-item settlement path records a typed bounded terminal failure and continues unrelated items without converting the whole stage into one generic failure

#### Scenario: Item-scoped request or response failure
- **WHEN** one provider request, response, malformed response, parsing, or composition attempt fails for one item
- **THEN** that item retries under the canonical policy, persists explicit bounded failure after exhaustion, and independent items continue; only shared/global failures may stop the stage or run

### Requirement: Retention does not grant acceptance
The system SHALL keep persisted artifact status separate from accepted-version and submission-clearance decisions.

#### Scenario: Invalid candidate is inspected
- **WHEN** a persisted candidate has validation or render status `invalid`, `failed`, or `unavailable`
- **THEN** it remains inspectable through protected diagnostic access but is not promoted to current accepted version or normal submission/download paths

### Requirement: Final PDF eligibility requires current bytes and matching proof
The system SHALL require actual current PDF bytes, source Markdown identity/checksum, and canonical proof before generated or submission-eligible status is assigned.

#### Scenario: Proof exists without current PDF bytes
- **WHEN** proof metadata exists but the current render produced no retrievable PDF bytes
- **THEN** the artifact remains inspectable with `failed` or `unavailable` render status and cannot become generated, accepted, or submission-eligible

#### Scenario: PDF proof fails after bytes are copied
- **WHEN** current PDF bytes are present but page-fit, visibility, checksum, or other proof fails
- **THEN** bytes remain retrievable with status `invalid`, while acceptance and submission remain blocked

#### Scenario: Page-fit is infeasible
- **WHEN** current PDF bytes exist but canonical one-page or page-fit constraints cannot be satisfied
- **THEN** bytes remain retrievable with status `invalid` and a bounded `page_fit_infeasible` or equivalent diagnostic; no candidate is omitted and no extra retry loop is introduced

### Requirement: Intermediate artifacts follow run retention
The system SHALL bind intermediate artifact bytes and metadata to existing run/job retention and deletion lifecycle.

#### Scenario: Run is deleted or expires
- **WHEN** existing run cleanup deletes a run or reaches its retention boundary
- **THEN** associated private intermediate files and registry metadata are removed together where possible, and any orphan is reported for bounded recovery

### Requirement: Artifact capture failures do not abort viable generation
The system SHALL treat artifact publication as best-effort after a candidate exists, without weakening acceptance or retry bounds.

#### Scenario: Filesystem publication fails
- **WHEN** artifact directory creation, checksum/stat access, or byte publication raises an operating-system error
- **THEN** the item records one bounded typed persistence diagnostic, retains any bytes already published, and continues validation, repair, and rendering without retrying solely for persistence

#### Scenario: Metadata insertion fails
- **WHEN** SQLite metadata insertion fails after Markdown or PDF bytes are published
- **THEN** the item keeps the published bytes and diagnostic, does not promote the failed record ID as a parent, and continues the existing generation path

### Requirement: Reuse and trim paths share safe capture and validation behavior
The system SHALL apply the same bounded validation and artifact-finalization rules to reused and trimmed candidates as to fresh candidates.

#### Scenario: Reused Markdown validation raises or fails
- **WHEN** a reused Markdown candidate is validated and validation raises or returns invalid
- **THEN** the reused candidate is captured or enriched with bounded diagnostics, reuse is not accepted, and the existing fresh-generation fallback remains available

#### Scenario: Trim validation raises or fails
- **WHEN** a trimmed Markdown candidate is validated and validation raises or returns invalid
- **THEN** the trim artifact is finalized as invalid or failed, its diagnostics remain retrievable, and final acceptance remains blocked without bypassing item settlement

### Requirement: PDF lineage is explicit and execution-scoped
The system SHALL bind every PDF capture to the exact Markdown artifact and logical execution that produced it.

#### Scenario: PDF is captured from a trim or fallback candidate
- **WHEN** a PDF is rendered for trim, reuse, fallback, or regeneration output
- **THEN** capture uses explicitly supplied Markdown artifact ID, checksum, attempt kind, and parent identity rather than latest-artifact or mutable-counter inference

#### Scenario: Complete proof is private
- **WHEN** render proof contains detailed private or oversized evidence
- **THEN** complete proof remains in protected artifact storage while control-plane metadata receives only the bounded allowlisted projection tied to the same artifact identity and checksum

#### Scenario: Same run/job executes again
- **WHEN** a later execution repeats the same run/job
- **THEN** it receives a distinct execution-scoped attempt identity while retries within one logical operation remain idempotent
