OpenSpec review: rehome-shared-evidence-retrieval-settings

Repository: longdang193/fitcv
Reviewed commit: 0b67eab5233d2a6819b4398e9d761698e2534f63
Scope: Read-only specification and implementation-plan review.

Verdict: Changes recommended before implementation
High severity
3
Medium severity
5
Low severity
1
The architectural direction is sound. However, the migration contract, historical reuse guarantees, rollback governance, and acceptance criteria need further clarification to prevent unintended behavioral changes.
High-severity findings
F01 — Migration precedence is incomplete across configuration sources

HIGH · Configuration compatibility

References:

design.md — Decision 2, L17

tasks.md — Tasks 1.3, 2.1–2.2

spec.md — Canonical and legacy values conflict, L70–73

Problem: The design establishes canonical-over-legacy precedence but does not distinguish explicitly configured canonical values from automatically populated canonical defaults.

It also does not specify how namespace precedence interacts with existing configuration-source precedence.

Consider this illustrative configuration:

Configuration source

	

Semantic alignment




New canonical policy default

	

Enabled




Explicit legacy user setting

	

Disabled




Explicit canonical user setting

	

Absent

If defaults are populated before legacy normalization, the canonical default could incorrectly override the user's existing explicit preference.

Other unresolved cases include partially migrated nested objects, simultaneous old and new policy files, and explicit false or zero values.

Risk: Existing installations could silently change retrieval behavior after upgrading, affecting Shortlisting admission and CV evidence selection.

Recommended correction: Define migration at the individual setting level. Preserve existing configuration-source priority, distinguish explicit values from defaults, and apply canonical-over-legacy precedence within the appropriate source layer.

Add migration fixtures covering partial objects, explicit false/zero values, legacy overrides of new defaults, and conflicting policy files.

F02 — Historical reuse identity is promised without a complete compatibility mechanism

HIGH · Reuse and historical execution

References:

design.md — Decision 4, L21

design.md — Migration Plan, L39–44

tasks.md — Task 2.3, L13

Problem: The design requires equivalent legacy and canonical configurations to preserve reuse eligibility. However, normalizing both configurations with the new implementation only proves equivalence under the new implementation.

It does not necessarily preserve compatibility with fingerprints already persisted by the old implementation.

Required compatibility verification

The capability specification also contains no explicit requirement governing fingerprint stability, despite this being a central design guarantee.

Risk: Implementation could pass the proposed normalization tests while invalidating historical reuse artifacts and causing unnecessary retrieval or CV-generation work.

Recommended correction:

Add a normative reuse-compatibility requirement and require fixtures containing fingerprints and reuse artifacts generated before migration. Verify actual reuse lookup, not merely equality between two newly computed fingerprints.

Also specify that historical execution uses the effective settings captured by the historical run rather than substituting current defaults.

F03 — Legacy shortlist rollback governance contains an unresolved lifecycle contradiction

HIGH · Rollback compatibility

References:

design.md — Decision 6, L25

tasks.md — Task 5.2, L31

spec.md — Legacy shortlist modes are governed by the rollback window, L57–68

Problem: The specification requires legacy modes to remain selectable only while the rollback window is open. However, their removal requires a separate approved change.

This leaves an undefined intermediate state: the rollback window has closed, but the removal change has not yet been approved or implemented.

Lifecycle state

	

Required behavior




Rollback window open

	

Retain legacy modes




Window closed, removal pending

	

Undefined




Removal change approved and implemented

	

Remove legacy modes

Furthermore, the owner and exit criteria are only scheduled for discovery during implementation. They are not yet established.

Risk: An implementation may prematurely disable legacy modes, retain them indefinitely, or inconsistently reject stored legacy configurations. This conflicts with the explicit non-goal of changing shortlist behavior in this migration.

Recommended correction: State that legacy modes remain supported throughout this change. Closing the rollback window makes them eligible for removal through a subsequent approved change; it does not itself disable them.

Require the audit to record the accountable owner, current window status, measurable exit criteria, approval mechanism, and compatibility verification evidence.

Medium-severity findings
F04 — Preference Fit Balance write behavior is ambiguous and may compromise diagnostic preservation

MEDIUM · Settings API compatibility

References:

design.md — Decision 5, L23

tasks.md — Task 4.2, L24

spec.md — Inactive ranking controls, L41–47

Problem: Task 4.2 permits writes to be either rejected or omitted. These are materially different API contracts.

The design also requires preservation of existing ranking diagnostics, but does not clearly distinguish historical artifact compatibility from continued use of legacy values in newly generated diagnostic fields.

Risk: Saving unrelated Pipeline Settings could reject an otherwise valid legacy payload, discard stored Preference Fit Balance values, or unintentionally change newly generated ranking diagnostics.

Recommended correction: Define explicit behavior for:

Existing persisted Preference Fit Balance values.

Legacy clients submitting those values.

Unrelated settings updates.

Historical diagnostic reads.

Diagnostic computation in new runs.

A practical approach is to remove ordinary editability, preserve stored values on unrelated saves, and consistently handle explicit attempts to change retired values without changing current diagnostic semantics.

F05 — Experience-evidence mode and selection policy lack explicit behavioral requirements

MEDIUM · Capability coverage

References:

proposal.md — What Changes, L9

design.md — Decision 1, L15

spec.md — Shared evidence retrieval and semantic alignment, L9–31

tasks.md — Task 3.3, L19

Problem: The proposal explicitly migrates experience-evidence mode and selection policy, but the behavioral scenarios and detailed regression tasks concentrate on semantic alignment.

Migrated setting

	

Explicit behavioral scenario




Semantic-alignment toggle

	

Yes




Embedding model

	

Yes




Channel weights

	

Yes




Channel-pool size

	

Yes




Experience-evidence mode

	

Missing




Evidence-selection policy

	

Missing

General retrieval parity requirements provide some coverage, but do not establish that each of these settings remains effective after migration.

Risk: One of the migrated controls could be ignored, incorrectly defaulted, or connected to only one consumer while representative parity fixtures still pass.

Recommended correction: Add scenarios and focused regression tests for supported experience-evidence modes and selection-policy values, including their legacy-to-canonical mappings and existing effects on applicable callers.

Do not introduce new retrieval algorithms or policy semantics.

F06 — Retired settings lack a preservation contract for ordinary settings writes

MEDIUM · Retired-setting handling

References:

design.md — Decisions 2 and 7, L17 and L27

tasks.md — Task 5.1, L30

spec.md — Retired settings remain in stored configuration, L75–77

Problem: The design protects the following retired settings from premature deletion:

cv.workflow.*
stage_runtime.cv_analysis.concurrency
reuse.cv_analysis.enabled

However, the specification only requires them to remain hidden and non-selecting. It does not require existing stored values to survive unrelated settings updates.

The canonical-only write rule also needs to distinguish migrated retrieval aliases from unrelated retired settings that must remain preserved.

Risk: A settings API implementation that reconstructs stored configuration from the visible settings schema could silently delete hidden legacy values without violating the current capability scenarios.

Recommended correction: Explicitly separate migrated aliases, hidden retained values, and active canonical settings. Require non-destructive settings round trips and ensure malformed or obsolete retired values cannot affect active execution or prevent otherwise valid settings from loading.

F07 — Current ownership and behavior inventory is not a sufficiently strong migration gate

MEDIUM · Implementation planning

References:

proposal.md — Why and Modified Capabilities, L5 and L23–25

design.md — Migration Plan, L39–41

tasks.md — Section 1, L3–7

Problem: Task 1.1 appropriately requires a caller map. However, it does not explicitly require a completed per-setting ownership and migration inventory before Task 2.1 moves the defaults.

The design requires effective-default capture and historical fingerprint fixtures, but these are not fully represented in the corresponding preparation tasks.

The proposal also declares that no existing synchronized capability owns shared retrieval settings. That assertion is not demonstrated within the reviewed artifacts.

Risk: Implementation may overlook configuration sources, settings projections, historical readers, existing capability requirements, or diagnostic-only consumers. Discovering these after schema migration increases the risk of rework and divergent settings ownership.

Recommended correction: Make a completed ownership matrix an explicit prerequisite for migration. It should identify each setting's old path, new path, effective default, supported values, configuration sources, runtime consumers, UI/API projection, historical-read behavior, and fingerprint participation.

Check existing synchronized capabilities for overlapping requirements before confirming that no modified capabilities are necessary.

F08 — Factor Weights and disabled semantic controls need stronger presentation invariants

MEDIUM · UI and behavior preservation

References:

design.md — Decision 5, L23

tasks.md — Tasks 4.3–4.4, L25–26

spec.md — Settings presentation, L33–47

Problem: The specification describes Factor Weights as diagnostic, reserved, or inactive without explicitly distinguishing their possible diagnostic contribution from their lack of influence on final holistic ranking.

Additionally, Task 4.4 requires disabling semantic-match controls when semantic alignment is off, but this behavior is absent from the capability specification.

It is also unclear whether the configured channel weights and model values must remain intact while the controls are disabled.

Risk: The UI could misleadingly imply that Factor Weights are entirely unused, or disabling semantic alignment could inadvertently reset saved settings and change subsequent retrieval behavior when re-enabled.

Recommended correction: Require Factor Weights to be labeled accurately as diagnostic values that do not influence the current final holistic score. Require disabled semantic controls to preserve their stored configuration across saves and toggle-off/toggle-on cycles.

Low-severity finding
F09 — Migration scenarios are incorrectly nested under rollback governance

LOW · OpenSpec structure and traceability

Reference: spec.md — L49–77

Problem: The scenarios Canonical and legacy values conflict and Retired settings remain in stored configuration appear beneath the requirement governing legacy shortlist rollback modes.

Their subject matter is independent of shortlist rollback governance.

Risk: Requirement-to-scenario traceability becomes misleading. Structural OpenSpec validation may pass without detecting incorrect semantic ownership.

Recommended correction: Move the canonical-conflict scenario beneath the legacy evidence-settings migration requirement. Create a separate requirement for retired-setting preservation and non-selection.

Recommended implementation task ordering

The existing task sequence is broadly reasonable. The main improvement is to strengthen the prerequisites and move compatibility decisions ahead of migration.

Establish baseline behavior

Ownership matrix, defaults, caller inventory, historical fingerprints, existing capability overlap.

Finalize compatibility contracts

Source precedence, retired-setting preservation, API writes and rollback governance.

Capture pre-migration regression fixtures

Shortlisting, CV evidence, ranking diagnostics and historical reuse artifacts.

Introduce canonical configuration

Shared schema, policy file and compatibility normalization.

Migrate runtime consumers

Shared retrieval, snapshots, artifact references and fingerprints.

Update Pipeline Settings UI and API

Canonical controls, inactive ranking controls and non-destructive saves.

Verify integrated behavior

Migration parity, reuse compatibility, UI round trips and OpenSpec validation.

Legacy shortlist mode removal should remain outside this implementation sequence and require a separately approved change.

Coverage assessment

Review area

	

Assessment

	

Findings




Shared retrieval ownership

	

Sound direction; inventory incomplete

	

F07




Canonical configuration migration

	

Incomplete precedence rules

	

F01




Historical compatibility and reuse

	

Incomplete verification

	

F02




Preference Fit Balance

	

Ambiguous write contract

	

F04




Factor Weights

	

Presentation needs clarification

	

F08




Retired settings

	

Missing preservation invariant

	

F06




Legacy shortlist rollback

	

Lifecycle contradiction

	

F03




Retrieval behavior parity

	

Partial scenario coverage

	

F05




Task ordering

	

Needs stronger prerequisites

	

F07




OpenSpec structure

	

Incorrect scenario ownership

	

F09

Architectural assessment

The following design decisions are appropriate and should be retained:

Establishing evidence_retrieval as the canonical owner.

Maintaining one shared retrieval implementation.

Preserving requirement-aware Shortlisting and CV Generation behavior.

Removing misleading editable ranking controls without changing the holistic ranking baseline.

Keeping deprecated CV Analysis controls non-selecting.

Deferring legacy shortlist mode removal to a separate change.

Avoiding historical snapshot rewrites.

The proposal does not need an architectural redesign. It primarily needs tighter compatibility contracts and more verifiable acceptance criteria.

Implementation readiness: Resolve F01–F03 before implementation, incorporate F04–F08 into the specification and tasks, and correct F09 during the same documentation revision.

Review limits

All five pinned OpenSpec files were successfully retrieved and reviewed through GitHub. This review was restricted to those artifacts; the underlying implementation, existing synchronized capability specifications, and persisted runtime data were not independently audited. The findings therefore identify confirmed specification gaps and their potential consequences, not verified runtime regressions.

No repository files were modified, no additional reviews were dispatched, and no tests were executed.
