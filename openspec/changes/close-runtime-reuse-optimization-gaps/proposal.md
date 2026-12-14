# Proposal

## Why

Two static reviews of GitHub revision `ff17944c96f73ea507543a4a4f04cb95278168c6` identified possible remaining costs in snapshot processing, ranking and CV reuse, reconciliation, and reuse persistence. The reports provide code-path hypotheses rather than measured regressions; this follow-up will first verify each path against current behavior, then require representative measurements and correctness equivalence before adopting optimizations.

## What Changes

- Make sparse snapshot updates scale with changed job-stage records while retaining an explicit full-snapshot compatibility and repair path and the existing atomic lifecycle commit.
- Avoid ranking-reuse lookups for already verified checkpoint hits; query by complete reuse identity in bounded batches; classify every requested fingerprint as hit, miss, or unresolved instead of silently truncating results.
- Preserve eligible prior ranking results when a newer run is incomplete, without weakening identity, status, scope, or policy checks.
- Batch CV reuse resolution and apply eligible identity filters before result limits. Store normalized, queryable identity metadata only with a migration and legacy fallback that preserve exact verification.
- Make normalized attempt/publication state the ordinary reconciliation source, using targeted legacy-event recovery rather than broad paginated history reads.
- Keep schema creation and migration at initialization boundaries; remove unrelated DDL from ordinary reuse persistence. Consolidate immutable reuse identity preparation where parity tests show the same canonical verifier can be shared.
- Extend the existing benchmark to cover sparse snapshot deltas, checkpoint reuse coverage, historical identity selectivity, CV reuse scheduling, and reconciliation history growth. Treat benefits as hypotheses until equivalent workloads produce paired measurements.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `pipeline-work-scheduling`: reuse resolution is complete, identity-safe, and batched for ranking and CV work; verified checkpoint hits do not incur redundant indexed lookups.
- `stage-progress-persistence`: sparse snapshot updates read, prepare, and persist work proportional to the changed records while preserving atomicity and an explicit full-reconciliation path.
- `worker-process-ownership`: routine reconciliation uses authoritative operational state and targeted compatibility recovery rather than broad audit-history reads, and ordinary writes do not perform schema creation.

## Impact

- Runtime areas: ranking and CV reuse in `src/fitcv/pipeline.py` and `src/fitcv_cp/sqlite_store.py`; snapshot processing and lifecycle commits in `src/fitcv_cp/sqlite_store.py` and `src/fitcv_cp/worker_job.py`; reconciliation in `src/fitcv_cp/reconciler.py`.
- Verification: focused reuse, scheduler, snapshot/lifecycle, and reconciler tests; `scripts/benchmarks/benchmark_control_plane_overhead.py`; pipeline and architecture documentation.
- Preserve existing SQLite, attempt-ownership, retry-publication, exact reuse-identity, replay, and legacy compatibility contracts. Additive identity metadata or indexes require an evidence-backed migration and must not invent ambiguous historical identity values.
