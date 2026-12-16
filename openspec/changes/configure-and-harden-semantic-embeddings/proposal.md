# Proposal

## Why

Embedding mode, model identity, input preparation, and scoring must remain coherent across settings, cached vectors, and runtime callers. Otherwise valid-looking vectors and partially degraded scores can distort evidence selection, while inherited configuration or one bad response can unnecessarily disrupt independent job processing.

## What Changes

- Provide one shared online/offline embedding configuration with server-side validation, clear configured-versus-ready status, and explicit local-only behavior for offline embeddings.
- Resolve and snapshot one effective embedding contract per run, including model revision or local identity where available, dimensions, preprocessing, normalization, and task strategy.
- Validate prepared inputs and vectors, distinguish unavailable similarity from a valid zero, and retain requirement/evidence identity with semantic matches.
- Keep scoring comparable within each competitive selection scope, isolating item/request failures and using bounded request timeouts, retries, and duplicate-request reuse.
- Verify reuse of embedding-dependent downstream artifacts against their effective dependencies while preserving artifacts independent of embeddings.
- Preserve factual qualification checks and use a compact baseline retrieval evaluation when introducing or promoting configurations; user selection of a supported configuration is not blocked by a lower benchmark score.
- Keep this change focused on embedding configuration and retrieval integrity. CV Analysis execution removal, scheduler transitions, and historical-run compatibility are planned independently.

## Capabilities

### New Capabilities

- `embedding-configuration`: Shared online/offline settings, compatible configuration validation, readiness, privacy behavior, and runtime degradation semantics.
- `semantic-retrieval-integrity`: Input/vector validity, embedding contract compatibility, scoring consistency, failure isolation, derived-artifact reuse, and factual retrieval boundaries.

### Modified Capabilities

None.

## Impact

Pipeline settings UI and API/schema; canonical runtime and policy configuration; embedding adapters, caches, evidence retrieval, and shortlist callers; provider request scheduling and diagnostics; fingerprints for embedding-dependent derived artifacts; and focused frontend/backend regression and retrieval-quality checks. No implementation or production behavior is changed by this proposal.
