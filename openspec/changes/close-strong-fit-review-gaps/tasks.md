# Tasks

## 1. Preserve shortlist evidence truth and recall

- [x] 1.1 Keep retrieval relevance separate from candidate support in `src/fitcv/evidence.py` and `src/fitcv/shortlist_selection.py`; ensure `relevant_unverified` remains `U` and lexical selection cannot overwrite verified, partial, qualifier-failed, or contradicted state; test state mapping and final projection in `tests/test_evidence.py` and `tests/test_shortlist_selection.py`.
- [x] 1.2 Require explicit review provenance for `E`, classify retryable versus structural/legacy `U`, and honor only the existing bounded assessment attempt policy; test missing reviewed metadata, provider failure, unsupported assessor, exhausted attempt, and no retry loop in `tests/test_shortlist_selection.py`.
- [x] 1.3 Separate canonical concept identities from job-specific JD occurrences; preserve source clauses, AND/OR structure, qualifiers, one verdict/denominator per occurrence, and evidence provenance; test composite clauses, alternatives, multiple evidence items per clause, and academic/project partial support versus professional qualifiers in `tests/test_shortlist_selection.py`.
- [x] 1.4 Apply the global deterministic `S/P` then `U` then `E` capacity tiers only after existing Screening hard exclusions and applicable bounded attempts; test minimal `P`, mixed coverage, later-front support, U-versus-E, hard exclusion, `N/A`, 50-row capacity, permutation determinism, admission rank, and reasons in `tests/test_shortlist_selection.py`.
- [x] 1.5 Verify that a bounded assessment resolving `U` to `S/P` re-enters shortlist selection before final capacity exclusion without capacity expansion; test state transition and unchanged capacity in shortlist integration tests.
- [x] 1.6 Update shortlist/evidence documentation for relevance versus support, bounded retry classes, and `S/P/U/E` ordering; verify names and values match persisted decision records.

## 2. Preserve a usable Ranking request within budget

- [x] 2.1 Specify and implement the mandatory semantic request floor: job identity/source/JD reference and usable role requirements/qualifiers, candidate profile identity/revision, and concise available relevant candidate facts with source type and material qualifiers; preserve canonical requirement/evidence records independently for downstream CV Generation; test each contract in `tests/test_ai_score.py`.
- [x] 2.2 Reduce duplicate/low-contribution retrieved evidence and optional diagnostics before compacting the semantic floor; attempt zero retrieved evidence before bounded-input failure and verify mandatory overflow remains explicit in `tests/test_ai_score.py`.
- [x] 2.3 Test exact 25,000-character boundaries with mandatory fields competing against optional evidence, including useful project objective/method/outcome context and complementary evidence selection, in `tests/test_ai_score.py`.
- [x] 2.4 Verify the final serialized ranking prompt retains verified, partial, relevant-unverified, contradictory, and qualifier-failure semantics after compaction; prove evidence omitted from that prompt remains available from canonical records to CV Generation.
- [x] 2.5 Specify and test the new-run AI-only ranking invariant (`baseline_rank` equals `final_rank` equals canonical AI order), prove manual selection/preferences/structured-fit diagnostics cannot rerank, preserve historical persisted ranks, and update ranking documentation.

## 3. Keep CV Generation direct and manual outcomes consistent

- [x] 3.1 Use immutable authoritative `final_rank` and effective Final Top N snapshot for API and worker eligibility; test inverse rank discrepancies only for historical runs, equal new-run AI ranks, exact cutoff, missing rank, and configuration changes after enqueue in `tests/test_fitcv_cp/test_app.py` and `tests/test_fitcv_cp/test_worker_job.py`.
- [x] 3.2 Reuse normal Ranking-to-CV Generation profile revision/checksum fallback in manual handoff; add a no-explicit-revision profile case proving worker handoff succeeds in `tests/test_fitcv_cp/test_worker_job.py`.
- [x] 3.3 Admit exactly the validly AI-scored configured Final Top N automatically, in canonical AI order, into direct CV Generation without a separate CV Analysis stage or fit/readiness gate; keep eligible outside-cutoff jobs manual and handle absent attributable claim facts as a visible per-job outcome without unsupported claims or suppression of unrelated jobs.
- [x] 3.4 Carry canonical job-specific clause identities/qualifiers, evidence IDs and attributable facts, support/contradiction/unresolved assessments, score/rank and selection reason into CV Generation via existing records; prove the Researcher can use evidence omitted from the Ranking prompt without a new intermediate artifact or mandatory stage.
- [x] 3.5 Carry one durable action/CV-version identity from API reservation through queue and worker, and enforce monotonic attempt transitions; test early worker failure and delayed API writes after worker start/terminal in `tests/test_fitcv_cp/test_app.py` and `tests/test_fitcv_cp/test_worker_job.py`.
- [x] 3.6 Reconcile uncertain enqueue and lifecycle-record persistence using the same attempt identity; distinguish confirmed enqueue failure from unknown acceptance and artifact persistence failure from lifecycle persistence failure; test duplicate prevention and recovery in queue/store/API/worker tests.
- [x] 3.7 Resolve idempotent replay before mutable availability checks; permit a new idempotency key only after a confirmed terminal enqueue failure and preserve request-fingerprint conflicts; verify replay and no-duplicate behavior in `tests/test_fitcv_cp/test_app.py`.
- [x] 3.8 Map unavailable Ranking statuses and CV Generation terminal outcomes accurately in backend and frontend projections; emit worker success only after successful generation and durable terminal recording; add API, UI, and event regressions.
- [x] 3.9 Update operator/API documentation for five-stage flow, missing-rank outcomes, unresolved lifecycle reconciliation, retry eligibility, and truthful status labels; verify against persisted records.

## 4. Verify normal strong-fit advancement

- [x] 4.1 Add a deterministic normal-path integration case covering Screening eligibility, global `S/P` → `U` → `E` Shortlisting under capacity, a 25,000-character-bounded Ranking request with clause qualifiers, canonical AI-only order, exact automatic Final Top N admission, canonical evidence handoff, and direct CV Generation; verify no separate CV Analysis stage and no live provider calls.
- [x] 4.2 Keep an outside-cutoff manual-selection integration case covering immutable rank/cutoff, reservation identity, worker result, and operator projection; verify the AI order remains unchanged.
- [x] 4.3 Run the affected shortlist, evidence, ranking-input, API, worker, queue/store, frontend projection, and integration tests; record remaining failures as implementation issues or explicit environment limitations.

## 5. Bound Ranking preparation cost

- [x] 5.1 Optimize complementary evidence selection in `src/fitcv/evidence.py` to reuse normalized text/tokens and incrementally maintain selected coverage without changing deterministic selection, evidence-state meaning, or the absence of an arbitrary item-count cap; add focused regressions in `tests/test_evidence.py`.
- [x] 5.2 Resolve Ranking prompt configuration once for the finalized request and reuse identical serialized content for input fingerprinting and scoring, including budget reduction; add focused regressions in `tests/test_ai_score.py` and the narrowest applicable pipeline test.
- [x] 5.3 Add a provider-free regression for at least 30 shortlisted jobs with large candidate evidence pools that checks bounded per-job request preparation and verifies selection, prompt resolution, and serialization work do not multiply across reduction attempts; run the affected evidence, AI scoring, and pipeline tests.

## Workflow follow-up

- Treat review-reported cases as regression hypotheses until source behavior and tests reproduce them.
- The current pipeline contract has five visible stages; CV Analysis is deprecated as a separate stage. Preserve historical records only for compatibility and do not implement a separate analysis stage.
- Keep the shortlist admission rule `S/P → U → E` unchanged. The Ranking preparation fix addresses measured CPU work and repeated request/configuration construction; it does not change scoring semantics, evidence support truth, or the 25,000-character request budget.
- Implement this change only after the planning artifacts are reviewed. Archive after implementation, focused verification, and documentation are complete.

## Final review corrections

- [x] F1 Preserve occurrence-scoped evidence truth: carry only individually supporting evidence IDs for positive `S/P` coverage and keep unassessed retrieval records as `U`, never reviewed `E`; add regressions for mixed supported, unsupported, and unverified evidence records.
- [x] F2 Reject stale or incomplete occurrence coverage in both stage reuse and row construction by validating the complete, duplicate-free current occurrence ID set; retain rejected records as history and rebuild from authoritative current inputs.
- [x] F3 Wire retryable bounded reassessment into the normal production shortlist path through existing evidence retrieval; increase the retrieval request per attempt and restrict retry output to requested unresolved occurrence IDs. Preserve `U` when no supported assessor or evidence exists.
- [x] F4 Keep the accepted manual-selection Final Top N snapshot authoritative across Stage 7 validation and worker execution after runtime configuration changes.
- [x] F5 Normalize legacy `cv_analysis` metadata at resume boundaries and ensure newly emitted active stage lists contain only the five supported stages.
- [x] F6 Keep PDF proof/retry optional and independent of canonical Markdown CV validity and job progression; make retry regressions deterministic, verify PDF-only persistence/proof/retry failures leave Markdown valid and generation successful, and reserve artifact-persistence failure outcomes for required canonical Markdown.
- [x] F7 Avoid ranking preparation work and serialization for evidence that cannot fit the final 25,000-character request; preserve relevant candidate and job context before optional evidence and preserve canonical evidence for CV Generation.
- [x] F8 Run the focused regression suites and strict OpenSpec validation for these corrections; record runtime-only live-probe blockers without repeating provider-backed execution.
- [x] F9 Allow explicit manual CV recovery for suitable unscored jobs with authoritative identity and usable source context; preserve unavailable score/rank and do not fabricate Ranking or automatic-admission records. Cover API, worker, and user-visible outcomes.
- [x] F10 Bind CV workflow failure recovery to the current input fingerprint and the same Markdown/check/verdict acceptance predicate as normal graph completion; treat PDF reads as optional at pipeline and worker persistence boundaries. Cover stale-input recovery, incomplete PASS checkpoints, unreadable PDFs, Markdown persistence without PDF proof, and classify renderer-dependent tests in the render-acceptance suite.
- [x] F11 Make accepted Markdown authoritative when PDF-only manifest or persistence updates fail; persist Markdown before optional PDF attachment in pipeline and manual worker paths; recover disk Markdown only when current fingerprint and manifest checksum match, otherwise use only a valid current-fingerprint composer checkpoint. Add failure-path regressions and strict OpenSpec verification.

F8 verification note: the earlier live probe stopped before Ranking because the local SQLite database lacked the `run_jobs` table. This environment-only blocker is recorded without repeating provider-backed execution.
