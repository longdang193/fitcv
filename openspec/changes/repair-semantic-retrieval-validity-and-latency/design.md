# Design

## Context

See `proposal.md` for the review findings. Current job-summary preparation receives flattened labeled text and infers boundaries with a regular expression. Semantic execution reporting filters a 100-entry match sample, and one nonsemantic-backend branch in vector retrieval can return lexical candidates regardless of the vector call's fallback setting.

## Goals / Non-Goals

**Goals:**

- Preserve mandatory qualification values when optional job-summary details are shed.
- Keep effective channel reporting accurate while preserving the existing bounded match provenance.
- Keep vector and lexical hybrid channels independent when vector fallback is disabled.
- Measure synchronous batching on a representative workload before considering adoption.

**Non-Goals:**

- Changing semantic scoring weights, RRF behavior, Pareto admission, or factual-support rules.
- Removing the existing full-assessment barrier or adding a new scheduler, provider service, cache, or async batch workflow.
- Requiring batching or a latency threshold for successful Shortlisting.

## Decisions

### Render summary alternatives from structured fields

Build the complete and required-only summary representations from the canonical structured summary payload. Token-count the complete representation first; only use the required-only form when the complete one exceeds the model limit. If required content still exceeds the limit, leave the original job data available to lexical retrieval and factual assessment. Remove regex parsing of flattened summary text. Keep request/cache identity tied to the exact prepared representation actually embedded.

This avoids treating a label inside a mandatory qualification as a field boundary. Removing trimming entirely and always falling back lexically would also preserve correctness, but structured rendering retains the existing optional-field optimization with a narrow, deterministic implementation.

### Separate effective channel state from sampled provenance

Record successful semantic channel identifiers in a compact set bounded by the fixed retrieval channel list. Add channels to the set when a valid semantic comparison contributes; compute effective channels by excluding channels later committed to lexical fallback. Keep the existing 100-entry match detail sample for rationale and provenance display.

This makes execution-state reporting independent of which records happen to remain in the diagnostic sample and avoids increasing diagnostic storage.

### Enforce the vector-channel fallback option on every unavailable branch

When a vector request cannot produce semantic vectors, consult the existing fallback option before invoking lexical retrieval. If disabled, return the existing unavailable vector result so the hybrid caller's lexical channel runs once. If enabled for standalone vector retrieval, preserve lexical fallback and label the effective strategy accurately. Do not change fusion or rank policy.

### Evaluate batching without making it a dependency

Compare Gemini single-input calls with synchronous batches of 8 and 16 on the fixed non-sensitive fixture. Validate response cardinality, per-vector shape and norm, positional association against singleton outputs, request counts, and item-level rejection. Record end-to-end active Shortlisting latency and strong-fit admission for both singleton and benchmark-only batch replay. The batch replay may collect the fixture's observed input set to measure a bound, but it does not establish a production execution design: production must not require pre-embedding the eligible pool. These measurements show a useful speedup on this fixture, but do not cover incremental grouping or network partial-failure recovery. Keep the existing single-input production path in this change; a batch implementation requires a separate bounded design for grouping and per-item retry/fallback. Do not use Google's asynchronous batch workflow or add a scheduler.

## Risks / Trade-offs

- **A required-only summary omits optional retrieval hints** → Use it only after the complete summary exceeds the model limit; preserve the complete source data outside the embedding representation.
- **Channel state can become stale if a channel is recomputed** → Add successful state only for valid contributions and exclude any channel later marked unavailable under the existing whole-channel policy.
- **Fixture batch speedup may not transfer to production execution** → Keep benchmark-only replay measurements separate from production behavior; do not require a full-pool pre-embedding prerequisite. Any later batch path needs incremental grouping and per-item retry/fallback behavior.
- **Batch responses may not map reliably to inputs or may fail together** → Accept only responses with unambiguous ordering/cardinality, validate each vector, and retain individual calls for unresolved inputs under the existing bounded retry policy.
- **Small fixtures may overstate latency benefit** → Treat batching results as descriptive and defer adoption unless representative measurements show useful benefit.
