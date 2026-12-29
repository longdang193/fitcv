"""Regression controls for PR #235 source-scope and advisory review."""
import json

import pytest

from fitcv.ai_score import build_ranking_job_input
from test_source_attested_requirements import clause, job, run


def without_block(oid, text, **kwargs):
    row = clause(oid, text, **kwargs)
    row.pop("source_block_id")
    return row


def group_without_blocks(parent, left="Python", right="SQL", operator="OR"):
    return [
        without_block("group", parent, compound_operator=operator, child_occurrence_ids=["left", "right"]),
        without_block("left", left, kind="required_skill", skill=left),
        without_block("right", right, kind="required_skill", skill=right),
    ]


@pytest.mark.parametrize("source", [
    "Python or SQL and Kubernetes",
    "Preferred skills:\nPython or SQL",
    "No Python or SQL required",
    "Python or SQL\nis not required",
])
def test_omitting_block_id_cannot_bypass_top_level_scope(source):
    j = job(source, group_without_blocks("Python or SQL"))
    assert all(c["source_grounding"] == "unverified" for c in j["mandatory_clauses"])
    result = run(j)
    assert result["coverage"]["required"]["supported"] == 0


@pytest.mark.parametrize("operator,connector,expected", [("AND", "and", "P"), ("OR", "or", "S")])
def test_valid_complete_groups_without_block_are_still_supported(operator, connector, expected):
    source = f"Python {connector} Kubernetes"
    j = job(source, group_without_blocks(source, "Python", "Kubernetes", operator))
    assert all(c["source_grounding"] == "verified" for c in j["mandatory_clauses"])
    result = run(j)
    assert next(s for s in result["coverage"]["states"] if s["occurrence_id"] == "group")["state"] == expected


def test_numeric_comparison_and_independent_optional_suffix_not_scope_negation_without_block():
    source = "Enrollment or graduation not more than 6 months ago"
    j = job(source, [
        without_block("group", source, kind="education", compound_operator="OR", child_occurrence_ids=["a", "b"]),
        without_block("a", "Enrollment", kind="education"),
        without_block("b", "graduation not more than 6 months ago", kind="education"),
    ])
    assert all(c["source_grounding"] == "verified" for c in j["mandatory_clauses"])
    source = "Requirements:\nConfident in Excel or Google Sheets; Jira skills are advantageous."
    j = job(source, group_without_blocks("Confident in Excel or Google Sheets", "Excel", "Google Sheets"))
    assert all(c["source_grounding"] == "verified" for c in j["mandatory_clauses"])
    assert "coverage_warning:unquoted_candidate_blocks:B2" not in j["enrichment_diagnostics"]


@pytest.mark.parametrize("quote", ["Python", "Kubernetes"])
def test_partially_covered_candidate_block_is_advisory_in_ranking(quote):
    j = job("Requirements:\nPython and Kubernetes", [
        without_block("partial", quote, kind="required_skill", skill=quote),
    ])
    assert "coverage_warning:unquoted_candidate_blocks:B2" in j["enrichment_diagnostics"]
    data = json.loads(build_ranking_job_input(j, {})["job_requirements"])
    assert data["unverified_source_clauses"] == ["Python and Kubernetes"]
    assert data["extraction_uncertainty"]["unquoted_candidate_block_count"] == 1
    assert all(c.get("value") != "Python and Kubernetes" for c in data["mandatory_clauses"])


def test_covered_leaf_spans_cannot_hide_missing_connectors():
    j = job("Requirements:\nPython or Kubernetes", [
        without_block("a", "Python", kind="required_skill", skill="Python"),
        without_block("b", "Kubernetes", kind="required_skill", skill="Kubernetes"),
    ])
    assert "coverage_warning:unquoted_candidate_blocks:B2" in j["enrichment_diagnostics"]


@pytest.mark.parametrize("prefix", ["\u2022 ", "- ", "1. ", "\u2022 Last but not least: "])
def test_formatting_or_discourse_prefix_is_not_missing_requirement(prefix):
    source = f"Requirements:\n{prefix}Python."
    j = job(source, [without_block("py", "Python", kind="required_skill", skill="Python")])
    assert not j["enrichment_diagnostics"]


def test_adjacent_verified_propositions_cover_block_without_warning():
    j = job("Requirements:\nPython. Kubernetes.", [
        without_block("a", "Python", kind="required_skill", skill="Python"),
        without_block("b", "Kubernetes", kind="required_skill", skill="Kubernetes"),
    ])
    assert not j["enrichment_diagnostics"]


def test_legacy_group_without_block_is_not_newly_gated():
    from fitcv.enrich import merge_scraped_and_enriched, parse_extraction_response
    parsed = parse_extraction_response(json.dumps({"mandatory_clauses": group_without_blocks("Python or SQL")}), {})
    assert not parsed["errors"]
    # Genuine legacy provider responses have no experimental scope metadata.
    for row in parsed["parsed"]["mandatory_clauses"]:
        row.pop("scope_kind", None)
    legacy = merge_scraped_and_enriched(
        {"job_url": "https://example.test/jobs/123", "title": "Intern", "description": "Python or SQL and Kubernetes"},
        parsed["parsed"], {},
    )
    assert all(c["source_grounding"] == "verified" for c in legacy["mandatory_clauses"])
    assert "required_skill_proof_mode" not in legacy


def test_omitting_both_metadata_fields_and_using_exact_offsets_does_not_opt_out():
    source = "Requirements:\nPython or SQL and Kubernetes"
    records = group_without_blocks("Python or SQL")
    for row in records:
        row.pop("scope_kind")
        row["source_start"] = source.index(row["source_text"])
        row["source_end"] = row["source_start"] + len(row["source_text"])
    j = job(source, records)
    assert all(c["source_grounding"] == "unverified" for c in j["mandatory_clauses"])
    assert "coverage_warning:unquoted_candidate_blocks:B2" in j["enrichment_diagnostics"]
    ranking = json.loads(build_ranking_job_input(j, {})["job_requirements"])
    assert ranking["unverified_source_clauses"] == ["Python or SQL and Kubernetes"]


def test_partial_warning_survives_reuse_of_application_owned_mode_without_prompt_config():
    from fitcv.enrich import merge_scraped_and_enriched
    source = "Requirements:\nPython and Kubernetes"
    item = without_block("partial", "Python", kind="required_skill", skill="Python")
    item.pop("scope_kind")
    j = job(source, [item])
    assert "coverage_warning:unquoted_candidate_blocks:B2" in j["enrichment_diagnostics"]
    rehydrated = merge_scraped_and_enriched({"job_url": j["job_url"], "description": source}, j, {})
    assert rehydrated["enrichment_diagnostics"] == j["enrichment_diagnostics"]
    ranking = json.loads(build_ranking_job_input(rehydrated, {})["job_requirements"])
    assert ranking["unverified_source_clauses"] == ["Python and Kubernetes"]


def test_partial_warning_does_not_change_default_legacy_overlap_behavior():
    from fitcv.enrich import merge_scraped_and_enriched, parse_extraction_response
    item = clause("py", "Python", "B2", kind="required_skill", skill="Python")
    parsed = parse_extraction_response(json.dumps({"mandatory_clauses": [item]}), {})
    legacy = merge_scraped_and_enriched({"description": "Requirements:\nPython and Kubernetes"}, parsed["parsed"], {})
    assert not legacy["enrichment_diagnostics"]
    assert "required_skill_proof_mode" not in legacy


def test_verified_compound_parent_wording_is_the_authoritative_source_quote():
    source = "Python or SQL"
    records = group_without_blocks(source)
    records[0]["value"] = "Kubernetes or Rust"
    j = job(source, records)
    parent = next(c for c in j["mandatory_clauses"] if c["occurrence_id"] == "group")
    assert parent["source_grounding"] == "verified"
    assert parent["value"] == source
    assert parent["normalized_value"] == "python or sql"
    state = next(s for s in run(j)["coverage"]["states"] if s["occurrence_id"] == "group")
    assert state["state"] == "S"
    assert state["source_wording"] == source
    ranking = json.loads(build_ranking_job_input(j, {})["job_requirements"])
    assert source in [c["value"] for c in ranking["mandatory_clauses"]]
    assert "Kubernetes or Rust" not in json.dumps(ranking)


def test_mismatched_operator_does_not_get_promoted_by_canonicalization():
    source = "Python and Kubernetes"
    records = group_without_blocks(source, "Python", "Kubernetes", "OR")
    records[0]["value"] = "Python or Kubernetes"
    j = job(source, records)
    assert all(c["source_grounding"] == "unverified" for c in j["mandatory_clauses"])
    assert run(j)["coverage"]["required"]["supported"] == 0
