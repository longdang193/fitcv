# Proposal

## Why

The review of `b440e8ee0a4b5a22fb58afe484d666fdfd0e5bb6` accepts the main corrective work but identifies three remaining edge cases that can discard mandatory qualifications, misreport effective semantic use, or make hybrid retrieval execute lexical work twice. A bounded Gemini benchmark also makes a small synchronous batching experiment practical to evaluate without requiring batching or changing the normal Shortlisting flow.

## What Changes

- Prepare over-limit job summaries from their structured payload so optional fields can be removed without reparsing flattened qualification text; retain lexical fallback when required content cannot fit.
- Derive effective semantic-channel diagnostics from compact execution state rather than the capped sample of match details.
- Honor the vector channel's lexical-fallback setting for nonsemantic backends so hybrid retrieval performs lexical retrieval once and reports actual channel contributions.
- Compare Gemini single-input calls with bounded synchronous batches on the fixed non-sensitive Shortlisting fixture; keep the experiment separate from production behavior and defer integration unless batching can be incremental, bounded, and recoverable without pre-embedding the eligible pool.

## Capabilities

### New Capabilities
- `semantic-retrieval-integrity`: Preserves qualification content during long-summary preparation and reports the channels that actually contribute to retrieval.

### Modified Capabilities

## Impact

Affected areas are embedding input preparation, semantic retrieval diagnostics, optional hybrid vector retrieval, focused regression tests, and the maintained Shortlisting benchmark. No API, persistence schema, provider infrastructure, asynchronous batch workflow, or scheduler change is proposed. The existing full-assessment barrier and single-input provider path remain valid.
