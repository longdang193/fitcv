"""Durable run-attempt lease and ownership persistence.

SQLite connection and schema infrastructure stays owned by ``sqlite_store``;
these operations resolve those shared primitives lazily so the compatibility
facade can import this module without a circular import.
"""

from __future__ import annotations

import datetime
import sqlite3
from pathlib import Path
from typing import Any


def _sqlite_connection(*args: Any, **kwargs: Any):
    from fitcv_cp.sqlite_store import _sqlite_connection as connection

    return connection(*args, **kwargs)


def _require_control_plane_schema(conn: sqlite3.Connection) -> None:
    from fitcv_cp.sqlite_store import _require_control_plane_schema as require_schema

    require_schema(conn)


def _local_sqlite_path() -> str:
    from fitcv_cp.sqlite_store import _local_sqlite_path as local_sqlite_path

    return local_sqlite_path()


def _ensure_run_attempts_table(conn: sqlite3.Connection) -> None:
    from fitcv_cp.sqlite_store import _ensure_run_attempts_table as ensure_table

    ensure_table(conn)


def _run_attempt_utc(now: datetime.datetime | None = None) -> datetime.datetime:
    current = now or datetime.datetime.now(datetime.timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=datetime.timezone.utc)
    return current.astimezone(datetime.timezone.utc)


def _parse_run_attempt_iso(value: Any) -> datetime.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return _run_attempt_utc(parsed)


def _run_attempt_lease_delta(lease_seconds: float | int) -> datetime.timedelta:
    seconds = float(lease_seconds)
    return datetime.timedelta(seconds=max(0.05, seconds) if seconds > 0 else 1.0)


def _run_attempts_table_exists(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_attempts'"
        ).fetchone()
        is not None
    )


def _run_attempt_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "attempt_id": str(row["attempt_id"]),
        "run_id": str(row["run_id"]),
        "owner_token": str(row["owner_token"]),
        "worker_id": str(row["worker_id"]),
        "worker_pid": int(row["worker_pid"]) if row["worker_pid"] is not None else None,
        "queue_job_id": str(row["queue_job_id"]) if row["queue_job_id"] else None,
        "status": str(row["status"]),
        "lease_started_at": str(row["lease_started_at"]),
        "heartbeat_at": str(row["heartbeat_at"]),
        "lease_expires_at": str(row["lease_expires_at"]),
        "released_at": str(row["released_at"]) if row["released_at"] else None,
        "finished_at": str(row["finished_at"]) if row["finished_at"] else None,
        "renewal_count": int(row["renewal_count"] or 0),
        "liveness_source": str(row["liveness_source"] or ""),
        "last_diagnostic_code": str(row["last_diagnostic_code"]) if row["last_diagnostic_code"] else None,
        "last_diagnostic_message": str(row["last_diagnostic_message"]) if row["last_diagnostic_message"] else None,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def claim_run_attempt(
    *,
    run_id: str,
    attempt_id: str,
    owner_token: str,
    worker_id: str,
    worker_pid: int | None = None,
    queue_job_id: str | None = None,
    lease_seconds: float | int = 900,
    now: datetime.datetime | None = None,
    liveness_source: str = "worker_claim",
    database_path: Path | None = None,
) -> dict[str, Any]:
    """Claim exclusive active ownership of a run attempt if no live owner exists."""
    current = _run_attempt_utc(now)
    current_iso = current.isoformat()
    expires_iso = (current + _run_attempt_lease_delta(lease_seconds)).isoformat()
    norm_queue_job_id = str(queue_job_id or "").strip() or None
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _run_attempts_table_exists(conn):
                _ensure_run_attempts_table(conn)
            existing = conn.execute(
                "SELECT * FROM run_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if existing is not None:
                if str(existing["run_id"]) != run_id:
                    conn.rollback()
                    return {
                        "claimed": False,
                        "reason": "attempt_run_mismatch",
                        "attempt": _run_attempt_row_to_dict(existing),
                    }
                if str(existing["status"]) != "running":
                    conn.rollback()
                    return {
                        "claimed": False,
                        "reason": f"attempt_{existing['status']}",
                        "attempt": _run_attempt_row_to_dict(existing),
                    }
                if str(existing["owner_token"]) != owner_token:
                    conn.rollback()
                    return {
                        "claimed": False,
                        "reason": "owner_token_mismatch",
                        "attempt": _run_attempt_row_to_dict(existing),
                    }
                conn.commit()
                return {
                    "claimed": True,
                    "reason": "reclaimed",
                    "attempt": _run_attempt_row_to_dict(existing),
                }

            active = conn.execute(
                "SELECT * FROM run_attempts WHERE run_id = ? AND status = 'running' LIMIT 1",
                (run_id,),
            ).fetchone()
            if active is not None:
                conn.rollback()
                return {
                    "claimed": False,
                    "reason": "active_owner_exists",
                    "active_attempt": _run_attempt_row_to_dict(active),
                }

            conn.execute(
                """INSERT INTO run_attempts (
                       attempt_id, run_id, owner_token, worker_id, worker_pid,
                       queue_job_id, status, lease_started_at, heartbeat_at,
                       lease_expires_at, released_at, finished_at, renewal_count,
                       liveness_source, last_diagnostic_code, last_diagnostic_message,
                       created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, NULL, NULL, 0, ?, NULL, NULL, ?, ?)""",
                (
                    attempt_id,
                    run_id,
                    owner_token,
                    worker_id,
                    worker_pid,
                    norm_queue_job_id,
                    current_iso,
                    current_iso,
                    expires_iso,
                    str(liveness_source or "worker_claim"),
                    current_iso,
                    current_iso,
                ),
            )
            inserted = conn.execute(
                "SELECT * FROM run_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            conn.commit()
            assert inserted is not None
            return {
                "claimed": True,
                "reason": "claimed",
                "attempt": _run_attempt_row_to_dict(inserted),
            }
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def renew_run_attempt_lease(
    *,
    run_id: str,
    attempt_id: str,
    owner_token: str,
    lease_seconds: float | int = 900,
    now: datetime.datetime | None = None,
    liveness_source: str = "worker_heartbeat",
    database_path: Path | None = None,
) -> dict[str, Any]:
    """Renew lease and heartbeat evidence iff the caller still owns the running attempt."""
    current = _run_attempt_utc(now)
    current_iso = current.isoformat()
    expires_iso = (current + _run_attempt_lease_delta(lease_seconds)).isoformat()
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _run_attempts_table_exists(conn):
                conn.rollback()
                return {"renewed": False, "ownership_lost": True, "reason": "attempt_table_missing"}
            row = conn.execute(
                "SELECT * FROM run_attempts WHERE attempt_id = ? AND run_id = ?",
                (attempt_id, run_id),
            ).fetchone()
            if row is None:
                conn.rollback()
                return {"renewed": False, "ownership_lost": True, "reason": "attempt_not_found"}
            if str(row["status"]) != "running":
                conn.rollback()
                return {
                    "renewed": False,
                    "ownership_lost": True,
                    "reason": f"attempt_{row['status']}",
                    "attempt": _run_attempt_row_to_dict(row),
                }
            if str(row["owner_token"]) != owner_token:
                conn.rollback()
                return {
                    "renewed": False,
                    "ownership_lost": True,
                    "reason": "owner_token_mismatch",
                    "attempt": _run_attempt_row_to_dict(row),
                }
            conn.execute(
                """UPDATE run_attempts
                   SET heartbeat_at = ?,
                       lease_expires_at = ?,
                       renewal_count = renewal_count + 1,
                       liveness_source = ?,
                       last_diagnostic_code = NULL,
                       last_diagnostic_message = NULL,
                       updated_at = ?
                   WHERE attempt_id = ? AND run_id = ? AND owner_token = ? AND status = 'running'""",
                (
                    current_iso,
                    expires_iso,
                    str(liveness_source or "worker_heartbeat"),
                    current_iso,
                    attempt_id,
                    run_id,
                    owner_token,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM run_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            conn.commit()
            assert updated is not None
            return {
                "renewed": True,
                "ownership_lost": False,
                "attempt": _run_attempt_row_to_dict(updated),
            }
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def verify_run_attempt_ownership(
    *,
    run_id: str,
    attempt_id: str,
    owner_token: str,
    database_path: Path | None = None,
) -> dict[str, Any]:
    """Verify without mutating whether the caller still holds active ownership."""
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        if not _run_attempts_table_exists(conn):
            return {"owned": False, "reason": "attempt_table_missing"}
        row = conn.execute(
            "SELECT * FROM run_attempts WHERE attempt_id = ? AND run_id = ?",
            (attempt_id, run_id),
        ).fetchone()
        if row is None:
            return {"owned": False, "reason": "attempt_not_found"}
        if str(row["status"]) != "running":
            return {
                "owned": False,
                "reason": f"attempt_{row['status']}",
                "attempt": _run_attempt_row_to_dict(row),
            }
        if str(row["owner_token"]) != owner_token:
            return {
                "owned": False,
                "reason": "owner_token_mismatch",
                "attempt": _run_attempt_row_to_dict(row),
            }
        return {"owned": True, "reason": "owned", "attempt": _run_attempt_row_to_dict(row)}


def record_run_attempt_failure_intent(
    *,
    run_id: str,
    attempt_id: str,
    owner_token: str,
    diagnostic_message: str,
    now: datetime.datetime | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    """Record durable failure intent only while this exact owner still holds the running attempt."""
    current_iso = _run_attempt_utc(now).isoformat()
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _run_attempts_table_exists(conn):
                conn.rollback()
                return {"recorded": False, "reason": "attempt_table_missing"}
            changed = conn.execute(
                """UPDATE run_attempts
                   SET last_diagnostic_code = 'worker_failure_intent',
                       last_diagnostic_message = ?,
                       updated_at = ?
                   WHERE attempt_id = ? AND run_id = ? AND owner_token = ? AND status = 'running'""",
                (diagnostic_message, current_iso, attempt_id, run_id, owner_token),
            ).rowcount
            if changed != 1:
                row = conn.execute(
                    "SELECT * FROM run_attempts WHERE attempt_id = ? AND run_id = ?",
                    (attempt_id, run_id),
                ).fetchone()
                conn.rollback()
                return {
                    "recorded": False,
                    "reason": "ownership_mismatch" if row is not None else "attempt_not_found",
                    "attempt": _run_attempt_row_to_dict(row) if row is not None else None,
                }
            row = conn.execute(
                "SELECT * FROM run_attempts WHERE attempt_id = ? AND run_id = ?",
                (attempt_id, run_id),
            ).fetchone()
            conn.commit()
            assert row is not None
            return {"recorded": True, "attempt": _run_attempt_row_to_dict(row)}
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def release_run_attempt(
    *,
    run_id: str,
    attempt_id: str,
    owner_token: str,
    status: str,
    now: datetime.datetime | None = None,
    diagnostic_code: str | None = None,
    diagnostic_message: str | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    """Release or terminalize a worker-owned attempt iff owner_token still matches."""
    normalized_status = str(status or "").strip().lower()
    if normalized_status not in {"paused", "succeeded", "failed", "cancelled"}:
        raise ValueError(f"Unsupported worker release status: {status}")
    current = _run_attempt_utc(now)
    current_iso = current.isoformat()
    finished_iso = None if normalized_status == "paused" else current_iso
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _run_attempts_table_exists(conn):
                conn.rollback()
                return {"released": False, "ownership_lost": True, "reason": "attempt_table_missing"}
            row = conn.execute(
                "SELECT * FROM run_attempts WHERE attempt_id = ? AND run_id = ?",
                (attempt_id, run_id),
            ).fetchone()
            if row is None:
                conn.rollback()
                return {"released": False, "ownership_lost": True, "reason": "attempt_not_found"}
            if str(row["owner_token"]) != owner_token:
                conn.rollback()
                return {
                    "released": False,
                    "ownership_lost": True,
                    "reason": "owner_token_mismatch",
                    "attempt": _run_attempt_row_to_dict(row),
                }
            current_status = str(row["status"])
            if current_status != "running":
                conn.rollback()
                if current_status == normalized_status:
                    return {
                        "released": True,
                        "ownership_lost": False,
                        "reason": "already_released",
                        "attempt": _run_attempt_row_to_dict(row),
                    }
                return {
                    "released": False,
                    "ownership_lost": True,
                    "reason": f"attempt_{current_status}",
                    "attempt": _run_attempt_row_to_dict(row),
                }
            conn.execute(
                """UPDATE run_attempts
                   SET status = ?,
                       released_at = ?,
                       finished_at = ?,
                       last_diagnostic_code = COALESCE(?, last_diagnostic_code),
                       last_diagnostic_message = COALESCE(?, last_diagnostic_message),
                       updated_at = ?
                   WHERE attempt_id = ? AND run_id = ? AND owner_token = ? AND status = 'running'""",
                (
                    normalized_status,
                    current_iso,
                    finished_iso,
                    diagnostic_code,
                    diagnostic_message,
                    current_iso,
                    attempt_id,
                    run_id,
                    owner_token,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM run_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            conn.commit()
            assert updated is not None
            return {
                "released": True,
                "ownership_lost": False,
                "attempt": _run_attempt_row_to_dict(updated),
            }
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def list_run_attempts(
    run_id: str,
    *,
    database_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Return persisted attempt ownership rows for one run ordered chronologically."""
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        if not _run_attempts_table_exists(conn):
            return []
        rows = conn.execute(
            """SELECT * FROM run_attempts
               WHERE run_id = ?
               ORDER BY lease_started_at ASC, created_at ASC, attempt_id ASC""",
            (run_id,),
        ).fetchall()
        return [_run_attempt_row_to_dict(row) for row in rows]


def reconcile_abandon_run_attempt(
    *,
    run_id: str,
    attempt_id: str,
    target_status: str = "abandoned",
    now: datetime.datetime | None = None,
    require_expired: bool = True,
    diagnostic_code: str | None = None,
    diagnostic_message: str | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    """Atomically transition an expired running attempt to abandoned/superseded/cancelled."""
    normalized_target = str(target_status or "").strip().lower()
    if normalized_target not in {"abandoned", "superseded", "cancelled"}:
        raise ValueError(f"Unsupported reconcile target status: {target_status}")
    current = _run_attempt_utc(now)
    current_iso = current.isoformat()
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _run_attempts_table_exists(conn):
                conn.rollback()
                return {"transitioned": False, "reason": "attempt_table_missing"}
            row = conn.execute(
                "SELECT * FROM run_attempts WHERE attempt_id = ? AND run_id = ?",
                (attempt_id, run_id),
            ).fetchone()
            if row is None:
                conn.rollback()
                return {"transitioned": False, "reason": "attempt_not_found"}
            if str(row["status"]) != "running":
                conn.rollback()
                return {
                    "transitioned": False,
                    "reason": f"already_{row['status']}",
                    "attempt": _run_attempt_row_to_dict(row),
                }
            if require_expired:
                expires = _parse_run_attempt_iso(row["lease_expires_at"])
                if expires is None:
                    conn.rollback()
                    return {
                        "transitioned": False,
                        "reason": "lease_expires_at_missing",
                        "attempt": _run_attempt_row_to_dict(row),
                    }
                if expires >= current:
                    conn.rollback()
                    return {
                        "transitioned": False,
                        "reason": "lease_not_expired",
                        "attempt": _run_attempt_row_to_dict(row),
                    }
            conn.execute(
                """UPDATE run_attempts
                   SET status = ?,
                       released_at = ?,
                       finished_at = ?,
                       last_diagnostic_code = ?,
                       last_diagnostic_message = ?,
                       updated_at = ?
                   WHERE attempt_id = ? AND run_id = ? AND status = 'running'""",
                (
                    normalized_target,
                    current_iso,
                    current_iso,
                    diagnostic_code,
                    diagnostic_message,
                    current_iso,
                    attempt_id,
                    run_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM run_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            conn.commit()
            assert updated is not None
            return {
                "transitioned": True,
                "attempt": _run_attempt_row_to_dict(updated),
            }
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def record_run_attempt_diagnostic(
    *,
    run_id: str,
    attempt_id: str,
    diagnostic_code: str,
    diagnostic_message: str,
    now: datetime.datetime | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    """Record a non-destructive reconciler diagnostic on an attempt without altering status."""
    current_iso = _run_attempt_utc(now).isoformat()
    path = database_path or Path(_local_sqlite_path())
    with _sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        _require_control_plane_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _run_attempts_table_exists(conn):
                conn.rollback()
                return {"recorded": False, "previous_diagnostic_code": None}
            row = conn.execute(
                "SELECT last_diagnostic_code FROM run_attempts WHERE attempt_id = ? AND run_id = ?",
                (attempt_id, run_id),
            ).fetchone()
            if row is None:
                conn.rollback()
                return {"recorded": False, "previous_diagnostic_code": None}
            previous_code = str(row["last_diagnostic_code"]) if row["last_diagnostic_code"] else None
            conn.execute(
                """UPDATE run_attempts
                   SET last_diagnostic_code = ?,
                       last_diagnostic_message = ?,
                       updated_at = ?
                   WHERE attempt_id = ? AND run_id = ?""",
                (diagnostic_code, diagnostic_message, current_iso, attempt_id, run_id),
            )
            conn.commit()
            return {"recorded": True, "previous_diagnostic_code": previous_code}
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
