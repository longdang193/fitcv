# Proposal

## Why

CV Analysis is deprecated, but shared evidence-retrieval settings still live under `cv_analysis.*` while active requirement-aware Shortlisting and CV Generation consume them. The migration must make the shared owner truthful without changing effective settings, persisted reuse identity, historical diagnostics, or compatibility behavior.

## What Changes

- Add a canonical shared evidence-retrieval owner for semantic alignment, its model and per-channel weights, channel-pool size, experience-evidence mode, and evidence-selection policy.
- Preserve existing configuration-source precedence. Normalize legacy aliases per source and per setting before merging; explicit values must not be displaced by lower-priority defaults.
- Preserve historical run settings and pre-migration reuse eligibility when equivalence can be proven; safely recompute when it cannot.
- Move active retrieval controls to a shared Evidence/Shortlisting settings area and describe their effects on Shortlisting and CV Generation.
- Remove Preference Fit Balance from the settings surface, preserve stored values and historical diagnostics, and define non-destructive handling of legacy writes and unrelated settings updates.
- Keep Factor Weights read-only and accurately labeled as structured-fit diagnostics that do not affect the current holistic final score.
- Keep retired settings hidden, non-selecting, and preserved across unrelated settings updates while old settings and run snapshots need compatibility.
- Keep legacy shortlist modes supported throughout this change. Audit rollback ownership, status, exit criteria, and evidence; closure alone does not disable modes. Removal and schema-default alignment require a separate approved change.

## Capabilities

### New Capabilities

- `candidate-evidence-retrieval`: Defines shared evidence-retrieval ownership, behavior, migration precedence, and historical compatibility.
- `pipeline-settings`: Defines user-visible/editable settings behavior, diagnostic-only ranking controls, and compatibility-safe settings round trips.
- `shortlist-strategy-configuration`: Defines selectable shortlist strategy and policy compatibility, promoted defaults, and rollback-window lifecycle.

### Modified Capabilities

None. `openspec list --specs` confirms no existing synchronized capability owns these retrieval, ranking-settings, or shortlist-strategy selection contracts.

## Impact

Settings ownership and schema, Pipeline Settings UI and API, configuration loading and policy files, shared evidence scoring and selection, Shortlisting assessment, CV Generation evidence preparation, historical snapshots and diagnostics, reuse fingerprints and lookup, legacy shortlist strategy selection, and focused compatibility tests. This change preserves current shortlist modes and current effective behavior.
