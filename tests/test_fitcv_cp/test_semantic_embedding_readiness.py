from __future__ import annotations

import json

from fitcv_cp.semantic_embedding_readiness import build_semantic_embedding_readiness


def _settings() -> dict[str, object]:
    return {
        "evidence_retrieval.semantic_alignment.embedding_backend": "sentence_transformers",
        "evidence_retrieval.semantic_alignment.model": "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        "evidence_retrieval.semantic_alignment.embedding_dimension": 384,
    }


def test_offline_readiness_reports_missing_local_files_without_fallback(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "empty-cache"))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.delenv("TRANSFORMERS_CACHE", raising=False)
    monkeypatch.delenv("HUGGINGFACE_HUB_CACHE", raising=False)

    payload = build_semantic_embedding_readiness(_settings())

    assert payload["mode"] == "offline"
    assert payload["local_files_available"] is False
    assert payload["model_loading_verified"] is False
    assert payload["ready"] is False
    assert payload["degradation_reason"] == "offline_embedding_model_missing"
    assert "will not download" in payload["detail"]
    assert "online embedding provider" in payload["detail"]
    assert "embedding execution" in payload["offline_scope_notice"]


def test_offline_readiness_distinguishes_files_present_from_verified_loading(
    tmp_path, monkeypatch
) -> None:
    cache = tmp_path / "hub"
    snapshot = (
        cache
        / "models--sentence-transformers--paraphrase-multilingual-MiniLM-L12-v2"
        / "snapshots"
        / "local-revision"
    )
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}", encoding="utf-8")
    (snapshot / "model.safetensors").write_bytes(b"weights")
    monkeypatch.setenv("HF_HUB_CACHE", str(cache))
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.delenv("TRANSFORMERS_CACHE", raising=False)
    monkeypatch.delenv("HUGGINGFACE_HUB_CACHE", raising=False)

    payload = build_semantic_embedding_readiness(_settings())

    assert payload["local_files_available"] is True
    assert payload["model_loading_verified"] is False
    assert payload["ready"] is False
    assert payload["status_label"] == "Local Files Present · Loading Unverified"


def test_online_readiness_redacts_configured_credential(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "backend-test-only")
    monkeypatch.setattr("fitcv_cp.local_credentials.get_credential", lambda _: "secret-embedding-key-should-never-leak")
    settings = {
        "evidence_retrieval.semantic_alignment.embedding_backend": "google_gemini",
        "evidence_retrieval.semantic_alignment.model": "gemini-embedding-001",
        "evidence_retrieval.semantic_alignment.embedding_dimension": 768,
    }

    payload = build_semantic_embedding_readiness(settings)
    serialized = json.dumps(payload)

    assert payload["credential_configured"] is True
    assert payload["credential_verified"] is False
    assert payload["ready"] is False
    assert payload["status_label"] == "Credential Configured · Unverified"
    assert "secret-embedding-key-should-never-leak" not in serialized
    assert "backend-test-only" not in serialized
    monkeypatch.setattr("fitcv_cp.local_credentials.get_credential", lambda _: "")
    missing = build_semantic_embedding_readiness(settings)
    assert not missing["credential_configured"]
    assert missing["degradation_reason"] == "embedding_credential_missing"
