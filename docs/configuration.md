---
doc_id: configuration
doc_type: operator-guide
explains:
  features:
    - cv_system
    - settings_system
    - trigger_run_management
  configs:
    - .env
    - config/policy/eligibility.yaml
    - config/runtime/control_plane.yaml
    - config/runtime/pipeline.yaml
---

# Configuration

FitCV uses layered configuration with clear ownership boundaries.

## Scan Provider Catalog

`config/scan_catalog.yaml` is the sole catalog SSOT. Runtime code loads typed
records from it; Python, API, React, and database code must not add production
company rows.

### Top-level fields

| Field | Purpose |
|---|---|
| `schema_version` | Catalog schema version. |
| `catalog_source` | Catalog origin, currently `bundled`. |
| `catalog_revision` | Revision identifier. Bump when catalog identity, URL, provider, or capability changes. |
| `companies` | Company catalog records. |

### `companies[]` fields

| Field | Purpose |
|---|---|
| `catalog_id` | Stable company identity. Keep unchanged after publication. |
| `company_name` | Display name. |
| `careers_url` | Canonical HTTPS ATS careers/job-board root. |
| `provider_id` | Provider routing identity. |
| `provider_label` | Display label. |
| `trackable` | Whether users may track and scan the company. |
| `discovery_only` | Whether the record is discovery-only and excluded from runtime scanning. |
| `verification.status` | Verification state: `verified`, `quarantined`, or `discovery_only`. |
| `verification.checked_at` | Date of latest verification. |
| `verification.evidence_ref` | Redacted verification evidence path. |

Credentials and arbitrary endpoints are not catalog fields.

### ATS URL guidance

Use the provider's canonical HTTPS job-board root, not an individual job URL or
tracking link. Current catalog examples include:

- Ashby: `https://jobs.ashbyhq.com/<organization>`
- Greenhouse: `https://job-boards.greenhouse.io/<organization>`
- Gem: `https://jobs.gem.com/<organization>`
- Personio: `https://<organization>.jobs.personio.de`

Keep provider-specific URL rules owned by `fitcv.job_sources`; this table
documents catalog expectations, not a second provider-routing implementation.

Maintenance flow:

1. Edit only `config/scan_catalog.yaml`; keep IDs stable.
2. Bump `catalog_revision` for identity, URL, provider, or capability changes.
3. Run `python -m pytest tests/test_fitcv_cp/test_scan_contracts.py -q`.
4. Run bounded, read-only provider probes and add redacted evidence under
   `docs/superpowers/evidence/`. Never record payloads, headers, cookies, or
   secrets.
5. Keep failed profiles `quarantined`; they remain visible but cannot be
   tracked or scanned. Keep discovery-only records out of runtime providers.
6. Re-run Scan, persistence, worker, API, and frontend checks after catalog
   changes. Automated tests remain network-free.

## Primary Runtime Inputs

- FitCV Local packaged defaults plus user-owned local controller overlay
- trigger base config file (`config_path` in `/runs` request; default `.env.yaml`)
- persisted control-plane settings (`/admin/settings` and `/settings` surfaces)
- per-run trigger overrides (`config_overrides` in `/runs`)
- process environment variables for backend/provider credentials and runtime toggles

## Runtime Queue Truth

- Approved Option 1 local/packaged Scan execution uses the existing inline
  `LocalJobExecutor`; it does not require `REDIS_URL` or reachable Redis.
- Server/Docker Scan remains Redis/RQ-backed.
- Non-Scan Run, Candidate Profile, and CV regeneration remain Redis/RQ-backed.

## Fresh Control-Plane Database

FitCV Local supports one explicit fresh-database cutover command:

```powershell
fitcv-local --reset-database
```

The flag writes versioned `operation=reset_database` state to
`%APPDATA%\FitCV\pending-operation.json`. On startup, before normal application
construction, FitCV Local:

1. requires the current SQLite file to exist;
2. creates a normal `fitcv-reset-<UTC timestamp>.fitcv.zip` backup;
3. copies the matched `fitcv.sqlite3`, `fitcv.sqlite3-wal`, and
   `fitcv.sqlite3-shm` set when present;
4. retires that matched set under
   `<data-root>\backups\database-reset-<UTC timestamp>`;
5. removes the active matched set only after backup succeeds;
6. creates control-plane schema version `5`, seeds Candidate Profiles, and
   starts with empty Runs.

If backup fails, the active database remains in place. If an existing database
has an unversioned populated schema or an unsupported version, startup raises
`database_schema_incompatible` and opens recovery mode instead of mutating or
dual-reading it. Supported v3/v4 stores migrate transactionally to v5 before
normal startup. There is no database-reset HTTP route and no reset control in
Data & Backup UI.

Rollback requires stopping FitCV and restoring a matched old application and
database set. New code does not promise compatibility with retired schema.

### Candidate Profile Seeds

Fresh initialization reads `<data-root>\candidate_profile.yaml` as base profile
and transactionally creates seed manifest `candidate-profile-seeds.v1`:

| ID | Name | Default |
| --- | --- | --- |
| `candidate-product-data` | Product Data Specialist | yes |
| `candidate-analytics` | Analytics & Operations | no |
| `candidate-platform` | Data Platform Engineer | no |

Each row stores a validated profile snapshot, revision, checksum, sort order,
active/default flags, and seed-manifest revision. The first row is the only
default. Profile IDs are stable API identifiers; display names are not keys.

If base profile is missing, unreadable, or invalid, schema creation still
commits with no selectable profiles and persists
`candidate_profile_setup_required`. Operator action is to fix
`candidate_profile.yaml`, then run `fitcv-local --reset-database`. Seed rows are
created only during fresh initialization; editing base file does not silently
rewrite an existing catalog.

### Candidate Profile Creation Runtime

- `config/runtime/control_plane.yaml` owns routing parts `candidate_profile_base_mapping` and `candidate_profile_derived_claims`
- existing `/llm-configuration` and `/admin/settings#llm-configuration` surfaces configure both tasks; no Candidate Profile-specific provider settings exist
- deterministic parsers own source fidelity and source locators; shared LLM runtime handles only ambiguous baseline mapping and controlled derived proposals
- `FITCV_LLM_API_KEY` remains sole repo-native generative credential input
- accepted `.md`, `.docx`, and `.yaml` files use one SQLite-backed staged lifecycle and one v2 canonical confirmation path
- unconfirmed attempts expire 30 days after last accepted mutation or successful processing completion; lease renewal alone does not extend retention
- retention purge removes private bytes, source blocks, and review snapshots atomically; confirmed and archived profile sources remain available
- existing data-root backup policy remains backup SSOT; Candidate Profile creation adds no second backup mechanism

## FitCV Local Configuration Ownership

FitCV Local keeps application defaults read-only and user configuration narrow:

| Surface | Owner | Secret |
| --- | --- | --- |
| `%APPDATA%\FitCV\bootstrap.json` | selected data-root pointer and minimal version metadata | no |
| `<data-root>\candidate_profile.yaml` | user candidate profile | private user data, not credential |
| `<data-root>\config\local_controller_overlay.yaml` | validated provider, task routing, whole-run retry, and prompt-addendum overrides | no |
| Windows Credential Manager service `FitCV.Local` | provider API keys | yes |
| packaged `config/runtime/control_plane.yaml` | immutable provider/model defaults | no |

The packaged launcher binds FitCV Local to loopback and selects a dynamic local
port. Source mode uses `config/dev-server.json` (backend port `8000`, browser
URL `127.0.0.1:8000`, and Vite URL `127.0.0.1:5173`); Docker mode publishes
backend port `8000` and uses Redis/RQ for queued work.

Local overlay may set provider type, display name, API root, auth mode, wire API,
timeout, default model, and supported task model routes. It cannot replace full
control-plane config or pipeline/policy files.

Onboarding accepts `openai`, `openai_compatible`, and `9router` provider IDs.
API root must be absolute HTTP(S), contain no embedded credential/query/fragment,
and point to API root rather than `/responses`, `/chat/completions`, or `/models`.
Supported wire APIs are `responses` and `chat_completions`.

## Canonical Ownership Matrix (Option B Baseline)

This matrix defines current SSOT ownership for migration execution.

| Config surface | Canonical ownership | Notes |
| --- | --- | --- |
| `config/runtime/control_plane.yaml` | control-plane backend/provider/model routing defaults | Includes `control_plane.data_backend.*`, `control_plane.providers.*`, `control_plane.model_routing.*`, feature flags, observability toggles. |
| `config/runtime/pipeline.yaml` | pipeline execution knobs | Owns enrichment/rerank timing, Top-N controls, `pipeline.shortlist_strategy`, `pipeline.shortlist_policy`, `pipeline.shortlist_shadow_enabled`, `pipeline.shortlist_audit_sample_n`, lifecycle limits, replay health thresholds, and model defaults used by runtime pipeline stages. |
| `config/policy/cv.yaml` | CV generation and validation policy | Owns nested `cv.*` contract (`preset`, composition, validation, generation defaults). |
| `config/policy/eligibility.yaml` | location/language eligibility policy | Sole mutable owner of factor modes and absolute normalization values; ranking/runtime/env config may not shadow `eligibility_policy`. |
| `config/policy/ranking.yaml` | ranking-v2 baseline policy | Sole mutable owner of exact ranking policy, absolute defaults, fixed weights, label thresholds, active baseline mode, and label-migration gate. |
| `config/taxonomy/taxonomy.yaml` | shared business taxonomy and enum families | Owns seniority taxonomy, location/contract/experience enums, role taxonomy maps. |
| `config/taxonomy/skill_synonyms.yaml` | global skill alias policy | Alias keys are unique after normalization and compile directly to terminal canonical values. |
| `config/taxonomy/domain_synonyms.yaml` | global domain alias policy | Uses same duplicate rejection and terminal compilation contract as skill aliases. |
| `config/taxonomy/role_family_synonyms.yaml` | global role-family alias policy | Uses same duplicate rejection and terminal compilation contract as skill aliases. |
| `.env.yaml` | bootstrap trigger input | Current default `config_path`; now limited to small bootstrap-only values. |
| `config/env.private.yaml` | no active canonical owner in this worktree | File not present in tracked worktree; treat as deprecated/removed unless explicitly reintroduced as local-only untracked override. |

### Legacy-Duplicate Classification (Current Baseline)

- compatibility-only (to be drained from `.env.yaml`): `seniority_ladder`, `application_statuses`, `cv_analysis_min_score`, overlap with runtime knobs that already live in `config/runtime/pipeline.yaml`
- removable private surface: `config/env.private.yaml` (no active tracked consumer in this worktree baseline)
- removable smoke surface: `config/live_smoke.yaml` (duplicates infra/model ownership outside canonical runtime files)
- retired shortlist config surfaces: `config/shortlist_lexical.yaml`, top-level `shortlist_lexical`, and top-level `retrieval_strategy`; config loading rejects them rather than silently preserving dormant BM25/BM25F behavior. Runtime retrieval requests strategy through the internal `run_vector_search(..., requested_strategy=...)` contract.

### Task 1 Ownership And Disposition Decisions

| Candidate | Canonical owner | Decision | Consumer evidence |
| --- | --- | --- | --- |
| `cv_acceptance_policy` | `config/policy/cv.yaml` | keep policy with other CV rules; remove bootstrap ownership | `src/fitcv/pipeline.py` + `src/fitcv/config.py:get_cv_acceptance_policy` |
| `max_cv_jobs`, `cv_analysis_min_score`, `required_skill_overlap_min`, `preferred_skill_overlap_min`, `language_match_min`, `summary_quality_min` in `.env.yaml` | `config/runtime/pipeline.yaml` | drain from `env.yaml`; keep compatibility mapping only where active runtime still needs bridge | overlap warnings and compatibility projection in `src/fitcv/config.py` |
| `seniority_ladder` in `.env.yaml` | `config/taxonomy/taxonomy.yaml` | keep temporary compatibility-only bridge; block expansion | consumer in `src/fitcv/rule_filter.py` |
| `application_statuses` in `.env.yaml` | `config/taxonomy/taxonomy.yaml` | keep temporary compatibility-only bridge; block expansion | consumer in `src/fitcv/tracker.py` |
| `control_plane.model_routing.parts.cv_analysis_semantic_alignment` | none (no active runtime consumer) | remove key from `config/runtime/control_plane.yaml` | no source consumer found; only config declaration present |
| `config/live_smoke.yaml` | none (retired in Razor+SSOT lane) | delete file; no runtime dependency allowed | current file duplicates infra/model keys and increases ownership ambiguity |
| `config/env.private.yaml` | none (not tracked) | classify as deprecated local-only override; do not add tracked runtime dependency | file missing in tracked worktree baseline |

### CV Acceptance Strictness Policy (Option B)

Canonical policy owner in this lane: `config/policy/cv.yaml` key `cv_acceptance_policy`.

### CV-analysis Semantic Alignment

Canonical owner: `config/policy/cv_analysis.yaml`.

- `cv_analysis.semantic_alignment.enabled` enables semantic channel scoring for CV analysis only
- `cv_analysis.semantic_alignment.model` records configured model intent; current runtime diagnostics identify the actual backend as deterministic local/hash output from `src/fitcv/embeddings.py:generate_embedding`
- `cv_analysis.semantic_alignment.channel_pool_size` bounds each retrieval channel before merge and global selection
- disabling semantic alignment forces lexical-only channel scoring without changing shortlist embeddings or persisted shortlist contracts
- compare retrieval arms offline with `uv run python scripts/benchmark_requirement_support.py`; fixture truth lives in `tests/fixtures/requirement_support_benchmark.json`

### CV-analysis Experience Evidence Mode

Canonical owner: `config/policy/cv_analysis.yaml` key
`cv_analysis.experience_evidence_mode`.

Allowed values are `loose`, `full`, and `strict`; omission resolves to `full`.
The value is captured in each run's effective settings snapshot and participates
in CV-analysis cache identity and strict replay policy identity.

- `loose`: surface project-backed stretch roles when the demonstrated task is
  relevant but a commercial, production, ownership, or duration qualifier is
  missing. Show the missing professional evidence beside the recommendation.
- `full`: baseline behavior. Give direct credit for the capability a project
  demonstrates, but keep professional qualifiers unverified unless the profile
  proves them.
- `strict`: require professional evidence for explicit professional tenure,
  seniority, ownership, leadership, or production requirements, except when the
  job description explicitly accepts academic or project evidence.

This setting is not inferred from student or senior status. Users choose it per
run and may override any suggestion. It does not alter hard eligibility filters,
ranking ownership, or the verified-claim authority used by CV generation.

### Managed Scan Title Filters

Managed Scan `job_titles` is the optional inclusion list and
`excluded_job_titles` is the optional exclusion list. Matching is
case-insensitive whole-word or phrase matching. Each value may use `AND` and
`OR` operators (case-insensitive); `AND` binds more tightly than `OR`, and
quoted values preserve multi-word phrases. Commas and separate list values are
also treated as `OR` for backward compatibility. Empty inclusion means any
title unless an exclusion matches. For example, inclusion `"AI" AND
"Analytics"` matches `AI Analytics`, while `"AI" OR "Business Analytics"`
matches either phrase. Exclusion expressions reject a title when any expression
matches. The same expression grammar is used by the Pipeline Results Include
job titles and Exclude job titles controls.
Provider search terms are recall-preserving optimizations only; canonical
post-acquisition filtering is authoritative and records the rejection reason.

Policy meaning:

- `required_match.min_ratio_by_fit.<fit>`: minimum `matched_required / matchable_required_count` ratio to remain eligible for auto-accept.
- `required_match.max_missing_by_fit.<fit>`: maximum missing required items allowed for auto-accept.
- `force_review_when_any_required_missing_for_fits`: fit classes that must route to `review_required` when any required item is missing.

`review_required` semantics in this contract:

- non-fatal HITL branch
- generation/validation output can exist
- auto-accept is blocked by policy and requires operator decision (accept/reject/edit)
- hard-failure statuses remain reserved for `validation_failed`, `generation_failed`, `persistence_failed`

### Location And Language Eligibility Policy

Canonical policy owner: `config/policy/eligibility.yaml` key `eligibility_policy`.

- `policy_version` versions the validated policy contract.
- each factor uses the same `disabled | ranking_only | gate_required` mode set.
- normalization values are globally stable absolute values, not run-cohort statistics.
- environment variables, trigger overrides, ranking config, and other policy files may not define a second `eligibility_policy` owner.
- runtime validates the exact shape and fingerprints the validated mapping with deterministic canonical JSON.
- `gate_required` rejects only confirmed factor failures; unknown and not-applicable states remain eligible.
- ranking-v2 consumes emitted `ranking_value` fields without redefining normalization; `gate_required` and `disabled` factors are excluded once from effective structured weights.

### Ranking-V2 Baseline Policy

Canonical policy owner: `config/policy/ranking.yaml` key `ranking_policy`.

- exact policy version: `ranking-v2`
- absolute normalizer version: `absolute-fit-v1`
- sole production mode: `holistic_ai_only`
- baseline inputs: `holistic_ai_fit` and diagnostic `structured_fit`
- structured factors: `must_have_match`, `title_relevance`, `seniority_fit`, `declared_preference_fit`, `location_fit`, `language_fit`
- declared preference components: `domain`, `role_family`, `work_mode`
- globally stable missing-value defaults and fit-label thresholds are policy-owned; runtime code has no numeric fallback owner
- config loading rejects missing, unknown, retired, non-finite, out-of-range, invalid-sum, or unsupported policy values
- top-level `ranking_weights`, `preference_fit_weights`, and `fit_label_thresholds` are retired settings surfaces, not semantic migration inputs
- Phase 3 baseline weights remain fixed and config-only at `holistic_ai_fit: 1.0` and `structured_fit: 0.0`; admin settings expose canonical structured-factor and declared-preference weights only

### Planned Deprecation Boundaries

1. `.env.yaml` remains accepted as trigger default during transition, but ownership must stay bootstrap-only.
2. `config/env.private.yaml` is treated as deprecated in tracked repo state; no new runtime dependency may be introduced.
3. Scripts/tests/control-plane UI should not restore removed bootstrap owners.

### Legacy Removal Gates

Remove legacy compatibility behavior only when all gates pass:

1. reference gate:
   - repo scan shows no required runtime entrypoint depends on removed legacy key/path shape
   - command: `rg -n "\\.env\\.yaml|config/env\\.yaml|seniority_ladder|application_statuses" src scripts tests docs -S`
2. parity gate:
   - bootstrap `.env.yaml` and canonical policy/runtime files produce agreed projections in tests
   - command: `pytest tests/test_config.py -q`
3. contract gate:
   - repo contract checks pass after any deprecation-path removal patch
   - command: `python scripts/hooks/run_validator.py --fast`

## Config Invariants

- secrets are env-only
- no secret values in YAML
- no secret key-name indirection in YAML
- `settings-used.json` is the run-time evidence snapshot

### Synonym Policy Contract

- YAML ingestion rejects duplicate normalized aliases when targets differ and deduplicates repeats only when normalized targets match.
- Accepted chains compile to direct terminal mappings. Example: `laptop: notebook` plus `notebook: portable computer` becomes `laptop: portable computer` and `notebook: portable computer`.
- Run overlays validate independently, then override matching global aliases. They do not create a second traversal or reuse authority.
- Global promotion validates and terminalizes the complete candidate policy before atomic file replacement for skill, domain, and role-family mappings.
- Semantic-stage reuse depends on exact consumed canonical projections and stage contracts, not a full synonym-map hash.
- Synonym-triage reuse depends on exact normalized pair input, candidate/conflict gates, confidence, and runtime contract. Overlay fingerprints are retained only for diagnostics.

## Effective Settings Resolution

At trigger time, the control plane composes effective run settings in this order:

1. load base config from `config_path` (`TriggerRequest.config_path`)
2. load persisted active settings (`load_active_settings(...)`)
3. apply persisted settings into base config (`apply_settings_to_config`)
4. apply run-scoped trigger overrides (`config_overrides`) after validation/coercion
5. recompute derived compatibility fields
6. persist the run-scoped snapshot as `settings-used.json`/effective settings payload

Interpretation rules:

- `/admin/settings` edits persisted defaults for future runs only.
- trigger-time per-run overrides do not mutate saved defaults.
- completed-run truth belongs to the run-scoped effective settings snapshot.
- process environment variables control backend/provider credentials and runtime wiring; they are not persisted through settings-save routes.

## Settings Surface Ownership

The settings page intentionally mixes editable controls with metadata-only rows.

Schema ownership rules:

- `src/fitcv_cp/settings_schema.py` is the SSOT for settings fields, IA metadata, section/filter membership, and page-contract data returned by `build_settings_page_spec()`.
- `src/fitcv_cp/app.py` adapts that schema-owned contract at render/save boundaries; it must not recreate section lists, decision tabs, or decision-domain filters with app-local literals.
- runtime schema overlays expose both `declared_default` (schema-authored default) and `baseline_default` (loaded runtime baseline); `default` currently mirrors `baseline_default` for compatibility with existing consumers.

- editable: schema-backed controls with persistence keys and save handlers
- metadata-only: fixed/runtime-owned values shown for operator context and provenance
- hidden-deprecated: compatibility keys intentionally removed from operator UI and rejected by settings-save routes (`422`) to prevent false runtime authority signals
- retired timing aliases are pruned from current Settings and run snapshots; canonical runtime keys are the only active authority

Examples:

- editable: retrieval funnel sizes, ranking weights, timing, run lifecycle guard, CV composition toggles
- metadata-only: fixed runtime-contract fields such as single-option model metadata
- hidden-deprecated: legacy AI-authority controls (for example `cv_generation_model`) retained only for compatibility projection, not operator control
- canonical-save-path: settings-save routes persist only `llm_runtime.request_start_interval_secs` and `stage_runtime.*.concurrency`; retired timing aliases are rejected or pruned
- effective-concurrency-contract: `configured_concurrency` is the stage cap; `*_concurrency_effective` is `min(configured_concurrency, runnable_work_items)` and is `0` when reuse or gating leaves no runnable work
- request-pacing-contract: `llm_runtime.request_start_interval_secs` spaces generative request starts per provider connection inside one packaged-local worker process; providers are independent, `0` disables pacing, and System retry backoff remains separate
- provider-capacity-contract: per-provider in-flight request capacity defaults to `8` (matching `LlmTransportPool` connection limits and current stage concurrency bounds) and can be configured via `control_plane.providers.<provider>.max_in_flight` (or FitCV Local controller overlay `providers.<provider>.max_in_flight`) and optional `llm_runtime` overrides (`llm_runtime.provider_max_in_flight.<provider>`, `llm_runtime.providers.<provider>.max_in_flight`, `llm_runtime.max_in_flight`); precedence is `llm_runtime` per-provider override > `control_plane.providers.<provider>.max_in_flight` > `llm_runtime.max_in_flight` > `8`. Capacity composes with `LlmTransportPool` leases and per-provider pacing, isolates providers from head-of-line blocking, and releases slots before retry backoff or local parsing/validation.
- enrich-runtime-contract: one fresh job is submitted per executor task; completed rows return in input order and persistence flushes internally after ten completed rows plus the final remainder
- ranking-runtime-contract: one selected job is submitted per executor task; concurrency caps simultaneous jobs and returned rows preserve input order
- Ranking keeps the normal context unchanged when the serialized request fits. Under
  pressure it retains the required job/profile facts and first reserves source-backed
  or reviewed requirement evidence, then packs optional job descriptors and
  candidate work/project background into the spare room. Lexical-only evidence does
  not displace otherwise fitting background. If the required facts exceed the request
  budget on their own, the job is not sent to the scorer. Visibility diagnostics
  distinguish omitted optional fields/records and evidence actually sent.
- `pipeline.ai_score_top_n` is the normal AI scoring prefix. If invalid or retryable scores
  (or a job-specific request budget rejection) leave the configured final list short, ranking
  can score one additional wave of already-admitted jobs in shortlist order. That wave is
  bounded by the shortfall, the number of replaceable failures, 10% of the initial prefix
  rounded up, and three jobs total. Normally, at least half the initial provider attempts must
  produce valid scores. Local rejections for request size or missing mandatory input do not
  count against provider health. If every fresh job is rejected before contacting the
  provider, at most one replacement is allowed as a probe, even with no reusable scores. Invalid provider output (including
  malformed JSON or a missing score) and provider failures cannot prove that the issue is
  isolated, so they do not qualify for this exception. Bundled shortlist and scoring caps are
  both 50, so there is no replacement pool with those caps. Valid replacement scores use
  the same AI ordering and exact reuse rules. The admission manifest records the wave and
  why it was attempted or skipped.
- cv-analysis-runtime-contract: one local analysis job is submitted per executor task; concurrency caps simultaneous jobs, output order is preserved, and no provider request pacing applies
- cv-generation-runtime-contract: one generation job is submitted per executor task; concurrency caps simultaneous jobs and returned artifacts preserve input order

### LLM Runtime Contract

- no persisted mode toggle selects late-stage CV semantics
- `src/fitcv/llm_runtime.py` is the sole generative provider transport and normalized failure owner
- stage code owns prompts, parsers, validators, acceptance, and persistence meaning without alternate runtime paths
- active routes are `enrich_extraction`, `ranking_ai_score`, `cv_generation_structured_write`, and `synonym_triage_recommendation`
- `cv.agentic_late_stage.enabled` is retired from the active settings schema; stale persisted rows are pruned, not projected into current settings

## Backend and Provider Routing

- control-plane runtime is SQLite-only for supported startup paths
- local sqlite persistence authority:
  - pipeline run snapshots persist in sqlite (`local_pipeline_runs`)
  - pipeline run events persist in sqlite (`local_pipeline_run_events`)
  - no in-process run shadow cache is authoritative; restart survival comes from sqlite tables
- sqlite path precedence:
  1. `FITCV_CP_SQLITE_PATH`
  2. `control_plane.data_backend.sqlite.path`
  3. `data/fitcv_cp.sqlite3`
- retired split-path env:
  - `FITCV_CP_SETTINGS_SQLITE_PATH` is not a separate authority; use
    `FITCV_CP_SQLITE_PATH` for the control-plane database path
- model/provider routing defaults: canonical owner is `config/runtime/control_plane.yaml`
  - `control_plane.providers.*.base_url`
  - `control_plane.providers.*.wire_api`
  - `control_plane.providers.*.max_in_flight` (optional positive integer; defaults to `8`)
  - `control_plane.model_routing.parts.*.provider`
  - `control_plane.model_routing.parts.*.model`
- internal runtime resolves each routing part through one provider definition; JOB operator route overrides are not accepted
- routing expectation resolves only from `config/runtime/control_plane.yaml` and fails fast when required fields are missing
- provider credential input:
  - FitCV Local: Windows Credential Manager, keyed by provider ID
  - developer/server mode: `FITCV_LLM_API_KEY`

### FitCV Local Controller Overlay

- packaged defaults remain owned by `config/runtime/control_plane.yaml` and
  active prompt IDs remain owned by `config/runtime/prompts.yaml`
- user-owned non-secret overrides live at
  `<data-root>/config/local_controller_overlay.yaml`
- supported overlay sections are provider fields, task model routes, whole-run
  retry settings, and `prompts.additional_instructions`
  - whole-run retry/recovery (`maximum_attempts`, `initial_backoff_seconds`,
    `lease_seconds`, `reconciler_interval_seconds`): workers renew attempt
    ownership in `run_attempts` on a bounded interval derived from
    `lease_seconds` independently of stage events, and `reconciler` only
    recovers a run when expired or lost ownership is corroborated by connected
    queue state; uncertain ownership or disconnected queue backends preserve
    active run state and record retryable diagnostics
- precedence is packaged defaults, validated local overlay, then existing
  explicit per-run overrides
- prompt addenda normalize line endings, trim surrounding whitespace, and are
  limited to 4000 Unicode code points per supported task
- fixed JSON/schema/output instructions stay packaged and immutable
- artifacts and diagnostics store only customization status, SHA-256, and
  character count; raw addenda stay in the overlay, explicit backups, and the
  loopback settings response marked `Cache-Control: no-store`
- resetting an override removes its overlay key and reveals packaged default;
  it does not copy packaged defaults into user configuration

## AI-Plane Contract (Migration Freeze)

This migration lane defines a strict split between storage backend selection and AI runtime behavior.

- `data_plane` ownership:
  - runtime control-plane SQLite path selection
  - persistence/query adapter behavior only
- `ai_plane` ownership:
  - provider + model routing via `control_plane.model_routing.parts.*`
  - AI credential contract via process env keys
  - shared adapter execution via `src/fitcv/llm_runtime.py`; enrichment, ranking, and CV generation do not own provider clients, endpoint fallback, or credential lookup

Prohibited coupling:

- backend mode must not alter AI provider selection
- backend mode must not alter AI model selection
- backend mode must not alter AI auth key resolution order

Canonical developer/server AI auth contract:

- sole repo-native input: `FITCV_LLM_API_KEY`
- no credential alias projection or second provider-client path is used

Fail-fast runtime contract:

- if routed AI provider/model cannot be resolved, runtime must fail with explicit configuration error
- if AI auth key is missing for routed HTTP provider, runtime must fail with explicit credential error
- no implicit Gemini/default model fallback is allowed as runtime authority in unified mode

FitCV Local keeps same internal LLM runtime and routing semantics. Its only auth
difference is OS credential lookup at packaged boundary; API key never enters
the non-secret routing overlay.

## Related Docs

- [setup.md](setup.md)
- [usage.md](usage.md)
- [architecture.md](architecture.md)



## Ranking-to-CV and Renderer Configuration

- `config/policy/cv.yaml` is the canonical owner of `cv.renderer.strategy`.
- New Stage 7 runs use the committed `mycvs_v1` renderer policy. Existing Europass
  artifacts remain readable, and direct legacy callers preserve Europass when the
  renderer setting is absent.
- With `mycvs_v1`, Stage 7 asks the Composer for structured, job-specific
  content. The `mycvs-structured-v1.1` template writes the downloadable Markdown
  in code rather than asking the model to reproduce the layout. The heading,
  contacts and language labels come from the verified profile. Project and
  certificate links are resolved from matching profile records.
- The Markdown starts with the candidate name, uses fixed section order, and
  keeps validation feedback in `workflow.json`. The template enforces the
  50-word Summary cap before PDF rendering. Validation can ask the Composer to
  revise content, but not to repair formatting. An unmet hard format rule
  leaves the Markdown as a draft and withholds the PDF.
- The workflow records the template version and prompt hashes in its reuse
  fingerprint. Bump `TEMPLATE_CONTRACT_VERSION` when the serializer contract
  changes. Regenerate an old CV to apply a new template; retrying only the PDF
  renders the existing Markdown unchanged.
- The ranking stage persists the immutable `ranking_cv_handoff_v1` under
  `stage_transition_artifacts_json.artifacts.stages.ranking.ranking_cv_handoff`.
  Resume and regenerate paths use the persisted handoff when present; they do not
  silently replace its rank, score, evidence, gaps, qualifiers, or provenance
  with current defaults.
- Non-valid ranking score rows also persist redacted `score_state_diagnostics`
  with stable job identifiers, normalized failure state, disposition, and retry
  eligibility; prompts, model output, job text, and profile content are excluded.
- Runtime profiles without an explicit revision receive a deterministic
  checksum-backed revision so ranking-to-CV handoffs remain identity-safe.
- When `cv.renderer.strategy` is `mycvs_v1`, the release-pinned bundled
  `mycvs_external_render_v1` converter is mandatory; no environment opt-in is
  required. Missing or mismatched converter/stylesheet assets fail closed and
  never fall back to native Pandoc/XeLaTeX. Other strategies retain their existing
  renderer behavior.
- The adapter reads `cv.renderer.external` or runtime overrides
  `FITCV_MYCVS_CONVERTER_PATH`, `FITCV_MYCVS_STYLESHEET_PATH`,
  `FITCV_MYCVS_INTER_REGULAR_PATH`, and `FITCV_MYCVS_INTER_BOLD_PATH`. The
  legacy `FITCV_MYCVS_EXTERNAL_RENDER_ENABLED` flag does not disable `mycvs_v1`.
  FitCV writes the canonical Markdown input before invoking the converter and
  records converter and stylesheet SHA-256 revisions in render proof; font files
  are passed to the renderer but are not covered by the release manifest. A
  reference PDF may be configured
  with `cv.renderer.reference_pdf_path`, `cv.renderer.external.reference_pdf_path`, or
  `FITCV_MYCVS_REFERENCE_PDF_PATH`; when set, the rendered PDF must pass the bundled
  geometry/font/heading/alignment/bounds comparison before acceptance. A missing or
  materially mismatched configured reference fails closed. If no reference is configured,
  the existing one-page/render-proof behavior remains unchanged.
  `mycvs_v1` uses the checked-in renderer under `scripts/renderers/mycvs_v1/`
  unless explicit paths override it; overridden converter and stylesheet must
  match the release manifest.
