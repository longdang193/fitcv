# Proposal

## Why

CV Analysis is deprecated, but several settings still live under `cv_analysis.*` even though shared evidence retrieval uses them for active requirement-aware Shortlisting and CV Generation. The settings page therefore suggests a retired stage owns behavior that remains in production, and it exposes Preference Fit Balance controls that do not affect final ranking.

## What Changes

- Add a canonical shared evidence-retrieval settings owner for semantic alignment, its model and per-channel lexical/semantic weights, channel pool size, experience-evidence mode, and the evidence-selection policy used by shared retrieval.
- Move the active settings UI to the shared evidence/Shortlisting area and describe their effect on both shortlist requirement assessment and CV evidence selection.
- Remove Preference Fit Balance from editable Pipeline settings. Preserve its legacy values when reading historical snapshots or artifacts; do not imply that changing them affects final ranking.
- Keep Factor Weights read-only and label them as diagnostic/reserved. Continue recording structured-factor diagnostics without suggesting they affect the current holistic-only final score.
- Read legacy `cv_analysis.*` settings and historical configuration during migration while writing and displaying only canonical shared settings. Do not change retrieval results when the effective values are unchanged.
- Keep retired settings hidden while stored settings and historical snapshots still need compatibility handling.
- Separately audit legacy shortlist strategy and policy options. Record the rollback-window owner and exit criteria; retain the options while rollback remains supported, then remove them and align schema defaults with the promoted runtime configuration in a separate approved change.

## Capabilities

### New Capabilities

- `candidate-evidence-retrieval`: Defines shared evidence retrieval settings, compatibility behavior, and their use by requirement-aware Shortlisting and CV Generation.

### Modified Capabilities

None. No existing synchronized spec currently owns shared candidate-evidence retrieval settings.

## Impact

Settings ownership and schema, Pipeline Settings UI, configuration loading and policy files, shared evidence scoring and selection, Shortlisting assessment, CV Generation evidence preparation, run configuration snapshots and fingerprints, and focused settings/retrieval compatibility tests. The legacy shortlist option audit is informational and does not change shortlist behavior in this change.
