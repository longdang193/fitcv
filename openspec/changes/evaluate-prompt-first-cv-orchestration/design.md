# Design

## Context

The current production path separates ranking, CV analysis, generation, repair, persistence, and PDF acceptance. The two read-only reviews of `9cc7b20bbb21765f6c17b70fc666cce53b93f90d` found that the candidate graph exists but is not yet a complete canonical generation path. Treat source and tests as authoritative while implementing; retain the captured review outputs as input evidence, not proof of correctness.

Build the full LangGraph-based, multi-agent, Markdown-native architecture as an opt-in workflow first. Keep incumbent as default while exercising the new path through real FitCV jobs. Replace incumbent only after functional, factual-integrity, artifact, and operational verification shows the new path works; this is neither a reduced prototype nor a permanent parallel production path.

## Goals / Non-Goals

**Goals:** Implement all three agents and versioned prompts; deterministic graph routing and bounded same-Composer revision; Markdown-native artifacts; existing runtime and ranking integration; opt-in real-job testing; persistence/resume/error behavior; conditional single-path replacement with rollback.

**Non-Goals:** A supervisor LLM, agents for individual CV sections, another RAG system, an open-ended agent conversation, a second retry framework, or changes to job discovery and ranking policy.

## Decisions

### Module and ownership structure

Follow the requested source layout. `NEW` marks planned workflow/prompt files; `REUSE` marks existing production boundaries to retain; `INTEGRATE` marks existing boundaries that will receive the graph adapter.

```text
src/fitcv/
├── cv_workflow/                         # NEW
│   ├── graph.py                          # LangGraph construction, nodes, routing
│   ├── state.py                          # Minimal shared graph state and identities
│   ├── researcher.py                     # Job/company research agent
│   ├── composer.py                       # Holistic Markdown author and reviser
│   ├── validator.py                      # Independent semantic CV validator
│   └── checks.py                         # Lightweight deterministic checks
├── prompts/                              # existing directory
│   ├── job_review_v1.md                  # NEW, versioned researcher prompt
│   ├── cv_compose_v1.md                  # NEW, versioned composer prompt
│   └── cv_validate_v1.md                 # NEW, versioned validator prompt
├── llm_runtime.py                        # REUSE, provider routing and invocation
├── ranking.py                            # REUSE, existing ranking behavior
└── pipeline.py                           # INTEGRATE, explicit test/production routing
```

Add and lock a compatible LangGraph dependency in `pyproject.toml` and `uv.lock`; keep the current Python floor. Reuse Pydantic for the small validator verdict contract only. Represent the complete CV as Markdown, not a nested Pydantic schema.

### Graph topology and shared state

Use deterministic LangGraph nodes and conditional edges. The existing pipeline evidence-selection boundary owns selection; it must balance job relevance with evidence density, meaning credible supported detail useful for expressing material achievement dimensions. Composer consumes that selection and does not create a second retriever.

```text
input
  -> researcher
  -> composer
  -> checks
  -> validator
       PASS ----------------------> accept Markdown -> existing PDF acceptance
       REVISE and budget remains -> composer -> checks -> validator
       REVIEW_REQUIRED / exhausted / unsafe error -> preserve draft, review required
```

The revision edge targets the same Composer node, not a fourth agent. The Validator receives the exact current draft after every revision and independently sees the original JD, canonical candidate profile, pipeline-selected job-specific evidence, evidence-selection summary, requirement coverage/gaps, source provenance, template/checklist, and deterministic-check results. Composer receives that same selected evidence and gap context. Researcher output may inform composition but cannot authorize candidate facts. Use minimal shared state: input/job identity, source identities, JD content and source URL/label, ranking metadata, original profile and selected evidence references, `job_review.md`, current `cv.md`, deterministic results, validator verdict/corrections, revision count/budget, and lifecycle/artifact identity. Keep candidate evidence out of general telemetry.

### Agent and prompt contracts

- **Researcher:** Produce `job_review.md` with role/seniority, priorities, skills and terms, employment/eligibility and internship classification, verified company/application channels, citations, and explicit uncertainty. Use only explicitly configured, available research tools; scope calls to the current job/company research, retain source references, and enforce existing runtime timeouts and retry limits. Never assume hidden web access. If supplemental research fails but original JD is usable, continue with a warning; if no usable JD exists, block that job item without invention.
- **Composer:** Perform holistic requirement analysis, prioritization, use pipeline-selected evidence, gap analysis, ATS optimization, section balance, drafting, and self-review within one agent. Produce only the complete Markdown CV. Use canonical facts and evidence; preserve title history; include each material relevant achievement dimension supported by evidence; omit only unsupported details; treat fit/ranking as advisory; follow template/checklist and concise one-page intent without a hard word-count rejection gate. For revision, receive the existing draft and required corrections, recover cited omitted evidence, preserve unaffected acceptable content, correct defects, and review for regressions.
- **Validator:** Independently compare the draft with the original JD, candidate evidence, and template to assess factual integrity, relevance, achievements, ATS discoverability, readability, and compliance. For each material achievement, check contribution, evidence/scale, method/tool, and impact; distinguish unsupported dimensions from supported details omitted in composition. Corrections cite the affected draft excerpt and available source detail. Return only a minimal typed verdict: `PASS`, `REVISE`, or `REVIEW_REQUIRED`, corrections, and warnings. Separate material defects from subjective suggestions and candidate gaps; do not rewrite the CV.
- **Deterministic checks:** Check non-empty Markdown, required Markdown/template sections, prohibited placeholders or audit metadata, and machine-verifiable constraints before semantic validation. Supply configured mandatory sections to the check; do not make unsupported optional sections mandatory. Keep existing renderer proof, page-fit, identity, and PDF-byte checks authoritative after content acceptance.

Keep prompts in the existing `src/fitcv/prompts/templates/` location and include prompt version/checksum in compatibility identities. Validate verdict enum and correction requirements inside the existing LLM response-validation/retry boundary so malformed output does not consume editorial revision budget. Composer revision input includes both deterministic check errors and Validator corrections. Merge/deduplicate warnings across graph nodes and persist final corrections, check errors, source provenance, and research degradation warnings. Do not introduce a supervisor, section agents, a broad CV JSON schema, or hidden web access.

### Markdown and compatibility boundary

Within the new workflow, `job_review.md` and `cv.md` are canonical content artifacts. Persist completed node output before downstream nodes can fail, using the existing durable artifact store and LangGraph checkpointer only for resume state not already covered. Keep only structured fields needed at machine boundaries. The workflow must not reconstruct or validate the complete legacy CV schema as a prerequisite for persistence, content acceptance, display, or PDF rendering. Add only adapters demonstrated necessary by real consumers; adapters may derive consumer-specific views but cannot establish a second authoritative CV representation. Render and identify artifacts from the exact accepted Markdown bytes and existing renderer configuration. Bind reuse to normalized job ID/title/description, profile and selected evidence, prompt content, relevant configuration/required sections, resolved model route, and renderer identity when PDF proof is reused. Reuse only integrity-valid artifacts whose stored terminal outcome permits reuse; require matching Markdown checksum and valid PDF proof for accepted-render reuse. Preserve historic structured, Markdown, ranking, and PDF artifacts read-only and readable.

### Validation, revision, and technical retry ownership

The orchestrator owns final routing; Validator supplies an independent semantic recommendation. Deterministic mandatory checks cannot be overridden by Validator PASS. Accept only when mandatory checks pass and Validator returns PASS without a material correction. Use validated `cv.workflow.max_rounds` as the maximum total Composer-Validator rounds, including initial composition, default three. Stop on valid acceptance; technical retries do not consume rounds. After each REVISE, the same Composer addresses defects and recovers important omitted evidence cited by Validator, then checks and validation run again. Route unresolved uncertainty, contradictory outcomes, unsafe output, or exhausted revision budget to review-required; never silently accept. Subjective suggestions and candidate qualification gaps are advisory unless they create a material accuracy or usability defect. Technical timeouts, provider errors, and transient node failures use existing runtime retry and item-level failure/resume mechanisms; they do not consume editorial revision budget.

### Persistence and checkpoint ownership

Explicitly authorized improvement/regeneration bypasses reuse of the compatible terminal CV and verdict, but retains compatible research, candidate evidence preparation, and other successful upstream intermediates when safe. The request must arrive through an existing authorized lifecycle boundary; do not infer regeneration intent from changed text or add a new orchestration layer.

Reuse existing durable artifact and lifecycle persistence as the source of truth. Wire the already-supported LangGraph checkpointer only for graph execution resume where existing mechanisms do not cover it; do not duplicate artifact persistence or create parallel lifecycle truth. Keep checkpoints per job and fingerprint, and privacy-minimal. Persist Researcher and Composer output before Validator execution. A technical failure after successful nodes must resume without repeating their LLM calls; a failed item must not rerun or alter successful siblings.

### Optional testing and conditional cutover

Semantic regression tests must exercise the actual rendered Composer and Validator prompts and controlled draft/revision outputs against synthetic evidence fixtures. Cover inclusion of supported achievement dimensions, sparse-but-truthful evidence, omission detection with excerpt/source detail, revision recovery, and no fabricated metrics. Keep these focused regression tests; do not create a benchmark harness.

Expose `cv.workflow.mode` with `incumbent` as default, `test` as isolated opt-in, and `production` as the selected LangGraph-only path. Legacy `cv.workflow.enabled: true` maps to `test`. Test mode writes separate candidate artifacts and then leaves incumbent generation untouched. Production mode adapts LangGraph outcomes to existing pipeline settlement and never invokes incumbent generation as a shadow second path. Reuse existing candidate analysis/evidence, LLM runtime, pipeline lifecycle, CV-version persistence, and native PDF renderer. Markdown content acceptance and PDF acceptance remain distinct; canonical end-to-end status cannot report success when PDF is missing or rejected. Use representative real FitCV jobs with normal evidence, model/runtime, template, and rendering paths; inspect outputs against the approved editorial and factual-integrity checklist. Record enough input, prompt, model, and artifact identity to reproduce observed defects and outcomes. This is functional verification, not a frozen-corpus benchmark or formal promotion framework. Cost/latency measurement is diagnostic, not a cutover gate unless real operational evidence identifies a blocking problem.

If end-to-end testing demonstrates usable, factually grounded output and correct integration with persistence, resume, rendering, and failure isolation, switch the production entry point to LangGraph. Preserve ranking, canonical evidence, artifact history, and rollback. Retire only overlapping legacy analysis/generation orchestration after cutover verification. If tests expose material defects, keep incumbent active and fix the opt-in workflow before reconsidering cutover.

### Migration and rollback sequence

1. Add dependency and full graph without changing default production route.
2. Test direct agent boundaries, deterministic routing, factual safeguards, and revision/retry separation.
3. Run opt-in real jobs through FitCV entry points; inspect Markdown and rendered artifacts and correct demonstrated defects.
4. On successful verification, switch production routing to LangGraph and preserve upstream ranking and existing persistence/artifact contracts.
5. Verify resume, sibling isolation, historical reads, PDF/page-fit proof, and rollback; then remove obsolete overlapping orchestration and stale configuration. Do not rewrite historical artifacts.

## Independent Review Reconciliation

### Achievement-quality review reconciliation — 2026-12-05

Two requested model captures of the pinned OpenSpec revision identified convergent gaps: evidence density was not required at the existing selection boundary; terminal CV reuse lacked an authorized improvement exception; the three-round total contradicted an earlier one-revision design sentence; semantic omission-recovery tests and explicit PDF acceptance tasks were underspecified. Reconcile those points within the existing graph and boundaries. Keep prompts evidence-conditional, technical retries separate, upstream reuse intact, and production cutover blocked until real-output and PDF proof pass. Captured responses remain review evidence, not implementation proof.

### Markdown-native composition review — 2026-12-05

A separate review of the Markdown-native workflow identified prompt-contract and validation gaps: heading lists did not convey the actual myCVs presentation, selected evidence/context could remain only in graph state, the Markdown checker could reject frontmatter-bearing CVs, and revision feedback/tests did not prove the rendered request carried required information. Address these within the existing three-agent design: use one shared source for the presentation reference and editorial checklist; interpolate the existing state fields into the correct versioned prompts; make deterministic parsing frontmatter-aware; and test rendered requests. Do not add agents, schemas, evaluation frameworks, or revision loops. This follow-up does not clear production cutover; existing real-job and PDF-proof blockers remain.

Two read-only reviews were captured on 2026-12-05 against GitHub revision `9cc7b20bbb21765f6c17b70fc666cce53b93f90d`: GPT-5.6-Sol (High) and GPT-6.2 (High). Their convergent findings are reflected in tasks 1.2–1.6 and 2.1–2.4: explicitly pass selected evidence and source provenance; enforce required sections and typed Validator/revision contracts; preserve warnings and corrections; persist successful node outputs; bind reuse to output-affecting identities and artifact integrity; and integrate exact Markdown plus separate PDF status into canonical FitCV persistence.

The reviews differed on whether incumbent generation running after the LangGraph test was itself a defect. GPT-6.2 treated it as a blocker to end-to-end operation; GPT-5.6-Sol recognized it as intentional isolation for an optional experiment. Reconcile this by preserving isolated test mode and incumbent default until verification succeeds, while requiring production mode to select LangGraph as the sole orchestration path after the cutover criteria pass. Do not keep permanent shadow generation.

Both reviews support the existing three-agent graph and bounded revision design. They do not justify a supervisor agent, extra orchestration layer, frozen evaluation corpus, or formal promotion framework. Current real-data evidence does not clear the cutover gate: only one job was exercised in the latest FitCV-entry probe, the canonical PDF proof is incomplete, and independent job-source attribution remains unverified. Keep tasks 3.1, 3.3, and 3.4 open; keep incumbent as default.

### Markdown prompt-contract implementation

- Store the shared runtime assets at `src/fitcv/prompts/templates/mycvs_v1_reference.md` and `src/fitcv/prompts/templates/mycvs_v1_checklist.md`; derive the checklist from the attached Appendix A, excluding its chat-output wrapper and adapting functional qualifiers, certificate `Focus:`, and proficiency labels as specified in the review.
- Resolve both files from the installed package path, load one shared resource mapping per workflow build, interpolate it into both Composer and Validator, and include both file hashes in workflow identity so edits invalidate cached outputs.
- Package `src/fitcv/prompts/templates/*.md` in distributions. Keep versioned role wrappers thin; retain actual request construction and provider/runtime contracts.
- Parse YAML frontmatter before checking title, headings, and placeholders. Check only Markdown body for those requirements; malformed, unterminated, or non-mapping frontmatter fails closed. Do not normalize or mutate persisted Markdown.
- Test `LlmTaskRequest.prompt` after normal rendering with distinctive synthetic context, including revision requests; test valid/malformed frontmatter and body-only title/headings. Do not mock `_invoke_agent` for this proof.
- Keep 1A completion separate from the real-job/PDF acceptance gate. Production cutover remains blocked until task 3.1 and all task 3.3 prerequisites pass.

## Risks / Trade-offs

- **Independent validator misses or hallucinates defects** -> provide original sources, require evidence excerpts for material claims, keep deterministic checks, fail closed on malformed/timeout verdicts, and include seeded positive/negative cases in evaluation.
- **More provider calls increase latency and cost** -> reuse existing runtime budgets/retries, bound research and editorial revision, and measure actual behavior during real-job verification; add stricter gates only if observed operational issues warrant them.
- **Graph checkpoint state exposes candidate data or reuses stale work** -> minimize state, keep secrets and evidence out of telemetry, namespace checkpoints, and fingerprint source, model, prompt, template, and policy identities.
- **Markdown-native output breaks existing consumers** -> use thin boundary adapters, keep exact Markdown bytes authoritative, test persistence/UI/PDF compatibility, and preserve historic artifacts unchanged.
- **Observed quality differences have multiple causes** -> use comparable real-job inputs and record relevant model, prompt, template, and source identities; investigate concrete defects without adding a permanent evaluation framework.
- **A limited real-job sample misses a defect** -> retain incumbent until representative end-to-end checks cover factual integrity, Markdown usability, rendering, resume, and failure isolation; expand testing when observed risk warrants it.

## Migration Plan

The workflow remains opt-in until practical end-to-end verification succeeds. A failed verification leaves incumbent as default and the candidate isolated for fixes. A successful verification allows a single-path cutover, preserving ranking, evidence, persistence, and historical artifacts. Prove rollback before removing obsolete orchestration; never rewrite history as part of cutover.

## Open Questions

No open design questions. Prompt placement, resource loading, packaging, prompt identity, and body-only frontmatter checks are specified above.


### Achievement quality and bounded revision budget

The shared Composer and Validator contract SHALL require the Composer to include every material, relevant achievement dimension supported by verified evidence: contribution, evidence or scale, method or tool, and business or technical impact. Omit only unsupported dimensions or detail that would mislead or duplicate content. Concision is not a reason to omit supported substance; sparse evidence is not a defect when no support exists. Never invent metrics or outcomes.

Validator compares each relevant original evidence passage with the draft across those dimensions. It distinguishes unavailable information from a supported dimension omitted during composition. Each material omission correction cites the affected draft excerpt and the supporting source detail. Revision must fix identified defects and recover supported omitted evidence while preserving unaffected truthful content.

Use validated `cv.workflow.max_rounds` as the maximum total Composer-Validator rounds, including initial composition; default to three. Stop on valid acceptance. Technical provider/parse retries remain outside this budget. Mandatory deterministic errors take precedence over semantic verdicts. `PASS` with corrections and `REVISE` without corrections are contradictory responses handled by the existing bounded response-validation retry; exhausted technical retries produce a technical failure, not acceptance. On editorial round exhaustion, retain the latest draft and feedback and route to review-required. Include effective round configuration in reuse identity where it can change output. Keep one Composer and one independent Validator; no benchmark framework or additional agent.
