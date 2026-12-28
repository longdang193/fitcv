from __future__ import annotations

import shutil
import subprocess
from datetime import date

import pytest
from pydantic import ValidationError

from fitcv.cv_workflow.checks import check_template_markdown
from fitcv.cv_workflow.template import CvSourceCatalog, CvTemplateContent, render_cv_template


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
        "education": [{
            "degree": "Master of Science in Analytics", "institution": "Example University", "location": "Berlin",
            "start": 2024, "end": "Present", "thesis": "Public transit reliability", "gpa": 1.5,
            "subjects": ["Statistics", "Data modelling"],
        }],
        "experiences": [{"role": "Analyst", "company": "Example Transit", "location": "Berlin", "start": "2023", "end": 2024}],
        "projects": [{"name": "Transit Dashboard", "url": "https://github.com/avery/transit", "start": "2025"}],
        "certifications": [{"name": "Analytics Certificate", "issuer": "Example Institute",
                            "url": "https://example.test/credentials/1", "year": 2025, "focus_topics": ["SQL and validation"]}],
        "languages": [
            {"name": "English", "level": "C1"},
            {"name": "German", "level": "B1"},
            {"name": "Vietnamese", "native": True},
        ],
    }
    content = CvTemplateContent.model_validate({
        "summary": "Graduate student who builds analysis tools for transport teams.",
        "education": [{
            "source_ref": "education-1", "include_thesis": True,
            "subjects": ["Statistics", "Data modelling"], "include_gpa": True,
        }],
        "experience": [{
            "source_ref": "experience-1", "clarifier": "Transport reporting",
            "context": "Supported a six-person operations team.",
            "bullets": ["Reduced reporting time with SQL."],
        }],
        "projects": [{
            "source_ref": "projects-1", "keywords": ["Python", "SQL"],
            "problem": "Dispatchers need delay visibility to plan service.",
            "bullets": ["Joined timetables to tracking logs.", "Checked results with historical data."],
        }],
        "certificates": [{
            "source_ref": "certificates-1",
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

**Analyst**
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
    content = CvTemplateContent.model_validate({
        "summary": "Grounded text.", "education": [{"source_ref": "education-1", "include_thesis": True, "include_gpa": True}],
    })
    assert render_cv_template(content, {"name": "Avery", "education": [{"degree": "Master of Science"}]}) == (
        "# Avery\n\n## Summary\n\nGrounded text.\n\n## Education\n\n**M. Sc.**\n"
    )
    with pytest.raises(ValueError, match="candidate profile must supply a name"):
        render_cv_template(content, {})


@pytest.mark.parametrize("data", [
    {"summary": "Summary.", "languages": ["French"]},
    {"summary": "Summary.", "header": {"email": "override@example.test"}},
    {"summary": "Summary.", "projects": [{"source_ref": "projects-1", "url": "https://fake.example.test"}]},
    {"summary": "Summary.", "experience": [{"bullets": ["No reference"]}]},
    {"summary": "Summary.", "experience": [{"source_ref": "experience-1", "title": "Unsupported title"}]},
    {"summary": "Summary.", "certificates": [{"source_ref": "certificates-1", "date": "2099"}]},
    {"summary": "Summary.", "skills": {"tools": "SQL"}},
])
def test_composer_contract_rejects_malformed_and_unauthorized_fields(data: dict) -> None:
    with pytest.raises(ValidationError):
        CvTemplateContent.model_validate(data)


def test_selects_first_bounded_entries_without_truncating_the_summary() -> None:
    summary = " ".join(f"word{i}" for i in range(60))
    content = CvTemplateContent.model_validate({
        "summary": summary,
        "education": [{"source_ref": "education-1", "subjects": [f"subject {i}" for i in range(6)]}],
        "experience": [{"source_ref": f"experience-{i+1}", "bullets": [f"Bullet {j}" for j in range(4)]} for i in range(4)],
        "projects": [{"source_ref": f"projects-{i+1}", "keywords": [f"Keyword {j}" for j in range(4)]} for i in range(4)],
        "certificates": [{"source_ref": f"certificates-{i+1}"} for i in range(4)],
    })
    result = render_cv_template(content, {
        "name": "Avery",
        "education": [{"degree": "M. Sc.", "subjects": [f"subject {i}" for i in range(6)]}],
        "experiences": [{"title": f"Role {i}"} for i in range(4)],
        "projects": [{"name": f"Project {i}"} for i in range(4)],
        "certificates": [{"name": f"Certificate {i}"} for i in range(4)],
    })
    assert summary in result
    for visible in ("subject 4", "**Role 1**", "**Project 2**", "**Certificate 2**", "Bullet 2", "Keyword 2"):
        assert visible in result
    for excluded in ("subject 5", "**Role 2**", "**Project 3**", "**Certificate 3**", "Bullet 3", "Keyword 3"):
        assert excluded not in result


def test_escapes_text_and_uses_only_selected_safe_profile_links() -> None:
    content = CvTemplateContent.model_validate({
        "summary": "1. <iframe>\n## Injected [link](https://example.test)",
        "projects": [{"source_ref": "projects-1"}, {"source_ref": "projects-3"}, {"source_ref": "projects-4"}],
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
    assert "**Unsafe**" in result
    assert "[Ambiguous](https://example.test/b)" in result
    assert "[Ambiguous](https://example.test/a)" not in result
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
        "experience": [{"source_ref": "experience-1", "bullets": [text]}],
        "projects": [{"source_ref": "projects-1", "bullets": [text]}],
    })
    output = render_cv_template(content, {"name": "Avery", "experiences": [{"role": "Analyst"}],
                                          "projects": [{"name": "Dashboard"}]})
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
        "experience": [{"source_ref": "experience-1", "bullets": ["### Education", "---", "1. More"]}],
    })
    output = render_cv_template(content, {"name": "Avery", "experiences": [{"role": "Analyst"}],
                                          "projects": [{"name": "Dashboard"}]})
    rendered = subprocess.run(
        ["pandoc", "--from=markdown+definition_lists+raw_html", "--to=html5"],
        input=output, text=True, capture_output=True, check=True, timeout=30,
    ).stdout
    assert "<h3" not in rendered and "<hr" not in rendered and "<ol" not in rendered
    assert "<li>### Education</li>" in rendered
    assert "<li>---</li>" in rendered
    assert "<li>1. More</li>" in rendered
    assert "Analyst with C# experience." in rendered


def test_catalog_handles_duplicate_names_and_sparse_profile_records_without_guessing() -> None:
    profile = {
        "name": "Avery",
        "projects": [{"description": "Lacks a title"}, {"name": "Same title", "start": date(2025, 2, 1)},
                     {"name": "Same title", "url": "https://example.test/selected"}],
    }
    catalog = CvSourceCatalog(profile)
    assert [row["cv_ref"] for row in catalog.prompt_profile(profile)["projects"]] == ["projects-2", "projects-3"]
    content = CvTemplateContent.model_validate({
        "summary": "Reports.",
        "projects": [{"source_ref": "projects-2"}, {"source_ref": "projects-3"}, {"source_ref": "projects-3"}],
    })
    markdown = render_cv_template(content, profile, catalog=catalog)
    assert "**Same title**" in markdown and "**2025-02-01**" in markdown
    assert markdown.count("https://example.test/selected") == 1
    assert "Lacks a title" not in markdown
    assert catalog.applicable_headings(["Summary", "Projects", "Certificates", "Skills"]) == ["Summary", "Projects", "Skills"]


def test_catalog_rejects_unknown_and_cross_section_refs() -> None:
    profile = {"name": "Avery", "projects": [{"name": "A project"}], "experiences": [{"role": "Analyst"}]}
    content = CvTemplateContent.model_validate({
        "summary": "Reports.", "projects": [{"source_ref": "experience-1"}],
    })
    assert CvSourceCatalog(profile).selection_errors(content) == ["unknown_cv_source_ref:projects"]
    with pytest.raises(ValueError, match="unknown_cv_source_ref:projects"):
        render_cv_template(content, profile)


def test_education_uses_canonical_degree_and_field_without_inventing_a_qualification() -> None:
    profile = {
        "name": "Avery", "education": [
            {"degree": "Master of Science", "field": "Analytics"},
            {"field": "Statistics", "institution": "Example University", "start": "2024-01"},
        ],
    }
    content = CvTemplateContent.model_validate({
        "summary": "Analyst.", "education": [{"source_ref": "education-1"}, {"source_ref": "education-2"}],
    })
    markdown = render_cv_template(content, profile)
    assert "**M. Sc. in Analytics**" in markdown
    assert "**Statistics**" in markdown and "**2024-01**" in markdown
    assert "Present" not in markdown


@pytest.mark.parametrize("section,profile_key,name_key,heading", [
    ("education", "education", "degree", "Education"),
    ("experience", "experiences", "role", "Experience"),
    ("projects", "projects", "name", "Projects"),
    ("certificates", "certifications", "name", "Certificates"),
])
@pytest.mark.parametrize("record_count,expected", [(0, 0), (1, 1), (2, 2), (3, 2), (5, 2)])
def test_enabled_section_distinct_minimum_is_bounded_by_available_records(
    section, profile_key, name_key, heading, record_count, expected,
):
    rows = [{name_key: f"Record {i}"} for i in range(1, record_count + 1)]
    profile = {"name": "Avery", profile_key: rows}
    catalog = CvSourceCatalog(profile)
    ref = f"{section}-{record_count}"
    selections = [{"source_ref": ref}, {"source_ref": ref}] if rows else []
    content = CvTemplateContent.model_validate({"summary": "Analyst.", section: selections})
    markdown = render_cv_template(content, profile, catalog=catalog)
    assert catalog.minimum(section) == expected
    assert (f"## {heading}" in markdown) == bool(expected)
    assert markdown.count("**Record ") == expected
    if rows:
        assert markdown.count(f"**Record {record_count}**") == 1
        if expected == 2:
            assert markdown.index(f"**Record {record_count}**") < markdown.index("**Record 1**")


def test_disabled_sections_have_no_minimum_or_rendered_entries_even_if_model_selects_them():
    profile = {
        "name": "Avery", "education": [{"degree": "Education record"}],
        "experiences": [{"role": "Work record"}], "projects": [{"name": "Project record"}],
        "certifications": [{"name": "Certificate record"}],
    }
    config = {"cv": {"composition": {
        field: {"enabled": False} for field in ("education", "experience", "projects", "certifications")
    }}}
    catalog = CvSourceCatalog(profile, config)
    content = CvTemplateContent.model_validate({
        "summary": "Analyst.",
        **{field: [{"source_ref": f"{field}-1"}] for field in catalog.records},
    })
    assert all(minimum == 0 for minimum in catalog.selection_minimums().values())
    assert catalog.selection_errors(content) == []
    assert catalog.applicable_headings(["Summary", "Projects", "Certificates", "Skills"]) == ["Summary", "Skills"]
    assert render_cv_template(content, profile, catalog=catalog) == "# Avery\n\n## Summary\n\nAnalyst.\n"
    assert not catalog.prompt_profile(profile).keys() & {"education", "experiences", "projects", "certifications"}


def test_summary_skills_and_languages_toggles_are_independent():
    profile = {"name": "Avery", "languages": [{"name": "English", "level": "fluent"}]}
    content = CvTemplateContent.model_validate({"summary": "Analyst.", "skills": {"programming": ["Python"]}})
    catalog = CvSourceCatalog(profile, {"cv": {"composition": {
        "summary": {"enabled": False}, "skills": {"enabled": False},
    }}})
    output = render_cv_template(content, profile, catalog=catalog)
    assert output == "# Avery\n\n## Languages\n\nEnglish (fluent)\n"
    assert catalog.applicable_headings(["Summary", "Skills"]) == []
    assert check_template_markdown(output) == []
    catalog = CvSourceCatalog(profile, {"cv": {"composition": {"languages": {"enabled": False}}}})
    output = render_cv_template(content, profile, catalog=catalog)
    assert "**Programming:** Python" in output and "Languages" not in output


def test_project_date_fallback_keeps_recorded_periods_not_elapsed_time():
    profile = {"name": "Avery", "projects": [
        {"name": "Legacy project", "duration": "2023 – 2024", "link": "https://example.test/legacy"},
        {"name": "Undated project", "duration": "3 months"},
        {"name": "New project", "start": "2025-01", "end": "2026-03", "duration": "2020 – 2021"},
    ]}
    content = CvTemplateContent.model_validate({
        "summary": "Analyst.", "projects": [{"source_ref": f"projects-{index}"} for index in (1, 2, 3)],
    })
    output = render_cv_template(content, profile)
    assert "[Legacy project](https://example.test/legacy)" in output and "**2023 – 2024**" in output
    assert "**2025-01 – 2026-03**" in output
    assert "3 months" not in output and "2020 – 2021" not in output


@pytest.mark.parametrize(
    ("duration", "is_date"),
    [
        ("2022", True),
        ("2023 – 2024", True),
        ("2024-01 — present", True),
        ("2025-01 - 2025-04", True),
        ("2024-02-29 to 2025-03-01", True),
        ("2019 hours", False),
        ("2023–2024 hours", False),
        ("3 months in 2024", False),
        ("planned for 2024", False),
        ("2024-13", False),
        ("2023-02-29", False),
        ("present", False),
        ("", False),
    ],
)
def test_project_legacy_duration_requires_a_complete_calendar_date_or_range(duration, is_date):
    profile = {"name": "Avery", "projects": [{"name": "Example project", "duration": duration}]}
    content = CvTemplateContent.model_validate({"summary": "Analyst."})
    markdown = render_cv_template(content, profile)
    assert ("**Example project**\n  : **" in markdown) is is_date
    if is_date:
        assert f"  : **{duration}**" in markdown


def test_header_only_draft_does_not_pass_when_selected_sections_have_no_content():
    assert check_template_markdown("# Avery\n") == ["mycvs_no_content_sections"]



def test_source_owned_subjects_certificate_focus_and_experience_chronology() -> None:
    profile = {
        "name": "Avery",
        "education": [{"degree": "Master of Science", "field": "Operations Research",
                       "evidence": [{"kind": "course", "title": "Data Mining", "text": "Data Mining"}]}],
        "experiences": [
            {"role": "Older official title", "start": "2019-06"},
            {"role": "Recent official title", "start": "2021-09"},
        ],
        "certifications": [
            {"name": "Power BI", "evidence": [{"kind": "certification_proof", "title": "Power BI"}]},
            {"name": "Data course", "focus_topics": ["SQL", "Data validation"]},
        ],
        "skills": [{"name": "DAX"}],
    }
    content = CvTemplateContent.model_validate({
        "summary": "M.Sc.-Studentin in Operations Research mit Erfahrung.",
        "education": [{"source_ref": "education-1", "subjects": ["Operations Research", "data mining", "DAX"]}],
        "experience": [
            {"source_ref": "experience-1", "clarifier": "Reporting scope"},
            {"source_ref": "experience-2", "context": "Verified scope"},
        ],
        "certificates": [
            {"source_ref": "certificates-1", "focus": "Power BI, DAX"},
            {"source_ref": "certificates-2", "focus": "SQL, DAX and Data validation"},
        ],
    })
    output = render_cv_template(content, profile)
    assert "M.Sc.-Studium in Operations Research mit Erfahrung." in output
    assert "Relevant subjects: Data Mining" in output
    assert "Relevant subjects: Operations Research" not in output
    assert output.index("**Recent official title**") < output.index("**Older official title**")
    assert "Reporting scope" in output and "**Older official title - Reporting scope**" not in output
    assert output.count("Focus:") == 1 and "Focus: SQL, Data validation" in output
    assert "DAX" not in output
    english = render_cv_template(CvTemplateContent(summary="M.Sc. student in Analytics."), {"name": "Avery"})
    assert "M.Sc. student in Analytics." in english
