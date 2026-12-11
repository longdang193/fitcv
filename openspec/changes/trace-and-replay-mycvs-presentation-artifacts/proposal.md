# Proposal

## Why

Commit `4728df90cfcd5604010ba8103eb8f1e178f29290` changed deterministic myCVs presentation, but the reviewed Markdown retained the prior artifact checksum and handoff identity. Review of `f0b890df24c55021ba5f2c927d682688f905de3e` supports presentation-only replay as the direction, but found that provider output is not durably persisted, saved output is not safely bound to semantic evidence, and current reuse does not enter the replay path. One model also identified retry-budget multiplication and terminal run-state leakage from exhausted item failures. These gaps must be addressed without making an item failure block unrelated work.

## What Changes

- Bind generated myCVs Markdown and render proof to an explicit presentation contract revision and source lineage.
- Persist each validated structured provider response in the existing protected artifact lifecycle, with attempt and semantic-input identity; preserve the effective authoritative content after targeted repair or merge.
- Separate semantic generation-content identity from visible-presentation identity so compatible saved evidence can be found after formatting changes without weakening stale-evidence checks.
- Recompose compatible output through existing composition, validation, final-artifact acceptance, and rendering paths; do not make a provider call solely for presentation changes.
- Keep provider-request retry ownership in the canonical retry policy. Persist exhausted item failures and continue independent items; only shared/global failures may abort the stage or run.
- Make project and certificate evidence fields supported by the canonical candidate-profile contract and project no more than three grounded, job-relevant capability/method/domain/technology tags.
- Require replay-path regression coverage and a representative end-to-end render check that verifies Markdown identity and one-page PDF proof.

## Capabilities

### New Capabilities
- `mycvs-output-artifact-integrity`: Versioned, evidence-grounded myCVs projection, replay freshness, item-level failure isolation, and Markdown/PDF artifact identity.

### Modified Capabilities

## Impact

- Likely code and tests: `src/fitcv/agentic_cv_generation.py`, `src/fitcv/cv_generator.py`, `src/fitcv/candidate.py`, pipeline retry/failure aggregation, CV artifact persistence, candidate-profile schemas/fixtures, render acceptance, and focused CV generation tests.
- Reuses existing retry policy, artifact storage, composition, serialization, validation, rendering, and item-processing boundaries. Adds no pipeline stage, separate retry framework, event-sourcing system, generalized validator, dependency, or provider call solely for formatting.
- GPA/thesis inclusion and subjective word-count targets remain governed by existing profile/configuration policy; this change does not invent missing candidate facts or add subjective acceptance gates.
