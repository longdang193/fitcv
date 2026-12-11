import asyncio
import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("playwright")


RENDERER_PATH = Path(__file__).parents[1] / "scripts" / "renderers" / "mycvs_v1" / "build_refined_converter_generic.py"
SPEC = importlib.util.spec_from_file_location("mycvs_renderer", RENDERER_PATH)
assert SPEC and SPEC.loader
renderer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(renderer)


def test_generated_html_removes_executable_and_external_resource_html() -> None:
    soup = renderer.BeautifulSoup(
        """
        <main>
          <script>document.body.innerHTML = 'tampered';</script>
          <div onclick="fetch('https://evil.example')">Safe text</div>
          <img src="https://evil.example/pixel" onerror="alert(1)">
          <a href="javascript:alert(1)">Link</a>
          <a href="https://example.com">Allowed link</a>
        </main>
        """,
        "html.parser",
    )

    renderer.sanitize_generated_html(soup)

    assert soup.find("script") is None
    assert soup.find("img") is None
    assert soup.find(attrs={"onclick": True}) is None
    assert soup.find("a", href="javascript:alert(1)") is None
    assert soup.find("a", href="https://example.com") is not None


def test_overlong_content_emits_readable_multipage_pdf(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = Path(__file__).parents[1]
    markdown = tmp_path / "synthetic-cv.md"
    markdown.write_text(
        "# Synthetic Candidate\n\n## Experience\n\n"
        + "\n\n".join(
            f"### Example Role {index}\n\n"
            + "Synthetic project delivery with Python, SQL, and quality improvements. " * 35
            for index in range(1, 13)
        ),
        encoding="utf-8",
    )
    output = tmp_path / "synthetic-cv.pdf"

    result = asyncio.run(
        renderer.convert(
            markdown,
            root / "scripts/renderers/mycvs_v1/long-dang-template.css",
            output,
            0.55,
            root / "scripts/renderers/mycvs_v1/fonts/Inter-Regular.ttf",
            root / "scripts/renderers/mycvs_v1/fonts/Inter-Bold.ttf",
        )
    )

    assert result.cv.success, result.cv.error
    pages = renderer.PdfReader(str(output)).pages
    assert len(pages) > 1
    assert "Synthetic project delivery" in "\n".join(page.extract_text() or "" for page in pages)
    assert "shorten content for a one-page fit" in capsys.readouterr().out


def test_zero_page_output_remains_a_conversion_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).parents[1]
    markdown = tmp_path / "synthetic-cv.md"
    markdown.write_text("# Synthetic Candidate\n\n## Summary\nShort fixture.\n", encoding="utf-8")

    class EmptyPdfReader:
        def __init__(self, _path: str) -> None:
            self.pages: list[object] = []

    monkeypatch.setattr(renderer, "PdfReader", EmptyPdfReader)
    result = asyncio.run(
        renderer.convert(
            markdown,
            root / "scripts/renderers/mycvs_v1/long-dang-template.css",
            tmp_path / "synthetic-cv.pdf",
            0.55,
            root / "scripts/renderers/mycvs_v1/fonts/Inter-Regular.ttf",
            root / "scripts/renderers/mycvs_v1/fonts/Inter-Bold.ttf",
        )
    )

    assert result.cv.success is False
    assert result.cv.error == "RuntimeError: Expected at least 1 readable page, got 0"
