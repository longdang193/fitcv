"""Low-volume run events for Shortlisting, including blocking embedding work."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import Any

logger = logging.getLogger(__name__)
HEARTBEAT_SECONDS = 15.0


class ShortlistProgress:
    """Observe progress without owning retrieval decisions or provider calls."""

    def __init__(self, reporter: Any | None, total_jobs: int, backend: str) -> None:
        self.reporter = reporter
        self.total_jobs = total_jobs
        self.backend = backend
        self.backend_label = "Gemini" if backend == "google_gemini" else "embeddings"
        self.processed = 0
        self.fresh = 0
        self.reused = 0
        self._counts: Mapping[str, Any] = {}
        self._waiting = False
        self._fallback_reported = False
        self._fallback_reason_reported = False
        self._started_at = time.monotonic()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> ShortlistProgress:
        if self.reporter is not None:
            self._emit(
                "shortlist_started", "info",
                f"Shortlisting started · {self.total_jobs} jobs",
                phase="started",
            )
            if self.total_jobs:
                self._thread = threading.Thread(target=self._heartbeat, name="fitcv-shortlist-progress", daemon=True)
                self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            # A busy event store should not delay cancellation or stage settlement.
            self._thread.join(timeout=0.25)
            if self._thread.is_alive():
                return
        if exc_type is None and self.total_jobs and self.reporter is not None:
            self._report_progress("final_snapshot")

    def bind_embedding_counts(self, counts: Mapping[str, Any]) -> None:
        self._counts = counts

    @contextmanager
    def embedding_request(self) -> Iterator[None]:
        self._waiting = True
        try:
            yield
        finally:
            self._waiting = False

    def lexical_fallback(self, reason: Any = None) -> None:
        if not self._fallback_reported or (reason and not self._fallback_reason_reported):
            messages = {
                "embedding_credential_missing": "Embedding credentials are not configured in the active process",
                "credential_error": "Embedding provider rejected credentials",
                "configuration_error": "Embedding backend configuration is unavailable",
                "timeout": "Embedding request timed out",
                "connection_error": "Embedding provider connection failed",
                "rate_limited": "Embedding provider rate limited the request",
                "provider_failure": "Embedding provider request failed",
                "token_count_unavailable": "Embedding input token counting is unavailable",
                "embedding_backend_unavailable": "Embedding backend is unavailable",
            }
            safe_reason = reason if isinstance(reason, str) and reason in messages else None
            if self._fallback_reported and not safe_reason:
                return
            self._fallback_reported = True
            self._fallback_reason_reported = safe_reason is not None
            message = "Shortlisting is using lexical fallback for some comparisons"
            if safe_reason:
                message += f" ({messages[safe_reason]})"
            self._emit(
                "shortlist_lexical_fallback", "warning", message,
                phase="lexical_fallback",
                **({"embedding_failure_reason": safe_reason} if safe_reason else {}),
            )

    def _heartbeat(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            self._report_progress("heartbeat")

    def _report_progress(self, phase: str) -> None:
        counts = dict(self._counts)
        fresh = self.fresh + sum(int(counts.get(f"{side}_embedding_fresh_count") or 0) for side in ("candidate", "job"))
        reused = self.reused + sum(int(counts.get(f"{side}_embedding_reused_count") or 0) for side in ("candidate", "job"))
        processed = self.processed
        elapsed = int(time.monotonic() - self._started_at)
        waiting = self._waiting
        label = "Gemini evidence retrieval" if self.backend == "google_gemini" else "Shortlisting"
        message = f"{label} · {processed}/{self.total_jobs} jobs processed"
        if self.backend != "lexical":
            message += f" · {fresh} fresh embeddings, {reused} cache hits"
        if waiting:
            message += f" · waiting on {self.backend_label}"
        message += f" · {elapsed}s elapsed"
        self._emit(
            "shortlist_progress", "info", message, phase=phase, processed_jobs=processed,
            fresh_embeddings=fresh, reused_embeddings=reused, elapsed_seconds=elapsed, waiting_on_embedding=waiting,
        )

    def _emit(self, operation: str, level: str, message: str, **details: Any) -> None:
        if self.reporter is None:
            return
        try:
            self.reporter.emit(operation, level, message, {
                "total_jobs": self.total_jobs, "embedding_backend": self.backend, **details,
            })
        except Exception:
            # Progress is best-effort; do not make persistence a matching dependency.
            logger.warning("Could not emit Shortlisting progress event")


def shortlist_embedding_activity(config: Mapping[str, Any]) -> AbstractContextManager[None]:
    progress = config.get("_shortlist_progress")
    return progress.embedding_request() if isinstance(progress, ShortlistProgress) else nullcontext()
