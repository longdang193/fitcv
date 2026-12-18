from __future__ import annotations

import shutil
import subprocess

import pytest
from pydantic import ValidationError

from fitcv.cv_workflow.checks import check_template_markdown
from fitcv.cv_workflow.template import CvTemplateContent, render_cv_template


def test_full_cv_uses_the_canonical_template_and_profile_contact_facts() -> None:
    profile = {
        "name": "Avery Taylor",
        "contact": {
            "email": "avery@example.test",
            "phone": "+49 123 456",
            "linkedin": "https://www.linkedin.com/in/avery",
            "github": "https://github.com/avery/",
            "location": "Berlin, Germany",
        },
        "projects": [{"name": "Transit Dashboard", "url": "https://github.com/avery/transit"}],
        "certifications": [{"name": "Analytics Certificate", "url": "https://example.test/credentials/1"}],
        "languages": [
            {"name": "English", "level": "C1"},
            {"name": "German", "level": "B1"},
            {"name": "Vietnamese", "native": True},
        ],
    }
    content = CvTemplateContent.model_validate({
        "summary": "Graduate student who builds analysis tools for transport teams.",
        "education": [{
            "degree": "Master of Science in Analytics", "institution": "Example University", "location": "Berlin",
            "date_range": "2024 – Present", "thesis": "Public transit reliability",
            "subjects": ["Statistics", "Data modelling"], "gpa": "1.5",
        }],
        "experience": [{
            "title": "Analyst", "clarifier": "Transport reporting", "company": "Example Transit",
            "location": "Berlin", "date_range": "2023 – 2024", "context": "Supported a six-person operations team.",
            "bullets": ["Reduced reporting time with SQL."],
        }],
        "projects": [{
            "name": "transit dashboard", "keywords": ["Python", "SQL"],
            "date_range": "2025", "problem": "Dispatchers need delay visibility to plan service.",
            "bullets": ["Joined timetables to tracking logs.", "Checked results with historical data."],
        }],
        "certificates": [{
            "name": "Analytics Certificate", "issuer": "Example Institute", "date": "2025",
            "focus": "SQL and validation",
        }],
        "skills": {"business": ["Transport reporting"], "programming": ["Python"], "tools": ["DuckDB"]},
    })
    assert render_cv_template(content, profile) == """# Avery Taylor

<span class="iconify" data-icon="tabler:mail"></span> [avery@example.test](mailto:avery@example.test)
  : <span class="iconify" data-icon="tabler:phone"></span> [+49 123 456](tel:+49123456)
  : <span class="iconify" data-icon="tabler:brand-linkedin"></span> [linkedin.com/in/avery](https://www.linkedin.com/in/avery)

<span class="iconify" data-icon="tabler:brand-github"></span> [github.com/avery](https://github.com/avery/)
  : <span class="iconify" data-icon="ic:outline-location-on"></span> Berlin, Germany

## Summary

Graduate student who builds analysis tools for transport teams.

## Education

**M. Sc. in Analytics**
  : **Example University, Berlin**
  : **2024 – Present**

Thesis: Public transit reliability{hard_break}
Relevant subjects: Statistics, Data modelling{hard_break}
GPA: 1.5

## Experience

**Analyst — Transport reporting**
  : **Example Transit, Berlin**
  : **2023 – 2024**

Supported a six-person operations team.

- Reduced reporting time with SQL.

## Projects

**<span class="iconify" data-icon="tabler:brand-github"></span>: [Transit Dashboard](https://github.com/avery/transit)**
  : **Python, SQL**
  : **2025**

Dispatchers need delay visibility to plan service.

- Joined timetables to tracking logs.
- Checked results with historical data.

## Certificates

**[Analytics Certificate](https://example.test/credentials/1)**
  : **Example Institute**
  : **2025**

Focus: SQL and validation

## Skills

**Business / Domain Knowledge:** Transport reporting

**Programming:** Python

**Tools & Frameworks:** DuckDB

**Languages:** English (fluent), German (intermediate), Vietnamese (native)
""".format(hard_break="  ")


def test_omissions_dont_print_placeholders_or_infer_contact_and_languages() -> None:
    content = CvTemplateContent(summary="Grounded text.", education=[{"degree": "Master of Science"}])
    assert render_cv_template(content, {"name": "Avery"}) == (
        "# Avery\n\n## Summary\n\nGrounded text.\n\n## Education\n\n**M. Sc.**\n"
    )
    with pytest.raises(ValueError, match="candidate profile must supply a name"):
        render_cv_template(content, {})


@pytest.mark.parametrize("data", [
    {"summary": " "},
    {"summary": "Summary.", "languages": ["French"]},
    {"summary": "Summary.", "header": {"email": "override@example.test"}},
    {"summary": "Summary.", "projects": [{"name": "Project", "url": "https://fake.example.test"}]},
    {"summary": "Summary.", "experience": [{"bullets": ["No title"]}]},
    {"summary": "Summary.", "skills": {"tools": "SQL"}},
])
def test_composer_contract_rejects_malformed_and_unauthorized_fields(data: dict) -> None:
    with pytest.raises(ValidationError):
        CvTemplateContent.model_validate(data)


def test_selects_first_bounded_entries_without_truncating_the_summary() -> None:
    summary = " ".join(f"word{i}" for i in range(60))
    content = CvTemplateContent.model_validate({
        "summary": summary,
        "education": [{"degree": "M. Sc.", "subjects": [f"subject {i}" for i in range(6)]}],
        "experience": [{"title": f"Role {i}", "bullets": [f"Bullet {j}" for j in range(4)]} for i in range(4)],
        "projects": [{"name": f"Project {i}", "keywords": [f"Keyword {j}" for j in range(4)]} for i in range(4)],
        "certificates": [{"name": f"Certificate {i}"} for i in range(4)],
    })
    result = render_cv_template(content, {"name": "Avery"})
    assert summary in result
    for visible in ("subject 4", "**Role 1**", "**Project 2**", "**Certificate 2**", "Bullet 2", "Keyword 2"):
        assert visible in result
    for excluded in ("subject 5", "**Role 2**", "**Project 3**", "**Certificate 3**", "Bullet 3", "Keyword 3"):
        assert excluded not in result


def test_escapes_text_and_uses_only_unambiguous_safe_profile_links() -> None:
    content = CvTemplateContent.model_validate({
        "summary": "1. <iframe>\n## Injected [link](https://example.test)",
        "projects": [{"name": "Unsafe"}, {"name": "Ambiguous"}, {"name": "A (B)"}],
    })
    result = render_cv_template(content, {
        "contact": {"name": "Avery | Example", "website": "example.test", "linkedin": "https://user:pass@example.test"},
        "projects": [
            {"name": "Unsafe", "url": "javascript:alert(1)"},
            {"name": "Ambiguous", "url": "https://example.test/a"},
            {"name": "Ambiguous", "url": "https://example.test/b"},
            {"name": "A (B)", "url": "https://example.test/a(b)"},
        ],
        "languages": [{"name": "German", "read": "C1", "write": "B1", "speak": "A2"}],
    })
    assert result.startswith(r"# Avery \| Example" + "\n")
    assert r"1\. &lt;iframe&gt; ## Injected \[link\](https://example.test)" in result
    assert "\n## Injected" not in result
    assert "javascript:" not in result and "user:pass" not in result
    assert "**Unsafe**" in result and "**Ambiguous**" in result
    assert "[A (B)](https://example.test/a%28b%29)" in result
    assert "[example.test](https://example.test)" in result
    assert "**Languages:** German\n" in result


def test_profile_languages_are_ordered_by_template_not_source() -> None:
    result = render_cv_template(
        CvTemplateContent(summary="Data analyst."),
        {
            "name": "Alex Example",
            "languages": [
                {"id": "vi", "name": "Vietnamese", "level": "Native"},
                {"id": "fr", "name": "French", "level": "B2"},
                {"id": "en-GB", "name": "English", "level": "Fluent"},
                {"id": "es", "name": "Spanish", "level": "A2"},
                {"id": "de", "name": "German", "level": "Intermediate"},
            ],
        },
    )
    assert "**Languages:** English (fluent), German (intermediate), Vietnamese (native), French (B2), Spanish (A2)" in result


@pytest.mark.parametrize(("text", "escaped"), [
    ("# Education", r"\# Education"),
    ("## Education", r"\#\# Education"),
    ("### Education", r"\#\#\# Education"),
    ("######", r"\#\#\#\#\#\#"),
    ("-", r"\-"),
    ("---", r"\-\-\-"),
    ("- More", r"\- More"),
    ("1. More", r"1\. More"),
    ("3) More", r"3\) More"),
    ("> More", "&gt; More"),
])
def test_composer_bullets_are_plain_text(text: str, escaped: str) -> None:
    content = CvTemplateContent.model_validate({
        "summary": "Analyst.",
        "experience": [{"title": "Analyst", "bullets": [text]}],
        "projects": [{"name": "Dashboard", "bullets": [text]}],
    })
    output = render_cv_template(content, {"name": "Avery"})
    assert output.splitlines().count(f"- {escaped}") == 2
    assert check_template_markdown(output) == []


@pytest.mark.parametrize("text", ["### Education", "## Education", "---", "- More", "1. More", "> More"])
def test_template_check_rejects_unescaped_nested_blocks(text: str) -> None:
    output = f"# Avery\n\n## Summary\n\nAnalyst.\n\n## Experience\n\n**Analyst**\n\n- {text}\n"
    assert check_template_markdown(output) == ["mycvs_unexpected_markup"]


@pytest.mark.render_acceptance
@pytest.mark.skipif(shutil.which("pandoc") is None, reason="requires Pandoc")
def test_pandoc_renders_nested_block_markers_as_literal_bullet_text() -> None:
    content = CvTemplateContent.model_validate({
        "summary": "Analyst with C# experience.",
        "experience": [{"title": "Analyst", "bullets": ["### Education", "---", "1. More"]}],
    })
    output = render_cv_template(content, {"name": "Avery"})
    rendered = subprocess.run(
        ["pandoc", "--from=markdown+definition_lists+raw_html", "--to=html5"],
        input=output, text=True, capture_output=True, check=True, timeout=30,
    ).stdout
    assert "<h3" not in rendered and "<hr" not in rendered and "<ol" not in rendered
    assert "<li>### Education</li>" in rendered
    assert "<li>---</li>" in rendered
    assert "<li>1. More</li>" in rendered
    assert "Analyst with C# experience." in rendered
