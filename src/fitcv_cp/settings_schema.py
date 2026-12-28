"""@meta
name: settings_schema
type: module
domain: runtime
ownership: infrastructure
responsibility:
  - Module metadata placeholder for src.fitcv_cp.settings_schema.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

from __future__ import annotations

import math
from typing import Any

from fitcv.config import DEFAULT_RANKING_REQUEST_MAX_CHARS, load_config
from fitcv.cv_presets import SUPPORTED_PRESETS
from fitcv.rule_filter import DEFAULT_SELECTED_RULE_FILTERS, RULE_FILTER_SIGNALS
from fitcv_cp.semantic_embedding_readiness import SUPPORTED_SEMANTIC_EMBEDDING_CONFIGURATIONS


class ValidationError(ValueError):
    pass


_CV_GENERATION_MODELS = [
    "cx/gpt-5.2",
    "cx/gpt-5.6-luna",
    "cx/gpt-5.5",
]
_CV_PRESET_OPTIONS = sorted(SUPPORTED_PRESETS)
_RULE_FILTER_SELECTABLE_OPTIONS = [str(item["code"]) for item in RULE_FILTER_SIGNALS]
_RESPONSIBILITY_ALIGNMENT_WEIGHT_KEYS: frozenset[str] = frozenset(
    {
    "evidence_retrieval.semantic_alignment.responsibility_lexical_weight",
    "evidence_retrieval.semantic_alignment.responsibility_semantic_weight",
    }
)
_DOMAIN_ALIGNMENT_WEIGHT_KEYS: frozenset[str] = frozenset(
    {
    "evidence_retrieval.semantic_alignment.domain_lexical_weight",
    "evidence_retrieval.semantic_alignment.domain_semantic_weight",
    }
)
_REQUIRED_SKILL_ALIGNMENT_WEIGHT_KEYS: frozenset[str] = frozenset(
    {
    "evidence_retrieval.semantic_alignment.required_skill_lexical_weight",
    "evidence_retrieval.semantic_alignment.required_skill_semantic_weight",
    }
)
_ROLE_ALIGNMENT_WEIGHT_KEYS: frozenset[str] = frozenset(
    {
    "evidence_retrieval.semantic_alignment.role_lexical_weight",
    "evidence_retrieval.semantic_alignment.role_semantic_weight",
    }
)

_AGENTIC_ADVANCED_QUALITY_TARGET_KEYS: frozenset[str] = (
    _RESPONSIBILITY_ALIGNMENT_WEIGHT_KEYS
    | _DOMAIN_ALIGNMENT_WEIGHT_KEYS
    | _REQUIRED_SKILL_ALIGNMENT_WEIGHT_KEYS
    | _ROLE_ALIGNMENT_WEIGHT_KEYS
)
_AGENTIC_ADVANCED_THROUGHPUT_KEYS: frozenset[str] = frozenset({
    "evidence_retrieval.semantic_alignment.channel_pool_size",
})
_AGENTIC_ADVANCED_DIAGNOSTIC_KEYS: frozenset[str] = frozenset({
    "evidence_retrieval.semantic_alignment.model",
})
_UI_SURFACE_EDITABLE = "editable"
_UI_SURFACE_METADATA_ONLY = "metadata_only"
_UI_SURFACE_HIDDEN_LEGACY = "hidden_legacy"
_UI_DEPRECATION_ACTIVE = "active"
_UI_DEPRECATION_HIDDEN = "hidden_deprecated"
_AGENTIC_SECTION_CORE = "agentic-core"
_AGENTIC_SECTION_ADVANCED = "agentic-advanced"
_EXCLUDED_AGENTIC_KEYS: frozenset[str] = frozenset(
    {
        "cv_prompt_version",
        "cv_template_path",
        "skill_synonyms_runtime",
    }
)

_DEFAULT_CONFIG = load_config()
_RANKING_POLICY_DEFAULTS = dict(_DEFAULT_CONFIG.get("ranking_policy") or {})

def _ranking_policy_setting(
    section: str,
    name: str,
    label: str,
    description: str,
    *,
    ui_surface: str | None = None,
) -> dict[str, Any]:
    values = dict(_RANKING_POLICY_DEFAULTS.get(section) or {})
    entry: dict[str, Any] = {
        "key": f"ranking_policy.{section}.{name}",
        "type": "float",
        "default": float(values[name]),
        "label": label,
        "description": description,
        "group": "ranking",
        "config_path": ["ranking_policy", section, name],
    }
    if ui_surface is not None:
        entry["ui_surface"] = ui_surface
    return entry


# ── schema registry ──────────────────────────────────────────────────────────

SETTINGS_SCHEMA: list[dict[str, Any]] = [
    # ── Retrieval ─────────────────────────────────────────────────────────────
    {
        "key": "evidence_retrieval.experience_evidence_mode",
        "type": "str",
        "default": "full",
        "options": ["loose", "full", "strict"],
        "label": "Match strictness",
        "description": "Controls whether project evidence can surface experience-shaped matches across Shortlisting and CV Generation while keeping professional qualifiers explicit.",
        "group": "agentic",
        "config_path": ["evidence_retrieval", "experience_evidence_mode"],
        "legacy_config_path": ["cv_analysis", "experience_evidence_mode"],
        "agentic_section": _AGENTIC_SECTION_CORE,
        "stage": "cross_stage",
        "control_surface": "agentic_runtime",
    },
    {
        "key": "pipeline.vector_search_top_n",
        "type": "int",
        "default": 50,
        "label": "Initial Candidate Pool Size",
        "description": "Higher values broaden recall after deterministic filtering, but they also increase shortlist and downstream ranking latency.",
        "group": "retrieval",
        "config_path": ["pipeline", "vector_search_top_n"],
    },
    {
        "key": "pipeline.shortlist_strategy",
        "type": "str",
        "default": "legacy_retrieval_v1",
        "options": ["legacy_retrieval_v1", "core_pareto_evidence_v1"],
        "label": "Shortlist Admission Strategy",
        "description": "Select legacy retrieval admission or requirement-aware Pareto admission.",
        "group": "retrieval",
        "config_path": ["pipeline", "shortlist_strategy"],
    },
    {
        "key": "pipeline.shortlist_policy",
        "type": "str",
        "default": "legacy_production_v1",
        "options": ["legacy_production_v1", "requirement_aware_v1", "shadow"],
        "label": "Shortlist Eligibility Policy",
        "description": "Controls hard exclusions versus diagnostic-only uncertainty during shortlist admission.",
        "group": "retrieval",
        "config_path": ["pipeline", "shortlist_policy"],
    },
    {
        "key": "pipeline.shortlist_shadow_enabled",
        "type": "bool",
        "default": False,
        "label": "Shortlist Shadow Evaluation",
        "description": "Record requirement-aware comparison without changing legacy downstream inputs.",
        "group": "retrieval",
        "config_path": ["pipeline", "shortlist_shadow_enabled"],
    },
    {
        "key": "pipeline.ai_score_top_n",
        "type": "int",
        "default": 50,
        "label": "AI Reranking Pool Size",
        "description": "Higher values improve semantic coverage, but they increase LLM reranking time and cost.",
        "group": "retrieval",
        "config_path": ["pipeline", "ai_score_top_n"],
    },
    {
        "key": "pipeline.ranking_request_max_chars",
        "type": "int",
        "default": DEFAULT_RANKING_REQUEST_MAX_CHARS,
        "min": 1_000,
        "max": 500_000,
        "label": "Ranking Request Character Budget",
        "description": "Maximum serialized character budget for each AI ranking request before optional evidence is trimmed. Increase this only when your ranking provider supports larger inputs.",
        "group": "retrieval",
        "config_path": ["pipeline", "ranking_request_max_chars"],
        "stage": "ranking",
    },
    {
        "key": "pipeline.final_top_n",
        "type": "int",
        "default": 15,
        "label": "Final Output Count",
        "description": "Bounds how many ranked jobs reach the final output set and late CV stages.",
        "group": "retrieval",
        "config_path": ["pipeline", "final_top_n"],
    },
    {
        "key": "pipeline.evidence_top_k",
        "type": "int",
        "default": 5,
        "label": "Final Evidence Items Per Job",
        "description": "Controls how much bounded evidence cv_analysis keeps per ranked job after merge, dedupe, and final selection.",
        "group": "retrieval",
        "config_path": ["pipeline", "evidence_top_k"],
    },
    {
        "key": "synonym_management.propose_enabled",
        "type": "bool",
        "default": True,
        "label": "Synonym Proposals Enabled",
        "description": "Enable generation and regeneration of synonym proposals from mapping suggestions.",
        "group": "agentic",
        "config_path": ["synonym_management", "propose_enabled"],
        "agentic_section": _AGENTIC_SECTION_CORE,
    },
    {
        "key": "synonym_management.apply_approved_enabled",
        "type": "bool",
        "default": True,
        "label": "Apply Approved Synonyms",
        "description": "Use active approved synonym mappings in future Runs. Runs still capture active bundle identity when disabled.",
        "group": "agentic",
        "config_path": ["synonym_management", "apply_approved_enabled"],
        "agentic_section": _AGENTIC_SECTION_CORE,
    },
    {
        "key": "synonym_management.auto_accept_suggestions_enabled",
        "type": "bool",
        "default": False,
        "label": "Auto-accept Synonym Suggestions",
        "description": "Approve valid suggestions automatically through the same validation and activation transaction used by manual approval.",
        "group": "agentic",
        "config_path": ["synonym_management", "auto_accept_suggestions_enabled"],
        "agentic_section": _AGENTIC_SECTION_CORE,
    },
    {
        "key": "synonym_management.auto_triage_recommendation_enabled",
        "type": "bool",
        "default": True,
        "label": "Auto Triage Recommendation",
        "description": "Automatically generate synonym triage recommendations for pending proposals.",
        "group": "agentic",
        "config_path": ["synonym_management", "auto_triage_recommendation_enabled"],
        "agentic_section": _AGENTIC_SECTION_CORE,
    },
    {
        "key": "reuse.enrich.enabled",
        "type": "bool",
        "default": True,
        "label": "Reuse Enrichment Results",
        "description": "Reuse cached enrichment results on exact-match fingerprints; disable to force fresh enrichment.",
        "group": "agentic",
        "config_path": ["reuse", "enrich", "enabled"],
        "agentic_section": _AGENTIC_SECTION_CORE,
    },
    {
        "key": "reuse.ranking.enabled",
        "type": "bool",
        "default": True,
        "label": "Reuse Ranking Scores",
        "description": "Reuse exact-match ranking AI scores; disable to force fresh reranking compute.",
        "group": "agentic",
        "config_path": ["reuse", "ranking", "enabled"],
        "agentic_section": _AGENTIC_SECTION_CORE,
    },
    {
        "key": "reuse.cv_generation.enabled",
        "type": "bool",
        "default": True,
        "label": "Reuse CV Generation",
        "description": "Reuse exact-match CV generation artifacts; disable to force fresh markdown generation.",
        "group": "agentic",
        "config_path": ["reuse", "cv_generation", "enabled"],
        "agentic_section": _AGENTIC_SECTION_CORE,
    },
    {
        "key": "reuse.synonym_triage.enabled",
        "type": "bool",
        "default": True,
        "label": "Reuse Synonym Triage",
        "description": "Canonical synonym triage reuse gate; when unset, legacy synonym-management reuse key remains backward compatible.",
        "group": "agentic",
        "config_path": ["reuse", "synonym_triage", "enabled"],
        "agentic_section": _AGENTIC_SECTION_CORE,
    },
    {
        "key": "synonym_management.auto_accept_ai_action_enabled",
        "type": "bool",
        "default": True,
        "label": "Auto Accept AI Action",
        "description": "Allow run-all low-risk AI review-required records to be auto-accepted as final CV artifacts by policy.",
        "group": "agentic",
        "config_path": ["synonym_management", "auto_accept_ai_action_enabled"],
        "agentic_section": _AGENTIC_SECTION_CORE,
    },
    {
        "key": "evidence_retrieval.semantic_alignment.enabled",
        "type": "bool",
        "default": False,
        "label": "Semantic Alignment Enabled",
        "description": "Enable hybrid lexical-plus-semantic scoring for Shortlisting and CV Generation required-skill, role, domain, and responsibility alignment.",
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "enabled"],
        "legacy_config_path": ["cv_analysis", "semantic_alignment", "enabled"],
        "agentic_section": _AGENTIC_SECTION_CORE,
    },
    {
        "key": "evidence_retrieval.semantic_alignment.embedding_backend",
        "type": "str",
        "default": "google_gemini",
        "options": ["google_gemini", "sentence_transformers"],
        "label": "Embedding Backend",
        "description": "Select the online Gemini provider, a local-only Sentence Transformers model, or the deterministic test-only backend.",
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "embedding_backend"],
    },
    {
        "key": "evidence_retrieval.semantic_alignment.model",
        "type": "str",
        "default": "gemini-embedding-001",
        "label": "Semantic Alignment Model",
        "description": "Embedding model used for shared semantic skill, role, domain, and responsibility similarity.",
        "options": ["gemini-embedding-001", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"],
        "ui_surface": _UI_SURFACE_METADATA_ONLY,
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "model"],
        "legacy_config_path": ["cv_analysis", "semantic_alignment", "model"],
        "agentic_section": _AGENTIC_SECTION_ADVANCED,
    },
    {
        "key": "evidence_retrieval.semantic_alignment.embedding_dimension",
        "type": "int",
        "default": 768,
        "options": [768, 384],
        "label": "Embedding Dimension",
        "description": "Output vector dimension for the selected embedding model.",
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "embedding_dimension"],
    },
    {
        "key": "evidence_retrieval.semantic_alignment.required_skill_lexical_weight",
        "type": "float",
        "default": 0.70,
        "label": "Required Skill Lexical Weight",
        "description": "Relative weight of lexical overlap inside shared required-skill support for Shortlisting and CV Generation.",
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "required_skill_lexical_weight"],
        "legacy_config_path": ["cv_analysis", "semantic_alignment", "required_skill_lexical_weight"],
        "agentic_section": _AGENTIC_SECTION_ADVANCED,
    },
    {
        "key": "evidence_retrieval.semantic_alignment.required_skill_semantic_weight",
        "type": "float",
        "default": 0.30,
        "label": "Required Skill Semantic Weight",
        "description": "Relative weight of embedding similarity inside shared required-skill support for Shortlisting and CV Generation.",
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "required_skill_semantic_weight"],
        "legacy_config_path": ["cv_analysis", "semantic_alignment", "required_skill_semantic_weight"],
        "agentic_section": _AGENTIC_SECTION_ADVANCED,
    },
    {
        "key": "evidence_retrieval.semantic_alignment.role_lexical_weight",
        "type": "float",
        "default": 0.60,
        "label": "Role Lexical Weight",
        "description": "Relative weight of lexical overlap and role-family heuristics inside shared role alignment.",
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "role_lexical_weight"],
        "legacy_config_path": ["cv_analysis", "semantic_alignment", "role_lexical_weight"],
        "agentic_section": _AGENTIC_SECTION_ADVANCED,
    },
    {
        "key": "evidence_retrieval.semantic_alignment.role_semantic_weight",
        "type": "float",
        "default": 0.40,
        "label": "Role Semantic Weight",
        "description": "Relative weight of embedding similarity inside shared role alignment.",
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "role_semantic_weight"],
        "legacy_config_path": ["cv_analysis", "semantic_alignment", "role_semantic_weight"],
        "agentic_section": _AGENTIC_SECTION_ADVANCED,
    },
    {
        "key": "evidence_retrieval.semantic_alignment.responsibility_lexical_weight",
        "type": "float",
        "default": 0.25,
        "label": "Responsibility Lexical Weight",
        "description": "Relative weight of lexical overlap inside shared responsibility alignment.",
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "responsibility_lexical_weight"],
        "legacy_config_path": ["cv_analysis", "semantic_alignment", "responsibility_lexical_weight"],
        "agentic_section": _AGENTIC_SECTION_ADVANCED,
    },
    {
        "key": "evidence_retrieval.semantic_alignment.responsibility_semantic_weight",
        "type": "float",
        "default": 0.75,
        "label": "Responsibility Semantic Weight",
        "description": "Relative weight of embedding similarity inside shared responsibility alignment.",
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "responsibility_semantic_weight"],
        "legacy_config_path": ["cv_analysis", "semantic_alignment", "responsibility_semantic_weight"],
        "agentic_section": _AGENTIC_SECTION_ADVANCED,
    },
    {
        "key": "evidence_retrieval.semantic_alignment.domain_lexical_weight",
        "type": "float",
        "default": 0.40,
        "label": "Domain Lexical Weight",
        "description": "Relative weight of lexical overlap inside shared domain alignment.",
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "domain_lexical_weight"],
        "legacy_config_path": ["cv_analysis", "semantic_alignment", "domain_lexical_weight"],
        "agentic_section": _AGENTIC_SECTION_ADVANCED,
    },
    {
        "key": "evidence_retrieval.semantic_alignment.domain_semantic_weight",
        "type": "float",
        "default": 0.60,
        "label": "Domain Semantic Weight",
        "description": "Relative weight of embedding similarity inside shared domain alignment.",
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "domain_semantic_weight"],
        "legacy_config_path": ["cv_analysis", "semantic_alignment", "domain_semantic_weight"],
        "agentic_section": _AGENTIC_SECTION_ADVANCED,
    },
    {
        "key": "evidence_retrieval.semantic_alignment.channel_pool_size",
        "type": "int",
        "default": 4,
        "label": "Semantic Channel Pool Size",
        "description": "Maximum number of candidates retained per retrieval channel for Shortlisting and CV Generation before merge and final selection.",
        "group": "retrieval",
        "config_path": ["evidence_retrieval", "semantic_alignment", "channel_pool_size"],
        "legacy_config_path": ["cv_analysis", "semantic_alignment", "channel_pool_size"],
        "agentic_section": _AGENTIC_SECTION_ADVANCED,
    },
    # ── Timing / Throttling ───────────────────────────────────────────────────
    {
        "key": "llm_runtime.request_start_interval_secs",
        "type": "float",
        "float_range": "nonnegative",
        "default": 0.0,
        "label": "Minimum Request Start Interval (seconds)",
        "description": "Minimum time between generative request starts for the same provider connection. Zero disables pacing; retry backoff remains separate.",
        "group": "timing",
        "config_path": ["llm_runtime", "request_start_interval_secs"],
    },
    {
        "key": "stage_runtime.enrich.concurrency",
        "type": "int",
        "default": 8,
        "label": "Maximum Concurrent Jobs",
        "description": "Maximum number of Enrichment jobs that may run simultaneously.",
        "group": "timing",
        "config_path": ["stage_runtime", "enrich", "concurrency"],
    },
    {
        "key": "stage_runtime.ranking.concurrency",
        "type": "int",
        "default": 4,
        "label": "Maximum Concurrent Jobs",
        "description": "Maximum number of Ranking jobs that may run simultaneously.",
        "group": "timing",
        "config_path": ["stage_runtime", "ranking", "concurrency"],
    },
    {
        "key": "stage_runtime.cv_generation.concurrency",
        "type": "int",
        "default": 4,
        "label": "Maximum Concurrent Jobs",
        "description": "Maximum number of CV Generation jobs that may run simultaneously.",
        "group": "timing",
        "config_path": ["stage_runtime", "cv_generation", "concurrency"],
    },
    # ── Run Lifecycle ─────────────────────────────────────────────────────────
    {
        "key": "run_lifecycle.max_runtime_minutes",
        "type": "int",
        "default": 240,
        "label": "Maximum Run Duration (Minutes)",
        "description": "Safety guard for unfinished runs. Lower values fail or cancel stuck runs sooner; higher values allow longer recovery windows.",
        "group": "run_lifecycle",
        "config_path": ["run_lifecycle", "max_runtime_minutes"],
    },
    # ── Ranking Policy ────────────────────────────────────────────────────────
    *[
        _ranking_policy_setting(section, name, label, description, ui_surface=ui_surface)
        for section, name, label, description, ui_surface in (
            ("structured_factor_weights", "must_have_match", "Structured Weight: Must-Have Match", "Structured-fit diagnostic/reserved weight for required-skill coverage; does not directly determine the final score.", _UI_SURFACE_METADATA_ONLY),
            ("structured_factor_weights", "title_relevance", "Structured Weight: Title Relevance", "Structured-fit diagnostic/reserved weight for target-role alignment; does not directly determine the final score.", _UI_SURFACE_METADATA_ONLY),
            ("structured_factor_weights", "seniority_fit", "Structured Weight: Seniority Fit", "Structured-fit diagnostic/reserved weight for seniority alignment; does not directly determine the final score.", _UI_SURFACE_METADATA_ONLY),
            ("structured_factor_weights", "declared_preference_fit", "Structured Weight: Declared Preference Fit", "Structured-fit diagnostic/reserved weight for explicit candidate preferences; does not directly determine the final score.", _UI_SURFACE_METADATA_ONLY),
            ("structured_factor_weights", "location_fit", "Structured Weight: Location Fit", "Structured-fit diagnostic/reserved weight for canonical location fit; does not directly determine the final score.", _UI_SURFACE_METADATA_ONLY),
            ("structured_factor_weights", "language_fit", "Structured Weight: Language Fit", "Structured-fit diagnostic/reserved weight for canonical language fit; the confirmed required-language adjustment is separate.", _UI_SURFACE_METADATA_ONLY),
            ("declared_preference_component_weights", "domain", "Declared Preference Weight: Domain", "Relative domain importance within declared_preference_fit.", _UI_SURFACE_HIDDEN_LEGACY),
            ("declared_preference_component_weights", "role_family", "Declared Preference Weight: Role Family", "Relative role-family importance within declared_preference_fit.", _UI_SURFACE_HIDDEN_LEGACY),
            ("declared_preference_component_weights", "work_mode", "Declared Preference Weight: Work Mode", "Relative work-mode importance within declared_preference_fit.", _UI_SURFACE_HIDDEN_LEGACY),
            ("missing_value_defaults", "holistic_ai_fit", "Missing Default: Holistic AI Fit", "Stable fallback for a missing holistic AI fit scalar.", None),
            ("missing_value_defaults", "must_have_match", "Missing Default: Must-Have Match", "Stable fallback for missing required-skill coverage.", None),
            ("missing_value_defaults", "title_relevance", "Missing Default: Title Relevance", "Stable fallback for missing title relevance.", None),
            ("missing_value_defaults", "seniority_fit", "Missing Default: Seniority Fit", "Stable fallback for missing seniority fit.", None),
            ("missing_value_defaults", "declared_preference_fit", "Missing Default: Declared Preference Fit", "Stable fallback for missing declared preference fit.", None),
            ("missing_value_defaults", "location_fit", "Missing Default: Location Fit", "Stable fallback for missing location fit.", None),
            ("missing_value_defaults", "language_fit", "Missing Default: Language Fit", "Stable fallback for missing language fit.", None),
            ("fit_label_thresholds", "strong", "Threshold: Strong Baseline Fit", "Minimum unrounded baseline_fit classified as strong.", None),
            ("fit_label_thresholds", "stretch", "Threshold: Stretch Baseline Fit", "Minimum unrounded baseline_fit classified as stretch.", None),
        )
    ],
    # ── Global Job Filters ──────────────────────────────────────────────────────────────────────
    {
        "key": "global_job_filters.applications_count_max",
        "type": "int",
        "default": 200,
        "label": "Maximum Applicant Count",
        "description": "Reject jobs before enrichment when the applicant count exceeds this threshold.",
        "group": "global_job_filters",
        "config_path": ["global_job_filters", "applications_count_max"],
    },
    {
        "key": "global_job_filters.max_age_days",
        "type": "int",
        "default": 30,
        "label": "Maximum Posting Age (Days)",
        "description": "Reject jobs before enrichment when the posting is older than this many days. Missing posted date still passes.",
        "group": "global_job_filters",
        "config_path": ["global_job_filters", "max_age_days"],
    },
    {
        "key": "rule_filter.selected_filters",
        "type": "list[str]",
        "default": list(DEFAULT_SELECTED_RULE_FILTERS),
        "label": "Blocking Rule Filters",
        "description": "Choose which post-enrichment deterministic rule filters reject jobs. Unselected filters are still evaluated and recorded as marks.",
        "options": _RULE_FILTER_SELECTABLE_OPTIONS,
        "group": "rule_filter",
        "config_path": ["rule_filter", "selected_filters"],
    },
    # ── CV Generation ──────────────────────────────────────────────────────
    {
        "key": "cv_generation_model",
        "type": "str",
        "default": "cx/gpt-5.6-luna",
        "label": "CV Generation Model",
        "description": "Choose the model that writes final CV content for future runs.",
        "options": _CV_GENERATION_MODELS,
        "ui_surface": _UI_SURFACE_EDITABLE,
        "ui_deprecation_state": _UI_DEPRECATION_HIDDEN,
        "group": "cv_composition",
        "config_path": ["cv", "generation", "model"],
    },
    {
        "key": "cv.workflow.max_rounds",
        "type": "int",
        "default": 3,
        "min": 1,
        "label": "Maximum CV Generation Rounds",
        "description": "Maximum total semantic CV-generation rounds for future runs.",
        "ui_surface": _UI_SURFACE_EDITABLE,
        "group": "cv_preset",
        "config_path": ["cv", "workflow", "max_rounds"],
    },
    {
        "key": "cv_preset",
        "type": "str",
        "default": "mycvs",
        "label": "CV Preset",
        "description": "The CV preset to use for generation. Controls template, section order, and supported composition options.",
        "options": _CV_PRESET_OPTIONS,
        "ui_surface": _UI_SURFACE_METADATA_ONLY,
        "group": "cv_preset",
        "config_path": ["cv", "preset"],
    },
    # ── CV Composition ─────────────────────────────────────────────────────────
    {
        "key": "cv_summary_enabled",
        "type": "bool",
        "default": True,
        "label": "Include Summary",
        "description": "Whether to include a professional summary section in generated CVs.",
        "group": "cv_composition",
        "config_path": ["cv", "composition", "summary", "enabled"],
    },
    {
        "key": "cv_education_enabled",
        "type": "bool",
        "default": True,
        "label": "Include Education",
        "description": "Whether to include an Education section in generated CVs.",
        "group": "cv_composition",
        "config_path": ["cv", "composition", "education", "enabled"],
    },
    {
        "key": "cv_experience_enabled",
        "type": "bool",
        "default": True,
        "label": "Include Experience",
        "description": "Whether to include a Work Experience section in generated CVs.",
        "group": "cv_composition",
        "config_path": ["cv", "composition", "experience", "enabled"],
    },
    {
        "key": "cv_skills_enabled",
        "type": "bool",
        "default": True,
        "label": "Include Skills",
        "description": "Whether to include a Skills section in generated CVs.",
        "group": "cv_composition",
        "config_path": ["cv", "composition", "skills", "enabled"],
    },
    {
        "key": "cv_certifications_enabled",
        "type": "bool",
        "default": True,
        "label": "Include Certifications",
        "description": "Whether to include a Certifications section in generated CVs.",
        "group": "cv_composition",
        "config_path": ["cv", "composition", "certifications", "enabled"],
    },
    {
        "key": "cv_projects_enabled",
        "type": "bool",
        "default": True,
        "label": "Include Projects",
        "description": "Whether to include a Projects section in generated CVs.",
        "group": "cv_composition",
        "config_path": ["cv", "composition", "projects", "enabled"],
    },
    {
        "key": "cv_publications_enabled",
        "type": "bool",
        "default": False,
        "label": "Include Publications",
        "description": "Include Publications in presets that support it. The fixed myCVs template has no Publications heading.",
        "group": "cv_composition",
        "config_path": ["cv", "composition", "publications", "enabled"],
    },
    {
        "key": "cv_languages_enabled",
        "type": "bool",
        "default": True,
        "label": "Include Languages",
        "description": "Whether to include a Languages section in generated CVs.",
        "group": "cv_composition",
        "config_path": ["cv", "composition", "languages", "enabled"],
    },
    # ── CV Validation ────────────────────────────────────────────────────────
    {
        "key": "cv_max_pages",
        "type": "int",
        "default": 2,
        "label": "CV Maximum Pages",
        "description": "Warning-only page budget for generated CV documents.",
        "group": "cv_validation",
        "config_path": ["cv", "validation", "max_pages"],
    },
]


def _resolve_config_path_default(
    config: dict[str, Any],
    path: list[str],
) -> Any:
    current: Any = config
    for part in path:
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _copy_default_value(value: Any) -> Any:
    if isinstance(value, list):
        return list(value)
    return value


def _copy_schema_entries(schema: list[dict[str, Any]]) -> list[dict[str, Any]]:
    copied: list[dict[str, Any]] = []
    for entry in schema:
        cloned = dict(entry)
        cloned["default"] = _copy_default_value(cloned.get("default"))
        copied.append(cloned)
    return copied

def settings_schema_with_runtime_defaults(
    baseline_config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    schema = _copy_schema_entries(SETTINGS_SCHEMA)
    if baseline_config is None:
        try:
            baseline_config = load_config()
        except Exception:
            baseline_config = {}

    for entry in schema:
        declared_default = _copy_default_value(entry.get("default"))
        entry["declared_default"] = declared_default
        baseline_default = _copy_default_value(declared_default)
        config_path = entry.get("config_path")
        if not isinstance(config_path, list) or not config_path:
            entry["baseline_default"] = _copy_default_value(baseline_default)
            entry["default"] = _copy_default_value(baseline_default)
            continue
        resolved_default = _resolve_config_path_default(baseline_config, config_path)
        if resolved_default is None:
            legacy_path = entry.get("legacy_config_path")
            if isinstance(legacy_path, list) and legacy_path:
                resolved_default = _resolve_config_path_default(baseline_config, legacy_path)
        if resolved_default is not None:
            if isinstance(declared_default, list) and isinstance(resolved_default, list):
                baseline_default = [str(value) for value in resolved_default]
            else:
                baseline_default = resolved_default
        entry["baseline_default"] = _copy_default_value(baseline_default)
        entry["default"] = _copy_default_value(baseline_default)

    semantic = dict(
        ((baseline_config or {}).get("evidence_retrieval") or {}).get("semantic_alignment") or {}
    )
    if semantic.get("embedding_dimension") is None:
        backend = semantic.get("embedding_backend") or "google_gemini"
        model = semantic.get("model") or "gemini-embedding-001"
        native_dimension = {
            ("google_gemini", "gemini-embedding-001"): 768,
            (
                "sentence_transformers",
                "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
            ): 384,
            ("sqlite_deterministic_local", "hash-v1"): 256,
        }.get((backend, model))
        if native_dimension is not None:
            for entry in schema:
                if entry.get("key") == "evidence_retrieval.semantic_alignment.embedding_dimension":
                    entry["baseline_default"] = native_dimension
                    entry["default"] = native_dimension
                    break
    return schema

def _ordered_schema_keys(predicate: Any) -> list[str]:
    return [
        str(entry["key"])
        for entry in SETTINGS_SCHEMA
        if bool(predicate(entry))
    ]


def _ordered_key_projection(keys: list[str]) -> list[str]:
    known_keys = {str(entry["key"]) for entry in SETTINGS_SCHEMA}
    return [key for key in keys if key in known_keys]


def _derive_ranking_groups() -> dict[str, list[str]]:
    return {
        "ranking-weights": _ordered_key_projection([
            "ranking_policy.structured_factor_weights.must_have_match",
            "ranking_policy.structured_factor_weights.title_relevance",
            "ranking_policy.structured_factor_weights.seniority_fit",
            "ranking_policy.structured_factor_weights.declared_preference_fit",
            "ranking_policy.structured_factor_weights.location_fit",
            "ranking_policy.structured_factor_weights.language_fit",
        ]),
        "preference-fit-weights": _ordered_key_projection([
            "ranking_policy.declared_preference_component_weights.domain",
            "ranking_policy.declared_preference_component_weights.role_family",
            "ranking_policy.declared_preference_component_weights.work_mode",
        ]),
        "ranking-missing-defaults": _ordered_key_projection([
            "ranking_policy.missing_value_defaults.holistic_ai_fit",
            "ranking_policy.missing_value_defaults.must_have_match",
            "ranking_policy.missing_value_defaults.title_relevance",
            "ranking_policy.missing_value_defaults.seniority_fit",
            "ranking_policy.missing_value_defaults.declared_preference_fit",
            "ranking_policy.missing_value_defaults.location_fit",
            "ranking_policy.missing_value_defaults.language_fit",
        ]),
        "fit-label-thresholds": _ordered_key_projection([
            "ranking_policy.fit_label_thresholds.strong",
            "ranking_policy.fit_label_thresholds.stretch",
        ]),
    }


def _derive_settings_sections() -> dict[str, list[str]]:
    return {
        "retrieval-core": _ordered_key_projection([
            "pipeline.shortlist_strategy",
            "pipeline.shortlist_policy",
            "pipeline.shortlist_shadow_enabled",
            "pipeline.vector_search_top_n",
            "pipeline.ai_score_top_n",
            "pipeline.final_top_n",
            "pipeline.evidence_top_k",
        ]),
        "timing": _ordered_key_projection([
            "llm_runtime.request_start_interval_secs",
            "stage_runtime.enrich.concurrency",
            "stage_runtime.ranking.concurrency",
            "stage_runtime.cv_generation.concurrency",
        ]),
        "run-lifecycle": _ordered_key_projection([
            "run_lifecycle.max_runtime_minutes",
        ]),
        "global-job-filters": _ordered_key_projection([
            "global_job_filters.applications_count_max",
            "global_job_filters.max_age_days",
        ]),
        "rule-filter": _ordered_key_projection([
            "rule_filter.selected_filters",
        ]),
    }


def _derive_agentic_settings_sections() -> dict[str, list[str]]:
    return {
        "agentic-enablement": _ordered_key_projection([
            "evidence_retrieval.experience_evidence_mode",
            "evidence_retrieval.semantic_alignment.enabled",
            "synonym_management.propose_enabled",
            "synonym_management.apply_approved_enabled",
            "reuse.enrich.enabled",
            "reuse.ranking.enabled",
            "reuse.cv_generation.enabled",
            "reuse.synonym_triage.enabled",
        ]),
        "agentic-reuse": _ordered_key_projection([
            "reuse.enrich.enabled",
            "reuse.ranking.enabled",
            "reuse.cv_generation.enabled",
            "reuse.synonym_triage.enabled",
        ]),
        "agentic-automation": _ordered_key_projection([
            "synonym_management.auto_triage_recommendation_enabled",
            "synonym_management.auto_accept_suggestions_enabled",
            "synonym_management.auto_accept_ai_action_enabled",
        ]),
        "agentic-advanced": _ordered_key_projection([
            "evidence_retrieval.semantic_alignment.required_skill_lexical_weight",
            "evidence_retrieval.semantic_alignment.required_skill_semantic_weight",
            "evidence_retrieval.semantic_alignment.role_lexical_weight",
            "evidence_retrieval.semantic_alignment.role_semantic_weight",
            "evidence_retrieval.semantic_alignment.responsibility_lexical_weight",
            "evidence_retrieval.semantic_alignment.responsibility_semantic_weight",
            "evidence_retrieval.semantic_alignment.domain_lexical_weight",
            "evidence_retrieval.semantic_alignment.domain_semantic_weight",
            "evidence_retrieval.semantic_alignment.channel_pool_size",
        ]),
    }


def _derive_cv_groups() -> dict[str, list[str]]:
    return {
        "cv-preset": _ordered_key_projection([
            "cv_preset",
            "cv_generation_model",
        ]),
        "cv-composition": _ordered_key_projection([
            "cv_summary_enabled",
            "cv_education_enabled",
            "cv_experience_enabled",
            "cv_skills_enabled",
            "cv_certifications_enabled",
            "cv_projects_enabled",
            "cv_publications_enabled",
            "cv_languages_enabled",
        ]),
        "cv-validation": _ordered_key_projection([
            "cv_max_pages",
        ]),
    }


RANKING_GROUPS: dict[str, list[str]] = _derive_ranking_groups()
SETTINGS_SECTIONS: dict[str, list[str]] = _derive_settings_sections()
AGENTIC_SETTINGS_SECTIONS: dict[str, list[str]] = _derive_agentic_settings_sections()
CV_GROUPS: dict[str, list[str]] = _derive_cv_groups()


ALL_GROUP_REGISTRIES: dict[str, dict[str, list[str]]] = {
    "ranking": RANKING_GROUPS,
    "cv": CV_GROUPS,
}

# Build lookup maps once
_ALL_SCHEMA_BY_KEY: dict[str, dict[str, Any]] = {s["key"]: s for s in SETTINGS_SCHEMA}
RETIRED_SETTINGS_KEYS = {
    "cv.workflow.enabled",
    "cv.workflow.mode",
    "stage_runtime.cv_analysis.concurrency",
    "reuse.cv_analysis.enabled",
    "preference_optimization.ranking_mode",
    "preference_optimization.personalization_strength",
}
NON_OVERRIDABLE_SETTINGS_KEYS = frozenset({"cv.workflow.regenerate"})
_METADATA_ONLY_KEYS: frozenset[str] = frozenset(
    entry["key"]
    for entry in SETTINGS_SCHEMA
    if entry.get("ui_surface") == _UI_SURFACE_METADATA_ONLY
)
_HIDDEN_LEGACY_KEYS: frozenset[str] = frozenset(
    entry["key"]
    for entry in SETTINGS_SCHEMA
    if entry.get("ui_surface") == _UI_SURFACE_HIDDEN_LEGACY
)
_EDITABLE_KEYS: frozenset[str] = frozenset(
    entry["key"]
    for entry in SETTINGS_SCHEMA
    if entry.get("ui_surface", _UI_SURFACE_EDITABLE) == _UI_SURFACE_EDITABLE
)
_HIDDEN_DEPRECATED_KEYS: frozenset[str] = frozenset(
    entry["key"]
    for entry in SETTINGS_SCHEMA
    if entry.get("ui_deprecation_state") == _UI_DEPRECATION_HIDDEN
)
# Transitional overlap contract: hidden-deprecated keys must not remain editable unless explicitly allowlisted.
_EDITABLE_HIDDEN_DEPRECATED_ALLOWLIST: frozenset[str] = frozenset({"cv_generation_model"})
_AGENTIC_KEYS: frozenset[str] = frozenset(
    entry["key"]
    for entry in SETTINGS_SCHEMA
    if isinstance(entry.get("agentic_section"), str)
)
_EDITABLE_AGENTIC_KEYS: frozenset[str] = frozenset(
    key for key in _AGENTIC_KEYS if key in _EDITABLE_KEYS
)
_METADATA_ONLY_AGENTIC_KEYS: frozenset[str] = frozenset(
    key for key in _AGENTIC_KEYS if key in _METADATA_ONLY_KEYS
)
_STRUCTURED_WEIGHT_KEYS: frozenset[str] = frozenset(
    s["key"] for s in SETTINGS_SCHEMA
    if s["key"].startswith("ranking_policy.structured_factor_weights.")
)
_PREFERENCE_WEIGHT_KEYS: frozenset[str] = frozenset(
    s["key"] for s in SETTINGS_SCHEMA
    if s["key"].startswith("ranking_policy.declared_preference_component_weights.")
)
PREFERENCE_FIT_BALANCE_KEYS: frozenset[str] = _PREFERENCE_WEIGHT_KEYS

# Declarative constraint registry (Task 4 Step 1): behavior still enforced by legacy checks below.
_RELATIONAL_ORDER_CONSTRAINTS: tuple[tuple[str, str, bool, str], ...] = (
    (
        "pipeline.vector_search_top_n",
        "pipeline.ai_score_top_n",
        False,
        "pipeline.ai_score_top_n ({rhs}) must be <= pipeline.vector_search_top_n ({lhs})",
    ),
    (
        "pipeline.ai_score_top_n",
        "pipeline.final_top_n",
        False,
        "pipeline.final_top_n ({rhs}) must be <= pipeline.ai_score_top_n ({lhs})",
    ),
    (
        "ranking_policy.fit_label_thresholds.strong",
        "ranking_policy.fit_label_thresholds.stretch",
        True,
        "ranking_policy.fit_label_thresholds.strong ({lhs}) must be > stretch ({rhs})",
    ),
)

_WEIGHT_SUM_CONSTRAINTS: tuple[tuple[frozenset[str], str], ...] = (
    (_STRUCTURED_WEIGHT_KEYS, "ranking_policy.structured_factor_weights"),
    (_PREFERENCE_WEIGHT_KEYS, "ranking_policy.declared_preference_component_weights"),
    (_RESPONSIBILITY_ALIGNMENT_WEIGHT_KEYS, "evidence_retrieval responsibility semantic alignment weights"),
    (_REQUIRED_SKILL_ALIGNMENT_WEIGHT_KEYS, "evidence_retrieval required-skill semantic alignment weights"),
    (_ROLE_ALIGNMENT_WEIGHT_KEYS, "evidence_retrieval role semantic alignment weights"),
    (_DOMAIN_ALIGNMENT_WEIGHT_KEYS, "evidence_retrieval domain semantic alignment weights"),
)


_IA_DOMAIN_GENERAL = "general"
_IA_DOMAIN_LAYERS = "layers"
_IA_DOMAIN_STAGES = "stages"
_IA_DOMAIN_RULES = "rules"
_IA_DOMAIN_INTEGRATIONS = "integrations"
_IA_DOMAIN_ADVANCED = "advanced"
COMPLEXITY_VIEW_BASIC = "basic"
COMPLEXITY_VIEW_ADVANCED = "advanced"
COMPLEXITY_VIEW_ALL = "all"

DECISION_STATUS_NEEDS_REVIEW = "needs_review"
DECISION_STATUS_RECOMMENDED = "recommended"
DECISION_STATUS_CONFIGURED = "configured"
DECISION_STATUS_ADVANCED = "advanced"
DECISION_STATUS_ALL = "all"

REASON_CODE_MISSING_REQUIRED = "missing_required"
REASON_CODE_CONFLICT = "conflict"
REASON_CODE_LOW_CONFIDENCE = "low_confidence"
REASON_CODE_QUALITY_RISK = "quality_risk"
REASON_CODE_CHANGED_FROM_DEFAULT = "changed_from_default"
REASON_CODE_RECOMMENDED_DELTA = "recommended_delta"
REASON_CODE_ADVANCED_ONLY = "advanced_only"
REASON_CODE_UNUSED = "unused"

_DECISION_STATUS_PRIORITY: dict[str, int] = {
    DECISION_STATUS_NEEDS_REVIEW: 0,
    DECISION_STATUS_RECOMMENDED: 1,
    DECISION_STATUS_CONFIGURED: 2,
    DECISION_STATUS_ADVANCED: 3,
    DECISION_STATUS_ALL: 4,
}

_BLOCKING_REASON_CODES: frozenset[str] = frozenset(
    {
        REASON_CODE_MISSING_REQUIRED,
        REASON_CODE_CONFLICT,
        REASON_CODE_LOW_CONFIDENCE,
        REASON_CODE_QUALITY_RISK,
    }
)

_WORKFLOW_STAGE_NORMALIZE = "normalize"
_WORKFLOW_STAGE_ENRICH = "enrich"
_WORKFLOW_STAGE_RULE_FILTER = "rule_filter"
_WORKFLOW_STAGE_SHORTLIST = "shortlist"
_WORKFLOW_STAGE_RANKING = "ranking"
_WORKFLOW_STAGE_CV_ANALYSIS = "cv_analysis"
_WORKFLOW_STAGE_CV_GENERATION = "cv_generation"

_GROUP_TO_IA_DOMAIN: dict[str, str] = {
    "retrieval": _IA_DOMAIN_STAGES,
    "global_job_filters": _IA_DOMAIN_RULES,
    "rule_filter": _IA_DOMAIN_RULES,
    "run_lifecycle": _IA_DOMAIN_STAGES,
    "ranking": _IA_DOMAIN_RULES,
    "timing": _IA_DOMAIN_ADVANCED,
    "agentic": _IA_DOMAIN_INTEGRATIONS,
    "cv_composition": _IA_DOMAIN_GENERAL,
    "cv_validation": _IA_DOMAIN_STAGES,
    "cv_preset": _IA_DOMAIN_LAYERS,
}

_GROUP_TO_WORKFLOW_STAGES: dict[str, tuple[str, ...]] = {
    "retrieval": (
        _WORKFLOW_STAGE_NORMALIZE,
        _WORKFLOW_STAGE_ENRICH,
        _WORKFLOW_STAGE_RULE_FILTER,
        _WORKFLOW_STAGE_SHORTLIST,
    ),
    "global_job_filters": (
        _WORKFLOW_STAGE_ENRICH,
        _WORKFLOW_STAGE_RULE_FILTER,
    ),
    "rule_filter": (
        _WORKFLOW_STAGE_RULE_FILTER,
    ),
    "run_lifecycle": (
        _WORKFLOW_STAGE_NORMALIZE,
        _WORKFLOW_STAGE_ENRICH,
        _WORKFLOW_STAGE_RULE_FILTER,
        _WORKFLOW_STAGE_SHORTLIST,
        _WORKFLOW_STAGE_RANKING,
        _WORKFLOW_STAGE_CV_GENERATION,
    ),
    "ranking": (
        _WORKFLOW_STAGE_SHORTLIST,
        _WORKFLOW_STAGE_RANKING,
    ),
    "timing": (
        _WORKFLOW_STAGE_ENRICH,
        _WORKFLOW_STAGE_RANKING,
        _WORKFLOW_STAGE_CV_GENERATION,
    ),
    "agentic": (
        _WORKFLOW_STAGE_SHORTLIST,
        _WORKFLOW_STAGE_CV_GENERATION,
    ),
    "cv_composition": (
        _WORKFLOW_STAGE_CV_GENERATION,
    ),
    "cv_validation": (
        _WORKFLOW_STAGE_CV_GENERATION,
    ),
    "cv_preset": (
        _WORKFLOW_STAGE_CV_GENERATION,
    ),
}

_GROUP_TO_APPLIES_WHEN: dict[str, str] = {
    "retrieval": "Used while constructing and narrowing candidate sets before final scoring and synthesis.",
    "global_job_filters": "Used when deterministic global filters evaluate enriched jobs.",
    "rule_filter": "Used when rule-filter stage decides reject vs pass marks.",
    "run_lifecycle": "Used by control-plane timeout guard for queued/running/manual-wait runs.",
    "ranking": "Used during reranking, fit labeling, and gap classification.",
    "timing": "Used by enrich, ranking, and cv_generation runtime throttling/concurrency controls.",
    "agentic": "Used by shared evidence-retrieval semantic alignment and synonym-management controls.",
    "cv_composition": "Used when CV generation decides section visibility and output composition intent.",
    "cv_validation": "Used by post-generation CV validation checks.",
    "cv_preset": "Used when resolving CV preset/model defaults for generation.",
}

_STAGE_CROSS_STAGE = "cross_stage"

_CONTROL_SURFACE_STANDARD_PIPELINE = "standard_pipeline"
_CONTROL_SURFACE_AGENTIC_RUNTIME = "agentic_runtime"
_CONTROL_SURFACE_SHARED = "shared"

def _seed_schema_entry_metadata(entry: dict[str, Any]) -> None:
    key = str(entry.get("key") or "")
    # Keep deprecated configuration readable while projecting it as cross-stage
    # compatibility metadata rather than exposing CV Analysis as an active stage.
    if str(entry.get("stage") or "").strip() == _WORKFLOW_STAGE_CV_ANALYSIS:
        entry["stage"] = _STAGE_CROSS_STAGE
    if key == "pipeline.vector_search_top_n":
        entry.setdefault("stage", _WORKFLOW_STAGE_SHORTLIST)
        entry.setdefault("control_surface", _CONTROL_SURFACE_STANDARD_PIPELINE)
        return
    if key in {"pipeline.ai_score_top_n", "pipeline.final_top_n"}:
        entry.setdefault("stage", _WORKFLOW_STAGE_RANKING)
        entry.setdefault("control_surface", _CONTROL_SURFACE_STANDARD_PIPELINE)
        return
    if key == "pipeline.evidence_top_k":
        entry.setdefault("stage", _STAGE_CROSS_STAGE)
        entry.setdefault("control_surface", _CONTROL_SURFACE_STANDARD_PIPELINE)
        return
    if key.startswith("evidence_retrieval.semantic_alignment."):
        entry.setdefault("stage", _STAGE_CROSS_STAGE)
        entry.setdefault("control_surface", _CONTROL_SURFACE_AGENTIC_RUNTIME)
        entry.setdefault(
            "workflow_stages",
            [_WORKFLOW_STAGE_SHORTLIST, _WORKFLOW_STAGE_CV_GENERATION, _STAGE_CROSS_STAGE],
        )

for _schema_entry in SETTINGS_SCHEMA:
    _seed_schema_entry_metadata(_schema_entry)

_DECISION_AREA_ENABLEMENT = "enablement"
_DECISION_AREA_BEHAVIOR = "behavior"
_DECISION_AREA_QUALITY_TARGETS = "quality_targets"
_DECISION_AREA_THROUGHPUT = "throughput"
_DECISION_AREA_AUTOMATION = "automation"
_DECISION_AREA_SAFEGUARDS = "safeguards"
_DECISION_AREA_DIAGNOSTICS = "diagnostics"

_HIGH_RISK_GROUPS: frozenset[str] = frozenset({"ranking", "timing"})
_MEDIUM_RISK_GROUPS: frozenset[str] = frozenset(
    {"retrieval", "agentic", "run_lifecycle", "global_job_filters", "rule_filter"}
)
_DANGER_ZONE_GROUPS: frozenset[str] = frozenset({"timing", "run_lifecycle"})

def _risk_for_entry(entry: dict[str, Any]) -> str:
    group = str(entry.get("group") or "")
    key = str(entry.get("key") or "")
    entry_type = str(entry.get("type") or "")
    if key in _METADATA_ONLY_KEYS:
        return "low"
    if group in _HIGH_RISK_GROUPS:
        return "high"
    if group in _MEDIUM_RISK_GROUPS:
        return "medium"
    if entry_type == "float":
        return "high"
    return "low"

def _default_ia_domain(entry: dict[str, Any]) -> str:
    key = str(entry.get("key") or "")
    if key in _METADATA_ONLY_KEYS:
        return _IA_DOMAIN_LAYERS
    group = str(entry.get("group") or "")
    return _GROUP_TO_IA_DOMAIN.get(group, _IA_DOMAIN_ADVANCED)

def _default_stage_id(entry: dict[str, Any]) -> str:
    explicit_stage = str(entry.get("stage") or "").strip()
    if explicit_stage:
        return explicit_stage
    key = str(entry.get("key") or "")
    config_path = list(entry.get("config_path") or [])
    group = str(entry.get("group") or "")
    if key == "run_lifecycle.max_runtime_minutes":
        return _STAGE_CROSS_STAGE
    if key.startswith("synonym_management."):
        return (
            _WORKFLOW_STAGE_CV_GENERATION
            if key == "synonym_management.auto_accept_ai_action_enabled"
            else _WORKFLOW_STAGE_ENRICH
        )
    if key.startswith("stage_runtime.") and len(config_path) >= 3:
        return str(config_path[1] or "").strip() or _STAGE_CROSS_STAGE
    if key.startswith("reuse.") and len(config_path) >= 3:
        reuse_stage = str(config_path[1] or "").strip()
        if reuse_stage == "synonym_triage":
            return _WORKFLOW_STAGE_ENRICH
        if reuse_stage:
            return reuse_stage
    if key.startswith("enrichment_"):
        return _WORKFLOW_STAGE_ENRICH
    if key == "rerank_sleep_secs":
        return _WORKFLOW_STAGE_RANKING
    if group == "global_job_filters":
        return _WORKFLOW_STAGE_ENRICH
    if group == "rule_filter":
        return _WORKFLOW_STAGE_RULE_FILTER
    if group == "ranking":
        return _WORKFLOW_STAGE_RANKING
    if group in {"cv_composition", "cv_validation", "cv_preset"}:
        return _WORKFLOW_STAGE_CV_GENERATION
    if key.startswith("cv_generation") or key.startswith("cv_"):
        return _WORKFLOW_STAGE_CV_GENERATION
    return _STAGE_CROSS_STAGE

def _default_workflow_stages(entry: dict[str, Any], stage_id: str) -> list[str]:
    explicit_stages = [
        _STAGE_CROSS_STAGE if str(item).strip() == _WORKFLOW_STAGE_CV_ANALYSIS else str(item).strip()
        for item in list(entry.get("workflow_stages") or [])
        if str(item).strip()
    ]
    if explicit_stages:
        if stage_id not in explicit_stages:
            explicit_stages.append(stage_id)
        return explicit_stages
    group = str(entry.get("group") or "")
    group_stages = list(_GROUP_TO_WORKFLOW_STAGES.get(group, ()))
    if not group_stages:
        return [stage_id]
    if stage_id not in group_stages:
        group_stages.append(stage_id)
    return group_stages

def _default_control_surface(entry: dict[str, Any]) -> str:
    explicit_surface = str(entry.get("control_surface") or "").strip()
    if explicit_surface:
        return explicit_surface
    group = str(entry.get("group") or "")
    if group == "agentic":
        return _CONTROL_SURFACE_AGENTIC_RUNTIME
    if group in {"retrieval", "global_job_filters", "rule_filter", "ranking", "cv_composition", "cv_validation", "cv_preset"}:
        return _CONTROL_SURFACE_STANDARD_PIPELINE
    return _CONTROL_SURFACE_SHARED

def _decision_domain_for_entry(entry: dict[str, Any]) -> str:
    group = str(entry.get("group") or "")
    if group in {"cv_composition", "cv_validation", "cv_preset"}:
        return "output_artifacts"
    if group == "agentic":
        return "synonym_review"
    if group in {"retrieval", "rule_filter", "ranking", "global_job_filters"}:
        return "extraction_rules"
    return "domain_taxonomy"

def _default_decision_area(entry: dict[str, Any]) -> str:
    key = str(entry.get("key") or "")
    group = str(entry.get("group") or "")
    if key in _METADATA_ONLY_KEYS:
        return _DECISION_AREA_DIAGNOSTICS
    if group == "agentic":
        if key.startswith("synonym_management.auto_") or key.endswith("_recommendation_enabled"):
            return _DECISION_AREA_AUTOMATION
        if key in {
            "synonym_management.propose_enabled",
            "synonym_management.apply_approved_enabled",
        }:
            return _DECISION_AREA_ENABLEMENT
    if key.startswith("evidence_retrieval.semantic_alignment."):
        if key.endswith("_weight"):
            return _DECISION_AREA_QUALITY_TARGETS
        if key.endswith("channel_pool_size"):
            return _DECISION_AREA_THROUGHPUT
        if key.endswith(".model") or key.endswith(".enabled"):
            return _DECISION_AREA_ENABLEMENT if key.endswith(".enabled") else _DECISION_AREA_DIAGNOSTICS
    if group == "retrieval":
        return _DECISION_AREA_THROUGHPUT
    if group == "ranking":
        return _DECISION_AREA_QUALITY_TARGETS
    if group in {"global_job_filters", "rule_filter", "run_lifecycle", "cv_validation"}:
        return _DECISION_AREA_SAFEGUARDS
    if group in {"cv_composition", "cv_preset"}:
        return _DECISION_AREA_BEHAVIOR
    if group == "timing":
        return _DECISION_AREA_THROUGHPUT
    return _DECISION_AREA_BEHAVIOR

def _build_settings_ia_metadata() -> dict[str, dict[str, Any]]:
    metadata: dict[str, dict[str, Any]] = {}
    for entry in SETTINGS_SCHEMA:
        key = str(entry["key"])
        group = str(entry.get("group") or "")
        risk = _risk_for_entry(entry)
        stage_id = _default_stage_id(entry)
        metadata[key] = {
            "domain": _default_ia_domain(entry),
            "decision_domain": _decision_domain_for_entry(entry),
            "stage": stage_id,
            "control_surface": _default_control_surface(entry),
            "decision_area": _default_decision_area(entry),
            # Keep per-key canonical stage and workflow participation explicitly separated.
            "workflow_stages": _default_workflow_stages(entry, stage_id),
            "risk": risk,
            "runtime_used": key not in _METADATA_ONLY_KEYS and key not in _HIDDEN_LEGACY_KEYS,
            "metadata_only": key in _METADATA_ONLY_KEYS,
            "override_policy": "hidden_until_enabled" if key in _EDITABLE_KEYS else "disabled",
            "can_override": key in _EDITABLE_KEYS,
            "is_dangerous": risk == "high" or group in _DANGER_ZONE_GROUPS,
            "advanced": _default_ia_domain(entry) == _IA_DOMAIN_ADVANCED,
            "complexity_view": COMPLEXITY_VIEW_ADVANCED if _default_ia_domain(entry) == _IA_DOMAIN_ADVANCED else COMPLEXITY_VIEW_BASIC,
            "unused": False,
            "recommended_delta": False,
            "decision_status": DECISION_STATUS_CONFIGURED,
            "reason_codes": [],
            "applies_when": _GROUP_TO_APPLIES_WHEN.get(
                group,
                "Used in advanced runtime flow according to this setting group.",
            ),
        }
    return metadata

SETTINGS_IA_METADATA_BY_KEY: dict[str, dict[str, Any]] = _build_settings_ia_metadata()

def _validate_settings_ia_metadata_coverage() -> None:
    schema_keys = {entry["key"] for entry in SETTINGS_SCHEMA}
    metadata_keys = set(SETTINGS_IA_METADATA_BY_KEY.keys())
    missing = schema_keys - metadata_keys
    extra = metadata_keys - schema_keys
    if missing:
        raise RuntimeError(f"SETTINGS_IA_METADATA_BY_KEY missing keys: {sorted(missing)!r}")
    if extra:
        raise RuntimeError(f"SETTINGS_IA_METADATA_BY_KEY has unknown keys: {sorted(extra)!r}")

def _validate_settings_surface_contract() -> None:
    overlap = (_EDITABLE_KEYS & _HIDDEN_DEPRECATED_KEYS) - _EDITABLE_HIDDEN_DEPRECATED_ALLOWLIST
    if overlap:
        raise RuntimeError(
            f"Editable hidden-deprecated overlap keys must be explicitly allowlisted: {sorted(overlap)!r}"
        )

_validate_settings_ia_metadata_coverage()
_validate_settings_surface_contract()

def settings_ia_metadata_by_key() -> dict[str, dict[str, Any]]:
    return {key: dict(value) for key, value in SETTINGS_IA_METADATA_BY_KEY.items()}

def settings_keys_for_intent_layer(layer: str) -> list[str]:
    return settings_keys_for_domain(layer)

def settings_keys_for_domain(domain: str) -> list[str]:
    return sorted(
        key
        for key, meta in SETTINGS_IA_METADATA_BY_KEY.items()
        if str(meta.get("domain")) == domain
    )


def settings_keys_for_decision_domain(domain: str) -> list[str]:
    return sorted(
        key
        for key, meta in SETTINGS_IA_METADATA_BY_KEY.items()
        if str(meta.get("decision_domain")) == domain
    )

def settings_keys_for_workflow_stage(stage: str) -> list[str]:
    return sorted(
        key
        for key, meta in SETTINGS_IA_METADATA_BY_KEY.items()
        if stage in list(meta.get("workflow_stages") or [])
    )

def settings_keys_for_stage(stage: str) -> list[str]:
    return sorted(
        key
        for key, meta in SETTINGS_IA_METADATA_BY_KEY.items()
        if str(meta.get("stage") or "") == stage
    )

def settings_keys_for_control_surface(control_surface: str) -> list[str]:
    return sorted(
        key
        for key, meta in SETTINGS_IA_METADATA_BY_KEY.items()
        if str(meta.get("control_surface") or "") == control_surface
    )

def settings_ia_contract_for_key(key: str) -> dict[str, Any]:
    if key not in SETTINGS_IA_METADATA_BY_KEY:
        raise KeyError(key)
    return dict(SETTINGS_IA_METADATA_BY_KEY[key])


def timing_canonical_runtime_throughput_keys() -> list[str]:
    return list(SETTINGS_SECTIONS["timing"])


def timing_compatibility_runtime_alias_keys() -> list[str]:
    return [
        key
        for key in SETTINGS_SECTIONS["timing"]
        if str(_ALL_SCHEMA_BY_KEY.get(key, {}).get("compatibility_alias_for") or "").strip()
    ]


def agentic_advanced_quality_target_keys() -> list[str]:
    return [
        key
        for key in AGENTIC_SETTINGS_SECTIONS["agentic-advanced"]
        if key in _AGENTIC_ADVANCED_QUALITY_TARGET_KEYS
    ]


def agentic_advanced_throughput_keys() -> list[str]:
    return [
        key
        for key in AGENTIC_SETTINGS_SECTIONS["agentic-advanced"]
        if key in _AGENTIC_ADVANCED_THROUGHPUT_KEYS
    ]


def agentic_advanced_diagnostic_keys() -> list[str]:
    return [
        key
        for key in AGENTIC_SETTINGS_SECTIONS["agentic-advanced"]
        if key in _AGENTIC_ADVANCED_DIAGNOSTIC_KEYS
    ]


def _is_nonnegative_float_entry(entry: dict[str, Any]) -> bool:
    return str(entry.get("float_range") or "").strip() == "nonnegative"


def build_settings_page_spec() -> dict[str, Any]:
    workflow_stage_titles = {
        "normalize": "Normalize",
        "enrich": "Enrich",
        "rule_filter": "Rule Filter",
        "shortlist": "Shortlist",
        "ranking": "Ranking",
        "cv_generation": "CV Generation",
    }
    stage_titles = {
        **workflow_stage_titles,
        "cross_stage": "Cross-Stage",
    }
    control_surface_titles = {
        "standard_pipeline": "Standard Pipeline",
        "agentic_runtime": "Agentic Runtime",
        "shared": "Shared",
    }
    decision_tabs = [
        {"id": DECISION_STATUS_NEEDS_REVIEW, "title": "Needs Review"},
        {"id": DECISION_STATUS_RECOMMENDED, "title": "Recommended"},
        {"id": DECISION_STATUS_CONFIGURED, "title": "Configured"},
        {"id": DECISION_STATUS_ADVANCED, "title": "Advanced"},
        {"id": "all", "title": "All"},
    ]
    decision_domain_filters = [
        {"id": "domain_taxonomy", "title": "Domain & Taxonomy"},
        {"id": "extraction_rules", "title": "Extraction Rules"},
        {"id": "synonym_review", "title": "Synonym Review"},
        {"id": "output_artifacts", "title": "Output & Artifacts"},
    ]
    sections = [
        {
            "id": "selection",
            "title": "Selection",
            "helper": "Shape how many jobs enter each expensive stage and which deterministic filters block them early.",
            "cards": [
                {
                    "id": "selection-funnel",
                    "title": "Retrieval Settings",
                    "helper": "Set the future-run candidate funnel before jobs move into ranking and later CV stages.",
                    "submit_kind": "section",
                    "submit_slug": "retrieval-core",
                    "keys": SETTINGS_SECTIONS["retrieval-core"],
                },
                {
                    "id": "selection-global-filters",
                    "title": "Global Job Filters",
                    "helper": "Reject jobs before enrichment so low-value candidates never reach later stages.",
                    "submit_kind": "section",
                    "submit_slug": "global-job-filters",
                    "keys": SETTINGS_SECTIONS["global-job-filters"],
                },
                {
                    "id": "selection-rule-filter",
                    "title": "Rule Filter Settings",
                    "helper": "Choose which post-enrichment checks reject jobs versus only record downstream marks.",
                    "submit_kind": "section",
                    "submit_slug": "rule-filter",
                    "keys": SETTINGS_SECTIONS["rule-filter"],
                },
            ],
        },
        {
            "id": "agentic",
            "title": "Agentic Processing",
            "helper": "Configure bounded agentic behavior for future runs using small, explicit decision areas.",
            "cards": [
                {
                    "id": "agentic-enablement",
                    "title": "Enablement",
                    "helper": "Turn on agentic pathways and core capabilities used by future runs.",
                    "submit_kind": "section",
                    "submit_slug": "agentic-enablement",
                    "save_label": "Save Enablement Settings",
                    "keys": AGENTIC_SETTINGS_SECTIONS["agentic-enablement"],
                },
                {
                    "id": "agentic-reuse",
                    "title": "Reuse",
                    "helper": "Control exact-match reuse per stage. Keep ON for speed, turn OFF to force fresh compute.",
                    "submit_kind": "section",
                    "submit_slug": "agentic-reuse",
                    "save_label": "Save Reuse Settings",
                    "keys": AGENTIC_SETTINGS_SECTIONS["agentic-reuse"],
                },
                {
                    "id": "agentic-automation",
                    "title": "Automation",
                    "helper": "Control recommendation, auto-apply, and auto-promote behavior.",
                    "submit_kind": "section",
                    "submit_slug": "agentic-automation",
                    "save_label": "Save Automation Settings",
                    "keys": AGENTIC_SETTINGS_SECTIONS["agentic-automation"],
                },
                {
                    "id": "agentic-quality-targets",
                    "title": "Quality Targets",
                    "helper": "Tune lexical and semantic weighting balance for alignment channels.",
                    "submit_kind": "section",
                    "submit_slug": "agentic-advanced",
                    "save_label": "Save Quality Target Settings",
                    "keys": agentic_advanced_quality_target_keys(),
                },
                {
                    "id": "agentic-throughput",
                    "title": "Throughput",
                    "helper": "Bound semantic channel candidate pool size for alignment processing.",
                    "submit_kind": "section",
                    "submit_slug": "agentic-advanced",
                    "save_label": "Save Throughput Settings",
                    "keys": agentic_advanced_throughput_keys(),
                },
                {
                    "id": "agentic-diagnostics",
                    "title": "Diagnostics",
                    "helper": "Metadata-only semantic runtime contract details.",
                    "submit_kind": "section",
                    "submit_slug": "agentic-advanced",
                    "save_label": "Save Diagnostics Settings",
                    "keys": agentic_advanced_diagnostic_keys(),
                    "is_advanced": True,
                },
                {
                    "id": "agentic-runtime-throughput",
                    "title": "Runtime Throughput",
                    "helper": "Shared provider request pacing and maximum simultaneous jobs.",
                    "submit_kind": "section",
                    "submit_slug": "timing",
                    "save_label": "Save Timing Settings",
                    "keys": timing_canonical_runtime_throughput_keys(),
                    "group_by_stage": True,
                },
            ],
        },
        {
            "id": "ranking",
            "title": "Ranking",
            "helper": "Tune the versioned baseline policy, stable defaults, and fit labels.",
            "cards": [
                {
                    "id": "ranking-weights",
                    "title": "Structured Factor Weights",
                    "helper": "Structured-fit diagnostic weights do not directly determine the final score. The active ranking policy separately applies a bounded adjustment for confirmed unmet required languages.",
                    "submit_kind": "group",
                    "submit_slug": "ranking-weights",
                    "read_only": True,
                    "keys": RANKING_GROUPS["ranking-weights"],
                },
                {
                    "id": "ranking-missing-defaults",
                    "title": "Missing-Value Defaults",
                    "helper": "Set absolute, cohort-independent fallbacks for missing baseline factor inputs.",
                    "submit_kind": "group",
                    "submit_slug": "ranking-missing-defaults",
                    "form_id": "form-ranking-missing-defaults",
                    "keys": RANKING_GROUPS["ranking-missing-defaults"],
                },
                {
                    "id": "ranking-fit-thresholds",
                    "title": "Fit Label Thresholds",
                    "helper": "Set deterministic Strong and Stretch boundaries over unrounded baseline_fit.",
                    "submit_kind": "group",
                    "submit_slug": "fit-label-thresholds",
                    "form_id": "form-fit-label-thresholds",
                    "keys": RANKING_GROUPS["fit-label-thresholds"],
                },
            ],
        },
        {
            "id": "cv-output",
            "title": "CV Output",
            "helper": "Choose the generation model, control section visibility, and bound output length.",
            "cards": [
                {
                    "id": "cv-template-model",
                    "title": "Template & Model",
                    "helper": "Fixed preset metadata plus the active generation model for future runs.",
                    "submit_kind": "group",
                    "submit_slug": "cv-preset",
                    "form_id": "form-cv-preset",
                    "save_label": "Save Preset Settings",
                    "keys": CV_GROUPS["cv-preset"],
                },
                {
                    "id": "cv-visibility",
                    "title": "Section Visibility",
                    "helper": "Decide which sections appear in generated CVs. Formatting-only legacy knobs remain hidden.",
                    "submit_kind": "group",
                    "submit_slug": "cv-composition",
                    "form_id": "form-cv-composition",
                    "save_label": "Save Composition Settings",
                    "keys": CV_GROUPS["cv-composition"],
                    "layout": "composition_matrix",
                },
                {
                    "id": "cv-validation",
                    "title": "Validation",
                    "helper": "Keep the warning-only page budget visible and easy to tune.",
                    "submit_kind": "group",
                    "submit_slug": "cv-validation",
                    "form_id": "form-cv-validation",
                    "save_label": "Save Validation Settings",
                    "keys": CV_GROUPS["cv-validation"],
                },
            ],
        },
        {
            "id": "run-safety",
            "title": "Run Safety",
            "helper": "Control server-owned protections that keep stuck runs from drifting indefinitely.",
            "cards": [
                {
                    "id": "run-safety-timeout",
                    "title": "Run Lifecycle Settings",
                    "helper": "Safety guard for queued, running, and Stage by Stage manual-wait runs. Higher values reduce false timeouts but allow longer zombie-run windows.",
                    "submit_kind": "section",
                    "submit_slug": "run-lifecycle",
                    "keys": SETTINGS_SECTIONS["run-lifecycle"],
                },
            ],
        },
    ]
    return {
        "sections": sections,
        "decision_tabs": decision_tabs,
        "decision_domain_filters": [
            {
                **item,
                "keys": settings_keys_for_decision_domain(str(item["id"])),
            }
            for item in decision_domain_filters
        ],
        "workflow_stage_filters": [
            {
                "id": stage_id,
                "title": title,
                "keys": settings_keys_for_workflow_stage(stage_id),
            }
            for stage_id, title in workflow_stage_titles.items()
        ],
        "stage_scopes": [
            {
                "id": stage_id,
                "title": title,
                "keys": settings_keys_for_stage(stage_id),
            }
            for stage_id, title in stage_titles.items()
        ],
        "control_surface_filters": [
            {
                "id": surface_id,
                "title": title,
                "keys": settings_keys_for_control_surface(surface_id),
            }
            for surface_id, title in control_surface_titles.items()
        ],
    }

def decision_status_sort_key(status: str) -> int:
    return _DECISION_STATUS_PRIORITY.get(str(status), _DECISION_STATUS_PRIORITY[DECISION_STATUS_ALL])

def reason_code_is_blocking(reason_code: str) -> bool:
    return str(reason_code) in _BLOCKING_REASON_CODES

def derive_settings_decision_state(
    *,
    is_advanced: bool,
    is_unused: bool,
    is_changed_from_default: bool,
    has_recommended_delta: bool,
    has_conflict: bool = False,
    has_missing_required: bool = False,
    has_low_confidence: bool = False,
    has_quality_risk: bool = False,
) -> dict[str, Any]:
    reason_codes: list[str] = []
    if has_missing_required:
        reason_codes.append(REASON_CODE_MISSING_REQUIRED)
    if has_conflict:
        reason_codes.append(REASON_CODE_CONFLICT)
    if has_low_confidence:
        reason_codes.append(REASON_CODE_LOW_CONFIDENCE)
    if has_quality_risk:
        reason_codes.append(REASON_CODE_QUALITY_RISK)
    if is_changed_from_default:
        reason_codes.append(REASON_CODE_CHANGED_FROM_DEFAULT)
    if has_recommended_delta:
        reason_codes.append(REASON_CODE_RECOMMENDED_DELTA)
    if is_advanced:
        reason_codes.append(REASON_CODE_ADVANCED_ONLY)
    if is_unused:
        reason_codes.append(REASON_CODE_UNUSED)

    if any(code in _BLOCKING_REASON_CODES for code in reason_codes):
        status = DECISION_STATUS_NEEDS_REVIEW
    elif has_recommended_delta:
        status = DECISION_STATUS_RECOMMENDED
    elif is_advanced:
        status = DECISION_STATUS_ADVANCED
    else:
        status = DECISION_STATUS_CONFIGURED

    return {
        "decision_status": status,
        "reason_codes": reason_codes,
        "advanced": bool(is_advanced),
        "unused": bool(is_unused),
        "recommended_delta": bool(has_recommended_delta),
        "is_blocking": status == DECISION_STATUS_NEEDS_REVIEW,
    }

def danger_zone_settings_keys() -> list[str]:
    return sorted(
        key
        for key, meta in SETTINGS_IA_METADATA_BY_KEY.items()
        if bool(meta.get("is_dangerous"))
    )

def metadata_only_settings_keys() -> set[str]:
    return set(_METADATA_ONLY_KEYS)


def editable_settings_keys() -> set[str]:
    return set(_EDITABLE_KEYS)


def editable_agentic_settings_keys() -> set[str]:
    return set(_EDITABLE_AGENTIC_KEYS)


def metadata_only_agentic_settings_keys() -> set[str]:
    return set(_METADATA_ONLY_AGENTIC_KEYS)


def excluded_agentic_settings_keys() -> set[str]:
    return set(_EXCLUDED_AGENTIC_KEYS)


def hidden_deprecated_settings_keys() -> set[str]:
    return set(_HIDDEN_DEPRECATED_KEYS)


def settings_native_input_attrs(key: str) -> dict[str, str]:
    entry = _ALL_SCHEMA_BY_KEY[key]
    entry_type = str(entry.get("type") or "")
    if entry_type == "int":
        attrs = {
            name: str(entry[name])
            for name in ("min", "max", "step")
            if name in entry
        }
        attrs.setdefault("min", "1")
        attrs.setdefault("step", "1")
        return attrs
    if entry_type != "float":
        return {}
    if any(name in entry for name in ("min", "max", "step")):
        attrs = {
            name: str(entry[name])
            for name in ("min", "max", "step")
            if name in entry
        }
        attrs.setdefault("step", "any")
        return attrs
    if _is_nonnegative_float_entry(entry):
        return {"min": "0", "step": "any"}
    return {"min": "0", "max": "1", "step": "any"}


# ── coercion ──────────────────────────────────────────────────────────────────

def coerce_value(key: str, raw: Any) -> int | float | str | bool | list[str]:
    """Cast raw value (string or numeric) to the type declared in the schema."""
    entry = _ALL_SCHEMA_BY_KEY[key]  # raises KeyError for unknown keys
    if entry["type"] == "int":
        if isinstance(raw, bool) or isinstance(raw, float) and not raw.is_integer():
            raise ValueError(f"{key} must be a positive integer")
        try:
            return int(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{key} must be a positive integer") from exc
    elif entry["type"] == "float":
        return float(raw)
    elif entry["type"] == "str":
        return str(raw).strip()
    elif entry["type"] == "bool":
        if isinstance(raw, bool):
            return raw
        s = str(raw).strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off", ""):
            return False
        raise ValueError(f"{key} must be a boolean value, got {raw!r}")
    elif entry["type"] == "list[str]":
        if isinstance(raw, list):
            return [str(v).strip() for v in raw]
        return [str(raw).strip()]
    raise TypeError(f"Unsupported type {entry['type']!r} for key {key!r}")


# ── validation ────────────────────────────────────────────────────────────────

def validate_settings(settings: dict[str, Any]) -> None:
    """Validate a (possibly partial) settings dict.

    Raises ValidationError with a descriptive message on any violation.
    settings values must already be coerced to their declared Python types.
    """
    normalized = _normalize_settings_aliases(settings)
    for key, value in normalized.items():
        if key not in _ALL_SCHEMA_BY_KEY:
            raise ValidationError(f"Unknown setting key: '{key}'")
        entry = _ALL_SCHEMA_BY_KEY[key]

        if entry["type"] == "int":
            if not isinstance(value, int) or value < 1:
                raise ValidationError(f"{key} must be an integer >= 1, got {value!r}")
            minimum = entry.get("min")
            maximum = entry.get("max")
            if (minimum is not None and value < int(minimum)) or (
                maximum is not None and value > int(maximum)
            ):
                raise ValidationError(f"{key} must be in range [{minimum}, {maximum}], got {value!r}")
        elif entry["type"] == "float":
            fval = float(value)
            if not math.isfinite(fval):
                raise ValidationError(f"{key} must be finite, got {fval}")
            minimum = entry.get("min")
            maximum = entry.get("max")
            if minimum is not None or maximum is not None:
                if minimum is not None and fval < float(minimum):
                    raise ValidationError(
                        f"{key} must be in range [{minimum}, {maximum}], got {fval}"
                    )
                if maximum is not None and fval > float(maximum):
                    raise ValidationError(
                        f"{key} must be in range [{minimum}, {maximum}], got {fval}"
                    )
                step = entry.get("step")
                if step is not None and minimum is not None:
                    offset = (fval - float(minimum)) / float(step)
                    if not math.isclose(offset, round(offset), abs_tol=1.0e-9):
                        raise ValidationError(
                            f"{key} must use step {step} from {minimum}, got {fval}"
                        )
            elif _is_nonnegative_float_entry(entry):
                if fval < 0.0:
                    raise ValidationError(f"{key} must be >= 0.0, got {fval}")
            else:
                if not (0.0 <= fval <= 1.0):
                    raise ValidationError(
                        f"{key} must be in range [0.0, 1.0], got {fval}"
                    )
        elif entry["type"] == "str":
            if not value or not value.strip():
                raise ValidationError(f"{key} must not be empty or whitespace-only")
            options = entry.get("options")
            if options is not None and value not in options:
                raise ValidationError(
                    f"{key} must be one of {', '.join(options)}, got {value!r}"
                )
        elif entry["type"] == "bool":
            if not isinstance(value, bool):
                raise ValidationError(f"{key} must be a boolean, got {value!r}")
        elif entry["type"] == "list[str]":
            if not isinstance(value, list):
                raise ValidationError(f"{key} must be a list of strings, got {type(value).__name__}")
            if len(value) == 0:
                raise ValidationError(f"{key} must not be empty")
            for item in value:
                if not isinstance(item, str) or not item.strip():
                    raise ValidationError(f"{key} contains a blank entry: {value!r}")
            seen: list[str] = []
            for item in value:
                if item in seen:
                    raise ValidationError(
                        f"{key} contains duplicate entries (order preserved, duplicates rejected): {value!r}"
                    )
                seen.append(item)
            options = entry.get("options")
            if options is not None:
                unknown = [item for item in value if item not in options]
                if unknown:
                    raise ValidationError(
                        f"{key} must be one of {', '.join(options)}, got invalid entries: {unknown!r}"
                    )

    # ── relational constraints ────────────────────────────────────────────────
    for lhs_key, rhs_key, strict, message_template in _RELATIONAL_ORDER_CONSTRAINTS:
        lhs = normalized.get(lhs_key)
        rhs = normalized.get(rhs_key)
        if not isinstance(lhs, (int, float)) or not isinstance(rhs, (int, float)):
            continue
        invalid = rhs >= lhs if strict else rhs > lhs
        if invalid:
            raise ValidationError(message_template.format(lhs=lhs, rhs=rhs))

    # Weight-family sum-to-1 checks only run when each full family is present.
    for keys, label in _WEIGHT_SUM_CONSTRAINTS:
        if keys <= set(normalized.keys()):
            total = sum(float(normalized[key]) for key in keys)
            if abs(total - 1.0) > 0.01:
                raise ValidationError(
                    f"{label} must sum to 1.0 (± 0.01), got {total:.4f}"
                )

    embedding_keys = (
        "evidence_retrieval.semantic_alignment.embedding_backend",
        "evidence_retrieval.semantic_alignment.model",
        "evidence_retrieval.semantic_alignment.embedding_dimension",
    )
    if set(embedding_keys) <= set(normalized):
        combination = tuple(normalized[key] for key in embedding_keys)
        if combination not in SUPPORTED_SEMANTIC_EMBEDDING_CONFIGURATIONS:
            raise ValidationError(
                "Unsupported embedding mode/backend/model/dimension combination: "
                f"backend={combination[0]!r}, model={combination[1]!r}, dimension={combination[2]!r}. "
                "Supported combinations are google_gemini/gemini-embedding-001/768, "
                "and sentence_transformers/sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2/384."
            )


def merge_and_validate_settings(
    changes: dict[str, Any],
    *,
    current_settings: dict[str, Any] | None = None,
    baseline_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge changes with effective defaults and validate the complete state."""
    effective = {
        str(entry["key"]): _copy_default_value(entry["default"])
        for entry in settings_schema_with_runtime_defaults(baseline_config)
    }
    for index, source in enumerate((current_settings or {}, changes)):
        normalized_source = _normalize_settings_aliases(source)
        for key, raw_value in normalized_source.items():
            if index == 0 and key in RETIRED_SETTINGS_KEYS:
                continue
            if key not in _ALL_SCHEMA_BY_KEY:
                raise ValidationError(f"Unknown setting key: '{key}'")
            try:
                effective[key] = coerce_value(key, raw_value)
            except (TypeError, ValueError) as exc:
                if index == 0 and key in {
                    "evidence_retrieval.semantic_alignment.embedding_backend",
                    "evidence_retrieval.semantic_alignment.model",
                    "evidence_retrieval.semantic_alignment.embedding_dimension",
                }:
                    entry = _ALL_SCHEMA_BY_KEY[key]
                    if entry["type"] == "str" and isinstance(raw_value, str):
                        effective[key] = raw_value
                        continue
                    if entry["type"] == "int" and isinstance(raw_value, int) and not isinstance(raw_value, bool):
                        effective[key] = raw_value
                        continue
                raise ValidationError(str(exc)) from exc

    changed_keys = {canonical_settings_key(key) for key in changes}
    if changed_keys & _AGENTIC_ADVANCED_QUALITY_TARGET_KEYS and not effective[
        "evidence_retrieval.semantic_alignment.enabled"
    ]:
        raise ValidationError("Turn on Semantic Alignment before changing semantic match weights.")

    embedding_keys = {
        "evidence_retrieval.semantic_alignment.embedding_backend",
        "evidence_retrieval.semantic_alignment.model",
        "evidence_retrieval.semantic_alignment.embedding_dimension",
    }
    if changed_keys & embedding_keys:
        validate_settings(effective)
    else:
        # Preserve inherited unsupported settings so unrelated settings remain writable;
        # the settings resource reports the incompatibility and embedding runtime degrades lexically.
        validate_settings({key: value for key, value in effective.items() if key not in embedding_keys})

    if str(effective.get("cv_preset") or "mycvs").strip().lower() == "mycvs":
        supported_sections = ("summary", "education", "experience", "projects", "certifications", "skills", "languages")
        if not any(effective[f"cv_{section}_enabled"] for section in supported_sections):
            raise ValidationError("Select at least one section supported by the myCVs template.")
    elif not effective["cv_education_enabled"] and not effective["cv_experience_enabled"]:
        raise ValidationError("Select Education or Experience. Every CV must include at least one.")

    return effective


def derive_settings_warnings(settings: dict[str, Any]) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    for stage in ("enrich", "ranking", "cv_generation"):
        prefix = f"stage_runtime.{stage}"
        concurrency = int(settings.get(f"{prefix}.concurrency", 1))
        if concurrency > 16:
            warnings.append({
                "code": "runtime-high-concurrency",
                "stage": stage,
                "keys": [f"{prefix}.concurrency"],
                "message": "Concurrency above 16 may overload external services.",
            })
    return warnings


def settings_disabled_reasons(settings: dict[str, Any]) -> dict[str, str]:
    enabled = settings.get("evidence_retrieval.semantic_alignment.enabled")
    if enabled is None:
        enabled = settings.get("cv_analysis.semantic_alignment.enabled")
    if bool(enabled):
        return {}
    return {
        "cv-skills": "Turn on Semantic Alignment to configure Skills Match.",
        "cv-role": "Turn on Semantic Alignment to configure Role Match.",
        "cv-responsibilities": "Turn on Semantic Alignment to configure Responsibilities Match.",
        "cv-domain": "Turn on Semantic Alignment to configure Domain Match.",
    }


def pipeline_settings_projection(
    baseline_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return Pipeline page layout backed only by schema keys and projections."""
    schema_by_key = {
        str(entry["key"]): entry
        for entry in settings_schema_with_runtime_defaults(baseline_config)
    }

    def row(
        key: str,
        *,
        kind: str = "direct",
        row_id: str | None = None,
        label: str | None = None,
        description: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        entry = schema_by_key[key]
        return {
            "id": row_id or key,
            "kind": kind,
            "key": key,
            "label": label or str(entry["label"]),
            "description": description or str(entry["description"]),
            "type": entry["type"],
            "default": _copy_default_value(entry["default"]),
            "input_attrs": settings_native_input_attrs(key),
            "options": _copy_default_value(entry.get("options")),
            **extra,
        }

    def membership(member: str, label: str, description: str) -> dict[str, Any]:
        entry = schema_by_key["rule_filter.selected_filters"]
        return {
            "id": f"screening-{member}",
            "kind": "membership",
            "key": "rule_filter.selected_filters",
            "member": member,
            "label": label,
            "description": description,
            "type": "bool",
            "default": member in entry["default"],
        }

    def managed(
        row_id: str,
        label: str,
        description: str,
        keys: list[str],
        **extra: Any,
    ) -> dict[str, Any]:
        details_groups = [
            {
                **group,
                "fields": [row(key) for key in group["keys"]],
            }
            for group in extra.pop("details_groups", [])
        ]
        return {
            "id": row_id,
            "kind": "manage",
            "label": label,
            "description": description,
            "keys": list(keys),
            "fields": [row(key) for key in keys],
            "details_groups": details_groups,
            **extra,
        }

    pages = [
        {
            "id": "overview",
            "title": "Overview",
            "description": "Set the most important pipeline volumes and output limits.",
            "sections": [
                {"title": "Candidate Scope", "rows": [
                    row("pipeline.vector_search_top_n"),
                    row("pipeline.ai_score_top_n"),
                    row("pipeline.final_top_n"),
                    row("pipeline.evidence_top_k"),
                ]},
                {"title": "Pre-enrichment Filter", "rows": [
                    row("global_job_filters.applications_count_max"),
                    row("global_job_filters.max_age_days"),
                ]},
            ],
        },
        {
            "id": "enrichment",
            "title": "Enrichment",
            "description": "Control how listing information is prepared before screening.",
            "sections": [{"title": "Pre-enrichment Filter", "rows": [
                row("global_job_filters.applications_count_max", kind="mirror", owner_page="overview"),
                row("global_job_filters.max_age_days", kind="mirror", owner_page="overview"),
            ]}],
        },
        {
            "id": "screening",
            "title": "Screening",
            "description": "Choose which listings qualify before ranking.",
            "sections": [
                {"title": "Fit Context", "rows": [membership(
                    "missing_fit_context",
                    "Require Fit Context",
                    "Continue only when the listing has enough role context for a reliable fit decision.",
                )]},
                {"title": "Preferences", "rows": [
                    membership("location_type_excluded", "Location & Work Mode", "Apply selected location and remote-work exclusions."),
                    membership("seniority_mismatch", "Seniority Preference", "Exclude roles clearly outside the target seniority."),
                    membership("contract_type_excluded", "Contract Preference", "Exclude contract types outside declared preferences."),
                    membership("experience_level_excluded", "Experience Preference", "Exclude roles clearly outside the target experience level."),
                ]},
            ],
        },
        {
            "id": "shortlisting",
            "title": "Evidence & Shortlisting",
            "description": "Control shortlisting pool size and shared evidence retrieval used by requirement-aware Shortlisting and CV Generation.",
            "sections": [
                {"title": "Candidate Scope", "rows": [
                    row("pipeline.vector_search_top_n", kind="mirror", owner_page="overview"),
                ]},
                {
                    "title": "Evidence Scope",
                    "description": "Shared evidence-matching rules applied during Shortlisting assessment and CV Generation evidence selection.",
                    "rows": [
                        row("evidence_retrieval.experience_evidence_mode", label="Match strictness"),
                    ],
                },
                {
                    "title": "Semantic Alignment",
                    "description": "Shared semantic matching and candidate-pool bounds for Shortlisting and CV Generation.",
                    "rows": [
                        row("evidence_retrieval.semantic_alignment.enabled", label="Semantic Alignment"),
                        row("evidence_retrieval.semantic_alignment.embedding_backend", label="Embedding Mode / Backend"),
                        row("evidence_retrieval.semantic_alignment.model", kind="direct", label="Embedding Model"),
                        row("evidence_retrieval.semantic_alignment.embedding_dimension", label="Embedding Dimension"),
                        row("evidence_retrieval.semantic_alignment.channel_pool_size", label="Semantic Channel Pool Size"),
                    ],
                },
                {
                    "title": "Match Methods",
                    "description": "Balance exact wording against semantic similarity for Shortlisting and CV Generation.",
                    "rows": [
                        managed("cv-skills", "Skills Match", "Balance exact skill wording against semantic similarity.", sorted(_REQUIRED_SKILL_ALIGNMENT_WEIGHT_KEYS)),
                        managed("cv-role", "Role Match", "Balance exact role wording against semantic similarity.", sorted(_ROLE_ALIGNMENT_WEIGHT_KEYS)),
                        managed("cv-responsibilities", "Responsibilities Match", "Balance exact responsibility wording against semantic similarity.", sorted(_RESPONSIBILITY_ALIGNMENT_WEIGHT_KEYS)),
                        managed("cv-domain", "Domain Match", "Balance exact domain wording against semantic similarity.", sorted(_DOMAIN_ALIGNMENT_WEIGHT_KEYS)),
                    ],
                },
            ],
        },
        {
            "id": "ranking",
            "title": "Ranking",
            "description": "Control how shortlisted listings receive their final fit score.",
            "sections": [
                {"title": "Candidate Scope", "rows": [
                    row("pipeline.ai_score_top_n", kind="mirror", owner_page="overview"),
                    row("pipeline.final_top_n", kind="mirror", owner_page="overview"),
                ]},
                {"title": "Request Budget", "rows": [
                    row("pipeline.ranking_request_max_chars"),
                ]},
                {
                    "title": "Factor Weights",
                    "badge": "Read-only · Diagnostic / Reserved",
                    "description": "Structured-fit diagnostic weights do not directly determine the final score. The active ranking policy separately applies a bounded adjustment for confirmed unmet required languages.",
                    "rows": [row(key, kind="readonly") for key in RANKING_GROUPS["ranking-weights"]],
                },
                {"title": "Fit Labels", "rows": [
                    row("ranking_policy.fit_label_thresholds.strong"),
                    row("ranking_policy.fit_label_thresholds.stretch"),
                ]},
            ],
        },
        {
            "id": "cv-generation",
            "title": "CV Generation",
            "description": "Choose content and output limits for generated CVs.",
            "sections": [
                {"title": "Composition", "rows": [
                    managed("included-sections", "Included Sections", "Enabled myCVs record sections show at least one entry if available, or at least two when two or more are available.", CV_GROUPS["cv-composition"]),
                    row("cv.workflow.max_rounds"),
                ]},
                {"title": "Evidence Scope", "description": "Final evidence items retained per ranked job. Shared matching and strictness settings live in Evidence & Shortlisting.", "rows": [
                    row("pipeline.evidence_top_k", kind="mirror", owner_page="overview"),
                ]},
            ],
        },
        {
            "id": "runtime-limits",
            "title": "Runtime & Limits",
            "description": "Set shared provider request pacing and maximum simultaneous jobs.",
            "sections": [{"title": "Runtime", "rows": [
                row("llm_runtime.request_start_interval_secs"),
                managed("runtime-enrichment", "Enrichment", "Set the maximum simultaneous Enrichment jobs.", ["stage_runtime.enrich.concurrency"]),
                managed("runtime-ranking", "Ranking", "Set the maximum simultaneous Ranking jobs.", ["stage_runtime.ranking.concurrency"]),
                managed("runtime-cv-generation", "CV Generation", "Set the maximum simultaneous CV Generation jobs.", ["stage_runtime.cv_generation.concurrency"]),
            ]}],
        },
        {
            "id": "automation-reuse",
            "title": "Automation & Reuse",
            "description": "Control approved synonym actions and reuse of previous results.",
            "sections": [
                {"title": "Reuse Results", "rows": [
                    row("reuse.enrich.enabled"), row("reuse.ranking.enabled"),
                    row("reuse.cv_generation.enabled"),
                    row("reuse.synonym_triage.enabled"),
                ]},
                {"title": "Synonym Proposal & Review", "rows": [
                    row("synonym_management.propose_enabled", label="Generate Synonym Proposals"),
                ]},
                {"title": "Approved Synonym Use", "rows": [
                    row("synonym_management.apply_approved_enabled", label="Apply Approved Synonyms"),
                    row("synonym_management.auto_accept_suggestions_enabled", label="Auto-accept Suggestions"),
                ]},
            ],
        },
    ]
    return {"pages": pages}

# ── config application ────────────────────────────────────────────────────────

def apply_settings_to_config(config: dict[str, Any], settings: dict[str, Any]) -> None:
    """Write settings values into a config dict in-place.

    Uses config_path from the schema registry to navigate nested dicts.
    settings values must already be coerced to their declared Python types.
    """
    normalized = _normalize_settings_aliases(settings)
    for key, value in normalized.items():
        entry = _ALL_SCHEMA_BY_KEY[key]
        for path in (entry["config_path"], entry.get("legacy_config_path")):
            if not path:
                continue
            target = config
            for part in path[:-1]:
                target = target.setdefault(part, {})
            target[path[-1]] = value


_LEGACY_THROUGHPUT_ALIAS_TO_CANONICAL: dict[str, str] = {}
_LEGACY_RETRIEVAL_ALIAS_TO_CANONICAL: dict[str, str] = {
    "cv_analysis.experience_evidence_mode": "evidence_retrieval.experience_evidence_mode",
    "cv_analysis.semantic_alignment.enabled": "evidence_retrieval.semantic_alignment.enabled",
    "cv_analysis.semantic_alignment.model": "evidence_retrieval.semantic_alignment.model",
    "cv_analysis.semantic_alignment.required_skill_lexical_weight": "evidence_retrieval.semantic_alignment.required_skill_lexical_weight",
    "cv_analysis.semantic_alignment.required_skill_semantic_weight": "evidence_retrieval.semantic_alignment.required_skill_semantic_weight",
    "cv_analysis.semantic_alignment.role_lexical_weight": "evidence_retrieval.semantic_alignment.role_lexical_weight",
    "cv_analysis.semantic_alignment.role_semantic_weight": "evidence_retrieval.semantic_alignment.role_semantic_weight",
    "cv_analysis.semantic_alignment.responsibility_lexical_weight": "evidence_retrieval.semantic_alignment.responsibility_lexical_weight",
    "cv_analysis.semantic_alignment.responsibility_semantic_weight": "evidence_retrieval.semantic_alignment.responsibility_semantic_weight",
    "cv_analysis.semantic_alignment.domain_lexical_weight": "evidence_retrieval.semantic_alignment.domain_lexical_weight",
    "cv_analysis.semantic_alignment.domain_semantic_weight": "evidence_retrieval.semantic_alignment.domain_semantic_weight",
    "cv_analysis.semantic_alignment.channel_pool_size": "evidence_retrieval.semantic_alignment.channel_pool_size",
}
_LEGACY_ALIAS_TO_CANONICAL: dict[str, str] = {
    **_LEGACY_THROUGHPUT_ALIAS_TO_CANONICAL,
    **_LEGACY_RETRIEVAL_ALIAS_TO_CANONICAL,
}
_CANONICAL_TO_LEGACY_ALIASES: dict[str, tuple[str, ...]] = {}
for _legacy_key, _canonical_key in _LEGACY_ALIAS_TO_CANONICAL.items():
    _CANONICAL_TO_LEGACY_ALIASES.setdefault(_canonical_key, ())
    _CANONICAL_TO_LEGACY_ALIASES[_canonical_key] = (
        *_CANONICAL_TO_LEGACY_ALIASES[_canonical_key],
        _legacy_key,
    )


def legacy_aliases_for_canonical_key(key: str) -> tuple[str, ...]:
    canonical = canonical_settings_key(key)
    return _CANONICAL_TO_LEGACY_ALIASES.get(canonical, ())


def canonical_settings_key(key: str) -> str:
    raw_key = str(key or "").strip()
    return _LEGACY_ALIAS_TO_CANONICAL.get(raw_key, raw_key)


def _normalize_settings_aliases(settings: dict[str, Any]) -> dict[str, Any]:
    """Apply canonical-over-legacy precedence within one settings source layer."""
    normalized: dict[str, Any] = {}
    for raw_key, raw_value in settings.items():
        key = canonical_settings_key(raw_key)
        if key == raw_key or key not in normalized:
            normalized[key] = raw_value
    return normalized



