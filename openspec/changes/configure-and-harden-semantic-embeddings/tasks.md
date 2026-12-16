# Tasks

Sections 1–6 record the initial implementation and prior review acceptance work. Their checked boxes do not establish that the latest source-review corrections are complete. Section 7 is required for acceptance of the revised change; the change must remain in progress until those tasks are completed and verified.

## 1. Characterize active behavior and dependencies

- [x] 1.1 Trace active embedding generation, cache, scoring, settings, and retrieval callers; add characterization checks for current scoring scopes and semantic-unavailable behavior.
- [x] 1.2 Measure representative requirement/evidence input lengths and confirm model-specific limits and qualifier preservation using focused fixtures.
- [x] 1.3 Audit evidence bundle, ranking input, and CV-generation reuse fingerprints; document which artifacts depend on embedding semantics and verify the dependency map with caller-level checks.

## 2. P0: Establish embedding and vector correctness

- [x] 2.1 Resolve the canonical configuration owner, deterministic legacy-alias precedence, and one-time normalization; verify UI/API/policy/runtime consumers resolve the same values without exposing a new settings surface.
- [x] 2.2 Resolve the initial vector-space contract and separate it from request/cache identity; include available model revision or stable local identity, task strategy, representation-affecting instructions/pooling, and characterize configured query/document compatibility. Propagating roles through every active caller remains tracked in Section 6.
- [x] 2.3 Implement initial model-aware preparation for requirement/evidence inputs, with bounded diagnostics and prepared-input identity. Representation-specific long job-summary prioritization and remote-validation cache behavior remain tracked in Section 6.
- [x] 2.4 Validate provider and persisted-cache vectors for dimension, finite values, and finite non-zero norm; verify malformed provider items are rejected, corrupted cache entries are discarded and regenerated when possible, and valid zero similarity remains distinct.
- [x] 2.5 Remove deterministic hash fallback from production semantic consumers while preserving explicit test-only uses; verify unavailable results use lexical retrieval and no hash vector reaches scoring.

## 3. P1: Establish scoring, failure, and reuse reliability

- [x] 3.1 Implement consistent scoring within competitive selection scopes when semantic comparisons fail; verify hybrid and lexical scores are not mixed in one comparison and a halfway provider failure yields request-order-independent selection.
- [x] 3.2 Add initial input, cache-entry, request, provider, and backend failure classification; verify empty inputs and isolated item rejections do not consume backend failure budgets. Cross-caller taxonomy and candidate-chunk failure behavior remain tracked in Section 6.
- [x] 3.3 Add initial caller deadlines, retry/failure budgets, retry-delay handling, bounded concurrency, and in-flight duplicate request reuse. Transport-level capacity release and run-wide failure-state integration remain tracked in Section 6.
- [x] 3.4 Retain requirement/comparison and evidence identity with semantic matches, including the winning identity for maximum or aggregated similarity; verify an incidental match cannot imply coverage of another requirement and no new identifier registry is introduced.
- [x] 3.5 Keep factual-support assessment authoritative; verify high-similarity unsupported evidence cannot qualify a requirement or add CV claims.
- [x] 3.6 Add initial evidence-bundle dependency checks and validate Ranking-result reuse against effective ranking inputs; verify unrelated descriptions/enrichment remain reusable and historical CVs remain preserved. The complete contract/provenance audit remains tracked in Section 6.

## 4. P2: Expose the unified configuration surface

- [x] 4.1 Add initial server-side settings validation and runtime degradation semantics; verify invalid new settings are rejected while unavailable inherited or valid-but-runtime-unavailable settings degrade lexically without blocking independent processing. Subsequent retrieval safeguards are tracked as Section 6 acceptance work.
- [x] 4.2 Add configured-versus-verified readiness and explicit local-only model loading; verify missing models cause no download or online request, files-present/loading-unverified is distinct, and UI wording makes clear other pipeline stages may still use remote services.
- [x] 4.3 Update the shared Evidence & Shortlisting settings UI with online/offline mode, compatible model/dimension choices, readiness state, credential-safe status, and offline scope notice; verify mode switching, persistence, keyboard access, and no secret values in frontend regression checks.

## 5. P3: Benchmark and integrate

- [x] 5.1 Add initial deterministic mocked-vector correctness checks and a compact real-model retrieval baseline; record strong-fit Recall@K, false matches, multilingual retrieval, incidental similarity, provider request counts, and execution latency. The active Shortlisting and subprocess-progress benchmark remains tracked in Section 6.
- [x] 5.2 Run focused frontend and backend settings, provider, vector/cache, retrieval, cancellation, and derived-artifact reuse checks; verify the embedding specs against observable behavior.
- [x] 5.3 Run an offline smoke with a preinstalled model; verify actual backend/model/dimension diagnostics, lexical degradation, privacy boundaries, and absence of implicit model downloads.
- [x] 5.4 Run one online provider smoke check and verify configured backend/model/dimension diagnostics, credential-safe reporting, bounded requests, and runtime failure degradation.
- [x] 5.5 Validate the OpenSpec change strictly and inspect the implementation diff for incompatible vector comparisons, unbounded provider work, stale derived reuse, silent truncation, and credential exposure.

## 6. Post-review acceptance and measured optimization

### P0: Establish request identity and observability

- [x] 6.1 Capture one immutable embedding configuration at run start; verify evidence, shortlist, and shadow consumers keep using it when saved settings change mid-run, and the next run sees the new settings. Propagate explicit query/document roles and verify asymmetric-role identity and compatible vector comparisons.
- [x] 6.2 Check valid cache entries before remote token counting. Prepare deterministically and once; include the preparation version and exact transformed input in identity. Measure whether short inputs need remote token validation, use a provider-verified local bound only if available, and do not use arbitrary character/token ratios. Verify warm hits issue no provider request on paths whose prepared identity is reproducible before lookup.
- [x] 6.3 Add throttled progress and a bounded verification benchmark for the active Shortlisting path using labeled, non-sensitive fixtures. Report provider-available and provider-unavailable cases, cold/warm latency, time to first assessment, token-count and embedding calls, cache reuse, strong-fit recall, and factual-support regressions. Keep stdout valid JSON; verify progress is observable before exit through the maintained subprocess harness by streaming or inheriting output. Treat results as evidence, not a runtime gate or universal threshold.

### P1: Isolate failures and preserve compatible reuse

- [x] 6.4 Pass one bounded operational context across jobs in a Shortlisting run; keep scores/annotations job-local, reset failure and cancellation state between runs, and permit compatible validated vectors to use existing bounded caches across runs. Verify cache eviction follows its existing bound and transient failures are never persisted as vectors.
- [x] 6.5 Apply a small stable failure taxonomy to token preparation, job embeddings, and candidate chunks. Verify explicit non-retryable credential/configuration errors stop further provider work for that run; timeouts, connection errors, rate limits, and unknown request errors use the bounded retry/failure budget; malformed item results stay item-scoped; and later independent items continue until systemic unavailability or budget exhaustion.
- [x] 6.6 Configure a finite SDK transport timeout for every supported online backend used by interactive Shortlisting; verify an expired remote call eventually releases its existing bounded-executor capacity and shared waiters stop waiting at their deadline. Keep local model cold-start timing separate. Do not rely on `Future.cancel()` to terminate a running thread or add a replacement executor/process manager.
- [x] 6.7 Separate pre-execution compatibility identity from observed retrieval provenance. Check requested policy, actual assessment inputs, and complete embedding contract without provider calls; record effective mode/degraded channels after execution. Verify unchanged successful assessments reuse without readiness probes, degraded assessments can be refreshed on a later assessment run, and candidate-query vectors invalidate on role/contract changes but not strategy-only changes. Audit CV Analysis and requirement-coverage fingerprints, recomputing only dependent outputs.
- [x] 6.8 Preserve active run configuration in both shadow-evaluation call sites and override only the compared shortlist strategy; verify parent embedding and evidence settings reach both paths.

### P2: Keep retrieval and historical data correct

- [x] 6.9 Scope full-pool lexical fallback to the optional legacy plain-vector shortlist strategy. Keep requirement-aware retrieval usable when one channel lacks vectors; verify consistent per-channel scoring for competing evidence, effective-mode provenance when channels are merged, truthful hybrid diagnostics, and unchanged factual-support authority.
- [x] 6.10 Use a common valid requirement-comparison subset across competing evidence or lexically recompute the affected channel; verify unavailable values are not converted to zero and selection remains comparable.
- [x] 6.11 Preserve verified requirement support beyond compact presentation pools and avoid repeating reassessment when candidates are unchanged; verify unresolved requirements can access additional evidence without repeating unchanged embeddings.
- [x] 6.12 Validate batch input-to-vector association. Retain results when the response is complete and ordered or identifies each input; isolate malformed results at a known position; when a cardinality mismatch makes association ambiguous, cache/score none of those vectors and retry unresolved inputs individually only within the existing budget.
- [x] 6.13 Preserve read-only compatibility for historical run snapshots with removed/obsolete embedding settings; verify inspection does not validate them against current settings, rewrite the stored snapshot, or reject it.
- [x] 6.14 Prepare long job summaries by representation role, prioritizing title, required skills, seniority, and mandatory qualifications over optional details; verify exact prepared-text identity, safe qualifier handling, lexical fallback when a material constraint cannot fit, and preservation of original text for factual assessment.

### P3: Optimize only measured bottlenecks

- [x] 6.15 Measure compatible synchronous batching; adopt it only for supported backends when representative results improve latency or request count without losing valid per-item results. Retain the single-input path and bounded scheduler. Measure incremental assessment separately; keep full-barrier execution valid and defer scheduler transitions to a separate change unless the measured benefit justifies that scope.
- [x] 6.16 Remove measured repeated SQLite schema/cleanup work from retrieval hot paths, filter compatible records in SQL where straightforward, keep inference outside database transactions, and profile query normalization, cosine, and Pareto costs. Retain SQLite/exact cosine and optimize only material hotspots without changing masks, dominance, tie-breaking, or admission order.
- [x] 6.17 Run focused regression checks for the revised acceptance criteria, online/offline checks where available, and strict OpenSpec validation; avoid universal score thresholds or one exact ranking across models.

## 7. Corrective acceptance from the 8bed2b4 source review

Tasks 7.1–7.7 were completed and verified for commit `12747afcf85221643a261c375962231f98867734`. A subsequent read-only review found additional bounded follow-ups; these are tracked separately in Section 8 and are not represented as implemented.

### P0: Isolate assessments and preserve complete support

- [x] 7.1 Separate job-local unavailable channels, effective scoring methods, diagnostics, and provenance from the shared run-level cache/failure budget. Add an order-reversal regression with one degraded job and one valid job; verify scores, evidence selection, and provenance for the valid job do not change.
- [x] 7.2 Preserve verified requirement-specific annotations from canonical evidence beyond the merged compact candidate pool. Reassess unresolved requirements only when additional or changed evidence can affect them; verify increasing presentation `top_k` alone does not repeat retrieval/scoring and that targeted expansion reuses unchanged vectors.

### P1: Correct fallback, cache, and degradation behavior

- [x] 7.3 For the optional legacy plain-vector strategy, route incomplete compatible-vector coverage to lexical ranking over the full eligible pool for production admission; retain vector matches as diagnostics. Add a regression where vector top-N is full and a missing-vector job with stronger lexical relevance remains eligible. Keep hybrid and requirement-aware policies unchanged.
- [x] 7.4 Refine failure/reuse scope: ambiguous HTTP 400 stays request-scoped unless explicit backend/configuration evidence exists; reuse exact deterministic input-limit rejections only within the run; allow compatible validated cached vectors after provider degradation; refresh prior assessments for transient degradation but reuse unchanged deterministic lexical outcomes. Cover each behavior without readiness polling or new cache layers.

### P2: Align actual embedding representations

- [x] 7.5 Apply role-specific instructions exactly once through the shared preparation path used by evidence, legacy query, and job-summary callers; ensure request identity reflects actual prepared text. Label minimum and maximum experience separately and deterministically shed optional job-summary fields before rejecting a long input when mandatory information can be retained. Preserve original data for factual assessment and lexical fallback when material constraints cannot fit.

### P3: Verify the user-visible performance claim

- [x] 7.6 Run a representative active-path Shortlisting benchmark and report end-to-end latency separately from direct embedding probes, with cold/warm conditions, provider request counts, cache reuse, time to first assessment, recall, and factual-support checks. Treat measurements as evidence, not runtime gates; leave batching deferred unless measured benefit justifies it.
- [x] 7.7 Run focused regressions for Section 7, available online/offline checks, and strict OpenSpec validation. Keep unsupported model/runtime checks explicitly reported as unavailable rather than marking them complete.

Execution note: The controlled active-path benchmark and focused tests passed; a live Gemini embedding smoke returned 768 finite dimensions. MiniLM execution remains unavailable because PyTorch is not installed. Two optional GCP integration tests were skipped because `FITCV_LLM_API_KEY` was not present in the test process.

## 8. Corrective acceptance from the 12747afc review

### P0: Preserve verified support and representation

- [x] 8.1 Share evidence-bundle conversion across first assessment and successful transient retry; add a regression proving verified responsibility support, occurrence filtering, and resulting coverage are equivalent for identical evidence.
- [x] 8.2 Preserve scored evidence when canonical and scored items share an evidence identity; add a regression verifying recovery selects with the scored channel data and does not lose its relevance rationale.
- [x] 8.3 Restrict optional-section trimming to structured job summaries; add regressions showing ordinary evidence and mandatory qualification text containing section-like labels are preserved, with lexical fallback when the unchanged required input cannot fit.

### P1: Keep fallback work and provenance consistent

- [x] 8.4 Stop new embedding requests for a channel after it is definitively committed to lexical fallback, while continuing independent channels; verify provider-call counts and final channel scores.
- [x] 8.5 Derive effective semantic diagnostics from final contributing scores; cover successful comparisons later discarded by whole-channel fallback.
- [x] 8.6 After lexical fallback determines production admission, remove production URLs from audit candidates using existing normalization and deduplication; verify collections are disjoint.
- [x] 8.7 Report requested and effective hybrid retrieval separately; verify lexical-only execution is reported when vectors contribute nothing, and lexical substitution is not reported when fallback is disabled.

### P2: Measure representative online behavior without a runtime gate

- [x] 8.8 Run a bounded active Shortlisting measurement with fixed, labeled non-sensitive inputs and Gemini when available; record cold/warm latency, request counts, strong-fit recall, and factual-support comparison. Treat results as descriptive evidence and leave batching or cross-run job caching deferred unless measurements justify them.
- [x] 8.9 Run the focused regression set and strict OpenSpec validation after the corrections; report unavailable backend checks explicitly and do not add a universal ranking or latency threshold.

Execution note for Section 8: The focused regression set passed (294 passed, 2 skipped). Live Gemini active-path results are recorded in `review-output/semantic-shortlisting-gemini-benchmark-20261216.json`: six labeled non-sensitive jobs, cold/warm latency 23,894/13,096 ms, 50/41 embedding and remote token-count requests, strong-fit recall 1.0 in both conditions, and zero factual-support regressions. These fixture measurements are descriptive and do not establish production latency. MiniLM execution remains unavailable because PyTorch is not installed; two optional GCP integration tests were skipped because `FITCV_LLM_API_KEY` was absent from the test process.
