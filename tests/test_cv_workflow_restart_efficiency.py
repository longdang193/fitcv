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
