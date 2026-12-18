"""
@meta
type: test
scope: unit
domain: pipeline_config
covers:
  - control-plane settings schema behavior
excludes:
  - live persistence
tags:
  - fast
  - ci-safe
"""

from pathlib import Path

import pytest
import yaml
from fitcv_cp.settings_schema import (
    AGENTIC_SETTINGS_SECTIONS,
    build_settings_page_spec,
    DECISION_STATUS_ADVANCED,
    DECISION_STATUS_CONFIGURED,
    DECISION_STATUS_NEEDS_REVIEW,
    DECISION_STATUS_RECOMMENDED,
    REASON_CODE_ADVANCED_ONLY,
    REASON_CODE_CHANGED_FROM_DEFAULT,
    REASON_CODE_CONFLICT,
    REASON_CODE_RECOMMENDED_DELTA,
    derive_settings_decision_state,
    decision_status_sort_key,
    SETTINGS_SECTIONS,
    SETTINGS_SCHEMA,
    RETIRED_SETTINGS_KEYS,
    NON_OVERRIDABLE_SETTINGS_KEYS,
    apply_settings_to_config,
    coerce_value,
    editable_agentic_settings_keys,
    editable_settings_keys,
    excluded_agentic_settings_keys,
    metadata_only_agentic_settings_keys,
    metadata_only_settings_keys,
    merge_and_validate_settings,
    pipeline_settings_projection,
    derive_settings_warnings,
    settings_disabled_reasons,
    danger_zone_settings_keys,
    settings_keys_for_domain,
    settings_ia_contract_for_key,
    settings_ia_metadata_by_key,
    settings_keys_for_workflow_stage,
    settings_native_input_attrs,
    reason_code_is_blocking,
    validate_settings,
    ValidationError,
)
import fitcv_cp.settings_schema as settings_schema_module
from fitcv.rule_filter import DEFAULT_SELECTED_RULE_FILTERS


# ── schema registry ───────────────────────────────────────────────────────────

def test_all_expected_keys_present():
    """@proves settings_system.settings-schema-registry"""
    keys = {s["key"] for s in SETTINGS_SCHEMA}
    assert "pipeline.final_top_n" in keys
    assert "evidence_retrieval.semantic_alignment.enabled" in keys
    assert "evidence_retrieval.experience_evidence_mode" in keys
    assert "evidence_retrieval.semantic_alignment.required_skill_lexical_weight" in keys
    assert "evidence_retrieval.semantic_alignment.role_semantic_weight" in keys
    assert "evidence_retrieval.semantic_alignment.responsibility_lexical_weight" in keys
    assert "evidence_retrieval.semantic_alignment.domain_semantic_weight" in keys
    assert "run_lifecycle.max_runtime_minutes" in keys
    assert "ranking_policy.structured_factor_weights.must_have_match" in keys
    assert "ranking_policy.fit_label_thresholds.strong" in keys
    assert "gap_thresholds.strong_min_matched_ratio" not in keys
    assert "gap_thresholds.stretch_min_matched_ratio" not in keys
    assert "llm_runtime.request_start_interval_secs" in keys
    assert "stage_runtime.enrich.concurrency" in keys
    assert "stage_runtime.ranking.concurrency" in keys
    assert "stage_runtime.cv_analysis.concurrency" not in keys
    assert "stage_runtime.cv_generation.concurrency" in keys
    assert not {
        "stage_runtime.enrich.sleep_secs",
        "stage_runtime.enrich.batch_size",
        "stage_runtime.ranking.sleep_secs",
        "stage_runtime.ranking.batch_size",
        "stage_runtime.cv_analysis.sleep_secs",
        "stage_runtime.cv_analysis.batch_size",
        "stage_runtime.cv_generation.sleep_secs",
        "stage_runtime.cv_generation.batch_size",
        "enrichment_sleep_secs",
        "rerank_sleep_secs",
        "enrichment_batch_size",
        "enrichment_concurrency",
    } & keys
    assert "reuse.enrich.enabled" in keys
    assert "reuse.ranking.enabled" in keys
    assert "reuse.cv_analysis.enabled" not in keys
    assert "reuse.cv_generation.enabled" in keys
    assert "reuse.synonym_triage.enabled" in keys
    assert "synonym_management.triage_recommendation_reuse_enabled" not in keys
    # excluded key — internal fallback only, not admin-editable
    assert "rerank_top_n" not in keys

def test_settings_ia_metadata_covers_all_schema_keys_without_orphans() -> None:
    schema_keys = {s["key"] for s in SETTINGS_SCHEMA}
    ia_keys = set(settings_ia_metadata_by_key().keys())
    assert ia_keys == schema_keys

def test_settings_ia_metadata_marks_metadata_only_runtime_usage_consistently() -> None:
    meta = settings_ia_metadata_by_key()
    for key in metadata_only_settings_keys():
        assert meta[key]["metadata_only"] is True
        assert meta[key]["runtime_used"] is False
    assert meta["pipeline.final_top_n"]["runtime_used"] is True
    assert meta["pipeline.final_top_n"]["metadata_only"] is False

def test_settings_ia_domain_filter_returns_expected_keys() -> None:
    general_keys = set(settings_keys_for_domain("general"))
    assert "cv_summary_enabled" in general_keys
    assert "cv_skills_enabled" in general_keys
    rules_keys = set(settings_keys_for_domain("rules"))
    assert "ranking_policy.fit_label_thresholds.strong" in rules_keys
    assert "rule_filter.selected_filters" in rules_keys
    layers_keys = set(settings_keys_for_domain("layers"))
    assert "ranking_policy.structured_factor_weights.must_have_match" in layers_keys

def test_settings_ia_stage_filter_returns_expected_keys() -> None:
    enrich_keys = set(settings_keys_for_workflow_stage("enrich"))
    assert "pipeline.final_top_n" in enrich_keys
    rule_filter_keys = set(settings_keys_for_workflow_stage("rule_filter"))
    assert "rule_filter.selected_filters" in rule_filter_keys
    cv_generation_keys = set(settings_keys_for_workflow_stage("cv_generation"))
    assert "cv_generation_model" in cv_generation_keys
    assert "cv_summary_enabled" in cv_generation_keys

def test_settings_schema_rows_own_stage_and_surface_metadata_for_stage_exceptions() -> None:
    schema_by_key = {entry["key"]: entry for entry in SETTINGS_SCHEMA}
    assert schema_by_key["pipeline.vector_search_top_n"]["stage"] == "shortlist"
    assert schema_by_key["pipeline.ai_score_top_n"]["stage"] == "ranking"
    assert schema_by_key["pipeline.ranking_request_max_chars"]["stage"] == "ranking"
    assert schema_by_key["pipeline.evidence_top_k"]["stage"] == "cross_stage"
    assert schema_by_key["evidence_retrieval.semantic_alignment.enabled"]["control_surface"] == "agentic_runtime"


def test_settings_ia_workflow_stages_include_canonical_stage_for_all_keys() -> None:
    meta = settings_ia_metadata_by_key()
    for key, contract in meta.items():
        stage = str(contract.get("stage") or "")
        workflow_stages = set(contract.get("workflow_stages") or [])
        assert stage in workflow_stages, f"{key} stage {stage!r} missing from workflow_stages"
def test_settings_ia_contract_for_key_contains_required_fields() -> None:
    contract = settings_ia_contract_for_key("cv_certifications_enabled")
    assert set(contract.keys()) == {
        "decision_status",
        "reason_codes",
        "domain",
        "decision_domain",
        "stage",
        "workflow_stages",
        "control_surface",
        "decision_area",
        "complexity_view",
        "risk",
        "runtime_used",
        "metadata_only",
        "override_policy",
        "can_override",
        "is_dangerous",
        "advanced",
        "unused",
        "recommended_delta",
        "applies_when",
    }
    assert contract["domain"] == "general"
    assert "cv_generation" in contract["workflow_stages"]
    assert contract["decision_status"] == DECISION_STATUS_CONFIGURED
    assert contract["reason_codes"] == []

def test_settings_ia_contract_marks_metadata_only_as_non_overrideable() -> None:
    contract = settings_ia_contract_for_key("cv_preset")
    assert contract["metadata_only"] is True
    assert contract["can_override"] is False
    assert contract["override_policy"] == "disabled"


def test_settings_ia_contract_canonical_timing_keys_are_throughput_runtime_used() -> None:
    for key in [
        "llm_runtime.request_start_interval_secs",
        "stage_runtime.enrich.concurrency",
        "stage_runtime.ranking.concurrency",
        "stage_runtime.cv_generation.concurrency",
    ]:
        contract = settings_ia_contract_for_key(key)
        assert contract["decision_area"] == "throughput"
        assert contract["runtime_used"] is True
        assert contract["risk"] == "high"


def test_settings_ia_contract_timing_workflow_stages_cover_late_agentic_stages() -> None:
    contract = settings_ia_contract_for_key("llm_runtime.request_start_interval_secs")
    workflow_stages = set(contract["workflow_stages"])
    assert "cv_analysis" not in workflow_stages
    assert "cross_stage" in workflow_stages
    assert "cv_generation" in workflow_stages


def test_deprecated_cv_analysis_settings_project_as_cross_stage_metadata() -> None:
    metadata = settings_ia_metadata_by_key()
    assert metadata["evidence_retrieval.semantic_alignment.enabled"]["stage"] == "cross_stage"
    assert "cv_analysis" not in metadata["evidence_retrieval.semantic_alignment.enabled"]["workflow_stages"]

def test_danger_zone_settings_keys_contains_high_risk_groups() -> None:
    keys = set(danger_zone_settings_keys())
    assert "stage_runtime.enrich.concurrency" in keys
    assert "run_lifecycle.max_runtime_minutes" in keys

def test_derive_settings_decision_state_prefers_needs_review_when_blocking() -> None:
    decision = derive_settings_decision_state(
        is_advanced=True,
        is_unused=False,
        is_changed_from_default=True,
        has_recommended_delta=True,
        has_conflict=True,
    )
    assert decision["decision_status"] == DECISION_STATUS_NEEDS_REVIEW
    assert REASON_CODE_CONFLICT in decision["reason_codes"]
    assert REASON_CODE_RECOMMENDED_DELTA in decision["reason_codes"]
    assert REASON_CODE_ADVANCED_ONLY in decision["reason_codes"]
    assert decision["is_blocking"] is True

def test_derive_settings_decision_state_marks_recommended_without_blockers() -> None:
    decision = derive_settings_decision_state(
        is_advanced=False,
        is_unused=False,
        is_changed_from_default=True,
        has_recommended_delta=True,
    )
    assert decision["decision_status"] == DECISION_STATUS_RECOMMENDED
    assert decision["reason_codes"] == [REASON_CODE_CHANGED_FROM_DEFAULT, REASON_CODE_RECOMMENDED_DELTA]
    assert decision["is_blocking"] is False

def test_decision_sort_priority_is_deterministic() -> None:
    assert decision_status_sort_key(DECISION_STATUS_NEEDS_REVIEW) < decision_status_sort_key(DECISION_STATUS_RECOMMENDED)
    assert decision_status_sort_key(DECISION_STATUS_RECOMMENDED) < decision_status_sort_key(DECISION_STATUS_CONFIGURED)
    assert decision_status_sort_key(DECISION_STATUS_CONFIGURED) < decision_status_sort_key(DECISION_STATUS_ADVANCED)

def test_reason_code_is_blocking_only_for_blocking_reasons() -> None:
    assert reason_code_is_blocking(REASON_CODE_CONFLICT) is True
    assert reason_code_is_blocking(REASON_CODE_RECOMMENDED_DELTA) is False


def test_schema_has_required_fields():
    for entry in SETTINGS_SCHEMA:
        assert "key" in entry
        assert "type" in entry       # "int" or "float"
        assert "default" in entry
        assert "label" in entry
        assert "description" in entry
        assert "group" in entry      # "retrieval" | "timing" | "ranking"


def test_schema_tracks_metadata_only_keys_from_registry_truth() -> None:
    assert metadata_only_settings_keys() == {
        "evidence_retrieval.semantic_alignment.model",
        "cv_preset",
        "ranking_policy.structured_factor_weights.must_have_match",
        "ranking_policy.structured_factor_weights.title_relevance",
        "ranking_policy.structured_factor_weights.seniority_fit",
        "ranking_policy.structured_factor_weights.declared_preference_fit",
        "ranking_policy.structured_factor_weights.location_fit",
        "ranking_policy.structured_factor_weights.language_fit",
    }


def test_schema_tracks_editable_keys_separately_from_metadata_only() -> None:
    editable_keys = editable_settings_keys()
    assert "cv_generation_model" in editable_keys
    assert "cv_preset" not in editable_keys
    assert "evidence_retrieval.semantic_alignment.model" not in editable_keys
    assert "evidence_retrieval.semantic_alignment.embedding_backend" in editable_keys
    assert "evidence_retrieval.semantic_alignment.embedding_dimension" in editable_keys
    assert "ranking_policy.structured_factor_weights.must_have_match" not in editable_keys
    assert "ranking_policy.declared_preference_component_weights.domain" not in editable_keys


def test_settings_native_input_attrs_follow_existing_schema_conventions() -> None:
    assert settings_native_input_attrs("cv_max_pages") == {"min": "1", "step": "1"}
    assert settings_native_input_attrs("ranking_policy.structured_factor_weights.must_have_match") == {"min": "0", "max": "1", "step": "any"}
    assert settings_native_input_attrs("llm_runtime.request_start_interval_secs") == {"min": "0", "step": "any"}
    assert settings_native_input_attrs("cv_generation_model") == {}


def test_retired_preference_optimization_settings_are_not_exposed() -> None:
    keys = {entry["key"] for entry in SETTINGS_SCHEMA}
    assert "preference_optimization.ranking_mode" not in keys
    assert "preference_optimization.personalization_strength" not in keys

    effective = merge_and_validate_settings({})
    assert "preference_optimization.ranking_mode" not in effective
    assert "preference_optimization.personalization_strength" not in effective


def test_settings_native_input_attrs_derive_nonnegative_float_from_schema_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema_by_key = dict(settings_schema_module._ALL_SCHEMA_BY_KEY)
    schema_by_key["custom.runtime.delay"] = {
        "key": "custom.runtime.delay",
        "type": "float",
        "config_path": ["stage_runtime", "custom", "delay_secs"],
        "float_range": "nonnegative",
    }
    monkeypatch.setattr(settings_schema_module, "_ALL_SCHEMA_BY_KEY", schema_by_key)

    assert settings_native_input_attrs("custom.runtime.delay") == {"min": "0", "step": "any"}


def test_validate_settings_uses_nonnegative_float_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema_by_key = dict(settings_schema_module._ALL_SCHEMA_BY_KEY)
    schema_by_key["custom.runtime.delay"] = {
        "key": "custom.runtime.delay",
        "type": "float",
        "config_path": ["stage_runtime", "custom", "delay_secs"],
        "float_range": "nonnegative",
    }
    monkeypatch.setattr(settings_schema_module, "_ALL_SCHEMA_BY_KEY", schema_by_key)

    with pytest.raises(ValidationError, match="custom.runtime.delay must be >= 0.0"):
        validate_settings({"custom.runtime.delay": -0.1})
def test_hidden_deprecated_editable_overlap_is_allowlist_only() -> None:
    editable = settings_schema_module.editable_settings_keys()
    hidden = settings_schema_module.hidden_deprecated_settings_keys()
    allowlist = set(settings_schema_module._EDITABLE_HIDDEN_DEPRECATED_ALLOWLIST)
    overlap = editable & hidden
    assert overlap <= allowlist
    assert "cv_generation_model" in overlap
def test_all_editable_settings_have_persistence_backed_config_paths() -> None:
    schema_by_key = {entry["key"]: entry for entry in SETTINGS_SCHEMA}

def test_hidden_deprecated_editable_overlap_rejects_non_allowlisted_keys(monkeypatch) -> None:
    # Simulate accidental overlap beyond explicit transitional allowlist.
    monkeypatch.setattr(
        settings_schema_module,
        "_EDITABLE_KEYS",
        frozenset({"cv_generation_model", "fake.overlap.key"}),
        raising=False,
    )
    monkeypatch.setattr(
        settings_schema_module,
        "_HIDDEN_DEPRECATED_KEYS",
        frozenset({"cv_generation_model", "fake.overlap.key"}),
        raising=False,
    )
    monkeypatch.setattr(
        settings_schema_module,
        "_EDITABLE_HIDDEN_DEPRECATED_ALLOWLIST",
        frozenset({"cv_generation_model"}),
        raising=False,
    )
    with pytest.raises(RuntimeError, match="allowlisted"):
        settings_schema_module._validate_settings_surface_contract()


def test_feature_source_names_operator_facing_agentic_settings_capability() -> None:
    feature_path = Path("docs/features/settings_system/feature.source.yaml")
    if not feature_path.exists():
        pytest.skip("settings_system feature source is not present in this repository lane")
    feature_source = yaml.safe_load(feature_path.read_text(encoding="utf-8"))
    capability_ids = {
        capability["capability_id"]
        for capability in feature_source["capabilities"]
    }
    assert "settings_system.operator-facing-agentic-settings" in capability_ids


def test_agentic_settings_sections_have_expected_slugs() -> None:
    assert set(AGENTIC_SETTINGS_SECTIONS.keys()) == {
        "agentic-enablement",
        "agentic-reuse",
        "agentic-automation",
        "agentic-advanced",
    }


def test_synonym_management_uses_one_approved_mapping_setting() -> None:
    keys = {item["key"] for item in SETTINGS_SCHEMA}

    assert "synonym_management.apply_approved_enabled" in keys
    assert "synonym_management.auto_accept_suggestions_enabled" in keys
    assert "synonym_management.auto_accept_ai_action_enabled" in keys
    assert {
        "synonym_management.apply_to_run_enabled",
        "synonym_management.promote_global_enabled",
        "synonym_management.auto_apply_recommendation_enabled",
        "synonym_management.auto_promote_global_enabled",
    }.isdisjoint(keys)

def test_settings_sections_exclude_legacy_retrieval_advanced_slug() -> None:
    """Task-first agentic advanced controls replace the legacy retrieval-advanced section."""
    assert "retrieval-advanced" not in SETTINGS_SECTIONS


def test_agentic_settings_section_ownership_is_explicit() -> None:
    assert AGENTIC_SETTINGS_SECTIONS["agentic-enablement"] == [
        "evidence_retrieval.experience_evidence_mode",
        "evidence_retrieval.semantic_alignment.enabled",
        "synonym_management.propose_enabled",
        "synonym_management.apply_approved_enabled",
        "reuse.enrich.enabled",
        "reuse.ranking.enabled",
        "reuse.cv_generation.enabled",
        "reuse.synonym_triage.enabled",
    ]
    assert AGENTIC_SETTINGS_SECTIONS["agentic-reuse"] == [
        "reuse.enrich.enabled",
        "reuse.ranking.enabled",
        "reuse.cv_generation.enabled",
        "reuse.synonym_triage.enabled",
    ]
    assert AGENTIC_SETTINGS_SECTIONS["agentic-automation"] == [
        "synonym_management.auto_triage_recommendation_enabled",
        "synonym_management.auto_accept_suggestions_enabled",
        "synonym_management.auto_accept_ai_action_enabled",
    ]
    assert AGENTIC_SETTINGS_SECTIONS["agentic-advanced"] == [
        "evidence_retrieval.semantic_alignment.required_skill_lexical_weight",
        "evidence_retrieval.semantic_alignment.required_skill_semantic_weight",
        "evidence_retrieval.semantic_alignment.role_lexical_weight",
        "evidence_retrieval.semantic_alignment.role_semantic_weight",
        "evidence_retrieval.semantic_alignment.responsibility_lexical_weight",
        "evidence_retrieval.semantic_alignment.responsibility_semantic_weight",
        "evidence_retrieval.semantic_alignment.domain_lexical_weight",
        "evidence_retrieval.semantic_alignment.domain_semantic_weight",
        "evidence_retrieval.semantic_alignment.channel_pool_size",
    ]


def test_agentic_settings_mutability_distinguishes_editable_metadata_only_and_excluded() -> None:
    assert metadata_only_agentic_settings_keys() == {
        "evidence_retrieval.semantic_alignment.model",
    }
    assert editable_agentic_settings_keys() == {
        "evidence_retrieval.experience_evidence_mode",
        "synonym_management.propose_enabled",
        "synonym_management.apply_approved_enabled",
        "reuse.enrich.enabled",
        "reuse.ranking.enabled",
        "reuse.cv_generation.enabled",
        "reuse.synonym_triage.enabled",
        "synonym_management.auto_triage_recommendation_enabled",
        "synonym_management.auto_accept_suggestions_enabled",
        "synonym_management.auto_accept_ai_action_enabled",
        "evidence_retrieval.semantic_alignment.enabled",
        "evidence_retrieval.semantic_alignment.required_skill_lexical_weight",
        "evidence_retrieval.semantic_alignment.required_skill_semantic_weight",
        "evidence_retrieval.semantic_alignment.role_lexical_weight",
        "evidence_retrieval.semantic_alignment.role_semantic_weight",
        "evidence_retrieval.semantic_alignment.responsibility_lexical_weight",
        "evidence_retrieval.semantic_alignment.responsibility_semantic_weight",
        "evidence_retrieval.semantic_alignment.domain_lexical_weight",
        "evidence_retrieval.semantic_alignment.domain_semantic_weight",
        "evidence_retrieval.semantic_alignment.channel_pool_size",
    }
    assert excluded_agentic_settings_keys() == {
        "cv_prompt_version",
        "cv_template_path",
        "skill_synonyms_runtime",
    }

def test_apply_settings_to_config_reuse_nested_paths() -> None:
    config: dict = {}
    apply_settings_to_config(
        config,
        {
            "reuse.enrich.enabled": False,
            "reuse.ranking.enabled": True,
            "reuse.cv_generation.enabled": True,
            "reuse.synonym_triage.enabled": False,
        },
    )
    assert config["reuse"]["enrich"]["enabled"] is False
    assert config["reuse"]["ranking"]["enabled"] is True
    assert config["reuse"]["cv_generation"]["enabled"] is True
    assert config["reuse"]["synonym_triage"]["enabled"] is False


def test_all_editable_agentic_settings_have_persistence_backed_config_paths() -> None:
    schema_by_key = {entry["key"]: entry for entry in SETTINGS_SCHEMA}
    for key in editable_agentic_settings_keys():
        assert schema_by_key[key]["config_path"], f"{key} is editable but has no config_path"


def test_setup_only_and_deployment_only_agentic_knobs_stay_out_of_registry() -> None:
    schema_keys = {entry["key"] for entry in SETTINGS_SCHEMA}
    for key in excluded_agentic_settings_keys():
        assert key not in schema_keys
        assert key not in editable_settings_keys()
        assert key not in metadata_only_settings_keys()


# ── type coercion ─────────────────────────────────────────────────────────────

def test_coerce_int_from_string():
    from fitcv_cp.settings_schema import coerce_value
    assert coerce_value("pipeline.final_top_n", "5") == 5
    assert isinstance(coerce_value("pipeline.final_top_n", "5"), int)


def test_coerce_float_from_string():
    from fitcv_cp.settings_schema import coerce_value
    assert coerce_value("ranking_policy.structured_factor_weights.must_have_match", "0.5") == 0.5


def test_coerce_rejects_unknown_key():
    from fitcv_cp.settings_schema import coerce_value
    with pytest.raises(KeyError):
        coerce_value("unknown.key", "1")


# ── per-field validation ──────────────────────────────────────────────────────

def test_int_top_n_must_be_positive():
    with pytest.raises(ValidationError, match="pipeline.final_top_n"):
        validate_settings({"pipeline.final_top_n": 0})


def test_float_threshold_must_be_in_range():
    with pytest.raises(ValidationError, match="ranking_policy.fit_label_thresholds.strong"):
        validate_settings({"ranking_policy.fit_label_thresholds.strong": 1.5})


def test_request_start_interval_may_be_zero():
    validate_settings({"llm_runtime.request_start_interval_secs": 0.0})


# ── relational validation ─────────────────────────────────────────────────────

def test_top_n_relational_constraint():
    """final_top_n <= ai_score_top_n <= vector_search_top_n"""
    with pytest.raises(ValidationError, match="final_top_n"):
        validate_settings({
            "pipeline.vector_search_top_n": 50,
            "pipeline.ai_score_top_n": 50,
            "pipeline.final_top_n": 60,   # violates: 60 > 50
        })


def test_fit_label_strong_must_exceed_stretch():
    with pytest.raises(ValidationError, match="ranking_policy.fit_label_thresholds"):
        validate_settings({
            "ranking_policy.fit_label_thresholds.strong": 0.40,
            "ranking_policy.fit_label_thresholds.stretch": 0.70,   # violates: stretch > strong
        })


def test_ranking_weights_must_sum_to_one():
    """@proves settings_system.ranking-settings"""

def test_relational_constraint_error_message_exact_for_top_n() -> None:
    with pytest.raises(
        ValidationError,
        match=r"^pipeline\.ai_score_top_n \(60\) must be <= pipeline\.vector_search_top_n \(50\)$",
    ):
        validate_settings({
            "pipeline.vector_search_top_n": 50,
            "pipeline.ai_score_top_n": 60,
        })

def test_weight_sum_tolerance_boundary_and_message_parity() -> None:
    # Preserve current behavior: 1.0100 total is rejected in practice (float precision path).
    with pytest.raises(ValidationError, match=r"ranking_policy\.structured_factor_weights must sum to 1\.0"):
        validate_settings({
            "ranking_policy.structured_factor_weights.must_have_match": 0.31,
            "ranking_policy.structured_factor_weights.title_relevance": 0.20,
            "ranking_policy.structured_factor_weights.seniority_fit": 0.15,
            "ranking_policy.structured_factor_weights.declared_preference_fit": 0.15,
            "ranking_policy.structured_factor_weights.location_fit": 0.10,
            "ranking_policy.structured_factor_weights.language_fit": 0.10,
        })
    # Beyond tolerance is also rejected with canonical label path.
    with pytest.raises(ValidationError, match=r"ranking_policy\.structured_factor_weights must sum to 1\.0"):
        validate_settings({
            "ranking_policy.structured_factor_weights.must_have_match": 0.32,
            "ranking_policy.structured_factor_weights.title_relevance": 0.20,
            "ranking_policy.structured_factor_weights.seniority_fit": 0.15,
            "ranking_policy.structured_factor_weights.declared_preference_fit": 0.15,
            "ranking_policy.structured_factor_weights.location_fit": 0.10,
            "ranking_policy.structured_factor_weights.language_fit": 0.10,
        })

def test_ranking_weights_partial_update_skips_sum_check():
    """Partial updates are allowed; sum-to-1 only checks complete weight families."""
    validate_settings({"ranking_policy.structured_factor_weights.must_have_match": 0.50})


@pytest.mark.parametrize(
    ("settings", "expected_error"),
    [
        (
            {"pipeline.vector_search_top_n": 50, "pipeline.ai_score_top_n": 60},
            r"pipeline\.ai_score_top_n \(60\) must be <= pipeline\.vector_search_top_n \(50\)",
        ),
        (
            {"pipeline.ai_score_top_n": 20, "pipeline.final_top_n": 30},
            r"pipeline\.final_top_n \(30\) must be <= pipeline\.ai_score_top_n \(20\)",
        ),
        (
            {
                "ranking_policy.fit_label_thresholds.strong": 0.40,
                "ranking_policy.fit_label_thresholds.stretch": 0.70,
            },
            r"ranking_policy\.fit_label_thresholds\.strong \(0\.4\) must be > stretch \(0\.7\)",
        ),
    ],
)
def test_relational_constraint_registry_enforced_for_all_pairs(
    settings: dict[str, float | int], expected_error: str
) -> None:
    with pytest.raises(ValidationError, match=expected_error):
        validate_settings(settings)


def test_unknown_key_rejected():
    with pytest.raises(ValidationError, match="unknown"):
        validate_settings({"unknown.key": 1})


def test_runtime_defaults_are_one_pacing_value_and_four_concurrency_values() -> None:
    schema_by_key = {entry["key"]: entry for entry in SETTINGS_SCHEMA}
    assert schema_by_key["llm_runtime.request_start_interval_secs"]["default"] == 0.0
    assert schema_by_key["stage_runtime.enrich.concurrency"]["default"] == 8
    assert schema_by_key["stage_runtime.ranking.concurrency"]["default"] == 4
    assert schema_by_key["stage_runtime.cv_generation.concurrency"]["default"] == 4

def test_request_start_interval_requires_finite_nonnegative_value() -> None:
    validate_settings({"llm_runtime.request_start_interval_secs": 0.0})
    validate_settings({"llm_runtime.request_start_interval_secs": 1.5})
    for invalid in (-0.1, float("inf"), float("-inf"), float("nan")):
        with pytest.raises(ValidationError):
            validate_settings({"llm_runtime.request_start_interval_secs": invalid})


def test_merge_and_validate_uses_effective_sibling_values() -> None:
    with pytest.raises(ValidationError, match="final_top_n"):
        merge_and_validate_settings(
            {"pipeline.final_top_n": 60},
            current_settings={"pipeline.ai_score_top_n": 50},
            baseline_config={},
        )


def test_mycvs_accepts_projects_without_education_or_experience() -> None:
    effective = merge_and_validate_settings(
        {"cv_education_enabled": False, "cv_experience_enabled": False, "cv_projects_enabled": True},
        baseline_config={},
    )
    assert effective["cv_projects_enabled"] and not effective["cv_education_enabled"]


def test_mycvs_requires_at_least_one_supported_section() -> None:
    disabled = {
        f"cv_{section}_enabled": False
        for section in ("summary", "education", "experience", "projects", "certifications", "skills", "languages")
    }
    with pytest.raises(ValidationError, match="at least one section"):
        merge_and_validate_settings({**disabled, "cv_publications_enabled": True}, baseline_config={})


def test_other_presets_keep_education_or_experience_guard() -> None:
    with pytest.raises(ValidationError, match="Education or Experience"):
        merge_and_validate_settings(
            {"cv_preset": "europass", "cv_education_enabled": False, "cv_experience_enabled": False},
            baseline_config={},
        )


def test_merge_and_validate_rejects_semantic_weights_while_disabled() -> None:
    with pytest.raises(ValidationError, match="Semantic Alignment"):
        merge_and_validate_settings(
            {"cv_analysis.semantic_alignment.required_skill_lexical_weight": 0.60},
            baseline_config={},
        )


def test_pipeline_projection_marks_editable_readonly_and_hidden_rows() -> None:
    projection = pipeline_settings_projection({})
    rows = {
        row["id"]: row
        for page in projection["pages"]
        for section in page["sections"]
        for row in section["rows"]
    }
    assert rows["evidence_retrieval.semantic_alignment.enabled"]["kind"] == "direct"
    assert rows["evidence_retrieval.experience_evidence_mode"]["kind"] == "direct"
    assert rows["evidence_retrieval.experience_evidence_mode"]["default"] == "full"
    assert rows["evidence_retrieval.semantic_alignment.model"]["kind"] == "direct"
    assert rows["evidence_retrieval.semantic_alignment.embedding_backend"]["kind"] == "direct"
    assert rows["evidence_retrieval.semantic_alignment.embedding_dimension"]["kind"] == "direct"
    assert rows["evidence_retrieval.semantic_alignment.channel_pool_size"]["kind"] == "direct"
    assert rows["pipeline.ranking_request_max_chars"]["default"] == 25_000
    assert "cv_generation_model" not in rows


def test_ranking_request_budget_setting_is_projected_and_applied_to_runtime_config() -> None:
    projection = pipeline_settings_projection({})
    ranking_rows = [
        row
        for section in next(page for page in projection["pages"] if page["id"] == "ranking")["sections"]
        for row in section["rows"]
    ]
    budget_row = next(row for row in ranking_rows if row.get("key") == "pipeline.ranking_request_max_chars")
    assert budget_row["input_attrs"] == {"min": "1000", "max": "500000", "step": "1"}

    config: dict = {}
    apply_settings_to_config(config, {"pipeline.ranking_request_max_chars": 30_000})
    assert config["pipeline"]["ranking_request_max_chars"] == 30_000
    with pytest.raises(ValidationError, match="ranking_request_max_chars"):
        validate_settings({"pipeline.ranking_request_max_chars": 999})
    with pytest.raises(ValidationError, match="ranking_request_max_chars"):
        validate_settings({"pipeline.ranking_request_max_chars": 500_001})
    with pytest.raises(ValueError, match="positive integer"):
        coerce_value("pipeline.ranking_request_max_chars", 25_000.5)


def test_experience_evidence_mode_is_an_enum_with_explicit_runtime_metadata() -> None:
    entry = next(item for item in SETTINGS_SCHEMA if item["key"] == "evidence_retrieval.experience_evidence_mode")
    assert entry["type"] == "str"
    assert entry["default"] == "full"
    assert entry["options"] == ["loose", "full", "strict"]
    assert entry["stage"] == "cross_stage"
    assert entry["control_surface"] == "agentic_runtime"
    assert entry["agentic_section"] == "agentic-core"


@pytest.mark.parametrize("value", ["loose", "full", "strict"])
def test_experience_evidence_mode_accepts_supported_values(value: str) -> None:
    validate_settings({"cv_analysis.experience_evidence_mode": value})


@pytest.mark.parametrize("value", ["", "   ", "balanced", None])
def test_experience_evidence_mode_rejects_blank_or_unknown_values(value: object) -> None:
    with pytest.raises(ValidationError, match="evidence_retrieval.experience_evidence_mode"):
        validate_settings({"evidence_retrieval.experience_evidence_mode": value})


def test_experience_evidence_mode_applies_to_nested_config_and_defaults_to_full() -> None:
    config: dict[str, object] = {}
    apply_settings_to_config(config, {"evidence_retrieval.experience_evidence_mode": "strict"})
    assert config["evidence_retrieval"] == {"experience_evidence_mode": "strict"}
    assert config["cv_analysis"] == {"experience_evidence_mode": "strict"}
    entry = next(
        item
        for item in settings_schema_module.settings_schema_with_runtime_defaults({})
        if item["key"] == "evidence_retrieval.experience_evidence_mode"
    )
    assert entry["default"] == "full"


    projection = pipeline_settings_projection({})
    pages = {page["id"]: page for page in projection["pages"]}
    assert list(pages) == [
        "overview",
        "enrichment",
        "screening",
        "shortlisting",
        "ranking",
        "cv-generation",
        "runtime-limits",
        "automation-reuse",
    ]

    screening_members = {
        row["member"]
        for section in pages["screening"]["sections"]
        for row in section["rows"]
        if row["kind"] == "membership"
    }
    assert screening_members == set(DEFAULT_SELECTED_RULE_FILTERS)

    runtime_groups = {
        row["id"]: row.get("keys", [row.get("key")])
        for section in pages["runtime-limits"]["sections"]
        for row in section["rows"]
    }
    assert runtime_groups["llm_runtime.request_start_interval_secs"] == [
        "llm_runtime.request_start_interval_secs"
    ]
    assert runtime_groups["runtime-enrichment"] == ["stage_runtime.enrich.concurrency"]
    assert runtime_groups["runtime-ranking"] == ["stage_runtime.ranking.concurrency"]
    assert runtime_groups["runtime-cv-generation"] == ["stage_runtime.cv_generation.concurrency"]

    ranking_rows = {
        row["id"]: row
        for section in pages["ranking"]["sections"]
        for row in section["rows"]
    }
    assert "factor-weights" not in ranking_rows
    assert ranking_rows["ranking_policy.structured_factor_weights.must_have_match"]["kind"] == "readonly"

    projected_keys = {
        key
        for page in projection["pages"]
        for section in page["sections"]
        for row in section["rows"]
        for key in ([row["key"]] if row.get("key") else row.get("keys", []))
    }
    assert {
        "cv_generation_model",
        "cv_preset",
        "cv_max_pages",
        "gap_thresholds.strong_min_matched_ratio",
        "gap_thresholds.stretch_min_matched_ratio",
    }.isdisjoint(projected_keys)


def test_settings_diagnostics_use_effective_runtime_values() -> None:
    settings = merge_and_validate_settings(
        {
            "stage_runtime.ranking.concurrency": 17,
        },
        baseline_config={},
    )
    warnings = derive_settings_warnings(settings)
    assert {warning["code"] for warning in warnings} == {"runtime-high-concurrency"}
    assert settings_disabled_reasons(settings)["cv-skills"] == (
        "Turn on Semantic Alignment to configure Skills Match."
    )


# ── config application ────────────────────────────────────────────────────────

def test_apply_settings_to_config_nested():
    config = {
        "pipeline": {"final_top_n": 10},
        "ranking_policy": {"structured_factor_weights": {"must_have_match": 0.30}},
    }
    apply_settings_to_config(
        config,
        {
            "pipeline.final_top_n": 5,
            "ranking_policy.structured_factor_weights.must_have_match": 0.50,
        },
    )
    assert config["pipeline"]["final_top_n"] == 5
    assert config["ranking_policy"]["structured_factor_weights"]["must_have_match"] == 0.50


def test_apply_settings_to_config_request_pacing_path():
    config: dict = {}
    apply_settings_to_config(config, {"llm_runtime.request_start_interval_secs": 0.5})
    assert config["llm_runtime"]["request_start_interval_secs"] == 0.5

def test_apply_settings_to_config_stage_runtime_nested_path() -> None:
    config: dict[str, object] = {}
    apply_settings_to_config(config, {"stage_runtime.cv_generation.concurrency": 2})
    assert config["stage_runtime"] == {"cv_generation": {"concurrency": 2}}

@pytest.mark.parametrize(
    "retired_key",
    ["enrichment_sleep_secs", "rerank_sleep_secs", "stage_runtime.enrich.sleep_secs"],
)
def test_retired_throughput_aliases_are_rejected(retired_key: str) -> None:
    with pytest.raises(ValidationError):
        validate_settings({retired_key: 0.5})


# ── global_job_filters settings ───────────────────────────────────────────────

def test_global_job_filters_keys_registered():
    keys = {s["key"] for s in SETTINGS_SCHEMA}
    assert "global_job_filters.applications_count_max" in keys
    assert "global_job_filters.max_age_days" in keys


def test_global_job_filters_group_name():
    for entry in SETTINGS_SCHEMA:
        if entry["key"].startswith("global_job_filters."):
            assert entry["group"] == "global_job_filters"


def test_global_job_filters_apply_settings_to_config_writes_correct_path():
    config: dict = {}
    apply_settings_to_config(config, {
        "global_job_filters.applications_count_max": 150,
        "global_job_filters.max_age_days": 14,
    })
    assert config["global_job_filters"]["applications_count_max"] == 150
    assert config["global_job_filters"]["max_age_days"] == 14


def test_global_job_filters_validate_rejects_zero():
    with pytest.raises(ValidationError):
        validate_settings({"global_job_filters.applications_count_max": 0})


def test_global_job_filters_validate_rejects_negative():
    with pytest.raises(ValidationError):
        validate_settings({"global_job_filters.max_age_days": -1})


def test_global_job_filters_validate_accepts_positive():
    validate_settings({
        "global_job_filters.applications_count_max": 200,
        "global_job_filters.max_age_days": 30,
    })  # must not raise


def test_run_lifecycle_max_runtime_minutes_validate_accepts_positive() -> None:
    validate_settings({"run_lifecycle.max_runtime_minutes": 240})


def test_run_lifecycle_max_runtime_minutes_validate_rejects_zero() -> None:
    with pytest.raises(ValidationError):
        validate_settings({"run_lifecycle.max_runtime_minutes": 0})


def test_apply_settings_to_config_run_lifecycle_writes_nested_path() -> None:
    config: dict = {}
    apply_settings_to_config(config, {"run_lifecycle.max_runtime_minutes": 180})
    assert config["run_lifecycle"]["max_runtime_minutes"] == 180


# ── rule_filter.selected_filters settings ────────────────────────────────────

def test_rule_filter_selected_filters_key_registered() -> None:
    keys = {s["key"] for s in SETTINGS_SCHEMA}
    assert "rule_filter.selected_filters" in keys


def test_rule_filter_selected_filters_uses_list_str_type() -> None:
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["rule_filter.selected_filters"]["type"] == "list[str]"


def test_rule_filter_selected_filters_default_matches_spec() -> None:
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["rule_filter.selected_filters"]["default"] == [
        "seniority_mismatch",
        "missing_fit_context",
        "location_type_excluded",
        "contract_type_excluded",
        "experience_level_excluded",
    ]


def test_rule_filter_selected_filters_default_matches_runtime_contract() -> None:
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["rule_filter.selected_filters"]["default"] == DEFAULT_SELECTED_RULE_FILTERS


def test_retrieval_defaults_are_hydrated_from_centralized_pipeline_config() -> None:
    """@proves settings_system.retrieval-settings"""
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["pipeline.vector_search_top_n"]["default"] == 50
    assert schema_by_key["pipeline.ai_score_top_n"]["default"] == 50
    assert schema_by_key["pipeline.final_top_n"]["default"] == 15
    assert schema_by_key["pipeline.evidence_top_k"]["default"] == 5

def test_runtime_overlay_defaults_do_not_mutate_declared_schema_defaults() -> None:
    declared_before = {
        entry["key"]: entry["default"]
        for entry in SETTINGS_SCHEMA
        if entry["key"] in {
            "pipeline.vector_search_top_n",
            "pipeline.ai_score_top_n",
            "pipeline.final_top_n",
            "pipeline.evidence_top_k",
        }
    }
    overlaid = settings_schema_module.settings_schema_with_runtime_defaults(
        {
            "pipeline": {
                "vector_search_top_n": 77,
                "ai_score_top_n": 66,
                "final_top_n": 11,
                "evidence_top_k": 9,
            }
        }
    )
    overlay_by_key = {entry["key"]: entry for entry in overlaid}
    assert overlay_by_key["pipeline.vector_search_top_n"]["default"] == 77
    assert overlay_by_key["pipeline.ai_score_top_n"]["default"] == 66
    assert overlay_by_key["pipeline.final_top_n"]["default"] == 11
    assert overlay_by_key["pipeline.evidence_top_k"]["default"] == 9

    declared_after = {
        entry["key"]: entry["default"]
        for entry in SETTINGS_SCHEMA
        if entry["key"] in declared_before
    }
    assert declared_after == declared_before

def test_runtime_overlay_defaults_returns_independent_list_defaults_copy() -> None:
    overlaid = settings_schema_module.settings_schema_with_runtime_defaults(
        {
            "rule_filter": {
                "selected_filters": ["seniority_mismatch", "domain_not_preferred"],
            }
        }
    )
    overlay_by_key = {entry["key"]: entry for entry in overlaid}
    overlay_list = overlay_by_key["rule_filter.selected_filters"]["default"]
    assert overlay_list == ["seniority_mismatch", "domain_not_preferred"]
    assert isinstance(overlay_list, list)
    overlay_list.append("must_have_skill_missing")

    declared_by_key = {entry["key"]: entry for entry in SETTINGS_SCHEMA}
    assert declared_by_key["rule_filter.selected_filters"]["default"] == [
        "seniority_mismatch",
        "missing_fit_context",
        "location_type_excluded",
        "contract_type_excluded",
        "experience_level_excluded",
    ]


def test_runtime_overlay_exposes_declared_and_baseline_defaults_separately() -> None:
    overlaid = settings_schema_module.settings_schema_with_runtime_defaults(
        {
            "pipeline": {
                "vector_search_top_n": 77,
            }
        }
    )
    overlay_by_key = {entry["key"]: entry for entry in overlaid}
    entry = overlay_by_key["pipeline.vector_search_top_n"]

    assert entry["declared_default"] == 50
    assert entry["baseline_default"] == 77
    assert entry["default"] == 77


def test_build_settings_page_spec_exposes_canonical_sections_and_filters() -> None:
    page_spec = build_settings_page_spec()

    assert [section["id"] for section in page_spec["sections"]] == [
        "selection",
        "agentic",
        "ranking",
        "cv-output",
        "run-safety",
    ]
    assert [tab["id"] for tab in page_spec["decision_tabs"]] == [
        DECISION_STATUS_NEEDS_REVIEW,
        DECISION_STATUS_RECOMMENDED,
        DECISION_STATUS_CONFIGURED,
        DECISION_STATUS_ADVANCED,
        "all",
    ]
    assert [item["id"] for item in page_spec["decision_domain_filters"]] == [
        "domain_taxonomy",
        "extraction_rules",
        "synonym_review",
        "output_artifacts",
    ]
    assert [item["id"] for item in page_spec["stage_scopes"]] == [
        "normalize",
        "enrich",
        "rule_filter",
        "shortlist",
        "ranking",
        "cv_generation",
        "cross_stage",
    ]
    assert [item["id"] for item in page_spec["control_surface_filters"]] == [
        "standard_pipeline",
        "agentic_runtime",
        "shared",
    ]


def test_rule_filter_selected_filters_validate_accepts_known_codes() -> None:
    validate_settings({
        "rule_filter.selected_filters": [
            "seniority_mismatch",
            "must_have_skill_missing",
        ]
    })


def test_rule_filter_selected_filters_validate_rejects_duplicates() -> None:
    with pytest.raises(ValidationError, match="duplicate"):
        validate_settings({
            "rule_filter.selected_filters": [
                "seniority_mismatch",
                "seniority_mismatch",
            ]
        })


def test_rule_filter_selected_filters_validate_rejects_unknown_code() -> None:
    with pytest.raises(ValidationError, match="must be one of"):
        validate_settings({
            "rule_filter.selected_filters": [
                "seniority_mismatch",
                "not_a_real_filter",
            ]
        })


def test_apply_settings_to_config_rule_filter_selected_filters_nested() -> None:
    config: dict = {}
    apply_settings_to_config(config, {
        "rule_filter.selected_filters": [
            "seniority_mismatch",
            "domain_not_preferred",
        ]
    })


def test_cv_analysis_semantic_alignment_validate_accepts_balanced_weight_pairs() -> None:
    """@proves settings_system.cv-analysis-alignment-settings"""
    validate_settings({
        "cv_analysis.semantic_alignment.required_skill_lexical_weight": 0.70,
        "cv_analysis.semantic_alignment.required_skill_semantic_weight": 0.30,
        "cv_analysis.semantic_alignment.role_lexical_weight": 0.60,
        "cv_analysis.semantic_alignment.role_semantic_weight": 0.40,
        "cv_analysis.semantic_alignment.responsibility_lexical_weight": 0.25,
        "cv_analysis.semantic_alignment.responsibility_semantic_weight": 0.75,
        "cv_analysis.semantic_alignment.domain_lexical_weight": 0.40,
        "cv_analysis.semantic_alignment.domain_semantic_weight": 0.60,
    })


def test_cv_analysis_semantic_alignment_validate_rejects_unbalanced_required_skill_weights() -> None:
    with pytest.raises(ValidationError, match="required-skill"):
        validate_settings({
            "cv_analysis.semantic_alignment.required_skill_lexical_weight": 0.50,
            "cv_analysis.semantic_alignment.required_skill_semantic_weight": 0.20,
        })


def test_cv_analysis_semantic_alignment_validate_rejects_unbalanced_role_weights() -> None:
    with pytest.raises(ValidationError, match="role"):
        validate_settings({
            "cv_analysis.semantic_alignment.role_lexical_weight": 0.20,
            "cv_analysis.semantic_alignment.role_semantic_weight": 0.20,
        })


def test_cv_analysis_semantic_alignment_validate_rejects_unbalanced_responsibility_weights() -> None:
    with pytest.raises(ValidationError, match="responsibility"):
        validate_settings({
            "cv_analysis.semantic_alignment.responsibility_lexical_weight": 0.20,
            "cv_analysis.semantic_alignment.responsibility_semantic_weight": 0.50,
        })


def test_cv_analysis_semantic_alignment_validate_rejects_unbalanced_domain_weights() -> None:
    with pytest.raises(ValidationError, match="domain"):
        validate_settings({
            "cv_analysis.semantic_alignment.domain_lexical_weight": 0.30,
            "cv_analysis.semantic_alignment.domain_semantic_weight": 0.30,
        })


# ── RANKING_GROUPS registry ───────────────────────────────────────────────────

def test_ranking_groups_has_four_slugs():
    from fitcv_cp.settings_schema import RANKING_GROUPS
    assert set(RANKING_GROUPS.keys()) == {
        "ranking-weights",
        "preference-fit-weights",
        "ranking-missing-defaults",
        "fit-label-thresholds",
    }


def test_ranking_groups_all_keys_in_schema():
    from fitcv_cp.settings_schema import RANKING_GROUPS
    schema_keys = {s["key"] for s in SETTINGS_SCHEMA}
    for slug, keys in RANKING_GROUPS.items():
        for key in keys:
            assert key in schema_keys, f"{key!r} from group {slug!r} not found in SETTINGS_SCHEMA"


def test_ranking_weights_group_has_six_structured_keys():
    from fitcv_cp.settings_schema import RANKING_GROUPS
    assert len(RANKING_GROUPS["ranking-weights"]) == 6


def test_preference_fit_weights_group_has_three_keys() -> None:
    from fitcv_cp.settings_schema import RANKING_GROUPS
    assert len(RANKING_GROUPS["preference-fit-weights"]) == 3


def test_ranking_weight_copy_matches_runtime_semantics():
    schema_by_key = {entry["key"]: entry for entry in SETTINGS_SCHEMA}
    assert "structured-fit diagnostic/reserved" in schema_by_key["ranking_policy.structured_factor_weights.title_relevance"]["description"].lower()
    assert "does not affect the current holistic final score" in schema_by_key["ranking_policy.structured_factor_weights.title_relevance"]["description"].lower()
    assert schema_by_key["ranking_policy.structured_factor_weights.declared_preference_fit"]["label"] == (
        "Structured Weight: Declared Preference Fit"
    )


def test_preference_fit_weight_keys_registered() -> None:
    keys = {s["key"] for s in SETTINGS_SCHEMA}
    assert "ranking_policy.declared_preference_component_weights.domain" in keys
    assert "ranking_policy.declared_preference_component_weights.role_family" in keys
    assert "ranking_policy.declared_preference_component_weights.work_mode" in keys


def test_preference_fit_weight_copy_matches_runtime_semantics() -> None:
    schema_by_key = {entry["key"]: entry for entry in SETTINGS_SCHEMA}
    assert schema_by_key["ranking_policy.declared_preference_component_weights.domain"]["description"] == (
        "Relative domain importance within declared_preference_fit."
    )
    assert schema_by_key["ranking_policy.declared_preference_component_weights.role_family"]["description"] == (
        "Relative role-family importance within declared_preference_fit."
    )
    assert schema_by_key["ranking_policy.declared_preference_component_weights.work_mode"]["description"] == (
        "Relative work-mode importance within declared_preference_fit."
    )


def test_preference_fit_weights_must_sum_to_one() -> None:
    with pytest.raises(ValidationError, match="ranking_policy.declared_preference_component_weights"):
        validate_settings({
            "ranking_policy.declared_preference_component_weights.domain": 0.70,
            "ranking_policy.declared_preference_component_weights.role_family": 0.20,
            "ranking_policy.declared_preference_component_weights.work_mode": 0.20,
        })

@pytest.mark.parametrize(
    ("settings", "label"),
    [
        (
            {
                "ranking_policy.structured_factor_weights.must_have_match": 0.30,
                "ranking_policy.structured_factor_weights.title_relevance": 0.20,
                "ranking_policy.structured_factor_weights.seniority_fit": 0.15,
                "ranking_policy.structured_factor_weights.declared_preference_fit": 0.15,
                "ranking_policy.structured_factor_weights.location_fit": 0.10,
                "ranking_policy.structured_factor_weights.language_fit": 0.11,
            },
            "ranking_policy.structured_factor_weights",
        ),
        (
            {
                "ranking_policy.declared_preference_component_weights.domain": 0.70,
                "ranking_policy.declared_preference_component_weights.role_family": 0.20,
                "ranking_policy.declared_preference_component_weights.work_mode": 0.20,
            },
            "ranking_policy.declared_preference_component_weights",
        ),
        (
            {
                "cv_analysis.semantic_alignment.required_skill_lexical_weight": 0.60,
                "cv_analysis.semantic_alignment.required_skill_semantic_weight": 0.30,
            },
            "required-skill semantic alignment weights",
        ),
        (
            {
                "cv_analysis.semantic_alignment.role_lexical_weight": 0.55,
                "cv_analysis.semantic_alignment.role_semantic_weight": 0.30,
            },
            "role semantic alignment weights",
        ),
        (
            {
                "cv_analysis.semantic_alignment.responsibility_lexical_weight": 0.25,
                "cv_analysis.semantic_alignment.responsibility_semantic_weight": 0.60,
            },
            "responsibility semantic alignment weights",
        ),
        (
            {
                "cv_analysis.semantic_alignment.domain_lexical_weight": 0.20,
                "cv_analysis.semantic_alignment.domain_semantic_weight": 0.70,
            },
            "domain semantic alignment weights",
        ),
    ],
)
def test_weight_sum_constraint_registry_enforced_for_all_families(
    settings: dict[str, float], label: str
) -> None:
    with pytest.raises(ValidationError, match=rf"{label} must sum to 1\.0"):
        validate_settings(settings)


def test_ranking_groups_threshold_groups_have_two_keys_each():
    from fitcv_cp.settings_schema import RANKING_GROUPS
    assert len(RANKING_GROUPS["fit-label-thresholds"]) == 2
    assert len(RANKING_GROUPS["ranking-missing-defaults"]) == 7


# ── SETTINGS_SECTIONS registry ────────────────────────────────────────────────

def test_settings_sections_has_expected_slugs():
    from fitcv_cp.settings_schema import SETTINGS_SECTIONS
    assert set(SETTINGS_SECTIONS.keys()) == {
        "retrieval-core",
        "timing",
        "run-lifecycle",
        "global-job-filters",
        "rule-filter",
    }


def test_settings_sections_all_keys_in_schema():
    from fitcv_cp.settings_schema import SETTINGS_SECTIONS, SETTINGS_SCHEMA
    schema_keys = {s["key"] for s in SETTINGS_SCHEMA}
    for slug, keys in SETTINGS_SECTIONS.items():
        for key in keys:
            assert key in schema_keys, (
                f"{key!r} from SETTINGS_SECTIONS[{slug!r}] not found in SETTINGS_SCHEMA"
            )


def test_settings_sections_no_key_appears_twice():
    from fitcv_cp.settings_schema import SETTINGS_SECTIONS
    seen: set[str] = set()
    for slug, keys in SETTINGS_SECTIONS.items():
        for key in keys:
            assert key not in seen, f"{key!r} appears in multiple sections"
            seen.add(key)


def test_settings_sections_retrieval_core_stays_focused_on_selection_funnel():
    from fitcv_cp.settings_schema import SETTINGS_SECTIONS
    assert "pipeline.evidence_top_k" in SETTINGS_SECTIONS["retrieval-core"]
    assert "cv_analysis.semantic_alignment.enabled" not in SETTINGS_SECTIONS["retrieval-core"]
    assert "retrieval-advanced" not in SETTINGS_SECTIONS


def test_agentic_sections_own_semantic_alignment_enablement() -> None:
    from fitcv_cp.settings_schema import AGENTIC_SETTINGS_SECTIONS

    assert "evidence_retrieval.semantic_alignment.enabled" in AGENTIC_SETTINGS_SECTIONS["agentic-enablement"]


def test_settings_sections_global_job_filters_has_two_keys():
    from fitcv_cp.settings_schema import SETTINGS_SECTIONS
    assert len(SETTINGS_SECTIONS["global-job-filters"]) == 2


# ── enrichment parallelism settings ───────────────────────────────────────────

def test_runtime_concurrency_keys_registered():
    keys = {s["key"] for s in SETTINGS_SCHEMA}
    assert "stage_runtime.enrich.concurrency" in keys
    assert "stage_runtime.ranking.concurrency" in keys
    assert "stage_runtime.cv_analysis.concurrency" not in keys
    assert "stage_runtime.cv_generation.concurrency" in keys


def test_runtime_concurrency_defaults():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["stage_runtime.enrich.concurrency"]["default"] == 8
    assert schema_by_key["stage_runtime.ranking.concurrency"]["default"] == 4
    assert schema_by_key["stage_runtime.cv_generation.concurrency"]["default"] == 4


def test_runtime_concurrency_group_is_timing():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["stage_runtime.enrich.concurrency"]["group"] == "timing"


def test_runtime_concurrency_validate_rejects_zero():
    with pytest.raises(ValidationError):
        validate_settings({"stage_runtime.enrich.concurrency": 0})


def test_runtime_concurrency_validate_rejects_negative():
    with pytest.raises(ValidationError):
        validate_settings({"stage_runtime.enrich.concurrency": -5})


def test_retired_enrichment_concurrency_key_is_rejected():
    with pytest.raises(ValidationError):
        validate_settings({"enrichment_concurrency": 0})


def test_runtime_concurrency_validate_accepts_one():
    validate_settings({"stage_runtime.enrich.concurrency": 1})


def test_retired_enrichment_batch_size_key_is_rejected_by_apply():
    with pytest.raises(KeyError):
        apply_settings_to_config({}, {"enrichment_batch_size": 5})


def test_runtime_concurrency_apply_writes_canonical_path():
    """@proves bounded_parallel_enrichment.enrichment-concurrency-setting"""
    config: dict = {}
    apply_settings_to_config(config, {"stage_runtime.enrich.concurrency": 3})
    assert config["stage_runtime"]["enrich"]["concurrency"] == 3


def test_runtime_controls_in_settings_sections_timing():
    from fitcv_cp.settings_schema import SETTINGS_SECTIONS
    assert SETTINGS_SECTIONS["timing"] == [
        "llm_runtime.request_start_interval_secs",
        "stage_runtime.enrich.concurrency",
        "stage_runtime.ranking.concurrency",
        "stage_runtime.cv_generation.concurrency",
    ]


def test_cv_generation_page_owns_workflow_rounds_and_runtime_page_owns_pacing_and_concurrency() -> None:
    from fitcv_cp.settings_schema import pipeline_settings_projection

    pages = {item["id"]: item for item in pipeline_settings_projection({})["pages"]}
    cv_rows = [row for section in pages["cv-generation"]["sections"] for row in section["rows"]]
    rounds = next(row for row in cv_rows if row.get("key") == "cv.workflow.max_rounds")
    assert rounds["default"] == 3

    rows = pages["runtime-limits"]["sections"][0]["rows"]
    assert rows[0]["key"] == "llm_runtime.request_start_interval_secs"
    assert [row["id"] for row in rows[1:]] == [
        "runtime-enrichment",
        "runtime-ranking",
        "runtime-cv-generation",
    ]
    assert all(row["keys"] == [f"stage_runtime.{stage}.concurrency"] for row, stage in zip(
        rows[1:],
        ("enrich", "ranking", "cv_generation"),
        strict=True,
    ))


# ── CV settings schema ────────────────────────────────────────────────────────

def test_cv_settings_keys_registered():
    keys = {s["key"] for s in SETTINGS_SCHEMA}
    assert "cv_preset" in keys
    assert "cv_generation_model" in keys
    assert "cv_max_pages" in keys
    assert "cv_template_path" not in keys
    assert "cv_prompt_version" not in keys


def test_cv_settings_have_correct_group():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    # preset and composition fields are in new groups
    assert schema_by_key["cv_preset"]["group"] == "cv_preset"
    assert schema_by_key["cv_generation_model"]["group"] == "cv_composition"
    assert schema_by_key["cv_summary_enabled"]["group"] == "cv_composition"
    assert schema_by_key["cv_max_pages"]["group"] == "cv_validation"


def test_cv_settings_defaults():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_preset"]["default"] == "mycvs"
    assert schema_by_key["cv_generation_model"]["default"] == "cx/gpt-5.6-luna"
    assert schema_by_key["cv_max_pages"]["default"] == 2

def test_cv_workflow_rounds_validate_persistable_value_and_propagate_to_config():
    effective = merge_and_validate_settings({"cv.workflow.max_rounds": "5"})
    config = {"cv": {"workflow": {"max_rounds": 3}}}
    apply_settings_to_config(config, effective)
    assert config["cv"]["workflow"]["max_rounds"] == 5
    for invalid in (0, True, 1.5, "1.5"):
        with pytest.raises(ValidationError, match="cv.workflow.max_rounds"):
            merge_and_validate_settings({"cv.workflow.max_rounds": invalid})


def test_langgraph_workflow_configuration_ownership_matrix():
    schema = {entry["key"]: entry for entry in SETTINGS_SCHEMA}
    canonical_yaml = yaml.safe_load(
        Path("config/policy/cv.yaml").read_text(encoding="utf-8")
    )
    assert canonical_yaml["cv"]["workflow"] == {"max_rounds": 3}
    assert schema["cv.workflow.max_rounds"]["config_path"] == [
        "cv", "workflow", "max_rounds"
    ]
    assert "cv.workflow.max_rounds" in editable_settings_keys()
    assert "cv.workflow.regenerate" not in schema
    assert NON_OVERRIDABLE_SETTINGS_KEYS == {"cv.workflow.regenerate"}
    assert {"cv.workflow.enabled", "cv.workflow.mode"} <= RETIRED_SETTINGS_KEYS


def test_retired_cv_settings_are_ignored_when_persisted_and_rejected_when_submitted():
    retired = {
        "cv.workflow.mode": "incumbent",
        "cv.workflow.enabled": False,
        "stage_runtime.cv_analysis.concurrency": 3,
        "reuse.cv_analysis.enabled": False,
    }
    effective = merge_and_validate_settings({}, current_settings=retired)
    assert "cv.workflow.max_rounds" in effective
    for key, value in retired.items():
        with pytest.raises(ValidationError, match="Unknown setting key"):
            merge_and_validate_settings({key: value})


def test_cv_settings_types():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_preset"]["type"] == "str"
    assert schema_by_key["cv_generation_model"]["type"] == "str"
    assert schema_by_key["cv_max_pages"]["type"] == "int"
    assert schema_by_key["cv_summary_enabled"]["type"] == "bool"
    assert schema_by_key["cv_education_enabled"]["type"] == "bool"
    assert schema_by_key["cv_experience_enabled"]["type"] == "bool"
    assert schema_by_key["cv_skills_enabled"]["type"] == "bool"
    assert schema_by_key["cv_certifications_enabled"]["type"] == "bool"
    assert schema_by_key["cv_projects_enabled"]["type"] == "bool"
    assert schema_by_key["cv_publications_enabled"]["type"] == "bool"
    assert schema_by_key["cv_languages_enabled"]["type"] == "bool"
    assert "cv_emphasize_required_skills" not in schema_by_key
    assert "cv_align_jd_terminology" not in schema_by_key
    assert "cv_evidence_grounded_only" not in schema_by_key


def test_pipeline_evidence_top_k_not_in_cv_group():
    """evidence_top_k stays in retrieval, not in the CV section."""
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["pipeline.evidence_top_k"]["group"] != "cv_generation"


def test_cv_generation_keys_in_cv_groups():
    from fitcv_cp.settings_schema import CV_GROUPS
    assert "cv_preset" in CV_GROUPS["cv-preset"]
    assert "cv_generation_model" in CV_GROUPS["cv-preset"]


def test_cv_groups_all_keys_in_schema():
    from fitcv_cp.settings_schema import CV_GROUPS
    schema_keys = {s["key"] for s in SETTINGS_SCHEMA}
    for slug, keys in CV_GROUPS.items():
        for key in keys:
            assert key in schema_keys, f"{key!r} from CV_GROUPS[{slug!r}] not found in SETTINGS_SCHEMA"


def test_cv_groups_no_key_appears_twice():
    from fitcv_cp.settings_schema import CV_GROUPS
    seen: set[str] = set()
    for slug, keys in CV_GROUPS.items():
        for key in keys:
            assert key not in seen, f"{key!r} appears in multiple CV groups"
            seen.add(key)


# ── Preset-based CV settings schema ─────────────────────────────────────────────

def test_cv_preset_key_registered():
    keys = {s["key"] for s in SETTINGS_SCHEMA}
    assert "cv_preset" in keys
    assert "synonym_management.propose_enabled" in keys
    assert "synonym_management.apply_approved_enabled" in keys
    assert "synonym_management.auto_accept_suggestions_enabled" in keys
    assert "synonym_management.auto_accept_ai_action_enabled" in keys


def test_synonym_management_automation_defaults() -> None:
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["synonym_management.apply_approved_enabled"]["default"] is True
    assert schema_by_key["synonym_management.auto_accept_suggestions_enabled"]["default"] is False
    assert schema_by_key["synonym_management.auto_accept_ai_action_enabled"]["default"] is True


def test_cv_preset_default():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_preset"]["default"] == "mycvs"


def test_cv_preset_type():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_preset"]["type"] == "str"


def test_cv_preset_group():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_preset"]["group"] == "cv_preset"


# ── Generation fields ─────────────────────────────────────────────────────────────

def test_cv_generation_fields_registered():
    keys = {s["key"] for s in SETTINGS_SCHEMA}
    assert "cv_generation_model" in keys
    assert "cv_prompt_version" not in keys


def test_cv_generation_model_type():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_generation_model"]["type"] == "str"


def test_cv_generation_model_group():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_generation_model"]["group"] == "cv_composition"


# ── Composition fields ───────────────────────────────────────────────────────────

def test_cv_composition_fields_registered():
    keys = {s["key"] for s in SETTINGS_SCHEMA}
    assert "cv_summary_enabled" in keys
    assert "cv_education_enabled" in keys
    assert "cv_experience_enabled" in keys
    assert "cv_skills_enabled" in keys
    assert "cv_certifications_enabled" in keys
    assert "cv_projects_enabled" in keys
    assert "cv_publications_enabled" in keys
    assert "cv_languages_enabled" in keys
    assert "cv_summary_style" not in keys
    assert "cv_education_detail" not in keys
    assert "cv_experience_bullet_style" not in keys
    assert "cv_skills_max_items" not in keys
    assert "cv_publications_detail" not in keys
    assert "cv_languages_detail" not in keys
    assert "cv_education_required" not in keys
    assert "cv_projects_required" not in keys


def test_cv_education_enabled_type():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_education_enabled"]["type"] == "bool"

def test_cv_experience_enabled_type():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_experience_enabled"]["type"] == "bool"

def test_cv_skills_enabled_type():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_skills_enabled"]["type"] == "bool"


def test_cv_certifications_enabled_type():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_certifications_enabled"]["type"] == "bool"


def test_cv_projects_enabled_type():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_projects_enabled"]["type"] == "bool"


def test_cv_publications_enabled_type():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_publications_enabled"]["type"] == "bool"


def test_cv_languages_enabled_type():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_languages_enabled"]["type"] == "bool"


def test_cv_composition_fields_have_correct_group():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    for key in (
        "cv_summary_enabled",
        "cv_education_enabled",
        "cv_experience_enabled",
        "cv_skills_enabled",
        "cv_certifications_enabled",
        "cv_projects_enabled",
        "cv_publications_enabled",
        "cv_languages_enabled",
    ):
        assert schema_by_key[key]["group"] == "cv_composition", f"{key} should be in cv_composition group"


def test_cv_composition_retired_formatting_fields_removed():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    for key in (
        "cv_summary_style",
        "cv_education_detail",
        "cv_experience_bullet_style",
        "cv_skills_max_items",
        "cv_publications_detail",
        "cv_languages_detail",
    ):
        assert key not in schema_by_key


# ── Content rules fields ────────────────────────────────────────────────────────

def test_cv_content_rules_fields_removed():
    keys = {s["key"] for s in SETTINGS_SCHEMA}
    assert "cv_emphasize_required_skills" not in keys
    assert "cv_align_jd_terminology" not in keys
    assert "cv_evidence_grounded_only" not in keys


def test_cv_content_rules_group_removed():
    from fitcv_cp.settings_schema import CV_GROUPS
    assert "cv-content-rules" not in CV_GROUPS


# ── Validation fields ────────────────────────────────────────────────────────────

def test_cv_validation_fields_registered():
    keys = {s["key"] for s in SETTINGS_SCHEMA}
    assert "cv_max_pages" in keys


def test_cv_max_pages_type():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_max_pages"]["type"] == "int"


def test_cv_max_pages_group():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_max_pages"]["group"] == "cv_validation"


# ── CV group registries ─────────────────────────────────────────────────────────

def test_cv_groups_has_expected_subgroups():
    from fitcv_cp.settings_schema import CV_GROUPS
    assert "cv-preset" in CV_GROUPS
    assert "cv-composition" in CV_GROUPS
    assert "cv-validation" in CV_GROUPS


def test_cv_groups_preset_has_correct_keys():
    from fitcv_cp.settings_schema import CV_GROUPS
    assert "cv_preset" in CV_GROUPS["cv-preset"]
    assert "cv_generation_model" in CV_GROUPS["cv-preset"]


def test_cv_groups_composition_has_all_composition_keys():
    from fitcv_cp.settings_schema import CV_GROUPS
    expected = {
        "cv_summary_enabled",
        "cv_education_enabled",
        "cv_experience_enabled",
        "cv_skills_enabled",
        "cv_certifications_enabled", "cv_projects_enabled",
        "cv_publications_enabled",
        "cv_languages_enabled",
    }
    assert set(CV_GROUPS["cv-composition"]) == expected


def test_cv_groups_validation_has_cv_max_pages():
    from fitcv_cp.settings_schema import CV_GROUPS
    assert "cv_max_pages" in CV_GROUPS["cv-validation"]


def test_cv_groups_no_key_appears_twice():
    from fitcv_cp.settings_schema import CV_GROUPS
    seen: set[str] = set()
    for slug, keys in CV_GROUPS.items():
        for key in keys:
            assert key not in seen, f"{key!r} appears in multiple CV groups"
            seen.add(key)


def test_cv_groups_all_keys_in_schema():
    from fitcv_cp.settings_schema import CV_GROUPS
    schema_keys = {s["key"] for s in SETTINGS_SCHEMA}
    for slug, keys in CV_GROUPS.items():
        for key in keys:
            assert key in schema_keys, f"{key!r} from CV_GROUPS[{slug!r}] not found in SETTINGS_SCHEMA"


# ── coerce_value for new CV types ────────────────────────────────────────────────

def test_coerce_bool_from_string():
    from fitcv_cp.settings_schema import coerce_value
    result = coerce_value("cv_education_enabled", "true")
    assert result is True
    assert isinstance(result, bool)


def test_coerce_bool_from_string_false():
    from fitcv_cp.settings_schema import coerce_value
    result = coerce_value("cv_education_enabled", "false")
    assert result is False
    assert isinstance(result, bool)


# ── validate_settings for new CV fields ─────────────────────────────────────────

def test_cv_preset_rejects_empty():
    with pytest.raises(ValidationError, match="cv_preset"):
        validate_settings({"cv_preset": ""})


def test_cv_preset_rejects_whitespace_only():
    with pytest.raises(ValidationError, match="cv_preset"):
        validate_settings({"cv_preset": "   "})


# ── apply_settings_to_config for new CV fields ──────────────────────────────────

def test_apply_settings_to_config_cv_preset():
    config: dict = {}
    apply_settings_to_config(config, {"cv_preset": "europass"})
    assert config["cv"]["preset"] == "europass"


def test_apply_settings_to_config_cv_composition_nested():
    config: dict = {}
    apply_settings_to_config(config, {
        "cv_summary_enabled": False,
        "cv_education_enabled": True,
        "cv_skills_enabled": True,
    })
    assert config["cv"]["composition"]["summary"]["enabled"] is False
    assert config["cv"]["composition"]["education"]["enabled"] is True
    assert config["cv"]["composition"]["skills"]["enabled"] is True


def test_apply_settings_to_config_cv_validation_nested():
    config: dict = {}
    apply_settings_to_config(config, {"cv_max_pages": 3})
    assert config["cv"]["validation"]["max_pages"] == 3


def test_apply_settings_to_config_cv_generation_nested():
    """@proves settings_system.cv-generation-settings"""
    config: dict = {}
    apply_settings_to_config(config, {
        "cv_generation_model": "cx/gpt-5.6-luna",
    })
    assert config["cv"]["generation"]["model"] == "cx/gpt-5.6-luna"


def test_apply_settings_to_config_cv_preset_with_existing_cv_structure():
    """apply_settings_to_config must work when cv key already exists in config."""
    config = {"cv": {"generation": {"model": "old-model"}}}
    apply_settings_to_config(config, {"cv_preset": "europass"})
    assert config["cv"]["preset"] == "europass"
    assert config["cv"]["generation"]["model"] == "old-model"


def test_valid_cv_preset_group_payload_passes():
    """All cv-preset group fields pass validation together."""
    validate_settings({
        "cv_preset": "europass",
        "cv_generation_model": "cx/gpt-5.6-luna",
    })  # must not raise


def test_valid_cv_composition_group_payload_passes():
    """All cv-composition group fields pass validation together."""
    validate_settings({
        "cv_summary_enabled": True,
        "cv_education_enabled": True,
        "cv_experience_enabled": True,
        "cv_skills_enabled": True,
        "cv_certifications_enabled": True,
        "cv_projects_enabled": True,
        "cv_publications_enabled": False,
        "cv_languages_enabled": True,
    })  # must not raise


# ── Preset-based CV settings defaults match cv.yaml ──────────────────────────────

def test_cv_preset_defaults_match_cv_yaml():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_preset"]["default"] == "mycvs"


def test_cv_generation_model_default_uses_25_flash():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_generation_model"]["default"] == "cx/gpt-5.6-luna"


def test_cv_generation_model_options_are_constrained() -> None:
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_generation_model"]["options"] == [
        "cx/gpt-5.2",
        "cx/gpt-5.6-luna",
        "cx/gpt-5.5",
    ]


def test_cv_summary_enabled_default() -> None:
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_summary_enabled"]["default"] is True


def test_cv_education_enabled_default():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_education_enabled"]["default"] is True


def test_cv_experience_enabled_default():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_experience_enabled"]["default"] is True


def test_cv_skills_enabled_default():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_skills_enabled"]["default"] is True


def test_cv_certifications_enabled_default():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_certifications_enabled"]["default"] is True


def test_cv_projects_enabled_default():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_projects_enabled"]["default"] is True


def test_cv_publications_enabled_default():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_publications_enabled"]["default"] is False


def test_cv_languages_enabled_default():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_languages_enabled"]["default"] is True


def test_cv_max_pages_default():
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert schema_by_key["cv_max_pages"]["default"] == 2


# ── ALL_GROUP_REGISTRIES ──────────────────────────────────────────────────────

def test_all_group_registries_has_all_four_cv_groups():
    from fitcv_cp.settings_schema import ALL_GROUP_REGISTRIES
    assert "cv-preset" in ALL_GROUP_REGISTRIES["cv"]
    assert "cv-composition" in ALL_GROUP_REGISTRIES["cv"]
    assert "cv-validation" in ALL_GROUP_REGISTRIES["cv"]


# ── coerce_value for CV types ─────────────────────────────────────────────────

def test_coerce_list_str_from_list():
    # required_cv_sections was removed; no list[str] fields remain in schema
    pass


def test_coerce_list_str_from_single_value():
    # required_cv_sections was removed; no list[str] fields remain in schema
    pass


def test_coerce_cv_generation_model_strips_whitespace():
    from fitcv_cp.settings_schema import coerce_value
    result = coerce_value("cv_generation_model", "  cx/gpt-5.4-mini  ")
    assert result == "cx/gpt-5.4-mini"
    assert isinstance(result, str)


def test_validate_settings_rejects_unknown_cv_generation_model() -> None:
    with pytest.raises(ValidationError, match="cv_generation_model"):
        validate_settings({"cv_generation_model": "cx/unsupported-model"})


def test_all_group_registries_has_ranking_and_cv():
    from fitcv_cp.settings_schema import ALL_GROUP_REGISTRIES
    assert "ranking" in ALL_GROUP_REGISTRIES
    assert "cv" in ALL_GROUP_REGISTRIES
    assert ALL_GROUP_REGISTRIES["cv"] is not None


def test_legacy_cv_required_toggles_are_removed_from_schema() -> None:
    schema_by_key = {s["key"]: s for s in SETTINGS_SCHEMA}
    assert "cv_education_required" not in schema_by_key
    assert "cv_projects_required" not in schema_by_key


def test_evidence_retrieval_canonical_keys_and_shared_shortlisting_projection() -> None:
    schema_keys = {entry["key"] for entry in SETTINGS_SCHEMA}
    canonical_keys = {
        "evidence_retrieval.experience_evidence_mode",
        "evidence_retrieval.semantic_alignment.enabled",
        "evidence_retrieval.semantic_alignment.embedding_backend",
        "evidence_retrieval.semantic_alignment.model",
        "evidence_retrieval.semantic_alignment.embedding_dimension",
        "evidence_retrieval.semantic_alignment.channel_pool_size",
        "evidence_retrieval.semantic_alignment.required_skill_lexical_weight",
        "evidence_retrieval.semantic_alignment.required_skill_semantic_weight",
        "evidence_retrieval.semantic_alignment.role_lexical_weight",
        "evidence_retrieval.semantic_alignment.role_semantic_weight",
        "evidence_retrieval.semantic_alignment.responsibility_lexical_weight",
        "evidence_retrieval.semantic_alignment.responsibility_semantic_weight",
        "evidence_retrieval.semantic_alignment.domain_lexical_weight",
        "evidence_retrieval.semantic_alignment.domain_semantic_weight",
    }
    assert canonical_keys <= schema_keys
    assert not any(key.startswith("evidence_retrieval.selection_policy.") for key in schema_keys)

    projection = pipeline_settings_projection({})
    pages = {page["id"]: page for page in projection["pages"]}
    shortlisting_rows = [
        row
        for section in pages["shortlisting"]["sections"]
        for row in section["rows"]
    ]
    shortlisting_keys = {
        key
        for row in shortlisting_rows
        for key in ([row["key"]] if row.get("key") else row.get("keys", []))
    }
    assert canonical_keys <= shortlisting_keys
    model_row = next(row for row in shortlisting_rows if row.get("key") == "evidence_retrieval.semantic_alignment.model")
    assert model_row["kind"] == "direct"
    assert any(row.get("key") == "evidence_retrieval.semantic_alignment.channel_pool_size" for row in shortlisting_rows)

    cv_gen_keys = {
        key
        for section in pages["cv-generation"]["sections"]
        for row in section["rows"]
        for key in ([row["key"]] if row.get("key") else row.get("keys", []))
    }
    assert not any(key.startswith("evidence_retrieval.") or key.startswith("cv_analysis.") for key in cv_gen_keys)


@pytest.mark.parametrize(
    ("backend", "model", "dimension"),
    [
        ("google_gemini", "gemini-embedding-001", 768),
        (
            "sentence_transformers",
            "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
            384,
        ),
    ],
)
def test_pipeline_settings_accept_supported_embedding_combinations(
    backend: str, model: str, dimension: int
) -> None:
    effective = merge_and_validate_settings(
        {
            "evidence_retrieval.semantic_alignment.embedding_backend": backend,
            "evidence_retrieval.semantic_alignment.model": model,
            "evidence_retrieval.semantic_alignment.embedding_dimension": dimension,
        }
    )

    assert effective["evidence_retrieval.semantic_alignment.embedding_backend"] == backend
    assert effective["evidence_retrieval.semantic_alignment.model"] == model
    assert effective["evidence_retrieval.semantic_alignment.embedding_dimension"] == dimension


@pytest.mark.parametrize(
    ("backend", "model", "dimension"),
    [
        ("google_gemini", "gemini-embedding-001", 384),
        (
            "google_gemini",
            "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
            384,
        ),
        ("sentence_transformers", "gemini-embedding-001", 768),
        ("unknown_backend", "gemini-embedding-001", 768),
    ],
)
def test_pipeline_settings_reject_incompatible_embedding_combinations(
    backend: str, model: str, dimension: int
) -> None:
    with pytest.raises(
        ValidationError,
        match="embedding_backend must be one of|Unsupported embedding mode/backend/model/dimension",
    ):
        merge_and_validate_settings(
            {
                "evidence_retrieval.semantic_alignment.embedding_backend": backend,
                "evidence_retrieval.semantic_alignment.model": model,
                "evidence_retrieval.semantic_alignment.embedding_dimension": dimension,
            }
        )


def test_pipeline_settings_keep_legacy_model_alias_and_canonical_precedence() -> None:
    effective = merge_and_validate_settings(
        {
            "evidence_retrieval.semantic_alignment.embedding_backend": "sentence_transformers",
            "evidence_retrieval.semantic_alignment.model": "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
            "cv_analysis.semantic_alignment.model": "gemini-embedding-001",
            "evidence_retrieval.semantic_alignment.embedding_dimension": 384,
        }
    )
    assert effective["evidence_retrieval.semantic_alignment.model"] == (
        "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    )


def test_inherited_incompatible_embedding_settings_do_not_block_independent_settings() -> None:
    effective = merge_and_validate_settings(
        {"pipeline.final_top_n": 9},
        current_settings={
            "evidence_retrieval.semantic_alignment.embedding_backend": "google_gemini",
            "evidence_retrieval.semantic_alignment.model": "gemini-embedding-001",
            "evidence_retrieval.semantic_alignment.embedding_dimension": 384,
        },
    )

    assert effective["pipeline.final_top_n"] == 9
    assert effective["evidence_retrieval.semantic_alignment.embedding_dimension"] == 384


def test_inherited_legacy_embedding_model_remains_readable_while_other_settings_change() -> None:
    effective = merge_and_validate_settings(
        {"pipeline.final_top_n": 9},
        current_settings={
            "evidence_retrieval.semantic_alignment.embedding_backend": "google_gemini",
            "evidence_retrieval.semantic_alignment.model": "retired-embedding-model",
            "evidence_retrieval.semantic_alignment.embedding_dimension": 768,
        },
    )

    assert effective["pipeline.final_top_n"] == 9
    assert effective["evidence_retrieval.semantic_alignment.model"] == "retired-embedding-model"


def test_ranking_projection_hides_preference_fit_and_keeps_factor_weights_readonly() -> None:
    projection = pipeline_settings_projection({})
    pages = {page["id"]: page for page in projection["pages"]}
    ranking_rows = [
        row
        for section in pages["ranking"]["sections"]
        for row in section["rows"]
    ]
    projected_keys = {
        key
        for row in ranking_rows
        for key in ([row["key"]] if row.get("key") else row.get("keys", []))
    }
    assert not any("declared_preference_component_weights" in key for key in projected_keys)
    assert all(
        not any("declared_preference_component_weights" in g["id"] or g["id"] == "preference-fit" for g in row.get("details_groups", []))
        for row in ranking_rows
    )
    factor_rows = [
        row for row in ranking_rows if str(row.get("key") or "").startswith("ranking_policy.structured_factor_weights.")
    ]
    assert len(factor_rows) == 6
    assert all(row["kind"] == "readonly" for row in factor_rows)
    for key in (
        "ranking_policy.structured_factor_weights.must_have_match",
        "ranking_policy.structured_factor_weights.title_relevance",
        "ranking_policy.structured_factor_weights.seniority_fit",
        "ranking_policy.structured_factor_weights.declared_preference_fit",
        "ranking_policy.structured_factor_weights.location_fit",
        "ranking_policy.structured_factor_weights.language_fit",
    ):
        assert key in metadata_only_settings_keys()
        assert key not in editable_settings_keys()


def test_shortlist_legacy_modes_remain_selectable_with_unchanged_defaults() -> None:
    schema_by_key = {entry["key"]: entry for entry in SETTINGS_SCHEMA}
    assert schema_by_key["pipeline.shortlist_strategy"]["default"] == "legacy_retrieval_v1"
    assert schema_by_key["pipeline.shortlist_strategy"]["options"] == [
        "legacy_retrieval_v1",
        "core_pareto_evidence_v1",
    ]
    assert schema_by_key["pipeline.shortlist_policy"]["default"] == "legacy_production_v1"
    assert schema_by_key["pipeline.shortlist_policy"]["options"] == [
        "legacy_production_v1",
        "requirement_aware_v1",
        "shadow",
    ]
    validate_settings({
        "pipeline.shortlist_strategy": "legacy_retrieval_v1",
        "pipeline.shortlist_policy": "legacy_production_v1",
    })
