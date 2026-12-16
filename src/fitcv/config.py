"""@meta
name: config
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.location-language-eligibility
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.config.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

import hashlib
import logging
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml
from fitcv import config_compat, config_loader, config_validators
from fitcv.fit_factors import fingerprint_eligibility_policy, validate_eligibility_policy
from fitcv.ranking_contract import build_ranking_contract_context, validate_ranking_policy
from fitcv.cv_presets import SUPPORTED_PRESETS, get_section_order
from fitcv.prompts import get_prompt_definition
from fitcv.semantic_snapshot import compile_semantic_policy
from fitcv_cp.retry_policy import (
    RETRY_POLICY_BOUNDS,
    RETRY_POLICY_DEFAULTS,
    normalize_retry_policy,
)

logger = logging.getLogger(__name__)

_OBSOLETE_ENV_KEYS = [
    "bigquery_dataset",
    "gemini_model",
    "service_account_key",
    "vertex_location",
    "decision_learning_policy",
    "analytics",
    "analytics_metrics",
    "published_artifact",
]

# Optional — only needed when using the Apify API source
_APIFY_KEYS = ["apify_dataset_id", "apify_token"]

# Policy YAML files merged into the base config (relative to config/).
# The new subfolder layout is canonical; flat legacy filenames are temporary
# fallbacks for migration compatibility.
_POLICY_FILE_CANDIDATES = [
    ("skill_synonyms", ("taxonomy/skill_synonyms.yaml", "skill_synonyms.yaml")),
    (
        "domain_synonyms",
        ("taxonomy/domain_synonyms.yaml", "domain_synonyms.yaml"),
    ),
    (
        "role_family_synonyms",
        ("taxonomy/role_family_synonyms.yaml", "role_family_synonyms.yaml"),
    ),
    ("taxonomy", ("taxonomy/taxonomy.yaml", "taxonomy.yaml")),
    ("pipeline", ("runtime/pipeline.yaml", "pipeline.yaml")),
    ("ranking", ("policy/ranking.yaml", "ranking.yaml")),
    ("eligibility", ("policy/eligibility.yaml",)),
    ("evidence_retrieval", ("policy/evidence_retrieval.yaml", "evidence_retrieval.yaml")),
    ("cv_analysis", ("policy/cv_analysis.yaml", "cv_analysis.yaml")),
    ("prompts", ("runtime/prompts.yaml", "prompts.yaml")),
    ("cv", ("policy/cv.yaml", "cv.yaml")),
]

_DEFAULT_ENV_CANDIDATES = (".env.yaml",)
_DEFAULT_CONTROL_PLANE_CONFIG_PATH = Path("config/runtime/control_plane.yaml")
_RETIRED_CONFIG_SURFACES = (
    "live_smoke.yaml",
    "analytics_metrics.yaml",
)
_DEFAULT_ENRICH_PROMPT_ID = "enrich.extraction.v1"
_DEFAULT_RANKING_AI_SCORE_PROMPT_ID = "ranking.ai_score.v2"
_DEFAULT_CV_GENERATION_STRUCTURED_WRITE_PROMPT_ID = "cv_generation.structured_write.v1"
_DEFAULT_CANDIDATE_PROFILE_BASE_MAPPING_PROMPT_ID = "candidate_profile.base_mapping.v1"
_DEFAULT_CANDIDATE_PROFILE_DERIVED_CLAIMS_PROMPT_ID = "candidate_profile.derived_claims.v1"
_DEFAULT_CV_REQUIRED_MATCH_POLICY = {
    "required_match": {
        "min_ratio_by_fit": {
            "strong": 0.8,
            "stretch": 0.5,
        },
        "max_missing_by_fit": {
            "strong": 0,
            "stretch": 1,
        },
    },
    "force_review_when_any_required_missing_for_fits": ["stretch"],
}
SUPPORTED_PROVIDER_IDS = frozenset({"openai", "openai_compatible", "9router"})
SUPPORTED_RETRIEVAL_STRATEGIES = frozenset({
    "vector_cosine_v1",
    "lexical_v1",
    "hybrid_rrf_v1",
})
SUPPORTED_SHORTLIST_STRATEGIES = frozenset({
    "legacy_retrieval_v1",
    "core_pareto_evidence_v1",
})
SUPPORTED_SHORTLIST_POLICIES = frozenset({
    "legacy_production_v1",
    "requirement_aware_v1",
    "shadow",
})
MIXED_FALLBACK_RETRIEVAL_STRATEGY = "vector_cosine_v1_with_lexical_fallback"
CHECKPOINT_RETRIEVAL_STRATEGIES = SUPPORTED_RETRIEVAL_STRATEGIES | {
    MIXED_FALLBACK_RETRIEVAL_STRATEGY,
}
DEFAULT_RETRIEVAL_STRATEGY = "hybrid_rrf_v1"
DEFAULT_SHORTLIST_STRATEGY = "legacy_retrieval_v1"
DEFAULT_SHORTLIST_POLICY = "legacy_production_v1"
DEFAULT_RANKING_REQUEST_MAX_CHARS = 25_000
SUPPORTED_CV_RENDERER_STRATEGIES = frozenset({"europass", "mycvs_v1"})
DEFAULT_CV_RENDERER_STRATEGY = "europass"
MYCVS_V1_HEADINGS = ("Summary", "Education", "Experience", "Projects", "Certificates", "Skills")
MYCVS_V1_COMPOSED_HEADINGS = (*MYCVS_V1_HEADINGS, "Languages")
MYCVS_V1_METADATA_LINE_RE = re.compile(
    r"^<!-- mycvs_v1: schema=mycvs_v1; content_sha256=([0-9a-f]{64}); handoff=([^;\r\n]+) -->$"
)
MYCVS_V1_AUDIT_LINE_RE = re.compile(r"^<!-- mycvs_v1_audit: (.+) -->$")


def resolve_retrieval_strategy(config: dict[str, Any] | None) -> str:
    """Return the validated retrieval strategy owned by pipeline config."""
    pipeline_cfg = (config or {}).get("pipeline") or {}
    strategy = str(pipeline_cfg.get("retrieval_strategy") or DEFAULT_RETRIEVAL_STRATEGY).strip()
    if strategy not in SUPPORTED_RETRIEVAL_STRATEGIES:
        raise ValueError(
            "pipeline.retrieval_strategy must be one of "
            f"{sorted(SUPPORTED_RETRIEVAL_STRATEGIES)}, got: {strategy!r}"
        )
    return strategy


def resolve_shortlist_strategy(config: dict[str, Any] | None) -> str:
    """Return the admission selector, independent from retrieval strategy."""
    pipeline_cfg = (config or {}).get("pipeline") or {}
    strategy = str(pipeline_cfg.get("shortlist_strategy") or DEFAULT_SHORTLIST_STRATEGY).strip()
    if strategy not in SUPPORTED_SHORTLIST_STRATEGIES:
        raise ValueError(
            "pipeline.shortlist_strategy must be one of "
            f"{sorted(SUPPORTED_SHORTLIST_STRATEGIES)}, got: {strategy!r}"
        )
    return strategy


def resolve_shortlist_policy(config: dict[str, Any] | None, *, strategy: str | None = None) -> str:
    pipeline_cfg = (config or {}).get("pipeline") or {}
    default = "requirement_aware_v1" if (strategy or resolve_shortlist_strategy(config)) == "core_pareto_evidence_v1" else DEFAULT_SHORTLIST_POLICY
    policy = str(pipeline_cfg.get("shortlist_policy") or default).strip()
    if policy not in SUPPORTED_SHORTLIST_POLICIES:
        raise ValueError(
            "pipeline.shortlist_policy must be one of "
            f"{sorted(SUPPORTED_SHORTLIST_POLICIES)}, got: {policy!r}"
        )
    return policy


def resolve_shortlist_shadow_enabled(config: dict[str, Any] | None) -> bool:
    return bool(((config or {}).get("pipeline") or {}).get("shortlist_shadow_enabled", False))


def _merge_missing_retrieval_values(primary: Any, fallback: Any) -> dict[str, Any]:
    """Fill missing retrieval leaves from an alias while preserving primary values."""
    result = dict(primary) if isinstance(primary, dict) else {}
    if not isinstance(fallback, dict):
        return result
    for key, value in fallback.items():
        if key not in result:
            result[key] = value
        elif isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _merge_missing_retrieval_values(result[key], value)
    return result


def normalize_evidence_retrieval_config(
    config: dict[str, Any] | None,
    *,
    remove_legacy_aliases: bool = False,
) -> dict[str, Any]:
    """Project legacy retrieval aliases into the canonical owner, leaf by leaf.

    Call this on one source layer before merging it with another. Existing
    canonical leaves win within the layer; the source merge remains responsible
    for precedence between caller config, policy defaults, and run overrides.
    """
    normalized = dict(config) if isinstance(config, dict) else {}
    legacy = normalized.get("cv_analysis")
    canonical = normalized.get("evidence_retrieval")
    if not isinstance(legacy, dict) and not isinstance(canonical, dict):
        return normalized

    legacy_retrieval = {}
    if isinstance(legacy, dict):
        for key in ("semantic_alignment", "experience_evidence_mode", "selection_policy"):
            if key in legacy:
                legacy_retrieval[key] = legacy[key]
    normalized["evidence_retrieval"] = _merge_missing_retrieval_values(
        canonical,
        legacy_retrieval,
    )
    if remove_legacy_aliases and isinstance(legacy, dict):
        legacy_without_retrieval = dict(legacy)
        for key in ("semantic_alignment", "experience_evidence_mode", "selection_policy"):
            legacy_without_retrieval.pop(key, None)
        if legacy_without_retrieval:
            normalized["cv_analysis"] = legacy_without_retrieval
        else:
            normalized.pop("cv_analysis", None)
    return normalized


def normalize_embedding_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve embedding aliases into the canonical retrieval settings once.

    ``evidence_retrieval.semantic_alignment`` owns runtime embedding settings.
    Legacy top-level keys remain accepted as lowest-precedence aliases so old
    run snapshots continue to resolve without overriding canonical values.
    """
    normalized = normalize_evidence_retrieval_config(config)
    retrieval = dict(normalized.get("evidence_retrieval") or {})
    semantic = dict(retrieval.get("semantic_alignment") or {})
    aliases = {
        "embedding_backend": ("embedding_backend",),
        "model": ("shortlist_embedding_model", "embedding_model"),
        "embedding_model_revision": ("embedding_model_revision",),
        "local_model_identity": ("embedding_local_model_identity",),
        "embedding_dimension": ("embedding_dimension",),
        "embedding_preprocessing_version": ("embedding_preprocessing_version",),
        "task_strategy": ("embedding_task_strategy",),
        "query_instruction": ("embedding_query_instruction",),
        "document_instruction": ("embedding_document_instruction",),
        "pooling": ("embedding_pooling",),
        "normalize_embeddings": ("normalize_embeddings",),
        "request_timeout_seconds": ("embedding_request_timeout_seconds",),
        "max_retries": ("embedding_max_retries",),
        "failure_budget": ("embedding_failure_budget",),
        "max_batch_size": ("embedding_max_batch_size",),
        "max_input_chars": ("embedding_max_input_chars",),
        "max_retry_delay_seconds": ("embedding_max_retry_delay_seconds",),
    }
    has_embedding_alias = any(
        normalized.get(alias) is not None
        for aliases_for_field in aliases.values()
        for alias in aliases_for_field
    )
    if "evidence_retrieval" not in normalized and not has_embedding_alias:
        return normalized
    for canonical_key, legacy_keys in aliases.items():
        if canonical_key in semantic and semantic[canonical_key] is not None:
            continue
        for alias in legacy_keys:
            value = normalized.get(alias)
            if value is not None:
                semantic[canonical_key] = value
                break
    retrieval["semantic_alignment"] = semantic
    normalized["evidence_retrieval"] = retrieval
    return normalized
SUPPORTED_PROVIDER_TYPES = frozenset({"openai", "openai_compatible"})
SUPPORTED_AUTH_MODES = frozenset({"required", "optional", "none"})
SUPPORTED_WIRE_APIS = frozenset({"responses", "chat_completions"})
SUPPORTED_ROUTING_PARTS = (
    "candidate_profile_base_mapping",
    "candidate_profile_derived_claims",
    "enrich_extraction",
    "ranking_ai_score",
    "cv_generation_structured_write",
    "synonym_triage_recommendation",
)
PROMPT_ADDENDUM_TASK_IDS = SUPPORTED_ROUTING_PARTS
PROMPT_TASK_CONFIG_PATHS = {
    "candidate_profile_base_mapping": ("candidate_profile", "base_mapping"),
    "candidate_profile_derived_claims": ("candidate_profile", "derived_claims"),
    "enrich_extraction": ("enrich", "extraction"),
    "ranking_ai_score": ("ranking", "ai_score"),
    "cv_generation_structured_write": ("cv_generation", "structured_write"),
    "synonym_triage_recommendation": ("synonym_triage", "recommendation"),
}
_DEFAULT_PROMPT_IDS = {
    "candidate_profile_base_mapping": _DEFAULT_CANDIDATE_PROFILE_BASE_MAPPING_PROMPT_ID,
    "candidate_profile_derived_claims": _DEFAULT_CANDIDATE_PROFILE_DERIVED_CLAIMS_PROMPT_ID,
    "enrich_extraction": _DEFAULT_ENRICH_PROMPT_ID,
    "ranking_ai_score": _DEFAULT_RANKING_AI_SCORE_PROMPT_ID,
    "cv_generation_structured_write": _DEFAULT_CV_GENERATION_STRUCTURED_WRITE_PROMPT_ID,
    "synonym_triage_recommendation": "synonym_triage.recommendation.v1",
}
PROVIDER_REGISTRY = {
    "openai": {"type": "openai", "label": "OpenAI"},
    "openai_compatible": {
        "type": "openai_compatible",
        "label": "OpenAI-compatible",
    },
    "9router": {"type": "openai_compatible", "label": "9router"},
}
MAX_PROMPT_ADDENDUM_CHARS = 4000
LOCAL_CONTROLLER_OVERLAY_VERSION = 1
DEFAULT_LLM_PROVIDER_MAX_IN_FLIGHT = 8
SYSTEM_SETTINGS_DEFAULTS = RETRY_POLICY_DEFAULTS
SYSTEM_SETTING_BOUNDS = RETRY_POLICY_BOUNDS
_SUPPORTED_PROVIDER_IDS = SUPPORTED_PROVIDER_IDS
_RETIRED_PROVIDER_IDS = {"gemini", "vertex", "vertex_ai", "google", "google_genai", "google_vertex"}
_DEFAULT_ACTIVE_MODEL = "cx/gpt-5.6-luna"
_CANONICAL_INFRA_KEYS: set[str] = set()
_CANONICAL_PIPELINE_TOP_LEVEL_KEYS = {
    "embedding_model",
    "enrichment_version",
    "embedding_batch_size",
    "llm_runtime",
    "run_lifecycle",
    "stage_runtime",
    "vector_top_n",
    "vector_max_candidate_skills",
    "rerank_top_n",
    "pipeline",
}
_CANONICAL_POLICY_TOP_LEVEL_KEYS = {
    "cv",
    "eligibility_policy",
    "ranking_policy",
}
_CANONICAL_TAXONOMY_TOP_LEVEL_KEYS = {
    "seniority",
    "valid_location_types",
    "valid_seniority_enrich",
    "valid_contract_types",
    "valid_experience_levels",
    "role_taxonomy",
}
# Legacy keys are still accepted during transition, but should not be used as
# canonical owners in new config edits.
_LEGACY_COMPATIBILITY_KEYS = {
    "seniority_ladder",
    "application_statuses",
}
_SSOT_ENFORCEMENT_ENV = "FITCV_CONFIG_SSOT_MODE"
_CONTROL_PLANE_FORBIDDEN_KEY_TOKENS = (
    "secret",
    "token",
    "password",
    "credential",
    "api_key",
    "key_env",
)
_DEFAULT_CV_ACCEPTANCE_POLICY: dict[str, Any] = {
    "enabled": False,
    "enforce_for_fit_labels": ["stretch"],
    "min_required_match_score": 0.50,
    "min_required_skill_support_ratio": 0.50,
    "downgrade_status": "review_required",
    "review_reason_code": "policy_acceptance",
}
CV_STRUCTURED_SECTION_KEYS = (
    "header",
    "summary",
    "experience",
    "projects",
    "education",
    "skills",
    "certifications",
    "publications",
    "languages",
)
CV_SECTION_KEY_TO_NAME = {
    "header": "Header",
    "summary": "Summary",
    "education": "Education",
    "experience": "Experience",
    "skills": "Skills",
    "certifications": "Certifications",
    "projects": "Projects",
    "publications": "Publications",
    "languages": "Languages",
}
CV_SECTION_NAME_TO_KEY = {
    display_name.lower(): section_key
    for section_key, display_name in CV_SECTION_KEY_TO_NAME.items()
}
# myCVs uses the product heading "Certificates" for the canonical
# "certifications" section key.
CV_SECTION_NAME_TO_KEY["certificates"] = "certifications"


def _load_yaml_file(
    path: Path,
    *,
    reject_duplicate_keys: bool = False,
    duplicate_key_sections: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    return config_loader.load_yaml_file(
        path,
        logger=logger,
        reject_duplicate_keys=reject_duplicate_keys,
        duplicate_key_sections=duplicate_key_sections,
    )

def normalize_api_root(value: str) -> str:
    parsed = urlsplit(str(value or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("base_url must be an absolute HTTP(S) API root")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("base_url must not contain credentials, query, or fragment")
    path = parsed.path.rstrip("/")
    if path.endswith(("/responses", "/chat/completions", "/models")):
        raise ValueError("base_url must be an API root, not an operation endpoint")
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def normalize_prompt_addendum(value: Any) -> str:
    normalized = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(normalized) > MAX_PROMPT_ADDENDUM_CHARS:
        raise ValueError(
            f"prompt addendum exceeds {MAX_PROMPT_ADDENDUM_CHARS} characters"
        )
    return normalized


def _overlay_mapping(value: Any, *, field: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be a mapping")
    return dict(value)


def _parse_positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer() and value >= 1:
            return int(value)
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or not text.isdigit():
            return None
        parsed = int(text)
        return parsed if parsed >= 1 else None
    return None


def _bounded_int(value: Any, *, field: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an integer") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{field} must be between {minimum} and {maximum}")
    return parsed


def validate_local_controller_overlay(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("local controller overlay must be a mapping")
    allowed_top = {"version", "providers", "model_routing", "fitcv_cp", "prompts"}
    unsupported_top = sorted(set(payload) - allowed_top)
    if unsupported_top:
        raise ValueError(
            f"local controller overlay contains unsupported keys: {unsupported_top}"
        )
    if payload.get("version") != LOCAL_CONTROLLER_OVERLAY_VERSION:
        raise ValueError("local controller overlay version must be 1")
    normalized: dict[str, Any] = {"version": LOCAL_CONTROLLER_OVERLAY_VERSION}

    providers = _overlay_mapping(payload.get("providers"), field="providers")
    normalized_providers: dict[str, Any] = {}
    provider_fields = {"base_url", "auth_mode", "wire_api", "timeout_seconds", "max_in_flight"}
    for provider_id, raw_provider in providers.items():
        provider_name = str(provider_id).strip().lower()
        if provider_name not in SUPPORTED_PROVIDER_IDS:
            raise ValueError(f"unsupported provider_id: {provider_name}")
        provider = _overlay_mapping(raw_provider, field=f"providers.{provider_name}")
        unsupported = sorted(set(provider) - provider_fields)
        if unsupported:
            raise ValueError(
                f"unsupported provider fields for {provider_name}: {unsupported}"
            )
        clean: dict[str, Any] = {}
        if "base_url" in provider:
            clean["base_url"] = normalize_api_root(str(provider["base_url"]))
        if "auth_mode" in provider:
            auth_mode = str(provider["auth_mode"]).strip().lower()
            if auth_mode not in SUPPORTED_AUTH_MODES:
                raise ValueError(f"unsupported auth_mode: {auth_mode}")
            clean["auth_mode"] = auth_mode
        if "wire_api" in provider:
            wire_api = str(provider["wire_api"]).strip().lower()
            if wire_api not in SUPPORTED_WIRE_APIS:
                raise ValueError(f"unsupported wire_api: {wire_api}")
            clean["wire_api"] = wire_api
        if "timeout_seconds" in provider:
            try:
                timeout_seconds = float(provider["timeout_seconds"])
            except (TypeError, ValueError) as exc:
                raise ValueError("timeout_seconds must be numeric") from exc
            if timeout_seconds <= 0:
                raise ValueError("timeout_seconds must be positive")
            clean["timeout_seconds"] = timeout_seconds
        if "max_in_flight" in provider:
            max_in_flight = _parse_positive_int(provider["max_in_flight"])
            if max_in_flight is None:
                raise ValueError("max_in_flight must be a positive integer")
            clean["max_in_flight"] = max_in_flight
        if clean:
            normalized_providers[provider_name] = clean
    if normalized_providers:
        normalized["providers"] = normalized_providers

    model_routing = _overlay_mapping(payload.get("model_routing"), field="model_routing")
    unsupported_routing = sorted(set(model_routing) - {"parts"})
    if unsupported_routing:
        raise ValueError(
            f"local controller model_routing contains unsupported keys: {unsupported_routing}"
        )
    parts = _overlay_mapping(model_routing.get("parts"), field="model_routing.parts")
    normalized_parts: dict[str, Any] = {}
    for part_id, raw_part in parts.items():
        part_name = str(part_id).strip()
        if part_name not in SUPPORTED_ROUTING_PARTS:
            raise ValueError(f"unsupported routing part: {part_name}")
        part = _overlay_mapping(raw_part, field=f"model_routing.parts.{part_name}")
        unsupported = sorted(set(part) - {"provider", "model"})
        if unsupported:
            raise ValueError(
                f"unsupported routing fields for {part_name}: {unsupported}"
            )
        clean_part: dict[str, str] = {}
        if "provider" in part:
            provider_name = str(part["provider"]).strip().lower()
            if provider_name not in SUPPORTED_PROVIDER_IDS:
                raise ValueError(f"unsupported provider_id: {provider_name}")
            clean_part["provider"] = provider_name
        if "model" in part:
            model = str(part["model"]).strip()
            if not model:
                raise ValueError(f"model_routing.parts.{part_name}.model is required")
            clean_part["model"] = model
        if clean_part:
            normalized_parts[part_name] = clean_part
    if normalized_parts:
        normalized["model_routing"] = {"parts": normalized_parts}

    fitcv_cp = _overlay_mapping(payload.get("fitcv_cp"), field="fitcv_cp")
    unsupported_cp = sorted(set(fitcv_cp) - {"retry"})
    if unsupported_cp:
        raise ValueError(f"local controller fitcv_cp contains unsupported keys: {unsupported_cp}")
    retry = _overlay_mapping(fitcv_cp.get("retry"), field="fitcv_cp.retry")
    clean_retry = normalize_retry_policy(retry, strict=True, include_defaults=False)
    if clean_retry:
        normalized["fitcv_cp"] = {"retry": clean_retry}

    prompts = _overlay_mapping(payload.get("prompts"), field="prompts")
    unsupported_prompts = sorted(set(prompts) - {"additional_instructions"})
    if unsupported_prompts:
        raise ValueError(f"local controller prompts contains unsupported keys: {unsupported_prompts}")
    addenda = _overlay_mapping(
        prompts.get("additional_instructions"), field="prompts.additional_instructions"
    )
    clean_addenda: dict[str, str] = {}
    for task_id, raw_addendum in addenda.items():
        task_name = str(task_id).strip()
        if task_name not in PROMPT_ADDENDUM_TASK_IDS:
            raise ValueError(f"unsupported prompt addendum task: {task_name}")
        if not isinstance(raw_addendum, str):
            raise ValueError(f"prompt addendum for {task_name} must be a string")
        addendum = normalize_prompt_addendum(raw_addendum)
        if addendum:
            clean_addenda[task_name] = addendum
    if clean_addenda:
        normalized["prompts"] = {"additional_instructions": clean_addenda}
    return normalized


def load_local_controller_overlay(path: str | Path | None = None) -> dict[str, Any]:
    if str(os.environ.get("FITCV_LOCAL_MODE") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        database_path = str(os.environ.get("FITCV_CP_SQLITE_PATH") or "").strip()
        if database_path and Path(database_path).exists():
            try:
                from fitcv.persistence import sqlite_connection

                with sqlite_connection(database_path) as connection:
                    migrated = connection.execute(
                        "SELECT 1 FROM integration_migrations WHERE migration_key = ?",
                        ("packaged_local_complete_integration_v1",),
                    ).fetchone()
            except sqlite3.Error:
                migrated = None
            if migrated is not None:
                return {"version": LOCAL_CONTROLLER_OVERLAY_VERSION}
    raw_path = str(path or os.environ.get("FITCV_LOCAL_CONTROLLER_OVERLAY_PATH") or "").strip()
    if not raw_path:
        return {"version": LOCAL_CONTROLLER_OVERLAY_VERSION}
    overlay_path = Path(raw_path)
    if not overlay_path.exists():
        return {"version": LOCAL_CONTROLLER_OVERLAY_VERSION}
    return validate_local_controller_overlay(_load_yaml_file(overlay_path))


def get_prompt_addendum(
    task_id: str,
    config: dict[str, Any] | None = None,
) -> str:
    task_name = str(task_id).strip()
    if task_name not in PROMPT_ADDENDUM_TASK_IDS:
        raise ValueError(f"unsupported prompt addendum task: {task_name}")
    addenda = dict(
        ((config or {}).get("prompts") or {}).get("additional_instructions") or {}
    )
    if task_name not in addenda:
        overlay = load_local_controller_overlay()
        addenda = dict(
            (overlay.get("prompts") or {}).get("additional_instructions") or {}
        )
    value = addenda.get(task_name, "")
    return normalize_prompt_addendum(value)


def get_prompt_addendum_metadata(
    task_id: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    addendum = get_prompt_addendum(task_id, config)
    return {
        "customized": bool(addendum),
        "addendum_sha256": (
            hashlib.sha256(addendum.encode("utf-8")).hexdigest() if addendum else None
        ),
        "addendum_char_count": len(addendum),
    }


def get_prompt_replacement(
    task_id: str,
    config: dict[str, Any] | None = None,
) -> str | None:
    task_name = str(task_id).strip()
    if task_name not in PROMPT_ADDENDUM_TASK_IDS:
        raise ValueError(f"unsupported prompt task: {task_name}")
    runtime_inputs = dict((config or {}).get("runtime_inputs") or {})
    snapshot = dict(runtime_inputs.get("prompt_configuration_snapshot") or {})
    task_snapshot = dict((snapshot.get("tasks") or {}).get(task_name) or {})
    if task_snapshot:
        from fitcv_cp.settings_store import load_prompt_configurations

        resource = load_prompt_configurations()[task_name]
        replacement = resource.get("replacement_text")
        expected_hash = str(task_snapshot.get("replacement_sha256") or "")
        actual_hash = (
            hashlib.sha256(str(replacement).encode("utf-8")).hexdigest()
            if replacement is not None
            else ""
        )
        if expected_hash != actual_hash:
            raise RuntimeError("Prompt configuration changed after Run admission")
        return str(replacement) if replacement is not None else None
    if str(os.environ.get("FITCV_LOCAL_MODE") or "").strip().lower() in {"1", "true", "yes", "on"}:
        from fitcv_cp.settings_store import load_prompt_configurations

        replacement = load_prompt_configurations()[task_name].get("replacement_text")
        return str(replacement) if replacement is not None else None
    return None


def get_prompt_replacement_metadata(
    task_id: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    replacement = get_prompt_replacement(task_id, config)
    return {
        "customized": replacement is not None,
        "replacement_sha256": (
            hashlib.sha256(replacement.encode("utf-8")).hexdigest()
            if replacement is not None
            else None
        ),
        "replacement_char_count": len(replacement or ""),
    }


def build_prompt_configuration_snapshot() -> dict[str, Any]:
    from fitcv_cp.settings_store import load_prompt_configurations

    resources = load_prompt_configurations()
    return {
        "tasks": {
            task_id: {
                "revision": int(resource["revision"]),
                "replacement_sha256": (
                    hashlib.sha256(str(resource["replacement_text"]).encode("utf-8")).hexdigest()
                    if resource.get("replacement_text") is not None
                    else None
                ),
                "replacement_char_count": len(str(resource.get("replacement_text") or "")),
            }
            for task_id, resource in resources.items()
        }
    }


def load_prompt_task_registry(
    path: str | Path | None = None,
) -> dict[str, dict[str, str]]:
    config_path = Path(path) if path is not None else Path("config/runtime/prompts.yaml")
    if not config_path.exists():
        raise FileNotFoundError(f"Prompt config file not found: {config_path}")
    prompts = dict((_load_yaml_file(config_path).get("prompts") or {}))
    resolved: dict[str, dict[str, str]] = {}
    for task_id, (section, key) in PROMPT_TASK_CONFIG_PATHS.items():
        prompt_id = str(
            dict(dict(prompts.get(section) or {}).get(key) or {}).get("prompt_id") or ""
        ).strip()
        if not prompt_id:
            raise ValueError(f"prompts.{section}.{key}.prompt_id is required")
        definition = get_prompt_definition(prompt_id)
        resolved[task_id] = {
            "prompt_id": definition.prompt_id,
            "version": definition.version,
            "template_path": str(definition.template_path),
        }
    return resolved


def _merge_controller_overlay(
    control_plane: dict[str, Any], overlay: dict[str, Any]
) -> dict[str, Any]:
    merged = dict(control_plane)
    providers = dict(merged.get("providers") or {})
    for provider_id, provider_overlay in dict(overlay.get("providers") or {}).items():
        providers[provider_id] = {**dict(providers.get(provider_id) or {}), **dict(provider_overlay or {})}
    merged["providers"] = providers
    model_routing = dict(merged.get("model_routing") or {})
    parts = dict(model_routing.get("parts") or {})
    parts.update(dict((overlay.get("model_routing") or {}).get("parts") or {}))
    model_routing["parts"] = parts
    merged["model_routing"] = model_routing
    if overlay.get("fitcv_cp"):
        fitcv_cp = dict(merged.get("fitcv_cp") or {})
        fitcv_cp["retry"] = {
            **dict(fitcv_cp.get("retry") or {}),
            **dict((overlay.get("fitcv_cp") or {}).get("retry") or {}),
        }
        merged["fitcv_cp"] = fitcv_cp
    if overlay.get("prompts"):
        prompts = dict(merged.get("prompts") or {})
        prompts["additional_instructions"] = dict(
            (overlay.get("prompts") or {}).get("additional_instructions") or {}
        )
        merged["prompts"] = prompts
    return merged


def _validate_control_plane_defaults(control_plane: dict[str, Any]) -> None:
    providers = _overlay_mapping(control_plane.get("providers"), field="control_plane.providers")
    for provider_id, raw_provider in providers.items():
        provider_name = str(provider_id).strip().lower()
        if provider_name not in SUPPORTED_PROVIDER_IDS:
            raise ValueError(f"unsupported provider_id: {provider_name}")
        provider = _overlay_mapping(raw_provider, field=f"control_plane.providers.{provider_name}")
        for field in ("base_url", "auth_mode", "wire_api", "timeout_seconds"):
            if field not in provider or provider[field] in {None, ""}:
                raise ValueError(f"control_plane.providers.{provider_name}.{field} is required")
        normalize_api_root(str(provider["base_url"]))
        if str(provider["auth_mode"]).strip().lower() not in SUPPORTED_AUTH_MODES:
            raise ValueError(f"control_plane.providers.{provider_name}.auth_mode is unsupported")
        if str(provider["wire_api"]).strip().lower() not in SUPPORTED_WIRE_APIS:
            raise ValueError(f"control_plane.providers.{provider_name}.wire_api is unsupported")
        if float(provider["timeout_seconds"]) <= 0:
            raise ValueError(f"control_plane.providers.{provider_name}.timeout_seconds must be positive")
        if "max_in_flight" in provider and provider["max_in_flight"] is not None:
            if _parse_positive_int(provider["max_in_flight"]) is None:
                raise ValueError(
                    f"control_plane.providers.{provider_name}.max_in_flight must be a positive integer"
                )
    model_routing = _overlay_mapping(control_plane.get("model_routing"), field="control_plane.model_routing")
    parts = _overlay_mapping(model_routing.get("parts"), field="control_plane.model_routing.parts")
    for part_name in SUPPORTED_ROUTING_PARTS:
        part = _overlay_mapping(parts.get(part_name), field=f"control_plane.model_routing.parts.{part_name}")
        provider_name = str(part.get("provider") or "").strip().lower()
        model = str(part.get("model") or "").strip()
        if provider_name not in providers:
            raise ValueError(f"control_plane.model_routing.parts.{part_name}.provider is required")
        if not model:
            raise ValueError(f"control_plane.model_routing.parts.{part_name}.model is required")
    fitcv_cp = _overlay_mapping(control_plane.get("fitcv_cp"), field="control_plane.fitcv_cp")
    retry = _overlay_mapping(fitcv_cp.get("retry"), field="control_plane.fitcv_cp.retry")
    required_groups = (
        ("maximum_attempts", "max_attempts", "enabled"),
        ("initial_backoff_seconds", "backoff_seconds"),
        ("lease_seconds",),
        ("reconciler_interval_seconds",),
        ("error_detail_limit", "error_details_max_chars"),
    )
    for group in required_groups:
        if not any(field in retry for field in group):
            raise ValueError(
                f"control_plane.fitcv_cp.retry.{group[0]} is required"
            )
    normalize_retry_policy(retry, strict=True)

def _iter_nested_mapping_keys(payload: Any) -> list[str]:
    if isinstance(payload, dict):
        flattened: list[str] = []
        for key, value in payload.items():
            flattened.append(str(key))
            flattened.extend(_iter_nested_mapping_keys(value))
        return flattened
    if isinstance(payload, list):
        flattened: list[str] = []
        for item in payload:
            flattened.extend(_iter_nested_mapping_keys(item))
        return flattened
    return []

def _validate_control_plane_secret_hygiene(control_plane: dict[str, Any]) -> None:
    violating_keys = [
        key_name
        for key_name in _iter_nested_mapping_keys(control_plane)
        if any(token in key_name.strip().lower() for token in _CONTROL_PLANE_FORBIDDEN_KEY_TOKENS)
    ]
    if violating_keys:
        sample = ", ".join(sorted(set(violating_keys))[:5])
        raise ValueError(
            "control_plane config contains forbidden secret-oriented key names: "
            f"{sample}"
        )

def resolve_data_backend(config: dict[str, Any] | None = None) -> str:
    """Return sole supported persistence backend."""
    return "sqlite"

def sqlite_mode_enabled(config: dict[str, Any] | None = None) -> bool:
    """Return True for sole supported persistence mode."""
    return True



def load_control_plane_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate canonical control-plane config plus local overrides."""
    config_path = Path(path) if path is not None else _DEFAULT_CONTROL_PLANE_CONFIG_PATH
    if not config_path.exists():
        raise FileNotFoundError(f"Control-plane config file not found: {config_path}")
    payload = _load_yaml_file(config_path)
    control_plane = dict(payload.get("control_plane") or {})
    _validate_control_plane_secret_hygiene(control_plane)
    _validate_control_plane_defaults(control_plane)
    control_plane = _merge_controller_overlay(control_plane, load_local_controller_overlay())
    _validate_control_plane_defaults(control_plane)

    data_backend = dict(control_plane.get("data_backend") or {})
    backend_type = str(data_backend.get("type") or "sqlite").strip().lower()
    if backend_type != "sqlite":
        raise ValueError("control_plane.data_backend.type must be sqlite")
    data_backend["type"] = "sqlite"
    control_plane["data_backend"] = data_backend
    control_plane["observability"] = dict(control_plane.get("observability") or {})
    control_plane["feature_flags"] = dict(control_plane.get("feature_flags") or {})
    return control_plane


def resolve_model_routing_part(
    part_name: str,
    *,
    model_fallback: str = "",
) -> dict[str, str]:
    """Resolve provider/model/base_url for a model-routing part.

    Secrets are intentionally not read from config. API keys remain env-only.
    """
    cp_cfg = load_control_plane_config()
    model_routing = dict(cp_cfg.get("model_routing") or {})
    parts = dict(model_routing.get("parts") or {})
    part_cfg = dict(parts.get(part_name) or {})
    providers = dict(cp_cfg.get("providers") or {})
    provider_name = str(part_cfg.get("provider") or "").strip().lower()
    if provider_name:
        if provider_name in _RETIRED_PROVIDER_IDS:
            raise ValueError(
                f"Unsupported retired provider id '{provider_name}' for model_routing.parts.{part_name}.provider"
            )
        if provider_name not in _SUPPORTED_PROVIDER_IDS:
            raise ValueError(
                f"Unsupported provider id '{provider_name}' for model_routing.parts.{part_name}.provider"
            )
    provider_cfg = dict(providers.get(provider_name) or {})
    model_name = str(part_cfg.get("model") or "").strip() or str(model_fallback or "").strip()
    base_url = str(provider_cfg.get("base_url") or "").strip()
    wire_api = str(provider_cfg.get("wire_api") or "").strip()
    timeout_seconds = str(provider_cfg.get("timeout_seconds") or "").strip()
    auth_mode = str(provider_cfg.get("auth_mode") or "").strip().lower()
    resolved = {
        "provider": provider_name,
        "model": model_name,
        "base_url": base_url,
        "wire_api": wire_api,
        "timeout_seconds": timeout_seconds,
        "auth_mode": auth_mode,
    }
    max_in_flight = _parse_positive_int(provider_cfg.get("max_in_flight"))
    if max_in_flight is not None:
        resolved["max_in_flight"] = str(max_in_flight)
    return resolved

def resolve_cv_generation_runtime_expectation(
    *,
    part_name: str = "cv_generation_structured_write",
) -> dict[str, str]:
    """Resolve CV-generation runtime routing from control-plane SSOT."""
    routed = resolve_model_routing_part(part_name)
    provider = str(routed.get("provider") or "").strip().lower()
    model = str(routed.get("model") or "").strip()
    base_url = str(routed.get("base_url") or "").strip()
    wire_api = str(routed.get("wire_api") or "").strip()

    if provider:
        if provider in _RETIRED_PROVIDER_IDS:
            raise ValueError(
                f"Unsupported retired provider id '{provider}' for CV-generation runtime expectation"
            )
        if provider not in _SUPPORTED_PROVIDER_IDS:
            raise ValueError(
                f"Unsupported provider id '{provider}' for CV-generation runtime expectation"
            )

    missing = [
        field_name
        for field_name, value in (
            ("provider", provider),
            ("model", model),
            ("base_url", base_url),
            ("wire_api", wire_api),
        )
        if not value
    ]
    if missing:
        raise ValueError(
            "Missing resolved CV-generation runtime routing fields: " + ", ".join(missing)
        )

    return {
        "provider": provider,
        "model": model,
        "base_url": base_url,
        "wire_api": wire_api,
        "source": "control_plane",
    }

def _load_policy_file(
    config_dir: Path,
    rel_paths: tuple[str, ...],
    *,
    reject_duplicate_keys: bool = False,
    duplicate_key_sections: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], Path]:
    return config_loader.load_policy_file(
        config_dir,
        rel_paths,
        load_yaml_file_fn=lambda path: _load_yaml_file(
            path,
            reject_duplicate_keys=reject_duplicate_keys,
            duplicate_key_sections=duplicate_key_sections,
        ),
        logger=logger,
    )


def _find_config_dir(base_path: Path) -> Path:
    return config_loader.find_config_dir(base_path)


def _resolve_env_path(path: str | Path | None) -> Path:
    return config_loader.resolve_env_path(path, default_env_candidates=_DEFAULT_ENV_CANDIDATES)


def _detect_pipeline_ssot_overlap(
    env_cfg: dict[str, Any],
    pipeline_policy_cfg: dict[str, Any],
) -> list[str]:
    return config_validators.detect_pipeline_ssot_overlap(env_cfg, pipeline_policy_cfg)

def _detect_env_canonical_ownership_overlaps(
    env_cfg: dict[str, Any],
) -> list[str]:
    return config_validators.detect_env_canonical_ownership_overlaps(
        env_cfg,
        canonical_infra_keys=_CANONICAL_INFRA_KEYS,
        canonical_policy_top_level_keys=_CANONICAL_POLICY_TOP_LEVEL_KEYS,
        canonical_pipeline_top_level_keys=_CANONICAL_PIPELINE_TOP_LEVEL_KEYS,
        canonical_taxonomy_top_level_keys=_CANONICAL_TAXONOMY_TOP_LEVEL_KEYS,
        legacy_compatibility_keys=_LEGACY_COMPATIBILITY_KEYS,
    )

def _detect_legacy_compatibility_keys(env_cfg: dict[str, Any]) -> list[str]:
    return sorted(key for key in env_cfg.keys() if key in _LEGACY_COMPATIBILITY_KEYS)

def _resolve_ssot_enforcement_mode(cfg: dict[str, Any] | None = None) -> str:
    env_mode = str(os.environ.get(_SSOT_ENFORCEMENT_ENV, "")).strip().lower()
    mode = env_mode or str((cfg or {}).get("ssot_enforcement_mode", "warn")).strip().lower() or "warn"
    if mode not in {"warn", "strict"}:
        raise ValueError("SSOT enforcement mode must be one of: warn, strict")
    return mode

def _handle_ssot_overlaps(*, mode: str, overlap_label: str, overlaps: list[str]) -> None:
    if not overlaps:
        return
    if mode == "strict":
        raise ValueError(f"{overlap_label}: {', '.join(overlaps)}")
    logger.warning("%s: %s", overlap_label, ", ".join(overlaps))

def _apply_legacy_env_compatibility_projection(cfg: dict[str, Any]) -> dict[str, Any]:
    return config_compat.apply_legacy_env_compatibility_projection(cfg)


def _normalize_skill_synonyms(
    raw_synonyms: Any,
    *,
    source: str = "skill_synonyms",
) -> dict[str, str]:
    if not isinstance(raw_synonyms, dict):
        return {}
    normalized: dict[str, str] = {}
    for alias, canonical in raw_synonyms.items():
        alias_normalized = str(alias).strip().lower()
        canonical_normalized = str(canonical).strip().lower()
        if not alias_normalized or not canonical_normalized:
            continue
        previous = normalized.get(alias_normalized)
        if previous is not None and previous != canonical_normalized:
            raise ValueError(
                f"{source}: normalized synonym alias conflict: {alias_normalized}"
            )
        normalized[alias_normalized] = canonical_normalized
    return normalized

def _normalize_alias_map(
    raw_map: Any,
    *,
    source: str = "alias map",
) -> dict[str, str]:
    if not isinstance(raw_map, dict):
        return {}
    normalized: dict[str, str] = {}
    for alias, canonical in raw_map.items():
        alias_normalized = _normalize_role_text(alias)
        canonical_normalized = _normalize_role_text(canonical)
        if not alias_normalized or not canonical_normalized:
            continue
        previous = normalized.get(alias_normalized)
        if previous is not None and previous != canonical_normalized:
            raise ValueError(
                f"{source}: normalized synonym alias conflict: {alias_normalized}"
            )
        normalized[alias_normalized] = canonical_normalized
    return normalized

def _normalize_neighbor_map(raw_map: Any) -> dict[str, tuple[str, ...]]:
    if not isinstance(raw_map, dict):
        return {}
    normalized: dict[str, tuple[str, ...]] = {}
    for key, values in raw_map.items():
        normalized_key = _normalize_role_text(key)
        if not normalized_key or not isinstance(values, (list, tuple)):
            continue
        normalized_values = tuple(
            candidate
            for value in values
            if (candidate := _normalize_role_text(value))
        )
        if normalized_values:
            normalized[normalized_key] = normalized_values
    return normalized


def _normalize_role_text(value: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9_]+", " ", str(value).lower())).strip()


def _normalize_role_taxonomy(raw_taxonomy: Any) -> dict[str, Any]:
    if not isinstance(raw_taxonomy, dict):
        return {}

    canonical_role_by_alias: dict[str, str] = {}
    raw_canonical_roles = raw_taxonomy.get("canonical_roles")
    if isinstance(raw_canonical_roles, dict):
        for canonical_role, canonical_payload in raw_canonical_roles.items():
            normalized_canonical = _normalize_role_text(canonical_role)
            if not normalized_canonical:
                continue
            canonical_role_by_alias[normalized_canonical] = normalized_canonical
            aliases: list[Any] = []
            if isinstance(canonical_payload, dict):
                aliases = canonical_payload.get("aliases") or []
            for alias in aliases:
                normalized_alias = _normalize_role_text(alias)
                if normalized_alias:
                    canonical_role_by_alias[normalized_alias] = normalized_canonical

    role_family_by_role: dict[str, str] = {}
    raw_role_families = raw_taxonomy.get("role_families")
    if isinstance(raw_role_families, dict):
        for family_name, family_payload in raw_role_families.items():
            normalized_family = _normalize_role_text(family_name)
            if not normalized_family or not isinstance(family_payload, dict):
                continue
            for role in family_payload.get("roles") or []:
                normalized_role = _normalize_role_text(role)
                if not normalized_role:
                    continue
                canonical_role = canonical_role_by_alias.get(normalized_role, normalized_role)
                role_family_by_role[canonical_role] = normalized_family

    role_family_neighbors: dict[str, tuple[str, ...]] = {}
    raw_neighbors = raw_taxonomy.get("role_family_neighbors")
    if isinstance(raw_neighbors, dict):
        for family_name, neighbors in raw_neighbors.items():
            normalized_family = _normalize_role_text(family_name)
            if not normalized_family or not isinstance(neighbors, list):
                continue
            normalized_neighbors = tuple(
                normalized_neighbor
                for neighbor in neighbors
                if (normalized_neighbor := _normalize_role_text(neighbor))
            )
            role_family_neighbors[normalized_family] = normalized_neighbors

    return {
        "canonical_role_by_alias": canonical_role_by_alias,
        "role_family_by_role": role_family_by_role,
        "role_family_neighbors": role_family_neighbors,
    }



def _normalize_runtime_synonym_overlay_payload(
    raw_payload: Any,
    *,
    source: str = "runtime synonym overlay",
) -> dict[str, Any]:
    if not isinstance(raw_payload, dict):
        return {}
    return {
        "skill_synonyms": _normalize_skill_synonyms(
            raw_payload.get("skill_synonyms"), source=f"{source} skill_synonyms"
        ),
        "domain_alias_map": _normalize_alias_map(
            raw_payload.get("domain_alias_map"), source=f"{source} domain_alias_map"
        ),
        "role_family_alias_map": _normalize_alias_map(
            raw_payload.get("role_family_alias_map"),
            source=f"{source} role_family_alias_map",
        ),
        "domain_neighbors": _normalize_neighbor_map(raw_payload.get("domain_neighbors")),
        "role_family_neighbors": _normalize_neighbor_map(raw_payload.get("role_family_neighbors")),
    }

def parse_runtime_synonym_overlay_yaml(raw_yaml: str) -> dict[str, Any]:
    """Parse and validate a run-scoped multi-field synonym overlay YAML payload."""
    try:
        payload = config_loader.load_yaml_text(
            raw_yaml,
            source="uploaded synonym overlay",
            reject_duplicate_keys=True,
        )
    except yaml.YAMLError as exc:
        raise ValueError("Synonym overlay must be valid YAML") from exc
    if payload is None:
        raise ValueError("Synonym overlay must define at least one mapping")
    if not isinstance(payload, dict):
        raise ValueError("Synonym overlay must be a mapping")
    supported_keys = {
        "skill_synonyms",
        "domain_alias_map",
        "role_family_alias_map",
        "domain_neighbors",
        "role_family_neighbors",
    }
    if not any(key in payload for key in supported_keys):
        payload = {"skill_synonyms": payload}
    normalized = _normalize_runtime_synonym_overlay_payload(
        payload,
        source="uploaded synonym overlay",
    )
    if not any(bool(section) for section in normalized.values()):
        raise ValueError("Synonym overlay must define at least one mapping")
    return normalized

def parse_skill_synonym_overlay_yaml(raw_yaml: str) -> dict[str, str]:
    """Backward-compatible parser for skill-only run overlays."""
    try:
        payload = config_loader.load_yaml_text(
            raw_yaml,
            source="uploaded synonym overlay",
            reject_duplicate_keys=True,
        )
    except yaml.YAMLError as exc:
        raise ValueError("Synonym overlay must be valid YAML") from exc
    if isinstance(payload, dict):
        candidate = payload.get("skill_synonyms") if "skill_synonyms" in payload else payload
        if isinstance(candidate, dict):
            for alias, canonical in candidate.items():
                if not str(alias).strip() or not str(canonical).strip():
                    raise ValueError("Synonym overlay aliases and canonicals must be non-empty strings")
    return dict(parse_runtime_synonym_overlay_yaml(raw_yaml).get("skill_synonyms") or {})

def apply_runtime_synonym_overlay(
    cfg: dict[str, Any],
    overlay_payload: dict[str, Any],
    *,
    source: str,
    filename: str,
    uploaded_at: str,
    raw_yaml: str | None = None,
) -> dict[str, Any]:
    """Return cfg with a run-scoped multi-field synonym overlay merged in."""
    updated_cfg = dict(cfg)
    normalized_overlay = _normalize_runtime_synonym_overlay_payload(overlay_payload)
    overlay_skill_synonyms = dict(normalized_overlay.get("skill_synonyms") or {})
    overlay_domain_alias_map = dict(normalized_overlay.get("domain_alias_map") or {})
    overlay_role_family_alias_map = dict(normalized_overlay.get("role_family_alias_map") or {})
    overlay_domain_neighbors = dict(normalized_overlay.get("domain_neighbors") or {})
    overlay_role_family_neighbors = dict(normalized_overlay.get("role_family_neighbors") or {})

    runtime = dict(updated_cfg.get("skill_synonyms_runtime") or {})
    base_effective_synonyms = runtime.get("pre_run_overlay_skill_synonyms")
    if not isinstance(base_effective_synonyms, dict):
        base_effective_synonyms = _normalize_skill_synonyms(updated_cfg.get("skill_synonyms"))
    base_effective_synonyms = _normalize_skill_synonyms(base_effective_synonyms)
    merged_synonyms = dict(base_effective_synonyms)
    merged_synonyms.update(overlay_skill_synonyms)

    base_domain_alias_map = _normalize_alias_map(updated_cfg.get("domain_alias_map"))
    merged_domain_alias_map = dict(base_domain_alias_map)
    merged_domain_alias_map.update(overlay_domain_alias_map)
    base_role_family_alias_map = _normalize_alias_map(updated_cfg.get("role_family_alias_map"))
    merged_role_family_alias_map = dict(base_role_family_alias_map)
    merged_role_family_alias_map.update(overlay_role_family_alias_map)
    base_domain_neighbors = _normalize_neighbor_map(updated_cfg.get("domain_neighbors"))
    merged_domain_neighbors = dict(base_domain_neighbors)
    merged_domain_neighbors.update(overlay_domain_neighbors)
    base_role_family_neighbors = _normalize_neighbor_map(updated_cfg.get("role_family_neighbors"))
    merged_role_family_neighbors = dict(base_role_family_neighbors)
    merged_role_family_neighbors.update(overlay_role_family_neighbors)
    merged_role_taxonomy = dict(updated_cfg.get("role_taxonomy") or {})
    merged_nested_role_family_neighbors = _normalize_neighbor_map(merged_role_taxonomy.get("role_family_neighbors"))
    merged_nested_role_family_neighbors.update(overlay_role_family_neighbors)
    merged_role_taxonomy["role_family_neighbors"] = dict(merged_nested_role_family_neighbors)

    runtime["pre_run_overlay_skill_synonyms"] = dict(base_effective_synonyms)
    runtime["has_overlay"] = bool(runtime.get("overlay_paths") or overlay_skill_synonyms)
    runtime["entry_count"] = len(merged_synonyms)
    runtime["has_run_overlay"] = bool(
        overlay_skill_synonyms
        or overlay_domain_alias_map
        or overlay_role_family_alias_map
        or overlay_domain_neighbors
        or overlay_role_family_neighbors
    )
    runtime["run_overlay_source"] = source
    runtime["run_overlay_filename"] = filename
    runtime["run_overlay_uploaded_at"] = uploaded_at
    runtime["run_overlay_entry_count"] = len(overlay_skill_synonyms)
    runtime["run_overlay_section_counts"] = {
        "skill_synonyms": len(overlay_skill_synonyms),
        "domain_alias_map": len(overlay_domain_alias_map),
        "role_family_alias_map": len(overlay_role_family_alias_map),
        "domain_neighbors": len(overlay_domain_neighbors),
        "role_family_neighbors": len(overlay_role_family_neighbors),
    }
    if raw_yaml is not None:
        runtime["run_overlay_yaml"] = str(raw_yaml)
    updated_cfg["skill_synonyms"] = merged_synonyms
    updated_cfg["domain_alias_map"] = merged_domain_alias_map
    updated_cfg["role_family_alias_map"] = merged_role_family_alias_map
    updated_cfg["domain_neighbors"] = merged_domain_neighbors
    updated_cfg["role_family_neighbors"] = merged_role_family_neighbors
    updated_cfg["role_taxonomy"] = merged_role_taxonomy
    updated_cfg["skill_synonyms_runtime"] = runtime
    updated_cfg["semantic_policy"] = compile_semantic_policy(updated_cfg)
    return updated_cfg

def apply_runtime_skill_synonym_overlay(
    cfg: dict[str, Any],
    overlay_synonyms: dict[str, str],
    *,
    source: str,
    filename: str,
    uploaded_at: str,
    raw_yaml: str | None = None,
) -> dict[str, Any]:
    """Backward-compatible wrapper for skill-only run overlays."""
    return apply_runtime_synonym_overlay(
        cfg,
        {"skill_synonyms": _normalize_skill_synonyms(overlay_synonyms)},
        source=source,
        filename=filename,
        uploaded_at=uploaded_at,
        raw_yaml=raw_yaml,
    )
def _apply_prompt_defaults(cfg: dict[str, Any]) -> dict[str, Any]:
    prompts = cfg.get("prompts")
    if not isinstance(prompts, dict):
        prompts = {}
    for task_id, (section, key) in PROMPT_TASK_CONFIG_PATHS.items():
        section_config = prompts.get(section)
        if not isinstance(section_config, dict):
            section_config = {}
        task_config = section_config.get(key)
        if not isinstance(task_config, dict):
            task_config = {}
        prompt_id = str(task_config.get("prompt_id") or _DEFAULT_PROMPT_IDS[task_id]).strip()
        task_config["prompt_id"] = prompt_id or _DEFAULT_PROMPT_IDS[task_id]
        section_config[key] = task_config
        prompts[section] = section_config
    cfg["prompts"] = prompts
    return cfg


def _build_prompts_runtime(cfg: dict[str, Any]) -> dict[str, Any]:
    runtime: dict[str, Any] = {}
    prompts = cfg.get("prompts") or {}
    for task_id, (section, key) in PROMPT_TASK_CONFIG_PATHS.items():
        prompt_id = str(((prompts.get(section) or {}).get(key) or {}).get("prompt_id") or _DEFAULT_PROMPT_IDS[task_id])
        definition = get_prompt_definition(prompt_id)
        runtime.setdefault(section, {})[key] = {
            "prompt_id": definition.prompt_id,
            "version": definition.version,
            "template_path": str(definition.template_path),
            "stage_id": definition.stage_id,
        }
    return runtime


def _validate_prompt_config(cfg: dict[str, Any]) -> None:
    prompts = cfg.get("prompts") or {}
    for task_id, (section, key) in PROMPT_TASK_CONFIG_PATHS.items():
        prompt_id = str(((prompts.get(section) or {}).get(key) or {}).get("prompt_id") or "").strip()
        if not prompt_id:
            raise ValueError(f"prompts.{section}.{key}.prompt_id is required")
        try:
            get_prompt_definition(prompt_id)
        except KeyError as exc:
            label = "enrich" if task_id == "enrich_extraction" else task_id.replace("_", " ")
            raise ValueError(f"Unknown {label} prompt_id: {prompt_id}") from exc


def _resolve_config_relative_path(config_dir: Path, raw_path: str | Path) -> Path:
    path = Path(raw_path)
    if path.is_absolute():
        return path
    return config_dir / path


def _load_skill_synonym_overlays(
    *,
    config_dir: Path,
    overlay_paths: list[str],
) -> tuple[dict[str, str], list[str]]:
    merged: dict[str, str] = {}
    resolved_paths: list[str] = []
    for overlay_path in overlay_paths:
        resolved_path = _resolve_config_relative_path(config_dir, overlay_path)
        overlay_cfg = _load_yaml_file(resolved_path, reject_duplicate_keys=True)
        raw_overlay = overlay_cfg.get("skill_synonyms") if "skill_synonyms" in overlay_cfg else overlay_cfg
        overlay_synonyms = _normalize_skill_synonyms(raw_overlay, source=str(resolved_path))
        if not overlay_synonyms:
            continue
        merged.update(overlay_synonyms)
        resolved_paths.append(str(resolved_path))
    return merged, resolved_paths


def _normalize_config_keys(cfg: dict[str, Any]) -> dict[str, Any]:
    """Normalize legacy config keys into the canonical runtime shape."""
    pipeline_cfg = dict(cfg.get("pipeline") or {})
    if "vector_search_top_n" not in pipeline_cfg and "vector_top_n" in cfg:
        pipeline_cfg["vector_search_top_n"] = cfg["vector_top_n"]
    if "ai_score_top_n" not in pipeline_cfg and "rerank_top_n" in cfg:
        pipeline_cfg["ai_score_top_n"] = cfg["rerank_top_n"]
    if "final_top_n" not in pipeline_cfg and "final_top_n" in cfg:
        pipeline_cfg["final_top_n"] = cfg["final_top_n"]
    if "evidence_top_k" not in pipeline_cfg and "evidence_top_k" in cfg:
        pipeline_cfg["evidence_top_k"] = cfg["evidence_top_k"]
    if pipeline_cfg:
        cfg["pipeline"] = pipeline_cfg
        if "vector_top_n" not in cfg and "vector_search_top_n" in pipeline_cfg:
            cfg["vector_top_n"] = pipeline_cfg["vector_search_top_n"]
        if "rerank_top_n" not in cfg and "ai_score_top_n" in pipeline_cfg:
            cfg["rerank_top_n"] = pipeline_cfg["ai_score_top_n"]
    return cfg


def _configured_policy_value(values: dict[str, Any], key: str, default: Any) -> Any:
    value = values.get(key)
    return default if value is None else value


def _normalize_cv_acceptance_policy_config(cfg: dict[str, Any]) -> dict[str, Any]:
    policy_cfg = dict(cfg.get("cv_acceptance_policy") or {})
    default_required_match = dict(_DEFAULT_CV_REQUIRED_MATCH_POLICY["required_match"])
    required_match_cfg = dict(policy_cfg.get("required_match") or {})

    default_min_ratio = dict(default_required_match["min_ratio_by_fit"])
    min_ratio_cfg = dict(required_match_cfg.get("min_ratio_by_fit") or {})
    normalized_min_ratio = {
        "strong": float(_configured_policy_value(min_ratio_cfg, "strong", default_min_ratio["strong"])),
        "stretch": float(_configured_policy_value(min_ratio_cfg, "stretch", default_min_ratio["stretch"])),
    }

    default_max_missing = dict(default_required_match["max_missing_by_fit"])
    max_missing_cfg = dict(required_match_cfg.get("max_missing_by_fit") or {})
    normalized_max_missing = {
        "strong": int(_configured_policy_value(max_missing_cfg, "strong", default_max_missing["strong"])),
        "stretch": int(_configured_policy_value(max_missing_cfg, "stretch", default_max_missing["stretch"])),
    }

    force_review_raw = policy_cfg.get("force_review_when_any_required_missing_for_fits") or []
    force_review: list[str] = []
    if isinstance(force_review_raw, list):
        for fit in force_review_raw:
            fit_name = str(fit).strip().lower()
            if fit_name in {"strong", "stretch"} and fit_name not in force_review:
                force_review.append(fit_name)

    normalized_policy = {
        "required_match": {
            "min_ratio_by_fit": normalized_min_ratio,
            "max_missing_by_fit": normalized_max_missing,
        },
        "force_review_when_any_required_missing_for_fits": force_review,
    }
    cfg["cv_acceptance_policy"] = normalized_policy
    cfg["cv_acceptance_policy_runtime"] = normalized_policy
    return cfg


def _strip_obsolete_env_keys(cfg: dict[str, Any]) -> dict[str, Any]:
    return config_compat.strip_obsolete_env_keys(
        cfg,
        keys_to_strip=_OBSOLETE_ENV_KEYS,
    )


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate config from .env.yaml, then merge policy YAML files.

    Args:
        path: Path to the .env.yaml config file.

    Returns:
        Merged config dict. Policy file keys are added alongside .env.yaml keys.
        .env.yaml keys always win on collision.

    Raises:
        FileNotFoundError: If .env.yaml does not exist.
        ValueError: If required infrastructure keys are missing from .env.yaml.
    """
    # Precedence for env-source selection:
    # 1) explicit caller path
    # 2) default env candidates in _DEFAULT_ENV_CANDIDATES
    env_path = _resolve_env_path(path)
    if not env_path.exists():
        raise FileNotFoundError(f"Config file not found: {env_path}")
    with open(env_path, encoding="utf-8") as f:
        cfg: dict[str, Any] = yaml.safe_load(f) or {}

    resolved_env_path = env_path.resolve()
    config_dir = _find_config_dir(resolved_env_path)
    retired_shortlist_path = config_dir / "shortlist_lexical.yaml"
    if retired_shortlist_path.exists():
        raise ValueError(f"Retired shortlist config file is not supported: {retired_shortlist_path}")
    for retired_name in _RETIRED_CONFIG_SURFACES:
        retired_path = config_dir / retired_name
        if retired_path.exists():
            logger.warning(
                "Retired config surface detected and ignored: %s. "
                "Use canonical runtime/control-plane config owners instead.",
                retired_path,
            )
    cfg = normalize_evidence_retrieval_config(_normalize_config_keys(cfg))
    env_has_retrieval_settings = "evidence_retrieval" in cfg
    env_cfg_snapshot = dict(cfg)
    if "eligibility_policy" in env_cfg_snapshot:
        raise ValueError(
            "eligibility_policy must be owned only by canonical config/policy/eligibility.yaml"
        )
    ssot_mode = _resolve_ssot_enforcement_mode(cfg)
    env_ownership_overlaps = _detect_env_canonical_ownership_overlaps(env_cfg_snapshot)
    _handle_ssot_overlaps(
        mode=ssot_mode,
        overlap_label="Config SSOT ownership overlap detected in env config",
        overlaps=env_ownership_overlaps,
    )
    legacy_keys = _detect_legacy_compatibility_keys(env_cfg_snapshot)
    if legacy_keys:
        logger.warning(
            "Legacy compatibility keys detected in env config: %s. "
            "Move ownership to canonical runtime/policy/taxonomy files before deprecation window closes.",
            ", ".join(legacy_keys),
        )
    cfg = _apply_legacy_env_compatibility_projection(cfg)

    cfg = _strip_obsolete_env_keys(cfg)

    loaded_policy_paths: dict[str, Path] = {}
    pipeline_policy_snapshot: dict[str, Any] = {}
    eligibility_policy_missing = False

    # Precedence for merge stage:
    # env cfg remains highest compatibility source; policy/runtime/taxonomy files
    # only backfill missing keys during Option B transition window.
    # Merge policy YAML files — later files add keys; .env.yaml keys take priority
    for policy_name, rel_paths in _POLICY_FILE_CANDIDATES:
        policy, resolved_policy_path = _load_policy_file(
            config_dir,
            rel_paths,
            reject_duplicate_keys=policy_name
            in {"skill_synonyms", "domain_synonyms", "role_family_synonyms"},
            duplicate_key_sections=(
                frozenset({"skill_synonyms", "domain_alias_map", "role_family_alias_map"})
                if policy_name == "taxonomy"
                else frozenset()
            ),
        )
        policy = normalize_evidence_retrieval_config(policy)
        if policy_name == "skill_synonyms":
            _normalize_skill_synonyms(
                policy.get("skill_synonyms"), source=str(resolved_policy_path)
            )
        elif policy_name == "domain_synonyms":
            _normalize_alias_map(
                policy.get("domain_alias_map"), source=str(resolved_policy_path)
            )
        elif policy_name == "role_family_synonyms":
            _normalize_alias_map(
                policy.get("role_family_alias_map"), source=str(resolved_policy_path)
            )
        if policy_name == "eligibility" and not resolved_policy_path.exists():
            eligibility_policy_missing = True
            continue
        if policy_name != "eligibility" and "eligibility_policy" in policy:
            raise ValueError(
                "eligibility_policy must be owned only by canonical config/policy/eligibility.yaml"
            )
        if policy_name == "pipeline":
            pipeline_policy_snapshot = dict(policy)
        loaded_policy_paths[policy_name] = resolved_policy_path
        if (
            policy_name in {"evidence_retrieval", "cv_analysis"}
            and not env_has_retrieval_settings
            and isinstance(policy.get("evidence_retrieval"), dict)
        ):
            current_retrieval = cfg.get("evidence_retrieval")
            legacy_policy_overrides_defaults = (
                policy_name == "cv_analysis"
                and not (
                    (canonical_path := loaded_policy_paths.get("evidence_retrieval"))
                    and canonical_path.parent.name == "policy"
                    and canonical_path.name == "evidence_retrieval.yaml"
                )
            )
            if legacy_policy_overrides_defaults:
                cfg["evidence_retrieval"] = _merge_missing_retrieval_values(
                    policy["evidence_retrieval"], current_retrieval
                )
            else:
                cfg["evidence_retrieval"] = _merge_missing_retrieval_values(
                    current_retrieval, policy["evidence_retrieval"]
                )
        for key, value in policy.items():
            if key not in cfg:  # never overwrite .env.yaml values
                cfg[key] = value

    if "retrieval_strategy" in cfg:
        raise ValueError("retrieval_strategy must be owned by pipeline.retrieval_strategy")
    retired_shortlist_keys = sorted(key for key in ("shortlist_lexical",) if key in cfg)
    if retired_shortlist_keys:
        raise ValueError(
            "Retired shortlist config keys are not supported: "
            + ", ".join(retired_shortlist_keys)
        )
    pipeline_cfg = cfg.get("pipeline")
    if pipeline_cfg is not None and not isinstance(pipeline_cfg, dict):
        raise ValueError("pipeline must be a mapping")
    if isinstance(pipeline_cfg, dict):
        if "retrieval_strategy" not in pipeline_cfg:
            pipeline_cfg["retrieval_strategy"] = DEFAULT_RETRIEVAL_STRATEGY
        retrieval_strategy = str(pipeline_cfg["retrieval_strategy"] or "").strip()
        if retrieval_strategy not in SUPPORTED_RETRIEVAL_STRATEGIES:
            raise ValueError(
                "pipeline.retrieval_strategy must be one of "
                f"{sorted(SUPPORTED_RETRIEVAL_STRATEGIES)}, got: {retrieval_strategy!r}"
            )
        pipeline_cfg["retrieval_strategy"] = retrieval_strategy
        shortlist_strategy = str(pipeline_cfg.setdefault("shortlist_strategy", DEFAULT_SHORTLIST_STRATEGY) or "").strip()
        if shortlist_strategy not in SUPPORTED_SHORTLIST_STRATEGIES:
            raise ValueError(
                "pipeline.shortlist_strategy must be one of "
                f"{sorted(SUPPORTED_SHORTLIST_STRATEGIES)}, got: {shortlist_strategy!r}"
            )
        pipeline_cfg["shortlist_strategy"] = shortlist_strategy
        shortlist_policy = str(
            pipeline_cfg.setdefault(
                "shortlist_policy",
                "requirement_aware_v1" if shortlist_strategy == "core_pareto_evidence_v1" else DEFAULT_SHORTLIST_POLICY,
            )
            or ""
        ).strip()
        if shortlist_policy not in SUPPORTED_SHORTLIST_POLICIES:
            raise ValueError(
                "pipeline.shortlist_policy must be one of "
                f"{sorted(SUPPORTED_SHORTLIST_POLICIES)}, got: {shortlist_policy!r}"
            )
        pipeline_cfg["shortlist_policy"] = shortlist_policy
        if not isinstance(pipeline_cfg.setdefault("shortlist_shadow_enabled", False), bool):
            raise ValueError("pipeline.shortlist_shadow_enabled must be a boolean")
        shortlist_audit_sample_n = pipeline_cfg.setdefault("shortlist_audit_sample_n", 5)
        if isinstance(shortlist_audit_sample_n, bool) or not isinstance(shortlist_audit_sample_n, int):
            raise ValueError("pipeline.shortlist_audit_sample_n must be an integer")
        if not 0 <= shortlist_audit_sample_n <= 100:
            raise ValueError("pipeline.shortlist_audit_sample_n must be between 0 and 100")

    if "eligibility_policy" in cfg:
        cfg["eligibility_policy"] = validate_eligibility_policy(cfg["eligibility_policy"])
        cfg["eligibility_policy_fingerprint"] = fingerprint_eligibility_policy(
            cfg["eligibility_policy"]
        )


    retired_ranking_keys = sorted(
        key
        for key in (
            "ranking_weights",
            "preference_fit_weights",
            "missing_value_defaults",
            "ranking_null_defaults",
        )
        if key in cfg
    )
    if "ranking_policy" in cfg and retired_ranking_keys:
        raise ValueError(
            "Retired ranking config keys are not supported with ranking-v2: "
            + ", ".join(retired_ranking_keys)
        )
    if "ranking_policy" in cfg:
        if "eligibility_policy" not in cfg:
            raise ValueError("ranking-v2 requires canonical eligibility_policy")
        cfg["ranking_policy"] = validate_ranking_policy(cfg["ranking_policy"])
        cfg["ranking_contract"] = build_ranking_contract_context(
            cfg["ranking_policy"],
            eligibility_policy=cfg["eligibility_policy"],
            eligibility_policy_fingerprint=str(cfg["eligibility_policy_fingerprint"]),
        )
    overlaps = _detect_pipeline_ssot_overlap(env_cfg_snapshot, pipeline_policy_snapshot)
    _handle_ssot_overlaps(
        mode=ssot_mode,
        overlap_label="Config SSOT overlap detected between env config and runtime/pipeline policy",
        overlaps=overlaps,
    )
    if eligibility_policy_missing and ssot_mode == "strict":
        raise FileNotFoundError(
            f"Canonical eligibility policy file not found: {config_dir / 'policy' / 'eligibility.yaml'}"
        )
    if "ranking_policy" not in cfg and ssot_mode == "strict":
        raise FileNotFoundError(loaded_policy_paths["ranking"])
    cfg = _apply_prompt_defaults(cfg)

    base_skill_synonyms = _normalize_skill_synonyms(cfg.get("skill_synonyms"))
    cfg["domain_alias_map"] = _normalize_alias_map(cfg.get("domain_alias_map"))
    cfg["role_family_alias_map"] = _normalize_alias_map(cfg.get("role_family_alias_map"))
    cfg["domain_neighbors"] = _normalize_neighbor_map(cfg.get("domain_neighbors"))
    cfg["role_family_neighbors"] = _normalize_neighbor_map(cfg.get("role_family_neighbors"))
    overlay_paths_raw = cfg.get("skill_synonyms_overlay_paths") or []
    overlay_paths = [
        str(item).strip()
        for item in overlay_paths_raw
        if str(item).strip()
    ] if isinstance(overlay_paths_raw, list) else []
    overlay_skill_synonyms, resolved_overlay_paths = _load_skill_synonym_overlays(
        config_dir=config_dir,
        overlay_paths=overlay_paths,
    )
    effective_skill_synonyms = dict(base_skill_synonyms)
    effective_skill_synonyms.update(overlay_skill_synonyms)
    cfg["skill_synonyms"] = effective_skill_synonyms
    cfg["role_taxonomy"] = _normalize_role_taxonomy(cfg.get("role_taxonomy"))
    cfg["skill_synonyms_runtime"] = {
        "base_policy_path": str(
            loaded_policy_paths.get(
                "skill_synonyms",
                config_dir / "taxonomy" / "skill_synonyms.yaml",
            )
        ),
        "overlay_paths": resolved_overlay_paths,
        "has_overlay": bool(resolved_overlay_paths),
        "entry_count": len(effective_skill_synonyms),
    }
    _validate_prompt_config(cfg)
    cfg["prompts_runtime"] = _build_prompts_runtime(cfg)

    cfg = _normalize_cv_acceptance_policy_config(cfg)
    _validate_nested_cv_config(cfg)
    cfg = apply_cv_compatibility_projection(cfg)
    cfg = normalize_embedding_config(cfg)
    local_candidate_profile = str(
        os.environ.get("FITCV_LOCAL_CANDIDATE_PROFILE_PATH") or ""
    ).strip()
    if local_candidate_profile:
        paths = dict(cfg.get("paths") or {})
        paths["candidate_profile"] = local_candidate_profile
        cfg["paths"] = paths
    cfg["semantic_policy"] = compile_semantic_policy(cfg)
    return cfg


def _validate_nested_cv_config(cfg: dict[str, Any]) -> None:
    """Validate the nested cv block after policy files are merged.

    Raises ValueError with a descriptive message for any violation.
    """
    if "cv" not in cfg:
        raise ValueError("Missing top-level 'cv' key in config")

    cv_cfg = cfg["cv"]

    if "preset" not in cv_cfg:
        raise ValueError("cv.preset is required")
    preset = str(cv_cfg["preset"])
    if preset not in SUPPORTED_PRESETS:
        raise ValueError(
            f"cv.preset must be one of {sorted(SUPPORTED_PRESETS)}, got: {preset!r}"
        )

    # generation block
    if "generation" not in cv_cfg:
        raise ValueError("cv.generation is required")
    gen = cv_cfg["generation"]
    if "model" not in gen:
        raise ValueError("cv.generation.model is required")
    if "prompt_version" not in gen:
        raise ValueError("cv.generation.prompt_version is required")

    # composition block
    if "composition" not in cv_cfg:
        raise ValueError("cv.composition is required")
    comp = cv_cfg["composition"]
    if not isinstance(comp, dict):
        raise ValueError("cv.composition must be a dict")
    # Validate composition against preset registry
    from fitcv.cv_presets import validate_composition
    comp_result = validate_composition(preset, comp)
    if not comp_result["valid"]:
        raise ValueError(
            f"cv.composition errors for preset '{preset}': {comp_result['errors']}"
        )

    workflow = cv_cfg.get("workflow", {})
    if not isinstance(workflow, dict):
        raise ValueError("cv.workflow must be a dict")
    workflow.pop("enabled", None)
    workflow.pop("mode", None)
    unsupported_workflow_keys = sorted(set(workflow) - {"max_rounds", "regenerate"})
    if unsupported_workflow_keys:
        raise ValueError(
            "Unsupported cv.workflow keys: " + ", ".join(unsupported_workflow_keys)
        )
    if "max_rounds" in workflow and (type(workflow["max_rounds"]) is not int or workflow["max_rounds"] < 1):
        raise ValueError("cv.workflow.max_rounds must be a positive integer")
    if "regenerate" in workflow and type(workflow["regenerate"]) is not bool:
        raise ValueError("cv.workflow.regenerate must be a boolean")

    # content_rules was retired from the active pipeline contract.
    # Older config files may still include the block; it is ignored.
    if "content_rules" in cv_cfg and not isinstance(cv_cfg["content_rules"], dict):
        raise ValueError("cv.content_rules must be a dict when provided")
    cv_cfg.pop("content_rules", None)

    # validation block
    if "validation" not in cv_cfg:
        raise ValueError("cv.validation is required")
    val = cv_cfg["validation"]
    if "max_pages" not in val:
        raise ValueError("cv.validation.max_pages is required")
    try:
        max_pages = int(val["max_pages"])
    except (TypeError, ValueError):
        raise ValueError(f"cv.validation.max_pages must be an integer, got: {val['max_pages']!r}")
    if max_pages <= 0:
        raise ValueError(f"cv.validation.max_pages must be a positive integer, got: {max_pages}")


# ── Compatibility projection (TEMPORARY — remove after preset-based admin settings plan lands) ─

def apply_cv_compatibility_projection(cfg: dict[str, Any]) -> dict[str, Any]:
    """Project nested cv keys back to flat legacy keys for the migration window.

    This lets control-plane code (settings_schema, etc.) that still reads
    flat keys continue to function until the preset-based admin settings plan
    replaces those reads with nested ones.

    TEMPORARY: Must be removed once plan 2 (preset-based admin settings) is complete.
    """
    cv_cfg = cfg.get("cv")
    if cv_cfg is None:
        return cfg

    cfg["cv_generation_model"] = str(cv_cfg.get("generation", {}).get("model", ""))
    cfg["prompt_version"] = str(cv_cfg.get("generation", {}).get("prompt_version", ""))
    cfg["cv_max_pages"] = int(cv_cfg.get("validation", {}).get("max_pages", 2))

    # myCVs has a source-driven heading contract that differs from the
    # legacy preset registry used by the compatibility projection.
    if get_cv_renderer_strategy(cfg) == "mycvs_v1":
        required = list(MYCVS_V1_HEADINGS)
    else:
        required = []
        comp = cv_cfg.get("composition") or {}
        preset = str(cv_cfg.get("preset") or "mycvs").strip().lower()
        ordered_keys = list(get_section_order(preset))
        ordered_keys.extend(str(key) for key in comp if str(key) not in ordered_keys)
        for section_name in ordered_keys:
            section_cfg = comp.get(section_name)
            if not isinstance(section_cfg, dict):
                continue
            enabled = section_cfg.get("enabled", False)
            if enabled:
                required.append(section_name.title())
    cfg["required_cv_sections"] = required

    return cfg


def get_required_cv_section_names(config: dict[str, Any]) -> list[str]:
    """Return the configured display names for required CV sections."""
    flat_required = [
        str(section_name)
        for section_name in list(config.get("required_cv_sections") or [])
        if section_name
    ]
    if flat_required:
        return flat_required

    cv_cfg = config.get("cv") or {}
    composition = cv_cfg.get("composition") or {}
    derived_required: list[str] = []
    for section_key, section_cfg in composition.items():
        if not isinstance(section_cfg, dict):
            continue
        if not section_cfg.get("enabled", False):
            continue
        display_name = CV_SECTION_KEY_TO_NAME.get(section_key)
        if display_name:
            derived_required.append(display_name)
    return derived_required


def get_required_structured_section_keys(config: dict[str, Any]) -> list[str]:
    """Return structured section keys mapped from the required section names."""
    keys: list[str] = []
    seen: set[str] = set()
    for section_name in get_required_cv_section_names(config):
        key = CV_SECTION_NAME_TO_KEY.get(section_name.strip().lower())
        if key is None or key in seen:
            continue
        seen.add(key)
        keys.append(key)
    return keys


def get_stage_runtime_value(
    config: dict[str, Any],
    *,
    stage: str,
    key: str,
    default: Any,
) -> Any:
    """Resolve a canonical stage runtime value."""
    stage_runtime = dict(config.get("stage_runtime") or {})
    stage_runtime_cfg = dict(stage_runtime.get(stage) or {})
    if key in stage_runtime_cfg:
        return stage_runtime_cfg[key]
    return default


def get_llm_request_start_interval_secs(config: dict[str, Any]) -> float:
    """Return the finite nonnegative provider request-start interval."""
    llm_runtime = dict(config.get("llm_runtime") or {})
    try:
        value = float(llm_runtime.get("request_start_interval_secs", 0.0))
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) and value >= 0.0 else 0.0


def get_llm_provider_max_in_flight(
    config: dict[str, Any] | None,
    *,
    provider: str | None = None,
    provider_default: Any = None,
    default: int = DEFAULT_LLM_PROVIDER_MAX_IN_FLIGHT,
) -> int:
    """Return the positive per-provider in-flight request limit.

    Precedence:
      1. llm_runtime.provider_max_in_flight.<provider>
      2. llm_runtime.providers.<provider>.max_in_flight
      3. provider_default (e.g. control_plane.providers.<provider>.max_in_flight)
      4. config.control_plane.providers.<provider>.max_in_flight
      5. llm_runtime.max_in_flight
      6. default (DEFAULT_LLM_PROVIDER_MAX_IN_FLIGHT = 8)
    """
    cfg = config if isinstance(config, dict) else {}
    llm_runtime = cfg.get("llm_runtime")
    llm_runtime_cfg = llm_runtime if isinstance(llm_runtime, dict) else {}
    normalized_provider = str(provider or "").strip().lower()

    if normalized_provider:
        provider_limits = llm_runtime_cfg.get("provider_max_in_flight")
        if isinstance(provider_limits, dict):
            for key, raw_limit in provider_limits.items():
                if str(key or "").strip().lower() == normalized_provider:
                    parsed = _parse_positive_int(raw_limit)
                    if parsed is not None:
                        return parsed

        runtime_providers = llm_runtime_cfg.get("providers")
        if isinstance(runtime_providers, dict):
            for key, raw_provider in runtime_providers.items():
                if str(key or "").strip().lower() == normalized_provider and isinstance(raw_provider, dict):
                    parsed = _parse_positive_int(raw_provider.get("max_in_flight"))
                    if parsed is not None:
                        return parsed

    parsed_provider_default = _parse_positive_int(provider_default)
    if parsed_provider_default is not None:
        return parsed_provider_default

    if normalized_provider:
        control_plane = cfg.get("control_plane")
        cp_providers = control_plane.get("providers") if isinstance(control_plane, dict) else None
        if isinstance(cp_providers, dict):
            for key, raw_provider in cp_providers.items():
                if str(key or "").strip().lower() == normalized_provider and isinstance(raw_provider, dict):
                    parsed = _parse_positive_int(raw_provider.get("max_in_flight"))
                    if parsed is not None:
                        return parsed

    parsed_global = _parse_positive_int(llm_runtime_cfg.get("max_in_flight"))
    if parsed_global is not None:
        return parsed_global

    parsed_default = _parse_positive_int(default)
    return parsed_default if parsed_default is not None else DEFAULT_LLM_PROVIDER_MAX_IN_FLIGHT


def _get_frozen_system_int(config: dict[str, Any], field: str) -> int:
    runtime_inputs = dict(config.get("runtime_inputs") or {})
    snapshot = dict(runtime_inputs.get("system_settings_snapshot") or {})
    default = SYSTEM_SETTINGS_DEFAULTS[field]
    minimum, maximum = SYSTEM_SETTING_BOUNDS[field]
    value = snapshot.get(field, default)
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def get_system_maximum_attempts(config: dict[str, Any]) -> int:
    """Return frozen total request attempts, including the initial attempt."""
    return _get_frozen_system_int(config, "maximum_attempts")


def get_system_initial_backoff_seconds(config: dict[str, Any]) -> int:
    """Return frozen fixed delay applied before every retry."""
    return _get_frozen_system_int(config, "initial_backoff_seconds")

def get_stage_runtime_concurrency(
    config: dict[str, Any],
    *,
    stage: str,
    default: int = 1,
) -> int:
    raw_value = get_stage_runtime_value(
        config,
        stage=stage,
        key="concurrency",
        default=default,
    )
    try:
        return max(1, int(raw_value))
    except (TypeError, ValueError):
        return max(1, int(default))


def get_ranking_ai_score_model(config: dict[str, Any]) -> str:
    model_fallback = str(config.get("ai_score_model") or _DEFAULT_ACTIVE_MODEL).strip()
    return str(resolve_model_routing_part("ranking_ai_score", model_fallback=model_fallback).get("model") or "").strip() or model_fallback


def get_enrich_extraction_model(config: dict[str, Any]) -> str:
    model_fallback = str(config.get("ai_score_model") or _DEFAULT_ACTIVE_MODEL).strip()
    return str(resolve_model_routing_part("enrich_extraction", model_fallback=model_fallback).get("model") or "").strip() or model_fallback


def _normalize_cv_acceptance_policy(raw: Any) -> dict[str, Any]:
    policy = dict(_DEFAULT_CV_ACCEPTANCE_POLICY)
    if not isinstance(raw, dict):
        return policy
    policy["enabled"] = bool(raw.get("enabled", policy["enabled"]))
    labels = raw.get("enforce_for_fit_labels")
    if isinstance(labels, list):
        normalized = [str(item).strip().lower() for item in labels if str(item).strip()]
        if normalized:
            policy["enforce_for_fit_labels"] = normalized
    try:
        policy["min_required_match_score"] = float(raw.get("min_required_match_score", policy["min_required_match_score"]))
    except (TypeError, ValueError):
        pass
    try:
        policy["min_required_skill_support_ratio"] = float(
            raw.get("min_required_skill_support_ratio", policy["min_required_skill_support_ratio"])
        )
    except (TypeError, ValueError):
        pass
    downgrade_status = str(raw.get("downgrade_status") or policy["downgrade_status"]).strip().lower()
    if downgrade_status:
        policy["downgrade_status"] = downgrade_status
    reason_code = str(raw.get("review_reason_code") or policy["review_reason_code"]).strip().lower()
    if reason_code:
        policy["review_reason_code"] = reason_code
    return policy


def get_embedding_model(config: dict[str, Any]) -> str:
    semantic_model = ((normalize_embedding_config(config).get("evidence_retrieval") or {}).get("semantic_alignment") or {}).get("model")
    return str(semantic_model or "gemini-embedding-001")


def get_ranking_prompt_id(config: dict[str, Any]) -> str:
    prompt_id = str(
        (((config.get("prompts") or {}).get("ranking") or {}).get("ai_score") or {}).get("prompt_id")
        or _DEFAULT_RANKING_AI_SCORE_PROMPT_ID
    ).strip()
    return prompt_id or _DEFAULT_RANKING_AI_SCORE_PROMPT_ID


def get_cv_generation_structured_prompt_id(config: dict[str, Any]) -> str:
    prompt_id = str(
        (((config.get("prompts") or {}).get("cv_generation") or {}).get("structured_write") or {}).get("prompt_id")
        or _DEFAULT_CV_GENERATION_STRUCTURED_WRITE_PROMPT_ID
    ).strip()
    return prompt_id or _DEFAULT_CV_GENERATION_STRUCTURED_WRITE_PROMPT_ID


def get_cv_renderer_strategy(config: dict[str, Any] | None) -> str:
    """Return the validated additive CV renderer strategy."""
    renderer = dict(((config or {}).get("cv") or {}).get("renderer") or {})
    strategy = str(renderer.get("strategy") or DEFAULT_CV_RENDERER_STRATEGY).strip()
    if strategy not in SUPPORTED_CV_RENDERER_STRATEGIES:
        raise ValueError(
            "cv.renderer.strategy must be one of "
            f"{sorted(SUPPORTED_CV_RENDERER_STRATEGIES)}, got: {strategy!r}"
        )
    return strategy

def get_cv_generation_model(config: dict[str, Any]) -> str:
    return str((((config.get("cv") or {}).get("generation") or {}).get("model")) or config.get("cv_generation_model") or _DEFAULT_ACTIVE_MODEL)


def get_cv_generation_prompt_version(config: dict[str, Any]) -> str:
    return str((((config.get("cv") or {}).get("generation") or {}).get("prompt_version")) or config.get("prompt_version") or "v1")


def get_cv_acceptance_policy(config: dict[str, Any]) -> dict[str, Any]:
    runtime_policy = dict(
        config.get("cv_acceptance_policy_runtime")
        or config.get("cv_acceptance_policy")
        or {}
    )
    merged_policy = _normalize_cv_acceptance_policy(config.get("cv_acceptance_policy"))
    required_match = dict(runtime_policy.get("required_match") or {})
    min_ratio = dict(required_match.get("min_ratio_by_fit") or {})
    max_missing = dict(required_match.get("max_missing_by_fit") or {})
    default_required_match = _DEFAULT_CV_REQUIRED_MATCH_POLICY["required_match"]
    merged_policy.update({
        "required_match": {
            "min_ratio_by_fit": {
                "strong": float(_configured_policy_value(min_ratio, "strong", default_required_match["min_ratio_by_fit"]["strong"])),
                "stretch": float(_configured_policy_value(min_ratio, "stretch", default_required_match["min_ratio_by_fit"]["stretch"])),
            },
            "max_missing_by_fit": {
                "strong": int(_configured_policy_value(max_missing, "strong", default_required_match["max_missing_by_fit"]["strong"])),
                "stretch": int(_configured_policy_value(max_missing, "stretch", default_required_match["max_missing_by_fit"]["stretch"])),
            },
        },
        "force_review_when_any_required_missing_for_fits": [
            str(item).strip().lower()
            for item in (runtime_policy.get("force_review_when_any_required_missing_for_fits") or [])
            if str(item).strip()
        ],
    })
    return merged_policy



