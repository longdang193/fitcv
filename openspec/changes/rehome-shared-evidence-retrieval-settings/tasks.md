# Tasks

## 1. Establish ownership and capture pre-migration behavior

- [x] 1.1 Build a per-setting migration matrix with old/new paths, effective defaults, valid values, config sources and current precedence, runtime consumers, UI/API projection, historical-read behavior, and fingerprint participation; verify it against source callers, settings schema, policy files, and tests before any schema/default migration.
- [x] 1.2 Compare the matrix with every synchronized OpenSpec capability; verify there is no existing owner for shared retrieval settings, ranking-settings presentation, or shortlist strategy selection, and record the ownership rationale.
- [x] 1.3 Capture baseline Shortlisting assessments, selected CV evidence, experience-evidence behavior, selection-policy behavior, and ranking diagnostics; verify expected values against the current runtime configuration. Characterization evidence and the sequencing deviation are recorded in design.md.
- [x] 1.4 Preserve representative pre-migration run snapshots, fingerprint values, and reusable artifacts as fixtures; verify the fixtures are consumed by the actual historical reuse lookup path.

## 2. Finalize compatibility contracts before moving settings

- [x] 2.1 Write a source-and-setting precedence matrix covering policy defaults, persisted settings, explicit overrides, run snapshots, old/new policy files, partial nested values, and explicit false/zero; verify existing source order is preserved and canonical-over-legacy applies only within the same source layer.
- [x] 2.2 Record the legacy shortlist rollback owner, current state, measurable exit criteria, approval mechanism, and evidence location; verify closure alone leaves legacy modes supported and that removal requires a separate approved implementation change.
- [x] 2.3 Specify and test settings-write handling: hidden Preference Fit Balance aliases are ignored without changing stored values or failing unrelated updates; retired settings survive unrelated writes; historical diagnostics remain readable.

## 3. Migrate shared configuration atomically with compatibility

- [x] 3.1 Add canonical `evidence_retrieval` defaults and policy ownership together with per-source legacy normalization; verify legacy-only values cannot be shadowed by lower-priority canonical defaults and new writes use canonical keys.
- [x] 3.2 Test the complete precedence matrix for explicit canonical/legacy values, old/new policy files, partial objects, explicit false/zero, and conflicting sources; verify the resolved effective value matches established source priority.
- [x] 3.3 Preserve historical snapshot defaulting and settings semantics without rewriting snapshots; verify old snapshots load using captured or historically applicable values rather than current defaults.
- [x] 3.4 Preserve pre-migration fingerprint and reuse compatibility; verify actual lookup reuses eligible historical fixtures and rejects mismatched or unprovable identities safely.
- [x] 3.5 Regress legacy policy overrides against flat canonical defaults and verify newly serialized run snapshots contain canonical retrieval settings only.

## 4. Migrate all active retrieval callers

- [x] 4.1 Update requirement-aware Shortlisting to consume the shared normalized retrieval contract; verify assessment and admission parity against baseline fixtures.
- [x] 4.2 Update CV Generation evidence preparation and any retained historical compatibility caller to consume the same normalized contract; verify selected evidence and fallback diagnostics against baseline fixtures.
- [x] 4.3 Add setting-specific regression tests for semantic toggle/model/channel weights/pool bounds, every supported experience-evidence mode, and every supported selection-policy value; verify each setting retains its current observable effect for applicable callers.
- [x] 4.4 Verify semantic-alignment controls can be disabled and re-enabled without clearing or changing saved model/weight values; verify retrieval uses lexical fallback while disabled or when embeddings are unavailable.

## 5. Align Pipeline Settings and diagnostics

- [x] 5.1 Move shared retrieval controls to the shared Evidence/Shortlisting area and describe their Shortlisting and CV Generation effects; verify canonical settings load and save through the settings API.
- [x] 5.2 Remove Preference Fit Balance from the settings surface, preserve stored values and historical diagnostics, and ignore legacy write attempts without failing unrelated valid updates; verify each behavior through API and UI round-trip tests.
- [x] 5.3 Keep Factor Weights read-only and label them as structured-fit diagnostics that do not affect the holistic final score; verify diagnostic values remain available and no edit control is exposed.
- [x] 5.4 Keep retired CV workflow/concurrency/reuse/preference-optimization values hidden and preserved across unrelated settings writes, ignored by active execution, and non-blocking for valid settings loads; verify legacy round trips and non-selection.

## 6. Preserve and document shortlist rollback compatibility

- [x] 6.1 Keep `legacy_retrieval_v1` and `legacy_production_v1` selectable with current behavior throughout this change; verify the promoted runtime strategy and policy remain the active defaults.
- [x] 6.2 Document the rollback audit outcome and removal criteria; if the window is closed, create a separate approved removal proposal rather than disabling options in this change.

## 7. Integrated verification

- [x] 7.1 Run focused config, historical snapshot/reuse, evidence-retrieval, Shortlisting, CV Generation, settings API, and frontend tests; verify migration parity and compatibility assertions pass.
- [x] 7.2 Validate all OpenSpec deltas and check each requirement against its owning capability and acceptance tests; record unresolved compatibility limits explicitly.
