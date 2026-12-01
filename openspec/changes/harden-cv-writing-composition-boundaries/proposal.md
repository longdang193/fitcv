# Proposal

## Why

FitCV now preserves selected records during normalization, but the content plan still exposes the full canonical profile to rendering. Generated fields can also overwrite canonical facts, and local normalization or rendering failures are classified as retryable LLM parse failures. These gaps can produce profile-dump CVs, factual drift, wasted provider calls, and incomplete diagnostics.

## What Changes

- Make `records_selected_for_render` a bounded, relevant subset produced by the content plan.
- Separate canonical profile facts, provider-owned writing fields, and final render data.
- Restrict generated-field merging to an explicit allowlist keyed by stable canonical record IDs.
- Move deterministic composition and rendering outside the retryable provider parser boundary.
- Preserve valid structured content and diagnostics when local composition or rendering fails.
- Render through one versioned Jinja2 myCVs template and package Jinja2 as a runtime dependency.
- Add production-path golden, failure-isolation, selection, and stage-replay verification.
- Keep the existing FitCV LLM runtime and PDF renderer; defer Instructor, BAML, Pydantic AI, Outlines, and RenderCV migration.

## Capabilities

### New Capabilities

- `cv-generation-integrity`: Evidence-bounded CV selection, canonical-safe composition, deterministic rendering, and isolated retry behavior.

### Modified Capabilities

None. The repository has no existing OpenSpec capability specs.

## Impact

- `src/fitcv/agentic_cv_generation.py`: content-plan selection.
- `src/fitcv/cv_generator.py`: response contract, canonical merge, normalization, template rendering, runtime boundary.
- `src/fitcv/llm_runtime.py`: only if a small result-boundary change is required to preserve failure classification.
- `pyproject.toml`: move Jinja2 into core runtime dependencies.
- `templates/` or the existing renderer template location: one versioned myCVs template.
- `tests/`: selection, composition, golden Markdown, retry isolation, replay, and packaging checks.
- Existing persisted CV artifacts remain readable; no new artifact database or schema migration is required.
