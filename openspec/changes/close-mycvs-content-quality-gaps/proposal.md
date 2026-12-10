# Proposal

## Why

The current myCVs contract bounds section totals but does not guarantee per-record content, evidence-preserving rewrites, or consistent final validation across normal generation, repair, replay, and page-fit paths. Review of commit `6b7780e41d581ae53beecbbe469b490da351b351` identified deterministic paths that can underfill records, emit unbounded project stacks, or accept unsupported quantitative claims despite the existing presentation improvements.

## What Changes

- Define evidence-aware per-record content expectations: 3-5 Experience bullets, 2-3 Project bullets, one concise Project description, and 2-3 relevant Project technologies when source data supports them.
- Bound Certificates to at most three; require linked names and a `Focus:` line with 3-6 grounded topics when data supports those fields. Resolve source-data shortages with explicit diagnostics, never fabricated values.
- Preserve grounded measurable facts when provider prose is accepted; prioritize evidence-rich claims and reject rewrites that introduce unsupported numbers or discard supported metrics.
- Enforce one shared final-output contract across canonical composition, repair, replay, serialization, and page-fit trimming. Respect per-record floors; report unresolved page fit or sparse evidence instead of silently weakening requirements.
- Keep mandatory limits safe from conflicting legacy configuration, and align fixtures and regression tests with production selection and all output paths.

## Capabilities

### New Capabilities
- `mycvs-content-quality`: Evidence-grounded content budgets, metric preservation, constrained project metadata, certificate Focus content, and consistent final validation for myCVs output.

### Modified Capabilities
- None. The existing `mycvs-required-output-contract` change is complete but not archived; this follow-up isolates content-quality behaviors rather than changing its completed presentation work.

## Impact

- Likely code and test areas: `src/fitcv/section_policy.py`, `src/fitcv/agentic_cv_generation.py`, `src/fitcv/cv_generator.py`, `src/fitcv/validator.py`, `config/policy/cv.yaml`, and the myCVs fixtures/tests.
- No new provider calls, editorial agents, retry loops, dependencies, or fabricated profile data.
- The supplied sample's certificate-count wording conflicts (`three to six` versus `no more than three`); this change uses the stricter maximum of three.
