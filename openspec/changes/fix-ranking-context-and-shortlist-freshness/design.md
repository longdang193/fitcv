# Design

## Context

See `proposal.md` for motivation. Ranking has a 25,000-character final request budget, an optional evidence projection, field-aware candidate/job context, incremental complementary-evidence selection, local token reuse, and a zero-optional-evidence fallback. Earlier candidate-summary compaction and request variants can still shorten substantive context while retaining lower-contribution evidence. Shortlisting validates coverage fingerprints but can pass rejected derived fields into admission rows, and its active runner does not currently pass a reassessment callback.

The system has no synchronized main capability specifications. The capability deltas in this change therefore establish the initial contracts for Ranking, Shortlisting, and CV Generation on archive. Preserve the existing five visible stages and keep CV Analysis deprecated.

## Goals / Non-Goals

**Goals:**

- Keep useful source-backed role requirements, principal responsibilities, and attributable candidate facts ahead of optional Ranking content while honoring the 25,000-character budget.
- Ensure only current validated coverage affects shortlist admission and preserve truthful `S/P/U/E` support states with global `S/P → U → E` ordering.
- Reassess unresolved requirements only through an executable bounded assessor; otherwise retain `U`.
- Use existing automatic and manual CV Generation actions for eligible selected or overlooked jobs without optional diagnostic gates or fabricated data.
- Verify normal Ranking preparation and the named real-data regression while keeping private candidate and job content out of tracked artifacts.

**Non-Goals:**

- Add a retrieval/scoring service, retry framework, pipeline stage, manual-selection action, persistent cache service, or configurable weighting matrix.
- Weaken confirmed Screening exclusions, evidence provenance, candidate/job identity checks, or factual-integrity constraints.
- Change the global shortlist order, canonical AI-only Ranking order, or direct Ranking-to-CV Generation architecture.
- Reintroduce CV Analysis or mask avoidable preparation work with more workers or services.

## Decisions

### Reduce optional Ranking content before substantive context

Fit requests deterministically in this order: remove redundant and lower-contribution optional evidence using existing complementary-selection priorities; reduce remaining optional evidence and optional diagnostics, reaching the existing zero-evidence fallback; then compact nonessential substantive context. Preserve genuine source-backed requirements and attributable candidate facts, prioritizing relevant projects, professional achievements, business value, and principal responsibilities. The semantic floor is those essential facts, not entire source documents or arbitrary protected fields. If the floor itself exceeds the existing budget, use current budget-failure handling and do not submit an oversized request. Keep the final prompt, fingerprint, and visibility diagnostics bound to one exact finalized serialization, and reuse it for dispatch or retries while inputs remain unchanged. Retain local token reuse; do not introduce a persistent cache or combinatorial request-variant search.

Alternative considered: preserve every selected evidence item by shortening candidate/job summaries first. Rejected because redundant retrieved evidence can displace the facts needed to assess interdisciplinary fit. Alternative considered: always preserve the full candidate profile and JD. Rejected because the existing request ceiling remains binding.

### Invalidate derived coverage only for the current decision

When fingerprint, completeness, or failure-derived validation rejects stored coverage, preserve the historical record for inspection but remove or shadow all rejected derived coverage fields from the current job computation before admission rows are built. Recompute from authoritative requirements and current candidate evidence. A valid complete assessment remains reusable.

Alternative considered: rely only on the row builder to recognize stale fingerprints. Rejected because rejected values could be consumed before or through alternate derived fields; invalidation at the reuse boundary plus a defensive row-construction check protects the current decision.

### Reassess only through an executable bounded assessor

Use the existing bounded attempt policy as the single retry boundary. Connect it to the active shortlist path only when a supported callback performs a meaningful reassessment and can distinguish retryable from structural failures. Re-run admission selection after a bounded result. If no supported callback exists, or the failure is structural, retain `U` and its reason without treating retrieval alone as reassessment.

Alternative considered: add another assessor or retry subsystem. Rejected to preserve one retry owner and minimal operational overhead.

### Preserve truthful evidence semantics and positive-tier recall

Use `S` only for full source-backed support, `P` for evidenced partial or transferable support, `U` for unassessed/unresolved or relevant-but-unverified information, and `E` only for an explicitly reviewed requirement with no support. Relevance alone is not support. Maintain the global positive-support (`S/P`), unresolved (`U`), reviewed-no-support (`E`) order. Within `S/P`, let meaningful partial/transferable requirements and responsibility support influence comparison while remaining distinguishable from full fulfillment. Do not introduce configurable weights. Keep responsibility evidence separate from mandatory-requirement coverage and do not let uncertain seniority inference reject explicitly student or entry-level roles when confirmed eligibility is met.

### Keep CV progression within existing actions

Automatic handoff requires authoritative job identity, candidate facts, usable source context, and a valid Ranking result; optional diagnostic metadata and CV Analysis are not prerequisites. Resolve a candidate profile revision from managed runtime metadata or the profile revision first, and use the canonical checksum only when neither exists, so Ranking diagnostics and direct CV inputs share the same identity. Do not classify a successfully completed direct Top-N generation path as a Ranking failure solely because a legacy handoff diagnostic omitted that revision. Extend the existing explicit manual-selection action to suitable overlooked jobs with usable source context, including jobs without scores; use a persisted source URL as identity when its optional fingerprint projection is absent, while preserving Screening constraints and recording the manual selection. For the specific legacy omission of `job_qualifiers`, reconstruct a manual outside-cutoff handoff from valid authoritative ranking export and source-backed job context; continue rejecting other malformed handoff fields. Never manufacture a score, rank, admission result, or candidate evidence. Preserve canonical evidence for CV Generation even when Ranking omits it from the prompt. Keep finalized Markdown canonical and PDF rendering independent; preserve prior Ranking results and historical CV artifacts on both paths.

Alternative considered: add a new manual action or bypass selection checks. Rejected because existing user actions and authoritative identity/eligibility records are sufficient.

### Verify with focused regressions and the required real-data path

Use provider-free regressions for request ordering/reuse, the 25,000-character limit and zero-evidence fallback, stale and valid coverage, reassessment outcomes, positive-tier capacity boundaries, seniority protection, and direct/manual generation invariants. Separately run the normal canonical-profile/Top-50 workflow and measure Ranking preparation apart from provider latency, preserving existing progress and cancellation behavior. Use the actual Infineon Working Student – AI in Strategy position and canonical Candidate Profile as the initial real-data regression. Record each applicable stage's outcome and reason, inspect model-visible technical/strategic/project/professional context, verify valid scoring and canonical final Top N behavior, exercise direct generation and manual recovery, and inspect Markdown/PDF/history preservation. Do not force the named job into Top N or assign it a target score. If the named job or profile is unavailable, record that acceptance item as incomplete; a substitute job may support boundary tests but cannot satisfy the named regression. Keep credentials, raw profile/JD contents, and personal generated files outside tracked artifacts.

Alternative considered: require all jobs to finish CV Generation. Rejected because this change needs proof of normal selection and both generation paths, not unnecessary generation for every job.

## Risks / Trade-offs

- **Useful context still exceeds budget after optional content is exhausted** → compact only nonessential fields and use existing budget-failure handling when the semantic floor cannot fit.
- **Legacy coverage has incomplete provenance** → treat unverifiable records as non-current and preserve them for historical inspection.
- **A retry callback repeats structural failure** → invoke only for explicit retryable classes with attempts remaining; otherwise retain `U`.
- **Partial-support comparison is underspecified by any single example** → test a capacity boundary while keeping the global tiers and state distinctions normative, without adding weights.
- **Provider and local data differ** → retain deterministic regression coverage and record the real-data probe's actual outcome without treating it as a general fit guarantee.
- **PDF rendering fails after Markdown finalization** → preserve canonical Markdown and report PDF outcome independently.

## Migration Plan

1. Add request-budget regressions for redundancy-first reduction, substantive context preservation, essential-floor overflow, exact request reuse, local token reuse, and the zero-evidence fallback; implement deterministic fitting within the existing request ceiling.
2. Add stale-coverage regressions covering fingerprint, completeness, failure-derived, and alternate derived fields; isolate rejected coverage in current admission while preserving history and valid reuse.
3. Align existing bounded retry flags and callback wiring; verify retryable resolution, exhaustion, structural failure, and absent assessor preserve bounded attempts and `U` semantics.
4. Add shortlist regressions for S/P/U/E, positive-tier comparison, responsibility support, confirmed Screening eligibility, and student-role seniority protection.
5. Measure preparation in the normal canonical-profile/Top-50 workflow separately from provider latency. If evidence preparation is materially wasteful, avoid exhaustive ordering/serialization of unusable evidence using existing progress and cancellation mechanisms; do not add workers or services.
6. Add direct and manual CV Generation regressions for optional-diagnostic independence, unranked manual recovery without fabricated records, canonical evidence availability, Markdown/PDF independence, and history preservation.
7. Run focused tests and strict OpenSpec validation. Execute the actual Infineon/canonical-profile workflow and record redacted per-stage reasons, model-visible evidence, score/Top N outcomes, preparation measurements, and generation/artifact outcomes. If required inputs are unavailable, leave that acceptance item incomplete rather than substituting another job.
