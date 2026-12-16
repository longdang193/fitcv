# Tasks

## 1. Characterize active behavior and dependencies

- [x] 1.1 Trace active embedding generation, cache, scoring, settings, and retrieval callers; add characterization checks for current scoring scopes and semantic-unavailable behavior.
- [x] 1.2 Measure representative requirement/evidence input lengths and confirm model-specific limits and qualifier preservation using focused fixtures.
- [x] 1.3 Audit evidence bundle, ranking input, and CV-generation reuse fingerprints; document which artifacts depend on embedding semantics and verify the dependency map with caller-level checks.

## 2. P0: Establish embedding and vector correctness

- [x] 2.1 Resolve the canonical configuration owner, deterministic legacy-alias precedence, and one-time normalization; verify UI/API/policy/runtime consumers resolve the same values without exposing a new settings surface.
- [x] 2.2 Resolve the vector-space contract and separate it from request/cache identity; include available model revision or stable local identity, task strategy, representation-affecting instructions/pooling, and verify compatible query/document roles while rejecting incompatible vectors.
- [x] 2.3 Implement model-aware input preparation that preserves qualifiers, reports bounded diagnostics, and keys caches by prepared input; reject unsafe over-limit input to lexical retrieval and verify long and boundary-length fixtures, including an unpreservable constraint outcome.
- [x] 2.4 Validate provider and persisted-cache vectors for dimension, finite values, and finite non-zero norm; verify malformed provider items are rejected, corrupted cache entries are discarded and regenerated when possible, and valid zero similarity remains distinct.
- [x] 2.5 Remove deterministic hash fallback from production semantic consumers while preserving explicit test-only uses; verify unavailable results use lexical retrieval and no hash vector reaches scoring.

## 3. P1: Establish scoring, failure, and reuse reliability

- [x] 3.1 Implement consistent scoring within competitive selection scopes when semantic comparisons fail; verify hybrid and lexical scores are not mixed in one comparison and a halfway provider failure yields request-order-independent selection.
- [x] 3.2 Classify input, cache-entry, request, provider, and backend failures; verify empty inputs and isolated item rejections do not consume backend failure budgets and systemic degradation does not disable unrelated work prematurely.
- [x] 3.3 Add explicit request timeout, retry/failure budgets, retry-delay handling, bounded batch/concurrency, and in-flight duplicate request reuse; verify provider-call counts, latency bounds, and that run cancellation stops queued and retrying calls.
- [x] 3.4 Retain requirement/comparison and evidence identity with semantic matches, including the winning identity for maximum or aggregated similarity; verify an incidental match cannot imply coverage of another requirement and no new identifier registry is introduced.
- [x] 3.5 Keep factual-support assessment authoritative; verify high-similarity unsupported evidence cannot qualify a requirement or add CV claims.
- [x] 3.6 Recompute evidence bundles with mismatched or unverifiable embedding dependencies, and validate Ranking-result reuse against effective ranking inputs; verify unrelated descriptions/enrichment remain reusable and historical CVs remain preserved.

## 4. P2: Expose the unified configuration surface

- [x] 4.1 Add server-side settings validation and runtime degradation semantics after P0/P1 safeguards are in place; verify invalid new settings are rejected while unavailable inherited or valid-but-runtime-unavailable settings degrade lexically without blocking independent processing.
- [x] 4.2 Add configured-versus-verified readiness and explicit local-only model loading; verify missing models cause no download or online request, files-present/loading-unverified is distinct, and UI wording makes clear other pipeline stages may still use remote services.
- [x] 4.3 Update the shared Evidence & Shortlisting settings UI with online/offline mode, compatible model/dimension choices, readiness state, credential-safe status, and offline scope notice; verify mode switching, persistence, keyboard access, and no secret values in frontend regression checks.

## 5. P3: Benchmark and integrate

- [x] 5.1 Add deterministic mocked-vector correctness checks and a separate compact real-model retrieval baseline; record strong-fit Recall@K, false matches, German-English/multilingual retrieval, incidental similarity, provider request counts, and execution latency.
- [x] 5.2 Run focused frontend and backend settings, provider, vector/cache, retrieval, cancellation, and derived-artifact reuse checks; verify the embedding specs against observable behavior.
- [x] 5.3 Run an offline smoke with a preinstalled model; verify actual backend/model/dimension diagnostics, lexical degradation, privacy boundaries, and absence of implicit model downloads.
- [x] 5.4 Run one online provider smoke check and verify configured backend/model/dimension diagnostics, credential-safe reporting, bounded requests, and runtime failure degradation.
- [x] 5.5 Validate the OpenSpec change strictly and inspect the implementation diff for incompatible vector comparisons, unbounded provider work, stale derived reuse, silent truncation, and credential exposure.
