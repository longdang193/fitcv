# Tasks

## 1. Preserve shortlist evidence truth and recall

- [ ] 1.1 Keep retrieval relevance separate from candidate support in `src/fitcv/evidence.py` and `src/fitcv/shortlist_selection.py`; ensure `relevant_unverified` remains `U` and lexical selection cannot overwrite verified, partial, qualifier-failed, or contradicted state; test state mapping and final projection in `tests/test_evidence.py` and `tests/test_shortlist_selection.py`.
- [ ] 1.2 Require explicit review provenance for `E`, classify retryable versus structural/legacy `U`, and honor only the existing bounded assessment attempt policy; test missing reviewed metadata, provider failure, unsupported assessor, exhausted attempt, and no retry loop in `tests/test_shortlist_selection.py`.
- [ ] 1.3 Prevent generic skill matching from crossing authoritative requirement identities or incompatible qualifiers; add academic/project versus professional occurrence cases and verify compatible exact matches in `tests/test_shortlist_selection.py`.
- [ ] 1.4 Apply deterministic `S/P` then `U` then `E` capacity tiers only after existing Screening hard exclusions and applicable bounded attempts; test later-front support, U-versus-E, hard exclusion, `N/A`, 50-row capacity, permutation determinism, admission rank, and reasons in `tests/test_shortlist_selection.py`.
- [ ] 1.5 Verify that a bounded assessment resolving `U` to `S/P` re-enters shortlist selection before final capacity exclusion without capacity expansion; test state transition and unchanged capacity in shortlist integration tests.
- [ ] 1.6 Update shortlist/evidence documentation for relevance versus support, bounded retry classes, and `S/P/U/E` ordering; verify names and values match persisted decision records.

## 2. Preserve a usable Ranking request within budget

- [ ] 2.1 Specify and implement the mandatory semantic request floor: job identity/source/JD reference and usable role requirements/qualifiers, candidate profile identity/revision, and concise available relevant candidate facts with source type and material qualifiers; test each required component in `tests/test_ai_score.py`.
- [ ] 2.2 Reduce duplicate/low-contribution retrieved evidence and optional diagnostics before compacting the semantic floor; attempt zero retrieved evidence before bounded-input failure and verify mandatory overflow remains explicit in `tests/test_ai_score.py`.
- [ ] 2.3 Test exact 12,000-character boundaries with mandatory fields competing against optional evidence, including useful project objective/method/outcome context and complementary evidence selection, in `tests/test_ai_score.py`.
- [ ] 2.4 Verify the final serialized ranking prompt retains verified, partial, relevant-unverified, contradictory, and qualifier-failure semantics after compaction; test visibility manifest and final request together in evidence/ranking-input tests.
- [ ] 2.5 Update ranking documentation for the semantic floor, deterministic budget order, zero-evidence fallback, and final-prompt evidence-state preservation; verify documented limits and diagnostics match serialization.

## 3. Keep CV Generation direct and manual outcomes consistent

- [ ] 3.1 Use immutable authoritative `final_rank` and effective Final Top N snapshot for API and worker eligibility; test inverse rank discrepancies, exact cutoff, missing rank, and configuration changes after enqueue in `tests/test_fitcv_cp/test_app.py` and `tests/test_fitcv_cp/test_worker_job.py`.
- [ ] 3.2 Reuse normal Ranking-to-CV Generation profile revision/checksum fallback in manual handoff; add a no-explicit-revision profile case proving worker handoff succeeds in `tests/test_fitcv_cp/test_worker_job.py`.
- [ ] 3.3 Preserve direct final-ranked-job flow into CV Generation without a separate CV Analysis stage or fit/readiness gate; handle absent attributable claim facts as a visible per-job outcome without unsupported claims or suppression of unrelated jobs; verify in pipeline and worker tests.
- [ ] 3.4 Carry one durable action/CV-version identity from API reservation through queue and worker, and enforce monotonic attempt transitions; test early worker failure and delayed API writes after worker start/terminal in `tests/test_fitcv_cp/test_app.py` and `tests/test_fitcv_cp/test_worker_job.py`.
- [ ] 3.5 Reconcile uncertain enqueue and lifecycle-record persistence using the same attempt identity; distinguish confirmed enqueue failure from unknown acceptance and artifact persistence failure from lifecycle persistence failure; test duplicate prevention and recovery in queue/store/API/worker tests.
- [ ] 3.6 Resolve idempotent replay before mutable availability checks; permit a new idempotency key only after a confirmed terminal enqueue failure and preserve request-fingerprint conflicts; verify replay and no-duplicate behavior in `tests/test_fitcv_cp/test_app.py`.
- [ ] 3.7 Map unavailable Ranking statuses and CV Generation terminal outcomes accurately in backend and frontend projections; emit worker success only after successful generation and durable terminal recording; add API, UI, and event regressions.
- [ ] 3.8 Update operator/API documentation for five-stage flow, missing-rank outcomes, unresolved lifecycle reconciliation, retry eligibility, and truthful status labels; verify against persisted records.

## 4. Verify normal strong-fit advancement

- [ ] 4.1 Add a deterministic normal-path integration case covering Screening eligibility, Shortlisting under capacity, a bounded Ranking request with evidence qualifiers, configured Final Top N, and direct CV Generation; verify the job advances without a separate CV Analysis stage and without live provider calls.
- [ ] 4.2 Keep an outside-cutoff manual-selection integration case covering immutable rank/cutoff, reservation identity, worker result, and operator projection; verify the AI order remains unchanged.
- [ ] 4.3 Run the affected shortlist, evidence, ranking-input, API, worker, queue/store, frontend projection, and integration tests; record remaining failures as implementation issues or explicit environment limitations.

## Workflow follow-up

- Treat review-reported cases as regression hypotheses until source behavior and tests reproduce them.
- The current pipeline contract has five visible stages; CV Analysis is deprecated as a separate stage. Preserve historical records only for compatibility and do not implement a separate analysis stage.
- Implement this change only after the planning artifacts are reviewed. Archive after implementation, focused verification, and documentation are complete.
