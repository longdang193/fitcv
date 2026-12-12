# Proposal

## Why

FitCV's Bronze/Silver/Gold analytics dashboard and its derived publication path are outside the core personal workflow of screening, shortlisting, ranking, and generating CVs. The feature is hidden in navigation but may remain directly reachable or operationally maintained; retiring the complete surface should reduce maintenance and avoid confusing hidden functionality with unavailable product behavior.

## What Changes

- **BREAKING**: Remove the analytics dashboard and its application routes/API surface, including semantic metrics and trace views.
- Remove the Bronze/Silver/Gold projection, refresh, export, and analytics-only tooling that exists solely to serve that surface.
- Preserve operational run/job/evidence/CV records, diagnostics, and the core pipeline as authoritative application data.
- Leave existing derived analytics files inert; do not add automatic deletion or a data migration.
- Inventory current callers, scheduled tasks, and benchmark dependencies before implementation; retain or replace any independently useful operational behavior.

## Capabilities

### New Capabilities

- `analytics-publication`: Defines the boundary between optional derived analytics products and FitCV's authoritative operational workflow, including retirement of the former.

### Modified Capabilities

None. The repository currently has no published OpenSpec capabilities (`openspec list --specs` returned an empty set).

## Impact

Potentially affected areas include the hidden analytics UI and client, analytics API routes and dashboard reader, metric configuration, Bronze/Silver/Gold generation and refresh scripts, SQL views, benchmark/export callers, analytics tests and documentation. These are candidate areas from the read-only review and must be confirmed against current source and callers before removal. No core pipeline stages, operational database history, candidate profile preferences, or CV-generation artifacts should be removed as part of this change.
