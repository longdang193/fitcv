"""Native rendered-artifact acceptance checks for representative CVs."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import re
import shutil
import subprocess
import types
from pathlib import Path
from typing import Any

import pytest

from fitcv.agentic_cv_generation import build_cv_content_plan
from fitcv.cv_generator import (
    build_empty_structured_cv,
    render_cv_markdown,
    render_cv_native_acceptance,
    _validate_pdf_against_reference,
    _validate_markdown_rendered_pdf_content,
    _validate_rendered_pdf_content,
    serialize_mycvs_v1,
    validate_mycvs_v1_markdown,
    _canonical_profile_sections,
    _normalize_project_technology_tags,
)
from fitcv.pipeline import _is_persistable_cv_generation_result
from fitcv_cp.run_artifact_contracts import accepted_cv_artifact_event_v1


CONFIG = {"cv": {"preset": "europass"}}
pytestmark = pytest.mark.render_acceptance

def test_project_tags_are_atomic_bounded_and_project_description_survives() -> None:
    evidence, selected = _normalize_project_technology_tags(
        ["Capabilities: automation", "Methods: CI/CD", "Domains: finance", "Technologies: SQL", "SQL"]
    )
    assert evidence == ["Capabilities: automation", "Methods: CI/CD", "Domains: finance", "Technologies: SQL", "SQL"]
    assert selected == ["Automation", "CI/CD", "Finance"]

    sections = _canonical_profile_sections(
        {"projects": [{"id": "p1", "name": "Project", "description": "Built finance automation.",
                       "capability_tags": ["automation"], "method_tags": ["CI/CD"],
                       "domain_tags": ["finance"], "technology_tags": ["SQL"]}]},
        config=CONFIG,
    )
    assert sections["projects"][0]["overview"] == "Built finance automation."
    assert sections["projects"][0]["context"] == "Automation · CI/CD · Finance"


def _build_fixture(*, experience_count: int, bullets_per_experience: int, include_optional: bool) -> dict[str, Any]:
    document = build_empty_structured_cv(
        jd={"title": "Senior Data Analyst"},
        profile={"name": "Test Candidate"},
        config=CONFIG,
        fit_classification="strong",
    )
    sections = document["sections"]
    sections["header"].update(
        {
            "name": "Test Candidate",
            "title": "Senior Data Analyst",
            "location": None,
            "contact": {"email": None, "phone": None, "linkedin": None},
        }
    )
    sections["summary"] = {"text": "Experienced analyst delivering decision-grade reporting and automation."}
    sections["skills"] = {
        "groups": [{"label": "Programming", "items": ["SQL", "Python", "Power BI", "BigQuery"]}]
    }
    sections["experience"] = [
        {
            "role": f"Data Analyst {index}",
            "company": f"Company {index}",
            "start": "2020",
            "end": "2025",
            "location": None,
            "bullets": [
                f"Built SQL reporting workflows with Power BI and measurable outcome {index}.",
                f"Automated Python data quality checks and reduced manual work {index}.",
            ][:bullets_per_experience],
        }
        for index in range(experience_count)
    ]
    sections["education"] = [
        {
            "degree": "MSc Data Science",
            "institution": "University of Berlin",
            "field": "Computer Science",
            "start": "2018",
            "end": "2020",
        }
    ]
    if include_optional:
        sections["certifications"] = [
            {"name": "Cloud Data Engineer", "issuer": "Example Institute", "year": "2024"}
        ]
        sections["projects"] = [
            {
                "name": "Analytics Platform",
                "context": "Internal platform.",
                "bullets": ["Improved reporting reliability.", "Reduced manual work."],
            }
        ]
        sections["languages"] = [
            {"name": "English", "level": "C1"},
            {"name": "German", "level": "B2"},
        ]
    return document


def _render_pdf(markdown: str, output_dir: Path, name: str) -> tuple[Path, str]:
    required_tools = ["pandoc", "xelatex", "pdfinfo", "pdftotext"]
    missing_tools = [tool for tool in required_tools if shutil.which(tool) is None]
    if missing_tools:
        pytest.fail(f"native PDF acceptance tools missing: {', '.join(missing_tools)}")

    markdown_path = output_dir / f"{name}.md"
    pdf_path = output_dir / f"{name}.pdf"
    markdown_path.write_text(markdown, encoding="utf-8", newline="\n")
    subprocess.run(
        ["pandoc", str(markdown_path), "-o", str(pdf_path), "--pdf-engine=xelatex"],
        check=True,
        capture_output=True,
        text=True,
    )
    page_info = subprocess.run(["pdfinfo", str(pdf_path)], check=True, capture_output=True, text=True).stdout
    page_count = int(re.search(r"^Pages:\s+(\d+)$", page_info, re.MULTILINE).group(1))
    extracted_text = subprocess.run(
        ["pdftotext", str(pdf_path), "-"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return pdf_path, extracted_text


@pytest.mark.parametrize(
    ("name", "experience_count", "bullets_per_experience", "include_optional"),
    [
        ("compact", 1, 2, True),
        ("education-skills", 2, 3, True),
        ("long-experience", 3, 2, False),
    ],
)
def test_representative_cv_artifacts_fit_one_page_and_retain_protected_requirements(
    tmp_path: Path,
    name: str,
    experience_count: int,
    bullets_per_experience: int,
    include_optional: bool,
) -> None:
    markdown = render_cv_markdown(
        _build_fixture(
            experience_count=experience_count,
            bullets_per_experience=bullets_per_experience,
            include_optional=include_optional,
        ),
        CONFIG,
    )
    pdf_path, extracted_text = _render_pdf(markdown, tmp_path, name)

    assert int(
        re.search(
            r"^Pages:\s+(\d+)$",
            subprocess.run(["pdfinfo", str(pdf_path)], check=True, capture_output=True, text=True).stdout,
            re.MULTILINE,
        ).group(1)
    ) == 1
    for marker in (
        "Test Candidate",
        "Summary",
        "Experience",
        "Education",
        "Skills",
        "SQL",
        "Python",
        "Power BI",
    ):
        assert marker in extracted_text
    assert re.fullmatch(r"[0-9a-f]{64}", hashlib.sha256(pdf_path.read_bytes()).hexdigest())


def test_dense_skill_list_fits_one_page(tmp_path: Path) -> None:
    document = _build_fixture(experience_count=2, bullets_per_experience=2, include_optional=True)
    document["sections"]["skills"] = {
        "groups": [
            {
                "label": "Programming",
                "items": [f"Skill {index}" for index in range(32)],
            }
        ]
    }

    pdf_path, _ = _render_pdf(render_cv_markdown(document, CONFIG), tmp_path, "dense-skills")

    page_info = subprocess.run(["pdfinfo", str(pdf_path)], check=True, capture_output=True, text=True).stdout
    assert int(re.search(r"^Pages:\s+(\d+)$", page_info, re.MULTILINE).group(1)) == 1



def _bbox_xml(*headings: str) -> str:
    lines = ['Candidate', *headings]
    xml_lines = []
    for index, text in enumerate(lines):
        y = 20 + index * 20
        x_min, x_max = (247.5, 347.5) if index == 0 else (100, 200)
        xml_lines.append(
            f'<line xMin="{x_min}" yMin="{y}" xMax="{x_max}" yMax="{y + 10}">'
            f'<word xMin="{x_min}" yMin="{y}" xMax="{x_max}" yMax="{y + 10}">{text}</word>'
            '</line>'
        )
    return (
        '<doc><page width="594.96" height="841.92"><flow>'
        + ''.join(xml_lines)
        + '</flow></page></doc>'
    )


def _structured_bbox_xml(*, bullet_x: float = 33.2, wrap_variant: bool = False) -> str:
    rows = [
        ("Candidate", 247.5, 347.5, 20),
        ("Summary", 18.7, 72.2, 40),
        ("Education", 18.7, 75.0, 60),
        ("Project title", 26.5, 140.0, 80),
        ("Bullet text", bullet_x, 180.0, 100),
        ("University", 270.0, 340.0, 120),
        ("2024 - Present", 507.5, 577.0, 120),
        ("Experience", 18.7, 81.5, 140),
        ("Projects", 18.7, 64.8, 160),
        ("Certificates", 18.7, 84.8, 180),
        ("Skills", 18.7, 48.3, 200),
    ]
    xml_lines = []
    for text, x_min, x_max, y in rows:
        if wrap_variant and text == "Bullet text":
            word_starts = (x_min, x_min + 70.0, x_min + 122.0)
            words = (
                f'<word xMin="{word_starts[0]}" yMin="{y}" xMax="{word_starts[0] + 20}" yMax="{y + 10}">Bullet</word>'
                f'<word xMin="{word_starts[1]}" yMin="{y}" xMax="{word_starts[1] + 20}" yMax="{y + 10}">text</word>'
            )
        else:
            words = f'<word xMin="{x_min}" yMin="{y}" xMax="{x_max}" yMax="{y + 10}">{text}</word>'
        xml_lines.append(
            f'<line xMin="{x_min}" yMin="{y}" xMax="{x_max}" yMax="{y + 10}">{words}</line>'
        )
    return (
        '<doc><page width="594.96" height="841.92"><flow>'
        + "".join(xml_lines)
        + "</flow></page></doc>"
    )


def test_pdf_reference_validation_accepts_matching_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = tmp_path / "candidate.pdf"
    reference = tmp_path / "reference.pdf"
    candidate.write_bytes(b"candidate")
    reference.write_bytes(b"reference")
    headings = ("Summary", "Education", "Experience", "Projects", "Certificates", "Skills")
    bbox = _bbox_xml(*headings)

    def fake_run(command, **kwargs):
        if command[0] == "pdfinfo":
            return types.SimpleNamespace(
                stdout="Pages: 1\nPage size: 594.96 x 841.92 pts (A4)\nPage rot: 0\n"
            )
        if command[0] == "pdffonts":
            return types.SimpleNamespace(
                stdout=(
                    "name type encoding emb sub uni object ID\n"
                    "AAAAAA+Inter-SemiBold CID TrueType Identity-H yes yes yes 4 0\n"
                    "BAAAAA+Inter-Regular CID TrueType Identity-H yes yes yes 6 0\n"
                )
            )
        if command[0] == "pdftotext":
            return types.SimpleNamespace(stdout=bbox)
        raise AssertionError(command)

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = _validate_pdf_against_reference(
        candidate,
        reference,
        candidate_page_info="Pages: 1\nPage size: 594.96 x 841.92 pts (A4)\nPage rot: 0\n",
        work_dir=tmp_path,
    )

    assert result["status"] == "pass"
    assert result["errors"] == []
    assert result["metrics"]["candidate_sections"] == list(headings)


def test_pdf_reference_validation_rejects_heading_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = tmp_path / "candidate.pdf"
    reference = tmp_path / "reference.pdf"
    candidate.write_bytes(b"candidate")
    reference.write_bytes(b"reference")
    headings = ("Summary", "Experience", "Education", "Projects", "Certificates", "Skills")
    reference_bbox = _bbox_xml("Summary", "Education", "Experience", "Projects", "Certificates", "Skills")
    candidate_bbox = _bbox_xml(*headings)

    def fake_run(command, **kwargs):
        if command[0] == "pdfinfo":
            return types.SimpleNamespace(
                stdout="Pages: 1\nPage size: 594.96 x 841.92 pts (A4)\nPage rot: 0\n"
            )
        if command[0] == "pdffonts":
            return types.SimpleNamespace(
                stdout=(
                    "name type encoding emb sub uni object ID\n"
                    "AAAAAA+Inter-SemiBold CID TrueType Identity-H yes yes yes 4 0\n"
                    "BAAAAA+Inter-Regular CID TrueType Identity-H yes yes yes 6 0\n"
                )
            )
        if command[0] == "pdftotext":
            return types.SimpleNamespace(stdout=candidate_bbox if str(candidate) in command else reference_bbox)
        raise AssertionError(command)

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = _validate_pdf_against_reference(
        candidate,
        reference,
        candidate_page_info="Pages: 1\nPage size: 594.96 x 841.92 pts (A4)\nPage rot: 0\n",
        work_dir=tmp_path,
    )

    assert result["status"] == "fail"
    assert "rendered PDF section headings are out of order" in result["errors"]


def test_render_visibility_accepts_letter_spaced_pdf_extraction() -> None:
    document = _build_fixture(experience_count=1, bullets_per_experience=2, include_optional=True)

    result = _validate_rendered_pdf_content(
        "Te s t C a n d i d a t e\nSummary\nEducation\nExperience\nProjects\nCertificates\nSkills\n"
        "MSc\nData\nScience\nData\nAnalyst 0\nAnalytics\nPlatform\nCloud\nData\nEngineer\nSQL\n",
        document,
    )

    assert result["status"] == "pass"
    assert result["expected_text_errors"] == []
    assert result["record_visibility_errors"] == []


def test_render_visibility_accepts_replacement_character_for_unicode_dash() -> None:
    document = _build_fixture(experience_count=1, bullets_per_experience=2, include_optional=True)
    document["sections"]["projects"][0]["name"] = "FitCV — Evidence-Grounded Job Matching and Tailored CVs"

    result = _validate_rendered_pdf_content(
        "Test Candidate\nFitCV � Evidence-Grounded Job Matching and Tailored CVs\n"
        "Summary\nEducation\nExperience\nProjects\nCertificates\nSkills\n"
        "MSc Data Science\nData Analyst 0\nAnalytics Platform\nCloud Data Engineer\nSQL\n",
        document,
    )

    assert result["status"] == "pass"
    assert result["expected_text_errors"] == []
    assert result["record_visibility_errors"] == []


def test_pdf_reference_validation_allows_missing_optional_anchor_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = tmp_path / "candidate.pdf"
    reference = tmp_path / "reference.pdf"
    candidate.write_bytes(b"candidate")
    reference.write_bytes(b"reference")
    reference_bbox = _structured_bbox_xml()
    candidate_bbox = _structured_bbox_xml().replace(
        '<line xMin="26.5" yMin="80" xMax="140.0" yMax="90"><word xMin="26.5" yMin="80" xMax="140.0" yMax="90">Project title</word></line>',
        '<line xMin="18.7" yMin="80" xMax="140.0" yMax="90"><word xMin="18.7" yMin="80" xMax="140.0" yMax="90">Project title</word></line>',
    )

    def fake_run(command, **kwargs):
        if command[0] == "pdfinfo":
            return types.SimpleNamespace(
                stdout="Pages: 1\nPage size: 594.96 x 841.92 pts (A4)\nPage rot: 0\n"
            )
        if command[0] == "pdffonts":
            return types.SimpleNamespace(
                stdout=(
                    "name type encoding sub uni object ID\n"
                    "AAAAAA+Inter-SemiBold CID TrueType Identity-H yes yes 4 0\n"
                    "BAAAAA+Inter-Regular CID TrueType Identity-H yes yes 6 0\n"
                )
            )
        if command[0] == "pdftotext":
            return types.SimpleNamespace(stdout=candidate_bbox if str(candidate) in command else reference_bbox)
        raise AssertionError(command)

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = _validate_pdf_against_reference(
        candidate,
        reference,
        candidate_page_info="Pages: 1\nPage size: 594.96 x 841.92 pts (A4)\nPage rot: 0\n",
        work_dir=tmp_path,
    )

    assert result["status"] == "pass"
    assert result["errors"] == []

def test_pdf_reference_validation_ignores_candidate_specific_word_wrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = tmp_path / "candidate.pdf"
    reference = tmp_path / "reference.pdf"
    candidate.write_bytes(b"candidate")
    reference.write_bytes(b"reference")
    reference_bbox = _structured_bbox_xml()
    candidate_bbox = _structured_bbox_xml(wrap_variant=True)

    def fake_run(command, **kwargs):
        if command[0] == "pdfinfo":
            return types.SimpleNamespace(
                stdout="Pages: 1\nPage size: 594.96 x 841.92 pts (A4)\nPage rot: 0\n"
            )
        if command[0] == "pdffonts":
            return types.SimpleNamespace(
                stdout=(
                    "name type encoding emb sub uni object ID\n"
                    "AAAAAA+Inter-SemiBold CID TrueType Identity-H yes yes yes 4 0\n"
                    "BAAAAA+Inter-Regular CID TrueType Identity-H yes yes yes 6 0\n"
                )
            )
        if command[0] == "pdftotext":
            return types.SimpleNamespace(stdout=candidate_bbox if str(candidate) in command else reference_bbox)
        raise AssertionError(command)

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = _validate_pdf_against_reference(
        candidate,
        reference,
        candidate_page_info="Pages: 1\nPage size: 594.96 x 841.92 pts (A4)\nPage rot: 0\n",
        work_dir=tmp_path,
    )

    assert result["status"] == "pass"
    assert result["errors"] == []


def test_pdf_reference_validation_rejects_shifted_structural_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = tmp_path / "candidate.pdf"
    reference = tmp_path / "reference.pdf"
    candidate.write_bytes(b"candidate")
    reference.write_bytes(b"reference")
    reference_bbox = _structured_bbox_xml()
    candidate_bbox = _structured_bbox_xml(bullet_x=52.0)

    def fake_run(command, **kwargs):
        if command[0] == "pdfinfo":
            return types.SimpleNamespace(
                stdout="Pages: 1\nPage size: 594.96 x 841.92 pts (A4)\nPage rot: 0\n"
            )
        if command[0] == "pdffonts":
            return types.SimpleNamespace(
                stdout=(
                    "name type encoding emb sub uni object ID\n"
                    "AAAAAA+Inter-SemiBold CID TrueType Identity-H yes yes yes 4 0\n"
                    "BAAAAA+Inter-Regular CID TrueType Identity-H yes yes yes 6 0\n"
                )
            )
        if command[0] == "pdftotext":
            return types.SimpleNamespace(stdout=candidate_bbox if str(candidate) in command else reference_bbox)
        raise AssertionError(command)

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = _validate_pdf_against_reference(
        candidate,
        reference,
        candidate_page_info="Pages: 1\nPage size: 594.96 x 841.92 pts (A4)\nPage rot: 0\n",
        work_dir=tmp_path,
    )

    assert result["status"] == "fail"
    assert "rendered PDF column or bullet alignment differs from the reference" in result["errors"]


def test_invalid_mycvs_markdown_stops_before_pdf_conversion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        raise AssertionError("converter must not run for invalid Markdown")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    with pytest.raises(ValueError, match="mycvs_v1 validation failed"):
        render_cv_native_acceptance(
            "---\n---\n\n# Candidate\n",
            {"cv": {"renderer": {"strategy": "mycvs_v1"}}},
            output_dir=tmp_path,
        )
    assert calls == []


def test_markdown_native_mycvs_render_skips_structured_markdown_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda _tool: None)
    markdown = "# Candidate\n\n## Summary\nGrounded content.\n"

    result = render_cv_native_acceptance(
        markdown,
        {"cv": {"renderer": {"strategy": "mycvs_v1"}}},
        output_dir=tmp_path,
        markdown_native=True,
    )

    assert result["render_status"] == "render_unavailable"
    assert result["markdown_validation_status"] == "not_applicable"
    assert Path(result["artifact_markdown_path"]).read_text(encoding="utf-8") == markdown
    assert result["content_sha256"] == hashlib.sha256(markdown.encode("utf-8")).hexdigest()

def test_render_acceptance_rejects_pdf_missing_expected_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")
    document = _build_fixture(experience_count=1, bullets_per_experience=2, include_optional=True)

    def fake_run(command, **kwargs):
        if command[0] == "pandoc":
            output_path = Path(command[command.index("-o") + 1])
            output_path.write_bytes(b"fake-pdf")
            return types.SimpleNamespace(stdout="")
        if command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 1\n")
        if command[0] == "pdftotext":
            return types.SimpleNamespace(stdout="Summary\nExperience\n")
        return types.SimpleNamespace(stdout="")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = render_cv_native_acceptance(document, CONFIG, output_dir=tmp_path)

    assert result["render_status"] == "pass"
    assert result["expected_text_status"] == "fail"
    assert result["record_visibility_status"] == "fail"
    assert any("Test Candidate" in error for error in result["expected_text_errors"])


def test_markdown_native_render_proof_checks_visible_source_text() -> None:
    pandoc_text = "Candidate\nSummary\nBuilt reliable data pipelines.\nSQL\n"

    visible = _validate_markdown_rendered_pdf_content(
        "Candidate\nSummary\nBuilt reliable data pipelines.\nSQL\n", pandoc_text
    )
    missing = _validate_markdown_rendered_pdf_content(
        "Candidate\nSummary\nBuilt reliable data pipelines.\n", pandoc_text
    )

    assert visible["status"] == "pass"
    assert visible["expected_text_status"] == "pass"
    assert visible["record_visibility_status"] == "pass"
    assert missing["status"] == "fail"
    assert missing["record_visibility_status"] == "fail"
    assert any("sql" in error for error in missing["expected_text_errors"])
    assert _validate_markdown_rendered_pdf_content("TRAIN", "AI")["status"] == "fail"


def test_markdown_native_render_proof_matches_pandoc_visible_text() -> None:
    visible = _validate_markdown_rendered_pdf_content(
        "Candidate\nResearch & Development\nCloud\u00a0Engineer built distribu-\nted systems.",
        "Candidate\nResearch & Development\nCloud Engineer built distributed systems.",
    )

    assert visible["status"] == "pass"
    assert visible["expected_text_errors"] == []


def test_markdown_native_render_proof_still_rejects_missing_visible_text() -> None:
    missing = _validate_markdown_rendered_pdf_content(
        "Candidate\n", "Candidate\nResearch & Development\n"
    )

    assert missing["status"] == "fail"
    assert missing["expected_text_errors"]


def test_markdown_native_render_proof_preserves_hyphenated_compounds_at_line_breaks() -> None:
    visible = _validate_markdown_rendered_pdf_content(
        "State-\nof-the-art systems improve reliability.",
        "State-of-the-art systems improve reliability.\n",
    )

    assert visible["status"] == "pass"


def test_markdown_native_render_proof_handles_definition_list_cells_and_pdf_column_order() -> None:
    pandoc_text = (
        "Candidate\nBrand Marketing Executive \u2014 Business Analytics\n"
        "Long Hung ITS, Vietnam\nJun 2019 \u2013 Jun 2021\n"
    )
    extracted_pdf_text = (
        "Jun 2019 \u2013 Jun 2021\nCandidate\nBrand Marketing Executive \u2014 Business\n"
        "Analytics\nLong Hung ITS, Vietnam\n"
    )

    visible = _validate_markdown_rendered_pdf_content(extracted_pdf_text, pandoc_text)
    missing = _validate_markdown_rendered_pdf_content(
        "Jun 2019 \u2013 Jun 2021\nCandidate\nBrand Marketing Executive Analytics\n",
        pandoc_text,
    )
    split_cell = _validate_markdown_rendered_pdf_content(
        "Business Strategy and Analytics", "Business Analytics"
    )

    assert visible["status"] == "pass"
    assert missing["status"] == "fail"
    assert any("business" in error for error in missing["expected_text_errors"])
    assert split_cell["status"] == "fail"


@pytest.mark.skipif(shutil.which("pandoc") is None, reason="Pandoc is required for this regression")
def test_markdown_native_render_proof_handles_pandoc_line_breaks_and_underscores(tmp_path: Path) -> None:
    from fitcv.cv_generator import _pandoc_markdown_visible_text

    source = tmp_path / "cv.md"
    source.write_text(
        "Company<br>and Maintained\n\nRetrieval<br>Relevant\n\n`data_pipeline`\n",
        encoding="utf-8",
    )
    pandoc_text = _pandoc_markdown_visible_text(source, tmp_path)

    visible = _validate_markdown_rendered_pdf_content(
        "Company\nand Maintained\nRetrieval\nRelevant\ndata_pipeline\n", pandoc_text
    )
    missing_lowercase_break_text = _validate_markdown_rendered_pdf_content(
        "Company\nMaintained\nRetrieval\nRelevant\ndata_pipeline\n", pandoc_text
    )
    missing_relevant = _validate_markdown_rendered_pdf_content(
        "Company\nand Maintained\nRetrieval\ndata_pipeline\n", pandoc_text
    )
    missing_pipeline = _validate_markdown_rendered_pdf_content(
        "Company\nand Maintained\nRetrieval\nRelevant\ndata\n", pandoc_text
    )

    assert [line for line in pandoc_text.splitlines() if line] == [
        "Company", "and Maintained", "Retrieval", "Relevant", "data_pipeline"
    ]
    assert visible["status"] == "pass"
    assert missing_lowercase_break_text["status"] == "fail"
    assert missing_relevant["status"] == "fail"
    assert missing_pipeline["status"] == "fail"


def test_markdown_native_render_proof_rejects_empty_expected_visible_text() -> None:
    empty = _validate_markdown_rendered_pdf_content("Any visible text", " \n---\n")

    assert empty["status"] == "fail"
    assert empty["expected_text_errors"] == ["expected Markdown visible text is empty"]


def test_pandoc_visible_text_uses_same_definition_list_markdown_extensions(tmp_path, monkeypatch) -> None:
    from fitcv.cv_generator import _pandoc_markdown_visible_text

    source = tmp_path / "cv.md"
    source.write_text(
        "---\n---\n\n**Role**\n  : **Organization**\n  : **Dates**\n",
        encoding="utf-8",
    )
    observed = []

    def fake_run(command, **kwargs):
        observed.append((command, kwargs))
        if "--to=html5" in command:
            return types.SimpleNamespace(stdout="<dl><dt>Role</dt><dd>Organization</dd><dd>Dates</dd></dl>")
        return types.SimpleNamespace(stdout="Role\nOrganization\nDates\n")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)

    result = _pandoc_markdown_visible_text(source, tmp_path)

    assert result == "Role\nOrganization\nDates\n"
    assert "--from=markdown+definition_lists+raw_html" in observed[0][0]
    assert "--to=html5" in observed[0][0]
    assert "--from=html" in observed[1][0]
    assert "--to=plain" in observed[1][0]
    assert observed[1][1]["input"].startswith("<dl>")
    assert all(kwargs["check"] is True for _, kwargs in observed)


@pytest.mark.parametrize(
    "visible_text, raw_text, expected_visibility, expected_render_status",
    [
        ("Candidate Summary Built reliable data pipelines. SQL", None, "pass", "pass"),
        ("Candidate Summary Built reliable data pipelines.", "Candidate Summary Built reliable data pipelines. SQL", "pass", "pass"),
        ("Candidate Summary Built reliable data pipelines.", "Candidate Summary Built reliable data pipelines.", "fail", "fail"),
    ],
    ids=["complete_text", "raw_extraction_recovers_text", "missing_sql"],
)
def test_markdown_native_renderer_records_content_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, visible_text: str,
    raw_text: str | None, expected_visibility: str, expected_render_status: str,
) -> None:
    from fitcv.cv_generator import build_markdown_render_proof_identity
    from fitcv_cp.run_artifact_contracts import verify_render_proof

    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")
    raw_extractions = []
    pdf_bytes = b"%PDF-1.7\n% test fixture"
    markdown = "# Candidate\n\n## Summary\nBuilt **reliable** data pipelines.\n\n- SQL\n"

    def fake_run(command, **kwargs):
        if command[0] == "pandoc":
            if "--to=html5" in command:
                return types.SimpleNamespace(stdout="<p>Candidate</p><p>Summary</p><p>Built reliable data pipelines.</p><ul><li>SQL</li></ul>")
            if "--from=html" in command:
                return types.SimpleNamespace(stdout="Candidate\nSummary\nBuilt reliable data pipelines.\nSQL\n")
            Path(command[command.index("-o") + 1]).write_bytes(pdf_bytes)
            return types.SimpleNamespace(stdout="")
        if command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 1\nPage size: 595.28 x 841.89 pts (A4)\nPage rot: 0\n")
        if command[0] == "pdftotext":
            if "-raw" in command:
                raw_extractions.append(command)
                assert raw_text is not None
                return types.SimpleNamespace(stdout=raw_text)
            return types.SimpleNamespace(stdout=visible_text)
        raise AssertionError(command)

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    result = render_cv_native_acceptance(
        markdown,
        CONFIG,
        output_dir=tmp_path,
        markdown_native=True,
    )

    # Physical conversion and acceptable page geometry can succeed while the
    # Markdown-to-PDF content proof fails: missing source text blocks release.
    assert result["renderer_status"] == "rendered"
    assert result["page_count"] == 1
    assert result["page_fit_status"] == "pass"
    assert result["artifact_checksum"] == hashlib.sha256(pdf_bytes).hexdigest()
    assert result["expected_text_status"] == expected_visibility
    assert result["record_visibility_status"] == expected_visibility
    assert result["prose_visibility_status"] == "not_applicable"
    assert result["render_status"] == expected_render_status
    assert len(raw_extractions) == int(raw_text is not None)
    if expected_visibility == "fail":
        assert result["diagnostic_code"] == "pdf_expected_text_missing"
        assert result["expected_text_errors"] == ["expected Markdown text is missing from rendered PDF: sql"]
    else:
        assert result.get("diagnostic_code") != "pdf_expected_text_missing"
        assert result["expected_text_errors"] == []
    proof = verify_render_proof(
        result,
        content_checksum=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        artifact_bytes=pdf_bytes,
        expected_renderer_identity=build_markdown_render_proof_identity(markdown, CONFIG),
    )
    assert proof.verified is (expected_render_status == "pass")
    assert proof.reason == ("render_check_failed" if expected_render_status == "fail" else None)


def test_native_renderer_requests_a4_geometry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        if command[0] == "pandoc":
            Path(command[command.index("-o") + 1]).write_bytes(b"pdf")
        elif command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 1\nPage size: 595.28 x 841.89 pts (A4)\n")
        elif command[0] == "pdftotext":
            return types.SimpleNamespace(stdout="Summary\nExperience\n")
        return types.SimpleNamespace(stdout="")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    render_cv_native_acceptance(
        _build_fixture(experience_count=1, bullets_per_experience=3, include_optional=False),
        CONFIG, output_dir=tmp_path,
    )

    pandoc = next(command for command in commands if command[0] == "pandoc")
    assert ["-V", "geometry:a4paper"] == pandoc[-2:]

def test_missing_configured_reference_stays_diagnostic_and_does_not_reject_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")
    document = build_empty_structured_cv(
        jd={"title": "Data Engineer"},
        profile={"name": "Jane Doe"},
        config={"cv": {"composition": {}}},
        fit_classification="strong",
    )
    document["sections"]["summary"] = {"text": "SQL and Python data engineering."}
    result = render_cv_native_acceptance(
        render_cv_markdown(document, {"cv": {"composition": {}}}),
        {
            "cv": {
                "renderer": {
                    "reference_pdf_path": str(tmp_path / "missing-reference.pdf")
                }
            }
        },
        output_dir=tmp_path,
    )

    assert result["render_status"] == "pass"
    assert result["renderer_status"] == "rendered"
    assert result["reference_layout_status"] == "fail"
    assert "configured reference PDF does not exist" in result["reference_layout_errors"]


def test_native_renderer_returns_final_one_page_acceptance(tmp_path: Path) -> None:
    result = render_cv_native_acceptance(
        _build_fixture(experience_count=1, bullets_per_experience=2, include_optional=True),
        CONFIG,
        output_dir=tmp_path,
    )

    assert result["renderer_status"] == "rendered"
    assert result["page_count"] == 1
    assert result["page_fit_status"] == "pass"
    assert re.fullmatch(r"[0-9a-f]{64}", result["artifact_checksum"])


def test_native_renderer_marks_overflow_as_not_fit(tmp_path: Path) -> None:
    result = render_cv_native_acceptance(
        _build_fixture(experience_count=12, bullets_per_experience=5, include_optional=True),
        CONFIG,
        output_dir=tmp_path,
    )

    assert result["renderer_status"] == "rendered"
    assert result["page_count"] > 1
    assert result["page_fit_status"] == "fail"


def test_cross_boundary_mycvs_pipeline_persists_only_accepted_one_page_artifact(tmp_path: Path) -> None:
    config = {
        "cv": {
            "preset": "mycvs",
            "renderer": {"strategy": "mycvs_v1"},
            "final_artifact_acceptance": {"enabled": True},
        }
    }
    profile = {
        "name": "Test Candidate",
        "headline": "Data Engineer",
        "revision": "profile-v1",
        "contact": {"email": "test@example.com"},
        "experiences": [
            {"id": "exp-1", "role": "Data Engineer", "company": "ACME", "start": "2020", "end": "2022"},
            {"id": "exp-2", "role": "Analyst", "company": "Beta", "start": "2018", "end": "2020"},
        ],
        "education": [{"degree": "MSc Data Science", "institution": "University of Berlin", "start": "2016", "end": "2018"}],
        "projects": [{"id": "project-1", "name": "Analytics Platform", "url": "https://github.com/example/analytics"}],
        "certifications": [{"id": "cert-1", "name": "Cloud Data Engineer", "issuer": "Example Institute", "year": "2024"}],
        "skills": [{"name": "SQL"}, {"name": "Python"}, {"name": "Power BI"}],
    }
    job = {
        "job_url": "https://example.com/jobs/data-engineer",
        "job_title": "Data Engineer",
        "required_skills": ["SQL", "Python"],
    }
    analysis = {
        "analysis_input_fingerprint": "analysis-1",
        "candidate_profile_revision": "profile-v1",
        "job_url": job["job_url"],
        "job_title": job["job_title"],
        "status": "ready_for_generation",
        "fit_classification": "strong",
        "job_snapshot": job,
        "canonical_profile": profile,
        "evidence_payload": [
            {
                "evidence_id": "ev-exp-1",
                "claim_id": "ev-exp-1",
                "text": "Built SQL pipelines for operational reporting.",
                "source_section": "experiences",
                "source_ref": "experiences/exp-1",
                "parent_id": "experience:exp-1",
                "parent_title": "Data Engineer at ACME",
            }
        ],
        "requirement_coverage": [
            {
                "requirement_instance_id": "required_skill:sql",
                "requirement": "SQL",
                "selected_support": "verified",
                "supporting_evidence_ids": ["ev-exp-1"],
            }
        ],
        "ranking_cv_handoff": {"handoff_fingerprint": "handoff-1", "candidate_profile_revision": "profile-v1"},
    }

    content_plan = build_cv_content_plan(analysis, job, config, profile)
    assert content_plan["baseline_profile_records"]["experiences"] == profile["experiences"]
    assert content_plan["selected_job_support"][0]["evidence_id"] == "ev-exp-1"
    assert content_plan["supported_job_claims"][0]["claim_id"] == "ev-exp-1"

    document = build_empty_structured_cv(jd=job, profile=profile, config=config, fit_classification="strong")
    document.update(
        {
            "job_url": job["job_url"],
            "profile_revision": "profile-v1",
            "ranking_cv_handoff": analysis["ranking_cv_handoff"],
            "composition_plan": content_plan,
        }
    )
    document["sections"].update(
        {
            "summary": {"text": "Data engineer with experience building reliable data systems and analytics workflows."},
            "experience": [
                {
                    "role": "Data Engineer",
                    "company": "ACME",
                    "start": "2020",
                    "end": "2022",
                    "overview": "Built reliable data systems for operational reporting.",
                    "bullets": [
                        "Built SQL pipelines for operational reporting.",
                        "Automated data quality checks.",
                        "Improved delivery reliability.",
                    ],
                },
                {
                    "role": "Analyst",
                    "company": "Beta",
                    "start": "2018",
                    "end": "2020",
                    "overview": "Delivered analysis for business decisions.",
                    "bullets": ["Produced recurring reports.", "Improved data accuracy."],
                },
            ],
            "education": [{"degree": "MSc Data Science", "institution": "University of Berlin", "start": "2016", "end": "2018"}],
            "projects": [
                {
                    "name": "Analytics Platform",
                    "url": "https://github.com/example/analytics",
                    "context": "Analytics platform.",
                    "overview": "Built an analytics platform for reporting.",
                    "bullets": ["Improved reporting reliability.", "Reduced manual work."],
                }
            ],
            "certifications": [{"name": "Cloud Data Engineer", "issuer": "Example Institute", "year": "2024"}],
            "skills": {"groups": [{"label": "Tools", "items": ["SQL", "Python", "Power BI"]}]},
        }
    )

    markdown = serialize_mycvs_v1(document)
    validation = validate_mycvs_v1_markdown(markdown, content_plan=content_plan, expected_handoff="handoff-1")
    assert validation["valid"] is True
    visible_markdown = re.sub(r"<!--.*?-->", "", markdown, flags=re.DOTALL)
    assert "ev-exp-1" not in visible_markdown
    assert "Not provided" not in visible_markdown
    assert sum(line.startswith("**") and "Analytics Platform" in line for line in visible_markdown.splitlines()) == 1

    render_acceptance = render_cv_native_acceptance(document, config, output_dir=tmp_path, artifact_name="cross-boundary")
    assert render_acceptance["renderer_status"] == "rendered"
    assert render_acceptance["page_count"] == 1
    assert render_acceptance["page_fit_status"] == "pass"
    assert render_acceptance["page_geometry"]["pages"] == 1
    assert abs(render_acceptance["page_geometry"]["width"] - 595.28) <= 2
    assert abs(render_acceptance["page_geometry"]["height"] - 841.89) <= 2
    pdf_path = tmp_path / "cross-boundary.pdf"
    pdf_bytes = pdf_path.read_bytes()
    extracted_text = subprocess.run(["pdftotext", str(pdf_path), "-"], check=True, capture_output=True, text=True).stdout
    extracted_compact = re.sub(r"\s+", "", extracted_text)
    assert "TestCandidate" in extracted_compact
    assert "CloudDataEngineer" in extracted_compact
    assert "AnalyticsPlatform" in extracted_compact

    generation_result = {
        "status": "review_required",
        "structured_cv_final": document,
        "markdown_final": markdown,
        "validation": validation,
        "render_acceptance": render_acceptance,
        "page_fit_status": "pass",
    }
    assert _is_persistable_cv_generation_result(generation_result, config, pdf_content=pdf_bytes)
    persisted_event = accepted_cv_artifact_event_v1(
        artifact_id="cross-boundary-cv",
        job_url=job["job_url"],
        run_id="run-1",
        run_job_id="run-job-1",
        acceptance_mode="automatic",
        accepted_at="2026-11-23T00:00:00Z",
        finalized_at="2026-11-23T00:00:00Z",
        generation_input_fingerprint=content_plan["content_fingerprint"],
        page_fit_status="pass",
        render_acceptance=render_acceptance,
        content_checksum=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        artifact_bytes=pdf_bytes,
    )
    assert persisted_event["render_proof_status"] == "verified"


def test_issue_155_nested_evidence_metadata_only_provider_renders_prose_in_markdown_and_pdf(tmp_path: Path) -> None:
    from fitcv.cv_generator import _normalize_structured_cv

    config = {
        "cv": {
            "preset": "mycvs",
            "renderer": {"strategy": "mycvs_v1"},
            "final_artifact_acceptance": {"enabled": True},
        }
    }
    profile = {
        "name": "Test Candidate",
        "headline": "Data Engineer",
        "revision": "profile-v1",
        "contact": {"email": "test@example.com"},
        "experiences": [
            {
                "id": "exp-1",
                "role": "Senior Data Engineer",
                "company": "Acme Analytics",
                "start": "2022-01",
                "end": "Present",
                "evidence": [
                    {
                        "id": "ev-exp-1",
                        "kind": "work_achievement",
                        "text": "Built automated warehouse pipelines processing financial metrics reliably.",
                    }
                ],
            }
        ],
        "education": [
            {"id": "edu-1", "degree": "MSc Data Science", "institution": "University of Berlin", "start": "2018", "end": "2020"}
        ],
        "projects": [
            {
                "id": "proj-1",
                "name": "FitCV",
                "url": "https://github.com/example/fitcv",
                "context": "Evidence-grounded CV generator",
                "evidence": [
                    {
                        "id": "ev-proj-1",
                        "kind": "project_highlight",
                        "text": "Designed deterministic CV composition boundaries with one-page PDF verification.",
                    }
                ],
            }
        ],
        "certifications": [],
        "skills": [{"name": "SQL"}, {"name": "Python"}],
    }
    analysis_record = {
        "analysis_input_fingerprint": "a" * 64,
        "profile_revision": "profile-v1",
        "score_status": "valid",
        "ranking_cv_handoff": {"handoff_fingerprint": "handoff-1"},
        "evidence_payload": [
            {
                "evidence_id": "ev-exp-1",
                "source_section": "experiences",
                "parent_id": "exp-1",
                "canonical_source_id": "exp-1",
                        "text": "Built automated warehouse pipelines processing financial metrics reliably.",
                "skills": ["SQL"],
            },
            {
                "evidence_id": "ev-proj-1",
                "source_section": "projects",
                "parent_id": "proj-1",
                "canonical_source_id": "proj-1",
                        "text": "Designed deterministic CV composition boundaries with one-page PDF verification.",
                "skills": ["Python"],
            },
        ],
        "requirement_coverage": [
            {"requirement": "SQL", "selected_support": "verified", "supporting_evidence_ids": ["ev-exp-1"]},
            {"requirement": "Python", "selected_support": "verified", "supporting_evidence_ids": ["ev-proj-1"]},
        ],
    }
    job = {"job_id": "job-1", "job_url": "https://example.com/jobs/1", "title": "Data Engineer"}
    content_plan = build_cv_content_plan(analysis_record, job, config, profile)
    content_plan["content_fingerprint"] = "b" * 64

    provider_output = {
        "sections": {
            "summary": {"text": "Data engineer delivering grounded warehouse pipelines and deterministic CV tooling."},
            "experience": [{"record_id": "exp-1", "overview": None, "bullets": []}],
            "projects": [{"record_id": "proj-1", "overview": "Not provided", "bullets": []}],
        }
    }
    document = _normalize_structured_cv(
        provider_output,
        jd=job,
        evidence=analysis_record["evidence_payload"],
        profile=profile,
        config=config,
        fit_classification="strong",
        ranking_cv_handoff=analysis_record["ranking_cv_handoff"],
        content_plan=content_plan,
    )
    document["job_id"] = "job-1"
    document["profile_revision"] = "profile-v1"
    document["score_status"] = "valid"

    markdown = serialize_mycvs_v1(document)
    validation = validate_mycvs_v1_markdown(markdown, content_plan=content_plan, expected_handoff="handoff-1")
    assert validation["valid"] is True
    assert "Built automated warehouse pipelines processing financial metrics reliably." in markdown
    assert "Designed deterministic CV composition boundaries with one-page PDF verification." in markdown

    render_acceptance = render_cv_native_acceptance(document, config, output_dir=tmp_path, artifact_name="issue-155")
    assert render_acceptance["render_status"] == "pass"
    assert render_acceptance["prose_visibility_status"] == "pass"
    extracted_text = subprocess.run(
        ["pdftotext", str(tmp_path / "issue-155.pdf"), "-"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout
    assert "Built automated warehouse pipelines" in extracted_text
    assert "Designed deterministic CV composition boundaries" in extracted_text

    # Unicode prose check (em-dash, en-dash, euro sign, smart quote) survives PDF extraction
    unicode_doc = deepcopy(document)
    unicode_doc["sections"]["experience"][0]["bullets"] = [
        "Optimized ~\u20ac390K campaign across 2021\u20132023 \u2014 improving Buzzmetrics\u2019 ROI."
    ]
    unicode_doc["sections"]["projects"][0]["bullets"] = [
        "FitCV \u2014 deterministic evidence pipeline with sufficient throughput."
    ]
    unicode_render = render_cv_native_acceptance(unicode_doc, config, output_dir=tmp_path, artifact_name="issue-155-unicode")
    assert unicode_render["render_status"] == "pass", unicode_render
    assert unicode_render["prose_visibility_status"] == "pass", unicode_render

    # Negative visibility checks: identity-only PDF or wrapped/ligature PDF tolerance
    missing_prose_pdf = _validate_rendered_pdf_content(
        "Test Candidate\nSummary\nEducation\nExperience\nProjects\nSkills\n"
        "MSc Data Science\nSenior Data Engineer\nFitCV\nPython\nSQL\n",
        document,
        require_section_prose=True,
    )
    assert missing_prose_pdf["status"] == "fail"
    assert missing_prose_pdf["prose_visibility_status"] == "fail"

    wrapped_ligature_pdf = _validate_rendered_pdf_content(
        "Test Candidate\nSummary\nEducation\nExperience\nProjects\nSkills\n"
        "MSc Data Science\nSenior Data Engineer\nFitCV\nPython\nSQL\n"
        "Built automated warehouse pipelines pro\u00adcessing \ufb01nancial metrics\nreliably.\n"
        "Designed deterministic CV composition boundaries with one-page\nPDF veri\ufb01cation.\n",
        document,
        require_section_prose=True,
    )
    assert wrapped_ligature_pdf["status"] == "pass", wrapped_ligature_pdf
    assert wrapped_ligature_pdf["prose_visibility_status"] == "pass"

    # Negative Markdown check: identity-only Experience/Projects fails validate_mycvs_v1_markdown
    identity_only_doc = deepcopy(document)
    identity_only_doc["sections"]["experience"][0]["bullets"] = []
    identity_only_doc["sections"]["experience"][0]["overview"] = None
    identity_only_md = serialize_mycvs_v1(identity_only_doc)
    with pytest.raises(ValueError, match="canonical experience prose is missing"):
        validate_mycvs_v1_markdown(identity_only_md, content_plan=content_plan, expected_handoff="handoff-1")



def test_render_acceptance_decouples_page_fit_from_visibility_and_honors_max_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fitcv.cv_generator.shutil.which", lambda tool: f"/fake/{tool}")

    def fake_run(command, **kwargs):
        if command[0] == "pandoc":
            Path(command[command.index("-o") + 1]).write_bytes(b"fake-pdf")
            return types.SimpleNamespace(stdout="")
        if command[0] == "pdfinfo":
            return types.SimpleNamespace(stdout="Pages: 2\n")
        if command[0] == "pdftotext":
            return types.SimpleNamespace(stdout="Summary\n")
        return types.SimpleNamespace(stdout="")

    monkeypatch.setattr("fitcv.cv_generator.subprocess.run", fake_run)
    doc = _build_fixture(experience_count=1, bullets_per_experience=2, include_optional=False)
    res = render_cv_native_acceptance(
        doc,
        {"cv": {"preset": "europass", "validation": {"max_pages": 2}}},
        output_dir=tmp_path,
    )
    assert res["renderer_status"] == "rendered"
    assert res["page_count"] == 2
    assert res["page_fit_status"] == "pass"
    assert res["expected_text_status"] == "fail"
    assert res["render_status"] == "pass"


def test_bundled_mycvs_renderer_renders_annotated_markdown_and_hides_html_comments(
    tmp_path: Path,
) -> None:
    from fitcv.cv_generator import build_markdown_render_proof_identity
    from fitcv_cp.run_artifact_contracts import verify_render_proof

    config = {"cv": {"preset": "mycvs", "renderer": {"strategy": "mycvs_v1"}}}
    markdown = (
        "---\n---\n\n"
        "# Jane Candidate\n\n"
        "## Summary\n"
        "Data engineer delivering reproducible analytics pipelines and reliable reporting.\n\n"
        "## Experience\n\n"
        "**Senior Data Engineer**\n"
        "  : **Acme Analytics**\n"
        "  : **2022 - Present**\n\n"
        "- Built automated SQL and Python ingestion workflows for core financial tables.\n\n"
        "## Education\n\n"
        "**MSc Data Science**\n"
        "  : **University of Berlin**\n"
        "  : **2018 - 2020**\n\n"
        "## Skills\n\n"
        "**Engineering:** Python, SQL, BigQuery\n\n"
        '<!-- CV validation: {"corrections":["ADVISORY_COMMENT_CORRECTION_ONLY"],"outcome":"review_required","revision_count":2,"verdict":"REVISE","warnings":["ADVISORY_COMMENT_MARKER_DO_NOT_RENDER"]} -->\n'
    )

    result = render_cv_native_acceptance(
        markdown,
        config,
        output_dir=tmp_path,
        artifact_name="annotated-mycvs",
        markdown_native=True,
    )

    assert result["render_status"] == "pass", result
    assert result["renderer_status"] == "rendered"
    assert result["renderer_path"] == "mycvs_external_v1"
    assert result["external_release_status"] == "pass"
    assert result["page_count"] >= 1
    assert Path(result["artifact_markdown_path"]).read_text(encoding="utf-8") == markdown
    pdf_path = Path(result["artifact_pdf_path"])
    pdf_bytes = pdf_path.read_bytes()
    assert pdf_bytes.startswith(b"%PDF-")
    assert result["content_sha256"] == hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    assert result["artifact_checksum"] == hashlib.sha256(pdf_bytes).hexdigest()

    extracted_text = subprocess.run(
        ["pdftotext", str(pdf_path), "-"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout
    assert "Jane Candidate" in extracted_text
    assert "Acme Analytics" in extracted_text
    assert "CV validation:" not in extracted_text
    assert "ADVISORY_COMMENT_MARKER_DO_NOT_RENDER" not in extracted_text
    assert "ADVISORY_COMMENT_CORRECTION_ONLY" not in extracted_text
    assert "<!--" not in extracted_text
    assert "-->" not in extracted_text

    proof = verify_render_proof(
        result,
        content_checksum=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        artifact_bytes=pdf_bytes,
        expected_renderer_identity=build_markdown_render_proof_identity(markdown, config),
    )
    assert proof.verified is True, proof
