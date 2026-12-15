# Design

## Context

FitCV's embedding module currently selects either local deterministic vectors or Sentence Transformers. Semantic evidence retrieval and shortlist vector search accept only Sentence Transformers as a semantic backend. The canonical retrieval policy and settings schema expose `text-embedding-005`, but this identifier does not currently cause a Google API request. `google-genai` is already a declared dependency.

## Goals / Non-Goals

**Goals:** Use Gemini Developer API embeddings for shared evidence retrieval and shortlist query embeddings; expose the actual backend/model/dimension in metadata; preserve current failure fallback; invalidate incompatible cached vectors; keep credentials in environment variables.

**Non-Goals:** Add Vertex AI service-account routing, change ranking weights or evidence selection, change API-key ownership for LLM calls, or alter the user's secret `.env` file.

## Decisions

1. Use the existing `google-genai` SDK with model `gemini-embedding-001`. This model remains available in Google's current embedding documentation. Use `GEMINI_API_KEY`; do not reuse `FITCV_LLM_API_KEY`, which belongs to the OpenAI-compatible LLM route. Add only an empty key declaration to `.env.example`.
2. Add a `google_gemini` embedding backend and configure it under `evidence_retrieval.semantic_alignment.embedding_backend`. Resolve the model from the canonical `evidence_retrieval.semantic_alignment.model` value before legacy model aliases.
3. Request 768-dimensional vectors to reduce storage and transfer volume from the model's full-size output while retaining the same shared vector contract. Include backend, model, dimension, and preprocessing version in the existing embedding fingerprint so old or incompatible vectors are recomputed.
4. Route Gemini vectors through the same evidence and vector-search code as Sentence Transformers. Treat both as semantic backends. If the Google request fails, preserve the current `embedding_failure_policy`: use deterministic vectors and emit existing fallback diagnostics by default, or raise when configured to do so.
5. Cache the SDK client in process memory, keyed by the API key, so repeated embeddings reuse transport resources. Never persist or log the key. A restart picks up key changes from `.env`.

## Risks / Trade-offs

- [Missing or invalid `GEMINI_API_KEY`] → Requests use the configured deterministic fallback or raise; diagnostics identify the effective backend. Document the required key in `.env.example`.
- [Provider latency, quota, or outage] → Keep lexical retrieval available and preserve the existing failure-policy behavior.
- [Old cached vectors use another model or dimension] → Fingerprint mismatch forces recomputation before semantic comparison.
- [Candidate profile/job text leaves the local process] → The user-selected Gemini backend sends embedding input to Google's API; do not include credentials in snapshots, logs, or diagnostics.

## Migration Plan

1. Update canonical policy and settings defaults to select `google_gemini` with `gemini-embedding-001`.
2. Add the backend implementation, semantic caller support, and regression tests.
3. Add `GEMINI_API_KEY=` to `.env.example`. The user's local `.env` requires a valid key before requests use Gemini; without it the documented failure policy applies.
4. Roll back by setting the backend to `sqlite_deterministic_local`; no database migration is required because vectors are JSON and fingerprints separate contracts.
