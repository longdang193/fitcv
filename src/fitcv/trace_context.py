"""Local correlation IDs for persisted run events and stage artifacts.

No network, SDK, exporter, environment settings, or background processing.
"""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Iterator

_active: ContextVar[dict[str, str] | None] = ContextVar("fitcv_local_trace", default=None)


def _id(seed: str, length: int) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:length]


def current_trace_context() -> dict[str, str] | None:
    context = _active.get()
    return dict(context) if context is not None else None


def build_trace_context(seed: str, *, parent_seed: str | None = None) -> dict[str, str]:
    return current_trace_context() or {
        "trace_id": _id(seed, 32),
        "span_id": _id(f"{seed}:span", 16),
        "parent_span_id": _id(parent_seed or f"{seed}:parent", 16),
    }


@contextmanager
def local_trace_scope(name: str, *, run_id: str) -> Iterator[dict[str, str]]:
    trace_id = _id(f"run:{run_id}", 32)
    active = _active.get()
    parent = active if active is not None and active["trace_id"] == trace_id else None
    seed = f"run:{run_id}:{name}"
    span_id = _id(f"{parent['span_id'] if parent else ''}:{seed}", 16)
    context = {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent["span_id"] if parent else "0" * 16,
    }
    token = _active.set(context)
    try:
        yield dict(context)
    finally:
        _active.reset(token)
