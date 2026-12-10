# Design

## Context

See `proposal.md` for motivation. Ranking request assembly already has a 25,000-character final request budget, an optional evidence projection, field-aware candidate/job summaries, and zero-evidence fallback. Current candidate summary construction also imposes an earlier 2,500-character compaction target, while request fitting tries candidate/job summary variants before variants with fewer evidence items. Shortlisting validates reusable coverage fingerprints, records rejection, retrieves current evidence, and later builds admission rows from the same job records. The row builder can still see old derived coverage unless the current computation explicitly invalidates it. The active runner does not currently pass a reassessment callback.

The system has no synchronized main specs; the capability specs in this change become the initial canonical contracts on archive. Preserve the existing five visible stages and keep CV Analysis deprecated.

## Goals / Non-Goals

**Goals:**

- Give optional retrieved evidence lower request-budget priority than relevant role and candidate context while retaining the existing 25,000-character serialized request ceiling.
- Ensure only current validated coverage affects shortlist admission.
- Keep bounded reassessment honest about whether an executable assessor is available and preserve unresolved `U` when it is not.
- Verify a representative strong-fit path through existing runtime boundaries without persisting private candidate or job content in tracked artifacts.

**Non-Goals:**

- Add a new retrieval/scoring service, retry framework, pipeline stage, manual-selection path, or evidence-item cap.
- Weaken confirmed Screening exclusions, evidence provenance, candidate/job identity checks, or factual-integrity constraints.
- Change the global shortlist order `S/P → U → E`, the AI-only Ranking order, or the direct Ranking-to-CV Generation path.
- Optimize evidence selection further absent comparable evidence that preparation remains a material bottleneck.

## Decisions

### Budget Ranking content by semantic priority

Separate the mandatory semantic floor and relevant candidate/role context from optional retrieved evidence during request fitting. First try the full context and evidence; if it does not fit, reduce optional evidence and optional diagnostics before applying existing deterministic context compaction. Preserve relevant project and professional facts and job responsibilities as long as the final budget permits. Do not retain an arbitrary 2,500-character candidate cap when the final request has unused budget. Keep compaction deterministic and expose the exact final selection in visibility diagnostics.

Alternative considered: retain the current variant matrix because it eventually tries zero evidence. Rejected because the first fitting variant can discard relevant job/candidate context while retaining lower-priority evidence, and it repeats prompt rendering for many combinations. Alternative considered: always preserve the full candidate profile. Rejected because request bounds remain necessary and a complete profile may exceed the budget.

### Invalidate derived coverage only for the current decision

When fingerprint, completeness, or failure-derived validation rejects stored coverage, keep its historical record for audit but remove or shadow the stale derived fields from the current job computation before admission rows are built. Recompute current coverage from authoritative requirements and current candidate evidence. Do not merge rejected coverage into the new assessment. A valid fingerprint and complete assessment remain eligible for reuse.

Alternative considered: make the row builder independently trust coverage fingerprints. Rejected as the sole defense because both the producer and consumer must preserve validity and current-run provenance; invalidate/shadow at the reuse boundary and retain a defensive check at row construction where practical.

### Retry only through an executable bounded assessor

Keep the existing bounded attempt policy as the single retry boundary. Wire its callback into the active shortlist path only if that callback performs a supported, meaningful reassessment and can distinguish retryable failures from structural or unsupported cases. Re-run shortlist tier/capacity selection after a bounded result. If no such callback is available, retain `U` with a visible reason; do not mark it `E` or repeatedly invoke evidence retrieval as a pretend assessment.

Alternative considered: add another assessor or retry subsystem. Rejected to preserve minimal operational overhead and avoid redundant assessment ownership.

### Verify with a targeted real-data path and synthetic regressions

Use focused tests for request ordering, final budget and prompt/fingerprint identity; stale versus valid coverage reuse; and callback success, exhaustion, and absence. Then use the existing configured pipeline with the authorized local profile and job data, if available, to inspect redacted stage outcomes and the model-visible context for the Infineon AI-in-Strategy role if present. If that role is absent, record that limitation and use a representative job input for boundary verification without claiming the named role was tested. Keep credentials, raw profile/JD contents, and generated personal artifacts outside tracked files.

Alternative considered: use only a mocked pipeline test. Rejected as the sole verification because it cannot establish that the normal configured runner reaches Ranking and exposes the intended context. Alternative considered: require all 55 jobs to finish CV Generation. Rejected because this change targets Ranking and Shortlisting behavior; verify Ranking and direct handoff outcomes without expanding the probe into unnecessary CV generation for every job.

## Risks / Trade-offs

- **Relevant context is still too large after optional evidence is removed** → compact only nonessential fields deterministically, preserve the semantic floor, and report exact omissions.
- **Historical coverage formats have incomplete provenance** → treat unverifiable legacy coverage as not reusable for current admission and preserve its stored record for inspection.
- **A retry callback may repeat a structural failure** → execute only for explicit retryable classes with remaining attempts; otherwise retain `U`.
- **Live provider behavior varies** → use deterministic no-provider regressions for contracts and record the live run's exact stage outcomes separately; do not treat one live result as a general fit-quality guarantee.

## Migration Plan

1. Add request-budget ordering regressions and fix context/evidence reduction while preserving the existing request limit and evidence-state serialization.
2. Add stale-coverage regressions, invalidate rejected derived coverage in the current computation, and verify valid coverage still reuses correctly.
3. Align retry flags, supported callback wiring, attempt bounds, and `U` outcomes; test retry success, exhaustion, structural failure, and callback absence.
4. Run affected focused backend tests and OpenSpec verification.
5. Run the targeted local strong-fit probe where the supplied data and runtime are available; record only redacted stage counts/status and whether the named role was present.
