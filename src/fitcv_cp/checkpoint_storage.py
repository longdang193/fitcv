"""Lossless storage encoding of large checkpoint JSON strings.

Only the SQLite compatibility field uses this encoding. Pipeline checkpoint
schemas, replay digests and in-process checkpoint consumers still see the
original JSON string, byte for byte.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import re
import zlib


_PREFIX = "fitcv:checkpoint:zlib:v1:"
_FAMILY = "fitcv:checkpoint:"
_MIN_BYTES = 256 * 1024
_MAX_DECODE_BYTES = 512 * 1024 * 1024


class CheckpointStorageError(ValueError):
    """Stored compressed checkpoint is invalid; never resume with empty state."""


def encode_checkpoint_for_storage(value: str | None) -> str | None:
    """Compress only large, beneficial writes; preserve ordinary legacy text."""
    # UTF-8 has at most four bytes per code point. Most small checkpoints can
    # return immediately; non-ASCII input uses the exact byte threshold below.
    if not isinstance(value, str) or len(value) < _MIN_BYTES // 4 or len(value) > _MAX_DECODE_BYTES or value.startswith(_FAMILY):
        return value
    try:
        raw = value.encode("utf-8")
        if not _MIN_BYTES <= len(raw) <= _MAX_DECODE_BYTES:
            return value
        compressed = base64.b64encode(zlib.compress(raw, level=1)).decode("ascii")
    except (MemoryError, zlib.error):
        # Compression is optional storage optimization. A recoverable resource
        # limitation does not make an otherwise valid checkpoint unwritable.
        return value
    # Fast compression is preferable to a costly extra write-side pass. The
    # explicit digest and byte length are storage integrity, not a new resume
    # digest; all existing checkpoint digests are computed on the same JSON.
    encoded = f"{_PREFIX}{len(raw)}:{hashlib.sha256(raw).hexdigest()}:{compressed}"
    return encoded if len(encoded) < len(raw) else value


def decode_checkpoint_from_storage(value: str | None) -> str | None:
    """Accept prior plain checkpoints; fail closed on a malformed envelope."""
    if not isinstance(value, str) or not value.startswith(_FAMILY):
        return value
    if not value.startswith(_PREFIX):
        raise CheckpointStorageError("checkpoint_storage_version_unsupported")
    if len(value) > _MAX_DECODE_BYTES:
        raise CheckpointStorageError("checkpoint_storage_corrupt")
    try:
        length_text, digest, text = value[len(_PREFIX):].split(":", maxsplit=2)
        if not re.fullmatch(r"[0-9]{1,9}", length_text) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("invalid checkpoint metadata")
        length = int(length_text)
        if length < _MIN_BYTES or length > _MAX_DECODE_BYTES or len(value) >= length:
            raise ValueError("invalid checkpoint size")
        # Bound allocated decompressed bytes by the writer's accepted length;
        # reject trailing streams, incomplete compression or hidden data.
        decoder = zlib.decompressobj()
        raw = decoder.decompress(base64.b64decode(text, validate=True), max_length=length + 1)
        if (len(raw) != length or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
                or hashlib.sha256(raw).hexdigest() != digest):
            raise ValueError("checkpoint digest or stream mismatch")
        return raw.decode("utf-8")
    except (ValueError, binascii.Error, zlib.error, UnicodeError) as exc:
        raise CheckpointStorageError("checkpoint_storage_corrupt") from exc
