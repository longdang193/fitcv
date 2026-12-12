# Proposal

## Why

Reviewing derived claims becomes laggy on profiles with many skills and evidence records. The captured read-only reviews identify a repeated claim-by-evidence UI render as the main source-level scaling concern, while they do not establish the runtime cause of the browser’s “Failed to fetch” message.

## What Changes

- Keep the full evidence catalogue available for traceable claim review without rendering a duplicate catalogue for every claim.
- Limit edits and evidence selection work to the claim or picker being changed, while preserving existing claim fields, source references, and save semantics.
- Present transport failures as a distinct, retryable connectivity failure without inventing an HTTP status or asserting an unobserved backend cause.
- Keep full-resource transfer or persistence optimization contingent on measurements; do not add a new service, telemetry system, retry framework, or workflow stage.
- Treat the exact runtime cause of “Failed to fetch” as unresolved until a failing browser request can be correlated with existing application logs.

## Capabilities

### New Capabilities

- `candidate-profile-derived-review`: Responsive, source-traceable review and editing of derived claims, with truthful handling of failed review requests.

### Modified Capabilities

None. `openspec/specs/` contains no existing capability specs.

## Impact

Likely areas are `frontend/src/features/candidate-profile/components/DerivedReviewStep.tsx`, its candidate-profile API module, the shared frontend API client, and focused frontend tests. The baseline and derived review endpoints and persisted evidence-reference contract should remain compatible. Backend payload or SQLite changes are not assumed necessary; consider them only if request-size or latency measurements show they contribute materially. Source material is the captured read-only review of commit `b2d476476edda3277426fbf78585356f1429ee15`; model output is diagnostic input, not verified incident attribution.
