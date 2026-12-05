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
    assert check_markdown("# Candidate\n\n## Education\nExpected M.Sc. graduation date: Not provided.") == [
        "unresolved_placeholder"
    ]
    assert not check_markdown("# Candidate\n\n## Summary\nBuilt reports using verified SQL evidence.")

def test_workflow_uses_enriched_description_field(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    seen: dict[str, str] = {}

    class _Graph:
        def invoke(self, state: dict[str, Any], config: dict[str, Any] | None = None) -> dict[str, Any]:
            seen["description"] = state["job_description"]
            return {
                "outcome": "accepted",
                "job_review": "# Job Review\n\n- Relevant requirements.",
                "cv_markdown": "# Candidate\n\n## Summary\nVerified experience.",
                "revision_count": 0,
                "verdict": "PASS",
                "check_errors": [],
                "warnings": ["research unavailable", "claim uncertain"],
                "research_warnings": ["research unavailable"],
                "validator_warnings": ["claim uncertain"],
                "corrections": ["Check source claim."],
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
    manifest = __import__("json").loads((tmp_path / "workflow.json").read_text(encoding="utf-8"))
    assert manifest["research_warnings"] == ["research unavailable"]
    assert manifest["validator_warnings"] == ["claim uncertain"]
    assert manifest["final_corrections"] == ["Check source claim."]


def test_agent_prompts_receive_identical_pipeline_evidence(monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    captured: dict[str, dict[str, Any]] = {}

    def invoke(prompt_id, state, _config, **_kwargs):
        captured[prompt_id] = runtime._prompt_values(state, {})
        if "validate" in prompt_id:
            return {"verdict": "PASS", "corrections": [], "warnings": []}
        return {"text": "# Candidate\n\n## Summary\nEvidence-backed."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    runtime.build_runtime_workflow({}).invoke({
        **_base_state(),
        "selected_evidence": [{"id": "ev-1", "text": "Built reports"}],
        "evidence_selection_summary": {"selected": 1},
        "requirement_context": {"coverage": {"reporting": "supported"}},
        "job_source_url": "https://example.test/jobs/1",
        "job_source_label": "source JD",
    })

    composer = captured["cv_workflow.compose.v1"]
    validator = captured["cv_workflow.validate.v1"]
    assert composer["selected_evidence"] == validator["selected_evidence"]
    assert composer["requirement_context"] == validator["requirement_context"]
    assert captured["cv_workflow.research.v1"]["job_source_url"] == "https://example.test/jobs/1"


def test_required_headings_fail_but_unrequired_sections_stay_optional() -> None:
    markdown = "# Candidate\n\n## Summary\nGrounded experience."
    assert check_markdown(markdown, ["Education"]) == ["missing_required_section:Education"]
    assert check_markdown(markdown, ["Summary"]) == []
    assert check_markdown(markdown) == []

def test_frontmatter_is_excluded_from_title_and_required_heading_checks() -> None:
    markdown = """---
name: Candidate
layout: mycvs_v1
---

# Candidate

## Summary
Grounded experience.
"""
    assert check_markdown(markdown, ["Summary"]) == []

def test_frontmatter_cannot_supply_document_title_or_required_headings() -> None:
    markdown = """---
title: '# Candidate'
section: '## Summary'
---

## Education
Grounded experience.
"""
    assert check_markdown(markdown, ["Summary"]) == [
        "missing_document_title",
        "missing_required_section:Summary",
    ]

@pytest.mark.parametrize("markdown", [
    "---\nname: [unterminated\n---\n\n# Candidate\n\n## Summary\nText",
    "---\nname: Candidate\n\n# Candidate\n\n## Summary\nText",
    "---\n- not a mapping\n---\n\n# Candidate\n\n## Summary\nText",
])
def test_malformed_or_unterminated_frontmatter_fails(markdown: str) -> None:
    assert "invalid_frontmatter" in check_markdown(markdown, ["Summary"])

def test_shared_prompt_resources_resolve_outside_repository_cwd(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    monkeypatch.chdir(tmp_path)
    resources = runtime._shared_cv_prompt_resources()

    assert resources["cv_template"].startswith("---\n---\n")
    assert "Certificate Focus requirement" in resources["cv_checklist"]

def test_rendered_agent_requests_include_shared_contract_evidence_and_revision_feedback(monkeypatch) -> None:
    from types import SimpleNamespace

    from fitcv.cv_workflow import runtime

    requests: list[Any] = []
    composer_outputs = iter([
        "---\n---\n\n# Candidate\n\n## Required Section Marker 73\nTODO: supported-summary",
        "---\n---\n\n# Candidate\n\n## Required Section Marker 73\nGrounded evidence-backed experience.",
    ])
    validator_outputs = iter([
        {"verdict": "REVISE", "corrections": ["Use verified qualifier."], "warnings": []},
        {"verdict": "PASS", "corrections": [], "warnings": []},
    ])

    def execute(request, **_kwargs):
        requests.append(request)
        if request.response_mode == "json_object":
            parsed_value = next(validator_outputs)
        elif "Job Researcher" in request.prompt:
            parsed_value = {"text": "# Job Review\n\nTarget: SOURCE-REQUIREMENT-7"}
        else:
            parsed_value = {"text": next(composer_outputs)}
        return SimpleNamespace(status="succeeded", parsed_value=parsed_value, failure=None)

    monkeypatch.setattr("fitcv.llm_runtime.execute_llm_task", execute)
    state = {
        **_base_state(),
        "job_description": "JD-MARKER-47 requires SQL.",
        "candidate_profile": {"name": "Profile-MARKER-19"},
        "selected_evidence": [{"id": "EVIDENCE-MARKER-23", "text": "Built reports."}],
        "evidence_selection_summary": {"selection_marker": "SUMMARY-MARKER-31"},
        "requirement_context": {"coverage_marker": "REQUIREMENT-MARKER-59"},
        "required_sections": ["Required Section Marker 73"],
        "job_source_url": "https://example.test/jobs/47",
        "job_source_label": "SOURCE-LABEL-47",
    }
    result = runtime.build_runtime_workflow({}).invoke(state)

    assert result["outcome"] == "accepted"
    researcher_prompt, initial_composer, first_validator, revision_composer, final_validator = [
        request.prompt for request in requests
    ]
    prompt_resources = runtime._shared_cv_prompt_resources()
    reference = prompt_resources["cv_template"]
    checklist = prompt_resources["cv_checklist"]

    assert "SOURCE-LABEL-47" in researcher_prompt
    for prompt in (initial_composer, first_validator, revision_composer, final_validator):
        assert "EVIDENCE-MARKER-23" in prompt
        assert "Profile-MARKER-19" in prompt
        assert "SUMMARY-MARKER-31" in prompt
        assert "REQUIREMENT-MARKER-59" in prompt
        assert "JD-MARKER-47" in prompt
        assert "Required Section Marker 73" in prompt
        assert reference in prompt
        assert checklist in prompt
    assert "TODO" in revision_composer
    assert "TODO" in first_validator
    assert "Use verified qualifier." in revision_composer
    assert "unresolved_placeholder" in revision_composer
    assert "Use verified qualifier." in final_validator
    assert "unresolved_placeholder" in first_validator


def test_revise_verdict_requires_corrections_without_consuming_revision() -> None:
    from fitcv.cv_workflow import runtime

    with pytest.raises(ValueError, match="requires corrections"):
        build_cv_workflow(
            lambda _state: "# Job review",
            lambda _state: "# Candidate\n\n## Summary\nGrounded.",
            lambda _state: {"verdict": "REVISE", "corrections": [], "warnings": []},
        ).invoke(_base_state())

    with pytest.raises(Exception):
        runtime.ValidationVerdict.model_validate({"verdict": "NOT_A_VERDICT", "corrections": [], "warnings": []})
    with pytest.raises(Exception):
        runtime.ValidationVerdict.model_validate({"verdict": "REVISE", "corrections": [], "warnings": []})


def test_research_and_validator_warnings_are_merged_and_retained() -> None:
    result = build_cv_workflow(
        lambda _state: {"job_review": "# Review", "warnings": ["research unavailable"]},
        lambda _state: "# Candidate\n\n## Summary\nGrounded.",
        lambda _state: {"verdict": "REVIEW_REQUIRED", "corrections": ["Check source claim."], "warnings": ["claim uncertain"]},
    ).invoke(_base_state())

    assert result["research_warnings"] == ["research unavailable"]
    assert result["validator_warnings"] == ["claim uncertain"]
    assert result["warnings"] == ["research unavailable", "claim uncertain"]
    assert result["corrections"] == ["Check source claim."]



def test_technical_failure_resumes_from_persisted_agent_outputs(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    calls: list[str] = []
    fail_validator = True

    def invoke(prompt_id, _state, _config, **_kwargs):
        nonlocal fail_validator
        stage = prompt_id.rsplit(".", 2)[1]
        calls.append(stage)
        if stage == "validate" and fail_validator:
            fail_validator = False
            raise runtime.CvWorkflowTechnicalError("validator:temporary_error")
        if stage == "validate":
            return {"verdict": "PASS", "corrections": [], "warnings": []}
        return {"text": "# Candidate\n\n## Summary\nGrounded experience." if stage == "compose" else "# Review\n\nSource: supplied JD."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    monkeypatch.setattr(
        "fitcv.cv_generator.render_cv_native_acceptance",
        lambda *_args, **_kwargs: {"render_status": "pass", "page_fit_status": "pass"},
    )
    kwargs = {
        "job": {"job_id": "resume-1", "title": "Analyst", "description": "Build reports."},
        "profile": {"name": "Candidate"},
        "config": {},
        "artifact_dir": tmp_path,
    }

    failed = runtime.run_cv_workflow(**kwargs)
    assert failed["outcome"] == "technical_failure"
    assert (tmp_path / "job_review.md").exists()
    assert (tmp_path / "cv.md").exists()
    assert calls == ["research", "compose", "validate"]

    resumed = runtime.run_cv_workflow(**kwargs)
    assert resumed["outcome"] == "accepted"
    assert calls == ["research", "compose", "validate", "validate"]



def test_terminal_artifact_reuse_checks_identity_and_markdown_integrity(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    calls: list[str] = []

    def invoke(prompt_id, _state, _config, **_kwargs):
        calls.append(prompt_id)
        if "validate" in prompt_id:
            return {"verdict": "REVIEW_REQUIRED", "corrections": [], "warnings": []}
        return {"text": "# Candidate\n\n## Summary\nGrounded." if "compose" in prompt_id else "# Review\n\nJD supplied."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    job = {"job_id": "reuse-1", "title": "Analyst", "description": "Build reports."}
    common = {"job": job, "profile": {"name": "Candidate"}, "config": {}, "artifact_dir": tmp_path}

    first = runtime.run_cv_workflow(**common, selected_evidence=[{"id": "e1"}])
    assert first["outcome"] == "review_required"
    first_call_count = len(calls)
    second = runtime.run_cv_workflow(**common, selected_evidence=[{"id": "e1"}])
    assert second["reused"] is True
    assert len(calls) == first_call_count

    (tmp_path / "cv.md").write_text("# Tampered", encoding="utf-8")
    third = runtime.run_cv_workflow(**common, selected_evidence=[{"id": "e1"}])
    assert third["reused"] is False
    assert len(calls) > first_call_count

    prior_calls = len(calls)
    runtime.run_cv_workflow(**common, selected_evidence=[{"id": "e2"}])
    assert len(calls) > prior_calls



def test_pdf_retry_reuses_accepted_markdown_without_rerunning_agents(tmp_path, monkeypatch) -> None:
    import hashlib
    from pathlib import Path
    from fitcv.cv_workflow import runtime

    agent_calls: list[str] = []
    render_calls = 0

    def invoke(prompt_id, _state, _config, **_kwargs):
        agent_calls.append(prompt_id)
        if "validate" in prompt_id:
            return {"verdict": "PASS", "corrections": [], "warnings": []}
        return {"text": "# Candidate\n\n## Summary\nGrounded." if "compose" in prompt_id else "# Review\n\nSupplied JD."}

    def render(markdown, _config, *, output_dir, artifact_name, markdown_native=False):
        nonlocal render_calls
        render_calls += 1
        if render_calls == 1:
            return {"render_status": "failed", "page_fit_status": "unresolved"}
        pdf_path = Path(output_dir) / f"{artifact_name}.pdf"
        pdf_bytes = b"%PDF-1.7\nverified output"
        pdf_path.write_bytes(pdf_bytes)
        return {
            "render_status": "pass",
            "page_fit_status": "pass",
            "artifact_pdf_path": str(pdf_path),
            "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
            "content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
            "template_sha256": "a" * 64,
            "render_config_fingerprint": "b" * 64,
            "renderer_contract_version": "fitcv_native_render_v1",
            "page_count": 1,
            "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
        }

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    monkeypatch.setattr("fitcv.cv_generator.render_cv_native_acceptance", render)
    kwargs = {
        "job": {"job_id": "pdf-retry", "title": "Analyst", "description": "Build reports."},
        "profile": {"name": "Candidate"},
        "config": {},
        "artifact_dir": tmp_path,
    }

    first = runtime.run_cv_workflow(**kwargs)
    assert first["outcome"] == "accepted"
    assert first["pdf_status"] == "failed"
    second = runtime.run_cv_workflow(**kwargs)
    assert second["pdf_status"] == "accepted"
    assert second["reused"] is True
    assert len(agent_calls) == 3
    assert render_calls == 2
