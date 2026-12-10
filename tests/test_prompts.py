"""Tests for the shared prompt registry and renderer."""

import pytest

from fitcv.prompts import get_prompt_definition, render_prompt
from fitcv.prompts.loader import load_prompt_template


def test_get_prompt_definition_returns_enrich_extraction_metadata() -> None:
    definition = get_prompt_definition("enrich.extraction.v1")

    assert definition.prompt_id == "enrich.extraction.v1"
    assert definition.stage_id == "enrich"
    assert definition.version == "v1"
    assert definition.template_path.name == "enrich_extraction_v1.md"


def test_get_prompt_definition_returns_ranking_ai_score_metadata() -> None:
    definition = get_prompt_definition("ranking.ai_score.v1")

    assert definition.prompt_id == "ranking.ai_score.v1"
    assert definition.stage_id == "ranking"
    assert definition.version == "v1"
    assert definition.template_path.name == "ranking_ai_score_v1.md"


def test_get_prompt_definition_returns_cv_generation_write_metadata() -> None:
    definition = get_prompt_definition("cv_generation.write.v1")

    assert definition.prompt_id == "cv_generation.write.v1"
    assert definition.stage_id == "cv_generation"
    assert definition.version == "v1"
    assert definition.template_path.name == "cv_generation_write_v1.md"


def test_get_prompt_definition_returns_cv_generation_structured_write_metadata() -> None:
    definition = get_prompt_definition("cv_generation.structured_write.v1")

    assert definition.prompt_id == "cv_generation.structured_write.v1"
    assert definition.stage_id == "cv_generation"
    assert definition.version == "v1"
    assert definition.template_path.name == "cv_generation_structured_write_v1.md"


def test_render_prompt_includes_expected_runtime_context() -> None:
    rendered = render_prompt(
        "enrich.extraction.v1",
        {
            "metadata_block": '{"title": "Data Analyst"}',
            "extraction_schema": '{"required_skills": []}',
            "description": "Need SQL and Python skills.",
        },
    )

    assert rendered.prompt_id == "enrich.extraction.v1"
    assert "Data Analyst" in rendered.text
    assert "required_skills" in rendered.text
    assert "Need SQL and Python skills." in rendered.text


def test_render_prompt_ranking_ai_score_includes_thresholds() -> None:
    rendered = render_prompt(
        "ranking.ai_score.v1",
        {
            "jd_summary": "Data Analyst",
            "candidate_summary": "SQL, Python",
            "evidence_section": "",
            "strong_threshold": "0.7",
            "stretch_threshold": "0.4",
        },
    )

    assert "Data Analyst" in rendered.text
    assert "0.7" in rendered.text
    assert "0.4" in rendered.text


def test_render_prompt_cv_generation_write_includes_sections() -> None:
    rendered = render_prompt(
        "cv_generation.write.v1",
        {
            "title": "Data Analyst",
            "job_context": "Primary job description context.",
            "required_skills": "SQL, Python",
            "selected_evidence": "- Experience",
            "evidence_usage_guidance": "- Use evidence",
            "analysis_summary": "Selected evidence count: 2",
            "constraints": "Do not invent claims.",
            "section_evidence": "(none)",
            "output_template": "## Summary",
            "output_instruction": "Write only the completed CV markdown. Do not add commentary.",
        },
    )

    assert "Data Analyst" in rendered.text
    assert "Do not invent claims." in rendered.text
    assert "## Summary" in rendered.text


def test_render_prompt_cv_generation_structured_write_includes_schema() -> None:
    rendered = render_prompt(
        "cv_generation.structured_write.v1",
        {
            "title": "Data Analyst",
            "job_context": "Primary job description context.",
            "required_skills": "SQL, Python",
            "selected_evidence": "- Experience",
            "allowed_skills": "SQL, Python",
            "allowed_certifications": "(none)",
            "evidence_usage_guidance": "- Use evidence",
            "analysis_summary": "Selected evidence count: 2",
            "constraints": "Do not invent claims.",
            "section_evidence": "(none)",
            "output_template": "## Summary",
            "structured_schema": '{"sections": {}}',
            "output_instruction": "Write only valid JSON matching the schema below.",
        },
    )

    assert "structured JSON document" in rendered.text
    assert "## Structured JSON Schema" in rendered.text
    assert '{"sections": {}}' in rendered.text


def test_structured_cv_writer_guides_concise_grounded_project_descriptions() -> None:
    rendered = render_prompt(
        "cv_generation.structured_write.v1",
        {
            "title": "Data Analyst", "job_context": "Primary job description context.", "required_skills": "SQL, Python",
            "selected_evidence": "- Project evidence", "allowed_skills": "SQL, Python",
            "allowed_certifications": "(none)", "evidence_usage_guidance": "- Use evidence",
            "analysis_summary": "Selected evidence count: 2", "constraints": "Do not invent claims.",
            "section_evidence": "(none)", "output_template": "## Projects",
            "structured_schema": '{"sections": {}}',
            "output_instruction": "Write only valid JSON matching the schema below.",
        },
    )

    assert "one or two sentences totaling fewer than 25 words" in rendered.text
    assert "do not repeat the project title" in rendered.text
    assert "Aim for approximately 580 words overall" in rendered.text
    assert "approximate target, not a hard count" in rendered.text
    assert "Prefer 3 bullets per Experience record" in rendered.text
    assert "one sentence of about 14-18 words" in rendered.text
    assert "Prefer 2 bullets per Project record" in rendered.text

def test_candidate_profile_prompts_name_required_response_collections() -> None:
    baseline = render_prompt(
        "candidate_profile.base_mapping.v1",
        {"payload": '{"source_blocks": []}'},
    )
    derived = render_prompt(
        "candidate_profile.derived_claims.v1",
        {"payload": '{"approved_baseline": {}}'},
    )

    assert '"proposals"' in baseline.text
    assert '"collections"' in baseline.text
    assert '"source_block_ids"' in baseline.text
    assert "company" in baseline.text
    assert "institution" in baseline.text
    assert "name" in baseline.text
    assert '"claims"' in derived.text
    assert '"evidence_refs"' in derived.text


def test_render_prompt_raises_for_missing_required_variables() -> None:
    with pytest.raises(ValueError, match="missing template variables"):
        render_prompt("enrich.extraction.v1", {"description": "Only description"})


def test_get_prompt_definition_rejects_unknown_prompt_id() -> None:
    with pytest.raises(KeyError):
        get_prompt_definition("enrich.extraction.v999")


def test_get_prompt_definition_returns_synonym_triage_metadata() -> None:
    definition = get_prompt_definition("synonym_triage.recommendation.v1")

    assert definition.prompt_id == "synonym_triage.recommendation.v1"
    assert definition.stage_id == "synonym_triage"
    assert definition.version == "v1"
    assert definition.template_path.name == "synonym_triage_recommendation_v1.md"


def test_render_prompt_synonym_triage_includes_only_deterministic_proposal_input() -> None:
    rendered = render_prompt(
        "synonym_triage.recommendation.v1",
        {
            "proposal_json": '{"field":"skill","alias":"gcp","canonical":"google cloud","candidate_canonicals":["google cloud"],"confidence":0.9}',
        },
    )

    assert "You are a synonym triage assistant." in rendered.text
    assert '"alias":"gcp"' in rendered.text
    assert "proposal_id" not in rendered.text
    assert "proposal_status" not in rendered.text
    assert "Timestamp:" not in rendered.text
"""
@meta
type: test
scope: unit
domain: prompts
covers:
  - prompt registry and prompt-loading behavior
excludes:
  - live model inference
tags:
  - fast
  - ci-safe
"""

@pytest.mark.parametrize(
    ("prompt_id", "context", "contract_anchor"),
    [
        (
            "enrich.extraction.v1",
            {
                "metadata_block": "{}",
                "extraction_schema": '{"required_skills": []}',
                "description": "Need SQL.",
            },
            "Return ONLY a valid JSON object",
        ),
        (
            "ranking.ai_score.v2",
            {
                "jd_summary": "Data Analyst",
                "candidate_summary": "SQL",
                "evidence_section": "",
            },
            "Return JSON only",
        ),
        (
            "cv_generation.structured_write.v1",
            {
                "title": "Data Analyst",
                "job_context": "Primary job description context.",
                "required_skills": "SQL",
                "selected_evidence": "- Evidence",
                "allowed_skills": "SQL",
                "allowed_certifications": "(none)",
                "evidence_usage_guidance": "Use evidence",
                "analysis_summary": "Summary",
                "constraints": "Do not invent claims.",
                "section_evidence": "(none)",
                "output_template": "## Summary",
                "structured_schema": '{"sections": {}}',
                "output_instruction": "Write only valid JSON matching the schema below.",
            },
            "## Structured JSON Schema",
        ),
        (
            "synonym_triage.recommendation.v1",
            {"proposal_json": "{}"},
            "Return strict JSON only",
        ),
    ],
)
def test_render_prompt_uses_full_replacement_and_records_bounded_provenance(
    prompt_id: str,
    context: dict[str, str],
    contract_anchor: str,
) -> None:
    default_text = load_prompt_template(get_prompt_definition(prompt_id).template_path)
    replacement = default_text.replace(
        contract_anchor,
        f"Custom instruction.\n\n{contract_anchor}",
        1,
    )
    rendered = render_prompt(
        prompt_id,
        context,
        replacement_text=replacement.replace("\n", "\r\n"),
    )

    normalized = replacement
    assert "Custom instruction." in rendered.text
    assert rendered.customized is True
    assert rendered.replacement_char_count == len(normalized)
    assert rendered.replacement_sha256 == __import__("hashlib").sha256(
        normalized.encode("utf-8")
    ).hexdigest()


def test_render_prompt_without_replacement_keeps_private_provenance_empty() -> None:
    rendered = render_prompt(
        "synonym_triage.recommendation.v1",
        {"proposal_json": "{}"},
    )

    assert rendered.customized is False
    assert rendered.replacement_sha256 is None
    assert rendered.replacement_char_count == 0


def test_render_prompt_rejects_replacement_with_different_variables() -> None:
    default_text = load_prompt_template(
        get_prompt_definition("synonym_triage.recommendation.v1").template_path
    )

    with pytest.raises(ValueError, match="exactly the canonical prompt variables"):
        render_prompt(
            "synonym_triage.recommendation.v1",
            {"proposal_json": "{}"},
            replacement_text=default_text + "\n${unsupported_variable}",
        )
