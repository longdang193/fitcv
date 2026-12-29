"""Provider-isolated probes of the actual myCVs LangGraph/artifact workflow."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from fitcv import cv_generator
from fitcv.config import apply_cv_compatibility_projection
from fitcv.cv_workflow import runtime
from fitcv.cv_workflow.template import TEMPLATE_CONTRACT_VERSION
from fitcv.llm_runtime import LlmAdapterResponse
from fitcv.runtime_routing import LlmRouting


def _composer_check_failures(prompt: str) -> str:
    """Inspect reported failures, not static instructions in the prompt."""
    return prompt.rsplit("\n## Mandatory deterministic check failures\n", 1)[1].split(
        "\n## Independent Validator corrections", 1
    )[0].strip()


def test_30_synthetic_jobs_obey_the_cv_template(tmp_path, monkeypatch) -> None:
    profile = {
        "name": "Alex Example",
        "contact": {
            "email": "alex@example.test", "phone": "+49 30 123456", "location": "Berlin",
            "linkedin": "https://www.linkedin.com/in/alex-example", "github": "https://github.com/alex-example",
        },
        "languages": [
            {"id": "en", "name": "English", "level": "fluent"},
            {"id": "de", "name": "German", "level": "intermediate"},
            {"id": "vi", "name": "Vietnamese", "level": "native"},
        ],
        "education": [{"degree": "Master of Science", "institution": "Example University"}],
        "experiences": [{"role": "Data Analyst", "company": "Example Labs"}],
        "projects": [{"name": "Reporting Audit", "url": "https://github.com/alex-example/reporting-audit"}],
        "certifications": [{"name": "Data Foundations", "issuer": "Example Academy"}],
        "skills": ["SQL", "Python"],
    }
    config = apply_cv_compatibility_projection({
        "cv": {"renderer": {"strategy": "mycvs_v1"}, "workflow": {"max_rounds": 2}},
        "runtime_inputs": {"system_settings_snapshot": {"maximum_attempts": 2, "initial_backoff_seconds": 0}},
    })
    route = LlmRouting(
        provider="openai_compatible", base_url="https://invalid.example/v1",
        wire_api="responses", model="test-model", timeout_seconds=2.0,
    )
    monkeypatch.setattr("fitcv.runtime_routing.resolve_llm_routing", lambda *_a, **_kw: route)
    monkeypatch.setattr("fitcv.llm_runtime.resolve_llm_api_key", lambda *_a, **_kw: "synthetic-only")
    rendered: list[str] = []
    calls: list[str] = []
    revision_requests: list[str] = []
    recovery_attempts = 0
    force_bad_refs = False
    sectors = ("transport", "education", "energy", "health", "retail", "security", "research", "finance", "robotics", "logistics")
    priorities = ("quality", "monitoring", "reliability")

    def adapter(request, _route, _api_key) -> LlmAdapterResponse:
        nonlocal recovery_attempts
        if "Structured CV Composer" in request.prompt:
            calls.append("compose")
            assert "alex@example.test" not in request.prompt
            assert '"cv_ref":"experience-1"' in request.prompt
            scenario_match = re.search(r"Scenario: ([a-z]+) / ([a-z]+)", request.prompt)
            assert scenario_match
            sector, priority = scenario_match.groups()
            value = {
                "summary": f"M. Sc. student who built SQL reporting checks for {sector} teams to improve {priority}.",
                "education": [{"source_ref": "education-1", "subjects": ["Data Engineering", "Statistics"]}],
                "experience": [{
                    "source_ref": "experience-1", "bullets": ["Built SQL checks for weekly research reports."],
                }],
                "projects": [{
                    "source_ref": "projects-1", "keywords": ["Python", "SQL"],
                    "problem": f"The {sector} team needs consistent reports for {priority}.",
                    "bullets": ["Built a Python reporting audit.", "Tested SQL rules using sample rows."],
                }],
                "certificates": [{"source_ref": "certificates-1"}],
                "skills": {"business": ["Reporting"], "programming": ["Python", "SQL"]},
            }
            if "Case: revision" in request.prompt:
                revision_requests.append(request.prompt)
                if "mycvs_summary_over_50_words:51" not in _composer_check_failures(request.prompt):
                    value["summary"] = "Long " * 51
            if force_bad_refs or "Case: unknown-ref\n" in request.prompt:
                value["projects"][0]["source_ref"] = "experience-1"
            if "Case: recover-ref\n" in request.prompt:
                recovery_attempts += 1
                if recovery_attempts == 1:
                    value["projects"][0]["source_ref"] = "experience-1"
                else:
                    assert "unknown_cv_source_ref:projects" in request.prompt
            if "Case: recover-schema" in request.prompt and "invalid_cv_template_content" not in request.prompt:
                value["skills"] = "not a structured skills object"
            raw = "{invalid JSON" if "Case: invalid" in request.prompt else json.dumps(value, ensure_ascii=False)
        elif request.response_mode in ("json_object", "json_schema"):
            calls.append("validate")
            assert "presentation reference" in request.prompt
            assert "Begin with two standalone" not in request.prompt
            raw = '{"verdict":"PASS","corrections":[],"warnings":[]}'
        else:
            calls.append("research")
            raw = "# Job review\n\nReporting teams need SQL checks."
        return LlmAdapterResponse(adapter="test", runtime_path="test", raw_text=raw)

    def fake_external_render(markdown, _config, *, output_dir, markdown_native, **_kwargs):
        assert markdown_native is True
        assert (Path(output_dir) / "cv.md").read_bytes() == markdown.encode("utf-8")
        rendered.append(markdown)
        return {"render_status": "render_failed"}  # No fabricated PDF proof.

    monkeypatch.setattr(cv_generator, "render_cv_native_acceptance", fake_external_render)

    def generate(job_id, folder, sector="transport", priority="quality", case="normal", force=False):
        return runtime.run_cv_workflow(
            job={
                "job_id": job_id, "title": f"{sector.title()} Data Analyst",
                "description_cleaned": f"Scenario: {sector} / {priority}\nCase: {case}\nBuild reliable SQL checks.",
            },
            profile=profile,
            config=(
                {**config, "runtime_inputs": {"system_settings_snapshot": {"maximum_attempts": 1}}}
                if case.startswith("recover-") else config
            ),
            artifact_dir=tmp_path / folder,
            adapter=adapter,
            force_regenerate=force,
        )

    expected_sections = ["## Summary", "## Education", "## Experience", "## Projects", "## Certificates", "## Skills"]
    for i, (sector, priority) in enumerate((s, p) for s in sectors for p in priorities):
        job_id = f"synthetic-{i:02}"
        result = generate(job_id, job_id, sector, priority)
        assert result["outcome"] == "accepted", result
        assert result["revision_count"] == 1
        assert result["template_contract"] == TEMPLATE_CONTRACT_VERSION
        md = (tmp_path / job_id / "cv.md").read_text(encoding="utf-8")
        assert md == rendered[-1] == result["cv_markdown"]
        assert md.startswith("# Alex Example\n") and "<!--" not in md
        assert [line for line in md.splitlines() if line.startswith("## ")] == expected_sections
        assert f"{sector} teams to improve {priority}." in md
        assert "M. Sc." in md and "Master of Science" not in md
        assert "mailto:alex@example.test" in md and "tel:+4930123456" in md
        for token in (
            "tabler:mail", "tabler:phone", "tabler:brand-linkedin", "tabler:brand-github",
            "ic:outline-location-on", "Berlin", "https://github.com/alex-example/reporting-audit",
        ):
            assert token in md
        assert "**Languages:** English (fluent), German (intermediate), Vietnamese (native)" in md
        manifest = json.loads((tmp_path / job_id / "workflow.json").read_text(encoding="utf-8"))
        assert manifest["cv_sha256"] == hashlib.sha256(md.encode("utf-8")).hexdigest()
    assert calls == ["research", "compose", "validate"] * 30
    assert len(set(rendered)) == len(rendered) == 30
    assert generate("synthetic-00", "fresh-copy")["cv_markdown"] == rendered[0]

    revision_call_start = len(calls)
    result = generate("synthetic-revision", "synthetic-revision", case="revision")
    assert result["outcome"] == "accepted"
    assert result["revision_count"] == 2
    assert calls[revision_call_start:] == ["research", "compose", "compose", "validate"]
    assert len(revision_requests) == 2
    assert "mycvs_summary_over_50_words" not in _composer_check_failures(revision_requests[0])
    assert "mycvs_summary_over_50_words:51" in _composer_check_failures(revision_requests[1])
    assert len(rendered) == 32  # The first draft never reached the renderer.

    before_invalid = len(rendered)
    result = generate("synthetic-invalid", "synthetic-invalid", case="invalid")
    assert result["outcome"] == "generation_failed"
    assert len(rendered) == before_invalid
    assert not (tmp_path / "synthetic-invalid" / "cv.md").exists()

    calls_before = len(calls)
    rejected = generate("synthetic-ref", "synthetic-ref", case="unknown-ref")
    assert rejected["outcome"] == "generation_failed"
    assert rejected["error"] == "cv_workflow.compose.v3:unknown_cv_source_ref"
    assert "validate" not in calls[calls_before:]
    assert len(rendered) == before_invalid
    assert not (tmp_path / "synthetic-ref" / "cv.md").exists()

    recovered = generate("synthetic-ref-recovered", "synthetic-ref-recovered", case="recover-ref")
    assert recovery_attempts == 2
    assert recovered["outcome"] == "accepted"
    assert recovered["revision_count"] == 2
    assert len(rendered) == before_invalid + 1

    calls_before = len(calls)
    recovered_schema = generate("synthetic-schema-recovered", "synthetic-schema-recovered", case="recover-schema")
    assert recovered_schema["outcome"] == "accepted"
    assert recovered_schema["revision_count"] == 2
    assert calls[calls_before:] == ["research", "compose", "compose", "validate"]

    original_markdown = rendered[0]
    force_bad_refs = True
    failed_regeneration = generate("synthetic-00", "synthetic-00", force=True)
    assert failed_regeneration["outcome"] == "accepted"
    assert failed_regeneration["cv_markdown"] == original_markdown
    assert failed_regeneration["last_attempt_error"] == "cv_workflow.compose.v3:unknown_cv_source_ref"


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("---\n---\n# Candidate\n\n## Summary\nShort summary.", "mycvs_title_must_be_first_line"),
        ("# Candidate\n\n## Summary\nShort summary.\n\n## Skills\n\n## Skills", "mycvs_invalid_section_order_or_duplicate"),
        ("# Candidate\n\n## Summary\nShort summary.\n\n## Projects\n\n| Unsupported table |", "mycvs_unexpected_markup"),
        ("# Candidate\n\n## Summary\n" + "word " * 51, "mycvs_summary_over_50_words:51"),
    ],
)
def test_fixed_template_checks_reject_nonconforming_markdown(body: str, error: str) -> None:
    assert error in runtime.check_template_markdown(body, ["Summary"])



@pytest.mark.parametrize("summary_value", [{}, {"summary": None}, {"summary": "   "}, {"summary": "..."}, {"summary": "123"}])
@pytest.mark.parametrize("summary_enabled", [True, False])
def test_workflow_checks_enabled_summary_and_sanitizes_composer_collections(
    tmp_path, monkeypatch, summary_value, summary_enabled,
):
    profile = {
        "name": "Avery",
        "experiences": [{"role": "Canonical role", "skills": ["Cross-section evidence"]}],
        "experience": [{"role": "Duplicate role alias"}],
        "certifications": [{"name": "Disabled canonical certificate"}],
        "certificates": [{"name": "Disabled alias certificate"}],
        "languages": [{"name": "Disabled language"}],
        "skills": ["Disabled direct skill"],
        "achievements": ["Preserved evidence context"],
    }
    config = apply_cv_compatibility_projection({
        "cv": {
            "renderer": {"strategy": "mycvs_v1"},
            "workflow": {"max_rounds": 2},
            "composition": {
                "summary": {"enabled": summary_enabled},
                "certifications": {"enabled": False},
                "skills": {"enabled": False},
                "languages": {"enabled": False},
            },
        },
        "runtime_inputs": {"system_settings_snapshot": {"maximum_attempts": 2, "initial_backoff_seconds": 0}},
    })
    route = LlmRouting(
        provider="openai_compatible", base_url="https://invalid.example/v1",
        wire_api="responses", model="test-model", timeout_seconds=2.0,
    )
    monkeypatch.setattr("fitcv.runtime_routing.resolve_llm_routing", lambda *_a, **_kw: route)
    monkeypatch.setattr("fitcv.llm_runtime.resolve_llm_api_key", lambda *_a, **_kw: "synthetic-only")
    calls = []

    def adapter(request, _route, _api_key):
        if "Structured CV Composer" in request.prompt:
            calls.append("compose")
            body = request.prompt.split("## Candidate profile for content selection\n", 1)[1]
            profile_block = body.split("\n## Pipeline-selected supporting evidence", 1)[0].lstrip()
            # The profile JSON is followed by evidence-group guidance, not JSON.
            payload, _ = json.JSONDecoder().raw_decode(profile_block)
            assert payload["experiences"] == [{
                "role": "Canonical role", "skills": ["Cross-section evidence"], "cv_ref": "experience-1",
            }]
            assert payload["achievements"] == ["Preserved evidence context"]
            assert not payload.keys() & {"experience", "certifications", "certificates", "skills", "languages"}
            assert "missing, blank or non-text summary is rejected" in request.prompt
            raw = json.dumps(summary_value)
        elif request.response_mode in ("json_object", "json_schema"):
            calls.append("validate")
            raw = '{"verdict":"PASS","corrections":[],"warnings":[]}'
        else:
            calls.append("research")
            raw = "# Job review\n\nReporting work."
        return LlmAdapterResponse(adapter="test", runtime_path="test", raw_text=raw)

    def fake_render(*args, **kwargs):
        calls.append("render")
        return {"render_status": "render_failed"}

    monkeypatch.setattr(cv_generator, "render_cv_native_acceptance", fake_render)
    result = runtime.run_cv_workflow(
        job={"job_id": "offline", "description": "Perform reporting work."},
        profile=profile, config=config, artifact_dir=tmp_path, adapter=adapter,
    )
    if summary_enabled:
        assert result["outcome"] == "generation_failed"
        assert result["error"] == "cv_workflow.compose.v3:missing_cv_summary"
        assert calls == ["research", "compose", "compose"]
        assert not (tmp_path / "cv.md").exists()
    else:
        assert result["outcome"] == "accepted"
        assert calls == ["research", "compose", "validate", "render"]
        markdown = result["cv_markdown"]
        assert "Canonical role" in markdown and "## Summary" not in markdown
        assert all(f"## {heading}" not in markdown for heading in ("Certificates", "Skills", "Languages"))
