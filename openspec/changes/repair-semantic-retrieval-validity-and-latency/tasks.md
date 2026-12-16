# Tasks

## 1. Preserve mandatory content in over-limit job summaries

- [x] 1.1 Render complete and required-only embedding summaries from the structured job-summary payload; add regressions for a mandatory value containing `Technology:`, an over-limit required-only summary falling back lexically, and unchanged ordinary evidence; run `pytest tests/test_embeddings.py -q`.

## 2. Make effective semantic diagnostics independent of match sampling

- [x] 2.1 Track successful semantic channel identifiers separately from the capped match details; test more than 100 matches where a contributing channel falls outside the retained sample and a separate channel is later replaced by lexical scoring; run `pytest tests/test_evidence.py -q`.

## 3. Keep hybrid vector and lexical channels independent

- [x] 3.1 Honor the vector call's lexical-fallback setting in the nonsemantic-backend path; verify hybrid retrieval runs lexical candidate generation once when vector fallback is disabled and standalone fallback remains accurately diagnosed when enabled; run `pytest tests/test_vector_search.py -q`.

## 4. Measure synchronous batching and integrate

- [x] 4.1 Compare single-input Gemini calls with synchronous batches of 8 and 16 on the fixed non-sensitive fixture; record request counts, provider latency, end-to-end active Shortlisting latency, positional association, per-vector validation, injected item rejection, and strong-fit admission in `review-output/semantic-retrieval-batching-experiment-20261216.json`. The benchmark-only replay showed a fixture speedup but collected the observed input set and did not exercise incremental batching or network partial-failure recovery; retain single-input production behavior in this change.
- [x] 4.2 Run `pytest tests/test_embeddings.py tests/test_evidence.py tests/test_vector_search.py -q`, `openspec validate repair-semantic-retrieval-validity-and-latency --strict`, and `git diff --check`; record exact results and the batch-integration limitation without turning measurements into universal performance or ranking thresholds.

## Verification evidence

- `pytest tests/test_embeddings.py tests/test_evidence.py tests/test_vector_search.py -q` — 273 passed, 2 skipped.
- `openspec validate repair-semantic-retrieval-validity-and-latency --strict` — valid.
- `git diff --check` — passed.
- Live Gemini batching and active Shortlisting measurements are recorded in `review-output/semantic-retrieval-batching-experiment-20261216.json`. No production batch path was added; the benchmark does not establish incremental grouping or network partial-failure recovery.
