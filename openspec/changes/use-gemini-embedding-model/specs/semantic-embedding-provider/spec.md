# Spec Delta

## Purpose

Defines provider-backed semantic embeddings used by shared evidence retrieval and shortlist vector search, including credential handling, fallback behavior, and cache identity.

## ADDED Requirements

### Requirement: Gemini generates configured semantic embeddings
When the Gemini embedding backend is selected, FitCV SHALL generate semantic vectors with the configured supported model and keep provider credentials in environment configuration.

#### Scenario: Gemini embedding succeeds
- **GIVEN** `GEMINI_API_KEY` is configured and the Gemini service accepts the request
- **WHEN** FitCV embeds text for evidence retrieval or shortlist search
- **THEN** it uses `gemini-embedding-001` and reports the actual provider, model, and vector dimension

### Requirement: Missing Gemini credentials preserve retrieval availability
When Gemini cannot generate an embedding, FitCV SHALL follow the configured embedding failure policy and expose the effective fallback backend in diagnostics.

#### Scenario: Gemini credentials are missing
- **GIVEN** the Gemini backend is selected and `GEMINI_API_KEY` is absent
- **WHEN** FitCV requests an embedding
- **THEN** the configured failure policy is applied and deterministic fallback remains available when fallback mode is selected

### Requirement: Embedding cache identity includes provider and model
FitCV SHALL distinguish cached vectors by effective backend, model, dimension, and embedding contract so vectors from another provider or model are not reused.

#### Scenario: The configured model changes
- **GIVEN** a cached vector was generated with a different backend, model, or dimension
- **WHEN** FitCV looks up a vector under the current embedding contract
- **THEN** it recomputes the vector instead of reusing the incompatible cached value
