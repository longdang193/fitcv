# Proposal

## Why

CV generation currently keeps some Markdown and PDF candidates in mutable or temporary locations, then lets validation, repair, rendering, or acceptance decisions discard or overwrite them. This blocks diagnosis and prevents later inspection of failed attempts even when artifact bytes were produced.

## What Changes

- Add append-only records for each produced Markdown and PDF candidate, with run/job lineage, attempt identity, checksum, and status.
- Persist each Markdown candidate before validation, repair replacement, regeneration replacement, or final acceptance.
- Persist every produced PDF under a unique artifact identity, including invalid or proof-failed output; record failed or unavailable rendering when no PDF bytes exist.
- Keep per-job generation moving after validation or render failures, while preserving existing bounded retry behavior.
- Keep current acceptance, current-version selection, submission clearance, and normal download restrictions unchanged.

## Capabilities

### New Capabilities

- `cv-generation-artifact-persistence`: Durable, append-only retention of intermediate Markdown and rendered PDF candidates independent of acceptance.

### Modified Capabilities

- None.

## Impact

Affected areas: `src/fitcv/agentic_cv_generation.py`, `src/fitcv/cv_generator.py`, `src/fitcv/pipeline.py`, `src/fitcv_cp/sqlite_store.py`, protected run-artifact storage, and focused generation/persistence tests. No provider change, acceptance-gate weakening, unbounded retry, global render lock, credential change, or new dependency is included.
