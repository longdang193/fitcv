from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph


MAX_EDITORIAL_REVISIONS = 1
Verdict = Literal["PASS", "REVISE", "REVIEW_REQUIRED"]
Agent = Callable[[dict[str, Any]], Any]


class CvWorkflowState(TypedDict, total=False):
    job_id: str
    job_description: str
    job_title: str
    candidate_profile: dict[str, Any]
    job_review: str
    cv_markdown: str
    verdict: Verdict
    corrections: list[str]
    warnings: list[str]
    check_errors: list[str]
    revision_count: int
    revision_budget: int
    outcome: str
    error: str


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def build_cv_workflow(
    researcher: Agent,
    composer: Agent,
    validator: Agent,
    *,
    checkpointer: Any | None = None,
):
    """Compile the deterministic Researcher -> Composer -> Validator graph."""

    def research_node(state: CvWorkflowState) -> dict[str, Any]:
        result = researcher(dict(state))
        if isinstance(result, Mapping):
            review = str(result.get("job_review") or "").strip()
            warnings = _strings(result.get("warnings"))
            if not review:
                raise ValueError("researcher returned empty Markdown")
            return {"job_review": review, "warnings": warnings}
        if not isinstance(result, str) or not result.strip():
            raise ValueError("researcher returned empty Markdown")
        return {"job_review": result.strip()}

    def compose_node(state: CvWorkflowState) -> dict[str, Any]:
        revised = bool(str(state.get("cv_markdown") or "").strip())
        revision_count = int(state.get("revision_count") or 0) + int(revised)
        composer_state = dict(state)
        composer_state["revision_count"] = revision_count
        result = composer(composer_state)
        if not isinstance(result, str):
            raise ValueError("composer returned non-text output")
        return {"cv_markdown": result.strip(), "revision_count": revision_count}

    def checks_node(state: CvWorkflowState) -> dict[str, Any]:
        from fitcv.cv_workflow.checks import check_markdown

        return {"check_errors": check_markdown(str(state.get("cv_markdown") or ""))}

    def validate_node(state: CvWorkflowState) -> dict[str, Any]:
        raw = validator(dict(state))
        if not isinstance(raw, Mapping):
            raise ValueError("validator returned non-object verdict")
        verdict = str(raw.get("verdict") or "").strip().upper()
        if verdict not in {"PASS", "REVISE", "REVIEW_REQUIRED"}:
            raise ValueError("validator returned invalid verdict")
        return {
            "verdict": verdict,
            "corrections": _strings(raw.get("corrections")),
            "warnings": _strings(raw.get("warnings")),
        }

    def route_after_validation(state: CvWorkflowState) -> str:
        budget = min(max(int(state.get("revision_budget") or 0), 0), MAX_EDITORIAL_REVISIONS)
        has_budget = int(state.get("revision_count") or 0) < budget
        needs_revision = (
            bool(state.get("check_errors"))
            or state.get("verdict") == "REVISE"
            or (state.get("verdict") == "PASS" and bool(state.get("corrections")))
        )
        if needs_revision and has_budget:
            return "compose"
        if not state.get("check_errors") and state.get("verdict") == "PASS" and not state.get("corrections"):
            return "accept"
        return "review_required"

    def accept_node(_state: CvWorkflowState) -> dict[str, Any]:
        return {"outcome": "accepted"}

    def review_node(_state: CvWorkflowState) -> dict[str, Any]:
        return {"outcome": "review_required"}

    builder = StateGraph(CvWorkflowState)
    builder.add_node("researcher", research_node)
    builder.add_node("composer", compose_node)
    builder.add_node("checks", checks_node)
    builder.add_node("validator", validate_node)
    builder.add_node("accept", accept_node)
    builder.add_node("review_required", review_node)
    builder.add_edge(START, "researcher")
    builder.add_edge("researcher", "composer")
    builder.add_edge("composer", "checks")
    builder.add_edge("checks", "validator")
    builder.add_conditional_edges(
        "validator",
        route_after_validation,
        {"compose": "composer", "accept": "accept", "review_required": "review_required"},
    )
    builder.add_edge("accept", END)
    builder.add_edge("review_required", END)
    return builder.compile(checkpointer=checkpointer)
