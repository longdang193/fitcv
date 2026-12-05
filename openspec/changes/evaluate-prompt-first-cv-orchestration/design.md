# Design

## Context

The current production path already separates ranking, CV analysis, generation, repair, persistence, and PDF acceptance. Current source evidence includes `src/fitcv/pipeline.py`, `src/fitcv/agentic_cv_analysis.py`, `src/fitcv/agentic_cv_generation.py`, `src/fitcv/cv_generator.py`, and `src/fitcv/llm_runtime.py`. The attached architecture was reviewed against commit `1b6aae0` from 2026-11-26; current HEAD `dac8a88` is not its descendant. Revalidate implementation assumptions at execution time.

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
└── pipeline.py                           # INTEGRATE, opt-in experiment then cutover
```

Add and lock a compatible LangGraph dependency in `pyproject.toml` and `uv.lock`; keep the current Python floor. Reuse Pydantic for the small validator verdict contract only. Represent the complete CV as Markdown, not a nested Pydantic schema.

### Graph topology and shared state

Use deterministic LangGraph nodes and conditional edges:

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

The revision edge targets the same Composer node, not a fourth agent. The Validator receives the exact current draft after every revision and independently sees the original JD, canonical candidate profile, original evidence, template/checklist, and deterministic-check results. Researcher output may inform composition but cannot authorize candidate facts. Use minimal shared state: input/job identity, source identities, JD content, ranking metadata, original profile/evidence references, `job_review.md`, current `cv.md`, deterministic results, validator verdict/corrections, revision count/budget, and lifecycle/artifact identity. Keep candidate evidence out of general telemetry.

### Agent and prompt contracts

- **Researcher:** Produce `job_review.md` with role/seniority, priorities, skills and terms, employment/eligibility and internship classification, verified company/application channels, citations, and explicit uncertainty. Use only explicitly configured, available research tools; scope calls to the current job/company research, retain source references, and enforce existing runtime timeouts and retry limits. Never assume hidden web access. If supplemental research fails but original JD is usable, continue with a warning; if no usable JD exists, block that job item without invention.
- **Composer:** Perform holistic requirement analysis, prioritization, evidence selection, gap analysis, ATS optimization, section balance, drafting, and self-review within one agent. Produce only the complete Markdown CV. Use canonical facts and evidence; preserve title history; omit unsupported details; treat fit/ranking as advisory; follow template/checklist and concise one-page intent without a hard word-count rejection gate. For revision, receive the existing draft and required corrections, preserve acceptable content, correct defects, and review for regressions.
- **Validator:** Independently assess factual integrity, JD relevance, achievements, ATS discoverability, recruiter readability, and template compliance. Return only a minimal typed verdict: `PASS`, `REVISE`, or `REVIEW_REQUIRED`, required corrections, and warnings. Separate material defects from subjective suggestions and candidate gaps; do not rewrite the CV.
- **Deterministic checks:** Check required Markdown/template structure, prohibited placeholders or audit metadata, and machine-verifiable constraints before semantic validation. Keep existing renderer proof, page-fit, identity, and PDF-byte checks authoritative after content acceptance.

Keep prompts in the exact requested `src/fitcv/prompts/templates/` location and include prompt version/checksum in compatibility identities. Do not introduce a supervisor, section agents, a broad CV JSON schema, or hidden web access.

### Markdown and compatibility boundary

Within the new workflow, `job_review.md` and `cv.md` are canonical content artifacts. Keep only structured fields needed at machine boundaries. The workflow must not reconstruct or validate the complete legacy CV schema as a prerequisite for persistence, content acceptance, display, or PDF rendering. Add only adapters demonstrated necessary by real consumers; adapters may derive consumer-specific views but cannot establish a second authoritative CV representation. Render and identify artifacts from the exact accepted Markdown bytes and existing renderer configuration. Preserve historic structured, Markdown, ranking, and PDF artifacts read-only and readable.

### Validation, revision, and technical retry ownership

The orchestrator owns final routing; Validator supplies an independent semantic recommendation. Deterministic mandatory checks cannot be overridden by Validator PASS. Accept only when mandatory checks pass and Validator returns PASS without a material correction. Route a correctable material defect to the same Composer for at most one automatic editorial revision by default, then re-run checks and validation. Route unresolved uncertainty, contradictory outcomes, unsafe output, or exhausted revision budget to review-required; never silently accept. Subjective suggestions and candidate qualification gaps are advisory unless they create a material accuracy or usability defect. Technical timeouts, provider errors, and transient node failures use existing runtime retry and item-level failure/resume mechanisms; they do not consume editorial revision budget.

### Persistence and checkpoint ownership

Reuse existing durable artifact and lifecycle persistence as the source of truth. Use LangGraph checkpointing only for graph execution resume where existing mechanisms do not cover it; do not duplicate artifact persistence or create parallel lifecycle truth. Keep checkpoints per job, identity-scoped, and privacy-minimal. A failed item must not rerun or alter successful siblings.

### Optional testing and conditional cutover

Expose an explicit internal opt-in selector. Testing must not mutate managed incumbent CV outputs or checkpoint/retry state. Use representative real FitCV jobs with normal candidate evidence, model/runtime, template, and rendering paths; inspect outputs against the approved editorial and factual-integrity checklist. Record enough input, prompt, model, and artifact identity to reproduce observed defects and outcomes. This is functional verification, not a frozen-corpus benchmark or formal promotion framework. Cost/latency measurement is diagnostic, not a cutover gate unless real operational evidence identifies a blocking problem.

If end-to-end testing demonstrates usable, factually grounded output and correct integration with persistence, resume, rendering, and failure isolation, switch the production entry point to LangGraph. Preserve ranking, canonical evidence, artifact history, and rollback. Retire only overlapping legacy analysis/generation orchestration after cutover verification. If tests expose material defects, keep incumbent active and fix the opt-in workflow before reconsidering cutover.

### Migration and rollback sequence

1. Add dependency and full graph without changing default production route.
2. Test direct agent boundaries, deterministic routing, factual safeguards, and revision/retry separation.
3. Run opt-in real jobs through FitCV entry points; inspect Markdown and rendered artifacts and correct demonstrated defects.
4. On successful verification, switch production routing to LangGraph and preserve upstream ranking and existing persistence/artifact contracts.
5. Verify resume, sibling isolation, historical reads, PDF/page-fit proof, and rollback; then remove obsolete overlapping orchestration and stale configuration. Do not rewrite historical artifacts.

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

None block planning. Confirm exact prompt placement against current repository conventions during implementation; keep prompts versioned and identity-bearing.
