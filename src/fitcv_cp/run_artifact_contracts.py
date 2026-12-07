"""@meta
name: run_artifact_contracts
type: module
domain: run_orchestration
ownership: infrastructure
responsibility:
  - Provide shared SSOT helper contracts for run artifact payload construction.
inputs:
  - run records, replay context, and runtime artifact values
outputs:
  - normalized run-mode labels and JSON-safe artifact payload fragments
  - shared JSON decode helpers for run artifacts
lifecycle:
  - status: active
"""

from __future__ import annotations

import datetime
import errno
import hashlib
import json as _json
import math
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fitcv.contracts import (
    FINAL_ARTIFACT_CONTRACT_VERSION,
    TRACE_CONTRACT_VERSION,
)

RUN_MODE_LABELS = {
    "run_all": "Run All",
    "manual_staged": "Stage by Stage",
}

RUN_ATTEMPT_SCHEMA_VERSION = "run_attempt.v1"
ACCEPTED_CV_ARTIFACT_SCHEMA_VERSION = "accepted_cv_artifact.v1"
ACCEPTED_CV_FAILURE_CATEGORIES = (
    "unsupported_claim",
    "missing_requirement_evidence",
    "generation_format_defect",
    "page_overflow",
    "render_failure",
    "provider_failure",
    "other",
)
MYCVS_EXTERNAL_RENDER_CONTRACT_VERSION = "mycvs_external_render_v1"
_RECOGNIZED_RENDER_CONTRACT_VERSIONS = frozenset(
    {
        "fitcv_native_render_v1",
        "cv_native_render_v2",
        MYCVS_EXTERNAL_RENDER_CONTRACT_VERSION,
    }
)
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
_LINEAGE_FIELDS = ("run_id", "run_job_id", "artifact_id", "generation_input_fingerprint", "attempt_id", "trace_id")
_TRACE_IDENTITY_FIELDS = (
    "trace_id",
    "run_id",
    "run_job_id",
    "artifact_id",
    "generation_input_fingerprint",
    "attempt_id",
    "job_url",
)
_LEGACY_STRONG_MATCH_FIELDS = ("run_job_id", "generation_input_fingerprint", "attempt_id")
_LEGACY_MATCH_FIELDS = _LEGACY_STRONG_MATCH_FIELDS + ("job_url",)
_DEFAULT_ERROR_DETAILS_MAX_CHARS = 2048

def record_cv_workflow_draft(
    attempt_dir: Path, input_fingerprint: str, attempt_id: str, round_number: int, content: str
) -> Path:
    if isinstance(round_number, bool) or round_number < 1:
        raise ValueError("cv_draft_round_invalid")
    attempt_dir.mkdir(parents=True, exist_ok=True)
    filename = f"round-{round_number:03d}.md"
    draft_path = attempt_dir / filename
    content_bytes = content.encode("utf-8")
    try:
        with draft_path.open("xb") as draft:
            draft.write(content_bytes)
    except FileExistsError:
        if draft_path.read_bytes() != content_bytes:
            raise ValueError(f"Composer round {round_number} already contains different draft")

    inventory_path = attempt_dir / "inventory.json"
    try:
        inventory = _json.loads(inventory_path.read_text(encoding="utf-8")) if inventory_path.exists() else {
            "schema_version": 1,
            "input_fingerprint": input_fingerprint,
            "attempt_id": attempt_id,
            "rounds": [],
        }
    except (OSError, ValueError) as exc:
        raise ValueError("cv_draft_inventory_invalid") from exc
    if (
        not isinstance(inventory, dict)
        or inventory.get("schema_version") != 1
        or inventory.get("input_fingerprint") != input_fingerprint
        or inventory.get("attempt_id") != attempt_id
        or not isinstance(inventory.get("rounds"), list)
    ):
        raise ValueError("cv_draft_inventory_invalid")
    entry = {
        "round": round_number,
        "filename": filename,
        "byte_length": len(content_bytes),
        "sha256": hashlib.sha256(content_bytes).hexdigest(),
    }
    if any(not isinstance(item, dict) for item in inventory["rounds"]):
        raise ValueError("cv_draft_inventory_invalid")
    rounds = [item for item in inventory["rounds"] if item.get("round") != round_number]
    rounds.append(entry)
    rounds.sort(key=lambda item: int(item["round"]))
    inventory["rounds"] = rounds
    temporary = inventory_path.with_suffix(".json.tmp")
    temporary.write_text(_json.dumps(inventory, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(inventory_path)
    return draft_path

def _supports_posix_dir_fd_containment() -> bool:
    return (
        os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.listdir in os.supports_fd
        and hasattr(os, "O_NOFOLLOW")
    )


def _supports_windows_handle_containment() -> bool:
    return os.name == "nt"


def _windows_final_path_from_handle(handle: int) -> str:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_final_path = kernel32.GetFinalPathNameByHandleW
    get_final_path.argtypes = [
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    get_final_path.restype = ctypes.c_ulong

    buf_size = 32768
    while True:
        buf = ctypes.create_unicode_buffer(buf_size)
        length = get_final_path(handle, buf, buf_size, 0)
        if length == 0:
            raise ctypes.WinError(ctypes.get_last_error())
        if length < buf_size:
            return buf.value
        buf_size = length + 1


def _strip_windows_extended_prefix(path_str: str) -> str:
    if path_str.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path_str[8:]
    if path_str.startswith("\\\\?\\"):
        return path_str[4:]
    return path_str


def _windows_final_path_for_dir(path: Path) -> str:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int

    invalid_handle = ctypes.c_void_p(-1).value
    file_share_all = 0x00000001 | 0x00000002 | 0x00000004
    open_existing = 3
    file_flag_backup_semantics = 0x02000000

    handle = create_file(
        str(path), 0, file_share_all, None, open_existing, file_flag_backup_semantics, None
    )
    if handle == invalid_handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return _windows_final_path_from_handle(handle)
    finally:
        close_handle(handle)


def _windows_read_contained_file_bytes(
    file_path: Path,
    final_root_norm: str,
    relative_to_root: tuple[str, ...],
    *,
    missing_error: str,
    symlink_error: str,
) -> bytes:
    import msvcrt

    try:
        fd = os.open(file_path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except FileNotFoundError as exc:
        raise ValueError(missing_error) from exc
    except (IsADirectoryError, PermissionError) as exc:
        raise ValueError(missing_error) from exc
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError(missing_error)
        actual = os.path.normcase(
            os.path.normpath(_windows_final_path_from_handle(msvcrt.get_osfhandle(handle.fileno())))
        )
        expected = os.path.normcase(
            os.path.normpath(os.path.join(final_root_norm, *relative_to_root))
        )
        if actual != expected or os.path.commonpath([final_root_norm, actual]) != final_root_norm:
            raise ValueError(symlink_error)
        return handle.read()


def _posix_open_dir_nofollow(
    parent_fd: int | None,
    name: str | Path,
    *,
    symlink_error: str,
) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
    try:
        fd = os.open(name, flags) if parent_fd is None else os.open(name, flags, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(symlink_error) from exc
        raise
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise NotADirectoryError(name)
    except Exception:
        os.close(fd)
        raise
    return fd


def _posix_read_file_from_dir_fd(
    dir_fd: int,
    filename: str,
    *,
    missing_error: str,
    symlink_error: str,
) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        fd = os.open(filename, flags, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(symlink_error) from exc
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.EISDIR):
            raise ValueError(missing_error) from exc
        raise
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError(missing_error)
        return handle.read()


def _validate_and_collect_attempt_drafts(
    *,
    fp_name: str,
    attempt_name: str,
    markdown_paths: set[str],
    has_inventory: bool,
    read_inventory_text: Any,
    read_draft_bytes: Any,
) -> list[tuple[str, bytes]]:
    collected: list[tuple[str, bytes]] = []
    if not has_inventory:
        for filename in sorted(markdown_paths):
            if not re.fullmatch(r"round-[0-9]{3,}\.md", filename):
                raise ValueError("cv_draft_inventory_missing")
            collected.append((
                f"drafts/{fp_name}/{attempt_name}/{filename}",
                read_draft_bytes(filename, "cv_draft_inventory_invalid", "cv_draft_inventory_invalid"),
            ))
        return collected
    try:
        inventory = _json.loads(read_inventory_text())
    except (OSError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc) == "cv_draft_symlink_path_rejected":
            raise
        raise ValueError("cv_draft_inventory_invalid") from exc
    if (
        not isinstance(inventory, dict)
        or inventory.get("schema_version") != 1
        or inventory.get("input_fingerprint") != fp_name
        or inventory.get("attempt_id") != attempt_name
        or not isinstance(inventory.get("rounds"), list)
        or not inventory["rounds"]
    ):
        raise ValueError("cv_draft_inventory_invalid")
    expected_names: set[str] = set()
    for entry in inventory["rounds"]:
        if not isinstance(entry, dict):
            raise ValueError("cv_draft_inventory_invalid")
        round_number = entry.get("round")
        if isinstance(round_number, bool) or not isinstance(round_number, int) or round_number < 1:
            raise ValueError("cv_draft_inventory_invalid")
        filename = f"round-{round_number:03d}.md"
        if entry.get("filename") != filename or filename in expected_names:
            raise ValueError("cv_draft_inventory_invalid")
        expected_names.add(filename)
        content = read_draft_bytes(filename, "cv_draft_artifact_missing", "cv_draft_symlink_path_rejected")
        if (
            entry.get("byte_length") != len(content)
            or entry.get("sha256") != hashlib.sha256(content).hexdigest()
        ):
            raise ValueError("cv_draft_artifact_integrity_mismatch")
        collected.append((f"drafts/{fp_name}/{attempt_name}/{filename}", content))
    if markdown_paths != expected_names:
        raise ValueError("cv_draft_inventory_mismatch")
    return collected


def _read_cv_workflow_drafts_posix(
    root: Path, relative_drafts: tuple[str, ...]
) -> list[tuple[str, bytes]]:
    try:
        current_fd = os.open(root.anchor or "/", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except FileNotFoundError:
        return []
    try:
        if not stat.S_ISDIR(os.fstat(current_fd).st_mode):
            return []
        for part in (*root.parts[1:], *relative_drafts):
            try:
                next_fd = _posix_open_dir_nofollow(
                    current_fd, part, symlink_error="cv_draft_symlink_path_rejected"
                )
            except (FileNotFoundError, NotADirectoryError):
                return []
            finally:
                os.close(current_fd)
            current_fd = next_fd

        artifacts: list[tuple[str, bytes]] = []
        for fp_name in sorted(os.listdir(current_fd)):
            fp_stat = os.lstat(fp_name, dir_fd=current_fd)
            if stat.S_ISLNK(fp_stat.st_mode):
                raise ValueError("cv_draft_inventory_invalid")
            if not stat.S_ISDIR(fp_stat.st_mode):
                if fp_name.lower().endswith(".md"):
                    raise ValueError("cv_draft_inventory_missing")
                continue
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", fp_name):
                raise ValueError("cv_draft_inventory_invalid")
            fp_fd = _posix_open_dir_nofollow(
                current_fd, fp_name, symlink_error="cv_draft_inventory_invalid"
            )
            try:
                for attempt_name in sorted(os.listdir(fp_fd)):
                    att_stat = os.lstat(attempt_name, dir_fd=fp_fd)
                    if stat.S_ISLNK(att_stat.st_mode) or not stat.S_ISDIR(att_stat.st_mode):
                        raise ValueError("cv_draft_inventory_invalid")
                    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", attempt_name):
                        raise ValueError("cv_draft_inventory_invalid")
                    attempt_fd = _posix_open_dir_nofollow(
                        fp_fd, attempt_name, symlink_error="cv_draft_inventory_invalid"
                    )
                    try:
                        entries = os.listdir(attempt_fd)
                        markdown_paths = {name for name in entries if name.endswith(".md")}
                        try:
                            inv_stat = os.lstat("inventory.json", dir_fd=attempt_fd)
                            if stat.S_ISLNK(inv_stat.st_mode):
                                raise ValueError("cv_draft_inventory_invalid")
                            has_inventory = stat.S_ISREG(inv_stat.st_mode)
                        except FileNotFoundError:
                            has_inventory = False
                        artifacts.extend(
                            _validate_and_collect_attempt_drafts(
                                fp_name=fp_name,
                                attempt_name=attempt_name,
                                markdown_paths=markdown_paths,
                                has_inventory=has_inventory,
                                read_inventory_text=lambda: _posix_read_file_from_dir_fd(
                                    attempt_fd,
                                    "inventory.json",
                                    missing_error="cv_draft_inventory_invalid",
                                    symlink_error="cv_draft_inventory_invalid",
                                ).decode("utf-8"),
                                read_draft_bytes=lambda fname, miss_err, sym_err: _posix_read_file_from_dir_fd(
                                    attempt_fd,
                                    fname,
                                    missing_error=miss_err,
                                    symlink_error=sym_err,
                                ),
                            )
                        )
                    finally:
                        os.close(attempt_fd)
            finally:
                os.close(fp_fd)
        return artifacts
    finally:
        try:
            os.close(current_fd)
        except OSError:
            pass


def read_scoped_cv_artifact_bytes(
    artifact_root: Path, job_artifact_root: Path, artifact_path: str | Path
) -> bytes:
    """Read an inventory artifact without following path components outside its run job."""
    root = artifact_root.resolve()
    job_root = Path(os.path.abspath(job_artifact_root))
    path = Path(artifact_path)
    if not path.is_absolute():
        path = Path(os.path.abspath(path))
    try:
        job_root.relative_to(root)
        path.relative_to(job_root)
        relative_to_root = path.relative_to(root)
    except ValueError as exc:
        raise ValueError("cv_artifact_path_outside_job") from exc
    if not relative_to_root.parts:
        raise ValueError("cv_artifact_path_invalid")

    if _supports_posix_dir_fd_containment():
        current_fd = os.open(root.anchor or "/", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            for part in (*root.parts[1:], *relative_to_root.parts[:-1]):
                next_fd = _posix_open_dir_nofollow(
                    current_fd, part, symlink_error="cv_artifact_path_invalid"
                )
                os.close(current_fd)
                current_fd = next_fd
            return _posix_read_file_from_dir_fd(
                current_fd,
                relative_to_root.parts[-1],
                missing_error="cv_artifact_missing",
                symlink_error="cv_artifact_path_invalid",
            )
        finally:
            os.close(current_fd)

    if not _supports_windows_handle_containment():
        raise ValueError("cv_artifact_safe_containment_unsupported")
    final_root = _windows_final_path_for_dir(root)
    actual_root = os.path.normcase(os.path.normpath(_strip_windows_extended_prefix(final_root)))
    expected_root = os.path.normcase(os.path.normpath(str(root)))
    if actual_root != expected_root:
        raise ValueError("cv_artifact_path_invalid")
    return _windows_read_contained_file_bytes(
        path,
        os.path.normcase(os.path.normpath(final_root)),
        relative_to_root.parts,
        missing_error="cv_artifact_missing",
        symlink_error="cv_artifact_path_invalid",
    )


def read_cv_workflow_draft_artifacts(
    artifact_root: Path, job_artifact_root: Path
) -> list[tuple[str, bytes]]:
    root = artifact_root.resolve()
    job_root = Path(os.path.abspath(job_artifact_root))
    try:
        relative_job = job_root.relative_to(root)
    except ValueError as exc:
        raise ValueError("cv_draft_path_outside_artifact_root") from exc

    def reject_symlinks(relative_parts: tuple[str, ...]) -> None:
        current = root
        for part in relative_parts:
            current = current / part
            if current.is_symlink():
                raise ValueError("cv_draft_symlink_path_rejected")

    reject_symlinks(relative_job.parts)
    draft_root = job_root / "prompt-first-workflow" / "drafts"
    relative_drafts = draft_root.relative_to(root)
    reject_symlinks(relative_drafts.parts)

    if _supports_posix_dir_fd_containment():
        return _read_cv_workflow_drafts_posix(root, relative_drafts.parts)
    if not _supports_windows_handle_containment():
        raise ValueError("cv_draft_safe_containment_unsupported")

    try:
        final_root = _windows_final_path_for_dir(root)
    except FileNotFoundError:
        return []
    final_root_norm = os.path.normcase(os.path.normpath(final_root))
    expected_root_norm = os.path.normcase(os.path.normpath(str(root)))
    actual_root_stripped = os.path.normcase(
        os.path.normpath(_strip_windows_extended_prefix(final_root))
    )
    if actual_root_stripped != expected_root_norm:
        raise ValueError("cv_draft_symlink_path_rejected")
    if not draft_root.is_dir():
        return []

    artifacts: list[tuple[str, bytes]] = []
    for fingerprint_dir in sorted(draft_root.iterdir()):
        if fingerprint_dir.is_symlink():
            raise ValueError("cv_draft_inventory_invalid")
        if not fingerprint_dir.is_dir():
            if fingerprint_dir.suffix.lower() == ".md":
                raise ValueError("cv_draft_inventory_missing")
            continue
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", fingerprint_dir.name):
            raise ValueError("cv_draft_inventory_invalid")
        for attempt_dir in sorted(fingerprint_dir.iterdir()):
            if attempt_dir.is_symlink() or not attempt_dir.is_dir():
                raise ValueError("cv_draft_inventory_invalid")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", attempt_dir.name):
                raise ValueError("cv_draft_inventory_invalid")
            inventory_path = attempt_dir / "inventory.json"
            if inventory_path.is_symlink():
                raise ValueError("cv_draft_inventory_invalid")
            markdown_paths = {path.name for path in attempt_dir.glob("*.md")}
            rel_attempt = relative_drafts.parts + (fingerprint_dir.name, attempt_dir.name)
            artifacts.extend(
                _validate_and_collect_attempt_drafts(
                    fp_name=fingerprint_dir.name,
                    attempt_name=attempt_dir.name,
                    markdown_paths=markdown_paths,
                    has_inventory=inventory_path.is_file(),
                    read_inventory_text=lambda: _windows_read_contained_file_bytes(
                        inventory_path,
                        final_root_norm,
                        rel_attempt + ("inventory.json",),
                        missing_error="cv_draft_inventory_invalid",
                        symlink_error="cv_draft_inventory_invalid",
                    ).decode("utf-8"),
                    read_draft_bytes=lambda fname, miss_err, sym_err: _windows_read_contained_file_bytes(
                        attempt_dir / fname,
                        final_root_norm,
                        rel_attempt + (fname,),
                        missing_error=miss_err,
                        symlink_error=sym_err,
                    ),
                )
            )
    return artifacts


def _parse_timestamp(value: Any) -> datetime.datetime | None:
    if isinstance(value, datetime.datetime):
        return value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)


def accepted_cv_artifact_event_v1(
    *,
    artifact_id: str,
    job_url: str,
    run_id: str | None,
    trace_id: str | None = None,
    run_job_id: str | None = None,
    acceptance_mode: str,
    accepted_at: Any,
    finalized_at: Any,
    generation_input_fingerprint: str | None = None,
    attempt_id: str | None = None,
    page_fit_status: str | None = None,
    render_acceptance: dict[str, Any] | None = None,
    content_checksum: str | None = None,
    artifact_bytes: bytes | None = None,
    final_artifact_contract_version: str | None = None,
    expected_renderer_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized_artifact_id = str(artifact_id or "").strip()
    normalized_job_url = str(job_url or "").strip()
    normalized_mode = str(acceptance_mode or "").strip()
    if not normalized_artifact_id or not normalized_job_url:
        raise ValueError("accepted_cv_artifact requires artifact_id and job_url")
    if normalized_mode not in {"automatic", "human_confirmed"}:
        raise ValueError("accepted_cv_artifact acceptance_mode invalid")
    normalized_render_acceptance = (
        dict(render_acceptance) if isinstance(render_acceptance, dict) else None
    )
    normalized_page_fit_status = str(page_fit_status or "").strip() or None
    if normalized_page_fit_status is None and normalized_render_acceptance:
        normalized_page_fit_status = str(
            normalized_render_acceptance.get("page_fit_status") or ""
        ).strip() or None
    if not normalized_render_acceptance:
        raise ValueError("accepted_cv_artifact final artifact render proof required")
    renderer_contract_version = str(
        normalized_render_acceptance.get("renderer_contract_version") or ""
    ).strip()
    if renderer_contract_version and renderer_contract_version not in _RECOGNIZED_RENDER_CONTRACT_VERSIONS:
        raise ValueError("accepted_cv_artifact renderer contract unrecognized")
    render_page_fit_status = str(
        normalized_render_acceptance.get("page_fit_status") or normalized_page_fit_status or ""
    ).strip().lower()
    if normalized_render_acceptance.get("page_count") != 1 or render_page_fit_status != "pass":
        raise ValueError("accepted_cv_artifact final artifact acceptance failed")
    proof_verification = verify_render_proof(
        normalized_render_acceptance,
        content_checksum=content_checksum,
        artifact_bytes=artifact_bytes,
        expected_renderer_identity=expected_renderer_identity,
    )
    if not proof_verification.verified:
        raise ValueError(
            f"accepted_cv_artifact final artifact render proof incomplete: {proof_verification.reason}"
        )
    return {
        "schema_version": ACCEPTED_CV_ARTIFACT_SCHEMA_VERSION,
        "final_artifact_contract_version": (
            str(final_artifact_contract_version or FINAL_ARTIFACT_CONTRACT_VERSION).strip()
        ),
        "event_id": stable_sha256_fingerprint(
            {
                "artifact_id": normalized_artifact_id,
                "trace_id": trace_id,
                "run_job_id": run_job_id,
                "acceptance_mode": normalized_mode,
                "generation_input_fingerprint": generation_input_fingerprint,
                "attempt_id": attempt_id,
            }
        ),
        "artifact_id": normalized_artifact_id,
        "job_url": normalized_job_url,
        "run_id": str(run_id or "").strip() or None,
        "trace_id": str(trace_id or "").strip() or None,
        "run_job_id": str(run_job_id or "").strip() or None,
        "acceptance_mode": normalized_mode,
        "accepted_at": accepted_at,
        "finalized_at": finalized_at,
        "generation_input_fingerprint": str(generation_input_fingerprint or "").strip() or None,
        "attempt_id": str(attempt_id or "").strip() or None,
        "page_fit_status": normalized_page_fit_status,
        "render_acceptance": _sanitized_render_acceptance(normalized_render_acceptance),
        "artifact_pdf_sha256": hashlib.sha256(bytes(artifact_bytes)).hexdigest(),
        "artifact_pdf_byte_length": len(bytes(artifact_bytes)),
        "render_proof_status": "verified",
    }


_RENDER_ACCEPTANCE_SAFE_FIELDS = frozenset(
    {
        "artifact_id", "artifact_pdf_id", "artifact_markdown_id", "artifact_byte_length",
        "source_markdown_artifact_id", "source_markdown_checksum",
        "artifact_checksum", "artifact_content_sha256", "content_sha256", "template_sha256",
        "render_config_fingerprint", "renderer_contract_version", "renderer_strategy",
        "renderer_path", "renderer_status", "render_status", "page_count", "page_fit_status",
        "page_geometry", "native_page_geometry", "final_artifact_contract_version",
        "handoff_fingerprint", "converter_revision", "stylesheet_revision", "external_renderer_requested",
        "external_release_status", "expected_text_status", "record_visibility_status",
        "prose_visibility_status",
        "reference_layout_status", "reference_pdf_sha256", "reference_layout_fingerprint",
        "diagnostic_code", "error_code", "render_proof_status", "render_proof_rejection_reason",
        "result_phase", "renderer_stage", "renderer_exit_code", "renderer_exception_type",
    }
)


def _sanitized_render_acceptance(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    sanitized = {key: value[key] for key in _RENDER_ACCEPTANCE_SAFE_FIELDS if key in value}
    for key, item in list(sanitized.items()):
        if isinstance(item, str):
            sanitized[key] = item[:256]
    geometry = sanitized.get("page_geometry")
    if isinstance(geometry, dict):
        normalized_geometry: dict[str, int | float] = {}
        for key in ("pages", "width", "height", "rotation"):
            raw_number = geometry.get(key)
            if isinstance(raw_number, bool) or not isinstance(raw_number, (int, float)):
                continue
            try:
                number = float(raw_number)
            except (OverflowError, TypeError, ValueError):
                continue
            if math.isfinite(number):
                normalized_geometry[key] = int(number) if key in {"pages", "rotation"} and number.is_integer() else number
        sanitized["page_geometry"] = normalized_geometry
    else:
        sanitized.pop("page_geometry", None)
    for key in (
        "artifact_checksum", "artifact_content_sha256", "content_sha256", "template_sha256",
        "reference_pdf_sha256", "source_markdown_checksum",
    ):
        checksum = str(sanitized.get(key) or "").strip().lower()
        if checksum and not _SHA256_PATTERN.fullmatch(checksum):
            sanitized.pop(key, None)
        elif checksum:
            sanitized[key] = checksum
    for key in ("artifact_byte_length",):
        number = sanitized.get(key)
        if isinstance(number, bool) or not isinstance(number, int) or number < 0:
            sanitized.pop(key, None)
    page_count = sanitized.get("page_count")
    if page_count is not None:
        try:
            normalized_page_count = int(page_count)
        except (OverflowError, TypeError, ValueError):
            sanitized.pop("page_count", None)
        else:
            sanitized["page_count"] = normalized_page_count
    for key in ("renderer_path", "renderer_strategy", "converter_revision", "stylesheet_revision", "artifact_id", "artifact_pdf_id", "artifact_markdown_id"):
        candidate = str(sanitized.get(key) or "")
        if candidate and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", candidate):
            sanitized.pop(key, None)
    for key in ("diagnostic_code", "error_code"):
        if key not in sanitized:
            continue
        code = str(sanitized.get(key) or "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", code):
            sanitized.pop(key, None)
    if sanitized.get("render_proof_status") not in {"verified", "failed"}:
        sanitized.pop("render_proof_status", None)
    if sanitized.get("render_proof_rejection_reason") not in {
        "missing_proof", "incomplete_proof", "markdown_hash_mismatch", "missing_pdf_bytes",
        "pdf_hash_mismatch", "renderer_identity_mismatch", "render_check_failed",
        "page_check_failed", "visibility_check_failed",
    }:
        sanitized.pop("render_proof_rejection_reason", None)
    if sanitized.get("result_phase") not in {
        "conversion", "visibility", "integrity", "identity", "page_fit", "complete",
    }:
        sanitized.pop("result_phase", None)
    if sanitized.get("renderer_stage") not in {
        "converter", "pdfinfo", "pdftotext", "pandoc_visibility", "visibility",
    }:
        sanitized.pop("renderer_stage", None)
    exit_code = sanitized.get("renderer_exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int) or not -255 <= exit_code <= 255:
        sanitized.pop("renderer_exit_code", None)
    exception_type = str(sanitized.get("renderer_exception_type") or "")
    if exception_type and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", exception_type):
        sanitized.pop("renderer_exception_type", None)
    return sanitized

def _render_acceptance_is_verified(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    renderer_contract_version = str(value.get("renderer_contract_version") or "").strip()
    if renderer_contract_version not in _RECOGNIZED_RENDER_CONTRACT_VERSIONS:
        return False
    if (
        str(value.get("render_status") or "").strip().lower() != "pass"
        or int(value.get("page_count") or 0) != 1
        or str(value.get("page_fit_status") or "").strip().lower() != "pass"
        or not _SHA256_PATTERN.fullmatch(str(value.get("artifact_checksum") or "").strip().lower())
    ):
        return False
    if renderer_contract_version == MYCVS_EXTERNAL_RENDER_CONTRACT_VERSION:
        return (
            all(
                bool(_SHA256_PATTERN.fullmatch(str(value.get(field) or "").strip().lower()))
                for field in ("content_sha256", "template_sha256", "render_config_fingerprint")
            )
            and str(value.get("external_release_status") or "").strip().lower() == "pass"
            and str(value.get("expected_text_status") or "").strip().lower() == "pass"
            and str(value.get("record_visibility_status") or "").strip().lower() == "pass"
            and str(value.get("prose_visibility_status") or "").strip().lower() in {"pass", "not_applicable"}
        )
    return (
        bool(str(value.get("content_sha256") or "").strip())
        and bool(str(value.get("template_sha256") or "").strip())
        and bool(str(value.get("render_config_fingerprint") or "").strip())
    )


def render_proof_is_verified(
    value: dict[str, Any] | None,
    *,
    content_checksum: str | None = None,
    artifact_bytes: bytes | None = None,
    expected_renderer_identity: dict[str, Any] | None = None,
) -> bool:
    return verify_render_proof(
        value,
        content_checksum=content_checksum,
        artifact_bytes=artifact_bytes,
        expected_renderer_identity=expected_renderer_identity,
    ).verified


@dataclass(frozen=True)
class RenderProofVerification:
    verified: bool
    reason: str | None = None


def verify_render_proof(
    value: dict[str, Any] | None,
    *,
    content_checksum: str | None = None,
    artifact_bytes: bytes | None = None,
    expected_renderer_identity: dict[str, Any] | None = None,
) -> RenderProofVerification:
    if not isinstance(value, dict):
        return RenderProofVerification(False, "missing_proof")
    renderer_contract_version = str(value.get("renderer_contract_version") or "").strip()
    if not renderer_contract_version:
        return RenderProofVerification(False, "incomplete_proof")
    if renderer_contract_version not in _RECOGNIZED_RENDER_CONTRACT_VERSIONS:
        return RenderProofVerification(False, "renderer_identity_mismatch")
    if expected_renderer_identity is not None and (
        not expected_renderer_identity
        or any(value.get(key) != expected for key, expected in expected_renderer_identity.items())
    ):
        return RenderProofVerification(False, "renderer_identity_mismatch")
    if not all(
        _SHA256_PATTERN.fullmatch(str(value.get(field) or "").strip().lower())
        for field in ("template_sha256", "render_config_fingerprint")
    ):
        return RenderProofVerification(False, "renderer_identity_mismatch")
    if renderer_contract_version == MYCVS_EXTERNAL_RENDER_CONTRACT_VERSION:
        if any(
            str(value.get(field) or "").strip().lower() == "fail"
            for field in ("external_release_status", "expected_text_status")
        ):
            return RenderProofVerification(False, "render_check_failed")
    if (
        str(value.get("render_status") or "").strip().lower() in {"render_failed", "render_unavailable"}
        or str(value.get("renderer_status") or "").strip().lower() in {"render_failed", "render_unavailable"}
    ):
        return RenderProofVerification(False, "render_check_failed")
    try:
        raw_page_count = value.get("page_count")
        numeric_page_count = float(raw_page_count or 0)
        if isinstance(raw_page_count, bool) or not math.isfinite(numeric_page_count) or not numeric_page_count.is_integer():
            raise ValueError("malformed_page_count")
        page_count = int(numeric_page_count)
    except (OverflowError, TypeError, ValueError):
        return RenderProofVerification(False, "page_check_failed")
    if page_count != 1 or str(value.get("page_fit_status") or "").strip().lower() != "pass":
        return RenderProofVerification(False, "page_check_failed")
    geometry = value.get("page_geometry")
    try:
        raw_pages = geometry["pages"]
        raw_width = geometry["width"]
        raw_height = geometry["height"]
        raw_rotation = geometry.get("rotation", 0)
        if any(isinstance(item, bool) for item in (raw_pages, raw_width, raw_height, raw_rotation)):
            raise ValueError("boolean_geometry")
        numeric_pages = float(raw_pages)
        if not math.isfinite(numeric_pages) or not numeric_pages.is_integer():
            raise ValueError("malformed_geometry_pages")
        geometry_pages = int(numeric_pages)
        width = float(raw_width)
        height = float(raw_height)
        rotation = float(raw_rotation)
        geometry_passes = (
            geometry_pages == 1
            and math.isfinite(width)
            and math.isfinite(height)
            and math.isfinite(rotation)
            and rotation == 0
            and abs(width - 595.28) <= 2
            and abs(height - 841.89) <= 2
        )
    except (KeyError, OverflowError, TypeError, ValueError):
        geometry_passes = False
    if not geometry_passes:
        return RenderProofVerification(False, "page_check_failed")
    if (
        renderer_contract_version == MYCVS_EXTERNAL_RENDER_CONTRACT_VERSION
        and any(
            str(value.get(field) or "").strip().lower() == "fail"
            for field in ("record_visibility_status", "prose_visibility_status")
        )
    ):
        return RenderProofVerification(False, "visibility_check_failed")
    if str(value.get("render_status") or "").strip().lower() != "pass":
        return RenderProofVerification(False, "render_check_failed")
    try:
        proof_complete = _render_acceptance_is_verified(value)
    except (OverflowError, TypeError, ValueError):
        return RenderProofVerification(False, "incomplete_proof")
    if not proof_complete:
        return RenderProofVerification(False, "incomplete_proof")
    if content_checksum is not None and str(value.get("content_sha256") or "").strip().lower() != str(content_checksum).strip().lower():
        return RenderProofVerification(False, "markdown_hash_mismatch")
    if artifact_bytes is None:
        return RenderProofVerification(False, "missing_pdf_bytes")
    try:
        actual_pdf_checksum = hashlib.sha256(bytes(artifact_bytes)).hexdigest()
    except (TypeError, ValueError):
        return RenderProofVerification(False, "missing_pdf_bytes")
    if actual_pdf_checksum != str(value.get("artifact_checksum") or "").strip().lower():
        return RenderProofVerification(False, "pdf_hash_mismatch")
    return RenderProofVerification(True)

def build_final_cv_evidence_envelope(
    *,
    artifact_version_id: str | None,
    content_checksum: str | None,
    stored_artifact_version_id: str | None,
    stored_content_checksum: str | None,
    run_job_id: str | None,
    trace_id: str | None,
    render_acceptance: dict[str, Any] | None,
    artifact_bytes: bytes | None = None,
    expected_renderer_identity: dict[str, Any] | None = None,
    trim_count: Any = 0,
    outcome: Any = None,
    warnings: Any = None,
) -> dict[str, Any]:
    normalized_artifact_version_id = str(artifact_version_id or "").strip() or None
    normalized_content_checksum = str(content_checksum or "").strip().lower() or None
    normalized_stored_artifact_version_id = str(stored_artifact_version_id or "").strip() or None
    normalized_stored_content_checksum = str(stored_content_checksum or "").strip().lower() or None
    normalized_run_job_id = str(run_job_id or "").strip() or None
    normalized_trace_id = str(trace_id or "").strip() or None
    raw_proof = dict(render_acceptance) if isinstance(render_acceptance, dict) else None
    proof = _sanitized_render_acceptance(raw_proof)
    page_count_value = (proof or {}).get("page_count")
    page_count = page_count_value if isinstance(page_count_value, int) and not isinstance(page_count_value, bool) else None
    page_fit_status = str((proof or {}).get("page_fit_status") or "").strip().lower() or None
    render_status = str((proof or {}).get("render_status") or "").strip().lower() or None
    artifact_checksum = str((proof or {}).get("artifact_checksum") or "").strip().lower() or None
    identity_bound = bool(
        normalized_artifact_version_id
        and normalized_content_checksum
        and normalized_stored_artifact_version_id
        and normalized_stored_content_checksum
        and normalized_artifact_version_id == normalized_stored_artifact_version_id
        and normalized_content_checksum == normalized_stored_content_checksum
    )
    proof_content_matches = bool(
        raw_proof
        and normalized_content_checksum
        and str(raw_proof.get("content_sha256") or "").strip().lower() == normalized_content_checksum
    )
    proof_verification = verify_render_proof(
        raw_proof,
        content_checksum=normalized_content_checksum,
        artifact_bytes=artifact_bytes,
        expected_renderer_identity=expected_renderer_identity,
    )
    rejection_phase = {
        "render_check_failed": "conversion",
        "visibility_check_failed": "visibility",
        "markdown_hash_mismatch": "integrity",
        "missing_pdf_bytes": "integrity",
        "pdf_hash_mismatch": "integrity",
        "renderer_identity_mismatch": "identity",
        "page_check_failed": "page_fit",
    }
    result_phase = "complete" if proof_verification.verified else rejection_phase.get(
        proof_verification.reason, "integrity"
    )
    if proof is not None:
        proof["result_phase"] = result_phase
    proof_complete = proof_verification.verified and proof_content_matches
    warning_items = warnings if isinstance(warnings, (list, tuple)) else []
    normalized_warnings = [str(item).strip() for item in warning_items if str(item).strip()]
    normalized_outcome = str(outcome or "").strip() or None
    evidence_state = (
        "missing"
        if not identity_bound or not proof
        else "passed"
        if proof_complete
        else "failed"
    )
    return {
        "contract_version": FINAL_ARTIFACT_CONTRACT_VERSION,
        "artifact_version_id": normalized_artifact_version_id,
        "content_checksum": normalized_content_checksum,
        "evidence_state": evidence_state,
        "page_count": page_count,
        "page_fit_status": page_fit_status,
        "render_status": render_status,
        "artifact_checksum": artifact_checksum,
        "artifact_pdf_sha256": hashlib.sha256(bytes(artifact_bytes)).hexdigest() if artifact_bytes is not None else None,
        "artifact_pdf_byte_length": len(bytes(artifact_bytes)) if artifact_bytes is not None else None,
        "render_proof_status": "verified" if proof_complete else "failed",
        "render_proof_rejection_reason": proof_verification.reason,
        "result_phase": result_phase,
        "render_proof": proof,
        "renderer_identity": dict(expected_renderer_identity or {}),
        "outcome": normalized_outcome,
        "warnings": normalized_warnings,
        "trace_id": normalized_trace_id,
        "run_job_id": normalized_run_job_id,
        "trim_count": _nonnegative_int(trim_count),
    }


def _nonnegative_int(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _failure_category(value: Any) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in ACCEPTED_CV_FAILURE_CATEGORIES:
        return normalized
    if "unsupported" in normalized or "grounding" in normalized or "claim" in normalized:
        return "unsupported_claim"
    if "requirement" in normalized and ("missing" in normalized or "evidence" in normalized):
        return "missing_requirement_evidence"
    if any(token in normalized for token in ("format", "schema", "parse", "section")):
        return "generation_format_defect"
    if any(token in normalized for token in ("overflow", "page_fit", "page_count")):
        return "page_overflow"
    if any(token in normalized for token in ("render", "pdf", "pandoc", "xelatex", "latex")):
        return "render_failure"
    if any(token in normalized for token in ("provider", "timeout", "transport", "llm", "rate_limit")):
        return "provider_failure"
    return "other"


def _attempt_failure_category(attempt: dict[str, Any]) -> str | None:
    explicit = attempt.get("failure_category") or attempt.get("failure_reason")
    if explicit:
        return _failure_category(explicit)
    if str(attempt.get("provider_status") or "").strip().lower() in {"error", "failed", "failure"}:
        return _failure_category(attempt.get("error_message") or attempt.get("error_stage") or "provider_failure")
    if attempt.get("error_message") or attempt.get("error_stage"):
        return _failure_category(attempt.get("error_message") or attempt.get("error_stage"))
    return None


def _trace_attempts(trace: dict[str, Any]) -> list[dict[str, Any]]:
    return [dict(item) for item in list(trace.get("attempts") or []) if isinstance(item, dict)]


def _normalize_trace_record(
    trace: dict[str, Any],
    record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized = dict(trace)
    if record:
        for field in (
            *_LINEAGE_FIELDS,
            "job_url",
            "render_retry_count",
            "cv_content_plan",
            "page_fit_status",
            "page_fit_verified",
            "page_fit_source",
            "render_acceptance",
            "reused_resolution_count",
            "run_started_at",
            "started_at",
            "created_at",
        ):
            if field not in normalized and record.get(field) is not None:
                normalized[field] = record.get(field)
    return normalized


def _trace_identity(trace: dict[str, Any]) -> str:
    explicit_trace_id = _lineage_value(trace, "trace_id")
    if explicit_trace_id:
        return stable_sha256_fingerprint({"trace_id": explicit_trace_id})
    identity = {
        field: _lineage_value(trace, field)
        for field in _TRACE_IDENTITY_FIELDS
        if _lineage_value(trace, field)
    }
    return stable_sha256_fingerprint({"identity": identity, "trace": trace})


def collect_normalized_generation_traces(
    records: list[dict[str, Any]],
    generation_trace_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    candidates: list[tuple[dict[str, Any], str]] = []
    for trace_record in list(generation_trace_records or []):
        if isinstance(trace_record, dict):
            candidates.append((_normalize_trace_record(trace_record), "top_level"))
    for record in records:
        trace_record = record.get("cv_generation_trace")
        if isinstance(trace_record, dict):
            candidates.append((_normalize_trace_record(trace_record, record), "embedded"))

    normalized_by_identity: dict[str, dict[str, Any]] = {}
    source_by_identity: dict[str, str] = {}
    conflicted_identities: set[str] = set()
    duplicate_count = 0
    conflict_count = 0
    conflict_trace_ids: list[str] = []
    for trace, source in candidates:
        identity = _trace_identity(trace)
        if identity in conflicted_identities:
            continue
        existing = normalized_by_identity.get(identity)
        if existing is None:
            normalized_by_identity[identity] = trace
            source_by_identity[identity] = source
            continue
        if stable_json_dumps(existing) == stable_json_dumps(trace):
            duplicate_count += 1
            continue
        existing_source = source_by_identity[identity]
        if existing_source != source:
            shared_keys = set(existing) & set(trace)
            if all(existing[key] == trace[key] for key in shared_keys):
                if source == "top_level":
                    normalized_by_identity[identity] = {**existing, **trace}
                else:
                    normalized_by_identity[identity] = {**trace, **existing}
                source_by_identity[identity] = "top_level"
                duplicate_count += 1
                continue
        conflicted_identities.add(identity)
        normalized_by_identity.pop(identity, None)
        source_by_identity.pop(identity, None)
        conflict_count += 1
        conflict_trace_ids.append(_lineage_value(trace, "trace_id") or identity)

    return {
        "records": list(normalized_by_identity.values()),
        "diagnostics": {
            "duplicate_count": duplicate_count,
            "conflict_count": conflict_count,
            "conflict_trace_ids": sorted(conflict_trace_ids),
            "source_candidate_count": len(candidates),
            "normalized_trace_count": len(normalized_by_identity),
        },
    }


def _lineage_value(item: dict[str, Any], field: str) -> str:
    aliases = {
        "artifact_id": ("artifact_id", "artifact_version_id"),
        "job_url": ("job_url", "scope_key", "record_id"),
    }
    for key in aliases.get(field, (field,)):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    trace = item.get("cv_generation_trace")
    if isinstance(trace, dict):
        return _lineage_value(trace, field)
    return ""


def _lineage_matches(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_trace_id = _lineage_value(left, "trace_id")
    right_trace_id = _lineage_value(right, "trace_id")
    if left_trace_id or right_trace_id:
        return bool(left_trace_id and right_trace_id and left_trace_id == right_trace_id)
    left_run = _lineage_value(left, "run_id")
    right_run = _lineage_value(right, "run_id")
    if not left_run or not right_run or left_run != right_run:
        return False
    for field in _LEGACY_MATCH_FIELDS:
        left_value = _lineage_value(left, field)
        right_value = _lineage_value(right, field)
        if left_value or right_value:
            return bool(left_value and right_value and left_value == right_value)
    return False


def match_trace_record(
    artifact: dict[str, Any],
    traces: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str]:
    """Match accepted artifact to one trace without widening legacy identity."""
    trace_id = _lineage_value(artifact, "trace_id")
    if trace_id:
        matches = [trace for trace in traces if _lineage_value(trace, "trace_id") == trace_id]
        return (matches[0], "matched") if len(matches) == 1 else (None, "unmatched")

    run_id = _lineage_value(artifact, "run_id")
    if not run_id:
        return None, "unmatched"
    run_traces = [trace for trace in traces if _lineage_value(trace, "run_id") == run_id]
    if not run_traces:
        return None, "unmatched"
    artifact_strong = {
        field: _lineage_value(artifact, field)
        for field in _LEGACY_STRONG_MATCH_FIELDS
    }
    artifact_has_strong = any(artifact_strong.values())
    compatible: list[dict[str, Any]] = []
    conflict_found = False
    for trace in run_traces:
        trace_strong = {
            field: _lineage_value(trace, field)
            for field in _LEGACY_STRONG_MATCH_FIELDS
        }
        shared_fields = [
            field
            for field in _LEGACY_STRONG_MATCH_FIELDS
            if artifact_strong[field] and trace_strong[field]
        ]
        if any(artifact_strong[field] != trace_strong[field] for field in shared_fields):
            conflict_found = True
            continue
        if shared_fields:
            compatible.append(trace)
            continue
        if artifact_has_strong or any(trace_strong.values()):
            continue
        if _lineage_value(artifact, "job_url") and _lineage_value(artifact, "job_url") == _lineage_value(trace, "job_url"):
            compatible.append(trace)
    if len(compatible) == 1:
        return compatible[0], "matched"
    if len(compatible) > 1:
        return None, "ambiguous"
    if conflict_found:
        return None, "conflict"
    return None, "unmatched"


def _token_total(token_usage: Any) -> int:
    total = 0
    for usage in list(token_usage or []):
        if not isinstance(usage, dict):
            continue
        total += _nonnegative_int(
            usage.get("total_tokens")
            or (_nonnegative_int(usage.get("input_tokens")) + _nonnegative_int(usage.get("output_tokens")))
        )
    return total


def build_accepted_cv_effort_projection(
    records: list[dict[str, Any]],
    actions: list[dict[str, Any]],
    accepted_artifacts: list[dict[str, Any]] | None = None,
    *,
    generation_trace_records: list[dict[str, Any]] | dict[str, Any] | None = None,
) -> dict[str, Any]:
    deduplicated_actions: list[dict[str, Any]] = []
    seen_actions: set[str] = set()
    for action in actions:
        action_key = stable_sha256_fingerprint(
            {
                key: action.get(key)
                for key in (
                    "review_item_id",
                    "job_url",
                    "action",
                    "created_at",
                    "artifact_version_id",
                    "run_id",
                    "run_job_id",
                    "generation_input_fingerprint",
                    "attempt_id",
                )
            }
        )
        if action_key in seen_actions:
            continue
        seen_actions.add(action_key)
        deduplicated_actions.append(action)
    accepted_actions = [
        action
        for action in deduplicated_actions
        if bool(action.get("artifact_finalized")) and str(action.get("artifact_version_id") or "").strip()
    ]
    deduplicated_artifacts: list[dict[str, Any]] = []
    seen_artifacts: set[str] = set()
    for artifact in list(accepted_artifacts or []):
        artifact_id = str(artifact.get("artifact_id") or artifact.get("artifact_version_id") or "").strip()
        if not artifact_id or artifact_id in seen_artifacts:
            continue
        seen_artifacts.add(artifact_id)
        deduplicated_artifacts.append(artifact)
    if deduplicated_artifacts:
        accepted_actions = [
            {
                "job_url": artifact.get("job_url"),
                "artifact_version_id": artifact.get("artifact_id") or artifact.get("artifact_version_id"),
                "artifact_finalized": True,
                "artifact_finalized_at": artifact.get("finalized_at") or artifact.get("accepted_at"),
                "acceptance_mode": artifact.get("acceptance_mode"),
                "run_id": artifact.get("run_id"),
                "run_job_id": artifact.get("run_job_id"),
                "generation_input_fingerprint": artifact.get("generation_input_fingerprint"),
                "attempt_id": artifact.get("attempt_id"),
                "trace_id": artifact.get("trace_id"),
                "final_artifact_contract_version": artifact.get("final_artifact_contract_version"),
                "page_fit_status": artifact.get("page_fit_status"),
                "render_acceptance": artifact.get("render_acceptance"),
                "render_proof_status": artifact.get("render_proof_status"),
            }
            for artifact in deduplicated_artifacts
        ]

    if isinstance(generation_trace_records, dict) and isinstance(
        generation_trace_records.get("records"), list
    ):
        normalized_traces = generation_trace_records
    else:
        normalized_traces = collect_normalized_generation_traces(records, generation_trace_records)
    trace_records = list(normalized_traces["records"])
    trace_diagnostics = dict(normalized_traces["diagnostics"])

    if not accepted_actions and not trace_records:
        return {
            "schema_version": "accepted_cv_effort_v1",
            "status": "not_run",
            "blocker": "no_accepted_artifact_event",
            "denominator": {"accepted_cv_count": 0},
            "records": [],
            "trace_normalization": trace_diagnostics,
        }
    projected: list[dict[str, Any]] = []
    unmatched_trace_count = 0
    unattributed_accepted_artifact_count = 0
    for action in accepted_actions:
        job_url = _lineage_value(action, "job_url")
        trace, attribution_status = match_trace_record(action, trace_records)
        matched_traces = [trace] if trace is not None else []
        if trace is None:
            unmatched_trace_count += 1
            unattributed_accepted_artifact_count += 1
        trace = trace or {}
        efficiency = dict(dict(trace.get("efficiency_summary") or {}))
        related_actions = [item for item in deduplicated_actions if _lineage_matches(action, item)]
        attempts: list[dict[str, Any]] = []
        seen_attempts: set[str] = set()
        for matched_trace in matched_traces:
            for attempt in _trace_attempts(matched_trace):
                attempt_id = stable_sha256_fingerprint(attempt)
                if attempt_id not in seen_attempts:
                    seen_attempts.add(attempt_id)
                    attempts.append(attempt)
        attempt_categories = [
            category
            for category in (_attempt_failure_category(item) for item in attempts)
            if category
        ]
        validation_summary = dict(trace.get("validation_summary") or {})
        validation_failure_count = _nonnegative_int(efficiency.get("validation_failure_count"))
        if validation_failure_count == 0 and validation_summary.get("initial_valid") is False:
            validation_failure_count = 1
        if validation_failure_count == 0 and validation_summary.get("final_valid") is False:
            validation_failure_count = 1
        if validation_failure_count and not attempt_categories:
            if validation_summary.get("initial_grounding_violation_count") or validation_summary.get(
                "final_grounding_violation_count"
            ):
                attempt_categories.append("unsupported_claim")
            elif validation_summary.get("initial_missing_fields") or validation_summary.get("final_missing_fields"):
                attempt_categories.append("generation_format_defect")
            else:
                attempt_categories.append("other")
        error_summary = trace.get("error_summary")
        if isinstance(error_summary, dict) and not attempt_categories:
            attempt_categories.append(
                _failure_category(error_summary.get("failure_category") or error_summary.get("error_stage"))
            )
        render_retry_count = max(
            _nonnegative_int(efficiency.get("render_retry_count")),
            _nonnegative_int(trace.get("render_retry_count")),
        )
        provider_call_count = max(_nonnegative_int(efficiency.get("provider_call_count")), len(attempts))
        regeneration_count = max(
            _nonnegative_int(efficiency.get("regeneration_count")),
            max(len(attempts) - 1, 0),
            sum(str(item.get("action") or "") == "regenerate_once" for item in related_actions),
        )
        token_usage = efficiency.get("token_usage")
        elapsed_from_trace = efficiency.get("elapsed_ms")
        output_summary = dict(trace.get("output_summary") or {})
        content_plan = dict(trace.get("cv_content_plan") or {})
        artifact_render_acceptance = dict(action.get("render_acceptance") or {})
        artifact_render_verified = (
            str(action.get("render_proof_status") or "").strip().lower() == "verified"
            and _render_acceptance_is_verified(artifact_render_acceptance)
        )
        page_fit_candidates = (
            artifact_render_acceptance.get("page_fit_status") if artifact_render_verified else None,
            action.get("page_fit_status") if artifact_render_verified else None,
            output_summary.get("page_fit_status"),
            dict(output_summary.get("render_acceptance") or {}).get("page_fit_status"),
            trace.get("page_fit_status"),
        )
        page_fit_status = next(
            (
                str(value).strip()
                for value in page_fit_candidates
                if str(value or "").strip().lower()
                not in {"", "not_recorded", "not_run", "not_applicable", "unverified"}
            ),
            "not_recorded",
        )
        reused_resolution_count = int(
            trace.get("reused_resolution_count")
            or sum(
                str(item.get("resolution_status") or "").strip().startswith("reused")
                for item in related_actions
            )
        )
        start = None
        for key in ("run_started_at", "started_at", "created_at"):
            start = _parse_timestamp(trace.get(key))
            if start is not None:
                break
        end = None
        for key in ("artifact_finalized_at", "finalized_at", "created_at"):
            end = _parse_timestamp(action.get(key))
            if end is not None:
                break
        elapsed_ms = None
        elapsed_status = "not_run"
        if start is not None and end is not None and end >= start:
            elapsed_ms = (end - start).total_seconds() * 1000
            elapsed_status = "measured"
        elif elapsed_from_trace is not None:
            elapsed_ms = _nonnegative_int(elapsed_from_trace)
            elapsed_status = "measured"
        generation_elapsed_ms = None
        generation_elapsed_status = "not_run"
        if elapsed_from_trace is not None:
            generation_elapsed_ms = _nonnegative_int(elapsed_from_trace)
            generation_elapsed_status = "measured"
        attempt_rows = [
            {
                "attempt_index": item.get("attempt_index"),
                "attempt_type": item.get("attempt_type"),
                "provider_status": item.get("provider_status"),
                "failure_category": _attempt_failure_category(item),
            }
            for item in attempts
        ]
        page_fit_source = "artifact_render_acceptance" if artifact_render_verified else (
            "trace_unverified" if page_fit_status != "not_recorded" else "not_recorded"
        )
        row = {
                "job_url": job_url,
                "artifact_version_id": str(action.get("artifact_version_id") or "").strip(),
                "run_id": _lineage_value(action, "run_id") or None,
                "run_job_id": (
                    _lineage_value(action, "run_job_id")
                    or _lineage_value(trace, "run_job_id")
                    or (
                        f"{_lineage_value(action, 'run_id') or _lineage_value(trace, 'run_id')}:{_lineage_value(trace, 'job_id') or _lineage_value(trace, 'job_url')}"
                        if (_lineage_value(action, "run_id") or _lineage_value(trace, "run_id"))
                        and (_lineage_value(trace, "job_id") or _lineage_value(trace, "job_url"))
                        else None
                    )
                ),
                "generation_input_fingerprint": _lineage_value(action, "generation_input_fingerprint") or None,
                "attempt_id": _lineage_value(action, "attempt_id") or None,
                "trace_id": _lineage_value(action, "trace_id") or None,
                "final_artifact_contract_version": action.get("final_artifact_contract_version"),
                "trace_contract_version": trace.get("trace_contract_version"),
                "page_fit_status": page_fit_status,
                "render_acceptance": action.get("render_acceptance"),
                "acceptance_mode": str(action.get("acceptance_mode") or "human_confirmed"),
                "final_status": "accepted",
                "attribution_status": attribution_status,
                "attempt_count": max(len(attempts), provider_call_count),
                "attempts": attempt_rows,
                "provider_call_count": provider_call_count,
                "regeneration_count": regeneration_count,
                "validation_failure_event_count": validation_failure_count,
                "validation_failure_count": validation_failure_count,
                "failure_category_counts": {
                    category: attempt_categories.count(category) for category in ACCEPTED_CV_FAILURE_CATEGORIES
                    if category in attempt_categories
                },
                "render_retry_count": render_retry_count,
                "review_question_count": efficiency.get("review_question_count", "not_run"),
                "human_action_count": len(related_actions),
                "reused_resolution_count": reused_resolution_count,
                "page_fit_status": page_fit_status,
                "page_fit_verified": artifact_render_verified,
                "page_fit_source": page_fit_source,
                "render_page_count": dict(action.get("render_acceptance") or {}).get("page_count"),
                "accepted_final_one_page": (
                    artifact_render_verified
                    and
                    dict(action.get("render_acceptance") or {}).get("page_count") == 1
                    and str(page_fit_status).strip().lower() == "pass"
                ),
                "accepted_outcome": True,
                "token_usage": token_usage,
                "token_total": _token_total(token_usage),
                "token_usage_status": str(efficiency.get("token_usage_status") or "not_run"),
                "generation_elapsed_ms": generation_elapsed_ms,
                "generation_elapsed_status": generation_elapsed_status,
                "elapsed_ms": elapsed_ms,
                "elapsed_status": elapsed_status,
            }
        if attribution_status != "matched":
            for field in (
                "attempt_count",
                "attempts",
                "provider_call_count",
                "regeneration_count",
                "validation_failure_count",
                "failure_category_counts",
                "render_retry_count",
                "review_question_count",
                "reused_resolution_count",
            "page_fit_status",
                "page_fit_verified",
                "page_fit_source",
                "token_usage",
                "token_total",
                "generation_elapsed_ms",
                "elapsed_ms",
            ):
                row[field] = None
            row["generation_elapsed_status"] = "unmatched"
            row["elapsed_status"] = "unmatched"
        projected.append(row)
    workload_records = trace_records or [
        dict(record.get("cv_generation_trace") or {})
        for record in records
        if isinstance(record.get("cv_generation_trace"), dict)
    ]
    workload_attempted_jobs = len(workload_records)
    workload_validation_failures = 0
    workload_provider_calls = 0
    workload_regenerations = 0
    workload_render_retries = 0
    workload_token_total = 0
    for trace_record in workload_records:
        trace = trace_record
        efficiency = dict(trace.get("efficiency_summary") or {})
        attempts = _trace_attempts(trace)
        workload_provider_calls += max(_nonnegative_int(efficiency.get("provider_call_count")), len(attempts))
        workload_regenerations += max(_nonnegative_int(efficiency.get("regeneration_count")), max(len(attempts) - 1, 0))
        workload_render_retries += max(
            _nonnegative_int(efficiency.get("render_retry_count")),
            _nonnegative_int(trace.get("render_retry_count")),
        )
        workload_token_total += _token_total(efficiency.get("token_usage"))
        output_summary = dict(trace.get("output_summary") or {})
        validation_summary = dict(trace.get("validation_summary") or {})
        if (
            str(output_summary.get("final_status") or trace.get("status") or "").strip() == "validation_failed"
            or validation_summary.get("final_valid") is False
        ):
            workload_validation_failures += 1
    generation_elapsed_values = [
        float(row["generation_elapsed_ms"])
        for row in projected
        if row["generation_elapsed_ms"] is not None
    ]
    aggregate = {
        "attempt_count": sum(row["attempt_count"] or 0 for row in projected),
        "provider_call_count": sum(row["provider_call_count"] or 0 for row in projected),
        "regeneration_count": sum(row["regeneration_count"] or 0 for row in projected),
        "validation_failure_event_count": sum(row["validation_failure_event_count"] or 0 for row in projected),
        "validation_failure_count": sum(row["validation_failure_event_count"] or 0 for row in projected),
        "render_retry_count": sum(row["render_retry_count"] or 0 for row in projected),
        "review_question_count": sum(
            value for value in (_nonnegative_int(row["review_question_count"]) for row in projected)
        ),
        "human_action_count": sum(row["human_action_count"] for row in projected if isinstance(row["human_action_count"], int)),
        "reused_resolution_count": sum(row["reused_resolution_count"] or 0 for row in projected),
        "generation_elapsed_ms": sum(generation_elapsed_values) if generation_elapsed_values else None,
        "generation_timing_coverage": {
            "measured": len(generation_elapsed_values),
            "unavailable": sum(row["generation_elapsed_ms"] is None for row in projected),
        },
        "elapsed_ms": sum(row["elapsed_ms"] or 0 for row in projected),
        "token_total": sum(row["token_total"] or 0 for row in projected),
        "unmatched_trace_count": unmatched_trace_count,
        "unattributed_accepted_artifact_count": unattributed_accepted_artifact_count,
        "page_fit_coverage": {
            "verified": sum(bool(row.get("page_fit_verified")) for row in projected),
            "eligible": len(projected),
        },
        "page_fit_success": {
            "verified_one_page": sum(
                bool(row.get("page_fit_verified")) and row.get("page_fit_status") == "pass"
                for row in projected
            ),
        },
        "failure_category_counts": {
                category: sum((row["failure_category_counts"] or {}).get(category, 0) for row in projected)
                for category in ACCEPTED_CV_FAILURE_CATEGORIES
                if any((row["failure_category_counts"] or {}).get(category, 0) for row in projected)
        },
        "workload_status": "complete" if not unmatched_trace_count and not unattributed_accepted_artifact_count else "incomplete",
        "workload": {
            "attempted_generation_job_count": workload_attempted_jobs,
            "terminal_validation_failed_job_count": workload_validation_failures,
            "validation_failure_count": workload_validation_failures,
            "provider_call_count": workload_provider_calls,
            "regeneration_count": workload_regenerations,
            "render_retry_count": workload_render_retries,
            "token_total": workload_token_total,
        },
    }
    return {
        "schema_version": "accepted_cv_effort_v1",
        "status": "measured",
        "attribution_status": "complete" if not unattributed_accepted_artifact_count else "incomplete",
        "trace_normalization": trace_diagnostics,
        "denominator": {"accepted_cv_count": len(projected)},
        "unmatched_trace_count": unmatched_trace_count,
        "unattributed_accepted_artifact_count": unattributed_accepted_artifact_count,
        "aggregate": aggregate,
        "records": projected,
    }


def string_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def normalized_run_mode(value: Any) -> str:
    run_mode = string_or_none(value)
    if run_mode in RUN_MODE_LABELS:
        return run_mode
    return "run_all"


def run_mode_label(value: Any) -> str:
    return RUN_MODE_LABELS[normalized_run_mode(value)]


def iso_or_none(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime.datetime) else None


def json_safe(value: Any) -> Any:
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [json_safe(item) for item in value]
    if isinstance(value, tuple):
        return [json_safe(item) for item in value]
    if isinstance(value, set):
        return [json_safe(item) for item in sorted(value)]
    return value


def decode_json_object_or_none(raw_payload: str | None) -> dict[str, Any] | None:
    if not raw_payload:
        return None
    try:
        payload = _json.loads(raw_payload)
    except (_json.JSONDecodeError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def decode_json_object_or_raise(raw_payload: str | None) -> dict[str, Any]:
    payload = _json.loads(raw_payload or "")
    if not isinstance(payload, dict):
        raise ValueError("decoded_json_not_object")
    return payload


def encode_json_object(payload: dict[str, Any]) -> str:
    return _json.dumps(payload, ensure_ascii=False)


def stable_json_dumps(payload: Any) -> str:
    return _json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stable_sha256_fingerprint(payload: Any) -> str:
    raw = stable_json_dumps(payload)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def require_payload_keys(
    payload: dict[str, Any],
    *,
    required_keys: set[str],
    context: str,
) -> dict[str, Any]:
    missing = sorted(key for key in required_keys if key not in payload)
    if missing:
        raise ValueError(f"missing_required_payload_keys:{context}:{','.join(missing)}")
    return payload


def schema_version_or_none(payload: dict[str, Any] | None) -> str | None:
    if not payload:
        return None
    value = payload.get("schema_version")
    return value if isinstance(value, str) and value.strip() else None


def schema_version_matches(payload: dict[str, Any] | None, expected: str) -> bool:
    return schema_version_or_none(payload) == expected


def pretty_json_string(raw_json: str) -> str:
    return _json.dumps(_json.loads(raw_json), ensure_ascii=False, indent=2)


def pretty_json_string_or_fallback(raw_json: str | None) -> str:
    if not raw_json:
        return ""
    try:
        return pretty_json_string(str(raw_json))
    except (_json.JSONDecodeError, TypeError, ValueError):
        return str(raw_json)


def replay_context_payload(*, replay_context: dict[str, Any], run_id: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "replay_mode": str(replay_context.get("replay_mode") or "strict"),
        "replay_source_run_id": str(replay_context.get("replay_source_run_id") or run_id),
        "policy_registry_version": str(replay_context.get("policy_registry_version") or "policy_registry.v1"),
        "policy_envelope_signature": str(replay_context.get("policy_envelope_signature") or ""),
    }
    for key in (
        "start_stage",
        "stop_after_stage",
        "reused_stages",
        "executed_stages",
        "checkpoint_sha256",
        "execution_kind",
        "execution_identity",
        "continuation_identity",
        "continuation_of_run_id",
        "artifact_lineage",
        "item_outcomes",
        "all_items_ineligible",
        "ranking_cv_handoffs_by_identity",
    ):
        if key in replay_context:
            payload[key] = replay_context[key]
    return payload


def _bounded_error_details(
    details: dict[str, Any] | None,
    *,
    max_chars: int | None,
) -> dict[str, Any] | None:
    if details is None:
        return None
    max_chars = int(max_chars) if isinstance(max_chars, int) else _DEFAULT_ERROR_DETAILS_MAX_CHARS
    if max_chars <= 0:
        return None
    try:
        raw = stable_json_dumps(details)
    except Exception:
        raw = stable_json_dumps({"unserializable": True, "type": str(type(details))})
        details = {"unserializable": True, "type": str(type(details))}

    if len(raw) <= max_chars:
        return details

    fingerprint = stable_sha256_fingerprint(details)
    return {
        "truncated": True,
        "sha256": fingerprint,
        "original_chars": len(raw),
        "max_chars": max_chars,
    }


def run_attempt_payload_v1(
    *,
    attempt_id: str,
    status: str,
    rq_job_id: str | None = None,
    worker_id: str | None = None,
    lease_started_at: datetime.datetime | None = None,
    lease_expires_at: datetime.datetime | None = None,
    finished_at: datetime.datetime | None = None,
    error_classification: str | None = None,
    error_summary: str | None = None,
    error_details: dict[str, Any] | None = None,
    error_details_max_chars: int | None = None,
    retry_eligible: bool | None = None,
    retry_after_seconds: int | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": RUN_ATTEMPT_SCHEMA_VERSION,
        "attempt": {
            "attempt_id": str(attempt_id),
            "status": str(status),
            "rq_job_id": string_or_none(rq_job_id),
            "worker_id": string_or_none(worker_id),
            "lease_started_at": lease_started_at,
            "lease_expires_at": lease_expires_at,
            "finished_at": finished_at,
            "error": {
                "classification": string_or_none(error_classification),
                "summary": string_or_none(error_summary),
                "details": _bounded_error_details(error_details, max_chars=error_details_max_chars),
            },
            "retry": {
                "eligible": retry_eligible,
                "after_seconds": retry_after_seconds,
            },
        },
    }
    return json_safe(payload)


def decode_run_attempt_payload_or_none(raw_payload: str | None) -> dict[str, Any] | None:
    payload = decode_json_object_or_none(raw_payload)
    if not schema_version_matches(payload, RUN_ATTEMPT_SCHEMA_VERSION):
        return None
    attempt = payload.get("attempt") if isinstance(payload, dict) else None
    if not isinstance(attempt, dict):
        return None
    attempt_id = attempt.get("attempt_id")
    status = attempt.get("status")
    if not (isinstance(attempt_id, str) and attempt_id.strip()):
        return None
    if not (isinstance(status, str) and status.strip()):
        return None
    return payload
