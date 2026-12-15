# Design

## Context

The semantic matcher and evidence-selection helper are shared by requirement-aware Shortlisting and CV Generation, but current configuration and settings ownership are nested under `cv_analysis`. The current runtime selects requirement-aware Shortlisting. Ranking retains structured-factor and preference-component diagnostics under the holistic-only baseline. The synchronized OpenSpec inventory has no existing capability for shared retrieval settings, ranking-settings presentation, or selectable shortlist strategies, so this change defines three focused capabilities.

## Goals / Non-Goals

**Goals:** Give shared retrieval a canonical owner; preserve source precedence, scoring, selection, fallback, history, and reuse behavior; make UI ownership truthful; maintain non-destructive compatibility; govern shortlist rollback modes.

**Non-Goals:** Reimplement retrieval, change shortlist or CV-generation decisions, reactivate CV Analysis, change the ranking baseline, or remove legacy shortlist modes in this change.

## Decisions

1. **Use `evidence_retrieval` as the canonical owner.** Move shared controls to `evidence_retrieval.semantic_alignment.*`, `evidence_retrieval.experience_evidence_mode`, and `evidence_retrieval.selection_policy`. Keep `channel_pool_size` within `semantic_alignment` because it bounds those channel candidates. Update default policy ownership to `config/policy/evidence_retrieval.yaml`. Keep one shared contract for both active callers.

2. **Normalize aliases within each configuration source before merging sources.** Preserve the source precedence already used by the application; inventory and record its exact order before migration. Within a source layer, a present canonical value wins over its legacy alias for the same setting. An explicit legacy value outranks a canonical value supplied only by a lower-priority default. Merge nested objects per leaf, preserving explicit `false`, `0`, and empty-but-valid values. Resolve old and new policy files under the same established source precedence; do not make namespace choice override source priority. New writes and snapshots use canonical keys; old snapshots retain their historical interpretation.

3. **Keep one retrieval implementation and pass normalized settings explicitly.** Requirement-aware Shortlisting and CV Generation use the same normalized retrieval contract. Do not copy semantic scores, channel weights, or candidate-pool logic into stage modules. Any retained historical CV Analysis caller uses the same compatibility-normalized helper.

4. **Preserve historical execution and reuse safely.** Historical runs use their captured effective settings and the defaulting semantics in force for that snapshot; current defaults must not silently replace historical values. Preserve pre-migration fingerprints and lookup compatibility through a version-aware mapping without rewriting snapshots. Verify actual lookup against persisted pre-migration fixtures. If equivalence or eligibility cannot be proven, recompute rather than reuse a potentially mismatched artifact. Namespace-only changes must not invalidate reuse when semantic identity is demonstrably equal.

5. **Remove Preference Fit Balance from the settings surface, preserve its historical data.** Do not display it as editable or read-only current settings. Preserve already stored values and historical diagnostics. Ignore incoming legacy attempts to change these fields while preserving their stored values; such fields must not cause unrelated valid settings updates to fail. Do not change current structured-fit diagnostic computation or final holistic scoring.

6. **Keep Factor Weights visible as read-only diagnostics.** Label them as structured-fit diagnostic/reserved values: they may feed diagnostic calculations, but do not influence the current holistic final score. Do not imply that they are wholly unused.

7. **Preserve shortlist modes through this change.** Keep `legacy_retrieval_v1` and `legacy_production_v1` selectable and behavior-compatible throughout this migration. Record the accountable rollback owner, current window state, measurable exit criteria, approval mechanism, and evidence location. Closing the window makes removal eligible; it does not itself disable modes. A separate approved and implemented change removes them and aligns settings-schema defaults with the promoted runtime strategy and policy.

8. **Preserve retired-setting compatibility without exposing it.** Keep `cv.workflow.*`, `stage_runtime.cv_analysis.concurrency`, and `reuse.cv_analysis.enabled` hidden and non-selecting. Preserve their stored values across unrelated settings writes, ignore them for active execution and reuse decisions, and do not let obsolete values block otherwise valid settings loads. Keep these families distinct from migrated retrieval aliases. Remove compatibility handling only after a defined migration or expiry policy covers stored settings and historical snapshots.

## Observed ownership and precedence matrix

| Setting family | Current owner and consumers | Current defaults / surface | Migration contract |
|---|---|---|---|
| Semantic alignment | `cv_analysis.semantic_alignment.*`; shared `retrieve_evidence_bundle` consumers include requirement-aware Shortlisting, CV Generation, embeddings, and retained compatibility paths. | Runtime policy default is enabled; static schema/in-code fallback is disabled. Supported model is `text-embedding-005`; channel pool defaults to 4. Lexical/semantic weights: required skill .70/.30, role .60/.40, responsibility .25/.75, domain .40/.60. `channel_pool_size` is absent from the React Pipeline Settings projection. | Move to `evidence_retrieval.semantic_alignment.*`; preserve resolved model, toggle, channel weights, pool bounds, and disabled-control values. |
| Experience evidence | `cv_analysis.experience_evidence_mode`; evidence retrieval and CV Generation handoff consume the resolved mode. | Supported values are `loose`, `full`, and `strict`; current fallback is `full`. | Move to `evidence_retrieval.experience_evidence_mode`; preserve captured historical values and fallback semantics. |
| Evidence selection | `cv_analysis.selection_policy` in the legacy policy file; shared evidence selection uses its weights, bonuses, quotas, and trimming. It is not currently exposed in the Pipeline Settings schema/UI. | Current policy/evidence defaults include channel weights .40/.30/.15/.15, requirement gain .10, configured selection bonuses/factors, and the declared quotas/trimming. `build_cv_analysis_contract_fingerprint` includes retrieval selection inputs. | Move to `evidence_retrieval.selection_policy.*`; preserve every supported field, current outputs, and fingerprint participation. |
| Preference Fit Balance | `ranking_policy.declared_preference_component_weights.{domain,role_family,work_mode}`; currently projected as editable Pipeline Settings and retained in run diagnostics. | These changes do not affect shortlist admission or the current holistic final score. | Remove from the settings surface, preserve stored/historical values, and ignore legacy write attempts without rejecting unrelated updates. |
| Factor Weights | `ranking_policy.structured_factor_weights.*`; React marks the fields read-only, while the control-plane schema/Jinja settings projection still offers an editable management route. Structured-fit diagnostics consume them; the holistic final score does not. | Diagnostic-only structured-fit values under the current baseline. | Read-only everywhere; label the diagnostic contribution and lack of effect on final score accurately. |
| Shortlist modes | `pipeline.shortlist_strategy` and `pipeline.shortlist_policy`; runtime defaults are `core_pareto_evidence_v1` and `requirement_aware_v1`, while legacy values remain available. | A promotion record preserves legacy rollback targets and lists unresolved evaluation gates in `docs/superpowers/evidence/2026-11-22-fitcv-shortlist-promotion-override.json`. | Keep legacy modes available through this change and until a separate approved removal change is implemented. No closure state or accountable operational owner is recorded in that artifact. |
| Retired CV settings | Backend-declared `cv.workflow.*`, `stage_runtime.cv_analysis.concurrency`, `reuse.cv_analysis.enabled`, and `preference_optimization.*` keys. | Hidden from active projections, but settings-store decoding currently prunes rows not in the live schema, including retired values. | Preserve stored retired rows through compatible settings reads/writes; exclude them from active execution and reuse decisions; do not make valid active settings loads fail. |

`build_cv_analysis_contract_fingerprint` covers experience mode, semantic settings, selection policy, and evidence-related policy inputs; stage reuse additionally requires matching input, candidate, config, policy, and source-scope identity. Preference Fit and Factor Weight fields are outside that evidence contract; whether other ranking/config fingerprints include them must be verified before changing any fingerprint inputs.

Existing verification surfaces identified for the inventory are `tests/test_config.py`, `tests/test_evidence.py`, `tests/test_pipeline_stage_runner.py`, `tests/test_pipeline_agentic_late_stage.py`, `tests/test_fitcv_cp/test_settings_schema.py`, `tests/test_fitcv_cp/test_settings_store.py`, `tests/test_fitcv_cp/test_app.py`, and `frontend/src/test/pipeline-settings.test.tsx`.

Current source precedence is: caller/environment YAML is normalized first; `load_config` then backfills missing top-level keys from the ordered policy candidates (it does not deep-merge nested objects across an already-present top-level section). The control-plane settings schema derives runtime defaults from that base config; persisted active settings overlay the base config for a new run; explicit per-run overrides overlay persisted settings. The resulting effective settings are snapshotted. `_load_run_effective_config_snapshot` prefers a run's stored snapshot and only falls back to `load_config(run.config_path)` when no usable snapshot exists.

During migration, normalize canonical and legacy aliases within each source layer, preserving that established layer order. A canonical default from a lower-priority policy source must not replace an explicit legacy value from a higher-priority source. Within one layer, explicitly present canonical leaf values win over their legacy aliases; `false` and `0` count as present. Do not generalize deep merging to unrelated config sections. Capture baseline behavior before changing how partial retrieval objects resolve.

### Captured behavioral baseline

The requested baseline capture preceded implementation in the planned sequence, but the coordinator recovered this change after source edits had already begun. To retain reproducible baseline evidence, legacy inputs and historical snapshots are now pinned in characterization tests; no production run output was captured before implementation. This is a sequencing deviation, and the expected values below are grounded in the runtime policy and deterministic fixtures.

- `tests/test_evidence.py::test_canonical_retrieval_settings_preserve_selected_cv_evidence` compares selected CV evidence, selected IDs, and selection policy under the legacy and canonical paths.
- `tests/test_pipeline_stage_runner.py::test_requirement_aware_shortlist_assesses_full_pool_before_compact_selection` pins the supported assessment state and evidence IDs; `test_requirement_aware_shortlist_display_selection_does_not_change_assessment` pins coverage and diagnostic fingerprints across display-selection sizes.
- `tests/test_evidence.py::test_retrieve_evidence_bundle_preserves_selection_and_debug_schema_contract` pins selected evidence and diagnostic trace/telemetry shape.
- `tests/test_evidence.py::test_pre_migration_run_snapshot_retains_its_retrieval_contract_fingerprint` pins the legacy fingerprint `e4033e383bf3fe6706b7148621f7b4d0c4a13046363c67802987bdc5292da9e8` and its strict-mode, disabled-semantic, and zero-selection-weight inputs.
- `tests/test_evidence.py::test_pre_migration_cv_analysis_snapshot_is_reused_by_real_analysis_lookup` exercises exact historical reuse and recomputation after a retrieval-policy change. `tests/test_pipeline_stage_runner.py::test_pre_migration_coverage_snapshot_without_retrieval_identity_is_recomputed` exercises the safe rejection path for an artifact without retrieval identity.
- `tests/test_fitcv_cp/test_app.py::test_historical_ranking_diagnostics_and_legacy_snapshot_remain_readable` pins historical structured-fit and preference-fit diagnostics while reading a legacy run snapshot.

Verification notes: The settings/API worker had already implemented per-source normalization in run assembly before the backend follow-up. The follow-up's pre-change tests passed, correctly confirming that behavior was already present; it added run-assembly regression coverage and did not modify production code. No browser E2E run was performed; frontend behavior was verified through the repository's focused Vitest suite and TypeScript check.

## Risks / Trade-offs

- **An alias migration changes effective values** → Record a source and per-setting precedence matrix; test partial objects, explicit false/zero, and conflicting old/new policy sources.
- **Namespace movement invalidates reuse** → Keep historical fingerprints, test lookup using pre-migration artifacts, and recompute whenever compatibility is uncertain.
- **Hidden settings disappear during an unrelated save** → Add round-trip tests proving preserved legacy values survive and remain non-selecting.
- **Preference Fit Balance legacy payloads break settings saves** → Ignore those requested changes, preserve stored values, and verify unrelated fields still save.
- **Factor Weights appear to affect final ranking** → State both their diagnostic role and lack of effect on holistic final score.
- **Rollback options are disabled before an approved removal** → Keep both legacy modes throughout this change; window closure alone changes no runtime behavior.

## Migration Plan

1. Before moving defaults, inventory every setting with old/new paths, effective defaults, valid values, sources and precedence, runtime consumers, UI/API projection, historical-read behavior, and fingerprint participation. Compare all existing synchronized capabilities and record why none owns these contracts. Capture current shortlist/CV evidence, ranking diagnostics, and persisted historical fingerprint/reuse fixtures.
2. Finalize the source-precedence matrix, compatibility behavior for legacy settings writes, retired-key round trips, and rollback-window governance before changing schema or defaults.
3. Add canonical `evidence_retrieval` policy ownership together with per-source legacy normalization as one migration boundary. Keep explicit old values from being shadowed by new defaults.
4. Migrate Shortlisting and CV Generation to the normalized contract. Preserve historical snapshot semantics and existing fingerprint lookup; only reuse when equivalence is proven.
5. Update settings UI/API to expose shared retrieval controls, remove Preference Fit Balance from the surface, preserve its legacy values, keep Factor Weights read-only and accurately described, preserve hidden retired keys, and preserve semantic settings while controls are disabled.
6. Audit and record legacy shortlist rollback owner/state/exit criteria/evidence. Keep the options. If the rollback window has closed, propose mode removal and schema-default alignment in a separate approved change.
7. Verify old/new configuration parity, historical reuse lookup, settings round trips, and the OpenSpec change. Do not rewrite historical snapshots.

## Open Questions

- The promotion record preserves the rollback targets and five blocked evaluation gates but does not name an operational rollback owner or record window closure. The accountable approval authority is the repository owner/user; treat the window as open until that authority records closure. Exit criteria are: each preserved gate has explicit pass evidence linked from updated promotion evidence, followed by a separate approved OpenSpec removal change. Until then, legacy modes remain supported. Evidence location: `docs/superpowers/evidence/2026-11-22-fitcv-shortlist-promotion-override.json`.
