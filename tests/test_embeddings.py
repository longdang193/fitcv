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
    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", lambda text, _model: len(text.split()))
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
    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", lambda text, _model: len(text.split()))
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

    def blocked_count(_text: str, _model: str) -> int:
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

    def blocked_count(_text: str, _model: str) -> int:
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
    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", lambda _text, _model: 2049)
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


def test_embedding_request_retries_transient_provider_error_within_budget(monkeypatch: pytest.MonkeyPatch) -> None:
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
            raise ConnectionError("temporarily unavailable")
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
    monkeypatch.setattr("fitcv.embeddings._get_gemini_client", lambda _key: client)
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
        assert calls == [{
            "model": GEMINI_EMBEDDING_MODEL,
            "contents": "semantic text",
            "config": {"output_dimensionality": GEMINI_EMBEDDING_DIMENSION},
        }]

    def test_missing_api_key_falls_back_or_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        config = {"embedding_backend": GEMINI_EMBEDDING_BACKEND, "embedding_model": GEMINI_EMBEDDING_MODEL}

        unavailable = generate_embedding_with_metadata("text", config)
        assert unavailable["backend_id"] == GEMINI_EMBEDDING_BACKEND
        assert unavailable["embedding"] is None
        assert unavailable["failure_reason"] == "provider_failure"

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
