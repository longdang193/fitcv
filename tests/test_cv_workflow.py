from __future__ import annotations

from typing import Any

import pytest

from fitcv.cv_workflow import build_cv_workflow, check_markdown


def _base_state() -> dict[str, Any]:
    return {
        "job_id": "job-1",
        "job_description": "Build reliable data products using Python and SQL.",
        "candidate_profile": {"name": "Candidate", "skills": ["Python", "SQL"]},
        "revision_budget": 1,
    }


def test_workflow_accepts_only_after_checks_and_independent_pass() -> None:
    calls: list[str] = []

    def researcher(state: dict[str, Any]) -> str:
        calls.append("researcher")
        return "# Job review\n- Python and SQL are required."

    def composer(state: dict[str, Any]) -> str:
        calls.append("composer")
        return "# Candidate\n\n## Summary\nData professional using Python and SQL."

    def validator(state: dict[str, Any]) -> dict[str, Any]:
        calls.append("validator")
        assert state["cv_markdown"].startswith("# Candidate")
        assert state["check_errors"] == []
        return {"verdict": "PASS", "corrections": [], "warnings": []}

    result = build_cv_workflow(researcher, composer, validator).invoke(_base_state())

    assert result["outcome"] == "accepted"
    assert result["cv_markdown"].startswith("# Candidate")
    assert calls == ["researcher", "composer", "validator"]


def test_workflow_revises_same_composer_once_then_accepts() -> None:
    composer_states: list[dict[str, Any]] = []
    verdicts = iter([
        {"verdict": "REVISE", "corrections": ["Add evidence for Python claim."], "warnings": []},
        {"verdict": "PASS", "corrections": [], "warnings": []},
    ])

    def composer(state: dict[str, Any]) -> str:
        composer_states.append(dict(state))
        if state.get("cv_markdown"):
            assert state["revision_count"] == 1
            assert state["corrections"] == ["Add evidence for Python claim."]
            return "# Candidate\n\n## Summary\nBuilt data products using Python, supported by project evidence."
        return "# Candidate\n\n## Summary\nPython expert."

    workflow = build_cv_workflow(
        lambda _state: "# Job review\n- Python required.",
        composer,
        lambda _state: next(verdicts),
    )
    result = workflow.invoke(_base_state())

    assert result["outcome"] == "accepted"
    assert len(composer_states) == 2
    assert result["revision_count"] == 1


def test_mandatory_check_failure_overrides_validator_pass() -> None:
    outputs = iter([
        "# Candidate\n\n## Summary\nTODO: add summary",
        "# Candidate\n\n## Summary\nBuilt reports using verified project evidence.",
    ])
    result = build_cv_workflow(
        lambda _state: "# Job review\n- Reporting required.",
        lambda _state: next(outputs),
        lambda _state: {"verdict": "PASS", "corrections": [], "warnings": []},
    ).invoke(_base_state())

    assert result["outcome"] == "accepted"
    assert result["revision_count"] == 1


def test_unresolved_validator_result_preserves_draft_for_review() -> None:
    result = build_cv_workflow(
        lambda _state: "# Job review\n- Requirements unclear.",
        lambda _state: "# Candidate\n\n## Summary\nRelevant experience.",
        lambda _state: {"verdict": "REVIEW_REQUIRED", "corrections": [], "warnings": ["Source conflicts."]},
    ).invoke(_base_state())

    assert result["outcome"] == "review_required"
    assert result["cv_markdown"]
    assert result["warnings"] == ["Source conflicts."]


def test_technical_agent_failure_propagates_without_editorial_retry() -> None:
    def fail(_state: dict[str, Any]) -> str:
        raise RuntimeError("provider unavailable")

    with pytest.raises(RuntimeError, match="provider unavailable"):
        build_cv_workflow(fail, lambda _state: "", lambda _state: {}).invoke(_base_state())


def test_deterministic_markdown_check_rejects_empty_and_placeholders() -> None:
    assert check_markdown("")
    assert check_markdown("# Candidate\n\n## Summary\nTODO")
    assert not check_markdown("# Candidate\n\n## Summary\nBuilt reports using verified SQL evidence.")

def test_workflow_uses_enriched_description_field(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    seen: dict[str, str] = {}

    class _Graph:
        def invoke(self, state: dict[str, Any]) -> dict[str, Any]:
            seen["description"] = state["job_description"]
            return {
                "outcome": "accepted",
                "job_review": "# Job Review\n\n- Relevant requirements.",
                "cv_markdown": "# Candidate\n\n## Summary\nVerified experience.",
                "revision_count": 0,
                "verdict": "PASS",
                "check_errors": [],
                "warnings": [],
            }

    monkeypatch.setattr(runtime, "build_runtime_workflow", lambda *_args, **_kwargs: _Graph())
    monkeypatch.setattr(
        "fitcv.cv_generator.render_cv_native_acceptance",
        lambda *_args, **_kwargs: {"render_status": "pass", "page_fit_status": "pass"},
    )

    result = runtime.run_cv_workflow(
        job={"job_id": "job-1", "title": "Analyst", "description_cleaned": "Cleaned real job description."},
        profile={"name": "Candidate"},
        config={},
        artifact_dir=tmp_path,
    )

    assert result["outcome"] == "accepted"
    assert seen["description"] == "Cleaned real job description."
