"""Credential-safe, non-invasive readiness for semantic embeddings."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


ONLINE_EMBEDDING_CONFIGURATION = ("google_gemini", "gemini-embedding-001", 768)
OFFLINE_EMBEDDING_CONFIGURATION = (
    "sentence_transformers",
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
    384,
)
TEST_ONLY_EMBEDDING_CONFIGURATION = ("sqlite_deterministic_local", "hash-v1", 256)
SUPPORTED_SEMANTIC_EMBEDDING_CONFIGURATIONS = frozenset(
    {ONLINE_EMBEDDING_CONFIGURATION, OFFLINE_EMBEDDING_CONFIGURATION}
)
_OFFLINE_SCOPE_NOTICE = (
    "Offline mode applies only to embedding execution. Other pipeline stages may still use remote services."
)


def _local_model_files_available(model: str) -> bool:
    """Inspect cached model files without loading a model or accessing the network."""
    explicit_path = Path(model).expanduser()
    if explicit_path.is_dir():
        return _has_model_files(explicit_path)

    repository_dir = f"models--{model.replace('/', '--')}"
    cache_roots: set[Path] = set()
    for env_key in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "TRANSFORMERS_CACHE"):
        value = str(os.environ.get(env_key) or "").strip()
        if value:
            cache_roots.add(Path(value).expanduser())
    hf_home = str(os.environ.get("HF_HOME") or "").strip()
    if hf_home:
        cache_roots.add(Path(hf_home).expanduser() / "hub")
    cache_roots.add(Path.home() / ".cache" / "huggingface" / "hub")

    for cache_root in cache_roots:
        snapshots = cache_root / repository_dir / "snapshots"
        try:
            candidates = snapshots.iterdir()
            for snapshot in candidates:
                if snapshot.is_dir() and _has_model_files(snapshot):
                    return True
        except OSError:
            continue
    return False


def _has_model_files(path: Path) -> bool:
    try:
        has_config = (path / "config.json").is_file()
        has_weights = any(
            (path / name).is_file()
            for name in (
                "model.safetensors",
                "model.safetensors.index.json",
                "pytorch_model.bin",
                "pytorch_model.bin.index.json",
                "model.onnx",
                "tf_model.h5",
            )
        )
        has_weights = has_weights or any(path.glob("model-*.safetensors")) or any(
            path.glob("pytorch_model-*.bin")
        )
        return has_config and has_weights
    except OSError:
        return False


def _apply_last_test(
    payload: dict[str, Any], settings: dict[str, Any],
    verification: dict[str, Any] | None, credential_revision: str | None,
) -> None:
    from fitcv_cp.embedding_verification import embedding_contract

    if (
        not verification
        or settings.get("evidence_retrieval.semantic_alignment.enabled") is False
        or verification.get("contract") != embedding_contract(settings)
        or verification.get("credential_revision") != credential_revision
        or not isinstance(verification.get("verified"), bool)
        or not isinstance(verification.get("tested_at"), str)
        or not verification["tested_at"]
        or payload.get("degradation_reason")
        or (payload.get("mode") == "online" and not credential_revision)
    ):
        return
    passed = verification["verified"]
    payload.update(
        last_test_status="passed" if passed else "failed",
        last_test_at=verification["tested_at"],
        ready=passed,
        status_label="Last Test Passed" if passed else "Last Test Failed",
        detail=(
            "The last explicit test verified this saved configuration and vector dimension. Current availability is not checked automatically."
            if passed else
            f"{verification.get('detail') or 'The last embedding test failed.'} Retry the saved configuration test to verify current availability."
        ),
    )
    if payload["mode"] == "online":
        payload["credential_verified"] = passed
    else:
        payload["model_loading_verified"] = passed


def build_semantic_embedding_readiness(
    settings: dict[str, Any], *, verification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Describe embedding readiness without provider calls, model loads, or secrets."""
    backend = str(settings.get("evidence_retrieval.semantic_alignment.embedding_backend") or "google_gemini")
    model = str(settings.get("evidence_retrieval.semantic_alignment.model") or "gemini-embedding-001")
    raw_dimension = settings.get("evidence_retrieval.semantic_alignment.embedding_dimension", 768)
    try:
        dimension = int(raw_dimension)
    except (TypeError, ValueError):
        dimension = None

    combination = (backend, model, dimension)
    compatible = combination in SUPPORTED_SEMANTIC_EMBEDDING_CONFIGURATIONS
    mode = "online" if backend == ONLINE_EMBEDDING_CONFIGURATION[0] else (
        "offline" if backend == OFFLINE_EMBEDDING_CONFIGURATION[0] else (
            "test_only" if combination == TEST_ONLY_EMBEDDING_CONFIGURATION else "unknown"
        )
    )
    payload: dict[str, Any] = {
        "mode": mode,
        "backend": backend,
        "model": model,
        "dimension": dimension,
        "ready": False,
        "last_test_status": None,
        "last_test_at": None,
        "status_label": "Incompatible Configuration" if not compatible else "Readiness Unverified",
        "detail": "Embedding mode, backend, model, and dimension do not form a supported combination. Embedding comparisons degrade to lexical retrieval.",
        "degradation_reason": "incompatible_embedding_configuration" if not compatible else None,
        "offline_scope_notice": _OFFLINE_SCOPE_NOTICE if mode == "offline" else None,
    }
    if not compatible:
        return payload

    if mode == "online":
        from fitcv.embedding_credentials import resolve_gemini_embedding_credential

        secret, credential_source = resolve_gemini_embedding_credential(allow_environment=False)
        configured = bool(secret)
        payload.update(
            credential_configured=configured,
            credential_source=credential_source,
            credential_verified=False,
            local_files_available=None,
            model_loading_verified=None,
            status_label="Credential Configured · Unverified" if configured else "Credential Not Configured",
            detail=(
                "Embedding credentials are configured, but provider connectivity was not checked."
                if configured
                else "Embedding credentials are not configured. Embedding comparisons degrade to lexical retrieval."
            ),
            degradation_reason=None if configured else "embedding_credential_missing",
        )
        if configured and verification:
            from fitcv_cp.embedding_verification import credential_revision, embedding_contract

            if (
                settings.get("evidence_retrieval.semantic_alignment.enabled") is not False
                and verification.get("contract") == embedding_contract(settings)
            ):
                _apply_last_test(payload, settings, verification, credential_revision(secret))
    elif mode == "offline":
        files_available = _local_model_files_available(model)
        payload.update(
            credential_configured=None,
            credential_verified=None,
            local_files_available=files_available,
            model_loading_verified=False,
            status_label=(
                "Local Files Present · Loading Unverified"
                if files_available
                else "Local Model Files Missing"
            ),
            detail=(
                "Local model files are present. Model loading has not been verified; offline mode will not download files or contact an online embedding provider."
                if files_available
                else "Local model files are missing. Offline mode will not download files or contact an online embedding provider; embedding comparisons degrade to lexical retrieval."
            ),
            degradation_reason=None if files_available else "offline_embedding_model_missing",
        )
        if files_available:
            _apply_last_test(payload, settings, verification, None)
    else:
        payload.update(
            credential_configured=None,
            credential_verified=None,
            local_files_available=None,
            model_loading_verified=False,
            status_label="Test-Only Deterministic Backend",
            detail="The deterministic embedding backend is test-only and does not provide semantic model readiness.",
            degradation_reason="test_only_embedding_backend",
        )
    return payload
