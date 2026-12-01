# Proposal

## Why

FitCV now preserves selected records during normalization, but the content plan still exposes the full canonical profile to rendering. Generated fields can overwrite canonical facts, local failures can be retried as provider parse failures, and downstream repair or page-fit paths can bypass selection. Issue #155 also shows that Experience and Projects can retain identity, dates, and links while losing substantive prose because nested evidence never reaches the canonical projection or writer prompt. The change needs narrower contracts that fit existing section policy, retry ownership, persistence, and renderer behavior.

## What Changes

- Make render selection policy-aware: distinguish tailorable record selection from source-driven canonical sections, and distinguish claim budgets from record budgets.
- Make an explicit section selection authoritative through normalization, repair, validation, trimming, composition, and rendering; preserve legacy fallback only when selection data is absent.
- Separate canonical profile facts, provider-owned writing fields, and final render data.
- Restrict generated-field merging to an explicit prose allowlist keyed by stable canonical IDs or unique immutable legacy keys.
- Project meaningful nested Experience and Project evidence into compact canonical prose, preserving explicit top-level prose, stable order, ownership, and deduplication without recursively flattening arbitrary metadata.
- Pass only resolved, bounded Experience and Project records to the writer, including stable identity and grounded prose needed for tailoring; never serialize the full profile or an unbounded baseline record set.
- Recover missing or placeholder writer prose deterministically from grounded canonical prose before validation or rendering, without adding an automatic LLM retry for a locally repairable omission.
- Preserve evidence-grounding and protected-fact validation for generated prose.
- Separate automatic LLM-runtime retries from existing intentional repair/regeneration decisions.
- Preserve validated provider output before local composition and rendering; local failures must not trigger another automatic LLM-runtime retry.
- Keep replay limited to a local composition/render function using compatible saved or fixture inputs; do not add a new artifact database, public replay API, or control-plane lineage migration.
- Keep one authoritative versioned deterministic presentation implementation. Package Jinja2 as a runtime dependency, but do not require a serializer-to-Jinja migration unless implementation proves it reduces risk.
- Add focused tests for policy-aware selection, explicit empty selection, downstream selection authority, canonical ownership, retry isolation, local replay, template/resource identity, and installed-package rendering.
- Add production-path regression coverage for nested Experience and Project evidence, compact writer input, identity ambiguity, immutable URLs and facts, placeholder prose, sparse records, explicit empty selection, Markdown visibility, PDF text visibility, and no extra provider call.
- Keep the existing FitCV LLM runtime, explicit repair policy, PDF renderer, and artifact contracts; defer Instructor, BAML, Pydantic AI, Outlines, and RenderCV migration.

## Capabilities

### New Capabilities

- `cv-generation-integrity`: Evidence-bounded CV selection, canonical-safe composition, deterministic rendering, local replay, and isolated automatic retry behavior.

### Modified Capabilities

None. The repository has no existing OpenSpec capability specs.

## Impact

- `src/fitcv/agentic_cv_generation.py`: policy-aware content-plan selection, repair/backfill behavior, and validated-output handoff.
- `src/fitcv/cv_generator.py`: provider DTO boundary, canonical merge, selection authority, deterministic presentation, render-proof identity, and local replay.
- `src/fitcv/llm_runtime.py`: only if a small result-boundary change is required to preserve automatic retry classification.
- Existing artifact capture and run-state code: only where validated provider output is already supported; no new persistence system.
- `pyproject.toml`: move Jinja2 into core runtime dependencies.
- Existing template/resource packaging path: ensure the effective presentation resource is packaged and checksummed.
- `tests/`: selection, composition, grounding, retry isolation, replay, golden Markdown, native PDF, and installed-package checks.
- Existing `tests/` production-path fixtures: Issue #155 coverage for evidence projection, writer context, identity-safe merge, deterministic fallback, and substantive Experience/Projects render checks.
- Existing persisted CV artifacts remain readable; no new artifact database, public API, or control-plane replay migration is required.
