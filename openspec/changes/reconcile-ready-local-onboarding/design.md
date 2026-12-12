# Design

## Context

The local request guard currently gates selected APIs only on a persisted onboarding boolean. Local readiness is already checked separately before run submissions and by the onboarding page and completion action.

## Goals / Non-Goals

**Goals:** Reuse the existing readiness checks to repair a stale incomplete marker on the first otherwise-gated request, then avoid repeated checks by persisting completion.

**Non-Goals:** Change which APIs are available before setup is ready, alter host/origin/CSRF checks, or add runtime services and caching.

## Decisions

- Reconcile in the existing local request guard only when a request would otherwise be blocked. This avoids evaluating readiness on every local request.
- Persist the existing `complete` and `current_step` fields after readiness succeeds. Keep the current structured JSON error or browser redirect when readiness fails.
- Preserve the explicit onboarding completion route; it remains the user-facing setup flow and continues to reject incomplete readiness.

## Risks / Trade-offs

- [Readiness checks can fail] → Treat an unavailable or false readiness result as not ready and retain the current gate.
- [Concurrent first requests may both check readiness] → Both can safely write the same completed state through the existing atomic state writer; no additional coordination is needed.
