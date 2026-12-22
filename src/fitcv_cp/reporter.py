"""@meta
name: reporter
type: module
domain: runtime
ownership: infrastructure
responsibility:
  - Module metadata placeholder for src.fitcv_cp.reporter.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

import logging
from typing import Any, Optional

from fitcv.pipeline_contracts import JOB_OUTCOME_EVENT_STAGE
from fitcv.trace_context import build_trace_context
from fitcv_cp.sqlite_store import append_process_event
from fitcv_cp.models import ProcessEvent, build_process_event

logger = logging.getLogger(__name__)


def append_event(event: ProcessEvent, **kwargs: Any) -> dict[str, str]:
    return append_process_event(event, **kwargs)


class PipelineReporter:
    """Record canonical local process events without any external delivery."""

    def __init__(self, run_id: str) -> None:
        self._run_id = run_id

    def emit(
        self,
        stage: str,
        level: str,
        message: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> None:
        trace_context = None
        if stage != JOB_OUTCOME_EVENT_STAGE:
            trace_context = build_trace_context(f"run:{self._run_id}:stage:{stage}:message:{message}")
        event = build_process_event(
            process_type="pipeline",
            process_id=self._run_id,
            operation=stage,
            state="recorded",
            level=level,
            message=message,
            payload=dict(payload or {}),
            trace_context=trace_context,
        )
        try:
            status = append_event(event)
            if status.get("persistence_status") != "persisted":
                logger.warning(
                    "Reporter event degraded [run_id=%s stage=%s status=%s reason=%s]",
                    self._run_id,
                    stage,
                    status.get("persistence_status"),
                    status.get("degradation_reason"),
                )
        except Exception as exc:
            logger.warning("Reporter failed to write event: %s", exc)
