# Proposal

## Why

Manual application-interest stars and learned Preference Optimization add a separate feedback/policy subsystem to FitCV's personal job-search workflow. Retiring them removes avoidable UI, persistence, runtime, and configuration coupling while keeping candidate-declared preferences and the existing AI-driven ranking behavior.

## What Changes

- **BREAKING**: Remove manual per-job application-interest rating controls and their read/write API behavior.
- Remove the Preference Optimization UI, route aliases, management endpoints, and rating-to-learning event production.
- Disconnect learned-policy resolution and optimization from new pipeline runs; remove the now-unused learning implementation and configuration only after active and compatibility callers are accounted for.
- Preserve candidate-profile preferences used as ranking context, bookmarks, operational run/job/CV history, and the canonical AI ranking order.
- Keep existing rating and preference-learning database records inert and historical; do not erase them or add a destructive migration.
- Preserve only the minimal compatibility parsing required to read historical run/checkpoint results; do not let legacy learned policy data affect new ranking.

## Capabilities

### New Capabilities

- `ranking-feedback`: Defines which user and candidate preference signals may affect current ranking and how retired feedback remains isolated from the core workflow.

### Modified Capabilities

None. The repository currently has no published OpenSpec capabilities (`openspec list --specs` returned an empty set).

## Impact

Candidate areas include rating controls in run and bookmark views, preference-optimization pages/routes, JSON and server-rendered administration endpoints, rating APIs and projections, decision-learning event production, ranking-policy resolution, settings/configuration, optional optimizer dependencies, and associated tests/docs. These are review-derived candidates, not verified current dependencies; implementation must confirm actual callers and preserve mixed-purpose operational behavior. Historical database rows remain untouched.
