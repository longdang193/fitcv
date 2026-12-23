"""Credential resolution shared by embedding runtime and control plane."""
from __future__ import annotations

import os

EMBEDDING_CREDENTIAL_ID = "gemini-embedding"


def resolve_gemini_embedding_credential() -> tuple[str, str]:
    """Existing environment overrides take precedence over OS credential storage.

    Return a source label separately; callers must never serialize the secret.
    CLI installations without an OS keyring remain compatible with env config.
    """
    env_key = str(os.environ.get("GEMINI_API_KEY") or "").strip()
    if env_key:
        return env_key, "environment"
    try:
        from fitcv_cp.local_credentials import get_credential

        stored = get_credential(EMBEDDING_CREDENTIAL_ID)
    except Exception:
        return "", "credential_store_unavailable"
    return (stored, "credential_store") if stored else ("", "missing")
