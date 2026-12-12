# Design

## Context

See `proposal.md` for motivation and `specs/ranking-feedback/spec.md` for the behavior contract. The read-only review reports separate application-interest and learned-policy records, but some APIs and projections may combine them; actual callers, historical checkpoint readers, and run/bookmark dependencies must be confirmed before removing implementation pieces.

## Goals / Non-Goals

**Goals:**
- Remove rating and learned-optimization actions from the active application and new-run path.
- Preserve candidate-declared preferences and canonical AI ranking semantics.
- Keep existing database history and supported historical result reads intact without a destructive migration.

**Non-Goals:**
- Replace ratings with a new feedback mechanism.
- Delete old rating/policy records or rewrite historical run results.
- Remove explicit profile preference fields or unrelated bookmarks and operational diagnostics.

## Decisions

1. **Disconnect runtime consumers before deleting learning code.** First remove new-run preference resolution and rating-to-learning writes. Audit checkpoint/result readers and retain only the minimal compatibility parsing needed to read historical outputs. Then remove optimizer services, configuration, settings, dependencies, and learning-only persistence APIs when no active callers remain.
   - Alternative considered: delete modules and configuration in one sweep. Rejected because unresolved callers could break startup, historical reads, or unrelated run projections.

2. **Remove manual ratings across all owned surfaces.** Inventory run detail, bookmarks, server-rendered views, API routes, capability projections, and admin routes. Remove their rating affordances and feedback-only payloads while retaining bookmark and job operations that do not depend on ratings.
   - Alternative considered: keep ratings as standalone application-interest metadata. Rejected for this scope because the request targets Rating together with Preference Optimization; retaining ratings would preserve UI and storage coupling without an identified core need.

3. **Preserve persisted history without migration.** Stop writing or applying legacy feedback data in new runs, but leave existing tables and rows intact in deployed databases. Remove feature-specific fresh-database structures only after confirming no shared operational query or compatibility reader needs them.
   - Alternative considered: delete historical rows during rollout. Rejected as destructive and unnecessary for the target behavior.

4. **Use deterministic ranking regression inputs.** Compare ranking with identical candidate facts and recorded AI scores while legacy feedback records vary, proving historical policies cannot affect the canonical order. Separately verify declared profile preferences remain available.
   - Alternative considered: compare live model runs. Rejected because model variability makes it a weak regression signal.

## Risks / Trade-offs

- [Rating fields may be embedded in shared run or bookmark projections] → Remove dependencies at the projection boundary and test those views with no rating tables/values where feasible.
- [Historical checkpoints may contain learned-policy metadata] → Keep narrow read compatibility while excluding it from new ranking; remove it only if the historical-read contract is deliberately changed later.
- [Unknown consumers may call retired endpoints or optimizer commands] → Repository-wide caller and documented entrypoint inventory precedes deletion; do not infer deadness from a hidden UI route.
- [Old settings remain persisted] → Confirm the existing settings loader safely handles retired keys; avoid introducing a bespoke migration.

## Migration Plan

1. Trace and classify rating, optimization, configuration, projection, and checkpoint consumers.
2. Remove rating UI/API writes and disconnect learned-policy resolution from new runs; verify run results, bookmarks, and AI-only ranking.
3. Remove learning-only runtime/configuration/dependencies after active callers are gone; preserve required historical decoding and existing records.
4. Update tests and current documentation; verify core Screening through CV Generation and startup with both fresh and pre-existing databases.
5. Roll back by reverting the code change if necessary. No historical data deletion is required.
