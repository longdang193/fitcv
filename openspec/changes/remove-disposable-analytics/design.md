# Design

## Context

See `proposal.md` for motivation and `specs/analytics-publication/spec.md` for the behavior contract. The read-only review describes a derived analytics publisher and consumer surface separate from operational SQLite, but its caller inventory and benchmark coupling must be confirmed against the implementation checkout before removal.

## Goals / Non-Goals

**Goals:**
- Remove the analytics publication/consumption path as one coherent feature boundary.
- Preserve operational records and any independently useful benchmarking behavior.
- Keep pre-existing analytics output inert without requiring migration or cleanup.

**Non-Goals:**
- Replace the dashboard with a new metrics service or warehouse.
- Change operational SQLite schemas or pipeline selection behavior.
- Delete historical local analytics files automatically.

## Decisions

1. **Remove consumers and producers together.** Inventory frontend routes/clients, backend endpoints/readers, refresh/export scripts, SQL projections, configuration, CI, and scheduled/manual invocations. Remove confirmed analytics-only paths in the same implementation change so no hidden route or supported refresh entrypoint remains. Retain mixed-use code or assertions that serve a separate supported workflow.
   - Alternative considered: hide the route or disable refresh only. Rejected because hidden routes and backend APIs can remain directly callable and still require maintenance.

2. **Treat operational storage as the source of truth.** Keep run, job, evidence, ranking, and CV records intact. Do not add a destructive data migration or automatic filesystem deletion for existing analytics releases.
   - Alternative considered: clean all analytics files during application startup. Rejected because removal does not require destructive behavior and local files may be useful for audit or manual inspection.

3. **Prove workflow independence with focused regressions.** Verify core workflow operations and any benchmark consumers that currently import analytics code. Replace analytics-specific tests with route/command absence checks only where those boundaries are user- or operator-visible.
   - Alternative considered: broad test-suite deletion based on filename. Rejected because some tests may cover operational behavior or mixed responsibilities.

## Risks / Trade-offs

- [A scheduled job or benchmark may still depend on analytics code] → Search repository and documented operational entrypoints; preserve or decouple independently useful behavior before deleting its dependency.
- [Existing links to the dashboard or APIs stop working] → Treat retirement as intentional and ensure normal route fallback and API not-found behavior are clear.
- [Historical local releases remain on disk] → Accept inert files as a non-blocking compatibility trade-off; no new cleanup mechanism is introduced.

## Migration Plan

1. Confirm actual producers, consumers, and invocations from the current source tree.
2. Remove the analytics feature surface and publication pipeline; update docs and tests.
3. Verify operational history remains readable and Screening through CV Generation does not depend on analytics artifacts.
4. Rollback by reverting the code change if needed. No database or file migration is required.
