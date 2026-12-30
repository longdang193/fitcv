---
doc_id: architecture
doc_type: architecture-guide
explains:
  features:
    - cv_system
    - inspection_debugging
    - settings_system
    - trigger_run_management
  components:
    - src/fitcv
    - src/fitcv_cp
---

# Architecture

FitCV architecture has four cross-cutting runtime layers:

1. FitCV Local packaged launcher and user-owned storage boundary
2. control plane (`src/fitcv_cp`)
3. pipeline runtime (`src/fitcv`)
4. backend/provider adapters and runtime routing

## Runtime Surfaces

### FitCV Local

Windows-first `onedir` bundle starts one loopback-only process, opens browser,
and reuses existing instance on second launch. Packaged mode runs FastAPI and one
serialized `ThreadPoolExecutor(max_workers=1)` without starting Redis or RQ.

Mutable ownership stays outside install directory:

- `%APPDATA%\FitCV\bootstrap.json`: atomic data-root pointer
- selected data root: SQLite, candidate profile, narrow routing overlay,
  artifacts, exports, logs, backups, uploads, and temporary files
- Windows Credential Manager: provider API keys
- packaged resources: read-only templates, prompts, config defaults, timezone,
  and runtime assets

Global packaged middleware validates expected Host, same-origin Origin/Referer,
and per-process CSRF on unsafe requests. Shutdown, backup, import, and relocation
reject while executor or persisted run state is active.

### Control Plane

Owns trigger/lifecycle APIs, admin UI, run-detail inspection, settings surfaces, orchestration binding, and run/event persistence adapters.

Settings-specific boundary:

- `src/fitcv_cp/settings_schema.py` owns settings field metadata, IA metadata, registry membership, and settings-page contract assembly.
- `src/fitcv_cp/app.py` keeps `create_app(...)`, route decorators, and boundary wiring; `src/fitcv_cp/app_run_support.py` now holds extracted review/export helper shaping so page grouping/filter behavior stays schema-driven rather than app-local.

### Pipeline Runtime

Owns stage execution, ranking and CV lanes, validation, artifact emission, and stage-level truth.

CV Generation ownership boundary:

- Ranking hands its final jobs directly to CV Generation. There is no executable
  CV Analysis stage or second fit-based admission step.
- The generation boundary prepares attributable evidence and validates the ranked
  input. LangGraph owns Researcher, Composer, deterministic checks and independent
  validation; qualification gaps are advisory, while invalid identity or grounding
  blocks only the affected job.
- Historical CV Analysis records and artifacts remain readable. A legacy checkpoint
  completed through CV Analysis resumes at CV Generation, not after it.

LLM runtime spine ownership:

- `src/fitcv/llm_runtime.py` owns routed adapter execution, wire compatibility, normalized operational failures, runtime provenance, and the only persistable `llm_runtime_evidence_v1` projection for enrichment, ranking, and CV generation.
- stage modules own prompt meaning, parsing, structural validation, semantic fallback, output/failure policy, and ordered observation scope. Only actual runtime calls emit evidence; reuse, replay, resume, blocked, and skipped paths do not.
- `src/fitcv/runtime_routing.py` plus `config/runtime/control_plane.yaml` remain provider/model/credential routing SSOT; stage modules do not own HTTP clients or route tables.

Location/language eligibility ownership:

- `config/policy/eligibility.yaml` is the sole mutable policy owner for location and language factor modes and absolute normalization values.
- `src/fitcv/ingest.py` preserves provider-native geography as `source_location`; `src/fitcv/normalize.py` carries that evidence without geocoding or confusing it with `location_type` work mode.
- `src/fitcv/enrich.py` owns versioned canonical `actual_location` and `language_requirements` facts. Language requirements remain separate from canonical skills.
- `src/fitcv/fit_factors.py` owns one symmetric factor algebra: candidate adaptation, evaluation truth, absolute normalization, policy projection, and policy fingerprinting.
- `src/fitcv/rule_filter.py` owns eligibility projection. Only confirmed failures under `gate_required` reject; unknown and not-applicable facts remain eligible with diagnostics.
- ranking consumes the same location/language projections without redefining their normalization or hard-gate behavior.

Synonym policy ownership:

- `config/taxonomy/skill_synonyms.yaml`, `config/taxonomy/domain_synonyms.yaml`, and `config/taxonomy/role_family_synonyms.yaml` own global alias mappings for their fields.
- `src/fitcv/config_loader.py` preserves duplicate YAML keys long enough for `src/fitcv/config.py` to reject normalized aliases with different targets, deduplicate same-target repeats, and compile every accepted alias directly to its terminal canonical value. Cycles and ambiguous terminal targets fail closed.
- Run overlays use the same normalized policy contract and override global mappings only after both sources validate. Global promotion compiles the complete candidate map before one atomic replacement.
- `src/fitcv/semantic_snapshot.py` owns runtime semantic projection. Stage reuse hashes only exact consumed projections plus stage contracts, so unrelated synonym edits do not invalidate unaffected work while a changed terminal value refreshes every consuming stage.
- Synonym-triage reuse hashes normalized field, alias, terminal canonical, sorted candidate canonicals, six-decimal confidence, status/conflict gates, and provider/model/wire contract. Whole-overlay fingerprints remain observability metadata only.

Ranking-v2 ownership:

- `config/policy/ranking.yaml` is the sole mutable owner of ranking policy versions, baseline weights, six structured-factor weights, declared-preference component weights, absolute missing-value defaults, and fit-label thresholds.
- `src/fitcv/ranking_contract.py` owns exact policy validation, effective location/language weight projection, normalized factor records, `structured_fit`, `baseline_fit`, deterministic `baseline_fit_label`, total ordering, compatibility adapters, and `ranking_contract_fingerprint`.
- production mode is `holistic_ai_only`: `holistic_ai_fit` determines `baseline_fit`; structured factors remain versioned diagnostics until a later approved mode changes policy.
- new Stage 6 runs use `ai-only-finite-ai-score-fingerprint-url-v1`: valid finite `ai_score` is the sole ordering authority, then `raw_job_fingerprint ASC`, then `job_url ASC`. Vector evidence never enters baseline score, label, fingerprint, or tie-breaks.
- canonical writes use `baseline_fit`, `baseline_fit_label`, and `baseline_rank`. `final_score`, `fit_label`, and `final_rank` exist only at explicit legacy read/export boundaries.
- ranking owns baseline labels. CV Generation reads the persisted label, or derives it from persisted `baseline_fit` when needed for diagnostics; it does not rerank or reapply a fit gate.

Ranking uses the canonical AI score and deterministic identity tie-breakers. Candidate-declared profile preferences remain prompt context; historical per-job ratings and learned policy records are inert and do not affect new ranking.

Shortlist ownership:

- `src/fitcv/vector_search.py` owns one deterministic `vector_cosine_v1` retrieval order over eligible jobs with valid candidate/job embeddings.
- production shortlist rows contain real cosine evidence only; missing or invalid embeddings reduce coverage instead of creating synthetic rows.
- below-cutoff audit rows exist only in the versioned shortlist stage artifact. They never enter checkpoints, shortlist persistence, AI scoring, ranking, exports, or fit labels.
- full-run and continuation paths share the same production row contract; continuation preserves prior completed stage artifacts without persisting audit rows in checkpoint state.
- Requirement-aware Shortlist keeps standalone diagnostics for display and passes item-level findings from selected compound branches to Ranking after applying parent qualifiers. Older checkpoints without scoped findings do not promote standalone diagnostics to proof.
- Requirement-aware Shortlist uses the deterministic shortlist proof adapter: all attested support, partial, and contradictory findings survive lexical relevance pool limits. Semantic relevance is deferred intentionally to downstream CV evidence retrieval; requested alignment remains configured, zero shortlist embeddings are not a provider fallback, and provenance records this execution mode.
- `scripts/benchmarks/benchmark_semantic_embedding_retrieval.py` report schema v3 separates active proof (`--mode shortlist`, no model probe or embedding calls) from the CV evidence retrieval kernel (`--mode cv`, cold/warm/provider-unavailable measurements). Standalone batching and hot-path microbenchmarks are explicitly outside active retrieval timings. `--mode all` includes both paths and synthetic smoke; `--provider-mode controlled` uses only deterministic local fixtures. Historical v2 warm/cache metrics measured a different Shortlisting execution contract and are not directly comparable.
- CV generation validates handed-off evidence against the current profile before optional retrieval. Composer and Validator receive requirement-specific qualifier gaps from the same scoped findings as Ranking.

## Prototype Control-Plane Contract

`docs/fitcv-settings-ui-prototype.html` is the non-navigation frontend contract
for Settings, Runs, Run Details, and Pipeline Results. Backend ownership is
normalized so the browser consumes resources instead of reconstructing state
from HTML, JSON blobs, exports, or artifacts.

### Normalized SQLite Ownership

Control-plane schema version `10` owns query-critical state in constrained
tables:

- `candidate_profiles`: selectable profile catalog and seed provenance
- `pipeline_runs`: lifecycle, display detail, archive state, partial-completion
  marker, capabilities source, and versioned query projections
- `run_inputs`: immutable uploaded job/profile/settings snapshots
- `run_stage_executions`: exactly six prototype stage rows per Run
- `run_jobs`: stable per-input job identity and current stage/CV/evaluation refs
- `run_job_stage_results`: one job-stage outcome projection per stage
- Worker progress snapshots use an explicit stage-delta boundary: changed job-stage
  results, result aggregates, checkpoint, and lifecycle fields commit together, while
  unchanged result rows are left untouched. Direct and legacy snapshot entry points
  retain full-snapshot behavior.
- `cv_versions`: versioned generation state, input fingerprint, metadata, and
  persisted file/content evidence
- `cv_evaluations`: LLM evaluation status, score, classification, and evidence
- `cv_review_events`: immutable transitions including independent `stretch`
  review state
- `bookmarks`: durable bookmark plus display snapshot
- Existing rating and learned-policy tables may remain in deployed databases as inert historical records; active run and bookmark projections do not read them.
- `idempotent_actions`: durable request reservation and replay result
- `run_attempts`: exclusive active run-attempt ownership (`ux_run_attempts_active_run`),
  `owner_token`, worker identity/PID, queue job binding, heartbeat timestamps,
  lease expiration, and reconciler diagnostic state

`src/fitcv_cp/run_lifecycle.py` is the public stage/status registry. It owns the
six IDs/order/labels, alias normalization, result-bucket projection, Run display
projection, capabilities, and terminal decision rules used by list, detail,
stage, job, CSV, action, and worker paths.

`initialize_control_plane_database` owns schema creation, migrations, seeds,
and backfills. The local app lifespan and queue worker entry call
`startup_control_plane_database` once per process and database. Startup ensures
the schema and event tables, configures WAL, and scans global process-event
journals once. `ensure_control_plane_database` is a compatibility check for
ordinary run paths; it does not initialize schema, configure WAL, or scan
journals. Run completion and explicit recovery actions retain run-scoped journal
recovery. Direct setup and packaging flows call the initialization/startup API
explicitly. Run lists and admission checks use lightweight summaries
and active-run queries. Explicit detail and export routes retain full
compatibility materialization. Run-job queries apply filters, ordering, and
page boundaries in SQLite before hydrating the selected rows, without reading
PDF content blobs during ordinary listing. Console event routes read only the
requested cursor page and scalar delivery/conflict metadata.

### Runtime Transition Flow

1. Prototype upload trigger validates one JSON/JSONL file and one active
   Candidate Profile, then reserves `runs.trigger` by `Idempotency-Key`.
2. One transaction persists Run, immutable input snapshots, six pending stages,
   and stable `run_job_id` rows before queue submission.
3. Queue failure changes the persisted Run to inspectable failure state; it does
   not erase the Run or report false success.
4. Worker and reporter transitions update Run, stage, job-stage, CV, evaluation,
   and process-event owners at their actual execution boundaries. Worker
   lifecycle status, checkpoint, snapshot, and compatibility stage evidence
   commit through `commit_run_lifecycle_transition` in one SQLite transaction.
5. Terminal projection uses persisted required failures, unresolved jobs,
   partial stages, cancellation, and usable-result count. Partial outputs remain
   queryable after failed/cancelled completion.

The worker progress callback currently receives the pipeline's ordinary
stage-progress summary, which contains completed-stage metadata and stage
transition artifacts but no `export_results`. It therefore takes the
full-snapshot reconciliation path. Worker snapshots can use stage-delta
persistence only when the run is normalized and the snapshot includes export
results, completed-stage metadata, and stage transition artifacts. Legacy run
records and partial snapshot shapes use the full-snapshot reconciliation path.
The storage layer also selects full reconciliation when any of the six normalized stage rows is missing, stored
stage totals disagree with job-stage results, or the per-job aggregate
contributions are incomplete. Reconciliation restores missing stage rows,
rebuilds aggregate contributions from normalized jobs, and applies the supplied
snapshot in the same lifecycle transaction. Retries and replays are safe:
unchanged job-stage rows do not advance their row revisions or the run's
job-result revision. Cancellation, checkpoint resume, and interrupted commits
use the same atomic boundary.

For a stage delta, `export_results` contains only the changed input
indexes. Preparation serializes those rows before the writer opens; persistence
resolves matching `run_jobs` and prior stage results by those indexes and updates
only affected job-result contributions. The sparse snapshot density benchmark
constructs these changed rows and calls `commit_run_lifecycle_transition`
directly; it measures the storage component and does not exercise the live
worker progress callback. A full aggregate replacement is reserved
for full snapshots or a delta that covers every job in the run. The lifecycle
transaction still verifies the run revision and preserves snapshot, aggregate,
checkpoint, and status atomicity. Direct callers that provide a full snapshot
continue to use the repair-compatible full path.

Each logical lifecycle transition calculates its run-level status, timestamps,
progress, errors, checkpoint, result revision, and compatibility projection
before issuing one final `pipeline_runs` update. That update advances
`row_revision` once; conflicts and failures roll back the snapshot and related
event writes within the same transaction.

#### Operational Read/Export Hot-Path Boundaries

- **Cancellation polling (`get_run_cancellation_state`)**: The worker's
  2-second cooperative cancellation poll reads only
  `json_extract(compatibility_json, '$.cancel_requested_at')` from
  `pipeline_runs` instead of hydrating the full `PipelineRun` record. Empty or
  non-JSON values resolve safely to uncancelled without failing the poll.
- **Bounded determinism history (`list_run_cv_generation_debug_snapshots`)**:
  Terminal CV determinism checks query only non-empty
  `cv_generation_debug_json` strings ordered by `created_at DESC, run_id DESC`
  with `limit=50` (excluding the active run) rather than hydrating full historical
  `PipelineRun` objects via `list_runs`, and tolerate legacy non-dict debug
  payloads.
- **Export transaction preparation and projection gating**: Both
  `update_run_results_export` and `commit_run_lifecycle_transition` (when
  `results_export_json` is supplied) prepare export change detection, structured
  job resolution, and changed `run_jobs` query-projection updates in a read-only
  pass before acquiring `BEGIN IMMEDIATE`. Inside the writer lock, they verify
  run revision, prior export payload, `results_export_dirty`, `run_jobs` count,
  and `run_structured_jobs` aggregate stats; uncontended writes apply only
  changed `run_jobs` updates and one `pipeline_runs` update (skipping
  projection refreshes altogether when export `results` are unchanged and
  `results_export_dirty == 0`), while concurrent modifications fall back cleanly
  to the in-lock full projection rebuild.

### Runtime Hot-Path Benchmark

Run the fixed-data control-plane benchmark from the repository root before a
runtime optimization, preserving the same sizes and iteration counts. Keep
baseline and post-change output files distinct; the focused pair below measures
reuse, sparse snapshots, reconciliation, and schema statements:

```powershell
python scripts/benchmarks/benchmark_control_plane_overhead.py --sizes 100,500 --warmups 1 --iterations 5 --skip-llm-transport --output review-output/control-plane-runtime-reuse-before-20261214.json
```

The paired runs use generated SQLite fixtures and make no provider calls. The
ranking section exercises production `fitcv.pipeline._collect_ranking_reuse_fingerprints`
and `fitcv.pipeline._IndexedRankingReuseMapping.prefetch` for fresh, resumed,
and ranking-only workloads with representative synthetic profile, evidence, and
job fixtures; it reports ranking fingerprint/evidence collection separately
from pipeline lookup calls and time, plus their combined component total,
fingerprints, SQL statements, connections, rows, and matches. It does not invoke
the worker-side precollector, `run_pipeline` end-to-end, or provider inference;
tests verify that ordinary worker execution no longer duplicates that collection.
Snapshot cases exercise `commit_run_lifecycle_transition` and cover 1%,
10%, 50%, and 100% changed result rows at every configured run size. Preparation
latency ends when the pure snapshot preparation reaches its first SQLite
connection. Writer wait measures `BEGIN IMMEDIATE` acquisition; lock hold runs
from successful acquisition through commit or rollback. The snapshot cases run
concurrent run-detail reads against the snapshot run while refreshing
`RUNNING` status on a separate seeded run to represent reader and heartbeat
pressure.

For the focused reuse/snapshot/reconciliation comparison, the paired commands
used sizes `100,500`, one warmup, and five iterations:

```powershell
python scripts/benchmarks/benchmark_control_plane_overhead.py --sizes 100,500 --warmups 1 --iterations 5 --skip-llm-transport --output review-output/control-plane-runtime-reuse-before-20261214.json
python scripts/benchmarks/benchmark_control_plane_overhead.py --sizes 100,500 --warmups 1 --iterations 5 --skip-llm-transport --output review-output/control-plane-runtime-reuse-after-20261214.json
```

Compare only reports from the same benchmark revision and workload boundary.
The paired artifacts record the lifecycle-path measurements; tests establish
that preparation occurs before the transaction and atomicity is preserved.
Compare p50, p95, and maximum latency, preparation time, writer wait and hold,
SQL counts, connections, and materialized rows between paired reports. Reduced
inferred work or query budgets alone do not prove an end-to-end speedup. These
local synthetic fixtures do not establish production workload distributions,
provider latency, cold-cache behavior, real queue contention, or C-level SQLite
pages scanned; validate correctness and production-like behavior separately.

The focused reuse/reconciliation baseline was also captured with sizes `100,500`,
one warmup, five iterations, and provider transport disabled. Its post-change
artifact is `review-output/control-plane-runtime-reuse-after-20261214.json`.
On the synthetic 500-job, 1%-delta case, p50 fell from 25.997 ms to 22.355 ms,
materialized rows from 610 to 115, and writer-lock p50 from 17.025 ms to 12.268
ms. At 100% verified ranking-checkpoint coverage, indexed requests fell from
250 to zero; the fixture returned all 2,000 ranking hits when the requested
limit was 2,000. Reconciliation of a legacy failure intent behind 600 newer
events made zero broad `get_events` calls and observed the intent. Initialized
reuse writes issued zero DDL statements, down from three in the baseline.
These are deterministic local fixture measurements, not provider or production
latency guarantees. The compatibility API still returns a plain mapping without
per-fingerprint `unresolved` status; callers must request a sufficient result
limit.

For the operational read/export hot-path pair (`--sizes 100,500 --warmups 1 --iterations 5 --skip-llm-transport`),
pre-lock export projection preparation reduced SQLite writer-lock hold time on
the 500-row changing export workload (`update_run_results_export`) from p50
`692.995 ms` (`p95=700.571 ms`, `max=701.431 ms`, `1,003` in-lock rows returned,
`1,058,711` in-lock payload bytes, `5` in-lock SELECTs, `503` in-lock DML) to p50
`43.645 ms` (`p95=139.723 ms`, `max=162.417 ms`, `3` in-lock rows returned,
`164,477` in-lock payload bytes, `3` in-lock SELECTs, `501` in-lock DML) while
total end-to-end latency remained comparable (`905.689 ms` vs `899.843 ms` p50).
On `commit_run_lifecycle_transition` with a changing 500-row export, writer-lock
hold fell from p50 `701.867 ms` (`p95=756.747 ms`, `max=763.218 ms`) to p50
`37.575 ms` (`p95=66.530 ms`, `max=72.804 ms`), in-lock rows fell from `1,004` to
`3`, and in-lock payload bytes fell from `1,245,546` to `351,296`. Repeated
500-row identical `update_run_results_export` writes recorded `0` projection
refreshes, `1` in-lock DML, `4.399 ms` p50 writer-lock hold, and p50 latency
down from `124.625 ms` to `24.260 ms`. Within the same benchmark run,
`get_run_cancellation_state` reduced SQLite payload returned per read from
`99,294` bytes (`get_run`) to `1,180` bytes (p50 `8.054 ms` vs `9.415 ms`, both
`2` SELECTs including schema verification), and
`list_run_cv_generation_debug_snapshots(..., limit=50)` over 64 historical runs
with 16 KiB unrelated compatibility payloads each reduced read latency from
`32.193 ms` (`list_runs(limit=50)`, `2` SELECTs, `105` rows, `1,056,930` bytes)
to `11.546 ms` (`1` SELECT, `50` rows, `140,100` bytes).

Lifecycle snapshot rows, stage aliases, evidence payloads, and deterministic
JSON serialization are prepared before the lifecycle writer opens its SQLite
connection. The transaction still checks the expected run revision, resolves
current run and stage state, validates incremental projections, and applies
snapshot rows, lifecycle status, checkpoint, and event writes atomically. A
revision conflict therefore rejects the prepared value before any snapshot
write; preparation never carries authorization decisions across revisions.

Large durable checkpoint JSON strings use lossless SQLite storage encoding
starting with control-plane schema 13. The existing public checkpoint schema,
replay identities and digest rules are unchanged. Only beneficial strings
of at least 256 KiB are encoded (fast zlib level 1, base64, version, original
byte count and SHA-256); the decoder bounds output to the attested size and
rejects corrupt/truncated streams. Checkpoints above the 512 MiB codec cap
or without a size benefit remain plain, as do earlier schema-12 records.
Ordinary summary/status/settings/event updates do not decode or re-encode
the checkpoint. Large checkpoint replacements compress before the writer
lock, trading some pre-lock CPU for less SQLite storage and write pressure.

Startup accepts schema 12, leaves existing checkpoint data untouched, and
advances the schema gate to 13 without rebuilding v12 result aggregates.
Older application/worker versions reject schema 13 rather than risk
misreading a compressed checkpoint as empty continuation state. A downgrade
therefore requires a pre-upgrade database backup; do not lower `user_version`
manually. Full-detail/resume/replay reads return the original JSON string.

#### Run-Attempt Ownership and Reconciliation Semantics

Reconciliation enumerates active, unarchived runs from the normalized run
table, so terminal history volume cannot push an older active run outside a
recent page. Retry publication and deferred eligibility events are read by
attempt identity from the event store; the bounded audit-history page is not
used to decide whether that attempt has a pending publication. A retry with a
future `not_before` timestamp is persisted as deferred and returns immediately.
Later passes recheck queue state and publication idempotency before using the
stable retry job ID. Attempt owner fencing remains authoritative for lifecycle
changes.

Legacy attempt, failure-intent, and reconciliation-diagnostic events are fetched
through a targeted run-scoped query when normalized state needs compatibility
recovery; unrelated audit operations and the recent-event pagination cap do not
participate. The public audit-event listing keeps its cursor and page contract.

`src/fitcv_cp/run_attempt_store.py` owns durable lease, claim, renewal,
verification, release, reconciliation-transition, diagnostic, and listing SQL
for `run_attempts`. `sqlite_store.py` remains the compatibility facade for
existing callers and retains the shared SQLite connection, schema validation,
and table initialization primitives; the extracted operations use those same
primitives and keep their existing transaction boundaries.

`execute_pipeline_run` claims exclusive ownership in `run_attempts` with a
unique `owner_token` before marking a run `running` or starting pipeline stages.
Duplicate or concurrent execution attempts for a run that already has a live
`running` owner are rejected (`run_attempt_rejected`) without mutating run state
or disturbing the active worker.

- **Quiet-active attempts**: a worker background heartbeat thread renews
  `heartbeat_at` and `lease_expires_at` in `run_attempts` independently of
  pipeline event emission or cooperative checkpoints, keeping long quiet provider
  calls alive without flooding `process_events`.
- **Expired attempts**: `reconcile_abandoned_attempts` marks an attempt
  abandoned and retries or terminalizes the run only when both persisted
  ownership (`lease_expires_at < now`, verified atomically in SQLite) and
  connected queue state (`terminal`, `missing`, or unbound) prove no worker
  remains responsible. Requeued retries update `pipeline_runs.queue_job_id` so
  subsequent reconciler ticks track the replacement queue job.
- **Uncertain ownership**: missing/unparseable lease timestamps, active queue
  jobs (`queued`, `started`, `deferred`), or unverified cross-process `inline-`
  jobs preserve the current run state and record a deduplicated, retryable
  `run_reconcile_diagnostic` event (`ownership_uncertain` or
  `queue_job_still_active`).
- **Disconnected queue**: Redis/RQ connection, timeout, or unconfigured-URL
  errors are classified as `disconnected` (never `missing`), preserving run
  state and recording a retryable `queue_disconnected` diagnostic until the
  queue backend reconnects.
- **Lost ownership and fencing**: workers verify `owner_token` ownership at
  heartbeats, cooperative cancellation checks, progress callbacks, checkpoints,
  and terminal commits. If an attempt is superseded or abandoned externally, the
  stale worker aborts via `AttemptOwnershipLostError` without overwriting
  `pipeline_runs`. When a run remains `running` (or `queued` with a dead queue
  job) after its attempt released or lost ownership without run completion,
  reconciliation recovers it safely without double-requeuing active queued retries.

CV regeneration follows the same reservation rule: a child `cv_versions` row is
persisted before enqueue, queue failure becomes `generation_failed`, successful
generation stores downloadable content, and evaluation/review transitions occur
separately. A generated CV therefore does not imply `strong`, `stretch`, or
approval.

### Console, Artifacts, And Retention

`process_events` is the immutable Console chronology SSOT. Cursor APIs project
it without creating a second UI ledger; Clear View is browser-local only.
Artifacts and debug bundles remain downloadable/redacted evidence. They never
override normalized lifecycle, counts, capabilities, or review state.

Permanent archived-Run deletion is atomic. Run input, stage, job, job-stage,
CV, evaluation, review, and interest rows cascade through foreign keys.
Bookmarks use `ON DELETE SET NULL` and retain their source fingerprint/display
snapshot. Immutable process events remain audit evidence rather than becoming a
mutable child collection.

Existing `/admin/runs` and historical export/review routes remain compatibility
surfaces. `/admin/settings` and its canonical JSON routes own prototype behavior;
legacy routes may delegate to shared owners but may not create divergent truth.

## Portability and Routing

- backend portability: sqlite execution path is selected through control-plane backend runtime resolution
- provider portability: model routing is owned by `config/runtime/control_plane.yaml` and resolved by the internal LLM runtime
- local provider portability: narrow user overlay changes provider/model routes without copying full config
- secrets: FitCV Local uses Windows Credential Manager; developer/server mode uses environment variables
- ranking, enrichment, and CV workflow adapters share bounded worker-scoped LLM
  transports; request leases defer client disposal until active calls settle.

## Orchestration and Observability

- queue orchestration is supported by default with persisted run/orchestration bindings
- structured run events and stage artifacts back operator inspection flows
- Process events are persisted locally in SQLite (with the existing journal fallback) and are the source for the run console and diagnostic downloads. No external trace exporter or delivery worker is configured.
- stage-transition artifacts use pipeline schema `stage_transition_artifacts_v8`; checkpoint schema remains v1 with centralized legacy ranking adaptation
- operator-facing exports are primary inspection evidence surfaces
- CV analysis and generation share the `stage_execution_trace` family; `cv-generation-trace.json` is canonical, while the legacy trace route remains read-only compatibility

## Related Docs

- [setup.md](setup.md)
- [configuration.md](configuration.md)
- [pipeline.md](pipeline.md)
- [component_boundaries.md](component_boundaries.md)


## Patch Notes

- checkpoint resume now prefers explicit completed-stage checkpoint metadata over payload-shape inference when available
- CV-generation env overrides now resolve from one route owner
- role-taxonomy neighbor scoring now uses configured runtime taxonomy consistently across ranking/evidence, including run-scoped overlay parity
- embedding reuse now treats fallback-capable provider mode as non-reusable by default
- sqlite helper consolidation landed for local path wrappers; remaining cleanup focuses on deleting stale compatibility residue rather than preserving alternate backend paths
- large cleanup refactors such as pipeline-stage-runner adoption and reuse-engine deletion remain deferred; current characterization shows these modules are not imported by active `src/` or `tests/` surfaces




## Frontend Architecture (`/app`)

The modern FitCV frontend is a Single-Page Application (`frontend/src/`) built with React 19, TypeScript, and Vite, served under `/app` by FastAPI:

- **Route Discovery & Registry (`frontend/src/app/route-registry.ts`)**: Discovers feature route modules dynamically across `frontend/src/features/**/route.tsx`, sorting by `order` without duplicated registries.
- **Application Shell (`frontend/src/app/app-shell.tsx`)**: Integrates grouped navigation (`Workspace`, `Settings & System`), responsive mobile drawer, accessible dark/light theme switching, and global toast/notification panels.
- **Transient Notifications (`frontend/src/state/notifications/index.ts`)**: Session-scoped client-owned projection with priority deduplication (`action:{action_id}`, `event:{event_id}`, `state:{source_type}:{source_id}:{revision}:{state}`, `request:{operation}:{source_id}:{errorCode}:{attemptIdentity}`), unread tracking, mark-as-read, dismiss-one, clear-all, and hidden zero-badge rule.
- **Production Slices**:
  - `candidate-profile`: staged profile creation (upload, baseline, derived, confirm) and catalog.
  - `scans`: tracked companies, scan trigger, output inspection (table/json), and lifecycle actions.
  - `runs` / `run-detail`: run submissions, execution progress, stage cards, job outcomes, and event console. Active Run Details polling refreshes run summary and incremental cursor events, and gates `GET /runs/{run_id}/jobs` refreshes on `job_result_revision` (skipping unchanged active-poll job fetches while refreshing on revision advances including same-count replacements, falling back when revision metadata is absent, and preserving terminal, `awaiting_continue`, cancellation, manual Refresh/Retry/CV-action, and filter-change refreshes with request-identity stale-response rejection and same-query error retention).
  - `job-evaluation`: suitability and fit evidence review, and filtered exports.
  - `cv-review`: grounded CV generation history, safe text/markdown preview renderer, attachment download, and review decisions.
  - `bookmarks`: saved job workspace, search/filtering, and CSV/full-data exports.
  - `synonyms`: supporting alias taxonomy policies, suggestion review queue, and backup management.
