"""Credential resolution shared by embedding runtime and control plane."""
from __future__ import annotations

import os

EMBEDDING_CREDENTIAL_ID = "gemini-embedding"


def resolve_gemini_embedding_credential(*, allow_environment: bool = True) -> tuple[str, str]:
    """Direct backend tests/CLI can use environment credentials; managed app runs cannot.

    Return a source label separately; callers must never serialize the secret.
    CLI installations without an OS keyring remain compatible with env config.
    """
    if allow_environment:
        env_key = str(os.environ.get("GEMINI_API_KEY") or "").strip()
        if env_key:
            return env_key, "environment"
    try:
        from fitcv_cp.local_credentials import get_credential

        stored = get_credential(EMBEDDING_CREDENTIAL_ID)
    except Exception:
        return "", "credential_store_unavailable"
    return (stored, "credential_store") if stored else ("", "missing")
