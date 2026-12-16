# Proposal

## Why

Embedding mode, model identity, input preparation, and scoring must remain coherent across settings, cached vectors, and runtime callers. Otherwise valid-looking vectors and partially degraded scores can distort evidence selection, while inherited configuration or one bad response can unnecessarily disrupt independent job processing.

A source review pinned to commit `1f3fb395887a9f2ac3ebfad0b6d966cc8ea998a4` found several call-path gaps in those contracts: cached evidence vectors still incur model preparation, some shortlist requests omit their query role, incomplete vector coverage can crowd out lexical candidates, and one transient job-embedding failure can stop later work. The review also found that the benchmark has no intermediate progress output, so unbuffered execution alone cannot show its progress.

A second review of the same revision confirmed that evidence retrieval creates a fresh cache and failure state for each job, and that requirement-coverage reuse omits backend and other embedding-contract inputs. It also identified risks around provider work surviving caller timeouts, compact evidence pools omitting qualification support, repeated reassessment work, and benchmarks that do not exercise the active Shortlisting path. Independent review of this change found the fingerprint summary overstated the current CV Analysis contract, and that candidate-chunk failure classification, candidate-query cache invalidation, representation-specific preparation, and repeated SQLite work need explicit coverage. These findings call for run-scoped reuse, provenance-aware assessment, and representative measurements before concurrency or CPU-algorithm changes.

## What Changes

- Provide one shared online/offline embedding configuration with server-side validation, clear configured-versus-ready status, and explicit local-only behavior for offline embeddings.
- Resolve and snapshot one effective embedding contract per run, including model revision or local identity where available, dimensions, preprocessing, normalization, and task strategy.
- Validate prepared inputs and vectors, distinguish unavailable similarity from a valid zero, and retain requirement/evidence identity with semantic matches.
- Keep scoring comparable within each competitive selection scope, isolating item/request failures and using bounded request timeouts, retries, and duplicate-request reuse.
- Verify reuse of embedding-dependent downstream artifacts against their effective dependencies while preserving artifacts independent of embeddings.
- Preserve factual qualification checks and use a compact baseline retrieval evaluation when introducing or promoting configurations; user selection of a supported configuration is not blocked by a lower benchmark score.
- Close the post-review gaps with role-aware request handling, cache-first preparation, recall-safe shortlisting degradation, consistent failure budgets, and truthful hybrid diagnostics.
- Keep optional shortlist shadow comparisons on the active configuration except for the strategy being compared, and expose flushed benchmark progress without corrupting JSON output.
- Share a bounded embedding cache and systemic failure budget across jobs within one Shortlisting run, while keeping job-specific scoring and support state isolated.
- Bind reusable requirement assessments and other embedding-dependent fingerprints to the actual embedding contract and effective retrieval mode; keep compact presentation pools from dropping verified requirement support and avoid reassessing unchanged retrieval inputs.
- Bound provider transport and shared-wait duration, classify candidate-chunk item failures, and consider compatible synchronous batching only when the backend supports it and measurements justify it.
- Prepare long job summaries according to their semantic role, and reduce repeated SQLite hot-path work without adding a vector database or general worker pool.
- Measure the actual Shortlisting path under cold, warm, and provider-unavailable conditions; expose progress and time-to-first-assessment before considering concurrency or CPU-algorithm changes.
- Keep this change focused on embedding configuration and retrieval integrity. CV Analysis execution removal, scheduler transitions, and historical-run compatibility are planned independently.

## Capabilities

### New Capabilities

- `embedding-configuration`: Shared online/offline settings, compatible configuration validation, readiness, privacy behavior, and runtime degradation semantics.
- `semantic-retrieval-integrity`: Input/vector validity, embedding contract compatibility, scoring consistency, failure isolation, derived-artifact reuse, and factual retrieval boundaries.

### Modified Capabilities

None.

## Impact

Pipeline settings UI and API/schema; canonical runtime and policy configuration; embedding adapters, caches, evidence retrieval, shortlist and optional shadow callers; provider request scheduling, timeouts, and diagnostics; fingerprints for embedding-dependent derived artifacts; requirement coverage and reassessment; benchmark progress and end-to-end latency reporting; and focused frontend/backend regression and retrieval-quality checks. No implementation or production behavior is changed by this proposal.
