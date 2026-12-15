---
doc_id: observability
doc_type: operator-guide
explains:
  features:
    - inspection_debugging
    - trigger_run_management
  components:
    - src/fitcv
    - src/fitcv_cp
---

# Observability

FitCV’s observability model is centered on **run truth**, **stage-owned
artifacts**, and **persisted event timelines**. There is no separate agent console; LLM-backed stages use the same run-detail,
export, and event surfaces that operators already use for the rest of the
pipeline.

This page is the front-door guide for operators and developers who want to
understand what the system did, why it did it, and where LLM runtime behavior
is visible.

## Setup Observability (Quick Start)

Use this section when bootstrapping local/dev observability from zero.

### 1) Prerequisites

- Running FitCV control plane and worker environment
- Python environment with project dependencies installed
- Optional: local OTLP collector endpoint (example: `http://localhost:4318/v1/traces`)

### 2) Set environment variables

Minimum useful baseline:

```powershell
$env:FITCV_LANGFUSE_ENABLED="true"
$env:FITCV_LANGFUSE_BASE_URL="http://localhost:3000"
$env:FITCV_LANGFUSE_RICH_IO_ENABLED="true"
$env:FITCV_OTEL_ENABLED="true"
$env:FITCV_OTEL_EXPORTER_OTLP_ENDPOINT="http://localhost:4318/v1/traces"
$env:FITCV_OTEL_SERVICE_NAME="fitcv-control-plane"
```

If Langfuse/OTel not needed, you may disable with:

```powershell
$env:FITCV_LANGFUSE_ENABLED="false"
$env:FITCV_OTEL_ENABLED="false"
```

### 3) Start stack

Use normal project startup flow (web + worker). After boot, open:

- `/admin/runs`
- `/admin/runs/{run_id}`

### 4) Validate run and event flow

Run checker script:

```powershell
python -m pytest tests/test_fitcv_cp/test_reporter.py tests/test_fitcv_cp/test_run_detail_output_availability.py -q
```

Exit code meaning:

- `0`: healthy
- `2`: alert
- `3`: checker runtime/request failure

### 6) Validate effective runtime environment

If status looks wrong, print effective values from process shell:

```powershell
Write-Host "FITCV_LANGFUSE_ENABLED=$env:FITCV_LANGFUSE_ENABLED"
Write-Host "FITCV_LANGFUSE_BASE_URL=$env:FITCV_LANGFUSE_BASE_URL"
Write-Host "FITCV_LANGFUSE_RICH_IO_ENABLED=$env:FITCV_LANGFUSE_RICH_IO_ENABLED"
Write-Host "FITCV_OTEL_ENABLED=$env:FITCV_OTEL_ENABLED"
Write-Host "FITCV_OTEL_EXPORTER_OTLP_ENDPOINT=$env:FITCV_OTEL_EXPORTER_OTLP_ENDPOINT"
Write-Host "FITCV_OTEL_SERVICE_NAME=$env:FITCV_OTEL_SERVICE_NAME"
```

## Typed CV diagnostics

Inspect CV generation records through their structured diagnostics and lifecycle fields before reading operator messages. The diagnostic registry is authoritative for classification; messages explain the event but are not parsed to recover a reason. Check `diagnostics`, `primary_diagnostic`, and the independent content, technical, review, PDF, persistence, and draft-disposition fields.

A quarantined validation draft may be inspected or used as retry context when persistence succeeded, but it is never an accepted artifact and must not appear in accepted downloads, submission exports, review approval, or reuse cache results. If quarantine persistence fails, preserve the original validation diagnostic and record the typed persistence failure separately.

Strict OpenSpec validation checks artifact consistency only. Backend evidence still requires focused tests, migration round-trips, lifecycle/failure-path checks, and targeted PDF acceptance; browser output is not backend proof.

## Core Observation Surfaces

### Runs list

`/admin/runs`

Use this page to find the run, its current status, trigger mode, and whether it
is worth drilling into immediately.

### Local navigation request failures

The Runs page distinguishes an HTTP error response from a rejected network
request and from an unusable response. A rejected request means the browser did
not receive a usable HTTP response; it does not identify Vite, the backend, or
the browser as the cause. In development, compare the same route through Vite
with a direct backend request and inspect the Vite proxy log. Packaged mode uses
the loopback backend directly and does not use Vite.

Runs diagnostics include the path without query values, the observation time,
an HTTP status or validated API error code when available, and a request ID.
Vite proxy errors and backend storage-failure logs use that same ID and log only a
route prefix, method, and safe error class/code. They omit request bodies,
credentials, and search values. Retry remains an explicit user action;
the client does not automatically repeat failed or uncertain requests.

### Run detail

`/admin/runs/{run_id}`

This is the main observability surface. It combines:

- timeline events
- stage progress
- run health summaries
- stage-quality metrics
- run exports
- stage-artifact downloads
- synonym overlay and review-adjacent surfaces

For most debugging, start here before opening raw JSON exports.

Long-running provider work emits stage-owned liveness events without creating new
LLM calls: `enrich_heartbeat` during fresh enrichment and
`cv_generation_heartbeat` while CV-generation futures remain pending.
Both report bounded counts, elapsed time, heartbeat interval, configured concurrency,
and effective concurrency at roughly 15-second cadence. Effective concurrency is
bounded by runnable work: enrich batches or generation-ready CV rows.

## Two-Layer Langfuse Observability Model

Observability uses two complementary layers:

- **Layer 1: run-scoped summary surfaces**
  - run/root trace context remains operator entrypoint
  - aggregate summaries such as `pipeline_complete` remain run-level
  - run-summary surfaces avoid duplicating full item-level raw IO
- **Layer 2: item-level evaluable observations**
  - `cv_analysis_item` captures one item observation per candidate-job analysis attempt
  - `cv_generation_item` captures one item observation per candidate-job generation attempt
  - item observations are nested under same run trace for lineage continuity

Item observations support both audiences:

- **reviewers/operators**: readable rendered `input`/`output`
- **automation/filtering**: structured metadata payloads for filters and joins

Bounded payload policy:

- rendered `input` and `output` are capped/redacted through telemetry helpers
- item observations preserve disposition-aware summaries across success and failure paths
- raw chain-of-thought, unbounded provider payloads, and oversized blobs are not stored in item observations
- telemetry degradation must not block primary pipeline execution

Wave 1 verification status:

- focused telemetry and pipeline regression coverage verifies schema, truncation, retry/disposition semantics, and lineage expectations
- one local Langfuse validation pass has verified that the run trace still shows root/run-summary context while nested `cv_analysis_item` and `cv_generation_item` observations expose reviewer-readable rendered IO under the same trace

## OpenTelemetry Export Runtime

FitCV now supports OpenTelemetry export wiring with safe fallback behavior.

Runtime toggles:

- `FITCV_OTEL_ENABLED` (`true`/`false`)
- `FITCV_OTEL_EXPORTER_OTLP_ENDPOINT` (OTLP HTTP endpoint)
- `FITCV_OTEL_SERVICE_NAME` (optional, defaults to `fitcv-control-plane`)
- `FITCV_LANGFUSE_RICH_IO_ENABLED` (`true`/`false`; local startup scripts default to `true` when unset)
- `control_plane.observability.emit_model_routing_diagnostics` (runtime routing event toggle)
- `control_plane.observability.emit_backend_capability_diagnostics` (backend diagnostics event toggle)

Shortlist admission diagnostics are persisted per run. The durable ledger keeps
both admitted and non-admitted rows with the selector strategy, eligibility
policy, policy version, evaluation-pool and assessment fingerprints, coverage
states, Pareto front, admission rank, and decision reason. `shortlist_diagnostics`
and checkpoint manifests may contain bounded samples for fast inspection; use
`GET /runs/{run_id}/shortlist-admissions` (or the store
`query_shortlist_admission_decisions()` API) for complete results. Shadow comparison is
non-authoritative and must not change legacy downstream inputs.
Use `GET /runs/{run_id}/shortlist-admissions/export.json` to download the complete
run-scoped ledger as JSON. Manual Stage 7 selection records its reason, rank, and
score in the CV-generation stage result and run-job projection; it never rewrites
the Ranking stage result.

For requirement-aware coverage, `E` means a reviewed no-support outcome tied
to that occurrence; absent or structurally unassessed categories remain `U`.
Cross-mask admission gives positive core `S`/`P` support a deterministic
priority over zero-positive-support rows without a numeric partial weight.
Inspect the ledger's `exclusion_reason`, `admission_rank`, `shortlist_strategy`,
`eligibility_policy`, and `raw_hit_present` together to distinguish
`capacity_exceeded` from a raw retrieval miss.

Promotion metrics are generated separately from runtime admission with
`scripts/evaluate_requirement_aware_shortlisting.py`. The artifact records
Recall@50 against the full pre-capacity pool, occurrence-level evidence
correctness, `U/T`, contradiction agreement, disagreement, deterministic replay,
latency p95, retrieval cost, frozen input/policy fingerprints, and gate results.
Missing reviewed labels or frozen legacy baselines produce a blocked artifact;
they are not treated as passing or zero-valued metrics.

If production is switched while that artifact is blocked, record the explicit
operator override in a promotion-decision artifact. The override changes the
runtime selector only; it does not change the recorded gate results or close
the evidence task. The rollback target is `legacy_retrieval_v1` with
`legacy_production_v1`.

Collector example:

- local collector endpoint: `http://localhost:4318/v1/traces`
- for remote collectors, set the full OTLP HTTP trace endpoint URL

Fallback behavior:

- if OTel dependencies are unavailable, export is marked degraded
- if exporter endpoint is missing, export is marked degraded
- telemetry degradation does not block stage execution or artifact persistence
- process-event delivery runs at most one process-owned drainer per local app or queue worker process (reused across concurrent runs), remains idle with no polling thread or delivery rows when no external Langfuse sink is configured, and performs bounded shutdown final drain without delaying successful artifact availability
- stage artifacts remain the evidence source of truth

Operator signal stays event- and artifact-driven. Use persisted events,
artifacts, and runtime logs for telemetry troubleshooting.
- `status=degraded`, `degradation_reason=otel_exporter_init_failed`
  - verify endpoint reachability, protocol path, and collector health

Environment precedence note:

- run-detail health cards reflect the process environment used by the active web/worker processes
- shell/system env overrides startup-script defaults
- startup scripts currently default `FITCV_LANGFUSE_RICH_IO_ENABLED=true` for local/dev observability unless explicitly overridden
- if Langfuse/OTel status looks unexpected, see **Setup Observability (Quick Start) -> 6) Validate effective runtime environment**



Langfuse export consumption lanes:

- raw export: keep full fidelity for forensics
- analysis-ready export: filter to rows with meaningful `input` or `output`, plus `:rich_io` rows
  (including exports where `input`/`output` are stringified JSON objects)
- reviewer-first Wave 1 item observations should surface sectioned markdown/text in Langfuse `input`/`output`, while metadata keeps structured backing payloads for filters and joins

Public-repo note: export filtering is intentionally left as a local workflow (use any JSONL tooling) so the public mirror stays minimal.

Pipeline summary quality block:

- `pipeline_complete` rich output now includes `quality_summary` with:
  - acceptance/review/failure distribution and rates
  - analysis-to-generation conversion
  - retry counts

Langfuse latency semantics:

- UI `Latency` is derived from observation/span timing (`start_time` -> `end_time`).
- `:rich_io` payload field `output.latency_ms` is a custom diagnostic metric and is not
  automatically used by Langfuse UI latency unless a timed observation exists.
- Control-plane rich IO ingestion now emits an `observation-create` span for
  high-value events when `latency_ms > 0`, so UI latency and payload latency can
  agree for those rows.

### Control-Plane Structured Diagnostics

Control-plane enqueue and backend-binding paths now emit structured diagnostics:

- `control_plane.backend_execution`
- `control_plane.model_routing`
- `control_plane.backend_fallback_binding`

Current required fields include:

- request identity: `run_id`, `trace_id`, `stage`, `task_part`
- backend/routing facts: backend identifiers, queue/backend run ids, provider/model labels

### Raw run events

`GET /runs/{run_id}/events`

Use this when you want the machine-facing event stream rather than the rendered
HTML timeline. This is especially helpful for tooling, incident review, or
cross-run comparisons.

## LLM Observation By Area

### CV analysis and generation

Main surfaces:

- `/admin/runs/{run_id}/cv-analysis-trace.json`
- `/admin/runs/{run_id}/cv-generation-trace.json`
- `/admin/runs/{run_id}/cv-debug.json`
- `/admin/runs/{run_id}/hitl-review-audit.json`
- `/admin/runs/{run_id}/stage-artifacts.json`
- `/admin/runs/{run_id}/stage-artifacts/cv_analysis.json`
- `/admin/runs/{run_id}/stage-artifacts/cv_generation.json`

`llm_runtime.py` owns one safe `llm_runtime_evidence_v1` projection. Only an
actual shared-runtime call emits evidence. Reuse, replay, resume, reranker block,
and fit-gate skip paths emit zero new evidence. Evidence excludes prompts, raw
responses, headers, credentials, and provider payloads.

### CV analysis trace

`/admin/runs/{run_id}/cv-analysis-trace.json`

Use this for reranker gates, evidence selection, gap computation, readiness, and
analysis failures. It uses `stage_execution_trace` and records stage facts such
as attempts, bounded inputs/outputs, validation, repair, and errors. Current
analysis mechanics do not call `execute_llm_task`, so this trace does not
fabricate LLM provenance or runtime evidence.

### CV generation trace

`/admin/runs/{run_id}/cv-generation-trace.json`

Use this for direct or LangGraph generation calls, retries, bounded runtime
failures, validation, repair, and final generation status. Both adapters feed the
same repo-native result contract and the same `stage_execution_trace` family.
The canonical artifact filename is `cv-generation-trace.json`.

`/admin/runs/{run_id}/agentic-live-trace.json` remains a read-only historical
alias. It uses the same response builder and must not become a second current
writer or semantic contract. Historical nested schema/family values remain
unchanged when old payloads are read.

The trace is bounded. It stores no chain-of-thought, full prompt body, raw
provider response, headers, credentials, or secrets.

Generation debug records expose `cv_content_plan_v1`, content fingerprint,
approved evidence IDs, omitted evidence reasons, target sections, and repair
trace. Generation traces also expose full versus approved evidence item counts,
character counts, and approximate token estimates. Review-required exports expose actionable uncertainty rows and explicit
resolution actions without exposing private source documents. Resolution reuse
is valid only for matching candidate profile revision and source fingerprint;
stale rows remain pending.
Resolution re-analysis records the bounded queue job ID and completion time in
the affected debug record, preserving the original review item identity.

### Timeline and event reasoning

The timeline in run detail and the raw event stream are the best way to inspect:

- stage starts and completions
- checkpoint pauses and continues
- snapshot persistence failures
- agentic fallback or review-related transitions
- HITL review actions (`cv_review_action`)

If something “felt weird” during a run, the timeline is often the fastest way
to locate the exact stage boundary where the behavior changed.

### Markdown quality outcomes

When CV generation is agentic and markdown quality checks are enabled, markdown
consistency outcomes are observable through:

- run detail "Markdown Quality" card
- `cv_generation.json` quality metrics and output counts
- `cv-debug.json` per-record validation snapshots
- `hitl-review-audit.json` review-required reason/action payloads

Outcome semantics:

- blocking markdown issues (for example unsupported bullet markers) route to
  validation failure
- shallow markdown structure routes to `review_required`
- accepted markdown passes both structural and grounding checks

### Mapping suggestions and synonym proposals

The current agentic synonym surfaces are:

- `/admin/runs/{run_id}/mapping-suggestions.json`
- `/admin/runs/{run_id}/synonym-proposals-trace.json`
- `/admin/runs/{run_id}/synonym-proposals.json`
- `/admin/runs/{run_id}/approved-synonym-proposals.yaml`
- `/admin/synonyms/global.yaml`
- `/admin/mapping-suggestions.json`
- `/admin/synonym-proposals.json`

These let you inspect:

- which aliases were detected from run-scoped evidence
- per-alias proposal-generation trace status and degradation
- how those suggestions were grouped into review-ready synonym proposals
- which proposals are still unreviewed versus already actioned
- which approved run-scoped mappings can be exported as overlay YAML

Run detail now also exposes synonym-review operational summaries:

- batch submit summary (`applied`, `skipped`, `failed`)
- apply-approved-to-run summary (`applied`, `skipped`, `failed`)
- promote-to-global summary (`applied`, `skipped`, `failed`)
- promote-to-global classification counts (`new`, `unchanged`, `overridden`)
- triage refresh summary (`triaged`, `reused`, `skipped`, `failed`)
- triage status badge (`fresh`, `partial`, `stale`, `not_generated`)
- advisory recommendation metadata shown per pending proposal
  (`recommended_action`, recommendation confidence, rationale, risk flags)

Recommendation display is advisory-only. Final review and promotion actions
remain explicit HITL submits by the operator.

Run-local application semantics:

- review status changes alone do not imply cross-run canonical mutation
- `Apply Approved to This Run` materializes approved pairs into the run snapshot
  for downstream stage execution
- promote-to-global remains the explicit canonical update path

Promotion semantics are merge/overlay-based:

- exported `approved-synonym-proposals.yaml` is run-approved delta only
- exported `global.yaml` is the full canonical synonym map snapshot
- promote-to-global applies selected delta rows onto the global canonical map
- alias collisions are surfaced as overrides rather than silent replacement

Triage refresh emits run events for timeline/debug usage:

- `synonym_proposal_triage_completed`
  - includes counts (`triaged`, `reused`, `skipped`, `failed`)
  - includes runtime metadata (`provider`, `model`, `wire_api`, `base_url`)

### Synonym proposals trace

`/admin/runs/{run_id}/synonym-proposals-trace.json`

Use this when debugging proposal-generation flow quality rather than reviewing
proposal payload content itself.

This artifact follows the same shared stage-execution trace contract as:

- `cv-analysis-trace.json`
- `cv-generation-trace.json`

Its `step_id` is `synonym_proposals`, and it captures:

- proposal-generation attempt status
- alias-scoped records
- persistence degradation status such as `bundle_only_degraded`

### Settings and runtime context

The main runtime-context surface is:

- `/admin/runs/{run_id}/settings-used.json`

Route handlers stay in `src/fitcv_cp/app.py`. Shared review/export shaping now
lives in `src/fitcv_cp/app_run_support.py`, while shared worker snapshot payload
builders live in `src/fitcv_cp/worker_run_support.py`.

Use it to answer:

- which effective settings this run actually used
- whether a per-run override changed behavior
- whether synonym overlay or prompt/runtime configuration influenced the result

## Recommended Observation Workflow

When debugging a surprising run:

1. open `/admin/runs/{run_id}`
2. scan run status, run health, and stage progress
3. read the timeline around the first suspicious transition
4. open `stage-artifacts.json` for stage-owned truth
5. open `cv-analysis-trace.json` if the issue starts before generation
6. open `cv-generation-trace.json` for direct or LangGraph generation runtime, retry, or validation issues
7. open `synonym-proposals-trace.json` when proposal persistence or proposal
   generation status looks degraded
8. open `cv-debug.json` for the broader CV-generation ledger
9. open `hitl-review-audit.json` for review queue status and action history
10. inspect the run detail "Markdown Quality" card when quality drift or shallow
    outputs are suspected
11. open `settings-used.json` if behavior may be config-driven
12. open mapping-suggestion or synonym-proposal exports if the issue is
   taxonomy-related

## What Each Surface Is Good At

- run detail HTML:
  - fast human triage
- raw events:
  - sequence reconstruction and tooling
- CV analysis trace export:
  - analysis-stage attempt, evidence-selection, and pre-generation debugging
- CV generation trace export:
  - direct or LangGraph attempt, retry, bounded failure debugging, and shared
    stage-execution trace inspection
- synonym proposals trace export:
  - proposal-generation attempt and persistence-degradation debugging
- stage artifacts:
  - stage-owned truth
- CV debug export:
  - compact CV-generation ledger and per-job debug records
- HITL review audit export:
  - run-scoped `review_required` queue, pending/resolved status, and operator
    action history (`approve`, `regenerate_once`, `reject`)
- Markdown Quality card:
  - compact view of markdown-quality review-required and blocking outcomes
  - sample reasons to accelerate triage before drilling into raw artifacts
- settings-used export:
  - runtime context and override visibility
- mapping-suggestions and synonym-proposals exports:
  - agentic taxonomy and review surfaces

## Important Boundaries

- run-detail labels are derived views, not the source of semantic truth
- stage artifacts are the primary source for stage-owned decisions
- run-scoped persisted fields and export endpoints are artifact SSOT
- `artifacts/live_run_<run_id>/` is deterministic local evidence mirror/cache, not authority

## Local Artifact Mirror

Terminal runs now mirror available run artifacts to local filesystem:

- `artifacts/live_run_<run_id>/`

Mirror content is generated from run-scoped persisted payloads and event history.
Mirror does not redefine artifact contracts.

When historical runs are missing mirror folders, backfill with:

```powershell
python scripts/backfill_live_run_artifacts.py --run-id <run_id> --dry-run
python scripts/backfill_live_run_artifacts.py --run-id <run_id>
```

Backfill command behavior:

- terminal runs only (`succeeded`, `failed`, `cancelled`)
- idempotent: existing mirror folders are skipped
- summary output reports `created`, `skipped_existing`, `missing_payload`, `errors`

## Ranking and CV Artifact Evidence

Inspect `stage-artifacts.json` first for the ranking-owned
`stages.ranking.ranking_cv_handoff` block. Each complete item carries the
`handoff_fingerprint` plus rank, score state, qualifiers, evidence IDs,
confirmed gaps/unknowns, profile revision, ranking versions, and source
provenance. The CV analysis record echoes that handoff so worker-boundary
regeneration can be checked against the persisted ranking decision.

CV lifecycle triage must keep these outcomes separate:

- `generation_status`: generation and validation result
- `pdf_status`: native or external render proof result
- `submission_clearance`: final submission gate

`pdf_status=generated` requires recognized renderer identity, matching content
checksum, complete render proof, and one-page acceptance. Missing or unpinned
external converter provenance is a blocked release-gate condition, not a
successful PDF. `submission_clearance=blocked` is expected while review, PDF,
or generation prerequisites remain incomplete.

## Related Docs

- [api.md](api.md)
- [usage.md](usage.md)
- [pipeline.md](pipeline.md)
- [architecture.md](architecture.md)

## Run Attempt Ownership and Retry Publication

Workers hold a persisted attempt lease while executing. A failed worker records
the intent in the `run_attempts` row with one conditional transaction matching
`attempt_id`, `run_id`, `owner_token`, and `status=running`. The
`run_attempt_failure_intent` history event is best effort; reconciliation can
recover from the durable row even when that event is missing. It marks both the
attempt failed after queue state confirms owner exit. Retryable failures with
remaining capacity keep the run eligible while the reconciler applies the
configured retry policy and stable queue identity; permanent or exhausted
failures terminalize the run. Cancellation and uncertain queue publication
continue to fence retry publication. If the intent write fails or ownership
changed, no intent event is emitted and normal expired-attempt recovery remains
eligible.

Worker checkpoints and terminal lifecycle commits carry the current attempt
owner token and run row revision. SQLite checks both in the same transaction as
the checkpoint or terminal data. Required terminal artifacts are committed with
the outcome before attempt release or succeeded-scope reuse publication. A
transient release failure remains retryable. Journal recovery and reporting run
after commit; their failures are logged for independent recovery and do not
change the committed lifecycle result.

Retry publication is observable in the run event history:

- `run_retry_intent` with `outcome=pending` means the intent was persisted
  before publication.
- `run_retry_publication` with `outcome=accepted` means enqueue returned
  successfully or lookup found the stable retry job ID.
- `outcome=rejected` means publication was definitely rejected by the enqueue
  call; this confirmed rejection can be retried with the same stable job ID.
- `outcome=uncertain` means acceptance could not be established. Reconciliation
  checks the same stable job ID and does not republish when lookup is missing,
  unavailable, or inconclusive. A missing lookup cannot prove that a timed-out
  publication was rejected. Pending intents with a missing lookup also remain
  uncertain; only a recorded confirmed rejection permits a retry.
- `failure_intent_owner_exit_uncertain`, `queue_disconnected`, and
  `ownership_uncertain` diagnostics mean reconciliation is preserving the run
  while it waits for stronger evidence.

An accepted publication can remain pending in run metadata if a worker changes
the run before the reconciler's revision check. The stable job ID remains in
the event history for follow-up reconciliation, which preserves the newer run
state. Stable IDs help identify duplicate publication attempts, but delivery
semantics depend on the queue backend; this workflow does not promise exactly
once execution without a queue guarantee.
