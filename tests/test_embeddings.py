"""
@meta
type: test
scope: unit
domain: embeddings
covers:
  - embedding generation and normalization helpers
excludes:
  - live embedding APIs
tags:
  - fast
  - ci-safe
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fitcv.embeddings import (
    DETERMINISTIC_EMBEDDING_MODEL,
    EMBEDDING_FAILURE_POLICY_RAISE,
    FRESH_EMBEDDING_STATUS,
    GEMINI_EMBEDDING_BACKEND,
    GEMINI_EMBEDDING_DIMENSION,
    GEMINI_EMBEDDING_MODEL,
    REUSED_CACHED_EMBEDDING_STATUS,
    SENTENCE_TRANSFORMERS_BACKEND,
    SQLITE_EMBED_DIM,
    build_embedding_backend_metadata,
    build_embedding_contract_fingerprint,
    build_embedding_request_identity,
    build_candidate_chunks,
    build_job_summary_chunk,
    build_job_summary_signature_payload,
    build_job_summary_signature_record,
    build_job_summary_text,
    _count_gemini_input_tokens,
    _get_gemini_client,
    generate_embedding,
    generate_embedding_with_metadata,
    get_embedding_failure_policy,
    get_embedding_backend,
    get_shortlist_embedding_model,
    prepare_embedding_input,
    validate_embedding_vector,
)


@pytest.fixture(autouse=True)
def _stub_model_token_counting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", lambda text, _model, **_kwargs: len(text.split()))
    monkeypatch.setattr("fitcv.embeddings._local_model_token_info", lambda text, _model, _revision: (len(text.split()), 128))


# ── unit tests (no cloud calls) ───────────────────────────────────────────────

class TestBuildJobSummaryText:
    def test_uses_labelled_sections(self) -> None:
        """Summary text must use labelled field prefixes, not free concatenation."""
        jd = {
            "title": "Data Engineer",
            "seniority": "mid",
            "job_family": "data_engineering",
            "required_skills": ["SQL", "Python"],
            "responsibilities": ["Build pipelines"],
        }
        text = build_job_summary_text(jd)
        assert "Title:" in text
        assert "Data Engineer" in text
        assert "Required skills:" in text
        assert "SQL" in text
        assert "Seniority:" in text

    def test_includes_job_family(self) -> None:
        jd = {"title": "DE", "job_family": "data_engineering", "required_skills": [], "responsibilities": []}
        text = build_job_summary_text(jd)
        assert "Job family:" in text
        assert "data_engineering" in text

    def test_handles_empty_optional_fields(self) -> None:
        """Should not crash when optional fields are absent."""
        jd = {"title": "Data Engineer"}
        text = build_job_summary_text(jd)
        assert "Title:" in text
        assert "Data Engineer" in text

    def test_joins_skills_comma_separated(self) -> None:
        jd = {"title": "DE", "required_skills": ["SQL", "Python", "BigQuery"]}
        text = build_job_summary_text(jd)
        assert "Required skills:" in text
        assert "BigQuery" in text
        assert "Python" in text
        assert "SQL" in text

    def test_includes_location_type_when_present(self) -> None:
        jd = {"title": "DE", "location_type": "remote"}
        text = build_job_summary_text(jd)
        assert "Location type: remote" in text

    def test_includes_bounded_responsibilities_and_technology(self) -> None:
        jd = {
            "title": "DE",
            "responsibilities": ["Build pipelines", "Write tests"],
            "tech_stack": ["OpenAI", "Python"],
        }
        text = build_job_summary_text(jd)
        assert "Responsibilities: Build pipelines, Write tests" in text
        assert "Technology: OpenAI, Python" in text

    def test_long_summary_prioritizes_core_qualifications_and_keeps_material_qualifiers(self, monkeypatch) -> None:
        mandatory = "At least five years of commercial experience, including regulated finance, without exceptions"
        jd = {
            "title": "Senior Data Engineer",
            "required_skills": ["SQL", "Python"],
            "seniority": "senior",
            "years_experience_min": 5,
            "qualifications": [mandatory],
            "preferred_skills": ["NiceToHaveTool"],
            "tech_stack": ["OptionalStack"],
        }

        text = build_job_summary_text(jd)

        assert text.index("Title:") < text.index("Required skills:") < text.index("Seniority:")
        assert text.index("Mandatory qualifications:") < text.index("Preferred skills:")
        assert mandatory in text
        assert jd["qualifications"] == [mandatory]

        monkeypatch.setattr("fitcv.embeddings._local_model_token_info", lambda *_args: (129, 128))
        prepared = prepare_embedding_input(
            text,
            {
                "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
                "embedding_model": "test-model",
                "_embedding_input_kind": "job_summary",
                "_job_summary_payload": build_job_summary_signature_payload(jd),
            },
        )
        assert prepared["text"] is None
        assert prepared["failure_reason"] == "input_exceeds_token_limit"

    def test_minimum_and_maximum_years_are_labelled_separately(self) -> None:
        text = build_job_summary_text({"years_experience_min": 3, "years_experience_max": 3})
        assert "Minimum years of experience: 3" in text
        assert "Maximum years of experience: 3" in text


def test_job_summary_required_only_rendering_preserves_label_text_in_mandatory_values(monkeypatch) -> None:
    seen: list[str] = []

    def count_tokens(text: str, _model: str, **_kwargs) -> int:
        seen.append(text)
        return 3000 if "Technology: Optional stack" in text or "Preferred skills:" in text else 100

    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", count_tokens)
    structured_jd = {
        "title": "Data Engineer",
        "required_skills": ["SQL"],
        "years_experience_min": 3,
        "years_experience_max": 5,
        "qualifications": ["Degree required; Technology: SAP production experience"],
        "responsibilities": ["Build reliable pipelines"],
        "preferred_skills": ["Optional tool"],
        "tech_stack": ["Optional stack"],
    }
    text = build_job_summary_text(structured_jd)
    prepared = prepare_embedding_input(
        text,
        {
            "embedding_backend": GEMINI_EMBEDDING_BACKEND,
            "_embedding_input_kind": "job_summary",
            "_job_summary_payload": build_job_summary_signature_payload(structured_jd),
        },
    )
    assert prepared["text"] is not None
    assert prepared["truncated"] is True
    assert prepared["removed_summary_sections"] == ["Responsibilities", "Preferred skills", "Technology"]
    assert "Mandatory qualifications: Degree required; Technology: SAP production experience" in prepared["text"]
    assert "Responsibilities:" not in prepared["text"]
    assert "Preferred skills:" not in prepared["text"]
    assert "Technology: Optional stack" not in prepared["text"]
    assert len(seen) == 2
    assert "Technology: SAP production experience" in seen[1]


def test_over_limit_required_only_job_summary_preserves_lexical_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def count_tokens(text: str, _model: str, **_kwargs: object) -> int:
        seen.append(text)
        return 3000

    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", count_tokens)
    structured_jd = {
        "title": "Data Engineer",
        "required_skills": ["SQL"],
        "qualifications": ["Technology: SAP production experience"],
        "preferred_skills": ["Optional tool"],
        "tech_stack": ["Optional stack"],
    }
    text = build_job_summary_text(structured_jd)
    prepared = prepare_embedding_input(
        text,
        {
            "embedding_backend": GEMINI_EMBEDDING_BACKEND,
            "_embedding_input_kind": "job_summary",
            "_job_summary_payload": build_job_summary_signature_payload(structured_jd),
        },
    )

    assert prepared["text"] is None
    assert prepared["failure_reason"] == "input_exceeds_token_limit"
    assert prepared["diagnostic"] == "lexical_fallback_input_preserved"
    assert prepared["removed_summary_sections"] == ["Preferred skills", "Technology"]
    assert len(seen) == 2
    assert "Mandatory qualifications: Technology: SAP production experience" in seen[1]


def test_ordinary_evidence_with_summary_labels_is_not_trimmed(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "Title: Mandatory qualifications: Technology: SAP production experience required"
    token_calls: list[str] = []

    def count_tokens(value: str, _model: str, **_kwargs: object) -> int:
        token_calls.append(value)
        return 3000 if "Technology:" in value else 100

    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", count_tokens)
    monkeypatch.setattr(
        "fitcv.embeddings._trim_optional_job_summary_sections",
        lambda *_args: pytest.fail("ordinary evidence must not use job-summary trimming"),
    )

    prepared = prepare_embedding_input(text, {"embedding_backend": GEMINI_EMBEDDING_BACKEND})

    assert prepared["text"] is None
    assert prepared["failure_reason"] == "input_exceeds_token_limit"
    assert prepared["removed_summary_sections"] == []
    assert token_calls == [text]


class TestBuildJobSummarySignaturePayload:
    def test_prefers_bounded_canonical_responsibilities_and_technology(self) -> None:
        jd = {
            "responsibilities": ["raw responsibility"],
            "responsibilities_canonical": ["Canonical responsibility"],
            "tech_stack": ["Raw tool"],
            "tech_stack_canonical": ["Canonical tool"],
        }

        payload = build_job_summary_signature_payload(jd)

        assert payload["responsibilities"] == ["Canonical responsibility"]
        assert payload["tech_stack"] == ["Canonical tool"]

    def test_prefers_canonical_skill_lists_and_sorts_them(self) -> None:
        """@proves pipeline_performance.shortlist-now-builds-a-stable-structured-embedding-input-signature-before-generating-job-summary-vectors"""
        jd = {
            "title": "Senior Data Analyst",
            "location_type": "remote",
            "seniority": "senior",
            "job_family": "analytics",
            "required_skills": ["PowerBI", "SQL"],
            "required_skills_canonical": ["sql", "power bi", "sql"],
            "preferred_skills": ["dbt", "Airflow"],
            "preferred_skills_canonical": ["apache airflow", "dbt"],
        }

        payload = build_job_summary_signature_payload(jd)

        assert payload == {
            "title": "Senior Data Analyst",
            "location_type": "remote",
            "seniority": "senior",
            "job_family": "analytics",
            "required_skills": ["power bi", "sql"],
            "preferred_skills": ["apache airflow", "dbt"],
        }

    def test_falls_back_to_raw_skills_when_canonical_lists_missing(self) -> None:
        jd = {
            "title": "Data Engineer",
            "required_skills": ["Python", "SQL", "python"],
            "preferred_skills": ["dbt", "Airflow"],
        }

        payload = build_job_summary_signature_payload(jd)

        assert payload["required_skills"] == ["Python", "SQL"]
        assert payload["preferred_skills"] == ["Airflow", "dbt"]


class TestBuildJobSummarySignatureRecord:
    def test_signature_is_stable_when_skill_order_changes(self) -> None:
        """@proves pipeline_performance.shortlist-now-builds-a-stable-structured-embedding-input-signature-before-generating-job-summary-vectors"""
        first = {
            "title": "Data Engineer",
            "location_type": "remote",
            "required_skills_canonical": ["sql", "python"],
            "preferred_skills_canonical": ["dbt", "apache airflow"],
            "seniority": "mid",
            "job_family": "analytics",
        }
        second = {
            "title": "Data Engineer",
            "location_type": "remote",
            "required_skills_canonical": ["python", "sql"],
            "preferred_skills_canonical": ["apache airflow", "dbt"],
            "seniority": "mid",
            "job_family": "analytics",
        }

        assert build_job_summary_signature_record(first) == build_job_summary_signature_record(second)

    def test_payload_json_uses_canonical_hash_payload_representation(self) -> None:
        record = build_job_summary_signature_record(
            {
                "title": "Data Engineer",
                "required_skills_canonical": ["python", "sql"],
                "preferred_skills_canonical": ["dbt"],
            }
        )
        assert record["payload_json"]
        assert record["payload_json"] == record["payload_json"].strip()


class TestBuildEmbeddingContractFingerprint:
    def test_contract_changes_when_embedding_model_changes(self) -> None:
        base_config = {"embedding_backend": SENTENCE_TRANSFORMERS_BACKEND}
        first = build_embedding_contract_fingerprint(base_config)
        second = build_embedding_contract_fingerprint(
            {**base_config, "shortlist_embedding_model": "text-embedding-004"}
        )

        assert first["fingerprint"] != second["fingerprint"]

    def test_request_identity_separates_roles_and_representation_instructions(self) -> None:
        config = {
            "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
            "embedding_dimension": 3,
            "embedding_query_instruction": "query: ",
            "embedding_document_instruction": "passage: ",
        }

        assert build_embedding_contract_fingerprint(config)["fingerprint"] != build_embedding_contract_fingerprint(
            {**config, "embedding_query_instruction": "find: "}
        )["fingerprint"]
        assert build_embedding_request_identity(config, "text", role="query") != build_embedding_request_identity(
            config, "text", role="document"
        )


def test_embedding_vector_validation_rejects_bad_shapes_and_keeps_valid_zero_similarity_inputs() -> None:
    assert validate_embedding_vector([1.0, 0.0], expected_dimension=2) == [1.0, 0.0]
    assert validate_embedding_vector([0.0, 0.0]) is None
    assert validate_embedding_vector([float("nan")]) is None
    assert validate_embedding_vector([float("inf")]) is None
    assert validate_embedding_vector([1.0], expected_dimension=2) is None


def test_gemini_input_preparation_uses_model_token_count_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", lambda text, _model, **_kwargs: len(text.split()))
    config = {"embedding_backend": GEMINI_EMBEDDING_BACKEND, "embedding_model": GEMINI_EMBEDDING_MODEL}

    below = "word " * 2047
    at_limit = "word " * 2048
    above_with_late_qualifier = "word " * 2048 + " at least 5 years"

    assert prepare_embedding_input(below, config)["token_count"] == 2047
    assert prepare_embedding_input(at_limit, config)["text"] == at_limit.strip()
    rejected = prepare_embedding_input(above_with_late_qualifier, config)
    assert rejected["text"] is None
    assert rejected["failure_reason"] == "input_exceeds_token_limit"
    assert rejected["diagnostic"] == "lexical_fallback_input_preserved"


def test_role_instruction_is_applied_once_by_shared_embedding_preparation(monkeypatch) -> None:
    counted: list[str] = []
    embedded: list[str] = []
    monkeypatch.setattr(
        "fitcv.embeddings._count_gemini_input_tokens",
        lambda text, _model, **_kwargs: counted.append(text) or 1,
    )
    monkeypatch.setattr(
        "fitcv.embeddings._gemini_embedding",
        lambda text, *_args, **_kwargs: embedded.append(text) or [1.0, 0.0],
    )
    config = {
        "embedding_backend": GEMINI_EMBEDDING_BACKEND,
        "embedding_model": GEMINI_EMBEDDING_MODEL,
        "embedding_dimension": 2,
        "embedding_query_instruction": "Represent a candidate",
        "_embedding_request_role": "query",
    }
    result = generate_embedding_with_metadata("Candidate profile", config)
    assert result["available"] is True
    assert counted == ["Represent a candidate Candidate profile"]
    assert embedded == counted


def test_gemini_input_preparation_reports_tokenizer_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_tokenizer(_text: str, _model: str) -> int:
        raise RuntimeError("tokenizer unavailable")

    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", no_tokenizer)
    result = prepare_embedding_input(
        "Python engineering work with at least 5 years experience",
        {"embedding_backend": GEMINI_EMBEDDING_BACKEND, "embedding_model": GEMINI_EMBEDDING_MODEL},
    )
    assert result["text"] is None
    assert result["failure_reason"] == "token_count_unavailable"


def test_gemini_token_count_uses_embedding_request_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    from threading import Event

    started = Event()
    release = Event()

    def blocked_count(_text: str, _model: str, **_kwargs: object) -> int:
        started.set()
        release.wait(1.0)
        return 1

    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", blocked_count)
    monkeypatch.setattr(
        "fitcv.embeddings._gemini_embedding",
        lambda *_args, **_kwargs: pytest.fail("timed-out token count must stop embedding dispatch"),
    )
    config = {
        "embedding_backend": GEMINI_EMBEDDING_BACKEND,
        "embedding_model": GEMINI_EMBEDDING_MODEL,
        "evidence_retrieval": {"semantic_alignment": {"request_timeout_seconds": 0.1}},
    }

    try:
        result = generate_embedding_with_metadata("embedding request", config)
    finally:
        release.set()

    assert started.is_set()
    assert result["available"] is False
    assert result["failure_reason"] == "timeout"
    assert result["failure_scope"] == "request"
    assert result["input_diagnostics"]["failure_reason"] == "timeout"


def test_gemini_token_count_observes_embedding_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    from threading import Event, Timer

    started = Event()
    release = Event()
    cancelled = Event()

    def blocked_count(_text: str, _model: str, **_kwargs: object) -> int:
        started.set()
        release.wait(1.0)
        return 1

    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", blocked_count)
    monkeypatch.setattr(
        "fitcv.embeddings._gemini_embedding",
        lambda *_args, **_kwargs: pytest.fail("cancelled token count must stop embedding dispatch"),
    )
    timer = Timer(0.05, cancelled.set)
    timer.start()
    config = {
        "embedding_backend": GEMINI_EMBEDDING_BACKEND,
        "embedding_model": GEMINI_EMBEDDING_MODEL,
        "_embedding_cancellation_event": cancelled,
        "evidence_retrieval": {"semantic_alignment": {"request_timeout_seconds": 2.0}},
    }

    try:
        result = generate_embedding_with_metadata("embedding request", config)
    finally:
        timer.cancel()
        release.set()

    assert started.is_set()
    assert result["available"] is False
    assert result["failure_reason"] == "cancelled"
    assert result["failure_scope"] == "request"
    assert result["input_diagnostics"]["failure_reason"] == "cancelled"


def test_over_limit_input_returns_typed_unavailable_without_provider_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", lambda _text, _model, **_kwargs: 2049)
    monkeypatch.setattr(
        "fitcv.embeddings._gemini_embedding",
        lambda *_args, **_kwargs: pytest.fail("over-limit input reached provider"),
    )
    result = generate_embedding_with_metadata(
        "must have at least 5 years of experience",
        {"embedding_backend": GEMINI_EMBEDDING_BACKEND, "embedding_model": GEMINI_EMBEDDING_MODEL},
    )
    assert result["available"] is False
    assert result["failure_scope"] == "input"
    assert result["failure_reason"] == "input_exceeds_token_limit"
    assert result["input_diagnostics"]["diagnostic"] == "lexical_fallback_input_preserved"


def test_local_input_preparation_uses_cached_model_tokenizer_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    class Tokenizer:
        def encode(self, text: str, *, add_special_tokens: bool) -> list[int]:
            assert add_special_tokens is True
            return text.split()

    model = SimpleNamespace(tokenizer=Tokenizer(), max_seq_length=128)
    monkeypatch.setattr(
        "fitcv.embeddings._local_model_token_info",
        lambda text, _name, _revision: (len(model.tokenizer.encode(text, add_special_tokens=True)), model.max_seq_length),
    )
    config = {
        "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
        "shortlist_embedding_model": "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
    }
    at_limit = prepare_embedding_input("word " * 128, config)
    over_limit = prepare_embedding_input("word " * 129, config)
    assert at_limit["token_count"] == 128
    assert at_limit["max_tokens"] == 128
    assert over_limit["text"] is None
    assert over_limit["failure_reason"] == "input_exceeds_token_limit"


@pytest.mark.parametrize("error", [ConnectionError("temporarily unavailable"), TimeoutError("transport timeout")])
def test_embedding_request_retries_transient_provider_error_within_budget(
    monkeypatch: pytest.MonkeyPatch, error: Exception,
) -> None:
    calls = 0
    config = {
        "embedding_backend": GEMINI_EMBEDDING_BACKEND,
        "embedding_model": GEMINI_EMBEDDING_MODEL,
        "embedding_dimension": 2,
        "evidence_retrieval": {
            "semantic_alignment": {
                "max_retries": 1,
                "request_timeout_seconds": 2,
                "max_retry_delay_seconds": 0,
            }
        },
    }

    def transient_once(*_args: object, **_kwargs: object) -> list[float]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise error
        return [1.0, 0.0]

    monkeypatch.setattr("fitcv.embeddings._gemini_embedding", transient_once)
    result = generate_embedding_with_metadata("text", config)

    assert calls == 2
    assert result["embedding"] == [1.0, 0.0]


def test_cancelled_embedding_request_is_not_dispatched(monkeypatch: pytest.MonkeyPatch) -> None:
    from threading import Event

    cancelled = Event()
    cancelled.set()
    config = {
        "embedding_backend": GEMINI_EMBEDDING_BACKEND,
        "embedding_model": GEMINI_EMBEDDING_MODEL,
        "embedding_dimension": 2,
        "_embedding_cancellation_event": cancelled,
    }
    provider = patch("fitcv.embeddings._gemini_embedding")
    with provider as call:
        result = generate_embedding_with_metadata("text", config)

    call.assert_not_called()
    assert result["failure_reason"] == "cancelled"


def test_local_model_loader_never_downloads_missing_model_files(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    calls: list[dict[str, object]] = []

    def fake_sentence_transformer(*args: object, **kwargs: object) -> object:
        calls.append({"args": args, **kwargs})
        return object()

    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=fake_sentence_transformer))
    from fitcv import embeddings as embeddings_module

    embeddings_module._load_sentence_transformer_model.cache_clear()
    try:
        embeddings_module._load_sentence_transformer_model("local-model", None)
    finally:
        embeddings_module._load_sentence_transformer_model.cache_clear()

    assert calls[0]["local_files_only"] is True


def test_gemini_asymmetric_task_strategy_assigns_query_task_type(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    client = SimpleNamespace(models=SimpleNamespace(embed_content=lambda **kwargs: (
        calls.append(kwargs) or SimpleNamespace(embeddings=[SimpleNamespace(values=[1.0, 0.0])])
    )))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr("fitcv.embeddings._get_gemini_client", lambda _key, _timeout_ms=20_000: client)
    config = {
        "embedding_backend": GEMINI_EMBEDDING_BACKEND,
        "embedding_model": GEMINI_EMBEDDING_MODEL,
        "embedding_dimension": 2,
        "embedding_task_strategy": "asymmetric_retrieval_v1",
        "_embedding_request_role": "query",
    }

    result = generate_embedding_with_metadata("query text", config)

    assert result["embedding"] == [1.0, 0.0]
    assert calls[0]["config"]["task_type"] == "RETRIEVAL_QUERY"


def test_job_and_candidate_chunk_callers_propagate_document_role(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from fitcv.embeddings import embed_and_store_candidate, embed_and_store_jobs

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    monkeypatch.setattr(
        "fitcv.embeddings.build_candidate_chunks",
        lambda _profile: [{
            "evidence_id": "ev-1",
            "source_ref_id": "src-1",
            "evidence_type": "experience",
            "chunk_text": "Python services",
        }],
    )
    roles: list[str | None] = []

    def generate(_text: str, config: dict[str, object]) -> dict[str, object]:
        roles.append(config.get("_embedding_request_role"))
        return {
            "embedding": [1.0, 0.0],
            **build_embedding_backend_metadata(config, configured_model="test-model"),
        }

    monkeypatch.setattr("fitcv.embeddings.generate_embedding_with_metadata", generate)
    config = {
        "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
        "embedding_model": "test-model",
        "embedding_dimension": 2,
    }

    assert embed_and_store_jobs(
        [{"job_url": "https://example.test/role", "title": "Engineer", "required_skills": ["Python"]}],
        config,
    ) == 1
    assert embed_and_store_candidate({"experiences": [{"role": "Engineer"}]}, config) == 1
    assert roles == ["document", "document"]


def test_single_input_provider_rejects_ambiguous_vector_cardinality(monkeypatch: pytest.MonkeyPatch) -> None:
    model = SimpleNamespace(
        tokenizer=SimpleNamespace(encode=lambda *_args, **_kwargs: [1]),
        max_seq_length=128,
        encode=lambda *_args, **_kwargs: [[1.0, 0.0], [0.0, 1.0]],
    )
    monkeypatch.setattr("fitcv.embeddings._load_sentence_transformer_model", lambda *_args: model)
    sentence_result = generate_embedding_with_metadata(
        "input",
        {
            "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
            "embedding_model": "test-model",
            "embedding_dimension": 2,
        },
    )
    assert sentence_result["failure_reason"] == "ambiguous_embedding_response"
    assert sentence_result["failure_scope"] == "item"

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    client = SimpleNamespace(models=SimpleNamespace(embed_content=lambda **_kwargs: SimpleNamespace(
        embeddings=[SimpleNamespace(values=[1.0, 0.0]), SimpleNamespace(values=[0.0, 1.0])]
    )))
    monkeypatch.setattr("fitcv.embeddings._get_gemini_client", lambda *_args: client)
    gemini_result = generate_embedding_with_metadata(
        "input",
        {
            "embedding_backend": GEMINI_EMBEDDING_BACKEND,
            "embedding_model": GEMINI_EMBEDDING_MODEL,
            "embedding_dimension": 2,
        },
    )
    assert gemini_result["failure_reason"] == "ambiguous_embedding_response"
    assert gemini_result["failure_scope"] == "item"


def test_gemini_client_uses_finite_transport_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    from google import genai

    calls: list[dict[str, object]] = []
    monkeypatch.setattr(genai, "Client", lambda **kwargs: calls.append(kwargs) or object())
    _get_gemini_client.cache_clear()
    try:
        _get_gemini_client("test-key")
    finally:
        _get_gemini_client.cache_clear()

    assert calls[0]["http_options"].timeout == 20_000


def test_timed_out_provider_releases_bounded_executor_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from fitcv import embeddings as embeddings_module

    executor = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(embeddings_module, "_EMBEDDING_EXECUTOR", executor)
    monkeypatch.setattr(embeddings_module, "_EMBEDDING_CAPACITY", threading.BoundedSemaphore(1))

    def timed_out_transport() -> None:
        time.sleep(0.02)
        raise TimeoutError("transport timeout")

    try:
        with pytest.raises(TimeoutError):
            embeddings_module._run_bounded_embedding_call(
                timed_out_transport,
                deadline=time.monotonic() + 1.0,
                cancellation_signal=None,
            )
        assert embeddings_module._run_bounded_embedding_call(
            lambda: "capacity-restored",
            deadline=time.monotonic() + 1.0,
            cancellation_signal=None,
        ) == "capacity-restored"
    finally:
        executor.shutdown(wait=True)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RuntimeError("GEMINI_API_KEY is required"), ("credential_error", "backend")),
        (RuntimeError("model not found"), ("configuration_error", "backend")),
        (type("BadRequest", (RuntimeError,), {"status_code": 400})("invalid input for this request"), ("provider_failure", "request")),
        (type("MissingResource", (RuntimeError,), {"status_code": 404})("resource not found"), ("provider_failure", "request")),
        (TimeoutError("request timeout"), ("timeout", "request")),
        (ConnectionError("connection reset"), ("connection_error", "request")),
        (RuntimeError("rate limit exceeded"), ("rate_limited", "request")),
        (RuntimeError("unknown provider response"), ("provider_failure", "request")),
    ],
)
def test_embedding_failure_taxonomy(error: Exception, expected: tuple[str, str]) -> None:
    from fitcv.embeddings import _classify_embedding_error

    assert _classify_embedding_error(error) == expected


def test_job_embedding_continues_after_one_transient_request_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from fitcv.embeddings import embed_and_store_jobs

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    calls = 0
    config = {
        "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
        "embedding_model": "test-model",
        "embedding_dimension": 2,
        "evidence_retrieval": {"semantic_alignment": {"failure_budget": 3}},
    }

    def generate(_text: str, runtime_config: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"embedding": None, "failure_scope": "request", "failure_reason": "connection_error"}
        return {"embedding": [1.0, 0.0], **build_embedding_backend_metadata(runtime_config, configured_model="test-model")}

    monkeypatch.setattr("fitcv.embeddings.generate_embedding_with_metadata", generate)
    count = embed_and_store_jobs(
        [
            {"job_url": "https://example.test/first", "title": "Engineer"},
            {"job_url": "https://example.test/second", "title": "Analyst"},
        ],
        config,
    )

    assert calls == 2
    assert count == 1


def test_candidate_chunk_stops_after_permanent_credential_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from fitcv.embeddings import embed_and_store_candidate

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    monkeypatch.setattr(
        "fitcv.embeddings.build_candidate_chunks",
        lambda _profile: [
            {"evidence_id": "ev-1", "source_ref_id": "src-1", "evidence_type": "experience", "chunk_text": "one"},
            {"evidence_id": "ev-2", "source_ref_id": "src-2", "evidence_type": "experience", "chunk_text": "two"},
        ],
    )
    calls = 0

    def generate(_text: str, _config: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"embedding": None, "failure_scope": "backend", "failure_reason": "credential_error"}

    monkeypatch.setattr("fitcv.embeddings.generate_embedding_with_metadata", generate)
    count = embed_and_store_candidate(
        {"experiences": [{"role": "Engineer"}]},
        {
            "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
            "embedding_model": "test-model",
            "embedding_dimension": 2,
        },
    )

    assert count == 0
    assert calls == 1


def test_sentence_transformer_model_token_limit_is_reported_as_input_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from fitcv.embeddings import EmbeddingInputError, _sentence_transformer_embedding

    fake_model = SimpleNamespace(
        tokenizer=SimpleNamespace(encode=lambda *_args, **_kwargs: [1, 2, 3, 4]),
        max_seq_length=3,
        encode=lambda *_args, **_kwargs: pytest.fail("over-limit input must not reach encode"),
    )
    monkeypatch.setattr("fitcv.embeddings._load_sentence_transformer_model", lambda *_args: fake_model)

    with pytest.raises(EmbeddingInputError, match="model token limit"):
        _sentence_transformer_embedding("long text", "local-model", None)

    def test_backend_metadata_reports_local_backend_and_contract(self) -> None:
        metadata = build_embedding_backend_metadata({}, configured_model="text-embedding-005")

        assert metadata == {
            "backend_id": "sqlite_deterministic_local",
            "configured_model": DETERMINISTIC_EMBEDDING_MODEL,
            "dimension": SQLITE_EMBED_DIM,
            "model_revision": None,
            "preprocessing_version": "normalize_whitespace_v1",
            "contract_fingerprint": build_embedding_contract_fingerprint({})["fingerprint"],
        }

class TestSentenceTransformersContract:
    def test_contract_includes_model_revision_and_dimension(self) -> None:
        config = {
            "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
            "shortlist_embedding_model": "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
            "embedding_model_revision": "revision-1",
            "embedding_dimension": 384,
        }

        metadata = build_embedding_backend_metadata(config)

        assert metadata["backend_id"] == SENTENCE_TRANSFORMERS_BACKEND
        assert metadata["dimension"] == 384
        assert metadata["model_revision"] == "revision-1"
        assert metadata["preprocessing_version"]
        assert metadata["contract_fingerprint"] == build_embedding_contract_fingerprint(config)["fingerprint"]

    def test_contract_changes_when_backend_revision_or_preprocessing_changes(self) -> None:
        base = {
            "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
            "shortlist_embedding_model": "model",
            "embedding_model_revision": "revision-1",
            "embedding_dimension": 384,
        }

        assert build_embedding_contract_fingerprint(base)["fingerprint"] != build_embedding_contract_fingerprint(
            {**base, "embedding_model_revision": "revision-2"}
        )["fingerprint"]
        assert build_embedding_contract_fingerprint(base)["fingerprint"] != build_embedding_contract_fingerprint(
            {**base, "embedding_preprocessing_version": "v2"}
        )["fingerprint"]


class TestSentenceTransformersEmbedding:
    def test_uses_lazy_backend_and_returns_float_vector(self) -> None:
        fake_model = SimpleNamespace(encode=lambda texts, **kwargs: [[1, 2.5, 3]])

        with patch("fitcv.embeddings._load_sentence_transformer_model", return_value=fake_model) as load:
            vector = generate_embedding(
                "Hallo Dateningenieur",
                {
                    "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
                    "shortlist_embedding_model": "model",
                    "embedding_model_revision": "revision-1",
                    "embedding_dimension": 3,
                },
            )

        assert vector == [1.0, 2.5, 3.0]
        load.assert_called_once_with("model", "revision-1")

    def test_unavailable_backend_falls_back_or_raises_by_policy(self) -> None:
        config = {
            "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
            "shortlist_embedding_model": "model",
            "embedding_model_revision": "revision-1",
            "embedding_failure_policy": EMBEDDING_FAILURE_POLICY_RAISE,
        }

        with patch(
            "fitcv.embeddings._load_sentence_transformer_model",
            side_effect=RuntimeError("backend unavailable"),
        ):
            with pytest.raises(RuntimeError, match="embedding unavailable"):
                generate_embedding("text", config)

        with patch(
            "fitcv.embeddings._load_sentence_transformer_model",
            side_effect=RuntimeError("backend unavailable"),
        ):
            result = generate_embedding_with_metadata(
                "text", {**config, "embedding_failure_policy": "lexical_fallback"}
            )

        assert result["embedding"] is None
        assert result["available"] is False
        assert result["failure_scope"] == "backend"

    def test_fallback_reports_deterministic_backend_identity(self) -> None:
        config = {
            "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
            "shortlist_embedding_model": "model",
            "embedding_model_revision": "revision-1",
            "embedding_dimension": 384,
        }

        with patch(
            "fitcv.embeddings._load_sentence_transformer_model",
            side_effect=RuntimeError("backend unavailable"),
        ):
            result = generate_embedding_with_metadata("text", config)

        assert result["backend_id"] == SENTENCE_TRANSFORMERS_BACKEND
        assert result["embedding"] is None
        assert result["contract_fingerprint"] == build_embedding_contract_fingerprint(config)["fingerprint"]


class TestGeminiEmbedding:
    def test_selects_configured_gemini_model_and_768_dimension(self) -> None:
        config = {
            "embedding_backend": GEMINI_EMBEDDING_BACKEND,
            "embedding_model": GEMINI_EMBEDDING_MODEL,
        }

        metadata = build_embedding_backend_metadata(config)

        assert metadata["backend_id"] == GEMINI_EMBEDDING_BACKEND
        assert metadata["configured_model"] == GEMINI_EMBEDDING_MODEL
        assert metadata["dimension"] == GEMINI_EMBEDDING_DIMENSION == 768

    def test_canonical_retrieval_settings_override_legacy_embedding_aliases(self) -> None:
        config = {
            "embedding_model": "legacy-model",
            "evidence_retrieval": {
                "semantic_alignment": {
                    "embedding_backend": GEMINI_EMBEDDING_BACKEND,
                    "model": GEMINI_EMBEDDING_MODEL,
                }
            },
        }

        assert get_embedding_backend(config) == GEMINI_EMBEDDING_BACKEND
        assert get_shortlist_embedding_model(config) == GEMINI_EMBEDDING_MODEL

    def test_calls_google_genai_with_model_and_output_dimension(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = []
        fake_client = SimpleNamespace(
            models=SimpleNamespace(
                embed_content=lambda **kwargs: (
                    calls.append(kwargs) or SimpleNamespace(embeddings=[SimpleNamespace(values=[0.1] * 768)])
                )
            )
        )
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        config = {"embedding_backend": GEMINI_EMBEDDING_BACKEND, "embedding_model": GEMINI_EMBEDDING_MODEL}

        with patch("fitcv.embeddings._get_gemini_client", return_value=fake_client):
            result = generate_embedding_with_metadata("semantic text", config)

        assert result["backend_id"] == GEMINI_EMBEDDING_BACKEND
        assert len(result["embedding"]) == GEMINI_EMBEDDING_DIMENSION
        assert len(calls) == 1
        assert calls[0]["model"] == GEMINI_EMBEDDING_MODEL
        assert calls[0]["contents"] == "semantic text"
        assert calls[0]["config"]["output_dimensionality"] == GEMINI_EMBEDDING_DIMENSION
        assert 0 < calls[0]["config"]["http_options"]["timeout"] <= 20_000

    def test_missing_api_key_falls_back_or_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("fitcv_cp.local_credentials.get_credential", lambda _account: "")
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        config = {"embedding_backend": GEMINI_EMBEDDING_BACKEND, "embedding_model": GEMINI_EMBEDDING_MODEL}

        unavailable = generate_embedding_with_metadata("text", config)
        assert unavailable["backend_id"] == GEMINI_EMBEDDING_BACKEND
        assert unavailable["embedding"] is None
        assert unavailable["failure_reason"] == "credential_error"
        assert unavailable["failure_detail_code"] == "embedding_credential_missing"

        with pytest.raises(RuntimeError, match="embedding unavailable"):
            generate_embedding(
                "text", {**config, "embedding_failure_policy": EMBEDDING_FAILURE_POLICY_RAISE}
            )

    def test_contract_changes_with_gemini_backend_model_or_dimension(self) -> None:
        base = {
            "embedding_backend": GEMINI_EMBEDDING_BACKEND,
            "embedding_model": GEMINI_EMBEDDING_MODEL,
        }

        assert build_embedding_contract_fingerprint(base)["fingerprint"] != build_embedding_contract_fingerprint(
            {**base, "embedding_model": "another-model"}
        )["fingerprint"]
        assert build_embedding_contract_fingerprint(base)["fingerprint"] != build_embedding_contract_fingerprint(
            {**base, "embedding_dimension": GEMINI_EMBEDDING_DIMENSION - 1}
        )["fingerprint"]


def test_fallback_job_embedding_is_not_reused_after_backend_recovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from fitcv.embeddings import embed_and_store_jobs

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    config = {
        "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
        "shortlist_embedding_model": "model",
        "embedding_model_revision": "revision-1",
        "embedding_dimension": 3,
    }
    job = {"job_url": "https://example.com/job-1", "title": "Data Engineer", "required_skills": ["SQL"]}

    with patch(
        "fitcv.embeddings._load_sentence_transformer_model",
        side_effect=RuntimeError("backend unavailable"),
    ):
        first_job = dict(job)
        assert embed_and_store_jobs([first_job], config) == 0

    with patch(
        "fitcv.embeddings._load_sentence_transformer_model",
        return_value=SimpleNamespace(encode=lambda texts, **kwargs: [[1.0, 2.0, 3.0]]),
    ):
        second_job = dict(job)
        assert embed_and_store_jobs([second_job], config) == 1

    assert first_job["embedding_contract_fingerprint"] == build_embedding_contract_fingerprint(config)["fingerprint"]
    assert second_job["embedding_reuse_status"] == FRESH_EMBEDDING_STATUS


def test_deterministic_job_embedding_is_reused_on_unchanged_rerun(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from fitcv.embeddings import embed_and_store_jobs

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    job = {"job_url": "https://example.com/job-1", "title": "Data Engineer", "required_skills": ["SQL"]}

    first_job = dict(job)
    second_job = dict(job)
    assert embed_and_store_jobs([first_job], {}) == 1
    assert embed_and_store_jobs([second_job], {}) == 0
    assert first_job["embedding_reuse_status"] == FRESH_EMBEDDING_STATUS
    assert second_job["embedding_reuse_status"] == REUSED_CACHED_EMBEDDING_STATUS


def test_job_embedding_batch_initializes_sqlite_schema_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    import fitcv.embeddings as embeddings_module

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    original_ensure = embeddings_module._ensure_sqlite_embedding_tables
    ensure_calls = 0

    def count_ensure(connection) -> None:
        nonlocal ensure_calls
        ensure_calls += 1
        original_ensure(connection)

    monkeypatch.setattr(embeddings_module, "_ensure_sqlite_embedding_tables", count_ensure)
    inserted = embeddings_module.embed_and_store_jobs(
        [{"job_url": "https://example.com/schema-once", "title": "Data Engineer", "required_skills": ["SQL"]}],
        {},
    )

    assert inserted == 1
    assert ensure_calls == 1


def test_corrupt_persisted_embedding_is_regenerated(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    import sqlite3

    from fitcv.embeddings import embed_and_store_jobs

    database_path = tmp_path / "fitcv.sqlite3"
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(database_path))
    job = {"job_url": "https://example.com/corrupt-vector", "title": "Data Engineer", "required_skills": ["SQL"]}
    assert embed_and_store_jobs([dict(job)], {}) == 1
    with sqlite3.connect(database_path) as connection:
        connection.execute("UPDATE job_embeddings SET embedding_json='[0, 0]' WHERE job_url=?", (job["job_url"],))
        connection.commit()

    regenerated = dict(job)
    assert embed_and_store_jobs([regenerated], {}) == 1
    assert regenerated["embedding_reuse_status"] == FRESH_EMBEDDING_STATUS


def test_cached_job_batch_skips_empty_sqlite_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from fitcv.embeddings import embed_and_store_jobs

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    job = {"job_url": "https://example.com/job-1", "title": "Data Engineer", "required_skills": ["SQL"]}
    assert embed_and_store_jobs([dict(job)], {}) == 1

    write_attempts: list[object] = []
    monkeypatch.setattr("fitcv.embeddings.run_sqlite_io_retry", write_attempts.append)

    cached_job = dict(job)
    assert embed_and_store_jobs([cached_job], {}) == 0
    assert cached_job["embedding_reuse_status"] == REUSED_CACHED_EMBEDDING_STATUS
    assert write_attempts == []


def test_embedding_batch_stops_retrying_failed_backend_after_first_row(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from fitcv.embeddings import embed_and_store_jobs

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    config = {
        "embedding_backend": SENTENCE_TRANSFORMERS_BACKEND,
        "shortlist_embedding_model": "model",
        "embedding_model_revision": "revision-1",
        "embedding_dimension": 3,
    }
    load_calls = 0

    def unavailable(_model: str, _revision: str | None) -> object:
        nonlocal load_calls
        load_calls += 1
        raise RuntimeError("backend unavailable")

    monkeypatch.setattr("fitcv.embeddings._load_sentence_transformer_model", unavailable)
    jobs = [
        {"job_url": "https://example.com/job-1", "title": "Data Engineer", "required_skills": ["SQL"]},
        {"job_url": "https://example.com/job-2", "title": "Data Analyst", "required_skills": ["Python"]},
    ]

    assert embed_and_store_jobs(jobs, config) == 0
    assert load_calls == 1
    assert all(job["embedding_contract_fingerprint"] == build_embedding_contract_fingerprint(config)["fingerprint"] for job in jobs)


def test_embedding_cache_lookup_chunks_large_batches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from fitcv.embeddings import embed_and_store_jobs

    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "fitcv.sqlite3"))
    config = {"embedding_backend": "sqlite_deterministic_local"}
    jobs = [
        {"job_url": f"https://example.com/job-{index}", "title": "Data Engineer", "required_skills": ["SQL"]}
        for index in range(8200)
    ]
    monkeypatch.setattr(
        "fitcv.embeddings.generate_embedding_with_metadata",
        lambda *_args, **_kwargs: {
            "embedding": [1.0] + [0.0] * (SQLITE_EMBED_DIM - 1),
            "backend_id": "sqlite_deterministic_local",
            "contract_fingerprint": "test-contract",
        },
    )

    assert embed_and_store_jobs(jobs, config) == 8200
    assert all(job["embedding_reuse_status"] == "fresh_embedding" for job in jobs)



class TestEmbeddingFailurePolicy:
    def test_defaults_to_lexical_fallback(self) -> None:
        assert get_embedding_failure_policy({}) == "lexical_fallback"

    def test_unknown_policy_falls_back_to_default(self) -> None:
        assert get_embedding_failure_policy({"embedding_failure_policy": "unknown"}) == "lexical_fallback"


class TestBuildJobSummaryChunk:
    def test_returns_exactly_one_summary_chunk(self) -> None:
        """v1: must produce exactly one job_summary chunk for VECTOR_SEARCH ranking."""
        structured_jd = {
            "title": "Data Engineer",
            "responsibilities": ["Build pipelines"],
            "required_skills": ["SQL"],
        }
        chunks = build_job_summary_chunk(structured_jd)
        summary_chunks = [c for c in chunks if c["chunk_type"] == "job_summary"]
        assert len(summary_chunks) == 1

    def test_chunk_text_contains_title(self) -> None:
        chunks = build_job_summary_chunk({"title": "Data Engineer", "required_skills": []})
        assert "Data Engineer" in chunks[0]["chunk_text"]

    def test_chunk_has_correct_keys(self) -> None:
        chunks = build_job_summary_chunk({"title": "DE"})
        assert set(chunks[0].keys()) == {"chunk_type", "chunk_text"}


class TestBuildCandidateChunks:
    def test_one_chunk_per_project(self) -> None:
        profile = {
            "projects": [
                {"id": "proj_1", "name": "GA4 Pipeline", "skills": ["SQL"], "business_value": "analytics"},
                {"id": "proj_2", "name": "FitCV", "skills": ["Python"], "business_value": "AI matching"},
            ],
            "experiences": [],
            "achievements": [],
        }
        chunks = build_candidate_chunks(profile)
        proj_chunks = [c for c in chunks if c["evidence_type"] == "project"]
        assert len(proj_chunks) == 2

    def test_project_chunk_has_correct_shape(self) -> None:
        profile = {
            "projects": [{"id": "proj_1", "name": "GA4 Pipeline", "skills": ["SQL"], "business_value": "analytics"}],
            "experiences": [],
            "achievements": [],
        }
        chunks = build_candidate_chunks(profile)
        proj_chunk = next(c for c in chunks if c["evidence_type"] == "project")
        assert proj_chunk["evidence_id"] == "proj_1"
        assert proj_chunk["source_ref_id"] == "proj_1"
        assert "GA4 Pipeline" in proj_chunk["chunk_text"]
        # All 4 required keys must be present
        assert {"evidence_id", "source_ref_id", "evidence_type", "chunk_text"} <= set(proj_chunk.keys())

    def test_one_chunk_per_experience_bullet(self) -> None:
        profile = {
            "experiences": [{
                "id": "exp_1", "role": "Data Engineer", "company": "ACME",
                "bullets": [
                    {"text": "Built pipelines", "skills": ["SQL"]},
                    {"text": "Automated tests", "skills": ["Python"]},
                ],
            }],
            "projects": [],
            "achievements": [],
        }
        chunks = build_candidate_chunks(profile)
        bullet_chunks = [c for c in chunks if c["evidence_type"] == "experience_bullet"]
        assert len(bullet_chunks) == 2

    def test_experience_bullet_chunk_has_source_ref_id(self) -> None:
        profile = {
            "experiences": [{
                "id": "exp_1", "role": "Data Engineer", "company": "ACME",
                "bullets": [{"text": "Built pipelines", "skills": ["SQL"]}],
            }],
            "projects": [],
            "achievements": [],
        }
        chunks = build_candidate_chunks(profile)
        bullet = next(c for c in chunks if c["evidence_type"] == "experience_bullet")
        assert bullet["source_ref_id"] == "exp_1"  # must trace back to parent exp

    def test_one_chunk_per_achievement(self) -> None:
        profile = {
            "achievements": [
                {"id": "ach_1", "text": "Reduced latency by 40%", "category": "performance"},
                {"id": "ach_2", "text": "Reduced requests by 60%", "category": "productivity"},
            ],
            "projects": [],
            "experiences": [],
        }
        chunks = build_candidate_chunks(profile)
        ach_chunks = [c for c in chunks if c["evidence_type"] == "achievement"]
        assert len(ach_chunks) == 2

    def test_achievement_chunk_shape(self) -> None:
        profile = {
            "achievements": [{"id": "ach_1", "text": "Reduced latency by 40%", "category": "performance"}],
            "projects": [],
            "experiences": [],
        }
        chunks = build_candidate_chunks(profile)
        ach = next(c for c in chunks if c["evidence_type"] == "achievement")
        assert ach["evidence_id"] == "ach_1"
        assert ach["source_ref_id"] == "ach_1"
        assert "40%" in ach["chunk_text"]

    def test_empty_profile_returns_empty_list(self) -> None:
        profile: dict = {"projects": [], "experiences": [], "achievements": []}
        assert build_candidate_chunks(profile) == []


@patch("fitcv.embeddings.generate_embedding")
def test_embed_and_store_jobs_returns_zero_for_empty_batch(
    mock_generate_embedding: object,
) -> None:
    from fitcv.embeddings import embed_and_store_jobs

    config = {
        "gcp_project": "fitcv-test",
        "embedding_failure_policy": EMBEDDING_FAILURE_POLICY_RAISE,
    }

    inserted = embed_and_store_jobs([], config)

    assert inserted == 0
    mock_generate_embedding.assert_not_called()





def test_generate_embedding_returns_floats() -> None:
    from fitcv.embeddings import generate_embedding
    result = generate_embedding("Data Engineer with SQL and Python skills", {})
    assert isinstance(result, list)
    assert len(result) > 0
    assert all(isinstance(v, float) for v in result)


@pytest.mark.integration
def test_embed_and_store_jobs_integration(config: dict) -> None:
    """Integration — embeds one job and inserts into job_embeddings."""
    from fitcv.embeddings import embed_and_store_jobs
    jobs = [{"job_url": "http://test.url", "title": "DE", "required_skills": ["SQL"], "responsibilities": [], "seniority": "mid", "job_family": "data_engineering"}]
    count = embed_and_store_jobs(jobs, config)
    assert count == 1


def _load_semantic_benchmark_module():
    import importlib.util
    from pathlib import Path

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "benchmarks" / "benchmark_semantic_embedding_retrieval.py"
    spec = importlib.util.spec_from_file_location("benchmark_semantic_embedding_retrieval", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_benchmark_progress_reporter_throttles_and_flushes() -> None:
    import io

    bench = _load_semantic_benchmark_module()
    now = 100.0

    class TrackingBuffer(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.flush_calls = 0

        def flush(self) -> None:
            self.flush_calls += 1
            super().flush()

    buffer = TrackingBuffer()
    reporter = bench.ProgressReporter(buffer, min_interval_seconds=0.5, clock=lambda: now)

    assert reporter.emit("phase_a", "forced start", force=True) is True
    assert reporter.emit("phase_a", "suppressed", force=False) is False
    now += 0.2
    assert reporter.emit("phase_a", "still throttled", force=False) is False
    now += 0.4
    assert reporter.emit("phase_a", "after interval", force=False) is True

    lines = buffer.getvalue().splitlines()
    assert len(lines) == 2
    assert buffer.flush_calls == 2
    assert "forced start" in lines[0]
    assert "after interval" in lines[1]


def test_benchmark_active_shortlisting_reports_cold_warm_and_unavailable_metrics() -> None:
    from fitcv.contracts import SHORTLIST_PROOF_RETRIEVAL_MODE, SHORTLIST_SEMANTIC_DEFERRED_REASON

    bench = _load_semantic_benchmark_module()
    report = bench.run_benchmark(mode="shortlist", provider_mode="controlled", progress_interval_seconds=0.0)

    assert report["schema_version"] == "semantic_embedding_retrieval_benchmark_v3"
    assert "synthetic_model_smoke" not in report
    assert "downstream_cv_retrieval" not in report
    shortlist = report["shortlisting_active_path"]
    assert shortlist["label"] == "bounded_deterministic_shortlisting_verification"
    assert shortlist["execution_mode"] == SHORTLIST_PROOF_RETRIEVAL_MODE
    assert shortlist["provider_dependency"] == SHORTLIST_SEMANTIC_DEFERRED_REASON
    assert shortlist["fixture"]["non_sensitive"] is True
    assert set(shortlist["conditions"]) == {"semantic_configured", "repeat_run", "simulated_provider_unavailable"}
    baseline = shortlist["conditions"]["semantic_configured"]
    for condition in shortlist["conditions"].values():
        assert condition["end_to_end_latency_ms"] >= 0.0
        assert condition["time_to_first_job_retrieval_ms"] is not None
        assert condition["time_to_first_assessment_ms"] is not None
        assert condition["model_loader_latency_ms"] == condition["inference_latency_ms"] == 0.0
        assert all(value == 0 for value in condition["token_count_calls"].values())
        assert all(value == 0 for value in condition["embedding_calls"].values())
        for name, value in condition["cache_reuse"].items():
            if name.endswith("hit_rate"):
                assert value is None
            else:
                assert value == 0
        alignment = condition["semantic_alignment_summary"]
        assert alignment["requested_jobs"] == alignment["disabled_jobs"] == alignment["intentionally_deferred_jobs"] == shortlist["fixture"]["job_count"]
        assert alignment["enabled_jobs"] == alignment["refreshable_degradation_jobs"] == 0
        assert alignment["backend_failed"] is False
        assert alignment["backend_failure_count"] == 0
        assert alignment["execution_modes"] == [SHORTLIST_PROOF_RETRIEVAL_MODE]
        assert alignment["disabled_reasons"] == [SHORTLIST_SEMANTIC_DEFERRED_REASON]
        assert condition["retrieval_and_admission"]["strong_fit_recall"] == 1.0
        assert condition["retrieval_and_admission"]["admitted_job_ids"] == baseline["retrieval_and_admission"]["admitted_job_ids"]
        assert condition["coverage_signature"] == baseline["coverage_signature"]
        assert condition["coverage_signature"]["job_count"] == shortlist["fixture"]["job_count"]
        assert condition["coverage_signature"]["occurrence_count"] > 0
        assert condition["factual_support_regressions"]["regression_count"] == 0
        assert condition["factual_support_regressions"]["checked_requirements"] == 4
    assert shortlist["provider_invariance_summary"] == {"identical_admissions": True, "identical_coverage": True}
    assert "cold_vs_warm_summary" not in shortlist
    assert "isolated_microbenchmarks" not in shortlist
    incremental = shortlist["incremental_assessment_measurement"]
    assert incremental["first_assessment_latency_ms"] is not None
    assert incremental["full_shortlisting_latency_ms"] >= incremental["first_assessment_latency_ms"]
    assert incremental["scheduler_transition_experiment"] == "not_run"
    # Descriptive evidence only: no runtime pass/fail gates.
    assert "gates" not in report
    assert "passed" not in report


@pytest.mark.parametrize("provider_mode", ["auto", "real"])
def test_benchmark_proof_only_never_probes_or_runs_semantic_microbenchmarks(provider_mode, monkeypatch) -> None:
    bench = _load_semantic_benchmark_module()

    def forbidden(*args, **kwargs):
        raise AssertionError("Proof-only benchmarking does not need a semantic model")

    monkeypatch.setattr(bench, "_probe_local_model", forbidden)
    monkeypatch.setattr(bench, "run_baseline", forbidden)
    monkeypatch.setattr(bench, "run_cv_retrieval_benchmark", forbidden)
    monkeypatch.setattr(bench, "_measure_synchronous_batching", forbidden)
    monkeypatch.setattr(bench, "_profile_retrieval_hot_paths", forbidden)
    report = bench.run_benchmark(mode="shortlist", provider_mode=provider_mode, strict_real_model=True)
    assert "downstream_cv_retrieval" not in report and "synthetic_model_smoke" not in report
    for condition in report["shortlisting_active_path"]["conditions"].values():
        assert condition["embedding_calls"]["model_loader_calls"] == 0
        assert condition["embedding_calls"]["provider_encode_or_api"] == 0


def test_benchmark_downstream_cv_retrieval_reports_cold_warm_and_unavailable_metrics(monkeypatch) -> None:
    bench = _load_semantic_benchmark_module()

    def forbidden(*args, **kwargs):
        raise AssertionError("Controlled CV benchmark attempted real model or remote provider access")

    monkeypatch.setattr(bench.embeddings_module, "_load_sentence_transformer_model", forbidden)
    monkeypatch.setattr(bench.embeddings_module, "_gemini_embedding", forbidden)
    report = bench.run_benchmark(mode="cv", provider_mode="controlled", progress_interval_seconds=0.0)
    assert report["schema_version"] == "semantic_embedding_retrieval_benchmark_v3"
    assert "shortlisting_active_path" not in report and "synthetic_model_smoke" not in report
    cv = report["downstream_cv_retrieval"]
    assert cv["label"] == "bounded_downstream_cv_evidence_retrieval_verification"
    assert cv["provider_source"] == "controlled_deterministic_semantic"
    cold = cv["conditions"]["provider_available_cold"]
    warm = cv["conditions"]["provider_available_warm"]
    unavailable = cv["conditions"]["provider_unavailable"]
    job_count = cv["fixture"]["job_count"]
    assert job_count == 3
    for condition in (cold, warm, unavailable):
        assert condition["end_to_end_latency_ms"] >= 0.0
        assert condition["model_loader_latency_ms"] >= 0.0
        assert condition["time_to_first_job_retrieval_ms"] is not None
        assert condition["token_count_calls"]["total"] > 0
        assert condition["embedding_calls"]["generate_with_metadata"] > 0
        assert condition["embedding_calls"]["provider_encode_or_api"] > 0
        assert condition["semantic_alignment_summary"]["requested_jobs"] == job_count
        assert condition["semantic_alignment_summary"]["intentionally_deferred_jobs"] == 0
        assert len(condition["job_results"]) == job_count
        assert all(job["selected_evidence_ids"] for job in condition["job_results"])
    for available in (cold, warm):
        assert available["semantic_alignment_summary"]["enabled_jobs"] == job_count
        assert available["semantic_alignment_summary"]["backend_failed"] is False
        assert all(job["semantic_enabled"] and not job["lexical_fallback_channels"] for job in available["job_results"])
    assert cold["cache_reuse"]["candidate_embedding_fresh"] > 0
    assert warm["cache_reuse"]["candidate_embedding_fresh"] == 0
    assert warm["cache_reuse"]["candidate_embedding_reused"] > 0
    assert warm["embedding_calls"]["provider_encode_or_api"] < cold["embedding_calls"]["provider_encode_or_api"]
    assert cold["job_results"] == warm["job_results"]
    assert unavailable["semantic_alignment_summary"]["backend_failed"] is True
    assert unavailable["semantic_alignment_summary"]["disabled_jobs"] == job_count
    assert unavailable["semantic_alignment_summary"]["refreshable_degradation_jobs"] == job_count
    assert unavailable["semantic_alignment_summary"]["disabled_reasons"] == ["embedding_backend_unavailable"]
    for job in unavailable["job_results"]:
        assert not job["semantic_enabled"] and job["refreshable_degradation"]
        assert job["disabled_reason"] == "embedding_backend_unavailable" and job["lexical_fallback_channels"]
    assert [job["selected_evidence_ids"] for job in unavailable["job_results"]] == [job["selected_evidence_ids"] for job in cold["job_results"]]
    isolated = cv["isolated_microbenchmarks"]
    batching = isolated["synchronous_batching_measurement"]
    assert batching["available"] is True
    assert batching["fixture_input_count"] == job_count
    assert batching["response_cardinality_valid"] is True
    assert batching["vectors_match_single_input"] is True
    assert batching["adopted"] is False
    profile = isolated["retrieval_hot_path_profile"]
    assert profile["normalization"]["calls"] > 0
    assert profile["exact_cosine"]["calls"] > 0
    assert profile["pareto_admission"]["pool_size"] > 0
    assert profile["sqlite_schema_and_cleanup"]["repeat_call_count"] > 0
    assert profile["representative_database_profile_available"] is False


def test_benchmark_missing_negative_control_is_not_a_pass() -> None:
    bench = _load_semantic_benchmark_module()
    jobs = {"control": {"forbidden_supported_requirements": ["required_skill:kubernetes"]}}
    for rows in ([], [{"canonical_job_identity": "control", "coverage": {"states": []}}]):
        report = bench._evaluate_factual_support_regressions(rows, jobs)
        assert report["checked_requirements"] == report["regression_count"] == 1
        assert report["regressions"][0]["observed_state"] == "missing"


def test_benchmark_synthetic_only_excludes_active_shortlist_and_cv() -> None:
    bench = _load_semantic_benchmark_module()
    report = bench.run_benchmark(mode="synthetic", provider_mode="controlled")
    assert "synthetic_model_smoke" in report
    assert "shortlisting_active_path" not in report and "downstream_cv_retrieval" not in report


def test_benchmark_auto_mode_reports_unavailable_real_model_and_runs_shortlisting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    from fitcv import embeddings as embeddings_module

    bench = _load_semantic_benchmark_module()

    def missing_model(_model: str, _revision: str | None) -> object:
        raise ModuleNotFoundError("No module named 'torch'")

    monkeypatch.setattr(embeddings_module, "_load_sentence_transformer_model", missing_model)
    stderr_buf = io.StringIO()
    report = bench.run_benchmark(
        mode="all",
        provider_mode="auto",
        progress_interval_seconds=0.0,
        progress_stream=stderr_buf,
    )

    smoke = report["synthetic_model_smoke"]
    assert smoke["label"] == "synthetic_model_smoke_test"
    assert smoke["available"] is False
    assert smoke["failure_reason"] == "local_model_unavailable"
    assert "cold_start_ms" in smoke

    shortlist = report["shortlisting_active_path"]
    assert shortlist["conditions"]["semantic_configured"]["retrieval_and_admission"]["strong_fit_recall"] == 1.0
    assert shortlist["provider_invariance_summary"]["identical_coverage"]
    assert report["downstream_cv_retrieval"]["provider_source"] == "controlled_deterministic_semantic"
    assert report["downstream_cv_retrieval"]["conditions"]["provider_available_warm"]["cache_reuse"]["candidate_embedding_reused"] > 0
    assert "[benchmark-progress]" in stderr_buf.getvalue()


def test_benchmark_subprocess_streams_progress_before_exit_with_valid_json_stdout(tmp_path) -> None:
    import json

    bench = _load_semantic_benchmark_module()
    output_file = tmp_path / "benchmark-report.json"
    observed_while_running: list[str] = []

    result = bench.run_benchmark_subprocess(
        [
            "--mode",
            "all",
            "--provider-mode",
            "controlled",
            "--progress-interval-seconds",
            "0.02",
            "--simulated-step-delay-ms",
            "12",
            "--output",
            str(output_file),
        ],
        on_progress=observed_while_running.append,
        timeout_seconds=30.0,
    )

    assert result["returncode"] == 0
    assert result["progress_lines_observed_before_exit"] >= 1
    assert any("[benchmark-progress]" in line for line in observed_while_running)
    report = result["report"]
    assert isinstance(report, dict)
    assert report["schema_version"] == "semantic_embedding_retrieval_benchmark_v3"
    assert report["shortlisting_active_path"]["conditions"]["repeat_run"]["embedding_calls"]["provider_encode_or_api"] == 0
    assert report["downstream_cv_retrieval"]["conditions"]["provider_available_warm"]["cache_reuse"]["candidate_embedding_reused"] > 0
    assert output_file.exists()
    assert json.loads(output_file.read_text(encoding="utf-8"))["schema_version"] == report["schema_version"]


def test_missing_embedding_sdk_is_classified_as_backend_configuration_failure(monkeypatch):
    def missing_sdk(*args, **kwargs):
        raise ImportError("Gemini SDK is unavailable")

    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", missing_sdk)
    result = generate_embedding_with_metadata(
        "requirement evidence",
        {"evidence_retrieval": {"semantic_alignment": {"embedding_backend": "google_gemini"}}},
    )
    assert result["available"] is False
    assert result["failure_reason"] == "configuration_error"
    assert result["failure_scope"] == "backend"


def test_transport_timeout_is_propagated_without_spinning():
    import time
    from fitcv import embeddings

    error = TimeoutError("provider transport timeout")

    def provider():
        raise error

    before = time.monotonic()
    with pytest.raises(TimeoutError) as caught:
        embeddings._run_bounded_embedding_call(provider, deadline=before + 0.3, cancellation_signal=None)
    assert caught.value is error


def test_gemini_transport_budget_shrinks_after_token_count(monkeypatch):
    import time
    from fitcv import embeddings

    budgets = []

    def count(_text, _model, *, timeout_ms):
        budgets.append(timeout_ms)
        time.sleep(0.06)
        return 2

    def embed(_text, _model, _dimension, *, task_type, timeout_ms):
        budgets.append(timeout_ms)
        return [1.0, 0.0]

    monkeypatch.setattr(embeddings, "_count_gemini_input_tokens", count)
    monkeypatch.setattr(embeddings, "_gemini_embedding", embed)
    result = embeddings.generate_embedding_with_metadata("SQL", {
        "embedding_backend": "google_gemini",
        "embedding_dimension": 2,
        "evidence_retrieval": {"semantic_alignment": {"request_timeout_seconds": 2}},
    })
    assert result["available"]
    assert len(budgets) == 2
    assert 0 < budgets[1] < budgets[0] <= 2000


def test_gemini_request_timeouts_reach_sdk_transport(monkeypatch):
    import httpx
    from google import genai
    from google.genai import types
    from fitcv import embeddings

    budgets = []

    def fixture_response(request):
        budgets.append(request.extensions["timeout"]["read"])
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 3})
        return httpx.Response(200, json={"embeddings": [{"values": [1.0, 0.0]}]})

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    with httpx.Client(transport=httpx.MockTransport(fixture_response)) as transport:
        with genai.Client(api_key="test-key", http_options=types.HttpOptions(httpx_client=transport)) as sdk:
            monkeypatch.setattr(embeddings, "_get_gemini_client", lambda _key: sdk)
            assert _count_gemini_input_tokens("fixture", GEMINI_EMBEDDING_MODEL, timeout_ms=1700) == 3
            assert embeddings._gemini_embedding("fixture", GEMINI_EMBEDDING_MODEL, 2, timeout_ms=900) == [1.0, 0.0]
    assert budgets == [1.7, 0.9]


def test_cancelled_request_does_not_dispatch_after_claiming_capacity(monkeypatch):
    import time
    from threading import Event
    from fitcv import embeddings

    cancelled = Event()
    released = []

    def acquire(*, timeout):
        cancelled.set()
        return True

    monkeypatch.setattr(embeddings, "_EMBEDDING_CAPACITY", SimpleNamespace(
        acquire=acquire, release=lambda: released.append(True),
    ))
    with pytest.raises(InterruptedError):
        embeddings._run_bounded_embedding_call(
            lambda: pytest.fail("cancelled request dispatched"),
            deadline=time.monotonic() + 1,
            cancellation_signal=cancelled,
        )
    assert released == [True]


def test_gemini_embedding_uses_os_credential_when_environment_missing(monkeypatch) -> None:
    from types import SimpleNamespace
    from fitcv import embeddings
    from fitcv_cp import local_credentials

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(local_credentials, "get_credential", lambda account: "mock-key")
    keys = []
    def client(key):
        keys.append(key)
        return SimpleNamespace(models=SimpleNamespace(embed_content=lambda **_: SimpleNamespace(embeddings=[SimpleNamespace(values=[0.1] * 768)])))
    monkeypatch.setattr(embeddings, "_get_gemini_client", client)
    result = embeddings.generate_embedding_with_metadata("test", {"embedding_backend": "google_gemini", "embedding_model": "gemini-embedding-001"})
    assert result["available"] is True
    assert keys == ["mock-key"]
    monkeypatch.setenv("GEMINI_API_KEY", "explicit-key")
    assert embeddings.generate_embedding_with_metadata("test", {"embedding_backend": "google_gemini", "embedding_model": "gemini-embedding-001"})["available"]
    assert keys[-1] == "explicit-key"


def test_gemini_token_count_uses_os_credential_when_environment_missing(monkeypatch) -> None:
    from types import SimpleNamespace
    from fitcv import embeddings
    from fitcv_cp import local_credentials

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(local_credentials, "get_credential", lambda account: "mock-key")
    keys = []
    def client(key):
        keys.append(key)
        return SimpleNamespace(models=SimpleNamespace(count_tokens=lambda **_: SimpleNamespace(total_tokens=5)))
    monkeypatch.setattr(embeddings, "_get_gemini_client", client)
    assert _count_gemini_input_tokens("test", "gemini-embedding-001") == 5
    assert keys == ["mock-key"]


def test_managed_embedding_never_uses_backend_test_key(monkeypatch) -> None:
    from types import SimpleNamespace
    from fitcv import embeddings
    from fitcv_cp import local_credentials

    monkeypatch.setenv("GEMINI_API_KEY", "backend-test-key")
    monkeypatch.setattr(local_credentials, "get_credential", lambda _: "ui-key")
    # Exercise both real credential lookup paths rather than the autouse tokenizer stub.
    monkeypatch.setattr(embeddings, "_count_gemini_input_tokens", _count_gemini_input_tokens)
    keys = []
    def client(key):
        keys.append(key)
        return SimpleNamespace(models=SimpleNamespace(
            count_tokens=lambda **_: SimpleNamespace(total_tokens=5),
            embed_content=lambda **_: SimpleNamespace(embeddings=[SimpleNamespace(values=[0.1] * 768)]),
        ))
    monkeypatch.setattr(embeddings, "_get_gemini_client", client)
    config = {"embedding_backend": "google_gemini", "embedding_model": "gemini-embedding-001", "_embedding_credential_store_only": True}
    assert embeddings.generate_embedding_with_metadata("fixture", config)["available"]
    assert keys == ["ui-key", "ui-key"]
    keys.clear()
    monkeypatch.setattr(local_credentials, "get_credential", lambda _: "")
    missing = embeddings.generate_embedding_with_metadata("fixture", config)
    assert not missing["available"]
    assert missing["failure_reason"] == "credential_error"
    assert missing["failure_detail_code"] == "embedding_credential_missing"
    assert keys == []
    assert embeddings.generate_embedding_with_metadata("fixture", {**config, "_embedding_credential_store_only": False})["available"]
    assert keys == ["backend-test-key", "backend-test-key"]
