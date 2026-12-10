# Design

## Context

The existing content-quality and output-policy implementations already provide canonical projections, deterministic serializers, replay, diagnostics, and native render checks. Review found defects in these seams, not a need for a new pipeline. Keep canonical evidence authoritative and preserve item-level failure isolation.

## Goals / Non-Goals

**Goals:** Fix identity-only and duplicate Project descriptions; allow grounded CV-specific compression; rank and normalize atomic tags; keep certificate Focus and Experience clarifiers evidence-linked; separate education details in both serializer paths; serialize valid non-nested contact and record links; align exact display labels with the checklist; keep bundled renderer hashes synchronized with release metadata; explicitly request A4 and retain failed acceptance truth; preserve chronology and configured language display.

**Non-Goals:** New provider calls or stages, generalized retry framework, taxonomy service, hard prose/word-count or minimum-skill gates, a separate editorial agent, extra repair loops, canonical-profile rewrites, or fabrication to satisfy a checklist. Resolve the skill maximum from the canonical checklist and policy rather than treating review text as authority.

## Decisions

- Reuse `_is_identity_only_overview` at canonical projection/merge and serializer boundaries; identity-only values count as absent, but no lexical minimum is imposed on legitimate concise descriptions.
- Keep both composition-backed and compatibility serializers under the same project-overview display rule. Validate the standalone paragraph at its rendered position against structured composition; do not infer presence from a substring anywhere in the Project block or reject grounded paraphrases through exact-text matching.
- Keep link generation at the existing Markdown serialization boundary: use the structured display label and destination once, preserve supported URI schemes, and ensure already-formatted labels cannot become nested links.
- Prefer canonical `business_value`/project-context evidence that is substantive and belongs to the project; use generated description only as the existing grounded fallback.
- Give the existing writer access to selected canonical evidence and let it control CV-specific wording and compression. Do not mutate canonical profile text or require a rendered description to contain canonical wording verbatim.
- Put project-description targets (one or two sentences, fewer than 25 words), non-duplication guidance, and an approximately 580-word whole-document budget in the existing writer request. Treat these as editorial direction, not hard acceptance thresholds.
- Validate the rendered Project paragraph at its required position against the already accepted structured composition, allowing only known serialization transformations. Grounding and paraphrase acceptance belong before serialization; do not add semantic scoring or provider calls.
- Rank tag candidates from existing relevance tokens and evidence relationships; preserve stable order for ties and keep source stack separate from display selection.
- Build Focus candidates only from canonical `focus_topics`, an explicitly labeled legacy `Focus:` line, and already-admitted typed evidence linked to the same certificate. Deduplicate before relevance ranking; rank all sources together using existing job relevance with source order as tie-breaker, display at most six, and preserve canonical evidence separately. Never infer from names/generic details. Merge certificate records only when stable identity and all conflicting issuance fields agree; uncertain/missing/conflicting identity remains distinct.
- For `cv.renderer.strategy: mycvs_v1`, always use the bundled release-pinned myCVs converter, request A4, and derive acceptance from measured output plus matching render identity. Missing or mismatched renderer assets fail closed; they must never trigger native Pandoc fallback. Do not equate replay execution with acceptance.
- Sort only after relevance selection; apply configured language labels/order at presentation time; expose optional academic details only through existing policy gates, including a supported grading scale with displayed GPA. Never infer missing education values.
- An item-scoped projection or render failure stays item-scoped. The canonical retry owner handles retryable failures; exhausted items persist explicit failures while independent items continue. Only shared/global failures can abort a stage/run.
- Missing substantive project prose is an item-level content gap, not a serialization-wide blocker. Preserve compatibility behavior for other records and do not add another agent, provider stage, retry loop, or subjective lexical rejection gate.

### Review follow-up: writer selection recovery and provenance

- Resolve certificate Focus once against the full authorized inventory. Preserve non-empty valid writer subsets; when selection is empty or resolves to no authorized topics, rank authorized topics using existing job relevance and use the best six. If no curriculum evidence exists, keep Focus absent and record an item-scoped diagnostic. The validator checks authorization and structure; it does not reject optional omission as a new style gate.
- Build one ordered evidence-ID-to-original-text index from the complete same-record evidence inventory. Resolve citations in writer order, use the legacy text map only when an ID is absent, and never let case-folded legacy text replace original source. Carry stable claim/evidence associations through accepted composition and page-fit trimming.
- Make relevance ranking use authorized Project capabilities/tags and complete certificate topics. Preserve distinct alternatives until writer selection; normalize selected labels before deterministic duplicate removal.
- Keep resolved language and accepted display-content identity available to composition, both serializers, validation, and artifact reuse. Fingerprint incompatible writer, composition, and presentation contracts separately so only incompatible descendants are recomputed.
- Validate facts and functional abstractions against supported same-record responsibilities without treating lexical overlap or matching numbers as proof. Unsupported items use existing conservative fallback or item-scoped handling; no new semantic service or rejection threshold.

## Risks / Trade-offs

- Existing identity detection may classify short meaningful prose too broadly; tests must distinguish exact identity variants from grounded descriptive sentences.
- Concision can remove useful context if evidence selection is weak; keep complete canonical evidence available to the existing writer and verify representative rewrites against their source facts.
- Relevance ranking must use already-available claims/skills/context and deterministic fallback, not new model calls or mandatory nonempty-match gates.
- Explicit A4 settings can change page-fit outcomes and require fresh render proofs; old proofs remain historical, not reusable for changed renderer identity. The myCVs converter is mandatory for the `mycvs_v1` strategy, so an unavailable or unpinned converter blocks PDF acceptance rather than changing renderer identity.
- Real-data records may lack Focus, GPA, thesis, or clarifier evidence. Omission plus diagnostics remains valid; no synthetic content is added.

## Review-derived decisions

- Treat the converter/manifest checksum discrepancy as a confirmed repository-state mismatch: synchronize the release manifest with the bundled converter in the same change and add a test that hashes the actual converter and stylesheet against the manifest. Do not hard-code a perpetually fixed checksum in the test.
- Render education `Relevant subjects`, `GPA` (including grading scale), and `Thesis` with explicit line boundaries from structured fields in both compatibility and composition serializers. Boundaries must survive normalization and the Pandoc/HTML renderer; do not rely on trailing Markdown spaces or PDF-only keyword heuristics.
- Reuse one conservative, presentation-only terminology resolver across tags, skills, and certificate Focus. Prefer approved explicit display labels, then curated technical names and safe token casing; preserve unknown or intentional mixed casing and never mutate canonical source values.
- Keep official employer and role identity canonical. A generated clarifier is optional and usable only when support references resolve to authorized evidence from that role AND that evidence substantively supports every material part of the wording; omit partially or wholly unsupported clarifiers without failing the CV.
- Certificate Focus may use only explicit canonical topics and already-admitted, typed evidence linked to that certificate. Rank/deduplicate relevant topics, cap at six, allow fewer than three when evidence is sparse, and never infer topics from names or generic details.
- Suppress exact or conservatively normalized Project-description duplicates of bullets deterministically. Treat semantic redundancy and repetition of necessary technical terms across tags/narrative as advisory writer/checklist concerns; do not add a semantic similarity gate.
- Keep a complete-evidence fixture for checklist-oriented presentation and a sparse-evidence fixture for factual-integrity degradation. Neither fixture alone proves production one-page acceptance.
- Use `config/policy/cv.yaml` `cv.composition.skills.max_items: 20` as configured display ceiling; do not infer a 10-item limit or require a minimum. The referenced `fitcv_required_output_policy_checklist.md` was absent from the reviewed snapshot; do not cite it as authority unless it is restored and reconciled.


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


## Corrective implementation boundaries (2026-12-03)

- Keep per-claim evidence references adjacent to claim text through writer budgeting, parsing, merge, and validation; validate supported meaning with existing grounded evidence, not token overlap as a substitute for factual support.
- Ask the existing writer for an optional role-specific clarifier when authorized evidence supports one. The prompt, response schema, composition, and compatibility/composition serializers must share that contract and leave official titles unchanged.
- Normalize recognized project-tag display names before deduplication and selection caps; preserve unknown casing and full canonical stack.
- Read certificate Focus from schema-valid canonical records and admitted certificate-linked typed evidence. Accumulate sources before ranking/capping; deduplicating the same credential must not drop supported topics.
- Verify through production-path tests. Do not treat isolated normalizer/projection helper tests as proof of end-to-end behavior.

## Decisions from pinned OpenSpec review (2026-12-03)

- Resolve narrative language by explicit user/application request, then explicit application-language requirement in the JD, then detectable primary substantive JD language, then deterministic English fallback. Do not start a translation/detection provider stage. If signals conflict, first applicable precedence wins; preserve official names and recognized terms.
- Accept localized rewrites only when selected factual claims remain grounded. Locale-equivalent metrics must match numeric value, unit, scale, currency, direction, and material qualifiers; punctuation removal alone is invalid. If no verified localized composition or same-language grounded fallback exists, omit optional content with item diagnostic; required content follows existing item-level failure policy.
- Evidence selection may omit less relevant claims. Every retained claim must remain materially accurate and supported; combined bullets retain support for each claim and never merge unrelated metrics into a misleading composite.
- Cross-language ranking uses controlled equivalent German/English fixture pairs; relevant evidence must remain eligible and outrank clearly irrelevant evidence, not receive identical cross-language scores.
- Use task 8.7 as final production acceptance exercise. Tasks 4.2 and 5.4 are linked obligations, not separate proof paths. Reuse artifacts only when input/profile identity, implementation revision, Markdown checksum, pinned renderer identity, PDF checksum, measured A4 geometry/page count, and checklist outcome remain applicable. Keep fixture acceptance distinct from item-failure-isolation proof.
- Section 7 records baseline completed behavior. Section 8 must reproduce additional production defects and add non-overlapping regression coverage rather than repeat completed work.

## Review update (2026-12-04, pinned to `7e93afa`)

Treat the attached review as identified residual risks, not proof that its illustrative output recurs at the pinned revision. Extend the existing writer/composition path:

- Give the writer the authorized evidence pool independently of display budgets; budgets constrain emitted content, not selectable support.
- Let writer choose and order supported role claims, concise functional clarifiers, Project tags, certificate Focus topics, and authorized Skills. Return stable evidence/concept references; host keeps official identities and final structure.
- Verify retained claim facts and material metrics against cited same-record evidence. Permit accurate compression that omits irrelevant metrics; do not treat citation validity, equal numbers, or lexical overlap as semantic proof. Preserve item-scoped omission/failure behavior for unsupported claims without making editorial preferences new rejection gates.
- Build the existing writer brief from substantive JD context, recruiter priorities, authorized evidence, authoritative editorial policy, and a style/structure example. The example is not evidence.
- Normalize ordinary descriptive labels contextually while preserving recognized technical spelling, acronyms, intentional casing, and source values.
- Reproduce defects with schema-valid production-path fixtures before claiming fixes. Final acceptance remains task 8.7 and requires matching English/German artifacts, pinned renderer, one-page A4 proof, and full checklist; do not infer acceptance from helper tests or a prior revision.

No new agent, provider stage, scoring service, parallel policy, canonical-profile mutation, mandatory optional-field gate, or whole-document regeneration loop.


## Review update (pinned to `5ce4778d`, 2026-12-04)

Treat the new review as static evidence of contract inconsistencies, not proof its illustrative CV came from this revision. Implementation stays inside existing writer, canonical evidence, content-plan, composition, validator, replay, and renderer boundaries.

- **Writer-to-merge evidence:** one full authorized evidence inventory feeds writer selection and merge-side resolution; display caps apply after selection. Preserve original evidence text and references through final trimming.
- **Selections and acceptance:** resolve Focus against complete authorized inventory, allow relevant subsets, and keep grounded fallback. Preserve writer ordering for Skills and relevant authorized tags. Final validation checks structure and material facts, not exhaustive canonical wording/counts.
- **Grounding:** lexical overlap and matching numeric tokens are not entailment. Retained claims keep cited evidence associations and preserve subject/action/scope/object/quantity/outcome relationships. Deterministic limits use existing item-level handling; editorial preferences remain guidance.
- **Language and relevance:** resolve application language from actual instructions or primary JD prose; carry it across composition and presentation. Add project capability and curriculum evidence to current relevance inputs. Keep examples style-only.
- **Reuse:** validate generation/composition/presentation fingerprints at affected artifact boundaries; retain compatible upstream evidence.

No new provider, translation stage, semantic scoring service, broad validator gate, or whole-document retry. Final bilingual production proof remains task 8.7.

## Review update (pinned to `f363387a`, 2026-12-04)

The latest review narrows previously completed claims and adds these implementation decisions:

- **Constructive recovery:** apply language and writer-record handling consistently to matched and unmatched canonical records. When all proposed content for a substantive Experience or Project item is unusable, recover supported localized content through existing composition/item-repair behavior where available. Never silently turn a record with source achievements into an apparently complete identity-only record. If safe localized recovery is unavailable, retain item-scoped omission/incompleteness diagnostics; do not add a whole-CV rejection rule or another provider stage.
- **One application language:** resolve language from explicit application instructions or primary substantive JD language, not language-proficiency requirements. Apply it to narrative fallbacks, project descriptions, education details, skill labels, certificate topics, section headings, and dates. Preserve official identities and recognized technical terms. Language detection remains diagnostic evidence, not permission to delete or silently admit prose.
- **Skills identity and presentation:** authorize and select canonical capability identities independently from localized/display labels. Resolve writer labels to authorized identities before rendering. Recover relevant authorized alternatives only when selection resolution—not an intentional editorial omission—caused unexpected sparsity. Display limits are ceilings; no minimum count.
- **Requirement decomposition:** preserve original JD requirement text and provenance while representing separable concepts and shared proficiency qualifiers independently. Keep language requirements (including written/oral qualifiers) out of technical-skill identities. Assess constituents independently and aggregate without treating one constituent as full coverage of a compound requirement.
- **Grounding and references:** derive functional qualifiers from the complete same-role authorized evidence inventory, allowing supported cross-language abstraction without lexical intersection. Use one normalized identity for duplicate detection and evidence lookup; retain only resolved, applicable references on accepted output, while keeping proposed references in diagnostics as needed.
- **Writer brief and tags:** complete the existing writer request with substantive JD context, available recruiter priorities, authorized evidence, editorial policy, and a style-only example. Clarify that the writer may choose project tags. Prefer distinct supported capabilities and protect known technical terms without semantic-scoring infrastructure.
- **Audit and reuse:** distinguish authorized candidates, writer proposals, accepted composition, displayed output, and omissions/reasons. Include request/schema, composition, normalization, and presentation behavior in the appropriate compatibility identities; invalidate incompatible descendants while preserving reusable upstream analysis/evidence.
- **Focus:** keep the implemented fallback. Verify actual curriculum inputs and diagnose missing curriculum for a retained certificate even when writer supplied no selection; never invent topics and never turn this diagnostic into a rejection gate.

These are contract and regression obligations, not claims that the illustrative CV came from the pinned revision. Existing architecture, item-level failure isolation, and task 8.7 acceptance authority remain unchanged. No translation stage, extra provider call, semantic scoring service, arbitrary lexical threshold, minimum-content gate, or whole-document regeneration loop.


## Approved implementation decisions (2026-12-04, review pinned to `6c1578a9`)

- **One render-proof authority:** Add a shared pure verification operation returning `verified`, a stable reason code, and sanitized evidence. Reject missing/incomplete proof, Markdown hash mismatch, absent PDF bytes, PDF hash mismatch, renderer identity mismatch, and failed render, page-fit, geometry, expected-text, or visibility checks distinctly. Metadata alone never proves a PDF. Worker persistence, pipeline persistence, final artifact acceptance, and evidence envelopes consume the same result rather than reproducing checks.
- **Bounded proof evidence:** Preserve only safe fields needed for diagnosis and replay: proof contract and renderer identity, content/template/config fingerprints, PDF checksum and byte presence/length, diagnostic codes, page count/geometry, visibility/check outcomes, and artifact IDs. Never persist raw prompts, responses, CV/JD content, or secrets in diagnostics.
- **Attempt lineage:** Keep writer invocation, transport retry, saved-output replay, deterministic composition/trim, and render attempt as separate event kinds. Record attempt number/kind, retry reason, validation outcome, and applicable rule IDs without conflating them into one retry count.
- **Render-only retry:** Reuse the current artifact recovery boundary. Accept only persisted, content-valid Markdown paired with matching structured content; pass exact bytes/checksum to rendering; persist the resulting proof against the same source artifact; assert provider invocation count remains zero. If source content/identity is unavailable or mismatched, stop with a typed diagnostic rather than regenerating.
- **Composition:** Retain factual identity, subject/action/scope/quantity/outcome relationships and authorized evidence links. Remove lexical subset containment as decisive proof of meaning. Permit supported paraphrase, compression, and localization; do not infer facts or introduce stylistic content gates.
- **Independent investigations:** Fix prompt-context tests and the incompatible 4,000-character customization limit at their owning boundaries. Investigate the separate database-schema failure independently; do not combine persistence/schema conclusions with renderer diagnosis.
- **Acceptance:** Inspect actual managed renderer diagnostics before changing converter, stylesheet, or runtime environment. Run final English and German production acceptance separately under task 8.7 with matching revision/input/artifact identities, pinned renderer, actual one-page A4 geometry, hashes, and full checklist.


## Review refinement (pinned to `4d144f609c8cda88fbbd4a33b7e9e331226210a7`, 2026-12-04)

- The verifier consumes expected content and renderer identities plus required page geometry from trusted existing configuration; proof metadata cannot self-assert these requirements. Normalize untrusted proof values once and use that result for both acceptance and evidence projections.
- Read PDF bytes from authoritative persisted artifact storage once at acceptance-event boundaries. Build every diagnostic view from the same privacy-safe projection; telemetry failures stay isolated from content acceptance.
- Derive failed validation rule identifiers through the existing extraction helper, and calculate provider effort only from actual provider invocations, not replay, local repair/trim, or render events.
- Detect meaningful achievement loss at record scope using authorized evidence and item diagnostics. Keep project description purpose/value distinct from achievement bullets; do not add mandatory bullet counts or hard word-count checks.
- Review is static and cannot establish artifact provenance or renderer root cause. Task 8.7 remains production acceptance authority.

## Architecture-option review and disposition (2026-12-04, current HEAD `dac8a88`)

Reviewed the attached “Prompt-First Multi-Agent CV Generation” recommendation against the current checkout. Its stated baseline `1b6aae0` is dated 2026-11-26 and is not an ancestor of current HEAD `dac8a88`, so its repository findings are not assumed current. The checkout already has separate CV analysis/generation boundaries, persisted/reusable artifacts, structured composition, deterministic Markdown serialization, validation, and render-proof acceptance (`src/fitcv/pipeline.py`, `src/fitcv/agentic_cv_generation.py`, `src/fitcv/cv_generator.py`). The active content-projection change remains responsible for incumbent-path quality and acceptance work.

The requested LangGraph architecture is an optional full-scale candidate, not an immediate replacement and not a reduced validator-only experiment. Build the three-agent, Markdown-native workflow under the exact structure in the architecture proposal, run it in an isolated opt-in evaluation path, and compare it with incumbent under frozen inputs and predeclared gates. If every gate passes, replace incumbent CV-analysis/generation orchestration through compatibility-preserving cutover; if any gate fails or evidence is incomplete, keep incumbent active. The new OpenSpec change `evaluate-prompt-first-cv-orchestration` owns that work. Do not fold its graph, agents, or prompts into this existing content-projection scope or simplify its architecture.

The design targets a real open risk: current task 13.1 does not yet have a reusable claim-to-evidence semantic grounding check. The independent Validator can address that risk, but its quality, failure behavior, provider cost, latency, and usefulness must be measured as part of the full workflow—not assumed from the architecture recommendation.

**Evidence limit:** No live benchmark was run in this review. The latest recorded 2026-12-04 probe under task 8.7 did not establish the required fresh German+English acceptance pair. Six managed Markdown artifacts remained `pdf_failed` after isolated-browser setup failed; matching one-page A4 rerenders were diagnostic-only and were not inserted into managed records. This is an incumbent acceptance/evidence gap, not evidence for or against the candidate architecture.
