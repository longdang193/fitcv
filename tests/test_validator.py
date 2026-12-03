"""
@meta
type: test
scope: unit
domain: validator
covers:
  - validate_output: missing section detection, valid flag
  - check_length_constraints: character/line-based page estimate
  - check_chronology: date ordering in source profile experiences
  - check_employer_grounding: invented employer detection in CV text
  - check_project_existence: unknown project detection in CV text
  - check_skill_provenance: skill section validation against candidate knowledge base
  - run_all_validations: aggregated output schema
excludes:
  - Subtle factual errors in bullet text (out of scope for basic grounding)
tags:
  - fast
  - ci-safe
"""

from fitcv.validator import (
    check_chronology,
    check_employer_grounding,
    check_length_constraints,
    check_project_existence,
    check_skill_provenance,
    _extract_skill_section_tokens,
    run_all_validations,
    validate_output,
)


# ── validate_output ───────────────────────────────────────────────────────────

def test_validate_output_catches_missing_sections() -> None:
    cv = "# Name\n## Summary\nHello"
    required_sections = ["Summary", "Skills", "Experience"]
    result = validate_output(cv, required_sections)
    assert result["valid"] is False
    assert "Skills" in result["missing_sections"]
    assert "Experience" in result["missing_sections"]


def test_validate_output_passes_complete_cv() -> None:
    cv = "# Name\n## Summary\nX\n## Skills\nY\n## Experience\nZ"
    required_sections = ["Summary", "Skills", "Experience"]
    result = validate_output(cv, required_sections)
    assert result["valid"] is True
    assert result["missing_sections"] == []


def test_validate_output_rejects_empty_required_list_sections() -> None:
    cv = "# Name\n## Summary\nX\n## Certifications\n\n## Languages\n"
    required_sections = ["Summary", "Certifications", "Languages"]
    result = validate_output(cv, required_sections)
    assert result["valid"] is False
    assert "Certifications" in result["missing_sections"]
    assert "Languages" in result["missing_sections"]


def test_validate_output_accepts_non_empty_required_list_sections() -> None:
    cv = "# Name\n## Summary\nX\n## Certifications\n- Cert A\n## Languages\n- English (C2)"
    required_sections = ["Summary", "Certifications", "Languages"]
    result = validate_output(cv, required_sections)
    assert result["valid"] is True
    assert result["missing_sections"] == []


def test_validate_output_empty_required_sections() -> None:
    """No required sections → always valid."""
    result = validate_output("any text", [])
    assert result["valid"] is True


def test_skill_projection_ignores_combined_certifications_row() -> None:
    cv = "## Skills\n**Analytics:** Python, SQL\n**Certifications:** Azure AI Engineer (Microsoft, Mar 2026)"
    assert _extract_skill_section_tokens(cv) == ["Python", "SQL"]


def test_validate_output_returns_full_schema() -> None:
    """validate_output result must include all schema keys."""
    result = validate_output("# CV\n## Skills\nSQL", ["Skills"])
    for key in ("valid", "missing_sections", "grounding_violations", "skill_violations", "warnings"):
        assert key in result


# ── check_length_constraints ──────────────────────────────────────────────────

def test_check_length_constraints_short_cv_passes() -> None:
    """A short CV (< 2 pages) must pass."""
    cv = "# Name\n## Summary\nShort text."
    assert check_length_constraints(cv, max_pages=2) is True


def test_check_length_constraints_very_long_cv_fails() -> None:
    """A very long CV (>> 2 pages) should fail."""
    cv = "\n".join(f"Line {i}: some content here" for i in range(200))
    assert check_length_constraints(cv, max_pages=2) is False


# ── check_chronology ──────────────────────────────────────────────────────────

def test_check_chronology_ordered_returns_empty() -> None:
    """Chronologically ordered experiences → no violations."""
    experiences = [
        {"start": "2022", "end": "2024"},
        {"start": "2019", "end": "2022"},
    ]
    assert check_chronology(experiences) == []


def test_check_chronology_overlap_returns_violation() -> None:
    """Overlapping dates in source profile experiences → violation message."""
    experiences = [
        {"start": "2019", "end": "2024"},
        {"start": "2022", "end": "2024"},
    ]
    violations = check_chronology(experiences)
    assert len(violations) > 0


def test_check_chronology_missing_dates_no_violation() -> None:
    """Missing start/end → skip (cannot determine ordering)."""
    experiences = [{"role": "DE"}]
    assert check_chronology(experiences) == []


# ── check_employer_grounding ──────────────────────────────────────────────────

def test_check_employer_grounding_catches_invented_employer() -> None:
    """@proves cv_system.analysis-grounded-validation"""
    cv_text = "## Experience\n- Worked at InventedCorp from 2020"
    violations = check_employer_grounding(cv_text, known_employers=["ACME", "TechCo"])
    assert len(violations) > 0
    assert any("InventedCorp" in v for v in violations)

def test_check_employer_grounding_ignores_non_experience_at_phrase() -> None:
    cv_text = (
        "## Skills\nBusiness analysis at Supermarket Points of Sale\n"
        "## Experience\n### Analyst — ACME (2020–2022)"
    )
    assert check_employer_grounding(cv_text, known_employers=["ACME"]) == []


def test_run_all_validations_surfaces_item_scoped_projection_diagnostics() -> None:
    result = run_all_validations(
        "## Summary\nGrounded English summary.\n",
        {"skills": [], "experiences": [], "projects": []},
        {"required_cv_sections": ["Summary"], "cv_max_pages": 2},
        structured_cv={"sections": {"summary": {"text": "Grounded English summary."}},
                       "projection_diagnostics": ["foreign_language_content:experience:exp-1:bullets"]},
    )

    assert "foreign_language_content:experience:exp-1:bullets" in result["warnings"]

def test_empty_summary_after_foreign_language_omission_fails_required_section_policy() -> None:
    result = run_all_validations(
        "",
        {"skills": [], "experiences": [], "projects": []},
        {"required_cv_sections": ["Summary"], "cv_max_pages": 2},
        structured_cv={"schema_version": "test", "preset": "test", "locale": "en", "job_url": "",
                       "fit_classification": "strong", "target_role": "Analyst",
                       "sections": {"header": {}, "summary": {"text": ""}}},
    )

    assert result["valid"] is False
    assert "Summary" in result["missing_sections"]

def test_run_all_validations_rejects_required_skill_without_verified_support() -> None:
    result = run_all_validations(
        "## Skills\nSQL\n",
        {"skills": [{"name": "SQL"}], "experiences": [], "projects": []},
        {
            "required_cv_sections": ["Skills"],
            "cv_max_pages": 2,
            "cv": {"validation": {"allow_profile_skill_outside_selected_evidence": True}},
        },
        analysis_grounding={
            "evidence_payload": [],
            "requirement_coverage": [{
                "requirement": "sql",
                "canonical_skill": "sql",
                "selected_support": "unsupported",
                "supporting_evidence_ids": [],
            }],
        },
    )

    assert any("required skill" in violation.lower() for violation in result["grounding_violations"])


def test_run_all_validations_uses_structured_skills_for_requirement_grounding() -> None:
    result = run_all_validations(
        "## Skills\nSQL · Python\n",
        {"skills": [{"name": "SQL"}, {"name": "Python"}], "experiences": [], "projects": []},
        {
            "required_cv_sections": ["Skills"],
            "cv_max_pages": 2,
            "cv": {"validation": {"allow_profile_skill_outside_selected_evidence": True}},
        },
        structured_cv={"sections": {"skills": {"groups": [{"items": ["SQL", "Python"]}]}}},
        analysis_grounding={
            "evidence_payload": [{"evidence_id": "ev-sql", "skills": ["SQL"]}],
            "requirement_coverage": [
                {
                    "requirement": "Python",
                    "canonical_skill": "python",
                    "selected_support": "unsupported",
                    "supporting_evidence_ids": [],
                }
            ],
        },
    )

    assert any("Python" in violation for violation in result["grounding_violations"])


def test_run_all_validations_accepts_matching_structured_requirement_support() -> None:
    result = run_all_validations(
        "## Skills\nPython\n",
        {"skills": [{"name": "Python"}], "experiences": [], "projects": []},
        {
            "required_cv_sections": ["Skills"],
            "cv_max_pages": 2,
            "cv": {"validation": {"allow_profile_skill_outside_selected_evidence": True}},
        },
        structured_cv={"sections": {"skills": {"groups": [{"items": ["Python"]}]}}},
        analysis_grounding={
            "evidence_payload": [{"evidence_id": "ev-python", "skills": ["Python"]}],
            "selected_evidence_ids": ["ev-python"],
            "requirement_coverage": [
                {
                    "requirement": "Python",
                    "canonical_skill": "python",
                    "selected_support": "verified",
                    "supporting_evidence_ids": ["ev-python"],
                }
            ],
        },
    )

    assert result["grounding_violations"] == []


def test_run_all_validations_rejects_requirement_support_id_with_wrong_skill() -> None:
    result = run_all_validations(
        "## Skills\nSQL\n",
        {"skills": [{"name": "SQL"}], "experiences": [], "projects": []},
        {
            "required_cv_sections": ["Skills"],
            "cv_max_pages": 2,
            "cv": {"validation": {"allow_profile_skill_outside_selected_evidence": True}},
        },
        structured_cv={"sections": {"skills": {"groups": [{"items": ["SQL"]}]}}},
        analysis_grounding={
            "evidence_payload": [{"evidence_id": "ev-python", "skills": ["Python"]}],
            "requirement_coverage": [
                {
                    "requirement": "SQL",
                    "canonical_skill": "sql",
                    "selected_support": "verified",
                    "supporting_evidence_ids": ["ev-python"],
                }
            ],
        },
    )

    assert any("SQL" in violation for violation in result["grounding_violations"])


def test_check_employer_grounding_passes_known_employer() -> None:
    cv_text = "Engineer at ACME (2019–2022)"
    violations = check_employer_grounding(cv_text, known_employers=["ACME"])
    assert violations == []


def test_check_employer_grounding_empty_known_list_returns_no_violations() -> None:
    """Empty known_employers → no grounding check possible → no violations."""
    violations = check_employer_grounding("Worked at Foo", known_employers=[])
    assert violations == []


def test_check_employer_grounding_ignores_great_expectations_tool_name() -> None:
    cv_text = "Used Great Expectations, dbt, and SQL for data quality workflows."
    violations = check_employer_grounding(cv_text, known_employers=["ACME", "TechCo"])
    assert violations == []


def test_check_employer_grounding_skips_project_name_with_em_dash() -> None:
    """Em-dash–separated project titles must not be flagged as employer names."""
    cv_text = (
        "## Projects\n"
        "### FitCV — AI-Powered CV Generation Pipeline\n"
        "Built an end-to-end CV generation system using Python and OpenAI-compatible runtime.\n"
        "## Experience\n"
        "### Data Engineer — ACME (2019–2022)\n"
        "- Built data pipelines"
    )
    violations = check_employer_grounding(cv_text, known_employers=["ACME"])
    assert violations == []


def test_check_employer_grounding_catches_unknown_in_experience_heading() -> None:
    """Unknown employer in Experience heading must be caught."""
    cv_text = (
        "## Experience\n"
        "### Data Engineer — InventedCorp (2020–2022)\n"
        "- Built things\n"
        "### Analyst — ACME (2018–2020)\n"
        "- Did stuff"
    )
    violations = check_employer_grounding(cv_text, known_employers=["ACME"])
    assert len(violations) == 1
    assert "InventedCorp" in violations[0]


# ── check_project_existence ───────────────────────────────────────────────────

def test_check_project_existence_catches_unknown_project() -> None:
    cv_text = "Built the Phantom Pipeline project"
    violations = check_project_existence(cv_text, known_projects=["GA4 Pipeline", "ETL System"])
    assert len(violations) > 0


def test_check_project_existence_passes_known_project() -> None:
    cv_text = "Led the GA4 Pipeline initiative"
    violations = check_project_existence(cv_text, known_projects=["GA4 Pipeline", "ETL System"])
    assert violations == []


def test_check_project_existence_empty_projects_no_violations() -> None:
    """No known_projects → nothing to check → no violations."""
    assert check_project_existence("any text", known_projects=[]) == []


def test_check_project_existence_ignores_generic_pipeline_phrase() -> None:
    cv_text = "Built a sophisticated data pipeline on Google Cloud Platform for analytics."
    violations = check_project_existence(cv_text, known_projects=["GA4 Pipeline", "ETL System"])
    assert violations == []


def test_check_project_existence_ignores_non_project_heading() -> None:
    cv_text = "## Projects\n### Self-Service Product KPI Dashboards\nBuilt analytics assets."
    violations = check_project_existence(cv_text, known_projects=["GA4 Pipeline", "ETL System"])
    assert violations == []


# ── check_skill_provenance ────────────────────────────────────────────────────

def test_check_skill_provenance_catches_unsupported_skill() -> None:
    """Skills section is validated; skill not in candidate knowledge base flagged."""
    cv_text = "## Skills\nSQL, Rust, Python"
    violations = check_skill_provenance(cv_text, candidate_skills=["SQL", "Python"])
    assert any("Rust" in v for v in violations)


def test_check_skill_provenance_passes_known_skills() -> None:
    cv_text = "## Skills\nSQL, Python"
    violations = check_skill_provenance(cv_text, candidate_skills=["SQL", "Python", "BigQuery"])
    assert violations == []


def test_check_skill_provenance_ignores_bullet_text() -> None:
    """Skill-like words in bullet text outside the Skills section must not be flagged."""
    cv_text = "## Experience\n- Built Rust-based tools\n## Skills\nSQL, Python"
    violations = check_skill_provenance(cv_text, candidate_skills=["SQL", "Python"])
    # Rust in bullet text should NOT trigger a violation (Skills section only)
    assert violations == []


def test_check_skill_provenance_accepts_synonym_equivalent_skill() -> None:
    cv_text = "## Skills\nGoogle Analytics"
    violations = check_skill_provenance(cv_text, candidate_skills=["GA4"])
    assert violations == []

def test_check_skill_provenance_ignores_placeholder_tokens() -> None:
    cv_text = "## Skills\nSQL, Not provided in selected evidence, Python"
    violations = check_skill_provenance(cv_text, candidate_skills=["SQL", "Python"])
    assert violations == []


def test_check_skill_provenance_ignores_parenthesized_placeholder_tokens() -> None:
    cv_text = "## Skills\nSQL, (none provided in selected evidence), Python"
    violations = check_skill_provenance(cv_text, candidate_skills=["SQL", "Python"])
    assert violations == []


def test_check_skill_provenance_ignores_punctuated_placeholder_tokens() -> None:
    cv_text = "## Skills\nNot provided."

    assert check_skill_provenance(cv_text, candidate_skills=["SQL"]) == []


def test_check_skill_provenance_ignores_mycvs_metadata_comments() -> None:
    cv_text = (
        "# Jane Doe\n"
        "## Skills\n"
        "SQL\n"
        '<!-- mycvs_v1_audit: {"job_id":"job-1"} -->\n'
        "<!-- mycvs_v1: schema=mycvs_v1; content_sha256="
        + "0" * 64
        + "; handoff=handoff-1 -->\n"
    )

    assert check_skill_provenance(
        cv_text,
        candidate_skills=["SQL"],
        config={"cv": {"renderer": {"strategy": "mycvs_v1"}}},
    ) == []


# ── run_all_validations ───────────────────────────────────────────────────────

# Minimal CV config satisfying the centralized cv.yaml contract.
_CV_CONFIG: dict = {
    "required_cv_sections": ["Summary", "Skills", "Experience"],
    "cv_max_pages": 2,
}


def test_run_all_validations_accepts_mycvs_canonical_section_order() -> None:
    profile = {
        "name": "Candidate",
        "education": [{"institution": "Uni", "degree": "BS"}],
        "experiences": [{"role": "Engineer", "company": "ACME", "start": "2020", "end": "2022"}],
        "projects": [{"name": "Proj"}],
        "certifications": [{"name": "Cert"}],
        "skills": ["Python"],
    }
    structured_cv = {
        "sections": {
            "summary": {"text": "A grounded summary."},
            "education": [{"institution": "Uni"}],
            "experience": [{
                "company": "ACME",
                "role": "Engineer",
                "bullets": ["Built systems", "Improved delivery"],
            }],
            "projects": [{
                "name": "Proj",
                "bullets": ["Built the project", "Led delivery"],
            }],
            "certifications": [{"name": "Cert"}],
            "skills": {"groups": [{"items": ["Python"]}]},
        }
    }
    cv_text = (
        "# Candidate\n"
        "## Summary\nA grounded summary.\n"
        "## Education\nUni\n"
        "## Experience\nACME\n"
        "## Projects\nProj\n"
        "## Certificates\nCert\n"
        "## Skills\nPython\n"
    )
    config = {
        "required_cv_sections": ["Summary", "Education", "Experience", "Projects", "Certificates", "Skills"],
        "cv_max_pages": 2,
        "cv": {"renderer": {"strategy": "mycvs_v1"}, "validation": {"max_pages": 2}},
    }

    result = run_all_validations(cv_text, profile=profile, config=config, structured_cv=structured_cv)

    assert result["valid"] is True
    assert "Required section headings are out of configured order." not in result["markdown_quality_blocking_issues"]


def test_run_all_validations_output_schema() -> None:
    """run_all_validations must return the full schema."""
    profile = {
        "experiences": [{"role": "DE", "company": "ACME", "start": "2020", "end": "2022"}],
        "projects": [{"name": "GA4 Pipeline"}],
        "skills": ["SQL", "Python"],
    }
    cv_text = "# Name\n## Summary\nX\n## Skills\nSQL, Python\n## Experience\nACME"
    result = run_all_validations(cv_text, profile=profile, config=_CV_CONFIG)
    for key in (
        "valid",
        "missing_sections",
        "grounding_violations",
        "skill_violations",
        "warnings",
        "markdown_quality_blocking_issues",
        "markdown_quality_review_flags",
    ):
        assert key in result

def test_run_all_validations_blocks_nonstandard_bullet_markers() -> None:
    profile = {
        "experiences": [{"role": "DE", "company": "ACME", "start": "2020", "end": "2022"}],
        "projects": [{"name": "GA4 Pipeline"}],
        "skills": ["SQL", "Python"],
    }
    cv_text = "# Name\n## Summary\nX\n## Skills\nSQL, Python\n## Experience\n* Built ETL"
    result = run_all_validations(cv_text, profile=profile, config=_CV_CONFIG)
    assert result["valid"] is False
    assert any("bullet marker" in str(item).lower() for item in result["markdown_quality_blocking_issues"])

def test_run_all_validations_flags_shallow_experience_for_review() -> None:
    profile = {
        "experiences": [{"role": "DE", "company": "ACME", "start": "2020", "end": "2022"}],
        "projects": [{"name": "GA4 Pipeline"}],
        "skills": ["SQL", "Python"],
    }
    cv_text = "# Name\n## Summary\nX\n## Skills\nSQL, Python\n## Experience\n- Built ETL"
    result = run_all_validations(
        cv_text,
        profile=profile,
        config=_CV_CONFIG,
        structured_cv={
            "sections": {
                "summary": {"text": "X"},
                "experience": [{"role": "DE", "company": "ACME", "bullets": ["Built ETL"]}],
                "skills": {"groups": [{"items": ["SQL", "Python"]}]},
            }
        },
    )
    assert result["valid"] is True
    assert any("shallow" in str(item).lower() for item in result["markdown_quality_review_flags"])


def test_run_all_validations_length_warning() -> None:
    """Overly long CV adds a warning but does not flip valid=False on its own."""
    profile: dict = {"experiences": [], "projects": [], "skills": ["SQL"]}
    long_cv = "# CV\n## Summary\nX\n## Skills\nSQL\n## Experience\nACME\n" + "\n".join(
        f"- Bullet {i}" for i in range(200)
    )
    result = run_all_validations(long_cv, profile=profile, config=_CV_CONFIG)
    assert any("length" in w.lower() for w in result["warnings"])


def test_run_all_validations_rejects_candidate_name_placeholder() -> None:
    profile = {
        "name": "Real Candidate",
        "experiences": [{"company": "ACME"}],
        "projects": [],
        "skills": ["SQL"],
    }
    cv_text = (
        "# [Candidate Name]\n"
        "## Summary\nGrounded summary\n"
        "## Skills\nSQL\n"
        "## Experience\nEngineer at ACME"
    )

    result = run_all_validations(cv_text, profile=profile, config=_CV_CONFIG)

    assert result["valid"] is False
    assert any("Candidate Name" in violation for violation in result["grounding_violations"])


def test_run_all_validations_rejects_plain_candidate_name_header() -> None:
    profile = {
        "name": "Real Candidate",
        "experiences": [{"company": "ACME"}],
        "projects": [],
        "skills": ["SQL"],
    }
    cv_text = (
        "# Candidate Name\n"
        "## Summary\nGrounded summary\n"
        "## Skills\nSQL\n"
        "## Experience\nEngineer at ACME"
    )

    result = run_all_validations(cv_text, profile=profile, config=_CV_CONFIG)

    assert result["valid"] is False
    assert any("Candidate Name" in violation for violation in result["grounding_violations"])


def test_run_all_validations_rejects_candidate_name_in_structured_header() -> None:
    profile = {
        "name": "Real Candidate",
        "experiences": [{"company": "ACME"}],
        "projects": [],
        "skills": ["SQL"],
    }
    cv_text = (
        "# Real Candidate\n"
        "## Summary\nGrounded summary\n"
        "## Skills\nSQL\n"
        "## Experience\nEngineer at ACME"
    )
    structured_cv = {
        "schema_version": "cv_doc_v1",
        "preset": "europass",
        "locale": "en",
        "sections": {
            "header": {"name": "Candidate Name", "title": "Data Analyst", "location": None, "contact": {}},
            "summary": {"text": "Grounded summary"},
            "experience": [{"role": "Engineer", "company": "ACME"}],
            "projects": [],
            "education": [],
            "skills": {"groups": [{"label": "Core", "items": ["SQL"]}]},
            "certifications": [],
            "publications": [],
            "languages": [],
        },
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=_CV_CONFIG,
        structured_cv=structured_cv,
    )

    assert result["valid"] is False
    assert any("Candidate Name" in violation for violation in result["grounding_violations"])


def test_run_all_validations_accepts_real_candidate_name_header() -> None:
    profile = {
        "name": "Jane Doe",
        "experiences": [{"company": "ACME"}],
        "projects": [],
        "skills": ["SQL"],
    }
    cv_text = (
        "# Jane Doe\n"
        "## Summary\nGrounded summary\n"
        "## Skills\nSQL\n"
        "## Experience\nEngineer at ACME"
    )
    structured_cv = {
        "schema_version": "cv_doc_v1",
        "preset": "europass",
        "locale": "en",
        "sections": {
            "header": {"name": "Jane Doe", "title": "Data Analyst", "location": None, "contact": {}},
            "summary": {"text": "Grounded summary"},
            "experience": [{"role": "Engineer", "company": "ACME"}],
            "projects": [],
            "education": [],
            "skills": {"groups": [{"label": "Core", "items": ["SQL"]}]},
            "certifications": [],
            "publications": [],
            "languages": [],
        },
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=_CV_CONFIG,
        structured_cv=structured_cv,
    )

    assert result["valid"] is True
    assert result["grounding_violations"] == []


def test_run_all_validations_accepts_skill_dicts_in_profile() -> None:
    profile = {
        "experiences": [{"role": "DE", "company": "ACME", "start": "2020", "end": "2022"}],
        "projects": [{"name": "GA4 Pipeline"}],
        "skills": [
            {"name": "SQL", "level": "advanced"},
            {"name": "Python", "level": "advanced"},
        ],
    }
    cv_text = "# Name\n## Summary\nX\n## Skills\nSQL, Python\n## Experience\nEngineer at ACME"

    result = run_all_validations(cv_text, profile=profile, config=_CV_CONFIG)

    assert result["skill_violations"] == []


def test_run_all_validations_uses_flattened_profile_skills() -> None:
    profile = {
        "experiences": [{
            "role": "DE",
            "company": "ACME",
            "start": "2020",
            "end": "2022",
            "bullets": [{"text": "Built pipelines", "skills": ["ETL", "CI/CD"]}],
        }],
        "projects": [{"name": "FitCV Pipeline", "skills": ["Gemini", "Great Expectations"]}],
        "skills": [{"name": "SQL", "level": "advanced"}],
    }
    cv_text = "# Name\n## Summary\nX\n## Skills\nSQL, ETL, CI/CD, Gemini, Great Expectations\n## Experience\nEngineer at ACME"

    result = run_all_validations(cv_text, profile=profile, config=_CV_CONFIG)

    assert result["skill_violations"] == []


# ── preset-based config reads ──────────────────────────────────────────────────

def test_run_all_validations_reads_required_sections_from_nested_cv() -> None:
    """run_all_validations must derive required sections from cv.composition."""
    cv_text = "# Name\n## Summary\nX\n## Skills\nSQL"
    profile = {"experiences": [], "projects": [], "skills": ["SQL"]}
    # Composition: summary and skills are enabled, only skills is required
    nested_config = {
        "cv": {
            "preset": "europass",
            "composition": {
                "summary": {"enabled": True},       # enabled but not required
                "skills": {"enabled": True, "required": True},  # required
            },
            "content_rules": {"evidence_grounded_only": True},
            "validation": {"max_pages": 2},
        },
        # Compatibility projection should make flat key available
        "required_cv_sections": ["Skills"],
        "cv_max_pages": 2,
    }
    result = run_all_validations(
        cv_text,
        profile=profile,
        config=nested_config,
        structured_cv={"sections": {"skills": {"groups": [{"items": ["SQL"]}]}}},
    )
    # Missing Summary is OK (it's enabled but not required), Skills is present
    assert result["valid"] is True
    assert "Summary" not in result["missing_sections"]


def test_run_all_validations_flags_empty_required_summary_from_structured_cv() -> None:
    cv_text = "# Name\n## Summary\n\n## Skills\nSQL\n## Experience\nACME"
    profile = {"experiences": [], "projects": [], "skills": ["SQL"]}
    structured_cv = {
        "schema_version": "cv_doc_v1",
        "preset": "europass",
        "locale": "en",
        "job_url": "https://example.com/jobs/1",
        "fit_classification": "strong",
        "target_role": "Data Analyst",
        "sections": {
            "header": {"name": "Jane Doe", "title": "Data Analyst", "location": None, "contact": {}},
            "summary": {"text": ""},
            "experience": [{"role": "Analyst", "company": "ACME"}],
            "projects": [],
            "education": [],
            "skills": {"groups": [{"label": "Core", "items": ["SQL"]}]},
            "certifications": [],
            "publications": [],
            "languages": [],
        },
    }
    nested_config = {
        "cv": {
            "preset": "europass",
            "composition": {
                "summary": {"enabled": True, "required": True},
                "skills": {"enabled": True, "required": True},
                "experience": {"enabled": True, "required": True},
            },
            "content_rules": {"evidence_grounded_only": True},
            "validation": {"max_pages": 2},
        },
        "required_cv_sections": ["Summary", "Skills", "Experience"],
        "cv_max_pages": 2,
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=nested_config,
        structured_cv=structured_cv,
    )

    assert result["valid"] is False
    assert "Summary" in result["missing_sections"]


def test_run_all_validations_omits_empty_mycvs_sections_without_placeholders() -> None:
    profile = {
        "name": "Jane Doe",
        "experiences": [{"role": "Analyst", "company": "ACME"}],
        "projects": [],
        "education": [],
        "certifications": [],
        "languages": [],
        "skills": [],
    }
    cv_text = "# Jane Doe\n## Summary\nGrounded summary.\n## Experience\n- Analyst — ACME\n"
    structured_cv = {
        "sections": {
            "summary": {"text": "Grounded summary."},
            "experience": [{"role": "Analyst", "company": "ACME"}],
            "projects": [],
            "education": [],
            "skills": {"groups": []},
            "certifications": [],
            "languages": [],
        }
    }
    config = {
        "required_cv_sections": ["Summary", "Education", "Experience", "Projects", "Certifications", "Skills"],
        "cv_max_pages": 2,
        "cv": {"renderer": {"strategy": "mycvs_v1"}},
    }

    result = run_all_validations(cv_text, profile=profile, config=config, structured_cv=structured_cv)

    assert result["valid"] is True
    assert result["missing_sections"] == []
    assert "Not provided" not in cv_text


def test_run_all_validations_uses_source_driven_mycvs_presence_over_legacy_config_sections() -> None:
    profile = {
        "name": "Jane Doe",
        "experiences": [{"role": "Analyst", "company": "ACME"}],
        "projects": [],
        "education": [],
        "languages": [],
        "skills": ["SQL"],
        "certifications": [],
    }
    cv_text = (
        "# Jane Doe\n"
        "## Summary\nGrounded summary.\n"
        "## Experience\n- Analyst — ACME\n"
        "## Skills\nSQL\n"
    )
    config = {
        "required_cv_sections": [
            "Summary",
            "Education",
            "Experience",
            "Projects",
            "Certifications",
            "Languages",
            "Skills",
        ],
        "cv_max_pages": 2,
        "cv": {"renderer": {"strategy": "mycvs_v1"}},
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=config,
        structured_cv={"sections": {"skills": {"groups": [{"items": ["SQL"]}]}}},
    )

    assert result["valid"] is True
    assert result["missing_sections"] == []
    assert result["skill_violations"] == []

def test_run_all_validations_reads_max_pages_from_nested_cv() -> None:
    """run_all_validations must read cv.validation.max_pages from nested config.

    Verifies that when only the nested key is provided (flat key absent),
    length checking still functions correctly.
    """
    # A CV with 200 lines — exceeds both max_pages=2 (110 lines) and max_pages=1 (55 lines)
    long_cv = "# Name\n" + "\n".join(f"Line {i}" for i in range(200))
    profile = {"experiences": [], "projects": [], "skills": []}
    # Only nested key — no flat cv_max_pages in this config
    nested_only_config = {
        "cv": {
            "validation": {"max_pages": 2},
        },
        "required_cv_sections": [],
    }
    result = run_all_validations(long_cv, profile=profile, config=nested_only_config)
    # Should have a length warning (200 lines > 2*55=110 lines)
    assert any("length" in w.lower() for w in result["warnings"]), (
        f"Expected length warning for 200-line CV with max_pages=2, got: {result['warnings']}"
    )


def test_run_all_validations_uses_content_rules_from_nested_cv() -> None:
    """run_all_validations should accept the content_rules block from nested cv config."""
    cv_text = "# Name\n## Summary\nX\n## Skills\nSQL"
    profile = {"experiences": [], "projects": [], "skills": ["SQL"]}
    nested_config = {
        "cv": {
            "composition": {
                "summary": {"enabled": True},
                "skills": {"enabled": True, "required": True},
            },
            "content_rules": {
                "evidence_grounded_only": True,
                "align_jd_terminology": True,
            },
            "validation": {"max_pages": 2},
        },
        "required_cv_sections": ["Skills"],
        "cv_max_pages": 2,
    }
    result = run_all_validations(cv_text, profile=profile, config=nested_config)
    # content_rules are informational in this validator pass;
    # the key check is that nested cv is accepted without error
    assert "content_rules" not in result.get("errors", [])


def test_run_all_validations_flags_profile_true_employer_not_selected_by_analysis_evidence() -> None:
    profile = {
        "experiences": [
            {"role": "Data Analyst", "company": "ACME"},
            {"role": "Data Engineer", "company": "FintechCo"},
        ],
        "projects": [],
        "skills": ["SQL", "Python"],
    }
    cv_text = (
        "# Name\n"
        "## Summary\nGrounded summary\n"
        "## Skills\nSQL\n"
        "## Experience\n"
        "### Data Engineer — FintechCo (2022–2024)\n"
        "- Built reporting workflows\n"
    )
    analysis_grounding = {
        "evidence_payload": [
            {
                "evidence_id": "exp-acme",
                "evidence_type": "experience_entry",
                "company": "ACME",
                "role": "Data Analyst",
                "skills": ["SQL"],
            }
        ],
        "evidence_selection_summary": {"selected_evidence_ids": ["exp-acme"]},
        "analysis_input_summary": {"job_family": "analytics"},
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=_CV_CONFIG,
        analysis_grounding=analysis_grounding,
    )

    assert result["valid"] is False
    assert any("selected evidence" in message.lower() for message in result["grounding_violations"])
    assert any("FintechCo" in message for message in result["deterministic_grounding_violations"])


def test_run_all_validations_ignores_unselected_payload_rows_for_selected_evidence_checks() -> None:
    profile = {
        "experiences": [
            {"role": "Data Analyst", "company": "ACME"},
            {"role": "Data Engineer", "company": "FintechCo"},
        ],
        "projects": [],
        "skills": ["SQL", "Python"],
    }
    cv_text = (
        "# Name\n"
        "## Summary\nGrounded summary\n"
        "## Skills\nSQL\n"
        "## Experience\n"
        "Engineer at FintechCo\n"
        "- Built reporting workflows\n"
    )
    analysis_grounding = {
        "evidence_payload": [
            {
                "evidence_id": "exp-acme",
                "evidence_type": "experience_entry",
                "company": "ACME",
                "role": "Data Analyst",
                "skills": ["SQL"],
            },
            {
                "evidence_id": "exp-fintech",
                "evidence_type": "experience_entry",
                "company": "FintechCo",
                "role": "Data Engineer",
                "skills": ["SQL"],
            },
        ],
        "evidence_selection_summary": {"selected_evidence_ids": ["exp-acme"]},
        "analysis_input_summary": {"job_family": "analytics"},
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=_CV_CONFIG,
        analysis_grounding=analysis_grounding,
    )

    assert result["valid"] is False
    assert any("FintechCo" in message for message in result["deterministic_grounding_violations"])

def test_run_all_validations_falls_back_to_payload_when_selected_ids_are_missing() -> None:
    profile = {
        "experiences": [{"role": "Data Engineer", "company": "FintechCo"}],
        "projects": [],
        "skills": ["SQL"],
    }
    cv_text = (
        "# Name\n"
        "## Summary\nGrounded summary\n"
        "## Skills\nSQL\n"
        "## Experience\n"
        "Engineer at FintechCo\n"
        "- Built reporting workflows\n"
    )
    analysis_grounding = {
        "evidence_payload": [
            {
                "evidence_id": "exp-fintech",
                "evidence_type": "experience_entry",
                "company": "FintechCo",
                "role": "Data Engineer",
                "skills": ["SQL"],
                "bullets": ["Built reporting workflows"],
            }
        ],
        "analysis_input_summary": {"job_family": "analytics"},
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=_CV_CONFIG,
        structured_cv={
            "sections": {
                "summary": {"text": "Grounded summary"},
                "experience": [{"role": "Data Engineer", "company": "FintechCo", "bullets": ["Built reporting workflows"]}],
                "skills": {"groups": [{"items": ["SQL"]}]},
            }
        },
        analysis_grounding=analysis_grounding,
    )

    assert result["valid"] is True
    assert result["deterministic_grounding_violations"] == []

def test_run_all_validations_relaxes_missing_skills_when_selected_evidence_has_no_skills() -> None:
    profile = {
        "experiences": [{"role": "Data Analyst", "company": "ACME"}],
        "projects": [],
        "skills": ["SQL", "Python"],
    }
    cv_text = (
        "# Name\n"
        "## Summary\nGrounded summary\n"
        "## Experience\n"
        "Data Analyst at ACME\n"
        "- Built reporting workflows\n"
    )
    analysis_grounding = {
        "evidence_payload": [
            {
                "evidence_id": "exp-acme",
                "evidence_type": "experience_entry",
                "company": "ACME",
                "role": "Data Analyst",
                "skills": [],
            }
        ],
        "evidence_selection_summary": {"selected_evidence_ids": ["exp-acme"]},
        "analysis_input_summary": {"job_family": "analytics"},
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=_CV_CONFIG,
        analysis_grounding=analysis_grounding,
    )

    assert "Skills" not in result["missing_sections"]
    assert any("Relaxed missing Skills section" in msg for msg in result["warnings"])

def test_run_all_validations_supports_semantically_close_soft_claim_from_selected_evidence() -> None:
    profile = {
        "experiences": [{"role": "Data Analyst", "company": "ACME"}],
        "projects": [],
        "skills": ["SQL", "Python", "Power BI"],
    }
    cv_text = (
        "# Name\n"
        "## Summary\nDelivered stakeholder-facing dashboards and reporting workflows for retail analytics teams.\n"
        "## Skills\nSQL, Power BI\n"
        "## Experience\n"
        "### Data Analyst — ACME (2022–2024)\n"
        "- Built reporting dashboards for business stakeholders.\n"
    )
    analysis_grounding = {
        "evidence_payload": [
                {
                    "evidence_id": "exp-acme",
                    "evidence_type": "experience_entry",
                    "company": "ACME",
                    "role": "",
                    "skills": ["SQL", "Power BI"],
                    "bullets": [
                        "Maintained Power BI dashboards for sales and inventory reporting.",
                    ],
                }
            ],
        "evidence_selection_summary": {"selected_evidence_ids": ["exp-acme"]},
        "analysis_input_summary": {"job_family": "analytics"},
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=_CV_CONFIG,
        structured_cv={
            "sections": {
                "summary": {"text": "Delivered stakeholder-facing dashboards and reporting workflows."},
                "experience": [{"role": "Data Analyst", "company": "ACME", "bullets": ["Built reporting dashboards"]}],
                "skills": {"groups": [{"items": ["SQL", "Power BI"]}]},
            }
        },
        analysis_grounding=analysis_grounding,
    )

    assert result["valid"] is True
    assert result["semantic_grounding_violations"] == []
    assert result["support_source_summary"]["semantic_supported_soft_claims"] >= 1


def test_run_all_validations_accepts_power_bi_display_alias_of_profile_skill() -> None:
    result = run_all_validations(
        "## Summary\nAnalyst.\n## Skills\nPower BI\n## Experience\nAnalyst\n",
        profile={"skills": [{"name": "Microsoft Power BI"}], "experiences": [], "projects": []},
        config=_CV_CONFIG,
        structured_cv={"sections": {"skills": {"groups": [{"items": ["Power BI"]}]}}},
    )

    assert not any("Structured skill 'power bi'" in item for item in result["skill_violations"])

def test_run_all_validations_rejects_unresolved_template_placeholders() -> None:
    profile = {
        "experiences": [{"role": "Data Analyst", "company": "ACME"}],
        "projects": [],
        "skills": ["SQL", "Python"],
    }
    cv_text = (
        "# [Your Name]\n"
        "## Summary\nAnalyst with SQL and Python experience.\n"
        "## Skills\nSQL, Python\n"
        "## Experience\n"
        "### Data Analyst — ACME (2022–2024)\n"
        "- Built reporting workflows.\n"
    )

    result = run_all_validations(cv_text, profile=profile, config=_CV_CONFIG)

    assert result["valid"] is False
    assert any("[Your Name]" in message for message in result["grounding_violations"])


def test_run_all_validations_flags_synthetic_education_rows() -> None:
    profile = {
        "experiences": [{"role": "Data Analyst", "company": "ACME"}],
        "projects": [],
        "skills": ["SQL", "Python"],
    }
    cv_text = (
        "# Jane Doe\n"
        "## Summary\nAnalyst with SQL and Python experience.\n"
        "## Skills\nSQL, Python\n"
        "## Experience\n"
        "### Data Analyst — ACME (2022–2024)\n"
        "- Built reporting workflows.\n"
    )
    structured_cv = {
        "sections": {
            "education": [
                {
                    "degree": "Not specified",
                    "institution": "None",
                    "field": None,
                    "start": "None",
                    "end": "None",
                }
            ]
        }
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=_CV_CONFIG,
        structured_cv=structured_cv,
    )

    assert result["valid"] is False
    assert any(
        "Synthetic Education row detected" in message
        for message in result["grounding_violations"]
    )

def test_run_all_validations_skips_missing_certifications_when_profile_has_no_meaningful_rows() -> None:
    profile = {
        "experiences": [{"role": "Data Analyst", "company": "ACME"}],
        "projects": [],
        "skills": ["SQL", "Python"],
        "certifications": [{"name": "None", "issuer": "None", "year": "None"}],
    }
    cv_text = (
        "# Jane Doe\n"
        "## Summary\nGrounded summary.\n"
        "## Skills\nSQL, Python\n"
        "## Experience\n"
        "### Data Analyst — ACME (2022–2024)\n"
        "- Built reporting workflows.\n"
    )
    structured_cv = {
        "sections": {
            "summary": {"text": "Grounded summary."},
            "skills": {"groups": [{"label": "Core", "items": ["SQL", "Python"]}]},
            "experience": [{"role": "Data Analyst", "company": "ACME"}],
            "certifications": [],
        }
    }
    config = {
        "cv": {
            "composition": {
                "summary": {"enabled": True, "required": True},
                "skills": {"enabled": True, "required": True},
                "experience": {"enabled": True, "required": True},
                "certifications": {"enabled": True, "required": True},
            },
            "validation": {"max_pages": 2},
            "content_rules": {"evidence_grounded_only": True},
        },
        "required_cv_sections": ["Summary", "Skills", "Experience", "Certifications"],
        "cv_max_pages": 2,
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=config,
        structured_cv=structured_cv,
    )

    assert "Certifications" not in result["missing_sections"]


def test_run_all_validations_uses_canonical_certifications_without_selected_evidence() -> None:
    profile = {
        "experiences": [{"role": "Data Analyst", "company": "ACME"}],
        "projects": [],
        "skills": ["SQL", "Python"],
        "certifications": [{"name": "Google Data Analytics", "issuer": "Google", "year": "2023"}],
    }
    cv_text = (
        "# Jane Doe\n"
        "## Summary\nGrounded summary.\n"
        "## Skills\nSQL, Python\n"
        "## Experience\n"
        "### Data Analyst — ACME (2022–2024)\n"
        "- Built reporting workflows.\n"
        "## Certifications\nGoogle Data Analytics — Google (2023)\n"
    )
    structured_cv = {
        "sections": {
            "summary": {"text": "Grounded summary."},
            "skills": {"groups": [{"label": "Core", "items": ["SQL", "Python"]}]},
            "experience": [{"role": "Data Analyst", "company": "ACME"}],
            "certifications": [{"name": "Google Data Analytics", "issuer": "Google", "year": "2023"}],
        }
    }
    config = {
        "cv": {
            "composition": {
                "summary": {"enabled": True, "required": True},
                "skills": {"enabled": True, "required": True},
                "experience": {"enabled": True, "required": True},
                "certifications": {"enabled": True, "required": True},
            },
            "validation": {"max_pages": 2},
            "content_rules": {"evidence_grounded_only": True},
        },
        "required_cv_sections": ["Summary", "Skills", "Experience", "Certifications"],
        "cv_max_pages": 2,
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=config,
        structured_cv=structured_cv,
    )

    assert "Certifications" not in result["missing_sections"]


def test_run_all_validations_flags_synthetic_non_education_rows() -> None:
    profile = {
        "experiences": [{"role": "Data Analyst", "company": "ACME"}],
        "projects": [],
        "skills": ["SQL", "Python"],
    }
    cv_text = (
        "# Jane Doe\n"
        "## Summary\nAnalyst with SQL and Python experience.\n"
        "## Skills\nSQL, Python\n"
        "## Experience\n"
        "### Data Analyst — ACME (2022–2024)\n"
        "- Built reporting workflows.\n"
    )
    structured_cv = {
        "sections": {
            "projects": [{"name": "Not specified", "context": "None", "bullets": ["None"]}],
            "certifications": [{"name": "None", "issuer": "None", "year": "None"}],
            "publications": [{"title": "Not provided", "publisher": "None", "year": "None"}],
            "languages": [{"name": "None", "level": "None"}],
        }
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=_CV_CONFIG,
        structured_cv=structured_cv,
    )

    assert result["valid"] is False
    assert any("Synthetic Projects row detected" in message for message in result["grounding_violations"])
    assert any("Synthetic Certifications row detected" in message for message in result["grounding_violations"])
    assert any("Synthetic Publications row detected" in message for message in result["grounding_violations"])
    assert any("Synthetic Languages row detected" in message for message in result["grounding_violations"])

def test_run_all_validations_flags_synthetic_experience_rows() -> None:
    profile = {
        "experiences": [{"role": "Data Analyst", "company": "ACME"}],
        "projects": [],
        "skills": ["SQL", "Python"],
    }
    cv_text = (
        "# Jane Doe\n"
        "## Summary\nAnalyst with SQL and Python experience.\n"
        "## Skills\nSQL, Python\n"
        "## Experience\n"
        "### Data Analyst — ACME (2022–2024)\n"
        "- Built reporting workflows.\n"
    )
    structured_cv = {
        "sections": {
            "experience": [
                {
                    "role": "None",
                    "company": "None",
                    "start": "None",
                    "end": "None",
                    "location": "None",
                    "bullets": ["None"],
                }
            ],
        }
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=_CV_CONFIG,
        structured_cv=structured_cv,
    )

    assert result["valid"] is False
    assert any("Synthetic Experience row detected" in message for message in result["grounding_violations"])


def test_mycvs_allows_canonical_skills_and_profile_bullets_outside_selected_evidence() -> None:
    profile = {
        "name": "Jane Doe",
        "experiences": [{
            "role": "Data Analyst",
            "company": "ACME",
            "bullets": [{
                "text": "Centralized business definitions in modular BigQuery SQL models so downstream reports can draw from consistent data."
            }],
        }],
        "projects": [],
        "education": [],
        "certifications": [],
        "skills": ["SQL", "Python"],
    }
    cv_text = (
        "# Jane Doe\n"
        "## Summary\nData analyst with grounded reporting experience.\n"
        "## Experience\n"
        "### Data Analyst — ACME\n"
        "- Centralized business definitions in modular BigQuery SQL models so downstream reports can draw from consistent data.\n"
        "## Skills\nSQL, Python\n"
    )
    config = {
        "required_cv_sections": ["Summary", "Experience", "Skills"],
        "cv_max_pages": 1,
        "cv": {"renderer": {"strategy": "mycvs_v1"}},
    }
    analysis_grounding = {
        "evidence_payload": [{
            "evidence_id": "ev-unrelated",
            "evidence_type": "education_entry",
            "institution": "Example University",
        }],
        "evidence_selection_summary": {"selected_evidence_ids": ["ev-unrelated"]},
    }

    result = run_all_validations(
        cv_text,
        profile=profile,
        config=config,
        structured_cv={
            "sections": {
                "summary": {"text": "X"},
                "experience": [{"role": "DE", "company": "ACME", "bullets": ["Built ETL"]}],
                "skills": {"groups": [{"items": ["SQL", "Python"]}]},
            }
        },
        analysis_grounding=analysis_grounding,
    )

    assert result["valid"] is True
    assert result["grounding_violations"] == []
    assert result["skill_violations"] == []
