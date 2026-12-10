# Design

## Context

The preceding `align-mycvs-required-output-contract` work established bounded project/skill selection and sample-oriented Markdown presentation, but review of its pushed implementation found remaining gaps in per-record bullet allocation, content projection, metric grounding, certificate Focus data, and validation across alternate paths. Existing canonical profile evidence, content planning, local composition, diagnostics, and native PDF fit handling remain the system owners.

## Goals / Non-Goals

**Goals:**
- Express content limits per record and allocate grounded minima before optional content.
- Preserve complete canonical evidence internally while projecting concise, relevant tags and prose.
- Validate final output consistently, and retain diagnostics when source data cannot satisfy a presentation target.
- Prevent page-fit and configuration paths from silently invalidating content requirements.

**Non-Goals:**
- Add an editorial agent, provider call, iterative compression loop, general-purpose entailment model, or dependency.
- Fabricate candidate facts, metrics, certificate URLs, language proficiency, or project metadata.
- Convert subjective writing quality or job fit into a new global fail-closed gate.

## Decisions

1. **Keep canonical source data separate from display budgets.** Preserve full project stack and evidence in canonical records. Produce a selected, deduplicated display projection using job relevance, selected claims, skill overlap, and stable source order as tie-breakers. This avoids losing retrieval evidence while limiting visible content.

2. **Allocate per-record minima before optional bullets.** Replace fixed section-wide totals as the controlling limits with per-record ranges and derive aggregate capacity from selected records. Prefer additional evidence from the same canonical employment/project record; do not merge unrelated records to meet counts. When evidence is insufficient, expose a record-level diagnostic rather than invent content.

3. **Use one final contract validator across paths.** Apply the same structural checks after canonical projection and at final visible Markdown, including repair/replay and page-fit outputs. Reuse shared normalization/serialization rather than creating a parallel formatter. Keep the validator deterministic and report record IDs plus violated rule.

4. **Protect quantitative facts with source-linked checks.** Carry evidence identity through accepted prose rewrites. Compare hard factual atoms (numeric values, units, dates, currencies, and identifiers) to the associated source evidence; token overlap alone is insufficient. Prefer the grounded canonical sentence when a rewrite cannot be verified. This is a bounded fact-preservation safeguard, not a claim of full semantic entailment.

5. **Treat mandatory bounds separately from preferences.** Bound config overrides by the output contract; emit advisory diagnostics for obsolete/conflicting values. Normalize current-policy certificate display to standalone so validation, selection, and rendering agree. Historical artifacts retain historical policy only through explicit historical replay.

6. **Resolve conflicting certificate-count wording conservatively.** Use maximum three certificates. Require a `Focus:` line with 3-6 grounded topics when source supports it. Missing URL or topics generate record-level diagnostics and must not be filled with invented values; preserve or omit the certificate according to the existing eligibility policy.

7. **Protect content floors during page-fit compaction.** Remove optional content first and trim only within per-record headroom. If a one-page output cannot fit without breaking supported minima, retain the evidence-rich content and report unresolved page fit instead of silently producing a noncompliant document.

8. **Use evidence-rich production fixtures.** Build regression plans through the production content planner and cover normal, repair, replay, configuration conflict, sparse data, underflow/overflow, metric fabrication/drop, oversized stacks/topics, and page-fit behavior with deterministic provider responses.

## Review follow-up: issues #156-159

The December 2 render audit found four implementation gaps inside this change's existing scope. Keep fixes in current selection, canonical merge, evidence projection, and serialization owners:

- **Project descriptions (#156):** project merge currently excludes generated overview fields. Allow a matched writer overview to fill an empty canonical overview only; canonical overview remains authoritative, and existing evidence checks remain responsible for grounding. Do not add a mandatory prose-length gate.
- **Certificate Focus (#157):** pass structured focus topics and credential-associated supporting details through existing projection/prompt context. Normalize and deduplicate grounded topics; render up to six, prefer three or more when supported, and retain fewer when evidence is sparse. Never infer topics from credential names alone or fail unrelated CV generation for missing topics.
- **Language presentation (#158):** apply configured display labels and preferred order only at presentation time. Preserve canonical proficiency, preserve unmapped languages in stable order, and omit unsupported proficiency rather than mapping it by guess.
- **Experience selection (#159):** claim matches rank and anchor content but do not alone exclude other relevant canonical positions. Reuse existing bounded relevance ranking to backfill available slots; do not require exactly two positions or add irrelevant history.

No additional provider call, pipeline stage, global count gate, or custom review subsystem is needed. Treat model-reported trigger details as hypotheses until reproduced with synthetic fixtures and current source data.

## Risks / Trade-offs

- [More content may exceed one page] -> Prefer optional-content reduction; report unresolved page fit when evidence-backed minima cannot fit.
- [Hard-fact token checks may miss semantic changes or flag formatting differences] -> Scope checks to source-linked factual atoms, normalize equivalent representations, and retain canonical wording when uncertain.
- [Some profiles lack enough evidence for the desired counts or Focus topics] -> Emit typed diagnostics and preserve truth; do not fabricate or globally reject unrelated CV generation.
- [Legacy configuration can conflict with new limits] -> Clamp current-policy effective values and report the conflict; preserve explicit historical replay behavior.
