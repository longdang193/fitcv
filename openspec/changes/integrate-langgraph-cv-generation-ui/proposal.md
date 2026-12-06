# Proposal

## Why

At reviewed revision `a2fd0f03ab69bbed96821fa1e317b88f22eca69e`, the independent GPT-5.6-Sol specification review found the proposal directionally sound but not implementation- or production-ready: graph transitions, terminal draft retention, generation handoff/recovery, publication identity, security, acceptance ordering, and traceability remain underspecified. Verdict: proceed with a targeted OpenSpec revision, then implement only gaps confirmed against source; do not activate LangGraph as production default until ordered acceptance evidence passes. These are specification findings, not verified runtime defects.

## What Changes

- Connect requirement-aware shortlisting and holistic ranking outputs to candidate evidence preparation and LangGraph CV generation without losing enriched job context or candidate evidence.
- After focused transition/recovery tests and representative end-to-end acceptance pass, make the Researcher–Composer–independent Validator workflow the production CV generation path while retaining existing analysis/generation backend stages, identifiers, diagnostics, checkpoints, and resume behavior.
- Ensure legacy fit/retrieval gates block only when required for factual integrity; advisory evidence gaps do not unnecessarily prevent truthful CV generation.
- Project backend CV Analysis and CV Generation into one visible frontend CV Generation stage, with combined status and non-duplicated job counts; preserve historical stage data and access.
- Replace CV-row Evidence, CV Review, View CV, and Download CV actions with Bookmark, PDF, MD, and ZIP. Keep regeneration available as a secondary action where the current interface supports it.
- Reuse existing Markdown/PDF download boundaries; add a run-job-scoped ZIP containing retained generated Markdown and PDF artifacts only; do not include internal workflow snapshots.
- Preserve each completed Composer round before overwrite so later rounds and regeneration attempts can be exported; do not generate PDFs for intermediate drafts.
- Align settings navigation and ownership around one CV Generation section, expose the existing configurable maximum round setting (default 3), and represent active shortlist/ranking controls accurately without implying inactive settings affect scoring.
- Keep PDF availability artifact-specific and bound to the same latest CV version as Markdown; conversion failure must not block Markdown or ZIP access. Surface the effective generation workflow and applicability of workflow-specific settings.
- Keep existing final ranked output count unchanged until separately justified; do not silently adopt the review's speculative change from 15 to 30.
- Verify backend contracts, frontend stage projection/actions/settings, per-job artifact isolation, historical compatibility, and a real end-to-end run including Markdown and PDF proof.
- Define the bounded Composer–Validator lifecycle, validated ranking handoff, immutable run workflow/settings snapshot, terminal unresolved-draft handling, and safe resume/regeneration behavior.
- Gate production-default activation on focused tests, an explicitly selected LangGraph acceptance run, artifact/download verification, and rollback/resume checks.

## Capabilities

### New Capabilities
- `end-to-end-cv-generation`: Integrates ranking-to-CV execution and defines the unified user-facing generation stage, artifact downloads, and aligned settings.

### Modified Capabilities
- None. This change introduces a cohesive capability; existing in-progress and completed OpenSpec changes remain untouched.

## Impact

- Backend pipeline/configuration, LangGraph orchestration and checkpoints, CV artifact persistence/download routes, settings schema/control plane, and associated tests.
- Frontend run-stage projection, job-row actions, download API methods, and pipeline settings navigation/forms.
- Existing PDF/render proof and lifecycle boundaries, historical run records, ranking/shortlisting contracts, and per-job isolation.
- No new agent, CV schema, artifact service, benchmark framework, or dependency is proposed.

## Review Basis and Verdict

The GPT-5.6-Sol review at the pinned revision reports R01–R12, rates five high, six medium, and one low, and recommends a targeted specification revision. Its review is static; it did not run tests or the pipeline. Record R01–R12 as specification gaps to reconcile, not runtime-proven defects. The original source for the separately referenced F01–F12 list was unavailable to that review; preserve that limitation and do not claim complete F01–F12 traceability until source findings are available. Reconcile every item against code/tests before changing behavior.

## Follow-up OpenSpec Review

Two independent static reviews at the pinned revision found specification gaps in aggregate status/count semantics, merged-stage pagination/filtering, production activation dependencies, Settings disclosure, ZIP omission behavior, and direct-download scenario coverage. One review additionally found ambiguous Markdown publication when PDF conversion fails after acceptance. These are review claims, not confirmed implementation defects; tasks 1.1 and 5.3 reconcile them against source and evidence.

| Follow-up finding | Planned artifact resolution |
|---|---|
| Aggregate status/counts depend on population and mixed outcomes | Specify authoritative unique run-job population, mutually exclusive counters, and precedence independent of filters/pages |
| Combined-stage pagination/filtering unspecified | Specify stable merged rows, deduplication, sorting, filtering, and pagination across both backend stages |
| Activation task omits full verification | Make task 5.4 depend on task 5.3 and all required acceptance evidence |
| Settings do not reveal effective workflow/control applicability | Require UI disclosure of active workflow and applicability of workflow-specific controls |
| ZIP can silently omit expected artifacts | Fail explicitly for missing/corrupt expected retained artifacts; exclude drafts never retained historically |
| Markdown/PDF publication boundary unclear | Publish Validator-accepted Markdown independently; bind PDF capability to same version, with no older-PDF fallback |
| Direct-download scenario duplicates activation gating | Replace it with MD/PDF/ZIP direct authorization and artifact-identity acceptance |
| ZIP snapshot wording exceeds requested Markdown/PDF scope | Exclude internal workflow snapshots from ZIP |

| Review finding | Requirement/task | Initial verification |
|---|---|---|
| R01 graph transitions | LangGraph rounds / 2.5 | Verified by `pytest -q tests/test_cv_workflow.py` (28 passed). |
| R02 terminal draft retention | Completed drafts / 2.4 | Pending |
| R03 activation ordering | Activation / 2.3, 5.4 | Pending |
| R04 handoff and recovery | Ranked handoff / 2.1, 2.3 | Pending |
| R05 publication identity | Artifact downloads / 3.1 | Pending |
| R06 upstream behavior | Ranked handoff / 5.1 | Pending |
| R07 stage projection | Frontend stage / 4.1 | Pending |
| R08 direct-download security | Artifact downloads / 3.2, 5.2 | Pending |
| R09 round semantics | LangGraph rounds / 2.5, 4.3 | Transition, configured-budget, early-acceptance, and technical-resume tests pass; UI settings binding remains pending. |
| R10 exact PDF proof | Artifact downloads / 3.1 | Pending |
| R11 historical compatibility | Recovery / 2.3, 5.2 | Pending |
| R12 finding traceability | Reconciliation / 1.1 | Pending |

The mapping from these review IDs to original F01–F12 remains unverified because the original finding source was unavailable.

## Direct Source Reviews (95538c9c)

Two direct Codex source reviews inspected pinned commit `95538c9cc45acbeb70960054fb3e2b9d168ef0a5`. Their report files were not present in the pinned Git tree and remain local review records; report wording therefore cannot be reconstructed from that revision alone. The table below records source locations and reviewer assessment, not implementation verification. Candidate edits observed outside the reviewed revision are not proof of a fix. Fresh automated test execution and end-to-end acceptance evidence remain pending.

| Review claim | Report(s) | Requirement / Design target | Task(s) | Disposition & evidence status |
|---|---|---|---|---|
| F01 accepted Markdown unavailable on `pdf_failed` (baseline `src/fitcv_cp/sqlite_store.py:15125–15164`) | review-3 (HIGH) | Artifact format actions / Decision 3 | 1.3, 3.1, 5.2, 5.3 | Open: confirmed at `95538c9c`; candidate working-tree edit was reported, but is not verified at the pinned revision; pending fresh test run |
| F02 ZIP fails on Markdown-only `review_required` PDF absence (baseline `src/fitcv_cp/sqlite_store.py:16367–16384`, `src/fitcv_cp/app.py:12946–12953`, `tests/test_fitcv_cp/test_app.py:5818`) | review-3 (HIGH); review-2 (missed) | Scoped ZIP & format actions / Decision 3, 4 | 1.3, 3.2, 5.2, 5.3 | Open: confirmed at `95538c9c` (`test_app.py:5818` mock masked store error); candidate working-tree edit was reported, but is not verified at the pinned revision; pending real-store ZIP & fresh tests |
| F03 ZIP intermediate-directory symlink containment gap (baseline `src/fitcv_cp/app.py:12955–12979`) | review-3 (HIGH); review-2 (missed) | Artifact identity & authorization / Decision 4 | 1.3, 3.2, 5.2, 5.3 | Open: confirmed at `95538c9c` (source-confirmed, local FS precondition); candidate working-tree edit was reported, but is not verified at the pinned revision; pending fresh tests |
| F04 ZIP lacks retained Composer draft inventory/checksum check (baseline `src/fitcv_cp/app.py:12960–12983`) | review-3 (MEDIUM); review-2 (missed) | Archivable Composer drafts / Decision 4, 5 | 1.3, 3.2, 5.2, 5.3 | Open: confirmed at `95538c9c`; candidate working-tree edit was reported, but is not verified at the pinned revision; pending fresh tests & legacy-draft check |
| F05 ZIP capability disabled when only retained drafts exist (baseline `src/fitcv_cp/sqlite_store.py:15125–15164`) | review-3 (MEDIUM); review-2 (missed) | Scoped ZIP & archivable drafts / Decision 4 | 1.3, 3.2, 5.3 | Open: confirmed at `95538c9c`; candidate working-tree edit was reported, but is not verified at the pinned revision; pending fresh tests |
| F06 / #1 Partial stage fetch failure silently dropped (`[]`) (baseline `frontend/src/features/run-detail/run-detail-page.tsx:156–164`, `frontend/src/features/bookmarks/route.tsx:228–245`) | review-3 (MEDIUM); review-2 (Medium) | Combined CV stage aggregation / Decision 2 | 1.4, 4.1, 5.3 | Open: confirmed at `95538c9c` in run-detail & bookmarks; candidate working-tree edit was reported, but is not verified at the pinned revision; pending fresh frontend tests |
| F07 Cached combined CV counts/status stale across polls/tabs (baseline `frontend/src/features/run-detail/run-detail-page.tsx:400–435,642–649,1012–1023`) | review-3 (MEDIUM) | Combined CV stage aggregation / Decision 2 | 1.4, 4.1, 5.3 | Open: confirmed at `95538c9c`; candidate working-tree edit was reported, but is not verified at the pinned revision; pending fresh frontend tests |
| F08 / #2 Redundant `cv-analysis` drain, 10,000-row cap, excessive concurrent page fan-out (baseline run-detail: `frontend/src/features/run-detail/run-detail-page.tsx:94–138`; bookmarks: `frontend/src/features/bookmarks/route.tsx:171–218`; store pagination: `src/fitcv_cp/sqlite_store.py:14494–14505,14684–14699`; fan-out capped at 200 pages) | review-3 (LOW); review-2 (Medium) | Combined CV stage aggregation / Decision 2 | 1.4, 4.1, 5.3 | Open: baseline source references are pinned in review-3 report; redundant bookmark fetch remains unverified; fixes and fresh frontend tests are not established by reviewed SHA |

## OpenSpec Reviews (718c6ddb)

Two direct OpenSpec reviews inspected commit `718c6ddb148d79eefbfa09689bd959906a1a700f`. Their reports are local review records at `C:/tmp/fitcv-openspec-review-718c6ddb/review-3.md` and `review-2.md`, not files in the reviewed Git tree. The table records the claims and artifact locations only; it does not claim implementation or test verification. These claim IDs are distinct from original R01–R12 and direct-source F01–F08/#1–#2 identifiers.

| Claim ID | Review claim and reviewed artifact evidence | Disposition in this update |
|---|---|---|
| OSR3-01 | ZIP PDF-integrity contradiction; spec.md:172–175, 226–231 | Reconciled: never-created PDF may be absent; expected persisted PDF integrity failure makes ZIP fail explicitly |
| OSR3-02 / OSR2-01 | Aggregate status precedence incomplete/conflicting; spec.md:71–74, 95–101 | Reconciled with exhaustive status precedence and mixed-outcome rules |
| OSR3-03 | Draft-only ZIP capability; spec.md:190–198, tasks.md:20–21 | Reconciled; one retained draft before interruption covered; ZIP capability independent of MD/PDF publication |
| OSR3-04 / OSR2-03 | Truncation does not ensure full-population counters; design.md:25, tasks.md:26 | Reconciled; require authoritative counters and disclose incomplete rows without treating partial counters as authoritative |
| OSR3-05 | Filtered pagination total ambiguity; spec.md:103–107 | Reconciled; filtered pagination totals separated from unfiltered population totals/counters |
| OSR3-06 / OSR2-04 | Claim provenance and ID collision; proposal.md:74–87, tasks.md:5–8 | Reconciled; namespaced claims, pinned artifact references, and unverified evidence boundaries recorded |
| OSR3-07 | Concurrency wording overstates baseline as unbounded; tasks.md:26 | Reconciled; describe excessive fan-out, bounded by the 200-page cap |
| OSR3-08 / OSR2-05 | Duplicate normative scenarios; spec.md:95–124 | Reconciled; one normative home under combined-stage requirement |
| OSR2-02 | Activation gate does not explicitly require disposition of every review claim; tasks.md:32–35 | Reconciled; activation requires evidence-backed disposition and no correctness blockers |

Reviewers did not run fresh automated tests, real-store ZIP verification, browser acceptance, or end-to-end LangGraph execution. Those remain acceptance work and are not resolved by artifact edits.
