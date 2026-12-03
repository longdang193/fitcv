# Tasks

## 1. Ground Project descriptions

- [x] 1.1 Add regression coverage for exact/case/punctuation title-only overview detection and ensure serializer omits identity-only content while preserving concise substantive descriptions.
- [x] 1.2 Treat identity-only canonical overview as missing before merge; promote substantive canonical Project Context/business-value evidence, then grounded generated fallback; verify sparse-evidence diagnostic is item-scoped.

## 2. Relevant Project tags and certificate Focus

- [x] 2.1 Rank atomic Project tags from approved claims, selected skills, and existing job relevance; normalize known display names and grouped labels while preserving `CI/CD` and full canonical stack.
- [x] 2.2 Align certificate Focus projection with canonical schema; add schema-valid fixtures and boundary tests proving generic details/name never become Focus; verify independent records continue after item failure.
- [x] 2.3 Suppress duplicate canonical certificate records by stable credential identity while preserving distinct credentials and item-level failure isolation; add regression tests.
  - Evidence: regression first failed with duplicate credential retained, then passed after deduplication at canonical projection and final normalization. Coverage keeps distinct credential IDs, issue dates, URLs, and exact records without credential IDs; the existing parallel-generation item-failure test confirms a failed item does not block its sibling.

## 3. Deterministic output policy

- [x] 3.1 Sort selected Experience newest-first with stable fallback for incomplete dates; test selection membership remains unchanged.
- [x] 3.2 Verify configured language labels/order, evidence-grounded functional clarifiers, and policy-gated GPA/grading-scale/thesis on production serializer paths without mutating canonical profile data; show supported grading scale with displayed GPA and never infer missing values.
  - Evidence: the existing myCVs golden serializer fixture asserts rendered `GPA: 1.8 (German scale; 1.0 = best)`; regression confirms GPA without scale remains GPA-only and scale without GPA is omitted. Full CV-generator tests pass.
- [x] 3.3 Reconcile the configured Skills maximum with `fitcv_required_output_policy_checklist.md`; if its 12–20 range is canonical, permit a maximum of 20 while keeping the target advisory and adding no minimum-count gate; verify policy and composition tests.

## 4. A4 render acceptance and integration

- [x] 4.1 Set explicit A4 dimensions in native renderer and include paper size/page limit in render identity; test PDF geometry and stale proof rejection.
- [ ] 4.2 Replay or reuse representative saved real-data records without provider calls where compatible; verify content checklist, one-page A4 geometry, matching checksums/renderer identity, and item-level failure isolation. If required inputs are unavailable or output fails, leave acceptance open and record exact reason.
  - Evidence: compatible saved provider output replayed with zero provider calls. Output measured 842 words across 3 Letter pages (`612 x 792 pt`), failing the approximate 580-word target and one-page A4 acceptance; keep task open.
  - Initial real-data probe (2026-12-02): enrichment completed for the supplied profile and 55-job fixture; ranking selected 15. CV analysis failed for all selected jobs because Stage 6 omitted `candidate_profile_revision`; generation did not start. No Markdown/PDF acceptance proof was produced.
  - Root-cause repair: the source run's profile snapshot had no managed revision; `execute_ranking_stage` built its Stage 6 handoff from that raw snapshot, and `build_stage_6_to_7_handoff` copied an empty revision. The later analysis handoff checksum fallback did not repair the already-present Stage 6 handoff. The shared builder now uses `checksum:<canonical profile checksum>` only when no managed revision/checksum exists. Added regression test first; it failed on the blank revision, then passed after the fix.
  - Follow-up real-data run (2026-12-02): all six stages settled; CV analysis and generation proceeded for 15 selected jobs after the revision fallback fix. Fourteen PDFs rendered on A4 (`595.28 x 841.89 pt`) but each spanned 3 pages; one item failed content validation. The run made 15 provider HTTP calls. Handoff defect was fixed; render acceptance remained open.
  - Real-data probe (2026-12-03): production `/runs` used the supplied profile and 55-job fixture; all six stages settled and 15 selected jobs reached generation. Twelve Markdown/PDF pairs passed Markdown validation and had matching checksums and renderer metadata. PDFs were A4 (`595.28 x 841.89 pt`) but all were 3 pages; Markdown measured 784–906 words (mean 842.7). Three items failed content validation while independent items continued. Output acceptance remains open.
  - Follow-up production probe and stage-level saved-output replay (2026-12-03): 15 ranked items entered generation; 17 replay attempts made zero provider calls. Twelve Markdown/PDF pairs passed Markdown validation, but measured 808–929 words (mean 843.7) and every PDF was 3-page A4. Three items failed prose visibility, two failed content validation, and one renderer attempt failed; independent items continued. No one-page proof; keep acceptance open.
  - Latest stage-replay probe (2026-12-03, run `e86e1aaa-2769-441b-9184-965252d6f494`, source run `bdbc8d14-f2de-4780-9774-933560cf7812`): supplied profile checksum matched saved snapshot; 55-job fixture matched saved snapshot semantically. Reused enrichment through CV analysis, executed generation only, and made zero provider calls. All 15 generation items failed with missing saved provider output; no Markdown/PDF artifacts were produced. Replay evidence: `C:/tmp/fitcv-mycvs-stage-replay-20261203-131455-70cf91ec/summary.json`; stage trace: `artifacts/live_run_e86e1aaa-2769-441b-9184-965252d6f494/cv-generation-trace.json`. Acceptance remains open because no current artifact exists to validate.
  - Direct generation-only probe (2026-12-03): reused one saved `ready_for_generation` analysis record and the matching profile snapshot; provider generation ran, but validation rejected the item because structured skill `power bi` did not match profile term `microsoft power bi`. No accepted Markdown or PDF resulted. Draft artifacts remain in `C:/tmp/fitcv-mycvs-direct-generation-20261203/`; do not treat them as acceptance proof. Alias remediation would affect shared skill canonicalization (GitNexus impact: HIGH, 65 impacted symbols) and needs separate review; acceptance stays open.
  - Renderer follow-up (2026-12-03): the direct probe omitted `FITCV_MYCVS_EXTERNAL_RENDER_ENABLED=1`, so it selected native `pandoc`/`xelatex` instead of the release-pinned bundled myCVs converter; `config/runtime/control_plane.yaml` owns model/provider routing and has no renderer setting. Re-rendered the exact validated Markdown without provider calls with the documented opt-in. The selected converter and stylesheet matched `config/policy/mycvs_v1_release.json`; render proof passed with matching content checksum and one A4 page (`594.96 x 841.92 pt`). Artifact: `C:/tmp/fitcv-mycvs-pinned-render-20261203/cv.pdf`; PDF SHA-256 `c2aab9362e73ba32362605e268c76860113cc5b2e9aa6f6e8a985b11db9d81bc`. Task 4.2 remains open pending full content-checklist and item-isolation proof.
- [x] 4.3 Run focused CV projection/render tests, strict OpenSpec validation, repository checks, and GitNexus change analysis; report any remaining acceptance gap without modifying unrelated untracked files.
  - Verification (2026-12-03): `python -m pytest tests/test_cv_generator.py tests/test_cv_render_acceptance.py tests/test_mycvs_renderer.py tests/test_llm_runtime.py tests/test_pipeline_agentic_late_stage.py -q` passed (261 tests); `openspec validate complete-mycvs-content-projection-review --strict --json` passed; `git diff --check` was clean; GitNexus `detect_changes --scope all` reported 7 changed symbols across 2 files, low risk, with no affected processes.

## 5. Close review-discovered Project-description gaps (#160)

- [x] 5.1 Apply one identity-only overview display rule to both composition-backed and compatibility serializers; test exact title, title-plus-subtitle, punctuation/case variants, and preservation of meaningful grounded prose.
- [x] 5.2 Keep rejected identity-only values out of canonical projection and fallback resolution; use substantive canonical context/business value or the existing grounded generated overview, otherwise omit with an item-level diagnostic and continue independent items.
- [x] 5.3 Validate the actual standalone Project paragraph between metadata and bullets using structured composition as content authority; prove headings/bullets elsewhere cannot satisfy it and grounded paraphrases remain valid.
- [ ] 5.4 Re-run matching production Markdown/PDF acceptance through existing task 4.2 after implementation; do not close #160 without current artifact identity, compliant Markdown, and one-page A4 proof.
  - Evidence: See task 4.2. Matching Markdown/PDF artifacts were verified, but none met one-page A4 acceptance; keep this task open and do not close #160.
## 6. Enable grounded editorial compression

- [x] 6.1 Update the existing CV-writing request with concise Project-description, non-duplication, relevant-evidence prioritization, and approximate whole-document budget guidance; verify prompt-contract tests and confirm no new provider call or hard count gate.
- [x] 6.2 Let generated grounded Project prose replace longer canonical wording in CV composition without mutating profile data; verify with regression tests for shorter rewrites and unchanged canonical evidence.
- [x] 6.3 Remove literal canonical-description matching from rendered Markdown validation while preserving paragraph-position and substantive-content checks; verify grounded paraphrase acceptance and title/bullet false-positive rejection.
- [x] 6.4 Verify item-scoped writer/validation failure retry and continuation behavior with the project-native focused suite; only shared/global failures may abort the stage/run.
  - Evidence (2026-12-03): prompt-contract assertion confirms approximate ~580-word target is guidance only; prompt rendering makes no provider request. Composition regression confirms shorter grounded Project overview replaces longer canonical wording while canonical profile remains byte-for-byte unchanged. Validator regression accepts the generated paraphrase over canonical text and rejects omission when a bullet repeats that wording. Existing LLM runtime tests prove retry on malformed provider output and retry to policy exhaustion on invalid validation; pipeline test proves exhausted item failure persists with `scope=item` while sibling job completes. Verification: 223 focused tests passed; strict OpenSpec validation passed. No provider calls made.

## 7. Incorporate attached review findings

- [x] 7.1 Update `config/policy/mycvs_v1_release.json` to match the bundled converter and stylesheet hashes; add regression coverage that computes asset hashes from disk and compares them with the manifest; run renderer integrity tests.
- [x] 7.2 Add one structured education-detail serializer used by compatibility and composition paths; prove subjects, GPA/grading scale, and thesis stay on separate lines after normalization and rendered HTML/PDF conversion.
- [x] 7.3 Reuse a conservative technical display-name resolver for project tags, Skills, and certificate Focus; cover lowercase inputs, acronyms, mixed-case products, unknown labels, and unchanged canonical values.
- [x] 7.4 Canonicalize the Skills category to `Tools & Frameworks`, retain `Tools` as a compatibility input alias, and update validator/fixture tests for exact rendered category.
- [x] 7.5 Preserve official Experience titles and accept generated functional clarifiers only with authorized support references linked to that same role; cover valid, foreign-record, missing, and sparse evidence cases without CV failure.
- [x] 7.6 Extend certificate Focus projection to already-admitted typed evidence linked to the certificate; cover relevance ranking, six-topic cap, fewer-than-three behavior, and exclusion of names/generic details.
- [x] 7.7 Prevent Project descriptions from duplicating their own bullets through existing grounded composition; test distinct supported fallback and omission when evidence is sparse.
- [x] 7.8 Maintain separate complete-evidence and sparse-evidence fixtures; add checklist-oriented end-to-end coverage across projection, planning, serialization, normalization, renderer, labels, and evidence provenance.
  - Evidence (2026-12-03): existing `mycvs_v1_expected.md` and complete profile path provide the checklist-oriented projection/plan/normalize/render/validate golden; added a separate sparse profile fixture and regression for identity-only projection without unsupported records. Focused CV, agentic-generation, and renderer suites: 172 passed.
- [x] 7.9 Re-run representative real-data Markdown/PDF acceptance after implementation; retain tasks 4.2 and 5.4 as open unless matching current artifact identity proves checklist validity and one-page A4 output.

  - Evidence (2026-12-03): renderer integrity, education serialization, display casing, Skills alias/cap, role-linked clarifier, linked certificate Focus, and Project non-duplication regressions pass in focused suites (192 passed). Real-data acceptance replay remains noncompliant: current saved Markdown/PDF pairs render on A4 but span 3 pages, so tasks 4.2 and 5.4 stay open.

- [x] 7.10 Accept rendered `Power BI` as supported when candidate inventory contains `Microsoft Power BI`, without broadening global skill canonicalization; prove regression and rerun retained real-data generation.
  - Evidence (2026-12-03): focused regression passes; `tests/test_validator.py`: 66 passed. Replayed retained real analysis record and profile snapshot to `C:\tmp\fitcv-mycvs-direct-generation-rerun-20261203`; validation now passes and Markdown was produced (SHA-256 `0c1f4e1b952b7dbfbac3a1d95a6c857f01ca5c6e6ba2a779de205f4d07771175`). Renderer returned `pdf_failed`; diagnostic PDF exists but spans 3 A4 pages, so one-page acceptance tasks remain open.

  - Correction (2026-12-03): prior `pdf_failed`/3-page result came from the default native renderer, not the pinned myCVs renderer. The exact same Markdown rendered successfully through the pinned converter as recorded under task 4.2; no source-code renderer defect found.


## 8. Resolve production language and editorial composition defects

- [ ] 8.1 Reproduce mixed-language fallback and locale-formatted metric cases from the attached review; add regression tests before changing composition. Resolve narrative language with explicit requirement precedence, then primary JD language, and propagate it through existing writer, normalization, and validation paths.
- [ ] 8.2 Align functional-clarifier prompt/schema/merge behavior; accept only same-role authorized evidence references and preserve official role titles. Test supported, foreign-role, missing-reference, and sparse-evidence cases.
- [ ] 8.3 Reproduce German/English relevance and requirement-extraction failures; correct existing retrieval/extraction boundaries so equivalent concepts rank comparably without new provider stages or mandatory-match gates.
- [ ] 8.4 Reuse existing terminology normalization consistently across project tags, Skills, certificate Focus, and safe narrative terms; preserve unknown/intentional casing and canonical values.
- [ ] 8.5 Verify Focus topic assembly occurs before relevance ranking and six-topic cap, using only explicit or already-admitted evidence linked to the certificate; cover sparse and unrelated evidence.
- [ ] 8.6 Reproduce repetitive and reordered experience bullets; correct existing composition to preserve same-role evidence linkage, metrics, relevance, and safe deduplication. Keep failures item-scoped.
- [ ] 8.7 Run representative German and English end-to-end production acceptance against the full checklist and matching pinned-render artifacts. Record actual defects and leave any unmet one-page or content-quality criterion open; do not infer acceptance from unit tests or structural validation.
