from __future__ import annotations

import json

import pytest

from fitcv.cv_workflow import runtime


@pytest.fixture
def cv_run(tmp_path, monkeypatch):
    calls: list[str] = []
    failing: set[str] = set()

    def invoke(prompt, state, config, **kwargs):
        stage = prompt.split(".")[1]
        calls.append(stage)
        if stage in failing:
            raise runtime.CvWorkflowTechnicalError(f"{stage}:temporary_error")
        if stage == "research":
            return {"text": "# Job review\n\nReports need SQL checks."}
        if stage == "compose":
            return {"summary": "Built SQL reporting checks."}
        return {"verdict": "PASS", "corrections": [], "warnings": []}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    monkeypatch.setattr(
        "fitcv.cv_generator.render_cv_native_acceptance",
        lambda *args, **kwargs: {"render_status": "render_failed"},
    )
    kwargs = {
        "job": {"job_id": "job-1", "description": "Build SQL reports."},
        "profile": {"name": "Avery Example"},
        "config": {"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        "artifact_dir": tmp_path,
    }
    return calls, failing, kwargs


def test_reuses_research_if_first_composition_fails_before_creating_draft(cv_run):
    calls, failing, kwargs = cv_run
    failing.add("compose")
    first = runtime.run_cv_workflow(**kwargs)
    assert first["outcome"] == "generation_failed"
    assert not (kwargs["artifact_dir"] / "cv.md").exists()
    assert calls == ["research", "compose"]

    failing.clear()
    recovered = runtime.run_cv_workflow(**kwargs)
    assert recovered["outcome"] == "accepted"
    assert recovered["attempt_id"] == first["attempt_id"]
    assert calls == ["research", "compose", "compose", "validate"]


@pytest.mark.parametrize("checkpoint_change", ["none", "wrong_hash", "wrong_round", "invalid_verdict"])
def test_resume_reuses_only_exact_validator_checkpoint(cv_run, checkpoint_change):
    calls, _, kwargs = cv_run
    first = runtime.run_cv_workflow(**kwargs)
    assert calls == ["research", "compose", "validate"]

    folder = kwargs["artifact_dir"]
    # Model verdict exists, but assume the process stopped before a usable terminal manifest.
    (folder / "workflow.json").unlink()
    snapshot = folder / "workflow_stages.json"
    values = json.loads(snapshot.read_text(encoding="utf-8"))
    if checkpoint_change == "wrong_hash":
        values["validator"]["draft_sha256"] = "0" * 64
    elif checkpoint_change == "wrong_round":
        values["validator"]["revision_count"] = 2
    elif checkpoint_change == "invalid_verdict":
        values["validator"]["result"] = {"verdict": "UNKNOWN"}
    snapshot.write_text(json.dumps(values), encoding="utf-8")

    calls.clear()
    resumed = runtime.run_cv_workflow(**kwargs)
    assert resumed["outcome"] == "accepted"
    assert resumed["cv_markdown"] == first["cv_markdown"]
    assert calls == ([] if checkpoint_change == "none" else ["validate"])


def test_checkpoint_json_without_object_is_rebuilt(cv_run):
    calls, _, kwargs = cv_run
    snapshot = kwargs["artifact_dir"] / "workflow_stages.json"
    snapshot.write_text("null", encoding="utf-8")
    assert runtime.run_cv_workflow(**kwargs)["outcome"] == "accepted"
    assert isinstance(json.loads(snapshot.read_text(encoding="utf-8")), dict)
    assert calls == ["research", "compose", "validate"]


def test_invalid_mycvs_never_calls_validator_or_renderer(cv_run, monkeypatch):
    calls, _, kwargs = cv_run
    original = runtime._invoke_agent

    def invoke(prompt, state, config, **opts):
        if ".compose." in prompt:
            calls.append("compose")
            return {"summary": "long " * 51}
        return original(prompt, state, config, **opts)

    def unexpected_render(*args, **kwargs):
        pytest.fail("invalid Markdown reached the renderer")

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    monkeypatch.setattr("fitcv.cv_generator.render_cv_native_acceptance", unexpected_render)
    result = runtime.run_cv_workflow(**kwargs)
    assert result["outcome"] == "review_required"
    assert result["termination_reason"] == "budget_exhausted"
    assert not result["verdict"]
    assert result["check_errors"] == ["mycvs_summary_over_50_words:51"]
    assert result["pdf_status"] == "failed"
    assert calls == ["research", "compose", "compose", "compose"]


def test_workflow_uses_pipeline_section_toggles_and_completes_minimum_before_validator(cv_run, monkeypatch):
    calls, _, kwargs = cv_run
    kwargs["profile"].update({
        "experiences": [{"role": "Analyst I"}, {"role": "Analyst II"}],
        "projects": [{"name": "Disabled project"}],
        "certifications": [{"name": "Credential A"}, {"name": "Credential B"}, {"name": "Credential C"}],
    })
    kwargs["config"]["cv"]["composition"] = {
        "experience": {"enabled": True}, "projects": {"enabled": False}, "certifications": {"enabled": True},
    }
    original = runtime._invoke_agent

    def invoke(prompt, state, config, **opts):
        if ".compose." in prompt:
            calls.append("compose")
            assert opts["source_catalog"].selection_minimums() == {
                "education": 0, "experience": 2, "projects": 0, "certificates": 2,
            }
            return {"summary": "Analyst.", "certificates": [{"source_ref": "certificates-3"}]}
        if ".validate." in prompt:
            assert "## Projects" not in state["cv_markdown"]
            assert "**Analyst I**" in state["cv_markdown"] and "**Analyst II**" in state["cv_markdown"]
            assert "**Credential A**" in state["cv_markdown"] and "**Credential C**" in state["cv_markdown"]
            assert "**Credential B**" not in state["cv_markdown"]
        return original(prompt, state, config, **opts)

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    assert runtime.run_cv_workflow(**kwargs)["outcome"] == "accepted"
    assert calls == ["research", "compose", "validate"]


def test_revision_prompt_keeps_body_without_summary_and_omits_contact_and_languages(monkeypatch):
    from fitcv.llm_runtime import LlmAdapterResponse
    from fitcv.runtime_routing import LlmRouting

    route = LlmRouting(
        provider="openai_compatible", base_url="https://invalid.example/v1",
        wire_api="responses", model="test-model", timeout_seconds=2.0,
    )
    monkeypatch.setattr("fitcv.runtime_routing.resolve_llm_routing", lambda *_a, **_kw: route)
    monkeypatch.setattr("fitcv.llm_runtime.resolve_llm_api_key", lambda *_a, **_kw: "synthetic-only")
    config = {"cv": {"renderer": {"strategy": "mycvs_v1"}, "composition": {
        "summary": {"enabled": False}, "skills": {"enabled": False},
    }}}
    profile = {"name": "Avery", "education": [{"degree": "Analytics"}]}
    state = {
        "candidate_profile": profile, "required_sections": ["Education"],
        "cv_markdown": "# Avery\n\n[avery@example.test](mailto:avery@example.test)\n\n"
                       "## Education\n\n**Analytics**\n\n## Languages\n\nFrench (fluent)\n",
    }

    def adapter(request, _route, _key):
        assert "## Education\n\n**Analytics**" in request.prompt
        assert '\"disabled_sections\": [\"skills\", \"summary\"]' in request.prompt
        assert "avery@example.test" not in request.prompt
        assert "French (fluent)" not in request.prompt
        return LlmAdapterResponse(
            adapter="test", runtime_path="test", raw_text='{"education":[{"source_ref":"education-1"}]}',
        )

    result = runtime._invoke_agent("cv_workflow.compose.v3", state, config, structured=True, adapter=adapter)
    assert result["education"][0]["source_ref"] == "education-1"


@pytest.mark.parametrize(("skills_enabled", "languages_enabled"), [(True, True), (False, True), (True, False)])
def test_validator_receives_renderer_language_labels_without_overriding_narrative_grounding(
    monkeypatch, skills_enabled, languages_enabled,
):
    from fitcv.cv_workflow.template import CvSourceCatalog, CvTemplateContent, render_cv_template
    from fitcv.llm_runtime import LlmAdapterResponse
    from fitcv.runtime_routing import LlmRouting

    route = LlmRouting(
        provider="openai_compatible", base_url="https://invalid.example/v1",
        wire_api="responses", model="test-model", timeout_seconds=2.0,
    )
    monkeypatch.setattr("fitcv.runtime_routing.resolve_llm_routing", lambda *_a, **_kw: route)
    monkeypatch.setattr("fitcv.llm_runtime.resolve_llm_api_key", lambda *_a, **_kw: "synthetic-only")
    config = {"cv": {"renderer": {"strategy": "mycvs_v1"}, "composition": {
        "skills": {"enabled": skills_enabled}, "languages": {"enabled": languages_enabled},
    }}}
    profile = {"name": "Avery", "languages": [
        {"name": "English", "level": "C1", "proficiency": "Professional working proficiency"},
        {"name": "German", "level": "B1"},
    ]}
    catalog = CvSourceCatalog(profile, config)
    rendered = render_cv_template(CvTemplateContent(summary="Research & reporting."), profile, catalog=catalog)
    state = {"candidate_profile": profile, "required_sections": ["Summary"], "cv_markdown": rendered}

    def adapter(request, _route, _key):
        expected = (
            '"rendered_language_labels": ["English (fluent)", "German (intermediate)"]'
            if languages_enabled else '"rendered_language_labels": []'
        )
        assert expected in request.prompt
        assert ("English (fluent), German (intermediate)" in rendered) == languages_enabled
        assert ("## Languages" in rendered) == (languages_enabled and not skills_enabled)
        assert "Professional working proficiency" in request.prompt
        assert "check any language claim in narrative text" in request.prompt
        assert "Research &amp; reporting." in request.prompt
        assert "do not request that those escapes be removed" in request.prompt
        assert "does not allow HTML entities for spacing" in request.prompt
        assert "an absent optional certificate Focus line is correct" in request.prompt
        return LlmAdapterResponse(adapter="test", runtime_path="test", raw_text='{"verdict":"PASS","corrections":[]}')

    result = runtime._invoke_agent(
        "cv_workflow.validate.v2", state, config, structured=True, source_catalog=catalog, adapter=adapter,
    )
    assert result["verdict"] == "PASS"
