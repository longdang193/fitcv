"""Safe explicit verification of the currently saved embedding configuration."""
from __future__ import annotations

from typing import Any

from fitcv.embeddings import generate_embedding_with_metadata, validate_embedding_vector
from fitcv_cp.semantic_embedding_readiness import build_semantic_embedding_readiness


def test_saved_embedding_connection(settings: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    readiness = build_semantic_embedding_readiness(settings)
    if settings.get("evidence_retrieval.semantic_alignment.enabled") is False:
        return {"verified": False, "detail": "Enable semantic alignment and save before testing."}
    if readiness.get("degradation_reason"):
        return {"verified": False, "detail": readiness["detail"]}
    # Exercise the actual runtime embedding operation, not a chat-model test.
    # Never submit the candidate profile or job data for a configuration probe.
    reason = "provider_failure"
    try:
        result = generate_embedding_with_metadata(
            "FitCV embedding configuration test.", {**config, "_embedding_credential_store_only": True}
        )
        verified = bool(result.get("available")) and validate_embedding_vector(
            result.get("embedding"), expected_dimension=readiness["dimension"]
        ) is not None
        reason = str(result.get("failure_reason") or "invalid_provider_vector")
    except Exception:
        verified = False
    if verified:
        return {"verified": True, "detail": "Embedding test succeeded with the configured model and dimension."}
    # Only use known failure codes, never raw provider response messages.
    details = {
        "credential_error": "Credential rejected or unavailable. Check the embedding API key and provider access.",
        "configuration_error": "Embedding backend or model configuration is unavailable.",
        "timeout": "Embedding request timed out. Check connectivity and retry.",
        "connection_error": "Embedding provider connection failed. Check connectivity and retry.",
        "rate_limited": "Embedding provider rate limit reached. Retry later.",
        "invalid_provider_vector": "The provider did not return a valid vector of the configured dimension.",
    }
    return {"verified": False, "detail": details.get(reason, "Embedding test failed. Check provider access or local model files and retry.")}
