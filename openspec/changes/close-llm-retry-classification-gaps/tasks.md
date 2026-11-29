# Tasks

## 1. Failure Contract

- [x] 1.1 Define shared retryability and failure-scope classifications, including transient provider overload status `529`, and verify adapter classification tests cover retryable and non-retryable statuses.
- [x] 1.2 Classify response decoding, parsing, and response-derived validation failures separately from local programming/configuration failures, and verify malformed-response recovery plus deterministic-failure no-retry tests.

## 2. Stage Isolation

- [x] 2.1 Make ranking outcomes honor typed retryability and isolate diagnostic callback failures, and verify retry eligibility for transient, non-retryable, and successful-score cases.
- [x] 2.2 Keep enrichment's outer per-item retry owner while converting item-scoped terminal failures into fallback records, and verify one failed item does not cancel successful peers or multiply retries.
- [x] 2.3 Restrict CV-generation retries to response-derived failures and preserve deterministic local failures as terminal item outcomes, and verify malformed-response retry versus rendering/configuration no-retry cases.

## 3. Diagnostics and Provider Efficiency

- [x] 3.1 Persist bounded ordered attempt summaries with failure code, stage, retryability, scope, and provider status while excluding raw prompts/responses, and verify exhausted and recovered retries retain diagnostics.
- [x] 3.2 Reuse compatibility endpoint selection within one logical operation, distinguish logical attempts from HTTP request counts, and preserve concurrent request independence; verify fallback, pacing, and timeout-concurrency tests.
- [x] 3.3 Materialize canonical native providers, models, credentials, and default task routes from the control plane when local state is empty; preserve rollback and typed `routing_invalid`/`credentials_missing` diagnostics.

## 4. Integration Verification

- [x] 4.1 Run focused runtime, ranking, enrichment, and CV-generation tests and verify no test introduces unbounded retries, global request serialization, or weakened acceptance gates.
- [x] 4.2 Run a representative mixed-outcome pipeline probe and verify valid outputs continue, item failures remain inspectable, stage status is accurate, and no fabricated score or CV is emitted.

## Workflow follow-up

- Archive the change after implementation and review requirements are satisfied.
- Verify the archived result and regenerated main specs.
