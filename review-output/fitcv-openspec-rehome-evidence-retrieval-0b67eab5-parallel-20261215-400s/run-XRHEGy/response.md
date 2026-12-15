I found actionable specification/planning issues at the pinned revision. The most important problems are ownership boundaries, incomplete migration semantics, and rollback governance.

High — The new capability takes ownership of behavior outside candidate-evidence retrieval, contradicting the proposal’s capability boundary. The proposal says candidate-evidence-retrieval owns shared retrieval settings and that no existing capability is modified; it also calls the legacy shortlist-option audit informational and explicitly says it does not change shortlist behavior. Yet the capability spec normatively governs both Preference Fit Balance / Factor Weights presentation and the availability/removal of legacy shortlist modes. 
proposal.md §Capabilities/Impact, lines 19–29, 
spec.md lines 41–68. This creates unclear source-of-truth ownership: future ranking or shortlist-policy changes could correctly update their own capability while leaving this retrieval capability contradictory. Correction: keep this capability limited to retrieval ownership/compatibility, and express ranking-control presentation and shortlist rollback governance as modifications to their owning capabilities; alternatively, explicitly expand this capability’s ownership in the proposal rather than claiming Modified Capabilities: None.

High — experience_evidence_mode and selection_policy are part of the promised migration but lack equivalent normative and regression coverage. The proposal explicitly lists experience-evidence mode and evidence-selection policy among the settings being rehomed, and the design assigns exact canonical paths to them. 
proposal.md lines 9–13, 
design.md Decision 1, line 15. The spec, however, only names the semantic toggle/model/weights/pool explicitly; experience_evidence_mode is never named, and selection is only mentioned generically. Task 3.3 likewise tests semantic alignment, model, weights, and pool bounds but neither of these two settings. 
spec.md lines 9–31, 
tasks.md lines 17–19. An implementation could therefore migrate semantic matching correctly while changing experience filtering or evidence selection and still satisfy the explicit scenarios. Correction: add scenarios and parity tests for both settings, including their canonical paths and their observable selection/fallback effects.

High — The rollback-window requirement is normative but the rollback window itself has no defined, verifiable governance state. The spec says the legacy modes SHALL remain selectable only while the rollback window is open and SHALL be removed once exit criteria are met and a separate change is approved. 
spec.md lines 57–68. But the owner and exit criteria are not defined anywhere in the change—they are something task 5.2 is supposed to discover and record later—while the design simultaneously declares “Open Questions: None.” 
design.md lines 25, 43–48, 
tasks.md line 31. There is consequently no acceptance-testable answer to “is the window open at implementation time?” Correction: make the audit a prerequisite and record the authoritative owner, current state, exit conditions, and evidence location in the design/spec before making availability conditional on that window; or keep the entire rollback rule non-normative in this change.

Medium — Compatibility precedence is defined only at namespace level, not across the actual configuration sources being migrated. The design requires migration of both legacy cv_analysis keys and old policy-file values, but only says canonical values win “when both namespaces are present.” 
design.md Decision 2, line 17. The spec’s conflict case similarly covers canonical-versus-legacy values without distinguishing saved user settings, historical snapshots, old policy defaults, canonical policy defaults, or explicit overrides. 
spec.md lines 49–55, 70–73. Task 2.2 explicitly includes policy-file values, so this is not hypothetical. 
tasks.md lines 11–13. A different merge/normalization order could cause a legacy policy default to override an explicit saved value and alter retrieval/fingerprints. Correction: specify and test a complete precedence matrix for every migrated source before normalization.

Medium — Retired-setting compatibility is stronger in the design/tasks than in the normative spec. The design specifically names cv.workflow.*, stage_runtime.cv_analysis.concurrency, and reuse.cv_analysis.enabled, requiring them to remain hidden and non-selecting; task 5.1 additionally requires them to be ignored for execution and not prevent old settings from loading. 
design.md Decision 7, line 27, 
tasks.md line 30. The spec merely says generic retired CV Analysis settings remain hidden and “do not select a deprecated execution stage.” 
spec.md lines 75–77. That still permits, for example, an obsolete concurrency/reuse key to fail validation or influence active reuse without literally selecting CV Analysis. Correction: elevate the stronger task/design guarantees into the capability spec and identify the retired key families covered by compatibility.

Medium — Preference Fit Balance has no single presentation/write contract. Factor Weights are clear: visible, read-only, diagnostic/reserved. Preference Fit Balance is not: the proposal/design say remove it from editable Pipeline Settings, while the spec only says editable controls are omitted / it cannot be edited. That still allows a read-only Preference Fit display. More importantly, task 4.2 accepts either having legacy writes “rejected or omitted,” which are observably different API behaviors. 
design.md Decision 5, line 23, 
spec.md lines 41–47, 
tasks.md lines 23–25. Rejecting an old-client settings payload could break migration compatibility; silently ignoring it has different semantics. Correction: explicitly choose whether Preference Fit is hidden or displayed read-only, and choose one API behavior for incoming legacy writes while preserving historical read compatibility.

Low — The checklist creates an unsafe intermediate dependency and the spec mis-nests two compatibility scenarios. Task 2.1 moves defaults/schema ownership first and task 2.2 adds legacy normalization afterward. 
tasks.md lines 9–13. If checklist items are expected to leave the branch valid independently, 2.1 can temporarily make legacy-only configurations fail or change defaults before the compatibility bridge exists; the design migration plan effectively treats the two operations as one migration step. Also, the canonical-vs-legacy conflict and retired-settings scenarios are currently nested beneath “Legacy shortlist modes are governed by the rollback window”, even though neither scenario concerns shortlist rollback. 
spec.md lines 57–77. Correction: establish compatibility normalization before—or atomically with—the schema/default move, and relocate those two scenarios under dedicated migration/retired-setting requirements.

The .openspec.yaml itself has no actionable issue from this review.

Review limit: I reviewed the five listed artifacts at exactly 0b67eab5233d2a6819b4398e9d761698e2534f63 and did not modify anything or dispatch another review. Because the requested scope was these change artifacts, I did not independently audit the implementation or every pre-existing synchronized capability; therefore the proposal’s assertion that no existing synchronized spec owns shared retrieval settings is not independently verified here.
