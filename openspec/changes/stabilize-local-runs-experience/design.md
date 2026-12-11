# Design

## Context

FitCV Local runs the pipeline through one in-process executor. The onboarding middleware currently permits the Runs page and list API but can redirect run-specific API reads to the onboarding page. The frontend assumes the run detail response is valid and dereferences required fields during render. A busy executor raises a known conflict, but the submission path can persist a failed run and show a generic enqueue error. See `proposal.md` for the observed symptoms and evidence limits.

## Goals / Non-Goals

**Goals:**
- Keep run management API responses consistent with API contracts and protect the UI from unusable responses.
- Preserve single-slot local execution while making rejected submissions truthful and easy to retry.
- Locate the measured run-list delay in the existing request path before changing its workload.

**Non-Goals:**
- Add parallel execution, a queue service, a new orchestration layer, or another retry framework.
- Assign a latency SLO without a representative baseline.
- Claim the intermittent browser “Failed to fetch” symptom shares the confirmed redirect or busy-executor cause.

## Decisions

1. **Keep API setup behavior separate from page navigation.** Apply onboarding redirects to browser page navigation only. Run list/detail/events/jobs endpoints must preserve their API response contracts, returning structured readiness or not-found errors where required. This avoids clients interpreting onboarding HTML as successful JSON.

   *Alternative considered:* allow all run-related requests through onboarding without validation. Rejected because existing writes still depend on local readiness; only read behavior should be decoupled from page redirects.

2. **Treat a busy rejection as submission admission, not a pipeline outcome.** Reuse the current single-slot executor and conflict status. Ensure the conflict is surfaced before creating or settling a new pipeline run as failed, and retain the existing active run unchanged. The frontend should explain when retry is appropriate and prevent repeat clicks only while its current submission request is pending.

   *Alternative considered:* queue another run locally or persist the conflict as a failed run. Rejected because the first changes execution policy and the second misrepresents a run that never started.

3. **Validate run responses at the UI boundary.** Handle transport errors, redirects/non-JSON bodies, and missing required fields as recoverable load errors. Keep the existing run identity, retry, and navigation flow; do not make incomplete server data appear successful.

   *Alternative considered:* add a second client-side run state model. Rejected because the existing API payload and page state should remain authoritative.

4. **Profile the existing list request before optimizing it.** Reproduce the multi-second local request with representative persisted data, measure frontend request timing and the existing backend/storage path, then reduce only the work demonstrated to dominate. Compare the same request after the change. Do not add a performance service, cache, or unsupported numeric SLO.

   *Alternative considered:* optimize based on the separate run-detail history work or attribute browser fetch failures to list latency. Rejected because neither establishes the observed list delay's cause.

## Risks / Trade-offs

- **Allowing reads before onboarding may expose setup-incomplete run data in the local UI.** Keep access within existing loopback/local authorization boundaries and return only the existing user's local records.
- **Busy state can change between an initial check and submission.** Keep executor submission authoritative and map its existing conflict into the structured response; do not rely on a UI-only busy check.
- **A response-shape guard can mask a backend contract regression if too permissive.** Require the fields the page needs and show a diagnostic retryable error for invalid payloads.
- **Run-list latency may vary with local data and hardware.** Record workload and request conditions with before/after measurements; do not promise a universal response time.

## Migration Plan

No persisted data migration is expected. Update middleware/API handling and submission ordering, harden the existing UI loading boundaries, then validate focused API success/failure paths and the user flow. Measure the same Runs-list request with a representative local data set before and after the targeted optimization. Rollback restores prior routing and submission behavior without changing stored run records.
