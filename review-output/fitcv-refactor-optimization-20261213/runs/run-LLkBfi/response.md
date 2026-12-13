FitCV — Refactoring and Operational Efficiency Review

Repository: longdang193/fitcv
Branch: main
Reviewed commit: a51e05c4f4e33a08116421988e01acb863c3d3f2
Review date: 13 December 2026
Scope: Read-only architectural, performance, resource-efficiency and maintainability review.

Executive summary

FitCV has several sound architectural foundations: deterministic filtering before expensive ranking, evidence-gated CV generation, fingerprint-based reuse, bounded concurrency, SQLite WAL mode and persistent run diagnostics.

However, the implementation has accumulated substantial operational complexity, particularly in the control plane, persistence layer and compatibility mechanisms.

The highest-impact improvements would come from eliminating unnecessary work rather than increasing computing resources or introducing additional infrastructure.

The most important areas are repeated database schema maintenance, full-run processing for paginated queries, excessive serialization of run state, redundant persistence operations and duplicated implementation paths.

Findings overview

ID

	

Priority

	

Refactoring opportunity

	

Primary benefit




F01

	

P1 High

	

Remove schema initialization from routine database operations

	

Latency, stability




F02

	

P1 High

	

Implement genuinely paginated job queries

	

UI responsiveness, memory




F03

	

P1 High

	

Separate operational state from large compatibility payloads

	

CPU, disk I/O, stability




F04

	

P1 High

	

Consolidate stage-boundary persistence

	

I/O, consistency




F05

	

P2 Medium

	

Simplify oversized modules and remove shadowed implementations

	

Maintainability




F06

	

P2 Medium

	

Reuse HTTP connections across LLM stages

	

AI latency, resources




F07

	

P2 Medium

	

Decouple run reconciliation from list requests

	

UI latency, stability




F08

	

P2 Medium

	

Reduce event persistence and recovery overhead

	

Disk I/O, throughput




F09

	

P2 Medium

	

Simplify orchestration and backend ownership

	

Maintenance




F10

	

P3 Low

	

Bound local execution bookkeeping

	

Long-running stability

Priorities reflect expected practical impact, not measured production incidents. The review is based on static source inspection; performance improvements have not been benchmarked.

1. High-priority findings
F01 — Schema initialization repeatedly acquires SQLite write locks during normal operations

P1 High · Performance / Stability · High confidence

Evidence:

sqlite_store.py:757–782 — _ensure_control_plane_schema() checks schema metadata and validates the bundled company catalog.

sqlite_store.py:1520–1624 — acquires BEGIN IMMEDIATE, executes schema statements, checks columns, seeds configuration defaults and checks search projections.

sqlite_store.py:9346–9358 — invokes schema maintenance for ordinary run mutations.

sqlite_store.py:9418–9422 — repeats this for run-status updates.

Problem

Schema initialization and migration responsibilities remain coupled to routine persistence operations.

Even when the database already has the current schema version, the function proceeds through schema maintenance and acquires a write transaction.

SQLite permits only one active writer at a time. These unnecessary write transactions can compete with pipeline progress updates, candidate-profile operations, event persistence and API actions.

The connection configuration also uses a 30-second busy timeout, meaning contention can manifest as long delays rather than immediate errors.

Recommendation

Separate the following responsibilities:

Startup initialization and schema migrations.

Lightweight schema compatibility verification.

Normal application reads and writes.

Explicit database repair operations.

Run migrations once per database initialization or version upgrade. For an already initialized database, use a lightweight compatibility check instead.

Expected benefit: High reduction in database overhead and avoidable lock contention.

Tradeoff: Startup must reliably complete migration and validation before accepting operations. Existing and older databases must remain supported.

Implementation effort: Low–medium.

F02 — Job-list pagination limits response size but not database processing

P1 High · Performance / Memory · High confidence

Evidence:

app.py:12118–12189

sqlite_store.py:12744–12936

sqlite_store.py:12183–12261

sqlite_store.py:13241–13292

Problem

The job-list endpoint supports pagination, but _select_run_job_ids() still:

Loads every job belonging to the run.

Loads all corresponding stage results.

Loads and parses structured job payloads.

Decodes the run's compatibility and export data.

Builds identity indexes.

Evaluates job eligibility, search, scores and result buckets in Python.

Sorts the matching IDs.

Finally selects the requested page.

The existing page-only hydration is a useful optimization, but it does not eliminate the preceding full-run processing.

Current query architecture
All jobs and stage results
Parse JSON, resolve identities, filter and sort in Python
Select 10, 20 or 50 jobs
Recommended query architecture
Indexed job and stage projections
SQL filtering, sorting, counts and pagination
Hydrate only the selected page

For a run containing 10,000 jobs, a ten-job page can still require processing metadata for all 10,000 jobs.

CPU and memory requirements therefore grow with run size rather than primarily with page size. Score sorting can additionally introduce O(N log N) work.

Recommendation

Maintain a lightweight, indexed query projection containing the stable job identity, searchable fields, ranking score, stage outcome, reason code and CV publication status.

Move filtering, sorting, counting and pagination into SQL. Load complete evidence, raw descriptions and detailed diagnostics only when needed.

Initially, retain the existing selection implementation as a parity reference in regression tests.

Expected benefit: Very high for larger runs, repeated navigation, filtering and searching.

Tradeoff: The projection must stay synchronized with stage outcomes, manual decisions, bookmarks and CV publication state. Avoid introducing a second independent source of truth.

Implementation effort: Medium–high.

F03 — Large compatibility payloads are repeatedly serialized for small run-state changes

P1 High · CPU / Storage / Stability · High confidence

Evidence:

sqlite_store.py:7304–7319 — serializes the complete PipelineRun dataclass.

sqlite_store.py:9183–9228 — rewrites normalized columns and compatibility_json.

sqlite_store.py:9231–9257 — reconstructs a run from compatibility data and overlays normalized fields.

sqlite_store.py:9150–9175 — reloads compatibility data to refresh search text.

sqlite_store.py:11601–11648 — uses compatibility-field updates for stage artifacts, settings and CV generation diagnostics.

Problem

FitCV maintains normalized relational columns while also retaining a large serialized representation of the run.

Small changes can require:

Loading the complete run.

Deserializing compatibility JSON.

Updating a limited number of fields.

Serializing the complete run again.

Rewriting the compatibility payload.

Refreshing the search projection.

The serializer also duplicates stage_transition_artifacts_json under the legacy stage_artifacts_json alias.

As input snapshots, checkpoint data, export results and diagnostic artifacts grow, the cost of updating operational metadata can grow with unrelated artifact size.

Recommendation

Separate persistence according to access frequency.

Data category

	

Recommended storage




Run status, timestamps, counters

	

Normalized run columns




Stage status and outcomes

	

Stage execution tables




Original input

	

Immutable input snapshot




Effective configuration

	

Versioned settings snapshot




Resume state

	

Checkpoint records




Ranking and generation diagnostics

	

Typed artifact records




Export data

	

Dedicated export artifact or derived projection

Update only the relevant fields. Refresh search metadata only when searchable values change.

Retain a compatibility adapter at legacy consumer boundaries during migration, rather than storing and rewriting a duplicate full-run representation indefinitely.

Expected benefit: Lower serialization costs, memory allocation, database write volume and transaction duration.

Tradeoff: Existing runs, replay functionality and historical artifact readers require a careful migration strategy.

Implementation effort: Medium–high.

F04 — Stage boundaries perform multiple redundant persistence operations

P1 High · Throughput / Consistency · High confidence

Evidence:

pipeline.py:1799–1894

pipeline.py:1897–1979

worker_job.py:3162–3218

worker_job.py:3653–3678

sqlite_store.py:15345–15638

Problem

At stage boundaries, the pipeline builds a progress summary using accumulated state from earlier stages. The worker subsequently performs several persistence operations.

These include:

Updating run status.

Updating checkpoint/progress metadata.

Persisting the pipeline snapshot.

Updating stage transition artifacts.

Persisting mapping suggestions.

Conditionally persisting synonym proposals.

The snapshot persistence path also recalculates stage counts and terminal projections, while terminal snapshots containing export results perform per-job persistence operations inside a write transaction.

In addition, _handle_stage_boundary() can build the progress summary and then rebuild it through _build_checkpoint_summary() when both paths apply.

The overhead is amplified by F01 and F03.

Recommendation

Introduce one stage-boundary persistence operation with explicit ownership of the committed state transition.

Proposed stage completion flow
Stage finishes
Build stage result and checkpoint once

Single database transaction

Persist changed job results

Update stage execution and counts

Persist checkpoint and run progress

Record required durable event

Publish nonessential diagnostics separately
Continue to next stage

Prepare expensive JSON and artifact content outside the SQLite write transaction wherever practical.

Use incremental stage updates rather than recomputing unaffected projections. Keep terminal reconciliation as an explicit correctness check.

Expected benefit: Fewer database transactions, reduced redundant computation and fewer intermediate inconsistent states.

Tradeoff: Consolidation must preserve cancellation, partial completion, replay and continuation contracts. A large transaction should not include external LLM calls or slow file generation.

Implementation effort: Medium–high.

2. Medium-priority findings
F05 — Oversized modules and shadowed implementations increase maintenance costs

P2 Medium · Maintainability · High confidence

The reviewed files have grown substantially:

Source module size

app.py

17,720 lines

sqlite_store.py

15,639 lines

pipeline.py

6,344 lines

worker_job.py

4,600 lines

enrich.py

2,864 lines

ai_score.py

1,853 lines

pipeline_stage_runner.py

1,702 lines

llm_runtime.py

1,010 lines

Approximate line counts from the pinned source files.

Size alone is not a defect. The stronger evidence is that sqlite_store.py contains multiple definitions of the same functions.

Function

	

Earlier definition

	

Later definition




get_run

	

8463

	

9303




list_runs

	

8476

	

9325




update_run_status

	

8338

	

9361




update_run_checkpoint

	

8399

	

9508




query_run_jobs

	

10604

	

13241




list_run_structured_jobs

	

8946

	

13430




update_run_stage_transition_artifacts

	

8578

	

11601

Source: sqlite_store.py

Problem

Later module-level definitions ordinarily replace earlier ones in Python. Retaining multiple implementations makes it difficult to identify authoritative behavior, review fixes and determine which implementation requires modification.

The large app.py similarly combines API routes, legacy admin routes, business logic, artifact generation, reconciliation and compatibility handling.

Recommendation

First remove confirmed unreachable or shadowed implementations, after checking references and compatibility requirements.

Then extract modules around existing domain boundaries, rather than introducing new abstraction layers.

Suggested control-plane module boundaries
Keep a common SQLite connection and transaction implementation underneath the domain modules.

Keep the architecture straightforward. There is no need to convert FitCV into microservices or create generic repositories for every database table.

Expected benefit: Easier debugging, safer changes, smaller review scope and reduced regression risk.

Tradeoff: Splitting files does not directly guarantee runtime improvements. Avoid moving code without resolving duplicated ownership.

Implementation effort: Medium, best performed incrementally.

F06 — HTTP connection pooling is implemented for ranking but not consistently reused across AI stages

P2 Medium · Network latency / Resource efficiency · High confidence

Evidence:

llm_runtime.py:82–150 — implements bounded HTTP client pooling.

llm_runtime.py:805–827 — constructs a new HTTP client when no transport pool is supplied.

ai_score.py:1611–1642 — ranking obtains the shared transport pool.

enrich.py:2260–2267 — enrichment does not supply a pool.

cv_workflow/runtime.py:176–187 — CV workflow agent calls do not supply a pool.

llm_runtime.py:957–978 — the Anthropic adapter uses its own HTTP client.

Problem

Depending on the provider adapter, repeated enrichment and CV workflow calls can create and close separate HTTP clients.

This can incur unnecessary connection establishment, TLS negotiation and resource allocation.

Ranking already addresses part of this problem, so FitCV has a reusable foundation rather than needing a new HTTP infrastructure component.

Recommendation

Generalize the existing transport pool into a run-scoped or worker-scoped LLM transport service.

Use it consistently for supported enrichment, ranking and CV workflow adapters. Preserve provider request pacing, connection limits, routing, timeouts and retry semantics.

Before expanding its use, fix one potential concurrency hazard: the existing pool immediately closes clients on eviction or discard. A client being used by another concurrent request could be affected. Use safe client lifetimes or defer disposal until active requests finish.

Expected benefit: Reduced network overhead, especially during batches of smaller LLM requests.

Tradeoff: LLM inference time may dominate total latency. Connection reuse must not accidentally change provider authentication or rate-limit behavior.

Implementation effort: Medium.

F07 — Run-list requests perform synchronous reconciliation and queue lookups

P2 Medium · API responsiveness / Reliability · High confidence

Evidence:

app.py:11893–11990

app.py:12078–12104

queue.py:315–322

queue.py:621–634

Problem

The Runs list endpoint is not exclusively a data retrieval operation. For queued and running records, it evaluates reconciliation conditions and can query the execution backend.

In Redis/RQ mode, get_queue_job_status() creates a Redis client, fetches the job and refreshes its status. This differs from the cached connection approach used by get_queue().

Consequently, a page containing multiple active runs can trigger multiple queue lookups in addition to its database query.

A dedicated reconciliation endpoint already implements eligibility checks and throttling, but reconciliation logic remains present in the list endpoint.

Recommendation

Consolidate reconciliation into one bounded operation.

Keep GET /runs primarily read-only. Reconcile through worker lifecycle updates, explicit recovery, startup checks and a lightweight throttled mechanism for active runs.

Reuse the existing Redis connection pool for queue status and cancellation operations.

For local execution, use the local executor and durable run state rather than attempting to emulate additional distributed orchestration infrastructure.

Expected benefit: More predictable Runs page latency and reduced dependence on execution-backend availability.

Tradeoff: The displayed state may briefly lag behind the execution backend. Define an acceptable freshness window rather than requiring instantaneous reconciliation.

Implementation effort: Low–medium.

F08 — Event persistence performs repeated schema maintenance and journal recovery

P2 Medium · Disk I/O / Transaction integrity · High confidence

Evidence:

sqlite_store.py:7524–7603

sqlite_store.py:7890–7941

sqlite_store.py:7964–8032

Problem

The normal event append path ensures event tables, inserts the event, commits the transaction and subsequently attempts journal recovery.

The table-maintenance function performs DDL, column inspection, a delivery-table update and legacy migration checks.

This turns an append-only operation into a considerably more expensive persistence path.

There is also a transaction-boundary concern: append_process_event() accepts a caller-owned connection, but invokes _ensure_process_event_tables(), which uses SQLite's executescript(). Under Python's legacy SQLite transaction behavior, executescript() can implicitly commit a pending transaction.

This should be explicitly tested before treating caller-owned event writes as atomic with other changes.

Recommendation

Initialize event schemas at startup. Make the common append operation a straightforward insert.

Recover journals at startup, after detected failures, at terminal boundaries or through a bounded recovery mechanism. Avoid unconditional recovery checks after each successful event.

Preserve immediate durability for important lifecycle and error events. Consider batching only high-frequency, noncritical observations.

Expected benefit: Lower write amplification, reduced filesystem activity and more predictable transaction ownership.

Tradeoff: Deferred journal recovery must remain discoverable and reliable following a process interruption.

Implementation effort: Low–medium.

F09 — Orchestration compatibility layers are more complex than the supported backend model requires

P2 Medium · Operational overhead / Maintainability · High confidence

Evidence:

orchestrator.py:28–59 — custom submission constructor and backward-compatible backend alias.

orchestrator.py:63–165 — one supported queue adapter with several forwarding methods.

queue.py:90–184 — inline dispatch, delayed execution and inline retries.

queue.py:325–376 — local and RQ dispatch branches.

local_app.py:70–112 — serialized local execution.

README.md:23–33 — local deployment is the primary nontechnical-user path.

Problem

FitCV supports local in-process execution and Redis/RQ server execution, but several layers retain compatibility concepts, duplicated submission methods and backend identifiers.

OrchestrationMode currently contains only default_queue, while the queue module internally selects the actual execution mechanism.

The main concern is not the negligible runtime cost of forwarding methods. It is the complexity of maintaining consistent submission, retry, cancellation, recovery and status semantics across these layers.

Recommendation

Use one small execution contract with two concrete implementations:

Remove obsolete aliases and wrappers after verifying active callers and historical compatibility.

Consider replacing the configurable inline startup delay with an explicit persistence-before-dispatch ordering contract. A sleep is not a reliable synchronization mechanism.

Do not remove Redis/RQ solely for simplicity if server deployment remains a supported requirement.

Expected benefit: Lower maintenance burden, clearer execution ownership and more reliable lifecycle behavior.

Tradeoff: Changing public submission and status contracts requires migration and regression tests.

Implementation effort: Medium.

3. Low-priority findings
F10 — Inline execution status bookkeeping grows without an evident general retention policy

P3 Low · Memory / Long-running stability · High confidence

Evidence:

queue.py:70–112

queue.py:115–168

queue.py:599–634

Problem

_INLINE_JOB_STATUS is a module-level dictionary retaining job IDs and their execution states.

Multiple execution paths add entries and update their terminal states, without an evident general expiration or bounded-retention policy.

The immediate memory impact is likely small, but a long-lived FitCV Local process can accumulate historical execution bookkeeping unnecessarily.

Recommendation

Retain active execution entries and a bounded number of recently completed entries. Resolve older terminal states from durable persistence where appropriate.

Do not discard identifiers required for cancellation, active reconciliation or idempotent submission.

Expected benefit: Predictable memory usage and clearer lifecycle ownership.

Tradeoff: Missing in-memory entries must not incorrectly imply that a durable completed run failed.

Implementation effort: Low.

4. Recommended target architecture

The existing pipeline should remain the central architecture. The findings do not justify rewriting it or introducing additional distributed systems.

Simplified FitCV architecture

The main architectural principle is one authoritative owner for each type of state and one implementation for each operational responsibility.

5. Prioritized implementation roadmap

The following impact assessments are qualitative estimates based on the observed code paths.

Finding

	

Latency benefit

	

Stability benefit

	

Maintenance benefit

	

Effort




F01 — Schema maintenance

	

High

	

High

	

High

	

Low–medium




F02 — Job pagination

	

Very high

	

Medium

	

Medium

	

Medium–high




F03 — Compatibility payloads

	

High

	

High

	

High

	

Medium–high




F04 — Stage persistence

	

High

	

High

	

High

	

Medium–high




F05 — Module decomposition

	

Low

	

Medium

	

Very high

	

Medium




F06 — LLM pooling

	

Medium

	

Medium

	

Medium

	

Medium




F07 — Reconciliation

	

Medium

	

High

	

Medium

	

Low–medium




F08 — Event persistence

	

Medium

	

High

	

Medium

	

Low–medium




F09 — Orchestration

	

Low

	

Medium

	

High

	

Medium




F10 — Status retention

	

Low

	

Low

	

Low

	

Low

Phase 1 — Quick operational improvements

Implement F01, F08, F07 and F10.

These changes primarily remove avoidable overhead without requiring substantial changes to the underlying data model or pipeline semantics.

Phase 2 — Persistence and query optimization

Implement F03, F04 and F02 together through coordinated, incremental changes.

The normalized storage model, stage persistence contract and SQL query projections should reinforce one another rather than produce additional duplicated representations.

Phase 3 — AI runtime efficiency

Implement F06. Establish consistent connection pooling, safe client ownership and bounded provider concurrency.

Measure request latency and provider throughput before changing concurrency defaults.

Phase 4 — Structural simplification

Implement F05 and F09.

Remove confirmed obsolete implementations and compatibility paths, then extract domain modules from the larger files.

Avoid a repository-wide rewrite.

6. Performance verification criteria

Establish a repeatable baseline before refactoring. Use fixed datasets and mocked provider responses to isolate application overhead from variable LLM inference times.

Suggested benchmark scenarios
Select a dataset size to review the applicable benchmark.
100 jobs
1,000 jobs
10,000 jobs
Run size
1,000
Requested page size
10
Current selection scope
1,000 jobs
Desired detail hydration
10 jobs

Measure before and after

API latency (p50/p95), peak memory, SQLite query count, write-lock duration, bytes serialized, stage-boundary duration and event recovery overhead.

SQL filtering and exact aggregate counts may still depend on dataset size. These are benchmark scenarios, not measured results or supported capacity guarantees.

Verification area

	

Acceptance criterion




Schema initialization

	

No migration or schema DDL during ordinary writes to initialized databases




Job-list queries

	

No full-run JSON hydration for routine pagination




Run metadata updates

	

No rewriting unrelated immutable artifacts




Stage persistence

	

Reduced transactions with unchanged checkpoint semantics




Event persistence

	

No routine schema migration or unconditional journal replay




LLM runtime

	

Connection reuse without new failures or reduced output quality




Recovery

	

Interrupted runs retain valid results and remain resumable




Historical compatibility

	

Existing runs and downloadable artifacts remain accessible




Functional integrity

	

Unchanged ranking, filtering and CV decisions for fixed inputs

7. Changes I would not recommend at this stage

Proposed change

	

Reason to avoid




Replace SQLite with PostgreSQL

	

Current evidence points to inefficient access patterns rather than an inherently unsuitable database




Introduce microservices

	

Increases deployment and debugging overhead




Add another caching infrastructure service

	

First optimize existing persistence and reuse mechanisms




Increase concurrency globally

	

Can worsen provider throttling, memory pressure and SQLite contention




Rewrite the pipeline in an orchestration framework

	

Existing stage execution and checkpoint contracts can be simplified incrementally




Remove evidence validation to improve speed

	

Risks degrading the primary purpose of FitCV




Add an ORM solely for performance

	

Does not inherently resolve over-fetching or write amplification

Final assessment

FitCV would benefit more from consolidation and removal of redundant operations than from adding new architectural capabilities.

The three most valuable changes are:

First: Remove schema maintenance from normal database operations.

Second: Separate lightweight operational state from large snapshots, artifacts and compatibility payloads.

Third: Implement database-native job filtering, sorting and pagination.

These address structural inefficiencies that can compound as runs, job datasets and diagnostic artifacts grow.

For FitCV's primary local-use deployment, I recommend retaining SQLite, the existing staged pipeline, bounded local execution and the shared LLM runtime while simplifying how they interact.

Review limitations: The four supplied files and relevant supporting source paths were inspected through GitHub at the exact pinned revision. This was a targeted architectural review, not an exhaustive audit of every tracked file. Runtime benchmarks, database query plans, live provider latency and frontend profiling were not performed. The expected benefits are code-based assessments, not measured speedups.

No repository files were modified.
