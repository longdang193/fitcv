# Proposal

## Why

Two independent read-only reviews of `longdang193/fitcv` at commit `e2225181b846896ddd53fd50effcd231b62c51ab` reported possible mismatches among queue retry state, worker ownership, run lifecycle commits, and deferred result publication, plus several recurring database and pipeline costs. These are static-review findings rather than reproduced defects or measured bottlenecks, so this change first verifies each claim against the implementation and establishes representative baselines before making the smallest changes that improve lifecycle consistency and runtime efficiency.

Raw review captures: `review-output/fitcv-optimization-similar-issues-b1a4ad93-parallel-20261215-450s/run-jg5ckp/response.md` and `review-output/fitcv-optimization-similar-issues-b1a4ad93-parallel-20261215-450s/run-jKfZ3F/response.md`. Treat both as review hypotheses, not verified findings.

## What Changes

- Establish one durable retry authority across inline submission, queue execution, and abandoned-attempt reconciliation; ensure a definite busy rejection with a stable queue ID can be retried.
- Fence worker checkpoint and terminal transitions against current run revision and cancellation state. Persist required terminal artifacts with the authoritative transition, and release attempt ownership only after that persistence succeeds.
- Make persistence outcomes explicit to callers. A failed post-commit journal recovery must not undo or misreport an already committed transition; a failed durable attempt release must remain retryable. Separate authoritative CV settlement from best-effort reporting.
- Keep deferred ranking reuse under one eligibility and publication contract across supported pipeline return paths. Publish succeeded-scope reuse only after the source outcome is durably eligible.
- Verify and measure the reported hot paths: worker stage-delta activation, cancellation polling reads, export transaction duration, CV determinism history reads, shadow-shortlist embedding overlap, and repeated mapping/synonym processing. Implement only improvements supported by path-level tests and comparable measurements, preserving full-reconciliation and compatibility fallbacks.
- Add focused regression coverage for retries, cancellation races, terminal artifact durability, release/recovery failures, persistence outcomes, reuse eligibility, and any confirmed hot-path changes. Treat static review claims as hypotheses until verified.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `worker-process-ownership`: retries, worker-originated lifecycle commits, required terminal artifacts, ownership release, post-commit maintenance, and reuse publication have durable, fenced ownership and recovery semantics.
- `pipeline-work-scheduling`: cancellation and repeated work are handled with bounded resource use while preserving deterministic results and existing provider limits.
- `stage-progress-persistence`: the ordinary worker path uses authoritative changed-stage data for incremental persistence when available, with atomic full-snapshot recovery when it is not.

## Impact

- Runtime paths: `src/fitcv_cp/queue.py`, `src/fitcv_cp/worker_job.py`, `src/fitcv_cp/reconciler.py`, `src/fitcv_cp/run_attempt_store.py`, `src/fitcv_cp/sqlite_store.py`, `src/fitcv/pipeline.py`, and CV workflow execution.
- Verification: focused queue, attempt ownership, lifecycle, persistence, reuse, and pipeline scheduler tests; targeted fault injection for race and post-commit boundaries; comparable benchmarks for any claimed efficiency change; relevant architecture and persistence documentation.
- Preserve existing SQLite storage, bounded provider concurrency, reuse identity/eligibility rules, deterministic result ordering, replay behavior, compatibility repair, and safe publication fencing. No performance gain is presumed before measurement.
