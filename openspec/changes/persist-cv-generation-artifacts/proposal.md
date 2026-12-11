# Proposal

## Why

CV generation now captures some candidates, but capture occurs too late for validation exceptions and does not reliably preserve identity, status, lineage, or replay safety. Mutable paths, unbounded metadata, stale PDF fallbacks, and missing retention links can still hide produced bytes or expose private content.

Review of issues #146, #147, #149, and #150 found residual gaps in the implemented contract: local repair paths can reuse attempt numbers, status enrichment can be suppressed by an earlier `produced` row, several validation boundaries still capture too late, trim lineage is incomplete, and persistence/preparation failures can escape independent item settlement.

## What Changes

- Add append-only records for each produced Markdown and PDF candidate, with run/job lineage, attempt identity, checksum, and status.
- Allocate one stable attempt identity per logical generation operation and reuse it for filenames, metadata, replay detection, and parent lineage.
- Persist each composed Markdown candidate before structural or content validation, repair replacement, regeneration replacement, or final acceptance.
- Persist every produced PDF under a unique artifact identity explicitly bound to the Markdown consumed by that render; record failed or unavailable rendering when no PDF bytes exist.
- Project validation, render, and diagnostic metadata through one bounded allowlist; keep CV bytes only in protected artifact storage.
- Link intermediate artifacts to existing run retention and deletion; recover or surface file/metadata publication gaps without a global lock or new service.
- Keep per-job generation moving after validation or render failures, while preserving existing bounded retry behavior and independent item settlement.
- Make attempt sequencing, status enrichment, typed diagnostics, and persistence failure reporting explicit at every generation boundary, including trim and metadata-only terminal paths.
- Keep current acceptance, current-version selection, submission clearance, and normal download restrictions unchanged.

## Capabilities

### New Capabilities

- `cv-generation-artifact-persistence`: Durable, append-only retention of intermediate Markdown and rendered PDF candidates independent of acceptance.

### Modified Capabilities

- None.

## Impact

Affected areas: `src/fitcv/agentic_cv_generation.py`, `src/fitcv/cv_generator.py`, `src/fitcv/pipeline.py`, `src/fitcv/worker_job.py`, `src/fitcv_cp/sqlite_store.py`, protected run-artifact storage, retention/deletion hooks, and focused generation/persistence tests. Item scheduling remains owned by the existing pipeline coordinator and issue #150; this change supplies durable idempotent capture and terminal metadata. No provider change, acceptance-gate weakening, unbounded retry, global render lock, credential change, or new dependency is included.
