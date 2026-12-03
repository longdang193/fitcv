# Design

## Context

The existing content-quality and output-policy implementations already provide canonical projections, deterministic serializers, replay, diagnostics, and native render checks. Review found defects in these seams, not a need for a new pipeline. Keep canonical evidence authoritative and preserve item-level failure isolation.

## Goals / Non-Goals

**Goals:** Fix identity-only project descriptions before merge; allow grounded CV-specific compression of longer canonical descriptions; prioritize relevant evidence without duplicating project details; rank and normalize atomic tags; keep certificate Focus typed and scoped; explicitly request A4 and retain failed acceptance truth; preserve deterministic chronology and configured evidence-backed display.

**Non-Goals:** New provider calls or stage, generalized retry framework, taxonomy service, hard prose/word-count rejection, a separate editorial agent, extra repair loops, changes to the conflicting skill-count policy, or fabrication to satisfy a checklist.

## Decisions

- Reuse `_is_identity_only_overview` at canonical projection/merge and serializer boundaries; identity-only values count as absent, but no lexical minimum is imposed on legitimate concise descriptions.
- Keep both composition-backed and compatibility serializers under the same project-overview display rule. Validate the standalone paragraph at its rendered position against structured composition; do not infer presence from a substring anywhere in the Project block or reject grounded paraphrases through exact-text matching.
- Prefer canonical `business_value`/project-context evidence that is substantive and belongs to the project; use generated description only as the existing grounded fallback.
- Give the existing writer access to selected canonical evidence and let it control CV-specific wording and compression. Do not mutate canonical profile text or require a rendered description to contain canonical wording verbatim.
- Put project-description targets (one or two sentences, fewer than 25 words), non-duplication guidance, and an approximately 580-word whole-document budget in the existing writer request. Treat these as editorial direction, not hard acceptance thresholds.
- Keep the description paragraph-position/content-presence check, but do not add a semantic scoring framework or another provider call to judge paraphrases; retain current item-scoped validation and retry ownership.
- Rank tag candidates from existing relevance tokens and evidence relationships; preserve stable order for ties and keep source stack separate from display selection.
- Accept canonical `focus_topics` and the explicitly labeled legacy `Focus:` details format; reject unsupported evidence-kind aliases and never parse generic details into topics. Deduplicate only matching stable certificate identities (credential ID with issuer and issue date, or identical normalized record evidence when no credential ID exists); retain different credentials, issue dates, and expiry dates.
- Request A4 in the existing native renderer and derive acceptance from measured output plus matching render identity. Do not equate replay execution with acceptance.
- Sort only after relevance selection; apply configured language labels/order at presentation time; expose optional academic details only through existing policy gates, including a supported grading scale with displayed GPA. Never infer missing education values.
- An item-scoped projection or render failure stays item-scoped. The canonical retry owner handles retryable failures; exhausted items persist explicit failures while independent items continue. Only shared/global failures can abort a stage/run.
- Missing substantive project prose is an item-level content gap, not a serialization-wide blocker. Preserve compatibility behavior for other records and do not add another agent, provider stage, retry loop, or subjective lexical rejection gate.

## Risks / Trade-offs

- Existing identity detection may classify short meaningful prose too broadly; tests must distinguish exact identity variants from grounded descriptive sentences.
- Concision can remove useful context if evidence selection is weak; keep complete canonical evidence available to the existing writer and verify representative rewrites against their source facts.
- Relevance ranking must use already-available claims/skills/context and deterministic fallback, not new model calls or mandatory nonempty-match gates.
- Explicit A4 settings can change page-fit outcomes and require fresh render proofs; old proofs remain historical, not reusable for changed renderer identity.
- Real-data records may lack Focus, GPA, thesis, or clarifier evidence. Omission plus diagnostics remains valid; no synthetic content is added.
