"""Frozen-shape regressions for iterative myCVs convergence (synthetic profile)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from fitcv.cv_workflow import runtime
from fitcv.cv_workflow.checks import check_template_markdown
from fitcv.llm_runtime import LlmAdapterResponse
from fitcv.runtime_routing import LlmRouting


# Synthetic analogues of the overlong summary and corrected domain attribution
# found in the saved run; never commit the real applicant's document content.
SUMMARY_51 = (
    "M.Sc. student in Computer Science with experience in reporting, data quality, workflow automation, "
    "and performance analysis. Built weekly reporting dashboards and evaluated sample records with SQL and Python. "
    "Combines practical analytical experience with software projects to bring evidence-led insights and reliable "
    "process changes to technology teams working across multiple regional offices."
)
SUMMARY_53 = (
    "M.Sc.-Studium in Information Systems with four years of experience in commercial research, reporting, and "
    "cross-functional product work. Prepared recurring spreadsheet presentations for cross-functional stakeholders "
    "and standardized quarterly reporting dashboards across several markets. Combines stakeholder coordination "
    "and strategic analysis with decision-support project experience; seeks to contribute these strengths to "
    "procurement development in international teams."
)


def _document(summary: str) -> str:
    return f"# Example Candidate\n\n## Summary\n\n{summary}\n\n## Experience\n\n- Unchanged evidence."


@pytest.mark.parametrize("summary,word_count,expected", [
    (SUMMARY_51, 51, ", experienced in reporting"),
    (SUMMARY_53, 53, "; seeks to contribute to procurement development"),
])
def test_grammar_only_compaction_preserves_claims_and_other_sections(summary, word_count, expected):
    original = _document(summary)
    assert len(summary.split()) == word_count
    assert check_template_markdown(original) == [f"mycvs_summary_over_50_words:{word_count}"]
    compact = runtime.compact_overlong_summary(original)
    assert expected in compact
    assert check_template_markdown(compact) == []
    assert original.split("\n\n## Experience")[1] == compact.split("\n\n## Experience")[1]
    assert runtime.compact_overlong_summary(compact) == compact
    if word_count == 53:
        assert "four years' experience" in compact and "decision-support project experience" in compact
        assert "international teams" in compact
    else:
        assert "weekly reporting dashboards" in compact and "SQL and Python" in compact


@pytest.mark.parametrize("summary", [
    "Do not remove evidence. " + "constraint " * 55,
    SUMMARY_51 + " Important qualifying detail.",
    SUMMARY_51.replace("reporting,", '"reporting",'),
    "Already within the budget.",
])
def test_no_blunt_truncation_or_quoted_wording_change(summary):
    original = _document(summary.strip())
    assert runtime.compact_overlong_summary(original) == original


@pytest.fixture
def isolated_workflow(monkeypatch, tmp_path):
    route = LlmRouting(provider="openai_compatible", base_url="https://invalid.example/v1",
                       wire_api="responses", model="test-model", timeout_seconds=2.0)
    monkeypatch.setattr("fitcv.runtime_routing.resolve_llm_routing", lambda *_a, **_kw: route)
    monkeypatch.setattr("fitcv.llm_runtime.resolve_llm_api_key", lambda *_a, **_kw: "synthetic-only")
    monkeypatch.setattr("fitcv.cv_generator.render_cv_native_acceptance", lambda *_a, **_kw: {"render_status": "render_failed"})
    return {
        "job": {"job_id": "synthetic-revision", "title": "Procurement analyst", "description": "Build reports."},
        "profile": {"name": "Example Candidate", "certifications": [{"name": "Data Fundamentals"}]},
        "config": {"cv": {"renderer": {"strategy": "mycvs_v1"}, "workflow": {"max_rounds": 3}}},
        "artifact_dir": tmp_path,
    }


def _response(value):
    return LlmAdapterResponse(adapter="test", runtime_path="test", raw_text=value if isinstance(value, str) else json.dumps(value))


def test_compaction_reaches_independent_validator_and_exact_hash(isolated_workflow):
    calls = []

    def adapter(request, _route, _key):
        if "Structured CV Composer" in request.prompt:
            calls.append("compose")
            assert "35-45 words (hard maximum 50)" in request.prompt
            return _response({"summary": SUMMARY_51, "certificates": [{"source_ref": "certificates-1"}]})
        if "Independent CV Validator" in request.prompt:
            calls.append("validate")
            assert ", experienced in reporting" in request.prompt
            assert "Empty allowed_topics means omission of Focus is correct" in request.prompt
            assert '"allowed_topics": []' in request.prompt
            draft = request.prompt.split("## Exact current CV Markdown\n", 1)[1].split("## Mandatory deterministic", 1)[0]
            assert "Focus:" not in draft
            return _response({"verdict": "PASS", "corrections": [], "warnings": []})
        calls.append("research")
        return _response("# Job review\n\nReporting experience needed.")

    result = runtime.run_cv_workflow(**isolated_workflow, adapter=adapter)
    assert calls == ["research", "compose", "validate"]
    assert result["outcome"] == "accepted" and result["revision_count"] == 1
    assert result["validated_cv_sha256"] == hashlib.sha256(result["cv_markdown"].encode()).hexdigest()
    assert result["cv_markdown"] == (Path(isolated_workflow["artifact_dir"]) / "cv.md").read_text(encoding="utf-8")


def test_local_failure_keeps_prior_factual_correction_for_next_composer(isolated_workflow):
    calls = []
    correction = "Separate prior analytical project experience from the target procurement domain."

    def adapter(request, _route, _key):
        if "Structured CV Composer" in request.prompt:
            calls.append("compose")
            round_number = calls.count("compose")
            if round_number == 1:
                summary = "Applied decision-support experience in procurement."
            elif round_number == 2:
                assert correction in request.prompt
                summary = "Decision-support projects; transferable to procurement. " + "Supported evidence " * 25
            else:
                guardrails = request.prompt.split("## Earlier Validator revision guardrails", 1)[1].split("## Mandatory deterministic", 1)[0]
                assert correction in guardrails
                assert "mycvs_summary_over_50_words:55" in request.prompt
                summary = "Built decision-support projects; seeks to apply transferable skills to procurement."
            return _response({"summary": summary, "certificates": [{"source_ref": "certificates-1"}]})
        if "Independent CV Validator" in request.prompt:
            calls.append("validate")
            if calls.count("validate") == 1:
                return _response({"verdict": "REVISE", "corrections": [correction]})
            assert "transferable skills to procurement" in request.prompt
            return _response({"verdict": "PASS", "corrections": []})
        calls.append("research")
        return _response("# Job review")

    result = runtime.run_cv_workflow(**isolated_workflow, adapter=adapter)
    assert calls == ["research", "compose", "validate", "compose", "compose", "validate"]
    assert result["outcome"] == "accepted" and result["revision_count"] == 3
    assert result["final_corrections"] == []  # old guardrails are not current errors.
    assert [s["status"] for s in result["cv_generation_trace"]["workflow_steps"] if s["stage"] == "validator"] == [
        "completed", "skipped_check_failure", "completed"
    ]


def test_negative_independent_verdict_never_promoted_by_local_repair(isolated_workflow):
    calls = []

    def adapter(request, _route, _key):
        if "Structured CV Composer" in request.prompt:
            calls.append("compose")
            return _response({"summary": SUMMARY_51, "certificates": [{"source_ref": "certificates-1"}]})
        if "Independent CV Validator" in request.prompt:
            calls.append("validate")
            return _response({"verdict": "REVISE", "corrections": ["Confirm ownership of dashboard work."]})
        calls.append("research")
        return _response("# Job review")

    result = runtime.run_cv_workflow(**isolated_workflow, adapter=adapter)
    assert check_template_markdown(result["cv_markdown"]) == []
    assert result["outcome"] == "review_required"
    assert result["termination_reason"] == "revision_no_change"
    assert result["final_corrections"] == ["Confirm ownership of dashboard work."]
    assert calls == ["research", "compose", "validate", "compose"]

def test_guardrail_checkpoint_survives_interrupted_summary_repair(isolated_workflow, monkeypatch):
    correction = "Keep prior experience separate from an intended target-domain application."
    calls = []
    interrupted = True

    def invoke(prompt, state, config, **kwargs):
        nonlocal interrupted
        stage = prompt.split(".")[1]
        calls.append(stage)
        if stage == "research":
            return {"text": "# Job review"}
        if stage == "validate":
            if calls.count("validate") == 1:
                return {"verdict": "REVISE", "corrections": [correction]}
            assert "transferable to procurement" in state["cv_markdown"]
            return {"verdict": "PASS", "corrections": []}
        round_number = state["revision_count"]
        if round_number == 1:
            summary = "Applied decision-support experience in procurement."
        elif round_number == 2:
            summary = "Prior decision-support projects. " + "Evidence detail " * 25
        else:
            assert state["corrections"] == []
            assert state["revision_guardrails"] == [correction]
            assert runtime._prompt_values(state, config)["prior_revision_guardrails"] == [correction]
            if interrupted:
                interrupted = False
                raise KeyboardInterrupt("simulated process interruption")
            summary = "Built decision-support projects, transferable to procurement."
        return {"summary": summary, "certificates": [{"source_ref": "certificates-1"}]}

    monkeypatch.setattr(runtime, "_invoke_agent", invoke)
    with pytest.raises(KeyboardInterrupt):
        runtime.run_cv_workflow(**isolated_workflow)
    checkpoint = json.loads((Path(isolated_workflow["artifact_dir"]) / "workflow_stages.json").read_text(encoding="utf-8"))
    assert checkpoint["composer"]["revision_guardrails"] == [correction]
    result = runtime.run_cv_workflow(**isolated_workflow)
    assert result["outcome"] == "accepted" and result["revision_count"] == 3
    assert calls == ["research", "compose", "validate", "compose", "compose", "compose", "validate"]


def test_empty_focus_false_correction_is_not_silently_approved(isolated_workflow):
    calls = []
    impossible = "The certificate has no allowed focus topics. Do not invent topics; the checklist seems to require a Focus line."

    def adapter(request, _route, _key):
        if "Structured CV Composer" in request.prompt:
            calls.append("compose")
            return _response({"summary": "Verified reporting work.", "certificates": [{"source_ref": "certificates-1"}]})
        if "Independent CV Validator" in request.prompt:
            calls.append("validate")
            assert "not a missing field, defect, policy conflict" in request.prompt
            return _response({"verdict": "REVISE", "corrections": [impossible]})
        calls.append("research")
        return _response("# Job review")

    result = runtime.run_cv_workflow(**isolated_workflow, adapter=adapter)
    assert result["outcome"] == "review_required"
    assert "Focus:" not in result["cv_markdown"]
    assert result["final_corrections"] == [impossible]
    # No invented certificate content, no second Validator for an unchanged
    # draft, and no fabricated acceptance when the model ignores instructions.
    assert calls == ["research", "compose", "validate", "compose"]

def test_qualified_experience_and_generic_transfer_tail_can_fit_without_dropping_facts():
    summary = (
        "M.Sc. student in Information Systems and Business Analytics with four years of commercial and consumer research experience "
        "spanning market analysis, product launches, KPI reporting, and cross-functional work. Built weekly "
        "dashboards tracking sales KPIs across 12 regional markets and used SQL analysis to inform campaign "
        "budget decisions, bringing relevant analytical experience to Product Market Management."
    )
    original = _document(summary)
    assert len(summary.split()) == 54
    compact = runtime.compact_overlong_summary(original)
    assert check_template_markdown(compact) == []
    assert "four years' commercial and consumer research experience" in compact
    assert "12 regional markets" in compact and "used SQL analysis to inform campaign budget decisions" in compact
    assert "transferable to Product Market Management" in compact
    assert original.split("\n\n## Experience")[1] == compact.split("\n\n## Experience")[1]
