"""
@meta
type: test
scope: unit
domain: evidence
covers:
  - normalise_evidence_item: stable UUID, typed schema
  - score_evidence_item: weighted scoring
  - retrieve_evidence: ranking, top_k, all evidence types
excludes:
tags:
  - fast
  - ci-safe
"""

import ast
import copy
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import fitcv.ai_score as ai_score_module
from fitcv import evidence as evidence_module
from fitcv.embeddings import _count_gemini_input_tokens as real_gemini_token_count


@pytest.fixture(autouse=True)
def _stub_embedding_token_counting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", lambda text, _model: len(text.split()))
    monkeypatch.setattr("fitcv.embeddings._local_model_token_info", lambda text, _model, _revision: (len(text.split()), 128))
from fitcv.candidate import canonical_candidate_checksum
from fitcv.config import apply_runtime_synonym_overlay
from fitcv.evidence import (
    build_required_skill_descriptors,
    build_profile_evidence_pool,
    build_evidence_excerpt,
    project_candidate_evidence,
    retrieve_evidence,
    retrieve_evidence_bundle,
    score_evidence_item,
    score_evidence_item_by_channel,
    select_ranking_evidence,
)
from fitcv.ranking import compute_title_relevance



def _stable_contract_view(value: object) -> object:
    if isinstance(value, dict):
        return {
            str(key): _stable_contract_view(value[key])
            for key in sorted(value)
            if key != "runtime_telemetry"
        }
    if isinstance(value, list):
        return [_stable_contract_view(item) for item in value]
    return value

def _v2_profile() -> dict:
    return yaml.safe_load(Path("data/candidate_profile.v2.sample.yaml").read_text(encoding="utf-8"))


def _cached_evidence_profile(*items: dict) -> dict:
    return {
        "schema_version": "candidate-profile.v2",
        "_projected_evidence_pool": [dict(item) for item in items],
    }


def _cached_evidence_item(evidence_id: str, skills: list[str], scoring_context: str) -> dict:
    return {
        "schema_version": "candidate-evidence.v1",
        "evidence_id": evidence_id,
        "kind": "project",
        "title": evidence_id,
        "text": scoring_context,
        "source_section": "projects",
        "parent_id": evidence_id,
        "source_refs": [{"document_id": f"doc-{evidence_id}"}],
        "evidence_type": "candidate_evidence",
        "name": evidence_id,
        "skills": list(skills),
        "scoring_context": scoring_context,
        "business_value": scoring_context,
        "role": "Data Engineer",
        "company": "Example",
    }

def test_uniform_projection_walks_every_evidence_section_once() -> None:
    profile = _v2_profile()
    document_id = profile["source_documents"][0]["id"]
    shared_ref = [{"document_id": document_id}]
    profile["achievements"] = [
        {
            "id": "achievement_1",
            "title": "Analytics Award",
            "source_refs": shared_ref,
            "evidence": [{"id": "ev_achievement_1", "kind": "achievement", "text": "Won analytics award", "source_refs": shared_ref}],
        }
    ]
    profile["certifications"] = [
        {
            "id": "certification_1",
            "name": "SQL Certificate",
            "issuer": "Example",
            "source_refs": shared_ref,
            "evidence": [{"id": "ev_certification_1", "kind": "certification_proof", "text": "Passed SQL certification", "source_refs": shared_ref}],
        }
    ]
    profile["volunteering"] = [
        {
            "id": "volunteering_1",
            "organization": "Data Club",
            "role": "Mentor",
            "source_refs": shared_ref,
            "evidence": [{"id": "ev_volunteering_1", "kind": "volunteer_contribution", "text": "Mentored SQL learners", "source_refs": shared_ref}],
        }
    ]
    profile["skills"].append(
        {
            "id": "skill_unsupported",
            "name": "Unsupported skill",
            "origin": "user",
            "confidence": 1.0,
            "support_status": "unsupported",
            "evidence_refs": ["ev_exp_reporting_automation"],
        }
    )

    projected = project_candidate_evidence(profile)

    assert {item["source_section"] for item in projected} == {
        "experiences",
        "education",
        "projects",
        "achievements",
        "certifications",
        "volunteering",
    }
    nested_ids = {
        item["id"]
        for section in ("experiences", "education", "projects", "achievements", "certifications", "volunteering")
        for parent in profile[section]
        for item in parent.get("evidence") or []
    }
    projected_ids = [item["evidence_id"] for item in projected]
    assert len(projected_ids) == len(set(projected_ids))
    assert nested_ids.issubset(projected_ids)
    derived = [item for item in projected if item["evidence_id"] not in nested_ids]
    assert len(derived) == 1 and derived[0]["kind"] == "education_enrollment"
    assert derived[0]["source_ref"] == "education/" + profile["education"][0]["id"]
    sql = next(item for item in projected if item["evidence_id"] == "ev_exp_reporting_automation")
    assert sql["skills"] == ["Python", "SQL"]
    assert "Unsupported skill" not in sql["skills"]
    assert sql["parent_id"] == "exp_reporting_assistant"
    assert sql["organization"] == "Example Retail Company"

def test_uniform_projection_supports_education_only_and_is_deterministic() -> None:
    profile = _v2_profile()
    profile["experiences"] = []
    profile["projects"] = []
    profile["achievements"] = []
    profile["certifications"] = []
    profile["volunteering"] = []
    evidence_ids = {
        item["id"] for parent in profile["education"] for item in parent["evidence"]
    }
    for skill in profile["skills"]:
        skill["evidence_refs"] = [ref for ref in skill["evidence_refs"] if ref in evidence_ids]
        skill["support_status"] = "supported" if skill["evidence_refs"] else "unsupported"
    before = copy.deepcopy(profile)
    checksum = canonical_candidate_checksum(profile)

    first = retrieve_evidence_bundle(profile, {"required_skills": ["Python", "Statistics"]}, 10)
    second = retrieve_evidence_bundle(profile, {"required_skills": ["Python", "Statistics"]}, 10)

    assert first["projection_schema_version"] == "candidate-evidence.v1"
    assert first["source_profile_schema_version"] == "candidate-profile.v2"
    assert first["projection_fingerprint"] == second["projection_fingerprint"]
    assert {item["source_section"] for item in first["selected_evidence"]} == {"education"}
    assert profile == before
    assert canonical_candidate_checksum(profile) == checksum


def test_retrieve_evidence_bundle_annotates_requirement_support_once() -> None:
    profile = _v2_profile()

    with patch.object(
        evidence_module,
        "_annotate_requirement_support",
        wraps=evidence_module._annotate_requirement_support,
    ) as annotate:
        retrieve_evidence_bundle(profile, {"required_skills": ["Python"]}, 3)

    assert annotate.call_count == 1


def test_requirement_support_uses_explicit_canonical_skill_links() -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-sql", ["SQL"], "Built SQL reports"),
        _cached_evidence_item("ev-python", ["Python"], "Built Python pipelines"),
    )
    bundle = retrieve_evidence_bundle(
        profile,
        {
            "required_skills": ["SQL", "Python"],
            "required_skill_entities": [
                {"raw_text": "SQL", "canonical": "sql"},
                {"raw_text": "Python", "canonical": "python"},
            ],
        },
        1,
        config={
            "cv_analysis": {
                "semantic_alignment": {"enabled": False},
                "selection_policy": {"requirement_gain_weight": 0.0},
            }
        },
    )

    support = bundle["requirement_support"]
    assert set(support["pool"]) == {"required_skill:sql", "required_skill:python"}
    assert len(bundle["selected_evidence"]) == 1
    selected_ids = set(bundle["selected_evidence_ids"])
    assert sum(len(ids) for ids in support["selected"].values()) == 1
    assert all(
        evidence_id in selected_ids
        for evidence_ids in support["selected"].values()
        for evidence_id in evidence_ids
    )
    assert set(support["canonical"]) == {"required_skill:sql", "required_skill:python"}


def test_requirement_support_reports_canonical_retrieved_and_selected_layers() -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-sql", ["SQL"], "Built SQL reports"),
        _cached_evidence_item("ev-python", ["Python"], "Built Python pipelines"),
    )

    bundle = retrieve_evidence_bundle(
        profile,
        {"required_skills": ["SQL", "Python"]},
        1,
        config={"cv_analysis": {"semantic_alignment": {"enabled": False}}},
    )

    support = bundle["requirement_support"]
    assert support["canonical"] == support["pool"]
    assert set(support["selected"]) <= set(support["pool"])


def test_evidence_selection_rewards_relevance_and_multi_channel_density() -> None:
    policy = {
        "channel_weights": {channel: 1.0 for channel in evidence_module.RETRIEVAL_CHANNELS},
        "multi_channel_bonus": 0.1,
    }
    relevant_single = {
        "channel_scores": {channel: 0.0 for channel in evidence_module.RETRIEVAL_CHANNELS},
        "matched_channels": [evidence_module.RETRIEVAL_CHANNELS[0]],
    }
    relevant_dense = {
        "channel_scores": {channel: 0.0 for channel in evidence_module.RETRIEVAL_CHANNELS},
        "matched_channels": list(evidence_module.RETRIEVAL_CHANNELS[:2]),
    }
    relevant_single["channel_scores"][evidence_module.RETRIEVAL_CHANNELS[0]] = 0.8
    relevant_dense["channel_scores"][evidence_module.RETRIEVAL_CHANNELS[0]] = 0.8
    relevant_dense["channel_scores"][evidence_module.RETRIEVAL_CHANNELS[1]] = 0.6

    single_score = evidence_module._base_selection_score(relevant_single, policy=policy)
    dense_score = evidence_module._base_selection_score(relevant_dense, policy=policy)
    assert single_score == 0.8
    assert dense_score == 1.5


def test_requirement_support_annotations_reach_channel_selection() -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-a-distractor", ["Java"], "Java"),
        _cached_evidence_item("ev-z-target", ["Python"], "Python"),
    )
    profile["_projected_evidence_pool"][0]["role"] = "Python"

    bundle = retrieve_evidence_bundle(
        profile,
        {"required_skills": ["Python"], "job_title": "Python"},
        1,
        config={
            "cv_analysis": {
                "semantic_alignment": {"enabled": False, "channel_pool_size": 2},
                "selection_policy": {
                    "channel_weights": {channel: 0.0 for channel in evidence_module.RETRIEVAL_CHANNELS},
                    "multi_channel_bonus": 0.0,
                    "residual_score_factor": 0.05,
                    "requirement_gain_weight": 1.0,
                },
            }
        },
    )

    assert bundle["selected_evidence_ids"] == ["ev-z-target"]


def test_verified_canonical_support_outside_merged_pool_remains_assessable(monkeypatch) -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-in-pool", ["Java"], "Java project"),
        _cached_evidence_item("ev-verified-outside", ["Python"], "Python project"),
    )

    def select_only_pool_item(*, items, channel, **_kwargs):
        return [
            {**item, "channel": channel, "channel_score": 1.0, "channel_subscore": {"combined": 1.0}}
            for item in items
            if item.get("evidence_id") == "ev-in-pool"
        ]

    monkeypatch.setattr(evidence_module, "_select_channel_candidates", select_only_pool_item)
    bundle = retrieve_evidence_bundle(
        profile,
        {"required_skills": ["Python"]},
        1,
        config={"cv_analysis": {"semantic_alignment": {"enabled": False, "channel_pool_size": 1}}},
    )
    candidates = {item["evidence_id"]: item for item in bundle["assessment_candidates"]}
    assert set(bundle["retrieved_evidence_ids"]) == {"ev-in-pool"}
    assert "ev-verified-outside" in candidates
    assert candidates["ev-verified-outside"]["supported_requirement_ids"]


def test_semantic_alignment_reports_actual_embedding_backend() -> None:
    profile = _cached_evidence_profile(_cached_evidence_item("ev-sql", ["SQL"], "Built SQL reports"))
    bundle = retrieve_evidence_bundle(
        profile,
        {"required_skills": ["SQL"]},
        1,
        config={
            "cv_analysis": {
                "semantic_alignment": {
                    "enabled": True,
                    "model": "text-embedding-005",
                }
            }
        },
    )

    backend = bundle["semantic_alignment"]["embedding_backend"]
    assert backend["backend_id"] == "sqlite_deterministic_local"
    assert backend["configured_model"] == "hash-v1"
    assert backend["dimension"] > 0
    assert backend["contract_fingerprint"]


def test_gemini_embedding_uses_semantic_evidence_cache() -> None:
    vector = [0.25] * 768
    result = {
        "embedding": vector,
        "backend_id": "google_gemini",
        "configured_model": "gemini-embedding-001",
        "dimension": 768,
        "model_revision": None,
        "preprocessing_version": "normalize_whitespace_v1",
        "contract_fingerprint": "gemini-contract",
    }
    runtime_state = evidence_module._semantic_runtime_state()
    config = {"embedding_backend": "google_gemini", "embedding_model": "gemini-embedding-001"}
    result["contract_fingerprint"] = evidence_module.build_embedding_contract_fingerprint(config)["fingerprint"]

    with patch("fitcv.evidence.generate_embedding_with_metadata", return_value=result) as generate:
        first = evidence_module._embed_text_cached(
            "semantic text", config=config, model_name="gemini-embedding-001",
            runtime_state=runtime_state, cache_namespace="job",
        )
        second = evidence_module._embed_text_cached(
            "semantic text", config=config, model_name="gemini-embedding-001",
            runtime_state=runtime_state, cache_namespace="job",
        )

    assert first == second == vector
    assert generate.call_count == 1
    assert runtime_state["semantic_backend_id"] == "google_gemini"


def test_semantic_alignment_disables_hash_backend_instead_of_scoring_hash_vectors() -> None:
    profile = _cached_evidence_profile(_cached_evidence_item("ev-sql", ["SQL"], "Built SQL reports"))
    bundle = retrieve_evidence_bundle(
        profile,
        {"required_skills": ["SQL"]},
        1,
        config={"cv_analysis": {"semantic_alignment": {"enabled": True}}},
    )

    assert bundle["semantic_alignment"]["requested_enabled"] is True
    assert bundle["semantic_alignment"]["enabled"] is False
    assert bundle["semantic_alignment"]["disabled_reason"] == "non_semantic_embedding_backend"
    assert bundle["semantic_alignment"]["embedding_backend"]["backend_id"] == "sqlite_deterministic_local"
    assert bundle["selected_evidence"][0]["channel_subscores"]["required_skill_support"]["semantic"] is None


def test_unavailable_semantic_score_is_distinct_from_valid_zero() -> None:
    unavailable = evidence_module._score_components(
        0.8, None, lexical_weight=0.7, semantic_weight=0.3
    )
    zero = evidence_module._score_components(
        0.8, 0.0, lexical_weight=0.7, semantic_weight=0.3
    )

    assert unavailable["semantic"] is None
    assert unavailable["combined"] == 0.8
    assert zero["semantic"] == 0.0
    assert zero["combined"] == 0.56


def test_malformed_provider_vector_is_item_scoped_and_does_not_spend_backend_budget(monkeypatch) -> None:
    config = {"embedding_backend": "sentence_transformers", "embedding_dimension": 2}
    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", lambda *_args, **_kwargs: {
        "embedding": [0.0, 0.0],
        "backend_id": "sentence_transformers",
        "contract_fingerprint": evidence_module.build_embedding_contract_fingerprint(config)["fingerprint"],
        "failure_scope": "item",
    })
    state = evidence_module._semantic_runtime_state()

    assert evidence_module._embed_text_cached(
        "malformed item", config=config, model_name="test-model",
        runtime_state=state, cache_namespace="candidate",
    ) == []
    assert state["semantic_backend_failure_count"] == 0
    assert state["semantic_item_rejection_count"] == 1


def test_definitively_degraded_channel_skips_later_embedding_requests(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        evidence_module,
        "_semantic_similarity",
        lambda **kwargs: calls.append(str(kwargs.get("item_text") or "")),
    )
    runtime_state = {"semantic_unavailable_channels": {evidence_module.REQUIRED_SKILL_SUPPORT_CHANNEL}}
    result = evidence_module._score_channel_components(
        {"evidence_id": "ev-python"},
        {},
        config={"embedding_backend": "sentence_transformers"},
        semantic_settings={
            "enabled": True,
            "required_skill_lexical_weight": 0.7,
            "required_skill_semantic_weight": 0.3,
        },
        runtime_state=runtime_state,
        lexical_score_fn=lambda *_args: 0.8,
        semantic_job_texts_fn=lambda _context: ["Python"],
        semantic_item_text_fn=lambda _item: "Python delivery",
        lexical_weight_key="required_skill_lexical_weight",
        semantic_weight_key="required_skill_semantic_weight",
    )

    assert calls == []
    assert result["semantic"] is None
    assert result["combined"] == 0.8


def test_semantic_methods_report_unavailable_channel_as_lexical_even_if_all_semantics_degraded() -> None:
    methods = evidence_module._semantic_methods(
        False,
        {evidence_module.REQUIRED_SKILL_SUPPORT_CHANNEL},
    )

    assert methods[evidence_module.REQUIRED_SKILL_SUPPORT_CHANNEL] == evidence_module.SEMANTIC_METHOD_LEXICAL
    assert methods[evidence_module.ROLE_ALIGNMENT_CHANNEL] == evidence_module.SEMANTIC_METHOD_DISABLED


def test_verified_support_recovery_prefers_scored_representation() -> None:
    policy = {
        "requirement_gain_weight": 1.0,
        "channel_weights": {evidence_module.REQUIRED_SKILL_SUPPORT_CHANNEL: 1.0},
    }
    canonical = {"evidence_id": "ev-python", "supported_requirement_ids": ["req-python"]}
    scored = {
        **canonical,
        "channel_scores": {evidence_module.REQUIRED_SKILL_SUPPORT_CHANNEL: 0.85},
        "channel_rationales": {evidence_module.REQUIRED_SKILL_SUPPORT_CHANNEL: ["Python delivery"]},
    }

    recovered, recovered_ids = evidence_module._recover_verified_supporters(
        [],
        [scored],
        [canonical],
        [{"requirement_id": "req-python"}],
        top_k=1,
        job_context={},
        policy=policy,
    )

    assert recovered_ids == ["ev-python"]
    assert recovered[0]["channel_scores"] == scored["channel_scores"]
    assert recovered[0]["channel_rationales"] == scored["channel_rationales"]


def test_item_vector_failure_recomputes_competing_channel_lexically_independent_of_order(monkeypatch) -> None:
    config = {
        "embedding_backend": "sentence_transformers",
        "embedding_dimension": 2,
        "evidence_retrieval": {
            "semantic_alignment": {"enabled": True, "model": "test-model", "channel_pool_size": 4}
        },
    }
    expected_contract = evidence_module.build_embedding_contract_fingerprint(
        config, configured_model="test-model"
    )["fingerprint"]

    def generate(text: str, _config: dict[str, object], model_name: str | None = None) -> dict[str, object]:
        del model_name
        malformed = "sql systems delivery" in text.casefold()
        return {
            "embedding": [0.0, 0.0] if malformed else [1.0, 0.0],
            "backend_id": "sentence_transformers",
            "dimension": 2,
            "contract_fingerprint": expected_contract,
            "failure_scope": "item",
        }

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", generate)
    items = [
        _cached_evidence_item("ev-a", ["SQL"], "SQL systems delivery"),
        _cached_evidence_item("ev-b", ["SQL"], "SQL reporting delivery"),
    ]
    first = retrieve_evidence_bundle(_cached_evidence_profile(*items), {"required_skills": ["SQL"]}, 2, config=config)
    second = retrieve_evidence_bundle(_cached_evidence_profile(*reversed(items)), {"required_skills": ["SQL"]}, 2, config=config)

    assert first["selected_evidence_ids"] == second["selected_evidence_ids"]
    assert "required_skill_support" in first["semantic_alignment"]["lexical_fallback_channels"]
    assert first["semantic_alignment"]["semantic_methods"]["required_skill_support"] == (
        evidence_module.SEMANTIC_METHOD_LEXICAL
    )
    scores = [item["channel_scores"]["required_skill_support"] for item in first["assessment_candidates"]]
    assert scores == [1.0, 1.0]


def test_prior_semantic_match_does_not_keep_alignment_enabled_after_channel_fallback(monkeypatch) -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-sql-a", ["SQL"], "Built SQL reporting pipelines"),
        _cached_evidence_item("ev-sql-b", ["SQL"], "Built SQL analytics dashboards"),
    )
    config = {
        "embedding_backend": "sentence_transformers",
        "cv_analysis": {
            "semantic_alignment": {
                "enabled": True,
                "required_skill_lexical_weight": 0.7,
                "required_skill_semantic_weight": 0.3,
                "channel_pool_size": 2,
            }
        },
    }
    calls = 0

    def semantic_similarity(*, job_texts, match_detail, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            match_detail["matched_query_text"] = job_texts[0]
            return 0.8
        return None

    monkeypatch.setattr(evidence_module, "_semantic_similarity", semantic_similarity)
    bundle = retrieve_evidence_bundle(profile, {"required_skills": ["SQL"]}, top_k=2, config=config)

    assert calls >= 2
    assert bundle["semantic_alignment"]["enabled"] is False
    assert bundle["semantic_alignment"]["semantic_methods"]["required_skill_support"] == (
        evidence_module.SEMANTIC_METHOD_LEXICAL
    )
    assert bundle["semantic_alignment"]["match_provenance"]


def test_effective_semantic_methods_ignore_match_sample_eviction_and_degraded_channel_provenance(
    monkeypatch,
) -> None:
    items = [
        _cached_evidence_item(
            f"ev-{index:03d}",
            ["SQL"],
            f"Built SQL pipeline {index:03d}",
        )
        for index in range(102)
    ]
    for item in items[:-1]:
        item["role"] = "Data Engineer"
    items[-1]["role"] = "Broken Role"

    config = {
        "embedding_backend": "sentence_transformers",
        "embedding_dimension": 2,
        "evidence_retrieval": {
            "semantic_alignment": {
                "enabled": True,
                "model": "test-model",
                "channel_pool_size": 4,
            }
        },
    }
    expected_contract = evidence_module.build_embedding_contract_fingerprint(
        config, configured_model="test-model"
    )["fingerprint"]

    def generate(text: str, _config: dict[str, object], model_name: str | None = None) -> dict[str, object]:
        del model_name
        malformed = "broken role" in text.casefold()
        return {
            "embedding": [0.0, 0.0] if malformed else [1.0, 0.0],
            "backend_id": "sentence_transformers",
            "dimension": 2,
            "contract_fingerprint": expected_contract,
            "failure_scope": "item",
        }

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", generate)

    bundle = retrieve_evidence_bundle(
        _cached_evidence_profile(*items),
        {"required_skills": ["SQL"], "job_title": "Data Engineer"},
        top_k=2,
        config=config,
    )

    alignment = bundle["semantic_alignment"]
    provenance = alignment["match_provenance"]
    assert len(provenance) == 100
    assert {row["comparison_id"] for row in provenance} == {evidence_module.ROLE_ALIGNMENT_CHANNEL}
    assert alignment["enabled"] is True
    assert alignment["disabled_reason"] is None
    assert alignment["semantic_methods"][evidence_module.REQUIRED_SKILL_SUPPORT_CHANNEL] == (
        evidence_module.SEMANTIC_METHOD_EMBEDDING
    )
    assert alignment["semantic_methods"][evidence_module.ROLE_ALIGNMENT_CHANNEL] == (
        evidence_module.SEMANTIC_METHOD_LEXICAL
    )
    assert evidence_module.ROLE_ALIGNMENT_CHANNEL in alignment["lexical_fallback_channels"]
    assert evidence_module.REQUIRED_SKILL_SUPPORT_CHANNEL not in alignment["lexical_fallback_channels"]
    selected = bundle["selected_evidence"][0]
    assert selected["channel_subscores"][evidence_module.REQUIRED_SKILL_SUPPORT_CHANNEL]["semantic"] is not None
    assert selected["channel_subscores"][evidence_module.ROLE_ALIGNMENT_CHANNEL]["semantic"] is None


def test_disabled_semantic_alignment_reports_no_embedding_backend() -> None:
    profile = _cached_evidence_profile(_cached_evidence_item("ev-sql", ["SQL"], "Built SQL reports"))
    bundle = retrieve_evidence_bundle(
        profile,
        {"required_skills": ["SQL"]},
        1,
        config={"cv_analysis": {"semantic_alignment": {"enabled": False}}},
    )

    assert bundle["semantic_alignment"]["embedding_backend"]["backend_id"] == "disabled"
    assert bundle["semantic_alignment"]["embedding_backend"]["dimension"] is None


def test_required_skill_descriptors_do_not_pair_reordered_arrays_by_position() -> None:
    descriptors = build_required_skill_descriptors(
        {
            "required_skills": ["SQL", "Python"],
            "required_skills_canonical": ["python", "sql"],
        }
    )

    by_requirement = {item["requirement"]: item for item in descriptors}

    assert by_requirement["SQL"]["canonical_skill"] == "sql"
    assert by_requirement["Python"]["canonical_skill"] == "python"


def test_required_skill_descriptors_collapse_raw_aliases_without_entities() -> None:
    descriptors = build_required_skill_descriptors(
        {"required_skills": ["SQL", "sql", "Python"]}
    )

    by_canonical = {item["canonical_skill"]: item for item in descriptors}

    assert set(by_canonical) == {"sql", "python"}
    assert by_canonical["sql"]["original_requirements"] == ["SQL", "sql"]


def test_required_skill_descriptors_support_canonical_only_input() -> None:
    descriptors = build_required_skill_descriptors(
        {"required_skills_canonical": ["sql", "python"]}
    )

    assert [(item["requirement_id"], item["requirement"]) for item in descriptors] == [
        ("required_skill:sql", "sql"),
        ("required_skill:python", "python"),
    ]


def test_required_skill_descriptors_ignore_incomplete_entity_rows() -> None:
    descriptors = build_required_skill_descriptors(
        {
            "required_skills": ["SQL", "Python"],
            "required_skill_entities": [
                {"raw_text": "SQL", "canonical": "sql"},
                {"raw_text": "Python"},
                {"canonical": ""},
                "invalid",
            ],
        }
    )

    assert descriptors == [
        {
            "requirement_id": "required_skill:sql",
            "requirement": "SQL",
            "canonical_skill": "sql",
            "original_requirements": ["SQL"],
            "requirement_type": "required_skill",
            "requirement_priority": "must_have",
        },
        {
            "requirement_id": "required_skill:python",
            "requirement": "Python",
            "canonical_skill": "python",
            "original_requirements": ["Python"],
            "requirement_type": "required_skill",
            "requirement_priority": "must_have",
        },
    ]


def test_required_skill_descriptors_keep_same_text_source_ids_distinct() -> None:
    descriptors = build_required_skill_descriptors(
        {
            "required_skill_entities": [
                {"raw_text": "Python", "canonical": "python", "source_requirement_id": "req-1"},
                {"raw_text": "Python", "canonical": "python", "source_requirement_id": "req-2"},
            ]
        }
    )

    assert [item["source_requirement_id"] for item in descriptors] == ["req-1", "req-2"]
    assert {item["requirement_id"] for item in descriptors} == {"required_skill:python"}
    assert len({item["requirement_instance_id"] for item in descriptors}) == 2


@pytest.mark.parametrize(
    ("requirement", "expected_skill", "expected_qualifiers"),
    [
        (
            "more than 3 years production SQL",
            "sql",
            {"duration": {"comparator": "gt", "months": 36}, "context": {"all_of": ["production"]}},
        ),
        (
            "mindestens 3 Jahre SQL",
            "sql",
            {"duration": {"comparator": "gte", "months": 36}},
        ),
        (
            "SQL in enterprise production",
            "sql",
            {"context": {"all_of": ["enterprise", "production"]}},
        ),
    ],
)
def test_required_skill_descriptors_strip_qualifiers_before_canonicalizing(
    requirement: str,
    expected_skill: str,
    expected_qualifiers: dict,
) -> None:
    descriptor = build_required_skill_descriptors({"required_skills": [requirement]})[0]

    assert descriptor["canonical_skill"] == expected_skill
    assert descriptor["qualifiers"] == expected_qualifiers


def test_qualified_requirement_support_requires_one_evidence_item_to_meet_all_qualifiers() -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item(
            "ev-qualified",
            ["SQL"],
            "4 years production SQL in enterprise systems",
        ),
        _cached_evidence_item("ev-duration", ["SQL"], "4 years SQL in classroom training"),
        _cached_evidence_item("ev-context", ["SQL"], "production SQL with no duration stated"),
    )
    bundle = retrieve_evidence_bundle(
        profile,
        {"required_skills": ["more than 3 years production SQL"]},
        3,
        config={"cv_analysis": {"semantic_alignment": {"enabled": False}}},
    )

    descriptor = build_required_skill_descriptors(
        {"required_skills": ["more than 3 years production SQL"]}
    )[0]
    requirement_ref = descriptor["requirement_instance_id"]
    assert descriptor["canonical_skill"] == "sql"
    assert bundle["requirement_support"]["qualified"]["canonical"] == {
        requirement_ref: ["ev-qualified"]
    }


def test_qualified_requirement_does_not_combine_duration_and_context_across_evidence_items() -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-duration", ["SQL"], "4 years SQL"),
        _cached_evidence_item("ev-context", ["SQL"], "production SQL"),
    )
    bundle = retrieve_evidence_bundle(
        profile,
        {"required_skills": ["more than 3 years production SQL"]},
        2,
        config={"cv_analysis": {"semantic_alignment": {"enabled": False}}},
    )

    requirement_ref = build_required_skill_descriptors(
        {"required_skills": ["more than 3 years production SQL"]}
    )[0]["requirement_instance_id"]
    assert bundle["requirement_support"]["qualified"]["canonical"] == {}


def test_requirement_support_binds_qualifiers_to_one_structured_bullet() -> None:
    item = evidence_module._normalise_experience_entry(
        {
            "role": "Engineer",
            "company": "Example",
            "bullets": [
                {"text": "5 years production Python", "skills": ["Python"]},
                {"text": "SQL classroom exercises", "skills": ["SQL"]},
            ],
        },
        experience_index=0,
    )
    descriptor = build_required_skill_descriptors(
        {"required_skills": ["more than 3 years production SQL"]}
    )[0]

    assessment = evidence_module._assess_requirement_support(item, descriptor, None)

    assert assessment["canonical_match"] is True
    assert assessment["qualified_support"] is False


def test_explicit_source_requirement_id_survives_support_annotation() -> None:
    descriptors = build_required_skill_descriptors(
        {
            "required_skills": ["Marketing background"],
            "required_skill_entities": [
                {
                    "raw_text": "Marketing background",
                    "canonical": "marketing",
                    "source_requirement_id": "req-1",
                }
            ],
        }
    )
    assert descriptors[0]["source_requirement_id"] == "req-1"
    assert evidence_module._descriptor_requirement_ref(descriptors[0]) == "req-1"

    item = _cached_evidence_item("ev-marketing", ["marketing"], "Marketing background")
    annotated = evidence_module._annotate_requirement_support(
        [item], descriptors, None
    )[0]

    assert annotated["supported_requirement_ids"] == ["req-1"]


def test_canonical_projection_keeps_parent_metadata_out_of_qualifier_proof() -> None:
    profile = _v2_profile()
    profile["experiences"] = [
        {
            "id": "exp_production_engineer",
            "role": "Production Engineer",
            "company": "Example",
            "source_refs": [{"document_id": "doc_cv_1"}],
            "evidence": [
                {
                    "id": "ev_sql_classroom",
                    "kind": "work_achievement",
                    "text": "SQL classroom exercises",
                    "source_refs": [{"document_id": "doc_cv_1"}],
                }
            ],
        }
    ]
    profile["skills"] = [
        {
            "id": "skill_sql",
            "name": "SQL",
            "origin": "user",
            "confidence": 1.0,
            "support_status": "supported",
            "evidence_refs": ["ev_sql_classroom"],
        }
    ]

    item = next(
        item for item in project_candidate_evidence(profile)
        if item["evidence_id"] == "ev_sql_classroom"
    )
    descriptor = build_required_skill_descriptors(
        {"required_skills": ["more than 3 years production SQL"]}
    )[0]
    assessment = evidence_module._assess_requirement_support(item, descriptor, None)

    assert item["support_fragments"] == [
        {"text": "SQL classroom exercises", "skills": ["sql"]}
    ]
    assert assessment["canonical_match"] is True
    assert assessment["qualifier_status"] == "unverified"
    assert assessment["qualified_support"] is False


def test_ambiguous_support_fragment_fails_qualified_support_closed() -> None:
    item = {
        "skills": ["SQL"],
        "text": "5 years production SQL",
        "support_fragments": [{"text": "5 years production SQL", "skills": []}],
    }
    descriptor = build_required_skill_descriptors(
        {"required_skills": ["more than 3 years production SQL"]}
    )[0]

    assessment = evidence_module._assess_requirement_support(item, descriptor, None)

    assert assessment["canonical_match"] is True
    assert assessment["qualifier_status"] == "unverified"
    assert assessment["qualified_support"] is False


def test_requirement_support_accepts_same_statement_duration_and_context() -> None:
    item = evidence_module._normalise_experience_entry(
        {
            "role": "Engineer",
            "company": "Example",
            "bullets": [{"text": "5 years production SQL", "skills": ["SQL"]}],
        },
        experience_index=0,
    )
    descriptor = build_required_skill_descriptors(
        {"required_skills": ["more than 3 years production SQL"]}
    )[0]

    assessment = evidence_module._assess_requirement_support(item, descriptor, None)

    assert assessment["qualified_support"] is True


def test_responsibility_support_rejects_negated_experience() -> None:
    support = evidence_module._responsibility_support_map(
        [{"evidence_id": "ev-k8s", "text": "No experience deploying Kubernetes in production"}],
        [{"source_requirement_id": "req-k8s", "text": "Deploy Kubernetes in production"}],
    )

    assert support == {}


def test_responsibility_support_requires_specific_object_match() -> None:
    support = evidence_module._responsibility_support_map(
        [{"evidence_id": "ev-sql", "text": "Build SQL dashboards"}],
        [{"source_requirement_id": "req-sql", "text": "Build SQL pipelines"}],
    )

    assert support == {}


def test_responsibility_support_keeps_broad_equivalences_as_transfer_candidates() -> None:
    cases = [
        (
            "You reach for a tool instead of grinding through something manually.",
            "Built a framework for coordinating AI coding agents with controlled tool access.",
            {"skills": ["workflow automation"]},
        ),
        (
            "You would rather check twice than be corrected.",
            "Verification before completed work is accepted.",
            {"skills": ["quality assurance"]},
        ),
        (
            "You have strong problem-solving skills.",
            "Conducted consumer research and refined product concepts.",
            {"skills": ["consumer research", "concept validation"]},
        ),
        (
            "Support stakeholder management.",
            "Supported SOP development and interdepartmental coordination.",
            {"skills": ["stakeholder management"]},
        ),
        (
            "Analytical and detail-focused work.",
            "Data Analyst in Power BI.",
            {"source_section": "certifications", "skills": ["microsoft power bi", "reporting"]},
        ),
    ]

    for requirement, evidence, metadata in cases:
        assessment = evidence_module._assess_responsibility_support(
            requirement,
            evidence,
            metadata,
        )
        assert assessment["candidate_match"] is True
        assert assessment["verified_support"] is False
        assert assessment["direct_scope_match"] is False


def test_responsibility_support_preserves_qualifier_and_requirement_boundaries() -> None:
    missing_context = evidence_module._assess_responsibility_support(
        "Deploy Kubernetes in production",
        "Deploy Kubernetes",
    )
    advanced_office = evidence_module._assess_responsibility_support(
        "Advanced MS Office skills",
        "Conducted research using Microsoft Excel",
        {"skills": ["microsoft excel"], "source_section": "experiences"},
    )
    master_degree = evidence_module._assess_responsibility_support(
        "A master's degree in data science",
        "Supply Chain Management",
        {
            "role": "Bachelor's Degree International Business",
            "source_section": "education",
        },
    )

    assert missing_context["qualifier_status"] == "unverified"
    assert missing_context["verified_support"] is False
    assert advanced_office["verified_support"] is False
    assert master_degree["verified_support"] is False


def test_responsibility_support_does_not_promote_only_one_compound_requirement() -> None:
    result = evidence_module._assess_responsibility_support(
        "Sicherer Umgang mit MS Office sowie Online-Systemen und Datenbanken",
        "Prepared recurring analysis and reporting materials in Excel and PowerPoint.",
        {"source_section": "experiences", "skills": ["microsoft excel", "microsoft powerpoint"]},
    )
    assert result["candidate_match"] is True
    assert result["verified_support"] is False


def test_responsibility_support_accepts_bounded_or_requirement_proof() -> None:
    cases = [
        (
            "a bachelor’s degree or higher in data science;",
            "Bachelor's Degree in Data Science",
            {"source_section": "education", "role": "Bachelor's Degree in Data Science"},
        ),
        (
            "a bachelor’s degree or higher in economics, finance, data science or a related field;",
            "Bachelor's Degree in International Business",
            {"source_section": "education", "role": "Bachelor's Degree in International Business"},
        ),
        (
            "Previous experience in executive search, recruitment, research or another professional environment would be beneficial but is not essential.",
            "Managed end-to-end new product development from market research and concept validation to launch.",
            {"source_section": "experiences", "role": "R&D Staff"},
        ),
    ]

    for requirement, evidence, metadata in cases:
        assert evidence_module._assess_responsibility_support(
            requirement,
            evidence,
            metadata,
        )["verified_support"] is True


def test_responsibility_support_rejects_essential_qualifier_mismatches() -> None:
    cases = [
        (
            "a bachelor's degree or higher in computer science",
            "Bachelor's Degree in International Business",
            {"source_section": "education", "role": "Bachelor's Degree in International Business"},
        ),
        (
            "Use Claude Code daily",
            "Used a generic coding tool daily",
            {"source_section": "experiences"},
        ),
        (
            "Experience in executive search",
            "Conducted generic market research",
            {"source_section": "experiences"},
        ),
        (
            "Deploy Kubernetes in production for 3 years",
            "Deployed Kubernetes in production for 1 year",
            {"source_section": "experiences"},
        ),
    ]

    for requirement, evidence, metadata in cases:
        assessment = evidence_module._assess_responsibility_support(
            requirement,
            evidence,
            metadata,
        )
        assert assessment["verified_support"] is False


def test_degree_domain_alternatives_match_complete_concepts_only() -> None:
    cases = [
        (
            "a bachelor's degree or higher in computer science",
            "Bachelor's Degree in Political Science",
            False,
        ),
        (
            "a bachelor's degree or higher in computer science",
            "Bachelor's Degree in International Business",
            False,
        ),
        (
            "a bachelor's degree or higher in computer science or a related field",
            "Bachelor's Degree in Political Science",
            False,
        ),
        (
            "a bachelor's degree or higher in economics, finance, data science",
            "Bachelor's Degree in Finance",
            True,
        ),
        (
            "a bachelor's degree or higher in economics or a related field",
            "Bachelor's Degree in International Business",
            True,
        ),
    ]

    for requirement, evidence, expected in cases:
        assessment = evidence_module._assess_responsibility_support(
            requirement,
            evidence,
            {"source_section": "education", "role": evidence},
        )
        assert assessment["verified_support"] is expected


def test_responsibility_support_does_not_promote_generic_essential_evidence() -> None:
    generic_tool = evidence_module._assess_responsibility_support(
        "Use Claude Code daily",
        "Used a generic tool daily",
    )
    generic_domain = evidence_module._assess_responsibility_support(
        "Experience in executive search",
        "Conducted product-market research",
    )
    exact_tool = evidence_module._assess_responsibility_support(
        "Use Claude Code daily",
        "Used Claude Code daily",
    )
    exact_domain = evidence_module._assess_responsibility_support(
        "Experience in executive search",
        "Conducted executive search research",
    )

    assert generic_tool["candidate_match"] is True
    assert generic_tool["verified_support"] is False
    assert generic_domain["candidate_match"] is True
    assert generic_domain["verified_support"] is False
    assert exact_tool["verified_support"] is True
    assert exact_domain["verified_support"] is True


@pytest.mark.parametrize(
    ("requirement", "proof", "metadata"),
    [
        ("Dashboards in Grafana erstellen und weiterentwickeln", "Maintained regional sales dashboards in Power BI.", {}),
        ("Build dashboards in Grafana", "Built regional sales dashboards in Power BI.", {}),
        ("Conduct market and competitor research", "Planned to conduct market and competitor research.", {}),
        ("Conduct market and competitor research", "Would conduct market and competitor research.", {}),
        ("Conduct market and competitor research", "Conduct market and competitor research if needed.", {}),
        ("Conduct market and competitor research", "Conduct market and competitor research", {"source_section": "certifications"}),
        ("Bachelor degree in computer science", "Expected Bachelor degree in computer science", {"source_section": "education"}),
        ("Build dashboards in Grafana", "Built dashboards in Power BI and monitored Grafana alerts.", {}),
        ("Build reports using Python", "Built reports using Excel and used Python for payroll.", {}),
        ("Build reports using Python for 3 years", "Used SQL for 5 years and built reports using Python for 1 year.", {}),
        ("Maintain accurate recruitment databases", "Completed a data analytics certification.",
         {"source_section": "certifications", "role": "Data Analyst"}),
        ("Take responsibility for fulfillment teams", "Managed a software project through delivery.",
         {"name": "Workflow project"}),
        ("Support the team in conducting KYC checks", "Supported the team with calendar coordination.", {}),
        ("Maintain accurate CRM records using Salesforce", "Maintained accurate research records using Excel.", {}),
        ("Discuss results with model validation teams", "Reviewed results and coordinated with sales teams.", {}),
        ("Work on customer projects", "Worked on a personal coding exercise.", {}),
        ("Support", "Supported internal administration.", {}),
        ("Build SQL dashboards", "Investigated SQL query performance.",
         {"name": "Build SQL dashboards", "business_value": "Build SQL dashboards"}),
        ("Experience in executive search", "Conducted executive product research.", {}),
        ("Experience in research and recruitment", "Conducted market research.", {"source_section": "experiences"}),
        ("Bachelor degree in computer science", "Completed a course assignment.",
         {"source_section": "education", "role": "Bachelor degree in computer science"}),
        ("Use Claude Code daily", "Used a generic code editor daily.",
         {"name": "Claude Code project"}),
    ],
)
def test_responsibility_full_proof_requires_actual_action_and_scope(requirement, proof, metadata):
    assessment = evidence_module._assess_responsibility_support(requirement, proof, metadata)
    assert assessment["verified_support"] is False


@pytest.mark.parametrize(
    ("requirement", "proof"),
    [
        ("Conduct market and competitor research", "Conducted market research, including competitor benchmarking."),
        ("Conduct market and competitor research", "Planned and conducted market and competitor research."),
        ("Conduct market and competitor research", "Conducted market and competitor research that will inform strategy."),
        ("Manage fulfillment teams", "Managed fulfillment teams across regional facilities."),
        ("Build dashboards in Grafana", "Built monitoring dashboards in Grafana."),
        ("Build dashboards in Grafana", "Built and deployed dashboards in Grafana."),
        ("Build dashboards and maintain reports", "Built dashboards and maintained reports."),
        ("Build reports using Python for 3 years", "Used SQL for 1 year and built reports using Python for 4 years."),
        ("Support the team in conducting KYC checks", "Supported the team in conducting KYC checks."),
        ("Maintain accurate CRM records using Salesforce", "Maintained accurate CRM records using Salesforce."),
        ("Experience in executive search or recruitment", "Conducted recruitment interviews."),
        ("Experience in research and recruitment", "Conducted recruitment research."),
        ("Use Claude Code for at least 3 years", "Used Claude Code for 4 years."),
    ],
)
def test_responsibility_direct_scope_preserves_valid_work(requirement, proof):
    assert evidence_module._assess_responsibility_support(requirement, proof)["verified_support"] is True


def test_responsibility_support_map_cannot_stitch_fragments_or_parent_metadata():
    requirement = [{"source_requirement_id": "duty", "text": "Build dashboards in Grafana"}]
    items = [
        {"evidence_id": "cross-fragment", "text": "Built dashboards in Power BI. Reviewed Grafana permissions."},
        {"evidence_id": "parent-title", "text": "Built dashboards in Power BI.", "name": "Grafana project"},
        {"evidence_id": "direct", "text": "Built dashboards in Grafana."},
    ]
    assert evidence_module._responsibility_support_map(items, requirement) == {"duty": ["direct"]}


def test_responsibility_support_requires_all_mandatory_constraint_facts() -> None:
    cases = [
        (
            "Build reports using Python",
            "Built reports using Excel",
            False,
        ),
        (
            "Use Claude Code for at least 3 years",
            "Built a tool for workflow automation",
            False,
        ),
        (
            "Bachelor degree in computer science",
            "Bachelor degree in international business",
            False,
        ),
        (
            "Build reports using Python",
            "Built reports using Python",
            True,
        ),
        (
            "Use Claude Code for at least 3 years",
            "Used Claude Code for 4 years",
            True,
        ),
        (
            "Bachelor degree in computer science",
            "Bachelor degree in computer science",
            True,
        ),
    ]

    for requirement, evidence, expected in cases:
        assessment = evidence_module._assess_responsibility_support(requirement, evidence)

        assert set(assessment) >= {
            "candidate_match",
            "action_match",
            "object_match",
            "entity_match",
            "duration_match",
            "level_domain_match",
            "verified_support",
        }
        assert assessment["verified_support"] is expected


def test_project_fragment_does_not_inherit_unrelated_project_skill() -> None:
    item = evidence_module._normalise_project_entry(
        {
            "name": "Mixed project",
            "skills": ["SQL"],
            "highlights": ["5 years production Python"],
        },
        project_index=0,
    )
    descriptor = build_required_skill_descriptors(
        {"required_skills": ["more than 3 years production SQL"]}
    )[0]

    assessment = evidence_module._assess_requirement_support(item, descriptor, None)

    assert assessment["qualified_support"] is False


def test_strict_experience_policy_distinguishes_project_and_employment_sources() -> None:
    descriptor = build_required_skill_descriptors(
        {"required_skills": ["Power BI commercial experience"]}
    )[0]
    project_item = {
        "evidence_type": "candidate_evidence",
        "source_section": "projects",
        "skills": ["Power BI"],
        "text": "Built a Power BI dashboard from sales data.",
    }
    employment_item = {
        "evidence_type": "experience_entry",
        "source_section": "experiences",
        "skills": ["Power BI"],
        "text": "Maintained Power BI dashboards in a commercial team.",
    }

    project_assessment = evidence_module._assess_requirement_support(
        project_item,
        descriptor,
        {"cv_analysis": {"experience_evidence_mode": "strict"}},
    )
    canonical_project_assessment = evidence_module._assess_requirement_support(
        project_item,
        descriptor,
        {"evidence_retrieval": {"experience_evidence_mode": "strict"}},
    )
    employment_assessment = evidence_module._assess_requirement_support(
        employment_item,
        descriptor,
        {"cv_analysis": {"experience_evidence_mode": "strict"}},
    )

    assert project_assessment["professional_evidence_required"] is True
    assert project_assessment["qualified_support"] is False
    assert canonical_project_assessment == project_assessment
    assert employment_assessment["professional_evidence_required"] is False
    assert employment_assessment["qualified_support"] is True


def test_strict_experience_policy_allows_explicit_project_acceptance() -> None:
    descriptor = {
        "canonical_skill": "power bi",
        "requirement": "Power BI academic projects accepted",
        "qualifiers": {},
    }
    assessment = evidence_module._assess_requirement_support(
        {
            "evidence_type": "candidate_evidence",
            "source_section": "projects",
            "skills": ["Power BI"],
            "text": "Built a Power BI dashboard as an academic project.",
        },
        descriptor,
        {"cv_analysis": {"experience_evidence_mode": "strict"}},
    )

    assert assessment["professional_evidence_required"] is False
    assert assessment["qualified_support"] is True


def test_strict_experience_policy_rejects_negated_project_acceptance() -> None:
    descriptor = {
        "canonical_skill": "python",
        "requirement": "Production Python experience; academic projects do not count",
        "qualifiers": {"context": {"all_of": ["production"]}},
    }
    assessment = evidence_module._assess_requirement_support(
        {
            "evidence_type": "project_entry",
            "source_section": "projects",
            "skills": ["Python"],
            "text": "Built a production Python service as a project.",
        },
        descriptor,
        {"cv_analysis": {"experience_evidence_mode": "strict"}},
    )

    assert assessment["professional_evidence_required"] is True
    assert assessment["qualified_support"] is False


def test_strict_experience_policy_rejects_education_as_professional_tenure() -> None:
    descriptor = {
        "canonical_skill": "python",
        "requirement": "two years Python experience",
        "qualifiers": {"duration": {"comparator": "gte", "months": 24}},
    }
    assessment = evidence_module._assess_requirement_support(
        {
            "evidence_type": "candidate_evidence",
            "source_section": "education",
            "skills": ["Python"],
            "text": "Studied Python for two years.",
        },
        descriptor,
        {"cv_analysis": {"experience_evidence_mode": "strict"}},
    )

    assert assessment["professional_evidence_required"] is True
    assert assessment["qualified_support"] is False


def test_strict_experience_policy_does_not_treat_skill_level_as_seniority() -> None:
    descriptor = build_required_skill_descriptors(
        {"required_skills": ["advanced SQL"]}
    )[0]
    assessment = evidence_module._assess_requirement_support(
        {
            "evidence_type": "project_entry",
            "source_section": "projects",
            "skills": ["SQL"],
            "text": "Used advanced SQL for analytics.",
        },
        descriptor,
        {"cv_analysis": {"experience_evidence_mode": "strict"}},
    )

    assert assessment["experience_gap_reasons"] == []
    assert assessment["qualified_support"] is True


@pytest.mark.parametrize(
    ("requirement", "evidence", "expected"),
    [
        ("more than 3 years SQL", "less than 4 years SQL", False),
        ("more than 3 years SQL", "more than 4 years SQL", True),
        ("more than 3 years SQL", "at least 3 years SQL", False),
        ("18 months SQL", "2 years SQL", True),
        ("at most 3 years SQL", "2 years SQL", False),
        ("under 3 years SQL", "2 years SQL", False),
        ("no less than 3 years SQL", "4 years SQL", True),
        ("weniger als 3 Jahre SQL", "2 years SQL", False),
    ],
)
def test_duration_qualifiers_compare_intervals(
    requirement: str,
    evidence: str,
    expected: bool,
) -> None:
    requirement_duration = evidence_module._parse_duration_qualifier(requirement)
    evidence_duration = evidence_module._parse_duration_qualifier(evidence)

    assert evidence_module._duration_satisfies(requirement_duration or {}, evidence_duration or {}) is expected


def test_duration_negation_and_german_context_aliases_fail_closed() -> None:
    assert evidence_module._parse_duration_qualifier("without 3 years SQL")["negated"] is True
    descriptor = build_required_skill_descriptors(
        {"required_skills": ["mindestens 3 Jahre Produktionsumgebung SQL"]}
    )[0]
    item = _cached_evidence_item("ev-sql", ["SQL"], "5 Jahre Produktion SQL")

    assessment = evidence_module._assess_requirement_support(item, descriptor, None)

    assert descriptor["qualifiers"]["context"] == {"all_of": ["production"]}
    assert assessment["qualified_support"] is True


def test_qualified_requirement_does_not_transfer_qualifiers_between_skills_in_one_evidence_item() -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item(
            "ev-mixed",
            ["SQL", "Python"],
            "4 years production SQL and Python in classroom training",
        )
    )

    bundle = retrieve_evidence_bundle(
        profile,
        {"required_skills": ["more than 3 years production SQL"]},
        1,
        config={"cv_analysis": {"semantic_alignment": {"enabled": False}}},
    )

    assert bundle["requirement_support"]["qualified"]["canonical"] == {}


def test_qualified_requirement_uses_same_skill_bound_source_fragment() -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item(
            "ev-bound",
            ["SQL", "Python"],
            "4 years production SQL; Python used in classroom training",
        )
    )

    bundle = retrieve_evidence_bundle(
        profile,
        {"required_skills": ["more than 3 years production SQL"]},
        1,
        config={"cv_analysis": {"semantic_alignment": {"enabled": False}}},
    )

    requirement_ref = build_required_skill_descriptors(
        {"required_skills": ["more than 3 years production SQL"]}
    )[0]["requirement_instance_id"]
    assert bundle["requirement_support"]["qualified"]["canonical"] == {
        requirement_ref: ["ev-bound"]
    }


def test_requirement_gain_preserves_global_budget_and_weight_zero_matches_baseline() -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-broad", ["SQL"], "SQL Python"),
        _cached_evidence_item("ev-a-sql", ["SQL"], "SQL"),
        _cached_evidence_item("ev-b-python", ["Python"], "Python"),
    )
    job = {
        "required_skills": ["SQL", "Python"],
        "required_skill_entities": [
            {"raw_text": "SQL", "canonical": "sql"},
            {"raw_text": "Python", "canonical": "python"},
        ],
    }
    baseline_config = {
        "cv_analysis": {
            "semantic_alignment": {"enabled": False},
            "selection_policy": {"requirement_gain_weight": 0.0},
        }
    }
    baseline = retrieve_evidence_bundle(profile, job, 2, config=baseline_config)
    explicit_zero = retrieve_evidence_bundle(
        profile,
        job,
        2,
        config={
            "cv_analysis": {
                "semantic_alignment": {"enabled": False},
                "selection_policy": {"requirement_gain_weight": 0.0},
            }
        },
    )
    treatment = retrieve_evidence_bundle(
        profile,
        job,
        2,
        config={
            "cv_analysis": {
                "semantic_alignment": {"enabled": False},
                "selection_policy": {"requirement_gain_weight": 0.10},
            }
        },
    )

    assert baseline["selected_evidence_ids"] == explicit_zero["selected_evidence_ids"]
    assert len(treatment["selected_evidence_ids"]) == 2
    assert baseline["selected_evidence_ids"] != treatment["selected_evidence_ids"]
    assert "ev-b-python" in treatment["selected_evidence_ids"]
    assert treatment["selection_policy"]["requirement_gain_weight"] == 0.10

def test_uniform_projection_does_not_select_equal_cross_section_filler() -> None:
    profile = _v2_profile()
    document_id = profile["source_documents"][0]["id"]
    source_refs = [{"document_id": document_id}]
    profile["experiences"] = [
        {
            "id": "exp_equal",
            "role": "Analyst",
            "company": "Example",
            "source_refs": source_refs,
            "evidence": [{"id": "ev_b", "kind": "work_achievement", "title": "SQL", "text": "Built SQL reports", "source_refs": source_refs}],
        }
    ]
    profile["education"] = [
        {
            "id": "edu_equal",
            "degree": "Analyst",
            "institution": "Example",
            "source_refs": source_refs,
            "evidence": [{"id": "ev_a", "kind": "thesis", "title": "SQL", "text": "Built SQL reports", "source_refs": source_refs}],
        }
    ]
    for section in ("projects", "achievements", "certifications", "volunteering"):
        profile[section] = []
    profile["skills"] = []
    profile["role_families"] = []
    profile["domain_tags"] = []
    profile["responsibility_themes"] = []

    bundle = retrieve_evidence_bundle(profile, {"required_skills": ["SQL"]}, 2)

    assert [item["evidence_id"] for item in bundle["selected_evidence"]] == ["ev_a"]


# ── schema and ordering ───────────────────────────────────────────────────────

def test_retrieve_evidence_returns_normalized_schema() -> None:
    """All returned items must have evidence_id, evidence_type, score, source_ref."""
    mock_profile = {
        "projects": [
            {"name": "GA4", "skills": ["SQL", "BigQuery"], "business_value": "analytics"},
            {"name": "ETL", "skills": ["Python", "Airflow"], "business_value": "automation"},
        ],
        "achievements": [{"text": "Reduced latency", "category": "performance"}],
    }
    jd_skills = ["SQL", "BigQuery"]
    evidence = retrieve_evidence(mock_profile, jd_skills, top_k=3)
    assert len(evidence) <= 3
    assert evidence[0]["name"] == "GA4"  # best match first
    for item in evidence:
        assert "evidence_id" in item
        assert "evidence_type" in item
        assert "score" in item
        assert "source_ref" in item


# ── evidence types ────────────────────────────────────────────────────────────

def test_retrieve_evidence_achievement_with_no_skills() -> None:
    """Achievements with no explicit skills still appear in ranked output."""
    mock_profile = {
        "projects": [],
        "achievements": [{"text": "Promoted to senior engineer", "category": "career"}],
    }
    evidence = retrieve_evidence(mock_profile, jd_skills=["SQL"], top_k=5)
    assert len(evidence) == 1
    assert evidence[0]["evidence_type"] == "achievement"


def test_retrieve_evidence_experience_bullets() -> None:
    """Experience bullets are included in the ranked pool."""
    mock_profile = {
        "projects": [],
        "achievements": [],
        "experiences": [{
            "role": "DE", "company": "Acme",
            "bullets": [{"text": "Built SQL pipelines", "skills": ["SQL"]}],
        }],
    }
    evidence = retrieve_evidence(mock_profile, jd_skills=["SQL"], top_k=5)
    assert len(evidence) == 1
    assert evidence[0]["evidence_type"] == "experience_entry"
    assert evidence[0]["role"] == "DE"
    assert evidence[0]["company"] == "Acme"
    assert evidence[0]["bullets"] == ["Built SQL pipelines"]


def test_retrieve_evidence_preserves_multiple_relevant_experience_entries() -> None:
    mock_profile = {
        "projects": [
            {"name": "GA4 Platform", "skills": ["BigQuery", "dbt"], "business_value": "analytics"},
            {"name": "Fraud Detection", "skills": ["Python", "SQL"], "business_value": "fraud"},
        ],
        "achievements": [{"text": "Reduced latency by 40%", "skills": ["BigQuery"]}],
        "experiences": [
            {
                "role": "Senior Data Engineer",
                "company": "Acme",
                "start": "2023-01",
                "end": "present",
                "bullets": [
                    {"text": "Built BigQuery pipelines", "skills": ["BigQuery", "SQL"]},
                    {"text": "Maintained dbt models", "skills": ["dbt", "SQL"]},
                ],
            },
            {
                "role": "Data Engineer",
                "company": "Fintech Startup",
                "start": "2021-06",
                "end": "2022-12",
                "bullets": [
                    {"text": "Implemented fraud detection features", "skills": ["Python", "SQL"]},
                    {"text": "Built self-service reporting", "skills": ["SQL"]},
                ],
            },
        ],
    }

    evidence = retrieve_evidence(mock_profile, jd_skills=["SQL", "BigQuery", "Python"], top_k=5)

    experience_entries = [item for item in evidence if item["evidence_type"] == "experience_entry"]
    assert len(experience_entries) >= 2
    assert experience_entries[0]["role"] == "Senior Data Engineer"
    assert experience_entries[1]["role"] == "Data Engineer"


def test_retrieve_evidence_project_entry_preserves_rich_fields() -> None:
    mock_profile = {
        "projects": [
            {
                "name": "FitCV",
                "duration": "2024-01 — present",
                "url": "https://example.com/fitcv",
                "skills": ["Python", "BigQuery"],
                "tech_stack": [
                    "Backend: Python, FastAPI",
                    "Data: BigQuery",
                    "AI: Gemini",
                ],
                "business_value": "Reduced CV tailoring time from 2 hours to 5 minutes.",
                "highlights": [
                    "Ingested 5000+ postings",
                    "Achieved 89% relevance score",
                    "Serves 20+ candidates",
                ],
            }
        ],
        "achievements": [],
        "experiences": [],
    }

    evidence = retrieve_evidence(mock_profile, jd_skills=["Python", "BigQuery", "Gemini"], top_k=5)

    assert len(evidence) == 1
    assert evidence[0]["evidence_type"] == "project_entry"
    assert evidence[0]["name"] == "FitCV"
    assert evidence[0]["duration"] == "2024-01 — present"
    assert evidence[0]["url"] == "https://example.com/fitcv"
    assert evidence[0]["business_value"] == "Reduced CV tailoring time from 2 hours to 5 minutes."
    assert evidence[0]["tech_stack"] == [
        "Backend: Python, FastAPI",
        "Data: BigQuery",
    ]
    assert evidence[0]["highlights"] == [
        "Ingested 5000+ postings",
        "Achieved 89% relevance score",
    ]


def test_retrieve_evidence_sparse_project_entry_is_valid() -> None:
    mock_profile = {
        "projects": [
            {
                "name": "Internal Reporting Tool",
                "duration": "2022",
                "skills": ["Python", "SQL"],
            }
        ],
        "achievements": [],
        "experiences": [],
    }

    evidence = retrieve_evidence(mock_profile, jd_skills=["Python"], top_k=5)

    assert len(evidence) == 1
    assert evidence[0]["evidence_type"] == "project_entry"
    assert evidence[0]["name"] == "Internal Reporting Tool"
    assert evidence[0]["duration"] == "2022"
    assert evidence[0]["skills"] == ["Python", "SQL"]
    assert evidence[0]["tech_stack"] == []
    assert evidence[0]["highlights"] == []
    assert evidence[0]["business_value"] == ""


def test_retrieve_evidence_preserves_multiple_relevant_project_entries() -> None:
    mock_profile = {
        "projects": [
            {
                "name": "FitCV",
                "skills": ["Python", "BigQuery", "Gemini"],
                "business_value": "Reduced CV tailoring time",
                "highlights": ["Ingested 5000+ postings"],
            },
            {
                "name": "Fraud Detection",
                "skills": ["Python", "Kafka", "SQL"],
                "business_value": "Processed 10000 transactions/minute",
                "highlights": ["94% precision"],
            },
        ],
        "achievements": [
            {"text": "Promoted to team lead", "skills": ["Leadership"]},
            {"text": "Published analytics package", "skills": ["Python"]},
        ],
        "experiences": [],
    }

    evidence = retrieve_evidence(mock_profile, jd_skills=["Python", "SQL", "BigQuery"], top_k=4)

    project_entries = [item for item in evidence if item["evidence_type"] == "project_entry"]
    assert len(project_entries) >= 2
    assert [item["name"] for item in project_entries[:2]] == ["FitCV", "Fraud Detection"]


def test_retrieve_evidence_caps_bullets_within_experience_entries() -> None:
    mock_profile = {
        "projects": [],
        "achievements": [],
        "experiences": [
            {
                "role": "Senior Data Engineer",
                "company": "Acme",
                "start": "2023-01",
                "end": "present",
                "bullets": [
                    {"text": "Built BigQuery pipelines", "skills": ["BigQuery", "SQL"]},
                    {"text": "Maintained dbt models", "skills": ["dbt", "SQL"]},
                    {"text": "Ran Airflow orchestration", "skills": ["Airflow"]},
                ],
            }
        ],
    }

    evidence = retrieve_evidence(mock_profile, jd_skills=["SQL", "BigQuery"], top_k=5)

    assert len(evidence) == 1
    assert evidence[0]["evidence_type"] == "experience_entry"
    assert len(evidence[0]["bullets"]) == 2
    assert evidence[0]["bullets"] == [
        "Built BigQuery pipelines",
        "Maintained dbt models",
    ]


def test_retrieve_evidence_selects_different_experience_bullets_for_different_jds() -> None:
    mock_profile = {
        "projects": [],
        "achievements": [],
        "experiences": [
            {
                "role": "Data Engineer",
                "company": "Fintech Startup",
                "start": "2021-06",
                "end": "2022-12",
                "bullets": [
                    {"text": "Built self-service Looker dashboards for KPI monitoring.", "skills": ["Looker", "Analytics"]},
                    {"text": "Automated KPI reporting workflows for analytics stakeholders.", "skills": ["Python", "Analytics"]},
                    {"text": "Implemented fraud detection features using BigQuery ML.", "skills": ["BigQuery ML", "Python"]},
                ],
            }
        ],
    }

    analytics_evidence = retrieve_evidence(mock_profile, jd_skills=["Analytics", "Looker", "Reporting"], top_k=5)
    ml_evidence = retrieve_evidence(mock_profile, jd_skills=["Python", "BigQuery ML", "Fraud"], top_k=5)

    analytics_bullets = analytics_evidence[0]["bullets"]
    ml_bullets = ml_evidence[0]["bullets"]

    assert analytics_bullets != ml_bullets
    assert "Built self-service Looker dashboards for KPI monitoring." in analytics_bullets
    assert "Implemented fraud detection features using BigQuery ML." in ml_bullets


# ── edge cases ────────────────────────────────────────────────────────────────

def test_retrieve_evidence_empty_jd_skills() -> None:
    """Empty JD skill list: items still returned (no crash), scores are low but defined."""
    mock_profile = {
        "projects": [{"name": "X", "skills": ["SQL"], "business_value": ""}],
        "achievements": [],
    }
    evidence = retrieve_evidence(mock_profile, jd_skills=[], top_k=5)
    assert len(evidence) == 1
    assert 0.0 <= evidence[0]["score"] <= 1.0


def test_retrieve_evidence_tie_breaking_is_deterministic() -> None:
    """Two items with identical scores must return in a stable, deterministic order."""
    mock_profile = {
        "projects": [
            {"name": "A", "skills": ["SQL"], "business_value": ""},
            {"name": "B", "skills": ["SQL"], "business_value": ""},
        ],
        "achievements": [],
    }
    ev1 = retrieve_evidence(mock_profile, jd_skills=["SQL"], top_k=5)
    ev2 = retrieve_evidence(mock_profile, jd_skills=["SQL"], top_k=5)
    assert [e["name"] for e in ev1] == [e["name"] for e in ev2]


def test_retrieve_evidence_bundle_merges_channels_and_dedupes_by_evidence_id() -> None:
    profile = {
        "preferences": {
            "target_role": "Data Analyst",
            "role_families": ["analytics"],
            "domains": ["banking"],
        },
        "experiences": [
            {
                "id": "exp_1",
                "role": "Business Data Analyst",
                "company": "Bank Corp",
                "role_family": "analytics",
                "domain_tags": ["banking"],
                "responsibility_themes": ["dashboarding", "kpi_reporting"],
                "bullets": [
                    {
                        "text": "Built KPI dashboards in Power BI and SQL for banking stakeholders.",
                        "skills": ["SQL", "Power BI"],
                    }
                ],
            }
        ],
        "projects": [],
        "achievements": [],
        "skills": [{"name": "SQL"}],
    }
    job = {
        "job_url": "https://example.com/job-1",
        "title": "Data Analyst - Retail Banking",
        "job_family": "analytics",
        "domain": "banking",
        "required_skills_canonical": ["sql"],
        "responsibilities": ["Build KPI dashboards for retail banking stakeholders"],
    }

    bundle = retrieve_evidence_bundle(profile, job, top_k=3)

    assert bundle["channel_counts"]["required_skill_support"] >= 1
    assert bundle["channel_counts"]["role_alignment"] >= 1
    assert bundle["channel_counts"]["domain_alignment"] >= 1
    assert bundle["channel_counts"]["responsibility_alignment"] >= 1
    assert bundle["merged_pool_size"] >= 1
    assert len(bundle["assessment_candidates"]) == bundle["deduped_pool_size"]
    assert bundle["deduped_pool_size"] == 1
    assert len(bundle["selected_evidence"]) == 1
    assert bundle["selected_evidence_ids"] == [bundle["selected_evidence"][0]["evidence_id"]]
    assert set(bundle["selected_evidence"][0]["matched_channels"]) == {
        "required_skill_support",
        "role_alignment",
        "domain_alignment",
        "responsibility_alignment",
    }


def test_retrieve_evidence_bundle_returns_bounded_final_top_k_with_selection_reasons() -> None:
    profile = {
        "preferences": {
            "target_role": "Data Engineer",
            "role_families": ["data_engineering"],
            "domains": ["banking", "analytics"],
        },
        "experiences": [
            {
                "id": "exp_1",
                "role": "Data Engineer",
                "company": "Finbank",
                "role_family": "data_engineering",
                "domain_tags": ["banking"],
                "responsibility_themes": ["etl", "reporting_automation"],
                "bullets": [
                    {"text": "Built SQL ETL pipelines for banking reporting.", "skills": ["SQL", "ETL"]},
                ],
            }
        ],
        "projects": [
            {
                "id": "proj_1",
                "name": "Analytics Platform",
                "skills": ["Python", "dbt"],
                "domain_tags": ["analytics"],
                "responsibility_themes": ["dashboarding"],
                "business_value": "Supported KPI reporting across analytics teams.",
                "highlights": ["Created KPI dashboards for analytics stakeholders."],
            },
            {
                "id": "proj_2",
                "name": "Streaming Fraud Detection",
                "skills": ["Python", "Kafka"],
                "domain_tags": ["banking"],
                "responsibility_themes": ["fraud_detection"],
                "business_value": "Improved fraud detection in banking.",
                "highlights": ["Implemented real-time fraud detection features."],
            },
        ],
        "achievements": [
            {"id": "ach_1", "text": "Improved KPI reporting latency", "domain_tags": ["analytics"]},
        ],
        "skills": [{"name": "SQL"}, {"name": "Python"}],
    }
    job = {
        "job_url": "https://example.com/job-2",
        "title": "Senior Data Engineer",
        "job_family": "data_engineering",
        "domain": "banking",
        "required_skills_canonical": ["sql", "python"],
        "responsibilities": [
            "Build ETL pipelines",
            "Support KPI reporting for banking stakeholders",
        ],
    }

    bundle = retrieve_evidence_bundle(profile, job, top_k=2)

    assert len(bundle["selected_evidence"]) == 2
    assert len(bundle["selected_evidence_ids"]) == 2
    assert len(set(bundle["selected_evidence_ids"])) == 2
    for item in bundle["selected_evidence"]:
        assert item["selection_reasons"]
        assert item["matched_channels"]
        assert item["selection_score"] >= 0.0


def test_canonical_retrieval_settings_preserve_selected_cv_evidence() -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-python", ["Python"], "Built Python data pipelines"),
        _cached_evidence_item("ev-sql", ["SQL"], "Built SQL reporting"),
    )
    job = {"required_skills": ["Python"], "responsibilities": ["Build data pipelines"]}
    selection_policy = {
        "channel_weights": {channel: (1.0 if channel == "required_skill_support" else 0.0) for channel in evidence_module.RETRIEVAL_CHANNELS},
        "requirement_gain_weight": 0.0,
        "quotas": {"project_entry_top_k": 1},
    }
    semantic_alignment = {"enabled": False, "channel_pool_size": 2}
    legacy = retrieve_evidence_bundle(
        profile,
        job,
        top_k=1,
        config={"cv_analysis": {"semantic_alignment": semantic_alignment, "selection_policy": selection_policy}},
    )
    canonical = retrieve_evidence_bundle(
        profile,
        job,
        top_k=1,
        config={"evidence_retrieval": {"semantic_alignment": semantic_alignment, "selection_policy": selection_policy}},
    )

    assert canonical["selected_evidence_ids"] == legacy["selected_evidence_ids"]
    assert canonical["selected_evidence"] == legacy["selected_evidence"]
    assert canonical["selection_policy"] == legacy["selection_policy"]


def test_retrieve_evidence_bundle_does_not_fill_top_k_without_marginal_gain() -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-sql-a", ["SQL"], "SQL reporting"),
        _cached_evidence_item("ev-sql-b", ["SQL"], "SQL reporting"),
    )

    bundle = retrieve_evidence_bundle(
        profile,
        {"required_skills": ["SQL"]},
        top_k=2,
        config={
            "cv_analysis": {
                "semantic_alignment": {"enabled": False, "channel_pool_size": 2},
                "selection_policy": {
                    "channel_weights": {channel: 1.0 if channel == "required_skill_support" else 0.0 for channel in evidence_module.RETRIEVAL_CHANNELS},
                    "multi_channel_bonus": 0.0,
                    "residual_score_factor": 0.0,
                    "requirement_gain_weight": 0.0,
                },
            }
        },
    )

    assert bundle["selected_evidence_ids"] == ["ev-sql-a"]


def test_cross_language_retrieval_keeps_relevant_evidence_and_traceability() -> None:
    localized_pairs = (
        (
            "Analyze sales data and report performance",
            "Analyzed sales data and reported performance",
            "Organized office events and booked travel",
        ),
        (
            "Analysiere Verkaufsdaten und berichte die Leistung",
            "Analysierte Verkaufsdaten und berichtete die Leistung",
            "Organisierte Büroveranstaltungen und buchte Reisen",
        ),
    )
    for requirement, relevant_text, irrelevant_text in localized_pairs:
        profile = _cached_evidence_profile(
            _cached_evidence_item("ev-relevant", ["analysis", "reporting"], relevant_text),
            _cached_evidence_item("ev-irrelevant", ["office administration"], irrelevant_text),
        )
        profile["_projected_evidence_pool"][0]["parent_id"] = "exp-shared"
        profile["_projected_evidence_pool"][1]["parent_id"] = "exp-shared"
        bundle = retrieve_evidence_bundle(
            profile,
            {
                "title": "Analyst",
                "job_family": "analysis",
                "required_skills_canonical": ["analysis", "reporting"],
                "responsibilities": [requirement],
            },
            top_k=2,
            config={"cv_analysis": {"semantic_alignment": {"enabled": False, "channel_pool_size": 2}}},
        )
        selected = bundle["selected_evidence"]
        assert [item["evidence_id"] for item in selected] == ["ev-relevant"]
        assert selected[0]["parent_id"] == "exp-shared"
        assert "ev-relevant" in bundle["selected_evidence_ids"]


def test_required_skill_retrieval_rejects_non_equivalent_near_alias() -> None:
    score = evidence_module._score_required_skill_support(
        {
            "skills": ["JavaScript"],
            "scoring_context": "Built JavaScript applications.",
        },
        {"required_skills": ["Java"]},
    )
    assert score == 0.0

def test_retrieve_evidence_bundle_emits_responsibility_scoped_selected_support() -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-sql", ["SQL"], "Built SQL pipelines"),
        _cached_evidence_item("ev-dashboard", ["dashboarding"], "Created dashboards"),
    )

    bundle = retrieve_evidence_bundle(
        profile,
        {
            "responsibilities": ["Build SQL pipelines", "Create dashboards"],
            "responsibility_entities": [
                {"source_requirement_id": "req-sql", "text": "Build SQL pipelines"},
                {"source_requirement_id": "req-dashboard", "text": "Create dashboards"},
            ],
        },
        top_k=2,
        config={
            "cv_analysis": {
                "semantic_alignment": {"enabled": False, "channel_pool_size": 2},
            }
        },
    )

    selected = bundle["requirement_support"]["responsibility"]["selected"]
    assert selected["req-sql"] == ["ev-sql"]
    assert selected["req-dashboard"] == ["ev-dashboard"]


def test_contextual_assignments_preserve_direct_proof_priority_and_diagnostics() -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-context", [], "Supported SOP development and interdepartmental coordination."),
        _cached_evidence_item("ev-direct", ["SQL"], "Built SQL pipelines."),
    )
    job = {
        "responsibilities": ["Support stakeholder management.", "Build SQL pipelines"],
        "responsibility_entities": [
            {"source_requirement_id": "context", "text": "Support stakeholder management."},
            {"source_requirement_id": "direct", "text": "Build SQL pipelines"},
        ],
    }
    config = {"cv_analysis": {"semantic_alignment": {"enabled": False, "channel_pool_size": 2},
                              "diagnostics": {"full_stage_traces": True}}}
    one = retrieve_evidence_bundle(profile, job, top_k=1, config=config)
    assert one["selected_evidence_ids"] == ["ev-direct"]
    two = retrieve_evidence_bundle(profile, job, top_k=2, config=config)
    assert two["requirement_support"]["responsibility"]["selected"] == {"direct": ["ev-direct"]}
    assert two["responsibility_context"]["selected"] == {"context": ["ev-context"]}
    picked = next(item for item in two["selected_evidence"] if item["evidence_id"] == "ev-context")
    assert picked["contextual_requirement_ids"] == ["context"]
    assert picked["supported_requirement_ids"] == []
    assert picked["responsibility_requirement_ids"] == []
    assert picked.get("support_state") != "supported"
    assert two["stage_traces"]["assignment"] == ["direct::ev-direct"]
    assert two["stage_traces"]["verification"] == ["direct::ev-direct"]
    assert two["runtime_telemetry"]["counts"]["assigned"] == 1
    assert two["runtime_telemetry"]["counts"]["verified"] == 1
    shortlist = retrieve_evidence_bundle(profile, job, top_k=2, config={**config, "_shortlist_assessment": True})
    assert "responsibility_context" not in shortlist
    assert all(not item["contextual_requirement_ids"] for item in shortlist["assessment_candidates"])
    assert "context" not in shortlist["requirement_support"]["responsibility"]["canonical"]


def test_contextual_assignments_require_source_fragment_and_named_scope() -> None:
    for requirement, text, metadata in (
        ("You reach for a tool instead of grinding manually. We work with Claude Code daily.",
         "Built a cloud-based machine-learning workflow.", {}),
        ("Support stakeholder management.", "Built SQL pipelines.",
         {"role": "Support stakeholder management", "name": "Managed stakeholder coordination"}),
    ):
        result = evidence_module._assess_responsibility_support(requirement, text, metadata)
        assert result["candidate_match"] is True
        assert result["contextual_match"] is False
        assert result["verified_support"] is False


def test_retrieve_evidence_bundle_uses_semantic_alignment_for_paraphrased_matches(monkeypatch) -> None:
    profile = {
        "preferences": {
            "target_role": "Data Analyst",
            "role_families": ["analytics"],
            "domains": ["banking"],
        },
        "experiences": [
            {
                "id": "exp_1",
                "role": "Analytics Specialist",
                "company": "Finance Co",
                "bullets": [
                    {
                        "text": "Built executive reporting that guided loan portfolio decisions.",
                        "skills": ["SQL", "Power BI"],
                    }
                ],
            }
        ],
        "projects": [],
        "achievements": [],
        "skills": [{"name": "SQL"}],
    }
    job = {
        "job_url": "https://example.com/job-3",
        "title": "Data Analyst - Retail Banking",
        "job_family": "analytics",
        "domain": "retail banking",
        "required_skills_canonical": ["sql"],
        "responsibilities": [
            "Translate raw data into recommendations for banking stakeholders",
        ],
    }
    config = {
        "embedding_backend": "sentence_transformers",
        "embedding_dimension": 3,
        "cv_analysis": {
            "semantic_alignment": {
                "enabled": True,
                "model": "text-embedding-005",
                "required_skill_lexical_weight": 0.70,
                "required_skill_semantic_weight": 0.30,
                "role_lexical_weight": 0.60,
                "role_semantic_weight": 0.40,
                "responsibility_lexical_weight": 0.25,
                "responsibility_semantic_weight": 0.75,
                "domain_lexical_weight": 0.40,
                "domain_semantic_weight": 0.60,
                "channel_pool_size": 4,
            }
        }
    }

    vector_by_text = {
        "retail banking analytics": [1.0, 0.0, 0.0],
        "data analyst retail banking analytics": [0.9, 0.0, 0.0],
        "translate raw data into recommendations for banking stakeholders": [0.0, 1.0, 0.0],
        "built executive reporting that guided loan portfolio decisions power bi sql analytics specialist finance co": [0.8, 0.9, 0.0],
    }

    def fake_generate_embedding(text: str, runtime_config: dict[str, object], model_name: str | None = None) -> dict[str, object]:
        del model_name
        normalized = " ".join(str(text).lower().split())
        return {
            "embedding": vector_by_text.get(normalized, [0.0, 0.0, 1.0]),
            "backend_id": "sentence_transformers",
            "configured_model": "text-embedding-005",
            "dimension": 3,
            "model_revision": None,
            "preprocessing_version": "test",
            "contract_fingerprint": evidence_module.build_embedding_contract_fingerprint(runtime_config)["fingerprint"],
        }

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", fake_generate_embedding)

    bundle = retrieve_evidence_bundle(profile, job, top_k=1, config=config)

    selected = bundle["selected_evidence"][0]
    responsibility_subscores = selected["channel_subscores"]["responsibility_alignment"]
    domain_subscores = selected["channel_subscores"]["domain_alignment"]

    assert selected["semantic_alignment"]["enabled"] is True
    assert selected["semantic_alignment"]["semantic_methods"]["required_skill_support"] == "embedding_similarity"
    assert selected["semantic_alignment"]["semantic_methods"]["role_alignment"] == "embedding_similarity"
    assert selected["semantic_alignment"]["semantic_methods"]["responsibility_alignment"] == "embedding_similarity"
    assert selected["semantic_alignment"]["semantic_methods"]["domain_alignment"] == "embedding_similarity"
    assert responsibility_subscores["semantic"] > 0.7
    assert responsibility_subscores["lexical"] == 0.0
    assert domain_subscores["semantic"] > 0.5
    assert domain_subscores["semantic"] > domain_subscores["lexical"]
    assert bundle["effective_channel_pool_size"] == 4
    assert bundle["selected_evidence_count"] == 1
    assert bundle["semantic_alignment"]["embedding_counts"]["candidate_evidence"]["fresh"] >= 1
    assert bundle["semantic_alignment"]["embedding_counts"]["job_context"]["fresh"] >= 1
    assert isinstance(bundle["unselected_top_candidates"], list)


def test_job_local_channel_degradation_does_not_contaminate_other_jobs(monkeypatch) -> None:
    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-one", ["SQL"], "Built SQL reporting pipelines"),
        _cached_evidence_item("ev-two", ["SQL"], "Built SQL analytics dashboards"),
    )
    config = {
        "embedding_backend": "sentence_transformers",
        "cv_analysis": {
            "semantic_alignment": {
                "enabled": True,
                "required_skill_lexical_weight": 0.70,
                "required_skill_semantic_weight": 0.30,
                "channel_pool_size": 2,
            }
        },
    }

    def semantic_similarity(*, job_texts, item_text, match_detail, runtime_state, **_kwargs):
        if any("broken" in text.casefold() for text in job_texts):
            runtime_state["_run_state"]["semantic_backend_failed"] = True
            runtime_state["_run_state"]["semantic_refreshable_failure"] = True
            return None
        if not job_texts or not item_text:
            return 0.0
        match_detail["matched_query_text"] = job_texts[0]
        return 0.8 if item_text else 0.0

    monkeypatch.setattr(evidence_module, "_semantic_similarity", semantic_similarity)

    def run(order: list[str]) -> dict[str, dict]:
        run_state = evidence_module._semantic_runtime_state()
        output = {}
        for skill in order:
            output[skill] = retrieve_evidence_bundle(
                profile,
                {"required_skills": [skill]},
                top_k=2,
                config=config,
                runtime_state=run_state,
            )
        return output

    broken_then_valid = run(["Broken", "SQL"])
    valid_then_broken = run(["SQL", "Broken"])

    for results in (broken_then_valid, valid_then_broken):
        assert "required_skill_support" in results["Broken"]["semantic_alignment"]["lexical_fallback_channels"]
        assert results["SQL"]["semantic_alignment"]["lexical_fallback_channels"] == []
        assert results["SQL"]["semantic_alignment"]["semantic_methods"]["required_skill_support"] == (
            evidence_module.SEMANTIC_METHOD_EMBEDDING
        )
        assert results["SQL"]["semantic_alignment"]["refreshable_degradation"] is False
    assert broken_then_valid["SQL"]["selected_evidence_ids"] == valid_then_broken["SQL"]["selected_evidence_ids"]
    assert [
        row["channel_scores"]["required_skill_support"]
        for row in broken_then_valid["SQL"]["assessment_candidates"]
    ] == [
        row["channel_scores"]["required_skill_support"]
        for row in valid_then_broken["SQL"]["assessment_candidates"]
    ]


def test_candidate_embedding_cache_reuses_across_runtime_calls(monkeypatch) -> None:
    evidence_module._CANDIDATE_EMBEDDING_CACHE.clear()


def test_compatible_cached_vector_remains_usable_after_backend_failure(monkeypatch) -> None:
    config = {
        "embedding_backend": "sentence_transformers",
        "embedding_dimension": 2,
        "shortlist_embedding_model": "test-model",
    }
    contract = evidence_module.build_embedding_contract_fingerprint(config, configured_model="test-model")["fingerprint"]
    calls: list[str] = []

    def generate(text: str, *_args, **_kwargs) -> dict:
        calls.append(text)
        if text == "provider-fails":
            return {"embedding": None, "failure_scope": "backend", "failure_reason": "credential_error"}
        return {"embedding": [1.0, 0.0], "backend_id": "sentence_transformers", "contract_fingerprint": contract}

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", generate)
    run_state = evidence_module._semantic_runtime_state()
    job_state = evidence_module._semantic_job_runtime_state(run_state)
    assert evidence_module._embed_text_cached(
        "cached-vector", config=config, model_name="test-model", runtime_state=job_state, cache_namespace="job"
    ) == [1.0, 0.0]
    assert evidence_module._embed_text_cached(
        "provider-fails", config=config, model_name="test-model", runtime_state=job_state, cache_namespace="job"
    ) == []
    assert run_state["semantic_backend_failed"] is True
    assert evidence_module._embed_text_cached(
        "cached-vector", config=config, model_name="test-model", runtime_state=job_state, cache_namespace="job"
    ) == [1.0, 0.0]
    assert calls == ["cached-vector", "provider-fails"]


def test_deterministic_input_rejection_is_reused_within_run(monkeypatch) -> None:
    config = {
        "embedding_backend": "sentence_transformers",
        "embedding_dimension": 2,
        "shortlist_embedding_model": "test-model",
    }
    calls = 0

    def reject(*_args, **_kwargs) -> dict:
        nonlocal calls
        calls += 1
        return {
            "embedding": None,
            "failure_scope": "input",
            "failure_reason": "input_exceeds_token_limit",
            "input_diagnostics": {"failure_reason": "input_exceeds_token_limit"},
        }

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", reject)
    run_state = evidence_module._semantic_runtime_state()
    job_state = evidence_module._semantic_job_runtime_state(run_state)
    for _ in range(2):
        assert evidence_module._embed_text_cached(
            "over-limit-input", config=config, model_name="test-model", runtime_state=job_state, cache_namespace="job"
        ) == []
    assert calls == 1
    assert run_state["semantic_input_rejection_count"] == 2


def test_candidate_embedding_cache_hit_does_not_repeat_input_preparation(monkeypatch) -> None:
    evidence_module._CANDIDATE_EMBEDDING_CACHE.clear()


def test_semantic_runtime_embedding_cache_evicts_oldest_entry(monkeypatch) -> None:
    config = {"embedding_backend": "sentence_transformers", "embedding_dimension": 1}
    state = evidence_module._semantic_runtime_state()

    def generate(_text: str, runtime_config: dict[str, object], model_name: str | None = None) -> dict[str, object]:
        return {
            "embedding": [1.0],
            "backend_id": "sentence_transformers",
            "contract_fingerprint": evidence_module.build_embedding_contract_fingerprint(
                runtime_config, configured_model=model_name
            )["fingerprint"],
        }

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", generate)
    first_key = evidence_module.build_embedding_request_identity(
        config, "job summary 0", role="query", model_name="test-model"
    )
    for index in range(evidence_module._SEMANTIC_RUN_VECTOR_CACHE_MAX + 1):
        evidence_module._embed_text_cached(
            f"job summary {index}", config=config, model_name="test-model",
            runtime_state=state, cache_namespace="job",
        )

    assert len(state["embedding_cache"]) == evidence_module._SEMANTIC_RUN_VECTOR_CACHE_MAX
    assert first_key not in state["embedding_cache"]
    config = {
        "embedding_backend": "google_gemini",
        "embedding_model": "gemini-embedding-001",
        "embedding_dimension": 768,
    }
    result = {
        "embedding": [0.25] * 768,
        "backend_id": "google_gemini",
        "contract_fingerprint": evidence_module.build_embedding_contract_fingerprint(
            config, configured_model="gemini-embedding-001"
        )["fingerprint"],
    }
    with patch("fitcv.evidence.generate_embedding_with_metadata", return_value=result) as generate:
        evidence_module._embed_text_cached(
            "Candidate text", config=config, model_name="gemini-embedding-001",
            runtime_state=evidence_module._semantic_runtime_state(), cache_namespace="candidate",
        )
        with patch(
            "fitcv.embeddings.prepare_embedding_input",
            side_effect=AssertionError("cache hit must precede provider token counting"),
        ):
            cached = evidence_module._embed_text_cached(
                "Candidate text", config=config, model_name="gemini-embedding-001",
                runtime_state=evidence_module._semantic_runtime_state(), cache_namespace="candidate",
            )

    assert cached == result["embedding"]
    generate.assert_called_once()
    evidence_module._CANDIDATE_EMBEDDING_CACHE.clear()
    calls = 0
    config = {"embedding_backend": "sentence_transformers", "embedding_dimension": 1}

    def fake_generate_embedding(text: str, runtime_config: dict[str, object], model_name: str | None = None) -> dict[str, object]:
        nonlocal calls
        del text, runtime_config, model_name
        calls += 1
        return {
            "embedding": [1.0],
            "backend_id": "sentence_transformers",
            "configured_model": "text-embedding-005",
            "dimension": 1,
            "model_revision": None,
            "preprocessing_version": "test",
            "contract_fingerprint": evidence_module.build_embedding_contract_fingerprint(
                config, configured_model="text-embedding-005"
            )["fingerprint"],
        }

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", fake_generate_embedding)
    first_state = evidence_module._semantic_runtime_state()
    second_state = evidence_module._semantic_runtime_state()

    evidence_module._embed_text_cached(
        "Candidate text", config=config, model_name="text-embedding-005",
        runtime_state=first_state, cache_namespace="candidate",
    )
    evidence_module._embed_text_cached(
        "Candidate text", config=config, model_name="text-embedding-005",
        runtime_state=second_state, cache_namespace="candidate",
    )

    assert calls == 1
    assert first_state["candidate_embedding_fresh_count"] == 1
    assert second_state["candidate_embedding_reused_count"] == 1
    evidence_module._CANDIDATE_EMBEDDING_CACHE.clear()


def test_concurrent_duplicate_embedding_requests_share_in_flight_provider_call(monkeypatch) -> None:
    import threading
    import time

    evidence_module._CANDIDATE_EMBEDDING_CACHE.clear()
    calls = 0
    config = {"embedding_backend": "sentence_transformers", "embedding_dimension": 2}

    def generate(_text: str, runtime_config: dict[str, object], model_name: str | None = None) -> dict[str, object]:
        nonlocal calls
        calls += 1
        time.sleep(0.05)
        return {
            "embedding": [1.0, 0.0],
            "backend_id": "sentence_transformers",
            "configured_model": "test-model",
            "dimension": 2,
            "contract_fingerprint": evidence_module.build_embedding_contract_fingerprint(
                runtime_config, configured_model=model_name
            )["fingerprint"],
        }

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", generate)
    results: list[list[float]] = []
    barrier = threading.Barrier(3)

    def request() -> None:
        state = evidence_module._semantic_runtime_state()
        barrier.wait()
        results.append(evidence_module._embed_text_cached(
            "same evidence", config=config, model_name="test-model",
            runtime_state=state, cache_namespace="candidate",
        ))

    threads = [threading.Thread(target=request) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=2)

    assert calls == 1
    assert results == [[1.0, 0.0], [1.0, 0.0]]
    evidence_module._CANDIDATE_EMBEDDING_CACHE.clear()


def test_shared_embedding_waiter_observes_its_request_deadline(monkeypatch) -> None:
    import threading
    import time

    started = threading.Event()
    release = threading.Event()
    config = {
        "embedding_backend": "sentence_transformers",
        "embedding_dimension": 1,
        "evidence_retrieval": {"semantic_alignment": {"request_timeout_seconds": 0.1}},
    }

    def blocked_generate(_text: str, runtime_config: dict[str, object], model_name: str | None = None) -> dict[str, object]:
        started.set()
        release.wait(1.0)
        return {
            "embedding": [1.0],
            "backend_id": "sentence_transformers",
            "contract_fingerprint": evidence_module.build_embedding_contract_fingerprint(
                runtime_config, configured_model=model_name
            )["fingerprint"],
        }

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", blocked_generate)
    owner_result: list[list[float]] = []
    owner = threading.Thread(target=lambda: owner_result.append(evidence_module._embed_text_cached(
        "shared job input", config=config, model_name="test-model",
        runtime_state=evidence_module._semantic_runtime_state(), cache_namespace="job",
    )))
    owner.start()
    assert started.wait(1.0)
    waiter_state = evidence_module._semantic_runtime_state()
    before = time.monotonic()
    waiter_result = evidence_module._embed_text_cached(
        "shared job input", config=config, model_name="test-model",
        runtime_state=waiter_state, cache_namespace="job",
    )
    elapsed = time.monotonic() - before
    release.set()
    owner.join(timeout=1.0)

    assert not owner.is_alive()
    assert owner_result == [[1.0]]
    assert waiter_result == []
    assert waiter_state["semantic_waiter_timeout_count"] == 1
    assert elapsed < 0.5


def test_retrieve_evidence_bundle_uses_semantic_alignment_for_required_skill_support(monkeypatch) -> None:
    """@proves pipeline_performance.cv-analysis-now-uses-bounded-semantic-lift-for-required-skill-and-role-channels-instead-of-reserving-semantic-work-only-for-domain-and-responsibility-alignment"""
    profile = {
        "projects": [
            {
                "name": "Warehouse Schema Redesign",
                "skills": ["Schema Design"],
                "highlights": ["Restructured core warehouse entities for cleaner reporting."],
            }
        ],
        "experiences": [],
        "achievements": [],
        "skills": [],
    }
    job = {
        "job_url": "https://example.com/job-required-skill",
        "title": "",
        "job_family": "",
        "domain": "",
        "required_skills_canonical": ["data modeling"],
        "responsibilities": [],
    }
    config = {
        "embedding_backend": "sentence_transformers",
        "embedding_dimension": 3,
        "cv_analysis": {
            "semantic_alignment": {
                "enabled": True,
                "model": "text-embedding-005",
                "required_skill_lexical_weight": 0.70,
                "required_skill_semantic_weight": 0.30,
                "role_lexical_weight": 0.60,
                "role_semantic_weight": 0.40,
                "responsibility_lexical_weight": 0.25,
                "responsibility_semantic_weight": 0.75,
                "domain_lexical_weight": 0.40,
                "domain_semantic_weight": 0.60,
                "channel_pool_size": 4,
            }
        }
    }

    def fake_generate_embedding(text: str, runtime_config: dict[str, object], model_name: str | None = None) -> dict[str, object]:
        del model_name
        normalized = " ".join(str(text).lower().split())
        if normalized == "data modeling":
            vector = [1.0, 0.0, 0.0]
        elif "schema design" in normalized and "warehouse schema redesign" in normalized:
            vector = [1.0, 0.0, 0.0]
        else:
            vector = [0.0, 0.0, 1.0]
        return {
            "embedding": vector,
            "backend_id": "sentence_transformers",
            "configured_model": "text-embedding-005",
            "dimension": 3,
            "model_revision": None,
            "preprocessing_version": "test",
            "contract_fingerprint": evidence_module.build_embedding_contract_fingerprint(runtime_config)["fingerprint"],
        }

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", fake_generate_embedding)

    bundle = retrieve_evidence_bundle(profile, job, top_k=1, config=config)

    selected = bundle["selected_evidence"][0]
    required_subscores = selected["channel_subscores"]["required_skill_support"]

    assert required_subscores["lexical"] == 0.0
    assert required_subscores["semantic"] > 0.9
    provenance = bundle["semantic_alignment"]["match_provenance"]
    assert any(
        record["evidence_id"] == selected["evidence_id"]
        and record["comparison_id"] == "required_skill_support"
        and record["requirement_ids"]
        for record in provenance
    )
    assert required_subscores["combined"] > 0.25
    assert selected["semantic_alignment"]["semantic_methods"]["required_skill_support"] == "embedding_similarity"


def test_retrieve_evidence_bundle_uses_semantic_alignment_for_role_alignment(monkeypatch) -> None:
    """@proves pipeline_performance.cv-analysis-now-uses-bounded-semantic-lift-for-required-skill-and-role-channels-instead-of-reserving-semantic-work-only-for-domain-and-responsibility-alignment"""
    profile = {
        "experiences": [
            {
                "role": "Decision Support Lead",
                "company": "Insight Co",
                "bullets": [{"text": "Guided reporting strategy for executive stakeholders.", "skills": []}],
            }
        ],
        "projects": [],
        "achievements": [],
        "skills": [],
    }
    job = {
        "job_url": "https://example.com/job-role",
        "title": "Business Intelligence Strategist",
        "job_family": "",
        "domain": "",
        "required_skills_canonical": [],
        "responsibilities": [],
    }
    config = {
        "embedding_backend": "sentence_transformers",
        "embedding_dimension": 3,
        "cv_analysis": {
            "semantic_alignment": {
                "enabled": True,
                "model": "text-embedding-005",
                "required_skill_lexical_weight": 0.70,
                "required_skill_semantic_weight": 0.30,
                "role_lexical_weight": 0.60,
                "role_semantic_weight": 0.40,
                "responsibility_lexical_weight": 0.25,
                "responsibility_semantic_weight": 0.75,
                "domain_lexical_weight": 0.40,
                "domain_semantic_weight": 0.60,
                "channel_pool_size": 4,
            }
        }
    }

    def fake_generate_embedding(text: str, runtime_config: dict[str, object], model_name: str | None = None) -> dict[str, object]:
        del model_name
        normalized = " ".join(str(text).lower().split())
        if normalized == "business intelligence strategist":
            vector = [0.0, 1.0, 0.0]
        elif "decision support lead" in normalized and "guided reporting strategy" in normalized:
            vector = [0.0, 1.0, 0.0]
        else:
            vector = [0.0, 0.0, 1.0]
        return {
            "embedding": vector,
            "backend_id": "sentence_transformers",
            "configured_model": "text-embedding-005",
            "dimension": 3,
            "model_revision": None,
            "preprocessing_version": "test",
            "contract_fingerprint": evidence_module.build_embedding_contract_fingerprint(runtime_config)["fingerprint"],
        }

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", fake_generate_embedding)
    monkeypatch.setattr(evidence_module, "infer_role_family", lambda _text: None)

    bundle = retrieve_evidence_bundle(profile, job, top_k=1, config=config)

    selected = bundle["selected_evidence"][0]
    role_subscores = selected["channel_subscores"]["role_alignment"]

    assert role_subscores["lexical"] == 0.0
    assert role_subscores["semantic"] > 0.9
    assert role_subscores["combined"] > 0.35
    assert selected["semantic_alignment"]["semantic_methods"]["role_alignment"] == "embedding_similarity"


def test_retrieve_evidence_bundle_role_alignment_honors_configured_role_family_neighbors(monkeypatch) -> None:
    profile = {
        "experiences": [
            {
                "id": "exp_neighbor",
                "role": "Platform Engineer",
                "company": "Data Co",
                "role_family": "platform_engineering",
                "bullets": [{"text": "Built platform tooling.", "skills": []}],
            }
        ],
        "projects": [],
        "achievements": [],
        "skills": [],
    }
    job = {
        "job_url": "https://example.com/job-role-neighbor",
        "title": "Data Engineer",
        "job_family": "data_engineering",
        "domain": "",
        "required_skills_canonical": [],
        "responsibilities": [],
    }
    config = {
        "cv_analysis": {"semantic_alignment": {"enabled": False}},
        "role_taxonomy": {
            "role_family_neighbors": {
                "data_engineering": ["platform_engineering"],
            }
        },
    }

    monkeypatch.setattr(evidence_module, "infer_role_family", lambda _text: None)

    bundle = retrieve_evidence_bundle(profile, job, top_k=1, config=config)

    selected = bundle["selected_evidence"][0]
    role_subscores = selected["channel_subscores"]["role_alignment"]

    assert role_subscores["semantic"] is None
    assert role_subscores["lexical"] == evidence_module.ROLE_ALIGNMENT_NEIGHBOR_SCORE
    assert role_subscores["combined"] == evidence_module.ROLE_ALIGNMENT_NEIGHBOR_SCORE


def test_runtime_overlay_role_family_neighbors_drive_ranking_and_evidence(monkeypatch) -> None:
    base_config = {
        "cv_analysis": {"semantic_alignment": {"enabled": False}},
        "role_taxonomy": {
            "canonical_role_by_alias": {
                "data engineer": "data engineer",
                "platform engineer": "platform engineer",
            },
            "role_family_by_role": {
                "data engineer": "data_engineering",
                "platform engineer": "platform_engineering",
            },
            "role_family_neighbors": {},
        },
        "role_family_neighbors": {},
        "skill_synonyms_runtime": {},
    }
    config = apply_runtime_synonym_overlay(
        base_config,
        {"role_family_neighbors": {"data_engineering": ("platform_engineering",)}},
        source="upload",
        filename="role-neighbors.yaml",
        uploaded_at="2026-06-25T15:15:00Z",
    )
    profile = {
        "experiences": [
            {
                "id": "exp_neighbor",
                "role": "Platform Engineer",
                "company": "Data Co",
                "role_family": "platform_engineering",
                "bullets": [{"text": "Built platform tooling.", "skills": []}],
            }
        ],
        "projects": [],
        "achievements": [],
        "skills": [],
    }
    job = {
        "job_url": "https://example.com/job-overlay-neighbor",
        "title": "Data Engineer",
        "job_family": "data_engineering",
        "domain": "",
        "required_skills_canonical": [],
        "responsibilities": [],
    }

    monkeypatch.setattr(evidence_module, "infer_role_family", lambda _text: None)

    assert compute_title_relevance("Platform Engineer", "Data Engineer", config=config) == 0.75

    bundle = retrieve_evidence_bundle(profile, job, top_k=1, config=config)
    selected = bundle["selected_evidence"][0]
    role_subscores = selected["channel_subscores"]["role_alignment"]

    assert role_subscores["semantic"] is None
    assert role_subscores["lexical"] == evidence_module.ROLE_ALIGNMENT_NEIGHBOR_SCORE
    assert role_subscores["combined"] == evidence_module.ROLE_ALIGNMENT_NEIGHBOR_SCORE
def test_retrieve_evidence_bundle_uses_global_relevance_without_section_reservations() -> None:
    profile = {
        "preferences": {
            "target_role": "Data Engineer",
            "role_families": ["data_engineering"],
            "domains": ["banking"],
        },
        "experiences": [
            {
                "id": "exp_1",
                "role": "Data Engineer",
                "company": "Bank One",
                "role_family": "data_engineering",
                "domain_tags": ["banking"],
                "responsibility_themes": ["etl", "stakeholder_reporting"],
                "bullets": [
                    {"text": "Built SQL ETL pipelines for banking reporting.", "skills": ["SQL", "ETL"]},
                ],
            },
            {
                "id": "exp_2",
                "role": "Data Engineer",
                "company": "Bank Two",
                "role_family": "data_engineering",
                "domain_tags": ["banking"],
                "responsibility_themes": ["etl"],
                "bullets": [
                    {"text": "Maintained SQL ETL pipelines.", "skills": ["SQL", "ETL"]},
                ],
            },
        ],
        "projects": [
            {
                "id": "proj_1",
                "name": "Stakeholder Reporting Platform",
                "skills": ["Python"],
                "domain_tags": ["banking"],
                "responsibility_themes": ["stakeholder_reporting"],
                "business_value": "Supported executive reporting for retail banking leaders.",
                "highlights": ["Delivered reporting used by banking stakeholders."],
            }
        ],
        "achievements": [],
        "skills": [{"name": "SQL"}, {"name": "Python"}],
    }
    job = {
        "job_url": "https://example.com/job-4",
        "title": "Senior Data Engineer",
        "job_family": "data_engineering",
        "domain": "banking",
        "required_skills_canonical": ["sql"],
        "responsibilities": [
            "Build ETL pipelines",
            "Support stakeholder reporting for banking teams",
        ],
    }

    bundle = retrieve_evidence_bundle(profile, job, top_k=2)
    selected = bundle["selected_evidence"]

    assert selected[0]["parent_id"] == "exp_1"
    assert len(selected) == 1
    assert all(item["schema_version"] == "candidate-evidence.v1" for item in selected)
    assert bundle["selected_evidence_count"] == 1
    assert len(bundle["unselected_top_candidates"]) >= 1
    assert bundle["unselected_top_candidates"][0]["source_ref"].startswith("experiences/exp_2/")


def test_retrieve_evidence_bundle_contract_is_deterministic_across_repeated_runs() -> None:
    profile = {
        "preferences": {
            "target_role": "Data Engineer",
            "role_families": ["data_engineering"],
            "domains": ["finance", "analytics"],
        },
        "experiences": [
            {
                "id": "exp_a",
                "role": "Senior Data Engineer",
                "company": "Bank Alpha",
                "role_family": "data_engineering",
                "domain_tags": ["finance"],
                "responsibility_themes": ["etl", "reporting"],
                "bullets": [
                    {"text": "Built SQL ETL pipelines for finance reporting.", "skills": ["SQL", "ETL"]},
                    {"text": "Maintained stakeholder KPI dashboards.", "skills": ["Reporting"]},
                ],
            },
            {
                "id": "exp_b",
                "role": "Analytics Engineer",
                "company": "Bank Beta",
                "role_family": "data_engineering",
                "domain_tags": ["analytics"],
                "responsibility_themes": ["modeling"],
                "bullets": [
                    {"text": "Modeled warehouse marts for BI teams.", "skills": ["dbt", "SQL"]},
                ],
            },
        ],
        "projects": [
            {
                "id": "proj_a",
                "name": "Finance Insights Platform",
                "skills": ["Python", "SQL"],
                "domain_tags": ["finance"],
                "responsibility_themes": ["reporting"],
                "business_value": "Accelerated finance insight delivery.",
                "highlights": [
                    "Unified KPI model for finance stakeholders.",
                    "Reduced reporting latency.",
                ],
            }
        ],
        "achievements": [{"id": "ach_a", "text": "Improved ETL reliability"}],
        "skills": [{"name": "SQL"}, {"name": "Python"}],
    }
    job = {
        "job_url": "https://example.com/job-deterministic",
        "title": "Senior Data Engineer",
        "job_family": "data_engineering",
        "domain": "finance",
        "required_skills_canonical": ["sql", "python"],
        "responsibilities": [
            "Build ETL pipelines",
            "Enable finance stakeholder reporting",
        ],
    }

    first = retrieve_evidence_bundle(profile, job, top_k=2)
    second = retrieve_evidence_bundle(profile, job, top_k=2)

    assert _stable_contract_view(first) == _stable_contract_view(second)
    assert first["selected_evidence_ids"] == [
        item["evidence_id"] for item in first["selected_evidence"]
    ]
    assert all(evidence_id.startswith("ev_") for evidence_id in first["selected_evidence_ids"])

    selected = first["selected_evidence"]
    assert len(selected) == 2
    for item in selected:
        assert item["selection_reasons"]
        assert item["matched_channels"]
        semantic_alignment = item["semantic_alignment"]
        assert semantic_alignment["enabled"] is False
        assert semantic_alignment["semantic_methods"]["required_skill_support"] == "disabled"
        assert semantic_alignment["semantic_methods"]["role_alignment"] == "disabled"
        assert semantic_alignment["semantic_methods"]["responsibility_alignment"] == "disabled"
        assert semantic_alignment["semantic_methods"]["domain_alignment"] == "disabled"
        assert semantic_alignment["reuse_state"]["candidate_evidence"] == "not_requested"
        assert semantic_alignment["reuse_state"]["job_context"] == "not_requested"
        for components in dict(item.get("channel_subscores") or {}).values():
            assert components["semantic"] is None
            assert components["combined"] == components["lexical"]

    assert first["hybrid_alignment"]["required_skill_support"] == {
        "lexical_weight": 1.0,
        "semantic_weight": 0.0,
    }
    assert first["hybrid_alignment"]["role_alignment"] == {
        "lexical_weight": 1.0,
        "semantic_weight": 0.0,
    }
    assert first["hybrid_alignment"]["responsibility"] == {
        "lexical_weight": 1.0,
        "semantic_weight": 0.0,
    }
    assert first["hybrid_alignment"]["domain"] == {
        "lexical_weight": 1.0,
        "semantic_weight": 0.0,
    }


def test_retrieve_evidence_bundle_preserves_selection_and_debug_schema_contract() -> None:
    profile = {
        "preferences": {
            "target_role": "Data Engineer",
            "role_families": ["data_engineering"],
            "domains": ["banking"],
        },
        "experiences": [
            {
                "id": "exp_1",
                "role": "Data Engineer",
                "company": "Bank One",
                "role_family": "data_engineering",
                "domain_tags": ["banking"],
                "responsibility_themes": ["etl", "reporting"],
                "bullets": [{"text": "Built SQL ETL pipelines.", "skills": ["SQL", "ETL"]}],
            }
        ],
        "projects": [
            {
                "id": "proj_1",
                "name": "Risk Dashboard Platform",
                "skills": ["Python", "SQL"],
                "domain_tags": ["banking"],
                "responsibility_themes": ["reporting"],
                "business_value": "Improved risk visibility.",
                "highlights": ["Shipped banking KPI dashboards."],
            },
            {
                "id": "proj_2",
                "name": "Compliance Reporting Automation",
                "skills": ["SQL"],
                "domain_tags": ["banking"],
                "responsibility_themes": ["reporting"],
                "business_value": "Reduced compliance report effort.",
                "highlights": ["Automated reporting pipeline."],
            },
        ],
        "achievements": [],
        "skills": [{"name": "SQL"}, {"name": "Python"}],
    }
    job = {
        "job_url": "https://example.com/job-schema-contract",
        "title": "Senior Data Engineer",
        "job_family": "data_engineering",
        "domain": "banking",
        "required_skills_canonical": ["sql", "python"],
        "responsibilities": [
            "Build ETL pipelines",
            "Support banking reporting",
        ],
    }

    bundle = retrieve_evidence_bundle(profile, job, top_k=2)

    assert bundle["selected_evidence_count"] == 2
    assert bundle["selected_evidence_ids"] == [item["evidence_id"] for item in bundle["selected_evidence"]]
    assert isinstance(bundle["unselected_top_candidates"], list)
    assert bundle["unselected_top_candidates"]

    for selected in bundle["selected_evidence"]:
        assert isinstance(selected["selection_score"], float)
        assert selected["selection_score"] >= 0.0
        assert isinstance(selected["selection_reasons"], list)
        assert selected["selection_reasons"]
        channel_subscores = selected["channel_subscores"]
        assert isinstance(channel_subscores, dict)
        for components in channel_subscores.values():
            assert set(components) == {"lexical", "semantic", "combined"}
            assert isinstance(components["combined"], float)

    sample = bundle["unselected_top_candidates"][0]
    assert set(sample).issuperset(
        {
            "evidence_id",
            "evidence_type",
            "source_ref",
            "name",
            "matched_channels",
            "selection_score",
        }
    )
    if "selection_reasons" in sample:
        assert isinstance(sample["selection_reasons"], list)
    assert isinstance(sample["selection_score"], float)

    traces = bundle["stage_traces"]
    assert traces["schema_version"] == "fitcv.evidence_stage_trace.v1"
    assert set(traces) == {"schema_version", "counts"}
    assert traces["counts"]["selection"] >= traces["counts"]["assignment"]

    diagnostic_bundle = evidence_module.retrieve_evidence_bundle(
        profile,
        job,
        top_k=2,
        config={"cv_analysis": {"diagnostics": {"full_stage_traces": True}}},
    )
    diagnostic_traces = diagnostic_bundle["stage_traces"]
    assert set(diagnostic_traces) == {
        "schema_version",
        "canonical_pool",
        "candidate_retrieval",
        "verification",
        "qualification",
        "selection",
        "assignment",
        "counts",
    }
    assert diagnostic_traces["counts"]["selection"] == len(diagnostic_traces["selection"])
    telemetry = diagnostic_bundle["runtime_telemetry"]
    assert telemetry["schema_version"] == "fitcv.evidence_runtime_telemetry.v1"
    assert telemetry["retrieval_latency_ms"] >= 0
    assert telemetry["counts"]["canonical"] >= telemetry["counts"]["candidate"]
    assert telemetry["counts"]["selected"] == bundle["selected_evidence_count"]
    assert "embedding_counts" in telemetry


def test_stage_trace_production_path_does_not_sort_diagnostic_pairs() -> None:
    with patch.object(evidence_module, "sorted", side_effect=AssertionError, create=True):
        bundle = evidence_module._build_retrieve_evidence_bundle_payload(
            channel_pools={},
            semantic_settings=evidence_module._semantic_alignment_settings(None),
            semantic_alignment={},
            selection_policy=evidence_module._cv_analysis_policy_settings(None),
            selected_evidence=[],
            canonical_items=[
                {"evidence_id": "ev-1", "supported_requirement_ids": ["req-1"]}
            ],
            merged_pool=[
                {"evidence_id": "ev-1", "supported_requirement_ids": ["req-1"]}
            ],
            unselected_top_candidates=[],
            source_profile_schema_version="candidate-profile.v1",
            projection_fingerprint="projection-1",
            responsibility_support={"requirement_ids": ["req-1"]},
            include_diagnostics=False,
        )

    assert bundle["stage_traces"]["counts"]["canonical_pool"] == 1
    assert set(bundle["stage_traces"]) == {"schema_version", "counts"}


def test_selection_policy_model_matches_public_policy_dict_defaults() -> None:
    model = evidence_module._selection_policy_model(None)
    policy = evidence_module._cv_analysis_policy_settings(None)

    assert model.as_dict() == policy
    assert policy["quotas"]["experience_entry_top_k"] == 2
    assert policy["trimming"]["bullets_per_experience"] == 2


def test_semantic_alignment_model_matches_public_settings_dict_partial_config() -> None:
    config = {
        "cv_analysis": {
            "semantic_alignment": {
                "enabled": True,
                "channel_pool_size": 6,
                "required_skill_semantic_weight": 0.45,
            }
        }
    }

    model = evidence_module._semantic_alignment_settings_model(config)
    settings = evidence_module._semantic_alignment_settings(config)

    assert model.as_dict() == settings
    assert settings["enabled"] is True
    assert settings["channel_pool_size"] == 6
    assert settings["required_skill_semantic_weight"] == 0.45
    assert settings["required_skill_lexical_weight"] == 0.70


def test_pre_migration_run_snapshot_retains_its_retrieval_contract_fingerprint() -> None:
    # Captured before evidence_retrieval became the canonical settings owner.
    snapshot = {
        "pipeline": {"evidence_top_k": 6},
        "cv_analysis": {
            "experience_evidence_mode": "strict",
            "semantic_alignment": {
                "enabled": False,
                "model": "text-embedding-005",
                "required_skill_lexical_weight": 0.7,
                "required_skill_semantic_weight": 0.3,
                "channel_pool_size": 4,
            },
            "selection_policy": {
                "requirement_gain_weight": 0.0,
                "quotas": {"experience_entry_top_k": 1},
            },
        },
    }

    contract = evidence_module.build_cv_analysis_contract_fingerprint(snapshot)

    assert contract["fingerprint"] == "1338c1e849d5b006a78ad33052bbc07726d688af5584225706ef61ff656e7fd3"
    assert contract["payload"]["experience_evidence_mode"] == "strict"
    assert contract["payload"]["semantic_alignment"]["enabled"] is False
    assert contract["payload"]["selection_policy"]["requirement_gain_weight"] == 0.0


def test_canonical_retrieval_settings_preserve_pre_migration_contract_identity() -> None:
    legacy_snapshot = {
        "pipeline": {"evidence_top_k": 6},
        "cv_analysis": {
            "experience_evidence_mode": "strict",
            "semantic_alignment": {
                "enabled": False,
                "model": "text-embedding-005",
                "required_skill_lexical_weight": 0.7,
                "required_skill_semantic_weight": 0.3,
                "channel_pool_size": 4,
            },
            "selection_policy": {
                "requirement_gain_weight": 0.0,
                "quotas": {"experience_entry_top_k": 1},
            },
        },
    }
    canonical_snapshot = {
        "pipeline": {"evidence_top_k": 6},
        "evidence_retrieval": {
            "experience_evidence_mode": "strict",
            "semantic_alignment": {
                "enabled": False,
                "model": "text-embedding-005",
                "required_skill_lexical_weight": 0.7,
                "required_skill_semantic_weight": 0.3,
                "channel_pool_size": 4,
            },
            "selection_policy": {
                "requirement_gain_weight": 0.0,
                "quotas": {"experience_entry_top_k": 1},
            },
        },
    }

    legacy_contract = evidence_module.build_cv_analysis_contract_fingerprint(legacy_snapshot)
    canonical_contract = evidence_module.build_cv_analysis_contract_fingerprint(canonical_snapshot)

    assert canonical_contract == legacy_contract


def test_legacy_and_canonical_retrieval_settings_resolve_identically() -> None:
    legacy = {
        "cv_analysis": {
            "experience_evidence_mode": "strict",
            "semantic_alignment": {"enabled": False, "channel_pool_size": 0},
            "selection_policy": {"requirement_gain_weight": 0.0, "quotas": {"project_entry_top_k": 3}},
        }
    }
    canonical = {
        "evidence_retrieval": {
            "experience_evidence_mode": "strict",
            "semantic_alignment": {"enabled": False, "channel_pool_size": 0},
            "selection_policy": {"requirement_gain_weight": 0.0, "quotas": {"project_entry_top_k": 3}},
        }
    }

    assert evidence_module.resolve_experience_evidence_mode(canonical) == "strict"
    assert evidence_module.resolve_experience_evidence_mode(canonical) == evidence_module.resolve_experience_evidence_mode(legacy)
    assert evidence_module._semantic_alignment_settings(canonical) == evidence_module._semantic_alignment_settings(legacy)
    assert evidence_module._cv_analysis_policy_settings(canonical) == evidence_module._cv_analysis_policy_settings(legacy)


def test_pre_migration_cv_analysis_snapshot_is_reused_by_real_analysis_lookup() -> None:
    from fitcv import agentic_cv_analysis

    profile = {
        "name": "Historical Candidate",
        "skills": [{"name": "Python"}],
        "experiences": [],
        "projects": [],
        "years_experience": 4,
        "_runtime_compatibility": {
            "managed_candidate_profile_provenance": True,
            "candidate_profile_id": "candidate-historical",
            "candidate_profile_revision": "4",
            "candidate_profile_checksum": "profile-historical",
        },
    }
    job = {
        "job_url": "https://example.test/historical-analysis",
        "title": "Data Analyst",
        "baseline_fit": 0.9,
        "baseline_fit_label": "strong",
        "required_skills": ["Python"],
        "preferred_skills": [],
        "responsibilities": [],
        "raw_job_fingerprint": "job-historical",
    }
    legacy_config = {
        "pipeline": {"evidence_top_k": 3},
        "ranking_policy": {"fit_label_thresholds": {"strong": 0.7, "stretch": 0.4}},
        "cv_analysis": {
            "experience_evidence_mode": "strict",
            "semantic_alignment": {"enabled": False, "channel_pool_size": 0},
            "selection_policy": {"requirement_gain_weight": 0.0},
        },
    }
    current_config = {
        "pipeline": {"evidence_top_k": 3},
        "ranking_policy": {"fit_label_thresholds": {"strong": 0.7, "stretch": 0.4}},
        "evidence_retrieval": {
            "experience_evidence_mode": "strict",
            "semantic_alignment": {"enabled": False, "channel_pool_size": 0},
            "selection_policy": {"requirement_gain_weight": 0.0},
        },
    }
    from fitcv.candidate import converge_candidate_profile_for_runtime

    profile = converge_candidate_profile_for_runtime(profile)
    historical_fp = evidence_module.build_cv_analysis_input_fingerprint(profile, job, legacy_config)
    historical_components = agentic_cv_analysis._build_analysis_input_components(
        historical_fp["payload"], legacy_config
    )
    historical_record = {
        "raw_job_fingerprint": "job-historical",
        "job_url": job["job_url"],
        "job_title": job["title"],
        "status": "ready_for_generation",
        "analysis_input_fingerprint": historical_fp["fingerprint"],
        "analysis_input_components": historical_components,
        "analysis_reuse_status": "fresh_compute",
        "reuse_decision": {"decision": "fresh_compute"},
        "ranking_fit_label": "strong",
        "fit_classification": "strong",
        "decision_chain": {},
        "job_snapshot": dict(job),
        "evidence_payload": [{"evidence_id": "historical-ev-1", "evidence_type": "experience_entry"}],
        "evidence_used": [{"evidence_type": "experience_entry"}],
        "evidence_selection_summary": {"selected_evidence_count": 1, "fallback_used": False},
        "gap_summary": {"matched": ["Python"], "missing": []},
        "requirement_coverage": [],
        "section_confidence_hints": {},
        "do_not_claim": [],
        "outcome_reason": None,
        "error": None,
        "cv_analysis_trace": {"step_id": "cv_analysis"},
    }

    with patch("fitcv.agentic_cv_analysis.retrieve_evidence_bundle") as retrieve:
        result = agentic_cv_analysis.analyze_ranked_job(
            job,
            profile,
            current_config,
            reusable_record=historical_record,
        )

    assert result["analysis_reuse_status"] == "reused_exact_match", result["reuse_decision"]
    assert result["reuse_decision"]["reason_code"] == "exact_fingerprint_match"
    assert result["evidence_payload"] == historical_record["evidence_payload"]
    retrieve.assert_not_called()

    changed_config = {
        **current_config,
        "evidence_retrieval": {
            **current_config["evidence_retrieval"],
            "selection_policy": {"requirement_gain_weight": 0.5},
        },
    }
    with patch(
        "fitcv.agentic_cv_analysis.retrieve_evidence_bundle",
        return_value={"selected_evidence": []},
    ) as retrieve, patch(
        "fitcv.agentic_cv_analysis.compute_gap",
        return_value={"matched": ["Python"], "missing": []},
    ):
        recomputed = agentic_cv_analysis.analyze_ranked_job(
            job,
            profile,
            changed_config,
            reusable_record=historical_record,
        )

    assert recomputed["analysis_reuse_status"] == "fresh_compute"
    assert recomputed["reuse_decision"]["reason_code"] == "analysis_input_fingerprint_mismatch"
    retrieve.assert_called_once()


# ── store_evidence_selection ───────────────────────────────────────────────────


def test_store_evidence_selection_writes_sqlite_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import sqlite3

    from fitcv.evidence import store_evidence_selection

    db_path = tmp_path / "fitcv_cp.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))

    selected = [
        {
            "evidence_id": "proj_1",
            "evidence_type": "project_entry",
            "name": "FitCV",
            "skills": ["Python", "BigQuery"],
            "business_value": "Reduced tailoring time",
            "selection_score": 0.91,
            "source_ref": "projects[0]",
        },
        {
            "evidence_id": "exp_1",
            "evidence_type": "experience_entry",
            "name": "Data Engineer @ Acme",
            "skills": ["SQL"],
            "business_value": "",
            "score": 0.67,
            "source_ref": "experiences[0]",
        },
    ]

    store_evidence_selection("https://example.com/job-1", selected, config={})

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT job_url, evidence_id, evidence_type, name, skills_json,
                   business_value, score, source_ref
            FROM evidence_selections
            ORDER BY evidence_id
            """
        ).fetchall()

    assert len(rows) == 2
    assert rows[0][0] == "https://example.com/job-1"
    assert rows[0][1] == "exp_1"
    assert json.loads(str(rows[0][4])) == ["SQL"]
    assert float(rows[0][6]) == 0.67
    assert rows[1][1] == "proj_1"
    assert json.loads(str(rows[1][4])) == ["Python", "BigQuery"]
    assert float(rows[1][6]) == 0.91



def test_store_evidence_selection_sqlite_upsert_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    from fitcv.evidence import store_evidence_selection

    db_path = tmp_path / "fitcv_cp.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db_path))

    first = [
        {
            "evidence_id": "proj_1",
            "evidence_type": "project_entry",
            "name": "FitCV",
            "skills": ["Python"],
            "business_value": "v1",
            "selection_score": 0.40,
            "source_ref": "projects[0]",
        }
    ]
    second = [
        {
            "evidence_id": "proj_1",
            "evidence_type": "project_entry",
            "name": "FitCV Updated",
            "skills": ["Python", "BigQuery"],
            "business_value": "v2",
            "selection_score": 0.88,
            "source_ref": "projects[1]",
        }
    ]

    job_url = "https://example.com/job-upsert"
    store_evidence_selection(job_url, first, config={})
    store_evidence_selection(job_url, second, config={})

    with sqlite3.connect(db_path) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM evidence_selections WHERE job_url = ? AND evidence_id = ?",
            (job_url, "proj_1"),
        ).fetchone()
        row = conn.execute(
            """
            SELECT name, skills_json, business_value, score, source_ref
            FROM evidence_selections
            WHERE job_url = ? AND evidence_id = ?
            """,
            (job_url, "proj_1"),
        ).fetchone()

    assert count is not None and int(count[0]) == 1
    assert row is not None
    assert row[0] == "FitCV Updated"
    assert '"BigQuery"' in str(row[1])
    assert row[2] == "v2"
    assert float(row[3]) == 0.88
    assert row[4] == "projects[1]"

def test_normalize_evidence_selection_records_contract() -> None:
    records = evidence_module._normalize_evidence_selection_records(
        "https://example.com/job-3",
        [
            {
                "evidence_id": "exp_7",
                "evidence_type": "experience_entry",
                "name": "Data Engineer @ Example",
                "skills": ["SQL"],
                "business_value": "",
                "score": 0.73,
                "source_ref": "experiences[0]",
            }
        ],
        selected_at="2026-05-18T12:00:00+00:00",
    )

    assert len(records) == 1
    record = records[0]
    assert record.job_url == "https://example.com/job-3"
    assert record.evidence_id == "exp_7"
    assert record.skills == ["SQL"]
    assert record.score == 0.73

    sqlite_params = evidence_module._record_to_sqlite_params(record)
    assert sqlite_params[0] == "https://example.com/job-3"
    assert sqlite_params[1] == "exp_7"
    assert sqlite_params[6] == 0.73





def test_cv_analysis_contract_ignores_synonym_data_changes() -> None:
    baseline = evidence_module.build_cv_analysis_contract_fingerprint(
        {"skill_synonyms": {"gcp": "google cloud platform"}}
    )
    changed = evidence_module.build_cv_analysis_contract_fingerprint(
        {"skill_synonyms": {"gcp": "google cloud", "unrelated": "value"}}
    )

    assert baseline == changed


def test_cv_analysis_contract_tracks_full_embedding_representation_contract() -> None:
    base = {
        "evidence_retrieval": {
            "semantic_alignment": {
                "enabled": True,
                "embedding_backend": "google_gemini",
                "model": "gemini-embedding-001",
                "embedding_dimension": 768,
                "query_instruction": "Represent job requirements",
            }
        }
    }
    changed = {
        "evidence_retrieval": {
            "semantic_alignment": {
                **base["evidence_retrieval"]["semantic_alignment"],
                "query_instruction": "Represent candidate evidence",
            }
        }
    }

    assert evidence_module.build_cv_analysis_contract_fingerprint(base)["fingerprint"] != (
        evidence_module.build_cv_analysis_contract_fingerprint(changed)["fingerprint"]
    )


def test_cv_analysis_contract_rejects_v2_requirement_support_policy_fingerprint() -> None:
    current = evidence_module.build_cv_analysis_contract_fingerprint({})
    legacy_payload = copy.deepcopy(current["payload"])
    legacy_payload["requirement_support_policy_version"] = "requirement-support-v2"
    legacy_fingerprint = evidence_module._stable_json_fingerprint(legacy_payload)

    assert current["payload"]["requirement_support_policy_version"] == "requirement-support-v8"
    assert current["fingerprint"] != legacy_fingerprint


def test_projected_evidence_declares_one_source_support_fragment_field() -> None:
    tree = ast.parse(Path("src/fitcv/evidence.py").read_text(encoding="utf-8"))
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name == "project_candidate_evidence"
    )
    support_fragment_keys = [
        key.value
        for node in ast.walk(function)
        if isinstance(node, ast.Dict)
        for key in node.keys
        if isinstance(key, ast.Constant) and key.value == "support_fragments"
    ]

    assert support_fragment_keys == ["support_fragments"]


def test_cv_analysis_input_fingerprint_tracks_bounded_alias_equivalence() -> None:
    profile = {"skills": ["GCP"]}
    job = {
        "raw_job_fingerprint": "raw-1",
        "job_url": "https://example.com/job",
        "title": "Cloud Analyst",
        "required_skills": ["GCP"],
        "preferred_skills": [],
        "responsibilities": ["Operate cloud data pipelines"],
    }
    baseline_config = {"skill_synonyms": {"gcp": "google cloud"}}
    unrelated_config = {
        "skill_synonyms": {"gcp": "google cloud", "unused alias": "unused canonical"}
    }
    target_changed_config = {"skill_synonyms": {"gcp": "google cloud changed"}}
    alias_added_config = {
        "skill_synonyms": {"gcp": "google cloud", "gcp snapshot alias": "google cloud"}
    }

    baseline = evidence_module.build_cv_analysis_input_fingerprint(
        profile, job, baseline_config
    )
    unrelated = evidence_module.build_cv_analysis_input_fingerprint(
        profile, job, unrelated_config
    )
    target_changed = evidence_module.build_cv_analysis_input_fingerprint(
        profile, job, target_changed_config
    )
    alias_added = evidence_module.build_cv_analysis_input_fingerprint(
        profile, job, alias_added_config
    )

    assert baseline["fingerprint"] == unrelated["fingerprint"]
    assert baseline["fingerprint"] != target_changed["fingerprint"]
    assert baseline["fingerprint"] != alias_added["fingerprint"]


def test_ranking_selector_gives_different_jobs_relevant_evidence() -> None:
    pool = [
        {"evidence_id": "sql", "text": "Built SQL warehouse", "skills": ["SQL"], "scoring_context": "SQL warehouse"},
        {"evidence_id": "python", "text": "Built Python service", "skills": ["Python"], "scoring_context": "Python service"},
    ]
    sql = select_ranking_evidence(pool, {"required_skills": ["SQL"]})
    python = select_ranking_evidence(pool, {"required_skills": ["Python"]})
    assert sql[0]["evidence_id"] == "sql"
    assert python[0]["evidence_id"] == "python"
    assert sql[0]["text"] == "Built SQL warehouse"


def test_ranking_selector_is_stable_and_empty_safe() -> None:
    pool = [
        {"evidence_id": "b", "text": "same", "skills": ["SQL"], "scoring_context": "same"},
        {"evidence_id": "a", "text": "same", "skills": ["SQL"], "scoring_context": "same"},
    ]
    first = select_ranking_evidence(pool, {"required_skills": ["SQL"]})
    second = select_ranking_evidence(pool, {"required_skills": ["SQL"]})
    assert [item["evidence_id"] for item in first] == ["a", "b"]
    assert first == second
    assert select_ranking_evidence([], {"required_skills": ["SQL"]}) == []


def test_ranking_selector_prioritizes_project_technology_evidence() -> None:
    pool = [
        {
            "evidence_id": "analytics",
            "text": "Built a Power BI sales dashboard",
            "skills": ["Power BI"],
            "scoring_context": "Power BI sales dashboard",
        },
        {
            "evidence_id": "agent",
            "text": "Built a Claude Code host integration",
            "skills": [],
            "scoring_context": "Claude Code host integration and OpenAI-compatible APIs",
        },
    ]

    selected = select_ranking_evidence(
        pool,
        {"tech_stack_canonical": ["Claude Code", "OpenAI-compatible APIs"]},
    )

    assert selected[0]["evidence_id"] == "agent"


def test_ranking_selector_uses_job_context_when_skills_are_missing() -> None:
    pool = [
        {
            "evidence_id": "irrelevant",
            "text": "Led payroll migration",
            "skills": [],
            "scoring_context": "Led payroll migration",
            "role": "Finance Manager",
        },
        {
            "evidence_id": "relevant",
            "text": "Built ETL pipelines",
            "skills": [],
            "scoring_context": "Built ETL pipelines",
            "role": "Data Engineer",
        },
    ]
    job = {
        "title": "Senior Data Engineer",
        "job_family": "data_engineering",
        "domain": "banking",
        "responsibilities": ["Build ETL pipelines", "Support banking reporting"],
    }

    selected = select_ranking_evidence(pool, job, limit=1)

    assert selected[0]["evidence_id"] == "relevant"


def test_ranking_channel_matching_does_not_use_substrings_or_single_token_overlap() -> None:
    job = {"required_skills": ["R"], "tech_stack": ["Power BI", "C++"]}
    item = {
        "title": "Unrelated",
        "text": "Generated reports for power transmission using C#",
        "scoring_context": "Generated reports for power transmission using C#",
    }

    coverage = score_evidence_item_by_channel(item, job)["coverage"]

    assert coverage["required"] == []
    assert coverage["technology"] == []


def test_ranking_channel_matching_rejects_partial_or_unordered_multi_token_terms() -> None:
    job = {"required_skills": ["machine learning platform"]}
    partial = {
        "text": "Built a machine learning pipeline.",
        "scoring_context": "Built a machine learning pipeline.",
    }
    unordered = {
        "text": "Built a platform for machine learning.",
        "scoring_context": "Built a platform for machine learning.",
    }
    exact = {
        "text": "Built a machine learning platform.",
        "scoring_context": "Built a machine learning platform.",
    }

    assert score_evidence_item_by_channel(partial, job)["coverage"]["required"] == []
    assert score_evidence_item_by_channel(unordered, job)["coverage"]["required"] == []
    assert score_evidence_item_by_channel(exact, job)["coverage"]["required"] == ["machine learning platform"]


def test_ranking_channel_matching_does_not_combine_separate_sentences() -> None:
    job = {"responsibilities": ["Build agents"]}
    item = {
        "text": "Built dashboards. Agents were out of scope.",
        "scoring_context": "Built dashboards. Agents were out of scope.",
    }

    coverage = score_evidence_item_by_channel(item, job)["coverage"]

    assert coverage["responsibilities"] == []


@pytest.mark.parametrize("term", ["Node.js", "Vue.js", "Next.js"])
def test_ranking_channel_matching_preserves_dotted_technology_names(term: str) -> None:
    item = {
        "text": f"Built services with {term}.",
        "scoring_context": f"Built services with {term}.",
    }

    coverage = score_evidence_item_by_channel(item, {"required_skills": [term]})["coverage"]

    assert coverage["required"] == [term]


def test_ranking_channel_matching_keeps_positive_occurrence_after_unrelated_negation() -> None:
    item = {
        "title": "Pipelines",
        "text": "No Python experience was required for the old role. Built Python data pipelines in production.",
        "scoring_context": "No Python experience was required for the old role. Built Python data pipelines in production.",
    }

    coverage = score_evidence_item_by_channel(item, {"required_skills": ["Python"]})["coverage"]

    assert coverage["required"] == ["Python"]


def test_ranking_channel_matching_rejects_only_negated_occurrences() -> None:
    item = {
        "title": "Pipelines",
        "text": "No Python experience was required for the role.",
        "scoring_context": "No Python experience was required for the role.",
    }

    coverage = score_evidence_item_by_channel(item, {"required_skills": ["Python"]})["coverage"]

    assert coverage["required"] == []


def test_production_evidence_selection_preserves_support_state_across_newlines() -> None:
    item = {
        "evidence_id": "ev-python",
        "title": "Pipelines",
        "text": "No Java experience\nBuilt Python pipelines in production.",
        "scoring_context": "No Java experience\nBuilt Python pipelines in production.",
    }

    selected = select_ranking_evidence([item], {"required_skills": ["Python"]}, limit=1)

    assert selected[0]["support_state"] == "unverified"
    assert selected[0]["relevance_state"] == "relevant"
    assert selected[0]["channel_coverage"]["required"] == ["Python"]


@pytest.mark.parametrize("support_state", ["unverified", "partial", "contradicted"])
def test_lexical_ranking_relevance_does_not_upgrade_authoritative_support(
    support_state: str,
) -> None:
    item = {
        "evidence_id": "ev-python",
        "text": "Built Python pipelines in production.",
        "support_state": support_state,
    }

    scored = score_evidence_item_by_channel(item, {"required_skills": ["Python"]})
    selected = select_ranking_evidence([item], {"required_skills": ["Python"]}, limit=1)

    assert scored["relevance_state"] == "relevant"
    assert scored["support_state"] == support_state
    assert selected[0]["relevance_state"] == "relevant"
    assert selected[0]["support_state"] == support_state


def test_high_semantic_similarity_does_not_qualify_unsupported_evidence() -> None:
    descriptor = build_required_skill_descriptors({
        "required_skills": ["at least five years of production SQL experience"]
    })[0]
    item = _cached_evidence_item("ev-short-sql", ["SQL"], "Used SQL briefly for a toy class project")
    item["channel_subscores"] = {"required_skill_support": {"semantic": 1.0, "combined": 1.0}}

    assessment = evidence_module._assess_requirement_support(item, descriptor, None)

    assert assessment["qualified_support"] is False
    assert assessment["qualifier_status"] in {"unverified", "contradicted"}


def test_residual_evidence_preserves_document_locator_provenance() -> None:
    profile = {
        "schema_version": "candidate-profile.v2",
        "name": "Alex Morgan",
        "source_documents": [
            {
                "id": "doc_cv",
                "origin": "uploaded",
                "residual_source_blocks": [
                    {
                        "block_id": "block_7",
                        "document_id": "doc_cv",
                        "locator": {"page": 3, "paragraph": 2},
                        "text": "Built a reconciliation workflow.",
                    }
                ],
                "sha256": "a" * 64,
            }
        ],
        "experiences": [],
        "education": [],
        "projects": [],
        "achievements": [],
        "certifications": [],
        "volunteering": [],
        "languages": [],
        "skills": [],
        "role_families": [],
        "domain_tags": [],
        "responsibility_themes": [],
    }

    residual = next(item for item in project_candidate_evidence(profile) if item["kind"] == "source_residual")

    assert residual["source_refs"] == [{
        "document_id": "doc_cv",
        "locator": {"page": 3, "paragraph": 2},
        "source_block_id": "block_7",
    }]


def test_support_state_survives_selection_and_scorer_projection() -> None:
    profile = _cached_evidence_profile(_cached_evidence_item("ev-python", ["Python"], "Built Python pipelines."))
    job = {"job_url": "https://example.com/python", "required_skills": ["Python"]}

    bundle = retrieve_evidence_bundle(profile, job, top_k=1)
    selected = bundle["selected_evidence"][0]
    ranking_input = ai_score_module.build_ranking_job_input(job, {"_projected_evidence_pool": [selected]})

    assert selected["support_state"] == "supported"
    assert ranking_input["candidate_evidence"][0]["support_state"] == "supported"


def test_ranking_channel_matching_uses_the_compiled_semantic_policy() -> None:
    policy = {
        "schema_version": "semantic_policy_v2",
        "resolver_contract_version": "semantic_resolver_v2",
        "maps": {"skill": {"py": "python"}, "domain": {}, "role_family": {}},
    }
    item = {
        "evidence_id": "py",
        "text": "Implemented py data pipelines.",
        "scoring_context": "Implemented py data pipelines.",
        "skills": [],
    }
    job = {"required_skills": ["python"]}

    scored = score_evidence_item_by_channel(item, job, semantic_policy=policy)
    selected = select_ranking_evidence([item], job, semantic_policy=policy)

    assert scored["coverage"]["required"] == ["python"]
    assert selected[0]["evidence_id"] == "py"
    assert "py data pipelines" in build_evidence_excerpt(
        {**item, "text": "Unrelated sentence. Implemented py data pipelines."},
        job,
        semantic_policy=policy,
        limit=40,
    )


def test_profile_evidence_pool_projects_once_per_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    original = evidence_module.project_candidate_evidence

    def projected(profile: dict) -> list[dict]:
        nonlocal calls
        calls += 1
        return original(profile)

    monkeypatch.setattr(evidence_module, "project_candidate_evidence", projected)
    profile = _v2_profile()
    pool = build_profile_evidence_pool(profile)
    select_ranking_evidence(pool, {"required_skills": ["SQL"]})
    select_ranking_evidence(pool, {"required_skills": ["Python"]})
    assert calls == 1


def test_select_ranking_evidence_returns_more_than_two_complementary_items_by_default() -> None:
    pool = [
        {
            "evidence_id": "ev-sql",
            "source_section": "experiences",
            "parent_id": "exp-1",
            "title": "Analytics",
            "text": "Built SQL data marts for finance reporting.",
            "scoring_context": "Built SQL data marts for finance reporting.",
            "skills": ["SQL"],
        },
        {
            "evidence_id": "ev-fastapi",
            "source_section": "projects",
            "parent_id": "proj-1",
            "title": "API",
            "text": "Deployed FastAPI microservices for AI scoring.",
            "scoring_context": "Deployed FastAPI microservices for AI scoring.",
            "skills": ["FastAPI"],
        },
        {
            "evidence_id": "ev-strategy",
            "source_section": "experiences",
            "parent_id": "exp-2",
            "title": "Strategy",
            "text": "Partnered with product leaders on KPI prioritization.",
            "scoring_context": "Partnered with product leaders on KPI prioritization.",
            "skills": ["Stakeholder alignment"],
        },
        {
            "evidence_id": "ev-rag",
            "source_section": "projects",
            "parent_id": "proj-2",
            "title": "RAG",
            "text": "Evaluated retrieval-augmented generation accuracy and business value.",
            "scoring_context": "Evaluated retrieval-augmented generation accuracy and business value.",
            "skills": ["RAG"],
        },
    ]
    job = {
        "title": "Applied AI & Strategy Working Student",
        "required_skills": ["SQL", "Stakeholder alignment"],
        "tech_stack": ["FastAPI", "RAG"],
        "responsibilities": ["Partnered with product leaders on KPI prioritization"],
    }

    selected = select_ranking_evidence(pool, job)

    assert [item["evidence_id"] for item in selected] == ["ev-sql", "ev-fastapi", "ev-strategy", "ev-rag"] or len(selected) == 4
    assert {item["evidence_id"] for item in selected} == {"ev-sql", "ev-fastapi", "ev-strategy", "ev-rag"}


def test_select_ranking_evidence_uses_raw_description_context_on_enrichment_fallback() -> None:
    pool = [
        {
            "evidence_id": "ev-unrelated",
            "text": "Managed office inventory spreadsheets.",
            "scoring_context": "Managed office inventory spreadsheets.",
            "skills": [],
        },
        {
            "evidence_id": "ev-relevant",
            "text": "Built Python forecasting prototypes with PyTorch for supply chain demand.",
            "scoring_context": "Built Python forecasting prototypes with PyTorch for supply chain demand.",
            "skills": ["Python", "PyTorch"],
        },
    ]
    job = {
        "title": "Applied AI Intern",
        "enrich_reuse_status": "enrichment_fallback",
        "description_cleaned": "Looking for a student with Python and PyTorch forecasting experience for supply chain prototypes.",
    }

    selected = select_ranking_evidence(pool, job, limit=1)

    assert selected[0]["evidence_id"] == "ev-relevant"


def test_select_ranking_evidence_caches_text_tokens_and_channels_without_pairwise_rework() -> None:
    pool = [
        {
            "evidence_id": f"ev-{index:03d}",
            "source_section": "experiences" if index % 2 == 0 else "projects",
            "parent_id": f"parent-{index % 5}",
            "title": f"Work item {index}",
            "text": (
                f"Built Python and SQL services with FastAPI and Kubernetes module {index}"
                if index % 3 == 0
                else f"Operated PostgreSQL and Docker pipelines for analytics team {index}"
            ),
            "scoring_context": f"Python SQL FastAPI Kubernetes PostgreSQL Docker {index}",
            "skills": ["Python", "SQL"] if index % 2 == 0 else ["Docker", "PostgreSQL"],
        }
        for index in range(40)
    ]
    job = {
        "title": "Data Platform Engineer",
        "required_skills": ["Python", "SQL", "FastAPI", "Kubernetes"],
        "tech_stack": ["PostgreSQL", "Docker"],
        "responsibilities": ["Operated PostgreSQL and Docker pipelines"],
    }
    policy = {"maps": {"skill": {"py": "python"}, "domain": {}, "role_family": {}}}

    with (
        patch.object(
            evidence_module,
            "_evidence_search_text",
            wraps=evidence_module._evidence_search_text,
        ) as search_text_spy,
        patch.object(
            evidence_module,
            "_tokenize",
            wraps=evidence_module._tokenize,
        ) as tokenize_spy,
        patch.object(
            evidence_module,
            "_jaccard_tokens",
            wraps=evidence_module._jaccard_tokens,
        ) as jaccard_spy,
        patch.object(
            evidence_module,
            "_ranking_requirement_channels",
            wraps=evidence_module._ranking_requirement_channels,
        ) as channels_spy,
    ):
        limited = select_ranking_evidence(pool, job, limit=1, semantic_policy=policy)
        limit1_search_calls = search_text_spy.call_count
        limit1_tokenize_calls = tokenize_spy.call_count
        limit1_channel_calls = channels_spy.call_count

        search_text_spy.reset_mock()
        tokenize_spy.reset_mock()
        jaccard_spy.reset_mock()
        channels_spy.reset_mock()

        unlimited = select_ranking_evidence(pool, job, limit=None, semantic_policy=policy)

    assert len(limited) == 1
    assert len(unlimited) == len(pool)
    assert unlimited[0] == limited[0]
    assert search_text_spy.call_count == len(pool)
    assert limit1_search_calls == len(pool)
    assert tokenize_spy.call_count == limit1_tokenize_calls
    assert channels_spy.call_count == 1
    assert limit1_channel_calls == 1
    assert jaccard_spy.call_count == 0


def test_select_ranking_evidence_incremental_coverage_preserves_order_and_states() -> None:
    pool = [
        {
            "evidence_id": "ev-01-core",
            "source_section": "experiences",
            "parent_id": "exp-1",
            "title": "Core Python SQL",
            "text": "Built Python and SQL data pipelines in production.",
            "scoring_context": "Built Python and SQL data pipelines in production.",
            "skills": ["Python", "SQL"],
            "support_state": "supported",
        },
        {
            "evidence_id": "ev-02-dup-text",
            "source_section": "experiences",
            "parent_id": "exp-1",
            "title": "Core Python SQL",
            "text": "Built Python and SQL data pipelines in production.",
            "scoring_context": "Built Python and SQL data pipelines in production.",
            "skills": ["Python", "SQL"],
            "support_state": "unverified",
        },
        {
            "evidence_id": "ev-03-fastapi",
            "source_section": "projects",
            "parent_id": "proj-1",
            "title": "API Service",
            "text": "Shipped FastAPI service with Node.js gateway.",
            "scoring_context": "Shipped FastAPI service with Node.js gateway.",
            "skills": ["FastAPI", "Node.js"],
            "support_state": "partial",
        },
        {
            "evidence_id": "ev-04-negated-python",
            "source_section": "certifications",
            "parent_id": "  ",
            "title": "Ops",
            "text": "No Python used. Built Kubernetes deployment automation.",
            "scoring_context": "No Python used. Built Kubernetes deployment automation.",
            "skills": ["Kubernetes"],
            "support_state": "contradicted",
        },
        {
            "evidence_id": "ev-05-empty",
            "source_section": " ",
            "parent_id": "",
            "title": "",
            "text": "",
            "scoring_context": "",
            "skills": [],
        },
    ]
    job = {
        "title": "Platform Engineer",
        "required_skills": ["Python", "SQL", "FastAPI", "Kubernetes"],
        "tech_stack": ["Node.js"],
        "responsibilities": ["Built Kubernetes deployment automation"],
    }

    full = select_ranking_evidence(pool, job, limit=None)
    prefix = select_ranking_evidence(pool, job, limit=3)

    assert len(full) == len(pool)
    assert prefix == full[:3]
    assert [item["evidence_id"] for item in full] == [
        "ev-01-core",
        "ev-03-fastapi",
        "ev-04-negated-python",
        "ev-05-empty",
        "ev-02-dup-text",
    ]
    by_id = {item["evidence_id"]: item for item in full}
    assert by_id["ev-01-core"]["support_state"] == "supported"
    assert by_id["ev-02-dup-text"]["support_state"] == "unverified"
    assert by_id["ev-03-fastapi"]["support_state"] == "partial"
    assert by_id["ev-04-negated-python"]["support_state"] == "contradicted"
    assert by_id["ev-04-negated-python"]["channel_coverage"]["required"] == ["Kubernetes"]
    assert by_id["ev-05-empty"]["support_state"] == "unverified"
    assert by_id["ev-05-empty"]["relevance_state"] == "unmatched"


def test_select_ranking_evidence_large_pool_has_no_cap_and_is_deterministic() -> None:
    pool = [
        {
            "evidence_id": f"ev-large-{index:03d}",
            "source_section": ("experiences", "projects", "education", "certifications")[index % 4],
            "parent_id": f"parent-{index % 12}",
            "title": f"Evidence {index}",
            "text": f"Delivered py automation and SQL reporting slice {index}.",
            "scoring_context": f"Delivered py automation and SQL reporting slice {index}.",
            "skills": ["Python"] if index % 2 == 0 else ["SQL"],
            "support_state": "partial" if index % 3 == 0 else "unverified",
        }
        for index in range(120)
    ]
    job = {
        "title": "Analytics Engineer",
        "required_skills": ["Python", "SQL"],
        "responsibilities": ["Delivered Python automation"],
    }
    policy = {"maps": {"skill": {"py": "python"}, "domain": {}, "role_family": {}}}

    first = select_ranking_evidence(pool, job, limit=None, semantic_policy=policy)
    second = select_ranking_evidence(pool, job, limit=None, semantic_policy=policy)

    assert len(first) == 120
    assert first == second
    assert all(
        item["support_state"] == ("partial" if int(item["evidence_id"].rsplit("-", 1)[1]) % 3 == 0 else "unverified")
        for item in first
    )


def test_missing_job_query_does_not_report_embedding_fallback(monkeypatch):
    attempted_queries = []
    config = {
        "embedding_backend": "sentence_transformers",
        "evidence_retrieval": {"semantic_alignment": {"enabled": True, "model": "test-model"}},
    }
    profile = _cached_evidence_profile(_cached_evidence_item("ev-a", ["SQL"], "SQL reporting delivery"))

    def compare(*, job_texts, **_kwargs):
        attempted_queries.append(job_texts)
        assert job_texts
        return 0.8

    monkeypatch.setattr(evidence_module, "_semantic_similarity", compare)
    bundle = retrieve_evidence_bundle(
        profile,
        {"required_skills": [], "job_title": "Data Analyst"},
        top_k=1,
        config=config,
    )
    alignment = bundle["semantic_alignment"]
    assert attempted_queries
    assert alignment["enabled"] is True
    assert alignment["lexical_fallback_channels"] == []
    assert alignment["semantic_methods"][evidence_module.REQUIRED_SKILL_SUPPORT_CHANNEL] == (
        evidence_module.SEMANTIC_METHOD_DISABLED
    )


def test_embedding_cache_promotion_respects_run_limit_and_returns_an_isolated_vector(monkeypatch):
    cfg = {"embedding_backend": "sentence_transformers", "embedding_dimension": 1}
    contract = evidence_module.build_embedding_contract_fingerprint(cfg, configured_model="fake")["fingerprint"]
    monkeypatch.setattr(evidence_module, "_CANDIDATE_EMBEDDING_CACHE", evidence_module.OrderedDict())
    monkeypatch.setattr(evidence_module, "_SEMANTIC_RUNTIME_EMBEDDING_CACHE_MAX", 2)
    monkeypatch.setattr(evidence_module, "_SEMANTIC_RUN_VECTOR_CACHE_MAX", 2)
    calls = []

    def provider(text, _config, model_name=None):
        calls.append(text)
        return {"embedding": [1.0], "backend_id": "sentence_transformers", "contract_fingerprint": contract}

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", provider)
    original_run = evidence_module._semantic_runtime_state()
    new_run = evidence_module._semantic_runtime_state()

    def lookup(text, run):
        return evidence_module._embed_text_cached(
            text, config=cfg, model_name="fake", runtime_state=run, cache_namespace="candidate",
        )

    for text in ("one", "two", "three"):
        lookup(text, original_run)[0] = 9.0
    for text in ("one", "two", "three"):
        vector = lookup(text, new_run)
        assert vector == [1.0]
        vector[0] = 8.0
    assert lookup("three", new_run) == [1.0]
    assert len(new_run["embedding_cache"]) == 2
    assert new_run["candidate_embedding_reused_count"] == 4
    assert calls == ["one", "two", "three"]


def test_retrieval_memoizes_prepared_embedding_requests_without_leaking_query_instructions(monkeypatch):
    monkeypatch.setattr(evidence_module, "_CANDIDATE_EMBEDDING_CACHE", evidence_module.OrderedDict())
    profile = _cached_evidence_profile(*[
        _cached_evidence_item(f"ev-{idx}", ["SQL"], f"SQL reporting {idx}")
        for idx in range(3)
    ])
    contract_inputs = []
    original = evidence_module._prepare_evidence_embedding_request

    def prepare(text, config, model_name, role):
        if role == "query":
            contract_inputs.append(text)
        return original(text, config, model_name, role)

    def embed(text, config, model_name=None):
        contract = evidence_module.build_embedding_contract_fingerprint(config, configured_model=model_name)
        return {
            "embedding": [1.0],
            "backend_id": "sentence_transformers",
            "contract_fingerprint": contract["fingerprint"],
        }

    monkeypatch.setattr(evidence_module, "_prepare_evidence_embedding_request", prepare)
    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", embed)
    runtime = evidence_module._semantic_runtime_state()
    for instruction in ("first", "second"):
        cfg = {"evidence_retrieval": {"semantic_alignment": {
            "enabled": True, "embedding_backend": "sentence_transformers",
            "embedding_dimension": 1, "query_instruction": instruction, "model": "fake",
        }}}
        b = retrieve_evidence_bundle(
            profile, {"required_skills": ["SQL"]}, top_k=2, config=cfg, runtime_state=runtime,
        )
        assert b["semantic_alignment"]["enabled"]
    assert contract_inputs == ["sql", "sql"]
    assert runtime["job_embedding_fresh_count"] == 2
    assert runtime["job_embedding_reused_count"] >= 4


def test_prepared_embedding_requests_reused_across_jobs_and_bounded_by_contract(monkeypatch):
    monkeypatch.setattr(evidence_module, "_CANDIDATE_EMBEDDING_CACHE", evidence_module.OrderedDict())
    profile = _cached_evidence_profile(_cached_evidence_item("ev-1", ["SQL"], "SQL reporting"))
    prepared = []
    calls = []
    original = evidence_module._prepare_evidence_embedding_request

    def prepare(text, config, model_name, role):
        prepared.append((role, text))
        return original(text, config, model_name, role)

    def embed(text, config, model_name=None):
        calls.append(text)
        contract = evidence_module.build_embedding_contract_fingerprint(config, configured_model=model_name)
        return {"embedding": [1.0], "backend_id": "sentence_transformers",
                "contract_fingerprint": contract["fingerprint"]}

    monkeypatch.setattr(evidence_module, "_prepare_evidence_embedding_request", prepare)
    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", embed)
    state = evidence_module._semantic_runtime_state()
    cfg = {"evidence_retrieval": {"semantic_alignment": {"enabled": True,
        "embedding_backend": "sentence_transformers", "embedding_dimension": 1,
        "model": "fake", "query_instruction": "original"}}}
    job = {"required_skills": ["SQL"]}
    first = retrieve_evidence_bundle(profile, job, top_k=2, config=cfg, runtime_state=state)
    before = len(prepared), len(calls)
    second = retrieve_evidence_bundle(profile, job, top_k=2, config=cfg, runtime_state=state)
    assert (len(prepared), len(calls)) == before
    # Fresh/reused telemetry differs; the selected data and proof must not.
    assert [{k: v for k, v in item.items() if k != "semantic_alignment"} for item in first["selected_evidence"]] == [
        {k: v for k, v in item.items() if k != "semantic_alignment"} for item in second["selected_evidence"]
    ]
    assert first["semantic_alignment"]["match_provenance"] == second["semantic_alignment"]["match_provenance"]
    cfg["evidence_retrieval"]["semantic_alignment"]["query_instruction"] = "changed"
    retrieve_evidence_bundle(profile, job, top_k=2, config=cfg, runtime_state=state)
    assert len(prepared) > before[0] and len(calls) > before[1]
    assert any("changed" in text for text in calls)
    assert evidence_module._run_vector_cache_limit(3072) == 512
    assert evidence_module._run_vector_cache_limit(768) == 2048


@pytest.mark.parametrize("valid", [True, False])
def test_shared_embedding_validates_once_and_preserves_each_callers_result(monkeypatch, valid):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started = Event()
    waiting = Event()
    release = Event()
    provider_calls = []
    validations = []
    config = {"embedding_backend": "sentence_transformers", "embedding_dimension": 2}
    contract = evidence_module.build_embedding_contract_fingerprint(config, configured_model="fake")["fingerprint"]
    validate = evidence_module.validate_embedding_vector

    class ObservedFuture(evidence_module.Future):
        def result(self, *args, **kwargs):
            waiting.set()
            return super().result(*args, **kwargs)

    def fake_provider(text, _config, model_name=None):
        provider_calls.append(text)
        started.set()
        assert release.wait(5)
        return {
            "embedding": [1.0, 0.0] if valid else None,
            "backend_id": "sentence_transformers",
            "contract_fingerprint": contract,
            "failure_scope": "input",
            "failure_reason": "input_exceeds_token_limit",
            "input_diagnostics": {"removed_summary_sections": ["tools"]},
        }

    def count_validation(vector, **kwargs):
        validations.append(vector)
        return validate(vector, **kwargs)

    monkeypatch.setattr(evidence_module, "Future", ObservedFuture)
    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", fake_provider)
    monkeypatch.setattr(evidence_module, "validate_embedding_vector", count_validation)
    states = [evidence_module._semantic_runtime_state(), evidence_module._semantic_runtime_state()]

    def request(state):
        return evidence_module._embed_text_cached(
            "shared job", config=config, model_name="fake", runtime_state=state, cache_namespace="job",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(request, states[0])
        try:
            assert started.wait(5)
            second = pool.submit(request, states[1])
            assert waiting.wait(5)
        finally:
            release.set()
        first_result, second_result = first.result(timeout=5), second.result(timeout=5)

    assert len(provider_calls) == len(validations) == 1
    assert first_result == second_result == ([1.0, 0.0] if valid else [])
    if valid:
        first_result[0] = 9.0
        assert second_result == [1.0, 0.0]
        assert request(states[0]) == [1.0, 0.0]
    else:
        for state in states:
            assert state["semantic_input_rejection_count"] == 1
            assert state["semantic_input_diagnostics"] == [{"removed_summary_sections": ["tools"]}]
            assert request(state) == []
        states[0]["semantic_input_diagnostics"][0]["removed_summary_sections"].append("local")
        assert states[1]["semantic_input_diagnostics"][0] == {"removed_summary_sections": ["tools"]}
        assert len(provider_calls) == 1


def test_cv_embedding_snapshot_reuses_jobs_but_not_old_contracts_or_breaker(monkeypatch):
    cfg = {"evidence_retrieval": {"semantic_alignment": {
        "enabled": True, "embedding_backend": "sentence_transformers",
        "embedding_dimension": 1, "model": "fake", "query_instruction": "original",
    }}}
    calls = []

    def embed(text, config, model_name=None):
        calls.append(text)
        return {
            "embedding": [1.0], "backend_id": "sentence_transformers",
            "contract_fingerprint": evidence_module.build_embedding_contract_fingerprint(
                config, configured_model=model_name,
            )["fingerprint"],
        }

    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", embed)

    def get(state, config=cfg, text="SQL requirements"):
        return evidence_module._embed_text_cached(
            text, config=config, model_name="fake", runtime_state=state, cache_namespace="job",
        )

    shortlist_runtime = evidence_module._semantic_runtime_state()
    assert get(shortlist_runtime) == [1.0]
    shortlist_runtime["semantic_backend_failed"] = True
    snapshot = evidence_module.snapshot_evidence_embedding_cache(shortlist_runtime)
    shortlist_runtime["embedding_cache"].clear()
    assert len(snapshot) == 1
    with pytest.raises(TypeError):
        snapshot["forbidden"] = None

    for _ in range(2):
        cv_runtime = evidence_module._semantic_runtime_state(inherited_embedding_cache=snapshot)
        output = get(cv_runtime)
        assert output == [1.0]
        output[0] = 100.0
        assert cv_runtime["job_embedding_reused_count"] == 1
        assert not cv_runtime["semantic_backend_failed"]
    assert len(calls) == 1

    changed = {"evidence_retrieval": {"semantic_alignment": {
        **cfg["evidence_retrieval"]["semantic_alignment"], "query_instruction": "changed",
    }}}
    cv_runtime = evidence_module._semantic_runtime_state(inherited_embedding_cache=snapshot)
    assert get(cv_runtime, changed) == [1.0]
    assert get(cv_runtime, cfg, text="fresh query") == [1.0]
    assert len(calls) == 3
    assert len(snapshot) == 1


def test_immutable_embedding_reuses_cached_vector_and_preserves_list_callers(monkeypatch) -> None:
    config = {
        "embedding_backend": "sentence_transformers",
        "embedding_dimension": 2,
        "shortlist_embedding_model": "test-norm-model",
    }
    contract = evidence_module.build_embedding_contract_fingerprint(config, configured_model="test-norm-model")["fingerprint"]
    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", lambda *_args, **_kwargs: {
        "embedding": [3.0, 4.0], "backend_id": "sentence_transformers", "contract_fingerprint": contract,
    })
    state = evidence_module._semantic_runtime_state()
    kwargs = dict(config=config, model_name="test-norm-model", runtime_state=state, cache_namespace="job")
    first = evidence_module._embed_text_cached("norm-test", immutable=True, **kwargs)
    second = evidence_module._embed_text_cached("norm-test", immutable=True, **kwargs)
    assert first is second and isinstance(first, tuple)
    mutable = evidence_module._embed_text_cached("norm-test", **kwargs)
    assert isinstance(mutable, list)
    mutable[0] = 100.0
    assert first == (3.0, 4.0)
    assert state["job_embedding_fresh_count"] == 1
    assert state["job_embedding_reused_count"] == 2


def test_cosine_norm_cache_preserves_exact_scores_and_is_bounded(monkeypatch) -> None:
    from collections import OrderedDict

    monkeypatch.setattr(evidence_module, "_SEMANTIC_RUNTIME_EMBEDDING_CACHE_MAX", 2)
    vectors = [(3.0, 4.0), (1.0, 2.0), (0.0, 0.0), (-1.0, 5.0)]
    norms = OrderedDict()
    for first in vectors:
        for second in vectors:
            assert evidence_module._cosine_similarity(first, second, norms=norms) == evidence_module._cosine_similarity(list(first), list(second))
            assert len(norms) <= 2
    assert all(key == id(vector) for key, (vector, _norm) in norms.items())


def test_missing_gemini_credential_reports_precise_fallback_on_every_affected_job(monkeypatch):
    from fitcv.pipeline_stage_runner import _semantic_retrieval_provenance
    from fitcv.shortlist_progress import ShortlistProgress
    from unittest.mock import Mock

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("fitcv_cp.local_credentials.get_credential", lambda _account: "")
    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", real_gemini_token_count)
    monkeypatch.setattr("fitcv.embeddings._get_gemini_client", Mock(side_effect=AssertionError("no provider calls")))
    config = {"embedding_backend": "google_gemini", "evidence_retrieval": {
        "semantic_alignment": {"enabled": True, "model": "gemini-embedding-001", "embedding_dimension": 768},
    }}
    profile = _cached_evidence_profile(_cached_evidence_item("ev-credential", ["SQL"], "Built SQL reports"))
    run_state = evidence_module._semantic_runtime_state()
    reporter = Mock()
    progress = ShortlistProgress(reporter, 2, "google_gemini")
    for title in ("Analyst", "Engineer"):
        bundle = retrieve_evidence_bundle(profile, {"required_skills": ["SQL"], "job_title": title}, 1,
                                          config=config, runtime_state=run_state)
        provenance = _semantic_retrieval_provenance(bundle)
        assert provenance["requested_enabled"] and not provenance["enabled"]
        assert provenance["embedding_failure_reason"] == "embedding_credential_missing"
        assert provenance["refreshable_degradation"]
        assert provenance["lexical_fallback_channels"]
        progress.lexical_fallback(provenance["embedding_failure_reason"])
    assert reporter.emit.call_count == 1
    assert reporter.emit.call_args.args[3]["embedding_failure_reason"] == "embedding_credential_missing"
    assert "credentials are not configured" in reporter.emit.call_args.args[2]
    assert run_state["semantic_backend_failure_count"] == 1


def test_shortlist_proof_retains_attested_findings_outside_relevance_pool(monkeypatch):
    from fitcv.pipeline_stage_runner import _execute_requirement_aware_shortlist_stage

    profile = _cached_evidence_profile(
        _cached_evidence_item("ev-in-pool", ["Java"], "Java project"),
        _cached_evidence_item("ev-full", ["Python"], "Built Python workflow"),
        _cached_evidence_item("ev-negative", ["SQL"], "No SQL experience"),
        _cached_evidence_item("ev-partial", ["MLOps"], "Built an MLOps workflow"),
    )
    source = "Grundkenntnisse in Docker, IT-Infrastrukturen und MLOps"
    options = ["Docker", "IT-Infrastrukturen", "MLOps"]

    def clause(oid, wording, quote, **extra):
        at = source.index(quote)
        return {"clause_id": oid, "occurrence_id": oid, "clause_type": "required_skill",
                "value": wording, "required": True, "source_grounding": "verified",
                "source_spans": [{"source_field": "description", "text": quote, "start": at, "end": at+len(quote)}],
                **extra}

    job = {"job_url": "proof-first", "description_cleaned": source,
           "required_skills": ["Python", "SQL"],
           "mandatory_clauses": [
               clause("skill-4", source, source, compound_operator="AND",
                      child_occurrence_ids=["skill-4a", "skill-4b", "skill-4c"]),
               *(clause("skill-4"+suffix, "Grundkenntnisse in "+option, option, compound_child=True)
                 for suffix, option in zip("abc", options, strict=True)),
           ]}
    config = {"evidence_retrieval": {"semantic_alignment": {
        "enabled": True, "embedding_backend": "google_gemini", "model": "gemini-embedding-001",
    }}, "pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}}

    def select_only_distractor(*, items, channel, semantic_settings, **_kwargs):
        assert not semantic_settings["enabled"]
        return [{**item, "channel": channel, "channel_score": 1.0, "channel_subscore": {"combined": 1.0}}
                for item in items if item.get("evidence_id") == "ev-in-pool"]

    monkeypatch.setattr(evidence_module, "_select_channel_candidates", select_only_distractor)
    with patch.object(evidence_module, "generate_embedding_with_metadata", side_effect=AssertionError("no provider")) as provider:
        state = {}
        admitted, *_ = _execute_requirement_aware_shortlist_stage(
            run_id="proof-first", state=state, profile=profile, passed_jobs=[job], config=config,
            reporter=None, pipeline_store=object(), persist=False,
        )
        provider.assert_not_called()
    states = admitted[0]["coverage"]["states"]
    assert next(row for row in states if row["occurrence_id"] == "skill-4")["state"] == "P"
    findings = admitted[0]["stage5_evidence"]
    assert any(row["evidence_id"] == "ev-full" and row["support_status"] == "supported" for row in findings)
    assert any(row["evidence_id"] == "ev-negative" and row["contradiction"] for row in findings)
    assert any(row["evidence_id"] == "ev-partial" and row["occurrence_id"] == "skill-4c"
               and row["support_status"] == "partial" for row in findings)
    assert state["shortlist_diagnostics"]["degraded_selection"]["semantic_fallback_jobs"] == 0
    assert config["evidence_retrieval"]["semantic_alignment"]["enabled"] is True


def test_shortlist_semantic_deferral_preserves_downstream_embedding_setting():
    profile = _cached_evidence_profile(_cached_evidence_item("ev-sql", ["SQL"], "Built SQL reports"))
    config = {"evidence_retrieval": {"semantic_alignment": {
        "enabled": True, "embedding_backend": "google_gemini", "model": "gemini-embedding-001",
    }}}
    job = {"job_url": "proof-first-cv", "required_skills": ["SQL"]}
    result = {"embedding": [0.2] * 768, "backend_id": "google_gemini",
              "contract_fingerprint": evidence_module.build_embedding_contract_fingerprint(config)["fingerprint"]}
    with patch.object(evidence_module, "generate_embedding_with_metadata", return_value=result) as provider:
        proof = retrieve_evidence_bundle(profile, job, 3, config={**config, "_shortlist_assessment": True})
        assert proof["semantic_alignment"]["execution_mode"] == "shortlist_proof"
        assert proof["semantic_alignment"]["requested_enabled"] is True
        assert proof["semantic_alignment"]["enabled"] is False
        provider.assert_not_called()
        downstream = retrieve_evidence_bundle(profile, job, 3, config=config)
        assert provider.call_count > 0
        assert downstream["semantic_alignment"]["enabled"] is True
        assert downstream["selected_evidence"]


def test_shortlist_candidate_expansion_retains_reviewed_no_support_not_in_pool():
    candidates = evidence_module._shortlist_assessment_candidates([], [
        {"evidence_id": "reviewed-negative", "requirement_assessments": {
            "required-a": {"reviewed": True, "no_support": True},
            "unrelated-b": {"qualifier_status": "unverified"},
        }},
        {"evidence_id": "irrelevant", "requirement_assessments": {
            "required-a": {"canonical_match": False, "qualifier_status": "unverified"},
        }},
    ])
    assert candidates == [{"evidence_id": "reviewed-negative", "requirement_assessments": {
        "required-a": {"reviewed": True, "no_support": True},
    }}]

def test_source_backed_project_inventory_recovers_atomic_skills_without_borrowing_peer_links():
    profile = _v2_profile()
    parent = profile["projects"][0]
    refs = parent["source_refs"]
    row_id = "project_technology_inventory_example"
    text = "Business-data analysis: pandas, openpyxl"
    parent["technology_tags"] = [text]
    parent["evidence"].append({"id": row_id, "kind": "project_highlight", "title": "Technology stack",
                               "text": text, "source_refs": refs})
    python_claim = next(skill for skill in profile["skills"] if skill["name"].casefold() == "python")
    python_claim["evidence_refs"].append(row_id)
    item = next(item for item in project_candidate_evidence(profile) if item["evidence_id"] == row_id)
    assert set(item["skills"]) == {"pandas", "openpyxl"}
    for skill in ("pandas", "openpyxl"):
        assessment = evidence_module._assess_requirement_support(
            item, {"canonical_skill": skill, "requirement": skill}, {})
        assert assessment["qualified_support"]
    unrelated = evidence_module._assess_requirement_support(
        item, {"canonical_skill": "python", "requirement": "Python"}, {})
    assert unrelated["canonical_match"] is False
    assert unrelated["no_canonical_match"] is True
    assert not evidence_module._assess_requirement_support(
        item, {"canonical_skill": "pandas", "requirement": "Professional experience with pandas"}, {})["qualified_support"]

@pytest.mark.parametrize("text", [
    "Future: pandas, openpyxl", "Business-data analysis: pandas, not openpyxl",
    "Business-data analysis: pandas or openpyxl", "Business-data analysis: pandas (planned)",
    "Business-data analysis: pandas; optional openpyxl", "Business-data analysis: pandas/OpenPyXL",
])
def test_project_inventory_does_not_infer_from_modal_or_ambiguous_prose(text):
    profile = _v2_profile()
    parent = profile["projects"][0]
    parent["technology_tags"] = [text]
    parent["evidence"].append({"id": "project_technology_uncertain", "kind": "project_highlight",
        "title": "Technology stack", "text": text, "source_refs": parent["source_refs"]})
    item = next(item for item in project_candidate_evidence(profile) if item["evidence_id"] == "project_technology_uncertain")
    assert "pandas" not in item["skills"]
    assert "openpyxl" not in item["skills"]

@pytest.mark.parametrize("match_parent,block_claim", [(False, False), (True, True)])
def test_project_inventory_requires_parent_attestation_and_never_overrides_non_supported_claim(match_parent, block_claim):
    profile = _v2_profile()
    parent = profile["projects"][0]
    text = "Business-data analysis: pandas, openpyxl"
    parent["technology_tags"] = [text] if match_parent else []
    parent["evidence"].append({"id": "project_technology_scope", "kind": "project_highlight",
        "title": "Technology stack", "text": text, "source_refs": parent["source_refs"]})
    if block_claim:
        profile["skills"].append({"id": "skill_pandas", "name": "pandas", "origin": profile["skills"][0]["origin"],
            "support_status": "claimed_only", "confidence": 0.5, "evidence_refs": []})
    item = next(item for item in project_candidate_evidence(profile) if item["evidence_id"] == "project_technology_scope")
    assert "pandas" not in item["skills"]
    if match_parent:
        assert "openpyxl" in item["skills"]

@pytest.mark.parametrize("origin", ["declared", "uploaded"])
def test_project_inventory_requires_matching_uploaded_parent_source(origin):
    profile = _v2_profile()
    parent = profile["projects"][0]
    doc = {**profile["source_documents"][0], "id": "doc_inventory_other", "origin": origin}
    profile["source_documents"].append(doc)
    text = "Business-data analysis: pandas, openpyxl"
    parent["technology_tags"] = [text]
    parent["evidence"].append({"id": "project_technology_declared", "kind": "project_highlight",
        "title": "Technology stack", "text": text, "source_refs": [{"document_id": doc["id"]}]})
    if origin == "declared":
        with pytest.raises(ValueError, match="requires uploaded source_refs"):
            project_candidate_evidence(profile)
    else:
        item = next(item for item in project_candidate_evidence(profile) if item["evidence_id"] == "project_technology_declared")
        assert not item["skills"]
