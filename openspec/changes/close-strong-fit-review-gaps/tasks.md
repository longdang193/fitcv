# Tasks

## 1. Preserve shortlist and evidence truth

- [ ] 1.1 Keep retrieval relevance separate from candidate support in `src/fitcv/evidence.py`; ensure `relevant_unverified` remains `U` and lexical selection cannot overwrite verified, partial, qualifier-failed, or contradicted state; add cases in `tests/test_evidence.py` and `tests/test_shortlist_selection.py`.
- [ ] 1.2 Default absent review metadata to unreviewed and derive `E`, `U`, `assessment_complete`, and `retry_eligible` from explicit review provenance and resolved occurrence state; verify unreviewed no-support and matched unresolved cases in `tests/test_shortlist_selection.py`.
- [ ] 1.3 Prevent generic skill matching from crossing authoritative requirement identities or incompatible qualifiers; add academic/project versus professional occurrence cases and verify compatible exact matches in `tests/test_shortlist_selection.py`.
- [ ] 1.4 Apply positive-core-support tiering across the entire Pareto-ordered pool before capacity truncation; add a later-front support fixture and verify `N/A`, `S/P/E/U`, deterministic ordering, admission rank, and exclusion reasons in `tests/test_shortlist_selection.py`.
- [ ] 1.5 Update shortlist/evidence documentation to explain relevance versus support and reviewed `E` versus unresolved `U`; verify names and values match persisted decision records.

## 2. Keep Ranking available within the request budget

- [ ] 2.1 Add a zero-optional-evidence request attempt after preserving required job and candidate context; verify a request scores when mandatory facts fit and only optional evidence exceeds the 12,000-character budget, while mandatory overflow remains status-only, in `tests/test_ai_score.py`.
- [ ] 2.2 Order deterministic truncation to reduce redundant/low-contribution evidence before substantive JD requirements and concise project/professional context; test repeated versus complementary evidence, exact request size, and omission diagnostics in `tests/test_ai_score.py`.
- [ ] 2.3 Update ranking documentation for the zero-evidence fallback and context-preserving evidence selection; verify documented limit and diagnostic fields match serialization.

## 3. Make Stage 7 manual selection and outcomes consistent

- [ ] 3.1 Carry authoritative `final_rank` and configured cutoff as an immutable selection snapshot from API to worker; preserve `baseline_rank`, `final_rank`, and AI score without changing the saved ranking, and test differing rank values in `tests/test_fitcv_cp/test_app.py` and `tests/test_fitcv_cp/test_worker_job.py`.
- [ ] 3.2 Reuse normal Stage 7 profile revision/checksum fallback when reconstructing a manual ranking handoff; add a no-explicit-revision profile case proving worker handoff succeeds in `tests/test_fitcv_cp/test_worker_job.py`.
- [ ] 3.3 Require at least one attributable projected candidate fact before `ready_for_generation`; expose a not-ready reason for empty projection and verify academic/project evidence remains sufficient in pipeline and worker tests.
- [ ] 3.4 Carry API reservation ownership into the worker before job/handoff validation and finalize the same CV version and Stage 7 outcome on early failures; verify terminal state, diagnostics, and manual metadata in `tests/test_fitcv_cp/test_worker_job.py`.
- [ ] 3.5 On enqueue failure, replace any pending Stage 7 outcome with terminal `enqueue_failed`, mark the failed reservation non-active, and allow a new attempt with a new idempotency key; verify version, action, stage, retry, and API responses in `tests/test_fitcv_cp/test_app.py`.
- [ ] 3.6 Resolve matching idempotent replay before mutable pending-generation checks while retaining request-fingerprint conflicts; verify a lost-response retry returns the original result without reserving another CV version in `tests/test_fitcv_cp/test_app.py`.
- [ ] 3.7 Emit manual worker success events only for successful generation and emit failure/neutral terminal events for validation, generation, or persistence failures; verify event names agree with persisted terminal status in `tests/test_fitcv_cp/test_worker_job.py`.
- [ ] 3.8 Map `ranking_unavailable` and `shortlisted_not_scored` to unavailable/failed Ranking outcomes in backend and frontend projections; add API and UI regression cases in `tests/test_fitcv_cp/test_app.py` and the run-detail/pipeline outcome frontend tests.
- [ ] 3.9 Update operator/API documentation for rank snapshots, evidence readiness, enqueue retry, and truthful Ranking/worker outcomes; verify documented status labels and replay behavior against persisted records.

## 4. Verify cross-stage behavior

- [ ] 4.1 Add or update an integration case covering outside-cutoff selection through API reservation, worker execution, and terminal stage projection; verify the saved AI ranking is unchanged and lifecycle records refer to one selection and CV version.
- [ ] 4.2 Run the affected shortlist, evidence, ranking-input, API, worker, and stage-projection test suites; record any remaining failure as an implementation issue or explicit environment limitation.

## Workflow follow-up

- Treat review-reported cases as regression hypotheses until source behavior and tests reproduce them.
- Implement this change only after the planning artifacts are reviewed. Archive after implementation, focused verification, and documentation are complete.
