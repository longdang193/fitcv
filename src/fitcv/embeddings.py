"""@meta
name: embeddings
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.embeddings.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

import hashlib
import json
import logging
import math
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

from fitcv.config import get_embedding_model, normalize_embedding_config
from fitcv.shortlist_progress import ShortlistProgress, shortlist_embedding_activity
from fitcv.shortlist_runtime import (
    build_contract_fingerprint,
    configure_sqlite_connection,
    hash_payload,
    normalize_text_scalar,
    run_sqlite_io_retry,
    sqlite_path,
)
from fitcv.persistence import sqlite_connection

JOB_SUMMARY_CHUNK_TYPE = "job_summary"
SHORTLIST_SUMMARY_SCHEMA_VERSION = "shortlist_job_summary_v3"
SHORTLIST_SUMMARY_MAX_ITEMS = 8
SHORTLIST_SUMMARY_MAX_ITEM_CHARS = 160
EMBEDDING_CONTRACT_VERSION = "embedding_v2"
SHORTLIST_DEFAULT_EMBEDDING_MODEL = "gemini-embedding-001"
GEMINI_EMBEDDING_BACKEND = "google_gemini"
GEMINI_EMBEDDING_MODEL = "gemini-embedding-001"
GEMINI_EMBEDDING_DIMENSION = 768
REUSED_CACHED_EMBEDDING_STATUS = "reused_cached_embedding"
FRESH_EMBEDDING_STATUS = "fresh_embedding"
SQLITE_EMBED_DIM = 256
EMBEDDING_FAILURE_POLICY_DEFAULT = "lexical_fallback"
EMBEDDING_FAILURE_POLICY_RAISE = "raise"
SENTENCE_TRANSFORMERS_BACKEND = "sentence_transformers"
SEMANTIC_EMBEDDING_BACKENDS = frozenset({SENTENCE_TRANSFORMERS_BACKEND, GEMINI_EMBEDDING_BACKEND})
DETERMINISTIC_EMBEDDING_MODEL = "hash-v1"
DEFAULT_SENTENCE_TRANSFORMERS_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_SENTENCE_TRANSFORMERS_REVISION = "e8f8c211226b894fcb81acc59f3b34ba3efd5f42"
DEFAULT_EMBEDDING_PREPROCESSING_VERSION = "role_instruction_structured_summary_trim_v3"
SENTENCE_TRANSFORMERS_DEFAULT_DIM = 384
EMBEDDING_CACHE_LOOKUP_CHUNK_SIZE = 500
GEMINI_EMBEDDING_MAX_INPUT_TOKENS = 2048


class EmbeddingInputError(ValueError):
    """The request cannot be represented within the active model input bound."""


class EmbeddingCredentialMissingError(RuntimeError):
    """The active process lacks the credential needed by the backend."""


class EmbeddingResponseShapeError(ValueError):
    """Provider response items cannot be unambiguously associated with the request."""

logger = logging.getLogger(__name__)
_EMBEDDING_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fitcv-embedding")
_EMBEDDING_CAPACITY = threading.BoundedSemaphore(4)




def _normalize_summary_scalar(value: Any) -> str:
    """Collapse whitespace while preserving human-readable casing."""
    return normalize_text_scalar(value)


def _stable_sorted_unique_strings(values: list[Any]) -> list[str]:
    normalized_by_key: dict[str, str] = {}
    for value in values:
        normalized = _normalize_summary_scalar(value)
        if not normalized:
            continue
        normalized_by_key.setdefault(normalized.casefold(), normalized)
    return [
        normalized_by_key[key]
        for key in sorted(normalized_by_key)
    ]


def _preferred_skill_values(
    structured_jd: dict[str, Any],
    *,
    canonical_field: str,
    raw_field: str,
) -> list[str]:
    canonical_values = structured_jd.get(canonical_field) or []
    if canonical_values:
        return _stable_sorted_unique_strings(list(canonical_values))
    return _stable_sorted_unique_strings(list(structured_jd.get(raw_field) or []))


def _bounded_summary_values(
    structured_jd: dict[str, Any],
    *,
    canonical_field: str,
    raw_field: str,
) -> list[str]:
    values = structured_jd.get(canonical_field) or structured_jd.get(raw_field) or []
    return [
        value[:SHORTLIST_SUMMARY_MAX_ITEM_CHARS]
        for value in _stable_sorted_unique_strings(list(values))[:SHORTLIST_SUMMARY_MAX_ITEMS]
    ]


def build_job_summary_signature_payload(structured_jd: dict[str, Any]) -> dict[str, Any]:
    """Build the stable shortlist summary payload used for embedding reuse."""
    mandatory_qualification_fields = (
        "mandatory_clauses",
        "required_qualifications",
        "qualification_requirements",
        "qualifications",
        "education_requirements",
        "certification_requirements",
        "employment_constraints",
    )
    mandatory_values: list[Any] = []
    for field in mandatory_qualification_fields:
        value = structured_jd.get(field)
        mandatory_values.extend([value] if isinstance(value, str) else list(value or []))
    mandatory_qualifications = _stable_sorted_unique_strings(
        mandatory_values
    )
    payload = {
        "title": _normalize_summary_scalar(structured_jd.get("title") or structured_jd.get("job_title") or ""),
        "seniority": _normalize_summary_scalar(structured_jd.get("seniority") or ""),
        "years_experience_min": (
            _normalize_summary_scalar(structured_jd.get("years_experience_min"))
            if structured_jd.get("years_experience_min") is not None else ""
        ),
        "years_experience_max": (
            _normalize_summary_scalar(structured_jd.get("years_experience_max"))
            if structured_jd.get("years_experience_max") is not None else ""
        ),
        "mandatory_qualifications": mandatory_qualifications,
        "required_skills": _preferred_skill_values(
            structured_jd,
            canonical_field="required_skills_canonical",
            raw_field="required_skills",
        ),
        "preferred_skills": _preferred_skill_values(
            structured_jd,
            canonical_field="preferred_skills_canonical",
            raw_field="preferred_skills",
        ),
        "responsibilities": _stable_sorted_unique_strings(
            list(structured_jd.get("responsibilities_canonical") or structured_jd.get("responsibilities") or [])
        ),
        "location_type": _normalize_summary_scalar(structured_jd.get("location_type") or ""),
        "job_family": _normalize_summary_scalar(structured_jd.get("job_family") or ""),
        "tech_stack": _bounded_summary_values(
            structured_jd,
            canonical_field="tech_stack_canonical",
            raw_field="tech_stack",
        ),
    }
    return {
        key: value
        for key, value in payload.items()
        if value not in ("", [], None)
    }


def build_job_summary_signature_record(structured_jd: dict[str, Any]) -> dict[str, Any]:
    """Return the stable shortlist summary payload plus its hash signature."""
    payload = build_job_summary_signature_payload(structured_jd)
    payload_json, signature = hash_payload(payload)
    return {
        "payload": payload,
        "payload_json": payload_json,
        "signature": signature,
    }


def _semantic_alignment_config(config: dict[str, Any]) -> dict[str, Any]:
    normalized = normalize_embedding_config(config)
    return dict((normalized.get("evidence_retrieval") or {}).get("semantic_alignment") or {})


def get_embedding_backend(config: dict[str, Any]) -> str:
    backend = str(
        _semantic_alignment_config(config).get("embedding_backend")
        or "sqlite_deterministic_local"
    ).strip().lower()
    return backend if backend == "sqlite_deterministic_local" or backend in SEMANTIC_EMBEDDING_BACKENDS else "sqlite_deterministic_local"


def get_shortlist_embedding_model(config: dict[str, Any]) -> str:
    """Return the embedding model identifier used for shortlist job summaries."""
    return str(
        _semantic_alignment_config(config).get("model")
        or get_embedding_model(config)
        or SHORTLIST_DEFAULT_EMBEDDING_MODEL
    )


def get_embedding_model_revision(config: dict[str, Any], model_name: str | None = None) -> str | None:
    configured_model = str(model_name or get_shortlist_embedding_model(config))
    revision = _semantic_alignment_config(config).get("embedding_model_revision")
    if revision:
        return str(revision)
    if configured_model == DEFAULT_SENTENCE_TRANSFORMERS_MODEL:
        return DEFAULT_SENTENCE_TRANSFORMERS_REVISION
    return None


def get_embedding_preprocessing_version(config: dict[str, Any]) -> str:
    return str(
        _semantic_alignment_config(config).get("embedding_preprocessing_version")
        or DEFAULT_EMBEDDING_PREPROCESSING_VERSION
    )


def get_embedding_dimension(config: dict[str, Any], backend: str | None = None) -> int:
    selected_backend = backend or get_embedding_backend(config)
    if selected_backend == SENTENCE_TRANSFORMERS_BACKEND:
        return int(_semantic_alignment_config(config).get("embedding_dimension") or SENTENCE_TRANSFORMERS_DEFAULT_DIM)
    if selected_backend == GEMINI_EMBEDDING_BACKEND:
        return int(_semantic_alignment_config(config).get("embedding_dimension") or GEMINI_EMBEDDING_DIMENSION)
    return SQLITE_EMBED_DIM


def build_embedding_contract_fingerprint(
    config: dict[str, Any],
    *,
    configured_model: str | None = None,
    backend: str | None = None,
) -> dict[str, Any]:
    selected_backend = backend or get_embedding_backend(config)
    model_name = (
        DETERMINISTIC_EMBEDDING_MODEL
        if selected_backend not in SEMANTIC_EMBEDDING_BACKENDS
        else str(configured_model or get_shortlist_embedding_model(config))
    )
    payload = {
        "contract_version": EMBEDDING_CONTRACT_VERSION,
        "embedding_backend": selected_backend,
        "embedding_dimension": get_embedding_dimension(config, selected_backend),
        "embedding_model": model_name,
        "embedding_model_revision": get_embedding_model_revision(config, model_name),
        "local_model_identity": (
            _semantic_alignment_config(config).get("local_model_identity")
            if selected_backend == SENTENCE_TRANSFORMERS_BACKEND
            else None
        ),
        "embedding_preprocessing_version": get_embedding_preprocessing_version(config),
        "task_strategy": _semantic_alignment_config(config).get("task_strategy") or "symmetric_v1",
        "query_instruction": _semantic_alignment_config(config).get("query_instruction") or "",
        "document_instruction": _semantic_alignment_config(config).get("document_instruction") or "",
        "pooling": _semantic_alignment_config(config).get("pooling") or "model_default",
        "normalize_embeddings": bool(_semantic_alignment_config(config).get("normalize_embeddings", False)),
        "summary_schema_version": SHORTLIST_SUMMARY_SCHEMA_VERSION,
    }
    fingerprint = build_contract_fingerprint(payload)
    return {
        "payload": payload,
        "fingerprint": fingerprint,
    }


def build_embedding_request_identity(
    config: dict[str, Any],
    prepared_text: str,
    *,
    role: str,
    model_name: str | None = None,
) -> str:
    """Return the cache identity for one exact prepared embedding request."""
    contract = build_embedding_contract_fingerprint(config, configured_model=model_name)
    semantic = _semantic_alignment_config(config)
    role_key = "query_instruction" if role == "query" else "document_instruction"
    payload = {
        "vector_space_fingerprint": contract["fingerprint"],
        "role": role,
        "instruction": str(semantic.get(role_key) or ""),
        "prepared_text": " ".join(str(prepared_text).split()).strip(),
    }
    return hash_payload(payload)


def validate_embedding_vector(value: Any, *, expected_dimension: int | None = None) -> list[float] | None:
    """Validate numeric shape and usable norm at provider and cache boundaries."""
    if not isinstance(value, (list, tuple)) or not value:
        return None
    vector: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        number = float(item)
        if not math.isfinite(number):
            return None
        vector.append(number)
    if expected_dimension is not None and len(vector) != expected_dimension:
        return None
    norm_squared = sum(item * item for item in vector)
    if not math.isfinite(norm_squared) or norm_squared <= 0.0 or not math.isfinite(math.sqrt(norm_squared)):
        return None
    return vector


def prepare_embedding_input(
    text: str,
    config: dict[str, Any],
    *,
    model_name: str | None = None,
    request_deadline: float | None = None,
) -> dict[str, Any]:
    """Normalize text and verify it against the selected model's token limit."""
    normalized = prepare_embedding_request_text(text, config)
    original_normalized = " ".join(str(text).split()).strip()
    if not normalized:
        return {"text": "", "truncated": False, "failure_reason": "empty_input"}
    backend = get_embedding_backend(config)
    selected_model = str(model_name or get_shortlist_embedding_model(config))
    credential_options = {"allow_environment": False} if config.get("_embedding_credential_store_only") else {}
    try:
        if backend == GEMINI_EMBEDDING_BACKEND:
            deadline = (
                request_deadline if request_deadline is not None
                else time.monotonic() + _embedding_request_timeout(config)
            )
            count = _run_bounded_embedding_call(
                lambda: _count_gemini_input_tokens(normalized, selected_model, timeout_ms=_remaining_timeout_ms(deadline), **credential_options),
                deadline=deadline,
                cancellation_signal=config.get("_embedding_cancellation_event"),
            )
            maximum = GEMINI_EMBEDDING_MAX_INPUT_TOKENS
        elif backend == SENTENCE_TRANSFORMERS_BACKEND:
            count, maximum = _local_model_token_info(
                normalized,
                selected_model,
                get_embedding_model_revision(config, selected_model),
            )
        else:
            return {"text": normalized, "truncated": False, "original_chars": len(normalized), "prepared_chars": len(normalized)}
        removed_sections: list[str] = []
        if count > maximum and str(config.get("_embedding_input_kind") or "") == "job_summary":
            summary_payload = config.get("_job_summary_payload")
            if isinstance(summary_payload, dict):
                trimmed_source, removed_sections = _trim_optional_job_summary_sections(summary_payload)
            if removed_sections:
                normalized = (
                    trimmed_source
                    if config.get("_embedding_instruction_applied")
                    else prepare_embedding_request_text(trimmed_source, config)
                )
                if backend == GEMINI_EMBEDDING_BACKEND:
                    count = _run_bounded_embedding_call(
                        lambda: _count_gemini_input_tokens(normalized, selected_model, timeout_ms=_remaining_timeout_ms(deadline), **credential_options),
                        deadline=deadline,
                        cancellation_signal=config.get("_embedding_cancellation_event"),
                    )
                else:
                    count, maximum = _local_model_token_info(
                        normalized,
                        selected_model,
                        get_embedding_model_revision(config, selected_model),
                    )
    except Exception as exc:
        failure_reason, failure_scope = _classify_embedding_error(exc)
        if isinstance(exc, InterruptedError):
            failure_reason, failure_scope = "cancelled", "request"
        elif failure_reason == "provider_failure":
            failure_reason = "token_count_unavailable"
        return {
            "text": None,
            "truncated": False,
            "original_chars": len(normalized),
            "prepared_chars": 0,
            "failure_reason": failure_reason,
            "failure_scope": failure_scope,
            "failure_type": type(exc).__name__,
            **({"failure_detail_code": "embedding_credential_missing"} if isinstance(exc, EmbeddingCredentialMissingError) else {}),
        }
    if count > maximum:
        return {
            "text": None,
            "truncated": bool(removed_sections),
            "original_chars": len(original_normalized),
            "prepared_chars": len(normalized),
            "token_count": count,
            "max_tokens": maximum,
            "removed_summary_sections": removed_sections,
            "failure_reason": "input_exceeds_token_limit",
            "diagnostic": "lexical_fallback_input_preserved",
        }
    return {
        "text": normalized,
        "truncated": bool(removed_sections),
        "original_chars": len(original_normalized),
        "prepared_chars": len(normalized),
        "token_count": count,
        "max_tokens": maximum,
        "removed_summary_sections": removed_sections,
        "diagnostic": "model_token_limit_verified",
    }


def prepare_embedding_request_text(text: str, config: dict[str, Any]) -> str:
    """Normalize text and apply its configured role instruction once."""
    normalized = " ".join(str(text).split()).strip()
    if not normalized or config.get("_embedding_instruction_applied"):
        return normalized
    role = str(config.get("_embedding_request_role") or "").strip().casefold()
    if role not in {"query", "document"}:
        return normalized
    instruction_key = "query_instruction" if role == "query" else "document_instruction"
    instruction = " ".join(str(_semantic_alignment_config(config).get(instruction_key) or "").split()).strip()
    return f"{instruction} {normalized}".strip() if instruction else normalized


def _trim_optional_job_summary_sections(
    payload: dict[str, Any],
) -> tuple[str, list[str]]:
    optional_fields = (
        ("responsibilities", "Responsibilities"),
        ("preferred_skills", "Preferred skills"),
        ("location_type", "Location type"),
        ("job_family", "Job family"),
        ("tech_stack", "Technology"),
    )
    removed = [label for key, label in optional_fields if payload.get(key)]
    return _render_job_summary_text(payload, required_only=True), removed


def _local_model_token_info(text: str, model_name: str, revision: str | None) -> tuple[int, int]:
    model = _load_sentence_transformer_model(model_name, revision)
    tokenizer = getattr(model, "tokenizer", None)
    maximum = int(getattr(model, "max_seq_length", 0) or 0)
    if tokenizer is None or maximum <= 0:
        raise EmbeddingInputError("model tokenizer or token limit unavailable")
    return len(tokenizer.encode(text, add_special_tokens=True)), maximum


def _count_gemini_input_tokens(text: str, model_name: str, *, timeout_ms: int = 20_000, allow_environment: bool = True) -> int:
    """Use Gemini's model tokenizer so preparation matches provider tokenization."""
    from fitcv.embedding_credentials import resolve_gemini_embedding_credential

    api_key, _source = resolve_gemini_embedding_credential(allow_environment=allow_environment)
    if not api_key:
        raise EmbeddingCredentialMissingError("Embedding credential is required for token counting")
    response = _get_gemini_client(api_key).models.count_tokens(
        model=model_name, contents=text, config={"http_options": {"timeout": timeout_ms}},
    )
    count = getattr(response, "total_tokens", None)
    if not isinstance(count, int) or count < 0:
        raise EmbeddingInputError("Gemini token count unavailable")
    return count


def _is_retryable_embedding_error(error: Exception) -> bool:
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    if status in {408, 425, 429, 500, 502, 503, 504}:
        return True
    name = type(error).__name__.casefold()
    message = str(error).casefold()
    return isinstance(error, (TimeoutError, ConnectionError)) or any(
        marker in name or marker in message
        for marker in ("timeout", "temporarily unavailable", "rate limit", "resource exhausted", "connection reset")
    )


def _classify_embedding_error(error: Exception) -> tuple[str, str]:
    """Return a stable failure reason and scope for provider or preparation errors."""
    if isinstance(error, EmbeddingCredentialMissingError):
        return "credential_error", "backend"
    if isinstance(error, ImportError):
        return "configuration_error", "backend"
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    name = type(error).__name__.casefold()
    message = str(error).casefold()
    if status in {401, 403} or any(
        marker in name or marker in message
        for marker in (
            "unauthorized", "unauthenticated", "permission denied", "forbidden",
            "api key is required", "gemini_api_key is required",
        )
    ):
        return "credential_error", "backend"
    if any(
        marker in name or marker in message
        for marker in (
            "invalid model", "model not found", "unknown model", "invalid configuration",
            "unsupported model", "backend unavailable",
        )
    ):
        return "configuration_error", "backend"
    if isinstance(error, TimeoutError) or "timeout" in name or "timed out" in message:
        return "timeout", "request"
    if isinstance(error, ConnectionError) or any(
        marker in name or marker in message for marker in ("connection", "network", "temporarily unavailable")
    ):
        return "connection_error", "request"
    if status == 429 or any(marker in name or marker in message for marker in ("rate limit", "resource exhausted")):
        return "rate_limited", "request"
    return "provider_failure", "request"


def _embedding_failure_budget(config: dict[str, Any]) -> int:
    try:
        semantic = _semantic_alignment_config(config)
        return max(1, min(int(semantic.get("failure_budget", 3)), 20))
    except (TypeError, ValueError):
        return 3


def _embedding_retry_delay(error: Exception, attempt: int, maximum: float) -> float:
    retry_after = getattr(error, "retry_after", None)
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", {}) or {}
    if retry_after is None and hasattr(headers, "get"):
        retry_after = headers.get("Retry-After")
    try:
        delay = float(retry_after) if retry_after is not None else min(0.25 * (2 ** attempt), maximum)
    except (TypeError, ValueError):
        delay = min(0.25 * (2 ** attempt), maximum)
    return max(0.0, min(delay, maximum))


def _embedding_cancelled(signal: Any) -> bool:
    if signal is None:
        return False
    return bool(signal() if callable(signal) else signal.is_set())


def _wait_for_embedding_retry(delay: float, signal: Any, deadline: float) -> None:
    end = min(deadline, time.monotonic() + max(0.0, delay))
    while True:
        if _embedding_cancelled(signal):
            raise InterruptedError("embedding request cancelled")
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        if signal is not None and not callable(signal) and hasattr(signal, "wait"):
            if signal.wait(remaining):
                raise InterruptedError("embedding request cancelled")
            return
        time.sleep(min(0.1, remaining))


def _embedding_request_timeout(config: dict[str, Any]) -> float:
    try:
        return max(0.1, min(float(_semantic_alignment_config(config).get("request_timeout_seconds", 20.0)), 120.0))
    except (TypeError, ValueError):
        return 20.0


def _remaining_timeout_ms(deadline: float) -> int:
    remaining = deadline - time.monotonic()
    if remaining <= 0.0:
        raise TimeoutError("embedding request timed out")
    return max(1, int(remaining * 1000))


def _run_bounded_embedding_call(
    provider_call: Any,
    *,
    deadline: float,
    cancellation_signal: Any,
) -> Any:
    """Run provider/token-count work under the request deadline and capacity budget."""
    while True:
        if _embedding_cancelled(cancellation_signal):
            raise InterruptedError("embedding request cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("embedding request timed out")
        if _EMBEDDING_CAPACITY.acquire(timeout=min(0.1, remaining)):
            break

    try:
        if _embedding_cancelled(cancellation_signal):
            raise InterruptedError("embedding request cancelled")
        if deadline <= time.monotonic():
            raise TimeoutError("embedding request timed out")
        future = _EMBEDDING_EXECUTOR.submit(provider_call)
    except BaseException:
        _EMBEDDING_CAPACITY.release()
        raise
    future.add_done_callback(lambda _future: _EMBEDDING_CAPACITY.release())
    while True:
        if _embedding_cancelled(cancellation_signal):
            future.cancel()
            raise InterruptedError("embedding request cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            future.cancel()
            raise TimeoutError("embedding request timed out")
        try:
            result = future.result(timeout=min(0.1, remaining))
        except FutureTimeoutError:
            # Future.result uses the same exception type for a poll timeout
            # and for a TimeoutError raised by the provider itself.
            if not future.done():
                continue
            result = future.result()
        if _embedding_cancelled(cancellation_signal):
            raise InterruptedError("embedding request cancelled")
        return result


def build_embedding_backend_metadata(
    config: dict[str, Any],
    *,
    configured_model: str | None = None,
    backend: str | None = None,
) -> dict[str, Any]:
    contract = build_embedding_contract_fingerprint(
        config,
        configured_model=configured_model,
        backend=backend,
    )
    payload = contract["payload"]
    return {
        "backend_id": str(payload["embedding_backend"]),
        "configured_model": str(payload["embedding_model"]),
        "dimension": int(payload["embedding_dimension"]),
        "model_revision": payload["embedding_model_revision"],
        "preprocessing_version": str(payload["embedding_preprocessing_version"]),
        "contract_fingerprint": str(contract["fingerprint"]),
    }




# ── job summary text ──────────────────────────────────────────────────────────

def _render_job_summary_text(payload: dict[str, Any], *, required_only: bool = False) -> str:
    parts: list[str] = []

    def _append(label: str, value: str, *, required: bool = True) -> None:
        if value and (not required_only or required):
            parts.append(f"{label}: {value}")

    _append("Title", str(payload.get("title") or ""))
    _append("Required skills", ", ".join(payload.get("required_skills", []) or []))
    _append("Seniority", str(payload.get("seniority") or ""))
    minimum_years = payload.get("years_experience_min")
    maximum_years = payload.get("years_experience_max")
    _append("Minimum years of experience", "" if minimum_years is None else str(minimum_years))
    _append("Maximum years of experience", "" if maximum_years is None else str(maximum_years))
    _append("Mandatory qualifications", "; ".join(payload.get("mandatory_qualifications", []) or []))
    _append("Responsibilities", ", ".join(payload.get("responsibilities", []) or []), required=False)
    _append("Preferred skills", ", ".join(payload.get("preferred_skills", []) or []), required=False)
    _append("Location type", str(payload.get("location_type") or ""), required=False)
    _append("Job family", str(payload.get("job_family") or ""), required=False)
    _append("Technology", ", ".join(payload.get("tech_stack", []) or []), required=False)
    return "\n".join(parts)


def build_job_summary_text(structured_jd: dict[str, Any]) -> str:
    """Build a deterministic labelled-section string for embedding.

    Format (structured text gives better embedding quality than free join):

        Title: <title>
        Required skills: <comma-joined required_skills>
        Preferred skills: <comma-joined preferred_skills>
        Location type: <location_type>
        Seniority: <seniority>
        Job family: <job_family>

    All fields are optional; missing/empty fields are omitted from the output.
    """
    payload = build_job_summary_signature_payload(structured_jd)
    return _render_job_summary_text(payload)


# ── job summary chunk ─────────────────────────────────────────────────────────

def build_job_summary_chunk(structured_jd: dict[str, Any]) -> list[dict[str, Any]]:
    """Return a list containing exactly one job_summary chunk.

    v1 rule: always one chunk per job used for VECTOR_SEARCH shortlist ranking.
    Named build_job_summary_chunk (not chunk_jd_by_section) to clearly
    reflect the single-chunk v1 design. Multi-chunk expansion is reserved for v2.

    Shape: [{"chunk_type": "job_summary", "chunk_text": <labelled text>}]
    """
    return [{
        "chunk_type": JOB_SUMMARY_CHUNK_TYPE,
        "chunk_text": build_job_summary_text(structured_jd),
    }]


# ── candidate evidence chunks ─────────────────────────────────────────────────

def _project_chunk_text(proj: dict[str, Any]) -> str:
    skills = ", ".join(proj.get("skills", []) or [])
    return (
        f"Project: {proj.get('name', '')}\n"
        f"Skills: {skills}\n"
        f"Business value: {proj.get('business_value', '')}"
    ).strip()


def _bullet_chunk_text(exp: dict[str, Any], bullet: dict[str, Any]) -> str:
    skills = ", ".join(bullet.get("skills", []) or [])
    impact = bullet.get("measurable_impact", "")
    text = (
        f"Role: {exp.get('role', '')} at {exp.get('company', '')}\n"
        f"Achievement: {bullet.get('text', '')}\n"
        f"Skills: {skills}"
    )
    if impact:
        text += f"\nImpact: {impact}"
    return text.strip()


def _achievement_chunk_text(ach: dict[str, Any]) -> str:
    return (
        f"Achievement: {ach.get('text', '')}\n"
        f"Category: {ach.get('category', '')}"
    ).strip()


def build_candidate_chunks(profile: dict[str, Any]) -> list[dict[str, Any]]:
    """Build evidence chunks for candidate embedding.

    v1 granularity (explicit, not vague):
    - One chunk per project        (evidence_type = "project")
    - One chunk per experience bullet (evidence_type = "experience_bullet")
    - One chunk per achievement    (evidence_type = "achievement")

    Each chunk has this shape:
        {
            "evidence_id":   str,  # unique chunk ID (e.g. proj_1, exp_1_bullet_0)
            "source_ref_id": str,  # originating YAML ID (exp_id/proj_id/ach_id)
            "evidence_type": str,  # project | experience_bullet | achievement
            "chunk_text":    str,  # human-readable text for embedding
        }
    """
    chunks: list[dict[str, Any]] = []

    # ── projects: one chunk each ──────────────────────────────────────────────
    for proj in profile.get("projects", []):
        proj_id = str(proj.get("id", ""))
        chunks.append({
            "evidence_id":   proj_id,
            "source_ref_id": proj_id,
            "evidence_type": "project",
            "chunk_text":    _project_chunk_text(proj),
        })

    # ── experience bullets: one chunk per bullet ──────────────────────────────
    for exp in profile.get("experiences", []):
        exp_id = str(exp.get("id", ""))
        for idx, bullet in enumerate(exp.get("bullets", [])):
            chunks.append({
                "evidence_id":   f"{exp_id}_bullet_{idx}",
                "source_ref_id": exp_id,
                "evidence_type": "experience_bullet",
                "chunk_text":    _bullet_chunk_text(exp, bullet),
            })

    # ── achievements: one chunk each ──────────────────────────────────────────
    for ach in profile.get("achievements", []):
        ach_id = str(ach.get("id", ""))
        chunks.append({
            "evidence_id":   ach_id,
            "source_ref_id": ach_id,
            "evidence_type": "achievement",
            "chunk_text":    _achievement_chunk_text(ach),
        })

    return chunks


# ── integration: local embedding ─────────────────────────────────────────────

def _deterministic_local_embedding(text: str) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    values: list[float] = []
    for idx in range(SQLITE_EMBED_DIM):
        b = digest[idx % len(digest)]
        values.append((float(b) / 127.5) - 1.0)
    return values


def get_embedding_failure_policy(config: dict[str, Any]) -> str:
    policy = str(config.get("embedding_failure_policy") or EMBEDDING_FAILURE_POLICY_DEFAULT).strip().lower()
    if policy == EMBEDDING_FAILURE_POLICY_RAISE:
        return EMBEDDING_FAILURE_POLICY_RAISE
    return EMBEDDING_FAILURE_POLICY_DEFAULT


@lru_cache(maxsize=4)
def _load_sentence_transformer_model(model_name: str, revision: str | None) -> Any:
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(
        model_name,
        revision=revision,
        device="cpu",
        trust_remote_code=False,
        local_files_only=True,
    )


def _sentence_transformer_embedding(text: str, model_name: str, revision: str | None) -> list[float]:
    model = _load_sentence_transformer_model(model_name, revision)
    tokenizer = getattr(model, "tokenizer", None)
    maximum_tokens = getattr(model, "max_seq_length", None)
    if tokenizer is not None and maximum_tokens is not None:
        token_ids = tokenizer.encode(" ".join(text.split()).strip(), add_special_tokens=True)
        if len(token_ids) > int(maximum_tokens):
            raise EmbeddingInputError("input exceeds model token limit")
    encoded = model.encode(
        [" ".join(text.split()).strip()],
        convert_to_numpy=True,
        normalize_embeddings=False,
        show_progress_bar=False,
    )
    if len(encoded) != 1:
        raise EmbeddingResponseShapeError("sentence-transformers returned an ambiguous vector count")
    row = encoded[0]
    values = row.tolist() if hasattr(row, "tolist") else row
    return [float(value) for value in values]


@lru_cache(maxsize=8)
def _get_gemini_client(api_key: str) -> Any:
    """Build and reuse a Google GenAI client for this process and API key."""
    from google import genai
    from google.genai import types

    return genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=20_000))


def _gemini_embedding(
    text: str,
    model_name: str,
    dimension: int,
    *,
    task_type: str | None = None,
    timeout_ms: int = 20_000,
    allow_environment: bool = True,
) -> list[float]:
    from fitcv.embedding_credentials import resolve_gemini_embedding_credential

    api_key, _source = resolve_gemini_embedding_credential(allow_environment=allow_environment)
    if not api_key:
        raise EmbeddingCredentialMissingError("Embedding credential is required for the Google Gemini embedding backend")
    request_config: dict[str, Any] = {
        "output_dimensionality": dimension,
        "http_options": {"timeout": timeout_ms},
    }
    if task_type:
        request_config["task_type"] = task_type
    response = _get_gemini_client(api_key).models.embed_content(
        model=model_name,
        contents=" ".join(text.split()).strip(),
        config=request_config,
    )
    embeddings = getattr(response, "embeddings", None) or []
    if len(embeddings) != 1:
        raise EmbeddingResponseShapeError("Gemini returned an ambiguous vector count")
    values = getattr(embeddings[0], "values", None)
    if values is None:
        raise ValueError("Gemini embedding response did not contain vector values")
    return [float(value) for value in values]


def generate_embedding(
    text: str,
    config: dict[str, Any],
    *,
    model_name: str | None = None,
) -> list[float]:
    result = generate_embedding_with_metadata(text, config, model_name=model_name)
    vector = result.get("embedding")
    if not isinstance(vector, list):
        raise RuntimeError(f"embedding unavailable: {result.get('failure_reason') or 'provider_failure'}")
    return list(vector)


def generate_embedding_with_metadata(
    text: str,
    config: dict[str, Any],
    *,
    model_name: str | None = None,
) -> dict[str, Any]:
    backend = get_embedding_backend(config)
    selected_model = str(model_name or get_shortlist_embedding_model(config))
    cancellation_signal = config.get("_embedding_cancellation_event")
    if _embedding_cancelled(cancellation_signal):
        return {
            "embedding": None,
            **build_embedding_backend_metadata(config, configured_model=selected_model, backend=backend),
            "available": False,
            "failure_reason": "cancelled",
            "failure_scope": "request",
            "input_diagnostics": {"text": None, "failure_reason": "cancelled_before_preparation"},
        }
    semantic = _semantic_alignment_config(config)
    deadline = time.monotonic() + _embedding_request_timeout(config)
    preparation = prepare_embedding_input(
        text,
        config,
        model_name=selected_model,
        request_deadline=deadline,
    )
    normalized_text = preparation.get("text")
    if backend not in SEMANTIC_EMBEDDING_BACKENDS:
        return _deterministic_embedding_result(str(normalized_text or ""), config, backend=backend)
    if not normalized_text:
        return {
            "embedding": None,
            **build_embedding_backend_metadata(config, backend=backend),
            "available": False,
            "failure_reason": str(preparation.get("failure_reason") or "empty_input"),
            "failure_scope": str(preparation.get("failure_scope") or "input"),
            **({"failure_detail_code": preparation["failure_detail_code"]} if preparation.get("failure_detail_code") else {}),
            "input_diagnostics": preparation,
        }
    revision = get_embedding_model_revision(config, selected_model)
    try:
        retry_limit = max(0, min(int(semantic.get("max_retries", 1)), 4))
        retry_delay_max = max(0.0, min(float(semantic.get("max_retry_delay_seconds", 2.0)), 10.0))
        cancellation_event = config.get("_embedding_cancellation_event")
        if backend == GEMINI_EMBEDDING_BACKEND:
            task_type = None
            if str(semantic.get("task_strategy") or "") == "asymmetric_retrieval_v1":
                task_type = "RETRIEVAL_QUERY" if config.get("_embedding_request_role") == "query" else "RETRIEVAL_DOCUMENT"
            provider_call = lambda: _gemini_embedding(
                normalized_text,
                selected_model,
                get_embedding_dimension(config, backend),
                task_type=task_type,
                timeout_ms=_remaining_timeout_ms(deadline),
                **({"allow_environment": False} if config.get("_embedding_credential_store_only") else {}),
            )
        else:
            provider_call = lambda: _sentence_transformer_embedding(normalized_text, selected_model, revision)
        attempt = 0
        while True:
            try:
                vector = _run_bounded_embedding_call(
                    provider_call,
                    deadline=deadline,
                    cancellation_signal=cancellation_event,
                )
                break
            except Exception as request_error:
                if attempt >= retry_limit or not _is_retryable_embedding_error(request_error):
                    raise
                delay = _embedding_retry_delay(request_error, attempt, retry_delay_max)
                _wait_for_embedding_retry(delay, cancellation_event, deadline)
                attempt += 1
        expected_dimension = get_embedding_dimension(config, backend)
        validated = validate_embedding_vector(vector, expected_dimension=expected_dimension)
        if validated is None:
            return {
                "embedding": None,
                **build_embedding_backend_metadata(config, configured_model=selected_model, backend=backend),
                "available": False,
                "failure_reason": "invalid_provider_vector",
                "failure_scope": "item",
            }
        if bool(semantic.get("normalize_embeddings", False)):
            norm = math.sqrt(sum(value * value for value in validated))
            validated = [value / norm for value in validated]
        return {
            "embedding": validated,
            "available": True,
            "input_diagnostics": preparation,
            **build_embedding_backend_metadata(
                config,
                configured_model=selected_model,
                backend=backend,
            ),
        }
    except EmbeddingResponseShapeError as exc:
        return {
            "embedding": None,
            **build_embedding_backend_metadata(config, configured_model=selected_model, backend=backend),
            "available": False,
            "failure_reason": "ambiguous_embedding_response",
            "failure_scope": "item",
            "input_diagnostics": {**preparation, "failure_detail": str(exc)},
        }
    except EmbeddingInputError as exc:
        return {
            "embedding": None,
            **build_embedding_backend_metadata(config, configured_model=selected_model, backend=backend),
            "available": False,
            "failure_reason": "model_input_limit",
            "failure_scope": "input",
            "input_diagnostics": {**preparation, "failure_detail": str(exc)},
        }
    except Exception as exc:
        logger.warning(
            "%s embedding backend unavailable; semantic retrieval is unavailable (failure_type=%s)",
            backend,
            type(exc).__name__,
        )
        failure_reason, failure_scope = _classify_embedding_error(exc)
        if isinstance(exc, InterruptedError):
            failure_reason, failure_scope = "cancelled", "request"
        return {
            "embedding": None,
            **build_embedding_backend_metadata(config, configured_model=selected_model, backend=backend),
            "available": False,
            "failure_reason": failure_reason,
            "failure_scope": failure_scope,
            **({"failure_detail_code": "embedding_credential_missing"} if isinstance(exc, EmbeddingCredentialMissingError) else {}),
            "input_diagnostics": preparation,
        }


def _deterministic_embedding_result(
    text: str,
    config: dict[str, Any],
    *,
    backend: str = "sqlite_deterministic_local",
) -> dict[str, Any]:
    vector = _deterministic_local_embedding(text)
    return {
        "embedding": vector,
        **build_embedding_backend_metadata(
            config,
            configured_model=DETERMINISTIC_EMBEDDING_MODEL,
            backend=backend,
        ),
    }




def _ensure_sqlite_embedding_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS job_embeddings (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          job_url TEXT NOT NULL,
          chunk_type TEXT NOT NULL,
          chunk_text TEXT NOT NULL,
          embedding_json TEXT NOT NULL,
          created_at TEXT NOT NULL,
          embedding_input_signature TEXT,
          embedding_contract_fingerprint TEXT,
          embedding_input_signature_payload_json TEXT
        )
        """
    )
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(job_embeddings)").fetchall()}
    for name, definition in (
        ("embedding_input_signature", "TEXT"),
        ("embedding_contract_fingerprint", "TEXT"),
        ("embedding_input_signature_payload_json", "TEXT"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE job_embeddings ADD COLUMN {name} {definition}")
    conn.execute(
        "DELETE FROM job_embeddings WHERE embedding_input_signature IS NOT NULL AND embedding_contract_fingerprint IS NOT NULL AND id NOT IN (SELECT MAX(id) FROM job_embeddings WHERE embedding_input_signature IS NOT NULL AND embedding_contract_fingerprint IS NOT NULL GROUP BY job_url, chunk_type, embedding_input_signature, embedding_contract_fingerprint)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_job_embeddings_contract ON job_embeddings(job_url, chunk_type, embedding_input_signature, embedding_contract_fingerprint)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS candidate_embeddings (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          evidence_id TEXT NOT NULL,
          source_ref_id TEXT NOT NULL,
          evidence_type TEXT NOT NULL,
          chunk_text TEXT NOT NULL,
          embedding_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_embeddings_job_url_created ON job_embeddings(job_url, created_at DESC)")


# ── integration: batch embed + store jobs ─────────────────────────────────────

def embed_and_store_jobs(
    structured_jobs: list[dict[str, Any]],
    config: dict[str, Any],
) -> int:
    """Embed each job summary and store rows in local sqlite table."""
    if not structured_jobs:
        return 0
    if str(config.get("retrieval_strategy") or "").strip() == "lexical_v1":
        for job in structured_jobs:
            job["embedding_reuse_status"] = "not_applicable_lexical"
        return 0
    now = datetime.now(tz=timezone.utc).isoformat()
    embedding_contract = build_embedding_contract_fingerprint(config)
    rows: list[dict[str, Any]] = []
    contract_fingerprint = embedding_contract["fingerprint"]
    configured_backend = get_embedding_backend(config)
    backend_failed = False
    backend_failure_count = 0
    failure_budget = _embedding_failure_budget(config)
    prepared_jobs: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for job in structured_jobs:
        signature_record = build_job_summary_signature_record(job)
        job["embedding_input_signature"] = signature_record["signature"]
        job["embedding_contract_fingerprint"] = contract_fingerprint
        prepared_jobs.append((job, signature_record, build_job_summary_chunk(job)[0]))
    current_keys = [
        (str(job.get("job_url") or ""), chunk["chunk_type"], signature_record["signature"], contract_fingerprint)
        for job, signature_record, chunk in prepared_jobs
    ]
    with sqlite_connection(sqlite_path(), timeout=30) as conn:
        configure_sqlite_connection(conn)
        _ensure_sqlite_embedding_tables(conn)
        existing: set[tuple[str, str, str, str]] = set()
        for start in range(0, len(current_keys), EMBEDDING_CACHE_LOOKUP_CHUNK_SIZE):
            key_chunk = current_keys[start : start + EMBEDDING_CACHE_LOOKUP_CHUNK_SIZE]
            for row in conn.execute(
                "SELECT job_url, chunk_type, embedding_input_signature, embedding_contract_fingerprint, embedding_json "
                "FROM job_embeddings WHERE (job_url, chunk_type, embedding_input_signature, embedding_contract_fingerprint) "
                f"IN ({','.join(['(?, ?, ?, ?)'] * len(key_chunk))})",
                [value for key in key_chunk for value in key],
            ):
                key = (str(row[0]), str(row[1]), str(row[2]), str(row[3]))
                try:
                    cached_vector = json.loads(row[4])
                except (TypeError, ValueError):
                    cached_vector = None
                if validate_embedding_vector(
                    cached_vector,
                    expected_dimension=get_embedding_dimension(config),
                ) is not None:
                    existing.add(key)
                else:
                    conn.execute(
                        "DELETE FROM job_embeddings WHERE job_url=? AND chunk_type=? "
                        "AND embedding_input_signature=? AND embedding_contract_fingerprint=?",
                        key,
                    )
    progress = config.get("_shortlist_progress")
    for processed, (job, signature_record, chunk) in enumerate(prepared_jobs):
        if isinstance(progress, ShortlistProgress):
            progress.processed = processed
        if _embedding_cancelled(config.get("_embedding_cancellation_event")):
            break
        key = (str(job.get("job_url") or ""), chunk["chunk_type"], signature_record["signature"], contract_fingerprint)
        if key in existing:
            job["embedding_reuse_status"] = REUSED_CACHED_EMBEDDING_STATUS
            if isinstance(progress, ShortlistProgress):
                progress.reused += 1
            continue
        if backend_failed and configured_backend in SEMANTIC_EMBEDDING_BACKENDS:
            continue
        document_config = {
            **config,
            "_embedding_request_role": "document",
            "_embedding_input_kind": "job_summary" if chunk.get("chunk_type") == JOB_SUMMARY_CHUNK_TYPE else "evidence",
            "_job_summary_payload": signature_record["payload"] if chunk.get("chunk_type") == JOB_SUMMARY_CHUNK_TYPE else None,
        }
        with shortlist_embedding_activity(document_config):
            embedding_result = generate_embedding_with_metadata(chunk["chunk_text"], document_config)
        if not isinstance(embedding_result.get("embedding"), list):
            failure_scope = str(embedding_result.get("failure_scope") or "item")
            if failure_scope == "backend":
                backend_failed = True
            elif failure_scope == "request":
                backend_failure_count += 1
                if (
                    embedding_result.get("failure_reason") == "cancelled"
                    or backend_failure_count >= failure_budget
                ):
                    backend_failed = True
            continue
        vector = list(embedding_result["embedding"])
        actual_contract_fingerprint = str(embedding_result["contract_fingerprint"])
        job["embedding_contract_fingerprint"] = actual_contract_fingerprint
        job["embedding_reuse_status"] = FRESH_EMBEDDING_STATUS
        if isinstance(progress, ShortlistProgress):
            progress.fresh += 1
        rows.append(
            {
                "job_url": str(job.get("job_url") or ""),
                "chunk_type": chunk["chunk_type"],
                "chunk_text": chunk["chunk_text"],
                "embedding_json": json.dumps(vector),
                "created_at": now,
                "embedding_input_signature": signature_record["signature"],
                "embedding_contract_fingerprint": actual_contract_fingerprint,
                "embedding_input_signature_payload_json": signature_record["payload_json"],
            }
        )

    else:
        if isinstance(progress, ShortlistProgress):
            progress.processed = len(prepared_jobs)

    def _write_job_embeddings() -> None:
        with sqlite_connection(sqlite_path(), timeout=30) as conn:
            configure_sqlite_connection(conn)
            # The cache-lookup connection above has already created the schema,
            # repaired legacy duplicates, and committed the unique index. Avoid
            # repeating those checks after provider inference has completed.
            conn.executemany(
                """
                INSERT INTO job_embeddings(
                  job_url, chunk_type, chunk_text, embedding_json, created_at,
                  embedding_input_signature, embedding_contract_fingerprint, embedding_input_signature_payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_url, chunk_type, embedding_input_signature, embedding_contract_fingerprint) DO NOTHING
                """,
                [
                    (
                        row["job_url"],
                        row["chunk_type"],
                        row["chunk_text"],
                        row["embedding_json"],
                        row["created_at"],
                        row["embedding_input_signature"],
                        row["embedding_contract_fingerprint"],
                        row["embedding_input_signature_payload_json"],
                    )
                    for row in rows
                ],
            )
            conn.commit()

    if rows:
        run_sqlite_io_retry(_write_job_embeddings)
    return len(rows)


def embed_shadow_evaluation_pool(
    prepared_jobs: list[dict[str, Any]],
    evaluation_pool: list[dict[str, Any]],
    config: dict[str, Any],
    embed_jobs_fn: Any,
) -> None:
    """Reuse prepared metadata for unchanged jobs and embed only shadow-only rows."""
    prepared_by_url = {
        str(job.get("job_url") or ""): job
        for job in prepared_jobs
        if job.get("job_url")
    }
    metadata_fields = (
        "embedding_input_signature",
        "embedding_contract_fingerprint",
        "embedding_reuse_status",
    )
    pending: list[dict[str, Any]] = []
    for job in evaluation_pool:
        source = prepared_by_url.get(str(job.get("job_url") or ""))
        signature = build_job_summary_signature_record(job)["signature"]
        if (
            source is not None
            and source.get("embedding_input_signature") == signature
            and source.get("embedding_contract_fingerprint")
        ):
            for field in metadata_fields:
                if field in source:
                    job[field] = source[field]
        else:
            pending.append(job)
    if pending:
        embed_jobs_fn(pending, config)


# ── integration: batch embed + store candidate ────────────────────────────────

def embed_and_store_candidate(
    profile: dict[str, Any],
    config: dict[str, Any],
) -> int:
    """Embed candidate evidence chunks and store rows in local sqlite table."""
    now = datetime.now(tz=timezone.utc).isoformat()
    candidate_chunks = build_candidate_chunks(profile)
    rows = []
    configured_backend = get_embedding_backend(config)
    backend_failed = False
    backend_failure_count = 0
    failure_budget = _embedding_failure_budget(config)
    for chunk in candidate_chunks:
        if backend_failed and configured_backend in SEMANTIC_EMBEDDING_BACKENDS:
            continue
        document_config = {**config, "_embedding_request_role": "document"}
        embedding_result = generate_embedding_with_metadata(chunk["chunk_text"], document_config)
        if not isinstance(embedding_result.get("embedding"), list):
            failure_scope = str(embedding_result.get("failure_scope") or "item")
            if failure_scope == "backend":
                backend_failed = True
            elif failure_scope == "request":
                backend_failure_count += 1
                if (
                    embedding_result.get("failure_reason") == "cancelled"
                    or backend_failure_count >= failure_budget
                ):
                    backend_failed = True
            continue
        vector = list(embedding_result["embedding"])
        rows.append(
            (
                chunk["evidence_id"],
                chunk["source_ref_id"],
                chunk["evidence_type"],
                chunk["chunk_text"],
                json.dumps(vector),
                now,
            )
        )

    def _write_candidate_embeddings() -> None:
        with sqlite_connection(sqlite_path(), timeout=30) as conn:
            configure_sqlite_connection(conn)
            _ensure_sqlite_embedding_tables(conn)
            conn.executemany(
                """
                INSERT INTO candidate_embeddings(
                  evidence_id, source_ref_id, evidence_type, chunk_text, embedding_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()

    run_sqlite_io_retry(_write_candidate_embeddings)
    return len(rows)
