# Proposal

## Why

The current cutover plan still carries CV Analysis as an executable backend stage, fit-based admission, multiple generation modes, and a gated production-default transition. Those mechanisms delay ordinary use of the already integrated LangGraph workflow and duplicate decisions that Ranking and the generation workflow can own directly. FitCV is a personal-use application; it should have one normal path with essential correctness checks and low operational overhead.

## What Changes

- **BREAKING:** Remove CV Analysis as an executable stage for new runs and as a separate user-facing stage. New runs proceed through Enrichment, Screening, Shortlisting, Ranking, and CV Generation.
- Make LangGraph the sole normal generation path. Remove incumbent/test/production routing and workflow enablement switches; obsolete saved values must not block startup or select another execution path.
- Prepare and validate generation context at the Ranking-to-generation boundary. Submit final ranked jobs directly, without a second fit/readiness admission gate. Keep essential identity, provenance, usable-input, evidence-grounding, and per-job failure checks; treat fit and qualification gaps as advisory.
- Move useful analysis responsibilities into existing evidence utilities and the internal CV workflow. Retain the Researcher, Composer, independent Validator, configurable round limit (default three), truthful composition, and bounded revisions.
- Preserve historical CV Analysis records and identities for viewing, diagnostics, and artifact access. Continue old runs with the current workflow from compatible ranked inputs; reprepare only incompatible or missing context. Do not retain obsolete orchestration solely to replay old execution paths.
- Keep artifact publication and recovery item-scoped: accepted Markdown remains usable when PDF conversion or proof fails; PDF is available only with matching integrity/render proof; MD/PDF/ZIP downloads stay scoped to the selected run-job and retained artifacts.
- Keep the five-stage frontend, consolidate CV settings around active generation controls, and remove obsolete analysis navigation, controls, and row actions while preserving historical artifact access.
- Replace activation/promotion gates with focused regression tests and verification through the normal no-override application path. Fix integration defects demonstrated during use; do not add a separate activation selector or formal promotion subsystem.

## Capabilities

### New Capabilities

- `end-to-end-cv-generation`: Defines the single Ranking-to-LangGraph generation path, five-stage projection, historical record compatibility, generation settings, and scoped Markdown/PDF/ZIP behavior.

### Modified Capabilities

- None. The repository has no synchronized main specs yet; this proposal supersedes the conflicting in-flight architecture in `integrate-langgraph-cv-generation-ui` and provides the replacement capability contract.

## Impact

Backend stage sequencing, Ranking handoff and generation context preparation, LangGraph routing, settings normalization, replay/regeneration and worker settlement; historical stage/artifact reads; frontend stage projection, settings and job actions; and their focused tests. Reuse existing retrieval, validation, persistence, rendering, and download boundaries. This change supersedes the old change's incumbent rollback selector and provider-acceptance activation gate; it does not waive factual integrity, artifact identity, authorization, or regression verification.
