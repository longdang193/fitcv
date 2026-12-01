# Design

## Context

See `proposal.md` for motivation. Current generation combines provider parsing, normalization, canonical composition, and Markdown rendering inside the parser callback in `src/fitcv/cv_generator.py`. The content plan stores both baseline profile records and a `records_selected_for_render` field, but the selected field is currently populated from the full profile. The existing FitCV runtime owns provider routing and retries. The existing myCVs renderer and PDF acceptance path already provide the presentation boundary.

## Goals / Non-Goals

**Goals:**

- Preserve canonical facts and selected-record boundaries.
- Make provider-owned prose explicit and separately validated.
- Prevent local failures from consuming provider retry budget.
- Keep Markdown and PDF output deterministic.
- Reuse current runtime, persistence, renderer, and test infrastructure.

**Non-Goals:**

- No migration to RenderCV, Typst, BAML, Instructor, Pydantic AI, or Outlines.
- No JSON Resume schema migration.
- No new artifact database, queue, provider, or retry owner.
- No redesign of frontend or control-plane APIs.

## Decisions

### 1. Use three data boundaries

Use separate shapes for:

1. Canonical profile and selected canonical records.
2. Provider-owned `CVWritingOutput`, containing only tailored prose and stable record IDs.
3. Final template-ready render document, composed locally from the first two.

Derive provider JSON Schema from Pydantic models where compatible with current provider adapters. Keep canonical facts out of the provider-owned writable model.

**Alternative rejected:** one schema for canonical profile, provider response, and final document. It permits responsibility drift and makes overwrite protection harder to review.

### 2. Select records in the content-plan producer

Use existing verified evidence support, evidence scores, requirement coverage, section policy, and section budgets. Keep `baseline_profile_records` for audit. Populate `records_selected_for_render` from the bounded selection result. Do not duplicate a second ranking algorithm in the renderer.

**Alternative rejected:** let the renderer filter the full profile. That hides selection errors and makes plan artifacts misleading.

### 3. Merge by stable identity and allowlisted prose

Match generated items to selected records by stable canonical record ID. If legacy records lack IDs, use an existing deterministic identity only when it resolves uniquely; otherwise quarantine the generated item. Copy only writer-owned fields such as summary, functional clarifier, overview, and rewritten bullets. Never merge arbitrary provider keys.

**Alternative rejected:** generic `dict.update()` with non-empty values. It allows provider data to replace canonical facts.

### 4. Split retryable and local stages

Keep response extraction and provider-output validation inside the LLM runtime parser. Run canonical projection, composition, template rendering, and PDF rendering after the provider task succeeds. Return typed local diagnostics and preserve structured content on local failure. Do not add a second retry loop.

**Alternative rejected:** broad parser exception retry. It hides deterministic defects and repeats successful provider work.

### 5. Use one versioned Jinja2 template

Keep exact layout in the existing myCVs template path or a single versioned `mycvs_v1.md.j2` file. Add Jinja2 to `[project].dependencies` because production code already imports it. Keep dynamic audit metadata outside visible Markdown.

**Alternative rejected:** provider-generated Markdown or multiple overlapping serializers.

### 6. Verify through stage-level tests

Add producer tests for bounded selection, composition tests for immutable canonical facts, a production-path Markdown golden fixture, local-failure retry tests, sibling isolation tests, and replay tests. Retain native PDF acceptance tests as a downstream check.

## Risks / Trade-offs

- [Selection policy changes visible CV content] -> Keep baseline and audit records, record selected IDs, and require golden fixtures for representative dense profiles.
- [Older provider responses lack stable IDs] -> Support only unique deterministic legacy matching; quarantine ambiguous items and preserve canonical output.
- [Moving rendering outside the runtime changes error plumbing] -> Reuse existing artifact and diagnostic contracts; add focused boundary tests before changing call sites.
- [Jinja2 packaging changes install graph] -> Add it to core dependencies and run clean package-import verification.

## Migration Plan

1. Add models, selection, merge allowlist, and boundary tests without changing provider routing.
2. Switch content-plan production to selected records.
3. Switch composition and rendering to the post-provider local stage.
4. Add the versioned template and runtime dependency.
5. Replay saved artifacts and compare visible Markdown and PDF acceptance output.
6. Roll back by restoring prior stage wiring; persisted baseline and provider artifacts remain readable.
