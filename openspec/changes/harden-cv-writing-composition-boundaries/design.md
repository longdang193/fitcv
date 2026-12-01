# Design

## Context

See `proposal.md` for motivation. Current generation combines provider parsing, normalization, canonical composition, and Markdown rendering inside the parser callback in `src/fitcv/cv_generator.py`. The content plan stores both baseline profile records and a `records_selected_for_render` field, but the selected field is currently populated from the full profile. Existing section policy intentionally treats some sections as source-driven canonical context. Existing generation also has explicit higher-level repair/regeneration paths outside the LLM runtime retry loop.

The existing myCVs serializer, render-proof identity, artifact capture, PDF acceptance path, and control-plane replay contracts already exist. This change must preserve them instead of creating a second orchestration or persistence system.

## Goals / Non-Goals

**Goals:**

- Preserve canonical facts and explicit selection boundaries across every downstream stage.
- Make provider-owned prose explicit and separately validated.
- Prevent local failures from consuming automatic LLM-runtime retry budget.
- Keep intentional targeted repair/regeneration behavior intact.
- Keep Markdown and PDF output deterministic.
- Support bounded local composition replay from compatible inputs.
- Reuse current runtime, persistence, renderer, render-proof, and test infrastructure.

**Non-Goals:**

- No migration to RenderCV, Typst, BAML, Instructor, Pydantic AI, or Outlines.
- No JSON Resume schema migration.
- No new artifact database, public replay API, state-machine framework, queue, provider, or retry owner.
- No mandatory rewrite from `serialize_mycvs_v1()` to Jinja2.
- No redesign of frontend or control-plane APIs.

## Decisions

### 1. Use three data boundaries

Use separate shapes for:

1. Canonical profile and selected canonical records.
2. Provider-owned `CVWritingOutput`, containing tailored prose and stable record IDs.
3. Final template-ready render document, composed locally from the first two.

The new provider schema exposes only writer-owned fields. A compatibility adapter may discard unexpected canonical fields from legacy responses when the remaining response is usable. Unexpected fields do not automatically trigger another provider call.

**Alternative rejected:** one schema for canonical profile, provider response, and final document. It permits responsibility drift and makes overwrite protection harder to review.

### 2. Make selection policy-aware and authoritative

Use existing verified evidence support, evidence ordering, requirement coverage, section policy, and section budgets. Do not invent a second ranking algorithm. For tailorable experience and project sections, map selected verified claims to unique canonical parent records. Keep claim/bullet budgets separate from record-count budgets. For source-driven sections, preserve existing canonical visibility policy.

A section selection has three states:

- key absent: legacy input; existing fallback may apply;
- key present with records: explicit selected records;
- key present with an empty list: explicit empty selection.

Every normalization, repair/backfill, validation, page-fit, composition, and rendering path must preserve the explicit state.

**Alternative rejected:** let the renderer filter the full profile or let each downstream stage reselect records. That hides plan errors and allows omitted records to return.

### 3. Merge by stable identity and allowlisted prose

Identity precedence:

1. explicit canonical `id` or `record_id`;
2. existing canonical evidence ID when it is immutable and unique within the selected section;
3. deterministic legacy key derived only from immutable canonical fields, used only when unique within the selected section.

Missing or ambiguous identity quarantines the generated item. Copy only writer-owned fields such as summary, functional clarifier, overview, and rewritten bullets. Never merge arbitrary provider keys. Permitted prose remains subject to existing evidence-grounding and protected-fact validation.

**Alternative rejected:** generic `dict.update()` with non-empty values. It allows provider data to replace canonical facts and can hide unsupported claims inside prose.

### 4. Split automatic retries from intentional repair

Keep response extraction and provider-output validation inside the LLM runtime parser. Run canonical projection, composition, template rendering, and PDF rendering after the provider task succeeds. Capture validated provider output as a first-class local result before composition starts. Return typed local diagnostics and preserve that output on local failure.

Automatic LLM-runtime retry applies only to provider transport, response decoding, and provider-contract failures. Existing higher-level targeted repair or regeneration remains available for genuine writing-content deficiencies. A deterministic local failure must not enter either path automatically.

**Alternative rejected:** broad parser exception retry. It hides deterministic defects and repeats successful provider work.

### 5. Keep deterministic presentation implementation-neutral

Retain one authoritative versioned myCVs presentation implementation. The current serializer may remain the implementation if it satisfies the contract. If Jinja2 is used, it remains one versioned resource and its checksum is calculated from the resource actually rendered. Dynamic audit metadata stays outside recruiter-facing Markdown, while required handoff and integrity metadata remains available to validators.

Move Jinja2 into `[project].dependencies` because production code already imports it. Verify the effective presentation resource from an installed or frozen distribution.

**Alternative rejected:** mandatory serializer migration during this integrity change. It adds output-migration risk without being required for selection, ownership, or retry isolation.

### 6. Keep replay local and bounded

Provide a local composition/render function that accepts compatible content-plan, selected canonical records, validated provider output, configuration, schema/version fingerprints, and source lineage. Reuse existing artifact/state representations where available, but do not add a new public replay endpoint or control-plane stage migration. Missing or incompatible inputs return a typed replay-unavailable outcome and never call the provider.

**Alternative rejected:** expanding this change into durable control-plane replay, new artifact types, or a general replay engine.

### 7. Verify through focused stage tests

Add producer tests for policy-aware selection and explicit empty selection; downstream tests for repair/backfill, validation, and page-fit authority; composition tests for immutable canonical facts, identity ambiguity, and grounded prose; retry tests through the actual generation entry point; a production-path Markdown golden fixture; local replay tests; render-proof/resource packaging tests; and native PDF acceptance tests.

### 8. Recover grounded Experience and Project prose at existing boundaries

Issue #155 follows this bounded path:

```text
resolved canonical records
  -> shared evidence projection
  -> compact writer input
  -> deterministic local fallback
  -> identity-safe prose merge
  -> Markdown and PDF visibility checks
```

The shared projection helper handles both Experience and Projects. It normalizes explicit top-level prose and supported `evidence[*].text` entries separately, filters placeholders and malformed entries, stable-deduplicates by normalized text, preserves source ownership, and keeps output bounded. Explicit top-level prose remains first. Project overview comes from an explicit overview/summary/description field; nested evidence supplies bullets unless the profile contract explicitly marks an evidence entry as overview prose. The helper does not recursively flatten arbitrary objects or restore every evidence entry.

The writer receives a compact projection of the already-resolved selected records. Each record carries stable identity, canonical facts needed for context, and bounded grounded prose. The prompt does not receive the full profile, raw content plan, or an unbounded `records_selected_for_render` payload. Prompt schema, live provider schema, and normalizers use the same stable ID, `overview`, bullets, and Project URL fields.

Composition normalizes provider prose before replacement. It merges only writer-owned prose fields (`overview`, `bullets`, and an explicitly classified `functional_clarifier` or `context` field) into the uniquely matched canonical record. Stable ID is preferred; a unique immutable legacy key is allowed only as compatibility fallback. Missing or ambiguous matches are quarantined. Role, company, dates, project name, URL, location, IDs, membership, and evidence ownership stay canonical.

If provider prose is empty or placeholder-only, grounded canonical prose remains. If neither source has meaningful prose, the sparse record remains valid and does not receive fabricated content. This local fallback must not raise a parser error that enters the automatic LLM retry loop. Explicit empty selection remains empty; absent selection keeps legacy fallback behavior.

Visibility checks assert representative substantive Experience and Project prose in Markdown and extracted PDF text. Checks normalize wrapping, ligatures, and known extraction substitutions instead of requiring exact full-text PDF equality. They verify content loss without imposing global bullet minima, mandatory Project overviews, or a provider retry.

**Alternatives rejected:** global minimum bullet counts; rendering every nested evidence entry; passing the full profile or raw content plan to the prompt; unconditional LLM repair for local omissions; matching by company or role alone; and exact Markdown-to-PDF text equality.

## Section Ownership

| Section | Canonical ownership | Provider ownership |
| --- | --- | --- |
| Contact and identity | All factual values | None |
| Summary | Supporting evidence | Tailored prose |
| Experience and projects | Identity, membership, dates, links | Supported overview and bullets |
| Education and certifications | Qualifications and factual metadata | Permitted supported descriptions |
| Skills | Canonical names and membership | Optional grouping or ordering of selected skills |
| Languages | Language names and recorded proficiency | None |
| Publications | Source-backed bibliographic facts | Optional supported descriptions |

Do not force all sections through one generated-record merge mechanism.

## Risks / Trade-offs

- [Selection policy changes visible tailorable content] -> Keep baseline and audit records, record selected IDs and omission reasons, and use representative golden fixtures.
- [Source-driven sections are accidentally suppressed] -> Make section policy authoritative and test education, certifications, languages, and explicit empty selections separately.
- [Older provider responses lack stable IDs] -> Support only unique immutable legacy keys; quarantine ambiguous items without automatic retry.
- [Generated prose contains unsupported facts] -> Reuse existing evidence-grounding and protected-fact validation; do not add a second LLM fact-checking stage.
- [Moving rendering outside the runtime changes error plumbing] -> Capture validated provider output before composition and add boundary tests through the real generation entry point.
- [Template/resource changes affect render proofs] -> Hash the effective resource actually rendered and preserve existing integrity metadata.
- [Jinja2 packaging changes install graph] -> Add it to core dependencies and run installed-package rendering verification.
- [Replay inputs are unavailable] -> Return typed replay-unavailable status without implicit regeneration or provider calls.

## Migration Plan

1. Add provider/final models, identity rules, selection-state handling, and focused tests without changing provider routing.
2. Switch content-plan production to policy-aware selected records.
3. Make explicit selections authoritative through repair, validation, trimming, composition, and rendering.
4. Split automatic runtime parsing from local composition/rendering and preserve validated provider output before the local stage.
5. Keep the current deterministic serializer unless a small isolated Jinja2 probe proves lower risk; package Jinja2 regardless because production imports it.
6. Add local replay fixtures and compatible-input checks without changing control-plane replay.
7. Run installed-package and native PDF acceptance checks.
8. Roll back by restoring prior stage wiring; baseline and provider artifacts remain readable.
