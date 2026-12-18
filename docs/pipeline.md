---
doc_id: pipeline
doc_type: architecture-guide
explains:
  stages:
    - cv_analysis
    - cv_generation
    - enrich
    - normalize
    - ranking
    - rule_filter
    - shortlist
---

# Pipeline

Current runs use one workflow: `normalize -> enrich -> rule_filter -> shortlist -> ranking -> cv_generation`.
Historical CV Analysis artifacts remain readable and are not rewritten; continuation
from an older checkpoint uses the current workflow.

This page is a cross-cutting summary of runtime behavior and ownership.

Input jobs contract and normalization: [job-data-input.md](job-data-input.md).

## Stage Responsibilities

- `normalize`: canonicalize incoming jobs and preserve provider-native `source_location` evidence
- `enrich`: derive structured job fields, preserve run-scoped `run_job_id`, canonical `actual_location`, canonical `language_requirements`, reuse-aware metadata, and use bounded provider-specific source skills as supporting prompt input when available
- `rule_filter`: evaluate symmetric location/language factors, project policy modes, and apply deterministic gating before expensive steps
- `shortlist`: strategy-controlled admission; `legacy_retrieval_v1` keeps retrieval admission, while `core_pareto_evidence_v1` assesses job-specific requirement coverage, builds core Pareto fronts, and applies deterministic evidence tie-breaking
- `ranking`: authoritative fit scoring and decision labels
- `cv_generation`: consumes authoritative Ranking handoffs, prepares optional evidence, and runs the LangGraph Researcher → Composer → Validator workflow; fit labels and optional evidence are advisory, while identity, provenance, and evidence attribution remain validated

## Progress Snapshot Persistence

At the ordinary `rule_filter` progress boundary, the pipeline can provide a
producer-owned `screening` delta for the exact enriched input set. Each record
names its `run_job_id` and stage and carries only the screening result and its
evidence. The producer emits the delta only when pass and reject outputs form a
complete, unique identity partition of the enriched inputs; the progress
summary also carries the complete export snapshot for fallback.

The worker selects this delta only for a current `PipelineRun` and a complete
summary. SQLite validates stage, run-job membership, and identity-set
completeness inside the lifecycle transaction before writing any delta rows.
Missing or invalid identities, or inconsistent stored projections, route the
same atomic transition through full-snapshot reconciliation. Other progress
boundaries retain the full-snapshot path.

### Experience Evidence Strictness

`cv_analysis.experience_evidence_mode` is a run-scoped setting with `full` as
the default. It controls how project evidence is interpreted when a job asks
for professional context; it does not change hard eligibility filters or the
authority of `requirement_coverage`.

- `loose` can route a concrete project capability into CV analysis as a
  advisory fit recommendation when a professional qualifier is not proven.
- `full` preserves the baseline behavior: a project can directly support the
  requirement it demonstrates, while commercial, production, duration, or
  ownership claims remain unverified unless evidenced.
- `strict` requires professional evidence for explicit tenure, seniority,
  ownership, leadership, or production requirements. A job that explicitly
  accepts academic or project evidence remains eligible.

Loose routing is conservative when signals conflict: explicit professional
wording in the job requirement outranks normalized target seniority, which
outranks the candidate's declared seniority preference; profile tenure is
supporting evidence, not an automatic mode selector. Senior/lead/manager/
director contexts and explicit employment requirements therefore cannot be
promoted from project evidence alone.

Every analysis persists `experience_evidence_summary` with separate capability
and professional-experience verdicts. Recommendation labels and evidence
verdicts are rendered separately. CV generation continues to use verified
claims only; no mode may turn a project into a claim of employment duration or
professional ownership.

Shared LLM runtime rule: `enrich`, `ranking`, `cv_generation`, and auxiliary synonym triage build owner-local prompts and parse owner-local outputs through `src/fitcv/llm_runtime.py`. Shared runtime owns routing, credentials, transport, wire fallback, normalized operational failures, provenance, and the only persistable per-call evidence projection. Embeddings and deterministic builtin synonym triage remain outside this generative spine.

### Ranking-to-CV Handoff

Ranking owns the immutable `ranking_cv_handoff_v1` for each ranked job. The
handoff is persisted at
`stage_transition_artifacts_json.artifacts.stages.ranking.ranking_cv_handoff`
and includes canonical job identity, qualifiers, baseline rank and score, score
state, evidence IDs, confirmed gaps/unknowns, candidate-profile revision (using
`checksum:<canonical_candidate_checksum>` fallback when explicit `revision` is
omitted), ranking versions, source provenance, and `handoff_fingerprint`.

CV generation consumes the matching persisted handoff directly from Ranking
without a separate CV Analysis stage or fit-classification gate, admitting only
validly AI-scored jobs within configured `final_top_n` in canonical AI order
while restoring job-specific canonical evidence IDs, clauses, and qualifiers omitted
from bounded Ranking prompts. Missing attributable candidate claim facts yield an
item-level insufficient-evidence failure (`insufficient_attributable_evidence`)
without fabricating unsupported claims or suppressing unrelated jobs. Outside-cutoff
manual generation honors persisted `final_rank` and the accepted `final_top_n`
snapshot, separates artifact persistence failures (`artifact_persistence_failed`)
from immutable lifecycle persistence failures (`lifecycle_persistence_failed` /
`lifecycle_unresolved`), and emits worker success events only when both generation
and terminal lifecycle persistence succeed. Non-valid ranking states
(`shortlisted_not_scored`, `ranking_unavailable`, `unscored`, `invalid`,
`scoring_failed`) project distinctly in API and UI views and never render as passed.

### CV Lifecycle and Rendering

Generation, review, PDF, and submission outcomes are independent. Markdown may
remain available while PDF conversion or review is blocked. `pdf_status` becomes
`generated` only after recognized renderer proof, matching content checksum, and
one-page acceptance; `submission_clearance` remains `blocked` until generation,
PDF, and review conditions all pass. The external converter contract is disabled
until its revisions and reproducibility evidence are pinned.

For reused CVs (`cv_generation_reuse_status = "reused_exact_match"`):

- Stored PDF artifacts with a verified `render_proof` matching content checksum,
  PDF byte integrity, and current renderer identity follow the fast path without
  rerendering.
- If stored PDF bytes are missing or corrupt, or the proof is missing,
  mismatched, or from an obsolete renderer identity, `run_pipeline` routes the
  exact reused Markdown through the canonical renderer
  (`render_cv_native_acceptance(..., markdown_native=True)`) and verifies the
  newly produced proof.
- Durable publication of the verified PDF bytes, render proof, and run-scoped
  `cv_versions` association is required before reporting `generated`/`accepted`
  or `submission_clearance = "eligible"`.
- On canonical rerender or durable PDF persistence failure for a reused CV, the
  validated Markdown remains available as a reviewable draft with
  `generation_status = "pdf_failed"`, `pdf_status = "failed"`, and
  `submission_clearance = "blocked"`, bounded diagnostics (`pdf_error_code`,
  `pdf_error_message`) are recorded, and any stale PDF on the source record is
  detached from current/downloadable/submittable state (`detach_stale_cv_pdf`)
  while preserving historical `pdf_content_blob` bytes where supported.

### Bounded CV Preparation and Generation Scheduling

`cv_generation` resolves `stage_runtime.cv_generation.concurrency` (default `1`)
into `effective_concurrency = min(max(configured_concurrency, 1), candidate_count)`.
When `candidate_count > 0`, `run_pipeline` streams per-job preparation (handoff
and eligibility checks, evidence retrieval, work-item construction, and optional
reuse fingerprint calculation) into a bounded producer-consumer generation
scheduler instead of blocking on an all-items preparation barrier:

- in-flight preparation workers are bounded by `effective_concurrency`
- in-flight generation workers are bounded by `effective_concurrency`
- combined in-flight preparation plus queued prepared items waiting for a
  generation slot are bounded by `effective_concurrency`, applying backpressure so
  excess candidates do not prepare or accumulate unbounded state when generation
  slots are occupied
- prepared items admit in earliest input order among ready buffered items, and
  completed runtime/settlement buffers flush into `cv_results` and
  `cv_generation_debug_records` in deterministic input order as contiguous
  prefixes settle
- `store_cv_version`, reuse lookups, item settlement, and cooperative
  `cancellation_check` handling stay on the single coordinator thread to
  preserve per-job failure isolation, existing artifact publication, and
  single-writer SQLite safety

## Candidate Evidence Projection

CV analysis converges every immutable Candidate Profile revision before retrieval:

`candidate-profile.v1 | candidate-profile.v2 -> validated v2 runtime snapshot -> candidate-evidence.v1 -> global selection`

- v1 adaptation happens in memory with deterministic IDs and source metadata; stored revision bytes and checksum remain unchanged
- legacy year-only ranges become deterministic month boundaries (`YYYY-01` for starts, `YYYY-12` for ends)
- experience, education, projects, achievements, certifications, and volunteering use one nested-evidence projector
- each nested evidence statement emits one item; section and kind remain provenance metadata, never score bonuses or reserved quotas
- derived claims link by `evidence_refs`; runtime reverses those links into evidence-item skills without duplicating ownership
- one global selection budget applies after channel retrieval and deterministic evidence-ID tie breaking
- required-skill support is derived separately from profile fit: `profile_match` comes from `compute_gap()`, `canonical` records support across the projected evidence pool, `pool` records support after channel retrieval and merge, and `selected` comes only from final selected evidence; each map points requirement IDs to evidence IDs
- only selected `verified` support can produce `support_strength: supported`; `relevant_unverified`, `not_selected`, and `unsupported` stay non-authoritative
- `requirement_coverage` is the sole requirement-support authority; `supporting_evidence_ids` and `source_refs` point to selected `candidate-evidence.v1` items only
- analysis metadata records `source_profile_schema_version`, `projection_schema_version`, and `projection_fingerprint`
- traceability resolves `claim -> evidence_refs -> candidate-evidence.v1 item -> source_refs -> uploaded source document`

### Proof Boundary and Review Uncertainty

- `candidate-evidence.v1` keeps original retrieval text, while `support_fragments` are deterministic source-only sentence/clause fragments used for requirement proof.
- `requirement-support-v5` requires target skill and every qualifier in one unambiguous source fragment; sibling fragments, titles, roles, organizations, scoring metadata, and domains cannot donate proof.
- pre-v4 analysis records are not reusable; policy version participates in the analysis contract fingerprint.
- non-verified requirement rows expose `uncertainty_id`, `resolution_key`, affected fact, question, disposition, evidence IDs, and source fingerprint. Human actions are `RESOLVE_WITH_ANSWER`, `CONFIRM_OMIT`, and `OVERRIDE_BLOCK`.
- profile-scoped resolutions reuse only when candidate identity/revision, source fingerprint, resolution key, and requirement instance match; otherwise pipeline asks again.
- resolution actions enqueue one bounded re-analysis through the existing CV regeneration entrypoint; refreshed analysis/generation replaces the prior debug record before closure.

P0-A remains rejected and P0-B remains accepted only within its frozen oracle
scope. The 2026-09-28 source-backed P0-A run
measured incumbent, lexical, and multilingual arms on identical DE/EN fixture
bytes. Multilingual uses optional `sentence-transformers==6.1.0` and
`torch==2.14.0` with pinned model revision
`e8f8c211226b894fcb81acc59f3b34ba3efd5f42`; it matched incumbent held-out
quality but was slower, so production defaults remain unchanged. P0-B
production, `full_pool_diagnostic`, and `lexical_only` arms measured equal
qualified-support recall on the current fixture; promotion remains blocked by
broader reviewed labels.
- P0-A ranking reports include `fixture_sha256`; reports without a matching
  fixture hash are stale and must not support a fresh decision.
- Corrected P0-A v4 artifacts bind fixture, source snapshot, score artifact,
  review packet, reviewer files, and source-component hashes. Same-environment
  incumbent v4 is diagnostic only (`p50=46.31 ms`, `p95=75.06 ms`). Multilingual
  v4 is measured (`p50=150.99 ms`, `p95=293.89 ms`) but fails ranking quality
  and latency gates. Frozen gate status is `evaluated_not_promoted`; production
  default remains unchanged.
- P1-A rendered page-fit proof is verified by native `pandoc`, `xelatex`,
  `pdfinfo`, and `pdftotext` acceptance checks over compact,
  education/skills, and long-experience fixtures. P1-B backend journey suites
  pass. One sanitized local accepted-CV workload measured
  `accepted_cv_effort_v1`; post-fix accepted records, artifacts, and
  `cv_versions` rows have complete `run_job_id` and `trace_id` attribution;
  production defaults remain unchanged.
- Responsibility support now requires direct fragment evidence, feeds one shared
  support map into requirement coverage and bounded selection recovery, and does
  not expand global evidence-pool limits. P0-C qualifier behavior remains
  unchanged.

### CV Content Plan and Repair

- generation builds `cv_content_plan_v1` from verified requirement coverage and selected evidence; unsupported requirements remain omitted rather than receiving Cartesian evidence assignments.
- plan fingerprints participate in CV-generation reuse. Writer prompts receive approved claim IDs, protected numbers/dates, section targets, and space limits.
- targeted repair replaces only requested structured section keys, then renders and validates the complete merged CV once; unknown section keys fail closed.
- requirement support is annotated once per retrieval bundle and reused by channel selection, recovery, export, and diagnostics.

### CV Evidence Retrieval Diagnostics

- `cv_analysis.semantic_alignment.enabled` controls optional evidence channel scoring only; it does not change shortlist embedding behavior or create a CV Analysis stage
- when enabled, diagnostics identify actual backend, model revision, preprocessing version, dimension, and contract fingerprint
- shortlist retrieval defaults to `sqlite_deterministic_local`; multilingual `sentence_transformers` is optional and benchmark-only unless separately configured
- embedding cache identity includes backend contract, model revision, preprocessing version, and dimension; changed contracts invalidate SQLite reuse
- the configured `cv_analysis.semantic_alignment.model` value alone does not prove provider execution; semantic-alignment backend remains deterministic local unless its backend is explicitly selected
- when disabled, diagnostics report no semantic backend and channel scoring is lexical-only
- offline comparison uses `scripts/benchmark_requirement_support.py` with the fixed fixture at `tests/fixtures/requirement_support_benchmark.json`; it measures canonical, retrieved, selected, validation, timing, and context-cost boundaries without changing production defaults

### Requirement-support impact benchmark

- `evaluation_schema_version: 1` fixtures keep approved requirement–evidence pairs, unsupported requirements, validation cases, and scenario IDs in one source of truth
- requirement recall counts requirements with at least one valid approved supporter; evidence-pair recall counts approved requirement–evidence pairs; alternative-pair loss does not trigger pool expansion when requirement recall remains complete
- four offline arms answer separate questions: `lexical-baseline` is conventional lexical top-k, `lexical-ablation` disables requirement gain while retaining FitCV selection terms, `lexical-requirement-aware` is FitCV lexical selection, and `current-hash` enables current hash-based channels
- per-scenario reports include micro and macro coverage, retrieval-to-selection loss, explicit-link precision, selected item count, prompt cost estimates, and validation case results; zero-support scenarios use `not_applicable`
- benchmark validation consumes `analyze_ranked_job()` `requirement_coverage` and passes it unchanged to `run_all_validations()`; simplified support rows are not valid benchmark evidence
- CI smoke runs use `--runs 5 --warmups 1`; local comparisons use `--runs 50 --warmups 5`
- `generation_prompt_build_ms` measures `build_generation_prompt()`; `benchmark_payload_serialization_ms` is reported separately; prompt bytes and estimated tokens are local estimates, not provider usage
- historical comparison uses `scripts/benchmark_requirement_support_legacy.py` at `7263fba` and `scripts/compare_requirement_support.py`; historical validation semantics are reported as not comparable rather than inferred

Full-profile versus RAG impact measurement uses `tests/fixtures/rag_impact_benchmark.json`.
The fixture freezes one approved profile, development/pilot/held-out job splits,
requirement-to-evidence labels, claim-review policy, thresholds, and a profile
fingerprint. `scripts/evaluate_requirement_support_live.py:build_paired_inputs`
calls `analyze_ranked_job()` for the FitCV arm, projects selected evidence into
arm-authorized profile context, and builds both prompts from the same job. It
does not accept manually authored prompts when fixture-driven pairing is used.

Requirement coverage counts only answerable requirements with approved evidence
IDs. Factual precision counts reviewed factual claims; unreviewed claim
candidates remain in the review queue and stay out of the precision denominator.
Provider failures remain in attempted-call and accepted-CV denominators. Missing
cost telemetry reports unavailable cost without discarding quality or token
metrics. Generation-input tokens, total generation tokens, and total workflow
tokens remain separate scopes.

Example local probes:

```powershell
uv run python scripts/benchmark_requirement_support.py --arm lexical-baseline --runs 50 --warmups 5 --output .tmp/impact-lexical-baseline.json
uv run python scripts/benchmark_requirement_support.py --arm lexical-ablation --runs 50 --warmups 5 --output .tmp/impact-lexical-ablation.json
uv run python scripts/benchmark_requirement_support.py --arm lexical-requirement-aware --runs 50 --warmups 5 --output .tmp/impact-fitcv.json
uv run python scripts/benchmark_requirement_support.py --arm current-hash --runs 50 --warmups 5 --output .tmp/impact-current-hash.json
uv run python scripts/compare_requirement_support.py --inputs .tmp/impact-lexical-baseline.json,.tmp/impact-lexical-ablation.json,.tmp/impact-fitcv.json,.tmp/impact-current-hash.json --output .tmp/fitcv-impact-report.json
```

Dry-run paired live evaluation after offline acceptance:

```powershell
uv run python scripts/evaluate_requirement_support_live.py --input path/to/paired-evaluation.json --output .tmp/live-dry-run.json
```

Dry-run validates fixture, scenario, model, template, generation settings, and output-budget parity without provider calls. Do not report final generated-CV quality, provider token usage, or retrieval optimization gains from offline benchmark output alone.

Authorized live paired evaluation:

```powershell
$env:FITCV_LLM_API_KEY = '<load from local .env without printing it>'
uv run python scripts/evaluate_requirement_support_live.py --input path/to/paired-evaluation.json --output .tmp/live-result.json --live
```

Live inputs must include one prompt and deterministic review rubric per baseline/FitCV variant. The evaluator makes exactly two calls per pair, records sanitized response metadata and provider usage, and reports baseline, FitCV, and `fitcv_minus_baseline` metrics separately. It does not repair or persist generated CV text.

### RAG impact test-suite handoff — 2026-09-25

Prepare the source-backed, sanitized corpus before any generation run:

```powershell
uv run python scripts/prepare_rag_impact_corpus.py --input data/linkedin-2026-09-25-22-54-17.json --base-fixture tests/fixtures/rag_impact_benchmark.json --output .tmp/rag-impact-derived-corpus.json --seed 20260925
```

Run offline contract and metric proof:

```powershell
uv run pytest -q tests/test_prepare_rag_impact_corpus.py tests/test_rag_impact_dataset.py tests/test_evaluate_requirement_support_live.py tests/test_compare_rag_impact.py tests/test_rag_impact_review_protocol.py tests/test_rag_impact_review_agents.py
uv run python scripts/compare_rag_impact.py --help
```

Reviewer roles are `grounding-reviewer`, `recruiter-quality-reviewer`, and
`review-adjudicator`. They receive blinded paired outputs, emit versioned JSON
annotations, and never receive arm identity, raw CV text, or authority to alter
outputs. See `docs/rag-impact-review-protocol.md` and
`docs/rag-impact-review-agents.md`.

Run existing deterministic benchmark arms separately from full-profile versus
RAG generation impact. Use `scripts/compare_rag_impact.py` only when fixture,
rubric, model/template, generation settings, and scenario fingerprints match.
Failed calls, missing reviews, unresolved adjudication, and unavailable cost
remain visible in reports and cannot improve gate decisions.

Live execution requires explicit approval for provider/model, credential source,
maximum spend, reviewer coverage, held-out lock, and raw-output handling. Keep
the source and generated outputs outside Git; record hashes and sanitized
metrics only. No live quality claim follows from offline or mocked output.

Offline acceptance evidence from September 25, 2026: the focused suite passed
35 tests. Corpus preparation produced source SHA-256
`5f934050146069035b84ec186846de79056339892657dc2e615a4f84198f69c5`, exact
splits of 10 development, 10 pilot, and 20 held-out cases, and corpus SHA-256
`f293bba4979b35acf1f2215de0bd8f96c67a1d832d946eb2d0dd8725f37bec39`.
Lexical ablation and requirement-aware arms each ran 50 measured runs with 5
warmups, shared fixture SHA-256
`d0ce5b4e52addfc1be2a107dd7900892e84733a34cc341ad003bdf6f102f7d40`, and
`provider_calls: false`. Selected requirement recall was `0.933333` for
ablation and `1.0` for requirement-aware; selected evidence-pair recall was
`0.875` and `0.9375`. Existing validation cases passed `6/17` in both outputs;
that fixture limitation is retained as a report caveat, not converted into a
quality claim.

### Impact measurement result — 2026-09-25

- Offline run used 16 independent scenarios, 50 measured runs, 5 warmups, and fixture SHA-256 `c35c1d9027809e8cad204e048e1c7d89c304013b22e98e91bc9404e9e6923c3c`.
- FitCV selected requirement recall `1.0` and evidence-pair recall `0.9375`; conventional baseline and ablation reached `0.933333` and `0.875`. A/C and B/C deltas were `+0.066667` and `+0.0625`; C/D deltas were `0.0`.
- Explicit-link arms reported assignment precision `1.0`; conventional baseline precision is `not_applicable`. No incorrect pairs appeared.
- Offline gate passed. Authorized live run used 6 paired scenarios, 12 provider calls, model `cx/gpt-5.6-luna`, and fixture SHA-256 `c35c1d9027809e8cad204e048e1c7d89c304013b22e98e91bc9404e9e6923c3c`.
- Live result: baseline and FitCV both reached requirement coverage `1.0`, unsupported factual claim rate `0.0`, first-pass acceptance `1.0`, and final acceptance `1.0`; FitCV minus baseline was `0.0` for each metric. Provider usage reported `34,965` total tokens; cost was unavailable.
- Live review uses `deterministic_fixture_rubric_v1`, so results measure fixture-term coverage and marked unsupported claims, not human stylistic quality. Keep production retrieval and selection defaults unchanged; next optimization requires a live workload where offline selection differs.

## Location And Language Eligibility

Phase 1 uses one path for both factors:

`raw evidence -> canonical fact -> evaluator truth -> absolute normalizer -> policy projection`

- provider adapters preserve source geography at ingest boundaries
- `location_type` remains work mode; `actual_location` remains geography
- job-language requirements remain distinct from skill entities
- candidate profile adaptation occurs once before factor evaluation
- every passed or rejected enriched row carries the same eligibility payload and policy fingerprint
- hard gates run before shortlist and ranking inputs are built
- only confirmed `gate_required` failures reject; unknown evidence stays eligible
- Phase 3 consumes these factor values without changing their absolute normalization or eligibility truth

## Vector Shortlist And Fallback

Phase 2 requests vector retrieval and preserves that requested strategy in diagnostics. Compatible vectors use one path:

`eligible jobs -> valid cosine evidence -> total vector order -> production Top N`

- ordering is `vector_similarity` descending, then `job_url` ascending
- one latest embedding row per job URL is selected by `created_at DESC, id DESC`
- missing, invalid, stale, or contract-incompatible vectors use deterministic lexical ranking only when the caller supplies the eligible structured job batch
- vector and lexical rows never mix in one shortlist
- diagnostics record `requested_strategy`, `effective_strategy`, `fallback_reason`, backend identity, model, dimension, contract fingerprint, and result counts
- absent fallback data produces `effective_strategy: unavailable`; retrieval never changes silently
- `raw_shortlist` remains checkpoint compatibility name for production retrieval rows
- `shortlist_diagnostics` preserves coverage and cutoff metrics in checkpoint state
- deterministic below-cutoff audit rows exist only in `stage_transition_artifacts.stages.shortlist.audit_sample`
- audit rows never reach shortlist persistence, AI scoring, ranking, exports, or `strong | stretch | skip` labels
- continuation preserves prior completed shortlist artifact block, including audit evidence, while current execution updates only stages in its execution segment

### Requirement-Aware Shortlisting

`pipeline.shortlist_strategy` is independent from `pipeline.retrieval_strategy`.
The production default is `core_pareto_evidence_v1`; it retains all
evaluation-pool rows in the admission ledger. Both strategies use
`pipeline.vector_search_top_n` as the admission ceiling (50 by default), and
`pipeline.ai_score_top_n` cannot exceed it. Retrieval
relevance finds candidate evidence only; it does not establish candidate support
or decide admission. Each decision records `shortlist_strategy`,
`eligibility_policy`, `policy_version`, `evaluation_pool_id`,
`assessment_fingerprint`, `pareto_front`, `support_tier`, `admission_rank`,
`coverage`, and the admission or exclusion reason (`within_core_coverage_cutoff`,
`capacity_exceeded`, or `hard_screening_exclusion`). Use
`query_shortlist_admission_decisions()` for complete admitted and non-admitted
operator records; bounded stage samples remain diagnostic only.

Coverage uses `S` for verified qualified support, `P` for attributable partial
fulfillment, missing qualifiers (such as academic or project evidence for
professional or duration qualifiers, recorded in `unmet_qualifiers`), or
verified transferable support, `E` only for an occurrence-matched no-support
result with explicit review provenance (`reviewed=true` or equivalent
completed `review_status`), and `U` when assessment is missing, unresolved,
failed, or `relevant_unverified`. Lexical/semantic relevance cannot upgrade `U`
or overwrite verified, partial, qualifier-failed, or contradicted states.

Canonical concepts are kept separate from job-specific JD occurrences: each
clause occurrence preserves its source wording, `AND`/`OR` compound structure,
and material qualifiers (`unmet_child_ids` / `unmet_parts`), and multiple
attributable evidence facts combine against that single occurrence without
inflating the coverage denominator or leaking across conflicting qualified
identities.

Unresolved `U` occurrences expose `unknown_classification` and `retry_reason`:
only retryable failures or incomplete supported-assessor runs with remaining
attempt budget (`retryable_failure`, `retryable_unassessed`, `retryable_pending`)
are `retry_eligible=true` for bounded reassessment (`max_attempts=2` default),
which re-enters selection without expanding admission capacity. Structural
categories without a supported assessor (`structurally_unassessed`,
`unsupported_assessor`), `relevant_unverified` items without a retryable
failure, `legacy_unreviewed` items missing review provenance, and
`attempt_budget_exhausted` items remain `U` with `retry_eligible=false`.

After authoritative Screening hard exclusions (`hard_screening_exclusion`) and
applicable bounded reassessment, global capacity admission orders eligible jobs
by `support_tier` (`positive_support` for core `S`/`P` -> `unresolved` for core
`U` or no extracted core clauses -> `reviewed_no_support` for reviewed core `E`).
Within each tier, the global cutoff compares mean full support and then mean
positive support across active core categories; tied jobs favor broader core
coverage before the existing evidence tie-breakers. An absent category is not
counted, while an unresolved clause within an active category stays in its
denominator. Pareto fronts remain mask-local diagnostics, not globally
comparable ranks. Confirmed Screening eligibility failures cannot be rescued
by coverage; unknowns and evidence-derived duty gaps are not hard gates.
Extraction confidence is tracked separately from fit. An enrichment fallback,
missing core clauses, or a recognizable requirement bullet absent from the
structured clauses lowers admission confidence without rewriting the profile
match or dropping a genuinely short posting. When no plausible uncertain
posting is already inside the scoring prefix, one with at least two raw
profile-skill matches can use an existing slot without displacing a clean
posting with full or partial core support. The top slot, Screening gates, and
existing shortlist and AI budgets are unchanged. The complete admission ledger preserves `capacity_exceeded`, rank, policy identity,
and raw-hit presence so capacity exclusion is distinguishable from a retrieval
miss.

`pipeline.shortlist_policy` is a compatibility label for diagnostics and resume;
it does not configure a second set of eligibility rules.
`pipeline.shortlist_shadow_enabled` records a comparison without changing the
legacy downstream shortlist. Shadow retrieval and requirement-aware assessment
use the same recall-safe evaluation pool; legacy-only soft-filter exclusions are
recorded as diagnostics while configured hard exclusions remain outside the
pool. Resume rejects a checkpoint when its persisted shortlist strategy or
eligibility policy conflicts with the active configuration.

The strategy was explicitly promoted on 2026-11-22 against the recorded
blocked evaluation artifact at
`docs/superpowers/evidence/2026-11-21-fitcv-shortlist-promotion-blocked.json`.
That artifact remains `promotion_eligible: false`; the switch is an operator
override, not a claim that the missing occurrence labels, frozen legacy
baseline, and cold/warm latency-cost gates passed. Roll back by setting
`pipeline.shortlist_strategy` to `legacy_retrieval_v1` and
`pipeline.shortlist_policy` to `legacy_production_v1`.

Promotion evaluation is explicit and fail-closed. Run the frozen-pool evaluator
with a reviewed profile revision, split ID, requirement and eligibility
fingerprints, and cache condition:

```powershell
py scripts/evaluate_requirement_aware_shortlisting.py `
  --fixture tests/fixtures/requirement_aware_admission_pool.json `
  --output .tmp/requirement-aware-shortlist-evaluation.json `
  --profile-revision <profile-revision> `
  --as-of <utc-timestamp> `
  --split-id <held-out-split-id> `
  --requirement-contract-fingerprint <fingerprint> `
  --eligibility-policy-fingerprint <fingerprint> `
  --cache-condition cold `
  --legacy-baseline .tmp/legacy-shortlist-baseline.json `
  --retrieval-cost .tmp/requirement-aware-retrieval-cost.json `
  --latency-sample-ms <sample-1-ms> `
  --latency-sample-ms <sample-2-ms>
```

`--legacy-baseline` supplies the matching frozen legacy metrics object with
`recall_at_50`, `p95_latency_ms`, and `retrieval_cost.total`. `--retrieval-cost`
supplies the requirement-aware cost object. Repeat `--latency-sample-ms` for
the frozen sample set; run the command once per cold/warm cache condition.

Exit code `2` means promotion is blocked because reviewed occurrence labels,
frozen legacy baselines, or required latency/cost samples are missing or fail a
gate. The evaluator records input, policy, split, cache, metric, gate, and
selection fingerprints in the JSON artifact; it never changes the production
strategy.

## Ranking-V2 Fixed Baseline

Phase 3 uses one path for every admissible scored job:

`holistic AI scalar -> baseline_fit -> baseline_fit_label -> global baseline_rank -> configured Final Top N (default 15)`

- `config/policy/ranking.yaml` owns one exact, versioned policy; production accepts only `holistic_ai_only`
- AI scoring emits `ai_score` plus diagnostics; model-authored labels have no ranking authority
- `holistic_ai_fit` is the bounded AI scalar and sole active baseline contribution
- six structured factors remain independently normalized, weighted, persisted, and observable
- hard-gated or disabled location/language factors are removed once from effective structured weights, then retained weights renormalize once
- missing factor inputs use globally stable policy defaults, never cohort statistics
- ordering is `baseline_fit DESC`, `raw_job_fingerprint ASC`, then `job_url ASC`
- vector similarity/rank remain shortlist evidence and never affect baseline score, label, fingerprint, or tie order
- canonical ranking rows use `baseline_fit`, `baseline_fit_label`, `baseline_rank`, factor records, policy versions, and `ranking_contract_fingerprint`
- new pipeline runs do not activate preference residuals; historical personalized fields remain readable for compatibility and never replace baseline facts
- checkpoint schema remains v1; centralized adapters read old ranking aliases and reject canonical/legacy conflicts
- stage-transition artifacts use v8 and preserve full-run/resume parity
- CV analysis consumes persisted baseline truth only; gap findings, vector evidence, and AI diagnostics do not override ranking qualification
- A user may manually start Stage 7 for a validly scored job outside Final Top N with a recorded reason; this does not change score, rank, or the canonical ranking order
- Stage 7 readiness uses usable source JD text and attributable candidate evidence; the enrichment `description_complete` flag is diagnostic and does not block generation

## CV validation diagnostics and finalization

CV generation records keep independent lifecycle dimensions: `content_validity`, `technical_status`, `draft_disposition`, `review_status`, `pdf_status`, and `persistence_status`. `submission_clearance` is derived from those fields and page-fit evidence; no review event or legacy status can grant clearance by itself.

New failures emit typed diagnostics with a stable `code`, `category`, `severity`, `blocking`, `retryable`, `terminal`, `source`, and structured `facts`. The primary diagnostic is selected by registry precedence after deterministic code/fact deduplication. Human-readable messages are display text only. Unknown producer codes are retained as `unclassified_failure` rather than inferred from message wording. Legacy `status` and `reason_code` fields remain readable as projections.

Validation failures that have usable structured or Markdown drafts are stored separately as quarantined validation drafts. Quarantine is retry/debug context only: it is excluded from accepted CV lists, downloads, exports, review approval, and reuse cache hits. A retry creates a new linked attempt and leaves the original quarantine immutable.

Stage 7 reuse/checkpoint compatibility includes validation-policy, diagnostic-schema, section-policy, and skill-provenance versions. Affected generation/validation work is invalidated without invalidating compatible Stage 6 ranking work.

### Indexed Stage-Result Reuse

Ranking AI scoring (`ranking_ai_score`) and CV generation (`cv_generation`) reuse prior eligible results through bounded indexed SQLite lookups (`stage_reuse_entries` via `ix_stage_reuse_entries_lookup`, and `cv_versions` via `ix_cv_versions_reuse_fingerprint`) rather than scanning historical run exports or ineligible records:

- Reuse requires an exact match across all five authoritative identity dimensions enforced by `fitcv.reuse_law_engine` (`build_indexed_reuse_key` / `verify_indexed_reuse_candidate`): `input_fingerprint`, `candidate_identity`, `config_fingerprint`, `policy_fingerprint`, and eligible `scope` (`succeeded_only` vs `succeeded_or_checkpointed`).
- Missing, null, empty, or mismatched values on any identity dimension remain a cache miss and fall through to fresh computation.
- Ineligible historical or legacy records—including failed, cancelled, running, `review_required`, `not_validated`, `submission_clearance != 'eligible'`, quarantined drafts, empty Markdown, or legacy rows lacking complete identity fingerprints—are excluded as cache misses while preserving read compatibility.
- When `cv_generation` hits an eligible indexed `cv_versions` record (`generation_status = 'generated'`, `submission_clearance = 'eligible'`, verified content/identity, and `cv.workflow.regenerate` is not set), `run_pipeline` consumes the stored validated Markdown (and verified PDF/render proof on the fast path, or canonical rerender on stale/missing proof) with zero new workflow or LLM invocations and records `cv_generation_reuse_status = "reused_exact_match"` on the new run-scoped `cv_versions` row.
- **Bounded CV Reuse Scanning & Cap Handling**: `lookup_reusable_cv_versions_with_status` filters by candidate identity, config/policy fingerprints, scope, and legacy compatibility (`source_profile_revision`, `source_settings_revision`, `reuse_identity`, missing `pipeline_runs` link) across ordered keyset pages (`page_size`, default `100`) without hydrating `cv_markdown` or `pdf_content_blob` during scan. If an explicit `max_scan_rows` cap stops scanning before source exhaustion without filling the requested matches, lookup returns `lookup_status = "incomplete"` (`scan_cap_reached = True`, `source_exhausted = False`), and `run_pipeline` records a bounded `lookup_incomplete` failure instead of misclassifying the bounded scan as a cache miss or falling back to fresh `run_cv_workflow`.
- **Batched Ranking Reuse Budget**: `_IndexedRankingReuseMapping` resolves `N` unique `ranking_ai_score` fingerprints in bounded batches (`reuse.ranking.batch_size` = `B`, default `100`) over one read-only SQLite connection (`<= ceil(N/B)` indexed `stage_reuse_entries` queries plus `RANKING_REUSE_FIXED_QUERY_OVERHEAD = 1` fixed table-discovery query), retaining all five identity checks and zero-DB-op bounded snapshot fallback for unresolved fingerprints (rejecting stale or cross-candidate snapshot rows).
- **Checkpoint and Publication Safety**: verified checkpoint hits are removed from indexed prefetch requests after exact identity and validity checks. Indexed lookups receive a limit sized to the unresolved fingerprint set, so requests above the former 1,000-row cap can complete. Newly computed ranking results are published for reuse only after the run reaches an eligible completion state, preserving an older eligible entry while a newer run is incomplete or fails.
- **Deferred Ranking Publication Contract**: direct `run_pipeline` results expose pending entries through the internal `_deferred_reusable_stage_entries` field when publication is deferred, including ranking-only exits. The managed worker consumes those entries and publishes them only after a persisted checkpoint or successful terminal commit; its returned `ranking_reuse_publication_status` reports `published`, `ineligible`, or `failed`. A pipeline caller that does not own durable settlement receives `deferred` and the pending entries rather than publishing early. Failure or cancellation leaves previously eligible entries intact.
- **CV Settlement and Reporting**: once a generated CV artifact and its authoritative outcome have been persisted, later reporter or diagnostic-observation callback failures are logged as optional publication failures. They do not change the already persisted CV outcome or convert it into a generation/persistence failure.
- **Batched CV Admission**: `_lookup_reusable_cv_versions_batch` resolves prepared candidate fingerprints in bounded groups before the generation scheduler admits work. A failing lookup is isolated to its candidate; eligible identity filters are applied before result limits where the persisted fields match the canonical verifier. Legacy rows retain canonical application verification and scan-cap exhaustion remains an explicit incomplete lookup.
- **Prepared Reuse Identity**: `_PreparedStageReuseContext` normalizes candidate, configuration, policy, and scope identity once for a stage invocation and builds expected keys for individual fingerprints. Indexed and legacy candidates still pass the canonical verifier at their trust boundaries.
- **Routine Write Schema Cost**: runtime reuse writes assume the database was initialized by startup/migration. They do not issue DDL; unsupported schemas are rejected by the normal schema checks before the write transaction.
- **Authoritative Ranking Reuse Preparation Boundary**: `run_pipeline` is the single owner of ordinary `ranking_ai_score` reuse preparation across fresh, resumed, and ranking-only runs. When `ranking` executes with reuse enabled, `run_pipeline` collects fingerprints once from the authoritative `shortlist[:ai_score_top_n]` via `_collect_ranking_reuse_fingerprints` (caching each `build_ai_score_input_fingerprint` record for `execute_ranking_stage`) and performs one batched indexed lookup pass via `_IndexedRankingReuseMapping.prefetch`. The control-plane worker (`worker_job.execute_pipeline_run`) does not perform speculative upstream ranking evidence projection, fingerprinting, or `stage_reuse_entries` lookups; if checkpoint or replay inputs already supply compatibility `late_stage_reuse_snapshots` / `reuse_snapshots`, the worker forwards them unchanged to `run_pipeline(..., reuse_snapshots=...)` without worker-side queries, and `_IndexedRankingReuseMapping` retains all identity, scope, and `score_status == "valid"` checks on fallback rows.

## Execution Modes

- full run (`Run All`)
- checkpointed run (`Stage by Stage`)

Mode changes pacing, not stage truth semantics.

## Contracts and Evidence

- stage outcomes are stage-owned truth
- operator summaries are derived views
- run artifacts/events must remain consistent with stage-owned outcomes
- `StageResult`/trace fields and run exports are the audit surface

## Two-Layer Observability Ownership

Observability separates run-level and item-level surfaces:

- **run-summary layer**
  - run-level events and summaries remain operator entrypoint surfaces
  - aggregate completion/debug surfaces describe run-wide behavior
- **item-observation layer**
  - item-level analysis/generation traces capture one candidate-job attempt at a time
  - item observations carry reviewer-facing input/output plus structured metadata for filtering

Ownership rule:

- run-summary surfaces answer **how run behaved overall**
- item observations answer **what happened for one candidate-job attempt**
- avoid duplicating full item raw IO into aggregate run-summary payloads

## Portability Expectations

- sqlite backend must preserve operator-visible contracts
- provider/model routing must be config/env controlled, not hardcoded

## Symmetry and Invariance Rules

- AI-stage decisions are backend-invariant: the same input must resolve the same routed AI provider/model regardless of SQLite file location or startup surface.
- Backend differences are persistence-only: storage schema/adapter metadata may differ, but AI decision logic, runtime evidence, stage traces, and provenance semantics remain equivalent.
- Fresh calls emit ordered `llm_runtime_observations`; reuse, replay, resume, blocked, and skipped cases emit zero new evidence.
- The runtime must treat `control_plane.model_routing.parts.*` as authoritative for AI stage provider/model selection.
- Historical late-stage mode fields are read-only compatibility data and never override unified routing or stage meaning.
- Location and language use the same factor result envelope and policy projection table for all admissible statuses and modes.
- Eligibility normalization is policy-versioned and run-cohort independent; filtered jobs cannot change surviving jobs' normalized values.
- Full-run and stage-resume paths build candidate fit context once and preserve identical eligibility payloads.
- Baseline normalization is absolute and cohort-independent; changing Top-N, unrelated rows, or input order cannot change a surviving job's score or label.
- Full-run, checkpoint resume, app replay, worker replay, exports, and CV analysis consume the same ranking contract fingerprint and canonical baseline fields.

## AI Credential and Error Contract

- Sole repo-native AI credential input: `FITCV_LLM_API_KEY`.
- Internal runtime uses `FITCV_LLM_API_KEY` without credential aliases or alternate provider clients.

Fail-fast guarantees:

- missing routed AI model/provider -> explicit runtime configuration failure
- missing AI API key for routed provider -> explicit runtime credential failure
- no hidden fallback to legacy provider defaults in unified runtime path

## Related Docs

- [architecture.md](architecture.md)
- [usage.md](usage.md)
- [FitCV-pipeline.md](FitCV-pipeline.md)


## Phase 4 Decision Feedback

1. Vector search emits each production row with normalized job embedding, vector fingerprint, and embedding-contract fingerprint.
2. Scoring requires a one-to-one URL match, then propagates evidence with the job raw fingerprint.
3. Completed-run export builds `decision_feedback_source_v1` from every evidence-complete production scoring row, including scored-not-ranked rows.
4. Native 1–5 forms append `set_rating` or `clear_rating` events without changing ranking, fit labels, CV eligibility, or application history.
5. Effective ratings use SQLite `event_sequence`; timestamps and UUIDs remain audit metadata only.
6. Phase 5 reduces complete event snapshots through the shared reducer and compiles rated pairs into deterministic weighted edges; no database edge table or ranking effect exists.
7. Phase 6 replays one compatible episode cohort offline, solves one bounded latent residual from zero with optional CVXPY + CLARABEL, and evaluates by held-out episode. It emits typed artifacts only and cannot change runtime ranking, labels, CV eligibility, or application history.
8. Phase 7 verifies current persisted evidence, applies one symmetric promotion gate against zero baseline and compatible parent, suppresses equivalent vectors, and stores immutable candidate/training records.
9. Manual activation changes one SQLite active snapshot. Each new run resolves once before ranking and freezes that payload in checkpoint state; resume never re-resolves. Personalized order may move jobs across top-N, while baseline `strong|stretch|skip`, CV analysis eligibility, and generation gates remain unchanged.
