"""
@meta
type: test
scope: unit
domain: cv_generator
covers:
  - build_generation_prompt: evidence and gap constraints appear in prompt
  - select_template_variant: reads job_family from enriched JD, no new classification
  - render_cv_template: Jinja2 rendering with selected evidence slots
excludes:
  - LLM call (generate_cv requires live model — not tested here)
  - CV validation (owned by Task 14, validator.py)
tags:
  - fast
  - ci-safe
"""

import hashlib
import sys
import types
import json
from copy import deepcopy
from pathlib import Path

import pytest

from fitcv import cv_generator as cv_generator_module
from fitcv.cv_generator import (
    _normalize_cv_markdown,
    build_empty_structured_cv,
    build_generation_prompt,
    build_live_structured_cv_response_schema,
    build_structured_generation_prompt,
    final_artifact_acceptance_passes,
    build_render_proof_identity,
    render_proof_matches,
    trim_structured_cv_for_page_fit,
    generate_cv,
    project_authorized_profile,
    render_cv_markdown,
    render_cv_native_acceptance,
    render_item_requirement_support,
    render_proof_matches,
    serialize_mycvs_v1,
    validate_mycvs_v1_markdown,
    trim_structured_cv_for_page_fit,
    _normalize_structured_cv,
    _execute_cv_generation_runtime,
    render_cv_template,
    select_template_variant,
    validate_structured_cv,
    _canonical_profile_sections,
    _merge_canonical_section_records,
    replay_cv_composition,
)
from fitcv.ranking_contract import build_ranking_cv_handoff
from fitcv.section_policy import certification_evidence_lines, resolve_mycvs_v1_policy


def test_canonical_experience_bullet_records_are_preserved_for_mycvs() -> None:
    profile = {
        "experiences": [
            {
                "id": "exp-1",
                "role": "Data Analyst",
                "company": "Example Co",
                "bullets": [
                    {"text": "Built reporting workflows.", "skills": ["SQL"]},
                    {"text": "Automated data quality checks.", "skills": ["Python"]},
                ],
            }
        ],
        "skills": [{"name": "SQL"}, {"name": "Python"}],
    }

    sections = _canonical_profile_sections(profile, config={"cv": {"composition": {}}})

    assert sections["experience"][0]["bullets"] == [
        "Built reporting workflows.",
        "Automated data quality checks.",
    ]


def test_mycvs_composition_normalization_uses_selected_render_records() -> None:
    profile = {
        "name": "Test Candidate",
        "experiences": [
            {"id": "exp-keep", "role": "Keep", "company": "Acme", "bullets": [{"text": "Kept work."}]},
            {"id": "exp-drop", "role": "Drop", "company": "Other", "bullets": [{"text": "Excluded work."}]},
        ],
        "skills": [{"name": "Python"}, {"name": "SQL"}],
    }
    raw = {"sections": {"summary": {"text": "Grounded summary."}}}
    normalized = _normalize_structured_cv(
        raw,
        jd={"title": "Analyst"},
        evidence=[],
        profile=profile,
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
        content_plan={
            "schema_version": "cv_content_plan_v1",
            "section_policy": {},
            "records_selected_for_render": {
                "experience": [profile["experiences"][0]],
                "skills": [{"name": "SQL"}],
            },
        },
    )

    assert [item["role"] for item in normalized["sections"]["experience"]] == ["Keep"]
    assert normalized["sections"]["skills"] == {"groups": [{"label": "Programming", "items": ["SQL"]}]}


def test_production_normalization_drops_unsupported_provenance_fields() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Data Engineer"},
        profile={"name": "Jane Doe"},
        config={"cv": {"composition": {}}},
        fit_classification="strong",
    )
    document["sections"]["projects"] = [
        {
            "name": "SQL Platform",
            "context": "Built data platform",
            "bullets": ["Reduced reporting time."],
            "evidence_id": "ev-sql",
            "claim_id": "claim-sql",
            "required": True,
        }
    ]
    normalized = _normalize_structured_cv(
        document,
        jd={"title": "Data Engineer"},
        evidence=[],
        profile={"name": "Jane Doe"},
        config={"cv": {"composition": {}}},
        fit_classification="strong",
    )

    assert normalized["sections"]["projects"] == [
        {
            "name": "SQL Platform",
            "context": "Built data platform",
            "url": None,
            "bullets": ["Reduced reporting time."],
        }
    ]


def test_writer_schema_excludes_canonical_fields() -> None:
    schema = build_live_structured_cv_response_schema(
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        writer_only=True,
    )
    sections = schema["properties"]["sections"]
    assert sections["additionalProperties"] is False
    assert sections["properties"]["header"]["properties"] == {}
    assert sections["properties"]["skills"]["properties"] == {
        "selected_skills": {"type": "array", "items": {"type": "string"}}
    }
    experience = sections["properties"]["experience"]
    assert experience["additionalProperties"] is False
    assert set(experience["items"]["properties"]) == {
        "record_id", "overview", "functional_clarifier", "supporting_evidence_ids", "bullets"
    }
    assert "company" not in experience["items"]["properties"]
    assert "start" not in experience["items"]["properties"]
    bullets = experience["items"]["properties"]["bullets"]["items"]
    assert bullets["type"] == "object"
    assert set(bullets["properties"]) == {"text", "evidence_ids"}

def test_writer_bullet_claims_keep_source_evidence_when_reordered() -> None:
    canonical = [{
        "canonical_record_id": "exp-1",
        "role": "Analyst",
        "evidence_ids": ["ev-markets", "ev-efficiency"],
        "evidence": [
            {"id": "ev-markets", "text": "Built dashboards for 44 markets."},
            {"id": "ev-efficiency", "text": "Reduced reporting time by 30%."},
        ],
        "bullets": [
            "Built dashboards for 44 markets.",
            "Reduced reporting time by 30%.",
        ],
        "_bullet_evidence": {
            "Built dashboards for 44 markets.": ["ev-markets"],
            "Reduced reporting time by 30%.": ["ev-efficiency"],
        },
    }]
    merged = _merge_canonical_section_records(
        [{
            "record_id": "exp-1",
            "bullets": [
                {"text": "Cut reporting time by 30%.", "evidence_ids": ["ev-efficiency"]},
                {"text": "Created dashboards across 44 markets.", "evidence_ids": ["ev-markets"]},
            ],
        }],
        canonical,
        section_key="experience",
    )

    assert merged[0]["bullets"] == [
        "Cut reporting time by 30%.",
        "Created dashboards across 44 markets.",
    ]
    assert merged[0]["_bullet_evidence"] == {
        "Cut reporting time by 30%.": ["ev-efficiency"],
        "Created dashboards across 44 markets.": ["ev-markets"],
    }

def test_writer_bullet_claim_rejects_unlinked_or_wrong_metric_evidence() -> None:
    canonical = [{
        "canonical_record_id": "exp-1",
        "role": "Analyst",
        "evidence_ids": ["ev-markets"],
        "evidence": [{"id": "ev-markets", "text": "Built dashboards for 44 markets."}],
        "bullets": ["Built dashboards for 44 markets."],
        "_bullet_evidence": {"Built dashboards for 44 markets.": ["ev-markets"]},
    }]
    for generated in (
        {"text": "Built dashboards for 44 markets.", "evidence_ids": ["ev-other"]},
        {"text": "Built dashboards for 60 markets.", "evidence_ids": ["ev-markets"]},
    ):
        merged = _merge_canonical_section_records(
            [{"record_id": "exp-1", "bullets": [generated]}], canonical
        )
        assert merged[0]["bullets"] == ["Built dashboards for 44 markets."]

def test_replay_preserves_evidence_linked_writer_order_in_final_markdown() -> None:
    experience = {
        "id": "exp-1",
        "role": "Reporting Analyst",
        "company": "Example",
        "start": "2022",
        "bullets": [
            {"id": "ev-markets", "text": "Built dashboards for 44 markets."},
            {"id": "ev-time", "text": "Reduced reporting time by 30%."},
        ],
    }
    content_plan = {
        "schema_version": "cv_content_plan_v1",
        "renderer_strategy": "mycvs_v1",
        "section_policy": {},
        "plan_fingerprint": "plan-editorial-order",
        "records_selected_for_render": {"experience": [experience]},
    }
    result = replay_cv_composition(
        jd={"title": "Reporting Analyst"},
        profile={"name": "Test Candidate", "experiences": [experience]},
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        content_plan=content_plan,
        provider_output={"sections": {
            "summary": {"text": "Reporting analyst with grounded experience."},
            "experience": [{"record_id": "exp-1", "bullets": [
                {"text": "Cut reporting time by 30%.", "evidence_ids": ["ev-time"]},
                {"text": "Created dashboards across 44 markets.", "evidence_ids": ["ev-markets"]},
            ]}],
        }},
        lineage={"attempt_id": "editorial-order"},
    )

    assert result["status"] == "replayed"
    assert result["provider_calls"] == 0
    bullets = result["structured_cv"]["sections"]["experience"][0]["bullets"]
    assert bullets == ["Cut reporting time by 30%.", "Created dashboards across 44 markets."]
    assert result["structured_cv"]["sections"]["experience"][0]["role"] == "Reporting Analyst"
    assert result["markdown"].index("Cut reporting time by 30%.") < result["markdown"].index("Created dashboards across 44 markets.")

def test_replay_allows_writer_to_select_profile_evidence_beyond_initial_display_budget() -> None:
    bullets = [
        {"id": f"ev-{index}", "text": f"Delivered verified outcome {index} for regional teams."}
        for index in range(1, 10)
    ]
    experience = {
        "id": "exp-wide", "role": "Operations Analyst", "company": "Example",
        "start": "2021", "bullets": bullets,
    }
    plan = {
        "schema_version": "cv_content_plan_v1", "renderer_strategy": "mycvs_v1",
        "section_policy": {}, "plan_fingerprint": "writer-wide-evidence",
        "records_selected_for_render": {"experience": [experience]},
    }
    prompt = build_structured_generation_prompt(
        jd={"title": "Operations Analyst"}, evidence=[], gap={}, template="",
        profile={"name": "Test Candidate", "experiences": [experience]},
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}}, content_plan=plan,
    )
    assert bullets[-1]["text"] in prompt
    result = replay_cv_composition(
        jd={"title": "Operations Analyst"},
        profile={"name": "Test Candidate", "experiences": [experience]},
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        content_plan=plan,
        provider_output={"sections": {
            "summary": {"text": "Operations analyst with grounded experience."},
            "experience": [{"record_id": "exp-wide", "bullets": [
                {"text": bullets[-1]["text"], "evidence_ids": ["ev-9"]},
            ]}],
        }},
        lineage={"attempt_id": "writer-wide-evidence"},
    )

    assert result["status"] == "replayed"
    assert result["structured_cv"]["sections"]["experience"][0]["bullets"] == [bullets[-1]["text"]]
    assert bullets[-1]["text"] in result["markdown"]


def test_canonical_merge_preserves_identity_and_quarantines_unknown_rows() -> None:
    canonical = [{
        "canonical_record_id": "exp-1",
        "role": "Data Analyst",
        "company": "Acme",
        "start": "2020",
        "end": "2022",
    }]
    merged = _merge_canonical_section_records(
        [
            {
                "record_id": "exp-1",
                "company": "Wrong Company",
                "start": "2099",
                "overview": "Built reliable reporting.",
                "bullets": ["Automated reporting."],
            },
            {"record_id": "unknown", "overview": "Must not render."},
        ],
        canonical,
    )
    assert merged == [{
        "canonical_record_id": "exp-1",
        "role": "Data Analyst",
        "company": "Acme",
        "start": "2020",
        "end": "2022",
        "overview": "Built reliable reporting.",
        "bullets": ["Automated reporting."],
    }]


def test_mycvs_explicit_empty_selection_stays_empty() -> None:
    profile = {
        "name": "Test Candidate",
        "experiences": [{"id": "exp-1", "role": "Analyst", "company": "Acme"}],
    }
    normalized = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Grounded summary."}, "experience": [
            {"record_id": "exp-1", "overview": "Generated work."}
        ]}},
        jd={"title": "Analyst"},
        evidence=[],
        profile=profile,
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
        content_plan={
            "schema_version": "cv_content_plan_v1",
            "section_policy": {},
            "records_selected_for_render": {"experience": []},
        },
    )
    assert normalized["sections"]["experience"] == []


def test_local_composition_failure_does_not_reinvoke_runtime(monkeypatch) -> None:
    runtime_calls = []
    monkeypatch.setattr(
        cv_generator_module,
        "_execute_cv_generation_runtime",
        lambda *args, **kwargs: runtime_calls.append((args, kwargs)) or object(),
    )
    monkeypatch.setattr(
        cv_generator_module,
        "_runtime_value_or_raise",
        lambda _result: {
            "provider_output": {"sections": {"summary": {"text": "Provider result"}}},
            "llm_runtime_evidence": [],
        },
    )
    monkeypatch.setattr(
        cv_generator_module,
        "_normalize_structured_cv",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("local composition failed")),
    )

    with pytest.raises(ValueError, match="local composition failed"):
        generate_cv(
            {"title": "Analyst"},
            [],
            {},
            {"name": "Jane Doe"},
            {},
        )
    assert len(runtime_calls) == 1


def test_replay_composes_without_provider_and_returns_typed_unavailable() -> None:
    result = replay_cv_composition(
        jd={"title": "Analyst"},
        profile={"name": "Jane Doe"},
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        content_plan={
            "schema_version": "cv_content_plan_v1",
            "section_policy": {},
            "plan_fingerprint": "plan-1",
        },
        provider_output={"sections": {"summary": {"text": "Grounded summary."}}},
        lineage={"attempt_id": "attempt-1"},
    )
    assert result["status"] == "replayed"
    assert result["provider_calls"] == 0
    assert "Grounded summary." in result["markdown"]

    unavailable = replay_cv_composition(
        jd={}, profile={}, config={}, content_plan=None, provider_output=None, lineage=None
    )
    assert unavailable == {
        "status": "replay_unavailable",
        "code": "replay_inputs_missing",
        "provider_calls": 0,
    }


def test_trim_preserves_protected_requirement_item_and_removes_optional_item() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Data Engineer"},
        profile={"name": "Jane Doe"},
        config={"cv": {"composition": {}}},
        fit_classification="strong",
    )
    document["sections"]["projects"] = [
        {"name": "SQL Platform", "context": "", "bullets": ["Built SQL pipelines."]},
        {"name": "Side Project", "context": "", "bullets": ["Optional detail."]},
    ]
    provenance = [
        {
            "item_id": "protected",
            "section": "projects",
            "canonical_item_key": "projects:sql platform",
            "evidence_ids": ["ev-sql"],
            "supported_requirement_ids": ["required_skill:sql"],
            "requirement_priority": "primary",
            "protected": True,
        },
        {
            "item_id": "optional",
            "section": "projects",
            "canonical_item_key": "projects:side project",
            "evidence_ids": [],
            "supported_requirement_ids": [],
            "requirement_priority": "none",
            "protected": False,
        },
    ]

    trimmed = trim_structured_cv_for_page_fit(document, provenance)

    assert [item["name"] for item in trimmed["sections"]["projects"]] == ["SQL Platform"]


def test_final_artifact_acceptance_requires_native_one_page_proof() -> None:
    assert not final_artifact_acceptance_passes(
        content_valid=True,
        render_acceptance={"render_status": "pass", "page_count": 2, "page_fit_status": "fail"},
    )
    pdf_bytes = b"%PDF-1.7\nfixture\n"
    assert final_artifact_acceptance_passes(
        content_valid=True,
        render_acceptance={
            "render_status": "pass",
            "page_count": 1,
            "page_fit_status": "pass",
            "artifact_checksum": hashlib.sha256(pdf_bytes).hexdigest(),
            "content_sha256": "c" * 64,
                "template_sha256": "a" * 64,
                "render_config_fingerprint": "b" * 64,
            "renderer_contract_version": "fitcv_native_render_v1",
                "page_geometry": {"pages": 1, "width": 595.28, "height": 841.89, "rotation": 0},
        },
        artifact_bytes=pdf_bytes,
    )


def test_render_proof_match_requires_exact_content_and_renderer_inputs() -> None:
    proof = {
        "content_sha256": "c" * 64,
        "template_sha256": "t" * 64,
        "render_config_fingerprint": "r" * 64,
        "renderer_contract_version": "fitcv_native_render_v1",
    }

    assert render_proof_matches(
        proof,
        content_sha256="c" * 64,
        template_sha256="t" * 64,
        render_config_fingerprint="r" * 64,
    )
    assert not render_proof_matches(
        proof,
        content_sha256="x" * 64,
        template_sha256="t" * 64,
        render_config_fingerprint="r" * 64,
    )


def test_native_render_acceptance_reports_one_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")
    timeouts = []

    def fake_run(command, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        if command[0] == "pandoc":
            output_path = Path(command[command.index("-o") + 1])
            output_path.write_bytes(b"fake-pdf")
            return types.SimpleNamespace(stdout="")
        if command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 1\n")
        return types.SimpleNamespace(stdout="")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    document = build_empty_structured_cv(
        jd={"title": "Data Engineer"},
        profile={"name": "Jane Doe"},
        config={"cv": {"composition": {}}},
        fit_classification="strong",
    )
    document["sections"]["summary"] = {"text": "SQL and Python data engineering."}
    document["sections"]["skills"] = {"groups": [{"label": "Core", "items": ["SQL", "Python"]}]}
    result = render_cv_native_acceptance(
        render_cv_markdown(document, {"cv": {"composition": {}}}),
        {"cv": {"composition": {}}},
        output_dir=tmp_path,
    )

    assert result["render_status"] == "pass"
    assert result["page_count"] == 1
    assert result["page_fit_status"] == "pass"
    assert len(result["artifact_checksum"]) == 64
    assert timeouts == [120, 30, 30]


def test_native_render_preserves_pdf_when_page_proof_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")

    def fake_run(command, **kwargs):
        if command[0] == "pandoc":
            Path(command[command.index("-o") + 1]).write_bytes(b"%PDF-1.7\nreadable multipage output")
        elif command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 2\nPage size: 595 x 842 pts (A4)\n")
        return types.SimpleNamespace(stdout="Candidate\n")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = render_cv_native_acceptance("# Candidate\n", {"cv": {"composition": {}}}, output_dir=tmp_path)

    pdf_path = Path(result["artifact_pdf_path"])
    assert result["page_fit_status"] == "fail"
    assert result["render_status"] == "pass"
    assert pdf_path.is_file()
    from fitcv_cp.run_artifact_contracts import verify_render_proof
    markdown = "# Candidate\n"
    assert pdf_path.read_bytes().startswith(b"%PDF-")
    assert verify_render_proof(
        result,
        content_checksum=hashlib.sha256(markdown.encode()).hexdigest(),
        artifact_bytes=pdf_path.read_bytes(),
    ).verified


def test_native_render_records_failure_without_fabricating_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")

    def fake_run(command, **kwargs):
        if command[0] == "pandoc":
            raise __import__("subprocess").CalledProcessError(
                1, command, stderr="xelatex failed: API_TOKEN=private-value for Candidate"
            )
        return types.SimpleNamespace(stdout="")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = render_cv_native_acceptance("# Candidate\n", {"cv": {"composition": {}}}, output_dir=tmp_path)

    assert result["render_status"] == "render_failed"
    assert result["result_phase"] == "conversion"
    assert result["renderer_stage"] == "converter"
    assert result["renderer_exit_code"] == 1
    assert result["renderer_exception_type"] == "CalledProcessError"
    assert "converter failed" in result["error_message"]
    assert "CalledProcessError" in result["error_message"]
    assert "private-value" not in result["error_message"]
    assert "Candidate" not in result["error_message"]
    assert result.get("artifact_pdf_path") is None
    assert (tmp_path / "cv.md").read_text(encoding="utf-8") == "# Candidate\n"


def test_native_render_creates_missing_artifact_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output_dir = tmp_path / "nested" / "artifacts"
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")

    def fake_run(command, **kwargs):
        if command[0] == "pandoc":
            Path(command[command.index("-o") + 1]).write_bytes(b"pdf")
        elif command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 1\n")
        return types.SimpleNamespace(stdout="Candidate\n")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = render_cv_native_acceptance(
        "# Candidate\n", {"cv": {"composition": {}}}, output_dir=output_dir
    )

    assert result["render_status"] == "pass"
    assert (output_dir / "cv.md").is_file()
    assert Path(result["artifact_pdf_path"]).is_file()


def test_native_render_acceptance_handles_relative_artifact_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")

    def fake_run(command, **kwargs):
        cwd = Path(kwargs["cwd"])
        if command[0] == "pandoc":
            markdown_path = Path(command[1])
            pdf_path = Path(command[command.index("-o") + 1])
            if not markdown_path.is_absolute():
                markdown_path = cwd / markdown_path
            if not pdf_path.is_absolute():
                pdf_path = cwd / pdf_path
            assert markdown_path.is_file()
            pdf_path.write_bytes(b"relative-path-pdf")
        elif command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 1\n")
        return types.SimpleNamespace(stdout="Candidate\n")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = render_cv_native_acceptance(
        "# Candidate\n", {"cv": {"composition": {}}}, output_dir=Path("artifacts") / "nested"
    )

    assert result["render_status"] == "pass"
    assert Path(result["artifact_pdf_path"]).is_file()
    assert Path(result["artifact_pdf_path"]).is_absolute()


def test_missing_optional_text_and_reference_checks_do_not_block_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "fitcv.cv_generator.shutil.which",
        lambda tool: None if tool == "pdftotext" else f"/fake/{tool}",
    )

    def fake_run(command, **_kwargs):
        if command[0] == "pandoc":
            Path(command[command.index("-o") + 1]).write_bytes(b"%PDF-1.7\nreadable")
        elif command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 2\nPage size: 595 x 842 pts (A4)\n")
        else:
            raise AssertionError(f"optional tool invoked: {command[0]}")
        return types.SimpleNamespace(stdout="")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = render_cv_native_acceptance(
        "# Candidate\n",
        {"cv": {"composition": {}, "renderer": {"reference_pdf_path": str(tmp_path / "missing-reference.pdf")}}},
        output_dir=tmp_path / "artifacts",
        markdown_native=True,
    )

    assert result["render_status"] == "pass"
    assert result["page_fit_status"] == "fail"
    assert result["reference_layout_status"] == "fail"
    assert Path(result["artifact_pdf_path"]).is_absolute()
    assert Path(result["artifact_pdf_path"]).is_absolute()

def test_native_render_handles_existing_artifact_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "cv.md").write_text("previous markdown", encoding="utf-8")
    (tmp_path / "cv.pdf").write_bytes(b"previous pdf")
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")

    def fake_run(command, **kwargs):
        if command[0] == "pandoc":
            Path(command[command.index("-o") + 1]).write_bytes(b"%PDF-1.7 replacement")
        elif command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 1\n")
        return types.SimpleNamespace(stdout="Candidate\n")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = render_cv_native_acceptance(
        "# Candidate\n", {"cv": {"composition": {}}}, output_dir=tmp_path
    )

    assert result["render_status"] == "pass"
    assert (tmp_path / "cv.md").read_text(encoding="utf-8") == "previous markdown"
    assert (tmp_path / "cv.pdf").read_bytes() == b"previous pdf"
    assert Path(result["artifact_markdown_path"]).name != "cv.md"
    assert Path(result["artifact_pdf_path"]).name != "cv.pdf"


def test_external_mycvs_renderer_writes_markdown_before_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    converter = tmp_path / "converter.py"
    stylesheet = tmp_path / "cv.css"
    regular_font = tmp_path / "Inter-Regular.ttf"
    bold_font = tmp_path / "Inter-Bold.ttf"
    for path in (converter, stylesheet, regular_font, bold_font):
        path.write_bytes(path.name.encode("utf-8"))
    release_manifest = tmp_path / "release.json"
    release_manifest.write_text(
        json.dumps(
            {
                "schema_version": "mycvs_renderer_release.v1",
                "renderer_contract_version": "mycvs_external_render_v1",
                "proof_version": "mycvs_external_render_v1",
                "converter_revision": hashlib.sha256(converter.read_bytes()).hexdigest(),
                "stylesheet_revision": hashlib.sha256(stylesheet.read_bytes()).hexdigest(),
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")
    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        commands.append(list(command))
        if str(converter) in command:
            markdown_path = Path(command[2])
            output_path = Path(command[4])
            assert markdown_path.is_file()
            assert markdown_path.read_text(encoding="utf-8") == "# Candidate\n"
            output_path.write_bytes(b"%PDF-1.7 external-render")
        elif command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 1\n")
        return types.SimpleNamespace(stdout="Candidate\n")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    config = {
        "cv": {
            "renderer": {
                "strategy": "mycvs_v1",
                "external": {
                    "converter_path": str(converter),
                    "stylesheet_path": str(stylesheet),
                    "font_regular_path": str(regular_font),
                    "font_bold_path": str(bold_font),
                    "release_manifest_path": str(release_manifest),
                }
            }
        }
    }

    monkeypatch.setattr(
        "fitcv.cv_generator.validate_mycvs_v1_markdown",
        lambda *args, **kwargs: {"content_sha256": "a" * 64},
    )
    result = render_cv_native_acceptance("# Candidate\n", config, output_dir=tmp_path)

    assert result["render_status"] == "pass"
    assert result["renderer_contract_version"] == "mycvs_external_render_v1"
    assert result["converter_revision"] == hashlib.sha256(converter.read_bytes()).hexdigest()
    assert result["stylesheet_revision"] == hashlib.sha256(stylesheet.read_bytes()).hexdigest()
    assert (tmp_path / "cv.md").read_text(encoding="utf-8") == "# Candidate\n"
    assert (tmp_path / "cv.pdf").read_bytes().startswith(b"%PDF-")
    assert commands[0][1] == str(converter)
    assert commands[0][2].endswith("cv.md")
    assert commands[0][3] == str(stylesheet)
    assert commands[0][4].endswith("cv.pdf")




def test_external_renderer_fails_closed_when_release_manifest_is_unpinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    converter = tmp_path / "converter.py"
    stylesheet = tmp_path / "cv.css"
    converter.write_text("# converter", encoding="utf-8")
    stylesheet.write_text("/* stylesheet */", encoding="utf-8")
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")
    result = render_cv_native_acceptance(
        "# Candidate\n",
        {
            "cv": {
                "renderer": {
                    "external": {
                        "enabled": True,
                        "converter_path": str(converter),
                        "stylesheet_path": str(stylesheet),
                        "release_manifest_path": str(tmp_path / "missing.json"),
                    }
                }
            }
        },
        output_dir=tmp_path,
    )

    assert result["external_renderer_requested"] is True
    assert result["external_release_status"] == "fail"
    assert result["renderer_contract_version"] == "mycvs_external_render_v1"
    assert result["renderer_path"] == "mycvs_external_v1"
    assert result["render_status"] == "render_failed"


def test_mycvs_strategy_selects_bundled_renderer_without_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FITCV_MYCVS_EXTERNAL_RENDER_ENABLED", raising=False)

    external = cv_generator_module._external_renderer_config(
        {"cv": {"renderer": {"strategy": "mycvs_v1"}}}
    )

    assert external["enabled"] == "1"
    assert Path(external["converter_path"]).parts[-4:] == (
        "scripts", "renderers", "mycvs_v1", "build_refined_converter_generic.py",
    )
    assert Path(external["stylesheet_path"]).parts[-4:] == (
        "scripts", "renderers", "mycvs_v1", "long-dang-template.css",
    )


def test_mycvs_strategy_never_falls_back_when_release_manifest_is_unpinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    converter = tmp_path / "converter.py"
    stylesheet = tmp_path / "cv.css"
    converter.write_text("# converter", encoding="utf-8")
    stylesheet.write_text("/* stylesheet */", encoding="utf-8")
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")
    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        commands.append(list(command))
        if command[0] == "pandoc":
            Path(command[command.index("-o") + 1]).write_bytes(b"%PDF-1.7 native")
        elif command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 1\n")
        return types.SimpleNamespace(stdout="Candidate\n")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    monkeypatch.setattr(
        "fitcv.cv_generator.validate_mycvs_v1_markdown",
        lambda *args, **kwargs: {"content_sha256": "a" * 64},
    )
    result = render_cv_native_acceptance(
        "# Candidate\n",
        {
            "cv": {
                "renderer": {
                    "strategy": "mycvs_v1",
                    "external": {
                        "converter_path": str(converter),
                        "stylesheet_path": str(stylesheet),
                        "release_manifest_path": str(tmp_path / "missing.json"),
                    },
                }
            }
        },
        output_dir=tmp_path,
    )

    assert result["external_renderer_requested"] is True
    assert result["external_release_status"] == "fail"
    assert result["renderer_path"] == "mycvs_external_v1"
    assert result["render_status"] != "pass"
    assert not any(command[0] == "pandoc" for command in commands)

def test_bundled_renderer_assets_match_release_manifest() -> None:
    root = Path(__file__).parents[1]
    manifest = json.loads((root / "config/policy/mycvs_v1_release.json").read_text(encoding="utf-8"))
    assets = {
        "converter_revision": root / "scripts/renderers/mycvs_v1/build_refined_converter_generic.py",
        "stylesheet_revision": root / "scripts/renderers/mycvs_v1/long-dang-template.css",
    }
    assert all(manifest[key] == hashlib.sha256(path.read_bytes()).hexdigest() for key, path in assets.items())

def test_mycvs_education_details_use_explicit_breaks_and_semantic_fields() -> None:
    details = cv_generator_module._mycvs_education_details({
        "details": "Relevant subjects: Machine Learning, Data Mining\nGPA: 1.8 (German scale)",
        "relevant_subjects": ["Machine Learning", "Data Mining"],
        "gpa": "1.8 (German scale)",
        "thesis": "Grounded Retrieval",
    })
    assert details == (
        "Thesis: Grounded Retrieval<br>Relevant subjects: Machine Learning, Data Mining"
        "<br>GPA: 1.8 (German scale)"
    )

def test_external_mycvs_renderer_uses_bundled_assets_when_paths_are_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).parents[1]
    manifest = json.loads((root / "config/policy/mycvs_v1_release.json").read_text(encoding="utf-8"))
    manifest["converter_revision"] = "0" * 64
    stale_manifest = tmp_path / "stale-release.json"
    stale_manifest.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")
    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        commands.append(list(command))
        if command[0] == sys.executable:
            Path(command[4]).write_bytes(b"%PDF-1.7 bundled-render")
        elif command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 1\n")
        return types.SimpleNamespace(stdout="Candidate\n")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = render_cv_native_acceptance(
        "# Candidate\n",
        {"cv": {"renderer": {"external": {
            "enabled": True,
            "release_manifest_path": str(stale_manifest),
        }}}},
        output_dir=tmp_path,
    )

    assert result["render_status"] == "pass"
    assert result["external_release_status"] == "pass"
    assert result["converter_revision"] == hashlib.sha256(
        Path(commands[0][1]).read_bytes()
    ).hexdigest()
    assert Path(commands[0][1]).name == "build_refined_converter_generic.py"
    assert Path(commands[0][3]).name == "long-dang-template.css"
    assert commands[0][5] == "--inter-regular"
    assert Path(commands[0][6]).name == "Inter-Regular.ttf"
    assert commands[0][7] == "--inter-bold"
    assert Path(commands[0][8]).name == "Inter-Bold.ttf"


def test_frozen_external_renderer_does_not_relaunch_fitcv_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []
    python_runtime = r"C:\Python311\python.exe"

    def fake_which(tool: str) -> str:
        return python_runtime if tool == "python" else f"/fake/{tool}"

    def fake_run(command, **kwargs):
        commands.append(list(command))
        if command[0] == python_runtime:
            Path(command[4]).write_bytes(b"%PDF-1.7 frozen-render")
        elif command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 1\n")
        return types.SimpleNamespace(stdout="Candidate\n")

    monkeypatch.setattr("fitcv.cv_generator.shutil.which", fake_which)
    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    result = render_cv_native_acceptance(
        "# Candidate\n",
        {"cv": {"renderer": {"external": {"enabled": True}}}},
        output_dir=tmp_path,
    )

    assert result["render_status"] == "pass"
    assert commands[0][0] == python_runtime
    assert Path(commands[0][1]).name == "build_refined_converter_generic.py"


def test_frozen_external_renderer_uses_python_for_explicit_converter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    converter = tmp_path / "pinned-converter.py"
    stylesheet = tmp_path / "cv.css"
    converter.write_text("# converter\n", encoding="utf-8")
    stylesheet.write_text("/* stylesheet */\n", encoding="utf-8")
    release_manifest = tmp_path / "release.json"
    release_manifest.write_text(
        json.dumps(
            {
                "schema_version": "mycvs_renderer_release.v1",
                "renderer_contract_version": "mycvs_external_render_v1",
                "converter_revision": hashlib.sha256(converter.read_bytes()).hexdigest(),
                "stylesheet_revision": hashlib.sha256(stylesheet.read_bytes()).hexdigest(),
                "proof_version": "mycvs_external_render_v1",
            }
        ),
        encoding="utf-8",
    )
    python_runtime = r"C:\Python311\python.exe"
    commands: list[list[str]] = []

    def fake_which(tool: str) -> str:
        return f"/fake/{tool}"

    def fake_run(command, **kwargs):
        commands.append(list(command))
        if command[0] == python_runtime:
            Path(command[4]).write_bytes(b"%PDF-1.7 explicit-render")
        elif command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 1\n")
        return types.SimpleNamespace(stdout="Candidate\n")

    monkeypatch.setattr("fitcv.cv_generator.shutil.which", fake_which)
    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    result = render_cv_native_acceptance(
        "# Candidate\n",
        {
            "cv": {
                "renderer": {
                    "external": {
                        "enabled": True,
                        "converter_path": str(converter),
                        "stylesheet_path": str(stylesheet),
                        "python_path": python_runtime,
                        "release_manifest_path": str(release_manifest),
                    }
                }
            }
        },
        output_dir=tmp_path,
    )

    assert result["render_status"] == "pass"
    assert commands[0][0] == python_runtime
    assert commands[0][1] == str(converter)


def test_project_authorized_profile_keeps_identity_and_selected_records() -> None:
    profile = {
        "name": "Jane Doe",
        "contact": {"email": "jane@example.test"},
        "experiences": [
            {"id": "exp-1", "company": "Selected", "evidence": [{"id": "ev-1"}]},
            {"id": "exp-2", "company": "Unselected", "evidence": [{"id": "ev-2"}]},
        ],
        "education": [{"id": "edu-1", "institution": "Selected University"}],
    }

    projected = project_authorized_profile(profile, [{"evidence_id": "ev-1"}])

    assert projected["name"] == "Jane Doe"
    assert projected["contact"] == profile["contact"]
    assert [item["company"] for item in projected["experiences"]] == ["Selected"]
    assert projected["education"] == []


# ── build_generation_prompt ───────────────────────────────────────────────────

def test_build_structured_generation_prompt_includes_allow_lists() -> None:
    prompt = build_structured_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[{"name": "GA4 Project", "skills": ["SQL", "Power BI"]}],
        gap={"matched": ["SQL"], "missing": []},
        template="",
        profile={
            "skills": [{"name": "SQL"}, {"name": "Power BI"}, {"name": "Observability"}],
            "experiences": [],
            "projects": [],
        },
        config={},
    )
    assert "Allowed Skills (selected-evidence only)" in prompt
    assert "sql" in prompt.lower()
    assert "power bi" in prompt.lower()
    assert "observability" not in prompt.lower()


def test_structured_prompt_allows_baseline_profile_when_no_job_claims_are_approved() -> None:
    prompt = build_structured_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["Python"]},
        evidence=[{"evidence_id": "ev-exp", "evidence_type": "experience_entry", "text": "Built pipelines"}],
        gap={"matched": [], "missing": ["Python"]},
        template="",
        profile={"experiences": [{"company": "ACME"}], "skills": [{"name": "SQL"}]},
        config={},
        content_plan={"approved_claims": [], "approved_evidence_ids": []},
    )

    assert "No verified job-specific claims were approved" in prompt
    assert "do not leave sections empty solely because approved_claims is empty" in prompt
    assert "Use only approved claims and evidence ids" not in prompt

def test_generation_language_uses_application_request_over_jd_and_detected_text() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Analyst", "description": "Bitte Lebenslauf auf Deutsch. Wir seek an analyst."},
        evidence=[], gap={}, template="",
        config={"cv": {"locale": "en-US"}},
    )
    assert "Write all recruiter-facing narrative in English" in prompt


def test_generation_language_uses_jd_instruction_then_detects_primary_language() -> None:
    explicit = build_generation_prompt(
        jd={"title": "Analyst", "description": "Please submit your CV in English. Wir suchen erfahrene Analysten und bieten moderne Aufgaben."},
        evidence=[], gap={}, template="",
    )
    detected = build_generation_prompt(
        jd={"title": "Datenanalyst", "description": "Sie bringen Erfahrung mit Datenanalyse und Berichterstattung mit."},
        evidence=[], gap={}, template="",
    )
    assert "Write all recruiter-facing narrative in English" in explicit
    assert "Write all recruiter-facing narrative in German" in detected


def test_generation_language_uses_first_conflicting_explicit_jd_instruction() -> None:
    prompt = build_generation_prompt(
        jd={
            "title": "Analyst",
            "description": "Please submit your CV in English. Bitte Lebenslauf auf Deutsch.",
        },
        evidence=[], gap={}, template="",
    )

    assert "Write all recruiter-facing narrative in English" in prompt


def test_generation_language_detects_primary_language_in_bilingual_jd() -> None:
    prompt = build_generation_prompt(
        jd={
            "title": "Analyst",
            "description": "Wir suchen erfahrene Analysten und bieten moderne Aufgaben. The role supports our international team.",
        },
        evidence=[], gap={}, template="",
    )
    assert "Write all recruiter-facing narrative in German" in prompt

def test_generation_language_uses_english_fallback_for_bilingual_or_undetectable_jd() -> None:
    bilingual = build_generation_prompt(
        jd={"title": "Analyst", "description": "Analyze data. Analysieren Sie Daten."},
        evidence=[], gap={}, template="",
    )
    unknown = build_generation_prompt(
        jd={"title": "Analyst", "description": "Data / Daten"},
        evidence=[], gap={}, template="",
    )
    assert "Write all recruiter-facing narrative in English" in bilingual
    assert "Write all recruiter-facing narrative in English" in unknown

def test_runtime_sends_resolved_language_in_single_existing_writer_call(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    captured: list[object] = []
    monkeypatch.setattr(
        "fitcv.cv_generator.execute_llm_task",
        lambda request, **_: captured.append(request) or SimpleNamespace(status="failed"),
    )
    result = _execute_cv_generation_runtime(
        jd={"title": "Analyst", "description": "Sie bringen Erfahrung mit Datenanalyse mit."},
        evidence=[], gap={}, profile={}, config={}, fit_classification="strong",
    )
    assert result.status == "failed"
    assert len(captured) == 1
    assert "Write all recruiter-facing narrative in German" in captured[0].prompt

def test_structured_cv_locale_uses_same_resolved_language_as_writer_prompt() -> None:
    jd = {"title": "Analyst", "description": "Sie bringen Erfahrung mit Datenanalyse mit."}
    config = {"cv": {"renderer": {"strategy": "mycvs_v1"}}}
    prompt = build_generation_prompt(jd=jd, evidence=[], gap={}, template="", config=config)
    document = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Grounded summary."}}},
        jd=jd,
        evidence=[],
        profile={},
        config=config,
        fit_classification="strong",
    )
    validate_structured_cv(document, config)
    assert "Write all recruiter-facing narrative in German" in prompt
    assert document["locale"] == "de"

def test_generation_language_detects_cleaned_german_job_description() -> None:
    jd = {
        "title": "Analyst",
        "description": "The role has responsibilities and experience requirements.",
        "description_cleaned": "Sie bringen Erfahrung mit Datenanalyse und Berichterstattung mit.",
    }
    config = {"cv": {"renderer": {"strategy": "mycvs_v1"}}}
    prompt = build_generation_prompt(jd=jd, evidence=[], gap={}, template="", config=config)
    document = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Grounded summary."}}},
        jd=jd,
        evidence=[],
        profile={},
        config=config,
        fit_classification="strong",
    )

    assert "Write all recruiter-facing narrative in German" in prompt
    assert document["locale"] == "de"

def test_build_generation_prompt_contains_evidence() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[{"name": "GA4 Project", "skills": ["SQL"]}],
        gap={"matched": ["SQL"], "missing": []},
        template="# {{ candidate.name }}",
    )
    assert "GA4 Project" in prompt
    assert "SQL" in prompt


def test_build_generation_prompt_includes_missing_skills() -> None:
    """Missing skills from the gap should appear in the prompt as constraints."""
    prompt = build_generation_prompt(
        jd={"title": "DE", "required_skills": ["SQL", "Terraform"]},
        evidence=[{"name": "X", "skills": ["SQL"]}],
        gap={"matched": ["SQL"], "missing": ["Terraform"]},
        template="",
    )
    assert "Terraform" in prompt


def test_build_generation_prompt_includes_jd_title() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Analytics Engineer", "required_skills": []},
        evidence=[],
        gap={"matched": [], "missing": []},
        template="",
    )
    assert "Analytics Engineer" in prompt


def test_build_generation_prompt_empty_evidence_no_crash() -> None:
    """Empty evidence list must not crash."""
    prompt = build_generation_prompt(
        jd={"title": "DE", "required_skills": []},
        evidence=[],
        gap={"matched": [], "missing": []},
        template="",
    )
    assert isinstance(prompt, str)


def test_build_generation_prompt_includes_grounding_constraints_from_profile() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[
            {
                "evidence_type": "experience_entry",
                "company": "Acme Analytics GmbH",
                "role": "Data Engineer",
                "bullets": ["Built grounded reporting workflows."],
                "skills": ["SQL"],
            },
            {
                "evidence_type": "project_entry",
                "name": "FitCV Pipeline",
                "highlights": ["Built grounded CV automation."],
            },
        ],
        gap={"matched": ["SQL"], "missing": []},
        template="",
        profile={
            "experiences": [
                {"company": "Acme Analytics GmbH"},
                {"company": "Fintech Startup GmbH"},
            ],
            "projects": [{"name": "FitCV Pipeline"}],
        },
    )
    assert "Acme Analytics GmbH" in prompt
    assert "FitCV Pipeline" in prompt
    assert "Only use employers named in selected evidence: Acme Analytics GmbH" in prompt
    assert "Only use project names named in selected evidence: FitCV Pipeline" in prompt
    assert "Fintech Startup GmbH" not in prompt
    assert "Every summary, experience bullet, and project bullet must be supported by selected evidence text" in prompt


def test_build_generation_prompt_preserves_projected_selected_evidence_contract() -> None:
    prompt = build_structured_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["Python"]},
        evidence=[
            {
                "evidence_type": "candidate_evidence",
                "source_section": "experiences",
                "parent_title": "Senior Data Engineer",
                "organization": "Acme Analytics GmbH",
                "name": "Built grounded data pipelines.",
                "text": "Built grounded data pipelines.",
                "skills": ["Python"],
            }
        ],
        gap={"matched": ["Python"], "missing": []},
        template="",
        profile={
            "experiences": [
                {"company": "Acme Analytics GmbH"},
                {"company": "Fintech Startup GmbH"},
            ],
            "projects": [],
        },
        config={},
    )

    assert "Selected Experience Evidence" in prompt
    assert "Company: Acme Analytics GmbH" in prompt
    assert "Relevant bullet: Built grounded data pipelines." in prompt
    assert "Only use employers named in selected evidence: Acme Analytics GmbH" in prompt
    assert "Fintech Startup GmbH" not in prompt


def test_build_generation_prompt_keeps_project_only_evidence_out_of_experience() -> None:
    prompt = build_structured_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["Python"]},
        evidence=[
            {
                "evidence_type": "candidate_evidence",
                "source_section": "projects",
                "parent_title": "FitCV Pipeline",
                "name": "Built grounded CV automation.",
                "text": "Built grounded CV automation.",
            }
        ],
        gap={"matched": ["Python"], "missing": []},
        template="",
        profile={"experiences": [{"company": "Acme Analytics GmbH"}], "projects": []},
        config={},
    )

    assert "set the Experience section to []" in prompt
    assert "never use a project name as an Experience.company or employer" in prompt


def test_build_generation_prompt_marks_non_work_evidence() -> None:
    prompt = build_structured_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": []},
        evidence=[
            {
                "evidence_type": "candidate_evidence",
                "source_section": "education",
                "name": "Data Engineering Student Club — co-organizer",
                "text": "Data Engineering Student Club — co-organizer",
            }
        ],
        gap={"matched": [], "missing": []},
        template="",
        profile={"experiences": [{"company": "Acme Analytics GmbH"}], "projects": []},
        config={},
    )

    assert "Selected Education Evidence (not work history)" in prompt
    assert "education, achievement, volunteering, or project evidence into employment" in prompt


def test_build_generation_prompt_requires_exact_candidate_name_in_header() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[{"name": "GA4 Project", "skills": ["SQL"]}],
        gap={"matched": ["SQL"], "missing": []},
        template="",
        profile={
            "name": "Jane Doe",
            "experiences": [],
            "projects": [],
            "skills": [],
        },
    )
    assert "Use this exact candidate name in the header: Jane Doe" in prompt
    assert "Do not output placeholder names such as Candidate Name" in prompt


def test_build_generation_prompt_restricts_skills_section_to_candidate_skill_whitelist() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[{"name": "GA4 Project", "skills": ["SQL"]}],
        gap={"matched": ["SQL"], "missing": []},
        template="",
        profile={
            "skills": [{"name": "SQL"}, {"name": "Python"}],
            "experiences": [],
            "projects": [],
        },
    )
    assert "Allowed Skills (selected-evidence only):" in prompt
    assert "SQL" in prompt
    assert "Python" not in prompt
    assert "Do not add profile-only skills" in prompt


def test_build_generation_prompt_includes_grouped_experience_blocks() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL", "BigQuery"]},
        evidence=[
            {
                "evidence_type": "experience_entry",
                "role": "Senior Data Engineer",
                "company": "Acme Analytics GmbH",
                "start": "2023-01",
                "end": "present",
                "bullets": [
                    "Built GA4 to BigQuery pipeline processing 2M daily events.",
                    "Designed Pub/Sub to Dataflow streaming architecture.",
                ],
                "skills": ["BigQuery", "SQL", "Python"],
                "name": "Senior Data Engineer — Acme Analytics GmbH",
            }
        ],
        gap={"matched": ["SQL"], "missing": []},
        template="",
    )
    assert "Experience Entry" in prompt
    assert "Role: Senior Data Engineer" in prompt
    assert "Company: Acme Analytics GmbH" in prompt
    assert "Dates: 2023-01 to present" in prompt
    assert "Built GA4 to BigQuery pipeline processing 2M daily events." in prompt


def test_build_generation_prompt_keeps_project_evidence_available() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL", "Python"]},
        evidence=[
            {
                "evidence_type": "project",
                "name": "FitCV",
                "skills": ["Python", "SQL"],
                "business_value": "End-to-end CV generation pipeline",
            }
        ],
        gap={"matched": ["SQL"], "missing": []},
        template="",
    )
    assert "Selected Evidence" in prompt
    assert "- FitCV: Python, SQL" in prompt


def test_build_generation_prompt_includes_grouped_project_blocks() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["Python", "BigQuery"]},
        evidence=[
            {
                "evidence_type": "project_entry",
                "name": "FitCV — AI-Powered CV Generation Pipeline",
                "duration": "2024-01 — present",
                "skills": ["Python", "BigQuery", "Gemini"],
                "tech_stack": [
                    "Backend: Python, FastAPI",
                    "Data: BigQuery",
                    "AI: Gemini",
                ],
                "business_value": "Reduced manual CV tailoring time from 2 hours to under 5 minutes.",
                "highlights": [
                    "Ingested 5000+ postings",
                    "Achieved 89% relevance score",
                ],
            }
        ],
        gap={"matched": ["Python"], "missing": []},
        template="",
    )
    assert "Project Entry" in prompt
    assert "Name: FitCV — AI-Powered CV Generation Pipeline" in prompt
    assert "Duration: 2024-01 — present" in prompt
    assert "Business value: Reduced manual CV tailoring time from 2 hours to under 5 minutes." in prompt
    assert "Relevant stack:" in prompt
    assert "- Backend: Python, FastAPI" in prompt
    assert "Relevant highlights:" in prompt
    assert "- Ingested 5000+ postings" in prompt


def test_build_generation_prompt_sparse_project_entry_degrades_gracefully() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Analytics Engineer", "required_skills": ["Python"]},
        evidence=[
            {
                "evidence_type": "project_entry",
                "name": "Internal Reporting Tool",
                "duration": "2022",
                "skills": ["Python", "SQL"],
                "tech_stack": [],
                "business_value": "",
                "highlights": [],
            }
        ],
        gap={"matched": ["Python"], "missing": []},
        template="",
    )
    assert "Project Entry" in prompt
    assert "Name: Internal Reporting Tool" in prompt
    assert "Duration: 2022" in prompt
    assert "Relevant stack:" not in prompt
    assert "Relevant highlights:" not in prompt
    assert "Business value:" not in prompt


def test_build_generation_prompt_includes_role_level_supporting_evidence_and_adaptive_guidance() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Analytics Engineer", "required_skills": ["Analytics", "Python"]},
        evidence=[
            {
                "evidence_type": "experience_entry",
                "role": "Data Engineer",
                "company": "Fintech Startup GmbH",
                "start": "2021-06",
                "end": "2022-12",
                "bullets": [
                    "Built self-service Looker dashboards for KPI monitoring.",
                    "Automated KPI reporting workflows for analytics stakeholders.",
                ],
                "skills": ["Analytics", "Python", "Looker"],
            },
            {
                "evidence_type": "achievement",
                "name": "Reduced ad-hoc reporting requests by 60%",
                "skills": ["Analytics"],
                "business_value": "",
            },
        ],
        gap={"matched": ["Analytics"], "missing": []},
        template="",
    )
    assert "Supporting evidence:" in prompt
    assert "- Achievement: Reduced ad-hoc reporting requests by 60%" in prompt
    assert "summarize or combine grounded facts where helpful" in prompt
    assert "emphasize the bullets most relevant to the target JD" in prompt


def test_build_generation_prompt_requires_selected_evidence_grounding() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Data Analyst", "required_skills": ["SQL"]},
        evidence=[
            {
                "evidence_type": "experience_entry",
                "role": "Data Analyst",
                "company": "ACME",
                "skills": ["SQL"],
                "matched_channels": ["required_skill_support", "responsibility_alignment"],
                "selection_reasons": ["required_skill_support", "responsibility_alignment"],
            }
        ],
        gap={"matched": ["SQL"], "missing": []},
        template="",
        evidence_selection_summary={"selected_evidence_ids": ["exp-1"], "selected_evidence_count": 1},
    )
    assert "Stay within the selected evidence bundle for this job." in prompt
    assert "If a responsibility, domain, or role-positioning claim is not supported by the selected evidence, omit it." in prompt


# ── select_template_variant ───────────────────────────────────────────────────

def test_select_template_variant_returns_known_string() -> None:
    """select_template_variant reads job_family from enriched JD — no new classification."""
    jd = {"job_family": "data_engineering"}
    variant = select_template_variant(jd)
    assert isinstance(variant, str)
    assert len(variant) > 0


def test_select_template_variant_known_families() -> None:
    """Each documented job_family returns a non-empty variant string."""
    families = ["data_engineering", "analytics", "data_science", "ml_engineering"]
    for family in families:
        variant = select_template_variant({"job_family": family})
        assert isinstance(variant, str) and len(variant) > 0


def test_select_template_variant_unknown_family_returns_default() -> None:
    """Unknown or missing job_family → a safe default (not a crash)."""
    assert isinstance(select_template_variant({}), str)
    assert isinstance(select_template_variant({"job_family": None}), str)
    assert isinstance(select_template_variant({"job_family": "unknown_role"}), str)


# ── render_cv_template ────────────────────────────────────────────────────────

def test_render_cv_template_fills_slots() -> None:
    """Jinja2 template renders with selected_skills, selected_experiences, selected_projects."""
    template_str = "Skills: {{ selected_skills | join(', ') }}"
    rendered = render_cv_template(
        template_str=template_str,
        selected_skills=["SQL", "Python"],
        selected_experiences=[],
        selected_projects=[],
        candidate={"name": "Jane Doe"},
        headline="Senior Data Engineer",
        summary="Experienced DE.",
    )
    assert "SQL" in rendered
    assert "Python" in rendered


def test_render_cv_template_candidate_name() -> None:
    template_str = "# {{ candidate.name }}"
    rendered = render_cv_template(
        template_str=template_str,
        selected_skills=[],
        selected_experiences=[],
        selected_projects=[],
        candidate={"name": "Alice"},
        headline="",
        summary="",
    )
    assert "Alice" in rendered


def test_render_cv_template_experience_bullets() -> None:
    template_str = (
        "{% for exp in selected_experiences %}"
        "{{ exp.role }} at {{ exp.company }}"
        "{% endfor %}"
    )
    rendered = render_cv_template(
        template_str=template_str,
        selected_skills=[],
        selected_experiences=[
            {"role": "DE", "company": "Acme", "start": "2021", "end": "2023", "bullets": []}
        ],
        selected_projects=[],
        candidate={"name": "Bob"},
        headline="",
        summary="",
    )
    assert "DE" in rendered
    assert "Acme" in rendered


def test_build_empty_structured_cv_preserves_empty_section_defaults() -> None:
    doc = build_empty_structured_cv(
        jd={"job_url": "https://example.com/jobs/1", "title": "Data Analyst"},
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )
    assert doc["schema_version"] == "cv_doc_v1"
    assert doc["sections"]["experience"] == []
    assert doc["sections"]["projects"] == []
    assert doc["sections"]["education"] == []
    assert doc["sections"]["skills"]["groups"] == []
    assert doc["sections"]["certifications"] == []
    assert doc["sections"]["languages"] == []


def test_validate_structured_cv_accepts_valid_shape() -> None:
    doc = build_empty_structured_cv(
        jd={"job_url": "https://example.com/jobs/1", "title": "Data Analyst"},
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )
    doc["sections"]["summary"] = {"text": "Experienced analyst."}
    doc["sections"]["skills"] = {
        "groups": [{"label": "Core", "items": ["SQL", "Python"]}],
    }
    validate_structured_cv(doc)


def test_validate_structured_cv_rejects_missing_required_sections() -> None:
    doc = build_empty_structured_cv(
        jd={"job_url": "https://example.com/jobs/1", "title": "Data Analyst"},
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )
    del doc["sections"]["summary"]
    with pytest.raises(ValueError, match="summary"):
        validate_structured_cv(doc)


def test_validate_structured_cv_respects_config_required_sections_when_provided() -> None:
    doc = build_empty_structured_cv(
        jd={"job_url": "https://example.com/jobs/1", "title": "Data Analyst"},
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )
    del doc["sections"]["summary"]

    config = {
        "cv": {
            "composition": {
                "summary": {"enabled": False},
                "experience": {"enabled": True, "required": True},
                "skills": {"enabled": True, "required": True},
            }
        },
        "required_cv_sections": ["Experience", "Skills"],
    }

    validate_structured_cv(doc, config=config)

def test_live_schema_required_sections_match_default_validator_shape() -> None:
    schema = build_live_structured_cv_response_schema()
    required = schema["properties"]["sections"]["required"]  # type: ignore[index]
    assert required == [
        "header",
        "summary",
        "experience",
        "projects",
        "education",
        "skills",
        "certifications",
        "publications",
        "languages",
    ]

def test_live_schema_required_sections_match_config_required_sections() -> None:
    config = {
        "cv": {
            "composition": {
                "summary": {"enabled": False},
                "experience": {"enabled": True, "required": True},
                "skills": {"enabled": True, "required": True},
            }
        },
        "required_cv_sections": ["Experience", "Skills"],
    }
    schema = build_live_structured_cv_response_schema(config=config)
    required = schema["properties"]["sections"]["required"]  # type: ignore[index]
    assert required == ["header", "experience", "skills"]


def test_live_schema_config_properties_match_required_sections_for_strict_json_schema() -> None:
    for publications_enabled in (False, True):
        config = {
            "cv": {
                "composition": {
                    "summary": {"enabled": False},
                    "experience": {"enabled": True, "required": True},
                    "skills": {"enabled": True, "required": True},
                    "publications": {"enabled": publications_enabled, "required": True},
                }
            }
        }
        sections_schema = build_live_structured_cv_response_schema(config=config)["properties"]["sections"]

        expected_required = {"header", "experience", "skills"}
        if publications_enabled:
            expected_required.add("publications")
        assert set(sections_schema["required"]) == expected_required
        assert set(expected_required).issubset(set(sections_schema["properties"]))
        assert "publications" in sections_schema["properties"]


def test_cv_generation_uses_non_strict_schema_for_optional_section_presence(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_execute(request: object, **_: object) -> object:
        captured["request"] = request
        return object()

    monkeypatch.setattr("fitcv.cv_generator.build_structured_generation_prompt", lambda **_: "prompt")
    monkeypatch.setattr("fitcv.cv_generator.execute_llm_task", fake_execute)

    _execute_cv_generation_runtime(
        jd={"title": "Data Analyst", "job_url": "https://example.com/jobs/1"},
        evidence=[],
        gap={},
        profile={"name": "Jane Doe"},
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )

    request = captured["request"]
    assert request.schema_strict is False  # type: ignore[union-attr]
    assert request.schema["properties"]["sections"]["required"] == ["header", "summary"]  # type: ignore[union-attr]

def test_provider_output_capture_runs_before_composition(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    output = {"sections": {"summary": {"text": "Persist me"}}}
    captured: list[dict[str, object]] = []
    monkeypatch.setattr("fitcv.cv_generator.build_structured_generation_prompt", lambda **_: "prompt")
    monkeypatch.setattr(
        "fitcv.cv_generator.execute_llm_task",
        lambda *_args, **_kwargs: SimpleNamespace(status="succeeded", parsed_value={"provider_output": output}),
    )
    result = _execute_cv_generation_runtime(
        jd={}, evidence=[], gap={}, profile={}, config={}, fit_classification="strong",
        provider_output_capture=captured.append,
    )
    assert result.status == "succeeded"
    assert captured == [output]

def test_live_schema_contact_properties_are_all_required_for_strict_provider_schema() -> None:
    contact_schema = build_live_structured_cv_response_schema()["properties"]["sections"]["properties"]["header"]["properties"]["contact"]

    assert set(contact_schema["properties"]) == set(contact_schema["required"])


def test_live_schema_all_closed_objects_require_every_declared_property() -> None:
    schema = build_live_structured_cv_response_schema()

    def assert_closed_objects_are_strict(node: object) -> None:
        if isinstance(node, dict):
            properties = node.get("properties")
            if node.get("additionalProperties") is False and isinstance(properties, dict):
                assert set(properties) == set(node.get("required") or [])
            for value in node.values():
                assert_closed_objects_are_strict(value)
        elif isinstance(node, list):
            for value in node:
                assert_closed_objects_are_strict(value)

    assert_closed_objects_are_strict(schema)


def test_validate_structured_cv_rejects_malformed_skills_groups() -> None:
    doc = build_empty_structured_cv(
        jd={"job_url": "https://example.com/jobs/1", "title": "Data Analyst"},
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )
    doc["sections"]["skills"] = {"groups": [{"label": "Core", "items": "SQL"}]}
    with pytest.raises(ValueError, match="skills.groups"):
        validate_structured_cv(doc)


def test_render_cv_markdown_consumes_structured_cv(tmp_path: Path) -> None:
    """@proves cv_system.structured-cv-generation"""
    template_path = tmp_path / "cv_template.md"
    template_path.write_text(
        "# {{ candidate.name }}\n"
        "**{{ headline }}**\n\n"
        "## Summary\n"
        "{{ summary }}\n\n"
        "## Skills\n"
        "{{ selected_skills | join(', ') }}\n\n"
        "## Experience\n"
        "{% for exp in selected_experiences %}- {{ exp.role }} at {{ exp.company }}\n{% endfor %}",
        encoding="utf-8",
    )
    structured_cv = build_empty_structured_cv(
        jd={"job_url": "https://example.com/jobs/1", "title": "Data Analyst"},
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )
    structured_cv["sections"]["header"] = {
        "name": "Jane Doe",
        "title": "Senior Data Analyst",
        "location": "Berlin",
        "contact": {"email": None, "phone": None, "linkedin": None},
    }
    structured_cv["sections"]["summary"] = {"text": "Builds decision-grade analytics."}
    structured_cv["sections"]["skills"] = {
        "groups": [{"label": "Core", "items": ["SQL", "Python"]}],
    }
    structured_cv["sections"]["experience"] = [
        {
            "role": "Data Analyst",
            "company": "Acme",
            "start": "2022-01",
            "end": "2025-03",
            "location": None,
            "bullets": ["Built KPI reporting."],
        }
    ]

    rendered = render_cv_markdown(
        structured_cv,
        {"cv": {"preset": "europass"}, "_template_path": str(template_path)},
    )

    assert "Jane Doe" in rendered
    assert "Senior Data Analyst" in rendered
    assert "Builds decision-grade analytics." in rendered
    assert "SQL, Python" in rendered
    assert "Data Analyst at Acme" in rendered


def test_render_cv_markdown_omits_disabled_sections_from_final_markdown(tmp_path: Path) -> None:
    template_path = tmp_path / "cv_template.md"
    template_path.write_text(
        "# {{ candidate.name }}\n"
        "**{{ headline }}**\n\n"
        "## Summary\n"
        "{{ summary }}\n\n"
        "## Skills\n"
        "{{ selected_skills | join(', ') }}\n\n"
        "## Experience\n"
        "{% for exp in selected_experiences %}- {{ exp.role }} at {{ exp.company }}\n{% endfor %}\n"
        "## Education\n"
        "{% for edu in selected_education %}- {{ edu.degree }}\n{% endfor %}\n",
        encoding="utf-8",
    )
    structured_cv = build_empty_structured_cv(
        jd={"job_url": "https://example.com/jobs/1", "title": "Data Analyst"},
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )
    structured_cv["sections"]["header"] = {
        "name": "Jane Doe",
        "title": "Senior Data Analyst",
        "location": "Berlin",
        "contact": {"email": None, "phone": None, "linkedin": None},
    }
    structured_cv["sections"]["summary"] = {"text": "Builds decision-grade analytics."}
    structured_cv["sections"]["skills"] = {
        "groups": [{"label": "Core", "items": ["SQL", "Python"]}],
    }
    structured_cv["sections"]["experience"] = [
        {
            "role": "Data Analyst",
            "company": "Acme",
            "start": "2022-01",
            "end": "2025-03",
            "location": None,
            "bullets": ["Built KPI reporting."],
        }
    ]
    structured_cv["sections"]["education"] = [
        {
            "degree": "MSc Data Science",
            "institution": "TU Berlin",
            "field": None,
            "start": "2019",
            "end": "2021",
        }
    ]

    rendered = render_cv_markdown(
        structured_cv,
        {
            "cv": {
                "preset": "europass",
                "composition": {
                    "summary": {"enabled": False},
                    "skills": {"enabled": False},
                    "experience": {"enabled": True},
                    "education": {"enabled": False},
                },
            },
            "_template_path": str(template_path),
        },
    )

    assert "## Experience" in rendered
    assert "Data Analyst at Acme" in rendered
    assert "## Summary" not in rendered
    assert "Builds decision-grade analytics." not in rendered
    assert "## Skills" not in rendered
    assert "SQL, Python" not in rendered
    assert "## Education" not in rendered
    assert "MSc Data Science" not in rendered


def test_normalize_structured_cv_coerces_null_section_lists() -> None:
    normalized = _normalize_structured_cv(
        {
            "sections": {
                "header": {"name": "Jane Doe", "title": "Data Analyst"},
                "summary": {"text": "Grounded summary."},
                "experience": None,
                "projects": None,
                "education": None,
                "skills": {"groups": None},
                "certifications": None,
                "publications": None,
                "languages": None,
            }
        },
        jd={"job_url": "https://example.com/jobs/1", "title": "Data Analyst"},
        evidence=[],
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )

    assert normalized["sections"]["experience"] == []
    assert normalized["sections"]["projects"] == []
    assert normalized["sections"]["education"] == []
    assert normalized["sections"]["skills"]["groups"] == []
    assert normalized["sections"]["certifications"] == []
    assert normalized["sections"]["publications"] == []
    assert normalized["sections"]["languages"] == []


def test_normalize_structured_cv_filters_synthetic_education_rows() -> None:
    normalized = _normalize_structured_cv(
        {
            "sections": {
                "header": {"name": "Jane Doe", "title": "Data Analyst"},
                "summary": {"text": "Grounded summary."},
                "education": [
                    {
                        "degree": "Not specified",
                        "institution": "None",
                        "field": None,
                        "start": "None",
                        "end": "None",
                    },
                    {
                        "degree": "MSc Data Science",
                        "institution": "TU Berlin",
                        "field": None,
                        "start": "2019",
                        "end": "2021",
                    },
                ],
            }
        },
        jd={"job_url": "https://example.com/jobs/1", "title": "Data Analyst"},
        evidence=[],
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass", "composition": {"education": {"enabled": True}}}},
        fit_classification="strong",
    )

    assert len(normalized["sections"]["education"]) == 1
    assert normalized["sections"]["education"][0]["degree"] == "MSc Data Science"

def test_normalize_structured_cv_filters_synthetic_rows_in_other_sections() -> None:
    normalized = _normalize_structured_cv(
        {
            "sections": {
                "header": {"name": "Jane Doe", "title": "Data Analyst"},
                "summary": {"text": "Grounded summary."},
                "projects": [
                    {"name": "Not specified", "context": "None", "bullets": ["None"]},
                    {"name": "FitCV", "context": "Pipeline", "bullets": ["Shipped release"]},
                ],
                "certifications": [
                    {"name": "None", "issuer": "None", "year": "None"},
                    {"name": "AWS SA", "issuer": "Amazon", "year": "2024"},
                ],
                "publications": [
                    {"title": "Not provided", "publisher": "None", "year": "None"},
                    {"title": "Paper A", "publisher": "ACM", "year": "2023"},
                ],
                "languages": [
                    {"name": "None", "level": "None"},
                    {"name": "English", "level": "C2"},
                ],
            }
        },
        jd={"job_url": "https://example.com/jobs/1", "title": "Data Analyst"},
        evidence=[],
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )

    assert len(normalized["sections"]["projects"]) == 1
    assert normalized["sections"]["projects"][0]["name"] == "FitCV"
    assert len(normalized["sections"]["certifications"]) == 1
    assert normalized["sections"]["certifications"][0]["name"] == "AWS SA"
    assert len(normalized["sections"]["publications"]) == 1
    assert normalized["sections"]["publications"][0]["title"] == "Paper A"
    assert len(normalized["sections"]["languages"]) == 1
    assert normalized["sections"]["languages"][0]["name"] == "English"

def test_normalize_structured_cv_drops_skills_outside_selected_evidence() -> None:
    normalized = _normalize_structured_cv(
        {
            "sections": {
                "header": {"name": "Jane Doe", "title": "Data Analyst"},
                "summary": {"text": "Grounded summary."},
                "skills": {
                    "groups": [
                        {"label": "Core", "items": ["SQL", "research"]},
                    ]
                },
            }
        },
        jd={"job_url": "https://example.com/jobs/1", "title": "Data Analyst"},
        evidence=[{"skills": ["SQL", "Python"]}],
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )

    assert normalized["sections"]["skills"]["groups"] == [
        {"label": "Core", "items": ["SQL"]}
    ]

def test_normalize_cv_markdown_is_deterministic() -> None:
    raw = "# Jane Doe\n\n## Experience\n* built pipelines\n\n\n## Projects\n• shipped feature\n"
    once = _normalize_cv_markdown(raw)
    twice = _normalize_cv_markdown(once)
    assert once == twice
    assert "\r" not in once
    assert "* built pipelines" not in once
    assert "• shipped feature" not in once
    assert "- built pipelines" in once
    assert "- shipped feature" in once

def test_normalize_cv_markdown_compacts_blank_lines_between_bullets() -> None:
    raw = (
        "# Jane Doe\n"
        "## Experience\n"
        "- Built ETL\n"
        "\n"
        "- Improved latency\n"
    )
    normalized = _normalize_cv_markdown(raw)
    assert "- Built ETL\n- Improved latency" in normalized

def test_render_cv_markdown_applies_normalization(tmp_path: Path) -> None:
    template_path = tmp_path / "cv_template.md"
    template_path.write_text(
        "# {{ candidate.name }}\n"
        "**{{ headline }}**\n"
        "## Summary\n"
        "{{ summary }}\n"
        "## Experience\n"
        "{% for exp in selected_experiences %}\n"
        "### {{ exp.role }}\n"
        "{% for bullet in exp.bullets %}\n"
        "* {{ bullet }}\n"
        "{% endfor %}\n"
        "{% endfor %}\n"
        "## Projects\n"
        "{% for proj in selected_projects %}\n"
        "### {{ proj.name }}\n"
        "{{ proj.description }}\n"
        "{% endfor %}\n",
        encoding="utf-8",
    )
    structured_cv = build_empty_structured_cv(
        jd={"title": "Data Engineer"},
        profile={"name": "Jane Doe"},
        config={},
        fit_classification="strong",
    )
    structured_cv["sections"]["summary"] = {"text": "Grounded summary"}
    structured_cv["sections"]["experience"] = [
        {
            "role": "Data Engineer",
            "company": "Acme",
            "start": "2020-01",
            "end": "2024-01",
            "location": None,
            "bullets": ["Built ETL"],
        }
    ]
    structured_cv["sections"]["projects"] = [
        {
            "name": "FitCV",
            "context": "Pipeline project",
            "bullets": ["Shipped release"],
        }
    ]
    rendered = render_cv_markdown(
        structured_cv,
        {
            "cv": {"preset": "europass"},
            "_template_path": str(template_path),
        },
    )
    assert "* Built ETL" not in rendered
    assert "- Built ETL" in rendered
    assert "\r" not in rendered


def test_generate_cv_uses_openai_compatible_routed_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "fitcv.runtime_routing.resolve_model_routing_part",
        lambda *args, **kwargs: {
            "provider": "openai_compatible",
            "model": "cx/gpt-5.2",
            "base_url": "http://localhost:20128/v1",
            "wire_api": "responses",
            "timeout_seconds": "300",
            "auth_mode": "required",
        },
    )
    template_path = tmp_path / "cv_template.md"
    template_path.write_text(
        "# {{ candidate.name }}\n"
        "**{{ headline }}**\n\n"
        "## Summary\n"
        "{{ summary }}\n",
        encoding="utf-8",
    )

    captured: dict[str, object] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "output_text": json.dumps(
                    {
                        "sections": {
                            "header": {"name": "Jane Doe", "title": "Senior Data Engineer"},
                            "summary": {"text": "Designs reliable data platforms."},
                        }
                    }
                )
            }

    class FakeHTTPClient:
        def __enter__(self) -> "FakeHTTPClient":
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def post(self, url: str, headers: dict[str, str], json: dict[str, object]) -> FakeResponse:
            captured["url"] = url
            captured["model"] = json.get("model")
            captured["input"] = json.get("input")
            return FakeResponse()

    fake_httpx = types.SimpleNamespace(Client=lambda timeout=None: FakeHTTPClient(), HTTPStatusError=Exception)
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)
    monkeypatch.setenv("FITCV_LLM_API_KEY", "test-key")

    profile = {
        "name": "Jane Doe",
        "candidate_profile_id": "candidate-1",
        "revision": 7,
    }
    result = generate_cv(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[{"name": "GA4 Project", "skills": ["SQL"]}],
        gap={"matched": ["SQL"], "missing": []},
        profile=profile,
        config={
            "gcp_project": "fitcv-491123",
            "location": "us-central1",
            "cv": {
                "generation": {
                    "model": "cx/gpt-5.4-mini",
                    "prompt_version": "v1",
                },
                "preset": "europass",
                "composition": {"summary": {"enabled": True}},
                "content_rules": {"evidence_grounded_only": True},
                "validation": {"max_pages": 2},
            },
            "_template_path": str(template_path),
        },
        fit_classification="strong",
    )

    assert result["structured_cv"]["schema_version"] == "cv_doc_v1"
    assert result["structured_cv"]["sections"]["header"]["name"] == "Jane Doe"
    assert "Designs reliable data platforms." in result["markdown"]
    assert captured["model"] == "cx/gpt-5.2"
    assert str(captured["url"]).endswith("/responses")
    provider_input = str(captured["input"])
    assert "Jane Doe" in provider_input
    assert "candidate_profile_id" not in provider_input
    assert "candidate-1" not in provider_input
    assert profile == {
        "name": "Jane Doe",
        "candidate_profile_id": "candidate-1",
        "revision": 7,
    }


def test_generate_cv_parses_chat_completions_json_with_trailing_sse_done(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "fitcv.runtime_routing.resolve_model_routing_part",
        lambda *args, **kwargs: {
            "provider": "openai_compatible",
            "model": "cx/gpt-5.2",
            "base_url": "http://localhost:20128/v1",
            "wire_api": "chat_completions",
            "timeout_seconds": "300",
            "auth_mode": "required",
        },
    )
    template_path = tmp_path / "cv_template.md"
    template_path.write_text("# {{ candidate.name }}\n## Summary\n{{ summary }}\n", encoding="utf-8")

    class FakeResponse:
        headers = {"content-type": "text/event-stream"}
        text = (
            '{"choices":[{"message":{"content":"{\\"sections\\":{\\"header\\":{\\"name\\":\\"Jane Doe\\",\\"title\\":\\"Data Engineer\\"},\\"summary\\":{\\"text\\":\\"Grounded summary.\\"}}}"}}]}'
            "data: [DONE]\n\n"
        )

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            raise json.JSONDecodeError("Extra data", self.text, 4321)

    class FakeHTTPClient:
        def __enter__(self) -> "FakeHTTPClient":
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def post(self, url: str, headers: dict[str, str], json: dict[str, object]) -> FakeResponse:
            return FakeResponse()

    fake_httpx = types.SimpleNamespace(Client=lambda timeout=None: FakeHTTPClient(), HTTPStatusError=Exception)
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)
    monkeypatch.setenv("FITCV_LLM_API_KEY", "test-key")

    ranking_cv_handoff = build_ranking_cv_handoff(
        {
            "raw_job_fingerprint": "job-1",
            "job_qualifiers": {"title": "Data Engineer"},
            "baseline_rank": 1,
            "baseline_fit": 0.9,
            "score_status": "valid",
            "source_provenance": {"stage": "ranking"},
            "ranking_order_version": "order-v1",
            "ranking_policy_version": "policy-v1",
        },
        candidate_profile_revision="profile-v1",
    )

    result = generate_cv(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[{"name": "GA4 Project", "skills": ["SQL"]}],
        gap={"matched": ["SQL"], "missing": []},
        profile={"name": "Jane Doe"},
        config={
            "gcp_project": "fitcv-491123",
            "location": "us-central1",
            "cv": {
                "generation": {"model": "cx/gpt-5.4-mini", "prompt_version": "v1"},
                "renderer": {"strategy": "mycvs_v1"},
                "preset": "europass",
                "composition": {"summary": {"enabled": True}},
                "content_rules": {"evidence_grounded_only": True},
                "validation": {"max_pages": 2},
            },
            "_template_path": str(template_path),
        },
        fit_classification="strong",
        ranking_cv_handoff=ranking_cv_handoff,
    )

    assert result["structured_cv"]["sections"]["header"]["name"] == "Jane Doe"
    assert result["structured_cv"]["ranking_cv_handoff"] == ranking_cv_handoff
    assert "handoff=" + ranking_cv_handoff["handoff_fingerprint"] in result["markdown"]
    assert "Grounded summary." in result["markdown"]


# ── preset-based config reads ──────────────────────────────────────────────────

def test_generate_cv_reads_model_from_nested_cv_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """generate_cv must read cv.generation.model, not flat cv_generation_model."""
    monkeypatch.setattr(
        "fitcv.runtime_routing.resolve_model_routing_part",
        lambda *args, **kwargs: {
            "provider": "openai_compatible",
            "model": "cx/gpt-5.2",
            "base_url": "http://localhost:20128/v1",
            "wire_api": "responses",
            "timeout_seconds": "300",
            "auth_mode": "required",
        },
    )

    template_path_str = "templates/cv_template.md"
    captured_model: list[str] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "output_text": json.dumps(
                    {
                        "sections": {
                            "header": {"name": "Jane Doe", "title": "Data Engineer"},
                            "summary": {"text": "Grounded summary."},
                        }
                    }
                )
            }

    class FakeHTTPClient:
        def __enter__(self) -> "FakeHTTPClient":
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def post(self, url: str, headers: dict[str, str], json: dict[str, object]) -> FakeResponse:
            captured_model.append(str(json.get("model") or ""))
            return FakeResponse()

    fake_httpx = types.SimpleNamespace(Client=lambda timeout=None: FakeHTTPClient(), HTTPStatusError=Exception)
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)
    monkeypatch.setenv("FITCV_LLM_API_KEY", "test-key")

    nested_config = {
        "gcp_project": "fitcv-491123",
        "location": "us-central1",
        "cv": {
            "generation": {
                "model": "cx/gpt-5.5",
                "prompt_version": "v2",
            },
            "preset": "europass",
            "composition": {
                "summary": {"enabled": True},
                "experience": {"enabled": True},
                "skills": {"enabled": True},
            },
            "content_rules": {
                "evidence_grounded_only": True,
                "align_jd_terminology": True,
            },
            "validation": {"max_pages": 2},
        },
        # Compatibility: flat key should NOT be used by generate_cv directly
        "cv_generation_model": "WRONG_MODEL",
    }

    template_path = tmp_path / "cv_template.md"
    template_path.write_text("# Template", encoding="utf-8")
    nested_config["_template_path"] = str(template_path)

    generate_cv(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[{"name": "Project", "skills": ["SQL"]}],
        gap={"matched": ["SQL"], "missing": []},
        profile={"name": "Jane Doe"},
        config=nested_config,
        fit_classification="strong",
    )

    assert captured_model == ["cx/gpt-5.2"]


def test_get_template_path_for_preset() -> None:
    """cv_generator can resolve template path from preset via cv_presets registry."""
    from fitcv.cv_presets import get_template_path

    preset_path = get_template_path("europass")
    # Both paths should resolve to the same template
    resolved = preset_path
    assert resolved == "templates/cv_template.md"


# ── disabled-section constraints via config ───────────────────────────────────


def test_build_generation_prompt_excludes_disabled_sections() -> None:
    """When config has a section with enabled:false, prompt must contain a 'Do NOT include' constraint."""
    config = {
        "cv": {
            "composition": {
                "education": {"enabled": False},
                "publications": {"enabled": False},
                "experience": {"enabled": True},
                "summary": {"enabled": True},
            }
        }
    }
    prompt = build_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[],
        gap={"matched": [], "missing": []},
        template="",
        config=config,
    )
    assert "Do NOT include a 'Education' section" in prompt
    assert "Do NOT include a 'Publications' section" in prompt
    # Enabled sections must NOT have a negative constraint
    assert "Do NOT include a 'Experience' section" not in prompt
    assert "Do NOT include a 'Summary' section" not in prompt


def test_build_generation_prompt_omits_constraint_for_enabled_sections() -> None:
    """When all sections are enabled, no 'Do NOT include' constraint should appear."""
    config = {
        "cv": {
            "composition": {
                "education": {"enabled": True},
                "experience": {"enabled": True},
                "skills": {"enabled": True},
                "summary": {"enabled": True},
            }
        }
    }
    prompt = build_generation_prompt(
        jd={"title": "DE", "required_skills": []},
        evidence=[],
        gap={"matched": [], "missing": []},
        template="",
        config=config,
    )
    assert "Do NOT include" not in prompt


def test_build_generation_prompt_requires_enabled_sections_and_filters_template() -> None:
    """Prompt should explicitly require enabled sections and show only enabled template sections."""
    config = {
        "cv": {
            "composition": {
                "summary": {"enabled": True},
                "education": {"enabled": False},
                "experience": {"enabled": True},
                "skills": {"enabled": False},
                "certifications": {"enabled": True},
                "projects": {"enabled": True},
                "publications": {"enabled": False},
                "languages": {"enabled": True},
            }
        }
    }
    template = """# {{ candidate.name }}

## Summary
{{ summary }}

## Experience
...

## Education
...

## Skills
...

## Certifications
...

## Projects
...

## Publications
...

## Languages
...
"""
    prompt = build_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[],
        gap={"matched": [], "missing": []},
        template=template,
        config=config,
    )
    assert "The generated CV MUST include these sections in this order: Summary, Experience, Projects, Languages" in prompt
    assert "Use markdown headings exactly: '# {Candidate Name}', optional one-line subtitle, then each required section as '## Section'." in prompt
    assert "Use '- ' as the only bullet marker and keep exactly one blank line between top-level sections." in prompt
    assert "## Summary" in prompt
    assert "## Experience" in prompt
    assert "## Projects" in prompt
    assert "## Languages" in prompt
    assert "## Education" not in prompt
    assert "## Skills" not in prompt
    assert "## Publications" not in prompt


def test_build_generation_prompt_includes_certification_and_language_evidence() -> None:
    config = {
        "cv": {
            "composition": {
                "certifications": {"enabled": True},
                "languages": {"enabled": True},
            }
        }
    }
    profile = {
        "certifications": [
            {"name": "Google Professional Data Engineer", "issuer": "Google Cloud", "year": 2023},
        ],
        "languages": [
            {"name": "English", "read": "C2", "write": "C2", "speak": "C2"},
        ],
    }
    prompt = build_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[],
        gap={"matched": [], "missing": []},
        template="## Certifications\n...\n## Languages\n...",
        profile=profile,
        config=config,
    )
    assert "Use these candidate certifications when filling the Certifications section" not in prompt
    assert "Google Professional Data Engineer" not in prompt
    assert "Use these candidate languages when filling the Languages section" in prompt
    assert "English (read: C2, write: C2, speak: C2)" in prompt


def test_build_generation_prompt_includes_education_evidence() -> None:
    config = {
        "cv": {
            "composition": {
                "education": {"enabled": True},
            }
        }
    }
    profile = {
        "education": [
            {
                "degree": "M.Sc. Data Engineering",
                "field": "Data Engineering",
                "institution": "Technical University Berlin",
                "start": "2017-10",
                "end": "2019-09",
            },
        ],
    }
    prompt = build_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[],
        gap={"matched": [], "missing": []},
        template="## Education\n...",
        profile=profile,
        config=config,
    )
    assert "Use these candidate education entries when filling the Education section" in prompt
    assert "M.Sc. Data Engineering — Technical University Berlin (Data Engineering) [2017-10–2019-09]" in prompt

def test_render_cv_markdown_education_dates_do_not_render_none_tokens(tmp_path: Path) -> None:
    template_path = tmp_path / "cv_template.md"
    template_path.write_text(
        "# {{ candidate.name }}\n"
        "**{{ headline }}**\n\n"
        "## Summary\n"
        "{{ summary }}\n\n"
        "## Education\n"
        "{% for edu in selected_education %}\n"
        "### {{ edu.degree }} — {{ edu.institution }}{% if edu.start or edu.end %} ({% if edu.start %}{{ edu.start }}{% endif %}{% if edu.start and edu.end %}–{% endif %}{% if edu.end %}{{ edu.end }}{% endif %}){% endif %}\n"
        "{% endfor %}\n",
        encoding="utf-8",
    )
    structured_cv = build_empty_structured_cv(
        jd={"job_url": "https://example.com/jobs/1", "title": "Data Analyst"},
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )
    structured_cv["sections"]["education"] = [
        {"degree": "MSc Data Science", "institution": "TU Berlin", "field": None, "start": None, "end": None}
    ]
    rendered = render_cv_markdown(
        structured_cv,
        {"cv": {"preset": "europass"}, "_template_path": str(template_path)},
    )
    assert "None–None" not in rendered
    assert "(None" not in rendered

def test_build_generation_prompt_includes_analysis_aware_evidence_guidance() -> None:
    config = {
        "cv": {
            "composition": {
                "summary": {"enabled": True},
                "experience": {"enabled": True},
                "projects": {"enabled": True},
            }
        }
    }
    prompt = build_generation_prompt(
        jd={"title": "Data Analyst", "required_skills": ["SQL", "Python"]},
        evidence=[
            {
                "evidence_type": "experience_entry",
                "role": "Data Analyst",
                "company": "Bank Corp",
                "skills": ["SQL", "Python"],
                "bullets": ["Built KPI dashboards for retail banking stakeholders"],
                "matched_channels": ["required_skill_support", "responsibility_alignment"],
                "selection_reasons": ["required_skill_support", "responsibility_alignment"],
            },
            {
                "evidence_type": "project_entry",
                "name": "Retail Banking KPI Dashboard",
                "tech_stack": ["SQL", "Looker"],
                "highlights": ["Created stakeholder dashboards for monthly KPI reviews"],
                "matched_channels": ["domain_alignment", "role_alignment"],
                "selection_reasons": ["domain_alignment", "role_alignment"],
            },
        ],
        gap={"matched": ["SQL"], "missing": ["dbt"]},
        template="## Summary\n...\n## Experience\n...\n## Projects\n...",
        config=config,
    )
    assert "## Evidence Usage Guidance" in prompt
    assert "Use evidence tagged `required_skill_support` to justify concrete technical and skills claims." in prompt
    assert "Use evidence tagged `responsibility_alignment` to craft experience bullets around similar work and outcomes." in prompt
    assert "Matched channels: required_skill_support, responsibility_alignment" in prompt
    assert "Selection reasons: domain_alignment, role_alignment" in prompt


def test_build_structured_generation_prompt_uses_dedicated_structured_template() -> None:
    prompt = build_structured_generation_prompt(
        jd={"title": "Data Analyst", "required_skills": ["SQL", "Python"]},
        evidence=[],
        gap={"matched": ["SQL"], "missing": ["dbt"]},
        template="## Summary\n...",
        config={
            "prompts": {
                "cv_generation": {
                    "structured_write": {"prompt_id": "cv_generation.structured_write.v1"},
                }
            }
        },
    )

    assert "Generate a tailored CV as a structured JSON document." in prompt
    assert "## Markdown Output Standard" not in prompt
    assert "Rendering Reference Template" not in prompt
    assert "Page fit and Markdown layout are handled by the host serializer and renderer." in prompt
    assert "## Structured JSON Schema" in prompt
    assert "Write only valid JSON matching the schema below." in prompt
    assert "Write only the completed CV markdown." not in prompt

def test_build_generation_prompt_consumes_extended_analysis_hints() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Data Analyst", "required_skills": ["SQL", "Python"]},
        evidence=[{"evidence_type": "experience_entry", "role": "Analyst", "company": "Acme", "skills": ["SQL"]}],
        gap={
            "matched": ["SQL"],
            "missing": ["Python"],
            "do_not_claim": ["Python", "Data Vault"],
            "requirement_coverage": [
                {"requirement": "SQL", "support_strength": "supported"},
                {"requirement": "Python", "support_strength": "unsupported"},
            ],
            "section_confidence_hints": {"experience": "high", "projects": "medium"},
        },
        template="## Summary\n...\n## Experience\n...",
    )
    assert "Do NOT claim the following unsupported items: Python, Data Vault" in prompt
    assert "Prioritize these strongly supported requirements: SQL" in prompt
    assert "Treat these requirements as unsupported unless explicit evidence is present: Python" in prompt
    assert "Section confidence hints: experience=high, projects=medium" in prompt


def test_build_generation_prompt_keeps_pool_only_support_non_authoritative() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Data Analyst", "required_skills": ["SQL", "Python"]},
        evidence=[],
        gap={
            "requirement_coverage": [
                {"requirement": "SQL", "selected_support": "verified"},
                {"requirement": "Python", "selected_support": "not_selected"},
                {"requirement": "R", "selected_support": "relevant_unverified"},
            ]
        },
        template="## Summary\n...",
    )

    assert "Prioritize these strongly supported requirements: SQL" in prompt
    assert "Treat these requirements as non-authoritative for generation: Python, R" in prompt


def test_europass_template_includes_publications_section() -> None:
    template = Path("templates/cv_template.md").read_text(encoding="utf-8")
    assert "## Publications" in template


def test_europass_template_heading_order_matches_preset() -> None:
    from fitcv.cv_presets import get_section_order

    template = Path("templates/cv_template.md").read_text(encoding="utf-8")
    heading_order = [
        line.removeprefix("## ").strip().lower()
        for line in template.splitlines()
        if line.startswith("## ")
    ]

    assert heading_order == get_section_order("europass")


def test_build_structured_generation_prompt_uses_full_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv.prompts.loader import load_prompt_template
    from fitcv.prompts.registry import get_prompt_definition

    default_text = load_prompt_template(
        get_prompt_definition("cv_generation.structured_write.v1").template_path
    )
    replacement = default_text.replace(
        "You are a professional CV writer.",
        "Keep bullets concise.\n\nYou are a professional CV writer.",
        1,
    )
    monkeypatch.setattr("fitcv.cv_generator.get_prompt_replacement", lambda *args: replacement)
    prompt = build_structured_generation_prompt(
        jd={"title": "Data Analyst", "required_skills": ["SQL"]},
        evidence=[],
        gap={"matched": ["SQL"], "missing": []},
        template="## Summary",
        config={
            "prompts": {
                "cv_generation": {
                    "structured_write": {"prompt_id": "cv_generation.structured_write.v1"}
                }
            }
        },
    )

    assert prompt.count("Keep bullets concise.") == 1
    assert prompt.index("Keep bullets concise.") < prompt.index("## Structured JSON Schema")


def test_build_structured_generation_prompt_states_deterministic_one_page_contract() -> None:
    prompt = build_structured_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[{"evidence_id": "ev-1", "text": "Built SQL pipelines", "source_section": "experiences"}],
        gap={"matched": ["SQL"]},
        template="# Candidate\n## Summary\n...",
        profile={"name": "Test Candidate"},
        config={"cv": {"composition": {}}},
        content_plan={
            "space_budget": {
                "max_summary_lines": 3,
                "section_claim_limits": {"experience": 6, "projects": 4},
                "enabled_sections": ["Summary", "Experience"],
            }
        },
    )

    assert "Target exactly one rendered page" not in prompt
    assert "page fit is verified by the host renderer" in prompt
    assert "Do not add unsupported filler" in prompt
    assert "Omit optional sections deterministically when space is constrained" in prompt


def test_render_proof_binds_exact_content_and_render_inputs() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"}, profile={"name": "Test Candidate"}, config={"cv": {"preset": "europass"}}, fit_classification="strong"
    )
    proof = build_render_proof_identity(document, {"cv": {"preset": "europass"}})

    assert proof["final_artifact_contract_version"] == "fitcv.final_artifact.v1"
    assert render_proof_matches(document, {"cv": {"preset": "europass"}}, {**proof, "page_count": 1, "page_fit_status": "pass"})
    document["sections"]["summary"] = {"text": "Changed content"}
    assert not render_proof_matches(document, {"cv": {"preset": "europass"}}, {**proof, "page_count": 1, "page_fit_status": "pass"})


def test_render_proof_matches_native_acceptance_with_full_render_config() -> None:
    config = {
        "cv": {
            "preset": "europass",
            "composition": {"summary": {"enabled": True}},
            "style": {"font_size": "10pt"},
        },
        "required_cv_sections": ["Summary"],
    }
    document = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Test Candidate"},
        config=config,
        fit_classification="strong",
    )

    acceptance = render_cv_native_acceptance(document, config)

    assert render_proof_matches(document, config, acceptance)


def test_mycvs_v1_serializer_is_deterministic_and_validates_checksum() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={
            "name": "Test Candidate",
            "contact": {
                "email": "candidate@example.test",
                "phone": "+49 123",
                "linkedin": "https://www.linkedin.com/in/candidate",
                "github": "https://github.com/candidate",
                "location": "Germany",
            },
        },
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )
    document.update(
        {
            "job_id": "job-1",
            "profile_revision": "profile-2",
            "score_status": "valid",
            "confirmed_gaps": ["dbt"],
            "unknowns": ["salary range"],
            "handoff": {"handoff_fingerprint": "handoff-1"},
            "sources": [{"source_id": "ev-1", "url": "https://example.com/evidence/1"}],
        }
    )
    document["sections"]["summary"] = {"text": "Grounded summary."}
    document["sections"]["experience"] = [
        {
            "role": "Data Analyst",
            "company": "Acme",
            "start": "2022",
            "end": "2025",
            "bullets": ["Built reporting."],
            "evidence_ids": ["ev-1"],
            "functional_clarifier": "Reporting Analytics",
            "supporting_evidence_ids": ["ev-1"],
        }
    ]
    document["sections"]["projects"] = [
        {"name": "Project", "context": "Power BI · LLM Infrastructure", "url": "https://github.com/candidate/project", "bullets": ["Built it."]}
    ]
    document["sections"]["certifications"] = [
        {"name": "Certificate", "issuer": "Issuer", "year": "2026", "url": "https://example.test/certificate"}
    ]
    rendered = serialize_mycvs_v1(document)
    assert rendered == serialize_mycvs_v1(document)
    assert "\r" not in rendered
    assert rendered.endswith("\n")
    assert 'data-icon="tabler:mail"' in rendered
    assert 'data-icon="tabler:brand-github"' in rendered
    assert '[Project](https://github.com/candidate/project)' in rendered
    assert "[GitHub icon:" not in rendered
    assert 'data-icon="ic:outline-location-on"' in rendered
    assert rendered.index("# Test Candidate") < rendered.index("## Summary") < rendered.index("## Experience")
    assert rendered.index("## Experience") < rendered.index("## Projects") < rendered.index("## Certificates")
    assert "**Data Analyst — Reporting Analytics**" in rendered
    assert "Power BI · LLM Infrastructure" in rendered
    assert "  : **Acme**" in rendered
    assert "**Data Analyst - Acme**" not in rendered
    assert "## Education" not in rendered
    assert "## Skills" not in rendered
    assert "mycvs_v1_audit:" in rendered
    assert "content_sha256=" in rendered
    assert validate_mycvs_v1_markdown(rendered)["handoff"] == "handoff-1"


def test_mycvs_v1_missing_summary_has_a_safe_cause_code() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Test Candidate"},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    document["handoff_fingerprint"] = "handoff-1"
    document["sections"]["summary"] = {"text": ""}

    with pytest.raises(ValueError) as raised:
        serialize_mycvs_v1(document)

    assert getattr(raised.value, "diagnostic_code", None) == "missing_summary"


@pytest.mark.parametrize("composition_backed", [False, True])
def test_mycvs_v1_serializers_unwrap_existing_links_before_rendering(composition_backed: bool) -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Test Candidate"},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    document.update(
        {
            "job_id": "job-links",
            "profile_revision": "profile-links",
            "score_status": "valid",
            "handoff": {"handoff_fingerprint": "handoff-links"},
        }
    )
    document["sections"]["header"] = {
        "name": "Test Candidate",
        "contact": {
            "email": "[[alex@example.test](mailto:alex@example.test)]",
            "phone": "+49 123",
            "linkedin": None,
            "github": None,
            "location": None,
        },
    }
    document["sections"]["summary"] = {"text": "Grounded summary."}
    document["sections"]["projects"] = [
        {
            "name": "[[Evidence Workflow](https://old.example.test/project)]",
            "url": "https://github.com/example/workflow",
            "overview": "Built a traceable workflow.",
        }
    ]
    document["sections"]["certifications"] = [
        {
            "name": "[[Data Analytics Certificate](https://old.example.test/certificate)]",
            "issuer": "Example Institute",
            "year": "2025",
            "url": "https://example.test/certificate",
        }
    ]
    if composition_backed:
        document["composition_plan"] = {"schema_version": "cv_content_plan_v1", "section_policy": {}}

    rendered = serialize_mycvs_v1(document)

    assert "[alex@example.test](<mailto:alex@example.test>)" in rendered
    assert "[+49 123](<tel:+49123>)" in rendered
    assert "[Evidence Workflow](https://github.com/example/workflow)" in rendered
    expected_certificate_link = (
        "[Data Analytics Certificate](https://example.test/certificate)"
        if composition_backed
        else "[Data Analytics Certificate](<https://example.test/certificate>)"
    )
    assert expected_certificate_link in rendered
    assert rendered.count("mailto:alex@example.test") == 1
    assert rendered.count("tel:+49123") == 1
    assert rendered.count("https://github.com/example/workflow") == 1
    assert rendered.count("https://example.test/certificate") == 1
    assert "old.example.test" not in rendered
    assert validate_mycvs_v1_markdown(rendered)["valid"] is True


def test_mycvs_v1_serializer_matches_sanitized_golden_structure() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Operations Analyst"},
        profile={"name": "Alex Example"},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    document.update(
        {
            "job_id": "job-fixture",
            "profile_revision": "profile-fixture",
            "score_status": "valid",
            "handoff": {"handoff_fingerprint": "handoff-fixture"},
            "sources": [
                {"source_id": "ev-exp", "url": "https://example.test/exp"},
                {"source_id": "ev-project", "url": "https://example.test/project"},
            ],
        }
    )
    document["sections"].update(
        {
            "header": {
                "name": "Alex Example",
                "contact": {
                    "email": "alex@example.test",
                    "phone": "+49 123",
                    "linkedin": "linkedin.com/in/alex-example",
                    "github": "https://github.com/example/alex",
                    "location": "Germany",
                },
            },
            "summary": {
                "text": "Operations analyst improving decisions with grounded data and workflow design."
            },
            "education": [
                {
                    "degree": "M.Sc. Operations Research",
                    "institution": "Example University",
                    "start": "2024",
                    "end": "Present",
                    "details": "Decision support and analytics",
                }
            ],
            "experience": [
                {
                    "role": "Operations Analyst",
                    "company": "Example Co",
                    "location": "Berlin, Germany",
                    "start": "2022",
                    "end": "2025",
                    "overview": "Improved reporting workflows.",
                    "bullets": ["Built reliable dashboards."],
                    "evidence_ids": ["ev-exp"],
                }
            ],
            "projects": [
                {
                    "name": "Evidence Workflow",
                    "url": "https://github.com/example/workflow",
                    "context": "Python / Analytics",
                    "start": "2025",
                    "end": "Present",
                    "overview": "Built a traceable workflow.",
                    "bullets": ["Connected evidence to decisions."],
                    "evidence_ids": ["ev-project"],
                }
            ],
            "certifications": [
                {
                    "name": "Data Analytics Certificate",
                    "issuer": "Example Institute",
                    "year": "2025",
                    "url": "https://example.test/cert",
                }
            ],
            "skills": {"groups": [{"label": "Tools", "items": ["Python", "SQL"]}]},
        }
    )

    document["composition_plan"] = {"schema_version": "cv_content_plan_v1", "section_budget": {}, "audit_metadata": {}}
    rendered = serialize_mycvs_v1(document)
    fixture = Path("tests/fixtures/mycvs_v1_golden.md").read_text(encoding="utf-8")
    stable_lines = [line for line in fixture.splitlines() if not line.startswith("<!-- mycvs_v1")]
    assert all(line in rendered.splitlines() for line in stable_lines if line)
    assert validate_mycvs_v1_markdown(rendered)["valid"] is True


def test_mycvs_v1_composition_separates_bullet_lists_for_renderer_compatibility() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Test Candidate"},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    document.update(
        {
            "job_id": "job-1",
            "profile_revision": "profile-1",
            "score_status": "valid",
            "handoff": {"handoff_fingerprint": "handoff-1"},
            "composition_plan": {"schema_version": "cv_content_plan_v1", "section_policy": {}},
        }
    )
    document["sections"]["summary"] = {"text": "Grounded summary."}
    document["sections"]["experience"] = [
        {"role": "Analyst", "company": "Acme", "overview": "Owned reporting.", "bullets": ["Built reports."]},
        {"role": "Senior Analyst", "company": "Beta", "overview": "Led analysis.", "bullets": ["Improved accuracy."]},
    ]
    document["sections"]["projects"] = [
        {"name": "Analytics Platform", "overview": "Built a platform.", "bullets": ["Reduced manual work."]}
    ]

    rendered = serialize_mycvs_v1(document)

    assert "Owned reporting.\n\n- Built reports." in rendered
    assert "- Built reports.\n\n**Senior Analyst**" in rendered
    assert "  : **Beta**" in rendered
    assert "Built a platform.\n\n- Reduced manual work." in rendered
    assert validate_mycvs_v1_markdown(rendered)["valid"] is True


def test_mycvs_v1_validator_rejects_bullets_without_paragraph_spacing() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Test Candidate"},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    document.update(
        {
            "job_id": "job-1",
            "profile_revision": "profile-1",
            "score_status": "valid",
            "handoff": {"handoff_fingerprint": "handoff-1"},
            "composition_plan": {"schema_version": "cv_content_plan_v1", "section_policy": {}},
        }
    )
    document["sections"]["summary"] = {"text": "Grounded summary."}
    document["sections"]["experience"] = [{"role": "Analyst", "company": "Acme", "bullets": ["Built reports."]}]
    rendered = serialize_mycvs_v1(document).replace("\n\n- Built reports.", "\n- Built reports.", 1)

    with pytest.raises(ValueError, match="bullet list"):
        validate_mycvs_v1_markdown(rendered)


def test_mycvs_v1_marks_review_required_artifacts_without_breaking_contract() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Test Candidate"},
        config={"cv": {"preset": "europass"}},
        fit_classification="stretch",
    )
    document.update(
        {
            "job_id": "job-1",
            "profile_revision": "profile-2",
            "score_status": "review_required",
            "handoff": {"handoff_fingerprint": "handoff-1"},
            "sources": [{"source_id": "ev-1", "url": "https://example.com/evidence/1"}],
            "artifact_review": {
                "required": True,
                "reason": "Missing evidence requires human follow-up.",
                "reason_code": "post_validation_failed",
            },
        }
    )
    document["sections"]["summary"] = {"text": "Grounded summary."}
    document["sections"]["experience"] = [
        {
            "role": "Data Analyst",
            "company": "Acme",
            "bullets": ["Built reporting."],
            "evidence_ids": ["ev-1"],
        }
    ]

    rendered = serialize_mycvs_v1(document)

    assert "> **REVIEW REQUIRED - NOT APPROVED FOR SUBMISSION**" in rendered
    assert "> Missing evidence requires human follow-up." in rendered
    assert validate_mycvs_v1_markdown(rendered)["content_sha256"]


def test_europass_marks_review_required_artifacts() -> None:
    config = {"cv": {"preset": "europass", "composition": {}}}
    document = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Test Candidate"},
        config=config,
        fit_classification="stretch",
    )
    document["artifact_review"] = {
        "required": True,
        "reason": "Missing evidence requires human follow-up.",
    }

    rendered = render_cv_markdown(document, config)

    assert "> **REVIEW REQUIRED - NOT APPROVED FOR SUBMISSION**" in rendered
    assert "> Missing evidence requires human follow-up." in rendered


def test_mycvs_v1_rejects_checksum_and_grounding_failures() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Test Candidate"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )
    document.update({"job_id": "job-1", "handoff_fingerprint": "handoff-1", "sources": ["ev-1"]})
    document["sections"]["summary"] = {"text": "Grounded summary."}
    document["sections"]["experience"] = [{"role": "Analyst", "company": "Acme", "bullets": ["Claim"]}]
    with pytest.raises(ValueError, match="lacks source evidence"):
        serialize_mycvs_v1(document)

    valid_document = deepcopy(document)
    valid_document["sections"]["experience"][0]["evidence_ids"] = ["ev-1"]
    rendered = serialize_mycvs_v1(valid_document)
    with pytest.raises(ValueError, match="checksum mismatch"):
        validate_mycvs_v1_markdown(rendered.replace("Claim", "Changed", 1))


def test_page_fit_trim_preserves_unique_project_and_required_language_evidence() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"}, profile={"name": "Test Candidate"}, config={"cv": {"preset": "europass"}}, fit_classification="strong"
    )
    document["sections"]["projects"] = [
        {"evidence_id": "project-keep", "name": "Unique Platform", "bullets": ["Built SQL platform"]},
        {"evidence_id": "project-drop", "name": "Duplicate Project", "bullets": ["Used SQL"]},
    ]
    document["sections"]["languages"] = [
        {"evidence_id": "lang-required", "name": "German", "level": "C1", "required": True},
        {"evidence_id": "lang-optional", "name": "French", "level": "A2"},
    ]
    plan = {
        "schema_version": "cv_content_plan_v1",
        "approved_claims": [
            {"claim_id": "project-keep", "supports_requirements": ["required_skill:sql"]},
            {"claim_id": "lang-required", "supports_requirements": ["required_language:german"]},
        ],
    }

    trimmed, changes = trim_structured_cv_for_page_fit(document, content_plan=plan)

    assert changes
    assert trimmed["sections"]["projects"]
    assert trimmed["sections"]["projects"][0]["evidence_id"] == "project-keep"
    assert trimmed["sections"]["languages"]
    assert trimmed["sections"]["languages"][0]["evidence_id"] == "lang-required"


def test_mycvs_v1_validator_ignores_placeholder_tokens_in_hidden_audit() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "mycvs"}},
        fit_classification="strong",
    )
    document.update({
        "job_id": "job-1",
        "profile_revision": "profile-1",
        "handoff_fingerprint": "handoff-1",
        "score_status": "review_required",
        "confirmed_gaps": ["Unknown data source"],
        "unknowns": ["N/A salary range"],
    })
    document["sections"]["summary"] = {
        "text": "Analyst delivering grounded reporting. Improves decisions with reliable data."
    }
    document["composition_plan"] = {
        "schema_version": "cv_content_plan_v1",
        "section_policy": {},
        "audit_metadata": {
            "job_id": "job-1",
            "profile_revision": "profile-1",
            "score_status": "review_required",
            "gaps": ["Unknown data source"],
            "unknowns": ["N/A salary range"],
            "sources": [],
        },
    }

    rendered = serialize_mycvs_v1(document)

    assert validate_mycvs_v1_markdown(rendered)["valid"] is True


def test_mycvs_v1_validator_rejects_duplicate_section_headings() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "mycvs"}},
        fit_classification="strong",
    )
    document.update({"job_id": "job-1", "handoff_fingerprint": "handoff-1"})
    document["sections"]["summary"] = {"text": "Analyst delivering grounded reporting. Improves decisions."}
    document["sections"]["skills"] = {"groups": [{"label": "Core", "items": ["SQL"]}]}
    document["composition_plan"] = {"schema_version": "cv_content_plan_v1", "section_policy": {}}
    rendered = serialize_mycvs_v1(document)

    with pytest.raises(ValueError, match="headings"):
        validate_mycvs_v1_markdown(rendered.replace("## Skills", "## Skills\n\n## Skills", 1))


def test_page_fit_trim_preserves_canonical_project_and_certification_records() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Test Candidate"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )
    document["sections"]["projects"] = [
        {"id": "project-canonical", "name": "Canonical Platform", "bullets": ["Built platform"]},
        {"id": "project-optional", "name": "Optional Platform", "bullets": ["Built demo"]},
    ]
    document["sections"]["certifications"] = [
        {"id": "cert-canonical", "name": "Cloud Certification", "issuer": "Institute", "year": "2024"},
        {"id": "cert-optional", "name": "Optional Certification", "issuer": "Institute", "year": "2023"},
    ]
    plan = {
        "schema_version": "cv_content_plan_v1",
        "approved_claims": [],
        "baseline_profile_records": {
            "projects": [{"id": "project-canonical", "name": "Canonical Platform"}],
            "certifications": [{"id": "cert-canonical", "name": "Cloud Certification"}],
        },
    }

    trimmed, changes = trim_structured_cv_for_page_fit(document, content_plan=plan)

    assert changes
    assert {item["id"] for item in trimmed["sections"]["projects"]} == {"project-canonical"}
    assert {item["id"] for item in trimmed["sections"]["certifications"]} == {"cert-canonical"}


def test_mycvs_v1_policy_diagnoses_legacy_certification_controls_without_suppressing_records() -> None:
    policy = resolve_mycvs_v1_policy({
        "cv": {
            "composition": {
                "certifications": {
                    "enabled": False,
                    "max_items": 1,
                    "display_mode": "combined_with_skills",
                }
            }
        }
    })

    assert policy["section_priority"] == {
        "header": 0,
        "summary": 1,
        "education": 2,
        "experience": 3,
        "projects": 4,
        "certifications": 5,
        "skills": 6,
        "languages": 7,
    }
    assert policy["section_budget"]["summary"] == {"min_sentences": 2, "max_sentences": 4}
    assert policy["section_budget"]["certifications"]["max_records"] == 1
    assert policy["section_budget"]["certifications"]["display_mode"] == "standalone"
    assert "mycvs_v1 forces standalone certificate display" in policy["legacy_setting_diagnostics"]
    assert policy["legacy_setting_diagnostics"] == [
        "mycvs_v1 ignores cv.composition.certifications.enabled; presence is source-driven",
        "mycvs_v1 forces standalone certificate display",
    ]
    assert policy["section_policy"]["certifications"]["presence"] == "source_driven"
    assert policy["section_policy"]["certifications"]["validation"] == "canonical_records_bounded_by_budget_and_display_mode"


def test_canonical_profile_sections_projects_nested_evidence_bounded_and_clean() -> None:
    many_evidence = [
        {"id": f"ev-{idx}", "kind": "work_achievement", "text": f"Delivered pipeline milestone {idx}."}
        for idx in range(12)
    ]
    profile = {
        "experiences": [
            {
                "id": "exp-1",
                "role": "Data Engineer",
                "company": "Acme",
                "overview": "Owned analytics engineering.",
                "bullets": ["Explicit top bullet."],
                "evidence": [
                    "malformed-entry",
                    {"id": "ev-ph", "kind": "work_achievement", "text": "Not provided"},
                    {"id": "ev-dup", "kind": "work_achievement", "text": "explicit top bullet."},
                    {"id": "ev-keep", "kind": "work_responsibility", "text": "Maintained ETL schedules."},
                    *many_evidence,
                ],
            }
        ],
        "projects": [
            {
                "id": "proj-1",
                "name": "FitCV",
                "url": "https://github.com/example/fitcv",
                "evidence": [
                    {"id": "ev-ctx", "kind": "project_highlight", "title": "Project context", "text": "FitCV"},
                    {"id": "ev-tech", "kind": "project_highlight", "title": "Technology stack", "text": "Python"},
                    {"id": "ev-ov", "kind": "overview", "text": "Evidence-grounded CV generator."},
                    {"id": "ev-hl", "kind": "project_highlight", "text": "Added deterministic one-page rendering."},
                    {"id": "ev-ph2", "kind": "project_highlight", "text": "N/A"},
                ],
            }
        ],
        "skills": [{"name": "Python"}],
    }

    sections = _canonical_profile_sections(profile, config={"cv": {"composition": {}}})

    exp = sections["experience"][0]
    assert exp["overview"] == "Owned analytics engineering."
    assert exp["bullets"][0] == "Explicit top bullet."
    assert "Maintained ETL schedules." in exp["bullets"]
    assert "Not provided" not in exp["bullets"]
    assert len(exp["bullets"]) == 8

    proj = sections["projects"][0]
    assert proj["overview"] == "Evidence-grounded CV generator."
    assert proj["bullets"] == ["Added deterministic one-page rendering."]
    assert proj["url"] == "https://github.com/example/fitcv"


def test_legacy_render_cv_markdown_includes_project_overview(tmp_path: Path) -> None:
    template_path = tmp_path / "cv_template.md"
    template_path.write_text(
        "# {{ candidate.name }}\n"
        "## Summary\n{{ summary }}\n"
        "## Projects\n{% for p in selected_projects %}### {{ p.name }}\n{{ p.description }}\n{% endfor %}",
        encoding="utf-8",
    )
    doc = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Jane Doe"},
        config={"cv": {"preset": "europass"}},
        fit_classification="strong",
    )
    doc["sections"]["summary"] = {"text": "Grounded summary."}
    doc["sections"]["projects"] = [
        {"name": "FitCV", "overview": "Tailored CV builder.", "bullets": ["Built matching."]}
    ]
    rendered = render_cv_markdown(doc, {"_template_path": str(template_path), "cv": {"composition": {}}})
    assert "Tailored CV builder." in rendered
    assert "- Built matching." in rendered


def test_composition_writer_prompt_receives_compact_selected_experience_and_projects() -> None:
    selected_exp = {
        "id": "exp-selected",
        "role": "Data Engineer",
        "company": "Acme",
        "start": "2022-01",
        "end": "Present",
        "source_refs": ["secret-source-ref"],
        "evidence": [{"id": "ev-1", "kind": "work_achievement", "text": "Built SQL warehouse."}],
    }
    dropped_exp = {
        "id": "exp-dropped",
        "role": "Retail Clerk",
        "company": "Excluded Co",
        "evidence": [{"id": "ev-drop", "kind": "work_achievement", "text": "Excluded fact."}],
    }
    selected_proj = {
        "id": "proj-selected",
        "name": "FitCV",
        "url": "https://github.com/example/fitcv",
        "evidence": [{"id": "ev-p1", "kind": "project_highlight", "text": "Implemented deterministic CV render."}],
    }
    plan = {
        "schema_version": "cv_content_plan_v1",
        "renderer_strategy": "mycvs_v1",
        "plan_fingerprint": "deadbeef" * 8,
        "section_policy": {},
        "baseline_profile_records": {"experiences": [selected_exp, dropped_exp]},
        "records_selected_for_render": {
            "experience": [selected_exp],
            "projects": [selected_proj],
            "education": [],
            "certifications": [],
            "skills": [{"name": "SQL"}],
            "languages": [],
            "publications": [],
        },
    }

    prompt = build_structured_generation_prompt(
        jd={"title": "Data Engineer", "required_skills": ["SQL"]},
        evidence=[],
        gap={"matched": ["SQL"]},
        template="# Candidate\n## Summary",
        profile={"name": "Jane Doe", "experiences": [selected_exp, dropped_exp], "projects": [selected_proj]},
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        content_plan=plan,
    )

    assert "exp-selected" in prompt
    assert "Built SQL warehouse." in prompt
    assert "proj-selected" in prompt
    assert "https://github.com/example/fitcv" in prompt
    assert "Implemented deterministic CV render." in prompt
    assert '"record_id": "..."' in prompt
    assert "exp-dropped" not in prompt
    assert "Excluded Co" not in prompt
    assert "secret-source-ref" not in prompt
    assert "baseline_profile_records" not in prompt
    assert "plan_fingerprint" not in prompt


def test_writer_prompt_includes_substantive_jd_and_recruiter_priorities_as_context() -> None:
    prompt = build_structured_generation_prompt(
        jd={
            "title": "Commercial Analyst",
            "required_skills": ["Excel"],
            "description_cleaned": "Own monthly reporting and improve commercial decision support.",
            "responsibilities": ["Coordinate monthly close reporting"],
            "recruiter_priorities": ["Strong hands-on analytics"],
        },
        evidence=[],
        gap={},
        template="# Candidate\n## Summary",
        profile={
            "name": "Jane Doe",
            "projects": [{"id": "project-1", "name": "Forecasting", "capability_tags": ["Commercial planning"]}],
            "certifications": [{"id": "cert-1", "name": "Analytics Certificate", "focus_topics": [f"Topic {i}" for i in range(1, 8)]}],
        },
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        content_plan={
            "schema_version": "cv_content_plan_v1",
            "renderer_strategy": "mycvs_v1",
            "section_policy": {},
            "records_selected_for_render": {
                "experience": [], "projects": [{"id": "project-1", "name": "Forecasting", "capability_tags": ["Commercial planning"]}],
                "certifications": [{"id": "cert-1", "name": "Analytics Certificate", "focus_topics": [f"Topic {i}" for i in range(1, 8)]}],
                "skills": [], "education": [], "languages": [], "publications": [],
            },
        },
    )

    assert "Own monthly reporting and improve commercial decision support." in prompt
    assert "Responsibilities: Coordinate monthly close reporting" in prompt
    assert "Recruiter priorities: Strong hands-on analytics" in prompt
    assert "Style and Structure Example (style only; not candidate evidence)" in prompt
    assert "Never copy placeholders or treat this example as a candidate fact." in prompt
    assert "Commercial Planning" in prompt
    assert '"Topic 7"' in prompt


def test_generated_experience_clarifier_requires_evidence_linked_to_same_role() -> None:
    canonical = [{"canonical_record_id": "exp-1", "role": "Analyst", "evidence_ids": ["ev-exp-1"], "evidence": [{"id": "ev-exp-1", "text": "Delivered pricing analysis."}], "bullets": ["Delivered pricing analysis."]}]
    for cited in ([], ["ev-other"]):
        merged = _merge_canonical_section_records(
            [{"record_id": "exp-1", "functional_clarifier": "Unsupported label", "supporting_evidence_ids": cited}],
            canonical,
        )
        assert merged[0].get("functional_clarifier") is None
    accepted = _merge_canonical_section_records(
        [{"record_id": "exp-1", "functional_clarifier": "Pricing Analysis", "supporting_evidence_ids": ["ev-exp-1"]}],
        canonical,
    )
    assert accepted[0]["role"] == "Analyst"
    assert accepted[0]["functional_clarifier"] == "Pricing Analysis"

def test_identity_safe_merge_precedence_quarantine_and_placeholder_fallback() -> None:
    canonical = [
        {
            "canonical_record_id": "exp-1",
            "role": "Data Analyst",
            "company": "Acme",
            "start": "2020-01",
            "end": "2021-12",
            "overview": "Grounded overview 1.",
            "bullets": ["Grounded bullet 1."],
        },
        {
            "canonical_record_id": "exp-2",
            "role": "Data Analyst",
            "company": "Acme",
            "start": "2022-01",
            "end": "2023-12",
            "overview": "Grounded overview 2.",
            "bullets": ["Grounded bullet 2."],
        },
        {
            "canonical_record_id": "exp-3",
            "role": "Analytics Engineer",
            "company": "Beta",
            "start": "2024-01",
            "end": "Present",
            "bullets": ["Grounded bullet 3."],
        },
    ]

    merged = _merge_canonical_section_records(
        [
            {"record_id": "exp-1", "overview": "Not provided", "bullets": ["None", "N/A"]},
            {"role": "Data Analyst", "company": "Acme", "bullets": ["Ambiguous must quarantine."]},
            {"role": "Analytics Engineer", "bullets": ["Role-only must quarantine."]},
            {"record_id": "exp-3", "company": "Wrong Corp", "bullets": ["Tailored bullet 3."]},
        ],
        canonical,
    )

    assert merged[0]["overview"] == "Grounded overview 1."
    assert merged[0]["bullets"] == ["Grounded bullet 1."]
    assert merged[1]["overview"] == "Grounded overview 2."
    assert merged[1]["bullets"] == ["Grounded bullet 2."]
    assert merged[2]["company"] == "Beta"
    assert merged[2]["bullets"] == ["Tailored bullet 3."]


def test_local_recovery_restores_nested_evidence_without_extra_llm_call(monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv.llm_runtime import LlmAdapterResponse, LlmRuntimeProvenance, LlmRuntimeResult

    calls = 0

    def fake_execute(request, *, parser, validator, **kwargs):
        nonlocal calls
        calls += 1
        raw_text = json.dumps({
            "sections": {
                "summary": {"text": "Data engineer experienced in SQL pipelines and reliable analytics."},
                "experience": [
                    {"record_id": "exp-1", "overview": None, "functional_clarifier": "Reliable SQL", "supporting_evidence_ids": ["ev-1"], "bullets": []},
                    {"record_id": "exp-sparse", "overview": None, "bullets": ["Not provided"]},
                ],
                "projects": [
                    {"record_id": "proj-1", "overview": "Not provided", "bullets": []},
                ],
            }
        })
        resp = LlmAdapterResponse(adapter="test", runtime_path="test", raw_text=raw_text)
        parsed = parser(resp)
        val = validator(parsed)
        assert val.valid is True
        prov = LlmRuntimeProvenance(
            routing_part="cv_generation_structured_write",
            runtime_path="test",
            adapter="test",
            provider="openai",
            model="test-model",
            wire_api="responses",
            attempt_count=1,
            response_id="resp-1",
            trace_id="trace-1",
            latency_ms=1,
        )
        return LlmRuntimeResult(
            status="succeeded",
            parsed_value=parsed,
            validation=val,
            failure=None,
            provenance=prov,
            adapter_response=resp,
        )

    monkeypatch.setattr("fitcv.cv_generator.execute_llm_task", fake_execute)
    monkeypatch.setattr(
        "fitcv.cv_generator.resolve_llm_routing",
        lambda *args, **kwargs: {"provider": "openai", "model": "test-model"},
    )
    exp_with_evidence = {
        "id": "exp-1",
        "role": "Data Engineer",
        "company": "Acme",
        "start": "2022-01",
        "end": "Present",
        "evidence": [{"id": "ev-1", "kind": "work_achievement", "text": "Built reliable SQL pipelines."}],
    }
    exp_sparse = {
        "id": "exp-sparse",
        "role": "Intern",
        "company": "Beta",
        "start": "2021-01",
        "end": "2021-06",
    }
    proj_with_evidence = {
        "id": "proj-1",
        "name": "FitCV",
        "url": "https://github.com/example/fitcv",
        "evidence": [{"id": "ev-p1", "kind": "project_highlight", "text": "Automated grounded CV rendering."}],
    }
    profile = {
        "name": "Jane Doe",
        "experiences": [exp_with_evidence, exp_sparse],
        "projects": [proj_with_evidence],
        "skills": [{"name": "SQL"}],
    }
    plan = {
        "schema_version": "cv_content_plan_v1",
        "renderer_strategy": "mycvs_v1",
        "section_policy": {},
        "records_selected_for_render": {
            "experience": [exp_with_evidence, exp_sparse],
            "projects": [proj_with_evidence],
            "education": [],
            "certifications": [],
            "skills": [{"name": "SQL"}],
            "languages": [],
            "publications": [],
        },
    }

    result = generate_cv(
        jd={"title": "Data Engineer", "job_url": "https://example.com/jobs/1"},
        evidence=[],
        gap={},
        profile=profile,
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
        ranking_cv_handoff={"handoff_fingerprint": "handoff-1"},
        content_plan=plan,
    )

    assert calls == 1
    assert result["structured_cv"]["sections"]["experience"][0]["bullets"] == ["Built reliable SQL pipelines."]
    assert result["structured_cv"]["sections"]["experience"][0]["functional_clarifier"] == "Reliable SQL"
    assert result["structured_cv"]["sections"]["experience"][1]["bullets"] == []
    assert result["structured_cv"]["sections"]["projects"][0]["bullets"] == ["Automated grounded CV rendering."]
    assert result["structured_cv"]["sections"]["projects"][0]["url"] == "https://github.com/example/fitcv"
    assert "Built reliable SQL pipelines." in result["markdown"]
    assert "Automated grounded CV rendering." in result["markdown"]



def test_prose_projection_and_merge_enforce_bullet_budget_and_preserve_project_overview() -> None:
    profile = {
        "name": "Test Candidate",
        "experiences": [
            {
                "id": "exp-1",
                "role": "Data Analyst",
                "company": "Acme",
                "_bullet_budget": 2,
                "_prioritized_evidence_ids": ["b-2"],
                "evidence_ids": ["ev-role"],
                    "evidence": [{"id": "ev-role", "text": "Automated SQL reporting pipelines."}],
                "bullets": [
                    {"id": "b-1", "text": "Maintained legacy spreadsheets."},
                    {"id": "b-2", "text": "Automated SQL reporting pipelines."},
                    {"id": "b-3", "text": "Supported ad-hoc requests."},
                ],
            }
        ],
        "projects": [
            {
                "id": "proj-1",
                "name": "FitCV",
                "duration": "2025-01 - 2025-04",
                "tech_stack": ["Python", "SQL"],
                "_bullet_budget": 1,
                "highlights": ["Built deterministic renderer.", "Added extra feature."],
                "business_value": "Reduced manual review.",
            }
        ],
        "education": [
            {
                "id": "edu-1",
                "degree": "Master of Science",
                "field": "Data Science",
                "institution": "TU Example",
                "start": "2024-10",
                "end": "Present",
                "gpa": "1.3",
                "courses": ["Machine Learning", "Databases"],
                "thesis": {"title": "Grounded Retrieval"},
            }
        ],
        "skills": [
            {"name": "sql", "category": "programming"},
            {"name": "microsoft power bi", "category": "business intelligence tools"},
        ],
        "certifications": [
            {"id": "cert-1", "name": "AWS Certified Cloud Practitioner", "issuer": "AWS", "year": "2025-02"}
        ],
        "languages": [
            {"id": "lang-1", "name": "English", "level": "Fluent"},
            {"id": "lang-2", "name": "German", "level": "B2"},
        ],
    }
    config = {
        "cv": {
            "preset": "mycvs",
            "renderer": {"strategy": "mycvs_v1"},
            "composition": {
                "education": {"include_grade": False, "thesis": {"mode": "off"}},
                "certifications": {"display_mode": "combined_with_skills"},
                "skills": {"display_mode": "grouped", "max_items": 20},
            },
        }
    }
    plan = {
        "schema_version": "cv_content_plan_v1",
        "section_policy": {},
        "section_budget": {
            "certifications": {"display_mode": "combined_with_skills"},
            "skills": {"display_mode": "grouped", "max_items": 20},
        },
        "records_selected_for_render": {
            "experience": profile["experiences"],
            "projects": profile["projects"],
            "education": profile["education"],
            "skills": profile["skills"],
            "certifications": profile["certifications"],
            "languages": profile["languages"],
        },
    }
    raw = {
        "sections": {
            "summary": {"text": "Data analyst delivering grounded analytics."},
            "experience": [
                {
                    "record_id": "exp-1",
                    "overview": "Synthesized overview that must be omitted.",
                    "functional_clarifier": "SQL Reporting",
                    "supporting_evidence_ids": ["ev-role"],
                    "bullets": ["Automated SQL reporting pipelines.", "Maintained legacy spreadsheets.", "Extra bullet."],
                }
            ],
            "projects": [
                {
                    "record_id": "proj-1",
                    "overview": "Built deterministic renderer.",
                    "bullets": ["Built deterministic renderer.", "Should be capped."],
                }
            ],
        }
    }
    normalized = _normalize_structured_cv(
        raw,
        jd={"title": "Data Analyst"},
        evidence=[],
        profile=profile,
        config=config,
        fit_classification="strong",
        ranking_cv_handoff={"handoff_fingerprint": "handoff-1"},
        content_plan=plan,
    )
    normalized.update({"job_id": "job-1", "profile_revision": "rev-1", "score_status": "valid"})

    exp = normalized["sections"]["experience"][0]
    assert exp.get("overview") is None
    assert exp["functional_clarifier"] == "SQL Reporting"
    assert exp["bullets"] == ["Automated SQL reporting pipelines.", "Maintained legacy spreadsheets."]
    assert "_bullet_budget" not in exp
    assert "overview_writable" not in exp

    proj = normalized["sections"]["projects"][0]
    assert proj.get("overview") == "Built deterministic renderer."
    assert proj["context"] == "SQL · Python"
    assert proj["start"] == "2025-01"
    assert proj["end"] == "2025-04"
    assert proj["bullets"] == ["Built deterministic renderer."]

    edu = normalized["sections"]["education"][0]
    assert "GPA:" not in (edu.get("details") or "")
    assert "Thesis:" not in (edu.get("details") or "")
    assert "Relevant subjects: Machine Learning, Databases" == edu.get("details")

    rendered = render_cv_markdown(normalized, config)
    assert "**M. Sc. Data Science**" in rendered
    assert "**Oct 2024 – Present**" in rendered
    assert "**Data Analyst — SQL Reporting**" in rendered
    assert "**Jan 2025 – Apr 2025**" in rendered
    assert "## Certificates" in rendered
    assert "**AWS Certified Cloud Practitioner**" in rendered
    assert "**Certifications:**" not in rendered
    assert "**Programming:** SQL" in rendered
    assert "**Tools & Frameworks:** Power BI" in rendered
    assert "**Languages:** English (Fluent), German (B2)" in rendered
    assert "## Languages" not in rendered
    assert validate_mycvs_v1_markdown(rendered, content_plan=plan)["valid"] is True
    invalid_payload = rendered.replace("**Programming:**", "**Core:**", 1).rsplit("<!-- mycvs_v1:", 1)
    payload = invalid_payload[0]
    footer = "<!-- mycvs_v1:" + invalid_payload[1]
    old_hash = cv_generator_module.re.search(r"content_sha256=([0-9a-f]{64})", footer).group(1)
    new_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    valid_checksum_invalid_content = payload + footer.replace(old_hash, new_hash, 1)
    with pytest.raises(ValueError, match="Skills labels must use the canonical categories"):
        validate_mycvs_v1_markdown(valid_checksum_invalid_content, content_plan=plan)


def test_structured_generation_prompt_omits_rigid_3_to_5_bullet_rule() -> None:
    prompt = build_structured_generation_prompt(
        jd={"title": "Data Analyst"},
        evidence=[],
        gap={},
        template="",
        profile={"name": "Test Candidate", "experiences": []},
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        content_plan={"schema_version": "cv_content_plan_v1", "approved_claims": [], "records_selected_for_render": {}},
    )
    assert "3-5 achievement bullets" not in prompt


def test_trim_structured_cv_trims_excess_bullets_without_dropping_canonical_records() -> None:
    plan = {
        "schema_version": "cv_content_plan_v1",
        "records_selected_for_render": {
            "experiences": [{"id": "exp-1", "role": "Analyst", "company": "Acme"}],
            "projects": [{"id": "proj-1", "name": "FitCV"}],
            "certifications": [],
        },
    }
    doc = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Test Candidate"},
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    doc["sections"]["experience"] = [
        {"canonical_record_id": "exp-1", "role": "Analyst", "company": "Acme", "bullets": ["B1", "B2", "B3"]}
    ]
    doc["sections"]["projects"] = [
        {"canonical_record_id": "proj-1", "name": "FitCV", "bullets": ["P1", "P2"]}
    ]
    trimmed, changes = trim_structured_cv_for_page_fit(doc, content_plan=plan)
    assert changes == []
    assert len(trimmed["sections"]["experience"][0]["bullets"]) == 3
    assert len(trimmed["sections"]["projects"][0]["bullets"]) == 2
    overflow = deepcopy(doc)
    overflow["sections"]["experience"][0]["bullets"] = [f"E{i}" for i in range(6)]
    overflow["sections"]["experience"][0]["_bullet_evidence"] = {
        f"E{i}": [f"ev-{i}"] for i in range(6)
    }
    overflow["sections"]["projects"][0]["bullets"] = [f"P{i}" for i in range(4)]
    overflow, first_change = trim_structured_cv_for_page_fit(overflow, content_plan=plan)
    assert first_change == ["trimmed_bullet_experience:exp-1"]
    assert len(overflow["sections"]["experience"][0]["bullets"]) == 5
    assert overflow["sections"]["experience"][0]["_bullet_evidence"] == {
        f"E{i}": [f"ev-{i}"] for i in range(5)
    }
    overflow, second_change = trim_structured_cv_for_page_fit(overflow, content_plan=plan)
    assert second_change == ["trimmed_bullet_projects:proj-1"]
    assert len(overflow["sections"]["projects"][0]["bullets"]) == 3


def test_page_fit_trim_reduces_at_cap_bullets_to_supported_floors() -> None:
    plan = {
        "schema_version": "cv_content_plan_v1",
        "records_selected_for_render": {
            "experiences": [{"id": "exp-1", "role": "Analyst", "company": "Acme"}],
            "projects": [{"id": "proj-1", "name": "FitCV"}],
            "certifications": [],
        },
    }
    doc = build_empty_structured_cv(
        jd={"title": "Analyst"},
        profile={"name": "Test Candidate"},
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    doc["sections"]["experience"] = [
        {"canonical_record_id": "exp-1", "role": "Analyst", "company": "Acme", "bullets": [f"E{i}" for i in range(5)]}
    ]
    doc["sections"]["projects"] = [
        {"canonical_record_id": "proj-1", "name": "FitCV", "bullets": [f"P{i}" for i in range(3)]}
    ]

    provenance = [
        {
            "canonical_item_key": cv_generator_module._canonical_render_item_key("experience", doc["sections"]["experience"][0]),
            "supported_requirement_ids": ["req-exp"],
        },
        {
            "canonical_item_key": cv_generator_module._canonical_render_item_key("projects", doc["sections"]["projects"][0]),
            "supported_requirement_ids": ["req-project"],
        },
    ]
    supported_before = render_item_requirement_support(doc, provenance)
    trimmed, changes = trim_structured_cv_for_page_fit(doc, content_plan=plan)

    assert render_item_requirement_support(trimmed, provenance) == supported_before
    assert changes == ["trimmed_bullet_experience:exp-1"]
    assert len(trimmed["sections"]["experience"][0]["bullets"]) == 4
    assert len(trimmed["sections"]["projects"][0]["bullets"]) == 3
    trimmed, _ = trim_structured_cv_for_page_fit(trimmed, content_plan=plan)
    trimmed, changes = trim_structured_cv_for_page_fit(trimmed, content_plan=plan)
    assert changes == ["trimmed_bullet_projects:proj-1"]
    assert render_item_requirement_support(trimmed, provenance) == supported_before
    assert len(trimmed["sections"]["experience"][0]["bullets"]) == 3
    assert len(trimmed["sections"]["projects"][0]["bullets"]) == 2
    unchanged, changes = trim_structured_cv_for_page_fit(trimmed, content_plan=plan)
    assert changes == []
    assert unchanged == trimmed


def _visible_markdown_only(markdown: str) -> str:
    return "\n".join(
        line for line in markdown.replace("\n", "\n").splitlines()
        if not line.startswith("<!-- mycvs_v1")
    ).strip()


def test_mycvs_required_output_contract_matches_expected_fixture() -> None:
    profile = {
        "name": "ALEX EXAMPLE",
        "location": "Germany",
        "contact": {
            "email": "alex@example.test",
            "phone": "+49 123 4567",
            "linkedin": "https://www.linkedin.com/in/alex-example/",
            "github": "https://github.com/alex-example",
        },
        "education": [
            {
                "id": "edu-msc",
                "degree": "Master of Science",
                "field": "Operations Research and Business Analytics",
                "institution": "Example University",
                "location": "Berlin, Germany",
                "start": "2024-10",
                "end": "Present",
                "relevant_subjects": ["Business Decision Making", "Data Mining", "Machine Learning"],
                "gpa": "1.8",
                "gpa_scale": "German scale; 1.0 = best",
            },
            {
                "id": "edu-bsc",
                "degree": "Bachelor's Degree",
                "field": "International Business",
                "institution": "Example College",
                "location": "Hanoi, Vietnam",
                "start": "2015-09",
                "end": "2019-09",
                "thesis": "Analyzed point-of-sale marketing impact using surveys and SPSS.",
                "relevant_subjects": ["International Marketing", "Strategic Management"],
            },
        ],
        "experiences": [
            {
                "id": "exp-1",
                "role": "R&D Staff",
                "company": "Example Trading Co",
                "location": "Vietnam",
                "start": "2021-09",
                "end": "2023-09",
                "evidence_ids": ["ev-role-pricing"],
                "evidence": [{"id": "ev-role-pricing", "kind": "work_achievement", "text": "Conducted pricing analysis using Gabor-Granger and Van Westendorp methods to support launch decisions."}],
                "bullets": [
                    "Conducted pricing analysis using Gabor-Granger and Van Westendorp methods to support launch decisions.",
                    "Evaluated 50+ product concepts across focus groups and in-depth interviews.",
                ],
            }
        ],
        "projects": [
            {
                "id": "proj-1",
                "name": "Evidence Workflow",
                "url": "https://github.com/alex-example/evidence-workflow",
                "context": "AI Tools · Data Validation · Reporting Automation",
                "start": "2026-10",
                "end": "Present",
                "overview": "Teams need traceable analytical workflows connecting source evidence to recommendations.",
                "bullets": [
                    "Built a Python workflow connecting source data, calculations, and review steps.",
                    "Implemented independent CSV validation to verify assumptions and consistency.",
                ],
            },
            {
                "id": "proj-2",
                "name": "Ecommerce Analytics",
                "url": "https://github.com/alex-example/ecommerce-analytics",
                "context": "Data Consolidation · SQL · Data Quality",
                "start": "2026-01",
                "end": "2026-04",
                "overview": "Teams need consistent commercial metrics from fragmented interaction data.",
                "bullets": [
                    "Transformed event streams into reusable sales and order models in BigQuery.",
                    "Automated pipeline execution and quality checks with GitHub Actions.",
                ],
            },
        ],
        "certifications": [
            {
                "id": "cert-1",
                "name": "Data Analyst in Power BI",
                "issuer": "DataCamp",
                "year": "2026-06",
                "url": "https://www.datacamp.com/completed/statement-of-accomplishment/track/example-1",
                "details": "Focus: Power BI, Power Query, DAX, KPI reporting",
            }
        ],
        "skills": [
            {"name": "Market Intelligence", "category": "Business / Domain Knowledge"},
            {"name": "Pricing Analysis", "category": "Business / Domain Knowledge"},
            {"name": "Data Quality", "category": "Business / Domain Knowledge"},
            {"name": "Python", "category": "Programming"},
            {"name": "SQL", "category": "Programming"},
            {"name": "Microsoft Excel", "category": "Tools & Frameworks"},
            {"name": "Power BI", "category": "Tools & Frameworks"},
            {"name": "BigQuery", "category": "Tools & Frameworks"},
            {"name": "SPSS", "category": "Tools & Frameworks"},
            {"name": "GitHub Actions", "category": "Tools & Frameworks"},
        ],
        "languages": [
            {"id": "lang-en", "name": "English", "proficiency": "Fluent"},
            {"id": "lang-de", "name": "German", "proficiency": "Intermediate"},
            {"id": "lang-vi", "name": "Vietnamese", "native": True},
        ],
    }
    config = {
        "cv": {
            "preset": "mycvs",
            "renderer": {"strategy": "mycvs_v1"},
            "composition": {
                "education": {"include_grade": True, "thesis": {"mode": "inline"}},
                "certifications": {"display_mode": "standalone"},
                "skills": {"display_mode": "grouped", "max_items": 12},
            },
        }
    }
    plan = {
        "schema_version": "cv_content_plan_v1",
        "section_policy": {},
        "section_budget": {
            "certifications": {"display_mode": "standalone"},
            "skills": {"display_mode": "grouped", "max_items": 12},
        },
        "records_selected_for_render": {
            "experience": profile["experiences"],
            "projects": profile["projects"],
            "education": profile["education"],
            "skills": profile["skills"],
            "certifications": profile["certifications"],
            "languages": profile["languages"],
        },
    }
    raw = {
        "sections": {
            "summary": {
                "text": "Operations research student and data analyst building reliable reporting, pricing analysis, and traceable analytical workflows."
            },
            "experience": [
                {
                    "record_id": "exp-1",
                    "functional_clarifier": "Pricing Analysis",
                    "supporting_evidence_ids": ["ev-role-pricing"],
                    "overview": "R&D Staff | Example Trading Co | Vietnam | 2021-09–2023-09",
                    "bullets": profile["experiences"][0]["bullets"],
                }
            ],
            "projects": [
                {
                    "record_id": "proj-1",
                    "bullets": profile["projects"][0]["bullets"],
                },
                {
                    "record_id": "proj-2",
                    "bullets": profile["projects"][1]["bullets"],
                },
            ],
        }
    }
    normalized = _normalize_structured_cv(
        raw,
        jd={"title": "Business Analyst"},
        evidence=[],
        profile=profile,
        config=config,
        fit_classification="strong",
        ranking_cv_handoff={"handoff_fingerprint": "handoff-fixture"},
        content_plan=plan,
    )
    normalized.update({"job_id": "job-fixture", "profile_revision": "rev-fixture", "score_status": "valid"})
    rendered = render_cv_markdown(normalized, config)
    expected = Path("tests/fixtures/mycvs_v1_expected.md").read_text(encoding="utf-8")
    assert _visible_markdown_only(rendered) == _visible_markdown_only(expected)
    assert "**R&D Staff — Pricing Analysis**" in rendered
    assert "## Summary\n\n" in rendered
    skill_rows = [line for line in rendered.splitlines() if line.startswith("**") and ":" in line and any(label in line for label in ("Business / Domain Knowledge", "Programming", "Tools", "Languages"))]
    assert skill_rows == ["**Business / Domain Knowledge:** Market Intelligence, Pricing Analysis, Data Quality", "**Programming:** Python, SQL", "**Tools & Frameworks:** Microsoft Excel, Power BI, BigQuery, SPSS, GitHub Actions", "**Languages:** English (Fluent), German (Intermediate), Vietnamese (Native)"]
    assert all(f"{left}\n\n{right}" in rendered for left, right in zip(skill_rows, skill_rows[1:]))
    focus_line = next(line for line in rendered.splitlines() if line.startswith("Focus:"))
    assert focus_line == "Focus: Power BI, Power Query, DAX, KPI Reporting"
    assert len(cv_generator_module._normalize_certificate_focus(focus_line)) == 4
    assert validate_mycvs_v1_markdown(rendered, content_plan=plan)["valid"] is True


def test_mycvs_skill_cap_four_groups_languages_and_linked_certs() -> None:
    profile = {
        "name": "Test Candidate",
        "experiences": [{"id": "exp-1", "role": "Analyst", "company": "Co", "bullets": ["Built KPI reports."]}],
        "projects": [{"id": "proj-1", "name": "Single Project", "url": "https://github.com/example/p1", "bullets": ["Ran SQL."]}],
        "certifications": [
            {"id": "c-1", "name": "Linked Cert", "issuer": "Org", "year": "2026-01", "url": "https://example.test/c1"},
            {"id": "c-2", "name": "Unlinked Cert", "issuer": "Org", "year": "2026-02"},
        ],
        "skills": [
            {"name": f"Domain Skill {i}", "category": "analytics"} for i in range(6)
        ] + [
            {"name": "Python", "category": "programming"},
            {"name": "SQL", "category": "programming languages"},
            {"name": "Power BI", "category": "business intelligence tools"},
            {"name": "BigQuery", "category": "cloud"},
            {"name": "Git", "category": "tools"},
            {"name": "Docker", "category": "devops"},
            {"name": "Extra Tool", "category": "tools"},
            {"name": "Extra Domain", "category": "market research"},
        ],
        "languages": [
            {"id": "l1", "name": "German", "native": True},
            {"id": "l2", "name": "French"},
        ],
    }
    config = {"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}, "composition": {}}}
    plan = {
        "schema_version": "cv_content_plan_v1",
        "section_policy": {},
        "section_budget": {},
        "records_selected_for_render": {
            "experience": profile["experiences"],
            "projects": profile["projects"],
            "skills": profile["skills"],
            "certifications": profile["certifications"],
            "languages": profile["languages"],
        },
    }
    normalized = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Grounded analyst."}}},
        jd={"title": "Analyst"},
        evidence=[],
        profile=profile,
        config=config,
        fit_classification="strong",
        ranking_cv_handoff={"handoff_fingerprint": "h1"},
        content_plan=plan,
    )
    normalized.update({"job_id": "j1", "profile_revision": "r1", "score_status": "valid"})
    rendered = render_cv_markdown(normalized, config)
    assert "Programming & Engineering" not in rendered
    assert "Analytics & BI" not in rendered
    assert "**Certifications:**" not in rendered
    assert "## Languages" not in rendered
    assert "**[Linked Cert](https://example.test/c1)**" in rendered
    assert "**Unlinked Cert**" in rendered
    assert "**Languages:** German (Native), French" in rendered
    groups = normalized["sections"]["skills"]["groups"]
    assert [g["label"] for g in groups] == [
        "Business / Domain Knowledge",
        "Programming",
        "Tools & Frameworks",
    ]
    assert "**Business / Domain Knowledge:**" in rendered
    assert "**Programming:**" in rendered
    assert "**Tools & Frameworks:**" in rendered
    assert "**Languages:**" in rendered
    non_lang_count = sum(len(g["items"]) for g in groups if g["label"] != "Languages")
    assert non_lang_count == 12


def test_mycvs_policy_clamps_contract_bounds_and_project_projection() -> None:
    policy = resolve_mycvs_v1_policy({"cv": {"composition": {
        "projects": {"max_records": 9, "zero_claim_backfill": False},
        "skills": {"max_items": 50},
        "experience": {"max_bullets_per_record": 1},
    }}})
    assert policy["section_budget"]["projects"]["max_records"] == 3
    assert policy["section_budget"]["projects"]["zero_claim_backfill"] is True
    assert policy["section_budget"]["skills"]["max_items"] == 20
    assert policy["section_budget"]["experience"]["max_bullets_per_record"] == 3
    assert len(policy["legacy_setting_diagnostics"]) >= 3

    sections = _canonical_profile_sections({
        "projects": [{"id": "p1", "name": "Project", "overview": "Description.", "tech_stack": ["Python", "SQL", "Docker", "Azure"], "bullets": ["One.", "Two."]}],
        "education": [{"courses": ["A", "B", "A", "C", "D", "E", "F"]}],
        "languages": [{"name": "English", "proficiency": "Fluent"}],
    }, config={"cv": {"composition": {}}})
    assert sections["projects"][0]["context"] == "Python · SQL · Docker"
    assert sections["education"][0]["relevant_subjects"] == ["A", "B", "C", "D", "E"]
    assert sections["languages"][0]["level"] == "Fluent"


def test_project_context_evidence_becomes_description_not_tag() -> None:
    sections = _canonical_profile_sections({"projects": [{
        "id": "p1", "name": "Analytics Platform", "context": "Reporting for regional sales teams",
        "evidence": [{"id": "ev1", "kind": "project_highlight", "title": "Project context",
                      "text": "Unified fragmented sales data for regional decision-making."}],
    }]}, config={"cv": {"composition": {}}})
    assert sections["projects"][0]["overview"] == "Unified fragmented sales data for regional decision-making."
    assert sections["projects"][0]["context"] is None


def test_project_tags_rank_from_approved_claims_and_selected_skills() -> None:
    profile = {"name": "Test Candidate", "skills": [{"name": "Python"}], "projects": [{
        "id": "p1", "name": "Analytics Platform",
        "technology_tags": ["Terraform", "Power BI", "Python"],
    }]}
    plan = {"schema_version": "cv_content_plan_v1", "section_policy": {},
            "approved_claims": [{"claim": "Power BI dashboards for leadership"}],
            "records_selected_for_render": {
                "projects": profile["projects"], "skills": [{"name": "Python"}],
            }}
    normalized = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Grounded analyst summary."}}},
        jd={"title": "Analyst"}, evidence=[], profile=profile,
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong", content_plan=plan,
    )
    assert normalized["sections"]["projects"][0]["context"] == "Power BI · Python · Terraform"


def test_experience_order_is_newest_first_and_stable_without_dates() -> None:
    rows = [
        {"role": "Older", "start": "2018-02"},
        {"role": "Unknown A", "start": None},
        {"role": "Newer", "start": "2022-10"},
        {"role": "Unknown B", "start": "unknown"},
    ]
    ordered = cv_generator_module._sort_mycvs_experience_chronologically(rows)
    assert [row["role"] for row in ordered] == ["Newer", "Older", "Unknown A", "Unknown B"]

def test_education_projection_includes_only_source_supported_optional_details_when_enabled() -> None:
    sections = _canonical_profile_sections({"education": [{
        "degree": "MSc", "institution": "Example University", "gpa": "1.8",
        "gpa_scale": "German scale", "thesis": {"title": "Grounded Retrieval"},
    }]}, config={"cv": {"composition": {"education": {
        "include_grade": True, "thesis": {"mode": "inline"},
    }}}})
    assert sections["education"][0]["gpa"] == "1.8 (German scale)"
    assert sections["education"][0]["thesis"] == "Grounded Retrieval"

def test_education_projection_does_not_infer_missing_gpa_or_grading_scale() -> None:
    sections = _canonical_profile_sections({"education": [
        {"degree": "BSc", "institution": "Example University", "gpa": "3.4"},
        {"degree": "MSc", "institution": "Example University", "gpa_scale": "4.0 scale"},
    ]}, config={"cv": {"composition": {"education": {"include_grade": True}}}})
    assert [row["gpa"] for row in sections["education"]] == ["3.4", None]
    assert "GPA: 3.4" in sections["education"][0]["details"]
    assert "4.0 scale" not in (sections["education"][1]["details"] or "")

def test_education_subject_projection_prioritizes_job_relevance_stably() -> None:
    sections = _canonical_profile_sections(
        {"education": [{"relevant_subjects": ["International Marketing", "SQL Databases", "Strategic Management", "Python Optimization", "Finance"]}]},
        config={"cv": {"composition": {}}},
        relevance_tokens={"sql", "python", "optimization"},
    )
    assert sections["education"][0]["relevant_subjects"] == [
        "Python Optimization", "SQL Databases", "International Marketing", "Strategic Management", "Finance",
    ]

def test_mycvs_certificate_focus_projects_only_grounded_topics() -> None:
    from fitcv.cv_generator import _normalize_certifications_section

    rows = cv_generator_module._normalize_certifications_section({"certifications": [
        {"name": "Cert", "details": "Focus: SQL, Python, SQL, analytics"},
        {"name": "Sparse", "details": "Focus: SQL, Python"},
    ]}, config={"cv": {"composition": {}}})
    assert rows[0]["focus_topics"] == ["SQL", "Python", "analytics"]
    assert rows[1]["focus_topics"] == ["SQL", "Python"]
    projected = _canonical_profile_sections({"certifications": [
        {"id": "cert-1", "name": "Cert", "focus_topics": ["SQL", "Python", "analytics"]},
    ]}, config={"cv": {"composition": {}}})
    assert projected["certifications"][0]["focus_topics"] == ["SQL", "Python", "analytics"]


def test_mycvs_certificate_projection_deduplicates_same_credential_only() -> None:
    from fitcv.cv_generator import _normalize_certifications_section

    rows = _normalize_certifications_section({"certifications": [
        {"id": "row-1", "credential_id": "credential-1", "name": "Cloud Certificate", "issuer": "Example", "year": "2024", "focus_topics": ["Cloud"]},
        {"id": "row-2", "credential_id": "credential-1", "name": "Cloud Certificate", "issuer": "Example", "year": "2024", "focus_topics": ["Cloud"]},
        {"id": "row-3", "credential_id": "credential-2", "name": "Cloud Certificate", "issuer": "Example", "year": "2024", "focus_topics": ["Cloud"]},
        {"id": "row-4", "credential_id": "credential-1", "name": "Cloud Certificate", "issuer": "Example", "year": "2025", "focus_topics": ["Cloud"]},
        {"id": "row-5", "credential_id": "credential-1", "name": "Cloud Certificate", "issuer": "Example", "year": "2024", "expires": "2027", "focus_topics": ["Cloud"]},
        {"id": "row-6", "name": "Security Certificate", "issuer": "Example", "year": "2023", "url": "https://example.test/credential/5"},
        {"id": "row-7", "name": "Security Certificate", "issuer": "Example", "year": "2023", "url": "https://example.test/credential/6"},
        {"id": "row-8", "name": "Legacy Certificate", "issuer": "Legacy", "year": "2020", "details": "Focus: Research"},
        {"id": "row-9", "name": "Legacy Certificate", "issuer": "Legacy", "year": "2020", "details": "Focus: Research"},
    ]}, config={"cv": {"composition": {}}})

    assert [row["canonical_record_id"] for row in rows] == ["row-1", "row-3", "row-4", "row-5", "row-6", "row-7", "row-8"]

    projected = _canonical_profile_sections({"certifications": [
        {"id": "canonical-1", "credential_id": "same-credential", "name": "Cloud Certificate", "issuer": "Example", "date": "2024"},
        {"id": "canonical-2", "credential_id": "same-credential", "name": "Cloud Certificate", "issuer": "Example", "date": "2024"},
        {"id": "canonical-3", "credential_id": "same-credential", "name": "Cloud Certificate", "issuer": "Example", "date": "2025"},
    ]}, config={"cv": {"composition": {}}})
    assert [row["canonical_record_id"] for row in projected["certifications"]] == ["canonical-1", "canonical-3"]

def test_canonical_prose_prioritizes_measurable_claims_stably() -> None:
    prose = cv_generator_module._project_section_record_prose(
        {"bullets": ["Supported weekly reporting.", "Evaluated 50+ product concepts.", "Prepared market analysis."]},
        section_key="experience",
    )
    assert prose["bullets"] == [
        "Evaluated 50+ product concepts.",
        "Supported weekly reporting.",
        "Prepared market analysis.",
    ]

def test_replay_preserves_canonical_bullet_when_rewrite_has_no_factual_overlap() -> None:
    canonical = {
        "id": "exp-1",
        "role": "Reporting Assistant",
        "company": "Example",
        "bullets": ["Prepared financial reports for monthly close."],
    }
    replayed = replay_cv_composition(
        jd={"title": "Financial Analyst"},
        profile={"name": "Test Candidate", "experiences": [canonical]},
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        content_plan={
            "schema_version": "cv_content_plan_v1",
            "renderer_strategy": "mycvs_v1",
            "section_policy": {},
            "plan_fingerprint": "plan-rewrite-support-test",
            "records_selected_for_render": {"experience": [canonical]},
        },
        provider_output={"sections": {"summary": {"text": "Grounded reporting professional."},
                                       "experience": [{"record_id": "exp-1", "bullets": [
                                           "Led enterprise sales strategy and expanded revenue."
                                       ]}]}},
        lineage={"attempt_id": "replay-rewrite-support-test"},
    )

    assert replayed["status"] == "replayed"
    assert replayed["provider_calls"] == 0
    assert replayed["structured_cv"]["sections"]["experience"][0]["bullets"] == [
        "Prepared financial reports for monthly close."
    ]

def test_replay_omits_foreign_language_canonical_fallback_and_records_item_diagnostic() -> None:
    record = {
        "id": "exp-de-1",
        "role": "Analyst",
        "company": "Example",
        "bullets": ["Betreute 1.500 Nutzer und steigerte Aktivierung um 20 Prozent."],
    }
    replayed = replay_cv_composition(
        jd={"title": "Analyst"},
        profile={"name": "Test Candidate", "experiences": [record]},
        config={"cv": {"locale": "en", "renderer": {"strategy": "mycvs_v1"}}},
        content_plan={
            "schema_version": "cv_content_plan_v1",
            "renderer_strategy": "mycvs_v1",
            "section_policy": {},
            "plan_fingerprint": "plan-language-fallback-test",
            "records_selected_for_render": {"experience": [record]},
        },
        provider_output={"sections": {"summary": {"text": "Grounded English summary."},
                                       "experience": [{"record_id": "exp-de-1", "bullets": []}]}},
        lineage={"attempt_id": "replay-language-fallback-test"},
    )

    assert replayed["status"] == "replayed"
    assert replayed["provider_calls"] == 0
    assert replayed["structured_cv"]["sections"]["experience"][0]["bullets"] == []
    assert "foreign_language_content:experience:exp-de-1:bullets" in replayed["structured_cv"]["projection_diagnostics"]

def test_replay_deduplicates_repeated_provider_bullets() -> None:
    canonical = {
        "id": "exp-1",
        "role": "Reporting Assistant",
        "company": "Example",
        "bullets": ["Prepared financial reports for monthly close."],
    }
    replayed = replay_cv_composition(
        jd={"title": "Financial Analyst"},
        profile={"name": "Test Candidate", "experiences": [canonical]},
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        content_plan={
            "schema_version": "cv_content_plan_v1",
            "renderer_strategy": "mycvs_v1",
            "section_policy": {},
            "plan_fingerprint": "plan-bullet-dedupe-test",
            "records_selected_for_render": {"experience": [canonical]},
        },
        provider_output={"sections": {"summary": {"text": "Grounded reporting professional."},
                                       "experience": [{"record_id": "exp-1", "bullets": [
                                           "Prepared financial reports for monthly close.",
                                           "Prepared financial reports for monthly close.",
                                       ]}]}},
        lineage={"attempt_id": "replay-bullet-dedupe-test"},
    )

    assert replayed["status"] == "replayed"
    assert replayed["structured_cv"]["sections"]["experience"][0]["bullets"] == [
        "Prepared financial reports for monthly close."
    ]

def test_canonical_merge_rejects_metric_invention_and_preserves_grounded_values() -> None:
    canonical = [{"id": "exp-1", "role": "Analyst", "company": "Acme", "bullets": [
        "Evaluated 50+ product concepts.", "Improved a €390K campaign by 12%.",
    ]}]
    generated = [{"record_id": "exp-1", "bullets": [
        "Evaluated 80 product concepts.", "Optimized campaign performance.",
    ]}]
    merged = _merge_canonical_section_records(generated, canonical)
    assert merged[0]["bullets"] == [
        "Evaluated 50+ product concepts.", "Improved a €390K campaign by 12%.",
    ]

def test_canonical_merge_does_not_combine_unrelated_bullet_metrics() -> None:
    canonical = [{"id": "exp-1", "role": "Analyst", "company": "Acme", "bullets": [
        "Evaluated 50+ product concepts.", "Improved a 390K campaign by 12%.",
    ]}]
    generated = [{"record_id": "exp-1", "bullets": [
        "Evaluated 50+ product concepts and improved a 390K campaign by 12%.",
    ]}]

    merged = _merge_canonical_section_records(generated, canonical)

    assert merged[0]["bullets"]
    assert all(bullet in canonical[0]["bullets"] for bullet in merged[0]["bullets"])

def test_project_merge_uses_grounded_generated_overview_for_matched_record() -> None:
    canonical = [
        {"id": "p1", "name": "Project One", "overview": None, "bullets": ["Built reports."]},
        {"id": "p2", "name": "Project Two", "overview": "Canonical description.", "bullets": ["Built models."]},
    ]
    generated = [
        {"record_id": "p1", "overview": "Built reports."},
        {"record_id": "p2", "overview": "Must not replace canonical description."},
        {"record_id": "unknown", "overview": "Must not be added."},
    ]

    merged = _merge_canonical_section_records(generated, canonical, fill_missing_overview=True)

    assert [row["id"] for row in merged] == ["p1", "p2"]
    assert merged[0]["overview"] == "Built reports."
    assert merged[1]["overview"] == "Must not replace canonical description."
    document = build_empty_structured_cv(
        jd={"title": "Analyst"}, profile={"name": "Test Candidate"},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    document.update({"job_id": "job-1", "profile_revision": "profile-1", "score_status": "valid",
                     "handoff": {"handoff_fingerprint": "project-overview-test"}})
    document["sections"]["summary"] = {"text": "Analyst with grounded reporting experience."}
    document["sections"]["projects"] = merged
    rendered = serialize_mycvs_v1(document)
    project_section = rendered.split("## Projects", 1)[1]
    assert project_section.count("Built reports.") == 1
    assert "- Built reports." not in project_section
    assert "Must not replace canonical description." in rendered


def test_project_merge_prefers_shorter_grounded_cv_rewrite_without_profile_mutation() -> None:
    profile = {"name": "Test Candidate", "projects": [{
        "id": "p1", "name": "Project One",
        "overview": "A detailed canonical description of the system, its broad capabilities, and extensive implementation context.",
        "bullets": ["Built reporting workflows.", "Evaluated reporting outcomes."],
    }]}
    original_profile = deepcopy(profile)
    normalized = _normalize_structured_cv(
        {"sections": {
            "summary": {"text": "Analyst with grounded reporting experience."},
            "projects": [{
                "record_id": "p1", "overview": "Automated reporting reduced review effort.",
                "bullets": ["Built reporting workflows.", "Evaluated reporting outcomes."],
            }],
        }},
        jd={"title": "Analyst"}, evidence=[], profile=profile,
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
        ranking_cv_handoff={"handoff_fingerprint": "project-rewrite-test"},
        content_plan={"schema_version": "cv_content_plan_v1", "section_policy": {},
                      "records_selected_for_render": {"projects": profile["projects"], "skills": []}},
    )

    assert normalized["sections"]["projects"][0]["overview"] == "Automated reporting reduced review effort."
    assert profile == original_profile

@pytest.mark.parametrize("composition_backed", [False, True])
def test_mycvs_project_serializers_omit_identity_only_overview(composition_backed: bool) -> None:
    title = "Project OS Starter — AI Coding-Agent Orchestration"
    document = build_empty_structured_cv(
        jd={"title": "Analyst"}, profile={"name": "Test Candidate"},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    document.update({"job_id": "job-1", "profile_revision": "profile-1", "score_status": "valid",
                     "handoff": {"handoff_fingerprint": "project-title-test"}})
    document["sections"]["summary"] = {"text": "Analyst with grounded project delivery experience."}
    document["sections"]["projects"] = [{
        "name": title, "context": "Python · pytest", "start": "2026-01", "end": "Present",
        "overview": "PROJECT OS STARTER: AI CODING-AGENT ORCHESTRATION!",
        "bullets": ["Built reusable task workflows.", "Verified outputs against acceptance evidence."],
    }]
    document["sections"]["projects"].append({
        "name": "Evidence-Grounded Project",
        "overview": "Automated evidence checks to reduce manual review effort.",
        "bullets": ["Added deterministic checks.", "Recorded review outcomes."],
    })
    if composition_backed:
        document["composition_plan"] = {
            "schema_version": "cv_content_plan_v1", "renderer_strategy": "mycvs_v1", "section_policy": {},
        }

    rendered = serialize_mycvs_v1(document)

    assert not any(
        line.strip() in {title, document["sections"]["projects"][0]["overview"]}
        for line in rendered.splitlines()
    )
    assert "Automated evidence checks to reduce manual review effort." in rendered
    assert "Built reusable task workflows." in rendered
    assert "Verified outputs against acceptance evidence." in rendered


def test_canonical_project_projection_does_not_restore_identity_only_description() -> None:
    title = "Project OS Starter — AI Coding-Agent Orchestration"
    sections = _canonical_profile_sections({"projects": [{
        "id": "project-1", "name": title, "overview": title, "description": f"{title}!",
        "bullets": ["Built reusable workflows."],
    }]}, config={"cv": {"renderer": {"strategy": "mycvs_v1"}}})

    assert sections["projects"][0]["overview"] is None


def test_mycvs_markdown_validator_requires_description_paragraph_at_project_position() -> None:
    canonical_description = "A workflow for evaluating customer retention risk."
    composed_description = "Prioritized outreach using validated churn forecasts."
    document = build_empty_structured_cv(
        jd={"title": "Analyst"}, profile={"name": "Test Candidate"},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    document.update({"job_id": "job-1", "profile_revision": "profile-1", "score_status": "valid",
                     "handoff": {"handoff_fingerprint": "project-paragraph-test"}})
    document["sections"]["summary"] = {"text": "Analyst focused on evidence-based retention decisions."}
    document["sections"]["projects"] = [{
        "canonical_record_id": "project-1", "name": "Customer Churn Prediction", "context": "Python · Azure ML",
        "overview": composed_description, "bullets": [
            "Trained and evaluated churn models.", composed_description,
            "Compared model performance across validation cohorts.",
        ],
    }]
    plan = {"records_selected_for_render": {"projects": [{
        "id": "project-1", "name": "Customer Churn Prediction", "overview": canonical_description,
        "bullets": ["Trained and evaluated churn models.", "Compared model performance."],
    }]}}
    markdown = serialize_mycvs_v1(document)
    assert validate_mycvs_v1_markdown(markdown, content_plan=plan, structured_cv=document)["valid"] is True
    assert markdown.count(composed_description) == 1

    project_block = markdown.split("## Projects\n\n", 1)[1].split("## ", 1)[0]
    without_description = project_block.replace(f"\n\n{composed_description}\n\n", "\n\n", 1)
    assert without_description != project_block
    tampered = markdown.replace(project_block, without_description, 1)
    payload, footer = tampered.rsplit("<!-- mycvs_v1:", 1)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    tampered = payload + "<!-- mycvs_v1:" + cv_generator_module.re.sub(
        r"content_sha256=[0-9a-f]{64}", f"content_sha256={digest}", footer, count=1
    )
    with pytest.raises(ValueError, match="project description paragraph is missing"):
        validate_mycvs_v1_markdown(tampered, content_plan=plan, structured_cv=document)


def test_project_merge_replaces_identity_only_overview_with_grounded_description() -> None:
    canonical = [{"id": "p1", "name": "Project One", "overview": "PROJECT ONE!",
                  "business_value": "Reduced review time.", "bullets": ["Built reports."]}]
    generated = [{"record_id": "p1", "overview": "Automated reporting reduced manual review."}]

    merged = _merge_canonical_section_records(generated, canonical, fill_missing_overview=True)
    assert merged[0]["overview"] == "Automated reporting reduced manual review."
    canonical[0]["overview"] = "Project One"
    canonical[0].pop("business_value")
    generated[0]["overview"] = "PROJECT ONE."
    merged = _merge_canonical_section_records(generated, canonical, fill_missing_overview=True)
    assert cv_generator_module._is_identity_only_overview(merged[0]["overview"], merged[0])

def test_mycvs_sparse_focus_topics_render_and_validate_visible_topic_count() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"}, profile={"name": "Test Candidate"},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    document.update({"job_id": "job-1", "profile_revision": "profile-1", "score_status": "valid",
                     "handoff": {"handoff_fingerprint": "focus-test"}})
    document["sections"]["summary"] = {"text": "Analyst with grounded business reporting experience."}
    document["sections"]["certifications"] = [{
        "canonical_record_id": "cert-1", "name": "Data Certificate", "issuer": "Issuer",
        "details": "Focus: SQL, Python", "focus_topics": ["SQL", "Python"],
    }]
    document["composition_plan"] = {"schema_version": "cv_content_plan_v1", "approved_claims": [],
                                    "records_selected_for_render": {}}

    rendered = serialize_mycvs_v1(document)

    assert "Focus: SQL, Python" in rendered
    result = validate_mycvs_v1_markdown(rendered, content_plan={
        "records_selected_for_render": {"certifications": [{"id": "cert-1", "name": "Data Certificate",
                                                                  "focus_topics": ["SQL", "Python"]}]}
    })
    assert result["valid"] is True


def test_mycvs_language_presentation_applies_config_without_mutating_profile() -> None:
    profile = {"name": "Test Candidate", "languages": [
        {"id": "de", "name": "Deutsch", "proficiency": "B1"},
        {"id": "en", "name": "English", "proficiency": "C1"},
        {"id": "other", "name": "Korean"},
        {"id": "vi", "name": "Vietnamese", "proficiency": "native"},
    ]}
    original = deepcopy(profile)
    config = {"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}, "composition": {
        "languages": {"display_labels": {"Deutsch": "German"}, "display_order": ["English", "German"]}
    }}}
    plan = {"schema_version": "cv_content_plan_v1", "section_policy": {},
            "records_selected_for_render": {"languages": profile["languages"], "skills": []}}
    normalized = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Grounded summary."}}}, jd={"title": "Analyst"}, evidence=[],
        profile=profile, config=config, fit_classification="strong", content_plan=plan,
    )
    normalized.update({"job_id": "job-1", "profile_revision": "profile-1", "score_status": "valid",
                       "handoff": {"handoff_fingerprint": "language-test"}})
    rendered = serialize_mycvs_v1(normalized)

    assert "English (Fluent), German (Intermediate), Korean, Vietnamese (Native)" in rendered
    assert [row["level"] for row in normalized["sections"]["languages"]] == ["C1", "B1", None, "native"]
    assert profile == original



def test_project_tag_relevance_and_display_normalization() -> None:
    canonical, display = cv_generator_module._normalize_project_technology_tags(
        ["MLOps", "AI-Assisted", "Pytest", "SQL"], {"sql"}
    )
    assert canonical == ["MLOps", "AI-Assisted", "Pytest", "SQL"]
    assert display == ["SQL", "MLOps", "AI-Assisted"]

def test_project_tag_display_names_preserve_known_technical_casing_and_unknown_source() -> None:
    _, display = cv_generator_module._normalize_project_technology_tags(
        ["terraform", "node.js", "unknownThing"]
    )
    assert display == ["Terraform", "Node.js", "unknownThing"]

def test_mycvs_project_tags_are_atomic_bounded_and_keep_full_stack() -> None:
    sections = _canonical_profile_sections({"projects": [{
        "id": "p1", "name": "Project", "technologies": [
            "Runtime: TypeScript, Node.js", "Provider: OpenAI-compatible APIs, MCP", "SQL", "sql"
        ],
    }]}, config={"cv": {"renderer": {"strategy": "mycvs_v1"}}})
    project = sections["projects"][0]
    assert project["context"] == "TypeScript · Node.js · OpenAI-compatible APIs"
    assert project["technology_stack"] == [
        "Runtime: TypeScript, Node.js", "Provider: OpenAI-compatible APIs, MCP", "SQL", "sql"
    ]


def test_mycvs_business_value_is_description_fallback_not_bullet() -> None:
    explicit = cv_generator_module._project_section_record_prose({
        "overview": "Explicit overview.", "business_value": "Fallback value.", "highlights": ["Fallback value."]
    }, section_key="projects")
    fallback = cv_generator_module._project_section_record_prose({
        "business_value": "Grounded business outcome.", "highlights": ["Grounded business outcome."]
    }, section_key="projects")
    assert explicit["overview"] == "Explicit overview."
    assert "Fallback value." not in explicit["bullets"]
    canonical = _canonical_profile_sections({"projects": [{"id": "p1", "business_value": "Grounded business outcome."}]}, config={"cv": {"renderer": {"strategy": "mycvs_v1"}}})
    assert canonical["projects"][0]["business_value"] == "Grounded business outcome."
    assert fallback["bullets"] == []


def test_mycvs_business_value_fallback_renders_once_when_description_missing() -> None:
    profile = {"name": "Test Candidate", "projects": [{
        "id": "p1", "name": "Grounded Project", "business_value": "Reduced review time.",
        "highlights": ["Reduced review time."],
    }]}
    plan = {"schema_version": "cv_content_plan_v1", "section_policy": {},
            "records_selected_for_render": {"projects": profile["projects"], "skills": []}}
    normalized = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Grounded summary."}}}, jd={"title": "Analyst"},
        evidence=[], profile=profile, config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong", content_plan=plan, ranking_cv_handoff={"handoff_fingerprint": "business-value-test"},
    )
    rendered = serialize_mycvs_v1(normalized)
    assert rendered.count("Reduced review time.") == 1
    assert "**Grounded Project**" in rendered


def test_mycvs_certificate_focus_uses_canonical_focus_topics_not_unsupported_evidence_kinds() -> None:
    rows = cv_generator_module._normalize_certifications_section({"certifications": [
        {"name": "Typed", "details": "Ordinary description", "focus_topics": ["SQL", "Data modeling"]},
        {"name": "Unsupported", "evidence": [
            {"kind": "certification_focus", "text": "Python"}, {"kind": "focus_topic", "text": "Cloud"}
        ]},
        {"name": "Generic", "details": "Broad analytics and leadership"},
        {"id": "cert-linked", "name": "Linked", "evidence": [
            {"id": "topic-1", "record_id": "cert-linked", "kind": "certification_proof", "title": "Power BI", "text": "Credential proof."},
            {"id": "topic-2", "record_id": "cert-linked", "kind": "work_achievement", "title": "SQL", "text": "Unrelated work claim."},
        ]},
        {"id": "cert-courses", "name": "Course-backed", "evidence": [
            {"id": "topic-3", "kind": "course", "title": "Machine Learning"},
            {"id": "topic-4", "kind": "seminar", "title": "Responsible AI"},
        ]},
    ]}, config={"cv": {"composition": {}}})
    assert rows[0]["focus_topics"] == ["SQL", "Data modeling"]
    assert rows[1]["focus_topics"] == []
    assert rows[2]["focus_topics"] == []
    assert rows[3]["focus_topics"] == []
    assert rows[4]["focus_topics"] == ["Machine Learning", "Responsible AI"]


def test_certificate_prompt_does_not_promote_generic_details_to_focus() -> None:
    lines = certification_evidence_lines({"admissible_rows": [
        {"name": "Generic", "details": "Broad analytics and leadership"},
        {"name": "Focused", "focus_topics": ["SQL"]},
    ]})
    assert lines == ["Generic", "Focused | Focus: SQL"]


def test_certification_prompt_carries_grounded_focus_topics() -> None:
    prompt = build_generation_prompt(
        jd={"title": "Analyst"}, evidence=[], gap={}, template="## Certifications\n...",
        profile={"certifications": [{"id": "cert-1", "name": "Data Certificate",
                                    "details": "Focus: SQL, Python, analytics"}]},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"},
                  "composition": {"certifications": {"enabled": True}}}},
        content_plan={"schema_version": "cv_content_plan_v1", "section_policy": {},
                      "records_selected_for_render": {"certifications": [{"id": "cert-1", "name": "Data Certificate",
                                                                      "details": "Focus: SQL, Python, analytics"}]}},
    )
    assert "Focus: SQL, Python, analytics" in prompt


def test_mycvs_sparse_fixture_projects_identity_without_unsupported_records() -> None:
    profile = json.loads(Path("tests/fixtures/mycvs_v1_sparse_profile.json").read_text(encoding="utf-8"))
    projected = project_authorized_profile(profile, evidence=[])

    assert projected["name"] == "Sparse Candidate"
    assert all(projected[key] == [] for key in ("education", "experiences", "projects", "certifications", "skills", "languages"))
    sections = _canonical_profile_sections(projected, config={"cv": {"composition": {}}})
    assert all(not sections[key] for key in ("education", "experience", "projects", "certifications", "languages"))
    assert sections["skills"]["groups"] == []

def test_certificate_focus_ranks_all_explicit_and_linked_topics_before_cap() -> None:
    topics = [f"Topic {index}" for index in range(1, 7)]
    row = {
        "id": "cert-1",
        "name": "Data Certificate",
        "focus_topics": ["Power BI", *topics],
    }

    projected = cv_generator_module._project_certificate_focus(row, {"power", "bi"})

    assert projected == ["Power BI", *topics[:5]]
def test_certificate_focus_deduplicates_before_stable_mixed_source_ranking() -> None:
    row = {
        "id": "cert-1",
        "name": "Data Certificate",
        "focus_topics": ["SQL", "Analytics", "SQL", "Python", "Power BI"],
    }
    original = deepcopy(row)

    projected = cv_generator_module._project_certificate_focus(row, {"sql", "analytics", "python", "power", "bi"})

    assert projected == ["Power BI", "SQL", "Analytics", "Python"]
    assert row == original


def test_functional_clarifier_requires_same_role_evidence_to_support_wording() -> None:
    canonical = [{
        "canonical_record_id": "exp-1",
        "role": "Reporting Assistant",
        "evidence_ids": ["ev-1"],
        "evidence": [{"id": "ev-1", "text": "Prepared financial reports for monthly close."}],
        "bullets": ["Prepared financial reports for monthly close."],
    }]

    unsupported = _merge_canonical_section_records(
        [{"record_id": "exp-1", "functional_clarifier": "Financial Strategy Lead", "supporting_evidence_ids": ["ev-1"]}],
        canonical,
    )
    supported = _merge_canonical_section_records(
        [{"record_id": "exp-1", "functional_clarifier": "Financial Reporting", "supporting_evidence_ids": ["ev-1"]}],
        canonical,
    )

    assert unsupported[0].get("functional_clarifier") is None
    assert supported[0]["functional_clarifier"] == "Financial Reporting"
def test_generated_narrative_normalizes_known_technical_casing_only() -> None:
    canonical = [{
        "canonical_record_id": "exp-1",
        "role": "power bi analyst",
        "bullets": ["Built dashboards with power bi and python; used custom mixedCase tool."],
    }]
    original = deepcopy(canonical)
    generated = [{
        "record_id": "exp-1",
        "bullets": ["Built dashboards with power bi and python; used custom mixedCase tool."],
    }]

    merged = _merge_canonical_section_records(generated, canonical)

    assert merged[0]["role"] == "power bi analyst"
    assert merged[0]["bullets"] == ["Built dashboards with Power BI and Python; used custom mixedCase tool."]
    assert canonical == original



def test_composition_accepts_equivalent_localized_metric_and_rejects_changed_semantics() -> None:
    canonical = [{
        "canonical_record_id": "exp-1",
        "role": "Customer Analyst",
        "bullets": ["Managed 1,500 users and increased activation by 20%."]
    }]
    diagnostics: list[str] = []
    localized = _merge_canonical_section_records(
        [{"record_id": "exp-1", "bullets": ["Betreute 1.500 Nutzer und steigerte Aktivierung um 20 Prozent."]}],
        canonical,
        output_language="de",
        diagnostics=diagnostics,
        section_key="experience",
    )
    for altered in (
        "Betreute 1.500 Euro und steigerte Aktivierung um 20 Prozent.",
        "Betreute 1,5 Nutzer und steigerte Aktivierung um 20 Prozent.",
        "Betreute 1.500 Nutzer und senkte Aktivierung um 20 Prozent.",
        "Betreute 1.500 Nutzer und steigerte Aktivierung um 30 Prozent.",
        "Betreute mindestens 1.500 Nutzer und steigerte Aktivierung um 20 Prozent.",
        "Betreute 1.500 Nutzer und steigerte Aktivierung um mehr als 20 Prozent.",
    ):
        changed = _merge_canonical_section_records(
            [{"record_id": "exp-1", "bullets": [altered]}], canonical
        )
        assert changed[0]["bullets"] == canonical[0]["bullets"]

    scaled = cv_generator_module._localized_metric_signature("1.5 thousand users", "en")
    assert scaled == cv_generator_module._localized_metric_signature("1.500 Nutzer", "de")
    revenue = cv_generator_module._localized_metric_signature("€1,500 revenue", "en")
    assert revenue == cv_generator_module._localized_metric_signature("1.500 Euro Umsatz", "de")
    assert revenue != cv_generator_module._localized_metric_signature("£1,500 Umsatz", "en")
    assert localized[0]["bullets"] == ["Betreute 1.500 Nutzer und steigerte Aktivierung um 20 Prozent."]
    assert diagnostics == []

def test_composition_omits_foreign_language_item_and_keeps_independent_item() -> None:
    diagnostics: list[str] = []
    merged = _merge_canonical_section_records(
        [
            {"record_id": "exp-de", "bullets": []},
            {"record_id": "exp-en", "bullets": ["Built dashboards with Power BI."]},
        ],
        [
            {"canonical_record_id": "exp-de", "role": "Analyst", "bullets": ["Betreute Nutzer."]},
            {"canonical_record_id": "exp-en", "role": "Analyst", "bullets": ["Built dashboards with Power BI."]},
        ],
        output_language="en",
        diagnostics=diagnostics,
        section_key="experience",
    )

    assert merged[0]["bullets"] == []
    assert merged[1]["bullets"] == ["Built dashboards with Power BI."]
    assert diagnostics == ["foreign_language_content:experience:exp-de:bullets"]

def test_composition_does_not_accept_unrelated_translation_based_only_on_matching_metrics() -> None:
    canonical = [{
        "canonical_record_id": "exp-1",
        "role": "Customer Analyst",
        "bullets": ["Managed 1,500 users and increased activation by 20%."]
    }]
    merged = _merge_canonical_section_records(
        [{"record_id": "exp-1", "bullets": ["Tanzte 1.500 Nutzer und steigerte Aktivierung um 20 Prozent."]}],
        canonical,
        output_language="de",
    )

    assert merged[0]["bullets"] == []

def test_composition_omits_foreign_language_canonical_fallback_with_item_diagnostic() -> None:
    diagnostics: list[str] = []
    merged = _merge_canonical_section_records(
        [{"record_id": "exp-1", "bullets": []}],
        [{
            "canonical_record_id": "exp-1",
            "role": "Analyst",
            "bullets": ["Betreute 1.500 Nutzer und steigerte Aktivierung um 20 Prozent."],
        }],
        output_language="en",
        diagnostics=diagnostics,
        section_key="experience",
    )

    assert merged[0]["bullets"] == []
    assert diagnostics == ["foreign_language_content:experience:exp-1:bullets"]

def test_functional_clarifier_rejects_partial_support_and_foreign_role_reference() -> None:
    canonical = [
        {
            "canonical_record_id": "exp-1",
            "role": "Reporting Assistant",
            "evidence_ids": ["ev-1"],
            "bullets": ["Prepared financial reports for monthly close."],
        },
        {
            "canonical_record_id": "exp-2",
            "role": "Market Analyst",
            "evidence_ids": ["ev-2"],
            "bullets": ["Delivered market analysis for product launches."],
        },
    ]
    generated = [
        {
            "record_id": "exp-1",
            "functional_clarifier": "Financial Reporting Strategy",
            "supporting_evidence_ids": ["ev-1", "ev-2"],
        },
        {
            "record_id": "exp-1",
            "functional_clarifier": "Market Analysis",
            "supporting_evidence_ids": ["ev-1", "ev-2"],
        },
    ]

    partial = _merge_canonical_section_records([generated[0]], canonical)
    foreign = _merge_canonical_section_records([generated[1]], canonical)

    assert partial[0].get("functional_clarifier") is None
    assert foreign[0].get("functional_clarifier") is None
    assert [row["role"] for row in partial] == ["Reporting Assistant", "Market Analyst"]


def test_mycvs_clarifier_uses_linked_source_evidence_not_only_visible_bullets() -> None:
    canonical = cv_generator_module._canonical_profile_sections(
        {"experiences": [{
            "id": "exp-1",
            "role": "Operations Analyst",
            "company": "Example",
            "evidence": [
                {
                    "id": "ev-cited",
                    "kind": "work_achievement",
                    "text": "Maintained office inventory and processed purchase orders.",
                },
                {
                    "id": "ev-uncited",
                    "kind": "work_achievement",
                    "text": "Analyzed workforce planning metrics and regional staffing needs.",
                },
            ],
            "bullets": [],
        }]},
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
    )["experience"]

    merged = _merge_canonical_section_records(
        [{"record_id": "exp-1", "functional_clarifier": "Workforce Planning",
          "supporting_evidence_ids": ["ev-cited"]}],
        canonical,
    )

    assert merged[0].get("functional_clarifier") is None
    assert "_source_evidence" not in merged[0]


def test_project_tags_normalize_before_deduplication_and_preserve_technical_casing() -> None:
    original = ["microsoft power bi", "Power BI", "llm infrastructure",
                "agent-directed context management", "Context Management"]

    canonical, display = cv_generator_module._normalize_project_technology_tags(original)

    assert canonical == original
    assert display == ["Power BI", "LLM Infrastructure", "Agent-Directed Context Management"]


def test_duplicate_certificate_records_union_supported_focus_topics() -> None:
    rows = [{
        "id": "row-1", "credential_id": "credential-1", "name": "Cloud Certificate",
        "issuer": "Example", "year": "2024", "focus_topics": ["Cloud Security"],
    }, {
        "id": "row-2", "credential_id": "credential-1", "name": "Cloud Certificate",
        "issuer": "Example", "year": "2024", "focus_topics": ["Identity Management"],
    }]

    projected = cv_generator_module._normalize_certifications_section(
        {"certifications": rows}, config={"cv": {"composition": {}}}
    )

    assert len(projected) == 1
    assert projected[0]["focus_topics"] == ["Cloud Security", "Identity Management"]


def test_experience_writer_prompt_keeps_linked_evidence_outside_bullet_budget() -> None:
    profile = {"experiences": [{
        "id": "exp-1",
        "role": "Operations Analyst",
        "company": "Example",
        "_bullet_budget": 0,
        "evidence_ids": ["ev-role"],
        "evidence": [{"id": "ev-role", "kind": "work_achievement",
                      "text": "Analyzed workforce planning metrics."}],
    }]}
    plan = {"schema_version": "cv_content_plan_v1", "renderer_strategy": "mycvs_v1",
            "section_policy": {}, "records_selected_for_render": {"experience": profile["experiences"]}}

    prompt = build_structured_generation_prompt(
        jd={"title": "Workforce Analyst"}, evidence=[], gap={}, template="## Experience",
        profile=profile, config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        content_plan=plan,
    )

    assert "ev-role" in prompt
    assert "Analyzed workforce planning metrics." in prompt
    assert "functional_clarifier" in prompt
    assert "supporting_evidence_ids" in prompt

def test_writer_prompt_attaches_evidence_ids_to_bullet_claims() -> None:
    profile = {"experiences": [{
        "id": "exp-1",
        "role": "Operations Analyst",
        "bullets": [{"id": "ev-reporting", "text": "Reduced reporting time by 30%."}],
    }]}
    plan = {"schema_version": "cv_content_plan_v1", "renderer_strategy": "mycvs_v1",
            "section_policy": {}, "records_selected_for_render": {"experience": profile["experiences"]}}

    prompt = build_structured_generation_prompt(
        jd={"title": "Reporting Analyst"}, evidence=[], gap={}, template="## Experience",
        profile=profile, config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        content_plan=plan,
    )

    assert '"text": "Reduced reporting time by 30%.", "evidence_ids": ["ev-reporting"]' in prompt
    assert "You own relevance-based selection, ordering, and concise reformulation" in prompt

def test_writer_evidence_links_follow_bullets_through_projection_budget() -> None:
    experience = {
        "id": "exp-1",
        "_bullet_budget": 1,
        "bullets": [
            {"id": "ev-first", "text": "Prepared weekly reports."},
            {"id": "ev-second", "text": "Reduced close time by 20%."},
        ],
    }
    compact, _ = cv_generator_module._build_compact_writer_section_records({"experiences": [experience]})

    assert compact[0]["bullets"] == [{"text": "Reduced close time by 20%.", "evidence_ids": ["ev-second"]}]

def test_functional_clarifier_accepts_grounded_role_abstraction_without_token_containment() -> None:
    canonical = [{
        "canonical_record_id": "exp-1",
        "role": "Reporting Analyst",
        "evidence_ids": ["ev-dashboards", "ev-analysis"],
        "evidence": [
            {"id": "ev-dashboards", "text": "Developed Power BI dashboards for sales leadership."},
            {"id": "ev-analysis", "text": "Analyzed sales performance and reported KPI trends."},
        ],
        "bullets": [],
    }]

    merged = _merge_canonical_section_records(
        [{"record_id": "exp-1", "functional_clarifier": "Business Analytics & Performance Reporting",
          "supporting_evidence_ids": ["ev-dashboards", "ev-analysis"]}],
        canonical,
    )

    assert merged[0]["role"] == "Reporting Analyst"
    assert merged[0]["functional_clarifier"] == "Business Analytics & Performance Reporting"

def test_functional_clarifier_accepts_localized_label_from_same_role_evidence() -> None:
    canonical = [{
        "canonical_record_id": "exp-1",
        "role": "Reporting Analyst",
        "evidence_ids": ["ev-reporting"],
        "evidence": [{"id": "ev-reporting", "text": "Prepared financial reporting for month-end close."}],
        "bullets": [],
    }]

    merged = _merge_canonical_section_records(
        [{"record_id": "exp-1", "functional_clarifier": "Berichterstattung für Monatsabschluss",
          "supporting_evidence_ids": ["ev-reporting"]}],
        canonical,
    )

    assert merged[0]["functional_clarifier"] == "Berichterstattung für Monatsabschluss"

def test_functional_clarifier_rejects_unrelated_cross_language_responsibility() -> None:
    canonical = [{
        "canonical_record_id": "exp-1",
        "role": "Reporting Analyst",
        "evidence_ids": ["ev-reporting"],
        "evidence": [{"id": "ev-reporting", "text": "Prepared financial reporting for month-end close."}],
        "bullets": [],
    }]

    merged = _merge_canonical_section_records(
        [{"record_id": "exp-1", "functional_clarifier": "Leitung der strategischen Beschaffung und des Einkaufs",
          "supporting_evidence_ids": ["ev-reporting"]}],
        canonical,
    )

    assert merged[0].get("functional_clarifier") is None


def test_production_composition_keeps_localized_functional_clarifier() -> None:
    experience = {
        "id": "exp-1",
        "role": "Reporting Analyst",
        "company": "Example",
        "evidence": [{"id": "ev-reporting", "kind": "work_responsibility",
                      "text": "Prepared financial reporting for month-end close."}],
        "bullets": [],
    }
    normalized = _normalize_structured_cv(
        {"sections": {
            "summary": {"text": "Reporting analyst with finance experience."},
            "experience": [{
                "record_id": "exp-1",
                "functional_clarifier": "Berichterstattung für Monatsabschluss",
                "supporting_evidence_ids": ["ev-reporting"],
                "bullets": [],
            }],
        }},
        jd={"title": "Reporting Analyst", "requested_cv_language": "de"},
        evidence=[],
        profile={"name": "Test Candidate", "experiences": [experience]},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
        content_plan={
            "schema_version": "cv_content_plan_v1",
            "section_policy": {},
            "records_selected_for_render": {"experience": [experience]},
        },
    )

    assert normalized["sections"]["experience"][0]["functional_clarifier"] == (
        "Berichterstattung für Monatsabschluss"
    )

def test_linked_bullet_rejects_action_and_object_substitution_with_matching_metrics() -> None:
    source_action = "Prepared weekly sales reports."
    source_object = "Managed reporting across 44 markets."
    canonical = [{
        "canonical_record_id": "exp-facts",
        "role": "Analyst",
        "evidence_ids": ["ev-action", "ev-object"],
        "evidence": [
            {"id": "ev-action", "text": source_action},
            {"id": "ev-object", "text": source_object},
        ],
        "bullets": [source_action, source_object],
        "_available_bullets": [
            {"text": source_action, "evidence_ids": ["ev-action"]},
            {"text": source_object, "evidence_ids": ["ev-object"]},
        ],
        "_bullet_evidence": {source_action: ["ev-action"], source_object: ["ev-object"]},
    }]

    merged = _merge_canonical_section_records(
        [{"record_id": "exp-facts", "bullets": [
            {"text": "Led procurement transformation.", "evidence_ids": ["ev-action"]},
            {"text": "Managed reporting across 44 suppliers.", "evidence_ids": ["ev-object"]},
        ]}], canonical, section_key="experience",
    )

    assert merged[0]["bullets"] == [source_action, source_object]


def test_linked_bullet_can_compress_away_irrelevant_source_metric() -> None:
    source = "Managed 40 campaigns and increased revenue by 20%."
    canonical = [{
        "canonical_record_id": "exp-1",
        "role": "Campaign Analyst",
        "evidence_ids": ["ev-campaigns"],
        "evidence": [{"id": "ev-campaigns", "text": source}],
        "bullets": [source],
        "_bullet_evidence": {source: ["ev-campaigns"]},
    }]

    merged = _merge_canonical_section_records(
        [{"record_id": "exp-1", "bullets": [
            {"text": "Managed 40 campaigns.", "evidence_ids": ["ev-campaigns"]},
        ]}], canonical, section_key="experience",
    )

    assert merged[0]["bullets"] == ["Managed 40 campaigns."]

def test_writer_selection_beyond_display_budget_resolves_at_merge() -> None:
    profile = {"experiences": [{
        "id": "exp-1", "role": "Analyst", "company": "Example", "_bullet_budget": 1,
        "bullets": [
            {"id": "ev-first", "text": "Prepared weekly reports."},
            {"id": "ev-relevant", "text": "Coordinated customer interviews."},
        ],
    }]}
    canonical = _canonical_profile_sections(profile, config={"cv": {"composition": {}}})["experience"]

    merged = _merge_canonical_section_records(
        [{"record_id": "exp-1", "bullets": [
            {"text": "Coordinated customer interviews.", "evidence_ids": ["ev-relevant"]},
        ]}], canonical, section_key="experience",
    )

    assert merged[0]["bullets"] == ["Coordinated customer interviews."]


def test_writer_receives_authorized_claims_beyond_display_bullet_budget() -> None:
    profile = {"experiences": [{
        "id": "exp-1", "_bullet_budget": 1,
        "bullets": [
            {"id": "ev-first", "text": "Prepared weekly reports."},
            {"id": "ev-relevant", "text": "Coordinated customer interviews."},
        ],
    }]}

    compact, _ = cv_generator_module._build_compact_writer_section_records(profile)

    assert compact[0]["bullets"] == [
        {"text": "Prepared weekly reports.", "evidence_ids": ["ev-first"]}
    ]
    assert compact[0]["available_bullets"] == [
        {"text": "Prepared weekly reports.", "evidence_ids": ["ev-first"]},
        {"text": "Coordinated customer interviews.", "evidence_ids": ["ev-relevant"]},
    ]

def test_writer_can_select_only_authorized_project_tags_certificate_focus_and_skills() -> None:
    profile = {
        "name": "Test Candidate",
        "projects": [{"id": "proj-1", "name": "Insights", "technology_tags": ["customer analytics", "SQL", "AI-Assisted"]}],
        "certifications": [{"id": "cert-1", "name": "Analytics Certificate", "focus_topics": ["SQL", "Business Analytics"]}],
        "skills": [{"name": "SQL"}, {"name": "Python"}],
    }
    plan = {
        "schema_version": "cv_content_plan_v1",
        "section_policy": {},
        "records_selected_for_render": {
            "projects": profile["projects"],
            "certifications": profile["certifications"],
            "skills": profile["skills"],
        },
    }
    normalized = cv_generator_module._normalize_structured_cv(
        {"sections": {
            "summary": {"text": "Analytics professional."},
            "projects": [{"record_id": "proj-1", "selected_tags": ["SQL", "unsupported tag"]}],
            "certifications": [{"record_id": "cert-1", "selected_focus_topics": ["Business Analytics", "invented topic"]}],
            "skills": {"selected_skills": ["SQL", "invented skill"]},
        }},
        jd={"title": "Data Analyst"}, evidence=[], profile=profile,
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong", content_plan=plan,
    )

    assert normalized["sections"]["projects"][0]["context"] == "SQL"
    assert normalized["sections"]["certifications"][0]["focus_topics"] == ["Business Analytics"]
    assert normalized["sections"]["skills"] == {"groups": [{"label": "Programming", "items": ["SQL"]}]}
    assert "_available_tags" not in normalized["sections"]["projects"][0]
    assert "_available_focus_topics" not in normalized["sections"]["certifications"][0]

def test_project_tag_display_capitalizes_unknown_descriptive_labels_only() -> None:
    canonical, display = cv_generator_module._normalize_project_technology_tags(
        ["customer analytics", "sqlite", "AI-Assisted", "customTool"]
    )

    assert canonical == ["customer analytics", "sqlite", "AI-Assisted", "customTool"]
    assert display[:3] == ["Customer Analytics", "SQLite", "AI-Assisted"]


def test_certificate_focus_selection_resolves_against_complete_inventory() -> None:
    topics = [f"Topic {index}" for index in range(1, 9)]
    profile = {"certifications": [{"id": "cert-1", "name": "Data Certificate", "focus_topics": topics}]}
    plan = {"schema_version": "cv_content_plan_v1", "section_policy": {},
            "records_selected_for_render": {"certifications": profile["certifications"]}}

    normalized = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Data analyst."}, "certifications": [
            {"record_id": "cert-1", "selected_focus_topics": ["Topic 8"]},
        ]}},
        jd={"title": "Data Analyst"}, evidence=[], profile=profile,
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong", content_plan=plan,
    )

    assert normalized["sections"]["certifications"][0]["focus_topics"] == ["Topic 8"]


def test_certificate_focus_validator_accepts_authorized_subset() -> None:
    topics = [f"Topic {index}" for index in range(1, 9)]
    document = build_empty_structured_cv(
        jd={"title": "Analyst"}, profile={"name": "Test Candidate"},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    document.update({"job_id": "job-1", "profile_revision": "profile-1", "score_status": "valid",
                     "handoff": {"handoff_fingerprint": "focus-subset"}})
    document["sections"]["summary"] = {"text": "Grounded data analyst."}
    document["sections"]["certifications"] = [{"canonical_record_id": "cert-1", "name": "Data Certificate",
                                                  "focus_topics": ["Topic 8", "Topic 3"]}]
    rendered = serialize_mycvs_v1(document)

    result = validate_mycvs_v1_markdown(rendered, content_plan={
        "records_selected_for_render": {"certifications": [{"id": "cert-1", "name": "Data Certificate",
                                                                  "focus_topics": topics}]}
    })

    assert result["valid"] is True


def test_certificate_focus_validator_allows_explicit_empty_selection() -> None:
    document = build_empty_structured_cv(
        jd={"title": "Analyst"}, profile={"name": "Test Candidate"},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
    )
    document.update({"job_id": "job-1", "profile_revision": "profile-1", "score_status": "valid",
                     "handoff": {"handoff_fingerprint": "focus-empty"}})
    document["sections"]["summary"] = {"text": "Grounded analyst."}
    document["sections"]["certifications"] = [{"canonical_record_id": "cert-1", "name": "Data Certificate",
                                                  "focus_topics": []}]
    rendered = serialize_mycvs_v1(document)

    result = validate_mycvs_v1_markdown(rendered, content_plan={
        "records_selected_for_render": {"certifications": [{"id": "cert-1", "name": "Data Certificate",
                                                                  "focus_topics": ["SQL", "Analytics"]}]}
    })

    assert "Focus:" not in rendered
    assert result["valid"] is True


def test_writer_skill_selection_resolves_canonical_identity_before_localized_display() -> None:
    profile = {"skills": [{"name": "Data Analysis"}, {"name": "SQL"}]}
    plan = {"schema_version": "cv_content_plan_v1", "section_policy": {},
            "records_selected_for_render": {"skills": profile["skills"]}}
    config = {"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}, "composition": {
        "skills": {"skill_presentation": {"data analysis": {"label": "Datenanalyse"}}}
    }}}
    normalized = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Analyst."}, "skills": {"selected_skills": ["Data Analysis"]}}},
        jd={"title": "Analyst"}, evidence=[], profile=profile, config=config,
        fit_classification="strong", content_plan=plan,
    )

    assert normalized["sections"]["skills"]["groups"] == [
        {"label": "Business / Domain Knowledge", "items": ["Datenanalyse"]}
    ]


def test_writer_can_select_authorized_skill_beyond_composition_display_ceiling() -> None:
    profile = {"skills": [{"name": f"Capability {index}"} for index in range(13)]}
    plan = {"schema_version": "cv_content_plan_v1", "section_policy": {},
            "records_selected_for_render": {"skills": profile["skills"]}}
    normalized = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Analyst."},
                      "skills": {"selected_skills": ["Capability 12"]}}},
        jd={"title": "Analyst"}, evidence=[], profile=profile,
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"},
                        "composition": {"skills": {"max_items": 12}}}},
        fit_classification="strong", content_plan=plan,
    )

    assert normalized["sections"]["skills"]["groups"] == [
        {"label": "Business / Domain Knowledge", "items": ["Capability 12"]}
    ]


def test_writer_can_intentionally_omit_all_authorized_skills() -> None:
    profile = {"skills": [{"name": "Data Analysis"}, {"name": "SQL"}]}
    plan = {"schema_version": "cv_content_plan_v1", "section_policy": {},
            "records_selected_for_render": {"skills": profile["skills"]}}
    normalized = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Analyst."}, "skills": {"selected_skills": []}}},
        jd={"title": "Analyst"}, evidence=[], profile=profile,
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong", content_plan=plan,
    )

    assert normalized["sections"]["skills"] == {"groups": []}


def test_writer_skill_order_survives_canonical_grouping() -> None:
    profile = {"skills": [{"name": "SQL"}, {"name": "Python"}]}
    plan = {"schema_version": "cv_content_plan_v1", "section_policy": {},
            "records_selected_for_render": {"skills": profile["skills"]}}
    normalized = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Analyst."}, "skills": {"selected_skills": ["Python", "SQL"]}}},
        jd={"title": "Analyst"}, evidence=[], profile=profile,
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong", content_plan=plan,
    )

    assert normalized["sections"]["skills"]["groups"][0]["items"] == ["Python", "SQL"]


def test_language_proficiency_requirement_does_not_override_primary_jd_language() -> None:
    resolved = cv_generator_module._resolve_cv_language({
        "description": "Wir suchen erfahrene Analysten mit Kenntnissen in Datenanalyse und Berichterstattung. You must be fluent in English for stakeholder communication."
    }, {"cv": {}})

    assert cv_generator_module._cv_language_label(resolved) == "German"


def test_certificate_focus_empty_writer_selection_recovers_relevant_topics() -> None:
    topics = [f"Topic {index}" for index in range(1, 9)]
    certificates = [{"id": "cert-empty", "name": "Data Certificate", "focus_topics": topics}]
    result = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Data analyst."}, "certifications": [
            {"record_id": "cert-empty", "selected_focus_topics": []},
        ]}},
        jd={"title": "Data Analyst"}, evidence=[], profile={"certifications": certificates},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong", content_plan={"schema_version": "cv_content_plan_v1", "section_policy": {},
            "records_selected_for_render": {"certifications": certificates}},
    )

    assert result["sections"]["certifications"][0]["focus_topics"] == topics[:6]


def test_certificate_focus_unusable_selection_recovers_topics_without_invention() -> None:
    topics = ["SQL", "Analytics"]
    certificates = [{"id": "cert-valid", "name": "Data Certificate", "focus_topics": topics},
                    {"id": "cert-empty", "name": "General Certificate", "focus_topics": []}]
    result = _normalize_structured_cv(
        {"sections": {"summary": {"text": "Data analyst."}, "certifications": [
            {"record_id": "cert-valid", "selected_focus_topics": ["invented topic"]},
            {"record_id": "cert-empty", "selected_focus_topics": ["invented topic"]},
        ]}},
        jd={"title": "Data Analyst"}, evidence=[], profile={"certifications": certificates},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong", content_plan={"schema_version": "cv_content_plan_v1", "section_policy": {},
            "records_selected_for_render": {"certifications": certificates}},
    )

    projected = result["sections"]["certifications"]
    assert projected[0]["focus_topics"] == topics
    assert projected[1]["focus_topics"] == []
    assert "missing_curriculum_evidence:certifications:cert-empty" in result["projection_diagnostics"]


def test_foreign_business_value_does_not_reenter_project_overview_fallback() -> None:
    project = {"id": "proj-lang", "name": "Forecasting", "business_value": "Reduced review time for the sales team."}
    result = _normalize_structured_cv(
        {"sections": {"projects": [{
            "record_id": "proj-lang",
            "overview": "Reduced review time for the sales team.",
        }]}},
        jd={"requested_cv_language": "German", "title": "Analyst"}, evidence=[], profile={"projects": [project]},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong", content_plan={"schema_version": "cv_content_plan_v1", "section_policy": {},
            "records_selected_for_render": {"projects": [project]}},
    )

    assert result["sections"]["projects"][0].get("overview") is None
    assert "foreign_language_content:projects:proj-lang:business_value" in result["projection_diagnostics"]

def test_project_overview_fallback_uses_localized_business_value() -> None:
    project = {
        "id": "proj-lang",
        "name": "Forecasting",
        "overview": "Reduced review time for the sales team.",
        "business_value": "Verbesserte Effizienz und Qualität für das Team.",
    }
    result = _normalize_structured_cv(
        {"sections": {"projects": [{"record_id": "proj-lang"}]}},
        jd={"requested_cv_language": "German", "title": "Analyst"},
        evidence=[],
        profile={"projects": [project]},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
        content_plan={
            "schema_version": "cv_content_plan_v1",
            "section_policy": {},
            "records_selected_for_render": {"projects": [project]},
        },
    )

    assert result["sections"]["projects"][0]["overview"] == project["business_value"]
    assert "foreign_language_content:projects:proj-lang:overview" in result["projection_diagnostics"]

def test_production_composition_recovers_localized_experience_bullet() -> None:
    experience = {
        "id": "exp-lang",
        "role": "Analyst",
        "company": "Example",
        "bullets": [
            {"id": "ev-de", "text": "Erstellte Datenmodelle für das Vertriebsteam."},
            {"id": "ev-en", "text": "Built data models for the sales team."},
        ],
    }
    result = _normalize_structured_cv(
        {"sections": {"experience": [{
            "record_id": "exp-lang",
            "bullets": [{"text": "Built data models for the sales team.", "evidence_ids": ["ev-en"]}],
        }]}},
        jd={"requested_cv_language": "German", "title": "Analyst"},
        evidence=[],
        profile={"name": "Test Candidate", "experiences": [experience]},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong",
        content_plan={
            "schema_version": "cv_content_plan_v1",
            "section_policy": {},
            "records_selected_for_render": {"experience": [experience]},
        },
    )

    assert result["sections"]["experience"][0]["bullets"] == [
        "Erstellte Datenmodelle für das Vertriebsteam."
    ]


def test_matched_record_recovers_localized_bullet_after_filter_empties_projection() -> None:
    source_en = "Built data models for the sales team."
    source_de = "Erstellte Datenmodelle f\u00fcr das Vertriebsteam."
    canonical = [{
        "canonical_record_id": "exp-lang-budget",
        "role": "Analyst",
        "evidence_ids": ["ev-en"],
        "bullets": [source_en],
        "_available_bullets": [
            {"text": source_en, "evidence_ids": ["ev-en"]},
            {"text": source_de, "evidence_ids": ["ev-de"]},
        ],
        "_bullet_evidence": {source_en: ["ev-en"]},
    }]

    merged = _merge_canonical_section_records(
        [{"record_id": "exp-lang-budget", "bullets": [
            {"text": source_en, "evidence_ids": ["ev-en"]},
        ]}],
        canonical,
        output_language="German",
        section_key="experience",
    )

    assert merged[0]["bullets"] == [source_de]
    assert merged[0]["_bullet_evidence"] == {source_de: ["ev-de"]}


def test_certificate_without_curriculum_diagnosed_without_writer_selection() -> None:
    certificates = [{"id": "cert-empty", "name": "General Certificate", "focus_topics": []}]
    result = _normalize_structured_cv(
        {"sections": {"certifications": [{"record_id": "cert-empty"}]}},
        jd={"title": "Analyst"}, evidence=[], profile={"certifications": certificates},
        config={"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}},
        fit_classification="strong", content_plan={"schema_version": "cv_content_plan_v1", "section_policy": {},
            "records_selected_for_render": {"certifications": certificates}},
    )

    assert result["sections"]["certifications"][0]["focus_topics"] == []
    assert "missing_curriculum_evidence:certifications:cert-empty" in result["projection_diagnostics"]


def test_case_variant_duplicate_linked_bullets_merge_without_losing_evidence() -> None:
    source = "Built ZephyrCRM pipelines for 44 regions."
    canonical = [{
        "canonical_record_id": "exp-dup", "role": "Analyst",
        "_available_bullets": [{"text": source, "evidence_ids": ["ev-source"]}],
        "_bullet_evidence": {source: ["ev-source"]}, "bullets": [source],
    }]

    diagnostics: list[str] = []
    merged = _merge_canonical_section_records(
        [{"record_id": "exp-dup", "bullets": [
            {"text": source, "evidence_ids": ["ev-source", "unknown"]},
            {"text": source.upper(), "evidence_ids": ["ev-source"]},
        ]}], canonical, diagnostics=diagnostics, section_key="experience",
    )

    assert merged[0]["bullets"] == [source]
    assert merged[0]["_bullet_evidence"] == {source: ["ev-source"]}
    assert diagnostics == ["unresolved_evidence_refs:experience:exp-dup:bullets"]


def test_unmatched_record_recovers_authorized_bullet_in_output_language() -> None:
    source = "Erstellte Datenmodelle f\u00fcr das Vertriebsteam."
    canonical = [{
        "canonical_record_id": "exp-lang", "role": "Analyst",
        "bullets": ["Built data models for the sales team."],
        "_available_bullets": [{"text": source, "evidence_ids": ["ev-de"]}],
        "_bullet_evidence": {source: ["ev-de"]},
    }]
    diagnostics: list[str] = []

    merged = _merge_canonical_section_records(
        [{"record_id": "unmatched", "bullets": []}], canonical,
        output_language="German", diagnostics=diagnostics, section_key="experience",
    )

    assert merged[0]["bullets"] == [source]
    assert merged[0]["_bullet_evidence"] == {source: ["ev-de"]}
    assert "foreign_language_content:experience:exp-lang:bullets" in diagnostics


def test_bullet_fallback_preserves_authoritative_source_casing() -> None:
    source = "Built ZephyrCRM pipelines for 44 regions."
    canonical = [{
        "canonical_record_id": "exp-casing", "role": "Analyst",
        "_available_bullets": [{"text": source, "evidence_ids": ["ev-source"]}],
        "_bullet_evidence": {source.casefold(): ["ev-source"]},
        "bullets": [source],
    }]

    merged = _merge_canonical_section_records(
        [{"record_id": "exp-casing", "bullets": [
            {"text": "Managed 500 regions.", "evidence_ids": ["ev-source"]},
        ]}], canonical, section_key="experience",
    )

    assert merged[0]["bullets"] == [source]


def test_bullet_fallback_uses_writer_evidence_reference_order() -> None:
    first = "Led ArgoDB migration for 20 teams."
    second = "Built ZephyrCRM pipelines for 44 regions."
    canonical = [{
        "canonical_record_id": "exp-order", "role": "Analyst",
        "_available_bullets": [
            {"text": second, "evidence_ids": ["ev-second"]},
            {"text": first, "evidence_ids": ["ev-first"]},
        ],
        "_bullet_evidence": {second.casefold(): ["ev-second"], first.casefold(): ["ev-first"]},
        "bullets": [second, first],
    }]

    merged = _merge_canonical_section_records(
        [{"record_id": "exp-order", "bullets": [
            {"text": "Built ZephyrCRM pipelines for 500 regions.", "evidence_ids": ["ev-first", "ev-second"]},
        ]}], canonical, section_key="experience",
    )

    assert merged[0]["bullets"] == [first]
    assert merged[0]["_bullet_evidence"] == {first: ["ev-first"]}



def test_markdown_pdf_visibility_uses_symmetric_camelcase_and_alternate_order():
    from fitcv.cv_generator import _validate_markdown_rendered_pdf_content
    expected = "LONG DANG\nFitCV Evidence-Grounded Job Matching and Tailored CVs\nDataCamp BigQuery PowerPoint\nIntegrated sales data to assess performance."
    interleaved = "LO N G DA N G\nFitCV Evidence-Grounded Job Data analysis Matching and Tailored CVs\nDataCamp BigQuery PowerPoint\nIntegrated sales data to assess performance."
    stream_order = "LO N G DA N G\nFitCV Evidence-Grounded Job\nMatching and Tailored CVs\nData analysis\nDataCamp BigQuery PowerPoint\nIntegrated sales data to assess performance."
    bad = _validate_markdown_rendered_pdf_content(interleaved, expected)
    assert bad["expected_text_status"] == "fail"
    fixed = _validate_markdown_rendered_pdf_content(interleaved, expected, alternate_extracted_text=stream_order)
    assert fixed["expected_text_status"] == "pass"
    assert fixed["record_visibility_status"] == "pass"
    missing = "Integrated sales data to assess performance."
    failed = _validate_markdown_rendered_pdf_content(interleaved.replace(missing, ""), expected,
                                                     alternate_extracted_text=stream_order.replace(missing, ""))
    assert failed["status"] == "fail"
    assert any("sales data" in error for error in failed["expected_text_errors"])
