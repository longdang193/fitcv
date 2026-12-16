# Design

## Context

See proposal.md for motivation and specs for observable contracts. The current policy selects `google_gemini` with `gemini-embedding-001`; runtime selection is spread across nested semantic settings and legacy aliases. Evidence retrieval is shared by requirement-aware Shortlisting and CV Generation. Existing cache fingerprints and downstream reuse need to be traced before deciding which artifacts depend on embedding semantics. Provider task roles may differ for query and document inputs even when the resulting vectors are intentionally compatible for retrieval.

## Goals / Non-Goals

**Goals:**

- Resolve one effective, versioned embedding contract and prepare input under model-specific limits.
- Preserve comparable scoring in the smallest competitive selection scope affected by semantic unavailability.
- Isolate malformed item results from backend-wide degradation and bound operational impact.
- Verify reuse of downstream artifacts only where effective embedding-dependent inputs are unchanged.
- Keep semantic retrieval separate from factual qualification.

**Non-Goals:**

- Add an embedding service, vector database, automatic provider router, distributed cache, calibration service, or universal chunking framework.
- Change holistic Ranking scores or treat similarity as qualification proof.
- Automatically switch between online and offline providers.
- Invalidate all downstream artifacts or restart the whole pipeline on a model change.
- Remove CV Analysis execution; that work has its own change and acceptance criteria.

## Decisions

### Canonical embedding contract and two identities

Normalize legacy aliases once from one canonical configuration owner using deterministic precedence, then resolve one immutable run snapshot containing backend, model, provider revision or stable local model identity when available, dimension, preprocessing version, task strategy, normalization policy, representation-affecting model instructions or pooling where applicable, and contract version. A settings edit during a run affects the next run, not consumers already using that snapshot. Do not invent a revision for managed models whose provider exposes none. Treat the vector-space contract as the compatibility identity for comparing vectors; treat the embedding request identity as the cache identity for the exact prepared input and request role. Query and document task roles belong in request identity, while explicitly compatible asymmetric roles may share a vector-space contract.

For unchanged text that needs only deterministic whitespace normalization, compute the request identity before provider token counting so a valid cache hit makes no provider request. For deterministic content transformations, prepare locally before cache lookup and include the exact prepared text plus preparation version in identity. On a miss, perform any required exact provider token validation once and pass the already-prepared input to generation. Do not use a character-to-token estimate as a correctness guarantee. If a future provider-side preparation transforms content in a way that cannot be reproduced before lookup, do not claim cache-first behavior for that path; add a source-to-prepared identity mapping only if measurements show repeated long-input preparation is material. Keep retrieval-strategy identity separate so changing vector-only versus hybrid consumption does not invalidate an otherwise identical query vector.

### Model-aware input preparation

Prepare requirement-level or evidence-level text before embedding. For a long job summary, prioritize its title, required skills, seniority, and mandatory qualifications before optional details; do not rely on sorted-field order as a relevance signal. Apply provider/model limits and preserve qualifications and experience constraints. If bounded truncation is needed, expose a diagnostic and make the cache key from the exact prepared text. If a material qualifier cannot be preserved, leave semantic comparison unavailable and use lexical retrieval for that comparison. Preserve the original text for factual-support assessment. Do not add a generic chunking subsystem unless measurements show requirement-level inputs are insufficient.

### Vector validation and score semantics

Validate dimensions, finite numeric values, and finite non-zero norm at provider and persisted-cache boundaries. Reject malformed results at input/batch-item scope unless evidence confirms a systemic backend issue. Represent unavailable similarity separately from valid zero. If any comparison needed for a competitive evidence pool is unavailable and would make hybrid and lexical-only scores incomparable, recompute only that pool consistently in lexical mode; retain valid semantic values for diagnostics and unaffected independent pools.

### Failure scope and bounded provider work

Use a small stable failure taxonomy. Empty or overlong inputs and malformed vectors at an unambiguous item position are item-scoped. Explicit non-retryable credential/configuration errors establish provider unavailability for the current run. Timeouts, connection errors, rate limits, and other ambiguous request failures are transient; honor retry-after where supplied and degrade only when the existing bounded request/run budget is exhausted. Unknown exceptions are request failures until the bounded budget is exhausted, not systemic on first occurrence. Apply this policy to remote token-count preparation, job embeddings, and candidate-chunk embeddings; a provider timeout during preparation is not invalid input. One failed item/request must not suppress later independent items unless provider unavailability is established or the shared budget is exhausted. Cancellation prevents queued work from dispatching, cancels active calls where supported, and prevents new retries. Empty inputs and isolated item rejections do not consume backend-wide failure budgets. Reuse existing pacing/concurrency controls and deduplicate concurrent identical uncached inputs in flight.

Use one shortlisting-run context to carry the provider availability/failure budget, cancellation signal, immutable configuration snapshot, and request counters across the jobs assessed by that run. Pass it into each evidence retrieval call. Keep scores, annotations, and selected evidence local to each job. Reset operational state between runs. Compatible validated immutable vectors may remain reusable through the existing bounded caches, including across runs; never persist transient provider failures as permanent vector results. Do not add another cache layer, a process-wide failure breaker, or external cache service.

Treat unavailable channels, effective channel weights/methods, rejection diagnostics, and match provenance as assessment-local values even when vector cache and systemic provider budget are shared. A regression must compare two independent jobs in both processing orders. A provider failure prevents new uncached provider work but does not invalidate compatible vectors already present in the bounded cache; scoring still follows the common-comparison policy when cached coverage is incomplete. Deterministic input rejections may be memoized only within the existing run context and exact request identity, while timeouts and other transient outcomes remain uncached.

### Shortlist fallback, hybrid semantics, and shadow isolation

For the optional legacy plain-vector shortlist strategy, incomplete compatible-vector coverage makes the vector and lexical candidate pools incomparable. In that strategy, rank the full eligible job pool lexically for production and retain successful vector rows only as diagnostics; do not use lexical rows solely to fill vacancies after a full vector top-N. This fallback does not impose complete-vector coverage as a pipeline-wide invariant: requirement-aware retrieval keeps valid evidence in unaffected channels and applies a consistent policy to all competing items within each affected channel. Different channels may use different effective policies; record the effective policy by channel when results are merged, and do not compare scores as though their semantics were identical. Factual requirement coverage remains authoritative. For hybrid retrieval, a vector-channel call made with lexical substitution disabled returns vectors or an unavailable channel; the outer fusion step runs lexical retrieval once and reports effective channels and fallback reason accurately. Do not combine raw cosine and lexical scores or count lexical rows as vector results.

Optional shadow evaluation is a comparison of shortlist strategies under the same run inputs. Forward the complete active run configuration and override only the strategy under test, so model, evidence, and semantic settings remain constant between the two paths.

### Backend-specific hot-path work

Remove repeated preparation and provider token-count calls from valid cache hits, and keep SQLite transactions out of model inference. Move schema readiness and duplicate cleanup out of per-query work where lifecycle boundaries allow, filter for the active embedding contract in SQL when straightforward, and normalize a query once per retrieval. Keep SQLite and exact cosine retrieval; profile before adding matrix/vectorization work or new indexes.

Batching is an optimization, not a new operational requirement. Prefer local model batching when the available workload benefits. For online providers, use synchronous multi-input requests only when supported and when the representative Shortlisting measurements show a useful latency or request-count improvement without losing valid per-item results. Keep the existing single-request path, failure policy, and bounded scheduler; do not add unrestricted concurrency, a general worker pool, or fixed batch-size settings.

### Reuse and provenance

Audit actual fingerprints for evidence bundles, requirement assessments, CV Analysis inputs, ranking inputs, and CV-generation inputs. Separate pre-execution compatibility identity from observed execution provenance: compatibility uses requested retrieval policy, exact assessment inputs, and embedding contract, and must be checkable without contacting a provider. Provenance records effective retrieval mode and degraded channels after execution. Reuse an unchanged successful assessment without a provider readiness probe; an explicitly configured lexical assessment remains reusable under compatible inputs; a transiently degraded result is eligible for targeted refresh when assessment is next run, without forcing a provider call solely to check reuse. Recompute artifacts whose actual embedding-dependent inputs mismatch or cannot be verified; reuse Ranking only when effective ranking inputs remain compatible. Preserve persisted descriptions, independent enrichment, unrelated ranking inputs, and historical CVs. Keep each semantic match associated with its requirement/comparison and evidence identifiers, including the winning requirement when a maximum or aggregate is reported. Reuse existing identifiers; do not introduce a separate entity registry. Similarity prioritizes evidence; existing factual-support assessment remains authoritative.

Refresh eligibility distinguishes transient provider degradation from unchanged deterministic lexical outcomes such as an empty optional channel or repeatable input-limit rejection. Do not add expiry timers or provider-readiness polling. For evidence coverage, preserve verified requirement annotations from canonical evidence independent of the compact merged retrieval/presentation pool, and expand retrieval only for unresolved requirements when additional evidence can change assessment. A retry that only changes presentation `top_k` reuses the assessment.

For the optional legacy plain-vector shortlist, any missing or incompatible eligible vector invokes lexical ranking over the full eligible pool for production admission; vector rows remain diagnostic evidence. This behavior is local to that legacy strategy and does not change hybrid fusion or requirement-aware channel handling.

Apply query/document role instructions in one shared existing preparation path, exactly once, and use the exact prepared text in request identity. For job summaries, represent minimum and maximum experience separately and remove optional summary sections deterministically when that preserves mandatory constraints within the model input budget. If material information cannot be preserved, retain the established lexical fallback and original factual source.

The initial caller audit found these current dependency paths:

| Artifact | Observed identity path | Reuse decision |
|---|---|---|
| Evidence bundle | `retrieve_evidence_bundle` returns projection fingerprint, selected evidence IDs, and semantic diagnostics, but no bundle-level semantic dependency fingerprint | Recompute or add verifiable embedding provenance before reusing a bundle whose selection depends on embeddings |
| CV analysis input | `build_cv_analysis_input_fingerprint` includes semantic-policy snapshots, evidence projection, requirement inputs, and `build_cv_analysis_contract_fingerprint`; that contract includes semantic-alignment settings but not the complete embedding backend/model-revision/dimension/task/instruction identity | Treat this as a partial semantic dependency fingerprint. Audit which CV Analysis outputs actually depend on embeddings and include the canonical embedding-contract identity only for those dependencies; do not claim the existing fingerprint already provides it |
| Ranking result | `build_ai_score_input_fingerprint` covers the bounded ranking request, prompt, evidence inputs, route, and ranking contract, but no direct embedding contract field | Reuse only when effective ranking inputs still match; selection changes are captured through changed evidence inputs, while an embedding-only change with identical ranking inputs needs no blanket invalidation |
| CV generation input | `build_cv_generation_input_fingerprint` includes `analysis_input_fingerprint` plus writer, template, route, and validation contracts | Recompute transitively when the analysis input is incompatible; preserve historical CV output |

Legacy analysis fingerprints and manually supplied ranking handoffs without auditable embedding provenance remain compatibility boundaries; verify them conservatively in implementation before reuse.

Requirement-coverage compatibility fingerprints must include requested retrieval policy and the canonical embedding-contract fingerprint, not only semantic-alignment weights and model label. Record actual effective retrieval/degradation mode as result provenance rather than requiring provider access during the reuse check. Audit CV Analysis input and contract fingerprints against their actual embedding dependencies as well; the current semantic-alignment projection is not a substitute for the full backend/model/revision/dimension/role contract. Recompute only assessments and outputs whose actual embedding dependencies changed or whose provenance is incompatible; preserve independent descriptions, enrichment, ranking inputs, and historical outputs.

Do not make assessment compatibility depend on whether a provider happens to be available during the reuse check. A compatible successful assessment remains reusable without a probe; a stored degraded outcome may be refreshed during a later assessment run, but retrieval availability is observed then and is not required merely to decide whether prior inputs match.

Candidate-query vector identity follows the embedding request and vector-space contract, including role and representation-affecting instructions. Keep the consuming retrieval strategy in separate retrieval provenance so switching vector-only versus hybrid consumption alone does not invalidate the same query vector; changing role or embedding contract still does.

### Synchronous batching and bounded waiting

After cache-first deduplication, a bounded batch may be used for uncached inputs only when they share backend, model, dimension, and task role, the backend exposes a synchronous multi-input operation, and representative measurements justify it. Validate response cardinality and each vector separately. Preserve input association only when response order or explicit identities make it unambiguous. If a cardinality mismatch makes association uncertain, do not cache or score any ambiguous vector; retry unresolved inputs individually within the existing budget. Keep single-input execution for unsupported or unmeasured online paths and retain the existing bounded executor. Choose any batch size from the local Shortlisting workload; do not expose tuning controls or impose one magic batch size. Do not use an asynchronous provider Batch API for interactive runs.

Bound caller waits and retries for token counting, generation, and shared in-flight work. Every supported interactive online backend must configure its SDK transport timeout so an expired remote call eventually returns and releases its existing bounded-executor capacity; verify that behavior with a controlled delayed transport. A caller deadline by itself does not terminate an already-running thread. Do not advertise a timeout-less online adapter as ready for interactive semantic retrieval; use lexical retrieval with a clear reason if the active transport cannot enforce a finite timeout. Expose local model cold-start/readiness duration separately from provider request and inference timing. Do not add thread killing, a replacement executor, or subprocess supervision for ordinary provider calls.

### Requirement coverage and reassessment

Keep verified, provenance-bearing requirement support available independently of the small ranked evidence pool used for presentation. Reuse the canonical annotations already computed over profile evidence; do not promote similarity alone to verified support. A retry should target unresolved requirement identities and expand or change assessment candidates before repeating retrieval. Increasing presentation `top_k` without changing the assessment pool is not new work and should reuse prior results. Incremental assessment of bounded groups is an optional future latency optimization; the existing full-barrier execution remains valid for this change. If measurements show material benefit, propose scheduler transitions in a separate change.

If one requirement comparison is unavailable, preserve valid comparisons only when all competing evidence uses the same valid comparison subset. Otherwise recompute the affected channel lexically. Never impute unavailable comparisons as zero or compare candidates using different query subsets.

### Configuration and readiness

Reject invalid newly saved settings. When inherited or legacy settings cannot execute, report incompatibility and use lexical retrieval where possible without blocking independent job processing. Distinguish prerequisites being configured from backend readiness being verified. Offline embedding loads local files only, does not implicitly download models, and never falls back online; this setting describes embedding execution only, not whether all pipeline AI stages are offline.

### Evaluation scope

Use deterministic mocked vectors for correctness tests and real model output for retrieval-quality evaluation. Keep the existing synthetic benchmark labeled as a model-level smoke test. Add one bounded verification benchmark around the active Shortlisting retrieval and assessment path using labeled, non-sensitive fixtures; report cold/warm wall time, time to first assessment, token-count and embedding calls separately, cache reuse, strong-fit recall, and factual-support regressions. Include provider-unavailable behavior in this bounded evaluation. Treat benchmark output as evidence for this change and future optimization decisions, not as a runtime gate or a universal score threshold. The exact stopped live-probe harness was not located, so this targets the maintained benchmark and makes no claim about a particular subprocess as the source of buffering. Emit throttled phase/job progress through the existing reporter or flushed standard error while preserving JSON on standard output. When the maintained benchmark is launched by a subprocess harness, stream or inherit its output and verify a progress line is observable before process exit; do not capture all child output until completion or add a monitoring service. Report model-load cold start separately from subsequent inference. Evaluate alternatives when changing retrieval strategy; do not require exhaustive tests for every user-selected combination or one exact ranking for every model, and do not reject a supported user choice solely for lower benchmark performance.

Profile database work, local cosine, and Pareto selection after redundant provider work is removed. Optimize SQL retrieval or feature extraction/vectorize scoring only if the representative workload shows material cost; keep SQLite and exact cosine as the baseline, and preserve masks, dominance semantics, stable tie-breaking, and admission order. Do not add FAISS, HNSW, or another vector store for the expected personal-use workload without measured evidence that the existing path is insufficient. Report direct embedding probes separately from active-path Shortlisting latency; a probe over job embeddings alone does not establish an end-to-end Shortlisting speedup. Batching remains deferred unless representative measurements demonstrate practical benefit.

## Risks / Trade-offs

| Risk | Mitigation |
|---|---|
| Model limits can remove important qualifiers | Use requirement-level inputs, model-aware preparation, truncation diagnostics, and prepared-input cache identity |
| Lexical recomputation can discard semantic signal | Limit recomputation to the smallest competitive selection scope and retain semantic diagnostics |
| Failure classification may misidentify systemic outages | Use stable error categories, bounded budgets, and item-level rejection by default |
| Contract identity can prevent useful reuse | Separate vector-space compatibility from request identity and encode supported query/document compatibility explicitly |
| Downstream dependencies may be unclear | Audit real fingerprints; invalidate only artifacts proven to depend on changed semantics |
| Offline prerequisites may be unavailable | Show configured and verified readiness separately and degrade locally without remote fallback |
| Full-pool lexical degradation costs more than a complete vector pass | Restrict it to incomplete vector coverage, execute it once, and report the effective strategy |
| Local batching increases peak memory or obscures item failures | Bound batch size, validate each returned row, and retain per-item diagnostics and cancellation |
| Existing vector caches retain too much text/vector data | Keep their existing bounds and eviction behavior; reset operational failure and cancellation state at run end without adding a cache layer |
| Batching enlarges the failure scope | Group only compatible requests, keep per-row validation, and apply the existing bounded failure policy to a failed request |
| A benchmark fixture overstates general retrieval quality | Label its scope, preserve synthetic smoke results separately, and avoid universal rank thresholds |

## Migration Plan

1. Establish flushed progress and a bounded active-path baseline, including time-to-first-assessment, cold/warm timing, provider calls, and cache reuse.
2. Correct request identity, candidate-query invalidation, cache-first preparation, and query/document roles; then add the bounded Shortlisting-run operational context while reusing existing compatible vector caches.
3. Apply failure classification and budgets across token preparation, job embeddings, and candidate chunks; make incomplete-vector and hybrid degradation consistent.
4. Audit coverage and CV Analysis fingerprints against the complete contract and effective retrieval mode, without invalidating artifacts independent of embeddings.
5. Improve representation-specific long-summary preparation and preserve verified requirement support outside presentation limits; avoid repeating reassessment unless candidates can expand.
6. Measure local and online synchronous batching. Keep full-barrier assessment valid; if incremental grouping shows material benefit, scope scheduler transitions separately rather than making them a prerequisite here.
7. Keep SQLite transactions short and remove repeated schema/cleanup work from retrieval hot paths; profile CPU/Pareto work before optimizing.
8. Apply supported transport timeouts, verify per-vector validation and cancellation, then run focused backend regressions, online/offline checks where available, and strict OpenSpec verification. Do not impose model-independent exact ranking thresholds.

Rollback restores the prior supported configuration while retaining vector safety, comparable degraded scoring, and independent job processing. It must not reintroduce incompatible cache reuse or online fallback from offline embedding mode.

## Follow-up decisions for the 12747afc review

- Share one evidence-bundle-to-assessment conversion between first-pass and transient retry paths so verified responsibility support and occurrence filtering remain equivalent. Do not duplicate responsibility-row construction in the retry callback.
- Limit optional-section trimming to the structured job-summary builder, where mandatory and optional fields are already distinct. Ordinary requirements and candidate evidence keep their original text and use the existing bounded lexical fallback when they cannot fit.
- In verified-support recovery, construct the candidate map once with canonical evidence first and scored merged-pool evidence second, so the scored representation wins on duplicate identity and retains its channel scores and rationales.
- Once a job-local channel has definitively switched to lexical fallback under the existing whole-channel policy, do not initiate further provider requests for that channel. Continue independent channels and derive effective-method diagnostics from the channels that produced final scores, not attempted matches.
- After production admission is final, remove its normalized URLs from audit candidates. For hybrid retrieval, report requested policy separately from effective contributing channels; do not report lexical substitution when disabled or hybrid execution when only lexical results contributed.
- Validate with targeted regressions. Treat representative Gemini Shortlisting measurements as descriptive evidence; do not add latency thresholds, new cache layers, batch-only execution, or a pipeline readiness gate.
