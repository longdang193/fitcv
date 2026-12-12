# Tasks

## 1. Bound derived-claim evidence rendering

- [x] 1.1 Replace the repeated full evidence selector with an on-demand picker for the claim being edited; verify with a large synthetic review fixture that selected refs remain visible and the rendered evidence choices are not duplicated for every claim. The 1,000-claim / 5,000-evidence fixture checks zero closed-picker choices and one full evidence catalogue when a picker is open; selected references remain listed inline.
- [x] 1.2 Localize claim edits so typing or toggling a reference does not deep-clone and rebuild unrelated review state; add focused tests for name edits, add/remove evidence refs, pending-operation normalization, save, and preservation of unrelated claims. Immutable updates retain unrelated section/claim identities and normalized name/evidence replacement operations preserve their values; the existing candidate-profile API test confirms the normalized operations are sent through the established PATCH contract.

## 2. Preserve truthful request failure handling

- [x] 2.1 Distinguish pre-response transport rejection from an HTTP error using existing client behavior; verify both show the existing retry action, transport errors do not claim a status/cause, and HTTP errors retain their available safe status/message. Focused tests cover a rejected fetch and a structured HTTP 503; existing load and draft-save retry controls remain in place.
- [x] 2.2 If the live “Failed to fetch” issue is reproducible, capture its browser Network outcome and matching application log using existing tools; otherwise record that the specific runtime cause remains unverified and make no speculative server, proxy, timeout, or payload-size change. The supplied report was not available with a correlated browser Network trace and app log in this run; the constructed fetch-rejection test does not identify the live cause, which remains unverified.

## 3. Verify the review workflow and scaling

- [x] 3.1 Run focused frontend tests and type checking; verify keyboard-accessible opening/closing and selection in the evidence picker, persisted reference identifiers, and recovery after a failed request. The picker uses native buttons and checkboxes, exposes `aria-expanded`/`aria-controls`, retains evidence IDs in normalized save operations, and distinguishes transport from HTTP failures.
- [x] 3.2 Use a controlled synthetic profile with independently varied claim, evidence, and reference counts to compare initial render and a single-claim edit; verify the UI no longer mounts a full evidence catalogue per claim, and record GET/PATCH size or latency only if measured as a remaining material bottleneck. A 1,000-claim / 5,000-evidence fixture verifies no closed picker exposes catalog choices, one open picker exposes 5,000 choices, and a single-claim edit preserves unrelated identities. No GET/PATCH bottleneck was measured after removing repeated evidence rendering, so no request-size or latency change was made.

## Verification Evidence

- Frontend: `npm --prefix frontend run test -- --run src/features/candidate-profile` — 2 files, 9 tests passed; `npm --prefix frontend run typecheck` — passed.
- Existing save contract: `npm --prefix frontend run test -- --run src/test/candidate-profile.test.ts` — includes the `patchDerivedReview` PATCH payload and idempotency-key assertion.
- Backend boundary: the onboarding guard regression plus existing pre-onboarding run-read tests — 3 passed.
- OpenSpec: strict validation passed for this change and `stabilize-local-runs-experience`; `git diff --check` passed.
- Runtime limitation: the reported browser fetch failure was not available with matching Network and application-log evidence. Its cause remains unknown; no speculative transport or server change was made.
