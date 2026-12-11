# Tasks

## 1. Run API behavior

- [ ] 1.1 Separate API responses from onboarding page redirects for run list/detail/events/jobs reads; verify API tests cover incomplete onboarding, existing runs, missing runs, and structured errors.
- [ ] 1.2 Prevent run-detail rendering from assuming a valid payload; verify frontend tests cover network failure, redirect/non-JSON response, missing required fields, retry recovery, and settled loading state.

## 2. Local run submission

- [ ] 2.1 Ensure a busy-executor rejection cannot create or settle a pipeline run as failed; verify backend tests assert the conflict response and unchanged active-run/persisted-run state.
- [ ] 2.2 Show clear single-slot behavior and submission progress in New Run; verify UI tests cover launch guidance, pending-submit duplicate prevention, busy response, and retry after completion.

## 3. Runs-list responsiveness

- [ ] 3.1 Measure the existing paginated Runs-list request using representative local run data and identify its dominant latency component; record workload, request timing, and evidence without assigning an unsupported SLO.
- [ ] 3.2 Optimize only the measured dominant work in the existing request path; verify with focused API/storage tests and compare the same local request before and after.
- [ ] 3.3 Ensure initial Runs-list failures settle loading and expose retry; verify frontend tests cover failed initial load and successful retry.

## 4. Workflow verification

- [ ] 4.1 Exercise New Run through an accepted run and its detail page in FitCV Local; verify selected profile/input context, visible progress, and persisted run state.
- [ ] 4.2 Reproduce onboarding-incomplete reads, busy-executor rejection, and unavailable run-list transport in the local application; verify each user-visible outcome matches the spec and record any unresolved transport cause without attribution.
