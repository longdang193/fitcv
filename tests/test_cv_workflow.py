from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from fitcv.cv_workflow import build_cv_workflow, check_markdown


def _base_state() -> dict[str, Any]:
    return {
        "job_id": "job-1",
        "job_description": "Build reliable data products using Python and SQL.",
        "candidate_profile": {"name": "Candidate", "skills": ["Python", "SQL"]},
        "revision_budget": 3,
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


def test_workflow_revises_same_composer_then_accepts() -> None:
    composer_states: list[dict[str, Any]] = []
    verdicts = iter([
        {"verdict": "REVISE", "corrections": ["Add evidence for Python claim."], "warnings": []},
        {"verdict": "PASS", "corrections": [], "warnings": []},
    ])

    def composer(state: dict[str, Any]) -> str:
        composer_states.append(dict(state))
        if state.get("cv_markdown"):
            assert state["revision_count"] == 2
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
    assert result["revision_count"] == 2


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
    assert result["revision_count"] == 2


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
    assert failed["outcome"] == "not_validated"
    assert failed["attempt_id"]
    assert (tmp_path / "job_review.md").exists()
    assert (tmp_path / "cv.md").exists()
    finalized_markdown = (tmp_path / "cv.md").read_text(encoding="utf-8")
    assert "Status: NOT VALIDATED" in finalized_markdown
    assert "Validator verdict:" not in finalized_markdown
    assert failed["cv_sha256"] == hashlib.sha256(finalized_markdown.encode("utf-8")).hexdigest()
    archived_draft = tmp_path / "drafts" / failed["input_fingerprint"] / failed["attempt_id"] / "round-001.md"
    assert archived_draft.read_text(encoding="utf-8").startswith("# Candidate")
    assert calls == ["research", "compose", "validate"]

    resumed = runtime.run_cv_workflow(**kwargs)
    assert resumed["outcome"] == "accepted"
    assert resumed["attempt_id"] == failed["attempt_id"]
    assert archived_draft.read_text(encoding="utf-8").startswith("# Candidate")
    assert calls == ["research", "compose", "validate", "validate"]


def test_validator_technical_failure_on_last_configured_round_is_not_validated(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    calls: list[str] = []

    def invoke(prompt_id, _state, _config, **_kwargs):
        stage = prompt_id.rsplit(".", 2)[1]
        calls.append(stage)
        if stage == "validate":
            if calls.count("validate") == 1:
                return {"verdict": "REVISE", "corrections": ["Add supported scope."], "warnings": []}
            raise runtime.CvWorkflowTechnicalError("validator:retry_exhausted")
        return {"text": "# Candidate\n\n## Summary\nGrounded."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    result = runtime.run_cv_workflow(
        job={"job_id": "last-round-validator-failure", "title": "Analyst", "description": "Build reports."},
        profile={}, config={"cv": {"workflow": {"max_rounds": 2}}}, artifact_dir=tmp_path,
    )

    assert result["outcome"] == "not_validated"
    assert result["revision_count"] == 2
    assert result["revision_budget"] == 2
    assert result["termination_reason"] == "validator_technical_failure"
    assert "Status: NOT VALIDATED" in result["cv_markdown"]
    assert "Generation rounds: 2/2" in result["cv_markdown"]
    assert result["cv_sha256"] == hashlib.sha256(result["cv_markdown"].encode("utf-8")).hexdigest()
    assert calls == ["research", "compose", "validate", "compose", "validate"]
    assert result["cv_markdown"].strip()


def test_failed_regeneration_preserves_prior_terminal_markdown_status(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    fail_compose = False

    def invoke(prompt_id, _state, _config, **_kwargs):
        if prompt_id.endswith("validate.v1"):
            return {"verdict": "REVIEW_REQUIRED", "corrections": ["Check source."], "warnings": []}
        if prompt_id.endswith("compose.v1") and fail_compose:
            raise runtime.CvWorkflowTechnicalError("compose:temporarily_unavailable")
        return {"text": "# Candidate\n\n## Summary\nGrounded."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    kwargs = {
        "job": {"job_id": "preserve-prior", "title": "Analyst", "description": "Build reports."},
        "profile": {"name": "Candidate"},
        "config": {},
        "artifact_dir": tmp_path,
    }
    first = runtime.run_cv_workflow(**kwargs)
    fail_compose = True
    second = runtime.run_cv_workflow(**kwargs, force_regenerate=True)

    assert first["outcome"] == second["outcome"] == "review_required"
    assert second["cv_markdown"] == first["cv_markdown"]
    assert second["last_attempt_error"] == "cv_workflow.compose.v1:agent_failed" or "compose" in second["last_attempt_error"]


def test_failed_regeneration_keeps_attempt_usage_and_packet_guard_separate(tmp_path, monkeypatch) -> None:
    import json
    from fitcv.cv_workflow import runtime

    failing = False
    old_observation = {"prompt_id": "original", "evidence": {"status": "succeeded"}}
    new_observation = {"prompt_id": "cv_workflow.research.v1", "evidence": {"status": "succeeded"}}

    def invoke(prompt_id, _state, _config, **kwargs):
        if prompt_id.endswith("validate.v1"):
            return {"verdict": "REVIEW_REQUIRED", "corrections": ["Check source."], "warnings": []}
        if prompt_id.endswith("research.v1"):
            kwargs["runtime_observations"].append(new_observation if failing else old_observation)
        if prompt_id.endswith("compose.v1") and failing:
            raise runtime.CvProofPacketTooLarge(prompt_id, 700000, 655360)
        return {"text": "# Candidate\n\n## Summary\nGrounded."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    kwargs = {
        "job": {"job_id": "guard-preserve", "title": "Analyst", "description": "Build reports."},
        "profile": {"name": "Candidate"},
        "config": {},
        "artifact_dir": tmp_path,
    }
    first = runtime.run_cv_workflow(**kwargs)
    # A missing stage checkpoint forces a new research call without invalidating
    # the checksum-verified prior terminal artifact.
    (tmp_path / "workflow_stages.json").unlink()
    failing = True
    second = runtime.run_cv_workflow(**kwargs, force_regenerate=True)
    saved = json.loads((tmp_path / "workflow.json").read_text(encoding="utf-8"))
    assert first["outcome"] == second["outcome"] == "review_required"
    assert first["cv_sha256"] == second["cv_sha256"]
    assert saved["attempt_id"] == first["attempt_id"]
    assert saved["last_attempt_id"] != saved["attempt_id"]
    assert saved["llm_runtime_observations"] == [old_observation]
    assert saved["last_attempt_llm_runtime_observations"] == [new_observation]
    assert second["llm_runtime_observations"] == [new_observation]
    assert saved["last_attempt_error_code"] == "proof_packet_too_large"
    assert saved["last_attempt_error_facts"] == {
        "prompt_id": "cv_workflow.compose.v1", "prompt_bytes": 700000, "limit_bytes": 655360,
    }
    from fitcv.pipeline import _adapt_cv_workflow_result

    adapted = _adapt_cv_workflow_result(second, fit_classification="strong")
    assert adapted["status"] == "review_required"
    assert adapted["markdown_final"] == first["cv_markdown"]
    assert adapted["error"] is None  # The retained artifact itself is still usable.
    assert adapted["cv_generation_reuse_status"] == "retained_prior_artifact"
    assert adapted["last_attempt_failure"] == {
        "status": "generation_failed", "code": "proof_packet_too_large",
        "facts": saved["last_attempt_error_facts"], "attempt_id": saved["last_attempt_id"],
    }
    # A subsequent reuse is not a new failed regeneration.
    reused = runtime.run_cv_workflow(**kwargs)
    assert reused["reused"] is True
    assert "last_attempt_failure" not in _adapt_cv_workflow_result(reused, fit_classification="strong")


def test_markdown_and_pending_pdf_are_persisted_before_renderer(tmp_path, monkeypatch) -> None:
    import json
    from fitcv.cv_workflow import runtime

    def invoke(prompt_id, _state, _config, **_kwargs):
        if prompt_id.endswith("validate.v1"):
            return {"verdict": "PASS", "corrections": [], "warnings": []}
        return {"text": "# Candidate\n\n## Summary\nGrounded."}

    observed = {}

    def render(markdown, _config, *, output_dir, **_kwargs):
        manifest = json.loads((tmp_path / "workflow.json").read_text(encoding="utf-8"))
        persisted = (tmp_path / "cv.md").read_text(encoding="utf-8")
        observed.update(manifest=manifest, persisted=persisted, rendered=markdown, output_dir=output_dir)
        return {"render_status": "render_failed"}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    monkeypatch.setattr("fitcv.cv_generator.render_cv_native_acceptance", render)
    result = runtime.run_cv_workflow(
        job={"job_id": "persist-first", "title": "Analyst", "description": "Build reports."},
        profile={}, config={}, artifact_dir=tmp_path,
    )

    assert observed["manifest"]["pdf_status"] == "pending"
    assert observed["manifest"]["cv_sha256"] == hashlib.sha256(observed["persisted"].encode()).hexdigest()
    assert observed["persisted"] == observed["rendered"]
    assert Path(observed["output_dir"]).is_absolute()
    assert result["pdf_status"] == "failed"


def test_interrupted_pending_render_retries_without_upstream_agents(tmp_path, monkeypatch) -> None:
    import json
    from fitcv.cv_workflow import runtime

    calls: list[str] = []

    def invoke(prompt_id, _state, _config, **_kwargs):
        calls.append(prompt_id)
        if prompt_id.endswith("validate.v1"):
            return {"verdict": "REVIEW_REQUIRED", "corrections": [], "warnings": []}
        return {"text": "# Candidate\n\n## Summary\nGrounded."}

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    monkeypatch.setattr("fitcv.cv_generator.render_cv_native_acceptance", interrupt)
    kwargs = {
        "job": {"job_id": "resume-pending", "title": "Analyst", "description": "Build reports."},
        "profile": {}, "config": {}, "artifact_dir": tmp_path,
    }
    with pytest.raises(KeyboardInterrupt):
        runtime.run_cv_workflow(**kwargs)
    assert json.loads((tmp_path / "workflow.json").read_text(encoding="utf-8"))["pdf_status"] == "pending"
    first_agent_calls = len(calls)

    monkeypatch.setattr("fitcv.cv_generator.render_cv_native_acceptance", lambda *_a, **_k: {"render_status": "render_failed"})
    resumed = runtime.run_cv_workflow(**kwargs)

    assert resumed["reused"] is True
    assert resumed["pdf_status"] == "failed"
    assert len(calls) == first_agent_calls


def test_interrupted_not_validated_pending_render_reuses_exact_markdown(tmp_path, monkeypatch) -> None:
    import json
    from fitcv.cv_workflow import runtime

    calls: list[str] = []
    rendered: list[str] = []

    def invoke(prompt_id, _state, _config, **_kwargs):
        calls.append(prompt_id)
        if prompt_id.endswith("validate.v1"):
            raise runtime.CvWorkflowTechnicalError("validator:unavailable")
        if prompt_id.endswith("research.v1"):
            return {"text": "Job review."}
        return {"text": "# Candidate\n\n## Summary\nGrounded."}

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    monkeypatch.setattr("fitcv.cv_generator.render_cv_native_acceptance", interrupt)
    kwargs = {
        "job": {"job_id": "resume-not-validated", "title": "Analyst", "description": "Build reports."},
        "profile": {}, "config": {}, "artifact_dir": tmp_path,
    }
    with pytest.raises(KeyboardInterrupt):
        runtime.run_cv_workflow(**kwargs)

    manifest = json.loads((tmp_path / "workflow.json").read_text(encoding="utf-8"))
    markdown = (tmp_path / "cv.md").read_text(encoding="utf-8")
    assert manifest["outcome"] == "not_validated"
    assert manifest["pdf_status"] == "pending"
    initial_agent_calls = len(calls)
    monkeypatch.setattr(
        "fitcv.cv_generator.render_cv_native_acceptance",
        lambda value, *_a, **_k: rendered.append(value) or {"render_status": "render_failed"},
    )

    resumed = runtime.run_cv_workflow(**kwargs)

    assert resumed["reused"] is True
    assert resumed["outcome"] == "not_validated"
    assert rendered == [markdown]
    assert len(calls) == initial_agent_calls


def test_comment_only_composition_is_not_a_usable_canonical_cv(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    monkeypatch.setattr(
        runtime, "_invoke_agent",
        lambda prompt_id, *_a, **_k: {"verdict": "PASS", "corrections": [], "warnings": []}
        if prompt_id.endswith("validate.v1") else {"text": "<!-- no CV body"},
    )
    render_calls = []
    monkeypatch.setattr("fitcv.cv_generator.render_cv_native_acceptance", lambda *a, **k: render_calls.append(a))

    result = runtime.run_cv_workflow(
        job={"job_id": "comment-only", "title": "Analyst", "description": "Build reports."},
        profile={}, config={}, artifact_dir=tmp_path,
    )

    assert result["outcome"] == "generation_failed"
    assert result["cv_sha256"] == ""
    assert render_calls == []


def test_failed_later_composer_retains_matching_validator_feedback(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime
    rendered: list[str] = []

    def invoke(prompt_id, _state, _config, **_kwargs):
        if prompt_id.endswith("validate.v1"):
            return {"verdict": "REVISE", "corrections": ["Keep the verified SQL evidence."], "warnings": ["Source detail is limited."]}
        if prompt_id.endswith("compose.v1") and _state.get("revision_count") == 2:
            raise runtime.CvWorkflowTechnicalError("composer unavailable")
        return {"text": "# Candidate\n\n## Summary\nGrounded SQL experience."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    monkeypatch.setattr(
        "fitcv.cv_generator.render_cv_native_acceptance",
        lambda markdown, *_a, **_k: rendered.append(markdown) or {"render_status": "render_failed"},
    )
    result = runtime.run_cv_workflow(
        job={"job_id": "retain-revise", "title": "Analyst", "description": "Build reports."},
        profile={}, config={"cv": {"workflow": {"max_rounds": 2}}}, artifact_dir=tmp_path,
    )

    assert result["outcome"] == "review_required"
    assert result["termination_reason"] == "composer_technical_failure"
    assert "Keep the verified SQL evidence." in result["cv_markdown"]
    assert "Source detail is limited." in result["cv_markdown"]
    assert rendered == [result["cv_markdown"]]
    assert (tmp_path / "cv.md").read_text(encoding="utf-8") == result["cv_markdown"]


def test_failure_without_usable_markdown_retains_diagnostic(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    def invoke(prompt_id, _state, _config, **_kwargs):
        if prompt_id.endswith("compose.v1"):
            raise runtime.CvWorkflowTechnicalError("compose:provider_unavailable")
        return {"text": "# Review\n\nSupplied job description."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    result = runtime.run_cv_workflow(
        job={"job_id": "no-draft", "title": "Analyst", "description": "Build reports."},
        profile={}, config={}, artifact_dir=tmp_path,
    )

    assert result["outcome"] == "generation_failed"
    assert "compose" in result["error"]
    assert not (tmp_path / "cv.md").exists()


def test_changed_inputs_never_reuse_previous_accepted_markdown_after_failure(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    fail_composer = False

    def invoke(prompt_id, _state, _config, **_kwargs):
        if prompt_id.endswith("compose.v1") and fail_composer:
            raise runtime.CvWorkflowTechnicalError("compose:provider_unavailable")
        if prompt_id.endswith("validate.v1"):
            return {"verdict": "PASS", "corrections": [], "warnings": []}
        if prompt_id.endswith("compose.v1"):
            return {"text": "# Candidate\n\n## Summary\nOld input content."}
        return {"text": "# Review\n\nOriginal job requirements."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    first = runtime.run_cv_workflow(
        job={"job_id": "fingerprint-change", "title": "Analyst", "description": "Old input."},
        profile={}, config={}, artifact_dir=tmp_path,
    )
    fail_composer = True

    second = runtime.run_cv_workflow(
        job={"job_id": "fingerprint-change", "title": "Analyst", "description": "Changed input."},
        profile={}, config={}, artifact_dir=tmp_path,
    )

    assert first["outcome"] == "accepted"
    assert second["input_fingerprint"] != first["input_fingerprint"]
    assert second["outcome"] == "generation_failed"
    assert "Old input content" not in second.get("cv_markdown", "")


def test_stale_disk_markdown_is_not_returned_when_manifest_checksum_mismatches(tmp_path, monkeypatch) -> None:
    import json
    from fitcv.cv_workflow import runtime

    monkeypatch.setattr(runtime, "_invoke_agent", lambda prompt_id, *_args, **_kwargs: (
        {"text": "# Review\n\nCurrent job."} if "research" in prompt_id
        else (_ for _ in ()).throw(runtime.CvWorkflowTechnicalError("composer:offline"))
    ))
    fingerprint = runtime._workflow_fingerprint(
        "stale-checksum", "Current job.", {}, selected_evidence=[],
        evidence_selection_summary={}, requirement_context={}, config={},
        job_title="", source_url="", source_label="job description",
    )
    (tmp_path / "cv.md").write_text("# Stale CV\n\n## Summary\nOld content.\n", encoding="utf-8")
    (tmp_path / "job_review.md").write_text("Current job.", encoding="utf-8")
    (tmp_path / "workflow.json").write_text(json.dumps({
        "outcome": "accepted", "input_fingerprint": fingerprint,
        "cv_sha256": "0" * 64, "job_review_sha256": "0" * 64,
    }), encoding="utf-8")

    result = runtime.run_cv_workflow(
        job={"job_id": "stale-checksum", "title": "Analyst", "description": "Current job."},
        profile={}, config={}, artifact_dir=tmp_path,
    )

    assert result["outcome"] == "generation_failed"
    assert "Stale CV" not in result.get("cv_markdown", "")


def test_manifest_pdf_update_failure_does_not_fail_accepted_markdown(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    def invoke(prompt_id, *_args, **_kwargs):
        if "validate" in prompt_id:
            return {"verdict": "PASS", "corrections": [], "warnings": []}
        if "compose" in prompt_id:
            return {"text": "# Candidate\n\n## Summary\nCurrent content."}
        return {"text": "# Review\n\nCurrent job."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    original_replace = Path.replace

    def fail_manifest_replace(path, target):
        if target.name == "workflow.json":
            raise OSError("manifest unavailable")
        return original_replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_manifest_replace)
    result = runtime.run_cv_workflow(
        job={"job_id": "manifest-failure", "title": "Analyst", "description": "Current job."},
        profile={}, config={}, artifact_dir=tmp_path,
    )

    assert result["outcome"] == "accepted"
    assert result["cv_markdown"].startswith("# Candidate")


def test_pass_checkpoint_with_missing_required_section_is_not_recovered_as_accepted(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    monkeypatch.setattr("fitcv.validator.resolve_effective_cv_section_names", lambda *_args, **_kwargs: ["Experience"])

    def invoke(prompt_id, _state, _config, **_kwargs):
        if prompt_id.endswith("validate.v1"):
            return {"verdict": "PASS", "corrections": [], "warnings": []}
        if prompt_id.endswith("compose.v1"):
            return {"text": "# Candidate\n\n## Summary\nGrounded."}
        return {"text": "# Review\n\nJob requirements."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    original_build = runtime.build_runtime_workflow

    class FailAfterGraph:
        def __init__(self, graph):
            self.graph = graph

        def invoke(self, state, *, config):
            result = self.graph.invoke(state, config=config)
            assert result["check_errors"] == ["missing_required_section:Experience"]
            raise runtime.CvWorkflowTechnicalError("post-validator:temporary_failure")

    monkeypatch.setattr(
        runtime,
        "build_runtime_workflow",
        lambda *args, **kwargs: FailAfterGraph(original_build(*args, **kwargs)),
    )
    result = runtime.run_cv_workflow(
        job={"job_id": "invalid-pass-checkpoint", "title": "Analyst", "description": "Build reports."},
        profile={}, config={"cv": {"workflow": {"max_rounds": 1}}}, artifact_dir=tmp_path,
    )

    assert result["outcome"] == "review_required"
    assert "missing_required_section:Experience" in result["cv_markdown"]


def test_optional_pdf_read_failure_returns_no_pdf_without_raising(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow.runtime import read_optional_pdf_artifact

    pdf_path = tmp_path / "unreadable.pdf"
    pdf_path.write_bytes(b"%PDF-1.7")
    original_read_bytes = Path.read_bytes

    def fail_pdf_read(path: Path) -> bytes:
        if path == pdf_path:
            raise PermissionError("PDF is temporarily unavailable")
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", fail_pdf_read)

    assert read_optional_pdf_artifact(str(pdf_path)) is None



def test_terminal_artifact_reuse_checks_identity_and_markdown_integrity(tmp_path, monkeypatch) -> None:
    import hashlib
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
    assert hashlib.sha256(first["cv_markdown"].encode("utf-8")).hexdigest() == first["cv_sha256"]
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


def test_workflow_uses_configured_total_round_budget_and_stops_on_acceptance() -> None:
    composer_calls = 0
    validator_calls = 0

    def composer(_state: dict[str, Any]) -> str:
        nonlocal composer_calls
        composer_calls += 1
        return f"# Candidate\n\n## Summary\nVerified draft {composer_calls}."

    def validator(_state: dict[str, Any]) -> dict[str, Any]:
        nonlocal validator_calls
        validator_calls += 1
        if validator_calls < 3:
            return {"verdict": "REVISE", "corrections": ["Include supported achievement details."]}
        return {"verdict": "PASS", "corrections": []}

    result = build_cv_workflow(
        lambda _state: "# Research\n\nJD supplied.", composer, validator
    ).invoke({**_base_state(), "revision_budget": 3})
    assert result["outcome"] == "accepted"
    assert result["revision_count"] == composer_calls == validator_calls == 3


def test_runtime_pass_with_feedback_terminates_without_an_editorial_round(monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    calls: list[str] = []

    def invoke(prompt_id, _state, _config, **_kwargs):
        stage = prompt_id.rsplit(".", 2)[1]
        calls.append(stage)
        if stage == "validate":
            return {"verdict": "PASS", "corrections": ["Optional note"], "warnings": []}
        return {"text": "# Candidate\n\n## Summary\nGrounded."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    result = runtime.build_runtime_workflow({}).invoke({**_base_state(), "revision_budget": 3})

    assert result["outcome"] == "accepted"
    assert result["revision_count"] == 1
    assert calls == ["research", "compose", "validate"]


def test_validator_feedback_comment_is_escaped_and_deterministic() -> None:
    import hashlib
    from fitcv.cv_workflow.runtime import _append_validator_feedback

    markdown = "# Candidate\n\n## Summary\nGrounded."
    result = {
        "verdict": "REVISE",
        "outcome": "review_required",
        "revision_count": 3,
        "revision_budget": 3,
        "corrections": ["Literal <!-- hidden --> marker"],
        "warnings": [],
    }

    finalized = _append_validator_feedback(markdown, result)
    assert finalized == _append_validator_feedback(markdown, result)
    assert "&lt;!&#45;&#45;" in finalized and "&#45;&#45;&gt;" in finalized
    assert "Status: REVIEW REQUIRED" in finalized
    assert "Validator verdict: REVISE" in finalized
    assert "Generation rounds: 3/3" in finalized
    assert "Termination reason: budget exhausted" in finalized
    assert "Suggested corrections:" in finalized
    assert hashlib.sha256(finalized.encode("utf-8")).hexdigest() != hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    assert _append_validator_feedback(markdown, {}) == markdown


def test_workflow_max_rounds_must_be_positive_integer() -> None:
    from fitcv.cv_workflow.runtime import _max_rounds

    assert _max_rounds({}) == 3
    assert _max_rounds({"cv": {"workflow": {"max_rounds": 2}}}) == 2
    for value in (0, -1, True, 1.5, "3"):
        with pytest.raises(ValueError, match="cv.workflow.max_rounds must be a positive integer"):
            _max_rounds({"cv": {"workflow": {"max_rounds": value}}})


def test_semantic_prompts_require_supported_dimensions_and_omission_recovery() -> None:
    from fitcv.cv_workflow import runtime
    from fitcv.cv_workflow.runtime import _shared_cv_prompt_resources
    from fitcv.prompts.renderer import render_prompt

    resources = _shared_cv_prompt_resources()
    composer = render_prompt("cv_workflow.compose.v1", runtime._prompt_values(_base_state(), {}, resources)).text
    validator = render_prompt("cv_workflow.validate.v1", runtime._prompt_values(_base_state(), {}, resources)).text
    assert "business or technical impact" in composer and "business or technical impact" in validator
    assert "never fabricate facts or metrics" in composer
    assert "Omit a dimension only when the supplied evidence does not support it" in composer
    assert "do not flag a dimension that sources genuinely lack" in validator
    assert "Do not demand unsupported metrics or invented claims" in validator
    validator = render_prompt("cv_workflow.validate.v1", runtime._prompt_values(_base_state(), {}, resources)).text
    assert "available source detail" in validator


def test_explicit_regeneration_reuses_research_but_bypasses_terminal_draft(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    calls: list[str] = []
    outputs = iter(["# Candidate\n\n## Summary\nInitial grounded draft.", "# Candidate\n\n## Summary\nImproved grounded draft."])

    def invoke(prompt_id, _state, _config, **_kwargs):
        stage = prompt_id.rsplit(".", 2)[1]
        calls.append(stage)
        if stage == "validate":
            return {"verdict": "REVIEW_REQUIRED", "corrections": [], "warnings": ["Needs review."]}
        if stage == "compose":
            return {"text": next(outputs)}
        return {"text": "# Job Research\n\nVerified JD."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    kwargs = {"job": {"job_id": "regen-1", "title": "Analyst", "description": "Build reports."}, "profile": {}, "config": {}, "artifact_dir": tmp_path}
    first = runtime.run_cv_workflow(**kwargs)
    assert first["outcome"] == "review_required"
    result = runtime.run_cv_workflow(**kwargs, force_regenerate=True)
    assert result["outcome"] == "review_required"
    assert "Improved grounded draft." in result["cv_markdown"]
    assert result["attempt_id"] != first["attempt_id"]
    assert (tmp_path / "drafts" / first["input_fingerprint"] / first["attempt_id"] / "round-001.md").exists()
    assert (tmp_path / "drafts" / result["input_fingerprint"] / result["attempt_id"] / "round-001.md").exists()
    assert calls == ["research", "compose", "validate", "compose", "validate"]


def test_composer_recovers_verified_omission_from_validator_feedback() -> None:
    drafts: list[str] = []
    corrections = ["Experience excerpt `Prepared monthly reports`: source `Automated monthly reporting with Python`, reducing manual reconciliation. Add supported method and impact."]

    def composer(state: dict[str, Any]) -> str:
        if state.get("cv_markdown"):
            assert state["corrections"] == corrections
            revised = "# Candidate\n\n## Summary\nAutomated monthly reporting with Python, reducing manual reconciliation."
            drafts.append(revised)
            return revised
        draft = "# Candidate\n\n## Summary\nPrepared monthly reports."
        drafts.append(draft)
        return draft

    def validator(state: dict[str, Any]) -> dict[str, Any]:
        if "Automated monthly reporting" not in state["cv_markdown"]:
            return {"verdict": "REVISE", "corrections": corrections, "warnings": []}
        return {"verdict": "PASS", "corrections": [], "warnings": []}

    result = build_cv_workflow(
        lambda _state: "# Job Research\n\nReporting role.", composer, validator
    ).invoke({
        **_base_state(),
        "candidate_profile": {"experience": [{"text": "Automated monthly reporting with Python, reducing manual reconciliation."}]},
        "selected_evidence": [{"evidence_id": "exp-1", "text": "Automated monthly reporting with Python, reducing manual reconciliation."}],
    })
    assert result["outcome"] == "accepted"
    assert len(drafts) == 2
    assert "reducing manual reconciliation" in drafts[-1]


def test_round_exhaustion_preserves_latest_draft_and_validator_feedback() -> None:
    correction = "Add verified project impact from source `proj-2`."
    result = build_cv_workflow(
        lambda _state: "# Research\n\nJD supplied.",
        lambda _state: "# Candidate\n\n## Summary\nGrounded current draft.",
        lambda _state: {"verdict": "REVISE", "corrections": [correction], "warnings": []},
    ).invoke({**_base_state(), "revision_budget": 1})
    assert result["outcome"] == "review_required"
    assert result["cv_markdown"].endswith("Grounded current draft.")
    assert result["corrections"] == [correction]
    assert result["revision_count"] == 1


def test_runtime_archives_each_round_and_terminal_review_state(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    compose_count = 0

    def invoke(prompt_id, _state, _config, **_kwargs):
        nonlocal compose_count
        if "compose" in prompt_id:
            compose_count += 1
            return {"text": f"# Candidate\n\n## Summary\nDraft {compose_count}."}
        if "validate" in prompt_id:
            return {"verdict": "REVISE", "corrections": [f"Use verified evidence {compose_count}."], "warnings": []}
        return {"text": "# Review\n\nJD supplied."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    result = runtime.run_cv_workflow(
        job={"job_id": "draft-archive", "title": "Analyst", "description": "Build reports."},
        profile={"name": "Candidate"},
        config={"cv": {"workflow": {"max_rounds": 2}}},
        artifact_dir=tmp_path,
    )

    draft_dir = tmp_path / "drafts" / result["input_fingerprint"] / result["attempt_id"]
    assert sorted(path.name for path in draft_dir.glob("round-*.md")) == ["round-001.md", "round-002.md"]
    assert "Draft 1." in (draft_dir / "round-001.md").read_text(encoding="utf-8")
    assert "Draft 2." in (draft_dir / "round-002.md").read_text(encoding="utf-8")
    inventory = __import__("json").loads((draft_dir / "inventory.json").read_text(encoding="utf-8"))
    assert [entry["round"] for entry in inventory["rounds"]] == [1, 2]
    terminal = __import__("json").loads((draft_dir / "terminal.json").read_text(encoding="utf-8"))
    assert terminal["outcome"] == "review_required"
    assert terminal["verdict"] == "REVISE"
    assert terminal["round"] == 2
    assert terminal["corrections"] == ["Use verified evidence 2."]

def test_pass_with_corrections_is_not_accepted_until_corrected() -> None:
    drafts = iter(["# Candidate\n\n## Summary\nIncomplete draft.", "# Candidate\n\n## Summary\nVerified complete draft."])
    verdicts = iter([
        {"verdict": "PASS", "corrections": ["Recover cited supported impact detail."], "warnings": []},
        {"verdict": "PASS", "corrections": [], "warnings": []},
    ])
    result = build_cv_workflow(
        lambda _state: "# Research\n\nJD supplied.",
        lambda _state: next(drafts),
        lambda _state: next(verdicts),
    ).invoke(_base_state())
    assert result["outcome"] == "accepted"
    assert result["revision_count"] == 2
    assert result["cv_markdown"].endswith("Verified complete draft.")


def test_validator_normalizes_structured_correction_objects_and_case(monkeypatch) -> None:
    from fitcv.cv_workflow import runtime
    from fitcv.llm_runtime import LlmAdapterResponse

    monkeypatch.setenv("FITCV_LLM_API_KEY", "test-key")

    structured_payload = {
        "verdict": " revise ",
        "corrections": [
            {
                "section": "Experience",
                "problem": "Missing supported scale metric",
                "evidence": "Source lists 10k req/s",
                "change": "Add 10k req/s to bullet 1",
            }
        ],
        "warnings": [{"section": "Skills", "note": "Optional JD keyword omitted"}],
        "summary": "One material correction required.",
    }
    parsed = runtime.ValidationVerdict.model_validate(structured_payload)
    assert parsed.verdict == "REVISE"
    assert len(parsed.corrections) == 1
    assert "Experience" in parsed.corrections[0]
    assert "Missing supported scale metric" in parsed.corrections[0]
    assert len(parsed.warnings) == 1
    assert "Skills" in parsed.warnings[0]

    pass_payload = {"verdict": "pass", "corrections": None, "warnings": None}
    parsed_pass = runtime.ValidationVerdict.model_validate(pass_payload)
    assert parsed_pass.verdict == "PASS"
    assert parsed_pass.corrections == []
    assert parsed_pass.warnings == []

    # Invalid verdicts and empty REVISE corrections must still fail closed.
    with pytest.raises(Exception):
        runtime.ValidationVerdict.model_validate({"verdict": "REVISE", "corrections": [{}], "warnings": []})

    out = runtime._invoke_agent(
        "cv_workflow.validate.v1",
        _base_state(),
        {
            "cv_generation_model": "cx/gpt-6-luna",
            "control_plane": {
                "providers": {"openai_compatible": {"base_url": "http://127.0.0.1:20128/v1", "auth_mode": "none"}},
                "model_routing": {"parts": {"cv_generation_structured_write": {"provider": "openai_compatible", "model": "cx/gpt-6-luna"}}},
            },
        },
        structured=True,
        adapter=lambda _req, _route, _key: LlmAdapterResponse(adapter="test", runtime_path="test", raw_text=__import__("json").dumps(structured_payload)),
    )
    assert out["verdict"] == "REVISE"
    assert len(out["corrections"]) == 1
    assert len(out["warnings"]) == 1


def test_mycvs_workflow_derives_required_sections_from_profile(tmp_path, monkeypatch) -> None:
    from fitcv.config import apply_cv_compatibility_projection
    from fitcv.cv_workflow import runtime

    config = apply_cv_compatibility_projection(
        {
            "cv": {
                "renderer": {"strategy": "mycvs_v1"},
                "workflow": {"max_rounds": 1},
            }
        }
    )
    seen_required: list[list[str]] = []

    def invoke(prompt_id, state, cfg, **_kwargs):
        if "research" in prompt_id:
            return {"text": "# Job Review\n\n- Python required."}
        if "compose" in prompt_id:
            seen_required.append(list(state.get("required_sections") or []))
            assert prompt_id == "cv_workflow.compose.v3"
            return {"summary": "Data professional using Python.", "skills": {"programming": ["Python"]}}
        return {"verdict": "PASS", "corrections": [], "warnings": []}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    monkeypatch.setattr(
        "fitcv.cv_generator.render_cv_native_acceptance",
        lambda *_args, **_kwargs: {"render_status": "pass", "page_fit_status": "pass"},
    )

    no_cert_result = runtime.run_cv_workflow(
        job={"job_id": "job-no-certs", "title": "Analyst", "description": "Use Python."},
        profile={"name": "Candidate", "skills": ["Python"], "certifications": []},
        config=config,
        artifact_dir=tmp_path / "no-certs",
    )
    assert no_cert_result["outcome"] == "accepted"
    assert seen_required[-1] == ["Summary", "Skills"]

    with_cert_result = runtime.run_cv_workflow(
        job={"job_id": "job-with-certs", "title": "Analyst", "description": "Use Python."},
        profile={
            "name": "Candidate",
            "skills": ["Python"],
            "certifications": [{"name": "AWS Certified Developer", "issuer": "AWS", "year": 2025}],
        },
        config=config,
        artifact_dir=tmp_path / "with-certs",
    )
    assert with_cert_result["outcome"] == "accepted"
    assert "Certificates" in seen_required[-1]
    assert "## Certificates" in with_cert_result["cv_markdown"]
    assert "AWS Certified Developer" in with_cert_result["cv_markdown"]
    assert not with_cert_result["check_errors"]

    europass_config = {
        "cv": {"renderer": {"strategy": "europass"}},
        "required_cv_sections": ["Summary", "Certifications", "Skills"],
    }
    assert runtime._prompt_values({"candidate_profile": {"name": "Candidate"}}, europass_config)["required_sections"] == [
        "Summary",
        "Skills",
    ]


@pytest.mark.render_acceptance
def test_mycvs_render_proof_resolves_template_sha256_outside_repository_cwd(tmp_path, monkeypatch) -> None:
    import hashlib
    from pathlib import Path

    from fitcv.config import apply_cv_compatibility_projection
    from fitcv.cv_workflow import runtime
    from fitcv_cp.run_artifact_contracts import verify_render_proof

    repo_root = Path(__file__).resolve().parents[1]
    expected_template_sha256 = hashlib.sha256((repo_root / "templates" / "cv_template.md").read_bytes()).hexdigest()

    monkeypatch.chdir(tmp_path)
    config = apply_cv_compatibility_projection(
        {
            "cv": {
                "preset": "mycvs",
                "renderer": {"strategy": "mycvs_v1"},
                "workflow": {"max_rounds": 1},
            }
        }
    )

    def invoke(prompt_id, _state, _cfg, **_kwargs):
        if "research" in prompt_id:
            return {"text": "# Job Review\n\n- Python required."}
        if "compose" in prompt_id:
            assert prompt_id == "cv_workflow.compose.v3"
            return {
                "summary": "Data professional using Python and SQL.",
                "skills": {"programming": ["Python", "SQL"]},
            }
        return {"verdict": "PASS", "corrections": [], "warnings": []}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    artifact_dir = (
        Path("artifacts") / "live_run_relative-render-test" / "cv" / "job-pdf-1" / "prompt-first-workflow"
    )
    result = runtime.run_cv_workflow(
        job={"job_id": "job-pdf-1", "title": "Analyst", "description": "Use Python and SQL."},
        profile={"name": "Candidate Name", "skills": ["Python", "SQL"]},
        config=config,
        artifact_dir=artifact_dir,
    )

    assert result["outcome"] == "accepted"
    assert result["pdf_status"] == "accepted"
    render = result["render_acceptance"]
    assert render["template_sha256"] == expected_template_sha256
    assert Path(render["artifact_pdf_path"]).resolve() == (artifact_dir / "cv.pdf").resolve()
    pdf_bytes = (artifact_dir / "cv.pdf").read_bytes()
    assert pdf_bytes.startswith(b"%PDF-")
    proof = verify_render_proof(
        render,
        content_checksum=result["cv_sha256"],
        artifact_bytes=pdf_bytes,
    )
    assert proof.verified is True

    failed_render = {**render, "render_status": "render_failed"}
    failed_proof = verify_render_proof(
        failed_render,
        content_checksum=result["cv_sha256"],
        artifact_bytes=pdf_bytes,
    )
    assert failed_proof.verified is False
    assert failed_proof.reason == "render_check_failed"


def test_review_required_and_not_validated_render_pdf_and_preserve_markdown_on_pdf_failure(
    tmp_path, monkeypatch
) -> None:
    import hashlib
    from pathlib import Path
    from fitcv.cv_workflow import runtime

    agent_calls: list[str] = []
    mode = {"verdict": "REVIEW_REQUIRED", "fail_pdf": False}

    def invoke(prompt_id, _state, _config, **_kwargs):
        agent_calls.append(prompt_id)
        if "validate" in prompt_id:
            if mode["verdict"] == "TECH_FAIL":
                raise runtime.CvWorkflowTechnicalError("validator:retry_exhausted")
            return {"verdict": "REVIEW_REQUIRED", "corrections": ["Verify claim."], "warnings": ["Needs review"]}
        return {"text": "# Candidate\n\n## Summary\nGrounded." if "compose" in prompt_id else "# Review\n\nJD."}

    def render(markdown, _config, *, output_dir, artifact_name, markdown_native=False):
        assert markdown_native is True
        if mode["fail_pdf"]:
            return {"render_status": "render_failed", "renderer_status": "render_failed"}
        pdf_path = Path(output_dir) / f"{artifact_name}.pdf"
        pdf_bytes = b"%PDF-1.7\nreview-pdf"
        pdf_path.write_bytes(pdf_bytes)
        return {
            "render_status": "pass",
            "renderer_status": "rendered",
            "page_count": 2,
            "page_fit_status": "fail",
            "artifact_pdf_path": str(pdf_path),
            "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
            "content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
            "template_sha256": "a" * 64,
            "render_config_fingerprint": "b" * 64,
            "renderer_contract_version": "fitcv_native_render_v1",
            "page_geometry": {"pages": 2, "width": 595.28, "height": 841.89, "rotation": 0},
        }

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    monkeypatch.setattr("fitcv.cv_generator.render_cv_native_acceptance", render)

    # 1) review_required with failed PDF preserves canonical Markdown, then PDF-only reuse retries with 0 agent calls.
    mode["fail_pdf"] = True
    dir_rev = tmp_path / "rev"
    first = runtime.run_cv_workflow(
        job={"job_id": "rev-1", "title": "Analyst", "description": "Build reports."},
        profile={"name": "Candidate"},
        config={},
        artifact_dir=dir_rev,
    )
    assert first["outcome"] == "review_required"
    assert first["pdf_status"] == "failed"
    expected_sha = first["cv_sha256"]
    assert (dir_rev / "cv.md").read_text(encoding="utf-8") == first["cv_markdown"]
    calls_before_retry = len(agent_calls)

    mode["fail_pdf"] = False
    retried = runtime.run_cv_workflow(
        job={"job_id": "rev-1", "title": "Analyst", "description": "Build reports."},
        profile={"name": "Candidate"},
        config={},
        artifact_dir=dir_rev,
    )
    assert retried["reused"] is True
    assert retried["outcome"] == "review_required"
    assert retried["pdf_status"] == "accepted"
    assert retried["cv_sha256"] == expected_sha
    assert len(agent_calls) == calls_before_retry

    # 2) not_validated with successful non-one-page PDF persists both MD and PDF proof.
    mode["verdict"] = "TECH_FAIL"
    dir_unval = tmp_path / "unval"
    unval = runtime.run_cv_workflow(
        job={"job_id": "unval-1", "title": "Analyst", "description": "Build reports."},
        profile={"name": "Candidate"},
        config={},
        artifact_dir=dir_unval,
    )
    assert unval["outcome"] == "not_validated"
    assert unval["pdf_status"] == "accepted"
    assert unval["cv_sha256"] == hashlib.sha256((dir_unval / "cv.md").read_text(encoding="utf-8").encode("utf-8")).hexdigest()


class _WorkflowCancelled(Exception):
    pass


def test_run_cv_workflow_cancels_between_workflow_nodes(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    calls: list[str] = []
    cancelled = False

    def invoke(prompt_id, _state, _config, **_kwargs):
        nonlocal cancelled
        stage = prompt_id.rsplit(".", 2)[1]
        calls.append(stage)
        if stage == "research":
            cancelled = True
            return {"text": "# Review\n\nJD."}
        if stage == "compose":
            return {"text": "# Candidate\n\n## Summary\nGrounded."}
        return {"verdict": "PASS", "corrections": [], "warnings": []}

    def check_cancelled() -> None:
        if cancelled:
            raise _WorkflowCancelled("cancelled after research")

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    with pytest.raises(_WorkflowCancelled, match="cancelled after research"):
        runtime.run_cv_workflow(
            job={"job_id": "cancel-nodes-1", "title": "Analyst", "description": "Build reports."},
            profile={},
            config={},
            artifact_dir=tmp_path,
            cancellation_callback=check_cancelled,
        )

    assert calls == ["research"]
    assert not (tmp_path / "cv.md").exists()
    assert not (tmp_path / "workflow.json").exists()


def test_run_cv_workflow_cancels_before_revision_round(tmp_path, monkeypatch) -> None:
    from fitcv.cv_workflow import runtime

    calls: list[str] = []
    cancelled = False

    def invoke(prompt_id, _state, _config, **_kwargs):
        nonlocal cancelled
        stage = prompt_id.rsplit(".", 2)[1]
        calls.append(stage)
        if stage == "validate":
            cancelled = True
            return {"verdict": "REVISE", "corrections": ["Add concrete SQL scope."], "warnings": []}
        if stage == "compose":
            return {"text": "# Candidate\n\n## Summary\nDraft 1."}
        return {"text": "# Review\n\nJD."}

    def check_cancelled() -> None:
        if cancelled:
            raise _WorkflowCancelled("cancelled after validator")

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    with pytest.raises(_WorkflowCancelled, match="cancelled after validator"):
        runtime.run_cv_workflow(
            job={"job_id": "cancel-revise-1", "title": "Analyst", "description": "Build reports."},
            profile={},
            config={"cv": {"workflow": {"max_rounds": 2}}},
            artifact_dir=tmp_path,
            cancellation_callback=check_cancelled,
        )

    assert calls == ["research", "compose", "validate"]


def test_run_cv_workflow_propagates_cancellation_through_llm_retry_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv.cv_workflow import runtime
    from fitcv import llm_runtime
    from fitcv.llm_runtime import LlmAdapterError
    from fitcv.runtime_routing import LlmRouting

    cancelled = False
    attempts = 0
    sleep_slices: list[float] = []

    def adapter(_request, _route, _api_key):
        nonlocal attempts
        attempts += 1
        raise LlmAdapterError("adapter_timeout", "timed out", retryable=True)

    def check_cancelled() -> None:
        if cancelled:
            raise _WorkflowCancelled("cancelled in llm retry")

    route = LlmRouting(
        provider="openai_compatible",
        base_url="https://provider.example/v1",
        wire_api="responses",
        model="cx/test-model",
        timeout_seconds=12.0,
    )
    monkeypatch.setattr("fitcv.runtime_routing.resolve_llm_routing", lambda *_a, **_k: route)
    monkeypatch.setattr("fitcv.llm_runtime.resolve_llm_api_key", lambda *_a, **_k: "secret")
    config = {
        "runtime_inputs": {
            "system_settings_snapshot": {
                "maximum_attempts": 3,
                "initial_backoff_seconds": 5.0,
            }
        }
    }

    real_backoff = llm_runtime._sleep_with_cancellation

    def cancel_during_first_sleep(seconds: float) -> None:
        nonlocal cancelled
        assert attempts == 1
        sleep_slices.append(seconds)
        cancelled = True

    def controlled_backoff(seconds, cancellation_callback):
        real_backoff(seconds, cancellation_callback, sleep_fn=cancel_during_first_sleep)

    monkeypatch.setattr(llm_runtime, "_sleep_with_cancellation", controlled_backoff)
    with pytest.raises(_WorkflowCancelled, match="cancelled in llm retry"):
        runtime.run_cv_workflow(
            job={"job_id": "cancel-llm-1", "title": "Analyst", "description": "Build reports."},
            profile={},
            config=config,
            artifact_dir=tmp_path,
            adapter=adapter,
            cancellation_callback=check_cancelled,
        )

    assert attempts == 1
    assert len(sleep_slices) == 1 and 0 < sleep_slices[0] < 5
    assert not (tmp_path / "workflow.json").exists()


def test_run_cv_workflow_cancels_before_pdf_rendering_preserving_pending_markdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from fitcv.cv_workflow import runtime

    cancelled = False
    render_calls: list[str] = []

    def invoke(prompt_id, _state, _config, **_kwargs):
        if prompt_id.endswith("validate.v1"):
            return {"verdict": "PASS", "corrections": [], "warnings": []}
        return {"text": "# Candidate\n\n## Summary\nGrounded." if "compose" in prompt_id else "# Review\n\nJD."}

    original_write_text = Path.write_text

    def flip_cancel_on_cv_write(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        nonlocal cancelled
        written = original_write_text(self, data, *args, **kwargs)
        if self.name == "cv.md":
            cancelled = True
        return written

    def check_cancelled() -> None:
        if cancelled:
            raise _WorkflowCancelled("cancelled before render")

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    monkeypatch.setattr(Path, "write_text", flip_cancel_on_cv_write)
    monkeypatch.setattr(
        "fitcv.cv_generator.render_cv_native_acceptance",
        lambda md, *_a, **_k: render_calls.append(md) or {"render_status": "pass"},
    )

    with pytest.raises(_WorkflowCancelled, match="cancelled before render"):
        runtime.run_cv_workflow(
            job={"job_id": "cancel-render-1", "title": "Analyst", "description": "Build reports."},
            profile={},
            config={},
            artifact_dir=tmp_path,
            cancellation_callback=check_cancelled,
        )

    assert render_calls == []
    assert (tmp_path / "cv.md").read_text(encoding="utf-8").startswith("# Candidate")
    manifest = json.loads((tmp_path / "workflow.json").read_text(encoding="utf-8"))
    assert manifest["outcome"] == "accepted"
    assert manifest["pdf_status"] == "pending"

    # Resuming without cancellation renders PDF without re-running agents.
    cancelled = False
    resumed = runtime.run_cv_workflow(
        job={"job_id": "cancel-render-1", "title": "Analyst", "description": "Build reports."},
        profile={},
        config={},
        artifact_dir=tmp_path,
    )
    assert resumed["reused"] is True
    assert len(render_calls) == 1


def test_run_cv_workflow_reused_pending_pdf_cancels_before_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fitcv.cv_workflow import runtime

    render_calls: list[str] = []

    def invoke(prompt_id, _state, _config, **_kwargs):
        if prompt_id.endswith("validate.v1"):
            return {"verdict": "PASS", "corrections": [], "warnings": []}
        return {"text": "# Candidate\n\n## Summary\nGrounded." if "compose" in prompt_id else "# Review\n\nJD."}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    monkeypatch.setattr(
        "fitcv.cv_generator.render_cv_native_acceptance",
        lambda md, *_a, **_k: render_calls.append(md) or {"render_status": "render_failed"},
    )
    kwargs = {
        "job": {"job_id": "cancel-reused-render-1", "title": "Analyst", "description": "Build reports."},
        "profile": {},
        "config": {},
        "artifact_dir": tmp_path,
    }
    first = runtime.run_cv_workflow(**kwargs)
    assert first["pdf_status"] == "failed"
    assert len(render_calls) == 1

    with pytest.raises(_WorkflowCancelled, match="cancelled before reused render"):
        runtime.run_cv_workflow(
            **kwargs,
            cancellation_callback=lambda: (_ for _ in ()).throw(_WorkflowCancelled("cancelled before reused render")),
        )

    assert len(render_calls) == 1


def test_invalid_structured_revision_keeps_prior_draft_without_a_stale_validator_verdict():
    from fitcv.cv_workflow.graph import CvCompositionRejected

    draft = "# Candidate\n\n## Summary\nExperience with reporting."
    calls = []

    def compose(state):
        calls.append("compose")
        if state["revision_count"] == 2:
            raise CvCompositionRejected("compose:unknown_cv_source_ref", ["unknown_cv_source_ref:projects"])
        return draft

    def validate(state):
        calls.append("validate")
        assert state["cv_markdown"] == draft
        return {"verdict": "REVISE", "corrections": ["Clarify the scope of the reporting work."]}

    result = build_cv_workflow(
        lambda _state: "# Job research",
        compose,
        validate,
        require_clean_markdown_for_validator=True,
    ).invoke({**_base_state(), "revision_budget": 2})

    assert calls == ["compose", "validate", "compose"]
    assert result["outcome"] == "review_required"
    assert result["cv_markdown"] == draft
    assert result["verdict"] == ""
    assert result["check_errors"] == ["unknown_cv_source_ref:projects"]
    assert result["corrections"] == ["Clarify the scope of the reporting work."]


def test_structured_composer_parse_failure_is_correctable(monkeypatch):
    from fitcv.cv_workflow import runtime
    from fitcv.cv_workflow.graph import CvCompositionRejected
    from types import SimpleNamespace

    monkeypatch.setattr("fitcv.llm_runtime.execute_llm_task", lambda *_args, **_kwargs: SimpleNamespace(
        status="failed", failure=SimpleNamespace(code="parse_error"), validation=None,
    ))
    monkeypatch.setattr("fitcv.runtime_routing.resolve_llm_routing", lambda *_args, **_kwargs: None)
    with pytest.raises(CvCompositionRejected) as exc:
        runtime._invoke_agent("cv_workflow.compose.v3", _base_state(), {}, structured=True)
    assert exc.value.errors == ["invalid_cv_template_json"]


def test_correctable_composer_parse_failure_uses_remaining_round():
    from fitcv.cv_workflow.graph import CvCompositionRejected
    calls = []
    def compose(state):
        calls.append(state["revision_count"])
        if len(calls) == 1:
            raise CvCompositionRejected("cv_workflow.compose.v3:parse_error", ["invalid_cv_template_json"])
        assert state["check_errors"] == ["invalid_cv_template_json"]
        return "# Candidate\n\n## Summary\nGrounded content."
    result = build_cv_workflow(
        lambda _state: "# Research", compose,
        lambda _state: {"verdict": "PASS", "corrections": []},
        markdown_check=lambda *_args: [],
    ).invoke({**_base_state(), "revision_budget": 2})
    assert calls == [1, 2]
    assert result["outcome"] == "accepted"



def test_unchanged_revision_stops_without_revalidating_or_approving():
    calls = []
    def validator(_state):
        calls.append("validator")
        return {"verdict": "REVISE", "corrections": ["Remove unsupported claim"], "warnings": []}
    result = build_cv_workflow(
        lambda _state: "# Research",
        lambda _state: "# Candidate\n\n## Summary\nSame unsupported draft.",
        validator,
        stop_on_unchanged_draft=True,
    ).invoke(_base_state())
    assert result["outcome"] == "review_required"
    assert result["termination_reason"] == "revision_no_change"
    assert result["revision_count"] == 2
    assert calls == ["validator"]
    assert result["corrections"] == ["Remove unsupported claim"]
    assert result["workflow_steps"][-1]["status"] == "skipped_unchanged"


def test_last_draft_warnings_and_application_prerequisites_are_distinct():
    drafts = iter(["# Candidate\n\n## Summary\nOld draft.", "# Candidate\n\n## Summary\nNew draft."])
    results = iter([
        {"verdict": "REVISE", "corrections": ["Fix text"], "warnings": ["Old inaccurate warning"]},
        {"verdict": "PASS", "corrections": [], "warnings": ["New advisory"],
         "application_requirements": ["Confirm work authorization separately"]},
    ])
    result = build_cv_workflow(
        lambda _state: {"job_review": "# Research", "warnings": ["Research warning"]},
        lambda _state: next(drafts), lambda _state: next(results),
    ).invoke(_base_state())
    assert result["outcome"] == "accepted"
    assert result["warnings"] == ["Research warning", "New advisory", "Confirm work authorization separately"]
    assert result["application_requirements"] == ["Confirm work authorization separately"]
    import hashlib
    assert result["validated_draft_sha256"] == hashlib.sha256(result["cv_markdown"].encode()).hexdigest()
