# Proposal

## Why

FitCV can be operationally ready while its separate onboarding completion flag remains false. The local request guard then blocks otherwise usable features even though the same readiness checks pass.

## What Changes

- Reconcile incomplete onboarding with the existing authoritative local readiness check when a gated feature is requested.
- Persist completion when readiness is satisfied; keep the existing onboarding response when required setup is still missing.

## Capabilities

### New Capabilities
- `local-onboarding`: Completion and feature access for a ready local installation.

### Modified Capabilities
- None. The repository has no synchronized base specs for this behavior.

## Impact

The existing local request guard and onboarding state helpers in `src/fitcv_cp/app.py` and `src/fitcv_cp/local_routes.py`, plus focused FastAPI regression tests. No new service, stage, or runtime dependency.
