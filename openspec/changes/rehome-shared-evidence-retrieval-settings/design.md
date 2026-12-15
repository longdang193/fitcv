# Design

## Context

See `proposal.md` for motivation and `specs/candidate-evidence-retrieval/spec.md` for the behavior contract. The semantic matcher and evidence-selection helper are shared by requirement-aware Shortlisting and CV Generation, but current configuration and settings ownership are nested under `cv_analysis`. The current runtime selects requirement-aware Shortlisting. Ranking also retains structured-factor and preference-component diagnostics under the holistic-only baseline.

## Goals / Non-Goals

**Goals:** Give shared retrieval a canonical configuration owner; preserve its current scoring, selection, and fallback behavior; make the UI ownership truthful; maintain deterministic historical reads and reuse identity; keep retired controls hidden.

**Non-Goals:** Reimplement evidence retrieval, change shortlist or CV-generation decisions, reactivate the CV Analysis stage, change the ranking baseline, or remove legacy shortlist rollback options in this change.

## Decisions

1. **Use `evidence_retrieval` as the canonical owner.** Move shared controls to `evidence_retrieval.semantic_alignment.*`, `evidence_retrieval.experience_evidence_mode`, and `evidence_retrieval.selection_policy`. Keep `channel_pool_size` within `semantic_alignment` because it bounds those channel candidates. Update default policy ownership to `config/policy/evidence_retrieval.yaml`. The alternatives were to keep `cv_analysis` as a compatibility owner or create separate Shortlisting and CV-generation copies; the former preserves a misleading stage name, while the latter duplicates behavior and risks drift.

2. **Normalize legacy configuration at the loading boundary.** Translate supported `cv_analysis` retrieval keys and old policy-file values into the canonical structure before validation, execution, or fingerprint creation. Canonical values take precedence when both namespaces are present. New settings writes and snapshots contain only canonical keys. Keep a compatibility reader for historical run snapshots and old configuration files; remove it only through a later compatibility-cleanup change with migration evidence.

3. **Keep one retrieval implementation and pass the resolved settings explicitly.** Requirement-aware Shortlisting and CV Generation continue calling the shared retriever with the same normalized settings. Do not copy semantic scores, channel weights, or candidate-pool logic into stage-specific modules. If a deprecated CV Analysis caller remains for historical recovery, route it through the same compatibility-normalized helper rather than maintaining a second policy.

4. **Preserve effective behavior and reuse identity.** Normalize old and new setting paths to one semantic payload before computing evidence/retrieval contract fingerprints. For equivalent values, retrieval ordering, admission assessments, generated-CV evidence, and reuse eligibility remain unchanged. Version a fingerprint only if the canonical semantic payload itself changes; do not invalidate reuse solely because the namespace moved.

5. **Remove Preference Fit Balance from editable Pipeline settings, retain its diagnostic contract.** Keep legacy values readable where ranking artifacts or historical snapshots need them. Stop presenting those values as user-adjustable ranking controls. Keep Factor Weights read-only and add explicit diagnostic/reserved labeling under the current holistic-only baseline. Do not change the ranking contract or its diagnostic fields as part of this migration.

6. **Keep legacy shortlist rollback options until their rollback window closes.** Audit `legacy_retrieval_v1` and `legacy_production_v1` against the active `core_pareto_evidence_v1` / `requirement_aware_v1` path and record the rollback-window owner, exit criteria, and recommendation. Preserve current supported values and behavior while rollback is supported. After the window closes, remove the legacy options and align schema defaults with the promoted runtime configuration in a separate approved change.

7. **Preserve retired-setting compatibility.** Keep `cv.workflow.*`, `stage_runtime.cv_analysis.concurrency`, and `reuse.cv_analysis.enabled` hidden and non-selecting. Do not discard stored legacy values until user settings and historical run snapshots have a defined migration or expiry policy.

## Risks / Trade-offs

- **A legacy key is missed and changes behavior** → Inventory all config loaders, settings projections, historical snapshots, and callers; test old-only, canonical-only, and conflicting mixed inputs.
- **Namespace movement causes needless cache misses** → Normalize before contract and reuse fingerprint construction; assert equivalent old and new configurations produce equivalent normalized fingerprints.
- **Preference Fit Balance removal breaks historical diagnostics** → Remove only the editable UI projection; preserve read/parse behavior for stored values and existing ranking artifacts.
- **Factor Weights look actionable despite being inactive** → Keep controls non-editable and label them diagnostic/reserved with the active baseline state in the description.
- **Shortlist rollback capability is removed prematurely** → Keep its option audit read-only in this change and defer any behavior removal to a separate approved proposal.

## Migration Plan

1. Inventory all shared retrieval settings and callers; record current effective defaults and capture regression fixtures for shortlist assessments, selected CV evidence, and normalized reuse fingerprints.
2. Add the canonical `evidence_retrieval` policy and settings projection; implement legacy normalization with canonical-over-legacy precedence.
3. Switch active Shortlisting and CV Generation callers to the normalized shared settings; update run snapshots, settings-used/artifact references, and reuse-contract inputs without changing effective values.
4. Update Pipeline Settings: relocate the shared evidence controls, remove editable Preference Fit Balance, and label Factor Weights read-only as diagnostic/reserved. Keep retired keys hidden.
5. Verify equivalent legacy and canonical configurations produce the same shortlist decisions, retrieval scores, selected evidence, and reuse behavior. Audit legacy shortlist rollback options, record their rollback-window owner and exit criteria, and report a retain/remove recommendation without removing them in this change. If the window has closed, propose removal and schema-default alignment as a separate approved change.
6. Retain the compatibility reader until a future migration explicitly retires it; do not rewrite historical snapshots in place.

## Open Questions

None. The canonical namespace is `evidence_retrieval`; rollback-option removal and legacy-key deletion are explicitly deferred decisions.
