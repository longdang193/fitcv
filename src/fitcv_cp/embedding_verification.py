"""Private, workspace-scoped receipt for the last explicit embedding test.

Only the opaque credential revision leaves the OS credential store. The
credential fingerprint used to detect out-of-band key changes stays in the
protected credential store and is never returned, logged, or backed up in SQLite.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import threading
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fitcv.persistence import sqlite_connection

_RESOURCE = "embedding_verification"
_CREDENTIAL_BINDING = "gemini-embedding-verification"
CREDENTIAL_LOCK = threading.RLock()
EMBEDDING_CONTRACT_KEYS = frozenset(
    f"evidence_retrieval.semantic_alignment.{key}"
    for key in ("enabled", "embedding_backend", "model", "embedding_dimension")
)


def embedding_contract(settings: dict[str, Any]) -> dict[str, Any]:
    return {key: settings.get(key) for key in sorted(EMBEDDING_CONTRACT_KEYS)}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db_path() -> Path:
    from fitcv_cp.settings_store import _local_sqlite_path

    return _local_sqlite_path()


def _receipt(conn: sqlite3.Connection) -> tuple[int, dict[str, Any]]:
    row = conn.execute(
        "SELECT revision, resource_json FROM configuration_resources WHERE resource_name = ?",
        (_RESOURCE,),
    ).fetchone()
    if row is None:
        return 0, {}
    try:
        value = json.loads(row[1])
    except (ValueError, TypeError):
        value = {}
    return int(row[0]), value if isinstance(value, dict) else {}


def load_embedding_verification() -> dict[str, Any]:
    """Read-only advisory metadata. An unavailable receipt means unverified."""
    path = _db_path()
    if not path.exists():
        return {}
    try:
        with sqlite_connection(f"file:{path.resolve().as_posix()}?mode=ro", timeout=1, uri=True) as conn:
            return _receipt(conn)[1]
    except sqlite3.Error:
        return {}


def invalidate_embedding_verification_in_transaction(conn: sqlite3.Connection) -> None:
    # The standalone pipeline-settings store can exist without the control plane.
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'configuration_resources'"
    ).fetchone():
        return
    conn.execute(
        """INSERT INTO configuration_resources (resource_name, resource_json, revision, updated_at)
           VALUES (?, '{}', 1, ?)
           ON CONFLICT(resource_name) DO UPDATE SET resource_json = '{}',
               revision = revision + 1, updated_at = excluded.updated_at""",
        (_RESOURCE, _now()),
    )


def invalidate_embedding_verification() -> None:
    with sqlite_connection(_db_path(), timeout=30, isolation_level=None) as conn:
        conn.execute("BEGIN IMMEDIATE")
        invalidate_embedding_verification_in_transaction(conn)
        conn.commit()


def begin_embedding_verification() -> int:
    """Begin an explicit test; an older in-flight test cannot overwrite it.

    Clear the prior receipt so an interrupted or unsaved test cannot leave an
    apparently current successful result. No lock is held during the probe.
    """
    with sqlite_connection(_db_path(), timeout=30, isolation_level=None) as conn:
        conn.execute("BEGIN IMMEDIATE")
        invalidate_embedding_verification_in_transaction(conn)
        revision, _ = _receipt(conn)
        conn.commit()
        return revision


def record_embedding_verification(
    generation: int, settings: dict[str, Any], credential_revision: str | None,
    result: dict[str, Any],
) -> bool:
    """Only save results for the same configuration/credential generation."""
    tested_at = _now()
    value = {
        "contract": embedding_contract(settings),
        "credential_revision": credential_revision,
        "verified": result["verified"] is True,
        "tested_at": tested_at,
        "detail": result["detail"],
    }
    with sqlite_connection(_db_path(), timeout=30, isolation_level=None) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """UPDATE configuration_resources SET resource_json = ?, updated_at = ?
               WHERE resource_name = ? AND revision = ?""",
            (json.dumps(value), tested_at, _RESOURCE, generation),
        )
        conn.commit()
        return cursor.rowcount == 1


def credential_revision(secret: str, *, create: bool = False) -> str | None:
    """Match the current key against protected binding metadata (no network)."""
    if not secret:
        return None
    from fitcv_cp.local_credentials import get_credential, set_credential

    fingerprint = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    # GET only reads protected metadata, and does not wait on a probe or
    # credential mutation's database transaction.
    with CREDENTIAL_LOCK if create else nullcontext():
        try:
            raw = get_credential(_CREDENTIAL_BINDING)
            try:
                binding = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                binding = {}
            if isinstance(binding, dict):
                digest = binding.get("fingerprint")
                revision = binding.get("revision")
                if isinstance(digest, str) and isinstance(revision, str) and revision and hmac.compare_digest(digest, fingerprint):
                    return revision
            if create:
                revision = uuid.uuid4().hex
                set_credential(_CREDENTIAL_BINDING, json.dumps({"fingerprint": fingerprint, "revision": revision}))
                return revision
        except Exception:
            # A failed credential-store operation never grants verification.
            return None
    return None


def clear_credential_binding() -> None:
    from fitcv_cp.local_credentials import delete_credential

    try:
        delete_credential(_CREDENTIAL_BINDING)
    except Exception:
        # Receipt generation is invalidated independently in SQLite. A failed
        # cleanup of optional binding metadata must not prevent saving/removing
        # the user's actual credential.
        pass
