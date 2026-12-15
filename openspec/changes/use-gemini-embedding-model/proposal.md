# Proposal

## Why

Pipeline Settings currently names `text-embedding-005`, but FitCV defaults to a deterministic local backend and has no Google embedding transport. The model label therefore does not select a live semantic model, so enabled semantic alignment silently falls back to lexical matching.

## What Changes

- Add a Google Gemini embedding backend using `gemini-embedding-001` through the existing `google-genai` dependency.
- Make the configured shared evidence-retrieval model and backend determine runtime embeddings and cache identity.
- Configure Gemini embeddings as the active policy backend while preserving the existing deterministic fallback and its diagnostics.
- Require a separate `GEMINI_API_KEY` for the Gemini Developer API; document the key in the safe environment template without changing the user’s local secret.

## Capabilities

### New Capabilities

- `semantic-embedding-provider`: Generate, identify, cache, and safely fall back from semantic embeddings through the configured Gemini provider.

### Modified Capabilities

None.

## Impact

- Affects embedding generation, semantic evidence retrieval, shortlist vector-search eligibility, embedding fingerprints, runtime policy, environment documentation, and regression tests.
- Uses the already declared `google-genai` SDK. A valid `GEMINI_API_KEY` is required for live Gemini requests; without it, existing deterministic fallback behavior remains available and is reported in diagnostics.
