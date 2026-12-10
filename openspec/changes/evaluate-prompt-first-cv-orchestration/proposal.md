# Proposal

## Why

Build the approved full LangGraph-based, multi-agent, Markdown-native CV workflow as an opt-in path. Test it through real FitCV jobs; replace incumbent CV-analysis/generation orchestration only after the new path works and its outputs and operational behavior pass practical verification.

## What Changes

- Add a full opt-in LangGraph workflow with three specialized agents: Job Researcher, holistic Markdown CV Composer, and independent CV Validator, plus lightweight deterministic checks and deterministic graph routing.
- Keep `job_review.md` and `cv.md` as canonical Markdown artifacts. Restrict structured data to minimal routing, verdict, provenance, lifecycle, and integration contracts.
- Pass the pipeline's job-specific verified evidence and requirement context to Composer and Validator; preserve research source and degradation warnings.
- Preserve the full user-provided editorial and ATS requirements, exact myCVs Markdown presentation example, and mandatory revision feedback in rendered Composer/Validator prompts; accept valid frontmatter-bearing Markdown in deterministic checks.
- Verify prompt rendering itself, not only intermediate state dictionaries, so missing template, evidence, requirement context, or check errors cannot be hidden by invocation mocks.
- Require evidence-conditional achievement completeness, evidence-rich selection, omission recovery, semantic regression coverage, validated configurable Composer-Validator rounds, safe authorized regeneration with intermediate reuse, and verified Markdown-to-PDF output without changing the three-agent architecture.
- Reuse existing pipeline settlement, LLM retries, persistence, rendering, and CV-version storage. Ensure Markdown content, validation, PDF status, fingerprints, and resumable agent outputs remain correctly bound and independently observable.
- Verify the complete path using representative real jobs and existing factual-integrity, artifact, and operational checks. Fix demonstrated defects; avoid a separate benchmark framework or fixed-corpus promotion ceremony.
- If verification shows the workflow works, cut over to it as the single CV-analysis/generation orchestration and retire obsolete overlapping paths safely. If verification fails, keep incumbent active and iterate on the opt-in workflow.

## Capabilities

### New Capabilities

- `multi-agent-cv-workflow`: Full three-agent LangGraph workflow for sourced research, holistic Markdown composition, independent validation, bounded revision, isolated testing, and conditional production replacement.

### Modified Capabilities

None. This change adds an opt-in workflow; incumbent capability requirements remain in force until a verified cutover changes them.

## Impact

- New workflow modules and versioned agent prompts, integrated at existing pipeline/runtime boundaries.
- LangGraph dependency and minimal typed verdict contract.
- Existing analysis/generation, candidate evidence, persistence, resume, rendering, observability, and frontend consumers require compatibility review before cutover.
- Focused tests and practical real-job verification cover canonical routing, agent boundaries, evidence propagation, factual integrity, artifact identity/reuse, checkpoint recovery, Markdown persistence, PDF outcomes, failure isolation, and rollback. No formal benchmarking infrastructure is required.
