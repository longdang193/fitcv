# Design

## Context

See `proposal.md` and `specs/job-shortlisting/spec.md` for the motivation and behavior contract.

The current pipeline order is `normalize -> enrich -> rule_filter -> shortlist -> ranking -> cv_analysis -> cv_generation`. The shortlist stage currently uses bounded vector/lexical retrieval and stores raw-hit/cutoff diagnostics. Downstream code already has reusable support outcomes, partial occurrence builders, qualified support handling, verified versus unverified support, contradiction handling, and supporting evidence IDs, but it does not yet provide one universal occurrence contract for every shortlist category. Evidence projection and retrieval are already cached/persisted infrastructure rather than a separate service.

The change must preserve stage checkpoints, resume behavior, operator inspection, downstream fit truth, and existing artifact ownership. The repository has substantial unrelated working-tree changes; implementation must remain scoped to the shortlist change.

### Run 1018 regression evidence

The completed run snapshot `artifacts/live_run_1018a496-f676-4503-8bb9-9e1f7fa4e86d/stage-artifacts.json` contains 424 normalized jobs and 376 shortlist-eligible rows. Both investigated postings passed the rule filter, then were excluded before Stage 6 with `capacity_exceeded`: the Indeed posting ranked 55/376 with required coverage 1/13 and duties 0/5; the Infineon posting ranked 346/376 with required coverage 0/10 and duties 0/7. Neither has a Stage 6 score or final rank. The manifest has zero supported or partial duties across all 376 rows. Twelve rows with incomplete active-core masks occupy admission ranks 2–13, ahead of the Indeed row. These are observed snapshot facts; inferred post-fix scores and ranks are unknown.

The same snapshot points at `%LOCALAPPDATA%/FitCV/data/candidate_profile.yaml`, rather than the repository file `data/candidate_profile.private.2026-11-06.v5.yaml`. The files currently differ, but the run does not preserve the historical contents of the local file. Do not claim a counterfactual against the named YAML without pinning and explicitly using that profile revision.

The source review of commit `fda41f1dc6a55d904922d807a3f19831824338ef` had no run artifacts and therefore could not identify the first exclusion stage. The local run snapshot resolves that uncertainty for this case: Infineon was excluded at Stage 5, so Stage 6 evidence limits, the then-configured final ranking cutoff, and Stage 6-to-7 handoff checks did not cause this run's outcome. Those remain separate potential risks for other jobs and are handled by the ranking contract or explicit follow-up evaluation, not by weakening this shortlist change's identity/provenance safeguards.

The review's partial-support example uses an illustrative `0.5` weight, not a measured result. Do not introduce a numeric weight: preserve `S`, `P`, `E`, and `U` distinctly and give positive partial support a deterministic, explicit admission role. The ranking change requires configurable Final Top N with its current default retained and Top 30 supported when the operator chooses a broader selection; this does not change Stage 5's Top-50 capacity.

## Goals / Non-Goals

**Goals:**

- Make requirement-specific evidence coverage the admission input while retaining retrieval as an evidence-candidate mechanism.
- Reuse the existing candidate evidence projection and requirement-support semantics.
- Provide one deterministic selector implementation for full-run and staged execution.
- Preserve a bounded Top-50 result, stable replay/resume behavior, and inspectable decisions.
- Make the recall-safe evaluation pool, eligibility-policy identity, and strategy projection explicit so shadow evaluation cannot reconstruct different inputs.
- Enable shadow comparison and safe rollback before changing the production default.
- Ensure missing category extraction and missing category assessors cannot appear as confirmed no-support or gain capacity priority by producing a different active-core mask.
- Preserve actual shortlist exclusion reasons in the operator and export surfaces.

**Non-Goals:**

- Rewriting candidate-profile ingestion, evidence projection, CV analysis, CV generation, or downstream ranking.
- Adding a new database, search service, model provider, or required dependency.
- Replacing factual evidence and integrity checks with shortlist results; duplicate optional-metadata or legacy readiness predicates are owned by the ranking/CV-pipeline change.
- Introducing a weighted mega-score to replace Pareto ordering.
- Making preferred qualifications an admission gate or allowing missing evidence to prove absence.
- Recomputing historical run 1018 scores or silently substituting a different candidate profile during replay.

## Decisions

### 1. Use one canonical shortlist executor

Extract the selection boundary into one pure orchestration path consumed by both the main pipeline and `execute_shortlist_stage()`. Before either strategy applies retrieval or capacity, construct one annotated recall-safe evaluation-pool object containing canonical job IDs, source-stage provenance, legacy eligibility decision/reason, requirement-aware eligibility decision/reason, and the eligibility-policy identity. The executor receives that common pool, candidate evidence projection, requirement contract, policy version, and `admission_capacity`, then returns admitted rows plus inspectable non-admission rows. Legacy production continues to consume only its legacy projection while legacy remains the default; shadow evaluation gives both adapters the same pre-capacity pool and records legacy exclusions separately.

**Alternative rejected:** patching only the vector-search helper. The current pipeline and staged runner have separate orchestration paths, so that would leave behavior inconsistent.

### 2. Reuse the existing requirement-coverage vocabulary

Build shortlist coverage from one canonical requirement-occurrence builder owned by the contract layer (`src/fitcv/contracts.py`) rather than inventing a second status vocabulary. The occurrence schema must preserve a stable `occurrence_id`, category (`required`, `duties`, or `preferred`), source requirement ID or source span, source wording, qualifiers, required/preferred flag, and compound operator/child occurrence IDs for AND/OR clauses. Required/preferred skill entities, responsibilities, mandatory clauses, languages, and other applicable requirements adapt into this schema; duplicate source clauses remain separate occurrences. Both shortlist coverage and late-stage analysis consume the builder, while adapters preserve existing source-specific fields.

The shortlist projection maps existing support outcomes into `S`, `P`, `E`, and `U`, keeps `contradicted` as a separate critical-gap signal, and retains occurrence IDs and evidence IDs for traceability. P0b/oracle requirement IDs are correlated to runtime occurrences through the canonical source requirement ID or a deterministic source-span/canonical-identity mapping; they are not assumed to be interchangeable.

Matching is implemented in `assess_requirement_occurrences()` and is identity-first:

- Build the authoritative identity set from `occurrence_id`, `requirement_id`, `source_requirement_id`, `requirement_instance_id`, and supported related-ID fields.
- If an evidence item contains any authoritative identity, accept it only when an identity variant matches the current occurrence; never fall back to wording or skill concepts after an identity mismatch.
- For an evidence item with no authoritative identity, permit only exact normalized source-wording fallback when that wording maps to exactly one top-level occurrence in the current job. Zero or multiple candidates produce no occurrence match, never fan-out, and remain eligible for independent `E`/`U` assessment.
- Do not introduce a new semantic skill-matching path in shortlist selection; candidate retrieval remains responsible for producing evidence candidates.

The projection is deterministic and does not depend on which evidence is shown in the compact explanation:

- `S`: verified support in either selected or unselected assessment-pool evidence.
- `P`: support for only part of a clause or mandatory qualifier, with the missing qualifier retained.
- `E`: completed assessment found no support for the occurrence.
- `U`: retrieval or assessment failure, pending resolution, or unresolved verification.

Each top-level clause emits one final verdict. Child results used to evaluate an AND/OR tree remain diagnostics and are not additional coverage clauses. `build_coverage_summary()` exposes top-level verdicts in `coverage["states"]` and retains child results in `coverage["compound_diagnostics"]`; Stage 6 handoff and evaluation metrics consume only `states`.

For AND, all required components are needed for `S`; missing qualifiers/components remain visible in `P`. For OR, rank child outcomes by `S > P > E/U`, retain all children at the best state as satisfying paths, and derive compound evidence IDs, provenance, contradiction, and qualifier diagnostics from those paths only. Thus a supported alternative is not downgraded by an unused weaker alternative. `E` is assessed-but-not-evidenced, not a capability-absence claim. Explanation selection never changes the assessment state.

**Alternative rejected:** treating a global candidate summary or a single similarity score as requirement support. It loses qualifiers, source provenance, and AND/OR semantics already represented by the downstream coverage contract.

### 3. Separate assessment retrieval from explanation selection

For each requirement occurrence, retrieve candidate evidence using the existing lexical/semantic mechanisms and cache the candidate IDs by profile revision, evidence-projection fingerprint, requirement contract fingerprint, retrieval policy, eligibility-policy identity, and runtime policy version. Coverage validation can inspect more than three candidates. If low-confidence requirements or front overflow trigger deeper retrieval/validation, update the occurrence statuses first, then recompute active metrics, Pareto fronts, ranks, and capacity before producing the final admission decision. A separate final-selection step keeps at most three complementary evidence items for compact explanation.

**Alternative rejected:** passing `top_k=3` into coverage assessment. That would conflate an explanation-size limit with an evidence-existence decision and reintroduce false `E` results.

### 4. Use a typed core-coverage comparator

Represent each core category as an active metric with `supported_count`, `total_count`, and `ratio`; a category with no clauses is inactive and exposed as `N/A`.

- When both required and duties metrics are active, Pareto dominance requires no lower ratio on either metric and a strictly higher ratio on one.
- Pareto dominance is only evaluated between jobs with the same active-core mask (`required` present and/or `duties` present). Jobs with different masks are incomparable under dominance, so `N/A` never creates a comparison edge or a cycle.
- For front-overflow ordering across active masks, a candidate with positive `S` or `P` core support precedes a candidate with no positive core support; this prevents an incomplete mask from winning solely through incomparability and gives partial support a clear admission effect. `P` is positive but remains distinct from `S`; `U` is unknown, not positive support and not proof of incapability.
- Within the same support tier and compatible active dimensions, jobs in a front use this canonical lexicographic tuple, with higher values preferred unless marked ascending: `(evidence_validity_provenance DESC, confirmed_critical_gaps ASC, preferred_coverage DESC, canonical_job_identity ASC)`.
- `evidence_validity_provenance` is a normalized integer grade for the weakest attributable evidence supporting an active core occurrence (`0` none/invalid, `1` derived or unverified, `2` source-backed, `3` independently verified); aggregate by minimum across active core occurrences, with `0` when none has attributable evidence. `confirmed_critical_gaps` is the count of distinct active core occurrence IDs with a confirmed contradiction or confirmed qualifier failure; repeated evidence for one occurrence counts once.
- `balanced_core_support` is the minimum ratio across the job's active core metrics; it is `N/A` and tied when no core metric is active. `assessment_completeness` is `(S + P + E) / T` across active assessed occurrences, with `T=0` treated as complete, and `unknown_rate` is exposed separately as `U / T`; these are diagnostics, not overflow tie-break components. Missing evidence is represented by `U` and is never imputed into a ratio.
- The comparator operates on normalized integers and explicit active flags before any display rounding.

**Alternative rejected:** converting `N/A` to zero or one. That would manufacture evidence and distort front membership.

### 5. Implementation ownership and sequencing

Implement the defect fixes in `src/fitcv/shortlist_selection.py` before changing pipeline orchestration:

1. Harden `_matches()` and the occurrence-assessment setup without changing the `RequirementOccurrence` contract unless a failing fixture proves source identity is lost upstream.
2. Project compound children into `compound_diagnostics`, keep only top-level clauses in final `states`, and update `src/fitcv/pipeline_stage_runner.py::_stage5_evidence_payload()` plus `src/fitcv/shortlist_evaluation.py::_occurrence_metrics()` to consume final states.
3. Update `_sort_key()` to apply the explicit partial-aware support tier before the canonical tuple for front overflow across active masks; retain `balanced_core_support` and `assessment_completeness` only as persisted diagnostics.
4. Preserve the existing decision-envelope, checkpoint, and Stage 6 handoff fields; do not modify ranking, Pareto-front construction, admission capacity, or AI scoring outside the confirmed defects.

Land unit regressions beside the existing shortlist tests in `tests/test_shortlist_selection.py`, then add the handoff/resume assertions in the existing pipeline test modules. Verify the focused shortlist/evaluation/pipeline tests before the broader suite.

### 6. Keep eligibility and coverage separate

Retain confirmed hard constraints as pre-shortlist exclusions. Move uncertain or missing metadata to diagnostics carried into coverage and selection. The selector must not reinterpret a soft filter failure as a confirmed candidate gap. The rollout policy matrix is explicit:

| Policy/mode | Hard exclusions | Diagnostic-only values | Downstream projection |
| --- | --- | --- | --- |
| `legacy_production_v1` | Existing pre-enrichment freshness/applicant-count gates, configured known mismatches, and legacy missing-fit-context behavior | Existing legacy diagnostics | Legacy-admitted rows only |
| `requirement_aware_v1` | Pre-enrichment freshness/applicant-count gates and configured known mismatches | Missing fit context and unknown field values | Requirement-aware admission result |
| `shadow` | Uses the shared recall-safe pool; records legacy exclusions without removing those rows from requirement-aware evaluation | All policy diagnostics retained | Legacy projection remains the only downstream input |

The matrix is persisted with every decision. A fresh run resolves the configured policy; a resumed run uses the persisted policy identity and never silently changes it.

**Alternative rejected:** removing all rule filtering. Global freshness, applicant-count, contract, location, or policy gates may remain valid hard constraints when explicitly configured and evidenced.

### 7. Extend, do not replace, shortlist artifacts

Persist a versioned decision envelope alongside compatible legacy fields:

```json
{
  "shortlist_strategy": "core_pareto_evidence_v1",
  "eligibility_policy": "requirement_aware_v1",
  "policy_version": "...",
  "evaluation_pool_id": "...",
  "admission_capacity": 50,
  "admitted": true,
  "admission_rank": 7,
  "pareto_front": 1,
  "decision_fingerprint": "...",
  "assessment_fingerprint": "...",
  "coverage": {
    "required": {"supported": 3, "partial": 1, "not_evidenced": 1, "unknown": 0, "total": 5, "ratio": 0.6},
    "duties": {"supported": 4, "partial": 1, "not_evidenced": 0, "unknown": 0, "total": 5, "ratio": 0.8},
    "preferred": {"supported": 2, "partial": 0, "not_evidenced": 1, "unknown": 1, "total": 4, "ratio": 0.5}
  },
  "supporting_evidence_ids": ["ev-101", "ev-205"],
  "admission_reason": "pareto_front_1",
  "exclusion_reason": null
}
```

Legacy raw-hit, retrieval cutoff, and backfill diagnostics remain available during migration so old run artifacts are readable and the shadow comparison can explain disagreements. `pipeline.vector_search_top_n` remains the legacy retrieval-depth/cutoff diagnostic; it is never reused as the Pareto `admission_capacity`. The durable writer is `persist_shortlist_admission_ledger()`. The supported operator read path must add a corresponding query/read model alongside `src/fitcv_cp/sqlite_store.py::query_run_jobs()` and expose it through the canonical app/export surface, covering both admitted and non-admitted rows rather than only bounded diagnostic samples.

### 8. Roll out behind a strategy setting

Use `config/runtime/pipeline.yaml:pipeline.shortlist_strategy` as the selector owner, separate from `pipeline.retrieval_strategy`, with `legacy_retrieval_v1` as the rollback selector and `core_pareto_evidence_v1` as the promoted selector. Use `pipeline.shortlist_shadow_enabled` only to enable side-by-side evaluation; shadow mode does not change downstream inputs. Persist selector strategy, eligibility policy, and policy version in shortlist diagnostics and checkpoint state. On resume, the persisted values win; a legacy checkpoint with no selector fields resolves to `legacy_retrieval_v1` plus `legacy_production_v1`, while a new checkpoint/config mismatch fails closed with an explicit diagnostic instead of silently switching policy. Preserve legacy production exclusions, including missing fit context, during rollout. For admission-only comparison, build one recall-safe evaluation pool and record legacy eligibility exclusions separately. The normal promotion path requires every documented acceptance gate to pass; an explicit operator override may switch production earlier only when the blocked evaluation artifact and rollback target are recorded. Rollback is a configuration change to the legacy strategy; no destructive data migration is required.

**Alternative rejected:** comparing the new selector only with jobs already admitted by the legacy Top 50. That cannot measure recovery of jobs lost by the old gate.

### 8. Bound cost without weakening correctness

Build the candidate evidence projection once per profile revision and reuse it across requirements and jobs. Use bounded concurrency and cache hits for common canonical concepts. Reserve deeper semantic retrieval or additional validation for low-confidence requirements and Pareto-front overflow; do not reduce the correctness contract to the final explanation limit.

### 9. Distinguish extraction absence from assessment absence

The occurrence builder and evidence assessor must share one category-aware contract. Responsibilities emitted as strings must be adapted to the same duty occurrences consumed by assessment. Every top-level occurrence must receive exactly one final assessment; if a category adapter or result is missing, preserve it as `U` with a reason rather than letting an empty assessment collection turn it into `E`. Use authoritative source identity/span to collapse duplicate extraction of the same clause while preserving distinct clauses. A category is `N/A` only when complete extraction establishes that no clauses of that category apply.

### 10. Prevent active-mask incomparability from distorting capacity

Keep Pareto dominance restricted to compatible active dimensions and preserve true `N/A` semantics. When masks differ, use an explicit deterministic cross-mask ordering that compares shared active dimensions and does not award earlier priority merely for having fewer assessed dimensions. In particular, a row with zero supported core occurrences cannot outrank an otherwise-incomparable row with positive supported core evidence solely because the former has an incomplete mask. Pin this behavior with an overflow fixture reproducing the run-1018 pattern; retain the capacity of 50 and permutation determinism.

### 11. Preserve the actual exclusion decision

The shortlist ledger remains the decision source of truth. Run-detail projections and exports must carry its `capacity_exceeded` reason, rank/front, coverage, and strategy/policy identity through to the operator. They must not infer a retrieval miss from absence in a bounded raw-hit collection when the admission manifest records a different reason.

## Risks / Trade-offs

- **[Cost and latency]** Requirement-level assessment can be more expensive than one global retrieval query → reuse projection/caches, measure per-stage cost, and gate deeper validation to uncertainty and front overflow.
- **[Large Pareto fronts]** Extreme trade-offs can leave many non-dominated jobs → use the documented deterministic tie-break and expose the front size and tie-break reason.
- **[N/A ambiguity]** Jobs with no duties or required clauses are not directly comparable on that dimension → use explicit active metrics and test every category-presence combination.
- **[Profile ambiguity]** A run may use a managed profile path different from a repository snapshot → preserve the resolved profile identity/revision in run evidence and do not present a different profile as the run input.
- **[Cross-mask order]** Correcting zero-support rows that rank ahead of positively supported rows changes capacity outcomes → verify ordering against the frozen, independently labeled pool and retain the explicit rollback strategy.
- **[Status drift]** Existing late-stage statuses use names such as `verified`, `relevant_unverified`, `unsupported`, and `contradicted` → preserve the source status and add a one-way shortlist projection instead of changing downstream meanings.
- **[Checkpoint compatibility]** Old artifacts lack the new decision envelope → retain legacy fields, version the new envelope, and make resume resolve the persisted strategy rather than the current default.
- **[Evidence false negatives]** Sparse or stale projection data can produce `E`/`U` outcomes → surface coverage-assessment confidence and evidence freshness; never rewrite `E` as confirmed absence.
- **[Experiment contamination]** Applying the old Top-50 cutoff or legacy-only eligibility before shadow comparison invalidates Recall@50 → construct one shared recall-safe pre-cutoff evaluation pool for both strategies and record legacy exclusions separately.
- **[Status escalation]** Deeper retrieval or validation can change `S/P/E/U` after an initial front is built → recompute metrics, fronts, ranks, and capacity after escalation settles and persist the final assessment fingerprint.
- **[Benchmark drift]** Mutable jobs, profile revisions, clocks, cache state, or label splits can make promotion metrics incomparable → freeze input snapshot, profile revision, requirement/policy fingerprints, `as_of` time, calibration/held-out split, and cold/warm cache condition in the evaluation artifact.

## Migration Plan

1. Add the requirement-aware contract, pure comparator, and decision envelope without changing the production default.
2. Add unit and replay fixtures for clause logic, qualifiers, support states, N/A categories, Pareto dominance, tie-breaking, capacity, and deterministic resume.
3. Run shadow mode on the shared recall-safe evaluation pool and persist disagreement, quality, latency, and cost diagnostics.
4. Enable the new strategy for controlled evaluation cohorts while retaining legacy artifact compatibility.
5. Promote `core_pareto_evidence_v1` after the documented Recall@50 and secondary gates pass, or record an explicit operator override with the blocked gates and rollback target.
6. Roll back by restoring the legacy strategy setting if the gates fail; keep new diagnostic fields for analysis.

## Resolved Evaluation Parameters

- Keep the six-row `tests/fixtures/retrieval_admission_fixture.json` for legacy compatibility smoke tests only; it is not sufficient for Recall@50. Require a separately reviewed `tests/fixtures/requirement_aware_admission_pool.json` with at least 51 jobs, relevant jobs excluded by legacy admission, competing negatives, an explicit missing-fit-context case, and independently reviewed occurrence labels covering `S`, `P`, `E`, `U`, and contradictions. Freeze calibration and held-out split IDs, relevance-grade threshold, legacy baseline, and the runtime-to-oracle occurrence correlation before tuning; the first promotion SHALL use held-out labels rather than an unlabeled comparison.
- Pre-enrichment freshness and applicant-count gates remain hard. A selected post-enrichment rule remains hard only when it records a known mismatch: location, normalized seniority, contract type, or experience level. Missing fit context and unknown field values remain diagnostic for the requirement-aware strategy.
- Promotion requires all gates on the frozen held-out pool: occurrence-level evidence correctness at least 95% using the mapping `supported -> S`, `partial/qualifier-only -> P`, `reviewed no-support -> E`, and `unresolved/assessment failure -> U`; contradiction labels must match independently reviewed contradiction labels. Unknown assessment rate is `U / T` over all active assessed occurrences, not only admitted jobs. Exact replay and input-permutation determinism must be 100%. Recall@50 is measured against reviewed relevant jobs in the full pre-capacity pool. Latency is shortlist-stage wall-clock per frozen run, reported separately for cold and warm cache conditions; estimated retrieval cost is existing provider request/token-cost units, or explicit retrieval-call and token counters when monetary pricing is unavailable. Compare each p95/cost value with the frozen legacy baseline and require no more than 2x. Persist input, clock, fingerprints, cache condition, denominators, mappings, baselines, thresholds, eligibility-policy identity, and gate results in the evaluation artifact; any failed gate blocks normal promotion, but does not prevent an explicitly recorded operator override.
