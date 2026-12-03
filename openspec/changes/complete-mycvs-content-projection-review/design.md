# Design

## Context

The existing content-quality and output-policy implementations already provide canonical projections, deterministic serializers, replay, diagnostics, and native render checks. Review found defects in these seams, not a need for a new pipeline. Keep canonical evidence authoritative and preserve item-level failure isolation.

## Goals / Non-Goals

**Goals:** Fix identity-only and duplicate Project descriptions; allow grounded CV-specific compression; rank and normalize atomic tags; keep certificate Focus and Experience clarifiers evidence-linked; separate education details in both serializer paths; align exact display labels with the checklist; keep bundled renderer hashes synchronized with release metadata; explicitly request A4 and retain failed acceptance truth; preserve chronology and configured language display.

**Non-Goals:** New provider calls or stages, generalized retry framework, taxonomy service, hard prose/word-count or minimum-skill gates, a separate editorial agent, extra repair loops, canonical-profile rewrites, or fabrication to satisfy a checklist. Resolve the skill maximum from the canonical checklist and policy rather than treating review text as authority.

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

## Review-derived decisions

- Treat the converter/manifest checksum discrepancy as a confirmed repository-state mismatch: synchronize the release manifest with the bundled converter in the same change and add a test that hashes the actual converter and stylesheet against the manifest. Do not hard-code a perpetually fixed checksum in the test.
- Render education `Relevant subjects`, `GPA` (including grading scale), and `Thesis` with explicit line boundaries from structured fields in both compatibility and composition serializers. Boundaries must survive normalization and the Pandoc/HTML renderer; do not rely on trailing Markdown spaces or PDF-only keyword heuristics.
- Reuse one conservative, presentation-only terminology resolver across tags, skills, and certificate Focus. Prefer approved explicit display labels, then curated technical names and safe token casing; preserve unknown or intentional mixed casing and never mutate canonical source values.
- Keep official employer and role identity canonical. A generated clarifier is optional and usable only when its support references resolve to authorized evidence belonging to that same experience record; omit unsupported clarifiers without failing the CV.
- Certificate Focus may use only explicit canonical topics and already-admitted, typed evidence linked to that certificate. Rank/deduplicate relevant topics, cap at six, allow fewer than three when evidence is sparse, and never infer topics from names or generic details.
- Prevent a Project description from repeating one of its bullets using the existing composition path and grounded fallback; do not introduce a second writing stage or brittle global exact-text gate.
- Keep a complete-evidence fixture for checklist-oriented presentation and a sparse-evidence fixture for factual-integrity degradation. Neither fixture alone proves production one-page acceptance.
- Resolve the `skills.max_items` ceiling against the canonical `fitcv_required_output_policy_checklist.md` and `config/policy/cv.yaml`. If the checklist is authoritative, allow up to 20 and guide composition toward the evidence-supported range; never require a minimum count or ignore page-fit constraints.


## Follow-up from production review (2026-12-03)

Treat the attached review of commit `e0ab4b421ecb3d1a832fe095bfacb960d31bc447` as defect evidence to reproduce, not as proof of every proposed causal explanation. Keep fixes at existing ownership boundaries:

- Resolve narrative language before the existing CV writer. Thread the resolved value through current prompt/normalization/validation contracts; when no explicit requirement exists, detect primary substantive JD language. Do not create a standalone translation provider stage.
- Fix evidence comparison at the existing merge boundary so locale-equivalent quantities can be recognized. If a rewrite cannot be verified, retain existing safe fallback semantics only when fallback language matches resolved output language; otherwise keep a grounded localized rewrite or expose item-scoped diagnostic rather than silently mixing prose.
- Align writer schema, prompt, and composition for functional clarifiers. Resolve every support reference against authorized evidence on the same experience record; never change official title.
- Improve multilingual relevance using current retrieval and requirement extraction paths. Reproduce language-mismatch rankings and malformed requirement/alias examples before changing scoring. Avoid new ranking infrastructure or mandatory-match gates.
- Reuse the current technical display-name resolver. Extend its safe application to generated prose and Focus only where deterministic and recognized; unknown capitalization remains unchanged.
- Ensure certificate Focus candidates are assembled from explicit and admitted certificate-linked typed evidence before relevance ranking and six-item truncation.
- Replace position-based bullet pairing only if tests confirm it causes translation/reordering loss. Prefer evidence-linked matching/recomposition in existing writer path; preserve role attribution, metrics, deduplication, and per-item retry/failure isolation.
- Keep checklist review advisory for stylistic targets. Verify outputs through actual existing production composition and pinned renderer; structural validation alone does not establish recruiter-ready content or one-page acceptance.

No new runtime gates, provider stages, orchestration, whole-document retries, or canonical-profile mutations. Existing renderer, education serialization, skills taxonomy, and title-preservation work remains intact.
