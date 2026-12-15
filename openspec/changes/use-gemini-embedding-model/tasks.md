# Tasks

## 1. Add the Gemini embedding backend

- [x] 1.1 Add regression tests for Gemini model selection, 768-dimensional API response handling, credential absence, and configured fallback/raise behavior.
- [x] 1.2 Implement the Gemini client using `google-genai` and `GEMINI_API_KEY`, with process-level client reuse and secret-safe diagnostics.
- [x] 1.3 Include backend, model, and dimension in the existing contract fingerprint and keep deterministic and Sentence Transformers behavior intact.

## 2. Route semantic callers and defaults

- [x] 2.1 Update evidence retrieval and shortlist vector search to accept the Gemini backend as semantic, including cache identity and actual-backend diagnostics.
- [x] 2.2 Change canonical policy and read-only settings metadata to `google_gemini` and `gemini-embedding-001`; add the key name to `.env.example` only.
- [x] 2.3 Preserve fallback behavior and verify old-model or old-backend cached vectors are not reused under the Gemini contract.

## 3. Verify and document

- [x] 3.1 Run focused embedding, evidence, and vector-search tests plus relevant settings/config tests.
- [x] 3.2 Validate this change with strict OpenSpec validation and run source diff checks.
