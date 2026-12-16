# Spec Delta

## Purpose

Defines one user-facing configuration for online and offline semantic embedding models, with compatible dimensions, explicit runtime readiness, and privacy-preserving mode selection.

## ADDED Requirements

### Requirement: Online and offline models use one settings surface
The system SHALL let users select online or offline embedding mode and configure the corresponding supported model from the shared Evidence & Shortlisting settings page.

#### Scenario: User selects an online model
- **WHEN** a user selects online mode and a supported online model
- **THEN** the page shows only compatible online model and dimension choices and saves them through the canonical pipeline settings contract

#### Scenario: User selects an offline model
- **WHEN** a user selects offline mode and a supported local model
- **THEN** the same page shows the selected local model and its native dimension without requiring an API credential

### Requirement: Model and dimension combinations are validated together
The system SHALL reject unsupported embedding mode, backend, model, or output-dimension combinations before saving new settings.

#### Scenario: A compatible combination is selected
- **WHEN** the selected mode, backend, model, and dimension form a supported combination
- **THEN** the settings can be saved and the effective combination is available to future runs

#### Scenario: An incompatible combination is selected
- **WHEN** a model is paired with an unsupported backend or dimension
- **THEN** the settings API returns an actionable validation error and does not persist the incompatible combination

### Requirement: Unavailable embedding configuration does not block independent processing
The system SHALL report inherited, legacy, or runtime-unavailable embedding configuration and SHALL use lexical retrieval when possible without blocking independent job processing.

#### Scenario: An inherited configuration is no longer executable
- **WHEN** a run loads saved embedding settings that are incompatible or unavailable
- **THEN** the run reports the incompatibility and continues independent processing with lexical retrieval where possible

#### Scenario: Semantic alignment is disabled
- **WHEN** semantic alignment is disabled for a run
- **THEN** the system does not require embedding provider readiness to execute independent pipeline work

#### Scenario: Valid online settings fail at runtime
- **WHEN** saved online settings are valid but credentials, connectivity, or the provider are unavailable during a run
- **THEN** the run reports the runtime failure and continues independent processing with lexical retrieval where possible

### Requirement: Embedding configuration has one canonical owner
The system SHALL resolve UI, API, policy defaults, and runtime consumers from one canonical embedding configuration with deterministic precedence and one-time legacy-alias normalization.

#### Scenario: Canonical and legacy settings are both present
- **WHEN** saved settings contain an explicit canonical value and a legacy alias for the same embedding field
- **THEN** deterministic precedence selects the canonical value and normalizes legacy aliases only once before runtime resolution

#### Scenario: A legacy-only setting is loaded
- **WHEN** saved settings contain a legacy embedding alias but no canonical value for that field
- **THEN** the alias is normalized into the canonical configuration before downstream consumers resolve the effective settings

### Requirement: Offline mode does not contact online embedding providers
When offline mode is selected, embedding generation SHALL use only the selected local model and SHALL NOT switch to an online provider automatically.

#### Scenario: Local model is ready
- **WHEN** a run requests an embedding in offline mode and the selected local model is available
- **THEN** the embedding is generated locally without sending candidate or job text to an online embedding provider

#### Scenario: Local model is unavailable
- **WHEN** a run requests an embedding in offline mode and the selected local model cannot be loaded
- **THEN** the system reports local readiness failure and uses lexical-only degradation without contacting an online provider

### Requirement: Credential readiness does not disclose secrets
The settings page SHALL report whether required online credentials are configured without returning or rendering credential values.

#### Scenario: Online credentials are configured
- **WHEN** settings readiness is loaded for an online model
- **THEN** the page reports configured or not configured without exposing the API key

#### Scenario: Readiness has not been verified
- **WHEN** credentials are configured but provider connectivity has not been tested
- **THEN** the page reports configured status separately from unverified execution readiness

### Requirement: Offline embedding readiness is local-only
Offline embedding execution SHALL load local model files explicitly and SHALL NOT download missing model files or contact an online embedding provider automatically.

#### Scenario: Offline model files are missing
- **WHEN** offline mode is selected but local model files are unavailable
- **THEN** readiness reports the local prerequisite as missing and embedding requests degrade lexically without a download or online request

#### Scenario: Model files exist but loading readiness is unverified
- **WHEN** local model files are present but the selected model has not been loaded or otherwise verified
- **THEN** readiness reports files available separately from unverified model-loading readiness

#### Scenario: Other pipeline stages use remote services
- **WHEN** offline embedding mode is selected while another pipeline stage uses an external service
- **THEN** the system describes offline status as applying to embeddings and does not imply the entire pipeline is offline

### Requirement: Runs preserve their effective embedding configuration
Each run SHALL use one resolved embedding configuration for all semantic embedding consumers and SHALL retain that effective configuration in its run snapshot.

#### Scenario: Settings change after a run starts
- **WHEN** a user changes embedding settings while a run is in progress
- **THEN** the active run continues with its captured configuration and subsequent runs use the newly saved settings

#### Scenario: A historical run uses an obsolete model setting
- **WHEN** a user inspects a historical run whose snapshot contains a removed or obsolete embedding model
- **THEN** the original snapshot remains readable and unchanged without current-settings validation rewriting or rejecting it
