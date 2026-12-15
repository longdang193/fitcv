# Tasks

## 1. Establish current behavior and migration fixtures

- [ ] 1.1 Inventory every active shared-retrieval config consumer and legacy `cv_analysis` path; record which settings affect Shortlisting admission, CV evidence selection, diagnostics, and fingerprints, verified by a caller map and source-backed test list.
- [ ] 1.2 Add parity fixtures for representative shortlist assessments and generated-CV evidence under the current configuration; verify the fixture values reflect the existing runtime behavior.
- [ ] 1.3 Add configuration-normalization tests for legacy-only, canonical-only, and conflicting mixed values; verify canonical precedence and unchanged effective settings.

## 2. Introduce canonical shared evidence-retrieval configuration

- [ ] 2.1 Move shared semantic-alignment, experience-evidence, and selection-policy defaults to the `evidence_retrieval` namespace and canonical policy file; verify fresh configuration loads and schema validation succeeds.
- [ ] 2.2 Normalize supported legacy `cv_analysis` settings and policy-file values into the canonical structure before validation and execution; verify old snapshots remain readable and new snapshots use canonical keys.
- [ ] 2.3 Normalize retrieval settings before evidence/reuse fingerprint generation; verify equivalent legacy and canonical configurations retain equivalent fingerprints and eligible reuse behavior.

## 3. Migrate active retrieval callers without changing behavior

- [ ] 3.1 Update requirement-aware Shortlisting to consume the shared normalized retrieval contract; verify candidate assessment and admission parity fixtures pass for lexical-only and semantic-enabled modes.
- [ ] 3.2 Update CV Generation evidence preparation and any retained historical compatibility caller to consume the same shared normalized retrieval contract; verify selected evidence and fallback diagnostics match parity fixtures.
- [ ] 3.3 Add regression coverage for disabled semantic alignment, backend-unavailable lexical fallback, supported embedding model selection, per-channel weights, and channel-pool bounds; verify each setting changes only its specified retrieval behavior.

## 4. Align Pipeline Settings with active ownership

- [ ] 4.1 Move shared retrieval controls to the shared Evidence/Shortlisting settings group and clarify their effect on shortlist assessments and CV evidence; verify the UI renders canonical keys and saves them through the settings API.
- [ ] 4.2 Remove editable Preference Fit Balance controls while preserving legacy reads needed by diagnostics and historical snapshots; verify writes are rejected or omitted and historical ranking artifacts still load.
- [ ] 4.3 Keep Factor Weights read-only and label them diagnostic/reserved under the holistic-only baseline; verify the settings UI exposes no edit control and accurately describes their current effect.
- [ ] 4.4 Keep the embedding model read-only while only one model is supported and ensure semantic-match controls are disabled when semantic alignment is off; verify UI accessibility and saved values.

## 5. Preserve compatibility and review adjacent options

- [ ] 5.1 Keep retired CV Analysis controls hidden and ignored for execution while legacy settings remain stored; verify old values neither re-enable a deprecated stage nor block settings load.
- [ ] 5.2 Separately audit `legacy_retrieval_v1` and `legacy_production_v1` against current rollback needs; record the rollback-window owner, exit criteria, retain/remove recommendation, and verification evidence. Keep options while rollback is supported; if the window has closed, propose removing them and aligning schema defaults with the promoted runtime config in a separate approved change.
- [ ] 5.3 Document the canonical setting names, compatibility precedence, and criteria for removing legacy reads; verify docs match the config loader and settings API behavior.

## 6. Integrated verification

- [ ] 6.1 Run focused config, evidence-retrieval, Shortlisting, CV Generation, settings API, and frontend tests; verify all relevant test suites pass.
- [ ] 6.2 Verify the OpenSpec change against the implementation and validate the change artifacts; record any remaining legacy compatibility limitation explicitly.
