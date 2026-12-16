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

Normalize legacy aliases once from one canonical configuration owner using deterministic precedence, then resolve one run snapshot containing backend, model, provider revision or stable local model identity when available, dimension, preprocessing version, task strategy, normalization policy, representation-affecting model instructions or pooling where applicable, and contract version. Do not invent a revision for managed models whose provider exposes none. Treat the vector-space contract as the compatibility identity for comparing vectors; treat the embedding request identity as the cache identity for the exact prepared input and request role. Query and document task roles belong in request identity, while explicitly compatible asymmetric roles may share a vector-space contract.

### Model-aware input preparation

Prepare requirement-level or evidence-level text before embedding. Apply provider/model limits and preserve qualifications and experience constraints. If bounded truncation is needed, expose a diagnostic and make the cache key from the exact prepared text. Do not add a generic chunking subsystem unless measurements show requirement-level inputs are insufficient.

### Vector validation and score semantics

Validate dimensions, finite numeric values, and finite non-zero norm at provider and persisted-cache boundaries. Reject malformed results at input/batch-item scope unless evidence confirms a systemic backend issue. Represent unavailable similarity separately from valid zero. If any comparison needed for a competitive evidence pool is unavailable and would make hybrid and lexical-only scores incomparable, recompute only that pool consistently in lexical mode; retain valid semantic values for diagnostics and unaffected independent pools.

### Failure scope and bounded provider work

Classify empty/overlong input, corrupted cache entries, malformed item results, transient request errors, rate limits, credential/configuration failures, and repeated systemic failures separately. Retry transient request failures within explicit per-request timeout/retry and run/provider failure budgets; honor provider retry delays and cancellation. Cancellation prevents queued work from dispatching, cancels active calls where supported, and prevents new retries. Empty inputs and isolated item rejections do not consume backend-wide failure budgets. Reuse existing pacing/concurrency controls and deduplicate concurrent identical uncached inputs in flight. Backend-wide lexical degradation is reserved for confirmed systemic failure or exhausted bounded budgets; one bad item must not disable unrelated work.

### Reuse and provenance

Audit actual fingerprints for evidence bundles, ranking inputs, and CV-generation inputs. Recompute artifacts whose effective embedding-dependent fingerprints mismatch or cannot be verified; reuse Ranking results only when effective ranking inputs remain compatible. Preserve persisted descriptions, independent enrichment, unrelated ranking inputs, and historical CVs. Keep each semantic match associated with its requirement/comparison and evidence identifiers, including the winning requirement when a maximum or aggregate is reported. Reuse existing identifiers; do not introduce a separate entity registry. Similarity prioritizes evidence; existing factual-support assessment remains authoritative.

The initial caller audit found these current dependency paths:

| Artifact | Observed identity path | Reuse decision |
|---|---|---|
| Evidence bundle | `retrieve_evidence_bundle` returns projection fingerprint, selected evidence IDs, and semantic diagnostics, but no bundle-level semantic dependency fingerprint | Recompute or add verifiable embedding provenance before reusing a bundle whose selection depends on embeddings |
| CV analysis input | `build_cv_analysis_input_fingerprint` covers the semantic-alignment contract, evidence projection, and requirement inputs | Invalidate when its effective contract or evidence inputs change |
| Ranking result | `build_ai_score_input_fingerprint` covers the bounded ranking request, prompt, evidence inputs, route, and ranking contract, but no direct embedding contract field | Reuse only when effective ranking inputs still match; selection changes are captured through changed evidence inputs, while an embedding-only change with identical ranking inputs needs no blanket invalidation |
| CV generation input | `build_cv_generation_input_fingerprint` includes `analysis_input_fingerprint` plus writer, template, route, and validation contracts | Recompute transitively when the analysis input is incompatible; preserve historical CV output |

Legacy analysis fingerprints and manually supplied ranking handoffs without auditable embedding provenance remain compatibility boundaries; verify them conservatively in implementation before reuse.

### Configuration and readiness

Reject invalid newly saved settings. When inherited or legacy settings cannot execute, report incompatibility and use lexical retrieval where possible without blocking independent job processing. Distinguish prerequisites being configured from backend readiness being verified. Offline embedding loads local files only, does not implicitly download models, and never falls back online; this setting describes embedding execution only, not whether all pipeline AI stages are offline.

### Evaluation scope

Use deterministic mocked vectors for correctness tests and real model output for retrieval-quality evaluation. Maintain a compact real-model baseline for configurations introduced or promoted, recording retrieval quality, provider request counts, and execution latency. Evaluate alternatives when changing retrieval strategy; do not require exhaustive tests for every user-selected combination and do not reject a supported user choice solely for lower benchmark performance.

## Risks / Trade-offs

| Risk | Mitigation |
|---|---|
| Model limits can remove important qualifiers | Use requirement-level inputs, model-aware preparation, truncation diagnostics, and prepared-input cache identity |
| Lexical recomputation can discard semantic signal | Limit recomputation to the smallest competitive selection scope and retain semantic diagnostics |
| Failure classification may misidentify systemic outages | Use stable error categories, bounded budgets, and item-level rejection by default |
| Contract identity can prevent useful reuse | Separate vector-space compatibility from request identity and encode supported query/document compatibility explicitly |
| Downstream dependencies may be unclear | Audit real fingerprints; invalidate only artifacts proven to depend on changed semantics |
| Offline prerequisites may be unavailable | Show configured and verified readiness separately and degrade locally without remote fallback |

## Migration Plan

1. Trace active embedding callers, input lengths, cache fingerprints, scoring scopes, and downstream artifact dependencies; record current behavior with focused characterization checks.
2. Establish canonical configuration resolution, contract/request identities, model-aware input preparation, vector validation, and production hash-fallback removal before exposing model switching.
3. Implement comparable selection scoring, item/request/backend failure scopes, bounded cancellable provider work, provenance, and embedding-dependent reuse validation.
4. After correctness and reliability safeguards are in place, expose save-time validation, configured-versus-verified readiness, and local-only online/offline settings UI behavior.
5. Add separate deterministic correctness checks and representative real-model baselines, then run frontend/backend regressions and online/offline smoke checks.

Rollback restores the prior supported configuration while retaining vector safety, comparable degraded scoring, and independent job processing. It must not reintroduce incompatible cache reuse or online fallback from offline embedding mode.
