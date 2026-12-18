from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph


DEFAULT_MAX_ROUNDS = 3
Verdict = Literal["PASS", "REVISE", "REVIEW_REQUIRED"]
Agent = Callable[[dict[str, Any]], Any]


class CvCompositionRejected(ValueError):
    """Correctable local Composer rejection containing only stage-owned feedback."""

    def __init__(self, code: str, errors: list[str]) -> None:
        super().__init__(code)
        self.errors = errors


class CvWorkflowState(TypedDict, total=False):
    job_id: str
    resume_from: str
    job_description: str
    job_title: str
    candidate_profile: dict[str, Any]
    required_sections: list[str]
    selected_evidence: list[dict[str, Any]]
    evidence_selection_summary: dict[str, Any]
    requirement_context: dict[str, Any]
    job_source_url: str
    job_source_label: str
    job_review: str
    cv_markdown: str
    verdict: Verdict | Literal[""]
    corrections: list[str]
    warnings: list[str]
    research_warnings: list[str]
    validator_warnings: list[str]
    check_errors: list[str]
    composition_errors: list[str]
    composition_error: str
    revision_count: int
    revision_budget: int
    outcome: str
    error: str


def _format_feedback_item(item: Any) -> str:
    if isinstance(item, Mapping):
        parts = [
            f"{str(k).strip()}: {str(v).strip()}"
            for k, v in item.items()
            if str(k).strip() and v is not None and str(v).strip()
        ]
        return "; ".join(parts)
    if item is None:
        return ""
    return str(item).strip()


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if not isinstance(value, (list, tuple)):
        return []
    return [formatted for item in value if (formatted := _format_feedback_item(item))]


def cv_workflow_acceptance_passes(
    check_errors: Any,
    verdict: Any,
    corrections: Any,
) -> bool:
    return (
        not _strings(check_errors)
        and str(verdict or "").strip().upper() == "PASS"
        and not _strings(corrections)
    )


def build_cv_workflow(
    researcher: Agent,
    composer: Agent,
    validator: Agent,
    *,
    checkpointer: Any | None = None,
    markdown_check: Callable[[str, list[str] | None], list[str]] | None = None,
    require_clean_markdown_for_validator: bool = False,
):
    """Compile the deterministic Researcher -> Composer -> Validator graph."""

    def research_node(state: CvWorkflowState) -> dict[str, Any]:
        result = researcher(dict(state))
        if isinstance(result, Mapping):
            review = str(result.get("job_review") or "").strip()
            warnings = _strings(result.get("warnings"))
            if not review:
                raise ValueError("researcher returned empty Markdown")
            return {"job_review": review, "research_warnings": warnings, "warnings": warnings}
        if not isinstance(result, str) or not result.strip():
            raise ValueError("researcher returned empty Markdown")
        return {"job_review": result.strip(), "research_warnings": []}

    def compose_node(state: CvWorkflowState) -> dict[str, Any]:
        revision_count = int(state.get("revision_count") or 0) + 1
        composer_state = dict(state)
        composer_state["revision_count"] = revision_count
        try:
            result = composer(composer_state)
        except CvCompositionRejected as exc:
            # Keep any earlier draft; an invalid structured response is not a
            # draft, and must never reach the Validator or renderer.
            return {
                "revision_count": revision_count,
                "composition_errors": exc.errors,
                "composition_error": str(exc),
            }
        if not isinstance(result, str):
            raise ValueError("composer returned non-text output")
        return {
            "cv_markdown": result.strip(), "revision_count": revision_count,
            "composition_errors": [], "composition_error": "",
        }

    def checks_node(state: CvWorkflowState) -> dict[str, Any]:
        from fitcv.cv_workflow.checks import check_markdown

        if state.get("composition_errors"):
            return {"check_errors": state["composition_errors"]}
        checker = markdown_check or check_markdown
        return {"check_errors": checker(str(state.get("cv_markdown") or ""), list(state.get("required_sections") or []))}

    def validate_node(state: CvWorkflowState) -> dict[str, Any]:
        if state.get("composition_errors") or (require_clean_markdown_for_validator and state.get("check_errors")):
            # A failed local gate already prevents acceptance. Do not spend a model
            # call reviewing this draft or carry a verdict from an older revision.
            return {
                "verdict": "",
                "corrections": _strings(state.get("corrections")) if state.get("composition_errors") else [],
                "validator_warnings": [],
                "warnings": _strings(state.get("research_warnings")),
            }
        raw = validator(dict(state))
        if not isinstance(raw, Mapping):
            raise ValueError("validator returned non-object verdict")
        verdict = str(raw.get("verdict") or "").strip().upper()
        if verdict not in {"PASS", "REVISE", "REVIEW_REQUIRED"}:
            raise ValueError("validator returned invalid verdict")
        corrections = _strings(raw.get("corrections"))
        if verdict == "REVISE" and not corrections:
            raise ValueError("validator REVISE verdict requires corrections")
        validator_warnings = _strings(raw.get("warnings"))
        warnings = list(dict.fromkeys([*_strings(state.get("warnings")), *validator_warnings]))
        return {
            "verdict": verdict,
            "corrections": corrections,
            "validator_warnings": validator_warnings,
            "warnings": warnings,
        }

    def route_after_validation(state: CvWorkflowState) -> str:
        budget = int(state.get("revision_budget", DEFAULT_MAX_ROUNDS))
        has_budget = int(state.get("revision_count") or 0) < budget
        needs_revision = (
            bool(state.get("check_errors"))
            or state.get("verdict") == "REVISE"
            or (state.get("verdict") == "PASS" and bool(state.get("corrections")))
        )
        if needs_revision and has_budget:
            return "compose"
        if cv_workflow_acceptance_passes(
            state.get("check_errors"), state.get("verdict"), state.get("corrections")
        ):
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
    def route_from_start(state: CvWorkflowState) -> str:
        return str(state.get("resume_from") or "researcher")

    builder.add_conditional_edges(
        START,
        route_from_start,
        {"researcher": "researcher", "composer": "composer", "validator": "checks"},
    )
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
