"""@meta
name: main
type: module
domain: runtime
ownership: infrastructure
responsibility:
  - Module metadata placeholder for src.fitcv_cp.main.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fitcv_cp.app import create_app
from fitcv_cp.backend_runtime import resolve_backend_runtime, set_backend_runtime
from fitcv_cp.env_defaults import load_dotenv_defaults
from fitcv_cp.sqlite_store import resolve_candidate_profile_path, startup_control_plane_database

logger = logging.getLogger(__name__)


def _ensure_safe_local_execution_mode() -> None:
    """Default to inline execution for bare local web starts on Windows."""
    if os.name != "nt":
        return
    raw = str(os.environ.get("FITCV_CP_INLINE_EXECUTION", "") or "").strip().lower()
    redis_url = str(os.environ.get("REDIS_URL", "") or "").strip()
    if not redis_url:
        if raw in {"1", "true", "yes", "on"}:
            return
        os.environ["FITCV_CP_INLINE_EXECUTION"] = "1"
        logger.warning(
            "FITCV_CP_INLINE_EXECUTION was disabled on Windows without REDIS_URL; defaulted to inline mode."
        )
        return
    if not raw:
        os.environ["FITCV_CP_INLINE_EXECUTION"] = "0"
        logger.warning(
            "FITCV_CP_INLINE_EXECUTION was unset on Windows; defaulted to queue mode (inline disabled)."
        )


def build_app() -> Any:
    load_dotenv_defaults()
    from fitcv_cp.local_storage import (
        activate_local_storage,
        is_local_mode,
        migrate_packaged_local_integration_state,
    )

    local_mode = is_local_mode()
    local_paths = None
    if local_mode:
        local_paths = activate_local_storage()
    _ensure_safe_local_execution_mode()
    runtime = resolve_backend_runtime()
    set_backend_runtime(runtime)
    redis_url = None if local_mode else os.environ.get("REDIS_URL", "redis://redis:6379/0")
    logger.info("control-plane backend mode: sqlite")
    from fitcv_cp.reporter import (
        ProcessEventDeliveryLoop,
        acquire_process_event_delivery_loop,
        release_process_event_delivery_loop,
    )

    delivery_loop = ProcessEventDeliveryLoop(limit=20)

    @asynccontextmanager
    async def lifespan(_application: Any) -> AsyncIterator[None]:
        startup_control_plane_database(
            Path(runtime.sqlite_path),
            resolve_candidate_profile_path(),
        )
        if local_mode and local_paths is not None:
            migrate_packaged_local_integration_state(local_paths)
        from fitcv_cp.reconciler import reconcile_abandoned_attempts

        try:
            reconcile_abandoned_attempts(_application.state.run_store)
        except Exception as exc:
            logger.warning("Startup run reconciliation failed: %s", exc)
        delivery_lease = acquire_process_event_delivery_loop(
            limit=20,
            loop=delivery_loop,
        )
        try:
            yield
        finally:
            release_process_event_delivery_loop(
                delivery_lease,
                final_drain=True,
                shutdown_deadline=time.monotonic() + 5.5,
            )
            from fitcv.llm_runtime import close_ranking_transport_pool

            close_ranking_transport_pool()

    application = create_app(
        redis_url=redis_url,
        backend_runtime=runtime,
        lifespan=lifespan,
    )
    if not hasattr(application, "state"):
        return application
    application.state.process_event_delivery_loop = delivery_loop

    return application


app = build_app()
