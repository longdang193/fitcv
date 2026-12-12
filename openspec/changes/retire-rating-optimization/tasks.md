# Tasks

## 1. Confirm boundaries and compatibility

- [x] 1.1 Trace rating and Preference Optimization routes, API calls, run/bookmark projections, settings, policy resolution, persistence, and checkpoint readers; record shared versus feature-only consumers and verify each proposed deletion has no unhandled caller.
- [x] 1.2 Add or adapt deterministic regression coverage showing existing AI ranking order and candidate-declared preference context with historical feedback present and absent; verify identical recorded inputs produce the same canonical order.

## 2. Retire user-facing rating and optimization actions

- [x] 2.1 Remove application-interest controls and feedback-only payloads from run, bookmark, and other supported job views; verify run and bookmark behavior remains available without rating fields.
- [x] 2.2 Remove rating mutation/read endpoints and Preference Optimization UI, route aliases, management endpoints, and admin actions; verify retired requests cannot mutate data and ordinary routes still work.
- [x] 2.3 Stop generating rating-to-learning records for new actions/runs while leaving historical database rows intact; verify existing databases start and new runs do not append retired feedback records.
- [x] 2.4 Update current API/UI documentation and replace feature tests with retirement and unaffected-workflow regressions; verify docs and focused tests match the supported surface.

## 3. Disconnect and remove learned optimization

- [x] 3.1 Remove learned-policy resolution from new pipeline runs while preserving only necessary historical result/checkpoint decoding; verify the pipeline uses canonical AI order and old run results remain readable.
- [x] 3.2 Remove unused optimization services, configuration requirements, settings, optional dependencies, scripts, and learning-only persistence APIs after confirming no live/shared callers remain; verify strict configuration and fresh-database startup succeed.
- [x] 3.3 Update current architecture/configuration/pipeline documentation and remove or adapt learning-only tests; verify no current documentation advertises the retired feature and required compatibility tests still pass.

## 4. Verify core workflow

- [x] 4.1 Verify Screening, Shortlisting, Ranking, and CV Generation with historical ratings/policies present and absent, and verify bookmarks and operational history remain readable; record focused project-native test output and any environment limitation.
- [x] 4.2 Ignore retired preference-policy metadata when resuming lexical checkpoints while continuing to validate retrieval strategy metadata; verify both historical policy shapes pass the checkpoint regression.

## Verification evidence

- Canonical ranking and historical-field regressions: `82 passed` across ranking, contract, and ranking evaluation suites.
- Persistence, store adapters, and settings compatibility: `427 passed, 1 skipped`; config and worker result export: `245 passed`.
- Pipeline and resume behavior: `242 passed`; API retirement/bookmark regressions: `5 passed`.
- Follow-up checkpoint regression confirms both legacy preference-policy payload shapes are ignored while retrieval-strategy validation remains active: checkpoint/config/pipeline focused selection `33 passed, 219 deselected`; OpenSpec strict validation passed.
- Frontend affected views and retirement routes: `94 passed`; frontend typecheck passed.
- Full control-plane app suite: `601 passed` after updating the expected hash for the explicitly labeled historical prototype.
- OpenSpec strict validation: passed for this change.
